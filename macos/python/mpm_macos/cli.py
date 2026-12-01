"""``mihomo-proxy-management`` command line for macOS.

The CLI holds no business logic: it builds a :class:`mpm_macos.lifecycle.Context`
and dispatches.  Secrets are never command-line arguments - they come from the
0600 file or the process environment - and every byte written to stdout/stderr
passes through the sanitizer.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import TextIO

from mpm_common.errors import ExitCode, FailClosed, MpmError
from mpm_common.sanitize import sanitize

from . import __version__, boot as boot_mod, context as context_mod, lifecycle
from . import diagnostics as diagnostics_mod
from . import probe as probe_mod
from . import switch as switch_mod

PROGRAM = "mihomo-proxy-management"

# Every command that can change config, launchd, the proxy snapshot or files.
# They are serialised by the lifecycle lock; the lifecycle functions they call
# (install -> start, restart -> stop + start) never take it again.  ``switch``
# is handled separately: the ordinary-user phase must not hold the lock while
# its privileged child takes it.
MUTATING_COMMANDS = frozenset(
    {"install", "configure", "start", "stop", "restart", "uninstall"}
)


class _SanitisingWriter:
    """Fallback guard: nothing reaches a stream unsanitised."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream

    def write(self, data: str) -> int:
        return self.stream.write(sanitize(data))

    def flush(self) -> None:
        try:
            self.stream.flush()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    def isatty(self) -> bool:  # pragma: no cover - UI hint only
        try:
            return self.stream.isatty()
        except Exception:
            return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Deploy and operate mihomo on macOS (arm64, LaunchDaemon).",
    )
    parser.add_argument("--version", action="store_true", help="print the project version")
    sub = parser.add_subparsers(dest="command")

    def common(name: str, help_text: str) -> argparse.ArgumentParser:
        item = sub.add_parser(name, help=help_text)
        item.add_argument("--root", help="alternate filesystem root (staging/tests only)")
        item.add_argument("--json", action="store_true", help="machine-readable output")
        item.add_argument("--quiet", action="store_true", help="suppress progress lines")
        return item

    common("preflight", "report Darwin/arm64/root and command capabilities")
    install = common("install", "install packages, config and LaunchDaemon, then start")
    install.add_argument("--no-start", action="store_true", help="install without starting")
    configure = common("configure", "re-render and validate config (idempotent)")
    configure.add_argument(
        "--mode",
        choices=("tun", "mixed"),
        help="force a mode (default: the recorded mode, then tun)",
    )
    for name, text in (
        ("start", "start the LaunchDaemon and verify TUN (mixed only when asked)"),
        ("stop", "bootout the LaunchDaemon, disable it and restore the system proxy"),
        ("restart", "stop, confirm stopped, start, verify"),
        ("status", "launchd/process/mode/proxy/controller status"),
        ("health", "controller readiness, provider health and live nodes"),
        (
            "groups",
            "per-group region match counts, alive members and current selection",
        ),
    ):
        common(name, text)
    start = sub.choices["start"]
    start.add_argument(
        "--mode",
        choices=("tun", "mixed"),
        help="explicit mode; mixed also sets the system proxy (default: tun)",
    )

    switch = common("switch", "switch between Nextin and mihomo (mpm-switch)")
    switch.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("mihomo", "nextin", "status", "rollback", "boot"),
    )
    switch.add_argument("--user", help="invoking user (passed to the root phase)")
    switch.add_argument("--uid", type=int, help="invoking uid (passed to the root phase)")
    switch.add_argument(
        "--vpn-name",
        help="VPN service name (default: Nextin / MPM_VPN_NAME); passed to the root phase",
    )
    switch.add_argument(
        "--marker",
        help="success marker for the shell wrapper (internal; root phase only)",
    )
    switch.add_argument(
        "--drill-fail",
        action="store_true",
        help="force the post-switch probe to fail (rollback drill)",
    )

    probe = common("probe", "run the post-switch reachability probe")
    probe.add_argument(
        "--drill-fail",
        action="store_true",
        help="force the post-switch probe to fail (rollback drill)",
    )

    update_sources = common(
        "update-sources",
        "fetch all configured subscription sources and merge a candidate pool "
        "(never replaces the live provider)",
    )
    update_sources.add_argument(
        "--min-nodes",
        type=int,
        help="minimum merged candidates (default: the converter's own floor)",
    )

    uninstall = common("uninstall", "remove the LaunchDaemon and program files")
    uninstall.add_argument(
        "--purge", action="store_true", help="also remove config, provider, logs and state"
    )
    return parser


def make_context(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> lifecycle.Context:
    # Shared with mpm-switch/boot so every entry registers the same installed binary.
    ctx = context_mod.build_context(args.root)
    ctx.out = stdout
    ctx.err = stderr
    return ctx


def dispatch(ctx: lifecycle.Context, args: argparse.Namespace) -> lifecycle.Report:
    """Single entry point; state-changing commands run under the lifecycle lock.

    The lock is non-blocking: a concurrent operation is refused with a clear
    error and a non-zero exit instead of interleaving config, launchd and
    proxy-snapshot changes.

    ``switch`` is special: the ordinary-user phase only stops the VPN and then
    launches a privileged child, so it must not hold the lock (the child takes
    it).  The root phase does take it.
    """
    needs_lock = args.command in MUTATING_COMMANDS
    if args.command == "switch":
        needs_lock = (
            getattr(args, "action", "status") in ("mihomo", "nextin", "rollback", "boot")
            and ctx.geteuid() == 0
        )
    if needs_lock:
        with ctx.lifecycle_guard():
            return _dispatch(ctx, args)
    return _dispatch(ctx, args)


def _is_privileged(ctx: lifecycle.Context) -> bool:
    """Whether this process may operate on root-only state.

    Only ``status`` / ``health`` / ``groups`` branch on this; the mutating
    commands keep their own fail-closed preflight.
    """
    try:
        return int(ctx.geteuid()) == 0
    except Exception:  # pragma: no cover - a broken hook is not root
        return False


def _dispatch(ctx: lifecycle.Context, args: argparse.Namespace) -> lifecycle.Report:
    command = args.command
    # Ordinary users get the root-published snapshot: no secret read, no
    # controller call, no liveness probe, no privilege escalation.
    if command in ("status", "health", "groups") and not _is_privileged(ctx):
        return {
            "status": lifecycle.status_from_snapshot,
            "health": lifecycle.health_from_snapshot,
            "groups": lifecycle.groups_from_snapshot,
        }[command](ctx)
    if command == "preflight":
        return lifecycle.run_preflight(ctx)
    if command == "install":
        return lifecycle.install(ctx, quiet=args.quiet, skip_start=bool(args.no_start))
    if command == "configure":
        return lifecycle.configure(ctx, quiet=args.quiet, mode=getattr(args, "mode", None))
    if command == "start":
        return lifecycle.start(
            ctx, quiet=args.quiet, mode=getattr(args, "mode", None), re_pin_gpt=True
        )
    if command == "stop":
        return lifecycle.stop(ctx, quiet=args.quiet)
    if command == "restart":
        return lifecycle.restart(ctx, quiet=args.quiet)
    if command == "status":
        return lifecycle.status(ctx)
    if command == "health":
        return lifecycle.health(ctx)
    if command == "groups":
        return lifecycle.groups(ctx)
    if command == "update-sources":
        return lifecycle.update_sources(
            ctx, min_nodes=getattr(args, "min_nodes", None), quiet=bool(args.quiet)
        )
    if command == "switch":
        action = getattr(args, "action", "status")
        drill = True if getattr(args, "drill_fail", False) else None
        if action == "status":
            return switch_mod.status(ctx)
        if action == "mihomo":
            return switch_mod.switch_to_mihomo(
                ctx,
                force_fail=drill,
                uid=getattr(args, "uid", None),
                user=getattr(args, "user", None),
                vpn_name=getattr(args, "vpn_name", None),
                marker=getattr(args, "marker", None),
            )
        if action == "rollback":
            return switch_mod.rollback(
                ctx,
                uid=getattr(args, "uid", None),
                user=getattr(args, "user", None),
                vpn_name=getattr(args, "vpn_name", None),
            )
        if action == "boot":
            # The boot-switch LaunchDaemon's entry point, also usable for a
            # manual `launchctl kickstart` acceptance run (no reboot needed).
            return boot_mod.boot_switch(
                ctx,
                force_fail=drill,
                vpn_name=getattr(args, "vpn_name", None),
            )
        return switch_mod.switch_to_nextin(
            ctx,
            uid=getattr(args, "uid", None),
            user=getattr(args, "user", None),
            vpn_name=getattr(args, "vpn_name", None),
        )
    if command == "probe":
        report = lifecycle.Report(command="probe")
        verdict = probe_mod.run_probe(
            ctx.executor,
            sleeper=ctx.sleeper,
            force_fail=True if getattr(args, "drill_fail", False) else None,
        )
        report.data = verdict.to_dict()
        for line in verdict.lines():
            report.add(line)
        if verdict.ok:
            report.status = "OK"
            location = probe_mod.exit_location(ctx.executor)
            if location:
                report.add("exit: " + location)
                report.data["exit_location"] = location
        else:
            report.status = "FAILED"
            report.exit_code = int(ExitCode.NOT_READY)
            report.warn(verdict.reason or "probe failed")
        return report
    if command == "uninstall":
        return lifecycle.uninstall(ctx, purge=bool(args.purge), quiet=args.quiet)
    raise FailClosed(f"unknown command: {sanitize(str(command))}")


#: Only these report statuses may leave the process; anything else is a
#: programming error and is reported as ``FAILED``.
REPORT_STATUSES = frozenset(
    {"OK", "DEGRADED", "CHANGED", "UNCHANGED", "FAILED", "INACTIVE"}
)


def _projected_strings(items) -> list[str]:
    # Reports may contain exception text from launchctl or FailClosed. Since
    # arbitrary short text is not classifiable as a secret, only fixed public
    # messages cross this boundary; unknown strings become a constant marker.
    known = {
        "install finished but the core could not be started",
        "rollback incomplete; run `mpm-switch nextin`",
        "privileged switch failed; Nextin was not touched by the user phase",
        "stop did not confirm a stopped and disabled core; not restarting",
        "stop not confirmed: core may still be running",
        "controller secret not readable (reason=credentials_unreadable)",
    }
    out = []
    for item in items or []:
        if isinstance(item, str):
            cleaned = sanitize(item)
            out.append(cleaned if cleaned in known else "operation detail withheld")
    return out


def _project_data(raw_data) -> dict:
    """Project public data through key-specific type and format allowlists."""
    if not isinstance(raw_data, dict):
        return {}
    import re

    out = {}
    integer_keys = {"alive_count", "provider_nodes", "installed_files", "exit_code", "removed_count"}
    for key in integer_keys:
        value = raw_data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1_000_000:
            out[key] = value
    value = raw_data.get("version")
    if isinstance(value, str) and re.fullmatch(
        r"(?:0|[1-9]\d{0,3})\.(?:0|[1-9]\d{0,3})\.(?:0|[1-9]\d{0,3})", value
    ):
        out["version"] = value
    for key in ("configure", "start", "stop", "health", "state"):
        value = raw_data.get(key)
        if isinstance(value, str) and value in REPORT_STATUSES | {"OK", "DEGRADED", "FAILED", "healthy", "unhealthy"}:
            out[key] = value
    mode = raw_data.get("mode")
    if isinstance(mode, str) and mode in {"mixed", "tun", "system", "manual"}:
        out["mode"] = mode
    source = raw_data.get("source")
    if isinstance(source, str) and source in {"snapshot", "controller"}:
        out["source"] = source
    for key in ("dry_run",):
        if isinstance(raw_data.get(key), bool):
            out[key] = raw_data[key]
    for key in ("config_sha256",):
        value = raw_data.get(key)
        if isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            out[key] = value
    health = raw_data.get("health")
    if isinstance(health, dict):
        state = health.get("state")
        if isinstance(state, str) and state in {"OK", "DEGRADED", "FAILED", "INACTIVE"}:
            out["health"] = {"state": state}
    rows = raw_data.get("groups")
    if isinstance(rows, list):
        safe_rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = {}
            name = row.get("name")
            if isinstance(name, str) and name in diagnostics_mod.SNAPSHOT_GROUPS:
                item["name"] = name
            gtype = row.get("type")
            if isinstance(gtype, str) and gtype in {"Selector", "URLTest", "Fallback", "LoadBalance"}:
                item["type"] = gtype
            now = row.get("now")
            if now is None:
                item["now"] = None
            elif isinstance(now, str) and re.fullmatch(r"member-(?:[1-9]\d{0,3}|\?)", now):
                item["now"] = now
            for key in ("alive",):
                if isinstance(row.get(key), bool):
                    item[key] = row[key]
            for key in ("matched_nodes",):
                value = row.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1_000_000:
                    item[key] = value
            safe_rows.append(item)
        out["groups"] = safe_rows
    return out


def project_report(report: lifecycle.Report) -> dict:
    """Whitelist projection shared by the text *and* JSON egress.

    The two output modes converge here so neither can reveal more than the
    other: only the known report fields are emitted, every string is
    re-sanitised, the status is constrained to :data:`REPORT_STATUSES` (an
    unknown status is a hard ``FAILED``), and ``data`` is the JSON-safe,
    already-sanitised mapping built by ``Report.to_dict``.  Internal
    exceptions were mapped to ``reason=internal`` at their source, so no
    exception body survives into either stream.
    """
    raw = report.to_dict()
    status = report.status if report.status in REPORT_STATUSES else "FAILED"
    data = _project_data(raw.get("data"))
    return {
        "schema_version": raw.get("schema_version"),
        "command": raw.get("command") if isinstance(raw.get("command"), str) and raw.get("command") in {"install", "configure", "start", "stop", "restart", "uninstall", "health", "status", "probe", "groups", "diagnostics", "switch"} else "unknown",
        "status": status,
        "messages": _projected_strings(raw.get("messages")),
        "warnings": _projected_strings(raw.get("warnings")),
        "data": data,
    }


def emit(ctx: lifecycle.Context, report: lifecycle.Report, *, as_json: bool) -> int:
    projection = project_report(report)
    if as_json:
        ctx.out.write(json.dumps(projection, indent=2, sort_keys=True) + "\n")
    else:
        if not ctx.quiet:
            for message in projection["messages"]:
                ctx.say(message)
        for warning in projection["warnings"]:
            ctx.err.write(sanitize("[WARN] " + warning) + "\n")
        if projection["status"] in ("DEGRADED", "FAILED", "INACTIVE"):
            ctx.say(f"STATUS: {projection['status']}")
    if projection["status"] == "FAILED":
        return int(report.exit_code or ExitCode.FAILURE)
    return int(report.exit_code or 0)


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    context_factory=None,
) -> int:
    out = _SanitisingWriter(stdout or sys.stdout)
    err = _SanitisingWriter(stderr or sys.stderr)
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.version:
        out.write(f"{PROGRAM} {__version__}\n")
        return 0
    if not args.command:
        out.write("usage: see --help; a subcommand is required\n")
        return ExitCode.FAILURE

    try:
        ctx = context_factory(args) if context_factory is not None else make_context(
            args, stdout=out, stderr=err
        )
        ctx.out = out
        ctx.err = err
        ctx.quiet = bool(getattr(args, "quiet", False))
        report = dispatch(ctx, args)
    except MpmError as exc:
        # Fixed reason codes only: the exception text can embed a path, URL or
        # provider name, so it never reaches a stream.
        reason = {
            int(ExitCode.FAIL_CLOSED): "fail_closed",
            int(ExitCode.NOT_READY): "not_ready",
            int(ExitCode.UNSUPPORTED): "unsupported",
        }.get(int(exc.exit_code or ExitCode.FAILURE), "failure")
        err.write(f"[FAIL] reason={reason}\n")
        return int(exc.exit_code or ExitCode.FAILURE)
    except KeyboardInterrupt:  # pragma: no cover
        err.write("[FAIL] reason=interrupted\n")
        return 130
    except Exception:  # last-resort guard: never leak exception text
        err.write("[FAIL] reason=internal\n")
        return 1

    try:
        return emit(ctx, report, as_json=bool(getattr(args, "json", False)))
    except Exception:  # pragma: no cover - output stream failure
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
