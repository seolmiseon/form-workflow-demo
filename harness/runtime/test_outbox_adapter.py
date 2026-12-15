import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from manager import Manager
from outbox_adapter import OutboxAdapter, THREADS


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root=Path(self.temp.name)
        self.manager=Manager(self.root/'state.db')
        artifact=self.root/'artifact.py'; artifact.write_text('value = 1')
        contract=self.root/'contract.json'; contract.write_text(json.dumps({
            'schema':'local-check-v1','job':'canary','profile':'python-syntax-v1',
            'artifact':str(artifact),'sha256':hashlib.sha256(artifact.read_bytes()).hexdigest()}))
        self.manager.apply({'action':'register','actor':'central','job':'canary','owner':'terra',
                            'resource':'canary','contract':str(contract),'timeoutSeconds':1})
        self.manager.tick(time.time()+10)
        self.calls=[]

    def tearDown(self):
        self.manager.db.close(); self.temp.cleanup()

    def run_ok(self, command, **_):
        self.calls.append(command)
        return SimpleNamespace(returncode=0,stdout='queued',stderr='')

    def test_dispatch_contains_exact_current_incident_evidence(self):
        evidence=json.dumps({'report':'fresh-saved-report.json','requiredAction':'checkpoint then finish'})
        self.manager.db.execute('UPDATE incidents SET evidence=?',(evidence,))
        OutboxAdapter(self.manager,run=self.run_ok,executable='fake-codex').dispatch()
        self.assertIn('fresh-saved-report.json',self.calls[0][-1])
        self.assertIn('checkpoint then finish',self.calls[0][-1])

    def test_replaced_assignment_does_not_send_reserved_recovery(self):
        adapter=OutboxAdapter(self.manager,run=self.run_ok,executable='fake-codex')
        reserved=adapter.reserve(1)
        self.assertEqual(len(reserved),1)
        self.manager.db.execute("UPDATE jobs SET generation=generation+1 WHERE id='canary'")
        self.manager.retire_obsolete_recoveries()
        adapter.reserve=lambda limit: reserved
        self.assertEqual(adapter.dispatch(),[])
        self.assertEqual(self.calls,[])
        state=self.manager.db.execute("SELECT state FROM outbox WHERE id=?",(reserved[0]['outbox_id'],)).fetchone()[0]
        self.assertEqual(state,'CANCELLED')

    def test_reserves_and_queues_one_message_once(self):
        adapter=OutboxAdapter(self.manager,run=self.run_ok,executable='fake-codex')
        self.assertEqual(adapter.dispatch(canary=True),[{'outboxId':1,'state':'DISPATCHED'}])
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][:4],['fake-codex','queue','--thread',THREADS['sol']])
        self.assertIn('CANARY_ACK recovery-',self.calls[0][-1])
        self.assertEqual(adapter.dispatch(canary=True),[])
        self.assertEqual(len(self.calls),1)
        state=self.manager.status()['outbox'][0]
        self.assertEqual(state['state'],'DISPATCHED')
        self.assertIn('recovery-',state['receipt'])

    def test_ambiguous_queue_failure_is_never_retried_automatically(self):
        def timeout(*_, **__):
            raise TimeoutError('queue transport timed out')
        adapter=OutboxAdapter(self.manager,run=timeout)
        self.assertEqual(adapter.dispatch(),[{'outboxId':1,'state':'DISPATCH_UNKNOWN'}])
        self.assertEqual(adapter.dispatch(),[])
        self.assertEqual(self.manager.status()['outbox'][0]['state'],'DISPATCH_UNKNOWN')

    def test_actionable_resume_message_is_dispatched_once_without_completing_work(self):
        adapter=OutboxAdapter(self.manager,run=self.run_ok,executable='fake-codex')
        self.assertEqual(adapter.dispatch(),[{'outboxId':1,'state':'DISPATCHED'}])
        message=self.calls[0][-1]
        self.assertIn('claim-recovery --actor sol --incident 1',message)
        for step in ('인수만 하고 종료하지 않는다','원문 수정 후 저장','미완료 항목부터 재개',
                     '재열람','세대가 달라졌으면 재실행하지','finish','최종 입사지원을 제출하지'):
            self.assertIn(step,message)
        self.assertNotIn('First claim only',message)
        self.assertEqual(adapter.dispatch(),[])
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.manager.db.execute('SELECT state FROM recovery_leases').fetchone()[0],'PENDING')

    def test_old_generation_is_not_sent_or_claimed(self):
        self.manager.db.execute('UPDATE jobs SET generation=generation+1')
        self.assertEqual(OutboxAdapter(self.manager,run=self.run_ok).dispatch(),[])
        self.assertFalse(self.calls)
        with self.assertRaisesRegex(ValueError,'obsolete recovery'):
            self.manager.apply({'action':'claim_recovery','actor':'sol','incident':1})

    def test_completed_job_is_not_sent_or_claimed(self):
        for state in ('HANDED_OFF','AWAITING_USER','VERIFIED','CANCELLED'):
            self.manager.db.execute('UPDATE jobs SET state=?',(state,))
            self.assertEqual(OutboxAdapter(self.manager,run=self.run_ok).dispatch(),[])
            with self.assertRaisesRegex(ValueError,'obsolete recovery'):
                self.manager.apply({'action':'claim_recovery','actor':'sol','incident':1})
        self.assertFalse(self.calls)

    def test_state_changes_after_reservation(self):
        adapter=OutboxAdapter(self.manager,run=self.run_ok)
        reserve=adapter.reserve
        def changed(limit):
            rows=reserve(limit)
            self.manager.db.execute('UPDATE jobs SET generation=generation+1')
            return rows
        adapter.reserve=changed
        self.assertEqual(adapter.dispatch(),[])
        self.assertFalse(self.calls)
        self.assertEqual(self.manager.db.execute('SELECT state FROM outbox').fetchone()[0],'CANCELLED')


if __name__=='__main__':
    unittest.main()
