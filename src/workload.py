# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""The Pebble layer for the LiteLLM proxy."""

from __future__ import annotations

from collections.abc import Mapping

import ops

from defaults import (
    ALIVE_CHECK,
    CONFIG_PATH,
    DRAIN_CHECK,
    DRAIN_FILE,
    ENTRYPOINT,
    FORCE_STOP_MARGIN_SECONDS,
    KILL_DELAY_SECONDS,
    LIVENESS_PATH,
    PORT,
    READINESS_PATH,
    READY_CHECK,
    SERVICE,
    STOP_DELAY_SECONDS,
    WORKING_DIR,
    WORKLOAD_UID,
)

DIGEST_VARIABLE = "LITELLM_CHARM_CONFIG_DIGEST"


def stop_wrapper(stop_delay: int, force_after: int) -> str:
    """A shell prefix that runs its arguments in their own session.

    Pebble stops a service by signalling its process group. The command runs in
    its own session and gets SIGTERM ``stop_delay`` seconds after the shell does.
    If it is still running ``force_after`` seconds after that, for example while
    LiteLLM waits for a long streamed response, it gets SIGKILL: Pebble's own
    SIGKILL reaches only the shell's group, so without this the command would
    outlive the stop and the restarted service could not start.
    """
    return (
        "/bin/sh -c '"
        f"stop() {{ sleep {stop_delay}; kill -TERM $child 2>/dev/null; n=0; "
        f"while kill -0 $child 2>/dev/null && [ $n -lt {force_after} ]; do "
        "sleep 1; n=$((n+1)); done; "
        "kill -KILL $child 2>/dev/null; }; "
        'setsid "$0" "$@" & child=$!; trap stop TERM; '
        "wait $child; while kill -0 $child 2>/dev/null; do wait $child; done'"
    )


STOP_WRAPPER = stop_wrapper(
    STOP_DELAY_SECONDS, KILL_DELAY_SECONDS - STOP_DELAY_SECONDS - FORCE_STOP_MARGIN_SECONDS
)


def _drain_check() -> ops.pebble.CheckDict:
    return {
        "override": "replace",
        "level": "ready",
        "period": "1s",
        "timeout": "1s",
        "threshold": 1,
        "exec": {"command": f"/bin/sh -c 'test ! -e {DRAIN_FILE}'"},
    }


def drain_layer() -> ops.pebble.LayerDict:
    """Only the drain check: added as early as possible, so that a new pod is not
    ready before LiteLLM runs. Pebble counts a container without checks as ready."""
    return {"summary": "LiteLLM drain check", "checks": {DRAIN_CHECK: _drain_check()}}


def build_layer(environment: Mapping[str, str], config_digest: str) -> ops.pebble.LayerDict:
    """The layer running one LiteLLM worker on PORT.

    ``config_digest`` is part of the service environment, so that a changed
    configuration file changes the service and the replan restarts it:
    LiteLLM does not watch its configuration file.
    """
    command = f"{STOP_WRAPPER} {ENTRYPOINT} --config {CONFIG_PATH} --port {PORT} --num_workers 1"
    return {
        "summary": "LiteLLM proxy",
        "services": {
            SERVICE: {
                "override": "replace",
                "summary": "LiteLLM proxy",
                "command": command,
                "startup": "enabled",
                "user-id": WORKLOAD_UID,
                "working-dir": WORKING_DIR,
                "environment": {**environment, DIGEST_VARIABLE: config_digest},
                "on-check-failure": {ALIVE_CHECK: "restart"},
                # The stop wrapper kills LiteLLM before this runs out.
                "kill-delay": f"{KILL_DELAY_SECONDS}s",
            }
        },
        "checks": {
            # Juju's readiness probe asks Pebble every 5 seconds, and Pebble
            # counts a new check as up until it fails `threshold` times. Short
            # periods keep a unit that is not serving out of the Service.
            READY_CHECK: {
                "override": "replace",
                "level": "ready",
                "period": "2s",
                "timeout": "2s",
                "threshold": 2,
                "http": {"url": f"http://localhost:{PORT}{READINESS_PATH}"},
            },
            DRAIN_CHECK: _drain_check(),
            ALIVE_CHECK: {
                "override": "replace",
                "level": "alive",
                "period": "10s",
                "timeout": "5s",
                "threshold": 6,
                "http": {"url": f"http://localhost:{PORT}{LIVENESS_PATH}"},
            },
        },
    }
