"""LLM 客户端：配置加载 + 解析容错 + 调用日志（provider 实现见 ``core.providers``）。

设计要点
--------
* **接口可换**：编排器只依赖 ``chat`` / ``chat_json`` / ``chat_code``，
  底层通过 ``provider`` 配置切换（``mock`` / ``openai`` / 注册的自定义 provider）。
* **按 Agent 配参**：三个 Agent 的温度/上限分开配，审查 Agent 用 0 温度保证结论稳定。
* **离线可跑**：``provider=mock`` 时按 ``mock/`` 下的脚本返回内容。
* **厂商协议隔离**：HTTP 调用、重试、鉴权都收在 ``core/providers.py``。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.paths import app_root
from core.providers import (  # noqa: F401 - 兼容旧的导入路径
    LLMError,
    MockProvider,
    OpenAICompatibleProvider,
    Provider,
    available_providers,
    create_provider,
    register_provider,
)

PROJECT_ROOT = app_root()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "agents.json"
ENV_FILE = PROJECT_ROOT / ".env"


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def _read_env_file(path: Path) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def load_config(path: Optional[Path] = None, overrides: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """读取配置：文件 → .env → 环境变量 → 命令行覆盖，后者优先。"""
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if cfg_path.is_file():
        cfg: Dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
    else:
        cfg = {"provider": "mock", "agents": {}, "limits": {"max_rounds": 3}}

    file_env = _read_env_file(ENV_FILE)
    env = {**file_env, **os.environ}

    mapping = {
        "provider": "AGENT_PROVIDER",
        "base_url": "AGENT_BASE_URL",
        "model": "AGENT_MODEL",
        "temperature": "AGENT_TEMPERATURE",
        "max_tokens": "AGENT_MAX_TOKENS",
    }
    for key, env_name in mapping.items():
        if env.get(env_name):
            cfg[key] = env[env_name]

    if overrides:
        for k, v in overrides.items():
            if v is not None and v != "":
                cfg[k] = v

    cfg.setdefault("provider", "mock")
    cfg.setdefault("base_url", "https://api.deepseek.com/v1")
    cfg.setdefault("model", "deepseek-chat")
    cfg.setdefault("temperature", 0.2)
    cfg.setdefault("max_tokens", 4096)
    cfg.setdefault("timeout", 120)
    cfg.setdefault("retries", 2)
    cfg.setdefault("agents", {})
    cfg.setdefault("limits", {"max_rounds": 3})

    key_env = cfg.get("api_key_env", "AGENT_API_KEY")
    cfg["api_key"] = env.get(key_env, "") or cfg.get("api_key", "")
    cfg["_root"] = str(PROJECT_ROOT)
    return cfg


def extract_json(text: str) -> Dict[str, Any]:
    """从模型输出里抠出第一个 JSON 对象（容忍 ```json 围栏和前后废话）。"""
    if not text:
        raise LLMError("模型返回为空")
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    candidates = fenced + [text]
    decoder = json.JSONDecoder()
    for blob in candidates:
        blob = blob.strip()
        start = blob.find("{")
        while start != -1:
            try:
                obj, _ = decoder.raw_decode(blob[start:])
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass
            start = blob.find("{", start + 1)
    raise LLMError(f"无法从输出中解析 JSON：{text[:200]}")


def extract_code(text: str) -> str:
    """从模型输出里抠出 Python 代码（优先带 python 标记的围栏）。"""
    if not text:
        raise LLMError("模型返回为空")
    m = re.search(r"```(?:python|py)\s*\n(.*?)```", text, flags=re.S | re.I)
    if m:
        return m.group(1).rstrip() + "\n"
    m = re.search(r"```\s*\n(.*?)```", text, flags=re.S)
    if m:
        return m.group(1).rstrip() + "\n"
    if "class " in text or "def " in text:
        return text.strip() + "\n"
    raise LLMError(f"输出里找不到代码块：{text[:200]}")


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
@dataclass
class LLMClient:
    config: Dict[str, Any]
    mock_root: Optional[Path] = None
    verbose: bool = False
    _calls: List[Dict[str, Any]] = field(default_factory=list)
    _provider: Optional[Provider] = None

    def __post_init__(self) -> None:
        self._provider = create_provider(self.config, mock_root=self.mock_root)

    # -- 参数 --------------------------------------------------------------- #
    @property
    def provider(self) -> str:
        return self._provider.name if self._provider is not None else str(self.config.get("provider", "mock")).lower()

    def agent_settings(self, agent: str) -> Dict[str, Any]:
        if hasattr(self._provider, "agent_settings"):
            return self._provider.agent_settings(agent)  # type: ignore[union-attr]
        base = {
            "model": self.config.get("model"),
            "temperature": self.config.get("temperature", 0.2),
            "max_tokens": self.config.get("max_tokens", 4096),
        }
        base.update(self.config.get("agents", {}).get(agent, {}) or {})
        return base

    # -- 调用 --------------------------------------------------------------- #
    def chat(self, agent: str, system: str, user: str, *, json_mode: bool = False) -> str:
        assert self._provider is not None
        try:
            text = self._provider.complete(agent, system, user, json_mode=json_mode)
        except Exception:
            self._calls.append({"agent": agent, "provider": self.provider, "ok": False})
            raise
        meta = dict(getattr(self._provider, "last_meta", {}) or {})
        self._calls.append({
            "agent": agent,
            "provider": self.provider,
            "chars": len(text),
            "ok": True,
            **meta,
        })
        return text

    def chat_json(self, agent: str, system: str, user: str) -> Dict[str, Any]:
        return extract_json(self.chat(agent, system, user, json_mode=True))

    def chat_code(self, agent: str, system: str, user: str) -> str:
        return extract_code(self.chat(agent, system, user))

    @property
    def call_log(self) -> List[Dict[str, Any]]:
        return list(self._calls)


__all__ = [
    "LLMClient",
    "LLMError",
    "MockProvider",
    "OpenAICompatibleProvider",
    "Provider",
    "available_providers",
    "create_provider",
    "register_provider",
    "extract_json",
    "extract_code",
    "load_config",
]
