"""零申请萌娘百科 & 中文维基百科知识库插件（自动镜像切换 + 跨源兜底 + 安全配图直发）。"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Callable
from urllib.parse import quote, urlparse

import aiohttp

from dafeiyu_lite.integrations.base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_PUBLIC_QUERY,
)
from dafeiyu_lite.qq_media import image_extension

logger = logging.getLogger(__name__)

_USER_AGENT = "DafeiyuLiteBot/0.18 (https://github.com/Zuo-yan/dafeiyu-lite)"
_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "zh-CN,zh;q=0.9",
}

_MOEGIRL_MIRRORS: tuple[str, ...] = (
    "https://moegirl.uk/api.php",
    "https://moegirl.icu/api.php",
)
_WIKIPEDIA_SEARCH_API = "https://zh.wikipedia.org/w/api.php"
_WIKIPEDIA_SUMMARY_BASE = "https://zh.wikipedia.org/api/rest_v1/page/summary/"

_MAX_IMAGE_BYTES = 3584 * 1024  # 3.5 MiB
_CACHE_TTL_SEC = 900.0          # 15 分钟
_CACHE_MAX_ITEMS = 64

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")

_SKIP_IMAGE_KEYWORDS: tuple[str, ...] = (
    "ambox",
    "disambig",
    "stub",
    "icon",
    "logo",
    "flag",
    "commons",
    "padlock",
    "edit",
    "question",
    "wikisource",
    "crystal",
    "warning",
    "portal",
    "symbol",
    "notice",
    "banner",
)

_EXT_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _strip_html(raw: str) -> str:
    txt = _HTML_TAG_RE.sub("", str(raw or ""))
    txt = html.unescape(txt)
    return _SPACE_RE.sub(" ", txt).strip()


def _truncate_clean(text: str, max_len: int = 520) -> str:
    s = _SPACE_RE.sub(" ", str(text or "")).strip()
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    for sep in ("。", "！", "？", "；", "，"):
        idx = cut.rfind(sep)
        if idx >= int(max_len * 0.6):
            return cut[: idx + 1]
    return cut.rstrip() + "…"


def _is_safe_image_url(url: str, *, allow_local: bool = False) -> bool:
    clean = str(url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if scheme == "https":
        pass
    elif scheme == "http" and allow_local:
        pass
    else:
        return False
    if not allow_local:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            pass
    return True


def _pick_moegirl_image_candidate(pages: dict[str, Any]) -> tuple[str, str] | None:
    """从 MediaWiki generator=images 结果中筛选首张清晰非图标配图。"""
    candidates: list[tuple[int, str, str]] = []
    for page in (pages or {}).values():
        if not isinstance(page, dict):
            continue
        title = str(page.get("title") or "").strip()
        low_title = title.lower()
        if low_title.endswith(".svg"):
            continue
        if any(kw in low_title for kw in _SKIP_IMAGE_KEYWORDS):
            continue
        infos = page.get("imageinfo") or []
        if not infos or not isinstance(infos[0], dict):
            continue
        info = infos[0]
        mime = str(info.get("mime") or "").lower()
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            continue
        w = int(info.get("width") or 0)
        h = int(info.get("height") or 0)
        if (w and w < 180) or (h and h < 180):
            continue
        url = str(info.get("thumburl") or info.get("url") or "").strip()
        if not url:
            continue
        # 优先选择分辨率适中、横纵比正常的立绘/配图
        area_score = min(w * h, 1600 * 1600) if (w and h) else 300000
        candidates.append((area_score, url, title.removeprefix("File:")))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1], candidates[0][2]


class WikiMoegirlIntegration(BaseIntegration):
    """零申请知识库插件：萌娘百科（ACG/梗/角色）+ 中文维基百科（通用科普）。"""

    service_id = "wiki_moegirl"
    display_name = "萌娘百科 & 维基百科"
    plugin_version = "1.0.1"
    region = "cn"
    auth_mode = "none"
    category = "knowledge"
    description = (
        "聊天中随时查阅二次元角色、动画、游戏、网络热梗与通用百科词条摘要；"
        "萌娘百科与中文维基双源互补，问到不熟的梗或科普时直接讲清楚，想看角色/词条配图也能直接发进聊天。"
    )
    is_personal_ambient = False

    def __init__(self) -> None:
        self._cache: OrderedDict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = OrderedDict()
        # 测试时可覆写端点以对接本地 mock server
        self._moegirl_mirrors_override: list[str] | None = None
        self._wikipedia_search_url: str = _WIKIPEDIA_SEARCH_API
        self._wikipedia_summary_base: str = _WIKIPEDIA_SUMMARY_BASE
        self._allow_local_urls: bool = False

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": True,
            "default_source": "auto",
            "moegirl_mirror": "auto",
            "send_image": "on_request",
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "default_source",
                "label": "默认查询策略",
                "type": "select",
                "default": "auto",
                "options": [
                    {"value": "auto", "label": "智能分流并自动跨源兜底（推荐）"},
                    {"value": "moegirl", "label": "优先萌娘百科（ACG/二次元/梗）"},
                    {"value": "wikipedia", "label": "优先中文维基百科（通用科普）"},
                ],
            },
            {
                "key": "moegirl_mirror",
                "label": "萌娘百科 API 镜像源",
                "type": "select",
                "default": "auto",
                "options": [
                    {"value": "auto", "label": "自动故障切换（moegirl.uk → moegirl.icu）"},
                    {"value": "https://moegirl.uk/api.php", "label": "仅使用 moegirl.uk"},
                    {"value": "https://moegirl.icu/api.php", "label": "仅使用 moegirl.icu"},
                ],
            },
            {
                "key": "send_image",
                "label": "词条配图发送策略（经 QQ 富媒体直发，不发裸链接）",
                "type": "select",
                "default": "on_request",
                "options": [
                    {"value": "on_request", "label": "仅用户明确要求看图/配图时附带（推荐）"},
                    {"value": "always", "label": "查到清晰配图时自动附带"},
                    {"value": "off", "label": "仅返回文字摘要，不发配图"},
                ],
            },
        ]

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return (
            ActionSpec(
                name="lookup_wiki",
                description=(
                    "查询萌娘百科（二次元/ACG/动画/游戏/角色/网络梗）或中文维基百科"
                    "（通用科普/历史/科技/人物）的词条摘要，可选附带清晰词条配图"
                ),
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint=(
                    '{"query": "词条或梗名", '
                    '"source": "auto|moegirl|wikipedia（可选）", '
                    '"with_image": false（用户想看图/立绘/配图时填 true）}'
                ),
                needs_followup=True,
            ),
        )

    def _mirror_list(self, config: dict[str, Any]) -> list[str]:
        if self._moegirl_mirrors_override is not None:
            return list(self._moegirl_mirrors_override)
        choice = str(config.get("moegirl_mirror") or "auto").strip()
        if choice in _MOEGIRL_MIRRORS:
            return [choice]
        return list(_MOEGIRL_MIRRORS)

    async def _download_wiki_image(self, session: aiohttp.ClientSession, url: str) -> tuple[bytes, str] | None:
        if not _is_safe_image_url(url, allow_local=self._allow_local_urls):
            return None
        try:
            async with session.get(url, headers=_HEADERS, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                if resp.content_length and resp.content_length > _MAX_IMAGE_BYTES:
                    return None
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > _MAX_IMAGE_BYTES:
                        return None
            raw = bytes(buf)
            ext = image_extension(raw)
            if ext not in _EXT_TO_MIME:
                return None
            return raw, _EXT_TO_MIME[ext]
        except Exception as err:
            logger.debug("下载百科配图失败（已忽略，继续返回文字摘要）: %s", err)
            return None

    async def _query_moegirl(
        self,
        session: aiohttp.ClientSession,
        query: str,
        config: dict[str, Any],
        *,
        want_image: bool,
    ) -> dict[str, Any] | None:
        last_err = ""
        for mirror_url in self._mirror_list(config):
            try:
                # 1) 搜索匹配词条
                s_params = {
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": "4",
                    "format": "json",
                }
                async with session.get(mirror_url, params=s_params, headers=_HEADERS) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}")
                    s_data = await resp.json()
                hits = ((s_data.get("query") or {}).get("search")) or []
                if not hits:
                    return None
                title = str(hits[0].get("title") or "").strip()
                snippet = _strip_html(str(hits[0].get("snippet") or ""))
                if not title:
                    return None

                # 2) 提取纯文本导语
                e_params = {
                    "action": "query",
                    "titles": title,
                    "prop": "extracts",
                    "exintro": "1",
                    "explaintext": "1",
                    "exchars": "600",
                    "redirects": "1",
                    "format": "json",
                }
                extract = ""
                async with session.get(mirror_url, params=e_params, headers=_HEADERS) as e_resp:
                    if e_resp.status == 200:
                        e_data = await e_resp.json()
                        pages = (e_data.get("query") or {}).get("pages") or {}
                        first_page = next(iter(pages.values()), {}) if isinstance(pages, dict) else {}
                        if isinstance(first_page, dict):
                            title = str(first_page.get("title") or title).strip()
                            extract = _strip_html(str(first_page.get("extract") or ""))
                if not extract:
                    # 若导语为空，拼合搜索片段兜底
                    fallback_parts = [_strip_html(str(h.get("snippet") or "")) for h in hits[:2]]
                    extract = "；".join(p for p in fallback_parts if p) or snippet
                if not extract:
                    return None

                # 3) 按需拉取清晰非图标配图
                media_bytes: bytes | None = None
                media_mime = ""
                media_caption = ""
                if want_image:
                    img_params = {
                        "action": "query",
                        "titles": title,
                        "generator": "images",
                        "gimlimit": "12",
                        "prop": "imageinfo",
                        "iiprop": "url|mime|size",
                        "iiurlwidth": "640",
                        "redirects": "1",
                        "format": "json",
                    }
                    try:
                        async with session.get(mirror_url, params=img_params, headers=_HEADERS) as i_resp:
                            if i_resp.status == 200:
                                i_data = await i_resp.json()
                                pages = (i_data.get("query") or {}).get("pages") or {}
                                picked = _pick_moegirl_image_candidate(pages)
                                if picked is not None:
                                    img_url, img_name = picked
                                    dl = await self._download_wiki_image(session, img_url)
                                    if dl is not None:
                                        media_bytes, media_mime = dl
                                        media_caption = f"萌娘百科 · {title}（{img_name[:32]}）"
                    except Exception:
                        pass

                host = urlparse(mirror_url).hostname or "moegirl"
                return {
                    "source": "moegirl",
                    "source_label": f"萌娘百科（{host}）",
                    "title": title,
                    "extract": _truncate_clean(extract, 520),
                    "media_bytes": media_bytes,
                    "media_mime": media_mime,
                    "media_caption": media_caption,
                }
            except Exception as err:
                last_err = f"{mirror_url}: {type(err).__name__}: {err}"
                logger.info("萌娘百科镜像请求失败，尝试下一镜像：%s", last_err)
                continue
        if last_err:
            raise RuntimeError(f"萌娘百科镜像均不可用（{last_err}）")
        return None

    async def _query_wikipedia(
        self,
        session: aiohttp.ClientSession,
        query: str,
        *,
        want_image: bool,
    ) -> dict[str, Any] | None:
        s_params = {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": "3",
            "uselang": "zh-cn",
            "format": "json",
        }
        async with session.get(self._wikipedia_search_url, params=s_params, headers=_HEADERS) as resp:
            if resp.status != 200:
                raise RuntimeError(f"中文维基搜索 HTTP {resp.status}")
            s_data = await resp.json()
        hits = ((s_data.get("query") or {}).get("search")) or []
        if not hits:
            return None

        picked_summary: dict[str, Any] | None = None
        for hit in hits[:2]:
            title = str(hit.get("title") or "").strip()
            if not title:
                continue
            sum_url = f"{self._wikipedia_summary_base}{quote(title, safe='')}"
            async with session.get(sum_url, headers=_HEADERS) as sr:
                if sr.status != 200:
                    continue
                d = await sr.json()
            if not isinstance(d, dict):
                continue
            if d.get("type") == "disambiguation":
                if picked_summary is None:
                    picked_summary = d
                continue
            if str(d.get("extract") or "").strip():
                picked_summary = d
                break

        if picked_summary is None:
            return None
        title = str(picked_summary.get("title") or hits[0].get("title") or query).strip()
        extract = _strip_html(str(picked_summary.get("extract") or ""))
        if not extract:
            extract = _strip_html(str(hits[0].get("snippet") or ""))
        if not extract:
            return None

        media_bytes: bytes | None = None
        media_mime = ""
        media_caption = ""
        if want_image:
            thumb_url = str(((picked_summary.get("thumbnail") or {}).get("source")) or "").strip()
            if thumb_url:
                dl = await self._download_wiki_image(session, thumb_url)
                if dl is not None:
                    media_bytes, media_mime = dl
                    media_caption = f"中文维基百科 · {title}"

        return {
            "source": "wikipedia",
            "source_label": "中文维基百科",
            "title": title,
            "extract": _truncate_clean(extract, 520),
            "media_bytes": media_bytes,
            "media_mime": media_mime,
            "media_caption": media_caption,
        }

    def _source_order(self, req_source: str, config: dict[str, Any]) -> list[str]:
        s = (req_source or "").strip().lower()
        if s not in ("auto", "moegirl", "wikipedia"):
            s = str(config.get("default_source") or "auto").strip().lower()
        if s == "wikipedia":
            return ["wikipedia", "moegirl"]
        # auto / moegirl 默认萌娘优先、中文维基兜底（覆盖二次元梗且兼顾通用百科）
        return ["moegirl", "wikipedia"]

    def _should_fetch_image(self, params: dict[str, Any], config: dict[str, Any]) -> bool:
        policy = str(config.get("send_image") or "on_request").strip().lower()
        if policy == "off":
            return False
        if policy == "always":
            return True
        raw_flag = (params or {}).get("with_image")
        if isinstance(raw_flag, bool):
            return raw_flag
        return str(raw_flag or "").strip().lower() in ("1", "true", "yes")

    async def lookup(
        self,
        query: str,
        *,
        req_source: str = "auto",
        want_image: bool = False,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        clean_q = str(query or "").strip()
        if not clean_q:
            raise ValueError("缺少要查询的词条名")
        cfg = config or self.default_config()
        order = self._source_order(req_source, cfg)
        cache_key = (order[0], clean_q.lower(), bool(want_image))
        now = time.time()
        cached = self._cache.get(cache_key)
        if cached and (now - cached[0]) < _CACHE_TTL_SEC:
            self._cache.move_to_end(cache_key)
            return dict(cached[1])

        errors: list[str] = []
        result: dict[str, Any] | None = None
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for src in order:
                try:
                    if src == "moegirl":
                        hit = await self._query_moegirl(session, clean_q, cfg, want_image=want_image)
                    else:
                        hit = await self._query_wikipedia(session, clean_q, want_image=want_image)
                    if hit is not None:
                        result = hit
                        break
                except Exception as err:
                    errors.append(f"{src}: {err}")
                    continue

        if result is not None:
            self._cache[cache_key] = (now, dict(result))
            self._cache.move_to_end(cache_key)
            while len(self._cache) > _CACHE_MAX_ITEMS:
                self._cache.popitem(last=False)
            return result
        if errors and len(errors) == len(order):
            raise RuntimeError("；".join(errors))
        return None

    async def execute_action(
        self,
        action: str,
        params: dict[str, Any],
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
        update_config: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ActionResult:
        if action != "lookup_wiki":
            return ActionResult(ok=False, summary=f"百科插件不支持动作 {action}", error="unknown_action")
        query = str((params or {}).get("query") or "").strip()
        if not query:
            return ActionResult(ok=False, summary="缺少要查询的词条名", error="missing_query")
        req_source = str((params or {}).get("source") or "auto").strip().lower()
        want_image = self._should_fetch_image(params or {}, config)
        hit = await self.lookup(query, req_source=req_source, want_image=want_image, config=config)
        if hit is None:
            return ActionResult(
                ok=True,
                summary=f"在萌娘百科与中文维基百科里都没有找到「{query}」的明确词条。",
                needs_followup=True,
            )
        img_note = "（已附带清晰词条配图，系统会直接发出图片，回复正文无需输出网址）" if hit.get("media_bytes") else ""
        summary = f"【{hit['source_label']} · {hit['title']}】{hit['extract']}{img_note}"
        return ActionResult(
            ok=True,
            summary=summary,
            data={
                "source": hit["source"],
                "title": hit["title"],
                "extract": hit["extract"],
                "has_image": bool(hit.get("media_bytes")),
            },
            needs_followup=True,
            media_bytes=hit.get("media_bytes"),
            media_mime=str(hit.get("media_mime") or ""),
            media_caption=str(hit.get("media_caption") or ""),
        )

    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        t0 = time.perf_counter()
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            moe_res, wiki_res = await asyncio.gather(
                self._query_moegirl(session, "初音未来", config, want_image=False),
                self._query_wikipedia(session, "萌娘百科", want_image=False),
                return_exceptions=True,
            )
        latency = round((time.perf_counter() - t0) * 1000.0, 1)
        parts: list[str] = []
        ok_any = False
        if isinstance(moe_res, dict):
            ok_any = True
            parts.append(f"萌娘百科正常（{moe_res['source_label']}：{moe_res['title']}）")
        else:
            parts.append(f"萌娘百科异常（{moe_res}）")
        if isinstance(wiki_res, dict):
            ok_any = True
            parts.append(f"中文维基正常（{wiki_res['title']}）")
        else:
            parts.append(f"中文维基异常（{wiki_res}）")
        return {
            "ok": ok_any,
            "latency_ms": latency,
            "detail": " ｜ ".join(parts),
        }


def create_integration() -> WikiMoegirlIntegration:
    return WikiMoegirlIntegration()
