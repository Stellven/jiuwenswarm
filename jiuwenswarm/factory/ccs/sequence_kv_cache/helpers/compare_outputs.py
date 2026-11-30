"""Compare captured greedy stdout byte for byte across stock, gate-unset and gate-set runs."""
import argparse
import hashlib
import json
from pathlib import Path


def compare(paths):
    blobs = {str(path): path.read_bytes() for path in paths}
    first = next(iter(blobs.values()))
    report = {"files": {}, "identical": True}
    for name, data in blobs.items():
        offset = next((i for i, (a, b) in enumerate(zip(first, data)) if a != b), None)
        if offset is None and len(data) != len(first):
            offset = min(len(data), len(first))
        report["files"][name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                 "first_difference": offset}
        report["identical"] &= offset is None
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stdout", type=Path, nargs="+",
                        help="Captured stdout files, stock first, then the candidate arms")
    args = parser.parse_args()
    if len(args.stdout) < 2:
        parser.error("give at least two files")
    try:
        report = compare(args.stdout)
    except OSError as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
    return int(not report["identical"])


if __name__ == "__main__":
    raise SystemExit(main())
