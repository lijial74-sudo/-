"""推理后端抽象基类与数据结构。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ..guardrails import QuotaSnapshot


@dataclass(slots=True)
class ReplyRequest:
    """单次生成请求。"""

    scope_key: str
    prompt_text: str
    schema: dict
    images: tuple[Path, ...] = ()
    valid_stickers: tuple[str, ...] = ()
    allow_memory: bool = True
    allow_sticker_hint: bool = False
    reset_scope: bool = False
    model_override: str = ""
    full_prompt_fallback: str = ""


@dataclass(slots=True)
class ReplyResult:
    """统一结构化回复结果。"""

    reply: str
    sticker: str
    memory_op: dict
    latency_ms: float
    backend_name: str
    model_name: str
    raw_text: str
    usage: dict = field(default_factory=dict)
    web_search_queries: tuple[str, ...] = ()
    reply_bubbles: tuple[str, ...] = ()
    integration_op: dict | None = None


class LLMBackend(ABC):
    """官方 CLI 常驻协议后端接口。"""

    backend_name: str = "base"

    @abstractmethod
    async def start(self) -> None:
        """启动或预热常驻后端进程。"""

    @abstractmethod
    async def close(self) -> None:
        """优雅关闭常驻后端进程。"""

    @abstractmethod
    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        """检查当前订阅配额是否健康。"""

    @abstractmethod
    async def reset_scope(self, scope_key: str) -> None:
        """重置指定会话上下文（例如模拟重启或上下文过长轮换）。"""

    @abstractmethod
    async def generate(self, req: ReplyRequest) -> ReplyResult:
        """执行单轮推理并返回清洗后的结构化回复。"""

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
        """执行独立轻量文本补全（供后置复核等旁路任务复用常驻后端，默认未实现）。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 complete_text")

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
        """判断指定作用域是否已存在可安全复用的热窗口（默认不支持增量模式）。"""
        return False

    def get_session_snapshot(self, scope_key: str) -> dict:
        """返回指定作用域当前会话窗口的非敏感状态快照。"""
        return {"warm": False}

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
        """记录本轮已成功注入热窗口的记忆/情景 ID 与增量状态指纹，供后续去重。"""
        return None

    def get_session_injected_ids(self, scope_key: str) -> tuple[set[int], set[int]]:
        """返回指定作用域当前热窗口已注入过的 (memory_ids, episode_ids)。"""
        return set(), set()

    def get_session_delta_state(self, scope_key: str) -> dict[str, str]:
        """返回指定作用域当前热窗口最近一次注入的状态指纹（life_hash/stickers_sig/spacetime_date）。"""
        return {}
