from __future__ import annotations

from typing import Callable

import flet as ft

from controller.config_controller import ConfigController, config
from utils.log import MyLogger

logger_instance = MyLogger()
logger = logger_instance.get_logger()


class ServerConnectionPage:
    def __init__(
        self,
        page: ft.Page,
        config_controller: ConfigController | None = None,
        on_reconnect: Callable[[], None] | None = None,
    ):
        self.page = page
        self.config = config_controller or config
        self.on_reconnect = on_reconnect

        self.ip_input = ft.TextField(
            label="Server IP",
            hint_text="例如 127.0.0.1",
            autofocus=False,
            width=320,
            on_change=self._on_connection_field_change,
        )
        self.port_input = ft.TextField(
            label="Server Port",
            hint_text="例如 8080",
            width=320,
            keyboard_type=ft.KeyboardType.NUMBER,
            on_change=self._on_connection_field_change,
        )
        self.api_url_text = ft.Text(value="", selectable=True)
        self.ws_url_text = ft.Text(value="", selectable=True)
        self.status_text = ft.Text(value="", color=ft.Colors.BLUE_GREY_700)

        self.content = ft.Container(
            expand=True,
            padding=24,
            content=ft.Column(
                expand=True,
                spacing=20,
                controls=[
                    ft.Text("Server Connection", size=26, weight=ft.FontWeight.W_700),
                    ft.Text("修改主控端连接的被控端服务地址，并支持立即重连。", color=ft.Colors.BLUE_GREY_700),
                    ft.Container(
                        padding=24,
                        border_radius=20,
                        bgcolor=ft.Colors.WHITE,
                        border=ft.Border.all(1, ft.Colors.BLUE_GREY_100),
                        content=ft.Column(
                            spacing=18,
                            controls=[
                                self.ip_input,
                                self.port_input,
                                ft.Row(
                                    spacing=12,
                                    controls=[
                                        ft.FilledButton("保存配置", icon=ft.Icons.SAVE, on_click=self._save_clicked),
                                        ft.OutlinedButton("保存并重连", icon=ft.Icons.SYNC, on_click=self._reconnect_clicked),
                                    ],
                                ),
                                ft.Divider(),
                                ft.Text("当前地址", size=16, weight=ft.FontWeight.W_600),
                                self.api_url_text,
                                self.ws_url_text,
                                self.status_text,
                            ],
                        ),
                    ),
                ],
            ),
        )

        self.reload_from_config()
        logger.info("服务端配置页初始化完成")

    def get_control(self) -> ft.Control:
        return self.content

    def _safe_update(self) -> None:
        try:
            self.page.update()
        except RuntimeError as exc:
            logger.warning("页面尚未完成挂载，跳过一次刷新: %s", exc)

    def reload_from_config(self) -> None:
        self.ip_input.value = self.config.get_server_ip()
        self.port_input.value = str(self.config.get_server_port())
        self._refresh_url_preview()
        logger.info("服务端配置已从本地配置重新加载: ip=%s, port=%s", self.ip_input.value, self.port_input.value)

    def _save_clicked(self, _event) -> None:
        self._save_connection()

    def _reconnect_clicked(self, _event) -> None:
        logger.info("用户请求保存配置并重连")
        self._save_connection()
        if self.on_reconnect is not None:
            self.on_reconnect()

    def _save_connection(self) -> None:
        ip = (self.ip_input.value or "").strip()
        port_text = (self.port_input.value or "").strip()
        if not ip:
            self.status_text.value = "服务器 IP 不能为空"
            self.status_text.color = ft.Colors.RED_600
            logger.warning("保存服务端配置失败: IP 为空")
            self._safe_update()
            return

        try:
            port = int(port_text)
        except ValueError:
            self.status_text.value = "端口必须是数字"
            self.status_text.color = ft.Colors.RED_600
            logger.warning("保存服务端配置失败: 端口不是数字, port=%s", port_text)
            self._safe_update()
            return

        self.config.update_server_connection(ip=ip, port=port)
        self._refresh_url_preview()
        self.status_text.value = "配置已保存"
        self.status_text.color = ft.Colors.GREEN_700
        logger.info("服务端配置已保存: ip=%s, port=%s", ip, port)
        self._safe_update()

    def _on_connection_field_change(self, _event) -> None:
        self._refresh_url_preview()
        self._safe_update()

    def _refresh_url_preview(self) -> None:
        ip = (self.ip_input.value or self.config.get_server_ip()).strip()
        port = (self.port_input.value or str(self.config.get_server_port())).strip()
        scheme = self.config.get_server_scheme()
        ws_scheme = "wss" if scheme == "https" else "ws"
        self.api_url_text.value = f"HTTP API: {scheme}://{ip}:{port}"
        self.ws_url_text.value = f"WebSocket: {ws_scheme}://{ip}:{port}"
