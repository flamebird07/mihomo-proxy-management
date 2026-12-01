"""Unit tests for scripts/configure-windows-site-egress.py (offline, no network).

Run:
    python -m unittest discover -s tests -p test_windows_site_egress.py -v

All fixtures are synthetic; no production config, endpoint or credential is used.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure-windows-site-egress.py"
_spec = importlib.util.spec_from_file_location("configure_windows_site_egress", str(_SCRIPT))
gen = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gen
_spec.loader.exec_module(gen)

NODE_NAME = gen.NODE_NAME
NIC = "Ethernet"
DOMAINS = ["opencode.ai", "wmsxwd-3.men"]

BASE_CONFIG = """\
mode: rule
proxies:
  - name: SINGAPORE
    type: ss
    server: 203.0.113.10
    port: 8388
    cipher: aes-128-gcm
    password: placeholder-not-a-real-secret
  - name: HK-01
    type: ss
    server: 203.0.113.11
    port: 8388
    cipher: aes-128-gcm
    password: placeholder-not-a-real-secret
proxy-groups:
  - name: AUTO-FOREIGN
    type: select
    proxies: [SINGAPORE, HK-01]
rules:
  - DOMAIN,opencode.ai,AUTO-FOREIGN
  - DOMAIN-SUFFIX,wmsxwd-3.men,AUTO-FOREIGN
  - DOMAIN-SUFFIX,wmsxwd-3.men,DIRECT,no-resolve
  - DOMAIN-KEYWORD,ads,REJECT
  - DOMAIN-SUFFIX,example.org,REJECT
  - GEOIP,CN,DIRECT
  - MATCH,AUTO-FOREIGN
"""

# Variants that cannot be produced by text-splicing into BASE_CONFIG.
GROUP_COLLISION_CONFIG = """\
mode: rule
proxies:
  - name: SINGAPORE
    type: ss
    server: 203.0.113.10
    port: 8388
    cipher: aes-128-gcm
    password: placeholder-not-a-real-secret
proxy-groups:
  - name: Windows-Site-Egress
    type: select
    proxies: [SINGAPORE]
rules:
  - MATCH,DIRECT
"""

PROVIDER_COLLISION_CONFIG = """\
mode: rule
proxies:
  - name: SINGAPORE
    type: ss
    server: 203.0.113.10
    port: 8388
    cipher: aes-128-gcm
    password: placeholder-not-a-real-secret
rule-providers:
  Windows-Site-Egress:
    type: http
    url: https://provider.example.invalid/rules.yaml
rules:
  - MATCH,DIRECT
"""


class SiteEgressTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="site-egress-tests-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def run_generate(self, input_path, output_name="candidate.yaml",
                     domains=DOMAINS, nic=NIC, pin_default_interface=False):
        output = self.tmp / output_name
        summary = gen.generate(input_path, output, nic, list(domains),
                               pin_default_interface=pin_default_interface)
        return output, summary

    # --- core behaviour ---------------------------------------------------

    def test_two_targets_replaced_and_prepended_preserving_other_rules(self):
        source = self.write("base.yaml", BASE_CONFIG)
        output, summary = self.run_generate(source)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(document["rules"][:2], [
            "DOMAIN-SUFFIX,opencode.ai,Windows-Site-Egress",
            "DOMAIN-SUFFIX,wmsxwd-3.men,Windows-Site-Egress",
        ])
        self.assertNotIn("DOMAIN,opencode.ai,AUTO-FOREIGN", document["rules"])
        self.assertNotIn("DOMAIN-SUFFIX,wmsxwd-3.men,AUTO-FOREIGN", document["rules"])
        self.assertNotIn("DOMAIN-SUFFIX,wmsxwd-3.men,DIRECT,no-resolve", document["rules"])
        self.assertEqual(document["rules"][2:], [
            "DOMAIN-KEYWORD,ads,REJECT",
            "DOMAIN-SUFFIX,example.org,REJECT",
            "GEOIP,CN,DIRECT",
            "MATCH,AUTO-FOREIGN",
        ])
        self.assertIn({"name": NODE_NAME, "type": "direct", "interface-name": NIC},
                      document["proxies"])
        self.assertEqual(document["mode"], "rule")
        self.assertEqual(document["proxy-groups"][0]["name"], "AUTO-FOREIGN")
        self.assertEqual(summary["node"], "created")
        self.assertEqual(summary["rules_removed"], 3)

    def test_rerun_from_previous_output_is_text_identical(self):
        source = self.write("base.yaml", BASE_CONFIG)
        first, _ = self.run_generate(source, output_name="first.yaml")
        second, _ = self.run_generate(first, output_name="second.yaml")
        self.assertEqual(first.read_text(encoding="utf-8"),
                         second.read_text(encoding="utf-8"))
        document = yaml.safe_load(second.read_text(encoding="utf-8"))
        egress = [p for p in document["proxies"] if p.get("name") == NODE_NAME]
        self.assertEqual(len(egress), 1)
        self.assertEqual(egress[0],
                         {"name": NODE_NAME, "type": "direct", "interface-name": NIC})

    def test_reuse_identical_existing_node(self):
        text = BASE_CONFIG.replace(
            "proxy-groups:",
            "  - name: Windows-Site-Egress\n"
            "    type: direct\n"
            "    interface-name: Ethernet\n"
            "proxy-groups:",
        )
        source = self.write("base.yaml", text)
        output, summary = self.run_generate(source)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        egress = [p for p in document["proxies"] if p.get("name") == NODE_NAME]
        self.assertEqual(len(egress), 1)
        self.assertEqual(egress[0],
                         {"name": NODE_NAME, "type": "direct", "interface-name": NIC})
        self.assertEqual(summary["node"], "reused")

    def test_absent_mode_defaults_to_rule(self):
        source = self.write("base.yaml", BASE_CONFIG.replace("mode: rule\n", ""))
        output, _ = self.run_generate(source)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertNotIn("mode", document)
        self.assertEqual(document["rules"][0],
                         "DOMAIN-SUFFIX,opencode.ai,Windows-Site-Egress")

    def test_missing_rules_key_creates_rules(self):
        source = self.write("base.yaml", BASE_CONFIG.split("rules:")[0])
        output, _ = self.run_generate(source)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(document["rules"], [
            "DOMAIN-SUFFIX,opencode.ai,Windows-Site-Egress",
            "DOMAIN-SUFFIX,wmsxwd-3.men,Windows-Site-Egress",
        ])

    # --- pinned default interface (S3) ------------------------------------

    def test_default_leaves_existing_top_level_interface_name_untouched(self):
        text = BASE_CONFIG.replace(
            "mode: rule\n", "mode: rule\ninterface-name: WrongNIC\n")
        source = self.write("base.yaml", text)
        output, summary = self.run_generate(source)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(document["interface-name"], "WrongNIC")
        self.assertFalse(summary["pinned_default_interface"])

    def test_default_does_not_add_top_level_interface_name(self):
        source = self.write("base.yaml", BASE_CONFIG)
        output, summary = self.run_generate(source)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertNotIn("interface-name", document)
        self.assertFalse(summary["pinned_default_interface"])

    def test_pin_sets_top_level_interface_name_when_absent(self):
        source = self.write("base.yaml", BASE_CONFIG)
        output, summary = self.run_generate(source, pin_default_interface=True)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(document["interface-name"], NIC)
        self.assertIn({"name": NODE_NAME, "type": "direct", "interface-name": NIC},
                      document["proxies"])
        self.assertTrue(summary["pinned_default_interface"])

    def test_pin_same_top_level_value_is_idempotent(self):
        text = BASE_CONFIG.replace(
            "mode: rule\n", f"mode: rule\ninterface-name: {NIC}\n")
        source = self.write("base.yaml", text)
        output, summary = self.run_generate(source, output_name="first.yaml",
                                            pin_default_interface=True)
        document = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(document["interface-name"], NIC)
        self.assertTrue(summary["pinned_default_interface"])
        second, _ = self.run_generate(output, output_name="second.yaml",
                                      pin_default_interface=True)
        self.assertEqual(output.read_text(encoding="utf-8"),
                         second.read_text(encoding="utf-8"))

    def test_pin_refuses_conflicting_top_level_value(self):
        text = BASE_CONFIG.replace(
            "mode: rule\n", "mode: rule\ninterface-name: WrongNIC\n")
        source = self.write("base.yaml", text)
        output = self.tmp / "candidate.yaml"
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS,
                         pin_default_interface=True)
        self.assertFalse(output.exists())

    # --- refusals ---------------------------------------------------------

    def test_reject_existing_output_file(self):
        source = self.write("base.yaml", BASE_CONFIG)
        output = self.write("candidate.yaml", "existing: content\n")
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS)
        self.assertEqual(output.read_text(encoding="utf-8"), "existing: content\n")

    def test_reject_same_input_output(self):
        source = self.write("base.yaml", BASE_CONFIG)
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, source, NIC, DOMAINS)

    def test_reject_existing_group_name_collision(self):
        source = self.write("group-collision.yaml", GROUP_COLLISION_CONFIG)
        output = self.tmp / "candidate.yaml"
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS)
        self.assertFalse(output.exists())

    def test_reject_provider_name_collision(self):
        source = self.write("provider-collision.yaml", PROVIDER_COLLISION_CONFIG)
        output = self.tmp / "candidate.yaml"
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS)
        self.assertFalse(output.exists())

    def test_reject_existing_node_with_different_structure(self):
        text = BASE_CONFIG.replace(
            "proxy-groups:",
            "  - name: Windows-Site-Egress\n"
            "    type: direct\n"
            "    interface-name: WrongNIC\n"
            "proxy-groups:",
        )
        source = self.write("base.yaml", text)
        output = self.tmp / "candidate.yaml"
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS)
        self.assertFalse(output.exists())

    def test_reject_duplicate_same_name_nodes(self):
        dup = ("  - name: Windows-Site-Egress\n"
               "    type: direct\n"
               "    interface-name: Ethernet\n")
        text = BASE_CONFIG.replace("proxy-groups:", dup + dup + "proxy-groups:")
        source = self.write("base.yaml", text)
        output = self.tmp / "candidate.yaml"
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS)
        self.assertFalse(output.exists())

    def test_reject_invalid_domains(self):
        source = self.write("base.yaml", BASE_CONFIG)
        output = self.tmp / "candidate.yaml"
        bad_values = [
            "https://opencode.ai",  # URL
            "*.men",                # wildcard / rule syntax
            "opencode.ai/",         # trailing path
            "\u4e2d\u6587.example",  # non-ASCII
            "localhost",            # single label
            "bad_.example",         # underscore label
            "-lead.example",        # leading hyphen
            "opencode.ai:443",      # port
        ]
        for value in bad_values:
            with self.subTest(domain=value):
                with self.assertRaises(gen.ConfigError):
                    gen.generate(source, output, NIC, [value])
        with self.subTest(domain="duplicate, case-insensitive"):
            with self.assertRaises(gen.ConfigError):
                gen.generate(source, output, NIC, ["a.example", "A.EXAMPLE"])
        self.assertFalse(output.exists())

    def test_reject_non_rule_mode(self):
        source = self.write("base.yaml", BASE_CONFIG.replace("mode: rule", "mode: global"))
        output = self.tmp / "candidate.yaml"
        with self.assertRaises(gen.ConfigError):
            gen.generate(source, output, NIC, DOMAINS)
        self.assertFalse(output.exists())

    # --- hygiene ----------------------------------------------------------

    def test_input_file_untouched(self):
        source = self.write("base.yaml", BASE_CONFIG)
        before = source.read_bytes()
        self.run_generate(source)
        self.assertEqual(source.read_bytes(), before)

    def test_stdout_never_contains_credentials_or_source_yaml(self):
        source = self.write("base.yaml", BASE_CONFIG)
        output = self.tmp / "candidate.yaml"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = gen.main([
                "--input", str(source),
                "--output", str(output),
                "--interface-name", NIC,
                "--domain", DOMAINS[0],
                "--domain", DOMAINS[1],
            ])
        self.assertEqual(code, 0)
        stdout = buffer.getvalue()
        self.assertNotIn("placeholder-not-a-real-secret", stdout)
        self.assertNotIn("203.0.113.10", stdout)
        self.assertNotIn("password", stdout)
        summary = json.loads(stdout)
        self.assertEqual(summary["domains"], DOMAINS)
        self.assertEqual(summary["node"], "created")

    def test_error_path_does_not_echo_source_yaml(self):
        source = self.write("base.yaml",
                            "mode: global\npassword: placeholder-not-a-real-secret\n")
        output = self.tmp / "candidate.yaml"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gen.main(["--input", str(source), "--output", str(output),
                             "--interface-name", NIC, "--domain", "opencode.ai"])
        self.assertEqual(code, 2)
        combined = out.getvalue() + err.getvalue()
        self.assertNotIn("placeholder-not-a-real-secret", combined)
        self.assertNotIn("yaml", combined.lower().splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
