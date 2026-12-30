"""Password and session handling for the HTTPS console."""

import asyncio
import hashlib
import hmac
import html
import ipaddress
import json
import os
import random
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web


LOGIN = "/_login"
COVER_PREFIX = "/_cover/"
COOKIE = "__Host-dafeiyu-session"
SESSION_SECONDS = 12 * 60 * 60
WINDOW_SECONDS = 300

_COVER_DIR = Path(__file__).resolve().parent / "web_assets" / "login_covers"

# slot: (中文时段, 英文副标, 主题底色, 强调色, 按钮渐变1, 按钮渐变2, 桌面背景焦点, 手机背景焦点)
_SCENES = {
    "dawn": ("清晨 · 晨曦海滩", "Dawn Shore", "#1a2538", "#f7cfb0", "#ffe0c2", "#f2b894", "62% 24%", "60% 18%"),
    "day": ("晴朗 · 碧海晴空", "Azure Coast", "#0e2438", "#95e8ee", "#b2f2f4", "#74cde6", "60% 24%", "60% 16%"),
    "sunset": ("黄昏 · 橘子海湾", "Sunset Bay", "#241926", "#f8c08a", "#ffd6a3", "#f0a078", "64% 24%", "62% 18%"),
    "evening": ("入夜 · 提灯月湾", "Moonlit Cove", "#0c1728", "#a6e6e0", "#b6f0e8", "#7ccad6", "64% 24%", "64% 18%"),
    "midnight": ("深夜 · 星海枕梦", "Starlit Dream", "#08111e", "#b0d8ff", "#c4e2ff", "#88b6e8", "46% 32%", "46% 24%"),
}

_ALLOWED_COVERS = frozenset(
    f"login_{slot}{suffix}"
    for slot in _SCENES
    for suffix in ("_pc.jpg", ".jpg", ".mp4")
)


def _cover_asset_path(filename: str) -> Path | None:
    if filename not in _ALLOWED_COVERS:
        return None
    path = _COVER_DIR / filename
    return path if path.is_file() else None


def _current_scene(override: str = "") -> tuple[str, str, str, str, str, str, str, str, str]:
    tz_name = os.environ.get("DAFEIYU_USER_TZ", "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        now = datetime.now(ZoneInfo(tz_name))
    except Exception:
        now = datetime.now()
    if override in _SCENES:
        slot = override
    else:
        hour = now.hour
        if 5 <= hour < 9:
            slot = "dawn"
        elif 9 <= hour < 17:
            slot = "day"
        elif 17 <= hour < 20:
            slot = "sunset"
        else:
            slot = "evening"
    label, en_title, bg1, accent, btn1, btn2, pos_desktop, pos_mobile = _SCENES[slot]
    clock = now.strftime("%H:%M")
    return slot, f"{label} · {clock}", en_title, bg1, accent, btn1, btn2, pos_desktop, pos_mobile


LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="__BG1__">
<title>登录 · 大肥鱼 Lite 控制台</title>
<style>
  :root { color-scheme: dark; --accent: __ACCENT__; --muted: rgba(232, 244, 248, 0.82); --ease: cubic-bezier(0.23, 1, 0.32, 1); }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { height: 100%; margin: 0; }
  body {
    position: relative;
    min-height: 100vh;
    min-height: 100dvh;
    display: flex;
    align-items: center;
    justify-content: flex-start;
    padding: max(24px, env(safe-area-inset-top)) clamp(20px, 6vw, 84px) max(24px, env(safe-area-inset-bottom));
    color: #f3fafa;
    background: __BG1__;
    font: 14px/1.6 "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    overflow-x: hidden;
  }
  .bg-cover {
    position: fixed;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    object-position: __POS_DESKTOP__;
    z-index: -2;
  }
  .bg-video { z-index: -2; pointer-events: none; }
  .bg-scrim {
    position: fixed;
    inset: 0;
    z-index: -1;
    background:
      linear-gradient(100deg, rgba(7, 15, 25, 0.56) 0%, rgba(7, 15, 25, 0.22) 42%, rgba(7, 15, 25, 0.04) 100%),
      linear-gradient(to top, rgba(7, 15, 25, 0.38) 0%, transparent 38%);
  }
  .top-pill {
    position: fixed;
    top: max(14px, env(safe-area-inset-top));
    left: max(16px, env(safe-area-inset-left));
    z-index: 2;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 6px 13px;
    border-radius: 999px;
    background: rgba(10, 20, 32, 0.42);
    border: 1px solid rgba(255, 255, 255, 0.22);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    color: #f2fbfb;
    font-size: 13px;
    font-weight: 600;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.2);
  }
  .top-pill svg { width: 20px; height: 20px; flex-shrink: 0; }
  .top-pill .sep { opacity: 0.45; }
  .top-pill .scene { color: var(--accent); font-size: 12px; font-weight: 500; }
  main {
    position: relative;
    z-index: 1;
    width: min(410px, 100%);
    padding: 32px 30px;
    border-radius: 24px;
    border: 1px solid rgba(255, 255, 255, 0.22);
    background: rgba(11, 22, 34, 0.48);
    backdrop-filter: blur(18px) saturate(130%);
    -webkit-backdrop-filter: blur(18px) saturate(130%);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.2), 0 24px 70px rgba(3, 10, 18, 0.45);
  }
  .en-sub {
    display: inline-block;
    font: 600 11px/1.3 Consolas, monospace;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--accent);
    margin-bottom: 6px;
  }
  h1 { margin: 0; font-size: 26px; font-weight: 680; text-shadow: 0 2px 10px rgba(0, 0, 0, 0.25); }
  .sub { color: var(--muted); margin: 4px 0 22px; font-size: 13px; }
  form { display: flex; flex-direction: column; min-width: 0; }
  label { font-size: 13px; color: #e4f1f5; margin-bottom: 7px; font-weight: 500; }
  input, button { border-radius: 12px; font: inherit; }
  input {
    width: 100%;
    padding: 13px 14px;
    background: rgba(8, 18, 28, 0.56);
    border: 1px solid rgba(255, 255, 255, 0.22);
    color: #fff;
    font-size: 16px;
    outline: none;
    transition: border-color 140ms var(--ease), box-shadow 140ms var(--ease), background 140ms var(--ease);
  }
  input::placeholder { color: rgba(215, 232, 238, 0.55); }
  input:focus {
    border-color: var(--accent);
    background: rgba(8, 18, 28, 0.72);
    box-shadow: 0 0 0 3px rgba(161, 233, 216, 0.22);
  }
  button {
    display: flex;
    align-items: center;
    justify-content: space-between;
    width: 100%;
    margin-top: 16px;
    padding: 13px 18px;
    color: #0e222a;
    border: 0;
    background: linear-gradient(110deg, __BTN1__, __BTN2__);
    cursor: pointer;
    font-weight: 680;
    touch-action: manipulation;
    box-shadow: 0 10px 26px rgba(0, 0, 0, 0.24);
    transition: transform 140ms var(--ease), filter 140ms var(--ease);
  }
  button svg { width: 18px; height: 18px; }
  button:active { transform: scale(.97); }
  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 4px; }
  .feedback {
    color: #ffd0cf;
    background: rgba(110, 32, 42, 0.58);
    border: 1px solid rgba(255, 160, 165, 0.45);
    border-radius: 10px;
    padding: 9px 12px;
    margin: 0 0 14px;
    font-size: 13px;
  }
  @media (hover: hover) and (pointer: fine) { button:hover { filter: brightness(1.06); } }
  @media (max-width: 680px) {
    body {
      align-items: flex-end;
      justify-content: center;
      padding: max(14px, env(safe-area-inset-top)) 16px max(22px, env(safe-area-inset-bottom));
    }
    .bg-cover { object-position: __POS_MOBILE__; }
    .bg-scrim {
      background:
        linear-gradient(to bottom, rgba(7, 15, 25, 0.16) 0%, transparent 32%, rgba(7, 15, 25, 0.3) 58%, rgba(7, 15, 25, 0.68) 100%);
    }
    .top-pill { top: max(10px, env(safe-area-inset-top)); left: 12px; padding: 5px 11px; font-size: 11px; gap: 6px; }
    .top-pill svg { width: 17px; height: 17px; }
    .top-pill .scene { font-size: 11px; }
    main {
      width: 100%;
      max-width: 420px;
      padding: 22px 20px;
      border-radius: 22px;
      background: rgba(11, 22, 34, 0.44);
    }
    h1 { font-size: 22px; }
    .sub { margin-bottom: 14px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; transition: none !important; }
    .bg-video { display: none; }
  }
</style>
</head>
<body>
__COVER_TAG__
<div class="bg-scrim" aria-hidden="true"></div>
<header class="top-pill">
  <svg viewBox="0 0 48 48" fill="none" aria-hidden="true">
    <path d="M5 25c5-9 16-14 25-10 3 1 6 4 9 3 1-4 3-7 7-8 0 5-1 9-5 12 2 3 2 6 1 9-4-1-6-4-7-6-4 7-14 12-22 9-4-1-7-4-8-9Z" fill="#9af1e8"/>
    <path d="M7 27c6 3 13 1 17-3-2 5-7 8-13 8m12-5c2 1 6 4 5 9-3-1-6-3-8-6" fill="#318bb1"/>
    <path d="m15 5 1.4 3.6L20 10l-3.6 1.4L15 15l-1.4-3.6L10 10l3.6-1.4Z" fill="#efce91"/>
    <circle cx="13" cy="24" r="1.35" fill="#123445"/>
  </svg>
  <span>大肥鱼 Lite</span>
  <span class="sep">·</span>
  <span class="scene">__SCENE_LABEL__</span>
</header>
<main>
  <span class="en-sub" lang="en">__SCENE_EN__</span>
  <h1>登录控制台</h1>
  <p class="sub">使用访问密码进入大肥鱼的工作台。</p>
  <form method="post" action="/_login">
    __FEEDBACK__
    <label for="password">访问密码</label>
    <input id="password" name="password" type="password" autocomplete="current-password" maxlength="256" placeholder="输入控制台密码" required autofocus>
    <button type="submit">进入控制台<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 12h15m-6-6 6 6-6 6"/></svg></button>
  </form>
</main>
</body>
</html>"""


def password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)


class ConsoleAuth:
    def __init__(self) -> None:
        credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        self.credential = None
        if credential_dir:
            path = Path(credential_dir) / "dafeiyu-web-auth"
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                self.credential = tuple(bytes.fromhex(data[key]) for key in ("salt", "digest", "session_key"))
        self.attempts: deque[tuple[float, str]] = deque()
        self.verify_lock = asyncio.Lock()

    def valid_session(self, token: str) -> bool:
        if not self.credential or len(token) > 100:
            return False
        expiry, _, signature = token.partition(".")
        if not expiry.isascii() or not expiry.isdigit() or int(expiry) <= time.time():
            return False
        expected = hmac.digest(self.credential[2], expiry.encode(), "sha256").hex()
        return hmac.compare_digest(signature.encode(), expected.encode())

    @staticmethod
    def serve_cover(request: web.Request) -> web.StreamResponse:
        if request.method not in ("GET", "HEAD"):
            raise web.HTTPMethodNotAllowed(request.method, ("GET", "HEAD"))
        name = request.path[len(COVER_PREFIX):]
        path = _cover_asset_path(name)
        if path is None:
            raise web.HTTPNotFound()
        resp = web.FileResponse(path)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @staticmethod
    def login_page(feedback: str = "", *, status: int = 200, scene_override: str = "") -> web.Response:
        slot, scene_label, scene_en, bg1, accent, btn1, btn2, pos_desktop, pos_mobile = _current_scene(scene_override)
        media_slot = slot
        img_name = f"login_{media_slot}_pc.jpg" if _cover_asset_path(f"login_{media_slot}_pc.jpg") else f"login_{media_slot}.jpg"
        vid_name = f"login_{media_slot}.mp4"
        if _cover_asset_path(img_name) is None and _cover_asset_path(vid_name) is None and media_slot != "evening":
            # 无独立封面素材的时段（如 ?scene=midnight）自动回退入夜海湾素材
            media_slot = "evening"
            img_name = f"login_{media_slot}_pc.jpg" if _cover_asset_path(f"login_{media_slot}_pc.jpg") else f"login_{media_slot}.jpg"
            vid_name = f"login_{media_slot}.mp4"
        has_img = _cover_asset_path(img_name) is not None
        has_vid = _cover_asset_path(vid_name) is not None

        parts: list[str] = []
        if has_img:
            parts.append(f'<img class="bg-cover" src="{COVER_PREFIX}{img_name}" alt="">')
        if has_vid:
            poster_attr = f' poster="{COVER_PREFIX}{img_name}"' if has_img else ""
            parts.append(
                f'<video class="bg-cover bg-video" src="{COVER_PREFIX}{vid_name}"{poster_attr} '
                f'autoplay muted loop playsinline preload="auto" aria-hidden="true"></video>'
            )
        cover_tag = "\n".join(parts)
        message = f'<p class="feedback" role="alert">{html.escape(feedback)}</p>' if feedback else ""
        page_html = (
            LOGIN_PAGE
            .replace("__COVER_TAG__", cover_tag)
            .replace("__SCENE_LABEL__", html.escape(scene_label))
            .replace("__SCENE_EN__", html.escape(scene_en))
            .replace("__BG1__", bg1)
            .replace("__ACCENT__", accent)
            .replace("__BTN1__", btn1)
            .replace("__BTN2__", btn2)
            .replace("__POS_DESKTOP__", pos_desktop)
            .replace("__POS_MOBILE__", pos_mobile)
            .replace("__FEEDBACK__", message)
        )
        result = web.Response(
            text=page_html,
            content_type="text/html", charset="utf-8", status=status,
        )
        if status == 429:
            result.headers["Retry-After"] = str(WINDOW_SECONDS)
        return result

    async def login(self, request: web.Request) -> web.StreamResponse:
        if self.valid_session(request.cookies.get(COOKIE, "")):
            raise web.HTTPSeeOther("/")
        scene_override = request.query.get("scene", "").strip().lower()
        if request.method == "GET":
            return self.login_page(scene_override=scene_override)
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, ("GET", "POST"))
        if request.content_type != "application/x-www-form-urlencoded":
            raise web.HTTPUnsupportedMediaType()
        if request.content_length is None or request.content_length > 2048:
            raise web.HTTPRequestEntityTooLarge(max_size=2048, actual_size=request.content_length or 0)
        password = (await request.post()).get("password", "")
        if not isinstance(password, str) or not 0 < len(password) <= 256:
            return self.login_page("请输入访问密码。", status=400, scene_override=scene_override)
        try:
            address = str(ipaddress.ip_address(request.headers.get("X-Dafeiyu-Client-IP", "")))
        except ValueError:
            raise web.HTTPForbidden() from None
        async with self.verify_lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0][0] <= now - WINDOW_SECONDS:
                self.attempts.popleft()
            if len(self.attempts) >= 30 or sum(ip == address for _, ip in self.attempts) >= 5:
                return self.login_page("尝试次数过多，请五分钟后再试。", status=429, scene_override=scene_override)
            salt, expected, session_key = self.credential
            actual = await asyncio.to_thread(password_digest, password, salt)
            if not hmac.compare_digest(actual, expected):
                self.attempts.append((now, address))
                return self.login_page("密码错误。", status=401, scene_override=scene_override)
            self.attempts = deque(item for item in self.attempts if item[1] != address)

        expiry = str(int(time.time()) + SESSION_SECONDS)
        signature = hmac.digest(session_key, expiry.encode(), "sha256").hex()
        result = web.HTTPSeeOther("/")
        result.set_cookie(
            COOKIE, f"{expiry}.{signature}", max_age=SESSION_SECONDS,
            secure=True, httponly=True, samesite="Strict", path="/",
        )
        raise result

    def middleware(self):
        @web.middleware
        async def authenticate(request, handler):
            if request.headers.get("X-Dafeiyu-Public") != "1":
                return await handler(request)
            if not self.credential:
                raise web.HTTPServiceUnavailable(text="控制台认证尚未配置。")
            if request.path.startswith(COVER_PREFIX):
                return self.serve_cover(request)
            if request.path == LOGIN:
                return await self.login(request)
            if not self.valid_session(request.cookies.get(COOKIE, "")):
                if request.path == "/" and request.method == "GET":
                    raise web.HTTPSeeOther(LOGIN)
                raise web.HTTPUnauthorized(text="请登录控制台。")
            return await handler(request)
        return authenticate
