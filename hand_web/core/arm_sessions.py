"""Independent hand connections for the dual-arm reach workspace.

Legacy hand/vision clients keep their original service. A scoped connection
reuses that service only when its connected side and device actually match.
"""
from __future__ import annotations

import threading
from pathlib import Path

from .service import HandControlService


class ArmHandSessions:
    def __init__(self, primary):
        self.primary = primary
        self.sessions = {}
        self.lock = threading.RLock()

    def _service(self, side):
        if side not in ("left", "right"):
            raise ValueError("side 必须是 left/right")
        if side in self.sessions:
            return self.sessions[side]
        status = self.primary.status()
        return self.primary if side in (status.get("hands") or {}) else None

    def status(self, side):
        with self.lock:
            service = self._service(side)
            if service is None:
                return {"ok": True, "connected": False, "hands": {}, "device_id": None}
            result = service.status()
            return {**result, "hands": {side: result.get("hands", {}).get(side, {})}}

    def connect(self, side, payload):
        with self.lock:
            if self.primary.status().get("control_owner"):
                raise RuntimeError("请先停止原灵巧手控制源")
            existing = self._service(side)
            if existing is not None:
                status = existing.status()
                if status.get("connected") and status.get("device_id") == payload.get("device_id"):
                    self.sessions[side] = existing
                    return {"ok": True, "reused": True, "sides": [side]}
                # Never replace a service that also drives the opposite side.
                if len(status.get("hands") or {}) > 1:
                    raise RuntimeError("原通道包含双手，请先从原灵巧手服务断开再更换型号")
            options = {**(payload.get("options") or {}), "side": side, "sides": side}
            transport = payload.get("transport") or self.primary.config.get("devices", {}).get(payload.get("device_id"), {}).get("default_transport")
            if transport == "modbus":
                for service in {self.primary, *self.sessions.values()}:
                    if service is existing:
                        continue
                    status = service.status()
                    if status.get("connected") and status.get("transport") == "modbus":
                        port = options.get("port")
                        occupied = status.get("port")
                        if not port or not occupied or Path(port).resolve() == Path(occupied).resolve():
                            raise RuntimeError("另一只手已使用串口；请指定本侧独立串口，不能共享或自动抢占该端口")
                        options["strict_port"] = True
            if existing is not None:
                existing.disconnect()
            service = HandControlService(self.primary.config_path, logger=self.primary.logger)
            result = service.connect({**payload, "options": options})
            self.sessions[side] = service
            return result

    def command(self, side, payload):
        with self.lock:
            service = self._service(side)
            if service is None:
                raise RuntimeError("请先连接本侧灵巧手")
            return service.command({**payload, "side": side, "source": "manual"})

    def close(self):
        with self.lock:
            for service in set(self.sessions.values()):
                if service is not self.primary:
                    service.close()
