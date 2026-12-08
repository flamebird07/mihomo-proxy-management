"""Lifecycle state machine, entirely host-free (temp root + fakes)."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path

import pytest
import yaml

from mpm_common.controller_health import ControllerError
from mpm_common.errors import FailClosed, NotReady
from mpm_common.executor import Result
from mpm_macos import config, launchdctl, lifecycle
from mpm_macos.network_proxy import snapshot_exists

from macos_test_support import (
    FakeController,
    FakeNetworkSetup,
    LaunchdHarness,
    TunObservation,
    assert_posix_mode,
    make_context,
    prepare_install,
)

pytestmark = pytest.mark.macos


def _installed(tmp_path, **ctx_kwargs):
    ctx = make_context(tmp_path, **ctx_kwargs)
    # make_context already wired a harness; reuse it so the assertions below
    # read the state install actually produced.
    harness = LaunchdHarness.attached(ctx.executor)
    prepare_install(ctx)
    report = lifecycle.install(ctx, quiet=True, skip_start=True)
    assert report.status == "OK", report.messages
    network = FakeNetworkSetup()
    ctx.executor.set("networksetup", network)
    return ctx, harness, network


def _add_geodata(ctx, names=("GeoIP.dat", "GeoSite.dat")) -> None:
    """Put geo databases next to the source binary, as MPM_MIHOMO_BINARY expects."""
    source = Path(ctx.environ["MPM_MIHOMO_BINARY"])
    for name in names:
        (source.parent / name).write_bytes(b"geo-" + name.encode())


class _Ownership:
    """Records ``chown`` calls with an injectable effective uid."""

    def __init__(self, euid: int) -> None:
        self.euid = euid
        self.calls: list[tuple[str, int, int]] = []

    def geteuid(self) -> int:
        return self.euid

    def chown(self, path: str, uid: int, gid: int) -> None:
        self.calls.append((path, uid, gid))

    def paths(self) -> set[str]:
        return {os.path.normpath(path) for path, _uid, _gid in self.calls}


def _tun_sequence(*observations):
    items = list(observations)
    iterator = iter(items)
    return lambda: next(iterator)


NO_TUN = TunObservation(("en0", "utun1"), "en0")
WITH_TUN = TunObservation(("en0", "utun1", "utun7"), "utun7")


# ---- install --------------------------------------------------------------


def test_install_writes_config_plist_and_provider(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    layout = ctx.layout
    assert os.path.isfile(layout.config)
    assert_posix_mode(layout.config, 0o600)
    assert os.path.isfile(layout.plist)
    assert os.path.isfile(layout.provider_file)
    assert os.path.isfile(layout.cli_entry)
    assert os.path.isfile(layout.switch_entry)
    assert os.path.isfile(layout.binary)
    state = lifecycle.load_state(layout)
    assert state.mode == "tun"
    assert state.degraded is False


def test_install_is_idempotent(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    first = open(ctx.layout.config, "rb").read()
    first_plist = open(ctx.layout.plist, "rb").read()
    second = lifecycle.install(ctx, quiet=True, skip_start=True)
    assert second.status == "OK"
    assert open(ctx.layout.config, "rb").read() == first
    assert open(ctx.layout.plist, "rb").read() == first_plist


def test_install_allows_other_region_only_pools_and_fails_closed_when_empty(tmp_path):
    """CURSOR orders US -> JP -> other via the same per-endpoint probe, so an
    other-region-only pool installs; only a truly empty pool is fatal."""
    ctx = make_context(tmp_path)

    def converter(_url, destination):
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        with open(destination, "w", encoding="utf-8") as handle:
            handle.write("proxies:\n  - name: 香港-01\n    type: ss\n")
        return ["香港-01"]

    prepare_install(ctx, converter=converter)
    result = lifecycle.install(ctx, quiet=True, skip_start=True)
    assert result.status == "OK"

    empty_root = tmp_path / "empty-pool"
    empty_root.mkdir()
    ctx_empty = make_context(empty_root)

    def empty_converter(_url, destination):
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        with open(destination, "w", encoding="utf-8") as handle:
            handle.write("proxies: []\n")
        return []

    prepare_install(ctx_empty, converter=empty_converter)
    with pytest.raises(FailClosed):
        lifecycle.install(ctx_empty, quiet=True, skip_start=True)


def test_install_no_start_leaves_service_disabled(tmp_path):
    """KeepAlive implies RunAtLoad, so only ``disable`` keeps boot clean."""
    ctx, harness, _network = _installed(tmp_path)
    assert harness.disabled is True
    assert harness.loaded is False
    assert any(
        call.argv[:2] == ["launchctl", "disable"] for call in ctx.executor.calls
    )


def test_start_enables_bootstraps_then_disables(tmp_path):
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "OK"
    assert harness.running is True
    assert harness.disabled is True, "the loaded job keeps running but must not auto-start"
    commands = [call.argv[:2] for call in ctx.executor.calls]
    enable_at = commands.index(["launchctl", "enable"])
    bootstrap_at = commands.index(["launchctl", "bootstrap"])
    disable_at = len(commands) - 1 - commands[::-1].index(["launchctl", "disable"])
    assert enable_at < bootstrap_at < disable_at


def test_stop_bootout_and_disable(tmp_path):
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    ctx.executor.calls.clear()

    report = lifecycle.stop(ctx, quiet=True)

    assert report.status == "OK"
    assert harness.loaded is False
    assert harness.disabled is True
    commands = [call.argv[:2] for call in ctx.executor.calls]
    assert commands.index(["launchctl", "bootout"]) < commands.index(["launchctl", "disable"])


def _fail_on(ctx, *prefix):
    """Make one launchctl subcommand fail, keeping the rest of the fake working."""
    original = ctx.executor.run

    def run(argv, **kwargs):
        if tuple(argv[: len(prefix)]) == tuple(prefix):
            return Result(tuple(argv), 1, "", "refused")
        return original(argv, **kwargs)

    ctx.executor.run = run


def test_stop_core_disable_runs_even_if_bootout_fails(tmp_path):
    """``disable`` must run in ``finally``: never leave a boot-enabled job."""
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    ctx.executor.calls.clear()
    _fail_on(ctx, "launchctl", "bootout")

    with pytest.raises(NotReady):
        lifecycle._stop_core(ctx)

    assert ctx.executor.count("launchctl", "disable") >= 1
    assert harness.disabled is True
    assert harness.running is True, "a still-running core is not a safe rollback"


def test_post_start_disable_failure_rolls_back(tmp_path):
    """A failed persistent disable is a failed start, not a warning."""
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    _fail_on(ctx, "launchctl", "disable")

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert report.exit_code not in (0, None)
    assert harness.loaded is False, "the core must be booted out again"
    assert ctx.executor.count("launchctl", "bootout") >= 1
    state = lifecycle.load_state(ctx.layout)
    assert state.tun_ok is False


def test_post_start_disable_readback_failure_rolls_back(tmp_path):
    """An unreadable override is not a confirmation of "disabled"."""
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    _fail_on(ctx, "launchctl", "print-disabled")

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert harness.loaded is False


# ---- install: geo data / ownership / interpreter --------------------------


def test_install_puts_geodata_in_the_mihomo_home_directory(tmp_path):
    """``mihomo -t`` and the runner both use ``-d support``; ``state/`` is wrong."""
    ctx = make_context(tmp_path, validator=None)
    prepare_install(ctx)
    _add_geodata(ctx)

    assert lifecycle.install(ctx, quiet=True, skip_start=True).status == "OK"

    for name in ("GeoIP.dat", "GeoSite.dat"):
        installed = os.path.join(ctx.layout.mihomo_home, name)
        assert os.path.isfile(installed), name
        assert open(installed, "rb").read() == b"geo-" + name.encode()
        assert not os.path.exists(os.path.join(ctx.layout.state_dir, name))
    if os.name != "nt":
        assert_posix_mode(os.path.join(ctx.layout.mihomo_home, "GeoIP.dat"), 0o644)

    call = next((item for item in ctx.executor.calls if "-t" in item.argv), None)
    assert call is not None, "install must validate the rendered config"
    assert call.argv[call.argv.index("-d") + 1] == ctx.layout.mihomo_home


def test_install_fails_closed_before_mihomo_when_geodata_is_missing(tmp_path):
    ctx = make_context(tmp_path, validator=None)
    prepare_install(ctx)  # no GeoIP.dat / GeoSite.dat next to the binary

    with pytest.raises(config.RenderError) as excinfo:
        lifecycle.install(ctx, quiet=True, skip_start=True)

    message = str(excinfo.value)
    assert "GeoIP.dat" in message and "GeoSite.dat" in message
    assert "MPM_MIHOMO_BINARY" in message
    assert ctx.executor.count(ctx.layout.binary, "-t") == 0
    assert not os.path.exists(ctx.layout.config)


def _is_subpath(child: str, parent: str) -> bool:
    child_n = os.path.normcase(os.path.normpath(child))
    parent_n = os.path.normcase(os.path.normpath(parent))
    return child_n != parent_n and child_n.startswith(parent_n + os.sep)


def test_provider_path_plist_and_geodata_share_the_mihomo_home(tmp_path):
    """Invariant: one ``-d`` directory for the plist, ``mihomo -t`` and the provider.

    mihomo rejects a provider path that is not below its home (or in
    ``SAFE_PATHS``), so the rendered provider path, the geo databases and the
    plist's ``--state-dir``/``WorkingDirectory`` must all resolve to
    ``layout.support`` - never to ``layout.state_dir``.
    """
    ctx = make_context(tmp_path, validator=None)
    prepare_install(ctx)
    _add_geodata(ctx)
    assert lifecycle.install(ctx, quiet=True, skip_start=True).status == "OK"

    plist_document = plistlib.loads(open(ctx.layout.plist, "rb").read())
    arguments = plist_document["ProgramArguments"]
    plist_home = arguments[arguments.index("--state-dir") + 1]
    assert plist_home == plist_document["WorkingDirectory"]
    assert plist_home == ctx.layout.to_target_path(ctx.layout.mihomo_home)
    assert plist_home != ctx.layout.to_target_path(ctx.layout.state_dir)

    call = next((item for item in ctx.executor.calls if "-t" in item.argv), None)
    assert call is not None, "install must validate the rendered config"
    validate_home = call.argv[call.argv.index("-d") + 1]
    assert validate_home == ctx.layout.mihomo_home
    assert ctx.layout.to_target_path(validate_home) == plist_home

    with open(ctx.layout.config, "r", encoding="utf-8") as handle:
        config_document = yaml.safe_load(handle.read())
    provider_path = config_document["proxy-providers"]["subscription"]["path"]
    assert _is_subpath(provider_path, validate_home), provider_path
    assert os.path.dirname(os.path.normpath(provider_path)) == os.path.normpath(
        os.path.join(validate_home, "providers")
    )

    # geo data is installed where ``-d`` points, so mihomo -t never downloads it
    for name in ("GeoIP.dat", "GeoSite.dat"):
        assert os.path.isfile(os.path.join(validate_home, name)), name


def test_root_system_install_chowns_state_and_secrets_to_root_wheel(tmp_path):
    owner = _Ownership(0)
    ctx = make_context(
        tmp_path,
        system_profile=True,
        geteuid=owner.geteuid,
        chown=owner.chown,
    )
    prepare_install(ctx)

    assert lifecycle.install(ctx, quiet=True, skip_start=True).status == "OK"

    owned = owner.paths()
    for path in (
        ctx.layout.support,
        ctx.layout.providers,
        ctx.layout.state_dir,
        ctx.layout.logs,
        ctx.layout.secret_file,
        ctx.layout.deployment_state,
        ctx.layout.provider_file,
    ):
        assert os.path.normpath(path) in owned, path
    assert all((uid, gid) == (0, 0) for _path, uid, gid in owner.calls)


def test_non_root_install_never_chowns(tmp_path):
    owner = _Ownership(501)
    ctx = make_context(
        tmp_path,
        system_profile=True,
        geteuid=owner.geteuid,
        chown=owner.chown,
    )
    prepare_install(ctx)

    assert lifecycle.install(ctx, quiet=True, skip_start=True).status == "OK"
    assert owner.calls == []


def test_installed_cli_defaults_to_the_installing_interpreter(tmp_path):
    interpreter = "/opt/homebrew/bin/python3.13"
    ctx = make_context(tmp_path, python=interpreter)
    prepare_install(ctx)

    lifecycle.install(ctx, quiet=True, skip_start=True)

    text = open(ctx.layout.cli_entry, encoding="utf-8").read()
    assert f"MPM_PYTHON:={interpreter}" in text
    assert "/usr/bin/python3" not in text, "stock python3 is 3.9 and has no PyYAML"


# ---- start: TUN -----------------------------------------------------------


def test_start_tun_success_never_touches_networksetup(tmp_path):
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    report = lifecycle.start(ctx, quiet=True)
    assert report.status == "OK"
    assert harness.running is True
    assert ctx.executor.count("networksetup") == 0
    state = lifecycle.load_state(ctx.layout)
    assert state.mode == "tun"
    assert state.tun_ok is True


def test_start_repins_gpt_only_when_asked(tmp_path, monkeypatch):
    """A load resets GPT to AUTO-FOREIGN; only the CLI paths ask for the pick."""
    ctx, _harness, _network = _installed(tmp_path)
    calls: list[object] = []
    monkeypatch.setattr(lifecycle, "_ensure_gpt_allocation",
                        lambda inner, report: calls.append(inner))

    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    assert calls == [], "boot/mpm-switch keeps its own pick in boot_switch"

    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True, re_pin_gpt=True)
    assert calls == [ctx]


def test_start_repins_gpt_for_an_already_running_core(tmp_path, monkeypatch):
    ctx, _harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    calls: list[object] = []
    monkeypatch.setattr(lifecycle, "_ensure_gpt_allocation",
                        lambda inner, report: calls.append(inner))

    report = lifecycle.start(ctx, quiet=True, re_pin_gpt=True)

    assert report.status == "UNCHANGED"
    assert calls == [ctx]


def test_live_install_retries_rejected_reload_then_repins_gpt(tmp_path, monkeypatch):
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    assert lifecycle.start(ctx, quiet=True).status == "OK"
    with open(ctx.layout.config, "a", encoding="utf-8") as handle:
        handle.write("\n# Old rendered configuration\n")

    calls = []
    outcomes = iter([False, True])

    def reload_core(layout, *, say):
        calls.append("reload")
        return next(outcomes)

    def ensure_gpt(layout, *, say):
        calls.append("verify GPT")
        return "verified exit"

    monkeypatch.setattr(lifecycle.node_pipeline_mod, "_reload_core", reload_core)
    monkeypatch.setattr(lifecycle.node_pipeline_mod, "ensure_gpt_exit", ensure_gpt)
    monkeypatch.setattr(
        lifecycle.node_pipeline_mod, "ensure_grokbot_exit",
        lambda layout, *, say: {"GROKBOT": "verified exit"},
    )
    Path(ctx.layout.valid_provider_file).write_text("proxies: []\n", encoding="utf-8")

    first = lifecycle.install(ctx, quiet=True)
    assert first.status == "FAILED"
    assert first.exit_code != 0
    assert calls == ["reload"]
    assert harness.running

    retry = lifecycle.install(ctx, quiet=True)
    assert retry.data["configure"] == "UNCHANGED"
    assert retry.status == "OK"
    assert calls == ["reload", "reload", "verify GPT"]
    assert harness.running

    assert lifecycle.install(ctx, quiet=True).status == "UNCHANGED"
    assert calls == ["reload", "reload", "verify GPT", "verify GPT"]


def test_live_reload_reports_unverified_gpt_without_stopping_core(tmp_path, monkeypatch):
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    assert lifecycle.start(ctx, quiet=True).status == "OK"
    Path(ctx.layout.valid_provider_file).write_text("proxies: []\n", encoding="utf-8")
    monkeypatch.setattr(lifecycle.node_pipeline_mod, "_reload_core", lambda *a, **k: True)
    monkeypatch.setattr(lifecycle.node_pipeline_mod, "ensure_gpt_exit", lambda *a, **k: None)

    report = lifecycle.start(ctx, quiet=True, reload_config=True)
    assert report.status == "DEGRADED"
    assert report.exit_code != 0
    assert harness.running


def test_restart_repins_gpt_after_the_new_core_is_up(tmp_path, monkeypatch):
    ctx, _harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN, NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    calls: list[object] = []
    monkeypatch.setattr(lifecycle, "_ensure_gpt_allocation",
                        lambda inner, report: calls.append(inner))

    report = lifecycle.restart(ctx, quiet=True)

    assert report.status == "OK"
    assert calls == [ctx]


def test_start_is_idempotent_when_already_running(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    before = (
        ctx.executor.count("launchctl", "bootstrap")
        + ctx.executor.count("launchctl", "kickstart")
        + ctx.executor.count("launchctl", "bootout")
    )
    second = lifecycle.start(ctx, quiet=True)
    after = (
        ctx.executor.count("launchctl", "bootstrap")
        + ctx.executor.count("launchctl", "kickstart")
        + ctx.executor.count("launchctl", "bootout")
    )
    assert second.status == "UNCHANGED"
    assert after == before, "an already-running core must not be started twice"


def test_start_already_running_disable_readback_failure_fails_safe(tmp_path):
    """An unconfirmed override on an already-running core is a failed start.

    Like the fresh paths, the already-running branch must read the disable
    override back; a failure runs the safety stop transaction (bootout +
    disable) instead of reporting a false UNCHANGED or raising past the CLI.
    """
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    assert harness.running is True
    _fail_on(ctx, "launchctl", "print-disabled")

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert report.exit_code not in (0, None)
    assert harness.loaded is False, "the running core is stopped by the safety transaction"
    assert ctx.executor.count("launchctl", "bootout") >= 1
    assert any("disable" in warning or "override" in warning for warning in report.warnings)


def test_start_rejects_a_running_kernel_below_the_floor(tmp_path):
    """The on-disk binary can be new while the *running* core is old; a bare
    UNCHANGED would certify a kernel without the fail-closed REJECT contract."""
    ctx, harness, _network = _installed(tmp_path)
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)
    lifecycle.start(ctx, quiet=True)
    assert harness.running is True

    ctx.controller_factory = lambda secret: FakeController(version="1.19.10")
    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert report.exit_code not in (0, None)
    assert harness.loaded is False, "a below-floor running core is stopped"
    assert any("below the required" in warning for warning in report.warnings)


# ---- start: failure is FAILED, never a mixed takeover ---------------------


def test_start_health_failure_stops_and_restores_no_mixed_takeover(tmp_path):
    """A TUN failure must stop the core and leave the system proxy alone."""
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    network.seed_bypass("Wi-Fi", ["*.corp.example"])
    ctx.tun_observer = _tun_sequence(NO_TUN, NO_TUN)

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert report.exit_code not in (0, None)
    assert harness.loaded is False
    assert harness.disabled is True
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"
    assert network.state["Wi-Fi"]["web"]["port"] == 8080
    assert ctx.executor.count("networksetup", "-setwebproxy", "Wi-Fi", "127.0.0.1") == 0
    assert not snapshot_exists(ctx.layout.network_backup)
    text = open(ctx.layout.config, encoding="utf-8").read()
    assert "enhanced-mode: fake-ip" in text, "the TUN config must not be replaced by mixed"
    assert "redir-host" not in text
    state = lifecycle.load_state(ctx.layout)
    assert state.mode == "tun"
    assert state.degraded is False


def test_start_wait_running_failure_stops_without_mixed(tmp_path):
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    harness.start_failures = 1

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert harness.loaded is False
    assert harness.disabled is True
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"
    assert not snapshot_exists(ctx.layout.network_backup)


def test_start_readiness_failure_stops_without_mixed(tmp_path):
    class _ReadinessFails(FakeController):
        def version(self, *, timeout: float | None = None):
            raise ControllerError("controller not ready")

    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    ctx.controller_factory = lambda _secret: _ReadinessFails()

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert harness.loaded is False
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"


def test_start_unhealthy_core_stops_without_mixed(tmp_path):
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    ctx.controller_factory = lambda _secret: FakeController(node_count=3, alive=0)

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert harness.loaded is False
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"


def test_start_requires_autoforeign_and_gpt_group_liveness(tmp_path):
    ctx, harness, _network = _installed(tmp_path)
    ctx.controller_factory = lambda _secret: FakeController(
        group_alive={"AUTO-FOREIGN": True, "GPT": False}
    )

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "FAILED"
    assert any("GPT" in warning for warning in report.warnings)
    assert harness.loaded is False


def test_start_conflict_refuses_before_any_launchd_action(tmp_path):
    from mpm_macos.conflict import ConflictReport

    ctx, harness, _network = _installed(tmp_path)
    ctx.conflict_detector = lambda: ConflictReport(
        ok=False, reasons=["外部 VPN 已连接：Nextin"]
    )
    # install already registered the boot-switch job, so compare against the
    # pre-start count: the refusal must not bootstrap anything *new*.
    bootstraps_before = ctx.executor.count("launchctl", "bootstrap")

    with pytest.raises(FailClosed) as excinfo:
        lifecycle.start(ctx, quiet=True)

    assert "Nextin" in str(excinfo.value)
    assert harness.loaded is False
    assert ctx.executor.count("launchctl", "bootstrap") == bootstraps_before


# ---- start: explicit mixed mode only --------------------------------------


def test_explicit_mixed_start_sets_the_proxy(tmp_path):
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    network.seed_bypass("Wi-Fi", ["*.corp.example"])

    report = lifecycle.start(ctx, quiet=True, mode="mixed")

    assert report.status == "DEGRADED"
    assert report.data["mode"] == "mixed"
    assert harness.running is True
    assert harness.disabled is True
    assert snapshot_exists(ctx.layout.network_backup)
    assert network.state["Wi-Fi"]["web"]["server"] == "127.0.0.1"
    assert network.state["Wi-Fi"]["web"]["port"] == 7890
    assert network.state["Wi-Fi"]["bypass"] == ["*.corp.example"]
    state = lifecycle.load_state(ctx.layout)
    assert state.mode == "mixed"
    assert state.degraded is True
    assert "Wi-Fi" in state.services
    assert "redir-host" in open(ctx.layout.config, encoding="utf-8").read()


def test_explicit_mixed_start_failure_never_sets_the_system_proxy(tmp_path):
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    ctx.controller_factory = lambda _secret: FakeController(node_count=3, alive=0)

    report = lifecycle.start(ctx, quiet=True, mode="mixed")

    assert report.status == "FAILED"
    assert harness.loaded is False
    assert harness.disabled is True
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"
    assert network.state["Wi-Fi"]["web"]["enabled"] is True
    assert ctx.executor.count("networksetup", "-setwebproxy", "Wi-Fi", "127.0.0.1") == 0
    assert not snapshot_exists(ctx.layout.network_backup)
    # the failed mixed attempt must not leave a mixed config for the next start
    assert "enhanced-mode: fake-ip" in open(ctx.layout.config, encoding="utf-8").read()
    assert lifecycle.load_state(ctx.layout).mode == "tun"


# ---- stop / crash recovery ------------------------------------------------


def test_stop_restores_the_proxy_and_removes_the_snapshot(tmp_path):
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    network.seed_bypass("Wi-Fi", ["*.corp.example"])
    lifecycle.start(ctx, quiet=True, mode="mixed")
    assert network.state["Wi-Fi"]["web"]["server"] == "127.0.0.1"

    report = lifecycle.stop(ctx, quiet=True)

    assert report.status == "OK"
    assert harness.loaded is False
    assert harness.disabled is True
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"
    assert network.state["Wi-Fi"]["web"]["port"] == 8080
    assert network.state["Wi-Fi"]["web"]["enabled"] is True
    assert network.state["Wi-Fi"]["bypass"] == ["*.corp.example"]
    assert not snapshot_exists(ctx.layout.network_backup)
    assert ctx.executor.count("launchctl", "bootout") >= 1
    assert ctx.executor.count("launchctl", "disable") >= 1


def test_stop_is_idempotent_when_never_started(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    report = lifecycle.stop(ctx, quiet=True)
    assert report.status == "UNCHANGED"
    assert _harness.disabled is True


def test_start_restores_an_unfinished_transaction_first(tmp_path):
    ctx, harness, network = _installed(tmp_path)
    network.seed("Wi-Fi", "web", enabled=True, server="10.0.0.5", port=8080)
    lifecycle.start(ctx, quiet=True, mode="mixed")
    assert snapshot_exists(ctx.layout.network_backup)

    # simulate a crash: the job is gone but the proxy and snapshot remain
    harness.loaded = False
    harness.running = False
    ctx.tun_observer = _tun_sequence(NO_TUN, WITH_TUN)

    report = lifecycle.start(ctx, quiet=True)

    assert report.status == "OK"
    assert network.state["Wi-Fi"]["web"]["server"] == "10.0.0.5"
    assert not snapshot_exists(ctx.layout.network_backup)
    state = lifecycle.load_state(ctx.layout)
    assert state.mode == "tun"


# ---- status / preflight ---------------------------------------------------


def test_status_reports_degraded_for_explicit_mixed(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    lifecycle.start(ctx, quiet=True, mode="mixed")

    report = lifecycle.status(ctx)

    assert report.status == "DEGRADED"
    assert report.data["mode"] == "mixed"
    assert report.data["health"]["state"] == "DEGRADED"
    assert report.data["network_proxy"]["matches_saved_state"] is True


def test_preflight_report_is_ok_for_darwin_arm64(tmp_path):
    ctx = make_context(tmp_path)
    report = lifecycle.run_preflight(ctx)
    assert report.status == "OK"
    assert report.data["supported"] is True
    assert report.data["mode"] == "tun"


def test_preflight_report_is_unsupported_for_linux(tmp_path):
    from macos_test_support import darwin_facts

    ctx = make_context(tmp_path, facts=darwin_facts(system="linux"))
    report = lifecycle.run_preflight(ctx)
    assert report.status == "FAILED"
    assert report.exit_code == 4


# ---- uninstall ------------------------------------------------------------


def test_uninstall_keeps_state_by_default(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    report = lifecycle.uninstall(ctx, quiet=True)
    assert report.status == "OK"
    assert not os.path.exists(ctx.layout.plist)
    assert not os.path.exists(ctx.layout.cli_entry)
    assert os.path.isdir(ctx.layout.support)
    assert os.path.isfile(ctx.layout.config)


def test_uninstall_purge_removes_state(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    lifecycle.uninstall(ctx, purge=True, quiet=True)
    assert not os.path.exists(ctx.layout.support)
    assert not os.path.exists(ctx.layout.run_dir)


def test_uninstall_purge_wrong_exit_code_is_degraded_and_retains_state(tmp_path):
    ctx, harness, _network = _installed(tmp_path)
    Path(ctx.layout.config).write_text("keep-me", encoding="utf-8")

    def wrong_rc(argv):
        if argv[-1].endswith("com.mihomo-proxy-management.core"):
            return (5, "", 'Could not find service "com.mihomo-proxy-management.core" in domain for system')
        return harness._print(argv)

    ctx.executor.set("launchctl print", wrong_rc)
    report = lifecycle.uninstall(ctx, purge=True, quiet=True)
    assert report.status == "DEGRADED"
    assert Path(ctx.layout.config).exists()


@pytest.mark.parametrize(("code", "response", "expected"), [
    (113, 'Bad request.\\nCould not find service "com.mihomo-proxy-management.core" in domain for system', "OK"),
    (5, 'Could not find service "com.mihomo-proxy-management.core" in domain for system', "DEGRADED"),
    (113, 'Could not find service "com.mihomo-proxy-management.core" in domain for user/501', "DEGRADED"),
    (113, 'Could not find service "other.label" in domain for system', "DEGRADED"),
])
def test_uninstall_print_missing_response_boundaries(tmp_path, monkeypatch, code, response, expected):
    ctx, harness, _network = _installed(tmp_path)
    before = {
        str(path.relative_to(ctx.layout.root)): path.read_bytes()
        for path in Path(ctx.layout.root).rglob("*") if path.is_file()
    }
    removal_calls: list[str] = []
    original_remove = lifecycle.remove_if_present

    def recording_remove(path):
        removal_calls.append(path)
        return original_remove(path)

    monkeypatch.setattr(lifecycle, "remove_if_present", recording_remove)

    def respond(argv):
        if argv[-1].endswith("com.mihomo-proxy-management.core"):
            return (code, "", response.replace("\\n", "\n"))
        return harness._print(argv)

    ctx.executor.set("launchctl print", respond)
    report = lifecycle.uninstall(ctx, purge=True, quiet=True)
    assert report.status == expected
    layout = ctx.layout
    full_removal_set = {
        layout.plist, layout.boot_plist, layout.feishu_sync_plist,
        layout.xigua_ippool_plist, layout.node_pipeline_plist,
        layout.snapshot_plist, layout.diagnostics_snapshot,
        layout.cli_entry, layout.switch_entry, layout.libexec,
        layout.share, layout.support, layout.run_dir,
    }
    assert len(full_removal_set) == 13
    if expected == "OK":
        assert set(removal_calls) == full_removal_set
        assert len(removal_calls) == len(full_removal_set)
        assert not os.path.exists(ctx.layout.support)
        assert not os.path.exists(ctx.layout.run_dir)
    else:
        assert removal_calls == []
        after = {
            str(path.relative_to(ctx.layout.root)): path.read_bytes()
            for path in Path(ctx.layout.root).rglob("*") if path.is_file()
        }
        assert after == before


def test_launchd_parse_print_does_not_take_fields_from_following_block():
    text = "system/demo = {\n}\n state = running\n pid = 42\n"
    with pytest.raises(FailClosed):
        launchdctl.parse_print(text, label="demo", domain="system")


def test_launchd_parse_print_does_not_skip_a_malformed_first_service_header():
    label = "com.mihomo-proxy-management.core"
    valid = f"system/{label} = {{\n state = running\n}}\n"
    text = f"gui/not-a-domain/{label} = {{\n}}\n" + valid
    with pytest.raises(FailClosed):
        launchdctl.parse_print(text, label=label, domain="system")


def test_uninstall_removes_the_diagnostics_snapshot(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    os.makedirs(ctx.layout.diagnostics_dir, exist_ok=True)
    Path(ctx.layout.diagnostics_snapshot).write_text("{}", encoding="utf-8")

    report = lifecycle.uninstall(ctx, quiet=True)

    assert report.status == "OK", report.messages
    assert not os.path.exists(ctx.layout.diagnostics_snapshot)
    assert os.path.isdir(ctx.layout.support), "non-purge keeps the rest of the state"


def test_uninstall_disables_a_job_even_when_bootout_fails(tmp_path):
    if os.name == "nt":
        pytest.skip("symlink/permission semantics are POSIX-only")
    ctx, harness, _network = _installed(tmp_path)
    original_bootout = harness._bootout

    def failing_snapshot_bootout(argv):
        if "snapshot" in argv[-1]:
            return (1, "", "bootout refused")
        return original_bootout(argv)

    ctx.executor.set("launchctl bootout", failing_snapshot_bootout)
    harness.snapshot_disabled = False

    report = lifecycle.uninstall(ctx, quiet=True)

    assert harness.snapshot_disabled is True, "disable must still run"
    assert report.status == "DEGRADED"
    assert any("uninstall incomplete" in warning for warning in report.warnings)


def test_uninstall_keeps_retry_assets_and_snapshot_on_failure(tmp_path, monkeypatch):
    """A stop that cannot be confirmed is a DEGRADED teardown, never file loss.

    The complete retry assets (every job plist *and* the programs they launch)
    stay so a later uninstall can finish, but the diagnostics snapshot and its
    plist are removed so a stale deployment cannot be read or re-published.
    """
    ctx, _harness, _network = _installed(tmp_path)
    diagnostics_dir = Path(ctx.layout.diagnostics_dir)
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    Path(ctx.layout.diagnostics_snapshot).write_text("{}", encoding="utf-8")

    def unconfirmed_stop(_ctx, *, quiet=False):
        report = lifecycle.Report(command="stop")
        report.status = "FAILED"
        return report

    monkeypatch.setattr(lifecycle, "stop", unconfirmed_stop)

    report = lifecycle.uninstall(ctx, quiet=True)

    assert report.status == "DEGRADED"
    # Retry assets: the job plists and the program they launch must survive.
    assert os.path.exists(ctx.layout.plist), "the core plist is the retry asset"
    assert os.path.exists(ctx.layout.cli_entry), "the program is part of the retry assets"
    assert os.path.exists(ctx.layout.libexec)
    # Keep the loaded-job definition and state until launchd confirms unload.
    assert os.path.exists(ctx.layout.diagnostics_snapshot)
    assert os.path.exists(ctx.layout.snapshot_plist)


@pytest.mark.parametrize("response", ["", "no such process", "unexpected launchctl output"])
def test_uninstall_purge_query_ambiguity_retains_all_assets(tmp_path, response):
    ctx, _harness, _network = _installed(tmp_path)
    Path(ctx.layout.diagnostics_snapshot).parent.mkdir(parents=True, exist_ok=True)
    Path(ctx.layout.diagnostics_snapshot).write_text("{}", encoding="utf-8")
    ctx.executor.set("launchctl print", (0 if response else 0, response, ""))

    report = lifecycle.uninstall(ctx, purge=True, quiet=True)

    assert report.status != "OK"
    assert not any("purge: configuration" in item for item in report.messages)
    assert Path(ctx.layout.plist).exists()
    assert Path(ctx.layout.snapshot_plist).exists()
    assert Path(ctx.layout.diagnostics_snapshot).exists()
    assert Path(ctx.layout.support).exists()


def test_uninstall_reads_back_each_sub_job_disable(tmp_path, monkeypatch):
    """A sub-job whose disable override does not stick is a shutdown failure."""
    ctx, _harness, _network = _installed(tmp_path)

    class _StubbornJob:
        def bootout(self):
            pass

        def disable(self):
            pass

        def is_disabled(self):
            return False

    monkeypatch.setattr(lifecycle, "_node_pipeline_launchd", lambda _ctx: _StubbornJob())

    report = lifecycle.uninstall(ctx, quiet=True)

    assert report.status == "DEGRADED"
    assert any("node-pipeline disable override was not confirmed" in w for w in report.warnings)
    assert any("uninstall incomplete" in w for w in report.warnings)


def test_start_runs_the_kernel_gate_even_for_a_running_core(tmp_path):
    ctx, _harness, _network = _installed(tmp_path)
    calls: list[str] = []

    class _Running:
        def state(self):
            return type("State", (), {"running": True, "loaded": True})()

    ctx.launchd = lambda: _Running()

    def below_floor(binary: str) -> None:
        calls.append(binary)
        raise FailClosed("kernel below the supported floor")

    ctx.kernel_checker = below_floor

    with pytest.raises(FailClosed):
        lifecycle.start(ctx, quiet=True)

    assert calls == [ctx.layout.binary], "a running core is gated before any early return"


def test_start_runs_the_kernel_gate_for_a_reused_config(tmp_path):
    """A same-mode start reuses ``config.yaml`` and skips ``configure``; the
    gate must still run, because that kernel parses the existing file."""
    ctx, _harness, _network = _installed(tmp_path)
    state = lifecycle.load_state(ctx.layout)
    assert state.mode == "tun" and os.path.isfile(ctx.layout.config)
    calls: list[str] = []

    def gate(binary: str) -> None:
        calls.append(binary)
        raise RuntimeError("gate passed")

    ctx.kernel_checker = gate
    with pytest.raises(RuntimeError, match="gate passed"):
        lifecycle.start(ctx, quiet=True)

    assert calls == [ctx.layout.binary]


def test_install_refuses_a_symlinked_managed_directory(tmp_path):
    if os.name == "nt":
        pytest.skip("symlink semantics are POSIX-only")
    ctx = make_context(tmp_path)
    prepare_install(ctx)
    parent = Path(ctx.layout.support).parent
    parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    os.symlink(victim, ctx.layout.support)

    with pytest.raises(FailClosed, match="symlinked managed directory"):
        lifecycle.install(ctx, quiet=True, skip_start=True)

    assert list(victim.iterdir()) == [], "a refused install must not write through the link"
