"""Render the shared production template for macOS TUN / mixed mode.

The single policy source is ``config/config.yaml.template`` (shared with
Windows).  This module only:

* injects the host's secrets (subscription URL, controller secret);
* switches the *technical* fields between TUN and mixed-port mode;
* validates the result against the production rules, the policy filters and
  ``mihomo -t`` before anything replaces the live config.

Rules and group order are never rewritten here - that is what keeps Windows and
macOS on one policy.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import os
import re
from typing import Any

from mpm_common import policy
from mpm_common.atomicio import write_atomic
from mpm_common.errors import FailClosed
from mpm_common.executor import Executor
from mpm_common.sanitize import HOST

MIXED_PORT = 7890
CONTROLLER_PORT = 9090
DNS_PORT = 1053
PROVIDER_NAME = "subscription"
#: The valid-node file provider built by the node pipeline from the Feishu
#: 「有效节点」 table (upstream run-node-pipeline port).  Presence-gated:
#: mihomo rejects a file provider whose file is missing, so the renderer
#: includes it exactly when ``providers/node-valid.yaml`` exists.
VALID_PROVIDER_NAME = "node-valid"
VALID_PROVIDER_PATH = "./providers/node-valid.yaml"

MODES = ("tun", "mixed")

#: HTTP timeout for one subscription fetch.  It lives here instead of being a
#: literal in ``convert_provider`` so the bound is visible to callers.
SUBSCRIPTION_TIMEOUT_SECONDS = 30

#: Files mihomo loads from its ``-d`` directory when ``geodata-mode`` is true.
GEODATA_FILES = ("GeoIP.dat", "GeoSite.dat")

ARK_RULE = "DOMAIN,ark.cn-beijing.volces.com,DIRECT"
SUPERBOSS_RULE = "DOMAIN-SUFFIX,superboss.cc,DIRECT"
JINRITEMAI_RULE = "DOMAIN-SUFFIX,jinritemai.com,DIRECT"
TIKTOK_RULE = "GEOSITE,tiktok,VIETNAM"
CODEBUDDY_RULE = "DOMAIN-SUFFIX,codebuddy.ai,CODEBUDDY"
CURSOR_RULES = tuple(
    f"DOMAIN-SUFFIX,{domain},CURSOR"
    for domain in ("cursor.com", "cursor.sh", "cursorapi.com", "cursor-auth.com", "cursorvm.com")
)

# ---- macOS-only policy overrides ------------------------------------------
#
# The shared template is Windows' single source of truth and is never edited
# here.  macOS re-renders the *technical* groups from the same template because
# the 2026-11-14 outage was caused by macOS-only defects:
#
# * ``US-FAST`` was a url-test with a loose filter (``美|us|usa``) that matched
#   Russia/Australia and never failed over away from a dead node;
# * the provider interval was written as minutes into a seconds field;
# * ``PROXY`` was a ``select`` that included every raw provider node and
#   ``store-selected`` remembered a dead Taiwanese node across restarts;
# * fake-ip used Nextin's 198.18.0.1/16.

#: Strict region filters - identical to the pattern constants in
#: ``mpm_common.policy`` so there is exactly one definition per region.
US_FILTER = policy.CURSOR_REGIONS["US"]
JP_FILTER = policy.CURSOR_REGIONS["JP"]
SG_FILTER = policy.CODEBUDDY_REGIONS["SG"][1]
REGION_FILTERS = {"US": US_FILTER, "SG": SG_FILTER, "JP": JP_FILTER}
CURSOR_OTHER_FILTER = ".*"
CURSOR_OTHER_EXCLUDE = "`".join((US_FILTER, JP_FILTER))

US_FAST_URL = "https://www.gstatic.com/generate_204"
AUTO_FOREIGN_URL = "https://www.gstatic.com/generate_204"
GPT_URL = "https://chatgpt.com/cdn-cgi/trace"
#: The live homepage answers 200 through healthy JP nodes; the old
#: ``/cdn-cgi/trace`` path answered 404 on both, so the web GROKBOT pool had no
#: working probe.  Only the web group and its regional subgroups use this URL;
#: the desktop/API/origin probes keep their measured endpoints.
GROKBOT_URL = "https://grok.com/"
GROKBOT_WEB_GROUPS = ("GROKBOT", "GROKBOT-US", "GROKBOT-SG", "GROKBOT-JP")
GROKBOT_FILTER = "`".join([US_FILTER, SG_FILTER, JP_FILTER, ".*"])
GROKBOT_PROBES = {
    "GROKBOT": (GROKBOT_URL, 200),
    "GROKBOT-DESKTOP": ("https://api2.cursor.sh/", "200-399/401/404/405"),
    "GROKBOT-ORIGIN": ("https://api.origin.cursor.com/", "200-399/401/404/405"),
    "GROKBOT-API": ("https://api.x.ai/v1/models", "200-299/401"),
}

#: CURSOR is orchestrated per node against its real endpoint (US -> JP -> any
#: other region, ``empty-fallback: REJECT``, never DIRECT).  Probe URLs and
#: allowed status codes were measured on 2026-11-29 through a verified US exit
#: with strict certificate validation (no ``-k``): ``cursor.com`` and
#: ``agentn.global.api5.cursor.sh`` both answer 200 without credentials; 403,
#: 5xx, EOF and redirects are rejected by locking expected-status to 200.
#: ``api5.cursor.sh`` itself is NXDOMAIN (authoritative AWS DNS), so
#: CURSOR-API5 probes the same service's live agentn endpoint and no
#: ``DOMAIN-SUFFIX,api5.cursor.sh`` rule is added (other api5 subdomains did
#: not prove to be the same live service).  Probe result caching per
#: node x endpoint: 60 s (agentn/api5), 120 s (main site), 8 s timeout.
CURSOR_PROBES = {
    "CURSOR": ("https://cursor.com/", 200, 120),
    "CURSOR-AGENTN": ("https://agentn.global.api5.cursor.sh/", 200, 60),
    # A distinct URL keeps the two 60 s probe caches independent: reusing the
    # agentn URL made CURSOR-API5 share (and mask) AGENTN's test state.
    "CURSOR-API5": ("https://agentn.global.api5.cursor.sh/?mpm=api5", 200, 60),
}


CURSOR_EXACT_RULES = (
    "DOMAIN,agentn.global.api5.cursor.sh,CURSOR-AGENTN",
    "DOMAIN,api5.cursor.sh,CURSOR-API5",
)

#: One dedicated provider per CURSOR endpoint.  mihomo runs exactly one health
#: check ticker per provider, with that provider's url/interval/timeout; a
#: group-level url only *registers* itself on a provider ticker (the provider's
#: cadence and timeout still govern), and a group url equal to the provider's is
#: ignored outright.  Per-endpoint 120 s/60 s/60 s cycles and the 8 s probe
#: timeout therefore need three provider objects, each parsing the same
#: subscription with the same ordered filter.  The filter lives on the provider
#: (not the group): a group-level filter re-sorts the *joined* member list and
#: the trailing ``.*`` segment then moves the leading REJECT behind the region
#: buckets, which defeats the all-dead -> REJECT guarantee.
CURSOR_PROVIDERS: dict[str, tuple[str, str]] = {
    "CURSOR": ("cursor-gateway", "cursor-gateway.yaml"),
    "CURSOR-AGENTN": ("cursor-agentn", "cursor-agentn.yaml"),
    "CURSOR-API5": ("cursor-api5", "cursor-api5.yaml"),
}

#: Optional file provider for CURSOR-AGENTN only, drawn from the measured
#: valid-node pool.  Production AgentN cannot use node-valid today, so this is
#: presence-gated: it is attached after the base agentn provider on the three
#: regional leaves only when ``valid_nodes`` is enabled.
CURSOR_AGENTN_GROUP = "CURSOR-AGENTN"
CURSOR_AGENTN_VALID_PROVIDER = "cursor-agentn-node-valid"
CURSOR_AGENTN_VALID_SUFFIX = " [agentn-valid]"
CURSOR_AGENTN_PROBE_INTERVAL = 30


def cursor_agentn_leaf_use(*, valid_nodes: bool) -> list[str]:
    """Member providers for a CURSOR-AGENTN leaf: base first, valid optional."""
    use = [CURSOR_PROVIDERS[CURSOR_AGENTN_GROUP][0]]
    if valid_nodes:
        use.append(CURSOR_AGENTN_VALID_PROVIDER)
    return use


def cursor_provider_names() -> tuple[str, ...]:
    return tuple(name for name, _file in CURSOR_PROVIDERS.values())


#: Narrowly-scoped exact homepage fallback.  ``DOMAIN,cursor.com,CURSOR-WEB``
#: precedes the broad ``DOMAIN-SUFFIX,cursor.com,CURSOR`` rule. The web pool draws from
#: ``cursor-gateway`` first, then optionally from the measured/valid and
#: source-1 file pools when those are declared.  The two optional file
#: providers rename their members with an extra suffix so nodes shared with the
#: general pools cannot collide in the joined member list.
CURSOR_WEB_GROUP = "CURSOR-WEB"
CURSOR_WEB_RULE = "DOMAIN,cursor.com,CURSOR-WEB"

# The homepage and login endpoints can fail independently on the same node.
CURSOR_AUTH_GROUP = "CURSOR-AUTH"
CURSOR_AUTH_HOSTS = (
    "auth.cursor.com",
    "authenticate.cursor.sh",
    "authenticator.cursor.sh",
    "authentication.cursor.sh",
    "prod.authentication.cursor.sh",
)
CURSOR_AUTH_RULES = tuple(f"DOMAIN,{host},{CURSOR_AUTH_GROUP}" for host in CURSOR_AUTH_HOSTS)
CURSOR_AUTH_URL = "https://authenticate.cursor.sh/"
CURSOR_WEB_LEAVES = (f"{CURSOR_WEB_GROUP}-US", f"{CURSOR_WEB_GROUP}-JP", f"{CURSOR_WEB_GROUP}-OTHER")
CURSOR_WEB_PROBE_INTERVAL = 30
CURSOR_WEB_VALID_PROVIDER = "cursor-web-node-valid"
CURSOR_WEB_VALID_SUFFIX = " [web-valid]"
CURSOR_WEB_SOURCE1_PROVIDER = "cursor-web-source1-local"
CURSOR_WEB_SOURCE1_SUFFIX = " [web-source1]"
CURSOR_WEB_PROVIDERS: tuple[tuple[str, str], ...] = (
    (CURSOR_WEB_VALID_PROVIDER, CURSOR_WEB_VALID_SUFFIX),
    (CURSOR_WEB_SOURCE1_PROVIDER, CURSOR_WEB_SOURCE1_SUFFIX),
)


def cursor_web_provider_names() -> tuple[str, ...]:
    return tuple(name for name, _suffix in CURSOR_WEB_PROVIDERS)


def cursor_web_leaf_use(*, valid_nodes: bool, source1_supplement: bool) -> list[str]:
    """Member providers for a CURSOR-WEB leaf: gateway first, optionals after."""
    use = [CURSOR_PROVIDERS["CURSOR"][0]]
    if valid_nodes:
        use.append(CURSOR_WEB_VALID_PROVIDER)
    if source1_supplement:
        use.append(CURSOR_WEB_SOURCE1_PROVIDER)
    return use


def _cursor_auth_group(providers: list[str]) -> dict[str, Any]:
    return {
        "name": CURSOR_AUTH_GROUP,
        "type": "fallback",
        "use": providers,
        "proxies": [FAIL_CLOSED_MEMBER],
        "empty-fallback": "REJECT",
        "url": CURSOR_AUTH_URL,
        "expected-status": 200,
        "interval": 30,
        "timeout": 8000,
        "lazy": False,
        "max-failed-times": 3,
    }

#: mihomo's provider ``interval`` is in **seconds**; the operator input is in
#: minutes and one hour is the floor (a 60-second refresh hammered the
#: subscription endpoint and could leave the provider empty).
PROVIDER_MIN_INTERVAL = 3600
#: The provider health-check must not undercut the per-group contract
#: (60 s/120 s cycles, 8 s timeout).  The old 300 s/5 s lazy check meant a
#: group could be scheduled by a slower provider tick and a slow probe was cut
#: at 5 s before the 8 s group budget expired.
PROVIDER_HEALTHCHECK_INTERVAL = 60
PROVIDER_HEALTHCHECK_TIMEOUT = 8000
PROVIDER_HEALTHCHECK_LAZY = False

#: Fail-closed groups put the built-in REJECT outbound first.  mihomo's
#: fallback/url-test picks the first *alive* member and falls back to
#: ``proxies[0]`` when every member is dead, so a leading REJECT (itself never
#: alive) turns an all-dead pool into REJECT instead of silently dialing a dead
#: node.  Verified against the isolated v1.19.34 kernel.
FAIL_CLOSED_MEMBER = "REJECT"

#: Kernel floor for the empty-fallback / REJECT-first semantics above.  Older
#: builds returned COMPATIBLE for an empty provider pool; such a kernel must
#: never be deployed.
MIN_SUPPORTED_MIHOMO = (1, 19, 32)

#: Every runtime provider (``http`` or ``file``) must reject an insecure TLS
#: peer.  ``convert_sub.py`` already strips ``skip-cert-verify`` from the
#: provider *files* it writes, but it never sees nodes the kernel fetches for
#: itself (the subscription and every CURSOR provider are ``type: http`` and are
#: downloaded by mihomo).  mihomo's ``override`` block is applied by
#: ``adapter/provider.NewProxiesParser`` to every node *before* it is parsed, for
#: both http and file providers, so ``skip-cert-verify: false`` is the only lever
#: that forces verification on the nodes the converter cannot reach.  A node
#: that shipped ``skip-cert-verify: true`` is thereby forced back to verifying
#: the certificate.  Verified against the pinned v1.19.34 kernel.
PROVIDER_OVERRIDE: dict[str, Any] = {"skip-cert-verify": False}
_SKIP_CERT_TRUE = re.compile(r"skip-cert-verify\s*:\s*(?:true|yes|on)\b", re.IGNORECASE)
_KERNEL_VERSION_RE = re.compile(r"\bv(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
#: The live controller reports a *bare* dotted version (``{"version":
#: "1.19.34"}``) rather than the ``Mihomo Meta v1.19.34`` CLI banner, so the
#: running-kernel gate needs a parser that accepts either form.  Leading zeros
#: are rejected to match the diagnostics whitelist.
_CONTROLLER_VERSION_RE = re.compile(
    r"^v?((?:0|[1-9]\d{0,3}))\.((?:0|[1-9]\d{0,3}))\.((?:0|[1-9]\d{0,3}))$"
)

#: mihomo's own fake-ip range.  198.18.0.0/16 belongs to Nextin's
#: NetworkExtension (utun 198.18.0.1); overlapping it split DNS and routes.
FAKE_IP_RANGE = "198.19.0.1/16"

GPT_RULES = (
    "GEOSITE,openai,GPT",
    "DOMAIN-SUFFIX,chatgpt.com,GPT",
    "DOMAIN-SUFFIX,openai.com,GPT",
)

PROXY_MEMBERS = ["AUTO-FOREIGN", "US-FAST", "DIRECT"]
GLOBAL_MEMBERS = [
    "PROXY",
    "AUTO-FOREIGN",
    "CODEBUDDY",
    "GROKBOT",
    "GPT",
    "US-FAST",
    "VIETNAM",
    "DIRECT",
]
GPT_MEMBERS = ["GPT-US", "GPT-SG", "GPT-JP"]
#: Cursor-suffix hosts that belong to Grok Bot and must reach a verified
#: GROKBOT group instead of the Cursor pool (which can be empty).  The audit
#: allows exactly these exceptions to the CURSOR-only suffix rule.
GROKBOT_CURSOR_ROUTES = {
    "api2.cursor.sh": "GROKBOT-DESKTOP",
    "api3.cursor.sh": "GROKBOT-DESKTOP",
    "metrics.cursor.sh": "GROKBOT",
    "api.origin.cursor.com": "GROKBOT-ORIGIN",
    "downloads.cursor.com": "GROKBOT-DESKTOP",
}
GROKBOT_RULES = (
    "DOMAIN-SUFFIX,x.ai,GROKBOT-API",
    "DOMAIN-SUFFIX,grok.com,GROKBOT",
    *(f"DOMAIN,{host},{target}" for host, target in GROKBOT_CURSOR_ROUTES.items()),
)

_PLACEHOLDER = re.compile(r"__[A-Z0-9_]+__")


class RenderError(FailClosed):
    """The rendered config was rejected; the live config was not touched."""


def _yaml():
    try:
        import yaml  # type: ignore
    except ImportError as exc:  # pragma: no cover - exercised by install on a bare host
        raise RenderError(
            "PyYAML is required to render the macOS config (pip3 install pyyaml)"
        ) from exc
    return yaml


def load_template(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            return handle.read()
    except OSError as exc:
        raise RenderError(f"cannot read config template: {path}") from exc


def render(
    template_text: str,
    *,
    secret: str,
    subscription_url: str,
    interval_minutes: int = 60,
    mode: str = "tun",
    provider_path: str = "./providers/subscription.yaml",
    source1_supplement_path: str | None = None,
    valid_nodes: bool = False,
) -> str:
    """Return the full ``config.yaml`` text for ``mode``."""
    if mode not in MODES:
        raise RenderError(f"unknown mode '{mode}' (expected tun or mixed)")
    if not secret:
        raise RenderError("controller secret is empty; refusing to render an unauthenticated config")
    if not subscription_url:
        raise RenderError("subscription URL is empty")

    yaml = _yaml()
    document = yaml.safe_load(template_text)
    if not isinstance(document, dict):
        raise RenderError("config template root is not a mapping")

    document["mode"] = "rule"
    document["mixed-port"] = MIXED_PORT
    document["external-controller"] = f"127.0.0.1:{CONTROLLER_PORT}"
    document["secret"] = secret
    # ``mihomo -t`` runs during install and must never reach the network: with
    # auto-update on, a missing geo database is fetched from GitHub and the
    # install stalls until it times out.  Geo data is installed locally instead
    # (see :func:`ensure_geodata`).
    document["geo-auto-update"] = False

    providers = document.get("proxy-providers")
    if not isinstance(providers, dict) or not isinstance(providers.get(PROVIDER_NAME), dict):
        raise RenderError(f"config template is missing the '{PROVIDER_NAME}' proxy provider")
    provider = providers[PROVIDER_NAME]
    provider["url"] = subscription_url
    provider["path"] = provider_path
    # The operator's ``SUBSCRIPTION_INTERVAL`` is in minutes; mihomo reads
    # seconds.  Writing minutes directly made mihomo refresh every 60 seconds.
    provider["interval"] = provider_interval_seconds(interval_minutes)
    health_check = provider.setdefault("health-check", {})
    if not isinstance(health_check, dict):
        health_check = {}
        provider["health-check"] = health_check
    health_check.update(
        {
            "enable": True,
            "url": US_FAST_URL,
            "interval": PROVIDER_HEALTHCHECK_INTERVAL,
            "timeout": PROVIDER_HEALTHCHECK_TIMEOUT,
            "lazy": PROVIDER_HEALTHCHECK_LAZY,
        }
    )
    provider["override"] = dict(PROVIDER_OVERRIDE)

    _add_cursor_providers(
        providers,
        subscription_url=subscription_url,
        interval_seconds=provider_interval_seconds(interval_minutes),
        provider_dir=os.path.dirname(provider_path) or ".",
    )

    dns = document.setdefault("dns", {})
    profile = document.setdefault("profile", {})
    # A remembered selection survived restarts and kept PROXY on a dead node.
    profile["store-selected"] = False

    if mode == "tun":
        document["tun"] = {
            "enable": True,
            "stack": "gvisor",
            "auto-route": True,
            "auto-detect-interface": True,
            "dns-hijack": ["any:53", "tcp://any:53"],
            "sniffing": True,
        }
        dns["enhanced-mode"] = "fake-ip"
        dns["fake-ip-range"] = FAKE_IP_RANGE
        profile["store-fake-ip"] = True
    else:
        document["tun"] = {
            "enable": False,
            "stack": "gvisor",
            "auto-route": False,
            "auto-detect-interface": False,
            "dns-hijack": [],
        }
        # Without TUN nothing owns the fake-ip range: redir-host keeps the
        # system resolver authoritative and avoids handing out unroutable
        # 198.18.x.x answers.
        dns["enhanced-mode"] = "redir-host"
        for key in ("fake-ip-range", "fake-ip-filter", "fake-ip-range-v6"):
            dns.pop(key, None)
        profile["store-fake-ip"] = False

    if valid_nodes:
        providers[VALID_PROVIDER_NAME] = {
            "type": "file",
            "path": VALID_PROVIDER_PATH,
            "override": dict(PROVIDER_OVERRIDE),
            "health-check": {
                "enable": True,
                "url": US_FAST_URL,
                "interval": PROVIDER_HEALTHCHECK_INTERVAL,
                "timeout": PROVIDER_HEALTHCHECK_TIMEOUT,
                "lazy": PROVIDER_HEALTHCHECK_LAZY,
            },
        }
    _apply_proxy_groups(
        document,
        valid_nodes=valid_nodes,
        source1_supplement_path=source1_supplement_path,
    )
    if source1_supplement_path:
        providers["source1-local"] = {
            "type": "file",
            "path": source1_supplement_path,
            "override": dict(PROVIDER_OVERRIDE),
            "health-check": dict(health_check),
        }
        for group in document["proxy-groups"]:
            if PROVIDER_NAME in (group.get("use") or []):
                group["use"] = list(dict.fromkeys([*group["use"], "source1-local"]))
    _add_cursor_web_providers(
        providers,
        valid_nodes=valid_nodes,
        source1_supplement_path=source1_supplement_path,
    )
    _add_cursor_agentn_valid_provider(providers, valid_nodes=valid_nodes)
    _apply_rules(document)

    text = yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=120)
    audit(text, mode=mode, secret=secret, valid_nodes=valid_nodes)
    return text


def provider_interval_seconds(interval_minutes: int) -> int:
    """Minutes (operator input) -> seconds (mihomo), never below one hour.

    ``0`` is rejected instead of being silently raised to the 3600 s floor: a
    zero interval is a configuration mistake (the field was once written in the
    wrong unit) and silently accepting it hides exactly that bug.
    """
    try:
        minutes = int(interval_minutes)
    except (TypeError, ValueError) as exc:
        raise RenderError("SUBSCRIPTION_INTERVAL must be an integer number of minutes") from exc
    if minutes <= 0:
        raise RenderError("SUBSCRIPTION_INTERVAL must be at least 1 minute")
    return max(PROVIDER_MIN_INTERVAL, minutes * 60)


def _add_cursor_providers(
    providers: dict[str, Any],
    *,
    subscription_url: str,
    interval_seconds: int,
    provider_dir: str,
) -> None:
    """One http provider per CURSOR endpoint, each with its own health ticker."""
    for group, (name, file_name) in CURSOR_PROVIDERS.items():
        url, status, interval = CURSOR_PROBES[group]
        providers[name] = {
            "type": "http",
            "url": subscription_url,
            "path": os.path.join(provider_dir, file_name),
            "interval": interval_seconds,
            "filter": policy.CURSOR_ORDER_FILTER,
            "override": dict(PROVIDER_OVERRIDE),
            "health-check": {
                "enable": True,
                "url": url,
                "expected-status": status,
                "interval": interval,
                "timeout": 8000,
                "lazy": False,
            },
        }


def _cursor_web_file_provider(
    path: str, suffix: str, *, group: str = "CURSOR"
) -> dict[str, Any]:
    """File provider feeding a Cursor endpoint group, with a collision-free name suffix."""
    url, status, _interval = CURSOR_PROBES[group]
    return {
        "type": "file",
        "path": path,
        "interval": PROVIDER_HEALTHCHECK_INTERVAL,
        "override": {**PROVIDER_OVERRIDE, "additional-suffix": suffix},
        "health-check": {
            "enable": True,
            "url": url,
            "expected-status": status,
            "interval": PROVIDER_HEALTHCHECK_INTERVAL,
            "timeout": PROVIDER_HEALTHCHECK_TIMEOUT,
            "lazy": PROVIDER_HEALTHCHECK_LAZY,
        },
    }


def _add_cursor_web_providers(
    providers: dict[str, Any],
    *,
    valid_nodes: bool,
    source1_supplement_path: str | None,
) -> None:
    """Add the optional CURSOR-WEB file providers only when their base exists."""
    if valid_nodes:
        providers[CURSOR_WEB_VALID_PROVIDER] = _cursor_web_file_provider(
            VALID_PROVIDER_PATH, CURSOR_WEB_VALID_SUFFIX
        )
    if source1_supplement_path:
        providers[CURSOR_WEB_SOURCE1_PROVIDER] = _cursor_web_file_provider(
            source1_supplement_path, CURSOR_WEB_SOURCE1_SUFFIX
        )


def _add_cursor_agentn_valid_provider(
    providers: dict[str, Any], *, valid_nodes: bool
) -> None:
    """Attach the optional valid-node file provider to CURSOR-AGENTN only."""
    if valid_nodes:
        providers[CURSOR_AGENTN_VALID_PROVIDER] = _cursor_web_file_provider(
            VALID_PROVIDER_PATH,
            CURSOR_AGENTN_VALID_SUFFIX,
            group=CURSOR_AGENTN_GROUP,
        )


def _replace_group(groups: list[dict[str, Any]], payload: dict[str, Any]) -> None:
    """Replace a group in place (position is semantic), or append it."""
    for index, group in enumerate(groups):
        if isinstance(group, dict) and group.get("name") == payload["name"]:
            groups[index] = payload
            return
    groups.append(payload)


def _region_group(name: str, region: str, *, url: str, interval: int, timeout: int) -> dict[str, Any]:
    return {
        "name": name,
        "type": "fallback",
        "use": [PROVIDER_NAME],
        "filter": REGION_FILTERS[region],
        "url": url,
        "expected-status": 200,
        "interval": interval,
        "timeout": timeout,
        "lazy": False,
        "max-failed-times": 3,
    }


def _apply_proxy_groups(
    document: dict[str, Any],
    *,
    valid_nodes: bool = False,
    source1_supplement_path: str | None = None,
) -> None:
    """Apply the macOS group layout on top of the shared template.

    * ``PROXY`` never lists raw provider nodes (``use`` removed) and cannot
      remember an old selection;
    * ``US-FAST`` is a strict, failing-over fallback instead of a url-test with
      a filter that matched Russia/Australia;
    * ``GPT`` is US -> SG -> JP, stable and slow to switch;
    * ``GLOBAL`` exposes the same GPT entry.
    """
    groups = document.get("proxy-groups")
    if not isinstance(groups, list):
        raise RenderError("config template is missing proxy-groups")

    _replace_group(
        groups,
        {
            "name": "PROXY",
            "type": "select",
            "proxies": list(PROXY_MEMBERS),
        },
    )
    # Assignment mode hands AUTO-FOREIGN the measured valid-node pool.  The raw
    # subscription/supplement pools can be entirely dead (2026-11-23: 40+35
    # nodes, zero alive), and the start-time group health gate then fails and
    # rolls the whole switch back to Nextin.  Without a valid pool the previous
    # subscription-only shape is kept.
    _replace_group(
        groups,
        {
            "name": "AUTO-FOREIGN",
            "type": "url-test",
            "use": [VALID_PROVIDER_NAME] if valid_nodes else [PROVIDER_NAME],
            "url": AUTO_FOREIGN_URL,
            "interval": 300,
            "tolerance": 100,
            "timeout": 5000,
        },
    )
    _replace_group(
        groups,
        {
            "name": "US-FAST",
            "type": "fallback",
            # Assignment mode: the measured valid-node pool replaces the raw
            # subscription pool (upstream's docs/ARCHITECTURE.md US-FAST shape).
            "use": [VALID_PROVIDER_NAME] if valid_nodes else [PROVIDER_NAME],
            "filter": US_FILTER,
            "url": US_FAST_URL,
            "interval": 180,
            "timeout": 5000,
            "lazy": False,
            "max-failed-times": 3,
        },
    )

    # Only the web GROKBOT groups move to the live homepage probe.  The
    # desktop/API/origin groups keep the endpoints measured on 2026-11-29.
    for group in groups:
        if group.get("name") in GROKBOT_WEB_GROUPS:
            group["url"] = GROKBOT_URL
            group["expected-status"] = 200

    if valid_nodes:
        # Assignment mode: GROKBOT becomes a verified selector, exactly like
        # GPT.  A fallback/url-test group trusts its own single probe, so a
        # node that answers the probe but cannot carry real traffic kept the
        # Grok Bot path broken (2026-12-08).  The node-pipeline switch probes
        # each candidate's live endpoint twice before pinning it; a cold load
        # fails closed on REJECT until that verified pick lands.
        for group in groups:
            if group.get("name") in GROKBOT_PROBES:
                group["type"] = "select"
                group["proxies"] = [FAIL_CLOSED_MEMBER]
                group["use"] = [VALID_PROVIDER_NAME]
                for key in ("filter", "empty-fallback", "url", "expected-status",
                            "interval", "timeout", "lazy", "max-failed-times",
                            "tolerance"):
                    group.pop(key, None)

    gpt_groups = [
        _region_group("GPT-US", "US", url=GPT_URL, interval=300, timeout=8000),
        _region_group("GPT-SG", "SG", url=GPT_URL, interval=300, timeout=8000),
        _region_group("GPT-JP", "JP", url=GPT_URL, interval=300, timeout=8000),
    ]
    if valid_nodes:
        # Assignment mode: GPT becomes the selector the upstream stability
        # entry manages (gpt_switch_entry rejects non-selector engines).  On a
        # cold load it must fail closed: REJECT is the only explicit member,
        # followed by the measured provider nodes.  The verified switch picks
        # a real outbound; country claims in node names are never a substitute
        # for that probe.
        gpt = {
            "name": "GPT",
            "type": "select",
            "proxies": [FAIL_CLOSED_MEMBER],
            "use": [VALID_PROVIDER_NAME],
        }
    else:
        gpt = {
            "name": "GPT",
            "type": "fallback",
            "proxies": list(GPT_MEMBERS),
            "url": GPT_URL,
            "expected-status": 200,
            "interval": 300,
            "timeout": 8000,
            "lazy": False,
            "max-failed-times": 3,
        }

    # Keep GPT next to the other AI groups, immediately before US-FAST.
    for payload in gpt_groups:
        _replace_group(groups, payload)
    _replace_group(groups, gpt)

    desired = [*GPT_MEMBERS, "GPT"]
    moved = sorted(
        (group for group in groups if isinstance(group, dict) and group.get("name") in desired),
        key=lambda group: desired.index(group["name"]),
    )
    remaining = [
        group
        for group in groups
        if not (isinstance(group, dict) and group.get("name") in desired)
    ]
    order = [group.get("name") for group in remaining if isinstance(group, dict)]
    insert_at = order.index("US-FAST") if "US-FAST" in order else len(remaining)
    groups[:] = remaining[:insert_at] + moved + remaining[insert_at:]

    _replace_group(
        groups,
        {
            "name": "GLOBAL",
            "type": "select",
            "proxies": list(GLOBAL_MEMBERS),
        },
    )

    # Fixed Mihomo v1.19.34 groups use provider health state and choose
    # US -> JP -> OTHER after probes converge. YAML cannot enforce a first
    # probe barrier or same-request cross-group retries after a dial failure.
    for group_name, (provider_name, _file) in CURSOR_PROVIDERS.items():
        leaves = [f"{group_name}-US", f"{group_name}-JP", f"{group_name}-OTHER"]
        if group_name == CURSOR_AGENTN_GROUP:
            leaf_use = cursor_agentn_leaf_use(valid_nodes=valid_nodes)
        else:
            leaf_use = [provider_name]
        for leaf, region in zip(leaves, ("US", "JP", "OTHER")):
            payload = {
                "name": leaf,
                "type": "fallback",
                "use": list(leaf_use),
                "filter": REGION_FILTERS[region] if region != "OTHER" else CURSOR_OTHER_FILTER,
                "proxies": [FAIL_CLOSED_MEMBER],
                "empty-fallback": "REJECT",
                "hidden": True,
                "url": CURSOR_PROBES[group_name][0],
                "expected-status": CURSOR_PROBES[group_name][1],
                "interval": 300,
                "timeout": 8000,
                "lazy": False,
                "max-failed-times": 3,
            }
            if region == "OTHER":
                payload["exclude-filter"] = CURSOR_OTHER_EXCLUDE
            _replace_group(groups, payload)
        parent_payload = {
            "name": group_name,
            "type": "fallback",
            "proxies": [FAIL_CLOSED_MEMBER, *leaves],
            "empty-fallback": "REJECT",
            "url": CURSOR_PROBES[group_name][0],
            "expected-status": CURSOR_PROBES[group_name][1],
        }
        if group_name == CURSOR_AGENTN_GROUP and valid_nodes:
            # A dedicated 30 s parent probe keeps recovery from a dead agentn
            # member prompt instead of waiting for the slower provider tick.
            parent_payload["interval"] = CURSOR_AGENTN_PROBE_INTERVAL
            parent_payload["timeout"] = 8000
            parent_payload["lazy"] = False
        _replace_group(groups, parent_payload)

    # Exact cursor.com homepage fallback.  It reuses the main-site probe URL and
    # the same strict region ordering as CURSOR but draws from its own provider
    # set, so widening is confined to the exact DOMAIN,cursor.com route.
    web_url, web_status, _web_interval = CURSOR_PROBES["CURSOR"]
    web_use = cursor_web_leaf_use(
        valid_nodes=valid_nodes,
        source1_supplement=bool(source1_supplement_path),
    )
    _replace_group(groups, _cursor_auth_group(web_use))
    for leaf, region in zip(CURSOR_WEB_LEAVES, ("US", "JP", "OTHER")):
        payload = {
            "name": leaf,
            "type": "fallback",
            "use": list(web_use),
            "filter": REGION_FILTERS[region] if region != "OTHER" else CURSOR_OTHER_FILTER,
            "proxies": [FAIL_CLOSED_MEMBER],
            "empty-fallback": "REJECT",
            "hidden": True,
            "url": web_url,
            "expected-status": web_status,
            "interval": 300,
            "timeout": 8000,
            "lazy": False,
            "max-failed-times": 3,
        }
        if region == "OTHER":
            payload["exclude-filter"] = CURSOR_OTHER_EXCLUDE
        _replace_group(groups, payload)
    _replace_group(
        groups,
        {
            "name": CURSOR_WEB_GROUP,
            "type": "fallback",
            "proxies": [FAIL_CLOSED_MEMBER, *CURSOR_WEB_LEAVES],
            "empty-fallback": "REJECT",
            "url": web_url,
            "expected-status": web_status,
            "interval": CURSOR_WEB_PROBE_INTERVAL,
            "timeout": 8000,
            "lazy": False,
            "max-failed-times": 3,
        },
    )


def _apply_rules(document: dict[str, Any]) -> None:
    """Apply the macOS GPT route and the documented US route for Muse."""
    rules = document.get("rules")
    if not isinstance(rules, list):
        raise RenderError("config template is missing rules")
    text_rules = [str(rule) for rule in rules]

    # Drop the template's OpenAI/ChatGPT -> US-FAST rules (and any stale copy),
    # remembering where the OpenAI block used to be.
    anchor: int | None = None
    cleaned: list[str] = []
    for rule in text_rules:
        if rule in GPT_RULES:
            continue
        if rule.lower().startswith("domain-suffix,muse.ai,"):
            continue
        if rule == "GEOSITE,openai,US-FAST":
            if anchor is None:
                anchor = len(cleaned)
            continue
        if rule == "DOMAIN-SUFFIX,chatgpt.com,US-FAST":
            continue
        cleaned.append(rule)
    if anchor is None:
        anchor = next(
            (i for i, rule in enumerate(cleaned) if rule.startswith("GEOSITE,openai,")),
            0,
        )
    cleaned[anchor:anchor] = [*GPT_RULES, "DOMAIN-SUFFIX,muse.ai,US-FAST"]

    # The exact browser routes must win over the broader Cursor suffix rules.
    browser_rules = (CURSOR_WEB_RULE, *CURSOR_AUTH_RULES)
    cleaned = [rule for rule in cleaned if rule not in browser_rules]
    suffix_index = next(
        (
            index
            for index, rule in enumerate(cleaned)
            if rule.startswith("DOMAIN-SUFFIX,") and rule.endswith(",CURSOR")
        ),
        len(cleaned),
    )
    cleaned[suffix_index:suffix_index] = browser_rules
    document["rules"] = cleaned


def _groups(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for group in document.get("proxy-groups") or []:
        if isinstance(group, dict) and isinstance(group.get("name"), str):
            groups[group["name"]] = group
    return groups


def _rules(document: dict[str, Any]) -> list[str]:
    return [str(rule) for rule in document.get("rules") or []]


def _in_cidr(value: str, cidr: str) -> bool:
    """Whether ``value`` (address or range) overlaps ``cidr``."""
    try:
        network = ipaddress.ip_network(value, strict=False)
        other = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False
    return network.overlaps(other)


def _first_domain_rule(rules: list[str], host: str) -> tuple[int, str] | None:
    """First concrete domain rule; category rules are handled by ordering audit."""
    host = host.lower()
    for index, rule in enumerate(rules):
        parts = [part.strip() for part in rule.split(",")]
        head = parts[0].upper()
        if head == "MATCH":
            return index, rule
        if len(parts) < 3:
            continue
        value = parts[1].lower()
        if head == "DOMAIN" and host == value:
            return index, rule
        if head == "DOMAIN-SUFFIX" and (host == value or host.endswith("." + value)):
            return index, rule
        if head == "DOMAIN-KEYWORD" and value in host:
            return index, rule
    return None


#: Hosts whose first actual match is asserted (a shadowing rule is a policy bug).
_FIRST_MATCH_EXPECTATIONS = {
    "ark.cn-beijing.volces.com": ARK_RULE,
    "superboss.cc": SUPERBOSS_RULE,
    "app.superboss.cc": SUPERBOSS_RULE,
    "jinritemai.com": JINRITEMAI_RULE,
    "fxg.jinritemai.com": JINRITEMAI_RULE,
    "agentn.global.api5.cursor.sh": CURSOR_EXACT_RULES[0],
    "api5.cursor.sh": CURSOR_EXACT_RULES[1],
    "cursor.com": CURSOR_WEB_RULE,
    **dict(zip(CURSOR_AUTH_HOSTS, CURSOR_AUTH_RULES)),
    "api2.cursor.sh": "DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP",
    "api.origin.cursor.com": "DOMAIN,api.origin.cursor.com,GROKBOT-ORIGIN",
}

#: Cursor hosts must never be answered by a DIRECT rule.
_CURSOR_SAMPLE_HOSTS = (
    "cursor.com",
    "www.cursor.com",
    "api2.cursor.sh",
    "api5.cursor.sh",
    "agentn.global.api5.cursor.sh",
    "cursorapi.com",
    "cursor.sh",
    "cursor-auth.com",
    "cursorvm.com",
    "api.origin.cursor.com",
    "api3.cursor.sh",
    "downloads.cursor.com",
)

#: Positive allowlists for the rendered rule list (P0-3).  Anything outside
#: these sets - DOMAIN-REGEX, RULE-SET, PROCESS-*, AND/OR/NOT, SUB-RULE, ...
#: - can bypass the policy without showing up in the individual assertions
#: below, so it is rejected outright instead of being audited rule by rule.
RULE_HEADS = frozenset(
    {"DOMAIN", "DOMAIN-SUFFIX", "GEOSITE", "GEOIP", "IP-CIDR", "IP-CIDR6", "MATCH"}
)
GEOSITE_TAGS = frozenset({"private", "cn", "openai", "anthropic", "github", "google", "tiktok"})
GEOIP_TAGS = frozenset({"private", "cn"})
#: Every ``DOMAIN,<host>,`` rule must be one of the measured exact hosts.
EXACT_DOMAINS = frozenset(
    {
        "ark.cn-beijing.volces.com",
        "api2.cursor.sh",
        "api.origin.cursor.com",
        "api5.cursor.sh",
        "agentn.global.api5.cursor.sh",
        "api.chatgpt.com",
        "cursor.com",
        *CURSOR_AUTH_HOSTS,
        "api3.cursor.sh",
        "metrics.cursor.sh",
        "downloads.cursor.com",
    }
)


def _rule_parts(rule: str) -> list[str]:
    return [part.strip() for part in rule.split(",")]


def _rule_target(parts: list[str]) -> str:
    if parts and parts[0].strip().upper() == "MATCH":
        return parts[1].strip() if len(parts) > 1 else ""
    return parts[2].strip() if len(parts) > 2 else ""


def _cursor_suffix_domains() -> tuple[str, ...]:
    """Domains carrying a ``DOMAIN-SUFFIX,<domain>,CURSOR`` rule."""
    domains: list[str] = []
    for rule in CURSOR_RULES:
        parts = _rule_parts(rule)
        if len(parts) >= 3 and parts[0].upper() == "DOMAIN-SUFFIX":
            domains.append(parts[1].lower())
    return tuple(domains)


_PROTECTED_SUFFIX_TARGETS = {"chatgpt.com": "GPT", "openai.com": "GPT", "tiktok.com": "VIETNAM", "jinritemai.com": "DIRECT", "google.com": "PROXY"}


def _audit_rules(rules: list[str], groups: dict[str, dict[str, Any]], require) -> None:
    """Kernel-semantics rule audit: allowlists, targets and first-match order."""
    geoip_tags: list[str] = []
    # Policy anchors are keyed by normalized matcher identity.  Replacing a
    # protected rule in place must not make the policy appear intact.
    protected_exact = {("GEOSITE", "google"): "PROXY"}
    geosite_cn = 0
    targets = set(groups) | {"DIRECT", FAIL_CLOSED_MEMBER}
    for index, rule in enumerate(rules):
        parts = _rule_parts(rule)
        head = parts[0].upper() if parts else ""
        require(bool(head), f"rules[{index}] is empty")
        require(
            head in RULE_HEADS,
            f"rules[{index}] uses a rule type outside the policy allowlist ({head})",
        )
        if head == "MATCH":
            require(len(parts) == 2, f"rules[{index}] MATCH must be 'MATCH,<target>'")
        else:
            require(
                len(parts) in (3, 4),
                f"rules[{index}] must be '<type>,<value>,<target>[,no-resolve]'",
            )
        options = [part.lower() for part in parts[3:]]
        if head in ("IP-CIDR", "IP-CIDR6", "GEOIP"):
            require(
                options == ["no-resolve"],
                f"rules[{index}] {head} must carry exactly no-resolve",
            )
        else:
            require(not options, f"rules[{index}] has unexpected options")
        target = _rule_target(parts)
        require(target in targets, f"rules[{index}] targets an unknown proxy '{target}'")
        if head == "MATCH":
            require(target == "PROXY", "the final MATCH rule must target PROXY")
        value = parts[1].strip().lower() if len(parts) > 1 else ""
        if (head, value) in protected_exact:
            require(parts[2] == protected_exact[(head, value)],
                    f"rules[{index}] protected {head},{value} target changed")
        if head == "GEOSITE":
            require(
                value in GEOSITE_TAGS,
                f"rules[{index}] uses a GEOSITE outside the policy allowlist ({value})",
            )
            # Domestic categories must answer DIRECT: a ``GEOSITE,cn,REJECT``
            # (or any proxy) placed before the measured Cursor rules would
            # silently black-hole domestic traffic and, depending on position,
            # reroute the direct policy.  ``private`` is the LAN/local range.
            if value in ("cn", "private"):
                require(
                    target == "DIRECT",
                    f"rules[{index}] GEOSITE,{value} must route DIRECT",
                )
            if value == "google":
                require(parts[2] != "DIRECT", f"rules[{index}] GEOSITE,google may not route DIRECT")
            if value == "cn":
                geosite_cn += 1
        elif head == "GEOIP":
            require(
                value in GEOIP_TAGS,
                f"rules[{index}] uses a GEOIP outside the policy allowlist ({value})",
            )
            require(target == "DIRECT", f"rules[{index}] GEOIP must route DIRECT")
            geoip_tags.append(value)
        elif head == "DOMAIN":
            require(
                value in EXACT_DOMAINS,
                f"rules[{index}] exact DOMAIN is outside the measured allowlist ({value})",
            )
            if value == "api.chatgpt.com":
                require(target == "GPT", f"rules[{index}] api.chatgpt.com must route GPT")
            if value == "cursor.com":
                require(
                    target == CURSOR_WEB_GROUP,
                    f"rules[{index}] cursor.com must route {CURSOR_WEB_GROUP}",
                )
        elif head == "DOMAIN-SUFFIX":
            for protected_domain, protected_target in _PROTECTED_SUFFIX_TARGETS.items():
                overlaps = (value == protected_domain or value.endswith("." + protected_domain)
                            or protected_domain.endswith("." + value))
                if overlaps:
                    require(target == protected_target,
                            f"rules[{index}] overlaps protected {protected_domain} and must target {protected_target}")
            if value == "chatgpt.com":
                require(target == "GPT", f"rules[{index}] {value} must route GPT")
            if value == "tiktok.com":
                require(target == "VIETNAM", f"rules[{index}] {value} must route VIETNAM")
            if value in {"superboss.cc", "jinritemai.com"}:
                require(target == "DIRECT", f"rules[{index}] {value} must route DIRECT")
            if value in {"api.chatgpt.com", "api.tiktok.com"}:
                required = "GPT" if value == "api.chatgpt.com" else "VIETNAM"
                require(target == required, f"rules[{index}] {value} must route {required}")
            if value in {"chatgpt.com", "tiktok.com"}:
                required = "GPT" if value == "chatgpt.com" else "VIETNAM"
                require(target == required, f"rules[{index}] {value} must route {required}")
            if any(value == domain or value.endswith("." + domain) or domain.endswith("." + value)
                   for domain in _cursor_suffix_domains()):
                grokbot_target = GROKBOT_CURSOR_ROUTES.get(value)
                if grokbot_target:
                    require(
                        target == grokbot_target,
                        f"rules[{index}] {value} must route {grokbot_target}",
                    )
                else:
                    require(target == "CURSOR", f"rules[{index}] overlapping Cursor suffix must target CURSOR")
        elif head.startswith("IP-CIDR"):
            try:
                network = ipaddress.ip_network(value, strict=False)
            except ValueError as exc:
                raise RenderError(f"config audit failed: rules[{index}] is not a CIDR") from exc
            # A wide CIDR (a whole /0-/8) swallows the measured hosts before
            # their DOMAIN rules can run, so only host-scoped blocks are
            # allowed.  They must never REJECT: that would turn a stray match
            # into a silent black hole instead of an explicit proxy/foreign
            # route.
            floor = 24 if network.version == 4 else 120
            require(
                network.prefixlen >= floor,
                f"rules[{index}] IP-CIDR {value} is broader than /{floor} "
                "(a wide range would shadow the measured host rules)",
            )
            require(
                target != FAIL_CLOSED_MEMBER,
                f"rules[{index}] IP-CIDR must not target the fail-closed member",
            )
        require(target != FAIL_CLOSED_MEMBER, f"rules[{index}] may not target REJECT")

    require(
        sorted(geoip_tags) == ["cn", "private"],
        "there must be exactly one GEOIP,private and one GEOIP,cn rule "
        "(conflicting GEOIP rules change the direct-route verdict)",
    )
    require(
        geosite_cn == 1,
        "there must be exactly one GEOSITE,cn rule (conflicting domestic rules "
        "change the direct-route verdict)",
    )


def audit(text: str, *, mode: str, secret: str | None = None, valid_nodes: bool = False) -> None:
    """Fail closed on any policy, security or mode regression."""
    leftover = sorted(set(_PLACEHOLDER.findall(text)))
    if leftover:
        raise RenderError("unresolved placeholders in rendered config: " + ", ".join(leftover))

    yaml = _yaml()
    try:
        document = yaml.safe_load(text)
    except Exception as exc:  # pragma: no cover - render just produced it
        raise RenderError(f"rendered config is not valid YAML: {type(exc).__name__}") from exc
    if not isinstance(document, dict):
        raise RenderError("rendered config root is not a mapping")

    def require(condition: bool, message: str) -> None:
        if not condition:
            raise RenderError(f"config audit failed: {message}")

    require(document.get("mode") == "rule", "mode must be 'rule'")
    require(document.get("mixed-port") == MIXED_PORT, f"mixed-port must be {MIXED_PORT}")
    require(
        document.get("external-controller") == f"127.0.0.1:{CONTROLLER_PORT}",
        f"external-controller must be 127.0.0.1:{CONTROLLER_PORT}",
    )
    require(bool(document.get("secret")), "controller secret is empty")
    if secret is not None:
        require(document.get("secret") == secret, "rendered secret does not match the input")
    require(not document.get("proxies"), "the rendered config must not inline proxy nodes")
    # Certificate verification must be *forced*, not merely absent: every runtime
    # provider carries ``override.skip-cert-verify: false`` (the only knob that
    # also reaches nodes mihomo fetches itself), and no literal bypass
    # (``skip-cert-verify: true``) may survive anywhere in the document.
    require(
        _SKIP_CERT_TRUE.search(text) is None,
        "the rendered config must never disable certificate verification",
    )
    for provider_name, payload in (document.get("proxy-providers") or {}).items():
        expected_override: dict[str, Any] = {"skip-cert-verify": False}
        suffix = dict(CURSOR_WEB_PROVIDERS).get(provider_name)
        if provider_name == CURSOR_AGENTN_VALID_PROVIDER:
            suffix = CURSOR_AGENTN_VALID_SUFFIX
        if suffix is not None:
            # An optional file provider may only add the collision-free name
            # suffix; certificate verification stays forced on.
            expected_override = {"skip-cert-verify": False, "additional-suffix": suffix}
        require(
            isinstance(payload, dict)
            and payload.get("override") == expected_override,
            f"provider {provider_name} must force certificate verification "
            "(override.skip-cert-verify: false)",
        )
    require(
        document.get("geo-auto-update") is False,
        "geo-auto-update must be false (mihomo -t must never download geo data)",
    )

    tun = document.get("tun")
    require(isinstance(tun, dict), "tun section is missing")
    dns = document.get("dns") or {}
    profile = document.get("profile") or {}
    if mode == "tun":
        require(tun.get("enable") is True, "TUN mode requires tun.enable: true")
        require(tun.get("auto-route") is True, "TUN mode requires auto-route: true")
        require(tun.get("auto-detect-interface") is True, "TUN mode requires auto-detect-interface")
        require(tun.get("stack") == "gvisor", "TUN mode requires stack: gvisor")
        require(bool(tun.get("dns-hijack")), "TUN mode requires dns-hijack")
        require(dns.get("enhanced-mode") == "fake-ip", "TUN mode requires fake-ip DNS")
    else:
        require(tun.get("enable") is False, "mixed mode must disable TUN")
        require(tun.get("auto-route") is False, "mixed mode must not auto-route")
        require(not tun.get("dns-hijack"), "mixed mode must not hijack DNS")
        require(
            dns.get("enhanced-mode") == "redir-host",
            "mixed mode requires dns.enhanced-mode: redir-host (fake-ip has no owner)",
        )
        for key in ("fake-ip-range", "fake-ip-filter", "fake-ip-range-v6"):
            require(key not in dns, f"mixed mode must not configure {key}")
        require(profile.get("store-fake-ip") is False, "mixed mode must disable store-fake-ip")

    rules = _rules(document)
    require(bool(rules), "rules are missing")
    require(rules[0] == ARK_RULE, f"first rule must be {ARK_RULE}")
    for earlier, later in ((SUPERBOSS_RULE, TIKTOK_RULE), (JINRITEMAI_RULE, TIKTOK_RULE)):
        require(earlier in rules, f"missing rule {earlier}")
        require(later in rules, f"missing rule {later}")
        require(rules.index(earlier) < rules.index(later), f"{earlier} must precede {later}")
    for rule in CURSOR_RULES:
        require(rule in rules, f"missing rule {rule}")
    require(CODEBUDDY_RULE in rules, f"missing rule {CODEBUDDY_RULE}")
    muse_rule = "DOMAIN-SUFFIX,muse.ai,US-FAST"
    require(rules.count(muse_rule) == 1, "Muse must route through US-FAST")
    require(
        all(rules.index(muse_rule) < i for i, rule in enumerate(rules)
            if rule.startswith("MATCH,")),
        "Muse routing must precede the default route",
    )

    # ---- first-match semantics -----------------------------------------
    # Rules are evaluated top-down; audit the first *actual* match for the
    # domains that carry policy guarantees instead of only checking that the
    # rules exist somewhere.
    default_rules = [index for index, rule in enumerate(rules) if rule.startswith("MATCH,")]
    require(
        len(default_rules) == 1 and default_rules[0] == len(rules) - 1,
        "there must be exactly one MATCH rule and it must be last",
    )
    for host, expected in _FIRST_MATCH_EXPECTATIONS.items():
        found = _first_domain_rule(rules, host)
        require(
            found is not None and found[1] == expected,
            f"first match for {host} must be {expected}",
        )
    for category, protected in (("google", "DOMAIN-SUFFIX,chatgpt.com,GPT"),):
        protected_parts = _rule_parts(protected)
        protected_positions = [i for i, rule in enumerate(rules)
                              if len(_rule_parts(rule)) >= 3
                              and _rule_parts(rule)[0].strip().upper() == protected_parts[0]
                              and _rule_parts(rule)[1].strip().lower() == protected_parts[1]
                              and _rule_parts(rule)[2].strip() == protected_parts[2]]
        positions = [i for i, rule in enumerate(rules)
                     if len(_rule_parts(rule)) >= 3
                     and _rule_parts(rule)[0].upper() == "GEOSITE"
                     and _rule_parts(rule)[1].lower() == category]
        if positions:
            require(bool(protected_positions) and min(protected_positions) < min(positions),
                    f"{protected} must precede shadowing GEOSITE,{category} rules")
    for category, target in (("openai", "GPT"), ("tiktok", "VIETNAM"), ("google", "PROXY")):
        positions = [i for i, rule in enumerate(rules)
                     if len(_rule_parts(rule)) >= 3
                     and _rule_parts(rule)[0].strip().upper() == "GEOSITE"
                     and _rule_parts(rule)[1].strip().lower() == category]
        require(bool(positions), f"missing normalized policy anchor GEOSITE,{category},{target}")
        first_parts = _rule_parts(rules[min(positions)])
        require(first_parts[2] == target,
                f"first GEOSITE,{category} rule must target {target}")
    for domain, target in _PROTECTED_SUFFIX_TARGETS.items():
        canonical = f"DOMAIN-SUFFIX,{domain},{target}"
        positions = [i for i, rule in enumerate(rules)
                     if len(_rule_parts(rule)) >= 3
                     and _rule_parts(rule)[0].upper() == "DOMAIN-SUFFIX"
                     and (lambda value: value == domain or value.endswith("." + domain)
                          or domain.endswith("." + value))(_rule_parts(rule)[1].lower())]
        if domain != "google.com":
            require(any(len(_rule_parts(rule)) >= 3
                        and _rule_parts(rule)[0].upper() == "DOMAIN-SUFFIX"
                        and _rule_parts(rule)[1].lower() == domain
                        and _rule_parts(rule)[2] == target for rule in rules),
                    f"missing protected suffix anchor {canonical}")
    for host in _CURSOR_SAMPLE_HOSTS:
        found = _first_domain_rule(rules, host)
        require(found is not None, f"{host} must match a rule")
        require(
            _rule_target(_rule_parts(found[1])) != "DIRECT",
            f"{host} must never be answered by DIRECT",
        )
    # Out-of-sample Cursor subdomains: a ``DOMAIN-SUFFIX,...,CURSOR`` rule must
    # cover *every* host under each Cursor apex, not only the measured samples.
    # A counterexample such as ``unmeasured.cursor.com`` matching a DIRECT (or
    # default) rule means a newly-seen Cursor endpoint would silently leak
    # around the proxied group, so it must first-match CURSOR itself.
    for domain in _cursor_suffix_domains():
        synthetic = f"unmeasured.{domain}"
        found = _first_domain_rule(rules, synthetic)
        require(
            found is not None and _rule_target(_rule_parts(found[1])) == "CURSOR",
            f"out-of-sample Cursor host {synthetic} must route to CURSOR",
        )
    # The Cursor suffix rules must be evaluated before the domestic DIRECT
    # rules; otherwise a top-level ``GEOSITE,cn``/``GEOIP,cn`` that happened to
    # overlap a Cursor address would win and send it DIRECT.
    domestic_rules = [
        rule
        for rule in ("GEOSITE,cn,DIRECT", "GEOIP,cn,DIRECT,no-resolve")
        if rule in rules
    ]
    if domestic_rules:
        first_domestic = min(rules.index(rule) for rule in domestic_rules)
        for rule in CURSOR_RULES:
            if rule in rules:
                require(
                    rules.index(rule) < first_domestic,
                    f"{rule} must precede the domestic DIRECT rules",
                )
    for host in ("www.baidu.com", "example.cn", "www.qq.com"):
        found = _first_domain_rule(rules, host)
        require(
            found is None or found[1].startswith("MATCH,"),
            f"domestic host {host} is shadowed by {found[1] if found else '?'}",
        )
    require("GEOSITE,cn,DIRECT" in rules, "missing domestic GEOSITE,cn,DIRECT rule")
    require(
        "GEOIP,cn,DIRECT,no-resolve" in rules,
        "missing domestic GEOIP,cn,DIRECT,no-resolve rule",
    )
    require(
        rules.index("GEOSITE,cn,DIRECT") < len(rules) - 1,
        "GEOSITE,cn,DIRECT must be a matching rule, not the default route",
    )
    # Kernel-semantics audit of the whole list: the checks below assume only
    # the allowlisted heads can appear, so this runs before any group audit.
    _audit_rules(rules, _groups(document), require)

    provider = (document.get("proxy-providers") or {}).get(PROVIDER_NAME)
    require(isinstance(provider, dict), f"missing proxy provider '{PROVIDER_NAME}'")
    require(bool(provider.get("path")), "provider path must be kept (offline cache fallback)")
    groups = _groups(document)
    provider_group_sources = [PROVIDER_NAME]

    # ---- group member sources ------------------------------------------
    known_providers = {
        PROVIDER_NAME,
        VALID_PROVIDER_NAME,
        "source1-local",
        CURSOR_AGENTN_VALID_PROVIDER,
        *cursor_provider_names(),
        *cursor_web_provider_names(),
    }
    allowed_provider_types = {"http", "file"}
    declared = document.get("proxy-providers") or {}
    for provider_name, payload in declared.items():
        require(
            provider_name in known_providers,
            f"unexpected proxy provider {provider_name!r} (only the declared sources "
            "may feed the policy groups)",
        )
        require(isinstance(payload, dict), f"provider {provider_name} must be a mapping")
        require(
            payload.get("type") in allowed_provider_types,
            f"provider {provider_name} must be an http or file provider",
        )
        require(
            not payload.get("payload") and not payload.get("proxies"),
            f"provider {provider_name} must not inline nodes (payload/proxies)",
        )
    known_members = set(groups) | {"DIRECT", FAIL_CLOSED_MEMBER}
    for name, group in groups.items():
        require(
            group.get("type") in ("select", "fallback", "url-test"),
            f"{name} must be a select/fallback/url-test group",
        )
        require(
            not group.get("include-all"),
            f"{name} must not include every provider (include-all)",
        )
        require(
            not group.get("include-all-proxies"),
            f"{name} must not include every provider node (include-all-proxies)",
        )
        require(
            not group.get("include-all-providers"),
            f"{name} must not include every provider (include-all-providers)",
        )
        members = group.get("proxies") or []
        require(isinstance(members, list), f"{name} proxies must be a list")
        for member in members:
            require(
                isinstance(member, str) and member in known_members,
                f"{name} references an unknown member {member!r}",
            )
        for provider_name in group.get("use") or []:
            require(
                provider_name in known_providers,
                f"{name} draws from an unknown provider {provider_name!r}",
            )
            # A *known* name is not enough: the provider must be actually
            # declared for this render (``node-valid``/``source1-local`` exist
            # only in their modes).  Otherwise a group would draw from a
            # provider mihomo cannot resolve and the whole config fails to load.
            require(
                provider_name in declared,
                f"{name} draws from an undeclared provider {provider_name!r}",
            )
    # The optional AgentN valid-node pool exists exactly when it is enabled and
    # may only feed the three CURSOR-AGENTN regional leaves.
    require(
        (CURSOR_AGENTN_VALID_PROVIDER in declared) == valid_nodes,
        f"{CURSOR_AGENTN_VALID_PROVIDER} must be declared exactly when valid nodes are enabled",
    )
    agentn_valid_leaves = {
        f"{CURSOR_AGENTN_GROUP}-US",
        f"{CURSOR_AGENTN_GROUP}-JP",
        f"{CURSOR_AGENTN_GROUP}-OTHER",
    }
    for name, group in groups.items():
        if CURSOR_AGENTN_VALID_PROVIDER in (group.get("use") or []):
            require(
                name in agentn_valid_leaves,
                f"{CURSOR_AGENTN_VALID_PROVIDER} may only feed the {CURSOR_AGENTN_GROUP} regional leaves",
            )
    supplement = document["proxy-providers"].get("source1-local")
    if supplement is not None:
        require(isinstance(supplement, dict), "source 1 supplement must be a mapping")
        require(supplement.get("type") == "file" and bool(supplement.get("path")),
                "source 1 supplement must use a local file")
        provider_group_sources.append("source1-local")
    if valid_nodes:
        valid_provider = document["proxy-providers"].get(VALID_PROVIDER_NAME)
        require(isinstance(valid_provider, dict), f"missing file provider '{VALID_PROVIDER_NAME}'")
        require(valid_provider.get("type") == "file",
                f"{VALID_PROVIDER_NAME} must be a file provider")
        require(valid_provider.get("path") == VALID_PROVIDER_PATH,
                f"{VALID_PROVIDER_NAME} path must be {VALID_PROVIDER_PATH}")
        valid_health = valid_provider.get("health-check") or {}
        require(valid_health.get("enable") is True,
                f"{VALID_PROVIDER_NAME} health-check must be enabled")
    interval = provider.get("interval")
    require(
        isinstance(interval, int) and interval >= PROVIDER_MIN_INTERVAL,
        f"provider interval must be at least {PROVIDER_MIN_INTERVAL} seconds",
    )
    health_check = provider.get("health-check") or {}
    require(health_check.get("enable") is True, "provider health-check must be enabled")
    require(
        health_check.get("interval") == PROVIDER_HEALTHCHECK_INTERVAL,
        f"provider health-check interval must be {PROVIDER_HEALTHCHECK_INTERVAL}",
    )
    require(
        health_check.get("timeout") == PROVIDER_HEALTHCHECK_TIMEOUT,
        f"provider health-check timeout must be {PROVIDER_HEALTHCHECK_TIMEOUT}",
    )
    require(
        health_check.get("lazy") is PROVIDER_HEALTHCHECK_LAZY,
        "provider health-check must not be lazy (lazy defers the 60 s contract)",
    )

    require(
        profile.get("store-selected") is False,
        "profile.store-selected must be false (no remembered dead node)",
    )

    require("CODEBUDDY" in groups, "missing proxy group CODEBUDDY")
    # ---- CURSOR: one dedicated provider per endpoint --------------------
    # The endpoint probe cadence/timeout/status lives on the provider (mihomo
    # runs one ticker per provider).  The group only names that provider and
    # the leading REJECT; any group-level probe field would be silently ignored
    # (same url) or register a second, slower ticker at the provider's cadence,
    # so their absence is part of the contract.
    cursor_paths: dict[str, str] = {}
    for name, (url, status, probe_interval) in CURSOR_PROBES.items():
        provider_name, _file = CURSOR_PROVIDERS[name]
        group = groups.get(name)
        require(isinstance(group, dict), f"missing proxy group {name}")
        leaves = [f"{name}-US", f"{name}-JP", f"{name}-OTHER"]
        require(group.get("type") == "fallback", f"{name} must be a region-priority fallback")
        require(group.get("proxies") == [FAIL_CLOSED_MEMBER, *leaves], f"{name} must begin with REJECT and list regional leaves only")
        require("DIRECT" not in (group.get("proxies") or []), f"{name} must never contain DIRECT")
        require("use" not in group, f"{name} must not expose raw provider nodes")
        require("filter" not in group, f"{name} must not carry a group-level filter")
        require(group.get("url") == url, f"{name} probe URL drifted")
        require(group.get("expected-status") == status, f"{name} probe status drifted")
        require(group.get("empty-fallback") == "REJECT", f"{name} must reject an empty pool")
        if name == CURSOR_AGENTN_GROUP and valid_nodes:
            require(
                group.get("interval") == CURSOR_AGENTN_PROBE_INTERVAL,
                f"{name} probe interval must be {CURSOR_AGENTN_PROBE_INTERVAL} "
                "when the valid pool is attached",
            )
            require(group.get("timeout") == 8000, f"{name} probe timeout must be 8000")
            require(group.get("lazy") is False, f"{name} probe must not be lazy")
        else:
            for key in ("interval", "timeout", "lazy"):
                require(key not in group, f"{name} must not carry a group-level {key}")
        expected_leaf_use = [provider_name]
        if name == CURSOR_AGENTN_GROUP and valid_nodes:
            expected_leaf_use.append(CURSOR_AGENTN_VALID_PROVIDER)
        for leaf, region in zip(leaves, ("US", "JP", "OTHER")):
            leaf_group = groups.get(leaf)
            require(isinstance(leaf_group, dict), f"missing hidden regional leaf {leaf}")
            require(leaf_group.get("type") == "fallback", f"{leaf} must be fallback")
            require(leaf_group.get("hidden") is True, f"{leaf} must be hidden")
            require(leaf_group.get("url") == url, f"{leaf} probe URL drifted")
            require(leaf_group.get("expected-status") == status, f"{leaf} probe status drifted")
            require(leaf_group.get("interval") == 300, f"{leaf} probe interval drifted")
            require(leaf_group.get("timeout") == 8000, f"{leaf} probe timeout drifted")
            require(leaf_group.get("lazy") is False, f"{leaf} probe lazy drifted")
            require(leaf_group.get("max-failed-times") == 3, f"{leaf} max-failed-times drifted")
            require(leaf_group.get("use") == expected_leaf_use, f"{leaf} must use {expected_leaf_use}")
            require(leaf_group.get("proxies") == [FAIL_CLOSED_MEMBER], f"{leaf} must lead with REJECT")
            require(leaf_group.get("empty-fallback") == "REJECT", f"{leaf} must reject an empty pool")
            expected_filter = REGION_FILTERS[region] if region != "OTHER" else CURSOR_OTHER_FILTER
            require(leaf_group.get("filter") == expected_filter, f"{leaf} region filter drifted")
            if region == "OTHER":
                require(leaf_group.get("exclude-filter") == CURSOR_OTHER_EXCLUDE, f"{leaf} must exclude US and JP")
            else:
                require("exclude-filter" not in leaf_group, f"{leaf} must not exclude another region")

        cursor = declared.get(provider_name)
        require(isinstance(cursor, dict), f"missing cursor provider '{provider_name}'")
        require(cursor.get("type") == "http", f"{provider_name} must be an http provider")
        require(
            cursor.get("override") == {"skip-cert-verify": False},
            f"{provider_name} must force certificate verification",
        )
        require(
            cursor.get("url") == provider.get("url"),
            f"{provider_name} must fetch the same subscription",
        )
        require(
            cursor.get("filter") == policy.CURSOR_ORDER_FILTER,
            f"{provider_name} must order US -> JP -> other regions",
        )
        cursor_paths[provider_name] = str(cursor.get("path") or "")
        require(bool(cursor_paths[provider_name]), f"{provider_name} path is missing")
        require(
            cursor.get("interval") == provider.get("interval"),
            f"{provider_name} refresh interval must match the subscription provider",
        )
        probe = cursor.get("health-check") or {}
        require(probe.get("enable") is True, f"{provider_name} health-check must be enabled")
        require(probe.get("url") == url, f"{provider_name} probe url must be {url}")
        require(
            str(probe.get("expected-status")) == str(status),
            f"{provider_name} expected-status must be {status}",
        )
        require(
            probe.get("interval") == probe_interval,
            f"{provider_name} probe interval must be {probe_interval}",
        )
        require(probe.get("timeout") == 8000, f"{provider_name} probe timeout must be 8000")
        require(probe.get("lazy") is False, f"{provider_name} probe must not be lazy")
        if name == CURSOR_AGENTN_GROUP and valid_nodes:
            agentn_valid = declared.get(CURSOR_AGENTN_VALID_PROVIDER)
            require(
                isinstance(agentn_valid, dict),
                f"missing file provider '{CURSOR_AGENTN_VALID_PROVIDER}'",
            )
            require(
                agentn_valid.get("type") == "file",
                f"{CURSOR_AGENTN_VALID_PROVIDER} must be a file provider",
            )
            require(
                agentn_valid.get("path") == VALID_PROVIDER_PATH,
                f"{CURSOR_AGENTN_VALID_PROVIDER} path must be {VALID_PROVIDER_PATH}",
            )
            require(
                agentn_valid.get("interval") == PROVIDER_HEALTHCHECK_INTERVAL,
                f"{CURSOR_AGENTN_VALID_PROVIDER} polls every "
                f"{PROVIDER_HEALTHCHECK_INTERVAL} seconds",
            )
            require(
                agentn_valid.get("override")
                == {
                    "skip-cert-verify": False,
                    "additional-suffix": CURSOR_AGENTN_VALID_SUFFIX,
                },
                f"{CURSOR_AGENTN_VALID_PROVIDER} must force certificate verification "
                "and rename its members",
            )
            agentn_probe = agentn_valid.get("health-check") or {}
            require(
                agentn_probe.get("enable") is True,
                f"{CURSOR_AGENTN_VALID_PROVIDER} health-check must be enabled",
            )
            require(
                agentn_probe.get("url") == url,
                f"{CURSOR_AGENTN_VALID_PROVIDER} probe url must be {url}",
            )
            require(
                str(agentn_probe.get("expected-status")) == str(status),
                f"{CURSOR_AGENTN_VALID_PROVIDER} expected-status must be {status}",
            )
            require(
                agentn_probe.get("interval") == PROVIDER_HEALTHCHECK_INTERVAL,
                f"{CURSOR_AGENTN_VALID_PROVIDER} probe interval must be "
                f"{PROVIDER_HEALTHCHECK_INTERVAL}",
            )
            require(
                agentn_probe.get("timeout") == 8000,
                f"{CURSOR_AGENTN_VALID_PROVIDER} probe timeout must be 8000",
            )
            require(
                agentn_probe.get("lazy") is False,
                f"{CURSOR_AGENTN_VALID_PROVIDER} probe must not be lazy",
            )
    require(
        len(set(cursor_paths.values())) == len(cursor_paths),
        "each cursor provider needs its own cache file",
    )
    require(
        str(provider.get("path")) not in set(cursor_paths.values()),
        "a cursor provider must not share the subscription provider's cache file",
    )

    # ---- Separate probe results for the Cursor homepage and sign-in ----
    web_url, web_status, _web_probe = CURSOR_PROBES["CURSOR"]
    declared_web = {name for name, _suffix in CURSOR_WEB_PROVIDERS if name in declared}
    expected_web = set()
    if VALID_PROVIDER_NAME in declared:
        expected_web.add(CURSOR_WEB_VALID_PROVIDER)
    if "source1-local" in declared:
        expected_web.add(CURSOR_WEB_SOURCE1_PROVIDER)
    require(
        declared_web == expected_web,
        "cursor-web providers must exist exactly when their base pools are declared",
    )
    web_use = cursor_web_leaf_use(
        valid_nodes=VALID_PROVIDER_NAME in declared,
        source1_supplement="source1-local" in declared,
    )
    require(
        groups.get(CURSOR_AUTH_GROUP) == _cursor_auth_group(web_use),
        f"{CURSOR_AUTH_GROUP} must use the auth endpoint and approved Cursor providers",
    )
    web_group = groups.get(CURSOR_WEB_GROUP)
    require(isinstance(web_group, dict), f"missing proxy group {CURSOR_WEB_GROUP}")
    require(web_group.get("type") == "fallback", f"{CURSOR_WEB_GROUP} must be fallback")
    require(
        web_group.get("proxies") == [FAIL_CLOSED_MEMBER, *CURSOR_WEB_LEAVES],
        f"{CURSOR_WEB_GROUP} must begin with REJECT and list US -> JP -> OTHER leaves",
    )
    require(
        "DIRECT" not in (web_group.get("proxies") or []),
        f"{CURSOR_WEB_GROUP} must never contain DIRECT",
    )
    require("use" not in web_group, f"{CURSOR_WEB_GROUP} must not expose raw provider nodes")
    require("filter" not in web_group, f"{CURSOR_WEB_GROUP} must not carry a group-level filter")
    require(web_group.get("url") == web_url, f"{CURSOR_WEB_GROUP} probe URL drifted")
    require(web_group.get("expected-status") == web_status, f"{CURSOR_WEB_GROUP} probe status drifted")
    require(
        web_group.get("interval") == CURSOR_WEB_PROBE_INTERVAL,
        f"{CURSOR_WEB_GROUP} probe interval must be {CURSOR_WEB_PROBE_INTERVAL}",
    )
    require(web_group.get("timeout") == 8000, f"{CURSOR_WEB_GROUP} probe timeout must be 8000")
    require(web_group.get("lazy") is False, f"{CURSOR_WEB_GROUP} probe must not be lazy")
    require(
        web_group.get("max-failed-times") == 3,
        f"{CURSOR_WEB_GROUP} max-failed-times must be 3",
    )
    require(web_group.get("empty-fallback") == "REJECT", f"{CURSOR_WEB_GROUP} must reject an empty pool")
    for leaf, region in zip(CURSOR_WEB_LEAVES, ("US", "JP", "OTHER")):
        leaf_group = groups.get(leaf)
        require(isinstance(leaf_group, dict), f"missing hidden regional leaf {leaf}")
        require(leaf_group.get("type") == "fallback", f"{leaf} must be fallback")
        require(leaf_group.get("hidden") is True, f"{leaf} must be hidden")
        require(leaf_group.get("url") == web_url, f"{leaf} probe URL drifted")
        require(leaf_group.get("expected-status") == web_status, f"{leaf} probe status drifted")
        require(leaf_group.get("interval") == 300, f"{leaf} probe interval drifted")
        require(leaf_group.get("timeout") == 8000, f"{leaf} probe timeout drifted")
        require(leaf_group.get("lazy") is False, f"{leaf} probe lazy drifted")
        require(leaf_group.get("max-failed-times") == 3, f"{leaf} max-failed-times drifted")
        require(leaf_group.get("use") == web_use, f"{leaf} must use {web_use}")
        require(leaf_group.get("proxies") == [FAIL_CLOSED_MEMBER], f"{leaf} must lead with REJECT")
        require(leaf_group.get("empty-fallback") == "REJECT", f"{leaf} must reject an empty pool")
        expected_filter = REGION_FILTERS[region] if region != "OTHER" else CURSOR_OTHER_FILTER
        require(leaf_group.get("filter") == expected_filter, f"{leaf} region filter drifted")
        if region == "OTHER":
            require(leaf_group.get("exclude-filter") == CURSOR_OTHER_EXCLUDE, f"{leaf} must exclude US and JP")
        else:
            require("exclude-filter" not in leaf_group, f"{leaf} must not exclude another region")

    web_provider_paths = {CURSOR_WEB_VALID_PROVIDER: VALID_PROVIDER_PATH}
    if "source1-local" in declared:
        web_provider_paths[CURSOR_WEB_SOURCE1_PROVIDER] = str(
            (declared.get("source1-local") or {}).get("path") or ""
        )
    for provider_name, _suffix in CURSOR_WEB_PROVIDERS:
        if provider_name not in declared_web:
            continue
        payload = declared.get(provider_name)
        require(isinstance(payload, dict), f"missing cursor-web provider '{provider_name}'")
        require(payload.get("type") == "file", f"{provider_name} must be a file provider")
        require(
            payload.get("path") == web_provider_paths[provider_name],
            f"{provider_name} must reference the existing base pool file",
        )
        require(
            payload.get("interval") == PROVIDER_HEALTHCHECK_INTERVAL,
            f"{provider_name} polls every {PROVIDER_HEALTHCHECK_INTERVAL} seconds",
        )
        probe = payload.get("health-check") or {}
        require(probe.get("enable") is True, f"{provider_name} health-check must be enabled")
        require(probe.get("url") == web_url, f"{provider_name} probe url must be {web_url}")
        require(
            str(probe.get("expected-status")) == str(web_status),
            f"{provider_name} expected-status must be {web_status}",
        )
        require(probe.get("timeout") == 8000, f"{provider_name} probe timeout must be 8000")
        require(probe.get("lazy") is False, f"{provider_name} probe must not be lazy")

    require(
        groups["CODEBUDDY"].get("proxies", [None])[0] == "DIRECT",
        "CODEBUDDY must list DIRECT first",
    )
    for group_name, pattern in policy.expected_filters().items():
        require(group_name in groups, f"missing region subgroup {group_name}")
        require(
            groups[group_name].get("filter") == pattern,
            f"{group_name} filter drifted from the network-ops ruling",
        )
        require(
            groups[group_name].get("type") == "fallback",
            f"{group_name} must be a fallback group",
        )
        require(
            groups[group_name].get("use") == provider_group_sources,
            f"{group_name} must draw from the '{PROVIDER_NAME}' provider",
        )

    # ---- macOS-only group invariants ----------------------------------
    proxy = groups.get("PROXY")
    require(isinstance(proxy, dict), "missing proxy group PROXY")
    require(proxy.get("type") == "select", "PROXY must stay a select group")
    require("use" not in proxy, "PROXY must not list raw provider nodes (no use)")
    require(proxy.get("proxies") == PROXY_MEMBERS, f"PROXY must list {PROXY_MEMBERS}")

    us_fast = groups.get("US-FAST")
    require(isinstance(us_fast, dict), "missing proxy group US-FAST")
    require(us_fast.get("type") == "fallback", "US-FAST must be a fallback group")
    require(
        us_fast.get("use") == ([VALID_PROVIDER_NAME] if valid_nodes else provider_group_sources),
        "US-FAST must use the " + ("valid-node" if valid_nodes else "subscription") + " provider",
    )
    require(us_fast.get("filter") == US_FILTER, "US-FAST filter must be the strict US filter")
    require(us_fast.get("url") == US_FAST_URL, f"US-FAST url must be {US_FAST_URL}")
    require(us_fast.get("interval") == 180, "US-FAST interval must be 180")
    require(us_fast.get("timeout") == 5000, "US-FAST timeout must be 5000")
    require(us_fast.get("lazy") is False, "US-FAST must not be lazy")
    require(us_fast.get("max-failed-times") == 3, "US-FAST max-failed-times must be 3")

    for name, region in (("GPT-US", "US"), ("GPT-SG", "SG"), ("GPT-JP", "JP")):
        group = groups.get(name)
        require(isinstance(group, dict), f"missing proxy group {name}")
        require(group.get("type") == "fallback", f"{name} must be a fallback group")
        require(group.get("use") == provider_group_sources, f"{name} must use the provider")
        require(
            group.get("filter") == REGION_FILTERS[region],
            f"{name} filter must be the strict {region} filter",
        )
        require(group.get("url") == GPT_URL, f"{name} url must be {GPT_URL}")
        require(group.get("expected-status") == 200, f"{name} expected-status must be 200")
        require(group.get("interval") == 300, f"{name} interval must be 300")
        require(group.get("timeout") == 8000, f"{name} timeout must be 8000")
        require(group.get("lazy") is False, f"{name} must not be lazy")
        require(group.get("max-failed-times") == 3, f"{name} max-failed-times must be 3")

    gpt = groups.get("GPT")
    require(isinstance(gpt, dict), "missing proxy group GPT")
    if valid_nodes:
        require(gpt.get("type") == "select",
                "assignment mode requires GPT to be a select group (stability entry)")
        require(gpt.get("use") == [VALID_PROVIDER_NAME],
                f"assignment mode GPT must draw from '{VALID_PROVIDER_NAME}'")
        require(gpt.get("proxies") == [FAIL_CLOSED_MEMBER],
                "assignment mode GPT must start on the built-in REJECT fallback")
    else:
        require(gpt.get("type") == "fallback", "GPT must be a fallback group")
        require(gpt.get("proxies") == GPT_MEMBERS, f"GPT must list {GPT_MEMBERS}")
        require(gpt.get("url") == GPT_URL, f"GPT url must be {GPT_URL}")
        require(gpt.get("interval") == 300, "GPT interval must be 300")
        require(gpt.get("max-failed-times") == 3, "GPT max-failed-times must be 3")

    grokbot_sources = [VALID_PROVIDER_NAME] if valid_nodes else provider_group_sources
    for name, (url, status) in GROKBOT_PROBES.items():
        group = groups.get(name)
        require(isinstance(group, dict), f"missing proxy group {name}")
        if valid_nodes:
            # Assignment mode: the verified selector the pipeline pins.
            require(group.get("type") == "select", f"{name} must be the verified selector")
            require(
                group.get("proxies") == [FAIL_CLOSED_MEMBER],
                f"{name} must cold-load on {FAIL_CLOSED_MEMBER}",
            )
            require(
                "url" not in group and "empty-fallback" not in group,
                f"{name} selector must not fall back to its own probe",
            )
        else:
            require(group.get("type") == "fallback", f"{name} must be a fallback group")
            require(
                "proxies" not in group,
                f"{name} must use individual provider nodes",
            )
            require(
                group.get("empty-fallback") == "REJECT",
                f"{name} must reject an empty pool",
            )
            require(group.get("url") == url, f"{name} url must be {url}")
            require(
                group.get("expected-status") == status,
                f"{name} expected-status changed",
            )
            require(group.get("interval") == 300, f"{name} interval must be 300")
            require(group.get("timeout") == 8000, f"{name} timeout must be 8000")
            require(group.get("lazy") is False, f"{name} must not be lazy")
            require(
                group.get("max-failed-times") == 3,
                f"{name} max-failed-times must be 3",
            )
        require(group.get("use") == grokbot_sources, f"{name} provider list changed")
    for name in ("GROKBOT-US", "GROKBOT-SG", "GROKBOT-JP"):
        subgroup = groups.get(name)
        require(isinstance(subgroup, dict), f"missing proxy group {name}")
        require(subgroup.get("url") == GROKBOT_URL, f"{name} url must be {GROKBOT_URL}")
        require(subgroup.get("expected-status") == 200, f"{name} expected-status must be 200")
        require(subgroup.get("interval") == 300, f"{name} interval must be 300")
        require(subgroup.get("timeout") == 8000, f"{name} timeout must be 8000")
        require(subgroup.get("lazy") is False, f"{name} must not be lazy")
        require(subgroup.get("max-failed-times") == 3, f"{name} max-failed-times must be 3")

    order = [
        group.get("name")
        for group in document.get("proxy-groups") or []
        if isinstance(group, dict)
    ]
    positions = [order.index(name) for name in (*GPT_MEMBERS, "GPT") if name in order]
    require(
        len(positions) == 4 and positions == sorted(positions),
        "GPT subgroups must appear as GPT-US, GPT-SG, GPT-JP, GPT",
    )

    global_group = groups.get("GLOBAL")
    require(isinstance(global_group, dict), "missing proxy group GLOBAL")
    require("GPT" in (global_group.get("proxies") or []), "GLOBAL must include GPT")
    require("GROKBOT" in (global_group.get("proxies") or []), "GLOBAL must include GROKBOT")

    for rule in GROKBOT_RULES:
        require(rule in rules, f"missing rule {rule}")
    grokbot_rule_index = max(rules.index(rule) for rule in GROKBOT_RULES)
    cn_index = next(
        (i for i, rule in enumerate(rules) if rule.startswith("GEOSITE,cn,")),
        len(rules),
    )
    require(
        grokbot_rule_index < cn_index,
        "GROKBOT rules must precede the GEOSITE,cn direct rule",
    )

    cursor_rule_index = next(
        (i for i, rule in enumerate(rules) if rule.startswith("DOMAIN-SUFFIX,") and rule.endswith(",CURSOR")),
        len(rules),
    )
    require(grokbot_rule_index < cursor_rule_index, "GROKBOT rules must precede the CURSOR rules")

    for rule in CURSOR_EXACT_RULES:
        require(rule in rules, f"missing rule {rule}")
    cursor_exact_index = max(rules.index(rule) for rule in CURSOR_EXACT_RULES)
    require(
        cursor_exact_index < cursor_rule_index,
        "exact api5 DOMAIN rules must precede the CURSOR suffix/broad rules",
    )

    # The exact homepage rule sits between the backend exact rules and the
    # broad Cursor suffix rule.  A second copy, a www variant or a late
    # position would silently change which hosts use the browser pool.
    require(rules.count(CURSOR_WEB_RULE) == 1, f"{CURSOR_WEB_RULE} must appear exactly once")
    web_rule_index = rules.index(CURSOR_WEB_RULE)
    for rule in ("DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP", "DOMAIN,api.origin.cursor.com,GROKBOT-ORIGIN"):
        require(rule in rules, f"missing rule {rule}")
        require(rules.index(rule) < web_rule_index, f"{rule} must precede {CURSOR_WEB_RULE}")
    require(
        web_rule_index < cursor_rule_index,
        f"{CURSOR_WEB_RULE} must precede the CURSOR suffix rules",
    )
    for rule in CURSOR_AUTH_RULES:
        require(rules.count(rule) == 1, f"{rule} must appear exactly once")
        require(rules.index(rule) < cursor_rule_index, f"{rule} must precede the CURSOR suffix rules")

    gpt_positions = []
    for rule in GPT_RULES:
        expected = _rule_parts(rule)
        positions = [i for i, current in enumerate(rules)
                     if len(_rule_parts(current)) >= 3
                     and _rule_parts(current)[0].strip().upper() == expected[0].upper()
                     and _rule_parts(current)[1].strip().lower() == expected[1].lower()
                     and _rule_parts(current)[2].strip() == expected[2].strip()]
        require(bool(positions), f"missing rule {rule}")
        gpt_positions.extend(positions)
    gpt_rule_index = min(gpt_positions)
    early = [
        index
        for index, rule in enumerate(rules)
        if rule.endswith(",US-FAST") or rule.endswith(",PROXY")
    ]
    require(
        not early or gpt_rule_index < min(early),
        "GPT rules must precede every US-FAST/PROXY rule",
    )

    if mode == "tun":
        require(
            dns.get("fake-ip-range") == FAKE_IP_RANGE,
            f"TUN fake-ip-range must be {FAKE_IP_RANGE} (Nextin owns 198.18.0.0/16)",
        )
        require(
            not _in_cidr(str(dns.get("fake-ip-range", "")), "198.18.0.0/16"),
            "fake-ip-range must not overlap Nextin's 198.18.0.0/16",
        )


def provider_node_names(text: str) -> list[str]:
    """Node names from a converted provider file (``proxies[].name``)."""
    yaml = _yaml()
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        return []
    names: list[str] = []
    for item in document.get("proxies") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return names


def group_specs(text: str) -> list[dict[str, Any]]:
    """Name/type/filter/proxies of every rendered proxy group (read-only).

    ``groups`` (the diagnostic command) consumes this; it renders and writes
    nothing.  ``uses_provider`` marks the groups using the main subscription whose
    ``filter`` decides which region pool they draw from.  ``filter`` is the
    effective membership filter: the group's own filter when it has one, else
    the ordered filter of its (single) provider. CURSOR routing uses hidden
    region leaves, so its visible parent groups do not consume providers.
    """
    yaml = _yaml()
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        return []
    provider_filters = {
        name: payload.get("filter")
        for name, payload in (document.get("proxy-providers") or {}).items()
        if isinstance(payload, dict) and isinstance(payload.get("filter"), str)
    }
    provider_urls = {}
    for name, payload in (document.get("proxy-providers") or {}).items():
        if isinstance(payload, dict):
            health = payload.get("health-check")
            if isinstance(health, dict) and isinstance(health.get("url"), str):
                provider_urls[name] = health["url"]
    declared_providers = document.get("proxy-providers") or {}
    specs: list[dict[str, Any]] = []
    for group in document.get("proxy-groups") or []:
        if not (isinstance(group, dict) and isinstance(group.get("name"), str)):
            continue
        uses = [str(item) for item in group.get("use") or []]
        if isinstance(group.get("filter"), str):
            effective_filter = group["filter"]
        elif uses and all(use in provider_filters for use in uses):
            effective_filter = "`".join(provider_filters[use] for use in uses)
        else:
            effective_filter = None
        specs.append(
            {
                "name": group["name"],
                "type": str(group.get("type", "")),
                "url": group.get("url") if isinstance(group.get("url"), str) and group.get("url") else (next((provider_urls[use] for use in uses if provider_urls.get(use)), "https://www.gstatic.com/generate_204") if uses else ("https://www.gstatic.com/generate_204" if group.get("proxies") else None)),
                "url_by_provider": {use: provider_urls.get(use, "https://www.gstatic.com/generate_204") for use in uses},
                "use": uses,
                "filter": effective_filter,
                "proxies": [str(item) for item in group.get("proxies") or []],
                "uses_provider": any(item in declared_providers for item in uses),
                "uses_supplement": "source1-local" in uses,
            }
        )
    return specs


def load_convert_module(path: str):
    """Import ``convert_sub.py`` by path (never copied into this package)."""
    spec = importlib.util.spec_from_file_location("mpm_convert_sub", path)
    if spec is None or spec.loader is None:
        raise RenderError(f"cannot load subscription converter: {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise RenderError(
            f"subscription converter failed to load: {type(exc).__name__}"
        ) from exc
    return module


def convert_provider(
    url: str,
    destination: str,
    *,
    module,
    timeout: int = SUBSCRIPTION_TIMEOUT_SECONDS,
    user_agent: str | None = None,
) -> list[str]:
    """Fetch + convert a subscription and write the provider atomically.

    The conversion itself is ``scripts/convert_sub.py``; nothing is
    re-implemented here.  Returned names feed the policy check.
    """
    agent = user_agent or getattr(module, "DEFAULT_USER_AGENT", "ClashMeta/1.18.0")
    try:
        content = module.fetch_subscription(url, timeout, agent)
        proxies, _stats = module.convert_content(content)
        merged = module.merge_proxies(proxies)
    except Exception as exc:
        detail = HOST.text(str(exc))[:200]
        raise RenderError(f"subscription conversion failed: {detail}") from exc
    if not merged:
        raise RenderError("subscription produced no usable nodes")
    # Certificate revocation must never be disabled: a converter pass-through
    # of ``skip-cert-verify`` would let a MITM-terminated node be dialed.
    for index, proxy in enumerate(merged):
        if proxy.get("skip-cert-verify"):
            raise RenderError(
                f"node #{index + 1} disables certificate verification "
                "(skip-cert-verify); refusing"
            )
    text = module.to_yaml(merged)
    write_atomic(destination, text, mode=0o600)
    return [str(proxy["name"]) for proxy in merged if proxy.get("name")]


def required_geodata(text: str) -> tuple[str, ...]:
    """Geo database files mihomo loads from its ``-d`` directory.

    ``geodata-mode: true`` (the production template) makes mihomo read
    ``GeoIP.dat`` and ``GeoSite.dat`` from its home directory (``-d``).  When
    either is missing mihomo downloads it, which is exactly what a static
    validation must not do on a host with no outbound access.
    """
    yaml = _yaml()
    document = yaml.safe_load(text)
    if isinstance(document, dict) and document.get("geodata-mode"):
        return GEODATA_FILES
    return ()


def ensure_geodata(text: str, home_dir: str) -> None:
    """Fail closed before ``mihomo -t`` instead of letting mihomo download."""
    missing = [
        name
        for name in required_geodata(text)
        if not os.path.isfile(os.path.join(home_dir, name))
    ]
    if not missing:
        return
    raise RenderError(
        "geo database missing from the mihomo home directory "
        f"({home_dir}): {', '.join(missing)}; put GeoIP.dat and GeoSite.dat next to "
        "the binary given to MPM_MIHOMO_BINARY (the installer copies them into the "
        "mihomo home, i.e. the -d directory) - mihomo -t must not download them"
    )


def parse_kernel_version(text: str) -> tuple[int, int, int] | None:
    """``Mihomo Meta v1.19.34 ...`` -> ``(1, 19, 34)``; ``None`` otherwise."""
    match = _KERNEL_VERSION_RE.search(text or "")
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def parse_controller_version(text: str) -> tuple[int, int, int] | None:
    """Controller ``/version`` value (``1.19.34`` or ``v1.19.34``) -> tuple."""
    match = _CONTROLLER_VERSION_RE.fullmatch(str(text or "").strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def require_kernel_capability(binary: str, executor: Executor) -> tuple[int, int, int]:
    """Refuse deployment on kernels without the fail-closed group contract.

    The contract this project relies on: ``empty-fallback: REJECT`` for an
    empty provider pool and ``proxies[0]`` fallback for an all-dead pool.  Older
    builds returned COMPATIBLE for the empty pool; the REJECT-first member
    ordering was verified on the pinned v1.19.34 kernel.  A single ``-v`` query
    is used - no network, no config execution.
    """
    result = executor.run([binary, "-v"], timeout=10)
    if not result.ok:
        raise RenderError(
            f"cannot determine mihomo version (exit={result.returncode}); refusing to deploy"
        )
    version = parse_kernel_version(result.stdout + "\n" + result.stderr)
    if version is None:
        raise RenderError("unrecognised mihomo version output; refusing to deploy")
    if version < MIN_SUPPORTED_MIHOMO:
        required = ".".join(str(part) for part in MIN_SUPPORTED_MIHOMO)
        found = ".".join(str(part) for part in version)
        raise RenderError(
            f"mihomo {found} lacks the required empty/all-dead REJECT capability "
            f"(need >= {required}); refusing to deploy"
        )
    return version


def validate(
    binary: str,
    config_path: str,
    home_dir: str,
    executor: Executor,
    *,
    check_kernel: bool = True,
) -> None:
    """Static ``mihomo -t`` validation; a failure never replaces the live config.

    The kernel capability gate runs first, so a config can never be validated
    (and then installed) for a binary that lacks the empty/all-dead REJECT
    semantics the rendered groups rely on - ``mihomo -t`` alone would accept
    the same file on an older build.  ``check_kernel=False`` is only for a
    caller that already ran the same gate itself (``lifecycle.configure``).
    """
    if check_kernel:
        require_kernel_capability(binary, executor)
    result = executor.run([binary, "-t", "-f", config_path, "-d", home_dir])
    if not result.ok:
        raise RenderError(
            f"mihomo -t rejected the rendered config (exit={result.returncode})"
        )


__all__ = [
    "ARK_RULE",
    "CODEBUDDY_RULE",
    "CONTROLLER_PORT",
    "CURSOR_EXACT_RULES",
    "CURSOR_PROBES",
    "CURSOR_PROVIDERS",
    "CURSOR_RULES",
    "CURSOR_WEB_GROUP",
    "CURSOR_WEB_LEAVES",
    "CURSOR_WEB_PROBE_INTERVAL",
    "CURSOR_WEB_RULE",
    "DNS_PORT",
    "FAKE_IP_RANGE",
    "FAIL_CLOSED_MEMBER",
    "GEODATA_FILES",
    "GLOBAL_MEMBERS",
    "GPT_MEMBERS",
    "GPT_RULES",
    "GPT_URL",
    "GROKBOT_RULES",
    "GROKBOT_URL",
    "JINRITEMAI_RULE",
    "MIXED_PORT",
    "MIN_SUPPORTED_MIHOMO",
    "MODES",
    "PROVIDER_HEALTHCHECK_INTERVAL",
    "PROVIDER_HEALTHCHECK_LAZY",
    "PROVIDER_HEALTHCHECK_TIMEOUT",
    "PROVIDER_MIN_INTERVAL",
    "PROVIDER_NAME",
    "PROXY_MEMBERS",
    "REGION_FILTERS",
    "RenderError",
    "SUBSCRIPTION_TIMEOUT_SECONDS",
    "SUPERBOSS_RULE",
    "TIKTOK_RULE",
    "US_FAST_URL",
    "US_FILTER",
    "VALID_PROVIDER_NAME",
    "VALID_PROVIDER_PATH",
    "audit",
    "convert_provider",
    "cursor_provider_names",
    "cursor_web_leaf_use",
    "cursor_web_provider_names",
    "ensure_geodata",
    "group_specs",
    "load_convert_module",
    "load_template",
    "provider_interval_seconds",
    "provider_node_names",
    "parse_controller_version",
    "parse_kernel_version",
    "render",
    "require_kernel_capability",
    "required_geodata",
    "validate",
]
