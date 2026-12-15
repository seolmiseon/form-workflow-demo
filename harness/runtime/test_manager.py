import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from manager import Manager
from workflow import Workflow


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.m = Manager(self.root / "state.db")

    def tearDown(self):
        self.m.db.close()
        self.temp.cleanup()

    def call(self, action, job="a", actor="central", **kw):
        return self.m.apply(dict(action=action, job=job, actor=actor, **kw))

    def test_distinct_issue_after_recovery_report_gets_one_new_lease(self):
        self.register(); self.call('claim',generation=1)
        first=self.m.incident('a','FIRST','central','first failure')
        self.m.claim_recovery('sol',first)
        self.m.report_recovery('sol',first,'RECOVERED','actual evidence')
        self.m.incident('a','FIRST','central','duplicate')
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],1)
        second=self.m.incident('a','SECOND','central','new independently observed defect')
        self.assertGreater(second,first)
        self.assertEqual(self.m.db.execute('SELECT incident FROM recovery_leases').fetchone()[0],second)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],2)

    def test_old_generation_recovery_retired_without_touching_current(self):
        self.register();self.call('claim',generation=1)
        old=self.m.incident('a','OLD','central','old failure')
        self.m.db.execute("UPDATE jobs SET generation=2 WHERE id='a'")
        current=self.m.incident('a','NEW','central','new failure')
        self.m.retire_obsolete_recoveries();self.m.retire_obsolete_recoveries()
        self.assertEqual(self.m.db.execute('SELECT state FROM recovery_leases WHERE incident=?',(old,)).fetchone()[0],'CANCELLED')
        self.assertEqual(self.m.db.execute('SELECT state FROM outbox WHERE incident=?',(old,)).fetchone()[0],'CANCELLED')
        self.assertEqual(self.m.db.execute('SELECT state FROM recovery_leases WHERE incident=?',(current,)).fetchone()[0],'PENDING')
        self.assertEqual(self.m.job('a')['state'],'RUNNING')
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM events WHERE kind='OBSOLETE_RECOVERY_RETIRED'").fetchone()[0],1)

    def register(self, job="a", **kw):
        owner = kw.pop("owner", "central")
        artifact = self.root / (job + ".py")
        artifact.write_text("value = 1")
        contract = self.root / (job + ".json")
        contract.write_text(json.dumps(dict(schema="local-check-v1", job=job,
            profile="python-syntax-v1", artifact=str(artifact),
            sha256=hashlib.sha256(artifact.read_bytes()).hexdigest())))
        return self.call("register", job, owner=owner, resource="browser", contract=str(contract), **kw)

    def test_owner_cannot_verify_and_changed_artifact_rejected(self):
        self.register()
        self.call("claim", generation=1)
        f = self.root / "a.py"
        result = self.call("submit", generation=1, artifact=str(f))
        with self.assertRaises(ValueError):
            self.call("verify", digest=result["digest"], evidence="read")
        f.write_text("changed")
        with self.assertRaises(ValueError):
            self.call("verify", actor="sol", digest=result["digest"], evidence="read")

    def test_paused_writer_still_blocks_other_writer(self):
        self.register()
        self.register("b")
        self.call("claim", generation=1)
        self.call("pause", actor="sol")
        with self.assertRaises(ValueError):
            self.call("claim", "b", generation=1)

    def test_transfer_preserves_dependency_and_fences_old_owner(self):
        self.register()
        self.register("b", dependency="a")
        self.call("pause", "b", actor="sol")
        with self.assertRaises(ValueError):
            self.call("transfer", "b", actor="sol", newOwner="terra", quiescenceEvidence="worker stopped")
        self.assertEqual(self.m.job("b")["owner"], "central")

    def test_monitor_deduplicates_and_does_not_fake_delivery(self):
        self.register(timeoutSeconds=1)
        self.m.tick(time.time() + 10)
        self.m.tick(time.time() + 20)
        status = self.m.status()
        self.assertEqual(len(status["incidents"]), 1)
        self.assertEqual({r["recipient"] for r in status["outbox"]}, {"sol"})
        self.assertTrue(all(r["state"] == "PENDING" for r in status["outbox"]))
        self.assertEqual(len(status["recovery_leases"]), 1)
        self.assertEqual(status["recovery_leases"][0]["recipient"], "sol")

    def test_one_failure_has_one_primary_lease_and_escalates_once(self):
        self.register(owner="terra", timeoutSeconds=1)
        self.m.tick(time.time() + 10)
        incident = self.m.status()["incidents"][0]["id"]
        first = self.m.apply({"action": "claim_recovery", "actor": "sol", "incident": incident})
        self.assertEqual(first["state"], "LEASED")
        # A duplicate claim returns the same lease, never a second execution.
        again = self.m.apply({"action": "claim_recovery", "actor": "sol", "incident": incident})
        self.assertEqual(again["incident"], incident)
        self.m.apply({"action": "report", "actor": "central", "job": "a",
                      "kind": "SEMANTIC_MISMATCH", "evidence": "reopen evidence differs"})
        self.assertEqual(len(self.m.status()["recovery_leases"]), 1)
        escalated = self.m.apply({"action": "report_recovery", "actor": "sol", "incident": incident,
                                  "outcome": "ESCALATE", "evidence": "repair needs policy judgement"})
        self.assertEqual((escalated["recipient"], escalated["stage"], escalated["state"]),
                         ("central", 1, "PENDING"))
        outbox = {(r["recipient"], r["state"]) for r in self.m.status()["outbox"]}
        self.assertEqual(outbox, {("sol", "ESCALATED"), ("central", "PENDING")})

    def test_role_chain_executor_failure_escalates_to_next_reviewer(self):
        w = Workflow(self.m)
        w.register({'id':'role-chain-recovery','authorization':'user','reviewPolicy':'role-chain','finalSubmit':False,
                    'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'recover editor'}]})
        # This unit isolates recovery routing; normal role-chain execution
        # dispatch is covered by workflow tests.
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?", ('role-chain-recovery:prepare',))
        incident = self.m.incident('role-chain-recovery:prepare','EDITOR_TIMEOUT','terra','preserved editor unreadable')
        lease = self.m.claim_recovery('terra',incident)
        self.assertEqual((lease['recipient'],lease['state']),('terra','LEASED'))
        escalated = self.m.report_recovery('terra',incident,'ESCALATE','same editor needs independent diagnosis')
        self.assertEqual((escalated['recipient'],escalated['stage'],escalated['state']),('central',1,'PENDING'))

    def test_expired_lease_escalates_and_recovery_report_is_not_completion(self):
        self.register(owner="terra", timeoutSeconds=1)
        self.m.tick(time.time() + 10)
        incident = self.m.status()["incidents"][0]["id"]
        lease = self.m.apply({"action": "claim_recovery", "actor": "sol", "incident": incident})
        self.m.tick(lease["deadline"] + 1)
        escalated = self.m.status()["recovery_leases"][0]
        self.assertEqual((escalated["recipient"], escalated["state"]), ("central", "PENDING"))
        self.m.apply({"action": "claim_recovery", "actor": "central", "incident": incident})
        reported = self.m.apply({"action": "report_recovery", "actor": "central", "incident": incident,
                                 "outcome": "RECOVERED", "evidence": "new evidence prepared"})
        self.assertEqual(reported["state"], "RECOVERY_REPORTED")
        self.assertEqual(self.m.job("a")["state"], "READY")

    def test_syntax_check_does_not_release_dependency(self):
        self.register()
        self.call("claim", generation=1)
        f = self.root / "a.py"
        result = self.call("submit", generation=1, artifact=str(f))
        self.call("verify", actor="sol", generation=1)
        self.assertEqual(self.m.job("a")["state"], "CHECKED")
        self.assertEqual(self.register("b", dependency="a")["state"], "WAITING")

    def test_harness_inbox_ingested_without_application_execution(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "signal.json").write_text(json.dumps({
            "status": "UNTRIAGED", "source": {"contractPath": "draft-contract"}}))
        self.m.ingest(inbox)
        self.m.ingest(inbox)
        state = self.m.status()
        self.assertEqual(len(state["incidents"]), 1)
        self.assertEqual(state["jobs"][0]["state"], "PAUSED")
        self.assertEqual(len(state["outbox"]), 1)


if __name__ == "__main__":
    unittest.main()
