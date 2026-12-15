import subprocess
import unittest
from types import SimpleNamespace
from cli_runtime import activate_queued_delivery

SOL='d5669a38-93a6-52f2-914e-3b493fcbd92c'
MID='0ed3b3ba-9447-5676-b6eb-9bd4217ff27a'

class ActivationTests(unittest.TestCase):
    def result(self,code=0,thread=SOL):
        return SimpleNamespace(returncode=code,stdout=f'Queued message {MID} for thread {thread}.\n',stderr='')
    def test_exact_receipt_opens_only_existing_thread_without_enqueue(self):
        calls=[]
        def run(args,**kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=0,stderr='')
        result=activate_queued_delivery(self.result(),SOL,run)
        self.assertEqual(len(calls),1)
        self.assertIn('codex://threads/'+SOL,calls[0][-1])
        self.assertNotIn('queue',calls[0])
        self.assertFalse(result['workerStarted'])
        self.assertEqual(result['state'],'ACTIVATION_REQUESTED')
    def test_failed_or_wrong_receipt_never_opens(self):
        def fail(*a,**k): self.fail('must not activate')
        for result,thread in [(self.result(1),SOL),(self.result(thread=MID),SOL),(self.result(),MID)]:
            self.assertEqual(activate_queued_delivery(result,thread,fail)['state'],'NOT_ACTIVATED')
    def test_timeout_does_not_retry_or_claim_execution(self):
        calls=[]
        def run(*a,**k):
            calls.append(a)
            raise subprocess.TimeoutExpired('activation',15)
        result=activate_queued_delivery(self.result(),SOL,run)
        self.assertEqual(len(calls),1)
        self.assertEqual(result['state'],'ACTIVATION_UNKNOWN')
        self.assertFalse(result['workerStarted'])

if __name__=='__main__': unittest.main()
