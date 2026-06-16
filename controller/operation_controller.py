from __future__ import annotations

import json
import queue
import threading
from typing import Callable, Optional

from websocket import WebSocket, WebSocketTimeoutException, create_connection

from controller.config_controller import ConfigController, config
from utils.log import MyLogger

logger_instance = MyLogger()
logger = logger_instance.get_logger()

OperationEventCallback = Callable[[dict], None]
NO_PROXY_HOSTS = ["localhost", "127.0.0.1", "::1", "100.64.0.0/10"]


class OperationController:
    """管理单个远程设备的控制 websocket 连接。"""

    def __init__(
        self,
        device_id: str,
        config_controller: ConfigController | None = None,
        event_callback: OperationEventCallback | None = None,
    ):
        self.device_id = device_id
        self.config = config_controller or config
        self.event_callback = event_callback

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._send_queue: queue.Queue[dict] = queue.Queue()
        self._socket_lock = threading.Lock()
        self._ws: Optional[WebSocket] = None

    def start(self) -> None:
        if self.is_running():
            logger.info("操作连接已存在，直接复用: %s", self.device_id)
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name=f"operation-{self.device_id}", daemon=True)
        self._thread.start()
        logger.info("操作控制器线程已启动: %s", self.device_id)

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
        self._clear_pending_actions()
        logger.info("操作控制器已停止: %s", self.device_id)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def send_action(self, action: str, **payload) -> None:
        message = {"action": action, **payload}
        self._send_queue.put(message)
        logger.info("操作已入队: device_id=%s, action=%s, payload=%s", self.device_id, action, payload)

    def click(self, x: int, y: int) -> None:
        self.send_action("click", x=int(x), y=int(y))

    def long_click(self, x: int, y: int, duration: float = 0.5) -> None:
        self.send_action("long_click", x=int(x), y=int(y), duration=float(duration))

    def swipe(self, fx: int, fy: int, tx: int, ty: int, duration: float = 0.1) -> None:
        self.send_action(
            "swipe",
            fx=int(fx),
            fy=int(fy),
            tx=int(tx),
            ty=int(ty),
            duration=float(duration),
        )

    def press(self, key: str) -> None:
        self.send_action("press", key=str(key))

    def screen_on(self) -> None:
        self.send_action("screen_on")

    def screen_off(self) -> None:
        self.send_action("screen_off")

    def unlock(self) -> None:
        self.send_action("unlock")

    def app_current(self) -> None:
        self.send_action("app_current")

    def device_info(self) -> None:
        self.send_action("info")

    def _emit(self, payload: dict) -> None:
        if self.event_callback is None:
            return
        try:
            self.event_callback(payload)
        except Exception as exc:
            logger.warning("操作事件回调执行失败: device_id=%s, error=%s", self.device_id, exc)

    def _run_loop(self) -> None:
        ws: Optional[WebSocket] = None
        try:
            url = self.config.build_ws_url(f"/operation/{self.device_id}")
            logger.info("开始建立操作 websocket 连接: device_id=%s, url=%s", self.device_id, url)
            ws = create_connection(
                url,
                timeout=self.config.get_float("server.ws_timeout", 10.0),
                enable_multithread=True,
                no_proxy=NO_PROXY_HOSTS,
            )
            ws.settimeout(0.2)
            with self._socket_lock:
                self._ws = ws

            while not self._stop_event.is_set():
                self._flush_send_queue(ws)
                try:
                    message = ws.recv()
                except WebSocketTimeoutException:
                    continue

                if message is None:
                    raise RuntimeError("远程操作连接已关闭")
                if isinstance(message, (bytes, bytearray)):
                    continue

                payload = json.loads(str(message))
                if "type" in payload:
                    payload.setdefault("event", payload.get("type", "operation_message"))
                elif "action" in payload:
                    payload["event"] = "operation_action_result" if payload.get("ok", False) else "operation_action_error"
                else:
                    payload.setdefault("event", "operation_message")
                payload.setdefault("device_id", self.device_id)
                if payload.get("event") == "operation_action_error":
                    logger.warning(
                        "远程操作执行失败: device_id=%s, action=%s, error=%s",
                        self.device_id,
                        payload.get("action"),
                        payload.get("error"),
                    )
                elif payload.get("event") == "operation_action_result":
                    logger.info(
                        "远程操作执行成功: device_id=%s, action=%s",
                        self.device_id,
                        payload.get("action"),
                    )
                self._emit(payload)
        except Exception as exc:
            logger.warning("操作 websocket 异常退出: device_id=%s, error=%s", self.device_id, exc)
            self._emit(
                {
                    "event": "operation_error",
                    "type": "operation_error",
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
                    "event": "operation_closed",
                    "type": "operation_closed",
                    "ok": True,
                    "device_id": self.device_id,
                }
            )

    def _flush_send_queue(self, ws: WebSocket) -> None:
        while not self._stop_event.is_set():
            try:
                payload = self._send_queue.get_nowait()
            except queue.Empty:
                return
            ws.send(json.dumps(payload, ensure_ascii=False))

    def _clear_pending_actions(self) -> None:
        while not self._send_queue.empty():
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                return
