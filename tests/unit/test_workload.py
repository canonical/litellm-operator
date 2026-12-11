# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""The stop wrapper, run for real against child processes, the way Pebble stops it."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time

import workload

# A child that records its pid, then ignores SIGTERM the way LiteLLM does while it
# waits for an open streamed response, or exits on it.
CHILD = (
    "import os, signal, sys, time; "
    "open(sys.argv[1], 'w').write(str(os.getpid())); "
    "ignore = sys.argv[2] == 'ignore'; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN if ignore else signal.SIG_DFL); "
    "time.sleep(60)"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie left for init to reap counts as gone.
    with open(f"/proc/{pid}/stat") as stat:
        return stat.read().split(")")[-1].split()[0] != "Z"


def _stop_like_pebble(tmp_path, on_term: str, force_after: int) -> tuple[int, float]:
    pidfile = tmp_path / "pid"
    command = workload.stop_wrapper(stop_delay=0, force_after=force_after)
    command += " " + shlex.join([sys.executable, "-c", CHILD, str(pidfile), on_term])
    # Split the command as Pebble does and run it directly, without another shell
    # in between: dash, Ubuntu's /bin/sh, would not hand over to the wrapper.
    shell = subprocess.Popen(shlex.split(command), start_new_session=True)
    while not pidfile.exists() or not pidfile.read_text():
        time.sleep(0.05)
    child = int(pidfile.read_text())
    start = time.monotonic()
    os.killpg(shell.pid, signal.SIGTERM)
    shell.wait(timeout=force_after + 10)
    elapsed = time.monotonic() - start
    deadline = time.monotonic() + 2
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    alive = _alive(child)
    if alive:
        os.kill(child, signal.SIGKILL)
    assert not alive, "the child outlived the stop"
    return child, elapsed


def test_stop_kills_a_child_that_ignores_sigterm(tmp_path):
    """A request held open past the kill delay must not keep the old process alive."""
    _, elapsed = _stop_like_pebble(tmp_path, "ignore", force_after=2)
    assert 1.5 < elapsed < 5


def test_stop_returns_as_soon_as_the_child_exits(tmp_path):
    _, elapsed = _stop_like_pebble(tmp_path, "exit", force_after=10)
    assert elapsed < 3


def test_force_stop_comes_before_pebble_kills_the_shell():
    from defaults import FORCE_STOP_MARGIN_SECONDS, KILL_DELAY_SECONDS, STOP_DELAY_SECONDS

    assert STOP_DELAY_SECONDS + FORCE_STOP_MARGIN_SECONDS < KILL_DELAY_SECONDS
    assert workload.STOP_WRAPPER == workload.stop_wrapper(
        STOP_DELAY_SECONDS, KILL_DELAY_SECONDS - STOP_DELAY_SECONDS - FORCE_STOP_MARGIN_SECONDS
    )
