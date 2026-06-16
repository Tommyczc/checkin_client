from __future__ import annotations

import io
import json
import threading
from fractions import Fraction
from typing import Callable, Optional

import av
import httpx
from av.codec.hwaccel import HWAccel, hwdevices_available
from websocket import WebSocket, WebSocketTimeoutException, create_connection

from controller.config_controller import ConfigController, config
from utils.log import MyLogger

logger_instance = MyLogger()
logger = logger_instance.get_logger()

MirrorEventCallback = Callable[[dict], None]
NO_PROXY_HOSTS = ["localhost", "127.0.0.1", "::1", "100.64.0.0/10"]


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
        self._stream_format = "jpeg"
        self._decoder: Optional[_H264StreamDecoder] = None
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
                no_proxy=NO_PROXY_HOSTS,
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
                    self._handle_binary_message(bytes(message))
                    continue

                payload = json.loads(str(message))
                payload.setdefault("event", payload.get("type", "mirror_message"))
                payload.setdefault("device_id", self.device_id)
                if payload.get("event") == "mirror_started":
                    raw_resolution = _parse_raw_resolution(payload.get("raw_resolution"))
                    if raw_resolution is None:
                        raw_resolution = self._fetch_raw_resolution(refresh=False)
                    if raw_resolution is not None:
                        with self._frame_lock:
                            self._raw_resolution = raw_resolution
                        payload["raw_resolution"] = {
                            "width": raw_resolution[0],
                            "height": raw_resolution[1],
                        }
                        payload["frame_size"] = raw_resolution
                    self._configure_stream(payload)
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
            response = httpx.get(url, params={"refresh": str(refresh).lower()}, timeout=timeout, trust_env=False)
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

    def _configure_stream(self, payload: dict) -> None:
        stream_options = payload.get("stream_options")
        if not isinstance(stream_options, dict):
            stream_options = {}

        stream_format = str(stream_options.get("stream_format") or "jpeg").lower()
        video_codec = _normalize_codec_name(str(stream_options.get("video_codec") or "h264").lower())
        if stream_format == "h264":
            self._stream_format = "h264"
            jpeg_quality = _clamp_int(self.config.get_int("mirror.decode_jpeg_quality", 85), 35, 95)
            hardware_device = str(self.config.get("mirror.hardware_decode_device", "auto") or "auto").strip().lower()
            hardware_decode = _parse_bool(self.config.get("mirror.hardware_decode", True), True)
            self._decoder = _H264StreamDecoder(
                codec_name=video_codec,
                jpeg_quality=jpeg_quality,
                hardware_decode=hardware_decode,
                hardware_device=hardware_device,
            )
            logger.info(
                "镜像流已切换为客户端 H.264 解码: device_id=%s, codec=%s, decode_jpeg_quality=%s, hardware_decode=%s",
                self.device_id,
                video_codec,
                jpeg_quality,
                self._decoder.hardware_device or "off",
            )
            return

        self._stream_format = "jpeg"
        self._decoder = None
        logger.info("镜像流使用 JPEG 图片帧模式: device_id=%s", self.device_id)

    def _handle_binary_message(self, data: bytes) -> None:
        if self._stream_format == "h264":
            decoder = self._decoder
            if decoder is None:
                decoder = _H264StreamDecoder(
                    jpeg_quality=_clamp_int(self.config.get_int("mirror.decode_jpeg_quality", 85), 35, 95),
                    hardware_decode=_parse_bool(self.config.get("mirror.hardware_decode", True), True),
                    hardware_device=str(self.config.get("mirror.hardware_decode_device", "auto") or "auto").strip().lower(),
                )
                self._decoder = decoder

            decoded_frames = decoder.decode(data)
            for frame_bytes, decoded_size in decoded_frames:
                self._store_frame(frame_bytes, decoded_size)
            return

        parsed_frame_size = _parse_jpeg_size(data)
        self._store_frame(data, parsed_frame_size)

    def _store_frame(self, frame_bytes: bytes, decoded_size: tuple[int, int] | None) -> None:
        with self._frame_lock:
            frame_size = self._raw_resolution or decoded_size or self._latest_frame_size
            self._latest_frame = frame_bytes
            self._latest_frame_size = decoded_size or self._latest_frame_size
            self._latest_frame_seq += 1
            frame_seq = self._latest_frame_seq
        if decoded_size is None and frame_seq == 1:
            logger.warning("首帧未解析出镜像尺寸，后续触控映射可能受影响: device_id=%s", self.device_id)
        if frame_seq == 1 or frame_seq % 60 == 0:
            logger.info(
                "收到镜像帧: device_id=%s, seq=%s, stream_format=%s, frame_size=%s, bytes=%s",
                self.device_id,
                frame_seq,
                self._stream_format,
                frame_size,
                len(frame_bytes),
            )


class _H264StreamDecoder:
    def __init__(
        self,
        codec_name: str = "h264",
        jpeg_quality: int = 85,
        hardware_decode: bool = True,
        hardware_device: str = "auto",
    ):
        self.codec_name = codec_name
        self.jpeg_quality = jpeg_quality
        hwaccel_result = _create_hwaccel(hardware_device) if hardware_decode else None
        if hwaccel_result is None:
            hwaccel = None
            self.hardware_device = None
        else:
            hwaccel, self.hardware_device = hwaccel_result
        self._codec = av.CodecContext.create(codec_name, "r", hwaccel=hwaccel)
        _configure_low_latency_decoder(self._codec)
        self._jpeg_encoder = _ReusableMjpegEncoder(jpeg_quality=jpeg_quality)
        self._use_reusable_jpeg_encoder = True

    def decode(self, chunk: bytes) -> list[tuple[bytes, tuple[int, int]]]:
        latest_frame: av.VideoFrame | None = None
        decoded_count = 0
        try:
            packets = self._codec.parse(chunk)
            for packet in packets:
                for frame in self._codec.decode(packet):
                    latest_frame = frame
                    decoded_count += 1
        except Exception as exc:
            logger.warning("H.264 解码失败: codec=%s, error=%s", self.codec_name, exc)

        if latest_frame is None:
            return []

        if self._use_reusable_jpeg_encoder:
            try:
                frame_bytes = self._jpeg_encoder.encode(latest_frame)
            except Exception as exc:
                self._use_reusable_jpeg_encoder = False
                logger.warning("H.264 帧转 JPEG 失败，后续回退到 PIL 编码: codec=%s, error=%s", self.codec_name, exc)
                frame_bytes = _encode_video_frame_to_jpeg_with_pil(latest_frame, self.jpeg_quality)
        else:
            frame_bytes = _encode_video_frame_to_jpeg_with_pil(latest_frame, self.jpeg_quality)

        if decoded_count > 1:
            logger.debug("H.264 解码后丢弃中间帧以降低延迟: codec=%s, decoded=%s", self.codec_name, decoded_count)
        return [(frame_bytes, (int(latest_frame.width), int(latest_frame.height)))]


class _ReusableMjpegEncoder:
    def __init__(self, jpeg_quality: int = 85):
        self.jpeg_quality = jpeg_quality
        self._codec: av.CodecContext | None = None
        self._frame_size: tuple[int, int] | None = None
        self._pix_fmt = "yuvj420p"

    def encode(self, frame: av.VideoFrame) -> bytes:
        width = int(frame.width)
        height = int(frame.height)
        if self._codec is None or self._frame_size != (width, height):
            self._codec = self._create_codec(width, height)
            self._frame_size = (width, height)

        converted = frame.reformat(width=width, height=height, format=self._pix_fmt)
        packets = self._codec.encode(converted)
        encoded = b"".join(bytes(packet) for packet in packets)
        if not encoded:
            raise RuntimeError("MJPEG 编码器未返回数据包")
        return encoded

    def _create_codec(self, width: int, height: int) -> av.CodecContext:
        codec = av.CodecContext.create("mjpeg", "w")
        codec.width = width
        codec.height = height
        codec.pix_fmt = self._pix_fmt
        codec.time_base = Fraction(1, 30)
        _configure_mjpeg_quality(codec, self.jpeg_quality)
        codec.open()
        return codec


def _normalize_codec_name(codec_name: str) -> str:
    aliases = {
        "h265": "hevc",
        "h.265": "hevc",
        "h.264": "h264",
    }
    return aliases.get(codec_name, codec_name)


def _clamp_int(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(value, maximum))


def _parse_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _create_hwaccel(preferred_device: str) -> tuple[HWAccel, str] | None:
    try:
        available_devices = set(hwdevices_available())
    except Exception as exc:
        logger.info("查询 H.264 硬件解码设备失败，使用软件解码: error=%s", exc)
        return None

    if not available_devices:
        return None

    if preferred_device and preferred_device not in {"auto", "none", "off", "false"}:
        candidate_devices = [preferred_device]
    else:
        candidate_devices = [
            "videotoolbox",
            "d3d11va",
            "dxva2",
            "vaapi",
            "qsv",
            "cuda",
            "mediacodec",
        ]

    for device in candidate_devices:
        if device not in available_devices:
            continue
        try:
            logger.info("启用 H.264 硬件解码: device=%s", device)
            return HWAccel(device_type=device, allow_software_fallback=True), device
        except Exception as exc:
            logger.info("H.264 硬件解码初始化失败，继续尝试其他设备: device=%s, error=%s", device, exc)
    return None


def _configure_low_latency_decoder(codec: av.CodecContext) -> None:
    av_codec_flag_low_delay = 1 << 19
    for attr_name, attr_value in (
        ("thread_count", 1),
        ("thread_type", "SLICE"),
    ):
        try:
            setattr(codec, attr_name, attr_value)
        except Exception:
            pass

    try:
        codec.flags |= av_codec_flag_low_delay
    except Exception:
        pass


def _configure_mjpeg_quality(codec: av.CodecContext, jpeg_quality: int) -> None:
    av_codec_flag_qscale = 1 << 1
    qscale = _jpeg_quality_to_mjpeg_qscale(jpeg_quality)
    try:
        codec.flags |= av_codec_flag_qscale
    except Exception:
        pass

    for attr_name, attr_value in (
        ("qscale", qscale),
        ("global_quality", qscale * 118),
    ):
        try:
            setattr(codec, attr_name, attr_value)
        except Exception:
            pass


def _jpeg_quality_to_mjpeg_qscale(jpeg_quality: int) -> int:
    quality = _clamp_int(jpeg_quality, 35, 95)
    return _clamp_int(round(31 - ((quality - 35) * 29 / 60)), 2, 31)


def _encode_video_frame_to_jpeg_with_pil(frame: av.VideoFrame, jpeg_quality: int) -> bytes:
    try:
        image = frame.to_image()
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=jpeg_quality)
        return buffer.getvalue()
    except Exception:
        return _encode_video_frame_to_jpeg_with_av(frame)


def _encode_video_frame_to_jpeg_with_av(frame: av.VideoFrame) -> bytes:
    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format="mjpeg") as container:
        stream = container.add_stream("mjpeg", rate=1)
        stream.width = int(frame.width)
        stream.height = int(frame.height)
        stream.pix_fmt = "yuvj420p"
        converted = frame.reformat(width=stream.width, height=stream.height, format=stream.pix_fmt)
        for packet in stream.encode(converted):
            container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return buffer.getvalue()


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
