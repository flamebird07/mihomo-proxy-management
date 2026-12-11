"""Minimal Feishu Bitable client (self-contained copy/rewrite).

Security contract:
  * app_secret and tenant_access_token are never logged, printed or stored.
  * transport failures are reduced to a fixed class / numeric HTTP status.
  * table ids may be logged; credentials may not.

Only the operations needed by node_ops are implemented.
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
from .model import node_config_key

RETRY_CODES = {1254290, 1254291, 1254607, 99991400, 1310213}
TOKEN_CODES = {99991661, 99991663, 99991664, 99991668}

BASE = "https://open.feishu.cn/open-apis"


class FeishuError(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}{':' + detail if detail else ''}")
        self.kind = kind
        self.detail = detail


def _safe_log(log: Optional[Callable[[str], None]], message: str) -> None:
    if log is not None:
        log(message)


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
            raise FeishuError(f"http_{exc.code}") from None
        except (socket.timeout, TimeoutError):
            raise FeishuError("timeout") from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise FeishuError("timeout") from None
            raise FeishuError("network_error") from None
        except Exception as exc:  # pragma: no cover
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
        _safe_log(self._log, "feishu token acquired")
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

    def update_record(self, table_id: str, record_id: str, fields: dict) -> None:
        self.call(
            "PUT",
            f"/bitable/v1/apps/{self.app_token}/tables/{table_id}"
            f"/records/{record_id}",
            body={"fields": fields},
        )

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

    def batch_create(self, table_id: str, records: List[dict]) -> int:
        created = 0
        for start in range(0, len(records), 100):
            chunk = records[start:start + 100]
            self.call(
                "POST",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records/batch_create",
                body={"records": chunk},
            )
            created += len(chunk)
        return created


# ---------------------------------------------------------------------------
# Provisioning
# ---------------------------------------------------------------------------

def ensure_fields(client: FeishuClient, table_id: str, fields: list[tuple],
                  log: Callable[[str], None]) -> None:
    existing = {f.get("field_name"): f for f in client.list_fields(table_id)}
    for name, ftype, prop in fields:
        current = existing.get(name)
        if current is not None and int(current.get("type") or 0) != int(ftype):
            # Type changes are not silently coerced; report and create a fresh
            # field only if the platform allows it.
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


def ensure_tables(client: FeishuClient,
                  log: Callable[[str], None]) -> Dict[str, Dict[str, str]]:
    """Idempotently create both tables and their fields. Returns key -> info."""
    remote = {table.get("name"): table.get("table_id") for table in client.list_tables()}
    tables: Dict[str, Dict[str, str]] = {}
    for spec in schema.TABLE_SPECS:
        table_id = remote.get(spec["name"])
        if table_id:
            log(f"table exists name={spec['name']}")
        else:
            table_id = client.create_table(spec["name"], spec["fields"])
            log(f"table created name={spec['name']}")
        ensure_fields(client, table_id, spec["fields"], log)
        tables[spec["key"]] = {"table_id": table_id, "name": spec["name"]}
    return tables


def ensure_table(client: FeishuClient, spec: dict,
                 log: Callable[[str], None]) -> str:
    """Idempotently create one supplementary table (outside the 2-table contract)."""
    remote = {table.get("name"): table.get("table_id") for table in client.list_tables()}
    table_id = remote.get(spec["name"])
    if table_id:
        log(f"table exists name={spec['name']}")
    else:
        table_id = client.create_table(spec["name"], spec["fields"])
        log(f"table created name={spec['name']}")
    ensure_fields(client, table_id, spec["fields"], log)
    return table_id


def _cell_text(value) -> str:
    if isinstance(value, list):
        return "".join(str(item.get("text", "")) if isinstance(item, dict) else str(item)
                       for item in value).strip()
    return str(value).strip() if value is not None else ""


def _date_ms(value) -> Optional[int]:
    """Epoch-millisecond value of a Bitable date cell, or None when unreadable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = int(value)
        except (ValueError, OverflowError):
            return None
        return number if number >= 10**12 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number >= 10**12 else None
    return None


def _sync_ms(fields: dict):
    return _date_ms(fields.get("同步时间"))


def last_probe_ms(client, table_id: str) -> tuple[Optional[int], str]:
    """Latest 「测速状态」 stamp recorded by ANY host, and the host that did it."""
    best: Optional[int] = None
    host = ""
    for row in client.list_records(table_id):
        fields = row.get("fields") or {}
        if _cell_text(fields.get("通道")) != schema.PROBE_STATE_CHANNEL:
            continue
        stamp = _date_ms(fields.get("最近测速时间"))
        if stamp is None:
            continue
        if best is None or stamp > best:
            best, host = stamp, _cell_text(fields.get("读取机器"))
    return best, host


def record_probe(client, table_id: str, stamp: int, host: str, nodes: int,
                 log: Callable[[str], None]) -> None:
    """Claim the probe slot for this round (one shared row, upserted)."""
    fields = {
        "通道": schema.PROBE_STATE_CHANNEL,
        "读取机器": host,
        "最近测速时间": stamp,
        "节点数": nodes,
    }
    existing = None
    for row in client.list_records(table_id):
        row_fields = row.get("fields") or {}
        if (_cell_text(row_fields.get("通道")) == schema.PROBE_STATE_CHANNEL
                and row.get("record_id")):
            existing = row
            break
    if existing is not None:
        client.update_record(table_id, existing["record_id"], fields)
    else:
        client.batch_create(table_id, [{"fields": fields}])
    log(f"probe state recorded host={host} nodes={nodes}")


def upsert_node_rows(client, table_id: str, records: List[dict],
                     now_ms: int, log) -> int:
    """Refresh positive measurements on the exact configuration that was probed."""
    existing = client.list_records(table_id)
    by_key = {}
    for row in existing:
        rid = row.get("record_id")
        fields = row.get("fields") or {}
        config = node_config_key(fields)
        if rid and config is not None:
            by_key.setdefault((_cell_text(fields.get("来源")), _cell_text(fields.get("节点名")), config), row)
    # Fallback identity (name, config): an external writer that PUTs the row
    # without 来源 leaves the single-select empty, and an exact-key lookup then
    # matches nothing - the whole round writes 0 rows and 有效节点 stops
    # growing (observed 2026-12-10/11: updated=0 missing=131 every hour).
    by_name_key = {}
    for key, row in by_key.items():
        by_name_key.setdefault((key[1], key[2]), row)
    def _retry(action, what: str):
        """Run a write, retrying twice with backoff on transient Feishu
        errors (the API has slow windows where single PUTs time out)."""
        import time as _time

        last: Exception | None = None
        for attempt in range(3):
            try:
                return action()
            except FeishuError as exc:
                last = exc
                if attempt < 2:
                    _time.sleep(1 + 2 * attempt)
        raise last if last else RuntimeError(what)

    updated = 0
    missing = 0
    failed = 0
    for record in records:
        fields = {k: v for k, v in (record.get("fields") or {}).items() if v is not None}
        measured = {name: fields[name] for name in ("延迟ms", "chatgpt延迟ms", "openai延迟ms")
                    if isinstance(fields.get(name), (int, float)) and fields[name] > 0}
        if not measured:
            continue
        key = (_cell_text(fields.get("来源")), _cell_text(fields.get("节点名")), node_config_key(fields))
        matched = by_key.pop(key, None)
        if matched is None:
            matched = by_name_key.pop((key[1], key[2]), None)
            if matched is not None:
                matched_fields = matched.get("fields") or {}
                by_key.pop((_cell_text(matched_fields.get("来源")), key[1], key[2]), None)
        if matched is None:
            missing += 1
            continue
        try:
            previous = _sync_ms(matched.get("fields") or {})
            if previous is not None and previous >= now_ms:
                continue
            changes = {**measured, "存活": True, "同步时间": now_ms}
            # A GPT pass requires both targets in one round. Combining positive
            # values from different hosts or rounds would fake a prior pass.
            if not {"chatgpt延迟ms", "openai延迟ms"} <= measured.keys():
                changes.pop("chatgpt延迟ms", None)
                changes.pop("openai延迟ms", None)
            if fields.get("测速目标"):
                changes["测速目标"] = fields["测速目标"]
            if _cell_text(fields.get("实际地区")) not in ("", "未知"):
                changes.update({name: fields[name] for name in ("实际地区", "地区组", "地区检测时间")
                                if name in fields})
            _retry(lambda: client.update_record(table_id, matched["record_id"], changes),
                   "update")
            updated += 1
        except Exception:  # noqa: BLE001 - one slow row must not kill the round
            failed += 1
    log(f"records upsert updated={updated} missing={missing} failed={failed}")
    if failed and not updated:
        raise FeishuError("api_error", "upsert_all_rows_failed")
    return updated


def tombstone_stale_rows(client, table_id: str, stale_minutes: int,
                         now_ms: int, log) -> int:
    """The ONLY delete on the master table: rows whose last valid rate
    (同步时间) is older than *stale_minutes*.  Unreadable clock keeps the
    row (fail-closed).  Time-driven only."""
    threshold = int(stale_minutes) * 60 * 1000
    def expired(row):
        clock = _sync_ms(row.get("fields") or {})
        return clock is not None and now_ms - clock > threshold

    candidates = {row["record_id"] for row in client.list_records(table_id)
                  if row.get("record_id") and expired(row)}
    if not candidates:
        return 0
    # A parallel host may have just refreshed a candidate.
    stale = [row["record_id"] for row in client.list_records(table_id)
             if row.get("record_id") in candidates and expired(row)]
    if not stale:
        return 0
    deleted = client.batch_delete(table_id, stale)
    log(f"records tombstoned={deleted} reason=stale_no_data "
        f"window_minutes={int(stale_minutes)}")
    return deleted


VALID_OBSERVATION_INTERVAL_MS = 6 * 60 * 60 * 1000


def append_valid_rows(client: FeishuClient, table_id: str, records: List[dict],
                      now_ms: int, log: Callable[[str], None], *,
                      stale_minutes: int) -> int:
    """Append immutable successful observations. Old rows expire separately."""
    if not records:
        return 0

    def key(fields):
        config = node_config_key(fields)
        if config is None:
            return None
        return (_cell_text(fields.get("来源")), config, _cell_text(fields.get("地区组")))

    interval = min(VALID_OBSERVATION_INTERVAL_MS, stale_minutes * 60_000 // 2)
    recent = set()
    for row in client.list_records(table_id):
        fields = row.get("fields") or {}
        clock = _sync_ms(fields)
        if fields.get("GPT可用") is True and clock is not None and 0 <= now_ms - clock < interval:
            recent.add(key(fields))

    pending = []
    for record in records:
        fields = record.get("fields") or {}
        identity = key(fields)
        if fields.get("GPT可用") is not True or identity is None or identity in recent:
            continue
        recent.add(identity)
        pending.append(record)
    created = client.batch_create(table_id, pending) if pending else 0
    log(f"records append valid created={created} skipped={len(records) - len(pending)}")
    if created != len(pending):
        raise FeishuError("api_error", "valid_append_incomplete")
    return created
