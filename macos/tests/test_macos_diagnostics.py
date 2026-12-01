"""Non-root diagnostics snapshot: strict schema, safe reads, zero leaks.

Host-free: the controller, provider file and rendered config are sandbox
artifacts; the snapshot reader is given this host's uid explicitly (production
defaults to root-owned files and is never weakened by these tests).
"""

from __future__ import annotations

import datetime
import io
import json
import os
import plistlib
import shutil
import stat
import time
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from mpm_common.controller_health import ControllerError
from mpm_common.errors import FailClosed
from mpm_macos import cli, config as config_mod, diagnostics, lifecycle, plist, snapshot_job

from macos_test_support import (
    CONFIG_TEMPLATE,
    FakeController,
    make_context,
    prepare_install,
)

pytestmark = pytest.mark.macos

SECRET = "canary-" + "a" * 24
URL = "https://sub.example.invalid/subscription"
NODES = ["美国-01", "香港-01", "日本-01"]
STAMP = 1_700_000_000


class _NowController(FakeController):
    """Reports a real provider node as the selected member of a group."""

    def __init__(self, selected: str = "美国-01", **kwargs) -> None:
        group_alive = kwargs.pop("group_alive", {"AUTO-FOREIGN": True, "GPT": True})
        super().__init__(group_alive=group_alive, **kwargs)
        self.selected = selected

    def proxies(self, **_kwargs):
        payload = super().proxies()
        payload["proxies"]["AUTO-FOREIGN"]["now"] = self.selected
        payload["proxies"]["GPT"]["now"] = self.selected
        payload["proxies"]["GPT"]["now"] = "GPT-US"
        payload["proxies"]["AUTO-FOREIGN"]["all"] = [self.selected]
        payload["proxies"]["GPT"]["all"] = ["GPT-US"]
        payload["proxies"]["GPT-US"] = payload["proxies"]["node-0"]
        payload["proxies"][self.selected] = payload["proxies"]["node-0"]
        selected = payload["proxies"][self.selected]
        selected.setdefault("extra", {})["https://chatgpt.com/cdn-cgi/trace"] = {
            "history": [{**entry, "url": "https://chatgpt.com/cdn-cgi/trace"}
                        for entry in selected.get("history", [])]
        }
        selected["extra"]["https://www.gstatic.com/generate_204"] = {
            "history": [{**entry, "url": "https://www.gstatic.com/generate_204"}
                        for entry in selected.get("history", [])]
        }
        return payload

    def providers(self, **_kwargs):
        payload = super().providers()
        nodes = payload["providers"]["subscription"]["proxies"]
        if nodes:
            nodes[0]["name"] = self.selected
        return payload


def _setup(tmp_path, *, controller=None):
    ctx = make_context(tmp_path)
    os.makedirs(ctx.layout.providers, exist_ok=True)
    os.makedirs(ctx.layout.state_dir, exist_ok=True)
    Path(ctx.layout.provider_file).write_text(
        yaml.safe_dump(
            {"proxies": [{"name": name, "type": "ss"} for name in NODES]},
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    text = config_mod.render(
        CONFIG_TEMPLATE.read_text(encoding="utf-8"),
        secret=SECRET,
        subscription_url=URL,
        interval_minutes=60,
        mode="tun",
    )
    Path(ctx.layout.config).write_text(text, encoding="utf-8")
    # A probe 30 s before ``now`` is recent, successful, non-future evidence
    # (the diagnostic snapshot rejects a future stamp; the old clamp-to-0 hid
    # this inconsistency in the fixtures).
    ctx.controller_factory = lambda _secret: controller or _NowController(probe_time=STAMP - 30)
    return ctx


def _collect(ctx, *, now=STAMP):
    return diagnostics.collect_snapshot(ctx, now=now)


def _write(ctx, document):
    return diagnostics.write_snapshot(ctx.layout, document, require_root_owner=False)


def _read(ctx, *, now=STAMP, max_age=900):
    return diagnostics.read_snapshot(
        ctx.layout.diagnostics_snapshot,
        expected_uid=os.getuid(),
        max_age_seconds=max_age,
        now=now,
    )


def test_snapshot_round_trip_whitelists_fields_and_hides_names(tmp_path):
    ctx = _setup(tmp_path)

    document = _collect(ctx)
    payload = _write(ctx, document)
    reread = _read(ctx)

    assert reread["schema"] == diagnostics.SNAPSHOT_SCHEMA
    assert reread["version"] == diagnostics.SNAPSHOT_VERSION
    assert reread["collected_at"] == STAMP
    assert reread["mode"] == "tun"
    rows = {row["name"]: row for row in reread["groups"]}
    assert rows["AUTO-FOREIGN"]["alive"] is True
    # The selected node is published as an anonymous member index, never a name.
    assert rows["AUTO-FOREIGN"]["now"] == "member-1"
    assert rows["GROKBOT-US"]["matched"] == 1
    assert reread["rules"]["total"] > 0
    assert reread["rules"]["direct"] > 0
    assert reread["providers"][0]["name"] == "subscription"

    for canary in (SECRET, URL, *NODES):
        assert canary not in payload
    assert "https://" not in payload


def test_write_atomic_beneath_validates_the_written_descriptor(tmp_path):
    """P1-6: ownership/mode are checked on the fd that is installed."""
    from mpm_common import atomicio

    anchor = str(tmp_path)
    target = tmp_path / "snap.json"
    seen: dict[str, object] = {}

    def validate(info):
        seen["mode"] = stat.S_IMODE(info.st_mode)
        seen["uid"] = info.st_uid
        seen["regular"] = stat.S_ISREG(info.st_mode)

    atomicio.write_atomic_beneath(
        anchor, str(target), "{}\n", mode=0o644, validate=validate
    )

    assert seen == {"mode": 0o644, "uid": os.getuid(), "regular": True}
    assert target.read_text() == "{}\n"


def test_write_atomic_beneath_aborts_before_replace_when_validation_fails(tmp_path):
    from mpm_common import atomicio

    anchor = str(tmp_path)
    target = tmp_path / "snap.json"
    target.write_text("original\n")

    def reject(_info):
        raise FailClosed("refused")

    with pytest.raises(FailClosed):
        atomicio.write_atomic_beneath(
            anchor, str(target), "new\n", mode=0o644, validate=reject
        )

    # The atomic replace never ran and no temp file survived.
    assert target.read_text() == "original\n"
    assert [p.name for p in tmp_path.iterdir()] == ["snap.json"]


def test_snapshot_rejects_a_stale_document(tmp_path):
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx))

    with pytest.raises(FailClosed, match="stale"):
        _read(ctx, now=STAMP + 1000, max_age=60)


def test_snapshot_rejects_a_future_timestamp(tmp_path):
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx, now=STAMP + 600))

    with pytest.raises(FailClosed, match="future"):
        _read(ctx, now=STAMP)


def test_snapshot_rejects_forged_or_tampered_structures(tmp_path):
    ctx = _setup(tmp_path)
    document = _collect(ctx)
    _write(ctx, document)

    mutated = deepcopy(document)
    mutated["version"] = diagnostics.SNAPSHOT_VERSION + 1
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)

    mutated = deepcopy(document)
    mutated["schema"] = "something.else"
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)

    mutated = deepcopy(document)
    mutated["groups"][0]["name"] = "EVIL-GROUP"
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)

    mutated = deepcopy(document)
    mutated["groups"][0]["now"] = "美国-01"
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)

    mutated = deepcopy(document)
    mutated["reason"] = "free text from a traceback"
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)

    mutated = deepcopy(document)
    mutated["extra"] = {"anything": "goes"}
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)


def test_snapshot_credential_bait_is_rejected_without_echo(tmp_path):
    ctx = _setup(tmp_path)
    document = _collect(ctx)

    bait = SECRET
    mutated = deepcopy(document)
    mutated["groups"][0]["name"] = bait
    with pytest.raises(FailClosed) as excinfo:
        diagnostics.validate_document(mutated)
    assert bait not in str(excinfo.value)

    mutated = deepcopy(document)
    mutated["controller"]["version"] = bait
    with pytest.raises(FailClosed):
        diagnostics.validate_document(mutated)

    mutated = deepcopy(document)
    mutated["providers"][0]["name"] = bait
    with pytest.raises(FailClosed) as excinfo:
        diagnostics.validate_document(mutated)
    assert bait not in str(excinfo.value)


def test_snapshot_reader_rejects_a_symlink(tmp_path):
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx))
    link = Path(ctx.layout.diagnostics_dir) / "link.json"
    link.symlink_to(ctx.layout.diagnostics_snapshot)

    with pytest.raises(FailClosed):
        diagnostics.read_snapshot(str(link), expected_uid=os.getuid(), now=STAMP)


def test_snapshot_reader_rejects_wrong_owner_and_mode(tmp_path):
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx))
    path = ctx.layout.diagnostics_snapshot

    with pytest.raises(FailClosed, match="owned by uid"):
        diagnostics.read_snapshot(path, expected_uid=os.getuid() + 1, now=STAMP)

    if os.name != "nt":
        os.chmod(path, 0o666)
        with pytest.raises(FailClosed, match="0644"):
            diagnostics.read_snapshot(path, expected_uid=os.getuid(), now=STAMP)


def test_snapshot_reader_rejects_an_oversized_file(tmp_path):
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx))

    with pytest.raises(FailClosed, match="exceeds"):
        diagnostics.read_snapshot(
            ctx.layout.diagnostics_snapshot,
            expected_uid=os.getuid(),
            max_bytes=64,
        )


def test_snapshot_reader_refuses_a_fifo_without_blocking(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX FIFO semantics")
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx))
    path = os.path.join(ctx.layout.diagnostics_dir, "fifo.json")
    os.mkfifo(path)

    with pytest.raises(FailClosed, match="non-regular"):
        diagnostics.read_snapshot(path, expected_uid=os.getuid(), now=STAMP)


def test_snapshot_reader_refuses_a_symlinked_parent_chain(tmp_path):
    if os.name == "nt":
        pytest.skip("symlink semantics are POSIX-only")
    ctx = _setup(tmp_path)
    _write(ctx, _collect(ctx))
    real = ctx.layout.diagnostics_dir
    moved = real + ".real"
    os.rename(real, moved)
    os.symlink(moved, real)

    with pytest.raises(FailClosed, match="unsafe parent directory"):
        diagnostics.read_snapshot(
            ctx.layout.diagnostics_snapshot, expected_uid=os.getuid(), now=STAMP
        )


def test_snapshot_writer_refuses_a_special_target(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX FIFO semantics")
    ctx = _setup(tmp_path)
    os.makedirs(ctx.layout.diagnostics_dir, exist_ok=True)
    os.mkfifo(ctx.layout.diagnostics_snapshot)

    with pytest.raises(FailClosed, match="non-regular target"):
        diagnostics.write_snapshot(ctx.layout, _collect(ctx), require_root_owner=False)


def test_snapshot_writer_refuses_a_symlinked_parent_chain(tmp_path):
    if os.name == "nt":
        pytest.skip("symlink semantics are POSIX-only")
    ctx = _setup(tmp_path)
    real = ctx.layout.support
    moved = real + "-real"
    os.rename(real, moved)
    os.symlink(moved, real)

    with pytest.raises(FailClosed, match="unsafe .* directory"):
        diagnostics.write_snapshot(ctx.layout, _collect(ctx), require_root_owner=False)


def test_string_alive_is_not_liveness_evidence(tmp_path):
    """A string "false" (or "true") is not a JSON boolean; it degrades."""
    ctx = _setup(tmp_path)

    class _StringyController(FakeController):
        def proxies(self, **_kwargs):
            payload = super().proxies()
            payload["proxies"]["AUTO-FOREIGN"]["alive"] = "false"
            payload["proxies"]["GPT"]["alive"] = "true"
            return payload

    ctx.controller_factory = lambda _secret: _StringyController()
    document = _collect(ctx)
    rows = {row["name"]: row for row in document["groups"]}
    assert rows["AUTO-FOREIGN"]["alive"] is None
    assert rows["GPT"]["alive"] is None
    assert document["health"]["state"] != "OK"


def _iso(ts: int) -> str:
    return (
        datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def test_probe_timestamp_keeps_fractional_future_and_latest_endpoint_result():
    endpoint = "https://probe.example/"
    assert diagnostics._probe_stamp(
        [{"time": "1970-01-01T00:16:40.500Z", "delay": 5, "url": endpoint}],
        now=1000.0, endpoint=endpoint,
    ) is None
    assert diagnostics._probe_stamp([
        {"time": "1970-01-01T00:16:39Z", "delay": 5, "url": endpoint},
        {"time": "1970-01-01T00:16:39.500Z", "delay": 0, "url": endpoint},
        {"time": "1970-01-01T00:16:39.750Z", "delay": 5, "url": "https://other/"},
    ], now=1000.0, endpoint=endpoint) is None


def test_group_probe_evidence_is_bound_to_selected_member_and_endpoint():
    endpoint = "https://probe.example/"
    spec = [{"name": "AUTO-FOREIGN", "type": "url-test", "uses_provider": True,
             "filter": None, "proxies": ["REJECT"], "url": endpoint}]
    base = {"AUTO-FOREIGN": {"now": "node-a", "alive": True,
                              "history": [{"time": _iso(990), "delay": 1, "url": endpoint}]},
            "node-a": {"alive": True, "extra": {endpoint: {"history": [{"time": _iso(990), "delay": 2}]}}}}
    assert diagnostics._group_rows(spec, ["node-a"], base, now=1000.0)[0]["probed_age"] == 10.0

    # Other endpoint's success cannot replace the configured endpoint.
    other_endpoint = {**base, "node-a": {"extra": {"https://other.example/": {"history": [
        {"time": _iso(999), "delay": 2}]}}}}
    assert diagnostics._group_rows(spec, ["node-a"], other_endpoint, now=1000.0)[0]["alive"] is None

    # The latest result at the right endpoint wins; older success cannot mask failure.
    latest_failure = {**base, "node-a": {"extra": {endpoint: {"history": [
        {"time": _iso(990), "delay": 2}, {"time": _iso(999), "delay": 0}]}}}}
    assert diagnostics._group_rows(spec, ["node-a"], latest_failure, now=1000.0)[0]["alive"] is None

    # Subsecond future evidence must not be rounded down to the current second.
    future = {**base, "node-a": {"extra": {endpoint: {"history": [
        {"time": "1970-01-01T00:16:40.500Z", "delay": 2}]}}}}
    assert diagnostics._group_rows(spec, ["node-a"], future, now=1000.0)[0]["alive"] is None


def test_provider_api_member_evidence_requires_current_group_membership():
    """Use Mihomo's /proxies group and /providers/proxies response shapes."""
    endpoint = "https://cursor.com/"
    specs = [{"name": "AUTO-FOREIGN", "type": "url-test", "uses_provider": True,
              "use": ["cursor-gateway"], "filter": ".*", "proxies": ["REJECT"], "url": endpoint}]
    # /proxies: a real group's all/now/testUrl fields.
    proxies_api = {"AUTO-FOREIGN": {"all": ["provider-only"], "now": "provider-only",
                                  "testUrl": endpoint, "alive": True}}
    # /providers/proxies: node exists here, not in /proxies, with URL keyed extra history.
    providers_api = {"providers": {"cursor-gateway": {"proxies": [{
        "name": "provider-only", "alive": True,
        "extra": {endpoint: {"history": [{"time": _iso(990), "delay": 12}]}}} ]}}}
    node = providers_api["providers"]["cursor-gateway"]["proxies"][0]
    rows = diagnostics._group_rows(specs, [], proxies_api, now=1000.0,
                                   provider_nodes={("cursor-gateway", node["name"]): node})
    assert rows[0]["alive"] is True
    assert rows[0]["probed_age"] == 10.0

    no_longer_member = {"AUTO-FOREIGN": {**proxies_api["AUTO-FOREIGN"], "all": []}}
    rows = diagnostics._group_rows(specs, [], no_longer_member, now=1000.0,
                                   provider_nodes={("cursor-gateway", node["name"]): node})
    assert rows[0]["alive"] is None
    missing_members = {"AUTO-FOREIGN": {"now": "provider-only", "testUrl": endpoint,
                                        "alive": True}}
    rows = diagnostics._group_rows(specs, [], missing_members, now=1000.0,
                                   provider_nodes={("cursor-gateway", node["name"]): node})
    assert rows[0]["alive"] is None

    unknown_url = [{**specs[0], "url": None}]
    rows = diagnostics._group_rows(unknown_url, [], proxies_api, now=1000.0,
                                   provider_nodes={node["name"]: node})
    assert rows[0]["alive"] is None



def test_mixed_proxy_and_use_members_include_explicit_and_provider_members():
    endpoint = "https://probe.example/"
    explicit = {"alive": False, "extra": {endpoint: {"history": [
        {"url": endpoint, "time": _iso(STAMP - 1), "delay": 4}]}}}
    provider = {"name": "provider-node", "alive": True, "extra": {endpoint: {"history": [
        {"url": endpoint, "time": _iso(STAMP - 1), "delay": 5}]}}}
    specs = [{"name": "AUTO-FOREIGN", "type": "url-test", "uses_provider": True,
              "use": ["cursor-gateway"], "filter": ".*", "proxies": ["manual"], "url": endpoint}]
    api = {"AUTO-FOREIGN": {"now": "manual", "all": ["manual", "provider-node"],
                             "testUrl": endpoint, "alive": True}}
    rows = diagnostics._group_rows(specs, ["provider-node"], api, now=STAMP,
                                   provider_nodes={("cursor-gateway", "provider-node"): provider,
                                                   ("cursor-gateway", "manual"): explicit})
    assert rows[0]["matched"] == 2
    assert rows[0]["now"] == "member-1"
    assert rows[0]["alive"] is True


def test_collect_snapshot_reads_proxies_and_providers_once_each(tmp_path):
    class _Count(_NowController):
        def __init__(self):
            super().__init__(probe_time=STAMP - 30)
            self.proxy_calls = 0
            self.provider_calls = 0

        def proxies(self, **kwargs):
            self.proxy_calls += 1
            return super().proxies(**kwargs)

        def providers(self, **kwargs):
            self.provider_calls += 1
            return super().providers(**kwargs)

    controller = _Count()
    _collect(_setup(tmp_path, controller=controller))
    assert controller.proxy_calls == 1
    assert controller.provider_calls == 1

def test_collect_snapshot_prefers_actual_provider_when_names_collide(tmp_path):
    endpoint = config_mod.AUTO_FOREIGN_URL

    class CollisionController(_NowController):
        def proxies(self, **kwargs):
            payload = super().proxies(**kwargs)
            payload["proxies"]["AUTO-FOREIGN"] = {
                "all": ["duplicate-node"], "now": "duplicate-node",
                "testUrl": endpoint, "alive": True,
            }
            payload["proxies"]["duplicate-node"] = {
                "alive": True, "extra": {endpoint: {"history": [
                    {"time": _iso(STAMP - 1), "delay": 5}]}}
            }
            return payload

        def providers(self, **kwargs):
            payload = super().providers(**kwargs)
            old = payload["providers"]["subscription"]
            payload["providers"]["subscription"] = {"all": old["all"], "proxies": [{
                "name": "duplicate-node", "alive": False,
                "extra": {endpoint: {"history": [
                    {"time": _iso(STAMP - 1), "delay": 0}]}}
            }, *old["proxies"][1:]]}
            return payload

    ctx = _setup(tmp_path, controller=CollisionController(probe_time=STAMP - 1))
    row = _group(_collect(ctx), "AUTO-FOREIGN")
    assert row["alive"] is False


def test_collect_snapshot_prefers_declared_explicit_member_over_same_named_provider(tmp_path, monkeypatch):
    endpoint = config_mod.AUTO_FOREIGN_URL

    class ExplicitCollisionController(_NowController):
        def proxies(self, **kwargs):
            payload = super().proxies(**kwargs)
            payload["proxies"]["AUTO-FOREIGN"] = {
                "all": ["node-0"], "now": "node-0", "testUrl": endpoint, "alive": True,
            }
            payload["proxies"]["node-0"] = {
                "alive": True, "extra": {endpoint: {"history": [
                    {"time": _iso(STAMP - 1), "delay": 7}]}}
            }
            return payload

        def providers(self, **kwargs):
            payload = super().providers(**kwargs)
            rows = payload["providers"]["subscription"]["proxies"]
            rows[0] = {"name": "node-0", "alive": False,
                       "extra": {endpoint: {"history": [
                           {"time": _iso(STAMP - 1), "delay": 0}]}}}
            return payload

    original = config_mod.group_specs

    def specs_with_explicit_member(text):
        specs = original(text)
        for spec in specs:
            if spec.get("name") == "AUTO-FOREIGN":
                spec["proxies"] = [*spec.get("proxies", []), "node-0"]
        return specs

    monkeypatch.setattr(config_mod, "group_specs", specs_with_explicit_member)
    ctx = _setup(tmp_path, controller=ExplicitCollisionController(probe_time=STAMP - 1))
    row = _group(_collect(ctx), "AUTO-FOREIGN")
    assert row["alive"] is True


def test_probe_latest_timestamp_keeps_nanosecond_order():
    endpoint = "https://probe.example/"
    history = [
        {"url": endpoint, "time": "1970-01-01T00:16:39.999999998Z", "delay": 12},
        {"url": endpoint, "time": "1970-01-01T00:16:39.999999999Z", "delay": 0},
    ]
    item = {"now": "node-a", "alive": True,
            "all": ["node-a"], "testUrl": endpoint}
    node = {"alive": True, "extra": {endpoint: {"history": history}}}
    spec = [{"name": "AUTO-FOREIGN", "type": "url-test", "uses_provider": True,
             "use": ["cursor-gateway"], "filter": ".*", "proxies": [], "url": endpoint}]
    assert diagnostics._group_rows(spec, [], {"AUTO-FOREIGN": item}, now=1000.0,
                                   provider_nodes={("cursor-gateway", "node-a"): node})[0]["alive"] is None

    success = {"name": "node-a", "alive": True, "extra": {endpoint: {"history": [
        {"url": endpoint, "time": "1970-01-01T00:16:39.999999998Z", "delay": 12}]}}}
    assert diagnostics._group_rows(spec, [], {"AUTO-FOREIGN": item}, now=1000.0,
                                   provider_nodes={("cursor-gateway", "node-a"): success})[0]["alive"] is True


def test_future_probe_is_not_liveness_evidence(tmp_path):
    """A probe after ``now`` is skew/forgery, not 0-second evidence (P1-4)."""
    ctx = _setup(tmp_path, controller=_NowController(probe_time=STAMP + 600))
    document = _collect(ctx)  # now == STAMP
    row = _group(document, "AUTO-FOREIGN")
    assert row["probed_age"] is None
    assert row["alive"] is None
    assert document["health"]["state"] == "DEGRADED"
    assert diagnostics.REASON_LIVENESS_MISSING in document["health"]["reasons"]


def test_failed_probe_is_not_liveness_evidence(tmp_path):
    """A ``delay: 0`` history entry is a failed probe, not a measurement."""

    class _Failed(_NowController):
        def _history(self):
            return [{"time": _iso(STAMP - 30), "delay": 0,
                     "url": "https://www.gstatic.com/generate_204"}]

    ctx = _setup(tmp_path, controller=_Failed(probe_time=STAMP - 30))
    document = _collect(ctx)
    row = _group(document, "AUTO-FOREIGN")
    assert row["probed_age"] is None
    assert row["alive"] is None


def test_group_history_does_not_replace_selected_member_history(tmp_path):
    """A group's history cannot replace the selected member's history."""

    class _Mixed(_NowController):
        def proxies(self, **_kwargs):
            payload = super().proxies()
            payload["proxies"]["美国-01"]["history"] = []
            payload["proxies"]["美国-01"]["extra"] = {}
            payload["proxies"]["AUTO-FOREIGN"]["history"] = [
                {"time": _iso(STAMP - 30), "delay": 0,
                 "url": "https://www.gstatic.com/generate_204"}
            ]
            return payload

        def providers(self, **_kwargs):
            payload = super().providers()
            payload["providers"]["subscription"]["proxies"][0]["extra"] = {}
            return payload

    ctx = _setup(tmp_path, controller=_Mixed(probe_time=STAMP - 30))
    document = _collect(ctx)
    row = _group(document, "AUTO-FOREIGN")
    assert row["probed_age"] is None, "group probes are not the selected member's evidence"
    assert row["alive"] is None
    assert diagnostics.REASON_LIVENESS_MISSING in document["health"]["reasons"]


def test_snapshot_writer_rejects_an_unsafe_directory(tmp_path):
    ctx = _setup(tmp_path)
    os.makedirs(ctx.layout.diagnostics_dir, exist_ok=True)
    if os.name == "nt":
        return
    os.chmod(ctx.layout.diagnostics_dir, 0o777)
    with pytest.raises(FailClosed, match="writable by group/other"):
        _write(ctx, _collect(ctx))

    # A symlink where the directory belongs is refused before any chmod can
    # follow it into the link target.
    shutil.rmtree(ctx.layout.diagnostics_dir)
    os.symlink(str(tmp_path), ctx.layout.diagnostics_dir)
    with pytest.raises(FailClosed, match="symlinked or unsafe parent directory"):
        diagnostics.write_snapshot(ctx.layout, _collect(ctx), require_root_owner=False)


def test_collect_degrades_to_reason_codes_when_the_controller_is_down(tmp_path):
    class _DownController(FakeController):
        def version(self, **_kwargs):
            raise ControllerError("boom: secret=" + SECRET)

        def proxies(self, **_kwargs):
            raise ControllerError("boom: secret=" + SECRET)

        def providers(self, **_kwargs):
            raise ControllerError("boom: secret=" + SECRET)

    ctx = _setup(tmp_path, controller=_DownController())

    document = _collect(ctx)
    payload = _write(ctx, document)

    assert document["health"]["state"] == "DEGRADED"
    assert diagnostics.REASON_CONTROLLER_UNREACHABLE in document["health"]["reasons"]
    assert document["controller"]["reachable"] is False
    # The exception body (which even carried the secret in this test) is gone.
    assert "boom" not in payload
    assert SECRET not in payload


def test_snapshot_job_writes_the_fixed_path(tmp_path):
    ctx = _setup(tmp_path)
    # ``run_snapshot`` collects with the real clock; give it a recent probe so
    # the snapshot is OK rather than a missing/future-evidence degradation.
    recent = time.time() - 30
    ctx.controller_factory = lambda _secret: _NowController(probe_time=recent)

    assert snapshot_job.run_snapshot(ctx, say=lambda _line: None) == 0
    assert os.path.isfile(ctx.layout.diagnostics_snapshot)
    document = _read(ctx, now=document_now(ctx))
    assert document["schema"] == diagnostics.SNAPSHOT_SCHEMA


def document_now(ctx):
    with open(ctx.layout.diagnostics_snapshot, "r", encoding="utf-8") as handle:
        return json.load(handle)["collected_at"]


def _non_root_context(tmp_path, document):
    ctx = _setup(tmp_path)
    _write(ctx, document)
    ctx.geteuid = lambda: 501
    ctx.snapshot_reader = lambda path: diagnostics.read_snapshot(
        path, expected_uid=os.getuid(), max_age_seconds=3600, now=STAMP
    )
    ctx.controller_factory = lambda _secret: (_ for _ in ()).throw(
        AssertionError("a non-root diagnostic must not call the controller")
    )
    ctx.secrets = lambda: (_ for _ in ()).throw(
        AssertionError("a non-root diagnostic must not read the secret file")
    )
    return ctx


def _run_json(ctx, argv):
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = cli.main(
        argv,
        stdout=stdout,
        stderr=stderr,
        context_factory=lambda _args: ctx,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def test_non_root_status_health_groups_read_only_the_snapshot(tmp_path):
    document = _collect(_setup(tmp_path))
    ctx = _non_root_context(tmp_path, document)

    code, out, err = _run_json(ctx, ["status", "--json"])
    assert code == 0, err
    payload = json.loads(out)["data"]
    assert payload["source"] == "snapshot"
    assert payload["health"]["state"] == "OK"

    code, out, _err = _run_json(ctx, ["health", "--json"])
    assert code == 0
    assert json.loads(out)["data"]["source"] == "snapshot"

    code, out, _err = _run_json(ctx, ["groups", "--json"])
    assert code == 0
    groups = json.loads(out)["data"]["groups"]
    now_values = [row["now"] for row in groups if row["now"]]
    assert now_values and all(str(value).startswith("member-") for value in now_values)

    combined = out + err + json.dumps(payload)
    for canary in (SECRET, URL, *NODES):
        assert canary not in combined


def test_non_root_diagnostics_fail_closed_on_a_stale_snapshot(tmp_path):
    document = _collect(_setup(tmp_path))
    ctx = _non_root_context(tmp_path, document)
    ctx.snapshot_reader = lambda path: diagnostics.read_snapshot(
        path, expected_uid=os.getuid(), max_age_seconds=0.5, now=STAMP + 100
    )

    code, _out, err = _run_json(ctx, ["status"])

    assert code != 0
    assert "reason=fail_closed" in err
    assert SECRET not in err


def test_install_registers_and_uninstall_removes_the_snapshot_job(tmp_path):
    from macos_test_support import LaunchdHarness

    ctx = _setup(tmp_path)
    prepare_install(ctx, controller=_NowController(probe_time=STAMP - 30))
    harness = LaunchdHarness.attached(ctx.executor)
    harness.layout = ctx.layout

    report = lifecycle.install(ctx, quiet=True, skip_start=True)
    assert report.status == "OK", report.messages
    assert harness.snapshot_loaded is True
    assert harness.snapshot_disabled is False
    assert os.path.isfile(ctx.layout.snapshot_plist)
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(ctx.layout.snapshot_plist).st_mode) == 0o644

    document = plistlib.loads(Path(ctx.layout.snapshot_plist).read_bytes())
    assert document["StartInterval"] == snapshot_job.snapshot_interval_seconds(ctx.environ)
    assert "mpm_macos.snapshot_job" in document["ProgramArguments"]

    lifecycle.uninstall(ctx, quiet=True)
    assert harness.snapshot_loaded is False
    assert not os.path.exists(ctx.layout.snapshot_plist)


def test_snapshot_plist_audit_rejects_drift(tmp_path):
    path = Path(__file__).resolve().parents[1] / "templates" / (
        "com.mihomo-proxy-management.snapshot.plist.template"
    )
    args = {
        "label": "com.mihomo-proxy-management.snapshot",
        "python": "/usr/bin/python3",
        "package_dir": "/usr/local/share/mihomo-proxy-management/python",
        "home_dir": "/Library/Application Support/mihomo-proxy-management",
        "config": "/Library/Application Support/mihomo-proxy-management/config.yaml",
        "binary": "/usr/local/libexec/mihomo-proxy-management/current/mihomo",
        "run_dir": "/var/run/mihomo-proxy-management",
        "log_out": "/Library/Application Support/mihomo-proxy-management/logs/snapshot.out.log",
        "log_err": "/Library/Application Support/mihomo-proxy-management/logs/snapshot.err.log",
        "sync_interval": "60",
    }
    rendered = plist.render_from_file(str(path), **args)
    document = plistlib.loads(rendered.encode("utf-8"))
    assert document["StartInterval"] == 60

    document["StartInterval"] = 29
    with pytest.raises(FailClosed):
        plist.audit(document)

    document["StartInterval"] = 60
    document["KeepAlive"] = True
    with pytest.raises(FailClosed):
        plist.audit(document)

    document.pop("KeepAlive")
    document["ProgramArguments"] = ["/usr/bin/python3", "-m", "mpm_macos.feishu_sync"]
    with pytest.raises(FailClosed):
        plist.audit(document)


# ---- P1: liveness evidence and strict whitelist ---------------------------


def _group(document, name):
    return next(row for row in document["groups"] if row["name"] == name)


def test_missing_liveness_evidence_degrades_instead_of_ok(tmp_path):
    class _Unknown(FakeController):
        def __init__(self):
            super().__init__(group_alive={"AUTO-FOREIGN": None, "GPT": True})

    document = _collect(_setup(tmp_path, controller=_Unknown()))
    assert document["health"]["state"] == "DEGRADED"
    assert diagnostics.REASON_LIVENESS_MISSING in document["health"]["reasons"]
    assert _group(document, "AUTO-FOREIGN")["alive"] is None


def test_current_url_success_overrides_global_group_alive_false(tmp_path):
    controller = _NowController(group_alive={"AUTO-FOREIGN": False, "GPT": True}, probe_time=STAMP - 30)
    document = _collect(_setup(tmp_path, controller=controller))
    assert _group(document, "AUTO-FOREIGN")["alive"] is True


def test_ok_verdict_without_evidence_is_rejected(tmp_path):
    document = _collect(_setup(tmp_path))

    forged = deepcopy(document)
    _group(forged, "AUTO-FOREIGN")["alive"] = None
    forged["health"] = {"state": "OK", "reasons": []}
    forged["reason"] = diagnostics.REASON_OK
    with pytest.raises(FailClosed, match="without liveness evidence"):
        diagnostics.validate_document(forged)

    forged = deepcopy(document)
    forged["controller"] = {"reachable": False, "version": None}
    forged["endpoint_health"]["controller"] = "unreachable"
    forged["health"] = {"state": "OK", "reasons": []}
    forged["reason"] = diagnostics.REASON_OK
    with pytest.raises(FailClosed):
        diagnostics.validate_document(forged)

    forged = deepcopy(document)
    for row in forged["providers"]:
        row["alive"] = 0
        forged["endpoint_health"]["providers"][row["name"]] = "empty"
    forged["health"] = {"state": "DEGRADED", "reasons": [diagnostics.REASON_PROVIDER_EMPTY]}
    forged["reason"] = diagnostics.REASON_PROVIDER_EMPTY
    diagnostics.validate_document(forged)

    forged = deepcopy(document)
    for row in forged["providers"]:
        row["alive"] = 0
    forged["health"] = {"state": "DEGRADED", "reasons": [diagnostics.REASON_PROVIDER_EMPTY]}
    forged["reason"] = diagnostics.REASON_PROVIDER_EMPTY
    diagnostics.validate_document(forged)

    forged = deepcopy(document)
    forged["health"] = {"state": "DEGRADED", "reasons": []}
    with pytest.raises(FailClosed, match="without a reason"):
        diagnostics.validate_document(forged)


def test_rule_type_and_version_are_a_fixed_whitelist(tmp_path):
    document = _collect(_setup(tmp_path))

    mutated = deepcopy(document)
    mutated["rules"]["by_type"]["EVIL"] = 1
    with pytest.raises(FailClosed, match="unknown rule type"):
        diagnostics.validate_document(mutated)

    for bad in ("1.19.0-rc1", "v1.19.0", "01.19.34", "1.19", "1.19.34.1"):
        mutated = deepcopy(document)
        mutated["controller"]["version"] = bad
        with pytest.raises(FailClosed):
            diagnostics.validate_document(mutated)

    assert diagnostics._safe_version("1.19.34") == "1.19.34"


def test_groups_snapshot_status_follows_the_health_verdict(tmp_path):
    class _Dead(FakeController):
        def __init__(self):
            super().__init__(group_alive={"AUTO-FOREIGN": False, "GPT": False})

    document = _collect(_setup(tmp_path, controller=_Dead()))
    assert document["health"]["state"] == "DEGRADED"
    ctx = _non_root_context(tmp_path, document)

    code, out, err = _run_json(ctx, ["groups", "--json"])
    assert code == 0, err
    assert json.loads(out)["status"] == "DEGRADED"
    assert SECRET not in out + err


def test_snapshot_job_failures_only_emit_fixed_reason_codes(tmp_path, monkeypatch):
    ctx = _setup(tmp_path)
    bait = f"{SECRET} {NODES[0]} {URL}"

    def boom(_ctx):
        raise RuntimeError("exception body: " + bait)

    monkeypatch.setattr(diagnostics, "collect_snapshot", boom)
    lines: list[str] = []
    assert snapshot_job.run_snapshot(ctx, say=lines.append) == 1
    text = "\n".join(lines)
    assert "reason=" + diagnostics.REASON_INTERNAL in text
    for canary in (SECRET, URL, NODES[0], "exception body"):
        assert canary not in text


def test_snapshot_job_init_failure_hides_the_body(capsys):
    bait = f"{SECRET} {NODES[0]} {URL}"

    def factory():
        raise RuntimeError("init body: " + bait)

    assert snapshot_job.main([], context_factory=factory) == 1
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "reason=" + diagnostics.REASON_INTERNAL in text
    for canary in (SECRET, URL, NODES[0], "init body"):
        assert canary not in text


def test_snapshot_whitelist_covers_cursor_web_but_stays_closed(tmp_path):
    for name in (
        config_mod.CURSOR_WEB_GROUP,
        "CURSOR-WEB-US",
        "CURSOR-WEB-JP",
        "CURSOR-WEB-OTHER",
    ):
        assert name in diagnostics.SNAPSHOT_GROUPS
    for name in config_mod.cursor_web_provider_names():
        assert name in diagnostics.PROVIDER_NAMES

    document = _collect(_setup(tmp_path))
    diagnostics.validate_document(document)

    forged = deepcopy(document)
    forged["groups"].append(
        {
            "name": "CURSOR-WEB-EVIL",
            "type": "fallback",
            "matched": 0,
            "now": None,
            "alive": None,
            "probed_age": None,
        }
    )
    with pytest.raises(FailClosed):
        diagnostics.validate_document(forged)

    forged = deepcopy(document)
    forged["providers"].append({"name": "cursor-web-evil", "total": 0, "alive": 0})
    with pytest.raises(FailClosed):
        diagnostics.validate_document(forged)


def test_snapshot_job_dry_run_reports_paths_without_collecting(tmp_path, capsys):
    ctx = _setup(tmp_path)

    assert snapshot_job.main(["--dry-run"], context_factory=lambda: ctx) == 0
    out = capsys.readouterr().out
    assert "snapshot path: " + ctx.layout.diagnostics_snapshot in out
    assert "snapshot interval:" in out
    assert not os.path.exists(ctx.layout.diagnostics_snapshot)
