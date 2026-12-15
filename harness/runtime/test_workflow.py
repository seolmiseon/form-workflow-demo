import json
import tempfile
import unittest
import time
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace
from manager import Manager
from workflow import Workflow

class WorkflowTests(unittest.TestCase):
    def test_paused_repair_keeps_assigned_recipient_through_timeout(self):
        job = 'approved:draft'
        self.m.db.execute("UPDATE jobs SET state='PAUSED',deadline=0 WHERE id=?", (job,))
        self.w.notice(self.m.job(job), 'central', 'repair')
        self.w.reconcile()
        self.w.reconcile()
        deliveries = self.m.db.execute("SELECT recipient FROM workflow_delivery WHERE job=? AND purpose='repair'", (job,)).fetchall()
        self.assertEqual([row[0] for row in deliveries], ['central'])
        lease = self.m.db.execute("SELECT recipient FROM recovery_leases WHERE job=?", (job,)).fetchone()
        self.assertEqual(lease[0], 'central')

    def test_tool_call_finish_id_is_rejected(self):
        job='approved:draft'
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        with self.assertRaisesRegex(ValueError,'tool call ID'):
            self.w.finish('sol',job,'exec-fixture',[str(self.file)])
        self.assertIsNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_retire_only_unbound_malformed_finish_preserves_audit(self):
        job='approved:draft'
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        self.m.db.execute('INSERT INTO workflow_results VALUES(?,?,?,?,?)',(job,1,'sol','exec-fixture','[]'))
        request={'invalidTurn':'exec-fixture','reason':'user-authorized repair','evidence':str(self.file)}
        with self.assertRaises(ValueError):self.w.discard_invalid_finish('terra',job,request)
        self.w.discard_invalid_finish('central',job,request)
        self.assertEqual(self.m.job(job)['state'],'RUNNING')
        self.assertIsNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())
        event=self.m.db.execute("SELECT detail FROM events WHERE job=? AND kind='INVALID_FINISH_INTENT_RETIRED'",(job,)).fetchone()
        self.assertEqual(json.loads(event[0])['prior']['turn'],'exec-fixture')
        self.m.db.execute('INSERT INTO workflow_results VALUES(?,?,?,?,?)',(job,1,'sol','actual-turn','[]'))
        with self.assertRaises(ValueError):self.w.discard_invalid_finish('central',job,dict(request,invalidTurn='actual-turn'))
        self.assertIsNotNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_draft_missing_records_stays_running_without_finish_intent(self):
        job='approved:draft'
        spec=json.loads(self.m.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()[0])
        spec['draftReviewRequired']=True
        self.m.db.execute('UPDATE workflow_stages SET spec=? WHERE job=?',(json.dumps(spec),job))
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        with self.assertRaisesRegex(ValueError,'source-review-draft'):
            self.w.finish('sol',job,'author-missing',[str(self.file)])
        self.assertEqual(self.m.job(job)['state'],'RUNNING')
        self.assertIsNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_draft_legacy_explicit_task_invokes_author_gate(self):
        from unittest.mock import patch
        job='approved:draft'
        spec=json.loads(self.m.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()[0])
        spec['task']='source-review jointRecommendation independent author records'
        self.m.db.execute('UPDATE workflow_stages SET spec=? WHERE job=?',(json.dumps(spec),job))
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        with patch('platform_completion.verify_draft',return_value={'status':'DRAFT_RECORD_VALID'}) as gate:
            self.w.finish('sol',job,'author-valid',[str(self.file)])
            gate.assert_called_once_with([str(self.file)],required=True)
        self.assertIsNotNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_finish_rejects_chat_id_before_recording(self):
        from outbox_adapter import THREADS
        job='approved:review'
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        for ident in THREADS.values():
            with self.assertRaisesRegex(ValueError,'chat ID'):
                self.w.finish('central',job,ident,[str(self.file)])
        self.assertIsNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_final_review_finish_blocks_without_delivery_review(self):
        job='approved:review'
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        with self.assertRaisesRegex(ValueError,'release-manifest'):
            self.w.finish('central',job,'review-no-delivery',[str(self.file)])
        self.assertIsNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_final_review_finish_invokes_delivery_gate_before_recording(self):
        from unittest.mock import patch
        job='approved:review'
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        with patch('platform_completion.verify_release',return_value={'status':'READY_FOR_RENDER'}) as gate:
            self.w.finish('central',job,'review-checked',[str(self.file)])
            gate.assert_called_once()
            self.assertEqual(gate.call_args.args, ([str(self.file)],))
            self.assertEqual(gate.call_args.kwargs['job'],job)
        self.assertIsNotNone(self.m.db.execute('SELECT * FROM workflow_results WHERE job=?',(job,)).fetchone())

    def test_long_predecessor_evidence_uses_verified_manifest(self):
        import hashlib
        self.m.db.execute("UPDATE jobs SET state='HANDED_OFF' WHERE id='approved:draft'")
        files=json.dumps([{'path':str(self.file),'sha256':hashlib.sha256(self.file.read_bytes()).hexdigest()} for i in range(153)])
        self.m.db.execute("UPDATE workflow_stages SET files=?,work='w',version='v' WHERE job='approved:draft'",(files,))
        self.m.db.execute("UPDATE jobs SET state='READY' WHERE id='approved:review'")
        self.m.db.execute("INSERT OR REPLACE INTO workflow_delivery VALUES('approved:review',1,'central','execute','PENDING',NULL)")
        self.m.db.execute("DELETE FROM workflow_delivery WHERE job='approved:draft'")
        calls=[]
        def run(command,**kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0,stdout='accepted',stderr='')
        self.w.dispatch(run=run)
        message=calls[0][-1]
        self.assertLess(len(message),8000)
        manifest=next((Path(self.tmp.name)/'workflow-dispatch-evidence').glob('*.json'))
        self.assertIn(hashlib.sha256(manifest.read_bytes()).hexdigest(),message)
        self.assertEqual(json.loads(manifest.read_text(encoding='utf-8'))['files'],files)

    def test_resolver_failure_never_attempts_send_and_is_definite(self):
        from unittest.mock import patch, Mock
        send=Mock()
        with patch('workflow.codex_executable',side_effect=RuntimeError('configured executable missing')):
            self.w.dispatch(run=send)
        send.assert_not_called()
        row=self.m.db.execute("SELECT state,receipt FROM workflow_delivery WHERE job='approved:draft'").fetchone()
        self.assertEqual(row['state'],'DISPATCH_FAILED')
        self.assertIn('configured executable missing',row['receipt'])
        self.w.retry_delivery('sol','approved:draft','configuration repaired')
        self.assertEqual(self.m.db.execute("SELECT state FROM workflow_delivery WHERE job='approved:draft'").fetchone()[0],'PENDING')

    def test_createprocess_206_is_definite_failure(self):
        def run(*args,**kwargs):
            error=OSError('command line too long');error.winerror=206;raise error
        self.w.dispatch(run=run)
        row=self.m.db.execute("SELECT state FROM workflow_delivery WHERE job='approved:draft'").fetchone()
        self.assertEqual(row['state'],'DISPATCH_FAILED')

    def test_internal_prepare_blocker_routes_once_to_owner_repair(self):
        from batch_continuation import Continuation
        Continuation(self.m)
        self.w.register({'id':'blocked','authorization':'test','finalSubmit':False,'reviewPolicy':'role-chain','stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'Repair existing resume 40067717; no creation or submission'}]})
        self.m.db.execute("UPDATE jobs SET state='AWAITING_USER' WHERE id='blocked:prepare'")
        self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)', ('blocked:prepare',1,str(self.file),'unused',json.dumps({'target':{'state':'BLOCKED','reason':'LOOP_REVIEW_REQUIRED','evidence':[]}})))
        self.w.reconcile(); self.w.reconcile()
        self.assertEqual(self.m.job('blocked:prepare')['state'],'PAUSED')
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM workflow_delivery WHERE job='blocked:prepare' AND recipient='terra' AND purpose='repair'").fetchone()[0],1)
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM events WHERE job='blocked:prepare' AND kind='PREPARE_INTERNAL_REPAIR_REQUIRED'").fetchone()[0],1)

    def test_user_login_blocker_remains_awaiting_user(self):
        from batch_continuation import Continuation
        Continuation(self.m)
        self.w.register({'id':'login','authorization':'test','finalSubmit':False,'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'login'}]})
        self.m.db.execute("UPDATE jobs SET state='AWAITING_USER' WHERE id='login:prepare'")
        self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)', ('login:prepare',1,str(self.file),'unused',json.dumps({'target':{'state':'BLOCKED','reason':'LOGIN_REQUIRED','evidence':[]}})))
        self.w.reconcile()
        self.assertEqual(self.m.job('login:prepare')['state'],'AWAITING_USER')

    def test_archive_standby_preserves_results_and_fences_every_stage(self):
        before=[tuple(r) for r in self.m.db.execute('SELECT id,state,generation FROM jobs ORDER BY id')]
        evidence=self.file.with_suffix('.json')
        evidence.write_text(json.dumps({'confirmedBy':'user','userStatement':'archive historical standby','sourceThread':'test','plans':['approved'],'preservePlans':['current']}))
        self.w.archive_standby('central',evidence)
        self.assertTrue(self.m.closed('approved:draft'))
        self.assertTrue(self.m.closed('approved:review'))
        self.w.reconcile()
        self.assertEqual(before,[tuple(r) for r in self.m.db.execute('SELECT id,state,generation FROM jobs ORDER BY id')])
        with self.assertRaises(ValueError):self.w.claim('sol','approved:draft')

    def test_legacy_standby_not_reclassified(self):
        from batch_continuation import Continuation
        Continuation(self.m)
        self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',('approved:review',1,str(self.file),'unused',json.dumps({'old':{'state':'BLOCKED','reason':'user will finish answers','evidence':[]}})))
        self.assertIsNone(self.w.internal_prepare_blocker('approved:review',1))

    def test_saved_execution_defects_are_not_user_waits(self):
        from batch_continuation import Continuation
        Continuation(self.m)
        reasons=['Unknown future execution failure', 'PDF ready; user upload is outside preparation scope',
                 'Bound resume missing approved row; repair writer updates only existing rows',
                 'No history match; site rejected cross-year query', 'STRUCTURED_ROW_MISSING']
        for n,reason in enumerate(reasons):
            key='repair'+str(n)
            self.w.register({'id':key,'authorization':'test','finalSubmit':False,'reviewPolicy':'role-chain','stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'repair'}]})
            job=key+':prepare'
            self.m.db.execute("UPDATE jobs SET state='AWAITING_USER' WHERE id=?",(job,))
            self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',(job,1,str(self.file),'unused',json.dumps({'target':{'state':'BLOCKED','reason':reason,'evidence':[],'blockerClassificationVersion':2}})))
            self.w.reconcile();self.w.reconcile()
            self.assertEqual(self.m.job(job)['state'],'PAUSED')
            self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM workflow_delivery WHERE job=? AND purpose='repair'",(job,)).fetchone()[0],1)

    def test_user_wait_requires_bound_action_and_does_not_mask_internal_item(self):
        from batch_continuation import Continuation
        import hashlib
        Continuation(self.m)
        self.w.register({'id':'typed','authorization':'test','finalSubmit':False,'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'prepare'}]})
        job='typed:prepare'
        self.m.db.execute("UPDATE jobs SET state='AWAITING_USER' WHERE id=?",(job,))
        self.file=self.file.with_suffix('.json')
        self.file.write_text(json.dumps({'blocker':{'owner':'user','code':'USER_DECISION_REQUIRED','company':'target','requiredAction':'Choose requested salary'}}))
        evidence={'path':str(self.file),'sha256':hashlib.sha256(self.file.read_bytes()).hexdigest()}
        items={'target':{'state':'BLOCKED','reason':'decision pending','evidence':[evidence],'blockerClassificationVersion':2}}
        self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',(job,1,str(self.file),'unused',json.dumps(items)))
        self.assertIsNone(self.w.internal_prepare_blocker(job,1))
        items['other']={'state':'BLOCKED','reason':'unclassified execution error','evidence':[],'blockerClassificationVersion':2}
        self.m.db.execute('UPDATE prepare_batches SET items=? WHERE job=?',(json.dumps(items),job))
        self.assertEqual(self.w.internal_prepare_blocker(job,1)['company'],'other')
        del items['other']; evidence['sha256']='stale'
        self.m.db.execute('UPDATE prepare_batches SET items=? WHERE job=?',(json.dumps(items),job))
        self.assertIsNotNone(self.w.internal_prepare_blocker(job,1))

    def setUp(self):
        from unittest.mock import patch
        resolver=patch("workflow.codex_executable",return_value="test-only-codex.exe")
        resolver.start();self.addCleanup(resolver.stop)
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.m=Manager(str(Path(self.tmp.name)/'test.db'));self.w=Workflow(self.m)
        self.plan={'id':'approved','authorization':'user requested draft then review','finalSubmit':False,'stages':[
            {'id':'draft','kind':'draft','owner':'sol','task':'Create approved draft'},
            {'id':'review','kind':'final-review','owner':'central','task':'Inspect draft'}]}
        self.w.register(self.plan);self.file=Path(self.tmp.name)/'draft.md';self.file.write_text('actual draft')
    def tearDown(self): self.m.db.close();self.tmp.cleanup()
    def test_dependency_paused_consumer_resumes_once_after_parent_repair(self):
        self.m.db.execute("UPDATE jobs SET state='HANDED_OFF' WHERE id='approved:draft'")
        self.m.db.execute("UPDATE jobs SET state='PAUSED' WHERE id='approved:review'")
        self.m.event('workflow','WORKFLOW_DEPENDENCY_INVALIDATED','approved:review',{'dependency':'approved:draft'})
        self.m.db.execute("INSERT INTO workflow_delivery VALUES('approved:review',1,'central','repair','DISPATCHED','{}')")
        self.w.reconcile();self.w.reconcile()
        self.assertEqual(self.m.job('approved:review')['state'],'READY')
        self.assertEqual(self.m.job('approved:review')['generation'],2)
        self.assertEqual(self.m.db.execute("SELECT state FROM workflow_delivery WHERE job='approved:review' AND generation=1").fetchone()[0],'CANCELLED')
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM workflow_delivery WHERE job='approved:review' AND generation=2 AND purpose='execute'").fetchone()[0],1)
    def test_dependency_resume_does_not_override_worker_failure(self):
        self.m.db.execute("UPDATE jobs SET state='HANDED_OFF' WHERE id='approved:draft'")
        self.m.db.execute("UPDATE jobs SET state='PAUSED' WHERE id='approved:review'")
        self.m.event('workflow','WORKFLOW_DEPENDENCY_INVALIDATED','approved:review',{})
        self.m.event('workflow','WORKFLOW_BINDING_REJECTED','approved:review',{'reason':'own output invalid'})
        self.w.reconcile()
        self.assertEqual(self.m.job('approved:review')['state'],'PAUSED')
        self.assertEqual(self.m.job('approved:review')['generation'],1)
    def observed_result(self):
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
        self.w.claim('sol','approved:draft');p=self.m.peer_reviews()
        self.w.finish('sol','approved:draft','actual-execution',[str(self.file)])
        work=p.tx(lambda:p.enqueue('sol','actual-execution',[{'callId':'write-actual-file','timestamp':datetime.fromtimestamp(time.time(),timezone.utc).isoformat()}]))
        version=self.m.db.execute('SELECT version FROM work WHERE id=?',(work,)).fetchone()[0]
        self.w.result('sol','approved:draft',work,version,[str(self.file)])
        return p,work,version
    def accept(self,p,work,version):
        for actor in ['central','terra']:
            p.next(actor,'review-'+actor,work);p.verdict(actor,work,version,'PASS',{'checked':[str(self.file)],'reason':'read actual source'})
    def test_missing_cdp_dispatches_environment_setup_once(self):
        import hashlib
        from unittest.mock import patch
        manifest=Path(self.tmp.name)/'manifest.json';manifest.write_text('{}')
        self.w.register({'id':'setup','authorization':'user requested browser setup','finalSubmit':False,'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'repair existing record','environmentManifest':{'path':str(manifest),'sha256':hashlib.sha256(manifest.read_bytes()).hexdigest(),'company':'target'}}]})
        calls=[]
        def send(cmd,**kw):calls.append(cmd);return SimpleNamespace(returncode=0,stdout='queued',stderr='')
        with patch('platform_completion.environment',return_value={'ready':False,'category':'CDP_UNAVAILABLE'}):
            self.w.dispatch(run=send,limit=10);self.w.dispatch(run=send,limit=10)
        setup=[c for c in calls if 'job=setup:prepare' in c[-1]]
        self.assertEqual(len(setup),1)
        self.assertIn('filechooser',setup[0][-1])
        self.assertIn('reopen the same saved ID',setup[0][-1])
        self.assertIn('approved browser setup',setup[0][-1])
        self.assertIn('User handles login and MFA',setup[0][-1])
        self.assertEqual(self.m.job('setup:prepare')['state'],'READY')

    def test_registration_prevents_empty_jobs_and_duplicate(self):
        self.w.register(self.plan);self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],2)
        self.assertEqual(self.m.job('approved:review')['state'],'WAITING')
    def test_delivery_does_not_start_and_deadline_detects(self):
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''))
        self.assertEqual(self.m.job('approved:draft')['state'],'READY')
        self.m.tick(now=10**12)
        self.assertEqual(self.m.db.execute('SELECT kind FROM incidents').fetchone()[0],'NOT_STARTED')
    def test_each_recipient_requires_own_claim_after_delivery(self):
        for actor in ['central','sol','terra']:
            ident='recipient-'+actor
            self.w.register({'id':ident,'authorization':'test','finalSubmit':False,'stages':[{'id':'draft','kind':'draft','owner':actor,'task':'authorized task'}]})
            job=ident+':draft'
            self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
            self.assertEqual(self.m.job(job)['state'],'READY')
            wrong=next(a for a in ['central','sol','terra'] if a!=actor)
            with self.assertRaises(ValueError):self.w.claim(wrong,job)
            self.w.claim(actor,job)
            self.assertEqual(self.m.job(job)['state'],'RUNNING')
    def test_role_chain_receipt_required_for_all_recipients(self):
        for actor in ['central','sol','terra']:
            ident='gated-'+actor;job=ident+':draft'
            self.w.register({'id':ident,'authorization':'user test','reviewPolicy':'role-chain','finalSubmit':False,'stages':[{'id':'draft','kind':'draft','owner':actor,'task':'authorized task'}]})
            with self.assertRaises(ValueError):self.w.claim(actor,job)
            for state,receipt in [('PENDING','{}'),('DISPATCHED','{}'),('DISPATCHED','{"returncode":1}')]:
                self.m.db.execute('UPDATE workflow_delivery SET state=?,receipt=? WHERE job=?',(state,receipt,job))
                with self.assertRaises(ValueError):self.w.claim(actor,job)
            self.m.db.execute("UPDATE workflow_delivery SET state='PENDING' WHERE job=?",(job,))
            self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
            for column,bad in [('generation',99),('recipient','invalid'),('purpose','repair')]:
                original={'generation':1,'recipient':actor,'purpose':'execute'}[column]
                self.m.db.execute('UPDATE workflow_delivery SET '+column+'=? WHERE job=?',(bad,job))
                with self.assertRaises(ValueError):self.m.apply({'actor':actor,'action':'claim','job':job,'generation':1})
                self.m.db.execute('UPDATE workflow_delivery SET '+column+'=? WHERE job=?',(original,job))
            with self.assertRaises(ValueError):
                self.m.apply({'actor':actor,'action':'claim','job':job,'generation':99})
            self.w.claim(actor,job)
            self.assertEqual(self.m.db.execute('SELECT state FROM workflow_delivery WHERE job=?',(job,)).fetchone()[0],'CLAIMED')
            self.assertEqual(self.m.job(job)['state'],'RUNNING')
    def test_role_chain_repair_receipt_required_for_all_recipients(self):
        for actor in ['central','sol','terra']:
            ident='repair-gated-'+actor;job=ident+':draft'
            self.w.register({'id':ident,'authorization':'user test','reviewPolicy':'role-chain','finalSubmit':False,'stages':[{'id':'draft','kind':'draft','owner':actor,'task':'authorized task'}]})
            self.m.db.execute("UPDATE jobs SET state='PAUSED' WHERE id=?",(job,))
            with self.assertRaises(ValueError):self.w.retry(actor,job)
            self.m.db.execute("INSERT INTO workflow_delivery VALUES(?,1,?,'repair','PENDING',NULL)",(job,actor))
            for state,receipt in [('PENDING','{"returncode":0}'),('DISPATCHED','{}'),('DISPATCHED','{"returncode":1}')]:
                self.m.db.execute("UPDATE workflow_delivery SET state=?,receipt=? WHERE job=? AND purpose='repair'",(state,receipt,job))
                with self.assertRaises(ValueError):self.w.retry(actor,job)
                self.assertEqual(self.m.job(job)['generation'],1)
            self.m.db.execute("UPDATE workflow_delivery SET state='DISPATCHED',receipt=? WHERE job=? AND purpose='repair'",('{"returncode":0}',job))
            self.w.retry(actor,job)
            self.assertEqual(self.m.job(job)['generation'],2)
            self.assertEqual(self.m.db.execute("SELECT state FROM workflow_delivery WHERE job=? AND purpose='repair' AND generation=1",(job,)).fetchone()[0],'CLAIMED')
    def test_omitted_handoff_reconciles_after_two_reviews(self):
        p,work,v=self.observed_result();self.w.reconcile()
        self.assertEqual(self.m.job('approved:review')['state'],'WAITING')
        self.accept(p,work,v);self.w.reconcile();self.w.reconcile()
        self.assertEqual(self.m.job('approved:review')['state'],'READY')
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM workflow_delivery WHERE job='approved:review'").fetchone()[0],1)
    def test_rejection_blocks_and_explicit_retry_changes_generation(self):
        p,work,v=self.observed_result();p.next('central','r',work);p.verdict('central',work,v,'REVISE',{'checked':[str(self.file)],'reason':'missing fact'})
        self.w.reconcile();self.assertEqual(self.m.job('approved:draft')['state'],'PAUSED')
        self.assertEqual(self.m.job('approved:review')['state'],'WAITING')
        self.w.retry('sol','approved:draft');self.assertEqual(self.m.job('approved:draft')['generation'],2)
    def test_changed_file_cannot_release_next(self):
        p,work,v=self.observed_result();self.accept(p,work,v);self.file.write_text('unreviewed change');self.w.reconcile()
        self.assertEqual(self.m.job('approved:draft')['state'],'PAUSED')
        self.assertEqual(self.m.job('approved:review')['state'],'WAITING')
    def test_claim_is_not_completion(self):
        self.w.claim('sol','approved:draft');self.w.reconcile()
        self.assertEqual(self.m.job('approved:review')['state'],'WAITING')
    def test_final_submission_rejected(self):
        self.plan['stages'][1]['kind']='submit'
        with self.assertRaises(ValueError):self.w.register(self.plan)
    def test_old_work_rejected(self):
        p=self.m.peer_reviews();work=p.tx(lambda:p.enqueue('sol','old',[{'callId':'old'}]))
        self.assertIsNone(work)
        self.w.claim('sol','approved:draft');v='unobserved'
        with self.assertRaises(ValueError):self.w.result('sol','approved:draft',work,v,[str(self.file)])
    def test_restart_preserves_plan_and_ready_notification(self):
        path=self.m.db.execute('PRAGMA database_list').fetchone()['file'];self.m.db.close()
        self.m=Manager(path);self.w=Workflow(self.m);self.w.reconcile()
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],2)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM workflow_delivery').fetchone()[0],1)
    def test_known_failure_one_explicit_redelivery(self):
        fail=lambda *a,**k:SimpleNamespace(returncode=1,stdout='',stderr='unavailable')
        self.w.dispatch(run=fail)
        self.w.retry_delivery('sol','approved:draft','fixed executable configuration')
        self.assertEqual(self.w.dispatch(run=fail),1)
        with self.assertRaises(ValueError):self.w.retry_delivery('sol','approved:draft','again')
    def test_prequeue_db_failure_allows_one_bounded_permission_repair(self):
        fail=lambda *a,**k:SimpleNamespace(returncode=1,stdout='',stderr='Error: failed to initialize state database: denied')
        self.w.dispatch(run=fail)
        self.w.retry_delivery('sol','approved:draft','fixed executable')
        self.w.dispatch(run=fail)
        self.w.retry_delivery('sol','approved:draft','fixed local DB permissions')
        self.w.dispatch(run=fail)
        with self.assertRaises(ValueError):self.w.retry_delivery('sol','approved:draft','third retry forbidden')
    def test_repair_retry_ignores_obsolete_execute_failure(self):
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=1,stdout='',stderr='db denied'))
        self.m.db.execute("UPDATE jobs SET state='PAUSED' WHERE id='approved:draft'")
        self.m.db.execute("INSERT INTO workflow_delivery VALUES('approved:draft',1,'sol','repair','DISPATCH_FAILED','denied')")
        self.w.retry_delivery('sol','approved:draft','runtime fixed')
        rows=dict(self.m.db.execute("SELECT purpose,state FROM workflow_delivery WHERE job='approved:draft'"))
        self.assertEqual(rows,{'execute':'DISPATCH_FAILED','repair':'PENDING'})
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=1,stdout='',stderr='denied'))
        with self.assertRaises(ValueError):self.w.retry_delivery('sol','approved:draft','again')
    def test_unknown_delivery_cannot_be_explicitly_retried(self):
        def fail(*a,**k):raise TimeoutError('uncertain')
        self.w.dispatch(run=fail)
        with self.assertRaises(ValueError):self.w.retry_delivery('sol','approved:draft','retry')
    def test_unknown_delivery_not_retried(self):
        def fail(*a,**k):raise TimeoutError('unknown')
        self.w.dispatch(run=fail)
        self.assertEqual(self.w.dispatch(run=fail),0)
        self.assertEqual(self.m.db.execute('SELECT state FROM workflow_delivery').fetchone()[0],'DISPATCH_UNKNOWN')
    def test_finish_waits_for_exact_completed_turn_then_binds(self):
        self.w.claim('sol','approved:draft')
        self.w.finish('sol','approved:draft','execution-turn',[str(self.file)])
        self.w.reconcile();self.assertEqual(self.m.job('approved:draft')['state'],'RUNNING')
        p=self.m.peer_reviews();p.tx(lambda:p.enqueue('sol','unrelated',[{'callId':'other'}]))
        self.w.reconcile();self.assertEqual(self.m.job('approved:draft')['state'],'RUNNING')
        p.tx(lambda:p.enqueue('sol','execution-turn',[{'callId':'actual','timestamp':datetime.fromtimestamp(time.time(),timezone.utc).isoformat()}]))
        self.w.reconcile();self.assertEqual(self.m.job('approved:draft')['state'],'REVIEW')
    def test_target_review_skips_unrelated_backlog(self):
        p=self.m.peer_reviews();p.tx(lambda:p.enqueue('sol','old',[{'callId':'old'}]))
        _,work,v=self.observed_result()
        chosen=p.next('central','target-review',work)
        self.assertEqual(chosen['id'],work)
        with self.assertRaises(ValueError):p.next('central','target-review','other')
    def test_duplicate_finish_turn_rejected_before_collector(self):
        self.w.claim('sol','approved:draft');self.w.finish('sol','approved:draft','same',[str(self.file)])
        second={**self.plan,'id':'second'};self.w.register(second);self.w.claim('sol','second:draft')
        with self.assertRaises(ValueError):self.w.finish('sol','second:draft','same',[str(self.file)])
        self.w.reconcile()
    def test_legacy_duplicate_intent_isolated_not_collector_failure(self):
        self.w.claim('sol','approved:draft');self.w.finish('sol','approved:draft','same',[str(self.file)])
        self.w.register({**self.plan,'id':'second'});self.w.claim('sol','second:draft')
        self.m.db.execute("INSERT INTO workflow_results SELECT 'second:draft',generation,actor,turn,files FROM workflow_results WHERE job='approved:draft'")
        p=self.m.peer_reviews();p.tx(lambda:p.enqueue('sol','same',[{'callId':'actual','timestamp':datetime.fromtimestamp(time.time(),timezone.utc).isoformat()}]))
        self.w.reconcile();self.assertEqual(self.m.job('approved:draft')['state'],'RUNNING')
        self.assertEqual(self.m.job('second:draft')['state'],'RUNNING')
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM work').fetchone()[0],0)
    def test_late_scan_old_activity_cannot_finish_new_claim(self):
        self.w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
        self.w.claim('sol','approved:draft');p=self.m.peer_reviews()
        self.w.finish('sol','approved:draft','old-late-scan',[str(self.file)])
        work=p.tx(lambda:p.enqueue('sol','old-late-scan',[{'callId':'old','timestamp':'2020-01-01T00:00:00Z'}]))
        v=self.m.db.execute('SELECT version FROM work WHERE id=?',(work,)).fetchone()[0]
        with self.assertRaises(ValueError):self.w.result('sol','approved:draft',work,v,[str(self.file)])
    def test_stale_closed_parent_preserved_and_consumer_blocked(self):
        p,work,v=self.observed_result();self.accept(p,work,v);self.w.reconcile()
        self.file.write_text('revised');self.w.reconcile()
        self.assertEqual(self.m.job('approved:draft')['state'],'VERIFIED')
        self.assertEqual(self.m.job('approved:review')['state'],'BLOCKED')
        with self.assertRaises(ValueError): self.w.retry('sol','approved:draft')
    def test_changed_parent_invalidates_running_child(self):
        p,work,v=self.observed_result();self.accept(p,work,v);self.w.reconcile()
        self.w.claim('central','approved:review');self.file.write_text('unreviewed upstream change')
        self.w.reconcile();self.assertEqual(self.m.job('approved:review')['state'],'BLOCKED')
    def test_prepare_revision_requires_current_release(self):
        import hashlib
        plan={**self.plan,'reviewPolicy':'role-chain'}
        db=self.m.db
        db.execute('UPDATE workflow_plans SET body=? WHERE id=?',(json.dumps(plan),'approved'))
        release=Path(self.tmp.name)/'release-manifest.json'
        release.write_bytes(b'{}')
        files=[dict(path=str(release),sha256=hashlib.sha256(release.read_bytes()).hexdigest())]
        db.execute("UPDATE workflow_stages SET files=? WHERE job='approved:draft'",(json.dumps(files),))
        db.execute("UPDATE workflow_stages SET spec=? WHERE job='approved:review'",(json.dumps(dict(kind='prepare')),))
        db.execute("UPDATE jobs SET state='HANDED_OFF' WHERE id='approved:draft'")
        db.execute("UPDATE jobs SET state='RUNNING' WHERE id='approved:review'")
        for wrong in (None,release.parent/'old'/release.name):
            with self.assertRaisesRegex(ValueError,'current predecessor'):
                self.w.request_revision('central','approved:review','configuration mismatch',wrong)
            self.assertEqual(self.m.job('approved:draft')['state'],'HANDED_OFF')
        self.w.request_revision('central','approved:review','configuration mismatch',release)
        self.assertEqual(self.m.job('approved:draft')['state'],'PAUSED')

    def test_role_chain_calls_only_next_stage_without_peer_fanout(self):
        plan={**self.plan,'reviewPolicy':'role-chain'}
        self.m.db.execute('UPDATE workflow_plans SET body=? WHERE id=?',(json.dumps(plan),'approved'))
        self.observed_result();self.w.reconcile()
        self.assertEqual(self.m.job('approved:draft')['state'],'HANDED_OFF')
        self.assertEqual(self.m.job('approved:review')['state'],'READY')
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM workflow_delivery WHERE purpose='review'").fetchone()[0],0)
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM reviews WHERE state='PENDING'").fetchone()[0],0)
    def test_role_chain_timeout_does_not_wake_astra_for_sol(self):
        plan={**self.plan,'reviewPolicy':'role-chain'}
        self.m.db.execute('UPDATE workflow_plans SET body=? WHERE id=?',(json.dumps(plan),'approved'))
        self.m.tick(now=10**12)
        self.assertEqual(self.m.db.execute('SELECT recipient FROM outbox').fetchone()[0],'sol')

    def test_user_resumes_awaiting_prepare_after_resolving_blocker(self):
        from batch_continuation import Continuation
        manifest=Path(self.tmp.name)/'release-manifest.json'; manifest.write_text('{"companies":["target"]}')
        self.w.register({'id':'resume-user','authorization':'user approved resume after freeing a slot',
                         'reviewPolicy':'role-chain','finalSubmit':False,
                         'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'save draft only'}]})
        job='resume-user:prepare'
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(job,))
        c=Continuation(self.m); c.enroll(job,str(manifest),['target'])
        self.m.db.execute("UPDATE prepare_batches SET items=? WHERE job=? AND generation=1",
                          (json.dumps({'target':{'state':'BLOCKED','evidence':[{'path':str(manifest)}],
                                                 'reason':'resume slots full'}}),job))
        self.m.db.execute("UPDATE jobs SET state='AWAITING_USER' WHERE id=?",(job,))
        self.w.resume_after_user('terra',job,'user explicitly freed a JobKorea resume slot')
        self.assertEqual(self.m.job(job)['state'],'RUNNING')
        self.assertEqual(self.m.job(job)['generation'],2)
        rows=self.m.db.execute('SELECT generation,items FROM prepare_batches WHERE job=? ORDER BY generation',(job,)).fetchall()
        self.assertEqual(len(rows),2)
        self.assertEqual(json.loads(rows[0]['items'])['target']['state'],'BLOCKED')
        self.assertEqual(json.loads(rows[1]['items'])['target']['state'],'PENDING')

if __name__=='__main__': unittest.main()
