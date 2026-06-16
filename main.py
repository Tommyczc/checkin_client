from __future__ import annotations

import os

import flet as ft

from controller.config_controller import config
from controller.device_controller import devices
from utils.log import MyLogger
from view.app_shell import AppShell

logger_instance = MyLogger()
logger = logger_instance.get_logger()


async def main(page: ft.Page):
    logger.info("应用开始初始化")
    page.title = "Checkin Master Control"
    page.theme_mode = ft.ThemeMode.LIGHT
    page.bgcolor = ft.Colors.BLUE_GREY_50
    page.padding = 0
    page.spacing = 0

    if hasattr(page, "window"):
        page.window.width = 1320
        page.window.height = 920
        page.window.min_width = config.get_int("ui.nav.width", 220) + 640
        page.window.min_height = 760
        logger.info(
            "窗口初始尺寸设置完成: width=%s, height=%s, min_width=%s, min_height=%s",
            page.window.width,
            page.window.height,
            page.window.min_width,
            page.window.min_height,
        )

    shell = AppShell(page)
    page.add(shell.get_control())
    shell.start()
    logger.info("应用初始化完成")


def _get_flet_run_options() -> dict:
    view_name = os.getenv("CHECKIN_FLET_VIEW", "desktop").strip().lower()
    if view_name in {"web", "browser", "web_browser"}:
        view = ft.AppView.WEB_BROWSER
    else:
        view = ft.AppView.FLET_APP

    options = {"view": view}
    port_text = os.getenv("CHECKIN_FLET_PORT", "").strip()
    if port_text:
        try:
            options["port"] = int(port_text)
        except ValueError:
            logger.warning("忽略无效的 CHECKIN_FLET_PORT: %s", port_text)
    return options


if __name__ == "__main__":
    try:
        run_options = _get_flet_run_options()
        logger.info("准备启动 Flet 应用: options=%s", run_options)
        ft.run(main, **run_options)
    except Exception:
        logger.exception("Flet 应用运行失败")
        raise
    finally:
        logger.info("应用退出，开始清理设备连接")
        devices.close()
