import json
import tempfile
import unittest
from pathlib import Path
from observe_session import observe
from manager import Manager


class Tests(unittest.TestCase):
    def test_outbox_requires_matching_recipient_and_job(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            session = root / "rollout-d5669a38-93a6-52f2-914e-3b493fcbd92c.jsonl"
            rows = [
                dict(type="response_item",payload=dict(type="custom_tool_call",
                    call_id="call",name="exec",input="job-a run-test",
                    internal_chat_message_metadata_passthrough={"turn_id":"turn"})),
                dict(type="response_item",payload=dict(type="custom_tool_call_output",call_id="call"))]
            session.write_text("\n".join(map(json.dumps,rows)))
            spec = root / "spec.json"
            manager = Manager(root / "db")
            try:
                manager.apply(dict(actor="central", action="register", job="job-a",
                    owner="central", resource="fixture", timeoutSeconds=1))
                manager.tick(99999999999)
                entry = dict(job="job-a",outboxId=1,session=str(session),
                             turn="turn",markers=["job-a","run-test"])
                spec.write_text(json.dumps([entry]))
                manager.observe_sessions(spec)
                self.assertEqual(manager.status()["outbox"][0]["state"],"PEER_TOOL_ACTIVITY")
                self.assertEqual(manager.job("job-a")["state"],"READY")
                # New observation so deduplication does not conceal a bad binding.
                manager.apply(dict(actor="central", action="register", job="job-b",
                    owner="central", resource="fixture-b", timeoutSeconds=1))
                manager.tick(99999999999)
                entry.update(job="job-b", outboxId=1, markers=["job-b"])
                spec.write_text(json.dumps([entry]))
                with self.assertRaises(ValueError):
                    manager.observe_sessions(spec)
            finally:
                manager.db.close()

    def test_prose_unrelated_turn_and_missing_output_do_not_prove_completion(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            p = Path(tmp) / "session.jsonl"
            def call(turn, ident):
                return dict(type="response_item", payload=dict(type="custom_tool_call",
                    call_id=ident, name="exec", input="test_target.py",
                    internal_chat_message_metadata_passthrough={"turn_id":turn}))
            rows = [dict(type="response_item",payload=dict(type="message",text="test_target.py completed")),
                    call("other","bad"),call("wanted","good"),
                    dict(type="response_item",payload=dict(type="custom_tool_call_output",call_id="bad"))]
            p.write_text("\n".join(map(json.dumps, rows)))
            result = observe(p,"wanted",["test_target.py"])
            self.assertEqual(len(result["calls"]),1)
            self.assertEqual(result["markers"],["test_target.py"])
            self.assertEqual(result["observerVersion"],1)
            self.assertEqual(len(result["markerSha256"]),64)
            self.assertFalse(result["calls"][0]["outputObserved"])
            self.assertFalse(result["completionVerified"])
            self.assertEqual(observe(p,"absent",["test_target.py"])["status"],"UNCONFIRMED")


if __name__ == "__main__":
    unittest.main()
