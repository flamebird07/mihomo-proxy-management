"""node_ops: Feishu client safety, idempotent schema, no-write dry-run."""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.abspath(os.path.join(HERE, os.pardir, "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from node_ops import feishu, schema  # noqa: E402
from node_ops.logutil import Logger  # noqa: E402


class FakeClient:
    def __init__(self, tables=None, fields=None, records=None):
        self.tables = list(tables or [])
        self.fields = fields or {}
        self.records = records or {}
        self.calls = []
        self._next_table = 1
        self._next_field = 1

    def list_tables(self):
        self.calls.append(("list_tables",))
        return list(self.tables)

    def create_table(self, name, fields):
        self.calls.append(("create_table", name, fields))
        table_id = f"tbl-new-{self._next_table}"
        self._next_table += 1
        self.tables.append({"name": name, "table_id": table_id})
        return table_id

    def list_fields(self, table_id):
        self.calls.append(("list_fields", table_id))
        return list(self.fields.get(table_id, []))

    def create_field(self, table_id, name, ftype, prop):
        self.calls.append(("create_field", table_id, name, ftype))

    def update_field(self, table_id, field_id, name, ftype, prop):
        self.calls.append(("update_field", table_id, name, prop))

    def list_records(self, table_id):
        self.calls.append(("list_records", table_id))
        return list(self.records.get(table_id, []))

    def batch_create(self, table_id, records):
        self.calls.append(("batch_create", table_id, records))
        return len(records)

    def batch_delete(self, table_id, record_ids):
        self.calls.append(("batch_delete", table_id, record_ids))
        return len(record_ids)


class SchemaIdempotencyTests(unittest.TestCase):
    def test_creates_both_tables_and_all_fields(self):
        client = FakeClient()
        messages = []
        tables = feishu.ensure_tables(client, messages.append)
        self.assertEqual(set(tables), {"nodes", "valid_nodes"})
        created_tables = [call for call in client.calls if call[0] == "create_table"]
        self.assertEqual([call[1] for call in created_tables],
                         [schema.NODES_TABLE_NAME, schema.VALID_TABLE_NAME])
        created_fields = [call[2] for call in client.calls if call[0] == "create_field"]
        self.assertEqual(
            created_fields,
            list(schema.field_names("nodes")) + list(schema.field_names("valid_nodes")),
        )

    def test_existing_complete_schema_is_untouched(self):
        def fields_for(spec):
            result = []
            for index, (name, ftype, prop) in enumerate(spec["fields"]):
                result.append({
                    "field_id": f"fld-{name}",
                    "field_name": name,
                    "type": ftype,
                    "property": prop,
                })
            return result

        tables = [
            {"name": schema.NODES_TABLE_NAME, "table_id": "tbl-n"},
            {"name": schema.VALID_TABLE_NAME, "table_id": "tbl-v"},
        ]
        fields = {"tbl-n": fields_for(schema.NODES_TABLE),
                  "tbl-v": fields_for(schema.VALID_TABLE)}
        client = FakeClient(tables=tables, fields=fields)
        feishu.ensure_tables(client, lambda _m: None)
        mutating = [call for call in client.calls
                    if call[0] in ("create_table", "create_field", "update_field")]
        self.assertEqual(mutating, [])

    def test_missing_single_select_option_is_extended(self):
        node_fields = []
        for name, ftype, prop in schema.NODES_TABLE["fields"]:
            current_prop = prop
            if name == "来源":
                current_prop = {"options": [{"name": "飞兔"}]}
            node_fields.append({"field_id": f"fld-{name}", "field_name": name,
                                "type": ftype, "property": current_prop})
        valid_fields = []
        for name, ftype, prop in schema.VALID_TABLE["fields"]:
            valid_fields.append({"field_id": f"fldv-{name}", "field_name": name,
                                 "type": ftype, "property": prop})
        tables = [
            {"name": schema.NODES_TABLE_NAME, "table_id": "tbl-n"},
            {"name": schema.VALID_TABLE_NAME, "table_id": "tbl-v"},
        ]
        client = FakeClient(tables=tables,
                            fields={"tbl-n": node_fields, "tbl-v": valid_fields})
        feishu.ensure_tables(client, lambda _m: None)
        updates = [call for call in client.calls if call[0] == "update_field"]
        self.assertEqual(len(updates), 1)
        options = [item["name"] for item in updates[0][3]["options"]]
        self.assertEqual(options[0], "飞兔")
        self.assertIn("未知", options)


class SharedObservationTests(unittest.TestCase):
    NOW = 1_800_000_000_000

    def row(self, host, *, stamp=None):
        return {"fields": {
            "来源": "飞兔", "节点名": "same-name", "地区组": "美国", "GPT可用": True,
            "节点配置JSON": {"name": "same-name", "type": "ss", "server": host, "port": 443},
            "同步时间": self.NOW if stamp is None else stamp,
        }}

    def append(self, client, records):
        return feishu.append_valid_rows(client, "tbl", records, self.NOW,
                                        lambda _m: None, stale_minutes=10_080)

    def test_smaller_or_empty_host_result_keeps_all_recent_rows(self):
        a, b = self.row("a.invalid"), self.row("b.invalid")
        client = FakeClient(records={"tbl": [a, b]})
        self.assertEqual(self.append(client, [a]), 0)
        self.assertEqual(self.append(client, []), 0)
        self.assertFalse(any(call[0] in ("batch_create", "batch_delete") for call in client.calls))

    def test_same_name_different_config_is_appended_without_replacing(self):
        a, b = self.row("a.invalid"), self.row("b.invalid")
        client = FakeClient(records={"tbl": [a]})
        self.assertEqual(self.append(client, [b, b]), 1)
        self.assertEqual([call[0] for call in client.calls].count("batch_create"), 1)
        self.assertNotIn("batch_delete", [call[0] for call in client.calls])

    def test_expiry_rechecks_candidates_and_retains_exact_boundary(self):
        cutoff = self.NOW - 7 * 86_400_000
        rows = [dict(self.row("old.invalid", stamp=cutoff - 1), record_id="old"),
                dict(self.row("edge.invalid", stamp=cutoff), record_id="edge"),
                dict(self.row("refresh.invalid", stamp=cutoff - 1), record_id="refreshed")]
        after = rows[:2] + [dict(self.row("refresh.invalid"), record_id="refreshed")]
        client = FakeClient(records={"tbl": rows})
        client.list_records = MagicMock(side_effect=[rows, after])
        self.assertEqual(feishu.tombstone_stale_rows(client, "tbl", 10_080,
                                                    self.NOW, lambda _m: None), 1)
        self.assertIn(("batch_delete", "tbl", ["old"]), client.calls)


class CredentialLoggingTests(unittest.TestCase):
    def test_token_and_secret_never_logged(self):
        messages = []
        client = feishu.FeishuClient("app-id", "SECRET-VALUE", "app-token", messages.append)
        client._raw = MagicMock(return_value={
            "code": 0, "tenant_access_token": "TOKEN-VALUE", "expire": 7200,
        })
        self.assertEqual(client.token(), "TOKEN-VALUE")
        joined = "\n".join(messages)
        self.assertNotIn("SECRET-VALUE", joined)
        self.assertNotIn("TOKEN-VALUE", joined)

    def test_logger_scrubs_registered_secret(self):
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        log = Logger(handle.name)
        log.add_secret("SECRET-VALUE")
        log.info("secret is SECRET-VALUE")
        with open(handle.name, encoding="utf-8") as stream:
            text = stream.read()
        self.assertNotIn("SECRET-VALUE", text)
        self.assertIn("<redacted>", text)

    def test_token_error_has_no_secret_detail(self):
        messages = []
        client = feishu.FeishuClient("app-id", "SECRET-VALUE", "app-token", messages.append)
        client._raw = MagicMock(return_value={"code": 99991663, "msg": "SECRET-VALUE"})
        with self.assertRaises(feishu.FeishuError) as caught:
            client.token()
        self.assertEqual(caught.exception.kind, "token_error")
        self.assertNotIn("SECRET-VALUE", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
