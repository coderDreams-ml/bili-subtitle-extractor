#!/usr/bin/env python3
"""
B站字幕提取器 — 本地 Web 前端服务（纯标准库，零额外依赖）。

启动方式:
    python web_app.py
    python web_app.py --port 8080 --no-open
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import threading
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
    asr_model: str = be.SILICONFLOW_ASR_MODEL,
    proxy: str | None = None,
    use_ytdlp: bool = False,
    ssl_verify: bool = True,
    use_cache: bool = True,
) -> dict[str, Any]:
    """执行字幕提取，返回结构化日志与所有分P的 SRT/TXT/元信息。"""
    parsed = parse_video_input(raw_input)
    bvid = parsed["bvid"]
    logs: list[str] = []

    logs.append(f"[1/5] 获取视频信息 ({bvid})...")
    info = be.fetch_video_info(bvid, ssl_verify=ssl_verify, proxy=proxy)
    logs.append(f"标题: {info['title']} | UP主: {info['author']} | 分P数: {len(info['pages'])}")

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

        logs.append("[2/5] 检测字幕...")
        subs = be.fetch_subtitle_list(bvid, cid, ssl_verify=ssl_verify, proxy=proxy)
        target = be.find_best_subtitle(subs)

        if target and target.get("subtitle_url"):
            lang = target.get("lan_doc", target.get("lan", "未知"))
            logs.append(f"发现字幕 ({lang})，直接提取")
            txt, body = _download_subtitle_with_proxy(
                target["subtitle_url"],
                ssl_verify=ssl_verify,
                proxy=proxy,
            )
            srt, _ = be.body_to_srt(body)
            source = "bilibili_subtitle"
            subtitle_lang = lang
        else:
            logs.append("无可用字幕，准备下载音频并走 ASR 转写...")
            if not asr_key:
                raise ValueError(
                    "该分P没有官方/AI字幕，需要 ASR 转写。"
                    "请在高级选项中填写硅基流动 API Key，或设置环境变量 SILICONFLOW_API_KEY。"
                )
            audio_path = output_dir / ".temp" / f"{bvid}_p{page_num}.m4a"
            audio_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                mode_label = "yt-dlp" if use_ytdlp else "直链"
                logs.append(f"[3/5] 下载音频（{mode_label}）...")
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
                size_mb = audio_path.stat().st_size / 1024 / 1024
                logs.append(f"音频下载完成: {size_mb:.1f} MB")

                logs.append(f"[4/5] ASR 语音转文字 ({asr_model})...")
                txt, _ = be.transcribe_siliconflow(
                    str(audio_path),
                    asr_key,
                    asr_model,
                    proxy=proxy,
                    ssl_verify=ssl_verify,
                )
                srt, _ = be.asr_text_to_srt(txt)
                source = "asr_siliconflow"
                subtitle_lang = f"ASR ({asr_model})"
            finally:
                try:
                    if audio_path.exists():
                        audio_path.unlink()
                except OSError:
                    pass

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
            "extractor_version": be.__version__,
        }
        out_str = be.save_output(str(output_dir), bvid, part_title, page_num, srt, txt, metadata)
        out_path = Path(out_str).resolve()
        metadata["output_dir"] = str(out_path)
        if cache:
            with _CACHE_LOCK:
                cache.set(bvid, cid, dict(metadata))
        logs.append(f"✓ 已保存文件夹: {out_path.name}")
        results.append(read_result_folder(out_path, cached=False))

    logs.append(f"完成，共处理 {len(results)} 个分P")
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
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "version": be.__version__,
                    "default_asr_model": be.SILICONFLOW_ASR_MODEL,
                    "ytdlp_available": be.check_ytdlp(),
                    "has_env_asr_key": bool(os.environ.get("SILICONFLOW_API_KEY", "").strip()),
                    "has_env_proxy": bool(os.environ.get("BILI_PROXY", "").strip()),
                })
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

            if path == "/api/extract":
                raw_input = body.get("input", "")
                asr_key = (str(body.get("asr_key") or "").strip()
                           or os.environ.get("SILICONFLOW_API_KEY", "").strip())
                asr_model = str(body.get("asr_model") or "").strip() or be.SILICONFLOW_ASR_MODEL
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
