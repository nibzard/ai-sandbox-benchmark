# ABOUTME: ChronoVM provider — provisions a KVM microVM sandbox per benchmark run.
# ABOUTME: Implements the standard provider interface: async execute(code, env_vars) returning (output, metrics).
#
# Uses the ChronoVM REST API directly (no SDK required):
#   POST /edge/v1/sandboxes          — create a microVM
#   POST /edge/v1/sandboxes/:id/exec — run a command inside it
#   POST /edge/v1/sandboxes/:id/stop — destroy the microVM
# Base URL: https://chronovm.com  |  Auth: Bearer CHRONOVM_API_KEY
#
# Free Starter plan: $5 credit, 4-vCPU / 8 GiB active at $0.015/hr (billed per second).

import asyncio
import base64
import logging
import os
import shlex
import time
from typing import Any, Dict, Optional, Tuple

import aiohttp

from metrics import BenchmarkTimingMetrics

logger = logging.getLogger(__name__)


def log_info(message: str) -> None:
    logger.info(f"[ChronoVM] {message}")


def log_error(message: str) -> None:
    logger.error(f"[ChronoVM] {message}")


API_BASE_URL = "https://chronovm.com"

# Default template for a 4-vCPU / 8 GiB microVM.
DEFAULT_TEMPLATE = "smp-4vcpu"
DEFAULT_VCPUS = 4
DEFAULT_MEM_MIB = 8192

TEST_SCRIPT_PATH = "/tmp/benchmark_test.py"

# Same default packages as other providers, so setup time stays comparable.
DEFAULT_PACKAGES = ["numpy", "scipy"]


class ChronoVMError(Exception):
    """Raised when the ChronoVM API returns an unrecoverable error."""


def _read_config() -> Dict[str, Any]:
    """Read ChronoVM settings at call time (comparator loads .env after import)."""
    return {
        "api_base": os.getenv("CHRONOVM_BASE_URL", API_BASE_URL),
        "template": os.getenv("CHRONOVM_TEMPLATE", DEFAULT_TEMPLATE),
        "vcpus": int(os.getenv("CHRONOVM_VCPUS", str(DEFAULT_VCPUS))),
        "mem_mib": int(os.getenv("CHRONOVM_MEM_MIB", str(DEFAULT_MEM_MIB))),
        "create_timeout": int(os.getenv("CHRONOVM_CREATE_TIMEOUT_SECONDS", "120")),
        "setup_timeout": int(os.getenv("CHRONOVM_SETUP_TIMEOUT_SECONDS", "600")),
        "exec_timeout": int(os.getenv("CHRONOVM_EXEC_TIMEOUT_SECONDS", "900")),
    }


def _extract_test_config(code: Any) -> Tuple[str, Dict[str, Any]]:
    """Accept both a plain code string and the {code, config} test format."""
    if isinstance(code, dict) and "code" in code:
        return code["code"], code.get("config") or {}
    return str(code), {}


def _build_setup_command(packages: list) -> str:
    pip_install = (
        f"pip install --user --quiet {' '.join(packages)}"
        if packages
        else "true"
    )
    return f"{pip_install} 2>&1; exit $?"


def _build_run_command(code: str, env_vars: Optional[Dict[str, str]]) -> str:
    """Base64-encode the code so shell quoting is not an issue."""
    encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
    exports = "".join(
        f"export {k}={shlex.quote(str(v))}; "
        for k, v in (env_vars or {}).items()
        if k.isidentifier()
    )
    return (
        f"{exports}"
        f"printf '%s' '{encoded}' | base64 -d > {TEST_SCRIPT_PATH} && "
        f"python3 -u {TEST_SCRIPT_PATH} 2>&1"
    )


async def _api_request(
    session: aiohttp.ClientSession,
    base_url: str,
    api_key: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout_seconds: int = 30,
) -> Dict[str, Any]:
    """Make one API call to ChronoVM, raising ChronoVMError on non-2xx."""
    url = f"{base_url.rstrip('/')}{path}"
    headers: Dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "ai-sandbox-benchmark/chronovm",
    }
    try:
        async with session.request(
            method,
            url,
            json=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as resp:
            text = await resp.text()
            if resp.status < 200 or resp.status >= 300:
                raise ChronoVMError(
                    f"{method} {path} -> HTTP {resp.status}: {text[:200]}"
                )
            import json
            try:
                result: Dict[str, Any] = json.loads(text) if text else {}
            except Exception:
                raise ChronoVMError(f"{method} {path}: invalid JSON: {text[:200]}")
            if result.get("ok") is False:
                raise ChronoVMError(result.get("error", f"{method} {path}: unknown error"))
            return result
    except aiohttp.ClientError as exc:
        raise ChronoVMError(f"{method} {path} network error: {exc}") from exc


async def execute(
    code: Any,
    env_vars: Optional[Dict[str, str]] = None,
) -> Tuple[str, BenchmarkTimingMetrics]:
    """
    Run the given code in a fresh ChronoVM microVM sandbox.

    Returns (output_str, metrics) where metrics include:
      - Workspace Creation (seconds)
      - Setup Time (milliseconds)
      - Code Execution (seconds)
      - Cleanup (seconds)
    """
    metrics = BenchmarkTimingMetrics()
    api_key: Optional[str] = os.getenv("CHRONOVM_API_KEY")
    if not api_key:
        raise ValueError("CHRONOVM_API_KEY environment variable is not set")

    cfg = _read_config()
    base_url: str = cfg["api_base"]
    template: str = cfg["template"]
    vcpus: int = cfg["vcpus"]
    mem_mib: int = cfg["mem_mib"]

    code_str, test_config = _extract_test_config(code)
    packages: list = test_config.get("packages", DEFAULT_PACKAGES)

    sandbox_id: Optional[str] = None

    async with aiohttp.ClientSession() as session:
        try:
            # ── 1. Create sandbox ──────────────────────────────────────────────
            start = time.time()
            create_body: Dict[str, Any] = {
                "template": template,
                "vcpus": vcpus,
                "mem_mib": mem_mib,
            }
            create_resp = await _api_request(
                session, base_url, api_key,
                "POST", "/edge/v1/sandboxes",
                body=create_body,
                timeout_seconds=cfg["create_timeout"],
            )
            sandbox_id = str(create_resp.get("vm_id") or create_resp.get("id") or "")
            if not sandbox_id:
                raise ChronoVMError(f"Create response did not contain vm_id: {create_resp}")
            metrics.add_metric("Workspace Creation", time.time() - start)
            log_info(f"Created sandbox {sandbox_id}")

            # ── 2. Setup (install packages) ────────────────────────────────────
            setup_cmd = _build_setup_command(packages)
            setup_start = time.time()
            setup_resp = await _api_request(
                session, base_url, api_key,
                "POST", f"/edge/v1/sandboxes/{sandbox_id}/exec",
                body={"cmd": setup_cmd, "timeout_secs": cfg["setup_timeout"]},
                timeout_seconds=cfg["setup_timeout"] + 30,
            )
            setup_ms = (time.time() - setup_start) * 1000
            metrics.ms_metrics.add("Setup Time")
            metrics.add_metric("Setup Time", setup_ms)
            daemon = setup_resp.get("daemon") or {}
            setup_exit: int = daemon.get("exit_code", -1) if isinstance(daemon, dict) else -1
            log_info(f"Setup finished in {setup_ms:.0f}ms (exit {setup_exit})")
            if setup_exit != 0:
                tail = str((daemon or {}).get("clean_stdout", ""))[-500:]
                log_error(f"Setup failed: {tail}")
                metrics.add_error(f"ChronoVM setup failed with exit code {setup_exit}: {tail}")

            # ── 3. Run test code ───────────────────────────────────────────────
            run_cmd = _build_run_command(code_str, env_vars)
            start = time.time()
            run_resp = await _api_request(
                session, base_url, api_key,
                "POST", f"/edge/v1/sandboxes/{sandbox_id}/exec",
                body={"cmd": run_cmd, "timeout_secs": cfg["exec_timeout"]},
                timeout_seconds=cfg["exec_timeout"] + 30,
            )
            metrics.add_metric("Code Execution", time.time() - start)

            daemon_run = run_resp.get("daemon") or {}
            run_exit: int = daemon_run.get("exit_code", -1) if isinstance(daemon_run, dict) else -1
            output: str = str(daemon_run.get("clean_stdout") or daemon_run.get("stdout") or "")
            log_info(f"Output preview: {output[:200]}")

            if run_exit != 0:
                metrics.add_error(
                    f"Test code exited with code {run_exit}: {output[-500:]}"
                )

            if output and metrics.extract_internal_timing(output):
                log_info("Extracted internal timing data from test output")

            return output, metrics

        except Exception as exc:
            metrics.add_error(str(exc))
            log_error(f"Execution error: {exc}")
            raise

        finally:
            # ── 4. Cleanup ────────────────────────────────────────────────────
            if sandbox_id:
                try:
                    cleanup_start = time.time()
                    await _api_request(
                        session, base_url, api_key,
                        "POST", f"/edge/v1/sandboxes/{sandbox_id}/stop",
                        body={},
                        timeout_seconds=30,
                    )
                    metrics.add_metric("Cleanup", time.time() - cleanup_start)
                    log_info(f"Stopped sandbox {sandbox_id}")
                except Exception as exc:
                    log_error(f"Cleanup error: {exc}")