"""Google Gemini 多模态向量客户端（gemini-embedding-2）：零 NumPy/Pillow 依赖、双渠道热备与独立熔断。"""

from __future__ import annotations

import array
import base64
import hashlib
import math
import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

import aiohttp

from .api_resilience import (
    ApiCircuitBreaker,
    gemini_error,
    ordered_gemini_credentials,
    parse_retry_after,
)
from .api_secrets import GeminiApiCredentials

if TYPE_CHECKING:
    from .config import AppConfig

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-2"
DEFAULT_EMBEDDING_DIM = 768
MAX_EMBED_IMAGE_BYTES = 4 * 1024 * 1024

_SUPPORTED_IMAGE_MIMES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def content_sha1(text: str) -> str:
    """生成用于判断文本向量是否过期的稳定短摘要。"""
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:24]


def normalize_vector(values: Sequence[float]) -> array.array:
    """将浮点向量转换为 L2 归一化的 float32 array；空向量或零范数返回空 array。"""
    if not values:
        return array.array("f")
    floats = [float(v) for v in values]
    norm_sq = math.sumprod(floats, floats)
    if norm_sq <= 0.0 or not math.isfinite(norm_sq):
        return array.array("f")
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return array.array("f", (v * inv_norm for v in floats))


def pack_vector(vec: array.array) -> bytes:
    """将 float32 array 打包为紧凑 SQLite BLOB。"""
    if vec.typecode != "f":
        vec = array.array("f", vec)
    return vec.tobytes()


def unpack_vector(blob: bytes | None) -> array.array:
    """从 SQLite BLOB 还原 float32 array。"""
    arr = array.array("f")
    if not blob:
        return arr
    rem = len(blob) % arr.itemsize
    if rem:
        return arr
    arr.frombytes(blob)
    return arr


def cosine_dot(a: array.array, b: array.array) -> float:
    """计算两个已归一化向量的余弦相似度（使用 Python 3.12 原生 math.sumprod 加速）。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    score = math.sumprod(a, b)
    if not math.isfinite(score):
        return 0.0
    return float(score)


def _guess_image_mime(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in _SUPPORTED_IMAGE_MIMES:
        return _SUPPORTED_IMAGE_MIMES[ext]
    mime, _ = mimetypes.guess_type(str(path))
    if mime in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        return mime
    return None


def _embed_endpoint(creds: GeminiApiCredentials, model: str, *, batch: bool = False) -> str:
    """根据 AI Studio / Vertex AI（Express Mode 或标准项目模式）构造 Embedding REST 端点。"""
    clean_model = (model or DEFAULT_EMBEDDING_MODEL).strip().removeprefix("models/")
    action = "batchEmbedContents" if batch else "embedContent"
    if creds.provider == "vertex_ai":
        if creds.vertex_project:
            loc = (creds.vertex_location or "global").strip() or "global"
            host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
            return (
                f"https://{host}/v1/projects/{creds.vertex_project}/locations/{loc}"
                f"/publishers/google/models/{clean_model}:{action}"
            )
        return f"https://aiplatform.googleapis.com/v1/publishers/google/models/{clean_model}:{action}"
    return f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:{action}"


@dataclass(slots=True)
class EmbeddingResult:
    """单次 Embedding 请求结果。"""

    vector: array.array | None
    used: bool
    latency_ms: float = 0.0
    provider: str = ""
    failed_over: bool = False
    skipped_by_breaker: bool = False
    error: str = ""


class GeminiEmbeddingClient:
    """基于 aiohttp 的轻量 Gemini Embedding 2 多模态客户端（严格脱敏、零常驻进程、Fail-Open）。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        breaker: ApiCircuitBreaker | None = None,
        endpoint_override: str | None = None,
    ) -> None:
        self.config = config
        self.breaker = breaker or ApiCircuitBreaker("embedding")
        self.endpoint_override = endpoint_override
        self.last_error: str = ""

    @property
    def model(self) -> str:
        raw = str(getattr(self.config, "embedding_model", "") or DEFAULT_EMBEDDING_MODEL).strip()
        return raw.removeprefix("models/") or DEFAULT_EMBEDDING_MODEL

    @property
    def dim(self) -> int:
        raw = int(getattr(self.config, "embedding_dim", DEFAULT_EMBEDDING_DIM) or DEFAULT_EMBEDDING_DIM)
        return max(1, min(3072, raw))

    def _supports_multimodal(self) -> bool:
        return self.model.lower().startswith("gemini-embedding-2")

    def is_available(self) -> bool:
        if not bool(getattr(self.config, "embedding_enabled", True)):
            return False
        return bool(ordered_gemini_credentials(self.config))

    def _build_parts(self, *, text: str, image_paths: Sequence[Path]) -> tuple[list[dict], bool]:
        parts: list[dict] = []
        has_image = False
        if image_paths and self._supports_multimodal():
            for raw_path in image_paths[:1]:
                path = Path(raw_path)
                try:
                    if not path.is_file():
                        continue
                    size = path.stat().st_size
                    if not 0 < size <= MAX_EMBED_IMAGE_BYTES:
                        continue
                    mime = _guess_image_mime(path)
                    if not mime:
                        continue
                    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
                    parts.append({"inlineData": {"mimeType": mime, "data": b64}})
                    has_image = True
                except OSError:
                    continue
        clean_text = (text or "").strip()
        if clean_text:
            parts.append({"text": clean_text[:4000]})
        return parts, has_image

    def _build_single_payload(
        self,
        *,
        creds: GeminiApiCredentials,
        parts: list[dict],
        task_type: str,
        include_task_type: bool,
    ) -> dict:
        # Embedding 2 的文本检索约定写在正文里。旧版 001 继续使用 taskType，
        # 图文联合输入保留原始 parts，单条和批量请求走同一个构造器。
        if self._supports_multimodal() and include_task_type and len(parts) == 1 and "text" in parts[0]:
            prefix = {
                "RETRIEVAL_QUERY": "task: search result | query: ",
                "RETRIEVAL_DOCUMENT": "title: none | text: ",
                "QUESTION_ANSWERING": "task: question answering | query: ",
            }.get(task_type, "")
            parts = [{"text": prefix + parts[0]["text"]}]
        payload: dict = {
            "content": {"parts": parts},
            "outputDimensionality": self.dim,
        }
        if creds.provider == "ai_studio":
            payload["model"] = f"models/{self.model}"
        if include_task_type and task_type and not self._supports_multimodal():
            payload["taskType"] = task_type
        return payload

    def _validated_vector(self, item: object) -> array.array | None:
        values = item.get("values") if isinstance(item, dict) else None
        if not isinstance(values, list) or len(values) != self.dim:
            return None
        if any(type(v) not in (float, int) for v in values):
            return None
        try:
            return normalize_vector(values) or None
        except (ValueError, OverflowError):
            return None

    async def embed_content(
        self,
        *,
        text: str = "",
        image_paths: Sequence[Path] = (),
        task_type: str = "RETRIEVAL_QUERY",
        timeout_sec: float = 8.0,
        credentials: GeminiApiCredentials | None = None,
    ) -> EmbeddingResult:
        """生成文本或图文联合归一化向量；冷却期 0ms 跳过，失败安全返回 vector=None。"""
        parts, has_image = self._build_parts(text=text, image_paths=image_paths)
        if not parts:
            return EmbeddingResult(vector=None, used=False, error="空输入")

        if credentials is None:
            if not bool(getattr(self.config, "embedding_enabled", True)):
                return EmbeddingResult(vector=None, used=False, error="向量检索已关闭")
            if not self.breaker.allow_request():
                msg = f"向量通道限流冷却中（剩 {self.breaker.remaining_sec():.0f}s）"
                self.last_error = msg
                return EmbeddingResult(vector=None, used=False, skipped_by_breaker=True, error=msg)
            creds_list = ordered_gemini_credentials(self.config)
        else:
            creds_list = [credentials] if credentials.configured else []

        if not creds_list:
            return EmbeddingResult(vector=None, used=False, error="未配置可用 Gemini API Key")

        include_task_type = not has_image
        t0 = time.perf_counter()
        last_err = ""
        retry_after: float | None = None
        should_trip_breaker = False

        timeout = aiohttp.ClientTimeout(total=max(1.5, float(timeout_sec)))
        async with aiohttp.ClientSession(timeout=timeout, trust_env=not self.endpoint_override) as session:
            for idx, creds in enumerate(creds_list):
                url = self.endpoint_override or _embed_endpoint(creds, self.model, batch=False)
                headers = {
                    "x-goog-api-key": creds.api_key,
                    "Content-Type": "application/json",
                }
                payload = self._build_single_payload(
                    creds=creds,
                    parts=parts,
                    task_type=task_type,
                    include_task_type=include_task_type,
                )
                try:
                    async with session.post(url, json=payload, headers=headers) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            vec = self._validated_vector(data.get("embedding") if isinstance(data, dict) else None)
                            if not vec:
                                last_err = f"响应向量无效或与请求的 {self.dim} 维不一致"
                                should_trip_breaker = True
                                continue
                            failed_over = idx > 0
                            if credentials is None:
                                self.breaker.record_success(creds.provider, failed_over=failed_over)
                            self.last_error = ""
                            return EmbeddingResult(
                                vector=vec,
                                used=True,
                                latency_ms=(time.perf_counter() - t0) * 1000.0,
                                provider=creds.provider,
                                failed_over=failed_over,
                            )
                        body = await resp.text()
                        ra = parse_retry_after(resp.headers)
                        if ra is not None:
                            retry_after = max(retry_after or 0.0, ra)
                        last_err, cooldown = gemini_error(resp.status, body)
                        should_trip_breaker |= cooldown
                        # 仅当存在备用渠道时继续热备尝试，否则立即结束
                        if idx + 1 >= len(creds_list):
                            break
                except Exception as err:
                    last_err = type(err).__name__
                    should_trip_breaker = True
                    if idx + 1 >= len(creds_list):
                        break

        self.last_error = last_err or "向量请求失败"
        if credentials is None and should_trip_breaker:
            self.breaker.record_failure(self.last_error, retry_after_sec=retry_after)
        return EmbeddingResult(
            vector=None,
            used=False,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=self.last_error,
        )

    async def embed_texts_batch(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        batch_size: int = 20,
        timeout_sec: float = 15.0,
    ) -> list[array.array | None]:
        """批量文本向量化：优先 AI Studio batchEmbedContents，失败或 Vertex 自动回退单条（受熔断保护）。"""
        total = len(texts)
        if total == 0:
            return []
        out: list[array.array | None] = [None] * total
        if not self.is_available() or not self.breaker.allow_request():
            return out

        step = max(1, min(100, int(batch_size)))
        creds_list = ordered_gemini_credentials(self.config)
        timeout = aiohttp.ClientTimeout(total=max(3.0, float(timeout_sec)))

        async with aiohttp.ClientSession(timeout=timeout, trust_env=not self.endpoint_override) as session:
            for start in range(0, total, step):
                if not self.breaker.allow_request():
                    break
                chunk = texts[start : start + step]
                chunk_done = False

                # 若当前非 endpoint_override 且存在 AI Studio 渠道，优先尝试 batchEmbedContents
                if not self.endpoint_override:
                    for idx, creds in enumerate(creds_list):
                        if creds.provider != "ai_studio":
                            continue
                        url = _embed_endpoint(creds, self.model, batch=True)
                        headers = {
                            "x-goog-api-key": creds.api_key,
                            "Content-Type": "application/json",
                        }
                        payload = {
                            "requests": [
                                self._build_single_payload(
                                    creds=creds,
                                    parts=[{"text": (t or "").strip()[:4000] or " "}],
                                    task_type=task_type, include_task_type=True,
                                )
                                for t in chunk
                            ]
                        }
                        try:
                            async with session.post(url, json=payload, headers=headers) as resp:
                                if resp.status == 200:
                                    data = await resp.json()
                                    embs = data.get("embeddings") or []
                                    if isinstance(embs, list) and len(embs) == len(chunk):
                                        vectors = [self._validated_vector(item) for item in embs]
                                        if all(vectors):
                                            out[start:start + len(chunk)] = vectors
                                            self.breaker.record_success(creds.provider, failed_over=(idx > 0))
                                            self.last_error = ""
                                            chunk_done = True
                                            break
                                else:
                                    body = await resp.text()
                                    ra = parse_retry_after(resp.headers)
                                    self.last_error, cooldown = gemini_error(resp.status, body)
                                    # 凭据失效也可能返回 400，避免将整个批次拆成数十次无效请求。
                                    if idx + 1 >= len(creds_list) and cooldown:
                                        self.breaker.record_failure(self.last_error, retry_after_sec=ra)
                                    continue
                        except Exception as err:
                            self.last_error = type(err).__name__
                            if idx + 1 >= len(creds_list):
                                self.breaker.record_failure(self.last_error)

                if chunk_done:
                    continue
                if not self.breaker.allow_request():
                    break

                # 回退逐条调用（兼容 Vertex AI 与测试 endpoint_override）
                for offset, txt in enumerate(chunk):
                    if not (txt or "").strip():
                        continue
                    res = await self.embed_content(
                        text=txt,
                        task_type=task_type,
                        timeout_sec=min(10.0, float(timeout_sec)),
                    )
                    if res.vector is not None:
                        out[start + offset] = res.vector
                    elif res.skipped_by_breaker or not self.breaker.allow_request():
                        return out
        return out

    async def test_connection(self, *, provider: str | None = None) -> dict:
        """发送极简文本探测指定渠道的 Embedding 2 端点，绝不回显 API Key。"""
        creds = self.config.resolve_gemini_credentials(provider=provider)
        if not creds.configured:
            return {
                "ok": False,
                "provider": creds.provider,
                "endpoint_mode": creds.endpoint_mode,
                "latency_ms": 0.0,
                "detail": "该渠道尚未配置 API Key",
            }
        res = await self.embed_content(
            text="连通性探测",
            task_type="RETRIEVAL_QUERY",
            timeout_sec=8.0,
            credentials=creds,
        )
        if not res.used or res.vector is None:
            return {
                "ok": False,
                "provider": creds.provider,
                "endpoint_mode": creds.endpoint_mode,
                "latency_ms": round(res.latency_ms, 1),
                "detail": res.error or "向量探测失败",
            }
        return {
            "ok": True,
            "provider": creds.provider,
            "endpoint_mode": creds.endpoint_mode,
            "latency_ms": round(res.latency_ms, 1),
            "dim": len(res.vector),
            "detail": f"向量端点连通成功（{self.model} / {len(res.vector)}维，耗时 {round(res.latency_ms, 1)} ms）",
        }
