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
import networkx as nx

# Compatibility shim for DoWhy on Pandas >= 3.0 (restores positional fallback on Series[int])
_orig_series_getitem = pd.Series.__getitem__

def _compat_series_getitem(self, key):
    try:
        return _orig_series_getitem(self, key)
    except KeyError:
        if isinstance(key, (int, np.integer)) and not isinstance(self.index, pd.RangeIndex):
            return self.iloc[key]
        raise

pd.Series.__getitem__ = _compat_series_getitem

# Compatibility shim for DoWhy on NetworkX >= 3.3
if not hasattr(nx.algorithms, "d_separated"):
    from networkx.algorithms.d_separation import is_d_separator
    nx.algorithms.d_separated = is_d_separator
warnings.filterwarnings("ignore")   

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

MEDIATORS = PRIMARY_MEDIATORS + SECONDARY_MEDIATORS
REFERENCE_TREATMENT = "no_evo"

OUTCOME = "resolved"


# ==============================================================================
# 1. Load & Preprocess Data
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


def dag_a_dot() -> str:
    """Exact DAG A edge list from generate_dags.py."""
    edges = [
        ("configuration_binary", "resolved"),
        ("model", "resolved"),
        ("difficulty", "resolved"),
    ]
    return "digraph {\n" + "\n".join(
        f'  "{u}" -> "{v}";' for u, v in edges
    ) + "\n}"


# def dag_b_dot() -> str:
#     """Exact DAG B edge list from generate_dags.py."""
#     edges = [
#         # Treatment -> primary mediators
#         ("configuration_binary", "n_task_description_edits"),
#         ("configuration_binary", "n_reflection_prompt_edits"),
#         ("configuration_binary", "n_tools_created"),

#         # Primary -> secondary mediators
#         ("n_task_description_edits", "api_calls"),
#         ("n_reflection_prompt_edits", "api_calls"),
#         ("n_tools_created", "n_custom_tool_uses"),
#         ("n_tools_created", "api_calls"),
#         ("n_custom_tool_uses", "api_calls"),

#         # Secondary mediators -> trajectory and outcome
#         ("api_calls", "total_tokens"),
#         ("api_calls", "resolved"),
#         ("total_tokens", "resolved"),
#         ("n_custom_tool_uses", "resolved"),
#         ("n_task_description_edits", "resolved"),
#         ("n_reflection_prompt_edits", "resolved"),

#         # Direct treatment -> outcome
#         ("configuration_binary", "resolved"),

#         # Pre-treatment covariates -> mediators and outcome
#         ("model", "resolved"),
#         ("model", "api_calls"),
#         ("model", "n_tools_created"),
#         ("model", "n_task_description_edits"),
#         ("model", "n_reflection_prompt_edits"),
#         ("difficulty", "resolved"),
#         ("difficulty", "api_calls"),
#         ("difficulty", "n_task_description_edits"),
#         ("difficulty", "n_reflection_prompt_edits"),
#         ("difficulty", "n_tools_created"),
#     ]
#     return "digraph {\n" + "\n".join(
#         f'  "{u}" -> "{v}";' for u, v in edges
#     ) + "\n}"


#This function runs the causal analysis for DAG A, estimating the Average Treatment Effect (ATE) for each treatment in the dataset.
#For this analysis, we compare each configuration against a reference treatment, creating a pair-wise comparison.
#We use the DoWhy library to identify and estimate the causal effect.  
#It saves the results to a CSV file and returns a DataFrame containing the estimates and related information.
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

    df_encoded = build_analysis_dataframe(pd.read_csv(args.data))

    print("Dataset rows:", len(df_encoded))
    print("Observed resolution rate:", df_encoded[OUTCOME].mean())

    # Save the exact graphs as used for identification.
    #(outdir / "dag_a.dot").write_text(dag_a_dot(), encoding="utf-8")
    #(outdir / "dag_b.dot").write_text(dag_b_dot(), encoding="utf-8")

    ate = run_dag_a_ate(df_encoded, outdir)

    print("\n=== DAG A ATEs ===")
    print(ate[["treatment", "estimate"]].to_string(index=False))
    print(f"\nFinished. Results are in: {outdir.resolve()}")


if __name__ == "__main__":
    main()
