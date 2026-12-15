import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from manager import Manager


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.m = Manager(self.root / "db")
        self.file = self.root / "a.py"
        self.file.write_text("x = 1")
        self.contract = self.root / "contract.json"
        self.data = dict(schema="local-check-v1", job="a", profile="python-syntax-v1",
                         artifact=str(self.file),
                         sha256=hashlib.sha256(self.file.read_bytes()).hexdigest())
        self.contract.write_text(json.dumps(self.data))

    def tearDown(self):
        self.m.db.close()
        self.temp.cleanup()

    def call(self, action, **kw):
        return self.m.apply(dict(actor="sol" if action == "verify" else "central",
                                 action=action, job="a", **kw))

    def ready(self):
        self.call("register", owner="central", resource="fixture", contract=str(self.contract))
        self.call("claim", generation=1)
        self.call("submit", generation=1, artifact=str(self.file))

    def test_literal_pass_without_contract_rejected(self):
        self.call("register", owner="central", resource="fixture")
        self.call("claim", generation=1)
        with self.assertRaises(ValueError):
            self.call("submit", generation=1, artifact=str(self.file))

    def test_other_job_contract_rejected(self):
        self.data["job"] = "other"
        self.contract.write_text(json.dumps(self.data))
        with self.assertRaises(ValueError):
            self.ready()

    def test_wrong_artifact_rejected(self):
        self.call("register", owner="central", resource="fixture", contract=str(self.contract))
        self.call("claim", generation=1)
        other = self.root / "other.py"
        other.write_text("x=1")
        with self.assertRaises(ValueError):
            self.call("submit", generation=1, artifact=str(other))

    def test_changed_artifact_rejected(self):
        self.ready()
        self.file.write_text("x=2")
        with self.assertRaises(ValueError):
            self.call("verify", generation=1, evidence="PASS")

    def test_changed_contract_rejected(self):
        self.ready()
        self.contract.write_text(json.dumps(self.data) + "\n")
        with self.assertRaises(ValueError):
            self.call("verify", generation=1)

    def test_stale_generation_rejected(self):
        self.ready()
        with self.assertRaises(ValueError):
            self.call("verify", generation=0, evidence="PASS")

    def test_actual_verifier_failure_not_overridden_by_literal(self):
        self.file.write_text("def broken(")
        self.data["sha256"] = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.contract.write_text(json.dumps(self.data))
        self.ready()
        with self.assertRaises(ValueError):
            self.call("verify", generation=1, evidence="PASS")
        self.assertEqual(self.m.job("a")["state"], "REVIEW")

    def test_success_records_computed_result_not_caller_claim(self):
        self.ready()
        result = self.call("verify", generation=1, evidence="I claim production complete")
        proof = json.loads(result["check_result"])
        self.assertEqual(result["state"], "CHECKED")
        self.assertEqual(proof["scope"], "syntax-only")
        self.assertEqual(proof["exitCode"], 0)
        self.assertNotIn("I claim", result["check_result"])

    def test_forged_delivery_and_transfer_rejected(self):
        self.ready()
        for action, values in (
            ("ack_dispatch", dict(message=1, receipt="delivered")),
            ("transfer", dict(newOwner="terra", quiescenceEvidence="stopped"))):
            with self.assertRaises(ValueError):
                self.call(action, **values)


if __name__ == "__main__":
    unittest.main()
