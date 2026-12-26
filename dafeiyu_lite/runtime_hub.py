"""运行时调度中心：统一管理后端热切换、人设备份回滚、表情包库与合规限流。"""

from __future__ import annotations

import asyncio
import base64
import datetime
import logging
import os
import re
import secrets
import statistics
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

from . import __version__
from .api_resilience import ApiCircuitBreaker
from .api_secrets import ApiSecretStore, VALID_GEMINI_PROVIDERS
from .backends import AgyAcpBackend, CodexAppServerBackend, LLMBackend, ReplyRequest
from .backends.agy_acp import filter_and_sort_models, is_excluded_model, pool_key_for_model
from .cognition import OwnerCognitionManager
from .companionship import (
    BRIDGE_KEYS, bound_scopes, calendar_note, calendar_snapshot, confirm_deployed, confirm_meeting, group_pair, initialize_dates,
    owner_in_scope, peer_context, peer_route, qq_push_authorized, record_meeting, update_dates, validate_settings_dates,
)
from .memory_cues import (
    clean_tags,
    detect_conflict_update,
    explicit_memory,
    has_new_detail,
    is_trivial_chitchat,
    memory_document,
    pack_memory_budget,
    safe_detail,
    wants_episode_detail,
)
from .life_engine import DafeiyuLifeEngine
from .memory_backup import (
    MemoryBackupManager,
    create_sqlite_hot_backup,
    export_memory_bundle,
    parse_backup_bytes,
    render_memory_markdown,
    restore_memory_bundle,
)
from .config import AppConfig, PACKAGE_ROOT, clamp_setting
from .decision_client import GeminiDecisionClient, PreflightDecision
from .dynamic_router import (
    DynamicRoutePlan,
    VALID_AUTO_STRATEGIES,
    VALID_DYNAMIC_MODES,
    VALID_EFFORT_TARGETS,
    decide_dynamic_model,
    resolve_auto_balanced_tiers,
)
from .embedding_client import GeminiEmbeddingClient, content_sha1
from .guardrails import QuotaSnapshot, RateLimiter
from .integrations import IntegrationContext, IntegrationHost, IntegrationManager
from .memory_lifecycle import ContextCompactor, MemoryConsolidator, pick_compaction_model
from .persona import _extract_json_object, build_delta_turn_prompt, build_turn_prompt, extract_mood_op, load_persona_text, load_reply_schema
from .post_review import PostReviewGateway, VALID_REVIEW_MODES
from .qq_media import image_extension
from .self_updater import SelfUpdater, UpdateSettings
from .spacetime import build_compact_spacetime_note, build_spacetime_note, get_spacetime_snapshot, validate_timezone
from .special_days import (
    SpecialDayRecord,
    extract_special_days_from_text,
    format_lunar_date,
    reply_mentions_special_day_greeting,
    resolve_today_special_days,
    upcoming_special_days,
)
from .sticker_seed import seed_stickers_from_manifest
from .stickers import STICKERS
from .storage import EpisodeRecord, LiteStore, MAX_MYTHOS_PER_SCOPE, StickerRecord, detail_query

logger = logging.getLogger(__name__)


CODEX_EFFORTS: list[str] = ["low", "medium", "high"]


@dataclass(slots=True)
class TurnMetric:
    """单次推理非敏感观测指标。"""

    ts: str
    channel: str
    scope_key: str
    backend: str
    model: str
    latency_ms: float
    sticker: str
    ok: bool
    note: str = ""
    memory_op: str = ""
    review_status: str = ""
    integrations_trace: tuple[dict, ...] = ()


class RuntimeHub:
    """dafeiyu-lite 核心运行时协调器（QQ 与 WebUI 共享同一状态）。"""

    def __init__(self, config: AppConfig | None = None, *, load_persisted: bool = True) -> None:
        self.config = config or AppConfig()
        if load_persisted:
            self.config.load_persisted_settings()
        self.config.ensure_dirs()
        self.store = LiteStore(self.config.db_path, media_window_sec=self.config.media_link_window_sec)
        try:
            seed_stickers_from_manifest(
                self.store,
                self.config.stickers_dir,
                self.config.stickers_manifest_path,
            )
        except Exception as err:
            logger.warning("启动导入表情包种子失败（已忽略，继续启动）: %s", err)
        self.limiter = RateLimiter(max_per_hour=self.config.max_requests_per_hour)
        self.schema = load_reply_schema(self.config.schema_path)
        self.backend: LLMBackend = self._build_backend(self.config.backend)
        self.post_reviewer = PostReviewGateway()
        self.decision_breaker = ApiCircuitBreaker("decision")
        self.embedding_breaker = ApiCircuitBreaker("embedding")
        self.decision_client = GeminiDecisionClient(self.config, breaker=self.decision_breaker)
        self.embedding_client = GeminiEmbeddingClient(self.config, breaker=self.embedding_breaker)
        self.agy_model_catalog: dict[str, str] = {}
        self._model_cooldowns: dict[str, tuple[float, str]] = {}
        self.qq_ready: bool = False
        self.last_quota: QuotaSnapshot | None = None
        self.metrics: deque[TurnMetric] = deque(maxlen=30)
        self._started = False
        self._startup_quota_retry_task: asyncio.Task[None] | None = None
        self._vector_sync_task: asyncio.Task[None] | None = None
        self._vector_sync_lock = asyncio.Lock()
        self.compactor = ContextCompactor()
        self.consolidator = MemoryConsolidator()
        self.cognition = OwnerCognitionManager(
            self.config.owner_profile_path,
            self.config.cognition_secrets_path,
            default_user_location=self.config.user_location_label,
            default_user_timezone=self.config.user_timezone,
            default_bot_location=self.config.bot_location_label,
            default_bot_timezone=self.config.bot_timezone,
        )
        self.life = DafeiyuLifeEngine(self.config.life_state_path)
        initialize_dates(self.store, self.get_user_now()[0])
        self._prompt_scopes: dict[str, str] = {}
        self.memory_backup = MemoryBackupManager(
            self.config.memory_backup_dir,
            max_auto_keep=int(self.config.memory_auto_backup_keep),
        )
        self.self_updater = SelfUpdater(
            app_root=PACKAGE_ROOT,
            runtime_dir=self.config.runtime_dir,
            webui_host=self.config.webui_host,
            webui_port=self.config.webui_port,
            llm_complete=self._run_self_update_llm,
        )
        self.integrations = IntegrationManager(
            self.config.integrations_config_path,
            self.config.integrations_secrets_path,
            plugins_dir=self.config.plugins_dir,
            extensions_local_dir=self.config.extensions_local_dir,
            catalog_url=self.config.extensions_catalog_url,
            host=IntegrationHost(
                get_user_location=lambda: self.cognition.get_public_user_location() or self.config.user_location_label,
                get_user_timezone=lambda: self.config.user_timezone,
                get_user_region_value=lambda: self.cognition.get_user_region_value(),
                get_user_coords=lambda: self.cognition.get_user_coords_for_weather(),
                get_bot_location=lambda: self.cognition.get_bot_location_label() or self.config.bot_location_label,
                get_bot_coords=lambda: self.cognition.get_bot_coords_for_weather(),
                is_bot_weather_enabled=lambda: self.cognition.is_bot_weather_enabled(),
                get_self_updater=lambda: self.self_updater,
            ),
        )
        self._last_integration_refresh: float = 0.0
        self._last_catalog_refresh: float = 0.0
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_task: asyncio.Task[None] | None = None
        self._compact_pending_tasks: dict[str, asyncio.Task[None]] = {}

    def _build_backend(self, name: str) -> LLMBackend:
        if name == "agy_acp":
            return AgyAcpBackend(self.config)
        if name == "codex_app_server":
            return CodexAppServerBackend(self.config)
        raise ValueError(f"不支持的后端类型: {name}")

    def current_model_label(self) -> str:
        if self.config.backend == "agy_acp":
            return self.config.agy_model
        if self.config.backend == "codex_app_server":
            return f"codex({self.config.codex_effort})"
        return "unknown"

    def available_backends(self) -> dict[str, dict]:
        if isinstance(self.backend, AgyAcpBackend) and self.backend.model_catalog:
            self.agy_model_catalog = filter_and_sort_models(self.backend.model_catalog)
        else:
            self.agy_model_catalog = filter_and_sort_models(self.agy_model_catalog)
        agy_models = list(self.agy_model_catalog) or [self.config.agy_model]
        return {
            "agy_acp": {
                "label": "Google AI Plan (agy acp)",
                "available": bool(self.config.agy_bin),
                "models": agy_models,
                "model_labels": self.agy_model_catalog,
                "current_model": self.config.agy_model,
            },
            "codex_app_server": {
                "label": "OpenAI GPT Plan (app-server)",
                "available": bool(self.config.codex_bin),
                "models": CODEX_EFFORTS,
                "current_model": self.config.codex_effort,
            },
        }

    def _cancel_startup_quota_retry(self) -> None:
        task = self._startup_quota_retry_task
        self._startup_quota_retry_task = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_startup_quota_retry(self, delays: tuple[float, ...] = (15.0, 45.0)) -> None:
        """启动预热查配额失败时，在系统空闲后后台自动补刷，避免控制台长时间无配额数据。"""
        if self._startup_quota_retry_task is not None and not self._startup_quota_retry_task.done():
            return

        async def _retry() -> None:
            try:
                for delay in delays:
                    if not self._started or self.last_quota is not None:
                        return
                    if delay > 0:
                        await asyncio.sleep(delay)
                    if not self._started or self.last_quota is not None:
                        return
                    # 若此时正在处理对话则避让，绝不与推理并发抢占内存
                    if self.limiter.lock.locked():
                        continue
                    try:
                        _, snap = await self.backend.check_quota(force=True)
                        self.last_quota = snap
                        print(f"Startup quota retry ok: {snap.raw_summary}", flush=True)
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:
                        print(
                            f"Startup quota retry deferred ({self.config.backend}): {type(err).__name__}: {err}",
                            flush=True,
                        )
            except asyncio.CancelledError:
                raise
            finally:
                self._startup_quota_retry_task = None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._startup_quota_retry_task = loop.create_task(_retry())

    async def start(self, *, warmup_backend: bool = False, quota_retry_delays: tuple[float, ...] = (15.0, 45.0)) -> None:
        if self._started:
            return
        self._started = True
        try:
            self.store.sync_special_days_from_memories()
        except Exception as err:
            logger.warning("启动同步记忆特殊日子跳过: %s", err)
        if warmup_backend:
            try:
                await self.backend.start()
            except Exception as err:
                print(f"Backend start deferred ({self.config.backend}): {err}", flush=True)
            try:
                _, snap = await self.backend.check_quota(force=True)
                self.last_quota = snap
            except Exception as err:
                print(f"Backend warmup deferred ({self.config.backend}): {err}", flush=True)
                self._schedule_startup_quota_retry(delays=quota_retry_delays)
            self._schedule_integration_refresh(delay_sec=2.0)
            self._start_lifecycle_watcher()

    def _schedule_integration_refresh(self, *, delay_sec: float = 2.0) -> None:
        """启动后异步预热已启用的第三方集成状态缓存，绝不阻塞启动。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                if not self._started:
                    return
                await self.integrations.refresh_ambient_caches()
                self._last_integration_refresh = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("启动预热第三方连接缓存跳过: %s", err)

        loop.create_task(_runner())

    async def close(self) -> None:
        self._started = False
        self._cancel_startup_quota_retry()
        if self._vector_sync_task is not None and not self._vector_sync_task.done():
            self._vector_sync_task.cancel()
            self._vector_sync_task = None
        if self._lifecycle_task is not None and not self._lifecycle_task.done():
            self._lifecycle_task.cancel()
            self._lifecycle_task = None
        for task in list(self._compact_pending_tasks.values()):
            if not task.done():
                task.cancel()
        self._compact_pending_tasks.clear()
        await self.backend.close()

    # ---------- 长寿命窗口生命周期、自动压缩与定期记忆整理 ----------

    def _start_lifecycle_watcher(self) -> None:
        if self._lifecycle_task is not None and not self._lifecycle_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _watcher() -> None:
            try:
                while self._started:
                    await asyncio.sleep(120.0)
                    if not self._started or self.limiter.lock.locked() or self._lifecycle_lock.locked():
                        continue
                    try:
                        await self._run_lifecycle_tick()
                    except Exception as err:
                        # 一次异常不应关闭后续每日备份、生活更新与记忆维护。
                        logger.warning("后台巡检本轮跳过: %s", type(err).__name__)
            except asyncio.CancelledError:
                raise
            finally:
                self._lifecycle_task = None

        self._lifecycle_task = loop.create_task(_watcher())

    async def _run_lifecycle_tick(self, *, now: float | None = None) -> None:
        """巡检各作用域：48h 空闲大换窗 -> 闲时热压缩提炼 -> 容量触发整理归纳 -> 72h 自动三级分级（全程避让聊天锁）。"""
        ts = time.time() if now is None else float(now)
        if (ts - self._last_integration_refresh) >= 900.0:
            self._last_integration_refresh = ts
            try:
                await self.integrations.refresh_ambient_caches()
            except Exception as err:
                logger.warning("后台刷新第三方集成缓存跳过: %s", err)
        if (ts - self._last_catalog_refresh) >= 21600.0 and isinstance(self.backend, AgyAcpBackend):
            if self._started and not self.limiter.lock.locked():
                self._last_catalog_refresh = ts
                try:
                    refreshed = await self.backend.refresh_catalog()
                    if refreshed:
                        self.agy_model_catalog = filter_and_sort_models(refreshed)
                except Exception as err:
                    logger.debug("后台刷新 ACP 模型目录跳过: %s", err)
        max_age_sec = max(1, int(self.config.window_max_age_hours)) * 3600.0
        idle_sec = max(1, int(self.config.compact_idle_minutes)) * 60.0
        async with self._lifecycle_lock:
            if not self._started or self.limiter.lock.locked():
                return
            await asyncio.to_thread(self.store.backfill_turn_details)
            # 跨后端通用任务不依赖 ACP 的窗口、额度和压缩策略。
            scopes = self.store.list_scopes() if self.config.backend == "agy_acp" else ()
            for sc in scopes:
                if not self._started or self.limiter.lock.locked():
                    return
                sk = str(sc.get("scope_key") or "").strip()
                if not sk:
                    continue
                latest_turn_ts = self.store.latest_turn_time(sk)
                summary = self.store.get_session_summary(sk)
                idle_elapsed = (ts - latest_turn_ts) if latest_turn_ts > 0 else 0.0
                win_start = summary.window_started_at if (summary and summary.window_started_at > 0) else 0.0
                win_age = (ts - win_start) if win_start > 0 else 0.0

                try:
                    # 1) 48h 空闲大换窗
                    if (
                        summary is not None
                        and not summary.cooled
                        and win_start > 0
                        and win_age >= max_age_sec
                        and idle_elapsed >= idle_sec
                    ):
                        await self.compactor.cold_rollover_scope(self, sk)
                        continue

                    # 2) 定时闲时热压缩（有足够新对话且静默超过 compact_idle_minutes）
                    last_tid = summary.last_turn_id if summary is not None else 0
                    new_cnt = self.store.count_turns_since(sk, last_tid)
                    if (
                        new_cnt >= int(self.config.compact_min_new_turns)
                        and idle_elapsed >= idle_sec
                    ):
                        await self.compactor.compact_scope(self, sk, force=False, reason="idle")
                        continue

                    # 3) 容量限额触发定期记忆整理归纳
                    if self.config.consolidation_enabled:
                        vol = self.store.scope_memory_volume(sk, exclude_pinned=True)
                        over_cap = (
                            vol["count"] >= int(self.config.consolidate_min_memories)
                            or vol["total_chars"] >= int(self.config.consolidate_min_chars)
                        )
                        if over_cap and vol["new_since_last"] >= int(self.config.consolidate_min_delta) and idle_elapsed >= 300.0:
                            await self.consolidator.consolidate_scope(self, sk, force=False)
                            continue
                        # 3.5) 闲时离线实体档案卡蒸馏（同 subject 积累 ≥ entity_dossier_min_items 条碎片自动压缩为 1 张高密度实体卡）
                        if idle_elapsed >= 300.0 and self.store.list_subject_groups_for_dossier(
                            sk, min_items=int(self.config.entity_dossier_min_items)
                        ):
                            await self.consolidator.distill_entity_dossiers(self, sk, force=False, max_groups=1)
                            continue

                    # 4) 72 小时周期全自动三级记忆巡检（从未分类或距上次巡检 ≥ 72h 且存在未锁定活跃记忆）
                    if await self._maybe_auto_classify_scope(sk, now_ts=ts, latest_turn_ts=latest_turn_ts):
                        continue
                except Exception as err:
                    logger.warning("会话生命周期维护跳过: %s", type(err).__name__)

            # 5) 定期空闲自动刷新「大肥鱼对你的印象」手账
            if self._started and not self.limiter.lock.locked() and self.cognition.is_impression_due(now=ts):
                try:
                    if any(self._collect_impression_sources()):
                        await self._generate_cognition_impression_unlocked()
                except Exception as err:
                    logger.warning("后台自动刷新大肥鱼印象跳过: %s", err)

            # 6) 推进驻地生活时钟并在空闲期每日轻量润色一次今日趣事与梦境
            if self._started:
                try:
                    lkw = self._life_context_kwargs()
                    self.life.tick(**lkw)
                    if not self.limiter.lock.locked() and self.life.claim_daily_enrichment(bot_tz=lkw["bot_tz"]):
                        await self._enrich_life_schedule_unlocked()
                except Exception as err:
                    logger.warning("后台推进大肥鱼生活日程跳过: %s", err)

            # 7) 每日自动备份 1 份紧凑记忆快照（默认仅保留最近 1~2 份，绝不挤占磁盘）
            if (
                self._started
                and self.config.memory_auto_backup_enabled
                and self.memory_backup.is_daily_auto_backup_due(tz_name=self.config.user_timezone)
            ):
                try:
                    self.memory_backup.set_max_auto_keep(int(self.config.memory_auto_backup_keep))
                    await asyncio.to_thread(
                        self.memory_backup.create_snapshot, self.store, kind="auto",
                        include_turns=False,
                        tz_name=self.config.user_timezone,
                    )
                except Exception as err:
                    logger.warning("后台每日自动备份记忆跳过: %s", err)

            # 8) GitHub 仓库自动同步拓展定时巡检（仅在用户主动安装并启用 repo_auto_updater 时执行）
            if self._started and not self.limiter.lock.locked():
                try:
                    await self._maybe_auto_check_repo_update(now_ts=ts)
                except Exception as err:
                    logger.warning("后台检查 GitHub 仓库自更新跳过: %s", err)

    async def _run_self_update_llm(self, prompt: str, purpose: str) -> tuple[str, str]:
        """复用现有主模型通道执行冲突融合、报错自修或更新摘要（零额外进程）。"""
        model_override = ""
        if self.config.backend == "agy_acp":
            primary = self.config.agy_model
            if purpose == "summarize":
                model_override = pick_compaction_model(primary, self.agy_model_catalog)
            else:
                # 冲突融合与报错自修优先选用目录里最强的推理模型档位
                tiers = resolve_auto_balanced_tiers(
                    self.agy_model_catalog,
                    fallback_model=primary,
                )
                deep_m = str(tiers.get("deep") or primary).strip()
                # 尝试升级到同族 high 思考档位以提升代码合并准确率
                base_fam = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", deep_m)
                if f"{base_fam}-high" in self.agy_model_catalog:
                    model_override = f"{base_fam}-high"
                elif deep_m in self.agy_model_catalog:
                    model_override = deep_m
                else:
                    model_override = primary
        timeout_sec = 30.0 if purpose == "summarize" else 120.0
        text, used_model, _lat, _usage = await self.backend.complete_text(
            scope_key=f"self_update:{purpose}",
            prompt_text=prompt,
            model_override=model_override,
            reset_scope=True,
            timeout_sec=timeout_sec,
        )
        return text, (used_model or model_override or self.current_model_label())

    def _get_self_updater_plugin_context(self) -> tuple[bool, bool, UpdateSettings]:
        """返回 `(installed, enabled, settings)`。"""
        installed = "repo_auto_updater" in self.integrations._services
        cfg = self.integrations.get_config("repo_auto_updater") if installed else {}
        enabled = bool(installed and cfg.get("enabled", False))
        secrets_map = self.integrations.secret_store.get_service("repo_auto_updater") if installed else {}
        return installed, enabled, UpdateSettings.from_plugin(cfg, secrets_map)

    async def _maybe_auto_check_repo_update(self, *, now_ts: float) -> bool:
        installed, enabled, settings = self._get_self_updater_plugin_context()
        if not installed or not enabled or settings.sync_mode == "manual":
            return False
        snap = self.self_updater.get_snapshot(settings)
        if snap.get("running"):
            return False
        interval_sec = max(1, int(settings.check_interval_hours)) * 3600.0
        last_chk = float(snap.get("last_checked_at") or 0.0)
        if last_chk > 0 and (now_ts - last_chk) < interval_sec:
            return False
        res = await self.self_updater.check_updates(settings)
        if not res.get("ok") or not res.get("has_update"):
            return True
        if settings.sync_mode == "auto":
            self.self_updater.start_background_update(settings, apply_deploy=True, trigger="auto_schedule")
        elif settings.sync_mode == "confirm":
            self.self_updater.start_background_update(settings, apply_deploy=False, trigger="auto_schedule")
        return True

    def get_self_updater_status(self) -> dict:
        installed, enabled, settings = self._get_self_updater_plugin_context()
        snap = self.self_updater.get_snapshot(settings)
        snap["installed"] = installed
        snap["enabled"] = enabled
        return snap

    async def check_self_updates(self) -> dict:
        installed, _enabled, settings = self._get_self_updater_plugin_context()
        if not installed:
            return {"ok": False, "error": "请先安装「GitHub 仓库自动同步与部署」拓展"}
        res = await self.self_updater.check_updates(settings)
        return {**res, "status": self.get_self_updater_status()}

    def trigger_self_update(self, *, apply_deploy: bool = True) -> dict:
        installed, _enabled, settings = self._get_self_updater_plugin_context()
        if not installed:
            return {"ok": False, "error": "请先安装「GitHub 仓库自动同步与部署」拓展"}
        res = self.self_updater.start_background_update(
            settings,
            apply_deploy=bool(apply_deploy),
            trigger="webui",
        )
        return {**res, "status": self.get_self_updater_status()}

    async def rollback_self_update(self, *, backup_name: str = "") -> dict:
        installed, _enabled, settings = self._get_self_updater_plugin_context()
        if not installed:
            return {"ok": False, "error": "请先安装「GitHub 仓库自动同步与部署」拓展"}
        res = await self.self_updater.rollback(settings, backup_name=backup_name)
        return {**res, "status": self.get_self_updater_status()}

    async def _maybe_auto_classify_scope(
        self,
        scope_key: str,
        *,
        now_ts: float | None = None,
        latest_turn_ts: float | None = None,
    ) -> bool:
        """若作用域从未分级或距上次分级已超过设定间隔（默认 72 小时），在空闲期自动执行一轮全自动三级分级。"""
        ts = time.time() if now_ts is None else float(now_ts)
        interval_sec = max(1, int(self.config.tier_classify_interval_hours)) * 3600.0
        last_cls_at = self.store.get_tier_classified_at(scope_key)
        if last_cls_at > 0 and (ts - last_cls_at) < interval_sec:
            return False
        unlocked_cnt = self.store.count_unlocked_memories(scope_key)
        if unlocked_cnt <= 0:
            if last_cls_at <= 0:
                self.store.set_tier_classified_at(scope_key, ts)
            return False
        lt = self.store.latest_turn_time(scope_key) if latest_turn_ts is None else float(latest_turn_ts)
        idle_elapsed = (ts - lt) if lt > 0 else 999999.0
        min_idle = 60.0 if last_cls_at <= 0 else 300.0
        if idle_elapsed < min_idle:
            return False
        res = await self.consolidator.classify_scope_memories(self, scope_key)
        logger.info(
            "自动三级记忆巡检完成 (%s): updated=%s mythos=%s overflow=%s opus=%s sonnet=%s locked=%s",
            scope_key,
            res.get("updated"),
            res.get("mythos"),
            res.get("mythos_overflow"),
            res.get("opus"),
            res.get("sonnet"),
            res.get("skipped_locked"),
        )
        return True

    async def run_due_tier_classifications_once(self, *, now_ts: float | None = None) -> list[dict]:
        """扫描所有作用域并对到期（未分级或超过 72h）的作用域执行一次自动分级（用于守护循环与单测）。"""
        ts = time.time() if now_ts is None else float(now_ts)
        results: list[dict] = []
        async with self.limiter.lock, self._lifecycle_lock:
            for sc in self.store.list_scopes():
                sk = str(sc.get("scope_key") or "").strip()
                if not sk:
                    continue
                ran = await self._maybe_auto_classify_scope(sk, now_ts=ts)
                if ran:
                    results.append({"scope_key": sk, "tier_counts": self.store.count_memories_by_tier(sk)})
        return results

    def schedule_scope_compaction(self, scope_key: str, *, delay_sec: float = 4.0, reason: str = "capacity") -> bool:
        """当窗口触达容量安全阀时错峰异步热压缩，不阻塞当轮回复。"""
        existing = self._compact_pending_tasks.get(scope_key)
        if existing is not None and not existing.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                if not self._started or self.limiter.lock.locked() or self._lifecycle_lock.locked():
                    return
                async with self._lifecycle_lock:
                    await self.compactor.compact_scope(self, scope_key, force=True, reason=reason)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("异步窗口压缩跳过: %s", type(err).__name__)
            finally:
                self._compact_pending_tasks.pop(scope_key, None)

        self._compact_pending_tasks[scope_key] = loop.create_task(_runner())
        return True

    # ---------- 记忆导出、服务端自动快照与安全导入还原 ----------

    def export_memories_data(
        self,
        *,
        scope_key: str = "",
        include_inactive: bool = True,
        include_turns: bool = False,
    ) -> dict:
        return export_memory_bundle(
            self.store,
            scope_key=scope_key,
            include_inactive=include_inactive,
            include_turns=include_turns,
            tz_name=self.config.user_timezone,
        )

    def render_memories_markdown(self, bundle: dict) -> str:
        return render_memory_markdown(bundle, tz_name=self.config.user_timezone)

    def create_sqlite_backup_file(self, dest_path: Path) -> int:
        return create_sqlite_hot_backup(self.config.db_path, dest_path)

    def get_memory_backups_status(self) -> dict:
        items = self.memory_backup.list_snapshots(tz_name=self.config.user_timezone)
        total_bytes = sum(int(it.get("size_bytes") or 0) for it in items)
        return {
            "auto_enabled": bool(self.config.memory_auto_backup_enabled),
            "auto_keep": int(self.config.memory_auto_backup_keep),
            "total_bytes": total_bytes,
            "items": items,
        }

    def create_memory_snapshot(
        self,
        *,
        kind: str = "manual",
        scope_key: str = "",
        include_turns: bool = False,
    ) -> dict:
        self.memory_backup.set_max_auto_keep(int(self.config.memory_auto_backup_keep))
        return self.memory_backup.create_snapshot(
            self.store,
            kind=kind,
            scope_key=scope_key,
            include_turns=include_turns,
            tz_name=self.config.user_timezone,
        )

    def update_memory_backup_settings(self, payload: dict) -> dict:
        if "auto_enabled" in payload:
            self.config.memory_auto_backup_enabled = bool(payload["auto_enabled"])
        if "auto_keep" in payload:
            keep = int(clamp_setting("memory_auto_backup_keep", int(payload["auto_keep"])))
            self.config.memory_auto_backup_keep = keep
            self.memory_backup.set_max_auto_keep(keep)
        self.config.save_persisted_settings()
        return self.get_memory_backups_status()

    def _restore_payload_safely(
        self,
        payload: dict,
        *,
        mode: str = "merge",
        target_scope: str = "",
        restore_turns: bool = False,
    ) -> dict:
        # 先校验模式和目标会话。无效导入不能挤掉真正用于回退的快照。
        pre_snap = {}

        def save_rollback() -> None:
            nonlocal pre_snap
            pre_snap = self.memory_backup.create_snapshot(
                self.store, kind="pre_restore",
                include_turns=bool(restore_turns and payload.get("turns")),
                tz_name=self.config.user_timezone,
            )

        res = restore_memory_bundle(
            self.store,
            payload,
            mode=mode,
            target_scope=target_scope,
            restore_turns=restore_turns,
            tz_name=self.config.user_timezone,
            before_restore=save_rollback,
        )
        if restore_turns and res.get("turns_imported"):
            initialize_dates(self.store, self.get_user_now()[0])
        self._prompt_scopes.clear()
        if res["mode"] == "replace" and set(bound_scopes()).intersection(res["scopes_touched"]):
            self.life.clear_group_hurt()
        res["pre_restore_backup"] = pre_snap.get("name", "")
        return res

    async def restore_memories(
        self, source: str | bytes, *, mode: str, target_scope: str, restore_turns: bool,
    ) -> dict:
        """上传和快照恢复共用一个写入边界，防止旧摘要或向量在替换后写回。"""
        restore = self.import_memories_from_bytes if isinstance(source, bytes) else self.restore_memory_from_snapshot
        # 向量补算可能等待外部请求，先等它完成再短暂占用聊天锁。
        async with self._vector_sync_lock, self.limiter.lock, self._lifecycle_lock:
            task = asyncio.create_task(asyncio.to_thread(
                restore, source, mode=mode, target_scope=target_scope, restore_turns=restore_turns,
            ))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # 断开网页不能终止已开始的 SQLite 线程，等它提交或回滚后再放行其他写入。
                await task
                raise
            finally:
                if task.done() and not task.cancelled() and task.exception() is None:
                    self.schedule_vector_sync(delay_sec=1.0)

    def import_memories_from_bytes(
        self,
        raw_bytes: bytes,
        *,
        mode: str = "merge",
        target_scope: str = "",
        restore_turns: bool = False,
    ) -> dict:
        payload = parse_backup_bytes(raw_bytes)
        return self._restore_payload_safely(
            payload,
            mode=mode,
            target_scope=target_scope,
            restore_turns=restore_turns,
        )

    def restore_memory_from_snapshot(
        self,
        name: str,
        *,
        mode: str = "merge",
        target_scope: str = "",
        restore_turns: bool = False,
    ) -> dict:
        payload = self.memory_backup.read_snapshot_payload(name)
        return self._restore_payload_safely(
            payload,
            mode=mode,
            target_scope=target_scope,
            restore_turns=restore_turns,
        )

    def get_memory_lifecycle_status(self, scope_key: str) -> dict:
        summary = self.store.get_session_summary(scope_key)
        vol = self.store.scope_memory_volume(scope_key, exclude_pinned=True)
        logs = self.store.list_consolidation_logs(scope_key, limit=25)
        last_tid = summary.last_turn_id if summary is not None else 0
        pending_turns = self.store.count_turns_since(scope_key, last_tid)
        sess_snap = self.backend.get_session_snapshot(scope_key)
        last_cls_at = self.store.get_tier_classified_at(scope_key)
        interval_h = max(1, int(self.config.tier_classify_interval_hours))
        next_due_in_sec = (
            0
            if last_cls_at <= 0
            else max(0, int(last_cls_at + interval_h * 3600.0 - time.time()))
        )
        return {
            "scope_key": scope_key,
            "tier_classification": {
                "last_classified_at": last_cls_at,
                "interval_hours": interval_h,
                "next_due_in_sec": next_due_in_sec,
                "unlocked_count": self.store.count_unlocked_memories(scope_key),
                "mythos_count": self.store.count_pinned_memories(scope_key, status="active"),
                "mythos_cap": MAX_MYTHOS_PER_SCOPE,
            },
            "window": {
                **sess_snap,
                "max_tokens": self.config.window_max_tokens,
                "max_turns": self.config.window_max_turns,
                "max_age_hours": self.config.window_max_age_hours,
                "incremental_enabled": self.config.incremental_window_enabled,
            },
            "summary": (
                {
                    "text": summary.summary,
                    "last_turn_id": summary.last_turn_id,
                    "turns_compacted": summary.turns_compacted,
                    "pending_turns": pending_turns,
                    "window_started_at": summary.window_started_at,
                    "compacted_at": summary.compacted_at,
                    "cooled": summary.cooled,
                }
                if summary is not None
                else {
                    "text": "",
                    "last_turn_id": 0,
                    "turns_compacted": 0,
                    "pending_turns": pending_turns,
                    "window_started_at": 0.0,
                    "compacted_at": 0.0,
                    "cooled": False,
                }
            ),
            "volume": {
                **vol,
                "min_memories": self.config.consolidate_min_memories,
                "min_chars": self.config.consolidate_min_chars,
                "min_delta": self.config.consolidate_min_delta,
                "consolidation_enabled": self.config.consolidation_enabled,
                "consolidation_model": self.config.consolidation_model,
            },
            "logs": [
                {
                    "id": lg.id,
                    "action": lg.action,
                    "source_ids": list(lg.source_ids),
                    "new_memory_id": lg.new_memory_id,
                    "reason": lg.reason,
                    "reverted": lg.reverted,
                    "created_at": lg.created_at,
                }
                for lg in logs
            ],
            "graph_and_dossiers": {
                **self.store.get_memory_graph_stats(scope_key, top_entities=12),
                "ready_groups": [
                    {
                        "subject": subj,
                        "count": len(items),
                        "chars": sum(len(m.content) for m in items),
                    }
                    for subj, items in self.store.list_subject_groups_for_dossier(
                        scope_key,
                        min_items=int(self.config.entity_dossier_min_items),
                    )[:8]
                ],
                "budget_chars": int(self.config.memory_prompt_char_budget),
                "dossier_min_items": int(self.config.entity_dossier_min_items),
            },
        }

    async def trigger_scope_compaction(self, scope_key: str) -> dict:
        async with self.limiter.lock, self._lifecycle_lock:
            res = await self.compactor.compact_scope(self, scope_key, force=True, reason="manual")
            return {**res, "lifecycle": self.get_memory_lifecycle_status(scope_key)}

    async def trigger_scope_consolidation(self, scope_key: str) -> dict:
        async with self.limiter.lock, self._lifecycle_lock:
            res = await self.consolidator.consolidate_scope(self, scope_key, force=True)
            return {**res, "lifecycle": self.get_memory_lifecycle_status(scope_key)}

    async def trigger_scope_dossier_distill(self, scope_key: str) -> dict:
        async with self.limiter.lock, self._lifecycle_lock:
            res = await self.consolidator.distill_entity_dossiers(self, scope_key, force=True, max_groups=3)
            return {**res, "lifecycle": self.get_memory_lifecycle_status(scope_key)}

    def trigger_memory_graph_backfill(self, scope_key: str) -> dict:
        rebuilt = self.store.backfill_memory_graph()
        return {"ok": True, "rebuilt": rebuilt, "lifecycle": self.get_memory_lifecycle_status(scope_key)}

    async def trigger_scope_tier_classification(self, scope_key: str) -> dict:
        async with self.limiter.lock, self._lifecycle_lock:
            res = await self.consolidator.classify_scope_memories(self, scope_key)
            return {
                **res,
                "tier_counts": self.store.count_memories_by_tier(scope_key),
                "lifecycle": self.get_memory_lifecycle_status(scope_key),
            }

    def revert_consolidation(self, scope_key: str, log_id: int) -> dict:
        ok = self.store.revert_consolidation_log(scope_key, int(log_id))
        if ok:
            self.schedule_vector_sync(delay_sec=0.5)
        return {"ok": ok, "lifecycle": self.get_memory_lifecycle_status(scope_key)}

    # ---------- 多模态向量索引同步与熔断状态 ----------

    def get_vector_status(self) -> dict:
        stats = self.store.get_vector_index_stats(
            model=self.embedding_client.model,
            dim=self.embedding_client.dim,
        )
        return {
            **stats,
            "embedding_enabled": self.config.embedding_enabled,
            "embedding_available": self.embedding_client.is_available(),
            "episode_recall_enabled": self.config.episode_recall_enabled,
            "sticker_vector_enabled": self.config.sticker_vector_enabled,
            "api_failover_enabled": self.config.api_failover_enabled,
            "embedding_breaker": self.embedding_breaker.status_dict(),
            "decision_breaker": self.decision_breaker.status_dict(),
        }

    async def sync_vectors_once(
        self,
        *,
        force: bool = False,
        max_memories: int = 80,
        max_episodes: int = 80,
        max_stickers: int = 40,
    ) -> dict:
        """幂等切片历史情景并分批补算缺失的记忆 / 情景 / 表情包向量（熔断时立即止损）。"""
        t0 = time.perf_counter()
        async with self._vector_sync_lock:
            episodes_created = 0
            for sc in self.store.list_scopes():
                sk = str(sc.get("scope_key") or "").strip()
                if not sk:
                    continue
                episodes_created += await asyncio.to_thread(
                    self.store.sync_turn_episodes,
                    sk,
                    topic_gap_sec=self.config.turn_topic_gap_sec,
                    exclude_recent_turns=self.config.max_turns,
                )

            mem_done = 0
            ep_done = 0
            stk_done = 0
            model = self.embedding_client.model
            dim = self.embedding_client.dim

            if self.embedding_client.is_available() and self.embedding_breaker.allow_request():
                # 1) 补算长期记忆向量
                missing_mems = self.store.list_memories_missing_vector(
                    model=model, dim=dim, limit=max_memories, force=force
                )
                if missing_mems:
                    texts = [self.store.memory_embed_text(m) for m in missing_mems]
                    vecs = await self.embedding_client.embed_texts_batch(
                        texts, task_type="RETRIEVAL_DOCUMENT", batch_size=20
                    )
                    for m, txt, vec in zip(missing_mems, texts, vecs):
                        if vec is not None:
                            self.store.upsert_memory_vector(
                                m.id,
                                model=model,
                                dim=len(vec),
                                content_hash=content_sha1(txt),
                                vec=vec,
                            )
                            mem_done += 1

                # 2) 补算历史情景切片向量
                if self.embedding_breaker.allow_request():
                    missing_eps = self.store.list_episodes_missing_vector(
                        model=model, dim=dim, limit=max_episodes, force=force
                    )
                    if missing_eps:
                        texts = [ep.content for ep in missing_eps]
                        vecs = await self.embedding_client.embed_texts_batch(
                            texts, task_type="RETRIEVAL_DOCUMENT", batch_size=20
                        )
                        for ep, vec in zip(missing_eps, vecs):
                            if vec is not None:
                                self.store.upsert_episode_vector(
                                    ep.id,
                                    model=model,
                                    dim=len(vec),
                                    vec=vec,
                                )
                                ep_done += 1

                # 3) 补算表情包多模态（图+文）向量；单张文件超限或异常自动降级纯文本
                if self.embedding_breaker.allow_request():
                    missing_stks = self.store.list_stickers_missing_vector(
                        model=model, dim=dim, limit=max_stickers, force=force
                    )
                    for stk in missing_stks:
                        if not self.embedding_breaker.allow_request():
                            break
                        embed_txt = self.store.sticker_embed_text(stk)
                        cur_hash = content_sha1(f"{stk.file_name}|{embed_txt}")
                        img_path = self.config.stickers_dir / stk.file_name
                        img_tuple: tuple[Path, ...] = (img_path,) if img_path.is_file() else ()
                        res = await self.embedding_client.embed_content(
                            text=embed_txt,
                            image_paths=img_tuple,
                            task_type="RETRIEVAL_DOCUMENT",
                            timeout_sec=10.0,
                        )
                        has_image = bool(img_tuple and res.used and res.vector is not None)
                        # 若带图失败且并非熔断冷却，降级纯文本再试一次
                        if (not res.used or res.vector is None) and img_tuple and not res.skipped_by_breaker and self.embedding_breaker.allow_request():
                            res = await self.embedding_client.embed_content(
                                text=embed_txt,
                                task_type="RETRIEVAL_DOCUMENT",
                                timeout_sec=8.0,
                            )
                            has_image = False
                        if res.used and res.vector is not None:
                            self.store.upsert_sticker_vector(
                                stk.id,
                                model=model,
                                dim=len(res.vector),
                                content_hash=cur_hash,
                                has_image=has_image,
                                vec=res.vector,
                            )
                            stk_done += 1

            return {
                "episodes_created": episodes_created,
                "memories_updated": mem_done,
                "episodes_updated": ep_done,
                "stickers_updated": stk_done,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "status": self.get_vector_status(),
            }

    def schedule_vector_sync(self, *, delay_sec: float = 3.0) -> bool:
        """在推理空档期防抖调度后台向量补算，绝不阻塞当前对话回复。"""
        if self._vector_sync_task is not None and not self._vector_sync_task.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                if self.limiter.lock.locked():
                    return
                await self.sync_vectors_once(force=False, max_memories=40, max_episodes=40, max_stickers=15)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("后台向量增量同步失败（已忽略）: %s", err)
            finally:
                self._vector_sync_task = None

        self._vector_sync_task = loop.create_task(_runner())
        return True

    async def switch_backend(self, backend_name: str, model_or_effort: str = "") -> dict:
        """在运行时热切换后端或模型，并持久化到 settings.json。"""
        if backend_name not in ("agy_acp", "codex_app_server"):
            raise ValueError(f"未知后端: {backend_name}")
        async with self.limiter.lock:
            old_backend = self.backend
            old_name = self.config.backend
            old_agy = self.config.agy_model
            old_codex = self.config.codex_effort

            self.config.backend = backend_name
            val = model_or_effort.strip()
            if val:
                if backend_name == "agy_acp":
                    self.config.agy_model = val
                elif backend_name == "codex_app_server":
                    self.config.codex_effort = val

            new_backend = self._build_backend(backend_name)
            try:
                await new_backend.start()
                _, snap = await new_backend.check_quota(force=True)
                self.config.save_persisted_settings()
            except Exception:
                # 切换失败时回滚配置
                self.config.backend = old_name
                self.config.agy_model = old_agy
                self.config.codex_effort = old_codex
                await new_backend.close()
                raise
            self.backend = new_backend
            self.last_quota = snap
            self._model_cooldowns.clear()
            await old_backend.close()
            return self.get_status_snapshot()

    async def refresh_quota(self) -> QuotaSnapshot:
        async with self.limiter.lock:
            _, snap = await self.backend.check_quota(force=True)
            self.last_quota = snap
            if isinstance(self.backend, AgyAcpBackend):
                try:
                    refreshed = await self.backend.refresh_catalog()
                    if refreshed:
                        self.agy_model_catalog = filter_and_sort_models(refreshed)
                        self._last_catalog_refresh = time.time()
                except Exception:
                    pass
            return snap

    async def reset_sessions(self, scope_key: str = "") -> None:
        async with self.limiter.lock:
            if scope_key:
                await self.backend.reset_scope(scope_key)
                await self.backend.reset_scope(f"review:{scope_key}")
            else:
                await self.backend.close()
                await self.backend.start()

    # ---------- 人设管理（热加载 + 备份回滚） ----------

    def get_persona(self) -> str:
        return load_persona_text(self.config.persona_path)

    def list_persona_backups(self) -> list[dict]:
        self.config.ensure_dirs()
        files = sorted(
            self.config.persona_backup_dir.glob("persona_*.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return [
            {
                "name": f.name,
                "bytes": f.stat().st_size,
                "mtime": datetime.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            }
            for f in files[:20]
        ]

    def save_persona(self, new_text: str) -> dict:
        clean = new_text.strip()
        if not clean:
            raise ValueError("人设内容不能为空")
        self.config.ensure_dirs()
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = self.config.persona_backup_dir / f"persona_{ts}.md"
        if self.config.persona_path.is_file():
            backup_path.write_text(self.config.persona_path.read_text(encoding="utf-8"), encoding="utf-8")
        self.config.persona_path.write_text(clean + "\n", encoding="utf-8")
        return {
            "bytes": len((clean + "\n").encode("utf-8")),
            "chars": len(clean),
            "backup": backup_path.name,
        }

    def rollback_persona(self, backup_name: str) -> str:
        clean_name = Path(backup_name).name
        if clean_name != backup_name or not clean_name.endswith(".md"):
            raise ValueError("非法备份文件名")
        src = self.config.persona_backup_dir / clean_name
        if not src.is_file():
            raise FileNotFoundError(f"未找到人设备份: {clean_name}")
        content = src.read_text(encoding="utf-8")
        self.save_persona(content)
        return content

    # ---------- 护栏与合规校验 ----------

    def check_tos_sender_allowed(
        self,
        *,
        scope_type: str,
        sender_id: str,
        owner_private_openid: str,
        owner_group_openid: str,
    ) -> tuple[bool, str]:
        """严格个人订阅合规检查：防止个人订阅被第三方用户共享消费。"""
        if not sender_id:
            return False, "发送者标识为空"
        if scope_type == "private":
            if owner_private_openid and sender_id == owner_private_openid:
                return True, "私聊主人验证通过"
            return False, "strict_tos_mode 仅响应已绑定主人私聊"

        if scope_type != "group":
            return False, f"不支持的作用域类型: {scope_type}"
        if self.config.strict_tos_mode:
            if not owner_group_openid or sender_id != owner_group_openid:
                return False, "strict_tos_mode 仅响应群内主人本人的 @"
            return True, "群聊主人验证通过"
        return True, "已放开白名单群内群友 @"

    def update_guardrails(self, payload: dict) -> dict:
        decision_model = str(payload.get("decision_model") or "").strip()
        if (decision_model and decision_model != self.config.decision_model
                and not re.fullmatch(r"gemini-decision-[a-zA-Z0-9.-]{1,60}", decision_model)):
            raise ValueError("请填写决策模型名称，例如 gemini-decision-1")
        if "strict_tos_mode" in payload:
            self.config.strict_tos_mode = bool(payload["strict_tos_mode"])
            if self.config.strict_tos_mode:
                self.life.clear_group_hurt()
        if "max_requests_per_hour" in payload:
            val = clamp_setting("max_requests_per_hour", int(payload["max_requests_per_hour"]))
            self.config.max_requests_per_hour = val
            self.limiter.max_per_hour = val
        if "max_turns" in payload:
            self.config.max_turns = clamp_setting("max_turns", int(payload["max_turns"]))
        if "top_k_memories" in payload:
            self.config.top_k_memories = clamp_setting("top_k_memories", int(payload["top_k_memories"]))
        if "media_link_window_sec" in payload:
            self.config.media_link_window_sec = clamp_setting("media_link_window_sec", int(payload["media_link_window_sec"]))
            self.store.media_window_sec = self.config.media_link_window_sec
        if "max_sticker_candidates" in payload:
            self.config.max_sticker_candidates = clamp_setting("max_sticker_candidates", int(payload["max_sticker_candidates"]))
        if "sticker_min_gap_turns" in payload:
            self.config.sticker_min_gap_turns = clamp_setting("sticker_min_gap_turns", int(payload["sticker_min_gap_turns"]))
        if "model_cooldown_sec" in payload:
            self.config.model_cooldown_sec = clamp_setting("model_cooldown_sec", int(payload["model_cooldown_sec"]))
        if "owner_name" in payload:
            name = str(payload.get("owner_name") or "").strip()[:40]
            self.cognition.update_profile({"owner": {"nickname": name}})
            self.config.owner_name = name or os.getenv("DAFEIYU_OWNER_NAME", "").strip()[:40] or "主人"
        if "bot_location_label" in payload:
            val = str(payload.get("bot_location_label") or "").strip()
            if not val:
                raise ValueError("机器人所在地点不能为空")
            self.config.bot_location_label = val[:80]
        if "bot_timezone" in payload:
            self.config.bot_timezone = validate_timezone(str(payload.get("bot_timezone") or ""))
        if "user_location_label" in payload:
            val = str(payload.get("user_location_label") or "").strip()
            if not val:
                raise ValueError("群友所在地点不能为空")
            self.config.user_location_label = val[:80]
        if "user_timezone" in payload:
            self.config.user_timezone = validate_timezone(str(payload.get("user_timezone") or ""))
        if "post_review_mode" in payload:
            mode = str(payload.get("post_review_mode") or "").strip().lower()
            if mode not in VALID_REVIEW_MODES:
                raise ValueError(f"无效的后置质检模式: {mode}")
            self.config.post_review_mode = mode
        if "decision_enabled" in payload:
            self.config.decision_enabled = bool(payload["decision_enabled"])
        if decision_model and decision_model != self.config.decision_model:
            self.config.decision_model = decision_model
            self.decision_breaker.record_success()
        if "decision_memory_rerank" in payload:
            self.config.decision_memory_rerank = bool(payload["decision_memory_rerank"])
        for field_name in ("decision_rewrite_threshold", "web_search_threshold"):
            if field_name in payload:
                setattr(self.config, field_name, round(clamp_setting(field_name, float(payload[field_name])), 3))
        if "web_search_enabled" in payload:
            self.config.web_search_enabled = bool(payload["web_search_enabled"])
        if "embedding_enabled" in payload:
            self.config.embedding_enabled = bool(payload["embedding_enabled"])
        if "embedding_model" in payload:
            val = str(payload.get("embedding_model") or "").strip().removeprefix("models/")
            if val:
                self.config.embedding_model = val[:80]
        if "embedding_dim" in payload:
            self.config.embedding_dim = clamp_setting("embedding_dim", int(payload["embedding_dim"]))
        if "episode_recall_enabled" in payload:
            self.config.episode_recall_enabled = bool(payload["episode_recall_enabled"])
        if "sticker_vector_enabled" in payload:
            self.config.sticker_vector_enabled = bool(payload["sticker_vector_enabled"])
        if "api_failover_enabled" in payload:
            self.config.api_failover_enabled = bool(payload["api_failover_enabled"])
        for field_name in ("episode_min_score", "memory_dedup_threshold"):
            if field_name in payload:
                setattr(self.config, field_name, round(clamp_setting(field_name, float(payload[field_name])), 3))
        if "incremental_window_enabled" in payload:
            self.config.incremental_window_enabled = bool(payload["incremental_window_enabled"])
        if "window_max_tokens" in payload:
            self.config.window_max_tokens = clamp_setting("window_max_tokens", int(payload["window_max_tokens"]))
        if "window_max_turns" in payload:
            self.config.window_max_turns = clamp_setting("window_max_turns", int(payload["window_max_turns"]))
        if "window_max_age_hours" in payload:
            self.config.window_max_age_hours = clamp_setting("window_max_age_hours", int(payload["window_max_age_hours"]))
        if "compact_idle_minutes" in payload:
            self.config.compact_idle_minutes = clamp_setting("compact_idle_minutes", int(payload["compact_idle_minutes"]))
        if "compact_min_new_turns" in payload:
            self.config.compact_min_new_turns = clamp_setting("compact_min_new_turns", int(payload["compact_min_new_turns"]))
        if "consolidation_enabled" in payload:
            self.config.consolidation_enabled = bool(payload["consolidation_enabled"])
        if "consolidate_min_memories" in payload:
            self.config.consolidate_min_memories = clamp_setting("consolidate_min_memories", int(payload["consolidate_min_memories"]))
        if "consolidate_min_chars" in payload:
            self.config.consolidate_min_chars = clamp_setting("consolidate_min_chars", int(payload["consolidate_min_chars"]))
        if "consolidate_min_delta" in payload:
            self.config.consolidate_min_delta = clamp_setting("consolidate_min_delta", int(payload["consolidate_min_delta"]))
        if "consolidation_model" in payload:
            self.config.consolidation_model = str(payload.get("consolidation_model") or "").strip()[:80]
        if "proactive_festival_enabled" in payload:
            self.config.proactive_festival_enabled = bool(payload["proactive_festival_enabled"])
        if "proactive_festival_hour" in payload:
            self.config.proactive_festival_hour = clamp_setting("proactive_festival_hour", int(payload["proactive_festival_hour"]))
        self.config.save_persisted_settings()
        self.cognition.sync_from_config(
            user_location=self.config.user_location_label,
            user_timezone=self.config.user_timezone,
            bot_location=self.config.bot_location_label,
            bot_timezone=self.config.bot_timezone,
        )
        self._prompt_scopes.clear()
        return self.get_guardrails()

    # ---------- 主人认知、性格调教、双渠道地图与手账印象 ----------

    def _get_dual_weather_snapshot(self) -> dict:
        svc = self.integrations._services.get("weather")
        if svc is None:
            return {"installed": False, "enabled": False, "owner": None, "bot": None}
        cfg = self.integrations.get_config("weather")
        snap = {"owner": None, "bot": None}
        if hasattr(svc, "get_dual_weather_snapshot"):
            try:
                snap = svc.get_dual_weather_snapshot(cfg)
            except Exception:
                snap = {"owner": None, "bot": None}
        else:
            cached = svc.get_cached_ambient(cfg)
            if cached:
                snap = {"owner": {"summary": cached}, "bot": None}
        return {
            "installed": True,
            "enabled": bool(cfg.get("enabled", False)),
            "city": str(cfg.get("city") or ""),
            "sync_mode": str(cfg.get("city") or "") == "__sync_spacetime__",
            "owner": snap.get("owner"),
            "bot": snap.get("bot"),
        }

    def console_scopes(self) -> list[dict]:
        """新部署尚未聊天时也让配置落入已绑定的会话，私聊优先。"""
        scopes = self.store.list_scopes()
        private, group = bound_scopes()
        keys = {sc["scope_key"] for sc in scopes}
        for key in (private, group):
            if key and key not in keys:
                scopes.append({"scope_key": key, "memories": 0, "turns": 0,
                               "learned_memories": 0, "latest_at": 0})
        if private:
            scopes.sort(key=lambda sc: sc["scope_key"] != private)
        return scopes

    def _collect_impression_sources(self) -> tuple[list, list]:
        # 长期印象可能被再次注入主人私聊。群友、试聊和旧账号不能经这条旁路变成主人画像。
        private, _ = bound_scopes()
        if not private:
            candidates = [sc["scope_key"] for sc in self.store.list_scopes()
                          if sc["scope_key"].startswith("private:") and sc["scope_key"] != "private:sandbox"]
            if len(candidates) != 1:
                return [], []
            private = candidates[0]
        pinned = self.store.list_pinned_memories(private, limit=12)
        active = self.store.list_memories(private, status="active")[:24]
        mems = list({m.id: m for m in [*pinned, *active] if safe_detail(m.content)}.values())[:28]
        turns = [t for t in self.store.recent_turns(private, limit=16)
                 if not t.exclude_recall and t.sender_id != "webui_owner" and safe_detail(t.content)]
        return mems, turns

    def get_owner_display_name(self) -> str:
        """返回动态配置的主人显示名（优先「认知与印象」昵称，其次环境变量/settings，默认「主人」）。"""
        return self.cognition.get_owner_display_name(fallback=self.config.owner_name)

    def get_owner_private_label(self) -> str:
        """返回私聊记录展示用标签（如「某昵称（主人）」，未自定义时直接显示「主人」）。"""
        name = self.get_owner_display_name()
        return f"{name}（主人）" if name and name != "主人" else "主人"

    def get_default_group_name(self) -> str:
        """返回动态配置的默认群聊显示名。"""
        return os.environ.get("QQ_GROUP_NAME", "").strip() or "默认群聊"

    def _life_context_kwargs(self) -> dict[str, str]:
        prof = self.cognition.get_profile()
        bot_info = prof.get("bot") or {}
        w_snap = self._get_dual_weather_snapshot()
        return {
            "bot_tz": str(bot_info.get("timezone") or self.config.bot_timezone or "Asia/Shanghai"),
            "bot_location": str(bot_info.get("location_label") or self.config.bot_location_label or "云端海屿"),
            "bot_weather": str(w_snap.get("bot_weather") or ""),
        }

    def _prompt_location(self, scope_type: str) -> str:
        if scope_type == "group":
            owner = self.cognition.get_profile().get("owner") or {}
            if owner.get("group_location_visibility") == "hidden":
                return "各自所在地"
            return self.cognition.get_public_user_location()
        return self.config.user_location_label

    def _split_cognition_and_life_notes(
        self,
        *,
        scope_type: str,
        is_owner: bool,
        user_text: str = "",
        now_utc: datetime.datetime | None = None,
        life_view: DafeiyuLifeEngine | None = None,
    ) -> tuple[str, str]:
        """将静态主人认知调教与动态生活心境分离，供全量静动分离与热窗按需 Diff 注入复用。"""
        cog_note = self.cognition.build_prompt_note(scope_type=scope_type, is_owner=is_owner).strip()
        tuning = (self.cognition.get_profile().get("tuning") or {})
        life_inf = str(tuning.get("life_influence") or "gentle")
        view = life_view or self.life.conversation_view(group="group:preview" if scope_type == "group" else "")
        life_note = view.build_prompt_note(
            life_influence=life_inf,
            tuning=tuning,
            scope_type=scope_type,
            is_owner=is_owner,
            user_text=user_text,
            now_utc=now_utc,
            **self._life_context_kwargs(),
        ).strip()
        if life_note:
            cal = calendar_snapshot(self.store, self.get_user_now(now_utc)[0].date())
            life_note = f"{life_note}\n{calendar_note(cal, private_owner=scope_type == 'private' and is_owner)}"
        return cog_note, life_note

    def _build_cognition_and_life_note(
        self,
        *,
        scope_type: str,
        is_owner: bool,
        user_text: str = "",
        now_utc: datetime.datetime | None = None,
        life_view: DafeiyuLifeEngine | None = None,
    ) -> str:
        cog_note, life_note = self._split_cognition_and_life_notes(
            scope_type=scope_type,
            is_owner=is_owner,
            user_text=user_text,
            now_utc=now_utc,
            life_view=life_view,
        )
        parts = [p for p in (cog_note, life_note) if p]
        return "\n".join(parts)

    def get_life_snapshot(self, *, now_utc: datetime.datetime | None = None) -> dict:
        snap = self.life.tick(now_utc=now_utc, **self._life_context_kwargs())
        snap["companion"] = calendar_snapshot(self.store, self.get_user_now(now_utc)[0].date())
        snap["sharing"] = {k: getattr(self.config, k) for k in BRIDGE_KEYS}
        snap["group_bound"] = all(bound_scopes())
        snap["group_owner_bound"] = bool(os.getenv("QQ_OWNER_GROUP_OPENID", "").strip())
        snap["strict_tos_mode"] = self.config.strict_tos_mode
        snap["qq_push_authorized"] = qq_push_authorized()
        return snap

    def interact_with_life(self, action: str) -> dict:
        res = self.life.apply_interaction(action, **self._life_context_kwargs())
        res["cognition"] = self.get_cognition_snapshot()
        res["life"] = res["cognition"]["life"]
        return res

    def confirm_first_meeting(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("confirm") is not True:
            raise ValueError("请明确确认初识日期，确认后无法更改")
        confirm_meeting(self.store, observed=payload.get("observed"), chosen=payload.get("chosen"),
                        today=self.get_user_now()[0].date())
        self._prompt_scopes.pop(bound_scopes()[0], None)
        return {"ok": True, "life": self.get_life_snapshot()}

    def confirm_deployed_date(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("confirm") is not True:
            raise ValueError("请明确确认上线日期，确认后无法更改")
        confirm_deployed(self.store, observed=payload.get("observed"), chosen=payload.get("chosen"),
                         today=self.get_user_now()[0].date())
        for sc in bound_scopes():
            if sc:
                self._prompt_scopes.pop(sc, None)
        return {"ok": True, "life": self.get_life_snapshot()}

    def update_life_settings(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("生活设置格式不正确")
        sharing = payload.get("sharing", {})
        if (not isinstance(sharing, dict) or set(sharing) - set(BRIDGE_KEYS)
                or any(type(v) is not bool for v in sharing.values())):
            raise ValueError("请选择有效的会话互通开关")
        today = self.get_user_now()[0].date()
        if "dates" in payload:
            validate_settings_dates(payload["dates"], today)
        self.life.update_settings(payload)
        if "dates" in payload:
            update_dates(self.store, payload["dates"], today)
        if sharing:
            for k, v in sharing.items():
                setattr(self.config, k, v)
            self.config.save_persisted_settings()
            if not group_pair(self.config):
                self.life.clear_group_hurt()
        self._prompt_scopes.clear()
        cognition = self.get_cognition_snapshot()
        return {"ok": True, "life": cognition["life"], "cognition": cognition}

    async def _enrich_life_schedule_unlocked(self) -> bool:
        lkw = self._life_context_kwargs()
        snap = self.life.tick(**lkw)
        if not self.life.is_enabled():
            return False
        day_key = snap["day_key"]
        slots = [
            f"- {it['slot_id']}（{it['time_range']} {it['title']}）"
            for it in snap["timeline"]
            if it["slot_id"] not in ("sleep_early", "sleep_late")
        ]
        prompt = (
            "你是住在「" + snap["bot_location"] + "」的大肥鱼（蓝色小鲸鱼娘，性格可爱嘴硬心软、贪吃大白饭和零食、像真实异地熟人一样生动过日子）。\n"
            f"今天是当地 {day_key}，当地天气：{snap['bot_weather'] or '暂无实况，不编造天气'}。\n"
            + (f"昨天小记：{snap['yesterday_summary']}\n" if snap.get("yesterday_summary") else "")
            + f"请结合「{snap['bot_location']}」当地的风土街景与天气，为今天的以下时段编排具体、有烟火气、绝不雷同的生活日常与好玩小趣事（可以包含散步、咖啡店、买菜做大白饭、偶遇小动物、看番打游戏、听歌、逛小店等真实感画面，口语自然不要写动作括号）：\n"
            + "\n".join(slots)
            + "\n\n严格输出一个 JSON 对象，不要输出任何额外解释：\n"
            '{"dream_note":"昨晚做的简短有趣梦境(<=60字)","slots":{"morning_wake":{"activity":"此刻在干嘛(<=45字)","story":"今天遇到的具体小趣事(<=80字)"},...}}'
        )
        schema = {
            "type": "object",
            "properties": {
                "dream_note": {"type": "string"},
                "slots": {"type": "object"},
            },
            "required": ["dream_note", "slots"],
        }
        try:
            raw, _, _, _ = await self.backend.complete_text(
                scope_key="system:life_daily", prompt_text=prompt, schema=schema,
                timeout_sec=min(45.0, float(self.config.request_timeout_sec)), reset_scope=True,
            )
            parsed = _extract_json_object(raw)
            fresh = self._life_context_kwargs()
            if (not self.life.is_enabled() or any(fresh[k] != lkw[k] for k in ("bot_location", "bot_tz"))
                    or self.life.tick(**fresh)["day_key"] != day_key):
                return False
            slot_updates = parsed.get("slots") if isinstance(parsed.get("slots"), dict) else {}
            dream_note = str(parsed.get("dream_note") or "").strip()
            return self.life.apply_llm_daily_enrichment(
                day_key=day_key,
                slot_updates=slot_updates,
                dream_note=dream_note,
            )
        except Exception as err:
            logger.debug("每日驻地生活润色跳过（使用本地日程）: %s", err)
            return False

    async def generate_proactive_life_message(self, candidate: dict) -> str:
        """为克制主动私聊生成 1 句自然口语化的驻地日常分享。"""
        if candidate.get("slot_id") == "group_hurt":
            return candidate["text"]
        snap = candidate["snapshot"]
        cur = snap["current_slot"]
        place = snap.get("bot_location") or "这边"
        fallback = f"嗨呀主人~ {place}这边现在 {snap['bot_clock_hm']}，本鱼刚{cur['activity'][:36]}，{cur.get('story') or '突然想起你来打个招呼啦！'}"
        prompt = (
            self.get_persona()
            + "\n\n## 当前任务：给主人私聊发 1 句简短自然的日常分享\n"
            f"- 你此刻在 {snap['bot_location']}（当地 {snap['bot_clock_hm']}），天气：{snap['bot_weather'] or '未获取'}\n"
            f"- 此刻在做的事：{cur['activity']}\n"
            f"- 刚遇到的小趣事：{cur.get('story') or '一切安好'}\n"
            f"- 当前心情：{snap['mood_label']}\n"
            "要求：像熟人随手发一条 QQ 消息一样自然口语化、1~2 句话（不超过 75 字），不写括号动作、不催睡觉、不输出网址。直接输出纯 JSON：{\"reply\":\"...\"}"
        )
        try:
            async with self.limiter.lock:
                raw, _, _, _ = await self.backend.complete_text(
                    scope_key="system:life_proactive", prompt_text=prompt, reset_scope=True,
                    schema={"type": "object", "properties": {"reply": {"type": "string"}}, "required": ["reply"]},
                    timeout_sec=min(30.0, float(self.config.request_timeout_sec)),
                )
            text = str(_extract_json_object(raw).get("reply") or "").strip()
            if text:
                return text[:140]
        except Exception as err:
            logger.debug("主动生活分享生成降级模板: %s", err)
        return fallback[:140]

    def get_cognition_snapshot(self) -> dict:
        mems, turns = self._collect_impression_sources()
        mythos_cnt = sum(1 for m in mems if getattr(m, "tier", 2) == 1 or getattr(m, "pinned", False))
        life_snap = self.get_life_snapshot()
        return {
            "profile": self.cognition.get_profile(),
            "map_secrets": self.cognition.secret_store.masked_summary(),
            "maps_ready": bool(
                self.cognition.secret_store.masked_summary()["any_configured"]
                and self.cognition.get_profile()["owner"].get("lat") is not None
            ),
            "tuning_overrides_count": self.cognition.count_active_tuning_overrides(),
            "prompt_preview_private": self._build_cognition_and_life_note(scope_type="private", is_owner=True),
            "life": life_snap,
            "weather": self._get_dual_weather_snapshot(),
            "spacetime": self.get_spacetime_snapshot(),
            "memory_stats": {
                "total_sampled": len(mems),
                "mythos_count": mythos_cnt,
                "recent_turns": len(turns),
            },
        }

    async def update_cognition_profile(self, payload: dict, *, sync_weather: bool = True) -> dict:
        if isinstance(payload.get("owner"), dict) and payload["owner"].get("timezone"):
            payload["owner"]["timezone"] = validate_timezone(str(payload["owner"]["timezone"]))
        if isinstance(payload.get("bot"), dict) and payload["bot"].get("timezone"):
            payload["bot"]["timezone"] = validate_timezone(str(payload["bot"]["timezone"]))

        prof = self.cognition.update_profile(payload)
        self._prompt_scopes.clear()
        # 同步主人昵称、公开城市与双地时区到 config（绝不将详细门牌写入公开 user_location_label）
        if isinstance(payload.get("owner"), dict) and "nickname" in payload["owner"]:
            self.config.owner_name = (str(prof["owner"].get("nickname") or "").strip()[:40]
                                      or os.getenv("DAFEIYU_OWNER_NAME", "").strip()[:40] or "主人")
        pub_loc = self.cognition.get_public_user_location()
        if pub_loc:
            self.config.user_location_label = pub_loc[:80]
        if prof["owner"].get("timezone"):
            self.config.user_timezone = str(prof["owner"]["timezone"])
        if prof["bot"].get("location_label"):
            self.config.bot_location_label = str(prof["bot"]["location_label"])[:80]
        if prof["bot"].get("timezone"):
            self.config.bot_timezone = str(prof["bot"]["timezone"])
        self.config.save_persisted_settings()

        # 联动天气拓展：可选自动切至跟随主人住址，并清空旧坐标缓存后台刷新
        weather_svc = self.integrations._services.get("weather")
        if weather_svc is not None:
            if sync_weather:
                self.integrations.update_service("weather", config_updates={"city": "__sync_spacetime__"})
            if hasattr(weather_svc, "_weather_cache"):
                weather_svc._weather_cache.clear()
            if hasattr(weather_svc, "_bot_weather_cache"):
                weather_svc._bot_weather_cache = None
            cfg = self.integrations.get_config("weather")
            if cfg.get("enabled", False):
                try:
                    await weather_svc.refresh_cache(cfg, {})
                except Exception as err:
                    logger.debug("保存认知档案后刷新天气跳过: %s", err)
        return self.get_cognition_snapshot()

    def update_cognition_map_keys(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("无效的密钥请求")
        amap_k = str(payload.get("amap_api_key") or "").strip() if "amap_api_key" in payload else None
        g_k = str(payload.get("google_maps_api_key") or "").strip() if "google_maps_api_key" in payload else None
        if "provider" in payload or "nearby_enabled" in payload:
            maps_upd = {}
            if "provider" in payload:
                maps_upd["provider"] = payload["provider"]
            if "nearby_enabled" in payload:
                maps_upd["nearby_enabled"] = bool(payload["nearby_enabled"])
            self.cognition.update_profile({"maps": maps_upd})
        self.cognition.secret_store.update(
            amap_api_key=amap_k or None,
            google_maps_api_key=g_k or None,
        )
        return self.get_cognition_snapshot()

    def clear_cognition_map_key(self, provider: str) -> dict:
        clean = str(provider or "").strip().lower()
        if clean not in ("amap", "google"):
            raise ValueError(f"不支持的地图渠道：{provider}")
        self.cognition.secret_store.clear_provider(clean)
        return self.get_cognition_snapshot()

    async def test_cognition_map_provider(self, provider: str) -> dict:
        return await self.cognition.maps.test_provider(provider)

    async def geocode_owner_address(
        self,
        address: str,
        *,
        city_hint: str = "",
        provider: str = "",
        region_value: str = "",
        sync_weather: bool = True,
    ) -> dict:
        prof = self.cognition.get_profile()
        pref = provider or str(prof["maps"].get("provider") or "auto")
        effective_region = str(region_value or "").strip() or str(prof["owner"].get("region_value") or "").strip()
        if effective_region == "__sync_spacetime__":
            effective_region = ""

        # 从四级级联地区值提取国家代码与区域前缀，避免用户只填镇/小区简称时跨国撞名
        country_code = ""
        region_prefix = ""
        last_region_tok = ""
        parts = [p.strip() for p in effective_region.split("|") if p.strip()] if "|" in effective_region else []
        if parts:
            head = parts[0].upper()
            if len(head) == 2 and head.isascii() and head.isalpha():
                country_code = head
            if country_code == "CN":
                clean_parts = [p for p in parts[1:] if p not in ("市辖区", "县")]
                region_prefix = "".join(clean_parts)
                last_region_tok = clean_parts[-1] if clean_parts else ""
            else:
                clean_parts = parts[1:]
                region_prefix = " ".join(clean_parts)
                last_region_tok = clean_parts[-1] if clean_parts else ""

        clean_addr = str(address or "").strip()
        query_addr = clean_addr
        if region_prefix and clean_addr:
            bare_last = last_region_tok[:-1] if len(last_region_tok) >= 3 and last_region_tok[-1] in "省市区县镇" else last_region_tok
            already_has_region = (
                clean_addr.startswith(region_prefix)
                or (bool(bare_last) and len(bare_last) >= 2 and bare_last in clean_addr)
            )
            if not already_has_region:
                query_addr = f"{region_prefix}{clean_addr}" if country_code == "CN" else f"{region_prefix} {clean_addr}"

        is_cn = (country_code == "CN") or (
            not country_code and (not effective_region) and any("\u4e00" <= ch <= "\u9fff" for ch in clean_addr)
        )
        effective_city_hint = city_hint or (last_region_tok if country_code == "CN" else "") or self.cognition.get_public_user_location()
        geo = await self.cognition.maps.geocode(
            query_addr,
            city_hint=effective_city_hint,
            preferred_provider=pref,
            is_cn_hint=is_cn,
            country_code=country_code,
        )
        self.cognition.apply_geocoded_owner_location(
            geo,
            detail_address=clean_addr,
            region_value=effective_region,
        )
        pub_loc = self.cognition.get_public_user_location()
        if pub_loc:
            self.config.user_location_label = pub_loc[:80]
            self.config.save_persisted_settings()

        weather_svc = self.integrations._services.get("weather")
        if weather_svc is not None:
            if sync_weather:
                self.integrations.update_service("weather", config_updates={"city": "__sync_spacetime__"})
            if hasattr(weather_svc, "_weather_cache"):
                weather_svc._weather_cache.clear()
            cfg = self.integrations.get_config("weather")
            if cfg.get("enabled", False):
                try:
                    await weather_svc.refresh_cache(cfg, {})
                except Exception:
                    pass
        return {"ok": True, "geocode": geo, "snapshot": self.get_cognition_snapshot()}

    async def test_cognition_nearby(self, keyword: str, *, radius_m: int = 2000) -> dict:
        res = await self.cognition.execute_private_map_op(
            {"service": "owner_maps", "action": "search_nearby", "params": {"keyword": keyword, "radius_m": radius_m}},
            scope_type="private",
            is_owner=True,
        )
        return {"ok": res.ok, "summary": res.summary, "data": res.data, "error": res.error}

    async def _generate_cognition_impression_unlocked(self) -> dict:
        mems, turns = self._collect_impression_sources()
        prof = self.cognition.get_profile()
        owner = prof["owner"]
        persona_text = self.get_persona()
        weather_snap = self._get_dual_weather_snapshot()

        mem_lines = [f"- [{m.tier_name}★{m.importance}] {m.content}" for m in mems[:24]] or ["（暂无持久化记忆）"]
        turn_lines = [
            f"- {'大肥鱼' if t.role == 'assistant' else (t.sender_label or '主人')}: {t.content[:100]}"
            for t in turns[-12:]
        ] or ["（暂无近期对话）"]
        owner_bits = []
        if owner.get("nickname"):
            owner_bits.append(f"昵称：{owner['nickname']}")
        if owner.get("call_me"):
            owner_bits.append(f"称呼偏好：{owner['call_me']}")
        if owner.get("bio"):
            owner_bits.append(f"自述：{owner['bio']}")
        if prof["impression"].get("manual_note"):
            owner_bits.append(f"主人补充备注：{prof['impression']['manual_note']}")
        if weather_snap.get("owner"):
            owner_bits.append(f"主人所在地天气：{weather_snap['owner'].get('summary', '')}")
        if weather_snap.get("bot"):
            owner_bits.append(f"大肥鱼所在地天气：{weather_snap['bot'].get('summary', '')}")

        prompt = (
            f"{persona_text}\n\n"
            "## 任务：亲笔撰写「海屿手账 · 大肥鱼眼中的主人」\n"
            "请结合下方主人档案、长期记忆与近期对话，用大肥鱼活泼、温暖、有小女仆个性（略带可爱吐槽）的第一人称口吻，"
            "写下你此刻对主人的真实印象手账。绝对不要编造记忆里没有的事实，也不要暴露具体门牌号。\n\n"
            f"### 主人档案与环境\n{chr(10).join(owner_bits) or '（待补充）'}\n\n"
            f"### 长期记忆\n{chr(10).join(mem_lines)}\n\n"
            f"### 近期聊天片段\n{chr(10).join(turn_lines)}\n\n"
            "请严格只输出一个合法 JSON 对象，字段如下：\n"
            '{"bond_title": "4~12字专属羁绊称号", '
            '"mood": "2~8字大肥鱼当前心情状态", '
            '"mood_note": "15~45字大肥鱼在小岛上的状态独白", '
            '"summary": "90~200字第一人称印象手账评语，生动自然像写给主人的小纸条", '
            '"tags": ["4到6个2~8字的可爱关键词标签"]}'
        )

        if hasattr(self.backend, "complete_text"):
            raw_text, _model, _lat, _usage = await self.backend.complete_text(
                scope_key="cognition:impression",
                prompt_text=prompt,
                timeout_sec=min(40.0, float(self.config.request_timeout_sec)),
                reset_scope=True,
            )
            obj = _extract_json_object(raw_text)
            self.cognition.update_generated_impression(
                bond_title=str(obj.get("bond_title") or ""),
                mood=str(obj.get("mood") or ""),
                mood_note=str(obj.get("mood_note") or ""),
                summary=str(obj.get("summary") or ""),
                tags=obj.get("tags") if isinstance(obj.get("tags"), list) else [],
                source_memory_count=len(mems),
                source_turn_count=len(turns),
            )
        else:
            # 兜底（如测试 mock 后端未实现 complete_text）
            auto_tags = [m.content[:8] for m in mems[:4]] or ["海屿搭档"]
            self.cognition.update_generated_impression(
                bond_title="海屿专属搭档",
                mood="元气值班中",
                mood_note="刚翻完手账里的记忆小卡片，随时等你来聊天呀~",
                summary=f"本鱼已经默默记下关于你的 {len(mems)} 条记忆啦，每次聊天都越来越懂你的节奏和偏好呢！",
                tags=auto_tags,
                source_memory_count=len(mems),
                source_turn_count=len(turns),
            )
        return self.get_cognition_snapshot()

    async def refresh_cognition_impression(self) -> dict:
        async with self.limiter.lock:
            snap = await self._generate_cognition_impression_unlocked()
            return {"ok": True, "snapshot": snap}

    def get_user_now(self, now_utc: datetime.datetime | None = None) -> tuple[datetime.datetime, float]:
        """返回用户所在时区的当前 datetime 以及当日 00:00:00 的 Unix 时间戳。"""
        base_utc = (
            datetime.datetime.now(datetime.timezone.utc)
            if now_utc is None
            else (now_utc.replace(tzinfo=datetime.timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(datetime.timezone.utc))
        )
        try:
            tz = ZoneInfo(self.config.user_timezone or "Asia/Shanghai")
        except Exception:
            tz = datetime.timezone(datetime.timedelta(hours=8))
        user_dt = base_utc.astimezone(tz)
        day_start = user_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return user_dt, day_start

    def get_spacetime_snapshot(self, *, scope_key: str = "") -> dict:
        """获取当前机器人与群友的双地时空快照（含今日农历与特殊节日）。"""
        custom_days = self.store.list_special_days(scope_key=scope_key or None, include_disabled=False)
        return get_spacetime_snapshot(
            bot_location=self.config.bot_location_label,
            bot_tz=self.config.bot_timezone,
            user_location=self.config.user_location_label,
            user_tz=self.config.user_timezone,
            custom_special_days=custom_days,
            scope_key=scope_key,
        )

    def get_special_days_snapshot(self, *, scope_key: str = "", now_utc: datetime.datetime | None = None) -> dict:
        """返回今日特殊日子、未来 30 天预告、自定义/自主学习清单以及今日主动祝福状态。"""
        user_dt, _ = self.get_user_now(now_utc=now_utc)
        today = user_dt.date()
        today_str = today.isoformat()
        all_custom = self.store.list_special_days(include_disabled=True)
        enabled_custom = [d for d in all_custom if d.enabled]
        today_days = resolve_today_special_days(today, enabled_custom, scope_key=scope_key)
        upcoming = upcoming_special_days(today, enabled_custom, days_ahead=30, scope_key=scope_key)

        proactive_states: list[dict] = []
        scopes_to_check = [s["scope_key"] for s in self.store.list_scopes()]
        for sk in scopes_to_check:
            greeted = self.store.get_kv(f"festival_greet:{sk}:{today_str}") == "1"
            attempt = self.store.get_kv(f"festival_proactive_attempt:{sk}:{today_str}") or ""
            if greeted or attempt:
                proactive_states.append({"scope_key": sk, "greeted": greeted, "attempt": attempt})

        return {
            "today_date": today_str,
            "today_date_cn": f"{today.year}年{today.month}月{today.day}日",
            "today_lunar": format_lunar_date(today),
            "today_special_days": [d.to_dict() for d in today_days],
            "upcoming_days": upcoming[:8],
            "custom_days": [d.to_dict() for d in all_custom],
            "qq_push_authorized": qq_push_authorized(),
            "proactive_festival_enabled": self.config.proactive_festival_enabled,
            "proactive_festival_hour": self.config.proactive_festival_hour,
            "proactive_states": proactive_states,
        }

    async def generate_proactive_festival_greeting(
        self,
        *,
        scope_key: str,
        scope_type: str,
        scope_name: str,
        special_days: Sequence[SpecialDayRecord],
    ) -> str:
        """为特殊节日/生日生成一条大肥鱼口吻的自然主动祝福文本（不落盘，由发送方确认送达后再落盘）。"""
        day_names = "、".join(sd.name for sd in special_days)
        hints = "；".join(sd.greeting_hint for sd in special_days if sd.greeting_hint)
        fallback_text = (
            f"叮咚~ 今天是{day_names}呀！本鱼特意探出头来祝你{hints or (day_names + '快乐')}，今天也要开开心心的嗷！"
            if scope_type == "private"
            else f"叮咚~ 今天是{day_names}呀！大肥鱼冒个泡祝大家{hints or (day_names + '快乐')}，今天都要开开心心的嗷！"
        )
        persona_text = self.get_persona()
        pinned_memories = self.store.list_pinned_memories(scope_key, limit=8)
        spacetime_note = build_spacetime_note(
            bot_location=self.config.bot_location_label,
            bot_tz=self.config.bot_timezone,
            user_location=self._prompt_location(scope_type),
            user_tz=self.config.user_timezone,
            custom_special_days=special_days,
            scope_key=scope_key,
            greeted_today=False,
        )
        pin_block = (
            "\n".join(f"- {m.content}" for m in pinned_memories)
            if pinned_memories
            else "（无）"
        )
        owner_lbl = self.get_owner_private_label()
        target_desc = f"主人私聊（{owner_lbl}）" if scope_type == "private" else f"群聊「{scope_name}」的群友们"
        prompt = (
            f"{persona_text}\n\n"
            f"## 主动节日/纪念日祝福任务\n"
            f"{spacetime_note}\n"
            f"目标会话：{target_desc}\n"
            f"核心常驻记忆：\n{pin_block}\n\n"
            f"请用大肥鱼自然活泼、有温度的口吻，给对方发一条主动祝福消息（祝贺：{day_names}）。"
            "要求：1) 简短自然，30~100 字，一条消息即可；2) 不要像客服群发模板，不要使用 Markdown；"
            "3) 直接输出祝福正文（或仅输出 JSON {\"reply\": \"祝福正文\"}）。"
        )
        try:
            async with self.limiter.lock:
                if hasattr(self.backend, "complete_text"):
                    raw_text, _model, _lat, _usage = await self.backend.complete_text(
                        scope_key=f"festival_proactive:{scope_key}",
                        prompt_text=prompt,
                        timeout_sec=min(30.0, float(self.config.request_timeout_sec)),
                        reset_scope=True,
                    )
                    cleaned = (raw_text or "").strip()
                    if cleaned.startswith("{"):
                        from .persona import parse_model_output
                        parsed = parse_model_output(cleaned, valid_stickers=())
                        cleaned = (parsed[0] or "").strip()
                    if cleaned and len(cleaned) <= 280:
                        return cleaned
        except Exception as err:
            logger.warning("主动节日祝福生成降级到默认模板: %s", type(err).__name__)
        return fallback_text

    def get_guardrails(self) -> dict:
        return {
            "strict_tos_mode": self.config.strict_tos_mode,
            "max_requests_per_hour": self.config.max_requests_per_hour,
            "current_hour_requests": self.limiter.current_hour_count(),
            "max_turns": self.config.max_turns,
            "top_k_memories": self.config.top_k_memories,
            "media_link_window_sec": self.config.media_link_window_sec,
            "max_sticker_candidates": self.config.max_sticker_candidates,
            "sticker_cooldown_turns": self.config.sticker_cooldown_turns,
            "sticker_min_gap_turns": self.config.sticker_min_gap_turns,
            "model_cooldown_sec": self.config.model_cooldown_sec,
            "owner_name": self.get_owner_display_name(),
            "bot_location_label": self.config.bot_location_label,
            "bot_timezone": self.config.bot_timezone,
            "user_location_label": self.config.user_location_label,
            "user_timezone": self.config.user_timezone,
            "post_review_mode": self.config.post_review_mode,
            "decision_enabled": self.config.decision_enabled,
            "decision_model": self.config.decision_model,
            "decision_memory_rerank": self.config.decision_memory_rerank,
            "decision_rewrite_threshold": self.config.decision_rewrite_threshold,
            "web_search_enabled": self.config.web_search_enabled,
            "web_search_threshold": self.config.web_search_threshold,
            "native_web_search_supported": self.config.backend == "agy_acp",
            "gemini_api_provider": self.config.gemini_api_provider,
            "gemini_api_key_configured": self.config.has_gemini_api_key(),
            "embedding_enabled": self.config.embedding_enabled,
            "embedding_model": self.config.embedding_model,
            "embedding_dim": self.config.embedding_dim,
            "episode_recall_enabled": self.config.episode_recall_enabled,
            "episode_min_score": self.config.episode_min_score,
            "memory_dedup_threshold": self.config.memory_dedup_threshold,
            "sticker_vector_enabled": self.config.sticker_vector_enabled,
            "api_failover_enabled": self.config.api_failover_enabled,
            "incremental_window_enabled": self.config.incremental_window_enabled,
            "window_max_tokens": self.config.window_max_tokens,
            "window_max_turns": self.config.window_max_turns,
            "window_max_age_hours": self.config.window_max_age_hours,
            "compact_idle_minutes": self.config.compact_idle_minutes,
            "compact_min_new_turns": self.config.compact_min_new_turns,
            "consolidation_enabled": self.config.consolidation_enabled,
            "consolidate_min_memories": self.config.consolidate_min_memories,
            "consolidate_min_chars": self.config.consolidate_min_chars,
            "consolidate_min_delta": self.config.consolidate_min_delta,
            "consolidation_model": self.config.consolidation_model,
            "qq_push_authorized": qq_push_authorized(),
            "proactive_festival_enabled": self.config.proactive_festival_enabled,
            "proactive_festival_hour": self.config.proactive_festival_hour,
        }

    # ---------- 双渠道 Gemini API 凭据管理（AI Studio / Vertex AI，严格脱敏） ----------

    def get_gemini_credentials_summary(self) -> dict:
        return self.config.get_gemini_credentials_summary()

    def update_gemini_credentials(self, payload: dict) -> dict:
        if "provider" in payload:
            prov = str(payload.get("provider") or "").strip().lower()
            if prov not in VALID_GEMINI_PROVIDERS:
                raise ValueError(f"不支持的 Gemini API 渠道: {prov}")
            self.config.gemini_api_provider = prov
            self.config.save_persisted_settings()

        ai_key = None
        if "ai_studio_api_key" in payload:
            cand = str(payload.get("ai_studio_api_key") or "").strip()
            if cand:
                ai_key = cand
        vx_key = None
        if "vertex_api_key" in payload:
            cand = str(payload.get("vertex_api_key") or "").strip()
            if cand:
                vx_key = cand
        vx_project = None
        if "vertex_project" in payload:
            vx_project = str(payload.get("vertex_project") or "").strip()[:120]
        vx_location = None
        if "vertex_location" in payload:
            vx_location = str(payload.get("vertex_location") or "").strip()[:60] or "global"

        if any(v is not None for v in (ai_key, vx_key, vx_project, vx_location)):
            ApiSecretStore(self.config.api_secrets_path).update(
                ai_studio_api_key=ai_key,
                vertex_api_key=vx_key,
                vertex_project=vx_project,
                vertex_location=vx_location,
            )
        return self.get_gemini_credentials_summary()

    def clear_gemini_credentials(self, provider: str) -> dict:
        clean = (provider or "").strip().lower()
        if clean not in VALID_GEMINI_PROVIDERS:
            raise ValueError(f"不支持的 Gemini API 渠道: {clean}")
        ApiSecretStore(self.config.api_secrets_path).clear_provider(clean)
        return self.get_gemini_credentials_summary()

    async def test_gemini_credentials(self, provider: str | None = None) -> dict:
        target = (provider or self.config.gemini_api_provider or "ai_studio").strip().lower()
        if target not in VALID_GEMINI_PROVIDERS:
            raise ValueError(f"不支持的 Gemini API 渠道: {target}")
        res = await self.decision_client.test_connection(provider=target)
        emb_res = await self.embedding_client.test_connection(provider=target)
        if not res.get("ok") and target == "vertex_ai" and "404" in str(res.get("detail") or ""):
            detail = str(res.get("detail") or "").strip()
            res["detail"] = f"{detail}（当前区域暂未开放 Decisions 端点，可尝试切换 global 或使用 AI Studio）"
        res["embedding"] = emb_res
        if emb_res.get("ok"):
            res["detail"] = f"{res.get('detail', '')} · {emb_res.get('detail', '')}"
        elif res.get("ok"):
            res["detail"] = f"{res.get('detail', '')}（向量端点异常：{emb_res.get('detail', '')}）"
        return res

    # ---------- 三级容灾路由与短熔断管理 ----------

    def _model_display_name(self, model_id: str) -> str:
        return self.agy_model_catalog.get(model_id) or model_id

    def _prune_cooldowns(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        expired = [mid for mid, (until, _) in self._model_cooldowns.items() if until <= ts]
        for mid in expired:
            self._model_cooldowns.pop(mid, None)

    def get_routing_config(self) -> dict:
        now = time.monotonic()
        self._prune_cooldowns(now)
        chain: list[str] = []
        for mid in (self.config.agy_model, self.config.fallback_model_1, self.config.fallback_model_2):
            m = (mid or "").strip()
            if m and not is_excluded_model(m) and m not in chain:
                chain.append(m)
        cooldowns = [
            {
                "model": mid,
                "label": self._model_display_name(mid),
                "remaining_sec": max(1, int(round(until - now))),
                "reason": reason,
            }
            for mid, (until, reason) in self._model_cooldowns.items()
        ]
        live_catalog = self.agy_model_catalog or (
            self.backend.model_catalog if isinstance(self.backend, AgyAcpBackend) else {}
        )
        auto_tiers = resolve_auto_balanced_tiers(
            live_catalog,
            base_model=self.config.agy_model,
            default_effort=self.config.dynamic_standard_effort or "medium",
        )
        return {
            "enabled": self.config.model_routing_enabled,
            "primary": self.config.agy_model,
            "fallback_1": self.config.fallback_model_1,
            "fallback_2": self.config.fallback_model_2,
            "cooldown_sec": self.config.model_cooldown_sec,
            "effective_chain": [
                {"model": m, "label": self._model_display_name(m), "pool": pool_key_for_model(m)}
                for m in chain
            ],
            "active_cooldowns": cooldowns,
            "dynamic": {
                "mode": self.config.dynamic_routing_mode,
                "auto_strategy": "balanced",
                "auto_resolved": {
                    k: {"model": mid, "label": self._model_display_name(mid)}
                    for k, mid in auto_tiers.items()
                },
                "effort_enabled": True if self.config.dynamic_routing_mode == "auto" else self.config.dynamic_effort_enabled,
                "effort_locked": self.config.dynamic_routing_mode == "auto",
                "deep_model": self.config.dynamic_deep_model,
                "deep_model_label": self._model_display_name(self.config.dynamic_deep_model) if self.config.dynamic_deep_model else "",
                "deep_threshold": self.config.dynamic_deep_threshold,
                "casual_effort": self.config.dynamic_casual_effort,
                "standard_effort": self.config.dynamic_standard_effort,
                "deep_effort": self.config.dynamic_deep_effort,
                "boost_on_media_search": self.config.dynamic_boost_on_media_search,
                "quota_saver_enabled": self.config.quota_saver_enabled,
                "quota_saver_threshold_pct": self.config.quota_saver_threshold_pct,
                "quota_saver_cross_pool": self.config.quota_saver_cross_pool,
                "quota_saver_model": self.config.quota_saver_model,
                "quota_saver_model_label": self._model_display_name(self.config.quota_saver_model) if self.config.quota_saver_model else "",
            },
        }

    def update_routing_config(self, payload: dict) -> dict:
        if "enabled" in payload:
            self.config.model_routing_enabled = bool(payload["enabled"])
        for field_name, key in (("fallback_model_1", "fallback_1"), ("fallback_model_2", "fallback_2")):
            if key not in payload:
                continue
            val = str(payload.get(key) or "").strip()
            if val and is_excluded_model(val):
                raise ValueError(f"不能将 Orchestrator 模型 {val} 设为备选路由")
            if val and self.agy_model_catalog and val not in self.agy_model_catalog:
                raise ValueError(f"当前账号未提供备选模型 {val}")
            setattr(self.config, field_name, val)
        if "cooldown_sec" in payload:
            self.config.model_cooldown_sec = clamp_setting("model_cooldown_sec", int(payload["cooldown_sec"]))

        dyn = payload.get("dynamic")
        if isinstance(dyn, dict):
            if "mode" in dyn:
                m_val = str(dyn.get("mode") or "fixed").strip().lower()
                if m_val not in VALID_DYNAMIC_MODES:
                    raise ValueError(f"不支持的动态路由模式：{m_val}")
                self.config.dynamic_routing_mode = m_val
            if "auto_strategy" in dyn:
                self.config.dynamic_auto_strategy = "balanced"
            if "effort_enabled" in dyn:
                self.config.dynamic_effort_enabled = True if self.config.dynamic_routing_mode == "auto" else bool(dyn["effort_enabled"])
            elif self.config.dynamic_routing_mode == "auto":
                self.config.dynamic_effort_enabled = True
            for f_name, d_key, label_cn in (
                ("dynamic_deep_model", "deep_model", "正经任务强模型"),
                ("quota_saver_model", "quota_saver_model", "低额度省电模型"),
            ):
                if d_key not in dyn:
                    continue
                val = str(dyn.get(d_key) or "").strip()
                if val and is_excluded_model(val):
                    raise ValueError(f"不能将 Orchestrator 模型 {val} 设为{label_cn}")
                if val and self.agy_model_catalog and val not in self.agy_model_catalog:
                    raise ValueError(f"当前账号未提供{label_cn} {val}")
                setattr(self.config, f_name, val)
            if "deep_threshold" in dyn:
                self.config.dynamic_deep_threshold = round(
                    clamp_setting("dynamic_deep_threshold", float(dyn["deep_threshold"])), 3
                )
            for f_name, d_key in (
                ("dynamic_casual_effort", "casual_effort"),
                ("dynamic_standard_effort", "standard_effort"),
                ("dynamic_deep_effort", "deep_effort"),
            ):
                if d_key not in dyn:
                    continue
                e_val = str(dyn.get(d_key) or "keep").strip().lower()
                if e_val not in VALID_EFFORT_TARGETS:
                    raise ValueError(f"无效的思考强度档位：{e_val}")
                setattr(self.config, f_name, e_val)
            if "boost_on_media_search" in dyn:
                self.config.dynamic_boost_on_media_search = bool(dyn["boost_on_media_search"])
            if "quota_saver_enabled" in dyn:
                self.config.quota_saver_enabled = bool(dyn["quota_saver_enabled"])
            if "quota_saver_threshold_pct" in dyn:
                self.config.quota_saver_threshold_pct = int(
                    clamp_setting("quota_saver_threshold_pct", int(dyn["quota_saver_threshold_pct"]))
                )
            if "quota_saver_cross_pool" in dyn:
                self.config.quota_saver_cross_pool = bool(dyn["quota_saver_cross_pool"])

        self._model_cooldowns.clear()
        self.config.save_persisted_settings()
        return self.get_routing_config()

    def clear_routing_cooldowns(self) -> dict:
        self._model_cooldowns.clear()
        return self.get_routing_config()

    def _build_candidate_models(
        self,
        quota_snap: QuotaSnapshot,
        *,
        primary_override: str = "",
        now: float | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """按「动态首选 -> 主模型 -> 备选1 -> 保底」构造本轮尝试队列，自动跳过缺额度池并把短熔断模型后置。"""
        base_primary = self.config.agy_model
        primary = (primary_override or base_primary).strip() or base_primary
        if self.config.backend != "agy_acp":
            return [self.current_model_label()], {}
        if not self.config.model_routing_enabled:
            return [primary], {}

        ts = time.monotonic() if now is None else float(now)
        self._prune_cooldowns(ts)
        catalog = self.agy_model_catalog or (
            self.backend.model_catalog if isinstance(self.backend, AgyAcpBackend) else {}
        )
        raw_chain: list[str] = []
        for mid in (primary, base_primary, self.config.fallback_model_1, self.config.fallback_model_2):
            m = (mid or "").strip()
            if not m or is_excluded_model(m, catalog.get(m, "")) or m in raw_chain:
                continue
            if catalog and m not in catalog:
                continue
            raw_chain.append(m)

        guard = getattr(self.backend, "quota_guard", None)
        skip_reasons: dict[str, str] = {}
        healthy_models: list[str] = []
        depleted_models: list[str] = []
        for mid in raw_chain:
            pool_key = pool_key_for_model(mid)
            if guard is not None and hasattr(guard, "is_pool_healthy"):
                if not guard.is_pool_healthy(quota_snap, pool_key):
                    skip_reasons[mid] = f"{pool_key} 额度池已耗尽"
                    depleted_models.append(mid)
                    continue
            healthy_models.append(mid)

        # 不再强制按 10% 熔断阻断对话：若某池 0% 则优先尝试有余量的池子，全部 0% 时仍保留候选兜底
        if not healthy_models and not depleted_models:
            if catalog:
                raise ValueError("路由配置中的模型均不在可用目录，请重新选择主模型")
            if is_excluded_model(primary):
                raise ValueError("调度模型不能用于聊天")
            healthy_models = [primary]

        ready: list[str] = []
        cooling: list[str] = []
        for mid in healthy_models:
            if mid in self._model_cooldowns:
                _, reason = self._model_cooldowns[mid]
                skip_reasons[mid] = f"短熔断冷却中({reason})"
                cooling.append(mid)
            else:
                ready.append(mid)
        # 有余额的冷却模型也排在 0% 耗尽的模型之前。
        return (ready + cooling + depleted_models), skip_reasons

    def _format_runtime_note(
        self,
        *,
        active_model: str,
        primary_model: str,
        routed_reason: str = "",
    ) -> str:
        """构造精简的运行态自知上下文，不污染人设文件即可让大肥鱼准确了解自身路由状态。"""
        if self.config.backend != "agy_acp":
            return f"运行态自知：当前由 {self.config.backend} / {active_model} 驱动，仅在被问起模型时自然回答，不要主动报幕。"

        active_lbl = self._model_display_name(active_model)
        primary_lbl = self._model_display_name(primary_model)
        chain_labels: list[str] = []
        for mid in (primary_model, self.config.fallback_model_1, self.config.fallback_model_2):
            m = (mid or "").strip()
            if m and not is_excluded_model(m):
                lbl = self._model_display_name(m)
                if lbl not in chain_labels:
                    chain_labels.append(lbl)
        chain_text = " → ".join(chain_labels) if chain_labels else primary_lbl

        if not self.config.model_routing_enabled:
            return f"运行态自知：本轮使用 {active_lbl} 作答（当前未开启自动容灾路由）。仅在被问起时自然提及，不要主动报幕。"
        if active_model != primary_model:
            reason_part = f"（原因：{routed_reason}）" if routed_reason else ""
            return (
                f"运行态自知：本轮触发了自动容灾模型路由，由主模型 {primary_lbl} 临时切换为 {active_lbl} 作答{reason_part}；"
                f"完整容灾链路为 {chain_text}。仅在对方问起模型或路由时自然说明，不要主动报幕。"
            )
        return (
            f"运行态自知：本轮使用主模型 {active_lbl} 作答；已配置自动容灾路由保护（链路：{chain_text}），"
            "当主模型超时、故障或额度不足时会自动切换到备选模型兜底。仅在对方问起时自然提及，平时不要主动报幕。"
        )

    # ---------- 统一单轮对话入口（QQ 与 WebUI 试聊沙箱共用） ----------

    def _select_stickers_for_turn(self, scope_key: str, query_text: str) -> tuple[list[StickerRecord | str], list[str]]:
        recent_aliases = self.store.recent_stickers(scope_key, limit=self.config.sticker_cooldown_turns)
        recs = self.store.select_candidate_stickers(
            query_text,
            recent_aliases=recent_aliases,
            limit=self.config.max_sticker_candidates,
        )
        if recs:
            return list(recs), recent_aliases
        return list(STICKERS.keys()), recent_aliases

    def _archive_turn_images(self, images: tuple[Path, ...]) -> tuple[str, ...]:
        """将入站图片安全归档至 turn_media_dir 供历史记录查看（失败绝不影响主对话）。"""
        if not images:
            return ()
        saved: list[str] = []
        media_dir = self.config.turn_media_dir
        try:
            media_dir.mkdir(parents=True, exist_ok=True)
            for src in images:
                try:
                    if not src.is_file():
                        continue
                    data = src.read_bytes()
                    if not 0 < len(data) <= 8 * 1024 * 1024:
                        continue
                    ext = image_extension(data)
                    if not ext:
                        continue
                    fname = f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}{ext}"
                    (media_dir / fname).write_bytes(data)
                    saved.append(fname)
                except OSError as err:
                    logger.warning("Archive turn image skipped (%s): %s", src.name, err)
            if saved:
                self._prune_turn_media()
        except OSError as err:
            logger.warning("Archive turn images dir error: %s", err)
        return tuple(saved)

    def _prune_turn_media(self) -> int:
        """超出 turn_media_max_bytes 磁盘上限时按最旧优先淘汰归档图片。"""
        media_dir = self.config.turn_media_dir
        max_bytes = max(0, int(self.config.turn_media_max_bytes))
        if not media_dir.is_dir() or max_bytes <= 0:
            return 0
        entries: list[tuple[float, str, int, Path]] = []
        total = 0
        try:
            for p in media_dir.iterdir():
                if not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                entries.append((st.st_mtime, p.name, st.st_size, p))
                total += st.st_size
        except OSError:
            return 0
        if total <= max_bytes:
            return 0
        target = int(max_bytes * 0.9)
        entries.sort(key=lambda item: (item[0], item[1]))
        removed = 0
        for _mtime, _name, size, path in entries:
            if total <= target:
                break
            try:
                path.unlink()
                total -= size
                removed += 1
            except OSError:
                continue
        return removed

    def _recall_episodes(self, scope_key: str, query: str, query_vec, *, model: str, dim: int,
                         oldest_recent_id: int | None) -> list[EpisodeRecord]:
        if (not self.config.episode_recall_enabled or not oldest_recent_id or not safe_detail(query)
                or not detail_query(query)):
            return []
        # 口述细节通过本地索引查，向量服务不可用时仍有回忆。两条来源合计最多 2 段。
        details = self.store.search_turn_details(scope_key, query, before_id=oldest_recent_id, limit=2)
        semantic = []
        if query_vec is not None:
            semantic = self.store.search_turn_episodes(
                scope_key, query_vec, model=model, dim=dim, exclude_after_turn_id=oldest_recent_id,
                min_score=self.config.episode_min_score, limit=2,
            )
        episodes = []
        for ep in [*details[:1], *semantic, *details[1:]]:
            if not safe_detail(ep.content) or any(ep.start_turn_id <= old.end_turn_id
                                                 and ep.end_turn_id >= old.start_turn_id for old in episodes):
                continue
            episodes.append(ep)
            if len(episodes) == 2:
                break
        return episodes

    def _apply_chat_mood(self, view: DafeiyuLifeEngine, *, scope_key: str, sender_id: str, is_owner: bool,
                         text: str, reply: str, mood_op: dict | None, peer, group: bool, preview: bool,
                         pair: str, prior_turns: list, quoted: bool, hurt_note: str) -> dict:
        if not self.life.is_enabled():
            return {}
        now = datetime.datetime.now(datetime.timezone.utc)
        lkw = self._life_context_kwargs()
        after = view.on_chat_interaction(user_text=text, assistant_reply=reply, is_owner=is_owner,
                                         mood_op=mood_op, now_utc=now, **lkw)
        if preview:
            return after
        event = after.get("chat_event")
        if group:
            self.life.save_group_view(scope_key, sender_id, view, now_ts=now.timestamp())
            if peer.mood_scope and event:
                self.life.absorb_chat_mood(event, from_group=True, owner_spoke=is_owner, now_utc=now, **lkw)
            if pair and peer.mood_scope and not quoted:
                prev = next((t.content for t in reversed(prior_turns) if t.role == "user"
                             and t.sender_id != "webui_owner" and not t.image_note and not t.reply_to_msg_id
                             and 0 <= now.timestamp() - t.created_at < 600 and safe_detail(t.content)), "")
                self.life.observe_group_exchange(pair=pair, text=text, event=event, owner_spoke=is_owner,
                                                 previous_text=prev, now_ts=now.timestamp())
        else:
            if peer.mood_scope and event:
                other = self.life.conversation_view(group=peer.mood_scope)
                other.absorb_chat_mood(event, from_group=False, owner_spoke=is_owner, now_utc=now, **lkw)
                self.life.save_group_view(peer.mood_scope, "", other, now_ts=now.timestamp())
            if pair and peer.memory_scope and (hurt_note or (event and event["mood_delta"] >= 4)):
                self.life.clear_group_hurt()
        return after

    async def chat_turn(
        self,
        *,
        channel: str,
        scope_key: str,
        scope_type: str,
        scope_name: str,
        sender_id: str,
        sender_label: str,
        is_owner: bool,
        text: str,
        images: tuple[Path, ...] = (),
        image_status: str = "none",
        msg_id: str = "",
        ref_msg_id: str = "",
        ref_raw_text: str = "",
        allow_memory: bool = True,
        persist_turns: bool = True,
    ) -> dict:
        """执行单轮合规检查、上下文组装、后端推理、表情包解析与记忆写入。"""
        # 网页可借用真实会话作预览，但不能把模拟消息写回 QQ 的历史及记忆。
        if channel == "webui_sandbox" and scope_key not in {"sandbox:group", "private:sandbox"}:
            allow_memory = persist_turns = False
        try:
            async with self.limiter.lock:
                def _record_failure(err: Exception) -> None:
                    detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                    self.metrics.append(
                        TurnMetric(
                            ts=datetime.datetime.now().strftime("%H:%M:%S"),
                            channel=channel,
                            scope_key=scope_key,
                            backend=self.config.backend,
                            model=self.current_model_label(),
                            latency_ms=0.0,
                            sticker="",
                            ok=False,
                            note=detail[:400],
                        )
                    )
                    if persist_turns:
                        image_note = f"附带{len(images)}张图" if images else ""
                        self.store.append_turn(
                            scope_key,
                            role="user",
                            sender_id=sender_id,
                            sender_label=sender_label,
                            msg_id=msg_id,
                            reply_to_msg_id=ref_msg_id,
                            content=text,
                            image_note=image_note,
                        )
                        self.store.append_turn(
                            scope_key,
                            role="assistant",
                            sender_id="dafeiyu",
                            sender_label="大肥鱼",
                            content="[本轮回复超时或失败，未成功回答]",
                        )

                try:
                    if not self.limiter.try_acquire():
                        raise RuntimeError("已达每小时请求硬上限，请稍后再试。")
                    if isinstance(self.backend, AgyAcpBackend):
                        healthy, snap = await self.backend.check_quota(defer_refresh=True)
                    else:
                        healthy, snap = await self.backend.check_quota()
                    self.last_quota = snap

                    candidates_models, skip_reasons = [self.current_model_label()], {}

                    persona_text = self.get_persona()
                    preview = not persist_turns or channel not in {"qq_private", "qq_group"}
                    verified_owner = not preview and owner_in_scope(
                        channel=channel, scope_key=scope_key, sender_id=sender_id, is_owner=is_owner,
                    )
                    if verified_owner:
                        record_meeting(self.store, self.get_user_now()[0].date())
                    peer = peer_route(self.config, channel=channel, scope_key=scope_key, sender_id=sender_id,
                                      is_owner=is_owner, persist=persist_turns)
                    pair = group_pair(self.config)
                    backend_scope = "sandbox:preview" if preview else scope_key
                    quoted_ref = self.store.lookup_ref(scope_key, ref_msg_id) if ref_msg_id else None
                    # 被要求不记的消息仅保留空引用以拦截重复投递。QQ 附带的引用原文也不能重新带回它。
                    if quoted_ref and (not quoted_ref.content and not quoted_ref.image_note
                                       or quoted_ref.content and not safe_detail(quoted_ref.content)):
                        quoted_ref = None
                        ref_raw_text = ""
                    elif ref_raw_text and not safe_detail(ref_raw_text):
                        ref_raw_text = ""
                    recent_turns = [t for t in self.store.recent_turns(scope_key, limit=self.config.max_turns)
                                    if not t.exclude_recall]
                    search_query = text + (" " + quoted_ref.content if quoted_ref else "")
                    pinned_memories = self.store.list_pinned_memories(scope_key, limit=12)
                    pinned_ids = {m.id for m in pinned_memories}

                    # 先判定是否命中闲聊零延迟快路径（避免纯寒暄白烧向量与记忆检索）
                    memory_fast_path = bool(
                        not images
                        and quoted_ref is None
                        and not ref_raw_text
                        and is_trivial_chitchat(text)
                    )
                    cues = "" if memory_fast_path else detail_query(search_query)

                    # 单次多模态查询向量（gemini-embedding-2）：仅在需要记忆/情景/表情包向量检索时调用
                    query_vec = None
                    vec_latency_ms = 0.0
                    vec_provider = ""
                    vec_failed_over = False
                    vec_skipped = False
                    need_query_vec = bool(
                        not memory_fast_path
                        and (bool(cues) or bool(images) or self.config.sticker_vector_enabled)
                    )
                    if need_query_vec and self.embedding_client.is_available():
                        emb_res = await self.embedding_client.embed_content(
                            text=search_query,
                            image_paths=images[:1],
                            task_type="RETRIEVAL_QUERY",
                            timeout_sec=5.0,
                        )
                        vec_latency_ms = emb_res.latency_ms
                        vec_provider = emb_res.provider
                        vec_failed_over = emb_res.failed_over
                        vec_skipped = emb_res.skipped_by_breaker
                        if emb_res.used and emb_res.vector is not None:
                            query_vec = emb_res.vector

                    emb_model = self.embedding_client.model
                    emb_dim = self.embedding_client.dim
                    if memory_fast_path:
                        hybrid_cands, fts_recalled, recalled_episodes = [], [], []
                    else:
                        hybrid_cands, _vec_scores = await asyncio.to_thread(
                            self.store.hybrid_search_memories,
                            scope_key, cues, query_vec if cues or images else None, model=emb_model, dim=emb_dim,
                            limit=24, exclude_ids=pinned_ids, sender_label=sender_label, is_owner=is_owner,
                            include_fallback=False,
                        )
                        fts_recalled = hybrid_cands[: self.config.top_k_memories]
                        recalled_episodes = await asyncio.to_thread(
                            self._recall_episodes,
                            scope_key, search_query, query_vec, model=emb_model, dim=emb_dim,
                            oldest_recent_id=recent_turns[0].id if recent_turns else None,
                        )

                    primary_model = self.config.agy_model if self.config.backend == "agy_acp" else self.current_model_label()
                    user_dt_now, day_start_ts = self.get_user_now()
                    today_str = user_dt_now.date().isoformat()
                    custom_special_days = self.store.list_special_days(scope_key=scope_key, include_disabled=False)
                    today_special_days = resolve_today_special_days(
                        user_dt_now.date(), custom_special_days, scope_key=scope_key
                    )
                    greet_kv_key = f"festival_greet:{scope_key}:{today_str}"
                    greeted_today = self.store.get_kv(greet_kv_key) == "1"
                    assistant_turns_today = (
                        self.store.count_assistant_turns_since(scope_key, day_start_ts)
                        if today_special_days and not greeted_today
                        else 0
                    )
                    spacetime_kwargs = dict(
                        bot_location=self.config.bot_location_label,
                        bot_tz=self.config.bot_timezone,
                        user_location=self._prompt_location(scope_type),
                        user_tz=self.config.user_timezone,
                        custom_special_days=custom_special_days,
                        scope_key=scope_key,
                        greeted_today=greeted_today,
                        assistant_turns_today=assistant_turns_today,
                    )
                    spacetime_note = build_spacetime_note(**spacetime_kwargs)
                    compact_spacetime_note = build_compact_spacetime_note(**spacetime_kwargs)
                    spacetime_date_sig = f"{today_str}:{'1' if (today_special_days and not greeted_today and assistant_turns_today < 4) else '0'}"

                    # 前置专用决策（Gemini Decision 2）：单次 ~150ms 并行完成「记忆语义重排 + 原生 search_web 触发建议 + 任务复杂度分级」
                    allow_native_search = bool(self.config.web_search_enabled and self.config.backend == "agy_acp")
                    want_dynamic_d2 = bool(
                        self.config.backend == "agy_acp"
                        and (
                            str(self.config.dynamic_routing_mode or "fixed").strip().lower() in ("dual", "auto")
                            or bool(self.config.dynamic_effort_enabled)
                        )
                    )
                    preflight_dec = PreflightDecision(used=False)
                    suggest_web_search = False
                    search_stage = ""
                    extra_latency_ms = vec_latency_ms
                    recalled = fts_recalled
                    if memory_fast_path:
                        if want_dynamic_d2:
                            preflight_dec = PreflightDecision(
                                used=True,
                                need_web_search=False,
                                task_complexity="casual",
                                complexity_confidence=0.98,
                                thinking_effort="low",
                                effort_confidence=0.98,
                                latency_ms=0.0,
                            )
                    elif self.decision_client.is_available() and (
                        self.config.decision_memory_rerank or allow_native_search or want_dynamic_d2
                    ):
                        non_pinned_cands = []
                        if self.config.decision_memory_rerank and cues:
                            non_pinned_cands = hybrid_cands or [
                                m for m in self.store.list_memories(scope_key, status="active")
                                if m.id not in pinned_ids
                            ][:40]
                        preflight_dec = await self.decision_client.preflight(
                            user_text=search_query,
                            recent_turns=recent_turns[-4:],
                            spacetime_note=spacetime_note,
                            candidate_memories=non_pinned_cands,
                            top_k=self.config.top_k_memories,
                        )
                        extra_latency_ms += preflight_dec.latency_ms
                        if self.config.decision_memory_rerank and preflight_dec.used and preflight_dec.rejected_memory_ids:
                            rejected = set(preflight_dec.rejected_memory_ids)
                            hybrid_cands = [m for m in hybrid_cands if m.id not in rejected]
                            recalled = fts_recalled = hybrid_cands[:self.config.top_k_memories]
                        if self.config.decision_memory_rerank and preflight_dec.used and preflight_dec.reranked_memory_ids:
                            cand_map = {m.id: m for m in non_pinned_cands}
                            merged: list = []
                            seen_m: set[int] = set()
                            for mid in preflight_dec.reranked_memory_ids:
                                rec = cand_map.get(mid)
                                if rec is not None and rec.id not in seen_m:
                                    seen_m.add(rec.id)
                                    merged.append(rec)
                            for rec in fts_recalled:
                                if rec.id not in seen_m:
                                    seen_m.add(rec.id)
                                    merged.append(rec)
                            recalled = merged[: self.config.top_k_memories]
                        if preflight_dec.used and preflight_dec.need_web_search and allow_native_search:
                            suggest_web_search = True

                    # 严格 O(1) 动态记忆预算打包：实体档案卡优先 + 同主体多样性上限 + 总字符硬预算
                    budget = self.config.top_k_memories
                    pool = list({m.id: m for m in [*recalled, *hybrid_cands]}.values())
                    recalled = pack_memory_budget(
                        pool,
                        max_items=budget,
                        max_chars=int(getattr(self.config, "memory_prompt_char_budget", 480)),
                        max_sonnet=max(0, min(2, budget - 1)),
                        max_per_subject=3,
                    )

                    # 动态模型路由、思考强度自适配与低额度省电降档（agy_acp 生效，优先叠加于三级容灾链之前）
                    dyn_plan = DynamicRoutePlan(
                        used=False,
                        mode="fixed",
                        selected_model=primary_model,
                        base_model=primary_model,
                    )
                    if self.config.backend == "agy_acp":
                        live_catalog = self.agy_model_catalog or (
                            self.backend.model_catalog if isinstance(self.backend, AgyAcpBackend) else {}
                        )
                        dyn_plan = decide_dynamic_model(
                            mode=self.config.dynamic_routing_mode,
                            base_model=self.config.agy_model,
                            catalog=live_catalog,
                            quota_snap=snap,
                            user_text=text,
                            has_images=bool(images),
                            need_web_search=bool(suggest_web_search),
                            d2_used=bool(preflight_dec.used),
                            d2_complexity=preflight_dec.task_complexity,
                            d2_confidence=preflight_dec.complexity_confidence,
                            d2_effort=preflight_dec.thinking_effort,
                            d2_effort_confidence=preflight_dec.effort_confidence,
                            auto_strategy=self.config.dynamic_auto_strategy,
                            dynamic_effort_enabled=bool(self.config.dynamic_effort_enabled),
                            deep_model=self.config.dynamic_deep_model,
                            deep_threshold=float(self.config.dynamic_deep_threshold),
                            casual_effort=self.config.dynamic_casual_effort,
                            standard_effort=self.config.dynamic_standard_effort,
                            deep_effort=self.config.dynamic_deep_effort,
                            boost_on_media_search=bool(self.config.dynamic_boost_on_media_search),
                            quota_saver_enabled=bool(self.config.quota_saver_enabled),
                            quota_saver_threshold_pct=int(self.config.quota_saver_threshold_pct),
                            quota_saver_cross_pool=bool(self.config.quota_saver_cross_pool),
                            quota_saver_model=self.config.quota_saver_model,
                            fallback_models=(self.config.fallback_model_1, self.config.fallback_model_2),
                        )
                        candidates_models, skip_reasons = self._build_candidate_models(
                            snap, primary_override=dyn_plan.selected_model
                        )
                        if dyn_plan.selected_model:
                            primary_model = dyn_plan.selected_model

                    # 表情包智能三态节奏控制：
                    # 1) 连续 2 轮已发表情包且开启了间隔限制 -> 第 3 轮硬休息（blocked），防连续刷屏
                    # 2) 距上次发表情包未满 sticker_min_gap_turns -> 软冷却（soft_cooldown）：仍可见候选库，默认不发，绝佳梗点可破例
                    # 3) 正常窗口 -> 自然克制（normal）
                    min_gap = self.config.sticker_min_gap_turns
                    turns_gap = self.store.turns_since_last_sticker(scope_key)
                    streak = self.store.consecutive_sticker_turns(scope_key)
                    if min_gap > 0 and streak >= 2:
                        sticker_mode = "blocked"
                        allow_sticker = False
                    elif min_gap > 0 and turns_gap is not None and turns_gap < min_gap:
                        sticker_mode = "soft_cooldown"
                        allow_sticker = True
                    else:
                        sticker_mode = "normal"
                        allow_sticker = True

                    sticker_vector_used = False
                    if allow_sticker:
                        recent_aliases = self.store.recent_stickers(
                            scope_key, limit=self.config.sticker_cooldown_turns
                        )
                        if query_vec is not None and self.config.sticker_vector_enabled:
                            candidates = self.store.select_candidate_stickers_hybrid(
                                search_query,
                                query_vec,
                                model=emb_model,
                                dim=emb_dim,
                                recent_aliases=recent_aliases,
                                limit=self.config.max_sticker_candidates,
                            )
                            sticker_vector_used = True
                        else:
                            candidates, recent_aliases = self._select_stickers_for_turn(scope_key, search_query)
                        valid_aliases = tuple(c.alias if isinstance(c, StickerRecord) else str(c) for c in candidates)
                    else:
                        candidates, recent_aliases, valid_aliases = [], [], ()

                    res = None
                    routed_reason = ""
                    used_delta_window = False
                    attempt_errors: list[str] = []
                    int_ctx = IntegrationContext(
                        scope_type=scope_type,
                        scope_key=scope_key,
                        is_owner=is_owner,
                        sender_label=sender_label,
                    )
                    int_ctx_text, int_actions_guide, int_trace = await self.integrations.build_prompt_context_with_trace(
                        int_ctx, text
                    )
                    now = datetime.datetime.now(datetime.timezone.utc)
                    if not preview:
                        self.life.tick(now_utc=now, **self._life_context_kwargs())
                    life_view = self.life.conversation_view(group=scope_key if scope_type == "group" else "",
                                                            sender=sender_id, preview=preview)
                    static_cognition_note, dynamic_life_note = self._split_cognition_and_life_notes(
                        scope_type=scope_type, is_owner=is_owner, user_text=text, now_utc=now, life_view=life_view,
                    )
                    hurt_note = ""
                    cross_note = ""
                    if peer.memory_scope and verified_owner and not explicit_memory(text):
                        if scope_type == "private" and self.cognition.get_profile()["tuning"].get("life_influence") != "off":
                            hurt_note = self.life.private_hurt_note(pair, text, now_ts=now.timestamp())
                        if not hurt_note and not memory_fast_path:
                            cross_note = await asyncio.to_thread(
                                peer_context,
                                self.store, peer.memory_scope, text, query_vec=query_vec, model=emb_model,
                                dim=emb_dim, now_ts=now.timestamp(),
                                last_local_ts=recent_turns[-1].created_at if recent_turns else 0,
                            )
                    dynamic_life_note = "\n".join(p for p in (dynamic_life_note, cross_note, hurt_note) if p)
                    # 跨会话线索仅当轮可见，不允许模型把对端信息重新存进本地长期库。
                    allow_memory = bool(allow_memory and not images and image_status == "none"
                                        and not (cross_note or hurt_note) and safe_detail(text))
                    private_maps_guide = self.cognition.build_private_maps_actions_guide(
                        scope_type=scope_type,
                        is_owner=is_owner,
                    )
                    if private_maps_guide:
                        if int_actions_guide:
                            int_actions_guide = f"{int_actions_guide}\n{private_maps_guide}"
                        else:
                            int_actions_guide = (
                                "可选第三方连接动作（integration_op，平时不需要调用时省略或填 null）：\n"
                                "当主人询问住址周边美食/地点或出发路线耗时时，优先返回可选字段调用地图能力：\n"
                                '"integration_op": {"service": "...", "action": "...", "params": {...}}\n'
                                "当前可用动作：\n" + private_maps_guide
                            )
                    # 权限、静态认知调教、置顶和只读线索有变化时必须真正换窗，确保热窗内无需重复发送静态认知档案。
                    persona_hash = content_sha1(repr((
                        persona_text, tuple(getattr(self.config, k) for k in BRIDGE_KEYS),
                        self.life.is_enabled(), self._prompt_location(scope_type), is_owner,
                        self.cognition.get_profile()["tuning"].get("life_influence"),
                        static_cognition_note,
                        tuple((m.id, m.content) for m in pinned_memories), cross_note, hurt_note,
                    )))
                    life_hash = content_sha1(dynamic_life_note) if dynamic_life_note else "empty"
                    eff_sticker_mode = "blocked" if not allow_sticker else (sticker_mode or "normal")
                    stickers_sig = f"{eff_sticker_mode}:{','.join(valid_aliases)}"
                    # 仅成功的生成可以复用。超时或任务取消后，下一次必须重新发送完整上下文。
                    reset_prompt = preview or self._prompt_scopes.pop(backend_scope, None) != persona_hash
                    summary_rec = self.store.get_session_summary(scope_key)
                    latest_turn_ts = self.store.latest_turn_time(scope_key)
                    active_summary = ""
                    if (
                        summary_rec is not None
                        and not summary_rec.cooled
                        and summary_rec.summary
                        and (latest_turn_ts <= 0 or (time.time() - latest_turn_ts) < 12 * 3600)
                    ):
                        active_summary = summary_rec.summary

                    # 两阶段 L3 情景展开门控：仅在明确追问旧事/续聊或引用旧消息时展开完整 350 字原文，其余用 85 字极简线索索引
                    expand_episodes = bool(quoted_ref is not None or wants_episode_detail(search_query))
                    sent_prompt_chars = 0
                    for idx, cand_model in enumerate(candidates_models):
                        cur_reason = ""
                        if cand_model != primary_model:
                            cur_reason = skip_reasons.get(primary_model) or (attempt_errors[-1] if attempt_errors else "主模型暂不可用")
                        runtime_note = self._format_runtime_note(
                            active_model=cand_model,
                            primary_model=primary_model,
                            routed_reason=cur_reason,
                        )
                        full_bundle = build_turn_prompt(
                            persona_text=persona_text,
                            schema=self.schema,
                            scope_type=scope_type,
                            scope_name=scope_name,
                            sender_label=sender_label,
                            is_owner=is_owner,
                            current_text=text,
                            recent_turns=recent_turns,
                            recalled_memories=recalled,
                            pinned_memories=pinned_memories,
                            recalled_episodes=recalled_episodes,
                            expand_episodes=expand_episodes,
                            user_tz=self.config.user_timezone,
                            rolling_summary=active_summary,
                            quoted_ref=quoted_ref,
                            quoted_raw_text=ref_raw_text,
                            image_status=image_status,
                            available_stickers=candidates,
                            allow_memory_write=allow_memory,
                            allow_sticker=allow_sticker,
                            sticker_mode=sticker_mode,
                            runtime_context_note=runtime_note,
                            spacetime_note=spacetime_note,
                            topic_gap_sec=self.config.turn_topic_gap_sec,
                            allow_native_web_search=allow_native_search,
                            suggest_web_search=suggest_web_search,
                            integration_context=int_ctx_text,
                            integration_actions_guide=int_actions_guide,
                            cognition_note=static_cognition_note,
                            dynamic_life_note=dynamic_life_note,
                            owner_name=self.get_owner_display_name(),
                            allow_mood_op=self.life.is_enabled(),
                        )
                        is_warm = bool(
                            not reset_prompt and self.config.incremental_window_enabled
                            and self.backend.has_warm_session(
                                backend_scope,
                                target_model=cand_model,
                                persona_hash=persona_hash,
                                max_age_sec=float(self.config.window_max_age_hours) * 3600.0,
                                max_tokens=int(self.config.window_max_tokens),
                                max_turns=int(self.config.window_max_turns),
                            )
                        )
                        if is_warm:
                            inj_mem_ids, inj_ep_ids = self.backend.get_session_injected_ids(backend_scope)
                            delta_state = self.backend.get_session_delta_state(backend_scope)
                            delta_life_note = "" if (delta_state.get("life_hash") == life_hash) else dynamic_life_note
                            reuse_stickers = bool(
                                eff_sticker_mode != "blocked" and delta_state.get("stickers_sig") == stickers_sig
                            )
                            delta_spacetime = (
                                compact_spacetime_note
                                if (delta_state.get("spacetime_date") == spacetime_date_sig)
                                else spacetime_note
                            )
                            delta_bundle = build_delta_turn_prompt(
                                schema=self.schema,
                                scope_type=scope_type,
                                sender_label=sender_label,
                                is_owner=is_owner,
                                current_text=text,
                                new_memories=[m for m in [*pinned_memories, *recalled] if m.id not in inj_mem_ids],
                                new_episodes=[ep for ep in recalled_episodes if ep.id not in inj_ep_ids],
                                expand_episodes=expand_episodes,
                                user_tz=self.config.user_timezone,
                                quoted_ref=quoted_ref,
                                quoted_raw_text=ref_raw_text,
                                image_status=image_status,
                                available_stickers=candidates,
                                allow_memory_write=allow_memory,
                                allow_sticker=allow_sticker,
                                sticker_mode=sticker_mode,
                                reuse_stickers=reuse_stickers,
                                runtime_context_note=runtime_note,
                                spacetime_note=delta_spacetime,
                                allow_native_web_search=allow_native_search,
                                suggest_web_search=suggest_web_search,
                                integration_context=int_ctx_text,
                                integration_actions_guide=int_actions_guide,
                                cognition_note=delta_life_note,
                                allow_mood_op=self.life.is_enabled(),
                            )
                            send_prompt = delta_bundle.prompt_text
                            fallback_prompt = full_bundle.prompt_text
                        else:
                            send_prompt = full_bundle.prompt_text
                            fallback_prompt = ""
                        try:
                            res = await self.backend.generate(
                                ReplyRequest(
                                    scope_key=backend_scope,
                                    reset_scope=reset_prompt,
                                    prompt_text=send_prompt,
                                    full_prompt_fallback=fallback_prompt,
                                    schema=full_bundle.schema,
                                    images=images,
                                    valid_stickers=valid_aliases,
                                    allow_memory=allow_memory,
                                    allow_sticker_hint=allow_sticker,
                                    model_override=cand_model if self.config.backend == "agy_acp" else "",
                                )
                            )
                            sent_prompt_chars = len(send_prompt)
                            used_delta_window = is_warm
                            self.backend.record_session_injection(
                                backend_scope,
                                persona_hash=persona_hash,
                                memory_ids=[m.id for m in pinned_memories] + [m.id for m in recalled],
                                episode_ids=[ep.id for ep in recalled_episodes],
                                has_images=bool(images),
                                life_hash=life_hash,
                                stickers_sig=stickers_sig,
                                spacetime_date=spacetime_date_sig,
                            )
                            if not preview:
                                self._prompt_scopes[backend_scope] = persona_hash
                                if len(self._prompt_scopes) > 128:
                                    self._prompt_scopes.pop(next(iter(self._prompt_scopes)))
                            self._model_cooldowns.pop(cand_model, None)
                            routed_reason = cur_reason if cand_model != primary_model else ""
                            break
                        except Exception as model_err:
                            reset_prompt = True
                            err_brief = f"{type(model_err).__name__}: {model_err}" if str(model_err) else type(model_err).__name__
                            attempt_errors.append(f"{cand_model}({err_brief[:120]})")
                            # 若模型下架或目录变动导致调用失败，立即静默重拉最新 ACP 目录以便后续自动适配
                            err_low = err_brief.lower()
                            if isinstance(self.backend, AgyAcpBackend) and any(
                                kw in err_low for kw in ("未提供模型", "not found", "deprecated", "unsupported model", "invalid model")
                            ):
                                try:
                                    refreshed = await self.backend.refresh_catalog()
                                    if refreshed:
                                        self.agy_model_catalog = filter_and_sort_models(refreshed)
                                        self._last_catalog_refresh = time.time()
                                except Exception:
                                    pass
                            if self.config.backend == "agy_acp" and self.config.model_cooldown_sec > 0:
                                self._model_cooldowns[cand_model] = (
                                    time.monotonic() + self.config.model_cooldown_sec,
                                    err_brief[:120],
                                )
                            if idx + 1 < len(candidates_models):
                                print(
                                    f"Model failover: {cand_model} failed ({err_brief}), trying {candidates_models[idx + 1]}",
                                    flush=True,
                                )
                                continue
                            raise RuntimeError(f"所有路由模型均失败: {'; '.join(attempt_errors)}") from model_err

                    assert res is not None
                    primary_mood = extract_mood_op(res.raw_text) if self.life.is_enabled() else None
                except Exception as err:
                    _record_failure(err)
                    raise

                # 第三方连接受控读写动作执行（含权限校验 + 最多 1 次查询汇总 Followup 闭环）
                integration_action_info: dict | None = None
                integration_media_info: dict | None = None
                if res.integration_op:
                    op_svc = str(res.integration_op.get("service") or "").strip()
                    if op_svc == "owner_maps":
                        act_res = await self.cognition.execute_private_map_op(
                            res.integration_op,
                            scope_type=scope_type,
                            is_owner=is_owner,
                        )
                    else:
                        act_res = await self.integrations.execute_op(res.integration_op, int_ctx)
                    if act_res is not None:
                        integration_action_info = {
                            "service": str(res.integration_op.get("service") or ""),
                            "action": str(res.integration_op.get("action") or ""),
                            "ok": act_res.ok,
                            "summary": act_res.summary,
                            "error": act_res.error,
                        }
                        if act_res.ok and act_res.media_bytes and len(act_res.media_bytes) <= 4 * 1024 * 1024:
                            ext = image_extension(act_res.media_bytes)
                            if ext in (".jpg", ".png", ".webp", ".gif"):
                                mime_map = {
                                    ".jpg": "image/jpeg",
                                    ".png": "image/png",
                                    ".webp": "image/webp",
                                    ".gif": "image/gif",
                                }
                                integration_media_info = {
                                    "mime": mime_map[ext],
                                    "b64": base64.b64encode(act_res.media_bytes).decode("ascii"),
                                    "caption": (act_res.media_caption or "")[:80],
                                }
                                integration_action_info["has_media"] = True
                        act_trace = self.integrations.build_action_trace(
                            res.integration_op,
                            act_res,
                            has_media=bool(integration_media_info),
                        )
                        integration_action_info["display_name"] = act_trace["display_name"]
                        integration_action_info["short_name"] = act_trace["short_name"]
                        integration_action_info["label"] = act_trace["label"]
                        int_trace.append(act_trace)
                        if act_res.ok and act_res.needs_followup:
                            try:
                                fu_runtime_note = self._format_runtime_note(
                                    active_model=res.model_name,
                                    primary_model=primary_model,
                                    routed_reason=routed_reason,
                                )
                                fu_bundle = build_turn_prompt(
                                    persona_text=persona_text,
                                    schema=self.schema,
                                    scope_type=scope_type,
                                    scope_name=scope_name,
                                    sender_label=sender_label,
                                    is_owner=is_owner,
                                    current_text=text,
                                    recent_turns=recent_turns,
                                    recalled_memories=recalled,
                                    pinned_memories=pinned_memories,
                                    recalled_episodes=recalled_episodes,
                                    user_tz=self.config.user_timezone,
                                    quoted_ref=quoted_ref,
                                    quoted_raw_text=ref_raw_text,
                                    image_status=image_status,
                                    available_stickers=candidates,
                                    allow_memory_write=allow_memory,
                                    allow_sticker=allow_sticker,
                                    sticker_mode=sticker_mode,
                                    runtime_context_note=fu_runtime_note,
                                    spacetime_note=spacetime_note,
                                    topic_gap_sec=self.config.turn_topic_gap_sec,
                                    allow_native_web_search=False,
                                    integration_context=int_ctx_text,
                                    integration_result_note=act_res.summary,
                                    cognition_note=static_cognition_note,
                                    dynamic_life_note=dynamic_life_note,
                                    owner_name=self.get_owner_display_name(),
                                    allow_mood_op=self.life.is_enabled(),
                                )
                                fu_res = await self.backend.generate(
                                    ReplyRequest(
                                        scope_key=backend_scope,
                                        prompt_text=fu_bundle.prompt_text,
                                        schema=fu_bundle.schema,
                                        images=images,
                                        valid_stickers=valid_aliases,
                                        allow_memory=allow_memory,
                                        allow_sticker_hint=allow_sticker,
                                        model_override=res.model_name if self.config.backend == "agy_acp" else "",
                                    )
                                )
                                extra_latency_ms += fu_res.latency_ms
                                res = fu_res
                            except Exception as fu_err:
                                integration_action_info["followup_error"] = type(fu_err).__name__
                                # 兜底把查询结果直接展示，绝不让用户白问
                                fallback_text = act_res.summary
                                res.reply = fallback_text
                                res.reply_bubbles = (fallback_text,)
                        elif op_svc == "spotify" or (not act_res.ok and (not res.reply or act_res.error == "owner_only")):
                            res.reply = act_res.summary
                            res.reply_bubbles = (act_res.summary,)

                # 后置极简质检：Decision 2 毫秒级门控 → pass 直接放行 / rewrite 打回原主力模型自修 1 次
                first_pass_queries = list(res.web_search_queries)
                all_search_queries = list(first_pass_queries)
                has_web_search = bool(first_pass_queries)
                if has_web_search:
                    search_stage = "preflight" if suggest_web_search else "native"

                seen_ids = pinned_ids | {m.id for m in recalled}
                draft_missed = (
                    self.store.search_memories_for_draft(scope_key, res.reply, exclude_ids=seen_ids, limit=6)
                    if res.reply
                    else []
                )
                review_res = await self.post_reviewer.review(
                    config=self.config,
                    store=self.store,
                    scope_key=scope_key,
                    scope_type=scope_type,
                    user_text=text,
                    draft_reply=res.reply,
                    spacetime_note=spacetime_note,
                    pinned_memories=pinned_memories,
                    recalled_memories=recalled,
                    draft_missed_memories=draft_missed,
                    persona_text=persona_text,
                    recent_turns=recent_turns[-4:],
                    routed_from=primary_model if routed_reason else "",
                    decision_client=self.decision_client,
                    has_web_search=has_web_search,
                    has_images=bool(images),
                )
                if has_web_search:
                    review_res.search_triggered = True
                    review_res.search_stage = search_stage

                # 罕见大错分流：按诊断（可选要求先调用原生 search_web）打回主模型重答，硬限最多 1 次防死循环
                rewrite_latency_ms = 0.0
                if review_res.action == "rewrite":
                    try:
                        rw_runtime_note = self._format_runtime_note(
                            active_model=res.model_name,
                            primary_model=primary_model,
                            routed_reason=routed_reason,
                        )
                        rw_bundle = build_turn_prompt(
                            persona_text=persona_text,
                            schema=self.schema,
                            scope_type=scope_type,
                            scope_name=scope_name,
                            sender_label=sender_label,
                            is_owner=is_owner,
                            current_text=text,
                            recent_turns=recent_turns,
                            recalled_memories=recalled,
                            pinned_memories=pinned_memories,
                            recalled_episodes=recalled_episodes,
                            user_tz=self.config.user_timezone,
                            quoted_ref=quoted_ref,
                            quoted_raw_text=ref_raw_text,
                            image_status=image_status,
                            available_stickers=candidates,
                            allow_memory_write=allow_memory,
                            allow_sticker=allow_sticker,
                            sticker_mode=sticker_mode,
                            runtime_context_note=rw_runtime_note,
                            spacetime_note=spacetime_note,
                            topic_gap_sec=self.config.turn_topic_gap_sec,
                            allow_native_web_search=allow_native_search,
                            suggest_web_search=bool(allow_native_search and review_res.need_search),
                            rewrite_feedback=review_res.rewrite_feedback,
                            cognition_note=static_cognition_note,
                            dynamic_life_note=dynamic_life_note,
                            owner_name=self.get_owner_display_name(),
                            allow_mood_op=self.life.is_enabled(),
                        )
                        rw_res = await self.backend.generate(
                            ReplyRequest(
                                scope_key=backend_scope,
                                prompt_text=rw_bundle.prompt_text,
                                schema=rw_bundle.schema,
                                images=images,
                                valid_stickers=valid_aliases,
                                allow_memory=allow_memory,
                                allow_sticker_hint=allow_sticker,
                                model_override=res.model_name if self.config.backend == "agy_acp" else "",
                            )
                        )
                        rewrite_latency_ms = rw_res.latency_ms
                        res = rw_res
                        review_res.final_reply = rw_res.reply
                        review_res.revised = True
                        review_res.rewritten_by_primary = True
                        if rw_res.web_search_queries:
                            all_search_queries = list(dict.fromkeys([*first_pass_queries, *rw_res.web_search_queries]))
                            review_res.search_triggered = True
                            review_res.search_stage = "postflight"
                            search_stage = "postflight"
                    except Exception as rw_err:
                        review_res.error = f"重答失败:{type(rw_err).__name__}"

                final_reply = review_res.final_reply
                # 本轮的临时引用或不应记忆的内容也不能通过模型热窗口留到下一轮。
                exclude_reply = bool(cross_note or hurt_note or not safe_detail(text)
                                     or (final_reply and not safe_detail(final_reply)))
                if exclude_reply:
                    self._prompt_scopes.pop(backend_scope, None)
                final_bubbles = list(res.reply_bubbles) if res.reply_bubbles else ([final_reply] if final_reply else [])
                review_badge = review_res.metric_badge()
                total_latency_ms = round(res.latency_ms + extra_latency_ms + review_res.latency_ms + rewrite_latency_ms, 1)

                # 解析选中的表情包（冷却轮强制为空；正常轮支持别名精准匹配 + FTS5 语义兜底）
                chosen_sticker: StickerRecord | None = None
                chosen_alias = ""
                chosen_file = ""
                if allow_sticker and res.sticker:
                    chosen_sticker = self.store.resolve_sticker(res.sticker, recent_aliases=recent_aliases)
                    if chosen_sticker is not None:
                        chosen_alias = chosen_sticker.alias
                        chosen_file = chosen_sticker.file_name
                        if persist_turns:
                            self.store.mark_sticker_used(chosen_alias)
                    elif res.sticker in STICKERS:
                        chosen_alias = res.sticker
                        chosen_file = STICKERS[res.sticker]

                if persist_turns:
                    image_note = f"附带{len(images)}张图" if images else ""
                    archived_media = self._archive_turn_images(images) if images else ()
                    self.store.append_turn(
                        scope_key,
                        role="user",
                        sender_id=sender_id,
                        sender_label=sender_label,
                        msg_id=msg_id,
                        reply_to_msg_id=ref_msg_id,
                        content=text,
                        image_note=image_note,
                        media_files=archived_media,
                    )
                    self.store.append_turn(
                        scope_key,
                        role="assistant",
                        sender_id="dafeiyu",
                        sender_label="大肥鱼",
                        content=final_reply or f"[表情包:{chosen_alias}]",
                        sticker=chosen_alias,
                        exclude_recall=exclude_reply,
                    )
                    if today_special_days and not greeted_today and reply_mentions_special_day_greeting(final_reply, today_special_days):
                        self.store.set_kv(greet_kv_key, "1")
                    if recalled:
                        self.store.record_memory_recalls(scope_key, [m.id for m in recalled])
                    memory_op_label = ""
                    memory_saved = False
                    if allow_memory:
                        op = res.memory_op or {}
                        if verified_owner and not ref_msg_id and not ref_raw_text and op.get("action", "none") == "none":
                            op = explicit_memory(text) or op
                        if op.get("action") == "update" and (
                            type(op.get("target_id")) is not int or op["target_id"] not in seen_ids
                            or (scope_type == "group" and not is_owner)
                        ):
                            op = {"action": "none"}
                        if scope_type == "group" and not is_owner and op.get("action") == "add":
                            # 群友说的话只能作为群内的日常线索，不修改主人资料或占据核心常驻槽。
                            op = dict(op, subject=sender_label, tier="sonnet", importance=3)
                        if op.get("action") in ("add", "update") and not safe_detail(str(op.get("content") or "")):
                            op = {"action": "none", "target_id": None, "content": ""}
                        res.memory_op = op
                        act = str(op.get("action") or "none").strip()
                        op_content = str(op.get("content") or "").strip()
                        new_mem_vec = None
                        dup_hit = None
                        if act in ("add", "update") and op_content and self.embedding_client.is_available():
                            prior_tags = next((m.trigger_tags for m in [*pinned_memories, *recalled]
                                               if act == "update" and m.id == op.get("target_id")), "")
                            doc = memory_document(op_content, clean_tags(op.get("trigger_tags")) or prior_tags)
                            mem_emb = await self.embedding_client.embed_content(
                                text=doc,
                                task_type="RETRIEVAL_DOCUMENT",
                                timeout_sec=5.0,
                            )
                            if mem_emb.used and mem_emb.vector is not None:
                                new_mem_vec = mem_emb.vector
                                if act == "add":
                                    dup_hit = self.store.find_similar_active_memory(
                                        scope_key,
                                        new_mem_vec,
                                        model=emb_model,
                                        dim=len(new_mem_vec),
                                        min_score=self.config.memory_dedup_threshold,
                                    )
                        if dup_hit is not None and not has_new_detail(dup_hit[0].content, op_content):
                            memory_op_label = "语义去重跳过"
                        else:
                            default_subj = self.get_owner_display_name() if is_owner else sender_label
                            conflict_superseded = False
                            can_auto_supersede = bool(scope_type == "private" or is_owner)
                            if act == "add" and op_content and new_mem_vec is not None and can_auto_supersede:
                                conflict_rec = None
                                op_subj = str(op.get("subject") or default_subj or "").strip()
                                if (
                                    dup_hit is not None
                                    and not dup_hit[0].pinned
                                    and not dup_hit[0].tier_locked
                                    and dup_hit[0].category != "entity_dossier"
                                    and detect_conflict_update(dup_hit[0].content, op_content)
                                ):
                                    conflict_rec = dup_hit[0]
                                else:
                                    c_hit = self.store.find_conflict_candidate_memory(
                                        scope_key,
                                        new_mem_vec,
                                        model=emb_model,
                                        dim=len(new_mem_vec),
                                        subject=op_subj,
                                        min_score=float(getattr(self.config, "memory_conflict_threshold", 0.78)),
                                    )
                                    if c_hit is not None and detect_conflict_update(c_hit[0].content, op_content):
                                        conflict_rec = c_hit[0]
                                if conflict_rec is not None:
                                    merged_tags = clean_tags(
                                        ",".join(p for p in (str(op.get("trigger_tags") or ""), conflict_rec.trigger_tags) if p)
                                    )
                                    op = dict(
                                        op,
                                        action="update",
                                        target_id=conflict_rec.id,
                                        trigger_tags=merged_tags,
                                    )
                                    res.memory_op = op
                                    act = "update"
                                    doc = memory_document(op_content, merged_tags)
                                    conflict_superseded = True
                            mem_id = self.store.apply_memory_op(scope_key, op, default_subject=default_subj)
                            if mem_id is not None:
                                memory_saved = True
                                tier_tag = str(op.get("tier") or "").strip().lower()
                                tier_suffix = (
                                    "(待确认Mythos)"
                                    if tier_tag == "mythos"
                                    else (f"({tier_tag.capitalize()})" if tier_tag in ("opus", "sonnet") else "")
                                )
                                base_lbl = "冲突覆写更新" if conflict_superseded else ("更新记忆" if act == "update" else "新增记忆")
                                memory_op_label = base_lbl + tier_suffix
                                if new_mem_vec is not None:
                                    self.store.upsert_memory_vector(
                                        mem_id,
                                        model=emb_model,
                                        dim=len(new_mem_vec),
                                        content_hash=content_sha1(doc),
                                        vec=new_mem_vec,
                                    )
                                for sd_item in (extract_special_days_from_text(op_content) if is_owner else []):
                                    try:
                                        self.store.upsert_special_day(
                                            scope_key=scope_key,
                                            name=sd_item["name"],
                                            calendar=sd_item["calendar"],
                                            month=sd_item["month"],
                                            day=sd_item["day"],
                                            year=sd_item["year"],
                                            greeting_hint=sd_item["greeting_hint"],
                                            note=sd_item["note"],
                                            source="learned",
                                        )
                                    except ValueError:
                                        continue
                else:
                    memory_op_label = ""
                    memory_saved = False

                life_after: dict = {}
                parsed_mood_op = (extract_mood_op(res.raw_text) or primary_mood) if self.life.is_enabled() else None
                try:
                    life_after = self._apply_chat_mood(
                        life_view, scope_key=scope_key, sender_id=sender_id, is_owner=is_owner,
                        text=text, reply=final_reply, mood_op=parsed_mood_op, peer=peer,
                        group=scope_type == "group", preview=preview, pair=pair, prior_turns=recent_turns,
                        quoted=bool(ref_msg_id or ref_raw_text or images), hurt_note=hurt_note,
                    )
                except Exception as err:
                    logger.debug("更新大肥鱼对话心境跳过: %s", err)

                note_parts: list[str] = []
                if dyn_plan.used and dyn_plan.reason:
                    note_parts.append(f"动态({dyn_plan.reason})")
                if routed_reason:
                    note_parts.append(f"已路由({primary_model} -> {res.model_name}: {routed_reason})")
                metric_note = " · ".join(note_parts)[:240]
                self.metrics.append(
                    TurnMetric(
                        ts=datetime.datetime.now().strftime("%H:%M:%S"),
                        channel=channel,
                        scope_key=scope_key,
                        backend=res.backend_name,
                        model=res.model_name,
                        latency_ms=total_latency_ms,
                        sticker=chosen_alias,
                        ok=True,
                        note=metric_note,
                        memory_op=memory_op_label,
                        review_status=review_badge,
                        integrations_trace=tuple(int_trace),
                    )
                )
                return {
                    "reply": final_reply,
                    "reply_bubbles": final_bubbles,
                    "exclude_recall": exclude_reply,
                    "sticker": chosen_alias,
                    "sticker_file": chosen_file,
                    "memory_op": res.memory_op,
                    "memory_saved": memory_saved,
                    "latency_ms": total_latency_ms,
                    "backend": res.backend_name,
                    "model": res.model_name,
                    "routed_from": primary_model if routed_reason else "",
                    "routed_reason": routed_reason,
                    "usage": res.usage,
                    "recalled_memories": len(pinned_memories) + len(recalled),
                    "candidate_stickers": len(candidates),
                    "review": review_res.to_dict(),
                    "decision": preflight_dec.to_dict(),
                    "dynamic_routing": dyn_plan.to_dict(),
                    "integration_action": integration_action_info,
                    "integration_media": integration_media_info,
                    "life_mood": (
                        {
                            "mood_key": life_after.get("mood_key", ""),
                            "mood_label": life_after.get("mood_label", ""),
                            "mood": (life_after.get("vitals") or {}).get("mood"),
                            "bot_clock_hm": life_after.get("bot_clock_hm", ""),
                            "source": (life_after.get("chat_event") or {}).get("source", ""),
                            "reason": (life_after.get("chat_event") or {}).get("reason", ""),
                        }
                        if life_after
                        else None
                    ),
                    "integrations_trace": list(int_trace),
                    "vector_search": {
                        "used": query_vec is not None,
                        "latency_ms": round(vec_latency_ms, 1),
                        "provider": vec_provider,
                        "failed_over": vec_failed_over,
                        "skipped_by_breaker": vec_skipped,
                        "recalled_episodes": len(recalled_episodes),
                        "sticker_vector_used": sticker_vector_used,
                    },
                    "window": {
                        "mode": "delta" if used_delta_window else "full",
                        "turns_in_window": self.backend.get_session_snapshot(scope_key).get("turns_in_window", 1),
                        "tokens": self.backend.get_session_snapshot(scope_key).get("tokens", 0),
                        "prompt_chars": sent_prompt_chars,
                        "memory_fast_path": memory_fast_path,
                        "episode_mode": ("none" if not recalled_episodes else ("expanded" if expand_episodes else "compact")),
                    },
                    "memory_fast_path": memory_fast_path,
                    "web_search": (
                        {
                            "ok": True,
                            "provider": "agy_native:search_web",
                            "queries": all_search_queries[:6],
                            "stage": review_res.search_stage or search_stage,
                        }
                        if all_search_queries
                        else None
                    ),
                }
        finally:
            if isinstance(self.backend, AgyAcpBackend):
                self.backend.schedule_deferred_quota_refresh(
                    delay_sec=4.0,
                    is_busy=self.limiter.lock.locked,
                )
            if persist_turns:
                self.schedule_vector_sync(delay_sec=3.0)
                if self.config.backend == "agy_acp" and hasattr(self.backend, "get_session_snapshot"):
                    ws = self.backend.get_session_snapshot(scope_key)
                    if (
                        not ws.get("in_image_grace")
                        and (
                            int(ws.get("tokens") or 0) >= int(self.config.window_max_tokens)
                            or int(ws.get("turns_in_window") or 0) >= int(self.config.window_max_turns)
                        )
                    ):
                        self.schedule_scope_compaction(scope_key, delay_sec=4.0, reason="capacity")

    def get_status_snapshot(self) -> dict:
        stickers_all = self.store.list_stickers()
        stickers_enabled = [s for s in stickers_all if s.enabled]
        latencies = [m.latency_ms for m in self.metrics if m.ok and m.latency_ms > 0]
        p50 = round(statistics.median(latencies), 1) if latencies else 0.0
        # 同步后端后台异步刷新得到的最新配额快照
        guard = getattr(self.backend, "quota_guard", None)
        cached = getattr(guard, "cached_snapshot", None)
        if cached is not None and (self.last_quota is None or cached.checked_at >= self.last_quota.checked_at):
            self.last_quota = cached
        quota_dict = self.last_quota.to_dict() if self.last_quota is not None else None
        backends = self.available_backends()
        cur_backend_info = backends.get(self.config.backend) or {}
        cur_model_id = self.current_model_label()
        cur_model_display = (cur_backend_info.get("model_labels") or {}).get(cur_model_id, cur_model_id)
        int_summary = self.integrations.list_summary()
        return {
            "version": __version__,
            "owner_name": self.get_owner_display_name(),
            "group_name": self.get_default_group_name(),
            "qq_ready": self.qq_ready,
            "backend": self.config.backend,
            "model": cur_model_id,
            "model_display": cur_model_display,
            "available_backends": backends,
            "routing": self.get_routing_config(),
            "post_review": {
                "mode": self.config.post_review_mode,
                "strategy": "decision_self_revise",
                "decision_enabled": self.config.decision_enabled,
                "decision_model": self.config.decision_model,
                "decision_memory_rerank": self.config.decision_memory_rerank,
                "decision_key_configured": self.config.has_gemini_api_key(),
                "gemini_api_provider": self.config.gemini_api_provider,
                "web_search_enabled": self.config.web_search_enabled,
                "web_search_mode": "native_tool",
                "web_search_available": bool(self.config.web_search_enabled and self.config.backend == "agy_acp"),
            },
            "vectors": self.get_vector_status(),
            "spacetime": self.get_spacetime_snapshot(),
            "integrations_enabled": int_summary["enabled_count"],
            "integrations_installed": int_summary["installed_count"],
            "cognition_mood": str(self.cognition.get_profile().get("impression", {}).get("mood") or "元气值班中"),
            "strict_tos_mode": self.config.strict_tos_mode,
            "quota": quota_dict,
            "stickers_total": len(stickers_all),
            "stickers_enabled": len(stickers_enabled),
            "scopes": self.console_scopes(),
            "p50_latency_ms": p50,
            "recent_metrics": [
                {
                    "ts": m.ts,
                    "channel": m.channel,
                    "scope_key": m.scope_key,
                    "backend": m.backend,
                    "model": m.model,
                    "latency_ms": m.latency_ms,
                    "sticker": m.sticker,
                    "ok": m.ok,
                    "note": m.note,
                    "memory_op": m.memory_op,
                    "review_status": m.review_status,
                    "integrations_trace": list(m.integrations_trace),
                }
                for m in reversed(self.metrics)
            ],
            "guardrails": self.get_guardrails(),
        }
