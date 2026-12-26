"""大肥鱼认知档案、性格调教、手账印象与双渠道地图（高德 / Google Maps）客户端。"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import time
from pathlib import Path
from typing import Any

import aiohttp

from .api_secrets import mask_secret
from .integrations.base import ActionResult

logger = logging.getLogger(__name__)

VALID_MAP_PROVIDERS = ("auto", "amap", "google")
VALID_REPLY_LENGTHS = ("default", "concise", "balanced", "detailed")
VALID_SLEEP_POLICIES = ("default", "respect_memory", "gentle", "never")
VALID_GROUP_LOC_VIS = ("city", "hidden")
VALID_LIFE_INFLUENCES = ("off", "gentle", "vivid")

_CLINGINESS_DESC = {
    1: "独立克制，保持清爽距离感",
    2: "偏独立，偶尔撒个小娇",
    3: "适度亲近，自然贴心陪伴",
    4: "偏黏人，爱撒娇求关注",
    5: "超级贴贴，热情黏着主人不放",
}
_TEASING_DESC = {
    1: "乖巧软萌，几乎不毒舌",
    2: "温和顺毛，偶尔轻声打趣",
    3: "活泼灵动，适度吐槽接梗",
    4: "嘴硬心软，爱精准吐槽调侃",
    5: "机灵小毒舌，接梗犀利但绝不伤人",
}
_WARMTH_DESC = {
    1: "干脆直给，偏理性务实",
    2: "平和自然，点到为止的关心",
    3: "友善暖心，懂得共情接话",
    4: "温柔体贴，细腻照顾情绪",
    5: "极度治愈温柔，情绪价值拉满",
}
_REPLY_LEN_DESC = {
    "concise": "平时回复偏精简干脆，少啰嗦直击要点（正经问答仍保持完整准确）",
    "balanced": "回复详略自然均衡，闲聊轻快、认真聊时写得饱满",
    "detailed": "回复偏丰富细腻，喜欢多聊细节与延伸陪伴（避免刷屏）",
}
_SLEEP_POLICY_DESC = {
    "respect_memory": "严格尊重主人长期记忆中的作息习惯（如上夜班/熬夜习惯），绝不违背记忆盲目催睡觉",
    "gentle": "若主人非夜班且深夜未睡，可偶尔轻声关心一句但不强迫说教",
    "never": "无论几点都绝不主动催主人去睡觉，完全尊重主人自己的作息安排",
}

# 常用机器人驻地/主流云机房快捷坐标（覆盖北美、亚太、欧洲及国内常见城市）
_KNOWN_BOT_COORDS: dict[str, tuple[float, float]] = {
    "oregon": (45.5946, -121.1787),
    "the dalles": (45.5946, -121.1787),
    "俄勒冈": (45.5946, -121.1787),
    "portland": (45.5152, -122.6784),
    "波特兰": (45.5152, -122.6784),
    "seattle": (47.6062, -122.3321),
    "西雅图": (47.6062, -122.3321),
    "san francisco": (37.7749, -122.4194),
    "旧金山": (37.7749, -122.4194),
    "san jose": (37.3382, -121.8863),
    "硅谷": (37.3875, -122.0575),
    "los angeles": (34.0522, -118.2437),
    "洛杉矶": (34.0522, -118.2437),
    "iowa": (41.2619, -95.8608),
    "爱荷华": (41.2619, -95.8608),
    "virginia": (39.0438, -77.4874),
    "弗吉尼亚": (39.0438, -77.4874),
    "new york": (40.7128, -74.0060),
    "纽约": (40.7128, -74.0060),
    "chicago": (41.8781, -87.6298),
    "芝加哥": (41.8781, -87.6298),
    "dallas": (32.7767, -96.7970),
    "达拉斯": (32.7767, -96.7970),
    "tokyo": (35.6762, 139.6503),
    "东京": (35.6762, 139.6503),
    "osaka": (34.6937, 135.5023),
    "大阪": (34.6937, 135.5023),
    "seoul": (37.5665, 126.9780),
    "首尔": (37.5665, 126.9780),
    "singapore": (1.3521, 103.8198),
    "新加坡": (1.3521, 103.8198),
    "hong kong": (22.3193, 114.1694),
    "香港": (22.3193, 114.1694),
    "taipei": (25.0330, 121.5654),
    "台北": (25.0330, 121.5654),
    "台湾": (24.0518, 120.5161),
    "sydney": (-33.8688, 151.2093),
    "悉尼": (-33.8688, 151.2093),
    "london": (51.5072, -0.1276),
    "伦敦": (51.5072, -0.1276),
    "frankfurt": (50.1109, 8.6821),
    "法兰克福": (50.1109, 8.6821),
    "amsterdam": (52.3676, 4.9041),
    "阿姆斯特丹": (52.3676, 4.9041),
    "paris": (48.8566, 2.3522),
    "巴黎": (48.8566, 2.3522),
    "shanghai": (31.2304, 121.4737),
    "上海": (31.2304, 121.4737),
    "beijing": (39.9042, 116.4074),
    "北京": (39.9042, 116.4074),
    "shenzhen": (22.5431, 114.0579),
    "深圳": (22.5431, 114.0579),
    "guangzhou": (23.1291, 113.2644),
    "广州": (23.1291, 113.2644),
    "hangzhou": (30.2741, 120.1551),
    "杭州": (30.2741, 120.1551),
    "chengdu": (30.5728, 104.0668),
    "成都": (30.5728, 104.0668),
    "nanjing": (32.0603, 118.7969),
    "南京": (32.0603, 118.7969),
    "wuhan": (30.5928, 114.3055),
    "武汉": (30.5928, 114.3055),
    "chongqing": (29.5630, 106.5516),
    "重庆": (29.5630, 106.5516),
}


# ==================== GCJ-02 ⇄ WGS-84 纯 Python 坐标换算 ====================

_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323


def _out_of_china(lat: float, lon: float) -> bool:
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    """将 WGS-84 坐标转换为中国火星坐标 GCJ-02（海外坐标原样返回）。"""
    if _out_of_china(lat, lon):
        return lat, lon
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrtmagic) * _PI)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return round(lat + dlat, 6), round(lon + dlon, 6)


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """将高德 GCJ-02 坐标反算为高精度 WGS-84 坐标（供 Open-Meteo / Google Maps 使用）。"""
    if _out_of_china(lat, lon):
        return lat, lon
    glat, glon = wgs84_to_gcj02(lat, lon)
    return round(lat * 2 - glat, 6), round(lon * 2 - glon, 6)


def format_region_public_label(region_value: str) -> str:
    """将四级级联值（如 CN|江苏省|常州市|武进区、US|俄勒冈州）清洗为简洁可读地名。"""
    s = str(region_value or "").strip()
    if not s or s == "__sync_spacetime__":
        return ""
    if "|" not in s:
        return s[:60]
    parts = [p.strip() for p in s.split("|") if p.strip()]
    if not parts:
        return ""
    if parts[0].upper() == "CN":
        clean = [p for p in parts[1:] if p not in ("市辖区", "县")]
        return "·".join(clean)[:60]
    return "·".join(parts[1:] or parts)[:60]


def infer_bot_coords(label: str) -> tuple[float, float] | None:
    low = str(label or "").strip().lower()
    if not low:
        return None
    for key, coords in _KNOWN_BOT_COORDS.items():
        if key in low:
            return coords
    return None


def default_cognition_profile(
    *,
    user_location: str = "中国（北京时间）",
    user_timezone: str = "Asia/Shanghai",
    bot_location: str = "云端海屿",
    bot_timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    bot_coords = infer_bot_coords(bot_location)
    return {
        "owner": {
            "nickname": "",
            "call_me": "",
            "bio": "",
            "region_value": "",
            "city_label": user_location or "中国（北京时间）",
            "detail_address": "",
            "formatted_address": "",
            "lat": None,
            "lon": None,
            "gcj_lat": None,
            "gcj_lon": None,
            "timezone": user_timezone or "Asia/Shanghai",
            "group_location_visibility": "city",
        },
        "bot": {
            "location_label": bot_location or "云端海屿",
            "timezone": bot_timezone or "Asia/Shanghai",
            "lat": bot_coords[0] if bot_coords else None,
            "lon": bot_coords[1] if bot_coords else None,
            "bot_weather_enabled": True,
        },
        "maps": {
            "provider": "auto",
            "nearby_enabled": True,
        },
        "tuning": {
            "clinginess": 0,
            "teasing": 0,
            "warmth": 0,
            "reply_length": "default",
            "sleep_reminder_policy": "default",
            "proactive_care": True,
            "life_influence": "gentle",
            "custom_directives": "",
        },
        "impression": {
            "bond_title": "海屿手账的专属主人",
            "mood": "元气值班中",
            "mood_note": "正在小岛上晃尾巴，等主人随时来聊天~",
            "summary": "还没有生成过专属手账印象呢！点击「让大肥鱼重写印象」，本鱼会根据长期记忆和近期聊天，亲手写下对你的第一人称印象手账~",
            "tags": ["海屿搭档", "等待了解"],
            "manual_note": "",
            "inject_to_prompt": False,
            "locked": False,
            "auto_refresh_hours": 72,
            "updated_at": 0.0,
            "source_memory_count": 0,
            "source_turn_count": 0,
        },
    }


def _deep_merge(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (incoming or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class CognitionSecretStore:
    """独立受限权限（chmod 600）地图 API 密钥文件存储，严格脱敏。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _read_raw(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            "amap_api_key": str(raw.get("amap_api_key") or "").strip(),
            "google_maps_api_key": str(raw.get("google_maps_api_key") or "").strip(),
        }

    def _write_raw(self, data: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def get_key(self, provider: str) -> str:
        raw = self._read_raw()
        if provider == "amap":
            return raw.get("amap_api_key") or os.environ.get("DAFEIYU_AMAP_API_KEY", "").strip()
        if provider == "google":
            return raw.get("google_maps_api_key") or os.environ.get("DAFEIYU_GOOGLE_MAPS_API_KEY", "").strip()
        return ""

    def update(self, *, amap_api_key: str | None = None, google_maps_api_key: str | None = None) -> dict[str, Any]:
        cur = self._read_raw()
        if amap_api_key is not None and amap_api_key.strip():
            cur["amap_api_key"] = amap_api_key.strip()
        if google_maps_api_key is not None and google_maps_api_key.strip():
            cur["google_maps_api_key"] = google_maps_api_key.strip()
        self._write_raw(cur)
        return self.masked_summary()

    def clear_provider(self, provider: str) -> dict[str, Any]:
        cur = self._read_raw()
        if provider == "amap":
            cur.pop("amap_api_key", None)
        elif provider == "google":
            cur.pop("google_maps_api_key", None)
        self._write_raw(cur)
        return self.masked_summary()

    def masked_summary(self) -> dict[str, Any]:
        raw = self._read_raw()
        amap_file = raw.get("amap_api_key", "")
        amap_env = os.environ.get("DAFEIYU_AMAP_API_KEY", "").strip()
        amap_eff = amap_file or amap_env

        g_file = raw.get("google_maps_api_key", "")
        g_env = os.environ.get("DAFEIYU_GOOGLE_MAPS_API_KEY", "").strip()
        g_eff = g_file or g_env

        return {
            "amap": {
                "configured": bool(amap_eff),
                "source": "file" if amap_file else ("env" if amap_env else "none"),
                "masked": mask_secret(amap_eff) if amap_eff else "",
            },
            "google": {
                "configured": bool(g_eff),
                "source": "file" if g_file else ("env" if g_env else "none"),
                "masked": mask_secret(g_eff) if g_eff else "",
            },
            "any_configured": bool(amap_eff or g_eff),
        }


class MapServiceClient:
    """高德地图 Web 服务 API & Google Maps Platform 双渠道客户端（零外部依赖）。"""

    def __init__(
        self,
        secret_store: CognitionSecretStore,
        *,
        amap_base_url: str = "https://restapi.amap.com",
        google_base_url: str = "https://maps.googleapis.com",
    ) -> None:
        self.secret_store = secret_store
        self.amap_base_url = amap_base_url.rstrip("/")
        self.google_base_url = google_base_url.rstrip("/")

    def pick_provider(self, preferred: str = "auto", *, is_cn_hint: bool = True) -> str | None:
        pref = (preferred or "auto").strip().lower()
        has_amap = bool(self.secret_store.get_key("amap"))
        has_google = bool(self.secret_store.get_key("google"))
        if pref == "amap":
            return "amap" if has_amap else ("google" if has_google else None)
        if pref == "google":
            return "google" if has_google else ("amap" if has_amap else None)
        if is_cn_hint:
            return "amap" if has_amap else ("google" if has_google else None)
        return "google" if has_google else ("amap" if has_amap else None)

    async def geocode(
        self,
        address: str,
        *,
        city_hint: str = "",
        preferred_provider: str = "auto",
        is_cn_hint: bool = True,
        country_code: str = "",
    ) -> dict[str, Any]:
        clean_addr = str(address or "").strip()
        if not clean_addr:
            raise ValueError("请先填写要解析的地址或地标")
        provider = self.pick_provider(preferred_provider, is_cn_hint=is_cn_hint)
        if not provider:
            raise RuntimeError("尚未配置高德地图或 Google Maps API Key")
        if provider == "amap":
            return await self._geocode_amap(clean_addr, city_hint=city_hint)
        return await self._geocode_google(clean_addr, country_code=country_code)

    async def _geocode_amap(self, address: str, *, city_hint: str = "") -> dict[str, Any]:
        key = self.secret_store.get_key("amap")
        if not key:
            raise RuntimeError("尚未配置高德地图 API Key")
        params: dict[str, str] = {"key": key, "address": address}
        if city_hint:
            params["city"] = city_hint
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.amap_base_url}/v3/geocode/geo", params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"高德地理编码 HTTP {resp.status}")
                payload = await resp.json()
        if str(payload.get("status")) != "1":
            raise RuntimeError(f"高德地理编码失败：{payload.get('info') or payload.get('infocode') or '未知错误'}")
        geocodes = payload.get("geocodes") or []
        if not geocodes:
            raise ValueError(f"高德地图未解析到地址「{address}」")
        hit = geocodes[0]
        loc_str = str(hit.get("location") or "")
        parts = loc_str.split(",")
        if len(parts) != 2:
            raise RuntimeError("高德地理编码返回坐标格式异常")
        gcj_lon, gcj_lat = float(parts[0]), float(parts[1])
        wgs_lat, wgs_lon = gcj02_to_wgs84(gcj_lat, gcj_lon)
        prov = str(hit.get("province") or "").strip() if not isinstance(hit.get("province"), list) else ""
        city = str(hit.get("city") or "").strip() if not isinstance(hit.get("city"), list) else ""
        dist = str(hit.get("district") or "").strip() if not isinstance(hit.get("district"), list) else ""
        pub_parts = [p for p in (prov, city if city != prov else "", dist) if p]
        return {
            "provider": "amap",
            "formatted_address": str(hit.get("formatted_address") or address).strip(),
            "city_label": "·".join(pub_parts) or city or prov or address[:24],
            "province": prov,
            "city": city or prov,
            "district": dist,
            "lat": wgs_lat,
            "lon": wgs_lon,
            "gcj_lat": round(gcj_lat, 6),
            "gcj_lon": round(gcj_lon, 6),
        }

    async def _geocode_google(self, address: str, *, country_code: str = "") -> dict[str, Any]:
        key = self.secret_store.get_key("google")
        if not key:
            raise RuntimeError("尚未配置 Google Maps API Key")
        params: dict[str, str] = {"address": address, "language": "zh-CN", "key": key}
        cc = str(country_code or "").strip().upper()
        if len(cc) == 2 and cc.isascii() and cc.isalpha():
            params["region"] = cc.lower()
            params["components"] = f"country:{cc}"
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.google_base_url}/maps/api/geocode/json", params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Google 地理编码 HTTP {resp.status}")
                payload = await resp.json()
        status = str(payload.get("status") or "")
        if status != "OK":
            err_msg = str(payload.get("error_message") or status or "未知错误")
            raise RuntimeError(f"Google 地理编码失败：{err_msg}")
        results = payload.get("results") or []
        if not results:
            raise ValueError(f"Google Maps 未解析到地址「{address}」")
        hit = results[0]
        loc = (hit.get("geometry") or {}).get("location") or {}
        wgs_lat = round(float(loc["lat"]), 6)
        wgs_lon = round(float(loc["lng"]), 6)
        gcj_lat, gcj_lon = wgs84_to_gcj02(wgs_lat, wgs_lon)
        comps = hit.get("address_components") or []
        country = ""
        admin1 = ""
        locality = ""
        sublocality = ""
        for comp in comps:
            types = set(comp.get("types") or [])
            name = str(comp.get("long_name") or "").strip()
            if "country" in types:
                country = name
            elif "administrative_area_level_1" in types:
                admin1 = name
            elif "locality" in types:
                locality = name
            elif "sublocality" in types or "sublocality_level_1" in types:
                if not sublocality:
                    sublocality = name
        pub_parts = [p for p in (admin1, locality if locality != admin1 else "", sublocality) if p]
        if not pub_parts and country:
            pub_parts = [country]
        return {
            "provider": "google",
            "formatted_address": str(hit.get("formatted_address") or address).strip(),
            "city_label": "·".join(pub_parts) or address[:24],
            "province": admin1,
            "city": locality or admin1,
            "district": sublocality,
            "lat": wgs_lat,
            "lon": wgs_lon,
            "gcj_lat": gcj_lat,
            "gcj_lon": gcj_lon,
        }

    async def search_nearby(
        self,
        keyword: str,
        *,
        lat: float,
        lon: float,
        gcj_lat: float | None = None,
        gcj_lon: float | None = None,
        radius_m: int = 2000,
        limit: int = 5,
        preferred_provider: str = "auto",
    ) -> dict[str, Any]:
        clean_kw = str(keyword or "").strip()
        if not clean_kw:
            raise ValueError("缺少周边搜索关键词")
        radius = max(200, min(10000, int(radius_m or 2000)))
        lim = max(1, min(8, int(limit or 5)))
        is_cn = not _out_of_china(lat, lon)
        provider = self.pick_provider(preferred_provider, is_cn_hint=is_cn)
        if not provider:
            raise RuntimeError("尚未配置高德地图或 Google Maps API Key")

        if provider == "amap":
            glat, glon = (gcj_lat, gcj_lon) if (gcj_lat is not None and gcj_lon is not None) else wgs84_to_gcj02(lat, lon)
            return await self._nearby_amap(clean_kw, glat, glon, radius=radius, limit=lim)
        return await self._nearby_google(clean_kw, lat, lon, radius=radius, limit=lim)

    async def _nearby_amap(
        self,
        keyword: str,
        gcj_lat: float,
        gcj_lon: float,
        *,
        radius: int,
        limit: int,
    ) -> dict[str, Any]:
        key = self.secret_store.get_key("amap")
        params = {
            "key": key,
            "location": f"{gcj_lon:.6f},{gcj_lat:.6f}",
            "keywords": keyword,
            "radius": str(radius),
            "offset": str(limit),
            "page": "1",
            "extensions": "all",
            "sortrule": "weight",
        }
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.amap_base_url}/v3/place/around", params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"高德周边检索 HTTP {resp.status}")
                payload = await resp.json()
        if str(payload.get("status")) != "1":
            raise RuntimeError(f"高德周边检索失败：{payload.get('info') or '未知错误'}")
        pois = payload.get("pois") or []
        items: list[dict[str, Any]] = []
        for p in pois[:limit]:
            biz = p.get("biz_ext") if isinstance(p.get("biz_ext"), dict) else {}
            rating = biz.get("rating")
            cost = biz.get("cost")
            rating_str = str(rating).strip() if rating and not isinstance(rating, list) else ""
            cost_str = str(cost).strip() if cost and not isinstance(cost, list) else ""
            addr_raw = p.get("address")
            addr_str = str(addr_raw).strip() if addr_raw and not isinstance(addr_raw, list) else ""
            items.append(
                {
                    "name": str(p.get("name") or "").strip(),
                    "distance_m": int(float(p.get("distance") or 0)) if str(p.get("distance") or "").strip() else None,
                    "address": addr_str,
                    "rating": rating_str,
                    "cost": cost_str,
                    "type": str(p.get("type") or "").split(";")[-1],
                }
            )
        return {"provider": "amap", "keyword": keyword, "radius_m": radius, "items": items}

    async def _nearby_google(
        self,
        keyword: str,
        lat: float,
        lon: float,
        *,
        radius: int,
        limit: int,
    ) -> dict[str, Any]:
        key = self.secret_store.get_key("google")
        params = {
            "location": f"{lat:.6f},{lon:.6f}",
            "radius": str(radius),
            "keyword": keyword,
            "language": "zh-CN",
            "key": key,
        }
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.google_base_url}/maps/api/place/nearbysearch/json", params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Google 周边检索 HTTP {resp.status}")
                payload = await resp.json()
        status = str(payload.get("status") or "")
        if status not in ("OK", "ZERO_RESULTS"):
            raise RuntimeError(f"Google 周边检索失败：{payload.get('error_message') or status}")
        results = payload.get("results") or []
        items: list[dict[str, Any]] = []
        for p in results[:limit]:
            loc = (p.get("geometry") or {}).get("location") or {}
            dist_m = None
            if "lat" in loc and "lng" in loc:
                dist_m = int(round(_haversine_m(lat, lon, float(loc["lat"]), float(loc["lng"]))))
            items.append(
                {
                    "name": str(p.get("name") or "").strip(),
                    "distance_m": dist_m,
                    "address": str(p.get("vicinity") or p.get("formatted_address") or "").strip(),
                    "rating": str(p.get("rating") or ""),
                    "cost": "",
                    "type": "",
                }
            )
        return {"provider": "google", "keyword": keyword, "radius_m": radius, "items": items}

    async def estimate_route(
        self,
        destination: str,
        *,
        lat: float,
        lon: float,
        gcj_lat: float | None = None,
        gcj_lon: float | None = None,
        mode: str = "driving",
        city_hint: str = "",
        preferred_provider: str = "auto",
    ) -> dict[str, Any]:
        dest = str(destination or "").strip()
        if not dest:
            raise ValueError("缺少目的地名称")
        clean_mode = (mode or "driving").strip().lower()
        if clean_mode not in ("driving", "walking", "transit"):
            clean_mode = "driving"
        is_cn = not _out_of_china(lat, lon)
        provider = self.pick_provider(preferred_provider, is_cn_hint=is_cn)
        if not provider:
            raise RuntimeError("尚未配置高德地图或 Google Maps API Key")

        if provider == "amap":
            glat, glon = (gcj_lat, gcj_lon) if (gcj_lat is not None and gcj_lon is not None) else wgs84_to_gcj02(lat, lon)
            dest_geo = await self._geocode_amap(dest, city_hint=city_hint)
            return await self._route_amap(
                glat,
                glon,
                dest_geo["gcj_lat"],
                dest_geo["gcj_lon"],
                dest_label=dest_geo["formatted_address"] or dest,
                mode=clean_mode,
                city_hint=dest_geo.get("city") or city_hint,
            )
        return await self._route_google(lat, lon, dest, mode=clean_mode)

    async def _route_amap(
        self,
        orig_lat: float,
        orig_lon: float,
        dest_lat: float,
        dest_lon: float,
        *,
        dest_label: str,
        mode: str,
        city_hint: str = "",
    ) -> dict[str, Any]:
        key = self.secret_store.get_key("amap")
        origin = f"{orig_lon:.6f},{orig_lat:.6f}"
        destination = f"{dest_lon:.6f},{dest_lat:.6f}"
        if mode == "walking":
            endpoint = "/v3/direction/walking"
            params = {"key": key, "origin": origin, "destination": destination}
        elif mode == "transit":
            endpoint = "/v3/direction/transit/integrated"
            params = {"key": key, "origin": origin, "destination": destination, "city": city_hint or "北京"}
        else:
            endpoint = "/v3/direction/driving"
            params = {"key": key, "origin": origin, "destination": destination, "extensions": "base"}
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.amap_base_url}{endpoint}", params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"高德路径规划 HTTP {resp.status}")
                payload = await resp.json()
        if str(payload.get("status")) != "1":
            raise RuntimeError(f"高德路径规划失败：{payload.get('info') or '未知错误'}")
        route = payload.get("route") or {}
        if mode == "transit":
            transits = route.get("transits") or []
            if not transits:
                raise ValueError(f"未查到前往「{dest_label}」的公共交通方案")
            first = transits[0]
            dist_m = float(first.get("distance") or route.get("distance") or 0)
            dur_s = float(first.get("duration") or 0)
        else:
            paths = route.get("paths") or []
            if not paths:
                raise ValueError(f"未查到前往「{dest_label}」的路线")
            first = paths[0]
            dist_m = float(first.get("distance") or 0)
            dur_s = float(first.get("duration") or 0)
        return {
            "provider": "amap",
            "mode": mode,
            "destination": dest_label,
            "distance_km": round(dist_m / 1000.0, 2),
            "duration_min": max(1, int(round(dur_s / 60.0))),
        }

    async def _route_google(self, orig_lat: float, orig_lon: float, destination: str, *, mode: str) -> dict[str, Any]:
        key = self.secret_store.get_key("google")
        params = {
            "origin": f"{orig_lat:.6f},{orig_lon:.6f}",
            "destination": destination,
            "mode": mode,
            "language": "zh-CN",
            "key": key,
        }
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.google_base_url}/maps/api/directions/json", params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Google 路线规划 HTTP {resp.status}")
                payload = await resp.json()
        status = str(payload.get("status") or "")
        if status != "OK":
            raise RuntimeError(f"Google 路线规划失败：{payload.get('error_message') or status}")
        routes = payload.get("routes") or []
        legs = (routes[0].get("legs") or []) if routes else []
        if not legs:
            raise ValueError(f"未查到前往「{destination}」的路线")
        leg = legs[0]
        dist_m = float((leg.get("distance") or {}).get("value") or 0)
        dur_s = float((leg.get("duration") or {}).get("value") or 0)
        return {
            "provider": "google",
            "mode": mode,
            "destination": str(leg.get("end_address") or destination).strip(),
            "distance_km": round(dist_m / 1000.0, 2),
            "duration_min": max(1, int(round(dur_s / 60.0))),
        }

    async def test_provider(self, provider: str) -> dict[str, Any]:
        clean = (provider or "").strip().lower()
        if clean not in ("amap", "google"):
            raise ValueError(f"不支持的地图渠道：{provider}")
        t0 = time.perf_counter()
        try:
            probe = "北京市天安门" if clean == "amap" else "Tokyo Tower"
            res = await self.geocode(probe, preferred_provider=clean, is_cn_hint=(clean == "amap"))
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            label = "高德地图" if clean == "amap" else "Google Maps"
            return {
                "ok": True,
                "provider": clean,
                "latency_ms": ms,
                "detail": f"{label}连通正常（{ms}ms · 示例解析：{res['formatted_address']}）",
            }
        except Exception as err:
            return {
                "ok": False,
                "provider": clean,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": str(err),
            }


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


class OwnerCognitionManager:
    """统一管理主人档案（单一位置数据源）、性格调教、手账印象与私聊专属地图能力。"""

    def __init__(
        self,
        profile_path: Path,
        secrets_path: Path,
        *,
        default_user_location: str = "中国（北京时间）",
        default_user_timezone: str = "Asia/Shanghai",
        default_bot_location: str = "云端海屿",
        default_bot_timezone: str = "Asia/Shanghai",
    ) -> None:
        self.profile_path = Path(profile_path)
        self.secret_store = CognitionSecretStore(secrets_path)
        self.maps = MapServiceClient(self.secret_store)
        self._defaults = default_cognition_profile(
            user_location=default_user_location,
            user_timezone=default_user_timezone,
            bot_location=default_bot_location,
            bot_timezone=default_bot_timezone,
        )
        self._profile = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.profile_path.is_file():
            return copy.deepcopy(self._defaults)
        try:
            raw = json.loads(self.profile_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return _deep_merge(self._defaults, raw)
        except (OSError, json.JSONDecodeError):
            pass
        return copy.deepcopy(self._defaults)

    def _save(self) -> None:
        self.profile_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.profile_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.profile_path)
        try:
            os.chmod(self.profile_path, 0o600)
        except OSError:
            pass

    def get_profile(self) -> dict[str, Any]:
        return copy.deepcopy(self._profile)

    def sync_from_config(
        self,
        *,
        user_location: str,
        user_timezone: str,
        bot_location: str,
        bot_timezone: str,
    ) -> None:
        """若用户从「合规与护栏」调整了双地时空，反向轻同步进认知档案避免分叉。"""
        changed = False
        owner = self._profile["owner"]
        bot = self._profile["bot"]
        if user_location and not owner.get("region_value") and owner.get("city_label") != user_location:
            owner["city_label"] = user_location[:60]
            changed = True
        if user_timezone and owner.get("timezone") != user_timezone:
            owner["timezone"] = user_timezone[:64]
            changed = True
        if bot_location and bot.get("location_label") != bot_location:
            bot["location_label"] = bot_location[:80]
            inferred = infer_bot_coords(bot_location)
            if inferred:
                bot["lat"], bot["lon"] = inferred[0], inferred[1]
            else:
                bot["lat"], bot["lon"] = None, None
            changed = True
        if bot_timezone and bot.get("timezone") != bot_timezone:
            bot["timezone"] = bot_timezone[:64]
            changed = True
        if changed:
            self._save()

    def update_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("无效的认知档案数据")

        if isinstance(payload.get("owner"), dict):
            o_in = payload["owner"]
            owner = self._profile["owner"]
            if "nickname" in o_in:
                owner["nickname"] = str(o_in.get("nickname") or "").strip()[:40]
            if "call_me" in o_in:
                owner["call_me"] = str(o_in.get("call_me") or "").strip()[:40]
            if "bio" in o_in:
                owner["bio"] = str(o_in.get("bio") or "").strip()[:400]
            if "region_value" in o_in:
                rv = str(o_in.get("region_value") or "").strip()[:120]
                if rv != owner.get("region_value"):
                    owner["region_value"] = rv
                    pub = format_region_public_label(rv)
                    if pub and "city_label" not in o_in:
                        owner["city_label"] = pub
                    # 切换大区时若未同时传入新坐标，则清空旧坐标以免天气沿用旧坐标
                    if "lat" not in o_in and "lon" not in o_in:
                        owner["lat"] = None
                        owner["lon"] = None
                        owner["gcj_lat"] = None
                        owner["gcj_lon"] = None
            if "city_label" in o_in:
                cl = str(o_in.get("city_label") or "").strip()[:60]
                if cl:
                    owner["city_label"] = cl
                elif owner.get("region_value"):
                    owner["city_label"] = format_region_public_label(owner["region_value"]) or owner["city_label"]
            if "detail_address" in o_in:
                da = str(o_in.get("detail_address") or "").strip()[:160]
                if da != owner.get("detail_address") and "lat" not in o_in:
                    owner["formatted_address"] = ""
                owner["detail_address"] = da
            if "formatted_address" in o_in:
                owner["formatted_address"] = str(o_in.get("formatted_address") or "").strip()[:200]
            for coord_k in ("lat", "lon", "gcj_lat", "gcj_lon"):
                if coord_k in o_in:
                    raw_c = o_in.get(coord_k)
                    owner[coord_k] = round(float(raw_c), 6) if raw_c not in (None, "") else None
            if "timezone" in o_in:
                tz = str(o_in.get("timezone") or "").strip()[:64]
                if tz:
                    owner["timezone"] = tz
            if "group_location_visibility" in o_in:
                vis = str(o_in.get("group_location_visibility") or "city").strip().lower()
                owner["group_location_visibility"] = vis if vis in VALID_GROUP_LOC_VIS else "city"

        if isinstance(payload.get("bot"), dict):
            b_in = payload["bot"]
            bot = self._profile["bot"]
            if "location_label" in b_in:
                bl = str(b_in.get("location_label") or "").strip()[:80]
                if bl:
                    if bl != bot.get("location_label") and "lat" not in b_in:
                        inferred = infer_bot_coords(bl)
                        bot["lat"] = inferred[0] if inferred else None
                        bot["lon"] = inferred[1] if inferred else None
                    bot["location_label"] = bl
            if "timezone" in b_in:
                btz = str(b_in.get("timezone") or "").strip()[:64]
                if btz:
                    bot["timezone"] = btz
            for coord_k in ("lat", "lon"):
                if coord_k in b_in:
                    raw_c = b_in.get(coord_k)
                    bot[coord_k] = round(float(raw_c), 6) if raw_c not in (None, "") else None
            if "bot_weather_enabled" in b_in:
                bot["bot_weather_enabled"] = bool(b_in.get("bot_weather_enabled"))

        if isinstance(payload.get("maps"), dict):
            m_in = payload["maps"]
            maps = self._profile["maps"]
            if "provider" in m_in:
                p = str(m_in.get("provider") or "auto").strip().lower()
                maps["provider"] = p if p in VALID_MAP_PROVIDERS else "auto"
            if "nearby_enabled" in m_in:
                maps["nearby_enabled"] = bool(m_in.get("nearby_enabled"))

        if isinstance(payload.get("tuning"), dict):
            t_in = payload["tuning"]
            tuning = self._profile["tuning"]
            for num_k in ("clinginess", "teasing", "warmth"):
                if num_k in t_in:
                    tuning[num_k] = max(0, min(5, int(t_in[num_k])))
            if "reply_length" in t_in:
                rl = str(t_in.get("reply_length") or "default").strip().lower()
                if rl == "balanced":
                    rl = "default"
                tuning["reply_length"] = rl if rl in VALID_REPLY_LENGTHS else "default"
            if "sleep_reminder_policy" in t_in:
                sp = str(t_in.get("sleep_reminder_policy") or "default").strip().lower()
                if sp == "respect_memory":
                    sp = "default"
                tuning["sleep_reminder_policy"] = sp if sp in VALID_SLEEP_POLICIES else "default"
            if "proactive_care" in t_in:
                tuning["proactive_care"] = bool(t_in.get("proactive_care"))
            if "life_influence" in t_in:
                li = str(t_in.get("life_influence") or "gentle").strip().lower()
                tuning["life_influence"] = li if li in VALID_LIFE_INFLUENCES else "gentle"
            if "custom_directives" in t_in:
                tuning["custom_directives"] = str(t_in.get("custom_directives") or "").strip()[:300]

        if isinstance(payload.get("impression"), dict):
            i_in = payload["impression"]
            imp = self._profile["impression"]
            if "manual_note" in i_in:
                imp["manual_note"] = str(i_in.get("manual_note") or "").strip()[:300]
            if "inject_to_prompt" in i_in:
                imp["inject_to_prompt"] = bool(i_in.get("inject_to_prompt"))
            if "locked" in i_in:
                imp["locked"] = bool(i_in.get("locked"))
            if "auto_refresh_hours" in i_in:
                imp["auto_refresh_hours"] = max(0, min(720, int(i_in.get("auto_refresh_hours") or 0)))
            if "summary" in i_in and str(i_in.get("summary") or "").strip():
                imp["summary"] = str(i_in.get("summary") or "").strip()[:400]
            if "bond_title" in i_in and str(i_in.get("bond_title") or "").strip():
                imp["bond_title"] = str(i_in.get("bond_title") or "").strip()[:40]

        self._save()
        return self.get_profile()

    def apply_geocoded_owner_location(
        self,
        geo: dict[str, Any],
        *,
        detail_address: str = "",
        region_value: str = "",
    ) -> dict[str, Any]:
        owner = self._profile["owner"]
        if region_value and region_value.strip():
            owner["region_value"] = region_value.strip()[:120]
        if detail_address:
            owner["detail_address"] = detail_address.strip()[:160]
        owner["formatted_address"] = str(geo.get("formatted_address") or "").strip()[:200]
        if geo.get("city_label"):
            owner["city_label"] = str(geo["city_label"]).strip()[:60]
        owner["lat"] = round(float(geo["lat"]), 6)
        owner["lon"] = round(float(geo["lon"]), 6)
        owner["gcj_lat"] = round(float(geo.get("gcj_lat", geo["lat"])), 6)
        owner["gcj_lon"] = round(float(geo.get("gcj_lon", geo["lon"])), 6)
        self._save()
        return self.get_profile()

    def update_generated_impression(
        self,
        *,
        bond_title: str,
        mood: str,
        mood_note: str,
        summary: str,
        tags: list[str],
        source_memory_count: int = 0,
        source_turn_count: int = 0,
    ) -> dict[str, Any]:
        imp = self._profile["impression"]
        if bond_title.strip():
            imp["bond_title"] = bond_title.strip()[:36]
        if mood.strip():
            imp["mood"] = mood.strip()[:20]
        if mood_note.strip():
            imp["mood_note"] = mood_note.strip()[:90]
        if summary.strip():
            imp["summary"] = summary.strip()[:380]
        clean_tags = [str(t).strip()[:16] for t in (tags or []) if str(t).strip()][:8]
        if clean_tags:
            imp["tags"] = clean_tags
        imp["updated_at"] = time.time()
        imp["source_memory_count"] = int(source_memory_count)
        imp["source_turn_count"] = int(source_turn_count)
        self._save()
        return self.get_profile()

    def is_impression_due(self, *, now: float | None = None) -> bool:
        imp = self._profile["impression"]
        if imp.get("locked", False):
            return False
        hours = int(imp.get("auto_refresh_hours") or 0)
        if hours <= 0:
            return False
        last = float(imp.get("updated_at") or 0.0)
        ts = time.time() if now is None else float(now)
        return last <= 0.0 or (ts - last) >= hours * 3600.0

    # ---------- 供 IntegrationHost / Weather 读取的统一数据源 ----------

    def get_public_user_location(self) -> str:
        """返回脱敏后的城市/区级公开地名（绝不包含详细街道门牌）。"""
        owner = self._profile["owner"]
        city = str(owner.get("city_label") or "").strip()
        if city:
            return city
        return format_region_public_label(str(owner.get("region_value") or "")) or "中国（北京时间）"

    def get_user_region_value(self) -> str:
        return str(self._profile["owner"].get("region_value") or "").strip()

    def get_user_coords_for_weather(self) -> tuple[float, float, str] | None:
        owner = self._profile["owner"]
        lat = owner.get("lat")
        lon = owner.get("lon")
        if lat is None or lon is None:
            return None
        return float(lat), float(lon), self.get_public_user_location()

    def get_owner_display_name(self, fallback: str = "主人") -> str:
        nick = str(self._profile["owner"].get("nickname") or "").strip()
        if nick:
            return nick
        fb = str(fallback or "").strip()
        return fb or "主人"

    def get_bot_location_label(self) -> str:
        return str(self._profile["bot"].get("location_label") or "云端海屿").strip()

    def get_bot_coords_for_weather(self) -> tuple[float, float, str] | None:
        bot = self._profile["bot"]
        label = self.get_bot_location_label()
        lat = bot.get("lat")
        lon = bot.get("lon")
        if lat is None or lon is None:
            inferred = infer_bot_coords(label)
            if inferred is None:
                return None
            lat, lon = inferred
        return float(lat), float(lon), label

    def is_bot_weather_enabled(self) -> bool:
        return bool(self._profile["bot"].get("bot_weather_enabled", True))

    # ---------- 对话 Prompt 注入与私聊地图能力（严格隐私隔离） ----------

    def count_active_tuning_overrides(self) -> int:
        """统计当前偏离「跟随人设卡默认」的增量微调项数量（0 表示零冗余完全遵循人设卡）。"""
        tuning = self._profile["tuning"]
        cnt = 0
        for k in ("clinginess", "teasing", "warmth"):
            if int(tuning.get(k) or 0) > 0:
                cnt += 1
        if str(tuning.get("reply_length") or "default") not in ("default", "balanced"):
            cnt += 1
        if str(tuning.get("sleep_reminder_policy") or "default") not in ("default", "respect_memory"):
            cnt += 1
        if not bool(tuning.get("proactive_care", True)):
            cnt += 1
        if str(tuning.get("life_influence") or "gentle") != "gentle":
            cnt += 1
        if str(tuning.get("custom_directives") or "").strip():
            cnt += 1
        return cnt

    def build_prompt_note(self, *, scope_type: str, is_owner: bool) -> str:
        """零冗余增量模式：仅注入显式偏离人设卡的微调项与私聊专属住址，未改项一字不塞。"""
        owner = self._profile["owner"]
        tuning = self._profile["tuning"]
        imp = self._profile["impression"]

        lines: list[str] = []

        # 1) 增量性格与互动微调（0 / default 表示跟随 persona_v2.md，零重复注入）
        slider_parts: list[str] = []
        c_lv = int(tuning.get("clinginess") or 0)
        t_lv = int(tuning.get("teasing") or 0)
        w_lv = int(tuning.get("warmth") or 0)
        if 1 <= c_lv <= 5:
            slider_parts.append(f"粘人度 {c_lv}/5（{_CLINGINESS_DESC.get(c_lv, '')}）")
        if 1 <= t_lv <= 5:
            slider_parts.append(f"吐槽度 {t_lv}/5（{_TEASING_DESC.get(t_lv, '')}）")
        if 1 <= w_lv <= 5:
            slider_parts.append(f"温柔度 {w_lv}/5（{_WARMTH_DESC.get(w_lv, '')}）")
        if slider_parts:
            lines.append("- 性格增量微调（优先于基础人设微调语气）：" + "；".join(slider_parts) + "。")

        rl = str(tuning.get("reply_length") or "default")
        if rl in ("concise", "detailed"):
            lines.append(f"- 表达节奏覆盖：{_REPLY_LEN_DESC[rl]}。")

        sp = str(tuning.get("sleep_reminder_policy") or "default")
        if sp in ("gentle", "never"):
            lines.append(f"- 作息提醒边界：{_SLEEP_POLICY_DESC[sp]}。")

        if bool(tuning.get("proactive_care", True)):
            lines.append("- 主动关怀：聊到天气变化、出门、吃饭或近期状态时，可顺口自然地关心一句（不生硬播报）。")

        custom_dir = str(tuning.get("custom_directives") or "").strip()
        if custom_dir:
            lines.append(f"- 额外调教细则：{custom_dir}")

        # 2) 主人私聊专属增量信息（详细住址 / 永久备注 / 可选印象注入）
        full_addr = str(owner.get("formatted_address") or "").strip()
        detail_addr = str(owner.get("detail_address") or "").strip()
        has_private_addr = bool(full_addr or detail_addr)

        if scope_type == "private" and is_owner:
            # 仅当旧配置里显式填写了非空字段时兼容保留，不再强制填写
            call_me = str(owner.get("call_me") or "").strip()
            nickname = str(owner.get("nickname") or "").strip()
            if call_me:
                lines.append(f"- 对主人的称呼偏好：{call_me}" + (f"（{nickname}）" if nickname else ""))
            bio = str(owner.get("bio") or "").strip()
            if bio:
                lines.append(f"- 主人补充背景：{bio}")
            manual_note = str(imp.get("manual_note") or "").strip()
            if manual_note:
                lines.append(f"- 主人补充备注：{manual_note}")
            if bool(imp.get("inject_to_prompt", False)):
                imp_summary = str(imp.get("summary") or "").strip()
                if imp_summary and float(imp.get("updated_at") or 0.0) > 0:
                    tags = "、".join(imp.get("tags") or [])
                    tag_part = f"（关键词：{tags}）" if tags else ""
                    lines.append(f"- 你对主人的手账印象{tag_part}：{imp_summary[:180]}")

            if has_private_addr:
                city_lbl = self.get_public_user_location()
                addr_text = full_addr if full_addr else f"{city_lbl} {detail_addr}".strip()
                lines.append(
                    f"- 主人私密详细住址（仅限当前主人私聊内参考，严禁在任何群聊或公开场合提及）：{addr_text}"
                )
        else:
            # 群聊绝对屏蔽详细住址；仅在存有私密住址或选择完全隐藏城市时附一句精简隐私红线
            vis = str(owner.get("group_location_visibility") or "city")
            if vis == "hidden":
                lines.append("- 隐私红线：当前为群聊，严禁透露主人的住址、所在城市或任何私密个人信息。")
            elif has_private_addr:
                lines.append("- 隐私红线：当前为群聊，严禁透露主人的详细街道/门牌住址或任何私聊私密信息。")

        return "\n".join(lines)

    def can_use_private_maps(self, *, scope_type: str, is_owner: bool) -> bool:
        if scope_type != "private" or not is_owner:
            return False
        if not self._profile["maps"].get("nearby_enabled", True):
            return False
        owner = self._profile["owner"]
        if owner.get("lat") is None or owner.get("lon") is None:
            return False
        return bool(self.secret_store.masked_summary()["any_configured"])

    def build_private_maps_actions_guide(self, *, scope_type: str, is_owner: bool) -> str:
        if not self.can_use_private_maps(scope_type=scope_type, is_owner=is_owner):
            return ""
        return (
            '  - service="owner_maps", action="search_nearby"（私聊主人专属）：'
            '基于主人住址查询附近真实商家/美食/奶茶/医院/便利店/地标；params={"keyword": "关键词", "radius_m": 2000}\n'
            '  - service="owner_maps", action="estimate_route"（私聊主人专属）：'
            '估算从主人住址出发前往指定目的地的真实距离与通勤耗时；params={"destination": "目的地", "mode": "driving|walking|transit"}'
        )

    async def execute_private_map_op(
        self,
        op: dict[str, Any],
        *,
        scope_type: str,
        is_owner: bool,
    ) -> ActionResult:
        """硬性隐私门控执行主人私聊专属地图查询。"""
        if scope_type != "private" or not is_owner:
            return ActionResult(
                ok=False,
                summary="为了保护主人隐私，住址周边与路线查询仅限主人私聊使用哦。",
                error="owner_private_only",
            )
        if not self.can_use_private_maps(scope_type=scope_type, is_owner=is_owner):
            return ActionResult(
                ok=False,
                summary="尚未完成主人住址坐标解析或未配置高德/Google 地图 API Key。",
                error="maps_not_ready",
            )

        action = str(op.get("action") or "").strip()
        params = op.get("params") if isinstance(op.get("params"), dict) else {}
        owner = self._profile["owner"]
        lat = float(owner["lat"])
        lon = float(owner["lon"])
        gcj_lat = float(owner["gcj_lat"]) if owner.get("gcj_lat") is not None else None
        gcj_lon = float(owner["gcj_lon"]) if owner.get("gcj_lon") is not None else None
        pref = str(self._profile["maps"].get("provider") or "auto")

        try:
            if action == "search_nearby":
                kw = str(params.get("keyword") or params.get("query") or "").strip()
                radius_m = int(params.get("radius_m") or 2000)
                res = await self.maps.search_nearby(
                    kw,
                    lat=lat,
                    lon=lon,
                    gcj_lat=gcj_lat,
                    gcj_lon=gcj_lon,
                    radius_m=radius_m,
                    limit=5,
                    preferred_provider=pref,
                )
                items = res.get("items") or []
                if not items:
                    return ActionResult(
                        ok=True,
                        summary=f"在主人住址周边 {res['radius_m']} 米内暂未搜到「{kw}」相关地点。",
                        data=res,
                        needs_followup=True,
                    )
                parts = []
                for idx, it in enumerate(items, 1):
                    dist = f"{it['distance_m']}m" if it.get("distance_m") is not None else "未知距离"
                    extra = []
                    if it.get("rating"):
                        extra.append(f"评分{it['rating']}")
                    if it.get("cost"):
                        extra.append(f"人均¥{it['cost']}")
                    if it.get("address"):
                        extra.append(it["address"][:28])
                    ext_txt = f"（{' · '.join(extra)}）" if extra else ""
                    parts.append(f"{idx}. {it['name']} 距{dist}{ext_txt}")
                prov_lbl = "高德地图" if res["provider"] == "amap" else "Google Maps"
                return ActionResult(
                    ok=True,
                    summary=f"{prov_lbl}查到主人附近「{kw}」：\n" + "\n".join(parts),
                    data=res,
                    needs_followup=True,
                )

            if action == "estimate_route":
                dest = str(params.get("destination") or params.get("query") or "").strip()
                mode = str(params.get("mode") or "driving").strip().lower()
                res = await self.maps.estimate_route(
                    dest,
                    lat=lat,
                    lon=lon,
                    gcj_lat=gcj_lat,
                    gcj_lon=gcj_lon,
                    mode=mode,
                    city_hint=self.get_public_user_location(),
                    preferred_provider=pref,
                )
                mode_cn = {"driving": "驾车", "walking": "步行", "transit": "公共交通"}.get(res["mode"], res["mode"])
                prov_lbl = "高德地图" if res["provider"] == "amap" else "Google Maps"
                return ActionResult(
                    ok=True,
                    summary=(
                        f"{prov_lbl}路线估算：从主人住址{mode_cn}前往「{res['destination']}」"
                        f"约 {res['distance_km']} 公里，预计 {res['duration_min']} 分钟。"
                    ),
                    data=res,
                    needs_followup=True,
                )

            return ActionResult(ok=False, summary=f"不支持的地图动作：{action}", error="unknown_action")
        except Exception as err:
            return ActionResult(ok=False, summary=f"地图查询失败：{err}", error=str(err))
