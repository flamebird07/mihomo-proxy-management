"""Minimal Feishu Bitable client (self-contained copy/rewrite).

Read operations: tenant token, list tables, list records.
Write operations (used by ``--collect`` only): create/patch tables and fields,
batch create, batch delete, full table replacement.

Security contract:
  * app_secret and tenant_access_token are never logged, printed or stored
    outside this object;
  * transport failures are reduced to a fixed class / numeric HTTP status.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from . import schema
from .subscription import SubscriptionError, semantic_key

RETRY_CODES = {1254290, 1254291, 1254607, 99991400, 1310213}
TOKEN_CODES = {99991661, 99991663, 99991664, 99991668}

BASE = "https://open.feishu.cn/open-apis"


class FeishuError(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}{':' + detail if detail else ''}")
        self.kind = kind
        self.detail = detail


class FeishuClient:
    def __init__(self, app_id: str, app_secret: str, app_token: str,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.app_token = app_token
        self._log = log
        self._token: Optional[str] = None
        self._expires_at = 0.0

    # -- transport ---------------------------------------------------------

    def _raw(self, method: str, url: str, body: Optional[dict],
             headers: Dict[str, str], timeout: int = 30) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # The HTTP body may echo request details; keep only the status.
            raise FeishuError(f"http_{exc.code}") from None
        except (socket.timeout, TimeoutError):
            raise FeishuError("timeout") from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise FeishuError("timeout") from None
            raise FeishuError("network_error") from None
        except Exception as exc:  # pragma: no cover - defensive
            raise FeishuError(type(exc).__name__.lower()) from None
        try:
            return json.loads(raw or "{}")
        except ValueError:
            raise FeishuError("bad_response") from None

    def token(self) -> str:
        if self._token and time.time() < self._expires_at - 120:
            return self._token
        payload = self._raw(
            "POST",
            f"{BASE}/auth/v3/tenant_access_token/internal",
            {"app_id": self.app_id, "app_secret": self.app_secret},
            {"Content-Type": "application/json; charset=utf-8"},
            timeout=20,
        )
        if payload.get("code") != 0 or not payload.get("tenant_access_token"):
            raise FeishuError("token_error")
        self._token = payload["tenant_access_token"]
        self._expires_at = time.time() + int(payload.get("expire") or 7200)
        return self._token

    def call(self, method: str, path: str, body: Optional[dict] = None,
             params: Optional[dict] = None) -> dict:
        url = BASE + path
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        delay = 1.0
        for attempt in range(4):
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {self.token()}",
            }
            payload = self._raw(method, url, body, headers)
            code = payload.get("code", 0)
            if code == 0:
                return payload.get("data") or {}
            if code in TOKEN_CODES:
                self._token = None
                if attempt < 3:
                    time.sleep(0.5)
                    continue
                raise FeishuError("token_error")
            if code in RETRY_CODES:
                if attempt < 3:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise FeishuError("rate_limited")
            raise FeishuError("api_error", f"code={code}")
        raise FeishuError("api_error")

    # -- tables ------------------------------------------------------------

    def list_tables(self) -> List[dict]:
        tables: List[dict] = []
        page_token = ""
        while True:
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self.call("GET", f"/bitable/v1/apps/{self.app_token}/tables",
                             params=params)
            tables.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return tables

    def create_table(self, name: str, fields: list[tuple]) -> str:
        body = {"table": {"name": name, "default_view_name": "表格", "fields": [
            {"field_name": f[0], "type": f[1], **({"property": f[2]} if f[2] else {})}
            for f in fields
        ]}}
        data = self.call("POST", f"/bitable/v1/apps/{self.app_token}/tables", body=body)
        table_id = data.get("table_id") or ""
        if not table_id:
            raise FeishuError("api_error", "create_table_no_id")
        return table_id

    def list_fields(self, table_id: str) -> List[dict]:
        fields: List[dict] = []
        page_token = ""
        while True:
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self.call(
                "GET",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields",
                params=params,
            )
            fields.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return fields

    def create_field(self, table_id: str, name: str, ftype: int,
                     prop: Optional[dict]) -> None:
        body: Dict[str, Any] = {"field_name": name, "type": ftype}
        if prop:
            body["property"] = prop
        self.call("POST", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields",
                  body=body)

    def update_field(self, table_id: str, field_id: str, name: str, ftype: int,
                     prop: dict) -> None:
        body = {"field_name": name, "type": ftype, "property": prop}
        self.call(
            "PUT",
            f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields/{field_id}",
            body=body,
        )

    # -- records -----------------------------------------------------------

    def list_records(self, table_id: str) -> List[dict]:
        records: List[dict] = []
        page_token = ""
        while True:
            params = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            data = self.call(
                "GET",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records",
                params=params,
            )
            records.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return records

    def batch_delete(self, table_id: str, record_ids: List[str]) -> int:
        deleted = 0
        for start in range(0, len(record_ids), 200):
            chunk = record_ids[start:start + 200]
            self.call(
                "POST",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records/batch_delete",
                body={"records": chunk},
            )
            deleted += len(chunk)
        return deleted

    def batch_create(self, table_id: str, records: List[dict]) -> List[str]:
        created_ids: List[str] = []
        for start in range(0, len(records), 100):
            chunk = records[start:start + 100]
            data = self.call(
                "POST",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records/batch_create",
                body={"records": chunk},
            )
            for item in data.get("records") or []:
                record_id = item.get("record_id")
                if record_id:
                    created_ids.append(record_id)
        return created_ids

    def update_record(self, table_id: str, record_id: str, fields: dict) -> None:
        self.call(
            "PUT",
            f"/bitable/v1/apps/{self.app_token}/tables/{table_id}"
            f"/records/{record_id}",
            body={"fields": fields},
        )


# ---------------------------------------------------------------------------
# Provisioning
# ---------------------------------------------------------------------------

def ensure_fields(client: FeishuClient, table_id: str, fields: list[tuple],
                  log: Callable[[str], None]) -> None:
    existing = {f.get("field_name"): f for f in client.list_fields(table_id)}
    for name, ftype, prop in fields:
        current = existing.get(name)
        if current is not None and int(current.get("type") or 0) != int(ftype):
            log(f"field type mismatch name={name} existing={current.get('type')} wanted={ftype}")
            continue
        if current is None:
            try:
                client.create_field(table_id, name, ftype, prop)
                log(f"field created name={name} type={ftype}")
            except FeishuError as exc:
                log(f"field create failed name={name} class={exc.kind}")
            continue
        if ftype != schema.FT_SINGLE_SELECT or not prop:
            continue
        wanted = [option["name"] for option in prop.get("options", [])]
        have = [option.get("name") for option in
                ((current.get("property") or {}).get("options") or [])]
        missing = [item for item in wanted if item not in have]
        if not missing:
            continue
        merged = {"options": [{"name": item} for item in have + missing]}
        try:
            client.update_field(table_id, current.get("field_id", ""), name, ftype, merged)
            log(f"field options extended name={name} added={len(missing)}")
        except FeishuError as exc:
            log(f"field update failed name={name} class={exc.kind}")


def ensure_table(client: FeishuClient, spec: dict,
                 log: Callable[[str], None]) -> Dict[str, str]:
    """Idempotently create/patch one table. Returns {table_id, name}."""
    remote = {table.get("name"): table.get("table_id") for table in client.list_tables()}
    table_id = remote.get(spec["name"])
    if table_id:
        log(f"table exists name={spec['name']}")
    else:
        table_id = client.create_table(spec["name"], spec["fields"])
        log(f"table created name={spec['name']}")
    ensure_fields(client, table_id, spec["fields"], log)
    return {"table_id": table_id, "name": spec["name"]}


def ensure_tables(client: FeishuClient,
                  log: Callable[[str], None]) -> Dict[str, Dict[str, str]]:
    """Idempotently create both tables and their fields. Returns key -> info."""
    tables: Dict[str, Dict[str, str]] = {}
    for spec in schema.TABLE_SPECS:
        tables[spec["key"]] = ensure_table(client, spec, log)
    return tables


def replace_all(client: FeishuClient, table_id: str, records: List[dict],
                log: Callable[[str], None], *, dry_run: bool = False,
                allow_empty: bool = True) -> int:
    """Full replacement: create new rows, then delete the old ones.

    A failed/zero creation never deletes old rows.  With ``allow_empty=False``
    an empty payload aborts the replacement.
    """
    existing = client.list_records(table_id)
    old_ids = [row.get("record_id") for row in existing if row.get("record_id")]
    if dry_run:
        log(f"records dry-run create={len(records)} delete={len(old_ids)}")
        return 0
    if not records and not allow_empty:
        log(f"records replace refused empty_payload keep_old={len(old_ids)}")
        return 0
    if not records:
        if old_ids:
            deleted = client.batch_delete(table_id, old_ids)
            log(f"records deleted={deleted}")
        else:
            log("records created=0")
        return 0
    created_ids = client.batch_create(table_id, records)
    created = len(created_ids)
    log(f"records created={created}")
    if created != len(records):
        log("records delete skipped reason=create_incomplete")
        return created
    if old_ids:
        deleted = client.batch_delete(table_id, old_ids)
        log(f"records deleted={deleted}")
    return created


def _as_number(value: Any) -> Optional[int]:
    """Parse a NUMBER field readback that may arrive as int or str."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return None
    return None


def _row_source(fields: dict) -> str:
    value = fields.get("来源")
    if isinstance(value, list):
        return "".join(str(item.get("text", "")) if isinstance(item, dict) else str(item)
                       for item in value).strip()
    return str(value).strip() if value is not None else ""


def _row_name(fields: dict) -> str:
    value = fields.get("节点名")
    if isinstance(value, list):
        return "".join(str(item.get("text", "")) if isinstance(item, dict) else str(item)
                       for item in value).strip()
    return str(value).strip() if value is not None else ""


def _row_sync_ms(fields: dict) -> Optional[int]:
    """同步时间 (epoch ms) from a Bitable date cell, or None when unreadable."""
    value = fields.get("同步时间")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def node_config_key(fields: dict) -> Optional[str]:
    """Identify a node by its full configuration other than its display name."""
    raw = fields.get("节点配置JSON")
    if isinstance(raw, list):
        raw = "".join(str(item.get("text", "")) for item in raw if isinstance(item, dict))
    try:
        config = raw if isinstance(raw, dict) else json.loads(raw)
        return semantic_key(config) if isinstance(config, dict) else None
    except (TypeError, ValueError, SubscriptionError):
        return None


def append_source1_rows(client: FeishuClient, table_id: str, records: List[dict],
                        log: Callable[[str], None]) -> int:
    """Append distinct source-1 configs while preserving every existing row."""
    source = schema.SOURCE_BY_INDEX[1]
    existing = [row.get("fields") or {} for row in client.list_records(table_id)]
    source_rows = [fields for fields in existing if _row_source(fields) == source]
    occupied = {_row_name(fields) for fields in source_rows}
    seen = {node_config_key(fields) for fields in source_rows}
    pending_names = {_row_name(record["fields"]) for record in records}
    creates = []
    for record in records:
        fields = record["fields"]
        key = node_config_key(fields)
        if key is None or key in seen:
            continue
        original = name = _row_name(fields)
        suffix = 2
        while name in occupied or (name != original and name in pending_names):
            name = f"{original} [{suffix}]"
            suffix += 1
        config = json.loads(fields["节点配置JSON"])
        config["name"] = name
        creates.append({"fields": {
            **fields, "节点名": name,
            "节点配置JSON": json.dumps(config, ensure_ascii=False, allow_nan=False),
        }})
        occupied.add(name)
        seen.add(key)
    if not creates:
        log("records append source=1 created=0")
        return 0
    created = len(client.batch_create(table_id, creates))
    if created != len(creates):
        raise FeishuError("source1_partial_append", f"expected={len(creates)} created={created}")
    log(f"records append source=1 created={created}")
    return created


def upsert_source_rows(client: FeishuClient, table_id: str, source_number: int,
                       records: List[dict], now_ms: int,
                       log: Callable[[str], None]) -> int:
    """Fetch-side write discipline (user ruling, docs/CROSS-PLATFORM.md 5).

    Append new rows and update the identity columns of existing rows matched
    by (来源, 节点名) - a collect NEVER deletes, and it does not advance the
    tombstone clock: 同步时间 on an existing row belongs to the measuring
    side and means "last valid rate".  New rows start the clock at creation
    (now_ms) so a node never measured still ages out after the window.

    Matching deliberately ignores 源编号: source renumbering (e.g. 西瓜加速
    4 -> 3) must migrate existing rows in place instead of creating a second
    row for the same node.
    """
    if not records:
        log(f"records upsert skipped empty_payload source={source_number}")
        return 0
    existing = client.list_records(table_id)
    by_key: dict[tuple, dict] = {}
    for row in existing:
        rid = row.get("record_id")
        fields = row.get("fields") or {}
        if rid:
            by_key[(_row_source(fields), _row_name(fields))] = row

    def _retry(action):
        """One retry with backoff: the Feishu API has slow windows where a
        single call times out (observed live on collect writes)."""
        import time as _time

        try:
            return action()
        except FeishuError:
            _time.sleep(2)
            return action()

    created = 0
    updated = 0
    for record in records:
        fields = dict(record.get("fields") or {})
        key = (_row_source(fields), _row_name(fields))
        matched = by_key.pop(key, None)
        if matched is None:
            fields.setdefault("同步时间", now_ms)
            _retry(lambda: client.batch_create(table_id, [{"fields": fields}]))
            created += 1
        else:
            # Identity refresh only: never touch 同步时间 here.
            fields.pop("同步时间", None)
            _retry(lambda: client.update_record(table_id, matched["record_id"], fields))
            updated += 1
    log(f"records upsert source={source_number} created={created} updated={updated}")
    return created + updated


def tombstone_stale_rows(client: FeishuClient, table_id: str,
                         stale_minutes: int, now_ms: int,
                         log: Callable[[str], None]) -> int:
    """The ONLY delete on the master table: rows whose last valid rate
    (同步时间) is older than *stale_minutes*.  An unreadable clock keeps the
    row (fail-closed).  Time-driven only - never payload-driven."""
    threshold = int(stale_minutes) * 60 * 1000
    stale: List[str] = []
    for row in client.list_records(table_id):
        rid = row.get("record_id")
        if not rid:
            continue
        sync_ms = _row_sync_ms((row.get("fields") or {}))
        if sync_ms is not None and (now_ms - sync_ms) > threshold:
            stale.append(rid)
    if not stale:
        return 0
    deleted = client.batch_delete(table_id, stale)
    log(f"records tombstoned={deleted} reason=stale_no_data "
        f"window_minutes={int(stale_minutes)}")
    return deleted


def replace_source_rows(client: FeishuClient, table_id: str, source_number: int,
                        records: List[dict],
                        log: Callable[[str], None]) -> int:
    """Replace only the rows belonging to one source.

    New rows are created first; once every row was created, every pre-existing
    row of the same source that is not one of the newly created rows is
    deleted.  Under concurrent writers the last finisher therefore removes the
    other machine's rows for this source and no duplicate rows remain.

    An empty payload is refused: the source's old rows are kept.
    """
    if not records:
        log(f"records replace refused empty_payload source={source_number}")
        return 0
    created_ids = list(client.batch_create(table_id, records))
    created = len(created_ids)
    log(f"records created={created} source={source_number}")
    if created != len(records):
        log("records delete skipped reason=create_incomplete")
        return created
    existing = client.list_records(table_id)
    created_set = set(created_ids)
    stale: List[str] = []
    for row in existing:
        fields = row.get("fields") or {}
        if _as_number(fields.get("源编号")) != source_number:
            continue
        record_id = row.get("record_id")
        if not record_id or record_id in created_set:
            continue
        stale.append(record_id)
    if stale:
        deleted = client.batch_delete(table_id, stale)
        log(f"records deleted={deleted} source={source_number}")
    return created
