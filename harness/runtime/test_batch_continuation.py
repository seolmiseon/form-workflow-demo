import json, tempfile, time, unittest
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from manager import Manager
from workflow import Workflow
from batch_continuation import Continuation
from outbox_adapter import THREADS
from unittest.mock import patch

class BatchTests(unittest.TestCase):
    def setUp(self):
        self.gate=patch('batch_continuation.verify_platform_completion',return_value={'valid':True})
        self.gate.start(); self.addCleanup(self.gate.stop)
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root=Path(self.tmp.name);self.m=Manager(self.root/'db');self.w=Workflow(self.m)
        self.w.register({'id':'b','authorization':'user','reviewPolicy':'role-chain','finalSubmit':False,'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'two companies'}]})
        self.sent=[]
        self.w.dispatch(run=self.dispatch_stub)
        self.w.claim('terra','b:prepare')
        self.file=self.root/'manifest';self.file.write_text(json.dumps({'companies':['one','two']}))
        self.c=Continuation(self.m);self.c.enroll('b:prepare',self.file,['one','two'])
        self.session=self.root/'session';self.sessions={'terra':self.session}
        self.now=time.time()+100;self.event('task_complete',self.now-70)
        self.sent=[]
    def tearDown(self): self.m.db.close();self.tmp.cleanup()
    def dispatch_stub(self,cmd,**kwargs):
        self.sent.append(cmd);return SimpleNamespace(returncode=0,stdout='queued',stderr='')
    def event(self,state,at,turn='t'):
        self.session.write_text(json.dumps({'type':'event_msg','timestamp':datetime.fromtimestamp(at,timezone.utc).isoformat(),'payload':{'type':state,'turn_id':turn}})+'\n')
    def tick(self,**kw): return self.c.tick(self.sessions,run=self.dispatch_stub,now=self.now,**kw)
    def test_ended_unfinished_resumes_only_owner_once(self):
        self.tick();self.tick();self.assertEqual(len(self.sent),1)
        self.assertIn(THREADS['terra'],self.sent[0]);self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM reviews').fetchone()[0],0)

    def test_restart_sends_only_changed_attachment(self):
        import hashlib
        import uuid
        names = [uuid.uuid4().hex for _ in range(2)]
        job = 'b:prepare'
        def attachment(name):
            file = self.root / name
            file.write_bytes(name.encode())
            return {'path': str(file), 'sha256': hashlib.sha256(file.read_bytes()).hexdigest()}
        rows = [dict(company=name, resumeId=str(i+1), portfolio=attachment(name))
                for i, name in enumerate(names)]
        def enroll():
            self.m.db.execute('UPDATE jobs SET generation=generation+1 WHERE id=?',(job,))
            file = self.root / str(self.m.job(job)['generation'])
            file.write_text(json.dumps({'companies':rows}))
            self.c.enroll(job,file,names)
        enroll()
        for name in names:
            self.c.checkpoint('terra',job,name,'VERIFIED',[str(self.session)],'saved')
        rows[1]['portfolio'] = attachment('replacement')
        enroll()
        def restart():
            self.m.db.close()
            self.m = Manager(self.root/'db')
            self.c = Continuation(self.m)
        restart()
        self.tick()
        restart()
        self.tick()
        self.assertEqual(len(self.sent),1)
        message = self.sent[0][-1]
        self.assertNotIn(names[0],message)
        plan = json.loads(message.split('Pending work: ')[1].split('. Stale company')[0])
        self.assertEqual(plan,{names[1]: {'resumeId':'2','replaceOnly':{'portfolio':rows[1]['portfolio']}}})

    def test_live_step_timeout_routes_once_to_central(self):
        self.event('task_started',self.now-20)
        generation=self.m.job('b:prepare')['generation']
        args=('terra','b:prepare',generation,'one','save','body entered')
        self.c.progress(*args,'editor shows pending save')
        first=self.c.latest_progress('b:prepare',generation)
        self.c.progress(*args,'same editor reopened')
        self.assertEqual(self.c.latest_progress('b:prepare',generation)['id'],first['id'])
        self.now=first['at']+179
        self.tick()
        self.assertFalse(self.m.db.execute('SELECT 1 FROM recovery_leases').fetchone())
        self.now+=1
        self.tick();self.tick()
        rows=self.m.db.execute('SELECT recipient FROM recovery_leases').fetchall()
        self.assertEqual([r[0] for r in rows],['central'])
        self.assertEqual(self.m.db.execute("SELECT count(*) FROM events WHERE kind='PREPARE_STEP_STALLED'").fetchone()[0],1)
        self.assertFalse(self.sent)
    def test_blocked_only_exit_is_observed_once_without_dispatch_or_reopening(self):
        row=self.m.db.execute("SELECT items FROM prepare_batches WHERE job='b:prepare'").fetchone()
        items=json.loads(row['items'])
        for item in items.values(): item['state']='BLOCKED'
        self.m.db.execute("UPDATE prepare_batches SET items=? WHERE job='b:prepare'",(json.dumps(items),))
        self.tick();self.tick()
        self.assertFalse(self.sent)
        events=self.m.db.execute("SELECT detail FROM events WHERE kind='PREPARE_BLOCKED_EXIT'").fetchall()
        self.assertEqual(len(events),1)
        self.assertEqual(set(json.loads(events[0]['detail'])['blocked']),{'one','two'})
        self.assertEqual(self.m.job('b:prepare')['state'],'RUNNING')
    def test_login_wait_does_not_wake_model_and_ready_resumes_once(self):
        with patch('batch_continuation.environment',return_value={'ready':False,'category':'LOGIN_REQUIRED'}):
            self.tick();self.tick();self.assertFalse(self.sent)
            self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM events WHERE kind='PREPARE_ENVIRONMENT_WAIT'").fetchone()[0],1)
        with patch('batch_continuation.environment',return_value={'ready':True,'category':'READY'}):
            self.tick();self.tick();self.assertEqual(len(self.sent),1)

    def test_active_turn_no_dispatch(self):
        self.event('task_started',self.now-70);self.tick();self.assertFalse(self.sent)
    def test_missing_enrollment_cannot_finish(self):
        self.m.db.execute('DELETE FROM prepare_batches')
        with self.assertRaisesRegex(ValueError,'prepare batch missing'):
            self.w.finish('terra','b:prepare','t',[str(self.file)])
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM workflow_results').fetchone()[0],0)
    def test_existing_manifest_is_adopted_before_finish(self):
        import hashlib
        self.m.db.execute('DELETE FROM prepare_batches')
        manifest=self.root/'release-manifest.json'
        manifest.write_text(json.dumps({'applications':[{'resume':str(self.root/'company'/'resume.md'),'contentVerdict':'PASS'}]}))
        self.m.db.execute("INSERT INTO jobs(id,owner,state,resource,deadline) VALUES('parent','central','HANDED_OFF','parent',0)")
        self.m.db.execute("INSERT INTO workflow_stages(job,plan,ordinal,spec,files) VALUES('parent','b',-1,?,?)",(json.dumps({'kind':'final-review'}),json.dumps([{'path':str(manifest),'sha256':hashlib.sha256(manifest.read_bytes()).hexdigest()}])))
        self.m.db.execute("UPDATE jobs SET dependency='parent' WHERE id='b:prepare'")
        with self.assertRaisesRegex(ValueError,'prepare batch missing'):
            self.w.finish('terra','b:prepare','t',[str(self.file)])
        # Enrollment remains in the existing collector path, outside finish.
        self.c.adopt_registered()
        with self.assertRaisesRegex(ValueError,'unfinished prepare company'):
            self.w.finish('terra','b:prepare','t',[str(self.file)])
        self.c.checkpoint('terra','b:prepare','company','VERIFIED',[str(self.file)],'saved and reopened')
        self.w.finish('terra','b:prepare','t',[str(self.file)])
    def test_final_review_company_list_is_adopted(self):
        import hashlib
        self.m.db.execute('DELETE FROM prepare_batches')
        manifest=self.root/'release-manifest.json'
        manifest.write_text(json.dumps({'companies':['one','two']}))
        self.m.db.execute("INSERT INTO jobs(id,owner,state,resource,deadline) VALUES('parent2','central','HANDED_OFF','parent2',0)")
        self.m.db.execute("INSERT INTO workflow_stages(job,plan,ordinal,spec,files) VALUES('parent2','b',-2,?,?)",(json.dumps({'kind':'final-review'}),json.dumps([{'path':str(manifest),'sha256':hashlib.sha256(manifest.read_bytes()).hexdigest()}])))
        self.m.db.execute("UPDATE jobs SET dependency='parent2' WHERE id='b:prepare'")
        self.c.adopt_registered()
        batch=self.m.db.execute("SELECT items FROM prepare_batches WHERE job='b:prepare'").fetchone()
        self.assertEqual(set(json.loads(batch['items'])),{'one','two'})
    def test_grace(self):
        self.event('task_complete',self.now-1);self.tick();self.assertFalse(self.sent)
    def test_old_turn_and_abort_do_not_resume(self):
        self.event('task_complete',0);self.tick();self.event('turn_aborted',self.now-70);self.tick();self.assertFalse(self.sent)
    def test_unenrolled_or_new_generation_no_dispatch(self):
        self.m.db.execute("UPDATE jobs SET generation=2");self.tick();self.assertFalse(self.sent)
    def test_partial_finish_rejected_and_blocker_is_per_company(self):
        self.c.checkpoint('terra','b:prepare','one','BLOCKED',[str(self.file)],'route conflict')
        with self.assertRaises(ValueError):self.w.finish('terra','b:prepare','t',[str(self.file)])
        self.tick();self.assertIn("Remaining=['two']",self.sent[0][-1])
    def test_terminal_items_allow_finish_no_resume(self):
        for name in ['one','two']:self.c.checkpoint('terra','b:prepare',name,'VERIFIED',[str(self.file)],'evidence')
        self.w.finish('terra','b:prepare','t',[str(self.file)]);self.tick();self.assertFalse(self.sent)
    def test_checkpoint_requires_owner_and_evidence(self):
        with self.assertRaises(ValueError):self.c.checkpoint('sol','b:prepare','one','VERIFIED',[str(self.file)],'wrong')
        with self.assertRaises(ValueError):self.c.checkpoint('terra','b:prepare','one','VERIFIED',[],'no evidence')
    def repaired_report(self, at):
        report=self.root/'saved.json'
        report.write_text(json.dumps({'verifiedAt':datetime.fromtimestamp(at,timezone.utc).isoformat()}))
        return report
    def test_blocked_can_recover_with_fresh_validated_evidence_and_audit(self):
        self.c.checkpoint('terra','b:prepare','one','BLOCKED',[str(self.file)],'login required')
        report=self.repaired_report(time.time()+1)
        with patch('batch_continuation.verify_platform_completion',return_value={'valid':True,'report':str(report)}):
            self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(report)],'saved after login')
            self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(report)],'saved after login')
        rows=self.m.db.execute("SELECT detail FROM events WHERE kind='PREPARE_ITEM_REPAIRED'").fetchall()
        self.assertEqual(len(rows),1)
        self.assertEqual(json.loads(rows[0]['detail'])['previous']['reason'],'login required')
        with self.assertRaises(ValueError):self.c.checkpoint('terra','b:prepare','one','BLOCKED',[str(self.file)],'cannot regress')
    def test_old_or_invalid_saved_report_keeps_blocked(self):
        from platform_completion import CompletionRejected
        self.c.checkpoint('terra','b:prepare','one','BLOCKED',[str(self.file)],'login required')
        report=self.repaired_report(0)
        with patch('batch_continuation.verify_platform_completion',return_value={'valid':True,'report':str(report)}):
            with self.assertRaises(CompletionRejected):self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(report)],'old')
        with patch('batch_continuation.verify_platform_completion',side_effect=CompletionRejected('invalid')):
            with self.assertRaises(CompletionRejected):self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(report)],'invalid')
        items=json.loads(self.m.db.execute('SELECT items FROM prepare_batches').fetchone()[0])
        self.assertEqual(items['one']['state'],'BLOCKED')
    def test_progress_does_not_reset_retry_budget(self):
        self.tick();self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(self.file)],'saved')
        before=self.m.db.execute('SELECT items FROM prepare_batches').fetchone()[0]
        self.now+=100;self.event('task_complete',self.now-70,'second')
        for _ in range(5):self.tick()
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM incidents WHERE kind='PREPARE_EARLY_EXIT_REPEATED'").fetchone()[0],1)
        self.assertEqual(self.m.db.execute('SELECT items FROM prepare_batches').fetchone()[0],before)
    def test_same_turn_after_checkpoint_does_not_dispatch_or_escalate(self):
        self.tick();self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(self.file)],'saved')
        self.tick();self.assertEqual(len(self.sent),1)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM incidents').fetchone()[0],0)
    def test_early_exit_observed_once_with_live_recovery(self):
        self.m.incident('b:prepare','NO_PROGRESS','test','deadline')
        self.tick();self.tick()
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM events WHERE kind='PREPARE_EARLY_EXIT'").fetchone()[0],1)
        self.assertFalse(self.sent)
    def test_blocked_recovery_never_auto_restarts(self):
        self.m.incident('b:prepare','NO_PROGRESS','test','deadline')
        self.m.db.execute("UPDATE recovery_leases SET state='BLOCKED'")
        self.tick();self.assertFalse(self.sent)
    def test_closed_job_is_untouched(self):
        self.m.db.execute("UPDATE jobs SET state='CANCELLED'")
        self.tick();self.assertFalse(self.sent)
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM events WHERE kind='PREPARE_EARLY_EXIT'").fetchone()[0],0)
    def test_unknown_delivery_never_retried_after_progress(self):
        def timeout(*a,**k): raise TimeoutError('unknown')
        self.c.tick(self.sessions,run=timeout,now=self.now)
        self.c.checkpoint('terra','b:prepare','one','VERIFIED',[str(self.file)],'saved');self.tick();self.assertFalse(self.sent)
    def test_stale_manifest_no_resume(self):
        self.file.write_text('changed');self.tick();self.assertFalse(self.sent)
    def test_stale_blocked_company_does_not_block_pending(self):
        proof=self.root/'proof';proof.write_text('old')
        self.c.checkpoint('terra','b:prepare','one','BLOCKED',[str(proof)],'validator failure')
        proof.write_text('changed')
        self.tick();self.assertEqual(len(self.sent),1)
        self.assertIn("Remaining=['two']",self.sent[0][-1])
        with self.assertRaises(ValueError):self.c.require_finished('b:prepare',1)
    def test_no_pending_does_not_resume_blocked_only(self):
        for company in ['one','two']:
            self.c.checkpoint('terra','b:prepare',company,'BLOCKED',[str(self.file)],'needs separate repair')
        self.tick();self.assertFalse(self.sent)
    def test_recovery_lane_no_duplicate(self):
        self.m.incident('b:prepare','NO_PROGRESS','test','deadline');self.tick();self.assertFalse(self.sent)

if __name__=='__main__':unittest.main()

