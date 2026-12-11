"""Own a CLI process group until Scout releases its liveness pipe."""

import os
import select
import signal
import subprocess
import sys


if __name__ == "__main__":
    parent = int(sys.argv[1])
    child = subprocess.Popen(sys.argv[2:], start_new_session=True)
    try:
        while not os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            if select.select([parent], [], [], 0.2)[0]:
                break
    finally:
        # Leave the child unreaped until after the group signal so its PID stays reserved.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    raise SystemExit(child.wait())
