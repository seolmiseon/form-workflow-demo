"""Read-only bounded session observation. Tool activity is NOT completion."""
import argparse
import hashlib
import json
from pathlib import Path


def observe(session, turn, markers, max_bytes=4 * 1024 * 1024):
    path = Path(session).resolve(strict=True)
    size = path.stat().st_size
    offset = max(0, size - max_bytes)
    with path.open("rb") as stream:
        stream.seek(offset)
        if offset:
            stream.readline()
        raw = stream.read(max_bytes)
    calls, outputs = {}, set()
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        p = row.get("payload", {})
        if row.get("type") != "response_item":
            continue
        if p.get("type") in ("function_call_output", "custom_tool_call_output"):
            outputs.add(p.get("call_id"))
        metadata = p.get("internal_chat_message_metadata_passthrough", {})
        if metadata.get("turn_id") != turn:
            continue
        if p.get("type") not in ("function_call", "custom_tool_call"):
            continue
        content = p.get("arguments", p.get("input", ""))
        # This only establishes matching tool activity, not successful execution.
        if markers and all(marker in content for marker in markers):
            calls[p["call_id"]] = {"callId": p["call_id"], "tool": p.get("name"),
                                  "timestamp": row.get("timestamp")}
    for call in calls.values():
        call["outputObserved"] = call["callId"] in outputs
    return {"schema": "session-activity-v1", "observerVersion": 1,
            "markers": list(markers),
            "markerSha256": hashlib.sha256(json.dumps(list(markers), ensure_ascii=False).encode("utf-8")).hexdigest(),
            "session": str(path), "turn": turn,
            "status": "MATCHING_TOOL_ACTIVITY" if calls else "UNCONFIRMED",
            "completionVerified": False, "calls": list(calls.values()),
            "boundedTail": True, "offset": offset, "observedBytes": len(raw),
            "observationSha256": hashlib.sha256(raw).hexdigest()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", required=True)
    parser.add_argument("--turn", required=True)
    parser.add_argument("--marker", action="append", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = observe(args.session, args.turn, args.marker)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(result["status"])
