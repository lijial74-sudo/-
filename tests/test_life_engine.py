"""大肥鱼驻地生活时间轴、动态心境、性格微调融合、主动分享及动态主人/机房配置单元测试。"""

from __future__ import annotations

import asyncio
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.life_engine import DafeiyuLifeEngine
from dafeiyu_lite.persona import extract_mood_op
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer


class LifeEngineTests(unittest.TestCase):
    def test_oregon_schedule_decay_interactions_and_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = DafeiyuLifeEngine(Path(tmp) / "life.json")
            # 2026-12-26 22:00 UTC = 2026-12-26 14:00 PST (俄勒冈下午)
            t_afternoon = dt.datetime(2026, 12, 26, 22, 0, tzinfo=dt.timezone.utc)
            snap1 = eng.tick(
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                bot_weather="小雨 7℃",
                now_utc=t_afternoon,
            )
            self.assertEqual(snap1["day_key"], "2026-12-26")
            self.assertEqual(snap1["bot_clock_hm"], "14:00")
            self.assertEqual(snap1["current_slot"]["slot_id"], "afternoon")
            self.assertEqual(len(snap1["timeline"]), 8)
            self.assertTrue(any(it["phase"] == "now" for it in snap1["timeline"]))

            # 控制台互动：投喂大白饭 & 夸夸摸头
            eng._state["vitals"]["satiety"] = 28.0
            eng._state["vitals"]["mood"] = 60.0
            r_rice = eng.apply_interaction(
                "feed_rice",
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                now_utc=t_afternoon,
            )
            self.assertTrue(r_rice["ok"])
            self.assertGreater(r_rice["life"]["vitals"]["satiety"], 55)
            self.assertGreater(r_rice["life"]["vitals"]["mood"], 65)

            r_praise = eng.apply_interaction(
                "praise",
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                now_utc=t_afternoon,
            )
            self.assertTrue(r_praise["ok"])
            self.assertGreaterEqual(r_praise["life"]["vitals"]["mood"], 79)

            with self.assertRaises(ValueError):
                eng.apply_interaction("invalid_act", now_utc=t_afternoon)

            # 俄勒冈深夜睡眠时段（03:00 PST = 11:00 UTC）：精力回血并衍生为犯困/睡眠态
            t_sleep = dt.datetime(2026, 12, 27, 11, 0, tzinfo=dt.timezone.utc)
            eng._state["vitals"]["energy"] = 25.0
            snap_sleep = eng.tick(
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                bot_weather="晴朗 4℃",
                now_utc=t_sleep,
            )
            self.assertEqual(snap_sleep["day_key"], "2026-12-27")
            self.assertTrue(bool(snap_sleep["yesterday_summary"]))
            self.assertEqual(snap_sleep["mood_key"], "sleepy")
            self.assertGreater(snap_sleep["vitals"]["energy"], 25)

    def test_fusion_with_cognition_tuning_and_story_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = DafeiyuLifeEngine(Path(tmp) / "life.json")
            t_now = dt.datetime(2026, 12, 26, 22, 30, tzinfo=dt.timezone.utc)  # 14:30 PST
            snap = eng.tick(
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                bot_weather="晴朗 11℃",
                now_utc=t_now,
            )
            cur_story = snap["current_slot"]["story"]
            self.assertTrue(bool(cur_story))

            # off 模式：完全不注入
            note_off = eng.build_prompt_note(
                life_influence="off",
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                now_utc=t_now,
            )
            self.assertEqual(note_off, "")

            # gentle + 显式性格微调：明确给出融合准则与任务优先护栏
            note_gentle = eng.build_prompt_note(
                life_influence="gentle",
                tuning={"clinginess": 4, "teasing": 2, "warmth": 4},
                user_text="今天过得怎么样",
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                now_utc=t_now,
            )
            self.assertIn("俄勒冈", note_gentle)
            self.assertIn("性格增量微调", note_gentle)
            self.assertIn("绝不借口心情不好或犯困敷衍", note_gentle)
            self.assertIn(cur_story[:10], note_gentle)

            # 对话里已经分享过这条趣事后，自动标记 shared 防止反复复读同一条
            eng.on_chat_interaction(
                user_text="谢谢大肥鱼，你真可爱",
                assistant_reply=f"嘿嘿，{cur_story}",
                is_owner=True,
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                now_utc=t_now,
            )
            snap_after = eng.get_snapshot(
                bot_tz="America/Los_Angeles",
                bot_location="美国俄勒冈州 The Dalles",
                now_utc=t_now,
            )
            cur_item = next(it for it in snap_after["timeline"] if it["slot_id"] == snap["current_slot"]["slot_id"])
            self.assertTrue(cur_item["shared"])

    def test_proactive_gating_quiet_hours_and_webui_endpoints(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(
                    runtime_dir=rt,
                    db_path=rt / "life.sqlite3",
                    settings_path=rt / "settings.json",
                )
                hub = RuntimeHub(cfg, load_persisted=False)

                # 默认关闭主动搭话
                t_ok = dt.datetime(2026, 12, 26, 16, 0, tzinfo=dt.timezone.utc)  # 北京 00:00（不在 09~17 免打扰）, 俄勒冈 08:00 (morning_wake)
                self.assertIsNone(hub.life.check_proactive_candidate(now_utc=t_ok))

                # 开启主动搭话，免打扰 09~17（北京时间）
                hub.life.update_settings({
                    "proactive": {"enabled": True, "max_per_day": 1, "quiet_start_hour": 9, "quiet_end_hour": 17, "min_idle_hours": 4}
                })
                # 北京时间 12:00（04:00 UTC）处于免打扰时段 -> 拦截
                t_quiet = dt.datetime(2026, 12, 26, 4, 0, tzinfo=dt.timezone.utc)
                self.assertIsNone(hub.life.check_proactive_candidate(now_utc=t_quiet))

                # 北京时间 00:00（16:00 UTC）= 俄勒冈 08:00 (morning_wake) 且静默足够 -> 放行
                cand = hub.life.check_proactive_candidate(
                    bot_tz="America/Los_Angeles",
                    bot_location="美国俄勒冈州 The Dalles",
                    latest_owner_turn_ts=0.0,
                    now_utc=t_ok,
                )
                self.assertIsNotNone(cand)
                assert cand is not None
                self.assertEqual(cand["slot_id"], "morning_wake")

                # 记录发送成功后受每日上限 1 次拦截
                hub.life.record_proactive_result(
                    today_user=cand["today_user"],
                    slot_id=cand["slot_id"],
                    ok=True,
                    text="早安呀主人~",
                    now_utc=t_ok,
                )
                t_later = t_ok + dt.timedelta(hours=5)
                self.assertIsNone(hub.life.check_proactive_candidate(now_utc=t_later))

                # 测试 WebUI /api/life/* 与 /api/cognition 融合返回
                ui = WebUIServer(hub)
                async with TestClient(TestServer(ui.app)) as client:
                    r1 = await client.get("/api/life")
                    self.assertEqual(r1.status, 200)
                    d1 = await r1.json()
                    self.assertTrue(d1["ok"])
                    self.assertIn("timeline", d1["life"])

                    r2 = await client.post("/api/life/interact", json={"action": "feed_snack"})
                    self.assertEqual(r2.status, 200)
                    d2 = await r2.json()
                    self.assertTrue(d2["ok"])
                    self.assertIn("cognition", d2)

                    r3 = await client.post("/api/life/reroll", json={"use_llm": False})
                    self.assertEqual(r3.status, 404)

                    r4 = await client.post("/api/life/settings", json={"enabled": True, "proactive": {"enabled": False}})
                    self.assertEqual(r4.status, 200)
                    self.assertFalse((await r4.json())["life"]["proactive"]["enabled"])

                    # 更新性格微调中的 life_influence=vivid 并确认 /api/cognition 预览包含融合提示
                    r5 = await client.post("/api/cognition/profile", json={"tuning": {"life_influence": "vivid", "warmth": 4}})
                    self.assertEqual(r5.status, 200)
                    d5 = await r5.json()
                    self.assertEqual(d5["snapshot"]["profile"]["tuning"]["life_influence"], "vivid")
                    self.assertIn("动态心境", d5["snapshot"]["prompt_preview_private"])
                    self.assertIn("性格增量微调", d5["snapshot"]["prompt_preview_private"])

        asyncio.run(_run())

    def test_dynamic_owner_name_and_bot_location_switching(self) -> None:
        """验证主人昵称与机房驻地均不写死，支持任意切换且生活时间轴/天气坐标/提示词立即联动。"""
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                rt = Path(tmp) / "rt"
                cfg = AppConfig(
                    runtime_dir=rt,
                    db_path=rt / "dyn.sqlite3",
                    settings_path=rt / "settings.json",
                )
                hub = RuntimeHub(cfg, load_persisted=False)

                # 1) 全新部署默认不含任何写死的个人姓名或特定机房
                self.assertEqual(hub.get_owner_display_name(), "主人")
                self.assertEqual(hub.get_owner_private_label(), "主人")
                self.assertNotIn("俄勒冈", hub.cognition.get_bot_location_label())
                self.assertNotIn("佐言", hub.get_status_snapshot()["owner_name"])

                # 2) 动态切换为任意主人名 + 日本东京机房，验证生活时间轴/坐标/状态接口实时切换
                await hub.update_cognition_profile(
                    {
                        "owner": {"nickname": "阿明"},
                        "bot": {"location_label": "日本东京", "timezone": "Asia/Tokyo"},
                    },
                    sync_weather=False,
                )
                self.assertEqual(hub.get_owner_display_name(), "阿明")
                self.assertEqual(hub.get_owner_private_label(), "阿明（主人）")
                self.assertEqual(hub.get_status_snapshot()["owner_name"], "阿明")

                bot_coords = hub.cognition.get_bot_coords_for_weather()
                self.assertIsNotNone(bot_coords)
                assert bot_coords is not None
                self.assertAlmostEqual(bot_coords[0], 35.6762, places=2)

                t_utc = dt.datetime(2026, 12, 26, 5, 0, tzinfo=dt.timezone.utc)  # 东京 14:00
                snap_tokyo = hub.get_life_snapshot(now_utc=t_utc)
                self.assertEqual(snap_tokyo["bot_location"], "日本东京")
                self.assertEqual(snap_tokyo["bot_clock_hm"], "14:00")
                all_text_tokyo = " ".join(
                    f"{it['activity']} {it['story']}" for it in snap_tokyo["timeline"]
                ) + " " + snap_tokyo["dream_note"]
                self.assertNotIn("俄勒冈", all_text_tokyo)
                self.assertIn("日本东京", all_text_tokyo)

                # 3) 当天再次切换驻地到新加坡，时间轴立即重排且不残留东京文案
                await hub.update_cognition_profile(
                    {"bot": {"location_label": "新加坡", "timezone": "Asia/Singapore"}},
                    sync_weather=False,
                )
                snap_sg = hub.get_life_snapshot(now_utc=t_utc)
                self.assertEqual(snap_sg["bot_location"], "新加坡")
                self.assertEqual(snap_sg["bot_clock_hm"], "13:00")
                all_text_sg = " ".join(
                    f"{it['activity']} {it['story']}" for it in snap_sg["timeline"]
                ) + " " + snap_sg["dream_note"]
                self.assertNotIn("日本东京", all_text_sg)
                self.assertIn("新加坡", all_text_sg)

        asyncio.run(_run())

    def test_semantic_mood_op_empathy_clamping_and_history(self) -> None:
        """验证主模型语义 mood_op 解析钳位、暖心陪伴共情切换、防误判吐槽与心情变动手账。"""
        # 1) extract_mood_op 安全钳位极端值与过滤空对象
        self.assertIsNone(extract_mood_op('{"reply":["hi"],"sticker":"","memory_op":{"action":"none","target_id":null,"content":""}}'))
        clamped = extract_mood_op(
            '{"reply":["抱抱你"],"sticker":"","memory_op":{"action":"none","target_id":null,"content":""},'
            '"mood_op":{"mood":-99,"energy":99,"satiety":-99,"warmth":99,"empathy":"caring","reason":"主人加班好累，悄悄陪着你"}}'
        )
        self.assertIsNotNone(clamped)
        assert clamped is not None
        self.assertEqual(clamped["mood"], -12)
        self.assertEqual(clamped["energy"], 8)
        self.assertEqual(clamped["satiety"], -8)
        self.assertEqual(clamped["warmth"], 12)
        self.assertEqual(clamped["empathy"], "caring")

        with tempfile.TemporaryDirectory() as tmp:
            eng = DafeiyuLifeEngine(Path(tmp) / "life_mood.json")
            t0 = dt.datetime(2026, 12, 26, 6, 0, tzinfo=dt.timezone.utc)  # 14:00 Asia/Shanghai

            # 2) 主模型语义判定 empathy="caring" -> 切换为「暖心陪伴」且写入 AI 语境手账
            snap_care = eng.on_chat_interaction(
                user_text="今天电脑一直蓝屏烦死了，加班好累",
                assistant_reply="先歇口气别硬扛啦，本鱼陪你一块排查~",
                is_owner=True,
                mood_op={"mood": 0, "warmth": 8, "empathy": "caring", "reason": "主人电脑蓝屏加班很累，切到暖心陪伴"},
                now_utc=t0,
            )
            self.assertEqual(snap_care["mood_key"], "caring")
            self.assertEqual(snap_care["mood_label"], "暖心陪伴")
            self.assertTrue(len(snap_care["mood_history"]) >= 1)
            self.assertEqual(snap_care["mood_history"][0]["source"], "llm")
            self.assertEqual(snap_care["mood_history"][0]["empathy"], "caring")
            self.assertIn("暖心陪伴", snap_care["mood_history"][0]["reason"])

            # 3) 随后聊到开心事（mood +10）-> 自然退出暖心陪伴并转为开心冒泡
            t1 = t0 + dt.timedelta(minutes=5)
            snap_happy = eng.on_chat_interaction(
                user_text="搞定啦，多亏你思路太清晰了！",
                assistant_reply="好耶！我就说肯定能搞定嘛~",
                is_owner=True,
                mood_op={"mood": 12, "warmth": 6, "empathy": "none", "reason": "帮主人修好电脑被夸开心冒泡"},
                now_utc=t1,
            )
            self.assertEqual(snap_happy["mood_key"], "bubbly")
            self.assertEqual(snap_happy["mood_label"], "开心冒泡")
            self.assertEqual(snap_happy["mood_history"][0]["mood_delta"], 12)

            # 4) 无 mood_op 时兜底规则也能区分「吐槽烦死了」-> 暖心陪伴，而不是扣大肥鱼心情变成委屈
            t2 = t1 + dt.timedelta(minutes=5)
            mood_before = snap_happy["vitals"]["mood"]
            snap_rule = eng.on_chat_interaction(
                user_text="气死我了这破网络又断了烦死了",
                assistant_reply="别气别气，歇会儿喝口水~",
                is_owner=True,
                mood_op=None,
                now_utc=t2,
            )
            self.assertEqual(snap_rule["mood_key"], "caring")
            self.assertGreaterEqual(snap_rule["vitals"]["mood"], mood_before - 1)


if __name__ == "__main__":
    unittest.main()
