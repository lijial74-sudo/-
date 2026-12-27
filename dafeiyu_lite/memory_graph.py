"""轻量 SQLite 海马体知识图谱（HippoGraph）：本地零 LLM 实体抽取 + 1~2 跳 PPR 多跳联想。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from functools import lru_cache
from typing import Iterable, Sequence

from .memory_cues import clean_tags

# 书名号/引号中的高价值实体（番剧、游戏、店名、项目名等）
_QUOTED_ENTITY_RE = re.compile(r"[《「『\"“]([^《》「」『』\"”\n]{2,18})[》」』\"”]")
# 英文/型号/技术专有名词（如 RX 9060 XT、Minecraft、Python、Steam、B站）
_LATIN_ENTITY_RE = re.compile(
    r"\b(?:(?:rtx|gtx|rx|arc)\s*\d{3,4}(?:\s*(?:ti|xt|xtx|super))?|[A-Za-z][A-Za-z0-9_+.-]{1,20})\b",
    re.I,
)
# 中文常见实体片段（由非中文/标点/常见助词切分后提取的 2~6 字候选词）
_ZH_SPLIT_RE = re.compile(
    r"[^\u4e00-\u9fff]+|"
    r"(?:的|了|在|是|有|和|与|给|把|被|对|就|都|很|也|还|再|又|才|会|能|要|想|去|来|说|看|用|玩|喝|吃|买|做|写|找|问|帮|让|叫|拿|带|换|改|搬|住|跑|开|关|挺|太|超|真|最|更|非常|比较|平时|经常|最近|上次|之前|今天|昨天|明天|现在|时候|已经|一直|喜欢|不喜欢|偏爱|推荐|提到|说过|聊过|觉得|认为|希望|准备|打算|可以|没有|不是|不要|不能|需要|关于|那个|这个|一个|一些|什么|怎么|为什么|哪里|哪个|多少|大家|自己|我们|你们|他们|她们|它们|这里|那里)"
)

_ENTITY_STOPWORDS = frozenset({
    "主人", "大肥鱼", "本鱼", "群友", "大家", "自己", "朋友", "东西", "事情", "问题",
    "地方", "时间", "今天", "昨天", "明天", "最近", "上次", "之前", "以后", "现在",
    "喜欢", "不错", "好玩", "好吃", "好喝", "可以", "真的", "哈哈", "谢谢", "一下",
    "一些", "一点", "有点", "还是", "或者", "因为", "所以", "如果", "但是", "不过",
    "然后", "而且", "就是", "其实", "应该", "可能", "大概", "差不多", "一样", "不同",
    "none", "true", "false", "null", "http", "https", "json", "text", "chat", "user",
})


_ENTITY_SEP_RE = re.compile(r"[\s·•\-_]+")
_ENTITY_STRIP_CHARS = "，。！？；：、,.!?;:()（）[]【】《》「」\"'"


@lru_cache(maxsize=4096)
def normalize_entity(raw: str) -> str:
    """规范化实体键名（去首尾标点/空白、统一小写，过滤泛词与无效纯数字）。"""
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    text = _ENTITY_SEP_RE.sub(" ", text).strip(_ENTITY_STRIP_CHARS)
    if not text:
        return ""
    cf = text.casefold()
    if len(cf) < 2 or len(cf) > 24:
        return ""
    if cf in _ENTITY_STOPWORDS or cf.isdigit():
        return ""
    return cf


def extract_entity_nodes(
    content: str,
    *,
    subject: str = "",
    trigger_tags: str = "",
    max_nodes: int = 10,
) -> list[tuple[str, float]]:
    """本地毫秒级从记忆中抽取去噪后的 (entity, weight) 节点列表，供 SQLite 图谱索引。"""
    weights: dict[str, float] = {}

    def _add(raw: str, w: float) -> None:
        ent = normalize_entity(raw)
        if not ent:
            return
        if w > weights.get(ent, 0.0):
            weights[ent] = w

    # 1) 显式主语（最高权重，连接同一人物/实体的多条记忆）
    if subject:
        _add(subject, 1.0)

    # 2) 显式触发词标签（高权重语义锚点）
    for tag in clean_tags(trigger_tags).split(","):
        if tag:
            _add(tag, 0.9)

    body = (content or "").strip()
    if body:
        # 3) 书名号/引号中的高价值实体（游戏、番剧、项目、店名）
        for m in _QUOTED_ENTITY_RE.finditer(body):
            _add(m.group(1), 0.95)

        # 4) 英文专有名词与硬件型号（如 RX 9060 XT、Minecraft、GCP）
        for m in _LATIN_ENTITY_RE.finditer(body):
            _add(m.group(0), 0.85)

        # 5) 中文切分出的高区分度名词短语（2~6 字）
        for chunk in _ZH_SPLIT_RE.split(body):
            seg = chunk.strip()
            if 2 <= len(seg) <= 6:
                _add(seg, 0.65)
            elif len(seg) > 6:
                # 长中文复合词提取首尾 2~4 字核心词，避免整句入图
                _add(seg[:4], 0.55)
                _add(seg[-4:], 0.55)

    ranked = sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))
    return ranked[: max(1, int(max_nodes))]


def extract_query_entities(query_text: str, *, max_nodes: int = 8) -> list[str]:
    """从用户提问中提取用于海马体图谱检索的起始实体集合。"""
    return [ent for ent, _w in extract_entity_nodes(query_text, max_nodes=max_nodes)]


def expand_graph_ppr(
    *,
    query_entities: Sequence[str],
    seed_memory_ids: Sequence[int],
    edges: Iterable[tuple[int, str, float]],
    exclude_ids: Iterable[int] = (),
    damping: float = 0.65,
    max_results: int = 12,
) -> list[tuple[int, float]]:
    """轻量化 2 跳海马体二部图扩散（带 hub 节点度惩罚 1/sqrt(deg) 抑制泛词噪声）。

    扩散路径：
    - 1 跳：query_entities -> 关联记忆
    - 2 跳：seed_memory_ids（以及 1 跳命中记忆） -> 共享实体 -> 隐藏关联记忆
    """
    exclude = {int(x) for x in exclude_ids}
    ent_to_mems: dict[str, list[tuple[int, float]]] = defaultdict(list)
    mem_to_ents: dict[int, list[tuple[str, float]]] = defaultdict(list)

    norm_cache: dict[str, str] = {}
    for raw_mid, raw_ent, raw_w in edges:
        mid = int(raw_mid)
        ent = norm_cache.get(raw_ent)
        if ent is None:
            ent = normalize_entity(raw_ent)
            norm_cache[raw_ent] = ent
        if not ent:
            continue
        w = max(0.1, float(raw_w or 0.5))
        ent_to_mems[ent].append((mid, w))
        mem_to_ents[mid].append((ent, w))

    if not ent_to_mems:
        return []

    # 超过全库绝大多数记忆都挂载的泛实体按 1/sqrt(deg) 降权，按度缓存避免重复开方
    deg_penalty: dict[int, float] = {}
    mem_scores: dict[int, float] = defaultdict(float)

    # 1 跳：查询实体直接激活记忆
    q_ents = [e for e in (norm_cache.get(x) or normalize_entity(x) for x in query_entities) if e and e in ent_to_mems]
    hop1_mems: dict[int, float] = defaultdict(float)
    for ent in q_ents:
        mems = ent_to_mems[ent]
        deg = len(mems)
        pen = deg_penalty.get(deg)
        if pen is None:
            pen = 1.0 / math.sqrt(deg)
            deg_penalty[deg] = pen
        for mid, w in mems:
            if exclude and mid in exclude:
                continue
            score = w * pen
            mem_scores[mid] += score
            hop1_mems[mid] += score

    # 2 跳：从一跳命中记忆 + 向量/FTS 种子记忆出发，经由共享实体顺藤摸瓜激活二跳隐藏记忆
    seed_weights: dict[int, float] = {}
    for rank, mid in enumerate(seed_memory_ids[:8]):
        imid = int(mid)
        if imid in mem_to_ents:
            seed_weights[imid] = max(seed_weights.get(imid, 0.0), 1.0 / (1.0 + 0.25 * rank))
    for mid, sc in sorted(hop1_mems.items(), key=lambda kv: -kv[1])[:6]:
        seed_weights[mid] = max(seed_weights.get(mid, 0.0), min(1.0, sc))

    if seed_weights:
        ent_energy: dict[str, float] = defaultdict(float)
        for mid, m_energy in seed_weights.items():
            ents = mem_to_ents.get(mid, ())
            if not ents:
                continue
            norm = sum(w for _, w in ents) or 1.0
            for ent, w in ents:
                ent_energy[ent] += m_energy * (w / norm)

        for ent, e_energy in ent_energy.items():
            mems = ent_to_mems.get(ent)
            if not mems:
                continue
            deg = len(mems)
            pen = deg_penalty.get(deg)
            if pen is None:
                pen = 1.0 / math.sqrt(deg)
                deg_penalty[deg] = pen
            base = damping * e_energy
            for mid, w in mems:
                if exclude and mid in exclude:
                    continue
                # 对纯 2 跳新发现记忆按阻尼系数累加能量，形成顺藤摸瓜激活
                mem_scores[mid] += base * w * pen

    ranked = sorted(mem_scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return [(mid, round(sc, 6)) for mid, sc in ranked[: max(1, int(max_results))] if sc > 0.0]
