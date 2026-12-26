"""dafeiyu-lite 核心离线单元测试。"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from dafeiyu_lite import __version__  # noqa: E402
from dafeiyu_lite.backends import AgyAcpBackend, LLMBackend, ReplyRequest, ReplyResult  # noqa: E402
from dafeiyu_lite.backends.agy_acp import filter_and_sort_models, parse_usage  # noqa: E402
from dafeiyu_lite.config import AppConfig  # noqa: E402
from dafeiyu_lite.guardrails import QuotaGuard, QuotaPool, QuotaSnapshot, RateLimiter  # noqa: E402
from dafeiyu_lite.persona import build_turn_prompt, load_persona_text, load_reply_schema, parse_model_output  # noqa: E402
from dafeiyu_lite.qq_media import image_extension  # noqa: E402
from dafeiyu_lite.runtime_hub import RuntimeHub  # noqa: E402
from dafeiyu_lite.spacetime import build_spacetime_note, get_spacetime_snapshot, validate_timezone  # noqa: E402
from dafeiyu_lite.sticker_seed import seed_stickers_from_manifest  # noqa: E402
from dafeiyu_lite.storage import LiteStore  # noqa: E402
from dafeiyu_lite.webui import WebUIServer  # noqa: E402
from scripts.import_legacy_memories import import_all  # noqa: E402
from scripts.import_legacy_stickers import ALIAS_MAP, import_exclusive_stickers  # noqa: E402


class CoreTests(unittest.TestCase):
    def test_antigravity_uses_selected_model_quota(self) -> None:
        usage = (
            "Gemini Models\tWeekly Limit Remaining\t80%\t2026-12-13T01:29:09Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t99%\t2026-12-06T16:29:09Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t30%\t2026-12-11T08:26:01Z\n"
            "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
        )
        g_snap = parse_usage(usage, "gemini-4-neon-low")
        self.assertEqual(g_snap.weekly_remaining_pct, 80)
        self.assertEqual(g_snap.active_pool, "gemini")
        self.assertEqual([p.key for p in g_snap.pools], ["gemini", "claude"])
        claude_pool = next(p for p in g_snap.pools if p.key == "claude")
        self.assertEqual(claude_pool.weekly_remaining_pct, 30)
        self.assertEqual(claude_pool.five_hour_remaining_pct, 100)
        self.assertEqual(claude_pool.five_hour_reset_at, "")
        self.assertEqual(claude_pool.weekly_reset_at, "2026-12-11T08:26:01Z")

        c_snap = parse_usage(usage, "claude-sonnet-5-5-low")
        self.assertEqual(c_snap.weekly_remaining_pct, 30)
        self.assertEqual(c_snap.active_pool, "claude")
        self.assertEqual(len(c_snap.to_dict()["pools"]), 2)

        # 同时验证 `agy usage --json` 格式解析
        usage_json = (
            '{"status":"SUCCESS","command":{"name":"usage","data":{"groups":['
            '{"name":"Gemini Models","buckets":['
            '{"window":"weekly","remaining_fraction":0.8,"reset_time":"2026-12-13T01:29:09Z"},'
            '{"window":"5h","remaining_fraction":0.98,"reset_time":"2026-12-06T16:29:09Z"}]},'
            '{"name":"Claude and GPT models","buckets":['
            '{"window":"weekly","remaining_fraction":0.298,"reset_time":"2026-12-11T08:26:01Z"},'
            '{"window":"5h","remaining_fraction":1,"reset_time":"1970-01-01T00:00:00Z"}]}]}}}'
        )
        j_snap = parse_usage(usage_json, "gemini-4-neon-low")
        self.assertEqual(j_snap.five_hour_remaining_pct, 98.0)
        self.assertEqual(len(j_snap.pools), 2)
        self.assertAlmostEqual(j_snap.pools[1].weekly_remaining_pct, 29.8, places=1)
        self.assertEqual(j_snap.pools[1].five_hour_reset_at, "")

        with self.assertRaises(RuntimeError):
            parse_usage(usage.split("Claude")[0], "claude-opus-5-5-high")

    def test_filter_and_sort_models_excludes_orchestrator(self) -> None:
        raw = {
            "gemini-4-neon-high": "Gemini 4 Neon (High)",
            "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
            "gemini-pro-orchestrator": "Orchestrator (Carbon)",
            "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
            "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
            "gemini-4-neon-low": "Gemini 4 Neon (Low)",
            "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
            "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
        }
        filtered = filter_and_sort_models(raw)
        for mid, lbl in filtered.items():
            self.assertNotIn("orchestrator", mid.lower())
            self.assertNotIn("orchestrator", lbl.lower())
        self.assertEqual(
            list(filtered.keys()),
            [
                "gemini-4-neon-low",
                "gemini-4-neon-high",
                "gemini-4-carbon-low",
                "claude-opus-5-5-high",
                "claude-sonnet-5-5-low",
            ],
        )

    def test_persona_minimal_and_clean(self) -> None:
        cfg = AppConfig()
        text = load_persona_text(cfg.persona_path)
        byte_len = len(text.encode("utf-8"))
        self.assertLess(byte_len, 1500, f"极简人设应小于 1500 字节，当前为 {byte_len}")
        for required in ("大肥鱼", "鲸鱼尾巴", "女仆小裙子"):
            self.assertIn(required, text)
        for deprecated in (
            "file_download",
            "unified_tts_action",
            "get_setu",
            "tieba_share",
            "adjust_score",
            "Planner",
        ):
            self.assertNotIn(deprecated, text)

    def test_turns_persistence_and_scope_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.sqlite3"
            store = LiteStore(db_path)
            store.append_turn("group:g1", role="user", sender_id="u1", sender_label="老王", content="昨天显卡涨价了", msg_id="m1")
            store.append_turn("group:g1", role="assistant", sender_id="dafeiyu", sender_label="大肥鱼", content="确实离谱", msg_id="m2")
            store.append_turn("private:owner", role="user", sender_id="owner", sender_label="佐言", content="秘密约定123", msg_id="p1")

            # 重新打开连接，验证持久化与物理隔离
            store2 = LiteStore(db_path)
            g_turns = store2.recent_turns("group:g1", limit=10)
            p_turns = store2.recent_turns("private:owner", limit=10)
            self.assertEqual([t.content for t in g_turns], ["昨天显卡涨价了", "确实离谱"])
            self.assertEqual([t.content for t in p_turns], ["秘密约定123"])

            ref = store2.lookup_ref("group:g1", "m2")
            self.assertIsNotNone(ref)
            self.assertEqual(ref.content, "确实离谱")
            self.assertIsNone(store2.lookup_ref("group:g1", "p1"))

    def test_fts_recall_update_and_legacy_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "mem.sqlite3")
            group = Path(tmp) / "group.json"
            private = Path(tmp) / "private.json"
            group.write_text(json.dumps(["拓品 DX5 II 耳机"] + [f"群活动第{i}期" for i in range(49)]), encoding="utf-8")
            private.write_text(json.dumps([["note", "洗车店预约"]] + [f"个人计划{i}" for i in range(9)]), encoding="utf-8")
            g_added, p_added = import_all(store, group_json=group, private_json=private)
            self.assertGreaterEqual(g_added, 50)
            self.assertGreaterEqual(p_added, 10)

            # 幂等重复导入应返回 0 新增
            g_dup, p_dup = import_all(store, group_json=group, private_json=private)
            self.assertEqual((g_dup, p_dup), (0, 0))

            # 群聊检索耳机相关记忆，绝不包含私聊秘密
            hits = store.search_memories("group:guowang_fuxian", "拓品 DX5 II 耳机", limit=6)
            self.assertTrue(any("DX5 II" in h.content for h in hits))
            self.assertFalse(any("洗车店" in h.content for h in hits))

            # 群聊不可见私聊记忆，私聊可命中自己的记忆
            p_hits = store.search_memories("private:owner", "洗车店", limit=6)
            self.assertTrue(any("洗车店" in h.content for h in p_hits))
            g_leak = store.search_memories("group:guowang_fuxian", "洗车店", limit=6)
            self.assertFalse(any("洗车店" in h.content for h in g_leak))

            # 记忆新增与纠错覆盖
            mid = store.apply_memory_op(
                "group:guowang_fuxian",
                {"action": "add", "target_id": None, "content": "周末约了周六晚上八点开黑打守望"},
            )
            self.assertIsNotNone(mid)
            uid = store.apply_memory_op(
                "group:guowang_fuxian",
                {"action": "update", "target_id": mid, "content": "周末改约到周日晚上九点开黑打守望"},
            )
            self.assertIsNotNone(uid)
            active = store.list_memories("group:guowang_fuxian", status="active")
            superseded = store.list_memories("group:guowang_fuxian", status="superseded")
            self.assertTrue(any(m.id == uid and "周日晚上九点" in m.content for m in active))
            self.assertTrue(any(m.id == mid for m in superseded))

    def test_pending_media_window_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "media.sqlite3", media_window_sec=30)
            # 先发图后提问：同群同人在 30s 内命中
            m1, urls1, _ = store.link_pending_media("group:g1", "u1", text="", image_urls=("https://a.qpic.cn/1.jpg",), now=100.0)
            self.assertEqual(m1, "defer_image")
            self.assertEqual(urls1, ())

            # 跨人绝不能吃掉 u1 的图片
            m_other, urls_other, text_other = store.link_pending_media("group:g1", "u2", text="帮我看图", image_urls=(), now=105.0)
            self.assertEqual(m_other, "ready")
            self.assertEqual(urls_other, ())
            self.assertEqual(text_other, "帮我看图")

            # 同群 u1 在 10 秒后发文字提问命中挂起图片
            m2, urls2, text2 = store.link_pending_media("group:g1", "u1", text="帮我看看里面写了啥", image_urls=(), now=110.0)
            self.assertEqual(m2, "ready")
            self.assertEqual(urls2, ("https://a.qpic.cn/1.jpg",))
            self.assertEqual(text2, "帮我看看里面写了啥")

            # 超时（> 30s）自动过期不误关联
            store.link_pending_media("group:g1", "u1", text="", image_urls=("https://a.qpic.cn/2.jpg",), now=200.0)
            m3, urls3, _ = store.link_pending_media("group:g1", "u1", text="刚刚的图呢", image_urls=(), now=235.0)
            self.assertEqual(m3, "ready")
            self.assertEqual(urls3, ())

    def test_parse_model_output_and_prompt_builder(self) -> None:
        cfg = AppConfig()
        persona = load_persona_text(cfg.persona_path)
        schema = load_reply_schema(cfg.schema_path)
        bundle = build_turn_prompt(
            persona_text=persona,
            schema=schema,
            scope_type="group",
            scope_name="过往浮现",
            sender_label="佐言",
            is_owner=True,
            current_text="那后来呢",
            recent_turns=[],
            recalled_memories=[],
            quoted_ref=None,
            quoted_raw_text="",
            image_status="unavailable",
            available_stickers=("肥鱼心虚", "肥鱼累瘫"),
            allow_memory_write=True,
        )
        self.assertIn("unavailable", bundle.prompt_text)
        self.assertIn("那后来呢", bundle.prompt_text)

        # 带 Markdown 代码围栏与非法 sticker 应被清洗
        raw = '```json\n{"reply": "没看到图呀，重发一下。", "sticker": "不存在的图", "memory_op": {"action": "add", "target_id": null, "content": "测试记忆"}}\n```'
        reply, sticker, op = parse_model_output(raw, valid_stickers=("肥鱼心虚",), allow_memory=False)
        self.assertEqual(reply, "没看到图呀，重发一下。")
        self.assertEqual(sticker, "")
        self.assertEqual(op, {"action": "none", "target_id": None, "content": ""})

        # JSON 后带尾随杂项字符或多个对象时，应通过 raw_decode 容错提取而不报 Extra data
        raw_extra = (
            '{"reply": "这条带尾随文字也能稳稳解析！", "sticker": "", "memory_op": {"action": "none", "target_id": null, "content": ""}}'
            ' 附带一句多余尾巴 {"ignored": true}'
        )
        r_ex, s_ex, _ = parse_model_output(raw_extra, valid_stickers=("肥鱼心虚",), allow_memory=True)
        self.assertEqual(r_ex, "这条带尾随文字也能稳稳解析！")
        self.assertEqual(s_ex, "")

        # 长回复（>450 且 <=3000 字）不再被硬截断；超上限时优先按自然边界优雅收尾
        long_reply = "这是一段完整详细的回答内容。" * 60  # 780 字
        raw_long = json.dumps({"reply": long_reply, "sticker": "", "memory_op": {"action": "none", "target_id": None, "content": ""}}, ensure_ascii=False)
        r_long, _, _ = parse_model_output(raw_long, valid_stickers=(), allow_memory=False)
        self.assertEqual(r_long, long_reply)
        self.assertFalse(r_long.endswith("…"))

        over_reply = "第一句完整内容。第二句完整内容。第三句补充说明。第四句收尾文字。"
        raw_over = json.dumps({"reply": over_reply, "sticker": "", "memory_op": {"action": "none", "target_id": None, "content": ""}}, ensure_ascii=False)
        r_over, _, _ = parse_model_output(raw_over, valid_stickers=(), allow_memory=False, max_reply_chars=20)
        self.assertLessEqual(len(r_over), 20)
        self.assertTrue(r_over.endswith("。"))

        # QQ 超长回复自动按段落/句末标点分段，单条<=1000保持不变，极长严格限制<=4段
        from dafeiyu_lite.bot import split_qq_reply
        self.assertEqual(split_qq_reply("短回复"), ["短回复"])
        self.assertEqual(split_qq_reply("   "), [])

        two_part = ("第一部分详细说明内容。" * 60) + "\n\n" + ("第二部分补充细节内容。" * 55)
        parts = split_qq_reply(two_part, max_chunk_chars=1000, max_chunks=4)
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertTrue(parts[0].endswith("。"))
        self.assertEqual("".join(parts), two_part.replace("\n\n", ""))

        huge = "超长科普句子测试。" * 600  # 5400 字
        huge_parts = split_qq_reply(huge, max_chunk_chars=1000, max_chunks=4)
        self.assertEqual(len(huge_parts), 4)
        self.assertTrue(all(len(p) <= 1000 for p in huge_parts))
        self.assertTrue(huge_parts[-1].endswith("…"))

        # 气泡数组兼容解析：支持多气泡、超过4条合并尾部、以及旧版纯字符串回退
        from dafeiyu_lite.persona import parse_model_output_bubbles
        raw_arr = json.dumps(
            {
                "reply": ["哈哈真的假的", "本鱼昨晚也差点气死"],
                "sticker": "",
                "memory_op": {"action": "none", "target_id": None, "content": ""},
            },
            ensure_ascii=False,
        )
        arr_joined, arr_bubbles, _, _ = parse_model_output_bubbles(raw_arr, valid_stickers=(), allow_memory=False)
        self.assertEqual(arr_bubbles, ("哈哈真的假的", "本鱼昨晚也差点气死"))
        self.assertEqual(arr_joined, "哈哈真的假的\n本鱼昨晚也差点气死")

        raw_five = json.dumps(
            {
                "reply": ["一", "二", "三", "四", "五"],
                "sticker": "",
                "memory_op": {"action": "none", "target_id": None, "content": ""},
            },
            ensure_ascii=False,
        )
        _, five_bubbles, _, _ = parse_model_output_bubbles(raw_five, valid_stickers=(), allow_memory=False)
        self.assertEqual(five_bubbles, ("一", "二", "三", "四\n五"))

        # QQ 多气泡红线控制与拟人停顿区间
        from dafeiyu_lite.bot import human_bubble_delay_sec, prepare_qq_bubbles
        self.assertEqual(
            prepare_qq_bubbles(["一", "二", "三", "四"], scope_type="private", has_sticker=True),
            ["一", "二", "三\n四"],
        )
        self.assertEqual(
            prepare_qq_bubbles(["一", "二", "三", "四"], scope_type="private", has_sticker=False),
            ["一", "二", "三", "四"],
        )
        self.assertEqual(
            prepare_qq_bubbles(["一", "二", "三", "四"], scope_type="group", has_sticker=True),
            ["一", "二", "三", "四"],
        )
        self.assertEqual(
            prepare_qq_bubbles(["一", "二", "三", "四", "五"], scope_type="group", has_sticker=True),
            ["一", "二", "三", "四\n五"],
        )
        two_part_prepared = prepare_qq_bubbles([two_part], scope_type="private", has_sticker=False, max_chunk_chars=1000)
        self.assertEqual(len(two_part_prepared), 2)
        for sample in ("嗯", "哈哈真的假的啊", "这是一条稍微长一点点的日常吐槽气泡内容哦"):
            d = human_bubble_delay_sec(sample)
            self.assertGreaterEqual(d, 0.8)
            self.assertLessEqual(d, 1.8)

        # GIF 魔数识别与未送达标注
        self.assertEqual(image_extension(b"GIF89a\x01\x00"), ".gif")
        self.assertEqual(image_extension(b"GIF87a\x01\x00"), ".gif")
        with tempfile.TemporaryDirectory() as tmp:
            st = LiteStore(Path(tmp) / "undeliv.sqlite3")
            st.append_turn("group:u", role="assistant", sender_id="dafeiyu", sender_label="大肥鱼", content="原本的回复", sticker="肥鱼心虚")
            self.assertTrue(st.mark_last_assistant_undelivered("group:u"))
            last = st.recent_turns("group:u", limit=1)[0]
            self.assertTrue(last.content.startswith("[QQ发送超时未送达] "))
            self.assertEqual(last.sticker, "")

    def test_quota_guard_and_rate_limiter(self) -> None:
        calls = 0

        async def _run() -> None:
            nonlocal calls
            guard = QuotaGuard(ttl_sec=300, min_five_hour_pct=10.0, min_weekly_pct=15.0)

            async def ok_fetch() -> QuotaSnapshot:
                nonlocal calls
                calls += 1
                return QuotaSnapshot(five_hour_remaining_pct=90.0, weekly_remaining_pct=80.0, checked_at=0.0)

            ok1, _ = await guard.check(ok_fetch, now=10.0)
            ok2, _ = await guard.check(ok_fetch, now=100.0)
            self.assertTrue(ok1 and ok2)
            self.assertEqual(calls, 1)  # 命中缓存

            async def low_fetch() -> QuotaSnapshot:
                return QuotaSnapshot(five_hour_remaining_pct=5.0, weekly_remaining_pct=80.0, checked_at=0.0)

            # 超过 TTL 但仍在 stale_max_sec 内且缓存健康：先放行并在后台静默刷新
            bg_called = asyncio.Event()

            async def bg_fetch() -> QuotaSnapshot:
                bg_called.set()
                return QuotaSnapshot(five_hour_remaining_pct=88.0, weekly_remaining_pct=79.0, checked_at=0.0)

            ok_swr, snap_swr = await guard.check(bg_fetch, now=350.0)
            self.assertTrue(ok_swr)
            self.assertEqual(snap_swr.five_hour_remaining_pct, 90.0)
            await asyncio.wait_for(bg_called.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            self.assertEqual(guard.cached_snapshot.five_hour_remaining_pct, 88.0)

            # 非强制同步刷新（超 stale_max_sec）遇到超时故障时，若旧缓存健康则优雅降级不炸聊
            async def failing_fetch() -> QuotaSnapshot:
                raise TimeoutError("agy usage 查询超时（>30s）")

            ok_deg, snap_deg = await guard.check(failing_fetch, now=5000.0)
            self.assertTrue(ok_deg)
            self.assertEqual(snap_deg.five_hour_remaining_pct, 88.0)

            ok3, _ = await guard.check(low_fetch, force=True, now=5100.0)
            self.assertFalse(ok3)
            guard.cancel_background_refresh()

        asyncio.run(_run())

        limiter = RateLimiter(max_per_hour=2)
        self.assertTrue(limiter.try_acquire(now=1.0))
        self.assertTrue(limiter.try_acquire(now=2.0))
        self.assertFalse(limiter.try_acquire(now=3.0))
        self.assertTrue(limiter.try_acquire(now=3602.0))

    def test_exclusive_stickers_import_fts_and_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = LiteStore(tmp_path / "stk.sqlite3")
            stk_dir = tmp_path / "stickers"
            data = tmp_path / "data"
            data.mkdir()
            with sqlite3.connect(data / "MaiBot.db") as db:
                db.execute("""CREATE TABLE images(id INTEGER PRIMARY KEY, description TEXT,
                    full_path TEXT, query_count INTEGER, image_type TEXT, is_registered INTEGER,
                    is_banned INTEGER, no_file_flag INTEGER)""")
                for sid, alias in ALIAS_MAP.items():
                    image = data / f"{sid}.png"
                    image.write_bytes(b"fixture")
                    scene = {"肥鱼讨饭": "饿了讨饭求投喂", "肥鱼吐槽": "太离谱了"}.get(alias, alias)
                    db.execute("INSERT INTO images VALUES (?, ?, ?, 0, 'EMOJI', 1, 0, 0)",
                               (sid, f"大肥鱼专属 标签：{alias}；场景：{scene}", f"data/{image.name}"))
                db.execute("INSERT INTO images VALUES (1, '大肥鱼专属', 'data/338.png', 0, 'EMOJI', 1, 1, 0)")
            imported = import_exclusive_stickers(store, stickers_dir=stk_dir, backup_root=tmp_path)
            self.assertEqual(imported, 26)
            self.assertEqual(len(store.list_stickers(only_enabled=True)), 26)

            # 语境检索与防复读冷却：假设“肥鱼无语”刚用过，应退居冷却位，优先返回其他候选
            cands = store.select_candidate_stickers("太离谱了真无语", recent_aliases=("肥鱼无语",), limit=12)
            self.assertEqual(len(cands), 12)
            self.assertNotEqual(cands[0].alias, "肥鱼无语")

            # 精确别名与语义兜底匹配
            exact = store.resolve_sticker("肥鱼心虚")
            self.assertIsNotNone(exact)
            self.assertEqual(exact.alias, "肥鱼心虚")

            fuzzy = store.resolve_sticker("饿了讨饭求投喂", recent_aliases=())
            self.assertIsNotNone(fuzzy)
            self.assertIn(fuzzy.alias, ("肥鱼讨饭", "肥鱼干饭", "肥鱼开饭", "肥鱼敲锅"))

    def test_runtime_hub_tos_settings_persona_and_webui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "db.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)

            # 1) 严格个人合规校验
            ok_priv, _ = hub.check_tos_sender_allowed(
                scope_type="private", sender_id="o_priv", owner_private_openid="o_priv", owner_group_openid="o_grp"
            )
            deny_priv, _ = hub.check_tos_sender_allowed(
                scope_type="private", sender_id="stranger", owner_private_openid="o_priv", owner_group_openid="o_grp"
            )
            ok_grp, _ = hub.check_tos_sender_allowed(
                scope_type="group", sender_id="o_grp", owner_private_openid="o_priv", owner_group_openid="o_grp"
            )
            deny_grp, _ = hub.check_tos_sender_allowed(
                scope_type="group", sender_id="other_member", owner_private_openid="o_priv", owner_group_openid="o_grp"
            )
            self.assertTrue(ok_priv and ok_grp)
            self.assertFalse(deny_priv)
            self.assertFalse(deny_grp)

            # 解除群聊单人锁定后，白名单群内群友可触发且配置可持久化；陌生人私聊仍拦截
            hub.update_guardrails({"strict_tos_mode": False})
            self.assertFalse(cfg.strict_tos_mode)
            allow_other_grp, _ = hub.check_tos_sender_allowed(
                scope_type="group", sender_id="other_member", owner_private_openid="o_priv", owner_group_openid="o_grp"
            )
            still_deny_priv, _ = hub.check_tos_sender_allowed(
                scope_type="private", sender_id="stranger", owner_private_openid="o_priv", owner_group_openid="o_grp"
            )
            self.assertTrue(allow_other_grp)
            self.assertFalse(still_deny_priv)
            cfg_reload = AppConfig(settings_path=cfg.settings_path)
            cfg_reload.load_persisted_settings()
            self.assertFalse(cfg_reload.strict_tos_mode)
            hub.update_guardrails({"strict_tos_mode": True})

            # 2) 人设热更新与备份回滚
            orig = hub.get_persona()
            saved = hub.save_persona("测试新版极简人设\n大肥鱼")
            self.assertEqual(hub.get_persona(), "测试新版极简人设\n大肥鱼")
            rolled = hub.rollback_persona(saved["backup"])
            self.assertEqual(rolled.strip(), orig.strip())

            # 3) 护栏持久化
            hub.update_guardrails({"max_requests_per_hour": 42, "top_k_memories": 6})
            cfg2 = AppConfig(settings_path=cfg.settings_path)
            cfg2.load_persisted_settings()
            self.assertEqual(cfg2.max_requests_per_hour, 42)
            self.assertEqual(cfg2.top_k_memories, 6)

            # 4) 仅暴露 Google AI Plan 与 OpenAI GPT Plan，且兼容迁移历史 gemini_cli_acp 配置
            avail = hub.available_backends()
            self.assertEqual(set(avail.keys()), {"agy_acp", "codex_app_server"})
            self.assertIn("Google AI Plan", avail["agy_acp"]["label"])
            self.assertIn("OpenAI GPT Plan", avail["codex_app_server"]["label"])
            self.assertNotIn("gemini_cli_acp", avail)

            legacy_settings = root / "legacy_settings.json"
            legacy_settings.write_text(
                json.dumps({"backend": "gemini_cli_acp", "gemini_cli_model": "auto"}),
                encoding="utf-8",
            )
            cfg_legacy = AppConfig(settings_path=legacy_settings)
            cfg_legacy.load_persisted_settings()
            self.assertEqual(cfg_legacy.backend, "agy_acp")

            # 5) WebUI HTTP 接口全链路测试
            hub.store.upsert_sticker(alias="肥鱼心虚", file_name="x.jpg", fmt="jpg", tags="尴尬", scene="闯祸")

            async def _check_web() -> None:
                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    r0 = await client.get("/")
                    self.assertEqual(r0.status, 200)
                    html = await r0.text()
                    self.assertNotIn("__ASSET_VERSION__", html)
                    self.assertIn(f"/assets/styles.css?v={__version__}", html)
                    self.assertIn(f"/assets/pet.js?v={__version__}", html)
                    self.assertIn("pet-video-a", html)
                    self.assertIn("pet-menu", html)

                    ra = await client.get("/assets/styles.css")
                    self.assertEqual(ra.status, 200)
                    rb = await client.get("/assets/app.js")
                    self.assertEqual(rb.status, 200)
                    rp = await client.get("/assets/pet.js")
                    self.assertEqual(rp.status, 200)
                    rback = await client.get("/assets/mascot_back.png")
                    self.assertEqual(rback.status, 200)
                    for icon_name in ("icon_claude.png", "icon_openai.png", "icon_gemini.png"):
                        ricon = await client.get(f"/assets/{icon_name}")
                        self.assertEqual(ricon.status, 200)
                    rwebm = await client.get("/assets/pet/idle_breathe.webm")
                    self.assertEqual(rwebm.status, 200)
                    rwebm_bad = await client.get("/assets/pet/bad.png")
                    self.assertEqual(rwebm_bad.status, 400)
                    rbad = await client.get("/assets/secret.py")
                    self.assertEqual(rbad.status, 400)

                    # 拒绝已下线的 gemini_cli_acp 切换请求
                    r_bad_bk = await client.post("/api/backend", json={"backend": "gemini_cli_acp", "model": "auto"})
                    self.assertEqual(r_bad_bk.status, 400)

                    r1 = await client.get("/api/status")
                    self.assertEqual(r1.status, 200)
                    d1 = await r1.json()
                    self.assertEqual(d1["version"], __version__)
                    self.assertTrue(d1["strict_tos_mode"])
                    self.assertIn("model_display", d1)

                    r2 = await client.get("/api/stickers")
                    self.assertEqual(r2.status, 200)
                    d2 = await r2.json()
                    self.assertEqual(len(d2["items"]), 1)

                    r3 = await client.post("/api/memories", json={"scope_key": "group:g1", "content": "测试Web添加记忆"})
                    self.assertEqual(r3.status, 200)
                    r3b = await client.post("/api/memories", json={"scope_key": "group:g1", "content": "最新一条Web记忆条目"})
                    self.assertEqual(r3b.status, 200)
                    r4 = await client.get("/api/memories?scope=group:g1")
                    d4 = await r4.json()
                    self.assertEqual(len(d4["items"]), 2)
                    self.assertEqual(d4["items"][0]["content"], "最新一条Web记忆条目")
                    self.assertEqual(d4["counts"]["manual"], 2)

                    r5 = await client.get("/api/guardrails")
                    self.assertEqual(r5.status, 200)
                    d5 = await r5.json()
                    self.assertEqual(d5["max_requests_per_hour"], 42)

                    # 模拟手机端上传无扩展名的 JPEG 图片（应通过文件魔数自动识别为 .jpg）
                    from aiohttp import FormData

                    form = FormData()
                    form.add_field("file", b"\xff\xd8\xff\xe0testjpeg", filename="image", content_type="image/jpeg")
                    form.add_field("alias", "手机测试图")
                    form.add_field("tags", "测试")
                    form.add_field("scene", "测试场景")
                    r6 = await client.post("/api/stickers", data=form)
                    self.assertEqual(r6.status, 200)
                    d6 = await r6.json()
                    self.assertEqual(d6["item"]["file_name"], "手机测试图.jpg")
                    self.assertEqual(d6["item"]["fmt"], "jpg")

            asyncio.run(_check_web())

            # 6) 推理或配额阶段失败时：记录带异常类名的指标，并将用户原提问保留到短期上下文防追问断档
            class _FailingBackend:
                backend_name = "mock_fail"

                async def check_quota(self, *, force: bool = False):
                    raise TimeoutError("模拟配额超时")

                async def close(self) -> None:
                    pass

            hub.backend = _FailingBackend()  # type: ignore[assignment]
            with self.assertRaises(TimeoutError):
                asyncio.run(
                    hub.chat_turn(
                        channel="qq_group",
                        scope_key="group:fail_ctx",
                        scope_type="group",
                        scope_name="测试群",
                        sender_id="u1",
                        sender_label="群友A",
                        is_owner=False,
                        text="为什么常熟阿诺打了九龙之力还没死？",
                        persist_turns=True,
                    )
                )
            turns = hub.store.recent_turns("group:fail_ctx", limit=10)
            self.assertEqual(len(turns), 2)
            self.assertEqual(turns[0].content, "为什么常熟阿诺打了九龙之力还没死？")
            self.assertIn("未成功回答", turns[1].content)
            self.assertIn("TimeoutError", hub.metrics[-1].note)

    def test_model_failover_routing_cooldown_and_sticker_min_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                backend="agy_acp",
                agy_model="gemini-4-neon-low",
                fallback_model_1="claude-sonnet-5-5-low",
                fallback_model_2="gemini-4-hydrogen-low",
                model_routing_enabled=True,
                model_cooldown_sec=120,
                sticker_min_gap_turns=2,
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "route.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)
            hub.agy_model_catalog = {
                "gemini-4-neon-low": "Gemini 4 Neon (Low)",
                "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
                "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
                "gemini-4-hydrogen-low": "Gemini 4 Hydrogen (Low)",
            }
            hub.store.upsert_sticker(alias="肥鱼心虚", file_name="x.jpg", fmt="jpg", tags="心虚", scene="尴尬")

            class _RoutingMockBackend(LLMBackend):
                backend_name = "agy_acp"

                def __init__(self) -> None:
                    self.quota_guard = QuotaGuard()
                    self.fail_models: set[str] = set()
                    self.quota = QuotaSnapshot(
                        five_hour_remaining_pct=90.0,
                        weekly_remaining_pct=80.0,
                        checked_at=0.0,
                        active_pool="gemini",
                        pools=(
                            QuotaPool("gemini", "Gemini 模型池", 90.0, 80.0),
                            QuotaPool("claude", "Claude & GPT 模型池", 100.0, 40.0),
                        ),
                    )
                    self.seen_calls: list[tuple[str, str]] = []

                async def start(self) -> None:
                    pass

                async def reset_scope(self, scope_key: str) -> None:
                    pass

                async def check_quota(self, *, force: bool = False):
                    return True, self.quota

                async def generate(self, req):
                    model = req.model_override or "gemini-4-neon-low"
                    self.seen_calls.append((model, req.prompt_text))
                    if model in self.fail_models:
                        raise TimeoutError(f"{model} timeout")
                    return ReplyResult(
                        reply=f"由 {model} 回答",
                        sticker="肥鱼心虚",
                        memory_op={"action": "none", "target_id": None, "content": ""},
                        latency_ms=123.0,
                        backend_name="agy_acp",
                        model_name=model,
                        raw_text="{}",
                    )

                async def close(self) -> None:
                    pass

            mock = _RoutingMockBackend()
            hub.backend = mock  # type: ignore[assignment]

            # 1) 主模型 Neon 失败 -> 自动路由到 Claude Sonnet 5.5，且带运行态自知与表情包
            mock.fail_models = {"gemini-4-neon-low"}
            r1 = asyncio.run(
                hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:rt",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="第一轮测试",
                    persist_turns=True,
                )
            )
            self.assertEqual(r1["model"], "claude-sonnet-5-5-low")
            self.assertEqual(r1["routed_from"], "gemini-4-neon-low")
            self.assertEqual(r1["sticker"], "肥鱼心虚")
            self.assertIn("自动容灾模型路由", mock.seen_calls[-1][1])
            self.assertIn("Claude Sonnet 5.5 (Low)", mock.seen_calls[-1][1])
            self.assertIn("时空自知", mock.seen_calls[-1][1])

            # 2) 短熔断期内 Neon 冷却 + Claude 池耗尽 -> 直接跳过两者直达保底 Hydrogen；
            # 且刚发过 1 张表情包，本轮进入软冷却（仍提供候选允许绝佳时机破例，Prompt 含软冷却提示）
            mock.fail_models = set()
            mock.quota = QuotaSnapshot(
                five_hour_remaining_pct=90.0,
                weekly_remaining_pct=80.0,
                checked_at=0.0,
                active_pool="gemini",
                pools=(
                    QuotaPool("gemini", "Gemini 模型池", 90.0, 80.0),
                    QuotaPool("claude", "Claude & GPT 模型池", 0.0, 0.0),
                ),
            )
            mock.seen_calls.clear()
            r2 = asyncio.run(
                hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:rt",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="第二轮测试（绝佳时机破例）",
                    persist_turns=True,
                )
            )
            self.assertEqual([m for m, _ in mock.seen_calls], ["gemini-4-hydrogen-low"])
            self.assertEqual(r2["model"], "gemini-4-hydrogen-low")
            self.assertEqual(r2["sticker"], "肥鱼心虚")
            self.assertGreater(r2["candidate_stickers"], 0)
            self.assertIn("软冷却", mock.seen_calls[-1][1])

            # 3) 连续 2 轮已发表情包 -> 第 3 轮触发防刷屏硬保险（blocked，不传候选且强置空 sticker）
            r3 = asyncio.run(
                hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:rt",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="第三轮测试（连发硬休息）",
                    persist_turns=True,
                )
            )
            self.assertEqual(r3["sticker"], "")
            self.assertEqual(r3["candidate_stickers"], 0)
            self.assertIn("休息一下", mock.seen_calls[-1][1])

            # 4) 休息 1 轮后连发记录清零 -> 第 4 轮回到软冷却窗口（绝佳时机仍可破例）
            r4 = asyncio.run(
                hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:rt",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="第四轮测试",
                    persist_turns=True,
                )
            )
            self.assertEqual(r4["sticker"], "肥鱼心虚")

            # 4) 路由配置禁止填入 Orchestrator，并可正常保存与持久化
            with self.assertRaises(ValueError):
                hub.update_routing_config({"fallback_1": "gemini-pro-orchestrator-neon"})
            hub.update_routing_config({"fallback_1": "gemini-4-carbon-low", "fallback_2": "gemini-4-hydrogen-low"})
            cfg_re = AppConfig(settings_path=cfg.settings_path)
            cfg_re.load_persisted_settings()
            self.assertEqual(cfg_re.fallback_model_1, "gemini-4-carbon-low")
            self.assertEqual(cfg_re.sticker_min_gap_turns, 2)

    def test_quota_guard_deferred_refresh_and_failure_cooldown(self) -> None:
        async def _run() -> None:
            guard = QuotaGuard(ttl_sec=60, stale_max_sec=3600, failure_cooldown_sec=300)
            calls = 0

            async def ok_fetch() -> QuotaSnapshot:
                nonlocal calls
                calls += 1
                return QuotaSnapshot(five_hour_remaining_pct=92.0, weekly_remaining_pct=70.0, checked_at=0.0)

            ok1, _ = await guard.check(ok_fetch, now=10.0)
            self.assertTrue(ok1)
            self.assertEqual(calls, 1)

            # defer_refresh=True 时超 TTL 不立即拉起 fetcher
            ok2, snap2 = await guard.check(ok_fetch, now=100.0, defer_refresh=True)
            self.assertTrue(ok2)
            self.assertEqual(snap2.five_hour_remaining_pct, 92.0)
            self.assertEqual(calls, 1)

            # 忙碌窗口应跳过执行并保持挂起标记
            started_busy = guard.schedule_deferred_refresh(ok_fetch, delay_sec=0.01, is_busy=lambda: True)
            self.assertTrue(started_busy)
            await asyncio.sleep(0.05)
            self.assertEqual(calls, 1)

            # 空闲窗口应顺利完成刷新
            started_idle = guard.schedule_deferred_refresh(ok_fetch, delay_sec=0.01, is_busy=lambda: False)
            self.assertTrue(started_idle)
            await asyncio.sleep(0.05)
            self.assertEqual(calls, 2)

            # 刷新失败后进入 failure_cooldown_sec 冷却期，不再反复重试
            fail_calls = 0

            async def failing_fetch() -> QuotaSnapshot:
                nonlocal fail_calls
                fail_calls += 1
                raise TimeoutError("agy usage --json 超时")

            guard._cache.checked_at = 0.0  # type: ignore[union-attr]
            ok3, _ = await guard.check(failing_fetch, now=5000.0, defer_refresh=False)
            self.assertTrue(ok3)
            self.assertEqual(fail_calls, 1)
            # 仍在冷却期内，即使超 stale_max_sec 也不重复调用 failing_fetch
            ok4, _ = await guard.check(failing_fetch, now=5100.0, defer_refresh=False)
            self.assertTrue(ok4)
            self.assertEqual(fail_calls, 1)
            guard.cancel_background_refresh()

        asyncio.run(_run())

    def test_agy_acp_session_filter_and_control_plane_timeout_recovery(self) -> None:
        import json as _json
        from unittest.mock import patch

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = AppConfig(
                    agy_bin="mock-agy",
                    request_timeout_sec=5.0,
                    runtime_dir=Path(tmp) / "runtime",
                    agy_sandbox_dir=Path(tmp) / "sandbox",
                )
                backend = AgyAcpBackend(cfg)

                # 1) _rpc_call 传入 expected_session_id 时应过滤其他旧会话的残留分片
                lines = [
                    (_json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "old-sid", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "旧串台文本"}}}}) + "\n").encode(),
                    (_json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "new-sid", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "正确文本"}}}}) + "\n").encode(),
                    (_json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"usage": {"totalTokens": 12}}}) + "\n").encode(),
                ]

                class _FakeStdout:
                    def __init__(self, payload_lines: list[bytes]) -> None:
                        self._lines = list(payload_lines)

                    async def readline(self) -> bytes:
                        return self._lines.pop(0) if self._lines else b""

                class _FakeStdin:
                    def __init__(self) -> None:
                        self.written: list[dict] = []

                    def write(self, data: bytes) -> None:
                        self.written.append(_json.loads(data.decode("utf-8")))

                    async def drain(self) -> None:
                        pass

                class _FakeProc:
                    def __init__(self, payload_lines: list[bytes]) -> None:
                        self.returncode = None
                        self.stdout = _FakeStdout(payload_lines)
                        self.stdin = _FakeStdin()

                backend._proc = _FakeProc(lines)  # type: ignore[assignment]
                _, collected = await backend._rpc_call(
                    "session/prompt",
                    {"sessionId": "new-sid", "prompt": []},
                    timeout=2.0,
                    expected_session_id="new-sid",
                )
                self.assertEqual(collected, "正确文本")

                # 2) session/new 控制面超时应终止卡死进程并在首次尝试自愈重试；session/prompt 超时应取消会话并直接抛出
                from dafeiyu_lite.backends.agy_acp import _RpcTimeoutError

                term_calls = 0
                cancel_sids: list[str] = []
                session_attempts = 0

                async def fake_ensure_started() -> None:
                    pass

                async def fake_terminate_proc() -> None:
                    nonlocal term_calls
                    term_calls += 1

                async def fake_try_cancel(sid: str) -> None:
                    cancel_sids.append(sid)

                async def fake_get_or_create(scope_key: str, *, target_model: str | None = None, force_new: bool = False) -> tuple[str, bool]:
                    nonlocal session_attempts
                    session_attempts += 1
                    if session_attempts == 1:
                        raise _RpcTimeoutError("session/new", 12.0)
                    return "sid-ok", True

                async def fake_rpc_prompt(
                    method: str,
                    params: dict,
                    *,
                    timeout: float = 45.0,
                    expected_session_id: str | None = None,
                    search_queries_out: list[str] | None = None,
                ):
                    if params.get("prompt") and "触发推理超时" in str(params):
                        raise _RpcTimeoutError("session/prompt", timeout)
                    return {"usage": {"totalTokens": 10}}, '{"reply":"自愈成功","sticker":"","memory_op":{"action":"none","target_id":null,"content":""}}'

                backend._ensure_started = fake_ensure_started  # type: ignore[method-assign]
                backend._terminate_proc = fake_terminate_proc  # type: ignore[method-assign]
                backend._try_cancel_session = fake_try_cancel  # type: ignore[method-assign]
                backend._get_or_create_session = fake_get_or_create  # type: ignore[method-assign]
                backend._rpc_call = fake_rpc_prompt  # type: ignore[method-assign]

                ok_res = await backend.generate(
                    ReplyRequest(scope_key="group:test", prompt_text="你好", schema={}, model_override="gemini-4-neon-medium")
                )
                self.assertEqual(ok_res.reply, "自愈成功")
                self.assertEqual(term_calls, 1)
                self.assertEqual(session_attempts, 2)

                with self.assertRaises(TimeoutError) as ctx:
                    await backend.generate(
                        ReplyRequest(scope_key="group:test", prompt_text="触发推理超时", schema={}, model_override="gemini-4-neon-medium")
                    )
                self.assertIn("推理超时", str(ctx.exception))
                self.assertEqual(cancel_sids, ["sid-ok"])

                # 3) agy usage --json 超时应立即止损，绝不连跑第二次 usage
                spawn_count = 0

                class _HangProc:
                    returncode = None

                    async def communicate(self):
                        await asyncio.sleep(0.05)
                        return b"", b""

                    def kill(self) -> None:
                        pass

                    async def wait(self) -> int:
                        return -9

                async def fake_exec(*args, **kwargs):
                    nonlocal spawn_count
                    spawn_count += 1
                    return _HangProc()

                orig_wait_for = asyncio.wait_for

                async def fast_wait_for(coro, timeout=None):
                    return await orig_wait_for(coro, timeout=0.005)

                with patch("dafeiyu_lite.backends.agy_acp.asyncio.create_subprocess_exec", side_effect=fake_exec), \
                     patch("dafeiyu_lite.backends.agy_acp.asyncio.wait_for", side_effect=fast_wait_for):
                    with self.assertRaises(TimeoutError):
                        await backend._fetch_quota_snapshot()
                self.assertEqual(spawn_count, 1)

        asyncio.run(_run())

    def test_spacetime_note_bot_oregon_and_user_beijing(self) -> None:
        cfg = AppConfig(
            bot_location_label="美国俄勒冈州 The Dalles（测试机房）",
            bot_timezone="America/Los_Angeles",
        )
        # 1) 冬令时基准用例：2026-12-12 02:40 UTC -> 俄勒冈 2026-12-11 周五 18:40 (UTC-8) / 北京 2026-12-12 周六 10:40 (UTC+8)
        now_winter = datetime.datetime(2026, 12, 12, 2, 40, tzinfo=datetime.timezone.utc)
        winter_note = build_spacetime_note(
            bot_location=cfg.bot_location_label,
            bot_tz=cfg.bot_timezone,
            user_location=cfg.user_location_label,
            user_tz=cfg.user_timezone,
            now_utc=now_winter,
        )
        for token in ("俄勒冈", "2026-12-11 周五 18:40", "UTC-8", "2026-12-12 周六 10:40", "UTC+8", "北京时间", "相差 16 小时"):
            self.assertIn(token, winter_note)

        # 2) 夏令时基准用例：2026-07-01 12:00 UTC -> 俄勒冈 05:00 (UTC-7) / 北京 20:00 (UTC+8)，相差 15 小时
        now_summer = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=datetime.timezone.utc)
        summer_note = build_spacetime_note(
            bot_location=cfg.bot_location_label,
            bot_tz=cfg.bot_timezone,
            user_location=cfg.user_location_label,
            user_tz=cfg.user_timezone,
            now_utc=now_summer,
        )
        self.assertIn("05:00", summer_note)
        self.assertIn("UTC-7", summer_note)
        self.assertIn("20:00", summer_note)
        self.assertIn("相差 15 小时", summer_note)

        # 3) 时区数据缺失或无效时安全回退（不抛异常，bot 回退 UTC-8）
        fallback_note = build_spacetime_note(
            bot_location=cfg.bot_location_label,
            bot_tz="Invalid/Zone",
            user_location=cfg.user_location_label,
            user_tz=cfg.user_timezone,
            now_utc=now_winter,
        )
        self.assertIn("UTC-8", fallback_note)

        # 4) 验证 build_turn_prompt 正确将时空自知注入当前会话上下文
        persona = load_persona_text(cfg.persona_path)
        schema = load_reply_schema(cfg.schema_path)
        bundle = build_turn_prompt(
            persona_text=persona,
            schema=schema,
            scope_type="group",
            scope_name="过往浮现",
            sender_label="佐言",
            is_owner=True,
            current_text="现在几点啦",
            recent_turns=[],
            recalled_memories=[],
            quoted_ref=None,
            quoted_raw_text="",
            image_status="none",
            available_stickers=("肥鱼心虚",),
            allow_memory_write=True,
            spacetime_note="时空自知：测试",
        )
        self.assertIn("时空自知：测试", bundle.prompt_text)

    def test_spacetime_snapshot_validate_and_persist_via_guardrails(self) -> None:
        self.assertEqual(validate_timezone("America/Los_Angeles"), "America/Los_Angeles")
        with self.assertRaises(ValueError):
            validate_timezone("Mars/Olympus_Mons")

        snap = get_spacetime_snapshot(
            bot_location="美国俄勒冈州",
            bot_tz="America/Los_Angeles",
            user_location="中国",
            user_tz="Asia/Shanghai",
            now_utc=datetime.datetime(2026, 12, 12, 2, 40, tzinfo=datetime.timezone.utc),
        )
        self.assertEqual(snap["bot_offset"], "UTC-8")
        self.assertEqual(snap["user_offset"], "UTC+8")
        self.assertEqual(snap["diff_hours"], "16")
        self.assertIn("时空自知", snap["note"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "db.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)

            async def _check() -> None:
                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    # 1) 非法时区应被拒绝返回 400
                    r_bad = await client.post("/api/guardrails", json={"bot_timezone": "Bad/Zone"})
                    self.assertEqual(r_bad.status, 400)

                    # 2) 合法修改应生效并持久化到 settings.json，且 /api/status 同步返回最新 spacetime
                    r_ok = await client.post(
                        "/api/guardrails",
                        json={
                            "bot_location_label": "美国纽约机房",
                            "bot_timezone": "America/New_York",
                            "user_location_label": "日本东京",
                            "user_timezone": "Asia/Tokyo",
                        },
                    )
                    self.assertEqual(r_ok.status, 200)
                    r_st = await client.get("/api/status")
                    d_st = await r_st.json()
                    self.assertEqual(d_st["spacetime"]["bot_location"], "美国纽约机房")
                    self.assertEqual(d_st["spacetime"]["bot_timezone"], "America/New_York")
                    self.assertEqual(d_st["spacetime"]["user_timezone"], "Asia/Tokyo")
                    self.assertEqual(d_st["spacetime"]["user_time_label"], "当地时间")

            asyncio.run(_check())
            cfg_re = AppConfig(settings_path=cfg.settings_path)
            cfg_re.load_persisted_settings()
            self.assertEqual(cfg_re.bot_location_label, "美国纽约机房")
            self.assertEqual(cfg_re.bot_timezone, "America/New_York")
            self.assertEqual(cfg_re.user_timezone, "Asia/Tokyo")

    def test_startup_quota_retry_populates_last_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "retry.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)

            class _FlakyQuotaBackend:
                backend_name = "mock_retry"

                def __init__(self) -> None:
                    self.calls = 0

                async def start(self) -> None:
                    pass

                async def close(self) -> None:
                    pass

                async def check_quota(self, *, force: bool = False):
                    self.calls += 1
                    if self.calls == 1:
                        raise TimeoutError("冷启动首次查询超时")
                    return True, QuotaSnapshot(
                        five_hour_remaining_pct=95.0,
                        weekly_remaining_pct=77.0,
                        checked_at=1.0,
                        raw_summary="mock ok",
                    )

            mock = _FlakyQuotaBackend()
            hub.backend = mock  # type: ignore[assignment]

            async def _run() -> None:
                await hub.start(warmup_backend=True, quota_retry_delays=(0.01, 0.02))
                self.assertIsNone(hub.last_quota)
                await asyncio.sleep(0.08)
                self.assertIsNotNone(hub.last_quota)
                self.assertEqual(hub.last_quota.five_hour_remaining_pct, 95.0)
                self.assertEqual(mock.calls, 2)
                await hub.close()

            asyncio.run(_run())

    def test_sticker_seed_from_manifest_idempotent(self) -> None:
        png_1x1 = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x02"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LiteStore(root / "seed.sqlite3")
            stk_dir = root / "stickers"
            stk_dir.mkdir(parents=True, exist_ok=True)
            (stk_dir / "fish_ok.png").write_bytes(png_1x1)
            manifest_path = root / "stickers_manifest.json"

            # 1) 清单不存在时平稳返回 0
            self.assertEqual(seed_stickers_from_manifest(store, stk_dir, manifest_path), 0)

            # 2) 含 2 条（其中 1 条图片文件缺失），应仅插入存在的 1 条
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "stickers": [
                            {
                                "alias": "肥鱼测试",
                                "file_name": "fish_ok.png",
                                "fmt": "png",
                                "is_exclusive": True,
                                "tags": "初始标签",
                                "scene": "测试场景",
                                "description": "初始描述",
                                "enabled": True,
                            },
                            {
                                "alias": "缺失图",
                                "file_name": "missing.png",
                                "fmt": "png",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.assertEqual(seed_stickers_from_manifest(store, stk_dir, manifest_path), 1)
            rec = store.get_sticker_by_alias("肥鱼测试")
            self.assertIsNotNone(rec)
            self.assertEqual(rec.tags, "初始标签")

            # 3) 幂等再次执行返回 0，且不会覆盖用户在 WebUI 中修改过的 tags
            self.assertEqual(seed_stickers_from_manifest(store, stk_dir, manifest_path), 0)
            store.update_sticker(rec.id, tags="用户自定义标签")
            self.assertEqual(seed_stickers_from_manifest(store, stk_dir, manifest_path), 0)
            rec_after = store.get_sticker_by_alias("肥鱼测试")
            self.assertIsNotNone(rec_after)
            self.assertEqual(rec_after.tags, "用户自定义标签")

    def test_memory_ordering_source_filter_near_dup_and_private_learning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "mem_v056.sqlite3")
            # 1) 不同来源与更新时间，验证 list_memories 按最近更新倒序与 source 过滤
            m_leg = store.add_memory("group:g1", "群里早期习惯用老台式机调试", source="legacy", category="legacy_note", now=100.0)
            m_man = store.add_memory("group:g1", "佐言平时常用便携解码耳放听歌", source="manual", category="webui_note", now=200.0)
            m_lrn = store.add_memory("group:g1", "小王最近换了一副开放式平板耳机", source="learned", category="group_note", now=300.0)
            self.assertIsNotNone(m_leg)
            self.assertIsNotNone(m_man)
            self.assertIsNotNone(m_lrn)

            ordered = store.list_memories("group:g1")
            self.assertEqual([m.id for m in ordered], [m_lrn, m_man, m_leg])

            learned_only = store.list_memories("group:g1", source="learned")
            self.assertEqual(len(learned_only), 1)
            self.assertEqual(learned_only[0].id, m_lrn)

            counts = store.count_memories_by_source("group:g1")
            self.assertEqual(counts, {"all": 3, "learned": 1, "manual": 1, "legacy": 1, "consolidated": 0})

            # 2) 近重复写入应被自动拦截，但完全不同的事实可正常写入
            dup_id = store.add_memory("group:g1", "小王最近换了一副开放式平板大耳机", source="learned", now=310.0)
            self.assertIsNone(dup_id)
            diff_id = store.add_memory("group:g1", "本周五晚上大家一起去吃潮汕牛肉火锅", source="learned", now=320.0)
            self.assertIsNotNone(diff_id)

            # 3) search_memories 对短闲聊问题也能同时保底召回最新 learned 与 manual 记忆
            recalled = store.search_memories("group:g1", "在吗？", limit=5)
            recalled_ids = {m.id for m in recalled}
            self.assertIn(diff_id, recalled_ids)
            self.assertIn(m_man, recalled_ids)

            # 4) list_scopes 统计 learned_memories 且按最近活跃排序
            store.append_turn("private:owner", role="user", sender_id="owner", sender_label="佐言", content="私聊测试", created_at=500.0)
            scopes = store.list_scopes()
            self.assertEqual(scopes[0]["scope_key"], "private:owner")
            g1_scope = next(s for s in scopes if s["scope_key"] == "group:g1")
            self.assertEqual(g1_scope["learned_memories"], 2)

            # 5) 私聊在开启 allow_memory_write 时允许独立学习并严格隔离
            cfg = AppConfig()
            persona = load_persona_text(cfg.persona_path)
            schema = load_reply_schema(cfg.schema_path)
            priv_bundle = build_turn_prompt(
                persona_text=persona,
                schema=schema,
                scope_type="private",
                scope_name="主人私聊",
                sender_label="佐言",
                is_owner=True,
                current_text="帮我记住我周三去出差",
                recent_turns=[],
                recalled_memories=[],
                quoted_ref=None,
                quoted_raw_text="",
                image_status="none",
                available_stickers=(),
                allow_memory_write=True,
            )
            self.assertIn("记忆仅限本私聊独立存储", priv_bundle.prompt_text)
            self.assertIn("主动学习、三级记忆分级与纠错规则", priv_bundle.prompt_text)

    def test_webui_memories_source_filter_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "mem_api.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)
            hub.store.add_memory("group:g_api", "历史记忆一条", source="legacy", now=100.0)
            hub.store.add_memory("group:g_api", "自主学习新梗一条", source="learned", now=200.0)

            async def _run() -> None:
                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    res_learned = await client.get("/api/memories?scope=group:g_api&source=learned")
                    self.assertEqual(res_learned.status, 200)
                    d_learned = await res_learned.json()
                    self.assertEqual(len(d_learned["items"]), 1)
                    self.assertEqual(d_learned["items"][0]["source"], "learned")
                    self.assertEqual(d_learned["counts"]["all"], 2)
                    self.assertEqual(d_learned["counts"]["learned"], 1)

            asyncio.run(_run())

    def test_pinned_memories_draft_recall_and_prompt_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "pinned.sqlite3")
            # 1) 置顶记忆支持排序、原地更新与作用域物理隔离
            m_norm = store.add_memory("group:g1", "普通记录：群友讨论周末聚餐地点", source="learned", now=100.0)
            m_pin = store.add_memory(
                "group:g1",
                "核心约定：群友A对海鲜严重过敏，推荐餐厅时要避开海鲜",
                source="manual",
                pinned=True,
                trigger_tags="聚餐,点菜,美食",
                now=90.0,
            )
            m_priv = store.add_memory("private:owner", "私聊置顶：主机密码提示与私人日程", source="manual", pinned=True, now=200.0)
            self.assertIsNotNone(m_norm)
            self.assertIsNotNone(m_pin)
            self.assertIsNotNone(m_priv)

            listed = store.list_memories("group:g1")
            self.assertEqual(listed[0].id, m_pin)
            self.assertTrue(listed[0].pinned)
            self.assertEqual(listed[0].trigger_tags, "聚餐,点菜,美食")
            self.assertEqual(store.count_pinned_memories("group:g1"), 1)
            # count_memories_by_source 保持严格 4 键结构
            self.assertEqual(store.count_memories_by_source("group:g1"), {"all": 2, "learned": 1, "manual": 1, "legacy": 0, "consolidated": 0})

            # 原地切换置顶与更新内容继承置顶状态
            pinned_only = store.list_pinned_memories("group:g1")
            self.assertEqual([m.id for m in pinned_only], [m_pin])
            self.assertFalse(any(m.id == m_priv for m in pinned_only))

            upd_pin = store.set_memory_pin("group:g1", m_norm, pinned=True, trigger_tags="周末")
            self.assertIsNotNone(upd_pin)
            self.assertTrue(upd_pin.pinned)
            new_id = store.update_memory("group:g1", m_norm, "更新记录：群友周末改去爬山", source="manual")
            self.assertIsNotNone(new_id)
            refetched = store.list_pinned_memories("group:g1")
            self.assertTrue(any(m.id == new_id and m.pinned for m in refetched))

            # 2) 通用草稿反查：不保底、仅凭草稿中出现的新线索/触发词捞出主轮未召回的记忆
            for idx in range(5):
                store.add_memory("group:g1", f"近期无关杂记第{idx}条关于游戏更新补丁", source="learned", now=300.0 + idx)
            m_hidden = store.add_memory(
                "group:g1",
                "佐言其实不喝含糖碳酸饮料，只喜欢无糖乌龙茶",
                source="manual",
                pinned=False,
                trigger_tags="口渴,点外卖,买水",
                now=150.0,
            )
            self.assertIsNotNone(m_hidden)
            # 用户未提“饮料/点外卖”，但草稿回复提到了相关词汇时，草稿反查精准捞出（排除已召回 ID）
            missed = store.search_memories_for_draft("group:g1", "天气这么热，不如点外卖带瓶可乐解解渴？", exclude_ids={m_pin, new_id})
            self.assertTrue(any(m.id == m_hidden for m in missed))
            self.assertFalse(any(m.id == m_priv for m in missed))

            # 3) 核心常驻记忆区块在主 Prompt 中优先出现且自动去重
            cfg = AppConfig()
            bundle = build_turn_prompt(
                persona_text=load_persona_text(cfg.persona_path),
                schema=load_reply_schema(cfg.schema_path),
                scope_type="group",
                scope_name="测试群",
                sender_label="佐言",
                is_owner=True,
                current_text="晚上吃啥",
                recent_turns=[],
                recalled_memories=pinned_only,
                pinned_memories=pinned_only,
                quoted_ref=None,
                quoted_raw_text="",
                image_status="none",
                available_stickers=(),
                allow_memory_write=True,
            )
            self.assertIn("Mythos 核心常驻档案", bundle.prompt_text)
            self.assertIn("（无命中相关长期记忆）", bundle.prompt_text)
            sp_note = build_spacetime_note(
                bot_location="美国",
                bot_tz="America/Los_Angeles",
                user_location="中国",
                user_tz="Asia/Shanghai",
            )
            self.assertIn("绝不覆盖长期记忆", sp_note)

    def test_post_review_gateway_universal_quality_routing_and_fail_open(self) -> None:
        from dafeiyu_lite.backends.base import LLMBackend
        from dafeiyu_lite.decision_client import PostflightDecision, PreflightDecision

        class _FakeD2:
            def __init__(self, *, available: bool = True, action: str = "pass", raise_err: bool = False) -> None:
                self.available = available
                self.action = action
                self.raise_err = raise_err
                self.post_calls = 0

            def is_available(self) -> bool:
                return self.available

            async def preflight(self, **_kw):
                return PreflightDecision(used=False)

            async def postflight(self, **_kw):
                self.post_calls += 1
                if self.raise_err:
                    raise TimeoutError("模拟 D2 超时")
                if self.action == "rewrite":
                    return PostflightDecision(
                        used=True,
                        action="rewrite",
                        memory_conflict=0.88,
                        ai_slop=0.82,
                        severity_choice="needs_revision",
                        severity_confidence=0.9,
                        latency_ms=135.0,
                    )
                return PostflightDecision(
                    used=True,
                    action="pass",
                    severity_choice="pass",
                    severity_confidence=0.94,
                    latency_ms=120.0,
                )

        class _SelfReviseFakeBackend(LLMBackend):
            backend_name = "agy_acp"

            def __init__(self, *, quota_snap: QuotaSnapshot) -> None:
                self.quota_guard = QuotaGuard(ttl_sec=300, min_five_hour_pct=10.0, min_weekly_pct=10.0)
                self.snap = quota_snap
                self.model_catalog = {
                    "gemini-4-neon-low": "Gemini 4 Neon (Low)",
                    "gemini-4-hydrogen-low": "Gemini 4 Hydrogen (Low)",
                }
                self.gen_calls: list[dict] = []
                self.complete_calls: list[dict] = []

            async def start(self) -> None:
                return None

            async def close(self) -> None:
                return None

            async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
                return True, self.snap

            async def reset_scope(self, scope_key: str) -> None:
                return None

            async def generate(self, req: ReplyRequest) -> ReplyResult:
                self.gen_calls.append({"model": req.model_override, "prompt": req.prompt_text})
                if "本轮内部纠偏指令" in req.prompt_text:
                    draft = "海鲜我记得你不能碰的呀，喝杯无糖乌龙茶配个清淡热菜好不好？"
                elif "推荐点啥" in req.prompt_text:
                    draft = "作为一个AI助手，很高兴为您提供建议，推荐点一份冰镇可乐和麻辣海鲜锅（微笑）。"
                else:
                    draft = "在呢！"
                return ReplyResult(
                    reply=draft,
                    sticker="",
                    memory_op={"action": "none", "target_id": None, "content": ""},
                    latency_ms=120.0,
                    backend_name="agy_acp",
                    model_name=req.model_override or "gemini-4-neon-low",
                    raw_text="{}",
                )

            async def complete_text(self, **kwargs) -> tuple[str, str, float, dict]:
                self.complete_calls.append(kwargs)
                raise AssertionError("极简闭环不应调用独立微调模型 complete_text")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                healthy_snap = QuotaSnapshot(
                    five_hour_remaining_pct=90.0,
                    weekly_remaining_pct=90.0,
                    checked_at=0.0,
                    active_pool="gemini",
                    pools=(QuotaPool("gemini", "Gemini 模型池", 90.0, 90.0),),
                )
                cfg = AppConfig(
                    runtime_dir=root / "runtime",
                    db_path=root / "runtime" / "rev.sqlite3",
                    persona_path=root / "persona.md",
                    persona_backup_dir=root / "runtime" / "backups",
                    settings_path=root / "runtime" / "settings.json",
                    stickers_dir=root / "stickers",
                    agy_sandbox_dir=root / "runtime" / "agy",
                    codex_sandbox_dir=root / "runtime" / "codex",
                    post_review_mode="smart",
                )
                shutil.copy2(AppConfig().persona_path, cfg.persona_path)

                # 场景 1：smart 模式跳过极短寒暄；实质对话由 D2 检出问题后直接打回原主力模型自修 1 次
                hub = RuntimeHub(cfg, load_persisted=False)
                fake = _SelfReviseFakeBackend(quota_snap=healthy_snap)
                hub.backend = fake
                hub.agy_model_catalog = dict(fake.model_catalog)
                hub.decision_client = _FakeD2(available=True, action="rewrite")
                hub.store.add_memory("group:g1", "群友B海鲜过敏不能吃海鲜", source="manual", pinned=True, now=10.0)
                hub.store.add_memory("private:owner", "绝密私聊秘密XYZ", source="manual", pinned=True, now=10.0)

                r_short = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="群友B",
                    is_owner=False,
                    text="在吗",
                    allow_memory=False,
                    persist_turns=True,
                )
                self.assertEqual(r_short["reply"], "在呢！")
                self.assertFalse(r_short["review"]["triggered"])
                self.assertEqual(len(fake.complete_calls), 0)

                r_sub = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="群友B",
                    is_owner=False,
                    text="刚下班好累，今天推荐点啥吃呀",
                    allow_memory=False,
                    persist_turns=True,
                )
                self.assertEqual(len(fake.complete_calls), 0)
                self.assertEqual(len(fake.gen_calls), 3)  # 短寒暄 + 初稿 + 原主力自修 1 次
                self.assertEqual(fake.gen_calls[-1]["model"], "gemini-4-neon-low")
                self.assertIn("本轮内部纠偏指令", fake.gen_calls[-1]["prompt"])
                self.assertIn("海鲜过敏", fake.gen_calls[-1]["prompt"])
                self.assertNotIn("绝密私聊秘密XYZ", fake.gen_calls[-1]["prompt"])
                self.assertTrue(r_sub["review"]["triggered"])
                self.assertTrue(r_sub["review"]["rewritten_by_primary"])
                self.assertIn("无糖乌龙茶", r_sub["reply"])
                self.assertTrue(hub.metrics[-1].review_status.startswith("自修(主力)"))

                # 场景 2：D2 不可用 -> 零延迟 Fail-Open 放行，绝不调用额外模型
                fake2 = _SelfReviseFakeBackend(quota_snap=healthy_snap)
                hub.backend = fake2
                hub.decision_client = _FakeD2(available=False)
                r_off = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="群友B",
                    is_owner=False,
                    text="今天推荐点啥喝的呢",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertFalse(r_off["review"]["triggered"])
                self.assertEqual(len(fake2.gen_calls), 1)
                self.assertEqual(len(fake2.complete_calls), 0)

                # 场景 3：D2 超时异常 -> Fail-Open 自动放行原稿，绝不中断正常聊天
                fake3 = _SelfReviseFakeBackend(quota_snap=healthy_snap)
                hub.backend = fake3
                hub.decision_client = _FakeD2(available=True, raise_err=True)
                r_to = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="群友B",
                    is_owner=False,
                    text="今天推荐点啥呢",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertTrue(r_to["review"]["triggered"])
                self.assertFalse(r_to["review"]["revised"])
                self.assertIn("作为一个AI助手", r_to["reply"])
                self.assertTrue(hub.metrics[-1].review_status.startswith("放行("))

                # 场景 4：always 模式对极短寒暄也质检，off 模式不质检
                cfg.post_review_mode = "always"
                fake4 = _SelfReviseFakeBackend(quota_snap=healthy_snap)
                d2_always = _FakeD2(available=True, action="pass")
                hub.backend = fake4
                hub.decision_client = d2_always
                await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="群友B",
                    is_owner=False,
                    text="hi",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertEqual(d2_always.post_calls, 1)

                cfg.post_review_mode = "off"
                fake5 = _SelfReviseFakeBackend(quota_snap=healthy_snap)
                d2_off = _FakeD2(available=True, action="rewrite")
                hub.backend = fake5
                hub.decision_client = d2_off
                await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="群友B",
                    is_owner=False,
                    text="今天推荐点啥呢",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertEqual(d2_off.post_calls, 0)
                self.assertEqual(len(fake5.gen_calls), 1)

        asyncio.run(_run())

    def test_webui_memory_pin_and_post_review_guardrails_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "api_v0516.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)

            async def _run() -> None:
                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    # 1) 新增置顶记忆与触发词、筛选 pinned、原地取消置顶
                    res_add = await client.post(
                        "/api/memories",
                        json={
                            "scope_key": "group:g_pin",
                            "content": "佐言偏好无糖黑咖啡",
                            "pinned": True,
                            "trigger_tags": "提神,咖啡",
                        },
                    )
                    self.assertEqual(res_add.status, 200)
                    mid = (await res_add.json())["id"]

                    res_pin_list = await client.get("/api/memories?scope=group:g_pin&source=pinned")
                    self.assertEqual(res_pin_list.status, 200)
                    d_pin = await res_pin_list.json()
                    self.assertEqual(d_pin["pinned_count"], 1)
                    self.assertEqual(d_pin["items"][0]["id"], mid)
                    self.assertTrue(d_pin["items"][0]["pinned"])

                    res_unpin = await client.patch(
                        f"/api/memories/{mid}",
                        json={"scope_key": "group:g_pin", "pinned": False},
                    )
                    self.assertEqual(res_unpin.status, 200)
                    self.assertFalse((await res_unpin.json())["pinned"])

                    # 2) 保存并持久化后置质检门控配置（旧版废弃字段被安全忽略）
                    res_gr = await client.post(
                        "/api/guardrails",
                        json={
                            "post_review_mode": "always",
                            "decision_rewrite_threshold": 0.71,
                            "post_review_model": "legacy-ignored-model",
                        },
                    )
                    self.assertEqual(res_gr.status, 200)
                    d_gr = (await res_gr.json())["guardrails"]
                    self.assertEqual(d_gr["post_review_mode"], "always")
                    self.assertEqual(d_gr["decision_rewrite_threshold"], 0.71)
                    self.assertNotIn("post_review_model", d_gr)

                    cfg_reloaded = AppConfig(settings_path=cfg.settings_path)
                    cfg_reloaded.load_persisted_settings()
                    self.assertEqual(cfg_reloaded.post_review_mode, "always")
                    self.assertEqual(cfg_reloaded.decision_rewrite_threshold, 0.71)

            asyncio.run(_run())

    def test_agy_acp_rpc_collects_native_search_web_and_cancels_permission(self) -> None:
        from dafeiyu_lite.backends.agy_acp import AgyAcpBackend

        class _FakeWriter:
            def __init__(self) -> None:
                self.lines: list[dict] = []

            def write(self, data: bytes) -> None:
                self.lines.append(json.loads(data.decode("utf-8")))

            async def drain(self) -> None:
                return None

        class _FakeReader:
            def __init__(self, messages: list[dict]) -> None:
                self._queue = [(json.dumps(m, ensure_ascii=False) + "\n").encode("utf-8") for m in messages]

            async def readline(self) -> bytes:
                return self._queue.pop(0) if self._queue else b""

        class _FakeProc:
            def __init__(self, messages: list[dict]) -> None:
                self.stdin = _FakeWriter()
                self.stdout = _FakeReader(messages)
                self.returncode = None

        async def _run() -> None:
            backend = AgyAcpBackend(AppConfig())
            fake_proc = _FakeProc(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "session/request_permission",
                        "params": {"toolCall": {"name": "run_command"}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "name": "search_web",
                                "args": {"query": "Python latest version"},
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "name": "search_web",
                                "args": {"query": "Python latest version"},
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "{\"reply\":\"ok\"}"},
                            },
                        },
                    },
                    {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}},
                ]
            )
            backend._proc = fake_proc  # type: ignore[assignment]
            queries: list[str] = []
            _res, txt = await backend._rpc_call(
                "session/prompt",
                {"sessionId": "s1", "prompt": []},
                expected_session_id="s1",
                search_queries_out=queries,
            )
            self.assertEqual(queries, ["Python latest version"])
            self.assertEqual(txt, '{"reply":"ok"}')
            perm_reply = next(msg for msg in fake_proc.stdin.lines if msg.get("id") == 99)
            self.assertEqual(perm_reply["result"]["outcome"]["outcome"], "cancelled")

        asyncio.run(_run())

    def test_decision2_preflight_rerank_search_and_three_state_gateway(self) -> None:
        import os
        from unittest.mock import patch
        from dafeiyu_lite.backends.base import LLMBackend
        from dafeiyu_lite.decision_client import GeminiDecisionClient, PostflightDecision, PreflightDecision

        class _FakeD2Client:
            def __init__(self, pre: PreflightDecision, post: PostflightDecision) -> None:
                self._pre = pre
                self._post = post
                self.pre_calls = 0
                self.post_calls = 0
                self.post_has_web_search: list[bool] = []

            def is_available(self) -> bool:
                return True

            async def preflight(self, **_kwargs) -> PreflightDecision:
                self.pre_calls += 1
                return self._pre

            async def postflight(self, **kwargs) -> PostflightDecision:
                self.post_calls += 1
                self.post_has_web_search.append(bool(kwargs.get("has_web_search")))
                return self._post

        class _FakeGenBackend(LLMBackend):
            backend_name = "agy_acp"

            def __init__(self, queries_seq: list[tuple[str, ...]] | None = None) -> None:
                self.quota_guard = QuotaGuard(ttl_sec=300, min_five_hour_pct=10.0, min_weekly_pct=10.0)
                self.model_catalog = {
                    "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
                    "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
                    "gemini-4-hydrogen-low": "Gemini 4 Hydrogen (Low)",
                }
                self.snap = QuotaSnapshot(
                    five_hour_remaining_pct=90.0,
                    weekly_remaining_pct=90.0,
                    checked_at=0.0,
                    active_pool="gemini",
                    pools=(
                        QuotaPool("gemini", "Gemini 模型池", 90.0, 90.0),
                        QuotaPool("claude", "Claude & GPT 模型池", 85.0, 85.0),
                    ),
                )
                self.queries_seq = list(queries_seq or [])
                self.gen_calls: list[dict] = []
                self.patch_calls: list[dict] = []

            async def start(self) -> None:
                return None

            async def close(self) -> None:
                return None

            async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
                return True, self.snap

            async def reset_scope(self, scope_key: str) -> None:
                return None

            async def generate(self, req: ReplyRequest) -> ReplyResult:
                self.gen_calls.append({"model": req.model_override, "prompt": req.prompt_text})
                ws_queries = self.queries_seq.pop(0) if self.queries_seq else ()
                if "本轮内部纠偏指令" in req.prompt_text:
                    reply = "刚查了最新消息，新版本前天已经正式发布啦！"
                else:
                    reply = "这是主模型生成的原始回复。"
                return ReplyResult(
                    reply=reply,
                    sticker="",
                    memory_op={"action": "none", "target_id": None, "content": ""},
                    latency_ms=100.0,
                    backend_name="agy_acp",
                    model_name=req.model_override or "gemini-4-carbon-low",
                    raw_text="{}",
                    web_search_queries=ws_queries,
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
                self.patch_calls.append({"scope_key": scope_key, "model": model_override, "prompt": prompt_text})
                return (
                    json.dumps(
                        {
                            "action": "patch",
                            "reply": "微调后的自然回复！",
                            "feedback": "",
                            "need_search": False,
                            "reason": "修正局部记忆偏差",
                        },
                        ensure_ascii=False,
                    ),
                    model_override,
                    40.0,
                    {},
                )

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = AppConfig(
                    agy_model="gemini-4-carbon-low",
                    runtime_dir=root / "runtime",
                    db_path=root / "runtime" / "d2.sqlite3",
                    persona_path=root / "persona.md",
                    persona_backup_dir=root / "runtime" / "backups",
                    settings_path=root / "runtime" / "settings.json",
                    stickers_dir=root / "stickers",
                    agy_sandbox_dir=root / "runtime" / "agy",
                    codex_sandbox_dir=root / "runtime" / "codex",
                    post_review_mode="smart",
                    decision_enabled=True,
                    web_search_enabled=True,
                )
                shutil.copy2(AppConfig().persona_path, cfg.persona_path)
                hub = RuntimeHub(cfg, load_persisted=False)
                m_voice = hub.store.add_memory("group:g_d2", "佐言偏好无糖冰美式", source="manual", now=10.0)
                self.assertIsNotNone(m_voice)

                # 场景 1：前置记忆重排 + 建议原生 search_web + 主力已调用 search_web + 后置 D2 直接 pass
                fake_be = _FakeGenBackend(queries_seq=[("新版本发布",)])
                fake_d2 = _FakeD2Client(
                    PreflightDecision(used=True, need_web_search=True, search_prob=0.91, reranked_memory_ids=(m_voice,), latency_ms=140.0),
                    PostflightDecision(used=True, action="pass", severity_choice="pass", severity_confidence=0.92, latency_ms=130.0),
                )
                hub.backend = fake_be
                hub.agy_model_catalog = dict(fake_be.model_catalog)
                hub.decision_client = fake_d2

                r_pass = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g_d2",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="冰没式配新版本咋样",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertIn("佐言偏好无糖冰美式", fake_be.gen_calls[0]["prompt"])
                self.assertIn("联网工具指引", fake_be.gen_calls[0]["prompt"])
                self.assertIn("先调用内置 search_web 工具查证最新事实", fake_be.gen_calls[0]["prompt"])
                self.assertEqual(fake_d2.post_has_web_search, [True])
                self.assertEqual(len(fake_be.patch_calls), 0)
                self.assertEqual(r_pass["review"]["action"], "pass")
                self.assertTrue(r_pass["review"]["decision_used"])
                self.assertTrue(r_pass["review"]["search_triggered"])
                self.assertEqual(r_pass["review"]["search_stage"], "preflight")
                self.assertEqual(r_pass["web_search"]["provider"], "agy_native:search_web")
                self.assertEqual(r_pass["web_search"]["queries"], ["新版本发布"])
                self.assertEqual(r_pass["reply_bubbles"], [r_pass["reply"]])
                self.assertEqual(hub.metrics[-1].review_status, "放行(D2+联网)")

                # 场景 2：首轮未搜索 -> 后置 D2 判 needs_revision（含 stale_risk）-> 要求先 search_web 并打回原主力自修 1 次
                fake_be3 = _FakeGenBackend(queries_seq=[(), ("新版本发布时间",)])
                fake_d2_rw = _FakeD2Client(
                    PreflightDecision(used=True, need_web_search=False, search_prob=0.3, latency_ms=120.0),
                    PostflightDecision(used=True, action="rewrite", stale_risk=0.91, severity_choice="needs_revision", severity_confidence=0.88, latency_ms=130.0),
                )
                hub.backend = fake_be3
                hub.decision_client = fake_d2_rw
                r_rw = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g_d2",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="那个新版本出了吗",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertEqual(fake_d2_rw.post_has_web_search, [False])
                self.assertEqual(len(fake_be3.gen_calls), 2)
                self.assertEqual(len(fake_be3.patch_calls), 0)
                self.assertIn("本轮内部纠偏指令", fake_be3.gen_calls[1]["prompt"])
                self.assertIn("search_web", fake_be3.gen_calls[1]["prompt"])
                self.assertTrue(r_rw["review"]["rewritten_by_primary"])
                self.assertEqual(r_rw["review"]["search_stage"], "postflight")
                self.assertEqual(r_rw["web_search"]["queries"], ["新版本发布时间"])
                self.assertIn("自修(主力+联网)", hub.metrics[-1].review_status)

                # 场景 3：无 GEMINI_API_KEY 优雅降级 -> 仍含原生联网指引，0 次额外审校调用
                fake_be4 = _FakeGenBackend()
                hub.backend = fake_be4
                with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False):
                    hub.decision_client = GeminiDecisionClient(cfg)
                    r_no_key = await hub.chat_turn(
                        channel="qq_group",
                        scope_key="group:g_d2",
                        scope_type="group",
                        scope_name="测试群",
                        sender_id="u1",
                        sender_label="佐言",
                        is_owner=True,
                        text="今天聊点什么有趣的话题呢",
                        allow_memory=False,
                        persist_turns=False,
                    )
                self.assertEqual(len(fake_be4.gen_calls), 1)
                self.assertIn("联网工具指引", fake_be4.gen_calls[0]["prompt"])
                self.assertEqual(len(fake_be4.patch_calls), 0)
                self.assertFalse(r_no_key["review"]["triggered"])

                # 场景 4：WebUI /api/guardrails 持久化新字段、不含废弃外接联网模型字段且绝不泄露真实 Key
                with patch.dict(os.environ, {"GEMINI_API_KEY": "secret-test-key-never-leak"}, clear=False):
                    ui = WebUIServer(hub)
                    async with TestClient(TestServer(ui.app)) as client:
                        res_save = await client.post(
                            "/api/guardrails",
                            json={
                                "decision_enabled": True,
                                "decision_memory_rerank": False,
                                "decision_rewrite_threshold": 0.72,
                                "web_search_enabled": True,
                                "web_search_threshold": 0.7,
                            },
                        )
                        self.assertEqual(res_save.status, 200)
                        raw_text = await res_save.text()
                        self.assertNotIn("secret-test-key-never-leak", raw_text)
                        g = json.loads(raw_text)["guardrails"]
                        self.assertTrue(g["gemini_api_key_configured"])
                        self.assertTrue(g["native_web_search_supported"])
                        self.assertFalse(g["decision_memory_rerank"])
                        self.assertEqual(g["decision_rewrite_threshold"], 0.72)
                        self.assertNotIn("decision_patch_threshold", g)
                        self.assertNotIn("web_search_model", g)
                        self.assertNotIn("tavily_api_key_configured", g)

        asyncio.run(_run())

    def test_dual_gemini_credentials_endpoints_and_changelog_api(self) -> None:
        import os
        from unittest.mock import patch
        from dafeiyu_lite.api_secrets import ApiSecretStore, mask_secret
        from dafeiyu_lite.decision_client import _decision_endpoints

        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("short"), "****")
        self.assertEqual(mask_secret("AIzaSy1234567890ABCD"), "AIza••••ABCD")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "cred.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                api_secrets_path=root / "runtime" / "api_secrets.json",
                stickers_dir=root / "stickers",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            shutil.copy2(AppConfig().persona_path, cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)

            # 1) 验证 AI Studio / Vertex AI Express / Vertex AI 项目模式端点构造
            with patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "env-ai-studio-key-1234",
                    "GOOGLE_API_KEY": "",
                    "VERTEX_API_KEY": "",
                    "GOOGLE_CLOUD_API_KEY": "",
                    "VERTEX_PROJECT": "",
                    "GOOGLE_CLOUD_PROJECT": "",
                },
                clear=False,
            ):
                ai_c = cfg.resolve_gemini_credentials(provider="ai_studio")
                self.assertEqual(ai_c.source, "env")
                self.assertEqual(
                    _decision_endpoints(ai_c),
                    ["https://generativelanguage.googleapis.com/v1beta/decisions"],
                )

                # 2) WebUI API 保存 Vertex AI Express Key，绝不写入 settings.json，也不回显明文
                async def _run() -> None:
                    from dafeiyu_lite.web_auth import ConsoleAuth
                    with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": ""}):
                        auth = ConsoleAuth()
                    auth.credential = tuple(os.urandom(32) for _ in range(3))
                    with patch("dafeiyu_lite.webui.ConsoleAuth", return_value=auth):
                        ui = WebUIServer(hub)
                    async with TestClient(TestServer(ui.app)) as client:
                        res_cl = await client.get("/api/changelog")
                        self.assertEqual(res_cl.status, 200)
                        d_cl = await res_cl.json()
                        self.assertTrue(len(d_cl.get("releases") or []) >= 5)
                        self.assertEqual(d_cl["releases"][0]["version"], __version__)
                        public_cl = await client.get("/_login/assets/changelog.json",
                                                     headers={"X-Dafeiyu-Public": "1"})
                        self.assertEqual(public_cl.status, 200)
                        self.assertEqual(await public_cl.json(), d_cl)
                        self.assertEqual(d_cl["current_version"], __version__)
                        self.assertIn("0.5.4", {r["version"] for r in d_cl["releases"]})

                        res_save_vx = await client.post(
                            "/api/gemini-credentials",
                            json={
                                "provider": "vertex_ai",
                                "vertex_api_key": "vx-secret-key-9999ZZZZ",
                                "vertex_project": "",
                                "vertex_location": "global",
                            },
                        )
                        self.assertEqual(res_save_vx.status, 200)
                        raw_vx = await res_save_vx.text()
                        self.assertNotIn("vx-secret-key-9999ZZZZ", raw_vx)
                        d_vx = json.loads(raw_vx)["credentials"]
                        self.assertEqual(d_vx["active_provider"], "vertex_ai")
                        self.assertTrue(d_vx["active_ready"])
                        self.assertEqual(d_vx["vertex_ai"]["source"], "webui")
                        self.assertEqual(d_vx["vertex_ai"]["masked"], "vx-s••••ZZZZ")

                        # settings.json 绝不含明文 Key
                        settings_txt = cfg.settings_path.read_text(encoding="utf-8")
                        self.assertNotIn("vx-secret-key-9999ZZZZ", settings_txt)
                        self.assertIn("vertex_ai", settings_txt)

                        # Express Mode 端点检查
                        vx_exp = cfg.resolve_gemini_credentials(provider="vertex_ai")
                        self.assertEqual(
                            _decision_endpoints(vx_exp),
                            ["https://aiplatform.googleapis.com/v1beta1/decisions"],
                        )

                        # 标准项目模式端点检查（us-central1）
                        await client.post(
                            "/api/gemini-credentials",
                            json={
                                "provider": "vertex_ai",
                                "vertex_project": "demo-proj",
                                "vertex_location": "us-central1",
                            },
                        )
                        vx_proj = cfg.resolve_gemini_credentials(provider="vertex_ai")
                        self.assertEqual(
                            _decision_endpoints(vx_proj)[0],
                            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/demo-proj/locations/us-central1/decisions",
                        )

                        # 清除 Vertex AI 控制台保存密钥后不再命中 webui 凭据
                        res_del = await client.delete("/api/gemini-credentials?provider=vertex_ai")
                        self.assertEqual(res_del.status, 200)
                        d_after = (await res_del.json())["credentials"]
                        self.assertFalse(d_after["vertex_ai"]["configured"])
                        self.assertEqual(ApiSecretStore(cfg.api_secrets_path).load(), {})

                asyncio.run(_run())

    def test_api_circuit_breaker_and_retry_after(self) -> None:
        from dafeiyu_lite.api_resilience import ApiCircuitBreaker, parse_retry_after

        self.assertEqual(parse_retry_after({"Retry-After": "120"}), 120.0)
        self.assertEqual(parse_retry_after({"retry-after": "2"}), 5.0)
        self.assertEqual(parse_retry_after({"Retry-After": "9999"}), 1800.0)
        self.assertIsNone(parse_retry_after({"Retry-After": "invalid-date"}))

        br = ApiCircuitBreaker("embedding", steps=(60, 300, 900))
        self.assertTrue(br.allow_request(now=100.0))
        d1 = br.record_failure("HTTP 429", now=100.0)
        self.assertEqual(d1, 60.0)
        self.assertFalse(br.allow_request(now=130.0))
        self.assertEqual(br.status_dict(now=130.0)["state"], "cooldown")
        # 冷却到期允许 Half-Open 试探
        self.assertTrue(br.allow_request(now=161.0))
        d2 = br.record_failure("HTTP 429", retry_after_sec=420.0, now=161.0)
        self.assertEqual(d2, 420.0)
        self.assertFalse(br.allow_request(now=500.0))
        # 成功恢复后彻底清零
        br.record_success("vertex_ai", failed_over=True)
        st = br.status_dict(now=500.0)
        self.assertEqual(st["state"], "ok")
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertEqual(st["last_provider"], "vertex_ai")
        self.assertEqual(st["failover_count"], 1)

    def test_vector_hybrid_memory_episodes_dedup_and_stickers(self) -> None:
        from dafeiyu_lite.embedding_client import content_sha1, cosine_dot, normalize_vector, pack_vector, unpack_vector

        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "vec.sqlite3")
            v_night = normalize_vector([1.0, 0.1, 0.0, 0.0])
            v_night_dup = normalize_vector([0.99, 0.14, 0.0, 0.0])
            v_cat = normalize_vector([0.0, 0.0, 1.0, 0.05])
            self.assertAlmostEqual(cosine_dot(unpack_vector(pack_vector(v_night)), v_night), 1.0, places=5)

            # 制造 45 条无关填充记忆 + 1 条很老但语义强相关的记忆，验证突破 40 条盲区
            old_id = store.add_memory("group:t", "主人平时上夜班白天补觉", source="legacy", category="note")
            assert old_id is not None
            store.upsert_memory_vector(
                old_id,
                model="gemini-embedding-2",
                dim=4,
                content_hash=content_sha1("主人平时上夜班白天补觉"),
                vec=v_night,
            )
            fill_topics = (
                "喜欢喝冰美式不加糖", "周末常去公园散步", "常用编辑器是VSCode", "电脑显卡是AMD系列",
                "最近在学Rust异步", "早餐偏好豆浆油条", "养了一只橘白短毛猫", "常玩策略回合制游戏",
                "喜欢晴天海边吹风", "听歌偏爱轻音乐纯音", "常用手机是安卓旗舰", "习惯深夜整理笔记",
                "周末偶尔自己做面条", "喜欢收集机械键盘", "不太喜欢香菜和折耳根", "计划年底换人体工学椅",
                "习惯用快捷键切换窗口", "平时关注天文航天新闻", "喜欢看科幻悬疑小说", "书桌左侧放着暖光台灯",
                "夏天爱吃西瓜和荔枝", "冬天喜欢煮热红茶喝", "出门喜欢背双肩帆布包", "笔记主要用Markdown写",
                "喜欢简洁清爽的桌面", "不太爱看冗长的发布会", "偏好深海蓝手账风配色", "平时喜欢拍晚霞和云层",
                "习惯把待办拆成小步骤", "偶尔会在客厅拼积木", "喜欢安静的咖啡馆角落", "雨天更容易专注写东西",
                "常备润喉糖和薄荷茶", "习惯定期清理电脑缓存", "关注开源轻量桌面工具", "周末喜欢多睡两小时",
                "看电影偏爱节奏紧凑片", "书架上摆着几本建筑册", "喜欢用陶瓷马克杯喝水", "晚上会开启屏幕护眼色",
                "偶尔研究家庭网络拓扑", "喜欢去海鲜市场逛逛", "偏好无香味的护手霜", "常用云盘备份重要照片",
            )
            for idx, topic in enumerate(fill_topics):
                fid = store.add_memory("group:t", f"{topic}（档{idx}）", source="legacy", category="note")
                assert fid is not None
                store.upsert_memory_vector(
                    fid,
                    model="gemini-embedding-2",
                    dim=4,
                    content_hash=content_sha1(f"{topic}（档{idx}）"),
                    vec=v_cat,
                )

            # 1) 语义去重能识别换说法的高相似记忆
            dup = store.find_similar_active_memory(
                "group:t", v_night_dup, model="gemini-embedding-2", dim=4, min_score=0.88
            )
            self.assertIsNotNone(dup)
            assert dup is not None
            self.assertEqual(dup[0].id, old_id)
            # 严格作用域隔离
            self.assertIsNone(
                store.find_similar_active_memory(
                    "private:other", v_night_dup, model="gemini-embedding-2", dim=4, min_score=0.88
                )
            )

            # 2) 混合检索在字面无重叠时也能把最早的 #old_id 排到第一
            hits, scores = store.hybrid_search_memories(
                "group:t",
                "作息安排怎样",
                v_night_dup,
                model="gemini-embedding-2",
                dim=4,
                limit=10,
                include_fallback=False,
            )
            self.assertTrue(hits)
            self.assertEqual(hits[0].id, old_id)
            self.assertGreater(scores[old_id], 0.9)

            # 3) L3 历史情景切片（15 分钟断档 + 排除最近 12 轮）
            base_ts = 1_760_000_000.0
            for idx in range(20):
                # 第 0~5 轮为旧话题，第 6~19 轮间隔 2 小时
                ts = base_ts + (idx * 30 if idx < 6 else 7200 + idx * 30)
                store.append_turn(
                    "group:t",
                    role="user" if idx % 2 == 0 else "assistant",
                    sender_label="佐言" if idx % 2 == 0 else "大肥鱼",
                    content=f"关于第 {idx} 轮显卡驱动排查的详细对话内容记录测试",
                    created_at=ts,
                )
            created = store.sync_turn_episodes("group:t", topic_gap_sec=900, exclude_recent_turns=12)
            self.assertGreaterEqual(created, 1)
            missing_eps = store.list_episodes_missing_vector(model="gemini-embedding-2", dim=4, limit=10)
            self.assertTrue(missing_eps)
            store.upsert_episode_vector(missing_eps[0].id, model="gemini-embedding-2", dim=4, vec=v_night)
            oldest_recent = store.oldest_recent_turn_id("group:t", limit=12)
            ep_hits = store.search_turn_episodes(
                "group:t",
                v_night_dup,
                model="gemini-embedding-2",
                dim=4,
                exclude_after_turn_id=oldest_recent,
                min_score=0.65,
                limit=2,
            )
            self.assertEqual(len(ep_hits), 1)
            assert oldest_recent is not None
            self.assertLess(ep_hits[0].end_turn_id, oldest_recent)

            # 4) 表情包多模态向量候选 + 冷却排序
            s1 = store.upsert_sticker(alias="熬夜鱼", file_name="a.png", fmt="png", tags="困倦")
            s2 = store.upsert_sticker(alias="开心鱼", file_name="b.png", fmt="png", tags="开心")
            store.upsert_sticker_vector(
                s1, model="gemini-embedding-2", dim=4, content_hash="h1", has_image=True, vec=v_night
            )
            store.upsert_sticker_vector(
                s2, model="gemini-embedding-2", dim=4, content_hash="h2", has_image=True, vec=v_cat
            )
            cands = store.select_candidate_stickers_hybrid(
                "好困啊", v_night_dup, model="gemini-embedding-2", dim=4, recent_aliases=(), limit=2
            )
            self.assertEqual([c.alias for c in cands], ["熬夜鱼", "开心鱼"])
            # 冷却后熬夜鱼排到后面
            cands_cool = store.select_candidate_stickers_hybrid(
                "好困啊", v_night_dup, model="gemini-embedding-2", dim=4, recent_aliases=("熬夜鱼",), limit=2
            )
            self.assertEqual([c.alias for c in cands_cool], ["开心鱼", "熬夜鱼"])

            # 5) 统计覆盖率与清空对话联动清理情景切片
            stats = store.get_vector_index_stats(model="gemini-embedding-2", dim=4)
            self.assertEqual(stats["memories_indexed"], 45)
            self.assertEqual(stats["stickers_indexed"], 2)
            self.assertGreaterEqual(stats["episodes_indexed"], 1)
            store.clear_turns("group:t")
            stats_after = store.get_vector_index_stats(model="gemini-embedding-2", dim=4)
            self.assertEqual(stats_after["episodes_total"], 0)

    def test_dual_channel_failover_and_circuit_fallback_webui(self) -> None:
        from dafeiyu_lite.api_secrets import ApiSecretStore
        from dafeiyu_lite.embedding_client import GeminiEmbeddingClient, normalize_vector
        from aiohttp import web

        async def _run() -> None:
            calls: list[str] = []

            async def _mock_embed(request: web.Request) -> web.Response:
                key = request.headers.get("x-goog-api-key", "")
                calls.append(key)
                if key == "ai-key-429":
                    return web.json_response({"error": {"message": "rate limit"}}, status=429, headers={"Retry-After": "60"})
                return web.json_response({"embedding": {"values": [0.5, 0.5, 0.5, 0.5]}})

            mock_app = web.Application()
            mock_app.router.add_post("/embed", _mock_embed)
            async with TestServer(mock_app) as mock_srv:
                endpoint = str(mock_srv.make_url("/embed"))
                with tempfile.TemporaryDirectory() as tmp:
                    rt = Path(tmp) / "rt"
                    cfg = AppConfig(
                        runtime_dir=rt,
                        db_path=rt / "db.sqlite3",
                        settings_path=rt / "settings.json",
                        gemini_api_provider="ai_studio",
                        api_failover_enabled=True,
                        embedding_dim=4,
                    )
                    ApiSecretStore(cfg.api_secrets_path).update(
                        ai_studio_api_key="ai-key-429",
                        vertex_api_key="vx-key-ok",
                    )

                    # 1) 主渠道 429 自动热备切换到 Vertex AI
                    emb_client = GeminiEmbeddingClient(cfg, endpoint_override=endpoint)
                    res_ok = await emb_client.embed_content(text="测试热备")
                    self.assertTrue(res_ok.used)
                    self.assertTrue(res_ok.failed_over)
                    self.assertEqual(res_ok.provider, "vertex_ai")
                    self.assertEqual(calls, ["ai-key-429", "vx-key-ok"])

                    # 2) 关闭热备后，主渠道 429 触发熔断，第二次调用 0ms 跳过不再请求远端
                    calls.clear()
                    cfg.api_failover_enabled = False
                    res_fail = await emb_client.embed_content(text="触发熔断")
                    self.assertFalse(res_fail.used)
                    self.assertFalse(res_fail.skipped_by_breaker)
                    self.assertEqual(len(calls), 1)
                    res_skip = await emb_client.embed_content(text="冷却期跳过")
                    self.assertTrue(res_skip.skipped_by_breaker)
                    self.assertEqual(len(calls), 1)

                    # 3) WebUI 向量接口与熔断下 /api/memories 混合检索无报错降级 FTS5
                    hub = RuntimeHub(cfg, load_persisted=False)
                    hub.embedding_client.endpoint_override = endpoint
                    mid = hub.store.add_memory("group:w", "晚上加班白天睡觉", source="manual")
                    assert mid is not None
                    hub.store.upsert_memory_vector(
                        mid,
                        model=hub.embedding_client.model,
                        dim=4,
                        content_hash="x",
                        vec=normalize_vector([0.5, 0.5, 0.5, 0.5]),
                    )
                    ui = WebUIServer(hub)
                    async with TestClient(TestServer(ui.app)) as client:
                        r_st = await client.get("/api/vectors/status")
                        self.assertEqual(r_st.status, 200)
                        d_st = await r_st.json()
                        self.assertEqual(d_st["memories_total"], 1)
                        self.assertIn("embedding_breaker", d_st)

                        # 熔断状态下检索仍返回 200 并平滑回退 FTS5
                        hub.embedding_breaker.record_failure("HTTP 429")
                        r_mem = await client.get("/api/memories?scope=group%3Aw&q=%E7%99%BD%E5%A4%A9%E7%9D%A1%E8%A7%89")
                        self.assertEqual(r_mem.status, 200)
                        d_mem = await r_mem.json()
                        self.assertEqual(d_mem["search_mode"], "fts")
                        self.assertTrue(any(m["id"] == mid for m in d_mem["items"]))

                        # 恢复并重建索引后走 hybrid
                        hub.embedding_breaker.record_success("vertex_ai")
                        cfg.api_failover_enabled = True
                        r_rb = await client.post("/api/vectors/rebuild", json={"force": True})
                        self.assertEqual(r_rb.status, 200)
                        d_rb = await r_rb.json()
                        self.assertTrue(d_rb["ok"])
                        self.assertEqual(d_rb["memories_updated"], 1)

                        r_mem2 = await client.get("/api/memories?scope=group%3Aw&q=%E4%BD%9C%E6%81%AF")
                        d_mem2 = await r_mem2.json()
                        self.assertEqual(d_mem2["search_mode"], "hybrid")
                        self.assertTrue(any(m["id"] == mid for m in d_mem2["items"]))

        asyncio.run(_run())

    def test_no_10pct_quota_breaker_and_depleted_pool_deprioritized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "rt"
            cfg = AppConfig(runtime_dir=rt, db_path=rt / "db.sqlite3", settings_path=rt / "s.json")
            self.assertFalse(hasattr(cfg, "min_five_hour_remaining_pct"))
            self.assertFalse(hasattr(cfg, "min_weekly_remaining_pct"))
            guard = QuotaGuard()
            # 剩余 5% / 8% 仍视为健康放行，不再按 10% 强行熔断
            snap_low = QuotaSnapshot(
                five_hour_remaining_pct=5.0,
                weekly_remaining_pct=8.0,
                checked_at=0.0,
                active_pool="gemini",
                pools=(
                    QuotaPool("gemini", "Gemini 模型池", 5.0, 8.0),
                    QuotaPool("claude", "Claude & GPT 模型池", 50.0, 50.0),
                ),
            )
            self.assertTrue(guard.is_healthy(snap_low))
            self.assertTrue(guard.is_pool_healthy(snap_low, "gemini"))

            # 当某池 0% 耗尽时仅后置优先切他池；全部 0% 时仍保留候选兜底不抛异常
            hub = RuntimeHub(cfg, load_persisted=False)
            hub.agy_model_catalog = {
                "gemini-4-neon-low": "Gemini 4 Neon (Low)",
                "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
            }
            cfg.agy_model = "gemini-4-neon-low"
            cfg.fallback_model_1 = "claude-sonnet-5-5-low"
            cfg.fallback_model_2 = ""
            snap_zero_one = QuotaSnapshot(
                five_hour_remaining_pct=0.0,
                weekly_remaining_pct=0.0,
                checked_at=0.0,
                active_pool="gemini",
                pools=(
                    QuotaPool("gemini", "Gemini 模型池", 0.0, 0.0),
                    QuotaPool("claude", "Claude & GPT 模型池", 40.0, 40.0),
                ),
            )
            cands, _ = hub._build_candidate_models(snap_zero_one)
            self.assertEqual(cands, ["claude-sonnet-5-5-low", "gemini-4-neon-low"])

            snap_all_zero = QuotaSnapshot(
                five_hour_remaining_pct=0.0,
                weekly_remaining_pct=0.0,
                checked_at=0.0,
                active_pool="gemini",
                pools=(
                    QuotaPool("gemini", "Gemini 模型池", 0.0, 0.0),
                    QuotaPool("claude", "Claude & GPT 模型池", 0.0, 0.0),
                ),
            )
            cands_all, _ = hub._build_candidate_models(snap_all_zero)
            self.assertEqual(cands_all, ["gemini-4-neon-low", "claude-sonnet-5-5-low"])

    def test_delta_window_fallback_and_warm_session_limits(self) -> None:
        from dafeiyu_lite.backends.agy_acp import _SessionMeta
        from dafeiyu_lite.persona import build_delta_turn_prompt
        import time as _t

        # 1) 增量 Prompt 不重复发送人设、置顶记忆、前情摘要和已注入记忆
        schema = load_reply_schema(AppConfig().schema_path)
        full = build_turn_prompt(
            persona_text="UNIQUE_PERSONA_MARKER",
            schema=schema,
            scope_type="group",
            scope_name="测试群",
            sender_label="佐言",
            is_owner=True,
            current_text="第二句你好",
            recent_turns=[],
            recalled_memories=[],
            quoted_ref=None,
            quoted_raw_text="",
            image_status="none",
            available_stickers=[],
            allow_memory_write=True,
            rolling_summary="PREV_SUMMARY_MARKER",
        )
        self.assertIn("UNIQUE_PERSONA_MARKER", full.prompt_text)
        self.assertIn("PREV_SUMMARY_MARKER", full.prompt_text)

        delta = build_delta_turn_prompt(
            schema=schema,
            scope_type="group",
            sender_label="佐言",
            is_owner=True,
            current_text="第二句你好",
            new_memories=[],
            available_stickers=[],
            allow_memory_write=True,
        )
        self.assertNotIn("UNIQUE_PERSONA_MARKER", delta.prompt_text)
        self.assertNotIn("PREV_SUMMARY_MARKER", delta.prompt_text)
        self.assertLess(len(delta.prompt_text), len(full.prompt_text))

        # 2) has_warm_session 校验 48h / 30k / 25轮 / 3分钟看图宽限 / 人设变更
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(runtime_dir=Path(tmp) / "rt", db_path=Path(tmp) / "db.sqlite3")
            b = AgyAcpBackend(cfg)

            class _AliveProc:
                returncode = None

            b._proc = _AliveProc()  # type: ignore[assignment]
            now_ts = _t.time()
            b._sessions["g:1"] = "sid-1"
            b._session_models["g:1"] = "gemini-4-neon-low"
            b._session_tokens["g:1"] = 5000
            b._session_meta["g:1"] = _SessionMeta(
                session_id="sid-1",
                model_id="gemini-4-neon-low",
                tokens=5000,
                turns_in_window=25,
                created_at=now_ts - 60,
                last_used_at=now_ts,
                last_image_at=0.0,
                persona_hash="h1",
            )
            # 已达 25 轮且无看图 -> 不再复用
            self.assertFalse(
                b.has_warm_session("g:1", target_model="gemini-4-neon-low", persona_hash="h1", max_age_sec=172800, max_tokens=30000, max_turns=25)
            )
            # 3 分钟内刚发图 -> 宽限 +2 轮，允许继续复用
            b._session_meta["g:1"].last_image_at = now_ts - 30
            self.assertTrue(
                b.has_warm_session("g:1", target_model="gemini-4-neon-low", persona_hash="h1", max_age_sec=172800, max_tokens=30000, max_turns=25)
            )
            # 人设哈希变动 -> 强制切新窗
            self.assertFalse(
                b.has_warm_session("g:1", target_model="gemini-4-neon-low", persona_hash="h2", max_age_sec=172800, max_tokens=30000, max_turns=25)
            )

    def test_compactor_consolidator_pin_protection_and_webui_lifecycle(self) -> None:
        from dafeiyu_lite.backends.base import LLMBackend
        from dafeiyu_lite.embedding_client import content_sha1, normalize_vector

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(
                    runtime_dir=rt,
                    db_path=rt / "db.sqlite3",
                    settings_path=rt / "settings.json",
                    backend="agy_acp",
                    compact_min_new_turns=2,
                    consolidate_min_memories=2,
                    consolidate_min_chars=10,
                    consolidate_min_delta=1,
                    embedding_dim=4,
                )
                hub = RuntimeHub(cfg, load_persisted=False)

                class _LifecycleMockBackend(LLMBackend):
                    backend_name = "agy_acp"

                    def __init__(self) -> None:
                        self.reset_scopes: list[str] = []
                        self.prompts: list[tuple[str, str]] = []
                        self.m1_id = 0
                        self.m2_id = 0

                    async def start(self) -> None:
                        pass

                    async def close(self) -> None:
                        pass

                    async def check_quota(self, *, force: bool = False):
                        return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

                    async def reset_scope(self, scope_key: str) -> None:
                        self.reset_scopes.append(scope_key)

                    async def generate(self, req: ReplyRequest) -> ReplyResult:
                        return ReplyResult("ok", "", {"action": "none"}, 10.0, "agy_acp", "m", "{}")

                    async def complete_text(self, *, scope_key: str, prompt_text: str, schema=None, model_override="", timeout_sec=None, reset_scope=False):
                        self.prompts.append((scope_key, prompt_text))
                        if scope_key.startswith("compact:"):
                            return (
                                json.dumps(
                                    {
                                        "rolling_summary": "用户正在讨论显卡驱动和夜班作息安排。",
                                        "memories": [{"action": "add", "target_id": None, "content": "用户最近把主力机换成了RX 9060 XT"}],
                                    },
                                    ensure_ascii=False,
                                ),
                                "gemini-4-neon-low",
                                15.0,
                                {},
                            )
                        return (
                            json.dumps(
                                {
                                    "merges": [{"source_ids": [self.m1_id, self.m2_id], "content": "主人上夜班、白天补觉且晚上活动", "reason": "合并作息碎片"}],
                                    "archives": [],
                                },
                                ensure_ascii=False,
                            ),
                            "gemini-4-neon-low",
                            20.0,
                            {},
                        )

                mock_b = _LifecycleMockBackend()
                hub.backend = mock_b

                # 准备 1 条置顶记忆 + 2 条相似非置顶记忆 + 4 轮对话
                pin_id = hub.store.add_memory("group:lc", "绝不可动的核心置顶规则", source="manual", pinned=True)
                m1 = hub.store.add_memory("group:lc", "主人平时上夜班", source="legacy")
                m2 = hub.store.add_memory("group:lc", "用户白天睡觉晚上比较活跃", source="legacy")
                assert pin_id and m1 and m2
                mock_b.m1_id = m1
                mock_b.m2_id = m2
                v = normalize_vector([1.0, 0.0, 0.0, 0.0])
                for mid in (m1, m2):
                    hub.store.upsert_memory_vector(mid, model=hub.embedding_client.model, dim=4, content_hash=content_sha1(str(mid)), vec=v)
                for i in range(4):
                    hub.store.append_turn("group:lc", role="user" if i % 2 == 0 else "assistant", sender_label="佐言", content=f"关于显卡驱动的第 {i} 轮讨论")

                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    # 1) 立即压缩窗口（一鱼两吃）
                    r_cmp = await client.post("/api/memory/compact", json={"scope_key": "group:lc"})
                    self.assertEqual(r_cmp.status, 200)
                    d_cmp = await r_cmp.json()
                    self.assertTrue(d_cmp["ok"])
                    self.assertEqual(d_cmp["memories_added"], 1)
                    self.assertIn("显卡驱动", d_cmp["lifecycle"]["summary"]["text"])
                    self.assertIn("group:lc", mock_b.reset_scopes)

                    # 2) 立即整理归纳（保护置顶，合并 m1 + m2，写入可撤销日志）
                    r_con = await client.post("/api/memory/consolidate", json={"scope_key": "group:lc"})
                    self.assertEqual(r_con.status, 200)
                    d_con = await r_con.json()
                    self.assertEqual(d_con["merges"], 1)
                    logs = d_con["lifecycle"]["logs"]
                    self.assertEqual(len(logs), 1)
                    log_id = logs[0]["id"]
                    # 确认置顶记忆仍完好活跃
                    active_ids = {m.id for m in hub.store.list_memories("group:lc", status="active")}
                    self.assertIn(pin_id, active_ids)
                    self.assertNotIn(m1, active_ids)
                    self.assertNotIn(m2, active_ids)

                    # 3) 一键撤销还原
                    r_rev = await client.post(f"/api/memory/consolidation-logs/{log_id}/revert", json={"scope_key": "group:lc"})
                    self.assertEqual(r_rev.status, 200)
                    d_rev = await r_rev.json()
                    self.assertTrue(d_rev["ok"])
                    restored_ids = {m.id for m in hub.store.list_memories("group:lc", status="active")}
                    self.assertIn(m1, restored_ids)
                    self.assertIn(m2, restored_ids)
                    self.assertIn(pin_id, restored_ids)

                    # 4) 生命周期查询接口与 48h 冷换窗降温
                    r_lc = await client.get("/api/memory/lifecycle?scope=group%3Alc")
                    self.assertEqual(r_lc.status, 200)
                    await hub.compactor.cold_rollover_scope(hub, "group:lc")
                    self.assertTrue(hub.store.get_session_summary("group:lc").cooled)

        asyncio.run(_run())

    def test_turn_history_archive_media_and_35_turn_preview(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(runtime_dir=rt, db_path=rt / "test.sqlite3")
                cfg.decision_enabled = False
                cfg.embedding_enabled = False
                cfg.post_review_mode = "off"
                cfg.max_turns = 12
                self.assertEqual(cfg.turn_media_dir, rt / "turn_media")
                hub = RuntimeHub(cfg, load_persisted=False)

                class _SimpleHistoryBackend(LLMBackend):
                    backend_name = "agy_acp"

                    async def start(self) -> None:
                        return None

                    async def close(self) -> None:
                        return None

                    async def check_quota(self, *, force: bool = False):
                        return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

                    async def reset_scope(self, scope_key: str) -> None:
                        return None

                    async def generate(self, req: ReplyRequest) -> ReplyResult:
                        return ReplyResult("收到你的图片啦！", "", {"action": "none"}, 10.0, "agy_acp", "gemini-4-neon-low", "{}")

                hub.backend = _SimpleHistoryBackend()

                # 注册一个测试表情包以便解析 sticker_url
                hub.store.upsert_sticker(alias="肥鱼点赞", file_name="肥鱼点赞.jpg", fmt="jpg", tags="点赞", scene="夸奖")

                # 准备 1 张真实 PNG 图片，走 chat_turn 持久化归档
                png_bytes = (
                    b"\x89PNG\r\n\x1a\n"
                    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
                    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
                    b"\x00\x00\x00\x00IEND\xaeB`\x82"
                )
                src_img = Path(tmp) / "sample.png"
                src_img.write_bytes(png_bytes)

                # 先写入 40 条历史消息（含 1 条旧无原图图片标记 + 1 条带表情包）
                for i in range(38):
                    hub.store.append_turn(
                        "group:hist",
                        role="user" if i % 2 == 0 else "assistant",
                        sender_label="群友" if i % 2 == 0 else "大肥鱼",
                        content=f"历史第 {i} 条消息",
                        created_at=1700000000.0 + i,
                    )
                hub.store.append_turn(
                    "group:hist",
                    role="user",
                    sender_label="群友",
                    content="旧记录发图",
                    image_note="附带1张图",
                    created_at=1700000100.0,
                )
                hub.store.append_turn(
                    "group:hist",
                    role="assistant",
                    sender_label="大肥鱼",
                    content="赞一个",
                    sticker="肥鱼点赞",
                    created_at=1700000101.0,
                )

                # 再通过 chat_turn 发送带图片的新消息（+2 条 -> 总计 42 条）
                await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:hist",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="帮我看看这张图",
                    images=(src_img,),
                    image_status="available:1",
                    allow_memory=False,
                    persist_turns=True,
                )
                self.assertEqual(len(hub.store.recent_turns("group:hist", limit=cfg.max_turns)), 12)
                archived_files = list(cfg.turn_media_dir.glob("*.png"))
                self.assertEqual(len(archived_files), 1)
                archived_name = archived_files[0].name

                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    # 1) /api/turns 默认返回最近 35 条，且带上 total_count=42 与 context_max_turns=12
                    r_turns = await client.get("/api/turns?scope=group%3Ahist")
                    self.assertEqual(r_turns.status, 200)
                    d_turns = await r_turns.json()
                    self.assertEqual(len(d_turns["items"]), 35)
                    self.assertEqual(d_turns["total_count"], 42)
                    self.assertEqual(d_turns["preview_limit"], 35)
                    self.assertEqual(d_turns["context_max_turns"], 12)

                    # 2) /api/turns/history 分页 + 搜索 + 筛选
                    r_h1 = await client.get("/api/turns/history?scope=group%3Ahist&limit=10")
                    self.assertEqual(r_h1.status, 200)
                    d_h1 = await r_h1.json()
                    self.assertEqual(len(d_h1["items"]), 10)
                    self.assertTrue(d_h1["has_more"])
                    self.assertEqual(d_h1["total_count"], 42)
                    self.assertEqual(d_h1["image_turn_count"], 2)
                    self.assertEqual(d_h1["sticker_turn_count"], 1)

                    r_h2 = await client.get(
                        f"/api/turns/history?scope=group%3Ahist&limit=10&before_id={d_h1['next_before_id']}"
                    )
                    d_h2 = await r_h2.json()
                    self.assertEqual(len(d_h2["items"]), 10)
                    self.assertLess(d_h2["items"][0]["id"], d_h1["items"][-1]["id"])

                    r_img_filter = await client.get("/api/turns/history?scope=group%3Ahist&media=user_image")
                    d_img = await r_img_filter.json()
                    self.assertEqual(d_img["filtered_count"], 2)
                    self.assertTrue(d_img["items"][0]["media_files"][0]["exists"])
                    self.assertIn(archived_name, d_img["items"][0]["media_files"][0]["url"])

                    r_stk = await client.get("/api/turns/history?scope=group%3Ahist&media=sticker")
                    d_stk = await r_stk.json()
                    self.assertEqual(d_stk["filtered_count"], 1)
                    self.assertTrue(d_stk["items"][0]["sticker_url"].startswith("/stickers/"))

                    r_q = await client.get("/api/turns/history?scope=group%3Ahist&q=%E5%8E%86%E5%8F%B2%E7%AC%AC%205")
                    d_q = await r_q.json()
                    self.assertEqual(d_q["filtered_count"], 1)
                    self.assertIn("历史第 5 条", d_q["items"][0]["content"])

                    # 3) /api/turn-media/{file_name} 正常读取与非法路径拦截
                    r_media = await client.get(f"/api/turn-media/{archived_name}")
                    self.assertEqual(r_media.status, 200)
                    self.assertEqual(await r_media.read(), png_bytes)

                    r_bad = await client.get("/api/turn-media/secret.txt")
                    self.assertEqual(r_bad.status, 400)

                    # 4) 超限磁盘淘汰按最旧优先清理
                    old_f = cfg.turn_media_dir / "old_test.png"
                    old_f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"a" * 200)
                    os.utime(old_f, (1000, 1000))
                    cfg.turn_media_max_bytes = 150
                    removed = hub._prune_turn_media()
                    self.assertGreaterEqual(removed, 1)
                    self.assertFalse(old_f.exists())

        asyncio.run(_run())

    def test_pure_image_multi_accumulate_and_bot_auto_flush(self) -> None:
        from dafeiyu_lite.bot import DafeiyuLiteClient
        from dafeiyu_lite.qq_media import extract_media_and_ref

        # 1) extract_media_and_ref 兼容 image/jpeg 与 octet-stream + 文件名/宽高
        urls, quoted, _ref_id, _ref_text = extract_media_and_ref(
            {
                "attachments": [
                    {"content_type": "image/jpeg", "url": "https://a.qpic.cn/1.jpg"},
                    {"content_type": "application/octet-stream", "filename": "photo.png", "url": "https://a.qpic.cn/2.png"},
                    {"content_type": "application/octet-stream", "width": 640, "height": 480, "url": "https://a.qpic.cn/3.bin"},
                    {"content_type": "application/pdf", "filename": "doc.pdf", "url": "https://a.qpic.cn/doc.pdf"},
                ]
            }
        )
        self.assertFalse(quoted)
        self.assertEqual(urls, ("https://a.qpic.cn/1.jpg", "https://a.qpic.cn/2.png", "https://a.qpic.cn/3.bin"))

        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "media_acc.sqlite3", media_window_sec=30)
            # 2) 连续纯发图累积不覆盖（上限 10 张）
            m1, _, _ = store.link_pending_media("private:u1", "u1", text="", image_urls=("https://a.qpic.cn/a.jpg",), now=10.0)
            m2, _, _ = store.link_pending_media("private:u1", "u1", text="", image_urls=("https://a.qpic.cn/b.jpg",), now=11.0)
            m3, _, _ = store.link_pending_media("private:u1", "u1", text="", image_urls=("https://a.qpic.cn/c.jpg", "https://a.qpic.cn/d.jpg"), now=12.0)
            self.assertEqual((m1, m2, m3), ("defer_image", "defer_image", "defer_image"))
            got = store.consume_pending_images("private:u1", "u1", now=14.0)
            self.assertEqual(
                got,
                (
                    "https://a.qpic.cn/a.jpg",
                    "https://a.qpic.cn/b.jpg",
                    "https://a.qpic.cn/c.jpg",
                    "https://a.qpic.cn/d.jpg",
                ),
            )
            self.assertEqual(store.consume_pending_images("private:u1", "u1", now=14.5), ())

            # 3) bot 防抖自动触发 + 补发文字取消防抖（绝不重复回复）
            async def _run_bot() -> None:
                cfg = AppConfig(runtime_dir=Path(tmp) / "rt", db_path=Path(tmp) / "bot.sqlite3")
                hub = RuntimeHub(cfg, load_persisted=False)
                client = object.__new__(DafeiyuLiteClient)
                client.hub = hub
                client.PURE_IMAGE_DEBOUNCE_SEC = 0.05
                client._pending_image_tasks = {}
                processed: list[tuple[str, tuple[str, ...]]] = []

                async def _fake_process(**kwargs) -> None:
                    processed.append((kwargs["merged_text"], kwargs["merged_urls"]))

                client._process_ready_message = _fake_process  # type: ignore[method-assign]

                # 场景 A：纯发图后无后续文字 -> 防抖结束后自动触发
                await client._handle_message(
                    message=object(), scope_key="private:u1", scope_type="private", scope_name="私聊",
                    sender_id="u1", sender_label="主人", is_owner=True, msg_id="m1",
                    content="", image_urls=("https://a.qpic.cn/x.jpg",), quoted=False, ref_msg_id="", ref_raw_text="",
                )
                await client._handle_message(
                    message=object(), scope_key="private:u1", scope_type="private", scope_name="私聊",
                    sender_id="u1", sender_label="主人", is_owner=True, msg_id="m2",
                    content="", image_urls=("https://a.qpic.cn/y.jpg",), quoted=False, ref_msg_id="", ref_raw_text="",
                )
                await asyncio.sleep(0.12)
                self.assertEqual(processed, [("", ("https://a.qpic.cn/x.jpg", "https://a.qpic.cn/y.jpg"))])

                # 场景 B：纯发图后立刻补发文字 -> 取消定时器，仅触发一次合并回复
                processed.clear()
                await client._handle_message(
                    message=object(), scope_key="private:u1", scope_type="private", scope_name="私聊",
                    sender_id="u1", sender_label="主人", is_owner=True, msg_id="m3",
                    content="", image_urls=("https://a.qpic.cn/z.jpg",), quoted=False, ref_msg_id="", ref_raw_text="",
                )
                await client._handle_message(
                    message=object(), scope_key="private:u1", scope_type="private", scope_name="私聊",
                    sender_id="u1", sender_label="主人", is_owner=True, msg_id="m4",
                    content="看看这张图", image_urls=(), quoted=False, ref_msg_id="", ref_raw_text="",
                )
                await asyncio.sleep(0.12)
                self.assertEqual(processed, [("看看这张图", ("https://a.qpic.cn/z.jpg",))])

            asyncio.run(_run_bot())

    def test_special_days_lunar_calendar_learning_and_passive_greeting(self) -> None:
        from dafeiyu_lite.special_days import (
            extract_special_days_from_text,
            format_lunar_date,
            get_builtin_special_days,
            reply_mentions_special_day_greeting,
            resolve_today_special_days,
        )

        # 1) 公历与农历历法精度（含闰六月 2025 年、2026 年圣诞/除夕/春节/中秋与 2027 春节）
        for d, expect in (
            (datetime.date(2025, 1, 28), "除夕"),
            (datetime.date(2025, 1, 29), "春节"),
            (datetime.date(2025, 8, 29), "七夕节"),
            (datetime.date(2025, 10, 6), "中秋节"),
            (datetime.date(2026, 2, 16), "除夕"),
            (datetime.date(2026, 2, 17), "春节"),
            (datetime.date(2026, 9, 25), "中秋节"),
            (datetime.date(2026, 12, 25), "圣诞节"),
            (datetime.date(2027, 2, 6), "春节"),
        ):
            names = [item.name for item in get_builtin_special_days(d)]
            self.assertIn(expect, names, f"{d} expected {expect}, got {names}")
        self.assertEqual(format_lunar_date(datetime.date(2026, 12, 25)), "农历十一月十七")

        # 2) 从记忆文本保守提取阳历/农历生日与纪念日，普通日期绝不误提
        s1 = extract_special_days_from_text("主人的生日是阳历5月20日")
        self.assertEqual(len(s1), 1)
        self.assertEqual((s1[0]["name"], s1[0]["calendar"], s1[0]["month"], s1[0]["day"]), ("主人生日", "solar", 5, 20))
        s2 = extract_special_days_from_text("佐言的农历生日是阴历八月十五")
        self.assertEqual(len(s2), 1)
        self.assertEqual((s2[0]["name"], s2[0]["calendar"], s2[0]["month"], s2[0]["day"]), ("佐言生日", "lunar", 8, 15))
        self.assertEqual(extract_special_days_from_text("12月20号买了耳机，v0.12.1 很稳"), [])

        # 3) 时空提示词未祝贺 vs 已祝贺状态切换 + 祝福检测
        xmas_utc = datetime.datetime(2026, 12, 25, 4, 0, tzinfo=datetime.timezone.utc)  # 北京 12:00
        note_before = build_spacetime_note(
            bot_location="俄勒冈", bot_tz="America/Los_Angeles",
            user_location="中国", user_tz="Asia/Shanghai",
            now_utc=xmas_utc, greeted_today=False, assistant_turns_today=0,
        )
        self.assertIn("2026年12月25日", note_before)
        self.assertIn("圣诞节", note_before)
        self.assertIn("还未送过节日/生日祝福", note_before)
        note_after = build_spacetime_note(
            bot_location="俄勒冈", bot_tz="America/Los_Angeles",
            user_location="中国", user_tz="Asia/Shanghai",
            now_utc=xmas_utc, greeted_today=True, assistant_turns_today=1,
        )
        self.assertIn("无需再主动重复送祝福", note_after)
        xmas_days = resolve_today_special_days(datetime.date(2026, 12, 25))
        self.assertTrue(reply_mentions_special_day_greeting("哈哈对呀，顺便祝老大圣诞快乐嗷！", xmas_days))
        self.assertFalse(reply_mentions_special_day_greeting("好的，我帮你查一下显卡参数", xmas_days))

        # 4) WebUI /api/special-days 增删改与记忆扫描学习
        async def _run_webui() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(runtime_dir=rt, db_path=rt / "sd.sqlite3", settings_path=rt / "settings.json")
                hub = RuntimeHub(cfg, load_persisted=False)
                hub.store.add_memory("private:owner", "主人的生日是阳历12月25日", source="learned")

                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    r_sync = await client.post("/api/special-days/sync-memories")
                    self.assertEqual(r_sync.status, 200)
                    d_sync = await r_sync.json()
                    self.assertEqual(d_sync["added"], 1)
                    self.assertTrue(any(x["name"] == "主人生日" and x["source"] == "learned" for x in d_sync["snapshot"]["custom_days"]))

                    r_add = await client.post(
                        "/api/special-days",
                        json={"name": "大肥鱼纪念日", "calendar": "solar", "month": 12, "day": 6, "greeting_hint": "周年快乐"},
                    )
                    self.assertEqual(r_add.status, 200)
                    sd_id = (await r_add.json())["id"]

                    r_del = await client.delete(f"/api/special-days/{sd_id}")
                    self.assertEqual(r_del.status, 200)
                    self.assertTrue((await r_del.json())["ok"])

                    r_gr = await client.post(
                        "/api/guardrails",
                        json={"proactive_festival_enabled": False, "proactive_festival_hour": 10},
                    )
                    self.assertEqual(r_gr.status, 200)
                    g = (await r_gr.json())["guardrails"]
                    self.assertFalse(g["proactive_festival_enabled"])
                    self.assertEqual(g["proactive_festival_hour"], 10)

        asyncio.run(_run_webui())

    @patch.dict(os.environ, {"QQ_PROACTIVE_AUTHORIZED": "true"})
    def test_proactive_festival_greeting_delivery_and_passive_fallback(self) -> None:
        from dafeiyu_lite.bot import DafeiyuLiteClient

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(runtime_dir=rt, db_path=rt / "pro.sqlite3", settings_path=rt / "settings.json")
                cfg.proactive_festival_enabled = True
                cfg.proactive_festival_hour = 9
                cfg.strict_tos_mode = False
                hub = RuntimeHub(cfg, load_persisted=False)
                hub.qq_ready = True

                class _GreetBackend(LLMBackend):
                    backend_name = "agy_acp"

                    async def start(self) -> None:
                        return None

                    async def close(self) -> None:
                        return None

                    async def check_quota(self, *, force: bool = False):
                        return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

                    async def reset_scope(self, scope_key: str) -> None:
                        return None

                    async def generate(self, req: ReplyRequest) -> ReplyResult:
                        return ReplyResult("圣诞快乐！", "", {"action": "none"}, 10.0, "agy_acp", "m", "{}")

                    async def complete_text(self, *, scope_key: str, prompt_text: str, schema=None, model_override="", timeout_sec=None, reset_scope=False):
                        return ("老大圣诞快乐呀！本鱼提前把圣诞袜挂好啦~", "m", 12.0, {})

                hub.backend = _GreetBackend()

                class _FakeAPI:
                    def __init__(self) -> None:
                        self.c2c_sent: list[str] = []
                        self.group_attempts = 0

                    async def post_c2c_message(self, *, openid: str, msg_type: int = 0, content: str = ""):
                        self.c2c_sent.append(content)
                        return {"id": "pro-msg-1", "timestamp": "2026-12-25T12:00:00+08:00"}

                    async def post_group_message(self, *, group_openid: str, msg_type: int = 0, content: str = ""):
                        self.group_attempts += 1
                        raise RuntimeError("304023 proactive message forbidden")

                client = object.__new__(DafeiyuLiteClient)
                client.hub = hub
                client.api = _FakeAPI()
                client.owner_private_openid = "OWNER_PRIV"
                client.owner_group_openid = "OWNER_GRP"
                client.allowed_group_openid = "GRP_1"
                client.group_name = "测试群"

                xmas_noon = datetime.datetime(2026, 12, 25, 4, 0, tzinfo=datetime.timezone.utc)  # 北京 12:00
                res1 = await client._check_and_send_proactive_festivals(now_utc=xmas_noon)
                self.assertEqual(len(res1), 2)
                # 私聊主动送达：已标记 greeted、写入 assistant 轮次
                self.assertEqual(res1[0]["status"], "ok")
                self.assertEqual(len(client.api.c2c_sent), 1)
                self.assertEqual(hub.store.get_kv("festival_greet:private:OWNER_PRIV:2026-12-25"), "1")
                self.assertEqual(len(hub.store.recent_turns("private:OWNER_PRIV", limit=5)), 1)

                # 群聊无主动权限：记录降级被动，绝不标记 greeted，也不写入假轮次
                self.assertEqual(res1[1]["status"], "fallback_passive")
                self.assertIsNone(hub.store.get_kv("festival_greet:group:GRP_1:2026-12-25"))
                self.assertTrue(
                    (hub.store.get_kv("festival_proactive_attempt:group:GRP_1:2026-12-25") or "").startswith("fallback_passive:")
                )
                self.assertEqual(len(hub.store.recent_turns("group:GRP_1", limit=5)), 0)

                # 同一天再次轮询：私聊和群聊均不再重复发送或死循环重试
                res2 = await client._check_and_send_proactive_festivals(now_utc=xmas_noon)
                self.assertEqual(res2, [])
                self.assertEqual(len(client.api.c2c_sent), 1)
                self.assertEqual(client.api.group_attempts, 1)

        asyncio.run(_run())

    def test_three_tier_memory_mythos_opus_sonnet_scoring_promotion_and_classify(self) -> None:
        import time
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.storage import TIER_MYTHOS, TIER_OPUS, TIER_SONNET
        from dafeiyu_lite.webui import WebUIServer

        # 1. CSS 级联回归断言：确保宽屏历史弹窗规则位于 .modal-box 之后不被覆盖
        css_text = (
            Path(__file__).resolve().parents[1] / "dafeiyu_lite" / "web_assets" / "styles.css"
        ).read_text(encoding="utf-8")
        pos_base = css_text.find("\n.modal-box {")
        pos_hist = css_text.find("\n.modal-box.history-modal-box {")
        self.assertGreater(pos_base, 0)
        self.assertGreater(pos_hist, pos_base)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(runtime_dir=rt, db_path=rt / "tiers.sqlite3", settings_path=rt / "settings.json")
                hub = RuntimeHub(cfg, load_persisted=False)
                scope = "group:tier_test"

                # 手动写入三级记忆
                m_mythos = hub.store.add_memory(scope, "佐言上夜班、白天睡觉晚上活跃", source="manual", tier="mythos", importance=10, subject="佐言")
                m_opus = hub.store.add_memory(scope, "佐言常用 RTX 显卡在本地调试开源模型", source="learned", tier="opus", importance=6, subject="佐言")
                m_other = hub.store.add_memory(scope, "阿明也喜欢用显卡在本地调试开源模型", source="learned", tier="opus", importance=6, subject="阿明")
                old_ts = time.time() - 50 * 86400
                m_sonnet_old = hub.store.add_memory(scope, "昨晚在楼下买了一碗加蛋炒粉很好吃", source="learned", tier="sonnet", importance=2, subject="佐言", now=old_ts)
                m_sonnet_fresh = hub.store.add_memory(scope, "今天早上喝了冰美式说有点苦", source="learned", tier="sonnet", importance=2, subject="佐言")
                self.assertTrue(all(x is not None for x in (m_mythos, m_opus, m_other, m_sonnet_old, m_sonnet_fresh)))

                # 全自动直通：Mythos 未满 12 槽直接落位生效（tier=Mythos, pinned=True, pending_mythos=False）
                bday_id = hub.store.apply_memory_op(
                    scope,
                    {
                        "action": "add",
                        "target_id": None,
                        "content": "佐言阳历生日是8月12日",
                        "tier": "mythos",
                        "importance": 9,
                        "subject": "佐言",
                    },
                )
                self.assertIsNotNone(bday_id)
                bday_rec = next(m for m in hub.store.list_memories(scope) if m.id == bday_id)
                self.assertEqual(bday_rec.tier, TIER_MYTHOS)
                self.assertTrue(bday_rec.pinned)
                self.assertFalse(bday_rec.pending_mythos)
                self.assertGreaterEqual(bday_rec.importance, 9)

                # 验证三段提示词分组（Mythos / Opus / Sonnet）
                all_mems = hub.store.list_memories(scope)
                mythos_items = [m for m in all_mems if m.tier == TIER_MYTHOS]
                opus_items = [m for m in all_mems if m.tier == TIER_OPUS]
                sonnet_items = [m for m in all_mems if m.tier == TIER_SONNET]
                bundle = build_turn_prompt(
                    persona_text="大肥鱼人设",
                    schema={},
                    pinned_memories=mythos_items,
                    recalled_memories=opus_items + sonnet_items,
                    recent_turns=[],
                    available_stickers=(),
                    scope_type="group",
                    scope_name="测试群",
                    sender_label="佐言",
                    is_owner=True,
                    current_text="最近显卡怎么样",
                    image_status="none",
                    allow_memory_write=True,
                    quoted_ref=None,
                    quoted_raw_text="",
                )
                self.assertIn("Mythos 核心常驻档案", bundle.prompt_text)
                self.assertIn("Opus 长期记忆", bundle.prompt_text)
                self.assertIn("Sonnet 日常小细节", bundle.prompt_text)

                # 验证群聊主语加权（同向量分下，“佐言”发言优先排主语=佐言的记忆）
                import array
                vec = array.array("f", [1.0, 0.0, 0.0, 0.0])
                for mid_i, txt_i in ((m_opus, "佐言常用 RTX 显卡在本地调试开源模型"), (m_other, "阿明也喜欢用显卡在本地调试开源模型")):
                    hub.store.upsert_memory_vector(mid_i, model="m", dim=4, content_hash=f"h{mid_i}", vec=vec)
                ranked, _scores = hub.store.hybrid_search_memories(
                    scope,
                    "显卡调试",
                    vec,
                    model="m",
                    dim=4,
                    limit=5,
                    min_vec_score=0.1,
                    sender_label="佐言",
                    is_owner=True,
                )
                self.assertGreaterEqual(len(ranked), 2)
                self.assertEqual(ranked[0].id, m_opus)

                # 验证 Sonnet 同天连发 3 次不误晋升，跨天（≥18h）再次被回忆时自动晋升 Opus
                t0 = time.time() - 72 * 3600
                self.assertEqual(hub.store.record_memory_recalls(scope, [m_sonnet_fresh], now=t0), [])
                self.assertEqual(hub.store.record_memory_recalls(scope, [m_sonnet_fresh], now=t0 + 3600), [])
                self.assertEqual(hub.store.record_memory_recalls(scope, [m_sonnet_fresh], now=t0 + 7200), [])
                # 同天虽已满 3 次，但未跨天，仍保持 Sonnet
                still_sonnet = next(m for m in hub.store.list_memories(scope) if m.id == m_sonnet_fresh)
                self.assertEqual(still_sonnet.tier, TIER_SONNET)
                # 跨天（≥18h）再次被回忆 → 自动晋升 Opus
                promoted = hub.store.record_memory_recalls(scope, [m_sonnet_fresh], now=t0 + 30 * 3600)
                self.assertEqual(promoted, [m_sonnet_fresh])
                refreshed = next(m for m in hub.store.list_memories(scope) if m.id == m_sonnet_fresh)
                self.assertEqual(refreshed.tier, TIER_OPUS)
                self.assertGreaterEqual(refreshed.recall_count, 4)

                # 验证 WebUI API 分级筛选、一键确认升 Mythos 与 AI 智能分级
                class _ClassifyBackend(LLMBackend):
                    backend_name = "agy_acp"

                    async def start(self) -> None:
                        return None

                    async def close(self) -> None:
                        return None

                    async def check_quota(self, *, force: bool = False):
                        return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

                    async def reset_scope(self, scope_key: str) -> None:
                        return None

                    async def generate(self, req: ReplyRequest) -> ReplyResult:
                        return ReplyResult("ok", "", {"action": "none"}, 10.0, "agy_acp", "m", "{}")

                    async def complete_text(self, *, scope_key: str, prompt_text: str, schema=None, model_override="", timeout_sec=None, reset_scope=False):
                        out = {
                            "items": [
                                {"id": m_opus, "tier": "mythos", "importance": 9, "subject": "佐言"},
                                {"id": m_other, "tier": "sonnet", "importance": 2, "subject": "阿明"},
                                {"id": m_sonnet_old, "tier": "sonnet", "importance": 2, "subject": "佐言"},
                            ]
                        }
                        return (json.dumps(out, ensure_ascii=False), "m", 15.0, {})

                hub.backend = _ClassifyBackend()
                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    # 手动通过 WebUI 调整 m_other 为 Opus -> 自动加锁 tier_locked=True，后续自动分级不得覆写
                    r_patch = await client.patch(
                        f"/api/memories/{m_other}",
                        json={"scope_key": scope, "tier": "opus", "importance": 6},
                    )
                    self.assertEqual(r_patch.status, 200)
                    d_patch = await r_patch.json()
                    self.assertTrue(d_patch["ok"])
                    self.assertTrue(d_patch["tier_locked"])

                    # 72 小时首次自动巡检：从未分类过 -> 立即自动执行；m_opus 直通升 Mythos，m_other 因手动锁定保持 Opus
                    t_now = time.time()
                    auto_runs_1 = await hub.run_due_tier_classifications_once(now_ts=t_now)
                    self.assertEqual(len(auto_runs_1), 1)
                    # 未满 72h 再次触发 -> 跳过
                    auto_runs_skip = await hub.run_due_tier_classifications_once(now_ts=t_now + 12 * 3600)
                    self.assertEqual(auto_runs_skip, [])
                    # 超过 72h 再次触发 -> 重新自动巡检
                    auto_runs_2 = await hub.run_due_tier_classifications_once(now_ts=t_now + 73 * 3600)
                    self.assertEqual(len(auto_runs_2), 1)

                    r_list = await client.get(f"/api/memories?scope={scope}")
                    self.assertEqual(r_list.status, 200)
                    d_list = await r_list.json()
                    by_id = {it["id"]: it for it in d_list["items"]}
                    # m_opus 自动直通生效为 Mythos，原文未被修改
                    self.assertEqual(by_id[m_opus]["tier"], TIER_MYTHOS)
                    self.assertFalse(by_id[m_opus]["pending_mythos"])
                    self.assertEqual(by_id[m_opus]["content"], "佐言常用 RTX 显卡在本地调试开源模型")
                    # m_other 因手动锁定，尽管 AI 输出 sonnet 仍被严格保护在 Opus
                    self.assertEqual(by_id[m_other]["tier"], TIER_OPUS)
                    self.assertTrue(by_id[m_other]["tier_locked"])

                    # 校验 lifecycle 返回 72h 自动分级状态
                    r_lc = await client.get(f"/api/memory/lifecycle?scope={scope}")
                    self.assertEqual(r_lc.status, 200)
                    tc = (await r_lc.json())["tier_classification"]
                    self.assertEqual(tc["interval_hours"], 72)
                    self.assertEqual(tc["mythos_cap"], 12)
                    self.assertGreater(tc["last_classified_at"], 0)

                    # 校验 12 槽 Mythos 硬上限：填满 12 条后第 13 条模型提议 mythos 自动落为 Opus★8+pending_mythos
                    cur_m = hub.store.count_pinned_memories(scope)
                    distinct_anchors = [
                        "主人对香菜和葱花严重抗拒",
                        "每周二晚上固定去健身房撸铁",
                        "家里养的橘猫名字叫做大团子",
                        "对青霉素和头孢类药物严重过敏",
                        "日常喝咖啡只选冰美式绝不加糖",
                        "小汽车每年十月都要记得年检",
                        "住在靠海小区湿度高怕受潮发霉",
                        "深夜写代码习惯听纯音乐钢琴曲",
                        "看电影最讨厌被提前剧透结局",
                        "每月一号固定要记得缴纳房租水电",
                        "主人的备用应急邮箱是公司内网",
                    ]
                    for idx in range(max(0, 12 - cur_m)):
                        hub.store.add_memory(scope, distinct_anchors[idx], source="manual", tier="mythos", importance=10)
                    self.assertEqual(hub.store.count_pinned_memories(scope), 12)
                    overflow_id = hub.store.apply_memory_op(
                        scope,
                        {"action": "add", "target_id": None, "content": "第13条超高优核心锚点规则", "tier": "mythos", "importance": 10},
                    )
                    self.assertIsNotNone(overflow_id)
                    ov_rec = next(m for m in hub.store.list_memories(scope) if m.id == overflow_id)
                    self.assertEqual(ov_rec.tier, TIER_OPUS)
                    self.assertTrue(ov_rec.pending_mythos)
                    self.assertGreaterEqual(ov_rec.importance, 8)

        asyncio.run(_run())

    def test_plugin_marketplace_weather_select_permissions_and_qq_url_guard(self) -> None:
        import hashlib
        import io
        import json as _json
        import zipfile
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.bot import DafeiyuLiteClient
        from dafeiyu_lite.config import PACKAGE_ROOT
        from dafeiyu_lite.integrations import (
            IntegrationContext,
            IntegrationSecretStore,
            PluginError,
            sanitize_qq_outbound_urls,
        )
        from dafeiyu_lite.webui import WebUIServer

        # 0) 确认核心目录已移除内置 weather.py，且官方 catalog.json SHA-256 精确匹配磁盘文件
        self.assertFalse((PACKAGE_ROOT / "dafeiyu_lite" / "integrations" / "weather.py").exists())
        ext_dir = PACKAGE_ROOT / "extensions"
        disk_catalog = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
        avail_entries = [p for p in disk_catalog["plugins"] if p.get("status") == "available"]
        self.assertTrue(any(p["plugin_id"] == "weather" for p in avail_entries))
        for p in avail_entries:
            pid = p["plugin_id"]
            for f in p["files"]:
                raw = (ext_dir / pid / f["path"]).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), f["sha256"])

        # 1) QQ 出站裸 URL 自动脱敏
        sanitized = sanitize_qq_outbound_urls("推荐你听 https://music.163.com/#/song?id=123 超好听！")
        self.assertNotIn("https://", sanitized)
        self.assertNotIn("music.163.com", sanitized)
        self.assertIn("music·163·com", sanitized)

        # 构造模拟远端市场服务
        bad_sha_mode = {"enabled": False}

        async def _mock_catalog(_request: web.Request) -> web.Response:
            cat = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
            cat["base_raw_url"] = str(_request.url.origin()) + "/ext"
            if bad_sha_mode["enabled"]:
                for p in cat["plugins"]:
                    if p["plugin_id"] == "weather":
                        p["files"][0]["sha256"] = "0" * 64
            return web.json_response(cat)

        async def _mock_ext_file(request: web.Request) -> web.Response:
            pid = request.match_info["pid"]
            rel = request.match_info["rel"]
            fpath = ext_dir / pid / rel
            if not fpath.is_file():
                raise web.HTTPNotFound()
            return web.Response(body=fpath.read_bytes(), content_type="application/octet-stream")

        mock_app = web.Application()
        mock_app.router.add_get("/catalog.json", _mock_catalog)
        mock_app.router.add_get("/ext/{pid}/{rel:.+}", _mock_ext_file)

        async def _run() -> None:
            async with TestServer(mock_app) as mock_srv:
                with tempfile.TemporaryDirectory() as tmp:
                    rt = Path(tmp) / "rt"
                    cfg = AppConfig(
                        runtime_dir=rt,
                        db_path=rt / "int.sqlite3",
                        settings_path=rt / "settings.json",
                        user_location_label="中国·杭州",
                        extensions_catalog_url=str(mock_srv.make_url("/catalog.json")),
                    )
                    # 验证自定义 runtime_dir 自动隔离 integrations 与 plugins 路径
                    self.assertEqual(cfg.integrations_config_path, rt / "integrations.json")
                    self.assertEqual(cfg.integrations_secrets_path, rt / "integration_secrets.json")
                    self.assertEqual(cfg.plugins_dir, rt / "plugins")

                    # 验证独立密钥存储读写与脱敏
                    sec_store = IntegrationSecretStore(cfg.integrations_secrets_path)
                    sec_store.update_service("spotify", {"access_token": "tok_1234567890abcdef"})
                    masked = sec_store.masked_summary("spotify")["access_token"]
                    self.assertNotIn("1234567890", masked)
                    self.assertIn("••••", masked)

                    hub = RuntimeHub(cfg, load_persisted=False)
                    hub.integrations.plugin_store.allow_local_urls = True

                    # 核心启动默认零预装插件
                    self.assertEqual(hub.integrations.list_summary()["installed_count"], 0)
                    self.assertEqual(hub.integrations.list_summary()["enabled_count"], 0)

                    # 默认不强制刷新时优先读取随仓库内置的本地 extensions/ 目录
                    cat_local = await hub.integrations.fetch_catalog(force_remote=False)
                    self.assertEqual(cat_local["source"], "local")

                    # 验证 SHA-256 不匹配时严格拒绝安装
                    bad_sha_mode["enabled"] = True
                    cat_bad = await hub.integrations.fetch_catalog(force_remote=True)
                    self.assertEqual(cat_bad["source"], "remote")
                    with self.assertRaises(PluginError):
                        await hub.integrations.install_catalog_plugin("weather")
                    self.assertEqual(hub.integrations.list_summary()["installed_count"], 0)

                    # 恢复正确 SHA-256 并从模拟市场按需安装 weather v1.4.0（含 regions_data.json 与 ATTRIBUTION.md）
                    bad_sha_mode["enabled"] = False
                    await hub.integrations.fetch_catalog(force_remote=True)
                    inst_res = await hub.integrations.install_catalog_plugin("weather")
                    self.assertEqual(inst_res["item"]["service_id"], "weather")
                    self.assertEqual(inst_res["item"]["plugin_version"], "1.4.0")
                    self.assertTrue(inst_res["item"]["enabled"])
                    self.assertEqual(inst_res["summary"]["installed_count"], 1)
                    self.assertEqual(inst_res["summary"]["enabled_count"], 1)
                    # 手动关闭后原地重装升级，仍保留用户关闭状态
                    hub.integrations.update_service("weather", config_updates={"enabled": False})
                    reinst_res = await hub.integrations.install_catalog_plugin("weather")
                    self.assertFalse(reinst_res["item"]["enabled"])
                    self.assertTrue((rt / "plugins" / "weather" / "plugin.py").is_file())
                    self.assertTrue((rt / "plugins" / "weather" / "regions_data.json").is_file())
                    self.assertTrue((rt / "plugins" / "weather" / "ATTRIBUTION.md").is_file())

                    # 校验天气配置为全球四级联动（world_cascader）且数据端点可按需返回
                    schema = inst_res["item"]["config_schema"]
                    self.assertEqual(schema[0]["type"], "world_cascader")
                    self.assertEqual(schema[0]["data_url"], "/api/integrations/weather/data/regions")

                    weather = hub.integrations._services["weather"]
                    # 海外国家/州 0ms 直出开源内置坐标（无外网请求）
                    us_lat, us_lon, us_lbl = await weather._resolve_city("US|俄勒冈州")  # type: ignore[attr-defined]
                    self.assertAlmostEqual(us_lat, 43.9, delta=1.5)
                    self.assertAlmostEqual(us_lon, -120.5, delta=2.0)
                    self.assertIn("俄勒冈", us_lbl)
                    jp_lat, jp_lon, jp_lbl = await weather._resolve_city("JP|东京")  # type: ignore[attr-defined]
                    self.assertAlmostEqual(jp_lat, 35.68, delta=0.5)
                    self.assertIn("东京", jp_lbl)
                    # 中国旧纯文本值与四级结构化值均精确解析
                    cz_lat, cz_lon, cz_label = await weather._resolve_city("常州")  # type: ignore[attr-defined]
                    self.assertAlmostEqual(cz_lat, 31.7736, places=2)
                    self.assertAlmostEqual(cz_lon, 119.9540, places=2)
                    self.assertIn("常州", cz_label)
                    eff_city, eff_note = weather._effective_city({"city": "__sync_spacetime__"})  # type: ignore[attr-defined]
                    self.assertEqual(eff_city, "杭州")
                    self.assertIn("杭州", eff_note)

                    fetch_calls: list[str] = []

                    async def _fake_fetch(city_raw: str, *, force: bool = False):
                        fetch_calls.append(city_raw)
                        summary = f"{city_raw}实时天气：多云，21.5°C（体感21.0°C），今日17~24°C，湿度62%，风速9.5km/h，AQI 42(优)"
                        data = {"city": city_raw, "temp_c": 21.5, "condition": "多云", "us_aqi": 42}
                        weather._weather_cache[city_raw] = (1e12, data, summary)  # type: ignore[attr-defined]
                        return data, summary

                    weather.fetch_city_weather = _fake_fetch  # type: ignore[attr-defined,method-assign]

                    # 启用天气并验证 __sync_spacetime__ 自动联动时空地点
                    hub.integrations.update_service(
                        "weather",
                        config_updates={"enabled": True, "city": "__sync_spacetime__", "allow_in_group": False},
                    )
                    await hub.integrations.refresh_ambient_caches()
                    self.assertEqual(fetch_calls, ["杭州"])

                    # 三级隐私：allow_in_group=False 时，主人私聊可见缓存，群聊不可见缓存，但公共查询动作 query_city 可用
                    priv_ctx = IntegrationContext(scope_type="private", scope_key="private:owner", is_owner=True)
                    grp_member_ctx = IntegrationContext(scope_type="group", scope_key="group:g1", is_owner=False, sender_label="群友A")
                    priv_amb, priv_acts = await hub.integrations.build_prompt_context(priv_ctx, "今天冷不冷")
                    grp_amb, grp_acts = await hub.integrations.build_prompt_context(grp_member_ctx, "今天冷不冷")
                    self.assertIn("杭州实时天气", priv_amb)
                    self.assertNotIn("杭州实时天气", grp_amb)
                    self.assertIn("set_city", priv_acts)
                    self.assertIn("query_city", grp_acts)
                    self.assertNotIn("set_city", grp_acts)

                    # 非主人尝试执行 owner_write (set_city) -> 硬性拦截 owner_only
                    denied = await hub.integrations.execute_op(
                        {"service": "weather", "action": "set_city", "params": {"city": "上海"}},
                        grp_member_ctx,
                    )
                    self.assertIsNotNone(denied)
                    assert denied is not None
                    self.assertFalse(denied.ok)
                    self.assertEqual(denied.error, "owner_only")

                    # 主人执行 owner_write (set_city) -> 成功并持久化新城市
                    ok_set = await hub.integrations.execute_op(
                        {"service": "weather", "action": "set_city", "params": {"city": "成都"}},
                        priv_ctx,
                    )
                    self.assertIsNotNone(ok_set)
                    assert ok_set is not None
                    self.assertTrue(ok_set.ok)
                    self.assertEqual(hub.integrations.get_config("weather")["city"], "成都")

                    # 放开 allow_in_group=True 后，群聊可见默认城市天气状态感知
                    hub.integrations.update_service("weather", config_updates={"allow_in_group": True})
                    grp_amb_on, _ = await hub.integrations.build_prompt_context(grp_member_ctx, "你好")
                    self.assertIn("成都实时天气", grp_amb_on)

                    # 模拟 chat_turn 触发 query_city -> 1 次 followup 闭环汇总回复
                    class _IntBackend(LLMBackend):
                        backend_name = "agy_acp"

                        def __init__(self) -> None:
                            self.calls = 0
                            self.prompts: list[str] = []

                        async def start(self) -> None:
                            return None

                        async def close(self) -> None:
                            return None

                        async def check_quota(self, *, force: bool = False):
                            return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

                        async def reset_scope(self, scope_key: str) -> None:
                            return None

                        async def generate(self, req: ReplyRequest) -> ReplyResult:
                            self.calls += 1
                            self.prompts.append(req.prompt_text)
                            if self.calls == 1:
                                return ReplyResult(
                                    reply="本鱼帮你查一下上海天气~",
                                    sticker="",
                                    memory_op={"action": "none", "target_id": None, "content": ""},
                                    latency_ms=10.0,
                                    backend_name="agy_acp",
                                    model_name="m",
                                    raw_text="{}",
                                    integration_op={"service": "weather", "action": "query_city", "params": {"city": "上海"}},
                                )
                            return ReplyResult(
                                reply="上海现在多云 21.5°C，体感挺舒服的，空气也不错！",
                                sticker="",
                                memory_op={"action": "none", "target_id": None, "content": ""},
                                latency_ms=12.0,
                                backend_name="agy_acp",
                                model_name="m",
                                raw_text="{}",
                            )

                    fake_bk = _IntBackend()
                    hub.backend = fake_bk
                    turn_res = await hub.chat_turn(
                        channel="webui_sandbox",
                        scope_key="group:g1",
                        scope_type="group",
                        scope_name="测试群",
                        sender_id="u2",
                        sender_label="群友A",
                        is_owner=False,
                        text="上海现在天气怎么样？",
                        allow_memory=False,
                        persist_turns=False,
                    )
                    self.assertEqual(fake_bk.calls, 2)
                    self.assertIn("上海实时天气：多云，21.5°C", fake_bk.prompts[1])
                    self.assertIn("上海现在多云 21.5°C", turn_res["reply"])
                    self.assertTrue(turn_res["integration_action"]["ok"])
                    self.assertEqual(turn_res["integration_action"]["service"], "weather")
                    self.assertEqual(turn_res["integration_action"]["action"], "query_city")

                    # 验证 QQ 出站遇到 40034005 外链拦截时自动脱敏重发
                    class _FakeMsg:
                        def __init__(self) -> None:
                            self.sent: list[str] = []

                        async def reply(self, *, content: str, msg_seq: int = 1):
                            self.sent.append(content)
                            if "https://" in content:
                                raise RuntimeError("40034005 不允许发送未备案 URL")
                            return {"id": "ok-1"}

                    bot_cli = object.__new__(DafeiyuLiteClient)
                    fmsg = _FakeMsg()
                    ok_send, mid = await bot_cli._reply_text_with_retry(
                        fmsg,
                        "看看这个 https://www.bilibili.com/video/BV1xx411c7mD 超有趣",
                        scope_type="group",
                        max_attempts=2,
                    )
                    self.assertTrue(ok_send)
                    self.assertEqual(mid, "ok-1")
                    self.assertEqual(len(fmsg.sent), 2)
                    self.assertNotIn("https://", fmsg.sent[1])

                    # 验证 WebUI API: /api/integrations + catalog + upload zip (含 Zip Slip 拦截) + uninstall
                    ui = WebUIServer(hub)
                    async with TestClient(TestServer(ui.app)) as client:
                        r_np = await client.post(
                            "/api/integrations/now-playing",
                            json={"title": "光年之外", "artist": "邓紫棋", "source_app": "网易云音乐", "allow_in_group": False},
                        )
                        self.assertEqual(r_np.status, 200)
                        r_list = await client.get("/api/integrations")
                        self.assertEqual(r_list.status, 200)
                        d_list = await r_list.json()
                        self.assertEqual(d_list["installed_count"], 1)
                        self.assertEqual(d_list["enabled_count"], 1)
                        self.assertTrue(d_list["now_playing"]["active"])
                        self.assertEqual(d_list["now_playing"]["title"], "光年之外")

                        r_cat = await client.get("/api/integrations/catalog")
                        self.assertEqual(r_cat.status, 200)
                        d_cat = await r_cat.json()
                        self.assertTrue(any(p["plugin_id"] == "wiki_moegirl" for p in d_cat["plugins"]))

                        # 校验只读行政区划数据端点（缓存头 + 200+ 国家 + 常州武进区/溧阳市）
                        r_reg = await client.get("/api/integrations/weather/data/regions")
                        self.assertEqual(r_reg.status, 200)
                        self.assertIn("max-age=86400", r_reg.headers.get("Cache-Control", ""))
                        d_reg = await r_reg.json()
                        self.assertGreaterEqual(len(d_reg["countries"]), 200)
                        self.assertIn("武进区", d_reg["cn_pca"]["江苏省"]["常州市"])
                        self.assertIn("溧阳市", d_reg["cn_pca"]["江苏省"]["常州市"])

                        # 拦截含路径穿越的恶意 zip
                        evil_buf = io.BytesIO()
                        with zipfile.ZipFile(evil_buf, "w") as zf:
                            zf.writestr("../evil.py", "print(1)")
                        from aiohttp import FormData
                        fd_evil = FormData()
                        fd_evil.add_field("file", evil_buf.getvalue(), filename="evil.zip", content_type="application/zip")
                        r_evil = await client.post("/api/integrations/plugins/upload", data=fd_evil)
                        self.assertEqual(r_evil.status, 400)

                        # 上传合法自定义 .zip 插件（单层顶层目录包裹）
                        good_buf = io.BytesIO()
                        with zipfile.ZipFile(good_buf, "w") as zf:
                            zf.writestr(
                                "demo_hello-main/plugin.json",
                                _json.dumps({
                                    "plugin_id": "demo_hello",
                                    "display_name": "测试打招呼",
                                    "version": "1.0.0",
                                    "entry": "plugin.py",
                                }),
                            )
                            zf.writestr(
                                "demo_hello-main/plugin.py",
                                (
                                    "from dafeiyu_lite.integrations.base import ActionResult, BaseIntegration\n"
                                    "class DemoHello(BaseIntegration):\n"
                                    "    service_id = 'demo_hello'\n"
                                    "    display_name = '测试打招呼'\n"
                                    "    async def execute_action(self, action, params, ctx, config, secrets, update_config):\n"
                                    "        return ActionResult(ok=True, summary='hi')\n"
                                    "    async def test_connection(self, config, secrets):\n"
                                    "        return {'ok': True, 'detail': 'ok'}\n"
                                ),
                            )
                        fd_good = FormData()
                        fd_good.add_field("file", good_buf.getvalue(), filename="demo_hello.zip", content_type="application/zip")
                        r_good = await client.post("/api/integrations/plugins/upload", data=fd_good)
                        self.assertEqual(r_good.status, 200)
                        d_good = await r_good.json()
                        self.assertTrue(d_good["ok"])
                        self.assertEqual(d_good["summary"]["installed_count"], 2)

                        # 热卸载 weather 与 demo_hello
                        r_del = await client.delete("/api/integrations/plugins/weather")
                        self.assertEqual(r_del.status, 200)
                        self.assertFalse((rt / "plugins" / "weather").exists())
                        r_del2 = await client.delete("/api/integrations/plugins/demo_hello")
                        self.assertEqual(r_del2.status, 200)
                        d_del2 = await r_del2.json()
                        self.assertEqual(d_del2["summary"]["installed_count"], 0)

        asyncio.run(_run())

    def test_wiki_moegirl_extension_lookup_fallback_and_rich_media_delivery(self) -> None:
        import base64
        import hashlib
        import json as _json
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from dafeiyu_lite.bot import DafeiyuLiteClient
        from dafeiyu_lite.config import PACKAGE_ROOT
        from dafeiyu_lite.integrations import IntegrationContext

        ext_dir = PACKAGE_ROOT / "extensions"
        disk_catalog = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
        wm = next(p for p in disk_catalog["plugins"] if p["plugin_id"] == "wiki_moegirl")
        self.assertEqual(wm["status"], "available")
        self.assertEqual(wm["version"], "1.0.1")
        for f in wm["files"]:
            raw = (ext_dir / "wiki_moegirl" / f["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), f["sha256"])

        # 合法 1x1 PNG 测试图（魔数有效）
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )

        async def _mock_catalog(request: web.Request) -> web.Response:
            cat = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
            cat["base_raw_url"] = str(request.url.origin()) + "/ext"
            return web.json_response(cat)

        async def _mock_ext_file(request: web.Request) -> web.Response:
            fpath = ext_dir / request.match_info["pid"] / request.match_info["rel"]
            if not fpath.is_file():
                raise web.HTTPNotFound()
            return web.Response(body=fpath.read_bytes(), content_type="application/octet-stream")

        # 模拟 moegirl.uk 故障 -> 自动切换 moegirl.icu
        async def _mock_moe_fail(_request: web.Request) -> web.Response:
            return web.Response(status=503, text="unavailable")

        async def _mock_moe_ok(request: web.Request) -> web.Response:
            q = request.query
            if q.get("list") == "search":
                sr = q.get("srsearch", "")
                if "初音未来" in sr:
                    return web.json_response({
                        "query": {"search": [{"title": "初音未来", "snippet": "虚拟歌手<span>初音未来</span>"}]}
                    })
                return web.json_response({"query": {"search": []}})
            if q.get("prop") == "extracts":
                return web.json_response({
                    "query": {"pages": {"7434": {"title": "初音未来", "extract": "初音未来是 Crypton 推出的虚拟歌手角色。"}}}
                })
            if q.get("generator") == "images":
                img_url = str(request.url.origin()) + "/img/miku.png"
                return web.json_response({
                    "query": {
                        "pages": {
                            "1": {
                                "title": "File:Ambox_currentevent.svg",
                                "imageinfo": [{"mime": "image/svg+xml", "width": 64, "height": 64, "url": img_url}],
                            },
                            "2": {
                                "title": "File:Miku_v6.png",
                                "imageinfo": [{"mime": "image/png", "width": 800, "height": 900, "thumburl": img_url}],
                            },
                        }
                    }
                })
            raise web.HTTPBadRequest()

        async def _mock_wiki_search(request: web.Request) -> web.Response:
            sr = request.query.get("srsearch", "")
            if "黑洞" in sr:
                return web.json_response({"query": {"search": [{"title": "黑洞", "snippet": "时空曲率极强的天体"}]}})
            return web.json_response({"query": {"search": []}})

        async def _mock_wiki_summary(request: web.Request) -> web.Response:
            return web.json_response({
                "type": "standard",
                "title": "黑洞",
                "extract": "黑洞是引力极强导致光也无法逃逸的天体。",
            })

        async def _mock_img(_request: web.Request) -> web.Response:
            return web.Response(body=tiny_png, content_type="image/png")

        mock_app = web.Application()
        mock_app.router.add_get("/catalog.json", _mock_catalog)
        mock_app.router.add_get("/ext/{pid}/{rel:.+}", _mock_ext_file)
        mock_app.router.add_get("/moe_fail/api.php", _mock_moe_fail)
        mock_app.router.add_get("/moe_ok/api.php", _mock_moe_ok)
        mock_app.router.add_get("/wiki/api.php", _mock_wiki_search)
        mock_app.router.add_get("/wiki/summary/{title}", _mock_wiki_summary)
        mock_app.router.add_get("/img/miku.png", _mock_img)

        async def _run() -> None:
            async with TestServer(mock_app) as mock_srv:
                origin = str(mock_srv.make_url("/")).rstrip("/")
                with tempfile.TemporaryDirectory() as tmp:
                    rt = Path(tmp) / "rt"
                    cfg = AppConfig(
                        runtime_dir=rt,
                        db_path=rt / "wm.sqlite3",
                        settings_path=rt / "settings.json",
                        extensions_catalog_url=f"{origin}/catalog.json",
                    )
                    hub = RuntimeHub(cfg, load_persisted=False)
                    hub.integrations.plugin_store.allow_local_urls = True

                    # 从模拟市场安装 wiki_moegirl
                    await hub.integrations.fetch_catalog(force_remote=True)
                    inst = await hub.integrations.install_catalog_plugin("wiki_moegirl")
                    self.assertEqual(inst["item"]["service_id"], "wiki_moegirl")
                    schema = inst["item"]["config_schema"]
                    self.assertEqual(len(schema), 3)
                    self.assertTrue(all(f["type"] == "select" for f in schema))

                    svc = hub.integrations._services["wiki_moegirl"]
                    svc._moegirl_mirrors_override = [f"{origin}/moe_fail/api.php", f"{origin}/moe_ok/api.php"]  # type: ignore[attr-defined]
                    svc._wikipedia_search_url = f"{origin}/wiki/api.php"  # type: ignore[attr-defined]
                    svc._wikipedia_summary_base = f"{origin}/wiki/summary/"  # type: ignore[attr-defined]
                    svc._allow_local_urls = True  # type: ignore[attr-defined]
                    hub.integrations.update_service("wiki_moegirl", config_updates={"enabled": True, "send_image": "on_request"})

                    # 1) 验证萌娘百科镜像切换 + 过滤 SVG 图标选出 PNG 配图
                    ctx = IntegrationContext(scope_type="group", scope_key="group:g1", is_owner=False, sender_label="群友")
                    res_moe = await hub.integrations.execute_op(
                        {"service": "wiki_moegirl", "action": "lookup_wiki", "params": {"query": "初音未来", "with_image": True}},
                        ctx,
                    )
                    self.assertIsNotNone(res_moe)
                    assert res_moe is not None
                    self.assertTrue(res_moe.ok)
                    self.assertIn("初音未来", res_moe.summary)
                    self.assertEqual(res_moe.media_mime, "image/png")
                    self.assertEqual(res_moe.media_bytes, tiny_png)

                    # 2) 验证萌娘未命中自动跨源兜底中文维基百科
                    res_wiki = await hub.integrations.execute_op(
                        {"service": "wiki_moegirl", "action": "lookup_wiki", "params": {"query": "黑洞"}},
                        ctx,
                    )
                    self.assertIsNotNone(res_wiki)
                    assert res_wiki is not None
                    self.assertTrue(res_wiki.ok)
                    self.assertEqual(res_wiki.data["source"], "wikipedia")
                    self.assertIn("引力极强", res_wiki.summary)

                    # 3) 验证 chat_turn 触发 lookup_wiki(with_image=True) -> Followup + integration_media 返回
                    class _WikiBackend(LLMBackend):
                        backend_name = "agy_acp"

                        def __init__(self) -> None:
                            self.calls = 0

                        async def start(self) -> None:
                            return None

                        async def close(self) -> None:
                            return None

                        async def check_quota(self, *, force: bool = False):
                            return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

                        async def reset_scope(self, scope_key: str) -> None:
                            return None

                        async def generate(self, req: ReplyRequest) -> ReplyResult:
                            self.calls += 1
                            if self.calls == 1:
                                return ReplyResult(
                                    reply="我去查一下初音未来~",
                                    sticker="",
                                    memory_op={"action": "none", "target_id": None, "content": ""},
                                    latency_ms=10.0,
                                    backend_name="agy_acp",
                                    model_name="m",
                                    raw_text="{}",
                                    integration_op={
                                        "service": "wiki_moegirl",
                                        "action": "lookup_wiki",
                                        "params": {"query": "初音未来", "with_image": True},
                                    },
                                )
                            return ReplyResult(
                                reply="初音未来是 Crypton 推出的超人气虚拟歌手，配图发你啦！",
                                sticker="",
                                memory_op={"action": "none", "target_id": None, "content": ""},
                                latency_ms=12.0,
                                backend_name="agy_acp",
                                model_name="m",
                                raw_text="{}",
                            )

                    hub.backend = _WikiBackend()
                    turn_res = await hub.chat_turn(
                        channel="webui_sandbox",
                        scope_key="group:g1",
                        scope_type="group",
                        scope_name="测试群",
                        sender_id="u2",
                        sender_label="群友",
                        is_owner=False,
                        text="初音未来是谁？顺便给我看张图",
                        allow_memory=False,
                        persist_turns=False,
                    )
                    self.assertTrue(turn_res["integration_action"]["ok"])
                    self.assertTrue(turn_res["integration_action"]["has_media"])
                    self.assertIsNotNone(turn_res["integration_media"])
                    self.assertEqual(turn_res["integration_media"]["mime"], "image/png")
                    self.assertEqual(base64.b64decode(turn_res["integration_media"]["b64"]), tiny_png)

                    # 4) 验证 QQ 发送层通过 file_type=1 富媒体上传发送插件配图（无裸 URL）
                    uploaded_calls: list[dict] = []

                    class _FakeHttp:
                        async def request(self, route, json=None):
                            uploaded_calls.append({"path": route.path, "json": json})
                            return {"file_info": "FI_WIKI_1"}

                    class _FakeMsg:
                        group_openid = "GRP_1"

                        def __init__(self) -> None:
                            self.replies: list[dict] = []

                        async def reply(self, **kwargs):
                            self.replies.append(kwargs)
                            return {"id": "m1"}

                    bot_cli = object.__new__(DafeiyuLiteClient)
                    bot_cli.hub = hub
                    bot_cli.http = _FakeHttp()
                    fmsg = _FakeMsg()
                    sent_ok = await bot_cli._try_send_media_bytes(
                        fmsg,
                        turn_res["integration_media"]["b64"],
                        caption="初音未来",
                        private=False,
                        sequence=2,
                    )
                    self.assertTrue(sent_ok)
                    self.assertEqual(len(uploaded_calls), 1)
                    self.assertEqual(uploaded_calls[0]["json"]["file_type"], 1)
                    self.assertEqual(fmsg.replies[0]["msg_type"], 7)
                    self.assertEqual(fmsg.replies[0]["media"]["file_info"], "FI_WIKI_1")

                    # 5) 卸载清理验证
                    await hub.integrations.uninstall_plugin("wiki_moegirl")
                    self.assertFalse((rt / "plugins" / "wiki_moegirl").exists())

        asyncio.run(_run())

    def test_qr_svg_encoder_and_bilibili_extension_lifecycle(self) -> None:
        import base64
        import hashlib
        import json as _json
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.config import PACKAGE_ROOT
        from dafeiyu_lite.integrations import IntegrationContext
        from dafeiyu_lite.integrations.qr_svg import (
            _build_interleaved_codewords,
            _pick_version,
            encode_qr_matrix,
            encode_qr_svg_data_uri,
            rs_check_syndrome,
        )
        from dafeiyu_lite.webui import WebUIServer

        # 1) 验证 QR SVG 编码器对 126 字节真实 B站扫码链接的输出合法且 RS syndrome 全 0
        sample_url = "https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1&callback=close&qrcode_key=1cb356f243eb280865638547c661688c&from="
        spec = _pick_version(len(sample_url.encode("utf-8")))
        ver, dblk, eblk, bcnt, _ = spec
        self.assertEqual(ver, 6)
        cw = _build_interleaved_codewords(sample_url.encode("utf-8"), spec)
        for b in range(bcnt):
            blk = bytes(cw[b + i * bcnt] for i in range(dblk)) + bytes(cw[dblk * bcnt + b + j * bcnt] for j in range(eblk))
            self.assertTrue(rs_check_syndrome(blk, eblk))
        mat = encode_qr_matrix(sample_url)
        self.assertEqual(len(mat), 41)
        # 校验左上角 7x7 定位符边框与中心
        self.assertTrue(mat[0][0] and mat[0][6] and mat[6][0] and mat[6][6] and mat[3][3])
        self.assertFalse(mat[1][1] or mat[5][5])
        qr_uri = encode_qr_svg_data_uri(sample_url)
        self.assertTrue(qr_uri.startswith("data:image/svg+xml;base64,"))

        # 2) 校验 catalog.json 中 bilibili SHA-256 精确匹配磁盘文件
        ext_dir = PACKAGE_ROOT / "extensions"
        disk_catalog = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
        bl = next(p for p in disk_catalog["plugins"] if p["plugin_id"] == "bilibili")
        self.assertEqual(bl["status"], "available")
        for f in bl["files"]:
            raw = (ext_dir / "bilibili" / f["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), f["sha256"])

        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        poll_seq = {"step": 0}
        post_calls: list[tuple[str, dict]] = []

        async def _mock_catalog(request: web.Request) -> web.Response:
            cat = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
            cat["base_raw_url"] = str(request.url.origin()) + "/ext"
            return web.json_response(cat)

        async def _mock_ext_file(request: web.Request) -> web.Response:
            fpath = ext_dir / request.match_info["pid"] / request.match_info["rel"]
            if not fpath.is_file():
                raise web.HTTPNotFound()
            return web.Response(body=fpath.read_bytes(), content_type="application/octet-stream")

        async def _mock_b23(_request: web.Request) -> web.Response:
            raise web.HTTPFound(location="https://www.bilibili.com/video/BV1AbCdEfGh1?spm_id_from=333")

        async def _mock_wbi_view(request: web.Request) -> web.Response:
            cover_url = str(request.url.origin()) + "/img/cover.png"
            return web.json_response({
                "code": 0,
                "data": {
                    "bvid": "BV1AbCdEfGh1",
                    "aid": 987654,
                    "title": "大肥鱼实况测试视频",
                    "owner": {"name": "佐言"},
                    "tname_v2": "科技",
                    "duration": 185,
                    "desc": "这是一个用于测试的视频简介。",
                    "pic": cover_url,
                    "stat": {"view": 123456, "danmaku": 456, "like": 7890, "coin": 1234, "favorite": 5678},
                },
            })

        async def _mock_popular(_request: web.Request) -> web.Response:
            return web.json_response({
                "code": 0,
                "data": {"list": [{"bvid": "BV1AbCdEfGh1", "title": "热门测试1", "owner": {"name": "UP1"}, "stat": {"view": 50000}}]},
            })

        async def _mock_qr_gen(_request: web.Request) -> web.Response:
            return web.json_response({"code": 0, "data": {"url": sample_url, "qrcode_key": "qk_test_1"}})

        async def _mock_qr_poll(_request: web.Request) -> web.Response:
            poll_seq["step"] += 1
            if poll_seq["step"] == 1:
                return web.json_response({"code": 0, "data": {"code": 86101, "message": "未扫码"}})
            if poll_seq["step"] == 2:
                return web.json_response({"code": 0, "data": {"code": 86090, "message": "已扫码"}})
            resp = web.json_response({
                "code": 0,
                "data": {
                    "code": 0,
                    "url": "https://passport.biligame.com/x/passport-login/web/crossDomain?SESSDATA=secret_sess_999&bili_jct=csrf_888&DedeUserID=42",
                },
            })
            return resp

        async def _mock_history(_request: web.Request) -> web.Response:
            return web.json_response({
                "code": 0,
                "data": {"list": [{"title": "昨天看过的动画杂谈", "author_name": "漫评菌"}]},
            })

        async def _mock_like(request: web.Request) -> web.Response:
            data = dict(await request.post())
            post_calls.append(("like", data))
            return web.json_response({"code": 0, "message": "0"})

        async def _mock_toview(request: web.Request) -> web.Response:
            data = dict(await request.post())
            post_calls.append(("toview", data))
            return web.json_response({"code": 0, "message": "0"})

        async def _mock_cover(_request: web.Request) -> web.Response:
            return web.Response(body=tiny_png, content_type="image/png")

        mock_app = web.Application()
        mock_app.router.add_get("/catalog.json", _mock_catalog)
        mock_app.router.add_get("/ext/{pid}/{rel:.+}", _mock_ext_file)
        mock_app.router.add_get("/b23/{code}", _mock_b23)
        mock_app.router.add_get("/api/x/web-interface/wbi/view", _mock_wbi_view)
        mock_app.router.add_get("/api/x/web-interface/popular", _mock_popular)
        mock_app.router.add_get("/api/x/web-interface/history/cursor", _mock_history)
        mock_app.router.add_post("/api/x/web-interface/archive/like", _mock_like)
        mock_app.router.add_post("/api/x/v2/history/toview/add", _mock_toview)
        mock_app.router.add_get("/passport/x/passport-login/web/qrcode/generate", _mock_qr_gen)
        mock_app.router.add_get("/passport/x/passport-login/web/qrcode/poll", _mock_qr_poll)
        mock_app.router.add_get("/img/cover.png", _mock_cover)

        async def _run() -> None:
            async with TestServer(mock_app) as mock_srv:
                origin = str(mock_srv.make_url("/")).rstrip("/")
                with tempfile.TemporaryDirectory() as tmp:
                    rt = Path(tmp) / "rt"
                    cfg = AppConfig(
                        runtime_dir=rt,
                        db_path=rt / "bl.sqlite3",
                        settings_path=rt / "settings.json",
                        extensions_catalog_url=f"{origin}/catalog.json",
                    )
                    hub = RuntimeHub(cfg, load_persisted=False)
                    hub.integrations.plugin_store.allow_local_urls = True

                    await hub.integrations.fetch_catalog(force_remote=True)
                    inst = await hub.integrations.install_catalog_plugin("bilibili")
                    self.assertEqual(inst["item"]["service_id"], "bilibili")
                    self.assertEqual(inst["item"]["plugin_version"], "1.0.2")
                    self.assertEqual(inst["item"]["auth_mode"], "qr_cookie")
                    bili_guide = inst["item"].get("setup_guide")
                    self.assertIsInstance(bili_guide, dict)
                    self.assertEqual(len(bili_guide.get("modes") or []), 2)
                    self.assertTrue(any("passport.bilibili.com" in lk["url"] for lk in (bili_guide.get("quick_links") or [])))
                    self.assertEqual(len(bili_guide.get("steps") or []), 4)
                    self.assertGreaterEqual(len(bili_guide.get("faq") or []), 3)
                    self.assertGreaterEqual(len(bili_guide.get("examples") or []), 3)
                    for lk in bili_guide.get("quick_links") or []:
                        self.assertTrue(lk["url"].startswith("https://"))

                    svc = hub.integrations._services["bilibili"]
                    svc._api_base = f"{origin}/api"  # type: ignore[attr-defined]
                    svc._passport_base = f"{origin}/passport"  # type: ignore[attr-defined]
                    svc._b23_base = f"{origin}/b23"  # type: ignore[attr-defined]
                    svc._allow_local_urls = True  # type: ignore[attr-defined]
                    hub.integrations.update_service("bilibili", config_updates={"enabled": True, "allow_in_group": False})

                    # 免登录自动展开 b23.tv 短链并预解析视频信息
                    grp_ctx = IntegrationContext(scope_type="group", scope_key="group:g1", is_owner=False, sender_label="群友")
                    priv_ctx = IntegrationContext(scope_type="private", scope_key="private:owner", is_owner=True)
                    enriched, _ = await hub.integrations.build_prompt_context(grp_ctx, "看这个 https://b23.tv/abc1234")
                    self.assertIn("大肥鱼实况测试视频", enriched)
                    self.assertIn("BV1AbCdEfGh1", enriched)

                    # 免登录查询视频详情并附带封面图字节
                    vid_res = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "get_video", "params": {"bvid": "BV1AbCdEfGh1", "with_cover": True}},
                        grp_ctx,
                    )
                    self.assertIsNotNone(vid_res)
                    assert vid_res is not None
                    self.assertTrue(vid_res.ok)
                    self.assertEqual(vid_res.media_bytes, tiny_png)
                    self.assertEqual(vid_res.media_mime, "image/png")

                    # 免登录查热门
                    pop_res = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "get_popular", "params": {"limit": 3}},
                        grp_ctx,
                    )
                    assert pop_res is not None and pop_res.ok
                    self.assertIn("热门测试1", pop_res.summary)

                    # WebUI 扫码登录完整状态机（waiting -> scanned -> confirmed）
                    ui = WebUIServer(hub)
                    async with TestClient(TestServer(ui.app)) as client:
                        r_st = await client.post("/api/integrations/bilibili/qr/start")
                        self.assertEqual(r_st.status, 200)
                        d_st = await r_st.json()
                        self.assertTrue(d_st["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,"))
                        qk = d_st["qr_key"]

                        r_p1 = await client.post("/api/integrations/bilibili/qr/poll", json={"qr_key": qk})
                        self.assertEqual((await r_p1.json())["status"], "waiting")
                        r_p2 = await client.post("/api/integrations/bilibili/qr/poll", json={"qr_key": qk})
                        self.assertEqual((await r_p2.json())["status"], "scanned")
                        r_p3 = await client.post("/api/integrations/bilibili/qr/poll", json={"qr_key": qk})
                        d_p3 = await r_p3.json()
                        self.assertEqual(d_p3["status"], "confirmed")
                        # 脱敏响应不包含明文 SESSDATA
                        self.assertNotIn("secret_sess_999", _json.dumps(d_p3))
                        self.assertEqual(hub.integrations.secret_store.get_service("bilibili")["SESSDATA"], "secret_sess_999")

                    # 三级权限校验
                    r_deny_hist = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "get_history", "params": {}},
                        grp_ctx,
                    )
                    assert r_deny_hist is not None and not r_deny_hist.ok and r_deny_hist.error == "scope_forbidden"

                    r_deny_like = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "like_video", "params": {"bvid": "BV1AbCdEfGh1"}},
                        grp_ctx,
                    )
                    assert r_deny_like is not None and not r_deny_like.ok and r_deny_like.error == "owner_only"

                    r_ok_hist = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "get_history", "params": {}},
                        priv_ctx,
                    )
                    assert r_ok_hist is not None and r_ok_hist.ok and "昨天看过的动画杂谈" in r_ok_hist.summary

                    r_ok_like = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "like_video", "params": {"bvid": "BV1AbCdEfGh1"}},
                        priv_ctx,
                    )
                    assert r_ok_like is not None and r_ok_like.ok
                    r_ok_wl = await hub.integrations.execute_op(
                        {"service": "bilibili", "action": "watch_later", "params": {"bvid": "BV1AbCdEfGh1"}},
                        priv_ctx,
                    )
                    assert r_ok_wl is not None and r_ok_wl.ok
                    self.assertEqual(post_calls[0][1]["csrf"], "csrf_888")
                    self.assertEqual(post_calls[1][1]["aid"], "987654")

                    # 卸载清理（目录与凭据全部移除）
                    await hub.integrations.uninstall_plugin("bilibili")
                    self.assertFalse((rt / "plugins" / "bilibili").exists())
                    self.assertEqual(hub.integrations.secret_store.get_service("bilibili"), {})

        asyncio.run(_run())

    def test_integration_usage_trace_and_metrics_visibility(self) -> None:
        from dafeiyu_lite.backends.base import LLMBackend
        from dafeiyu_lite.integrations.base import (
            ActionResult,
            ActionSpec,
            BaseIntegration,
            IntegrationContext,
            PERMISSION_OWNER_WRITE,
            PERMISSION_PUBLIC_QUERY,
        )

        tiny_png = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000d49444154789c63f8cfc0f01f00050001ff8999410d0000000049454e44ae426082"
        )

        class _MockTracePlugin(BaseIntegration):
            service_id = "wiki_moegirl"
            display_name = "萌娘百科 & 维基百科"
            plugin_version = "1.0.1"
            region = "cn"
            auth_mode = "none"
            category = "knowledge"
            description = "测试插件"
            is_personal_ambient = False

            def default_config(self) -> dict:
                return {"enabled": True, "allow_in_group": True}

            def get_cached_ambient(self, config: dict) -> str | None:
                return "晴 22°C 苏州" if config.get("emit_ambient") else None

            async def enrich_message(self, user_text: str, ctx: IntegrationContext, config: dict, secrets: dict) -> str | None:
                if "b23.tv" in user_text:
                    return "已预解析视频：测试标题"
                return None

            def list_actions(self) -> tuple[ActionSpec, ...]:
                return (
                    ActionSpec(
                        name="lookup_wiki",
                        description="查词条",
                        permission=PERMISSION_PUBLIC_QUERY,
                        params_hint='{"query": "词条"}',
                        needs_followup=True,
                    ),
                    ActionSpec(
                        name="like_video",
                        description="点赞",
                        permission=PERMISSION_OWNER_WRITE,
                        params_hint='{"bvid": "BV1"}',
                        needs_followup=False,
                    ),
                )

            async def execute_action(self, action, params, ctx, config, secrets, update_config):
                if action == "lookup_wiki":
                    return ActionResult(
                        ok=True,
                        summary=f"查到 {params.get('query', '')} 的百科摘要",
                        needs_followup=True,
                        media_bytes=tiny_png,
                        media_mime="image/png",
                        media_caption="词条配图",
                    )
                return ActionResult(ok=True, summary="已点赞")

            async def test_connection(self, config: dict, secrets: dict) -> dict:
                return {"ok": True, "detail": "mock ok"}

        class _FakeTraceBackend(LLMBackend):
            backend_name = "agy_acp"

            def __init__(self, op_seq: list[dict | None]) -> None:
                self.op_seq = list(op_seq)
                self.quota_guard = QuotaGuard(ttl_sec=300, min_five_hour_pct=10.0, min_weekly_pct=10.0)
                self.model_catalog = {"gemini-4-carbon-low": "Gemini 4 Carbon (Low)"}
                self.snap = QuotaSnapshot(
                    five_hour_remaining_pct=90.0,
                    weekly_remaining_pct=90.0,
                    checked_at=0.0,
                    active_pool="gemini",
                    pools=(QuotaPool("gemini", "Gemini 模型池", 90.0, 90.0),),
                )

            async def start(self) -> None:
                return None

            async def close(self) -> None:
                return None

            async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
                return True, self.snap

            async def reset_scope(self, scope_key: str) -> None:
                return None

            async def generate(self, req: ReplyRequest) -> ReplyResult:
                op = self.op_seq.pop(0) if self.op_seq else None
                return ReplyResult(
                    reply="测试回复",
                    sticker="",
                    memory_op={"action": "none", "target_id": None, "content": ""},
                    latency_ms=50.0,
                    backend_name="agy_acp",
                    model_name="gemini-4-carbon-low",
                    raw_text="{}",
                    integration_op=op,
                )

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = AppConfig(
                    agy_model="gemini-4-carbon-low",
                    runtime_dir=root / "runtime",
                    db_path=root / "runtime" / "trace.sqlite3",
                    persona_path=root / "persona.md",
                    persona_backup_dir=root / "runtime" / "backups",
                    settings_path=root / "runtime" / "settings.json",
                    stickers_dir=root / "stickers",
                    agy_sandbox_dir=root / "runtime" / "agy",
                    codex_sandbox_dir=root / "runtime" / "codex",
                    post_review_mode="off",
                    decision_enabled=False,
                    web_search_enabled=False,
                )
                shutil.copy2(AppConfig().persona_path, cfg.persona_path)
                hub = RuntimeHub(cfg, load_persisted=False)

                # 1) 未启用任何插件时 trace 为空，status 返回 installed/enabled 计数
                hub.backend = _FakeTraceBackend([None])
                r0 = await hub.chat_turn(
                    channel="sandbox",
                    scope_key="private:u1",
                    scope_type="private",
                    scope_name="私聊",
                    sender_id="u1",
                    sender_label="佐言",
                    is_owner=True,
                    text="你好",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertEqual(r0["integrations_trace"], [])
                snap0 = hub.get_status_snapshot()
                self.assertEqual(snap0["integrations_installed"], 0)
                self.assertEqual(snap0["integrations_enabled"], 0)
                self.assertEqual(snap0["recent_metrics"][0]["integrations_trace"], [])

                # 2) 注册并启用插件后验证 ambient 与 enriched 追踪及统计递增
                svc = _MockTracePlugin()
                hub.integrations.register(svc)
                hub.integrations.update_service("wiki_moegirl", config_updates={"enabled": True, "emit_ambient": True})
                ctx = IntegrationContext(scope_type="group", scope_key="group:g1", is_owner=False, sender_label="群友")
                ctx_txt, guide_txt, tr = await hub.integrations.build_prompt_context_with_trace(
                    ctx, "看这个 https://b23.tv/demo"
                )
                self.assertIn("晴 22°C 苏州", ctx_txt)
                self.assertIn("已预解析视频", ctx_txt)
                self.assertIn("优先返回可选字段调用对应插件", guide_txt)
                kinds = [item["kind"] for item in tr]
                self.assertEqual(kinds, ["ambient", "enriched"])
                self.assertEqual(tr[0]["short_name"], "萌娘百科")
                usage_mid = hub.integrations.get_service_summary("wiki_moegirl")["usage"]
                self.assertEqual(usage_mid["ambient_hits"], 1)
                self.assertEqual(usage_mid["enrich_hits"], 1)
                self.assertEqual(usage_mid["total_active"], 1)

                # 3) chat_turn 触发带配图的 lookup_wiki 动作
                hub.integrations.update_service("wiki_moegirl", config_updates={"emit_ambient": False})
                hub.backend = _FakeTraceBackend([
                    {"service": "wiki_moegirl", "action": "lookup_wiki", "params": {"query": "Claude娘"}},
                    None,
                ])
                r1 = await hub.chat_turn(
                    channel="sandbox",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u2",
                    sender_label="群友",
                    is_owner=False,
                    text="Claude娘是谁",
                    allow_memory=False,
                    persist_turns=False,
                )
                self.assertEqual(len(r1["integrations_trace"]), 1)
                t_act = r1["integrations_trace"][0]
                self.assertEqual(t_act["kind"], "action")
                self.assertEqual(t_act["short_name"], "萌娘百科")
                self.assertEqual(t_act["label"], "查词条")
                self.assertTrue(t_act["ok"])
                self.assertTrue(t_act["has_media"])
                self.assertIn("Claude娘", t_act["detail"])
                snap1 = hub.get_status_snapshot()
                self.assertEqual(snap1["integrations_installed"], 1)
                self.assertEqual(snap1["integrations_enabled"], 1)
                self.assertEqual(snap1["recent_metrics"][0]["integrations_trace"][0]["label"], "查词条")

                # 4) 权限拒绝（群友调用 owner_only）也被准确记录为 ok=False
                hub.backend = _FakeTraceBackend([
                    {"service": "wiki_moegirl", "action": "like_video", "params": {"bvid": "BV1Test"}},
                ])
                r2 = await hub.chat_turn(
                    channel="qq_group",
                    scope_key="group:g1",
                    scope_type="group",
                    scope_name="测试群",
                    sender_id="u2",
                    sender_label="群友",
                    is_owner=False,
                    text="点赞这个视频",
                    allow_memory=False,
                    persist_turns=False,
                )
                t_deny = r2["integrations_trace"][0]
                self.assertEqual(t_deny["kind"], "action")
                self.assertFalse(t_deny["ok"])
                self.assertEqual(t_deny["error"], "owner_only")
                self.assertEqual(t_deny["label"], "点赞")

                usage_end = hub.integrations.get_service_summary("wiki_moegirl")["usage"]
                self.assertEqual(usage_end["action_calls"], 2)
                self.assertEqual(usage_end["total_active"], 3)
                self.assertFalse(usage_end["last_used_ok"])

        asyncio.run(_run())

    def test_owner_cognition_maps_privacy_weather_sync_and_impression(self) -> None:
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.backends.base import LLMBackend
        from dafeiyu_lite.cognition import gcj02_to_wgs84, wgs84_to_gcj02
        from dafeiyu_lite.webui import WebUIServer

        # 1) 验证 GCJ-02 ⇄ WGS-84 纯 Python 坐标互转精度（< 1e-4 度）
        orig_lat, orig_lon = 31.7736, 119.9540
        glat, glon = wgs84_to_gcj02(orig_lat, orig_lon)
        self.assertNotEqual((glat, glon), (orig_lat, orig_lon))
        back_lat, back_lon = gcj02_to_wgs84(glat, glon)
        self.assertAlmostEqual(back_lat, orig_lat, places=4)
        self.assertAlmostEqual(back_lon, orig_lon, places=4)

        # 本地 Mock 高德 + Google Maps 服务
        async def _amap_geo(request: web.Request) -> web.Response:
            addr = request.query.get("address", "")
            return web.json_response(
                {
                    "status": "1",
                    "info": "OK",
                    "geocodes": [
                        {
                            "formatted_address": f"江苏省常州市天宁区{addr}" if "天宁" not in addr else addr,
                            "province": "江苏省",
                            "city": "常州市",
                            "district": "天宁区",
                            "location": "119.974200,31.781100",
                        }
                    ],
                }
            )

        async def _amap_around(_request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "status": "1",
                    "info": "OK",
                    "pois": [
                        {
                            "name": "霸王茶姬(南大街店)",
                            "distance": "320",
                            "address": "延陵西路88号",
                            "type": "餐饮服务;冷饮店;奶茶店",
                            "biz_ext": {"rating": "4.8", "cost": "22"},
                        }
                    ],
                }
            )

        async def _amap_driving(_request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "status": "1",
                    "info": "OK",
                    "route": {"paths": [{"distance": "4800", "duration": "720"}]},
                }
            )

        google_geo_calls: list[dict[str, str]] = []

        async def _google_geo(request: web.Request) -> web.Response:
            google_geo_calls.append(dict(request.query))
            return web.json_response(
                {
                    "status": "OK",
                    "results": [
                        {
                            "formatted_address": "Tokyo Tower, Minato City, Tokyo, Japan",
                            "geometry": {"location": {"lat": 35.65858, "lng": 139.74543}},
                            "address_components": [
                                {"long_name": "Japan", "types": ["country"]},
                                {"long_name": "Tokyo", "types": ["administrative_area_level_1"]},
                            ],
                        }
                    ],
                }
            )

        mock_maps = web.Application()
        mock_maps.router.add_get("/v3/geocode/geo", _amap_geo)
        mock_maps.router.add_get("/v3/place/around", _amap_around)
        mock_maps.router.add_get("/v3/direction/driving", _amap_driving)
        mock_maps.router.add_get("/maps/api/geocode/json", _google_geo)

        class _FakeCogBackend(LLMBackend):
            backend_name = "agy_acp"

            def __init__(self, op_seq: list[dict | None] | None = None) -> None:
                self.op_seq = list(op_seq or [])
                self.seen_prompts: list[str] = []
                self.quota_guard = QuotaGuard(ttl_sec=300, min_five_hour_pct=10.0, min_weekly_pct=10.0)
                self.model_catalog = {"gemini-4-carbon-low": "Gemini 4 Carbon (Low)"}
                self.snap = QuotaSnapshot(
                    five_hour_remaining_pct=90.0,
                    weekly_remaining_pct=90.0,
                    checked_at=0.0,
                    active_pool="gemini",
                    pools=(QuotaPool("gemini", "Gemini 模型池", 90.0, 90.0),),
                )

            async def start(self) -> None:
                return None

            async def close(self) -> None:
                return None

            async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
                return True, self.snap

            async def reset_scope(self, scope_key: str) -> None:
                return None

            async def generate(self, req: ReplyRequest) -> ReplyResult:
                self.seen_prompts.append(req.prompt_text)
                op = self.op_seq.pop(0) if self.op_seq else None
                return ReplyResult(
                    reply="周边查好啦！",
                    sticker="",
                    memory_op={"action": "none", "target_id": None, "content": ""},
                    latency_ms=42.0,
                    backend_name="agy_acp",
                    model_name="gemini-4-carbon-low",
                    raw_text="{}",
                    integration_op=op,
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
                return (
                    json.dumps(
                        {
                            "bond_title": "深夜频道头号搭档",
                            "mood": "开心贴贴中",
                            "mood_note": "刚给老大记完常州小手账，心情满分！",
                            "summary": "老大平时上夜班还爱折腾本地 AI，虽然嘴硬但超靠谱的~",
                            "tags": ["常州夜猫子", "本地AI玩家", "好相处", "投喂官"],
                        },
                        ensure_ascii=False,
                    ),
                    "gemini-4-carbon-low",
                    35.0,
                    {},
                )

        async def _run() -> None:
            async with TestServer(mock_maps) as m_srv:
                origin = str(m_srv.make_url("/")).rstrip("/")
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    cfg = AppConfig(
                        agy_model="gemini-4-carbon-low",
                        runtime_dir=root / "runtime",
                        db_path=root / "runtime" / "cog.sqlite3",
                        persona_path=root / "persona.md",
                        persona_backup_dir=root / "runtime" / "backups",
                        settings_path=root / "runtime" / "settings.json",
                        stickers_dir=root / "stickers",
                        agy_sandbox_dir=root / "runtime" / "agy",
                        codex_sandbox_dir=root / "runtime" / "codex",
                        post_review_mode="off",
                        decision_enabled=False,
                        web_search_enabled=False,
                    )
                    shutil.copy2(AppConfig().persona_path, cfg.persona_path)
                    hub = RuntimeHub(cfg, load_persisted=False)
                    hub.cognition.maps.amap_base_url = origin
                    hub.cognition.maps.google_base_url = origin
                    fake_be = _FakeCogBackend()
                    hub.backend = fake_be

                    # 写入真实记忆与对话轮次，确保 _collect_impression_sources() 在非空作用域下全路径覆盖
                    hub.store.add_memory("private:owner_1", "佐言上夜班、白天休息", source="manual", tier=1, pinned=True)
                    hub.store.append_turn("private:owner_1", role="user", sender_id="owner_1", sender_label="佐言", content="今天降温了")

                    # 安装天气拓展以验证单一位置数据源联动
                    await hub.integrations.install_catalog_plugin("weather")

                    ui = WebUIServer(hub)
                    async with TestClient(TestServer(ui.app)) as client:
                        # 强化主动关怀现默认开启（不计为偏离默认）；关闭后则回到空增量提示词
                        self.assertIn("主动关怀", hub.cognition.build_prompt_note(scope_type="private", is_owner=True))
                        self.assertIn("主动关怀", hub.cognition.build_prompt_note(scope_type="group", is_owner=False))
                        self.assertEqual(hub.cognition.count_active_tuning_overrides(), 0)

                        r_init = await client.get("/api/cognition")
                        self.assertEqual(r_init.status, 200)
                        d_init = await r_init.json()
                        self.assertGreaterEqual(d_init["memory_stats"]["total_sampled"], 1)
                        self.assertGreaterEqual(d_init["memory_stats"]["recent_turns"], 1)
                        self.assertEqual(d_init["tuning_overrides_count"], 0)
                        self.assertIn("此刻生活", d_init["prompt_preview_private"])
                        self.assertIn("life", d_init)
                        # 生活引擎默认常开且不可关闭（即使传 enabled=False 仍保持开启）
                        hub.life.update_settings({"enabled": False})
                        self.assertTrue(hub.life.is_enabled())
                        self.assertIn("此刻生活", hub.get_cognition_snapshot()["prompt_preview_private"])
                        # 保存双渠道地图 Key（脱敏校验）
                        r_k = await client.post(
                            "/api/cognition/map-keys",
                            json={"amap_api_key": "amap_secret_123456", "google_maps_api_key": "gmaps_secret_987654", "provider": "auto"},
                        )
                        self.assertEqual(r_k.status, 200)
                        d_k = await r_k.json()
                        self.assertNotIn("amap_secret_123456", json.dumps(d_k))
                        self.assertTrue(d_k["snapshot"]["map_secrets"]["amap"]["configured"])
                        self.assertTrue(d_k["snapshot"]["map_secrets"]["google"]["configured"])

                        # 双渠道连通测试
                        r_ta = await client.post("/api/cognition/map-keys/test", json={"provider": "amap"})
                        self.assertTrue((await r_ta.json())["ok"])
                        r_tg = await client.post("/api/cognition/map-keys/test", json={"provider": "google"})
                        self.assertTrue((await r_tg.json())["ok"])

                        # 保存主人档案、详细住址与性格调教，自动同步时空与天气拓展
                        r_p = await client.post(
                            "/api/cognition/profile",
                            json={
                                "sync_weather": True,
                                "owner": {
                                    "nickname": "佐言",
                                    "call_me": "老大",
                                    "region_value": "CN|江苏省|常州市|天宁区",
                                    "detail_address": "和平北路秘密小区88栋808室",
                                    "timezone": "Asia/Shanghai",
                                    "group_location_visibility": "city",
                                },
                                "bot": {
                                    "location_label": "美国俄勒冈州 The Dalles",
                                    "timezone": "America/Los_Angeles",
                                    "bot_weather_enabled": True,
                                },
                                "tuning": {
                                    "clinginess": 4,
                                    "teasing": 4,
                                    "warmth": 5,
                                    "reply_length": "balanced",
                                    "sleep_reminder_policy": "never",
                                },
                            },
                        )
                        self.assertEqual(r_p.status, 200)
                        self.assertEqual(hub.config.user_location_label, "江苏省·常州市·天宁区")
                        self.assertNotIn("808室", hub.config.user_location_label)
                        self.assertEqual(hub.integrations.get_config("weather")["city"], "__sync_spacetime__")

                        # 验证简短镇名 + 四级地区值走 Google 渠道时自动拼接省市区前缀与国家硬限定（防止跨国漂移）
                        google_geo_calls.clear()
                        r_geo_short = await client.post(
                            "/api/cognition/geocode",
                            json={
                                "address": "南渡",
                                "region_value": "CN|江苏省|常州市|溧阳市",
                                "provider": "google",
                                "sync_weather": True,
                            },
                        )
                        self.assertEqual(r_geo_short.status, 200)
                        d_geo_short = await r_geo_short.json()
                        self.assertTrue(d_geo_short["ok"])
                        self.assertEqual(len(google_geo_calls), 1)
                        self.assertEqual(google_geo_calls[0].get("address"), "江苏省常州市溧阳市南渡")
                        self.assertEqual(google_geo_calls[0].get("components"), "country:CN")
                        self.assertEqual(google_geo_calls[0].get("region"), "cn")
                        self.assertEqual(
                            d_geo_short["snapshot"]["profile"]["owner"]["region_value"],
                            "CN|江苏省|常州市|溧阳市",
                        )

                        # 一键地理编码解析精确坐标（自动转为 WGS84 同步给天气）
                        r_geo = await client.post(
                            "/api/cognition/geocode",
                            json={
                                "address": "江苏省常州市天宁区和平北路秘密小区88栋808室",
                                "region_value": "CN|江苏省|常州市|天宁区",
                                "sync_weather": True,
                            },
                        )
                        self.assertEqual(r_geo.status, 200)
                        d_geo = await r_geo.json()
                        self.assertTrue(d_geo["ok"])
                        self.assertTrue(d_geo["snapshot"]["maps_ready"])
                        self.assertIsNotNone(hub.cognition.get_user_coords_for_weather())

                        # 测试查周边接口
                        r_nb = await client.post("/api/cognition/nearby-test", json={"keyword": "奶茶", "radius_m": 1500})
                        d_nb = await r_nb.json()
                        self.assertTrue(d_nb["ok"])
                        self.assertIn("霸王茶姬", d_nb["summary"])

                        # 一键生成手账印象
                        r_imp = await client.post("/api/cognition/impression/refresh")
                        d_imp = await r_imp.json()
                        self.assertTrue(d_imp["ok"])
                        self.assertEqual(d_imp["snapshot"]["profile"]["impression"]["bond_title"], "深夜频道头号搭档")
                        self.assertEqual(d_imp["status"]["cognition_mood"], "开心贴贴中")

                        # 区域级联数据端点可用
                        r_reg = await client.get("/api/cognition/regions")
                        self.assertEqual(r_reg.status, 200)
                        self.assertIn("cn_pca", await r_reg.json())

                    # 2) 严格隐私边界验证：群聊绝不注入详细住址与 owner_maps，私聊主人正常调用
                    fake_be.seen_prompts.clear()
                    fake_be.op_seq = [
                        {"service": "owner_maps", "action": "search_nearby", "params": {"keyword": "奶茶"}},
                    ]
                    r_grp = await hub.chat_turn(
                        channel="qq_group",
                        scope_key="group:g_priv_check",
                        scope_type="group",
                        scope_name="测试群",
                        sender_id="u_other",
                        sender_label="群友",
                        is_owner=False,
                        text="附近有啥奶茶",
                        allow_memory=False,
                        persist_turns=False,
                    )
                    self.assertNotIn("808室", fake_be.seen_prompts[0])
                    self.assertNotIn("owner_maps", fake_be.seen_prompts[0])
                    # 即使模型强行输出 owner_maps 动作，群聊也会硬拒绝
                    self.assertFalse(r_grp["integration_action"]["ok"])
                    self.assertEqual(r_grp["integration_action"]["error"], "owner_private_only")

                    # 私聊主人：注入详细住址 + owner_maps 正常查到奶茶并写入 integrations_trace
                    fake_be.seen_prompts.clear()
                    fake_be.op_seq = [
                        {"service": "owner_maps", "action": "search_nearby", "params": {"keyword": "奶茶"}},
                        None,
                    ]
                    r_priv = await hub.chat_turn(
                        channel="qq_private",
                        scope_key="private:owner_1",
                        scope_type="private",
                        scope_name="主人私聊",
                        sender_id="owner_1",
                        sender_label="佐言",
                        is_owner=True,
                        text="附近有啥好喝的奶茶",
                        allow_memory=False,
                        persist_turns=False,
                    )
                    self.assertIn("808室", fake_be.seen_prompts[0])
                    self.assertIn("owner_maps", fake_be.seen_prompts[0])
                    self.assertIn("绝不主动催主人去睡觉", fake_be.seen_prompts[0])
                    # 手账印象默认仅页面展示，不重复回灌 Prompt
                    self.assertNotIn("虽然嘴硬但超靠谱的", fake_be.seen_prompts[0])
                    self.assertTrue(r_priv["integration_action"]["ok"])
                    self.assertIn("霸王茶姬", r_priv["integration_action"]["summary"])
                    map_trace = [t for t in r_priv["integrations_trace"] if t.get("service") == "owner_maps"]
                    self.assertEqual(len(map_trace), 1)
                    self.assertEqual(map_trace[0]["short_name"], "地图")
                    self.assertEqual(map_trace[0]["label"], "查周边")

        asyncio.run(_run())

    def test_steam_extension_store_lookup_vanity_ambient_and_achievements(self) -> None:
        import base64
        import hashlib
        import json as _json
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from dafeiyu_lite.config import PACKAGE_ROOT
        from dafeiyu_lite.integrations import IntegrationContext, IntegrationManager

        ext_dir = PACKAGE_ROOT / "extensions"
        catalog = _json.loads((ext_dir / "catalog.json").read_text(encoding="utf-8"))
        plugin_ids = [p["plugin_id"] for p in catalog["plugins"]]
        # 已移除 3 个不再需要的占位拓展
        for removed_id in ("netease_music", "bangumi", "ticktick"):
            self.assertNotIn(removed_id, plugin_ids)

        steam_entry = next((p for p in catalog["plugins"] if p["plugin_id"] == "steam"), None)
        self.assertIsNotNone(steam_entry)
        self.assertEqual(steam_entry["status"], "available")
        self.assertEqual(steam_entry["version"], "1.0.2")
        for f in steam_entry["files"]:
            raw = (ext_dir / "steam" / f["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), f["sha256"])
            self.assertEqual(len(raw), f["size"])

        # 构造最小合法 PNG 封面字节
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
        )
        fake_sid64 = "76561198000000001"
        seen_api_keys: list[str] = []

        async def _mock_storesearch(request: web.Request) -> web.Response:
            term = request.query.get("term", "")
            if "不存在" in term:
                return web.json_response({"total": 0, "items": []})
            return web.json_response({
                "total": 1,
                "items": [{
                    "id": 2358720,
                    "name": "黑神话：悟空",
                    "price": {"currency": "CNY", "initial": 26800, "final": 18760},
                    "tiny_image": str(request.url.origin()) + "/cover/2358720.png",
                }],
            })

        async def _mock_appdetails(request: web.Request) -> web.Response:
            appid = request.query.get("appids", "2358720")
            return web.json_response({
                appid: {
                    "success": True,
                    "data": {
                        "type": "game",
                        "name": "黑神话：悟空",
                        "steam_appid": int(appid),
                        "is_free": False,
                        "price_overview": {
                            "currency": "CNY",
                            "initial": 26800,
                            "final": 18760,
                            "discount_percent": 30,
                            "initial_formatted": "¥268.00",
                            "final_formatted": "¥187.60",
                        },
                        "genres": [{"description": "动作"}, {"description": "角色扮演"}],
                        "release_date": {"coming_soon": False, "date": "2024 年 8 月 20 日"},
                        "metacritic": {"score": 81},
                        "recommendations": {"total": 750000},
                        "short_description": "<p>一款以中国神话为背景的动作角色扮演游戏。</p>",
                        "developers": ["Game Science"],
                        "header_image": str(request.url.origin()) + "/cover/2358720.png",
                    },
                }
            })

        async def _mock_cover(_request: web.Request) -> web.Response:
            return web.Response(body=tiny_png, content_type="image/png")

        async def _mock_server_info(_request: web.Request) -> web.Response:
            return web.json_response({"servertime": 1798197798})

        async def _mock_player_count(_request: web.Request) -> web.Response:
            return web.json_response({"response": {"player_count": 14407, "result": 1}})

        async def _mock_vanity(request: web.Request) -> web.Response:
            seen_api_keys.append(request.query.get("key", ""))
            if request.query.get("vanityurl") == "zuoyan_test":
                return web.json_response({"response": {"steamid": fake_sid64, "success": 1}})
            return web.json_response({"response": {"success": 42, "message": "No match"}})

        async def _mock_summaries(request: web.Request) -> web.Response:
            seen_api_keys.append(request.query.get("key", ""))
            return web.json_response({
                "response": {
                    "players": [{
                        "steamid": fake_sid64,
                        "personaname": "佐言",
                        "personastate": 1,
                        "gameextrainfo": "黑神话：悟空",
                        "gameid": "2358720",
                    }]
                }
            })

        async def _mock_recent(request: web.Request) -> web.Response:
            seen_api_keys.append(request.query.get("key", ""))
            return web.json_response({
                "response": {
                    "total_count": 2,
                    "games": [
                        {"appid": 2358720, "name": "黑神话：悟空", "playtime_2weeks": 360, "playtime_forever": 2400},
                        {"appid": 1245620, "name": "艾尔登法环", "playtime_2weeks": 120, "playtime_forever": 6000},
                    ],
                }
            })

        async def _mock_owned(request: web.Request) -> web.Response:
            seen_api_keys.append(request.query.get("key", ""))
            return web.json_response({
                "response": {
                    "game_count": 2,
                    "games": [
                        {"appid": 2358720, "name": "黑神话：悟空", "playtime_forever": 2400},
                        {"appid": 1245620, "name": "艾尔登法环", "playtime_forever": 6000},
                    ],
                }
            })

        async def _mock_achievements(request: web.Request) -> web.Response:
            seen_api_keys.append(request.query.get("key", ""))
            return web.json_response({
                "playerstats": {
                    "success": True,
                    "gameName": "黑神话：悟空",
                    "achievements": [
                        {"apiname": "a1", "name": "初出茅庐", "achieved": 1, "unlocktime": 100},
                        {"apiname": "a2", "name": "齐天大圣", "achieved": 1, "unlocktime": 200},
                        {"apiname": "a3", "name": "未竟之路", "achieved": 0, "unlocktime": 0},
                    ],
                }
            })

        mock_app = web.Application()
        mock_app.router.add_get("/api/storesearch/", _mock_storesearch)
        mock_app.router.add_get("/api/appdetails", _mock_appdetails)
        mock_app.router.add_get("/cover/{name}", _mock_cover)
        mock_app.router.add_get("/ISteamWebAPIUtil/GetServerInfo/v1/", _mock_server_info)
        mock_app.router.add_get("/ISteamUserStats/GetNumberOfCurrentPlayers/v1/", _mock_player_count)
        mock_app.router.add_get("/ISteamUser/ResolveVanityURL/v1/", _mock_vanity)
        mock_app.router.add_get("/ISteamUser/GetPlayerSummaries/v2/", _mock_summaries)
        mock_app.router.add_get("/IPlayerService/GetRecentlyPlayedGames/v1/", _mock_recent)
        mock_app.router.add_get("/IPlayerService/GetOwnedGames/v1/", _mock_owned)
        mock_app.router.add_get("/ISteamUserStats/GetPlayerAchievements/v1/", _mock_achievements)

        async def _run() -> None:
            async with TestServer(mock_app) as mock_srv:
                origin = str(mock_srv.make_url("")).rstrip("/")
                with tempfile.TemporaryDirectory() as tmp:
                    rt = Path(tmp) / "rt"
                    mgr = IntegrationManager(
                        rt / "integrations.json",
                        rt / "integration_secrets.json",
                        plugins_dir=rt / "plugins",
                        extensions_local_dir=ext_dir,
                    )
                    installed = await mgr.install_catalog_plugin("steam")
                    self.assertTrue(installed["item"]["enabled"])  # 全新安装默认自动开启

                    svc = mgr._services["steam"]
                    svc._api_base = origin
                    svc._store_base = origin
                    svc._allow_local_urls = True

                    owner_priv = IntegrationContext(scope_type="private", scope_key="private:o", is_owner=True)
                    group_mem = IntegrationContext(scope_type="group", scope_key="group:g", is_owner=False)

                    # 1) 免 Key 场景：链接自动预解析、搜游戏、查详情带封面、连通性测试
                    enriched_ctx, actions_guide, trace = await mgr.build_prompt_context_with_trace(
                        group_mem,
                        "快看这个 https://store.steampowered.com/app/2358720/Black_Myth_Wukong/ 打折啦",
                    )
                    self.assertIn("黑神话：悟空", enriched_ctx)
                    self.assertIn("¥187.60", enriched_ctx)
                    self.assertIn("-30%", enriched_ctx)
                    self.assertIn("1.4万", enriched_ctx)
                    self.assertIn("search_game", actions_guide)
                    self.assertTrue(any(t["service"] == "steam" and t["short_name"] == "Steam" for t in trace))

                    res_search = await mgr.execute_op(
                        {"service": "steam", "action": "search_game", "params": {"query": "黑神话"}},
                        group_mem,
                    )
                    self.assertTrue(res_search.ok)
                    self.assertIn("2358720", res_search.summary)
                    self.assertIn("¥187.6", res_search.summary)

                    res_game = await mgr.execute_op(
                        {"service": "steam", "action": "get_game", "params": {"query": "黑神话", "with_cover": True}},
                        group_mem,
                    )
                    self.assertTrue(res_game.ok)
                    self.assertEqual(res_game.media_bytes, tiny_png)
                    self.assertEqual(res_game.media_mime, "image/png")
                    self.assertIn("81", res_game.summary)

                    t_nokey = await mgr.test_service("steam")
                    self.assertTrue(t_nokey["ok"])
                    self.assertIn("未配 Key/SteamID", t_nokey["detail"])

                    # 校验完整分步接入向导菜单协议
                    steam_summary = mgr.get_service_summary("steam")
                    guide = steam_summary.get("setup_guide")
                    self.assertIsInstance(guide, dict)
                    self.assertEqual(len(guide.get("modes") or []), 2)
                    self.assertGreaterEqual(len(guide.get("quick_links") or []), 4)
                    for lk in guide.get("quick_links") or []:
                        self.assertTrue(lk["url"].startswith("https://"))
                    self.assertEqual(len(guide.get("steps") or []), 4)
                    self.assertEqual(guide["steps"][0]["link_url"], "https://steamcommunity.com/dev/apikey")
                    self.assertEqual(guide["steps"][0]["copy_text"], "localhost")
                    self.assertGreaterEqual(len(guide.get("faq") or []), 3)
                    self.assertGreaterEqual(len(guide.get("examples") or []), 3)

                    # 兼容从 Steam 账户明细直接粘贴带前缀的 "Steam ID: ..."
                    mgr.update_service(
                        "steam",
                        config_updates={"steam_id": f"Steam ID: {fake_sid64}"},
                        secret_updates={"api_key": "STEAM_TEST_KEY_123"},
                    )
                    r_prefixed = await mgr.execute_op({"service": "steam", "action": "get_status", "params": {}}, owner_priv)
                    self.assertTrue(r_prefixed.ok)
                    self.assertIn("正在玩《黑神话：悟空》", r_prefixed.summary)

                    # 2) 配置 API Key + 自定义主页链接
                    mgr.update_service(
                        "steam",
                        config_updates={"steam_id": "https://steamcommunity.com/id/zuoyan_test/"},
                        secret_updates={"api_key": "STEAM_TEST_KEY_123"},
                    )
                    refreshed = await mgr.refresh_ambient_caches()
                    self.assertIn("steam", refreshed)
                    self.assertIn("此刻正在玩《黑神话：悟空》", refreshed["steam"])
                    self.assertIn("6.0 小时", refreshed["steam"])
                    self.assertIn("STEAM_TEST_KEY_123", seen_api_keys)

                    # 群聊默认隔离个人状态与隐私动作
                    grp_ctx, grp_actions, _ = await mgr.build_prompt_context_with_trace(group_mem, "你好")
                    self.assertNotIn("此刻正在玩", grp_ctx)
                    self.assertNotIn("get_status", grp_actions)
                    res_grp_deny = await mgr.execute_op(
                        {"service": "steam", "action": "get_status", "params": {}},
                        group_mem,
                    )
                    self.assertFalse(res_grp_deny.ok)
                    self.assertEqual(res_grp_deny.error, "scope_forbidden")

                    # 主人私聊正常读取在玩、近两周、游戏库与成就进度
                    priv_ctx, priv_actions, _ = await mgr.build_prompt_context_with_trace(owner_priv, "你好")
                    self.assertIn("此刻正在玩《黑神话：悟空》", priv_ctx)
                    self.assertIn("get_achievements", priv_actions)

                    r_st = await mgr.execute_op({"service": "steam", "action": "get_status", "params": {}}, owner_priv)
                    self.assertTrue(r_st.ok)
                    self.assertIn("正在玩《黑神话：悟空》", r_st.summary)

                    r_rec = await mgr.execute_op({"service": "steam", "action": "get_recent_games", "params": {}}, owner_priv)
                    self.assertTrue(r_rec.ok)
                    self.assertIn("艾尔登法环", r_rec.summary)

                    r_lib = await mgr.execute_op(
                        {"service": "steam", "action": "get_library", "params": {"query": "法环"}},
                        owner_priv,
                    )
                    self.assertTrue(r_lib.ok)
                    self.assertIn("100.0 小时", r_lib.summary)

                    r_ach = await mgr.execute_op(
                        {"service": "steam", "action": "get_achievements", "params": {"query": "黑神话"}},
                        owner_priv,
                    )
                    self.assertTrue(r_ach.ok)
                    self.assertIn("2/3", r_ach.summary)
                    self.assertIn("66.7%", r_ach.summary)
                    self.assertIn("齐天大圣", r_ach.summary)

                    # 放行群聊后，群聊也可读取个人游戏状态
                    mgr.update_service("steam", config_updates={"allow_in_group": True})
                    r_grp_ok = await mgr.execute_op({"service": "steam", "action": "get_status", "params": {}}, group_mem)
                    self.assertTrue(r_grp_ok.ok)

                    t_ok = await mgr.test_service("steam")
                    self.assertTrue(t_ok["ok"])
                    self.assertIn("佐言", t_ok["detail"])
                    self.assertIn("正在玩《黑神话：悟空》", t_ok["detail"])

        asyncio.run(_run())


    def test_sanitize_qq_plain_text_markdown_stripping(self) -> None:
        from dafeiyu_lite.bot import prepare_qq_bubbles
        from dafeiyu_lite.persona import build_delta_turn_prompt, sanitize_qq_plain_text as san

        # 加粗 / 斜体：保留内部文字，兼容中英文与标点
        self.assertEqual(san("这是**加粗文字**哦！"), "这是加粗文字哦！")
        self.assertEqual(san("这是*斜体*哦"), "这是斜体哦")
        self.assertEqual(san("**Hello World**，*nice*."), "Hello World，nice.")
        self.assertEqual(san("__粗体__ 和 ~~删除~~"), "粗体 和 删除")
        self.assertEqual(san("**第一段\n\n第二段**"), "第一段\n\n第二段")
        # 行首星号列表、标题、反引号、代码块
        self.assertEqual(san("* 苹果\n* 香蕉"), "苹果\n香蕉")
        self.assertEqual(san("## 小标题\n正文"), "小标题\n正文")
        self.assertEqual(san("用 `ls -la` 看看"), "用 ls -la 看看")
        self.assertEqual(san("```python\nprint(1)\n```"), "print(1)")
        self.assertEqual(san("这是**被截断的加粗"), "这是被截断的加粗")
        # 不误伤：数学乘号、颜文字、感叹号、井号标签
        self.assertEqual(san("2*3*4=24"), "2*3*4=24")
        self.assertEqual(san("5 * 3 * 2 = 30"), "5 * 3 * 2 = 30")
        self.assertEqual(san("好开心(*^▽^*)！！"), "好开心(*^▽^*)！！")
        self.assertEqual(san("*^_^* 好的 *^_^*"), "*^_^* 好的 *^_^*")
        self.assertEqual(san("#1 名场面！"), "#1 名场面！")
        self.assertEqual(san("太棒了！真的！"), "太棒了！真的！")
        once = san("**粗** 和 *斜* 和 `码`")
        self.assertEqual(san(once), once)

        # 模型输出解析：数组气泡与旧版字符串均被清洗，纯 Markdown 空气泡被丢弃
        raw = json.dumps(
            {"reply": ["**重点**：", "* 第一\n* 第二 `code`", "```\n```"], "sticker": "", "memory_op": {}},
            ensure_ascii=False,
        )
        reply, _, _ = parse_model_output(raw, valid_stickers=(), allow_memory=False)
        self.assertEqual(reply, "重点：\n第一\n第二 code")
        raw_str = json.dumps({"reply": "## 标题\n**正文**", "sticker": "", "memory_op": {}}, ensure_ascii=False)
        reply2, _, _ = parse_model_output(raw_str, valid_stickers=(), allow_memory=False)
        self.assertEqual(reply2, "标题\n正文")

        # 发送前最后一道出口（prepare_qq_bubbles）同样清洗，且超长气泡拆分后不含 Markdown
        chunks = prepare_qq_bubbles(["**哈哈**真的假的", "* 一条\n* 两条"], scope_type="private")
        self.assertEqual(chunks, ["哈哈真的假的", "一条\n两条"])
        long_text = "**" + "很长的一段话。" * 400 + "**"
        for piece in prepare_qq_bubbles([long_text], scope_type="group"):
            self.assertNotIn("**", piece)

        # 提示词（完整版与增量版）均包含纯文本约束
        cfg = AppConfig()
        bundle = build_turn_prompt(
            persona_text=load_persona_text(cfg.persona_path),
            schema=load_reply_schema(cfg.schema_path),
            scope_type="group",
            scope_name="测试群",
            sender_label="测试用户",
            is_owner=True,
            current_text="你好",
            recent_turns=[],
            recalled_memories=[],
            quoted_ref=None,
            quoted_raw_text="",
            image_status="none",
            available_stickers=(),
            allow_memory_write=False,
        )
        self.assertIn("不支持任何 Markdown 渲染", bundle.prompt_text)
        delta = build_delta_turn_prompt(
            schema=load_reply_schema(cfg.schema_path),
            scope_type="group",
            sender_label="测试用户",
            is_owner=True,
            current_text="你好",
        )
        self.assertIn("不支持 Markdown", delta.prompt_text)

    def test_image_limit_ten_and_partial_download_failure(self) -> None:
        from unittest.mock import patch
        from dafeiyu_lite import qq_media

        self.assertEqual(qq_media.MAX_IMAGES, 10)

        # 1) 直接附图超过 10 张：去重后截断为 10 张
        direct = [{"url": f"https://gchat.qpic.cn/img_{i}.png", "content_type": "image/png"} for i in range(13)]
        direct.append({"url": "https://gchat.qpic.cn/img_0.png", "content_type": "image/png"})
        urls, _, _, _ = qq_media.extract_media_and_ref({"attachments": direct})
        self.assertEqual(len(urls), 10)
        self.assertEqual(urls[0], "https://gchat.qpic.cn/img_0.png")
        self.assertEqual(urls[-1], "https://gchat.qpic.cn/img_9.png")

        # 2) 引用消息合并附图同样按 10 张截断
        quoted_urls, quoted, ref_id, _ = qq_media.extract_media_and_ref(
            {
                "attachments": direct[:6],
                "message_reference": {"message_id": "m1", "attachments": direct[6:13]},
            }
        )
        self.assertTrue(quoted)
        self.assertEqual(ref_id, "m1")
        self.assertEqual(len(quoted_urls), 10)

        # 3) download_images 传入 14 张 URL：仅尝试前 10 张，1 张抛异常、1 张返回 None，其余 8 张按顺序返回
        attempted: list[int] = []

        async def fake_download_image(session, token, url, directory, index):
            attempted.append(index)
            if index == 2:
                raise RuntimeError("boom")
            if index == 5:
                return None
            return directory / f"attachment-{index}.png"

        async def _run() -> list[Path]:
            with tempfile.TemporaryDirectory() as tmp:
                with patch.object(qq_media, "download_image", side_effect=fake_download_image):
                    cand = tuple(f"https://gchat.qpic.cn/dl_{i}.png" for i in range(14))
                    return await qq_media.download_images(None, cand, Path(tmp))

        paths = asyncio.run(_run())
        self.assertEqual(attempted, list(range(10)))
        self.assertEqual([p.name for p in paths], [f"attachment-{i}.png" for i in range(10) if i not in (2, 5)])

        # 4) link_pending_media 纯图聚合与图文合并上限均为 10 张且自动去重
        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "media_limit.sqlite3")
            batch1 = tuple(f"https://gchat.qpic.cn/b1_{i}.png" for i in range(6))
            batch2 = (batch1[0],) + tuple(f"https://gchat.qpic.cn/b2_{i}.png" for i in range(8))
            mode1, _, _ = store.link_pending_media("group:g1", "u1", text="", image_urls=batch1, now=1.0)
            self.assertEqual(mode1, "defer_image")
            mode2, _, _ = store.link_pending_media("group:g1", "u1", text="", image_urls=batch2[:2], now=2.0)
            self.assertEqual(mode2, "defer_image")
            mode3, merged, txt = store.link_pending_media("group:g1", "u1", text="帮我看下", image_urls=batch2[2:], now=3.0)
            self.assertEqual(mode3, "ready")
            self.assertEqual(txt, "帮我看下")
            self.assertEqual(len(merged), 10)
            self.assertEqual(len(set(merged)), 10)


if __name__ == "__main__":
    unittest.main()
