import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import unittest
import tempfile
import time
from datetime import datetime, timezone
from workflow import Workflow
from manager import Manager

class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.m=Manager(str(Path(self.tmp.name)/'test.db'))
        self.addCleanup(lambda: self.m.db.close())
        self.w=Workflow(self.m)
        self.enterContext(patch('workflow.codex_executable',return_value='test-only-codex.exe'))

    def test_three_minute_handoff(self):
        from batch_continuation import Continuation
        Continuation(self.m)
        auth = Path(self.tmp.name)/'authorization.json'
        auth.write_text('{"approvedActions":["save"]}')
        digest = hashlib.sha256(auth.read_bytes()).hexdigest()
        review, writer = 'probe:review', 'probe:prepare'
        self.w.register(dict(id='probe',authorization='fixture', finalSubmit=False, reviewPolicy='role-chain',stages=[
            dict(id='review',kind='final-review',owner='central',task='review'),
            dict(id='prepare',kind='prepare',owner='terra',task='save '+digest)]))
        sender = lambda *args, **kwargs: SimpleNamespace(returncode=0,stdout='accepted',stderr='')
        self.w.dispatch(run=sender, limit=10)
        self.w.claim('central',review)
        self.w.reconcile()
        def count(sql, args):
            return self.m.db.execute(sql,args).fetchone()[0]
        self.m.event('central','USER_SCOPE_UPDATED',writer,dict(authorization=str(auth),sha256=digest))
        start=count("SELECT at FROM events WHERE job=? AND kind='USER_SCOPE_UPDATED'",(writer,))
        for elapsed,expected in [(179,0),(180,1),(181,1)]:
            with patch('workflow.time.time',return_value=start+elapsed):
                self.w.reconcile()
            self.assertEqual(count("SELECT count(*) FROM outbox o JOIN incidents i ON i.id=o.incident WHERE i.job=? AND o.recipient='central'",(review,)),expected)
        self.m.db.close()
        self.m=Manager(str(Path(self.tmp.name)/'test.db'))
        self.w=Workflow(self.m)
        with patch('workflow.time.time',return_value=start+185):
            self.w.reconcile()
        self.assertEqual(count("SELECT count(*) FROM outbox o JOIN incidents i ON i.id=o.incident WHERE i.job=?",(review,)),1)
        self.assertEqual(count('SELECT count(*) FROM workflow_delivery WHERE job=?',(writer,)),0)
        # Only the editorial gate and external transport are test doubles.
        # Use the real finish, observed work binding and collector state transitions.
        with patch('platform_completion.verify_release',return_value={'status':'READY_FOR_RENDER'}):
            self.w.finish('central',review,'probe-turn',[str(auth)])
        peers=self.m.peer_reviews()
        peers.tx(lambda:peers.enqueue('central','probe-turn',[dict(callId='fixture-review',timestamp=datetime.fromtimestamp(time.time(),timezone.utc).isoformat())]))
        self.w.reconcile()
        self.w.reconcile()
        self.w.dispatch(run=sender, limit=10)
        self.w.claim('terra',writer)
        self.w.claim('terra',writer)
        self.assertEqual(count("SELECT count(*) FROM workflow_delivery WHERE job=? AND purpose='execute'",(writer,)),1)
        self.assertEqual(count("SELECT count(*) FROM events WHERE kind='claim' AND job=?",(writer,)),1)


