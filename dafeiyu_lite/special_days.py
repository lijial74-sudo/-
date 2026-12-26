"""公历/农历日期与特殊节日、生日、纪念日识别及自主学习解析（零外部依赖）。"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Sequence


# 标准农历数据表（1900–2100，共 201 年，基准公历 1900-01-31 为农历 1900 年正月初一）
# 低 4 位: 闰月月份 (0 表示无闰月)
# 第 4~15 位 (高位到低位): 1~12 月大小月 (1=30天, 0=29天)
# 第 16 位: 闰月大小月 (1=30天, 0=29天)
_LUNAR_INFO: tuple[int, ...] = (
    0x04BD8, 0x04AE0, 0x0A570, 0x054D5, 0x0D260, 0x0D950, 0x16554, 0x056A0, 0x09AD0, 0x055D2,
    0x04AE0, 0x0A5B6, 0x0A4D0, 0x0D250, 0x1D255, 0x0B540, 0x0D6A0, 0x0ADA2, 0x095B0, 0x14977,
    0x04970, 0x0A4B0, 0x0B4B5, 0x06A50, 0x06D40, 0x1AB54, 0x02B60, 0x09570, 0x052F2, 0x04970,
    0x06566, 0x0D4A0, 0x0EA50, 0x06E95, 0x05AD0, 0x02B60, 0x186E3, 0x092E0, 0x1C8D7, 0x0C950,
    0x0D4A0, 0x1D8A6, 0x0B550, 0x056A0, 0x1A5B4, 0x025D0, 0x092D0, 0x0D2B2, 0x0A950, 0x0B557,
    0x06CA0, 0x0B550, 0x15355, 0x04DA0, 0x0A5B0, 0x14573, 0x052B0, 0x0A9A8, 0x0E950, 0x06AA0,
    0x0AEA6, 0x0AB50, 0x04B60, 0x0AAE4, 0x0A570, 0x05260, 0x0F263, 0x0D950, 0x05B57, 0x056A0,
    0x096D0, 0x04DD5, 0x04AD0, 0x0A4D0, 0x0D4D4, 0x0D250, 0x0D558, 0x0B540, 0x0B6A0, 0x195A6,
    0x095B0, 0x049B0, 0x0A974, 0x0A4B0, 0x0B27A, 0x06A50, 0x06D40, 0x0AF46, 0x0AB60, 0x09570,
    0x04AF5, 0x04970, 0x064B0, 0x074A3, 0x0EA50, 0x06B58, 0x05AC0, 0x0AB60, 0x096D5, 0x092E0,
    0x0C960, 0x0D954, 0x0D4A0, 0x0DA50, 0x07552, 0x056A0, 0x0ABB7, 0x025D0, 0x092D0, 0x0CAB5,
    0x0A950, 0x0B4A0, 0x0BAA4, 0x0AD50, 0x055D9, 0x04BA0, 0x0A5B0, 0x15176, 0x052B0, 0x0A930,
    0x07954, 0x06AA0, 0x0AD50, 0x05B52, 0x04B60, 0x0A6E6, 0x0A4E0, 0x0D260, 0x0EA65, 0x0D530,
    0x05AA0, 0x076A3, 0x096D0, 0x04AFB, 0x04AD0, 0x0A4D0, 0x1D0B6, 0x0D250, 0x0D520, 0x0DD45,
    0x0B5A0, 0x056D0, 0x055B2, 0x049B0, 0x0A577, 0x0A4B0, 0x0AA50, 0x1B255, 0x06D20, 0x0ADA0,
    0x14B63, 0x09370, 0x049F8, 0x04970, 0x064B0, 0x168A6, 0x0EA50, 0x06B20, 0x1A6C4, 0x0AAE0,
    0x092E0, 0x0D2E3, 0x0C960, 0x0D557, 0x0D4A0, 0x0DA50, 0x05D55, 0x056A0, 0x0A6D0, 0x055D4,
    0x052D0, 0x0A9B8, 0x0A950, 0x0B4A0, 0x0B6A6, 0x0AD50, 0x055A0, 0x0ABA4, 0x0A5B0, 0x052B0,
    0x0B273, 0x06930, 0x07337, 0x06AA0, 0x0AD50, 0x14B55, 0x04B60, 0x0A570, 0x054E4, 0x0D160,
    0x0E968, 0x0D520, 0x0DAA0, 0x16AA6, 0x056D0, 0x04AE0, 0x0A9D4, 0x0A2D0, 0x0D150, 0x0F252,
    0x0D520,
)
_LUNAR_BASE_DATE = datetime.date(1900, 1, 31)

_LUNAR_MONTH_NAMES: tuple[str, ...] = (
    "", "正月", "二月", "三月", "四月", "五月", "六月",
    "七月", "八月", "九月", "十月", "十一月", "腊月",
)
_LUNAR_DAY_NAMES: tuple[str, ...] = (
    "",
    "初一", "初二", "初三", "初四", "初五", "初六", "初七", "初八", "初九", "初十",
    "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
    "廿一", "廿二", "廿三", "廿四", "廿五", "廿六", "廿七", "廿八", "廿九", "三十",
)


@dataclass(slots=True)
class SpecialDayRecord:
    """特殊日子（内置节日、用户自定义或自主学习的生日/纪念日）。"""

    id: int | None
    scope_key: str
    name: str
    calendar: str  # "solar" | "lunar"
    month: int
    day: int
    year: int | None = None
    greeting_hint: str = ""
    note: str = ""
    source: str = "builtin"  # "builtin" | "manual" | "learned"
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scope_key": self.scope_key,
            "name": self.name,
            "calendar": self.calendar,
            "month": self.month,
            "day": self.day,
            "year": self.year,
            "greeting_hint": self.greeting_hint,
            "note": self.note,
            "source": self.source,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _lunar_leap_month(year: int) -> int:
    return _LUNAR_INFO[year - 1900] & 0xF


def _lunar_leap_days(year: int) -> int:
    if _lunar_leap_month(year):
        return 30 if (_LUNAR_INFO[year - 1900] & 0x10000) else 29
    return 0


def _lunar_month_days(year: int, month: int) -> int:
    return 30 if (_LUNAR_INFO[year - 1900] & (0x10000 >> month)) else 29


def _lunar_year_days(year: int) -> int:
    total = 348
    info = _LUNAR_INFO[year - 1900]
    bit = 0x8000
    while bit > 0x8:
        if info & bit:
            total += 1
        bit >>= 1
    return total + _lunar_leap_days(year)


def solar_to_lunar(target_date: datetime.date) -> tuple[int, int, int, bool] | None:
    """将公历日期转换为 (lunar_year, lunar_month, lunar_day, is_leap_month)。超出 1900-2100 返回 None。"""
    if target_date < _LUNAR_BASE_DATE or target_date.year > 2100:
        return None
    offset = (target_date - _LUNAR_BASE_DATE).days
    year = 1900
    while year <= 2100:
        ydays = _lunar_year_days(year)
        if offset < ydays:
            break
        offset -= ydays
        year += 1
    if year > 2100:
        return None

    leap = _lunar_leap_month(year)
    is_leap = False
    leap_done = False
    month = 1
    while month <= 12:
        if leap > 0 and month == leap + 1 and not leap_done:
            month -= 1
            is_leap = True
            mdays = _lunar_leap_days(year)
        else:
            mdays = _lunar_month_days(year, month)
        if offset < mdays:
            break
        offset -= mdays
        if is_leap:
            is_leap = False
            leap_done = True
        month += 1
    return (year, month, offset + 1, is_leap)


def format_lunar_date(target_date: datetime.date) -> str:
    """格式化公历日期对应的农历中文字符串（如 农历十一月十七）。"""
    lunar = solar_to_lunar(target_date)
    if lunar is None:
        return ""
    _ly, lm, ld, is_leap = lunar
    m_name = _LUNAR_MONTH_NAMES[lm] if 1 <= lm <= 12 else f"{lm}月"
    d_name = _LUNAR_DAY_NAMES[ld] if 1 <= ld <= 30 else f"{ld}日"
    return f"农历{'闰' if is_leap else ''}{m_name}{d_name}"


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> datetime.date:
    """返回某年某月第 nth 个星期 weekday（Monday=0 .. Sunday=6）。"""
    first = datetime.date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + datetime.timedelta(days=delta + (nth - 1) * 7)


def _qingming_day(year: int) -> int:
    """计算 2000-2099 年清明节公历日期（4 月 4 日或 5 日）。"""
    if 2000 <= year <= 2099:
        y = year % 100
        return int(y * 0.2422 + 4.81) - int(y / 4)
    return 4


_SOLAR_BUILTIN: dict[tuple[int, int], tuple[str, str]] = {
    (1, 1): ("元旦", "新年快乐"),
    (2, 14): ("情人节", "情人节快乐"),
    (3, 8): ("妇女节", "节日快乐"),
    (4, 1): ("愚人节", "愚人节小心别被整蛊"),
    (5, 1): ("劳动节", "五一快乐，好好歇歇"),
    (5, 4): ("青年节", "青年节快乐"),
    (6, 1): ("儿童节", "六一快乐，永保童心"),
    (8, 1): ("建军节", "节日致敬"),
    (9, 10): ("教师节", "教师节快乐"),
    (10, 1): ("国庆节", "国庆快乐"),
    (10, 31): ("万圣夜", "万圣节快乐"),
    (12, 24): ("平安夜", "平安夜平平安安"),
    (12, 25): ("圣诞节", "圣诞快乐"),
    (12, 31): ("跨年夜", "跨年快乐，迎接新的一年"),
}

_LUNAR_BUILTIN: dict[tuple[int, int], tuple[str, str]] = {
    (1, 1): ("春节", "新年快乐，万事顺遂"),
    (1, 15): ("元宵节", "元宵节快乐，记得吃汤圆"),
    (5, 5): ("端午节", "端午安康，记得吃粽子"),
    (7, 7): ("七夕节", "七夕快乐"),
    (8, 15): ("中秋节", "中秋快乐，人月两团圆"),
    (9, 9): ("重阳节", "重阳安康"),
    (12, 8): ("腊八节", "腊八快乐，喝碗热粥"),
    (12, 23): ("小年", "小年快乐"),
}


def get_builtin_special_days(target_date: datetime.date) -> list[SpecialDayRecord]:
    """返回指定公历日期命中的全部内置公历与农历节日。"""
    found: list[SpecialDayRecord] = []
    # 1) 固定公历节日
    solar_hit = _SOLAR_BUILTIN.get((target_date.month, target_date.day))
    if solar_hit:
        name, hint = solar_hit
        found.append(
            SpecialDayRecord(
                id=None, scope_key="", name=name, calendar="solar",
                month=target_date.month, day=target_date.day,
                greeting_hint=hint, source="builtin",
            )
        )
    # 2) 动态计算公历节日
    if target_date.month == 4 and target_date.day == _qingming_day(target_date.year):
        found.append(
            SpecialDayRecord(
                id=None, scope_key="", name="清明节", calendar="solar",
                month=4, day=target_date.day, greeting_hint="清明时节注意出行与天气", source="builtin",
            )
        )
    if target_date == _nth_weekday_of_month(target_date.year, 5, 6, 2):
        found.append(
            SpecialDayRecord(
                id=None, scope_key="", name="母亲节", calendar="solar",
                month=5, day=target_date.day, greeting_hint="母亲节温馨祝福", source="builtin",
            )
        )
    if target_date == _nth_weekday_of_month(target_date.year, 6, 6, 3):
        found.append(
            SpecialDayRecord(
                id=None, scope_key="", name="父亲节", calendar="solar",
                month=6, day=target_date.day, greeting_hint="父亲节温馨祝福", source="builtin",
            )
        )
    if target_date == _nth_weekday_of_month(target_date.year, 11, 3, 4):
        found.append(
            SpecialDayRecord(
                id=None, scope_key="", name="感恩节", calendar="solar",
                month=11, day=target_date.day, greeting_hint="感恩节快乐", source="builtin",
            )
        )

    # 3) 农历传统节日（非闰月）
    lunar = solar_to_lunar(target_date)
    if lunar is not None:
        _ly, lm, ld, is_leap = lunar
        if not is_leap:
            lunar_hit = _LUNAR_BUILTIN.get((lm, ld))
            if lunar_hit:
                name, hint = lunar_hit
                found.append(
                    SpecialDayRecord(
                        id=None, scope_key="", name=name, calendar="lunar",
                        month=lm, day=ld, greeting_hint=hint, source="builtin",
                    )
                )
        # 除夕：明天是农历正月初一（自动兼容腊月廿九与腊月三十）
        tomorrow_lunar = solar_to_lunar(target_date + datetime.timedelta(days=1))
        if tomorrow_lunar is not None and tomorrow_lunar[1] == 1 and tomorrow_lunar[2] == 1 and not tomorrow_lunar[3]:
            found.append(
                SpecialDayRecord(
                    id=None, scope_key="", name="除夕", calendar="lunar",
                    month=lm, day=ld, greeting_hint="除夕快乐，年夜饭吃好喝好", source="builtin",
                )
            )
    return found


def match_custom_special_days(
    target_date: datetime.date,
    records: Sequence[SpecialDayRecord],
    *,
    scope_key: str = "",
) -> list[SpecialDayRecord]:
    """筛选当天命中的自定义/自主学习特殊日子（支持阳历与农历）。"""
    lunar = solar_to_lunar(target_date)
    tomorrow_lunar = solar_to_lunar(target_date + datetime.timedelta(days=1))
    is_chuxi = bool(
        tomorrow_lunar is not None and tomorrow_lunar[1] == 1 and tomorrow_lunar[2] == 1 and not tomorrow_lunar[3]
    )
    matched: list[SpecialDayRecord] = []
    for rec in records:
        if not rec.enabled:
            continue
        if rec.scope_key and scope_key and rec.scope_key != scope_key:
            continue
        if rec.scope_key and not scope_key:
            # 全局视图（无 scope 过滤）全部展示
            pass
        if rec.calendar == "solar":
            if rec.month == target_date.month and rec.day == target_date.day:
                matched.append(rec)
        elif rec.calendar == "lunar" and lunar is not None:
            _ly, lm, ld, is_leap = lunar
            if not is_leap and (
                (rec.month == lm and rec.day == ld)
                or (rec.month == 12 and rec.day == 30 and is_chuxi)
            ):
                matched.append(rec)
    return matched


def resolve_today_special_days(
    target_date: datetime.date,
    custom_records: Sequence[SpecialDayRecord] = (),
    *,
    scope_key: str = "",
) -> list[SpecialDayRecord]:
    """合并当天命中的自定义/自主学习特殊日子与内置节日（自定义优先，按名称去重）。"""
    seen: set[str] = set()
    result: list[SpecialDayRecord] = []
    for rec in (*match_custom_special_days(target_date, custom_records, scope_key=scope_key), *get_builtin_special_days(target_date)):
        key = rec.name.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(rec)
    return result


def upcoming_special_days(
    start_date: datetime.date,
    custom_records: Sequence[SpecialDayRecord] = (),
    *,
    days_ahead: int = 30,
    scope_key: str = "",
) -> list[dict]:
    """返回未来 days_ahead 天内即将到来的特殊日子预览（供 WebUI 展示）。"""
    items: list[dict] = []
    for offset in range(1, max(1, days_ahead) + 1):
        d = start_date + datetime.timedelta(days=offset)
        hits = resolve_today_special_days(d, custom_records, scope_key=scope_key)
        if hits:
            items.append(
                {
                    "date": d.isoformat(),
                    "days_left": offset,
                    "names": [h.name for h in hits],
                    "sources": [h.source for h in hits],
                }
            )
    return items


# ---------- 从长期记忆自主提取生日 / 纪念日 ----------

_EVENT_CUE_RE = re.compile(r"(生日|过生日|破壳日|诞辰|纪念日|周年)")

_CN_MONTH_MAP: dict[str, int] = {
    "正": 1, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10, "冬": 11, "十一": 11, "腊": 12, "十二": 12,
}
_CN_DAY_MAP: dict[str, int] = {name: idx for idx, name in enumerate(_LUNAR_DAY_NAMES) if idx > 0}
_CN_DAY_MAP.update({"廿十": 20, "二一": 21, "二二": 22, "二三": 23, "二四": 24, "二五": 25, "二六": 26, "二七": 27, "二八": 28, "二九": 29})

_LUNAR_CN_DATE_RE = re.compile(
    r"(?:农历|阴历)\s*(正月|腊月|冬月|十一月|十二月|[一二三四五六七八九十]月)\s*"
    r"(初[一二三四五六七八九十]|十[一二三四五六七八九]|廿[一二三四五六七八九十]|二[十一二三四五六七八九]|三十)"
)
_ARABIC_DATE_RE = re.compile(
    r"(?P<cal>农历|阴历|阳历|公历)?\s*(?:(?P<year>(?:19|20)\d{2})\s*年\s*)?"
    r"(?P<month>1[0-2]|0?[1-9])\s*(?:月|[./\-])\s*(?P<day>3[01]|[12]\d|0?[1-9])\s*(?:日|号)?"
)


def _infer_event_name(text: str, cue: str, *, owner_name: str = "") -> str:
    """从文本上下文推断简洁清晰的事件名称（如 主人生日 / 某人生日 / 纪念日）。"""
    clean = text.strip()
    if cue in ("生日", "过生日", "破壳日", "诞辰"):
        # 优先识别主人/大肥鱼/具体称呼
        m_sub = re.search(r"(主人|大肥鱼|我|[\u4e00-\u9fffA-Za-z0-9_]{1,8}?)(?:的)?(?:阳历|公历|农历|阴历)?(?:生日|过生日|破壳日|诞辰)", clean)
        if m_sub:
            subj = m_sub.group(1)
            if subj in ("我", "用户", "主人"):
                return "主人生日"
            return f"{subj}生日"
        clean_owner = (owner_name or "").strip()
        if "主人" in clean or (clean_owner and clean_owner in clean):
            return "主人生日"
        return "生日"
    m_anniv = re.search(r"([\u4e00-\u9fffA-Za-z0-9]{1,8}?(?:纪念日|周年))", clean)
    if m_anniv:
        return m_anniv.group(1)
    return "纪念日"


def extract_special_days_from_text(text: str) -> list[dict]:
    """保守地从长期记忆文本中提取明确的生日/纪念日（无事件关键词绝不误提）。"""
    clean = (text or "").strip()
    if not clean:
        return []
    cue_m = _EVENT_CUE_RE.search(clean)
    if not cue_m:
        return []
    cue = cue_m.group(1)
    name = _infer_event_name(clean, cue)
    default_hint = "生日快乐" if "生日" in name else f"{name}快乐"
    results: list[dict] = []
    seen: set[tuple[str, int, int]] = set()

    # 1) 优先匹配中文农历写法（如 农历八月十五 / 阴历腊月初八）
    for m in _LUNAR_CN_DATE_RE.finditer(clean):
        m_key = m.group(1).rstrip("月")
        d_key = m.group(2)
        month = _CN_MONTH_MAP.get(m_key)
        day = _CN_DAY_MAP.get(d_key)
        if month and day and (1 <= month <= 12) and (1 <= day <= 30):
            sig = ("lunar", month, day)
            if sig not in seen:
                seen.add(sig)
                results.append(
                    {
                        "name": name,
                        "calendar": "lunar",
                        "month": month,
                        "day": day,
                        "year": None,
                        "greeting_hint": default_hint,
                        "note": clean[:120],
                    }
                )

    # 2) 匹配阿拉伯数字日期（如 5月20日 / 农历8月15日 / 2000年12月25日 / 05-20）
    if not results:
        for m in _ARABIC_DATE_RE.finditer(clean):
            cal_raw = m.group("cal") or ""
            # 防止把版本号/小数（如 v0.12.1 或 3.5 秒）误判为日期：如果使用了 '.'，要求前后不是版本号/小数格式
            matched_str = m.group(0)
            if "." in matched_str and not cal_raw and "年" not in matched_str:
                start_i = m.start()
                if start_i > 0 and clean[start_i - 1].lower() in ("v", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "."):
                    continue
            cal = "lunar" if cal_raw in ("农历", "阴历") else ("lunar" if any(k in clean for k in ("农历", "阴历")) and cal_raw not in ("阳历", "公历") else "solar")
            month = int(m.group("month"))
            day = int(m.group("day"))
            year = int(m.group("year")) if m.group("year") else None
            if cal == "lunar" and day > 30:
                continue
            if cal == "solar":
                try:
                    datetime.date(year or 2024, month, day)
                except ValueError:
                    continue
            sig = (cal, month, day)
            if sig not in seen:
                seen.add(sig)
                results.append(
                    {
                        "name": name,
                        "calendar": cal,
                        "month": month,
                        "day": day,
                        "year": year,
                        "greeting_hint": default_hint,
                        "note": clean[:120],
                    }
                )
    return results


# ---------- 祝福命中检测（避免重复刷屏） ----------

_GREETING_WORDS: tuple[str, ...] = (
    "快乐", "愉快", "安康", "平安", "幸福", "吉祥", "大吉", "团圆", "如意", "生快", "恭喜", "祝你", "祝大家", "祝老大", "merry", "happy",
)


def reply_mentions_special_day_greeting(reply_text: str, special_days: Sequence[SpecialDayRecord]) -> bool:
    """判断机器人回复中是否已自然送出当天特殊日子的祝福。"""
    low = (reply_text or "").strip().lower()
    if not low or not special_days:
        return False
    has_greet_word = any(w in low for w in _GREETING_WORDS)
    for sd in special_days:
        name = sd.name.strip().lower()
        if not name:
            continue
        if "圣诞" in name and ("圣诞快乐" in low or "merry christmas" in low or ("圣诞" in low and has_greet_word)):
            return True
        if "平安夜" in name and ("平安夜" in low and has_greet_word):
            return True
        if "生日" in name and ("生日快乐" in low or "生快" in low or "happy birthday" in low or ("生日" in low and has_greet_word)):
            return True
        if name in ("春节", "除夕", "元旦", "跨年夜") and (
            any(k in low for k in ("新年快乐", "新春快乐", "过年好", "除夕快乐", "元旦快乐", "跨年快乐"))
            or (name in low and has_greet_word)
        ):
            return True
        stem = name.rstrip("节夜日")
        if stem and stem in low and has_greet_word:
            return True
    return False
