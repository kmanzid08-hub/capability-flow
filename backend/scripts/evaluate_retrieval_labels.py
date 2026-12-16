"""Evaluate an authorized retrieval export against independent human judgments.

Run from backend: python -m scripts.evaluate_retrieval_labels export.json labels.json
Labels: {"role UUID": {"consultant UUID": true, "other consultant UUID": false}}
Or use review_labels from the exported review package. Null means unreviewed.
The role title format remains supported for older exports.
"""
import argparse
import json
import uuid
from pathlib import Path

from app.services.consultant_retrieval import labeled_retrieval_metrics


def evaluate(export: dict, labels: dict) -> list[dict]:
    if "review_labels" in labels:
        if labels.get("analysis_id") != export.get("analysis_id"):
            raise ValueError("Labels belong to a different analysis")
        labels = labels["review_labels"]
    rows = []
    for role in export["roles"]:
        judgments = labels.get(role.get("role_id"), labels.get(role["role"], {}))
        if not judgments:
            continue
        if any(value is not None and type(value) is not bool for value in judgments.values()):
            raise ValueError("Labels must be JSON booleans or null")
        truth = {uuid.UUID(key): value for key, value in judgments.items() if value is not None}
        if not truth:
            continue
        rankings = dict(role["benchmark"])
        for trial in role.get("weight_trials") or []:
            weight = float(trial["max_semantic_weight"])
            rankings[f"semantic_weight_{weight:g}"] = trial["ranking"]
        for method, ordered in rankings.items():
            ranking = [uuid.UUID(value) for value in ordered]
            if len(ranking) != len(set(ranking)):
                raise ValueError(f"Duplicate candidate in {method} ranking")
            for k in (10, 25, 50):
                counts = labeled_retrieval_metrics(ranking, truth, k)
                judged = counts["judged_retrieved"]
                relevant = counts["total_relevant"]
                rows.append({
                    "role_id": role.get("role_id"),
                    "role": role["role"], "method": method, "k": k,
                    **counts,
                    "judgment_coverage": (
                        judged / counts["retrieved"] if counts["retrieved"] else None
                    ),
                    "judged_precision": counts["relevant_retrieved"] / judged if judged else None,
                    "judged_recall": counts["relevant_retrieved"] / relevant if relevant else None,
                })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("labels", type=Path)
    args = parser.parse_args()
    result = evaluate(
        json.loads(args.export.read_text()), json.loads(args.labels.read_text()),
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
