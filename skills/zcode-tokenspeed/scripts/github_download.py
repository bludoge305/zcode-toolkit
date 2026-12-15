#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub 资源下载器：统一镜像配置 + 下载前测速选优 + 多线程分块下载。

本模块是插件内「GitHub 下载」能力的唯一配置源：

* `GITHUB_MIRRORS` 集中声明内置的 5 个镜像前缀（新增/替换镜像只改这一处）；
* `speed_test_mirrors()` 在每次下载前并发测速所有镜像，按可用且最快的顺序返回；
* `download_file()` 自动选最快镜像，用 16~32 个连接分块下载；测速/下载失败自动
  切换下一个镜像，全部失败时抛出带逐镜像原因的 `DownloadError`；
* 下载过程包含：线程池任务分配、进度回调、分块原位合并、失败清理临时文件、
  请求超时与分块重试、日志输出。

仅使用 Python 标准库（与仓库其余脚本一致），可直接作为命令行工具使用：

    python github_download.py <url> -o <输出文件> --connections 24
    python github_download.py --list-mirrors
    python github_download.py <url> --speed-test
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:                                   # 控制台编码安全网（见 _console.py 的说明）
    from _console import bad_mark, ok_mark, safe_stdio
except ImportError:                    # 被别处 import 时脚本目录可能不在 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _console import bad_mark, ok_mark, safe_stdio

# ------------------------------------------------------------------ 统一镜像配置
# 维护说明：镜像前缀必须是 http(s) URL 且以 `/` 结尾；下载地址 = 前缀 + GitHub 原始地址。
# 顺序只影响「测速结果相同」时的兜底顺序，不影响实际选择（永远按测速结果排序）。
GITHUB_MIRRORS = (
    {"name": "gh-proxy", "url": "https://gh-proxy.com/"},
    {"name": "ghfast", "url": "https://ghfast.top/"},
    {"name": "gh-proxy-org", "url": "https://gh-proxy.org/"},
    {"name": "ghproxy-net", "url": "https://ghproxy.net/"},
    {"name": "mirror-ghproxy", "url": "https://mirror.ghproxy.com/"},
)

DEFAULT_MIRROR = GITHUB_MIRRORS[0]["url"]
MIN_CONNECTIONS = 16
MAX_CONNECTIONS = 32
DEFAULT_CONNECTIONS = 24

DEFAULT_SPEED_TIMEOUT = 5.0          # 单个镜像测速超时（秒）
DEFAULT_REQUEST_TIMEOUT = 30.0       # 单个分块请求超时（秒）
DEFAULT_RETRIES = 3                  # 分块/单流下载重试次数
PROBE_BYTES = 128 * 1024             # 测速读取字节数（Range 0-128KB）
CHUNK_MIN = 256 * 1024               # 分块下限 256KB
CHUNK_MAX = 4 * 1024 * 1024          # 分块上限 4MB
USER_AGENT = "zcode-tokenspeed-github-downloader/1.0"
GITHUB_RELEASE_RE = re.compile(
    r"^https?://github\.com/[^/]+/[^/]+/releases/(?:[^/]+/)?download/", re.I)


class DownloadError(RuntimeError):
    """下载失败（测速全部失败 / 所有镜像下载失败 / 参数非法）。"""


# ------------------------------------------------------------------ 基础工具

def mirror_urls() -> list[str]:
    """返回内置镜像前缀列表（按配置顺序）。"""
    return [m["url"] for m in GITHUB_MIRRORS]


def normalize_mirror(mirror: str | None) -> str:
    """校验并规范化镜像前缀：必须是 http(s) URL，且以 `/` 结尾。"""
    raw = (mirror or DEFAULT_MIRROR).strip()
    if not raw:
        raw = DEFAULT_MIRROR
    if any(ch in raw for ch in " \t\r\n\"'`\\"):
        raise ValueError(f"镜像地址含非法字符：{raw!r}")
    if not re.match(r"^https?://[^/]+", raw, re.I):
        raise ValueError(f"镜像地址必须是 http(s) URL：{raw!r}")
    return raw if raw.endswith("/") else raw + "/"


def normalize_connections(value, *, default: int = DEFAULT_CONNECTIONS) -> int:
    """把连接数规范到 16~32；空值用默认值，超界自动夹紧。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_CONNECTIONS, min(MAX_CONNECTIONS, n))


def strip_mirror(url: str, mirrors: list[str] | None = None) -> str:
    """剥掉镜像前缀，得到 GitHub 原始地址（不认识的前缀原样返回）。"""
    if not url:
        return url
    for base in sorted(mirrors or mirror_urls(), key=len, reverse=True):
        if url.startswith(base):
            return url[len(base):]
    return url


def is_github_release_url(url: str) -> bool:
    return bool(GITHUB_RELEASE_RE.match(url or ""))


def _default_log(msg: str) -> None:
    print(msg, file=sys.stderr)


def _emit(log, msg: str) -> None:
    if log is not None:
        try:
            log(msg)
        except Exception:
            pass


def _fmt_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024.0 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024.0
    return f"{n:.1f}GB"


def _speed_str(n: float) -> str:
    return _fmt_bytes(n) + "/s"


# ------------------------------------------------------------------ 测速

def speed_test_mirrors(url: str, mirrors: list[str] | None = None, *,
                       timeout: float = DEFAULT_SPEED_TIMEOUT,
                       probe_bytes: int = PROBE_BYTES, log=None) -> list[dict]:
    """并发测速所有镜像，返回按「可用且最快」排序的列表。

    每个结果形如:
        {"mirror", "ok", "ms", "speed", "bytes", "status", "error"}
    单个镜像超时/连接失败只影响它自己，不中断其它镜像测速。
    """
    original = strip_mirror(str(url), mirrors)
    bases = [normalize_mirror(m) for m in (mirrors if mirrors is not None else mirror_urls())]

    def _probe(base: str) -> dict:
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(
                base + original,
                headers={"User-Agent": USER_AGENT,
                         "Range": f"bytes=0-{max(1, probe_bytes) - 1}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                data = resp.read(probe_bytes)
                final_url = resp.geturl()
            elapsed = max(time.monotonic() - t0, 1e-6)
            if status not in (200, 206) or not data:
                return {"mirror": base, "ok": False, "ms": int(elapsed * 1000),
                        "speed": 0.0, "bytes": len(data), "status": status,
                        "final_url": final_url,
                        "error": f"HTTP {status}，仅收到 {len(data)} 字节"}
            return {"mirror": base, "ok": True, "ms": int(elapsed * 1000),
                    "speed": len(data) / elapsed, "bytes": len(data),
                    "status": status, "final_url": final_url, "error": ""}
        except Exception as e:                       # noqa: BLE001 - 测速失败原因要原样记录
            elapsed = max(time.monotonic() - t0, 1e-6)
            return {"mirror": base, "ok": False, "ms": int(elapsed * 1000),
                    "speed": 0.0, "bytes": 0, "status": 0, "final_url": "",
                    "error": f"{type(e).__name__}: {e}"}

    results: list[dict] = []
    if not bases:
        return results
    with ThreadPoolExecutor(max_workers=len(bases)) as ex:
        futs = {ex.submit(_probe, b): b for b in bases}
        for fut in as_completed(futs):
            results.append(fut.result())
    results.sort(key=lambda r: (0 if r["ok"] else 1, -r["speed"], r["ms"]))
    for r in results:
        if r["ok"]:
            _emit(log, f"[测速] {r['mirror']} 可用 {r['ms']}ms "
                       f"{_speed_str(r['speed'])} ({r['bytes']}B)")
        else:
            _emit(log, f"[测速] {r['mirror']} 不可用：{r['error']}")
    return results


# ------------------------------------------------------------------ 下载实现

def _probe_file(entry_url: str, timeout: float) -> tuple[int | None, bool, str]:
    """探测文件大小、是否支持 Range、跟随重定向后的最终地址。"""
    req = urllib.request.Request(
        entry_url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        headers = resp.headers
        final_url = resp.geturl()
        total = None
        if status == 206:
            cr = headers.get("Content-Range", "")
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                total = int(m.group(1))
            try:
                resp.read(1)
            except Exception:
                pass
            return total, total is not None, final_url
        if status == 200:
            cl = headers.get("Content-Length", "")
            if cl.isdigit():
                total = int(cl)
            return total, False, final_url
        raise DownloadError(f"探测文件失败：HTTP {status}")


def _progress_state(total: int, progress_cb, log) -> dict:
    return {"total": total, "transferred": 0, "lock": threading.Lock(),
            "start": time.monotonic(), "last_report": 0.0,
            "last_bytes": 0, "progress_cb": progress_cb}


def _report_progress(state: dict, *, force: bool = False) -> None:
    cb = state.get("progress_cb")
    if cb is None:
        return
    now = time.monotonic()
    with state["lock"]:
        transferred = state["transferred"]
        total = state["total"]
        if not force and now - state["last_report"] < 0.25:
            return
        if not force and transferred == state["last_bytes"] and transferred != total:
            return
        delta = transferred - state["last_bytes"]
        state["last_report"] = now
        state["last_bytes"] = transferred
    elapsed = max(now - state["start"], 1e-6)
    percent = (transferred / total * 100.0) if total else 0.0
    try:
        cb({"total": total, "transferred": transferred, "delta": delta,
            "percent": percent, "bytesPerSecond": transferred / elapsed})
    except Exception as e:                       # 回调异常不能打断下载
        _emit(log, f"[!] 进度回调异常：{type(e).__name__}: {e}")


def _add_progress(state: dict, n: int) -> None:
    with state["lock"]:
        state["transferred"] += n
    _report_progress(state)


def _download_chunk(final_url: str, start: int, end: int, fh, write_lock,
                    timeout: float, retries: int, stop_event: threading.Event,
                    state: dict, log) -> None:
    """下载单个分块并写入临时文件对应偏移；失败按 retries 重试。"""
    expected = end - start + 1
    last_err = None
    for attempt in range(retries + 1):
        if stop_event.is_set():
            raise DownloadError("下载已中止")
        got = 0
        try:
            req = urllib.request.Request(
                final_url,
                headers={"User-Agent": USER_AGENT,
                         "Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 206:
                    raise DownloadError(f"分块请求返回 HTTP {status}（期望 206）")
                while got < expected:
                    if stop_event.is_set():
                        raise DownloadError("下载已中止")
                    data = resp.read(min(64 * 1024, expected - got))
                    if not data:
                        break
                    with write_lock:
                        fh.seek(start + got)
                        fh.write(data)
                    got += len(data)
                    _add_progress(state, len(data))
            if got != expected:
                raise DownloadError(f"分块 {start}-{end} 只收到 {got}/{expected} 字节")
            return
        except Exception as e:                   # noqa: BLE001 - 逐次重试
            last_err = e
            if stop_event.is_set() or attempt >= retries:
                break
            wait = min(0.5 * (2 ** attempt), 5.0)
            _emit(log, f"[重试] 分块 {start}-{end} 第 {attempt + 1} 次失败：{e}，{wait:.1f}s 后重试")
            time.sleep(wait)
    raise DownloadError(f"分块 {start}-{end} 下载失败：{last_err}")


def _download_single_stream(entry_url: str, tmp: Path, timeout: float, retries: int,
                            stop_event: threading.Event, state: dict, log) -> None:
    """服务器不支持 Range 时的单流兜底（仍然支持重试与进度）。"""
    last_err = None
    for attempt in range(retries + 1):
        if stop_event.is_set():
            raise DownloadError("下载已中止")
        try:
            with state["lock"]:
                state["transferred"] = 0
                state["start"] = time.monotonic()
                state["last_report"] = 0.0
                state["last_bytes"] = 0
            req = urllib.request.Request(entry_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as fh:
                cl = resp.headers.get("Content-Length", "")
                if cl.isdigit() and not state.get("total"):
                    state["total"] = int(cl)
                while True:
                    if stop_event.is_set():
                        raise DownloadError("下载已中止")
                    data = resp.read(64 * 1024)
                    if not data:
                        break
                    fh.write(data)
                    _add_progress(state, len(data))
            _report_progress(state, force=True)
            return
        except Exception as e:                   # noqa: BLE001
            last_err = e
            if stop_event.is_set() or attempt >= retries:
                break
            wait = min(0.5 * (2 ** attempt), 5.0)
            _emit(log, f"[重试] 单流下载第 {attempt + 1} 次失败：{e}，{wait:.1f}s 后重试")
            time.sleep(wait)
    raise DownloadError(f"单流下载失败：{last_err}")


def _download_from_mirror(original_url: str, base: str, dest: Path, *,
                          connections: int, timeout: float, retries: int,
                          progress_cb, log) -> None:
    """从指定镜像下载到 dest（分块 -> 临时文件原位合并 -> 原子替换）。"""
    entry_url = (base or "") + original_url
    connections = normalize_connections(connections)
    total, range_ok, final_url = _probe_file(entry_url, timeout)
    _emit(log, f"[下载] 镜像 {base or '(直连)'}：大小 "
               f"{_fmt_bytes(total) if total else '未知'}，"
               f"{'支持' if range_ok else '不支持'} Range，"
               f"连接数 {connections}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(
        f".{dest.name}.{os.getpid()}.{random.randrange(1 << 32):08x}.part")
    state = _progress_state(total or 0, progress_cb, log)
    stop_event = threading.Event()
    try:
        if range_ok and total and total > 0:
            chunk_size = max(CHUNK_MIN, min(
                CHUNK_MAX, (total + connections * 4 - 1) // (connections * 4)))
            chunk_size = min(chunk_size, total)
            chunks = [(s, min(total - 1, s + chunk_size - 1))
                      for s in range(0, total, chunk_size)]
            workers = min(connections, len(chunks))
            _emit(log, f"[下载] 分块 {len(chunks)} 个，分块大小 {_fmt_bytes(chunk_size)}，"
                       f"并发线程 {workers}")

            with open(tmp, "wb") as f:
                f.truncate(total)
            fh = open(tmp, "r+b")
            write_lock = threading.Lock()
            first_err: Exception | None = None
            try:
                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="zp-dl") as ex:
                    futs = [ex.submit(_download_chunk, final_url, s, e, fh, write_lock,
                                      timeout, retries, stop_event, state, log)
                            for s, e in chunks]
                    for fut in as_completed(futs):
                        try:
                            fut.result()
                        except Exception as e:   # noqa: BLE001
                            if first_err is None:
                                first_err = e
                                stop_event.set()
                            for other in futs:
                                other.cancel()
                            break
            finally:
                fh.close()
            if first_err is not None:
                raise first_err
            _report_progress(state, force=True)
            if tmp.stat().st_size != total:
                raise DownloadError(
                    f"合并后大小不符：{tmp.stat().st_size} != {total}")
        else:
            _emit(log, "[下载] 目标不支持分块，退回单流下载")
            _download_single_stream(entry_url, tmp, timeout, retries,
                                    stop_event, state, log)

        os.replace(tmp, dest)
        _emit(log, f"[下载] 完成：{dest} ({_fmt_bytes(dest.stat().st_size)})")
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def download_file(url: str, dest, *, mirrors: list[str] | None = None,
                  connections=DEFAULT_CONNECTIONS,
                  timeout: float = DEFAULT_REQUEST_TIMEOUT,
                  speed_timeout: float = DEFAULT_SPEED_TIMEOUT,
                  retries: int = DEFAULT_RETRIES,
                  progress=None, log=None) -> Path:
    """下载 GitHub 资源：测速全部镜像 -> 选最快 -> 多线程分块 -> 失败自动切换。

    参数:
        url: GitHub 原始地址（也接受已带镜像前缀的地址，会自动剥掉）
        dest: 输出文件路径
        mirrors: 自定义镜像列表；None 用内置 5 个镜像
        connections: 并发连接数，规范到 16~32
        timeout: 单请求超时（秒）
        speed_timeout: 单镜像测速超时（秒）
        retries: 分块/单流失败重试次数
        progress: 可选回调，参数为 dict(total, transferred, delta, percent, bytesPerSecond)
        log: 可选日志回调（接收一行文本）
    返回最终文件路径；全部镜像失败时抛出 DownloadError（带逐镜像原因）。
    """
    raw_url = str(url or "").strip()
    if not raw_url:
        raise DownloadError("下载地址为空")
    bases = [normalize_mirror(m) for m in (mirrors if mirrors is not None else mirror_urls())]
    original = strip_mirror(raw_url, bases)
    if not is_github_release_url(original) and mirrors is None:
        # 非 GitHub release 地址且未显式指定镜像：不套镜像，直接单流下载（仍保留超时与重试）
        bases = [""]
        original = raw_url
    dest = Path(dest)
    connections = normalize_connections(connections)
    if not bases:
        raise DownloadError("没有可用的 GitHub 镜像源")

    _emit(log, f"[下载] 目标 {original}")
    _emit(log, f"[下载] 开始测速 {len(bases)} 个镜像（单镜像超时 {speed_timeout:g}s）")
    ranked = speed_test_mirrors(original, bases, timeout=speed_timeout, log=log)
    usable = [r for r in ranked if r["ok"]]
    if not usable:
        detail = "\n".join(f"  - {r['mirror']}: {r['error']}" for r in ranked)
        raise DownloadError(f"所有 GitHub 镜像测速均失败：\n{detail}")
    _emit(log, f"[下载] 选择最快镜像：{usable[0]['mirror']}"
               f"（{usable[0]['ms']}ms，{_speed_str(usable[0]['speed'])}）")

    errors: list[str] = []
    for r in usable:
        try:
            _download_from_mirror(original, r["mirror"], dest,
                                  connections=connections, timeout=timeout,
                                  retries=retries, progress_cb=progress, log=log)
            return dest
        except Exception as e:                   # noqa: BLE001 - 切换下一个镜像
            errors.append(f"  - {r['mirror']}: {e}")
            _emit(log, f"[!] 镜像 {r['mirror']} 下载失败：{e}，尝试下一个镜像")
    raise DownloadError("所有 GitHub 镜像下载均失败：\n" + "\n".join(errors))


# ------------------------------------------------------------------ 命令行入口

def _make_cli_logger(log_file: str | None, quiet: bool):
    lock = threading.Lock()

    def _log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        if not quiet:
            try:
                print(msg, flush=True)
            except Exception:
                pass
        if log_file:
            try:
                with lock, open(log_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    return _log


def main(argv: list[str] | None = None) -> int:
    safe_stdio()
    ap = argparse.ArgumentParser(
        description="GitHub 资源下载器：内置 5 个镜像测速选优 + 多线程分块下载（16~32 连接）")
    ap.add_argument("url", nargs="?", help="GitHub 原始下载地址（releases/download 或 latest/download）")
    ap.add_argument("-o", "--output", default=None, help="输出文件路径（默认取 URL 最后一段）")
    ap.add_argument("--connections", default=None,
                    help=f"并发连接数 {MIN_CONNECTIONS}~{MAX_CONNECTIONS}（默认 {DEFAULT_CONNECTIONS}）")
    ap.add_argument("--mirror", action="append", default=None,
                    help="自定义镜像前缀（可多次指定；不指定则用内置 5 个镜像）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_REQUEST_TIMEOUT,
                    help=f"单请求超时秒数（默认 {DEFAULT_REQUEST_TIMEOUT:g}）")
    ap.add_argument("--speed-timeout", type=float, default=DEFAULT_SPEED_TIMEOUT,
                    help=f"单镜像测速超时秒数（默认 {DEFAULT_SPEED_TIMEOUT:g}）")
    ap.add_argument("--retries", type=int, default=DEFAULT_RETRIES,
                    help=f"失败重试次数（默认 {DEFAULT_RETRIES}）")
    ap.add_argument("--list-mirrors", action="store_true", help="列出内置镜像配置")
    ap.add_argument("--speed-test", action="store_true", help="只测速并打印结果，不下载")
    ap.add_argument("--log-file", default=None, help="把日志追加写入指定文件")
    ap.add_argument("-q", "--quiet", action="store_true", help="不向终端打印过程日志")
    args = ap.parse_args(argv)

    if args.list_mirrors:
        print(f"内置 GitHub 镜像源（{len(GITHUB_MIRRORS)} 个）：")
        for i, m in enumerate(GITHUB_MIRRORS, 1):
            print(f"  {i}. {m['name']:<14} {m['url']}")
        print(f"连接数范围：{MIN_CONNECTIONS}~{MAX_CONNECTIONS}，默认 {DEFAULT_CONNECTIONS}")
        return 0
    if not args.url:
        ap.error("需要提供 GitHub 下载地址（或用 --list-mirrors）")

    log = _make_cli_logger(args.log_file, args.quiet)
    conn = normalize_connections(args.connections)
    if args.connections is not None:
        raw = str(args.connections).strip()
        try:
            raw_n = int(raw)
        except ValueError:
            raw_n = conn
        if raw_n != conn:
            log(f"[!] 连接数 {raw} 超出范围 {MIN_CONNECTIONS}~{MAX_CONNECTIONS}，已调整为 {conn}")

    if args.speed_test:
        results = speed_test_mirrors(args.url, args.mirror, timeout=args.speed_timeout, log=log)
        usable = [r for r in results if r["ok"]]
        if not usable:
            print(f"{bad_mark()} 所有镜像测速均失败")
            return 1
        print(f"{ok_mark()} 最快镜像：{usable[0]['mirror']} "
              f"（{usable[0]['ms']}ms，{_speed_str(usable[0]['speed'])}）")
        return 0

    dest = args.output
    if not dest:
        name = os.path.basename(urllib.request.urlparse(args.url).path) or "download.bin"
        dest = name
    last_pct = [-1]

    def on_progress(info: dict) -> None:
        pct = int(info.get("percent") or 0)
        if pct != last_pct[0] and pct // 5 != last_pct[0] // 5:
            last_pct[0] = pct
            log(f"[进度] {pct}% {_fmt_bytes(info['transferred'])}/"
                f"{_fmt_bytes(info['total'])} {_speed_str(info['bytesPerSecond'])}")

    try:
        out = download_file(args.url, dest, mirrors=args.mirror, connections=conn,
                            timeout=args.timeout, speed_timeout=args.speed_timeout,
                            retries=args.retries, progress=on_progress, log=log)
        print(f"{ok_mark()} 下载完成：{out} ({_fmt_bytes(out.stat().st_size)})")
        return 0
    except DownloadError as e:
        print(f"{bad_mark()} {e}", file=sys.stderr)
        return 1
    except Exception as e:                       # noqa: BLE001
        print(f"{bad_mark()} 下载异常：{type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
