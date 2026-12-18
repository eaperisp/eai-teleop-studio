import unittest
from unittest.mock import Mock

from hand_web.adapters.brainco import BraincoAdapter


class BraincoCommandFeedbackTests(unittest.TestCase):
    def adapter(self, status):
        adapter = BraincoAdapter()
        adapter._sdk = Mock()
        adapter._sdk.status.return_value = status
        adapter._sdk.command.return_value = [0.2] * 6
        return adapter

    def test_no_feedback_does_not_publish_or_report_success(self):
        for hand in ({}, {"online": False, "positions": None},
                     {"online": False, "positions": [0.1] * 6},
                     {"online": True, "positions": None},
                     {"online": True, "positions": [0.1] * 5}):
            with self.subTest(hand=hand):
                adapter = self.adapter({"connected": True, "hands": {"right": hand}})
                with self.assertRaisesRegex(RuntimeError, "右手.*实时反馈"):
                    adapter.command("right", [0.2] * 6, 500)
                adapter._sdk.command.assert_not_called()

    def test_actual_online_hand_can_receive_command(self):
        for side in ("left", "right"):
            with self.subTest(side=side):
                adapter = self.adapter({"connected": True, "hands": {
                    side: {"online": True, "positions": [0.1] * 6}}})
                result = adapter.command(side, [0.2] * 6, 500)
                self.assertTrue(result["ok"])
                self.assertEqual(result["positions"], [0.2] * 6)
                adapter._sdk.command.assert_called_once_with(side, [0.2] * 6, 500)

    def test_disconnected_sdk_error_is_preserved(self):
        adapter = self.adapter({"connected": False, "error": "serial disconnected"})
        with self.assertRaisesRegex(RuntimeError, "serial disconnected"):
            adapter.command("right", [0.2] * 6, 500)
        adapter._sdk.command.assert_not_called()

if __name__ == "__main__":
    unittest.main()
