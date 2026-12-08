"""Stand-in for the real worker: uses control.py exactly like runner.py does."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from automation_engine import control  # noqa: E402

print("fake worker up", flush=True)
control.set_phase("running")
try:
    for deed in range(1, 40):
        control.check_stop()
        print(f"deed {deed} start", flush=True)
        time.sleep(0.25)
        if deed == 2 and os.getenv("FAKE_MANUAL"):
            control.manual_confirm("Deed filled. press Enter... ")
        print(f"deed {deed} done", flush=True)
except control.GracefulStop:
    print("graceful exit", flush=True)
    sys.exit(0)
