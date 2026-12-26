"""离线协议联调。实际的 HTTP、向量检索、前后置决策、ACP 编解码和 SQLite，服务端只返回合成数据。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.runtime_hub import RuntimeHub

OWNER, ROOM = "private:fixture", "group:test-group"
BASIC, DEEP = "gemini-4-neon-low", "gemini-helium-high"


class AcpWire:
    """在进程的输入输出管道一侧模拟模型，走实际的 JSON-RPC 消息解析。"""

    def __init__(self):
        self.stream = asyncio.StreamReader()
        self.prompts = []
        self.models = []
        self.frames = []
        self.session_no = 0

    def send(self, **fields):
        frame = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False)
        self.stream.feed_data((frame + "\n").encode())

    def write(self, line):
        packet = json.loads(line)
        method, params = packet["method"], packet["params"]
        result = {}
        if method == "session/new":
            self.session_no += 1
            result = {"sessionId": "test-" + str(self.session_no),
                      "models": {"availableModels": [{"modelId": m} for m in (BASIC, DEEP)]}}
        elif method == "session/set_model":
            self.models.append(params["modelId"])
        elif method == "session/prompt":
            self.prompts.append(params["prompt"][0]["text"])
            output = self.frames.pop(0) if self.frames else {"reply": ["我在听"], "memory_op": {"action": "none"}}
            body = json.dumps(output, ensure_ascii=False)
            for sid, chunk in (("expired", "不能接收旧窗内容"), (params["sessionId"], body[:10]),
                               (params["sessionId"], body[10:])):
                update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}
                self.send(method="session/update", params={"sessionId": sid, "update": update})
            result = {"usage": {"totalTokens": 180}}
        else:
            raise AssertionError(method)
        self.send(id=packet["id"], result=result)

    async def drain(self):
        pass


class ModelPipeline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = {
            "GEMINI_API_KEY": "fixture-only", "VERTEX_API_KEY": "", "GOOGLE_CLOUD_API_KEY": "",
            "QQ_OWNER_PRIVATE_OPENID": "fixture", "QQ_OWNER_GROUP_OPENID": "fixture-in-group",
            "QQ_GROUP_OPENID": "test-group", "QQ_PROACTIVE_AUTHORIZED": "",
            "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
        }
        self.enterContext(patch.dict(os.environ, env))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = AppConfig(
            runtime_dir=root, db_path=root / "fixture.db", settings_path=root / "settings.json",
            stickers_manifest_path=root / "empty.json", stickers_dir=root / "stickers", max_turns=4,
            backend="agy_acp", agy_model=BASIC, dynamic_routing_mode="dual", dynamic_deep_model=DEEP,
            dynamic_effort_enabled=False, decision_enabled=True, decision_memory_rerank=True,
            decision_model="gemini-decision-2", gemini_api_provider="ai_studio", api_failover_enabled=False,
            embedding_enabled=True, embedding_dim=768, embedding_model="gemini-embedding-2",
            post_review_mode="always", web_search_enabled=False, sticker_vector_enabled=False,
        )
        self.hub = RuntimeHub(self.cfg, load_persisted=False)
        self.store = self.hub.store
        self.wire = AcpWire()
        self.hub.backend._proc = SimpleNamespace(stdout=self.wire.stream, stdin=self.wire, returncode=None)
        self.hub.backend.model_catalog = {BASIC: "Neon", DEEP: "Helium"}
        self.hub.backend.check_quota = AsyncMock(return_value=(True, QuotaSnapshot(90, 90, 0)))
        self.hub.backend.schedule_deferred_quota_refresh = lambda **kw: False
        self.hub.schedule_vector_sync = lambda **kw: False
        self.events, self.embed_calls, self.checks = [], [], []
        self.embed_failure = self.decision_failure = ""
        self.revise = False
        self.deep = False
        self.scores = {}
        app = web.Application()
        app.router.add_post("/embed", self.embed)
        app.router.add_post("/batch", self.embed)
        app.router.add_post("/decisions", self.decide)
        self.server = await self.enterAsyncContext(TestServer(app))
        self.hub.decision_client.endpoint = str(self.server.make_url("/decisions"))
        self.enterContext(patch("dafeiyu_lite.embedding_client._embed_endpoint",
                                side_effect=lambda *args, batch=False: str(self.server.make_url(
                                    "/batch" if batch else "/embed"))))

    async def asyncTearDown(self):
        self.hub.backend._proc = None
        await self.hub.close()

    async def embed(self, request):
        data = await request.json()
        batch = request.path == "/batch"
        calls = data["requests"] if batch else [data]
        self.embed_calls.extend(calls)
        self.events.append("batch" if batch else "embed")
        if self.embed_failure == "rate":
            return web.json_response({}, status=429, headers={"Retry-After": "60"})
        if self.embed_failure == "key":
            return web.json_response({"error": {"message": "API key not valid. fixture-only"}}, status=400)
        if self.embed_failure == "no_batch" and batch:
            return web.json_response({"error": {"message": "unsupported batch"}}, status=400)
        result = []
        for call in calls:
            if self.cfg.embedding_model == "gemini-embedding-2" and "taskType" in call:
                return web.json_response({"error": "unsupported taskType"}, status=400)
            text = call["content"]["parts"][-1].get("text", "")
            # 3 个相互独立的方向。近邻干扰项故意给高相似度，由决策重排排除。
            head = [0.96, 0.28, 0.0] if "椰子糕" in text else [1.0, 0.0, 0.0]
            if any(term in text for term in ("远足", "骑自行车去湖边", "橘猫叫团子")):
                head = [0.0, 0.0, 1.0]
            values = head + [0.0] * (call["outputDimensionality"] - 3)
            result.append({"values": values[:2] if self.embed_failure == "dim" else values})
        return web.json_response({"embeddings": result} if batch else {"embedding": result[0]})

    async def decide(self, request):
        data = await request.json()
        self.checks.append(data)
        questions = data["questions"]
        self.events.append("review" if "severity" in questions else "ranking")
        if self.decision_failure == "rate":
            return web.json_response({}, status=429)
        if self.decision_failure == "key":
            return web.json_response({"error": {"details": [{"reason": "API_KEY_INVALID"}],
                                                "message": "private demonstration text"}}, status=400)
        if self.decision_failure == "empty":
            return web.json_response({"answers": {}})
        answers = {}
        for key, question in questions.items():
            if question["type"] == "choice":
                if not isinstance(question.get("criteria"), dict) or "choices" in question:
                    return web.json_response({"error": "choice requires criteria"}, status=400)
                if key == "task_complexity":
                    choice = "deep" if self.deep else "casual"
                elif key == "thinking_effort":
                    choice = "high" if self.deep else "medium"
                else:
                    choice = "needs_revision" if self.revise else "pass"
                if choice not in question["criteria"]:
                    return web.json_response({"error": "choice not in criteria"}, status=400)
                answers[key] = {"type": "choice", "choice": choice, "confidence": 0.98}
            else:
                value = self.scores.get(key, 0.98 if key.startswith("mem_") else 0.02)
                if value is not None:
                    answers[key] = {"type": "noul", "noul": value}
        return web.json_response({"answers": answers, "usage": {"total_input_tokens": 75}})

    async def turn(self, text, *, group=False, owner=True):
        return await self.hub.chat_turn(
            channel="qq_group" if group else "qq_private", scope_key=ROOM if group else OWNER,
            scope_type="group" if group else "private", scope_name="测试",
            sender_id=("fixture-in-group" if owner else "guest") if group else "fixture",
            sender_label="主人" if owner else "群友", is_owner=owner, text=text,
        )

    async def test_rejected_key_stops_batch_fanout_but_unsupported_batch_falls_back(self):
        self.embed_failure = self.decision_failure = "key"
        client = self.hub.embedding_client
        texts = ["橘猫叫团子"] * 40
        self.assertEqual(await client.embed_texts_batch(texts), [None] * len(texts))
        self.assertEqual(self.events, ["batch"])
        self.assertIn("API_KEY_INVALID", client.last_error)
        self.assertNotIn("fixture-only", client.last_error)
        self.assertFalse(client.breaker.allow_request())
        decision = self.hub.decision_client
        result = await decision.preflight(user_text="奶茶怎么点", recent_turns=[], spacetime_note="",
                                          candidate_memories=[])
        self.assertFalse(result.used)
        self.assertFalse(decision.breaker.allow_request())
        self.assertIn("API_KEY_INVALID", decision.last_error)
        self.assertNotIn("private demonstration", decision.last_error)
        self.embed_failure = "no_batch"
        client.breaker.record_success("ai_studio")
        self.assertTrue(all(await client.embed_texts_batch(texts[:2])))
        self.assertEqual(self.events[-3:], ["batch", "embed", "embed"])

    async def test_isolated_probe_end_to_end_and_missing_secret(self):
        from scripts.check_gemini_memory import check

        self.scores = {"mem_1": 0.99, "mem_2": 0.1, "mem_3": 0.02}
        self.revise = True
        url = str(self.server.make_url("/decisions"))
        with patch("dafeiyu_lite.decision_client._decision_endpoints", return_value=[url]):
            with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
                self.assertFalse((await check("gemini-decision-2"))["ok"])
                self.assertEqual(self.events, [])
            result = await check("gemini-decision-2")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["indexed"], 3)
        self.assertEqual(result["dimensions"], 768)
        self.assertEqual(self.events, ["embed", "batch", "ranking", "review"])
        self.assertNotIn("fixture-only", json.dumps(result))
        self.assertFalse(self.store.list_memories("private:example"))

    async def test_embedding_ranking_dynamic_model_rewrite_mood_and_final_write(self):
        good = self.store.add_memory(OWNER, "巷口拿铁加半勺肉桂粉", trigger_tags="值班,拿铁")
        bad = self.store.add_memory(OWNER, "椰子糕应该留给隔壁同学", tier="sonnet")
        self.store.add_memory(OWNER, "远足时喜欢背蓝色登山包")
        self.store.add_memory(OWNER, "严禁花生", pinned=True)
        self.scores = {f"mem_{good}": 0.91, f"mem_{bad}": 0.03}
        for text in ["路边那家店的燕麦奶是我试过最香的", "他们周二休息，别到时候白跑一趟",
                     "昨天很高兴", "给小猫梳毛", "今天下雨了", "记得收衣服"]:
            self.store.append_turn(OWNER, role="user", sender_id="fixture", content=text)
        synced = await self.hub.sync_vectors_once()
        self.assertEqual(synced["memories_updated"], 4)
        self.assertEqual(synced["episodes_updated"], 1)
        self.assertTrue(all(p["content"]["parts"][0]["text"].startswith("title: none | text:")
                            and "taskType" not in p for p in self.embed_calls))
        self.deep = self.revise = True
        self.wire.frames = [
            {"reply": ["来一杯全糖奶茶吧"], "memory_op": {"action": "add", "content": "错误的初稿记忆"},
             "mood_op": {"mood": -3, "warmth": 5, "empathy": "caring", "reason": "想照顾早起的你"}},
            {"reply": ["这次选燕麦奶吧，按你说的先换成一勺。"], "memory_op": {
                "action": "add", "content": "热饮里的肉桂改成一勺", "tier": "opus", "trigger_tags": "热饮,肉桂"}},
        ]
        self.events.clear()
        ret = await self.turn("赶早起床好累，帮我分析热饮该怎么选，我想改成一勺")
        self.assertEqual(self.events, ["embed", "ranking", "review", "embed"])
        self.assertTrue(self.embed_calls[-2]["content"]["parts"][0]["text"].startswith("task: search result | query:"))
        self.assertTrue(ret["vector_search"]["used"])
        self.assertEqual(ret["vector_search"]["recalled_episodes"], 1)
        self.assertEqual(ret["decision"]["rejected_count"], 1)
        self.assertEqual(ret["decision"]["reranked_count"], 1)
        self.assertIn("值班,拿铁", self.checks[0]["input"])
        self.assertEqual(ret["model"], DEEP)
        self.assertTrue(ret["review"]["revised"])
        self.assertEqual(len(self.wire.prompts), 2)
        for x in ("半勺肉桂粉", "燕麦奶", "严禁花生"):
            self.assertIn(x, self.wire.prompts[0])
        for x in ("椰子糕", "蓝色登山包"):
            self.assertNotIn(x, self.wire.prompts[0])
        self.assertEqual(ret["life_mood"]["mood_key"], "caring")
        self.assertEqual(ret["life_mood"]["reason"], "想照顾早起的你")
        self.assertEqual(len(self.hub.get_life_snapshot()["mood_history"]), 1)
        self.assertTrue(ret["memory_saved"])
        mems = self.store.list_memories(OWNER)
        self.assertIn("热饮里的肉桂改成一勺", {m.content for m in mems})
        self.assertNotIn("错误的初稿记忆", {m.content for m in mems})
        self.assertIn("触发词：热饮,肉桂", self.embed_calls[-1]["content"]["parts"][0]["text"])
        self.assertEqual((await self.hub.sync_vectors_once())["memories_updated"], 0)
        self.assertEqual(self.store.recent_turns(OWNER)[-1].content, ret["reply"])
        self.hub.backend.check_quota.assert_awaited_once_with(defer_refresh=True)

    async def test_private_and_group_boundary_through_embedding_review_and_warm_sessions(self):
        self.store.add_memory(OWNER, "私下那副耳机配枫叶小挂件", trigger_tags="耳机")
        self.store.add_memory(ROOM, "群里决定买海绿色耳罩", trigger_tags="耳机")
        await self.hub.sync_vectors_once()
        await self.turn("聊聊耳机", group=True)
        self.assertEqual(self.wire.session_no, 1)
        self.assertIn("海绿色耳罩", self.wire.prompts[-1])
        self.assertNotIn("枫叶小挂件", self.wire.prompts[-1])
        self.assertNotIn("枫叶小挂件", str(self.checks))
        ret = await self.turn("耳机要怎么选", group=True)
        self.assertEqual(ret["window"]["mode"], "delta")
        self.assertEqual(self.wire.session_no, 1)
        await self.turn("耳机这事呢")
        self.assertIn("海绿色耳罩", self.wire.prompts[-1])
        self.assertIn("枫叶小挂件", self.wire.prompts[-1])
        self.hub.update_life_settings({"sharing": {"private_memory_to_group": True}})
        self.wire.frames = [{"reply": ["上次是枫叶小挂件"], "memory_op": {
            "action": "add", "content": "耳机配枫叶小挂件"}}]
        self.assertFalse((await self.turn("还记得耳机吗", group=True))["memory_saved"])
        self.assertIn("枫叶小挂件", self.wire.prompts[-1])
        session_before = self.wire.session_no
        self.checks.clear()
        self.embed_calls.clear()
        ret = await self.turn("聊聊耳机", group=True, owner=False)
        self.assertGreater(self.wire.session_no, session_before)
        self.assertEqual(ret["window"]["mode"], "full")
        self.assertNotIn("枫叶小挂件", self.wire.prompts[-1])
        self.assertNotIn("枫叶小挂件", str(self.checks))
        self.assertNotIn("枫叶小挂件", str(self.embed_calls))
        self.assertEqual(len(self.store.list_memories(ROOM)), 1)

    async def test_rate_limits_skip_following_requests_keep_local_fts_and_mood(self):
        self.store.add_memory(OWNER, "喝拿铁习惯加杏仁奶", tier="sonnet")
        self.embed_failure = self.decision_failure = "rate"
        first = await self.turn("好累啊，想喝咖啡")
        self.assertEqual(self.events, ["embed", "ranking"])
        self.assertIn("杏仁奶", self.wire.prompts[-1])
        self.assertEqual(first["life_mood"]["mood_key"], "caring")
        self.assertFalse(first["vector_search"]["used"])
        self.assertFalse(first["decision"]["used"])
        self.assertGreater(self.hub.embedding_breaker.remaining_sec(), 55)
        second = await self.turn("我没事了，帮我记住明早还要去采草莓")
        self.assertTrue(second["vector_search"]["skipped_by_breaker"])
        self.assertTrue(second["memory_saved"])
        self.assertEqual(self.events, ["embed", "ranking"])
        self.assertNotEqual(second["life_mood"]["mood_key"], "caring")
        self.hub.embedding_breaker.record_success("ai_studio")
        self.embed_failure = ""
        self.assertTrue((await self.turn("又想喝咖啡了"))["vector_search"]["used"])
        self.assertFalse(self.hub.decision_breaker.allow_request())
        self.assertFalse((await self.turn("比如，记住我喜欢干花"))["memory_saved"])

    async def test_malformed_dimensions_or_empty_decision_do_not_poison_storage(self):
        self.embed_failure, self.decision_failure = "dim", "empty"
        self.wire.frames = [{"reply": ["知道啦"], "memory_op": {"action": "add", "content": "每次拿铁加一份牛奶"}}]
        ret = await self.turn("记住我喝拿铁都要加一份奶")
        self.assertTrue(ret["memory_saved"])
        self.assertFalse(ret["decision"]["used"])
        self.assertFalse(ret["vector_search"]["used"])
        self.assertEqual(len(self.store.list_memories_missing_vector(model=self.cfg.embedding_model, dim=768)), 1)
        self.assertFalse(self.hub.embedding_breaker.allow_request())
        self.assertFalse(self.hub.decision_breaker.allow_request())

    async def test_timeout_on_both_optional_services_keeps_primary_available(self):
        self.store.add_memory(OWNER, "我家小猫是小布丁")
        with patch("aiohttp.ClientSession.post", side_effect=TimeoutError("offline")) as http:
            ret = await self.turn("猫咪叫什么")
        self.assertEqual(http.call_count, 2)
        self.assertIn("小布丁", self.wire.prompts[-1])
        self.assertEqual(ret["reply"], "我在听")
        self.assertFalse(ret["decision"]["used"])
        self.assertFalse(ret["vector_search"]["used"])
        self.assertFalse(self.hub.embedding_breaker.allow_request())
        self.assertFalse(self.hub.decision_breaker.allow_request())

    async def test_similar_vectors_do_not_swallow_new_measure_or_weekday(self):
        # 三条向量刻意完全相同，细节只能靠可核对的字面信息保住。
        self.store.add_memory(OWNER, "小岚星期三买拿铁要在燕麦奶里加肉桂粉。")
        await self.hub.sync_vectors_once()
        for day in ("三", "五"):
            detail = f"小岚星期{day}买拿铁要在燕麦奶里加半勺肉桂粉。"
            self.wire.frames.append({"reply": ["记住啦"], "memory_op": {
                "action": "add", "content": detail, "trigger_tags": "咖啡,早餐",
            }})
            result = await self.turn("请记住，" + detail)
            self.assertTrue(result["memory_saved"])
        duplicate = await self.turn("请记住，" + detail)
        self.assertFalse(duplicate["memory_saved"])
        self.assertEqual(len(self.store.list_memories(OWNER)), 3)

    async def test_partial_decision_retains_unscored_memory_and_legacy_payload(self):
        mid = self.store.add_memory(OWNER, "咖啡总点生椰拿铁")
        self.scores = {f"mem_{mid}": None}
        self.cfg.embedding_model = "gemini-embedding-001"
        await self.hub.sync_vectors_once()
        self.assertEqual(self.embed_calls[0]["taskType"], "RETRIEVAL_DOCUMENT")
        res = await self.turn("想喝咖啡")
        self.assertTrue(res["decision"]["used"])
        self.assertEqual(res["decision"]["rejected_count"], 0)
        self.assertIn("生椰拿铁", self.wire.prompts[-1])
        self.assertEqual(self.embed_calls[-1]["taskType"], "RETRIEVAL_QUERY")
        self.assertEqual(self.embed_calls[-1]["content"]["parts"][0]["text"], "想喝咖啡")
