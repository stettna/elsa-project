#!/usr/bin/env python3
"""
DoWhy pipeline for the self-evolving SWE-agent study.

The two DAGs below reproduce the edges in the user's generate_dags.py.
They are not augmented or re-oriented based on the current CSV snapshot.

Design assumptions supplied by the researcher:
- Every model is run on every SWE-bench problem and every configuration equally often.
- The current CSV is incomplete; do not infer structural positivity violations
  or missing experimental cells from this snapshot.
- The three binary evolution indicators are the DAG A treatments.
- The DAG B mediators are post-treatment variables and are not adjusted for
  when estimating DAG A total effects.

DoWhy's built-in two-stage mediation estimator currently supports one mediator
at a time. DAG B contains several parallel and sequential mediators, so this
script preserves the complete DAG B and estimates its treatment->mediator
and mediator->outcome component effects. It does NOT label those component
effects as NDE/NIE. A path-specific/sequential mediation analysis needs a
method that explicitly handles the full multiple-mediator structure.
"""

from __future__ import annotations

import argparse
import warnings
from pathlib import Path
import sys

import numpy as np
import pandas as pd
from dowhy import CausalModel
from dowhy.causal_estimators.linear_regression_estimator import LinearRegressionEstimator
import networkx as nx


TREATMENTS = [
    "reflection_only",
    "reflection_task",
    "reflection_tool",
    "task_and_reflection_and_tool",
    "task_only",
    "task_tool",
    "tool_only",
]

PRIMARY_MEDIATORS = [
    "n_task_description_edits",
    "n_reflection_prompt_edits",
    "n_tools_created",
]

SECONDARY_MEDIATORS = [
    "n_custom_tool_uses",
    "api_calls",
    "total_tokens",
]

COVARIATES = [
    "model",
    "difficulty"
]

MEDIATORS = PRIMARY_MEDIATORS + SECONDARY_MEDIATORS
REFERENCE_TREATMENT = "no_evo"

OUTCOME = "resolved"

'''
# ==============================================================================
# 1. Load & Preprocess Data (This is no longer used, but kept for reference)
# ==============================================================================
IDENTIFIER_COLUMNS = {"instance"}

ORDINAL_MAPPINGS = {
    "difficulty": {
        "easy": 1,
        "medium": 2,
        "hard": 3,
    }
}

CATEGORICAL_COLUMNS = ["model"]

#Builds the analysis dataframe by encoding categorical variables and returning numeric columns for causal analysis.
def build_analysis_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Encode categorical variables and return numeric columns for causal analysis."""
    df = df.copy()
    work = df.drop(columns=[c for c in IDENTIFIER_COLUMNS if c in df.columns]).copy()

    # Encode known ordinal variables only if they are still strings
    for column, mapping in ORDINAL_MAPPINGS.items():
        if column in work.columns and not pd.api.types.is_numeric_dtype(work[column]):
            values = work[column].astype("string").str.strip().str.lower()
            unknown = sorted(set(values.dropna().unique()) - set(mapping))
            if unknown:
                raise ValueError(
                    f"Unexpected value(s) in ordinal column '{column}': {unknown}. "
                    f"Update ORDINAL_MAPPINGS before continuing."
                )
            work[column] = values.map(mapping)

    # One-hot encode remaining categorical (nominal) columns
    work = pd.get_dummies(
            work,
            columns=CATEGORICAL_COLUMNS,
            drop_first=False,
            dtype="int64",
        )

    boolean_columns = work.select_dtypes(include=["bool"]).columns
    if len(boolean_columns):
        work[boolean_columns] = work[boolean_columns].astype("int64")

    constant_columns = [
        column for column in work.columns if work[column].nunique(dropna=True) <= 1
    ]
    if constant_columns:
        print(
            "Dropping constant or all-missing column(s): "
            + ", ".join(constant_columns),
            file=sys.stderr,
        )
        work = work.drop(columns=constant_columns)

    return work
'''


def dag_a_dot() -> str:
    """Exact DAG A edge list from generate_dags.py."""
    #Use configuration_binary as the treatment variable for DAG A, which is a binary representation of the configuration since we are doing pair wise comparisons.
    edges = [
        ("configuration_binary", "resolved"),
        ("model", "resolved"),
        ("difficulty", "resolved"),
    ]
    return "digraph {\n" + "\n".join(
        f'  "{u}" -> "{v}";' for u, v in edges
    ) + "\n}"

'''This function runs the causal analysis for DAG A, estimating the Average Treatment Effect (ATE) for each treatment in the dataset.
For this analysis, we compare each configuration against a reference treatment, creating a pair-wise comparison.
We use the DoWhy library to identify and estimate the causal effect.  
It saves the results to a CSV file and returns a DataFrame containing the estimates and related information.'''
def run_dag_a_ate(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:
    """Separate ATEs for each treatment using the unmodified DAG A."""
    graph = dag_a_dot()

    rows = []
    for treatment in TREATMENTS:
        print(f"\\n=== DAG A: {treatment} -> {OUTCOME} ===")

        # Keep only the reference and current treatment category
        pair_df = df[
            df["configuration"].isin(
                [REFERENCE_TREATMENT, treatment]
            )
        ].copy().reset_index(drop=True)

        # Convert this comparison into a binary treatment
        pair_df["configuration_binary"] = (
            pair_df["configuration"] == treatment
        ).astype(int)

        causal_model = CausalModel(
            data=pair_df,
            treatment="configuration_binary",
            outcome=OUTCOME,
            graph=graph,
        )

        identified = causal_model.identify_effect()

        #calculating the average treatment effect (ATE) using linear regression as the estimation method.
        estimate = causal_model.estimate_effect(
            identified,
            method_name="backdoor.linear_regression",
            control_value=0,
            treatment_value=1,
            target_units="ate",
            confidence_intervals=True,
            test_significance=True,
            effect_modifiers=[],
            method_params={
                "need_conditional_estimates": False
            }
        )

        rows.append({
            "dag": "A",
            "treatment": treatment,
            "outcome": OUTCOME,
            "estimand": "ATE",
            "estimate": float(estimate.value),
            "identified_estimand": str(identified),
            "method": "backdoor.linear_regression",
        })

        for refuter_name in [
            "random_common_cause",
            "placebo_treatment_refuter",
            "data_subset_refuter"
        ]:
            try:
                refutation = causal_model.refute_estimate(
                    identified, estimate, method_name=refuter_name, placebo_type="permute"
                )
                rows[-1][refuter_name] = str(refutation)
                print(f"{refuter_name}: {refutation}")
            except Exception as exc:
                rows[-1][refuter_name] = f"FAILED: {exc}"
                warnings.warn(f"{refuter_name} failed for {treatment}: {exc}")

    result = pd.DataFrame(rows)
    result.to_csv(outdir / "DAG_A_ATE_dowhy_results.csv", index=False)

    return result


def run_dag_a_CATE(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:
    """
    Estimate conditional treatment effects (CATE) for each
    treatment relative to the reference treatment using DAG A.

    Uses DoWhy linear regression with treatment-by-covariate
    interactions and conditional estimates.
    """

    graph = dag_a_dot()

    rows = []
    cate_tables = []

    for treatment in TREATMENTS:

        print(f"\n=== DAG A: {treatment} -> {OUTCOME} (CATE) ===")

        # Keep only reference and current treatment category
        pair_df = df[
            df["configuration"].isin(
                [REFERENCE_TREATMENT, treatment]
            )
        ].copy().reset_index(drop=True)

        # Convert comparison into binary treatment
        pair_df["configuration_binary"] = (
            pair_df["configuration"] == treatment
        ).astype(int)

        causal_model = CausalModel(
            data=pair_df,
            treatment="configuration_binary",
            outcome=OUTCOME,
            graph=graph,
        )

        identified = causal_model.identify_effect()

        # Estimate conditional treatment effects
        estimate = causal_model.estimate_effect(
            identified,
            method_name="backdoor.linear_regression",
            control_value=0,
            treatment_value=1,

            # Retain the population-level target while
            # calculating conditional estimates
            target_units="ate",

            confidence_intervals=True,
            test_significance=True,

            # Specify the variables that may modify
            # the treatment effect
            effect_modifiers=COVARIATES,

            method_params={
                "need_conditional_estimates": True,
            }
        )

        # Store overall estimate and conditional estimates
        rows.append({
            "dag": "A",
            "treatment": treatment,
            "outcome": OUTCOME,
            "estimand": "CATE",
            "overall_mean_effect": float(estimate.value),
            "identified_estimand": str(identified),
            "method": "backdoor.linear_regression",
            "effect_modifiers": ", ".join(COVARIATES),
            "conditional_estimates": str(
                getattr(estimate, "conditional_estimates", None)
            ),
        })

        # Extract conditional estimates if available
        conditional = getattr(
            estimate,
            "conditional_estimates",
            None
        )

        if conditional is not None:

            if isinstance(conditional, pd.DataFrame):
                cate_df = conditional.reset_index()

            elif isinstance(conditional, pd.Series):
                cate_df = conditional.reset_index()

            else:
                cate_df = pd.DataFrame(conditional)

            if not cate_df.empty:
                cate_df["dag"] = "A"
                cate_df["treatment"] = treatment
                cate_df["outcome"] = OUTCOME

                cate_tables.append(cate_df)

        # Run the same refutation tests as the ATE analysis
        for refuter_name in [
            "random_common_cause",
            "placebo_treatment_refuter",
            "data_subset_refuter"
        ]:
            try:
                refutation = causal_model.refute_estimate(
                    identified,
                    estimate,
                    method_name=refuter_name,
                    placebo_type="permute"
                )

                rows[-1][refuter_name] = str(refutation)

                print(f"{refuter_name}: {refutation}")

            except Exception as exc:

                rows[-1][refuter_name] = f"FAILED: {exc}"

                warnings.warn(
                    f"{refuter_name} failed for "
                    f"{treatment}: {exc}"
                )

    # Save overall CATE results
    result = pd.DataFrame(rows)

    result.to_csv(
        outdir / "DAG_A_CATE_dowhy_results.csv",
        index=False
    )

    # Save detailed subgroup-level CATE estimates
    if cate_tables:

        cate_results = pd.concat(
            cate_tables,
            ignore_index=True
        )

        cate_results.to_csv(
            outdir / "DAG_A_CATE_conditional_estimates.csv",
            index=False
        )

    return result

def dag_b_dot() -> str:
    """Exact DAG B edge list from generate_dags.py."""
    edges = [
        # Treatment -> primary mediators
        ("configuration_binary", "n_task_description_edits"),
        ("configuration_binary", "n_reflection_prompt_edits"),
        ("configuration_binary", "n_tools_created"),

        # Primary -> secondary mediators
        ("n_task_description_edits", "api_calls"),
        ("n_reflection_prompt_edits", "api_calls"),
        ("n_tools_created", "n_custom_tool_uses"),
        ("n_tools_created", "api_calls"),
        ("n_custom_tool_uses", "api_calls"),

        # Secondary mediators -> trajectory and outcome
        ("api_calls", "total_tokens"),
        ("api_calls", "resolved"),
        ("total_tokens", "resolved"),
        ("n_custom_tool_uses", "resolved"),
        ("n_task_description_edits", "resolved"),
        ("n_reflection_prompt_edits", "resolved"),

        # Direct treatment -> outcome
        ("configuration_binary", "resolved"),

        # Pre-treatment covariates -> mediators and outcome
        ("model", "resolved"),
        ("model", "api_calls"),
        ("model", "n_tools_created"),
        ("model", "n_task_description_edits"),
        ("model", "n_reflection_prompt_edits"),
        ("difficulty", "resolved"),
        ("difficulty", "api_calls"),
        ("difficulty", "n_task_description_edits"),
        ("difficulty", "n_reflection_prompt_edits"),
        ("difficulty", "n_tools_created"),
    ]
    return "digraph {\n" + "\n".join(
        f'  "{u}" -> "{v}";' for u, v in edges
    ) + "\n}"

def run_dag_b_mediation_nde(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:

    rows = []
    graph = dag_b_dot()

    for treatment in TREATMENTS:

        print(f"\n=== DAG B: {treatment} -> {OUTCOME} (NDE) ===")

        # Keep only reference and current treatment category
        pair_df = df[
            df["configuration"].isin(
                [REFERENCE_TREATMENT, treatment]
            )
        ].copy().reset_index(drop=True)

        # Convert comparison into binary treatment
        pair_df["configuration_binary"] = (
            pair_df["configuration"] == treatment
        ).astype(int)

        model_med = CausalModel(
            data=pair_df,
            treatment="configuration_binary",
            outcome=OUTCOME,
            graph=graph,
        )

        estimand_nde = model_med.identify_effect(estimand_type="nonparametric-nde")
        estimate_nde = model_med.estimate_effect(
            estimand_nde,
            method_name="mediation.two_stage_regression",
            confidence_intervals=True,
            method_params={
                "first_stage_model": LinearRegressionEstimator,
                "second_stage_model": LinearRegressionEstimator,
                "need_conditional_estimates": False,
            },
        )

        rows.append({
            "dag": "B",
            "treatment": treatment,
            "outcome": OUTCOME,
            "estimand": "NDE",
            "estimate": float(estimate_nde.value),
            "identified_estimand": str(estimand_nde),
            "method": "mediation.two_stage_regression",
        })

        #refute the NDE estimate using the same refutation tests as before
        for refuter_name in [
            "random_common_cause",
            "placebo_treatment_refuter",
            "data_subset_refuter"
        ]:
            try:
                refutation = model_med.refute_estimate(
                    estimand_nde,
                    estimate_nde,
                    method_name=refuter_name,
                    placebo_type="permute"
                )

                rows[-1][refuter_name] = str(refutation)

                print(f"{refuter_name}: {refutation}")

            except Exception as exc:

                rows[-1][refuter_name] = f"FAILED: {exc}"

                warnings.warn(
                    f"{refuter_name} failed for "
                    f"{treatment}: {exc}"
                )

    result = pd.DataFrame(rows)
    result.to_csv(outdir / "DAG_B_NDE_dowhy_results.csv", index=False)

    return pd.DataFrame(result)


def run_dag_b_mediation_nie(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:

    rows = []
    graph = dag_b_dot()

    for treatment in TREATMENTS:

        print(f"\n=== DAG B: {treatment} -> {OUTCOME} (NIE) ===")

        # Keep only reference and current treatment category
        pair_df = df[
            df["configuration"].isin(
                [REFERENCE_TREATMENT, treatment]
            )
        ].copy().reset_index(drop=True)

        # Convert comparison into binary treatment
        pair_df["configuration_binary"] = (
            pair_df["configuration"] == treatment
        ).astype(int)

        model_med = CausalModel(
            data=pair_df,
            treatment="configuration_binary",
            outcome=OUTCOME,
            graph=graph,
        )

        estimand_nie = model_med.identify_effect(estimand_type="nonparametric-nie")
        estimate_nie = model_med.estimate_effect(
            estimand_nie,
            method_name="mediation.two_stage_regression",
            confidence_intervals=True,
            method_params={
                "first_stage_model": LinearRegressionEstimator,
                "second_stage_model": LinearRegressionEstimator,
                "need_conditional_estimates": False,
            },
        )

        rows.append({
            "dag": "B",
            "treatment": treatment,
            "outcome": OUTCOME,
            "estimand": "NIE",
            "estimate": float(estimate_nie.value),
            "identified_estimand": str(estimand_nie),
            "method": "mediation.two_stage_regression",
        })

        #refute the NIE estimate using the same refutation tests as before
        for refuter_name in [
            "random_common_cause",
            "placebo_treatment_refuter",
            "data_subset_refuter"
        ]:
            try:
                refutation = model_med.refute_estimate(
                    estimand_nie,
                    estimate_nie,
                    method_name=refuter_name,
                    placebo_type="permute"
                )

                rows[-1][refuter_name] = str(refutation)

                print(f"{refuter_name}: {refutation}")

            except Exception as exc:

                rows[-1][refuter_name] = f"FAILED: {exc}"

                warnings.warn(
                    f"{refuter_name} failed for "
                    f"{treatment}: {exc}"
                )

    result = pd.DataFrame(rows)
    result.to_csv(outdir / "DAG_B_NIE_dowhy_results.csv", index=False)
    return pd.DataFrame(result)



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--data",
        default="../results/averaged_instance_results.csv",
        help="Encoded SWE-bench results CSV.",
    )
    parser.add_argument(
        "--outdir",
        default="causal_analysis_output",
        help="Directory for results and DOT graph exports.",
    )

    args = parser.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    df = pd.read_csv(args.data)
    df = df.drop(columns=["instance"])

    print("Dataset rows:", len(df))
    print("Observed resolution rate:", df[OUTCOME].mean())

    # print("\n=== DAG A ATEs ===")
    # ate = run_dag_a_ate(df, outdir)
    # print(ate[["treatment", "estimate"]].to_string(index=False))
    # print(f"\nFinished. Results are in: {outdir.resolve()}")

    # print("\n=== DAG A CATEs ===")
    # cate = run_dag_a_CATE(df, outdir)
    # print(cate[["treatment", "conditional_estimates"]].to_string(index=False))
    # print(f"\nFinished. Results are in: {outdir.resolve()}")
    
    print("\n=== DAG B Mediation Analysis (NDE) ===")
    nde = run_dag_b_mediation_nde(df, outdir)
    print(nde[["treatment", "estimate"]].to_string(index=False))
    print(f"\nFinished. Results are in: {outdir.resolve()}")

    print("\n=== DAG B Mediation Analysis (NIE) ===")
    nie = run_dag_b_mediation_nie(df, outdir)
    print(nie[["treatment", "estimate"]].to_string(index=False))
    print(f"\nFinished. Results are in: {outdir.resolve()}")

if __name__ == "__main__":
    main()
