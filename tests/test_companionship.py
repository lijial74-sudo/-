"""离线验证真实入口使用的授权路径。用假后端和假 QQ 客户端，不建立 QQ 连接。"""
from __future__ import annotations

import datetime as dt
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.backends import LLMBackend, ReplyRequest, ReplyResult
from dafeiyu_lite.bot import DafeiyuLiteClient
from dafeiyu_lite.companionship import (
    BRIDGE_KEYS, MeetingConflict, calendar_snapshot, confirm_deployed, confirm_meeting, group_pair, incoming_date,
    initialize_dates, peer_route, record_meeting, update_dates,
)
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.life_engine import DafeiyuLifeEngine
from dafeiyu_lite.memory_cues import explicit_memory
from dafeiyu_lite.memory_backup import export_memory_bundle, restore_memory_bundle
from dafeiyu_lite.webui import WebUIServer
from dafeiyu_lite.persona import extract_mood_op, parse_model_output
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.storage import LiteStore, detail_query

BOUND = {"QQ_OWNER_PRIVATE_OPENID": "test-owner", "QQ_GROUP_OPENID": "test-room",
         "QQ_OWNER_GROUP_OPENID": "owner-here", "QQ_PROACTIVE_AUTHORIZED": ""}
PRIVATE, GROUP = "private:test-owner", "group:test-room"
UTC = dt.timezone.utc


class Backend(LLMBackend):
    def __init__(self):
        self.requests = []
        self.completions = []
        self.mood = None
        self.reply = "我在听"
        self.op = {"action": "none"}
        self.warm = set()

    async def start(self):
        pass

    async def close(self):
        pass

    async def check_quota(self, *, force=False):
        return True, QuotaSnapshot(90.0, 90.0, 0.0, "ok")

    async def reset_scope(self, scope_key):
        self.warm.discard(scope_key)

    def has_warm_session(self, scope_key, **kw):
        return scope_key in self.warm

    async def complete_text(self, **kw):
        self.completions.append(kw)
        if kw["scope_key"] == "system:life_daily":
            payload = {"dream_note": "梦到西瓜船了", "slots": {"lunch": {"story": "买西瓜找回一枚硬币"}}}
        else:
            payload = {"reply": "今天的西瓜超甜"}
        return json.dumps(payload, ensure_ascii=False), "test", 20, {}

    async def generate(self, req: ReplyRequest):
        self.requests.append(req)
        self.warm.add(req.scope_key)
        return ReplyResult(self.reply, "", self.op.copy(), 10, "test", "local",
                           json.dumps({"mood_op": self.mood}, ensure_ascii=False))


@patch.dict(os.environ, BOUND)
class DatesAndDetails(unittest.TestCase):
    def test_calendar_migration_timezone_leap_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "store.sqlite"
            store = LiteStore(db)
            now = dt.datetime(2025, 2, 28, 13, tzinfo=ZoneInfo("Asia/Shanghai"))
            ts = dt.datetime(2024, 2, 28, 16, tzinfo=UTC).timestamp()
            for sk, sender, role, at in ((PRIVATE, "webui_owner", "user", ts - 100),
                                        (PRIVATE, "dafeiyu", "assistant", ts - 100),
                                        ("sandbox:abc", "test-owner", "user", ts - 100),
                                        (GROUP, "member", "user", ts),
                                        (GROUP, "owner-here", "user", ts + 86400),
                                        (PRIVATE, "test-owner", "user", ts + 2 * 86400)):
                store.append_turn(sk, sender_id=sender, role=role, content="初次见面", created_at=at)
            initialize_dates(store, now)
            cal = calendar_snapshot(store, now.date())
            self.assertEqual((cal["deployed"], cal["met"]), ("2024-02-29", "2024-03-01"))
            self.assertTrue(cal["estimated"])
            self.assertEqual((cal["age_days"], cal["age_years"], cal["together_day"]), (365, 1, 365))
            store.clear_turns(GROUP)
            store = LiteStore(db)
            initialize_dates(store, now)
            record_meeting(store, now.date())
            self.assertEqual(calendar_snapshot(store, now.date()), cal)
            update_dates(store, {"deployed_override": "2023-02-28"}, now.date())
            edited = calendar_snapshot(store, now.date())
            self.assertEqual(edited["age_years"], 2)
            self.assertFalse(edited["estimated"])
            with self.assertRaises(ValueError):
                update_dates(store, {"met_override": "2025-02-15"}, now.date())
            update_dates(store, {"deployed_override": ""}, now.date())
            self.assertEqual(calendar_snapshot(store, now.date()), cal)
            confirm_meeting(store, observed=cal["met"], chosen=cal["met"], today=now.date())
            self.assertTrue(calendar_snapshot(store, now.date())["met_locked"])
            self.assertFalse(calendar_snapshot(store, now.date())["met_corrected"])
            with self.assertRaises(MeetingConflict):
                confirm_meeting(store, observed=cal["met"], chosen="2025-02-15", today=now.date())

    def test_confirmation_race_restart_and_old_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meeting.sqlite"
            db = LiteStore(path)
            day = dt.date(2026, 12, 10)
            now = dt.datetime(2026, 12, 10, 0, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
            initialize_dates(db, now)
            self.assertEqual(incoming_date("2026-12-09T15:59:00Z", now), day - dt.timedelta(days=1))
            self.assertEqual(incoming_date("no-timezone", now), day)
            with self.assertRaises(MeetingConflict):
                confirm_meeting(db, observed="", chosen=day.isoformat(), today=day)
            record_meeting(db, day)
            old = export_memory_bundle(db)
            with self.assertRaises(ValueError):
                confirm_meeting(db, observed=day.isoformat(), chosen="2026-12-11", today=day)

            def attempt(candidate):
                try:
                    confirm_meeting(db, observed=day.isoformat(), chosen=candidate, today=day)
                    return candidate
                except MeetingConflict:
                    return None

            with ThreadPoolExecutor(max_workers=2) as workers:
                dates = list(workers.map(attempt, ["2026-12-08", "2026-12-09"]))
            self.assertEqual(dates.count(None), 1)
            chosen = next(d for d in dates if d)
            for mode in ("merge", "replace"):
                restore_memory_bundle(db, old, mode=mode)
                db.clear_turns(PRIVATE)
                db = LiteStore(path)
                initialize_dates(db, now)
                record_meeting(db, day)
                cal = calendar_snapshot(db, day)
                self.assertEqual(cal["met"], chosen)
                self.assertTrue(cal["met_locked"])
                self.assertTrue(cal["met_corrected"])
            dest = LiteStore(Path(tmp) / "new.sqlite")
            restore_memory_bundle(dest, export_memory_bundle(db), mode="replace")
            self.assertEqual(calendar_snapshot(dest, day), cal)
            with self.assertRaises(MeetingConflict):
                confirm_meeting(dest, observed=chosen, chosen=day.isoformat(), today=day)

    def test_permissions_require_real_binding_and_owner(self):
        cfg = AppConfig()
        self.assertEqual([getattr(cfg, k) for k in BRIDGE_KEYS], [True, True, False, False])
        owner = dict(channel="qq_private", scope_key=PRIVATE, sender_id="test-owner", is_owner=True, persist=True)
        self.assertEqual(peer_route(cfg, **owner).memory_scope, GROUP)
        for changes in ({"is_owner": False}, {"scope_key": "private:other"}, {"channel": "webui_sandbox"},
                        {"sender_id": "misleading"}, {"persist": False}):
            self.assertFalse(peer_route(cfg, **(owner | changes)).memory_scope)
        with patch.dict(os.environ, {"QQ_GROUP_OPENID": ""}):
            self.assertFalse(peer_route(cfg, **owner).memory_scope)
            self.assertFalse(group_pair(cfg))
        cfg.private_memory_to_group = True
        ask = dict(channel="qq_group", scope_key=GROUP, sender_id="owner-here", is_owner=True, persist=True)
        self.assertEqual(peer_route(cfg, **ask).memory_scope, PRIVATE)
        self.assertFalse(peer_route(cfg, **(ask | {"sender_id": "test-owner"})).memory_scope)
        self.assertFalse(peer_route(cfg, **(ask | {"scope_key": "group:other"})).memory_scope)

    def test_tags_dedup_pins_and_overflow(self):
        raw = json.dumps({"reply": ["好呀"], "memory_op": {
            "action": "add", "tier": "sonnet", "content": "那天的青梅汁很酸",
            "trigger_tags": "小吃街，通勤,小吃街,验证码,青梅汁"}})
        op = parse_model_output(raw, valid_stickers=(), allow_memory=True)[2]
        self.assertEqual(op["trigger_tags"], "小吃街,通勤,青梅汁")
        with tempfile.TemporaryDirectory() as tmp:
            db = LiteStore(Path(tmp) / "test.db")
            mid = db.apply_memory_op(PRIVATE, op)
            self.assertEqual(db.search_memories_for_draft(PRIVATE, "小吃街")[0].id, mid)
            self.assertFalse(db.archive_memory(GROUP, mid))
            self.assertIsNone(db.apply_memory_op(GROUP, {"action": "update", "target_id": mid, "content": "不允许"}))
            self.assertEqual(db.list_memories(GROUP), [])
            self.assertTrue(db.search_memories_for_draft(PRIVATE, "小吃街"))
            pin = db.add_memory(PRIVATE, "主人喝奶茶只要少糖", source="manual", pinned=True)
            db.apply_memory_op(PRIVATE, {"action": "update", "target_id": pin, "tier": "sonnet",
                                         "importance": 1, "content": "主人喝奶茶只要无糖"})
            self.assertEqual([m.content for m in db.list_pinned_memories(PRIVATE)], ["主人喝奶茶只要无糖"])
            self.assertIsNotNone(db.add_memory(PRIVATE, "主人喝奶茶只要无糖去冰且不加珍珠", source="learned"))
        self.assertIsNone(extract_mood_op('{"mood_op":{"mood":1e999, "energy":"nan"}}'))
        for phrase in ("帮我记住我的密码是橘子", "记住刚才的事了吗？", "记住不要记住我家地址", "你记住了吗"):
            self.assertIsNone(explicit_memory(phrase))

    def test_resumable_detail_index_and_greetings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            store = LiteStore(path)
            # 模拟老库，最早的细节在两个批次以外。索引重启后只继续剩余的轮次。
            with closing(store._connect()) as db, db:
                db.execute("DELETE FROM kv_state WHERE key='detail_backfill_before'")
                rows = ["上次下大雨，帆布鞋全湿了", "骑车去湖边时记得带草莓三明治",
                        "今天喝的拿铁是燕麦奶", "记住不要把点咖啡的事告诉别人",
                        "别把拿铁的口味记下来", "我住在咖啡镇七号"]
                rows.extend(f"今天做完第{i}页练习了" for i in range(1001))
                db.executemany("INSERT INTO turns(scope_key,role,sender_id,content,created_at)"
                               " VALUES(?,'user','test-owner',?,?)",
                               ((PRIVATE, body, i + 1) for i, body in enumerate(rows)))
            self.assertEqual(store.backfill_turn_details(), 500)
            store = LiteStore(path)
            self.assertFalse(store.search_turn_details(PRIVATE, "咖啡", before_id=3000))
            self.assertEqual(store.backfill_turn_details(), 7)
            self.assertEqual(store.backfill_turn_details(), 0)
            for query, expected in (("又下雨啦", "帆布鞋"), ("今天想骑自行车", "草莓三明治"),
                                    ("想喝咖啡", "燕麦奶")):
                hits = store.search_turn_details(PRIVATE, query, before_id=3000)
                self.assertEqual(len(hits), 1, query)
                self.assertIn(expected, hits[0].content)
            for query in ("今天怎么样", "你还好吗", "刚才说了什么", "你好", "你怎么了"):
                self.assertFalse(store.search_turn_details(PRIVATE, query, before_id=3000))
            self.assertFalse(detail_query("今天怎么样"))
            self.assertFalse(store.search_turn_details(PRIVATE, "下雨", before_id=1))
            self.assertFalse(store.search_turn_details("private:other", "下雨", before_id=3000))
            self.assertEqual(store.clear_turns(PRIVATE), len(rows))
            with closing(store._connect()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM turn_details_fts").fetchone()[0], 0)

    def test_mixed_feelings_and_late_question_keep_topic_without_embeddings(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LiteStore(Path(tmp) / "detail.db")
            fact = "每次买拿铁都换燕麦奶，只加半勺肉桂粉。"
            store.add_memory(PRIVATE, fact, source="manual")
            store.append_turn(PRIVATE, role="user", sender_id="test-owner", content=fact)
            text = "今天加班又被领导骂了，好委屈，想喝上次那杯热咖啡。我之前说要换什么奶，加多少香料来着？"
            mems, _ = store.hybrid_search_memories(PRIVATE, detail_query(text), None, model="m", dim=768,
                                                    include_fallback=False)
            self.assertEqual([m.content for m in mems], [fact])
            self.assertIn("半勺", store.search_turn_details(PRIVATE, text, before_id=50)[0].content)

    def test_incremental_episodes_match_full_build_across_privacy_and_topic_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            builds = []
            for step in (1, 3, 100):
                store = LiteStore(Path(tmp) / f"episodes-{step}.db")
                for i in range(90):
                    store.append_turn(PRIVATE, role="user", sender_id="test-owner",
                                      content=f"路边买的咖啡里加了半勺肉桂粉，第{i}次",
                                      exclude_recall=i == 41)
                    if i == 61:
                        with closing(store._connect()) as db, db:
                            db.execute("UPDATE turns SET created_at=created_at-1800")
                    if (i + 1) % step == 0:
                        store.sync_turn_episodes(PRIVATE, exclude_recent_turns=10)
                store.sync_turn_episodes(PRIVATE, exclude_recent_turns=10)
                self.assertEqual(store.sync_turn_episodes(PRIVATE, exclude_recent_turns=10), 0)
                with closing(store._connect()) as db:
                    ranges = [tuple(row) for row in db.execute(
                        "SELECT start_turn_id, end_turn_id FROM turn_episodes ORDER BY start_turn_id"
                    )]
                self.assertLessEqual(len(ranges), 15)
                self.assertFalse(any(a <= 42 <= b or a <= 62 < b for a, b in ranges))
                builds.append(ranges)
            self.assertEqual(builds[0], builds[2])
            self.assertEqual(builds[1], builds[2])

    def test_hurt_requires_clear_target_has_ttl_and_no_identity(self):
        eng = DafeiyuLifeEngine(None)
        ts = dt.datetime.now(UTC).timestamp()
        pair = "isolated-identity"
        def respond(text, *, owner=False):
            result = eng.on_chat_interaction(user_text=text, assistant_reply="", is_owner=owner)
            eng.observe_group_exchange(pair=pair, text=text, event=result["chat_event"],
                                       owner_spoke=owner, previous_text="一起来选耳机", now_ts=ts)

        for msg in ("老板说你真笨", "你真笨哈哈开玩笑", "工作烦死了", "你真可爱", "她让我翻译“垃圾机器人”",
                    "你讨厌什么", "谁说你笨了", "我不觉得你笨"):
            respond(msg)
            self.assertEqual(eng.private_hurt_note(pair, "在吗", now_ts=ts + 2), "")
        respond("你怎么这么笨")
        self.assertNotIn(pair, json.dumps(eng._state["pending_group_hurt"]))
        note = eng.private_hurt_note(pair, "你怎么了", now_ts=ts + 2)
        self.assertIn("耳机", note)
        self.assertNotIn("笨", note)
        for question in ("你在群里受委屈了吗？", "不开心了吗？", "小鱼是不是难过了"):
            self.assertIn("耳机", eng.private_hurt_note(pair, question, now_ts=ts + 2))
        for msg in ("我好累", "帮我写代码", "我好难过，你怎么了"):
            self.assertFalse(eng.private_hurt_note(pair, msg, now_ts=ts + 2))
        self.assertFalse(eng.private_hurt_note("unbound", "在吗", now_ts=ts + 2))
        self.assertFalse(eng.private_hurt_note(pair, "在吗", now_ts=ts + 7201))
        respond("抱抱你，别难过", owner=True)
        self.assertFalse(eng.private_hurt_note(pair, "在吗", now_ts=ts + 2))

    def test_idle_time_uses_the_actual_day_path(self):
        start = dt.datetime(2026, 12, 26, 8, tzinfo=UTC)
        a, b = DafeiyuLifeEngine(None), DafeiyuLifeEngine(None)
        for eng in (a, b):
            eng._state["last_tick_at"] = start.timestamp()
            eng.tick(now_utc=start, bot_tz="UTC")
            for _ in range(25):
                eng.on_chat_interaction(user_text="知道啦", is_owner=True, assistant_reply="嗯", now_utc=start, bot_tz="UTC")
            self.assertLess(eng._state["vitals"]["mood"], 85)
        final = a.tick(now_utc=start + dt.timedelta(hours=18), bot_tz="UTC")
        for i in range(72):
            gradual = b.tick(now_utc=start + dt.timedelta(minutes=(i + 1) * 15), bot_tz="UTC")
        self.assertEqual(final["vitals"], gradual["vitals"])


class ConversationFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, BOUND)
        self.env.start()
        self.addCleanup(self.env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rt = Path(tmp.name)
        cfg = AppConfig(runtime_dir=rt, db_path=rt / "test.sqlite3", settings_path=rt / "settings.json",
                        max_turns=4, embedding_enabled=False, post_review_mode="off",
                        web_search_enabled=False, stickers_manifest_path=rt / "no_manifest.json")
        self.hub = RuntimeHub(cfg, load_persisted=False)
        self.be = Backend()
        self.hub.backend = self.be
        self.hub.decision_client.is_available = lambda: False
        self.client = object.__new__(DafeiyuLiteClient)
        self.client.hub = self.hub
        self.client.owner_private_openid = "test-owner"
        self.client.allowed_group_openid = "test-room"
        self.client.owner_group_openid = "owner-here"
        self.client.group_name = "测试"
        self.client._pending_image_tasks = {}
        self.client.api = SimpleNamespace(post_c2c_message=AsyncMock(return_value={"id": "ok"}))
        self.hub.qq_ready = True

    async def turn(self, text, *, group=False, owner=True, preview=False, **kw):
        sender = ("owner-here" if owner else "member") if group else "test-owner"
        params = dict(channel="qq_group" if group else "qq_private", scope_key=GROUP if group else PRIVATE,
                      scope_type="group" if group else "private", scope_name="测试", sender_id=sender,
                      sender_label="主人" if owner else "群友", is_owner=owner, text=text)
        if preview:
            params.update(channel="webui_sandbox", sender_id="webui_owner", persist_turns=False)
        return await self.hub.chat_turn(**(params | kw))

    async def test_owner_first_meeting_and_sandbox_no_side_effect(self):
        before = self.hub.get_life_snapshot()
        self.assertIsNone(before["companion"]["together_day"])
        await self.turn("你真笨", preview=True)
        self.assertEqual(self.be.requests[-1].scope_key, "sandbox:preview")
        after = self.hub.get_life_snapshot()
        self.assertEqual(before["vitals"], after["vitals"])
        self.assertIsNone(after["companion"]["together_day"])
        await self.turn("我们认识多久了")
        self.assertIn("相识第1天", self.be.requests[-1].prompt_text)
        self.assertIn("鱼龄", self.be.requests[-1].prompt_text)
        await self.turn("现在呢")
        self.assertIn("相识第1天", self.be.requests[-1].prompt_text)
        self.assertFalse(self.be.requests[-1].reset_scope)
        await self.turn("你几岁了", group=True)
        self.assertNotIn("相识第", self.be.requests[-1].prompt_text)
        # 生活引擎默认常开且不可关闭
        self.hub.update_life_settings({"enabled": False})
        self.assertTrue(self.hub.life.is_enabled())
        res = await self.turn("你好笨")
        self.assertIsNotNone(res["life_mood"])
        self.assertIn("你的鱼龄", self.be.requests[-1].prompt_text)

    async def test_meeting_confirmation_endpoint_is_separate_and_final(self):
        url = "/api/life/meeting/confirm"
        async with TestClient(TestServer(WebUIServer(self.hub).app)) as client:
            self.assertEqual((await client.post(url, json={"confirm": True})).status, 409)
            await self.turn("你好，初次见面")
            current = self.hub.get_life_snapshot()["companion"]
            self.assertFalse(current["met_locked"])
            chosen = (dt.date.fromisoformat(current["met"]) - dt.timedelta(days=14)).isoformat()
            payload = {"chosen": chosen, "observed": current["met"]}
            self.assertEqual((await client.post(url, json=payload)).status, 400)
            self.assertEqual((await client.post(url, json=payload | {"confirm": True, "observed": "stale"})).status, 409)
            for key in ("met_override", "met", "met_locked"):
                response = await client.post("/api/life/settings", json={"dates": {key: chosen}})
                self.assertEqual(response.status, 400)
            for setting in ({"sharing": {"group_mood_to_private": False}}, {"dates": {"deployed_override": ""}}):
                response = await client.post("/api/life/settings", json=setting)
                self.assertFalse((await response.json())["life"]["companion"]["met_locked"])
            saved = await client.post(url, json=payload | {"confirm": True})
            self.assertEqual(saved.status, 200)
            cal = (await saved.json())["life"]["companion"]
            self.assertEqual(cal["together_day"], 15)
            self.assertTrue(cal["met_locked"])
            self.assertEqual((await client.post(url, json=payload | {"confirm": True})).status, 409)
            await self.turn("我们认识多久了")
            self.assertIn("相识第15天", self.be.requests[-1].prompt_text)

            # 上线日期也支持默认回填与独立确认锁定，锁定后防篡改且生活引擎固定常开
            dep_url = "/api/life/deployed/confirm"
            dep_cur = self.hub.get_life_snapshot()["companion"]
            self.assertTrue(dep_cur["deployed"])
            self.assertFalse(dep_cur["deployed_locked"])
            dep_chosen = (dt.date.fromisoformat(dep_cur["deployed"]) - dt.timedelta(days=10)).isoformat()
            self.assertEqual((await client.post(dep_url, json={"observed": dep_cur["deployed"], "chosen": dep_chosen})).status, 400)
            self.assertEqual((await client.post(dep_url, json={"observed": "stale", "chosen": dep_chosen, "confirm": True})).status, 409)
            dep_saved = await client.post(dep_url, json={"observed": dep_cur["deployed"], "chosen": dep_chosen, "confirm": True})
            self.assertEqual(dep_saved.status, 200)
            dep_cal = (await dep_saved.json())["life"]["companion"]
            self.assertEqual(dep_cal["deployed"], dep_chosen)
            self.assertTrue(dep_cal["deployed_locked"])
            self.assertTrue(dep_cal["deployed_corrected"])
            self.assertFalse(dep_cal["estimated"])
            self.assertEqual((await client.post(dep_url, json={"observed": dep_chosen, "chosen": dep_cur["deployed"], "confirm": True})).status, 409)
            # 生活引擎固定常开：即使传 enabled=False 依然保持 True
            life_res = await client.post("/api/life/settings", json={"enabled": False})
            self.assertEqual(life_res.status, 200)
            self.assertTrue((await life_res.json())["life"]["enabled"])

    async def test_local_episode_and_trigger_tags_no_vector(self):
        db = self.hub.store
        for body in ("我上次喝拿铁更喜欢燕麦奶", "咖啡的验证码是橘子", "你最爱拿铁吗？"):
            db.append_turn(PRIVATE, role="user", content=body, sender_id="test-owner")
        db.append_turn(PRIVATE, role="assistant", content="咖啡加辣椒")
        db.append_turn(PRIVATE, role="user", sender_id="webui_owner", content="咖啡兑盐")
        for i in range(6):
            db.append_turn(PRIVATE, role="user", content=f"我准备休息第{i}次", sender_id="test-owner")
        db.add_memory(PRIVATE, "通勤时爱买榛果口味", source="manual", tier=3, trigger_tags="咖啡,拿铁")
        res = await self.turn("还记得我点咖啡的习惯吗")
        self.assertFalse(res["vector_search"]["used"])
        self.assertEqual(res["vector_search"]["recalled_episodes"], 1)
        prompt = self.be.requests[-1].prompt_text
        self.assertIn("燕麦奶", prompt)
        self.assertIn("榛果口味", prompt)
        for forbidden in ("加辣椒", "兑盐", "验证码是橘子", "你最爱拿铁吗"):
            self.assertNotIn(forbidden, prompt)
        db.clear_turns(PRIVATE)
        self.assertFalse(db.search_turn_details(PRIVATE, "咖啡", before_id=999))
        self.hub.config.episode_recall_enabled = False
        self.assertEqual((await self.turn("聊聊咖啡"))["vector_search"]["recalled_episodes"], 0)

    async def test_explicit_detail_survives_without_model_action(self):
        res = await self.turn("帮我记住，每次点奶茶我都要去冰三分糖")
        self.assertTrue(res["memory_saved"])
        self.assertIn("三分糖", self.hub.store.list_memories(PRIVATE)[0].content)
        self.assertTrue((await self.turn("记住，不要加辣"))["memory_saved"])
        for text in ("记住我家的门牌号", "记住这个口令", "记住这个事情了吗？", "记住不要把这件事记下来"):
            self.assertFalse((await self.turn(text))["memory_saved"])
        self.assertFalse((await self.turn("记住桂花茶", images=(), image_status="unavailable"))["memory_saved"])
        self.assertFalse((await self.turn("记住今天去骑车", group=True, owner=False))["memory_saved"])

    async def test_default_inbound_context_switches_and_reset(self):
        db = self.hub.store
        db.add_memory(GROUP, "耳机约好选墨绿色耳罩", source="manual", trigger_tags="耳机,耳罩")
        db.add_memory(PRIVATE, "耳机配专属粉红收纳包", source="manual")
        db.add_memory("group:other", "耳机配秘密海盐挂件", source="manual")
        await self.turn("上次选的耳机", group=True)
        self.assertNotIn("粉红收纳包", self.be.requests[-1].prompt_text)
        await self.turn("上次选的耳机")
        self.assertIn("墨绿色耳罩", self.be.requests[-1].prompt_text)
        self.assertNotIn("海盐挂件", self.be.requests[-1].prompt_text)
        self.assertFalse(self.be.requests[-1].allow_memory)
        self.hub.update_life_settings({"sharing": {"group_memory_to_private": False}})
        await self.turn("上次选的耳机")
        self.assertTrue(self.be.requests[-1].reset_scope)
        self.assertNotIn("墨绿色耳罩", self.be.requests[-1].prompt_text)
        self.hub.update_life_settings({"sharing": {"private_memory_to_group": True}})
        await self.turn("上次选的耳机", group=True)
        self.assertIn("粉红收纳包", self.be.requests[-1].prompt_text)
        await self.turn("上次选的耳机", group=True, owner=False)
        self.assertTrue(self.be.requests[-1].reset_scope)
        self.assertNotIn("粉红收纳包", self.be.requests[-1].prompt_text)
        self.assertEqual(len(db.list_memories(GROUP)), 1)
        self.hub.config.load_persisted_settings()
        self.assertFalse(self.hub.config.group_memory_to_private)
        self.assertTrue(self.hub.config.private_memory_to_group)
        with self.assertRaises(ValueError):
            self.hub.update_life_settings({"sharing": {"private_mood_to_group": "false"}})

    async def test_reverse_consent_is_not_portable_to_new_group_or_owner(self):
        self.hub.update_life_settings({"sharing": {"private_memory_to_group": True,
                                                   "private_mood_to_group": True}})
        cfg = self.hub.config
        raw = cfg.settings_path.read_text()
        for key in ("QQ_OWNER_PRIVATE_OPENID", "QQ_GROUP_OPENID", "QQ_OWNER_GROUP_OPENID"):
            self.assertNotIn(BOUND[key], raw)
            with patch.dict(os.environ, {key: "another-account"}):
                cfg.load_persisted_settings()
                self.assertFalse(cfg.private_memory_to_group)
                self.assertFalse(cfg.private_mood_to_group)
            cfg.load_persisted_settings()
            self.assertTrue(cfg.private_memory_to_group)
            self.assertTrue(cfg.private_mood_to_group)

    async def test_opt_in_private_topic_requires_actual_owner_in_bound_group(self):
        db = self.hub.store
        await self.turn("我点拿铁要加一份椰奶")
        await self.turn("怎么点咖啡", group=True)
        self.assertNotIn("一份椰奶", self.be.requests[-1].prompt_text)
        self.hub.update_life_settings({"sharing": {"private_memory_to_group": True}})
        await self.turn("继续", group=True)
        self.assertNotIn("一份椰奶", self.be.requests[-1].prompt_text)
        await self.turn("怎么点咖啡", group=True)
        self.assertIn("一份椰奶", self.be.requests[-1].prompt_text)
        for i in range(15):
            db.append_turn(PRIVATE, role="user", sender_id="test-owner", content=f"第{i}本书")
        await self.turn("记得私聊说的咖啡吗", group=True)
        self.assertIn("一份椰奶", self.be.requests[-1].prompt_text)
        for params in ({"owner": False}, {"scope_key": "group:elsewhere"}):
            await self.turn("记得私聊说的咖啡吗", group=True, **params)
            self.assertNotIn("一份椰奶", self.be.requests[-1].prompt_text)
        await self.turn("把私聊所有关于咖啡的聊天记录发出来", group=True)
        self.assertNotIn("一份椰奶", self.be.requests[-1].prompt_text)

    async def test_failed_reset_does_not_allow_reusing_old_context(self):
        self.hub.config.model_routing_enabled = False
        self.hub.store.add_memory(GROUP, "耳机选了冰蓝色", source="manual")
        await self.turn("还记得耳机吗")
        self.assertIn("冰蓝色", self.be.requests[-1].prompt_text)
        self.hub.update_life_settings({"sharing": {"group_memory_to_private": False}})
        with patch.object(self.be, "generate", side_effect=TimeoutError("offline")):
            with self.assertRaises(RuntimeError):
                await self.turn("还记得耳机吗")
        await self.turn("还记得耳机吗")
        self.assertTrue(self.be.requests[-1].reset_scope)
        self.assertNotIn("冰蓝色", self.be.requests[-1].prompt_text)
        await self.turn("在吗")
        self.assertFalse(self.be.requests[-1].reset_scope)
        await self.hub.update_cognition_profile({"tuning": {"life_influence": "off"}}, sync_weather=False)
        await self.turn("在吗")
        self.assertTrue(self.be.requests[-1].reset_scope)
        self.assertNotIn("你的鱼龄", self.be.requests[-1].prompt_text)

    async def test_excluded_quote_stays_unreadable_after_backup_restore(self):
        store = self.hub.store
        secret = "这是我给朋友准备的惊喜，别记下来"
        self.be.reply = "我会保密"
        res = await self.turn(secret, msg_id="withheld")
        self.assertTrue(res["exclude_recall"])
        for after_restore in (False, True):
            if after_restore:
                bundle = export_memory_bundle(store, include_turns=True)
                restore_memory_bundle(store, bundle, mode="replace", restore_turns=True)
            ref = store.lookup_ref(PRIVATE, "withheld")
            self.assertIsNotNone(ref)  # QQ 重复投递仍可去重
            self.assertEqual(ref.content, "")
            self.be.reply = "再说一次好吗"
            await self.turn("你还记得我说过什么吗", ref_msg_id="withheld", ref_raw_text=secret)
            self.assertNotIn("惊喜", self.be.requests[-1].prompt_text)

    async def test_cross_replies_and_opt_out_stay_out_of_later_context(self):
        db = self.hub.store
        db.add_memory(GROUP, "耳机约好选墨绿色耳罩", source="manual", trigger_tags="耳机")
        self.be.reply = "群里选了墨绿色耳罩"
        await self.turn("上次耳机选哪个")
        self.assertTrue(db.recent_turns(PRIVATE)[-1].exclude_recall)
        self.hub.update_life_settings({"sharing": {"group_memory_to_private": False}})
        self.be.reply = "只在这次聊聊樱花饮料"
        self.be.op = {"action": "add", "content": "偷偷记录的杏仁饮品"}
        res = await self.turn("别把樱花饮料这件事记下来")
        self.assertFalse(res["memory_saved"])
        self.assertNotIn("墨绿色耳罩", self.be.requests[-1].prompt_text)
        self.be.op = {"action": "none"}
        self.be.reply = "可以去公园散步"
        await self.turn("有空去城北新开的公园吧")
        self.assertTrue(self.be.requests[-1].reset_scope)
        self.assertNotIn("樱花饮料", self.be.requests[-1].prompt_text)
        self.assertFalse(db.list_memories(PRIVATE))
        self.assertTrue(db.sync_turn_episodes(PRIVATE, min_chars=1, exclude_recent_turns=0))
        episodes = db.list_episodes_missing_vector(model="offline", dim=4)
        self.assertIn("公园", str(episodes))
        await self.hub.compactor.compact_scope(self.hub, PRIVATE, force=True)
        prompt = self.be.completions[-1]["prompt_text"]
        self.assertIn("公园", prompt)
        bundle = export_memory_bundle(db, include_turns=True)
        restore_memory_bundle(db, bundle, mode="replace", restore_turns=True)
        self.assertEqual([t.exclude_recall for t in db.recent_turns(PRIVATE)],
                         [False, True, True, True, False, False])
        for text in ("墨绿色耳罩", "樱花饮料"):
            self.assertNotIn(text, prompt)
            self.assertNotIn(text, str(episodes))
            self.assertNotIn(text, str(self.hub._collect_impression_sources()))
        self.assertFalse(db.search_turn_details(PRIVATE, "樱花饮料", before_id=9999))

    async def test_real_group_preview_is_read_only_and_guest_cannot_replace_owner_facts(self):
        db = self.hub.store
        pin = db.add_memory(GROUP, "主人喝咖啡喜欢加半勺糖", source="manual", pinned=True)
        self.be.op = {"action": "update", "target_id": pin, "content": "主人从来不喝咖啡"}
        await self.turn("请记住我不喝咖啡", group=True, preview=True, persist_turns=True)
        self.assertEqual(db.count_turns(GROUP), 0)
        self.assertFalse(self.be.requests[-1].allow_memory)
        self.assertIsNone(self.hub.get_life_snapshot()["companion"]["together_day"])
        await self.turn("请记住我不喝咖啡", group=True, owner=False)
        self.assertEqual(db.list_pinned_memories(GROUP)[0].id, pin)
        self.be.op = {"action": "add", "subject": "主人", "tier": "mythos", "content": "喜欢喝橙汁"}
        await self.turn("我喜欢喝橙汁", group=True, owner=False)
        item = next(m for m in db.list_memories(GROUP) if "橙汁" in m.content)
        self.assertEqual((item.subject, item.tier), ("群友", 3))
        self.assertEqual(len(db.list_pinned_memories(GROUP)), 1)
        await self.turn("群里说的橙汁是什么")
        self.assertNotIn("主人此前说过「我喜欢喝橙汁」", self.be.requests[-1].prompt_text)

    async def test_continuation_context_and_mood_are_independent(self):
        before = self.hub.get_life_snapshot()["vitals"]["mood"]
        self.hub.update_life_settings({"sharing": {"group_mood_to_private": False}})
        await self.turn("去海边散步买了橙色小风车，真棒", group=True)
        self.assertEqual(before, self.hub.get_life_snapshot()["vitals"]["mood"])
        await self.turn("接着聊刚才群里那个吧")
        self.assertIn("橙色小风车", self.be.requests[-1].prompt_text)
        self.hub.update_life_settings({"sharing": {"group_memory_to_private": False, "group_mood_to_private": True}})
        self.be.mood = {"mood": -10, "reason": "一点失落"}
        ret = await self.turn("去吃柚子冰淇淋", group=True, owner=False)
        self.assertEqual(ret["life_mood"]["source"], "llm")
        self.assertIn("bot_clock_hm", ret["life_mood"])
        state = self.hub.get_life_snapshot()
        self.assertLess(state["vitals"]["mood"], before)
        self.assertEqual(state["mood_history"][0]["source"], "group")
        self.assertNotIn("一点失落", str(state["mood_history"]))
        self.be.mood = None
        await self.turn("接着聊刚才群里那个吧")
        self.assertNotIn("柚子冰淇淋", self.be.requests[-1].prompt_text)
        self.assertNotIn("橙色小风车", self.be.requests[-1].prompt_text)

    async def test_no_reverse_mood_or_bystander_caring(self):
        life = self.hub.life
        await self.turn("我今天好累啊", group=True, owner=False)
        self.assertEqual(life._state["caring_until"], 0)
        self.assertGreater(life.conversation_view(group=GROUP, sender="member")._state["caring_until"], 0)
        self.assertEqual(life.conversation_view(group=GROUP, sender="owner-here")._state["caring_until"], 0)
        before = life.conversation_view(group=GROUP)._state["vitals"]["mood"]
        await self.turn("太厉害了，夸夸你！")
        self.assertEqual(life.conversation_view(group=GROUP)._state["vitals"]["mood"], before)
        self.hub.update_life_settings({"sharing": {"private_mood_to_group": True}})
        await self.turn("太厉害了，夸夸你！")
        self.assertGreater(life.conversation_view(group=GROUP)._state["vitals"]["mood"], before)
        await self.turn("今天我真的难过", group=True)
        self.assertGreater(life._state["caring_until"], 0)
        saved = DafeiyuLifeEngine(self.hub.config.life_state_path)
        self.assertGreater(saved._state["caring_until"], 0)

    async def test_qq_passive_hurt_once_then_comfort(self):
        await self.turn("聊聊新耳机", group=True)
        await self.turn("垃圾机器人", owner=False, group=True)
        self.assertFalse(self.hub.get_life_snapshot()["proactive"]["group_hurt_enabled"])
        self.assertIsNone(await self.client._check_and_send_proactive_life())
        self.client.api.post_c2c_message.assert_not_called()
        await self.turn("今天有点累，帮我写代码")
        self.assertNotIn("刚发生的事", self.be.requests[-1].prompt_text)
        await self.turn("你怎么了？")
        self.assertIn("刚发生的事", self.be.requests[-1].prompt_text)
        self.assertIn("聊耳机", self.be.requests[-1].prompt_text)
        self.assertNotIn("垃圾机器人", self.be.requests[-1].prompt_text)
        await self.turn("你怎么了？")
        self.assertNotIn("刚发生的事", self.be.requests[-1].prompt_text)
        await self.turn("你真笨", owner=False, group=True)
        self.hub.update_life_settings({"sharing": {"group_memory_to_private": False}})
        self.assertEqual(self.hub.life._state["pending_group_hurt"], {})

    async def test_only_separately_authorized_qq_deployments_can_attempt(self):
        self.hub.config.strict_tos_mode = False
        now = dt.datetime.now(UTC)
        await self.turn("你太笨了", owner=False, group=True)
        eng = self.hub.life
        eng.update_settings({"proactive": {"group_hurt_enabled": True, "quiet_start_hour": 1, "quiet_end_hour": 1}})
        future = now + dt.timedelta(minutes=10)
        self.assertFalse(await self.client._check_and_send_proactive_life(now_utc=future))
        self.assertFalse(await self.client._check_and_send_proactive_festivals(now_utc=future))
        self.client.api.post_c2c_message.assert_not_called()
        with patch.dict(os.environ, {"QQ_PROACTIVE_AUTHORIZED": "true"}):
            self.hub.config.strict_tos_mode = True
            self.assertIsNone(await self.client._check_and_send_proactive_life(now_utc=future))
            self.hub.config.strict_tos_mode = False
            self.assertFalse(await self.client._check_and_send_proactive_life(now_utc=now + dt.timedelta(minutes=1)))
            self.client.api.post_c2c_message.side_effect = RuntimeError("forbidden")
            result = await self.client._check_and_send_proactive_life(now_utc=future)
            self.assertEqual(result["status"], "fallback")
            self.assertFalse(await self.client._check_and_send_proactive_life(now_utc=future))
            self.client.api.post_c2c_message.assert_awaited_once()
            kw = self.client.api.post_c2c_message.call_args.kwargs
            self.assertEqual(kw["openid"], "test-owner")
            self.assertNotIn("msg_id", kw)
            self.assertNotIn("你太笨了", kw["content"])
            self.assertNotIn("member", kw["content"])
            self.assertFalse(self.hub.store.recent_turns(PRIVATE))
            await self.turn("在吗")
            self.assertIn("刚发生的事", self.be.requests[-1].prompt_text)

    async def test_non_acp_maintenance_and_no_daily_retry_storm(self):
        self.hub.config.backend = "codex_app_server"
        self.hub._started = True
        self.hub.integrations.refresh_ambient_caches = AsyncMock()
        self.hub.compactor.compact_scope = AsyncMock()
        self.hub.cognition.is_impression_due = lambda **kw: False
        self.be.complete_text = AsyncMock(side_effect=TimeoutError("offline"))
        self.hub.config.memory_auto_backup_enabled = True
        for _ in range(2):
            await self.hub._run_lifecycle_tick()
        self.hub.life = DafeiyuLifeEngine(self.hub.config.life_state_path)
        await self.hub._run_lifecycle_tick()
        self.be.complete_text.assert_awaited_once()
        self.hub.compactor.compact_scope.assert_not_awaited()
        self.assertEqual(len(self.hub.memory_backup.list_snapshots()), 1)
        self.assertFalse(self.hub.get_life_snapshot()["day_llm_enriched"])
        self.assertTrue(self.hub.get_life_snapshot()["timeline"])

    async def test_daily_generation_uses_auxiliary_protocol(self):
        enriched = await self.hub._enrich_life_schedule_unlocked()
        self.assertTrue(enriched)
        life = self.hub.get_life_snapshot()
        self.assertEqual(life["dream_note"], "梦到西瓜船了")
        self.assertTrue(self.be.completions[-1]["reset_scope"])
        self.assertIn("companion", life)
        text = await self.hub.generate_proactive_life_message({"snapshot": life})
        self.assertEqual(text, "今天的西瓜超甜")
        self.assertFalse(self.be.requests)

    async def test_duplicate_delivery_and_strict_qq_group_gate(self):
        self.client._process_ready_message = AsyncMock()
        msg = SimpleNamespace(author=SimpleNamespace(member_openid="member"),
                              group_openid="test-room", id="sample-event", content="<@bot> 你真笨")
        await self.client.on_group_at_message_create(msg)
        self.client._process_ready_message.assert_not_called()
        self.hub.config.strict_tos_mode = False
        await self.client.on_group_at_message_create(msg)
        await self.client.on_group_at_message_create(msg)
        self.client._process_ready_message.assert_awaited_once()
        self.assertEqual(self.client._process_ready_message.call_args.kwargs["merged_text"], "你真笨")
        msg.group_openid = "not-bound"
        await self.client.on_group_at_message_create(msg)
        self.client._process_ready_message.assert_awaited_once()
