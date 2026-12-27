"""外部 Gemini API 共享熔断器与双渠道热备（AI Studio ⇄ Vertex AI）辅助模块。"""

from __future__ import annotations

from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import time
from typing import TYPE_CHECKING, Mapping

from .api_secrets import GeminiApiCredentials, VALID_GEMINI_PROVIDERS

if TYPE_CHECKING:
    from .config import AppConfig

DEFAULT_COOLDOWN_STEPS: tuple[int, ...] = (60, 300, 900, 1800)


def is_retriable_quota_status(status: int) -> bool:
    """判断 HTTP 状态码是否属于限额、配额、权限或服务端临时故障。"""
    return int(status) in (429, 401, 403, 500, 502, 503, 504)


def gemini_error(status: int, body: str) -> tuple[str, bool]:
    """错误可能含凭据和对话片段，只返回本地生成的说明与是否需要冷却。"""
    detail = body[:8192].casefold()
    bad_key = any(code in detail for code in (
        "api_key_invalid", "api key not valid", "api_key_expired", "api key expired",
        "api_key_not_found", "reported as leaked",
    ))
    if bad_key:
        reason = "API_KEY_INVALID，请在对应渠道重新配置有效密钥"
    elif "user location is not supported" in detail:
        reason = "当前地区不可用"
    elif "service_disabled" in detail:
        reason = "项目尚未启用此服务"
    elif "billing_disabled" in detail:
        reason = "当前项目未开通计费"
    else:
        reason = {
            400: "请检查模型名称及请求参数", 401: "身份验证失败",
            403: "请检查项目与密钥权限", 404: "模型或接口不可用",
            429: "请求受限或配额已用完",
        }.get(status, "服务请求失败")
    return f"HTTP {status} · {reason}", bad_key or is_retriable_quota_status(status)


def parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    """安全解析响应头中的 Retry-After 秒数（限制在 5 ~ 1800 秒）。"""
    if not headers:
        return None
    raw = None
    for key, value in headers.items():
        if str(key).casefold() == "retry-after" and value is not None:
            raw = value
            break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = float(text)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            secs = dt.timestamp() - time.time()
        except (ValueError, TypeError, OverflowError, IndexError, OSError):
            return None
    if not math.isfinite(secs) or secs <= 0:
        return None
    return max(5.0, min(1800.0, secs))


class ApiCircuitBreaker:
    """轻量单模块阶梯退避熔断器（冷却期内 0ms 跳过外部请求，到期进入 Half-Open 试探）。"""

    def __init__(
        self,
        name: str,
        *,
        steps: tuple[int, ...] = DEFAULT_COOLDOWN_STEPS,
    ) -> None:
        self.name = str(name or "api").strip()
        self.steps = tuple(max(1, int(s)) for s in (steps or DEFAULT_COOLDOWN_STEPS))
        self.consecutive_failures: int = 0
        self.cooldown_until: float = 0.0
        self.last_error: str = ""
        self.last_provider: str = ""
        self.failover_count: int = 0

    def allow_request(self, now: float | None = None) -> bool:
        """冷却期内返回 False（0ms 快速跳过），未熔断或冷却到期返回 True（Half-Open 试探）。"""
        ts = time.monotonic() if now is None else float(now)
        if self.cooldown_until <= 0.0:
            return True
        return ts >= self.cooldown_until

    def record_provider_used(self, provider: str, *, failed_over: bool = False) -> None:
        """记录最近一次成功生效的渠道与跨渠道热备次数。"""
        clean = str(provider or "").strip()
        if clean:
            self.last_provider = clean
        if failed_over:
            self.failover_count += 1

    def record_success(self, provider: str = "", *, failed_over: bool = False) -> None:
        """请求成功：清零失败计数并解除冷却。"""
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.last_error = ""
        if provider or failed_over:
            self.record_provider_used(provider, failed_over=failed_over)

    def record_failure(
        self,
        error: str,
        *,
        retry_after_sec: float | None = None,
        now: float | None = None,
    ) -> float:
        """请求失败：累加连续失败并按阶梯退避或 Retry-After 设置冷却截止时间。"""
        ts = time.monotonic() if now is None else float(now)
        self.consecutive_failures += 1
        idx = min(self.consecutive_failures - 1, len(self.steps) - 1)
        delay = float(self.steps[idx])
        if retry_after_sec is not None and retry_after_sec > 0:
            delay = max(delay, min(1800.0, float(retry_after_sec)))
        delay = min(1800.0, delay)
        self.cooldown_until = ts + delay
        self.last_error = str(error or "请求失败").strip()[:160]
        return delay

    def remaining_sec(self, now: float | None = None) -> float:
        """返回剩余冷却秒数（未冷却返回 0.0）。"""
        ts = time.monotonic() if now is None else float(now)
        if self.cooldown_until <= ts:
            return 0.0
        return round(self.cooldown_until - ts, 1)

    def status_dict(self, now: float | None = None) -> dict:
        """返回适合控制台展示与 API 透传的非敏感熔断状态快照。"""
        rem = self.remaining_sec(now=now)
        return {
            "name": self.name,
            "state": "cooldown" if rem > 0.0 else "ok",
            "cooldown_remaining_sec": rem,
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "last_provider": self.last_provider,
            "failover_count": self.failover_count,
        }


def ordered_gemini_credentials(
    config: AppConfig,
    *,
    primary_provider: str | None = None,
) -> list[GeminiApiCredentials]:
    """按激活渠道优先返回可用的 Gemini 凭据列表；开启热备时自动追加另一已配置渠道。"""
    primary = (primary_provider or config.gemini_api_provider or "ai_studio").strip().lower()
    if primary not in VALID_GEMINI_PROVIDERS:
        primary = "ai_studio"

    result: list[GeminiApiCredentials] = []
    primary_creds = config.resolve_gemini_credentials(provider=primary)
    if primary_creds.configured:
        result.append(primary_creds)

    if primary_provider is None and bool(getattr(config, "api_failover_enabled", False)):
        for alt in VALID_GEMINI_PROVIDERS:
            if alt == primary:
                continue
            alt_creds = config.resolve_gemini_credentials(provider=alt)
            if alt_creds.configured:
                result.append(alt_creds)
    return result
