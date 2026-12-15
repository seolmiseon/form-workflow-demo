"""Execution-to-review gate. Assignment is not dispatch or completion."""
import hashlib
import json
from pathlib import Path
from evidence import digest
from observe_session import observe

from role_routing import THREADS
from role_routing import SESSION_ROOT


def evaluate(row, command):
    # Marker-matched session activity cannot establish implementation execution.
    # Keep assignment disabled until a supervisor-generated execution receipt is
    # bound to this job/generation/command and independently checked.
    raise ValueError("automatic review assignment disabled: trusted execution receipt adapter required")


def _evaluate_activity_candidate(row, command):
    if command["actor"] != row["owner"] or command.get("generation") != row["generation"]:
        raise ValueError("execution owner/generation mismatch")
    if row["state"] != "REVIEW" or not row["contract"]:
        raise ValueError("registered submitted work required")
    contract = Path(row["contract"])
    if digest(contract) != row["contract_digest"]:
        raise ValueError("changed contract")
    data = json.loads(contract.read_text(encoding="utf-8-sig"))
    # Purpose comes from the pre-bound contract, not a post-execution claim.
    if data.get("purpose") != "implementation":
        raise ValueError("review/unknown purpose cannot generate another review")
    if data.get("job") != row["id"] or str(Path(data["artifact"]).resolve()) != row["artifact"]:
        raise ValueError("job/artifact mismatch")
    current = digest(row["artifact"])
    if current != row["digest"] or current != data.get("sha256"):
        raise ValueError("changed artifact")
    session = Path(command["session"]).resolve(strict=True)
    if not session.is_relative_to(SESSION_ROOT.resolve()) or THREADS[row["owner"]] not in session.name:
        raise ValueError("untrusted or wrong peer session")
    # The turn is fixed in the contract before submission.
    turn = data.get("executionTurn")
    if not turn or command.get("turn") != turn:
        raise ValueError("execution turn mismatch")
    observation = observe(session, turn, [row["id"], Path(row["artifact"]).name])
    if not any(call["outputObserved"] for call in observation["calls"]):
        raise ValueError("no job-bound tool output observed")
    identity = json.dumps([row["id"], row["generation"], current, row["contract_digest"]])
    return {
        "assignmentKey": hashlib.sha256(identity.encode()).hexdigest(),
        "job": row["id"], "generation": row["generation"], "sha256": current,
        "reviewers": [peer for peer in THREADS if peer != row["owner"]],
        "observation": observation, "status": "READY_TO_DISPATCH",
        "completionVerified": False}
