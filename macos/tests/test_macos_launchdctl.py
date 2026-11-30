"""``launchctl`` adapter: argv construction, parsing and fixed-label scope."""

from __future__ import annotations

import pytest

from mpm_common.errors import FailClosed
from mpm_common.executor import FakeExecutor
from mpm_macos import launchdctl
from mpm_macos.paths import BOOT_LABEL

from macos_test_support import LaunchdHarness

pytestmark = pytest.mark.macos

LABEL = "com.mihomo-proxy-management.core"
PLIST = "/Library/LaunchDaemons/com.mihomo-proxy-management.core.plist"

RUNNING = f"""system/{LABEL} = {{
\tactive count = 1
\tpath = {PLIST}
\ttype = LaunchDaemon
\tstate = running
\tprogram = /usr/bin/python3
\tpid = 4321
\tlast exit code = 0
}}
"""

STOPPED = f"""system/{LABEL} = {{
\tpath = {PLIST}
\tstate = not running
\tlast exit code = 0
}}
"""


def test_parse_running():
    state = launchdctl.parse_print(RUNNING)
    assert state.loaded is True
    assert state.running is True
    assert state.pid == 4321
    assert state.last_exit == 0
    assert state.state_text == "running"
    assert state.program == "/usr/bin/python3"


def test_parse_stopped_but_loaded():
    state = launchdctl.parse_print(STOPPED)
    assert state.loaded is True
    assert state.running is False
    assert state.last_exit == 0


def test_parse_not_found():
    state = launchdctl.parse_print(
        'Could not find service "com.mihomo-proxy-management.core" in domain for system',
        returncode=113,
    )
    assert state.loaded is False
    assert state.running is False


def test_parse_macos_bad_request_missing_response():
    state = launchdctl.parse_print(
        f'Bad request.\nCould not find service "{LABEL}" in domain for system',
        returncode=113,
    )
    assert state.loaded is False


def test_parse_print_supports_user_domain():
    response = RUNNING.replace(f"system/{LABEL}", f"user/501/{LABEL}")
    assert launchdctl.parse_print(response, domain="user/501").running is True
    missing = f'Could not find service "{LABEL}" in domain for user/501'
    assert launchdctl.parse_print(missing, domain="user/501", returncode=113).loaded is False


def test_parse_nonzero_exit_is_not_loaded():
    with pytest.raises(Exception, match="launchctl print failed"):
        launchdctl.parse_print(RUNNING, returncode=1)


@pytest.mark.parametrize(("text", "label", "code"), [
    ("", LABEL, 0), ("no such process", LABEL, 113),
    (f'Could not find service "other" in domain for system', LABEL, 113),
    (f'Could not find service "{LABEL}" in domain for user/501', LABEL, 113),
    (f'Could not find service "{LABEL}" in domain for system', LABEL, 0),
    (f'error\nCould not find service "{LABEL}" in domain for system', LABEL, 113),
])
def test_parse_print_rejects_ambiguous_missing_responses(text, label, code):
    with pytest.raises(FailClosed):
        launchdctl.parse_print(text, label=label, returncode=code)




def test_parse_print_rejects_wrong_header_before_expected_block():
    mixed = f"gui/501/{LABEL} = {{\n\tstate = running\n}}\n" + RUNNING
    with pytest.raises(FailClosed):
        launchdctl.parse_print(mixed, domain="system", returncode=0)

def _launchd(executor, *, attempts=3):
    return launchdctl.Launchd(
        executor,
        plist=PLIST,
        sleeper=lambda _s: None,
        attempts=attempts,
        interval=0,
    )


def test_bootstrap_uses_domain_and_plist():
    executor = FakeExecutor()
    harness = LaunchdHarness(executor)
    service = _launchd(executor)
    service.bootstrap()
    call = executor.find("launchctl", "bootstrap")
    assert call is not None
    assert call.argv == ["launchctl", "bootstrap", "system", PLIST]
    assert harness.loaded is True


def test_bootstrap_is_idempotent_when_loaded():
    executor = FakeExecutor()
    harness = LaunchdHarness(executor)
    harness.loaded = True
    service = _launchd(executor)
    service.bootstrap()
    assert executor.count("launchctl", "bootstrap") == 0


def test_bootout_targets_the_fixed_label():
    executor = FakeExecutor()
    harness = LaunchdHarness(executor)
    harness.loaded = True
    harness.running = True
    service = _launchd(executor)
    service.bootout()
    call = executor.find("launchctl", "bootout")
    assert call is not None
    assert call.argv == ["launchctl", "bootout", f"system/{LABEL}"]
    assert harness.loaded is False



def test_bootout_disappearance_race_uses_non_default_domain():
    executor = FakeExecutor()
    calls = {"print": 0}

    def print_state(_argv):
        calls["print"] += 1
        if calls["print"] == 1:
            return (0, RUNNING.replace(f"system/{LABEL}", f"user/501/{LABEL}"), "")
        return (113, f'Could not find service "{LABEL}" in domain for user/501', "")

    executor.set(f"launchctl print user/501/{LABEL}", print_state)
    executor.set(f"launchctl bootout user/501/{LABEL}", (113, f'Could not find service "{LABEL}" in domain for user/501', ""))
    service = launchdctl.Launchd(executor, domain="user/501", plist=PLIST,
                                 sleeper=lambda _s: None, attempts=1, interval=0)
    service.bootout()
    call = executor.find("launchctl", "bootout")
    assert call is not None
    assert call.argv == ["launchctl", "bootout", f"user/501/{LABEL}"]
    assert calls["print"] == 1

def test_bootout_is_idempotent_when_not_loaded():
    executor = FakeExecutor()
    LaunchdHarness(executor)
    service = _launchd(executor)
    service.bootout()
    assert executor.count("launchctl", "bootout") == 0


def test_kickstart_targets_the_fixed_label():
    executor = FakeExecutor()
    harness = LaunchdHarness(executor)
    harness.loaded = True
    harness.running = False
    service = _launchd(executor)
    service.kickstart()
    call = executor.find("launchctl", "kickstart")
    assert call is not None
    assert call.argv == ["launchctl", "kickstart", "-k", f"system/{LABEL}"]
    assert harness.running is True


def test_print_argv_is_fixed():
    executor = FakeExecutor()
    LaunchdHarness(executor)
    service = _launchd(executor)
    service.state()
    call = executor.find("launchctl", "print")
    assert call is not None
    assert call.argv == ["launchctl", "print", f"system/{LABEL}"]


def test_wait_running_times_out_without_touching_the_host():
    executor = FakeExecutor()
    harness = LaunchdHarness(executor)
    harness.loaded = True
    harness.running = False
    service = _launchd(executor, attempts=2)
    assert service.wait_running() is False


def test_foreign_label_is_refused():
    with pytest.raises(FailClosed):
        launchdctl.Launchd(FakeExecutor(), plist=PLIST, label="com.example.other")


def test_the_boot_switch_label_is_the_only_other_allowed_label():
    """The boot entry is ours too - and still the only second label."""
    service = launchdctl.Launchd(
        FakeExecutor(), plist="/Library/LaunchDaemons/boot-switch.plist", label=BOOT_LABEL
    )

    assert service.service_target == f"system/{BOOT_LABEL}"
    assert launchdctl.validate_label(BOOT_LABEL) == BOOT_LABEL
    with pytest.raises(FailClosed):
        launchdctl.validate_label("com.mihomo-proxy-management.boot")
    with pytest.raises(FailClosed):
        launchdctl.Launchd(FakeExecutor(), plist=PLIST, label="com.example.boot-switch")


def test_bootstrap_failure_is_reported(monkeypatch):
    executor = FakeExecutor()
    LaunchdHarness(executor)
    executor.set("launchctl bootstrap", (1, "", "Operation not permitted"))
    service = _launchd(executor)
    with pytest.raises(FailClosed):
        service.bootstrap()


def test_parse_disabled_reads_the_label_entry():
    text = (
        "disabled services = {\n"
        '\t"com.example.other" => true\n'
        f'\t"{LABEL}" => disabled\n'
        "}\n"
    )
    assert launchdctl.parse_disabled(text) is True
    assert launchdctl.parse_disabled('disabled services = {\n}\n') is False
    assert launchdctl.parse_disabled(f'disabled services = {{\n\t"{LABEL}" => false\n}}\n') is False


def test_enable_and_disable_use_the_fixed_label():
    executor = FakeExecutor()
    harness = LaunchdHarness(executor)
    service = _launchd(executor)

    service.enable()
    assert harness.disabled is False
    assert executor.find("launchctl", "enable").argv == [
        "launchctl",
        "enable",
        f"system/{LABEL}",
    ]

    service.disable()
    assert harness.disabled is True
    assert executor.find("launchctl", "disable").argv == [
        "launchctl",
        "disable",
        f"system/{LABEL}",
    ]
    assert service.is_disabled() is True


def test_disable_failure_is_reported():
    executor = FakeExecutor()
    LaunchdHarness(executor)
    executor.set("launchctl disable", (1, "", "Operation not permitted"))
    service = _launchd(executor)
    with pytest.raises(FailClosed):
        service.disable()
