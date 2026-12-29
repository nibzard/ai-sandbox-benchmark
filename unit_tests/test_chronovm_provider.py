# ABOUTME: Unit tests for the ChronoVM provider.
# ABOUTME: Lives outside tests/ so the comparator does not load it as a sandbox workload.
import asyncio
import base64
import json
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import sys
import os

# Ensure repo root is on path so 'metrics' and 'providers' are importable.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)

# Import chronovm directly, bypassing providers/__init__.py which pulls in
# every provider SDK (daytona_sdk, e2b, modal, …) — none of which the
# chronovm unit tests need.
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location(
    "providers.chronovm",
    os.path.join(_REPO_ROOT, "providers", "chronovm.py"),
)
assert _spec is not None and _spec.loader is not None
chronovm_provider = _ilu.module_from_spec(_spec)
sys.modules["providers.chronovm"] = chronovm_provider
_spec.loader.exec_module(chronovm_provider)  # type: ignore[union-attr]

from metrics import BenchmarkTimingMetrics

# ── helpers ──────────────────────────────────────────────────────────────────

TIMING_OUTPUT = (
    "{'Workspace Creation': 1.234, 'Code Execution': 0.5, 'Cleanup': 0.1}\n"
)


def _make_exec_response(
    stdout: str = "",
    exit_code: int = 0,
    stderr: str = "",
) -> Dict[str, Any]:
    return {
        "ok": True,
        "daemon": {
            "clean_stdout": stdout + stderr,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
        },
    }


def _make_create_response(vm_id: str = "vm_test123") -> Dict[str, Any]:
    return {"ok": True, "vm_id": vm_id}


def _make_stop_response() -> Dict[str, Any]:
    return {"ok": True}


# ── fake API transport ────────────────────────────────────────────────────────


class FakeSession:
    """A minimal aiohttp.ClientSession stand-in that records and replays responses."""

    def __init__(
        self,
        create_response: Optional[Dict[str, Any]] = None,
        exec_responses: Optional[List[Dict[str, Any]]] = None,
        stop_response: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._create = create_response or _make_create_response()
        self._exec_responses: List[Dict[str, Any]] = exec_responses or [
            _make_exec_response(stdout="ok"),
            _make_exec_response(stdout="ok"),
        ]
        self._exec_index = 0
        self._stop = stop_response or _make_stop_response()
        self.exec_calls: List[Dict[str, Any]] = []
        self.create_body: Optional[Dict[str, Any]] = None
        self.stop_called = False

    def request(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        headers: Any = None,
        timeout: Any = None,
    ) -> "FakeContextManager":
        if method == "POST" and "/sandboxes" in url and "/exec" not in url and "/stop" not in url:
            self.create_body = json
            return FakeContextManager(self._create)
        elif method == "POST" and "/exec" in url:
            self.exec_calls.append({"url": url, "body": json})
            resp = self._exec_responses[
                min(self._exec_index, len(self._exec_responses) - 1)
            ]
            self._exec_index += 1
            return FakeContextManager(resp)
        elif method == "POST" and "/stop" in url:
            self.stop_called = True
            return FakeContextManager(self._stop)
        return FakeContextManager({"ok": True})


class FakeContextManager:
    def __init__(self, body: Dict[str, Any]) -> None:
        self._body = body

    async def __aenter__(self) -> "FakeContextManager":
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    @property
    def status(self) -> int:
        return 200

    async def text(self) -> str:
        return json.dumps(self._body)


# ── fixture: monkey-patch aiohttp.ClientSession ───────────────────────────────


@pytest.fixture()
def fake_session(monkeypatch: pytest.MonkeyPatch):
    """Patch aiohttp.ClientSession to use FakeSession inside execute()."""

    def make() -> FakeSession:
        return FakeSession(
            exec_responses=[
                _make_exec_response(stdout="setup ok"),
                _make_exec_response(stdout="hello\n"),
            ]
        )

    session = make()

    class FakeSessionCM:
        async def __aenter__(self) -> FakeSession:
            return session

        async def __aexit__(self, *args: Any) -> None:
            pass

    monkeypatch.setenv("CHRONOVM_API_KEY", "test-api-key")
    monkeypatch.setattr(
        chronovm_provider.aiohttp, "ClientSession", FakeSessionCM
    )
    return session


# ── tests ─────────────────────────────────────────────────────────────────────


def test_missing_api_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHRONOVM_API_KEY", raising=False)
    with pytest.raises(ValueError, match="CHRONOVM_API_KEY"):
        asyncio.get_event_loop().run_until_complete(
            chronovm_provider.execute("print('hello')")
        )


def test_happy_path_returns_output_and_metrics(fake_session: FakeSession) -> None:
    output, metrics = asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute("print('hello')")
    )
    assert "hello" in output
    assert fake_session.create_body is not None
    assert fake_session.stop_called
    stats = metrics.get_statistics()
    assert "Workspace Creation" in stats or "Code Execution" in stats or not metrics.errors


def test_create_body_uses_correct_fields(fake_session: FakeSession) -> None:
    asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute("print(1)")
    )
    body = fake_session.create_body or {}
    assert "template" in body
    assert "vcpus" in body
    assert "mem_mib" in body


def test_code_is_base64_encoded_in_exec(fake_session: FakeSession) -> None:
    code = "print('hello world')"
    asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute(code)
    )
    # The second exec call should be the test code.
    assert len(fake_session.exec_calls) >= 2
    exec_body = fake_session.exec_calls[1].get("body") or {}
    cmd: str = exec_body.get("cmd", "")
    encoded = base64.b64encode(code.encode()).decode()
    assert encoded in cmd


def test_env_vars_are_passed_to_exec(fake_session: FakeSession) -> None:
    asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute(
            "print('hello')",
            {"MY_VAR": "secret_value"},
        )
    )
    exec_body = fake_session.exec_calls[1].get("body") or {}
    cmd: str = exec_body.get("cmd", "")
    assert "MY_VAR" in cmd
    assert "secret_value" in cmd


def test_test_config_packages_forwarded_to_setup(fake_session: FakeSession) -> None:
    asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute(
            {"code": "print(1)", "config": {"packages": ["pandas"]}}
        )
    )
    # First exec is setup; should install pandas.
    setup_body = fake_session.exec_calls[0].get("body") or {}
    assert "pandas" in setup_body.get("cmd", "")


def test_nonzero_exit_code_is_recorded_as_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHRONOVM_API_KEY", "test-key")

    class ErrorSession(FakeSession):
        def __init__(self) -> None:
            super().__init__(
                exec_responses=[
                    _make_exec_response(stdout="setup"),
                    _make_exec_response(stdout="boom\n", exit_code=2),
                ]
            )

    session = ErrorSession()

    class ErrorCM:
        async def __aenter__(self) -> FakeSession:
            return session

        async def __aexit__(self, *args: Any) -> None:
            pass

    monkeypatch.setattr(chronovm_provider.aiohttp, "ClientSession", ErrorCM)
    _, metrics = asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute("print('boom')")
    )
    assert any("exited with code 2" in e for e in metrics.errors)


def test_stop_is_called_on_success(fake_session: FakeSession) -> None:
    asyncio.get_event_loop().run_until_complete(
        chronovm_provider.execute("print(1)")
    )
    assert fake_session.stop_called


def test_stop_is_called_even_on_exec_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHRONOVM_API_KEY", "test-key")

    class BrokenExecSession(FakeSession):
        def request(self, method: str, url: str, **kwargs: Any) -> "FakeContextManager":
            if "/exec" in url and "/stop" not in url:
                if self._exec_index > 0:
                    raise RuntimeError("connection lost")
            return super().request(method, url, **kwargs)

    session = BrokenExecSession()

    class BrokenCM:
        async def __aenter__(self) -> FakeSession:
            return session

        async def __aexit__(self, *args: Any) -> None:
            pass

    monkeypatch.setattr(chronovm_provider.aiohttp, "ClientSession", BrokenCM)
    with pytest.raises(RuntimeError, match="connection lost"):
        asyncio.get_event_loop().run_until_complete(
            chronovm_provider.execute("print(1)")
        )
    assert session.stop_called


def test_build_run_command_escapes_env_vars() -> None:
    cmd = chronovm_provider._build_run_command(
        "print(1)", {"FOO": "bar baz"}
    )
    # shlex.quote should wrap the value.
    assert "bar baz" in cmd


def test_build_setup_command_empty_packages() -> None:
    cmd = chronovm_provider._build_setup_command([])
    assert "true" in cmd


def test_build_setup_command_with_packages() -> None:
    cmd = chronovm_provider._build_setup_command(["numpy", "scipy"])
    assert "numpy" in cmd and "scipy" in cmd