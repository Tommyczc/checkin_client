from __future__ import annotations

import asyncio

import flet as ft

from controller.config_controller import config
from controller.device_controller import devices
from utils.log import MyLogger
from view.device_manager_page import DeviceManagerPage
from view.server_connection_page import ServerConnectionPage

logger_instance = MyLogger()
logger = logger_instance.get_logger()


class AppShell:
    def __init__(self, page: ft.Page):
        self.page = page
        self.current_index = 1

        self.server_page = ServerConnectionPage(page=page, config_controller=config, on_reconnect=self._reconnect_server)
        self.device_page = DeviceManagerPage(
            page=page,
            device_controller=devices,
            config_controller=config,
            on_connection_required=self._switch_to_server_page,
        )

        self.content_host = ft.Container(expand=True)
        self.navigation = ft.NavigationRail(
            selected_index=self.current_index,
            expand=True,
            min_width=96,
            min_extended_width=config.get_int("ui.nav.width", 220),
            extended=True,
            destinations=[
                ft.NavigationRailDestination(icon=ft.Icons.CLOUD_OUTLINED, selected_icon=ft.Icons.CLOUD, label="Server"),
                ft.NavigationRailDestination(icon=ft.Icons.DEVICES_OUTLINED, selected_icon=ft.Icons.DEVICES, label="Devices"),
            ],
            on_change=self._on_nav_change,
        )

        self.root = ft.SafeArea(
            expand=True,
            content=ft.Row(
                expand=True,
                controls=[
                    ft.Container(
                        width=config.get_int("ui.nav.width", 220),
                        bgcolor=ft.Colors.WHITE,
                        border=ft.Border.only(right=ft.BorderSide(1, ft.Colors.BLUE_GREY_100)),
                        content=ft.Column(
                            expand=True,
                            controls=[
                                ft.Container(
                                    padding=20,
                                    content=ft.Column(
                                        spacing=6,
                                        controls=[
                                            ft.Text("Checkin Master", size=24, weight=ft.FontWeight.W_700),
                                            ft.Text("主控端", color=ft.Colors.BLUE_GREY_700),
                                        ],
                                    ),
                                ),
                                ft.Container(
                                    expand=True,
                                    content=self.navigation,
                                ),
                            ],
                        ),
                    ),
                    ft.Container(
                        expand=True,
                        bgcolor=ft.Colors.BLUE_GREY_50,
                        content=self.content_host,
                    ),
                ],
            ),
        )
        self._render_current_page()
        logger.info("应用壳已初始化")

    def get_control(self) -> ft.Control:
        return self.root

    def start(self) -> None:
        logger.info("应用壳开始启动默认页面")
        self.device_page.start()
        self.page.run_task(self._bootstrap_default_page)

    def _on_nav_change(self, event: ft.ControlEvent) -> None:
        self.current_index = int(event.control.selected_index)
        logger.info("导航切换: index=%s", self.current_index)
        self._render_current_page()
        self.page.update()

    def _render_current_page(self) -> None:
        if self.current_index == 0:
            self.content_host.content = self.server_page.get_control()
            logger.info("当前页面已切换到服务端配置页")
        else:
            self.content_host.content = self.device_page.get_control()
            logger.info("当前页面已切换到设备管理页")

    def _switch_to_server_page(self) -> None:
        logger.warning("检测到需要重新配置服务端连接，自动切换到服务端配置页")
        self.current_index = 0
        self.navigation.selected_index = 0
        self.server_page.reload_from_config()
        self._render_current_page()
        self.page.update()

    def _switch_to_device_page(self) -> None:
        self.current_index = 1
        self.navigation.selected_index = 1
        self._render_current_page()
        self.page.update()

    def _reconnect_server(self) -> None:
        logger.info("收到服务端重连请求")
        self.page.run_task(self._reconnect_server_task)

    async def _bootstrap_default_page(self) -> None:
        # 让首屏先完成挂载，避免同步网络请求把 Flet 卡在 "Working"。
        await asyncio.sleep(0)
        if await asyncio.to_thread(self.device_page.reload_devices):
            self._switch_to_device_page()
            logger.info("服务端连接正常，默认进入设备管理页")
        else:
            self._switch_to_server_page()
            logger.warning("服务端连接失败，自动切换到服务端配置页")

    async def _reconnect_server_task(self) -> None:
        if await asyncio.to_thread(self.device_page.handle_server_reconnect):
            self._switch_to_device_page()
            logger.info("服务端重连成功，切换到设备管理页")
        else:
            self._switch_to_server_page()
            logger.warning("服务端重连失败，保留在服务端配置页")
