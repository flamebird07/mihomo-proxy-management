"""Production policy: region filters and the "no matching node" verdicts.

Pure functions over a list of provider node names - no IO, no platform code.
The macOS renderer/installer must call :func:`enforce` before a config is
installed:

* an **empty provider pool** -> error (fail closed): CURSOR orchestrates every
  node per endpoint with ``empty-fallback: REJECT`` and no DIRECT member, so an
  empty pool would reject all Cursor traffic.
* zero US/JP nodes but other regions present -> warning only: the CURSOR
  filter orders US first, then JP, then ``.*`` - any other-region node that
  passes the same per-endpoint probe is eligible.
* a ``CODEBUDDY-*`` region subgroup with no match -> warning only: CODEBUDDY
  lists DIRECT first and is therefore still usable.

The filter expressions here are the single source of truth; the template must
carry exactly these strings (a structural test compares them).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .errors import FailClosed

# Region -> filter expression.  The expressions come from the network-ops
# ruling and must not be "improved" locally.
US_PATTERN = r"(?i)美国|美國|\bUS\b|USA|United States|🇺🇸"
JP_PATTERN = r"(?i)日本|\bJP\b|Japan|🇯🇵"

#: CURSOR is orchestrated per node against its real endpoint: one fallback
#: group ordered US -> JP -> any other region (``.*`` bucket).  No DIRECT.
CURSOR_REGIONS: dict[str, str] = {"US": US_PATTERN, "JP": JP_PATTERN}
CURSOR_ORDER_FILTER = "`".join([US_PATTERN, JP_PATTERN, ".*"])
CURSOR_GROUPS: tuple[str, ...] = ("CURSOR", "CURSOR-AGENTN", "CURSOR-API5")

CODEBUDDY_REGIONS: dict[str, tuple[str, str]] = {
    "HK": ("CODEBUDDY-HK", r"(?i)香港|\bHK\b|Hong ?Kong|🇭🇰"),
    "TW": ("CODEBUDDY-TW", r"(?i)台湾|台灣|\bTW\b|Taiwan|🇹🇼"),
    "SG": ("CODEBUDDY-SG", r"(?i)新加坡|\bSG\b|Singapore|🇸🇬"),
    "JP": ("CODEBUDDY-JP", JP_PATTERN),
}

# GROKBOT reuses the exact US/SG/JP patterns already defined above - one
# definition per region pattern, never a local copy.
GROKBOT_REGIONS: dict[str, tuple[str, str]] = {
    "US": ("GROKBOT-US", US_PATTERN),
    "SG": ("GROKBOT-SG", CODEBUDDY_REGIONS["SG"][1]),
    "JP": ("GROKBOT-JP", JP_PATTERN),
}
GROKBOT_GROUP = "GROKBOT"

# Group name -> filter expression (template drift check).  The CURSOR groups
# are audited separately (their provider list varies with the valid-node pool).
GROUP_FILTERS: dict[str, str] = {
    group: pattern for group, pattern in CODEBUDDY_REGIONS.values()
}
GROUP_FILTERS.update({group: pattern for group, pattern in GROKBOT_REGIONS.values()})

CURSOR_GROUP = "CURSOR"
CODEBUDDY_GROUP = "CODEBUDDY"


@dataclass
class PolicyReport:
    cursor: dict[str, int] = field(default_factory=dict)
    codebuddy: dict[str, int] = field(default_factory=dict)
    grokbot: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def cursor_total(self) -> int:
        return sum(self.cursor.values())

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "cursor": dict(self.cursor),
            "codebuddy": dict(self.codebuddy),
            "grokbot": dict(self.grokbot),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def matches(name: str, pattern: str) -> bool:
    """True when ``name`` matches ``pattern`` (patterns carry their own ``(?i)``)."""
    try:
        return re.search(pattern, name) is not None
    except re.error as exc:  # pragma: no cover - constants are validated below
        raise FailClosed(f"invalid region filter: {exc}") from exc


def count_matches(names: Iterable[str], pattern: str) -> int:
    patterns = pattern.split("`")
    return sum(1 for name in names if any(matches(name, part) for part in patterns))


def evaluate(names: Iterable[str]) -> PolicyReport:
    """Count region matches; never raises, so callers can report first."""
    pool = [str(name) for name in names if name]
    report = PolicyReport()
    for region, pattern in CURSOR_REGIONS.items():
        report.cursor[region] = count_matches(pool, pattern)
    report.cursor["OTHER"] = sum(
        1
        for name in pool
        if not any(matches(name, pattern) for pattern in CURSOR_REGIONS.values())
    )
    for region, (group, pattern) in CODEBUDDY_REGIONS.items():
        report.codebuddy[region] = count_matches(pool, pattern)
        if report.codebuddy[region] == 0:
            report.warnings.append(
                f"{group} has no matching node; CODEBUDDY falls back to DIRECT"
            )
    for region, (group, pattern) in GROKBOT_REGIONS.items():
        report.grokbot[region] = count_matches(pool, pattern)
        if report.grokbot[region] == 0:
            report.warnings.append(
                f"{group} has no matching node; GROKBOT can use other regions"
            )
    if not pool:
        report.errors.append(
            "provider pool is empty; CURSOR groups have no DIRECT fallback and "
            "empty-fallback REJECT would drop all Cursor traffic (fail closed)"
        )
    elif report.cursor["US"] + report.cursor["JP"] == 0:
        report.warnings.append(
            "CURSOR has no US/JP node; other-region nodes are eligible via the "
            "same per-endpoint probe (US -> JP -> other ordering kept)"
        )
    return report


def enforce(names: Iterable[str]) -> PolicyReport:
    """Like :func:`evaluate`, but an empty provider pool is fatal."""
    report = evaluate(names)
    if report.errors:
        raise FailClosed("; ".join(report.errors))
    return report


def expected_filters() -> Mapping[str, str]:
    """Group name -> filter expression, for template consistency checks."""
    return dict(GROUP_FILTERS)


__all__ = [
    "CODEBUDDY_GROUP",
    "CODEBUDDY_REGIONS",
    "CURSOR_GROUP",
    "CURSOR_GROUPS",
    "CURSOR_ORDER_FILTER",
    "CURSOR_REGIONS",
    "GROKBOT_GROUP",
    "GROKBOT_REGIONS",
    "GROUP_FILTERS",
    "JP_PATTERN",
    "PolicyReport",
    "US_PATTERN",
    "count_matches",
    "enforce",
    "evaluate",
    "expected_filters",
    "matches",
]
