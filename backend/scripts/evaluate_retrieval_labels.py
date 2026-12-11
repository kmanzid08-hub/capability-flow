"""Evaluate an authorized retrieval export against independent human judgments.

Run from backend: python -m scripts.evaluate_retrieval_labels export.json labels.json
Labels: {"role title": {"consultant UUID": true, "other consultant UUID": false}}
Unreviewed candidates must be omitted, not marked false.
"""
import argparse
import json
import uuid
from pathlib import Path

from app.services.consultant_retrieval import labeled_retrieval_metrics


def evaluate(export: dict, labels: dict) -> list[dict]:
    rows = []
    for role in export["roles"]:
        judgments = labels.get(role["role"], {})
        if not judgments:
            continue
        if any(type(value) is not bool for value in judgments.values()):
            raise ValueError("Labels must be JSON booleans")
        truth = {uuid.UUID(key): value for key, value in judgments.items()}
        for method in ("lexical", "hybrid", "semantic"):
            if method not in role["benchmark"]:
                continue
            ranking = [uuid.UUID(value) for value in role["benchmark"][method]]
            for k in (10, 25, 50):
                counts = labeled_retrieval_metrics(ranking, truth, k)
                judged = counts["judged_retrieved"]
                relevant = counts["total_relevant"]
                rows.append({
                    "role": role["role"], "method": method, "k": k,
                    **counts,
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
