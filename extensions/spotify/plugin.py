"""Spotify Web API metadata and remote control. No audio is downloaded."""
import asyncio
import base64
import hashlib
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp

from dafeiyu_lite.integrations.base import (
    ActionResult, ActionSpec, BaseIntegration, PERMISSION_OWNER_WRITE, PERMISSION_PERSONAL_READ,
)

REDIRECT = "http://127.0.0.1:43819/callback"
ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
SCOPES = ("user-read-currently-playing user-read-recently-played user-top-read "
          "user-modify-playback-state user-library-modify playlist-modify-private playlist-modify-public")
CONTROLS = {"play": ("PUT", "play", "继续播放"), "pause": ("PUT", "pause", "暂停"),
            "next": ("POST", "next", "下一首"), "previous": ("POST", "previous", "上一首")}


def track_label(item):
    artists = "、".join(a["name"] for a in item.get("artists", []) if a.get("name"))
    return " ".join(f"{item.get('name') or '未知曲目'} · {artists}".split())[:120]


def resource_id(value, kind):
    match = re.fullmatch(rf"(?:spotify:{kind}:|https://open\.spotify\.com/{kind}/)?([A-Za-z0-9]{{22}})(?:\?[^\s]*)?", str(value).strip())
    if not match:
        raise ValueError("请提供有效的 Spotify " + ("歌单" if kind == "playlist" else "曲目") + " ID 或分享链接")
    return match[1]


class SpotifyIntegration(BaseIntegration):
    service_id = "spotify"
    display_name = "Spotify"
    auth_mode = "oauth2"
    region = "global"
    category = "media"
    description = "感知正在播放，查看最近收听与常听歌曲，遥控播放、收藏或加入歌单。"

    def __init__(self):
        self.lock = asyncio.Lock()
        self.retry_at = 0
        self.reset_auth()

    def reset_auth(self):
        self.pending = None
        self.token = ""
        self.expires = 0
        self.line = ""
        self.checked = -float("inf")
        self.generation = object()

    def bind_oauth(self, read, save):
        self.read = read
        self.save = save

    def default_config(self):
        return {**super().default_config(), "client_id": "", "playlist_id": ""}

    def config_schema(self):
        return [
            {"key": "client_id", "label": "Spotify Client ID（保存后再授权）", "type": "text",
             "placeholder": "开发者应用的 32 位 Client ID，无需 Client Secret"},
            {"key": "playlist_id", "label": "默认目标歌单（可选）", "type": "text",
             "placeholder": "粘贴你有编辑权限的歌单分享链接或 ID"},
        ]

    def setup_guide(self):
        return {
            "title": "连接 Spotify", "summary": "使用自己的开发者应用，通过官方授权页登录。无需提交密码或 Client Secret。",
            "quick_links": [
                {"label": "开发者控制台", "url": "https://developer.spotify.com/dashboard"},
                {"label": "管理授权", "url": "https://www.spotify.com/account/apps/"},
            ],
            "steps": [
                {"title": "创建 Web API 应用", "detail": f"在 Redirect URIs 添加并保存 {REDIRECT}，末尾不加斜杠。",
                 "copy_text": REDIRECT, "copy_label": "复制回调地址"},
                {"title": "填写并保存", "detail": "填入 Client ID，按需设置默认歌单，启用拓展并保存。开发模式需确保账号有权访问应用。"},
                {"title": "完成授权", "detail": "生成链接并前往 Spotify 同意授权。回到本机地址时即使无法连接也正常，复制地址栏完整网址，5 分钟内粘贴回此控制台完成绑定。不要分享该网址。"},
            ],
            "examples": ["Spotify 正在放什么？", "最近常听哪几首？", "Spotify 切到下一首", "把这首歌加到默认歌单"],
            "tip": "遥控需要 Premium 与活跃设备。默认仅主人私聊读取，允许群聊后群内可查询收听记录。清除本地凭据后可在 Spotify 撤销授权。",
        }

    def is_configured(self, config, secrets):
        return bool(secrets.get("refresh_token") and secrets.get("client_id") == config.get("client_id"))

    def start_oauth(self, config):
        client = str(config.get("client_id", ""))
        if not re.fullmatch("[a-fA-F0-9]{32}", client):
            raise ValueError("请先保存正确的 Spotify Client ID")
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        self.pending = (client, state, verifier, time.monotonic() + 300)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return ACCOUNTS + "/authorize?" + urlencode(dict(client_id=client, response_type="code",
            redirect_uri=REDIRECT, scope=SCOPES, state=state, code_challenge_method="S256", code_challenge=challenge))

    async def finish_oauth(self, config, callback):
        async with self.lock:
            if not self.pending:
                raise ValueError("请重新生成授权链接")
            client, state, verifier, deadline = self.pending
            if client != config.get("client_id") or time.monotonic() >= deadline:
                raise ValueError("授权已过期，请重新生成链接")
            if callback.partition("?")[0] != REDIRECT or len(callback) > 4096:
                raise ValueError("请粘贴完整的本机回调网址")
            query = parse_qs(urlsplit(callback).query)
            if query.get("state") != [state] or len(query.get("code", [])) != 1 or "error" in query:
                raise ValueError("授权未同意或链接不匹配，请重新授权")
            self.pending = None
            await self._exchange(client, grant_type="authorization_code", code=query["code"][0],
                                 code_verifier=verifier, redirect_uri=REDIRECT)

    async def _request(self, method, url, **kwargs):
        if time.monotonic() < self.retry_at:
            raise ValueError("Spotify 限流中，请稍后再试")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7)) as session:
                async with session.request(method, url, allow_redirects=False, **kwargs) as response:
                    status = response.status
                    if status == 429:
                        delay = response.headers.get("Retry-After", "")
                        self.retry_at = time.monotonic() + (int(delay) if delay.isdigit() else 60)
                        raise ValueError("Spotify 请求过于频繁，请稍后再试")
                    if not 200 <= status < 300:
                        return status, {}
                    if status == 204 or not await response.read():
                        return status, {}
                    result = await response.json()
                    if not isinstance(result, dict):
                        raise ValueError("Spotify 响应格式异常")
                    return status, result
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError, json.JSONDecodeError):
            raise ValueError("Spotify 网络异常，请稍后再试") from None

    async def _exchange(self, client, **fields):
        generation = self.generation
        status, data = await self._request("POST", ACCOUNTS + "/api/token", data=dict(client_id=client, **fields))
        if self.generation is not generation or (self.pending and "code" in fields):
            raise ValueError("授权已变更")
        refresh = data.get("refresh_token") or fields.get("refresh_token")
        if status != 200 or not refresh or not data.get("access_token"):
            raise ValueError("Spotify 授权失败，请检查应用设置并重新绑定")
        expires = data.get("expires_in", 3600)
        if not isinstance(expires, int) or not 0 < expires <= 86400:
            raise ValueError("Spotify 授权有效期异常")
        if refresh != fields.get("refresh_token"):
            self.save({"client_id": client, "refresh_token": refresh})
        self.token = data["access_token"]
        self.expires = time.monotonic() + expires - 60
        if "code" in fields:
            self.line = ""
            self.checked = -float("inf")
            self.generation = object()

    async def _api(self, config, method, path, **kwargs):
        generation = self.generation
        for attempt in range(2):
            async with self.lock:
                auth = self.read()
                if generation is not self.generation or not self.is_configured(config, auth):
                    raise ValueError("请先在控制台绑定 Spotify")
                if not self.token or time.monotonic() >= self.expires:
                    await self._exchange(auth["client_id"], grant_type="refresh_token", refresh_token=auth["refresh_token"])
                token = self.token
            status, data = await self._request(method, API + path, headers={"Authorization": "Bearer " + token}, **kwargs)
            if generation is not self.generation:
                raise ValueError("账号已变更")
            if status == 401 and not attempt:
                if token == self.token:
                    self.token = ""
                continue
            if 200 <= status < 300:
                return data
            raise ValueError({401: "请重新授权 Spotify", 403: "请检查 Premium、应用权限或歌单编辑权",
                              404: "请检查播放设备是否活跃、曲目或歌单是否存在"}.get(status, f"Spotify 请求失败（{status}）"))

    async def current(self, config):
        data = await self._api(config, "GET", "/me/player/currently-playing")
        item = data.get("item") or {}
        self.line = (("正在播放" if data.get("is_playing") else "已暂停") + "：" + track_label(item)) if item else ""
        self.checked = time.monotonic()
        return item

    async def refresh_cache(self, config, secrets):
        await self.current(config)
        return self.line

    def get_cached_ambient(self, config):
        return self.line if time.monotonic() - self.checked < 30 else ""

    async def enrich_message(self, text, ctx, config, secrets):
        allowed = ctx.is_owner if ctx.scope_type == "private" else config.get("allow_in_group")
        if not allowed or time.monotonic() - self.checked < 30:
            return None
        self.line = ""
        self.checked = time.monotonic()
        try:
            return await asyncio.wait_for(self.refresh_cache(config, secrets), timeout=2)
        except (ValueError, asyncio.TimeoutError):
            return None

    async def test_connection(self, config, secrets):
        return {"ok": True, "detail": await self.refresh_cache(config, secrets) or "已连接，当前没有播放内容"}

    def list_actions(self):
        return (
            ActionSpec("now_playing", "查看 Spotify 当前曲目", PERMISSION_PERSONAL_READ, "{}", True),
            ActionSpec("recent_tracks", "最近收听", PERMISSION_PERSONAL_READ, "{}", True),
            ActionSpec("top_tracks", "近四周常听歌曲", PERMISSION_PERSONAL_READ, "{}", True),
            *(ActionSpec(k, v[2], PERMISSION_OWNER_WRITE, "{}") for k, v in CONTROLS.items()),
            ActionSpec("save_track", "收藏歌曲", PERMISSION_OWNER_WRITE, "track_id 可选，默认当前曲目"),
            ActionSpec("add_to_playlist", "加入歌单", PERMISSION_OWNER_WRITE, "track_id、playlist_id 可选，默认当前曲目与预设歌单"),
        )

    async def execute_action(self, action, params, ctx, config, secrets, update_config):
        try:
            if action == "now_playing":
                return ActionResult(True, await self.refresh_cache(config, secrets) or "当前没有播放内容", needs_followup=True)
            if action in ("recent_tracks", "top_tracks"):
                recent = action == "recent_tracks"
                path = "/me/player/recently-played?limit=5" if recent else "/me/top/tracks?time_range=short_term&limit=5"
                data = await self._api(config, "GET", path)
                items = [row.get("track") if recent else row for row in data.get("items", [])]
                labels = [track_label(t) for t in items if t]
                return ActionResult(True, "；".join(labels) or "暂无收听记录", needs_followup=True)
            if not ctx.is_owner:
                return ActionResult(False, "仅限主人遥控", error="owner_only")
            if action in CONTROLS:
                method, command, label = CONTROLS[action]
                await self._api(config, method, "/me/player/" + command)
                self.line = ""
                self.checked = -float("inf")
                return ActionResult(True, f"已发送 Spotify {label}指令")
            track = params.get("track_id")
            if not track:
                item = await self.current(config)
                if item.get("type") != "track" or not item.get("id"):
                    raise ValueError("当前没有可收藏的歌曲")
                track = item["id"]
            uri = "spotify:track:" + resource_id(track, "track")
            if action == "save_track":
                await self._api(config, "PUT", "/me/library", params={"uris": uri})
                return ActionResult(True, "已收藏到喜欢的歌曲")
            if action == "add_to_playlist":
                playlist = resource_id(params.get("playlist_id") or config.get("playlist_id", ""), "playlist")
                await self._api(config, "POST", f"/playlists/{playlist}/items", json={"uris": [uri]})
                return ActionResult(True, "已加入 Spotify 歌单")
            raise ValueError("未知 Spotify 操作")
        except ValueError as exc:
            return ActionResult(False, str(exc), error="spotify_error")
