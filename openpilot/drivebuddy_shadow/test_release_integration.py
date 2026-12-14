"""Host smoke test for the release manager, msgq, Cap'n Proto and bridge HTTP API.

The Params fixture supplies serialized CarParams via a temporary file because
the release's on-device Params shared library is built for ARM64.
"""

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import ModuleType
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import openpilot.cereal.messaging as messaging
from opendbc.car.structs import CarParams
from opendbc.car.toyota.values import ToyotaFlags
from openpilot.drivebuddy_shadow.display_test import ACK_SCHEMA, RECEIPT_FILENAME, SCHEMA, read_receipt_label


TOKEN = "release-smoke-test-token"


class ReleaseBridgeTest(unittest.TestCase):
  def test_managed_process_and_toyota_carstate(self):
    with tempfile.TemporaryDirectory() as directory:
      params_file = Path(directory) / "CarParams"
      params_module = ModuleType("openpilot.common.params")
      params_module.Params = object  # Manager imports the type without opening Params.
      # Exec starts a fresh interpreter, so install the host fixtures in the child.
      bootstrap = Path(directory) / "start_bridge.py"
      bootstrap.write_text("""\
import sys
from pathlib import Path
from types import ModuleType

from openpilot.drivebuddy_shadow import bridge

bridge.CONFIG_DIR = Path(__file__).parent

class Params:
  def get(self, key, block=False):
    if key != "CarParams" or block:
      raise AssertionError((key, block))
    path = bridge.CONFIG_DIR / key
    try:
      return path.read_bytes()
    except FileNotFoundError:
      return None

params_module = ModuleType("openpilot.common.params")
params_module.Params = Params
sys.modules[params_module.__name__] = params_module
bridge.main()
""", encoding="utf-8")
      prefix = "drivebuddy-test-" + uuid4().hex
      shm_path = Path("/dev/shm", "msgq_" + prefix)
      shm_path.mkdir()
      self.addCleanup(shm_path.rmdir)
      self.addCleanup((shm_path / "carState").unlink, missing_ok=True)
      self.addCleanup((shm_path / "can").unlink, missing_ok=True)
      from openpilot.drivebuddy_shadow.aux_telemetry_reader import FIELDS
      for stream in FIELDS:
        self.addCleanup((shm_path / stream).unlink, missing_ok=True)
      config_dir = Path(directory)
      pythonpath = os.pathsep.join(filter(None, (str(Path.cwd()), os.environ.get("PYTHONPATH"))))
      with patch.dict(os.environ, OPENPILOT_PREFIX=prefix, PYTHONPATH=pythonpath), \
           patch.dict("sys.modules", {"openpilot.common.params": params_module}):
        config = importlib.import_module("openpilot.system.manager.process_config")
        native_process = importlib.import_module("openpilot.system.manager.process").NativeProcess
        configured = config.managed_processes["drivebuddy_shadow"]
        self.assertIsInstance(configured, native_process)
        self.assertEqual(configured.cwd, ".")
        self.assertEqual(configured.cmdline, ["/usr/local/venv/bin/python3", "-m", "openpilot.drivebuddy_shadow.bridge"])
        process = native_process(configured.name, configured.cwd, [sys.executable, str(bootstrap)], configured.should_run)
        with patch.object(config.os.path, "isfile", side_effect=lambda path: (config_dir / Path(path).name).is_file()):
          self.assertFalse(process.should_run(False, None, None))
          (config_dir / "token").write_text(TOKEN, encoding="utf-8")
          self.assertFalse(process.should_run(False, None, None))
          (config_dir / "enable").touch()
          self.assertTrue(process.should_run(False, None, None))
          self.assertTrue(process.should_run(True, None, None))
          (config_dir / "token").unlink()
          self.assertFalse(process.should_run(True, None, None))
          (config_dir / "token").write_text(TOKEN, encoding="utf-8")
        publisher = messaging.PubMaster(["carState", "radarState"])

        def set_params(brand, flags, not_car=False):
          # Match production's atomic replacement of a Params value.
          staging = params_file.with_suffix(".new")
          staging.write_bytes(CarParams.new_message(brand=brand, flags=int(flags), notCar=not_car).to_bytes())
          staging.replace(params_file)

        def read_status(token=TOKEN, endpoint="blindspots"):
          request = Request(f"http://127.0.0.1:8765/v1/{endpoint}", headers={"X-DriveBuddy-Token": token})
          with urlopen(request, timeout=1) as response:
            return json.load(response)

        def wait_for(expected, *, send=None, telemetry_available=None):
          deadline = time.monotonic() + 4
          latest = None
          while time.monotonic() < deadline:
            self.assertTrue(process.proc.is_alive(), process.proc.exitcode)
            if send is not None:
              publisher.send("carState", send())
            try:
              latest = read_status()
            except OSError:
              time.sleep(0.03)
              continue
            self.assertIs(latest["appliedToVehicle"], False)
            actual = latest["available"], latest["leftBlindspot"], latest["rightBlindspot"]
            if actual == expected:
              if telemetry_available is None:
                return
              telemetry = read_status(endpoint="telemetry")
              if telemetry["available"] is telemetry_available:
                return telemetry
            time.sleep(0.03)
          self.fail(f"Expected {expected}, received {latest}")

        def car_state(left, right, *, valid=True, old=False):
          message = messaging.new_message("carState", valid=valid)
          message.carState.vEgo = 12.5
          message.carState.vEgoCluster = 12.6875
          message.carState.leftBlindspot = left
          message.carState.rightBlindspot = right
          if old:
            message.logMonoTime -= 3_000_000_000
          return message

        unavailable = (False, None, None)
        process.start()
        try:
          wait_for(unavailable)
          self.assertFalse(read_status(endpoint="telemetry")["available"])
          self.assertFalse(read_status(endpoint="telemetry/radarState")["available"])
          deadline = time.monotonic() + 4
          while time.monotonic() < deadline:
            message = messaging.new_message("radarState", valid=True)
            message.radarState.leadOne.present = True
            message.radarState.leadOne.dRel = 42.5
            publisher.send("radarState", message)
            sample = read_status(endpoint="telemetry/radarState")
            if sample["available"]:
              self.assertIs(sample["appliedToVehicle"], False)
              self.assertEqual(sample["signals"]["leadOne.dRel"], 42.5)
              break
            time.sleep(0.05)
          else:
            self.fail("No read-only radar sample received")
          request = Request("http://127.0.0.1:8765/v1/cruise-preview", headers={"X-DriveBuddy-Token": TOKEN},
                            data=json.dumps({"schema": SCHEMA, "mode": "shadow_only", "appliedToVehicle": False,
                                             "deltaKph": -1, "requestId": str(uuid4()), "timestampMs": int(time.time() * 1000)}).encode())
          with urlopen(request, timeout=1) as response:
            self.assertEqual(json.load(response)["schema"], ACK_SCHEMA)
          self.assertEqual(read_receipt_label(config_dir / RECEIPT_FILENAME), "Drive Buddy test received  -1 km/h")
          with self.assertRaises(HTTPError) as unauthorized:
            read_status(token="wrong")
          self.assertEqual(401, unauthorized.exception.code)
          with self.assertRaises(HTTPError) as unauthorized:
            read_status(token="wrong", endpoint="telemetry")
          self.assertEqual(401, unauthorized.exception.code)
          for brand, flags, not_car in (
            ("honda", ToyotaFlags.HAS_BSM, False),
            ("toyota", 0, False),
            ("toyota", ToyotaFlags.HAS_BSM, True),
          ):
            set_params("toyota", ToyotaFlags.HAS_BSM)
            wait_for((True, True, False), send=lambda: car_state(True, False))
            set_params(brand, flags, not_car)
            telemetry = wait_for(unavailable, send=lambda: car_state(True, True), telemetry_available=True)
            self.assertEqual(telemetry["signals"]["vEgo"], 12.5)
            self.assertEqual(telemetry["signals"]["vEgoCluster"], 12.6875)
            self.assertNotIn("leftBlindspot", telemetry["signals"])
            self.assertNotIn("rightBlindspot", telemetry["signals"])

          set_params("toyota", ToyotaFlags.HAS_BSM)
          wait_for((True, True, False), send=lambda: car_state(True, False))
          telemetry = read_status(endpoint="telemetry")
          self.assertTrue(telemetry["signals"]["leftBlindspot"])
          self.assertNotIn("engineRunning", telemetry["signals"])
          self.assertFalse(telemetry["signals"]["rightBlindspot"])
          wait_for((True, False, True), send=lambda: car_state(False, True))
          wait_for((True, False, False), send=lambda: car_state(False, False))
          wait_for(unavailable, send=lambda: car_state(True, True, valid=False), telemetry_available=False)
          wait_for((True, True, True), send=lambda: car_state(True, True))
          wait_for(unavailable, send=lambda: car_state(False, False, old=True), telemetry_available=False)
          wait_for((True, True, True), send=lambda: car_state(True, True))
          wait_for(unavailable)
          wait_for((True, True, True), send=lambda: car_state(True, True))
          params_file.unlink()
          wait_for(unavailable, send=lambda: car_state(True, True))
        finally:
          self.assertEqual(0, process.stop())

        process.start()
        try:
          wait_for(unavailable)
        finally:
          self.assertEqual(0, process.stop())


if __name__ == "__main__":
  unittest.main()
