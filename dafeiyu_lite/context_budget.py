"""本地摘录。只裁剪辅助上下文，不改变用户原文或额外调用模型。"""

import re

TOOL_CHARS = 1200
MAX_INPUT_CHARS = 6000


def head_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…" if limit == 1 else ""
    half = (limit - 1) // 2
    return text[:half].rstrip() + "…" + text[-(limit - 1 - half):].lstrip()


def excerpt(text: str, terms: set[str], limit: int) -> str:
    """为长篇回忆保留命中词附近原话，避免只展示开头的寒暄。"""
    if len(text) <= limit:
        return text
    if limit <= 4:
        return head_tail(text, limit)
    normalized = {t.lower() for t in (terms or ()) if t}
    if not normalized:
        return head_tail(text, limit)
    lower = text.lower()
    positions = [lower.find(t) for t in sorted(normalized, key=lambda t: (-len(t), t))[:32]]
    positions = [p for p in positions if p >= 0]
    if not positions:
        return head_tail(text, limit)
    # 选择匹配最密集的位置。相同命中数下优先具体的长词。
    center = max(positions, key=lambda p: sum(abs(i - p) < limit // 3 for i in positions))
    # 普通对话只显示前 85 字的线索，确保命中处连同上下文落在首行。
    start = max(0, min(len(text) - limit + 2, center - min(36, limit // 3)))
    end = start + limit - 2
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def condense_tool(text: str, query: str, limit: int = TOOL_CHARS) -> str:
    """超长工具结果按原序摘录标题、与问题相关的句子、数字和结尾，不拼造新事实。"""
    if len(text) <= limit:
        return text
    if limit < 12:
        return head_tail(text, limit)
    tokens = re.findall(r"[a-z0-9_-]{2,}|[一-鿿]+", head_tail(query.lower(), 300))
    terms = {word for word in tokens if len(word) <= 20}
    for word in tokens:
        if word[0] >= "一":
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
    terms = set(sorted((t for t in terms if len(t) > 1), key=lambda t: (-len(t), t))[:48])
    # 防止单个插件返回巨量文本时拆成过多对象。
    lines = list(dict.fromkeys(line.strip() for line in re.split(
        r"[\r\n]+|(?<=[。！？；])", head_tail(text, 32768)
    ) if line.strip()))
    if not lines:
        return ""
    if len(lines) == 1:
        return excerpt(lines[0], terms, limit)

    def score(i: int) -> int:
        line = lines[i].lower()
        return 4 * sum(t in line for t in terms) + int(any(ch.isdigit() for ch in line))

    left = limit
    chosen = {}
    order = [0, len(lines) - 1, *sorted(range(1, len(lines) - 1), key=score, reverse=True)]
    for i in order:
        if left < 12:
            break
        line = excerpt(lines[i], terms, min(360, left))
        chosen[i] = line
        left -= len(line) + 1
    return "\n".join(chosen[i] for i in sorted(chosen))
