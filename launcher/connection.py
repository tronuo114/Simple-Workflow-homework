"""连接可用性探测辅助：汇总配置并调用统一探针。

从 ``panel.py`` 拆出的纯逻辑部分，便于单测与复用：
- ``build_probe_config``：合并 ``config/agents.json`` + ``.env`` + 环境变量；
- ``probe_endpoint``：复用 ``core.providers.probe_endpoint`` 发极小请求。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Mapping


def build_probe_config(
    home: Path,
    env_file: Mapping[str, str],
    environ: Mapping[str, str] | None = None,
) -> Dict[str, Any]:
    """汇总探测所需的 api_key / base_url / model。"""
    env = os.environ if environ is None else environ
    cfg: Dict[str, Any] = {
        "provider": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    }
    path = Path(home) / "config" / "agents.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except (OSError, json.JSONDecodeError):
            pass
    for field, env_name in (
        ("model", "AGENT_MODEL"),
        ("base_url", "AGENT_BASE_URL"),
        ("provider", "AGENT_PROVIDER"),
    ):
        value = env.get(env_name) or env_file.get(env_name)
        if value:
            cfg[field] = value
    key_env = str(cfg.get("api_key_env") or "AGENT_API_KEY")
    cfg["api_key"] = (
        env.get(key_env) or env_file.get(key_env) or cfg.get("api_key", "")
    )
    return cfg


def probe_endpoint(config: Dict[str, Any], timeout: int = 8) -> Dict[str, Any]:
    """发一次极小请求探测端点（实现复用 core.providers）。"""
    from core.providers import probe_endpoint as _probe

    return _probe(config, timeout=timeout)


__all__ = ["build_probe_config", "probe_endpoint"]
