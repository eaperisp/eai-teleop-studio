"""Regression: absent hand feedback must never cause an unbounded DDS read."""
import unittest
from types import SimpleNamespace

from teleop.robot_control.devices.brainco.dds_transport import BraincoDDSTransport
from teleop.robot_control.devices.inspire_dfx.sdk import InspireDFXHandSDK
from teleop.robot_control.devices.inspire_ftp.sdk import InspireHandSDK


class BoundedSubscriber:
    def __init__(self, sample=None, failure=False):
        self.sample = sample
        self.failure = failure
        self.calls = []

    def Read(self, timeout=None):
        self.calls.append(timeout)
        if timeout is None or timeout <= 0:
            raise AssertionError("CycloneDDS would wait indefinitely for absent feedback")
        if self.failure:
            raise TypeError("DDS sample decode failed")
        return self.sample


class DDSReadTimeoutTests(unittest.TestCase):
    def reader(self, kind, subscriber):
        if kind == "brainco":
            sdk = BraincoDDSTransport(sides="right", continuous_publish=True)
            sdk._connected = True
            sdk._subscribers = {"right": subscriber}
            return lambda timeout: sdk.read_states(timeout), sdk
        if kind == "dfx":
            sdk = InspireDFXHandSDK(enable_left=False)
            sdk._initialized = True
            sdk._subscriber = subscriber
            return lambda timeout: sdk.read_states(timeout), sdk
        sdk = InspireHandSDK(enable_left=False)
        sdk._initialized = True
        sdk._publishers = {"right": object()}
        sdk._subscribers = {"right": subscriber}
        return lambda timeout: sdk.read_states(timeout), sdk

    def test_no_feedback_zero_timeout_remains_bounded(self):
        for kind in ("brainco", "dfx", "ftp"):
            with self.subTest(kind=kind):
                subscriber = BoundedSubscriber()
                read, _ = self.reader(kind, subscriber)
                self.assertIsNone(read(0.0)["right"])
                self.assertEqual(subscriber.calls, [0.001])

    def test_requested_positive_timeout_is_preserved(self):
        for kind in ("brainco", "dfx", "ftp"):
            with self.subTest(kind=kind):
                subscriber = BoundedSubscriber()
                read, _ = self.reader(kind, subscriber)
                self.assertIsNone(read(0.05)["right"])
                self.assertEqual(subscriber.calls, [0.05])

    def test_decode_failure_is_never_retried_without_timeout(self):
        for kind in ("brainco", "dfx", "ftp"):
            with self.subTest(kind=kind):
                subscriber = BoundedSubscriber(failure=True)
                read, sdk = self.reader(kind, subscriber)
                if kind == "brainco":
                    self.assertIsNone(read(0.02)["right"])
                    self.assertIn("DDS sample decode failed", sdk.status()["error"])
                else:
                    with self.assertRaises(TypeError):
                        read(0.02)
                self.assertTrue(subscriber.calls)
                self.assertTrue(all(timeout == 0.02 for timeout in subscriber.calls))

    def test_available_feedback_is_still_decoded(self):
        motor_sample = SimpleNamespace(states=[SimpleNamespace(q=0.25) for _ in range(12)])
        samples = {"brainco": motor_sample, "dfx": motor_sample,
                   "ftp": SimpleNamespace(angle_act=[250] * 6)}
        for kind, sample in samples.items():
            with self.subTest(kind=kind):
                subscriber = BoundedSubscriber(sample)
                read, _ = self.reader(kind, subscriber)
                state = read(0.0)["right"]
                values = state.positions if kind == "brainco" else state.angles
                self.assertEqual(tuple(values), (250 if kind == "ftp" else 0.25,) * 6)


if __name__ == "__main__":
    unittest.main()
