"""File-provider nodes must be probed through their provider health state.

Regression: ``node-valid`` is a ``type: file`` provider. On mihomo v1.19.28
its standalone nodes are absent from ``/proxies``, so ``/proxies/{name}/delay``
answers 404 and ``request_delay`` reported them as dead. Every provider-only
candidate then looked dead, the round became ``probe_suspect_all_dead`` and the
GPT selector stayed pinned to a dead inline node instead of moving to a healthy
provider node (seen 2026-12-06 14:24).

No network: ``urllib.request.urlopen`` is replaced with a dispatcher.
"""

import importlib.util
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.abspath(os.path.join(HERE, os.pardir, "scripts"))
SCRIPT = os.path.join(SCRIPTS, "proxy-auto-switch.py")

if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

spec = importlib.util.spec_from_file_location("proxy_auto_switch_provider_probe", SCRIPT)
pas = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pas
spec.loader.exec_module(pas)

API = "http://127.0.0.1:9"
TARGET = "https://chatgpt.com/robots.txt"
NODE = "香港01-×2-客户端"
INLINE = "台湾03-×0.3"


class _Response:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _providers_payload(vehicle="File"):
    return {
        "providers": {
            "node-valid": {
                "vehicleType": vehicle,
                "proxies": [{"name": NODE, "alive": True}],
            },
            "GLOBAL": {
                "vehicleType": "Compatible",
                "proxies": [{"name": INLINE, "alive": True}],
            },
        }
    }


def _fake_urlopen(providers, detail, inline_delay=250):
    def urlopen(request, timeout=None):
        url = request.full_url
        if url.rstrip("/").endswith("/providers/proxies"):
            return _Response(providers)
        if "/providers/proxies/" in url:
            return _Response(detail)
        if "/delay?" in url:
            if urllib.parse.quote(NODE, safe="") in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
            return _Response({"delay": inline_delay, "message": "ok"})
        # /proxies/{name} state read for an inline node
        return _Response({"extra": {TARGET: {"alive": True}}})
    return urlopen


class ProviderProbeTest(unittest.TestCase):
    def setUp(self):
        # The provider index is cached per process; isolate every test.
        pas._PROVIDER_INDEX = None

    def _delay(self, detail, providers=None, node=NODE):
        providers = providers if providers is not None else _providers_payload()
        with patch.object(pas.urllib.request, "urlopen",
                          _fake_urlopen(providers, detail)):
            return pas.request_delay(API, node, TARGET, 5000)

    def test_provider_node_uses_provider_history_when_target_missing(self):
        detail = {
            "alive": True,
            "history": [
                {"time": "2026-12-06T14:30:00+08:00", "delay": 493},
                {"time": "2026-12-06T14:35:00+08:00", "delay": 682},
            ],
            "extra": {"https://chatgpt.com/cdn-cgi/trace": {
                "alive": True,
                "history": [{"delay": 600}],
            }},
        }
        self.assertEqual(self._delay(detail), 682)

    def test_provider_node_prefers_target_history(self):
        detail = {
            "alive": True,
            "history": [{"time": "2026-12-06T14:35:00+08:00", "delay": 900}],
            "extra": {TARGET: {
                "alive": True,
                "history": [{"delay": 321}],
            }},
        }
        self.assertEqual(self._delay(detail), 321)

    def test_dead_provider_node_is_none(self):
        detail = {
            "alive": False,
            "history": [{"time": "2026-12-06T14:35:00+08:00", "delay": 0}],
            "extra": {},
        }
        self.assertIsNone(self._delay(detail))

    def test_target_extra_alive_false_falls_back_to_provider_history(self):
        detail = {
            "alive": True,
            "history": [{"delay": 480}],
            "extra": {TARGET: {"alive": False, "history": [{"delay": 0}]}},
        }
        self.assertEqual(self._delay(detail), 480)

    def test_non_file_provider_is_not_indexed(self):
        detail = {"alive": True, "history": [{"delay": 480}], "extra": {}}
        self.assertIsNone(self._delay(detail, providers=_providers_payload("Compatible")))

    def test_inline_node_keeps_the_proxies_delay_path(self):
        detail = {"alive": True, "history": [{"delay": 480}], "extra": {}}
        self.assertEqual(
            self._delay(detail, node=INLINE),
            250,
        )


if __name__ == "__main__":
    unittest.main()
