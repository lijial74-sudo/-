"""独立受限权限 API 凭据存储（AI Studio / Vertex AI），响应严格脱敏，绝不混入 settings.json。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

VALID_GEMINI_PROVIDERS: tuple[str, ...] = ("ai_studio", "vertex_ai")
_ALLOWED_KEYS = ("ai_studio_api_key", "vertex_api_key", "vertex_project", "vertex_location")


@dataclass(slots=True)
class GeminiApiCredentials:
    """解析后的单个渠道 Gemini API 凭据（仅在内存中传递，严禁日志打印或 API 明文返回）。"""

    provider: str  # "ai_studio" | "vertex_ai"
    api_key: str
    source: str  # "webui" | "env" | "none"
    vertex_project: str = ""
    vertex_location: str = "global"

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def endpoint_mode(self) -> str:
        if self.provider == "vertex_ai":
            if self.vertex_project:
                return f"project:{self.vertex_location or 'global'}"
            return "express"
        return "ai_studio"


def mask_secret(secret: str) -> str:
    """生成用于界面展示的安全脱敏掩码（绝不返回完整密钥）。"""
    clean = (secret or "").strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "****"
    return f"{clean[:4]}••••{clean[-4:]}"


class ApiSecretStore:
    """独立保存 WebUI 录入的 Gemini API 凭据至 runtime/api_secrets.json（POSIX 下 0600 权限）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {k: str(raw.get(k) or "").strip() for k in _ALLOWED_KEYS if k in raw}

    def save(self, data: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        clean = {k: str(data.get(k) or "").strip() for k in _ALLOWED_KEYS if str(data.get(k) or "").strip()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        tmp.replace(self.path)
        if os.name != "nt":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def update(
        self,
        *,
        ai_studio_api_key: str | None = None,
        vertex_api_key: str | None = None,
        vertex_project: str | None = None,
        vertex_location: str | None = None,
    ) -> dict[str, str]:
        cur = self.load()
        updates = {
            "ai_studio_api_key": ai_studio_api_key,
            "vertex_api_key": vertex_api_key,
            "vertex_project": vertex_project,
            "vertex_location": vertex_location,
        }
        for key, val in updates.items():
            if val is None:
                continue
            stripped = str(val).strip()
            if stripped:
                cur[key] = stripped
            else:
                cur.pop(key, None)
        self.save(cur)
        return cur

    def clear_provider(self, provider: str) -> dict[str, str]:
        cur = self.load()
        if provider == "ai_studio":
            cur.pop("ai_studio_api_key", None)
        elif provider == "vertex_ai":
            cur.pop("vertex_api_key", None)
            cur.pop("vertex_project", None)
            cur.pop("vertex_location", None)
        else:
            raise ValueError(f"不支持的凭据渠道: {provider}")
        self.save(cur)
        return cur
