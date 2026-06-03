from __future__ import annotations

import json
import threading
from typing import Callable, Optional

import httpx
from websocket import WebSocket, WebSocketTimeoutException, create_connection

from controller.config_controller import ConfigController, config
from utils.log import MyLogger

logger_instance = MyLogger()
logger = logger_instance.get_logger()

MirrorEventCallback = Callable[[dict], None]


class MirrorController:
    """管理单个远程设备的镜像 websocket 连接。"""

    def __init__(
        self,
        device_id: str,
        config_controller: ConfigController | None = None,
        event_callback: MirrorEventCallback | None = None,
    ):
        self.device_id = device_id
        self.config = config_controller or config
        self.event_callback = event_callback

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._socket_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._ws: Optional[WebSocket] = None
        self._latest_frame: Optional[bytes] = None
        self._latest_frame_size: Optional[tuple[int, int]] = None
        self._raw_resolution: Optional[tuple[int, int]] = None
        self._latest_frame_seq = 0
        self._consumed_frame_seq = 0
        self._json_message_count = 0

    def start(self) -> None:
        if self.is_running():
            logger.info("镜像连接已存在，直接复用: %s", self.device_id)
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name=f"mirror-{self.device_id}", daemon=True)
        self._thread.start()
        logger.info("镜像控制器线程已启动: %s", self.device_id)

    def stop(self) -> None:
        self._stop_event.set()
        with self._socket_lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None
        logger.info("镜像控制器已停止: %s", self.device_id)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def get_latest_frame_size(self) -> tuple[int, int] | None:
        with self._frame_lock:
            return self._raw_resolution or self._latest_frame_size

    def pop_latest_frame(self) -> tuple[bytes, tuple[int, int] | None] | None:
        with self._frame_lock:
            if self._latest_frame is None or self._latest_frame_seq == self._consumed_frame_seq:
                return None
            self._consumed_frame_seq = self._latest_frame_seq
            return self._latest_frame, self._raw_resolution or self._latest_frame_size

    def _emit(self, payload: dict) -> None:
        if self.event_callback is None:
            return
        try:
            self.event_callback(payload)
        except Exception as exc:
            logger.warning("镜像事件回调执行失败: device_id=%s, error=%s", self.device_id, exc)

    def _run_loop(self) -> None:
        ws: Optional[WebSocket] = None
        try:
            url = self.config.build_ws_url(f"/mirror/{self.device_id}")
            logger.info("开始建立镜像 websocket 连接: device_id=%s, url=%s", self.device_id, url)
            ws = create_connection(
                url,
                timeout=self.config.get_float("server.ws_timeout", 10.0),
                enable_multithread=True,
            )
            ws.settimeout(0.5)
            with self._socket_lock:
                self._ws = ws

            while not self._stop_event.is_set():
                try:
                    message = ws.recv()
                except WebSocketTimeoutException:
                    continue

                if message is None:
                    raise RuntimeError("镜像连接已关闭")

                if isinstance(message, (bytes, bytearray)):
                    frame_bytes = bytes(message)
                    parsed_frame_size = _parse_jpeg_size(frame_bytes)
                    with self._frame_lock:
                        frame_size = self._raw_resolution or parsed_frame_size or self._latest_frame_size
                        self._latest_frame = frame_bytes
                        self._latest_frame_size = parsed_frame_size or self._latest_frame_size
                        self._latest_frame_seq += 1
                        frame_seq = self._latest_frame_seq
                    if parsed_frame_size is None and frame_seq == 1:
                        logger.warning("首帧未解析出镜像尺寸，后续触控映射可能受影响: device_id=%s", self.device_id)
                    if frame_seq == 1 or frame_seq % 60 == 0:
                        logger.info(
                            "收到镜像二进制帧: device_id=%s, seq=%s, frame_size=%s, bytes=%s",
                            self.device_id,
                            frame_seq,
                            frame_size,
                            len(frame_bytes),
                        )
                    continue

                payload = json.loads(str(message))
                payload.setdefault("event", payload.get("type", "mirror_message"))
                payload.setdefault("device_id", self.device_id)
                if payload.get("event") == "mirror_started":
                    raw_resolution = self._fetch_raw_resolution(refresh=False)
                    if raw_resolution is not None:
                        payload["raw_resolution"] = {
                            "width": raw_resolution[0],
                            "height": raw_resolution[1],
                        }
                        payload["frame_size"] = raw_resolution
                self._json_message_count += 1
                logger.info(
                    "收到镜像文本消息: device_id=%s, count=%s, event=%s",
                    self.device_id,
                    self._json_message_count,
                    payload.get("event"),
                )
                self._emit(payload)
        except Exception as exc:
            logger.warning("镜像 websocket 异常退出: device_id=%s, error=%s", self.device_id, exc)
            self._emit(
                {
                    "event": "mirror_error",
                    "type": "mirror_error",
                    "ok": False,
                    "device_id": self.device_id,
                    "error": str(exc),
                }
            )
        finally:
            with self._socket_lock:
                self._ws = None
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            self._emit(
                {
                    "event": "mirror_closed",
                    "type": "mirror_closed",
                    "ok": True,
                    "device_id": self.device_id,
                }
            )

    def _fetch_raw_resolution(self, refresh: bool = False) -> tuple[int, int] | None:
        url = self.config.build_api_url(f"/mirror/{self.device_id}/status")
        timeout = self.config.get_float("server.request_timeout", 8.0)
        try:
            logger.info("开始查询镜像原始分辨率: device_id=%s, url=%s", self.device_id, url)
            response = httpx.get(url, params={"refresh": str(refresh).lower()}, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
            resolution = _parse_raw_resolution(payload.get("raw_resolution"))
            with self._frame_lock:
                self._raw_resolution = resolution
            logger.info("镜像原始分辨率查询完成: device_id=%s, raw_resolution=%s", self.device_id, resolution)
            return resolution
        except Exception as exc:
            logger.warning("查询镜像原始分辨率失败: device_id=%s, error=%s", self.device_id, exc)
            return None


def _parse_jpeg_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None

    index = 2
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while index + 8 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue

        marker = data[index + 1]
        index += 2
        if marker in {0xD8, 0xD9}:
            continue
        if marker == 0xDA:
            break
        if index + 2 > len(data):
            return None

        block_length = int.from_bytes(data[index:index + 2], "big")
        if block_length < 2 or index + block_length > len(data):
            return None
        if marker in sof_markers and block_length >= 7:
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return width, height
        index += block_length
    return None


def _parse_raw_resolution(payload: object) -> tuple[int, int] | None:
    if not isinstance(payload, dict):
        return None
    width = payload.get("width")
    height = payload.get("height")
    try:
        parsed_width = int(width)
        parsed_height = int(height)
    except (TypeError, ValueError):
        return None
    if parsed_width <= 0 or parsed_height <= 0:
        return None
    return parsed_width, parsed_height
