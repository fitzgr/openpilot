import time
import unittest
from types import SimpleNamespace as NS

from openpilot.drivebuddy_shadow.aux_telemetry_reader import AuxTelemetryReader, extract_signals
from openpilot.drivebuddy_shadow.test_receiver import make_reader


class AuxTelemetryTests(unittest.TestCase):
    def test_toyota_cruise_values_are_distinct_and_keep_native_units(self):
        reader = make_reader()
        state = reader._subscriber["carState"]
        state.cruiseState = NS(enabled=True, available=True, speed=24.0, speedCluster=88 / 3.6)
        state.vCruise = 86.4
        state.vCruiseCluster = 88.0
        reader._read_state()
        signals = reader.telemetry_snapshot()["signals"]
        self.assertAlmostEqual(signals["cruiseState.speed"] * 3.6, 86.4)
        self.assertAlmostEqual(signals["cruiseState.speedCluster"] * 3.6, 88.0)
        self.assertEqual(signals["vCruiseCluster"], 88.0)
        self.assertTrue(signals["cruiseState.enabled"])

    def test_no_lead_does_not_report_zero_metres(self):
        state = NS(leadOne=NS(present=False, dRel=0.0), leadTwo=NS(present=True, dRel=43.2, vRel=-1.0, vLead=20.0, radar=True))
        signals = extract_signals("radarState", state)
        self.assertFalse(signals["leadOne.present"])
        self.assertNotIn("leadOne.dRel", signals)
        self.assertEqual(signals["leadTwo.dRel"], 43.2)

    def test_driver_monitoring_scalar_only(self):
        state = NS(alertLevel="one", activePolicy="vision", lockout=False,
                   visionPolicyState=NS(faceDetected=True, isDistracted=False, awarenessPercent=90, privateFrame="ignored"))
        signals = extract_signals("driverMonitoringState", state)
        self.assertEqual(signals["visionPolicyState.awarenessPercent"], 90)
        self.assertNotIn("visionPolicyState.privateFrame", signals)

    def test_driver_model_scores_are_scalar_and_no_biometric_geometry_or_frames(self):
        model = NS(frameId=123, rawPredictions=b"private",
                   leftDriverData=NS(faceProb=0.9, phoneProb=0.12, sleepProb=0.02,
                                     facePosition=[1, 2], leftBlinkProb=0.1),
                   rightDriverData=NS(faceProb=float("nan")))
        signals = extract_signals("driverStateV2", model)
        self.assertEqual(signals["leftDriverData.sleepProb"], 0.02)
        self.assertEqual(signals["leftDriverData.phoneProb"], 0.12)
        self.assertNotIn("rawPredictions", signals)
        self.assertNotIn("leftDriverData.facePosition", signals)
        self.assertNotIn("rightDriverData.faceProb", signals)

    def test_distracted_types_and_alerts(self):
        dm = NS(alertLevel="two", activePolicy="vision", lockout=False,
                visionPolicyState=NS(distractedTypes=NS(pose=True, eye=False, phone=False),
                                     pose=NS(pitch=0.1, yaw=-0.2, uncertainty=0.03)))
        signals = extract_signals("driverMonitoringState", dm)
        self.assertEqual(signals["alertLevel"], "two")
        self.assertIs(signals["visionPolicyState.distractedTypes.pose"], True)
        self.assertIs(signals["visionPolicyState.distractedTypes.phone"], False)
        self.assertEqual(signals["visionPolicyState.pose.yaw"], -0.2)

    def test_native_device_state_is_read_only_scalar(self):
        self.assertEqual(extract_signals("deviceState", NS(started=True, privateData="ignored")), {"started": True})
        self.assertEqual(extract_signals("deviceState", NS(started=False)), {"started": False})
        self.assertEqual(extract_signals("deviceState", NS()), {})

    def test_stale_sample_is_unavailable(self):
        reader = AuxTelemetryReader()
        reader._samples["radarState"] = (time.monotonic() - 3, 1000, {"leadOne.present": True})
        self.assertFalse(reader.snapshot("radarState")["available"])
        self.assertEqual(reader.snapshot("radarState")["signals"], {})
        reader._samples["radarState"] = (time.monotonic(), 1000, {"leadOne.present": False})
        self.assertTrue(reader.snapshot("radarState")["available"])


if __name__ == "__main__":
    unittest.main()
