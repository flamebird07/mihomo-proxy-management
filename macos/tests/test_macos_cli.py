"""The CLI serialises every state-changing command behind the lifecycle lock.

The lock is injected (``Context.flock``), so these tests exercise the real
acquire/refuse path on Windows and Linux too, without ``fcntl``.
"""

from __future__ import annotations

import io
import json

import pytest

from mpm_common.errors import ExitCode
from mpm_macos import cli, lifecycle
from mpm_macos.locking import LOCK_EX, LOCK_NB, LOCK_UN, FileLock

from macos_test_support import (
    FakeController,
    FakeFlock,
    FakeNetworkSetup,
    LaunchdHarness,
    TunObservation,
    make_context,
    prepare_install,
)

pytestmark = pytest.mark.macos

MUTATING = ("install", "configure", "start", "stop", "restart", "uninstall")
READ_ONLY = ("preflight", "status", "health")


def _context(tmp_path, flock):
    ctx = make_context(tmp_path)
    # These tests exercise the privileged live path; the non-root snapshot path
    # has its own tests in test_macos_diagnostics.py.
    ctx.geteuid = lambda: 0
    ctx.flock = flock
    prepare_install(ctx)
    return ctx


def _run(ctx, argv, *, stdout=None, stderr=None):
    return cli.main(
        argv,
        stdout=stdout or io.StringIO(),
        stderr=stderr or io.StringIO(),
        context_factory=lambda _args: ctx,
    )


@pytest.mark.parametrize("command", MUTATING)
def test_mutating_command_refuses_a_concurrent_instance(tmp_path, command):
    flock = FakeFlock()
    ctx = _context(tmp_path, flock)
    holder = FileLock(ctx.layout.lifecycle_lock, label="lifecycle", flock=flock)
    holder.acquire()
    stderr = io.StringIO()
    try:
        code = _run(ctx, [command, "--root", str(tmp_path), "--quiet"], stderr=stderr)
    finally:
        holder.release()

    assert code == ExitCode.FAIL_CLOSED
    assert "reason=fail_closed" in stderr.getvalue()
    assert "Traceback" not in stderr.getvalue()


@pytest.mark.parametrize("command", READ_ONLY)
def test_read_only_command_does_not_take_the_lifecycle_lock(tmp_path, command):
    flock = FakeFlock()
    ctx = _context(tmp_path, flock)
    holder = FileLock(ctx.layout.lifecycle_lock, label="lifecycle", flock=flock)
    holder.acquire()
    stderr = io.StringIO()
    try:
        code = _run(ctx, [command, "--root", str(tmp_path)], stderr=stderr)
    finally:
        holder.release()

    assert "lifecycle lock" not in stderr.getvalue()
    assert code == 0


def test_install_acquires_the_lock_once_and_releases_it(tmp_path):
    """install -> start -> verify must not re-enter the lock (no deadlock)."""
    flock = FakeFlock()
    ctx = _context(tmp_path, flock)
    harness = LaunchdHarness(ctx.executor)
    harness.layout = ctx.layout
    network = FakeNetworkSetup()
    ctx.executor.set("networksetup", network)
    ctx.controller_factory = lambda _secret: FakeController()
    ctx.tun_observer = _sequence(
        TunObservation(("en0",), "en0"), TunObservation(("en0", "utun7"), "utun7")
    )

    code = _run(ctx, ["install", "--root", str(tmp_path), "--quiet"])

    assert code == 0
    assert harness.running is True
    assert flock.calls.count(LOCK_EX | LOCK_NB) == 1
    assert flock.calls[-1] & LOCK_UN


def test_restart_holds_the_lock_across_stop_and_start(tmp_path):
    flock = FakeFlock()
    ctx = _context(tmp_path, flock)
    LaunchdHarness(ctx.executor).layout = ctx.layout
    ctx.executor.set("networksetup", FakeNetworkSetup())
    ctx.controller_factory = lambda _secret: FakeController()
    ctx.tun_observer = _sequence(
        TunObservation(("en0",), "en0"), TunObservation(("en0", "utun7"), "utun7")
    )
    assert lifecycle.install(ctx, quiet=True, skip_start=True).status == "OK"

    code = _run(ctx, ["restart", "--root", str(tmp_path), "--quiet"])

    assert code == 0
    assert flock.calls.count(LOCK_EX | LOCK_NB) == 1
    assert flock.calls[-1] & LOCK_UN


def test_exception_text_never_reaches_stderr(tmp_path, monkeypatch):
    """MpmError messages can embed a URL/node/canary; only a fixed reason code
    is printed, and the generic guard never prints the exception at all."""
    from mpm_common.errors import FailClosed

    ctx = _context(tmp_path, FakeFlock())
    canary = "canary-" + "9" * 32
    monkeypatch.setattr(
        lifecycle, "configure", lambda *_a, **_k: (_ for _ in ()).throw(FailClosed(canary))
    )
    stderr = io.StringIO()
    code = _run(ctx, ["configure", "--root", str(tmp_path), "--quiet"], stderr=stderr)

    assert code == ExitCode.FAIL_CLOSED
    assert stderr.getvalue() == "[FAIL] reason=fail_closed\n"

    def explode(*_a, **_k):
        raise ValueError(canary)

    monkeypatch.setattr(lifecycle, "configure", explode)
    stderr = io.StringIO()
    code = _run(ctx, ["configure", "--root", str(tmp_path), "--quiet"], stderr=stderr)
    assert code == 1
    assert stderr.getvalue() == "[FAIL] reason=internal\n"


def _sequence(*observations):
    iterator = iter(observations)
    return lambda: next(iterator)


# ---- P1-5: whitelist projection at the shared text/JSON egress ------------

_PROJECTION_KEYS = {"schema_version", "command", "status", "messages", "warnings", "data"}


def test_projected_strings_drops_non_string_entries():
    # The egress guard must never emit a non-string (reprs can leak internals).
    assert cli._projected_strings(["a", 123, None, {"x": 1}, "b"]) == ["operation detail withheld", "operation detail withheld"]


def test_project_report_is_a_fixed_whitelist():
    report = lifecycle.Report(command="health", status="OK")
    report.add("provider ok")
    report.warn("TUN unavailable")
    report.data = {"alive_count": 2}

    projection = cli.project_report(report)

    assert set(projection) == _PROJECTION_KEYS
    assert projection["command"] == "health"
    assert projection["messages"] == ["operation detail withheld"]
    assert projection["warnings"] == ["operation detail withheld"]
    assert projection["status"] == "OK"
    assert projection["data"] == {"alive_count": 2}


def test_project_report_forces_an_unknown_status_to_failed():
    report = lifecycle.Report(command="health", status="BOGUS")
    assert cli.project_report(report)["status"] == "FAILED"


def test_project_report_drops_non_dict_data():
    report = lifecycle.Report(command="health")
    report.data = ["not", "a", "dict"]
    assert cli.project_report(report)["data"] == {}


def test_project_report_withholds_synthetic_text_from_all_data_and_warning_fields(tmp_path):
    marker = "SYNTHETIC-SECRET-731"
    report = lifecycle.Report(command="health", status="DEGRADED")
    report.warn(marker)
    report.data = {
        "version": marker,
        "reason": marker,
        "readiness": marker,
        "unknown": marker,
        "alive_count": marker,
    }
    projection = cli.project_report(report)
    serialized = json.dumps(projection) + "".join(projection["warnings"])
    assert marker not in serialized
    assert projection["warnings"] == ["operation detail withheld"]
    assert projection["data"] == {}


def test_project_data_keeps_only_typed_known_fields():
    assert cli._project_data({"alive_count": 3, "version": "1.19.34", "mode": "tun", "reason": "synthetic"}) == {
        "alive_count": 3, "version": "1.19.34", "mode": "tun"
    }


def test_text_and_json_egress_share_one_projection(tmp_path):
    """Both egress modes carry the *same* projected messages/warnings/status."""
    ctx = _context(tmp_path, FakeFlock())
    ctx.quiet = False

    def sample() -> lifecycle.Report:
        report = lifecycle.Report(command="health", status="DEGRADED")
        report.add("provider ok")
        report.warn("TUN unavailable: utun missing")
        report.data = {"alive_count": 2}
        return report

    ctx.out, ctx.err = io.StringIO(), io.StringIO()
    cli.emit(ctx, sample(), as_json=True)
    payload = json.loads(ctx.out.getvalue())

    ctx.out, ctx.err = io.StringIO(), io.StringIO()
    cli.emit(ctx, sample(), as_json=False)
    text_out, text_err = ctx.out.getvalue(), ctx.err.getvalue()

    assert set(payload) == _PROJECTION_KEYS
    assert payload["status"] == "DEGRADED"
    assert payload["messages"] == ["operation detail withheld"]
    assert payload["warnings"] == ["operation detail withheld"]
    # The text path exposes exactly what the JSON path did.
    assert "operation detail withheld" in text_out
    assert "operation detail withheld" in text_err
    assert "STATUS: DEGRADED" in text_out
