"""Steam 游戏状态与商店按需下载插件：免 Key 商店查价/折扣/在线人数/封面 + 配 Key 实时在玩、游戏库与成就。"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from typing import Any, Callable
from urllib.parse import urlparse

import aiohttp

from dafeiyu_lite.integrations.base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_PERSONAL_READ,
    PERMISSION_PUBLIC_QUERY,
)
from dafeiyu_lite.qq_media import image_extension

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_BASE_HEADERS = {
    "User-Agent": _UA,
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_STEAM_APP_URL_RE = re.compile(r"https?://store\.steampowered\.com/app/(\d+)", re.IGNORECASE)
_STEAM_ID64_RE = re.compile(r"^\d{17}$")
_PROFILE_URL_RE = re.compile(r"steamcommunity\.com/profiles/(\d{17})", re.IGNORECASE)
_VANITY_URL_RE = re.compile(r"steamcommunity\.com/id/([A-Za-z0-9_-]{2,64})", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_MAX_COVER_BYTES = 3584 * 1024  # 3.5 MiB
_GAME_CACHE_TTL_SEC = 900.0     # 15 分钟
_GAME_CACHE_MAX = 64
_AMBIENT_TTL_SEC = 3600.0       # 60 分钟

_EXT_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_PERSONA_STATES: dict[int, str] = {
    0: "离线",
    1: "在线",
    2: "忙碌",
    3: "离开",
    4: "打盹",
    5: "想交易",
    6: "想玩游戏",
}

_CC_CURRENCY: dict[str, str] = {
    "cn": "CNY",
    "hk": "HKD",
    "us": "USD",
    "jp": "JPY",
}


def _strip_html(text: str) -> str:
    clean = _HTML_TAG_RE.sub("", str(text or ""))
    clean = clean.replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", clean).strip()


def _fmt_price_cents(cents: Any, currency: str) -> str:
    try:
        val = int(cents or 0) / 100.0
    except (TypeError, ValueError):
        return ""
    cur = (currency or "CNY").upper()
    if cur == "CNY":
        return f"¥{val:.2f}".rstrip("0").rstrip(".")
    if cur == "HKD":
        return f"HK${val:.2f}".rstrip("0").rstrip(".")
    if cur == "USD":
        return f"${val:.2f}"
    if cur == "JPY":
        return f"¥{int(round(val))} JPY"
    return f"{val:.2f} {cur}"


def _fmt_hours(minutes: Any) -> str:
    try:
        m = max(0, int(minutes or 0))
    except (TypeError, ValueError):
        return "0 小时"
    if m < 60:
        return f"{m} 分钟"
    return f"{m / 60:.1f} 小时"


def _fmt_count(n: Any) -> str:
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        return "0"
    if v >= 10000:
        return f"{v / 10000:.1f}万"
    return str(v)


def _fmt_store_price(item: dict[str, Any], cc: str) -> str:
    if item.get("is_free"):
        return "免费游玩"
    po = item.get("price_overview") or item.get("price")
    if isinstance(po, dict):
        if po.get("final_formatted"):
            base = str(po["final_formatted"])
            disc = int(po.get("discount_percent") or 0)
            if disc > 0:
                init_fmt = str(po.get("initial_formatted") or "").strip()
                return f"{base}（-{disc}%{f'，原价 {init_fmt}' if init_fmt else ''}）"
            return base
        currency = str(po.get("currency") or _CC_CURRENCY.get(cc, "CNY"))
        final_val = po.get("final")
        init_val = po.get("initial")
        if final_val is not None:
            final_str = _fmt_price_cents(final_val, currency)
            disc = int(po.get("discount_percent") or 0)
            if disc == 0 and init_val and int(init_val) > int(final_val):
                disc = round((1 - int(final_val) / int(init_val)) * 100)
            if disc > 0 and init_val:
                return f"{final_str}（-{disc}%，原价 {_fmt_price_cents(init_val, currency)}）"
            return final_str
    return "暂无定价/未发售"


class SteamIntegration(BaseIntegration):
    """Steam 游戏状态与商店连接插件。"""

    service_id = "steam"
    display_name = "Steam 游戏状态与商店"
    plugin_version = "1.0.2"
    region = "global"
    auth_mode = "api_key"
    category = "media"
    description = (
        "免 Key 即可查询 Steam 游戏价格、折扣、全球实时在线人数、发游戏封面图并自动预解析商店链接；"
        "配置免费 Steam Web API Key 与 SteamID（支持 17 位 ID、自定义主页名或主页链接）后，"
        "可实时感知正在玩的游戏、近两周游玩时长、游戏库总览与单款游戏成就进度。"
    )
    is_personal_ambient = True

    def __init__(self) -> None:
        self._game_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._vanity_cache: dict[str, tuple[float, str]] = {}
        self._ambient_cache: tuple[float, str] | None = None
        # 测试时可覆写端点以对接本地 mock server
        self._api_base: str = "https://api.steampowered.com"
        self._store_base: str = "https://store.steampowered.com"
        self._allow_local_urls: bool = False

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": False,
            "steam_id": "",
            "store_cc": "cn",
            "auto_parse_links": "on",
            "send_cover": "on_request",
            "inject_ambient_status": "on",
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "steam_id",
                "label": "你的 SteamID64 或个人主页链接（直接粘贴主页网址最省事）",
                "type": "text",
                "placeholder": "如 steamcommunity.com/id/xxx 或 76561198...（留空仅用免 Key 商店）",
            },
            {
                "key": "store_cc",
                "label": "Steam 商店查询区服",
                "type": "select",
                "default": "cn",
                "options": [
                    {"value": "cn", "label": "中国区（CNY，推荐）"},
                    {"value": "hk", "label": "港区（HKD）"},
                    {"value": "us", "label": "美区（USD）"},
                    {"value": "jp", "label": "日区（JPY）"},
                ],
            },
            {
                "key": "auto_parse_links",
                "label": "消息链接自动预解析（免 Key 可用）",
                "type": "select",
                "default": "on",
                "options": [
                    {"value": "on", "label": "自动预解析消息中的 Steam 商店链接（推荐）"},
                    {"value": "off", "label": "关闭自动预解析（仅按需查询）"},
                ],
            },
            {
                "key": "send_cover",
                "label": "游戏封面发送策略（经 QQ 富媒体直发）",
                "type": "select",
                "default": "on_request",
                "options": [
                    {"value": "on_request", "label": "仅用户明确要求看封面/配图时附带（推荐）"},
                    {"value": "always", "label": "查游戏详情时自动附带封面"},
                    {"value": "off", "label": "仅文字信息，不发封面"},
                ],
            },
            {
                "key": "inject_ambient_status",
                "label": "个人实时在玩与近两周游戏感知（需配 Key + SteamID）",
                "type": "select",
                "default": "on",
                "options": [
                    {"value": "on", "label": "定期感知实时在线/在玩与近两周常玩（默认仅私聊可见）"},
                    {"value": "off", "label": "关闭实时游戏状态感知"},
                ],
            },
        ]

    def secret_fields(self) -> list[dict[str, str]]:
        return [
            {
                "key": "api_key",
                "label": "Steam Web API Key（32 位密钥，免费领取；留空仍可免 Key 查商店）",
                "placeholder": "在此粘贴生成的 32 位 Steam Web API Key（留空不覆盖已有值）",
            },
        ]

    def setup_guide(self) -> dict[str, Any]:
        return {
            "title": "Steam 完整接入教程与官方直达",
            "summary": (
                "Steam 支持「免 Key 商店查价」与「绑定个人账号」两档用法：不填任何密钥就能搜游戏、看折扣和实时在线人数；"
                "按下方步骤花 1 分钟配好免费 API Key 与 SteamID，即可解锁实时在玩感知、游戏库与成就进度。"
            ),
            "modes": [
                {
                    "badge": "免 Key 即用",
                    "title": "零配置直接开聊",
                    "items": [
                        "搜 Steam 商店游戏、查国区/港区/美区/日区现价与打折幅度",
                        "查任意游戏当前全球实时在线人数、评分与简介",
                        "聊天发 Steam 商店链接自动预解析，并支持直发游戏封面图",
                    ],
                },
                {
                    "badge": "配 Key + ID 解锁",
                    "title": "绑定个人 Steam 账号",
                    "items": [
                        "实时感知你此刻在线状态与正在玩哪款游戏",
                        "查询近两周游玩记录、游玩时长与游戏库总时长排行",
                        "按游戏名查询你的 Steam 成就解锁进度与最近解锁成就",
                    ],
                },
            ],
            "quick_links": [
                {
                    "label": "申请 Web API Key",
                    "desc": "steamcommunity.com/dev/apikey",
                    "url": "https://steamcommunity.com/dev/apikey",
                },
                {
                    "label": "查看我的 Steam 主页",
                    "desc": "复制浏览器地址栏即可当 SteamID",
                    "url": "https://steamcommunity.com/my",
                },
                {
                    "label": "隐私设置（公开游戏详情）",
                    "desc": "查时长 / 游戏库 / 成就必设",
                    "url": "https://steamcommunity.com/my/edit/settings",
                },
                {
                    "label": "账户明细（查 17 位 ID）",
                    "desc": "页面顶部直接显示 17 位 Steam ID",
                    "url": "https://store.steampowered.com/account/",
                },
            ],
            "steps": [
                {
                    "title": "免费领取 Steam Web API Key",
                    "detail": (
                        "登录 Steam 网页后，在「域名（Domain Name）」一栏随便填一个域名（例如 localhost 或你的控制台域名），"
                        "勾选协议点击「注册」，页面会生成一串 32 位 Key，复制备用。"
                    ),
                    "link_label": "打开 Steam API Key 申请页 ↗",
                    "link_url": "https://steamcommunity.com/dev/apikey",
                    "copy_label": "复制示例域名",
                    "copy_text": "localhost",
                },
                {
                    "title": "获取你的 SteamID 或个人主页链接（二选一）",
                    "detail": (
                        "最省事的方式：打开「我的 Steam 主页」，直接复制浏览器地址栏网址（如 steamcommunity.com/id/xxx "
                        "或 .../profiles/76561198...）；也可到账户明细复制顶部 17 位 Steam ID（支持整行带前缀粘贴）。"
                    ),
                    "link_label": "查看我的 Steam 主页 ↗",
                    "link_url": "https://steamcommunity.com/my",
                },
                {
                    "title": "公开 Steam「游戏详情」隐私权限",
                    "detail": (
                        "在隐私设置中将「我的个人资料」设为「公开」，「游戏详情」设为「公开」，"
                        "如需查询游玩时长请取消勾选「始终将我的总游戏时间设为私密」。"
                    ),
                    "link_label": "打开 Steam 隐私设置 ↗",
                    "link_url": "https://steamcommunity.com/my/edit/settings",
                },
                {
                    "title": "切回「配置与状态」保存并测活",
                    "detail": (
                        "点击下方按钮回到配置页，将 32 位 Key 填入「Steam Web API Key」，主页链接或 17 位 ID 填入「SteamID」，"
                        "先点右下角「保存配置」，再点左下角「测试连通」，看到你的昵称和在线/在玩状态即大功告成！"
                    ),
                },
            ],
            "faq": [
                {
                    "q": "申请页面里的「域名（Domain Name）」要填什么？需要自己有域名吗？",
                    "a": "不需要真实拥有的域名，Valve 仅用来备注你的用途标识。直接填 localhost 或你自己的任意域名都可以秒出 Key。",
                },
                {
                    "q": "提示账号受限无法申请 API Key 怎么办？",
                    "a": "Steam 规定账号需累计消费或充值满 5 美元（解除受限状态）才能申请 Web API Key。若暂未满足，可留空不填，免 Key 商店查价/折扣/在线人数/封面功能仍全部可用。",
                },
                {
                    "q": "测试连通能看到我的昵称，但提示查不到近两周游戏/成就？",
                    "a": "说明 Key 和 SteamID 已经正确，是隐私开关挡住了。打开上面的「隐私设置」链接，确认「游戏详情」已改为「公开」，保存后再测一次即可（Steam 缓存通常几秒到 1 分钟生效）。",
                },
                {
                    "q": "群聊里会被群友看到我偷偷玩什么游戏吗？",
                    "a": "默认不会！个人实时在玩状态、游戏库与成就查询均硬性仅限主人私聊可见；除非你在「配置与状态」里主动勾选「允许群聊感知状态」。",
                },
            ],
            "examples": [
                "帮我查一下黑神话悟空在 Steam 国区多少钱，现在有几个人在线？",
                "看看这个链接打折值不值 https://store.steampowered.com/app/2358720/",
                "大肥鱼，我 Steam 最近两周都玩了些啥游戏？",
                "帮我看看我在 Steam 上黑神话悟空的成就解锁进度到多少了",
            ],
            "tip": (
                "密钥采用独立受限文件（chmod 0600）脱敏保存，界面仅回显尾号；"
                "若以后不想绑定个人账号，随时点「清除凭据」即可退回纯免 Key 商店模式。"
            ),
        }

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        # 免 Key 即可使用商店查价/搜索/实时在线人数/链接预解析
        return True

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return (
            ActionSpec(
                name="search_game",
                description="免 Key 搜索 Steam 商店游戏，返回 AppID、名称、现价与折扣信息",
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint='{"query": "游戏名", "limit": 5}',
                needs_followup=True,
            ),
            ActionSpec(
                name="get_game",
                description="免 Key 查询指定 Steam 游戏详情、区服价格与折扣、全球实时在线人数、简介及可选封面图",
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint='{"appid": 2358720, "query": "可选游戏名", "url": "可选商店链接", "with_cover": false}',
                needs_followup=True,
            ),
            ActionSpec(
                name="get_status",
                description="读取主人 Steam 实时在线状态与正在玩的游戏（个人隐私，默认仅私聊可用，需配 Key + SteamID）",
                permission=PERMISSION_PERSONAL_READ,
                params_hint="{}",
                needs_followup=True,
            ),
            ActionSpec(
                name="get_recent_games",
                description="读取主人 Steam 近两周玩过的游戏、两周时长与总时长（个人隐私，默认仅私聊可用）",
                permission=PERMISSION_PERSONAL_READ,
                params_hint='{"limit": 6}',
                needs_followup=True,
            ),
            ActionSpec(
                name="get_library",
                description="读取主人 Steam 游戏库总数与总游玩时长排行，支持按关键词查库内某款游戏玩了多久（个人隐私，默认仅私聊可用）",
                permission=PERMISSION_PERSONAL_READ,
                params_hint='{"limit": 8, "query": "可选筛选关键词"}',
                needs_followup=True,
            ),
            ActionSpec(
                name="get_achievements",
                description="读取主人 Steam 指定游戏的成就解锁进度与最近解锁成就（个人隐私，默认仅私聊可用）",
                permission=PERMISSION_PERSONAL_READ,
                params_hint='{"appid": 2358720, "query": "可选游戏名"}',
                needs_followup=True,
            ),
        )

    def _store_cc(self, config: dict[str, Any]) -> str:
        cc = str(config.get("store_cc") or "cn").strip().lower()
        return cc if cc in _CC_CURRENCY else "cn"

    async def _resolve_steam_id(
        self,
        session: aiohttp.ClientSession,
        raw_input: str,
        api_key: str,
    ) -> str:
        raw = str(raw_input or "").strip()
        raw = re.sub(r"^steam\s*id\s*[:：]\s*", "", raw, flags=re.IGNORECASE).strip()
        if not raw:
            raise ValueError("尚未填写 SteamID64 或自定义主页名")
        if _STEAM_ID64_RE.fullmatch(raw):
            return raw
        m_prof = _PROFILE_URL_RE.search(raw)
        if m_prof:
            return m_prof.group(1)
        m_van = _VANITY_URL_RE.search(raw)
        vanity = m_van.group(1) if m_van else raw
        vanity = vanity.strip("/")
        if not vanity or not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", vanity):
            raise ValueError(f"无法识别的 SteamID 或主页名：「{raw}」")

        now = time.time()
        cached = self._vanity_cache.get(vanity.lower())
        if cached and (now - cached[0]) < 86400.0:
            return cached[1]
        if not api_key:
            raise ValueError("解析自定义主页名需要配置 Steam Web API Key（或直接填写 17 位 SteamID64）")

        url = f"{self._api_base.rstrip('/')}/ISteamUser/ResolveVanityURL/v1/"
        async with session.get(url, params={"key": api_key, "vanityurl": vanity}, headers=_BASE_HEADERS) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Steam ResolveVanityURL HTTP {resp.status}")
            payload = await resp.json()
        r = payload.get("response") or {}
        if int(r.get("success", 0)) != 1 or not r.get("steamid"):
            msg = str(r.get("message") or "未找到匹配的自定义主页")
            raise RuntimeError(f"解析 Steam 自定义主页名「{vanity}」失败：{msg}")
        sid = str(r["steamid"]).strip()
        self._vanity_cache[vanity.lower()] = (now, sid)
        return sid

    async def _search_store(
        self,
        session: aiohttp.ClientSession,
        query: str,
        *,
        cc: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        clean = str(query or "").strip()
        if not clean:
            return []
        url = f"{self._store_base.rstrip('/')}/api/storesearch/"
        params = {"term": clean, "l": "schinese", "cc": cc}
        async with session.get(url, params=params, headers=_BASE_HEADERS) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Steam 商店搜索 HTTP {resp.status}")
            payload = await resp.json()
        items = payload.get("items") or []
        results: list[dict[str, Any]] = []
        for it in items[: max(1, min(10, limit))]:
            if not isinstance(it, dict):
                continue
            results.append(
                {
                    "appid": int(it.get("id") or 0),
                    "name": str(it.get("name") or "").strip(),
                    "price_text": _fmt_store_price(it, cc),
                    "tiny_image": str(it.get("tiny_image") or "").strip(),
                }
            )
        return [x for x in results if x["appid"] > 0 and x["name"]]

    async def _fetch_player_count(self, session: aiohttp.ClientSession, appid: int) -> int | None:
        url = f"{self._api_base.rstrip('/')}/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
        try:
            async with session.get(url, params={"appid": str(appid)}, headers=_BASE_HEADERS) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json()
            r = payload.get("response") or {}
            if int(r.get("result", 0)) == 1 and r.get("player_count") is not None:
                return int(r["player_count"])
        except Exception as err:
            logger.debug("获取 Steam 在线人数失败 (appid=%s): %s", appid, err)
        return None

    async def _fetch_app_details(
        self,
        session: aiohttp.ClientSession,
        appid: int,
        *,
        cc: str,
    ) -> dict[str, Any]:
        if appid <= 0:
            raise ValueError("缺少有效的 Steam AppID")
        cache_key = f"{cc}:{appid}"
        now = time.time()
        cached = self._game_cache.get(cache_key)
        if cached and (now - cached[0]) < _GAME_CACHE_TTL_SEC:
            self._game_cache.move_to_end(cache_key)
            return dict(cached[1])

        url = f"{self._store_base.rstrip('/')}/api/appdetails"
        params = {"appids": str(appid), "cc": cc, "l": "schinese"}
        async with session.get(url, params=params, headers=_BASE_HEADERS) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Steam appdetails HTTP {resp.status}")
            ct = resp.headers.get("Content-Type", "")
            if "json" not in ct.lower():
                raise RuntimeError("Steam 商店接口返回非 JSON 内容（可能触发限流）")
            payload = await resp.json()

        entry = payload.get(str(appid)) or {}
        if not entry.get("success") or not isinstance(entry.get("data"), dict):
            raise RuntimeError(f"未查到 Steam AppID {appid} 的商店详情")
        d = entry["data"]
        genres = [str(g.get("description") or "").strip() for g in (d.get("genres") or []) if isinstance(g, dict)]
        genres = [g for g in genres if g][:4]
        release = d.get("release_date") or {}
        release_date = str(release.get("date") or "").strip()
        if release.get("coming_soon"):
            release_date = f"即将推出{f'（{release_date}）' if release_date else ''}"
        mc = d.get("metacritic") or {}
        recs = d.get("recommendations") or {}
        info = {
            "appid": int(d.get("steam_appid") or appid),
            "name": str(d.get("name") or "").strip(),
            "type": str(d.get("type") or "").strip(),
            "is_free": bool(d.get("is_free", False)),
            "price_text": _fmt_store_price(d, cc),
            "genres": genres,
            "release_date": release_date,
            "metacritic": int(mc["score"]) if isinstance(mc, dict) and mc.get("score") else None,
            "recommendations": int(recs["total"]) if isinstance(recs, dict) and recs.get("total") else None,
            "short_description": _strip_html(str(d.get("short_description") or ""))[:180],
            "header_image": str(d.get("header_image") or "").strip(),
            "developers": [str(x).strip() for x in (d.get("developers") or []) if str(x).strip()][:2],
            "current_players": None,
        }
        info["current_players"] = await self._fetch_player_count(session, info["appid"])
        self._game_cache[cache_key] = (now, dict(info))
        self._game_cache.move_to_end(cache_key)
        while len(self._game_cache) > _GAME_CACHE_MAX:
            self._game_cache.popitem(last=False)
        return info

    def _format_game_summary(self, info: dict[str, Any], cc: str) -> str:
        cc_label = {"cn": "国区", "hk": "港区", "us": "美区", "jp": "日区"}.get(cc, cc.upper())
        parts = [f"《{info['name']}》（AppID: {info['appid']}）", f"{cc_label}：{info['price_text']}"]
        if info.get("current_players") is not None:
            parts.append(f"当前全球在线：{_fmt_count(info['current_players'])}")
        if info.get("genres"):
            parts.append(f"类型：{'/'.join(info['genres'])}")
        if info.get("release_date"):
            parts.append(f"发售：{info['release_date']}")
        if info.get("metacritic"):
            parts.append(f"MC 评分：{info['metacritic']}")
        if info.get("recommendations"):
            parts.append(f"推荐数：{_fmt_count(info['recommendations'])}")
        if info.get("developers"):
            parts.append(f"开发商：{' / '.join(info['developers'])}")
        out = " · ".join(parts)
        if info.get("short_description"):
            out += f" · 简介：{info['short_description']}"
        return out

    async def _download_cover(self, session: aiohttp.ClientSession, img_url: str) -> tuple[bytes, str] | None:
        raw_url = str(img_url or "").strip()
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").lower()
        if not self._allow_local_urls:
            allowed_host = (
                host == "store.steampowered.com"
                or host.endswith(".steamstatic.com")
                or host.endswith(".akamaihd.net")
            )
            if parsed.scheme != "https" or not allowed_host:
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
            logger.debug("下载 Steam 游戏封面失败（已忽略）: %s", err)
            return None

    async def _fetch_player_summary(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        steam_id: str,
    ) -> dict[str, Any]:
        url = f"{self._api_base.rstrip('/')}/ISteamUser/GetPlayerSummaries/v2/"
        async with session.get(url, params={"key": api_key, "steamids": steam_id}, headers=_BASE_HEADERS) as resp:
            if resp.status == 403:
                raise RuntimeError("Steam Web API Key 无效或被拒绝（HTTP 403）")
            if resp.status != 200:
                raise RuntimeError(f"Steam GetPlayerSummaries HTTP {resp.status}")
            payload = await resp.json()
        players = ((payload.get("response") or {}).get("players")) or []
        if not players:
            raise RuntimeError(f"未查到 SteamID {steam_id} 的玩家资料")
        return dict(players[0])

    async def _fetch_recent_games(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        steam_id: str,
        *,
        count: int = 6,
    ) -> tuple[int, list[dict[str, Any]]]:
        url = f"{self._api_base.rstrip('/')}/IPlayerService/GetRecentlyPlayedGames/v1/"
        params = {"key": api_key, "steamid": steam_id, "count": str(max(1, min(20, count)))}
        async with session.get(url, params=params, headers=_BASE_HEADERS) as resp:
            if resp.status == 403:
                raise RuntimeError("Steam Web API Key 无效或被拒绝（HTTP 403）")
            if resp.status != 200:
                raise RuntimeError(f"Steam GetRecentlyPlayedGames HTTP {resp.status}")
            payload = await resp.json()
        r = payload.get("response") or {}
        games = r.get("games") or []
        return int(r.get("total_count") or len(games)), list(games)

    async def _fetch_owned_games(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        steam_id: str,
    ) -> tuple[int, list[dict[str, Any]]]:
        url = f"{self._api_base.rstrip('/')}/IPlayerService/GetOwnedGames/v1/"
        params = {
            "key": api_key,
            "steamid": steam_id,
            "include_appinfo": "1",
            "include_played_free_games": "1",
        }
        async with session.get(url, params=params, headers=_BASE_HEADERS) as resp:
            if resp.status == 403:
                raise RuntimeError("Steam Web API Key 无效或被拒绝（HTTP 403）")
            if resp.status != 200:
                raise RuntimeError(f"Steam GetOwnedGames HTTP {resp.status}")
            payload = await resp.json()
        r = payload.get("response") or {}
        games = r.get("games") or []
        return int(r.get("game_count") or len(games)), list(games)

    async def _fetch_achievements(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        steam_id: str,
        appid: int,
    ) -> dict[str, Any]:
        url = f"{self._api_base.rstrip('/')}/ISteamUserStats/GetPlayerAchievements/v1/"
        params = {"key": api_key, "steamid": steam_id, "appid": str(appid), "l": "schinese"}
        async with session.get(url, params=params, headers=_BASE_HEADERS) as resp:
            if resp.status == 400:
                return {"ok": False, "reason": "该游戏可能没有 Steam 成就系统或暂不支持查询"}
            if resp.status == 403:
                return {"ok": False, "reason": "无法读取成就：请确认 API Key 有效且 Steam 隐私设置中「游戏详情」已设为公开"}
            if resp.status != 200:
                raise RuntimeError(f"Steam GetPlayerAchievements HTTP {resp.status}")
            payload = await resp.json()
        ps = payload.get("playerstats") or {}
        if not ps.get("success"):
            err = str(ps.get("error") or "成就数据不可用")
            return {"ok": False, "reason": err}
        ach_list = ps.get("achievements") or []
        if not ach_list:
            return {"ok": False, "reason": "该游戏暂无成就数据"}
        total = len(ach_list)
        unlocked = [a for a in ach_list if int(a.get("achieved") or 0) == 1]
        unlocked.sort(key=lambda x: int(x.get("unlocktime") or 0), reverse=True)
        return {
            "ok": True,
            "game_name": str(ps.get("gameName") or f"AppID {appid}"),
            "total": total,
            "unlocked_count": len(unlocked),
            "percent": round(len(unlocked) * 100.0 / total, 1) if total else 0.0,
            "recent_unlocked": [
                str(a.get("name") or a.get("apiname") or "").strip()
                for a in unlocked[:5]
                if (a.get("name") or a.get("apiname"))
            ],
        }

    async def enrich_message(
        self,
        text: str,
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
    ) -> str | None:
        if str(config.get("auto_parse_links") or "on") != "on":
            return None
        m = _STEAM_APP_URL_RE.search(text or "")
        if not m:
            return None
        appid = int(m.group(1))
        cc = self._store_cc(config)
        try:
            timeout = aiohttp.ClientTimeout(total=6.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                info = await self._fetch_app_details(session, appid, cc=cc)
            return self._format_game_summary(info, cc) + "（回复时直接聊游戏与 AppID 即可，不要输出网址）"
        except Exception as err:
            logger.debug("Steam 链接自动预解析跳过: %s", err)
            return None

    async def refresh_cache(self, config: dict[str, Any], secrets: dict[str, str]) -> str | None:
        api_key = str(secrets.get("api_key") or "").strip()
        raw_sid = str(config.get("steam_id") or "").strip()
        if not api_key or not raw_sid or str(config.get("inject_ambient_status") or "on") != "on":
            return None
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            steam_id = await self._resolve_steam_id(session, raw_sid, api_key)
            player = await self._fetch_player_summary(session, api_key, steam_id)
            _total, recent = await self._fetch_recent_games(session, api_key, steam_id, count=3)

        name = str(player.get("personaname") or "主人").strip()
        playing = str(player.get("gameextrainfo") or "").strip()
        state_label = _PERSONA_STATES.get(int(player.get("personastate") or 0), "未知")
        if playing:
            line = f"主人 Steam（{name}）此刻正在玩《{playing}》"
        else:
            line = f"主人 Steam（{name}）当前{state_label}"
        if recent:
            top_parts = [
                f"《{g.get('name')}》({_fmt_hours(g.get('playtime_2weeks'))})"
                for g in recent[:2]
                if g.get("name")
            ]
            if top_parts:
                line += f"；近两周常玩：{'、'.join(top_parts)}"
        self._ambient_cache = (time.time(), line)
        return line

    def get_cached_ambient(self, config: dict[str, Any]) -> str | None:
        if str(config.get("inject_ambient_status") or "on") != "on":
            return None
        if not self._ambient_cache:
            return None
        if (time.time() - self._ambient_cache[0]) > _AMBIENT_TTL_SEC:
            return None
        return self._ambient_cache[1]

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
        cc = self._store_cc(config)
        timeout = aiohttp.ClientTimeout(total=9.0)

        if action == "search_game":
            query = str(p.get("query") or p.get("keyword") or "").strip()
            if not query:
                return ActionResult(ok=False, summary="缺少要搜索的游戏关键词。", error="missing_query")
            limit = max(1, min(8, int(p.get("limit") or 5)))
            async with aiohttp.ClientSession(timeout=timeout) as session:
                items = await self._search_store(session, query, cc=cc, limit=limit)
            if not items:
                return ActionResult(ok=True, summary=f"在 Steam 商店没搜到与「{query}」相关的游戏。", needs_followup=True)
            lines = [
                f"{i}. 《{it['name']}》（AppID: {it['appid']}）· {it['price_text']}"
                for i, it in enumerate(items, start=1)
            ]
            return ActionResult(
                ok=True,
                summary=f"Steam 商店搜索「{query}」结果：\n" + "\n".join(lines),
                data={"count": len(items), "items": items},
                needs_followup=True,
            )

        if action == "get_game":
            appid_raw = str(p.get("appid") or "").strip()
            url_raw = str(p.get("url") or "").strip()
            query_raw = str(p.get("query") or p.get("keyword") or "").strip()
            appid = int(appid_raw) if appid_raw.isdigit() else 0
            if not appid and url_raw:
                m = _STEAM_APP_URL_RE.search(url_raw)
                if m:
                    appid = int(m.group(1))
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if not appid and query_raw:
                    hits = await self._search_store(session, query_raw, cc=cc, limit=1)
                    if not hits:
                        return ActionResult(ok=False, summary=f"在 Steam 商店没找到「{query_raw}」。", error="not_found")
                    appid = int(hits[0]["appid"])
                if not appid:
                    return ActionResult(ok=False, summary="缺少游戏 AppID、商店链接或游戏名称。", error="missing_appid")
                info = await self._fetch_app_details(session, appid, cc=cc)
                cover_policy = str(config.get("send_cover") or "on_request")
                want_cover = (
                    cover_policy == "always"
                    or (cover_policy == "on_request" and str(p.get("with_cover") or "").lower() in ("true", "1", "yes"))
                )
                media_bytes: bytes | None = None
                media_mime = ""
                media_caption = ""
                if want_cover and info.get("header_image"):
                    dl = await self._download_cover(session, info["header_image"])
                    if dl is not None:
                        media_bytes, media_mime = dl
                        media_caption = f"Steam · {info['name'][:30]}（{info['appid']}）"
            summary = self._format_game_summary(info, cc)
            if media_bytes:
                summary += "（已附带游戏封面图，系统会直接发出图片，回复正文不要输出网址）"
            return ActionResult(
                ok=True,
                summary=summary,
                data=info,
                needs_followup=True,
                media_bytes=media_bytes,
                media_mime=media_mime,
                media_caption=media_caption,
            )

        # 以下为个人状态读取动作，需要 Steam Web API Key + SteamID
        api_key = str(secrets.get("api_key") or "").strip()
        raw_sid = str(config.get("steam_id") or "").strip()
        if not api_key or not raw_sid:
            return ActionResult(
                ok=False,
                summary="尚未配置 Steam Web API Key 或 SteamID，请先在控制台「拓展功能与连接 → Steam」填写后再试（免 Key 查商店与折扣不受影响）。",
                error="not_configured",
            )

        async with aiohttp.ClientSession(timeout=timeout) as session:
            steam_id = await self._resolve_steam_id(session, raw_sid, api_key)

            if action == "get_status":
                player = await self._fetch_player_summary(session, api_key, steam_id)
                name = str(player.get("personaname") or "主人").strip()
                playing = str(player.get("gameextrainfo") or "").strip()
                state_label = _PERSONA_STATES.get(int(player.get("personastate") or 0), "未知")
                if playing:
                    gid = str(player.get("gameid") or "").strip()
                    summary = f"Steam（{name}）当前正在玩《{playing}》{f'（AppID: {gid}）' if gid else ''}，状态：{state_label}。"
                else:
                    summary = f"Steam（{name}）当前状态：{state_label}，暂时没有正在游玩的游戏。"
                return ActionResult(
                    ok=True,
                    summary=summary,
                    data={"personaname": name, "state": state_label, "playing": playing, "steamid": steam_id},
                    needs_followup=True,
                )

            if action == "get_recent_games":
                limit = max(1, min(10, int(p.get("limit") or 6)))
                total, games = await self._fetch_recent_games(session, api_key, steam_id, count=limit)
                if not games:
                    return ActionResult(
                        ok=True,
                        summary="近两周没有查到 Steam 游玩记录（也可能是 Steam 隐私设置中「游戏详情」未公开）。",
                        data={"total_count": 0},
                        needs_followup=True,
                    )
                lines = [
                    f"{i}. 《{g.get('name')}》（AppID: {g.get('appid')}）· 近两周 {_fmt_hours(g.get('playtime_2weeks'))} / 总计 {_fmt_hours(g.get('playtime_forever'))}"
                    for i, g in enumerate(games[:limit], start=1)
                ]
                return ActionResult(
                    ok=True,
                    summary=f"Steam 近两周玩过 {total} 款游戏：\n" + "\n".join(lines),
                    data={"total_count": total, "count": len(lines)},
                    needs_followup=True,
                )

            if action == "get_library":
                limit = max(1, min(12, int(p.get("limit") or 8)))
                kw = str(p.get("query") or p.get("keyword") or "").strip().lower()
                total, games = await self._fetch_owned_games(session, api_key, steam_id)
                if not games:
                    return ActionResult(
                        ok=True,
                        summary="未读到 Steam 游戏库数据（请确认隐私设置中「游戏详情」已设为公开）。",
                        data={"game_count": 0},
                        needs_followup=True,
                    )
                if kw:
                    matched = [g for g in games if kw in str(g.get("name") or "").lower()]
                    matched.sort(key=lambda x: int(x.get("playtime_forever") or 0), reverse=True)
                    if not matched:
                        return ActionResult(
                            ok=True,
                            summary=f"在你的 Steam 游戏库（共 {total} 款）里没找到包含「{kw}」的游戏。",
                            data={"game_count": total, "matched": 0},
                            needs_followup=True,
                        )
                    lines = [
                        f"{i}. 《{g.get('name')}》（AppID: {g.get('appid')}）· 累计 {_fmt_hours(g.get('playtime_forever'))}"
                        for i, g in enumerate(matched[:limit], start=1)
                    ]
                    return ActionResult(
                        ok=True,
                        summary=f"在 Steam 游戏库（共 {total} 款）中找到 {len(matched)} 款匹配「{kw}」：\n" + "\n".join(lines),
                        data={"game_count": total, "matched": len(matched)},
                        needs_followup=True,
                    )
                games.sort(key=lambda x: int(x.get("playtime_forever") or 0), reverse=True)
                lines = [
                    f"{i}. 《{g.get('name')}》（AppID: {g.get('appid')}）· 累计 {_fmt_hours(g.get('playtime_forever'))}"
                    for i, g in enumerate(games[:limit], start=1)
                ]
                return ActionResult(
                    ok=True,
                    summary=f"Steam 游戏库共 {total} 款，游玩时长 Top {len(lines)}：\n" + "\n".join(lines),
                    data={"game_count": total, "count": len(lines)},
                    needs_followup=True,
                )

            if action == "get_achievements":
                appid_raw = str(p.get("appid") or "").strip()
                query_raw = str(p.get("query") or p.get("keyword") or "").strip()
                appid = int(appid_raw) if appid_raw.isdigit() else 0
                if not appid and query_raw:
                    # 优先从游戏库精确/模糊反查，确保命中玩家拥有且命名一致的游戏
                    _total, owned = await self._fetch_owned_games(session, api_key, steam_id)
                    q_low = query_raw.lower()
                    hit = next((g for g in owned if q_low in str(g.get("name") or "").lower()), None)
                    if hit and hit.get("appid"):
                        appid = int(hit["appid"])
                    else:
                        store_hits = await self._search_store(session, query_raw, cc=cc, limit=1)
                        if store_hits:
                            appid = int(store_hits[0]["appid"])
                if not appid:
                    return ActionResult(ok=False, summary="缺少要查询成就的游戏 AppID 或游戏名称。", error="missing_appid")
                ach = await self._fetch_achievements(session, api_key, steam_id, appid)
                if not ach.get("ok"):
                    return ActionResult(
                        ok=False,
                        summary=f"未能获取该游戏成就：{ach.get('reason')}",
                        error="achievements_unavailable",
                    )
                summary = (
                    f"《{ach['game_name']}》（AppID: {appid}）成就进度："
                    f"{ach['unlocked_count']}/{ach['total']}（{ach['percent']}%）"
                )
                if ach.get("recent_unlocked"):
                    summary += f"；最近解锁：{'、'.join(ach['recent_unlocked'])}"
                return ActionResult(ok=True, summary=summary, data=ach, needs_followup=True)

        return ActionResult(ok=False, summary=f"Steam 插件不支持动作 {action}", error="unknown_action")

    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        t0 = time.perf_counter()
        cc = self._store_cc(config)
        timeout = aiohttp.ClientTimeout(total=9.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1) 测试免 Key 公共商店与实时在线接口
            ping_url = f"{self._api_base.rstrip('/')}/ISteamWebAPIUtil/GetServerInfo/v1/"
            async with session.get(ping_url, headers=_BASE_HEADERS) as resp:
                if resp.status != 200:
                    return {"ok": False, "detail": f"Steam Web API 连通失败（HTTP {resp.status}）"}
            hits = await self._search_store(session, "Black Myth", cc=cc, limit=1)
            if hits:
                detail = f"免 Key 商店检索正常：《{hits[0]['name']}》{hits[0]['price_text']}"
            else:
                detail = "免 Key Steam API 节点连通正常"

            # 2) 若已配置 API Key + SteamID，测试个人状态读取
            api_key = str(secrets.get("api_key") or "").strip()
            raw_sid = str(config.get("steam_id") or "").strip()
            if api_key and raw_sid:
                steam_id = await self._resolve_steam_id(session, raw_sid, api_key)
                player = await self._fetch_player_summary(session, api_key, steam_id)
                name = str(player.get("personaname") or "").strip() or steam_id
                playing = str(player.get("gameextrainfo") or "").strip()
                state_label = _PERSONA_STATES.get(int(player.get("personastate") or 0), "未知")
                total_recent, _recent = await self._fetch_recent_games(session, api_key, steam_id, count=3)
                status_part = f"正在玩《{playing}》" if playing else state_label
                detail += f" ｜ 个人状态：{name}（{status_part}）· 近两周 {total_recent} 款游戏"
                if total_recent == 0:
                    detail += "（提示：若实际有游玩记录，请把 Steam 隐私设置中的「游戏详情」设为公开）"
            elif api_key and not raw_sid:
                detail += " ｜ 已填 API Key，但尚未填写 SteamID64 或自定义主页名"
            else:
                detail += " ｜ 未配 Key/SteamID（免 Key 查游戏价格/折扣/在线人数正常可用）"
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "detail": detail,
        }


def create_integration() -> SteamIntegration:
    return SteamIntegration()
