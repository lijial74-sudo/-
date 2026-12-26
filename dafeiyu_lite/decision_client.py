"""Google Gemini Decision 2 专用决策模型客户端：单次前向 0 输出 Token 的毫秒级判别、记忆重排与三态审校门控。"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Iterable

import aiohttp

from .api_resilience import (
    ApiCircuitBreaker,
    gemini_error,
    ordered_gemini_credentials,
    parse_retry_after,
)
from .api_secrets import GeminiApiCredentials
from .config import AppConfig
from .storage import MemoryRecord, TurnRecord

DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"


def _decision_endpoints(creds: GeminiApiCredentials) -> list[str]:
    """根据 AI Studio / Vertex AI（Express Mode 或标准项目模式）构造 Decisions API 候选端点。"""
    if creds.provider == "vertex_ai":
        if creds.vertex_project:
            loc = (creds.vertex_location or "global").strip() or "global"
            host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
            return [
                f"https://{host}/v1beta1/projects/{creds.vertex_project}/locations/{loc}/decisions",
                "https://aiplatform.googleapis.com/v1beta1/decisions",
            ]
        return ["https://aiplatform.googleapis.com/v1beta1/decisions"]
    return [DECISIONS_ENDPOINT]


@dataclass(slots=True)
class DecisionResponse:
    """Decisions API 原始结构化响应。"""

    answers: dict[str, dict]
    latency_ms: float
    input_tokens: int
    model: str


@dataclass(slots=True)
class PreflightDecision:
    """前置决策结果：联网时效判定 + 记忆语义重排 + 任务复杂度分级。"""

    used: bool
    need_web_search: bool = False
    search_prob: float = 0.0
    reranked_memory_ids: tuple[int, ...] = ()
    task_complexity: str = ""  # "" | "casual" | "standard" | "deep"
    complexity_confidence: float = 0.0
    thinking_effort: str = ""  # "" | "low" | "medium" | "high"
    effort_confidence: float = 0.0
    latency_ms: float = 0.0
    error: str = ""
    rejected_memory_ids: tuple[int, ...] = ()

    def to_dict(self) -> dict:
        return {
            "used": self.used,
            "need_web_search": self.need_web_search,
            "search_prob": round(self.search_prob, 3),
            "reranked_count": len(self.reranked_memory_ids),
            "rejected_count": len(self.rejected_memory_ids),
            "task_complexity": self.task_complexity,
            "complexity_confidence": round(self.complexity_confidence, 3),
            "thinking_effort": self.thinking_effort,
            "effort_confidence": round(self.effort_confidence, 3),
            "latency_ms": round(self.latency_ms, 1),
            "error": self.error,
        }


@dataclass(slots=True)
class PostflightDecision:
    """后置质检决策结果：校准概率 + 双态动作分级（pass / rewrite 原主力模型自修）。"""

    used: bool
    action: str = "pass"  # "pass" | "rewrite"
    memory_conflict: float = 0.0
    stale_risk: float = 0.0
    ai_slop: float = 0.0
    off_topic: float = 0.0
    severity_choice: str = "pass"
    severity_confidence: float = 0.0
    latency_ms: float = 0.0
    error: str = ""

    def scores_dict(self) -> dict:
        return {
            "memory_conflict": round(self.memory_conflict, 3),
            "stale_risk": round(self.stale_risk, 3),
            "ai_slop": round(self.ai_slop, 3),
            "off_topic": round(self.off_topic, 3),
            "severity": self.severity_choice,
            "severity_confidence": round(self.severity_confidence, 3),
        }

    def describe_risks(self) -> list[str]:
        """将高概率问题项转成简明中文诊断标签，供 patch/rewrite prompt 精准聚焦。"""
        items: list[str] = []
        if self.memory_conflict >= 0.55:
            items.append(f"记忆/上下文冲突风险({self.memory_conflict:.2f})")
        if self.stale_risk >= 0.55:
            items.append(f"时效过期/事实幻觉风险({self.stale_risk:.2f})")
        if self.ai_slop >= 0.55:
            items.append(f"AI腔/人设偏离/括号旁白风险({self.ai_slop:.2f})")
        if self.off_topic >= 0.55:
            items.append(f"答非所问/边界风险({self.off_topic:.2f})")
        if not items and self.severity_choice != "pass":
            items.append(f"综合分级={self.severity_choice}({self.severity_confidence:.2f})")
        return items


def _clamp01(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return max(0.0, min(1.0, num)) if math.isfinite(num) else 0.0


def _get_noul(answers: dict, key: str) -> float:
    item = answers.get(key)
    if not isinstance(item, dict):
        return 0.0
    return _clamp01(item.get("noul"))


def _get_choice(answers: dict, key: str) -> tuple[str, float, dict]:
    item = answers.get(key)
    if not isinstance(item, dict):
        return "pass", 0.0, {}
    choice = str(item.get("choice") or "pass").strip()
    conf = _clamp01(item.get("confidence"))
    probs = item.get("probabilities") if isinstance(item.get("probabilities"), dict) else {}
    return choice, conf, probs


def _format_recent_turns_brief(recent_turns: Iterable[TurnRecord], *, limit: int = 4, max_chars: int = 120) -> str:
    turns = list(recent_turns)[-limit:]
    if not turns:
        return "（暂无最近对话）"
    lines: list[str] = []
    for t in turns:
        who = "大肥鱼" if t.role == "assistant" else (t.sender_label or "群友")
        snippet = (t.content or "").strip().replace("\n", " ")
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1].rstrip() + "…"
        lines.append(f"- {who}: {snippet}")
    return "\n".join(lines)


class GeminiDecisionClient:
    """基于 aiohttp 的轻量 Gemini Decision 2 REST 客户端（零常驻进程，严格 Fail-Open）。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        endpoint: str | None = None,
        breaker: ApiCircuitBreaker | None = None,
    ) -> None:
        self.config = config
        self.endpoint = endpoint
        self.breaker = breaker or ApiCircuitBreaker("decision")
        self.last_error: str = ""

    def is_available(self) -> bool:
        return bool(self.config.decision_enabled and ordered_gemini_credentials(self.config))

    async def evaluate(
        self,
        *,
        input_text: str,
        questions: dict,
        timeout_sec: float = 6.0,
        credentials: GeminiApiCredentials | None = None,
    ) -> DecisionResponse | None:
        """发送单次并行多题判别请求；支持独立熔断、双渠道热备，无 Key/超时/异常安全返回 None。"""
        if not questions:
            return None
        if credentials is None:
            if not self.config.decision_enabled:
                return None
            if not self.breaker.allow_request():
                self.last_error = f"决策通道限流冷却中（剩 {self.breaker.remaining_sec():.0f}s）"
                return None
            creds_list = ordered_gemini_credentials(self.config)
        else:
            creds_list = [credentials] if credentials.configured else []

        if not creds_list:
            return None

        payload = {
            "model": (self.config.decision_model or "gemini-decision-2").strip(),
            "input": input_text,
            "questions": questions,
        }
        t0 = time.perf_counter()
        data = None
        last_err = ""
        retry_after: float | None = None
        should_trip_breaker = False
        used_provider = ""
        failed_over = False

        try:
            timeout = aiohttp.ClientTimeout(total=max(1.5, float(timeout_sec)))
            async with aiohttp.ClientSession(timeout=timeout, trust_env=not self.endpoint) as session:
                for c_idx, creds in enumerate(creds_list):
                    api_key = creds.api_key
                    headers = {
                        "x-goog-api-key": api_key,
                        "Content-Type": "application/json",
                    }
                    endpoints = [self.endpoint] if self.endpoint else _decision_endpoints(creds)
                    channel_ok = False
                    for idx, url in enumerate(endpoints):
                        try:
                            async with session.post(url, json=payload, headers=headers) as resp:
                                if resp.status == 404 and idx + 1 < len(endpoints):
                                    continue
                                if resp.status == 200:
                                    data = await resp.json()
                                    answers = data.get("answers") if isinstance(data, dict) else None
                                    if not isinstance(answers, dict) or not any(
                                        isinstance(answers.get(k), dict) for k in questions
                                    ):
                                        data = None
                                        last_err = "决策响应缺少对应的答案"
                                        should_trip_breaker = True
                                        break
                                    used_provider = creds.provider
                                    failed_over = c_idx > 0
                                    channel_ok = True
                                    break
                                body = await resp.text()
                                ra = parse_retry_after(resp.headers)
                                if ra is not None:
                                    retry_after = max(retry_after or 0.0, ra)
                                last_err, cooldown = gemini_error(resp.status, body)
                                should_trip_breaker |= cooldown
                                break
                        except Exception as err:
                            last_err = type(err).__name__
                            should_trip_breaker = True
                            break
                    if channel_ok:
                        break
        except Exception as err:
            last_err = type(err).__name__
            should_trip_breaker = True

        if data is None:
            self.last_error = last_err or "请求失败"
            if credentials is None and should_trip_breaker:
                self.breaker.record_failure(self.last_error, retry_after_sec=retry_after)
            return None

        raw_answers = data.get("answers") if isinstance(data, dict) else None
        if not isinstance(raw_answers, dict):
            self.last_error = "响应缺少 answers 字段"
            return None
        if credentials is None:
            self.breaker.record_success(used_provider, failed_over=failed_over)
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        token_count = usage.get("total_input_tokens", usage.get("totalInputTokens", 0))
        in_tokens = token_count if type(token_count) is int and token_count >= 0 else 0
        self.last_error = ""
        return DecisionResponse(
            answers=raw_answers,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            input_tokens=in_tokens,
            model=payload["model"],
        )

    async def test_connection(self, *, provider: str | None = None) -> dict:
        """发送极简 1 题 noul 探测目标渠道（0 输出 Token），绝不回显 API Key。"""
        creds = self.config.resolve_gemini_credentials(provider=provider)
        if not creds.configured:
            return {
                "ok": False,
                "provider": creds.provider,
                "endpoint_mode": creds.endpoint_mode,
                "latency_ms": 0.0,
                "detail": "该渠道尚未配置 API Key",
            }
        res = await self.evaluate(
            input_text="连通性探测：你好。",
            questions={
                "ping": {
                    "type": "noul",
                    "instructions": "这段文本是否包含中文问候语？",
                }
            },
            timeout_sec=8.0,
            credentials=creds,
        )
        if res is None:
            return {
                "ok": False,
                "provider": creds.provider,
                "endpoint_mode": creds.endpoint_mode,
                "latency_ms": 0.0,
                "detail": self.last_error or "请求失败",
            }
        return {
            "ok": True,
            "provider": creds.provider,
            "endpoint_mode": creds.endpoint_mode,
            "latency_ms": round(res.latency_ms, 1),
            "detail": f"决策端点连通成功（{res.model}，耗时 {round(res.latency_ms, 1)} ms）",
        }

    async def preflight(
        self,
        *,
        user_text: str,
        recent_turns: Iterable[TurnRecord],
        spacetime_note: str,
        candidate_memories: Iterable[MemoryRecord],
        top_k: int = 8,
    ) -> PreflightDecision:
        """前置决策：单次请求并行评估是否建议主力模型调用原生 search_web + 候选记忆语义重排。"""
        if not self.is_available():
            return PreflightDecision(used=False)

        cands = list(candidate_memories)[:40]
        questions: dict[str, dict] = {}
        if self.config.web_search_enabled:
            questions["need_web_search"] = {
                "type": "noul",
                "instructions": (
                    "回答当前用户消息是否需要查询最新/实时外部互联网信息"
                    "（如近期新闻、新发布产品/版本、实时价格、天气、赛果、当前事件或不熟悉的专有名词）"
                    "才能准确回答，而不仅是闲聊或已知记忆？"
                ),
            }
        dyn_mode = str(getattr(self.config, "dynamic_routing_mode", "fixed") or "fixed").strip().lower()
        dyn_effort = True if dyn_mode == "auto" else bool(getattr(self.config, "dynamic_effort_enabled", False))
        if dyn_mode in ("dual", "auto"):
            questions["task_complexity"] = {
                "type": "choice",
                "instructions": "判断当前用户消息所属的模型路由等级。不要把作为背景的旧对话当成本轮请求。",
                "criteria": {
                    "casual": "日常闲聊、打招呼、情绪吐槽、斗图或简短互动",
                    "standard": "普通生活咨询、简单科普、看图聊天或单步查资料",
                    "deep": "代码编写、复杂排错、架构设计、多步推理、长文创作或专业方案对比",
                },
            }
        if dyn_effort:
            questions["thinking_effort"] = {
                "type": "choice",
                "instructions": "在已选定模型的基础上，评估当前消息所需的思考强度（默认 medium，仅极简互动调低，确需多步严密推理时调高）。",
                "criteria": {
                    "low": "极简寒暄、表情互动、简短确认或一眼即答的短句，无需展开推理",
                    "medium": "常规对话、普通问答、情感交流、单步查资料或一般任务（默认中度基准）",
                    "high": "多约束分析、复杂代码/排错、系统设计、严谨推导或信息密集的高难任务",
                },
            }
        if self.config.decision_memory_rerank and cands:
            for m in cands:
                snippet = (m.content or "").strip().replace("\n", " ")[:80]
                questions[f"mem_{m.id}"] = {
                    "type": "noul",
                    "instructions": (
                        f"记忆 [#{m.id}]（{snippet}）是否与理解或准确回应当前用户消息相关"
                        "（包括需避开的禁忌、个人习惯、设备或背景，即使对方有语音同音错别字）？"
                    ),
                }

        if not questions:
            return PreflightDecision(used=False)

        mem_lines = "\n".join(
            f"- [#{m.id}] {m.content[:240]}" + (f"（场景：{m.trigger_tags[:100]}）" if m.trigger_tags else "")
            for m in cands
        ) or "（无候选记忆）"
        input_text = (
            f"{spacetime_note}\n\n"
            "## 最近对话\n"
            f"{_format_recent_turns_brief(recent_turns)}\n\n"
            "## 候选长期记忆\n"
            f"{mem_lines}\n\n"
            f"## 当前用户消息\n{user_text}"
        )
        res = await self.evaluate(input_text=input_text, questions=questions, timeout_sec=5.0)
        if res is None:
            return PreflightDecision(used=False, error=self.last_error)

        search_prob = _get_noul(res.answers, "need_web_search") if "need_web_search" in questions else 0.0
        need_search = bool(
            self.config.web_search_enabled and search_prob >= float(self.config.web_search_threshold)
        )

        scored_mems: list[tuple[float, int]] = []
        rejected: list[int] = []
        if self.config.decision_memory_rerank:
            for m in cands:
                answer = res.answers.get(f"mem_{m.id}")
                prob = answer.get("noul") if isinstance(answer, dict) else None
                # 缺项、非数值和越界概率没有否决权，仍按本地排序补充。
                if type(prob) not in (float, int) or not 0 <= prob <= 1:
                    continue
                if prob >= 0.45:
                    scored_mems.append((prob, m.id))
                else:
                    rejected.append(m.id)
            scored_mems.sort(key=lambda pair: (-pair[0], -pair[1]))
        reranked_ids = tuple(mid for _, mid in scored_mems[: max(1, int(top_k))])

        task_complexity = ""
        complexity_confidence = 0.0
        if "task_complexity" in questions:
            raw_c, raw_conf, _probs = _get_choice(res.answers, "task_complexity")
            if raw_c in ("casual", "standard", "deep"):
                task_complexity = raw_c
                complexity_confidence = raw_conf

        thinking_effort = ""
        effort_confidence = 0.0
        if "thinking_effort" in questions:
            raw_e, raw_econf, _eprobs = _get_choice(res.answers, "thinking_effort")
            if raw_e in ("low", "medium", "high"):
                thinking_effort = raw_e
                effort_confidence = raw_econf

        return PreflightDecision(
            used=True,
            need_web_search=need_search,
            search_prob=search_prob,
            reranked_memory_ids=reranked_ids,
            rejected_memory_ids=tuple(rejected),
            task_complexity=task_complexity,
            complexity_confidence=complexity_confidence,
            thinking_effort=thinking_effort,
            effort_confidence=effort_confidence,
            latency_ms=res.latency_ms,
        )

    async def postflight(
        self,
        *,
        persona_text: str,
        recent_turns: Iterable[TurnRecord],
        spacetime_note: str,
        review_memories: Iterable[MemoryRecord],
        user_text: str,
        draft_reply: str,
        scope_type: str,
        has_web_search: bool = False,
        has_images: bool = False,
    ) -> PostflightDecision:
        """后置质检决策：校准 4 项风险概率 + 三态严重度分级（pass / patch / rewrite）。"""
        if not self.is_available() or not (draft_reply or "").strip():
            return PostflightDecision(used=False)

        mem_lines = [
            f"- [#{m.id}{' · 置顶' if m.pinned else ''}] {m.content}"
            for m in review_memories
        ]
        mem_block = "\n".join(mem_lines) if mem_lines else "（当前作用域暂无持久化记忆）"
        scope_desc = "主人私聊" if scope_type == "private" else "群聊"
        stale_instruction = (
            "主力模型本轮已调用联网搜索，草稿是否仍存在明显的事实/时效错误？"
            if has_web_search
            else "草稿是否可能因未调用联网搜索而出现时效过期、过时认知或编造外部事实的风险？"
        )
        questions = {
            "memory_conflict": {
                "type": "noul",
                "instructions": "大肥鱼草稿回复是否与长期记忆清单、最近对话或当前时空事实产生明确矛盾？",
            },
            "stale_risk": {
                "type": "noul",
                "instructions": stale_instruction,
            },
            "ai_slop": {
                "type": "noul",
                "instructions": (
                    "大肥鱼草稿回复是否存在明显机械 AI 腔、官僚模板说教、违规括号/星号动作旁白"
                    "或严重偏离大肥鱼口语人设？"
                ),
            },
            "off_topic": {
                "type": "noul",
                "instructions": (
                    "大肥鱼草稿回复是否严重答非所问、漏答核心诉求，或在群聊中泄露了私聊隔离边界？"
                ),
            },
            "severity": {
                "type": "choice",
                "instructions": "综合评估草稿回复应如何处理（目标是正常回复尽量直接 pass 放行）：",
                "criteria": {
                    "pass": "回复准确自然贴合人设，无明显硬伤，可直接发送",
                    "needs_revision": "存在记忆/上下文冲突、事实或时效错误、严重答非所问、违规括号旁白或明显 AI 腔，需要退回原主力模型修订一次",
                },
            },
        }
        input_text = (
            f"当前会话：{scope_desc} · 本轮已调用原生联网搜索：{'是' if has_web_search else '否'} · "
            f"已附原图：{'是' if has_images else '否'}\n"
            f"{spacetime_note}\n\n"
            "## 角色人设\n"
            f"{(persona_text or '').strip()[:900]}\n\n"
            "## 最近对话\n"
            f"{_format_recent_turns_brief(recent_turns)}\n\n"
            "## 本作用域长期记忆清单\n"
            f"{mem_block}\n\n"
            f"## 用户本轮消息（可能含语音同音错别字）\n{user_text}\n\n"
            f"## 大肥鱼草稿回复\n{draft_reply}"
        )
        res = await self.evaluate(input_text=input_text, questions=questions, timeout_sec=6.0)
        if res is None:
            return PostflightDecision(used=False, error=self.last_error)

        mem_conflict = _get_noul(res.answers, "memory_conflict")
        stale_risk = _get_noul(res.answers, "stale_risk")
        ai_slop = _get_noul(res.answers, "ai_slop")
        off_topic = _get_noul(res.answers, "off_topic")
        sev_choice, sev_conf, _probs = _get_choice(res.answers, "severity")

        p_revise = float(self.config.decision_rewrite_threshold)
        if (
            (sev_choice == "needs_revision" and sev_conf >= 0.62)
            or mem_conflict >= p_revise
            or ai_slop >= p_revise
            or off_topic >= p_revise
            or (stale_risk >= p_revise and not has_web_search)
        ):
            action = "rewrite"
        else:
            action = "pass"

        return PostflightDecision(
            used=True,
            action=action,
            memory_conflict=mem_conflict,
            stale_risk=stale_risk,
            ai_slop=ai_slop,
            off_topic=off_topic,
            severity_choice=sev_choice,
            severity_confidence=sev_conf,
            latency_ms=res.latency_ms,
        )
