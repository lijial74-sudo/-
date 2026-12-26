"""基于官方 Antigravity CLI (`agy acp --stdio`) 的常驻推理后端。"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .. import __version__
from ..config import AppConfig
from ..guardrails import QuotaGuard, QuotaPool, QuotaSnapshot
from ..persona import extract_integration_op, parse_model_output_bubbles
from .base import LLMBackend, ReplyRequest, ReplyResult


_POOL_META: dict[str, tuple[str, str]] = {
    "gemini models": ("gemini", "Gemini 模型池"),
    "claude and gpt models": ("claude", "Claude & GPT 模型池"),
}

_TIER_ORDER: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 5,
}


def is_excluded_model(model_id: str, display_name: str = "") -> bool:
    """过滤不适合纯聊天场景的 Orchestrator 调度模型。"""
    low_id = (model_id or "").lower()
    low_name = (display_name or "").lower()
    return "orchestrator" in low_id or "orchestrator" in low_name


def _extract_version_tuple(model_id: str) -> tuple[int, int] | None:
    """从模型 ID 中提取主次版本号（如 gemini-4-neon -> (4, 0)、gemini-3-8-flash -> (3, 8)、claude-opus-5-5 -> (5, 5)）。"""
    low = (model_id or "").lower()
    m = re.match(r"^(?:gemini|claude|gpt)-(?:[a-z]+-)?(\d+)(?:[.-](\d+))?(?:-|$)", low)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0))


def _family_capability_rank(model_id: str, server_index: int, total_families: int) -> int:
    """按能力层级给模型家族打分（越小越强），未知新模型默认尊重 Antigravity 服务端下发顺序。"""
    low = (model_id or "").lower()
    norm = re.sub(r"^gemini-\d+(?:[.-]\d+)?-", "gemini-", low)
    if any(k in norm for k in ("-neon", "claude-opus", "-ultra")):
        return 10
    if any(k in norm for k in ("-carbon", "-argon", "-pro")):
        return 20
    if any(k in norm for k in ("-helium", "claude-sonnet", "-flash", "-mini")):
        return 30
    if any(k in norm for k in ("-hydrogen", "-haiku", "-lite")):
        return 45
    # 未知全新模型：若服务端将其排在前半段视作旗舰/前沿（15），排在后半段视作高速轻量（30）
    return 15 if server_index <= max(1, total_families // 2) else 30


def filter_and_sort_models(raw_catalog: dict[str, str]) -> dict[str, str]:
    """过滤 Orchestrator 模型，并按池分组、代际新旧、能力梯队与版本代数（从高到低）及思考档位稳定排序。"""
    kept = [
        (mid, label or mid)
        for mid, label in raw_catalog.items()
        if mid and not is_excluded_model(mid, label)
    ]
    if not kept:
        return {}

    # 记录服务端下发的家族出现顺序（Antigravity 官方总是将最新旗舰排在顶部）
    family_first_idx: dict[str, int] = {}
    gemini_versions: list[tuple[int, int]] = []
    for mid, _ in kept:
        fam = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", mid.lower())
        if fam not in family_first_idx:
            family_first_idx[fam] = len(family_first_idx)
        if pool_key_for_model(mid) == "gemini":
            ver = _extract_version_tuple(mid)
            if ver is not None:
                gemini_versions.append(ver)

    top_gemini_ver = max(gemini_versions) if gemini_versions else (4, 0)
    total_fams = max(1, len(family_first_idx))

    def _sort_key(item: tuple[str, str]) -> tuple[int, int, int, int, int, int, int, int, str]:
        mid, label = item
        low_id = mid.lower()
        fam = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", low_id)
        pool = pool_key_for_model(mid)
        pool_rank = 0 if pool == "gemini" else 1
        ver = _extract_version_tuple(mid)
        # 区分已淘汰旧代（如已有 4.x/5.x 时的 3.x）与现役模型
        old_gen_rank = 1 if (pool == "gemini" and ver is not None and ver[0] <= 3 and top_gemini_ver[0] >= 4) else 0
        eff_ver = ver if ver is not None else (top_gemini_ver if pool == "gemini" else (0, 0))
        srv_idx = family_first_idx.get(fam, 999)
        cap_rank = _family_capability_rank(mid, srv_idx, total_fams)
        # 能力大梯队：0=旗舰/前沿重型(<=20)，1=高速高能效(30)，2=已迭代旧版/轻量(>=45)
        tier_band = 0 if cap_rank <= 20 else (1 if cap_rank <= 35 else 2)

        tier_rank = 99
        for suffix, rank in _TIER_ORDER.items():
            if low_id.endswith(f"-{suffix}") or f"({suffix})" in label.lower():
                tier_rank = rank
                break
        return (pool_rank, old_gen_rank, tier_band, -eff_ver[0], -eff_ver[1], cap_rank, srv_idx, tier_rank, label.lower())

    kept.sort(key=_sort_key)
    return dict(kept)


def _normalize_reset_time(raw: str) -> str:
    """清理 1970-01-01 等未消耗窗口的占位时间戳。"""
    val = (raw or "").strip()
    if not val or val.startswith("1970-01-01"):
        return ""
    return val


def pool_key_for_model(model_id: str) -> str:
    """根据模型 ID 归属到对应的订阅配额池键名。"""
    return "claude" if (model_id or "").lower().startswith(("claude-", "gpt-")) else "gemini"


def _pool_key_for_model(model_id: str) -> str:
    return pool_key_for_model(model_id)


def _parse_usage_json(raw_text: str) -> list[QuotaPool] | None:
    """优先解析 `agy usage --json` 的完整分组配额与重置时间。"""
    stripped = raw_text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None

    groups = (((payload.get("command") or {}).get("data") or {}).get("groups")) or []
    if not isinstance(groups, list) or not groups:
        return None

    pools: list[QuotaPool] = []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        raw_name = str(grp.get("name") or "").strip()
        if not raw_name:
            continue
        key, label = _POOL_META.get(raw_name.lower(), (re.sub(r"[^a-z0-9]+", "_", raw_name.lower()).strip("_"), raw_name))
        five_h: float | None = None
        weekly: float | None = None
        five_h_reset = ""
        weekly_reset = ""
        for b in grp.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            win = str(b.get("window") or "").lower()
            frac = b.get("remaining_fraction")
            if not isinstance(frac, (int, float)):
                continue
            pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
            reset_at = _normalize_reset_time(str(b.get("reset_time") or ""))
            if win == "5h":
                five_h = pct
                five_h_reset = reset_at
            elif win == "weekly":
                weekly = pct
                weekly_reset = reset_at
        if five_h is not None and weekly is not None:
            pools.append(
                QuotaPool(
                    key=key,
                    label=label,
                    five_hour_remaining_pct=five_h,
                    weekly_remaining_pct=weekly,
                    five_hour_reset_at=five_h_reset,
                    weekly_reset_at=weekly_reset,
                    description=str(grp.get("description") or "").strip(),
                )
            )
    return pools or None


def _parse_usage_text(text: str) -> list[QuotaPool]:
    """回退解析 `agy usage` 的文本表格输出，提取全部模型组额度与可选重置时间。"""
    pattern = re.compile(
        r"^(?P<group>[^\t\r\n]+?)\s+(?P<window>Weekly|Five Hour)\s+Limit Remaining\s+(?P<pct>\d+(?:\.\d+)?)%(?:\s+(?P<reset>\d{4}-\d{2}-\d{2}T[^\s]+))?",
        re.MULTILINE | re.IGNORECASE,
    )
    grouped: dict[str, dict[str, str | float]] = {}
    order: list[str] = []
    for m in pattern.finditer(text):
        raw_group = m.group("group").strip()
        win = m.group("window").lower()
        pct = float(m.group("pct"))
        reset_at = _normalize_reset_time(m.group("reset") or "")
        gkey = raw_group.lower()
        if gkey not in grouped:
            grouped[gkey] = {"raw_name": raw_group}
            order.append(gkey)
        if win == "five hour":
            grouped[gkey]["five_hour"] = pct
            grouped[gkey]["five_hour_reset"] = reset_at
        elif win == "weekly":
            grouped[gkey]["weekly"] = pct
            grouped[gkey]["weekly_reset"] = reset_at

    pools: list[QuotaPool] = []
    for gkey in order:
        item = grouped[gkey]
        five_h = item.get("five_hour")
        weekly = item.get("weekly")
        if not isinstance(five_h, float) or not isinstance(weekly, float):
            continue
        if not (0.0 <= five_h <= 100.0 and 0.0 <= weekly <= 100.0):
            continue
        raw_name = str(item["raw_name"])
        key, label = _POOL_META.get(gkey, (re.sub(r"[^a-z0-9]+", "_", gkey).strip("_"), raw_name))
        pools.append(
            QuotaPool(
                key=key,
                label=label,
                five_hour_remaining_pct=five_h,
                weekly_remaining_pct=weekly,
                five_hour_reset_at=str(item.get("five_hour_reset") or ""),
                weekly_reset_at=str(item.get("weekly_reset") or ""),
            )
        )
    return pools


def parse_usage(text: str, model_id: str) -> QuotaSnapshot:
    """解析 `agy usage`（JSON 或文本）中的所有模型池配额，并以当前选中模型池作为主健康指标。"""
    pools = _parse_usage_json(text)
    if pools is None:
        pools = _parse_usage_text(text)

    target_key = _pool_key_for_model(model_id)
    target_bucket_name = "Claude and GPT models" if target_key == "claude" else "Gemini Models"
    active = next((p for p in pools if p.key == target_key), None)
    if active is None:
        raise RuntimeError(f"agy usage 未返回完整的 {target_bucket_name} 额度")

    # 固定展示顺序：Gemini 在前，Claude & GPT 在后，其余按原序
    pool_order = {"gemini": 0, "claude": 1}
    sorted_pools = tuple(sorted(pools, key=lambda p: (pool_order.get(p.key, 9), p.key)))
    summary_parts = [
        f"{p.label}: 5h={p.five_hour_remaining_pct:g}% / 周={p.weekly_remaining_pct:g}%"
        for p in sorted_pools
    ]
    return QuotaSnapshot(
        five_hour_remaining_pct=active.five_hour_remaining_pct,
        weekly_remaining_pct=active.weekly_remaining_pct,
        checked_at=time.monotonic(),
        raw_summary=" · ".join(summary_parts),
        active_pool=active.key,
        pools=sorted_pools,
    )


class _RpcTimeoutError(TimeoutError):
    """记录具体 JSON-RPC 阶段与超时秒数，便于区分控制面卡死与推理超时。"""

    def __init__(self, method: str, timeout_sec: float) -> None:
        self.method = method
        self.timeout_sec = timeout_sec
        super().__init__(f"agy acp {method} 超时（>{timeout_sec:g}s）")


@dataclass(slots=True)
class _SessionMeta:
    """单作用域活跃 ACP 会话窗口元数据，支撑增量瘦身与 48h/30k/25 轮平滑轮换。"""

    session_id: str
    model_id: str
    tokens: int = 0
    turns_in_window: int = 0
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    last_image_at: float = 0.0
    persona_hash: str = ""
    injected_memory_ids: set[int] = field(default_factory=set)
    injected_episode_ids: set[int] = field(default_factory=set)
    last_life_hash: str = ""
    last_stickers_sig: str = ""
    last_spacetime_date: str = ""


class AgyAcpBackend(LLMBackend):
    """常驻未修改官方 `agy acp --stdio` 进程，通过 JSON-RPC 2.0 驱动对话。"""

    backend_name = "agy_acp"

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.model_id = config.agy_model
        self.quota_guard = QuotaGuard(ttl_sec=config.quota_cache_ttl_sec)
        self._proc: asyncio.subprocess.Process | None = None
        self._io_lock = asyncio.Lock()
        self._next_id = 1
        self._sessions: dict[str, str] = {}
        self._session_models: dict[str, str] = {}
        self._session_tokens: dict[str, int] = {}
        self._session_meta: dict[str, _SessionMeta] = {}
        self.model_catalog: dict[str, str] = {}

    def _alloc_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    async def start(self) -> None:
        async with self._io_lock:
            await self._ensure_started()
            if not self.model_catalog:
                await self._refresh_catalog_unlocked()

    async def refresh_catalog(self) -> dict[str, str]:
        """无推理零消耗拉取最新账号可用模型目录（用于感知新模型上架与旧模型下架，不影响现存热窗）。"""
        async with self._io_lock:
            await self._ensure_started()
            return await self._refresh_catalog_unlocked()

    async def _refresh_catalog_unlocked(self) -> dict[str, str]:
        res, _ = await self._rpc_call(
            "session/new",
            {"cwd": str(self.config.agy_sandbox_dir), "mcpServers": []},
            timeout=12.0,
        )
        models = (res.get("models") or {}).get("availableModels") or ()
        raw_catalog = {
            item["modelId"]: item.get("name") or item["modelId"]
            for item in models if item.get("modelId")
        }
        if raw_catalog:
            self.model_catalog = filter_and_sort_models(raw_catalog)
        return dict(self.model_catalog)

    async def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        if not self.config.agy_bin:
            raise FileNotFoundError("未找到官方 agy 可执行文件，请检查 PATH 或 AGY_BIN。")
        self.config.ensure_dirs()
        self._sessions.clear()
        self._session_models.clear()
        self._session_tokens.clear()
        self._session_meta.clear()
        self._proc = await asyncio.create_subprocess_exec(
            self.config.agy_bin,
            "acp",
            "--stdio",
            "--include-default-customizations=false",
            "--sandbox",
            cwd=str(self.config.agy_sandbox_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=4 * 1024 * 1024,
        )
        await self._rpc_call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "dafeiyu-lite", "version": __version__},
            },
            timeout=20.0,
        )

    async def close(self) -> None:
        self.quota_guard.cancel_background_refresh()
        async with self._io_lock:
            await self._terminate_proc()

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._sessions.clear()
        self._session_models.clear()
        self._session_tokens.clear()
        self._session_meta.clear()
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

    async def _rpc_call(
        self,
        method: str,
        params: dict,
        *,
        timeout: float = 45.0,
        expected_session_id: str | None = None,
        search_queries_out: list[str] | None = None,
    ) -> tuple[dict, str]:
        """发送 JSON-RPC 请求并读取响应，同时收集流式文本与原生 search_web 调用记录，并拒绝所有工具权限申请。"""
        assert self._proc is not None and self._proc.stdout is not None
        rid = self._alloc_id()
        await self._write_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})

        chunks: list[str] = []
        try:
            async with asyncio.timeout(timeout):
                while True:
                    raw = await self._proc.stdout.readline()
                    if not raw:
                        raise RuntimeError(f"agy acp 进程在等待 {method} 响应时意外退出")
                    msg = json.loads(raw.decode("utf-8", errors="replace"))

                    # 合规护栏：纯聊天会话绝不允许读写文件或执行终端命令
                    if msg.get("method") == "session/request_permission" and "id" in msg:
                        await self._write_json(
                            {
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "result": {"outcome": {"outcome": "cancelled"}},
                            }
                        )
                        continue
                    if msg.get("method") and "id" in msg:
                        await self._write_json({
                            "jsonrpc": "2.0", "id": msg["id"],
                            "error": {"code": -32601, "message": "Client tools are disabled"},
                        })
                        continue

                    if msg.get("method") == "session/update":
                        msg_params = msg.get("params") or {}
                        upd_sid = msg_params.get("sessionId")
                        if expected_session_id and upd_sid and upd_sid != expected_session_id:
                            continue
                        update = msg_params.get("update") or {}
                        su = update.get("sessionUpdate")
                        if su == "agent_message_chunk":
                            content = update.get("content") or {}
                            if content.get("type") == "text" and isinstance(content.get("text"), str):
                                chunks.append(content["text"])
                        elif (
                            su == "tool_call"
                            and search_queries_out is not None
                            and str(update.get("name") or "").strip().lower() == "search_web"
                        ):
                            raw_in = update.get("args") or update.get("rawInput") or {}
                            q = ""
                            if isinstance(raw_in, dict):
                                q = str(raw_in.get("query") or "").strip()
                            if not q:
                                q = str(update.get("title") or "search_web").strip()
                            q = q[:80]
                            if q and q not in search_queries_out:
                                search_queries_out.append(q)
                        continue

                    if msg.get("id") == rid:
                        if "error" in msg and msg["error"] is not None:
                            raise RuntimeError(f"agy acp {method} 返回错误: {msg['error']}")
                        return (msg.get("result") or {}), "".join(chunks)
        except TimeoutError as err:
            raise _RpcTimeoutError(method, timeout) from err

    async def _try_cancel_session(self, sid: str) -> None:
        """向被超时的会话发送取消通知，避免旧推理继续占用常驻进程管道；写失败则直接重启进程。"""
        if not sid or self._proc is None or self._proc.returncode is not None:
            return
        try:
            await asyncio.wait_for(
                self._write_json(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": sid},
                    }
                ),
                timeout=2.0,
            )
        except Exception:
            await self._terminate_proc()

    async def _open_session(self, target_model: str | None = None) -> str:
        chosen_model = (target_model or self.model_id).strip()
        res, _ = await self._rpc_call(
            "session/new",
            {"cwd": str(self.config.agy_sandbox_dir), "mcpServers": []},
            timeout=12.0,
        )
        sid = res.get("sessionId")
        if not sid:
            raise RuntimeError("agy acp session/new 未返回 sessionId")
        models = (res.get("models") or {}).get("availableModels") or ()
        raw_catalog = {
            item["modelId"]: item.get("name") or item["modelId"]
            for item in models if item.get("modelId")
        }
        self.model_catalog = filter_and_sort_models(raw_catalog)
        if is_excluded_model(chosen_model):
            raise ValueError(f"模型 {chosen_model} 为 Orchestrator 调度模型，已从聊天模型目录中禁用")
        if self.model_catalog and chosen_model not in self.model_catalog:
            raise ValueError(f"当前 Antigravity ACP 账号未提供模型 {chosen_model}")
        await self._rpc_call(
            "session/set_model",
            {"sessionId": sid, "modelId": chosen_model},
            timeout=12.0,
        )
        return sid

    def _within_window_budget(
        self,
        meta: _SessionMeta | None,
        tokens: int,
        *,
        max_age_sec: float,
        max_tokens: int,
        max_turns: int,
        now_ts: float | None = None,
    ) -> bool:
        ts = time.time() if now_ts is None else float(now_ts)
        token_cap = min(max_tokens, self.config.max_session_tokens) if max_tokens > 0 else self.config.max_session_tokens
        if tokens >= token_cap:
            return False
        if meta is None:
            return True
        if max_age_sec > 0 and (ts - meta.created_at) >= max_age_sec:
            return False
        # 3 分钟内刚发过图片时宽限 +2 轮再切窗，避免追问图面细节丢原图
        in_image_grace = meta.last_image_at > 0 and (ts - meta.last_image_at) < 180.0
        eff_max_turns = max_turns + (2 if in_image_grace else 0)
        if max_turns > 0 and meta.turns_in_window >= eff_max_turns:
            return False
        return True

    def has_warm_session(
        self,
        scope_key: str,
        *,
        target_model: str,
        persona_hash: str,
        max_age_sec: float,
        max_tokens: int,
        max_turns: int,
    ) -> bool:
        if self._proc is None or self._proc.returncode is not None:
            return False
        sid = self._sessions.get(scope_key)
        meta = self._session_meta.get(scope_key)
        if not sid or meta is None or meta.session_id != sid:
            return False
        chosen_model = (target_model or self.model_id).strip()
        cur_model = self._session_models.get(scope_key) or ""
        if cur_model != chosen_model or meta.model_id != chosen_model:
            # 同模型家族仅调节思考强度档位（如 Low ⇄ Medium ⇄ High）时允许复用热窗，通过 session/set_model 原地热切
            from ..dynamic_router import same_model_family

            if not (same_model_family(cur_model, chosen_model) and same_model_family(meta.model_id, chosen_model)):
                return False
        if not persona_hash or meta.persona_hash != persona_hash:
            return False
        if meta.turns_in_window <= 0:
            return False
        tokens = self._session_tokens.get(scope_key, meta.tokens)
        return self._within_window_budget(
            meta,
            tokens,
            max_age_sec=max_age_sec,
            max_tokens=max_tokens,
            max_turns=max_turns,
        )

    def get_session_snapshot(self, scope_key: str) -> dict:
        sid = self._sessions.get(scope_key)
        meta = self._session_meta.get(scope_key)
        if not sid or meta is None:
            return {"warm": False, "turns_in_window": 0, "tokens": 0, "age_sec": 0.0, "in_image_grace": False}
        now_ts = time.time()
        return {
            "warm": bool(self._proc is not None and self._proc.returncode is None),
            "model_id": meta.model_id,
            "turns_in_window": meta.turns_in_window,
            "tokens": self._session_tokens.get(scope_key, meta.tokens),
            "created_at": meta.created_at,
            "last_used_at": meta.last_used_at,
            "age_sec": round(max(0.0, now_ts - meta.created_at), 1),
            "in_image_grace": bool(meta.last_image_at > 0 and (now_ts - meta.last_image_at) < 180.0),
        }

    def record_session_injection(
        self,
        scope_key: str,
        *,
        persona_hash: str,
        memory_ids: Iterable[int] = (),
        episode_ids: Iterable[int] = (),
        has_images: bool = False,
        life_hash: str = "",
        stickers_sig: str = "",
        spacetime_date: str = "",
    ) -> None:
        meta = self._session_meta.get(scope_key)
        if meta is None:
            return
        if persona_hash:
            meta.persona_hash = persona_hash
        meta.injected_memory_ids.update(int(mid) for mid in memory_ids)
        meta.injected_episode_ids.update(int(eid) for eid in episode_ids)
        if life_hash:
            meta.last_life_hash = life_hash
        if stickers_sig:
            meta.last_stickers_sig = stickers_sig
        if spacetime_date:
            meta.last_spacetime_date = spacetime_date
        if has_images:
            meta.last_image_at = time.time()

    def get_session_injected_ids(self, scope_key: str) -> tuple[set[int], set[int]]:
        meta = self._session_meta.get(scope_key)
        if meta is None:
            return set(), set()
        return set(meta.injected_memory_ids), set(meta.injected_episode_ids)

    def get_session_delta_state(self, scope_key: str) -> dict[str, str]:
        meta = self._session_meta.get(scope_key)
        if meta is None:
            return {}
        return {
            "life_hash": meta.last_life_hash,
            "stickers_sig": meta.last_stickers_sig,
            "spacetime_date": meta.last_spacetime_date,
        }

    async def _get_or_create_session(
        self,
        scope_key: str,
        *,
        target_model: str | None = None,
        force_new: bool = False,
    ) -> tuple[str, bool]:
        chosen_model = (target_model or self.model_id).strip()
        tokens = self._session_tokens.get(scope_key, 0)
        meta = self._session_meta.get(scope_key)
        max_age_sec = float(getattr(self.config, "window_max_age_hours", 48)) * 3600.0
        max_tokens = int(getattr(self.config, "window_max_tokens", self.config.max_session_tokens))
        max_turns = int(getattr(self.config, "window_max_turns", 25))
        can_reuse = (
            not force_new
            and scope_key in self._sessions
            and self._within_window_budget(
                meta,
                tokens,
                max_age_sec=max_age_sec,
                max_tokens=max_tokens,
                max_turns=max_turns,
            )
        )
        if can_reuse:
            sid = self._sessions[scope_key]
            if self._session_models.get(scope_key) != chosen_model:
                if is_excluded_model(chosen_model, self.model_catalog.get(chosen_model, "")):
                    raise ValueError(f"模型 {chosen_model} 为 Orchestrator 调度模型，已禁用")
                if self.model_catalog and chosen_model not in self.model_catalog:
                    raise ValueError(f"当前 Antigravity ACP 账号未提供模型 {chosen_model}")
                await self._rpc_call(
                    "session/set_model",
                    {"sessionId": sid, "modelId": chosen_model},
                    timeout=12.0,
                )
                self._session_models[scope_key] = chosen_model
                if meta is not None:
                    meta.model_id = chosen_model
            return sid, False
        sid = await self._open_session(target_model=chosen_model)
        now_ts = time.time()
        self._sessions[scope_key] = sid
        self._session_models[scope_key] = chosen_model
        self._session_tokens[scope_key] = 0
        self._session_meta[scope_key] = _SessionMeta(
            session_id=sid,
            model_id=chosen_model,
            created_at=now_ts,
            last_used_at=now_ts,
        )
        return sid, True

    async def reset_scope(self, scope_key: str) -> None:
        async with self._io_lock:
            self._sessions.pop(scope_key, None)
            self._session_models.pop(scope_key, None)
            self._session_tokens.pop(scope_key, None)
            self._session_meta.pop(scope_key, None)

    async def _fetch_quota_snapshot(self) -> QuotaSnapshot:
        """执行 `agy usage --json` 查询配额；若超时直接止损，不叠加第二次进程卡顿。"""
        if not self.config.agy_bin:
            raise FileNotFoundError("未找到 agy 可执行文件")
        last_err: Exception | None = None
        for args in (("usage", "--json"), ("usage",)):
            proc = await asyncio.create_subprocess_exec(
                self.config.agy_bin,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass
                # 首次 --json 已 30s 超时时直接抛出，避免紧接着再跑 30s 文本版拖死小机内存
                raise TimeoutError(f"agy {' '.join(args)} 查询超时（>30s）")
            if proc.returncode != 0:
                last_err = RuntimeError(f"agy {' '.join(args)} 退出码 {proc.returncode}")
                continue
            output = stdout.decode("utf-8", errors="replace")
            try:
                return parse_usage(output, self.model_id)
            except RuntimeError as err:
                last_err = err
                if args == ("usage",):
                    raise
        raise last_err or RuntimeError("agy usage 查询失败")

    async def check_quota(self, *, force: bool = False, defer_refresh: bool = False) -> tuple[bool, QuotaSnapshot]:
        return await self.quota_guard.check(self._fetch_quota_snapshot, force=force, defer_refresh=defer_refresh)

    def schedule_deferred_quota_refresh(
        self,
        *,
        delay_sec: float = 4.0,
        is_busy: Callable[[], bool] | None = None,
    ) -> bool:
        """在推理空档期触发挂起的配额后台刷新。"""
        return self.quota_guard.schedule_deferred_refresh(
            self._fetch_quota_snapshot,
            delay_sec=delay_sec,
            is_busy=is_busy,
        )

    @staticmethod
    def _encode_image_block(path: Path) -> dict:
        mime, _ = mimetypes.guess_type(str(path))
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            mime = "image/jpeg"
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"type": "image", "data": b64, "mimeType": mime}

    async def generate(self, req: ReplyRequest) -> ReplyResult:
        async with self._io_lock:
            t0 = time.perf_counter()
            chosen_model = (req.model_override or self.model_id).strip()
            last_err: Exception | None = None
            for attempt in range(2):
                sid: str | None = None
                try:
                    await self._ensure_started()
                    sid, opened_new = await self._get_or_create_session(
                        req.scope_key,
                        target_model=chosen_model,
                        force_new=(req.reset_scope or attempt > 0),
                    )
                    effective_prompt = (req.full_prompt_fallback or req.prompt_text) if opened_new else req.prompt_text
                    prompt_blocks: list[dict] = [{"type": "text", "text": effective_prompt}]
                    for img_path in req.images:
                        prompt_blocks.append(self._encode_image_block(Path(img_path)))

                    search_queries: list[str] = []
                    result, raw_text = await self._rpc_call(
                        "session/prompt",
                        {"sessionId": sid, "prompt": prompt_blocks},
                        timeout=self.config.request_timeout_sec,
                        expected_session_id=sid,
                        search_queries_out=search_queries,
                    )
                    usage = result.get("usage") or {}
                    meta = self._session_meta.get(req.scope_key)
                    if isinstance(usage.get("totalTokens"), int):
                        self._session_tokens[req.scope_key] = int(usage["totalTokens"])
                        if meta is not None:
                            meta.tokens = int(usage["totalTokens"])
                    if meta is not None:
                        meta.turns_in_window += 1
                        meta.last_used_at = time.time()
                        if req.images:
                            meta.last_image_at = meta.last_used_at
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
                        model_name=chosen_model,
                        raw_text=raw_text,
                        usage=usage,
                        web_search_queries=tuple(dict.fromkeys(search_queries))[:6],
                        reply_bubbles=reply_bubbles,
                        integration_op=extract_integration_op(raw_text),
                    )
                except TimeoutError as err:
                    self._sessions.pop(req.scope_key, None)
                    self._session_models.pop(req.scope_key, None)
                    self._session_meta.pop(req.scope_key, None)
                    method = err.method if isinstance(err, _RpcTimeoutError) else "session/prompt"
                    timeout_sec = err.timeout_sec if isinstance(err, _RpcTimeoutError) else self.config.request_timeout_sec
                    if method in ("initialize", "session/new", "session/set_model"):
                        # 控制面阶段超时说明常驻进程已卡死或前序未清空，立即重建进程并在首次尝试时自愈重试
                        await self._terminate_proc()
                        if attempt == 0:
                            last_err = err
                            continue
                        raise TimeoutError(
                            f"模型 {chosen_model} 在 {method} 阶段超时（>{timeout_sec:g}s）"
                        ) from err
                    # 推理阶段超时：发取消通知后立即清理会话交棒给上层容灾路由，避免重复原地等
                    if sid:
                        await self._try_cancel_session(sid)
                    raise TimeoutError(
                        f"模型 {chosen_model} 推理超时（>{self.config.request_timeout_sec:g}s）"
                    ) from err
                except Exception as err:
                    last_err = err
                    # 若是进程崩溃或协议断线，清理后允许自动重建一次
                    if self._proc is None or self._proc.returncode is not None:
                        await self._terminate_proc()
                        continue
                    # 若只是单轮 JSON 格式/校验问题，且为首次尝试，新建干净会话重试一次
                    if attempt == 0:
                        self._sessions.pop(req.scope_key, None)
                        self._session_models.pop(req.scope_key, None)
                        self._session_meta.pop(req.scope_key, None)
                        continue
                    raise
            raise RuntimeError(f"agy acp 生成失败: {last_err}")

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
        """使用独立作用域会话执行轻量文本补全，绝不污染主聊天会话。"""
        async with self._io_lock:
            t0 = time.perf_counter()
            chosen_model = (model_override or self.model_id).strip()
            eff_timeout = float(timeout_sec) if timeout_sec and timeout_sec > 0 else min(float(self.config.request_timeout_sec), 25.0)
            last_err: Exception | None = None
            for attempt in range(2):
                sid: str | None = None
                try:
                    await self._ensure_started()
                    over_review_budget = self._session_tokens.get(scope_key, 0) >= 12000
                    sid, _opened = await self._get_or_create_session(
                        scope_key,
                        target_model=chosen_model,
                        force_new=(reset_scope or over_review_budget or attempt > 0),
                    )
                    prompt_blocks: list[dict] = [{"type": "text", "text": prompt_text}]
                    result, raw_text = await self._rpc_call(
                        "session/prompt",
                        {"sessionId": sid, "prompt": prompt_blocks},
                        timeout=eff_timeout,
                        expected_session_id=sid,
                    )
                    usage = result.get("usage") or {}
                    if isinstance(usage.get("totalTokens"), int):
                        self._session_tokens[scope_key] = int(usage["totalTokens"])
                    return raw_text, chosen_model, (time.perf_counter() - t0) * 1000.0, usage
                except TimeoutError as err:
                    self._sessions.pop(scope_key, None)
                    self._session_models.pop(scope_key, None)
                    self._session_meta.pop(scope_key, None)
                    method = err.method if isinstance(err, _RpcTimeoutError) else "session/prompt"
                    t_sec = err.timeout_sec if isinstance(err, _RpcTimeoutError) else eff_timeout
                    if method in ("initialize", "session/new", "session/set_model"):
                        await self._terminate_proc()
                        if attempt == 0:
                            last_err = err
                            continue
                        raise TimeoutError(f"复核模型 {chosen_model} 在 {method} 阶段超时（>{t_sec:g}s）") from err
                    if sid:
                        await self._try_cancel_session(sid)
                    raise TimeoutError(f"复核模型 {chosen_model} 推理超时（>{eff_timeout:g}s）") from err
                except Exception as err:
                    last_err = err
                    if self._proc is None or self._proc.returncode is not None:
                        await self._terminate_proc()
                        if attempt == 0:
                            continue
                    raise
            raise RuntimeError(f"agy acp 轻量补全失败: {last_err}")
