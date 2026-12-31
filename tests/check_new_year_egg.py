"""Playwright E2E checks for the 2027 New Year easter egg (lazy load, per-visitor triggers, perf, restore, mobile)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from check_private_console import exercise_fixture
from console_browser import chromium_path, fixture_env, run_console_check
from dafeiyu_lite import new_year


async def exercise(browser, server: TestServer, hub, _output) -> None:
    base = str(server.make_url("/")).rstrip("/")
    errors: list[str] = []

    def attach_guards(page):
        page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
        page.on(
            "response",
            lambda res: errors.append(f"http.{res.status}: {res.url}")
            if res.status >= 400 and not res.url.endswith("/favicon.ico")
            else None,
        )
        page.on(
            "console",
            lambda msg: errors.append(f"console.{msg.type}: {msg.text} ({msg.location.get('url', '')})")
            if msg.type == "error" and not str(msg.location.get("url", "")).endswith("/favicon.ico")
            else None,
        )

    # 1. Idle load outside 2027: ZERO fetches for new_year assets/endpoints
    with patch.object(new_year, "eligible", return_value=False):
        ctx = await browser.new_context(viewport={"width": 1360, "height": 900})
        try:
            seen_urls: list[str] = []
            page = await ctx.new_page()
            page.set_default_timeout(12000)
            attach_guards(page)
            page.on("request", lambda req: seen_urls.append(req.url))

            await page.goto(base + "/#overview")
            await page.locator("#kpi-model").wait_for()
            await page.wait_for_timeout(400)

            ny_reqs = [u for u in seen_urls if "new_year" in u or "new-year" in u]
            assert not ny_reqs, f"Idle page must not fetch New Year assets: {ny_reqs}"
            assert await page.locator("#new-year-invite").count() == 0
            assert await page.locator("#magic").count() == 0
            assert await page.locator("#new-year-script").count() == 0
            assert await page.locator("#new-year-style").count() == 0
        finally:
            await ctx.close()

    # 2. Beijing 2027 multi-visitor first-open invite (per-browser cookie + localStorage dedup)
    with patch.object(new_year, "eligible", return_value=True):
        # Even if a legacy seen file exists on disk, neither visitor is blocked
        (hub.config.runtime_dir / "new-year-2027.seen").touch()

        ctx_a = await browser.new_context(viewport={"width": 1360, "height": 900})
        ctx_b = await browser.new_context(viewport={"width": 1360, "height": 900})
        try:
            page_a = await ctx_a.new_page()
            page_a.set_default_timeout(12000)
            attach_guards(page_a)

            await page_a.goto(base + "/#overview")
            invite_a = page_a.locator("#new-year-invite")
            await invite_a.wait_for(state="visible")
            invite_text = await invite_a.inner_text()
            assert "新年快乐" in invite_text and "43 秒" in invite_text, invite_text

            # Click "有声播放" from invite banner, verify playback starts, then skip
            await invite_a.locator('[data-ny-action="play"]').click()
            await invite_a.wait_for(state="detached")
            await page_a.locator("#magic #desk").wait_for(state="visible")
            await page_a.locator("#magic #skip").click()
            await page_a.locator("#magic").wait_for(state="detached")

            # Reload Visitor A: no re-claim and no repeat invite
            claim_calls_a: list[str] = []
            page_a.on(
                "request",
                lambda req: claim_calls_a.append(req.url) if "/api/new-year/claim" in req.url else None,
            )
            await page_a.reload()
            await page_a.locator("#kpi-model").wait_for()
            await page_a.wait_for_timeout(400)
            assert not claim_calls_a, f"Visitor A reload should not re-call claim: {claim_calls_a}"
            assert await page_a.locator("#new-year-invite").count() == 0

            # Clear cookies on Visitor A (localStorage remains): still no re-claim and no repeat invite
            await ctx_a.clear_cookies()
            await page_a.reload()
            await page_a.locator("#kpi-model").wait_for()
            await page_a.wait_for_timeout(400)
            assert not claim_calls_a, f"Visitor A with localStorage should not re-call claim after clearing cookies: {claim_calls_a}"
            assert await page_a.locator("#new-year-invite").count() == 0

            # Visitor B (separate browser/context/IP) on the SAME server STILL receives the invite!
            page_b = await ctx_b.new_page()
            page_b.set_default_timeout(12000)
            attach_guards(page_b)

            await page_b.goto(base + "/#overview")
            invite_b = page_b.locator("#new-year-invite")
            await invite_b.wait_for(state="visible")
            await invite_b.locator('[data-ny-action="skip"]').click()
            await invite_b.wait_for(state="detached")

            claim_calls_b: list[str] = []
            page_b.on(
                "request",
                lambda req: claim_calls_b.append(req.url) if "/api/new-year/claim" in req.url else None,
            )
            await page_b.reload()
            await page_b.locator("#kpi-model").wait_for()
            await page_b.wait_for_timeout(400)
            assert not claim_calls_b, f"Visitor B reload should not re-call claim: {claim_calls_b}"
            assert await page_b.locator("#new-year-invite").count() == 0
        finally:
            await ctx_a.close()
            await ctx_b.close()

    # 3. Manual triggers + progressive video loading + pause/scrub/skip + exact restore
    with patch.object(new_year, "eligible", return_value=False):
        ctx = await browser.new_context(viewport={"width": 1360, "height": 900})
        try:
            page = await ctx.new_page()
            page.set_default_timeout(12000)
            attach_guards(page)

            # 3a. Trigger 2: Changelog replay button + scroll & focus restore
            await page.goto(base + "/#changelog")
            await page.locator("#tab-changelog.active").wait_for()
            await page.locator("#replay-new-year").wait_for(state="visible")
            await page.evaluate("window.scrollTo(0, 220)")
            before_y = await page.evaluate("window.scrollY")

            await page.locator("#replay-new-year").click()
            await page.locator("#magic #desk").wait_for(state="visible")
            assert await page.evaluate("document.documentElement.classList.contains('new-year-playing')")

            # Progressive video loading: only initial 2 clips at t=0 (not all 6!)
            initial_vids = await page.locator("#starpet video").count()
            assert initial_vids == 2, f"Expected 2 progressive opening clips, got {initial_vids}"

            # Pause & resume toggle
            pause_btn = page.locator("#magic #pause")
            assert await pause_btn.inner_text() == "暂停"
            await pause_btn.click()
            assert await pause_btn.inner_text() == "继续"

            # Scrub to 30.0s -> lazy-loads work_celebrate, reveals #newtitle and 2027 tiles
            await page.locator("#magic #scrub").evaluate("""el => {
              el.value = '30';
              el.dispatchEvent(new Event('input', { bubbles: true }));
            }""")
            await page.wait_for_timeout(100)
            digits = await page.locator("#goods .yearTile").evaluate_all(
                "els => els.map(e => e.dataset.digit).join('')"
            )
            assert digits == "2027", f"Expected 2027 year tiles at t=30s, got {digits!r}"
            assert await page.locator("#newtitle").is_visible()
            scrub_vids = await page.locator("#starpet video").count()
            assert scrub_vids == 6, f"Expected all 6 clips loaded by t=30s scrub, got {scrub_vids}"

            # Skip and verify full DOM / tab / scroll / focus restore
            await page.locator("#magic #skip").click()
            await page.locator("#magic").wait_for(state="detached")
            assert not await page.evaluate("document.documentElement.classList.contains('new-year-playing')")
            assert await page.locator(".moving, .yearTile").count() == 0
            assert await page.locator("#tab-changelog.active").count() == 1
            after_y = await page.evaluate("window.scrollY")
            assert abs(after_y - before_y) <= 2, f"Scroll mismatch: before={before_y}, after={after_y}"
            focused_id = await page.evaluate("document.activeElement?.id || ''")
            assert focused_id == "replay-new-year", f"Focus not restored: {focused_id!r}"

            # 3b. Trigger 3: Quick-Nav command palette search + Escape close
            await page.locator("#btn-quick-nav").click()
            await page.locator("#quick-nav[open]").wait_for()
            await page.locator("#quick-query").fill("彩蛋")
            option = page.locator("#quick-results [role='option']", has_text="2027 新年彩蛋")
            await option.wait_for(state="visible")
            await option.click()
            await page.locator("#magic #desk").wait_for(state="visible")
            assert await page.locator("#quick-nav[open]").count() == 0
            await page.keyboard.press("Escape")
            await page.locator("#magic").wait_for(state="detached")

            # 3c. Trigger 4: 5x rapid taps on mascot (#hero-stool-anchor / #pet-actor) within 3s; drag >8px ignored
            await page.locator('.nav-item[data-tab="overview"]').first.click()
            await page.locator("#tab-overview.active").wait_for()
            pet_target = page.locator("#hero-stool-anchor")
            box = await pet_target.bounding_box()
            assert box, "Expected #hero-stool-anchor to have bounding box on overview"
            cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

            # Dragging (> 8px) must NOT count as clicks
            await page.mouse.move(cx, cy)
            await page.mouse.down()
            await page.mouse.move(cx + 30, cy + 20, steps=4)
            await page.mouse.up()
            await page.wait_for_timeout(120)
            assert await page.locator("#magic").count() == 0

            # Now rapidly tap 大肥鱼 5 times within 3.0s
            for step in range(1, 6):
                await page.mouse.click(cx, cy)
                if step == 3:
                    await page.locator("#toast-stack").get_by_text("大肥鱼好像在憋什么惊喜…（再点 2 次）").wait_for()
                elif step == 4:
                    await page.locator("#toast-stack").get_by_text("大肥鱼好像在憋什么惊喜…（再点 1 次）").wait_for()
            await page.locator("#magic #desk").wait_for(state="visible")
            await page.locator("#magic #skip").click()
            await page.locator("#magic").wait_for(state="detached")

            # Also verify 5x rapid clicks on .topbar .logotype triggers it
            logo = page.locator(".topbar .logotype")
            for _ in range(5):
                await logo.click()
            await page.locator("#magic #desk").wait_for(state="visible")
            await page.locator("#magic #skip").click()
            await page.locator("#magic").wait_for(state="detached")
        finally:
            await ctx.close()

    # 4. Mobile 390px + dark theme resilience
    with patch.object(new_year, "eligible", return_value=False):
        ctx = await browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark")
        try:
            page = await ctx.new_page()
            page.set_default_timeout(12000)
            attach_guards(page)

            await page.goto(base + "/#changelog")
            await page.evaluate("document.documentElement.dataset.theme = 'dark'")
            await page.locator("#tab-changelog.active").wait_for()
            extra_idle = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
            assert extra_idle <= 1, f"Changelog mobile overflow: {extra_idle}"

            await page.locator("#replay-new-year").click()
            await page.locator("#magic #desk").wait_for(state="visible")
            for sec in ("10", "30"):
                await page.locator("#magic #scrub").evaluate(
                    """(el, val) => {
                      el.value = val;
                      el.dispatchEvent(new Event('input', { bubbles: true }));
                    }""",
                    sec,
                )
                await page.wait_for_timeout(80)
                extra_play = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
                assert extra_play <= 1, f"Mobile playback overflow at t={sec}: {extra_play}"

            desk_box = await page.locator("#magic #desk").bounding_box()
            assert desk_box and desk_box["x"] >= 0 and desk_box["x"] + desk_box["width"] <= 391, desk_box

            await page.locator("#magic #skip").click()
            await page.locator("#magic").wait_for(state="detached")
            assert await page.locator("#tab-changelog.active").count() == 1
        finally:
            await ctx.close()

    assert not errors, errors
    print("PASS NewYear 2027 E2E: idle zero-fetch, multi-visitor independent invite, localStorage dedup, all 4 triggers, progressive clips, scrub/restore, mobile 390px dark")


async def main(tmp: str) -> None:
    root = Path(tmp)
    extensions = root / "extensions"
    extensions.mkdir(exist_ok=True)
    catalog = Path(__file__).resolve().parents[1] / "extensions/catalog.json"
    (extensions / "catalog.json").write_bytes(catalog.read_bytes())

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=chromium_path(),
            args=["--disable-background-networking", "--autoplay-policy=no-user-gesture-required"],
        )
        try:
            env = dict(fixture_env(tmp), CREDENTIALS_DIRECTORY=tmp)
            with patch("check_private_console.fixture_env", return_value=env):
                await exercise_fixture(tmp, browser, exercise, None)
        finally:
            await browser.close()


if __name__ == "__main__":
    run_console_check(main)
