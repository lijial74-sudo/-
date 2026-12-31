"""Unit and HTTP API tests for the per-visitor 2027 New Year easter egg."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite import new_year
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import ASSETS_DIR, WebUIServer


class NewYearTests(unittest.TestCase):
    def test_shanghai_calendar(self) -> None:
        for stamp, expected in (
            ("2026-12-31T15:59:59+00:00", False),
            ("2026-12-31T16:00:00+00:00", True),
            ("2027-06-15T12:00:00+08:00", True),
            ("2027-12-31T15:59:59+00:00", True),
            ("2027-12-31T16:00:00+00:00", False),
        ):
            self.assertEqual(new_year.eligible(datetime.fromisoformat(stamp)), expected)

    def test_register_endpoints_per_visitor_and_cookie_flags(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                assets = Path(tmp) / "assets"
                assets.mkdir()

                app = web.Application()
                new_year.register(app, assets)
                server = TestServer(app)
                await server.start_server()
                try:
                    async with (
                        TestClient(server) as client1,
                        TestClient(server) as client2,
                        TestClient(server) as pub_client,
                        TestClient(server) as fwd_client,
                    ):
                        # Missing header -> 400
                        res = await client1.post("/api/new-year/claim")
                        self.assertEqual(res.status, 400)

                        # Missing soundtrack -> clean 404
                        res = await client1.get("/api/new-year/music")
                        self.assertEqual(res.status, 404)

                        # Present soundtrack -> 200 + private cache
                        (assets / new_year.SOUNDTRACK_FILENAME).write_bytes(b"ID3fake-mp3")
                        res = await client1.get("/api/new-year/music")
                        self.assertEqual(res.status, 200)
                        self.assertEqual(res.headers.get("Cache-Control"), "private, max-age=86400")
                        self.assertEqual(await res.read(), b"ID3fake-mp3")

                        # Outside 2027 -> claimed=False, no cookie set
                        with patch.object(new_year, "eligible", return_value=False):
                            r0 = await client1.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                            self.assertEqual(r0.status, 200)
                            self.assertEqual(r0.headers.get("Cache-Control"), "no-store")
                            self.assertEqual(r0.headers.get("Vary"), "Cookie")
                            self.assertEqual(await r0.json(), {"claimed": False})
                            self.assertNotIn(new_year.SEEN_COOKIE, r0.cookies)

                        # Inside 2027: Client 1 claims once and receives HttpOnly SameSite=Lax cookie
                        with patch.object(new_year, "eligible", return_value=True):
                            r1 = await client1.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                            self.assertEqual(r1.status, 200)
                            self.assertEqual(r1.headers.get("Cache-Control"), "no-store")
                            self.assertEqual(r1.headers.get("Vary"), "Cookie")
                            self.assertEqual(await r1.json(), {"claimed": True})
                            cookie = r1.cookies.get(new_year.SEEN_COOKIE)
                            self.assertIsNotNone(cookie)
                            self.assertEqual(cookie.value, new_year.SEEN_COOKIE_VALUE)
                            self.assertTrue(cookie["httponly"])
                            self.assertEqual(cookie["samesite"], "Lax")
                            self.assertFalse(bool(cookie["secure"]))

                            # Client 1 repeat -> False
                            r1_repeat = await client1.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                            self.assertEqual(r1_repeat.status, 200)
                            self.assertEqual(await r1_repeat.json(), {"claimed": False})

                            # Client 2 (independent browser / cookie jar) on the SAME server -> STILL True!
                            r2 = await client2.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                            self.assertEqual(r2.status, 200)
                            self.assertEqual(await r2.json(), {"claimed": True})
                            r2_repeat = await client2.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                            self.assertEqual(r2_repeat.status, 200)
                            self.assertEqual(await r2_repeat.json(), {"claimed": False})

                            # Public / HTTPS proxy header -> Secure cookie attribute enabled
                            rp = await pub_client.post(
                                "/api/new-year/claim",
                                headers={"X-New-Year": "2027", "X-Dafeiyu-Public": "1"},
                            )
                            self.assertEqual(await rp.json(), {"claimed": True})
                            self.assertTrue(bool(rp.cookies[new_year.SEEN_COOKIE]["secure"]))

                            rf = await fwd_client.post(
                                "/api/new-year/claim",
                                headers={"X-New-Year": "2027", "X-Forwarded-Proto": "https, http"},
                            )
                            self.assertEqual(await rf.json(), {"claimed": True})
                            self.assertTrue(bool(rf.cookies[new_year.SEEN_COOKIE]["secure"]))
                finally:
                    await server.close()

        asyncio.run(run())

    def test_webui_status_ignores_legacy_seen_file_and_isolates_visitors(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runtime = root / "runtime"
                runtime.mkdir(parents=True, exist_ok=True)
                # Leftover global seen file from v0.56.0 must NOT block any visitor
                (runtime / "new-year-2027.seen").touch()

                persona = root / "persona_v2.md"
                src = AppConfig().persona_path
                if not src.is_file():
                    src = src.with_name(f"{src.stem}.example{src.suffix}")
                shutil.copy2(src, persona)
                cfg = AppConfig(
                    db_path=root / "db.sqlite3",
                    runtime_dir=runtime,
                    settings_path=runtime / "settings.json",
                    persona_path=persona,
                    stickers_dir=root / "stickers",
                )
                hub = RuntimeHub(cfg)
                server_obj = WebUIServer(hub)
                test_server = TestServer(server_obj.app)
                await test_server.start_server()
                try:
                    async with TestClient(test_server) as visitor_a, TestClient(test_server) as visitor_b:
                        # Static lazy assets & bundled mp3 are served cleanly
                        for path in ("/assets/new_year.js", "/assets/new_year.css", "/api/new-year/music"):
                            resp = await visitor_a.get(path)
                            self.assertEqual(resp.status, 200, path)

                        # Status exposes no-store + Vary: Cookie + False outside 2027
                        with patch.object(new_year, "eligible", return_value=False):
                            sr = await visitor_a.get("/api/status")
                            self.assertEqual(sr.headers.get("Cache-Control"), "no-store")
                            self.assertEqual(sr.headers.get("Vary"), "Cookie")
                            st = await sr.json()
                            self.assertFalse(st["new_year_2027"])

                        # In 2027: Visitor A sees True -> claims -> Visitor A sees False
                        with patch.object(new_year, "eligible", return_value=True):
                            st_a1 = await (await visitor_a.get("/api/status")).json()
                            self.assertTrue(st_a1["new_year_2027"])

                            claim_a = await visitor_a.post(
                                "/api/new-year/claim",
                                headers={"X-New-Year": "2027"},
                            )
                            self.assertEqual(await claim_a.json(), {"claimed": True})

                            st_a2 = await (await visitor_a.get("/api/status")).json()
                            self.assertFalse(st_a2["new_year_2027"])

                            # Visitor B on the SAME server STILL sees True -> claims -> sees False
                            st_b1 = await (await visitor_b.get("/api/status")).json()
                            self.assertTrue(st_b1["new_year_2027"])

                            claim_b = await visitor_b.post(
                                "/api/new-year/claim",
                                headers={"X-New-Year": "2027"},
                            )
                            self.assertEqual(await claim_b.json(), {"claimed": True})

                            st_b2 = await (await visitor_b.get("/api/status")).json()
                            self.assertFalse(st_b2["new_year_2027"])
                finally:
                    await test_server.close()
                    await hub.close()

        asyncio.run(run())

    def test_index_is_lazy_and_csp_clean(self) -> None:
        index_html = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("new_year.js", index_html)
        self.assertNotIn("new_year.css", index_html)
        self.assertIn('id="replay-new-year"', index_html)

        ny_js = (ASSETS_DIR / "new_year.js").read_text(encoding="utf-8")
        ny_css = (ASSETS_DIR / "new_year.css").read_text(encoding="utf-8")
        for text in (ny_js, ny_css):
            self.assertNotIn("onclick=", text)
            self.assertNotIn(".onclick", text)
            self.assertNotIn(".oninput", text)
            self.assertNotIn("blob:", text)
            self.assertNotIn("createObjectURL", text)
            self.assertNotIn("transition: all", text)
            self.assertNotIn("transition:all", text)
        self.assertNotIn("filter:blur", ny_css)
        self.assertNotIn("filter: blur", ny_css)


if __name__ == "__main__":
    unittest.main()
