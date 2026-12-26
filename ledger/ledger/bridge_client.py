"""Bridge HTTP transport; session creation is authorized only by the allocator."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request

from .core import LedgerError
from .session_policy import validate_create_reason


class BridgeClient:
    def __init__(self, base: str, token: str, host_id: str = "", *,
                 backend: str = "", session_store_namespace: str = "",
                 cli_major_version: str = "", adapter_protocol_version: str = "1",
                 default_model: str = ""):
        self.base = base.rstrip("/")
        self.token = token
        self.host_id = host_id
        self.backend = backend or (host_id.split(":", 1)[1] if ":" in host_id else "claude")
        self.session_store_namespace = session_store_namespace or self.base
        self.cli_major_version = cli_major_version
        self.adapter_protocol_version = adapter_protocol_version
        self.default_model = default_model

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as e:  # TEMP-DIAG 2026-11-24
            raise urllib.error.HTTPError(
                request.full_url, e.code, f"{e.reason} [{method} {self.base}{path} "
                f"tok_tail={self.token[-6:]}]", e.hdrs, e.fp)

    def ping(self, timeout: float = 5.0) -> bool:
        """就绪探测（ADR-REALM-v1 D2 Eligible Targets 用）：轻量 GET，
        短超时；任何响应（含鉴权失败）都说明桥进程活着。"""
        try:
            request = urllib.request.Request(
                self.base + "/api/v1/sessions?page_size=1", method="GET",
                headers={"Authorization": f"Bearer {self.token}"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status == 200
        except urllib.error.HTTPError:
            return True   # 桥活着并应答了（401/403 也算进程就绪）
        except Exception:
            return False

    def _create_session(self, request: dict) -> str:
        validate_create_reason(request["reason_code"])
        if self.default_model:
            metadata = request.setdefault("metadata", {})
            metadata.setdefault("model", self.default_model)
            request.setdefault("model", self.default_model)
        if not request.get("idempotency_key") or not request.get("request_hash"):
            raise LedgerError("session creation requires an idempotency key and request hash")
        response = self._req("POST", "/api/v1/sessions", request)
        if response.get("code") != 0:
            raise LedgerError(f"bridge 建会话失败: {response.get('msg')}")
        return response["data"]["id"]

    def get_worktree(self, sid: str) -> dict:
        response = self._req("GET", f"/api/v1/sessions/{sid}/worktree")
        if response.get("code") != 0:
            raise LedgerError(f"bridge worktree 查询失败: {response.get('msg')}")
        return response["data"]

    def send_prompt(self, sid: str, text: str, permission_mode: str = "manual", *,
                    idempotency_key: str | None = None, fencing_token: int | None = None) -> None:
        body = {"content": [{"type": "text", "text": text}],
                "permission_mode": permission_mode}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if fencing_token is not None:
            body["fencing_token"] = fencing_token
        response = self._req("POST", f"/api/v1/sessions/{sid}/prompts", body)
        if response.get("code") != 0:
            raise LedgerError(f"bridge 发消息失败: {response.get('msg')}")

    def delete_session(self, sid: str) -> None:
        self._req("POST", f"/api/v1/sessions/{sid}:delete")

    def abort(self, sid: str) -> None:
        response = self._req("POST", f"/api/v1/sessions/{sid}:abort")
        if response.get("code") != 0:
            raise LedgerError(f"bridge abort 未确认: {response.get('msg')}")

    def last_text(self, sid: str, n: int = 30) -> str:
        response = self._req("GET", f"/api/v1/sessions/{sid}/messages?page_size={n}")
        texts = []
        for message in (response.get("data") or {}).get("items") or []:
            for content in message.get("content") or []:
                if isinstance(content, dict) and content.get("type") == "text" and content.get("text"):
                    texts.append(content["text"])
        return "\n".join(texts)

    def sessions(self, page_size: int = 200) -> list[dict]:
        response = self._req("GET", f"/api/v1/sessions?page_size={page_size}")
        if response.get("code") != 0:
            raise LedgerError(f"bridge session 查询失败: {response.get('msg')}")
        return (response.get("data") or {}).get("items") or []

    def find_by_dispatch_id(self, dispatch_id: str) -> str | None:
        for session in self.sessions():
            metadata = session.get("metadata") or session
            if metadata.get("dispatch_id") == dispatch_id:
                return session["id"]
        return None

    def session_info(self, sid: str) -> dict:
        response = self._req("GET", f"/api/v1/sessions/{sid}")
        if response.get("code") != 0 or not response.get("data"):
            raise LedgerError(f"bridge session 状态未知: {response.get('msg')}")
        return response["data"]

    def busy(self, sid: str) -> bool:
        info = self.session_info(sid)
        if "busy" not in info:
            raise LedgerError(f"bridge session {sid} 未返回 busy 字段，状态未知")
        return bool(info.get("busy"))

    def devices(self) -> dict:
        """CP-AUTHZ-SRV：桥侧设备表（REALM-P2 已输出 role/allowed_hosts）。"""
        response = self._req("GET", "/api/v1/devices")
        if response.get("code") != 0:
            raise LedgerError(f"bridge devices 查询失败: {response.get('msg')}")
        return response

    def update_device(self, device_id: str, body: dict) -> dict:
        """改设备 role/allowed_hosts；设备 ID 只能占一个 URL path segment。"""
        path = urllib.parse.quote(device_id, safe="")
        return self._req("PUT", f"/api/v1/devices/{path}", body)
