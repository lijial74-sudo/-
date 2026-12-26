"""智能动态模型路由、思考强度自适配与低额度省电策略引擎（纯逻辑、零副作用）。"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

from .backends.agy_acp import filter_and_sort_models, is_excluded_model, pool_key_for_model
from .guardrails import QuotaPool, QuotaSnapshot

VALID_DYNAMIC_MODES = ("fixed", "dual", "auto")
VALID_AUTO_STRATEGIES = ("balanced", "economy", "quality")  # 兼容旧配置读取，auto 模式统一执行均衡排班
VALID_EFFORT_TARGETS = ("low", "medium", "high", "xhigh", "keep")
_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")
_EFFORT_RANK = {"low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}

# 当 Decision 2 不可用或冷却时的 0ms 本地复杂度启发式兜底
_DEEP_TASK_RE = re.compile(
    r"(```|代码|写一个|实现一个|重构|架构|排查|报错|异常|堆栈|traceback|sql|regex|正则|算法|"
    r"性能分析|对比分析|方案设计|详细分析|深度分析|写一篇|帮我写|润色文章|翻译全文|数学证明|"
    r"推导|部署脚本|docker|systemd|nginx|caddy|kubernetes|python|typescript|javascript|kotlin|rust)"
    ,
    re.IGNORECASE,
)
_STANDARD_TASK_RE = re.compile(
    r"(怎么|如何|为什么|是什么|区别|推荐|帮我查|查一下|搜一下|多少|价格|天气|新闻|配置|设置|教程|步骤|解释|总结|\?|？)"
)


def split_model_effort(model_id: str) -> tuple[str, str]:
    """拆分模型 ID 的家族基名与思考强度后缀（例如 gemini-helium-medium -> ('gemini-helium', 'medium')）。"""
    clean = (model_id or "").strip()
    low = clean.lower()
    for suf in _EFFORT_SUFFIXES:
        token = f"-{suf}"
        if low.endswith(token) and len(clean) > len(token):
            return clean[: -len(token)], suf
    return clean, ""


def same_model_family(model_a: str, model_b: str) -> bool:
    """判断两个模型 ID 是否属于同一模型家族（仅思考档位不同）。"""
    fa, _ = split_model_effort(model_a)
    fb, _ = split_model_effort(model_b)
    return bool(fa and fb and fa.lower() == fb.lower())


def resolve_effort_variant(
    model_id: str,
    desired_effort: str,
    catalog: Mapping[str, str],
) -> str:
    """在同模型家族内解析最接近 desired_effort 的真实可用模型 ID（无匹配时安全保持原值）。"""
    clean = (model_id or "").strip()
    eff = (desired_effort or "keep").strip().lower()
    if not clean or eff == "keep" or eff not in _EFFORT_RANK:
        return clean

    family, cur_eff = split_model_effort(clean)
    if not cur_eff:
        return clean

    if not catalog:
        # 尚未取得账号目录时，不能猜测一个可能不存在的档位。
        return clean

    exact = f"{family}-{eff}"
    if exact in catalog and not is_excluded_model(exact, catalog.get(exact, "")):
        return exact

    # 收集同家族所有可用档位，按与目标档位距离最近择优
    family_variants: list[tuple[int, str]] = []
    fam_low = family.lower()
    for mid, label in catalog.items():
        if is_excluded_model(mid, label):
            continue
        f_i, e_i = split_model_effort(mid)
        if f_i.lower() == fam_low and e_i in _EFFORT_RANK:
            family_variants.append((_EFFORT_RANK[e_i], mid))
    if not family_variants:
        return clean

    want_rank = _EFFORT_RANK[eff]
    # 距离相同优先偏省电（更低 rank）
    family_variants.sort(key=lambda item: (abs(item[0] - want_rank), item[0]))
    return family_variants[0][1]


def step_down_effort_to_low(model_id: str, catalog: Mapping[str, str]) -> str:
    """将给定模型压低至同家族最低可用思考档位（优先 low）。"""
    return resolve_effort_variant(model_id, "low", catalog)


_HIGH_DIFFICULTY_RE = re.compile(
    r"(```|架构|重构|死锁|并发|race|竞态|内存泄漏|算法|证明|推导|底层原理|对比分析|方案设计|"
    r"深度分析|性能调优|安全审计|traceback|stack\s*trace|分布式|一致性|事务隔离|SQL优化)",
    re.IGNORECASE,
)


def classify_effort_heuristic(
    user_text: str,
    *,
    has_images: bool = False,
    need_web_search: bool = False,
    boost_on_media_search: bool = True,
) -> tuple[str, float]:
    """在已路由出模型等级后，独立评估本轮消息的思考难度（默认中度 medium，按难度调低 low 或调高 high）。"""
    clean = (user_text or "").strip()
    if not clean:
        return ("medium", 0.60) if (boost_on_media_search and has_images) else ("low", 0.72)

    q_marks = clean.count("?") + clean.count("？")
    multi_clause = len(re.findall(r"[，,。；;\n]", clean))
    # 明确高难多步推理 / 复杂代码排错 / 多重约束长需求 -> 调高思考强度
    if _HIGH_DIFFICULTY_RE.search(clean):
        return ("high", 0.84)
    if _DEEP_TASK_RE.search(clean) and (len(clean) >= 24 or multi_clause >= 1 or q_marks >= 1):
        return ("high", 0.78)
    if len(clean) >= 140 or (len(clean) >= 75 and (q_marks >= 2 or multi_clause >= 3)):
        return ("high", 0.74)

    # 极简寒暄/确认/短吐槽（无图、无联网、非复杂提问）-> 调低至 low
    if (
        len(clean) <= 18
        and not _DEEP_TASK_RE.search(clean)
        and not _STANDARD_TASK_RE.search(clean)
        and not (boost_on_media_search and (has_images or need_web_search))
    ):
        return ("low", 0.76)

    # 其余所有常规互动、带情节闲聊、普通问答或单步查资料 -> 保持中度基准 medium
    return ("medium", 0.68)


def classify_task_heuristic(
    text: str,
    *,
    has_images: bool = False,
    need_web_search: bool = False,
    boost_on_media_search: bool = True,
) -> tuple[str, float]:
    """当 Decision 2 不可用时的 0ms 复杂度启发式分类兜底，返回 (casual|standard|deep, confidence)。"""
    clean = (text or "").strip()
    if not clean:
        return ("standard", 0.65) if (has_images and boost_on_media_search) else ("casual", 0.80)

    if len(clean) >= 160 or _DEEP_TASK_RE.search(clean):
        return "deep", 0.78
    if need_web_search and boost_on_media_search:
        return "standard", 0.75
    if has_images and boost_on_media_search:
        return "standard", 0.72
    if len(clean) >= 48 or _STANDARD_TASK_RE.search(clean):
        return "standard", 0.70
    return "casual", 0.78


def _pool_min_remaining(quota_snap: QuotaSnapshot | None, pool_key: str) -> float | None:
    if quota_snap is None:
        return None
    pools = list(quota_snap.pools or ())
    for p in pools:
        if p.key == pool_key:
            return min(float(p.five_hour_remaining_pct), float(p.weekly_remaining_pct))
    if not pools:
        return min(float(quota_snap.five_hour_remaining_pct), float(quota_snap.weekly_remaining_pct))
    return None


def _abundant_other_pool(quota_snap: QuotaSnapshot | None, cur_pool: str, cur_pct: float) -> QuotaPool | None:
    if quota_snap is None or not quota_snap.pools:
        return None
    best: QuotaPool | None = None
    best_pct = -1.0
    for p in quota_snap.pools:
        if p.key == cur_pool:
            continue
        p_min = min(float(p.five_hour_remaining_pct), float(p.weekly_remaining_pct))
        if p_min >= max(35.0, cur_pct + 20.0) and p_min > best_pct:
            best = p
            best_pct = p_min
    return best


def _is_superseded_legacy_family(family_id: str, all_families: list[str]) -> bool:
    """识别已被新一代迭代退场的旧模型家族（如已有 Helium 时的 Hydrogen、已有 4.x/5.x 时的 3.x）。"""
    low = (family_id or "").lower()
    norm = re.sub(r"^gemini-\d+(?:[.-]\d+)?-", "gemini-", low)
    all_norms = [re.sub(r"^gemini-\d+(?:[.-]\d+)?-", "gemini-", f.lower()) for f in all_families]
    # Gemini Hydrogen 已被 Gemini Helium（或更新的现役多家族）迭代，不参与自动路由
    if norm == "gemini-hydrogen" and any(n != "gemini-hydrogen" for n in all_norms):
        return True
    # Gemini 3.x / 2.x 在账号已有 4.x / 5.x+ 时自动视作退场旧代
    m = re.match(r"^gemini-(\d+)(?:[.-](\d+))?-", low)
    if m:
        major = int(m.group(1))
        has_newer_major = any(
            (nm := re.match(r"^gemini-(\d+)(?:[.-](\d+))?-", f.lower())) is not None and int(nm.group(1)) > major
            for f in all_families
        )
        if has_newer_major and major <= 3:
            return True
    return False


def rank_active_families(
    catalog: Mapping[str, str],
    *,
    prefer_pool: str = "gemini",
) -> list[str]:
    """从实时账号目录动态提取并从高到低排列现役模型家族代表 ID（新模型上架/旧模型下架自动适配）。"""
    ordered = filter_and_sort_models(dict(catalog))
    valid_ids = list(ordered.keys())
    if not valid_ids:
        return []

    pooled = [mid for mid in valid_ids if pool_key_for_model(mid) == prefer_pool] if prefer_pool else valid_ids
    source_ids = pooled or (valid_ids if not prefer_pool else [])
    if not source_ids and prefer_pool:
        return []

    # 每个家族取 1 个代表 ID，保持从高到低的排序顺序
    family_reps: list[tuple[str, str]] = []
    seen: set[str] = set()
    for mid in source_ids:
        fam, _ = split_model_effort(mid)
        fam_key = fam.lower()
        if fam_key not in seen:
            seen.add(fam_key)
            family_reps.append((fam, mid))

    all_fams = [fam for fam, _ in family_reps]
    active = [mid for fam, mid in family_reps if not _is_superseded_legacy_family(fam, all_fams)]
    return active or [mid for _, mid in family_reps]


def resolve_auto_balanced_tiers(
    catalog: Mapping[str, str],
    *,
    base_model: str = "",
    prefer_pool: str = "gemini",
    default_effort: str = "medium",
) -> dict[str, str]:
    """基于实时目录自动计算均衡三档（casual / standard / deep），零硬编码锁死型号名称。

    - 3 个现役家族（如 Neon / Carbon / Helium）：deep=最高旗舰、standard=中段均衡、casual=最快轻量
    - 4+ 个现役家族（如未来新上 Gemini 5 Xenon）：deep=最新顶配[0]、standard=中段均衡[len//2]、casual=最快现役[-1]
    - 2 个现役家族（如某中段模型下架）：deep=旗舰[0]、standard=高速[-1]、casual=高速[-1]
    - 1 个现役家族：三档统一走该现役模型，靠动态思考强度调节快慢与深度
    """
    active = rank_active_families(catalog, prefer_pool=prefer_pool)
    if not active and prefer_pool:
        active = rank_active_families(catalog, prefer_pool="")
    if not active:
        fb = (base_model or "").strip()
        return {"casual": fb, "standard": fb, "deep": fb}

    deep_rep = active[0]
    casual_rep = active[-1]
    if len(active) >= 3:
        standard_rep = active[len(active) // 2]
    else:
        standard_rep = active[-1]

    eff = (default_effort or "medium").strip().lower()
    if eff not in _EFFORT_RANK:
        eff = "medium"
    return {
        "casual": resolve_effort_variant(casual_rep, eff, catalog),
        "standard": resolve_effort_variant(standard_rep, eff, catalog),
        "deep": resolve_effort_variant(deep_rep, eff, catalog),
    }


def _pick_auto_catalog_model(
    *,
    tier: str,
    base_model: str,
    catalog: Mapping[str, str],
    prefer_pool: str = "",
    strategy: str = "balanced",
    default_effort: str = "medium",
) -> str:
    """在全自动模式下按账号实时目录自动选型（支持新模型自动上位与旧模型下架无缝适应）。"""
    _ = strategy  # 自动模式统一采用最优均衡排班，保留入参向后兼容
    if prefer_pool:
        active = rank_active_families(catalog, prefer_pool=prefer_pool)
        if not active:
            return ""
        tiers = resolve_auto_balanced_tiers(
            catalog, base_model=base_model, prefer_pool=prefer_pool, default_effort=default_effort
        )
    else:
        tiers = resolve_auto_balanced_tiers(
            catalog, base_model=base_model, prefer_pool="gemini", default_effort=default_effort
        )
    clean_tier = tier if tier in ("casual", "standard", "deep") else "standard"
    return tiers.get(clean_tier) or base_model


@dataclass(slots=True)
class DynamicRoutePlan:
    """单轮动态模型路由与思考强度决策结果（用于调度执行与控制台可观测展示）。"""

    used: bool
    mode: str
    selected_model: str
    base_model: str
    task_level: str = "standard"  # casual | standard | deep
    confidence: float = 0.0
    source: str = "fixed"  # fixed | decision2 | heuristic
    effort_applied: str = ""
    quota_saver_triggered: bool = False
    quota_saver_detail: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "used": self.used,
            "mode": self.mode,
            "selected_model": self.selected_model,
            "base_model": self.base_model,
            "task_level": self.task_level,
            "confidence": round(self.confidence, 3),
            "source": self.source,
            "effort_applied": self.effort_applied,
            "quota_saver_triggered": self.quota_saver_triggered,
            "quota_saver_detail": self.quota_saver_detail,
            "reason": self.reason,
        }


def decide_dynamic_model(
    *,
    mode: str,
    base_model: str,
    catalog: Mapping[str, str],
    quota_snap: QuotaSnapshot | None,
    user_text: str,
    has_images: bool = False,
    need_web_search: bool = False,
    d2_used: bool = False,
    d2_complexity: str = "",
    d2_confidence: float = 0.0,
    d2_effort: str = "",
    d2_effort_confidence: float = 0.0,
    auto_strategy: str = "balanced",
    dynamic_effort_enabled: bool = True,
    deep_model: str = "",
    deep_threshold: float = 0.68,
    casual_effort: str = "low",
    standard_effort: str = "medium",
    deep_effort: str = "high",
    boost_on_media_search: bool = True,
    quota_saver_enabled: bool = False,
    quota_saver_threshold_pct: int = 20,
    quota_saver_cross_pool: bool = True,
    quota_saver_model: str = "",
    fallback_models: tuple[str, ...] = (),
) -> DynamicRoutePlan:
    """根据所选模式（fixed/dual/auto）、策略倾向、动态思考开关与双池实时配额，确定本轮最优模型与思考档位。"""
    clean_mode = (mode or "fixed").strip().lower()
    if clean_mode not in VALID_DYNAMIC_MODES:
        clean_mode = "fixed"
    # 自动模式下动态思考强度强制常开（不可关闭），且统一执行均衡排班
    effective_effort_enabled = True if clean_mode == "auto" else bool(dynamic_effort_enabled)
    clean_base = (base_model or "").strip()

    if clean_mode == "fixed" and not effective_effort_enabled and not quota_saver_enabled:
        return DynamicRoutePlan(
            used=False,
            mode="fixed",
            selected_model=clean_base,
            base_model=clean_base,
            task_level="standard",
            source="fixed",
            reason="",
        )

    # 1) 判定任务复杂度（dual / auto 始终分类；fixed 在开启动态思考时同样分类以自动调节同家族思考档位）
    need_complexity = clean_mode in ("dual", "auto") or effective_effort_enabled
    task_level = "standard"
    confidence = 1.0
    source = "fixed"
    if need_complexity:
        if d2_used and d2_complexity in ("casual", "standard", "deep"):
            source = "decision2"
            confidence = float(d2_confidence or 0.0)
            if d2_complexity == "deep" and confidence < float(deep_threshold):
                task_level = "standard"
            else:
                task_level = d2_complexity
        else:
            source = "heuristic"
            task_level, confidence = classify_task_heuristic(
                user_text,
                has_images=has_images,
                need_web_search=need_web_search,
                boost_on_media_search=boost_on_media_search,
            )
            if task_level == "deep" and confidence < float(deep_threshold):
                task_level = "standard"

        # 附带图片或触发联网查证时，保底至少使用 standard 档，避免被压成极简闲聊
        if boost_on_media_search and (has_images or need_web_search) and task_level == "casual":
            task_level = "standard"

    # 2) 按模式挑选基础候选模型
    chosen = clean_base
    clean_deep = (deep_model or "").strip()
    if clean_deep and catalog and clean_deep not in catalog:
        clean_deep = ""
    if clean_deep and is_excluded_model(clean_deep, catalog.get(clean_deep, "")):
        clean_deep = ""

    if clean_mode == "dual":
        if task_level == "deep" and clean_deep:
            chosen = clean_deep
        elif task_level == "deep":
            chosen = _pick_auto_catalog_model(
                tier="deep",
                base_model=clean_base,
                catalog=catalog,
                strategy="balanced",
                default_effort="medium",
            )
        else:
            chosen = clean_base
    elif clean_mode == "auto":
        # 全权智能调度：彻底去锚定，统一基于账号实时目录执行均衡三档排班（新模型上架/下架自动更新）
        chosen = _pick_auto_catalog_model(
            tier=task_level,
            base_model=clean_base,
            catalog=catalog,
            default_effort="medium",
        )

    # 3) 两阶段解耦：模型等级路由完成后，再根据本轮任务难度独立调整思考强度（自动模式下强制常开，不可关闭）
    effort_applied = ""
    effort_bucket = "medium"
    if effective_effort_enabled:
        if d2_used and d2_effort in ("low", "medium", "high"):
            e_conf = float(d2_effort_confidence or 0.0)
            if d2_effort == "high" and e_conf < float(deep_threshold):
                effort_bucket = "medium"
            else:
                effort_bucket = d2_effort
        else:
            # 未显式提供 d2_effort 时：结合本地难度启发式独立评估（短句闲聊降 Low、高难推理升 High、其余默认 Medium）
            h_eff, h_conf = classify_effort_heuristic(
                user_text,
                has_images=has_images,
                need_web_search=need_web_search,
                boost_on_media_search=boost_on_media_search,
            )
            if h_eff == "high" and h_conf < float(deep_threshold):
                h_eff = "medium"
            # 若 Decision 2 已判定路由等级但未单独返回 d2_effort：
            # - 高置信 deep 且有推理负载 -> 升至 high；
            # - 判定为 standard 或低置信 deep -> 保底中度 medium（避免因短句被误压成 low）；
            # - 判定为 casual 且极简短句 -> 降至 low，较长有内容的闲聊保中度 medium。
            if d2_used and d2_complexity == "deep" and float(d2_confidence or 0.0) >= float(deep_threshold):
                effort_bucket = "high" if (h_eff != "low" or len((user_text or "").strip()) >= 12) else "medium"
            elif d2_used and d2_complexity in ("standard", "deep"):
                effort_bucket = "high" if h_eff == "high" else "medium"
            elif d2_used and d2_complexity == "casual":
                effort_bucket = "low" if h_eff == "low" else "medium"
            else:
                effort_bucket = h_eff

        if boost_on_media_search and (has_images or need_web_search) and effort_bucket == "low":
            effort_bucket = "medium"

        target_eff_map = {
            "low": casual_effort,
            "medium": standard_effort,
            "high": deep_effort,
        }
        desired_eff = str(target_eff_map.get(effort_bucket) or "medium").strip().lower()
        if desired_eff != "keep":
            adjusted = resolve_effort_variant(chosen, desired_eff, catalog)
            if adjusted:
                chosen = adjusted
                _, effort_applied = split_model_effort(chosen)

    # 4) 低额度省电护栏（独立于路由模式生效：先压低思考档位至 Low，再按需切至省电模型/富余池）
    quota_saver_triggered = False
    quota_saver_detail = ""
    if quota_saver_enabled and quota_snap is not None:
        cur_pool = pool_key_for_model(chosen)
        cur_pct = _pool_min_remaining(quota_snap, cur_pool)
        threshold = max(5, min(50, int(quota_saver_threshold_pct)))
        if cur_pct is not None and cur_pct <= float(threshold):
            quota_saver_triggered = True
            # 阶梯 1：先将当前模型思考档位封顶压至 Low
            low_self = step_down_effort_to_low(chosen, catalog)
            chosen = low_self
            _, effort_applied = split_model_effort(chosen)
            effect = "压低思考档" if effort_applied == "low" else "保留最低可用档" if catalog else "等待模型目录"
            quota_saver_detail = f"{cur_pool}池仅剩{cur_pct:.0f}%→{effect}"

            # 阶梯 2：允许切换用户指定省电模型或借道余量充裕的另一模型池
            if quota_saver_cross_pool:
                clean_saver = (quota_saver_model or "").strip()
                if clean_saver and (not catalog or clean_saver in catalog) and not is_excluded_model(clean_saver, catalog.get(clean_saver, "")):
                    saver_pool = pool_key_for_model(clean_saver)
                    saver_pct = _pool_min_remaining(quota_snap, saver_pool)
                    if saver_pct is None or saver_pct > 0.0:
                        chosen = step_down_effort_to_low(clean_saver, catalog)
                        _, effort_applied = split_model_effort(chosen)
                        quota_saver_detail = f"{cur_pool}池仅剩{cur_pct:.0f}%→省电模型"
                else:
                    other = _abundant_other_pool(quota_snap, cur_pool, cur_pct)
                    if other is not None:
                        other_cand = ""
                        for fb in fallback_models:
                            fb_clean = (fb or "").strip()
                            if (
                                fb_clean
                                and pool_key_for_model(fb_clean) == other.key
                                and (not catalog or fb_clean in catalog)
                                and not is_excluded_model(fb_clean, catalog.get(fb_clean, ""))
                            ):
                                other_cand = fb_clean
                                break
                        if not other_cand and catalog:
                            other_cand = _pick_auto_catalog_model(
                                tier="casual",
                                base_model=clean_base,
                                catalog=catalog,
                                prefer_pool=other.key,
                            )
                        if other_cand and pool_key_for_model(other_cand) == other.key:
                            chosen = step_down_effort_to_low(other_cand, catalog)
                            _, effort_applied = split_model_effort(chosen)
                            other_min = min(other.five_hour_remaining_pct, other.weekly_remaining_pct)
                            quota_saver_detail = f"{cur_pool}池仅剩{cur_pct:.0f}%→借道{other.key}池({other_min:.0f}%)"

    level_cn = {"casual": "日常闲聊", "standard": "常规问答", "deep": "深度任务"}.get(task_level, task_level)
    src_cn = {"decision2": "D2", "heuristic": "规则", "fixed": "固定"}.get(source, source)
    reason_parts: list[str] = []
    if clean_mode in ("dual", "auto"):
        reason_parts.append(f"{src_cn}:{level_cn}({confidence:.2f})")
    if effective_effort_enabled and effort_applied:
        reason_parts.append(f"思考:{effort_applied}")
    if quota_saver_triggered and quota_saver_detail:
        reason_parts.append(f"省电:{quota_saver_detail}")
    reason = " · ".join(reason_parts)

    return DynamicRoutePlan(
        used=bool(clean_mode != "fixed" or effective_effort_enabled or quota_saver_triggered),
        mode=clean_mode,
        selected_model=chosen or clean_base,
        base_model=clean_base,
        task_level=task_level,
        confidence=confidence,
        source=source,
        effort_applied=effort_applied,
        quota_saver_triggered=quota_saver_triggered,
        quota_saver_detail=quota_saver_detail,
        reason=reason,
    )
