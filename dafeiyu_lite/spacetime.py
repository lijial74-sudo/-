"""时空自知提示词构造：基于准确时区计算机器人所在驻地与群友/主人的当前时间及时差。"""

from __future__ import annotations

import datetime
from typing import Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .special_days import SpecialDayRecord, format_lunar_date, resolve_today_special_days


_WEEKDAYS: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def validate_timezone(name: str) -> str:
    """校验并返回合法的 IANA 时区标识，无效时抛出中文提示异常。"""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("时区标识不能为空（例如 America/Los_Angeles 或 Asia/Shanghai）")
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as err:
        raise ValueError(
            f"无效时区标识: {cleaned}（请使用标准 IANA 时区，例如 America/Los_Angeles 或 Asia/Shanghai）"
        ) from err
    return cleaned


def _resolve_tz(name: str, fallback_hours: int) -> datetime.tzinfo:
    """解析 IANA 时区名称，缺失 tzdata 时安全回退到固定 UTC 偏移。"""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return datetime.timezone(datetime.timedelta(hours=fallback_hours))


def _format_utc_offset(dt: datetime.datetime) -> str:
    """格式化 UTC 偏移字符串（如 UTC-8、UTC+8 或 UTC+5:30）。"""
    offset = dt.utcoffset() or datetime.timedelta(0)
    total_minutes = int(round(offset.total_seconds() / 60))
    sign = "+" if total_minutes >= 0 else "-"
    abs_min = abs(total_minutes)
    hours, mins = divmod(abs_min, 60)
    if mins == 0:
        return f"UTC{sign}{hours}"
    return f"UTC{sign}{hours}:{mins:02d}"


def _fmt_clock(dt: datetime.datetime) -> str:
    """格式化为不含 UTC 偏移的中文日期星期时间。"""
    weekday = _WEEKDAYS[dt.weekday()]
    return f"{dt:%Y-%m-%d} {weekday} {dt:%H:%M}"


def _fmt(dt: datetime.datetime) -> str:
    """格式化为包含中文星期与 UTC 偏移的可读时间字符串。"""
    return f"{_fmt_clock(dt)}（{_format_utc_offset(dt)}）"


def get_spacetime_snapshot(
    *,
    bot_location: str,
    bot_tz: str,
    user_location: str,
    user_tz: str,
    now_utc: datetime.datetime | None = None,
    custom_special_days: Sequence[SpecialDayRecord] = (),
    scope_key: str = "",
    greeted_today: bool = False,
    assistant_turns_today: int = 0,
) -> dict:
    """返回结构化双地时空快照（含今日年月日、农历与特殊节日/生日状态）。"""
    if now_utc is None:
        base_utc = datetime.datetime.now(datetime.timezone.utc)
    elif now_utc.tzinfo is None:
        base_utc = now_utc.replace(tzinfo=datetime.timezone.utc)
    else:
        base_utc = now_utc.astimezone(datetime.timezone.utc)

    bot_zone = _resolve_tz(bot_tz, fallback_hours=-8)
    user_zone = _resolve_tz(user_tz, fallback_hours=8)
    bot_dt = base_utc.astimezone(bot_zone)
    user_dt = base_utc.astimezone(user_zone)

    bot_offset = bot_dt.utcoffset() or datetime.timedelta(0)
    user_offset = user_dt.utcoffset() or datetime.timedelta(0)
    diff_hours = abs((user_offset - bot_offset).total_seconds()) / 3600.0
    if abs(diff_hours - round(diff_hours)) < 1e-6:
        diff_str = str(int(round(diff_hours)))
    else:
        diff_str = f"{diff_hours:.1f}"

    user_time_label = "北京时间" if user_tz == "Asia/Shanghai" else "当地时间"
    bot_offset_str = _format_utc_offset(bot_dt)
    user_offset_str = _format_utc_offset(user_dt)
    bot_clock = _fmt_clock(bot_dt)
    user_clock = _fmt_clock(user_dt)

    user_date = user_dt.date()
    user_date_str = user_date.isoformat()
    user_date_cn = f"{user_date.year}年{user_date.month}月{user_date.day}日"
    user_weekday = _WEEKDAYS[user_date.weekday()]
    user_lunar = format_lunar_date(user_date)
    today_special = resolve_today_special_days(user_date, custom_special_days, scope_key=scope_key)
    lunar_part = f" · {user_lunar}" if user_lunar else ""

    if today_special:
        day_labels = "、".join(
            f"{sd.name}" + (f"（{sd.greeting_hint}）" if sd.greeting_hint else "")
            for sd in today_special
        )
        if not greeted_today and assistant_turns_today < 4:
            special_note = (
                f"今日日期与特别日子：今天是 {user_date_cn}（{user_weekday}{lunar_part}），今天是【{day_labels}】。"
                "当前会话今天还未送过节日/生日祝福；你可以在这次或今天开头几轮对话的合适时机，"
                "用大肥鱼自己的自然口吻顺带送上祝福（不必强行塞在第一句，聊顺了带一句即可；送过一次就够了，不要重复刷屏）。"
            )
        else:
            special_note = (
                f"今日日期与特别日子：今天是 {user_date_cn}（{user_weekday}{lunar_part}），今天是【{day_labels}】"
                "（今天无需再主动重复送祝福，保持自然聊天即可，除非对方主动聊起节日或纪念日）。"
            )
    else:
        special_note = f"今日日期：今天是 {user_date_cn}（{user_weekday}{lunar_part}）。"

    note = (
        f"时空自知：你（大肥鱼）运行在{bot_location}，当地时间 {bot_clock}（{bot_offset_str}）；"
        f"群友/主人都在{user_location}，当前{user_time_label} {user_clock}（{user_offset_str}）。"
        f"两地相差 {diff_str} 小时。群友说的“今天/明天/早上/晚上/几点”一律按{user_time_label}理解，"
        f"问候和时间相关回答也以{user_time_label}为准，但绝不覆盖长期记忆或核心画像中记录的对方个人习惯与安排；"
        "只有被问到你在哪、你那边几点时才提自己的当地时间，平时不要主动报时报地点。"
        f"\n{special_note}"
    )
    return {
        "bot_location": bot_location,
        "bot_timezone": bot_tz,
        "bot_time": bot_clock,
        "bot_offset": bot_offset_str,
        "user_location": user_location,
        "user_timezone": user_tz,
        "user_time": user_clock,
        "user_offset": user_offset_str,
        "user_time_label": user_time_label,
        "user_date": user_date_str,
        "user_date_cn": user_date_cn,
        "user_lunar": user_lunar,
        "today_special_days": [sd.to_dict() for sd in today_special],
        "diff_hours": diff_str,
        "server_utc_iso": base_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": note,
    }


def build_spacetime_note(
    *,
    bot_location: str,
    bot_tz: str,
    user_location: str,
    user_tz: str,
    now_utc: datetime.datetime | None = None,
    custom_special_days: Sequence[SpecialDayRecord] = (),
    scope_key: str = "",
    greeted_today: bool = False,
    assistant_turns_today: int = 0,
) -> str:
    """生成单轮时空与今日节日/纪念日自知文案。"""
    return str(
        get_spacetime_snapshot(
            bot_location=bot_location,
            bot_tz=bot_tz,
            user_location=user_location,
            user_tz=user_tz,
            now_utc=now_utc,
            custom_special_days=custom_special_days,
            scope_key=scope_key,
            greeted_today=greeted_today,
            assistant_turns_today=assistant_turns_today,
        )["note"]
    )


def build_compact_spacetime_note(
    *,
    bot_location: str,
    bot_tz: str,
    user_location: str,
    user_tz: str,
    now_utc: datetime.datetime | None = None,
    custom_special_days: Sequence[SpecialDayRecord] = (),
    scope_key: str = "",
    greeted_today: bool = False,
    assistant_turns_today: int = 0,
) -> str:
    """生成热窗增量轮次使用的极简 1 行时空时钟（避免每轮重贴完整时空规则说明）。"""
    snap = get_spacetime_snapshot(
        bot_location=bot_location,
        bot_tz=bot_tz,
        user_location=user_location,
        user_tz=user_tz,
        now_utc=now_utc,
        custom_special_days=custom_special_days,
        scope_key=scope_key,
        greeted_today=greeted_today,
        assistant_turns_today=assistant_turns_today,
    )
    line = f"时间：{snap['user_time_label']} {snap['user_time']} | 驻地 {snap['bot_time']}"
    specials = snap.get("today_special_days") or []
    if specials and not greeted_today and assistant_turns_today < 4:
        names = "、".join(str(sd.get("name") or "") for sd in specials if sd.get("name"))
        if names:
            line += f" | 今日特别日子【{names}】（未送祝福，合适时顺口祝福一次）"
    return line
