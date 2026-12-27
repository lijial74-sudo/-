"""聊天记忆的本地线索。FTS 负责找候选，弱口头禅不能单独触发跨会话回忆。"""
from __future__ import annotations

import re

_FILLER = set("""
今天 昨天 明天 现在 刚才 刚刚 之前 上次 以前 上回 上个 这次 那次 那天 最近 一次 时候 当时
记得 还记 记住 得我 你记 记不 忘了 那个 那件 事情 这个 这件 那些 这些 什么 哪个 哪里 哪次 怎么
样了 谁啊 后来 了吗 说过 说的 说了 我说 聊天 群里 私聊 群聊 主人 肥鱼 大肥 一下 一起 一点
还是 我想 想起 想要 可以 觉得 有没有 没有 要不 能不 不能 是不 不是 是我 我们 你的 我的 喜欢
一直 真的 一个 好了 哈哈 谢谢 帮我 有点 知道 我在 好吗 在吗 的话 已经 在干
你怎 么了 你还 我还 你说 你知 你要 你是 还知 的名 我家 的那 前我 的事 过什 过的 些什
我要 想买 要去 我去 我也 还想 我喜 我最 最喜 是那 欢的 么样
有个 以为 过了 到了 说得 再帮 可不 刚好 你好 了吧 继续 那时
天怎 还好 了什 才说 刚说 我吗 谢你 你最 近怎 你刚 你今 得之 前的 事么 个吧 么呀
接着 着聊 聊刚 才群 里那
""".split())
_SENSITIVE = re.compile(
    r"验证码|密码|密钥|私钥|口令|令牌|身份证|银行卡|手机号|门牌|住址|家庭地址|详细地址|定位坐标|"
    r"别记|不要记|不许记|不用记|不能记|不想让你记|忘掉|忘了这件事|别告诉|保密|不要外传|只告诉你|别外传|别在群里|"
    r"(?:别|不用|不要|不许|不能)(?:再|帮我|把.{0,16})?(?:记下|记住|记录|保存|存进|告诉|分享|转发)|"
    r"我家在|我住在|收货地址|单元.{0,6}室|(?:经度|纬度)\s*[:：]?\s*\d|"
    r"(?:街道|小区|公寓|弄|巷|路)\s*[0-9一二三四五六七八九十]+号|\d{7,}|(?<![\w.+-])[\w.+-]+@[\w.-]+\.|https?://|(?:api[_ -]?key|token|password|secret|openid)\b",
    re.I,
)
_RECALL = re.compile(r"记得|上回|上次|那次|之前|那天|后来|还记|当时|说过|以前|老样子|又去|再去")
_CONTINUE = re.compile(r"接着|接上|刚才|刚刚|继续|后来呢|刚聊|刚说|说到哪|上回说|上次说|聊到哪")
_TRIVIAL_STRIP_RE = re.compile(r"[\s,，。！!~～…·、.?？\"'“”‘’()（）\[\]【】❤️💕✨👍👌😂🤣😭🥺]+")
_TRIVIAL_EXACT = frozenset({
    "早", "早安", "早呀", "早啊", "早上好", "午安", "中午好", "下午好", "晚上好",
    "晚安", "晚安啦", "晚安呀", "安安", "睡啦", "睡了",
    "你好", "您好", "哈喽", "嗨", "hi", "hello", "hey", "在吗", "在不在", "在嘛",
    "嗯", "嗯嗯", "嗯呢", "嗯呐", "哦", "哦哦", "噢", "噢噢", "啊", "啊啊", "好", "好的",
    "好呀", "好啊", "好哒", "好滴", "好耶", "好嘞", "行", "行吧", "可以", "没问题",
    "收到", "ok", "okay", "okk", "oki", "yes", "yep", "no", "nope",
    "哈哈", "哈哈哈", "哈哈哈哈", "笑死", "笑死了", "笑死我了", "绷不住", "草", "噗",
    "牛", "牛逼", "厉害", "绝了", "离谱", "确实", "没错", "懂了", "明白了", "原来如此",
    "谢谢", "多谢", "谢啦", "感谢", "辛苦了", "辛苦啦", "不客气", "没事", "没关系",
    "抱抱", "贴贴", "摸摸头", "蹭蹭", "乖", "乖乖", "么么", "拜拜", "再见", "回见", "88", "886",
})
_TRIVIAL_REPEAT_RE = re.compile(
    r"^(?:哈{2,8}|呵{2,6}|嘿{2,6}|嘻{2,6}|嗯{1,5}|哦{1,5}|啊{2,6}|鹅{2,6}|6{3,6}|w{2,6}|h{2,6})$",
    re.I,
)
_REMEMBER = re.compile(
    r"(?:^|[，,。！!；;\n]\s*)(?:顺便|还有)?(?:请|麻烦)?(?:你)?(?:帮我|给我|替我)?"
    r"(?:记住|记一下|记下来|记好)[，,：:\s]*(.{3,180})$"
)
# 只做小范围的同义补充。个性化的关联由记忆自带触发词和向量负责。
_SCENES = (
    ("下雨", "雨天", "雨伞", "淋雨", "大雨", "小雨", "暴雨"),
    ("猫咪", "家猫", "的猫", "橘猫", "小猫", "猫粮", "猫猫", "猫叫"),
    ("小狗", "狗狗", "狗粮", "遛狗", "家狗", "的狗"),
    ("骑行", "骑车", "自行车", "单车"),
    ("加班", "加班餐"),
    ("耳机", "耳罩", "耳塞"),
    ("奶茶", "茶饮", "珍珠奶茶"),
    ("咖啡", "拿铁", "美式咖啡", "冰美式"),
    ("点餐", "点菜", "下馆子", "聚餐"),
    ("夜班", "值夜", "通宵值班"),
    ("通勤", "上班路上", "下班路上"),
    ("出差", "商务旅行"),
)


def safe_detail(text: str) -> bool:
    # 连发分行不能拆散「别记」等隐私信号。邮箱只在词首尝试匹配，长中文段落保持线性扫描。
    return bool(text.strip()) and not _SENSITIVE.search(text) and (
        "\n" not in text or not _SENSITIVE.search(text.replace("\n", ""))
    )


def scene_terms(text: str) -> str:
    """从最后提到的话题开始，保留原词和常见的同场景表达。"""
    matches = [(max(text.rfind(w) for w in words), words) for words in _SCENES]
    return " ".join(word for pos, words in sorted(matches, reverse=True) if pos >= 0 for word in words)


def meaningful_terms(terms: list[str]) -> set[str]:
    return {t for t in terms if len(t) >= 2 and t not in _FILLER and not t.isdigit()}


def strong_match(query: str, terms: set[str], tokens: set[str]) -> bool:
    overlap = terms & tokens
    if not overlap:
        return False
    return (len(overlap) >= 2 or any(len(t) >= 3 for t in overlap)
            or bool(_RECALL.search(query)) or len(query) <= 6
            or any(t in words for words in _SCENES for t in overlap))


def continuing_topic(text: str) -> bool:
    return bool(_CONTINUE.search(text))


def wants_episode_detail(text: str) -> bool:
    """判定用户是否明确追问过往对话原话/续聊细节（两阶段 L3 展开开关）。"""
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_RECALL.search(raw) or _CONTINUE.search(raw) or re.search(r"原话|当时怎么说|聊过|提过|前面说", raw))


def summarize_episode_cue(content: str, *, max_chars: int = 85) -> str:
    """将多轮历史对话片段压缩为 1 行极简线索索引，平时减少 75% L3 Token 开销。"""
    clean = re.sub(r"\s+", " ", (content or "").strip())
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean
    return clean[: max(12, int(max_chars) - 1)].rstrip() + "…"


def is_trivial_chitchat(text: str) -> bool:
    """保守判定纯寒暄/极短情绪反应，用于免向量、免记忆召回的零延迟快路径。"""
    raw = (text or "").strip()
    if not raw or len(raw) > 20:
        return False
    if _SENSITIVE.search(raw) or _RECALL.search(raw) or _CONTINUE.search(raw):
        return False
    if explicit_memory(raw) is not None:
        return False
    cleaned = _TRIVIAL_STRIP_RE.sub("", raw).casefold()
    if not cleaned or len(cleaned) > 8:
        return False
    if ("?" in raw or "？" in raw) and cleaned not in {"在吗", "在不在", "在嘛"}:
        return False
    if cleaned in _TRIVIAL_EXACT or bool(_TRIVIAL_REPEAT_RE.fullmatch(cleaned)):
        return True
    # 兼容两个白名单短语直接连用（如「哈哈早安」「好的谢谢」「嗯嗯晚安」）
    for prefix in ("哈哈", "哈哈哈", "嗯", "嗯嗯", "哦", "哦哦", "好的", "好呀", "好哒", "早安", "晚安", "谢谢", "笑死"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            rest = cleaned[len(prefix):]
            if rest in _TRIVIAL_EXACT or bool(_TRIVIAL_REPEAT_RE.fullmatch(rest)):
                return True
    return False


def explicit_memory(text: str) -> dict | None:
    """模型漏掉明确的记住请求时才兜底，不把试探性问句或敏感信息升级为事实。"""
    match = _REMEMBER.search(text.strip())
    if not match or not safe_detail(text) or re.search(r"[?？]|吗[。！!]*$|(?:记住|记一下)(?:了没|了吗|没有)", text):
        return None
    if re.search(r"比如|假如|如果|例子|举例|转述|翻译|台词|说[过了]?[,，：:]|[「」“”\x22]", text):
        return None
    body = match[1].strip()
    if len(body) < 3 or re.fullmatch(r"(?:刚才|这个|那个|这件|那件|上次|之前)(?:的|说的)?(?:事|话|事情)?[。！!]*", body):
        return None
    return {"action": "add", "target_id": None, "content": body, "tier": "opus", "importance": 6}


def clean_tags(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    parts = [p.strip() for p in re.split(r"[,，;；、\n]", raw) if 2 <= len(p.strip()) <= 20 and safe_detail(p)]
    return ",".join(dict.fromkeys(parts[:5]))


def memory_document(content: str, tags: str) -> str:
    """写入时与后台索引使用相同文本，带触发词的记忆也只向量化一次。"""
    tags = tags.strip()
    return f"{content} | 触发词：{tags}" if tags else content


_DETAIL_MARKER_RE = re.compile(
    r"(?:\d+(?:\.\d+)?|[零一二三四五六七八九十两半]+)"
    r"(?:分糖|点半|分钟|小时|毫升|公斤|千克|毫克|[小大]勺|点|次|天|杯|月|日|份|勺|克|元|岁|ml|kg|g)|"
    r"\d+(?:\.\d+)?|(?:星期|礼拜|周)[一二三四五六日天末]|上午|下午|晚上|凌晨|"
    r"不再|不要|不能|改成|换成|过敏|"
    r"无糖|微糖|三分糖|五分糖|半糖|七分糖|少糖|全糖|正常糖|"
    r"去冰|少冰|正常冰|多冰|冰的|冷的|热的|温的|热饮|冰饮"
)


def has_new_detail(old: str, new: str) -> bool:
    """避免把新增的时间、数量、口味等细节当成重复记忆吞掉。"""
    if old in new and len(new) - len(old) >= 3:
        return True
    # 保留顺序和次数，例如「周三早上、周五晚上」与「周五早上、周三晚上」。
    return _DETAIL_MARKER_RE.findall(old.casefold()) != _DETAIL_MARKER_RE.findall(new.casefold())


_WEEKDAY_RE = re.compile(r"(?:星期|礼拜|周)[一二三四五六日天末]")
_STATE_REPLACE_RE = re.compile(
    r"改成|改为|换成|换了|换新|换回|改喝|改用|改玩|转用|改名|改叫|搬到|搬去|搬家|搬走了|移居|"
    r"不再|不喝了|不吃了|不用了|不玩了|戒了|退坑|弃坑|脱坑|卸载了|卖掉了|送人了|坏了|"
    r"离职|换工作|入职|转正|毕业了|分手了|结婚了|升级成|升级为|升级到|现在改|目前改|"
    r"已取消|已经取消|已完成|已经完成|通关了|打完了|做完了|写完了|结束了|已结束|搞定了|上线了|弃用"
)
_SINGULAR_SLOTS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    # 显卡 / GPU 主力型号更换
    (
        re.compile(r"显卡|GPU", re.I),
        re.compile(r"(?:rtx|gtx|rx|arc)\s*\d{3,4}(?:\s*(?:ti|xt|xtx|super))?", re.I),
    ),
    # 手机主力型号更换
    (
        re.compile(r"手机|主力机"),
        re.compile(
            r"(?:iphone\s*\d{1,2}(?:\s*(?:pro|max|plus|air|mini))*|"
            r"pixel\s*\d{1,2}(?:\s*(?:pro|xl|a))*|"
            r"(?:小米|华为|mate|pura|vivo|oppo|一加|三星|s\d{2})\s*[a-z0-9]{1,8})",
            re.I,
        ),
    ),
    # 居住地 / 所在城市变更
    (
        re.compile(r"住在|搬到|搬去|常住|定居"),
        re.compile(r"(?:住在|搬到|搬去|常住|定居)([\u4e00-\u9fff]{2,8})"),
    ),
    # 饮品固定甜度偏好变更
    (
        re.compile(r"奶茶|咖啡|拿铁|美式|果茶|喝"),
        re.compile(r"无糖|微糖|三分糖|五分糖|半糖|七分糖|少糖|全糖|正常糖"),
    ),
    # 饮品冷热偏好变更
    (
        re.compile(r"奶茶|咖啡|拿铁|美式|喝"),
        re.compile(r"去冰|少冰|正常冰|多冰|冰的|冷的|热的|温的|热饮|冰饮"),
    ),
)

_RECURRING_RE = re.compile(r"每天|每日|每周|每礼拜|每逢|每月|每年|一直|总是|平时|习惯|固定|长期|生日|纪念日|过敏|雷区")
_EXPIRY_SHORT_TIME_RE = re.compile(r"今天|今晚|今早|明天|明早|明晚|后天")
_EXPIRY_WEEK_TIME_RE = re.compile(r"这周|本周|周末|这周末|下周|这几天|最近几天")
_EXPIRY_MONTH_TIME_RE = re.compile(r"这个月|本月|下个月")
_EXPIRY_EVENT_RE = re.compile(
    r"开会|出差|面试|看病|复查|体检|感冒|发烧|考试|值班|请假|聚餐|约饭|赶车|坐飞机|坐高铁|拿快递|打疫苗|旅游|旅行|搬家|答辩|装修"
)
_EXPIRY_ILLNESS_RE = re.compile(r"感冒了|发烧了|生病了|拉肚子|肠胃炎|喉咙痛|咳嗽|最近感冒|最近发烧|最近生病")


def infer_expiry_days(text: str) -> int | None:
    """保守推断明确短期临时事件的有效期天数；任何长期/习惯/固定事实一律返回 None。"""
    s = (text or "").strip()
    if len(s) < 4 or _RECURRING_RE.search(s):
        return None
    if _EXPIRY_SHORT_TIME_RE.search(s) and _EXPIRY_EVENT_RE.search(s):
        return 3
    if _EXPIRY_WEEK_TIME_RE.search(s) and _EXPIRY_EVENT_RE.search(s):
        return 10
    if _EXPIRY_ILLNESS_RE.search(s):
        return 14
    if _EXPIRY_MONTH_TIME_RE.search(s) and _EXPIRY_EVENT_RE.search(s):
        return 35
    return None


def _rough_bigrams(text: str) -> set[str]:
    out: set[str] = set()
    for w in re.findall(r"[A-Za-z0-9_.-]{2,}", text.casefold()):
        out.add(w)
    for seq in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(seq) == 1:
            out.add(seq)
        else:
            for i in range(len(seq) - 1):
                out.add(seq[i : i + 2])
    return out


def is_refinement_update(old: str, new: str) -> bool:
    """判定新记忆是否是在旧记忆基础上补充细节的精化版（应直接更新覆盖旧条而非并存两条相似记忆）。"""
    old_s = (old or "").strip()
    new_s = (new or "").strip()
    if len(old_s) < 6 or len(new_s) < 6 or old_s == new_s:
        return False
    old_days = set(_WEEKDAY_RE.findall(old_s))
    new_days = set(_WEEKDAY_RE.findall(new_s))
    if old_days and new_days and old_days != new_days and not _STATE_REPLACE_RE.search(new_s):
        return False
    if old_s in new_s and len(new_s) > len(old_s):
        return True
    if len(new_s) < len(old_s) - 2:
        return False
    t_old = _rough_bigrams(old_s)
    t_new = _rough_bigrams(new_s)
    if len(t_old) < 3 or not t_new:
        return False
    overlap = len(t_old & t_new) / len(t_old)
    return overlap >= 0.70


def detect_conflict_update(old: str, new: str) -> bool:
    """保守判定新记忆是否构成对旧记忆的时序状态覆写（绝不误伤不同星期的互补习惯）。"""
    old_s = (old or "").strip()
    new_s = (new or "").strip()
    if not old_s or not new_s or old_s == new_s:
        return False

    # 不同星期/礼拜的平行安排（如周三 vs 周五）属于互补多条习惯，绝不视为冲突覆盖
    old_days = set(_WEEKDAY_RE.findall(old_s))
    new_days = set(_WEEKDAY_RE.findall(new_s))
    if old_days and new_days and old_days != new_days and not _STATE_REPLACE_RE.search(new_s):
        return False

    # 1) 显式状态变更/替代词（且确实引入了变化或替换表达）
    if _STATE_REPLACE_RE.search(new_s):
        return True

    # 2) 同类单一槽位属性出现不同取值（如主力显卡型号、常住地、甜度/冷热）
    old_cf = old_s.casefold()
    new_cf = new_s.casefold()
    for topic_re, val_re in _SINGULAR_SLOTS:
        if topic_re.search(old_cf) and topic_re.search(new_cf):
            v_old = {m.group(m.lastindex or 0) for m in val_re.finditer(old_cf)}
            v_new = {m.group(m.lastindex or 0) for m in val_re.finditer(new_cf)}
            if v_old and v_new and v_old != v_new:
                return True
    return False


def pack_memory_budget(
    memories: list,
    *,
    max_items: int,
    max_chars: int = 480,
    max_sonnet: int = 2,
    max_per_subject: int = 3,
) -> list:
    """实体档案卡优先，控制同主体占比。首条允许完整保留，避免截断否定和限制条件。"""
    if not memories or max_items <= 0:
        return []

    budget_chars = max(120, int(max_chars))
    limit_items = max(1, int(max_items))
    # 实体档案卡（entity_dossier）信息密度最高，优先参与装包；其余保持原相关性排序
    dossiers = [m for m in memories if getattr(m, "category", "") == "entity_dossier"]
    others = [m for m in memories if getattr(m, "category", "") != "entity_dossier"]
    ordered = [*dossiers, *others]

    picked: list = []
    used_chars = 0
    sonnet_count = 0
    subject_counts: dict[str, int] = {}
    dossier_subjects: set[str] = set()

    for m in ordered:
        if len(picked) >= limit_items:
            break
        is_dossier = getattr(m, "category", "") == "entity_dossier"
        tier = int(getattr(m, "tier", 2) or 2)
        subj = str(getattr(m, "subject", "") or "").strip().casefold()

        if tier == 3 and not is_dossier and sonnet_count >= max_sonnet:
            continue
        if subj:
            if not is_dossier and subj in dossier_subjects and subject_counts.get(subj, 0) >= 2:
                # 同一实体已命中高密度档案卡后，最多再保留 1 条补充碎片，避免重复轰炸上下文
                continue
            if not is_dossier and subject_counts.get(subj, 0) >= max_per_subject:
                continue

        item_chars = len(str(getattr(m, "content", "") or "")) + 18
        if picked and (used_chars + item_chars) > budget_chars:
            continue

        picked.append(m)
        used_chars += item_chars
        if tier == 3 and not is_dossier:
            sonnet_count += 1
        if subj:
            subject_counts[subj] = subject_counts.get(subj, 0) + 1
            if is_dossier:
                dossier_subjects.add(subj)

    return picked
