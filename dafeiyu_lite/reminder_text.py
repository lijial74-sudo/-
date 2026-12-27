"""只从独立的中文文本解析主人明确提出的提醒。时间一律在指定时区内计算。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
import unicodedata
from zoneinfo import ZoneInfo

from .private_notebook import safe_private_text

EXAMPLE = "还没设置。请把时间和事情说清楚，比如「明早八点提醒我带伞」或「20分钟后提醒我喝水」。"
REPEATS = {"once": "单次", "daily": "每天", "weekdays": "工作日", "weekly": "每周"}
_NUMBER = r"(?:[0-9]{1,5}|[零〇][0-9]|[零〇一二两三四五六七八九十]{1,3})"
_DAYS = "一二三四五六日"
_DURATION = re.compile(
    rf"(?:(?P<half>半个?小时|一刻钟)|(?P<half_hour>0|[1-9][0-9]{{0,4}})\.5个?小时|(?P<num>{_NUMBER})(?P<unit>分钟|分|个半小时|个?小时|天))"
)
_CLOCK = re.compile(
    rf"(?P<period>早上|早晨|清晨|上午|中午|下午|傍晚|晚上|夜里|凌晨)?\s*"
    rf"(?P<hour>{_NUMBER})(?::(?P<mm>[0-9]{{2}})|[点时]钟?(?:(?P<quarter>半|一刻|三刻)|(?P<minute>{_NUMBER})分?)?)"
)
_DAY = re.compile(
    rf"(?P<name>今天|明天|后天|大后天)|(?P<week>这|本|下|每)?(?:周|星期|礼拜)(?P<weekday>[一二三四五六日天1-7])"
    rf"|(?:(?P<year>[0-9]{{4}})(?:年|[-/]))?(?P<month>{_NUMBER})(?:月|[-/])(?P<day>{_NUMBER})[日号]?"
    rf"|(?P<repeat>每天|每日|每个工作日|工作日)"
)
_REQUEST = re.compile(r"^(?:请你|请|麻烦你|麻烦|帮我|记得|能不能帮我)?(?:帮我)?(?:在|到|过)?")
_VERB = re.compile(r"(?:记得|帮忙)?(?:提醒(?:一下)?我|叫醒我|叫我|问问我|问我一下|关心我一下)")
_TIME_HINT = re.compile(r"^(?:今|明|后天|大后天|早|晚|清晨|上午|中午|下午|傍晚|夜里|凌晨|每|工作日|[本这下]?(?:周|星期|礼拜)|半|[0-9零〇一二两三四五六七八九十])")
_CREATE = re.compile(r"^(?:请|麻烦)?(?:帮我)?(?:新增|设置|添加|创建)(?:一个)?提醒[ :,]*")
_ACTION = re.compile(r"^(取消|删除|完成|跳过|推迟|稍后|修改|更改|改)(?:提醒|任务)\s*#?\s*([0-9]{1,12})(.*)$")
_LIST = {"提醒列表", "我的提醒", "看看提醒", "查看提醒", "查看我的提醒", "待办列表", "任务列表", "有哪些提醒", "我有哪些提醒", "看看我的提醒"}
HELP = "可以说「明天下午三点提醒我取快递」「每天8点提醒我喝水」「明晚7点问问我面试怎么样」。\n用「提醒列表」查编号，接着说「推迟提醒 1 10分钟」「修改提醒 1 明早九点」「完成提醒 1」或「取消提醒 1」。完成会结束整项重复提醒。"


@dataclass(frozen=True)
class Schedule:
    when: datetime
    repeat: str
    content: str


def _int(value: str) -> int:
    if value.isascii() and value.isdecimal():
        return int(value)
    digits = "零一二三四五六七八九"
    value = value.replace("两", "二").replace("〇", "零")
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", value):
        left, right = value.split("十")
        return (digits.index(left) if left else 1) * 10 + (digits.index(right) if right else 0)
    if len(value) == 1 and value in digits:
        return digits.index(value)
    if len(value) == 2 and value[0] == "零" and value[1] in digits:
        return digits.index(value[1])
    if len(value) == 2 and value[0] == "零" and value[1].isascii() and value[1].isdecimal():
        return int(value[1])
    raise ValueError(EXAMPLE)


def minutes(text: str) -> int:
    m = _DURATION.fullmatch(text)
    if not m:
        raise ValueError("请说明推迟多久，比如「推迟提醒 1 10分钟」。")
    if m["half"]:
        return 15 if m["half"] == "一刻钟" else 30
    if m["half_hour"] is not None:
        n = int(m["half_hour"]) * 60 + 30
    else:
        unit = m["unit"]
        n = _int(m["num"]) * (1440 if unit == "天" else 60 if unit.endswith("小时") else 1)
        if unit == "个半小时":
            n += 30
    if not 1 <= n <= 366 * 1440:
        raise ValueError("间隔需要在 1 分钟到 366 天之间。")
    return n


def _clock(m: re.Match) -> tuple[int, int]:
    hour = _int(m["hour"])
    minute = {"半": 30, "一刻": 15, "三刻": 45}.get(m["quarter"], 0)
    if m["mm"] or m["minute"]:
        minute = _int(m["mm"] or m["minute"])
    period = m["period"]
    if hour > 23 or minute > 59:
        raise ValueError(EXAMPLE)
    if period in ("晚上", "下午", "傍晚", "夜里", "中午"):
        if 1 <= hour < 12 and not (period == "中午" and hour >= 10):
            hour += 12
        elif hour == 0 or (hour == 12 and period in ("晚上", "夜里")):
            raise ValueError("零点容易记错日期，请用「明天00:00」这样的写法。")
    if (period in ("清晨", "早晨", "早上", "上午", "凌晨") and hour > 12) or (
        period == "凌晨" and hour == 12
    ):
        raise ValueError(EXAMPLE)
    return hour, minute


def _local(day: date, hour: int, minute: int, tz: ZoneInfo) -> datetime | None:
    """夏令时跳过的时刻不移到别的钟点。回拨产生两个同名时刻时只取第一个。"""
    when = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    return when if datetime.fromtimestamp(when.timestamp(), tz) == when else None


def next_occurrence(anchor: datetime, repeat: str, after: float) -> datetime:
    """按创建时的墙上时钟续排。长时间离线后最多补一次，不回放每个错过的周期。"""
    if repeat not in ("daily", "weekdays", "weekly"):
        raise ValueError("只有重复提醒可以跳过本次。")
    tz = anchor.tzinfo
    first = max(anchor.date(), datetime.fromtimestamp(after, tz).date())
    for offset in range(16):
        day = first + timedelta(days=offset)
        if (repeat == "weekly" and day.weekday() != anchor.weekday()) or (repeat == "weekdays" and day.weekday() >= 5):
            continue
        candidate = _local(day, anchor.hour, anchor.minute, tz)
        if candidate is not None and candidate.timestamp() > after:
            return candidate
    raise ValueError("未能确定下次提醒的时间。")


def schedule(text: str, now: datetime) -> Schedule:
    """解析时间前缀，剩余部分原样留作提醒内容。"""
    if not isinstance(now.tzinfo, ZoneInfo):
        raise ValueError("请先在控制台设置有效的主人时区。")
    raw = unicodedata.normalize("NFKC", text).strip()
    raw = re.sub(r"^(?:在|过|到)", "", raw)
    if interval := _DURATION.match(raw):
        tail = raw[interval.end():].lstrip()
        if tail.startswith(("后", "以后", "之后")):
            duration = minutes(interval[0])
            return Schedule(datetime.fromtimestamp(now.timestamp() + 60 * duration, now.tzinfo),
                            "once", re.sub(r"^(?:之后|以后|后)", "", tail).lstrip(" ,:"))
    raw = re.sub(r"^([今明])([早晚])(?:上)?", lambda m: m[1] + "天" + ("早上" if m[2] == "早" else "晚上"), raw)
    day = now.date()
    repeat, implicit = "once", True
    if m := _DAY.match(raw):
        raw = raw[m.end():].lstrip(" ,")
        implicit = False
        if m["name"]:
            day += timedelta(days={"今天": 0, "明天": 1, "后天": 2, "大后天": 3}[m["name"]])
        elif m["weekday"]:
            wd = m["weekday"].replace("天", "日")
            idx = int(wd) - 1 if wd.isdecimal() else _DAYS.index(wd)
            diff = idx - day.weekday()
            if m["week"] in ("这", "本", "下"):
                day += timedelta(days=diff + (7 if m["week"] == "下" else 0))
            else:
                day += timedelta(days=diff % 7)
                repeat = "weekly" if m["week"] == "每" else "once"
                implicit = True
        elif m["repeat"]:
            repeat = "weekdays" if "工作日" in m["repeat"] else "daily"
        else:
            try:
                day = date(int(m["year"] or day.year), _int(m["month"]), _int(m["day"]))
            except ValueError:
                raise ValueError("没找到这个日期，请检查月份和天数。") from None
    clock = _CLOCK.match(raw)
    if not clock:
        raise ValueError(EXAMPLE)
    hour, minute = _clock(clock)
    content = raw[clock.end():].lstrip(" ,:")
    if re.match(r"^(?:左右|多钟?|前后|以后|过后|之前|[.:0-9]|半|之后|到\d|或|还是|大概|到[一二三四五六七八九十])", content):
        raise ValueError(EXAMPLE)
    when = _local(day, hour, minute, now.tzinfo)
    if when is None:
        raise ValueError("这个时区当天没有这个钟点，请换一个时间。")
    if repeat != "once":
        when = next_occurrence(when, repeat, now.timestamp())
    elif when.timestamp() <= now.timestamp():
        if not implicit:
            raise ValueError("这个时间已经过去了，请换个将来的时间。")
        when = _local(day + timedelta(days=7 if m else 1), hour, minute, now.tzinfo)
        if when is None:
            raise ValueError("这个时区当天没有这个钟点，请换一个时间。")
    if (when.date() - now.date()).days > 366 * 5:
        raise ValueError("只支持未来五年内的提醒。")
    return Schedule(when, repeat, content)


def command(text: str) -> dict | None:
    """只认整句。转述、聊天中提及的指令、模型输出都不能建立提醒。"""
    raw = unicodedata.normalize("NFKC", text).strip().rstrip("。!~").strip()
    if m := re.fullmatch(r"(?:提醒|任务|待办)列表\s*([0-9]{1,3})", raw):
        return {"op": "list", "page": int(m[1])}
    if raw.rstrip("?") in _LIST:
        return {"op": "list"}
    if raw in {"提醒帮助", "提醒用法", "怎么设置提醒", "怎么设置提醒?"}:
        return {"op": "help"}
    if match := _ACTION.fullmatch(raw):
        op = {"取消": "cancel", "删除": "delete", "完成": "complete", "跳过": "skip",
              "推迟": "snooze", "稍后": "snooze"}.get(match[1], "edit")
        arg = match[3].lstrip(" ,:")
        if (arg and op not in ("snooze", "edit")) or raw.endswith(("?", "吗", "呢")):
            return {"op": "help"}
        return {"op": op, "id": int(match[2]), "value": re.sub(r"^改(?:到|为|成)", "", arg)}
    if raw in {"取消提醒", "删除提醒", "完成提醒", "稍后提醒", "推迟提醒", "修改提醒"}:
        return {"op": "help"}
    if setup := _CREATE.match(raw):
        raw = raw[setup.end():]
        if not _VERB.search(raw):
            return {"op": "create", "value": raw, "body": "", "kind": "reminder"}
    raw = _REQUEST.sub("", raw)
    verb = _VERB.search(raw)
    if not verb:
        return None
    prefix = raw[:verb.start()].rstrip(" ,")
    if prefix and (not _TIME_HINT.match(prefix) or re.search(r"同事|朋友|他|她|刚才|上次|告诉|说过|说了", prefix)):
        return None
    if not prefix and "提醒" not in verb[0]:
        return None
    if len(prefix) > 36 or raw.endswith(("?", "可以吗", "行吗", "好不好", "好吗")):
        return {"op": "help"} if "提醒" in verb[0] else None
    body = raw[verb.end():].lstrip(" ,:")
    kind = "care" if "问" in verb[0] or "关心" in verb[0] else "reminder"
    if prefix and verb[0].endswith("叫醒我") and not body:
        body = "起床"
    if prefix and verb[0].endswith("关心我一下") and not body:
        body = "现在感觉怎么样啦"
    return {"op": "create", "value": prefix or body, "body": body if prefix else "",
            "time_first": bool(prefix), "kind": kind}


def checked_content(text: str) -> str:
    if not text or not re.search(r"\w", text):
        raise ValueError(EXAMPLE)
    if len(text) > 80 or not safe_private_text(text):
        raise ValueError("请用 80 字以内的日常事项，不要带私密信息、链接或指令。")
    if _VERB.search(text) or re.search(r"^(?:如果|要是|的话|不要提醒)|[?]$|(?:可以吗|好不好|行吗|好吗)$", text):
        raise ValueError(EXAMPLE)
    return text


def new_request(data: dict, now: datetime) -> Schedule:
    plan = schedule(data["value"], now)
    if data.get("time_first") and (plan.content or not data["body"]):
        raise ValueError(EXAMPLE)
    if data["kind"] == "reminder" and (data["body"] or plan.content).endswith(("吗", "么", "呢")):
        raise ValueError(EXAMPLE)
    return Schedule(plan.when, plan.repeat, checked_content(data["body"] or plan.content))
