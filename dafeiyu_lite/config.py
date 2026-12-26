"""应用配置、持久化非敏感设置与官方二进制发现。"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .api_secrets import ApiSecretStore, GeminiApiCredentials, VALID_GEMINI_PROVIDERS, mask_secret


PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def _private_share_target() -> str:
    """反向分享权限只对保存时绑定的主人和群有效。设置文件中不保存实际身份。"""
    parts = [os.getenv(name, "").strip() for name in (
        "QQ_OWNER_PRIVATE_OPENID", "QQ_GROUP_OPENID", "QQ_OWNER_GROUP_OPENID",
    )]
    if not parts[0] or not parts[1]:
        return ""
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


# 决策、主力原生联网查证与多模态向量推荐默认参数
DEFAULT_WEB_SEARCH_THRESHOLD = 0.68
DEFAULT_DECISION_REWRITE_THRESHOLD = 0.72
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-2"
DEFAULT_EMBEDDING_DIM = 768
DEFAULT_EPISODE_MIN_SCORE = 0.65
DEFAULT_MEMORY_DEDUP_THRESHOLD = 0.88

# 长寿命 ACP 窗口、后台热压缩与定期记忆整理默认参数
DEFAULT_WINDOW_MAX_TOKENS = 30000
DEFAULT_WINDOW_MAX_TURNS = 25
DEFAULT_WINDOW_MAX_AGE_HOURS = 48
DEFAULT_COMPACT_IDLE_MINUTES = 30
DEFAULT_COMPACT_MIN_NEW_TURNS = 8
DEFAULT_CONSOLIDATE_MIN_MEMORIES = 100
DEFAULT_CONSOLIDATE_MIN_CHARS = 8000
DEFAULT_CONSOLIDATE_MIN_DELTA = 20
DEFAULT_TIER_CLASSIFY_INTERVAL_HOURS = 72

# 仅持久化非敏感运行选项，严禁保存任何密钥或 OpenID
PERSISTED_FIELDS = (
    "backend",
    "agy_model",
    "codex_effort",
    "model_routing_enabled",
    "fallback_model_1",
    "fallback_model_2",
    "model_cooldown_sec",
    "dynamic_routing_mode",
    "dynamic_auto_strategy",
    "dynamic_effort_enabled",
    "dynamic_deep_model",
    "dynamic_deep_threshold",
    "dynamic_casual_effort",
    "dynamic_standard_effort",
    "dynamic_deep_effort",
    "dynamic_boost_on_media_search",
    "quota_saver_enabled",
    "quota_saver_threshold_pct",
    "quota_saver_cross_pool",
    "quota_saver_model",
    "strict_tos_mode",
    "max_turns",
    "top_k_memories",
    "media_link_window_sec",
    "max_requests_per_hour",
    "max_sticker_candidates",
    "sticker_cooldown_turns",
    "sticker_min_gap_turns",
    "owner_name",
    "bot_location_label",
    "bot_timezone",
    "user_location_label",
    "user_timezone",
    "post_review_mode",
    "decision_enabled",
    "decision_model",
    "decision_memory_rerank",
    "decision_rewrite_threshold",
    "web_search_enabled",
    "web_search_threshold",
    "gemini_api_provider",
    "embedding_enabled",
    "embedding_model",
    "embedding_dim",
    "group_memory_to_private",
    "group_mood_to_private",
    "private_memory_to_group",
    "private_mood_to_group",
    "episode_recall_enabled",
    "episode_min_score",
    "memory_dedup_threshold",
    "sticker_vector_enabled",
    "api_failover_enabled",
    "incremental_window_enabled",
    "window_max_tokens",
    "window_max_turns",
    "window_max_age_hours",
    "compact_idle_minutes",
    "compact_min_new_turns",
    "consolidation_enabled",
    "consolidate_min_memories",
    "consolidate_min_chars",
    "consolidate_min_delta",
    "consolidation_model",
    "tier_classify_interval_hours",
    "proactive_festival_enabled",
    "proactive_festival_hour",
    "memory_auto_backup_enabled",
    "memory_auto_backup_keep",
)


logger = logging.getLogger(__name__)

# 控制台写入和启动时读取共用同一组边界。
_SETTING_BOUNDS = {
    "max_requests_per_hour": (1, 300),
    "max_turns": (1, 30),
    "top_k_memories": (1, 25),
    "media_link_window_sec": (5, 120),
    "max_sticker_candidates": (3, 30),
    "sticker_min_gap_turns": (0, 10),
    "model_cooldown_sec": (0, 600),
    "embedding_dim": (128, 3072),
    "window_max_tokens": (5000, 60000),
    "window_max_turns": (4, 100),
    "window_max_age_hours": (1, 168),
    "compact_idle_minutes": (5, 360),
    "compact_min_new_turns": (2, 40),
    "consolidate_min_memories": (20, 2000),
    "consolidate_min_chars": (1000, 100000),
    "consolidate_min_delta": (5, 200),
    "proactive_festival_hour": (0, 23),
    "memory_auto_backup_keep": (1, 7),
    "dynamic_deep_threshold": (0.4, 0.95),
    "quota_saver_threshold_pct": (5, 50),
    "decision_rewrite_threshold": (0.1, 0.99),
    "web_search_threshold": (0.1, 0.99),
    "episode_min_score": (0.1, 0.99),
    "memory_dedup_threshold": (0.1, 0.99),
    "memory_conflict_threshold": (0.55, 0.98),
    "memory_prompt_char_budget": (180, 1600),
    "entity_dossier_min_items": (3, 20),
}


def clamp_setting(key: str, value: int | float) -> int | float:
    low, high = _SETTING_BOUNDS[key]
    return max(low, min(high, value))


def _parse_setting(key: str, value: object, current: object) -> object:
    if isinstance(current, bool):
        if isinstance(value, (str, bool, int)):
            token = str(value).strip().lower()
            if token in ("true", "1", "false", "0"):
                return token in ("true", "1")
        raise ValueError
    if isinstance(current, str) and isinstance(value, str):
        return value.strip()
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError
    if isinstance(current, int):
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        number = int(value)
    elif isinstance(current, float):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
    else:
        raise ValueError
    if key in _SETTING_BOUNDS:
        return clamp_setting(key, number)
    if number < (1 if key == "tier_classify_interval_hours" else 0) or number > 2**63 - 1:
        raise ValueError
    return number


def resolve_codex_bin() -> str | None:
    """按环境变量、PATH 和官方桌面安装目录解析 codex 可执行文件路径。"""
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    in_path = shutil.which("codex")
    if in_path:
        return in_path

    for unix_cand in (
        Path.home() / ".local" / "bin" / "codex",
        Path.home() / ".npm-global" / "bin" / "codex",
        Path("/usr/local/bin/codex"),
    ):
        if unix_cand.is_file():
            return str(unix_cand)

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates = sorted(
            Path(local_app).glob("OpenAI/Codex/bin/*/codex.exe"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return str(candidates[0])
    return None


def resolve_agy_bin() -> str | None:
    """按环境变量、PATH 和默认安装路径解析 agy 可执行文件路径。"""
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    in_path = shutil.which("agy")
    if in_path:
        return in_path

    for unix_cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
    ):
        if unix_cand.is_file():
            return str(unix_cand)

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return str(candidate)
    return None


@dataclass(slots=True)
class AppConfig:
    """轻量单服务运行配置。"""

    backend: str = field(default_factory=lambda: os.environ.get("DAFEIYU_BACKEND", "agy_acp"))
    agy_model: str = field(default_factory=lambda: os.environ.get("DAFEIYU_AGY_MODEL", "gemini-4-neon-low"))
    agy_bin: str | None = field(default_factory=resolve_agy_bin)
    codex_bin: str | None = field(default_factory=resolve_codex_bin)
    codex_effort: str = "low"

    data_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "data")
    runtime_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime")
    db_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "dafeiyu_lite.sqlite3")
    persona_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "persona_v2.md")
    persona_backup_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "persona_backups")
    memory_backup_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "memory_backups")
    settings_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "settings.json")
    api_secrets_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "api_secrets.json")
    integrations_config_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "integrations.json")
    integrations_secrets_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "integration_secrets.json")
    owner_profile_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "owner_profile.json")
    cognition_secrets_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "cognition_secrets.json")
    life_state_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "life_state.json")
    plugins_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "plugins")
    extensions_local_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "extensions")
    extensions_catalog_url: str = field(
        default_factory=lambda: os.environ.get(
            "DAFEIYU_EXTENSIONS_CATALOG_URL",
            "https://raw.githubusercontent.com/Zuo-yan/dafeiyu-lite/main/extensions/catalog.json",
        )
    )
    schema_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "group_reply_schema.json")
    stickers_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "stickers")
    stickers_manifest_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "stickers_manifest.json")
    turn_media_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "turn_media")
    turn_media_max_bytes: int = 512 * 1024 * 1024

    agy_sandbox_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "agy-sandbox")
    codex_sandbox_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "codex-sandbox")

    webui_host: str = field(default_factory=lambda: os.environ.get("DAFEIYU_WEBUI_HOST", "127.0.0.1"))
    webui_port: int = field(default_factory=lambda: int(os.environ.get("DAFEIYU_WEBUI_PORT", "18080")))

    # 合规与稳定性护栏参数（默认开启，可在 WebUI 护栏页自主切换）
    strict_tos_mode: bool = True
    max_turns: int = 12
    turn_topic_gap_sec: int = 900
    top_k_memories: int = 8
    media_link_window_sec: int = 30
    request_timeout_sec: float = 55.0

    quota_cache_ttl_sec: int = 900
    max_requests_per_hour: int = 60
    max_session_tokens: int = 60000

    # 三级模型容灾路由保护（仅在 agy_acp 下按同一账号内官方模型自动回退）
    model_routing_enabled: bool = True
    fallback_model_1: str = field(default_factory=lambda: os.environ.get("DAFEIYU_FALLBACK_MODEL_1", "claude-sonnet-5-5-low"))
    fallback_model_2: str = field(default_factory=lambda: os.environ.get("DAFEIYU_FALLBACK_MODEL_2", "gemini-4-hydrogen-low"))
    model_cooldown_sec: int = 120

    # 智能动态模型调度、思考强度自适配与低额度省电降档（fixed | dual | auto）
    dynamic_routing_mode: str = "fixed"
    dynamic_auto_strategy: str = "balanced"  # balanced | economy | quality
    dynamic_effort_enabled: bool = True
    dynamic_deep_model: str = ""
    dynamic_deep_threshold: float = 0.68
    dynamic_casual_effort: str = "low"
    dynamic_standard_effort: str = "medium"
    dynamic_deep_effort: str = "high"
    dynamic_boost_on_media_search: bool = True
    quota_saver_enabled: bool = False
    quota_saver_threshold_pct: int = 20
    quota_saver_cross_pool: bool = True
    quota_saver_model: str = ""

    # 后置质检门控配置（off | smart | always）：仅使用 Decision 2 判定，发现问题直接打回原主力模型自修 1 次
    post_review_mode: str = field(default_factory=lambda: os.environ.get("DAFEIYU_POST_REVIEW_MODE", "smart"))

    # Gemini Decision 2 专用决策模型与主力原生 search_web 联网提示配置（API Key 仅从环境变量或受限密钥文件读取）
    decision_enabled: bool = True
    decision_model: str = field(default_factory=lambda: os.environ.get("DAFEIYU_DECISION_MODEL", "gemini-decision-2"))
    decision_memory_rerank: bool = True
    decision_rewrite_threshold: float = DEFAULT_DECISION_REWRITE_THRESHOLD
    web_search_enabled: bool = True
    web_search_threshold: float = DEFAULT_WEB_SEARCH_THRESHOLD
    gemini_api_provider: str = field(
        default_factory=lambda: os.environ.get("DAFEIYU_GEMINI_PROVIDER", "ai_studio")
    )

    # 多模态向量引擎（gemini-embedding-2）与双渠道热备保护配置
    embedding_enabled: bool = True
    embedding_model: str = field(
        default_factory=lambda: os.environ.get("DAFEIYU_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)
    )
    embedding_dim: int = DEFAULT_EMBEDDING_DIM
    group_memory_to_private: bool = True
    group_mood_to_private: bool = True
    private_memory_to_group: bool = False
    private_mood_to_group: bool = False
    episode_recall_enabled: bool = True
    episode_min_score: float = DEFAULT_EPISODE_MIN_SCORE
    memory_dedup_threshold: float = DEFAULT_MEMORY_DEDUP_THRESHOLD
    memory_conflict_threshold: float = 0.78
    memory_prompt_char_budget: int = 480
    entity_dossier_min_items: int = 4
    sticker_vector_enabled: bool = True
    api_failover_enabled: bool = True

    # 长寿命 ACP 窗口增量瘦身、自动压缩与定期记忆整理配置
    incremental_window_enabled: bool = True
    window_max_tokens: int = DEFAULT_WINDOW_MAX_TOKENS
    window_max_turns: int = DEFAULT_WINDOW_MAX_TURNS
    window_max_age_hours: int = DEFAULT_WINDOW_MAX_AGE_HOURS
    compact_idle_minutes: int = DEFAULT_COMPACT_IDLE_MINUTES
    compact_min_new_turns: int = DEFAULT_COMPACT_MIN_NEW_TURNS
    consolidation_enabled: bool = True
    consolidate_min_memories: int = DEFAULT_CONSOLIDATE_MIN_MEMORIES
    consolidate_min_chars: int = DEFAULT_CONSOLIDATE_MIN_CHARS
    consolidate_min_delta: int = DEFAULT_CONSOLIDATE_MIN_DELTA
    consolidation_model: str = ""
    tier_classify_interval_hours: int = DEFAULT_TIER_CLASSIFY_INTERVAL_HOURS

    # 表情包库筛选与防刷屏频率控制参数
    max_sticker_candidates: int = 12
    sticker_cooldown_turns: int = 3
    sticker_min_gap_turns: int = 2

    # 主人默认显示名（可由环境变量 DAFEIYU_OWNER_NAME 或 WebUI「认知与印象」覆盖）
    owner_name: str = field(
        default_factory=lambda: os.environ.get("DAFEIYU_OWNER_NAME", "主人").strip() or "主人"
    )

    # 机器人所在机房位置、时区与群友位置、时区（均可由环境变量或 WebUI 自由配置）
    bot_location_label: str = field(
        default_factory=lambda: os.environ.get(
            "DAFEIYU_BOT_LOCATION",
            "云端海屿",
        )
    )
    bot_timezone: str = field(default_factory=lambda: os.environ.get("DAFEIYU_BOT_TZ", "Asia/Shanghai"))
    user_location_label: str = field(default_factory=lambda: os.environ.get("DAFEIYU_USER_LOCATION", "中国"))
    user_timezone: str = field(default_factory=lambda: os.environ.get("DAFEIYU_USER_TZ", "Asia/Shanghai"))

    # 特殊节日/生日祝福主动推送策略（支持主动发送，若 QQ 账号无权限或被用户关闭则自动降级为被动聊天祝福）
    proactive_festival_enabled: bool = True
    proactive_festival_hour: int = 9

    # 记忆服务端每日自动快照备份（默认每天 1 份，仅保留最近 2 份避免占用磁盘）
    memory_auto_backup_enabled: bool = True
    memory_auto_backup_keep: int = 2

    def __post_init__(self) -> None:
        """当调用方自定义 runtime_dir 且未显式覆盖密钥/配置路径时，自动隔离到该 runtime_dir 内。"""
        default_runtime = PACKAGE_ROOT / "runtime"
        default_secrets = default_runtime / "api_secrets.json"
        default_int_cfg = default_runtime / "integrations.json"
        default_int_secrets = default_runtime / "integration_secrets.json"
        default_owner_profile = default_runtime / "owner_profile.json"
        default_cog_secrets = default_runtime / "cognition_secrets.json"
        default_life_state = default_runtime / "life_state.json"
        default_plugins_dir = default_runtime / "plugins"
        default_turn_media = default_runtime / "turn_media"
        default_mem_backups = default_runtime / "memory_backups"
        if self.runtime_dir != default_runtime and self.api_secrets_path == default_secrets:
            self.api_secrets_path = self.runtime_dir / "api_secrets.json"
        if self.runtime_dir != default_runtime and self.integrations_config_path == default_int_cfg:
            self.integrations_config_path = self.runtime_dir / "integrations.json"
        if self.runtime_dir != default_runtime and self.integrations_secrets_path == default_int_secrets:
            self.integrations_secrets_path = self.runtime_dir / "integration_secrets.json"
        if self.runtime_dir != default_runtime and self.owner_profile_path == default_owner_profile:
            self.owner_profile_path = self.runtime_dir / "owner_profile.json"
        if self.runtime_dir != default_runtime and self.cognition_secrets_path == default_cog_secrets:
            self.cognition_secrets_path = self.runtime_dir / "cognition_secrets.json"
        if self.runtime_dir != default_runtime and self.life_state_path == default_life_state:
            self.life_state_path = self.runtime_dir / "life_state.json"
        if self.runtime_dir != default_runtime and self.plugins_dir == default_plugins_dir:
            self.plugins_dir = self.runtime_dir / "plugins"
        if self.runtime_dir != default_runtime and self.turn_media_dir == default_turn_media:
            self.turn_media_dir = self.runtime_dir / "turn_media"
        if self.runtime_dir != default_runtime and self.memory_backup_dir == default_mem_backups:
            self.memory_backup_dir = self.runtime_dir / "memory_backups"

    def ensure_dirs(self) -> None:
        """确保运行时、备份目录与持久化沙箱目录存在（Windows 下避免临时目录被占用）。"""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.persona_backup_dir.mkdir(parents=True, exist_ok=True)
        self.memory_backup_dir.mkdir(parents=True, exist_ok=True)
        self.stickers_dir.mkdir(parents=True, exist_ok=True)
        self.turn_media_dir.mkdir(parents=True, exist_ok=True)
        self.agy_sandbox_dir.mkdir(parents=True, exist_ok=True)
        self.codex_sandbox_dir.mkdir(parents=True, exist_ok=True)

    def load_persisted_settings(self) -> None:
        """从 runtime/settings.json 加载用户通过 WebUI 定制的非敏感配置。"""
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError, RecursionError):
            logger.warning("无法读取运行设置，保留当前配置")
            raw = {}
        if not isinstance(raw, dict):
            logger.warning("运行设置应为 JSON 对象，保留当前配置")
            raw = {}
        for key in PERSISTED_FIELDS:
            if key not in raw:
                continue
            try:
                parsed = _parse_setting(key, raw[key], getattr(self, key))
            except (ValueError, OverflowError):
                logger.warning("运行设置 %s 格式无效，保留原值", key)
                continue
            setattr(self, key, parsed)
        # 兼容清理已下线的历史后端配置（如 gemini_cli_acp），安全回退默认主后端
        if self.backend not in ("agy_acp", "codex_app_server"):
            self.backend = "agy_acp"
        if self.post_review_mode not in ("off", "smart", "always"):
            self.post_review_mode = "smart"
        if self.gemini_api_provider not in VALID_GEMINI_PROVIDERS:
            self.gemini_api_provider = "ai_studio"
        if self.private_memory_to_group or self.private_mood_to_group:
            target = _private_share_target()
            if not target or raw.get("private_share_target") != target:
                self.private_memory_to_group = False
                self.private_mood_to_group = False

    def save_persisted_settings(self) -> None:
        """将非敏感配置持久化写入 runtime/settings.json。"""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        payload = {key: getattr(self, key) for key in PERSISTED_FIELDS}
        if self.private_memory_to_group or self.private_mood_to_group:
            payload["private_share_target"] = _private_share_target()
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.settings_path)

    def resolve_gemini_credentials(self, *, provider: str | None = None) -> GeminiApiCredentials:
        """按「WebUI 独立密钥文件 -> 环境变量」优先级解析 AI Studio 或 Vertex AI 凭据。"""
        target = (provider or self.gemini_api_provider or "ai_studio").strip().lower()
        if target not in VALID_GEMINI_PROVIDERS:
            target = "ai_studio"
        stored = ApiSecretStore(self.api_secrets_path).load()

        if target == "vertex_ai":
            ui_key = stored.get("vertex_api_key", "")
            env_key = (os.environ.get("VERTEX_API_KEY") or os.environ.get("GOOGLE_CLOUD_API_KEY") or "").strip()
            api_key = ui_key or env_key
            source = "webui" if ui_key else ("env" if env_key else "none")
            project = (
                stored.get("vertex_project")
                or os.environ.get("VERTEX_PROJECT")
                or os.environ.get("GOOGLE_CLOUD_PROJECT")
                or ""
            ).strip()
            location = (
                stored.get("vertex_location")
                or os.environ.get("VERTEX_LOCATION")
                or "global"
            ).strip() or "global"
            return GeminiApiCredentials(
                provider="vertex_ai",
                api_key=api_key,
                source=source,
                vertex_project=project,
                vertex_location=location,
            )

        ui_key = stored.get("ai_studio_api_key", "")
        env_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        api_key = ui_key or env_key
        source = "webui" if ui_key else ("env" if env_key else "none")
        return GeminiApiCredentials(provider="ai_studio", api_key=api_key, source=source)

    def get_gemini_credentials_summary(self) -> dict:
        """返回双渠道脱敏配置摘要（严禁包含任何明文 API Key）。"""
        ai_creds = self.resolve_gemini_credentials(provider="ai_studio")
        vx_creds = self.resolve_gemini_credentials(provider="vertex_ai")
        active = vx_creds if self.gemini_api_provider == "vertex_ai" else ai_creds
        any_ready = bool(ai_creds.configured or vx_creds.configured)
        return {
            "active_provider": self.gemini_api_provider,
            "active_ready": active.configured,
            "any_ready": any_ready,
            "api_failover_enabled": self.api_failover_enabled,
            "ai_studio": {
                "configured": ai_creds.configured,
                "source": ai_creds.source,
                "masked": mask_secret(ai_creds.api_key),
            },
            "vertex_ai": {
                "configured": vx_creds.configured,
                "source": vx_creds.source,
                "masked": mask_secret(vx_creds.api_key),
                "project": vx_creds.vertex_project,
                "location": vx_creds.vertex_location,
            },
        }

    def get_gemini_api_key(self) -> str:
        """返回当前激活渠道解析出的 Gemini API Key（仅内存使用）。"""
        return self.resolve_gemini_credentials().api_key

    def has_gemini_api_key(self) -> bool:
        if self.get_gemini_api_key():
            return True
        if self.api_failover_enabled:
            for alt in VALID_GEMINI_PROVIDERS:
                if alt != self.gemini_api_provider and self.resolve_gemini_credentials(provider=alt).configured:
                    return True
        return False
