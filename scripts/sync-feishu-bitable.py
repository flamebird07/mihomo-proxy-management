#!/usr/bin/env python3
"""Sync mihomo three-source status + Grok speed test into a Feishu Bitable.

Three tables are maintained in one Bitable app (one sync batch per run):

  1. 订阅源状态   - one fixed row per subscription source (飞兔/星辰/CoffeeCloud/西瓜加速)
  2. 可测速节点   - every parsed node with its Grok homepage delay
  3. GPT可用地区组 - Nodes whose Grok trace test succeeded AND whose measured
     egress (ipinfo through that node) is Singapore/US

Security contract
-----------------
* Subscription URLs, FEISHU_APP_SECRET, FEISHU_BITABLE_APP_TOKEN and
  tenant_access_token are never printed, logged or persisted by this script.
* Log lines carry only HTTP status codes, row counts and error
  classifications (http_403 / token_error / timeout / tls_error / dns_error /
  connection_reset / connection_refused / network_error / parse_error /
  api_error).
* The state file keeps table_id values only (no credentials).
* stdout carries the operator summary only; progress goes to the log file.

Usage
-----
  python sync-feishu-bitable.py                     # daily default: 表1 + speed test + 表2/表3
  python sync-feishu-bitable.py --dry-run           # collect + test, no write
  python sync-feishu-bitable.py --ensure-tables     # only create tables
  python sync-feishu-bitable.py --no-speedtest      # 表1 only, skip the speed test (manual only)
  python sync-feishu-bitable.py --speedtest-write   # speed test, write 表2/表3 only (manual only)

The scheduled daily sync (run-feishu-bitable-sync.bat, task MihomoFeishuBitableSync)
runs the default full path: speed test and write 表1/表2/表3. --no-speedtest and
--speedtest-write are optional manual switches, not the default. run-feishu-speedtest.bat
is an optional manual entrypoint that refreshes 表2/表3 without touching 表1.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import http.client
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import convert_sub  # noqa: E402  (same directory, project-local converter)
from portable_paths import portable_core, portable_path  # noqa: E402

try:
    import yaml  # noqa: F401  (convert_sub already requires it)
except ImportError:  # pragma: no cover - convert_sub fails closed on its own
    yaml = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Kept for entrypoints that reference base.DEFAULT_APP_TOKEN; the token itself
# is resolved by resolve_app_token, never hardcoded.
DEFAULT_APP_TOKEN = None
APP_TOKEN_ENV_KEY = "FEISHU_BITABLE_APP_TOKEN"
DEFAULT_ENV_FILE = portable_path(r"C:\Users\Administrator\.hermes\.env")
DEFAULT_STATE_FILE = portable_path(r"C:\mihomo\feishu-bitable-tables.json")
DEFAULT_SYNC_STATE_FILE = portable_path(r"C:\mihomo\state\feishu-bitable-sync-state.json")
DEFAULT_LOG_FILE = portable_path(r"C:\mihomo\logs\feishu-bitable-sync.log")
DEFAULT_SOURCES_ENV = str(SCRIPT_DIR.parent / "config" / "subscription.env")
DEFAULT_CORE = portable_core(r"C:\mihomo\mihomo.exe")
DEFAULT_TARGET = "https://grok.com/"
CHATGPT_TARGET = "https://chatgpt.com/cdn-cgi/trace"
OPENAI_TARGET = "https://api.openai.com"
DEFAULT_GPT_HISTORY_FILE = portable_path(r"C:\mihomo\feishu-gpt-history.json")
GPT_REQUIRED_CONSECUTIVE = 2
SPEEDTEST_MAX_WORKERS = 4
SPEEDTEST_TOTAL_BUDGET_S = 600.0
DEFAULT_LIVE_CONTROLLER = "http://127.0.0.1:9090"
DEFAULT_LIVE_ENV = portable_path(r"C:\mihomo\subscription.env")
DEFAULT_FETCH_PROXY = "http://127.0.0.1:7890"
DEFAULT_LOCK_FILE = portable_path(r"C:\mihomo\feishu-bitable-sync.lock")
DEFAULT_PROVIDER_DIR = portable_path(r"C:\mihomo\providers")

# Fetch resilience: each transport path gets FETCH_MAX_ATTEMPTS tries with an
# exponential backoff between them (10s, then 20s).
FETCH_MAX_ATTEMPTS = 3
FETCH_BACKOFF_BASE_S = 10.0
FETCH_BACKOFF_FACTOR = 2.0
# Server-side rejections are final; throttling/5xx may be transient.
FETCH_RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504, 520, 521, 522, 524})

# Transport-level classes (as opposed to http_N / parse_error).
NETWORK_CLASSES = frozenset({
    "network_error", "timeout", "tls_error", "dns_error",
    "connection_reset", "connection_refused",
})

# Last-known-good cache may only carry node fields a mihomo proxy needs.
# Anything else (subscription URL, token, env) must never reach the file.
CACHE_PROXY_FIELDS = frozenset({
    "name", "type", "server", "port", "uuid", "cipher", "password",
    "protocol", "protocol-param", "obfs", "obfs-param", "obfs-password",
    "network", "tls", "servername", "sni", "alpn", "skip-cert-verify",
    "client-fingerprint", "flow", "packet-encoding", "reality-opts",
    "ws-opts", "h2-opts", "grpc-opts", "http-opts", "smux",
    "plugin", "plugin-opts", "udp", "udp-relay-mode", "congestion-controller",
    "heartbeat-interval", "reduce-rtt", "up", "down", "fast-open",
    "tfo", "mptcp", "min-idle-session", "idle-session-check-interval",
    "idle-session-timeout", "interface-name", "routing-mark", "ip",
})

PAGE_PROBE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PLACEHOLDER_TABLE_ID = "tbldzw2ismrKCEAC"
PLACEHOLDER_TABLE_NAME = "数据表"

SOURCE_NAMES = {1: "飞兔", 2: "西瓜2", 3: "CoffeeCloud", 4: "西瓜加速"}

# Feishu Bitable field types
FT_TEXT = 1
FT_NUMBER = 2
FT_SINGLE_SELECT = 3
FT_DATE_TIME = 5
FT_CHECKBOX = 7

DATE_PROPERTY = {"date_formatter": "yyyy/MM/dd HH:mm", "auto_fill": False}
NUMBER_PROPERTY = {"formatter": "0"}

TABLE_SPECS: list[dict[str, Any]] = [
    {
        "key": "sources",
        "name": "订阅源状态",
        "fields": [
            ("源名称", FT_TEXT, None),
            ("源编号", FT_NUMBER, NUMBER_PROPERTY),
            ("HTTP状态", FT_NUMBER, NUMBER_PROPERTY),
            ("拉取结果", FT_SINGLE_SELECT, {"options": [{"name": "成功"}, {"name": "失败"}, {"name": "缓存"}, {"name": "总表"}]}),
            ("节点数", FT_NUMBER, NUMBER_PROPERTY),
            ("存活数", FT_NUMBER, NUMBER_PROPERTY),
            ("流量剩余", FT_TEXT, None),
            ("到期时间", FT_TEXT, None),
            ("失败原因", FT_TEXT, None),
            ("页面网址", FT_TEXT, None),
            ("页面可达", FT_SINGLE_SELECT, {"options": [{"name": n} for n in ("可达", "不可达", "未配置")]}),
            ("页面HTTP状态", FT_NUMBER, NUMBER_PROPERTY),
            ("页面探测延迟ms", FT_NUMBER, NUMBER_PROPERTY),
            ("同步时间", FT_DATE_TIME, DATE_PROPERTY),
        ],
    },
    {
        "key": "nodes",
        "name": "可测速节点",
        "fields": [
            ("节点名", FT_TEXT, None),
            ("来源", FT_SINGLE_SELECT, {"options": [{"name": n} for n in ("飞兔", "星辰", "CoffeeCloud", "西瓜加速", "西瓜2", "未知")]}),
            ("协议", FT_TEXT, None),
            # Free-form from ipinfo.io/json via that node: 中文 国家/地区/城市 or "未知".
            ("实际地区", FT_TEXT, None),
            ("延迟ms", FT_NUMBER, NUMBER_PROPERTY),
            ("chatgpt延迟ms", FT_NUMBER, NUMBER_PROPERTY),
            ("openai延迟ms", FT_NUMBER, NUMBER_PROPERTY),
            ("存活", FT_CHECKBOX, None),
            ("测速目标", FT_TEXT, None),
            ("测速路径", FT_TEXT, None),
            ("地区检测时间", FT_DATE_TIME, DATE_PROPERTY),
            ("同步时间", FT_DATE_TIME, DATE_PROPERTY),
        ],
    },
    {
        "key": "gpt_regions",
        "name": "GPT可用地区组",
        "fields": [
            ("节点名", FT_TEXT, None),
            ("地区组", FT_SINGLE_SELECT, {"options": [{"name": "新加坡"}, {"name": "美国"}]}),
            # Full 中文 egress path (国家/地区/城市) from ipinfo; 地区组 stays coarse.
            ("实际地区", FT_TEXT, None),
            ("来源", FT_SINGLE_SELECT, {"options": [{"name": n} for n in ("飞兔", "星辰", "CoffeeCloud", "西瓜加速", "西瓜2", "未知")]}),
            ("延迟ms", FT_NUMBER, NUMBER_PROPERTY),
            ("GPT可用", FT_CHECKBOX, None),
            ("连续通过轮数", FT_NUMBER, NUMBER_PROPERTY),
            ("代理组", FT_TEXT, None),
            ("同步时间", FT_DATE_TIME, DATE_PROPERTY),
        ],
    },
]

# Rate-limit / transient API codes returned by the Bitable endpoints.
RETRY_CODES = {1254290, 1254291, 1254607, 99991400, 1310213}
TOKEN_CODES = {99991661, 99991663, 99991664, 99991668}

SG_PATTERN = re.compile(r"新加坡|狮城|獅城|singapore|🇸🇬|\bSGP?\b", re.IGNORECASE)
TW_PATTERN = re.compile(r"台湾|台灣|taiwan|🇹🇼|\bTW\b", re.IGNORECASE)
US_PATTERN = re.compile(
    r"美国|美國|united states|\bUSA?\b|🇺🇸|los angeles|san jose|seattle|dallas|chicago|"
    r"new york|ashburn|silicon valley|phoenix|miami|atlanta|las vegas|portland|denver|"
    r"virginia|ohio|california|圣何塞|洛杉矶|西雅图|达拉斯|芝加哥|纽约|硅谷|凤凰城",
    re.IGNORECASE,
)
HK_PATTERN = re.compile(
    r"香港|hong\s*kong|🇭🇰|\bHK\b|\bHKG\b",
    re.IGNORECASE,
)
JP_PATTERN = re.compile(
    r"日本|japan|tokyo|osaka|🇯🇵|\bJP\b|\bJPN\b",
    re.IGNORECASE,
)
KR_PATTERN = re.compile(
    r"韩国|韓國|korea|seoul|🇰🇷|\bKR\b|\bKOR\b",
    re.IGNORECASE,
)
UK_PATTERN = re.compile(
    r"英国|英國|united\s*kingdom|\bUK\b|\bGBR\b|london|🇬🇧",
    re.IGNORECASE,
)
DE_PATTERN = re.compile(
    r"德国|德國|germany|frankfurt|berlin|🇩🇪|\bDE\b|\bDEU\b",
    re.IGNORECASE,
)

# --- 实际地区 中文标注 -------------------------------------------------------
# ISO2 (upper) -> 中文. Unknown codes keep the raw spelling.
COUNTRY_ZH: dict[str, str] = {
    "US": "美国", "TW": "台湾", "HK": "香港", "MO": "澳门", "CN": "中国",
    "JP": "日本", "KR": "韩国", "SG": "新加坡", "MY": "马来西亚",
    "TH": "泰国", "VN": "越南", "PH": "菲律宾", "ID": "印度尼西亚",
    "IN": "印度", "PK": "巴基斯坦", "BD": "孟加拉国", "KH": "柬埔寨",
    "LA": "老挝", "MM": "缅甸", "NP": "尼泊尔", "LK": "斯里兰卡",
    "MN": "蒙古", "KZ": "哈萨克斯坦", "UZ": "乌兹别克斯坦",
    "DE": "德国", "GB": "英国", "UK": "英国", "IE": "爱尔兰",
    "FR": "法国", "NL": "荷兰", "BE": "比利时", "LU": "卢森堡",
    "CH": "瑞士", "AT": "奥地利", "IT": "意大利", "ES": "西班牙",
    "PT": "葡萄牙", "SE": "瑞典", "NO": "挪威", "DK": "丹麦",
    "FI": "芬兰", "IS": "冰岛", "PL": "波兰", "CZ": "捷克",
    "SK": "斯洛伐克", "HU": "匈牙利", "RO": "罗马尼亚", "BG": "保加利亚",
    "GR": "希腊", "HR": "克罗地亚", "SI": "斯洛文尼亚", "RS": "塞尔维亚",
    "LT": "立陶宛", "LV": "拉脱维亚", "EE": "爱沙尼亚", "UA": "乌克兰",
    "BY": "白俄罗斯", "MD": "摩尔多瓦", "CY": "塞浦路斯", "MT": "马耳他",
    "RU": "俄罗斯", "TR": "土耳其", "IL": "以色列", "AE": "阿联酋",
    "SA": "沙特阿拉伯", "QA": "卡塔尔", "KW": "科威特", "EG": "埃及",
    "ZA": "南非", "NG": "尼日利亚", "KE": "肯尼亚",
    "CA": "加拿大", "MX": "墨西哥", "BR": "巴西", "AR": "阿根廷",
    "CL": "智利", "CO": "哥伦比亚", "PE": "秘鲁", "UY": "乌拉圭",
    "EC": "厄瓜多尔", "VE": "委内瑞拉", "PA": "巴拿马", "CR": "哥斯达黎加",
    "AU": "澳大利亚", "NZ": "新西兰", "GU": "关岛", "PR": "波多黎各",
    "FJ": "斐济", "AM": "亚美尼亚", "GE": "格鲁吉亚", "AZ": "阿塞拜疆",
}

# Full English country names (lower-case) -> 中文, for payloads without an ISO code.
COUNTRY_NAME_ZH: dict[str, str] = {
    "united states": "美国", "united states of america": "美国", "usa": "美国",
    "taiwan": "台湾", "hong kong": "香港", "macau": "澳门", "macao": "澳门",
    "china": "中国", "japan": "日本", "south korea": "韩国",
    "korea, republic of": "韩国", "republic of korea": "韩国",
    "singapore": "新加坡", "malaysia": "马来西亚", "thailand": "泰国",
    "vietnam": "越南", "viet nam": "越南", "philippines": "菲律宾",
    "indonesia": "印度尼西亚", "india": "印度", "pakistan": "巴基斯坦",
    "germany": "德国", "united kingdom": "英国", "great britain": "英国",
    "ireland": "爱尔兰", "france": "法国", "netherlands": "荷兰",
    "the netherlands": "荷兰", "belgium": "比利时", "luxembourg": "卢森堡",
    "switzerland": "瑞士", "austria": "奥地利", "italy": "意大利",
    "spain": "西班牙", "portugal": "葡萄牙", "sweden": "瑞典",
    "norway": "挪威", "denmark": "丹麦", "finland": "芬兰", "iceland": "冰岛",
    "poland": "波兰", "czechia": "捷克", "czech republic": "捷克",
    "hungary": "匈牙利", "romania": "罗马尼亚", "greece": "希腊",
    "russia": "俄罗斯", "russian federation": "俄罗斯", "turkey": "土耳其",
    "israel": "以色列", "united arab emirates": "阿联酋",
    "saudi arabia": "沙特阿拉伯", "qatar": "卡塔尔", "egypt": "埃及",
    "south africa": "南非", "canada": "加拿大", "mexico": "墨西哥",
    "brazil": "巴西", "argentina": "阿根廷", "chile": "智利",
    "colombia": "哥伦比亚", "peru": "秘鲁", "australia": "澳大利亚",
    "new zealand": "新西兰",
}

# Region / city spellings (lower-case, single-spaced) -> 中文.
# Missing entries keep the original English/local spelling.
REGION_CITY_ZH: dict[str, str] = {
    # --- US states / cities ---
    "california": "加利福尼亚", "ca": "加利福尼亚",
    "new york": "纽约", "new york state": "纽约", "ny": "纽约",
    "texas": "德克萨斯", "tx": "德克萨斯",
    "washington": "华盛顿", "wa": "华盛顿",
    "illinois": "伊利诺伊", "il": "伊利诺伊",
    "florida": "佛罗里达", "fl": "佛罗里达",
    "georgia": "佐治亚", "ga": "佐治亚",
    "virginia": "弗吉尼亚", "va": "弗吉尼亚",
    "ohio": "俄亥俄", "oh": "俄亥俄",
    "oregon": "俄勒冈", "or": "俄勒冈",
    "arizona": "亚利桑那", "az": "亚利桑那",
    "colorado": "科罗拉多", "co": "科罗拉多",
    "nevada": "内华达", "nv": "内华达",
    "new jersey": "新泽西", "nj": "新泽西",
    "massachusetts": "马萨诸塞", "ma": "马萨诸塞",
    "pennsylvania": "宾夕法尼亚", "pa": "宾夕法尼亚",
    "north carolina": "北卡罗来纳", "south carolina": "南卡罗来纳",
    "michigan": "密歇根", "minnesota": "明尼苏达", "missouri": "密苏里",
    "maryland": "马里兰", "utah": "犹他", "hawaii": "夏威夷",
    "alaska": "阿拉斯加",
    "los angeles": "洛杉矶", "san jose": "圣何塞", "seattle": "西雅图",
    "dallas": "达拉斯", "chicago": "芝加哥", "new york city": "纽约",
    "ashburn": "阿什本", "silicon valley": "硅谷", "phoenix": "凤凰城",
    "miami": "迈阿密", "atlanta": "亚特兰大", "las vegas": "拉斯维加斯",
    "portland": "波特兰", "denver": "丹佛", "san francisco": "旧金山",
    "fremont": "弗里蒙特", "sunnyvale": "桑尼维尔",
    "santa clara": "圣克拉拉", "reston": "雷斯顿", "sterling": "斯特灵",
    "columbus": "哥伦布", "honolulu": "檀香山", "anchorage": "安克雷奇",
    # --- Taiwan ---
    "changhua": "彰化", "changhua county": "彰化",
    "yuanlin": "员林", "yuanlin city": "员林",
    "taipei": "台北", "taipei city": "台北", "new taipei": "新北",
    "taichung": "台中", "taichung city": "台中", "tainan": "台南",
    "kaohsiung": "高雄", "kaohsiung city": "高雄", "taoyuan": "桃园",
    "hsinchu": "新竹", "keelung": "基隆", "chiayi": "嘉义",
    "yilan": "宜兰", "hualien": "花莲", "taitung": "台东",
    "miaoli": "苗栗", "nantou": "南投", "yunlin": "云林",
    "pingtung": "屏东", "penghu": "澎湖", "kinmen": "金门",
    # --- Hong Kong / Macau / Singapore ---
    "hong kong": "香港", "hongkong": "香港", "kowloon": "九龙",
    "new territories": "新界", "macau": "澳门", "macao": "澳门",
    "singapore": "新加坡", "central singapore": "新加坡",
    # --- Japan / Korea ---
    "tokyo": "东京", "osaka": "大阪", "kyoto": "京都", "hokkaido": "北海道",
    "aichi": "爱知", "fukuoka": "福冈", "kanagawa": "神奈川",
    "saitama": "埼玉", "chiba": "千叶", "hyogo": "兵库",
    "hiroshima": "广岛", "okinawa": "冲绳",
    "seoul": "首尔", "busan": "釜山", "incheon": "仁川",
    "gyeonggi": "京畿", "gyeonggi-do": "京畿",
    # --- Germany ---
    "hessen": "黑森", "hesse": "黑森", "bavaria": "巴伐利亚",
    "bayern": "巴伐利亚", "berlin": "柏林", "hamburg": "汉堡",
    "munich": "慕尼黑", "münchen": "慕尼黑", "saxony": "萨克森",
    "north rhine-westphalia": "北莱茵-威斯特法伦",
    "baden-württemberg": "巴登-符腾堡", "lower saxony": "下萨克森",
    "frankfurt": "法兰克福", "frankfurt am main": "法兰克福",
    # --- Other common exits ---
    "london": "伦敦", "manchester": "曼彻斯特", "amsterdam": "阿姆斯特丹",
    "paris": "巴黎", "sydney": "悉尼", "melbourne": "墨尔本",
    "mumbai": "孟买", "bangkok": "曼谷", "kuala lumpur": "吉隆坡",
    "manila": "马尼拉", "hanoi": "河内", "ho chi minh city": "胡志明市",
    "jakarta": "雅加达", "milan": "米兰", "madrid": "马德里",
    "sao paulo": "圣保罗", "mexico city": "墨西哥城", "moscow": "莫斯科",
    "istanbul": "伊斯坦布尔", "dubai": "迪拜", "riyadh": "利雅得",
    "dublin": "都柏林", "stockholm": "斯德哥尔摩", "zurich": "苏黎世",
    "vienna": "维也纳", "auckland": "奥克兰",
    # --- China mainland ---
    "hunan": "湖南", "guangdong": "广东", "zhejiang": "浙江",
    "jiangsu": "江苏", "fujian": "福建", "sichuan": "四川",
    "shanghai": "上海", "beijing": "北京", "shenzhen": "深圳",
    "guangzhou": "广州", "zhuzhou": "株洲", "changsha": "长沙",
}

# ---------------------------------------------------------------------------
# Logging (never writes secrets or URLs)
# ---------------------------------------------------------------------------

class Logger:
    MAX_BYTES = 5 * 1024 * 1024

    def __init__(self, path: str, verbose: bool = False) -> None:
        self.path = Path(path)
        self.verbose = verbose
        self._ready = False
        self.write_failures = 0
        self.last_write_error = ""
        self._degrade_reported = False

    def _open(self) -> None:
        if self._ready:
            return
        self._ready = True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > self.MAX_BYTES:
                backup = self.path.with_suffix(self.path.suffix + ".1")
                try:
                    if backup.exists():
                        backup.unlink()
                    self.path.rename(backup)
                except OSError:
                    self._report_write_failure(OSError("log rotation renamed nothing"),
                                               "rotation blocked")
        except OSError as exc:
            self._report_write_failure(exc, "log dir setup blocked")

    def _report_write_failure(self, exc: OSError, what: str) -> None:
        """A log write that failed is never allowed to be invisible.

        The scheduled bat used to `>>` its stdout into this same file; cmd keeps
        that handle open for the whole run, so every open() below raised
        PermissionError and the run left no trace. Say so on stderr once — the
        bat's redirect is a different file now — and keep counting for the caller.
        """
        self.write_failures += 1
        self.last_write_error = (f"{type(exc).__name__}(errno={exc.errno}) "
                                 f"at {self.path} {what}")
        if self._degrade_reported:
            return
        self._degrade_reported = True
        stream = sys.stderr
        if stream is None:
            return
        try:
            stream.write(f"{self._timestamp()} ERROR LOG-DEGRADED {self.last_write_error}\n")
            stream.flush()
        except (OSError, ValueError):
            pass

    def _timestamp(self) -> str:
        return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _write(self, level: str, message: str) -> None:
        line = f"{self._timestamp()} {level} {message}"
        self._open()
        try:
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            self._report_write_failure(exc, "append blocked")
            return
        if self.verbose:
            print(line, file=sys.stderr)

    def info(self, message: str) -> None:
        self._write("INFO", message)

    def warn(self, message: str) -> None:
        self._write("WARN", message)

    def error(self, message: str) -> None:
        self._write("ERROR", message)


# ---------------------------------------------------------------------------
# Env / secret loading
# ---------------------------------------------------------------------------

def read_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                key, sep, value = line.partition("=")
                if not sep:
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key.strip()] = value
    except (OSError, UnicodeError):
        pass
    return values


def resolve_app_token(cli_token: str | None, env: dict[str, str]) -> str:
    """Bitable app token: --app-token > process env > env file; "" when absent.

    The returned value is a credential: never log or print it.
    """
    for candidate in (cli_token, os.environ.get(APP_TOKEN_ENV_KEY), env.get(APP_TOKEN_ENV_KEY)):
        value = (candidate or "").strip()
        if value:
            return value
    return ""


class SyncError(Exception):
    """Failure carrying a classification string that is safe to log."""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(kind)
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------------------
# Single-instance lock
# ---------------------------------------------------------------------------
#
# Windows: a named kernel mutex (Local\mihomo-feishu-bitable-sync) provides the
# real mutual exclusion, so a crashed holder is taken over via WAIT_ABANDONED
# with no stale-unlink race. The lock FILE is metadata only (pid/ts/token) and
# is written after the mutex is held, so stale metadata is simply overwritten.
#
# Scope: hold this mutex only around Feishu list/create/delete (and matching
# schema ensure/update). Main-sync speed tests, page probes, and independent
# source1/source3 measurements must run unlocked so the PT10M Ninja task is
# not blocked for the ~10 minute main speed test.
#
# POSIX: the lock file itself is the mutex (O_CREAT|O_EXCL) plus stale-pid
# takeover, as before.

SYNC_MUTEX_NAME = r"Local\mihomo-feishu-bitable-sync"


def writer_mutex_name() -> str:
    """Main sync, ninja-only, and standalone source1 share one named mutex."""
    return SYNC_MUTEX_NAME


# Bounded wait for the write-section mutex only. Speed tests and independent
# probes run outside the lock, so contention is another writer's
# list/create/delete. 90s stays well under the Ninja task limit PT8M.
WRITER_LOCK_WAIT_MS = 90_000

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102

_KERNEL32: Any = None


def _kernel32() -> Any:
    """Load kernel32 once with explicit signatures (no pointer truncation)."""
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        class FILETIME(ctypes.Structure):
            _fields_ = [
                ("dwLowDateTime", wintypes.DWORD),
                ("dwHighDateTime", wintypes.DWORD),
            ]

        k32.FILETIME = FILETIME
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        k32.ReleaseMutex.restype = wintypes.BOOL
        _KERNEL32 = k32
    return _KERNEL32


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        k32 = _kernel32()
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if handle:
            k32.CloseHandle(handle)
            return True
        # OpenProcess can fail for a live process we may not fully query
        # (e.g. another user / elevated). ACCESS_DENIED means "still alive".
        err = ctypes.get_last_error()
        return err == ERROR_ACCESS_DENIED
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock_meta(path: str) -> tuple[int, str, str]:
    """Return (pid, ts, token) from the lock file; zeros/empty on failure."""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, "", ""
    pid = 0
    ts = ""
    token = ""
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("pid="):
            try:
                pid = int(line[4:].strip())
            except ValueError:
                pid = 0
        elif line.startswith("ts="):
            ts = line[3:].strip()
        elif line.startswith("token="):
            token = line[6:].strip()
    return pid, ts, token


def _mutex_flock_path(mutex_name: str) -> str:
    """Deterministic flock file for a Windows-style ``Local\\name``.

    Mirrors ``named_mutex_lock.posix_lock_path`` (inline so this script stays
    standalone when installed without its siblings).
    """
    import re as _re
    import tempfile as _tempfile

    safe = _re.sub(r"[^A-Za-z0-9._-]+", "_", mutex_name or "").strip("_") or "sync-mutex"
    directory = os.environ.get("NAMED_MUTEX_LOCK_DIR") or _tempfile.gettempdir()
    return os.path.join(directory, f".{safe}.lock")


def _acquire_mutex_flock(mutex_name: str, timeout_ms: int) -> int:
    """Take the name-scoped advisory flock, or raise SyncError lock_busy.

    On Windows the named mutex is the exclusion scope (kernel object keyed by
    ``mutex_name``); this flock is its POSIX counterpart so two SyncLocks with
    the same name exclude each other even when their metadata lock files live
    at different paths.  The kernel releases the lock when the holder dies.
    timeout_ms=0 is the historical zero-wait poll.
    """
    import fcntl

    path = _mutex_flock_path(mutex_name)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise SyncError("lock_busy", "mutex_flock_timeout") from None
            time.sleep(0.2)


class SyncLock:
    """Single-instance lock with explicit, token-checked ownership.

    ``release()`` is a no-op unless THIS object actually acquired the lock, and
    it never unlinks a lock file that carries another process's token.
    """

    def __init__(self, path: str, log: "Logger", *, mutex_name: str = SYNC_MUTEX_NAME) -> None:
        self.path = str(path)
        self.log = log
        self.mutex_name = mutex_name
        self.pid = os.getpid()
        self.token = secrets.token_hex(8)
        self.fd: int | None = None      # POSIX: lock file fd
        self.mutex: int | None = None   # Windows: named mutex handle
        self.mutex_fd: int | None = None  # POSIX: name-scoped flock fd
        self.held = False

    # -- helpers ---------------------------------------------------------
    def _payload(self) -> bytes:
        return (
            f"pid={self.pid}\n"
            f"ts={dt.datetime.now().isoformat(timespec='seconds')}\n"
            f"token={self.token}\n"
        ).encode("utf-8")

    def _ensure_dir(self) -> None:
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SyncError("lock_busy", "lock_dir_unavailable") from exc

    def _write_meta(self) -> None:
        try:
            with open(self.path, "wb") as handle:
                handle.write(self._payload())
        except OSError:
            # Metadata is advisory; the mutex/file still protects us.
            self.log.warn(f"lock metadata write failed path={self.path}")

    # -- acquire ---------------------------------------------------------
    def acquire(self, timeout_ms: int = 0) -> "SyncLock":
        """Acquire the mutex. timeout_ms=0 is the historical zero-wait poll."""
        self.timeout_ms = max(0, int(timeout_ms))
        self._ensure_dir()
        if sys.platform == "win32":
            self._acquire_mutex()
        else:
            self._acquire_file()
        self.held = True
        self.log.info(
            f"lock acquired path={self.path} pid={self.pid} "
            f"timeout_ms={self.timeout_ms}"
        )
        return self

    def _acquire_mutex(self) -> None:
        import ctypes

        k32 = _kernel32()
        handle = k32.CreateMutexW(None, True, self.mutex_name)
        if not handle:
            err = ctypes.get_last_error()
            self.log.error(f"lock busy path={self.path} reason=mutex_create_failed err={err}")
            raise SyncError("lock_busy", f"mutex_create_failed err={err}")

        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            # Another instance owns (or owned) the mutex. bInitialOwner is
            # ignored for an existing object, so wait up to timeout_ms
            # (0 = historical immediate lock_busy).
            timeout_ms = int(getattr(self, "timeout_ms", 0) or 0)
            rc = k32.WaitForSingleObject(handle, timeout_ms)
            if rc not in (WAIT_OBJECT_0, WAIT_ABANDONED):
                k32.CloseHandle(handle)
                reason = "mutex_timeout" if rc == WAIT_TIMEOUT else f"mutex_wait_failed rc={rc}"
                self.log.error(f"lock busy path={self.path} reason={reason}")
                raise SyncError("lock_busy", reason)
            if rc == WAIT_ABANDONED:
                self.log.warn(f"lock takeover path={self.path} reason=abandoned_mutex")
            elif timeout_ms:
                self.log.info(
                    f"lock waited path={self.path} timeout_ms={timeout_ms}"
                )

        self.mutex = int(handle)
        old_pid, old_ts, _old_token = _read_lock_meta(self.path)
        if old_pid and old_pid != self.pid:
            # Mutex already serializes writers, so stale metadata is safe to
            # overwrite here (no unlink/recreate race).
            self.log.warn(
                f"lock stale metadata overwritten path={self.path} "
                f"old_pid={old_pid} old_ts={old_ts or '?'}"
            )
        self._write_meta()

    def _acquire_file(self) -> None:
        self.mutex_fd = _acquire_mutex_flock(self.mutex_name, self.timeout_ms)
        try:
            self._acquire_file_locked()
        except BaseException:
            self._release_mutex_flock()
            raise

    def _acquire_file_locked(self) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        for _attempt in range(2):
            try:
                fd = os.open(self.path, flags)
            except FileExistsError:
                holder_pid, holder_ts, _token = _read_lock_meta(self.path)
                if holder_pid and _pid_alive(holder_pid):
                    self.log.error(
                        f"lock busy path={self.path} holder_pid={holder_pid} "
                        f"holder_ts={holder_ts or '?'}"
                    )
                    raise SyncError("lock_busy", f"holder_pid={holder_pid}")
                self.log.warn(
                    f"lock stale takeover path={self.path} dead_pid={holder_pid or 0} "
                    f"holder_ts={holder_ts or '?'}"
                )
                try:
                    os.unlink(self.path)
                except OSError as exc:
                    raise SyncError("lock_busy", "stale_unlink_failed") from exc
                continue
            except OSError as exc:
                raise SyncError("lock_busy", f"lock_open_failed:{exc.errno}") from exc
            try:
                os.write(fd, self._payload())
            except OSError:
                with contextlib.suppress(OSError):
                    os.close(fd)
                with contextlib.suppress(OSError):
                    os.unlink(self.path)
                raise SyncError("lock_busy", "lock_write_failed") from None
            self.fd = fd
            return
        raise SyncError("lock_busy", "reacquire_failed")

    def _release_mutex_flock(self) -> None:
        if self.mutex_fd is None:
            return
        import fcntl

        try:
            fcntl.flock(self.mutex_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(self.mutex_fd)
            self.mutex_fd = None

    # -- release ---------------------------------------------------------
    def release(self) -> None:
        if self.fd is None and self.mutex is None:
            # Never acquired, or already released: touch nothing on disk.
            self.log.info(f"lock release skipped (not owner) path={self.path}")
            self.held = False
            return

        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = None
        self._release_mutex_flock()

        # Unlink only while we still own the mutex, only if this object held the
        # lock, and only if the file still carries OUR token. A missing or
        # mismatched token means the file is not provably ours: leave it alone.
        try:
            if Path(self.path).exists():
                owner_pid, _ts, owner_token = _read_lock_meta(self.path)
                mine = self.held and bool(owner_token) and owner_token == self.token
                if mine:
                    os.unlink(self.path)
                    self.log.info(f"lock released path={self.path} pid={self.pid}")
                else:
                    self.log.warn(
                        f"lock release skipped (not owner) path={self.path} "
                        f"owner_pid={owner_pid or 0}"
                    )
        except OSError:
            self.log.warn(f"lock release failed path={self.path}")
        finally:
            self._release_mutex()
            self.held = False

    def _release_mutex(self) -> None:
        if self.mutex is None:
            return
        handle, self.mutex = self.mutex, None
        k32 = _kernel32()
        try:
            k32.ReleaseMutex(handle)
        finally:
            k32.CloseHandle(handle)


def acquire_sync_lock(path: str, log: "Logger") -> SyncLock:
    """Acquire the single-instance lock; raise SyncError(lock_busy) if held."""
    return SyncLock(path, log).acquire()


def release_sync_lock(lock: SyncLock | None, log: "Logger") -> None:
    """Release only if *lock* owns it; safe to call after a failed acquire."""
    if lock is None:
        log.info("lock release skipped (not owner)")
        return
    lock.release()


@contextlib.contextmanager
def hold_writer_lock(log: "Logger", path: str = DEFAULT_LOCK_FILE, *,
                     mutex_name: str = SYNC_MUTEX_NAME,
                     timeout_ms: int = WRITER_LOCK_WAIT_MS):
    """Hold the shared writer mutex only around Feishu list/create/delete.

    Speed tests and independent-source probes must run outside this context.
    The default wait is WRITER_LOCK_WAIT_MS (90s), well under the Ninja
    scheduled-task limit PT8M.
    """
    try:
        lock = SyncLock(path, log, mutex_name=mutex_name)
    except TypeError:
        # Test stubs may only accept (path, log).
        lock = SyncLock(path, log)
    try:
        lock.acquire(timeout_ms=timeout_ms)
    except TypeError:
        lock.acquire()
    try:
        yield lock
    finally:
        release_sync_lock(lock, log)


# ---------------------------------------------------------------------------
# Corpse cleanup (temp isolated instances only — production 6440/7890/9090
# and every live mihomo process must NEVER be touched by this path)
# ---------------------------------------------------------------------------

CORPSE_DIR_PREFIX = "mihomo-feishu-"
CORPSE_OWNER_FILENAME = "owner.json"
# FILETIME (100-ns ticks since 1601-01-01 UTC) minus Unix epoch.
_FILETIME_UNIX_EPOCH = 11_644_473_600


def _filetime_to_unix(filetime: Any) -> float:
    ticks = (int(filetime.dwHighDateTime) << 32) | int(filetime.dwLowDateTime)
    return ticks / 10_000_000 - _FILETIME_UNIX_EPOCH


def _unix_from_process_handle(k32: Any, handle: Any) -> float | None:
    import ctypes

    creation = k32.FILETIME()
    exit_time = k32.FILETIME()
    kernel_time = k32.FILETIME()
    user_time = k32.FILETIME()
    if not k32.GetProcessTimes(
        handle,
        ctypes.byref(creation),
        ctypes.byref(exit_time),
        ctypes.byref(kernel_time),
        ctypes.byref(user_time),
    ):
        return None
    return _filetime_to_unix(creation)


def _posix_process_create_time(pid: int) -> float | None:
    """Process start time on POSIX hosts, or None when unreadable.

    Linux ``ps`` answers ``-o etimes=`` in seconds directly; BSD/macOS ps
    lacks ``etimes``, so its ``etime=`` wall string (``[d-]hh:mm:ss`` or
    ``mm:ss``) is parsed instead.  Unreadable stays None - every caller is
    fail-closed on an unknown create time.
    """
    try:
        probed = subprocess.run(
            ["ps", "-o", "etimes=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5,
        )
        text = (probed.stdout or "").strip()
        if text.isdigit():
            return time.time() - int(text)
        probed = subprocess.run(
            ["ps", "-o", "etime=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5,
        )
        text = (probed.stdout or "").strip()
        if not text:
            return None
        days = 0
        if "-" in text:
            days_text, text = text.split("-", 1)
            days = int(days_text)
        parts = [int(part) for part in text.split(":")]
        if not parts or len(parts) > 3 or len(text.split(":")) > 3:
            return None
        while len(parts) < 3:
            parts.insert(0, 0)
        hours, minutes, seconds = parts
        return time.time() - (days * 86400 + hours * 3600 + minutes * 60 + seconds)
    except Exception:
        return None


def current_process_create_time() -> float | None:
    """Unix timestamp of this process's creation, or None if unreadable."""
    if sys.platform != "win32":
        return _posix_process_create_time(os.getpid())
    k32 = _kernel32()
    return _unix_from_process_handle(k32, k32.GetCurrentProcess())


def query_owner_process(pid: int) -> tuple[str, float | None]:
    """Identify a pid for owner.json checks.

    Returns ``(status, create_time_or_none)``:
      opened        — handle opened and create time read
      missing       — pid does not exist (proven)
      undetermined  — cannot prove either way (fail-closed)
    """
    if pid <= 0:
        return "undetermined", None
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "missing", None
        except OSError:
            return "undetermined", None
        # Alive: an unreadable create time stays fail-closed (undetermined),
        # otherwise ("opened", ts) enables the same pid-reuse detection the
        # Windows branch has.
        created = _posix_process_create_time(pid)
        if created is None:
            return "undetermined", None
        return "opened", created
    import ctypes

    k32 = _kernel32()
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        if err == ERROR_INVALID_PARAMETER:
            return "missing", None
        return "undetermined", None
    try:
        created = _unix_from_process_handle(k32, handle)
        if created is None:
            return "undetermined", None
        return "opened", created
    finally:
        k32.CloseHandle(handle)


def write_temp_dir_owner(directory: Path, log: "Logger | None" = None) -> None:
    """Persist creator pid + process create time as owner.json."""
    payload = {
        "pid": os.getpid(),
        "create_time": current_process_create_time(),
    }
    path = Path(directory) / CORPSE_OWNER_FILENAME
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        if log is not None:
            log.warn(f"temp owner.json write failed class=oserror name={Path(directory).name}")


def _create_times_match(left: float, right: float) -> bool:
    return abs(float(left) - float(right)) < 0.01


def classify_temp_dir_owner(directory: Path) -> str:
    """Classify a mihomo-feishu-* temp dir's owner.json.

    dead            — owner.json readable and owner proven not alive
                      (pid gone, or same pid with a different create time)
    alive           — same pid still running with matching create time
    missing_owner   — no owner.json
    unreadable      — present but not parseable / fields invalid
    undetermined    — pid/create time could not be queried (fail-closed)
    """
    path = Path(directory) / CORPSE_OWNER_FILENAME
    try:
        present = path.is_file()
    except OSError:
        return "undetermined"
    if not present:
        return "missing_owner"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return "unreadable"
    if not isinstance(data, dict):
        return "unreadable"
    raw_pid = data.get("pid")
    raw_create = data.get("create_time")
    if raw_pid is None or raw_create is None:
        return "unreadable"
    if isinstance(raw_pid, bool) or isinstance(raw_create, bool):
        return "unreadable"
    try:
        pid = int(raw_pid)
        create_time = float(raw_create)
    except (TypeError, ValueError):
        return "unreadable"
    if pid <= 0:
        return "unreadable"
    status, live_create = query_owner_process(pid)
    if status == "missing":
        return "dead"
    if status != "opened" or live_create is None:
        return "undetermined"
    if _create_times_match(live_create, create_time):
        return "alive"
    return "dead"



def find_stale_corpse_dirs(
    temp_roots: list[str],
    max_age_s: float = 1800.0,
    now: float | None = None,
) -> list[Path]:
    """mihomo-feishu-* dirs under temp roots older than max_age_s (never the fresh one)."""
    hits: list[Path] = []
    current = now if now is not None else time.time()
    for root in temp_roots:
        base = Path(root)
        try:
            if not base.is_dir():
                continue
            children = list(base.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.name.startswith(CORPSE_DIR_PREFIX) or not child.is_dir():
                continue
            try:
                age = current - child.stat().st_mtime
            except OSError:
                continue
            if age >= max_age_s:
                hits.append(child)
    return hits


def cleanup_temp_corpses(
    log: "Logger",
    temp_roots: list[str] | None = None,
    max_age_s: float = 1800.0,
) -> tuple[int, int]:
    """Remove stale mihomo-feishu-* temp directories; never kill processes.

    Option B (B5): delete the command-line process-kill sweep.
    After B2 narrowed the writer lock to Feishu writes, two overlapping
    main-sync speedtests can each own a live isolated kernel whose
    command line contains ``mihomo-feishu-``. The old
    ``_kill_corpse_processes`` matched only that substring and could
    terminate a sibling sync's fresh kernel.

    Isolated-core lifetime is owned exclusively by the ``test_isolated``
    Popen object (``finally: terminate()/kill()``). This helper never
    inspects or signals processes. The first returned count (historical
    ``procs_killed``) is always 0.

    B6: directory mtime is not a heartbeat. A directory is deleted only
    when it is older than *max_age_s* AND owner.json proves the creator
    is gone (pid missing, or same pid with a different process-create
    time). Missing, unreadable, or undecidable owner.json is fail-closed:
    the directory is skipped and a reason is logged.

    Only directory names starting with ``mihomo-feishu-`` are considered;
    production ports 6440/7890/9090 and production processes stay out
    of scope by construction.
    """
    roots = temp_roots or [tempfile.gettempdir()]
    dirs_removed = 0
    for path in find_stale_corpse_dirs(roots, max_age_s=max_age_s):
        verdict = classify_temp_dir_owner(path)
        if verdict != "dead":
            log.info(f"cleanup skip name={path.name} reason={verdict}")
            continue
        try:
            shutil.rmtree(path, ignore_errors=False)
            dirs_removed += 1
            log.info(f"cleanup remove name={path.name} reason=owner_dead")
        except OSError:
            log.warn(f"cleanup remove failed name={path.name} class=oserror")
    return 0, dirs_removed



# ---------------------------------------------------------------------------
# Feishu client
# ---------------------------------------------------------------------------

class FeishuClient:
    BASE = "https://open.feishu.cn/open-apis"

    def __init__(self, app_id: str, app_secret: str, app_token: str, log: Logger) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.app_token = app_token
        self.log = log
        self._token: str | None = None
        self._expires_at = 0.0

    # -- transport ---------------------------------------------------------

    def _raw(self, method: str, url: str, body: dict | None, headers: dict[str, str],
             timeout: int = 30) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # Surface only the API's own code/message (never request details):
            # field-validation bodies are what makes a 400 diagnosable.
            detail = ""
            try:
                payload = json.loads(exc.read().decode("utf-8", "replace") or "{}")
                detail = f"{payload.get('code', '')}:{payload.get('msg', '')}"[:160]
            except Exception:
                pass
            raise SyncError(f"http_{exc.code}", detail) from None
        except (socket.timeout, TimeoutError):
            raise SyncError("timeout") from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise SyncError("timeout") from None
            raise SyncError("network_error") from None
        except Exception as exc:  # pragma: no cover - defensive
            raise SyncError(type(exc).__name__.lower()) from None
        try:
            return json.loads(raw or "{}")
        except ValueError:
            raise SyncError("bad_response") from None

    def token(self) -> str:
        if self._token and time.time() < self._expires_at - 120:
            return self._token
        payload = self._raw(
            "POST",
            f"{self.BASE}/auth/v3/tenant_access_token/internal",
            {"app_id": self.app_id, "app_secret": self.app_secret},
            {"Content-Type": "application/json; charset=utf-8"},
            timeout=20,
        )
        code = payload.get("code")
        if code != 0 or not payload.get("tenant_access_token"):
            raise SyncError("token_error", f"code={code}")
        self._token = payload["tenant_access_token"]
        self._expires_at = time.time() + int(payload.get("expire") or 7200)
        self.log.info("token acquired")
        return self._token

    def call(self, method: str, path: str, body: dict | None = None,
             params: dict | None = None) -> dict:
        url = self.BASE + path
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
                raise SyncError("token_error", f"code={code}")
            if code in RETRY_CODES:
                if attempt < 3:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise SyncError("rate_limited", f"code={code}")
            raise SyncError("api_error", f"code={code}")
        raise SyncError("api_error", "retry_exhausted")

    # -- tables ------------------------------------------------------------

    def list_tables(self) -> list[dict]:
        tables: list[dict] = []
        page_token = ""
        while True:
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self.call("GET", f"/bitable/v1/apps/{self.app_token}/tables", params=params)
            tables.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return tables

    def create_table(self, name: str, fields: list[tuple]) -> str:
        body = {
            "table": {
                "name": name,
                "default_view_name": "表格",
                "fields": [
                    {"field_name": f[0], "type": f[1], **({"property": f[2]} if f[2] else {})}
                    for f in fields
                ],
            }
        }
        data = self.call("POST", f"/bitable/v1/apps/{self.app_token}/tables", body=body)
        table_id = data.get("table_id") or ""
        if not table_id:
            raise SyncError("api_error", "create_table_no_id")
        return table_id

    def delete_table(self, table_id: str) -> None:
        self.call("DELETE", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}")

    def list_fields(self, table_id: str) -> list[dict]:
        fields: list[dict] = []
        page_token = ""
        while True:
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self.call(
                "GET", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields", params=params
            )
            fields.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return fields

    def create_field(self, table_id: str, name: str, ftype: int, prop: dict | None) -> None:
        body: dict[str, Any] = {"field_name": name, "type": ftype}
        if prop:
            body["property"] = prop
        self.call("POST", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields", body=body)

    def update_field(self, table_id: str, field_id: str, name: str, ftype: int, prop: dict) -> None:
        body = {"field_name": name, "type": ftype, "property": prop}
        self.call(
            "PUT", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields/{field_id}", body=body
        )

    def delete_field(self, table_id: str, field_id: str) -> None:
        self.call(
            "DELETE", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/fields/{field_id}"
        )

    # -- records -----------------------------------------------------------

    def list_records(self, table_id: str) -> list[dict]:
        records: list[dict] = []
        page_token = ""
        while True:
            params = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            data = self.call(
                "GET", f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records", params=params
            )
            records.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return records

    def batch_delete(self, table_id: str, record_ids: list[str]) -> int:
        deleted = 0
        for start in range(0, len(record_ids), 200):
            chunk = record_ids[start:start + 200]
            self.call(
                "POST",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records/batch_delete",
                body={"records": chunk},
            )
            deleted += len(chunk)
            time.sleep(0.3)
        return deleted

    def batch_create(self, table_id: str, records: list[dict]) -> int:
        created = 0
        for start in range(0, len(records), 100):
            chunk = records[start:start + 100]
            self.call(
                "POST",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}/records/batch_create",
                body={"records": chunk},
            )
            created += len(chunk)
            time.sleep(0.3)
        return created

    def update_records(self, table_id: str, items: list[dict]) -> int:
        """Update existing rows one by one: ``[{"record_id", "fields"}]``.

        The tenant's ``records/batch_update`` endpoint rejects well-formed
        bodies with 99992402 "fields is required" (verified 2026-11-20, the
        request body was byte-exact against the documented shape), so updates
        go through the per-record ``PUT /records/{id}`` endpoint, which the
        same tenant accepts.  Row counts per tick are small (tens); the
        per-call latency is acceptable.
        """
        updated = 0
        for item in items:
            self.call(
                "PUT",
                f"/bitable/v1/apps/{self.app_token}/tables/{table_id}"
                f"/records/{item['record_id']}",
                body={"fields": item.get("fields") or {}},
            )
            updated += 1
        return updated


# ---------------------------------------------------------------------------
# Table provisioning
# ---------------------------------------------------------------------------

def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: str, tables: dict[str, dict[str, str]]) -> None:
    payload = {"tables": tables, "updated": dt.datetime.now().isoformat(timespec="seconds")}
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)
    except OSError:
        pass


RUN_RESULTS = ("ok", "lock_busy", "error")


def _stamp(moment: dt.datetime) -> str:
    return moment.isoformat(timespec="seconds")


def read_run_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_run_state(path: str, state: dict) -> None:
    """Replace the run-state file atomically: temp file in the same dir, then rename."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(target)


class RunRecorder:
    """Start / end / duration / result for one run, logged and mirrored to a state file.

    `mirror` is off for the entrypoints that are not the scheduled sync
    (--dry-run, --ensure-tables, --ninja-only): a manual probe must not make
    last_success_time look healthy while the daily task is failing.
    """

    def __init__(self, state_file: str, log: Logger, *, mirror: bool = True) -> None:
        self.state_file = state_file
        self.log = log
        self.mirror = mirror
        self.start_dt = dt.datetime.now()
        self._start_perf = time.monotonic()

    def log_start(self) -> None:
        self.log.info(f"sync start pid={os.getpid()} state_file={self.state_file}")

    def finish(self, code: int, result: str, reason: str = "") -> int:
        end_dt = dt.datetime.now()
        duration_sec = round(time.monotonic() - self._start_perf, 3)
        tail = f" reason={reason}" if reason else ""
        degraded = (f" log_write_failures={self.log.write_failures}"
                    if self.log.write_failures else "")
        self.log.info(f"sync end result={result} duration_sec={duration_sec}{tail}{degraded}")
        if self.mirror:
            self._mirror(result, reason, end_dt, duration_sec)
        return code

    def _mirror(self, result: str, reason: str, end_dt: dt.datetime,
                duration_sec: float) -> None:
        previous = read_run_state(self.state_file)
        carried = previous.get("consecutive_failures")
        carried = carried if isinstance(carried, int) and not isinstance(carried, bool) else 0
        ok = result == "ok"
        state = {
            "last_start": _stamp(self.start_dt),
            "last_end": _stamp(end_dt),
            "last_result": result,
            "last_success_time": (_stamp(end_dt) if ok
                                  else previous.get("last_success_time") or ""),
            "last_error": "" if ok else (reason or result),
            "duration_sec": duration_sec,
            "consecutive_failures": 0 if ok else carried + 1,
        }
        try:
            write_run_state(self.state_file, state)
        except OSError as exc:
            self.log.warn(f"sync state write failed path={self.state_file} "
                          f"{type(exc).__name__}(errno={exc.errno})")


def ensure_fields(client: FeishuClient, table_id: str, fields: list[tuple], log: Logger) -> None:
    existing = {f.get("field_name"): f for f in client.list_fields(table_id)}
    for name, ftype, prop in fields:
        current = existing.get(name)
        if current is not None and int(current.get("type") or 0) != int(ftype):
            # e.g. 实际地区 SINGLE_SELECT → TEXT for free-form ipinfo strings.
            try:
                client.delete_field(table_id, current.get("field_id", ""))
                log.info(f"field deleted for retype name={name} old_type={current.get('type')}")
                current = None
                existing.pop(name, None)
            except SyncError as exc:
                log.warn(f"field retype delete failed name={name} class={exc.kind}")
        if current is None:
            try:
                client.create_field(table_id, name, ftype, prop)
                log.info(f"field created name={name} type={ftype}")
            except SyncError as exc:
                log.warn(f"field create failed name={name} class={exc.kind}")
            continue
        if ftype != FT_SINGLE_SELECT or not prop:
            continue
        wanted = [o["name"] for o in prop.get("options", [])]
        current_prop = current.get("property") or {}
        have = [o.get("name") for o in (current_prop.get("options") or [])]
        missing = [name_ for name_ in wanted if name_ not in have]
        if not missing:
            continue
        merged = {"options": [{"name": n} for n in have + missing]}
        try:
            client.update_field(table_id, current.get("field_id", ""), name, ftype, merged)
            log.info(f"field options extended name={name} added={len(missing)}")
        except SyncError as exc:
            log.warn(f"field update failed name={name} class={exc.kind}")


def ensure_tables(client: FeishuClient, state_file: str, keep_placeholder: bool,
                  log: Logger) -> dict[str, dict[str, str]]:
    remote = {t.get("name"): t.get("table_id") for t in client.list_tables()}
    log.info(f"remote tables={len(remote)}")
    tables: dict[str, dict[str, str]] = {}
    for spec in TABLE_SPECS:
        table_id = remote.get(spec["name"])
        if table_id:
            log.info(f"table exists name={spec['name']}")
        else:
            table_id = client.create_table(spec["name"], spec["fields"])
            log.info(f"table created name={spec['name']}")
            time.sleep(0.4)
        ensure_fields(client, table_id, spec["fields"], log)
        tables[spec["key"]] = {"table_id": table_id, "name": spec["name"]}

    real_ids = {entry["table_id"] for entry in tables.values()}
    placeholder = remote.get(PLACEHOLDER_TABLE_NAME) or PLACEHOLDER_TABLE_ID
    if not keep_placeholder and placeholder and placeholder not in real_ids and len(tables) == 3:
        try:
            client.delete_table(placeholder)
            log.info("placeholder table removed")
        except SyncError as exc:
            log.warn(f"placeholder delete failed class={exc.kind}")

    save_state(state_file, tables)
    return tables


# ---------------------------------------------------------------------------
# Subscription collection (per source, then tagged)
# ---------------------------------------------------------------------------

class SourceResult:
    def __init__(self, index: int, name: str) -> None:
        self.index = index
        self.name = name
        self.http_status = 0
        self.result = "失败"
        self.nodes: list[dict] = []
        self.error = ""
        self.traffic = ""
        self.expire = ""
        # Landing-page probe (SOURCE_PAGE_URL_N); public URLs only.
        self.page_url = ""
        self.page_urls: list[str] = []  # primary → backup chain
        self.page_reach = "未配置"  # 可达 / 不可达 / 未配置
        self.page_http = 0
        self.page_delay_ms = 0

    @property
    def alive(self) -> int:
        return sum(1 for node in self.nodes if node.get("_delay"))


_TLS_TYPES = (ssl.SSLError,)  # SSLEOFError / SSLZeroReturnError / SSLCertVerificationError subclass it

# Text signatures for failures that do not surface as a dedicated exception
# type (Windows schannel, OpenSSL wrapped in OSError, proxy tunnels, ...).
_TLS_MARKERS = (
    "schannel", "rc=35", "handshake", "ssl/tls", "tlsv1", "ssl error",
    "sslsyscall", "wrong version number", "record layer failure",
    "unexpected eof", "eof occurred in violation of protocol", "alert",
)
_DNS_MARKERS = ("getaddrinfo", "name or service not known", "nodename nor servname",
                "no such host", "domain name")
_RESET_MARKERS = ("connection reset", "connection aborted", "10054", "10053",
                  "wsaeconnreset", "broken pipe")
_REFUSED_MARKERS = ("connection refused", "10061", "wsaeconnrefused", "actively refused")


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """exc + its URLError reason + cause/context, depth-limited, no repeats."""
    chain: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending and len(chain) < 8:
        item = pending.pop(0)
        if item is None or not isinstance(item, BaseException):
            continue
        if any(item is seen for seen in chain):
            continue
        chain.append(item)
        pending.append(getattr(item, "reason", None))
        pending.append(item.__cause__)
        pending.append(item.__context__)
    return chain


def _chain_text(chain: list[BaseException]) -> str:
    return " ".join(
        f"{type(item).__name__.lower()} {str(item).lower()}" for item in chain
    )


def _classify_reason(exc: BaseException) -> str:
    """Classify a transport failure into a loggable, stable label."""
    chain = _exception_chain(exc)
    if any(isinstance(item, _TLS_TYPES) for item in chain):
        return "tls_error"
    if any(isinstance(item, socket.gaierror) for item in chain):
        return "dns_error"
    if any(isinstance(item, ConnectionRefusedError) for item in chain):
        return "connection_refused"
    if any(isinstance(item, (ConnectionResetError, ConnectionAbortedError)) for item in chain):
        return "connection_reset"
    if any(isinstance(item, (socket.timeout, TimeoutError)) for item in chain):
        return "timeout"

    text = _chain_text(chain)
    if any(marker in text for marker in _TLS_MARKERS):
        return "tls_error"
    if any(marker in text for marker in _DNS_MARKERS):
        return "dns_error"
    if any(marker in text for marker in _REFUSED_MARKERS):
        return "connection_refused"
    if any(marker in text for marker in _RESET_MARKERS):
        return "connection_reset"
    return "timeout" if ("timeout" in text or "timed out" in text) else "network_error"


def http_fetch(url: str, ua: str, timeout: int,
               proxy: str | None) -> tuple[int, str, dict[str, str], str]:
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers={"User-Agent": ua})
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or 0)
            headers = {k.lower(): v for k, v in response.headers.items()}
            raw = response.read()
        return status, raw.decode("utf-8", "replace"), headers, ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), "", {}, f"http_{int(exc.code)}"
    except urllib.error.URLError as exc:
        return 0, "", {}, _classify_reason(exc)
    except Exception as exc:  # pragma: no cover - defensive
        return 0, "", {}, _classify_reason(exc)




def _page_status_ok(status: int) -> bool:
    """Portal login walls (401/403) still count as reachable."""
    return (200 <= status <= 399) or status in (401, 403)


def probe_page(url: str, ua: str, timeout: int,
               proxy: str | None) -> tuple[str, int, int, str]:
    """Probe a public landing page via optional local proxy.

    Returns (reachability, http_status, delay_ms, class). class is safe to log.
    Empty url -> 未配置. Network failure or non-OK status -> 不可达.
    """
    if not (url or "").strip():
        return "未配置", 0, 0, "unconfigured"

    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": ua or convert_sub.DEFAULT_USER_AGENT}

    def _one(method: str) -> tuple[int, str]:
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with opener.open(request, timeout=timeout) as response:
                status = int(getattr(response, "status", 0) or 0)
                try:
                    response.read(64)
                except Exception:
                    pass
            return status, ""
        except urllib.error.HTTPError as exc:
            return int(exc.code), f"http_{int(exc.code)}"
        except urllib.error.URLError as exc:
            return 0, _classify_reason(exc)
        except Exception as exc:  # pragma: no cover - defensive
            return 0, _classify_reason(exc)

    started = time.monotonic()
    status, err = _one("HEAD")
    # Some portals reject HEAD; fall back to GET once.
    if status == 0 or (err and not _page_status_ok(status)):
        if err in NETWORK_CLASSES or status == 0 or status in (405, 501):
            status2, err2 = _one("GET")
            if status2 or not err2:
                status, err = status2, err2
    delay_ms = max(0, int((time.monotonic() - started) * 1000))

    if err in NETWORK_CLASSES and status == 0:
        return "不可达", 0, delay_ms, err
    if _page_status_ok(status):
        return "可达", status, delay_ms, "ok"
    if status:
        return "不可达", status, delay_ms, f"http_{status}"
    return "不可达", 0, delay_ms, err or "no_status"



def strip_url_fragment(url: str) -> str:
    """Delay probes should not send #fragment; keep scheme/host/path/query."""
    return urllib.parse.urldefrag((url or "").strip()).url


def list_live_leaf_names(api: str, token: str | None, log: "Logger") -> list[str]:
    """Read-only leaf proxy names from the live controller (no group switch)."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        request = urllib.request.Request(f"{api.rstrip('/')}/proxies", headers=headers)
        with urllib.request.urlopen(request, timeout=8) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:
        log.warn("page_probe_nodes controller_unreachable")
        return []
    skip_types = {"selector", "urltest", "fallback", "loadbalance", "relay", "compatible"}
    skip_names = {"DIRECT", "REJECT", "PASS", "GLOBAL", "COMPATIBLE"}
    names: list[str] = []
    for name, meta in (data.get("proxies") or {}).items():
        if not isinstance(name, str) or name in skip_names:
            continue
        ptype = str((meta or {}).get("type") or "").lower()
        if ptype in skip_types:
            continue
        names.append(name)
    names.sort()
    log.info(f"page_probe_nodes live_leafs={len(names)}")
    return names



def normalize_page_url(url: str) -> str:
    """Strip fragment; IDN-encode non-ASCII hosts (e.g. 咖啡云.net)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    raw = urllib.parse.urldefrag(raw).url
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    host = parts.hostname or ""
    if host and any(ord(ch) > 127 for ch in host):
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except Exception:
            ascii_host = host
        # Rebuild netloc preserving port/userinfo if any.
        port = parts.port
        netloc = ascii_host if port is None else f"{ascii_host}:{port}"
        raw = urllib.parse.urlunsplit(
            (parts.scheme, netloc, parts.path, parts.query, "")
        )
    return raw


def parse_page_urls(sources_env: dict[str, str], index: int) -> list[str]:
    """Unified multi-URL parse for SOURCE_PAGE_URL_N (comma/whitespace) + _N_1/_N_2/_N_3."""
    chunks: list[str] = []
    primary = (sources_env.get(f"SOURCE_PAGE_URL_{index}") or "").strip()
    if primary:
        chunks.append(primary)
    for suffix in (1, 2, 3):
        extra = (sources_env.get(f"SOURCE_PAGE_URL_{index}_{suffix}") or "").strip()
        if extra:
            chunks.append(extra)
    urls: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        # Split on comma or any whitespace; keep order.
        for part in re.split(r"[\s,]+", chunk):
            part = part.strip()
            if not part:
                continue
            normalized = normalize_page_url(part)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            urls.append(normalized)
    return urls


def node_region_bucket(name: str) -> str:
    """Coarse region for page-probe scatter (TW/US preferred over SG)."""
    if TW_PATTERN.search(name):
        return "TW"
    if US_PATTERN.search(name):
        return "US"
    if SG_PATTERN.search(name):
        return "SG"
    return "OTHER"




def interleave_by_region(names: list[str], prefer: tuple[str, ...] = ("TW", "US", "OTHER", "SG")) -> list[str]:
    """Round-robin across region buckets so SG does not burn consecutive slots."""
    buckets: dict[str, list[str]] = {key: [] for key in prefer}
    for name in names:
        buckets.setdefault(node_region_bucket(name), [])
        bucket = node_region_bucket(name)
        if bucket not in buckets:
            buckets[bucket] = []
        buckets[bucket].append(name)
    order = [key for key in prefer if buckets.get(key)]
    for key in buckets:
        if key not in order and buckets[key]:
            order.append(key)
    result: list[str] = []
    indexes = {key: 0 for key in order}
    while True:
        progressed = False
        for key in order:
            idx = indexes[key]
            series = buckets.get(key) or []
            if idx < len(series):
                result.append(series[idx])
                indexes[key] = idx + 1
                progressed = True
        if not progressed:
            break
    return result


def interleave_by_source(
    items: list[str] | list[tuple[str, str]],
    source_of: dict[str, str] | None = None,
) -> list[str]:
    """Round-robin across subscription sources so no source owns consecutive slots.

    Accepts either (name, source) pairs or bare names plus a source_of mapping.
    Bucket order follows first appearance, i.e. pool order (飞兔 → 星辰 → CoffeeCloud).
    """
    buckets: dict[str, list[str]] = {}
    for item in items:
        if isinstance(item, tuple):
            name, source = str(item[0]), str(item[1] or "")
        else:
            name = str(item)
            source = str((source_of or {}).get(name) or "")
        buckets.setdefault(source, []).append(name)
    if not buckets:
        return []
    result: list[str] = []
    indexes = {key: 0 for key in buckets}
    while True:
        progressed = False
        for key, series in buckets.items():
            idx = indexes[key]
            if idx < len(series):
                result.append(series[idx])
                indexes[key] = idx + 1
                progressed = True
        if not progressed:
            break
    return result


def rotate_each_source(
    names: list[str], source_of: dict[str, str] | None, offset: int
) -> list[str]:
    """Rotate each source bucket before interleaving so repeated runs do not starve tails."""
    if not names or not offset:
        return list(names)
    buckets: dict[str, list[str]] = {}
    for name in names:
        buckets.setdefault(str((source_of or {}).get(name) or ""), []).append(name)
    rotated: list[tuple[str, str]] = []
    for source, series in buckets.items():
        start = offset % len(series)
        rotated.extend((name, source) for name in series[start:] + series[:start])
    return interleave_by_source(rotated)


def order_names_for_ipinfo(
    names: list[str],
    delays: dict[str, int | None],
    source_of: dict[str, str] | None = None,
    rotation_offset: int = 0,
) -> list[str]:
    """Geo order: delay-alive leaves first, source-interleaved; then the dead ones."""
    alive = [name for name in names if (delays.get(name) or 0) > 0]
    alive_set = set(alive)
    dead = [name for name in names if name not in alive_set]
    alive = rotate_each_source(alive, source_of, rotation_offset)
    dead = rotate_each_source(dead, source_of, rotation_offset)
    return interleave_by_source(alive, source_of) + interleave_by_source(dead, source_of)


def pick_page_probe_candidates(
    result: "SourceResult",
    live_names: list[str],
    delays: dict[str, int | None],
    limit: int = 12,
    preferred_names: list[str] | None = None,
) -> list[str]:
    """Prefer AUTO-FOREIGN (caller-given) members, then this source's nodes, then live leafs.

    Region-interleaved so SINGAPORE does not burn consecutive early slots.
    """
    live_set = set(live_names)
    seen: set[str] = set()
    preferred: list[str] = []
    for name in preferred_names or []:
        if name in live_set and name not in seen:
            seen.add(name)
            preferred.append(name)
    # Put url-test/select "now" already first in preferred_names by caller.
    pref_alive = [n for n in preferred if delays.get(n)]
    pref_rest = [n for n in preferred if n not in set(pref_alive)]
    seed = interleave_by_region(pref_alive) + interleave_by_region(pref_rest)

    source_names = [
        node.get("name")
        for node in result.nodes
        if isinstance(node.get("name"), str) and node.get("name") in live_set
    ]
    ordered: list[str] = []
    for name in source_names:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    alive = [n for n in ordered if delays.get(n)]
    rest = [n for n in ordered if n not in set(alive)]
    seed = seed + interleave_by_region(alive) + interleave_by_region(rest)
    for name in seed:
        seen.add(name)
    extras = [n for n in live_names if n not in seen]
    extras = interleave_by_region(extras)
    # AUTO-FOREIGN "now" stays pinned first; preferred members next (region
    # interleaved), then source/live leafs (region interleaved).
    pinned = preferred[:1]
    pref_others = [n for n in seed if n in set(preferred) and n not in pinned]
    others = [n for n in seed + extras if n not in set(preferred)]
    candidates = pinned + interleave_by_region(pref_others) + interleave_by_region(others)
    return candidates[:limit]


def probe_page_via_nodes(
    api: str,
    token: str | None,
    url: str,
    candidates: list[str],
    timeout_ms: int,
    log: "Logger",
    budget_s: float = 50.0,
) -> tuple[bool, int, str | None, int]:
    """Try /proxies/{node}/delay for the page URL. Does not switch select groups.

    On failure, deprioritize the rest of that node's region so TW/US still get budget.
    Returns (ok, delay_ms, node_name_or_None, tried_count).
    """
    target = strip_url_fragment(url)
    if not target or not candidates:
        return False, 0, None, 0
    pending = list(candidates)
    tried = 0
    deadline = time.monotonic() + max(5.0, budget_s)
    while pending:
        if time.monotonic() >= deadline:
            log.info(f"page_probe_nodes budget_exhausted tried={tried}")
            break
        name = pending.pop(0)
        tried += 1
        delay = request_delay(api, name, target, timeout_ms, token)
        if delay and delay > 0:
            return True, int(delay), name, tried
        # Deprioritize remaining nodes in the same region bucket.
        failed_bucket = node_region_bucket(name)
        same: list[str] = []
        others: list[str] = []
        for item in pending:
            (same if node_region_bucket(item) == failed_bucket else others).append(item)
        pending = others + same
    return False, 0, None, tried


def _format_bytes(value: int) -> str:
    if value <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f}{unit}" if unit != "B" else f"{value}B"
        value /= 1024.0
    return ""


def parse_userinfo(headers: dict[str, str]) -> tuple[str, str]:
    raw = headers.get("subscription-userinfo") or headers.get("subscription-user-info") or ""
    if not raw:
        return "", ""
    values: dict[str, str] = {}
    for part in raw.split(";"):
        key, _, value = part.partition("=")
        values[key.strip().lower()] = value.strip()
    traffic = ""
    try:
        total = int(float(values.get("total", "0") or 0))
        upload = int(float(values.get("upload", "0") or 0))
        download = int(float(values.get("download", "0") or 0))
        if total > 0:
            used = min(upload + download, total)
            traffic = f"剩余 {_format_bytes(total - used)} / 共 {_format_bytes(total)}"
    except (TypeError, ValueError):
        traffic = ""
    expire = ""
    try:
        stamp = int(float(values.get("expire", "0") or 0))
        if stamp > 0:
            expire = dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        expire = ""
    return traffic, expire


def _is_retryable(status: int, err: str) -> bool:
    """Transient enough to spend another attempt: transport errors, 429, 5xx."""
    if not err:
        return False
    if err.startswith("http_"):
        return status in FETCH_RETRYABLE_HTTP
    return err in NETWORK_CLASSES


def _fetch_via_path(index: int, url: str, ua: str, timeout: int,
                    proxy: str | None, path_name: str, log: Logger,
                    attempts: int = FETCH_MAX_ATTEMPTS,
                    backoff_base: float = FETCH_BACKOFF_BASE_S,
                    backoff_factor: float = FETCH_BACKOFF_FACTOR):
    """One fetch path, up to `attempts` tries with exponential backoff.

    Returns (status, text, headers, err) for the last attempt; a success returns
    immediately, so a healthy path never burns all its attempts.
    """
    status, text, headers, err = 0, "", {}, "network_error"
    for attempt in range(1, attempts + 1):
        status, text, headers, err = http_fetch(url, ua, timeout, proxy)
        log.info(f"source#{index} attempt={attempt} path={path_name} class={err or 'ok'} status={status}")
        if not err:
            return status, text, headers, ""
        if not _is_retryable(status, err) or attempt >= attempts:
            break
        delay = backoff_base * (backoff_factor ** (attempt - 1))
        log.info(f"source#{index} backoff={int(delay)}s path={path_name} class={err}")
        time.sleep(delay)
    return status, text, headers, err


def collect_source(index: int, url: str, ua: str, timeout: int,
                   fallback_proxy: str | None, log: Logger,
                   attempts: int = FETCH_MAX_ATTEMPTS,
                   backoff_base: float = FETCH_BACKOFF_BASE_S) -> SourceResult:
    result = SourceResult(index, SOURCE_NAMES.get(index, f"源{index}"))
    if not url:
        result.error = "url_missing"
        log.warn(f"source#{index} url_missing")
        return result

    # Direct first; the proxy path only runs once direct is exhausted or final.
    status, text, headers, err = _fetch_via_path(
        index, url, ua, timeout, None, "direct", log, attempts, backoff_base
    )
    if err and fallback_proxy:
        log.info(f"source#{index} direct exhausted class={err}; retry via local proxy")
        status2, text2, headers2, err2 = _fetch_via_path(
            index, url, ua, timeout, fallback_proxy, "proxy", log, attempts, backoff_base
        )
        if not err2:
            status, text, headers, err = status2, text2, headers2, ""
        else:
            err = err2 if not status else err
    result.http_status = status
    result.traffic, result.expire = parse_userinfo(headers)

    if err:
        result.error = err
        log.warn(f"source#{index} fetch failed status={status} class={err}")
        return result
    if not text.strip():
        result.error = "empty_body"
        log.warn(f"source#{index} empty body status={status}")
        return result

    try:
        nodes, stats = convert_sub.convert_content(
            text, warn=lambda message: log.info(f"source#{index} convert: {message}")
        )
    except convert_sub.ConvertError as exc:
        result.error = f"parse_error(code={exc.exit_code})"
        log.warn(f"source#{index} parse failed class=parse_error")
        return result
    except Exception as exc:  # pragma: no cover - defensive
        result.error = f"parse_error({type(exc).__name__.lower()})"
        log.warn(f"source#{index} parse failed class=parse_error")
        return result

    result.nodes = nodes
    if nodes:
        result.result = "成功"
        log.info(
            f"source#{index} parsed status={status} nodes={len(nodes)} "
            f"format={stats.input_format} skipped={stats.input_nodes - stats.output_nodes}"
        )
    else:
        result.error = "no_nodes"
        log.warn(f"source#{index} produced no nodes status={status}")
    return result


def load_cache_nodes(paths: list[str], log: Logger) -> list[dict]:
    """Load proxy nodes from yaml/txt cache files via convert_sub when possible."""
    nodes: list[dict] = []
    for raw in paths:
        path = Path(raw)
        if not path.exists():
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        valid: list[dict] = []
        try:
            converted, stats = convert_sub.convert_content(content, warn=lambda _m: None)
            proxies = converted if isinstance(converted, list) else None
            if isinstance(proxies, list):
                valid = [p for p in proxies if isinstance(p, dict) and p.get("name") and p.get("type")]
                if valid:
                    log.info(
                        f"cache used path_suffix={path.suffix} nodes={len(valid)} "
                        f"format={getattr(stats, 'input_format', 'unknown')}"
                    )
        except Exception:
            valid = []
        if not valid:
            try:
                data = yaml.safe_load(content) if yaml is not None else None
            except Exception:
                log.warn("cache parse failed class=parse_error")
                continue
            proxies = (data or {}).get("proxies") if isinstance(data, dict) else None
            if isinstance(proxies, list):
                valid = [p for p in proxies if isinstance(p, dict) and p.get("name") and p.get("type")]
                if valid:
                    log.info(f"cache used path_suffix={path.suffix} nodes={len(valid)} format=yaml")
        if valid:
            nodes = valid
            break
    return nodes


def cache_file_time(paths: list[str]) -> str:
    """Return the first available cache mtime without exposing its path/content."""
    for raw in paths:
        path = Path(raw)
        try:
            if path.exists():
                stamp = dt.datetime.fromtimestamp(path.stat().st_mtime)
                return stamp.strftime("%Y-%m-%d %H:%M:%S")
        except OSError:
            continue
    return "未知"


def source_cache_path(index: int, cache_dir: str | None = None) -> Path:
    return Path(cache_dir or DEFAULT_PROVIDER_DIR) / f"source{index}-cache.yaml"


def _guard_tokens_for(url: str) -> tuple[str, ...]:
    """Materials that must never appear inside a cache file (URL + token values)."""
    tokens = [url] if url else []
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url or "").query)
    for key, values in query.items():
        if any(marker in key.lower() for marker in ("token", "key", "secret", "auth", "pass")):
            tokens.extend(value for value in values if len(value) >= 6)
    return tuple(dict.fromkeys(token for token in tokens if token))


def _cache_proxy_fields(node: dict, guard_tokens: tuple[str, ...] = ()) -> dict:
    """Project a parsed node onto cache-safe fields; secrets never get through."""
    safe: dict[str, Any] = {}
    for key, value in node.items():
        if key not in CACHE_PROXY_FIELDS or value is None:
            continue
        if guard_tokens and any(token and token in str(value) for token in guard_tokens):
            continue
        safe[key] = value
    return safe


def write_source_cache(index: int, nodes: list[dict], log: Logger,
                       cache_dir: str | None = None,
                       guard_tokens: tuple[str, ...] = ()) -> Path | None:
    """Persist last-known-good nodes so a later fetch failure can fall back."""
    if yaml is None:
        log.warn(f"source#{index} cache write skipped reason=yaml_missing")
        return None
    payload = []
    for node in nodes:
        fields = _cache_proxy_fields(node, guard_tokens)
        if fields.get("name") and fields.get("type"):
            payload.append(fields)
    if not payload:
        log.warn(f"source#{index} cache write skipped reason=no_valid_nodes")
        return None
    path = source_cache_path(index, cache_dir)
    document = yaml.safe_dump({"proxies": payload}, allow_unicode=True, sort_keys=False)
    for token in guard_tokens:
        if token and token in document:
            # Defensive: a node field carries the subscription URL/token itself.
            log.warn(f"source#{index} cache write aborted reason=secret_in_node")
            return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(document, encoding="utf-8")
        temporary.replace(path)
    except (OSError, ValueError):
        log.warn(f"source#{index} cache write failed class=io_error")
        return None
    log.info(f"source#{index} cache written nodes={len(payload)} file={path.name}")
    return path


def apply_source_cache(result: SourceResult, paths: list[str], log: Logger) -> bool:
    """Fall back to a cached node list, keeping the original error visible."""
    cached = load_cache_nodes(paths, log)
    if not cached:
        return False
    result.nodes = cached
    result.result = "缓存"
    result.error = (
        f"{result.error or 'fetch_failed'}; using cache; "
        f"缓存文件时间={cache_file_time(paths)}"
    )
    log.info(f"source#{result.index} cache_fallback nodes={len(cached)} class=cache_used")
    return True


#: 西瓜加速 has no subscription URL.  Its live node list is the provider
#: pipeline's master table (app extraction -> node_provider collect), so 表2
#: 可测速节点 is the node database on every host; the local cache is only the
#: last resort when that table cannot be read.
PIPELINE_NODES_TABLE_NAME = "节点测速总表"
PIPELINE_SOURCE1_NAME = "飞兔"
PIPELINE_SOURCE4_NAME = "西瓜加速"


def _record_text(value: Any) -> str:
    if isinstance(value, list):
        return "".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item)
            for item in value
        ).strip()
    return str(value).strip() if value is not None else ""


def load_pipeline_source_nodes(client, log: Logger,
                               source_name: str = PIPELINE_SOURCE4_NAME,
                               table_name: str = PIPELINE_NODES_TABLE_NAME) -> list[dict]:
    """Read one source's live node list from 「节点测速总表」 (read-only).

    Rows are filtered by 来源, de-duplicated by 节点名 (the pipeline table may
    still hold legacy copies) and projected onto their 节点配置JSON.  Any
    failure degrades to an empty list so the caller can fall back to the
    last-known-good cache; it never raises and never fails the round.
    """
    try:
        tables = {t.get("name"): t.get("table_id") for t in client.list_tables()}
        table_id = tables.get(table_name)
        if not table_id:
            log.warn(f"pipeline table missing name={table_name}")
            return []
        rows = client.list_records(table_id)
    except Exception as exc:
        log.warn(f"pipeline table read failed class={type(exc).__name__.lower()}")
        return []
    nodes: list[dict] = []
    seen: set[str] = set()
    skipped = 0
    for row in rows:
        fields = row.get("fields") if isinstance(row, dict) else None
        if not isinstance(fields, dict):
            skipped += 1
            continue
        if _record_text(fields.get("来源")) != source_name:
            continue
        raw = fields.get("节点配置JSON")
        try:
            config = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            skipped += 1
            continue
        if not isinstance(config, dict) or not config.get("type"):
            skipped += 1
            continue
        name = _record_text(fields.get("节点名")) or str(config.get("name") or "").strip()
        if not name or name in seen:
            skipped += 1
            continue
        seen.add(name)
        nodes.append({**config, "name": name})
    log.info(f"pipeline source_nodes source={source_name} nodes={len(nodes)} "
             f"skipped={skipped} table={table_name}")
    return nodes


# Info/plan rows shipped as "nodes" by some subscriptions (traffic quota, expiry,
# official-site links…). They are never real proxies, so they must not enter the
# geo probe pool nor the speedtest-eligible node table.
META_INFO_PATTERNS: tuple[str, ...] = (
    "流量", "剩余", "到期", "官网", "重置", "用量", "使用量", "余额",
    "公告", "通知", "查询", "续费", "购买", "注册", "域名", "已用完",
    "防丢失", "网不通", "招募",
    "traffic", "expire", "expiry", "reset", "official", "quota", "usage",
    "renew", "register", "purchase", "announce", "notice", "website",
    "homepage", "token",
)


def is_meta_info_name(name: str) -> bool:
    lowered = str(name or "").lower()
    if not lowered:
        return False
    return any(pattern in lowered for pattern in META_INFO_PATTERNS)


def build_pool(
    results: list[SourceResult],
    log: "Logger | None" = None,
) -> list[tuple[dict, str]]:
    pool: list[tuple[dict, str]] = []
    seen_keys: set[tuple] = set()
    used_names: set[str] = set()
    meta_skipped = 0
    for result in results:
        for node in result.nodes:
            if is_meta_info_name(node.get("name") or ""):
                meta_skipped += 1
                continue
            key = (node.get("type"), node.get("server"), node.get("port"))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            name = str(node.get("name") or f"{result.name}-{len(pool) + 1}")
            candidate, suffix = name, 2
            while candidate in used_names:
                candidate = f"{name} [{suffix}]"
                suffix += 1
            used_names.add(candidate)
            pool.append(({**node, "name": candidate}, result.name))
    if log is not None and meta_skipped:
        log.info(f"pool meta_skipped count={meta_skipped}")
    return pool


# ---------------------------------------------------------------------------
# Speed test (Grok trace) via mihomo controller
# ---------------------------------------------------------------------------

def _port_free(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_ports(mixed_port: int, controller_port: int) -> tuple[int, int]:
    for offset in range(0, 60, 2):
        mixed, controller = mixed_port + offset, controller_port + offset
        if _port_free(mixed) and _port_free(controller):
            return mixed, controller
    raise SyncError("no_free_port")


# Per-node geo via isolated mixed-port (mode=rule + TEST select). Never use live :7890.
IPINFO_TIMEOUT_S = 5.0
IPINFO_TOTAL_BUDGET_S = 600.0  # 10 minutes hard cap for the region pass
IPINFO_DEAD_TIMEOUT_S = 2.0    # short per-probe cap for delay-dead leaves
IPINFO_DEAD_BUDGET_RATIO = 0.2  # dead probes may burn ≤20% of the geo budget
GEO_ENDPOINTS = (
    "https://api.ip.sb/geoip",
    "https://ipapi.co/json/",
    "https://ipinfo.io/json",
)


def select_proxy(api: str, group: str, name: str, token: str | None = None) -> bool:
    """PUT /proxies/{group} {"name": ...}. Isolated TEST only — never GPT/MUSE/US-FAST."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps({"name": name}).encode("utf-8")
    req = urllib.request.Request(
        f"{api}/proxies/{urllib.parse.quote(group, safe='')}",
        data=body,
        headers=headers,
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
        return True
    except Exception:
        return False


def _mixed_opener(mixed_port: int) -> urllib.request.OpenerDirector:
    """Force HTTP(S) through isolated mixed-port; ignore process HTTP(S)_PROXY env (:7890)."""
    proxy = f"http://127.0.0.1:{mixed_port}"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
    )


@contextlib.contextmanager
def _force_proxy_env():
    """urllib ProxyHandler still honors NO_PROXY/no_proxy (*=bypass). Clear while forcing mixed-port."""
    keys = (
        "NO_PROXY", "no_proxy",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "all_proxy",
    )
    saved = {k: os.environ.pop(k, None) for k in keys}
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _geo_key(value: str) -> str:
    """Normalize a geo label for case-insensitive dict lookup."""
    return re.sub(r"[\s_]+", " ", (value or "").strip().lower())


def to_zh_geo_part(kind: str, value: str) -> str:
    """Map one geo part to Chinese; unknown values keep their original spelling."""
    text = (value or "").strip()
    if not text:
        return ""
    if kind == "country":
        zh = COUNTRY_ZH.get(text.upper())
        if zh:
            return zh
        return COUNTRY_NAME_ZH.get(_geo_key(text), text)
    return REGION_CITY_ZH.get(_geo_key(text), text)


def format_geo_payload(payload: dict) -> str:
    """Normalize api.ip.sb / ipapi.co / ipinfo.io JSON to 中文 国家/地区/城市."""
    country = str(
        payload.get("country_code")
        or payload.get("countryCode")
        or payload.get("country")
        or ""
    ).strip()
    if len(country) > 3 and _geo_key(country) not in COUNTRY_NAME_ZH:
        country = str(
            payload.get("country_code") or payload.get("countryCode") or country[:2]
        ).strip()
    region = str(
        payload.get("region")
        or payload.get("region_name")
        or payload.get("regionName")
        or ""
    ).strip()
    city = str(payload.get("city") or "").strip()
    parts: list[str] = []
    for part in (
        to_zh_geo_part("country", country),
        to_zh_geo_part("region", region),
        to_zh_geo_part("city", city),
    ):
        # Collapse repeats: HK/SG payloads often echo the country in region+city.
        if part and part not in parts:
            parts.append(part)
    return "/".join(parts) if parts else ""


def format_cf_trace(text: str) -> str:
    """Parse cloudflare cdn-cgi/trace (loc=CC, ip=...); loc mapped to 中文 country."""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            fields[key.strip()] = val.strip()
    loc = to_zh_geo_part("country", fields.get("loc") or "")
    ip = fields.get("ip") or ""
    if loc and ip:
        return f"{loc}/{ip}"
    return loc or ip or ""


def fetch_geo_via_mixed(mixed_port: int, timeout_s: float = IPINFO_TIMEOUT_S) -> str:
    """GET geo JSON/trace through isolated mixed-port for the currently selected leaf."""
    opener = _mixed_opener(mixed_port)
    headers = {"User-Agent": "mihomo-feishu-sync/geo", "Accept": "application/json"}
    with _force_proxy_env():
        for url in GEO_ENDPOINTS:
            try:
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=timeout_s) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    text = format_geo_payload(payload)
                    if text:
                        return text
            except Exception:
                continue
        try:
            req = urllib.request.Request(
                "https://cloudflare.com/cdn-cgi/trace",
                headers={"User-Agent": "mihomo-feishu-sync/geo"},
            )
            with opener.open(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", "replace")
            text = format_cf_trace(raw)
            if text:
                return text
        except Exception:
            pass
    return "未知"


def probe_direct_geo(timeout_s: float = IPINFO_TIMEOUT_S) -> str:
    """Best-effort geo of THIS host without any proxy (fingerprint for bind-fail detection)."""
    headers = {"User-Agent": "mihomo-feishu-sync/geo-direct", "Accept": "application/json"}
    # Must NOT use mixed opener — intentional direct path.
    for url in GEO_ENDPOINTS:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(payload, dict):
                text = format_geo_payload(payload)
                if text:
                    return text
        except Exception:
            continue
    return ""


def validate_region_diversity(
    regions: dict[str, str],
    names: list[str],
    log: "Logger",
    direct_geo: str = "",
) -> dict[str, str]:
    """Blank to 未知 when bind failed: all identical, or matches host DIRECT egress."""
    # Strip any leaf that merely echoed the machine's own egress.
    if direct_geo:
        stripped = 0
        for name in list(regions):
            if regions.get(name) == direct_geo:
                regions[name] = "未知"
                stripped += 1
        if stripped:
            log.warn(
                f"ipinfo direct_egress_stripped count={stripped} direct={direct_geo} "
                f"— those leaves matched host WAN, not proxy"
            )
    real = [regions.get(n) or "未知" for n in names]
    real = [v for v in real if v and v != "未知"]
    if len(real) < 2:
        if real and direct_geo and real[0] == direct_geo:
            log.error(
                f"ipinfo diversity_fail direct_only={direct_geo} — blanking to 未知"
            )
            return {name: "未知" for name in names}
        return regions
    unique = set(real)
    if len(unique) == 1:
        only = next(iter(unique))
        log.error(
            f"ipinfo diversity_fail identical={only} count={len(real)} "
            f"— egress not per-leaf; blanking to 未知"
        )
        return {name: "未知" for name in names}
    log.info(f"ipinfo diversity_ok unique={len(unique)} sample={sorted(unique)[:6]}")
    return regions


def _count_by_source(names: list[str], source_of: dict[str, str] | None) -> str:
    """Render `飞兔=1 星辰=2 CoffeeCloud=21` in first-appearance order."""
    counts: dict[str, int] = {}
    for name in names:
        source = (source_of or {}).get(name) or "unknown"
        counts[source] = counts.get(source, 0) + 1
    return " ".join(f"{source}={count}" for source, count in counts.items())


def _probe_region_once(
    api: str,
    mixed_port: int,
    name: str,
    timeout_s: float,
    log: "Logger",
) -> str:
    """Select leaf on TEST, verify `now`, fetch geo via mixed port. 未知 on any failure."""
    if not select_proxy(api, "TEST", name):
        return "未知"
    try:
        with urllib.request.urlopen(
            f"{api}/proxies/{urllib.parse.quote('TEST', safe='')}", timeout=3
        ) as resp:
            now = json.loads(resp.read().decode("utf-8", "replace")).get("now")
        if now != name:
            log.warn(f"ipinfo select_mismatch want={name} now={now}")
            return "未知"
    except Exception:
        return "未知"
    return fetch_geo_via_mixed(mixed_port, timeout_s=timeout_s)


def lookup_regions_isolated(
    api: str,
    mixed_port: int,
    names: list[str],
    log: "Logger",
    timeout_s: float = IPINFO_TIMEOUT_S,
    budget_s: float = IPINFO_TOTAL_BUDGET_S,
    source_of: dict[str, str] | None = None,
    skip_dead: bool = False,
    delays: dict[str, int | None] | None = None,
    dead_timeout_s: float = IPINFO_DEAD_TIMEOUT_S,
    dead_budget_ratio: float = IPINFO_DEAD_BUDGET_RATIO,
    dead_max_probes: int = 0,
) -> dict[str, str]:
    """Sequential: PUT TEST to leaf (mode=rule) -> geo via that mixed-port. No live switches.

    `names` is expected pre-ordered (delay-alive first, source-interleaved).
    skip_dead marks delay-failed leaves 未知 without spending geo budget; it is
    off by default because a Grok delay failure is not a geo failure.
    Dead leaves (delay<=0, when delays are known) get a short per-probe timeout and
    a sub-budget (dead_budget_ratio of budget_s, optional max attempts); over-budget
    dead leaves are marked 未知 with a `dead_budget` log. After pass1, alive leaves
    still 未知 are re-probed while wall-clock budget remains (pass2).
    """
    regions: dict[str, str] = {}
    started = time.monotonic()
    ok = 0
    source_of = source_of or {}
    source_order: list[str] = []
    for name in names:
        source = source_of.get(name) or "unknown"
        if source not in source_order:
            source_order.append(source)
    tried_by_source = {source: 0 for source in source_order}
    ok_by_source = {source: 0 for source in source_order}
    total_by_source = {source: 0 for source in source_order}
    skipped_by_source = {source: 0 for source in source_order}
    remain_by_source = {source: 0 for source in source_order}
    for name in names:
        source = source_of.get(name) or "unknown"
        total_by_source[source] = total_by_source.get(source, 0) + 1
    skipped = 0
    remain_count = 0
    if skip_dead and delays is not None:
        for name in names:
            if (delays.get(name) or 0) <= 0:
                regions[name] = "未知"
                skipped += 1
                source = source_of.get(name) or "unknown"
                skipped_by_source[source] = skipped_by_source.get(source, 0) + 1
        pending = [name for name in names if name not in regions]
        if skipped:
            log.info(f"ipinfo skip_dead count={skipped} pending={len(pending)}")
    else:
        pending = list(names)
    dead_cap = max(0.0, budget_s * dead_budget_ratio)
    dead_spent = 0.0
    dead_probed = 0
    dead_skipped = 0
    direct_geo = probe_direct_geo(timeout_s=timeout_s)
    if direct_geo:
        log.info(f"ipinfo direct_fingerprint={direct_geo}")
    else:
        log.warn("ipinfo direct_fingerprint unavailable")
    for index, name in enumerate(pending, 1):
        if time.monotonic() - started > budget_s:
            remain = pending[index - 1 :]
            remain_count = len(remain)
            for rest in remain:
                source = source_of.get(rest) or "unknown"
                remain_by_source[source] = remain_by_source.get(source, 0) + 1
            log.warn(
                f"ipinfo budget_exhausted attempted={index - 1} ok={ok} remain={len(remain)}"
            )
            log.warn(f"ipinfo remain_by_source {_count_by_source(remain, source_of)}")
            for rest in remain:
                regions.setdefault(rest, "未知")
            break
        is_dead = delays is not None and (delays.get(name) or 0) <= 0
        if is_dead and (
            dead_spent >= dead_cap
            or (dead_max_probes > 0 and dead_probed >= dead_max_probes)
        ):
            regions[name] = "未知"
            dead_skipped += 1
            continue
        source = source_of.get(name) or "unknown"
        tried_by_source[source] = tried_by_source.get(source, 0) + 1
        if is_dead:
            probe_started = time.monotonic()
        value = _probe_region_once(
            api, mixed_port, name, dead_timeout_s if is_dead else timeout_s, log
        )
        if is_dead:
            dead_spent += time.monotonic() - probe_started
            dead_probed += 1
        regions[name] = value
        if value and value != "未知":
            ok += 1
            ok_by_source[source] = ok_by_source.get(source, 0) + 1
        if index % 20 == 0 or index == len(pending):
            log.info(f"ipinfo progress={index}/{len(pending)} ok={ok}")
    # Pass2: alive leaves still unknown after pass1 get one more attempt, only
    # while the overall wall-clock budget remains. Dead leaves are excluded.
    pass2_tried = 0
    pass2_ok = 0
    targets: list[str] = []
    if delays is not None:
        targets = [
            name for name in pending
            if (delays.get(name) or 0) > 0
            and (regions.get(name) or "").strip() in ("", "未知")
        ]
    if targets:
        targets = interleave_by_source(targets, source_of)
        left = budget_s - (time.monotonic() - started)
        for name in targets:
            if time.monotonic() - started > budget_s:
                break
            pass2_tried += 1
            value = _probe_region_once(api, mixed_port, name, timeout_s, log)
            if value and value != "未知":
                regions[name] = value
                ok += 1
                source = source_of.get(name) or "unknown"
                ok_by_source[source] = ok_by_source.get(source, 0) + 1
                pass2_ok += 1
        log.info(
            f"ipinfo pass2 targets={len(targets)} tried={pass2_tried} ok={pass2_ok} "
            f"budget_left={left:.1f}s"
        )
    else:
        log.info("ipinfo pass2 targets=0 tried=0 ok=0 budget_left=0.0s")
    if delays is not None:
        log.info(
            f"ipinfo dead_budget probed={dead_probed} skipped={dead_skipped} "
            f"spent={dead_spent:.1f}s cap={dead_cap:.1f}s max_probes={dead_max_probes}"
        )
    regions = validate_region_diversity(regions, names, log, direct_geo=direct_geo)
    # final_unknown counts what the caller will actually write, i.e. after the
    # diversity gate may have blanked the whole table.
    final_unknown = {source: 0 for source in source_order}
    for name in names:
        source = source_of.get(name) or "unknown"
        if (regions.get(name) or "未知") == "未知":
            final_unknown[source] = final_unknown.get(source, 0) + 1
    for source in source_order:
        tried = tried_by_source.get(source, 0)
        source_ok = ok_by_source.get(source, 0)
        log.info(
            f"ipinfo by_source source={source} "
            f"total={total_by_source.get(source, 0)} tried={tried} ok={source_ok} "
            f"failed_after_try={tried - source_ok} "
            f"skipped_dead={skipped_by_source.get(source, 0)} "
            f"remain_budget={remain_by_source.get(source, 0)} "
            f"final_unknown={final_unknown.get(source, 0)}"
        )
    log.info(
        f"ipinfo done planned={len(names)} attempted={sum(tried_by_source.values())} "
        f"ok={ok} skipped={skipped} remain={remain_count} "
        f"pass2_tried={pass2_tried} pass2_ok={pass2_ok} dead_skipped={dead_skipped}"
    )
    return regions



def request_delay(api: str, name: str, target: str, timeout_ms: int,
                  token: str | None = None,
                  expected: str | None = None) -> int | None:
    query_values = {"url": target, "timeout": str(timeout_ms)}
    if expected:
        query_values["expected"] = expected
    query = urllib.parse.urlencode(query_values)
    endpoint = f"{api}/proxies/{urllib.parse.quote(name, safe='')}/delay?{query}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(endpoint, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=(timeout_ms / 1000) + 5) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        value = int(payload.get("delay") or 0)
        return value if value > 0 else None
    except Exception:
        return None


def combine_reachable_delays(
    names: list[str], *delay_sets: dict[str, int | None]
) -> dict[str, int | None]:
    """Use any successful target to prioritize geo, without changing Grok alive counts."""
    combined: dict[str, int | None] = {}
    for name in names:
        values = [int(delays.get(name) or 0) for delays in delay_sets]
        best = max(values, default=0)
        combined[name] = best if best > 0 else None
    return combined


def test_delay_targets(
    api: str,
    names: list[str],
    targets: dict[str, str],
    timeout_ms: int,
    workers: int,
    log: Logger,
    budget_s: float = SPEEDTEST_TOTAL_BUDGET_S,
    token: str | None = None,
) -> dict[str, dict[str, int | None]]:
    """Probe all node/target pairs with <=4 workers and a bounded wall-clock budget."""
    safe_workers = max(1, min(int(workers), SPEEDTEST_MAX_WORKERS))
    if safe_workers != workers:
        log.info(f"speedtest workers_clamped requested={workers} effective={safe_workers}")
    results = {label: {name: None for name in names} for label in targets}
    if not names or not targets or budget_s <= 0:
        return results
    tasks = [(name, label, target) for name in names for label, target in targets.items()]
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=safe_workers)
    futures = {
        executor.submit(
            request_delay, api, name, target, timeout_ms, token,
            "200-299/421" if label == "openai" else None,
        ): (name, label)
        for name, label, target in tasks
    }
    # Leave enough time for at most one in-flight request wave to finish cleanly.
    reserve_s = (max(1, timeout_ms) / 1000.0) + 6.0
    wait_s = max(0.0, budget_s - reserve_s)
    done, pending = concurrent.futures.wait(futures, timeout=wait_s)
    for future in done:
        name, label = futures[future]
        try:
            results[label][name] = future.result()
        except Exception:
            results[label][name] = None
    for future in pending:
        future.cancel()
    executor.shutdown(wait=True, cancel_futures=True)
    completed_by_label = {label: 0 for label in targets}
    for future in done:
        completed_by_label[futures[future][1]] += 1
    for label, values in results.items():
        ok = sum(1 for value in values.values() if value)
        log.info(
            f"speedtest target={label} tested={completed_by_label[label]} "
            f"ok={ok} pending={len(pending)}"
        )
    if pending:
        log.warn(f"speedtest budget_exhausted pending={len(pending)} budget_s={budget_s:.1f}")
    return results


class _QuotedString(str):
    """str subclass whose YAML dump always carries explicit double quotes."""


# Strings like reality-opts short-id "12e45678" round-trip as plain scalars in
# PyYAML but get re-parsed as numbers by mihomo's YAML reader, breaking the
# node. Anything a YAML consumer could resolve to non-str must be dumped quoted.
_NUMERIC_LIKE_STR = re.compile(
    r"^(?:[-+]?(?:\d[\d_]*(?:\.[\d_]*)?|\.[\d_]+)(?:[eE][-+]?\d+)?"
    r"|0[xXbBoO][0-9a-fA-F_]+)$"
)


def _quote_numeric_like(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _quote_numeric_like(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_quote_numeric_like(v) for v in value]
    if isinstance(value, str) and not isinstance(value, _QuotedString) \
            and _NUMERIC_LIKE_STR.match(value):
        return _QuotedString(value)
    return value


if yaml is not None:
    yaml.add_representer(
        _QuotedString,
        lambda dumper, data: dumper.represent_scalar(
            "tag:yaml.org,2002:str", str(data), style='"'
        ),
        Dumper=yaml.SafeDumper,
    )


def probe_bind_interface() -> str:
    """Interface to bind the isolated probe core to, or "" for default.

    Same contract as node_ops/probe.py NODE_OPS_INTERFACE_NAME: on a host
    whose own mihomo TUN captures all traffic, an unbound isolated core is
    fake-ip'd and double-proxied through whatever node the host core
    selected - when that node degrades every measurement fails (observed
    2026-11-21 22:00+: chain A all -1 while the bound chain B measured
    alive=68 one hour earlier).  Set = bind sockets to the physical
    interface and use mainland-reachable DNS resolvers.
    """
    return os.environ.get("NODE_OPS_INTERFACE_NAME", "").strip()


def test_isolated(core: str, names: list[str], proxies: list[dict], mixed_port: int,
                  controller_port: int, target: str, timeout_ms: int, workers: int,
                  log: Logger, source_of: dict[str, str] | None = None,
                  ipinfo_skip_dead: bool = False,
                  ipinfo_budget_s: float = IPINFO_TOTAL_BUDGET_S,
                  ipinfo_dead_max: int = 0,
                  include_reachability: bool = False,
                  total_budget_s: float = SPEEDTEST_TOTAL_BUDGET_S,
                  on_delays=None):
    if not Path(core).exists():
        raise SyncError("core_missing")
    mixed, controller = pick_ports(mixed_port, controller_port)
    runtime = Path(tempfile.mkdtemp(prefix="mihomo-feishu-"))
    write_temp_dir_owner(runtime, log)
    api = f"http://127.0.0.1:{controller}"
    # mode=rule required: global ignores MATCH,TEST; mixed would follow GLOBAL.
    config = {
        "mixed-port": mixed,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "warning",
        "ipv6": False,
        "external-controller": f"127.0.0.1:{controller}",
        "dns": {"enable": True, "enhanced-mode": "redir-host",
                "nameserver": (["223.5.5.5", "119.29.29.29"]
                               if probe_bind_interface() else ["8.8.8.8", "1.1.1.1"])},
        "tun": {"enable": False},
        "proxies": _quote_numeric_like(proxies),
        "proxy-groups": [{"name": "TEST", "type": "select", "proxies": names}],
        "rules": ["MATCH,TEST"],
    }
    config_path = runtime / "config.yaml"
    bind = probe_bind_interface()
    if bind:
        config["interface-name"] = bind
        config_path.write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    else:
        config_path.write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = subprocess.Popen(
            [core, "-d", str(runtime), "-f", str(config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError:
        shutil.rmtree(runtime, ignore_errors=True)
        raise
    try:
        deadline = time.monotonic() + 20
        ready = False
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise SyncError("core_exited")
            try:
                with urllib.request.urlopen(f"{api}/version", timeout=1):
                    ready = True
                    break
            except Exception:
                time.sleep(0.3)
        if not ready:
            raise SyncError("core_not_ready")
        rotation = int(time.time() // (30 * 60))
        fair_names = rotate_each_source(names, source_of, rotation)
        target_results = test_delay_targets(
            api,
            fair_names,
            {"grok": target, "chatgpt": CHATGPT_TARGET, "openai": OPENAI_TARGET},
            timeout_ms,
            workers,
            log,
            budget_s=total_budget_s,
        )
        delays = target_results["grok"]
        chatgpt_delays = target_results["chatgpt"]
        openai_delays = target_results["openai"]
        if on_delays is not None:
            on_delays(delays)
        # Separate pass: egress IP geo via ipinfo through each node (not Grok delay).
        geo_delays = combine_reachable_delays(
            names, delays, chatgpt_delays, openai_delays
        )
        ordered = order_names_for_ipinfo(
            names, geo_delays, source_of, rotation_offset=rotation
        )
        alive = [name for name in names if (geo_delays.get(name) or 0) > 0]
        sample = " ".join(
            f"{name}({(source_of or {}).get(name) or '?'})" for name in ordered[:12]
        )
        log.info(f"ipinfo plan alive={len(alive)} dead={len(names) - len(alive)}")
        log.info(f"ipinfo order_sample {sample}")
        log.info(
            f"ipinfo enter nodes={len(names)} timeout_s={IPINFO_TIMEOUT_S} "
            f"skip_dead={ipinfo_skip_dead} budget_s={ipinfo_budget_s} "
            f"dead_max={ipinfo_dead_max}"
        )
        # The <=10 minute cap above governs the three delay targets.  Geo has
        # its own existing budget so a slow target pass cannot starve ipinfo.
        if ipinfo_budget_s > 0:
            regions = lookup_regions_isolated(
                api, mixed, ordered, log,
                source_of=source_of, skip_dead=ipinfo_skip_dead, delays=geo_delays,
                budget_s=ipinfo_budget_s, dead_max_probes=ipinfo_dead_max,
            )
        else:
            regions = {name: "未知" for name in names}
            log.warn("ipinfo skipped reason=budget_disabled")
        if include_reachability:
            return delays, regions, chatgpt_delays, openai_delays
        return delays, regions
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        shutil.rmtree(runtime, ignore_errors=True)


def test_live(api: str, token: str | None, names: list[str], target: str,
              timeout_ms: int, workers: int, log: Logger,
              include_reachability: bool = False):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        request = urllib.request.Request(f"{api}/proxies", headers=headers)
        with urllib.request.urlopen(request, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:
        raise SyncError("controller_unreachable") from None
    available = set((data.get("proxies") or {}).keys())
    testable = [name for name in names if name in available]
    log.info(f"live controller available={len(available)} testable={len(testable)}")
    if not testable:
        return ({}, {}, {}) if include_reachability else {}
    targets = {"grok": target, "chatgpt": CHATGPT_TARGET, "openai": OPENAI_TARGET} \
        if include_reachability else {"single": target}
    values = test_delay_targets(
        api, testable, targets, timeout_ms, workers, log, token=token
    )
    if include_reachability:
        return values["grok"], values["chatgpt"], values["openai"]
    return values["single"]


def test_live_targets(api: str, token: str | None, names: list[str], target: str,
                      timeout_ms: int, workers: int, log: Logger):
    return test_live(
        api, token, names, target, timeout_ms, workers, log,
        include_reachability=True,
    )


# ---------------------------------------------------------------------------
# Region / proxy-group inference
# ---------------------------------------------------------------------------

def region_of(name: str) -> str | None:
    if SG_PATTERN.search(name):
        return "新加坡"
    if US_PATTERN.search(name):
        return "美国"
    return None


def group_from_actual_area(area: str, *, include_japan: bool = False) -> str | None:
    """Coarse 地区组 from the measured egress path (国家/地区/城市), not the node name."""
    text = (area or "").strip()
    if not text or text == "未知":
        return None
    country = text.split("/", 1)[0].strip() or text
    if SG_PATTERN.search(country):
        return "新加坡"
    if US_PATTERN.search(country):
        return "美国"
    if include_japan and JP_PATTERN.search(country):
        return "日本"
    return None


def load_group_members(config_path: str, log: Logger) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    path = Path(config_path)
    if not path.exists():
        return groups
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        log.warn("config parse failed class=parse_error")
        return groups
    for group in (data or {}).get("proxy-groups") or []:
        if not isinstance(group, dict):
            continue
        name = group.get("name")
        members = group.get("proxies")
        if isinstance(name, str) and isinstance(members, list):
            groups[name] = [m for m in members if isinstance(m, str)]
    return groups


def align_source4_names(results: list[SourceResult], config_path: str, log: Logger) -> None:
    """Use production config names for source 4 by server+port; config stays read-only."""
    result = next((item for item in results if item.index == 4), None)
    path = Path(config_path)
    if result is None or not result.nodes or not path.exists() or yaml is None:
        return
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")) or {}
    except Exception:
        log.warn("source#4 config_name_align failed class=parse_error")
        return
    names: dict[tuple[str, str], str] = {}
    for proxy in data.get("proxies") or []:
        if not isinstance(proxy, dict):
            continue
        name = proxy.get("name")
        server = proxy.get("server")
        port = proxy.get("port")
        if isinstance(name, str) and server is not None and port is not None:
            names[(str(server).strip().lower(), str(port).strip())] = name
    matched = 0
    for node in result.nodes:
        key = (str(node.get("server") or "").strip().lower(), str(node.get("port") or "").strip())
        if key in names:
            node["name"] = names[key]
            matched += 1
    log.info(f"source#4 config_name_align matched={matched} unmatched={len(result.nodes) - matched}")


def pick_group(node_name: str, region: str, groups: dict[str, list[str]]) -> str:
    keywords = ("SINGAPORE", "SG", "新加坡", "狮城") if region == "新加坡" else (
        "US", "USA", "AMERICA", "GPT", "美国"
    )
    matched = [
        name for name, members in groups.items()
        if node_name in members and any(keyword in name.upper() for keyword in keywords)
    ]
    if matched:
        return "/".join(sorted(matched)[:3])
    return "SINGAPORE" if region == "新加坡" else "US-FAST"


# ---------------------------------------------------------------------------
# Record building
# ---------------------------------------------------------------------------


def load_gpt_history(path: str, log: Logger) -> dict:
    history_path = Path(path)
    if not history_path.exists():
        return {"version": 1, "nodes": {}}
    try:
        data = json.loads(history_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        log.warn("gpt_history load failed class=parse_error")
        return {"version": 1, "nodes": {}}
    nodes = data.get("nodes") if isinstance(data, dict) else None
    return {"version": 1, "nodes": nodes if isinstance(nodes, dict) else {}}


def advance_gpt_history(
    names: list[str],
    chatgpt_delays: dict[str, int | None],
    openai_delays: dict[str, int | None],
    sync_ms: int,
    history: dict,
) -> tuple[dict[str, int], dict[str, bool], dict]:
    """Append one boolean result per node and derive consecutive-pass counts."""
    old_nodes = history.get("nodes") if isinstance(history, dict) else {}
    old_nodes = old_nodes if isinstance(old_nodes, dict) else {}
    next_nodes: dict[str, list[dict[str, Any]]] = {}
    streaks: dict[str, int] = {}
    passed: dict[str, bool] = {}
    for name in names:
        both_ok = bool(chatgpt_delays.get(name)) and bool(openai_delays.get(name))
        events = old_nodes.get(name)
        safe_events = [
            {"time": int(event["time"]), "passed": bool(event["passed"])}
            for event in (events if isinstance(events, list) else [])
            if isinstance(event, dict)
            and isinstance(event.get("time"), (int, float))
            and isinstance(event.get("passed"), bool)
        ]
        safe_events.append({"time": int(sync_ms), "passed": both_ok})
        safe_events = safe_events[-100:]
        streak = 0
        for event in reversed(safe_events):
            if not event["passed"]:
                break
            streak += 1
        next_nodes[name] = safe_events
        streaks[name] = streak
        passed[name] = both_ok
    return streaks, passed, {"version": 1, "nodes": next_nodes}


def save_gpt_history(path: str, history: dict, log: Logger) -> None:
    history_path = Path(path)
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = history_path.with_suffix(history_path.suffix + ".tmp")
        temporary.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(history_path)
    except OSError as exc:
        log.warn(f"gpt_history save failed class={type(exc).__name__.lower()}")
        return
    log.info(f"gpt_history saved nodes={len(history.get('nodes') or {})}")

def compact(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None and v != ""}


def build_source_records(results: list[SourceResult], sync_ms: int) -> list[dict]:
    records = []
    for result in results:
        fields = compact(
            {
                "源名称": result.name,
                "源编号": result.index,
                "HTTP状态": result.http_status or 0,
                "拉取结果": result.result,
                "节点数": len(result.nodes),
                "存活数": result.alive,
                "流量剩余": result.traffic,
                "到期时间": result.expire,
                "失败原因": result.error,
                "页面网址": result.page_url,
                "页面可达": result.page_reach,
                "页面HTTP状态": result.page_http if result.page_reach != "未配置" else 0,
                "页面探测延迟ms": result.page_delay_ms if result.page_reach != "未配置" else 0,
                "同步时间": sync_ms,
            }
        )
        records.append({"fields": fields})
    return records


def build_node_records(pool: list[tuple[dict, str]], delays: dict[str, int | None],
                       target: str, sync_ms: int,
                       regions: dict[str, str] | None = None,
                       chatgpt_delays: dict[str, int | None] | None = None,
                       openai_delays: dict[str, int | None] | None = None) -> list[dict]:
    regions = regions or {}
    chatgpt_delays = chatgpt_delays or {}
    openai_delays = openai_delays or {}
    records = []
    for node, source in pool:
        name = node["name"]
        delay = delays.get(name)
        # ipinfo via node only — never invent from node name; missing → 未知.
        area = (regions.get(name) or "").strip() or "未知"
        fields = compact(
            {
                "节点名": name,
                "来源": source or "未知",
                "协议": str(node.get("type") or ""),
                "实际地区": area,
                "延迟ms": delay if delay else -1,
                "chatgpt延迟ms": chatgpt_delays.get(name) or -1,
                "openai延迟ms": openai_delays.get(name) or -1,
                "存活": bool(delay),
                "测速目标": target,
                "测速路径": "订阅 Mihomo",
                # Tombstone clock = LAST VALID RATE (user ruling): only a row
                # measured alive this round carries 同步时间; failed rows keep
                # their previous clock so 7 days without a measurable rate
                # deletes them.  upsert_records stamps creates with now.
                "同步时间": sync_ms if delay else None,
            }
        )
        records.append({"fields": fields})
    return records


def build_region_records(pool: list[tuple[dict, str]], delays: dict[str, int | None],
                         groups: dict[str, list[str]], sync_ms: int,
                         regions: dict[str, str] | None = None,
                         current_passed: dict[str, bool] | None = None,
                         streaks: dict[str, int] | None = None, *,
                         include_japan: bool = False) -> list[dict]:
    regions = regions or {}
    current_passed = current_passed or {}
    streaks = streaks or {}
    records = []
    for node, source in pool:
        name = node["name"]
        delay = delays.get(name)
        # Gate on measured egress only — never on the node name; 未知/non-US-SG is out.
        area = (regions.get(name) or "").strip() or "未知"
        region = group_from_actual_area(area, include_japan=include_japan)
        if not region:
            continue
        fields = compact(
            {
                "节点名": name,
                "地区组": region,
                "实际地区": area,
                "来源": source or "未知",
                "延迟ms": delay or -1,
                "GPT可用": bool(current_passed.get(name))
                and streaks.get(name, 0) >= GPT_REQUIRED_CONSECUTIVE,
                "连续通过轮数": streaks.get(name, 0),
                "代理组": pick_group(name, region, groups),
                "同步时间": sync_ms,
            }
        )
        records.append({"fields": fields})
    return records


# ---------------------------------------------------------------------------
# Table write (one batch per run)
# ---------------------------------------------------------------------------

INDEPENDENT_PATH_LABELS = frozenset({
    "Ninja Desktop",
    "源3独立兼容内核",
    "源1独立Mihomo",
})
MAIN_PATH_LABELS = frozenset({"", "订阅 Mihomo"})
DEFAULT_INDEPENDENT_STALE_MINUTES = 60
INDEPENDENT_STALE_MINUTES_ENV = "FEISHU_INDEPENDENT_STALE_MINUTES"
# WRITE DISCIPLINE (user ruling 2026-11-20, docs/CROSS-PLATFORM.md §5):
# fetch-side writers only APPEND/UPDATE rows - they never delete by payload
# diff.  The ONLY deletion is the time tombstone: a row nobody refreshed for
# this long is deleted, regardless of which host owns it.
DEFAULT_STALE_NODE_MINUTES = 7 * 24 * 60
STALE_NODE_MINUTES_ENV = "FEISHU_STALE_NODE_MINUTES"
# Feishu FT_DATE_TIME numeric values are epoch milliseconds (13+ digits).
_MS_NUMERIC_MIN = 10 ** 12


def independent_stale_minutes(raw: str | None = None) -> int:
    text = (str(DEFAULT_INDEPENDENT_STALE_MINUTES)
            if raw is None else str(raw).strip())
    if raw is None:
        text = os.environ.get(
            INDEPENDENT_STALE_MINUTES_ENV,
            str(DEFAULT_INDEPENDENT_STALE_MINUTES),
        ).strip()
    try:
        value = int(text)
        if value <= 0:
            raise ValueError("stale minutes must be positive")
        return value
    except (TypeError, ValueError):
        return DEFAULT_INDEPENDENT_STALE_MINUTES


def stale_node_minutes(raw: str | None = None) -> int:
    """Time-tombstone window (minutes) for shared table rows.  Default 7 days:
    a row no writer refreshed within this window is deleted; nothing else
    ever deletes.  Unreadable overrides fall back to the default."""
    text = (str(DEFAULT_STALE_NODE_MINUTES)
            if raw is None else str(raw).strip())
    if raw is None:
        text = os.environ.get(
            STALE_NODE_MINUTES_ENV,
            str(DEFAULT_STALE_NODE_MINUTES),
        ).strip()
    try:
        value = int(text)
        if value <= 0:
            raise ValueError("stale minutes must be positive")
        return value
    except (TypeError, ValueError):
        return DEFAULT_STALE_NODE_MINUTES


def _field_text(value: Any) -> str:
    """Read a Bitable cell (string, or text-chunks list) as plain text."""
    if isinstance(value, list):
        return "".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item)
            for item in value
        ).strip()
    return str(value).strip() if value is not None else ""


def _node_row_key(fields: dict) -> tuple:
    """Keep distinct source-1 configurations even if their labels match."""
    path = path_label(fields.get("测速路径"))
    key = (path, _field_text(fields.get("来源")), _field_text(fields.get("节点名")))
    if path == "源1独立Mihomo" and fields.get("节点配置JSON"):
        from node_provider.feishu import node_config_key
        config = node_config_key(fields)
        if config is not None:
            return (*key, config)
    return key


def _source_row_key(fields: dict) -> tuple:
    """Row identity in the sources-status table: (源名称,)."""
    return (_field_text(fields.get("源名称")),)


def path_label(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def path_display(label: str) -> str:
    return label if label else "(empty)"


def is_independent_path(label: str) -> bool:
    return label in INDEPENDENT_PATH_LABELS


def is_main_path(label: str) -> bool:
    return label in MAIN_PATH_LABELS


def _shanghai_tz() -> dt.tzinfo:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Shanghai")
    except Exception:
        return dt.timezone(dt.timedelta(hours=8))


def _parse_sync_datetime_text(text: str) -> int | None:
    """Parse a datetime string to epoch-ms.

    Text with an explicit offset (Z or +/-HH:MM) is used as-is. Naive text in a
    documented legacy format is interpreted as Asia/Shanghai. No extra +8h is
    applied after conversion — datetime.timestamp() already yields UTC epoch.
    """
    candidate = text.strip()
    has_explicit_offset = False
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
        has_explicit_offset = True
    elif re.search(r"[+-]\d{2}:\d{2}$", candidate):
        has_explicit_offset = True
    elif re.search(r"[+-]\d{4}$", candidate):
        candidate = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", candidate)
        has_explicit_offset = True
    aware_formats = (
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y/%m/%d %H:%M:%S%z",
        "%Y/%m/%d %H:%M%z",
    )
    naive_formats = (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d %H:%M",
    )
    if has_explicit_offset:
        for fmt in aware_formats:
            try:
                moment = dt.datetime.strptime(candidate, fmt)
                return int(moment.timestamp() * 1000)
            except ValueError:
                continue
        return None
    for fmt in naive_formats:
        try:
            moment = dt.datetime.strptime(candidate, fmt)
            moment = moment.replace(tzinfo=_shanghai_tz())
            return int(moment.timestamp() * 1000)
        except ValueError:
            continue
    return None


def parse_sync_ms(value: Any, *, now_ms: int) -> tuple[int | None, str | None]:
    """Return (epoch_ms, keep_reason).

    keep_reason is set when the value must not be used to delete a row:
    empty / unreadable / future / ambiguous. Numeric Feishu FT_DATE_TIME values
    are compared directly with time.time()*1000 (no UTC+8 shift).
    """
    if value is None:
        return None, "empty"
    if isinstance(value, bool):
        return None, "ambiguous"
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None, "unreadable"
        if number != number or number in (float("inf"), float("-inf")):
            return None, "unreadable"
        return _classify_numeric_sync_ms(number, now_ms)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, "empty"
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
            try:
                number = float(text)
            except ValueError:
                return None, "unreadable"
            return _classify_numeric_sync_ms(number, now_ms)
        parsed = _parse_sync_datetime_text(text)
        if parsed is None:
            return None, "unreadable"
        if parsed > now_ms:
            return None, "future"
        return parsed, None
    return None, "unreadable"


def _classify_numeric_sync_ms(number: float, now_ms: int) -> tuple[int | None, str | None]:
    if number <= 0:
        return None, "unreadable"
    # 13+ digit millisecond timestamps. 10-digit second-like values are ambiguous.
    if number < _MS_NUMERIC_MIN:
        return None, "ambiguous"
    ms = int(number)
    if ms > now_ms:
        return None, "future"
    return ms, None


def summarize_delete_plan(plan: list[dict]) -> list[dict]:
    """Aggregate counts by 测速路径 + reason; never include node names or ids."""
    counts: dict[tuple[str, str], int] = {}
    for item in plan:
        key = (path_display(item.get("path") or ""), item.get("reason") or "")
        counts[key] = counts.get(key, 0) + 1
    return [{"path": path, "reason": reason, "count": count}
            for (path, reason), count in sorted(counts.items())]


def log_delete_plan(log: Logger, plan: list[dict], *, phase: str) -> None:
    summary = summarize_delete_plan(plan)
    if not summary:
        log.info(f"records delete {phase} count=0")
        return
    for item in summary:
        log.info(
            f"records delete {phase} path={item['path']} "
            f"reason={item['reason']} count={item['count']}"
        )


def upsert_records(client: FeishuClient, table_id: str, records: list[dict],
                   log: Logger, *, table_key: str,
                   row_key=_node_row_key,
                   now_ms: int | None = None) -> dict:
    """Fetch-side write discipline (user ruling, docs/CROSS-PLATFORM.md 5).

    * payload rows are APPENDED, or UPDATE the existing row with the same
      identity key - a host never deletes another host's (or its own) rows
      because its payload changed;
    * the ONLY deletions are time-driven, never payload-driven:
        - rows nobody refreshed within ``stale_node_minutes`` (default 7
          days) are tombstoned - regardless of which host/source owns them;
        - Ninja Desktop and 源3独立 rows keep their shorter freshness window
          (``independent_stale_minutes``). 源1独立 updates daily.
        - an unreadable 同步时间 keeps the row (fail-closed).
    """
    existing = client.list_records(table_id)
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    tombstone_ms = int(stale_node_minutes()) * 60 * 1000
    independent_ms = int(independent_stale_minutes()) * 60 * 1000
    nodes_table = table_key == "nodes"

    def _degenerate(key: tuple) -> bool:
        """An all-empty key cannot be attributed to any source or node - a
        caller using the wrong row_key for this table (a stale Windows
        script produced exact-duplicate rows this way on 2026-11-20)."""
        return all(not str(part).strip() for part in key)

    def _row_clock(fields: dict) -> float:
        parsed, _warning = parse_sync_ms(fields.get("同步时间"), now_ms=now_ms)
        return parsed or 0.0

    existing_by_key: dict[tuple, dict] = {}
    stale_ids: list[str] = []
    for row in existing:
        rid = row.get("record_id")
        fields = row.get("fields") or {}
        if not rid:
            continue
        label = path_label(fields.get("测速路径"))
        fast_refresh = nodes_table and is_independent_path(label) and label != "源1独立Mihomo"
        window_ms = independent_ms if fast_refresh else tombstone_ms
        parsed, _warning = parse_sync_ms(fields.get("同步时间"), now_ms=now_ms)
        if parsed is not None and (now_ms - parsed) > window_ms:
            # independent paths keep their shorter ninja lifecycle; all
            # other rows use the 7-day tombstone.  Time-driven only.
            stale_ids.append(rid)
            continue
        # Surviving rows MUST stay matchable: independent-path channels
        # upsert their own rows too - excluding them here made every round
        # append duplicates (created=N updated=0) instead of updating.
        key = row_key(fields)
        if key in existing_by_key:
            # legacy duplicates: update the freshest copy; the older one ages
            # out through the tombstone like any unrefreshed row
            if _row_clock(fields) > _row_clock(existing_by_key[key].get("fields") or {}):
                existing_by_key[key] = row
            continue
        existing_by_key[key] = row

    updates: list[dict] = []
    creates: list[dict] = []
    for record in records:
        fields = {
            key: value for key, value in (record.get("fields") or {}).items()
            if value is not None  # e.g. no clock on a failed-rate round
        }
        key = row_key(fields)
        matched = existing_by_key.pop(key, None)
        if matched is not None:
            previous = matched.get("fields") or {}
            if previous.get("节点配置JSON"):
                fields.pop("节点配置JSON", None)
            if table_key in ("nodes", "gpt_regions") and is_main_path(path_label(fields.get("测速路径"))):
                # A failed probe on one host cannot erase another host's success.
                if _row_clock(fields) and _row_clock(previous) > _row_clock(fields):
                    continue
                for name in ("延迟ms", "chatgpt延迟ms", "openai延迟ms", "Grok延迟ms"):
                    if isinstance(fields.get(name), (int, float)) and fields[name] <= 0:
                        fields.pop(name)
                if fields.get("存活") is False and previous.get("存活") is True:
                    fields.pop("存活")
                if fields.get("实际地区") == "未知" and previous.get("实际地区") not in (None, "", "未知"):
                    for name in ("实际地区", "地区组", "地区检测时间"):
                        fields.pop(name, None)
                if fields.get("GPT可用") is False and previous.get("GPT可用") is True:
                    for name in ("GPT可用", "连续通过轮数", "同步时间"):
                        fields.pop(name, None)
            updates.append({"record_id": matched["record_id"], "fields": fields})
        elif _degenerate(key):
            # A payload row with an all-empty key cannot be attributed to any
            # source or node: a caller using the wrong row_key for this table
            # (a stale Windows script produced exact duplicates this way on
            # 2026-11-20).  Never create unattributable rows.
            log.warn("upsert skip reason=degenerate_key table=" + table_key)
        else:
            # New row: the tombstone clock starts at creation.
            fields.setdefault("同步时间", now_ms)
            creates.append({"fields": fields})

    counts = {"created": 0, "updated": 0, "deleted": 0}
    if creates:
        counts["created"] = client.batch_create(table_id, creates)
    if updates:
        counts["updated"] = client.update_records(table_id, updates)
    if stale_ids:
        candidates = set(stale_ids)
        still_expired = []
        for row in client.list_records(table_id):
            rid = row.get("record_id")
            if rid not in candidates:
                continue
            fields = row.get("fields") or {}
            label = path_label(fields.get("测速路径"))
            fast_refresh = nodes_table and is_independent_path(label) and label != "源1独立Mihomo"
            clock = _row_clock(fields)
            if clock and now_ms - clock > (independent_ms if fast_refresh else tombstone_ms):
                still_expired.append(rid)
        if still_expired:
            counts["deleted"] = client.batch_delete(table_id, still_expired)
    log.info(
        f"upsert {table_key} created={counts['created']} "
        f"updated={counts['updated']} tombstoned={counts['deleted']} "
        f"reason=stale_no_data"
    )
    return counts


def plan_table_deletions(existing: list[dict], records: list[dict], *,
                         preserve_ninja: bool,
                         table_key: str | None,
                         now_ms: int,
                         stale_minutes: int,
                         log: Logger | None = None) -> list[dict]:
    """Plan deletions by 测速路径 ownership. Items have record_id/path/reason only."""
    plan: list[dict] = []
    threshold_ms = int(stale_minutes) * 60 * 1000
    for row in existing:
        rid = row.get("record_id")
        if not rid:
            continue
        fields = row.get("fields") or {}
        label = path_label(fields.get("测速路径"))
        item = {"record_id": rid, "path": label, "reason": ""}
        if is_independent_path(label):
            if not preserve_ninja:
                item["reason"] = "replaced_by_new_payload"
                if records:
                    plan.append(item)
                continue
            parsed, warning = parse_sync_ms(fields.get("同步时间"), now_ms=now_ms)
            if warning:
                if log is not None:
                    log.warn(
                        f"records stale skipped path={path_display(label)} "
                        f"reason=sync_time_{warning}"
                    )
                continue
            if parsed is None:
                if log is not None:
                    log.warn(
                        f"records stale skipped path={path_display(label)} "
                        f"reason=sync_time_unreadable"
                    )
                continue
            if (now_ms - parsed) > threshold_ms:
                item["reason"] = "stale_independent"
                plan.append(item)
            continue
        if preserve_ninja and not is_main_path(label):
            if log is not None:
                log.warn(
                    f"records keep unrecognized path={path_display(label)} "
                    f"reason=unrecognized_path"
                )
            continue
        if not records:
            if preserve_ninja and table_key == "gpt_regions" and is_main_path(label):
                item["reason"] = "empty_regions_clear_main"
                plan.append(item)
            continue
        item["reason"] = "replaced_by_new_payload"
        plan.append(item)
    return plan


def replace_records(client: FeishuClient, table_id: str, records: list[dict],
                    log: Logger, *, preserve_ninja: bool = False,
                    table_key: str | None = None,
                    stale_minutes: int | None = None,
                    now_ms: int | None = None,
                    dry_run: bool = False) -> int:
    """Create new rows first, then delete only the planned old ids.

    An empty *records* payload:
      * table2 / other: keep main-path rows (keep_old); independently delete
        only stale independent-path rows when preserve_ninja is set.
      * table3 (gpt_regions) after a tested regions=0 run: delete main-path
        old rows only — never write a node-like placeholder.
    Independent-path freshness uses 同步时间 vs time.time()*1000 (no +8).
    Failed or zero-row creation performs no deletion.
    """
    existing = client.list_records(table_id)
    if stale_minutes is None:
        stale_minutes = independent_stale_minutes()
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    plan = plan_table_deletions(
        existing, records,
        preserve_ninja=preserve_ninja,
        table_key=table_key,
        now_ms=now_ms,
        stale_minutes=stale_minutes,
        log=log,
    )
    log_delete_plan(log, plan, phase="dry-run")
    ids = [item["record_id"] for item in plan]

    if not records:
        main_kept = [
            row for row in existing
            if row.get("record_id")
            and is_main_path(path_label((row.get("fields") or {}).get("测速路径")))
        ]
        if preserve_ninja:
            if table_key != "gpt_regions" and main_kept:
                log.warn(
                    f"records replace refused empty_payload keep_old={len(main_kept)}"
                )
        else:
            leftover = [row.get("record_id") for row in existing if row.get("record_id")]
            if leftover and not ids:
                log.warn(f"records replace refused empty_payload keep_old={len(leftover)}")
                return 0
        if dry_run:
            log.info("records created=0 dry-run=yes")
            return 0
        if ids:
            deleted = client.batch_delete(table_id, ids)
            log.info(f"records deleted={deleted} phase=empty_payload_plan")
            log_delete_plan(log, plan, phase="applied")
            return 0
        log.info("records created=0")
        return 0

    if dry_run:
        log.info(f"records dry-run created={len(records)} delete_plan={len(ids)}")
        return 0

    created = client.batch_create(table_id, records)
    log.info(f"records created={created}")
    if ids and created > 0:
        deleted = client.batch_delete(table_id, ids)
        log.info(f"records deleted={deleted}")
        log_delete_plan(log, plan, phase="applied")
    elif ids:
        log.warn("records delete skipped reason=create_returned_zero")
    return created


def ninja_geo_ports(config_path: Path, log: Logger) -> dict[str, int]:
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8-sig"))
        port = int(config["webui_port"])
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/connector/status",
            headers={"Authorization": f"Bearer {config['webui_token']}"},
        )
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            status = json.load(response)
        if not status.get("running") or status.get("listen") != "127.0.0.1":
            log.info("Ninja geo skipped reason=loopback_connector_not_running")
            return {}
        endpoints = status["endpoints"]
        ports = {item["name"]: item["port"] for item in endpoints
                 if isinstance(item["port"], int) and 0 < item["port"] <= 65535}
        if len(ports) != len(endpoints) or len(set(ports.values())) != len(ports):
            raise ValueError("ambiguous connector mapping")
        return ports
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        log.warn(f"Ninja geo mapping unavailable class={type(exc).__name__}")
        return {}


def fetch_geo_via_ninja_socks(port: int) -> str:
    if os.name == "nt":
        curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    else:
        curl = Path(shutil.which("curl") or "curl")
    for url in GEO_ENDPOINTS:
        try:
            result = subprocess.run(
                [str(curl), "-q", "--fail", "--silent", "--noproxy", "",
                 "--proxy", f"socks5h://127.0.0.1:{port}", "--max-time", "6", url],
                capture_output=True, timeout=8, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            payload = json.loads(result.stdout)
            if isinstance(payload, dict) and payload.get("ip"):
                region = format_geo_payload(payload)
                if region:
                    return region
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return "未知"


def fetch_ninja_routed_geo(api: str, token: str, config_path: Path,
                          names: list[str]) -> tuple[str, str] | None:
    """Attribute a geo request only to the leaf observed on its exact TCP tunnel."""
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8-sig"))
        port = int(config["mixed_port"])
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in GEO_ENDPOINTS:
        target = urllib.parse.urlsplit(url)
        tunnel = http.client.HTTPSConnection("127.0.0.1", port, timeout=5)
        try:
            tunnel.set_tunnel(target.hostname)
            tunnel.connect()
            source_port = str(tunnel.sock.getsockname()[1])
            request = urllib.request.Request(
                f"{api}/connections", headers={"Authorization": f"Bearer {token}"},
            )
            with opener.open(request, timeout=3) as response:
                connections = json.load(response).get("connections") or []
            routes = [
                row.get("chains") or [] for row in connections
                if str(row.get("metadata", {}).get("sourcePort")) == source_port
                and row.get("metadata", {}).get("host") == target.hostname
            ]
            if len(routes) != 1 or not routes[0] or routes[0][0] not in names:
                continue
            tunnel.request("GET", target.path or "/", headers={"Host": target.hostname})
            response = tunnel.getresponse()
            if response.status != 200:
                continue
            payload = json.loads(response.read(32768))
            if isinstance(payload, dict) and payload.get("ip"):
                region = format_geo_payload(payload)
                if region:
                    return routes[0][0], region
        except (OSError, ValueError, http.client.HTTPException):
            continue
        finally:
            tunnel.close()
    return None


def sync_ninja_nodes(client: FeishuClient, table_id: str, log: Logger) -> None:
    session_path = Path.home() / "AppData/Local/NinjaDesktop/kernel_session.json"
    session = json.loads(session_path.read_text(encoding="utf-8-sig"))
    controller = urllib.parse.urlsplit("http://" + session["controller_addr"])
    if controller.hostname not in {"127.0.0.1", "::1", "localhost"} or not controller.port:
        raise SyncError("ninja_controller_not_local")
    api = f"http://{controller.netloc}"
    token = session["secret"]

    def proxies():
        request = urllib.request.Request(
            f"{api}/proxies", headers={"Authorization": f"Bearer {token}"}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)["proxies"]

    before = proxies()
    names = [name for name, node in before.items()
             if "all" not in node and name not in
             {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "PASS-RULE", "COMPATIBLE"}]
    if not names:
        raise SyncError("ninja_no_nodes")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        delays = dict(zip(names, workers.map(
            lambda name: request_delay(api, name, DEFAULT_TARGET, 8000, token, "200-299"), names
        )))
    ports = ninja_geo_ports(session_path.with_name("appconfig.yaml"), log)
    geo_names = [name for name in names if name in ports]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
        regions = dict(zip(geo_names, workers.map(
            lambda name: fetch_geo_via_ninja_socks(ports[name]), geo_names
        )))
    if ports and ninja_geo_ports(session_path.with_name("appconfig.yaml"), log) != ports:
        log.warn("Ninja geo discarded reason=connector_mapping_changed")
        regions = {}
    if not ports:
        routed = fetch_ninja_routed_geo(api, token, session_path.with_name("appconfig.yaml"), names)
        if routed:
            name, region = routed
            regions[name] = region
    log.info(f"Ninja geo measured={sum(region != '未知' for region in regions.values())}/{len(names)}")
    after = proxies()
    selected = {name: node.get("now") for name, node in before.items() if "节点选择" in name}
    after_selected = {name: node.get("now") for name, node in after.items() if "节点选择" in name}
    log.info(f"Ninja selection unchanged={selected == after_selected} tested={len(names)}")
    spec = next(spec for spec in TABLE_SPECS if spec["key"] == "nodes")
    with hold_writer_lock(log):
        ensure_fields(client, table_id, spec["fields"], log)
        existing = client.list_records(table_id)
        updates = [{"record_id": row["record_id"], "fields": {"测速路径": "订阅 Mihomo"}}
                   for row in existing if not row.get("fields", {}).get("测速路径")]
        prefix = f"/bitable/v1/apps/{client.app_token}/tables/{table_id}/records"
        for start in range(0, len(updates), 100):
            client.call("POST", prefix + "/batch_update", body={"records": updates[start:start + 100]})
        stamp = int(time.time() * 1000)
        geo_times = {name: stamp for name, region in regions.items() if region != "未知"}
        for row in existing:
            fields = row.get("fields", {})
            name = fields.get("节点名")
            previous_region = fields.get("实际地区")
            previous_time = fields.get("地区检测时间")
            if (fields.get("测速路径") == "Ninja Desktop" and name in names
                    and name not in geo_times and previous_region and previous_region != "未知"
                    and isinstance(previous_time, (int, float)) and 0 < previous_time <= stamp):
                regions[name] = previous_region
                geo_times[name] = previous_time
        records = build_node_records(
            [({"name": name, "type": before[name]["type"]}, "CoffeeCloud") for name in names],
            delays, DEFAULT_TARGET, stamp, regions,
        )
        for record in records:
            record["fields"]["测速路径"] = "Ninja Desktop"
            name = record["fields"]["节点名"]
            if name in geo_times:
                record["fields"]["地区检测时间"] = geo_times[name]
        # Write-discipline ruling: upsert only.  Old Ninja rows not in this
        # payload are NOT deleted - they expire through the independent-path
        # freshness window inside upsert_records (time-driven, never payload).
        upsert_records(client, table_id, records, log, table_key="nodes")
        saved = [row["fields"] for row in client.list_records(table_id)
                 if row.get("fields", {}).get("测速路径") == "Ninja Desktop"]
        by_name = {row.get("节点名"): row for row in saved}
        # Subset readback: every payload node must exist and match exactly;
        # extra rows may linger until their window closes.
        for name in names:
            row = by_name.get(name)
            if (row is None
                    or row.get("同步时间") != stamp
                    or row.get("测速目标") != DEFAULT_TARGET
                    or row.get("实际地区") != regions.get(name, "未知")
                    or row.get("地区检测时间") != geo_times.get(name)
                    or bool(row.get("存活")) != bool(delays[name])):
                raise SyncError("ninja_readback_mismatch")
        log.info(f"Ninja Feishu readback nodes={len(saved)} alive={sum(bool(row.get('存活')) for row in saved)}")


# Tables this script may replace, in write order.
WRITE_TABLE_KEYS = ("sources", "nodes", "gpt_regions")


def select_write_keys(speedtest_ran: bool, speedtest_write: bool,
                      source_records: list, node_records: list,
                      region_records: list) -> list[tuple[str, list]]:
    """Which tables this run may replace.

    A run that never measured delays must not touch 表2/表3 — that was the
    12:45 wipe. The daily default run measures delays and replaces all three
    tables. --speedtest-write is an optional manual mode that owns 表2/表3
    only, leaving 表1 untouched.
    """
    if not speedtest_ran:
        return [] if speedtest_write else [("sources", source_records)]
    if speedtest_write:
        return [("nodes", node_records), ("gpt_regions", region_records)]
    return [("sources", source_records),
            ("nodes", node_records),
            ("gpt_regions", region_records)]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync mihomo status into a Feishu Bitable.")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE,
                        help="File holding FEISHU_APP_ID/FEISHU_APP_SECRET/FEISHU_BITABLE_APP_TOKEN")
    parser.add_argument("--app-token", default=DEFAULT_APP_TOKEN,
                        help="Bitable app token (overrides env FEISHU_BITABLE_APP_TOKEN and the env file)")
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--ninja-only", action="store_true", help="Probe Ninja and update only table 2")
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    parser.add_argument("--sync-state-file", default=DEFAULT_SYNC_STATE_FILE,
                        help="Run result mirror for monitoring (atomic replace); "
                             "--dry-run/--ensure-tables/--ninja-only do not write it")
    parser.add_argument("--sources-env", default=DEFAULT_SOURCES_ENV)
    parser.add_argument("--target", default=DEFAULT_TARGET)
    parser.add_argument("--timeout-ms", type=int, default=7000)
    parser.add_argument("--fetch-timeout", type=int, default=30)
    parser.add_argument("--workers", type=int, default=SPEEDTEST_MAX_WORKERS,
                        help="Concurrent delay probes (hard-capped at 4)")
    parser.add_argument("--core", default=DEFAULT_CORE)
    parser.add_argument("--mixed-port", type=int, default=17890)
    parser.add_argument("--controller-port", type=int, default=19090)
    parser.add_argument("--live-controller", default=DEFAULT_LIVE_CONTROLLER)
    parser.add_argument("--live-env", default=DEFAULT_LIVE_ENV)
    parser.add_argument("--config", default=portable_path(r"C:\mihomo\config.yaml"))
    parser.add_argument("--gpt-history-file", default=DEFAULT_GPT_HISTORY_FILE,
                        help="Local boolean history for the GPT consecutive-pass gate")
    parser.add_argument("--fetch-proxy", default=DEFAULT_FETCH_PROXY)
    parser.add_argument("--source-cache-dir", help="Directory for writing fetched source caches")
    parser.add_argument("--source1-supplement", help="Local provider YAML to add to source 1")
    parser.add_argument("--source1-cache", action="append", default=None,
                        help="Candidate YAML used when source 1 fails (repeatable)")
    parser.add_argument("--source2-cache", action="append", default=None,
                        help="Candidate YAML used when source 2 fails (repeatable)")
    parser.add_argument("--source3-cache", action="append", default=None,
                        help="Candidate YAML used when source 3 fails (repeatable)")
    parser.add_argument("--source4-cache", action="append", default=None,
                        help="Candidate YAML for source 4 (西瓜加速; repeatable)")
    parser.add_argument("--limit", type=int, default=0,
                        help="Test at most N nodes (0 = all); dry-run only — forbidden with production writes")
    parser.add_argument("--dry-run", action="store_true", help="Collect and test only; never write")
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE,
                        help="Single-instance lock file (metadata: pid+ts+token)")
    parser.add_argument("--ensure-tables", action="store_true", help="Only create/repair tables")
    speedtest_mode = parser.add_mutually_exclusive_group()
    speedtest_mode.add_argument(
        "--no-speedtest", action="store_true",
        help="Skip the speed test; refresh 表1 only, 表2/表3 keep their last delays "
             "(manual only; daily sync runs the speed test)")
    speedtest_mode.add_argument(
        "--speedtest-write", action="store_true",
        help="Run the speed test but write 表2/表3 only; 表1 stays with the sync entrypoint")
    parser.add_argument("--ipinfo-skip-dead", action=argparse.BooleanOptionalAction,
                        default=False,
                        help="Skip geo for delay-failed leaves (mark 未知); default off "
                             "— delay failure is Grok reachability, not geo failure")
    parser.add_argument("--ipinfo-budget-s", type=float, default=IPINFO_TOTAL_BUDGET_S,
                        help="Wall-clock cap for the geo region pass, seconds (default 600)")
    parser.add_argument("--ipinfo-dead-max", type=int, default=0,
                        help="Max geo probes for delay-dead leaves (0 = time sub-budget only)")
    parser.add_argument("--keep-placeholder", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def print_summary(tables: dict[str, dict[str, str]], script_path: str, results: list[SourceResult],
                  node_rows: int, region_rows: int, error: str) -> None:
    labels = {"sources": "表1 订阅源状态", "nodes": "表2 可测速节点", "gpt_regions": "表3 GPT可用地区组"}
    for key, label in labels.items():
        entry = tables.get(key) or {}
        print(f"{label}\ttable_id={entry.get('table_id', '?')}\t{entry.get('name', '')}")
    print(f"脚本\t{script_path}")
    source1 = next((r for r in results if r.index == 1), None)
    http1 = source1.http_status if source1 else 0
    print(f"试跑\t表1={len(results)}行\t源1HTTP={http1}\t表2={node_rows}行\t表3={region_rows}行\t错误={error or 'none'}")


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    args = parse_args(argv)
    log = Logger(args.log_file, verbose=args.verbose)
    recorder = RunRecorder(
        args.sync_state_file, log,
        mirror=not (args.dry_run or args.ensure_tables or args.ninja_only))
    recorder.log_start()

    if args.limit and not args.dry_run:
        log.error("limit_write_forbidden: --limit cannot write production (use --dry-run)")
        print("ERROR	limit_write_forbidden")
        return recorder.finish(2, "error", "limit_write_forbidden")

    tables = load_state(args.state_file).get("tables") or {}
    results: list[SourceResult] = []
    node_rows = 0
    region_rows = 0
    error = ""
    sync_ms = int(time.time() * 1000)
    # Writer mutex is taken only around Feishu writes (hold_writer_lock).
    # Do not acquire it here: that used to cover the 10+ minute speed test
    # and made every :08 Ninja round lock_busy. writer_mutex_name() remains
    # the shared name for main, ninja-only, and standalone source1.
    try:
        if not args.ninja_only:
            try:
                # Directory-only: never kill processes by command line.
                # Isolated kernels are reaped by test_isolated's Popen finally.
                procs_killed, dirs_removed = cleanup_temp_corpses(log)
                log.info(f"cleanup corpses procs={procs_killed} dirs={dirs_removed}")
            except Exception as exc:  # never fatal: cleanup is best-effort
                log.warn(f"cleanup corpses failed class={type(exc).__name__}")

        env = read_env_file(args.env_file)
        app_id = (env.get("FEISHU_APP_ID") or "").strip()
        app_secret = (env.get("FEISHU_APP_SECRET") or "").strip()
        if not app_id or not app_secret:
            raise SyncError("token_error", "credentials_missing")
        app_token = resolve_app_token(args.app_token, env)
        if not app_token and not args.dry_run:
            raise SyncError("token_error",
                            "app_token_missing: FEISHU_BITABLE_APP_TOKEN (--app-token > env > --env-file)")
        client = FeishuClient(app_id, app_secret, app_token, log)
        if args.ninja_only:
            if args.dry_run:
                raise SyncError("invalid_args", "--ninja-only requires a write run")
            table_id = (tables.get("nodes") or {}).get("table_id")
            if not table_id:
                raise SyncError("api_error", "missing_table_id:nodes")
            from source3_compatible import ROOT, sync as sync_source3
            # source1 syncs standalone via source1_independent.py (in-memory,
            # direct Feishu); the legacy fixed-file source1 branch is removed.
            if (ROOT / "nodes.yaml").exists():
                sync_source3(client, table_id, log, globals(),
                             (tables.get("gpt_regions") or {}).get("table_id"))
            else:
                sync_ninja_nodes(client, table_id, log)
            return recorder.finish(0, "ok")

        if args.dry_run:
            log.info("dry run: table provisioning skipped")
            if not tables:
                log.warn("dry run without state file; table ids unknown")
        else:
            with hold_writer_lock(log, args.lock_file):
                tables = ensure_tables(client, args.state_file, args.keep_placeholder, log)
        if args.ensure_tables:
            print_summary(tables, str(Path(__file__).resolve()), [], 0, 0, "")
            log.info("ensure-tables done")
            return recorder.finish(0, "ok")

        # --- sources -----------------------------------------------------
        sources_env = read_env_file(args.sources_env)
        # Optional overlay from live env (same key names) when present.
        live_overlay = read_env_file(args.live_env)
        for key, value in live_overlay.items():
            if key.startswith("SOURCE_PAGE_URL_") and (value or "").strip():
                sources_env[key] = value
        page_timeout = min(int(args.fetch_timeout), 15)
        cache_read_paths = {
            2: args.source2_cache or [str(source_cache_path(2))],
            3: args.source3_cache or [str(source_cache_path(3))],
            4: args.source4_cache or [str(source_cache_path(4))],
        }
        for index in (1, 2, 3, 4):
            url = (sources_env.get(f"SUBSCRIPTION_URL_{index}") or "").strip()
            ua = (sources_env.get(f"SUBSCRIPTION_UA_{index}") or "").strip() or convert_sub.DEFAULT_USER_AGENT
            result = collect_source(index, url, ua, args.fetch_timeout, args.fetch_proxy, log)
            # --- chain-B table fallback, then last-known-good cache (2/3) ---
            if index in (2, 3):
                if result.result == "成功":
                    write_source_cache(index, result.nodes, log,
                                       cache_dir=args.source_cache_dir,
                                       guard_tokens=_guard_tokens_for(url))
                else:
                    # No subscription URL on this host (Mac) or a failed fetch:
                    # the nodes Windows captured are already in the shared
                    # 「节点测速总表」.  Read them by 来源 (stable across hosts)
                    # before touching the local cache, then run the normal
                    # build_pool -> local speed test -> 表2/3 path.
                    table_nodes = (load_pipeline_source_nodes(
                        client, log, source_name=SOURCE_NAMES[index])
                        if client is not None else [])
                    if table_nodes:
                        log.info(
                            f"source#{index} nodes_from_pipeline nodes={len(table_nodes)} "
                            f"original={result.error or 'fetch_failed'}"
                        )
                        result.nodes = table_nodes
                        result.result = "总表"
                        result.error = ""
                        write_source_cache(index, table_nodes, log,
                                           cache_dir=args.source_cache_dir,
                                           guard_tokens=())
                    elif result.result == "失败" and result.error != "url_missing":
                        apply_source_cache(result, cache_read_paths[index], log)
            elif index == 4:
                # 西瓜加速 has no subscription URL: its live node list is the
                # provider pipeline's 「节点测速总表」 (app extraction).  表2 is
                # the node database, so every usable 西瓜 node belongs here.
                # url_missing from collect_source is expected; the local cache
                # is only the last-known-good fallback.
                pipeline_nodes = load_pipeline_source_nodes(client, log)
                if pipeline_nodes:
                    result.nodes = pipeline_nodes
                    result.result = "总表"
                    result.error = ""
                    write_source_cache(index, pipeline_nodes, log,
                                       cache_dir=args.source_cache_dir,
                                       guard_tokens=())
                else:
                    apply_source_cache(result, cache_read_paths[4], log)
            page_urls = parse_page_urls(sources_env, index)
            result.page_urls = page_urls
            result.page_url = page_urls[0] if page_urls else ""
            if not page_urls:
                result.page_reach = "未配置"
                result.page_http = 0
                result.page_delay_ms = 0
                log.info(
                    f"source#{index} page_probe status=0 class=unconfigured "
                    f"delay_ms=0 reach=未配置"
                )
            else:
                # First pass: try each URL via fetch_proxy with browser Chrome UA.
                found = False
                last_status, last_delay, last_class = 0, 0, "network_error"
                for page_url in page_urls:
                    reach, page_status, page_delay, page_class = probe_page(
                        page_url, PAGE_PROBE_UA, page_timeout, args.fetch_proxy
                    )
                    last_status, last_delay, last_class = page_status, page_delay, page_class
                    # TLS/urllib failure is fine — node delay is authoritative later.
                    log.info(
                        f"source#{index} page_probe status={page_status} class={page_class} "
                        f"delay_ms={page_delay} reach={reach} urls={len(page_urls)}"
                    )
                    if reach == "可达":
                        result.page_url = page_url
                        result.page_reach = "可达"
                        result.page_http = page_status
                        result.page_delay_ms = page_delay
                        found = True
                        break
                if not found:
                    result.page_reach = "不可达"
                    result.page_http = last_status
                    result.page_delay_ms = last_delay
            results.append(result)

        # --- source 1 cache fallback ------------------------------------
        first = next((r for r in results if r.index == 1), None)
        if first is not None and first.result == "失败":
            cache_paths = args.source1_cache or [
                r"C:\mihomo\sub1_check.txt",
                r"C:\mihomo\providers\sub1-cache.yaml",
                r"C:\mihomo\providers\sub1_check.yaml",
                r"C:\mihomo\providers\source1.yaml",
                r"C:\mihomo\sub1_check.yaml",
                r"C:\mihomo\providers\sub1_check.txt",
            ]
            cached = load_cache_nodes(cache_paths, log)
            if cached:
                first.nodes = cached
                first.result = "缓存"
                first.error = (
                    f"{first.error or 'fetch_failed'}; using cache; "
                    f"缓存文件时间={cache_file_time(cache_paths)}"
                )

        if first is not None:
            # The source-1 supplement (Nextin/app exports) is exchanged through
            # the shared 「节点测速总表」 only: the host sync must not read the
            # pipeline's local nextin.yaml.  A failed table read degrades to the
            # subscription fetch plus source1 caches above.
            extra = (load_pipeline_source_nodes(client, log, source_name=PIPELINE_SOURCE1_NAME)
                     if client is not None else [])
            if extra:
                log.info(f"source1 supplement source=总表 nodes={len(extra)}")
                if not first.nodes:
                    first.result = "缓存"
                first.nodes = convert_sub.merge_proxies(first.nodes + extra)

        # Publish fresh subscription metadata before the slow probe phase.
        # An omitted alive count means this snapshot has not been measured.
        early_source_records = None
        if not args.dry_run and not args.speedtest_write and not args.no_speedtest:
            source_table_id = (tables.get("sources") or {}).get("table_id")
            if not source_table_id:
                raise SyncError("api_error", "missing_table_id:sources")
            early_source_records = build_source_records(results, sync_ms)
            for record in early_source_records:
                record["fields"].pop("存活数", None)
            with hold_writer_lock(log, args.lock_file):
                count = upsert_records(client, source_table_id, early_source_records, log,
                                    table_key="sources", row_key=_source_row_key)["created"]
                count += 0  # updates are not creates; keep the historical metric
            log.info(f"table sources rows={count} phase=subscription_fetched")

        # --- pool + speed test ------------------------------------------
        align_source4_names(results, args.config, log)
        pool = build_pool(results, log=log)
        if args.limit and len(pool) > args.limit:
            pool = pool[: args.limit]
        log.info(f"pool nodes={len(pool)}")

        def backfill_source_delays(measured_delays):
            by_endpoint = {
                (node.get("type"), node.get("server"), node.get("port")):
                    measured_delays.get(node["name"])
                for node, _ in pool
            }
            for result in results:
                for node in result.nodes:
                    key = (node.get("type"), node.get("server"), node.get("port"))
                    if key in by_endpoint:
                        node["_delay"] = by_endpoint[key]

        published_measured_sources = None

        def publish_measured_sources(measured_delays):
            nonlocal published_measured_sources
            backfill_source_delays(measured_delays)
            records = build_source_records(results, sync_ms)
            try:
                with hold_writer_lock(log, args.lock_file):
                    counts = upsert_records(client, source_table_id, records, log,
                                        table_key="sources", row_key=_source_row_key)
                    count = counts["created"] + counts["updated"]
            except SyncError as exc:
                log.warn(f"table sources early measured write failed class={exc.kind}")
                return
            published_measured_sources = records
            log.info(f"table sources rows={count} phase=speedtest_measured")

        delays: dict[str, int | None] = {}
        chatgpt_delays: dict[str, int | None] = {}
        openai_delays: dict[str, int | None] = {}
        regions: dict[str, str] = {}
        speedtest_ran = False
        if not pool:
            log.info("speedtest skipped reason=empty_pool")
        elif args.no_speedtest:
            # Page-probe / quick runs must NOT wipe table2/table3 delays.
            log.info("speedtest skipped reason=--no-speedtest")
        else:
            names = [node["name"] for node, _ in pool]
            proxies = [{k: v for k, v in node.items() if not k.startswith("_")} for node, _ in pool]
            source_of = {node["name"]: source for node, source in pool}
            log.info(f"speedtest enter mode=isolated nodes={len(names)}")
            try:
                isolated_result = test_isolated(
                    args.core, names, proxies, args.mixed_port,
                    args.controller_port, args.target, args.timeout_ms,
                    args.workers, log,
                    source_of=source_of, ipinfo_skip_dead=args.ipinfo_skip_dead,
                    ipinfo_budget_s=args.ipinfo_budget_s,
                    ipinfo_dead_max=args.ipinfo_dead_max,
                    include_reachability=True,
                    on_delays=publish_measured_sources if early_source_records is not None else None,
                )
                delays, regions = isolated_result[:2]
                if len(isolated_result) >= 4:
                    chatgpt_delays, openai_delays = isolated_result[2:4]
                log.info(f"speedtest isolated done tested={len(delays)}")
                speedtest_ran = True
            except SyncError as exc:
                log.warn(f"speedtest isolated failed class={exc.kind}; trying live controller")
                live_env = read_env_file(args.live_env)
                token = (live_env.get("SECRET") or "").strip() or None
                try:
                    log.info(f"speedtest enter mode=live nodes={len(names)}")
                    live_result = test_live(
                        args.live_controller, token, names, args.target,
                        args.timeout_ms, args.workers, log,
                        include_reachability=True,
                    )
                    delays = live_result[0]
                    if len(live_result) >= 3:
                        chatgpt_delays, openai_delays = live_result[1:3]
                    log.info(f"speedtest live done tested={len(delays)}")
                    regions = {name: "未知" for name in names}
                    log.warn("ipinfo skipped reason=live_fallback_no_group_switch")
                    speedtest_ran = True
                except SyncError as live_exc:
                    log.error(f"speedtest unavailable class={live_exc.kind}")
                    delays = {}
                    chatgpt_delays = {}
                    openai_delays = {}
                    regions = {}
        for node, _ in pool:
            node["_delay"] = delays.get(node["name"])

        # Backfill delays onto each source's own node list so 表1「存活数」 matches 表2.
        backfill_source_delays(delays)
        for result in results:
            log.info(
                f"source#{result.index} measured nodes={len(result.nodes)} "
                f"alive={result.alive} cache={str(result.result == '缓存').lower()}"
            )

        # --- page probe node retry (read-only delay API; no group switch) ---
        unreachable = [
            result for result in results
            if result.page_reach == "不可达" and (result.page_url or "").strip()
        ]
        if unreachable:
            live_env = read_env_file(args.live_env)
            node_token = (live_env.get("SECRET") or "").strip() or None
            live_names = list_live_leaf_names(args.live_controller, node_token, log)
            # Per-node delay budget: 5–8s; keep total page-retry under ~2 minutes.
            node_timeout_ms = min(8000, max(5000, int(args.timeout_ms)))
            per_source_budget = 40.0  # ~2 min total across 3 sources
            # Prefer AUTO-FOREIGN (url-test, page domains route there): "now" first, then members.
            auto_foreign_preferred: list[str] = []
            try:
                headers = {"Authorization": f"Bearer {node_token}"} if node_token else {}
                req = urllib.request.Request(
                    f"{args.live_controller.rstrip('/')}/proxies/AUTO-FOREIGN", headers=headers
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    af_group = json.loads(resp.read().decode("utf-8", "replace"))
                now = af_group.get("now")
                all_members = [m for m in (af_group.get("all") or []) if isinstance(m, str)]
                if now and now in all_members:
                    auto_foreign_preferred = [now] + [m for m in all_members if m != now]
                else:
                    auto_foreign_preferred = all_members
                # Drop nested group names from preferred.
                live_set = set(live_names)
                auto_foreign_preferred = [m for m in auto_foreign_preferred if m in live_set]
                log.info(f"page_probe_nodes prefer_group=AUTO-FOREIGN count={len(auto_foreign_preferred)}")
            except Exception:
                log.warn("page_probe_nodes AUTO-FOREIGN prefer unavailable")

            for result in unreachable:
                url_chain = result.page_urls or ([result.page_url] if result.page_url else [])
                candidates = pick_page_probe_candidates(
                    result, live_names, delays, limit=12, preferred_names=auto_foreign_preferred
                )
                # Split budget across remaining URLs so backups still get TW/US slots.
                per_url_budget = max(12.0, per_source_budget / max(1, len(url_chain)))
                total_tried = 0
                succeeded = False
                for page_url in url_chain:
                    ok, delay_ms, node_name, tried = probe_page_via_nodes(
                        args.live_controller,
                        node_token,
                        page_url,
                        candidates,
                        node_timeout_ms,
                        log,
                        budget_s=per_url_budget,
                    )
                    total_tried += tried
                    if ok and node_name:
                        result.page_url = page_url
                        result.page_reach = "可达"
                        result.page_delay_ms = delay_ms
                        # Keep first-pass HTTP status (or 0).
                        log.info(
                            f"source#{result.index} page_probe status={result.page_http} "
                            f"class=node_ok delay_ms={delay_ms} reach=可达 "
                            f"node={node_name} tried={tried} total_tried={total_tried}"
                        )
                        succeeded = True
                        break
                if not succeeded:
                    log.info(
                        f"source#{result.index} page_probe status={result.page_http} "
                        f"class=node_fail delay_ms={result.page_delay_ms} "
                        f"reach=不可达 tried={total_tried} urls={len(url_chain)}"
                    )

        # --- records -----------------------------------------------------
        streaks: dict[str, int] = {}
        current_passed: dict[str, bool] = {}
        next_gpt_history: dict | None = None
        if speedtest_ran:
            names = [node["name"] for node, _source in pool]
            old_gpt_history = load_gpt_history(args.gpt_history_file, log)
            streaks, current_passed, next_gpt_history = advance_gpt_history(
                names, chatgpt_delays, openai_delays, sync_ms, old_gpt_history
            )
            both_ok = sum(1 for value in current_passed.values() if value)
            qualified = sum(
                1 for name, value in current_passed.items()
                if value and streaks.get(name, 0) >= GPT_REQUIRED_CONSECUTIVE
            )
            log.info(
                f"gpt_gate current_both_ok={both_ok} qualified={qualified} "
                f"required={GPT_REQUIRED_CONSECUTIVE}"
            )
        source_records = build_source_records(results, sync_ms)
        node_records = build_node_records(
            pool, delays, args.target, sync_ms, regions,
            chatgpt_delays, openai_delays,
        )
        if node_records:
            sample_fields = node_records[0].get("fields") or {}
            if sample_fields:
                log.info(
                    "table2 sample "
                    f"delay_ms={sample_fields.get('延迟ms', -1)} "
                    f"chatgpt_ms={sample_fields.get('chatgpt延迟ms', -1)} "
                    f"openai_ms={sample_fields.get('openai延迟ms', -1)}"
                )
        groups = load_group_members(args.config, log)
        region_records = build_region_records(
            pool, delays, groups, sync_ms, regions, current_passed, streaks
        )
        node_rows = len(node_records)
        region_rows = len(region_records)
        alive_total = sum(1 for _, d in delays.items() if d)
        log.info(f"rows sources={len(source_records)} nodes={node_rows} regions={region_rows} "
                 f"alive={alive_total}")

        if args.dry_run:
            log.info("dry run: no write")
            print_summary(tables, str(Path(__file__).resolve()), results, node_rows, region_rows, "")
            return recorder.finish(0, "ok")

        # --- write -------------------------------------------------------
        write_keys = select_write_keys(
            speedtest_ran, args.speedtest_write,
            source_records, node_records, region_records,
        )
        if (early_source_records is not None and not speedtest_ran
                or published_measured_sources == source_records):
            write_keys = [(key, records) for key, records in write_keys if key != "sources"]
        selected = {key for key, _ in write_keys}
        skipped = [key for key in WRITE_TABLE_KEYS if key not in selected]
        log.info(f"table write mode={'speedtest_write' if args.speedtest_write else 'sync'} "
                 f"selected={','.join(key for key, _ in write_keys) or 'none'} "
                 f"skipped={','.join(skipped) or 'none'}")
        if not speedtest_ran and any(key in skipped for key in ("nodes", "gpt_regions")):
            log.info(
                "table write skip keys=nodes,gpt_regions "
                "reason=speedtest_not_run (preserve last delays)"
            )
        if args.speedtest_write and "sources" in skipped:
            log.info(
                "table write skip keys=sources "
                "reason=speedtest_write_mode (表1 owned by the sync entrypoint)"
            )
        with hold_writer_lock(log, args.lock_file):
            for key, records in write_keys:
                table_id = (tables.get(key) or {}).get("table_id")
                if not table_id:
                    raise SyncError("api_error", f"missing_table_id:{key}")
                # The per-record builders own the tombstone clock
                # (valid-rate rounds only); no blanket stamping here.
                counts = upsert_records(client, table_id, records, log, table_key=key)
                count = counts["created"] + counts["updated"]
                log.info(f"table {key} rows={count}")

        if next_gpt_history is not None:
            save_gpt_history(args.gpt_history_file, next_gpt_history, log)

        log.info("sync ok")
        print_summary(tables, str(Path(__file__).resolve()), results, node_rows, region_rows, "")
        return recorder.finish(0, "ok")

    except SyncError as exc:
        error = exc.kind
        log.error(f"sync failed class={exc.kind} detail={exc.detail}")
        print_summary(tables, str(Path(__file__).resolve()), results, node_rows, region_rows, error)
        if exc.kind == "lock_busy":
            return recorder.finish(1, "lock_busy", exc.detail or exc.kind)
        return recorder.finish(1, "error", exc.kind)
    except Exception as exc:  # pragma: no cover - defensive
        error = type(exc).__name__.lower()
        winerror = getattr(exc, "winerror", None)
        extra = f" winerror={winerror}" if winerror is not None else ""
        log.error(f"sync failed class={error}{extra}")

    print_summary(tables, str(Path(__file__).resolve()), results, node_rows, region_rows, error)
    return recorder.finish(1, "error", error or "unknown")


if __name__ == "__main__":
    raise SystemExit(main())
