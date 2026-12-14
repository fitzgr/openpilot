import json
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from openpilot.drivebuddy_shadow.receiver import make_handler, validate
from openpilot.drivebuddy_shadow.comma_carstate_reader import CommaCarStateReader
from openpilot.drivebuddy_shadow.display_test import ACK_SCHEMA, SCHEMA, read_receipt_label, write_receipt


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time() * 1000)
        self.payload = {
            "schema": "drivebuddy.speed_advisory.v2",
            "mode": "shadow_only",
            "timestampMs": self.now,
            "postedSpeedKph": 60,
            "offsetKph": 8,
            "targetSpeedKph": 68,
            "source": "collected",
            "driveId": "12345",
        }

    def test_valid_suggestion_acknowledges_without_vehicle_control(self):
        result = validate(self.payload, self.now)
        self.assertTrue(result["accepted"])
        self.assertFalse(result["appliedToVehicle"])
        self.assertEqual((result["postedSpeedKph"], result["targetSpeedKph"]), (60, 68))

    def test_speed_increase_and_decrease_examples(self):
        for posted, expected in [(40, 48), (60, 68), (80, 88), (100, 108), (110, 118)]:
            with self.subTest(posted=posted):
                result = validate({**self.payload, "postedSpeedKph": posted, "targetSpeedKph": expected}, self.now)
                self.assertEqual(result["targetSpeedKph"], expected)

    def test_reject_non_shadow_mode(self):
        with self.assertRaises(ValueError):
            validate({**self.payload, "mode": "control"}, self.now)

    def test_reject_old_schema(self):
        with self.assertRaises(ValueError):
            validate({**self.payload, "schema": "drivebuddy.speed_advisory.v1"}, self.now)

    def test_reject_stale_data(self):
        with self.assertRaises(ValueError):
            validate({**self.payload, "timestampMs": self.now - 11_000}, self.now)

    def test_reject_missing_or_wrong_offset(self):
        for offset in (None, 0, 9, True, "8"):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                validate({**self.payload, "offsetKph": offset}, self.now)

    def test_reject_target_that_does_not_match_posted_speed(self):
        with self.assertRaises(ValueError):
            validate({**self.payload, "targetSpeedKph": 60}, self.now)

    def test_reject_bad_speed_types_and_ranges(self):
        for speed in (None, True, -1, 250, 60.5, "60"):
            with self.subTest(speed=speed), self.assertRaises(ValueError):
                validate({**self.payload, "postedSpeedKph": speed}, self.now)

    def test_reject_uncollected_speed_source(self):
        with self.assertRaises(ValueError):
            validate({**self.payload, "source": "osm"}, self.now)

    def test_reject_missing_drive_id(self):
        with self.assertRaises(ValueError):
            validate({**self.payload, "driveId": ""}, self.now)


class HTTPReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.log_path = str(Path(self.temp.name) / "shadow.jsonl")
        self.token = "test-token-at-least-16-chars"
        self.telemetry = Mock(return_value=None)
        self.receipt_path = Path(self.temp.name) / "receipt.json"
        self.receipt_writer = Mock(side_effect=lambda ack: write_receipt(ack, self.receipt_path))
        self.http = ThreadingHTTPServer(("127.0.0.1", 0),
                                       make_handler(self.token, self.log_path, telemetry_provider=self.telemetry,
                                                    receipt_writer=self.receipt_writer))
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.http.server_address[1]}"
        self.payload = {
            "schema": "drivebuddy.speed_advisory.v2",
            "mode": "shadow_only",
            "timestampMs": int(time.time() * 1000),
            "postedSpeedKph": 60,
            "offsetKph": 8,
            "targetSpeedKph": 68,
            "source": "manual_test",
            "driveId": "0",
        }

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def test_post_then_status_and_log(self):
        request = Request(self.endpoint + "/v1/advisory",
                          data=json.dumps(self.payload).encode("utf-8"),
                          headers={"X-DriveBuddy-Token": self.token, "Content-Type": "application/json"},
                          method="POST")
        with urlopen(request, timeout=3) as response:
            ack = json.loads(response.read())
        self.assertEqual(ack["targetSpeedKph"], 68)
        self.assertFalse(ack["appliedToVehicle"])
        status_request = Request(self.endpoint + "/v1/status",
                                 headers={"X-DriveBuddy-Token": self.token})
        with urlopen(status_request, timeout=3) as response:
            status = json.loads(response.read())
        self.assertEqual(status["lastReceived"]["advisory"]["postedSpeedKph"], 60)
        self.assertFalse(status["appliedToVehicle"])
        self.assertEqual(len(Path(self.log_path).read_text().splitlines()), 1)

    def test_reject_missing_token(self):
        request = Request(self.endpoint + "/v1/advisory",
                          data=json.dumps(self.payload).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 401)
        self.assertFalse(Path(self.log_path).exists())

    def test_telemetry_auth_checks_before_reading(self):
        for headers in ({}, {"X-DriveBuddy-Token": "wrong"}, {"X-DriveBuddy-Token": "wrong-é"}):
            with self.subTest(headers=headers), self.assertRaises(HTTPError) as error:
                urlopen(Request(self.endpoint + "/v1/telemetry", headers=headers), timeout=3)
            self.assertEqual(error.exception.code, 401)
        self.telemetry.assert_not_called()

    def test_display_only_cruise_receipt(self):
        path = self.endpoint + "/v1/cruise-preview"
        payload = {"schema": SCHEMA, "mode": "shadow_only", "timestampMs": int(time.time() * 1000),
                   "appliedToVehicle": False, "requestId": "a73a6e0a-7474-4a31-a235-c38171ef4930"}

        def post(overrides, token=self.token):
            return urlopen(Request(path, data=json.dumps(payload | overrides).encode(),
                                   headers={"X-DriveBuddy-Token": token}), timeout=3)

        with self.assertRaises(HTTPError) as error:
            post({"deltaKph": 1}, token="wrong")
        self.assertEqual(error.exception.code, 401)
        for update in ({"deltaKph": True}, {"deltaKph": 2}, {"deltaKph": "1"},
                       {"deltaKph": 1, "mode": "control"}, {"deltaKph": 1, "timestampMs": 0},
                       {"deltaKph": 1, "targetSpeedKph": 80}, {"deltaKph": 1, "appliedToVehicle": True},
                       {"deltaKph": 1, "requestId": "invalid"}):
            with self.subTest(update=update), self.assertRaises(HTTPError) as error:
                post(update)
            self.assertEqual(error.exception.code, 400)
        self.receipt_writer.assert_not_called()

        for delta in (1, -1):
            with post({"deltaKph": delta}) as response:
                ack = json.load(response)
            self.assertEqual(ack["deltaKph"], delta)
            self.assertEqual(ack["schema"], ACK_SCHEMA)
            self.assertEqual(ack["requestId"], payload["requestId"])
            self.assertIs(ack["accepted"], True)
            self.assertIs(ack["appliedToVehicle"], False)
            self.assertEqual(read_receipt_label(self.receipt_path), f"Drive Buddy test received  {delta:+d} km/h")
        with patch("time.monotonic_ns", return_value=time.monotonic_ns() + 31_000_000_000):
            self.assertEqual(read_receipt_label(self.receipt_path), "")
        self.assertFalse(Path(self.log_path).exists())

    def test_speed_sign_status_requires_auth_and_reports_unavailable(self):
        path = self.endpoint + "/v1/sign-suggestions"
        with self.assertRaises(HTTPError) as error:
            urlopen(path, timeout=3)
        self.assertEqual(error.exception.code, 401)
        with urlopen(Request(path, headers={"X-DriveBuddy-Token": self.token}), timeout=3) as response:
            self.assertEqual(json.load(response), {
                "schema": "drivebuddy.sign_suggestions.v1", "mode": "shadow_only",
                "appliedToVehicle": False, "available": False, "reason": "detector_unavailable", "source": "unavailable", "suggestions": [],
            })

    def test_telemetry_response_and_provider_failure(self):
        request = Request(self.endpoint + "/v1/telemetry", headers={"X-DriveBuddy-Token": self.token})
        reader = make_reader()
        reader._supported = True
        reader._can_socket = object()
        frame = SimpleNamespace(address=0x3F6, src=0, dat=bytes([0x81, 0x84, 0, 0, 0, 0, 0, 0]))
        captured_ns = time.monotonic_ns() - 300_000_000
        reader._receive_can = Mock(side_effect=[
            SimpleNamespace(valid=True, logMonoTime=captured_ns, can=[frame]),
            None,
        ])
        reader._read_state()
        self.telemetry.side_effect = (reader.telemetry_snapshot(), RuntimeError("private error"))
        with urlopen(request, timeout=3) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers.get_content_type(), "application/json")
            body = response.read()
        self.assertLess(len(body), 16 * 1024)
        payload = json.loads(body)
        self.assertEqual(payload["schema"], "drivebuddy.vehicle_telemetry.v1")
        self.assertEqual(payload["source"], "openpilot.carState")
        self.assertEqual(payload["mode"], "shadow_only")
        self.assertIs(payload["appliedToVehicle"], False)
        self.assertIs(payload["available"], True)
        self.assertAlmostEqual(payload["capturedAtMs"], time.time() * 1000, delta=1000)
        self.assertEqual(payload["signals"]["vEgo"], 12.5)
        for field, expected in (("leftAdjacent", True), ("rightAdjacent", False),
                                ("leftApproaching", False), ("rightApproaching", True),
                                ("bsmAdjacentEnabled", True), ("bsmApproachingEnabled", True),
                                ("bsmDetectionActive", True)):
            self.assertIs(payload["signals"][field], expected)
        self.assertAlmostEqual(payload["capturedAtMs"] - payload["signals"]["bsmCapturedAtMs"], 300, delta=100)
        with urlopen(request, timeout=3) as response:
            unavailable = json.load(response)
        self.assertIs(unavailable["available"], False)
        self.assertIsNone(unavailable["capturedAtMs"])
        self.assertEqual(unavailable["signals"], {})


def make_reader():
    reader = CommaCarStateReader.__new__(CommaCarStateReader)
    reader._lock = threading.Lock()
    reader._latest = None
    reader._supported = False
    reader._params_blob = None
    reader._can_socket = None
    reader._raw_bsm = None
    reader._raw_speed = None
    reader._toyota = False
    state = SimpleNamespace(vEgo=12.5, aEgo=float("nan"), steeringAngleDeg=1.5, standstill=False,
                            brakePressed=False, gasPressed=True, leftBlinker=True, rightBlinker=False,
                            leftBlindspot=True, rightBlindspot=False, privateField="ignored")
    # Use a mapping for the message and attributes for SubMaster metadata.
    class Subscriber(dict):
        update = Mock()

    reader._subscriber = Subscriber(carState=state)
    reader._subscriber.alive = {"carState": True}
    reader._subscriber.valid = {"carState": True}
    reader._subscriber.updated = {"carState": True}
    reader._subscriber.logMonoTime = {"carState": time.monotonic_ns()}
    return reader


class CarStateReaderTests(unittest.TestCase):
    def test_toyota_can_speed_decode_and_freshness(self):
        from openpilot.drivebuddy_shadow.comma_carstate_reader import decode_toyota_speed
        data = bytearray(8)
        data[5:7] = (8750).to_bytes(2, "big")
        data[-1] = (0xB4 + len(data) + sum(data[:-1])) & 255
        self.assertEqual(decode_toyota_speed(0xB4, 0, data), 87.5)
        self.assertIsNone(decode_toyota_speed(0xB4, 2, data))
        self.assertIsNone(decode_toyota_speed(0xB4, 0, data[:-1]))
        data[-1] ^= 1
        self.assertIsNone(decode_toyota_speed(0xB4, 0, data))
        reader = make_reader()
        reader._toyota = True
        reader._read_state()
        reader._raw_speed = (87.5, time.monotonic())
        self.assertEqual(reader.telemetry_snapshot()["signals"]["toyotaCanSpeedKph"], 87.5)
        reader._raw_speed = (87.5, time.monotonic() - 3)
        self.assertNotIn("toyotaCanSpeedKph", reader.telemetry_snapshot()["signals"])
        reader._raw_speed = (87.5, time.monotonic())
        reader._toyota = False
        self.assertNotIn("toyotaCanSpeedKph", reader.telemetry_snapshot()["signals"])

    def test_raw_toyota_bsm_distinguishes_each_bit_and_rejects_other_frames(self):
        from openpilot.drivebuddy_shadow.comma_carstate_reader import decode_toyota_bsm
        for index, mask, expected in ((0, 1, "leftAdjacent"), (0, 2, "rightAdjacent"),
                                      (1, 1, "leftApproaching"), (1, 4, "rightApproaching"),
                                      (0, 128, "bsmAdjacentEnabled"), (1, 128, "bsmApproachingEnabled")):
            payload = bytearray(8)
            payload[index] = mask
            decoded = decode_toyota_bsm(0x3F6, 0, payload)
            self.assertEqual({key for key, value in decoded.items() if value}, {expected})
        self.assertIsNone(decode_toyota_bsm(0x3F6, 2, bytes(8)))
        self.assertIsNone(decode_toyota_bsm(0x3F6, 0, bytes(7)))
        self.assertIsNone(decode_toyota_bsm(0x123, 0, bytes(8)))

    def test_raw_bsm_freshness_and_capability(self):
        reader = make_reader()
        reader._supported = True
        reader._read_state()
        reader._raw_bsm = ({"leftAdjacent": True, "rightApproaching": False}, time.monotonic())
        self.assertIs(reader.telemetry_snapshot()["signals"]["leftAdjacent"], True)
        self.assertIs(reader.telemetry_snapshot()["signals"]["rightApproaching"], False)
        reader._raw_bsm = ({"leftAdjacent": True}, time.monotonic() - 3)
        signals = reader.telemetry_snapshot()["signals"]
        self.assertNotIn("leftAdjacent", signals)
        self.assertNotIn("bsmCapturedAtMs", signals)
        reader._raw_bsm = ({"leftAdjacent": True}, time.monotonic())
        reader._supported = False
        signals = reader.telemetry_snapshot()["signals"]
        self.assertNotIn("leftAdjacent", signals)
        self.assertNotIn("bsmCapturedAtMs", signals)

    def test_allowlist_and_blindspot_capability(self):
        reader = make_reader()
        reader._read_state()
        self.assertEqual(reader.telemetry_snapshot()["signals"], {
            "vEgo": 12.5, "steeringAngleDeg": 1.5, "standstill": False, "brakePressed": False,
            "gasPressed": True, "leftBlinker": True, "rightBlinker": False,
        })
        self.assertFalse(reader.snapshot()["available"])
        reader._supported = True
        reader._read_state()
        telemetry = reader.telemetry_snapshot()
        self.assertIs(telemetry["signals"]["leftBlindspot"], True)
        self.assertIs(telemetry["signals"]["rightBlindspot"], False)
        self.assertIs(reader.snapshot()["vehicleCapabilityConfirmed"], True)
        self.assertEqual(telemetry["capturedAtMs"], reader.telemetry_snapshot()["capturedAtMs"])

    def test_cluster_estimate_is_separate_from_vehicle_speed(self):
        reader = make_reader()
        state = reader._subscriber["carState"]
        state.vEgoCluster = 12.6875
        reader._read_state()
        signals = reader.telemetry_snapshot()["signals"]
        self.assertEqual(signals["vEgo"], 12.5)
        self.assertEqual(signals["vEgoCluster"], 12.6875)
        for invalid in (float("nan"), float("inf"), -1.0):
            state.vEgoCluster = invalid
            reader._read_state()
            self.assertNotIn("vEgoCluster", reader.telemetry_snapshot()["signals"])

    def test_no_sample_invalid_dead_expired_or_future(self):
        reader = make_reader()
        self.assertFalse(reader.telemetry_snapshot()["available"])
        for field in ("valid", "alive"):
            status = getattr(reader._subscriber, field)
            reader._read_state()
            self.assertTrue(reader.telemetry_snapshot()["available"])
            status["carState"] = False
            reader._read_state()
            self.assertFalse(reader.telemetry_snapshot()["available"])
            status["carState"] = True
        reader._read_state()
        with patch("time.monotonic", return_value=time.monotonic() + 3):
            self.assertFalse(reader.telemetry_snapshot()["available"])
            reader._read_state()
        self.assertIsNone(reader.telemetry_snapshot()["capturedAtMs"])
        reader._subscriber.logMonoTime["carState"] = time.monotonic_ns() + 3_000_000_000
        reader._read_state()
        self.assertEqual(reader.telemetry_snapshot()["signals"], {})

    def test_subscription_failure_clears_cache_and_recovers(self):
        reader = make_reader()
        reader._read_state()
        read_state = reader._read_state

        def fail():
            raise RuntimeError("subscription failed")

        def resume():
            self.assertFalse(reader.telemetry_snapshot()["available"])
            read_state()
            self.assertTrue(reader.telemetry_snapshot()["available"])
            raise KeyboardInterrupt

        steps = iter((fail, resume))
        with patch.object(reader, "_detect_capability"), \
             patch.object(reader, "_read_state", side_effect=lambda: next(steps)()), \
             patch("time.sleep"), self.assertRaises(KeyboardInterrupt):
            reader.run()


if __name__ == "__main__":
    unittest.main()


class WifiRecoveryTests(unittest.TestCase):
    def test_disconnected_with_saved_auto_profile_requests_scan(self):
        from openpilot.drivebuddy_shadow.wifi_recovery import recover_once
        state = "GENERAL.STATE:30 (disconnected)\nGENERAL.AUTOCONNECT:yes"
        run = Mock(side_effect=[state, "802-11-wireless:yes", state, ""])
        self.assertEqual(recover_once(run), "scan-requested")
        run.assert_called_with("device", "wifi", "rescan", "ifname", "wlan0")

    def test_does_not_scan_during_connection_or_manual_disconnect(self):
        from openpilot.drivebuddy_shadow.wifi_recovery import recover_once
        for state in [20, 40, 70, 100, 120]:
            run = Mock(return_value=f"GENERAL.STATE:{state} (state)\nGENERAL.AUTOCONNECT:yes")
            self.assertEqual(recover_once(run), "not-disconnected")
            self.assertEqual(run.call_count, 1)
        run = Mock(return_value="GENERAL.STATE:30 (disconnected)\nGENERAL.AUTOCONNECT:no")
        self.assertEqual(recover_once(run), "autoconnect-disabled")
        self.assertEqual(run.call_count, 1)

    def test_no_eligible_profile_and_connection_race(self):
        from openpilot.drivebuddy_shadow.wifi_recovery import recover_once
        state = "GENERAL.STATE:30 (disconnected)\nGENERAL.AUTOCONNECT:yes"
        run = Mock(side_effect=[state, "802-11-wireless:no\nethernet:yes"])
        self.assertEqual(recover_once(run), "no-saved-auto-profile")
        self.assertEqual(run.call_count, 2)
        run = Mock(side_effect=[state, "wifi:yes", "GENERAL.STATE:40 (connecting)\nGENERAL.AUTOCONNECT:yes"])
        self.assertEqual(recover_once(run), "state-changed")
        self.assertEqual(run.call_count, 3)
