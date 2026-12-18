"""Offline handcart adapter tests. No downstream requests leave this process."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from api.h2_unified_flip_api import FlipCoordinator


class FlipAdapterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.api = FlipCoordinator("http://example.invalid", Path(directory.name) / "task.json")
        self.api._request = Mock()
        thread = patch("api.h2_unified_flip_api.threading.Thread")
        thread.start()
        self.addCleanup(thread.stop)

    def test_motor_direction_and_status(self):
        for task, direction in (("clockwise", "right"), ("counterclockwise", "left")):
            self.api._request.reset_mock()
            self.api._request.side_effect = [{"job_id": "fake"}, {"state": "DONE"}]
            job = self.api.start("right", task, 1)
            self.api._run(job["task_id"])
            self.assertEqual(self.api._request.call_args_list[0].args, (
                "/v1/handcart/jobs", {"motor_action": direction, "process_restart": False},
            ))
            self.assertEqual(self.api.snapshot()["result"]["code_name"], "SUCCESS")

    def test_rejects_other_hand_and_overlapping_jobs(self):
        with self.assertRaises(NotImplementedError):
            self.api.start("left", "clockwise", 1)
        job = self.api.start("right", "clockwise", 1)
        with self.assertRaises(RuntimeError):
            self.api.start("right", "clockwise", 1)
        self.api.abort()
        self.api._run(job["task_id"])
        self.api._request.assert_not_called()
        self.assertEqual(self.api.snapshot()["result"]["code_name"], "ABORTED")

    def test_restart_does_not_replay_an_interrupted_command(self):
        self.api.start("right", "counterclockwise", 1)
        restored = FlipCoordinator(self.api.orin_url, self.api.state_file)
        self.assertEqual(restored.snapshot()["result"]["code_name"], "DISPATCH_ERROR")
        self.assertEqual(restored.snapshot()["state"], "done")
