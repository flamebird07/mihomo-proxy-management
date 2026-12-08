"""TUN / mixed rendering, the static audit and the policy check."""

from __future__ import annotations

import re
import secrets

import pytest
import yaml

from mpm_common import policy
from mpm_common.errors import FailClosed
from mpm_common.executor import FakeExecutor
from mpm_macos import config

from macos_test_support import CONFIG_TEMPLATE, ROOT, assert_posix_mode

pytestmark = pytest.mark.macos

# Runtime canary: the repository must not contain credential-shaped literals.
SECRET = "canary-" + secrets.token_hex(8)
URL = "https://sub.example.invalid/subscription"
CONVERT_SUB = ROOT / "scripts" / "convert_sub.py"


def _template() -> str:
    return CONFIG_TEMPLATE.read_text(encoding="utf-8")


def _render(mode: str = "tun") -> str:
    return config.render(
        _template(),
        secret=SECRET,
        subscription_url=URL,
        interval_minutes=30,
        mode=mode,
    )


def test_tun_render_switches_the_technical_fields():
    document = yaml.safe_load(_render("tun"))
    assert document["mode"] == "rule"
    assert document["mixed-port"] == 7890
    assert document["external-controller"] == "127.0.0.1:9090"
    assert document["secret"] == SECRET
    assert document["tun"]["enable"] is True
    assert document["tun"]["auto-route"] is True
    assert document["tun"]["auto-detect-interface"] is True
    assert document["tun"]["stack"] == "gvisor"
    assert document["dns"]["enhanced-mode"] == "fake-ip"
    assert document["proxy-providers"]["subscription"]["interval"] == 3600
    assert document["proxy-providers"]["subscription"]["url"] == URL


def test_mixed_render_uses_redir_host_and_no_fake_ip():
    document = yaml.safe_load(_render("mixed"))
    assert document["tun"]["enable"] is False
    assert document["tun"]["auto-route"] is False
    assert document["tun"]["dns-hijack"] == []
    assert document["dns"]["enhanced-mode"] == "redir-host"
    assert "fake-ip-range" not in document["dns"]
    assert "fake-ip-filter" not in document["dns"]
    assert document["profile"]["store-fake-ip"] is False


def test_render_keeps_the_production_rule_order():
    document = yaml.safe_load(_render("tun"))
    rules = document["rules"]
    assert rules[0] == "DOMAIN,ark.cn-beijing.volces.com,DIRECT"
    assert rules.index("DOMAIN-SUFFIX,superboss.cc,DIRECT") < rules.index(
        "GEOSITE,tiktok,VIETNAM"
    )
    assert rules.index("DOMAIN-SUFFIX,jinritemai.com,DIRECT") < rules.index(
        "GEOSITE,tiktok,VIETNAM"
    )
    assert "DOMAIN-SUFFIX,codebuddy.ai,CODEBUDDY" in rules


def test_render_never_inlines_nodes_and_has_no_placeholders():
    text = _render("tun")
    document = yaml.safe_load(text)
    assert "proxies" not in document
    assert "__SUBSCRIPTION_URL__" not in text
    assert "__SECRET__" not in text
    assert "__SUBSCRIPTION_INTERVAL__" not in text


@pytest.mark.parametrize("mode", ["tun", "mixed"])
def test_render_disables_geo_auto_update(mode):
    """``mihomo -t`` must never fetch geo data from GitHub during install."""
    assert yaml.safe_load(_render(mode))["geo-auto-update"] is False


def test_audit_rejects_geo_auto_update():
    document = yaml.safe_load(_render("tun"))
    document["geo-auto-update"] = True
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_ensure_geodata_fails_closed_before_mihomo_runs(tmp_path):
    with pytest.raises(config.RenderError) as excinfo:
        config.ensure_geodata(_render("tun"), str(tmp_path))
    message = str(excinfo.value)
    assert "GeoIP.dat" in message and "GeoSite.dat" in message
    assert "MPM_MIHOMO_BINARY" in message


def test_ensure_geodata_passes_when_both_files_are_present(tmp_path):
    text = _render("tun")
    (tmp_path / "GeoIP.dat").write_bytes(b"geo")
    (tmp_path / "GeoSite.dat").write_bytes(b"site")
    config.ensure_geodata(text, str(tmp_path))


def test_required_geodata_is_empty_without_geodata_mode():
    document = yaml.safe_load(_render("tun"))
    document["geodata-mode"] = False
    assert config.required_geodata(yaml.safe_dump(document, sort_keys=False)) == ()
    assert config.required_geodata(_render("tun")) == ("GeoIP.dat", "GeoSite.dat")


def test_render_requires_a_secret_and_a_url():
    with pytest.raises(config.RenderError):
        config.render(_template(), secret="", subscription_url=URL)
    with pytest.raises(config.RenderError):
        config.render(_template(), secret=SECRET, subscription_url="")


def test_audit_rejects_a_reordered_first_rule():
    document = yaml.safe_load(_render("tun"))
    rules = document["rules"]
    rules[0], rules[1] = rules[1], rules[0]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_audit_rejects_mixed_mode_with_fake_ip():
    document = yaml.safe_load(_render("mixed"))
    document["dns"]["enhanced-mode"] = "fake-ip"
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="mixed")


def test_audit_rejects_a_drifted_region_filter():
    document = yaml.safe_load(_render("tun"))
    for group in document["proxy-groups"]:
        if group["name"] == "CODEBUDDY-HK":
            group["filter"] = "(?i)usa"
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_template_filters_match_the_policy_constants():
    document = yaml.safe_load(_template())
    groups = {group["name"]: group for group in document["proxy-groups"]}
    for name, pattern in policy.expected_filters().items():
        assert groups[name]["filter"] == pattern
        assert groups[name]["type"] == "fallback"
        assert groups[name]["use"] == ["subscription"]


def test_template_has_no_inline_nodes():
    document = yaml.safe_load(_template())
    assert "proxies" not in document
    valid = {group["name"] for group in document["proxy-groups"]} | {"DIRECT", "REJECT"}
    for group in document["proxy-groups"]:
        for member in group.get("proxies") or []:
            assert member in valid, f"group {group['name']} references unknown {member}"


def test_policy_fails_closed_only_on_an_empty_pool():
    with pytest.raises(FailClosed):
        policy.enforce([])


def test_policy_allows_other_region_nodes_for_cursor():
    """US -> JP -> other: a pool of only other-region nodes is eligible."""
    report = policy.enforce(["德国-01", "HK-02"])
    assert report.ok is True
    assert report.cursor == {"US": 0, "JP": 0, "OTHER": 2}
    assert any("no US/JP node" in warning for warning in report.warnings)


def test_policy_warns_but_allows_missing_codebuddy_regions():
    report = policy.enforce(["美国-01", "日本-01"])
    assert report.ok is True
    assert report.cursor == {"US": 1, "JP": 1, "OTHER": 0}
    assert report.codebuddy["HK"] == 0
    assert any("CODEBUDDY-HK" in warning for warning in report.warnings)


def test_convert_provider_uses_convert_sub(tmp_path):
    module = config.load_convert_module(str(CONVERT_SUB))
    content = (
        "proxies:\n"
        "  - name: 美国-01\n"
        "    type: ss\n"
        "    server: 192.0.2.1\n"
        "    port: 8388\n"
        "    cipher: aes-128-gcm\n"
        "    password: test-only\n"
    )
    module.fetch_subscription = lambda url, timeout, ua: content
    destination = tmp_path / "subscription.yaml"
    names = config.convert_provider(
        "https://sub.example.invalid/sub", str(destination), module=module
    )
    assert names == ["美国-01"]
    assert_posix_mode(destination, 0o600)
    assert config.provider_node_names(destination.read_text(encoding="utf-8")) == ["美国-01"]


def test_convert_provider_rejects_an_empty_subscription(tmp_path):
    module = config.load_convert_module(str(CONVERT_SUB))
    module.fetch_subscription = lambda url, timeout, ua: "proxies: []\n"
    with pytest.raises(config.RenderError):
        config.convert_provider(
            "https://sub.example.invalid/sub", str(tmp_path / "out.yaml"), module=module
        )


def test_validate_fails_on_mihomo_rejection(tmp_path):
    executor = FakeExecutor()
    executor.set("/usr/local/bin/mihomo -t", (1, "", "bad config"))
    with pytest.raises(config.RenderError):
        config.validate("/usr/local/bin/mihomo", str(tmp_path / "c.yaml"), str(tmp_path), executor)


def test_validate_passes_on_success(tmp_path):
    executor = FakeExecutor()
    executor.set("/usr/local/bin/mihomo -v", (0, "Mihomo Meta v1.19.34 darwin arm64\n", ""))
    config.validate("/usr/local/bin/mihomo", str(tmp_path / "c.yaml"), str(tmp_path), executor)
    call = executor.find("/usr/local/bin/mihomo", "-t")
    assert call is not None
    assert call.argv[0] == "/usr/local/bin/mihomo"
    assert "-f" in call.argv and "-d" in call.argv


# ---- macOS-only policy regression tests (2026-11-14 outage) ---------------


def test_region_filters_do_not_match_russia_australia():
    """The old ``美|us|usa`` filter matched Russia/Australia and broke failover."""
    us = config.REGION_FILTERS["US"]
    not_us = ["Russia", "Australia", "Austria", "Belarus", "俄罗斯 RU", "澳大利亚 AU"]
    for name in not_us:
        assert not policy.matches(name, us), name
    for name in ("🇺🇸 US Mocha", "美国 01 AnyTLS", "USA-2"):
        assert policy.matches(name, us), name

    assert not policy.matches("Russia", config.REGION_FILTERS["SG"])
    assert not policy.matches("Japan", config.REGION_FILTERS["SG"])
    assert policy.matches("新加坡 SG-01", config.REGION_FILTERS["SG"])
    assert policy.matches("日本 JP-01", config.REGION_FILTERS["JP"])


def test_provider_interval_seconds_minimum_3600():
    assert config.provider_interval_seconds(1) == 3600
    assert config.provider_interval_seconds(30) == 3600
    assert config.provider_interval_seconds(60) == 3600
    assert config.provider_interval_seconds(120) == 7200
    # zero is a configuration mistake, not "use the floor"
    with pytest.raises(config.RenderError):
        config.provider_interval_seconds(0)
    with pytest.raises(config.RenderError):
        config.provider_interval_seconds(-5)

    document = yaml.safe_load(_render("tun"))
    provider = document["proxy-providers"]["subscription"]
    assert provider["interval"] == 3600
    assert provider["health-check"]["interval"] == 60
    assert provider["health-check"]["timeout"] == 8000
    assert provider["health-check"]["lazy"] is False
    assert provider["path"], "the provider path must stay (offline cache fallback)"

    provider["interval"] = 60
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_gpt_group_order_us_sg_jp():
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    order = [group["name"] for group in document["proxy-groups"]]
    assert order.index("GPT-US") < order.index("GPT-SG") < order.index("GPT-JP") < order.index("GPT")
    assert groups["GPT"]["type"] == "fallback"
    assert groups["GPT"]["proxies"] == ["GPT-US", "GPT-SG", "GPT-JP"]
    assert groups["GPT"]["url"] == "https://chatgpt.com/cdn-cgi/trace"
    assert groups["GPT"]["interval"] == 300
    assert groups["GPT"]["max-failed-times"] == 3
    for name, region in (("GPT-US", "US"), ("GPT-SG", "SG"), ("GPT-JP", "JP")):
        group = groups[name]
        assert group["type"] == "fallback"
        assert group["use"] == ["subscription"]
        assert group["filter"] == config.REGION_FILTERS[region]
        assert group["url"] == "https://chatgpt.com/cdn-cgi/trace"
        assert group["expected-status"] == 200
        assert group["interval"] == 300
        assert group["timeout"] == 8000
        assert group["lazy"] is False
        assert group["max-failed-times"] == 3
    assert "GPT" in groups["GLOBAL"]["proxies"]

    rules = document["rules"]
    assert "GEOSITE,openai,GPT" in rules
    assert "DOMAIN-SUFFIX,chatgpt.com,GPT" in rules
    assert "DOMAIN-SUFFIX,openai.com,GPT" in rules
    assert "GEOSITE,openai,US-FAST" not in rules
    gpt_index = min(
        rules.index("GEOSITE,openai,GPT"),
        rules.index("DOMAIN-SUFFIX,chatgpt.com,GPT"),
        rules.index("DOMAIN-SUFFIX,openai.com,GPT"),
    )
    us_fast_or_proxy = [
        index
        for index, rule in enumerate(rules)
        if rule.endswith(",US-FAST") or rule.endswith(",PROXY")
    ]
    assert gpt_index < min(us_fast_or_proxy)


def test_us_fast_is_fallback_strict():
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    us_fast = groups["US-FAST"]
    assert us_fast["type"] == "fallback"
    assert us_fast["filter"] == config.US_FILTER
    assert us_fast["url"] == "https://www.gstatic.com/generate_204"
    assert us_fast["interval"] == 180
    assert us_fast["timeout"] == 5000
    assert us_fast["lazy"] is False
    assert us_fast["max-failed-times"] == 3
    assert "tolerance" not in us_fast


def test_grokbot_groups_use_individual_nodes_and_service_probes():
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    for name, (url, status) in config.GROKBOT_PROBES.items():
        group = groups[name]
        assert group["type"] == "fallback"
        assert "proxies" not in group
        assert group["use"] == ["subscription"]
        assert group["filter"] == config.GROKBOT_FILTER
        assert group["empty-fallback"] == "REJECT"
        assert (group["url"], group["expected-status"]) == (url, status)
        assert group["interval"] == 300
        assert group["timeout"] == 8000
        assert group["lazy"] is False
        assert group["max-failed-times"] == 3
    for name, region in (("GROKBOT-US", "US"), ("GROKBOT-SG", "SG"), ("GROKBOT-JP", "JP")):
        group = groups[name]
        assert group["type"] == "fallback"
        assert group["use"] == ["subscription"]
        assert group["filter"] == config.REGION_FILTERS[region]
        assert group["url"] == config.GROKBOT_URL
        assert group["expected-status"] == 200
        assert group["interval"] == 300
        assert group["timeout"] == 8000
        assert group["lazy"] is False
        assert group["max-failed-times"] == 3
    assert config.GROKBOT_URL == "https://grok.com/"
    for name in ("GROKBOT", "GROKBOT-US", "GROKBOT-SG", "GROKBOT-JP"):
        assert groups[name]["url"] == "https://grok.com/"
    for name, (url, status) in config.GROKBOT_PROBES.items():
        if name in config.GROKBOT_WEB_GROUPS:
            continue
        assert groups[name]["url"] == url, f"{name} must keep its measured endpoint"
    assert "GROKBOT" in groups["GLOBAL"]["proxies"]

    rules = document["rules"]
    for rule in config.GROKBOT_RULES:
        assert rules.index(rule) < rules.index("DOMAIN-SUFFIX,cursor.com,CURSOR")


def test_cursor_groups_use_hidden_region_leaves_and_provider_owned_probes():
    """Visible Cursor selectors expose only fail-closed regional leaves."""
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    providers = document["proxy-providers"]
    for name, (url, status, interval) in config.CURSOR_PROBES.items():
        group = groups[name]
        provider_name, _file = config.CURSOR_PROVIDERS[name]
        leaves = [f"{name}-US", f"{name}-JP", f"{name}-OTHER"]
        assert group["type"] == "fallback"
        assert group["proxies"] == ["REJECT", *leaves]
        assert "use" not in group
        for key in ("filter", "interval", "timeout", "lazy"):
            assert key not in group
        assert group["url"] == url
        assert group["expected-status"] == status
        assert group["empty-fallback"] == "REJECT"
        for leaf, region in zip(leaves, ("US", "JP", "OTHER")):
            regional = groups[leaf]
            assert regional["type"] == "fallback"
            assert regional["hidden"] is True
            assert regional["url"] == url
            assert regional["timeout"] == 8000
            assert regional["lazy"] is False
            assert regional["max-failed-times"] == 3
            assert regional["proxies"] == ["REJECT"]
            assert regional["empty-fallback"] == "REJECT"
            assert regional["use"] == [provider_name]
            assert regional["filter"] == (config.REGION_FILTERS[region] if region != "OTHER" else config.CURSOR_OTHER_FILTER)
            if region == "OTHER":
                assert regional["exclude-filter"] == config.CURSOR_OTHER_EXCLUDE
            else:
                assert "exclude-filter" not in regional
        provider = providers[provider_name]
        assert provider["type"] == "http"
        assert provider["url"] == URL
        assert provider["filter"] == policy.CURSOR_ORDER_FILTER
        probe = provider["health-check"]
        assert probe["enable"] is True
        assert (probe["url"], probe["expected-status"]) == (url, status)
        assert probe["interval"] == interval
        assert probe["timeout"] == 8000
        assert probe["lazy"] is False
    assert (
        config.CURSOR_PROBES["CURSOR-API5"][0]
        != config.CURSOR_PROBES["CURSOR-AGENTN"][0]
    ), "API5 must not share AGENTN's cached probe URL"
    assert (
        len({providers[name]["path"] for name in config.cursor_provider_names()})
        == len(config.CURSOR_PROVIDERS)
    ), "each endpoint provider needs its own cache file"

    rules = document["rules"]
    for rule in config.CURSOR_EXACT_RULES:
        assert rule in rules
        assert rules.index(rule) < rules.index("DOMAIN-SUFFIX,cursor.sh,CURSOR")
        assert rules.index(rule) < rules.index("DOMAIN-SUFFIX,cursor.com,CURSOR")
    # GROKBOT backends keep priority over the cursor suffix rules
    for rule in ("DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP", "DOMAIN,api.origin.cursor.com,GROKBOT-ORIGIN"):
        assert rules.index(rule) < rules.index("DOMAIN-SUFFIX,cursor.com,CURSOR")
    # the bare api5 apex measured NXDOMAIN -> no suffix rule
    assert "DOMAIN-SUFFIX,api5.cursor.sh,CURSOR-API5" not in rules


def test_cursor_groups_never_contain_direct():
    document = yaml.safe_load(_render("tun"))
    for group in document["proxy-groups"]:
        if group["name"] in config.CURSOR_PROBES or any(group["name"] == f"{n}-{r}" for n in config.CURSOR_PROBES for r in ("US", "JP", "OTHER")):
            assert "DIRECT" not in (group.get("proxies") or [])
            assert "DIRECT" not in (group.get("use") or [])


def test_cursor_region_priority_after_probe_convergence_and_reject_empty_or_all_failed():
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    parent = groups["CURSOR"]
    # The leaves are url-test gates: no measured delay means none can replace
    # the leading REJECT. With eligible leaves, the fallback order wins even
    # when JP/OTHER report lower delays.
    assert parent["proxies"] == ["REJECT", "CURSOR-US", "CURSOR-JP", "CURSOR-OTHER"]
    assert all(groups[name]["type"] == "fallback" for name in parent["proxies"][1:])
    assert all(groups[name]["proxies"] == ["REJECT"] for name in parent["proxies"][1:])
    for leaf in parent["proxies"][1:]:
        assert groups[leaf]["url"] == config.CURSOR_PROBES["CURSOR"][0]
        assert groups[leaf]["expected-status"] == 200


def test_cursor_routes_share_configured_health_check_without_runtime_dial_guarantee():
    """Rendered kernel groups must gate every choice on the provider endpoint."""
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    for name, (url, status, _interval) in config.CURSOR_PROBES.items():
        # Automatic selection is the parent fallback; fixed selection of a
        # regional bucket still passes through the same endpoint url-test leaf.
        parent = groups[name]
        assert (parent["url"], parent["expected-status"]) == (url, status)
        for region in ("US", "JP", "OTHER"):
            leaf = groups[f"{name}-{region}"]
            assert (leaf["url"], leaf["expected-status"]) == (url, status)
            assert leaf["type"] == "fallback"
            assert leaf["proxies"] == ["REJECT"]


def test_cursor_yaml_documents_fixed_kernel_probe_boundary():
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    assert groups["CURSOR"]["proxies"] == ["REJECT", "CURSOR-US", "CURSOR-JP", "CURSOR-OTHER"]
    assert not hasattr(config, "cursor_runtime_candidates")
    assert not hasattr(config, "cursor_dial_with_fallback")


def test_group_specs_empty_url_inherits_provider_probe_url():
    document = yaml.safe_load(_render("tun"))
    group = next(item for item in document["proxy-groups"] if item["name"] == "AUTO-FOREIGN")
    group["url"] = ""
    specs = config.group_specs(yaml.safe_dump(document, sort_keys=False))
    spec = next(item for item in specs if item["name"] == "AUTO-FOREIGN")
    assert spec["url"] == config.AUTO_FOREIGN_URL



def test_group_specs_proxies_only_group_inherits_kernel_default_url():
    document = yaml.safe_load(_render("tun"))
    target = next(group for group in document["proxy-groups"] if group["name"] == "AUTO-FOREIGN")
    target.pop("use", None)
    target["proxies"] = ["manual-node"]
    target.pop("url", None)
    spec = next(item for item in config.group_specs(yaml.safe_dump(document, sort_keys=False))
                if item["name"] == "AUTO-FOREIGN")
    assert spec["url"] == "https://www.gstatic.com/generate_204"

def test_cursor_audit_rejects_drift():
    document = yaml.safe_load(_render("tun"))
    cursor = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR")
    cursor["proxies"] = ["REJECT", "CURSOR-US"]  # lost the JP/other buckets
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    cursor = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR")
    del cursor["empty-fallback"]  # empty pool must never fall through
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    cursor = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR")
    cursor["proxies"] = ["DIRECT"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"] = [
        rule for rule in document["rules"]
        if rule != "DOMAIN,agentn.global.api5.cursor.sh,CURSOR-AGENTN"
    ]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


@pytest.mark.parametrize(("field", "value"), [
    ("url", "https://wrong.example/"), ("timeout", 7), ("lazy", True),
    ("max-failed-times", 9),
])
def test_cursor_audit_rejects_leaf_probe_parameter_drift(field, value):
    document = yaml.safe_load(_render("tun"))
    leaf = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR-US")
    leaf[field] = value
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


@pytest.mark.parametrize(("field", "value"), [
    ("url", "https://wrong.example/"), ("expected-status", 201),
])
def test_cursor_audit_rejects_parent_success_gate_drift(field, value):
    document = yaml.safe_load(_render("tun"))
    parent = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR")
    parent[field] = value
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_cursor_source_combinations_valid_nodes_and_supplement():
    """Cursor endpoint groups always draw from their own dedicated provider."""
    document = yaml.safe_load(_render_valid("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    for name in config.CURSOR_PROBES:
        provider_name, _file = config.CURSOR_PROVIDERS[name]
        assert groups[name]["proxies"] == ["REJECT", f"{name}-US", f"{name}-JP", f"{name}-OTHER"]
        expected_use = [provider_name]
        if name == config.CURSOR_AGENTN_GROUP:
            expected_use.append(config.CURSOR_AGENTN_VALID_PROVIDER)
        for region in ("US", "JP", "OTHER"):
            assert groups[f"{name}-{region}"]["use"] == expected_use
    for region in ("US", "JP", "OTHER"):
        assert groups[f"{config.CURSOR_WEB_GROUP}-{region}"]["use"] == [
            config.CURSOR_PROVIDERS["CURSOR"][0],
            config.CURSOR_WEB_VALID_PROVIDER,
        ]

    text = config.render(
        _template(),
        secret=SECRET,
        subscription_url=URL,
        interval_minutes=30,
        mode="tun",
        valid_nodes=True,
        source1_supplement_path="./providers/source1.yaml",
    )
    document = yaml.safe_load(text)
    groups = {group["name"]: group for group in document["proxy-groups"]}
    for name in config.CURSOR_PROBES:
        use = groups[f"{name}-US"]["use"]
        expected_use = [config.CURSOR_PROVIDERS[name][0]]
        if name == config.CURSOR_AGENTN_GROUP:
            expected_use.append(config.CURSOR_AGENTN_VALID_PROVIDER)
        assert use == expected_use
        assert len(use) == len(set(use)), "provider list must be deduplicated"
        assert "DIRECT" not in use
    for region in ("US", "JP", "OTHER"):
        assert groups[f"{config.CURSOR_WEB_GROUP}-{region}"]["use"] == [
            config.CURSOR_PROVIDERS["CURSOR"][0],
            config.CURSOR_WEB_VALID_PROVIDER,
            config.CURSOR_WEB_SOURCE1_PROVIDER,
        ]


def test_cursor_agentn_node_valid_provider_is_gated_and_scoped():
    """The optional AgentN valid pool is presence-gated, strictly scoped and
    forced onto certificate verification."""
    # Disabled: no provider, leaves keep the single base provider.
    plain = yaml.safe_load(_render("tun"))
    assert config.CURSOR_AGENTN_VALID_PROVIDER not in plain["proxy-providers"]
    groups = {group["name"]: group for group in plain["proxy-groups"]}
    for region in ("US", "JP", "OTHER"):
        assert groups[f"CURSOR-AGENTN-{region}"]["use"] == [
            config.CURSOR_PROVIDERS["CURSOR-AGENTN"][0]
        ]
    assert "interval" not in groups["CURSOR-AGENTN"]

    # Enabled: attached after cursor-agentn on the three AgentN leaves only.
    document = yaml.safe_load(_render_valid("tun"))
    providers = document["proxy-providers"]
    provider = providers[config.CURSOR_AGENTN_VALID_PROVIDER]
    assert provider["type"] == "file"
    assert provider["path"] == config.VALID_PROVIDER_PATH
    assert provider["interval"] == 60
    assert provider["override"] == {
        "skip-cert-verify": False,
        "additional-suffix": config.CURSOR_AGENTN_VALID_SUFFIX,
    }
    probe = provider["health-check"]
    agentn_url, agentn_status = config.CURSOR_PROBES["CURSOR-AGENTN"][:2]
    assert (probe["url"], probe["expected-status"]) == (agentn_url, agentn_status)
    assert probe["interval"] == 60
    assert probe["timeout"] == 8000
    assert probe["lazy"] is False

    groups = {group["name"]: group for group in document["proxy-groups"]}
    agentn_use = [
        config.CURSOR_PROVIDERS["CURSOR-AGENTN"][0],
        config.CURSOR_AGENTN_VALID_PROVIDER,
    ]
    for region in ("US", "JP", "OTHER"):
        assert groups[f"CURSOR-AGENTN-{region}"]["use"] == agentn_use
    parent = groups["CURSOR-AGENTN"]
    assert parent["proxies"] == ["REJECT", "CURSOR-AGENTN-US", "CURSOR-AGENTN-JP", "CURSOR-AGENTN-OTHER"]
    assert parent["interval"] == config.CURSOR_AGENTN_PROBE_INTERVAL
    assert parent["timeout"] == 8000
    assert parent["lazy"] is False

    # Safe membership: no other group may draw from the optional provider.
    agentn_leaves = {f"CURSOR-AGENTN-{region}" for region in ("US", "JP", "OTHER")}
    for name, group in groups.items():
        if name in agentn_leaves:
            continue
        assert config.CURSOR_AGENTN_VALID_PROVIDER not in (group.get("use") or [])
    for name in ("CURSOR", "CURSOR-API5"):
        for region in ("US", "JP", "OTHER"):
            assert groups[f"{name}-{region}"]["use"] == [
                config.CURSOR_PROVIDERS[name][0]
            ]

    # Certificate strictness: the override must keep verification forced.
    broken = yaml.safe_load(_render_valid("tun"))
    broken["proxy-providers"][config.CURSOR_AGENTN_VALID_PROVIDER]["override"] = {
        "skip-cert-verify": True
    }
    with pytest.raises(config.RenderError):
        config.audit(
            yaml.safe_dump(broken, allow_unicode=True, sort_keys=False),
            mode="tun",
            valid_nodes=True,
        )

    # Exact override: dropping the required name suffix is rejected.
    broken = yaml.safe_load(_render_valid("tun"))
    broken["proxy-providers"][config.CURSOR_AGENTN_VALID_PROVIDER]["override"] = {
        "skip-cert-verify": False
    }
    with pytest.raises(config.RenderError):
        config.audit(
            yaml.safe_dump(broken, allow_unicode=True, sort_keys=False),
            mode="tun",
            valid_nodes=True,
        )

    # Tamper rejection: a non-AgentN leaf may not borrow the provider.
    broken = yaml.safe_load(_render_valid("tun"))
    for group in broken["proxy-groups"]:
        if group["name"] == "CURSOR-API5-US":
            group["use"] = [*group["use"], config.CURSOR_AGENTN_VALID_PROVIDER]
    with pytest.raises(config.RenderError):
        config.audit(
            yaml.safe_dump(broken, allow_unicode=True, sort_keys=False),
            mode="tun",
            valid_nodes=True,
        )

    # An enabled document cannot silently pass as a disabled render.
    with pytest.raises(config.RenderError):
        config.audit(
            yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
            mode="tun",
            valid_nodes=False,
        )


def test_cursor_web_exact_route_and_optional_providers():
    document = yaml.safe_load(_render_valid("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    providers = document["proxy-providers"]
    provider = providers[config.CURSOR_WEB_VALID_PROVIDER]
    assert provider["type"] == "file"
    assert provider["path"] == config.VALID_PROVIDER_PATH
    assert provider["interval"] == 60
    assert provider["override"] == {
        "skip-cert-verify": False,
        "additional-suffix": config.CURSOR_WEB_VALID_SUFFIX,
    }
    probe = provider["health-check"]
    assert (probe["url"], probe["expected-status"]) == ("https://cursor.com/", 200)
    assert probe["timeout"] == 8000
    assert probe["lazy"] is False
    assert config.CURSOR_WEB_SOURCE1_PROVIDER not in providers

    parent = groups[config.CURSOR_WEB_GROUP]
    assert parent["type"] == "fallback"
    assert parent["proxies"] == ["REJECT", "CURSOR-WEB-US", "CURSOR-WEB-JP", "CURSOR-WEB-OTHER"]
    assert parent["url"] == "https://cursor.com/"
    assert parent["expected-status"] == 200
    assert parent["interval"] == 30
    assert parent["timeout"] == 8000
    assert parent["lazy"] is False
    assert parent["empty-fallback"] == "REJECT"
    for region in ("US", "JP", "OTHER"):
        leaf = groups[f"CURSOR-WEB-{region}"]
        assert leaf["hidden"] is True
        assert leaf["proxies"] == ["REJECT"]
        assert leaf["use"] == [
            config.CURSOR_PROVIDERS["CURSOR"][0],
            config.CURSOR_WEB_VALID_PROVIDER,
        ]

    rules = document["rules"]
    assert rules.count(config.CURSOR_WEB_RULE) == 1
    assert rules.index(config.CURSOR_WEB_RULE) < rules.index("DOMAIN-SUFFIX,cursor.com,CURSOR")
    for rule in ("DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP", "DOMAIN,api.origin.cursor.com,GROKBOT-ORIGIN"):
        assert rules.index(rule) < rules.index(config.CURSOR_WEB_RULE)


def test_cursor_auth_routes_probe_the_sign_in_endpoint():
    document = yaml.safe_load(_render_valid("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    auth = groups["CURSOR-AUTH"]
    assert auth["url"] == "https://authenticate.cursor.sh/"
    assert auth["expected-status"] == 200
    assert auth["proxies"] == ["REJECT"]
    assert auth["use"] == ["cursor-gateway", "cursor-web-node-valid"]
    rules = document["rules"]
    for host in (
        "auth.cursor.com",
        "authenticate.cursor.sh",
        "authenticator.cursor.sh",
        "authentication.cursor.sh",
        "prod.authentication.cursor.sh",
    ):
        assert config._first_domain_rule(rules, host)[1] == f"DOMAIN,{host},CURSOR-AUTH"
    assert config._first_domain_rule(rules, "api2.cursor.sh")[1] == "DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP"
    assert config._first_domain_rule(rules, "www.cursor.com")[1] == "DOMAIN-SUFFIX,cursor.com,CURSOR"


def test_cursor_web_source1_only_keeps_old_routes_isolated():
    document = yaml.safe_load(
        config.render(
            _template(),
            secret=SECRET,
            subscription_url=URL,
            interval_minutes=30,
            mode="tun",
            source1_supplement_path="./providers/source1.yaml",
        )
    )
    groups = {group["name"]: group for group in document["proxy-groups"]}
    providers = document["proxy-providers"]
    assert config.CURSOR_WEB_VALID_PROVIDER not in providers
    provider = providers[config.CURSOR_WEB_SOURCE1_PROVIDER]
    assert provider["type"] == "file"
    assert provider["path"] == "./providers/source1.yaml"
    assert provider["interval"] == 60
    assert provider["override"] == {
        "skip-cert-verify": False,
        "additional-suffix": config.CURSOR_WEB_SOURCE1_SUFFIX,
    }
    for region in ("US", "JP", "OTHER"):
        assert groups[f"CURSOR-WEB-{region}"]["use"] == [
            config.CURSOR_PROVIDERS["CURSOR"][0],
            config.CURSOR_WEB_SOURCE1_PROVIDER,
        ]

    # The existing CURSOR / AGENTN / API5 routes stay exactly as they were.
    for name in config.CURSOR_PROBES:
        provider_name, _file = config.CURSOR_PROVIDERS[name]
        assert groups[name]["proxies"] == ["REJECT", f"{name}-US", f"{name}-JP", f"{name}-OTHER"]
        for region in ("US", "JP", "OTHER"):
            assert groups[f"{name}-{region}"]["use"] == [provider_name]

    rules = document["rules"]
    assert config._first_domain_rule(rules, "docs.cursor.com")[1] == "DOMAIN-SUFFIX,cursor.com,CURSOR"
    assert not any(rule.startswith("DOMAIN,www.") for rule in rules)


def test_cursor_web_audit_rejects_malformed_or_drifted_topology():
    def art(doc):
        return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)

    def fresh():
        return yaml.safe_load(_render_valid("tun"))

    document = fresh()
    parent = next(g for g in document["proxy-groups"] if g["name"] == config.CURSOR_WEB_GROUP)
    parent["proxies"] = ["CURSOR-WEB-US", "CURSOR-WEB-JP", "CURSOR-WEB-OTHER"]
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    parent = next(g for g in document["proxy-groups"] if g["name"] == config.CURSOR_WEB_GROUP)
    parent["interval"] = 300
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    leaf = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR-WEB-US")
    leaf["use"] = [config.CURSOR_WEB_SOURCE1_PROVIDER]
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["rules"].remove(config.CURSOR_WEB_RULE)
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["rules"].remove(config.CURSOR_WEB_RULE)
    document["rules"].insert(
        document["rules"].index("DOMAIN-SUFFIX,cursor.com,CURSOR") + 1,
        config.CURSOR_WEB_RULE,
    )
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["rules"].append(config.CURSOR_WEB_RULE)
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["rules"].insert(1, "DOMAIN,www.cursor.com,CURSOR-WEB")
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["proxy-providers"][config.CURSOR_WEB_VALID_PROVIDER]["path"] = "./providers/other.yaml"
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["proxy-providers"][config.CURSOR_WEB_VALID_PROVIDER]["interval"] = 3600
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    del document["proxy-providers"][config.CURSOR_WEB_VALID_PROVIDER]
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    leaf = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR-WEB-OTHER")
    del leaf["empty-fallback"]
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)

    document = fresh()
    document["proxy-providers"][config.CURSOR_WEB_SOURCE1_PROVIDER] = {
        "type": "file",
        "path": "./providers/source1.yaml",
        "override": {"skip-cert-verify": False},
    }
    with pytest.raises(config.RenderError):
        config.audit(art(document), mode="tun", valid_nodes=True)


def _render_valid(mode: str = "tun") -> str:
    return config.render(
        _template(),
        secret=SECRET,
        subscription_url=URL,
        interval_minutes=30,
        mode=mode,
        valid_nodes=True,
    )


def test_valid_nodes_mode_switches_gpt_and_us_fast_to_the_valid_pool():
    """Assignment mode: GPT becomes the selector the stability entry manages,
    US-FAST draws from the measured pool, both stay fail-safe."""
    document = yaml.safe_load(_render_valid("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    valid_provider = document["proxy-providers"][config.VALID_PROVIDER_NAME]
    assert valid_provider["type"] == "file"
    assert valid_provider["path"] == config.VALID_PROVIDER_PATH
    assert valid_provider["health-check"]["enable"] is True

    gpt = groups["GPT"]
    assert gpt["type"] == "select"
    assert gpt["use"] == [config.VALID_PROVIDER_NAME]
    assert gpt["proxies"] == ["REJECT"], "cold load fails closed on the built-in REJECT"

    us_fast = groups["US-FAST"]
    assert us_fast["type"] == "fallback"
    assert us_fast["use"] == [config.VALID_PROVIDER_NAME]
    assert us_fast["filter"] == config.US_FILTER, "the strict US filter is unchanged"

    for name in config.GROKBOT_PROBES:
        group = groups[name]
        assert group["type"] == "select", "assignment mode pins a verified GROKBOT exit"
        assert group["proxies"] == ["REJECT"], "cold load fails closed"
        assert group["use"] == [config.VALID_PROVIDER_NAME]
        assert "url" not in group and "empty-fallback" not in group

    # the region subgroups keep drawing from the subscription pool
    for name in ("GPT-US", "GPT-SG", "GPT-JP"):
        assert groups[name]["use"] == ["subscription"]


def test_valid_nodes_mode_rerenders_reject_as_the_safe_first_member():
    """A cold load must be fail-closed: REJECT first, provider members after."""
    first = yaml.safe_load(_render_valid("tun"))
    again = yaml.safe_load(
        config.render(
            _template(),
            secret=SECRET,
            subscription_url=URL,
            interval_minutes=30,
            mode="tun",
            valid_nodes=True,
            source1_supplement_path="./providers/source1.yaml",
        )
    )
    for document in (first, again):
        gpt = next(g for g in document["proxy-groups"] if g["name"] == "GPT")
        assert gpt["proxies"] == ["REJECT"]
        assert gpt["use"] == [config.VALID_PROVIDER_NAME]


def test_valid_nodes_mode_audit_rejects_drift():
    document = yaml.safe_load(_render_valid("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    groups["GPT"]["type"] = "fallback"  # the entry cannot manage a fallback
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun", valid_nodes=True)

    document = yaml.safe_load(_render_valid("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    groups["GPT"]["proxies"] = ["AUTO-FOREIGN"]  # old default is no longer fail-closed
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun", valid_nodes=True)

    document = yaml.safe_load(_render_valid("tun"))
    del document["proxy-providers"][config.VALID_PROVIDER_NAME]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun", valid_nodes=True)

    # subscription mode must not silently accept the assignment shape either
    document = yaml.safe_load(_render_valid("tun"))
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun", valid_nodes=False)


def test_valid_nodes_mode_rejects_a_missing_file_provider():
    document = yaml.safe_load(_render("tun"))
    document["proxy-providers"][config.VALID_PROVIDER_NAME] = {
        "type": "file",
        "path": config.VALID_PROVIDER_PATH,
    }
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun", valid_nodes=True)


def test_grokbot_audit_rejects_drift():
    document = yaml.safe_load(_render("tun"))
    grokbot = next(g for g in document["proxy-groups"] if g["name"] == "GROKBOT")
    grokbot["proxies"] = ["GROKBOT-US", "GROKBOT-SG", "GROKBOT-JP", "DIRECT"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"] = [
        rule for rule in document["rules"] if rule != "DOMAIN,api2.cursor.sh,GROKBOT-DESKTOP"
    ]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    subgroup = next(g for g in document["proxy-groups"] if g["name"] == "GROKBOT-SG")
    subgroup["filter"] = "(?i)香港|HK"
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_policy_warns_when_grokbot_regions_match_nothing():
    """An empty GROKBOT region pool is a warning (other regions are eligible)."""
    # US/JP keep CURSOR satisfied; only the SG pool is empty here.
    report = policy.evaluate(["香港-01", "HK-02", "美国-01", "日本-01"])
    assert not report.errors
    assert report.grokbot == {"US": 1, "SG": 0, "JP": 1}
    assert any("GROKBOT-SG has no matching node" in warning for warning in report.warnings)
    good = policy.evaluate(["美国-01", "新加坡-01", "日本-01"])
    assert good.grokbot == {"US": 1, "SG": 1, "JP": 1}
    assert not any("GROKBOT" in warning for warning in good.warnings)


def test_proxy_select_has_no_raw_nodes_and_store_selected_false():
    document = yaml.safe_load(_render("tun"))
    groups = {group["name"]: group for group in document["proxy-groups"]}
    proxy = groups["PROXY"]
    assert proxy["type"] == "select"
    assert "use" not in proxy
    assert proxy["proxies"] == ["AUTO-FOREIGN", "US-FAST", "DIRECT"]
    assert document["profile"]["store-selected"] is False

    proxy["use"] = ["subscription"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_fake_ip_range_avoids_198_18():
    import ipaddress

    document = yaml.safe_load(_render("tun"))
    assert document["dns"]["fake-ip-range"] == "198.19.0.1/16"
    network = ipaddress.ip_network(document["dns"]["fake-ip-range"], strict=False)
    assert not network.overlaps(ipaddress.ip_network("198.18.0.0/16"))

    mixed = yaml.safe_load(_render("mixed"))
    assert "fake-ip-range" not in mixed["dns"]

    document["dns"]["fake-ip-range"] = "198.18.0.1/16"
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


# ---- P0: all-dead / empty pool capability --------------------------------


def test_kernel_capability_gate_blocks_old_and_unparseable_kernels():
    executor = FakeExecutor()
    executor.set(
        "/usr/local/bin/mihomo -v",
        (0, "Mihomo Meta v1.19.31 darwin arm64 with go1.26\n", ""),
    )
    with pytest.raises(config.RenderError, match="lacks the required"):
        config.require_kernel_capability("/usr/local/bin/mihomo", executor)

    executor.set(
        "/usr/local/bin/mihomo -v",
        (0, "Mihomo Meta v1.19.34 darwin arm64 with go1.26\n", ""),
    )
    assert config.require_kernel_capability("/usr/local/bin/mihomo", executor) == (1, 19, 34)

    executor.set("/usr/local/bin/mihomo -v", (0, "no version here\n", ""))
    with pytest.raises(config.RenderError, match="unrecognised"):
        config.require_kernel_capability("/usr/local/bin/mihomo", executor)

    executor.set("/usr/local/bin/mihomo -v", (127, "", "not found"))
    with pytest.raises(config.RenderError, match="cannot determine"):
        config.require_kernel_capability("/usr/local/bin/mihomo", executor)


def test_audit_requires_leading_reject_for_cursor_groups():
    document = yaml.safe_load(_render("tun"))
    cursor = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR")
    cursor["proxies"] = []  # all-dead would fall back to the first provider node
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="must begin with REJECT"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    cursor = next(g for g in document["proxy-groups"] if g["name"] == "CURSOR")
    cursor["proxies"] = ["DIRECT", "REJECT"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


@pytest.mark.parametrize("rule", [
    "GEOSITE,google,DIRECT",
    "DOMAIN-SUFFIX,chatgpt.com,DIRECT",
    "DOMAIN-SUFFIX,tiktok.com,DIRECT",
])
def test_audit_rejects_shadowing_protected_routes(rule):
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, rule)
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_audit_rejects_include_all_proxies():
    document = yaml.safe_load(_render("tun"))
    auto = next(g for g in document["proxy-groups"] if g["name"] == "AUTO-FOREIGN")
    auto["include-all-proxies"] = True
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="include-all-proxies"):
        config.audit(broken, mode="tun")


def test_audit_requires_the_domestic_direct_rules():
    document = yaml.safe_load(_render("tun"))
    document["rules"] = [r for r in document["rules"] if r != "GEOSITE,cn,DIRECT"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="GEOSITE,cn,DIRECT"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"] = [
        "GEOIP,cn,PROXY,no-resolve" if r == "GEOIP,cn,DIRECT,no-resolve" else r
        for r in document["rules"]
    ]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


def test_audit_rejects_a_shadowing_direct_rule():
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, "DOMAIN,api5.cursor.sh,DIRECT")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")


@pytest.mark.parametrize("rule", [
    "GEOSITE,google,GPT",
    "DOMAIN-SUFFIX,api.chatgpt.com,DIRECT",
    "DOMAIN-SUFFIX,api.tiktok.com,DIRECT",
])
def test_audit_rejects_protected_rule_shadowing_inserted_at_second(rule):
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, rule)
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


@pytest.mark.parametrize("mutation", [
    "replace_google_target",
    "insert_unmeasured_chatgpt",
    "insert_unmeasured_tiktok",
])
def test_audit_rejects_normalized_protected_route_mutations(mutation):
    document = yaml.safe_load(_render("tun"))
    if mutation == "replace_google_target":
        document["rules"] = [
            "GEOSITE,google,GPT" if rule == "GEOSITE,google,PROXY" else rule
            for rule in document["rules"]
        ]
    elif mutation == "insert_unmeasured_chatgpt":
        document["rules"].insert(1, "DOMAIN-SUFFIX,unmeasured.chatgpt.com,DIRECT")
    else:
        document["rules"].insert(1, "DOMAIN-SUFFIX,unmeasured.tiktok.com,DIRECT")
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


@pytest.mark.parametrize("rule", ["GEOSITE,openai,DIRECT", "GEOSITE,tiktok,DIRECT"])
def test_audit_rejects_early_category_rules(rule):
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, rule)
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_audit_requires_google_category_anchor():
    document = yaml.safe_load(_render("tun"))
    document["rules"].remove("GEOSITE,google,PROXY")
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")



@pytest.mark.parametrize("rule", [
    "DOMAIN-SUFFIX,openai.com,DIRECT",
    "DOMAIN,api.openai.com,DIRECT",
    "DOMAIN,google.com,DIRECT",
    "DOMAIN-SUFFIX,jinritemai.com,VIETNAM",
    "GEOSITE,google,proxy",
])
def test_audit_rejects_protected_target_or_case_bypass(rule):
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, rule)
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_audit_accepts_normalized_geosite_anchor_and_same_target_precedence():
    document = yaml.safe_load(_render("tun"))
    rules = document["rules"]
    rules[rules.index("GEOSITE,google,PROXY")] = "GEOSITE, Google , PROXY"
    rules.insert(1, "DOMAIN-SUFFIX,api.chatgpt.com,GPT")
    config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


@pytest.mark.parametrize("rule", ["MATCH,proxy", "DOMAIN-SUFFIX,openai.com,gpt"])
def test_audit_rejects_kernel_case_sensitive_target_bypasses(rule):
    document = yaml.safe_load(_render("tun"))
    if rule.startswith("MATCH,"):
        document["rules"][-1] = rule
    else:
        document["rules"].append(rule)
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


@pytest.mark.parametrize("rule", [
    "DOMAIN,api.chatgpt.com,GPT",
    "DOMAIN-SUFFIX, ChatGPT.com , GPT",
])
def test_audit_accepts_protected_chatgpt_exact_and_normalized_anchor(rule):
    document = yaml.safe_load(_render("tun"))
    if rule.startswith("DOMAIN,"):
        document["rules"].insert(1, rule)
    else:
        document["rules"][document["rules"].index("DOMAIN-SUFFIX,chatgpt.com,GPT")] = rule
    config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_audit_rejects_removed_tiktok_anchor():
    document = yaml.safe_load(_render("tun"))
    document["rules"].remove("GEOSITE,tiktok,VIETNAM")
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_audit_rejects_kernel_semantics_bypasses():
    """Rule-priority bypasses: regex heads, unmeasured exact domains, a second
    GEOIP verdict and certificate-verification weakening are all refused."""
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(3, "DOMAIN-REGEX,(?i).*cursor.*,CURSOR")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="outside the policy allowlist"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(3, "DOMAIN,unmeasured.example,CURSOR")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="outside the measured allowlist"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(3, "GEOIP,us,DIRECT,no-resolve")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    # Insert before MATCH so the duplicate GEOIP verdict (not rule ordering) is
    # what the audit rejects.
    document["rules"].insert(len(document["rules"]) - 1, "GEOIP,cn,DIRECT,no-resolve")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="exactly one GEOIP"):
        config.audit(broken, mode="tun")


def test_audit_rejects_cursor_rule_gaps():
    """Out-of-sample Cursor DIRECT, a domestic reject and a whole-internet
    reject must all be refused, and Cursor rules may not fall behind DIRECT."""
    document = yaml.safe_load(_render("tun"))
    cursor_index = document["rules"].index("DOMAIN-SUFFIX,cursor.com,CURSOR")
    document["rules"].insert(cursor_index, "DOMAIN-SUFFIX,unmeasured.cursor.com,DIRECT")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="out-of-sample Cursor"):
        config.audit(broken, mode="tun")


@pytest.mark.parametrize("inserted", [
    "DOMAIN-SUFFIX,other.cursor.com,DIRECT",
    "GEOSITE,google,REJECT",
])
def test_audit_rejects_shadowing_or_reject_rules(inserted):
    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, inserted)
    with pytest.raises(config.RenderError):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")


def test_audit_requires_fixed_match_exit():
    document = yaml.safe_load(_render("tun"))
    document["rules"][-1] = "MATCH,REJECT"
    with pytest.raises(config.RenderError, match="MATCH rule must target PROXY"):
        config.audit(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, "GEOSITE,cn,REJECT")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="GEOSITE,cn must route DIRECT"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["rules"].insert(1, "IP-CIDR,0.0.0.0/0,REJECT,no-resolve")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    rule = "DOMAIN-SUFFIX,cursor.com,CURSOR"
    document["rules"].remove(rule)
    document["rules"].insert(document["rules"].index("GEOSITE,cn,DIRECT") + 1, rule)
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="must precede the domestic"):
        config.audit(broken, mode="tun")


def test_audit_and_converter_reject_skip_cert_verify():
    broken = _render("tun").replace("mode: rule", "skip-cert-verify: true\nmode: rule", 1)
    with pytest.raises(config.RenderError, match="certificate verification"):
        config.audit(broken, mode="tun")

    # The rendered config never weakens verification: no literal bypass may
    # appear, and every runtime provider *forces* verification through its
    # override block - the only knob that also reaches the http providers
    # mihomo fetches and parses itself.
    rendered = _render("tun")
    assert re.search(r"skip-cert-verify\s*:\s*(?:true|yes|on)\b", rendered, re.I) is None
    document = yaml.safe_load(rendered)
    providers = document.get("proxy-providers") or {}
    assert providers, "the render must declare proxy providers"
    for provider in providers.values():
        assert provider.get("override") == {"skip-cert-verify": False}
        assert "skip-cert-verify" not in (provider.get("health-check") or {})

    document = yaml.safe_load(_render("tun"))
    cn_index = document["rules"].index("GEOSITE,cn,DIRECT")
    document["rules"].insert(cn_index, "DOMAIN-SUFFIX,cn,PROXY")
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="shadowed"):
        config.audit(broken, mode="tun")


def test_audit_rejects_unknown_group_member_and_provider():
    document = yaml.safe_load(_render("tun"))
    auto = next(g for g in document["proxy-groups"] if g["name"] == "AUTO-FOREIGN")
    auto["proxies"] = ["MYSTERY-NODE"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="unknown member"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    auto = next(g for g in document["proxy-groups"] if g["name"] == "AUTO-FOREIGN")
    auto["use"] = ["unknown-provider"]
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="unknown provider"):
        config.audit(broken, mode="tun")


def test_audit_rejects_provider_probe_drift():
    document = yaml.safe_load(_render("tun"))
    document["proxy-providers"]["subscription"]["health-check"]["lazy"] = True
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="lazy"):
        config.audit(broken, mode="tun")

    document = yaml.safe_load(_render("tun"))
    document["proxy-providers"]["subscription"]["health-check"]["timeout"] = 5000
    broken = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    with pytest.raises(config.RenderError, match="timeout"):
        config.audit(broken, mode="tun")
