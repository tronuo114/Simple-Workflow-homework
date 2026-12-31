"""本轮加固项的回归测试：验收契约化 / Provider 隔离 / 状态持久化。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.llm_client import LLMClient, LLMError, load_config  # noqa: E402
from core.providers import (  # noqa: E402
    OpenAICompatibleProvider,
    available_providers,
    classify_probe,
    create_provider,
    explain_http_error,
    probe_endpoint,
    register_provider,
)
from core.state import (  # noqa: E402
    IllegalTransition,
    Phase,
    StateStore,
    StateStoreError,
    WorkflowState,
)
from core.verify import static_check, verify_standalone  # noqa: E402
from workflow.task import Task  # noqa: E402


# --------------------------------------------------------------------------- #
# 验收契约化
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, status_code: int, data=None, text: str = "") -> None:
        self.status_code = status_code
        self._data = data or {}
        self.text = text

    def json(self):
        return self._data


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):  # noqa: A002
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_ttl_meta_declares_verify_contract() -> None:
    task = Task.load("ttl_cache")
    contract = task.verify_contract
    assert contract is not None
    assert contract["required_methods"] == ["get", "put", "__init__"]
    assert contract["require_lock"] is True
    assert contract["hot_methods"] == ["get", "put"]


def test_custom_contract_overrides_defaults() -> None:
    code = (
        "class Widget:\n"
        "    def __init__(self):\n"
        "        self.value = 1\n"
        "    def foo(self):\n"
        "        return self.value\n"
    )
    # 默认契约要求 get/put/锁 → 不通过
    assert static_check(code, class_name="Widget")["passed"] is False

    contract = {
        "required_methods": ["__init__", "foo"],
        "signatures": {"foo": 1},
        "require_lock": False,
        "forbid_hot_loops": False,
        "require_ordered_structure": False,
        "require_expiry_cleanup": False,
    }
    result = static_check(code, class_name="Widget", contract=contract)
    assert result["passed"] is True
    names = [c["name"] for c in result["checks"]]
    assert "foo 签名" in names
    assert "线程安全（锁）" not in names


def test_generic_check_when_class_name_empty() -> None:
    code = (
        "def add(a, b):\n"
        "    \"\"\"返回两个数之和，用于验证通用静态检查。\"\"\"\n"
        "    return a + b\n"
    )
    result = static_check(code, class_name="")
    assert result["passed"] is True
    assert result.get("generic") is True


def test_verify_standalone_accepts_contract() -> None:
    code = (
        "class Widget:\n"
        "    def __init__(self):\n"
        "        self.value = 1\n"
        "    def foo(self):\n"
        "        return self.value\n"
    )
    contract = {
        "required_methods": ["foo"],
        "signatures": {"foo": 1},
        "require_lock": False,
        "forbid_hot_loops": False,
        "require_ordered_structure": False,
        "require_expiry_cleanup": False,
    }
    result = verify_standalone(
        code, module_name="widget", class_name="Widget", test_files=None,
        run_tests_too=False, contract=contract,
    )
    assert result["passed"] is True


def test_from_prompt_adopts_verify_contract(tmp_path: Path) -> None:
    task = Task.from_prompt(
        "写一个带过期时间的 LRU 缓存 class TTLCache",
        task_id="chat-ttl",
        root=tmp_path / "chat-ttl",
    )
    assert task.meta.get("adopted_from") == "ttl_cache"
    assert task.verify_contract is not None
    assert "require_lock" in task.verify_contract


# --------------------------------------------------------------------------- #
# Provider 隔离
# --------------------------------------------------------------------------- #
def test_provider_registry_and_unknown_name() -> None:
    providers = available_providers()
    assert "mock" in providers and "openai" in providers
    with pytest.raises(LLMError) as ctx:
        create_provider({"provider": "does-not-exist"})
    assert "does-not-exist" in str(ctx.value)


def test_openai_provider_request_and_metadata() -> None:
    session = _FakeSession([
        _FakeResponse(200, {
            "choices": [{"message": {"content": "hello"}}],
            "usage": {"total_tokens": 9},
        })
    ])
    config = {
        "provider": "openai",
        "api_key": "sk-test",
        "base_url": "https://example.invalid/v1",
        "model": "demo-model",
        "timeout": 5,
        "retries": 0,
    }
    provider = OpenAICompatibleProvider(config, session=session)
    text = provider.complete("coder", "sys", "user", json_mode=True)

    assert text == "hello"
    call = session.calls[0]
    assert call["url"] == "https://example.invalid/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-test"
    assert call["json"]["response_format"] == {"type": "json_object"}
    assert call["json"]["messages"][0] == {"role": "system", "content": "sys"}
    assert provider.last_meta["usage"] == {"total_tokens": 9}


def test_openai_provider_auth_error_is_not_retried() -> None:
    session = _FakeSession([_FakeResponse(401, text="unauthorized")])
    config = {
        "provider": "openai",
        "api_key": "sk-bad",
        "base_url": "https://example.invalid/v1",
        "model": "demo-model",
        "retries": 3,
    }
    provider = OpenAICompatibleProvider(config, session=session, sleep=lambda _: None)
    with pytest.raises(LLMError) as ctx:
        provider.complete("coder", "sys", "user")
    assert "鉴权失败" in str(ctx.value)
    assert len(session.calls) == 1


def test_llm_client_uses_registered_provider() -> None:
    class ScriptedProvider:
        name = "scripted"
        last_meta = {}

        def __init__(self, config, **kwargs) -> None:
            self.config = config

        def complete(self, agent, system, user, *, json_mode=False) -> str:
            return "```python\nx = 1\n```"

    register_provider("scripted", ScriptedProvider)
    try:
        client = LLMClient({"provider": "scripted"})
        assert client.provider == "scripted"
        assert client.chat_code("coder", "sys", "user") == "x = 1\n"
        assert client.call_log[-1]["provider"] == "scripted"
        assert client.call_log[-1]["ok"] is True
    finally:
        from core import providers as providers_mod

        providers_mod._PROVIDERS.pop("scripted", None)


# --------------------------------------------------------------------------- #
# 状态持久化
# --------------------------------------------------------------------------- #
def test_state_load_corrupt_raises_actionable_error(tmp_path: Path) -> None:
    store = StateStore(tmp_path, "broken-run")
    store.state_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(StateStoreError) as ctx:
        store.load()
    message = str(ctx.value)
    assert "状态文件损坏" in message
    assert "--run-id" in message


def test_save_artifact_is_atomic_and_updates_latest(tmp_path: Path) -> None:
    store = StateStore(tmp_path, "artifact-run")
    path = store.save_artifact("x = 1\n", "v1-coder")
    assert path.read_text(encoding="utf-8") == "x = 1\n"
    assert (store.artifacts_dir / "latest.py").read_text(encoding="utf-8") == "x = 1\n"
    assert list(store.artifacts_dir.glob("*.tmp")) == []


def test_illegal_state_transition_rejected() -> None:
    state = WorkflowState(run_id="r", task_id="t", phase=Phase.APPROVED)
    with pytest.raises(IllegalTransition):
        state.transition(Phase.CODING)


# --------------------------------------------------------------------------- #
# Provider 重试分类 / doctor 探测 / DEC 原子写
# --------------------------------------------------------------------------- #
def _openai_config(**overrides):
    config = {
        "provider": "openai",
        "api_key": "sk-test",
        "base_url": "https://example.invalid/v1",
        "model": "demo-model",
        "timeout": 5,
        "retries": 3,
    }
    config.update(overrides)
    return config


def test_non_retryable_4xx_fails_fast() -> None:
    session = _FakeSession([_FakeResponse(400, text="bad request")])
    provider = OpenAICompatibleProvider(_openai_config(), session=session, sleep=lambda _: None)
    with pytest.raises(LLMError) as ctx:
        provider.complete("coder", "sys", "user")
    assert "HTTP 400" in str(ctx.value)
    assert len(session.calls) == 1


def test_retryable_5xx_is_retried_then_succeeds() -> None:
    session = _FakeSession([
        _FakeResponse(503, text="unavailable"),
        _FakeResponse(200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}),
    ])
    sleeps = []
    provider = OpenAICompatibleProvider(_openai_config(retries=2), session=session, sleep=sleeps.append)
    assert provider.complete("coder", "sys", "user") == "ok"
    assert len(session.calls) == 2
    assert sleeps == [1.5]


def test_probe_endpoint_success_and_network_error() -> None:
    session = _FakeSession([_FakeResponse(200, text="pong")])
    result = probe_endpoint(_openai_config(), session=session, timeout=3)
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["text"] == "pong"

    class _BoomSession:
        def post(self, *args, **kwargs):
            raise RuntimeError("network down")

    failed = probe_endpoint(_openai_config(), session=_BoomSession())
    assert failed["ok"] is False
    assert failed["status_code"] is None
    assert "network down" in failed["error"]


def test_classify_probe_covers_availability_reasons() -> None:
    cases = [
        ({"ok": True, "status_code": 200}, "online", "ok"),
        ({"ok": False, "status_code": None, "error": "timeout"}, "offline", "network"),
        ({"ok": False, "status_code": 401}, "offline", "auth"),
        ({"ok": False, "status_code": 403}, "offline", "auth"),
        ({"ok": False, "status_code": 402}, "offline", "budget"),
        ({"ok": False, "status_code": 400,
          "text": '{"error":{"message":"Insufficient Balance"}}'}, "offline", "budget"),
        ({"ok": False, "status_code": 429,
          "text": '{"error":{"code":"insufficient_quota"}}'}, "offline", "budget"),
        ({"ok": False, "status_code": 429, "text": "too many requests"}, "offline", "rate_limit"),
        ({"ok": False, "status_code": 404}, "offline", "endpoint"),
        ({"ok": False, "status_code": 400, "text": "bad tools"}, "offline", "bad_request"),
        ({"ok": False, "status_code": 503}, "offline", "server"),
    ]
    for result, state, reason in cases:
        verdict = classify_probe(result)
        assert verdict["state"] == state, result
        assert verdict["reason"] == reason, result
        assert verdict["label"] and verdict["detail"]
    assert "余额" in classify_probe({"ok": False, "status_code": 402})["hint"]


def test_explain_http_error_mentions_budget_and_limits() -> None:
    assert "余额/预算不足" in explain_http_error(402, "")
    assert "余额/预算不足" in explain_http_error(400, '{"error":"insufficient quota"}')
    assert "限流" in explain_http_error(429, "too many requests")
    assert "端点或模型不存在" in explain_http_error(404, "")
    assert "鉴权失败" in explain_http_error(401, "bad key")


def test_build_probe_config_merges_config_env_file_and_environ(tmp_path: Path) -> None:
    from launcher.connection import build_probe_config

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "agents.json").write_text(
        json.dumps({"model": "cfg-model", "base_url": "https://cfg.example/v1"}),
        encoding="utf-8",
    )
    env_file = {"AGENT_MODEL": "env-file-model", "AGENT_API_KEY": "sk-file-key"}
    environ = {"AGENT_BASE_URL": "https://os.example/v1"}
    cfg = build_probe_config(tmp_path, env_file, environ)
    self_model = cfg["model"]
    assert self_model == "env-file-model"      # .env 覆盖 agents.json
    assert cfg["base_url"] == "https://os.example/v1"  # 环境变量优先级最高
    assert cfg["api_key"] == "sk-file-key"

    # 没有任何覆盖时使用默认端点/模型
    defaults = build_probe_config(tmp_path / "empty", {}, {})
    assert defaults["model"] == "deepseek-chat"
    assert defaults["base_url"] == "https://api.deepseek.com/v1"


def test_dec_index_write_is_atomic(tmp_path: Path) -> None:
    from core.dec import DecRecorder

    recorder = DecRecorder("run:test", tmp_path / "run", title="test")
    dec = recorder.record(
        title="测试决策", context="背景", decision="决定", rationale="理由",
        options=["A", "B"], consequences="无",
    )
    assert dec.dec_id == "DEC-001"
    assert (tmp_path / "run" / "DECISIONS.md").is_file()
    assert list((tmp_path / "run").glob("*.tmp")) == []
    # 再次记录能恢复编号并重建索引
    second = recorder.record(title="第二条", context="背景", decision="决定", rationale="理由")
    assert second.dec_id == "DEC-002"
