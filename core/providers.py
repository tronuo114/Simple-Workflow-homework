"""模型 Provider 抽象与实现（参照 Olympus providers 隔离思路）。

编排器与 Agent 只依赖 ``Provider.complete(...) -> str`` 这一条窄接口：
- ``MockProvider``：按 ``mock/`` 下脚本返回内容，离线演示用；
- ``OpenAICompatibleProvider``：OpenAI 兼容 ``/chat/completions`` HTTP 实现。

厂商协议（requests 调用、重试、鉴权）全部收在这里，``core/llm_client.py``
只做配置加载、解析容错与调用日志。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol

import requests

from core.paths import app_root

PROJECT_ROOT = app_root()


class LLMError(RuntimeError):
    """模型调用失败（网络、鉴权、返回格式异常）。"""


#: 值得重试的 HTTP 状态码；其余 4xx（400/404/422 等）立即失败，避免无意义重试。
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 522, 524})


class Provider(Protocol):
    """Agent/LLMClient 依赖的最小模型接口。"""

    name: str

    def complete(
        self, agent: str, system: str, user: str, *, json_mode: bool = False
    ) -> str:  # pragma: no cover - 协议声明
        ...


# --------------------------------------------------------------------------- #
# mock provider：脚本化场景
# --------------------------------------------------------------------------- #
class MockProvider:
    """离线演示 provider。

    按「第几次调用」返回 ``mock/`` 下预设的文件，模拟一轮真实的
    编码 → 审查打回 → 修复 → 审查通过 的过程。
    """

    name = "mock"

    # (agent, 第几次调用) -> mock 文件名
    SCRIPT = {
        ("coder", 1): ("coder_r1.py", "draft"),
        ("reviewer", 1): ("reviewer_r1.json", "review"),
        ("fixer", 1): ("fixer_r1.py", "final"),
        ("reviewer", 2): ("reviewer_r2.json", "review"),
    }

    def __init__(self, root: Path):
        self.root = Path(root)
        self.calls: Dict[str, int] = {}
        self._lock = threading.Lock()
        self.last_meta: Dict[str, Any] = {}

    def complete(
        self, agent: str, system: str, user: str, *, json_mode: bool = False
    ) -> str:
        with self._lock:
            count = self.calls.get(agent, 0) + 1
            self.calls[agent] = count
        name, kind = self.SCRIPT.get((agent, count), (None, None))

        if name is None:
            # 脚本用完之后：审查类 Agent（含并行的安全审查）一律放行，
            # 编码/修复返回上一份可用代码
            if "review" in agent:
                return json.dumps(
                    {"approved": True, "score": 90, "issues": [],
                     "summary": "脚本场景已结束，按已通过处理。"},
                    ensure_ascii=False,
                )
            name, kind = "fixer_r1.py", "final"

        path = self.root / name
        if not path.is_file():
            raise LLMError(f"mock 脚本文件缺失：{path}")
        body = path.read_text(encoding="utf-8")

        if kind == "review":
            return body
        return f"```python\n{body.rstrip()}\n```\n\n（mock provider 输出，来自 {name}）"


# --------------------------------------------------------------------------- #
# OpenAI 兼容 provider
# --------------------------------------------------------------------------- #
class OpenAICompatibleProvider:
    """标准 ``/chat/completions`` + requests 的 HTTP 实现。"""

    name = "openai"

    def __init__(
        self,
        config: Dict[str, Any],
        *,
        session: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._session = session or requests
        self._sleep = sleep
        self.last_meta: Dict[str, Any] = {}

    def agent_settings(self, agent: str) -> Dict[str, Any]:
        base = {
            "model": self.config.get("model"),
            "temperature": self.config.get("temperature", 0.2),
            "max_tokens": self.config.get("max_tokens", 4096),
        }
        base.update(self.config.get("agents", {}).get(agent, {}) or {})
        return base

    def complete(
        self, agent: str, system: str, user: str, *, json_mode: bool = False
    ) -> str:
        settings = self.agent_settings(agent)
        url = str(self.config["base_url"]).rstrip("/") + "/chat/completions"
        payload: Dict[str, Any] = {
            "model": settings["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": settings["temperature"],
            "max_tokens": settings["max_tokens"],
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        api_key = self.config.get("api_key", "")
        if not api_key:
            raise LLMError(
                "缺少 API Key：在 .env 里设置 AGENT_API_KEY，或改用 --mock 离线模式"
            )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        retries = int(self.config.get("retries", 2))
        timeout = int(self.config.get("timeout", 120))
        last_err: Optional[Exception] = None
        started = time.time()
        for attempt in range(1, retries + 2):
            try:
                resp = self._session.post(url, json=payload, headers=headers, timeout=timeout)
                if resp.status_code == 200:
                    data = resp.json()
                    text = data["choices"][0]["message"]["content"]
                    self.last_meta = {
                        "model": settings["model"],
                        "latency": round(time.time() - started, 2),
                        "usage": data.get("usage", {}),
                    }
                    return text
                if resp.status_code in (401, 403):
                    raise LLMError(f"鉴权失败({resp.status_code})：检查 AGENT_API_KEY / base_url")
                err = LLMError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                if resp.status_code not in RETRYABLE_STATUS:
                    raise err
                last_err = err
            except requests.RequestException as exc:
                last_err = exc
            if attempt <= retries:
                self._sleep(1.5 * attempt)
        raise LLMError(f"调用 {agent} 失败（重试 {retries} 次）：{last_err}")


# --------------------------------------------------------------------------- #
# 注册表 / 工厂
# --------------------------------------------------------------------------- #
ProviderFactory = Callable[..., Provider]

_PROVIDERS: Dict[str, ProviderFactory] = {}


def register_provider(name: str, factory: ProviderFactory) -> None:
    """注册（或覆盖）一个 provider 工厂。"""
    if not name:
        raise ValueError("provider 名不能为空")
    _PROVIDERS[name] = factory


def available_providers() -> list:
    return sorted(_PROVIDERS)


def create_provider(
    config: Dict[str, Any],
    *,
    mock_root: Optional[Path] = None,
    session: Any = None,
) -> Provider:
    """按配置里的 ``provider`` 字段构造 provider；未知名字直接报错。"""
    name = str(config.get("provider", "mock")).lower()
    try:
        factory = _PROVIDERS[name]
    except KeyError as exc:
        raise LLMError(
            f"未知的模型 provider {name!r}；可用：{available_providers()}"
        ) from exc
    return factory(config, mock_root=mock_root, session=session)


def probe_endpoint(
    config: Dict[str, Any], *, session: Any = None, timeout: int = 20
) -> Dict[str, Any]:
    """发一次极小请求探测端点连通性（doctor ``/test`` 用，不经过重试循环）。

    返回 ``{ok, status_code, elapsed, text}`` 或 ``{ok: False, status_code: None, elapsed, error}``。
    """
    client = session or requests
    url = str(config.get("base_url", "")).rstrip("/") + "/chat/completions"
    payload = {
        "model": config.get("model"),
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
    }
    headers = {
        "Authorization": f"Bearer {config.get('api_key', '')}",
        "Content-Type": "application/json",
    }
    started = time.time()
    try:
        resp = client.post(url, json=payload, timeout=timeout, headers=headers)
        return {
            "ok": resp.status_code == 200,
            "status_code": resp.status_code,
            "elapsed": round(time.time() - started, 2),
            "text": (resp.text or "")[:160],
        }
    except Exception as exc:  # noqa: BLE001 - 网络异常统一返回给调用方展示
        return {
            "ok": False,
            "status_code": None,
            "elapsed": round(time.time() - started, 2),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _build_mock(config: Dict[str, Any], *, mock_root: Optional[Path] = None, session: Any = None) -> Provider:
    return MockProvider(mock_root or (PROJECT_ROOT / "mock"))


def _build_openai(config: Dict[str, Any], *, mock_root: Optional[Path] = None, session: Any = None) -> Provider:
    return OpenAICompatibleProvider(config, session=session)


register_provider("mock", _build_mock)
register_provider("openai", _build_openai)


__all__ = [
    "LLMError",
    "MockProvider",
    "OpenAICompatibleProvider",
    "Provider",
    "ProviderFactory",
    "RETRYABLE_STATUS",
    "available_providers",
    "create_provider",
    "probe_endpoint",
    "register_provider",
]
