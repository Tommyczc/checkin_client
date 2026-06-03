from __future__ import annotations

import asyncio
import math
from typing import Callable

import flet as ft

from controller.config_controller import ConfigController, config
from controller.device_controller import DeviceController, devices
from utils.log import MyLogger

logger_instance = MyLogger()
logger = logger_instance.get_logger()


class DeviceManagerPage:
    def __init__(
        self,
        page: ft.Page,
        device_controller: DeviceController | None = None,
        config_controller: ConfigController | None = None,
        on_connection_required: Callable[[], None] | None = None,
    ):
        self.page = page
        self.devices = device_controller or devices
        self.config = config_controller or config
        self.on_connection_required = on_connection_required

        self._event_loop_started = False
        self._sidebar_expanded = False
        self._drag_start: tuple[float, float] | None = None
        self._drag_current: tuple[float, float] | None = None
        self._device_items: list[dict] = []
        self._viewer_size = self._compute_remote_view_size(None)
        self._active_frame_size: tuple[int, int] | None = None
        self._rendered_frame_count = 0

        self._remote_root: ft.Control | None = None
        self._remote_title_text: ft.Text | None = None
        self._remote_image: ft.Image | None = None
        self._remote_placeholder: ft.Container | None = None
        self._remote_surface_host: ft.Container | None = None
        self._phone_shell: ft.Container | None = None
        self._sidebar_container: ft.Container | None = None
        self._sidebar_host: ft.Container | None = None
        self._sidebar_buttons: list[tuple[ft.FilledTonalButton, str, str]] = []

        self.title_text = ft.Text("Device Manager", size=26, weight=ft.FontWeight.W_700)
        self.status_text = ft.Text("等待拉取设备列表", color=ft.Colors.BLUE_GREY_700)
        self.device_count_text = ft.Text("0 台设备", color=ft.Colors.BLUE_GREY_600)
        self.remote_device_text = ft.Text("", color=ft.Colors.BLUE_GREY_800, weight=ft.FontWeight.W_600)
        self.remote_device_badge = ft.Container(
            visible=False,
            padding=ft.Padding(left=12, top=8, right=12, bottom=8),
            border_radius=999,
            bgcolor=ft.Colors.WHITE,
            border=ft.Border.all(1, ft.Colors.BLUE_GREY_100),
            content=self.remote_device_text,
        )
        self.content_host = ft.Container(expand=True)

        self.content = ft.Container(
            expand=True,
            padding=24,
            content=ft.Column(
                expand=True,
                spacing=18,
                controls=[
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            ft.Column(
                                spacing=4,
                                controls=[self.title_text, self.status_text],
                            ),
                            ft.Row(
                                spacing=12,
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                controls=[
                                    self.remote_device_badge,
                                    self.device_count_text,
                                    ft.FilledButton("刷新设备", icon=ft.Icons.REFRESH, on_click=self._refresh_clicked),
                                ],
                            ),
                        ],
                    ),
                    self.content_host,
                ],
            ),
        )

        self._render_device_list()
        logger.info("设备管理页初始化完成")

    def get_control(self) -> ft.Control:
        return self.content

    def start(self) -> None:
        if self._event_loop_started:
            return
        self._event_loop_started = True
        logger.info("设备管理页事件循环启动")
        self.page.run_task(self._event_loop)

    def _safe_update(self) -> None:
        try:
            self.page.update()
        except RuntimeError as exc:
            logger.warning("页面尚未完成挂载，跳过一次刷新: %s", exc)

    def _safe_control_update(self, control: ft.Control | None) -> None:
        if control is None:
            return
        try:
            control.update()
        except RuntimeError:
            self._safe_update()

    def reload_devices(self) -> bool:
        logger.info("开始刷新设备列表")
        success = False
        try:
            self._device_items = self.devices.list_devices(refresh=True)
            self.device_count_text.value = f"{len(self._device_items)} 台设备"
            self.status_text.value = "设备列表已刷新"
            self.status_text.color = ft.Colors.GREEN_700
            logger.info("设备列表刷新成功，数量: %s", len(self._device_items))
            success = True
        except Exception as exc:
            self._device_items = []
            self.device_count_text.value = "0 台设备"
            self.status_text.value = f"拉取设备失败: {exc}"
            self.status_text.color = ft.Colors.RED_600
            logger.exception("拉取设备列表失败")
        self._render_device_list()
        self._safe_update()
        return success

    def handle_server_reconnect(self) -> bool:
        logger.info("处理服务端重连，断开当前设备并重新加载列表")
        self.devices.disconnect_active_device(reason="server_reconnect")
        return self.reload_devices()

    async def _event_loop(self) -> None:
        while True:
            page_dirty = False
            image_dirty = False
            for event in self.devices.poll_events():
                try:
                    update_mode = self._handle_remote_event(event)
                    if update_mode == "page":
                        page_dirty = True
                        image_dirty = False
                    elif update_mode == "image" and not page_dirty:
                        image_dirty = True
                except Exception:
                    logger.exception("处理远程事件失败: %s", event.get("event"))
            if page_dirty:
                self._safe_update()
            elif image_dirty:
                self._safe_control_update(self._remote_image)
            await asyncio.sleep(0.016)

    def _refresh_clicked(self, _event) -> None:
        self.reload_devices()

    def _connect_clicked(self, device_id: str):
        def handler(_event) -> None:
            logger.info("用户请求连接设备: %s", device_id)
            try:
                self.devices.connect_device(device_id)
                self.status_text.value = f"正在连接设备 {device_id}"
                self.status_text.color = ft.Colors.BLUE_700
                self._prepare_remote_view()
                self._safe_update()
            except Exception as exc:
                self.status_text.value = f"连接设备失败: {exc}"
                self.status_text.color = ft.Colors.RED_600
                logger.exception("连接设备失败: %s", device_id)
                if self.on_connection_required is not None:
                    self.on_connection_required()
                self._safe_update()

        return handler

    def _disconnect_clicked(self, _event) -> None:
        logger.info("用户主动断开当前设备")
        self.devices.disconnect_active_device(reason="manual_disconnect")
        self._render_device_list()
        self._safe_update()

    def _press_key_clicked(self, key: str):
        def handler(_event) -> None:
            logger.info("发送按键操作: %s", key)
            self.devices.press(key)

        return handler

    def _screen_off_clicked(self, _event) -> None:
        logger.info("发送息屏操作")
        self.devices.screen_off()

    def _unlock_clicked(self, _event) -> None:
        logger.info("发送解锁操作")
        self.devices.unlock()

    def _on_sidebar_enter(self, _event) -> None:
        self._sidebar_expanded = True
        self._update_sidebar_controls()
        self._safe_update()

    def _on_sidebar_exit(self, _event) -> None:
        self._sidebar_expanded = False
        self._update_sidebar_controls()
        self._safe_update()

    def _on_tap_down(self, event: ft.TapEvent) -> None:
        if event.local_position is None:
            return
        viewer_width, viewer_height = self._viewer_size
        logger.info("发送点击操作: x=%s, y=%s", event.local_position.x, event.local_position.y)
        self.devices.click(
            x=event.local_position.x,
            y=event.local_position.y,
            viewer_width=viewer_width,
            viewer_height=viewer_height,
        )

    def _on_long_press_start(self, event) -> None:
        local_position = getattr(event, "local_position", None)
        if local_position is None:
            return
        viewer_width, viewer_height = self._viewer_size
        logger.info("发送长按操作: x=%s, y=%s", local_position.x, local_position.y)
        self.devices.long_click(
            x=local_position.x,
            y=local_position.y,
            viewer_width=viewer_width,
            viewer_height=viewer_height,
            duration=0.6,
        )

    def _on_pan_start(self, event: ft.DragStartEvent) -> None:
        local_position = getattr(event, "local_position", None)
        if local_position is None:
            return
        self._drag_start = (local_position.x, local_position.y)
        self._drag_current = self._drag_start

    def _on_pan_update(self, event: ft.DragUpdateEvent) -> None:
        local_position = getattr(event, "local_position", None)
        if local_position is None:
            return
        self._drag_current = (local_position.x, local_position.y)

    def _on_pan_end(self, _event) -> None:
        if self._drag_start is None or self._drag_current is None:
            return
        viewer_width, viewer_height = self._viewer_size
        distance = math.dist(self._drag_start, self._drag_current)
        if distance >= 8:
            logger.info("发送滑动操作: start=%s, end=%s, distance=%.2f", self._drag_start, self._drag_current, distance)
            self.devices.swipe(
                start_x=self._drag_start[0],
                start_y=self._drag_start[1],
                end_x=self._drag_current[0],
                end_y=self._drag_current[1],
                viewer_width=viewer_width,
                viewer_height=viewer_height,
                duration=0.12,
            )
        self._drag_start = None
        self._drag_current = None

    def _handle_remote_event(self, event: dict) -> str | None:
        event_name = event.get("event")
        if event_name == "mirror_frame":
            frame_bytes = event.get("frame_bytes")
            if not isinstance(frame_bytes, (bytes, bytearray)):
                return None
            frame_size = event.get("frame_size")
            return self._apply_remote_frame(bytes(frame_bytes), frame_size, str(event.get("device_id", "")))

        if event_name == "session_state":
            state = event.get("state")
            logger.info("收到会话状态事件: state=%s, device_id=%s", state, event.get("device_id"))
            if state == "connecting":
                self.status_text.value = f"正在建立远程会话: {event.get('device_id', '')}"
                self.status_text.color = ft.Colors.BLUE_700
                self._prepare_remote_view()
            elif state == "disconnected":
                self._active_frame_size = None
                self._rendered_frame_count = 0
                self.status_text.value = f"远程连接已断开: {event.get('reason', 'unknown')}"
                self.status_text.color = ft.Colors.BLUE_GREY_700
                self._update_remote_title()
                self._render_device_list()
            return "page"

        if event_name in {"mirror_error", "operation_error"}:
            logger.warning("收到远程错误事件: event=%s, error=%s", event_name, event.get("error"))
            self.status_text.value = f"远程连接出错: {event.get('error', 'unknown')}"
            self.status_text.color = ft.Colors.RED_600
            return "page"

        if event_name == "operation_action_error":
            action = event.get("action", "unknown")
            error = event.get("error", "unknown")
            logger.warning("收到远程操作失败回执: action=%s, error=%s", action, error)
            self.status_text.value = f"远程操作失败: {action} - {error}"
            self.status_text.color = ft.Colors.RED_600
            return "page"

        if event_name == "operation_action_result":
            logger.info("收到远程操作成功回执: action=%s", event.get("action"))
            return None

        if event_name == "connected":
            logger.info("控制通道连接成功: %s", event.get("device_id"))
            self.status_text.value = f"控制通道已连接: {event.get('device_id', '')}"
            self.status_text.color = ft.Colors.GREEN_700
            return "page"

        if event_name == "mirror_started":
            logger.info("镜像通道连接成功: %s", event.get("device_id"))
            frame_size = event.get("frame_size")
            if self._is_valid_frame_size(frame_size):
                self._active_frame_size = frame_size
                self._viewer_size = self._compute_remote_view_size(frame_size)
                self._set_remote_surface_dimensions(*self._viewer_size)
                self._sync_window(frame_size)
            self.status_text.value = f"镜像通道已建立: {event.get('device_id', '')}"
            self.status_text.color = ft.Colors.GREEN_700
            return "page"

        return None

    def _render_device_list(self) -> None:
        cards = [self._build_device_card(item) for item in self._device_items]
        if not cards:
            cards = [
                ft.Container(
                    padding=40,
                    border_radius=18,
                    bgcolor=ft.Colors.BLUE_GREY_50,
                    content=ft.Column(
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            ft.Icon(ft.Icons.PHONE_ANDROID, size=52, color=ft.Colors.BLUE_GREY_300),
                            ft.Text("暂未发现在线设备", size=18, weight=ft.FontWeight.W_600),
                            ft.Text("请先确认服务端地址正确，并且被控端已有设备在线。", color=ft.Colors.BLUE_GREY_600),
                        ],
                    ),
                )
            ]

        self.content_host.content = ft.GridView(
            expand=True,
            runs_count=3,
            max_extent=self.config.get_int("ui.device_card.width", 230),
            child_aspect_ratio=0.62,
            spacing=18,
            run_spacing=18,
            controls=cards,
        )

    def _render_remote_view(self) -> None:
        self._prepare_remote_view()

    def _prepare_remote_view(self) -> None:
        self._viewer_size = self._compute_remote_view_size(None)
        self._active_frame_size = None
        self._rendered_frame_count = 0
        self._ensure_remote_view_controls()
        self._update_remote_title()
        self._update_sidebar_controls()
        self._set_remote_surface_dimensions(*self._viewer_size)
        if self._remote_surface_host is not None and self._remote_placeholder is not None:
            self._remote_surface_host.content = self._remote_placeholder

    def _ensure_remote_view_controls(self) -> None:
        if self._remote_root is None:
            viewer_width, viewer_height = self._viewer_size
            self._remote_image = ft.Image(
                src=None,
                width=viewer_width,
                height=viewer_height,
                fit=ft.BoxFit.CONTAIN,
                gapless_playback=True,
                border_radius=18,
            )
            self._remote_placeholder = ft.Container(
                width=viewer_width,
                height=viewer_height,
                border_radius=18,
                bgcolor=ft.Colors.BLACK,
                alignment=ft.Alignment.CENTER,
                content=ft.Column(
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.ProgressRing(),
                        ft.Text("等待远程画面", color=ft.Colors.WHITE),
                    ],
                ),
            )
            self._remote_surface_host = ft.Container(
                width=viewer_width,
                height=viewer_height,
                alignment=ft.Alignment.CENTER,
                bgcolor=ft.Colors.BLACK,
                content=self._remote_placeholder,
            )
            remote_surface = ft.GestureDetector(
                on_tap_down=self._on_tap_down,
                on_long_press_start=self._on_long_press_start,
                on_pan_start=self._on_pan_start,
                on_pan_update=self._on_pan_update,
                on_pan_end=self._on_pan_end,
                drag_interval=16,
                mouse_cursor=ft.MouseCursor.CLICK,
                content=self._remote_surface_host,
            )
            self._phone_shell = ft.Container(
                width=viewer_width + 16,
                height=viewer_height + 16,
                padding=8,
                border_radius=28,
                bgcolor=ft.Colors.BLACK,
                border=ft.Border.all(1, ft.Colors.BLUE_GREY_800),
                shadow=ft.BoxShadow(blur_radius=24, spread_radius=1, color=ft.Colors.BLACK26),
                content=remote_surface,
            )

            self._sidebar_buttons = [
                (
                    ft.FilledTonalButton(on_click=self._press_key_clicked("back")),
                    "返回",
                    ft.Icons.ARROW_BACK,
                ),
                (
                    ft.FilledTonalButton(on_click=self._press_key_clicked("home")),
                    "主页",
                    ft.Icons.HOME,
                ),
                (
                    ft.FilledTonalButton(on_click=self._screen_off_clicked),
                    "息屏",
                    ft.Icons.POWER_SETTINGS_NEW,
                ),
                (
                    ft.FilledTonalButton(on_click=self._unlock_clicked),
                    "解锁",
                    ft.Icons.LOCK_OPEN,
                ),
                (
                    ft.FilledTonalButton(on_click=self._disconnect_clicked),
                    "断开",
                    ft.Icons.LINK_OFF,
                ),
            ]

            self._sidebar_container = ft.Container(
                border_radius=20,
                padding=10,
                bgcolor=ft.Colors.WHITE,
                border=ft.Border.all(1, ft.Colors.BLUE_GREY_100),
                content=ft.Column(
                    spacing=10,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Text("操作", weight=ft.FontWeight.W_600),
                        self._sidebar_buttons[0][0],
                        self._sidebar_buttons[1][0],
                        self._sidebar_buttons[2][0],
                        self._sidebar_buttons[3][0],
                        ft.Divider(),
                        self._sidebar_buttons[4][0],
                    ],
                ),
            )
            self._sidebar_host = ft.Container(
                width=self._get_sidebar_host_width(),
                alignment=ft.Alignment.CENTER,
                content=ft.Row(
                    alignment=ft.MainAxisAlignment.END,
                    controls=[
                        ft.GestureDetector(
                            on_enter=self._on_sidebar_enter,
                            on_exit=self._on_sidebar_exit,
                            content=self._sidebar_container,
                        ),
                    ],
                ),
            )

            self._remote_root = ft.Row(
                expand=True,
                spacing=18,
                controls=[
                    ft.Container(
                        expand=True,
                        alignment=ft.Alignment.CENTER,
                        bgcolor=ft.Colors.BLUE_GREY_50,
                        border_radius=22,
                        padding=20,
                        content=ft.Column(
                            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                ft.Text("点击进行触控，拖拽执行滑动操作。", color=ft.Colors.BLUE_GREY_700),
                                self._phone_shell,
                            ],
                        ),
                    ),
                    self._sidebar_host,
                ],
            )

        self.content_host.content = self._remote_root
        self._update_sidebar_controls()

    def _update_remote_title(self) -> None:
        active_device = self.devices.get_active_device()
        device_name = active_device.get("display_name", "") if active_device else "未连接"
        is_connected = bool(active_device)
        self.remote_device_text.value = f"当前设备: {device_name}" if is_connected else ""
        self.remote_device_badge.visible = is_connected

    def _update_sidebar_controls(self) -> None:
        width = 180 if self._sidebar_expanded else self.config.get_int("ui.remote.sidebar_width", 84)
        if self._sidebar_container is not None:
            self._sidebar_container.width = width
        if self._sidebar_host is not None:
            self._sidebar_host.width = self._get_sidebar_host_width()

        for button, text, icon_name in self._sidebar_buttons:
            button.width = width - 20
            if self._sidebar_expanded:
                button.content = ft.Row(
                    spacing=8,
                    alignment=ft.MainAxisAlignment.CENTER,
                    controls=[
                        ft.Icon(icon_name),
                        ft.Text(text),
                    ],
                )
            else:
                button.content = ft.Icon(icon_name)

    def _set_remote_surface_dimensions(self, viewer_width: int, viewer_height: int) -> None:
        if self._remote_image is not None:
            self._remote_image.width = viewer_width
            self._remote_image.height = viewer_height
        if self._remote_placeholder is not None:
            self._remote_placeholder.width = viewer_width
            self._remote_placeholder.height = viewer_height
        if self._remote_surface_host is not None:
            self._remote_surface_host.width = viewer_width
            self._remote_surface_host.height = viewer_height
        if self._phone_shell is not None:
            self._phone_shell.width = viewer_width + 16
            self._phone_shell.height = viewer_height + 16

    def _apply_remote_frame(
        self,
        frame_bytes: bytes,
        frame_size: tuple[int, int] | None,
        device_id: str,
    ) -> str:
        page_dirty = False
        self._ensure_remote_view_controls()
        self._update_remote_title()

        if frame_size is not None and frame_size != self._active_frame_size:
            self._active_frame_size = frame_size
            self._viewer_size = self._compute_remote_view_size(frame_size)
            self._set_remote_surface_dimensions(*self._viewer_size)
            self._sync_window(frame_size)
            page_dirty = True

        if self._remote_image is not None:
            self._remote_image.src = frame_bytes

        if self._remote_surface_host is not None and self._remote_surface_host.content is not self._remote_image:
            self._remote_surface_host.content = self._remote_image
            page_dirty = True

        self._rendered_frame_count += 1
        if self._rendered_frame_count == 1 or self._rendered_frame_count % 120 == 0:
            logger.info(
                "收到镜像帧并完成本地提交: device_id=%s, seq=%s, frame_size=%s, bytes=%s",
                device_id,
                self._rendered_frame_count,
                frame_size,
                len(frame_bytes),
            )

        expected_status = f"远程画面已连接: {device_id}"
        if self.status_text.value != expected_status or self.status_text.color != ft.Colors.GREEN_700:
            self.status_text.value = expected_status
            self.status_text.color = ft.Colors.GREEN_700
            page_dirty = True

        return "page" if page_dirty else "image"

    def _build_device_card(self, item: dict) -> ft.Control:
        display_name = item.get("display_name") or item.get("device_id", "unknown")
        subtitle = f"Android {item.get('android_version', '-')}"
        card_width = self.config.get_int("ui.device_card.width", 230)
        return ft.Container(
            width=card_width,
            border_radius=26,
            bgcolor=ft.Colors.BLACK,
            padding=10,
            content=ft.Container(
                expand=True,
                border_radius=20,
                bgcolor=ft.Colors.WHITE,
                padding=16,
                content=ft.Column(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Column(
                            spacing=8,
                            controls=[
                                ft.Row(
                                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                    controls=[
                                        ft.Icon(ft.Icons.PHONE_ANDROID, size=28),
                                        ft.Container(width=42, height=6, border_radius=10, bgcolor=ft.Colors.BLACK12),
                                    ],
                                ),
                                ft.Text(display_name, size=16, weight=ft.FontWeight.W_600),
                                ft.Text(subtitle, color=ft.Colors.BLUE_GREY_700),
                                ft.Text(item.get("device_id", ""), size=11, color=ft.Colors.BLUE_GREY_500, selectable=True),
                            ],
                        ),
                        ft.Column(
                            spacing=8,
                            controls=[
                                ft.Text(f"厂商: {item.get('manufacturer') or '-'}", color=ft.Colors.BLUE_GREY_700),
                                ft.Text(f"SDK: {item.get('sdk_version') or '-'}", color=ft.Colors.BLUE_GREY_700),
                                ft.FilledButton("进入远程模式", icon=ft.Icons.OPEN_IN_NEW, on_click=self._connect_clicked(item["device_id"])),
                            ],
                        ),
                    ],
                ),
            ),
        )

    def _compute_remote_view_size(self, frame_size: tuple[int, int] | None) -> tuple[int, int]:
        max_width, max_height = self._get_remote_view_limits()
        if frame_size is None or frame_size[0] <= 0 or frame_size[1] <= 0:
            return max_width, max_height

        frame_width, frame_height = frame_size
        ratio = min(max_width / frame_width, max_height / frame_height)
        return max(1, int(frame_width * ratio)), max(1, int(frame_height * ratio))

    def _sync_window(self, frame_size: tuple[int, int] | None) -> None:
        viewer_width, viewer_height = self._compute_remote_view_size(frame_size)
        nav_width = self.config.get_int("ui.nav.width", 220)
        sidebar_width = self._get_sidebar_host_width()
        target_width = viewer_width + nav_width + sidebar_width + 140
        target_height = viewer_height + 240
        if hasattr(self.page, "window"):
            current_width = int(getattr(self.page.window, "width", 0) or 0)
            current_height = int(getattr(self.page.window, "height", 0) or 0)
            min_width = int(getattr(self.page.window, "min_width", 0) or 0)
            min_height = int(getattr(self.page.window, "min_height", 0) or 0)
            self.page.window.width = max(target_width, current_width, min_width)
            self.page.window.height = max(target_height, current_height, min_height)
            logger.info("同步窗口尺寸: width=%s, height=%s", target_width, target_height)

    def _is_valid_frame_size(self, frame_size: object) -> bool:
        return (
            isinstance(frame_size, tuple)
            and len(frame_size) == 2
            and all(isinstance(item, int) and item > 0 for item in frame_size)
        )

    def _get_sidebar_host_width(self) -> int:
        return 180

    def _get_remote_view_limits(self) -> tuple[int, int]:
        # 给镜像区多一些空间，提升点击和滑动的操作精度。
        config_max_width = self.config.get_int("ui.remote.max_width", 420) + 36
        config_max_height = self.config.get_int("ui.remote.max_height", 860) + 40
        window_width = 0
        window_height = 0
        if hasattr(self.page, "window"):
            window_width = int(getattr(self.page.window, "width", 0) or 0)
            window_height = int(getattr(self.page.window, "height", 0) or 0)
        if window_width <= 0 or window_height <= 0:
            return config_max_width, config_max_height

        nav_width = self.config.get_int("ui.nav.width", 220)
        available_width = max(1, window_width - nav_width - self._get_sidebar_host_width() - 140)
        available_height = max(1, window_height - 240)
        return min(config_max_width, available_width), min(config_max_height, available_height)
