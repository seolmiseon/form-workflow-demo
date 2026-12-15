import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

from peer_collector import atomic_write, main, pid_alive, read_status, status_is_live, tick


class CollectorStatusTests(unittest.TestCase):
    def setUp(self):
        preflight=patch('dispatch_preflight.probe',return_value={'ready':True})
        preflight.start();self.addCleanup(preflight.stop)

    def test_preflight_failure_blocks_manager_and_preserves_reason(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            status=Path(directory)/'status.json'
            with patch('peer_collector.lock_file',return_value=MagicMock()), patch('peer_collector.Manager') as manager, patch('dispatch_preflight.probe',return_value={'ready':False,'category':'RUNTIME_DB_ACCESS_FAILED'}):
                with self.assertRaises(SystemExit):main(['--once','--status-file',str(status)])
                manager.assert_not_called()
            self.assertEqual(read_status(status)['state'],'blocked')

    def test_fresh_running_status_needs_matching_live_pid(self):
        now = time.time()
        status = {"pid": 77, "state": "running", "updated": now}
        self.assertTrue(status_is_live(status, now=now + 2, expected_pid=77, alive=lambda pid: pid == 77))
        self.assertFalse(status_is_live(status, now=now + 2, expected_pid=78, alive=lambda _: True))
        self.assertFalse(status_is_live(status, now=now + 16, expected_pid=77, alive=lambda _: True))
        self.assertFalse(status_is_live(status, now=now - 1, expected_pid=77, alive=lambda _: True))
        self.assertFalse(status_is_live({**status, "state": "stopped"}, now=now, alive=lambda _: True))
        self.assertFalse(status_is_live(status, now=now, alive=lambda _: False))

    def test_atomic_status_round_trip(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "status.json"
            atomic_write(path, {"pid": os.getpid(), "state": "running", "updated": 1})
            self.assertEqual(read_status(path)["pid"], os.getpid())
            self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_windows_path_uses_read_only_pid_probe(self):
        with patch("peer_collector.os.name", "nt"), patch("peer_collector.windows_pid_alive", return_value=True) as probe:
            self.assertTrue(pid_alive(77))
            probe.assert_called_once_with(77)

    def test_failure_is_not_overwritten_as_stopped(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            status = Path(directory) / "status.json"
            with patch("peer_collector.lock_file", return_value=MagicMock()), patch("peer_collector.Manager", side_effect=RuntimeError("boom")):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    main(["--once", "--status-file", str(status)])
            record = read_status(status)
            self.assertEqual(record["state"], "failed")
            self.assertIn("boom", record["error"])

    def test_once_tick_error_is_not_overwritten_as_stopped(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            status = Path(directory) / "status.json"
            with patch("peer_collector.lock_file", return_value=MagicMock()), patch("peer_collector.Manager"), patch("peer_collector.tick", side_effect=RuntimeError("tick failed")):
                main(["--once", "--status-file", str(status)])
            record = read_status(status)
            self.assertEqual(record["state"], "degraded")
            self.assertIn("tick failed", record["error"])

    def test_tick_checks_deadlines_before_couriering_manager_pending_outbox(self):
        manager = MagicMock()
        manager.collect_peer_activity.return_value = {"observed": 1}
        manager.db.execute.return_value.fetchall.return_value = [("WAITING_REVIEWS", 2)]
        courier = MagicMock()
        courier.dispatch.return_value = [{"outboxId": 8, "state": "DISPATCHED"}]
        with patch("peer_collector.OutboxAdapter", return_value=courier) as adapter, patch("batch_continuation.Continuation") as continuation, patch("workflow_continuation.WorkflowContinuation") as workflow_continuation:
            workflow_continuation.return_value.detect.return_value = []
            result = tick(manager)
        manager.tick.assert_called_once_with()
        adapter.assert_called_once_with(manager)
        courier.dispatch.assert_called_once_with(limit=1)
        self.assertEqual(result["scanned"], {"observed": 1})
        self.assertEqual(result["dispatched"], [{"outboxId": 8, "state": "DISPATCHED"}])


if __name__ == "__main__":
    unittest.main()
