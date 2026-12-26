"""记忆系统 Phase 2 专项测试：O(1) 动态预算打包、写入期时序冲突自动覆写与离线实体档案卡蒸馏。"""

from __future__ import annotations

import array
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from dafeiyu_lite.backends.base import LLMBackend, ReplyRequest, ReplyResult
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.embedding_client import EmbeddingResult, content_sha1, normalize_vector
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.memory_cues import detect_conflict_update, pack_memory_budget
from dafeiyu_lite.persona import build_turn_prompt, load_reply_schema
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.storage import MemoryRecord


class _Phase2MockBackend(LLMBackend):
    backend_name = "agy_acp"

    def __init__(self, *, reply_mem_op: dict | None = None, complete_payload: dict | None = None) -> None:
        self.reply_mem_op = reply_mem_op or {"action": "none", "target_id": None, "content": ""}
        self.complete_payload = complete_payload or {}
        self.complete_prompts: list[str] = []

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        return True, QuotaSnapshot(five_hour_remaining_pct=90.0, weekly_remaining_pct=90.0, checked_at=time.time())

    async def reset_scope(self, scope_key: str) -> None:
        return None

    async def generate(self, req: ReplyRequest) -> ReplyResult:
        raw = json.dumps({"reply": ["记下啦"], "sticker": "", "memory_op": self.reply_mem_op}, ensure_ascii=False)
        return ReplyResult(
            reply="记下啦",
            sticker="",
            memory_op=dict(self.reply_mem_op),
            latency_ms=10.0,
            backend_name=self.backend_name,
            model_name="gemini-helium-low",
            raw_text=raw,
            reply_bubbles=("记下啦",),
        )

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
        self.complete_prompts.append(prompt_text)
        return json.dumps(self.complete_payload, ensure_ascii=False), "gemini-helium-low", 15.0, {}


def _mk_mem(mid: int, content: str, *, tier: int = 2, subject: str = "", category: str = "group_note") -> MemoryRecord:
    ts = time.time()
    return MemoryRecord(
        id=mid,
        scope_key="group:g1",
        content=content,
        source="learned",
        category=category,
        status="active",
        supersedes_id=None,
        created_at=ts,
        updated_at=ts,
        tier=tier,
        importance=6 if tier == 2 else 2,
        subject=subject,
    )


class MemoryPhase2Tests(unittest.IsolatedAsyncioTestCase):
    def test_detect_conflict_update_precision(self) -> None:
        # 真实时序冲突（应覆写）
        self.assertTrue(detect_conflict_update("主人主力显卡是 RTX 4060", "主人换了主力显卡 RX 9060 XT"))
        self.assertTrue(detect_conflict_update("主人主力显卡是 RTX 4060", "主人现在主力显卡是 RX 9060 XT"))
        self.assertTrue(detect_conflict_update("主人住在南京", "主人搬到常州了"))
        self.assertTrue(detect_conflict_update("主人喝奶茶喜欢全糖", "主人喝奶茶现在喜欢无糖"))
        self.assertTrue(detect_conflict_update("主人常玩某款网游", "主人已经退坑那款网游了"))

        # 非冲突互补习惯（严禁误覆盖）
        self.assertFalse(
            detect_conflict_update(
                "小岚星期三买拿铁要在燕麦奶里加半勺肉桂粉。",
                "小岚星期五买拿铁要在燕麦奶里加半勺肉桂粉。",
            )
        )
        self.assertFalse(
            detect_conflict_update(
                "小岚星期三买拿铁要在燕麦奶里加肉桂粉。",
                "小岚星期三买拿铁要在燕麦奶里加半勺肉桂粉。",
            )
        )

    def test_pack_memory_budget_o1_and_dossier_priority(self) -> None:
        mems = [
            _mk_mem(1, "A" * 120, subject="阿强"),
            _mk_mem(2, "B" * 120, subject="阿强"),
            _mk_mem(3, "C" * 120, subject="阿强"),
            _mk_mem(4, "D" * 120, subject="阿强"),
            _mk_mem(5, "【阿强档案】设备：RX 9060 XT；常玩：MC；口味：无糖拿铁。", subject="阿强", category="entity_dossier"),
            _mk_mem(6, "E" * 90, subject="小美"),
            _mk_mem(7, "F" * 90, subject="老王", tier=3),
            _mk_mem(8, "G" * 90, subject="小李", tier=3),
            _mk_mem(9, "H" * 90, subject="小周", tier=3),
        ]
        packed = pack_memory_budget(mems, max_items=8, max_chars=480, max_sonnet=2, max_per_subject=3)
        # 实体档案卡必须排第 1
        self.assertEqual(packed[0].id, 5)
        self.assertEqual(packed[0].category, "entity_dossier")
        # 同 subject「阿强」命中档案卡后最多再留 1 条碎片（总计 <= 2 条）
        aq_items = [m for m in packed if m.subject == "阿强"]
        self.assertLessEqual(len(aq_items), 2)
        # 总字符严格受 O(1) 预算约束
        total_chars = sum(len(m.content) + 18 for m in packed)
        self.assertLessEqual(total_chars, 480)
        # Sonnet 数量不超上限
        self.assertLessEqual(sum(1 for m in packed if m.tier == 3), 2)

    async def test_online_conflict_auto_supersedes_and_protects_pinned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                embedding_dim=4,
                memory_conflict_threshold=0.78,
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            scope = "private:u1"
            old_id = hub.store.add_memory(scope, "主人主力显卡是 RTX 4060", tier=2, importance=6, subject="主人", trigger_tags="显卡,电脑")
            pin_id = hub.store.add_memory(scope, "主人住在南京（核心置顶）", tier=1, importance=10, pinned=True, subject="主人")
            vec_gpu = normalize_vector(array.array("f", [1.0, 0.0, 0.0, 0.0]))
            vec_city = normalize_vector(array.array("f", [0.0, 1.0, 0.0, 0.0]))
            hub.store.upsert_memory_vector(old_id, model=hub.embedding_client.model, dim=4, content_hash=content_sha1("old_gpu"), vec=vec_gpu)
            hub.store.upsert_memory_vector(pin_id, model=hub.embedding_client.model, dim=4, content_hash=content_sha1("old_city"), vec=vec_city)
            hub.embedding_client.is_available = lambda: True  # type: ignore[method-assign]

            # 1) 非置顶显卡状态更新：模型虽然输出 action="add"，系统应自动升级为 update 覆写旧记忆
            hub.embedding_client.embed_content = AsyncMock(
                return_value=EmbeddingResult(used=True, vector=vec_gpu, latency_ms=5.0)
            )  # type: ignore[method-assign]
            hub.backend = _Phase2MockBackend(
                reply_mem_op={"action": "add", "target_id": None, "content": "主人换了主力显卡 RX 9060 XT", "tier": "opus", "importance": 6, "subject": "主人"}
            )
            r1 = await hub.chat_turn(
                channel="qq_private",
                scope_key=scope,
                scope_type="private",
                scope_name="私聊",
                sender_id="u1",
                sender_label="主人",
                is_owner=True,
                text="我把主力显卡换成 RX 9060 XT 了",
            )
            self.assertTrue(r1["memory_saved"])
            active_mems = hub.store.list_memories(scope, status="active")
            superseded_mems = hub.store.list_memories(scope, status="superseded")
            self.assertEqual([m.id for m in superseded_mems], [old_id])
            gpu_active = [m for m in active_mems if "显卡" in m.content]
            self.assertEqual(len(gpu_active), 1)
            self.assertIn("RX 9060 XT", gpu_active[0].content)
            self.assertEqual(gpu_active[0].supersedes_id, old_id)
            self.assertIn("冲突覆写更新", hub.metrics[-1].memory_op)

            # 2) 置顶 Mythos 记忆绝不能被在线冲突自动覆写
            hub.embedding_client.embed_content = AsyncMock(
                return_value=EmbeddingResult(used=True, vector=vec_city, latency_ms=5.0)
            )  # type: ignore[method-assign]
            hub.backend = _Phase2MockBackend(
                reply_mem_op={"action": "add", "target_id": None, "content": "主人搬到常州了", "tier": "opus", "importance": 6, "subject": "主人"}
            )
            await hub.chat_turn(
                channel="qq_private",
                scope_key=scope,
                scope_type="private",
                scope_name="私聊",
                sender_id="u1",
                sender_label="主人",
                is_owner=True,
                text="我搬到常州住了",
            )
            still_pinned = [m for m in hub.store.list_memories(scope, status="active") if m.id == pin_id]
            self.assertEqual(len(still_pinned), 1)

    async def test_offline_entity_dossier_distillation_and_undo_and_prompt_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                entity_dossier_min_items=4,
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            scope = "group:g1"
            ids = [
                hub.store.add_memory(scope, "阿强平时用 AMD Radeon RX 9060 XT 显卡在 Windows 11 上写代码和做本地 GPU 渲染。", subject="阿强", trigger_tags="显卡,电脑"),
                hub.store.add_memory(scope, "阿强最喜欢玩 Minecraft，平时经常做各种轻量级桌面应用、Mod 和机器人开源项目。", subject="阿强", trigger_tags="Minecraft,开源"),
                hub.store.add_memory(scope, "阿强平时喝咖啡偏好无糖或微糖的热拿铁，不太喜欢太甜的奶茶和重糖类碳酸饮料。", subject="阿强", trigger_tags="咖啡,拿铁"),
                hub.store.add_memory(scope, "阿强经常在深夜折腾 GCP 俄勒冈轻量服务器与大肥鱼 Lite 的记忆和前端视觉升级。", subject="阿强", trigger_tags="GCP,服务器"),
            ]
            pin_id = hub.store.add_memory(scope, "阿强对芒果严重过敏，绝不能推荐芒果甜品。", pinned=True, tier=1, importance=10, subject="阿强")

            groups = hub.store.list_subject_groups_for_dossier(scope, min_items=4, min_chars=100)
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0][0], "阿强")
            self.assertEqual(len(groups[0][1]), 4)

            dossier_text = "【阿强档案】硬件：RX 9060 XT + Windows；兴趣：Minecraft、开源项目与大肥鱼 Lite 维护；饮食：偏爱热拿铁、少甜。"
            hub.backend = _Phase2MockBackend(
                complete_payload={
                    "source_ids": ids,
                    "content": dossier_text,
                    "trigger_tags": "阿强,显卡,Minecraft,咖啡",
                    "reason": "蒸馏阿强实体档案卡",
                }
            )
            res = await hub.consolidator.distill_entity_dossiers(hub, scope, force=False, max_groups=2)
            self.assertTrue(res["ok"])
            self.assertEqual(res["dossiers"], 1)
            self.assertEqual(res["absorbed"], 4)

            active = hub.store.list_memories(scope, status="active")
            dossiers = [m for m in active if m.category == "entity_dossier"]
            self.assertEqual(len(dossiers), 1)
            self.assertEqual(dossiers[0].subject, "阿强")
            self.assertIn("阿强", dossiers[0].trigger_tags)
            # 置顶记忆丝毫未动
            self.assertTrue(any(m.id == pin_id for m in active))
            # 4 条旧碎片被安全标为 superseded
            self.assertEqual(len(hub.store.list_memories(scope, status="superseded")), 4)

            # Prompt 渲染应明确标出实体卡标签
            schema = load_reply_schema(AppConfig().schema_path)
            prompt = build_turn_prompt(
                persona_text="P",
                schema=schema,
                scope_type="group",
                scope_name="测试群",
                sender_label="阿强",
                is_owner=True,
                current_text="聊点啥",
                recent_turns=[],
                recalled_memories=dossiers,
                quoted_ref=None,
                quoted_raw_text="",
                image_status="none",
                available_stickers=(),
                allow_memory_write=True,
            ).prompt_text
            self.assertIn("实体卡·阿强", prompt)

            # 日志支持一键撤销，4 条旧碎片完整恢复
            logs = hub.store.list_consolidation_logs(scope)
            self.assertEqual(len(logs), 1)
            self.assertTrue(hub.store.revert_consolidation_log(scope, logs[0].id))
            restored = hub.store.list_memories(scope, status="active")
            self.assertEqual(len(restored), 5)


if __name__ == "__main__":
    unittest.main()
