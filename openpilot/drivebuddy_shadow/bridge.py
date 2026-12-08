"""Managed, read-only Drive Buddy bridge for experimental Comma hardware.

Vehicle control and CAN writers are intentionally not imported or accessed.
Requires local opt-in and token files under /data/drivebuddy-test.
"""
from functools import partial

from openpilot.drivebuddy_shadow.display_test import CONFIG_DIR, RECEIPT_FILENAME, write_receipt
from openpilot.drivebuddy_shadow.receiver import serve


def main():
  # Local opt-in survives reboots without storing the secret in a process environment.
  if not (CONFIG_DIR / "enable").is_file():
    return
  token_path = CONFIG_DIR / "token"
  token = token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else ""
  if len(token) < 16:
    raise RuntimeError("DRIVEBUDDY_SHADOW_TOKEN must contain at least 16 characters")
  try:
    serve("0.0.0.0", 8765, token, "/tmp/drivebuddy-shadow-advisories.jsonl", read_carstate=True,
          receipt_writer=partial(write_receipt, path=CONFIG_DIR / RECEIPT_FILENAME))
  except KeyboardInterrupt:
    # NativeProcess sends SIGINT for a normal managed stop.
    pass


if __name__ == "__main__":
  main()
