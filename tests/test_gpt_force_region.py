"""GPT must only egress through US -> SG -> JP, never HK/TW/other regions.

Regression: a manually pinned Hong Kong node stayed selected because the policy
held any healthy current node.  The rule is now explicit: a current node outside
US/SG/JP is corrected immediately to the fastest node of the highest allowed
region (US, then SG, then JP).
"""

import contextlib
import datetime as dt
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.abspath(os.path.join(HERE, os.pardir, "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import gpt_stability_policy as policy  # noqa: E402
import gpt_switch_entry as entry  # noqa: E402

NOW = dt.datetime(2026, 12, 6, 17, 0, 0)
TS = policy.iso(NOW)


def node(name, region, alive=True, delay=500, readback=True):
    return policy.NodeSnapshot(
        name=name, region=region, alive=alive, delay_ms=delay if alive else None,
        measured_at=TS, readback_ok=readback, source="round",
    )


def decide(current, nodes):
    snapshot = policy.RoundSnapshot(current, tuple(nodes))
    return policy.decide(snapshot, {}, policy.PolicyConfig(), NOW)


class ForceRegionPolicyTest(unittest.TestCase):
    def test_foreign_current_switches_to_us_even_if_sg_is_faster(self):
        result = decide("香港01-×2-客户端", [
            node("香港01-×2-客户端", None, delay=100),
            node("美国05-×1-客户端", "US", delay=900),
            node("新加坡04-×0.3", "SG", delay=150),
            node("日本01-×1-客户端", "JP", delay=200),
        ])
        self.assertEqual(result.action, policy.ACTION_FORCE_REGION)
        self.assertEqual(result.target, "美国05-×1-客户端")
        self.assertEqual(result.region, "US")
        self.assertEqual(result.reason, "force_allowed_region")

    def test_falls_back_to_singapore_when_no_us_node_is_alive(self):
        result = decide("香港01-×2-客户端", [
            node("香港01-×2-客户端", None, delay=100),
            node("美国05-×1-客户端", "US", alive=False),
            node("新加坡04-×0.3", "SG", delay=400),
            node("日本01-×1-客户端", "JP", delay=100),
        ])
        self.assertEqual(result.action, policy.ACTION_FORCE_REGION)
        self.assertEqual(result.target, "新加坡04-×0.3")

    def test_falls_back_to_japan_last(self):
        result = decide("台湾01-×0.3", [
            node("台湾01-×0.3", None, delay=100),
            node("日本01-×1-客户端", "JP", delay=100),
        ])
        self.assertEqual(result.action, policy.ACTION_FORCE_REGION)
        self.assertEqual(result.target, "日本01-×1-客户端")

    def test_holds_when_no_allowed_region_is_alive(self):
        result = decide("香港01-×2-客户端", [
            node("香港01-×2-客户端", None, delay=100),
            node("香港02-×0.3", None, delay=120),
        ])
        self.assertEqual(result.action, policy.ACTION_HOLD)
        self.assertEqual(result.reason, "hold_region_unknown")

    def test_source3_bridge_is_not_yanked(self):
        result = decide("源3独立GPT", [
            node("源3独立GPT", None, delay=300),
            node("美国05-×1-客户端", "US", delay=500),
        ])
        self.assertEqual(result.action, policy.ACTION_HOLD)
        self.assertEqual(result.reason, "hold_current_healthy")

    def test_healthy_us_current_still_holds(self):
        result = decide("美国05-×1-客户端", [
            node("美国05-×1-客户端", "US", delay=500),
            node("美国01-×1-客户端", "US", delay=100),
        ])
        self.assertEqual(result.action, policy.ACTION_HOLD)
        self.assertEqual(result.reason, "hold_current_healthy")


class _FakeController:
    def __init__(self, current, members, nodes):
        self.current = current
        self.members = tuple(members)
        self.nodes = tuple(nodes)
        self.puts = []

    def read_group(self, group):
        return entry.GroupView(self.current, "selector", self.members)

    def probe(self, names, fresh=False):
        wanted = set(names)
        return entry.ProbeRound(tuple(n for n in self.nodes if n.name in wanted), True)

    def put(self, group, name):
        self.puts.append((group, name))
        self.current = name

    def selected(self, group):
        return self.current


class _Store:
    def __init__(self):
        self.payload = {}

    def load(self):
        return self.payload

    def save(self, payload):
        self.payload = payload


class ForceRegionEntryTest(unittest.TestCase):
    def test_force_region_action_is_put_and_read_back(self):
        nodes = [
            node("香港01-×2-客户端", None, delay=100),
            node("美国05-×1-客户端", "US", delay=500),
            node("新加坡04-×0.3", "SG", delay=100),
        ]
        controller = _FakeController(
            "香港01-×2-客户端", [n.name for n in nodes], nodes)
        result = entry.run_once(
            "GPT", controller, _Store(), lambda: NOW,
            lambda name: contextlib.nullcontext(),
        )
        self.assertEqual(result.action, policy.ACTION_FORCE_REGION)
        self.assertEqual(result.result, "switched")
        self.assertEqual(controller.puts, [("GPT", "美国05-×1-客户端")])
        self.assertEqual(result.readback, "match")


if __name__ == "__main__":
    unittest.main()
