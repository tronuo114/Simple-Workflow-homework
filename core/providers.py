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

#: 服务端错误体里表示「余额 / 预算 / 额度不足」的关键词（各家措辞不同）。
QUOTA_KEYWORDS = (
    "insufficient_quota", "insufficient quota", "exceeded your current quota",
    "quota", "balance", "billing", "credit", "payment", "余额", "额度", "预算", "欠费",
)


def _looks_like_budget_error(text: str) -> bool:
    low = (text or "").lower()
    return any(keyword in low for keyword in QUOTA_KEYWORDS)


def explain_http_error(status_code: int, text: str = "") -> str:
    """把 HTTP 错误码 + 响应体翻译成用户能直接行动的中文原因。"""
    body = (text or "").strip()
    snippet = body[:300]
    if status_code in (401, 403):
        return f"鉴权失败(HTTP {status_code})：检查 AGENT_API_KEY / base_url" + (
            f"（服务端：{snippet}）" if snippet else ""
        )
    if status_code == 402 or _looks_like_budget_error(body):
        return "余额/预算不足(HTTP 402)：账户额度已用完，请充值或更换有额度的 API Key / 模型" + (
            f"（服务端：{snippet}）" if snippet else ""
        )
    if status_code == 429:
        return "请求限流(HTTP 429)：请求过于频繁，请稍后重试" + (
            f"（服务端：{snippet}）" if snippet else ""
        )
    if status_code == 404:
        return "端点或模型不存在(HTTP 404)：检查 base_url 是否带 /v1、模型名是否正确" + (
            f"（服务端：{snippet}）" if snippet else ""
        )
    if status_code == 400:
        return "请求被拒绝(HTTP 400)：检查模型是否支持当前调用方式/参数" + (
            f"（服务端：{snippet}）" if snippet else ""
        )
    if 500 <= status_code < 600:
        return f"服务端临时故障(HTTP {status_code})：稍后重试或检查服务商状态" + (
            f"（服务端：{snippet}）" if snippet else ""
        )
    return f"HTTP {status_code}: {snippet}"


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
                    raise LLMError(explain_http_error(resp.status_code, resp.text))
                err = LLMError(explain_http_error(resp.status_code, resp.text))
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
            "text": (resp.text or "")[:300],
        }
    except Exception as exc:  # noqa: BLE001 - 网络异常统一返回给调用方展示
        return {
            "ok": False,
            "status_code": None,
            "elapsed": round(time.time() - started, 2),
            "error": f"{type(exc).__name__}: {exc}",
        }


def classify_probe(result: Dict[str, Any]) -> Dict[str, Any]:
    """把 ``probe_endpoint`` 结果归类成稳定的可用性状态。

    返回 ``{state, reason, label, detail, hint}``：
    - ``state``：``online`` / ``offline``（供面板选颜色与主状态）；
    - ``reason``：``ok / network / auth / budget / rate_limit / endpoint / bad_request / server / http``；
    - ``label`` / ``detail``：直接展示给用户的中文短标签；
    - ``hint``：下一步该做什么。
    """
    if result.get("ok"):
        return {
            "state": "online", "reason": "ok", "label": "在线",
            "detail": "模型可用", "hint": "",
        }
    status = result.get("status_code")
    text = str(result.get("text") or result.get("error") or "")
    if status is None:
        return {
            "state": "offline", "reason": "network", "label": "离线",
            "detail": "网络不可达", "hint": "检查网络/代理，或 /base 端点是否可访问",
        }
    if status in (401, 403):
        return {
            "state": "offline", "reason": "auth", "label": "离线",
            "detail": "鉴权失败", "hint": "Key 无效或无权限：重新 /bind 绑定，或检查模型权限",
        }
    if status == 402 or _looks_like_budget_error(text):
        return {
            "state": "offline", "reason": "budget", "label": "离线",
            "detail": "余额/预算不足", "hint": "账户余额或额度已用完：请充值，或 /bind 更换有额度的 Key / /model 换模型",
        }
    if status == 429:
        return {
            "state": "offline", "reason": "rate_limit", "label": "离线",
            "detail": "请求限流", "hint": "请求过于频繁：稍等片刻再点 ↻ 重测，或降低调用频率",
        }
    if status == 404:
        return {
            "state": "offline", "reason": "endpoint", "label": "离线",
            "detail": "端点/模型不存在", "hint": "检查 /base 是否包含 /v1、/model 名字是否正确",
        }
    if status == 400:
        return {
            "state": "offline", "reason": "bad_request", "label": "离线",
            "detail": "请求被拒绝", "hint": "检查模型是否支持当前调用方式/参数，或换一个模型",
        }
    if 500 <= status < 600:
        return {
            "state": "offline", "reason": "server", "label": "离线",
            "detail": f"服务端故障(HTTP {status})", "hint": "服务商临时故障：稍后重试，或检查服务商状态",
        }
    return {
        "state": "offline", "reason": "http", "label": "离线",
        "detail": f"HTTP {status}", "hint": "检查 /base、/model 与账户状态",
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
    "QUOTA_KEYWORDS",
    "RETRYABLE_STATUS",
    "available_providers",
    "classify_probe",
    "create_provider",
    "explain_http_error",
    "probe_endpoint",
    "register_provider",
]
