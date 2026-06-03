from __future__ import annotations

import argparse
import platform
import shutil
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
APP_PATH = "."
OUTPUT_ROOT = PROJECT_ROOT / "build" / "flet"

# 你可以直接修改这个列表，控制默认要打哪些平台。
DEFAULT_BUILD_TARGETS = [
    # "macos",
    "windows",
    # "linux",
    # "web",
    # "apk",
    # "aab",
    # "ipa",
    # "ios-simulator",
]

VALID_TARGETS = {
    "macos",
    "windows",
    "linux",
    "web",
    "apk",
    "aab",
    "ipa",
    "ios-simulator",
}

# Flet 官方平台矩阵里，不同宿主系统可直接构建的平台不同。
HOST_BUILD_MATRIX = {
    "Darwin": {"macos", "web", "apk", "aab", "ipa", "ios-simulator"},
    "Linux": {"linux", "web", "apk", "aab"},
    "Windows": {"windows", "web", "apk", "aab", "linux"},
}

COMMON_BUILD_ARGS = [
    "--yes",
]

PER_TARGET_ARGS = {
    "apk": [],
    "aab": [],
    "web": [],
    "macos": [],
    "windows": [],
    "linux": [],
    "ipa": [],
    "ios-simulator": [],
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="批量构建 Flet 安装包")
    parser.add_argument(
        "--platforms",
        nargs="*",
        default=None,
        help="要构建的平台列表，例如: macos web apk",
    )
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help="构建前清理 Flet 缓存",
    )
    parser.add_argument(
        "--fail-unsupported",
        action="store_true",
        help="当前宿主系统不支持直接构建的平台时，直接记为失败而不是跳过",
    )
    parser.add_argument(
        "--stop-on-error",
        action="store_true",
        help="遇到第一个构建失败时立即停止",
    )
    parser.add_argument(
        "--output-root",
        default=str(OUTPUT_ROOT),
        help="构建产物根目录，默认 build/flet",
    )
    return parser.parse_args()


def normalize_targets(cli_targets: list[str] | None) -> list[str]:
    raw_targets = cli_targets or list(DEFAULT_BUILD_TARGETS)
    normalized: list[str] = []
    invalid: list[str] = []

    for target in raw_targets:
        name = str(target).strip().lower()
        if not name:
            continue
        if name not in VALID_TARGETS:
            invalid.append(name)
            continue
        if name not in normalized:
            normalized.append(name)

    if invalid:
        raise ValueError(f"不支持的平台: {', '.join(invalid)}")
    if not normalized:
        raise ValueError("平台列表不能为空")
    return normalized


def get_host_platform() -> str:
    return platform.system()


def is_supported_on_host(target: str, host_platform: str) -> bool:
    return target in HOST_BUILD_MATRIX.get(host_platform, set())


def resolve_flet_cli_command() -> list[str]:
    direct_cli = shutil.which("flet")
    if direct_cli:
        return [direct_cli]

    interpreter_dir = Path(sys.executable).resolve().parent
    candidate_names = ["flet", "flet.exe", "flet.cmd", "flet.bat"]
    for name in candidate_names:
        candidate = interpreter_dir / name
        if candidate.exists():
            return [str(candidate)]

    uv_cli = shutil.which("uv")
    if uv_cli:
        return [uv_cli, "run", "flet"]

    raise RuntimeError(
        "未找到可用的 Flet CLI。请先确认当前环境已正确安装 `flet`，"
        "或安装 `uv` 以便通过 `uv run flet` 执行打包。"
    )


def build_command(target: str, output_root: Path, clear_cache: bool) -> list[str]:
    output_dir = output_root / target
    command = [
        *resolve_flet_cli_command(),
        "build",
        *COMMON_BUILD_ARGS,
        "--output",
        str(output_dir),
    ]
    if clear_cache:
        command.append("--clear-cache")
    command.extend(PER_TARGET_ARGS.get(target, []))
    command.extend([target, APP_PATH])
    return command


def run_build(target: str, output_root: Path, clear_cache: bool) -> None:
    command = build_command(target=target, output_root=output_root, clear_cache=clear_cache)
    print(f"\n[BUILD] {target}")
    print("命令:", " ".join(command))
    subprocess.run(command, cwd=PROJECT_ROOT, check=True)


def main() -> int:
    args = parse_args()
    host_platform = get_host_platform()
    output_root = Path(args.output_root).resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    try:
        targets = normalize_targets(args.platforms)
    except ValueError as exc:
        print(f"错误: {exc}")
        return 1

    print("========================================")
    print(" Flet 批量打包脚本")
    print("========================================")
    print(f"项目目录: {PROJECT_ROOT}")
    print(f"宿主系统: {host_platform}")
    print(f"目标平台: {', '.join(targets)}")
    print(f"输出目录: {output_root}")

    success_targets: list[str] = []
    skipped_targets: list[str] = []
    failed_targets: list[str] = []

    for index, target in enumerate(targets, start=1):
        print("----------------------------------------")
        print(f"[{index}/{len(targets)}] 准备构建: {target}")

        if not is_supported_on_host(target, host_platform):
            message = f"当前宿主系统 {host_platform} 不能直接构建 {target}"
            if args.fail_unsupported:
                print(f"[ERROR] {message}")
                failed_targets.append(target)
                if args.stop_on_error:
                    break
                continue
            print(f"[SKIP] {message}")
            skipped_targets.append(target)
            continue

        try:
            run_build(target=target, output_root=output_root, clear_cache=args.clear_cache)
            success_targets.append(target)
            print(f"[OK] {target} 构建完成")
        except RuntimeError as exc:
            failed_targets.append(target)
            print(f"[FAIL] {target} 构建失败: {exc}")
            if args.stop_on_error:
                break
        except subprocess.CalledProcessError as exc:
            failed_targets.append(target)
            print(f"[FAIL] {target} 构建失败，退出码: {exc.returncode}")
            if args.stop_on_error:
                break

    print("========================================")
    print(" 打包结果汇总")
    print("========================================")
    print("成功:", ", ".join(success_targets) if success_targets else "无")
    print("跳过:", ", ".join(skipped_targets) if skipped_targets else "无")
    print("失败:", ", ".join(failed_targets) if failed_targets else "无")
    print("========================================")

    return 1 if failed_targets else 0


if __name__ == "__main__":
    raise SystemExit(main())
