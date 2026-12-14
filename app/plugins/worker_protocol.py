"""Minimal read-only worker IPC. The trusted host binds the worker principal."""

import json
import re

from app.tools.capability import CapabilityDenied

MAX_FRAME = 4096


class WorkerProtocol:
    def __init__(self, broker, principal):
        if broker.authority.identity(principal).kind != "plugin":
            raise PermissionError("worker_principal_required")
        self._broker = broker
        self._principal = principal

    def accept(self, frame: bytes) -> dict:
        request_id = ""
        try:
            if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
                return {"ok": False, "error": "frame_rejected"}
            call = json.loads(frame.decode("utf-8"))
            if not isinstance(call, dict) or set(call) != {"v", "id", "op", "args"}:
                return {"ok": False, "error": "envelope_rejected"}
            if not isinstance(call["id"], str) or re.fullmatch(r"[0-9a-f]{32}", call["id"]) is None:
                return {"ok": False, "error": "id_rejected"}
            request_id = call["id"]
            if type(call["v"]) is not int or call["v"] != 1 or call["args"] != {}:
                return {"id": request_id, "ok": False, "error": "request_rejected"}
            if call["op"] != "list_allowed":
                return {"id": request_id, "ok": False, "error": "operation_denied"}
            state = self._broker.catalog(self._principal)
            return {
                "id": request_id,
                "ok": True,
                "names": [
                    row["name"]
                    for row in state["capabilities"]
                    if row["state"] == "enabled" and row["authorization"] != "none"
                ],
            }
        except (CapabilityDenied, ValueError, RuntimeError, LookupError):
            return {"id": request_id, "ok": False, "error": "request_denied"}
