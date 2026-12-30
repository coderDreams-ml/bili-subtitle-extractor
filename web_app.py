#!/usr/bin/env python3
"""
B站字幕提取器 — 本地 Web 前端服务（纯标准库，零额外依赖）。

启动方式:
    python web_app.py
    python web_app.py --port 8080 --no-open
"""

from __future__ import annotations

import argparse
import collections
import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# 确保可以导入同目录下的 bili_subtitle_extractor
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bili_subtitle_extractor as be  # noqa: E402

WEB_DIR = PROJECT_ROOT / "web"

# BV 号匹配正则（带字母数字边界，避免把超长串误截断为合法 BV 号）
VIDEO_PATH_BV_RE = re.compile(r"/video/(BV[a-zA-Z0-9]{10})(?![a-zA-Z0-9])")
BOUNDED_BV_RE = re.compile(r"(?<![a-zA-Z0-9])(BV[a-zA-Z0-9]{10})(?![a-zA-Z0-9])")

MAX_REQUEST_BYTES = 64 * 1024  # 64 KB
ALLOWED_DOWNLOAD_FILES = frozenset({"subtitle.srt", "subtitle.txt", "metadata.json"})

STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

_CACHE_LOCK = threading.Lock()
_SELECTED_DIRS_LOCK = threading.Lock()
_SELECTED_DIRS: dict[str, Path] = {}
_MAX_SELECTED_DIRS = 64
_PICKER_LOCK = threading.Lock()

# 本地 ASR（faster-whisper）一键安装状态管理（仅允许固定包名，禁止注入）
_LOCAL_ASR_PACKAGE = "faster-whisper"
_LOCAL_ASR_INSTALL_TIMEOUT = 900
_LOCAL_ASR_LOCK = threading.Lock()
_LOCAL_ASR_LOGS: collections.deque[str] = collections.deque(maxlen=40)
_LOCAL_ASR_STATUS: dict[str, Any] = {
    "state": "idle",  # idle | installing | uninstalling | installed | error
    "message": "",
    "error": "",
    "started_at": None,
    "finished_at": None,
}

_TK_PICK_SCRIPT = (
    "import sys, tkinter as tk; "
    "from tkinter import filedialog; "
    "sys.stdout.reconfigure(encoding='utf-8'); "
    "root = tk.Tk(); "
    "root.withdraw(); "
    "root.attributes('-topmost', True); "
    "root.lift(); "
    "root.focus_force(); "
    "root.update_idletasks(); "
    "path = filedialog.askdirectory(parent=root, title='选择输出文件夹', mustexist=False); "
    "root.destroy(); "
    "print(path, end='')"
)


# ═══════════════════════════════════════════════════════════════════════════════
# BV 号提取与输入解析模块
# ═══════════════════════════════════════════════════════════════════════════════


def _extract_page_from_url(url: str) -> int | None:
    """从链接查询参数中提取正整数分P页码（如 ?p=2）。"""
    try:
        parsed = urllib.parse.urlparse(url)
        values = urllib.parse.parse_qs(parsed.query).get("p")
        if values:
            candidate = values[0].strip()
            if candidate.isdigit():
                page_num = int(candidate)
                if page_num >= 1:
                    return page_num
    except ValueError:
        return None
    return None


def parse_video_input(raw_input: str) -> dict[str, Any]:
    """
    从纯 BV 号、完整 B站链接或包含 BV 号的文本中提取 BV 号与元数据。

    返回字段:
        bvid:          标准 12 位 BV 号
        input_type:    "bvid" | "url" | "text"
        page:          链接中解析出的分P页码（未包含时为 None）
        canonical_url: 标准视频地址 https://www.bilibili.com/video/{bvid}
        raw_input:     去除首尾空白后的原始输入
    """
    if not isinstance(raw_input, str):
        raise ValueError("请输入 BV 号或 B站视频链接")

    text = raw_input.strip()
    if not text:
        raise ValueError("请输入 BV 号或 B站视频链接")

    # 1. 纯 BV 号
    if be.BV_RE.match(text):
        return {
            "bvid": text,
            "input_type": "bvid",
            "page": None,
            "canonical_url": f"https://www.bilibili.com/video/{text}",
            "raw_input": text,
        }

    looks_like_url = (
        text.startswith(("http://", "https://"))
        or "bilibili.com/" in text.lower()
        or "b23.tv/" in text.lower()
    )

    # 2. 优先匹配标准 /video/BV... 路径段
    m = VIDEO_PATH_BV_RE.search(text)
    if m:
        bvid = be.extract_bvid(m.group(1))
        page_num = _extract_page_from_url(text) if looks_like_url else None
        return {
            "bvid": bvid,
            "input_type": "url",
            "page": page_num,
            "canonical_url": f"https://www.bilibili.com/video/{bvid}",
            "raw_input": text,
        }

    # 3. 回退到带边界的 BV 号匹配（支持任意文本或不含 /video/ 的链接）
    m = BOUNDED_BV_RE.search(text)
    if m:
        bvid = be.extract_bvid(m.group(1))
        input_type = "url" if looks_like_url else "text"
        page_num = _extract_page_from_url(text) if looks_like_url else None
        return {
            "bvid": bvid,
            "input_type": input_type,
            "page": page_num,
            "canonical_url": f"https://www.bilibili.com/video/{bvid}",
            "raw_input": text,
        }

    if "b23.tv/" in text.lower():
        raise ValueError("暂不自动展开 b23.tv 短链接，请在浏览器打开后粘贴完整视频链接或 BV 号")

    raise ValueError(f"无法从输入中提取有效的 BV 号: {text[:120]}")


# ═══════════════════════════════════════════════════════════════════════════════
# 输出目录与历史记录工具
# ═══════════════════════════════════════════════════════════════════════════════


def register_selected_dir(path: Path) -> str:
    """将用户选择的目录登记为内存不透明令牌，避免在接口与日志中暴露本机完整路径。"""
    resolved = path.resolve()
    token = secrets.token_urlsafe(18)
    with _SELECTED_DIRS_LOCK:
        if len(_SELECTED_DIRS) >= _MAX_SELECTED_DIRS:
            oldest_key = next(iter(_SELECTED_DIRS))
            del _SELECTED_DIRS[oldest_key]
        _SELECTED_DIRS[token] = resolved
    return token


def resolve_selected_dir(token: Any) -> Path:
    """根据不透明令牌解析用户选择的输出目录。"""
    if not isinstance(token, str) or not token.strip():
        raise ValueError("请先选择输出文件夹（必选）")
    with _SELECTED_DIRS_LOCK:
        path = _SELECTED_DIRS.get(token.strip())
    if path is None:
        raise ValueError("输出文件夹选择已失效，请重新选择")
    return path


def display_folder_name(path: Path) -> str:
    """仅返回文件夹名称（磁盘根目录时返回盘符），避免暴露完整路径。"""
    return path.name or path.anchor or "已选文件夹"


def pick_output_folder(timeout: int = 300) -> Path | None:
    """在独立子进程中弹出系统原生文件夹选择器，取消时返回 None。"""
    if not _PICKER_LOCK.acquire(blocking=False):
        raise RuntimeError("FOLDER_PICKER_BUSY")
    try:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [sys.executable, "-c", _TK_PICK_SCRIPT],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("文件夹选择超时，请重试")
    except OSError as e:
        raise RuntimeError(f"无法启动文件夹选择器: {e}")
    finally:
        _PICKER_LOCK.release()

    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:200]
        raise RuntimeError(f"无法打开系统文件夹选择器{f': {err}' if err else ''}")

    selected = proc.stdout.strip()
    if not selected:
        return None
    return Path(selected).resolve()


# ═══════════════════════════════════════════════════════════════════════════════
# 本地 ASR（faster-whisper）状态检测与一键安装
# ═══════════════════════════════════════════════════════════════════════════════


def _sanitize_install_line(line: str) -> str:
    """脱敏 pip 输出中的本机路径前缀并截断超长行。"""
    text = line.strip()
    if not text:
        return ""
    replacements = [
        (sys.prefix, "<env>"),
        (sys.base_prefix, "<env>"),
        (str(Path.home()), "<home>"),
    ]
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)
    for prefix, label in replacements:
        if prefix and len(prefix) > 3:
            text = text.replace(prefix, label)
            text = text.replace(prefix.replace("\\", "/"), label)
    return text[:240]


def _validate_pip_proxy(proxy: str | None) -> str | None:
    """校验传入 pip --proxy 的代理地址，避免异常参数注入。"""
    if not proxy:
        return None
    cleaned = proxy.strip()
    if not cleaned:
        return None
    if cleaned.startswith("-") or any(ch.isspace() for ch in cleaned):
        raise ValueError("代理地址格式无效")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("一键安装仅支持 http:// 或 https:// 代理地址")
    return cleaned


def _build_local_asr_install_cmd(proxy: str | None = None) -> list[str]:
    """构造固定包名的 pip 安装命令（始终安装到当前运行环境）。"""
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        _LOCAL_ASR_PACKAGE,
    ]
    validated_proxy = _validate_pip_proxy(proxy)
    if validated_proxy:
        cmd.extend(["--proxy", validated_proxy])
    return cmd


def _plan_local_asr_install(
    proxy: str | None = None,
    has_pip: bool | None = None,
    uv_bin: str | None = None,
    has_ensurepip: bool | None = None,
) -> tuple[str, list[str], dict[str, str]]:
    """
    自动选择可用的安装方式（兼容 uv 创建的无 pip 虚拟环境）。

    返回 (installer, cmd, extra_env)，其中 installer 为 "pip" | "uv" | "ensurepip+pip"。
    """
    validated_proxy = _validate_pip_proxy(proxy)
    if has_pip is None:
        has_pip = importlib.util.find_spec("pip") is not None
    if has_pip:
        return "pip", _build_local_asr_install_cmd(validated_proxy), {}

    if uv_bin is None:
        uv_bin = shutil.which("uv")
    if uv_bin:
        extra_env: dict[str, str] = {}
        if validated_proxy:
            extra_env["HTTP_PROXY"] = validated_proxy
            extra_env["HTTPS_PROXY"] = validated_proxy
        return (
            "uv",
            [uv_bin, "pip", "install", "--python", sys.executable, _LOCAL_ASR_PACKAGE],
            extra_env,
        )

    if has_ensurepip is None:
        has_ensurepip = importlib.util.find_spec("ensurepip") is not None
    if has_ensurepip:
        return "ensurepip+pip", _build_local_asr_install_cmd(validated_proxy), {}

    raise RuntimeError(
        "当前 Python 环境未安装 pip，且未检测到 uv 或 ensurepip。"
        "请手动安装 faster-whisper 后点击「重新检测」。"
    )


def _local_asr_env_label() -> str:
    """返回脱敏后的安装环境说明，避免暴露完整本机路径。"""
    if sys.prefix != sys.base_prefix:
        env_name = Path(sys.prefix).name or ".venv"
        return f"当前虚拟环境（{env_name}/Lib/site-packages 或 site-packages）"
    return "当前 Python 环境（site-packages）"


def _local_asr_model_cache_hint() -> str:
    """返回模型缓存位置说明，不暴露完整本机路径。"""
    if os.environ.get("BILI_ASR_MODEL_DIR", "").strip():
        return "自定义目录（环境变量 BILI_ASR_MODEL_DIR）"
    if os.environ.get("HUGGINGFACE_HUB_CACHE", "").strip():
        return "自定义目录（环境变量 HUGGINGFACE_HUB_CACHE）"
    if os.environ.get("HF_HOME", "").strip():
        return "Hugging Face 缓存（环境变量 HF_HOME）"
    return "Hugging Face 默认缓存（~/.cache/huggingface/hub）"


def _plan_local_asr_uninstall(
    has_pip: bool | None = None,
    uv_bin: str | None = None,
) -> tuple[str, list[str]]:
    """
    选择可用的卸载方式（兼容 uv 创建的无 pip 虚拟环境）。

    返回 (uninstaller, cmd)，其中 uninstaller 为 "pip" | "uv"。
    """
    if has_pip is None:
        has_pip = importlib.util.find_spec("pip") is not None
    if has_pip:
        return (
            "pip",
            [
                sys.executable,
                "-m",
                "pip",
                "uninstall",
                "-y",
                "--disable-pip-version-check",
                _LOCAL_ASR_PACKAGE,
            ],
        )

    if uv_bin is None:
        uv_bin = shutil.which("uv")
    if uv_bin:
        return (
            "uv",
            [uv_bin, "pip", "uninstall", "--python", sys.executable, _LOCAL_ASR_PACKAGE],
        )

    raise RuntimeError(
        "当前 Python 环境未安装 pip，且未检测到 uv，请手动卸载 faster-whisper。"
    )


def get_local_asr_status(refresh: bool = False) -> dict[str, Any]:
    """返回本地 ASR 安装状态快照；refresh=True 时重新扫描当前环境。"""
    with _LOCAL_ASR_LOCK:
        is_busy = _LOCAL_ASR_STATUS["state"] in ("installing", "uninstalling")
        if refresh and not is_busy:
            installed = be.check_faster_whisper(force_refresh=True)
            if installed:
                _LOCAL_ASR_STATUS["state"] = "installed"
                _LOCAL_ASR_STATUS["message"] = "本地 ASR（faster-whisper）已就绪，可直接用于无字幕视频"
                _LOCAL_ASR_STATUS["error"] = ""
            elif _LOCAL_ASR_STATUS["state"] == "installed":
                _LOCAL_ASR_STATUS["state"] = "idle"
                _LOCAL_ASR_STATUS["message"] = "当前环境未检测到 faster-whisper"
        elif not is_busy:
            installed = be.check_faster_whisper(force_refresh=False)
            if installed and _LOCAL_ASR_STATUS["state"] == "idle":
                _LOCAL_ASR_STATUS["state"] = "installed"
                _LOCAL_ASR_STATUS["message"] = "本地 ASR（faster-whisper）已就绪，可直接用于无字幕视频"
        else:
            installed = _LOCAL_ASR_STATUS["state"] == "uninstalling"

        return {
            "installed": installed,
            "state": _LOCAL_ASR_STATUS["state"],
            "message": _LOCAL_ASR_STATUS["message"],
            "error": _LOCAL_ASR_STATUS["error"],
            "started_at": _LOCAL_ASR_STATUS["started_at"],
            "finished_at": _LOCAL_ASR_STATUS["finished_at"],
            "env_label": _local_asr_env_label(),
            "model_cache_hint": _local_asr_model_cache_hint(),
            "logs": list(_LOCAL_ASR_LOGS),
        }


def _stream_install_process(
    cmd: list[str],
    env: dict[str, str],
    deadline: float,
) -> tuple[int, str]:
    """执行安装子进程并实时写入脱敏日志，返回 (退出码, 最后一条有效输出)。"""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=creationflags,
    )
    last_line = ""
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = _sanitize_install_line(raw_line)
            if line:
                last_line = line
                with _LOCAL_ASR_LOCK:
                    _LOCAL_ASR_LOGS.append(line)
            if time.monotonic() > deadline:
                proc.kill()
                raise TimeoutError("安装超时（超过 15 分钟），请检查网络或代理后重试")
        returncode = proc.wait(timeout=30)
        return returncode, last_line
    except Exception:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        raise


def _run_local_asr_install_worker(
    cmd: list[str],
    installer: str = "pip",
    extra_env: dict[str, str] | None = None,
) -> None:
    """后台线程安装 faster-whisper（支持 pip / uv / ensurepip+pip），实时收集脱敏日志。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PIP_NO_INPUT"] = "1"
    env["NO_COLOR"] = "1"
    if extra_env:
        env.update(extra_env)

    deadline = time.monotonic() + _LOCAL_ASR_INSTALL_TIMEOUT
    try:
        if installer == "ensurepip+pip":
            ep_cmd = [sys.executable, "-m", "ensurepip", "--upgrade"]
            ep_code, ep_last = _stream_install_process(ep_cmd, env, deadline)
            if ep_code != 0:
                err_detail = ep_last or f"ensurepip 退出码 {ep_code}"
                with _LOCAL_ASR_LOCK:
                    _LOCAL_ASR_STATUS["state"] = "error"
                    _LOCAL_ASR_STATUS["message"] = "初始化 pip 失败"
                    _LOCAL_ASR_STATUS["error"] = err_detail
                    _LOCAL_ASR_STATUS["finished_at"] = time.time()
                return
            with _LOCAL_ASR_LOCK:
                _LOCAL_ASR_LOGS.append("pip 初始化完成，开始安装 faster-whisper…")

        returncode, last_line = _stream_install_process(cmd, env, deadline)
    except Exception as e:
        err_msg = _sanitize_install_line(str(e)) or "无法启动安装进程"
        with _LOCAL_ASR_LOCK:
            _LOCAL_ASR_STATUS["state"] = "error"
            _LOCAL_ASR_STATUS["message"] = "本地 ASR 安装失败"
            _LOCAL_ASR_STATUS["error"] = err_msg
            _LOCAL_ASR_STATUS["finished_at"] = time.time()
            _LOCAL_ASR_LOGS.append(f"[错误] {err_msg}")
        return

    if returncode != 0:
        err_detail = last_line or f"{installer} 退出码 {returncode}"
        if "No module named pip" in err_detail:
            err_detail = "当前 Python 环境未安装 pip，请先执行 python -m ensurepip --upgrade"
        with _LOCAL_ASR_LOCK:
            _LOCAL_ASR_STATUS["state"] = "error"
            _LOCAL_ASR_STATUS["message"] = "本地 ASR 安装失败"
            _LOCAL_ASR_STATUS["error"] = err_detail
            _LOCAL_ASR_STATUS["finished_at"] = time.time()
        return

    importlib.invalidate_caches()
    installed = be.check_faster_whisper(force_refresh=True)
    with _LOCAL_ASR_LOCK:
        _LOCAL_ASR_STATUS["finished_at"] = time.time()
        if installed:
            _LOCAL_ASR_STATUS["state"] = "installed"
            _LOCAL_ASR_STATUS["message"] = "faster-whisper 安装成功，现已可直接使用本地 ASR（无需重启服务）"
            _LOCAL_ASR_STATUS["error"] = ""
            _LOCAL_ASR_LOGS.append("✓ 安装完成，本地 ASR 已就绪")
        else:
            _LOCAL_ASR_STATUS["state"] = "error"
            _LOCAL_ASR_STATUS["message"] = "安装后仍未检测到 faster-whisper"
            _LOCAL_ASR_STATUS["error"] = "安装命令执行成功，但当前进程尚未检测到 faster-whisper，请重启服务或检查环境"
            _LOCAL_ASR_LOGS.append("[提示] 请重启 Web 服务后重试检测")


def _run_local_asr_uninstall_worker(
    cmd: list[str],
    uninstaller: str = "pip",
) -> None:
    """后台线程卸载 faster-whisper（先释放模型缓存），并实时收集脱敏日志。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PIP_NO_INPUT"] = "1"
    env["NO_COLOR"] = "1"

    released = be.clear_whisper_models()
    if released:
        with _LOCAL_ASR_LOCK:
            _LOCAL_ASR_LOGS.append(f"已释放 {released} 个已加载模型实例")

    deadline = time.monotonic() + 300
    try:
        returncode, last_line = _stream_install_process(cmd, env, deadline)
    except Exception as e:
        err_msg = _sanitize_install_line(str(e)) or "无法启动卸载进程"
        with _LOCAL_ASR_LOCK:
            _LOCAL_ASR_STATUS["state"] = "error"
            _LOCAL_ASR_STATUS["message"] = "本地 ASR 卸载失败"
            _LOCAL_ASR_STATUS["error"] = err_msg
            _LOCAL_ASR_STATUS["finished_at"] = time.time()
            _LOCAL_ASR_LOGS.append(f"[错误] {err_msg}")
        return

    if returncode != 0:
        err_detail = last_line or f"{uninstaller} 退出码 {returncode}"
        with _LOCAL_ASR_LOCK:
            _LOCAL_ASR_STATUS["state"] = "error"
            _LOCAL_ASR_STATUS["message"] = "本地 ASR 卸载失败"
            _LOCAL_ASR_STATUS["error"] = err_detail
            _LOCAL_ASR_STATUS["finished_at"] = time.time()
        return

    for mod_name in list(sys.modules):
        if mod_name == "faster_whisper" or mod_name.startswith("faster_whisper."):
            sys.modules.pop(mod_name, None)

    importlib.invalidate_caches()
    still_installed = be.check_faster_whisper(force_refresh=True)
    with _LOCAL_ASR_LOCK:
        _LOCAL_ASR_STATUS["finished_at"] = time.time()
        if not still_installed:
            _LOCAL_ASR_STATUS["state"] = "idle"
            _LOCAL_ASR_STATUS["message"] = "已从当前环境卸载 faster-whisper（已下载模型缓存未删除）"
            _LOCAL_ASR_STATUS["error"] = ""
            _LOCAL_ASR_LOGS.append("✓ 卸载完成，如需彻底释放磁盘空间可另行清理模型缓存目录")
        else:
            _LOCAL_ASR_STATUS["state"] = "error"
            _LOCAL_ASR_STATUS["message"] = "卸载后仍检测到 faster-whisper"
            _LOCAL_ASR_STATUS["error"] = "卸载命令已执行，但当前进程仍检测到 faster-whisper（可能存在文件占用），请重启服务后重试"
            _LOCAL_ASR_LOGS.append("[提示] 请重启 Web 服务后再试")


def start_local_asr_install(proxy: str | None = None) -> tuple[str, dict[str, Any]]:
    """
    启动后台安装 faster-whisper。

    返回值: (outcome, status_dict)，outcome 为 "started" | "already_installed" | "busy"。
    """
    installer, cmd, extra_env = _plan_local_asr_install(proxy)
    with _LOCAL_ASR_LOCK:
        if _LOCAL_ASR_STATUS["state"] in ("installing", "uninstalling"):
            return "busy", {
                "installed": _LOCAL_ASR_STATUS["state"] == "uninstalling",
                "state": _LOCAL_ASR_STATUS["state"],
                "message": _LOCAL_ASR_STATUS["message"],
                "error": _LOCAL_ASR_STATUS["error"],
                "started_at": _LOCAL_ASR_STATUS["started_at"],
                "finished_at": _LOCAL_ASR_STATUS["finished_at"],
                "env_label": _local_asr_env_label(),
                "model_cache_hint": _local_asr_model_cache_hint(),
                "logs": list(_LOCAL_ASR_LOGS),
            }
        if be.check_faster_whisper(force_refresh=True):
            _LOCAL_ASR_STATUS["state"] = "installed"
            _LOCAL_ASR_STATUS["message"] = "本地 ASR（faster-whisper）已安装，无需重复安装"
            _LOCAL_ASR_STATUS["error"] = ""
            return "already_installed", {
                "installed": True,
                "state": _LOCAL_ASR_STATUS["state"],
                "message": _LOCAL_ASR_STATUS["message"],
                "error": "",
                "started_at": _LOCAL_ASR_STATUS["started_at"],
                "finished_at": _LOCAL_ASR_STATUS["finished_at"],
                "env_label": _local_asr_env_label(),
                "model_cache_hint": _local_asr_model_cache_hint(),
                "logs": list(_LOCAL_ASR_LOGS),
            }
        _LOCAL_ASR_LOGS.clear()
        if installer == "uv":
            start_log = "检测到当前环境无 pip，已自动改用 uv pip 安装 faster-whisper（内置 PyAV，无需单独安装 ffmpeg）…"
        elif installer == "ensurepip+pip":
            start_log = "检测到当前环境无 pip，正在先通过 ensurepip 初始化 pip，随后安装 faster-whisper…"
        else:
            start_log = "正在启动 pip 安装 faster-whisper（内置 PyAV，无需单独安装 ffmpeg）…"
        _LOCAL_ASR_LOGS.append(start_log)
        _LOCAL_ASR_STATUS["state"] = "installing"
        _LOCAL_ASR_STATUS["message"] = "正在安装 faster-whisper，首次下载可能需要 1-3 分钟，请勿关闭服务…"
        _LOCAL_ASR_STATUS["error"] = ""
        _LOCAL_ASR_STATUS["started_at"] = time.time()
        _LOCAL_ASR_STATUS["finished_at"] = None
        snapshot = {
            "installed": False,
            "state": _LOCAL_ASR_STATUS["state"],
            "message": _LOCAL_ASR_STATUS["message"],
            "error": "",
            "started_at": _LOCAL_ASR_STATUS["started_at"],
            "finished_at": None,
            "env_label": _local_asr_env_label(),
            "model_cache_hint": _local_asr_model_cache_hint(),
            "logs": list(_LOCAL_ASR_LOGS),
        }

    worker = threading.Thread(
        target=_run_local_asr_install_worker,
        args=(cmd, installer, extra_env),
        daemon=True,
    )
    worker.start()
    return "started", snapshot


def start_local_asr_uninstall() -> tuple[str, dict[str, Any]]:
    """
    启动后台卸载 faster-whisper（仅卸载当前环境中的 faster-whisper 包，不删模型缓存）。

    返回值: (outcome, status_dict)，outcome 为 "started" | "already_uninstalled" | "busy"。
    """
    uninstaller, cmd = _plan_local_asr_uninstall()
    with _LOCAL_ASR_LOCK:
        if _LOCAL_ASR_STATUS["state"] in ("installing", "uninstalling"):
            return "busy", {
                "installed": _LOCAL_ASR_STATUS["state"] == "uninstalling",
                "state": _LOCAL_ASR_STATUS["state"],
                "message": _LOCAL_ASR_STATUS["message"],
                "error": _LOCAL_ASR_STATUS["error"],
                "started_at": _LOCAL_ASR_STATUS["started_at"],
                "finished_at": _LOCAL_ASR_STATUS["finished_at"],
                "env_label": _local_asr_env_label(),
                "model_cache_hint": _local_asr_model_cache_hint(),
                "logs": list(_LOCAL_ASR_LOGS),
            }
        if not be.check_faster_whisper(force_refresh=True):
            _LOCAL_ASR_STATUS["state"] = "idle"
            _LOCAL_ASR_STATUS["message"] = "当前环境未安装 faster-whisper，无需卸载"
            _LOCAL_ASR_STATUS["error"] = ""
            return "already_uninstalled", {
                "installed": False,
                "state": _LOCAL_ASR_STATUS["state"],
                "message": _LOCAL_ASR_STATUS["message"],
                "error": "",
                "started_at": _LOCAL_ASR_STATUS["started_at"],
                "finished_at": _LOCAL_ASR_STATUS["finished_at"],
                "env_label": _local_asr_env_label(),
                "model_cache_hint": _local_asr_model_cache_hint(),
                "logs": list(_LOCAL_ASR_LOGS),
            }
        _LOCAL_ASR_LOGS.clear()
        _LOCAL_ASR_LOGS.append(f"正在通过 {uninstaller} 从当前环境卸载 faster-whisper…")
        _LOCAL_ASR_STATUS["state"] = "uninstalling"
        _LOCAL_ASR_STATUS["message"] = "正在卸载 faster-whisper，请稍候…"
        _LOCAL_ASR_STATUS["error"] = ""
        _LOCAL_ASR_STATUS["started_at"] = time.time()
        _LOCAL_ASR_STATUS["finished_at"] = None
        snapshot = {
            "installed": True,
            "state": _LOCAL_ASR_STATUS["state"],
            "message": _LOCAL_ASR_STATUS["message"],
            "error": "",
            "started_at": _LOCAL_ASR_STATUS["started_at"],
            "finished_at": None,
            "env_label": _local_asr_env_label(),
            "model_cache_hint": _local_asr_model_cache_hint(),
            "logs": list(_LOCAL_ASR_LOGS),
        }

    worker = threading.Thread(
        target=_run_local_asr_uninstall_worker,
        args=(cmd, uninstaller),
        daemon=True,
    )
    worker.start()
    return "started", snapshot


def safe_resolve_output_folder(base_dir: Path, folder_name: str) -> Path:
    """安全解析 output 目录下的直接子文件夹，防止路径穿越。"""
    if not folder_name or folder_name in {".", ".."}:
        raise ValueError("无效的目录名")
    if "/" in folder_name or "\\" in folder_name or os.path.basename(folder_name) != folder_name:
        raise ValueError("无效的目录名")
    if folder_name.startswith("."):
        raise ValueError("不允许访问隐藏目录")

    base_resolved = base_dir.resolve()
    target = (base_resolved / folder_name).resolve()
    if os.path.commonpath([str(base_resolved), str(target)]) != str(base_resolved):
        raise ValueError("路径越界")
    if target == base_resolved or not target.is_dir():
        raise FileNotFoundError(f"目录不存在: {folder_name}")
    return target


def read_result_folder(folder: Path, cached: bool = False) -> dict[str, Any]:
    """读取单个字幕输出目录的 SRT、TXT 和元信息。"""
    meta_path = folder / "metadata.json"
    srt_path = folder / "subtitle.srt"
    txt_path = folder / "subtitle.txt"

    if not meta_path.is_file():
        raise FileNotFoundError(f"缺少 metadata.json: {folder.name}")

    with meta_path.open("r", encoding="utf-8") as f:
        metadata = json.load(f)
    # 不向前端回传本机完整路径，仅保留文件夹名供预览和下载
    metadata.pop("output_dir", None)

    srt_content = srt_path.read_text(encoding="utf-8") if srt_path.is_file() else ""
    txt_content = txt_path.read_text(encoding="utf-8") if txt_path.is_file() else ""

    return {
        "folder_name": folder.name,
        "cached": cached,
        "metadata": metadata,
        "srt": srt_content,
        "txt": txt_content,
        "has_srt": srt_path.is_file(),
        "has_txt": txt_path.is_file(),
        "has_metadata": True,
        "char_count": len(txt_content),
        "line_count": len([line for line in txt_content.splitlines() if line.strip()]),
    }


def list_history(output_dir: Path) -> list[dict[str, Any]]:
    """列出输出目录下已保存的字幕记录（按修改时间倒序）。"""
    if not output_dir.exists() or not output_dir.is_dir():
        return []

    items: list[tuple[float, dict[str, Any]]] = []
    for entry in output_dir.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        meta_path = entry / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            with meta_path.open("r", encoding="utf-8") as f:
                meta = json.load(f)
            mtime = meta_path.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            continue
        items.append((
            mtime,
            {
                "folder_name": entry.name,
                "bvid": meta.get("bvid", ""),
                "title": meta.get("title", ""),
                "author": meta.get("author", ""),
                "page": meta.get("page", 1),
                "part": meta.get("part", ""),
                "duration": meta.get("duration", 0),
                "source": meta.get("source", ""),
                "elapsed_seconds": meta.get("elapsed_seconds"),
                "updated_at": mtime,
                "has_srt": (entry / "subtitle.srt").is_file(),
                "has_txt": (entry / "subtitle.txt").is_file(),
            },
        ))

    items.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in items]


# ═══════════════════════════════════════════════════════════════════════════════
# 核心提取编排（复用 bili_subtitle_extractor，线程安全无 stdout 劫持）
# ═══════════════════════════════════════════════════════════════════════════════


def _download_subtitle_with_proxy(
    subtitle_url: str,
    ssl_verify: bool = True,
    proxy: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """下载字幕 JSON；有代理时走 bili_subtitle_extractor.http_get_json。"""
    if not proxy:
        return be.download_subtitle_json(subtitle_url, ssl_verify=ssl_verify)
    if subtitle_url.startswith("//"):
        subtitle_url = "https:" + subtitle_url
    body = be.http_get_json(subtitle_url, ssl_verify=ssl_verify, proxy=proxy).get("body", [])
    lines = [item.get("content", "") for item in body if item.get("content")]
    return "\n".join(lines), body


def query_video_details(
    raw_input: str,
    ssl_verify: bool = True,
    proxy: str | None = None,
) -> dict[str, Any]:
    """解析输入并查询视频信息及各分P的可用字幕轨道。"""
    parsed = parse_video_input(raw_input)
    bvid = parsed["bvid"]
    info = be.fetch_video_info(bvid, ssl_verify=ssl_verify, proxy=proxy)

    pages_out: list[dict[str, Any]] = []
    for p in info["pages"]:
        subs = be.fetch_subtitle_list(bvid, p["cid"], ssl_verify=ssl_verify, proxy=proxy)
        best = be.find_best_subtitle(subs)
        best_lan = best.get("lan") if best else None
        pages_out.append({
            "page": p["page"],
            "cid": p["cid"],
            "part": p["part"] or info["title"],
            "duration": p.get("duration", 0),
            "subtitles": [
                {
                    "lan": s.get("lan", ""),
                    "lan_doc": s.get("lan_doc", s.get("lan", "未知")),
                    "has_url": bool(s.get("subtitle_url")),
                    "is_best": best_lan is not None and s.get("lan") == best_lan,
                }
                for s in subs
            ],
            "has_subtitle": bool(best and best.get("subtitle_url")),
        })

    return {
        "parsed": parsed,
        "video": {
            "bvid": bvid,
            "aid": info["aid"],
            "title": info["title"],
            "author": info["author"],
            "duration": info["duration"],
            "page_count": len(pages_out),
            "pages": pages_out,
        },
    }


def run_extraction(
    raw_input: str,
    output_dir: Path,
    page: int | str = 1,
    asr_key: str = "",
    asr_model: str = "",
    asr_provider: str = be.DEFAULT_ASR_PROVIDER,
    asr_device: str = be.LOCAL_ASR_DEFAULT_DEVICE,
    asr_compute_type: str = be.LOCAL_ASR_DEFAULT_COMPUTE_TYPE,
    asr_language: str = be.LOCAL_ASR_DEFAULT_LANGUAGE,
    asr_model_dir: str | None = None,
    asr_vad_filter: bool = True,
    proxy: str | None = None,
    use_ytdlp: bool = False,
    ssl_verify: bool = True,
    use_cache: bool = True,
) -> dict[str, Any]:
    """执行字幕提取，返回结构化日志与所有分P的 SRT/TXT/元信息。"""
    parsed = parse_video_input(raw_input)
    bvid = parsed["bvid"]
    logs: list[str] = []

    run_t0 = time.perf_counter()
    logs.append(f"[1/5] 获取视频信息 ({bvid})...")
    info = be.fetch_video_info(bvid, ssl_verify=ssl_verify, proxy=proxy)
    info_elapsed = time.perf_counter() - run_t0
    logs.append(
        f"标题: {info['title']} | UP主: {info['author']} | 分P数: {len(info['pages'])} "
        f"| 耗时 {be.fmt_elapsed(info_elapsed)}"
    )

    if page == "all":
        pages = info["pages"]
    else:
        page_num = int(page)
        if page_num < 1 or page_num > len(info["pages"]):
            raise ValueError(f"页码 {page_num} 超出范围 (1-{len(info['pages'])})")
        pages = [info["pages"][page_num - 1]]

    output_dir.mkdir(parents=True, exist_ok=True)
    cache = be.Cache(str(output_dir / ".cache")) if use_cache else None

    results: list[dict[str, Any]] = []
    for p in pages:
        cid = p["cid"]
        page_num = p["page"]
        part_title = p["part"] or info["title"]
        logs.append(f"── 第 {page_num}P: {part_title[:40]} (cid={cid}) ──")

        # 检查缓存（若缓存对应的目录仍存在且含字幕文件则直接复用）
        if cache:
            with _CACHE_LOCK:
                cached = cache.get(bvid, cid)
            if cached and cached.get("output_dir"):
                cached_folder = Path(cached["output_dir"])
                if (
                    cached_folder.is_dir()
                    and (cached_folder / "metadata.json").is_file()
                    and (cached_folder / "subtitle.srt").is_file()
                    and (cached_folder / "subtitle.txt").is_file()
                ):
                    logs.append("[缓存命中] 直接读取已保存字幕")
                    results.append(read_result_folder(cached_folder, cached=True))
                    continue

        page_t0 = time.perf_counter()
        timing: dict[str, float] = {}
        logs.append("[2/5] 检测字幕...")
        subs = be.fetch_subtitle_list(bvid, cid, ssl_verify=ssl_verify, proxy=proxy)
        target = be.find_best_subtitle(subs)

        extra_meta: dict[str, Any] = {}
        if target and target.get("subtitle_url"):
            lang = target.get("lan_doc", target.get("lan", "未知"))
            logs.append(f"发现字幕 ({lang})，直接提取")
            sub_t0 = time.perf_counter()
            txt, body = _download_subtitle_with_proxy(
                target["subtitle_url"],
                ssl_verify=ssl_verify,
                proxy=proxy,
            )
            srt, _ = be.body_to_srt(body)
            sub_elapsed = time.perf_counter() - sub_t0
            timing["subtitle_seconds"] = round(sub_elapsed, 2)
            logs.append(f"字幕下载完成 ({be.fmt_elapsed(sub_elapsed)})")
            source = "bilibili_subtitle"
            subtitle_lang = lang
            timestamp_mode = "exact"
        else:
            logs.append("无可用字幕，准备下载音频并走 ASR 转写...")
            try:
                provider = be.resolve_asr_provider(asr_provider, asr_key)
            except RuntimeError as e:
                raise ValueError(str(e)) from e
            resolved_model = (asr_model or "").strip() or be.default_asr_model_for_provider(provider)
            if provider == "siliconflow" and not (asr_key or "").strip():
                raise ValueError(
                    "已选择硅基流动 ASR，但未填写 API Key。"
                    "请在高级选项中填写硅基流动 API Key，或设置环境变量 SILICONFLOW_API_KEY。"
                )
            if provider == "faster-whisper" and not be.check_faster_whisper():
                raise ValueError(
                    "未安装 faster-whisper，请先执行: pip install faster-whisper"
                )
            audio_path = output_dir / ".temp" / f"{bvid}_p{page_num}.m4a"
            audio_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                mode_label = "yt-dlp" if use_ytdlp else "直链"
                logs.append(f"[3/5] 下载音频（{mode_label}）...")
                dl_t0 = time.perf_counter()
                if use_ytdlp:
                    be.download_audio_ytdlp(bvid, str(audio_path), proxy)
                else:
                    audio_info = be.fetch_audio_url(bvid, cid, ssl_verify=ssl_verify, proxy=proxy)
                    if not audio_info:
                        raise RuntimeError("无法获取 DASH 音频流，请尝试勾选 yt-dlp 下载")
                    be.download_audio_direct(
                        audio_info["url"],
                        str(audio_path),
                        ssl_verify=ssl_verify,
                        proxy=proxy,
                    )
                dl_elapsed = time.perf_counter() - dl_t0
                timing["download_seconds"] = round(dl_elapsed, 2)
                size_mb = audio_path.stat().st_size / 1024 / 1024
                logs.append(f"音频下载完成: {size_mb:.1f} MB ({be.fmt_elapsed(dl_elapsed)})")

                logs.append(f"[4/5] ASR 语音转文字 ({provider}: {resolved_model})...")
                asr_t0 = time.perf_counter()
                if provider == "faster-whisper":
                    txt, segments, whisper_meta = be.transcribe_faster_whisper(
                        str(audio_path),
                        model_name=resolved_model,
                        device=asr_device,
                        compute_type=asr_compute_type,
                        language=asr_language,
                        model_dir=asr_model_dir,
                        vad_filter=asr_vad_filter,
                    )
                    srt, _ = be.segments_to_srt(segments)
                    source = "asr_faster_whisper"
                    if whisper_meta.get("fallback_warning"):
                        logs.append(f"⚠ {whisper_meta['fallback_warning']}")
                    detected_lang = whisper_meta.get("language")
                    lang_suffix = f", {detected_lang}" if detected_lang else ""
                    subtitle_lang = f"faster-whisper ({resolved_model}{lang_suffix})"
                    timestamp_mode = "exact"
                    extra_meta = {
                        "asr_model": resolved_model,
                        "asr_language": detected_lang,
                    }
                else:
                    txt, _ = be.transcribe_siliconflow(
                        str(audio_path),
                        asr_key,
                        resolved_model,
                        proxy=proxy,
                        ssl_verify=ssl_verify,
                    )
                    srt, _ = be.asr_text_to_srt(txt)
                    source = "asr_siliconflow"
                    subtitle_lang = f"ASR ({resolved_model})"
                    timestamp_mode = "estimated"
                    extra_meta = {"asr_model": resolved_model}
                asr_elapsed = time.perf_counter() - asr_t0
                timing["asr_seconds"] = round(asr_elapsed, 2)
                logs.append(f"ASR 转写完成 ({be.fmt_elapsed(asr_elapsed)})")
            finally:
                try:
                    if audio_path.exists():
                        audio_path.unlink()
                except OSError:
                    pass

        page_elapsed = round(time.perf_counter() - page_t0, 2)
        timing["total_seconds"] = page_elapsed
        logs.append("[5/5] 保存字幕...")
        metadata: dict[str, Any] = {
            "bvid": bvid,
            "aid": info["aid"],
            "title": info["title"],
            "author": info["author"],
            "page": page_num,
            "part": part_title,
            "cid": cid,
            "duration": p.get("duration", 0),
            "source": source,
            "subtitle_lang": subtitle_lang,
            "timestamp_mode": timestamp_mode,
            "elapsed_seconds": page_elapsed,
            "timing": timing,
            "extractor_version": be.__version__,
            **extra_meta,
        }
        out_str = be.save_output(str(output_dir), bvid, part_title, page_num, srt, txt, metadata)
        out_path = Path(out_str).resolve()
        metadata["output_dir"] = str(out_path)
        if cache:
            with _CACHE_LOCK:
                cache.set(bvid, cid, dict(metadata))
        logs.append(f"✓ 已保存文件夹: {out_path.name} (耗时 {be.fmt_elapsed(page_elapsed)})")
        results.append(read_result_folder(out_path, cached=False))

    run_elapsed = round(time.perf_counter() - run_t0, 2)
    logs.append(f"完成，共处理 {len(results)} 个分P，总耗时 {be.fmt_elapsed(run_elapsed)}")
    return {
        "parsed": parsed,
        "video": {
            "bvid": bvid,
            "aid": info["aid"],
            "title": info["title"],
            "author": info["author"],
            "duration": info["duration"],
            "page_count": len(info["pages"]),
        },
        "elapsed_seconds": run_elapsed,
        "logs": logs,
        "results": results,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# HTTP 服务
# ═══════════════════════════════════════════════════════════════════════════════


def _parse_page_param(value: Any) -> int | str:
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 1:
            raise ValueError("分P页码必须大于等于 1")
        return value
    text = str(value or "1").strip().lower()
    if text == "all":
        return "all"
    if text.isdigit():
        num = int(text)
        if num >= 1:
            return num
    raise ValueError(f"无效的分P参数: {value}（请填写正整数或 'all'）")


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def make_handler():
    """生成 HTTP 请求处理器类（不预设或暴露任何本地输出目录）。"""

    class BiliWebHandler(BaseHTTPRequestHandler):
        server_version = f"BiliSubtitleWeb/{be.__version__}"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # 保持控制台输出简洁
            print(f"[{self.address_string()}] {format % args}")

        def _is_same_origin(self) -> bool:
            """若请求携带 Origin 头，则校验其与 Host 同源，降低跨站触发风险。"""
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            host = (self.headers.get("Host") or "").strip().lower()
            parsed_origin = urllib.parse.urlparse(origin)
            if parsed_origin.scheme not in {"http", "https"}:
                return False
            return parsed_origin.netloc.lower() == host

        def _send_bytes(
            self,
            status: int,
            data: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                status,
                raw,
                "application/json; charset=utf-8",
                {"Cache-Control": "no-store"},
            )

        def _send_error_json(self, status: int, message: str) -> None:
            self._send_json(status, {"ok": False, "error": message})

        def _read_json_body(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError:
                raise ValueError("无效的 Content-Length 请求头")
            if length < 0 or length > MAX_REQUEST_BYTES:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("请求体必须是合法 JSON")
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def _serve_static(self, path: str) -> bool:
            entry = STATIC_FILES.get(path)
            if not entry:
                return False
            filename, content_type = entry
            file_path = (WEB_DIR / filename).resolve()
            if not file_path.is_file() or file_path.parent != WEB_DIR.resolve():
                self._send_error_json(HTTPStatus.NOT_FOUND, "静态资源不存在")
                return True
            self._send_bytes(
                HTTPStatus.OK,
                file_path.read_bytes(),
                content_type,
                {"Cache-Control": "no-cache"},
            )
            return True

        def do_GET(self) -> None:  # noqa: N802
            parsed_url = urllib.parse.urlparse(self.path)
            path = parsed_url.path
            qs = urllib.parse.parse_qs(parsed_url.query)

            if self._serve_static(path):
                return

            if path == "/api/config":
                asr_status = get_local_asr_status(refresh=False)
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "version": be.__version__,
                    "default_asr_provider": be.DEFAULT_ASR_PROVIDER,
                    "default_asr_model": be.SILICONFLOW_ASR_MODEL,
                    "default_local_asr_model": be.LOCAL_ASR_DEFAULT_MODEL,
                    "local_asr_models": [
                        {"value": value, "label": label}
                        for value, label in be.LOCAL_ASR_MODELS
                    ],
                    "default_local_asr_device": be.LOCAL_ASR_DEFAULT_DEVICE,
                    "default_local_asr_compute_type": be.LOCAL_ASR_DEFAULT_COMPUTE_TYPE,
                    "default_local_asr_language": be.LOCAL_ASR_DEFAULT_LANGUAGE,
                    "local_asr_languages": [
                        {"value": value, "label": label}
                        for value, label in be.LOCAL_ASR_LANGUAGES
                    ],
                    "ytdlp_available": be.check_ytdlp(),
                    "faster_whisper_available": asr_status["installed"],
                    "local_asr_install_state": asr_status["state"],
                    "has_env_asr_key": bool(os.environ.get("SILICONFLOW_API_KEY", "").strip()),
                    "has_env_proxy": bool(os.environ.get("BILI_PROXY", "").strip()),
                    "has_env_asr_model_dir": bool(os.environ.get("BILI_ASR_MODEL_DIR", "").strip()),
                })
                return

            if path == "/api/local-asr/status":
                refresh = _parse_bool(qs.get("refresh", ["0"])[0], default=False)
                self._send_json(HTTPStatus.OK, {"ok": True, **get_local_asr_status(refresh=refresh)})
                return

            if path == "/api/history":
                token = qs.get("folder_token", [None])[0]
                try:
                    out_dir = resolve_selected_dir(token)
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "items": list_history(out_dir),
                })
                return

            if path == "/api/history/item":
                folder_name = qs.get("folder", [""])[0]
                token = qs.get("folder_token", [None])[0]
                try:
                    out_dir = resolve_selected_dir(token)
                    folder = safe_resolve_output_folder(out_dir, folder_name)
                    data = read_result_folder(folder, cached=False)
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                except FileNotFoundError as e:
                    self._send_error_json(HTTPStatus.NOT_FOUND, str(e))
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "item": data})
                return

            if path == "/api/download":
                folder_name = qs.get("folder", [""])[0]
                file_name = qs.get("file", [""])[0]
                token = qs.get("folder_token", [None])[0]
                if file_name not in ALLOWED_DOWNLOAD_FILES:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "不允许下载该文件")
                    return
                try:
                    out_dir = resolve_selected_dir(token)
                    folder = safe_resolve_output_folder(out_dir, folder_name)
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                except FileNotFoundError as e:
                    self._send_error_json(HTTPStatus.NOT_FOUND, str(e))
                    return

                target = folder / file_name
                if not target.is_file():
                    self._send_error_json(HTTPStatus.NOT_FOUND, f"文件不存在: {file_name}")
                    return

                mime = (
                    "application/json; charset=utf-8"
                    if file_name.endswith(".json")
                    else "text/plain; charset=utf-8"
                )
                download_name = f"{folder_name}_{file_name}"
                quoted = urllib.parse.quote(download_name)
                ascii_fallback = file_name
                self._send_bytes(
                    HTTPStatus.OK,
                    target.read_bytes(),
                    mime,
                    {
                        "Cache-Control": "no-store",
                        "Content-Disposition": (
                            f'attachment; filename="{ascii_fallback}"; '
                            f"filename*=UTF-8''{quoted}"
                        ),
                    },
                )
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "接口不存在")

        def do_POST(self) -> None:  # noqa: N802
            parsed_url = urllib.parse.urlparse(self.path)
            path = parsed_url.path

            try:
                body = self._read_json_body()
            except ValueError as e:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                return

            if path == "/api/extract-bvid":
                raw_input = body.get("input", "")
                try:
                    result = parse_video_input(raw_input)
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, **result})
                return

            if path == "/api/video-info":
                raw_input = body.get("input", "")
                proxy = (str(body.get("proxy") or "").strip()
                         or os.environ.get("BILI_PROXY", "").strip()
                         or None)
                ssl_verify = _parse_bool(body.get("ssl_verify"), default=True)
                try:
                    data = query_video_details(raw_input, ssl_verify=ssl_verify, proxy=proxy)
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                except Exception as e:
                    self._send_error_json(HTTPStatus.BAD_GATEWAY, f"获取视频信息失败: {e}")
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, **data})
                return

            if path == "/api/select-folder":
                try:
                    selected_path = pick_output_folder()
                except RuntimeError as e:
                    if str(e) == "FOLDER_PICKER_BUSY":
                        self._send_error_json(HTTPStatus.CONFLICT, "文件夹选择窗口已打开，请先完成选择或取消")
                        return
                    self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(e))
                    return
                if selected_path is None:
                    self._send_json(HTTPStatus.OK, {"ok": True, "cancelled": True})
                    return
                token = register_selected_dir(selected_path)
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "cancelled": False,
                    "folder_token": token,
                    "folder_name": display_folder_name(selected_path),
                })
                return

            if path == "/api/local-asr/install":
                if not self._is_same_origin():
                    self._send_error_json(HTTPStatus.FORBIDDEN, "拒绝跨源触发依赖安装")
                    return
                proxy = (str(body.get("proxy") or "").strip()
                         or os.environ.get("BILI_PROXY", "").strip()
                         or None)
                try:
                    outcome, status_data = start_local_asr_install(proxy=proxy)
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                except RuntimeError as e:
                    self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(e))
                    return
                if outcome == "busy":
                    self._send_json(HTTPStatus.CONFLICT, {
                        "ok": False,
                        "error": "本地 ASR 正在安装中，请稍候",
                        **status_data,
                    })
                    return
                if outcome == "already_installed":
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "already_installed": True,
                        **status_data,
                    })
                    return
                self._send_json(HTTPStatus.ACCEPTED, {
                    "ok": True,
                    "started": True,
                    **status_data,
                })
                return

            if path == "/api/local-asr/uninstall":
                if not self._is_same_origin():
                    self._send_error_json(HTTPStatus.FORBIDDEN, "拒绝跨源触发依赖卸载")
                    return
                try:
                    outcome, status_data = start_local_asr_uninstall()
                except RuntimeError as e:
                    self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(e))
                    return
                if outcome == "busy":
                    self._send_json(HTTPStatus.CONFLICT, {
                        "ok": False,
                        "error": "本地 ASR 正在处理安装或卸载任务，请稍候",
                        **status_data,
                    })
                    return
                if outcome == "already_uninstalled":
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "already_uninstalled": True,
                        **status_data,
                    })
                    return
                self._send_json(HTTPStatus.ACCEPTED, {
                    "ok": True,
                    "started": True,
                    **status_data,
                })
                return

            if path == "/api/extract":
                raw_input = body.get("input", "")
                asr_provider = str(body.get("asr_provider") or be.DEFAULT_ASR_PROVIDER).strip().lower()
                asr_key = (str(body.get("asr_key") or "").strip()
                           or os.environ.get("SILICONFLOW_API_KEY", "").strip())
                asr_local_model = str(body.get("asr_local_model") or "").strip()
                raw_asr_model = str(body.get("asr_model") or "").strip()
                if asr_provider == "faster-whisper":
                    asr_model = asr_local_model or raw_asr_model
                elif asr_provider == "siliconflow":
                    asr_model = raw_asr_model
                else:
                    # auto 模式下仅当确认无云端 Key 时才采用本地下拉模型，避免误传给硅基流动
                    asr_model = raw_asr_model or (asr_local_model if not asr_key else "")
                asr_device = str(body.get("asr_device") or "").strip() or be.LOCAL_ASR_DEFAULT_DEVICE
                asr_compute_type = (
                    str(body.get("asr_compute_type") or "").strip()
                    or be.LOCAL_ASR_DEFAULT_COMPUTE_TYPE
                )
                asr_language = str(body.get("asr_language") or "").strip() or be.LOCAL_ASR_DEFAULT_LANGUAGE
                asr_model_dir = (os.environ.get("BILI_ASR_MODEL_DIR", "").strip() or None)
                asr_vad_filter = _parse_bool(body.get("asr_vad_filter"), default=True)
                proxy = (str(body.get("proxy") or "").strip()
                         or os.environ.get("BILI_PROXY", "").strip()
                         or None)
                use_ytdlp = _parse_bool(body.get("use_ytdlp"), default=False)
                ssl_verify = _parse_bool(body.get("ssl_verify"), default=True)
                use_cache = _parse_bool(body.get("use_cache"), default=True)
                try:
                    output_dir = resolve_selected_dir(body.get("folder_token"))
                    page = _parse_page_param(body.get("page", "1"))
                    data = run_extraction(
                        raw_input=raw_input,
                        output_dir=output_dir,
                        page=page,
                        asr_key=asr_key,
                        asr_model=asr_model,
                        asr_provider=asr_provider,
                        asr_device=asr_device,
                        asr_compute_type=asr_compute_type,
                        asr_language=asr_language,
                        asr_model_dir=asr_model_dir,
                        asr_vad_filter=asr_vad_filter,
                        proxy=proxy,
                        use_ytdlp=use_ytdlp,
                        ssl_verify=ssl_verify,
                        use_cache=use_cache,
                    )
                except ValueError as e:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, str(e))
                    return
                except Exception as e:
                    self._send_error_json(HTTPStatus.BAD_GATEWAY, f"字幕提取失败: {e}")
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, **data})
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "接口不存在")

    return BiliWebHandler


def create_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    """创建本地 Web 服务器实例。"""
    handler_cls = make_handler()
    return ThreadingHTTPServer((host, port), handler_cls)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="bili-subtitle-web",
        description=f"B站字幕提取器 Web 前端 v{be.__version__}",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址 (默认: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="监听端口 (默认: 8000)")
    parser.add_argument("--no-open", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    try:
        server = create_server(host=args.host, port=args.port)
    except OSError as e:
        print(f"错误: 无法在 {args.host}:{args.port} 启动服务: {e}")
        sys.exit(1)

    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    url = f"http://{display_host}:{server.server_address[1]}/"
    print(f"B站字幕提取器 Web 前端 v{be.__version__}")
    print(f"服务地址: {url}")
    print("按 Ctrl+C 停止服务")

    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
