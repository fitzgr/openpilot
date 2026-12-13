"""Bounded Wi-Fi scan recovery for the opted-in Drive Buddy bridge.

Never changes saved profiles, radio state, or active connections. NetworkManager
retains responsibility for auto-connecting to eligible saved networks.
"""
import os
import subprocess
from threading import Event

INTERVAL_SECONDS = 15


def _nmcli(*args):
  result = subprocess.run(["nmcli", "--wait", "5", "--terse", *args],
                          capture_output=True, text=True, timeout=7,
                          env={**os.environ, "LC_ALL": "C"}, check=True)
  return result.stdout.strip()


def recover_once(run=_nmcli):
  # Never scan on a connected, connecting, disabled or manually disconnected radio.
  lines = dict(line.split(":", 1) for line in run(
    "--fields", "GENERAL.STATE,GENERAL.AUTOCONNECT", "device", "show", "wlan0"
  ).splitlines() if ":" in line)
  if lines.get("GENERAL.STATE", "").split()[:1] != ["30"]:
    return "not-disconnected"
  if lines.get("GENERAL.AUTOCONNECT") != "yes":
    return "autoconnect-disabled"
  profiles = run("--fields", "TYPE,AUTOCONNECT", "connection", "show")
  if not any(line in ("802-11-wireless:yes", "wifi:yes") for line in profiles.splitlines()):
    return "no-saved-auto-profile"
  # Recheck state after enumerating profiles so a concurrent connection is not interrupted.
  lines = dict(line.split(":", 1) for line in run(
    "--fields", "GENERAL.STATE,GENERAL.AUTOCONNECT", "device", "show", "wlan0"
  ).splitlines() if ":" in line)
  if lines.get("GENERAL.STATE", "").split()[:1] != ["30"] or lines.get("GENERAL.AUTOCONNECT") != "yes":
    return "state-changed"
  run("device", "wifi", "rescan", "ifname", "wlan0")
  return "scan-requested"


def run_recovery(stop: Event):
  delay = INTERVAL_SECONDS
  previous = None
  while not stop.is_set():
    try:
      status = recover_once()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
      status = "unavailable: " + type(exc).__name__
    if status != previous:
      print("Drive Buddy Wi-Fi recovery: " + status, flush=True)
      previous = status
    # Bounded retry load during prolonged disconnection or unavailable tooling.
    delay = min(60, delay * 2) if status.startswith("unavailable") else INTERVAL_SECONDS
    if stop.wait(delay):
      return
