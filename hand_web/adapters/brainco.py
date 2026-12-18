"""Web adapter for BrainCo Revo2."""

from __future__ import annotations

from typing import Any, Iterable

from teleop.robot_control.devices.brainco import BraincoHandSDK


class H2Hands:
    """Two strict Revo links. One missing hand must not hide the other."""
    PORTS = {"left": ("00", 126), "right": ("01", 127)}

    def __init__(self):
        self.links = {}
        self.errors = {}

    def connect(self):
        for side, (interface, slave) in self.PORTS.items():
            if side in self.links:
                continue
            port = f"/dev/serial/by-id/usb-FTDI_Dual_RS232-HS-if{interface}-port0"
            sdk = BraincoHandSDK("modbus", port=port, side=side, slave_id=slave, strict_port=True)
            try:
                sdk.connect()
                self.links[side] = sdk
                self.errors.pop(side, None)
            except Exception as exc:
                sdk.disconnect()
                self.errors[side] = f"接口 {interface} / ID {slave} 连接失败，{exc}"
        if not self.links:
            raise RuntimeError("；".join(self.errors.values()))
        return {"ok": True, "message": f"Revo 2 已连接 {len(self.links)}/2 只", "sides": list(self.links)}

    def status(self):
        hands = {}
        for side, (interface, slave) in self.PORTS.items():
            result = self.links[side].status() if side in self.links else {}
            item = result.get("hands", {}).get(side, {"online": False, "positions": None})
            if side in self.links and not result.get("connected"):
                # Never replay an interrupted command. Only explicit connect may
                # open this port again, with a fresh SKU and position check.
                self.links.pop(side).disconnect()
                self.errors[side] = f"接口 {interface} / ID {slave} 失联，" + (result.get("error") or "请检查串口")
            hands[side] = dict(item, interface=interface, slave_id=slave, device=result.get("device", {}))
        return {"ok": True, "connected": bool(self.links), "partial": len(self.links) == 1,
                "hands": hands, "error": "；".join(self.errors.values()), "mode": "hardware"}

    def command(self, side, positions, duration_ms):
        if side not in self.links:
            raise RuntimeError("所选灵巧手未连接")
        return self.links[side].command(side, positions, duration_ms)

    def _both(self, operation):
        failures = []
        for side, sdk in self.links.items():
            try:
                getattr(sdk, operation)()
            except Exception as exc:
                failures.append(f"{side}: {exc}")
        if failures:
            raise RuntimeError("；".join(failures))

    def stop(self):
        self._both("stop")
        return {"ok": True, "message": "已停止已连接灵巧手的动作"}

    def disconnect(self):
        self._both("disconnect")
        self.links.clear()
        return {"ok": True, "message": "Revo 2 双串口已释放"}


class BraincoAdapter:
    def __init__(self) -> None:
        self._sdk: BraincoHandSDK | H2Hands | None = None
        self._transport: str | None = None

    @classmethod
    def capabilities(cls) -> dict[str, Any]:
        return BraincoHandSDK.capabilities()

    def connect(self, transport: str, options: dict[str, Any]) -> dict[str, Any]:
        if transport == "h2_pair":
            if self._transport != transport or self._sdk is None:
                self._sdk = H2Hands()
            self._transport = transport
            return self._sdk.connect()
        if transport == "dds":
            sdk_options = {
                "network_interface": options.get("network_interface") or None,
                "domain": options.get("domain", 0),
                "sides": options.get("sides", "both"),
                "initialize_factory": True,
                "continuous_publish": True,
                "publish_hz": options.get("publish_hz", 50),
            }
        elif transport == "modbus":
            sdk_options = {
                "port": options.get("port") or None,
                "slave_id": options.get("slave_id", 127),
                "side": options.get("side", "right"),
            }
        else:
            raise ValueError(f"强脑 Revo2 不支持通信方式: {transport}")

        if transport == "modbus" and options.get("strict_port"):
            sdk_options["strict_port"] = True

        self._sdk = BraincoHandSDK(transport, **sdk_options)
        self._transport = transport
        return self._sdk.connect()

    def disconnect(self) -> dict[str, Any]:
        if self._sdk is None:
            return {"ok": True, "message": "当前没有已连接设备"}
        try:
            return self._sdk.disconnect()
        finally:
            self._sdk = None
            self._transport = None

    def status(self) -> dict[str, Any]:
        if self._sdk is None:
            return {"ok": True, "connected": False, "hands": {}, "error": ""}
        return self._sdk.status()

    def command(
        self,
        side: str,
        positions: Iterable[int | float],
        duration_ms: int,
    ) -> dict[str, Any]:
        if self._sdk is None:
            raise RuntimeError("Revo2 尚未连接")
        status = self._sdk.status()
        hand = (status.get("hands") or {}).get(side) or {}
        actual = hand.get("positions")
        if not (status.get("connected") and hand.get("online")
                and isinstance(actual, list) and len(actual) == 6):
            label = "左手" if side == "left" else "右手"
            raise RuntimeError(status.get("error") or
                               f"{label}未收到强脑灵巧手实时反馈，请检查数据线、供电和串口转 DDS 服务")
        sent = self._sdk.command(side, positions, duration_ms)
        return {
            "ok": True,
            "message": f"已向{'左' if side == 'left' else '右'}手下发姿态指令",
            "side": side,
            "positions": sent,
        }

    def calibrate(self) -> dict[str, Any]:
        if self._sdk is None:
            raise RuntimeError('Revo2 尚未连接')
        if self._transport == "h2_pair":
            raise RuntimeError("如需单手校准，请先退出双手调试")
        return self._sdk.calibrate()

    def stop(self) -> dict[str, Any]:
        if self._sdk is None:
            raise RuntimeError("Revo2 尚未连接")
        return self._sdk.stop()


__all__ = ["BraincoAdapter"]
