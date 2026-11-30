"""Production policy consistency tests for config/config.yaml.template.

Single source of truth for Windows/macOS production policy (网管裁定 2026-11-13,
impl/RULINGS.md sections "策略组" and "生产规则"):

  * explicit ``mode: rule``, mixed-port 7890, external-controller 127.0.0.1:9090;
  * rules[0] is the Volcengine Ark DIRECT rule;
  * the five cursor domains route to CURSOR (fallback, US-then-JP via
    provider-filter subgroups, no DIRECT);
  * superboss.cc / jinritemai.com DIRECT before GEOSITE,tiktok;
  * codebuddy.ai routes to CODEBUDDY (fallback, DIRECT first, then HK/TW/SG/JP);
  * region subgroups take members only from the subscription provider via
    ``use`` + ``filter`` -- the template itself never lists node names;
  * placeholders stay in the template; no real subscription URLs, secrets or
    production node names ever appear.

The template carries ``__PLACEHOLDER__`` tokens, so it is not parseable YAML
as-is: placeholders are replaced with obviously fake values first, then the
document is parsed with PyYAML and checked structurally.
"""

import importlib.util
import os
import re
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
TEMPLATE = os.path.join(REPO_ROOT, "config", "config.yaml.template")

# fake values for parsing only - never real subscription URLs or secrets
PLACEHOLDER_VALUES = {
    "__SUBSCRIPTION_URL__": "https://sub.example.invalid/fake.yaml",
    "__SUBSCRIPTION_INTERVAL__": "0",
    "__SECRET__": "fake-secret-for-parsing",
}

CURSOR_DOMAINS = (
    "cursor.com",
    "cursor.sh",
    "cursorapi.com",
    "cursor-auth.com",
    "cursorvm.com",
)

BUILTIN_POLICIES = {"DIRECT", "REJECT", "COMPATIBLE", "PASS"}

US_PATTERN = r"(?i)美国|美國|\bUS\b|USA|United States|🇺🇸"
JP_PATTERN = r"(?i)日本|\bJP\b|Japan|🇯🇵"
CURSOR_ORDER_FILTER = "`".join([US_PATTERN, JP_PATTERN, ".*"])

FILTERS = {
    "CODEBUDDY-HK": r"(?i)香港|\bHK\b|Hong ?Kong|🇭🇰",
    "CODEBUDDY-TW": r"(?i)台湾|台灣|\bTW\b|Taiwan|🇹🇼",
    "CODEBUDDY-SG": r"(?i)新加坡|\bSG\b|Singapore|🇸🇬",
    "CODEBUDDY-JP": r"(?i)日本|\bJP\b|Japan|🇯🇵",
    "GROKBOT-US": r"(?i)美国|美國|\bUS\b|USA|United States|🇺🇸",
    "GROKBOT-SG": r"(?i)新加坡|\bSG\b|Singapore|🇸🇬",
    "GROKBOT-JP": r"(?i)日本|\bJP\b|Japan|🇯🇵",
}


def template_text() -> str:
    with open(TEMPLATE, encoding="utf-8") as handle:
        return handle.read()


def load_template() -> dict:
    text = template_text()
    for placeholder, fake in PLACEHOLDER_VALUES.items():
        text = text.replace(placeholder, fake)
    return yaml.safe_load(text)


def load_group_refs_checker():
    path = os.path.join(REPO_ROOT, "scripts", "lib", "check_group_refs.py")
    spec = importlib.util.spec_from_file_location("check_group_refs", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rule_target(rule: str) -> str:
    fields = [part.strip() for part in rule.split(",")]
    if fields[-1] == "no-resolve":
        fields.pop()
    return fields[-1]


class TemplateTextTests(unittest.TestCase):
    """Checks that run on the raw (un-substituted) template text."""

    @classmethod
    def setUpClass(cls):
        cls.text = template_text()

    def test_placeholders_are_preserved_verbatim(self):
        for placeholder in PLACEHOLDER_VALUES:
            self.assertIn(placeholder, self.text, placeholder)

    def test_provider_url_and_secret_lines_hold_only_placeholders(self):
        url_lines = re.findall(r'(?m)^\s+url:\s*"([^"]*)"\s*$', self.text)
        # the provider url is the only double-quoted url-shaped line; health
        # check / probe urls are written unquoted in this template
        self.assertIn("__SUBSCRIPTION_URL__", url_lines, "proxy-provider url must stay the placeholder")
        for value in url_lines:
            self.assertTrue(
                value == "__SUBSCRIPTION_URL__" or "://" not in value,
                "unexpected literal url in quotes: %r" % value,
            )
        secret = re.search(r'(?m)^secret:\s*"([^"]*)"\s*$', self.text)
        self.assertIsNotNone(secret)
        self.assertEqual(secret.group(1), "__SECRET__")

    def test_parsable_after_placeholder_substitution(self):
        self.assertIsInstance(load_template(), dict)


class TemplateStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_template()
        cls.groups = {g["name"]: g for g in cls.config["proxy-groups"]}
        cls.rules = [str(r).strip() for r in cls.config["rules"]]

    def rule_index(self, needle: str):
        for index, rule in enumerate(self.rules):
            if needle in rule:
                return index
        return None

    # ---- global fields -------------------------------------------------
    def test_mode_ports_and_controller(self):
        self.assertEqual(self.config.get("mode"), "rule")
        self.assertEqual(self.config.get("mixed-port"), 7890)
        self.assertEqual(self.config.get("external-controller"), "127.0.0.1:9090")

    def test_fake_substitution_reaches_provider_and_secret_slots(self):
        provider = self.config["proxy-providers"]["subscription"]
        self.assertEqual(provider["url"], PLACEHOLDER_VALUES["__SUBSCRIPTION_URL__"])
        self.assertEqual(self.config["secret"], PLACEHOLDER_VALUES["__SECRET__"])

    # ---- rules ----------------------------------------------------------
    def test_ark_is_the_first_rule(self):
        self.assertEqual(self.rules[0], "DOMAIN,ark.cn-beijing.volces.com,DIRECT")

    def test_cursor_domains_all_route_to_cursor(self):
        for domain in CURSOR_DOMAINS:
            rule = "DOMAIN-SUFFIX,%s,CURSOR" % domain
            self.assertIn(rule, self.rules, rule)

    def test_direct_rules_precede_tiktok(self):
        tiktok = self.rule_index("GEOSITE,tiktok")
        self.assertIsNotNone(tiktok, "GEOSITE,tiktok rule missing")
        for domain in ("superboss.cc", "jinritemai.com"):
            index = self.rule_index("DOMAIN-SUFFIX,%s,DIRECT" % domain)
            self.assertIsNotNone(index, "%s DIRECT rule missing" % domain)
            self.assertLess(index, tiktok, "%s must precede GEOSITE,tiktok" % domain)

    def test_codebuddy_routes_to_group(self):
        self.assertIn("DOMAIN-SUFFIX,codebuddy.ai,CODEBUDDY", self.rules)

    def test_rule_targets_are_declared_groups_or_builtins(self):
        for rule in self.rules:
            target = rule_target(rule)
            self.assertTrue(
                target in self.groups or target in BUILTIN_POLICIES,
                "rule %r targets undeclared policy %r" % (rule, target),
            )

    def test_match_rule_is_last(self):
        self.assertEqual(self.rules[-1], "MATCH,PROXY")

    # ---- CURSOR ---------------------------------------------------------
    CURSOR_PROBES = {
        "CURSOR": ("https://cursor.com/", 200, 120),
        "CURSOR-AGENTN": ("https://agentn.global.api5.cursor.sh/", 200, 60),
        "CURSOR-API5": ("https://agentn.global.api5.cursor.sh/?mpm=api5", 200, 60),
    }

    def test_cursor_groups_are_per_node_endpoint_orchestrated(self):
        for name, (url, status, interval) in self.CURSOR_PROBES.items():
            group = self.groups[name]
            self.assertEqual(group["type"], "fallback", name)
            # REJECT leads the member list so an all-dead pool cannot fall back
            # to the first (dead) node; live provider nodes still win normally.
            self.assertEqual(group.get("proxies"), ["REJECT"], name)
            self.assertEqual(group.get("use"), ["subscription"], name)
            self.assertEqual(str(group.get("filter")), CURSOR_ORDER_FILTER, name)
            self.assertEqual(group.get("empty-fallback"), "REJECT", name)
            self.assertEqual(group.get("url"), url, name)
            self.assertEqual(group.get("expected-status"), status, name)
            self.assertEqual(group.get("interval"), interval, name)
            self.assertEqual(group.get("timeout"), 8000, name)
            self.assertIs(group.get("lazy"), False, name)
            self.assertEqual(group.get("max-failed-times"), 3, name)

    def test_cursor_groups_never_contain_direct(self):
        for name in self.CURSOR_PROBES:
            group = self.groups[name]
            self.assertNotIn("DIRECT", group.get("proxies") or [], name)
            self.assertNotIn("DIRECT", group.get("use") or [], name)
        # no cursor rule may target DIRECT/COMPATIBLE
        for rule in self.rules:
            if "cursor" in rule.lower():
                self.assertNotIn(rule_target(rule), ("DIRECT", "COMPATIBLE"), rule)

    def test_cursor_probe_urls_are_official_and_token_free(self):
        for name in self.CURSOR_PROBES:
            url = str(self.groups[name].get("url") or "")
            host = re.match(r"https://([^/?#]+)(/[^\s]*)?$", url)
            self.assertIsNotNone(host, "%s probe url must be a plain official path: %r" % (name, url))
            self.assertIn(
                host.group(1),
                ("cursor.com", "agentn.global.api5.cursor.sh"),
                "%s probe url must use an official measured domain: %r" % (name, url),
            )
        # API5 must not share the AGENTN probe cache: an independent query
        # makes it a distinct URLTest key, so the two groups probe separately.
        agentn = self.groups["CURSOR-AGENTN"]["url"]
        api5 = self.groups["CURSOR-API5"]["url"]
        self.assertNotEqual(api5, agentn)
        self.assertIn("mpm=api5", api5)

    def test_cursor_legacy_region_subgroups_are_gone(self):
        self.assertNotIn("CURSOR-US", self.groups)
        self.assertNotIn("CURSOR-JP", self.groups)

    def test_api5_exact_rules_shadow_the_cursor_suffix_rules(self):
        exact = [
            "DOMAIN,agentn.global.api5.cursor.sh,CURSOR-AGENTN",
            "DOMAIN,api5.cursor.sh,CURSOR-API5",
        ]
        first_suffix = min(
            self.rules.index("DOMAIN-SUFFIX,cursor.sh,CURSOR"),
            self.rules.index("DOMAIN-SUFFIX,cursor.com,CURSOR"),
        )
        for rule in exact:
            self.assertIn(rule, self.rules)
            self.assertLess(self.rules.index(rule), first_suffix, "%s must precede the suffix rules" % rule)
        # the api5 suffix rule is only allowed after live-subdomain proof; the
        # 2026-11-29 measurement found the bare apex NXDOMAIN -> no suffix rule
        self.assertNotIn("DOMAIN-SUFFIX,api5.cursor.sh,CURSOR-API5", self.rules)
        # GROKBOT backends keep their exact rules ahead of every cursor rule
        self.assertLess(
            self.rules.index("DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP"), first_suffix)
        self.assertLess(
            self.rules.index("DOMAIN,api.origin.cursor.com,GROKBOT-ORIGIN"), first_suffix)

    # ---- CODEBUDDY ------------------------------------------------------
    def test_codebuddy_group_shape(self):
        group = self.groups["CODEBUDDY"]
        self.assertEqual(group["type"], "fallback")
        self.assertEqual(group["interval"], 60)
        self.assertEqual(
            group["proxies"],
            ["DIRECT", "CODEBUDDY-HK", "CODEBUDDY-TW", "CODEBUDDY-SG", "CODEBUDDY-JP"],
        )
        self.assertEqual(group["proxies"][0], "DIRECT", "DIRECT must stay first (fallback)")

    def test_codebuddy_probe_urls(self):
        for name in ("CODEBUDDY", "CODEBUDDY-HK", "CODEBUDDY-TW", "CODEBUDDY-SG", "CODEBUDDY-JP"):
            url = str(self.groups[name].get("url") or "")
            self.assertRegex(url, r"^https://([a-z0-9-]+\.)*codebuddy\.ai(/[^\?]*)?$", url)

    def test_region_subgroups_use_filtered_providers(self):
        for name, pattern in FILTERS.items():
            group = self.groups[name]
            self.assertEqual(group["type"], "fallback", name)
            self.assertEqual(group.get("use"), ["subscription"], name)
            self.assertNotIn("proxies", group, "%s must get members only from the provider" % name)
            actual = str(group.get("filter") or "")
            self.assertEqual(actual, pattern, "%s filter" % name)
            re.compile(actual)  # the filter must be a valid regex

    # ---- no literal node names ------------------------------------------
    def test_no_literal_node_names_anywhere(self):
        # every listed group member is another group or a built-in policy;
        # concrete node names are only ever reached through use + filter
        checker = load_group_refs_checker()
        problems = checker.find_missing_group_refs(self.config, config_dir=None)
        self.assertEqual(problems, [], "unresolvable group members: %s" % problems)
        for group in self.groups.values():
            for member in group.get("proxies") or []:
                self.assertTrue(
                    member in self.groups or member in BUILTIN_POLICIES,
                    "%r looks like a literal node name" % member,
                )

    # ---- GROKBOT --------------------------------------------------------
    def test_grokbot_checks_each_service_on_individual_nodes(self):
        probes = {
            "GROKBOT": ("https://grok.com/cdn-cgi/trace", 200),
            "GROKBOT-DESKTOP": ("https://api2.cursor.sh/", "200-399/401/404/405"),
            "GROKBOT-ORIGIN": ("https://api.origin.cursor.com/", "200-399/401/404/405"),
            "GROKBOT-API": ("https://api.x.ai/v1/models", "200-299/401"),
        }
        for name, (url, status) in probes.items():
            group = self.groups[name]
            self.assertEqual(group["type"], "fallback")
            self.assertNotIn("proxies", group)
            self.assertEqual(group["use"], ["subscription"])
            self.assertEqual(group["filter"].split("`"), [
                FILTERS["GROKBOT-US"], FILTERS["GROKBOT-SG"], FILTERS["GROKBOT-JP"], ".*",
            ])
            self.assertEqual(group["empty-fallback"], "REJECT")
            self.assertEqual(group["url"], url)
            self.assertEqual(group["expected-status"], status)
            self.assertIs(group["lazy"], False)
            self.assertEqual(group["interval"], 300)

    def test_grokbot_routes_web_api_and_desktop_backends(self):
        for rule, before in (
            ("DOMAIN-SUFFIX,x.ai,GROKBOT-API", "GEOSITE,cn,DIRECT"),
            ("DOMAIN-SUFFIX,grok.com,GROKBOT", "GEOSITE,cn,DIRECT"),
            ("DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP", "DOMAIN-SUFFIX,cursor.sh,CURSOR"),
            ("DOMAIN,api.origin.cursor.com,GROKBOT-ORIGIN", "DOMAIN-SUFFIX,cursor.com,CURSOR"),
        ):
            self.assertLess(self.rules.index(rule), self.rules.index(before))

    def test_grokbot_in_global(self):
        self.assertIn("GROKBOT", self.groups["GLOBAL"]["proxies"])


if __name__ == "__main__":
    unittest.main()
