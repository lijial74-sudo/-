"""记忆后台巡检。每个会话每轮只启动一类模型任务，互不占用对方的重试时间。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime_hub import RuntimeHub

logger = logging.getLogger(__name__)


class MemoryMaintenance:
    def __init__(self) -> None:
        self._retry_at: dict[tuple[str, str], float] = {}

    async def run_scope(self, hub: RuntimeHub, scope: dict, now: float) -> None:
        sk = scope["scope_key"]
        if not sk or hub.limiter.lock.locked():
            return
        store, cfg = hub.store, hub.config
        last = store.latest_turn_time(sk)
        idle = now - (last or scope["latest_at"])
        summary = store.get_session_summary(sk)
        idle_limit = max(1, cfg.compact_idle_minutes) * 60
        stage = "compact"

        def ready(name: str) -> bool:
            return now >= self._retry_at.get((sk, name), 0)

        try:
            warm_valid = (
                hub.context_prewarm.is_warm_window_valid(hub, sk, now_ts=now)
                if hasattr(hub, "context_prewarm")
                else False
            )
            if last and idle >= idle_limit and ready("compact"):
                cold = (cfg.backend == "agy_acp" and summary and not summary.cooled
                        and summary.window_started_at > 0
                        and now - summary.window_started_at >= cfg.window_max_age_hours * 3600)
                pending = store.count_turns_since(sk, summary.last_turn_id if summary else 0)
                # 私聊停在几句短对话时，也给细节一次事后提炼机会（仅在无有效热窗或已达换窗上限时，绝不因空闲强制摧毁有效热窗）。
                short = sk.startswith("private:") and sk != "private:sandbox" and pending > 0 and idle >= 6 * 3600
                if cold or (not warm_valid and (pending >= cfg.compact_min_new_turns or short)):
                    if cold:
                        result = await hub.compactor.cold_rollover_scope(hub, sk)
                    else:
                        result = await hub.compactor.compact_scope(hub, sk, force=short, reason="idle")
                    if result["ok"]:
                        hub._prompt_scopes.pop(sk, None)
                        if hasattr(hub, "context_prewarm"):
                            hub.context_prewarm.invalidate_scope(hub, sk, reason="maintenance_compaction")
                            await hub.context_prewarm.maybe_prewarm_scope(hub, sk, now_ts=now)
                    else:
                        self._retry_at[sk, stage] = now + 1800
                    return

            if cfg.consolidation_enabled and idle >= 300:
                stage = "consolidate"
                if ready(stage):
                    vol = store.scope_memory_volume(sk, exclude_pinned=True)
                    if ((vol["count"] >= cfg.consolidate_min_memories or vol["total_chars"] >= cfg.consolidate_min_chars)
                            and vol["new_since_last"] >= cfg.consolidate_min_delta):
                        result = await hub.consolidator.consolidate_scope(hub, sk, force=False)
                        self._after_scan(hub, sk, stage, now, result.get("logs_created", 0))
                        return
                stage = "dossier"
                if ready(stage) and store.list_subject_groups_for_dossier(sk, min_items=cfg.entity_dossier_min_items):
                    result = await hub.consolidator.distill_entity_dossiers(hub, sk, force=False, max_groups=1)
                    self._after_scan(hub, sk, stage, now, result.get("dossiers", 0))
                    return

            stage = "classify"
            if ready(stage) and await hub._maybe_auto_classify_scope(sk, now_ts=now, latest_turn_ts=last):
                hub._prompt_scopes.pop(sk, None)
                if hasattr(hub, "context_prewarm"):
                    hub.context_prewarm.invalidate_scope(hub, sk, reason="tier_classify")
                return

            stage = "notebook_learn"
            if ready(stage) and await hub.notebook_learner.maybe_auto_learn_scope(
                hub, sk, now_ts=now, idle_sec=idle,
            ):
                return

            stage = "diary_story"
            if ready(stage) and hasattr(hub, "diary_story") and await hub.diary_story.maybe_auto_generate_scope(
                hub, sk, now_ts=now, idle_sec=idle,
            ):
                return

            # 若该作用域当前已无有效热窗（如重启或容量耗尽后），空闲时执行本地预备（以及显式开启时的可选静默预读）
            if last and not warm_valid and hasattr(hub, "context_prewarm"):
                if not hub.context_prewarm.has_local_prep(sk) or cfg.window_silent_prewarm_enabled:
                    await hub.context_prewarm.maybe_prewarm_scope(hub, sk, now_ts=now)
        except Exception as err:
            # 模型忙或返回无效数据时留到下次，不能每两分钟反复消耗额度。
            self._retry_at[sk, stage] = now + 1800
            logger.warning("记忆维护 %s 稍后重试: %s", stage, type(err).__name__)

    def _after_scan(self, hub: RuntimeHub, sk: str, stage: str, now: float, changes: int) -> None:
        if changes:
            hub._prompt_scopes.pop(sk, None)
            if hasattr(hub, "context_prewarm"):
                hub.context_prewarm.invalidate_scope(hub, sk, reason=stage)
        else:
            # 没有可安全合并的内容时不产生整理日志，容量阈值仍会命中。
            self._retry_at[sk, stage] = now + 86400
