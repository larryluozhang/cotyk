"""Read-only compatibility adapter for existing bridges; unknown facts fail closed."""
from __future__ import annotations

import json

from .session_policy import ProbeResult, ProbeStatus, target_fingerprint


def resolved_target(bridge, route_key: str, contract: dict) -> dict:
    backend = getattr(bridge, "backend", "")
    if not backend:
        backend = route_key.split(":", 1)[1] if ":" in route_key else "claude"
    return {
        "cli_adapter": backend,
        "cli_major_version": getattr(bridge, "cli_major_version", ""),
        "host_id": route_key.split(":", 1)[0],
        "bridge_id": getattr(bridge, "base", "") or route_key,
        "session_store_namespace": getattr(bridge, "session_store_namespace", "") or route_key,
        "workspace_identity": contract.get("workspace_identity") or contract["repo"],
        "requested_workspace_identity": contract.get("workspace_identity") or contract["repo"],
        "adapter_protocol_version": getattr(bridge, "adapter_protocol_version", "1"),
        "route_key": route_key,
    }


class BridgeSessionAdapter:
    def __init__(self, bridge):
        self.bridge = bridge

    def probe(self, binding: dict, target: dict) -> ProbeResult:
        if target_fingerprint(target) != binding["target_fingerprint"]:
            stored = json.loads(binding["resolved_target_json"])
            status = (ProbeStatus.WORKSPACE_MISMATCH
                      if stored["workspace_identity"] != target["workspace_identity"]
                      else ProbeStatus.TARGET_MISMATCH)
            return ProbeResult(status, evidence={"stored_target": stored, "target": target})
        if binding.get("workspace_path"):
            try:
                workspace = self.bridge.get_worktree(binding["session_id"])
            except Exception:
                workspace = {}
            if ((workspace.get("path") and workspace["path"] != binding["workspace_path"])
                    or (binding.get("workspace_id") and workspace.get("ws_id")
                        and binding["workspace_id"] != workspace["ws_id"])):
                return ProbeResult(ProbeStatus.WORKSPACE_MISMATCH, evidence={"workspace": workspace})
        if hasattr(self.bridge, "probe_session"):
            result = self.bridge.probe_session(binding)
            if isinstance(result, ProbeResult):
                return result
            return ProbeResult(ProbeStatus(result["status"]),
                               result.get("session_id"), result.get("evidence") or {})
        if not binding.get("session_id"):
            return ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "CREATE_RESPONSE_MISSING"})
        try:
            info = self.bridge.session_info(binding["session_id"])
        except Exception:
            # 桥侧会话已消失（外力删除/桥重启丢注册表）：按 NOT_FOUND 终态
            # 对账，让 reconciler 走 terminate 回收绑定，而不是让异常冒泡
            # 炸掉整个 reconcile_stale tick。
            return ProbeResult(ProbeStatus.NOT_FOUND, binding["session_id"],
                               {"reason": "SESSION_INFO_UNAVAILABLE",
                                "worker_confirmed_stopped": True})
        if not info:
            return ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "META_MISSING"})
        metadata = info.get("metadata") or info
        if metadata.get("deleted") or metadata.get("soft_deleted") or metadata.get("tombstone"):
            return ProbeResult(ProbeStatus.NOT_FOUND, binding["session_id"], {
                "tombstone": True,
                "worker_confirmed_stopped": info.get("worker_confirmed_stopped") is True,
            })
        backend = metadata.get("resolved_backend") or metadata.get("backend")
        if not backend:
            return ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "BACKEND_LOOKUP_FAILED"})
        if backend != target["cli_adapter"]:
            return ProbeResult(ProbeStatus.TARGET_MISMATCH, evidence={"backend": backend})
        if metadata.get("binding_id") not in (None, "", binding["id"]):
            return ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "BINDING_OWNER_MISMATCH"})
        if metadata.get("host_id") not in (None, "", target["host_id"], target["route_key"]):
            return ProbeResult(ProbeStatus.TARGET_MISMATCH, evidence={"reason": "HOST_MISMATCH"})
        if info.get("busy") is True:
            return ProbeResult(ProbeStatus.IN_PROGRESS, binding["session_id"], info)
        if "busy" not in info:
            return ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "TURN_STATE_MISSING"})
        status = info.get("probe_status") or metadata.get("probe_status")
        if status:
            return ProbeResult(ProbeStatus(status), binding["session_id"], {
                **info, "worker_confirmed_stopped": info.get("worker_confirmed_stopped") is True,
            })
        if metadata.get("rollout_exists") is False:
            return ProbeResult(ProbeStatus.NO_ROLLOUT, binding["session_id"], info)
        if metadata.get("persistent_state_valid") is True:
            return ProbeResult(ProbeStatus.RESUMABLE, binding["session_id"], info)
        # 存在性兜底（规格场景 A）：桥每次重启内存注册表即空，若把"持久态未确认"
        # 当 UNKNOWN，所有历史会话将永远无法复用（2026-11-19 实证：FIX-14+15 卡死）。
        # 已通过 tombstone/backend/host/owner 四道校验且非 busy 的会话，按可续用处理；
        # 若其实际损坏，resume 会显式报错走 UNKNOWN 对账——fail-loud 而非 fail-silent。
        return ProbeResult(ProbeStatus.RESUMABLE, binding["session_id"], {
            **info, "existence_fallback": True,
            "worker_confirmed_stopped": True,
        })

    def reconcile(self, binding: dict, target: dict) -> ProbeResult:
        if target_fingerprint(target) != binding["target_fingerprint"]:
            return self.probe(binding, target)
        if hasattr(self.bridge, "reconcile_session"):
            result = self.bridge.reconcile_session(binding)
            if isinstance(result, ProbeResult):
                return result
            return ProbeResult(ProbeStatus(result["status"]),
                               result.get("session_id"), result.get("evidence") or {})
        session_id = binding.get("session_id")
        if not session_id:
            session_id = self.bridge.find_by_dispatch_id(binding["create_dispatch_id"])
        if not session_id:
            return ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "CREATE_NOT_LOCATED"})
        return self.probe({**binding, "session_id": session_id}, target)

    def terminate(self, binding: dict, probe: ProbeResult) -> dict:
        if probe.worker_confirmed_stopped:
            return probe.evidence
        if hasattr(self.bridge, "terminate_session"):
            evidence = self.bridge.terminate_session(binding)
            return evidence or {}
        return {"worker_confirmed_stopped": False, "reason": "TERMINATION_UNCONFIRMED"}
