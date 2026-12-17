"""Convert a raw legacy JSONL export to canonical native ACL records.

Usage: python -m openviking.storage.acl_migration INPUT.jsonl OUTPUT.jsonl
The output is intended for a separate collection/model before switching reads.
"""

import argparse
import json
import os
from pathlib import Path

from openviking.storage.acl import convert_legacy_acl_records


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.input.open(encoding="utf-8") as source:
        records = [json.loads(line) for line in source if line.strip()]
    converted = convert_legacy_acl_records(records)
    # Validate the entire snapshot before creating a new output file.
    content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in converted)
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as target:
        target.write(content)


if __name__ == "__main__":
    main()
