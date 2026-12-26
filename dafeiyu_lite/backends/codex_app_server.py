"""基于官方 Codex CLI (`codex app-server --stdio`) 的常驻推理后端。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from .. import __version__
from ..config import AppConfig
from ..guardrails import QuotaGuard, QuotaSnapshot
from ..persona import extract_integration_op, parse_model_output_bubbles
from .base import LLMBackend, ReplyRequest, ReplyResult


class CodexAppServerBackend(LLMBackend):
    """常驻未修改官方 `codex app-server --stdio`，复用进程查额度并执行对话回合。"""

    backend_name = "codex_app_server"

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.effort = config.codex_effort
        self.quota_guard = QuotaGuard(ttl_sec=config.quota_cache_ttl_sec)
        self._proc: asyncio.subprocess.Process | None = None
        self._io_lock = asyncio.Lock()
        self._next_id = 1
        self._threads: dict[str, str] = {}
        self._thread_turns: dict[str, int] = {}

    def _alloc_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    async def start(self) -> None:
        async with self._io_lock:
            await self._ensure_started()

    async def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        if not self.config.codex_bin:
            raise FileNotFoundError("未找到官方 codex 可执行文件，请检查 PATH 或 CODEX_BIN。")
        self.config.ensure_dirs()
        self._threads.clear()
        self._thread_turns.clear()
        self._proc = await asyncio.create_subprocess_exec(
            self.config.codex_bin,
            "app-server",
            "--stdio",
            "-c",
            'web_search="disabled"',
            "-c",
            f'model_reasoning_effort="{self.effort}"',
            cwd=str(self.config.codex_sandbox_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=4 * 1024 * 1024,
        )
        await self._rpc_simple(
            "initialize",
            {"clientInfo": {"name": "dafeiyu-lite", "version": __version__}},
            timeout=15.0,
        )
        await self._write_json({"method": "initialized"})

    async def close(self) -> None:
        async with self._io_lock:
            await self._terminate_proc()

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._threads.clear()
        self._thread_turns.clear()
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def _write_json(self, payload: dict) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _rpc_simple(self, method: str, params: dict | None = None, *, timeout: float = 15.0) -> dict:
        assert self._proc is not None and self._proc.stdout is not None
        rid = self._alloc_id()
        req: dict = {"id": rid, "method": method}
        if params is not None:
            req["params"] = params
        await self._write_json(req)
        async with asyncio.timeout(timeout):
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    raise RuntimeError(f"codex app-server 在等待 {method} 时退出")
                msg = json.loads(raw.decode("utf-8", errors="replace"))
                if msg.get("id") == rid:
                    if "error" in msg and msg["error"] is not None:
                        raise RuntimeError(f"codex app-server {method} 错误: {msg['error']}")
                    return msg.get("result") or {}

    async def _get_or_create_thread(self, scope_key: str, *, force_new: bool = False) -> str:
        # 超过 16 轮主动轮换一次 thread，防止上下文无限膨胀
        if (
            not force_new
            and scope_key in self._threads
            and self._thread_turns.get(scope_key, 0) < 16
        ):
            return self._threads[scope_key]
        res = await self._rpc_simple(
            "thread/start",
            {"ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never"},
            timeout=15.0,
        )
        tid = (res.get("thread") or {}).get("id") or res.get("threadId")
        if not tid:
            raise RuntimeError(f"codex app-server thread/start 未返回 thread id: {res}")
        self._threads[scope_key] = tid
        self._thread_turns[scope_key] = 0
        return tid

    async def reset_scope(self, scope_key: str) -> None:
        async with self._io_lock:
            self._threads.pop(scope_key, None)
            self._thread_turns.pop(scope_key, None)

    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        async def _fetch() -> QuotaSnapshot:
            async with self._io_lock:
                await self._ensure_started()
                result = await self._rpc_simple("account/rateLimits/read", timeout=15.0)
            bucket = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
            remaining = {
                window["windowDurationMins"]: 100.0 - float(window["usedPercent"])
                for key in ("primary", "secondary")
                if isinstance((window := bucket.get(key)), dict) and window.get("usedPercent") is not None
            }
            five_h = remaining.get(300, 0.0)
            weekly = remaining.get(10080, 0.0)
            return QuotaSnapshot(
                five_hour_remaining_pct=five_h,
                weekly_remaining_pct=weekly,
                checked_at=time.monotonic(),
                raw_summary=f"5h={five_h:.0f}%, weekly={weekly:.0f}%",
            )

        return await self.quota_guard.check(_fetch, force=force)

    async def _run_turn(self, tid: str, input_items: list[dict], schema: dict, timeout: float) -> tuple[str, dict]:
        assert self._proc is not None and self._proc.stdout is not None
        ack = await self._rpc_simple(
            "turn/start",
            {
                "threadId": tid,
                "input": input_items,
                "outputSchema": schema,
                "effort": self.effort,
            },
            timeout=15.0,
        )
        turn_id = (ack.get("turn") or {}).get("id")
        final_text = ""
        usage: dict = {}

        async with asyncio.timeout(timeout):
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    raise RuntimeError("codex app-server 在 turn 执行期间意外退出")
                msg = json.loads(raw.decode("utf-8", errors="replace"))
                method = msg.get("method", "")
                params = msg.get("params") or {}

                # 若遇到审批请求，保持只读安全，一律拒绝
                if "id" in msg and "Approval" in method:
                    await self._write_json({"id": msg["id"], "result": {"decision": "decline"}})
                    continue

                if method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                        final_text = item["text"]
                elif method == "thread/tokenUsage/updated":
                    usage = params.get("tokenUsage") or usage
                elif method == "turn/completed":
                    turn_obj = params.get("turn") or {}
                    if turn_id and turn_obj.get("id") and turn_obj.get("id") != turn_id:
                        continue
                    if turn_obj.get("status") == "failed" or turn_obj.get("error"):
                        raise RuntimeError(f"codex turn 失败: {turn_obj.get('error')}")
                    for item in turn_obj.get("items") or ():
                        if isinstance(item, dict) and item.get("type") == "agentMessage" and item.get("text"):
                            final_text = item["text"]
                    return final_text, usage

    async def generate(self, req: ReplyRequest) -> ReplyResult:
        async with self._io_lock:
            t0 = time.perf_counter()
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    await self._ensure_started()
                    tid = await self._get_or_create_thread(
                        req.scope_key,
                        force_new=(req.reset_scope or attempt > 0),
                    )
                    input_items: list[dict] = [{"type": "text", "text": req.prompt_text}]
                    for img_path in req.images:
                        input_items.append({"type": "localImage", "path": str(Path(img_path).resolve())})

                    raw_text, usage = await self._run_turn(
                        tid,
                        input_items,
                        req.schema,
                        self.config.request_timeout_sec,
                    )
                    self._thread_turns[req.scope_key] = self._thread_turns.get(req.scope_key, 0) + 1
                    reply, reply_bubbles, sticker, memory_op = parse_model_output_bubbles(
                        raw_text,
                        valid_stickers=req.valid_stickers,
                        allow_memory=req.allow_memory,
                        allow_sticker_hint=req.allow_sticker_hint,
                    )
                    return ReplyResult(
                        reply=reply,
                        sticker=sticker,
                        memory_op=memory_op,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        backend_name=self.backend_name,
                        model_name=f"codex({self.effort})",
                        raw_text=raw_text,
                        usage=usage,
                        reply_bubbles=reply_bubbles,
                        integration_op=extract_integration_op(raw_text),
                    )
                except Exception as err:
                    last_err = err
                    if self._proc is None or self._proc.returncode is not None:
                        await self._terminate_proc()
                        continue
                    if attempt == 0:
                        self._threads.pop(req.scope_key, None)
                        continue
                    raise
            raise RuntimeError(f"codex app-server 生成失败: {last_err}")

    async def complete_text(
        self,
        *,
        scope_key: str,
        prompt_text: str,
        schema: dict | None = None,
        model_override: str = "",
        timeout_sec: float | None = None,
        reset_scope: bool = False,
    ) -> tuple[str, str, float, dict]:
        """使用独立 ephemeral thread 执行轻量文本补全，不污染主聊天线程。"""
        async with self._io_lock:
            t0 = time.perf_counter()
            eff_timeout = float(timeout_sec) if timeout_sec and timeout_sec > 0 else min(float(self.config.request_timeout_sec), 25.0)
            await self._ensure_started()
            tid = await self._get_or_create_thread(scope_key, force_new=reset_scope)
            input_items: list[dict] = [{"type": "text", "text": prompt_text}]
            raw_text, usage = await self._run_turn(
                tid,
                input_items,
                schema or {"type": "object"},
                eff_timeout,
            )
            self._thread_turns[scope_key] = self._thread_turns.get(scope_key, 0) + 1
            return raw_text, f"codex({self.effort})", (time.perf_counter() - t0) * 1000.0, usage
