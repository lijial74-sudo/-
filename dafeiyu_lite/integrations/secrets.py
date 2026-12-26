"""第三方集成独立受限权限密钥存储（runtime/integration_secrets.json，POSIX 0600）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..api_secrets import mask_secret


class IntegrationSecretStore:
    """按 service_id 隔离保存第三方 OAuth Token、API Key、Cookie 等敏感凭据，响应严格脱敏。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load_all(self) -> dict[str, dict[str, str]]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, str]] = {}
        for sid, entry in raw.items():
            if not isinstance(sid, str) or not isinstance(entry, dict):
                continue
            clean_entry = {
                str(k): str(v).strip()
                for k, v in entry.items()
                if isinstance(k, str) and str(v or "").strip()
            }
            if clean_entry:
                out[sid] = clean_entry
        return out

    def save_all(self, data: dict[str, dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        clean: dict[str, dict[str, str]] = {}
        for sid, entry in data.items():
            if not isinstance(sid, str) or not isinstance(entry, dict):
                continue
            sub = {str(k): str(v).strip() for k, v in entry.items() if str(v or "").strip()}
            if sub:
                clean[sid] = sub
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

    def get_service(self, service_id: str) -> dict[str, str]:
        return dict(self.load_all().get(service_id, {}))

    def update_service(self, service_id: str, updates: dict[str, Any]) -> dict[str, str]:
        all_data = self.load_all()
        cur = dict(all_data.get(service_id, {}))
        for k, v in updates.items():
            if v is None:
                continue
            val = str(v).strip()
            if val:
                cur[str(k)] = val
            else:
                cur.pop(str(k), None)
        if cur:
            all_data[service_id] = cur
        else:
            all_data.pop(service_id, None)
        self.save_all(all_data)
        return cur

    def clear_service(self, service_id: str) -> None:
        all_data = self.load_all()
        if service_id in all_data:
            all_data.pop(service_id, None)
            self.save_all(all_data)

    def masked_summary(self, service_id: str) -> dict[str, str]:
        return {k: mask_secret(v) for k, v in self.get_service(service_id).items()}
