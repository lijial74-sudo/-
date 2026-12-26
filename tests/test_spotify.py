import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.integrations.base import IntegrationContext
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer


class SpotifyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.hub = RuntimeHub(AppConfig(runtime_dir=root, db_path=root / 'db.sqlite3',
                                        settings_path=root / 'settings.json'))
        self.mgr = self.hub.integrations
        await self.mgr.install_catalog_plugin("spotify")
        self.plugin = self.mgr._services["spotify"]
        self.mgr.update_service("spotify", config_updates={
            "enabled": True, "client_id": "a" * 32, "playlist_id": "b" * 22,
        })
        self.client = TestClient(TestServer(WebUIServer(self.hub).app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.calls = []
        self.plugin._request = self.fake
        self.owner = IntegrationContext("private", "private:test", True)
        self.group = IntegrationContext("group", "group:test", False)

    async def fake(self, method, url, **opts):
        self.calls.append((method, url, opts))
        if url.endswith("/api/token"):
            return 200, {"access_token": "mock-access", "refresh_token": f"mock-refresh-{len(self.calls)}"}
        self.assertEqual(opts["headers"]["Authorization"], "Bearer mock-access")
        track = {"id": "c" * 22, "type": "track", "name": "测试曲目", "artists": [{"name": "测试歌手"}]}
        if method == "GET":
            if "currently-playing" in url:
                return 200, {"item": track, "is_playing": True}
            return 200, {"items": [{"track": track} if "recently-played" in url else track]}
        return 204, {}

    async def oauth(self, payload, expected=200):
        r = await self.client.post("/api/integrations/spotify/oauth", json=payload)
        self.assertEqual(r.status, expected)
        result = await r.json()
        self.assertNotIn("mock-", json.dumps(result))
        return result

    async def bind(self):
        params = parse_qs(urlsplit((await self.oauth({}))["url"]).query)
        callback = params["redirect_uri"][0] + "?" + urlencode({"code": "demo", "state": params["state"][0]})
        await self.oauth({"callback": callback + "x"}, 400)
        result = await self.oauth({"callback": callback})
        self.assertTrue(result["item"]["configured"])
        verifier = self.calls[-1][2]["data"]["code_verifier"]
        digest = hashlib.sha256(verifier.encode()).digest()
        self.assertEqual(params["code_challenge"], [base64.urlsafe_b64encode(digest).decode().rstrip("=")])
        await self.oauth({"callback": callback}, 400)

    async def run_op(self, action, ctx=None, **params):
        return await self.mgr.execute_op(dict(service="spotify", action=action, params=params), ctx or self.owner)

    async def test_read_privacy_and_refresh(self):
        await self.bind()
        self.plugin.expires = 0
        self.assertFalse((await self.run_op("recent_tracks", self.group)).ok)
        self.assertNotIn("Spotify", (await self.mgr.build_prompt_context(self.group, "test"))[0])
        self.assertEqual(len(self.calls), 1)
        for action in ("now_playing", "recent_tracks", "top_tracks"):
            self.assertIn("测试歌手", (await self.run_op(action)).summary)
        self.assertEqual(self.mgr.secret_store.get_service("spotify")["refresh_token"], "mock-refresh-2")
        self.assertIn("测试曲目", (await self.mgr.build_prompt_context(self.owner, "test"))[0])
        self.mgr.clear_service_secrets("spotify")
        self.assertFalse((await self.run_op("play")).ok)
        self.assertFalse(self.mgr.get_service_summary("spotify")["cached_ambient"])

    async def test_controls_and_library(self):
        await self.bind()
        self.mgr.update_service("spotify", config_updates={"allow_in_group": True})
        for action in ("play", "pause", "next", "previous", "save_track", "add_to_playlist"):
            self.assertEqual((await self.run_op(action, self.group)).error, "owner_only")
            self.assertTrue((await self.run_op(action)).ok)
        self.assertTrue(self.calls[-1][1].endswith("/playlists/" + "b"*22 + "/items"))
        self.assertEqual(self.calls[-1][2]["json"]["uris"], ["spotify:track:" + "c"*22])
        self.assertEqual(self.calls[-3][2]["params"]["uris"], "spotify:track:" + "c"*22)
        self.assertFalse((await self.run_op("save_track", track_id="invalid")).ok)
        self.assertEqual([m for m, _, _ in self.calls[1:5]], ["PUT", "PUT", "POST", "POST"])

    async def test_clear_during_refresh(self):
        await self.bind()
        self.plugin.expires = 0
        started, resume = asyncio.Event(), asyncio.Event()

        async def slow(*args, **kwargs):
            started.set()
            await resume.wait()
            return await self.fake(*args, **kwargs)

        self.plugin._request = slow
        task = asyncio.create_task(self.run_op("now_playing"))
        await asyncio.wait_for(started.wait(), 2)
        self.mgr.clear_service_secrets("spotify")
        resume.set()
        self.assertFalse((await task).ok)
        self.assertFalse(self.mgr.secret_store.get_service("spotify"))

    async def test_http_errors_and_backoff(self):
        from aiohttp import web
        from unittest.mock import patch

        await self.bind()
        statuses = [401, 204, 403, 404, 429]
        paths = []

        async def api(request):
            paths.append(request.path)
            if request.path == "/api/token":
                self.assertEqual((await request.post())["grant_type"], "refresh_token")
                return web.json_response({"access_token": "mock-retry"})
            return web.Response(status=statuses.pop(0), headers={"Retry-After": "30"})

        app = web.Application()
        app.router.add_route("*", "/{rest:.*}", api)
        async with TestServer(app) as server:
            local = str(server.make_url("/")).rstrip("/")
            del self.plugin._request
            with patch.dict(self.plugin._api.__globals__, API=local, ACCOUNTS=local):
                result = await self.run_op("now_playing")
                self.assertTrue(result.ok)
                self.assertIn("没有播放", result.summary)
                self.assertEqual(paths.count("/api/token"), 1)
                self.assertIn("Premium", (await self.run_op("play")).summary)
                self.assertIn("设备", (await self.run_op("next")).summary)
                self.assertIn("频繁", (await self.run_op("pause")).summary)
                self.assertIn("限流", (await self.run_op("pause")).summary)
                self.assertEqual(len(paths), 6)

    async def test_change_client_and_bad_config(self):
        await self.bind()
        for bad in ({"refresh_token": "untrusted"}, {"allow_in_group": "false"}):
            with self.assertRaises(ValueError):
                self.mgr.update_service("spotify", config_updates=bad)
        self.mgr.update_service("spotify", config_updates={"client_id": "b" * 32})
        self.assertFalse(self.mgr.get_service_summary("spotify")["configured"])
        self.assertFalse(self.mgr.secret_store.get_service("spotify"))
