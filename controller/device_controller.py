from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from controller.config_controller import ConfigController, config
from controller.mirror_controller import MirrorController
from controller.operation_controller import OperationController
from utils.log import MyLogger

logger_instance = MyLogger()
logger = logger_instance.get_logger()


@dataclass(slots=True)
class RemoteDevice:
    device_id: str
    brand: str = ""
    model: str = ""
    manufacturer: str = ""
    android_version: str = ""
    sdk_version: str = ""
    state: str = ""

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "RemoteDevice":
        return cls(
            device_id=str(payload.get("device_id", "")),
            brand=str(payload.get("brand", "")),
            model=str(payload.get("model", "")),
            manufacturer=str(payload.get("manufacturer", "")),
            android_version=str(payload.get("android_version", "")),
            sdk_version=str(payload.get("sdk_version", "")),
            state=str(payload.get("state", "")),
        )

    @property
    def display_name(self) -> str:
        name = " ".join(part for part in [self.brand, self.model] if part).strip()
        return name or self.device_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "brand": self.brand,
            "model": self.model,
            "manufacturer": self.manufacturer,
            "android_version": self.android_version,
            "sdk_version": self.sdk_version,
            "state": self.state,
            "display_name": self.display_name,
        }


class DeviceController:
    """主控端设备管理器，负责设备发现与远程会话生命周期。"""

    def __init__(self, config_controller: ConfigController | None = None):
        self.config = config_controller or config
        self._lock = threading.RLock()
        self._event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._devices_cache: list[dict[str, Any]] = []
        self._active_device: Optional[RemoteDevice] = None
        self._mirror_controller: Optional[MirrorController] = None
        self._operation_controller: Optional[OperationController] = None

    def list_devices(self, refresh: bool = True) -> list[dict[str, Any]]:
        response = self._request_json("GET", "/devices", params={"refresh": str(refresh).lower()})
        items = response.get("items", [])
        self._devices_cache = [self._normalize_device_payload(item) for item in items]
        logger.info("已拉取远程设备列表，数量: %s", len(self._devices_cache))
        return list(self._devices_cache)

    def get_device_detail(self, device_id: str, refresh: bool = False) -> dict[str, Any]:
        payload = self._request_json("GET", f"/devices/{device_id}", params={"refresh": str(refresh).lower()})
        return self._normalize_device_payload(payload)

    def connect_device(self, device_id: str) -> dict[str, Any]:
        with self._lock:
            if self._active_device is not None and self._active_device.device_id != device_id:
                self.disconnect_active_device(reason="switch_device")

            if self._active_device is not None and self._active_device.device_id == device_id:
                logger.info("请求连接的设备已处于活动状态: %s", device_id)
                return self._active_device.to_dict()

            payload = self.get_device_detail(device_id, refresh=True)
            device = RemoteDevice.from_payload(payload)

            self._active_device = device
            self._mirror_controller = MirrorController(
                device_id=device_id,
                config_controller=self.config,
                event_callback=self._push_event,
            )
            self._operation_controller = OperationController(
                device_id=device_id,
                config_controller=self.config,
                event_callback=self._push_event,
            )
            self._operation_controller.start()
            self._mirror_controller.start()
            self._push_event(
                {
                    "event": "session_state",
                    "state": "connecting",
                    "device_id": device_id,
                    "device": device.to_dict(),
                }
            )
            logger.info("远程设备会话已创建: %s", device_id)
            return device.to_dict()

    def disconnect_active_device(self, reason: str = "manual_disconnect") -> None:
        with self._lock:
            active_device = self._active_device
            mirror_controller = self._mirror_controller
            operation_controller = self._operation_controller

            self._active_device = None
            self._mirror_controller = None
            self._operation_controller = None

        if mirror_controller is not None:
            mirror_controller.stop()
        if operation_controller is not None:
            operation_controller.stop()

        if active_device is not None:
            self._push_event(
                {
                    "event": "session_state",
                    "state": "disconnected",
                    "reason": reason,
                    "device_id": active_device.device_id,
                    "device": active_device.to_dict(),
                }
            )
            logger.info("远程设备会话已关闭: device_id=%s, reason=%s", active_device.device_id, reason)

    def get_active_device(self) -> dict[str, Any] | None:
        with self._lock:
            if self._active_device is None:
                return None
            return self._active_device.to_dict()

    def is_connected(self, device_id: str | None = None) -> bool:
        with self._lock:
            if self._active_device is None:
                return False
            if device_id is None:
                return True
            return self._active_device.device_id == device_id

    def get_remote_frame_size(self) -> tuple[int, int] | None:
        with self._lock:
            mirror_controller = self._mirror_controller
        if mirror_controller is None:
            return None
        return mirror_controller.get_latest_frame_size()

    def poll_events(self, limit: int = 100) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []

        while len(events) < limit:
            try:
                events.append(self._event_queue.get_nowait())
            except queue.Empty:
                break

        with self._lock:
            mirror_controller = self._mirror_controller
            active_device = self._active_device

        if mirror_controller is not None and active_device is not None:
            frame_payload = mirror_controller.pop_latest_frame()
            if frame_payload is not None:
                frame_bytes, frame_size = frame_payload
                events.append(
                    {
                        "event": "mirror_frame",
                        "device_id": active_device.device_id,
                        "frame_bytes": frame_bytes,
                        "frame_size": frame_size,
                    }
                )
        return events

    def click(self, x: float, y: float, viewer_width: float, viewer_height: float) -> None:
        mapped = self._map_point(x, y, viewer_width, viewer_height)
        if mapped is None:
            logger.warning("点击操作被忽略，未能完成坐标映射: x=%s, y=%s", x, y)
            return
        operation = self._require_operation()
        logger.info("点击坐标映射完成: local=(%s,%s), remote=%s", x, y, mapped)
        operation.click(*mapped)

    def long_click(self, x: float, y: float, viewer_width: float, viewer_height: float, duration: float = 0.5) -> None:
        mapped = self._map_point(x, y, viewer_width, viewer_height)
        if mapped is None:
            logger.warning("长按操作被忽略，未能完成坐标映射: x=%s, y=%s", x, y)
            return
        operation = self._require_operation()
        logger.info("长按坐标映射完成: local=(%s,%s), remote=%s", x, y, mapped)
        operation.long_click(mapped[0], mapped[1], duration=duration)

    def swipe(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        viewer_width: float,
        viewer_height: float,
        duration: float = 0.12,
    ) -> None:
        start = self._map_point(start_x, start_y, viewer_width, viewer_height)
        end = self._map_point(end_x, end_y, viewer_width, viewer_height)
        if start is None or end is None:
            logger.warning("滑动操作被忽略，未能完成坐标映射: start=(%s,%s), end=(%s,%s)", start_x, start_y, end_x, end_y)
            return
        operation = self._require_operation()
        logger.info("滑动坐标映射完成: local_start=(%s,%s), local_end=(%s,%s), remote_start=%s, remote_end=%s", start_x, start_y, end_x, end_y, start, end)
        operation.swipe(start[0], start[1], end[0], end[1], duration=duration)

    def press(self, key: str) -> None:
        self._require_operation().press(key)

    def screen_on(self) -> None:
        self._require_operation().screen_on()

    def screen_off(self) -> None:
        self._require_operation().screen_off()

    def unlock(self) -> None:
        self._require_operation().unlock()

    def close(self) -> None:
        self.disconnect_active_device(reason="app_closed")

    def _request_json(self, method: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.config.build_api_url(path)
        timeout = self.config.get_float("server.request_timeout", 8.0)
        logger.info("发起远程请求: method=%s, url=%s", method, url)
        response = httpx.request(method=method, url=url, params=params, timeout=timeout, trust_env=False)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"接口返回格式错误: {path}")
        return payload

    def _normalize_device_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return RemoteDevice.from_payload(payload).to_dict()

    def _push_event(self, event: dict[str, Any]) -> None:
        if self._event_queue.qsize() > 200:
            try:
                self._event_queue.get_nowait()
            except queue.Empty:
                pass
        self._event_queue.put(event)

    def _require_operation(self) -> OperationController:
        with self._lock:
            operation = self._operation_controller
            active_device = self._active_device
        if operation is None or active_device is None:
            raise RuntimeError("当前没有已连接的远程设备")
        return operation

    def _map_point(self, x: float, y: float, viewer_width: float, viewer_height: float) -> tuple[int, int] | None:
        frame_size = self.get_remote_frame_size()
        if frame_size is None or viewer_width <= 0 or viewer_height <= 0:
            logger.warning(
                "坐标映射失败: frame_size=%s, viewer_width=%s, viewer_height=%s",
                frame_size,
                viewer_width,
                viewer_height,
            )
            return None

        frame_width, frame_height = frame_size
        scale = min(float(viewer_width) / float(frame_width), float(viewer_height) / float(frame_height))
        if scale <= 0:
            logger.warning("坐标映射失败，缩放比例无效: scale=%s", scale)
            return None

        content_width = float(frame_width) * scale
        content_height = float(frame_height) * scale
        offset_x = max(0.0, (float(viewer_width) - content_width) / 2.0)
        offset_y = max(0.0, (float(viewer_height) - content_height) / 2.0)

        normalized_x = (float(x) - offset_x) / content_width
        normalized_y = (float(y) - offset_y) / content_height
        mapped_x = int(max(0, min(frame_width - 1, normalized_x * frame_width)))
        mapped_y = int(max(0, min(frame_height - 1, normalized_y * frame_height)))
        logger.info(
            "坐标映射细节: local=(%s,%s), viewer=(%s,%s), content=(%.2f,%.2f), offset=(%.2f,%.2f), normalized=(%.4f,%.4f), remote=(%s,%s)",
            x,
            y,
            viewer_width,
            viewer_height,
            content_width,
            content_height,
            offset_x,
            offset_y,
            normalized_x,
            normalized_y,
            mapped_x,
            mapped_y,
        )
        return mapped_x, mapped_y


devices = DeviceController()
