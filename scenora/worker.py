"""Single local Chrome slot. Only accepts title data; never runs job-provided code."""
import logging
from pathlib import Path
import subprocess
import sys
import time

while True:
    for flag in sorted(Path("/queue").glob("guide-*/ready")):
        job = flag.parent
        try:
            flag.unlink()
            subprocess.run([sys.executable, "/renderer/capture.py", str(job)], check=True, timeout=150)
            (job/"done").touch()
        except Exception:
            logging.exception("Scenora capture failed for %s", job.name)
            if job.exists():
                (job/"failed").touch()
    time.sleep(.5)
