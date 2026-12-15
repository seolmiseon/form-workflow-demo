"""Run a fixed local check; never accept caller-supplied PASS or commands.

This profile checks Python syntax only. It cannot approve browser saves,
semantic correctness, or production recovery.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def bind(contract_path, job):
    path = Path(contract_path).resolve(strict=True)
    contract = json.loads(path.read_text(encoding="utf-8-sig"))
    if contract.get("schema") != "local-check-v1" or contract.get("job") != job:
        raise ValueError("contract/job mismatch")
    if contract.get("profile") not in ("python-syntax-v1", "loop-runtime-regression-v1"):
        raise ValueError("unsupported verifier; cannot declare completion")
    artifact = Path(contract["artifact"]).resolve(strict=True)
    if artifact.suffix != ".py" or digest(artifact) != contract.get("sha256"):
        raise ValueError("artifact type/hash mismatch")
    if contract["profile"] == "loop-runtime-regression-v1":
        root = Path(__file__).resolve().parent
        if artifact != root / "manager.py":
            raise ValueError("runtime profile requires actual manager.py")
        expected = {name: digest(root / name) for name in
                    ("manager.py", "evidence.py", "test_manager.py", "test_evidence.py")}
        if contract.get("inputs") != expected:
            raise ValueError("runtime verifier/input hashes mismatch")
    return str(path), digest(path), str(artifact)


def check(row, reviewer):
    path, contract_hash, artifact = bind(row["contract"], row["id"])
    if contract_hash != row["contract_digest"] or artifact != row["artifact"]:
        raise ValueError("changed contract or unrelated artifact")
    before = digest(artifact)
    if before != row["digest"]:
        raise ValueError("artifact changed since submission")
    # No shell, no imports/execution of the submitted code, no caller command.
    profile = json.loads(Path(path).read_text(encoding="utf-8-sig"))["profile"]
    command = [sys.executable, "-I", "-c",
         "import ast,pathlib,sys; ast.parse(pathlib.Path(sys.argv[1]).read_bytes())",
         artifact]
    scope = "syntax-only"
    if profile == "loop-runtime-regression-v1":
        command = [sys.executable, "-m", "unittest", "test_manager", "test_evidence"]
        scope = "local-runtime-regression-only"
    result = subprocess.run(command, cwd=Path(__file__).resolve().parent,
                            capture_output=True, timeout=60)
    if result.returncode != 0:
        raise ValueError("syntax verifier failed")
    if digest(artifact) != before or digest(path) != contract_hash:
        raise ValueError("input changed during check")
    bind(path, row["id"])  # recheck verifier and test hashes after execution
    return dict(profile=profile, scope=scope,
                job=row["id"], generation=row["generation"], reviewer=reviewer,
                artifact=artifact, sha256=before, contractSha256=contract_hash,
                exitCode=result.returncode,
                outputSha256=hashlib.sha256(result.stdout + result.stderr).hexdigest())
