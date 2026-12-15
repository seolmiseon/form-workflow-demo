import unittest
from types import SimpleNamespace
from dispatch_preflight import probe,PROBE_THREAD
class DispatchPreflightTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        resolver=patch('dispatch_preflight.codex_executable',return_value='test-only-codex.exe')
        resolver.start();self.addCleanup(resolver.stop)
    def test_config_failure_is_not_a_sent_message(self):
        from unittest.mock import patch,Mock
        send=Mock()
        with patch('dispatch_preflight.codex_executable',side_effect=RuntimeError('missing executable')):
            result=probe(send)
        send.assert_not_called()
        self.assertFalse(result['ready'])
        self.assertEqual(result['category'],'CLI_CONFIGURATION_FAILED')

    def result(self,code,error):
        return probe(lambda *a,**k:SimpleNamespace(returncode=code,stderr=error))
    def test_db_failure(self):
        self.assertEqual(self.result(1,'failed to initialize state database')['category'],'RUNTIME_DB_ACCESS_FAILED')
    def test_negative_target_proves_cli_only(self):
        result=self.result(1,'no rollout found for thread id '+PROBE_THREAD+' (code -32603)')
        self.assertTrue(result['ready']);self.assertFalse(result['workerStarted'])
    def test_zero_or_unknown_never_pass(self):
        for code,error in [(0,''),(1,'permission denied'),(1,'not found')]:self.assertFalse(self.result(code,error)['ready'])
    def test_timeout(self):
        def timeout(*a,**k):raise TimeoutError('timeout')
        self.assertFalse(probe(timeout)['ready'])
