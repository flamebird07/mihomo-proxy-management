#!/usr/bin/env python3
"""Offline candidate generator: route chosen sites through a physical NIC.

Builds a NEW Mihomo candidate config that

* adds (or exactly reuses) one ``type: direct`` proxy named
  ``Windows-Site-Egress`` bound to the physical interface given via
  ``--interface-name``;
* removes pre-existing ``DOMAIN`` / ``DOMAIN-SUFFIX`` single rules for the
  requested domains (including same-domain ``no-resolve`` variants);
* prepends one ``DOMAIN-SUFFIX,<domain>,Windows-Site-Egress`` rule per domain,
  first ``--domain`` = highest priority, all other rules keep their order;
* optionally, via ``--pin-default-interface`` (instance-level switch), also
  sets the *top-level* ``interface-name`` to ``--interface-name``; refuses
  to overwrite a different existing top-level value, idempotent when
  identical, and by default leaves the top-level config untouched.

Safety properties (offline tool, no platform probing, no hot reload):

* PyYAML ``safe_load`` / ``safe_dump`` only; untouched keys keep their
  semantics and relative order;
* refuses ``--input == --output`` and never overwrites an existing output
  file (exclusive create);
* validates everything before writing a single byte;
* refuses name collisions with existing proxies / proxy-groups / providers
  so the generated name can never hijack an existing object; an already
  identical node is reused as-is;
* stdout is a JSON summary with counts only - never source YAML, node
  endpoints or credentials.

This script never starts, stops or reloads Mihomo; publishing the candidate
is out of scope.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import yaml

NODE_NAME = "Windows-Site-Egress"
NODE_TYPE = "direct"
RULE_DOMAIN = "DOMAIN"
RULE_DOMAIN_SUFFIX = "DOMAIN-SUFFIX"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_RE = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")


class ConfigError(Exception):
    """A validation failure that must abort generation without writing."""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline Windows site-egress candidate generator for Mihomo configs."
    )
    parser.add_argument("--input", type=Path, required=True,
                        help="source Mihomo YAML config (read-only)")
    parser.add_argument("--output", type=Path, required=True,
                        help="candidate path to create (must not exist)")
    parser.add_argument("--interface-name", required=True,
                        help="physical adapter name to bind the direct node to")
    parser.add_argument("--pin-default-interface", action="store_true",
                        help="also set the top-level interface-name to "
                             "--interface-name (instance-level; default: off, "
                             "keeps existing top-level config untouched)")
    parser.add_argument("--domain", action="append", required=True,
                        dest="domains", metavar="DOMAIN",
                        help="site to route to the node; repeatable, first = highest priority")
    return parser.parse_args(argv)


def normalize_domains(raw_domains: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in raw_domains:
        domain = raw.strip().lower()
        if not domain:
            raise ConfigError("empty --domain value")
        if not domain.isascii():
            raise ConfigError(f"non-ASCII domain rejected: {raw!r}")
        if len(domain) > 253 or not _DOMAIN_RE.fullmatch(domain):
            raise ConfigError(
                f"domain must be a plain ASCII hostname "
                f"(no URL, wildcard, port, path or underscore): {raw!r}"
            )
        if domain in seen:
            raise ConfigError(f"duplicate domain: {raw!r}")
        seen.add(domain)
        normalized.append(domain)
    return normalized


def normalize_interface(raw: str) -> str:
    name = raw.strip()
    if not name or any(ord(ch) < 32 for ch in name):
        raise ConfigError("--interface-name must be a non-empty adapter name "
                          "without control characters")
    return name


def _same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.abspath(str(a))) == \
            os.path.normcase(os.path.abspath(str(b)))
    except ValueError:
        return str(a) == str(b)


def load_config(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ConfigError(f"cannot read input as UTF-8 text: {path}") from None
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        # Parser diagnostics may embed source fragments; never echo them.
        raise ConfigError("input is not valid YAML (parser error, source "
                          "content not echoed)") from None
    if not isinstance(document, dict):
        raise ConfigError("input must be a YAML mapping at the top level")
    return document


def require_rule_mode(document: dict) -> None:
    mode = document.get("mode")
    if mode is not None and mode != "rule":
        raise ConfigError(f"input mode must be 'rule' (or absent), got: {mode!r}")


def collect_proxy_state(document: dict) -> tuple[list, list]:
    """Return (proxies list, existing nodes named NODE_NAME) after collision checks."""
    proxies = document.get("proxies")
    if proxies is None:
        proxies = []
    elif not isinstance(proxies, list):
        raise ConfigError("'proxies' must be a list")
    matches = [p for p in proxies if isinstance(p, dict) and p.get("name") == NODE_NAME]

    groups = document.get("proxy-groups")
    if groups is not None:
        if not isinstance(groups, list):
            raise ConfigError("'proxy-groups' must be a list")
        if any(isinstance(g, dict) and g.get("name") == NODE_NAME for g in groups):
            raise ConfigError(f"name collision: a proxy-group named {NODE_NAME!r} "
                              "already exists")
    for key in ("proxy-providers", "rule-providers"):
        providers = document.get(key)
        if providers is None:
            continue
        if not isinstance(providers, dict):
            raise ConfigError(f"{key!r} must be a mapping")
        if NODE_NAME in providers:
            raise ConfigError(f"name collision: {key} already defines {NODE_NAME!r}")
    return proxies, matches


def resolve_node(proxies: list, matches: list, interface_name: str) -> tuple[dict, bool]:
    """Return (node, created). Reuse only an exactly identical node."""
    expected = {"name": NODE_NAME, "type": NODE_TYPE, "interface-name": interface_name}
    if len(matches) > 1:
        raise ConfigError(f"ambiguous: {len(matches)} proxies named {NODE_NAME!r} exist")
    if matches:
        existing = matches[0]
        if existing != expected:
            raise ConfigError(f"a proxy named {NODE_NAME!r} already exists with a "
                              "different structure; refusing to hijack the name")
        return existing, False
    node = {"name": NODE_NAME, "type": NODE_TYPE, "interface-name": interface_name}
    return node, True


def is_target_rule(rule: str, targets: set[str]) -> bool:
    parts = rule.split(",")
    if len(parts) < 3:
        return False
    if parts[0].strip().upper() not in (RULE_DOMAIN, RULE_DOMAIN_SUFFIX):
        return False
    return parts[1].strip().lower() in targets


def rewrite_rules(document: dict, domains: list[str]) -> tuple[int, int]:
    rules = document.get("rules")
    if rules is None:
        rules = []
    elif not isinstance(rules, list):
        raise ConfigError("'rules' must be a list")
    targets = set(domains)
    kept: list = []
    removed = 0
    for rule in rules:
        if isinstance(rule, str) and is_target_rule(rule, targets):
            removed += 1
        else:
            kept.append(rule)
    generated = [f"{RULE_DOMAIN_SUFFIX},{domain},{NODE_NAME}" for domain in domains]
    document["rules"] = generated + kept
    return removed, len(document["rules"])


def generate(input_path: Path, output_path: Path,
             interface_name: str, domains: list[str],
             pin_default_interface: bool = False) -> dict:
    """Validate fully, then create output_path. Returns a JSON-safe summary."""
    domains = normalize_domains(domains)
    interface_name = normalize_interface(interface_name)
    input_path, output_path = Path(input_path), Path(output_path)

    if _same_path(input_path, output_path):
        raise ConfigError("--input and --output must be different paths")
    if output_path.exists():
        raise ConfigError(f"--output already exists, refusing to overwrite: {output_path}")
    if not input_path.is_file():
        raise ConfigError(f"--input is not an existing file: {input_path}")
    if not output_path.parent.is_dir():
        raise ConfigError(f"--output parent directory does not exist: {output_path.parent}")

    document = load_config(input_path)
    require_rule_mode(document)

    pinned_default = False
    if pin_default_interface:
        existing = document.get("interface-name")
        empty = existing is None or (isinstance(existing, str)
                                     and not existing.strip())
        if empty:
            document["interface-name"] = interface_name
        elif existing != interface_name:
            raise ConfigError("--pin-default-interface: a top-level "
                              "'interface-name' already exists with a "
                              "different value; refusing to overwrite it")
        pinned_default = True

    proxies, matches = collect_proxy_state(document)
    node, created = resolve_node(proxies, matches, interface_name)
    if created:
        document["proxies"] = proxies + [node]
    removed, total = rewrite_rules(document, domains)

    text = yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=120)
    if yaml.safe_load(text) != document:
        raise ConfigError("internal error: round-trip check failed; nothing written")

    try:
        with output_path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except FileExistsError:
        raise ConfigError(f"--output appeared concurrently, refusing to overwrite: "
                          f"{output_path}") from None
    except OSError:
        raise ConfigError(f"cannot write output: {output_path}") from None

    return {
        "node": "created" if created else "reused",
        "interface_name": interface_name,
        "pinned_default_interface": pinned_default,
        "domains": domains,
        "rules_removed": removed,
        "rules_total": total,
        "output": str(output_path),
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = generate(args.input, args.output, args.interface_name,
                           args.domains,
                           pin_default_interface=args.pin_default_interface)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
