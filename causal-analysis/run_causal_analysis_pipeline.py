#!/usr/bin/env python3
"""
DoWhy pipeline for the self-evolving SWE-agent study.

This pipeline runs ATE, CATE, and mediation analyses on the SWE-bench dataset using the causal DAGs defined in generate_dags.py.S

The two DAGs below reproduce the edges in the user's generate_dags.py.
They are not augmented or re-oriented based on the current CSV snapshot.

Design assumptions supplied by the researcher:
- Every model is run on every SWE-bench problem and every configuration equally often.
- The current CSV is incomplete; do not infer structural positivity violations
  or missing experimental cells from this snapshot.
- The three binary evolution indicators are the DAG A treatments.
- The DAG B mediators are post-treatment variables and are not adjusted for
  when estimating DAG A total effects.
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

from generate_dags import build_causal_graphs, to_dowhy_dot

dag_a, dag_b, dag_c = build_causal_graphs()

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


"""
Certain mediators may be constant or nearly collinear with other mediators so ...
Greedily keep mediators that are non-constant, not nearly collinear with
already-kept variables, and strictly increase the design matrix rank.
"""
def _select_independent_mediators(
    pair_df: pd.DataFrame,
    base_cols: list[str],
    candidate_mediators: list[str],
    corr_threshold: float = 0.9999,
) -> tuple[list[str], list[str]]:
    base_X = pd.get_dummies(pair_df[base_cols], drop_first=True, dtype=float)
    base_X.insert(0, "intercept", 1.0)
    current_matrix = base_X.to_numpy(dtype=float)
    current_rank = np.linalg.matrix_rank(current_matrix)

    kept_cols = list(base_cols)
    kept_mediators: list[str] = []
    dropped_mediators: list[str] = []

    for m in candidate_mediators:
        s = pair_df[m].astype(float)

        # 1. Drop constant mediators
        if s.nunique() <= 1:
            dropped_mediators.append(f"{m} (constant)")
            continue

        # 2. Check near-perfect correlation against numeric columns already kept
        is_collinear = False
        for k in kept_cols:
            if pd.api.types.is_numeric_dtype(pair_df[k]):
                ks = pair_df[k].astype(float)
                if ks.nunique() > 1:
                    corr = np.corrcoef(s, ks)[0, 1]
                    if abs(corr) >= corr_threshold:
                        dropped_mediators.append(f"{m} (r={corr:.4f} with {k})")
                        is_collinear = True
                        break
        if is_collinear:
            continue

        # 3. Verify the mediator strictly increases matrix rank
        candidate_matrix = np.column_stack([current_matrix, s.to_numpy()])
        candidate_rank = np.linalg.matrix_rank(candidate_matrix)

        if candidate_rank > current_rank:
            current_matrix = candidate_matrix
            current_rank = candidate_rank
            kept_cols.append(m)
            kept_mediators.append(m)
        else:
            dropped_mediators.append(f"{m} (linear combination)")

    return kept_mediators, dropped_mediators


"""Filter pair_df, create binary treatment, and drop constant mediators."""
def _prepare_dag_b_for_pair(df: pd.DataFrame, treatment: str, has_meds: bool) -> tuple[pd.DataFrame, list[str], list[str], list[str]]:
    pair_df = df[
        df["configuration"].isin([REFERENCE_TREATMENT, treatment])
    ].copy().reset_index(drop=True)

    pair_df["configuration_binary"] = (
        pair_df["configuration"] == treatment
    ).astype(int)

    if has_meds:
        active_covs = [c for c in COVARIATES if pair_df[c].nunique() > 1]
        base_cols = ["configuration_binary"] + active_covs

        active_all, dropped = _select_independent_mediators(
            pair_df, base_cols, PRIMARY_MEDIATORS + SECONDARY_MEDIATORS
        )
        active_m1 = [m for m in PRIMARY_MEDIATORS if m in active_all]

        return pair_df, active_m1, active_all, dropped
    
    return pair_df, [], [], []


''''Estimate the causal effect of a treatment on an outcome using DoWhy's backdoor adjustment method.'''
def _estimate_backdoor_effect(
    pair_df: pd.DataFrame,
    treatment_col: str,
    outcome_col: str,
    adjustment_vars: list[str],
    run_refuters: bool = False,
) -> tuple[float, str, dict[str, str]]:
    """Run DoWhy backdoor.linear_regression adjusting for `adjustment_vars`."""
    model = CausalModel(
        data=pair_df,
        treatment=treatment_col,
        outcome=outcome_col,
        common_causes=adjustment_vars,
    )

    identified = model.identify_effect()
    estimate = model.estimate_effect(
        identified,
        method_name="backdoor.linear_regression",
        control_value=0,
        treatment_value=1,
        target_units="ate",
        confidence_intervals=True,
        test_significance=True,
        effect_modifiers=[],
        method_params={"need_conditional_estimates": False},
    )

    refuter_results: dict[str, str] = {}
    if run_refuters:
        for refuter_name in [
            "random_common_cause",
            "placebo_treatment_refuter",
            "data_subset_refuter",
        ]:
            try:
                kwargs = {}
                if refuter_name == "placebo_treatment_refuter":
                    kwargs["placebo_type"] = "permute"
                elif refuter_name == "data_subset_refuter":
                    kwargs["subset_fraction"] = 0.9

                """Refute takes random sample which could throw SingularValue warnings on some occasions. 
                Suppressing warnings since, they are infrequent and do not affect estimates"""
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    refutation = model.refute_estimate(
                        identified,
                        estimate,
                        method_name=refuter_name,
                        **kwargs,
                    )

                refuter_results[refuter_name] = str(refutation)
            except Exception as exc:
                refuter_results[refuter_name] = f"FAILED: {exc}"
                warnings.warn(f"{refuter_name} failed: {exc}")

    return float(estimate.value), str(identified), refuter_results


'''This function runs the causal analysis for DAG A, estimating the Average Treatment Effect (ATE) for each treatment in the dataset.
For this analysis, we compare each configuration against a reference treatment, creating a pair-wise comparison.
We use the DoWhy library to identify and estimate the causal effect. 
It saves the results to a CSV file and returns a DataFrame containing the estimates and related information.'''
def run_dag_a_ate(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:
    """Separate ATEs for each treatment using the unmodified DAG A."""
    graph = to_dowhy_dot(dag_a)

    rows = []
    for treatment in TREATMENTS:

        # Keep only the reference and current treatment category
        pair_df, _, _, _ = _prepare_dag_b_for_pair(df, treatment, has_meds=False)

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

    graph = to_dowhy_dot(dag_a)

    rows = []
    cate_tables = []

    for treatment in TREATMENTS:

        # Keep only the reference and current treatment category
        pair_df, _, _, _ = _prepare_dag_b_for_pair(df, treatment, has_meds=False)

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


"""Estimate NDE on DAG B by conditioning on all active M1 + M2 mediators."""
def run_dag_b_mediation_nde(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:
    rows = []

    for treatment in TREATMENTS:
        pair_df, _, active_all, dropped = _prepare_dag_b_for_pair(df, treatment, has_meds=True)

        nde_val, identified_str, refuters = _estimate_backdoor_effect(
            pair_df=pair_df,
            treatment_col="configuration_binary",
            outcome_col=OUTCOME,
            adjustment_vars=COVARIATES + active_all,
            run_refuters=True,
        )

        rows.append({
            "dag": "B",
            "treatment": treatment,
            "outcome": OUTCOME,
            "dropped_mediators": ", ".join(dropped),
            "estimand": "NDE",
            "estimate": nde_val,
            "active_mediators": ", ".join(active_all),
            "identified_estimand": identified_str,
            "method": "backdoor.linear_regression (full mediator adjustment)",
            **refuters,
        })

    result = pd.DataFrame(rows)
    result.to_csv(outdir / "DAG_B_NDE_dowhy_results.csv", index=False)
    return result


"""
    Decompose Total NIE into:
    1. Direct Primary Mediation: T -> M1 -> Y (bypassing M2)
    2. Sequential Mediation:     T -> M1 -> M2 -> Y
"""
def run_dag_b_mediation_nie(df: pd.DataFrame, outdir: Path) -> pd.DataFrame:
    rows = []

    for treatment in TREATMENTS:
        pair_df, active_m1, active_all, dropped = _prepare_dag_b_for_pair(df, treatment, has_meds=True)

        # Total ATE and Full NDE
        ate_val, _, _ = _estimate_backdoor_effect(
            pair_df, "configuration_binary", OUTCOME, COVARIATES
        )
        nde_full_val, identified_str, refuters = _estimate_backdoor_effect(
            pair_df, "configuration_binary", OUTCOME, COVARIATES + active_all, run_refuters=True
        )
        nie_total = ate_val - nde_full_val

        # Sum T -> m1 -> Y (holding M2 fixed) across active primary mediators
        nie_primary_direct = 0.0
        for m1 in active_m1:
            # Effect of T -> m1
            alpha_m1, _, _ = _estimate_backdoor_effect(
                pair_df, "configuration_binary", m1, COVARIATES
            )
            # Direct effect of m1 -> Y controlling for T, other M1s, M2, and covariates
            other_mediators = [m for m in active_all if m != m1]
            beta_m1_direct, _, _ = _estimate_backdoor_effect(
                pair_df, m1, OUTCOME, ["configuration_binary"] + COVARIATES + other_mediators
            )
            nie_primary_direct += alpha_m1 * beta_m1_direct

        # Remainder of NIE flows sequentially through M1 -> M2 -> Y
        nie_sequential_m1_m2 = nie_total - nie_primary_direct

        rows.append({
            "dag": "B",
            "treatment": treatment,
            "outcome": OUTCOME,
            "dropped_mediators": ", ".join(dropped),
            "estimand": "NIE",
            "estimate": nie_total,
            "nie_primary_direct_m1_to_y": nie_primary_direct,
            "nie_sequential_m1_to_m2_to_y": nie_sequential_m1_m2,
            "nde_full": nde_full_val,
            "ate_check": ate_val,
            "active_primary_mediators": ", ".join(active_m1),
            "active_all_mediators": ", ".join(active_all),
            "identified_estimand": identified_str,
            "method": "nested_backdoor.linear_regression",
            **refuters,
        })

    result = pd.DataFrame(rows)
    result.to_csv(outdir / "DAG_B_NIE_dowhy_results.csv", index=False)

    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--data",
        default="../results/average_instance_results.csv",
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

    print("\n=== DAG A ATEs ===")
    ate = run_dag_a_ate(df, outdir)
    print(ate[["treatment", "estimate"]].to_string(index=False))
    print(f"\nFinished. Results are in: {outdir.resolve()}")

    print("\n=== DAG A CATEs ===")
    cate = run_dag_a_CATE(df, outdir)
    print(cate[["treatment", "conditional_estimates"]].to_string(index=False))
    print(f"\nFinished. Results are in: {outdir.resolve()}")
    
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
