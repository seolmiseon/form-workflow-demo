import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from manager import Manager
from workflow import Workflow
from workflow_continuation import WorkflowContinuation


class WorkflowContinuationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root=Path(self.tmp.name)
        self.m=Manager(self.root/'db'); self.w=Workflow(self.m)
        self.w.register({'id':'case','authorization':'user approved full review',
          'reviewPolicy':'role-chain','finalSubmit':False,'stages':[
          {'id':'review','kind':'final-review','owner':'central','task':'complete final review'}]})
        self.sent=[]
        self.w.dispatch(run=self.send)
        self.w.claim('central','case:review')
        self.session=self.root/'central.jsonl'; self.sessions={'central':self.session}
        self.now=time.time()+10
        self.event('task_complete',self.now,'ended-turn')
        self.c=WorkflowContinuation(self.m)

    def tearDown(self):
        self.m.db.close(); self.tmp.cleanup()

    def send(self,cmd,**kwargs):
        self.sent.append(cmd)
        return SimpleNamespace(returncode=0,stdout='queued',stderr='')

    def event(self,state,at,turn):
        self.session.write_text(json.dumps({'type':'event_msg',
          'timestamp':datetime.fromtimestamp(at,timezone.utc).isoformat(),
          'payload':{'type':state,'turn_id':turn}})+'\n')

    def test_ended_running_stage_registers_and_dispatches_once(self):
        found=self.c.detect(self.sessions,now=self.now)
        self.assertEqual([x['job'] for x in found],['case:review'])
        row=self.m.db.execute("SELECT purpose,state FROM workflow_delivery WHERE purpose='continue'").fetchone()
        self.assertEqual(tuple(row),('continue','PENDING'))
        self.w.dispatch(run=self.send,limit=10)
        self.c.detect(self.sessions,now=self.now); self.w.dispatch(run=self.send,limit=10)
        self.assertEqual(len([c for c in self.sent if 'Continue the same stage' in c[-1]]),1)

    def test_active_abort_hold_and_finish_do_not_continue(self):
        for state in ('task_started','turn_aborted'):
            self.session.unlink(missing_ok=True); self.event(state,self.now,'x')
            self.assertFalse(self.c.detect(self.sessions,now=self.now))
        self.event('task_complete',self.now,'ended-turn')
        self.m.db.execute("INSERT INTO user_execution_holds VALUES('case:review','user stop')")
        self.assertFalse(self.c.detect(self.sessions,now=self.now))
        self.m.db.execute("DELETE FROM user_execution_holds")
        self.m.db.execute("INSERT INTO workflow_results VALUES('case:review',1,'central','ended-turn','[]')")
        self.assertFalse(self.c.detect(self.sessions,now=self.now))

    def test_finish_failure_records_exact_runtime_error(self):
        output=self.root/'draft.md'; output.write_text('draft')
        with patch('platform_completion.verify_release',side_effect=ValueError('final-review requires one existing release-manifest.json')):
            with self.assertRaisesRegex(ValueError,'release-manifest'):
                self.w.finish('central','case:review','ended-turn',[str(output)])
        detail=json.loads(self.m.db.execute("SELECT detail FROM events WHERE kind='WORKFLOW_FINISH_REJECTED'").fetchone()[0])
        self.assertEqual(detail['errorType'],'ValueError')
        self.assertEqual(detail['error'],'final-review requires one existing release-manifest.json')
        self.assertIsNone(self.m.db.execute("SELECT 1 FROM workflow_results").fetchone())

    def test_search_collector_is_a_routed_owner_and_resumes(self):
        self.m.db.execute("INSERT INTO user_execution_holds VALUES('case:review','isolate search test')")
        self.w.register({'id':'search-case','authorization':'user approved collection',
          'reviewPolicy':'role-chain','finalSubmit':False,'stages':[
          {'id':'collect','kind':'analysis','owner':'search','task':'collect remaining sources'}]})
        self.w.dispatch(run=self.send,limit=10)
        self.w.claim('search','search-case:collect')
        session=self.root/'search.jsonl'
        session.write_text(json.dumps({'type':'event_msg',
          'timestamp':datetime.fromtimestamp(self.now,timezone.utc).isoformat(),
          'payload':{'type':'task_complete','turn_id':'search-ended'}})+'\n')
        found=self.c.detect({'central':self.session,'search':session},now=self.now)
        self.assertEqual([x['job'] for x in found],['search-case:collect'])
        row=self.m.db.execute("SELECT recipient,purpose,state FROM workflow_delivery WHERE job='search-case:collect' AND purpose='continue'").fetchone()
        self.assertEqual(tuple(row),('search','continue','PENDING'))


if __name__=='__main__': unittest.main()
