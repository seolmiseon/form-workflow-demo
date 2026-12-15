from types import SimpleNamespace
"""Production boundary tests: no fixture wrappers or mocked scope checks."""
import json
import unittest
from datetime import datetime, timezone
import test_workflow as fixtures

class ScopeTests(unittest.TestCase):
    setUp=fixtures.WorkflowTests.setUp
    tearDown=fixtures.WorkflowTests.tearDown
    observed_result=fixtures.WorkflowTests.observed_result
    def add(self,actor='sol',turn='ordinary'):
        p=self.m.peer_reviews()
        return p.tx(lambda:p.enqueue(actor,turn,[{'callId':'tool','timestamp':datetime.now(timezone.utc).isoformat()}]))
    def test_ordinary_tool_turn_and_execution_marker_are_not_authorization(self):
        p=self.m.peer_reviews()
        p.mark_turn('sol','ordinary','execution','user asked a question')
        self.assertIsNone(self.add())
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM work').fetchone()[0],0)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM reviews').fetchone()[0],0)
    def test_running_job_alone_does_not_collect_other_turns(self):
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
        self.w.claim('sol','approved:draft')
        self.w.finish('sol','approved:draft','bound',[str(self.file)])
        self.assertIsNone(self.add(turn='other'))
        self.assertIsNone(self.add(actor='terra',turn='bound'))
        self.assertIsNotNone(self.add(turn='bound'))
    def test_old_generation_and_paused_intent_are_not_collected(self):
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
        self.w.claim('sol','approved:draft');self.w.finish('sol','approved:draft','bound',[str(self.file)])
        self.m.db.execute("UPDATE jobs SET generation=generation+1 WHERE id='approved:draft'")
        self.assertIsNone(self.add(turn='bound'))
        self.m.db.execute("UPDATE jobs SET generation=generation-1,state='PAUSED' WHERE id='approved:draft'")
        self.assertIsNone(self.add(turn='bound'))
    def test_unscoped_next_creates_no_run_even_with_backlog(self):
        p,work,v=self.observed_result()
        before=self.m.db.execute('SELECT COUNT(*) FROM reviews').fetchone()[0]
        with self.assertRaises(ValueError):p.next('central','poll')
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM review_runs').fetchone()[0],0)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM reviews').fetchone()[0],before)
    def test_exact_old_backlog_is_preserved_but_ineligible(self):
        p=self.m.peer_reviews()
        self.m.db.execute("INSERT INTO work(id,actor,turn,version,evidence,created) VALUES('old','sol','legacy','v','[]',0)")
        self.m.db.execute("INSERT INTO reviews(work,reviewer) VALUES('old','central')")
        with self.assertRaises(ValueError):p.next('central','poll','old')
        self.assertEqual(self.m.db.execute("SELECT state FROM reviews WHERE work='old'").fetchone()[0],'PENDING')
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM review_runs').fetchone()[0],0)
    def test_current_assignment_required_even_for_existing_claim(self):
        p,work,v=self.observed_result();p.next('central','review',work)
        self.m.db.execute("UPDATE jobs SET generation=generation+1 WHERE id='approved:draft'")
        with self.assertRaises(ValueError):p.next('central','review',work)
        with self.assertRaises(ValueError):p.verdict('central',work,v,'PASS',{'checked':['file'],'reason':'stale'})
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM review_runs').fetchone()[0],1)
    def test_missing_review_assignment_blocks_exact_work(self):
        p,work,v=self.observed_result()
        self.m.db.execute("DELETE FROM workflow_delivery WHERE recipient='central'")
        with self.assertRaises(ValueError):p.next('central','r',work)
    def test_role_chain_has_zero_peer_rows_and_releases_named_successor(self):
        plan={**self.plan,'reviewPolicy':'role-chain'}
        self.m.db.execute('UPDATE workflow_plans SET body=?',(json.dumps(plan),))
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
        self.w.claim('sol','approved:draft')
        self.w.finish('sol','approved:draft','bound',[str(self.file)])
        self.add(turn='bound');self.w.reconcile()
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM reviews').fetchone()[0],0)
        self.assertEqual(self.m.job('approved:review')['state'],'READY')
        recipients=[r[0] for r in self.m.db.execute("SELECT recipient FROM workflow_delivery WHERE state='PENDING' AND job='approved:review'")]
        self.assertEqual(recipients,['central'])
    def test_scan_does_not_collect_unbound_completed_tools(self):
        p=self.m.peer_reviews();session=self.file.with_name('session.jsonl');session.write_text('')
        p.scan({'sol':session})
        rows=[{'type':'response_item','payload':{'type':'custom_tool_call','call_id':'one','name':'exec','input':'read status','internal_chat_message_metadata_passthrough':{'turn_id':'unbound'}}},
              {'type':'event_msg','payload':{'type':'task_complete','turn_id':'unbound'}}]
        session.write_text(''.join(json.dumps(r)+'\n' for r in rows));p.scan({'sol':session})
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM calls').fetchone()[0],1)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM work').fetchone()[0],0)

if __name__=='__main__':unittest.main()
