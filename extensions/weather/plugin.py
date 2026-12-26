"""实时天气与空气质量拓展（Open-Meteo）：全球「国家 → 省/州 → 市 → 区/县」四级联动行政区划。"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp

from dafeiyu_lite.integrations.base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PUBLIC_QUERY,
)

logger = logging.getLogger(__name__)

SYNC_SPACETIME_VALUE = "__sync_spacetime__"

# 常用城市瞬时坐标表（跳过地理编码，零延迟命中）
_FIXED_CITY_COORDS: dict[str, tuple[float, float, str]] = {
    "北京": (39.9042, 116.4074, "北京市"),
    "上海": (31.2304, 121.4737, "上海市"),
    "天津": (39.3434, 117.3616, "天津市"),
    "重庆": (29.5630, 106.5516, "重庆市"),
    "杭州": (30.2741, 120.1551, "浙江省·杭州市"),
    "南京": (32.0603, 118.7969, "江苏省·南京市"),
    "苏州": (31.2989, 120.5853, "江苏省·苏州市"),
    "无锡": (31.4912, 120.3119, "江苏省·无锡市"),
    "常州": (31.7736, 119.9540, "江苏省·常州市"),
    "徐州": (34.2044, 117.2839, "江苏省·徐州市"),
    "南通": (32.0303, 120.8747, "江苏省·南通市"),
    "宁波": (29.8683, 121.5440, "浙江省·宁波市"),
    "温州": (27.9943, 120.6994, "浙江省·温州市"),
    "合肥": (31.8206, 117.2272, "安徽省·合肥市"),
    "福州": (26.0745, 119.2965, "福建省·福州市"),
    "厦门": (24.4798, 118.0894, "福建省·厦门市"),
    "济南": (36.6512, 117.1201, "山东省·济南市"),
    "青岛": (36.0671, 120.3826, "山东省·青岛市"),
    "南昌": (28.6829, 115.8582, "江西省·南昌市"),
    "广州": (23.1291, 113.2644, "广东省·广州市"),
    "深圳": (22.5431, 114.0579, "广东省·深圳市"),
    "东莞": (23.0207, 113.7518, "广东省·东莞市"),
    "佛山": (23.0215, 113.1214, "广东省·佛山市"),
    "珠海": (22.2710, 113.5767, "广东省·珠海市"),
    "南宁": (22.8170, 108.3665, "广西·南宁市"),
    "海口": (20.0440, 110.1983, "海南省·海口市"),
    "三亚": (18.2528, 109.5120, "海南省·三亚市"),
    "石家庄": (38.0428, 114.5149, "河北省·石家庄市"),
    "太原": (37.8706, 112.5489, "山西省·太原市"),
    "呼和浩特": (40.8424, 111.7492, "内蒙古·呼和浩特市"),
    "沈阳": (41.8057, 123.4315, "辽宁省·沈阳市"),
    "大连": (38.9140, 121.6147, "辽宁省·大连市"),
    "长春": (43.8171, 125.3235, "吉林省·长春市"),
    "哈尔滨": (45.8038, 126.5349, "黑龙江·哈尔滨市"),
    "武汉": (30.5928, 114.3055, "湖北省·武汉市"),
    "长沙": (28.2282, 112.9388, "湖南省·长沙市"),
    "郑州": (34.7466, 113.6253, "河南省·郑州市"),
    "成都": (30.5728, 104.0668, "四川省·成都市"),
    "昆明": (24.8801, 102.8329, "云南省·昆明市"),
    "贵阳": (26.6470, 106.6302, "贵州省·贵阳市"),
    "拉萨": (29.6525, 91.1721, "西藏·拉萨市"),
    "西安": (34.3416, 108.9398, "陕西省·西安市"),
    "兰州": (36.0611, 103.8343, "甘肃省·兰州市"),
    "西宁": (36.6171, 101.7782, "青海省·西宁市"),
    "银川": (38.4872, 106.2309, "宁夏·银川市"),
    "乌鲁木齐": (43.8256, 87.6168, "新疆·乌鲁木齐市"),
    "香港": (22.3193, 114.1694, "香港"),
    "澳门": (22.1987, 113.5439, "澳门"),
    "台北": (25.0330, 121.5654, "台湾省·台北市"),
    "高雄": (22.6273, 120.3014, "台湾省·高雄市"),
}

_FALLBACK_DATA: dict[str, Any] = {
    "countries": [
        {"c": "__sync_spacetime__", "n": "自动跟随「时空自知」主人地点"},
        {"c": "CN", "n": "中国", "g": [35.0, 105.0]},
    ],
    "cn_pca": {
        "北京市": {"市辖区": ["东城区", "西城区", "海淀区"]},
        "江苏省": {"常州市": ["天宁区", "钟楼区", "新北区", "武进区", "金坛区", "溧阳市"]},
    },
}


def _short_province_token(prov: str) -> str:
    p = (prov or "").strip()
    for suffix in ("壮族自治区", "回族自治区", "维吾尔自治区", "自治区", "特别行政区", "省", "市"):
        if p.endswith(suffix):
            return p[: -len(suffix)]
    return p


def _clean_city_name(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 3 and re.fullmatch(r"[\u4e00-\u9fff]+", s):
        s = re.sub(r"[省市县区]$", "", s)
    return s.strip()[:40]


def _load_regions_data() -> tuple[
    dict[str, Any],
    dict[str, dict[str, Any]],
    dict[tuple[str, str], tuple[float, float, str]],
    dict[str, str],
    tuple[str, ...],
]:
    path = Path(__file__).with_name("regions_data.json")
    data = _FALLBACK_DATA
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("countries"), list) and isinstance(loaded.get("cn_pca"), dict):
                data = loaded
        except (OSError, json.JSONDecodeError) as err:
            logger.warning("读取 regions_data.json 失败，使用内置兜底表: %s", err)

    countries_by_code: dict[str, dict[str, Any]] = {}
    states_by_key: dict[tuple[str, str], tuple[float, float, str]] = {}
    for entry in data.get("countries") or []:
        if not isinstance(entry, dict):
            continue
        cc = str(entry.get("c") or "").strip().upper()
        cname = str(entry.get("n") or cc).strip()
        if not cc or cc == SYNC_SPACETIME_VALUE.upper():
            continue
        countries_by_code[cc] = entry
        for st in entry.get("s") or []:
            if isinstance(st, list) and len(st) >= 3 and st[1] is not None and st[2] is not None:
                sname = str(st[0]).strip()
                if sname:
                    states_by_key[(cc, sname)] = (float(st[1]), float(st[2]), f"{cname}·{sname}")

    cn_city_to_prov: dict[str, str] = {}
    known_cities: set[str] = set(_FIXED_CITY_COORDS.keys())
    for prov, cities_map in (data.get("cn_pca") or {}).items():
        if not isinstance(cities_map, dict):
            continue
        short_prov = _short_province_token(prov)
        if short_prov and prov.endswith("市"):
            cn_city_to_prov[prov] = prov
            cn_city_to_prov[short_prov] = prov
            known_cities.add(short_prov)
        for city_name in cities_map:
            if city_name in ("市辖区", "县", "省直辖县级行政区划", "自治区直辖县级行政区划"):
                continue
            cn_city_to_prov[city_name] = prov
            bare = _clean_city_name(city_name)
            if bare and len(bare) >= 2:
                cn_city_to_prov.setdefault(bare, prov)
                known_cities.add(bare)

    return (
        data,
        countries_by_code,
        states_by_key,
        cn_city_to_prov,
        tuple(sorted(known_cities, key=len, reverse=True)),
    )


(
    _REGIONS_DATA,
    _WORLD_COUNTRIES_BY_CODE,
    _WORLD_STATES_BY_KEY,
    _CN_CITY_TO_PROV,
    _ALL_KNOWN_CN_CITIES,
) = _load_regions_data()

_WMO_ZH: dict[int, str] = {
    0: "晴朗",
    1: "大部晴朗",
    2: "多云",
    3: "阴天",
    45: "有雾",
    48: "冻雾",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "浓毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "小冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "强雷暴伴冰雹",
}


def describe_wmo_code(code: int) -> str:
    return _WMO_ZH.get(int(code), f"天气码{code}")


def describe_aqi(aqi: int | None) -> str:
    if aqi is None:
        return ""
    if aqi <= 50:
        return f"AQI {aqi}(优)"
    if aqi <= 100:
        return f"AQI {aqi}(良)"
    if aqi <= 150:
        return f"AQI {aqi}(轻度污染)"
    if aqi <= 200:
        return f"AQI {aqi}(中度污染)"
    return f"AQI {aqi}(重度污染)"


def _match_city_from_location(location_text: str) -> str:
    text = (location_text or "").strip()
    if not text:
        return ""
    for city in _ALL_KNOWN_CN_CITIES:
        if city in text:
            return city
    return ""


def _parse_region_value(raw: str) -> dict[str, str]:
    """解析结构化级联值（如 CN|江苏省|常州市|武进区、US|俄勒冈州、SG）或兼容旧纯文本城市名。"""
    s = (raw or "").strip()
    if not s:
        return {"mode": "text", "text": "北京"}
    if s == SYNC_SPACETIME_VALUE:
        return {"mode": "sync"}
    if "|" in s:
        parts = [p.strip() for p in s.split("|")]
        cc = parts[0].upper()
        if cc == "CN":
            prov = parts[1] if len(parts) >= 2 else ""
            city = parts[2] if len(parts) >= 3 else ""
            area = parts[3] if len(parts) >= 4 else ""
            return {"mode": "cn", "country": "CN", "province": prov, "city": city, "area": area}
        if cc in _WORLD_COUNTRIES_BY_CODE:
            state = parts[1] if len(parts) >= 2 else ""
            area = parts[2] if len(parts) >= 3 else ""
            return {"mode": "world", "country": cc, "state": state, "area": area}
    return {"mode": "text", "text": s}


class WeatherIntegration(BaseIntegration):
    """实时天气与空气质量感知（Open-Meteo，全球国家-省州-市-区四级联动）。"""

    service_id = "weather"
    display_name = "实时天气与空气质量"
    plugin_version = "1.4.0"
    region = "cn"
    auth_mode = "none"
    category = "companion"
    description = (
        "自动跟随「认知与印象」中填写的主人住址或精准坐标，实时感知主人与大肥鱼双地气温、体感温度、今日高低温、降雨概率与空气质量（AQI），"
        "天冷下雨或雾霾时在聊天中自然提醒穿衣带伞；也支持全球四级行政区划手动指定或随时查询任意城市。"
    )
    is_personal_ambient = True

    CACHE_TTL_SEC = 900.0  # 15 分钟缓存

    def __init__(self) -> None:
        self._geo_cache: dict[str, tuple[float, float, str]] = {}
        self._weather_cache: dict[str, tuple[float, dict[str, Any], str]] = {}
        self._bot_weather_cache: tuple[float, dict[str, Any], str] | None = None

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": False,
            "city": SYNC_SPACETIME_VALUE,
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "city",
                "label": "关注地区（推荐自动跟随「认知与印象」主人住址，无需重复填写）",
                "type": "world_cascader",
                "default": SYNC_SPACETIME_VALUE,
                "data_url": "/api/integrations/weather/data/regions",
            }
        ]

    def get_public_data(self, key: str) -> Any:
        if key == "regions":
            return _REGIONS_DATA
        raise KeyError(f"天气拓展不存在数据项：{key}")

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        return bool(str(config.get("city") or "").strip())

    def _effective_city(self, config: dict[str, Any]) -> tuple[str, str]:
        selected = str(config.get("city") or SYNC_SPACETIME_VALUE).strip() or SYNC_SPACETIME_VALUE
        if selected == SYNC_SPACETIME_VALUE:
            host_coords = self.host_user_coords()
            if host_coords is not None:
                _lat, _lon, lbl = host_coords
                return f"__host_coords__:{lbl}", f"已精准同步「认知与印象」主人坐标（{lbl}）"
            host_reg = self.host_user_region_value()
            if host_reg and host_reg != SYNC_SPACETIME_VALUE:
                return host_reg, "已自动跟随「认知与印象」主人地区"
            host_loc = self.host_user_location()
            matched = _match_city_from_location(host_loc)
            if matched:
                return matched, f"已从「认知与印象 / 时空自知」地点「{host_loc}」自动识别为「{matched}」"
            return (
                "北京",
                f"当前主人地点「{host_loc or '未填写'}」未包含具体城市，暂按「北京」兜底（建议在「认知与印象」中填写住址或选定地区）",
            )
        return selected, ""

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return (
            ActionSpec(
                name="query_city",
                description="实时查询任意指定城市/地区的当前天气、今日高低温、降雨概率与空气质量",
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint='{"city": "城市名，如 常州/上海/Portland"}',
                needs_followup=True,
            ),
            ActionSpec(
                name="set_city",
                description="将主人默认关注的天气城市切换为新城市并立即刷新状态",
                permission=PERMISSION_OWNER_WRITE,
                params_hint='{"city": "新城市名，如 常州/杭州"}',
                needs_followup=False,
            ),
        )

    async def _geocode_open_meteo(
        self,
        queries: list[str],
        *,
        cn_prov_hint: str = "",
        prefer_cn: bool = False,
    ) -> tuple[float, float, str] | None:
        timeout = aiohttp.ClientTimeout(total=6.0)
        url = "https://geocoding-api.open-meteo.com/v1/search"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for q_name in queries:
                if not q_name:
                    continue
                params = {"name": q_name, "count": "8", "language": "zh", "format": "json"}
                async with session.get(url, params=params) as resp:
                    if resp.status != 200:
                        continue
                    payload = await resp.json()
                hits = payload.get("results") or []
                if not hits:
                    continue
                if prefer_cn:
                    cn_hits = [
                        r for r in hits
                        if str(r.get("country_code") or "").upper() in ("CN", "HK", "MO", "TW")
                    ]
                    if not cn_hits:
                        continue
                    if cn_prov_hint:
                        prov_hit = next(
                            (r for r in cn_hits if cn_prov_hint in str(r.get("admin1") or "")),
                            None,
                        )
                        if prov_hit is not None:
                            return (
                                float(prov_hit["latitude"]),
                                float(prov_hit["longitude"]),
                                str(prov_hit.get("name") or q_name).strip(),
                            )
                        # 当指定了省份但结果省份不匹配时跳过，防止同名异省乡镇抢答
                        continue
                    picked = cn_hits[0]
                    name = str(picked.get("name") or q_name).strip()
                    admin1 = str(picked.get("admin1") or "").strip()
                    label = name if (not admin1 or admin1 == name) else f"{admin1}·{name}"
                    return float(picked["latitude"]), float(picked["longitude"]), label

                picked = hits[0]
                name = str(picked.get("name") or q_name).strip()
                admin1 = str(picked.get("admin1") or "").strip()
                label = name if (not admin1 or admin1 == name) else f"{admin1}·{name}"
                return float(picked["latitude"]), float(picked["longitude"]), label
        return None

    async def _resolve_city(self, city_raw: str) -> tuple[float, float, str]:
        raw = (city_raw or "").strip()
        if not raw:
            raise ValueError("城市名称不能为空")
        if raw in self._geo_cache:
            return self._geo_cache[raw]

        parsed = _parse_region_value(raw)
        mode = parsed["mode"]

        # 1) 海外国家/州级结构化值：直接命中开源内置经纬度（0ms 无需网络地理编码）
        if mode == "world":
            cc = parsed["country"]
            state = parsed.get("state", "")
            c_entry = _WORLD_COUNTRIES_BY_CODE.get(cc)
            if c_entry is None:
                raise ValueError(f"未识别的国家代码：{cc}")
            cname = str(c_entry.get("n") or cc).strip()
            if state:
                st_hit = _WORLD_STATES_BY_KEY.get((cc, state))
                if st_hit is not None:
                    self._geo_cache[raw] = st_hit
                    return st_hit
                geo = await self._geocode_open_meteo([state, f"{state} {cname}"])
                if geo is not None:
                    resolved = (geo[0], geo[1], f"{cname}·{state}")
                    self._geo_cache[raw] = resolved
                    return resolved
            g = c_entry.get("g")
            if isinstance(g, list) and len(g) >= 2:
                resolved = (float(g[0]), float(g[1]), cname)
                self._geo_cache[raw] = resolved
                return resolved
            raise ValueError(f"未找到地区「{cname}」的坐标信息")

        # 2) 中国省/市/区结构化值：先查区/县（严格校验同省），未收录或同名异省时回退所属地级市坐标
        if mode == "cn":
            prov = parsed.get("province", "")
            city = parsed.get("city", "")
            area = parsed.get("area", "")
            short_prov = _short_province_token(prov)
            label_parts = [p for p in (prov, city, area) if p and p != "市辖区"]
            display_label = "·".join(label_parts) or prov or "中国"

            # 若用户选了具体区/县，尝试精确区/县地理编码（仅接受同省匹配）
            if area and area not in ("市辖区", "县"):
                area_bare = _clean_city_name(area)
                area_hit = await self._geocode_open_meteo(
                    [area, area_bare],
                    cn_prov_hint=short_prov,
                    prefer_cn=True,
                )
                if area_hit is not None:
                    resolved = (area_hit[0], area_hit[1], display_label)
                    self._geo_cache[raw] = resolved
                    return resolved

            # 回退所属地级市（或直辖市本体）
            city_target = prov if (not city or city == "市辖区") else city
            city_bare = _clean_city_name(city_target)
            if city_bare in _FIXED_CITY_COORDS:
                lat, lon, _base_lbl = _FIXED_CITY_COORDS[city_bare]
                resolved = (lat, lon, display_label)
                self._geo_cache[raw] = resolved
                return resolved
            city_hit = await self._geocode_open_meteo(
                [city_target, f"{city_bare}市" if city_bare else "", city_bare],
                cn_prov_hint=short_prov,
                prefer_cn=True,
            )
            if city_hit is not None:
                resolved = (city_hit[0], city_hit[1], display_label)
                self._geo_cache[raw] = resolved
                return resolved
            raise ValueError(f"未找到中国地区「{display_label}」的天气坐标")

        # 3) 兼容旧纯文本城市名与聊天中自由提问任意城市
        key = _clean_city_name(raw)
        if key in _FIXED_CITY_COORDS:
            self._geo_cache[raw] = _FIXED_CITY_COORDS[key]
            return _FIXED_CITY_COORDS[key]

        has_cjk = bool(re.search(r"[\u4e00-\u9fff]", raw))
        prov_hint = _short_province_token(_CN_CITY_TO_PROV.get(raw) or _CN_CITY_TO_PROV.get(key, ""))
        queries: list[str] = []
        if has_cjk and not raw.endswith(("市", "县", "区", "盟", "州")):
            queries.append(f"{key}市")
        if raw not in queries:
            queries.append(raw)
        if key and key not in queries:
            queries.append(key)

        geo = await self._geocode_open_meteo(queries, cn_prov_hint=prov_hint, prefer_cn=has_cjk)
        if geo is None and has_cjk and prov_hint:
            # 省份过滤未命中时再放宽到纯中文搜索兜底
            geo = await self._geocode_open_meteo(queries, cn_prov_hint="", prefer_cn=True)
        if geo is None and has_cjk:
            geo = await self._geocode_open_meteo(queries, cn_prov_hint="", prefer_cn=False)
        if geo is None:
            raise ValueError(f"未找到城市「{raw}」，请尝试使用完整名称（如常州市）")
        self._geo_cache[raw] = geo
        return geo

    async def _fetch_weather_by_coords(
        self,
        lat: float,
        lon: float,
        label: str,
        *,
        prefix_role: str = "",
    ) -> tuple[dict[str, Any], str]:
        now = time.time()
        timeout = aiohttp.ClientTimeout(total=7.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            f_params = {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "forecast_days": "2",
                "timezone": "auto",
            }
            async with session.get("https://api.open-meteo.com/v1/forecast", params=f_params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"天气接口 HTTP {resp.status}")
                w_json = await resp.json()

            aqi_val: int | None = None
            try:
                a_params = {
                    "latitude": f"{lat:.4f}",
                    "longitude": f"{lon:.4f}",
                    "current": "us_aqi",
                    "timezone": "auto",
                }
                async with session.get("https://air-quality-api.open-meteo.com/v1/air-quality", params=a_params) as aresp:
                    if aresp.status == 200:
                        a_json = await aresp.json()
                        raw_aqi = (a_json.get("current") or {}).get("us_aqi")
                        if raw_aqi is not None:
                            aqi_val = int(round(float(raw_aqi)))
            except Exception:
                aqi_val = None

        cur = w_json.get("current") or {}
        daily = w_json.get("daily") or {}
        temp = cur.get("temperature_2m")
        feels = cur.get("apparent_temperature")
        humidity = cur.get("relative_humidity_2m")
        wcode = int(cur.get("weather_code") or 0)
        wind = cur.get("wind_speed_10m")
        t_max = (daily.get("temperature_2m_max") or [None])[0]
        t_min = (daily.get("temperature_2m_min") or [None])[0]
        rain_prob = (daily.get("precipitation_probability_max") or [None])[0]

        cond = describe_wmo_code(wcode)
        aqi_text = describe_aqi(aqi_val)
        tips: list[str] = []
        if rain_prob is not None and int(rain_prob) >= 50:
            tips.append(f"今日降水概率{int(rain_prob)}%建议带伞")
        if temp is not None and float(temp) <= 8.0:
            tips.append("气温偏冷注意保暖")
        elif temp is not None and float(temp) >= 32.0:
            tips.append("天气炎热注意防暑补水")
        if aqi_val is not None and aqi_val > 120:
            tips.append("空气质量偏弱户外可戴口罩")

        head = f"{prefix_role}（{label}）实时天气：{cond}" if prefix_role else f"{label}实时天气：{cond}"
        parts = [head]
        if temp is not None:
            t_part = f"{round(float(temp), 1)}°C"
            if feels is not None:
                t_part += f"（体感{round(float(feels), 1)}°C）"
            parts.append(t_part)
        if t_min is not None and t_max is not None:
            parts.append(f"今日{round(float(t_min))}~{round(float(t_max))}°C")
        if humidity is not None:
            parts.append(f"湿度{int(round(float(humidity)))}%")
        if wind is not None:
            parts.append(f"风速{round(float(wind), 1)}km/h")
        if aqi_text:
            parts.append(aqi_text)
        if tips:
            parts.append("；".join(tips))
        summary = "，".join(parts)

        data = {
            "city": label,
            "lat": lat,
            "lon": lon,
            "condition": cond,
            "weather_code": wcode,
            "temp_c": temp,
            "feels_like_c": feels,
            "humidity_pct": humidity,
            "wind_kmh": wind,
            "temp_min_c": t_min,
            "temp_max_c": t_max,
            "rain_prob_pct": rain_prob,
            "us_aqi": aqi_val,
            "updated_at": now,
        }
        return data, summary

    async def fetch_city_weather(self, city_raw: str, *, force: bool = False) -> tuple[dict[str, Any], str]:
        cache_key = (city_raw or "").strip()
        now = time.time()
        cached = self._weather_cache.get(cache_key)
        if not force and cached and (now - cached[0]) < self.CACHE_TTL_SEC:
            return cached[1], cached[2]

        if cache_key.startswith("__host_coords__:"):
            host_coords = self.host_user_coords()
            if host_coords is not None:
                lat, lon, label = host_coords
                data, summary = await self._fetch_weather_by_coords(lat, lon, label)
                self._weather_cache[cache_key] = (now, data, summary)
                return data, summary
            city_raw = cache_key.removeprefix("__host_coords__:") or "北京"

        lat, lon, label = await self._resolve_city(city_raw)
        data, summary = await self._fetch_weather_by_coords(lat, lon, label)
        self._weather_cache[cache_key] = (now, data, summary)
        return data, summary

    async def refresh_bot_weather(self, *, force: bool = False) -> tuple[dict[str, Any], str] | None:
        if not self.host_bot_weather_enabled():
            self._bot_weather_cache = None
            return None
        now = time.time()
        if not force and self._bot_weather_cache and (now - self._bot_weather_cache[0]) < self.CACHE_TTL_SEC:
            return self._bot_weather_cache[1], self._bot_weather_cache[2]
        bot_coords = self.host_bot_coords()
        if bot_coords is not None:
            lat, lon, label = bot_coords
            data, summary = await self._fetch_weather_by_coords(lat, lon, label, prefix_role="大肥鱼所在地")
            self._bot_weather_cache = (now, data, summary)
            return data, summary
        bot_loc = self.host_bot_location()
        if not bot_loc:
            return None
        try:
            lat, lon, label = await self._resolve_city(bot_loc)
            data, summary = await self._fetch_weather_by_coords(lat, lon, label, prefix_role="大肥鱼所在地")
            self._bot_weather_cache = (now, data, summary)
            return data, summary
        except Exception as err:
            logger.debug("刷新大肥鱼所在地天气跳过 (%s): %s", bot_loc, err)
            return None

    def get_dual_weather_snapshot(self, config: dict[str, Any]) -> dict[str, Any]:
        city, _note = self._effective_city(config)
        owner_entry = self._weather_cache.get(city.strip()) if city else None
        owner_out = None
        if owner_entry and (time.time() - owner_entry[0]) <= 5400.0:
            owner_out = {"summary": owner_entry[2], **owner_entry[1]}
        bot_out = None
        if self.host_bot_weather_enabled() and self._bot_weather_cache and (time.time() - self._bot_weather_cache[0]) <= 5400.0:
            bot_out = {"summary": self._bot_weather_cache[2], **self._bot_weather_cache[1]}
        return {"owner": owner_out, "bot": bot_out}

    async def refresh_cache(self, config: dict[str, Any], secrets: dict[str, str]) -> str | None:
        city, _note = self._effective_city(config)
        if not city:
            return None
        _data, summary = await self.fetch_city_weather(city, force=False)
        bot_res = None
        if self.host_bot_weather_enabled():
            try:
                bot_res = await self.refresh_bot_weather(force=False)
            except Exception:
                bot_res = None
        if bot_res:
            return f"{summary} | {bot_res[1]}"
        return summary

    def get_cached_ambient(self, config: dict[str, Any]) -> str | None:
        city, note = self._effective_city(config)
        if not city:
            return None
        cached = self._weather_cache.get(city.strip())
        if not cached:
            return None
        if (time.time() - cached[0]) > 5400.0:
            return None
        main_line = f"{cached[2]}（{note}）" if note and "兜底" in note else cached[2]
        if self.host_bot_weather_enabled() and self._bot_weather_cache and (time.time() - self._bot_weather_cache[0]) <= 5400.0:
            return f"{main_line}；{self._bot_weather_cache[2]}"
        return main_line

    async def execute_action(
        self,
        action: str,
        params: dict[str, Any],
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
        update_config: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ActionResult:
        if action == "query_city":
            fallback_city, _note = self._effective_city(config)
            target = str((params or {}).get("city") or fallback_city or "").strip()
            if not target:
                return ActionResult(ok=False, summary="缺少要查询的城市名", error="missing city")
            data, summary = await self.fetch_city_weather(target, force=True)
            return ActionResult(ok=True, summary=summary, data=data, needs_followup=True)

        if action == "set_city":
            target = str((params or {}).get("city") or "").strip()
            if not target:
                return ActionResult(ok=False, summary="缺少目标城市名", error="missing city")
            data, summary = await self.fetch_city_weather(target, force=True)
            update_config({"city": target, "enabled": True})
            return ActionResult(
                ok=True,
                summary=f"已将默认关注城市切换为「{target}」。{summary}",
                data=data,
                needs_followup=False,
            )

        return ActionResult(ok=False, summary=f"天气模块不支持动作 {action}", error="unknown action")

    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        city, note = self._effective_city(config)
        t0 = time.perf_counter()
        data, summary = await self.fetch_city_weather(city, force=True)
        detail = f"{summary} · {note}" if note else summary
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "detail": detail,
            "data": data,
        }


def create_integration() -> WeatherIntegration:
    return WeatherIntegration()
