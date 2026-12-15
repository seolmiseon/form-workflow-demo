"""Build and verify a dynamic candidate-review contract.

No expected count is accepted from callers. The source ID set is the contract.
"""
import argparse
import hashlib
import json
from pathlib import Path


def load_ids(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    values = data.keys() if isinstance(data, dict) else data
    if not isinstance(values, (list, tuple, set, type({}.keys()))):
        raise ValueError("candidate source must be a JSON object or array")
    ids = [str(value).strip() for value in values]
    if not ids or any(not value for value in ids):
        raise ValueError("candidate source contains an empty ID")
    return sorted(set(ids))


def build(source, output):
    raw = source.read_bytes()
    ids = load_ids(source)
    manifest = {
        "schemaVersion": 1,
        "source": {
            "path": str(source.resolve()),
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
        "candidateIdField": "id",
        "candidateCount": len(ids),
        "candidateIds": ids,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def decision_rows(path):
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    data = json.loads(text)
    return data if isinstance(data, list) else data.get("decisions", [])


def verify(manifest_path, decisions_path):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    expected = set(map(str, manifest["candidateIds"]))
    rows = decision_rows(decisions_path)
    allowed = {"PASS", "EXCLUDE", "BLOCKED"}
    seen, duplicates, invalid = set(), set(), []
    for row in rows:
        candidate = str(row.get("id", "")).strip()
        status = str(row.get("status", "")).upper()
        if not candidate or status not in allowed:
            invalid.append({"id": candidate, "status": status})
            continue
        if candidate in seen:
            duplicates.add(candidate)
        seen.add(candidate)
    result = {
        "valid": not (expected - seen or seen - expected or duplicates or invalid),
        "expectedCount": len(expected),
        "decidedCount": len(seen & expected),
        "missingIds": sorted(expected - seen),
        "extraIds": sorted(seen - expected),
        "duplicateIds": sorted(duplicates),
        "invalidRows": invalid,
    }
    return result


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("build")
    make.add_argument("--source", type=Path, required=True)
    make.add_argument("--output", type=Path, required=True)
    check = sub.add_parser("verify")
    check.add_argument("--manifest", type=Path, required=True)
    check.add_argument("--decisions", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "build":
        result = build(args.source, args.output)
    else:
        result = verify(args.manifest, args.decisions)
    print(json.dumps(result, ensure_ascii=False))
    if args.command == "verify" and not result["valid"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
