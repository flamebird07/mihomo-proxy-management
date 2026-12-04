"""Small in-memory data types used across the pipeline."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional


def node_config_key(fields: dict) -> Optional[str]:
    """Match the collector's configuration identity without importing it."""
    raw = fields.get("节点配置JSON")
    if isinstance(raw, list):
        raw = "".join(str(item.get("text", "")) for item in raw if isinstance(item, dict))
    try:
        config = raw if isinstance(raw, dict) else json.loads(raw)
        if not isinstance(config, dict):
            return None
        return json.dumps({key: value for key, value in config.items() if key != "name"},
                          sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return None


@dataclass
class NodeEntry:
    """One node read from the 「节点测速总表」 table.

    ``name`` is the node name and part of the identity key (source, name).
    ``source_number`` is the numeric source id (1飞兔/2CoffeeCloud/3西瓜加速)
    written by node_provider; it is preserved verbatim.
    ``probe_name`` is unique inside this run so that two sources offering the
    same node name do not collide in the temporary core.
    ``config`` is the full mihomo proxy dict (lossless provenance).
    """

    name: str
    source: str
    config: Dict[str, Any]
    probe_name: str
    source_number: int = 0

    @property
    def config_identity(self) -> tuple[str, str, Optional[str]]:
        return (*self.identity, node_config_key({"节点配置JSON": self.config}))

    @property
    def identity(self) -> tuple[str, str]:
        return (self.source, self.name)


@dataclass
class NodeEvaluation:
    entry: NodeEntry
    delay_ms: Optional[int]
    chatgpt_ms: Optional[int]
    openai_ms: Optional[int]
    actual_area: str
    region_group: str
    passed: bool
    streak: int

    @property
    def gpt_available(self) -> bool:
        return self.passed and self.streak >= 2
