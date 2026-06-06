from __future__ import annotations

from pathlib import Path
from typing import Any

from pyscfg import SimpleConfigs

from utils.log import MyLogger


DEFAULT_SETTINGS = {
    "server.ip": "127.0.0.1",
    "server.port": 8080,
    "server.scheme": "http",
    "server.request_timeout": 8.0,
    "server.ws_timeout": 10.0,
    "mirror.decode_jpeg_quality": 85,
    "mirror.hardware_decode": True,
    "mirror.hardware_decode_device": "auto",
    "ui.nav.width": 220,
    "ui.device_card.width": 230,
    "ui.remote.max_width": 420,
    "ui.remote.max_height": 860,
    "ui.remote.sidebar_width": 84,
}

logger_instance = MyLogger()
logger = logger_instance.get_logger()


class ConfigController:
    def __init__(self):
        self.config_path = Path(__file__).parent.parent / "config.yaml"
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg = SimpleConfigs(defaults=DEFAULT_SETTINGS, file=str(self.config_path))
        logger.info("配置控制器初始化完成，配置文件路径: %s", self.config_path)

    def property_exists(self, key: str) -> bool:
        return key in self.cfg.configs

    def get(self, key: str, default: Any = None) -> Any:
        if self.property_exists(key):
            return self.cfg[key]
        if default is not None:
            return default
        logger.warning("读取配置项失败，配置不存在: %s", key)
        return None

    def get_int(self, key: str, default: int) -> int:
        value = self.get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            logger.warning("配置项不是有效整数，回退默认值: %s=%s", key, value)
            return default

    def get_float(self, key: str, default: float) -> float:
        value = self.get(key, default)
        try:
            return float(value)
        except (TypeError, ValueError):
            logger.warning("配置项不是有效浮点数，回退默认值: %s=%s", key, value)
            return default

    def set(self, key: str, value: Any):
        self.cfg[key] = value
        logger.info("配置项已更新: %s=%s", key, value)

    def update(self, values: dict[str, Any]) -> None:
        for key, value in values.items():
            self.set(key, value)

    def delete(self, key: str):
        if self.property_exists(key):
            self.cfg.remove(key)
            logger.info("配置项已删除: %s", key)
        else:
            logger.warning("删除配置项失败，配置不存在: %s", key)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.cfg.configs)

    def get_server_ip(self) -> str:
        return str(self.get("server.ip", DEFAULT_SETTINGS["server.ip"])).strip()

    def get_server_port(self) -> int:
        return self.get_int("server.port", int(DEFAULT_SETTINGS["server.port"]))

    def get_server_scheme(self) -> str:
        scheme = str(self.get("server.scheme", DEFAULT_SETTINGS["server.scheme"])).strip().lower()
        return scheme if scheme in {"http", "https"} else "http"

    def update_server_connection(self, ip: str, port: int | str, scheme: str | None = None) -> None:
        updates = {
            "server.ip": str(ip).strip(),
            "server.port": int(port),
        }
        if scheme is not None:
            updates["server.scheme"] = str(scheme).strip().lower()
        self.update(updates)

    def get_base_http_url(self) -> str:
        return f"{self.get_server_scheme()}://{self.get_server_ip()}:{self.get_server_port()}"

    def get_base_ws_url(self) -> str:
        scheme = "wss" if self.get_server_scheme() == "https" else "ws"
        return f"{scheme}://{self.get_server_ip()}:{self.get_server_port()}"

    def build_api_url(self, path: str) -> str:
        clean_path = path if path.startswith("/") else f"/{path}"
        return f"{self.get_base_http_url()}{clean_path}"

    def build_ws_url(self, path: str) -> str:
        clean_path = path if path.startswith("/") else f"/{path}"
        return f"{self.get_base_ws_url()}{clean_path}"


config = ConfigController()
