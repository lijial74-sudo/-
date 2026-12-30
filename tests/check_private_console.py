"""离线私聊日记端到端检查。用临时 SQLite 和回环 HTTP，浏览器禁止访问外网。"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from console_browser import chromium_path, fixture_env, run_console_check

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer


async def check_sizes(page, output, view):
    for width in (1440, 1180, 1024, 901, 768, 390, 320):
        await page.set_viewport_size({"width": width, "height": 930})
        await page.evaluate("window.scrollTo(0, 0)")
        issues = await page.evaluate("""() => {
            const main = document.querySelector('#tab-notebook');
            const problems = [...main.querySelectorAll('*')].filter(e =>
                e.clientWidth && e.scrollWidth > e.clientWidth + 2 && getComputedStyle(e).overflowX === 'visible'
            ).map(e=>e.id || e.className);
            if (document.documentElement.scrollWidth > innerWidth + 2) problems.push('document');
            return problems;
        }""")
        assert not issues, (width, issues)
        if width <= 900:
            await page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight / 2)")
            assert await page.locator("#pet-actor").is_hidden()
            assert await page.locator("#dock-stool").is_hidden()
            assert await page.locator("#integration-drawer").is_hidden()
            assert await page.locator("#sidebar").is_hidden()
            await page.evaluate("window.scrollTo(0, 0)")
        if output and width in (1440, 390):
            await page.screenshot(path=str(output / f"{view}{width}.png"), full_page=True)
    await page.set_viewport_size({"width": 1440, "height": 930})


async def exercise(browser, server, hub, output=None):
    base = str(server.make_url("/"))
    page = await browser.new_page(reduced_motion="reduce", device_scale_factor=0.75, viewport={"width": 1440, "height": 930})
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(4000)

    async def local_only(route):
        if route.request.url.startswith(base):
            await route.continue_()
        else:
            await route.abort()

    await page.route("**/*", local_only)
    await page.goto(base + "#notebook")
    await page.wait_for_selector("#book-title")
    assert await page.locator('.nav-item[data-tab="notebook"]').inner_text() == "日记"
    assert "当日日记" in await page.locator(".book-diary .card-title").inner_text()
    assert "想和你" in await page.inner_text("#book-title")
    await page.click("#book-generate")
    await page.wait_for_selector("#book-story-wrap:not([hidden])")
    assert await page.locator("#book-story-body p").count() >= 1
    assert await page.inner_text("#book-generate") == "重新写一篇"
    assert await page.is_visible("#book-quotes-head")
    await page.fill("#book-term", "充电")
    await page.fill("#book-meaning", "去公园散步")
    await page.click("#book-submit")
    await page.get_by_text("去公园散步", exact=True).wait_for()
    await page.locator("#book-words").get_by_text("修改", exact=True).first.click()
    await page.fill("#book-meaning", "在楼下散步")
    await page.click("#book-submit")
    await page.get_by_text("在楼下散步", exact=True).wait_for()
    assert "在楼下散步" in hub.notebook.vocabulary("private:fixture", "充电").note
    await page.fill("#book-term", "草稿不能丢")
    await page.click("#book-refresh")
    await page.wait_for_load_state("networkidle")
    assert await page.input_value("#book-term") == "草稿不能丢"
    await page.fill("#book-term", "")
    assert await page.locator("#book-lines .book-line").count() == 3
    await page.evaluate("document.querySelector('#book-meaning').blur()")
    await check_sizes(page, output, "notebook")
    await page.select_option("#book-kind", "phrase")
    assert not await page.is_visible("#book-meaning")
    await page.locator("#book-lines button").first.click()
    await page.click("#btn-confirm-ok")
    await page.wait_for_function("document.querySelectorAll('#book-lines .book-line').length===2")
    await page.focus("#book-notes-tab")
    await page.keyboard.press("ArrowRight")
    await page.wait_for_selector("#task-value")
    assert await page.is_disabled("#task-push")
    assert "尚未确认" in await page.inner_text("#task-mode")
    assert not await page.is_checked("#task-care")
    await page.check("#task-care")
    await page.wait_for_function("document.querySelector('#task-feedback').textContent.includes('已保存')")

    async def settled():
        await page.wait_for_function("!document.querySelector('#task-content').inert")

    await settled()
    await page.get_by_role("button", name="工作日八点提醒我打卡").click()
    await page.click("#task-submit")
    await page.locator("#task-list").get_by_text("打卡", exact=True).wait_for()
    await settled()
    actions = page.locator("#task-list")
    await actions.get_by_text("修改", exact=True).first.click()
    assert await page.input_value("#task-value") == "工作日08:00 打卡"
    await page.fill("#task-value", "每周四下午两点 买奶茶")
    await page.click("#task-submit")
    await actions.get_by_text("买奶茶", exact=True).wait_for()
    await settled()
    await actions.get_by_text("推迟 10 分钟", exact=True).first.click()
    await page.wait_for_function("document.querySelector('#task-feedback').textContent.includes('已推迟')")
    await settled()
    assert "14:10" in await actions.inner_text()
    await actions.get_by_text("跳过本次", exact=True).click()
    await page.wait_for_function("document.querySelector('#task-feedback').textContent.includes('已跳过')")
    await settled()
    assert "14:00" in await actions.inner_text()
    for text in ("明天8点提醒我取快递", "明晚七点问问我面试怎么样", "明天9点提醒我" + "海风" * 39):
        await page.fill("#task-value", text)
        await page.click("#task-submit")
        await settled()
    assert await actions.locator(".task-item").count() == 4
    await check_sizes(page, output, "reminders")
    await page.set_viewport_size({"width": 390, "height": 820})
    await page.click("#btn-mobile-menu")
    await page.wait_for_selector("#sidebar.open")
    await page.locator("#sidebar .nav-item[data-tab=notebook]").click()
    await page.wait_for_selector("#sidebar", state="hidden")
    await page.set_viewport_size({"width": 1440, "height": 930})
    await actions.get_by_text("取消", exact=True).first.click()
    await page.click("#btn-confirm-ok")
    await page.wait_for_function("document.querySelectorAll('#task-list .task-item').length===3")
    await settled()
    await page.click("#task-history")
    await actions.get_by_text("删除记录").click()
    await page.click("#btn-confirm-ok")
    await actions.get_by_text("还没有已结束的提醒").wait_for()
    await page.click("#book-notes-tab")
    await page.wait_for_selector("#book-form")
    assert not errors, errors
    await page.close()


async def main(tmp, output=None, *, exercise=exercise):
    # 先让 Playwright 创建一次性浏览器配置，再单独隔离应用的环境变量。
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chromium_path())
        try:
            await exercise_fixture(tmp, browser, exercise, output)
        finally:
            await browser.close()


async def exercise_fixture(tmp, browser, exercise, output):
    with patch.dict(os.environ, fixture_env(tmp), clear=True):
        root = Path(tmp)
        (root / "persona_v2.example.md").write_bytes(
            (Path(__file__).resolve().parents[1] / "data/persona_v2.example.md").read_bytes()
        )
        hub = RuntimeHub(AppConfig(
            persona_path=root / "persona_v2.md", persona_backup_dir=root / "persona_backups",
            runtime_dir=root, db_path=root / "fixture.db", settings_path=root / "settings.json",
            stickers_manifest_path=root / "empty.json", stickers_dir=root / "stickers",
            extensions_local_dir=root / "extensions", embedding_enabled=False, decision_enabled=False,
            agy_bin=None, codex_bin=None, agy_sandbox_dir=root / "agy", codex_sandbox_dir=root / "codex",
        ), load_persisted=False)
        try:
            book = hub.notebook
            for kind, term, meaning in [("nickname", "小岚", ""), ("phrase", "稳稳拿下", ""), ("term", "小岛", "常去的图书馆")]:
                book.change(dict(op="save", kind=kind, term=term, meaning=meaning), from_chat=True)
            for day in range(8, 15):
                for hm, text in (("07:15", "清早绕着湖跑了一圈，风很轻。"), ("14:32", "终于看到了今年第一场雪！"),
                                 ("21:05", "晚上想给奶盖换个暖一点的垫子。")):
                    hub.store.append_turn("private:fixture", role="user", sender_id="fixture", content=text,
                                          diary_stamp=(f"2026-12-{day:02d}", hm))
            async with TestServer(WebUIServer(hub).app) as server:
                await exercise(browser, server, hub, output)
        finally:
            await hub.close()


if __name__ == "__main__":
    run_console_check(main, Path(sys.argv[1]) if len(sys.argv) > 1 else None)
