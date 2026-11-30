"""Diagnostics snapshot daemon: the ``com.mihomo-proxy-management.snapshot`` job.

Runs as root on a short ``StartInterval`` and publishes the whitelisted
diagnostics document (:mod:`mpm_macos.diagnostics`) that non-root
``status`` / ``health`` / ``groups`` consume.  It talks only to the loopback
controller's read-only endpoints - never to a proxy probe endpoint - and it
never prints anything that could carry a secret, a node name or an exception
body.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Callable

from mpm_common.errors import FailClosed
from mpm_common.sanitize import HOST

from . import context as context_mod, diagnostics

SNAPSHOT_INTERVAL_ENV = "MPM_SNAPSHOT_INTERVAL_SECONDS"
SNAPSHOT_INTERVAL_DEFAULT = 60
SNAPSHOT_INTERVAL_RANGE = (30, 3600)

EXIT_OK = 0
EXIT_FAILED = 1


def snapshot_interval_seconds(environ: dict[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    raw = (env.get(SNAPSHOT_INTERVAL_ENV) or "").strip()
    if not raw:
        return SNAPSHOT_INTERVAL_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        return SNAPSHOT_INTERVAL_DEFAULT
    low, high = SNAPSHOT_INTERVAL_RANGE
    return max(low, min(high, value))


def _failure(say: Callable[[str], None]) -> int:
    # A fixed reason code only: the exception body may carry a secret, a node
    # name or a URL, and launchd logs are world-readable.
    say("snapshot: reason=" + diagnostics.REASON_INTERNAL)
    return EXIT_FAILED


def run_snapshot(ctx, *, say: Callable[[str], None] = print) -> int:
    """One launchd tick: collect and atomically publish the snapshot."""
    try:
        document = diagnostics.collect_snapshot(ctx)
        diagnostics.write_snapshot(
            ctx.layout, document, require_root_owner=bool(ctx.system_profile)
        )
    except FailClosed:
        return _failure(say)
    except Exception:  # noqa: BLE001 - launchd records the non-zero exit
        return _failure(say)
    say(
        "snapshot: reason="
        + document["reason"]
        + " groups="
        + str(len(document["groups"]))
        + " state="
        + document["health"]["state"]
    )
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    context_factory: Callable[[], object] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="mpm-snapshot")
    parser.add_argument("--root", help="alternate filesystem root (staging/tests only)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the target path and interval; never collect or write",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        ctx = (
            context_factory()
            if context_factory is not None
            else context_mod.build_context(args.root)
        )
    except Exception:  # noqa: BLE001 - init failures must not echo their body
        print("snapshot: reason=" + diagnostics.REASON_INTERNAL)
        return EXIT_FAILED
    if args.dry_run:
        print("snapshot path: " + HOST.text(ctx.layout.diagnostics_snapshot))
        print(f"snapshot interval: {snapshot_interval_seconds(ctx.environ)}s")
        return EXIT_OK
    return run_snapshot(ctx)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
