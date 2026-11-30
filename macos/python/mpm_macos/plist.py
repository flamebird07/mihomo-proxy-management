"""LaunchDaemon plist rendering and static audit.

Rendering goes through :mod:`plistlib` (the template is only a readable
skeleton), so the emitted document is always a valid property list.  The audit
is the security boundary: it refuses a plist that could leak a secret, run a
shell, add ``caffeinate`` or lose the crash-restart semantics.

Two labels exist, with deliberately different rules:

``com.mihomo-proxy-management.core`` (the mihomo runner)
  ``KeepAlive = {SuccessfulExit: false}``, ``RunAtLoad``, ``ThrottleInterval``
  5.  Boot behaviour is controlled by ``launchctl disable`` - see below.

``com.mihomo-proxy-management.boot-switch`` (the boot entry)
  ``RunAtLoad`` and **no** ``KeepAlive``: it runs once and exits.  A restart
  policy here would re-run a failing switch every few seconds and flap the
  network, so ``KeepAlive`` (in any form, ``SuccessfulExit: false`` included)
  is rejected.

``com.mihomo-proxy-management.feishu-sync`` (the Feishu speedtest sync)
  ``StartInterval``-driven, **no** ``RunAtLoad`` and **no** ``KeepAlive``:
  the first tick fires one interval after the job is loaded (never during
  install/bootstrap), and a failing tick is retried by the next interval, not
  by a restart policy piling runs on top of each other.  ``StartInterval``
  must be an integer of at least 300 seconds.

``com.mihomo-proxy-management.snapshot`` (the read-only diagnostics snapshot)
  Same interval rules as the Feishu sync, but a shorter floor (30 s) because
  the snapshot only reads loopback controller endpoints and ordinary users
  expect a reasonably fresh ``status``.  No ``RunAtLoad``/``KeepAlive``.

``WorkingDirectory`` and the runner's ``-d`` argument are mihomo's **home**
(``Layout.support``), not this project's ``state/`` directory: the provider
file and the geo databases live below the home, and mihomo rejects a provider
path outside it.

KeepAlive semantics (launchd.plist(5)):

* ``KeepAlive = {SuccessfulExit: false}`` restarts the job when it exits with a
  non-zero status or is killed by a signal, and leaves it stopped after a clean
  ``exit 0``;
* ``launchctl bootout`` removes the job entirely, so an explicit ``stop`` is
  never raced by the restart policy;
* ``KeepAlive{SuccessfulExit: false}`` implies ``RunAtLoad``, so a plist alone
  cannot keep the job off at boot.  "Do not auto-start at boot" is enforced by
  the persistent launchd override ``launchctl disable system/<label>`` (see
  ``lifecycle.install`` / ``lifecycle.start``), not by ``RunAtLoad``.
"""

from __future__ import annotations

import plistlib
import posixpath
from typing import Any
from xml.sax.saxutils import escape

from mpm_common.errors import FailClosed

from .context import BINARY_ENV
from .paths import BOOT_LABEL, FEISHU_SYNC_LABEL, LABEL, NODE_PIPELINE_LABEL, SNAPSHOT_LABEL

PLACEHOLDERS = (
    "__LABEL__",
    "__PYTHON__",
    "__PACKAGE_DIR__",
    "__MIHOMO_HOME__",
    "__CONFIG__",
    "__BINARY__",
    "__RUN_DIR__",
    "__LOG_OUT__",
    "__LOG_ERR__",
    "__SYNC_INTERVAL__",
)

FORBIDDEN_TOKENS = ("caffeinate", "://", "secret", "token", "password")

SHELL_NAMES = {"sh", "bash", "zsh", "dash", "/bin/sh", "/bin/bash", "/bin/zsh", "-c"}

PYTHON_SUFFIXES = ("python3", "python3.11", "python3.12", "python3.13")

#: Labels this project may render and audit.
ALLOWED_LABELS = (LABEL, BOOT_LABEL, FEISHU_SYNC_LABEL, NODE_PIPELINE_LABEL, SNAPSHOT_LABEL)


def _values(
    *,
    label: str,
    python: str,
    package_dir: str,
    home_dir: str,
    config: str,
    binary: str,
    run_dir: str,
    log_out: str,
    log_err: str,
    sync_interval: str = "600",
) -> dict[str, str]:
    return {
        "__LABEL__": label,
        "__PYTHON__": python,
        "__PACKAGE_DIR__": package_dir,
        "__MIHOMO_HOME__": home_dir,
        "__CONFIG__": config,
        "__BINARY__": binary,
        "__RUN_DIR__": run_dir,
        "__LOG_OUT__": log_out,
        "__LOG_ERR__": log_err,
        "__SYNC_INTERVAL__": str(sync_interval),
    }


def render(
    template_text: str,
    *,
    label: str = LABEL,
    python: str,
    package_dir: str,
    home_dir: str,
    config: str,
    binary: str,
    run_dir: str,
    log_out: str,
    log_err: str,
    sync_interval: str = "600",
) -> str:
    """Fill the template, validate it with plistlib and re-serialise it."""
    if label not in ALLOWED_LABELS:
        raise FailClosed(f"refusing to render a foreign launchd label: {label}")
    values = _values(
        label=label,
        python=python,
        package_dir=package_dir,
        home_dir=home_dir,
        config=config,
        binary=binary,
        run_dir=run_dir,
        log_out=log_out,
        log_err=log_err,
        sync_interval=sync_interval,
    )
    text = template_text
    for name, value in values.items():
        text = text.replace(name, escape(value))
    leftover = [name for name in PLACEHOLDERS if name in text]
    if leftover:
        raise FailClosed("unresolved plist placeholders: " + ", ".join(leftover))
    try:
        document = plistlib.loads(text.encode("utf-8"))
    except Exception as exc:
        raise FailClosed(f"rendered plist is not valid: {type(exc).__name__}") from exc
    if not isinstance(document, dict):
        raise FailClosed("rendered plist root is not a dictionary")
    audit(document, label=label, home_dir=home_dir)
    _scan_values(document)
    return plistlib.dumps(document, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def render_from_file(template_path: str, **kwargs: Any) -> str:
    with open(template_path, "r", encoding="utf-8") as handle:
        return render(handle.read(), **kwargs)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FailClosed(f"plist audit failed: {message}")


def _is_target_absolute(value: Any) -> bool:
    """Absolute *as a macOS path*, independent of the host that runs the audit.

    The rendered document is always a Darwin plist, so the judgement must use
    POSIX semantics: on Windows ``os.path.isabs("C:\\...")`` would be true for
    a path macOS cannot use, and false for nothing else.
    """
    return isinstance(value, str) and bool(value) and posixpath.isabs(value)


def audit(document: Any, *, label: str = LABEL, home_dir: str | None = None) -> dict[str, Any]:
    """Static audit of a parsed LaunchDaemon document."""
    _require(label in ALLOWED_LABELS, f"label {label} is not ours")
    _require(isinstance(document, dict), "root is not a dictionary")
    _require(document.get("Label") == label, "Label must be the project label")
    if label == BOOT_LABEL:
        return _audit_boot(document, label=label)
    if label in (FEISHU_SYNC_LABEL, NODE_PIPELINE_LABEL, SNAPSHOT_LABEL):
        return _audit_interval_job(document, label=label)
    return _audit_core(document, label=label, home_dir=home_dir)


def _audit_program_arguments(document: Any) -> list[str]:
    """Shared rules: an argv list, never a shell, no secret, a Python ``-m``."""
    arguments = document.get("ProgramArguments")
    _require(isinstance(arguments, list) and bool(arguments), "ProgramArguments missing")
    _require(
        all(isinstance(item, str) and item for item in arguments),
        "ProgramArguments must be a list of non-empty strings",
    )
    joined = " ".join(arguments)
    for token in FORBIDDEN_TOKENS:
        _require(token not in joined.lower(), f"ProgramArguments must not contain '{token}'")
    _require(
        not any(item in SHELL_NAMES for item in arguments),
        "ProgramArguments must not invoke a shell",
    )
    _require(
        any(item.endswith(PYTHON_SUFFIXES) for item in arguments[:1]),
        "ProgramArguments[0] must be a Python interpreter",
    )
    _require("-m" in arguments, "ProgramArguments must start the package with -m")
    return list(arguments)


def _audit_paths_and_environment(document: Any) -> str:
    """Shared rules: absolute target paths, no secret in the environment."""
    working = document.get("WorkingDirectory")
    _require(_is_target_absolute(working), "WorkingDirectory must be absolute")
    for key in ("StandardOutPath", "StandardErrorPath"):
        value = document.get(key)
        _require(_is_target_absolute(value), f"{key} must be an absolute path")

    environment = document.get("EnvironmentVariables", {})
    _require(isinstance(environment, dict), "EnvironmentVariables must be a dictionary")
    _require(
        not any("secret" in str(key).lower() for key in environment),
        "EnvironmentVariables must not carry a secret",
    )
    binary_env = environment.get(BINARY_ENV)
    if binary_env is not None:
        _require(
            _is_target_absolute(binary_env),
            f"{BINARY_ENV} must be the absolute installed mihomo path",
        )
    return str(working)


def _audit_core(document: Any, *, label: str, home_dir: str | None) -> dict[str, Any]:
    # ``KeepAlive{SuccessfulExit: false}`` implies RunAtLoad, so RunAtLoad alone
    # cannot prevent a boot start.  The plist keeps ``RunAtLoad: true`` for the
    # crash-restart semantics; boot behaviour is controlled by the persistent
    # ``launchctl disable`` override (see the module docstring).
    _require(
        isinstance(document.get("RunAtLoad"), bool),
        "RunAtLoad must be a boolean",
    )
    _require(
        document.get("KeepAlive") == {"SuccessfulExit": False},
        "KeepAlive must be {SuccessfulExit: false} (crash-only restart)",
    )
    _require(document.get("ThrottleInterval") == 5, "ThrottleInterval must be 5")
    _require(
        document.get("ProcessType") == "Interactive",
        "ProcessType must be Interactive",
    )

    arguments = _audit_program_arguments(document)
    _require("mpm_macos.runner" in arguments, "ProgramArguments must point at mpm_macos.runner")

    # Verification and start must use one file: the injected environment path
    # may not diverge from the ``--binary`` argument the runner executes.
    environment = document.get("EnvironmentVariables", {})
    binary_env = environment.get(BINARY_ENV) if isinstance(environment, dict) else None
    if binary_env is not None and "--binary" in arguments:
        _require(
            arguments[arguments.index("--binary") + 1] == binary_env,
            f"{BINARY_ENV} must equal the runner's --binary path",
        )

    working = _audit_paths_and_environment(document)
    if home_dir is not None:
        _require(working == home_dir, "WorkingDirectory must be the mihomo home directory")

    return {
        "label": document["Label"],
        "keep_alive": dict(document["KeepAlive"]),
        "throttle_interval": document["ThrottleInterval"],
        "program_arguments": arguments,
        "working_directory": working,
    }


def _audit_boot(document: Any, *, label: str) -> dict[str, Any]:
    """The boot entry runs exactly once: no restart policy of any kind.

    ``KeepAlive`` - and especially ``{SuccessfulExit: false}`` - would make
    launchd re-run a failing switch every ``ThrottleInterval`` seconds, which
    is a network flap at every boot.  The key must be absent or ``false``.
    """
    _require(
        document.get("RunAtLoad") is True,
        "RunAtLoad must be true (the boot entry runs once at load)",
    )
    keep_alive = document.get("KeepAlive")
    _require(
        keep_alive is None or keep_alive is False,
        "the boot entry must not restart (KeepAlive absent or false)",
    )
    _require(
        document.get("ProcessType") == "Interactive",
        "ProcessType must be Interactive",
    )

    arguments = _audit_program_arguments(document)
    _require(
        "mpm_macos.boot" in arguments,
        "ProgramArguments must point at mpm_macos.boot",
    )

    working = _audit_paths_and_environment(document)

    return {
        "label": document["Label"],
        "keep_alive": keep_alive if keep_alive is not None else False,
        "program_arguments": arguments,
        "working_directory": working,
    }


#: The ``python -m`` entry each interval job must run (label -> module).
_INTERVAL_JOB_ENTRIES = {
    FEISHU_SYNC_LABEL: "mpm_macos.feishu_sync",
    NODE_PIPELINE_LABEL: "mpm_macos.node_pipeline",
    SNAPSHOT_LABEL: "mpm_macos.snapshot_job",
}

#: Minimum ``StartInterval`` per interval job.  The Feishu sync and the node
#: pipeline hammer subscription/Feishu APIs and probe nodes, so they keep the
#: 300 s floor; the snapshot only reads loopback endpoints and may be fresher.
_INTERVAL_JOB_FLOORS = {
    FEISHU_SYNC_LABEL: 300,
    NODE_PIPELINE_LABEL: 300,
    SNAPSHOT_LABEL: 30,
}


def _audit_interval_job(document: Any, *, label: str) -> dict[str, Any]:
    """An interval-driven job (feishu sync / node pipeline): no boot run, no
    restart policy.

    ``RunAtLoad`` would run the job right at install/bootstrap (before the
    core may even exist) and ``KeepAlive`` would retry a failing tick every
    ``ThrottleInterval`` seconds on top of the interval schedule - both are
    rejected.  ``StartInterval`` must be an integer of at least 300 s: the
    scripts' own file locks prevent same-table write races, but a floor keeps
    the schedule from hammering the subscription and the Feishu API.
    """
    run_at_load = document.get("RunAtLoad")
    _require(
        run_at_load is None or run_at_load is False,
        "the sync job must not run at load (RunAtLoad absent or false)",
    )
    keep_alive = document.get("KeepAlive")
    _require(
        keep_alive is None or keep_alive is False,
        "the sync job must not restart (KeepAlive absent or false)",
    )
    interval = document.get("StartInterval")
    floor = _INTERVAL_JOB_FLOORS[label]
    _require(
        isinstance(interval, int) and not isinstance(interval, bool) and interval >= floor,
        f"StartInterval must be an integer >= {floor}",
    )
    _require(
        document.get("ProcessType") == "Background",
        "ProcessType must be Background",
    )

    arguments = _audit_program_arguments(document)
    _require(
        _INTERVAL_JOB_ENTRIES[label] in arguments,
        f"ProgramArguments must point at {_INTERVAL_JOB_ENTRIES[label]}",
    )

    working = _audit_paths_and_environment(document)

    return {
        "label": document["Label"],
        "start_interval": interval,
        "keep_alive": keep_alive if keep_alive is not None else False,
        "program_arguments": arguments,
        "working_directory": working,
    }


def _scan_values(value: Any, *, path: str = "") -> None:
    """Every string in the document is checked; the XML DTD is not."""
    if isinstance(value, dict):
        for key, item in value.items():
            _scan_values(item, path=f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _scan_values(item, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        lowered = value.lower()
        for token in FORBIDDEN_TOKENS:
            _require(token not in lowered, f"{path or 'value'} must not contain '{token}'")


def audit_text(text: str, *, label: str = LABEL, home_dir: str | None = None) -> dict[str, Any]:
    """Audit the serialised plist (values are scanned, the XML DTD is not)."""
    try:
        document = plistlib.loads(text.encode("utf-8"))
    except Exception as exc:
        raise FailClosed(f"plist is not valid: {type(exc).__name__}") from exc
    result = audit(document, label=label, home_dir=home_dir)
    _scan_values(document)
    return result


__all__ = [
    "ALLOWED_LABELS",
    "FORBIDDEN_TOKENS",
    "PLACEHOLDERS",
    "audit",
    "audit_text",
    "render",
    "render_from_file",
]
