"""Thin, strictly scoped ``launchctl`` adapter.

Only the project's own labels are ever addressed - the core job and the
boot-switch job - and every command is built as an argv list (never a shell
string).  Parsing is pure so it can be tested with captured ``launchctl
print`` output on any OS.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable

from mpm_common.errors import FailClosed
from mpm_common.executor import Executor
from mpm_common.sanitize import HOST

from .paths import (
    BOOT_LABEL,
    FEISHU_SYNC_LABEL,
    LABEL,
    NODE_PIPELINE_LABEL,
    SNAPSHOT_LABEL,
    XIGUA_IPPOOL_LABEL,
)

DOMAIN = "system"

#: The only labels this project may operate on.
ALLOWED_LABELS = (
    LABEL,
    BOOT_LABEL,
    FEISHU_SYNC_LABEL,
    NODE_PIPELINE_LABEL,
    SNAPSHOT_LABEL,
    XIGUA_IPPOOL_LABEL,
)

#: ``wait_running``/``wait_stopped`` poll ``WAIT_ATTEMPTS`` times every
#: ``WAIT_INTERVAL`` seconds, i.e. at most ``WAIT_ATTEMPTS * WAIT_INTERVAL``
#: seconds per wait.
WAIT_ATTEMPTS = 40
WAIT_INTERVAL = 0.5

_STATE = re.compile(r"^\s*state\s*=\s*(?P<value>\S+)", re.MULTILINE)
_PID = re.compile(r"^\s*pid\s*=\s*(?P<value>\d+)", re.MULTILINE)
_LAST_EXIT = re.compile(r"^\s*last exit code\s*=\s*(?P<value>-?\d+)", re.MULTILINE)
_PROGRAM = re.compile(r"^\s*program\s*=\s*(?P<value>.+)$", re.MULTILINE)
_NOT_FOUND = re.compile(r'^(?:Bad request\.\s*\n)?Could not find service "(?P<label>[^"]+)" in domain for (?P<domain>system|user/\d+)$', re.IGNORECASE)
_DISABLED_ENTRY = re.compile(
    r'"(?P<label>[^"]+)"\s*=>\s*(?P<value>true|false|disabled|enabled)', re.IGNORECASE
)


def validate_label(label: str) -> str:
    """Only this project's own LaunchDaemons may be operated on."""
    if label not in ALLOWED_LABELS:
        raise FailClosed(f"refusing to operate on a foreign launchd label: {label}")
    return label


@dataclass
class LaunchdState:
    label: str
    loaded: bool = False
    running: bool = False
    pid: int | None = None
    last_exit: int | None = None
    state_text: str = ""
    program: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "loaded": self.loaded,
            "running": self.running,
            "pid": self.pid,
            "last_exit": self.last_exit,
            "state": self.state_text,
        }


def parse_print(text: str, *, label: str = LABEL, domain: str = DOMAIN, returncode: int = 0) -> LaunchdState:
    """Parse ``launchctl print system/<label>`` output.

    A non-zero return code or the "Could not find service" message means the
    job is not loaded; it is never confused with "loaded but stopped".
    """
    payload = text or ""
    missing = _NOT_FOUND.fullmatch(payload.strip())
    if missing:
        if (returncode == 113 and missing.group("label") == label
                and missing.group("domain") == domain):
            return LaunchdState(label=label, loaded=False, running=False)
        raise FailClosed("launchctl print failed (reason=query)")
    if returncode != 0:
        raise FailClosed("launchctl print failed (reason=query)")
    if not payload.strip():
        raise FailClosed("launchctl print failed (reason=query)")
    lines = payload.splitlines()
    first = next((line for line in lines if line.strip()), "")
    header_re = re.compile(r"\s*(?P<value>(?:system|user/\d+|gui/\d+)/[^\s]+)\s*=\s*\{\s*")
    header = header_re.fullmatch(first)
    if not header or header.group("value") != f"{domain}/{label}":
        raise FailClosed("launchctl print failed (reason=query)")
    start = payload.index(first) + len(first)
    depth = 1
    end = start
    while end < len(payload) and depth:
        if payload[end] == "{":
            depth += 1
        elif payload[end] == "}":
            depth -= 1
        end += 1
    if depth:
        raise FailClosed("launchctl print failed (reason=query)")
    block = payload[start:end - 1]
    state_match = _STATE.search(block)
    pid_match = _PID.search(block)
    exit_match = _LAST_EXIT.search(block)
    program_match = _PROGRAM.search(block)
    if not state_match and "path = " not in block:
        raise FailClosed("launchctl print failed (reason=query)")
    state_text = state_match.group("value") if state_match else ""
    loaded = bool(state_match or "path = " in block)
    if not loaded:
        raise FailClosed("launchctl print failed (reason=query)")
    return LaunchdState(
        label=label,
        loaded=loaded,
        running=state_text == "running",
        pid=int(pid_match.group("value")) if pid_match else None,
        last_exit=int(exit_match.group("value")) if exit_match else None,
        state_text=state_text,
        program=(program_match.group("value").strip() if program_match else ""),
    )


def parse_disabled(text: str, *, label: str = LABEL) -> bool:
    """Parse ``launchctl print-disabled system`` for one label.

    ``launchctl print-disabled system`` prints entries such as::

        disabled services = {
        \t"com.example.job" => true
        \t"com.example.other" => disabled
        }

    A label that is absent is enabled (the launchd default).
    """
    for match in _DISABLED_ENTRY.finditer(text or ""):
        if match.group("label") == label:
            return match.group("value").lower() in ("true", "disabled")
    return False


class Launchd:
    """``launchctl`` operations for the fixed label only."""

    def __init__(
        self,
        executor: Executor,
        *,
        plist: str,
        label: str = LABEL,
        domain: str = DOMAIN,
        sleeper: Callable[[float], None] = time.sleep,
        attempts: int = WAIT_ATTEMPTS,
        interval: float = WAIT_INTERVAL,
    ) -> None:
        self.executor = executor
        self.plist = plist
        self.label = validate_label(label)
        self.domain = domain
        self.sleeper = sleeper
        self.attempts = attempts
        self.interval = interval

    # ---- command construction -----------------------------------------
    @property
    def service_target(self) -> str:
        return f"{self.domain}/{self.label}"

    def bootstrap_argv(self) -> list[str]:
        return ["launchctl", "bootstrap", self.domain, self.plist]

    def bootout_argv(self) -> list[str]:
        return ["launchctl", "bootout", self.service_target]

    def kickstart_argv(self) -> list[str]:
        return ["launchctl", "kickstart", "-k", self.service_target]

    def print_argv(self) -> list[str]:
        return ["launchctl", "print", self.service_target]

    def enable_argv(self) -> list[str]:
        return ["launchctl", "enable", self.service_target]

    def disable_argv(self) -> list[str]:
        return ["launchctl", "disable", self.service_target]

    def print_disabled_argv(self) -> list[str]:
        return ["launchctl", "print-disabled", self.domain]

    # ---- state ---------------------------------------------------------
    def state(self) -> LaunchdState:
        result = self.executor.run(self.print_argv())
        return parse_print(
            (result.stdout or "") + (result.stderr or ""),
            label=self.label,
            domain=self.domain,
            returncode=result.returncode,
        )

    def loaded(self) -> bool:
        return self.state().loaded

    def running(self) -> bool:
        return self.state().running

    def is_disabled(self) -> bool:
        """Whether the persistent launchd override disables this label."""
        result = self.executor.run(self.print_disabled_argv())
        if not result.ok:
            raise FailClosed(
                "launchctl print-disabled failed (reason=internal)"
            )
        return parse_disabled((result.stdout or "") + (result.stderr or ""), label=self.label)

    # ---- operations ----------------------------------------------------
    def bootstrap(self) -> None:
        if self.state().loaded:
            return
        result = self.executor.run(self.bootstrap_argv())
        if not result.ok and not self.state().loaded:
            raise FailClosed(
                "launchctl bootstrap failed (reason=internal)"
            )

    def bootout(self) -> None:
        if not self.state().loaded:
            return
        result = self.executor.run(self.bootout_argv())
        if not result.ok:
            # a job that disappeared between print and bootout is success
            try:
                missing = parse_print(
                    (result.stdout or "") + (result.stderr or ""),
                    label=self.label, returncode=result.returncode,
                    domain=self.domain,
                )
            except FailClosed:
                missing = None
            if missing is not None and not missing.loaded:
                return
            raise FailClosed(
                "launchctl bootout failed (reason=internal)"
            )

    def kickstart(self) -> None:
        result = self.executor.run(self.kickstart_argv())
        if not result.ok:
            raise FailClosed(
                "launchctl kickstart failed (reason=internal)"
            )

    def enable(self) -> None:
        """Remove the persistent disable override before an explicit start."""
        result = self.executor.run(self.enable_argv())
        if not result.ok:
            raise FailClosed(
                "launchctl enable failed (reason=internal)"
            )

    def disable(self) -> None:
        """Persistently disable the label: it will not load at the next boot.

        An already-loaded job keeps running (``disable`` only affects future
        loads), so a successful start can disable immediately and still be
        restarted by ``KeepAlive`` if it crashes in this boot session.
        """
        result = self.executor.run(self.disable_argv())
        if not result.ok:
            raise FailClosed(
                "launchctl disable failed (reason=internal)"
            )

    def wait_running(self, *, attempts: int | None = None) -> bool:
        for _ in range(attempts or self.attempts):
            if self.state().running:
                return True
            self.sleeper(self.interval)
        return False

    def wait_stopped(self, *, attempts: int | None = None) -> bool:
        for _ in range(attempts or self.attempts):
            if not self.state().running:
                return True
            self.sleeper(self.interval)
        return False


__all__ = [
    "ALLOWED_LABELS",
    "DOMAIN",
    "Launchd",
    "LaunchdState",
    "WAIT_ATTEMPTS",
    "WAIT_INTERVAL",
    "parse_disabled",
    "parse_print",
    "validate_label",
]
