"""记忆系统 Phase 1 专项测试：Prompt 静动分离、Delta 热窗瘦身、状态 Diff 去重与闲聊零召回快路径。"""

from __future__ import annotations

import datetime
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from dafeiyu_lite.backends.agy_acp import AgyAcpBackend, _SessionMeta
from dafeiyu_lite.backends.base import LLMBackend, ReplyRequest, ReplyResult
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.decision_client import PreflightDecision
from dafeiyu_lite.embedding_client import EmbeddingResult
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.memory_cues import is_trivial_chitchat
from dafeiyu_lite.persona import build_delta_turn_prompt, build_turn_prompt, load_reply_schema
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.spacetime import build_compact_spacetime_note, build_spacetime_note
from dafeiyu_lite.storage import MemoryRecord, StickerRecord


class _WarmMockBackend(LLMBackend):
    backend_name = "agy_acp"

    def __init__(self) -> None:
        self.requests: list[ReplyRequest] = []
        self._warm: dict[str, dict] = {}

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        return True, QuotaSnapshot(five_hour_remaining_pct=90.0, weekly_remaining_pct=90.0, checked_at=time.time())

    async def reset_scope(self, scope_key: str) -> None:
        self._warm.pop(scope_key, None)

    async def generate(self, req: ReplyRequest) -> ReplyResult:
        self.requests.append(req)
        if req.reset_scope or req.scope_key not in self._warm:
            self._warm[req.scope_key] = {
                "persona_hash": "",
                "memory_ids": set(),
                "episode_ids": set(),
                "life_hash": "",
                "stickers_sig": "",
                "spacetime_date": "",
                "turns": 0,
            }
        self._warm[req.scope_key]["turns"] += 1
        return ReplyResult(
            reply="早安呀",
            sticker="",
            memory_op={"action": "none", "target_id": None, "content": ""},
            latency_ms=12.0,
            backend_name=self.backend_name,
            model_name=req.model_override or "gemini-helium-low",
            raw_text='{"reply":["早安呀"],"sticker":"","memory_op":{"action":"none","target_id":null,"content":""}}',
            reply_bubbles=("早安呀",),
        )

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
        st = self._warm.get(scope_key)
        return bool(st and st["turns"] > 0 and st["persona_hash"] == persona_hash)

    def record_session_injection(
        self,
        scope_key: str,
        *,
        persona_hash: str,
        memory_ids=(),
        episode_ids=(),
        has_images: bool = False,
        life_hash: str = "",
        stickers_sig: str = "",
        spacetime_date: str = "",
    ) -> None:
        st = self._warm.get(scope_key)
        if st is None:
            return
        st["persona_hash"] = persona_hash
        st["memory_ids"].update(memory_ids)
        st["episode_ids"].update(episode_ids)
        if life_hash:
            st["life_hash"] = life_hash
        if stickers_sig:
            st["stickers_sig"] = stickers_sig
        if spacetime_date:
            st["spacetime_date"] = spacetime_date

    def get_session_injected_ids(self, scope_key: str) -> tuple[set[int], set[int]]:
        st = self._warm.get(scope_key)
        if st is None:
            return set(), set()
        return set(st["memory_ids"]), set(st["episode_ids"])

    def get_session_delta_state(self, scope_key: str) -> dict[str, str]:
        st = self._warm.get(scope_key)
        if st is None:
            return {}
        return {
            "life_hash": st["life_hash"],
            "stickers_sig": st["stickers_sig"],
            "spacetime_date": st["spacetime_date"],
        }


class MemoryPhase1Tests(unittest.IsolatedAsyncioTestCase):
    def test_is_trivial_chitchat_precision(self) -> None:
        for msg in ("早安", "哈哈", "哈哈哈！", "哈哈早安", "晚安啦~", "嗯嗯", "收到", "OK", "在吗？", "谢谢", "贴贴"):
            self.assertTrue(is_trivial_chitchat(msg), f"should be trivial: {msg!r}")

        for msg in (
            "还记得我上次买的那副耳机吗",
            "帮我记住我下周三要去北京出差",
            "今天常州天气怎么样",
            "在吗？帮我看下这段 Python 报错",
            "我刚才说去喝美式咖啡",
            "早安，顺便问下显卡到了没",
            "你好，我家住址是XX路12号",
            "123456",
        ):
            self.assertFalse(is_trivial_chitchat(msg), f"must NOT be trivial: {msg!r}")

    def test_full_prompt_static_prefix_is_frozen_across_dynamic_changes(self) -> None:
        schema = load_reply_schema(AppConfig().schema_path)
        now_ts = time.time()
        pinned = [
            MemoryRecord(
                id=1, scope_key="private:u1", content="主人对芒果过敏",
                source="manual", category="fact", status="active", supersedes_id=None,
                created_at=now_ts, updated_at=now_ts, pinned=True, tier=1, importance=10,
            )
        ]
        recalled_a = [
            MemoryRecord(
                id=2, scope_key="private:u1", content="主人主力显卡是 RX 9060 XT",
                source="learned", category="fact", status="active", supersedes_id=None,
                created_at=now_ts, updated_at=now_ts, tier=2, importance=6,
            )
        ]
        recalled_b = [
            MemoryRecord(
                id=3, scope_key="private:u1", content="主人喜欢喝热拿铁",
                source="learned", category="fact", status="active", supersedes_id=None,
                created_at=now_ts, updated_at=now_ts, tier=2, importance=5,
            )
        ]

        p1 = build_turn_prompt(
            persona_text="STATIC_PERSONA_BODY",
            schema=schema,
            scope_type="private",
            scope_name="私聊",
            sender_label="主人",
            is_owner=True,
            current_text="第一句测试",
            recent_turns=[],
            recalled_memories=recalled_a,
            pinned_memories=pinned,
            quoted_ref=None,
            quoted_raw_text="",
            image_status="none",
            available_stickers=["肥鱼点赞"],
            allow_memory_write=True,
            spacetime_note="时空自知：2026-12-26 21:00",
            cognition_note="- 性格增量微调：温柔度 4/5。",
            dynamic_life_note="此刻在俄勒冈州散步，心情 85。",
            allow_mood_op=True,
        ).prompt_text

        p2 = build_turn_prompt(
            persona_text="STATIC_PERSONA_BODY",
            schema=schema,
            scope_type="private",
            scope_name="私聊",
            sender_label="主人",
            is_owner=True,
            current_text="第二句完全不同的消息",
            recent_turns=[],
            recalled_memories=recalled_b,
            pinned_memories=pinned,
            quoted_ref=None,
            quoted_raw_text="",
            image_status="none",
            available_stickers=["肥鱼心虚"],
            allow_memory_write=True,
            spacetime_note="时空自知：2026-12-26 21:47",
            cognition_note="- 性格增量微调：温柔度 4/5。",
            dynamic_life_note="此刻在俄勒冈州喝热可可，心情 92。",
            allow_mood_op=True,
        ).prompt_text

        marker = "## Mythos 核心常驻档案"
        self.assertIn(marker, p1)
        self.assertLess(p1.index(marker), p1.index("## Opus 长期记忆"))
        self.assertLess(p1.index("## Opus 长期记忆"), p1.index("## 此刻时空与生活状态"))
        prefix_end = p1.index("## Opus 长期记忆")
        self.assertEqual(p1[:prefix_end], p2[:prefix_end])

    def test_compact_spacetime_and_slim_delta_prompt_budget(self) -> None:
        schema = load_reply_schema(AppConfig().schema_path)
        now = datetime.datetime(2026, 12, 26, 13, 25, tzinfo=datetime.timezone.utc)
        full_st = build_spacetime_note(
            bot_location="美国俄勒冈州·达尔斯",
            bot_tz="America/Los_Angeles",
            user_location="江苏常州",
            user_tz="Asia/Shanghai",
            now_utc=now,
        )
        compact_st = build_compact_spacetime_note(
            bot_location="美国俄勒冈州·达尔斯",
            bot_tz="America/Los_Angeles",
            user_location="江苏常州",
            user_tz="Asia/Shanghai",
            now_utc=now,
        )
        self.assertLess(len(compact_st), 80)
        self.assertLess(len(compact_st), len(full_st) // 3)

        now_ts = time.time()
        stickers = [
            StickerRecord(
                id=i, legacy_id=f"s{i}", alias=f"肥鱼表情{i}", file_name=f"s{i}.gif",
                fmt="gif", is_exclusive=True, description="", tags="开心,互动", scene="日常聊天",
                enabled=True, usage_count=0, last_used_at=0.0, created_at=now_ts,
            )
            for i in range(12)
        ]
        delta = build_delta_turn_prompt(
            schema=schema,
            scope_type="private",
            sender_label="主人",
            is_owner=True,
            current_text="哈哈早安",
            new_memories=[],
            new_episodes=[],
            available_stickers=stickers,
            reuse_stickers=True,
            spacetime_note=compact_st,
            cognition_note="",
            allow_memory_write=True,
            allow_mood_op=True,
        ).prompt_text
        self.assertLess(len(delta), 220)
        self.assertIn("沿用上轮候选", delta)

    def test_agy_backend_delta_state_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(runtime_dir=Path(tmp) / "rt", db_path=Path(tmp) / "db.sqlite3")
            backend = AgyAcpBackend(cfg)
            backend._session_meta["private:u1"] = _SessionMeta(
                session_id="sid-1",
                model_id="gemini-helium-low",
                created_at=time.time(),
            )
            backend.record_session_injection(
                "private:u1",
                persona_hash="ph-1",
                memory_ids=[1, 2],
                episode_ids=[10],
                life_hash="lh-1",
                stickers_sig="normal:a,b",
                spacetime_date="2026-12-26:0",
            )
            state = backend.get_session_delta_state("private:u1")
            self.assertEqual(state, {"life_hash": "lh-1", "stickers_sig": "normal:a,b", "spacetime_date": "2026-12-26:0"})

    async def test_chat_turn_trivial_fast_path_and_delta_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                incremental_window_enabled=True,
                dynamic_routing_mode="auto",
                dynamic_effort_enabled=True,
                decision_enabled=True,
                decision_memory_rerank=True,
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            mock_backend = _WarmMockBackend()
            hub.backend = mock_backend
            hub.store.add_memory("private:u1", "主人最近在优化大肥鱼的记忆系统", tier=2, importance=6)

            emb_mock = AsyncMock(return_value=EmbeddingResult(used=False, vector=None, latency_ms=0.0))
            hub.embedding_client.is_available = lambda: True  # type: ignore[method-assign]
            hub.embedding_client.embed_content = emb_mock  # type: ignore[method-assign]
            pre_mock = AsyncMock(return_value=PreflightDecision(used=False))
            hub.decision_client.is_available = lambda: True  # type: ignore[method-assign]
            hub.decision_client.preflight = pre_mock  # type: ignore[method-assign]

            # 第 1 轮（纯寒暄）：命中快路径 -> 0 次向量请求、0 次远端 D2 preflight、0 条动态记忆召回
            r1 = await hub.chat_turn(
                channel="qq_private",
                scope_key="private:u1",
                scope_type="private",
                scope_name="私聊",
                sender_id="u1",
                sender_label="主人",
                is_owner=True,
                text="哈哈早安",
            )
            self.assertTrue(r1["memory_fast_path"])
            self.assertEqual(r1["recalled_memories"], 0)
            self.assertEqual(emb_mock.await_count, 0)
            self.assertEqual(pre_mock.await_count, 0)
            self.assertEqual(r1["window"]["mode"], "full")

            # 第 2 轮（同热窗纯寒暄）：进入瘦身 Delta 模式，跳过重复静态认知/规则/表情包，字符数显著骤降
            r2 = await hub.chat_turn(
                channel="qq_private",
                scope_key="private:u1",
                scope_type="private",
                scope_name="私聊",
                sender_id="u1",
                sender_label="主人",
                is_owner=True,
                text="嗯嗯",
            )
            self.assertTrue(r2["memory_fast_path"])
            self.assertEqual(r2["window"]["mode"], "delta")
            self.assertLess(r2["window"]["prompt_chars"], 450)
            self.assertEqual(emb_mock.await_count, 0)

            # 第 3 轮（携带真实记忆线索）：不走快路径，正常触发向量检索并召回记忆
            r3 = await hub.chat_turn(
                channel="qq_private",
                scope_key="private:u1",
                scope_type="private",
                scope_name="私聊",
                sender_id="u1",
                sender_label="主人",
                is_owner=True,
                text="我们的大肥鱼记忆系统优化得怎么样了",
            )
            self.assertFalse(r3["memory_fast_path"])
            self.assertGreaterEqual(emb_mock.await_count, 1)
            self.assertGreaterEqual(r3["recalled_memories"], 1)


if __name__ == "__main__":
    unittest.main()
