"""Operator-only: record the project of assets that have none.

Reads one JSON object per line from stdin, made from the product's own records::

    {"asset_id": "...", "project_ids": ["..."], "allowed_uploader_ids": ["..."]}

Usage, in the API container::

    python -m app.cli.assign_asset_projects < usage.jsonl            # report only
    python -m app.cli.assign_asset_projects --apply < usage.jsonl    # record them

Assets that need a person to look are listed and left alone. After checking one, add
``"reviewed": true`` to its line to skip the uploader and label comparison.
"""

import argparse
import sys
from collections import Counter
from typing import List, Optional

from app.commands.assets.assign_asset_projects_command import (
    AssignAssetProjectsCommand,
)
from app.db import session_scope
from app.schemas.project_assignment import AssetUsage, AssignmentOutcome


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="Record the projects.")
    args = parser.parse_args(argv)

    # Every line is checked before anything is written.
    usages = [
        AssetUsage.model_validate_json(line) for line in sys.stdin if line.strip()
    ]
    with session_scope() as db:
        results = AssignAssetProjectsCommand(db).execute(usages, apply=args.apply)

    for result in results:
        if result.outcome != AssignmentOutcome.ALREADY_SET:
            print(
                f"{result.outcome} asset={result.asset_id} project={result.project_id}"
            )
    counts = Counter(result.outcome for result in results)
    print(", ".join(f"{outcome}: {counts[outcome]}" for outcome in AssignmentOutcome))
    print("applied" if args.apply else "report only; run with --apply to record them")
    return 0


if __name__ == "__main__":
    sys.exit(main())
