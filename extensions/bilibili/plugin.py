"""Bilibili（B站）按需下载插件：免登录 BV/b23.tv 预解析与热门 + 控制台扫码登录个人读写互动。"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import aiohttp

from dafeiyu_lite.integrations.base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PERSONAL_READ,
    PERMISSION_PUBLIC_QUERY,
)
from dafeiyu_lite.integrations.qr_svg import encode_qr_svg_data_uri
from dafeiyu_lite.qq_media import image_extension

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_BASE_HEADERS = {
    "User-Agent": _UA,
    "Referer": "https://www.bilibili.com/",
}

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AV_RE = re.compile(r"(?<![A-Za-z0-9])av(\d{3,16})\b", re.IGNORECASE)
_B23_RE = re.compile(r"https?://b23\.tv/([0-9A-Za-z]{4,16})", re.IGNORECASE)

_MAX_COVER_BYTES = 3584 * 1024  # 3.5 MiB
_VIDEO_CACHE_TTL_SEC = 900.0    # 15 分钟
_VIDEO_CACHE_MAX = 64

_EXT_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _fmt_count(n: Any) -> str:
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        return "0"
    if v >= 10000:
        return f"{v / 10000:.1f}万"
    return str(v)


def _fmt_duration(seconds: Any) -> str:
    try:
        s = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        return ""
    m, sec = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def _build_cookie_header(secrets: dict[str, str]) -> str:
    parts: list[str] = []
    for k in ("SESSDATA", "bili_jct", "DedeUserID"):
        val = str(secrets.get(k) or "").strip()
        if val:
            parts.append(f"{k}={val}")
    return "; ".join(parts)


class BilibiliIntegration(BaseIntegration):
    """Bilibili（B站）连接插件：免登录视频预解析/热门 + 扫码登录历史/稍后再看/点赞。"""

    service_id = "bilibili"
    display_name = "Bilibili（B站）"
    plugin_version = "1.0.2"
    region = "cn"
    auth_mode = "qr_cookie"
    category = "media"
    description = (
        "聊天发来 B站链接、b23.tv 短链或 BV/av 号时，自动读懂视频标题、UP主、播放三连和简介陪你一起吐槽，"
        "也能查全站热门或发视频封面；扫码绑定账号后，还能感知你最近看了什么视频，并支持聊天一句话遥控点赞或加入稍后再看。"
    )
    is_personal_ambient = True

    def __init__(self) -> None:
        self._video_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._history_cache: tuple[float, str] | None = None
        # 测试时可覆写端点以对接本地 mock server
        self._api_base: str = "https://api.bilibili.com"
        self._passport_base: str = "https://passport.bilibili.com"
        self._b23_base: str = "https://b23.tv"
        self._allow_local_urls: bool = False

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": False,
            "auto_parse_links": "on",
            "send_cover": "on_request",
            "inject_recent_history": "on",
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "auto_parse_links",
                "label": "消息链接自动预解析（免登录可用）",
                "type": "select",
                "default": "on",
                "options": [
                    {"value": "on", "label": "自动预解析消息中的 BV/av 号与 b23.tv 短链（推荐）"},
                    {"value": "off", "label": "关闭自动预解析（仅按需调用查询）"},
                ],
            },
            {
                "key": "send_cover",
                "label": "视频封面发送策略（经 QQ 富媒体直发）",
                "type": "select",
                "default": "on_request",
                "options": [
                    {"value": "on_request", "label": "仅用户明确要求看封面/配图时附带（推荐）"},
                    {"value": "always", "label": "查视频详情时自动附带封面"},
                    {"value": "off", "label": "仅文字信息，不发封面"},
                ],
            },
            {
                "key": "inject_recent_history",
                "label": "个人观看历史感知（需扫码登录）",
                "type": "select",
                "default": "on",
                "options": [
                    {"value": "on", "label": "定期感知最近观看（默认仅私聊可见）"},
                    {"value": "off", "label": "关闭观看历史感知"},
                ],
            },
        ]

    def secret_fields(self) -> list[dict[str, str]]:
        return [
            {"key": "SESSDATA", "label": "SESSDATA（点击「扫码登录」自动写入）", "placeholder": "留空不覆盖已有凭据"},
            {"key": "bili_jct", "label": "bili_jct / CSRF（点赞与稍后再看必需）", "placeholder": "扫码登录自动写入"},
            {"key": "DedeUserID", "label": "DedeUserID / UID（可选）", "placeholder": "扫码登录自动写入"},
        ]

    def setup_guide(self) -> dict[str, Any]:
        return {
            "title": "Bilibili（B站）完整接入教程与官方直达",
            "summary": (
                "B站支持「免登录看视频/查热门」与「扫码绑定个人账号」两档用法：直接开启就能自动读懂群友发来的 BV/b23.tv 链接；"
                "用手机 B站 App 扫一次码即可解锁观看历史、稍后再看与聊天一句话点赞。"
            ),
            "modes": [
                {
                    "badge": "免登录即用",
                    "title": "零配置直接开聊",
                    "items": [
                        "聊天发来 B站链接、b23.tv 短链或 BV/av 号自动读懂标题、UP主、播放三连与简介",
                        "随时查询当前 B站全站热门视频榜",
                        "按需通过 QQ 富媒体直发视频高清封面图",
                    ],
                },
                {
                    "badge": "扫码登录解锁",
                    "title": "绑定个人 B站账号",
                    "items": [
                        "定期感知你最近在 B站看过什么视频（默认仅主人私聊可见）",
                        "随时查看最近观看历史与「稍后再看」列表",
                        "聊天一句话遥控给指定视频点赞或加入「稍后再看」（仅主人可触发）",
                    ],
                },
            ],
            "quick_links": [
                {
                    "label": "B站网页首页",
                    "desc": "检查账号登录态或手动取 Cookie",
                    "url": "https://www.bilibili.com/",
                },
                {
                    "label": "我的观看历史",
                    "desc": "核对已同步的最近观看记录",
                    "url": "https://www.bilibili.com/account/history",
                },
                {
                    "label": "我的稍后再看",
                    "desc": "查看大肥鱼帮你收藏的视频",
                    "url": "https://www.bilibili.com/watchlater/",
                },
                {
                    "label": "账号安全与设备管理",
                    "desc": "随时查看或一键下线已登录设备",
                    "url": "https://passport.bilibili.com/account/security",
                },
                {
                    "label": "下载手机 B站 App",
                    "desc": "用于扫描控制台登录二维码",
                    "url": "https://app.bilibili.com/",
                },
            ],
            "steps": [
                {
                    "title": "确认是否需要绑定个人账号",
                    "detail": (
                        "如果只是想让大肥鱼看懂群里的 B站链接/短链或查全站热门，安装开启即可直接使用，不需要扫码。"
                        "如需「最近观看感知」「稍后再看」或聊天遥控点赞，继续第 2 步。"
                    ),
                },
                {
                    "title": "推荐：控制台一键扫码登录",
                    "detail": (
                        "切回「配置与状态」标签，点击「账号授权与凭据」右侧的「扫码登录」按钮；"
                        "打开手机 B站 App → 右上角扫一扫 → 在手机上点击「确认登录」。成功后系统会自动脱敏保存 SESSDATA / bili_jct / DedeUserID。"
                    ),
                    "link_label": "没有手机 App？前往官方下载页 ↗",
                    "link_url": "https://app.bilibili.com/",
                },
                {
                    "title": "备用：手动提取浏览器 Cookie（扫码受限时用）",
                    "detail": (
                        "在电脑浏览器登录 bilibili.com，按 F12 打开开发者工具 → Application（应用/存储）→ Cookies → https://www.bilibili.com，"
                        "依次复制 SESSDATA、bili_jct、DedeUserID 的值，填入「配置与状态」的「手动录入凭据」折叠区并保存。"
                    ),
                    "link_label": "打开 B站网页首页 ↗",
                    "link_url": "https://www.bilibili.com/",
                },
                {
                    "title": "保存隐私偏好并验证连通",
                    "detail": (
                        "按需调整「视频封面发送策略」与「是否允许群聊感知状态」，先点右下角「保存配置」，"
                        "再点左下角「测试连通」；看到「已登录：你的昵称（UID: ...）」即绑定成功！"
                    ),
                },
            ],
            "faq": [
                {
                    "q": "扫码登录后我的账号凭据存在哪里？安全吗？",
                    "a": "凭据仅加密/受限权限（chmod 0600）保存在你自己的服务器本地文件中，不上传任何第三方；控制台接口仅回显脱敏尾号，你也可以随时在 B站「账号安全中心」一键下线该登录设备。",
                },
                {
                    "q": "二维码提示已过期，或者扫完一直停在等待确认？",
                    "a": "B站二维码有效期约 3 分钟。过期后直接点「扫码登录」重新生成即可；手机扫码后请留意屏幕底部的「确认登录」按钮并点击。",
                },
                {
                    "q": "聊天遥控点赞或加入稍后再看时提示缺少 bili_jct 或登录失效？",
                    "a": "点赞/稍后再看这类写操作必须依赖 CSRF 校验值（bili_jct）。如果是手动填入的 Cookie，请确认同时填了 SESSDATA 与 bili_jct；若是登录过期，重新点一次「扫码登录」刷新即可。",
                },
                {
                    "q": "群聊里的群友能让我大肥鱼偷看我的观看历史或乱点赞吗？",
                    "a": "绝对不行！点赞和加入稍后再看硬性锁定仅限主人本人（is_owner）触发；观看历史默认仅主人私聊可见，群友在任何情况下都无法遥控你的账号。",
                },
            ],
            "examples": [
                "帮我看看这个视频讲了啥 https://b23.tv/xxxxxxx",
                "大肥鱼，今天 B站全站热门有啥好看的？",
                "顺便帮我把刚才那个视频点赞并加进稍后再看",
                "查一下我最近在 B站看过什么视频",
            ],
            "tip": (
                "B站网页登录态（SESSDATA）一般可稳定保持数月；"
                "若在测试连通时看到「登录态已失效」，只需再扫一次码即可无缝续期，不会丢失其他设置。"
            ),
        }

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        # 免登录即可使用视频预解析与热门查询
        return True

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return (
            ActionSpec(
                name="get_video",
                description="查询指定 B站视频（BV号/av号/b23.tv短链）的标题、UP主、播放三连数据、简介与可选封面图",
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint='{"bvid": "BV...", "aid": 123456, "url": "https://b23.tv/...", "with_cover": false}',
                needs_followup=True,
            ),
            ActionSpec(
                name="get_popular",
                description="获取当前 B站全站热门视频榜前几名",
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint='{"limit": 5}',
                needs_followup=True,
            ),
            ActionSpec(
                name="get_history",
                description="读取已绑定 B站账号的最近观看历史或稍后再看列表（个人隐私，默认仅私聊可用）",
                permission=PERMISSION_PERSONAL_READ,
                params_hint='{"kind": "history|toview", "limit": 5}',
                needs_followup=True,
            ),
            ActionSpec(
                name="like_video",
                description="主人遥控给指定 B站视频点赞（硬性仅限主人触发，需已扫码登录）",
                permission=PERMISSION_OWNER_WRITE,
                params_hint='{"bvid": "BV...", "aid": 123456}',
                needs_followup=False,
            ),
            ActionSpec(
                name="watch_later",
                description="主人遥控将指定 B站视频加入稍后再看（硬性仅限主人触发，需已扫码登录）",
                permission=PERMISSION_OWNER_WRITE,
                params_hint='{"bvid": "BV...", "aid": 123456}',
                needs_followup=False,
            ),
        )

    def _headers(self, secrets: dict[str, str] | None = None) -> dict[str, str]:
        headers = dict(_BASE_HEADERS)
        if secrets:
            ck = _build_cookie_header(secrets)
            if ck:
                headers["Cookie"] = ck
        return headers

    async def _resolve_video_ref(
        self,
        session: aiohttp.ClientSession,
        text_or_ref: str,
    ) -> tuple[str, int | None]:
        raw = str(text_or_ref or "").strip()
        if not raw:
            return "", None
        m_bv = _BV_RE.search(raw)
        if m_bv:
            return m_bv.group(1), None
        m_av = _AV_RE.search(raw)
        if m_av:
            return "", int(m_av.group(1))
        m_b23 = _B23_RE.search(raw)
        if m_b23:
            short_code = m_b23.group(1)
            short_url = f"{self._b23_base.rstrip('/')}/{short_code}"
            try:
                async with session.get(short_url, headers=_BASE_HEADERS, allow_redirects=False) as resp:
                    loc = str(resp.headers.get("Location") or "").strip()
                if loc:
                    parsed = urlparse(loc)
                    host = (parsed.hostname or "").lower()
                    if self._allow_local_urls or host == "bilibili.com" or host.endswith(".bilibili.com"):
                        m2_bv = _BV_RE.search(loc)
                        if m2_bv:
                            return m2_bv.group(1), None
                        m2_av = _AV_RE.search(loc)
                        if m2_av:
                            return "", int(m2_av.group(1))
            except Exception as err:
                logger.debug("展开 b23.tv 短链失败: %s", err)
        return "", None

    async def _fetch_video_info(
        self,
        session: aiohttp.ClientSession,
        *,
        bvid: str = "",
        aid: int | None = None,
        secrets: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not bvid and not aid:
            raise ValueError("缺少有效的 BV 号或 av 号")
        cache_key = f"bv:{bvid}" if bvid else f"av:{aid}"
        now = time.time()
        cached = self._video_cache.get(cache_key)
        if cached and (now - cached[0]) < _VIDEO_CACHE_TTL_SEC:
            self._video_cache.move_to_end(cache_key)
            return dict(cached[1])

        params: dict[str, str] = {"bvid": bvid} if bvid else {"aid": str(aid)}
        url = f"{self._api_base.rstrip('/')}/x/web-interface/wbi/view"
        async with session.get(url, params=params, headers=self._headers(secrets)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"B站 wbi/view HTTP {resp.status}")
            ct = resp.headers.get("Content-Type", "")
            if "json" not in ct.lower():
                raise RuntimeError("B站接口返回非 JSON 内容（可能触发风控）")
            payload = await resp.json()

        if int(payload.get("code", -1)) != 0 or not isinstance(payload.get("data"), dict):
            raise RuntimeError(f"B站视频查询失败（code={payload.get('code')}）：{payload.get('message') or ''}")
        d = payload["data"]
        stat = d.get("stat") or {}
        owner = d.get("owner") or {}
        info = {
            "bvid": str(d.get("bvid") or bvid),
            "aid": int(d.get("aid") or aid or 0),
            "title": str(d.get("title") or "").strip(),
            "owner": str(owner.get("name") or "").strip(),
            "tname": str(d.get("tname_v2") or d.get("tname") or "").strip(),
            "duration_sec": int(d.get("duration") or 0),
            "desc": str(d.get("desc") or "").strip().replace("\n", " ")[:180],
            "pic": str(d.get("pic") or "").strip(),
            "view": int(stat.get("view") or 0),
            "danmaku": int(stat.get("danmaku") or 0),
            "like": int(stat.get("like") or 0),
            "coin": int(stat.get("coin") or 0),
            "favorite": int(stat.get("favorite") or 0),
        }
        self._video_cache[cache_key] = (now, dict(info))
        self._video_cache.move_to_end(cache_key)
        while len(self._video_cache) > _VIDEO_CACHE_MAX:
            self._video_cache.popitem(last=False)
        return info

    def _format_video_summary(self, info: dict[str, Any]) -> str:
        dur = _fmt_duration(info.get("duration_sec"))
        head = f"《{info['title']}》（{info['bvid']}）"
        meta_parts = [f"UP主：{info['owner'] or '未知'}"]
        if info.get("tname"):
            meta_parts.append(f"分区：{info['tname']}")
        if dur:
            meta_parts.append(f"时长：{dur}")
        stats = (
            f"播放 {_fmt_count(info['view'])} / 弹幕 {_fmt_count(info['danmaku'])} / "
            f"点赞 {_fmt_count(info['like'])} / 投币 {_fmt_count(info['coin'])} / 收藏 {_fmt_count(info['favorite'])}"
        )
        out = f"{head} · {' · '.join(meta_parts)} · {stats}"
        if info.get("desc"):
            out += f" · 简介：{info['desc']}"
        return out

    async def _download_cover(self, session: aiohttp.ClientSession, pic_url: str) -> tuple[bytes, str] | None:
        raw_url = str(pic_url or "").strip()
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        elif raw_url.startswith("http://") and not self._allow_local_urls:
            raw_url = "https://" + raw_url[7:]
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").lower()
        if not self._allow_local_urls:
            if parsed.scheme != "https" or not (host == "hdslb.com" or host.endswith(".hdslb.com")):
                return None
        try:
            async with session.get(raw_url, headers=_BASE_HEADERS, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > _MAX_COVER_BYTES:
                        return None
            raw = bytes(buf)
            ext = image_extension(raw)
            if ext not in _EXT_TO_MIME:
                return None
            return raw, _EXT_TO_MIME[ext]
        except Exception as err:
            logger.debug("下载 B站视频封面失败（已忽略）: %s", err)
            return None

    async def enrich_message(
        self,
        text: str,
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
    ) -> str | None:
        if str(config.get("auto_parse_links") or "on") != "on":
            return None
        if not (_BV_RE.search(text or "") or _AV_RE.search(text or "") or _B23_RE.search(text or "")):
            return None
        try:
            timeout = aiohttp.ClientTimeout(total=6.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                bvid, aid = await self._resolve_video_ref(session, text)
                if not bvid and not aid:
                    return None
                info = await self._fetch_video_info(session, bvid=bvid, aid=aid, secrets=secrets)
                return self._format_video_summary(info) + "（回复时直接聊视频内容与 BV 号即可，不要输出网址）"
        except Exception as err:
            logger.debug("B站链接自动预解析跳过: %s", err)
            return None

    async def refresh_cache(self, config: dict[str, Any], secrets: dict[str, str]) -> str | None:
        if not secrets.get("SESSDATA") or str(config.get("inject_recent_history") or "on") != "on":
            return None
        timeout = aiohttp.ClientTimeout(total=7.0)
        url = f"{self._api_base.rstrip('/')}/x/web-interface/history/cursor"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params={"ps": "3"}, headers=self._headers(secrets)) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"B站观看历史 HTTP {resp.status}")
                payload = await resp.json()
        if int(payload.get("code", -1)) != 0:
            raise RuntimeError(f"B站观看历史错误（code={payload.get('code')}）：{payload.get('message') or ''}")
        items = ((payload.get("data") or {}).get("list")) or []
        if not items:
            self._history_cache = None
            return None
        top = items[0]
        title = str(top.get("title") or "").strip()
        author = str(top.get("author_name") or "").strip()
        if not title:
            return None
        line = f"主人最近在 B站看过：《{title}》" + (f"（UP主：{author}）" if author else "")
        self._history_cache = (time.time(), line)
        return line

    def get_cached_ambient(self, config: dict[str, Any]) -> str | None:
        if str(config.get("inject_recent_history") or "on") != "on":
            return None
        if not self._history_cache:
            return None
        if (time.time() - self._history_cache[0]) > 5400.0:
            return None
        return self._history_cache[1]

    async def start_qr_login(self, config: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._passport_base.rstrip('/')}/x/passport-login/web/qrcode/generate"
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=_BASE_HEADERS) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"获取 B站登录二维码失败（HTTP {resp.status}）")
                payload = await resp.json()
        data = payload.get("data") or {}
        if int(payload.get("code", -1)) != 0 or not data.get("url") or not data.get("qrcode_key"):
            raise RuntimeError(f"B站二维码接口异常：{payload.get('message') or payload.get('code')}")
        return {
            "qr_key": str(data["qrcode_key"]),
            "qr_svg_data_uri": encode_qr_svg_data_uri(str(data["url"])),
            "hint": "请打开手机 B站 App 扫描二维码并点击「确认登录」",
        }

    async def poll_qr_login(
        self,
        qr_key: str,
        config: dict[str, Any],
        save_secrets: Callable[[dict[str, str]], None],
    ) -> dict[str, Any]:
        url = f"{self._passport_base.rstrip('/')}/x/passport-login/web/qrcode/poll"
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params={"qrcode_key": qr_key}, headers=_BASE_HEADERS) as resp:
                if resp.status != 200:
                    return {"status": "error", "message": f"B站扫码轮询 HTTP {resp.status}"}
                payload = await resp.json()
                resp_cookies = {k: v.value for k, v in resp.cookies.items()}

        data = payload.get("data") or {}
        code = int(data.get("code", -1))
        if code == 86101:
            return {"status": "waiting", "message": "等待手机 B站 App 扫码…"}
        if code == 86090:
            return {"status": "scanned", "message": "已扫码，请在手机上点击「确认登录」"}
        if code == 86038:
            return {"status": "expired", "message": "二维码已过期，请点击刷新二维码重试"}
        if code == 0:
            extracted: dict[str, str] = {}
            callback_url = str(data.get("url") or "")
            if callback_url:
                qs = parse_qs(urlparse(callback_url).query)
                for key in ("SESSDATA", "bili_jct", "DedeUserID"):
                    vals = qs.get(key)
                    if vals and vals[0]:
                        extracted[key] = vals[0].strip()
            for key in ("SESSDATA", "bili_jct", "DedeUserID"):
                if not extracted.get(key) and resp_cookies.get(key):
                    extracted[key] = str(resp_cookies[key]).strip()
            if not extracted.get("SESSDATA"):
                return {"status": "error", "message": "登录已确认但未提取到 SESSDATA，请重试"}
            save_secrets(extracted)
            uid = extracted.get("DedeUserID", "")
            return {
                "status": "confirmed",
                "message": f"B站扫码登录成功{f'（UID: {uid}）' if uid else ''}，凭据已脱敏保存",
            }
        return {"status": "error", "message": str(data.get("message") or f"扫码状态异常：{code}")}

    async def execute_action(
        self,
        action: str,
        params: dict[str, Any],
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
        update_config: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ActionResult:
        p = params or {}
        timeout = aiohttp.ClientTimeout(total=8.0)

        if action == "get_video":
            raw_ref = " ".join(str(p.get(k) or "") for k in ("bvid", "url")).strip()
            aid_val = int(p["aid"]) if str(p.get("aid") or "").isdigit() else None
            async with aiohttp.ClientSession(timeout=timeout) as session:
                bvid, resolved_aid = await self._resolve_video_ref(session, raw_ref)
                aid_final = aid_val or resolved_aid
                info = await self._fetch_video_info(session, bvid=bvid, aid=aid_final, secrets=secrets)
                cover_policy = str(config.get("send_cover") or "on_request")
                want_cover = (
                    cover_policy == "always"
                    or (cover_policy == "on_request" and str(p.get("with_cover") or "").lower() in ("true", "1", "yes"))
                )
                media_bytes: bytes | None = None
                media_mime = ""
                media_caption = ""
                if want_cover and info.get("pic"):
                    dl = await self._download_cover(session, info["pic"])
                    if dl is not None:
                        media_bytes, media_mime = dl
                        media_caption = f"B站 · {info['title'][:30]}（{info['bvid']}）"
            summary = self._format_video_summary(info)
            if media_bytes:
                summary += "（已附带视频封面图，系统会直接发出图片，回复正文不要输出网址）"
            return ActionResult(
                ok=True,
                summary=summary,
                data=info,
                needs_followup=True,
                media_bytes=media_bytes,
                media_mime=media_mime,
                media_caption=media_caption,
            )

        if action == "get_popular":
            limit = max(1, min(8, int(p.get("limit") or 5)))
            async with aiohttp.ClientSession(timeout=timeout) as session:
                url = f"{self._api_base.rstrip('/')}/x/web-interface/popular"
                async with session.get(url, params={"ps": str(limit), "pn": "1"}, headers=self._headers(secrets)) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"B站热门接口 HTTP {resp.status}")
                    payload = await resp.json()
            if int(payload.get("code", -1)) != 0:
                raise RuntimeError(f"B站热门接口错误：{payload.get('message') or payload.get('code')}")
            items = ((payload.get("data") or {}).get("list")) or []
            lines = [
                f"{i}. 《{it.get('title')}》（{it.get('bvid')}）· UP主：{(it.get('owner') or {}).get('name', '未知')} · 播放 {_fmt_count((it.get('stat') or {}).get('view'))}"
                for i, it in enumerate(items[:limit], start=1)
            ]
            summary = "当前 B站全站热门视频：\n" + "\n".join(lines) if lines else "暂未获取到热门视频。"
            return ActionResult(ok=True, summary=summary, data={"count": len(lines)}, needs_followup=True)

        if not secrets.get("SESSDATA"):
            return ActionResult(
                ok=False,
                summary="尚未绑定 B站账号，请先在控制台「插件与连接」点击「扫码登录」后再试。",
                error="not_logged_in",
            )

        if action == "get_history":
            kind = str(p.get("kind") or "history").strip().lower()
            limit = max(1, min(8, int(p.get("limit") or 5)))
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if kind == "toview":
                    url = f"{self._api_base.rstrip('/')}/x/v2/history/toview"
                    async with session.get(url, headers=self._headers(secrets)) as resp:
                        payload = await resp.json()
                    if int(payload.get("code", -1)) != 0:
                        raise RuntimeError(f"稍后再看读取失败：{payload.get('message') or payload.get('code')}")
                    items = ((payload.get("data") or {}).get("list")) or []
                    lines = [
                        f"{i}. 《{it.get('title')}》（{it.get('bvid') or ('av' + str(it.get('aid', '')))}）"
                        for i, it in enumerate(items[:limit], start=1)
                    ]
                    summary = "你的 B站稍后再看列表：\n" + "\n".join(lines) if lines else "你的稍后再看列表现在是空的。"
                else:
                    url = f"{self._api_base.rstrip('/')}/x/web-interface/history/cursor"
                    async with session.get(url, params={"ps": str(limit)}, headers=self._headers(secrets)) as resp:
                        payload = await resp.json()
                    if int(payload.get("code", -1)) != 0:
                        raise RuntimeError(f"观看历史读取失败：{payload.get('message') or payload.get('code')}")
                    items = ((payload.get("data") or {}).get("list")) or []
                    lines = [
                        f"{i}. 《{it.get('title')}》· UP主：{it.get('author_name') or '未知'}"
                        for i, it in enumerate(items[:limit], start=1)
                    ]
                    summary = "你最近在 B站看过的视频：\n" + "\n".join(lines) if lines else "暂时没有查到最近观看记录。"
            return ActionResult(ok=True, summary=summary, needs_followup=True)

        if action in ("like_video", "watch_later"):
            csrf = str(secrets.get("bili_jct") or "").strip()
            if not csrf:
                return ActionResult(
                    ok=False,
                    summary="缺少 bili_jct (CSRF) 凭据，请在控制台重新扫码登录 B站。",
                    error="missing_csrf",
                )
            raw_ref = " ".join(str(p.get(k) or "") for k in ("bvid", "url")).strip()
            aid_val = int(p["aid"]) if str(p.get("aid") or "").isdigit() else None
            async with aiohttp.ClientSession(timeout=timeout) as session:
                bvid, resolved_aid = await self._resolve_video_ref(session, raw_ref)
                aid_final = aid_val or resolved_aid
                if not aid_final and bvid:
                    info = await self._fetch_video_info(session, bvid=bvid, secrets=secrets)
                    aid_final = int(info["aid"])
                    title = info["title"]
                else:
                    title = bvid or (f"av{aid_final}" if aid_final else "")
                if not aid_final:
                    return ActionResult(ok=False, summary="缺少要操作的视频 BV 号或 av 号。", error="missing_video_id")

                if action == "like_video":
                    url = f"{self._api_base.rstrip('/')}/x/web-interface/archive/like"
                    form = {"aid": str(aid_final), "like": "1", "csrf": csrf}
                    ok_msg = f"已经帮你在 B站给《{title}》点赞啦！"
                else:
                    url = f"{self._api_base.rstrip('/')}/x/v2/history/toview/add"
                    form = {"aid": str(aid_final), "csrf": csrf}
                    ok_msg = f"已经把《{title}》加进你的 B站稍后再看啦！"

                async with session.post(url, data=form, headers=self._headers(secrets)) as resp:
                    payload = await resp.json()
            if int(payload.get("code", -1)) != 0:
                return ActionResult(
                    ok=False,
                    summary=f"B站操作未成功：{payload.get('message') or payload.get('code')}",
                    error=str(payload.get("code")),
                )
            return ActionResult(ok=True, summary=ok_msg, needs_followup=False)

        return ActionResult(ok=False, summary=f"B站插件不支持动作 {action}", error="unknown_action")

    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        t0 = time.perf_counter()
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            pop_url = f"{self._api_base.rstrip('/')}/x/web-interface/popular"
            async with session.get(pop_url, params={"ps": "1", "pn": "1"}, headers=self._headers(secrets)) as resp:
                if resp.status != 200:
                    return {"ok": False, "detail": f"B站热门接口 HTTP {resp.status}"}
                pop_json = await resp.json()
            top_list = ((pop_json.get("data") or {}).get("list")) or []
            if not top_list:
                return {"ok": False, "detail": "B站热门接口返回为空"}
            sample_bvid = str(top_list[0].get("bvid") or "")
            info = await self._fetch_video_info(session, bvid=sample_bvid, secrets=secrets)
            detail = f"免登录公共解析正常：{info['bvid']}《{info['title'][:24]}》· 播放 {_fmt_count(info['view'])}"

            if secrets.get("SESSDATA"):
                nav_url = f"{self._api_base.rstrip('/')}/x/web-interface/nav"
                async with session.get(nav_url, headers=self._headers(secrets)) as nresp:
                    nav = await nresp.json()
                nd = nav.get("data") or {}
                if nd.get("isLogin"):
                    detail += f" ｜ 已登录：{nd.get('uname', '')}（UID: {nd.get('mid', '')}）"
                else:
                    detail += " ｜ 登录态已失效，请重新扫码登录"
            else:
                detail += " ｜ 未扫码登录（免登录解析与查热门正常可用）"
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "detail": detail,
        }


def create_integration() -> BilibiliIntegration:
    return BilibiliIntegration()
