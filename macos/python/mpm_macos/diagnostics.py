"""Read-only diagnostics snapshot: collected by root, consumed without root.

The root ``com.mihomo-proxy-management.snapshot`` LaunchDaemon calls read-only
loopback controller endpoints (``/version``, ``/proxies``, ``/providers``) and
writes a small JSON document under a ``root:wheel 0755`` directory.  Ordinary
users then run ``status`` / ``health`` / ``groups`` without ``sudo``: those
commands read this snapshot only and never open the 0600 secret file, never
call the controller and never trigger a liveness probe.

The document is a strict whitelist.  It contains policy group names, an
anonymous ``member-N`` identifier for the current selection, alive counts,
per-endpoint health codes, a rule *summary* (counts by type, no payload) and
a collection timestamp plus reason codes.  It never contains raw controller
responses, node names, rule payloads, subscription URLs, controller secrets or
exception text - the writer derives every field instead of copying anything.

Reading is fail closed: :func:`read_snapshot` accepts only a regular,
non-symlinked file owned by ``uid 0`` with mode ``0644``, no larger than
:data:`SNAPSHOT_MAX_BYTES`, of the current schema version and not older than
the freshness budget.  Ownership is an explicit parameter only so host-free
tests can use their own uid; the default is 0 and production never overrides
it.
"""

from __future__ import annotations

import datetime
import errno
import json
import os
import re
import stat
import time
from decimal import Decimal
from typing import Any

from mpm_common import policy
from mpm_common.atomicio import (
    ensure_dir_beneath,
    read_regular_beneath,
    read_text_strict,
    write_atomic_beneath,
)
from mpm_common.controller_health import ControllerError
from mpm_common.errors import FailClosed

from . import config as config_mod
from .paths import Layout

SNAPSHOT_SCHEMA = "mpm.diagnostics"
#: Version 2 adds ``probed_age``: an alive verdict without recent probe
#: timestamps is not evidence and must not be published as healthy.
SNAPSHOT_VERSION = 2
SNAPSHOT_UID = 0
SNAPSHOT_MODE = 0o644
SNAPSHOT_MAX_BYTES = 256 * 1024
#: Reject a timestamp this far in the future (clock skew between the root job
#: and the reader is normal; a far-future stamp is tampering).
SNAPSHOT_FUTURE_SKEW = 60
#: An ``alive: true`` group is only evidence when its newest probe is no older
#: than this (the slowest production group cycle is 300 s + settle).
LIVENESS_MAX_AGE = 900

#: Policy group names the snapshot may describe.  A name outside this tuple is
#: rejected by both the writer and the reader, so a tampered/unknown group can
#: never reach a diagnostic output.
SNAPSHOT_GROUPS: tuple[str, ...] = (
    "PROXY",
    "AUTO-FOREIGN",
    "US-FAST",
    "CURSOR",
    "CURSOR-AGENTN",
    "CURSOR-API5",
    config_mod.CURSOR_AUTH_GROUP,
    "CURSOR-WEB",
    "CURSOR-WEB-US",
    "CURSOR-WEB-JP",
    "CURSOR-WEB-OTHER",
    "CODEBUDDY",
    "CODEBUDDY-HK",
    "CODEBUDDY-TW",
    "CODEBUDDY-SG",
    "CODEBUDDY-JP",
    "GPT",
    "GPT-US",
    "GPT-SG",
    "GPT-JP",
    "GROKBOT",
    "GROKBOT-US",
    "GROKBOT-SG",
    "GROKBOT-JP",
    "GROKBOT-DESKTOP",
    "GROKBOT-ORIGIN",
    "GROKBOT-API",
    "VIETNAM",
    "GLOBAL",
)

PROVIDER_NAMES: tuple[str, ...] = (
    "node-valid",
    "subscription",
    "source1-local",
    config_mod.CURSOR_AGENTN_VALID_PROVIDER,
    *config_mod.cursor_provider_names(),
    *config_mod.cursor_web_provider_names(),
)

GROUP_TYPES = frozenset(
    {"fallback", "select", "url-test", "load-balance", "relay", "direct", "reject", "compatible"}
)

REASON_OK = "ok"
REASON_STATE_UNREADABLE = "state_unreadable"
REASON_CONFIG_UNREADABLE = "config_unreadable"
REASON_PROVIDER_UNREADABLE = "provider_unreadable"
REASON_PROVIDER_EMPTY = "provider_empty"
REASON_SECRET_UNREADABLE = "secret_unreadable"
REASON_CONTROLLER_UNREACHABLE = "controller_unreachable"
REASON_REQUIRED_GROUP_DOWN = "required_group_down"
REASON_LIVENESS_MISSING = "liveness_missing"
REASON_INTERNAL = "internal"

REASON_CODES = frozenset(
    {
        REASON_OK,
        REASON_STATE_UNREADABLE,
        REASON_CONFIG_UNREADABLE,
        REASON_PROVIDER_UNREADABLE,
        REASON_PROVIDER_EMPTY,
        REASON_SECRET_UNREADABLE,
        REASON_CONTROLLER_UNREACHABLE,
        REASON_REQUIRED_GROUP_DOWN,
        REASON_LIVENESS_MISSING,
        REASON_INTERNAL,
    }
)

REASON_MESSAGES = {
    REASON_STATE_UNREADABLE: "deployment state unreadable",
    REASON_CONFIG_UNREADABLE: "rendered config unreadable",
    REASON_PROVIDER_UNREADABLE: "provider file unreadable",
    REASON_PROVIDER_EMPTY: "provider file has no nodes",
    REASON_SECRET_UNREADABLE: "controller secret not readable by the snapshot job",
    REASON_CONTROLLER_UNREACHABLE: "loopback controller unreachable",
    REASON_REQUIRED_GROUP_DOWN: "a required routing group has no live node",
    REASON_LIVENESS_MISSING: "a required routing group has no liveness evidence",
    REASON_INTERNAL: "snapshot collector failed",
}

_ENDPOINT_STATES = frozenset({"ok", "empty", "unreachable"})
_VERSION_RE = re.compile(r"^(?:0|[1-9]\d{0,3})\.(?:0|[1-9]\d{0,3})\.(?:0|[1-9]\d{0,3})$")
_MEMBER_RE = re.compile(r"^member-\d{1,4}$")
#: Mihomo rule heads the summary may contain.  A free-form ``[A-Z0-9-]{1,24}``
#: head let an attacker smuggle arbitrary text into ``rules.by_type``.
RULE_TYPES = frozenset(
    {
        "AND",
        "DOMAIN",
        "DOMAIN-KEYWORD",
        "DOMAIN-REGEX",
        "DOMAIN-SUFFIX",
        "DST-PORT",
        "GEOSITE",
        "GEOIP",
        "IN-NAME",
        "IN-PORT",
        "IN-TYPE",
        "IN-USER",
        "IP-ASN",
        "IP-CIDR",
        "IP-CIDR6",
        "IP-SUFFIX",
        "MATCH",
        "NETWORK",
        "NOT",
        "OR",
        "PROCESS-NAME",
        "PROCESS-PATH",
        "PROCESS-NAME-REGEX",
        "PROCESS-PATH-REGEX",
        "RULE-SET",
        "SCRIPT",
        "SRC-GEOIP",
        "SRC-IP-ASN",
        "SRC-IP-CIDR",
        "SRC-IP-SUFFIX",
        "SRC-PORT",
        "SUB-RULE",
        "UID",
    }
)
_MAX_COUNT = 1_000_000

_TOP_KEYS = frozenset(
    {
        "schema",
        "version",
        "collected_at",
        "reason",
        "mode",
        "health",
        "controller",
        "endpoint_health",
        "providers",
        "groups",
        "rules",
    }
)
_HEALTH_KEYS = frozenset({"state", "reasons"})
_CONTROLLER_KEYS = frozenset({"reachable", "version"})
_ENDPOINT_KEYS = frozenset({"controller", "providers"})
_PROVIDER_KEYS = frozenset({"name", "total", "alive"})
_GROUP_KEYS = frozenset({"name", "type", "matched", "now", "alive", "probed_age"})
_RULES_KEYS = frozenset({"total", "direct", "by_type"})


def freshness_limit(environ: dict[str, str] | None = None) -> int:
    """Seconds a snapshot stays trustworthy; ``MPM_SNAPSHOT_MAX_AGE_SECONDS``."""
    env = os.environ if environ is None else environ
    raw = (env.get("MPM_SNAPSHOT_MAX_AGE_SECONDS") or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return max(60, min(86400, value))
    # Three missed one-minute ticks, but never under three minutes.
    from .snapshot_job import snapshot_interval_seconds

    return max(180, snapshot_interval_seconds(environ) * 3)


# ---- writer ---------------------------------------------------------------


def collect_snapshot(ctx: Any, *, now: float | None = None) -> dict[str, Any]:
    """Build the whitelisted snapshot document from the live host (root only).

    Every failure degrades to a reason code: the snapshot job still publishes a
    document so a non-root reader can see *why* diagnostics are limited.  Raw
    exception text and controller payloads never reach the document.
    """
    layout: Layout = ctx.layout
    reasons: list[str] = []
    mode: str | None = None
    specs: list[dict[str, Any]] = []
    names: list[str] = []
    rules = {"total": 0, "direct": 0, "by_type": {}}

    from .lifecycle import DeploymentState, load_state

    try:
        state = load_state(layout) or DeploymentState()
        mode = state.mode or None
    except Exception:  # noqa: BLE001 - reported as a reason code
        reasons.append(REASON_STATE_UNREADABLE)

    try:
        config_text = read_text_strict(layout.config)
        specs = config_mod.group_specs(config_text)
        rules = _rule_summary(config_text)
    except Exception:  # noqa: BLE001 - reported as a reason code
        reasons.append(REASON_CONFIG_UNREADABLE)

    try:
        names = config_mod.provider_node_names(read_text_strict(layout.provider_file))
        if not names:
            reasons.append(REASON_PROVIDER_EMPTY)
    except FailClosed:
        # ``read_text_strict`` wraps both missing and unreadable files; a
        # missing provider is a normal pre-install state.
        reasons.append(
            REASON_PROVIDER_EMPTY
            if not os.path.exists(layout.provider_file)
            else REASON_PROVIDER_UNREADABLE
        )
    except Exception:  # noqa: BLE001 - reported as a reason code
        reasons.append(REASON_PROVIDER_UNREADABLE)

    controller = {"reachable": False, "version": None}
    proxies: dict[str, Any] = {}
    provider_nodes: dict[Any, dict[str, Any]] = {}
    provider_rows: list[dict[str, Any]] = []
    endpoint_states: dict[str, str] = {}
    try:
        secrets = ctx.secrets()
    except FailClosed:
        reasons.append(REASON_SECRET_UNREADABLE)
    else:
        try:
            client = ctx.controller(secrets.controller_secret)
            version = client.version().get("version")
            controller["version"] = _safe_version(version)
            payload = client.proxies()
            table = payload.get("proxies") if isinstance(payload, dict) else None
            if isinstance(table, dict):
                proxies = {str(name): item for name, item in table.items() if isinstance(item, dict)}
            provider_payload = client.providers()
            provider_table = provider_payload.get("providers", {}) if isinstance(provider_payload, dict) else {}
            if isinstance(provider_table, dict):
                provider_nodes = {}
                for provider_name, provider in provider_table.items():
                    if not isinstance(provider, dict):
                        continue
                    for node in provider.get("proxies", []) or []:
                        if isinstance(node, dict) and isinstance(node.get("name"), str):
                            # Keep identity provider-scoped. A naked node name
                            # can occur in multiple providers with conflicting
                            # health histories.
                            provider_nodes[(str(provider_name), node["name"])] = node
            provider_rows, endpoint_states = _provider_summary(client, proxies, payload=provider_payload)
            controller["reachable"] = True
        except (ControllerError, FailClosed, OSError, ValueError):
            controller["reachable"] = False
            provider_rows = []
            endpoint_states = {}
            reasons.append(REASON_CONTROLLER_UNREACHABLE)
        except Exception:  # noqa: BLE001 - never echo the exception body
            controller["reachable"] = False
            provider_rows = []
            endpoint_states = {}
            reasons.append(REASON_CONTROLLER_UNREACHABLE)

    groups = _group_rows(specs, names, proxies, now=now if now is not None else time.time(), provider_nodes=provider_nodes)

    from .lifecycle import REQUIRED_HEALTHY_GROUPS

    # A missing ``alive`` is *not* evidence of health.  Only an explicit
    # ``alive: true`` from the controller lets a required group count as up;
    # a missing row/flag degrades the snapshot instead of reporting OK.
    rows = {row["name"]: row for row in groups}
    for group_name in REQUIRED_HEALTHY_GROUPS:
        row = rows.get(group_name)
        if row is None or row["alive"] is None:
            reasons.append(REASON_LIVENESS_MISSING)
        elif row["alive"] is False:
            reasons.append(REASON_REQUIRED_GROUP_DOWN)
    if controller["reachable"] and not any(row["alive"] > 0 for row in provider_rows):
        reasons.append(REASON_PROVIDER_EMPTY)
    health_reasons = sorted({reason for reason in reasons if reason in REASON_CODES})
    health_state = "DEGRADED" if health_reasons else "OK"
    stamp = int(now if now is not None else time.time())
    document = {
        "schema": SNAPSHOT_SCHEMA,
        "version": SNAPSHOT_VERSION,
        "collected_at": stamp,
        "reason": health_reasons[0] if health_reasons else REASON_OK,
        "mode": mode,
        "health": {"state": health_state, "reasons": health_reasons},
        "controller": controller,
        "endpoint_health": {
            "controller": "ok" if controller["reachable"] else "unreachable",
            "providers": endpoint_states,
        },
        "providers": provider_rows,
        "groups": groups,
        "rules": rules,
    }
    validate_document(document)
    return document


def _safe_version(value: Any) -> str | None:
    text = str(value or "").strip()
    if text.startswith("v"):
        text = text[1:]
    return text if _VERSION_RE.fullmatch(text) else None


def _provider_summary(client: Any, proxies: dict[str, Any], *, payload: Any = None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if payload is None:
        payload = client.providers()
    entries = payload.get("providers") if isinstance(payload, dict) else {}
    entries = entries if isinstance(entries, dict) else {}
    rows: list[dict[str, Any]] = []
    states: dict[str, str] = {}
    for name in PROVIDER_NAMES:
        info = entries.get(name)
        if not isinstance(info, dict):
            continue
        nodes = info.get("all") or info.get("vehicle") or info.get("proxies") or []
        total = 0
        alive = 0
        for item in nodes if isinstance(nodes, list) else []:
            node_name = str(item.get("name") or "") if isinstance(item, dict) else str(item)
            if not node_name:
                continue
            total += 1
            flag = item.get("alive") if isinstance(item, dict) else None
            if flag is None:
                entry = proxies.get(node_name)
                flag = entry.get("alive") if isinstance(entry, dict) else None
            if _strict_bool(flag) is True:
                alive += 1
        rows.append({"name": name, "total": min(total, _MAX_COUNT), "alive": min(alive, total)})
        states[name] = "ok" if alive else "empty"
    return rows, states


def _strict_bool(value: Any) -> bool | None:
    """A JSON ``true``/``false`` only; ``"false"``/``1``/absent mean "unknown"."""
    return value if isinstance(value, bool) else None


def _probe_stamp(value: Any, *, now: float, endpoint: str | None = None) -> float | None:
    """Newest *successful, non-future* probe time in a history list (epoch s).

    Only a history entry with a positive ``delay`` is a real measurement: a
    ``delay: 0`` entry is a failed probe, and a timestamp in the future (clock
    skew or a forged snapshot) is not current evidence.  Neither counts.
    """
    if not isinstance(value, list):
        return None
    newest: int | None = None
    newest_result: int | None = None
    for entry in value:
        if not isinstance(entry, dict):
            continue
        if endpoint is not None and entry.get("url") not in (None, endpoint):
            continue
        raw = entry.get("time")
        if not isinstance(raw, str):
            continue
        try:
            frac = re.search(r"\.(\d+)(?:Z|[+-]\d\d:\d\d)$", raw)
            fraction = ((frac.group(1) + "000000000")[:9] if frac else "000000000")
            normalized = re.sub(r"\.(\d+)(?=Z|[+-]\d\d:\d\d$)", "", raw)
            moment = datetime.datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError:
            continue
        stamp = int(moment.timestamp()) * 1_000_000_000 + int(fraction)
        if stamp > _epoch_ns(now):
            continue
        if newest is None or stamp > newest:
            newest = stamp
            delay = entry.get("delay")
            newest_result = stamp if isinstance(delay, int) and not isinstance(delay, bool) and delay > 0 else None
    return newest_result


def _epoch_ns(value: float) -> int:
    """Convert the caller's decimal epoch value without binary-float rounding."""
    return int(Decimal(str(value)) * Decimal(1_000_000_000))


def _row_probe_stamp(item: dict[str, Any], *, now: float, endpoint: str | None = None) -> float | None:
    """Newest successful, non-future probe published on an entry (all urls)."""
    stamps = [
        _probe_stamp(item.get("history"), now=now, endpoint=endpoint)
        if endpoint is None else None
    ]
    extra = item.get("extra")
    if isinstance(extra, dict):
        for url, option in extra.items():
            if isinstance(option, dict):
                if endpoint is None or url == endpoint:
                    stamps.append(_probe_stamp(option.get("history"), now=now))
    found = [stamp for stamp in stamps if stamp is not None]
    return max(found) if found else None


def _group_evidence(item: dict[str, Any], *, now: float, endpoint: str | None = None) -> float | None:
    """The group's *own* newest successful, non-future probe.

    A group can only be evidenced by the probe of the member/endpoint it is
    actually using.  Merging in other members' history let a just-failed active
    member look alive whenever any *other* member had probed recently - the
    exact false-OK the verdict must never produce.
    """
    if not endpoint:
        return None
    return _row_probe_stamp(item, now=now, endpoint=endpoint)


def _filtered_members(names: list[str], pattern: str) -> list[str]:
    parts = pattern.split("`")
    return [name for name in names if any(policy.matches(name, part) for part in parts)]


def _group_rows(
    specs: list[dict[str, Any]], names: list[str], proxies: dict[str, Any], *, now: float,
    provider_nodes: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    api_provider_response = provider_nodes is not None
    provider_nodes = provider_nodes or {}
    rows: list[dict[str, Any]] = []
    for spec in specs:
        name = spec.get("name")
        if name not in SNAPSHOT_GROUPS:
            continue
        matched: int | None = None
        members: list[str] = []
        if spec.get("uses_provider"):
            if spec.get("filter"):
                members = list(dict.fromkeys([*spec.get("proxies", []), *_filtered_members(names, spec["filter"])]))
                matched = len(members)
            else:
                members = list(dict.fromkeys([*spec.get("proxies", []), *names]))
                matched = len(members)
        else:
            members = [str(item) for item in spec.get("proxies", [])]
        row = {
            "name": name,
            "type": str(spec.get("type") or ""),
            "matched": matched,
            "now": None,
            "alive": None,
            "probed_age": None,
        }
        item = proxies.get(name)
        if isinstance(item, dict):
            api_all = item.get("all")
            if isinstance(api_all, list):
                members = list(dict.fromkeys([*spec.get("proxies", []), *[str(member) for member in api_all]]))
            selected = item.get("now")
            if isinstance(selected, str) and selected in members:
                row["now"] = f"member-{members.index(selected) + 1}"
            # The active group's own history is not evidence for its selected
            # provider member. Bind liveness to that member and this group's URL.
            endpoint = spec.get("url")
            uses = spec.get("use") or []
            if not endpoint:
                endpoints = [spec.get("url_by_provider", {}).get(p) for p in uses]
                endpoints = [url for url in endpoints if isinstance(url, str) and url]
                endpoint = endpoints[0] if endpoints and len(set(endpoints)) == 1 else None
            explicit_member = isinstance(selected, str) and selected in spec.get("proxies", [])
            if explicit_member:
                selected_item = proxies.get(selected)
            elif api_provider_response and isinstance(selected, str) and uses:
                candidates = [provider_nodes[(provider, selected)] for provider in uses
                              if (provider, selected) in provider_nodes]
                selected_item = candidates[0] if len(candidates) == 1 else None
                if not candidates:
                    selected_item = proxies.get(selected)
            else:
                selected_item = proxies.get(selected) if isinstance(selected, str) else None
            if selected_item is None and isinstance(selected, str) and len(uses) == 1:
                selected_item = provider_nodes.get((uses[0], selected))
                # Pure helper tests and older callers may supply an already
                # provider-filtered mapping. The live collector never does.
            if api_provider_response and item.get("testUrl") != endpoint and not (
                str(spec.get("type", "")).lower() == "select"
                and item.get("testUrl") in (None, "")
            ):
                endpoint = None
            member_confirmed = (
                not api_provider_response
                or isinstance(api_all, list) and isinstance(selected, str) and selected in api_all
            )
            stamp = (
                _group_evidence(selected_item, now=now, endpoint=endpoint)
                if member_confirmed and isinstance(selected_item, dict)
                and (selected in members or isinstance(api_all, list) and selected in api_all)
                else None
            )
            if stamp is not None and stamp <= _epoch_ns(now):
                # A future stamp is not current evidence; ``_probe_stamp``
                # already drops it, and the age is never clamped to 0.
                row["probed_age"] = now - stamp / 1_000_000_000
            # ``alive`` must be a real JSON boolean *and* be backed by a recent
            # probe.  A string "false", a bare 1, or an alive flag with no
            # history is not evidence and is published as unknown, which
            # degrades the health verdict instead of reporting OK.
            # The selected member's current URL history is the liveness source.
            # Mihomo's global alive flag can lag a URL-specific successful probe.
            if api_provider_response:
                alive = True if stamp is not None else None
                if isinstance(selected_item, dict) and _strict_bool(selected_item.get("alive")) is False and stamp is None:
                    alive = False
            else:
                alive = _strict_bool(item.get("alive"))
            if alive is True and (row["probed_age"] is None or row["probed_age"] > LIVENESS_MAX_AGE):
                alive = None
            row["alive"] = alive
        rows.append(row)
    return rows


def _rule_summary(text: str) -> dict[str, Any]:
    yaml = config_mod._yaml()
    document = yaml.safe_load(text)
    raw = document.get("rules") if isinstance(document, dict) else None
    by_type: dict[str, int] = {}
    direct = 0
    total = 0
    for rule in raw if isinstance(raw, list) else []:
        if not isinstance(rule, str) or not rule.strip():
            continue
        head = rule.split(",", 1)[0].strip().upper()
        if head not in RULE_TYPES:
            continue
        total += 1
        by_type[head] = by_type.get(head, 0) + 1
        if rule.rsplit(",", 1)[-1].strip().upper() == "DIRECT":
            direct += 1
    return {"total": total, "direct": direct, "by_type": dict(sorted(by_type.items()))}


def write_snapshot(layout: Layout, document: dict[str, Any], *, require_root_owner: bool = True) -> str:
    """Atomically publish ``document`` as the fixed 0644 snapshot file.

    Every filesystem operation is anchored at the trusted root: the directory
    chain is opened component by component with ``O_NOFOLLOW`` (and created
    with ``mkdirat``) and the file is replaced through the parent directory
    descriptor, so a symlink planted between the check and the write can never
    redirect this 0644 root file.  An existing directory is audited, never
    silently chmod-ed, and an existing special target (FIFO, device) is
    refused instead of being unlinked.
    """
    validate_document(document)
    anchor = layout.root
    directory = layout.diagnostics_dir
    if not os.path.lexists(directory):
        ensure_dir_beneath(anchor, directory, 0o755)
    payload = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    size = len(payload.encode("utf-8"))
    if size > SNAPSHOT_MAX_BYTES:
        raise FailClosed(f"diagnostics snapshot would exceed {SNAPSHOT_MAX_BYTES} bytes")
    # Ownership and mode are validated on the *same descriptor* that is about
    # to be installed (fstat of the temp file, after fchmod, before the atomic
    # replace).  A separate stat after the replace would leave a window in
    # which a swapped-in file could pass unnoticed.
    expected_uid = SNAPSHOT_UID if require_root_owner else None

    def _validate(info: os.stat_result) -> None:
        _check_snapshot_stat(info, expected_uid=expected_uid)

    def _validate_parent(info: os.stat_result) -> None:
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o022:
            raise FailClosed("diagnostics directory is writable by group/other or is unsafe")
        if require_root_owner and (info.st_uid != SNAPSHOT_UID or info.st_gid != SNAPSHOT_UID):
            raise FailClosed("diagnostics directory has an unexpected owner")

    write_atomic_beneath(
        anchor,
        layout.diagnostics_snapshot,
        payload,
        mode=SNAPSHOT_MODE,
        validate=_validate,
        validate_parent=_validate_parent,
    )
    return payload


def _check_directory(path: str, *, require_root_owner: bool) -> None:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise FailClosed(f"diagnostics directory missing: {path} ({_errno_name(exc)})") from exc
    if stat.S_ISLNK(info.st_mode):
        raise FailClosed(f"refusing symlinked diagnostics directory: {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise FailClosed(f"diagnostics path is not a directory: {path}")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise FailClosed(f"diagnostics directory is writable by group/other: {path}")
    if require_root_owner and (info.st_uid != SNAPSHOT_UID or info.st_gid != SNAPSHOT_UID):
        raise FailClosed(f"diagnostics directory must be owned by root:wheel: {path}")


# ---- reader ---------------------------------------------------------------


def read_snapshot(
    path: str,
    *,
    expected_uid: int = SNAPSHOT_UID,
    max_age_seconds: float = 900.0,
    now: float | None = None,
    max_bytes: int = SNAPSHOT_MAX_BYTES,
) -> dict[str, Any]:
    """Read and strictly validate the diagnostics snapshot.

    ``expected_uid`` and ``max_age_seconds`` exist so tests can state their own
    host facts; production calls the defaults (root-owned, fresh).  The parent
    chain is walked without following symlinks and the final file is opened
    with ``O_NOFOLLOW|O_NONBLOCK``, so neither a symlink swap nor a FIFO can
    redirect or block this read.
    """
    anchor = os.sep if os.path.isabs(path) else os.curdir

    def _validate(info: os.stat_result) -> None:
        _check_snapshot_stat(info, expected_uid=expected_uid)
        if info.st_size <= 0:
            raise FailClosed("diagnostics snapshot is empty")
        if info.st_size > max_bytes:
            raise FailClosed(f"diagnostics snapshot exceeds {max_bytes} bytes")

    try:
        raw = read_regular_beneath(anchor, path, max_bytes=max_bytes, validate=_validate)
    except FailClosed:
        raise
    except OSError as exc:
        raise FailClosed(f"diagnostics snapshot unavailable: {_errno_name(exc)}") from exc
    if len(raw) > max_bytes:
        raise FailClosed(f"diagnostics snapshot exceeds {max_bytes} bytes")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FailClosed("diagnostics snapshot is not valid UTF-8 JSON") from exc
    validate_document(document)
    _check_freshness(document, max_age_seconds=max_age_seconds, now=now)
    return document


def _check_snapshot_stat(info: os.stat_result, *, expected_uid: int | None) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise FailClosed("diagnostics snapshot is not a regular file")
    if expected_uid is not None and info.st_uid != expected_uid:
        raise FailClosed(
            f"diagnostics snapshot must be owned by uid {expected_uid} "
            f"(found uid {info.st_uid})"
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode != SNAPSHOT_MODE:
        raise FailClosed(f"diagnostics snapshot mode must be 0644 (found {mode:o})")


def _errno_name(exc: OSError) -> str:
    if getattr(exc, "errno", None) in (errno.ELOOP, errno.EMLINK):
        return "symlink"
    if getattr(exc, "errno", None) == errno.ENOENT:
        return "missing"
    if getattr(exc, "errno", None) == errno.EACCES:
        return "EACCES"
    return f"errno={getattr(exc, 'errno', '?')}"


def _check_freshness(document: dict[str, Any], *, max_age_seconds: float, now: float | None) -> None:
    stamp = document["collected_at"]
    current = time.time() if now is None else float(now)
    age = current - stamp
    if age < -SNAPSHOT_FUTURE_SKEW:
        raise FailClosed("diagnostics snapshot timestamp is in the future")
    if age > float(max_age_seconds):
        raise FailClosed(
            f"diagnostics snapshot is stale ({int(age)}s old, limit {int(max_age_seconds)}s); "
            "run `mihomo-proxy-management status` again after the next snapshot tick"
        )


# ---- schema ---------------------------------------------------------------


def validate_document(document: Any) -> None:
    """Reject anything outside the whitelisted schema (writer and reader share)."""
    _mapping(document, "snapshot")
    _keys(document, _TOP_KEYS, "snapshot")
    if document["schema"] != SNAPSHOT_SCHEMA:
        raise FailClosed("diagnostics snapshot has an unknown schema")
    _int(document["version"], "version", minimum=0, maximum=1000)
    if document["version"] != SNAPSHOT_VERSION:
        raise FailClosed(
            f"diagnostics snapshot schema version {document['version']} is not supported"
        )
    _int(document["collected_at"], "collected_at", minimum=0)
    _enum(document["reason"], REASON_CODES, "reason")
    if document["mode"] is not None:
        _enum(document["mode"], frozenset({"tun", "mixed"}), "mode")

    health = _mapping(document["health"], "health")
    _keys(health, _HEALTH_KEYS, "health")
    _enum(health["state"], frozenset({"OK", "DEGRADED", "FAILED"}), "health.state")
    _list(health["reasons"], "health.reasons")
    for index, reason in enumerate(health["reasons"]):
        _enum(reason, REASON_CODES, f"health.reasons[{index}]")

    controller = _mapping(document["controller"], "controller")
    _keys(controller, _CONTROLLER_KEYS, "controller")
    _bool(controller["reachable"], "controller.reachable")
    if controller["version"] is not None:
        _string(controller["version"], "controller.version", pattern=_VERSION_RE)

    endpoints = _mapping(document["endpoint_health"], "endpoint_health")
    _keys(endpoints, _ENDPOINT_KEYS, "endpoint_health")
    _enum(endpoints["controller"], frozenset({"ok", "unreachable"}), "endpoint_health.controller")
    providers_map = _mapping(endpoints["providers"], "endpoint_health.providers")
    for name, state in providers_map.items():
        if name not in PROVIDER_NAMES:
            raise FailClosed("diagnostics snapshot has an unknown provider")
        _enum(state, _ENDPOINT_STATES, "endpoint_health.providers")

    _list(document["providers"], "providers")
    for index, row in enumerate(document["providers"]):
        _mapping(row, f"providers[{index}]")
        _keys(row, _PROVIDER_KEYS, f"providers[{index}]")
        if row["name"] not in PROVIDER_NAMES:
            raise FailClosed("diagnostics snapshot has an unknown provider")
        _int(row["total"], f"providers[{index}].total", minimum=0, maximum=_MAX_COUNT)
        _int(row["alive"], f"providers[{index}].alive", minimum=0, maximum=row["total"])

    _list(document["groups"], "groups")
    seen: set[str] = set()
    for index, row in enumerate(document["groups"]):
        _mapping(row, f"groups[{index}]")
        _keys(row, _GROUP_KEYS, f"groups[{index}]")
        name = row["name"]
        if name not in SNAPSHOT_GROUPS:
            raise FailClosed("diagnostics snapshot has an unknown group")
        if name in seen:
            raise FailClosed("diagnostics snapshot repeats a group")
        seen.add(name)
        _enum(row["type"], GROUP_TYPES, f"groups[{index}].type")
        if row["matched"] is not None:
            _int(row["matched"], f"groups[{index}].matched", minimum=0, maximum=_MAX_COUNT)
        if row["now"] is not None:
            _string(row["now"], f"groups[{index}].now", pattern=_MEMBER_RE)
        if row["alive"] is not None:
            _bool(row["alive"], f"groups[{index}].alive")
        if row["probed_age"] is not None:
            age = row["probed_age"]
            if isinstance(age, bool) or not isinstance(age, (int, float)) or not 0 <= age <= _MAX_COUNT:
                raise FailClosed("diagnostics snapshot has an invalid probe age")

    rules = _mapping(document["rules"], "rules")
    _keys(rules, _RULES_KEYS, "rules")
    _int(rules["total"], "rules.total", minimum=0, maximum=_MAX_COUNT)
    _int(rules["direct"], "rules.direct", minimum=0, maximum=rules["total"])
    by_type = _mapping(rules["by_type"], "rules.by_type")
    for rule_type, count in by_type.items():
        if not isinstance(rule_type, str) or rule_type not in RULE_TYPES:
            raise FailClosed("diagnostics snapshot has an unknown rule type")
        _int(count, f"rules.by_type.{rule_type}", minimum=0, maximum=rules["total"])

    _cross_fields(document)


def _cross_fields(document: dict[str, Any]) -> None:
    """Reject documents whose verdict contradicts their own evidence."""
    health = document["health"]
    state = health["state"]
    reasons = list(health["reasons"])
    if reasons != sorted(set(reasons)):
        raise FailClosed("diagnostics snapshot health reasons are not sorted/unique")
    if reasons:
        if state == "OK":
            raise FailClosed("diagnostics snapshot cannot be OK with reasons")
        if document["reason"] != reasons[0]:
            raise FailClosed("diagnostics snapshot reason does not match health reasons")
    else:
        if state != "OK":
            raise FailClosed("diagnostics snapshot degraded without a reason")
        if document["reason"] != REASON_OK:
            raise FailClosed("diagnostics snapshot reason must be ok when healthy")

    controller = document["controller"]
    endpoints = document["endpoint_health"]
    if controller["reachable"]:
        if controller["version"] is None:
            raise FailClosed("diagnostics snapshot has no controller version")
        if endpoints["controller"] != "ok":
            raise FailClosed("diagnostics snapshot controller endpoints contradict reachable")
        if REASON_CONTROLLER_UNREACHABLE in reasons:
            raise FailClosed("diagnostics snapshot claims reachable and unreachable")
    else:
        if controller["version"] is not None:
            raise FailClosed("diagnostics snapshot has a version while unreachable")
        if endpoints["controller"] != "unreachable":
            raise FailClosed("diagnostics snapshot controller endpoints contradict unreachable")
        if REASON_CONTROLLER_UNREACHABLE not in reasons:
            raise FailClosed("diagnostics snapshot unreachable controller has no reason")

    from .lifecycle import REQUIRED_HEALTHY_GROUPS

    endpoint_providers = endpoints["providers"]
    rows_by_name = {row["name"]: row for row in document["providers"]}
    if set(endpoint_providers) != set(rows_by_name):
        raise FailClosed(
            "diagnostics snapshot endpoint states do not match the provider rows"
        )
    for provider_name, row in rows_by_name.items():
        state_for_provider = endpoint_providers[provider_name]
        if state_for_provider != "ok" and row["alive"] > 0:
            raise FailClosed("diagnostics snapshot hides an alive provider behind an empty endpoint")

    rows = {row["name"]: row for row in document["groups"]}
    for group_name in REQUIRED_HEALTHY_GROUPS:
        row = rows.get(group_name)
        alive = row["alive"] if row is not None else None
        if state == "OK":
            if alive is not True:
                raise FailClosed(
                    f"diagnostics snapshot is OK without liveness evidence for {group_name}"
                )
            if row["probed_age"] is None or row["probed_age"] > LIVENESS_MAX_AGE:
                raise FailClosed(
                    f"diagnostics snapshot is OK without recent probe evidence for {group_name}"
                )
        if alive is False and REASON_REQUIRED_GROUP_DOWN not in reasons:
            raise FailClosed("diagnostics snapshot hides a down required group")
        if alive is None and state != "OK" and REASON_LIVENESS_MISSING not in reasons:
            raise FailClosed("diagnostics snapshot hides missing liveness evidence")
        if alive is True and (row["probed_age"] is None or row["probed_age"] > LIVENESS_MAX_AGE):
            raise FailClosed("diagnostics snapshot claims a live group without probe evidence")

    if state == "OK":
        if not document["providers"]:
            raise FailClosed("diagnostics snapshot is OK without provider evidence")
        if not any(row["alive"] > 0 for row in document["providers"]):
            raise FailClosed("diagnostics snapshot is OK with an all-dead provider")


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FailClosed(f"diagnostics snapshot {where} must be an object")
    for key in value:
        if not isinstance(key, str) or not key or len(key) > 64:
            raise FailClosed(f"diagnostics snapshot {where} has an invalid key")
    return value


def _keys(value: dict[str, Any], expected: frozenset[str], where: str) -> None:
    actual = frozenset(value)
    if actual != expected:
        raise FailClosed(f"diagnostics snapshot {where} has unexpected fields")


def _list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise FailClosed(f"diagnostics snapshot {where} must be a list")
    if len(value) > 256:
        raise FailClosed(f"diagnostics snapshot {where} is too long")
    return value


def _int(value: Any, where: str, *, minimum: int, maximum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise FailClosed(f"diagnostics snapshot {where} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        raise FailClosed(f"diagnostics snapshot {where} is out of range")
    return value


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise FailClosed(f"diagnostics snapshot {where} must be a boolean")
    return value


def _string(value: Any, where: str, *, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise FailClosed(f"diagnostics snapshot {where} has an invalid value")
    return value


def _enum(value: Any, allowed: frozenset[str], where: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise FailClosed(f"diagnostics snapshot {where} has an invalid value")
    return value


__all__ = [
    "PROVIDER_NAMES",
    "REASON_CODES",
    "REASON_MESSAGES",
    "SNAPSHOT_GROUPS",
    "SNAPSHOT_MAX_BYTES",
    "SNAPSHOT_MODE",
    "SNAPSHOT_SCHEMA",
    "SNAPSHOT_UID",
    "SNAPSHOT_VERSION",
    "collect_snapshot",
    "freshness_limit",
    "read_snapshot",
    "validate_document",
    "write_snapshot",
]
