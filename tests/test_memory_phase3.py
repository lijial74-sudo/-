"""记忆系统 Phase 3 专项测试：SQLite 轻量海马体 2 跳图谱、三路 RRF 融合与两阶段 L3 情景展开。"""

from __future__ import annotations

import array
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.embedding_client import content_sha1, normalize_vector
from dafeiyu_lite.memory_cues import summarize_episode_cue, wants_episode_detail
from dafeiyu_lite.memory_graph import expand_graph_ppr, extract_entity_nodes
from dafeiyu_lite.persona import build_delta_turn_prompt, build_turn_prompt, load_reply_schema
from dafeiyu_lite.storage import EpisodeRecord, LiteStore


class MemoryPhase3Tests(unittest.TestCase):
    def test_extract_entities_and_two_hop_ppr_associative_recall(self) -> None:
        nodes_a = dict(extract_entity_nodes("老王是做独立游戏的朋友，最近在做像素肉鸽", subject="老王", trigger_tags="独立游戏,肉鸽"))
        nodes_b = dict(extract_entity_nodes("老王上周推荐了一部叫《迷宫饭》的番剧", subject="老王", trigger_tags="番剧,动画"))
        self.assertIn("老王", nodes_a)
        self.assertIn("独立游戏", nodes_a)
        self.assertIn("迷宫饭", nodes_b)

        edges = [
            *[(1, ent, w) for ent, w in nodes_a.items()],
            *[(2, ent, w) for ent, w in nodes_b.items()],
            (3, "小李", 1.0),
            (3, "羽毛球", 0.9),
        ]
        # 查询只提「独立游戏」（与记忆 2 零字面重合），应经由「独立游戏 -> 记忆1 -> 老王 -> 记忆2」2 跳激活记忆 2
        hits = expand_graph_ppr(query_entities=["独立游戏"], seed_memory_ids=[], edges=edges, max_results=5)
        hit_ids = [mid for mid, _sc in hits]
        self.assertIn(1, hit_ids)
        self.assertIn(2, hit_ids)
        self.assertNotIn(3, hit_ids)

    def test_sqlite_graph_edges_sync_backfill_and_three_way_rrf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "phase3.sqlite3"
            store = LiteStore(db_path)
            scope = "group:g1"

            m_a = store.add_memory(scope, "老王是做独立游戏的朋友，最近在做像素肉鸽", subject="老王", trigger_tags="独立游戏,肉鸽")
            m_b = store.add_memory(scope, "老王上周推荐了一部叫《迷宫饭》的番剧", subject="老王", trigger_tags="番剧,动画")
            m_c = store.add_memory(scope, "小张每天晚上去公园夜跑五公里", subject="小张", trigger_tags="夜跑,运动")
            assert m_a and m_b and m_c

            # 1) 验证无向量降级路径也能 2 跳捞出记忆 B（《迷宫饭》）
            fallback_recs, _ = store.hybrid_search_memories(
                scope, "独立游戏", None, model="gemini-embedding-2", dim=4, limit=10, include_fallback=False
            )
            fb_ids = [m.id for m in fallback_recs]
            self.assertIn(m_a, fb_ids)
            self.assertIn(m_b, fb_ids)
            self.assertNotIn(m_c, fb_ids)

            # 2) 验证三路 RRF（向量只命中 m_a，仍通过图谱 2 跳激活 m_b）
            v_a = normalize_vector(array.array("f", [1.0, 0.0, 0.0, 0.0]))
            v_b = normalize_vector(array.array("f", [0.0, 1.0, 0.0, 0.0]))
            v_c = normalize_vector(array.array("f", [0.0, 0.0, 1.0, 0.0]))
            store.upsert_memory_vector(m_a, model="gemini-embedding-2", dim=4, content_hash=content_sha1("a"), vec=v_a)
            store.upsert_memory_vector(m_b, model="gemini-embedding-2", dim=4, content_hash=content_sha1("b"), vec=v_b)
            store.upsert_memory_vector(m_c, model="gemini-embedding-2", dim=4, content_hash=content_sha1("c"), vec=v_c)
            rrf_recs, _ = store.hybrid_search_memories(
                scope, "独立游戏", v_a, model="gemini-embedding-2", dim=4, limit=10, include_fallback=False
            )
            rrf_ids = [m.id for m in rrf_recs]
            self.assertIn(m_a, rrf_ids)
            self.assertIn(m_b, rrf_ids)
            self.assertNotIn(m_c, rrf_ids)

            # 3) 验证 update / archive / backfill 保持边表完全同步、无残留脏边
            m_b2 = store.update_memory(scope, m_b, "老王推荐的番剧其实是《葬送的芙莉莲》", subject="老王", trigger_tags="番剧,芙莉莲")
            assert m_b2 is not None
            conn = sqlite3.connect(db_path)
            old_edges = conn.execute("SELECT COUNT(*) FROM memory_graph_edges WHERE memory_id=?", (m_b,)).fetchone()[0]
            new_edges = conn.execute("SELECT COUNT(*) FROM memory_graph_edges WHERE memory_id=?", (m_b2,)).fetchone()[0]
            self.assertEqual(old_edges, 0)
            self.assertGreater(new_edges, 0)

            # 模拟存量老库清空边表后幂等回填
            conn.execute("DELETE FROM memory_graph_edges")
            conn.commit()
            conn.close()
            rebuilt = store.backfill_memory_graph()
            self.assertEqual(rebuilt, 3)

    def test_two_stage_l3_episode_compact_vs_expanded(self) -> None:
        self.assertTrue(wants_episode_detail("还记得上次我们聊过的剧本吗"))
        self.assertTrue(wants_episode_detail("接着刚才那个话题继续说"))
        self.assertTrue(wants_episode_detail("你当时怎么说的原话"))
        self.assertFalse(wants_episode_detail("帮我写一个快速排序算法"))
        self.assertFalse(wants_episode_detail("今天吃什么晚饭好呢"))

        long_body = ("主人：我们讨论了半小时关于常州哪家银丝面最好吃。\n大肥鱼：我记得你说老街口那家汤头最鲜，还要加一块焖肉和溏心蛋！" * 6)[:300]
        cue = summarize_episode_cue(long_body, max_chars=85)
        self.assertLessEqual(len(cue), 85)
        self.assertTrue(cue.endswith("…"))

        now_ts = time.time()
        eps = [
            EpisodeRecord(
                id=1, scope_key="private:u1", start_turn_id=1, end_turn_id=6,
                started_at=now_ts - 7200, ended_at=now_ts - 7000, turn_count=6, content=long_body,
            ),
            EpisodeRecord(
                id=2, scope_key="private:u1", start_turn_id=7, end_turn_id=12,
                started_at=now_ts - 3600, ended_at=now_ts - 3400, turn_count=6, content=long_body,
            ),
        ]
        schema = load_reply_schema(AppConfig().schema_path)
        compact_full = build_turn_prompt(
            persona_text="P", schema=schema, scope_type="private", scope_name="私聊",
            sender_label="主人", is_owner=True, current_text="晚饭想吃面",
            recent_turns=[], recalled_memories=[], recalled_episodes=eps, expand_episodes=False,
            quoted_ref=None, quoted_raw_text="", image_status="none", available_stickers=(), allow_memory_write=True,
        ).prompt_text
        expanded_full = build_turn_prompt(
            persona_text="P", schema=schema, scope_type="private", scope_name="私聊",
            sender_label="主人", is_owner=True, current_text="还记得上次聊的面馆吗",
            recent_turns=[], recalled_memories=[], recalled_episodes=eps, expand_episodes=True,
            quoted_ref=None, quoted_raw_text="", image_status="none", available_stickers=(), allow_memory_write=True,
        ).prompt_text
        self.assertIn("过往对话线索", compact_full)
        self.assertIn("相关过往对话片段", expanded_full)
        self.assertLess(len(compact_full) + 400, len(expanded_full))

        compact_delta = build_delta_turn_prompt(
            schema=schema, scope_type="private", sender_label="主人", is_owner=True,
            current_text="晚饭想吃面", new_episodes=eps, expand_episodes=False, reuse_stickers=True,
        ).prompt_text
        expanded_delta = build_delta_turn_prompt(
            schema=schema, scope_type="private", sender_label="主人", is_owner=True,
            current_text="还记得上次聊的面馆吗", new_episodes=eps, expand_episodes=True, reuse_stickers=True,
        ).prompt_text
        self.assertIn("【过往线索】", compact_delta)
        self.assertIn("【过往片段】", expanded_delta)
        self.assertLess(len(compact_delta) + 400, len(expanded_delta))

    def test_webui_graph_stats_backfill_and_dossier_distill_endpoints(self) -> None:
        import asyncio
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.runtime_hub import RuntimeHub
        from dafeiyu_lite.webui import WebUIServer

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = AppConfig(
                    runtime_dir=root / "rt",
                    db_path=root / "rt" / "db.sqlite3",
                    settings_path=root / "rt" / "settings.json",
                )
                hub = RuntimeHub(cfg, load_persisted=False)
                scope = "group:g_ui"
                hub.store.add_memory(scope, "老王是做独立游戏的朋友，最近在做像素肉鸽", subject="老王", trigger_tags="独立游戏,肉鸽")
                hub.store.add_memory(scope, "老王上周推荐了一部叫《迷宫饭》的番剧", subject="老王", trigger_tags="番剧,迷宫饭")

                async with TestClient(TestServer(WebUIServer(hub).app)) as client:
                    r_lc = await client.get(f"/api/memory/lifecycle?scope={scope}")
                    self.assertEqual(r_lc.status, 200)
                    lc = await r_lc.json()
                    gd = lc["graph_and_dossiers"]
                    self.assertGreater(gd["edges_count"], 0)
                    self.assertEqual(gd["indexed_memories"], 2)
                    self.assertGreater(gd["unique_entities"], 0)
                    self.assertTrue(any(e["entity"] == "老王" for e in gd["top_entities"]))

                    r_bf = await client.post("/api/memory/graph/backfill", json={"scope_key": scope})
                    self.assertEqual(r_bf.status, 200)
                    bf = await r_bf.json()
                    self.assertTrue(bf["ok"])
                    self.assertIn("lifecycle", bf)

                    r_ds = await client.post("/api/memory/dossiers/distill", json={"scope_key": scope})
                    self.assertEqual(r_ds.status, 200)
                    ds = await r_ds.json()
                    self.assertTrue(ds["ok"])
                    self.assertTrue(ds["skipped"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
