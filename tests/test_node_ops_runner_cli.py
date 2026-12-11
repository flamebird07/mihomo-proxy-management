"""node_ops: Feishu-row driven pipeline, dry-run zero write, source agnosticism."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.abspath(os.path.join(HERE, os.pardir, "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from node_ops import schema  # noqa: E402
from node_ops import __main__ as cli  # noqa: E402
from node_ops import runner  # noqa: E402
from node_ops.lock import FileLock, LockBusy  # noqa: E402
from node_ops.logutil import Logger  # noqa: E402
from node_ops.probe import ProbeResult  # noqa: E402
from node_ops.runner import RunError, Settings, entries_from_rows, run  # noqa: E402


def config(name, server="1.1.1.1", ptype="trojan"):
    return {"name": name, "type": ptype, "server": server, "port": 443, "password": "pw"}


def node_row(name="us-01", source="飞兔", number=1, server="1.1.1.1", **measurement):
    fields = {
        "节点名": name,
        "来源": source,
        "源编号": number,
        "协议": "trojan",
        "节点配置JSON": json.dumps(config(name, server), ensure_ascii=False),
        "同步时间": 1_600_000_000_000,
    }
    fields.update(measurement)
    return {"record_id": f"rec-{name}", "fields": fields}


def settings(**kwargs):
    base = dict(log_file=None)
    base.update(kwargs)
    return Settings(**base)


class FakeProber:
    def __init__(self):
        self.seen = []

    def probe(self, nodes, names=None):
        self.seen = names
        delays = {name: 100 for name in names}
        return ProbeResult(delays=delays, chatgpt=delays, openai=delays,
                           regions={name: "美国/加利福尼亚" for name in names})


class FakeClient:
    def __init__(self, node_rows=None, valid_rows=None, probe_rows=None):
        self.node_rows = list(node_rows or [])
        self.valid_rows = list(valid_rows or [])
        self.probe_rows = list(probe_rows or [])
        self.calls = []
        self.tables = [
            {"name": schema.NODES_TABLE_NAME, "table_id": "tbl-n"},
            {"name": schema.VALID_TABLE_NAME, "table_id": "tbl-v"},
            {"name": schema.PROBE_STATE_TABLE_NAME, "table_id": "tbl-p"},
        ]

    def list_tables(self):
        return list(self.tables)

    def list_fields(self, table_id):
        if table_id == "tbl-n":
            spec = schema.NODES_TABLE
        elif table_id == "tbl-v":
            spec = schema.VALID_TABLE
        else:
            spec = schema.PROBE_STATE
        return [{"field_id": f"fld-{name}", "field_name": name, "type": ftype,
                 "property": prop} for name, ftype, prop in spec["fields"]]

    def list_records(self, table_id):
        self.calls.append(("list_records", table_id))
        if table_id == "tbl-n":
            return self.node_rows
        if table_id == "tbl-v":
            return self.valid_rows
        return self.probe_rows

    def batch_create(self, table_id, records):
        self.calls.append(("batch_create", table_id, records))
        return len(records)

    def batch_delete(self, table_id, record_ids):
        self.calls.append(("batch_delete", table_id, record_ids))
        return len(record_ids)

    def update_record(self, table_id, record_id, fields):
        self.calls.append(("update_record", table_id, record_id, fields))

    def create_table(self, name, fields):  # pragma: no cover - not expected
        raise AssertionError("unexpected create_table")

    def create_field(self, *args):  # pragma: no cover - not expected
        raise AssertionError("unexpected create_field")

    def update_field(self, *args):  # pragma: no cover - not expected
        raise AssertionError("unexpected update_field")


class EntryTests(unittest.TestCase):
    def test_entries_built_from_feishu_rows(self):
        rows = [node_row("us-01", "飞兔", 1),
                node_row("sg-01", "CoffeeCloud", 3, "2.2.2.2")]
        entries, skipped = entries_from_rows(rows, Logger(None))
        self.assertEqual(skipped, 0)
        self.assertEqual([(e.name, e.source, e.source_number) for e in entries],
                         [("us-01", "飞兔", 1), ("sg-01", "CoffeeCloud", 3)])
        self.assertEqual(len({e.probe_name for e in entries}), 2)

    def test_invalid_config_rows_are_skipped_and_counted(self):
        rows = [node_row("ok"),
                {"fields": {"节点名": "bad", "来源": "飞兔", "节点配置JSON": "{oops"}},
                {"fields": {"节点名": "missing"}},
                {"not": "a row"}]
        entries, skipped = entries_from_rows(rows, Logger(None))
        self.assertEqual([entry.name for entry in entries], ["ok"])
        self.assertEqual(skipped, 3)

    def test_duplicate_names_get_unique_probe_names(self):
        rows = [node_row("same", "飞兔", 1, "1.1.1.1"),
                node_row("same", "星辰", 2, "2.2.2.2")]
        entries, _ = entries_from_rows(rows, Logger(None))
        self.assertEqual([entry.probe_name for entry in entries],
                         ["same", "same [2]"])

    def test_same_key_duplicate_rows_collapse_to_one_entry(self):
        rows = [dict(node_row("dup", "CoffeeCloud", 2), record_id="r1"),
                dict(node_row("dup", "CoffeeCloud", 2), record_id="r2"),
                dict(node_row("dup", "CoffeeCloud", 2), record_id="r3"),
                dict(node_row("solo", "飞兔", 1), record_id="r4")]
        entries, skipped = entries_from_rows(rows, Logger(None))
        self.assertEqual(skipped, 0)
        self.assertEqual([(e.name, e.source) for e in entries],
                         [("dup", "CoffeeCloud"), ("solo", "飞兔")])

    def test_same_source_same_name_distinct_config_routes_measurement_to_its_row(self):
        first = dict(node_row("same", server="1.1.1.1"), record_id="first")
        second = dict(node_row("same", server="2.2.2.2"), record_id="second")

        class PartialProber:
            def probe(self, nodes, names=None):
                assert [node["server"] for node in nodes] == ["1.1.1.1", "2.2.2.2"]
                return ProbeResult(delays={names[1]: 90})

        client = FakeClient(node_rows=[first, second])
        summary = run(settings(), Logger(None), client=client,
                      prober=PartialProber(), now=1_600_000_100)
        assert summary.collected == 2
        assert [call[2] for call in client.calls if call[0] == "update_record"] == ["second"]

    def test_duplicate_rows_never_recreate_master_rows(self):
        client = FakeClient(node_rows=[
            dict(node_row("dup", "CoffeeCloud", 2), record_id="r1"),
            dict(node_row("dup", "CoffeeCloud", 2), record_id="r2"),
        ])
        summary = run(settings(), Logger(None), client=client,
                      prober=FakeProber())
        self.assertEqual(summary.collected, 1)
        master_creates = [call for call in client.calls
                          if call[0] == "batch_create" and call[1] == "tbl-n"]
        self.assertEqual(master_creates, [])
        self.assertEqual(summary.wrote_nodes, 1)


class PipelineTests(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        client = FakeClient(node_rows=[node_row()])
        summary = run(settings(dry_run=True), Logger(None), client=client,
                      prober=FakeProber())
        self.assertTrue(summary.dry_run)
        self.assertEqual(summary.collected, 1)
        kinds = [call[0] for call in client.calls]
        self.assertNotIn("batch_create", kinds)
        self.assertNotIn("batch_delete", kinds)

    def test_missing_client_is_exit_2(self):
        with self.assertRaises(RunError) as caught:
            run(settings(dry_run=True), Logger(None), client=None, prober=FakeProber())
        self.assertEqual(caught.exception.exit_code, 2)

    def test_empty_total_table_is_exit_3(self):
        with self.assertRaises(RunError) as caught:
            run(settings(dry_run=True), Logger(None), client=FakeClient(),
                prober=FakeProber())
        self.assertEqual(caught.exception.exit_code, 3)

    def test_probe_skipped_when_another_host_probed_within_30_min(self):
        """Probing is shared through Feishu: any host's round counts for all."""
        now = 1_700_000_000.0
        recent = int((now - 5 * 60) * 1000)  # 5 minutes ago
        client = FakeClient(
            node_rows=[node_row("us-01")],
            probe_rows=[{"fields": {"通道": "probe", "读取机器": "other-mac",
                                    "最近测速时间": recent, "节点数": 270}}])
        summary = run(settings(dry_run=False), Logger(None), client=client,
                      prober=FakeProber(), now=now)
        self.assertEqual(summary.probed, 0)
        self.assertEqual(summary.wrote_nodes, 0)
        self.assertFalse(any(call[0] == "batch_create" for call in client.calls))

    def test_probe_runs_when_last_round_is_stale(self):
        now = 1_700_000_000.0
        old = int((now - 45 * 60) * 1000)  # 45 minutes ago
        client = FakeClient(
            node_rows=[node_row("us-01")],
            probe_rows=[{"fields": {"通道": "probe", "读取机器": "other-mac",
                                    "最近测速时间": old, "节点数": 270}}])
        summary = run(settings(dry_run=False), Logger(None), client=client,
                      prober=FakeProber(), now=now)
        self.assertEqual(summary.probed, 1)
        self.assertTrue(any(call[0] == "batch_create" for call in client.calls))

    def test_write_mode_appends_valid_without_deleting_existing_rows(self):
        client = FakeClient(node_rows=[node_row("us-01")],
                            valid_rows=[{"fields": {"来源": "飞兔", "节点名": "us-01",
                                                    "连续通过轮数": 1, "节点配置JSON": json.dumps(config("us-01", "1.1.1.1"))}}])
        summary = run(settings(dry_run=False), Logger(None), client=client,
                      prober=FakeProber(), now=1_600_000_100)
        self.assertEqual(summary.wrote_nodes, summary.collected)
        # Write discipline: the master table is UPDATED in place (measured
        # rows), while effective observations are appended.
        updates = [call for call in client.calls if call[0] == "update_record"]
        self.assertEqual(len(updates), summary.collected)
        creates = [call for call in client.calls if call[0] == "batch_create"
                   and call[1] != "tbl-p"]
        self.assertEqual({call[1] for call in creates}, {"tbl-v"})
        # The cross-machine probe clock is claimed once per completed round.
        probe_writes = [call for call in client.calls
                        if call[0] == "batch_create" and call[1] == "tbl-p"]
        self.assertEqual(len(probe_writes), 1)
        valid_rows = [call[2] for call in creates if call[1] == "tbl-v"][0]
        self.assertTrue(valid_rows)
        self.assertTrue(all("GPT可用" in row["fields"] for row in valid_rows))
        self.assertFalse(any(call[0] == "batch_delete" for call in client.calls))

    def test_measurement_update_leaves_identity_and_source_number_untouched(self):
        original = node_row("us-01", "飞兔", 1,
                            实际地区="旧地区", 延迟ms=999, 存活=True,
                            测速目标="old-target", 地区检测时间=123)
        client = FakeClient(node_rows=[original])
        run(settings(dry_run=False), Logger(None), client=client, prober=FakeProber())
        node_writes = [call for call in client.calls
                       if call[0] == "update_record" and call[1] == "tbl-n"]
        self.assertEqual(len(node_writes), 1)
        fields = node_writes[0][3]
        # Measurement updates leave the collector's columns untouched.
        for key in schema.NODES_IDENTITY_FIELDS:
            if key != "同步时间":
                self.assertNotIn(key, fields)
        self.assertGreater(fields["同步时间"], original["fields"].get("同步时间", 0),
                           "valid rate advances the tombstone clock")
        self.assertEqual(fields["延迟ms"], 100)
        self.assertEqual(fields["实际地区"], "美国/加利福尼亚")
        self.assertTrue(fields["存活"])
        self.assertEqual(fields["测速目标"], "grok/chatgpt/openai")

    def test_valid_rows_carry_source_number(self):
        client = FakeClient(node_rows=[node_row("us-01", "CoffeeCloud", 3)],
                            valid_rows=[{"fields": {"来源": "CoffeeCloud",
                                                    "节点名": "us-01",
                                                    "连续通过轮数": 1, "节点配置JSON": json.dumps(config("us-01", "1.1.1.1"))}}])
        run(settings(dry_run=False), Logger(None), client=client, prober=FakeProber())
        valid_rows = [call[2] for call in client.calls
                      if call[0] == "batch_create" and call[1] == "tbl-v"][0]
        self.assertEqual(valid_rows[0]["fields"]["源编号"], 3)

    def test_streak_restored_from_feishu_previous_rows(self):
        client = FakeClient(node_rows=[node_row("us-01")],
                            valid_rows=[{"fields": {"来源": "飞兔", "节点名": "us-01",
                                                    "连续通过轮数": 1, "节点配置JSON": json.dumps(config("us-01", "1.1.1.1"))}}])
        summary = run(settings(dry_run=False), Logger(None), client=client,
                      prober=FakeProber())
        self.assertEqual(summary.valid, 1)

    def test_streak_bootstraps_from_previous_total_row(self):
        client = FakeClient(node_rows=[
            node_row("us-01", chatgpt延迟ms=200, openai延迟ms=300),
        ])
        summary = run(settings(dry_run=False), Logger(None), client=client,
                      prober=FakeProber())
        self.assertEqual(summary.valid, 1)


class SourceAgnosticTests(unittest.TestCase):
    def test_no_subscription_or_app_extraction_entry_point(self):
        self.assertFalse(hasattr(runner, "collect_entries"))
        self.assertFalse(hasattr(runner, "fetcher"))
        self.assertNotIn("subscription", sys.modules.get("node_ops", None).__dict__)

    def test_runner_source_has_no_fetch_or_app_tokens(self):
        source = open(os.path.join(SCRIPTS, "node_ops", "runner.py"),
                      encoding="utf-8").read()
        for token in ("fetch_subscription", "convert_content", "source_settings",
                      "from_app", "ReadProcessMemory", "extract_source1"):
            self.assertNotIn(token, source)

    def test_cli_has_no_sources_env(self):
        parser = cli.build_parser()
        options = {action.dest for action in parser._actions}
        self.assertNotIn("sources_env", options)
        self.assertIn("dry_run", options)


class LockAndCliTests(unittest.TestCase):
    def test_second_lock_is_busy(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "node_ops.lock")
        first = FileLock(path)
        first.acquire()
        self.addCleanup(first.release)
        second = FileLock(path)
        with self.assertRaises(LockBusy):
            second.acquire()

    def test_cli_dry_run_prints_summary_and_cleans_lock(self):
        directory = tempfile.mkdtemp()
        lock = os.path.join(directory, "run.lock")
        log = os.path.join(directory, "run.log")
        fake_summary = runner.RunSummary(collected=2, probed=2, alive=1,
                                         valid=0, dry_run=True)
        argv = ["--dry-run", "--lock-file", lock, "--log-file", log]
        with patch.object(cli, "_credentials", return_value=object()):
            with patch.object(cli, "run", return_value=fake_summary):
                with patch.object(sys, "stdout") as stdout:
                    code = cli.main(argv)
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(lock))
        self.assertTrue(any("collected=2" in str(call) for call in stdout.write.call_args_list))

    def test_cli_requires_credentials_even_for_dry_run(self):
        argv = ["--dry-run", "--lock-file", os.path.join(tempfile.mkdtemp(), "x.lock")]
        with patch.object(cli, "_credentials", return_value=None):
            code = cli.main(argv)
        self.assertEqual(code, 2)

    def test_module_help_runs(self):
        result = subprocess.run(
            [sys.executable, "-m", "node_ops", "--help"],
            cwd=SCRIPTS, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--dry-run", result.stdout)
        self.assertIn("--ensure-tables", result.stdout)
        self.assertNotIn("--sources-env", result.stdout)


if __name__ == "__main__":
    unittest.main()
