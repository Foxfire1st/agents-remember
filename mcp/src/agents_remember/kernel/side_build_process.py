"""The side-index build child's process-group lifetime: it ends with the dashboard, never on a clock.

A side build costs whatever its memory tree costs, so nothing here caps its time: a deadline on a
build would be a limit nobody ruled. What must not outlive the request is the *process*. The parent
stops the child's whole group when the read is abandoned or when the pair is answered, and the child
ends itself and its group when the dashboard dies without a chance to stop it — so a builder never
keeps writing into a cache no reader is waiting for, and no Git child is left behind.

The launcher gives each child its own session and process group (``start_new_session=True``), so one
signal to the group takes the child and every Git process it started. Linux asks the kernel for a
parent-death signal (``prctl(PR_SET_PDEATHSIG)``); other platforms have none, so a watcher thread
polls the parent instead.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Final

PARENT_PID_ENV: Final = "AR_SIDE_BUILD_PARENT_PID"
_PR_SET_PDEATHSIG: Final = 1
_WATCH_SECONDS: Final = 1.0
_STOP_GRACE_SECONDS: Final = 0.5


def _end_group(*_signal: object) -> None:
    """End this child and, with it, every Git process it started (its own process group)."""

    if os.getpgrp() == os.getpid():  # the launcher gave this child its own session and group
        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgrp(), signal.SIGKILL)
    os._exit(1)  # run by hand from a shell: the shell's group is not this child's to end


def _watch_parent(parent: int) -> None:
    while os.getppid() == parent:
        time.sleep(_WATCH_SECONDS)
    _end_group()


def arm_side_build_child() -> None:
    """The child's first act: it must not outlive the dashboard that asked for it.

    ``SIGTERM`` (the parent's stop, or the kernel's parent-death signal) and ``SIGINT`` end the
    child's whole process group. No ``SIGALRM`` is armed: the build has no ruled deadline.
    """

    signal.signal(signal.SIGTERM, _end_group)
    signal.signal(signal.SIGINT, _end_group)
    parent = int(os.environ.get(PARENT_PID_ENV) or 0)
    if sys.platform.startswith("linux"):
        if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
    elif parent:
        threading.Thread(target=_watch_parent, args=(parent,), daemon=True).start()
    if parent and os.getppid() != parent:
        _end_group()


def stop_side_build_group(process: subprocess.Popen[Any]) -> None:
    """Stop one child's whole group: SIGTERM lets its ``subprocess.run`` reap a Git child, then kill."""

    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=_STOP_GRACE_SECONDS)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
