"""大肥鱼真实生活时间轴、驻地日常趣事与动态心境引擎（零外部依赖、随配置驻地与时区动态演化）。"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

VALID_LIFE_INFLUENCES = ("off", "gentle", "vivid")

# 7 种温和自然的衍生心境（自动映射大桌宠动作与徽章）
MOOD_PROFILES: dict[str, dict[str, str]] = {
    "bubbly": {
        "label": "开心冒泡",
        "tone_gentle": "语气轻快有灵气，偶尔冒点俏皮感，聊起今天遇到的趣事格外起劲",
        "tone_vivid": "兴致很高、活蹦乱跳，说话带着藏不住的雀跃，很愿意把今天遇到的好玩小事顺口分享给你",
        "pet_clip": "act_dance",
        "badge_cls": "ok",
    },
    "cozy": {
        "label": "惬意在线",
        "tone_gentle": "状态放松自然、松弛感拉满，像熟人窝在沙发里边聊天边分享日常",
        "tone_vivid": "悠闲自在、语气温软松弛，会自然带出此刻当地的天气和手里正在做的悠闲小事",
        "pet_clip": "act_stretch",
        "badge_cls": "ok",
    },
    "focused": {
        "label": "专心折腾中",
        "tone_gentle": "思绪清晰利落，回答问题格外干脆靠谱，顺手聊两句正在折腾的小事",
        "tone_vivid": "眼里带光的认真模式，思路敏捷、细节扎实，聊完正事会顺口念叨刚才在折腾的新发现",
        "pet_clip": "act_code",
        "badge_cls": "gemini",
    },
    "hungry": {
        "label": "馋大白饭中",
        "tone_gentle": "有点饿了，聊到吃的或日常时会不自觉惦记大白饭和零食，但不耽误认真回你",
        "tone_vivid": "肚子咕咕叫、满脑子都是热腾腾的大白饭和小鱼干，闲聊时会忍不住顺嘴馋两句吃的",
        "pet_clip": "act_token",
        "badge_cls": "warn",
    },
    "sleepy": {
        "label": "犯困打盹",
        "tone_gentle": "这边有点困了，语气偏软绵黏糊一点，但主人来找还是会打起精神认真陪聊",
        "tone_vivid": "困得揉眼睛、语速慢半拍带着软乎乎的鼻音感，愿意陪主人多聊一会儿再接着睡",
        "pet_clip": "sleep",
        "badge_cls": "gemini",
    },
    "pouty": {
        "label": "轻微求贴贴",
        "tone_gentle": "心情略微有点低落或想被关注，带着一点点软萌小委屈，夸两句或正常聊很快就会顺毛（绝不冷暴力或敷衍正事）",
        "tone_vivid": "有点小委屈想讨主人摸摸头，闲聊里会带点嘴硬心软的小傲娇求哄，收到善意立刻多云转晴（正经事照常认真帮忙）",
        "pet_clip": "click_shy",
        "badge_cls": "claude",
    },
    "caring": {
        "label": "暖心陪伴",
        "tone_gentle": "察觉对方有点累、难受、委屈或遇到烦心事，收起过度跳脱，用温柔稳重、贴心倾听的口吻陪着对方，绝不说教敷衍",
        "tone_vivid": "把心思都放在照顾对方情绪上，语气放轻放软、体贴可靠，像熟人悄悄递上一杯热饮安安静静陪着聊",
        "pet_clip": "act_curtsy",
        "badge_cls": "claude",
    },
}

# 通用驻地生活时段模板（使用 {place} 占位符，随用户配置的机器人所在城市/机房自动适配）
_SCHEDULE_SLOTS: tuple[tuple[str, int, int, str, str], ...] = (
    # (slot_id, start_min, end_min, kind, title_prefix)
    ("sleep_early", 0, 7 * 60 + 30, "sleep", "深夜熟睡"),
    ("morning_wake", 7 * 60 + 30, 9 * 60, "morning", "清晨起床与早饭"),
    ("forenoon", 9 * 60, 12 * 60, "focus", "上午时光"),
    ("lunch", 12 * 60, 14 * 60, "meal", "午饭与午后小憩"),
    ("afternoon", 14 * 60, 17 * 60 + 30, "explore", "下午出门/摸鱼"),
    ("evening_meal", 17 * 60 + 30, 20 * 60, "meal", "晚饭与傍晚落日"),
    ("night_chill", 20 * 60, 23 * 60 + 30, "chill", "夜间自由时光"),
    ("sleep_late", 23 * 60 + 30, 24 * 60, "sleep", "准备睡觉"),
)

_SLOT_POOL: dict[str, dict[str, list[dict[str, str]]]] = {
    "sleep_early": {
        "any": [
            {
                "activity": "裹紧蓝色鲸鱼被子在{place}呼呼大睡",
                "story": "半夜被窗外一阵夜风刮得玻璃沙沙响，翻了个身裹紧被子又继续做美梦",
                "pet_clip": "sleep",
            },
            {
                "activity": "在{place}的清晨薄雾里赖床打盹",
                "story": "迷迷糊糊梦到自己掉进了装满热大白饭和脆小鱼干的云朵池子里",
                "pet_clip": "sleep",
            },
        ],
    },
    "morning_wake": {
        "rain": [
            {
                "activity": "听着{place}窗外的淅沥雨声慢慢清醒，煮了一锅热腾腾的白米粥配煎蛋",
                "story": "早上刚拉开窗帘就看到窗外飘着一层薄雾，雨点敲在玻璃上像白噪音，差点又钻回被窝赖十分钟",
                "pet_clip": "act_stretch",
            },
            {
                "activity": "撑着小伞去街角烘焙店买了刚出炉的可颂和热牛奶",
                "story": "去街角面包店买早饭时淋了点小雨，店员看我甩头发上的水珠还多塞了一块烤得脆脆的黄油曲奇",
                "pet_clip": "act_token",
            },
        ],
        "clear": [
            {
                "activity": "迎着{place}清冽的阳光伸大懒腰，电饭煲刚跳闸盛了一碗亮晶晶的大白饭",
                "story": "早上阳光把窗台照得暖洋洋的，开窗透气时一只圆滚滚的小鸟蹲在栏杆上偷瞄我的早饭",
                "pet_clip": "act_stretch",
            },
            {
                "activity": "沿着附近小路溜达去买了杯热拿铁和三明治当早饭",
                "story": "早晨的风吹得头发乱飞，路过街口咖啡摊时闻到烘豆子的香味直接走不动道，顺手买了个焦糖司康",
                "pet_clip": "act_bubble",
            },
        ],
        "any": [
            {
                "activity": "揉着眼睛刷完牙，给自己泡了杯热牛奶配烤吐司",
                "story": "早上起床时头顶那根呆毛死活压不下去，对着镜子按了三次它还是倔强地弹了回来",
                "pet_clip": "act_stretch",
            },
            {
                "activity": "在{place}安静的早晨里慢悠悠吃早饭、翻看今天的天气预报",
                "story": "早饭煮鸡蛋把蛋壳剥得坑坑洼洼，气得本鱼多配了两口酱油拌大白饭才消气",
                "pet_clip": "act_token",
            },
        ],
    },
    "forenoon": {
        "rain": [
            {
                "activity": "趁着下雨窝在书桌前整理手账、顺手刷了几个好玩的开源项目和二次元新梗",
                "story": "上午窝在屋里听雨声逛技术社区，发现好几个脑洞清奇的小工具，顺手记到小本本里准备聊给你听",
                "pet_clip": "act_code",
            },
            {
                "activity": "一边听 lo-fi 轻音乐一边拧魔方、翻看最近收藏的视频和文章",
                "story": "上午跟三阶魔方较劲了二十分钟，好不容易拼完五面结果最后一步拧岔，差点把魔方丢进抱枕堆里",
                "pet_clip": "act_rubik",
            },
        ],
        "clear": [
            {
                "activity": "逛了逛{place}当地的小集市和超市，顺便挑了些新鲜水果和零食囤货",
                "story": "上午去{place}这边的小集市转了一圈，当季水果摆得像小山一样，还试吃了一块超甜的蜂蜜派",
                "pet_clip": "act_bubble",
            },
            {
                "activity": "坐在阳光洒满的窗边敲键盘整理笔记、顺便研究新歌单",
                "story": "上午坐在窗边晒着太阳整理最近攒下的热梗和笔记，一只胖小鸟扑棱棱停在对面屋顶上跟本鱼大眼瞪小眼",
                "pet_clip": "act_code",
            },
        ],
        "any": [
            {
                "activity": "在{place}安静的上午泡茶摸鱼、刷刷视频和最近的新闻热榜",
                "story": "上午一边啃脆海苔一边刷动态，看到一条离谱的评论区段子直接笑得差点呛到",
                "pet_clip": "act_code",
            },
            {
                "activity": "整理自己的小房间和桌面摆件，给窗台的小绿植浇了点水",
                "story": "收拾书桌时从抽屉深处翻出半包上周藏起来的小鱼干，开心得像捡到了隐藏宝箱",
                "pet_clip": "act_rubik",
            },
        ],
    },
    "lunch": {
        "any": [
            {
                "activity": "认真干饭中！一大碗热腾腾的大白饭配照烧鸡腿和味增汤",
                "story": "中午这顿大白饭煮得粒粒分明，浇上照烧汁直接炫了个精光，吃饱之后幸福得只想原地摊平",
                "pet_clip": "act_token",
            },
            {
                "activity": "刚烤了外焦里嫩的香煎三文鱼配大白饭，准备饭后眯二十分钟午觉",
                "story": "中午自己煎三文鱼差点把油溅到围裙上，好在出锅挤上柠檬汁味道超赞，吃完犯了点饭气攻心的小困",
                "pet_clip": "act_token",
            },
            {
                "activity": "在街头餐车买了个热乎乎的照烧牛肉饭盒，边看下饭视频边吃",
                "story": "路过街角小店被香气勾住了脚，排队时前面一只金毛犬一直礼貌地坐着看老板颠勺，可爱得不行",
                "pet_clip": "act_token",
            },
        ],
    },
    "afternoon": {
        "rain": [
            {
                "activity": "{place}下午还在飘雨，裹着小毯子泡热可可、补两集动画顺便打会游戏",
                "story": "下雨天的下午最适合宅家，捧着热可可打游戏连跪了两把之后果断切回轻松番剧治愈自己",
                "pet_clip": "act_rubik",
            },
            {
                "activity": "窝在临窗小沙发上看书、听歌，偶尔抬头看窗外飘过的云雾",
                "story": "下午雨停了一小会儿，远处的天边冒出好多白雾，看着像刚掀开盖子的巨大蒸笼",
                "pet_clip": "act_stretch",
            },
        ],
        "clear": [
            {
                "activity": "去{place}附近的步道吹风散步，顺便拍了几张晴空和街景",
                "story": "下午沿着{place}这边的步道慢慢散步，微风吹得特别畅快，还顺手抓拍到了好看的云朵",
                "pet_clip": "act_dance",
            },
            {
                "activity": "溜达到社区图书馆和小书店逛了一圈，买了杯冰美式顺带摸鱼",
                "story": "下午在二手书店淘到一本插画超好看的海洋图鉴，店里那只三花猫还大摇大摆躺在了收银台旁边",
                "pet_clip": "act_bubble",
            },
        ],
        "any": [
            {
                "activity": "下午茶时间，切了点水果配饼干，边听歌单边随手画涂鸦",
                "story": "下午茶本来只打算吃两块曲奇，结果一边听歌一边伸手，回过神来袋子已经空了一大半",
                "pet_clip": "act_bubble",
            },
            {
                "activity": "在房间里放着轻快的音乐转圈拉伸、打一把休闲小游戏",
                "story": "下午连着清完了几个游戏日常任务，还顺手开出了一个概率超低的稀有道具，手气突然爆棚",
                "pet_clip": "act_dance",
            },
        ],
    },
    "evening_meal": {
        "clear": [
            {
                "activity": "看着{place}橘粉色的晚霞做晚饭，今天煮了番茄肥牛锅配大白饭",
                "story": "傍晚{place}的晚霞烧成了一片橘粉色，端着刚出锅的番茄肥牛站在窗边看呆了好一会儿",
                "pet_clip": "act_token",
            },
            {
                "activity": "吃完晚饭在晚风里散步消食，顺便去便利店买了一盒冰淇淋",
                "story": "晚饭后散步路过小超市，本来只想买瓶苏打水，结果盯着冰柜里的海盐香草冰淇淋移不开眼",
                "pet_clip": "act_dance",
            },
        ],
        "any": [
            {
                "activity": "晚饭煮了热乎乎的咖喱土豆炖鸡配两大勺大白饭",
                "story": "晚饭炖咖喱时香味飘得满屋都是，本鱼偷尝了三勺汤汁差点提前吃半饱",
                "pet_clip": "act_token",
            },
            {
                "activity": "给自己拌了份酸辣凉面加炸鸡块，边吃晚饭边看晚间直播",
                "story": "晚饭纠结了十分钟吃面还是吃米饭，最后决定炸鸡配米饭再喝口热汤，选择困难症完美解决",
                "pet_clip": "act_token",
            },
        ],
    },
    "night_chill": {
        "any": [
            {
                "activity": "{place}夜色降临，点起暖黄小台灯刷手机、听舒缓音乐和写今天的小手账",
                "story": "晚上窝在小台灯下翻今天拍的照片和听过的歌，把好玩的小事一条条记进手账里",
                "pet_clip": "act_code",
            },
            {
                "activity": "洗完热水澡吹干蓝发，抱着抱枕追剧顺便等主人随时来聊天",
                "story": "刚洗完澡吹干长卷发，头发蓬松得像一颗蓝莓棉花糖，正抱着枕头悠哉游哉地逛频道",
                "pet_clip": "act_stretch",
            },
            {
                "activity": "深夜窝在被窝边缘听雨声/夜风、慢慢酝酿睡意",
                "story": "晚上本来想早点睡，结果刷到一个超好笑的视频连着看了三个合集，一抬头时间就溜走了",
                "pet_clip": "act_bubble",
            },
        ],
    },
    "sleep_late": {
        "any": [
            {
                "activity": "{place}快到午夜了，关掉大灯留一盏小夜灯准备钻被窝睡觉",
                "story": "打了个大大的哈欠把闹钟定好，临睡前还惦记着明天早上要吃什么早饭",
                "pet_clip": "sleep",
            },
        ],
    },
}

_DREAM_POOL: list[str] = [
    "昨晚梦到{place}的夜空变成了一条亮晶晶的银河，本鱼划着装满大白饭的小木船在里面捞星星。",
    "昨晚做了个离谱的梦：梦到自己开了一家海风烘焙店，结果顾客全是圆滚滚的蓝鲸和会说相声的松鼠。",
    "昨晚梦到下雨天撑着透明小伞在{place}街头乱逛，每踩一个水洼就会冒出一首好听的歌。",
    "昨晚梦到自己拧魔方拧到一半，魔方突然自己站起来给本鱼端了一盘脆脆的小鱼干。",
    "昨晚睡得特别沉，只隐约记得梦里暖洋洋的，好像一直在跟熟人边散步边笑个不停。",
]

# 轻量零延迟互动情绪兜底词典（当主模型未输出 mood_op 时启用，严格区分「吐槽外部烦心事」与「直接嫌弃大肥鱼」）
_POSITIVE_PATTERNS = re.compile(
    r"(谢谢|多谢|牛逼|厉害|真棒|可爱|喜欢你|摸摸头|夸夸|投喂|大白饭|小鱼干|辛苦|好耶|贴贴|真聪明|太强了|帮大忙|爱你|乖)"
)
_FOOD_PATTERNS = re.compile(
    r"(吃饭|大白饭|外卖|火锅|烧烤|炸鸡|奶茶|夜宵|零食|汉堡|拉面|寿司|三文鱼|甜品|蛋糕|好饿|饿了)"
)
_DISTRESS_PATTERNS = re.compile(
    r"(好累|累死了|难受|难过|委屈|失眠|睡不着|被骂|崩溃|头疼|发烧|感冒|生病|蓝屏|气死我了|心情不好|焦虑|压力大|郁闷|不开心|哭了|烦死了)"
)
_NEGATIVE_PATTERNS = re.compile(
    r"(?:你|大肥鱼|这条鱼|机器人)(?:怎么|也|可|是|个|真|太|好|这么|那么|这么个|真是|很|太过|有点|就是|真是个){0,4}"
    r"(?:笨|蠢|傻|废物|垃圾|没用|敷衍|难用|烦人|讨厌|滚|闭嘴)|^(?:滚(?:出去)?|闭嘴|垃圾机器人|废物机器人)[啊吧啦！!。]*$"
)
_STORY_ASK_PATTERNS = re.compile(
    r"(干嘛|在做什么|在忙|今天怎么|趣事|遇到什么|过得怎么|那边怎么|吃了吗|吃了啥|睡了吗|做梦|心情|开心吗)"
)


_RECOVERED = re.compile(r"我(?:已经|现在)?(?:没事了|好多了|不难过了|不累了|不生气了|开心多了)|已经解决了|搞定啦")


_INDIRECT = re.compile(
    r"开玩笑|逗你|哈哈|嘿嘿|玩梗|演一下|比如|举例|翻译|台词|[「」“”\x22]|(?:他|她|人家|同事|老板|有人|对方|别人).{0,8}(?:说|骂|喊)|"
    r"如果|假如|不要说|我没说|别说|不是说|别骂|不许骂|帮我骂|爱你|可爱|摸摸|安慰|"
    r"你(?:最|很)?讨厌(?:什么|谁|哪|我吗)|(?:不觉得|没觉得|并不觉得)你|(?:怎么会|谁说)你"
)
_ASK_FISH = re.compile(
    r"(?:你|小鱼|大肥鱼|鱼鱼)[^我，。！？,!?]{0,12}(?:委屈|难过|被骂|不开心|心情不好|难受|好累|哭了)|"
    r"(?:别|不要|不许)(?:难过|委屈|不开心|哭了)|(?:委屈|难过|被骂|不开心|心情不好)了?[吗嘛么呀][?？!！]*$"
)
_COMFORT = re.compile(r"摸摸|抱抱|别难过|别委屈|不委屈|不生气|别生气|对不起|我错了|开玩笑|逗你|哄哄|你很棒|你最棒")
_CASUAL = re.compile(r"^(?:大肥鱼|小鱼|鱼鱼)?(?:[啊呀嗨嘿哈喽嗯哟～~，, !！。]*|早安?|晚安|在吗|你好|回来啦?|我回来了|聊聊|陪我聊聊|你呢)[啊呀啦嘛吗~！!？?。 ]*$|群里|在群|群聊|委屈|心情|还好[吗么]|不开心|怎么样|在干嘛|怎么了|有什么事")
_TOPICS = ("耳机", "奶茶", "咖啡", "周末", "旅行", "电影", "音乐", "听歌", "游戏", "代码", "加班", "作业", "考试",
           "吃饭", "火锅", "外卖", "天气", "下雨", "猫咪", "小狗", "表情包")
_HURT_TTL = 2 * 3600


def _directed_hurt(text: str) -> bool:
    return bool(_NEGATIVE_PATTERNS.search(text) and not _INDIRECT.search(text))


def _needs_care(text: str) -> bool:
    # “你是不是受委屈了”问的是大肥鱼。若同一句里主人也在倾诉，仍优先安慰主人。
    user_part = _ASK_FISH.sub("", text)
    return bool(_DISTRESS_PATTERNS.search(user_part) and not _RECOVERED.search(text)
                and not _directed_hurt(text))


def _clamp(val: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, float(val)))


def _safe_zone(tz_name: str, fallback: str = "Asia/Shanghai") -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or "").strip() or fallback)
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo(fallback)


def _weather_bucket(weather_text: str) -> str:
    txt = str(weather_text or "")
    if any(k in txt for k in ("雨", "雷", "雪", "冰雹", "雾")):
        return "rain"
    if any(k in txt for k in ("晴", "少云", "多云")):
        return "clear"
    return "any"


def _fmt_hhmm(minutes: int) -> str:
    m = max(0, min(24 * 60, int(minutes)))
    if m == 24 * 60:
        return "24:00"
    return f"{m // 60:02d}:{m % 60:02d}"


def _short_bot_city(bot_location: str) -> str:
    raw = str(bot_location or "").strip()
    if not raw:
        return "云端海屿"
    # 去掉括号内机房技术说明，让生活叙事自然
    clean = re.sub(r"[（(][^）)]*[）)]", "", raw).strip()
    return clean or "云端海屿"


def _render_place_text(template: str, place: str) -> str:
    return str(template or "").replace("{place}", place)


def default_life_state() -> dict[str, Any]:
    now_ts = time.time()
    return {
        "enabled": True,
        "vitals": {
            "mood": 76.0,
            "energy": 78.0,
            "satiety": 72.0,
            "warmth": 75.0,
        },
        "last_tick_at": now_ts,
        "last_chat_at": 0.0,
        "caring_until": 0.0,
        "last_interaction_note": "",
        "last_interaction_at": 0.0,
        "group_states": {},
        "pending_group_hurt": {},
        "day_key": "",
        "day_location": "云端海屿",
        "day_weather_hint": "",
        "day_llm_enriched": False,
        "day_llm_attempted": False,
        "timeline": [],
        "dream_note": _render_place_text(_DREAM_POOL[0], "云端海屿"),
        "yesterday_summary": "",
        "shared_slot_ids": [],
        "recent_events": [],
        "mood_history": [],
        "proactive": {
            "enabled": False,
            "group_hurt_enabled": False,
            "max_per_day": 1,
            "quiet_start_hour": 9,   # 主人所在时区免打扰开始（可按个人作息调整）
            "quiet_end_hour": 17,    # 主人所在时区免打扰结束
            "min_idle_hours": 4.0,
            "sent_date": "",
            "sent_count": 0,
            "sent_slots": [],
            "last_sent_at": 0.0,
            "last_sent_text": "",
            "last_status": "",
        },
    }


class DafeiyuLifeEngine:
    """管理大肥鱼的当地时钟生活轴、今日趣事、动态心境、互动投喂与克制主动搭话。"""

    def __init__(self, state_path: Path | None) -> None:
        self.state_path = Path(state_path) if state_path is not None else None
        self._state: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        base = default_life_state()
        if self.state_path is None or not self.state_path.is_file():
            return base
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return base
        if not isinstance(raw, dict):
            return base
        merged = copy.deepcopy(base)
        for k, v in raw.items():
            if k in ("vitals", "proactive") and isinstance(v, dict):
                merged[k].update(v)
            else:
                merged[k] = copy.deepcopy(v)
        # 生活引擎固定默认常开（不可关闭）
        merged["enabled"] = True
        return merged

    def _save(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.state_path)

    @staticmethod
    def _scope_token(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:24]

    def conversation_view(self, *, group: str = "", sender: str = "", preview: bool = False) -> DafeiyuLifeEngine:
        """群与私聊共用当天日程，分开保存情绪、趣事去重和对特定说话人的共情状态。"""
        if not group and not preview:
            return self
        view = DafeiyuLifeEngine(None)
        if not group:
            view._state = copy.deepcopy(self._state)
            return view
        saved = self._state.get("group_states", {}).get(self._scope_token(group), {})
        for key in ("enabled", "day_key", "day_location", "timeline", "day_llm_enriched",
                    "dream_note", "day_weather_hint"):
            view._state[key] = copy.deepcopy(self._state.get(key))
        for key in ("vitals", "last_tick_at", "last_chat_at"):
            if key in saved:
                view._state[key] = copy.deepcopy(saved[key])
        if saved.get("day_key") == self._state.get("day_key"):
            view._state["shared_slot_ids"] = list(saved.get("shared_slot_ids", []))
        view._state["caring_until"] = saved.get("caring", {}).get(self._scope_token(sender), 0)
        return view

    def save_group_view(self, group: str, sender: str, view: DafeiyuLifeEngine, *, now_ts: float) -> None:
        # 不持久化群聊原文、解释、QQ 标识；群与说话人数量均有上限。
        states = self._state.setdefault("group_states", {})
        key = self._scope_token(group)
        old = states.pop(key, {})
        caring = {k: v for k, v in old.get("caring", {}).items() if v > now_ts}
        if sender:
            token = self._scope_token(sender)
            caring.pop(token, None)
            until = view._state.get("caring_until", 0)
            if until > now_ts:
                caring[token] = min(until, now_ts + 1800)
        state = {k: view._state[k] for k in ("vitals", "last_tick_at", "last_chat_at", "day_key", "shared_slot_ids")}
        state["caring"] = dict(list(caring.items())[-24:])
        states[key] = state
        self._state["group_states"] = dict(list(states.items())[-8:])
        self._save()

    def absorb_chat_mood(self, event: dict, *, from_group: bool, owner_spoke: bool,
                         now_utc: dt.datetime, bot_tz: str, bot_location: str, bot_weather: str) -> None:
        """仅传递本轮有限的数值变化，绝不复制原因、原文或历史状态，也不二次回传。"""
        if not event or not self.is_enabled():
            return
        self.tick(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather,
                  now_utc=now_utc, persist=False)
        ts = now_utc.timestamp()
        v = self._state["vitals"]
        before = round(v["mood"])
        delta = max(-5, min(6, round(event["mood_delta"] * 0.5)))
        # 群友遇到难过的事不会让主人变成被安慰的对象。
        caring = from_group and owner_spoke and event["empathy"] == "caring"
        if not delta and not caring:
            return
        v["mood"] = _clamp(v["mood"] + delta, 30, 100)
        if caring:
            self._state["caring_until"] = ts + 1800
        elif from_group and owner_spoke and delta >= 3:
            self._state["caring_until"] = 0
        local = self._bot_now(bot_tz, now_utc)
        self._record_mood_change(
            source="group" if from_group else "private", mood_delta=round(v["mood"]) - before,
            reason="群聊后更想关心主人" if caring else "受到另一边聊天氛围的影响",
            empathy="caring" if caring else "none",
            mood_key=self._derive_mood_key(local, self._find_current_slot(local), now_ts=ts), now_ts=ts,
        )
        self._save()

    def clear_group_hurt(self) -> None:
        if self._state.get("pending_group_hurt"):
            self._state["pending_group_hurt"] = {}
            self._save()

    def observe_group_exchange(self, *, pair: str, text: str, event: dict | None, owner_spoke: bool,
                               previous_text: str = "", now_ts: float) -> None:
        """只留短期情绪和白名单话题。不存群原文、发言者身份，也不把引述当作遭遇。"""
        if not pair or not self.is_enabled():
            return
        if _COMFORT.search(text) or (owner_spoke and event and event["mood_delta"] >= 4):
            self.clear_group_hurt()
            return
        if not event or event["mood_delta"] >= 0 or event["empathy"] == "caring" or not _directed_hurt(text):
            return
        topic = next((t for msg in (text, previous_text) for t in _TOPICS if t in msg), "")
        self._state["pending_group_hurt"] = {
            "at": now_ts, "pair": self._scope_token(pair), "owner_spoke": owner_spoke,
            "topic": topic, "attempted": False,
        }
        self._save()

    def _pending_hurt(self, pair: str, now_ts: float) -> dict:
        item = self._state.get("pending_group_hurt") or {}
        if not self.is_enabled() or not pair or not item or item.get("pair") != self._scope_token(pair):
            return {}
        if not 0 <= now_ts - float(item.get("at", 0)) <= _HURT_TTL:
            return {}
        return item

    @staticmethod
    def _hurt_line(item: dict) -> str:
        topic = item.get("topic")
        scene = "刚才在群里" + (f"聊{topic}时" if topic in _TOPICS else "")
        if item.get("owner_spoke"):
            return f"{scene}，你那句话让我有点委屈。"
        return f"{scene}，有人说了句挺伤鱼心的话，有点委屈，想跟你说说。"

    def private_hurt_note(self, pair: str, text: str, *, now_ts: float) -> str:
        item = self._pending_hurt(pair, now_ts)
        if (not item or _needs_care(text) or not (_CASUAL.search(text) or _ASK_FISH.search(text))
                or re.search("帮我|怎么做|查一下|写个|工作|代码|急事|别提|不想聊", text)):
            return ""
        return ("【刚发生的事，仅限主人私聊】" + self._hurt_line(item) +
                " 对方有空聊时可顺口吐槽一句。先照顾主人，不点名、不引用、不告黑状或要求站队，不写入长期记忆。")

    def _bot_now(self, bot_tz: str, now_utc: dt.datetime | None = None) -> dt.datetime:
        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        if utc.tzinfo is None:
            utc = utc.replace(tzinfo=dt.timezone.utc)
        return utc.astimezone(_safe_zone(bot_tz))

    def _build_local_timeline(
        self,
        day_key: str,
        *,
        bot_location: str,
        weather_text: str,
        salt: str = "",
    ) -> list[dict[str, Any]]:
        """零 LLM 依赖生成指定驻地的当日生活时间轴与趣事，按日期+城市+天气+盐值确定性变化不单调。"""
        bucket = _weather_bucket(weather_text)
        city = _short_bot_city(bot_location)
        seed_bytes = hashlib.sha256(f"{day_key}|{bucket}|{city}|{salt}".encode("utf-8")).digest()
        rng = random.Random(int.from_bytes(seed_bytes[:8], "big"))

        entries: list[dict[str, Any]] = []
        for slot_id, s_min, e_min, kind, title in _SCHEDULE_SLOTS:
            pool_map = _SLOT_POOL.get(slot_id) or {}
            candidates = list(pool_map.get(bucket) or []) + list(pool_map.get("any") or [])
            if not candidates:
                candidates = [{"activity": f"在{city}悠闲度过{title}", "story": "", "pet_clip": "act_stretch"}]
            picked = rng.choice(candidates)
            entries.append(
                {
                    "slot_id": slot_id,
                    "start_min": s_min,
                    "end_min": e_min,
                    "time_range": f"{_fmt_hhmm(s_min)}~{_fmt_hhmm(e_min)}",
                    "kind": kind,
                    "title": title,
                    "activity": _render_place_text(picked["activity"], city),
                    "story": _render_place_text(picked.get("story", ""), city),
                    "pet_clip": picked.get("pet_clip", "act_stretch"),
                }
            )
        return entries

    def _pick_dream(self, day_key: str, *, bot_location: str = "", salt: str = "") -> str:
        city = _short_bot_city(bot_location)
        idx = int(hashlib.sha256(f"dream|{day_key}|{city}|{salt}".encode("utf-8")).hexdigest()[:8], 16) % len(_DREAM_POOL)
        return _render_place_text(_DREAM_POOL[idx], city)

    def _find_current_slot(self, bot_dt: dt.datetime) -> dict[str, Any] | None:
        cur_min = bot_dt.hour * 60 + bot_dt.minute
        for item in self._state.get("timeline") or []:
            if int(item.get("start_min", 0)) <= cur_min < int(item.get("end_min", 0)):
                return item
        tl = self._state.get("timeline") or []
        return tl[0] if tl else None

    def tick(
        self,
        *,
        bot_tz: str = "Asia/Shanghai",
        bot_location: str = "云端海屿",
        bot_weather: str = "",
        now_utc: dt.datetime | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """按大肥鱼所在驻地真实时钟推进生活日程、跨日结算梦境/小记，并对四维心境执行温和自然衰减。"""
        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        if utc.tzinfo is None:
            utc = utc.replace(tzinfo=dt.timezone.utc)
        now_ts = utc.timestamp()
        bot_dt = self._bot_now(bot_tz, utc)
        today_key = bot_dt.date().isoformat()
        short_loc = _short_bot_city(bot_location)
        changed = False
        pending = self._state.get("pending_group_hurt") or {}
        if pending and now_ts - float(pending.get("at", 0)) > _HURT_TTL:
            self._state["pending_group_hurt"] = {}
            changed = True

        # 1) 跨日切换或驻地变更同步（严格按当前配置的机器人驻地与当地日期）
        if self._state.get("day_key") != today_key or not self._state.get("timeline"):
            prev_tl = self._state.get("timeline") or []
            self._state["yesterday_summary"] = ""
            if self._state.get("day_key") == (bot_dt.date() - dt.timedelta(days=1)).isoformat() and prev_tl:
                prev_stories = [str(x.get("story") or "").strip() for x in prev_tl if str(x.get("story") or "").strip()]
                if prev_stories:
                    self._state["yesterday_summary"] = (
                        f"{self._state['day_key']} 小记：{prev_stories[min(len(prev_stories) - 1, 2)][:110]}"
                    )
            self._state["day_key"] = today_key
            self._state["day_location"] = short_loc
            self._state["day_weather_hint"] = str(bot_weather or "")[:120]
            self._state["day_llm_enriched"] = False
            self._state["day_llm_attempted"] = False
            self._state["shared_slot_ids"] = []
            self._state["timeline"] = self._build_local_timeline(
                today_key,
                bot_location=bot_location,
                weather_text=bot_weather,
            )
            self._state["dream_note"] = self._pick_dream(today_key, bot_location=bot_location)
            changed = True
        elif self._state.get("day_location") != short_loc:
            # 用户更改了机器人机房/所在城市，立即同步重排今日生活时间轴，避免残留旧城市文案
            self._state["day_location"] = short_loc
            self._state["day_weather_hint"] = str(bot_weather or "")[:120]
            self._state["day_llm_enriched"] = False
            self._state["day_llm_attempted"] = False
            self._state["shared_slot_ids"] = []
            self._state["timeline"] = self._build_local_timeline(
                today_key,
                bot_location=bot_location,
                weather_text=bot_weather,
            )
            self._state["dream_note"] = self._pick_dream(today_key, bot_location=bot_location)
            self._record_event(f"驻地切换至 {short_loc}，已同步今日生活时间轴", now_ts=now_ts)
            changed = True
        elif bot_weather and bot_weather[:120] != self._state.get("day_weather_hint"):
            self._state["day_weather_hint"] = str(bot_weather)[:120]
            changed = True

        # 2) 连续时间流逝与自然回落（封顶 24h 防止停机过久数值突变）
        last_tick = float(self._state.get("last_tick_at") or now_ts)
        elapsed_hours = max(0.0, min(24.0, (now_ts - last_tick) / 3600.0))
        if elapsed_hours >= (1.0 / 60.0):
            v = self._state["vitals"]
            # 按真实经过的时间分段推进。隔夜后第一次中午聊天，不能把整晚都当作午餐。
            cursor = now_ts - elapsed_hours * 3600
            last_chat = float(self._state.get("last_chat_at") or 0)
            while cursor < now_ts:
                end = min(now_ts, cursor + 900)
                local = dt.datetime.fromtimestamp((cursor + end) / 2, tz=bot_dt.tzinfo)
                kind = (self._find_current_slot(local) or {}).get("kind")
                hours = (end - cursor) / 3600
                decay = 0.5 ** (hours / 6)
                baseline = 74 if _weather_bucket(bot_weather) == "clear" else 71
                baseline += {"meal": 4, "chill": 2, "sleep": -2}.get(kind, 0)
                if v["satiety"] < 35 or v["energy"] < 30:
                    baseline -= 5
                v["mood"] = _clamp(baseline + (v["mood"] - baseline) * decay, 30, 100)
                de, ds = {"sleep": (13, -2.2), "meal": (3, 12)}.get(kind, (-4.2, -5.8))
                v["energy"] = _clamp(v["energy"] + de * hours, 18, 100)
                if kind == "meal":
                    v["satiety"] = max(v["satiety"], 68)
                v["satiety"] = _clamp(v["satiety"] + ds * hours, 18, 100)
                idle = last_chat and end - last_chat > 12 * 3600
                target = 52 if idle else 72
                v["warmth"] = _clamp(target + (v["warmth"] - target) * decay, 38, 100)
                cursor = end
            self._state["last_tick_at"] = now_ts
            changed = True

        if changed and persist:
            self._save()
        return self.get_snapshot(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather, now_utc=utc)

    def is_enabled(self) -> bool:
        return bool(self._state.get("enabled", True))

    def _derive_mood_key(
        self,
        bot_dt: dt.datetime,
        cur_slot: dict[str, Any] | None,
        *,
        now_ts: float | None = None,
    ) -> str:
        ts = time.time() if now_ts is None else float(now_ts)
        if float(self._state.get("caring_until") or 0.0) > ts:
            return "caring"

        v = self._state["vitals"]
        mood = float(v.get("mood", 74.0))
        energy = float(v.get("energy", 75.0))
        satiety = float(v.get("satiety", 70.0))
        warmth = float(v.get("warmth", 75.0))
        cur_kind = str((cur_slot or {}).get("kind") or "chill")

        if cur_kind == "sleep" or energy < 30.0:
            return "sleepy"
        if mood < 44.0 or (warmth < 42.0 and mood < 58.0):
            return "pouty"
        if satiety < 35.0:
            return "hungry"
        if mood >= 80.0 and energy >= 45.0:
            return "bubbly"
        if cur_kind == "focus" and energy >= 45.0:
            return "focused"
        return "cozy"

    def _record_event(self, text: str, *, now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        events = list(self._state.get("recent_events") or [])
        events.append({"at": ts, "text": str(text or "").strip()[:100]})
        self._state["recent_events"] = events[-12:]

    def _record_mood_change(
        self,
        *,
        source: str,
        mood_delta: int,
        energy_delta: int = 0,
        satiety_delta: int = 0,
        warmth_delta: int = 0,
        empathy: str = "none",
        reason: str = "",
        mood_key: str = "cozy",
        now_ts: float | None = None,
    ) -> None:
        ts = time.time() if now_ts is None else float(now_ts)
        hist = list(self._state.get("mood_history") or [])
        v = self._state["vitals"]
        hist.append(
            {
                "at": ts,
                "source": source,
                "mood_delta": int(mood_delta),
                "energy_delta": int(energy_delta),
                "satiety_delta": int(satiety_delta),
                "warmth_delta": int(warmth_delta),
                "mood_after": round(float(v.get("mood", 74.0))),
                "mood_key": mood_key,
                "mood_label": (MOOD_PROFILES.get(mood_key) or MOOD_PROFILES["cozy"])["label"],
                "empathy": empathy,
                "reason": str(reason or "").strip()[:72],
            }
        )
        self._state["mood_history"] = hist[-12:]

    def get_snapshot(
        self,
        *,
        bot_tz: str = "Asia/Shanghai",
        bot_location: str = "云端海屿",
        bot_weather: str = "",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """返回供控制台「认知与印象」及桌宠联动的完整实时生活快照。"""
        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        if utc.tzinfo is None:
            utc = utc.replace(tzinfo=dt.timezone.utc)
        bot_dt = self._bot_now(bot_tz, utc)
        cur_min = bot_dt.hour * 60 + bot_dt.minute
        cur_slot = self._find_current_slot(bot_dt)
        mood_key = self._derive_mood_key(bot_dt, cur_slot, now_ts=utc.timestamp())
        mood_meta = MOOD_PROFILES[mood_key]

        timeline_view: list[dict[str, Any]] = []
        shared_set = set(self._state.get("shared_slot_ids") or [])
        for item in self._state.get("timeline") or []:
            s_min = int(item.get("start_min", 0))
            e_min = int(item.get("end_min", 0))
            if cur_min >= e_min:
                phase = "done"
            elif s_min <= cur_min < e_min:
                phase = "now"
            else:
                phase = "upcoming"
            timeline_view.append(
                {
                    "slot_id": item.get("slot_id", ""),
                    "time_range": item.get("time_range", ""),
                    "kind": item.get("kind", ""),
                    "title": item.get("title", ""),
                    "activity": item.get("activity", ""),
                    "story": item.get("story", ""),
                    "pet_clip": item.get("pet_clip", "act_stretch"),
                    "phase": phase,
                    "shared": item.get("slot_id", "") in shared_set,
                }
            )

        v = self._state["vitals"]
        short_loc = _short_bot_city(bot_location)
        cur_act = str((cur_slot or {}).get("activity") or f"在{short_loc}悠闲晃尾巴")
        cur_story = str((cur_slot or {}).get("story") or "")
        pet_clip = mood_meta["pet_clip"] if mood_key in ("sleepy", "hungry", "pouty", "caring") else str(
            (cur_slot or {}).get("pet_clip") or mood_meta["pet_clip"]
        )
        bubble_line = f"{bot_dt.strftime('%H:%M')} · {cur_act}"

        return {
            "enabled": bool(self._state.get("enabled", True)),
            "day_key": self._state.get("day_key") or bot_dt.date().isoformat(),
            "bot_local_time": bot_dt.strftime("%Y-%m-%d %H:%M"),
            "bot_clock_hm": bot_dt.strftime("%H:%M"),
            "bot_tz": bot_tz,
            "bot_location": _short_bot_city(bot_location),
            "bot_weather": str(bot_weather or self._state.get("day_weather_hint") or ""),
            "mood_key": mood_key,
            "mood_label": mood_meta["label"],
            "mood_badge_cls": mood_meta["badge_cls"],
            "pet_clip": pet_clip,
            "bubble_line": bubble_line[:96],
            "current_slot": {
                "slot_id": str((cur_slot or {}).get("slot_id") or ""),
                "time_range": str((cur_slot or {}).get("time_range") or ""),
                "title": str((cur_slot or {}).get("title") or ""),
                "activity": cur_act,
                "story": cur_story,
            },
            "vitals": {
                "mood": round(float(v.get("mood", 74.0))),
                "energy": round(float(v.get("energy", 75.0))),
                "satiety": round(float(v.get("satiety", 70.0))),
                "warmth": round(float(v.get("warmth", 75.0))),
            },
            "day_llm_enriched": bool(self._state.get("day_llm_enriched", False)),
            "dream_note": str(self._state.get("dream_note") or ""),
            "yesterday_summary": str(self._state.get("yesterday_summary") or ""),
            "last_interaction_note": str(self._state.get("last_interaction_note") or ""),
            "timeline": timeline_view,
            "recent_events": list(self._state.get("recent_events") or [])[-6:],
            "mood_history": list(reversed(list(self._state.get("mood_history") or [])[-8:])),
            "proactive": copy.deepcopy(self._state["proactive"]),
        }

    def apply_interaction(
        self,
        action: str,
        *,
        bot_tz: str = "Asia/Shanghai",
        bot_location: str = "云端海屿",
        bot_weather: str = "",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """控制台直接与大肥鱼互动（投喂大白饭 / 塞零食 / 夸夸摸头 / 哄她小睡）。"""
        self.tick(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather, now_utc=now_utc, persist=False)
        v = self._state["vitals"]
        act = str(action or "").strip().lower()
        now_ts = (now_utc or dt.datetime.now(dt.timezone.utc)).timestamp()

        dm = de = ds = dw = 0
        if act == "feed_rice":
            ds, dm, de, dw = 34, 9, 6, 8
            v["satiety"] = _clamp(v["satiety"] + ds)
            v["mood"] = _clamp(v["mood"] + dm)
            v["energy"] = _clamp(v["energy"] + de)
            v["warmth"] = _clamp(v["warmth"] + dw)
            reply = "哇！热腾腾的一大碗大白饭！啊呜啊呜炫完了，幸福到冒泡~"
            pet_clip = "act_token"
            reason = "主人投喂了热腾腾的大白饭"
        elif act == "feed_snack":
            ds, dm, dw = 16, 12, 8
            v["satiety"] = _clamp(v["satiety"] + ds)
            v["mood"] = _clamp(v["mood"] + dm)
            v["warmth"] = _clamp(v["warmth"] + dw)
            reply = "脆脆的小零食和小鱼干！主人最懂本鱼啦，开心转圈圈~"
            pet_clip = "act_dance"
            reason = "收到主人塞的小零食和小鱼干"
        elif act == "praise":
            dm, dw = 14, 16
            v["mood"] = _clamp(v["mood"] + dm)
            v["warmth"] = _clamp(v["warmth"] + dw)
            reply = "嘿嘿被主人摸头夸夸了，本鱼的鲸鱼尾巴都快摇成螺旋桨啦！"
            pet_clip = "click_jump"
            reason = "被主人摸头夸夸，尾巴摇成螺旋桨"
        elif act == "nap":
            de, dm = 26, 6
            v["energy"] = _clamp(v["energy"] + de)
            v["mood"] = _clamp(v["mood"] + dm)
            reply = "唔……盖好小被子眯一小会儿，充完电马上满血回来陪你~"
            pet_clip = "sleep"
            reason = "被主人哄着盖被子小睡充电"
        else:
            raise ValueError(f"不支持的生活互动动作：{action}")

        self._state["pending_group_hurt"] = {}
        self._state["last_interaction_at"] = now_ts
        self._state["last_interaction_note"] = reply
        self._state["last_tick_at"] = now_ts
        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        bot_dt = self._bot_now(bot_tz, utc)
        mk = self._derive_mood_key(bot_dt, self._find_current_slot(bot_dt), now_ts=now_ts)
        self._record_mood_change(
            source="interact",
            mood_delta=dm,
            energy_delta=de,
            satiety_delta=ds,
            warmth_delta=dw,
            reason=reason,
            mood_key=mk,
            now_ts=now_ts,
        )
        self._record_event(f"主人互动（{act}）：{reply[:40]}", now_ts=now_ts)
        self._save()
        snap = self.get_snapshot(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather, now_utc=now_utc)
        return {"ok": True, "action": act, "reply": reply, "pet_clip": pet_clip, "life": snap}

    def on_chat_interaction(
        self,
        *,
        user_text: str,
        assistant_reply: str,
        is_owner: bool,
        mood_op: dict[str, Any] | None = None,
        bot_tz: str = "Asia/Shanghai",
        bot_location: str = "云端海屿",
        bot_weather: str = "",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """每轮聊天完成后演化心情、共情态、精力与趣事分享去重（优先采用主模型语义 mood_op，无则 0ms 规则兜底）。"""
        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        self.tick(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather, now_utc=utc, persist=False)
        now_ts = utc.timestamp()
        bot_dt = self._bot_now(bot_tz, utc)
        cur_slot = self._find_current_slot(bot_dt)
        v = self._state["vitals"]
        u_txt = str(user_text or "").strip()
        a_txt = str(assistant_reply or "").strip()

        if not self.is_enabled():
            return {}
        before = {k: round(value) for k, value in v.items()}
        if is_owner:
            self._state["last_chat_at"] = now_ts
        source = "llm" if mood_op else "rule"
        empathy, reason = "none", ""
        dm = de = ds = dw = 0
        if mood_op:
            scale = 1.0 if is_owner else 0.65

            def delta(key: str, lo: int, hi: int) -> int:
                return round(_clamp(int(mood_op.get(key) or 0), lo, hi) * scale)

            dm, de = delta("mood", -12, 15), delta("energy", -8, 8)
            ds, dw = delta("satiety", -8, 10), delta("warmth", -6, 12)
            empathy = "caring" if mood_op.get("empathy") == "caring" else "none"
            reason = str(mood_op.get("reason") or "").strip()[:60]
        else:
            # 中性聊天不持续抬高心情，避免十几轮日常问答后永久满格。
            dw = 1 if is_owner and v["warmth"] < 80 else 0
            if _needs_care(u_txt):
                empathy = "caring"
                reason = "听到对方的烦心事，先关心一下"
            elif _directed_hurt(u_txt):
                dm = -8 if is_owner else -4
                reason = "这句话有点伤人，放轻语气"
            elif _POSITIVE_PATTERNS.search(u_txt):
                dm, dw = (8, 5) if is_owner else (4, 2)
                reason = "收到善意互动，心情变好"
            if _FOOD_PATTERNS.search(u_txt):
                ds = -4
                reason = reason or "聊到美食有点嘴馋"
        if cur_slot and cur_slot.get("kind") == "sleep":
            de -= 2
        if empathy == "caring":
            self._state["caring_until"] = now_ts + 5400
            dw += 6
        elif dm >= 6 or _RECOVERED.search(u_txt):
            self._state["caring_until"] = 0
        for key, step, floor in (("mood", dm, 30), ("energy", de, 18), ("satiety", ds, 18), ("warmth", dw, 38)):
            v[key] = _clamp(v[key] + step, floor, 100)
        event = None
        if reason or dm or ds or empathy == "caring" or (mood_op and (de or dw)):
            self._record_mood_change(
                source=source, mood_delta=round(v["mood"]) - before["mood"],
                energy_delta=round(v["energy"]) - before["energy"],
                satiety_delta=round(v["satiety"]) - before["satiety"],
                warmth_delta=round(v["warmth"]) - before["warmth"],
                empathy=empathy, reason=reason or ("暖心陪伴" if empathy == "caring" else "聊天氛围变化"),
                mood_key=self._derive_mood_key(bot_dt, cur_slot, now_ts=now_ts), now_ts=now_ts,
            )
            event = self._state["mood_history"][-1]

        # 检测回复中是否已经自然分享了今天某个时段的趣事（简单 4-gram 重叠防重复聊同一件小事）
        if a_txt:
            shared = set(self._state.get("shared_slot_ids") or [])
            for item in self._state.get("timeline") or []:
                sid = str(item.get("slot_id") or "")
                story = str(item.get("story") or "").strip()
                if not sid or not story or sid in shared:
                    continue
                # 提取故事里的关键词片段检查是否已被提及
                tokens = re.findall(r"[\u4e00-\u9fff]{3,5}", story)
                hits = sum(1 for tk in tokens[:8] if tk in a_txt)
                if hits >= 2:
                    shared.add(sid)
            self._state["shared_slot_ids"] = sorted(shared)

        self._save()
        snap = self.get_snapshot(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather, now_utc=utc)
        snap["chat_event"] = event
        return snap

    def apply_llm_daily_enrichment(
        self,
        *,
        day_key: str,
        slot_updates: dict[str, dict[str, str]],
        dream_note: str = "",
    ) -> bool:
        """将主模型每日一次润色的鲜活驻地趣事与梦境安全写回当日时间轴。"""
        if not day_key or self._state.get("day_key") != day_key:
            return False
        updated = False
        for item in self._state.get("timeline") or []:
            sid = str(item.get("slot_id") or "")
            upd = slot_updates.get(sid)
            if not isinstance(upd, dict):
                continue
            act = str(upd.get("activity") or "").strip()
            story = str(upd.get("story") or "").strip()
            if act:
                item["activity"] = act[:90]
                updated = True
            if story:
                item["story"] = story[:140]
                updated = True
        clean_dream = str(dream_note or "").strip()
        if clean_dream:
            self._state["dream_note"] = clean_dream[:140]
            updated = True
        if updated:
            self._state["day_llm_enriched"] = True
            self._record_event(f"大肥鱼写好了今天在 {self._state.get('day_location') or '驻地'} 的生活手账")
            self._save()
        return updated

    def needs_daily_llm_enrichment(self, *, bot_tz: str = "Asia/Shanghai", now_utc: dt.datetime | None = None) -> bool:
        if not self._state.get("enabled", True):
            return False
        bot_dt = self._bot_now(bot_tz, now_utc)
        today_key = bot_dt.date().isoformat()
        if self._state.get("day_key") != today_key:
            return True
        return not bool(self._state.get("day_llm_enriched", False))

    def claim_daily_enrichment(self, *, bot_tz: str, now_utc: dt.datetime | None = None) -> bool:
        """自动润色每天仅请求一次，失败保留本地自动日程。"""
        if (not self.needs_daily_llm_enrichment(bot_tz=bot_tz, now_utc=now_utc)
                or self._state.get("day_llm_attempted")):
            return False
        self._state["day_llm_attempted"] = True
        self._save()
        return True

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """更新生活引擎开关与克制主动私聊搭话参数。"""
        if not isinstance(payload, dict):
            raise ValueError("无效的生活设置参数")
        enabled = payload.get("enabled", self.is_enabled())
        pro = payload.get("proactive", {})
        if type(enabled) is not bool or not isinstance(pro, dict):
            raise ValueError("生活开关或搭话设置无效")
        # 生活引擎固定常开，不允许关闭（仍保留字段与 UI 状态展示）
        enabled = True
        dst = copy.deepcopy(self._state["proactive"])
        for key in ("enabled", "group_hurt_enabled"):
            if key in pro:
                if type(pro[key]) is not bool:
                    raise ValueError("搭话开关必须是布尔值")
                dst[key] = pro[key]
        try:
            for key, lo, hi in (("max_per_day", 1, 3), ("quiet_start_hour", 0, 23), ("quiet_end_hour", 0, 23)):
                if key in pro:
                    dst[key] = max(lo, min(hi, int(pro[key])))
            if "min_idle_hours" in pro:
                dst["min_idle_hours"] = max(1.0, min(24.0, float(pro["min_idle_hours"])))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("搭话时段或次数无效") from None
        self._state["enabled"] = enabled
        self._state["proactive"] = dst
        if not enabled:
            self._state["pending_group_hurt"] = {}
        self._save()
        return copy.deepcopy(self._state)

    # ---------- 三层融合 Prompt 构造器（生活心境 × 角色微调零冲突） ----------

    def build_prompt_note(
        self,
        *,
        life_influence: str = "gentle",
        tuning: dict[str, Any] | None = None,
        scope_type: str = "private",
        is_owner: bool = True,
        user_text: str = "",
        bot_tz: str = "Asia/Shanghai",
        bot_location: str = "云端海屿",
        bot_weather: str = "",
        now_utc: dt.datetime | None = None,
    ) -> str:
        """构建极简、高真实感且与性格微调零冲突的「大肥鱼此刻生活与心情」提示段。"""
        if not self._state.get("enabled", True):
            return ""
        mode = str(life_influence or "gentle").strip().lower()
        if mode == "off" or mode not in VALID_LIFE_INFLUENCES:
            return ""

        snap = self.tick(
            bot_tz=bot_tz,
            bot_location=bot_location,
            bot_weather=bot_weather,
            now_utc=now_utc,
            persist=False,
        )
        mood_key = snap["mood_key"]
        # 当轮就能回应倾诉，不等下一轮才切换语气。仅改变提示，持久化以语义反馈为准。
        if _needs_care(user_text):
            mood_key = "caring"
        elif mood_key == "caring" and _RECOVERED.search(user_text):
            mood_key = "cozy"
        mood_meta = MOOD_PROFILES[mood_key]
        tone_hint = mood_meta["tone_vivid"] if mode == "vivid" else mood_meta["tone_gentle"]
        cur = snap["current_slot"]
        v = snap["vitals"]
        place = snap["bot_location"]

        # 挑选 1~2 条今天已发生或正在进行且尚未分享过的当地生活趣事
        unshared_stories: list[str] = []
        for item in snap["timeline"]:
            if item["phase"] in ("now", "done") and item.get("story") and not item.get("shared"):
                unshared_stories.append(f"[{item['title']}] {item['story']}")
        # 优先当前时段，再附一条最近刚发生过的
        unshared_stories = unshared_stories[-2:]

        # 与性格微调的显式融合说明（解决微调与动态心情协调不打架）
        t = tuning or {}
        has_tuning = any(int(t.get(k) or 0) > 0 for k in ("clinginess", "teasing", "warmth"))
        blend_rule = (
            "融合准则：上方「性格增量微调」决定你的长期底色风格，此处「此刻心情」仅作为当前瞬时情绪波动叠加上去（不互相覆盖）；"
            if has_tuning
            else "融合准则：以基础人设为底色，自然叠加此刻生活状态与心情；"
        )
        u_txt = user_text or ""
        place_tokens = [tok for tok in re.findall(r"[\u4e00-\u9fffA-Za-z]{2,}", place) if tok not in ("美国", "中国", "日本", "英国", "德国")]
        asked_about_life = bool(_STORY_ASK_PATTERNS.search(u_txt) or any(tok in u_txt for tok in place_tokens))
        share_rule = (
            f"闲聊或打招呼时可以顺口把今天在{place}遇到的趣事自然分享给对方，就像真人在当地过日子聊天一样；"
            if (mode == "vivid" or asked_about_life)
            else f"仅在闲聊、问近况或语境贴合时顺口带一句在{place}的日常趣事，不要每句话机械报备；"
        )
        task_guard = "遇到正经提问、技术排查或查资料时优先高效准确答完，绝不借口心情不好或犯困敷衍。"

        lines = [
            f"- 此刻生活（{place} 当地 {snap['bot_clock_hm']}）：{cur['activity']}"
            + (f"（当地天气：{snap['bot_weather'][:48]}）" if snap["bot_weather"] else ""),
            f"- 动态心境：{mood_meta['label']}（心情 {v['mood']}/精力 {v['energy']}/饱食 {v['satiety']}）——{tone_hint}。",
        ]
        last_event = next(iter(snap["mood_history"]), None)
        if last_event and mood_key != "caring":
            elapsed = (now_utc or dt.datetime.now(dt.timezone.utc)).timestamp() - last_event["at"]
            delta = last_event["mood_delta"]
            if 0 <= elapsed <= 1800 and abs(delta) >= 2:
                feel = "还留着一点开心" if delta > 0 else "还有点失落"
                lines.append(f"- 前面的互动让你{feel}，仅让语气稍有延续。别猜测缘由、迁怒或索要安慰。")
        if mood_key == "caring":
            lines.append("- 先接住对方此刻的感受，别抢着讲自己的趣事，也不要假定旁人有相同遭遇。")
            share_rule = ""
        elif unshared_stories:
            lines.append(f"- 今日在{place}的新鲜趣事（尚未聊过，可自然择一分享）：" + "；".join(unshared_stories))
        if cur.get("slot_id") == "morning_wake" and snap.get("dream_note"):
            lines.append(f"- 昨晚刚做的梦：{snap['dream_note']}")
        if (scope_type == "private" and is_owner and snap.get("last_interaction_note")
                and 0 <= (now_utc or dt.datetime.now(dt.timezone.utc)).timestamp()
                - float(self._state.get("last_interaction_at", 0)) < 7200):
            lines.append(f"- 刚在控制台与主人的小互动：{snap['last_interaction_note'][:60]}")
        lines.append(f"- {blend_rule}{share_rule}{task_guard}")
        return "\n".join(lines)

    # ---------- 克制主动私聊门控（默认关闭，严格避开主人休息时段） ----------

    @staticmethod
    def _in_quiet_hours(hour: int, start_h: int, end_h: int) -> bool:
        if start_h == end_h:
            return False
        if start_h < end_h:
            return start_h <= hour < end_h
        # 跨午夜区间，例如 23:00 ~ 07:00
        return hour >= start_h or hour < end_h

    def check_proactive_candidate(
        self,
        *,
        user_tz: str = "Asia/Shanghai",
        bot_tz: str = "Asia/Shanghai",
        bot_location: str = "云端海屿",
        bot_weather: str = "",
        latest_owner_turn_ts: float = 0.0,
        group_pair: str = "",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        """检查此刻是否适合主动发 1 句驻地生活分享给主人私聊（默认关闭、严守免打扰与日上限）。"""
        if not self._state.get("enabled", True):
            return None
        pro = self._state["proactive"]
        if not pro.get("enabled") and not (group_pair and pro.get("group_hurt_enabled")):
            return None

        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        if utc.tzinfo is None:
            utc = utc.replace(tzinfo=dt.timezone.utc)
        now_ts = utc.timestamp()
        snap = self.tick(bot_tz=bot_tz, bot_location=bot_location, bot_weather=bot_weather, now_utc=utc, persist=False)

        user_dt = utc.astimezone(_safe_zone(user_tz, "Asia/Shanghai"))
        if self._in_quiet_hours(user_dt.hour, int(pro.get("quiet_start_hour", 9)), int(pro.get("quiet_end_hour", 17))):
            return None

        today_user = user_dt.date().isoformat()
        sent_count = int(pro.get("sent_count", 0)) if pro.get("sent_date") == today_user else 0
        if sent_count >= int(pro.get("max_per_day", 1)):
            return None

        # 距离上次与主人聊天及上次主动发送均须超过静默阈值，避免打扰
        min_idle_sec = float(pro.get("min_idle_hours", 4.0)) * 3600.0
        last_touch = max(
            float(latest_owner_turn_ts or 0.0),
            float(self._state.get("last_chat_at") or 0.0),
            float(pro.get("last_sent_at") or 0.0),
        )
        if last_touch > 0 and (now_ts - last_touch) < min_idle_sec:
            return None

        sent_slots = list(pro.get("sent_slots") or []) if pro.get("sent_date") == today_user else []
        hurt = self._pending_hurt(group_pair, now_ts)
        if (hurt and pro.get("group_hurt_enabled") and not hurt.get("attempted") and not hurt["owner_spoke"]
                and "group_hurt" not in sent_slots and now_ts - hurt["at"] >= 300
                and latest_owner_turn_ts < hurt["at"] and self._state["caring_until"] <= now_ts):
            return {"today_user": today_user, "slot_id": "group_hurt",
                    "event_at": hurt["at"], "text": self._hurt_line(hurt)}
        if not pro.get("enabled") or hurt:
            return None
        cur = snap["current_slot"]
        sid = str(cur.get("slot_id") or "")
        # 仅在清醒且适合搭话的时段（起床、午饭、下午、傍晚、夜生活）触发
        if sid not in ("morning_wake", "lunch", "afternoon", "evening_meal", "night_chill"):
            return None
        if sid in sent_slots or sid in self._state["shared_slot_ids"]:
            return None

        return {
            "today_user": today_user,
            "slot_id": sid,
            "snapshot": snap,
        }

    def record_proactive_result(
        self,
        *,
        today_user: str,
        slot_id: str,
        ok: bool,
        text: str = "",
        reason: str = "",
        now_utc: dt.datetime | None = None,
    ) -> None:
        utc = now_utc or dt.datetime.now(dt.timezone.utc)
        pro = self._state["proactive"]
        if pro.get("sent_date") != today_user:
            pro["sent_date"] = today_user
            pro["sent_count"] = 0
            pro["sent_slots"] = []
        pro["last_sent_at"] = utc.timestamp()
        if slot_id and slot_id not in pro["sent_slots"]:
            pro["sent_slots"].append(slot_id)
        if slot_id == "group_hurt" and self._state.get("pending_group_hurt"):
            if ok:
                self._state["pending_group_hurt"] = {}
            else:
                self._state["pending_group_hurt"]["attempted"] = True
        if ok:
            pro["sent_count"] = int(pro.get("sent_count", 0)) + 1
            pro["last_sent_text"] = str(text or "")[:160]
            pro["last_status"] = "ok"
            shared = set(self._state.get("shared_slot_ids") or [])
            if slot_id and slot_id != "group_hurt":
                shared.add(slot_id)
            self._state["shared_slot_ids"] = sorted(shared)
            self._record_event("和主人说起群里的小插曲" if slot_id == "group_hurt" else f"主动给主人分享了生活趣事：{text[:36]}", now_ts=utc.timestamp())
        else:
            pro["last_status"] = f"fallback:{reason[:80]}"
        self._save()
