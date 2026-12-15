#!/usr/bin/env python3
"""
ZCodium / ZCode 客户端补丁工具（ZCodium-toolkit fork）
=====================================================

对本地客户端安装打补丁（均自动探测安装位置、独立备份、幂等、可还原）：

一、用量页去截断（app.asar，--usage-chart）
  「设置 → 用量」趋势图只画 Top6、饼图只画 Top5+其他模型。同长度字节级原地覆盖。

二、模型弹窗加宽（app.asar，--model-width）
  模型选择浮窗 192px → 320px，长模型名不再被截断。

三、TPS 统计栏（app.asar，--tps-footer）
  输入框下方常驻统计条：本轮指标（首 token / tok/s）+ 会话累计。重打包级。

四、思考强度吸附滑条（app.asar，--thought-slider）
  工具栏「思考 · 档名」入口，拖拽即换档，经 React fiber 走原生链路。重打包级。

五、模型拉取按钮（app.asar，--model-puller）
  设置页一键拉取供应商 /models 列表并批量写入。重打包级。

六、增强提示词（app.asar，--enhance-prompt）
  输入框旁一键润色草稿；右键可选润色所用模型。重打包级。

七、品牌名替换（app.asar，--display-name --name <名字>）
  把界面显示名的兜底字面量换成自定义名字；不传 --name 时强制写回 ZCodium。

八、更新下载镜像（app.asar，--update-mirror）
  客户端自带的更新链路（electron-updater + generic provider）继续复用，只把 feed 基址
  从 GitHub 原始地址换成镜像前缀，于是检测、差分/全量下载、安装全部走镜像；
  另加一层失败提示，说明可以重试或手动升级。重打包级。

注：本 fork 已移除「思考档位内核补丁（≤3.11）」「3.14+ 档位配置（--reasoning-config）」
与「窗口 ID 缺陷修复（--window-id-fix）」三个模块——目标客户端为 ZCodium（optionSpecs
原生档位机制，且窗口缺陷上游已修），这三项在此发行版上或不需要或已无目标。

用法：
  python zcode_patcher.py --all --check         # 【推荐第一步】一条命令体检全部功能，只读不改
  python zcode_patcher.py --all                 # 一次打上全部补丁（先完全退出客户端）
  python zcode_patcher.py --all --revert        # 一次还原全部补丁
  python zcode_patcher.py --usage-chart         # 单项打补丁（同样支持 --check/--revert）
  python zcode_patcher.py --display-name --name <名字>
  python zcode_patcher.py <安装根目录>          # 例：python zcode_patcher.py "D:/Apps/ZCodium"

通用开关：
  --all       对所有功能生效
  --dry-run   只报告将要做的改动，不写盘
  --force     跳过备份指纹校验（慎用）
  --verbose   打印安装探测细节

注意：
  * 客户端升级会覆盖 app.asar，升级后需重新执行对应补丁（看护会自动重打）。
  * 打完补丁完全退出并重启客户端后生效；打补丁前请先完全退出（脚本会预检）。
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path, PureWindowsPath

try:                                   # 控制台编码/窗口安全网（见 _console.py 的说明）
    from _console import bad_mark, no_window_kwargs, ok_mark, safe_stdio
except ImportError:                    # 被别处 import 时脚本目录可能不在 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _console import bad_mark, no_window_kwargs, ok_mark, safe_stdio

try:                                   # GitHub 下载镜像统一配置的唯一来源
    import github_download as _ghdl
except ImportError:                    # 理论上同目录必然存在；缺失时退回内置常量
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import github_download as _ghdl

# ---------------------------------------------------------------- 客户端身份
# 本工具同时支持两个 Electron 客户端发行版：
#   ZCode  —— 上游原版，进程 ZCode.exe / 数据目录 ~/.zcode
#   ZCodium—— 定制发行版，进程 ZCodium.exe / 数据目录 ~/.zcodium
# 两者的 resources 布局、asar 结构、注入锚点完全一致，差异只在「进程名 + 数据目录名」。
# 早期实现把 ZCode 写死在各处（"zcode" in name 对 "zcodium" 恰好不成立），于是在
# ZCodium 上三个探测器全部命中 0 个候选目录，表现为「插件装了但什么也没发生」。
#
# 统一约定：所有身份相关判定都走下面这层，不要在别处再写死 ".zcode" / "ZCode.exe"。
DATA_DIR_NAMES = (".zcode", ".zcodium")
PROCESS_NAMES = ("ZCode.exe", "ZCodium.exe")


def data_dir_names() -> tuple[str, ...]:
    """客户端数据目录名候选（按优先级）。"""
    return DATA_DIR_NAMES


def process_names() -> tuple[str, ...]:
    """客户端进程名候选（Windows tasklist 里出现的名字）。"""
    return PROCESS_NAMES


def _is_client_name(name: str) -> bool:
    """目录名/进程名/注册表显示名是否属于本工具支持的客户端（大小写不敏感）。

    只做「归一化后精确相等」，不做子串包含：`zcode-toolkit`、`zcode-data-backup`
    这类同前缀目录不能被当成客户端安装目录（否则探测会命中无关路径）。
    """
    def _key(s: str) -> str:
        return _norm(s).lstrip(".")
    n = _key(name)
    if n.endswith(".exe"):
        n = n[:-4]
    return n in {_key(x) for x in DATA_DIR_NAMES} | {_key(Path(p).stem) for p in PROCESS_NAMES}


# 全部补丁的命令行参数名：--all 会一次性把它们打开（新增补丁时只需加进这里）
ALL_PATCH_FLAGS = (
    "usage_chart",
    "model_width",
    "tps_footer",
    "thought_slider",
    "model_puller",
    "enhance_prompt",
    "display_name",       # 品牌兜底名替换（ZCodium → 自定义）
    "update_mirror",      # 更新下载走镜像（gh-proxy）
)


# ---------------------------------------------------------------- 品牌名替换
# 来自 ZCodium_username 项目（MIT，同一作者），移植进本框架后共用 asar 探测、
# 重打包、备份指纹、sidecar 与还原链路。
#
# 目标：渲染层里「显示名兜底」的字符串字面量，典型形态
#   e?.displayName?.trim() || e?.username?.trim() || `ZCodium`
# 把最后的 `ZCodium` 换成用户指定的名字。写成写死的偏移必然随版本失效，
# 因此按**表达式上下文**定位，并准备多级兜底（压缩器可能重排或拆分表达式）。
DEFAULT_DISPLAY_NAME = "Bludoge"
#: 无参时的目标名。**不是**「asar 里的原值」——原值由发行版决定
#: （ZCodium 1.0.2 实测是 Bludoge），用户无参执行的期望是看到 ZCodium。
DEFAULT_DISPLAY_TARGET = "ZCodium"
DEFAULT_BRANDS = ("ZCodium", "ZCode", "ZCode Desktop")
SCRIPT_EXTS = {".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".html", ".htm"}

# 主特征：displayName 兜底到 username，再兜底到字面量。
RE_NAME_PRIMARY = re.compile(
    rb"displayName\s*(?:\?\.\s*trim\s*\(\s*\))?\s*(?:\|\||\?\?)\s*"
    rb"[^;{}\r\n`\"']{0,240}?"
    rb"username\s*(?:\?\.\s*trim\s*\(\s*\))?\s*(?:\|\||\?\?)\s*"
    rb"([`\"'])([^`\"'\\\r\n]{1,200})\1"
)
# 反向顺序：压缩器可能把 username 放前面。
RE_NAME_PRIMARY_REV = re.compile(
    rb"username\s*(?:\?\.\s*trim\s*\(\s*\))?\s*(?:\|\||\?\?)\s*"
    rb"[^;{}\r\n`\"']{0,240}?"
    rb"displayName\s*(?:\?\.\s*trim\s*\(\s*\))?\s*(?:\|\||\?\?)\s*"
    rb"([`\"'])([^`\"'\\\r\n]{1,200})\1"
)
# 头像首字母兜底（`Z`)[0]?.toUpperCase()）——是首字母不是显示名，必须排除。
RE_NAME_INITIAL_TAIL = re.compile(rb"\s*[`\"']?\s*\)\s*\[\s*0\s*\]")


def _expand_all(args) -> None:
    """把 --all 展开成逐个补丁参数（原地修改 args）。

    单独抽成函数是为了可测，并让「--all 到底覆盖了哪些补丁」有唯一事实来源
    （ALL_PATCH_FLAGS）：新加补丁时只改常量，不会再出现「--all 漏了新功能」。
    """
    for name in ALL_PATCH_FLAGS:
        setattr(args, name, True)

# --verbose：打印安装探测与备份校验的细节（定位不到安装、备份指纹异常时用）
VERBOSE = False

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def asar_version(asar: Path) -> str | None:
    """从 asar 内 package.json 读客户端版本（读不到返回 None）。"""
    try:
        raw, header, data_start = _asar_header_raw(asar)
        ent = _asar_find_entry(header, "package.json")
        if not ent:
            return None
        m = re.search(rb'"version"\s*:\s*"([^"]+)"', _asar_entry_bytes(raw, data_start, ent))
        return m.group(1).decode("utf-8", "replace") if m else None
    except Exception:
        return None


# ---------------------------------------------------------------- 备份指纹
# 备份必须带指纹：ZCode 升级会覆盖 zcode.cjs / app.asar，而 .bak 会留在原地。
# 没有指纹时，「打补丁」会复用旧版本的备份、「还原」会把旧版本文件盖回新客户端
# （A 版内核 + B 版 app.asar 混搭 → 客户端起不来）。指纹失配时一律归档旧备份并重建。

def _backup_meta(backup: Path) -> Path:
    return backup.with_name(backup.name + ".meta.json")


def _load_backup_meta(backup: Path) -> dict | None:
    meta = _backup_meta(backup)
    if not meta.is_file():
        return None
    try:
        return json.loads(meta.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_backup_meta(backup: Path, original: bytes, patched: bytes | None,
                       version: str | None, source: str) -> None:
    meta = {
        "tool": "zcode-patcher",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": source,                      # 被备份的文件路径
        "zcode_version": version,              # 备份时的客户端版本（尽力而为）
        "sha256": _sha256(original),           # 原始（未打补丁）内容哈希
        "size": len(original),
        "patched_sha256": _sha256(patched) if patched is not None else None,
    }
    try:
        _backup_meta(backup).write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    except OSError:
        pass


def _archive_backup(backup: Path) -> Path | None:
    """把不再可信的旧备份改名留档，返回归档后的路径。

    同一份备份在多次升级里会反复归档成 `.stale-*`，每个都是上百 MB 的整包副本。
    这里在归档新的之前先清掉同一备份的旧 `.stale-*` 归档（连同 `.meta.json`），
    只保留最新一份作废留档，避免安装目录越堆越大。
    """
    for old in backup.parent.glob(f"{backup.name}.stale-*"):
        try:
            if old.is_file():
                old.unlink()
        except OSError:
            pass
        meta_old = old.with_name(old.name + ".meta.json")
        try:
            if meta_old.is_file():
                meta_old.unlink()
        except OSError:
            pass
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup.with_name(f"{backup.name}.stale-{stamp}")
    n = 1
    while target.exists():
        target = backup.with_name(f"{backup.name}.stale-{stamp}-{n}")
        n += 1
    try:
        backup.replace(target)
        if _backup_meta(backup).is_file():
            _backup_meta(backup).replace(_backup_meta(target))
        return target
    except OSError:
        return None


def _ensure_backup(backup: Path, current: Path, version: str | None, *,
                   patched: bytes | None = None, dry_run: bool = False) -> bytes | None:
    """确保 backup 是 current 的「同一版本」原始副本。
    返回当前文件内容（调用方复用），失败返回 None。
    指纹失配（例如客户端升级过）→ 归档旧备份并重建，而不是沿用。"""
    try:
        data = current.read_bytes()
    except OSError as e:
        print(f"    [!] 无法读取 {current}：{e}")
        return None
    if not backup.is_file():
        if dry_run:
            print(f"    [~] 将新建备份 {backup.name}")
            return data
        try:
            backup.write_bytes(data)
            _write_backup_meta(backup, data, patched, version, str(current))
        except OSError as e:
            print(f"    [!] 备份失败：{e}")
            return None
        print(f"    [+] 已建立备份 {backup.name}（{len(data):,} 字节，含指纹）")
        return data

    meta = _load_backup_meta(backup)
    cur_sha = _sha256(data)
    if meta is None:
        arch = None if dry_run else _archive_backup(backup)
        print(f"    [!] 旧备份 {backup.name} 无指纹（早期版本生成），无法确认与当前版本一致"
              + (f"，已归档为 {arch.name}" if arch else "（dry-run：将归档）"))
        if dry_run:
            return data
        try:
            backup.write_bytes(data)
            _write_backup_meta(backup, data, patched, version, str(current))
            print(f"    [+] 已按当前版本重建备份（{len(data):,} 字节）")
        except OSError as e:
            print(f"    [!] 备份失败：{e}")
            return None
        return data

    if cur_sha == meta.get("sha256"):
        return data                                  # 已是原始件：备份与当前一致
    if cur_sha == meta.get("patched_sha256"):
        return data                                  # 已是打过补丁的那份：备份有效
    arch = None if dry_run else _archive_backup(backup)
    print(f"    [!] 备份与当前文件不符（版本已变化，如客户端升级过）"
          + (f"，旧备份已归档为 {arch.name}" if arch else "（dry-run：将归档）"))
    if dry_run:
        return data
    try:
        backup.write_bytes(data)
        _write_backup_meta(backup, data, patched, version, str(current))
        print(f"    [+] 已按当前版本重建备份（{len(data):,} 字节）")
    except OSError as e:
        print(f"    [!] 备份失败：{e}")
        return None
    return data


def _asar_header_index(asar: Path):
    """解析 asar 头，返回 [(文件路径, 绝对偏移, 尺寸), ...]。"""
    with open(asar, "rb") as f:
        head = f.read(16)
        header_size = struct.unpack("<I", head[4:8])[0]
        json_len = struct.unpack("<I", head[12:16])[0]
        f.seek(16)
        header = json.loads(f.read(json_len).decode("utf-8"))

    def walk(node, path):
        for name, ent in (node.get("files") or {}).items():
            p = f"{path}/{name}" if path else name
            if "files" in ent:
                yield from walk(ent, p)
            else:
                yield p, ent

    data_start = 8 + header_size
    return [(p, data_start + int(e["offset"]), e["size"])
            for p, e in walk(header, "") if not e.get("unpacked")]


def _asar_find_entry(header: dict, entry_path: str) -> dict | None:
    node = header
    for part in entry_path.split("/"):
        files = node.get("files") or {}
        if part not in files:
            return None
        node = files[part]
    return node


def _load_sidecar(side: Path, asar_size: int | None = None) -> list[dict]:
    """读取补丁记录；兼容旧的单条格式。带 asar_size 指纹校验：
    ZCode 升级会整个覆盖 app.asar，旧记录的 offset 不再可信，失配即作废。"""
    if not side.is_file():
        return []
    data = json.loads(side.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "patches" in data:
        data = data["patches"]
    elif isinstance(data, dict):
        data = [data]
    if asar_size is not None:
        data = [r for r in data if r.get("asar_size") == asar_size]
    return data


# ---------------------------------------------------------------- 安装位置探测

def _norm(s: str) -> str:
    return s.lower().replace(" ", "").replace("-", "")


def _from_running_processes(found: list[Path]) -> None:
    """1) 正在运行的 ZCode 进程路径（最准：用户实际在用哪个）"""
    if os.name != "nt":
        return
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process | Where-Object {$_.Path} | "
             "Select-Object -ExpandProperty Path -Unique"],
            capture_output=True, timeout=15, errors="replace",
            **no_window_kwargs(),
        ).stdout or ""
    except Exception:
        return
    # 注意：传了 errors="replace" 时 subprocess 会直接解码成 **str**（不是 bytes），
    # 所以这里不能再 `.decode()` —— 那会抛 AttributeError 并被上面吞掉，
    # 表现为「探测器命中 0 个」这种极难定位的静默失败。两种类型都接住。
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    for line in out.splitlines():
        line = line.strip()
        # ZCode.exe / ZCodium.exe / ZCode Skin Manager 等都指向安装根目录。
        # 存 PureWindowsPath 而非 Path：单测把 os.name 伪造成 "nt"（zp.os 即全局 os
        # 模块单例），此时 Path() 在 macOS/Linux 上会尝试构造 WindowsPath 并抛
        # NotImplementedError；discover() 消费时统一 Path(root) 转回具体路径
        # （真实 Windows 运行时才转换，PureWindowsPath 属性与 WindowsPath 一致）。
        exe = _norm(PureWindowsPath(line).name)
        if line.lower().endswith(".exe") and any(_norm(p) == exe for p in PROCESS_NAMES):
            found.append(PureWindowsPath(line).parent)


def _from_registry(found: list[Path]) -> None:
    """2) 注册表卸载信息里的 InstallLocation / DisplayIcon"""
    if os.name != "nt":
        return
    try:
        import winreg
    except ImportError:
        return
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
            try:
                base = winreg.OpenKey(hive, sub)
            except OSError:
                continue
            with base:
                for i in range(winreg.QueryInfoKey(base)[0]):
                    try:
                        with winreg.OpenKey(base, winreg.EnumKey(base, i)) as k:
                            try:
                                name = winreg.QueryValueEx(k, "DisplayName")[0]
                            except OSError:
                                continue
                            # 注册表里 ZCode / ZCodium 的 DisplayName 都含 "zcode"，
                            # 但 ZCodium 的名字是 "ZCodium"，用 _is_client_name 统一判定
                            if not _is_client_name(str(name)):
                                continue
                            for val in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    v = str(winreg.QueryValueEx(k, val)[0])
                                except OSError:
                                    continue
                                p = Path(v.strip('"').split(",")[0].strip())
                                found.append(p if p.is_dir() else p.parent)
                                break
                    except OSError:
                        continue


def _from_cached_install(found: list[Path]) -> None:
    """0) 上次成功探测到的安装根目录（缓存）。

    ★ 为什么必须有：客户端**退出后**，运行时进程探测（_from_running_processes）失效；
    ZCodium 这类发行版又不写卸载注册表、且常装在 Program Files 之外（如 D:\\Apps\\ZCodium），
    常规目录扫描也命中不了。于是看护在「等到退出 → 调 zcode_patcher」这一刻会报
    「未找到 app.asar」，接着找不到主程序、不重启客户端 —— 这正是
    「看护没有如预期重新拉起 ZCodium」的根因。
    缓存写在数据目录（~/.zcode 或 ~/.zcodium）下，与客户端生命周期无关。
    """
    for p in _install_cache_paths():
        try:
            root = Path(p.read_text(encoding="utf-8").strip())
        except Exception:
            continue
        if root.is_dir():
            found.append(root)


def _install_cache_paths() -> list[Path]:
    """安装路径缓存的可能位置（按「该发行版是否真的在用」排序）。

    判据是该数据目录下有没有 v2/ 或 cli/：ZCodium 用户不一定有 ~/.zcode，
    反过来也一样。读取时两个位置都试，写入时优先落到真实在用的那个。
    """
    home = Path.home()
    paths = [home / name / "zcode_install_path.txt" for name in data_dir_names()]

    def _in_use(p: Path) -> int:
        d = p.parent
        return 0 if ((d / "v2").is_dir() or (d / "cli").is_dir()) else 1

    return sorted(paths, key=_in_use)


def _remember_install(cjs: Path) -> None:
    """把探测成功的安装根目录写进缓存，供客户端退出后使用。失败静默——缓存只是加速。"""
    root = cjs.parent.parent.parent          # <root>/resources/glm/zcode.cjs -> <root>
    for p in _install_cache_paths():
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(root), encoding="utf-8")
            return
        except Exception:
            continue


def _from_common_dirs(found: list[Path]) -> None:
    """3) 常规安装目录：Windows Program Files 系 / macOS /Applications / Linux /opt、/usr/share"""
    bases = [os.environ.get("ProgramFiles"),
             os.environ.get("ProgramFiles(x86)"),
             os.environ.get("ProgramW6432"),
             "/Applications",
             os.path.expanduser("~/Applications"),
             "/opt",
             "/usr/share"]
    # 只在确实有 LOCALAPPDATA 时加 %LOCALAPPDATA%\Programs：
    # 否则 os.path.join("", "Programs") 会拼出相对路径，可能误命中当前工作目录下的同名文件夹
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        bases.insert(3, os.path.join(local_appdata, "Programs"))
    for base in bases:
        if not base or not Path(base).is_dir():
            continue
        try:
            for entry in os.scandir(base):
                if not entry.is_dir() or not _is_client_name(entry.name):
                    continue
                if entry.name.endswith(".app"):
                    found.append(Path(entry.path) / "Contents")   # macOS .app 包，资源在 Contents 下
                else:
                    found.append(Path(entry.path))
        except OSError:
            continue


def _from_custom_dirs(found: list[Path]) -> None:
    """4) 常见「自定义安装根」的浅层扫描（非 Program Files 的盘符目录）。

    ZCodium 实测装在 D:\\Apps\\ZCodium：既没有卸载注册表项，也不在任何标准
    Program Files 目录下，只有这一层浅扫能命中。只扫一层、只认精确的客户端目录名，
    不会递归全盘（那会把启动拖到几十秒）。
    """
    if os.name != "nt":
        return
    bases: list[str] = []
    for letter in "CDEFGH":
        bases += [f"{letter}:\\Apps", f"{letter}:\\Program Files", f"{letter}:\\Tools"]
    for base in bases:
        try:
            if not Path(base).is_dir():
                continue
            for entry in os.scandir(base):
                if entry.is_dir() and _is_client_name(entry.name):
                    found.append(Path(entry.path))
        except OSError:
            continue


def discover() -> list[Path]:
    """返回所有探测到的 zcode.cjs（去重、保序）

    探测顺序：缓存 → 运行中进程 → 注册表 → 标准目录 → 自定义目录浅扫。
    缓存排第一是因为客户端**退出后**只有它稳定可用（见 _from_cached_install）。
    """
    roots: list[Path] = []
    probes = (_from_cached_install, _from_running_processes, _from_registry,
              _from_common_dirs, _from_custom_dirs)
    for probe in probes:
        before = len(roots)
        try:
            probe(roots)
        except Exception as e:
            if VERBOSE:
                print(f"[·] 探测器 {probe.__name__} 异常：{type(e).__name__}: {e}")
        if VERBOSE:
            print(f"[·] 探测器 {probe.__name__} 命中 {len(roots) - before} 个候选目录")
    seen, result = set(), []
    for root in map(Path, roots):     # 探针可能存 PureWindowsPath（见 _from_running_processes）
        cjs = root / "resources" / "glm" / "zcode.cjs"
        try:
            key = cjs.resolve()
        except OSError:
            key = cjs
        if VERBOSE:
            print(f"[·] 检查 {cjs} → {'存在' if cjs.is_file() else '不存在'}")
        if cjs.is_file() and key not in seen:
            seen.add(key)
            result.append(cjs)
    if result:
        _remember_install(result[0])      # 供「客户端已退出」的看护场景复用
    return result


def resolve_target(arg: str | None) -> list[Path]:
    if not arg:
        return discover()
    p = Path(arg)
    # 显式路径兼容多种形态：安装根目录 / macOS 的 .app 包 / zcode.cjs 文件本身
    roots = [p, p / "Contents"] if p.name.lower().endswith(".app") else [p]
    for root in roots:
        cjs = root / "resources" / "glm" / "zcode.cjs"
        if cjs.is_file():
            return [cjs]
    raise SystemExit(f"[!] 指定路径下找不到 zcode.cjs：{arg}")



USAGE_PATCHES = [
    {
        "key": "AppUsageDailyModelTrendChart",
        "pattern": b"n.models.slice(0,6)",
        "replacement": b"n.models",
        "regex": rb"([a-zA-Z_$][a-zA-Z0-9_$]*)\.models\.slice\(0,\s*6\)",
        "regex_replacement": lambda m: m.group(1) + b".models",
        "desc": "每日趋势图：去掉 Top6 截断，全部模型出线",
    },
    {
        "key": "AppUsageModelUsagePieChart",
        "pattern": b"i=n.length>Q,a=i?Q-1:Q",
        "replacement": b"i=!1,a=1/0",
        "regex": rb"([a-zA-Z_$][a-zA-Z0-9_$]*)=([a-zA-Z_$][a-zA-Z0-9_$]*)\.length>([a-zA-Z_$][a-zA-Z0-9_$]*),([a-zA-Z_$][a-zA-Z0-9_$]*)=\1\?\3-1:\3",
        "regex_replacement": lambda m: m.group(1) + b"=!1," + m.group(4) + b"=1/0",
        "desc": "模型用量饼图：去掉 Top5+其他模型 合并，全部模型出块",
    },
]

WIDTH_PATCHES = [
    {
        "key": None,
        "pattern": b"j??`w-48`",
        "replacement": b"j??`w-80`",
        "desc": "渠道子菜单（选完供应商后的模型列表）宽度 192px → 320px",
        # 3.14 起上游把该分支改为按内容自适应宽度（w-max min-w-48 …），长模型名不再截断，
        # 旧锚点自然消失——这是「上游已修复」而不是结构异常，不该报错吓用户。
        "upstream_fixed": b"w-max min-w-48 max-w-[calc(100vw-2rem)]",
        "optional": True,
    },
    {
        "key": None,
        "pattern": b":`w-48 max-h-72 overflow-y-auto`",
        "replacement": b":`w-80 max-h-72 overflow-y-auto`",
        "desc": "模型弹窗（无子菜单的扁平列表）宽度 192px → 320px",
        "optional": False,
    },
]

def process_usage_chart(asar: Path, check_only: bool, revert: bool, *,
                        dry_run: bool = False) -> bool:
    """用量页去截断。返回 True=成功/无需改动，False=失败。"""
    side = asar.with_name(asar.name + ".chart-patch.json")
    try:
        asar_size = asar.stat().st_size
        entries = _asar_header_index(asar)
    except OSError as e:
        print(f"[!] 无法读取 {asar}：{e}")
        return False

    specs = []
    for item in USAGE_PATCHES:
        match = [(p, o, s) for p, o, s in entries if item["key"] in p]
        if len(match) != 1:
            print(f"[!] {asar}\n    {item['key']} 命中 {len(match)} 个文件（期望 1），该项跳过")
            continue
        specs.append((item, match[0]))

    try:
        if revert:
            saved = _load_sidecar(side, asar_size)
            if not saved:
                print(f"[.] {asar}\n    没有当前版本的 sidecar 备份，跳过")
                return True
            if dry_run:
                print(f"[~] {asar}\n    将还原 {len(saved)} 处原始字节")
                return True
            with open(asar, "r+b") as f:
                for rec in saved:
                    f.seek(rec["offset"])
                    f.write(base64.b64decode(rec["original_b64"]))
            for rec in saved:
                _asar_sync_integrity(asar, rec["path"], base64.b64decode(rec["original_b64"]))
            side.unlink()
            print(f"[+] {asar}\n    已还原 {len(saved)} 处原始字节")
            return True

        print(f"[*] {asar}")
        saved = _load_sidecar(side, asar_size)
        changed = False
        for item, (path, off, size) in specs:
            fname = path.split("/")[-1]
            with open(asar, "r+b") as f:
                f.seek(off)
                raw = f.read(size)
            pat = item["pattern"]
            rep = item["replacement"]
            if pat not in raw and "regex" in item:
                m = re.search(item["regex"], raw)
                if m:
                    pat = m.group(0)
                    rep = item["regex_replacement"](m)
            if pat not in raw:
                print(f"    [=] {fname} | 已打（{item['desc']}）")
                if not check_only:
                    _asar_sync_integrity(asar, path, raw, dry_run=dry_run)
                continue
            cnt = raw.count(pat)
            if cnt != 1:
                print(f"    [!] {fname} | 截断表达式出现 {cnt} 次（期望 1），拒绝盲改")
                continue
            if check_only:
                print(f"    [ ] {fname} | 未打（{item['desc']}）")
                continue
            new = raw.replace(pat, rep, 1)
            padded = new + b" " * (len(raw) - len(new))   # 同长度原地覆盖，asar 头零改动
            if dry_run:
                print(f"    [~] {fname} | 将替换 {pat.decode()}（{item['desc']}）")
                changed = True
                continue
            if not any(r.get("offset") == off for r in saved):
                saved.append({
                    "path": path,
                    "offset": off,
                    "size": size,
                    "asar_size": asar_size,
                    "original_b64": base64.b64encode(raw).decode(),
                })
            with open(asar, "r+b") as f:
                f.seek(off)
                f.write(padded)
                f.seek(off)
                back = f.read(size)
            ok = item["pattern"] not in back and len(back) == size
            if ok:
                _asar_sync_integrity(asar, path, padded)
            print(f"    [{'+' if ok else '!'}] {fname} | {'写入成功（' + item['desc'] + '）' if ok else '写入失败'}")
            changed = True
        if changed and not check_only and not dry_run:
            side.write_text(json.dumps({"patches": saved}, ensure_ascii=False), encoding="utf-8")
            print(f"    原始字节备份: {side.name}")
        return True
    except OSError as e:
        print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n"
              f"    请完全退出 ZCode 后重试（Program Files 下需管理员终端）")
        return False


# ------------------------------------------------- 模型弹窗加宽（asar 内同长度原地改字节）

def process_model_width(asar: Path, check_only: bool, revert: bool, *,
                        dry_run: bool = False) -> bool:
    """模型选择弹窗加宽：把 Tailwind 宽度类 w-48(192px) 换成 w-80(320px)。
    与图表补丁同为「同长度字节级原地覆盖」（w-48/w-80 字面量等长），零重打包。
    文件按内容特征定位（不依赖 assets 文件名哈希），跨版本稳定。
    返回 True=成功/无需改动，False=失败。"""
    side = asar.with_name(asar.name + ".width-patch.json")
    try:
        asar_size = asar.stat().st_size
    except OSError as e:
        print(f"[!] 无法读取 {asar}：{e}")
        return False

    try:
        if revert:
            saved = _load_sidecar(side, asar_size)
            if not saved:
                print(f"[.] {asar}\n    没有当前版本的 sidecar 备份，跳过")
                return True
            if dry_run:
                print(f"[~] {asar}\n    将还原 {len(saved)} 处原始宽度字节")
                return True
            with open(asar, "r+b") as f:
                for rec in saved:
                    f.seek(rec["offset"])
                    f.write(base64.b64decode(rec["original_b64"]))
            for rec in saved:
                _asar_sync_integrity(asar, rec["path"], base64.b64decode(rec["original_b64"]))
            side.unlink()
            print(f"[+] {asar}\n    已还原 {len(saved)} 处原始宽度字节")
            return True

        entries = _asar_header_index(asar)
        print(f"[*] {asar}")
        saved = _load_sidecar(side, asar_size)
        changed = False

        for item in WIDTH_PATCHES:
            if item["key"] is not None:
                cands = [(p, o, s) for p, o, s in entries if item["key"] in p]
            else:
                cands = [(p, o, s) for p, o, s in entries
                         if p.startswith("out/renderer/") and p.endswith(".js")
                         and s and 1000 < s < 80_000_000]

            def _scan(needle: bytes):
                got = []
                for p, o, s in cands:
                    with open(asar, "rb") as f:
                        f.seek(o)
                        raw = f.read(s)
                    cnt = raw.count(needle)
                    if cnt:
                        got.append((p, o, s, raw, cnt))
                return got

            hits = _scan(item["pattern"])
            if not hits:
                # 未命中可能是「已打」（锚点已被替换掉）——用替换后形态确认
                done = _scan(item["replacement"])
                if len(done) == 1 and done[0][4] == 1:
                    print(f"    [=] {done[0][0].split('/')[-1]} | 已打（{item['desc']}）")
                    if not check_only:
                        _asar_sync_integrity(asar, done[0][0], done[0][3], dry_run=dry_run)
                    continue
                # 或「上游已修」：3.14 起该浮窗分支改为按内容自适应宽度，长名不再截断
                if item.get("upstream_fixed"):
                    up = _scan(item["upstream_fixed"])
                    if len(up) == 1 and up[0][4] == 1:
                        print(f"    [=] {up[0][0].split('/')[-1]} | 上游已改为自适应宽度，无需补丁"
                              f"（{item['desc']}）")
                        continue
                if item.get("optional"):
                    print(f"    [.] {item['desc']} | 本版本无此补丁点（可选），跳过")
                    continue
                print(f"    [!] {item['desc']} | 未找到锚点（版本结构可能已变），跳过")
                continue
            if len(hits) > 1:
                print(f"    [!] {item['desc']} | 锚点在 {len(hits)} 个文件中出现（期望 1），拒绝盲改")
                continue
            path, off, size, raw, cnt = hits[0]
            fname = path.split("/")[-1]
            if cnt != 1:
                print(f"    [!] {fname} | {item['desc']}：锚点出现 {cnt} 次（期望 1），拒绝盲改")
                continue

            new = raw.replace(item["pattern"], item["replacement"], 1)
            if len(new) != len(raw):
                print(f"    [!] {fname} | 替换不等长（{len(raw)}→{len(new)}），拒绝改写")
                continue
            padded = new   # 等长，无需补齐
            if check_only:
                print(f"    [ ] {fname} | 未打（{item['desc']}）")
                continue
            if dry_run:
                print(f"    [~] {fname} | 将替换 {item['pattern'].decode()} → "
                      f"{item['replacement'].decode()}（{item['desc']}）")
                changed = True
                continue
            if not any(r.get("offset") == off for r in saved):
                saved.append({
                    "path": path, "offset": off, "size": size,
                    "asar_size": asar_size, "original_b64": base64.b64encode(raw).decode(),
                })
            with open(asar, "r+b") as f:
                f.seek(off)
                f.write(padded)
                f.seek(off)
                back = f.read(size)
            ok = item["pattern"] not in back and len(back) == size
            if ok:
                _asar_sync_integrity(asar, path, padded)
            print(f"    [{'+' if ok else '!'}] {fname} | {'写入成功（' + item['desc'] + '）' if ok else '写入失败'}")
            changed = True

        if changed and not check_only and not dry_run:
            side.write_text(json.dumps({"patches": saved}, ensure_ascii=False), encoding="utf-8")
            print(f"    原始字节备份: {side.name}")
        return True
    except OSError as e:
        print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n"
              f"    请完全退出 ZCode 后重试（Program Files 下需管理员终端）")
        return False


# ------------------------------------------------- TPS 统计栏注入（asar 重打包级）

TPS_INDEX_PATH = "out/renderer/index.html"
TPS_SCRIPT_PATH = "out/renderer/zcode-tps.js"
TPS_TAG = f'<script src="./{TPS_SCRIPT_PATH.split("/")[-1]}"></script>'

# ---------------------------------------- 思考强度吸附滑条(asar 重打包级,--thought-slider)
# 与 TPS 同款注入链路:out/renderer 新增脚本 + index.html 挂载。
# 滑条挂在原生「思考级别」下拉旁,档位吸附自原生状态探针(data-thought-levels),
# 提交走 React fiber 直调 onValueChange(降级:模拟点开原生菜单按序点选),
# 等价于用户点选菜单项 → 内核 session/setThoughtLevel,会话内即时生效。

SLIDER_SCRIPT_PATH = "out/renderer/zcode-thought-slider.js"
SLIDER_TAG = f'<script src="./{SLIDER_SCRIPT_PATH.split("/")[-1]}"></script>'

# ---------------------------------------- 模型拉取按钮注入（asar 重打包级，--model-puller）
# 前端脚本基于 MIT 许可的社区项目二次开发（见 NOTICE.md）；preload 桥与 main IPC handler
# 在此内置。锚点用语义字符串 + 正则捕获压缩符号（electron 别名 / ipcMain 包装别名），
# 不随版本符号重排失效——等价于内核锚点的结构化提取，天然跨版本。

PULLER_SCRIPT_PATH = "out/renderer/zcode-model-puller.js"
PULLER_INDEX_PATH = TPS_INDEX_PATH
PULLER_PRELOAD_PATH = "out/preload/index.cjs"
PULLER_MAIN_PATH = "out/main/index.js"
PULLER_TAG = f'<script type="module" src="./{PULLER_SCRIPT_PATH.split("/")[-1]}"></script>'
PULLER_MARKER = b'zcode:read-model-config'
PULLER_PRELOAD_ANCHOR = re.compile(rb'(\w+)\.contextBridge\.exposeInMainWorld\("zcode",\{')
PULLER_MAIN_ANCHOR = re.compile(rb'(\w+)\.handle\(\w+\.SaveMcpToUserDirectory')

ENHANCE_SCRIPT_PATH = "out/renderer/zcode-enhance-prompt.js"
ENHANCE_TAG = f'<script type="module" src="./{ENHANCE_SCRIPT_PATH.split("/")[-1]}"></script>'
ENHANCE_MARKER = b'zcode:enhance-prompt'

# 注入块名（标记定界用，见下方「注入块」小节）
MODELS_BLOCK = "zcode-models"
ENHANCE_BLOCK = "zcode-enhance"

# 旧版（无标记定界）注入段的剥离正则——只用于把已装的老版本迁移到新格式
PULLER_PRELOAD_STRIP_LEGACY = re.compile(
    rb'readConfigFile:\(\)=>\w+\.ipcRenderer\.invoke\("zcode:read-model-config"\),'
    rb'writeConfigFile:t=>\w+\.ipcRenderer\.invoke\("zcode:write-model-config",t\),'
    rb'fetchModelsFromUrl:\(t,n\)=>\w+\.ipcRenderer\.invoke\("zcode:fetch-models-from-url"\,\{baseUrl:t,apiKey:n\}\),'
)
PULLER_MAIN_STRIP_LEGACY = re.compile(rb'\w+\.handle\("zcode:read-model-config"')


# ============================================================ 注入块（标记定界）
# 每个补丁在 preload / main 里各维护一段用注释包起来的代码块：
#     /*zp:begin:<块名>*/ …… /*zp:end:<块名>*/
# 检测 = 取出本块内容与「重新生成的期望内容」逐字节比对；还原 = 只摘除自己的块。
#
# 为什么必须标记定界：preload/main 里可用的锚点各只有一个（exposeInMainWorld("zcode",{ 与
# SaveMcpToUserDirectory），多个补丁共用同一锚点时，「从自己的首条语句一直比到锚点」这种老判定
# 会被中间插入的其它补丁破坏 —— 表现为永远比不中、每次执行都白重写一遍、甚至重复注入。

def _block_mark(block_id: str, begin: bool = True) -> bytes:
    return f"/*zp:{'begin' if begin else 'end'}:{block_id}*/".encode()


def _wrap_block(block_id: str, body: bytes) -> bytes:
    return _block_mark(block_id) + body + _block_mark(block_id, False)


def _block_span(blob: bytes, block_id: str):
    """返回本块在 blob 里的 [start, end) 区间；不存在返回 None。"""
    b, e = _block_mark(block_id), _block_mark(block_id, False)
    i = blob.find(b)
    if i < 0:
        return None
    j = blob.find(e, i + len(b))
    if j < 0:
        return None
    return i, j + len(e)


def _bridge_block_state(blob: bytes | None, block_id: str, want: bytes, legacy_segment=None):
    """通用块状态：(injected, synced, clean)。
    优先按标记块判定；没有标记块但能定位到老格式注入段时返回 (True, False, 剥离后内容)，
    上层据此走「重新注入」把老格式迁移到标记定界格式。"""
    if blob is None:
        return False, False, None
    span = _block_span(blob, block_id)
    if span is not None:
        i, j = span
        return True, blob[i:j] == want, blob[:i] + blob[j:]
    if legacy_segment is not None:
        seg = legacy_segment(blob)
        if seg is not None:
            i, j = seg
            return True, False, blob[:i] + blob[j:]
    return False, False, blob


# ------------------------------------------------------------ 模型拉取按钮的注入块

def _models_preload_block(electron_alias: str) -> bytes:
    """exposeInMainWorld("zcode",{ 对象字面量里插入 3 个 IPC 桥方法。
    不依赖压缩 helper：contextBridge 对普通箭头函数无要求。"""
    e = electron_alias
    body = (
        f'readConfigFile:()=>{e}.ipcRenderer.invoke("zcode:read-model-config"),'
        f'writeConfigFile:t=>{e}.ipcRenderer.invoke("zcode:write-model-config",t),'
        f'fetchModelsFromUrl:(t,n)=>{e}.ipcRenderer.invoke("zcode:fetch-models-from-url",'
        f'{{baseUrl:t,apiKey:n}}),'
    ).encode()
    return _wrap_block(MODELS_BLOCK, body)


def _models_preload_state(blob: bytes | None):
    """(injected, synced, clean, alias)。"""
    if blob is None:
        return False, False, None, None
    a = PULLER_PRELOAD_ANCHOR.search(blob)
    if a is None:
        return False, False, None, None
    alias = a.group(1).decode()

    def legacy(b: bytes):
        m = PULLER_PRELOAD_STRIP_LEGACY.search(b)
        return (m.start(), m.end()) if m else None

    inj, synced, clean = _bridge_block_state(blob, MODELS_BLOCK,
                                             _models_preload_block(alias), legacy)
    return inj, synced, clean, alias


def _models_main_state(blob: bytes | None):
    if blob is None:
        return False, False, None, None
    a = PULLER_MAIN_ANCHOR.search(blob)
    if a is None:
        return False, False, None, None
    alias = a.group(1).decode()

    def legacy(b: bytes):
        m = PULLER_MAIN_STRIP_LEGACY.search(b)
        if m is None or m.start() >= a.start():
            return None
        # 老格式注入段以换行开头（read_h 模板首字符），剥离时要算进去
        start = m.start() - 1 if m.start() > 0 and b[m.start() - 1:m.start()] == b"\n" else m.start()
        return (start, a.start())

    inj, synced, clean = _bridge_block_state(blob, MODELS_BLOCK,
                                             _models_main_block(alias), legacy)
    return inj, synced, clean, alias


def _enhance_preload_state(blob: bytes | None):
    if blob is None:
        return False, False, None, None
    a = PULLER_PRELOAD_ANCHOR.search(blob)
    if a is None:
        return False, False, None, None
    alias = a.group(1).decode()
    inj, synced, clean = _bridge_block_state(blob, ENHANCE_BLOCK, _enhance_preload_block(alias))
    return inj, synced, clean, alias


def _enhance_main_state(blob: bytes | None):
    if blob is None:
        return False, False, None, None
    a = PULLER_MAIN_ANCHOR.search(blob)
    if a is None:
        return False, False, None, None
    alias = a.group(1).decode()
    inj, synced, clean = _bridge_block_state(blob, ENHANCE_BLOCK, _enhance_main_block(alias))
    return inj, synced, clean, alias


def _models_main_block(ipc_alias: str) -> bytes:
    """在 ipcMain 别名的 SaveMcpToUserDirectory 注册语句前插入 3 个 handler。
    3.14.x 起界面供应商列表真正读写 <dataBaseDir>/.zcode/v2/provider_config.json
    （schemaVersion 1：providerRules.personalModelIds/modelOrder + providerModelRules），
    config.json 仅存模型元数据；dataBaseDir 从 ~/.zcode/v2/setting.json 读出（与应用
    bootstrap 同逻辑）。故：读时把 provider_config 合并成旧格式视图（personalModelIds
    为唯一事实源），写时同时回写 provider_config 与 config.json。"""
    h = ipc_alias
    read_h = r'''
__H__.handle("zcode:read-model-config",async()=>{
try{
let{default:e}=await import("node:fs"),{default:t}=await import("node:path"),{default:n}=await import("node:os");
let base=n.homedir(),root;
// ★ 固定使用 .zcodium：本 fork 只服务 ZCodium 发行版。
//   以前这里是 [".zcode",".zcodium"] 的探测循环，只要 .zcode/v2 目录存在就 break ——
//   而本机 .zcode/v2 是个空骨架（providerRules: []），于是永远读到 0 个供应商，
//   润色报「供应商缺少 API Key / Base URL」。写死更可靠，也少一次多余的文件探测。
root=t.join(base,".zcodium","v2");
try{
let s=JSON.parse(e.readFileSync(t.join(root,"setting.json"),"utf-8"));
if(s&&typeof s.dataBaseDir=="string"&&s.dataBaseDir.trim())root=t.join(s.dataBaseDir.trim(),".zcodium","v2");
}catch(_){}
let cfg={provider:{}};
try{let d=JSON.parse(e.readFileSync(t.join(root,"config.json"),"utf-8"));
if(d&&typeof d=="object"&&!Array.isArray(d))cfg=d}catch(_){}
if(!cfg.provider||typeof cfg.provider!="object"||Array.isArray(cfg.provider))cfg.provider={};
let legacy={};
try{legacy=JSON.parse(e.readFileSync(t.join(root,"provider_config.json"),"utf-8"))}catch(_){}
let rules=(legacy&&legacy.config&&legacy.config.providerConfigRules&&legacy.config.providerConfigRules.providerRules)||[];
let kt=(y)=>/anthropic/i.test(String(y))?"anthropic":(/responses/i.test(String(y))?"openai":"openai-compatible");
// 以 provider_config.json 的 rules 为唯一有效准绳，彻底剔除已在界面被用户删除的幽灵条目
let validPids=new Set(rules.map(r=>r&&r.providerId).filter(Boolean));
if(rules.length>0){
for(let k0 of Object.keys(cfg.provider||{})){
if(String(k0).startsWith("builtin:"))continue;
if(!validPids.has(k0)){
delete cfg.provider[k0];
}
}
}
for(let rule of rules){
let pid=rule&&rule.providerId;
if(!pid)continue;
let c=rule.config||{},api=c.api||{};
let old=cfg.provider[pid];
if(!old||typeof old!="object"||Array.isArray(old))old=cfg.provider[pid]={};
old.name=rule.providerName||old.name||pid;
if(api.type)old.kind=kt(api.type);
else if(!old.kind)old.kind="openai-compatible";
old.source="custom";
let opts=(old.options&&typeof old.options=="object"&&!Array.isArray(old.options))?old.options:(old.options={});
if(api.baseUrl)opts.baseURL=api.baseUrl;
// 模型状态以 provider_config.json 为准：剔除在界面已被删除的孤儿模型
let ids=Array.isArray(c.personalModelIds)?c.personalModelIds:[];
let validMids=new Set(ids.map(x=>String(x).trim()).filter(Boolean));
let models=(old.models&&typeof old.models=="object"&&!Array.isArray(old.models))?old.models:(old.models={});
for(let m0 of Object.keys(models)){
if(!validMids.has(m0))delete models[m0];
}
for(let id0 of ids){
if(typeof id0!="string")continue;
let id=id0.trim();
if(!id||models[id])continue;
models[id]={limit:{context:1000000,output:128000},modalities:{input:["text","image"],output:["text"]},zcode:{modalitiesConfigured:!0,modified:!0}}
}
}
// 不回传 apiKey：渲染层只需要 baseURL 与模型名；写回时由主进程保留磁盘上的原 Key
for(let p of Object.values(cfg.provider)){
if(p&&p.options&&typeof p.options=="object")delete p.options.apiKey;
}
return{success:!0,data:cfg}
}catch(e){return{success:!1,error:String(e)}}});
'''.replace("__H__", h)
    write_h = r'''
__H__.handle("zcode:write-model-config",async(e,payload)=>{
try{
if(typeof payload!="object"||payload===null)throw new Error("invalid config payload");
let t=(payload.config&&typeof payload.config=="object")?payload.config:payload;
let targetPid=payload.targetPid||payload.__targetPid||t.__targetPid||null;
let targetBaseUrl=payload.targetBaseUrl||payload.__targetBaseUrl||t.__targetBaseUrl||null;
let{default:n}=await import("node:fs"),{default:r}=await import("node:path"),{default:i}=await import("node:os");
// 同 read-model-config：按实际存在的发行版数据目录选根
let base=i.homedir(),root;
// ★ 固定使用 .zcodium：本 fork 只服务 ZCodium 发行版。
//   以前这里是 [".zcode",".zcodium"] 的探测循环，只要 .zcode/v2 目录存在就 break ——
//   而本机 .zcode/v2 是个空骨架（providerRules: []），于是永远读到 0 个供应商，
//   润色报「供应商缺少 API Key / Base URL」。写死更可靠，也少一次多余的文件探测。
root=r.join(base,".zcodium","v2");
try{
let s=JSON.parse(n.readFileSync(r.join(root,"setting.json"),"utf-8"));
if(s&&typeof s.dataBaseDir=="string"&&s.dataBaseDir.trim())root=r.join(s.dataBaseDir.trim(),".zcodium","v2");
}catch(_){}
let o=r.join(root,"config.json");
let pcPath=r.join(root,"provider_config.json");
let pc={};
try{pc=JSON.parse(n.readFileSync(pcPath,"utf-8"))}catch(_){}
if(!pc||typeof pc!="object"||Array.isArray(pc))pc={schemaVersion:1,config:{}};
pc.schemaVersion=pc.schemaVersion||1;
pc.config=pc.config||{};
let pcr=pc.config.providerConfigRules=pc.config.providerConfigRules||{};
let rules=Array.isArray(pcr.providerRules)?pcr.providerRules:(pcr.providerRules=[]);
let mcr=pc.config.modelConfigRules=pc.config.modelConfigRules||{};
let mrules=Array.isArray(mcr.providerModelRules)?mcr.providerModelRules:(mcr.providerModelRules=[]);
let byId={};
for(let rule of rules){if(rule&&rule.providerId)byId[rule.providerId]=rule}
let kt=(y)=>/anthropic/i.test(String(y))?"anthropic-messages":(/responses/i.test(String(y))?"openai-responses":"openai-chat-completions");
let norm=(u)=>String(u||"").trim().replace(/\/+$/,"").replace(/\/v1$/,"");
let cleanTargetUrl=norm(targetBaseUrl);

// 渲染层不回传 apiKey（读接口已脱敏）：条目缺 apiKey 时保留磁盘上的原值；
// 核心修复：彻底剔除不在 rules 且非当前操作目标的幽灵条目，绝不因含有模型而残留！
try{
let prev={};try{prev=JSON.parse(n.readFileSync(o,"utf-8"))}catch(_){}
for(let pid of Object.keys(t.provider||{})){
if(String(pid).startsWith("builtin:"))continue;
let np=t.provider[pid],op=prev&&prev.provider?prev.provider[pid]:null;
if(!np||typeof np!="object"){delete t.provider[pid];continue}
let bu=norm(np.options&&np.options.baseURL);
let isTarget=(targetPid&&pid===targetPid)||(cleanTargetUrl&&bu&&bu===cleanTargetUrl);
let hasRule=!!byId[pid];
if(!hasRule&&bu){
for(let r2 of rules){let u=norm(r2&&r2.config&&r2.config.api&&r2.config.api.baseUrl);if(u&&u===bu){hasRule=!0;break}}
}
if(!hasRule&&!isTarget){
delete t.provider[pid];
continue;
}
if(!np.options||typeof np.options!="object")np.options={};
if(!np.options.apiKey&&op&&op.options&&op.options.apiKey)np.options.apiKey=op.options.apiKey;
}
}catch(_){}

// 备份只在首次创建时写：否则第二次保存会把"已改过的版本"当备份，失去回滚意义
if(!n.existsSync(o+".puller-bak"))try{n.writeFileSync(o+".puller-bak",n.readFileSync(o,"utf-8"))}catch(a){}
let tmpCfg=o+".tmp";
n.writeFileSync(tmpCfg,JSON.stringify(t,null,2),"utf-8");
n.renameSync(tmpCfg,o);

try{
for(let ent0 of Object.entries(t.provider||{})){
let pid=ent0[0],pdata=ent0[1];
if(!pdata||typeof pdata!="object")continue;
if(String(pid).startsWith("builtin:"))continue;
let models=pdata.models||{};
let ids=Object.keys(models);
let rule=byId[pid];
let bu=norm(pdata.options&&pdata.options.baseURL);
if(!rule&&bu){
for(let r2 of rules){let u=norm(r2&&r2.config&&r2.config.api&&r2.config.api.baseUrl);if(u&&u===bu){rule=r2;break}}
}
let isTarget=(targetPid&&pid===targetPid)||(cleanTargetUrl&&bu&&bu===cleanTargetUrl);
// 严格限制：只有当前正在操作的目标供应商，且存在有效模型时，才允许为全新供应商创建 rule，严禁自动复活任何已删除条目
if(!rule){
if(isTarget&&ids.length>0){
rule={providerId:pid,providerName:pdata.name||pid,config:{group:"standard-personal",access:{type:"api-key"},api:{type:kt(pdata.kind||"")},personalModelIds:[],modelOrder:[]}};
rules.push(rule);
byId[pid]=rule;
}else{
continue;
}
}

let c=rule.config=rule.config||{};
c.group=c.group||"standard-personal";
c.access=c.access||{type:"api-key"};
if(pdata.options&&pdata.options.apiKey)c.access.apiKey=pdata.options.apiKey;
c.api=c.api||{};
if(pdata.options&&pdata.options.baseURL)c.api.baseUrl=pdata.options.baseURL;
if(pdata.kind)c.api.type=kt(pdata.kind);
// 保序：既有顺序保留、新模型追加末尾（整体覆盖会打乱用户在界面里排好的顺序）
let oldOrder=Array.isArray(c.modelOrder)?c.modelOrder.filter(function(x){return ids.indexOf(x)>=0}):[];
c.personalModelIds=oldOrder.concat(ids.filter(function(x){return oldOrder.indexOf(x)<0}));
c.modelOrder=c.personalModelIds.slice();
let oldRules={},keep=[];
let manual=new Set();
let manualArr=(pc.config&&pc.config.modelConfigRules&&pc.config.modelConfigRules.manualProviderModelRules)||[];
for(let m of manualArr){
if(m&&m.modelId)manual.add(m.providerId+"/"+m.modelId)
}
for(let m of mrules){
if(m&&m.providerId===pid){oldRules[m.modelId]=m;continue}
keep.push(m)
}
for(let mid of ids){
if(oldRules[mid]&&!manual.has(pid+"/"+mid)){keep.push(oldRules[mid]);continue}
if(manual.has(pid+"/"+mid))continue;
let ent=models[mid]||{};
keep.push({modelId:mid,providerId:pid,config:{properties:{contextWindow:(ent.limit&&ent.limit.context)||1000000}}})
}
mrules.length=0;
for(let m of keep)mrules.push(m)
}
if(!n.existsSync(pcPath+".puller-bak"))try{n.writeFileSync(pcPath+".puller-bak",n.readFileSync(pcPath,"utf-8"))}catch(a2){}
let tmpPc=pcPath+".tmp";
n.writeFileSync(tmpPc,JSON.stringify(pc,null,2),"utf-8");
n.renameSync(tmpPc,pcPath);
}catch(syncErr){return{success:!0,warn:"config.json written; provider_config.json sync failed: "+String(syncErr)}}
return{success:!0}}
catch(n){return{success:!1,error:String(n)}}});
'''.replace("__H__", h)
    fetch_h = (
        f'{h}.handle("zcode:fetch-models-from-url",async(e,t)=>{{'
        'try{let{default:ht}=await import("node:https"),{default:hh}=await import("node:http");'
        'let u=(t&&t.baseUrl||"").trim().replace(/\\/+$/,""),k=(t&&t.apiKey||"").trim();'
        'if(!u)return{success:!1,error:"baseUrl 为空"};'
        'let cs=[];'
        'if(u.endsWith("/v1")){cs.push(u+"/models");cs.push(u.replace(/\\/v1$/,"")+"/models")}'
        'else{cs.push(u+"/v1/models");cs.push(u+"/models")}'
        'if(u.endsWith("/api"))cs.unshift(u+"/v1/models");'
        'for(let cur of cs){'
        'try{let res=await new Promise(resolve=>{'
        'let mod=cur.startsWith("https:")?ht:hh;'
        'let hs={"User-Agent":"ZCode","Accept":"application/json"};'
        'if(k){hs.Authorization="Bearer "+k;hs["x-api-key"]=k}'
        'let req=mod.request(cur,{method:"GET",headers:hs,timeout:8000},r=>{'
        'let b="";r.on("data",c=>b+=c);'
        'r.on("end",()=>{'
        'if(r.statusCode>=200&&r.statusCode<300){try{'
        'let j=JSON.parse(b);'
        'let l=Array.isArray(j)?j:Array.isArray(j.data)?j.data:Array.isArray(j.models)?j.models:[];'
        'let ids=[],metas={};'
        'for(let it of l){let id,ctx=0,out=0,eff=null,def=null;'
        'if(typeof it=="string")id=it.trim();'
        'else if(it){id=(it.id||it.name||"").trim();'
        'ctx=+it.context_length||+it.max_input_tokens||0;'
        'out=+it.max_output_tokens||+it.max_completion_tokens||+(it.top_provider?it.top_provider.max_completion_tokens:0)||0;'
        'if(Array.isArray(it.supported_efforts))eff=it.supported_efforts.filter(x=>typeof x=="string"&&x.trim());'
        'if(typeof it.default_effort=="string")def=it.default_effort;}'
        'if(id&&!metas[id]){metas[id]={context:ctx,output:out,efforts:eff,def:def};ids.push(id)}}'
        'if(ids.length>0)return resolve({success:!0,models:ids,metas:metas})'
        '}catch(e){}}'
        'resolve(null)})});'
        'req.on("error",()=>resolve(null));'
        'req.on("timeout",()=>{req.destroy();resolve(null)});'
        'req.end()});'
        'if(res&&res.success)return res'
        '}catch(e){}}'
        'return{success:!1,error:"未能获取到模型列表，请检查 Base URL 和 API Key"}}'
        'catch(e){return{success:!1,error:String(e)}}});\n'
    )
    return _wrap_block(MODELS_BLOCK, (read_h + write_h + fetch_h).encode())


# ------------------------------------------------------------ 增强提示词的注入块

def _enhance_preload_block(electron_alias: str) -> bytes:
    """暴露 3 个桥方法：
      enhancePrompt(text, modelValue, modelLabel, override)
        —— override = {providerId, modelId}，右键菜单选中的模型，本次请求最高优先级；
      listEnhanceModels()  —— 走同一通道取 {list:true}，回可用供应商+模型清单；
      saveEnhanceModel(o)  —— 把选择持久化进 enhance_config.json（零重启生效）。
    """
    e = electron_alias
    body = (f'enhancePrompt:(t,n,o,ov)=>{e}.ipcRenderer.invoke("zcode:enhance-prompt",'
            f'{{text:t,modelValue:n,modelLabel:o,override:ov}}),'
            f'listEnhanceModels:()=>{e}.ipcRenderer.invoke("zcode:enhance-prompt",{{list:!0}}),'
            f'saveEnhanceModel:o=>{e}.ipcRenderer.invoke("zcode:enhance-model-save",o),').encode()
    return _wrap_block(ENHANCE_BLOCK, body)


def _enhance_main_block(ipc_alias: str) -> bytes:
    """在 ipcMain 别名的 SaveMcpToUserDirectory 前插入「增强提示词」相关 handler：
      ① zcode:enhance-prompt      —— 用指定模型（explicit/config/ref/… 六档解析）调一次补全；
                                     传 {list:true} 时只回可用模型清单（右键菜单用）。
      ② zcode:enhance-model-save  —— 把右键菜单选中的供应商/模型持久化进 enhance_config.json，
                                     使后续点击（乃至重启后）默认沿用该模型。
    提示词与 WorkBuddy 的 input.enhance 功能同源。"""
    body = (_ENHANCE_HANDLER
            .replace("__H__", ipc_alias)
            .replace("__SYS__", json.dumps(_ENHANCE_SYSTEM_PROMPT, ensure_ascii=False))
            .replace("__TPL__", json.dumps(_ENHANCE_USER_TEMPLATE, ensure_ascii=False)))
    body += "\n" + _ENHANCE_SAVE_HANDLER.replace("__H__", ipc_alias)
    return _wrap_block(ENHANCE_BLOCK, body.encode())


_ENHANCE_SYSTEM_PROMPT = """You are a Prompt Engineering Expert specializing in improving user prompts for a development code assistant. Analyze the given prompt and produce a more effective version while keeping its core purpose.
RULES:
1. Language matching is the highest priority: reply in exactly the same language as the user's input (Chinese stays Chinese, English stays English, mixed stays mixed).
2. Keep the enhanced prompt concise (roughly under 800 characters).
3. Do NOT answer the request, do NOT explain how, do NOT add guides, do NOT suggest specific technologies unless the user mentioned them.
4. Output only the enhanced prompt — no preface, no commentary, no markdown fences."""

_ENHANCE_USER_TEMPLATE = """USER INPUT:
{input}

TASK:
Rewrite the user input into a clearer, more specific prompt for the target AI assistant. Preserve intent, topic, constraints and expected output type.
CRITICAL - LANGUAGE CONSISTENCY: write the enhanced prompt in the same language as the user input; never include language analysis or language labels in the output.
REQUIREMENTS: return only the enhanced prompt text; make a substantive enhancement (clarify task, scope, constraints, expected output); if it is already clear, lightly polish it; keep it complete and concise (no dangling list or trailing colon)."""

_ENHANCE_HANDLER = '''
__H__.handle("zcode:enhance-prompt",async(ev,t)=>{
try{
let{default:n}=await import("node:fs"),{default:r}=await import("node:path"),{default:i}=await import("node:os");
// 注意：主进程 bundle 是 ESM（package.json type=module），**没有 require**——
// 取 Node 内置模块必须用动态 import（与 zcode:fetch-models-from-url 的写法保持一致）。
let{default:httpsMod}=await import("node:https"),{default:httpMod}=await import("node:http");
let base=i.homedir(),root;
// ★ 固定使用 .zcodium：本 fork 只服务 ZCodium 发行版。
//   以前这里是 [".zcode",".zcodium"] 的探测循环，只要 .zcode/v2 目录存在就 break ——
//   而本机 .zcode/v2 是个空骨架（providerRules: []），于是永远读到 0 个供应商，
//   润色报「供应商缺少 API Key / Base URL」。写死更可靠，也少一次多余的文件探测。
root=r.join(base,".zcodium","v2");
try{
let s=JSON.parse(n.readFileSync(r.join(root,"setting.json"),"utf-8"));
if(s&&typeof s.dataBaseDir=="string"&&s.dataBaseDir.trim())root=r.join(s.dataBaseDir.trim(),".zcodium","v2");
}catch(_){}
// ============================================================
// 供应商凭据的唯一权威来源是 provider_config.json（客户端自己就是从这里发请求的）。
// config.json 里的 provider.options 是**旧格式**：官方设置页现在写 provider_config.json，
// config.json 可能停在很久以前（本机实测：key 不同、模型列表不同、端点数不同）。
// 旧实现只读 config.json → 界面选的模型在那里可能压根不存在 → 解析失败 → 400。
// 因此这里先把 provider_config.json 归一化成统一的候选表，必要时再用 config.json 补缺。
// ============================================================
function rd(p){try{return JSON.parse(n.readFileSync(p,"utf-8"))}catch(_){return null}}
// ⓪ 增强专用热配置 <root>/enhance_config.json：每次点击都重新读取，改文件即生效、无需重启。
//   providerId/modelId 留空或文件不存在时，行为与旧版完全一致（用界面当前选中的模型）。
let cfg=rd(r.join(root,"enhance_config.json"))||{};
let srcTried=[];
// ① provider_config.json（权威）→ 归一化
let pcCands=[];
try{
let p=d=>d&&d.config?d.config:d;
let pc=p(rd(r.join(root,"provider_config.json")));
if(pc){
let rules=((pc.providerConfigRules||{}).providerRules)||[];
// api.type → 本 handler 使用的 kind
function zkind(t){
t=String(t||"").toLowerCase();
if(t.indexOf("anthropic")>=0)return"anthropic";
if(t.indexOf("openai")>=0||t.indexOf("chat-completions")>=0||t.indexOf("responses")>=0)return"openai-compatible";
return"openai-compatible"}
let pm={};
for(let r2 of ((pc.modelConfigRules||{}).providerModelRules)||[]){
let pid2=String(r2.providerId||"");if(!pid2)continue;
(pm[pid2]=pm[pid2]||[]).push(String(r2.modelId||""))}
for(let r2 of rules){
let pid2=String(r2.providerId||"");if(!pid2)continue;
let c=r2.config||{},acc=c.access||{},api=c.api||{};
let ids=[].concat(c.personalModelIds||[],pm[pid2]||[]),models={};
for(let id of ids){let s2=String(id||"").trim();if(s2&&!models[s2])models[s2]={name:s2}}
pcCands.push({pid:pid2,p:{name:r2.providerName,kind:zkind(api.type),models:models,
options:{baseURL:String(api.baseUrl||""),apiKey:String(acc.apiKey||"")}},name:String(r2.providerName||"")})}
srcTried.push("provider_config.json:"+pcCands.length)}}catch(_){srcTried.push("provider_config.json:err")}
// ② config.json 的 provider（旧格式）→ 归一化成同一形状；已被 ① 覆盖的 providerId 跳过
let cfgCands=[];
try{let d=rd(r.join(root,"config.json"));
for(let ent of Object.entries((d&&d.provider)||{})){
let pid2=ent[0],pp=ent[1];
if(!pp||typeof pp!="object")continue;
cfgCands.push({pid:pid2,p:pp,name:String(pp.name||"")})}
srcTried.push("config.json:"+cfgCands.length)}catch(_){srcTried.push("config.json:err")}
// 合并：① 优先，缺失的用 ②（config.json 的 options.baseURL/apiKey 是显式的，作为回退）
let seen={};
for(let c of pcCands)seen[c.pid]=1;
let all=pcCands.slice();
for(let c of cfgCands){if(seen[c.pid])continue;all.push(c);seen[c.pid]=1}
let byId={};for(let c of all)byId[c.pid]=c;
// ============================================================
// 「列出可用模型」模式（右键菜单用）：与 enhance-prompt **同一通道、同一份候选表**。
// 传 {list:true} 时只回候选表、不发任何补全请求 —— 这样菜单的模型清单与真正发请求时
// 用的候选表**永远同源**，不会出现「菜单里能选、点了却报不可用」的两套逻辑漂移。
// 只列 usable() 的供应商：列出来点了也只会撞 400/401，不如不显示。
// ============================================================
if(t&&t.list){
let groups=[];
for(let c of all){
if(!usable(c.p))continue;
let ms=[],mm=(c.p||{}).models||{};
for(let mid of Object.keys(mm))ms.push({id:mid,name:String((mm[mid]||{}).name||mid)});
groups.push({providerId:c.pid,name:String(c.name||c.pid),models:ms})}
let cur=null;
let cpid=String(cfg.providerId||"").trim(),cmid=String(cfg.modelId||"").trim();
if(cpid&&cmid)cur={providerId:cpid,modelId:cmid};
return{success:!0,groups:groups,current:cur}}
let text=String((t&&t.text)||"").trim();
if(!text)return{success:!1,code:"empty",error:"输入框是空的"};
let mv=String((t&&t.modelValue)||"").trim();
let ml=String((t&&t.modelLabel)||"").trim().toLowerCase();
let pick=null,how="",tried=[];
// 候选必须「有 baseURL + 有 apiKey」——否则必然是 400/401
function usable(pp){
if(!pp||typeof pp!="object")return!1;
if(pp.systemDisabledReason)return!1;
let o=pp.options||{};
return !!String(o.baseURL||"").trim()&&!!String(o.apiKey||"").trim()}
function baseOf(pid){let c=byId[pid];return c?String(((c.p||{}).options||{}).baseURL||"").replace(/\\/+$/,""):""}
function modelsOf(pid){let c=byId[pid];return c?((c.p||{}).models||{}):{}}
function cand(pid,mid,n){
tried.push(n+":"+pid+"/"+mid+(usable((byId[pid]||{}).p)?"":"(跳过:不可用)"));
if(!byId[pid]||!usable(byId[pid].p))return null;
return{pid:pid,mid:mid,p:byId[pid].p,how:n,name:(byId[pid].name||"")}}
// ★ 显式指定（右键菜单里刚选中的模型，随本次请求一起传）—— **最高优先级**：
//    压过热配置档与界面选择。用户刚在菜单里点过它，这一次点击就必须用它。
//    与 ⓪ 档同口径：只校验供应商可用性，不校验模型表（允许中转站模型变体名）。
//    ★ 必须带 !pick 守卫：否则下面的 ⓪ 档会把它覆盖掉（同款历史 bug，见 ⓪ 档注释）。
if(!pick&&t&&t.override&&String(t.override.providerId||"").trim()&&String(t.override.modelId||"").trim()){
let opid=String(t.override.providerId).trim(),omid=String(t.override.modelId).trim();
if(byId[opid]&&usable(byId[opid].p)){let oc=cand(opid,omid,"explicit");if(oc)pick=oc}}
// ⓪ 用户在 enhance_config.json 里显式指定的供应商+模型 —— 次高优先级。
//    只要求供应商可用（key/baseURL 齐全），不校验模型表：允许发表里没有、
//    但中转站实际支持的模型名（也是自定义思考强度模型变体的入口）。
//    ★ 必须带 !pick 守卫：右键菜单的 explicit 档在它前面，缺守卫就会把 explicit 覆盖掉。
if(!pick&&cfg&&String(cfg.providerId||"").trim()&&String(cfg.modelId||"").trim()){
let cpid=String(cfg.providerId).trim(),cmid=String(cfg.modelId).trim();
let cp=byId[cpid];
if(cp&&usable(cp.p)){pick=cand(cpid,cmid,"config")}}
// ① 界面直接给的 ref（providerId/modelId）——最准
//    ★ 必须带 !pick 守卫：否则界面选择一旦可读，就会把上面 ⓪ 热配置档覆盖掉，
//      使「enhance_config.json 指哪打哪」只在界面取值失灵时才生效（自相矛盾）。
//      ②③ 两档本来就有 !pick，这里补齐才与它们一致。
// ① 界面直接给的 ref（providerId/modelId）——最准
if(!pick&&mv){let k=mv.indexOf("/");
if(k>0){let pid=mv.slice(0,k),mid=mv.slice(k+1);
if(modelsOf(pid)[mid]){let c=cand(pid,mid,"ref");if(c)pick=c}
else if(byId[pid]&&usable(byId[pid].p)){let c=cand(pid,mid,"ref");if(c)pick=c}}}
// ② 按 ref 的 providerId + 界面显示名，在该供应商内部定位模型
//    （ref 里的 modelId 与配置键不一致时，这一档能救回来）
if(!pick&&mv&&ml){let k=mv.indexOf("/");
if(k>0){let pid=mv.slice(0,k);
for(let mid of Object.keys(modelsOf(pid))){
let mm=modelsOf(pid)[mid]||{};
let names=[mid,mm.name,pid+"/"+mid];
for(let c2 of names){
if(c2&&String(c2).trim().toLowerCase()===ml){let c=cand(pid,mid,"ref-label");if(c)pick=c;break}}
if(pick)break}}}

// ③ 全表按显示名反查（不限自定义：内置供应商只要能读到 key 也应该能用；纯 modelId 亦可定位）
let targetName=ml||(mv&&mv.indexOf("/")<0?mv.toLowerCase():"");
if(!pick&&targetName){
for(let c of all){
let pid=c.pid,pp=c.p;
if(!pp||typeof pp!="object")continue;
for(let mid of Object.keys(pp.models||{})){
let mm=pp.models[mid]||{};
let names=[mid,mm.name,pid+"/"+mid];
for(let c3 of names){
if(c3&&String(c3).trim().toLowerCase()===targetName){let cc=cand(pid,mid,"label");if(cc)pick=cc;break}}
if(pick)break}
if(pick)break}}
// ④ 末档兜底：界面没给出任何可用线索时，才用第一个真正可用的供应商
//    注意只在本轮**同一份候选表**里挑，且内置（builtin:/account:）供应商排在最后——
//    它们要么没有 key，要么归属他人的套餐，优先选会再次踩到 400。
if(!pick){
let ordered=all.slice().sort(function(a,b){
let za=/^(builtin:|account:)/.test(a.pid)?1:0,zb=/^(builtin:|account:)/.test(b.pid)?1:0;
return za-zb});
for(let c of ordered){
let mid=Object.keys(c.p.models||{})[0];
if(!mid)continue;
let cc=cand(c.pid,mid,"fallback");if(cc){pick=cc;break}}}
if(!pick){
let why=String((t&&t.modelValue)||"").trim()||ml;
return{success:!1,code:"no-model",error:why
?("界面所选模型「"+why+"」不可用：它所属的供应商缺少 API Key / Base URL，或套餐未生效（"+(tried.slice(0,3).join("; ")||"无候选")+"）。请在设置里换一个已配置好的模型，或补全该供应商的凭据")
:("没有可用的模型：请先在设置里配置供应商与 API Key"),sources:srcTried}}
let u=String(pick.p.options.baseURL||"").replace(/\\/+$/,"");
let k=String(pick.p.options.apiKey||"");
if(!u)return{success:!1,code:"no-baseurl",error:"供应商「"+pick.pid+"」没有填 Base URL"};
if(!k)return{success:!1,code:"no-key",error:"供应商「"+pick.pid+"」没有填 API Key"};
// 把命中档位带到返回值：cand() 已把档名存在 pick.how（config/ref/ref-label/label/fallback）。
// 排障时 `window.__zenhanceDiag.lastResult.how` 靠它判断走的是哪一档 —— 不赋值会恒为空串。
how=String(pick.how||"");
let kind=String(pick.p.kind||"openai-compatible");
let sys=__SYS__,tpl=__TPL__;
let user=tpl.split("{input}").join(text);
// 热配置参数：maxTokens / temperature / 思考强度（reasoningEffort 或 thinkingBudget）
let cfgMax=Math.max(256,Number(cfg.maxTokens)||2048);
let cfgTemp=(cfg.temperature==null||isNaN(Number(cfg.temperature)))?0.3:Number(cfg.temperature);
let re=String(cfg.reasoningEffort||"").trim().toLowerCase();
let tb=Number(cfg.thinkingBudget)||0;

// —— 错误分类 + 重试策略 ——
function classify(code,status,msg){
let m=String(msg||"").toLowerCase();
if(/model is unavailable|model_not_found|not found|unknown model|no such model|not available|not supported/.test(m))
return{kind:"model",retry:!1,tip:"该供应商不支持此模型或未开通（实测可用 enhance_config.json 指定其它供应商/模型）。请检查模型名称与套餐，或换一个供应商"};
if(/insufficient|balance|quota|exceeded|充值|余额/.test(m))
return{kind:"quota",retry:!1,tip:"额度或余额不足，请充值或切换供应商"};
if(/invalid[_ ]?api[_ ]?key|unauthorized|authentication|token|鉴权|令牌/.test(m)||status===401||status===403)
return{kind:"auth",retry:!1,tip:"API Key 无效、过期或无权限（注意密钥可能必须来自该 endpoint 的同源账号）"};
if(status===404)return{kind:"path",retry:!0,tip:"接口路径可能不对（baseURL 是否需要 /v1）"};
if(status===429)return{kind:"rate",retry:!0,tip:"触发限流，稍后重试即可"};
if(status>=500)return{kind:"server",retry:!0,tip:"供应商侧故障，稍后重试"};
if(status===400)return{kind:"bad-request",retry:!1,tip:"请求被上游拒绝（模型名称/参数/协议类型不匹配）"};
if(code==="timeout")return{kind:"timeout",retry:!0,tip:"网络超时，请检查代理或稍后重试"};
if(code==="network")return{kind:"network",retry:!0,tip:"无法连接供应商，请检查网络与代理设置"};
return{kind:"other",retry:!!(code!=="http"),tip:""}}

async function requestModel(curPick){
let curU=String(curPick.p.options.baseURL||"").replace(/\\/+$/,"");
let curK=String(curPick.p.options.apiKey||"");
if(!curU)return{success:!1,code:"no-baseurl",error:"供应商「"+curPick.pid+"」没有填 Base URL"};
if(!curK)return{success:!1,code:"no-key",error:"供应商「"+curPick.pid+"」没有填 API Key"};
let curKind=String(curPick.p.kind||"openai-compatible");
let cs=[],curBody;
let curHeaders={"Content-Type":"application/json","Accept":"application/json",Authorization:"Bearer "+curK,"x-api-key":curK};
if(curKind==="anthropic"){
curHeaders["anthropic-version"]="2023-06-01";
cs.push((curU.endsWith("/v1")?curU:curU+"/v1")+"/messages");
curBody={model:curPick.mid,max_tokens:cfgMax,system:sys,messages:[{role:"user",content:user}]};
if(re||tb>0){let budget=Math.max(1024,Math.min(32768,tb||8192));
curBody.thinking={type:"enabled",budget_tokens:budget};
curBody.max_tokens=Math.max(cfgMax,budget+1024)}}
else{
cs.push((curU.endsWith("/v1")?curU:curU+"/v1")+"/chat/completions");
cs.push(curU+"/chat/completions");
curBody={model:curPick.mid,stream:!1,temperature:cfgTemp,max_tokens:cfgMax,
messages:[{role:"system",content:sys},{role:"user",content:user}]};
if(re)curBody.reasoning_effort=re}
let payload=JSON.stringify(curBody);
let lastRes=null,lastErr="";
for(let cur of cs){
let mod=cur.indexOf("https:")===0?httpsMod:httpMod;
if(!mod){lastErr="无法加载 Node HTTP 模块";continue}
let res=await new Promise(resolve=>{
let req=mod.request(cur,{method:"POST",headers:Object.assign({},curHeaders,{"Content-Length":Buffer.byteLength(payload)}),timeout:60000},r2=>{
let b="";r2.on("data",c=>b+=c);
r2.on("end",()=>{
if(r2.statusCode>=200&&r2.statusCode<300){try{
let root=null;
try{root=JSON.parse(b)}catch(sseErr){
if(typeof b==="string"&&(b.indexOf("data:")!==-1||b.indexOf("data: ")!==-1)){
let sse="";
for(let line of b.split(String.fromCharCode(10))){let tr=line.trim();
if(tr.indexOf("data:")===0&&tr.indexOf("[DONE]")===-1){
try{let c=JSON.parse(tr.slice(5).trim());
let del=(c&&c.choices&&c.choices[0]&&(c.choices[0].delta||c.choices[0].message)&&(c.choices[0].delta||c.choices[0].message).content)||"";
if(typeof del==="string")sse+=del}catch(_){}}}
if(sse.trim())root={choices:[{message:{content:sse.trim()}}]}}
if(!root)throw sseErr}
for(let d=0;d<3;d++){
if(root&&typeof root==="object"&&!Array.isArray(root)){
if(root.data&&typeof root.data==="object"&&!Array.isArray(root.data))root=root.data;
else if(root.result&&typeof root.result==="object"&&!Array.isArray(root.result))root=root.result;
else if(root.response&&typeof root.response==="object"&&!Array.isArray(root.response))root=root.response;
else break}}
let out="";
if(root&&Array.isArray(root.choices)&&root.choices[0]){
let c0=root.choices[0],m0=c0.message||c0.delta||{};
if(typeof m0.content==="string"&&m0.content.trim())out=m0.content;
else if(Array.isArray(m0.content))out=m0.content.map(c=>typeof c==="string"?c:((c&&typeof c.text==="string")?c.text:"")).join("");
if(!out&&typeof c0.text==="string"&&c0.text.trim())out=c0.text;
if(!out){
let think=m0.reasoning_content||m0.reasoning||m0.thought||m0.thinking||m0.reasoningText;
if(typeof think==="string"&&think.trim())out=think.trim()}}
if(!out&&root&&Array.isArray(root.content)){
let tb=[],thb=[];
for(let item of root.content){if(!item)continue;
if(typeof item==="string")tb.push(item);
else if(item.type==="text"&&typeof item.text==="string")tb.push(item.text);
else if(typeof item.text==="string"&&!item.type)tb.push(item.text);
else if(item.type==="thinking"||item.thinking)thb.push(String(item.thinking||""))}
out=tb.length?tb.join(""):thb.join("")}
if(!out&&root){
if(typeof root.output_text==="string")out=root.output_text;
else if(root.output&&typeof root.output.text==="string")out=root.output.text;
else if(Array.isArray(root.generations)&&root.generations[0]&&typeof root.generations[0].text==="string")out=root.generations[0].text;
else if(typeof root.reply==="string")out=root.reply}
out=String(out||"").trim();
if(out.indexOf("```")===0){let idx=out.indexOf(String.fromCharCode(10));if(idx>0){let last=out.lastIndexOf("```");if(last>idx)out=out.slice(idx+1,last).trim()}}
if(out)return resolve({success:!0,text:out,model:curPick.mid,provider:curPick.pid,how:String(curPick.how||"")});
return resolve({success:!1,code:"empty-reply",error:"模型返回了空内容（HTTP "+r2.statusCode+"）"});
}catch(perr){return resolve({success:!1,code:"parse",error:"响应解析失败："+String(perr)})}}
let msg="";
try{let j=JSON.parse(b);let er=j&&(j.error||(j.data&&j.data.error));msg=(er&&(er.message||er))||j.message||""}catch(_){msg=b.slice(0,200)}
return resolve({success:!1,code:"http",status:r2.statusCode,error:"HTTP "+r2.statusCode+(msg?("："+String(msg)):"")})})});
req.on("error",err=>resolve({success:!1,code:"network",error:"请求失败："+String(err&&err.message||err)}));
req.on("timeout",()=>{req.destroy();resolve({success:!1,code:"timeout",error:"请求超时（60 秒）"})});
req.write(payload);req.end()});
if(res&&res.success)return res;
lastRes=res;lastErr=(res&&res.error)||lastErr;
let cls=classify(res&&res.code,res&&res.status,res&&res.error);
if(!cls.retry)break;
if(cur!==cs[cs.length-1])continue;
if(cls.kind==="rate"||cls.kind==="server"||cls.kind==="timeout"||cls.kind==="network"){
await new Promise(z=>setTimeout(z,cls.kind==="rate"?1600:600));
let res2=await new Promise(resolve=>{
let req=mod.request(cur,{method:"POST",headers:Object.assign({},curHeaders,{"Content-Length":Buffer.byteLength(payload)}),timeout:60000},r2=>{
let b="";r2.on("data",c=>b+=c);
r2.on("end",()=>{let msg="";
try{let j=JSON.parse(b);msg=(j&&(j.error&&(j.error.message||j.error)||j.message))||""}catch(_){msg=b.slice(0,200)}
resolve({success:!1,code:"http",status:r2.statusCode,error:"HTTP "+r2.statusCode+(msg?("："+String(msg)):"")})})});
req.on("error",err=>resolve({success:!1,code:"network",error:"请求失败："+String(err&&err.message||err)}));
req.on("timeout",()=>{req.destroy();resolve({success:!1,code:"timeout",error:"请求超时（60 秒）"})});
req.write(payload);req.end()});
if(res2){lastRes=res2;lastErr=res2.error||lastErr}}
}
let fin=lastRes||{code:"unreachable",error:lastErr||("未能连通 "+curU+"，请检查供应商地址与协议类型")};
let fc=classify(fin.code,fin.status,fin.error);
return{success:!1,code:fc.kind||fin.code||"error",status:fin.status,
error:fin.error||"增强失败",tip:fc.tip||"请检查模型与供应商配置",
provider:curPick.pid,model:curPick.mid,tried:tried.slice(0,4)};
}

let res=await requestModel(pick);
if(res&&res.success)return res;

// ★ 智能故障转移（Fallback Recovery）：
// 若首选模型因上游限制、余额不足、超时或空回复失败，自动尝试其他可用供应商的备用模型（最多 2 个），避免润色中断
let altTried=[];
for(let c of all){
if(c.pid===pick.pid||!usable(c.p))continue;
let mid=Object.keys(c.p.models||{})[0];
if(!mid)continue;
altTried.push(cand(c.pid,mid,"fallback-auto"));
if(altTried.length>=2)break;
}
for(let altPick of altTried){
if(!altPick)continue;
let altRes=await requestModel(altPick);
if(altRes&&altRes.success){
altRes.fallbackTip="（原模型「"+pick.mid+"」不可用，已自动切换备用模型「"+altPick.mid+"」）";
return altRes;
}
}
return res;
}catch(err2){return{success:!1,code:"exception",error:"增强失败："+String(err2&&err2.message||err2),tip:"内部异常，请把这条信息反馈给插件作者"}}});
'''

# 右键菜单「选择模型」的持久化 handler：把选中的供应商/模型写进 enhance_config.json。
# 该文件正是 enhance-prompt handler 每次点击都会热读的 ⓪ 档来源，因此**零重启即生效**。
# 设计取舍：只增删 providerId/modelId 两个键，其余参数（maxTokens/temperature/思考强度）原样保留；
# 写坏 JSON / 目录不存在 / 文件被占用都必须在返回值里说清楚，不能静默失败 ——
# 静默失败会让用户以为「选了模型」，实际下一次点击仍走旧档位。
_ENHANCE_SAVE_HANDLER = '''
__H__.handle("zcode:enhance-model-save",async(ev,t)=>{
try{
let{default:n}=await import("node:fs"),{default:r}=await import("node:path"),{default:i}=await import("node:os");
let base=i.homedir(),root;
// ★ 固定使用 .zcodium：本 fork 只服务 ZCodium 发行版。
//   以前这里是 [".zcode",".zcodium"] 的探测循环，只要 .zcode/v2 目录存在就 break ——
//   而本机 .zcode/v2 是个空骨架（providerRules: []），于是永远读到 0 个供应商，
//   润色报「供应商缺少 API Key / Base URL」。写死更可靠，也少一次多余的文件探测。
root=r.join(base,".zcodium","v2");
try{
let s=JSON.parse(n.readFileSync(r.join(root,"setting.json"),"utf-8"));
if(s&&typeof s.dataBaseDir=="string"&&s.dataBaseDir.trim())root=r.join(s.dataBaseDir.trim(),".zcodium","v2");
}catch(_){}
let f=r.join(root,"enhance_config.json");
let cfg={};
try{cfg=JSON.parse(n.readFileSync(f,"utf-8"))}catch(_){cfg={}}
if(!cfg||typeof cfg!="object"||Array.isArray(cfg))cfg={};
let pid=String((t&&t.providerId)||"").trim(),mid=String((t&&t.modelId)||"").trim();
if((t&&t.clear)||(!pid&&!mid)){
// 恢复「跟随界面选择」：只摘掉这两个键，其它热配置参数保持不动
delete cfg.providerId;delete cfg.modelId}
else{
if(!pid||!mid)return{success:!1,error:"providerId 与 modelId 必须同时给出"};
cfg.providerId=pid;cfg.modelId=mid}
if(!n.existsSync(root))n.mkdirSync(root,{recursive:!0});
n.writeFileSync(f,JSON.stringify(cfg,null,2),"utf-8");
return{success:!0,providerId:String(cfg.providerId||""),modelId:String(cfg.modelId||""),path:f}
}catch(err){return{success:!1,error:"写入 enhance_config.json 失败："+String(err&&err.message||err)}}});
'''


def _read_asar_header(asar: Path):
    """只读 asar 头（不解码数据区），返回 (header 树, 数据区起始偏移)。
    重打包时不该把整包读进内存，所以单独提供这个轻量版本。"""
    with open(asar, "rb") as f:
        head = f.read(16)
        if len(head) < 16:
            raise ValueError(f"asar 文件过小: {asar}")
        f0, f1, f2, f3 = struct.unpack("<4I", head)
        if f0 != 4:
            raise ValueError(f"asar 头格式不符（首 uint32={f0}，期望 4）: {asar}")
        if not 0 < f3 < (1 << 28):
            raise ValueError(f"asar 头长度异常（jsonLen={f3}）: {asar}")
        blob = f.read(f3)
    if len(blob) != f3:
        raise ValueError(f"asar 头被截断: {asar}")
    return json.loads(blob.decode("utf-8")), 8 + f1


def _asar_header_raw(asar: Path):
    """读整个 asar：返回 (原始全量 bytes, header 树, 数据区起始偏移)。"""
    header, data_start = _read_asar_header(asar)
    return asar.read_bytes(), header, data_start


def _asar_entry_bytes(raw: bytes, data_start: int, ent: dict) -> bytes:
    off = data_start + int(ent["offset"])
    return raw[off:off + ent["size"]]


def _asar_integrity(data: bytes, block_size: int = 4194304) -> dict:
    blocks = [hashlib.sha256(data[i:i + block_size]).hexdigest()
              for i in range(0, len(data), block_size)]
    return {"algorithm": "SHA256", "hash": hashlib.sha256(data).hexdigest(),
            "blockSize": block_size, "blocks": blocks}


def _asar_walk_entries(node, path=""):
    """yield (全路径, 叶子条目 dict)。目录与 unpacked 条目不产出。"""
    for name, ent in (node.get("files") or {}).items():
        p = f"{path}/{name}" if path else name
        if "files" in ent:
            yield from _asar_walk_entries(ent, p)
        elif not ent.get("unpacked"):
            yield p, ent


def _replace_with_retry(tmp: Path, dst: Path, attempts: int = 8) -> None:
    """os.replace，遇到 Windows 瞬时占用时退避重试。

    WinError 5（拒绝访问）与 WinError 32（正被占用）在 Windows 上极常见：
    刚被别的进程读过的文件、杀软正在扫描的文件，句柄释放有几毫秒到几秒延迟。
    只做短退避重试，不做长等待 —— 真正的「ZCode 还在运行」由上层运行守卫拦截。

    ★ 为什么重试要从 5 次/7.7s 拉长到 8 次/~40s（2026-10-28 实测）：
      app.asar 有 300+ MB，杀软（Defender 等）在文件刚写入后会**整份扫描**，
      期间该文件被独占，os.replace 连续失败。原来的窗口完全不够，表现为批量打补丁时
      「前一个成功、后一个 WinError 5」——同一个退出窗口里，第一次重打包的产物刚生成
      就被杀软抓住，第二次替换必然落败（升级到 1.17.2 后 enhance_prompt 就是这样丢的）。
      这不是「客户端还在运行」（那种情况上层预检早拦住了），只是瞬时占用，所以留足等待。
    """
    delay = 0.5
    for i in range(attempts):
        try:
            os.replace(tmp, dst)
            return
        except OSError as e:
            if getattr(e, "winerror", None) not in (5, 32) or i == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 8.0)


class _AsarWriteLock:
    """跨进程 + 跨线程互斥锁：保护对同一个 asar 的「读 header → 排布 → 写数据 → 原子替换」全程。

    ★ 为什么必须有（2026-09-23 事故）：看护（apply_after_exit）与手动 / 流水线可能
      同时对同一个 app.asar 调 `_repack_asar`。两个进程各自读到一份 header、各自算
      offset，交错落盘后就会产出「数据区按 A 的布局、header 按 B 的布局」的错位文件 ——
      表现为 offset 整体偏移固定字节数、integrity 全部失配，Electron 静默拒绝加载。
      回读校验（integrity 全域比对）能拦住落盘，但更根本的是**从一开始就不让两个写入者
      同时进入**，否则用户只会看到「打补丁失败」而不知原因。

    两层保护，缺一不可：
      ① 进程内 threading.Lock —— msvcrt/fcntl 的 advisory lock 是**按进程**持有的，
         同一进程内的两个线程都能拿到，必须自己再串一层（`--all` 若改为并行就会踩）。
      ② 跨进程文件锁 —— 锁文件放 asar 同目录（`<asar>.zp-lock`），
         Windows msvcrt.locking / POSIX fcntl.flock。拿不到就轮询等待，超时抛 TimeoutError
         由上层「被占用」分支处理。锁文件不删（避免 unlink 竞态），内容记持有者 pid + 时间戳。
    """

    # 同一 asar 路径 → 进程内锁（key 用规范化的绝对路径，避免相对/绝对各持一把）
    _thread_locks: dict[str, "threading.Lock"] = {}
    _thread_locks_guard = threading.Lock()

    def __init__(self, asar: Path, timeout: float = 60.0, poll: float = 0.2):
        self.path = asar.with_name(asar.name + ".zp-lock")
        self.timeout = timeout
        self.poll = poll
        self._key = os.path.abspath(str(asar))
        self._fh = None
        self._tlock = None

    @classmethod
    def _thread_lock(cls, key: str) -> "threading.Lock":
        with cls._thread_locks_guard:
            lk = cls._thread_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                cls._thread_locks[key] = lk
            return lk

    def __enter__(self):
        # ① 先拿进程内锁（带超时，避免永久阻塞）
        self._tlock = self._thread_lock(self._key)
        if not self._tlock.acquire(timeout=self.timeout):
            raise TimeoutError(
                f"等待 asar 写入锁超时（{self.timeout:.0f}s）：{self.path.name}\n"
                f"    本进程内已有注入流程正在写入，请稍后重试")
        # ② 再拿跨进程文件锁（Windows msvcrt / POSIX fcntl —— 插件在 macOS/Linux 也会注入客户端）
        try:
            if os.name == "nt":
                import msvcrt  # Windows 专用
            else:
                import fcntl   # POSIX 跨进程文件锁
            deadline = time.time() + self.timeout
            self.path.parent.mkdir(parents=True, exist_ok=True)
            while True:
                try:
                    fh = open(self.path, "a+b")
                    try:
                        if os.name == "nt":
                            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        fh.close()
                        raise
                    self._fh = fh
                    try:
                        fh.seek(0)
                        fh.truncate()
                        fh.write(f"{os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}".encode())
                        fh.flush()
                    except OSError:
                        pass
                    return self
                except OSError:
                    if time.time() >= deadline:
                        raise TimeoutError(
                            f"等待 asar 写入锁超时（{self.timeout:.0f}s）：{self.path.name}\n"
                            f"    可能另一个注入流程（看护 / 流水线）正在写入，请稍后重试")
                    time.sleep(self.poll)
        except BaseException:
            self._release_thread()
            raise

    def _release_thread(self):
        if self._tlock is not None:
            try:
                self._tlock.release()
            except RuntimeError:
                pass
            self._tlock = None

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                self._fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
        self._release_thread()
        return False


def _repack_asar(asar: Path, overwrite: dict[str, bytes], remove: set[str]) -> int:
    """通用 asar 重打包：树中删除 remove 条目，overwrite 覆盖/新增文件数据并重算 integrity，
    全部条目 offset 重排；写临时文件、回读校验后原子替换。返回新文件大小。

    内存策略：**不把整包读进内存**——未改动条目从源文件按块流式搬运（asar 常达数百 MB，
    原先 read_bytes() 会让峰值内存接近 2× 包体），只有被覆盖的条目在内存里。

    并发：全程持有 `_AsarWriteLock`，防止看护与手动/流水线流程交错写入造成布局错位。"""
    with _AsarWriteLock(asar):
        return _repack_asar_locked(asar, overwrite, remove)


def _repack_asar_locked(asar: Path, overwrite: dict[str, bytes], remove: set[str]) -> int:
    """`_repack_asar` 的加锁实现体（持锁调用，不要直接调用）。"""
    header, data_start = _read_asar_header(asar)

    # overwrite 中树里尚不存在的路径（新增文件）按层级插入占位条目
    for p in overwrite:
        parts = p.split("/")
        node = header
        for part in parts[:-1]:
            node = node.setdefault("files", {}).setdefault(part, {"files": {}})
        leaf = node.setdefault("files", {})
        leaf.setdefault(parts[-1], {"size": 0, "offset": "0"})

    def purge(node, prefix):
        files = node.get("files") or {}
        for name in list(files.keys()):
            ent = files[name]
            p = f"{prefix}/{name}" if prefix else name
            if "files" in ent:
                purge(ent, p)
                if not ent["files"]:
                    del files[name]          # 删空的目录一并移除
            elif p in remove:
                del files[name]

    purge(header, "")
    # relayout 会改写 ent.offset/size，源文件里的旧位置必须先快照（流式搬运时用）
    old_positions = {p: (int(ent["offset"]), int(ent["size"]))
                     for p, ent in _asar_walk_entries(header)}
    cursor = 0

    def relayout(node, prefix):
        nonlocal cursor
        for name, ent in (node.get("files") or {}).items():
            p = f"{prefix}/{name}" if prefix else name
            if "files" in ent:
                relayout(ent, p)
            elif ent.get("unpacked"):
                continue
            else:
                data = overwrite.get(p)
                size = len(data) if data is not None else old_positions[p][1]
                ent["size"] = size
                ent["offset"] = str(cursor)
                if data is not None:
                    ent["integrity"] = _asar_integrity(data)
                cursor += size

    relayout(header, "")
    json_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - len(json_bytes) % 4) % 4
    header_blob = (struct.pack("<4I", 4, 8 + len(json_bytes) + pad, 4 + len(json_bytes) + pad, len(json_bytes))
                   + json_bytes + b"\x00" * pad)

    tmp = asar.with_name(f"{asar.name}.{os.getpid()}.tmp")
    chunk_size = 1 << 20
    try:
        with open(asar, "rb") as src, open(tmp, "wb") as out:
            out.write(header_blob)

            def emit(node, prefix):
                for name, ent in (node.get("files") or {}).items():
                    p = f"{prefix}/{name}" if prefix else name
                    if "files" in ent:
                        emit(ent, p)
                    elif ent.get("unpacked"):
                        continue
                    else:
                        data = overwrite.get(p)
                        if data is not None:
                            out.write(data)
                            continue
                        off, size = old_positions[p]
                        src.seek(data_start + off)
                        left = size
                        while left > 0:            # 未改动条目：分块搬运，不进内存
                            chunk = src.read(min(chunk_size, left))
                            if not chunk:
                                raise ValueError(f"源文件读取不足: {p}（还差 {left} 字节）")
                            out.write(chunk)
                            left -= len(chunk)

            emit(header, "")

        # 回读校验：只读临时文件的头，逐条比对被覆盖条目 + 校验总长度（不整包读回内存）
        v_header, v_start = _read_asar_header(tmp)
        v_files = dict(_asar_walk_entries(v_header))
        expect = v_start + sum(int(e["size"]) for _, e in _asar_walk_entries(v_header))
        if tmp.stat().st_size != expect:
            raise ValueError(f"重打包校验失败：文件长度 {tmp.stat().st_size} ≠ 期望 {expect}")
        with open(tmp, "rb") as f:
            for p, want in overwrite.items():
                ent = v_files.get(p)
                if ent is None or int(ent["size"]) != len(want):
                    raise ValueError(f"重打包校验失败（条目缺失或长度不符）: {p}")
                f.seek(v_start + int(ent["offset"]))
                if f.read(len(want)) != want:
                    raise ValueError(f"重打包校验失败（内容不符）: {p}")

            # ★ 全域 integrity 自洽校验（2026-09-23 事故后补）：
            #   上面只比对「本次被覆盖」的条目，一旦数据区排布与 header 声明错位
            #   （并发写入 / 中途被打断 / 布局基准取错），**未改动条目**会静默损坏——
            #   它们的内容被搬到偏移 K 字节处，integrity 却还记着旧内容的哈希。
            #   后果极隐蔽：asar 结构自洽（offset/size 连续无重叠）、注入条目语法正确，
            #   但 Electron 加载时按 integrity 校验会**拒绝加载** 4 千多个模块 →
            #   主进程依赖链断裂 → **启动后静默退出、无任何日志**（2026-09-23 实测）。
            #   因此这里必须逐条重算哈希：内容对的条目哈希必然对得上，
            #   只要有一条对不上就说明布局错位，宁可失败也不落盘。
            #
            #   性能：27k 条目 / 320MB 全量哈希约 1-2s，相对整次重打包（含 320MB 搬运）
            #   可忽略；分块读避免大条目整条进内存（单条最大约 8MB）。
            for p, ent in _asar_walk_entries(v_header):
                itg = ent.get("integrity")
                if not itg:
                    continue
                size = int(ent["size"])
                f.seek(v_start + int(ent["offset"]))
                left = size
                digest = hashlib.sha256()
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        raise ValueError(f"重打包校验失败（integrity 读不足）: {p}")
                    digest.update(chunk)
                    left -= len(chunk)
                if digest.hexdigest() != itg.get("hash"):
                    raise ValueError(
                        f"重打包校验失败（integrity 与实际内容不符，疑似布局错位）: {p}"
                        f"\n    声明 offset={ent['offset']} size={size}，"
                        f"该处内容哈希与 integrity 记录不一致 —— 拒绝落盘")
        _replace_with_retry(tmp, asar)
    except BaseException:
        tmp.unlink(missing_ok=True)   # 失败/被占用都不留临时文件残留
        raise
    _cleanup_stale_tmp(asar.parent)
    return asar.stat().st_size


def _cleanup_stale_tmp(folder: Path) -> None:
    """清理历史遗留的临时文件（早期版本固定用 app.asar.tps-tmp，异常退出会留在安装目录）。"""
    for pat in ("app.asar*.tps-tmp", "app.asar*.tmp"):
        for f in folder.glob(pat):
            try:
                f.unlink()
                print(f"    [·] 已清理残留临时文件 {f.name}")
            except OSError:
                pass


#: 打补丁前自动静默清理的残留模式（拼在 `asar.name` 之后）。
#: **刻意不含**当前在用的 `.bak` 与 `*-patch.json` sidecar——它们承载 `--revert`
#: 所需的原始字节与绝对偏移，删掉就等于让用户永久失去还原能力。上游 0.6.23 的清理
#: 列表包含 `.slider-patch.json` / `.width-patch.json`；本 fork 保留滑条与弹窗加宽，
#: 因此这两个模式**不能**照搬，否则每次打补丁都会把这两项的还原记录清空。
AUTO_PRUNE_PATTERNS = ("*.stale-*", "*.tps-tmp", ".*.tmp")


def _auto_prune_stale(asar: Path) -> int:
    """打补丁前顺手清理失效归档（升级前的旧版本整包）与临时文件残留，返回回收字节数。

    客户端每次升级都会把旧版本的 `.bak` 归档成 `.stale-<时间戳>`，长期不清理会在
    安装目录堆出几百兆。这里只删「确定已作废」的文件，且失败一律吞掉——它只是打扫，
    不该因为某个文件被占用就中断补丁流程。
    """
    freed = 0
    try:
        for pat in (f"{asar.name}{suffix}" for suffix in AUTO_PRUNE_PATTERNS):
            for p in asar.parent.glob(pat):
                if not p.is_file():
                    continue
                try:
                    size = p.stat().st_size
                    p.unlink()
                    freed += size
                except OSError:
                    pass
    except Exception:
        return freed
    if freed:
        print(f"[·] 已静默清理失效归档与临时残留，回收 {freed / 1048576:.1f} MB")
    return freed


def _refresh_chart_sidecar(asar: Path) -> None:
    """asar 重打包后数据区整体位移：字节级补丁（chart/width）记录里的绝对 offset 与
    asar_size 指纹都要重定位；重打包级补丁（tps/slider/puller）的 sidecar 只记 asar_size，
    也必须跟着更新——否则后续 `--check` 会把 sidecar 报成「无」，看着像记录丢了。"""
    for suffix in (".chart-patch.json", ".width-patch.json"):
        _relocate_sidecar(asar, suffix)
    try:
        cur_size = asar.stat().st_size
    except OSError:
        return
    for suffix in (".tps-patch.json", ".slider-patch.json", ".puller-patch.json",
                   ".enhance-patch.json", ".update-mirror-patch.json"):
        side = asar.with_name(asar.name + suffix)
        if not side.is_file():
            continue
        try:
            rec = json.loads(side.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(rec, dict) and rec.get("asar_size") != cur_size:
            rec["asar_size"] = cur_size
            try:
                side.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
                print(f"[*] 已同步 {side.name} 的指纹到重打包后的 asar")
            except OSError:
                pass


def _relocate_sidecar(asar: Path, suffix: str) -> None:
    side = asar.with_name(asar.name + suffix)
    if not side.is_file():
        return
    try:
        recs = json.loads(side.read_text(encoding="utf-8")).get("patches", [])
    except Exception:
        return
    if not recs:
        return
    entries = {p: (o, s) for p, o, s in _asar_header_index(asar)}
    cur_size = asar.stat().st_size
    changed = False
    for r in recs:
        hit = entries.get(r.get("path"))
        if hit and hit[1] == r.get("size") and (r.get("offset") != hit[0] or r.get("asar_size") != cur_size):
            r["offset"], r["asar_size"] = hit[0], cur_size
            changed = True
    if changed:
        side.write_text(json.dumps({"patches": recs}, ensure_ascii=False), encoding="utf-8")
        print(f"[*] 已同步 {side.name} 的 offset/指纹到重打包后的 asar")


def _mark_backup_patched(backup: Path, current: Path) -> None:
    """补丁写入后刷新备份指纹里的「已打形态」哈希（还原前校验要用）。"""
    meta = _load_backup_meta(backup)
    if not meta:
        return
    try:
        data = current.read_bytes()
        meta["patched_sha256"] = _sha256(data)
        meta["patched_size"] = len(data)
        _backup_meta(backup).write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    except OSError:
        pass


def _process_script_inject(asar: Path, check_only: bool, revert: bool, src_path: Path | None,
                           *, label: str, script_entry: str, tag: str,
                           side_suffix: str, bak_suffix: str,
                           dry_run: bool = False, version: str | None = None) -> bool:
    """renderer 单脚本注入通用链路(TPS 统计栏 / 思考强度滑条共用):
    index.html </body> 前挂 <script> + 新增脚本条目,整体重排 asar、重算 integrity。
    ⚠️ zcode-tps.js 内**绝不调用 port.start()**(只 addEventListener,start 交给应用)——
    否则会消费掉服务端 Initialize 启动握手,ZCode 3.12.2 会卡在启动界面。
    详见 scripts/zcode-tps.js 头部说明与 SKILL.md。
    返回 True=成功/无需改动，False=失败。"""
    side = asar.with_name(asar.name + side_suffix)
    bak = asar.with_name(asar.name + bak_suffix)
    tag_b = tag.encode()

    try:
        asar_size = asar.stat().st_size
        raw, header, data_start = _asar_header_raw(asar)
    except (OSError, ValueError) as e:
        print(f"[!] {asar}\n    无法读取：{e}")
        return False
    paths = {p: ent for p, ent in _asar_walk_entries(header)}
    idx_ent = paths.get(TPS_INDEX_PATH)
    if idx_ent is None:
        print(f"[!] {asar}\n    未找到 {TPS_INDEX_PATH}，版本结构可能已变，跳过")
        return False
    idx_bytes = _asar_entry_bytes(raw, data_start, idx_ent)
    tagged = tag_b in idx_bytes
    installed = tagged and script_entry in paths

    saved = None
    if side.is_file():
        try:
            rec = json.loads(side.read_text(encoding="utf-8"))
            if rec.get("asar_size") == asar_size:
                saved = rec
        except Exception:
            saved = None

    # 注入源脚本：显式指定优先，否则取本脚本同目录下的同名文件。
    # 放在 check 之前解析 —— check 也要做内容比对（见下）。
    if src_path is None:
        src_path = Path(__file__).resolve().parent / script_entry.split("/")[-1]

    if check_only:
        state = "已打" if installed else ("不完整（index.html 有 tag 但缺脚本条目）" if tagged else "未打")
        # 已注入、但脚本内容与现行源不一致 → 必须显式报 stale。
        # 只按「结构在不在」判会输出裸「已打」，sync.check_state() 据此判 on → run_sync 走
        # `continue`（视为已一致）→ 脚本改了**永远不生效，而且一句报错都没有**。
        # 特征串必须与模型拉取链路（--model-puller）逐字一致：check_state() 只认「含旧版组件」。
        if installed and src_path.is_file() and \
                _asar_entry_bytes(raw, data_start, paths[script_entry]) != src_path.read_bytes():
            state = "已打（含旧版组件，重跑可自动更新）"
        print(f"[*] {asar}\n    {label}注入: {state} | sidecar: {'有' if saved else '无'} | 备份: {'有' if bak.is_file() else '无'}")
        return True

    if revert:
        if not installed and not saved:
            print(f"[.] {asar}\n    未打{label}注入，跳过")
            return True
        if dry_run:
            print(f"[~] {asar}\n    将移除{label}注入（摘除 index.html 的 tag 与脚本条目）")
            return True
        # 外科手术式还原：只从当前 index.html 摘除本补丁的 tag，不动其他补丁
        # （如 --model-puller）对同一文件的改动；sidecar 原件仅作兜底。
        stripped = idx_bytes.replace(tag_b + b"\n", b"").replace(tag_b, b"")
        if stripped == idx_bytes and saved and saved.get("index_original_b64"):
            stripped = base64.b64decode(saved["index_original_b64"])
        try:
            new_size = _repack_asar(asar, {TPS_INDEX_PATH: stripped}, {script_entry})
        except OSError as e:
            print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
            return False
        side.unlink(missing_ok=True)
        bak.unlink(missing_ok=True)
        _backup_meta(bak).unlink(missing_ok=True)
        _refresh_chart_sidecar(asar)
        print(f"[+] {asar}\n    已移除{label}注入（新大小 {new_size:,} 字节，备份已清理）")
        return True

    if not src_path.is_file():
        print(f"[!] 找不到注入源脚本 {src_path}（可用对应 --*-src 指定路径）")
        return False
    script_bytes = src_path.read_bytes()

    # 脚本热更新：已注入但内容与源不一致时替换脚本条目（无需先 revert）。
    # 只按"脚本条目是否存在"判断会让改动后的脚本永不生效（版本适配修复无法落地）。
    if installed:
        cur_script = _asar_entry_bytes(raw, data_start, paths[script_entry]) if script_entry in paths else None
        if cur_script == script_bytes:
            print(f"[=] {asar}\n    已打{label}注入（脚本同源），跳过")
            return True
        if dry_run:
            print(f"[~] {asar}\n    将热更新{label}脚本（{len(cur_script or b''):,} → {len(script_bytes):,} 字节）")
            return True
        try:
            new_size = _repack_asar(asar, {script_entry: script_bytes}, set())
        except OSError as e:
            print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
            return False
        _refresh_chart_sidecar(asar)
        print(f"[+] {asar}\n    {label}脚本已热更新（{src_path.name} {len(script_bytes):,} 字节，其余组件不变）")
        return True

    if idx_bytes.count(b"</body>") != 1:
        print(f"[!] {asar}\n    index.html 的 </body> 出现 {idx_bytes.count(b'</body>')} 次（期望 1），拒绝盲改")
        return False

    if dry_run:
        print(f"[~] {asar}\n    将注入 {script_entry}（{len(script_bytes):,} 字节）并在 index.html 挂载 tag")
        return True

    if _ensure_backup(bak, asar, version) is None:
        return False

    new_idx = idx_bytes.replace(b"</body>", tag_b + b"</body>", 1)
    try:
        new_size = _repack_asar(asar, {TPS_INDEX_PATH: new_idx, script_entry: script_bytes}, set())
    except OSError as e:
        print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
        return False
    _mark_backup_patched(bak, asar)
    side.write_text(json.dumps({
        "asar_size": new_size,
        "index_path": TPS_INDEX_PATH,
        "script_entry": script_entry,
        "index_original_b64": base64.b64encode(idx_bytes).decode(),
    }, ensure_ascii=False), encoding="utf-8")
    _refresh_chart_sidecar(asar)
    print(f"[+] {asar}\n    {label}注入完成（{src_path.name} {len(script_bytes):,} 字节 -> {script_entry}，index.html 已挂载）\n"
          f"    原件备份: {bak.name} | 记录: {side.name}")
    return True


def process_tps_footer(asar: Path, check_only: bool, revert: bool, tps_src: Path | None, *,
                       dry_run: bool = False, version: str | None = None) -> bool:
    return _process_script_inject(asar, check_only, revert, tps_src,
                                  label="TPS 统计栏", script_entry=TPS_SCRIPT_PATH, tag=TPS_TAG,
                                  side_suffix=".tps-patch.json", bak_suffix=".tps.bak",
                                  dry_run=dry_run, version=version)


def process_thought_slider(asar: Path, check_only: bool, revert: bool, slider_src: Path | None, *,
                           dry_run: bool = False, version: str | None = None) -> bool:
    return _process_script_inject(asar, check_only, revert, slider_src,
                                  label="思考强度滑条", script_entry=SLIDER_SCRIPT_PATH, tag=SLIDER_TAG,
                                  side_suffix=".slider-patch.json", bak_suffix=".slider.bak",
                                  dry_run=dry_run, version=version)


# ------------------------------------------------- preload/main IPC 桥注入（通用链路）

PULLER_SPEC = {
    "label": "模型拉取按钮",
    "script_entry": PULLER_SCRIPT_PATH,
    "tag": PULLER_TAG,
    "src_name": PULLER_SCRIPT_PATH.split("/")[-1],
    "preload_block": _models_preload_block,
    "main_block": _models_main_block,
    "preload_state": _models_preload_state,
    "main_state": _models_main_state,
    "side_suffix": ".puller-patch.json",
    "bak_suffix": ".puller.bak",
    "src_hint": "--puller-src",
}

ENHANCE_SPEC = {
    "label": "增强提示词",
    "script_entry": ENHANCE_SCRIPT_PATH,
    "tag": ENHANCE_TAG,
    "src_name": ENHANCE_SCRIPT_PATH.split("/")[-1],
    "preload_block": _enhance_preload_block,
    "main_block": _enhance_main_block,
    "preload_state": _enhance_preload_state,
    "main_state": _enhance_main_state,
    "side_suffix": ".enhance-patch.json",
    "bak_suffix": ".enhance.bak",
    "src_hint": "--enhance-src",
}


def _process_ipc_patch(asar: Path, check_only: bool, revert: bool, src_path: Path | None,
                       spec: dict, *, dry_run: bool = False, version: str | None = None) -> bool:
    """preload 桥 + main handler + renderer 脚本 + index.html 挂载 的通用注入链路
    （模型拉取按钮 / 增强提示词共用）。四组件均按「内容比对」判定版本，逐组件更新。
    返回 True=成功/无需改动，False=失败。"""
    label = spec["label"]
    side = asar.with_name(asar.name + spec["side_suffix"])
    bak = asar.with_name(asar.name + spec["bak_suffix"])
    try:
        asar_size = asar.stat().st_size
        raw, header, data_start = _asar_header_raw(asar)
    except (OSError, ValueError) as e:
        print(f"[!] {asar}\n    无法读取：{e}")
        return False

    paths = {p: ent for p, ent in _asar_walk_entries(header)}
    idx_ent = paths.get(TPS_INDEX_PATH)
    if idx_ent is None:
        print(f"[!] {asar}\n    未找到 {TPS_INDEX_PATH}，版本结构可能已变，跳过")
        return False
    idx_bytes = _asar_entry_bytes(raw, data_start, idx_ent)

    def _blob(path: str) -> bytes | None:
        ent = paths.get(path)
        return _asar_entry_bytes(raw, data_start, ent) if ent else None

    pre_blob, main_blob = _blob(PULLER_PRELOAD_PATH), _blob(PULLER_MAIN_PATH)
    script_present = spec["script_entry"] in paths
    idx_tagged = spec["tag"].encode() in idx_bytes
    pre_inj, pre_synced, pre_clean, _ = spec["preload_state"](pre_blob)
    main_inj, main_synced, main_clean, _ = spec["main_state"](main_blob)
    cur_script = _blob(spec["script_entry"]) if script_present else None
    installed = script_present and idx_tagged and pre_inj and main_inj

    saved = None
    if side.is_file():
        try:
            rec = json.loads(side.read_text(encoding="utf-8"))
            if rec.get("asar_size") == asar_size:
                saved = rec
        except Exception:
            saved = None

    def _ver(ok: bool, synced: bool) -> str:
        return "无" if not ok else ("有" if synced else "有（版本旧）")

    comp = (f"renderer 脚本: {'有' if script_present else '无'} | "
            f"index.html 挂载: {'有' if idx_tagged else '无'} | "
            f"preload 桥: {_ver(pre_inj, pre_synced)} | main handler: {_ver(main_inj, main_synced)}")

    if src_path is None:
        src_path = Path(__file__).resolve().parent / spec["src_name"]
    old_script = (script_present and src_path.is_file() and cur_script != src_path.read_bytes())

    if check_only:
        state = "已打" if installed else ("不完整" if (script_present or idx_tagged or pre_inj or main_inj) else "未打")
        if installed and (not (pre_synced and main_synced) or old_script):
            state = "已打（含旧版组件，重跑可自动更新）"
        print(f"[*] {asar}\n    {label}注入: {state} | {comp} | sidecar: {'有' if saved else '无'} | "
              f"备份: {'有' if bak.is_file() else '无'}")
        return True

    if revert:
        if not installed and not saved:
            print(f"[.] {asar}\n    未打{label}注入，跳过")
            return True
        # 全程外科手术式还原：只摘除自己标记定界的块，不依赖 sidecar 指纹
        stripped = idx_bytes.replace(spec["tag"].encode() + b"\n", b"").replace(spec["tag"].encode(), b"")
        overwrite = {TPS_INDEX_PATH: stripped}
        if pre_inj:
            if pre_clean is None:
                print(f"[!] {asar}\n    preload 注入段形态不符（可能被手工改过），拒绝还原")
                return False
            overwrite[PULLER_PRELOAD_PATH] = pre_clean
        if main_inj:
            if main_clean is None:
                print(f"[!] {asar}\n    main 注入段形态不符（可能被手工改过），拒绝还原")
                return False
            overwrite[PULLER_MAIN_PATH] = main_clean
        if dry_run:
            print(f"[~] {asar}\n    将还原{label}注入（摘除 index.html tag + preload/main 注入块）")
            return True
        try:
            new_size = _repack_asar(asar, overwrite,
                                    {spec["script_entry"]} if script_present else set())
        except OSError as e:
            print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
            return False
        side.unlink(missing_ok=True)
        bak.unlink(missing_ok=True)
        _backup_meta(bak).unlink(missing_ok=True)
        _refresh_chart_sidecar(asar)
        print(f"[+] {asar}\n    已还原{label}注入（新大小 {new_size:,} 字节，备份已清理）")
        return True

    if not src_path.is_file():
        print(f"[!] 找不到注入源脚本 {src_path}（可用 {spec['src_hint']} 指定路径）")
        return False
    script_bytes = src_path.read_bytes()

    # 幂等：四组件齐、且 renderer/preload/main 注入内容均与现行实现逐字节一致才跳过
    if installed and cur_script == script_bytes and pre_synced and main_synced:
        print(f"[=] {asar}\n    已打{label}注入（四组件均为当前版本），跳过")
        return True

    # 锚点核实：三处定位全部唯一才动手
    if idx_bytes.count(b"</body>") != 1:
        print(f"[!] {asar}\n    index.html 的 </body> 出现 {idx_bytes.count(b'</body>')} 次（期望 1），拒绝盲改")
        return False
    pre_m = PULLER_PRELOAD_ANCHOR.findall(pre_blob or b"")
    main_m = PULLER_MAIN_ANCHOR.findall(main_blob or b"")
    if len(pre_m) != 1 or len(main_m) != 1:
        print(f"[!] {asar}\n    锚点异常：preload 命中 {len(pre_m)} 次、main 命中 {len(main_m)} 次（各期望 1），"
              f"版本结构可能已变，拒绝盲改\n    preload 锚点: {PULLER_PRELOAD_ANCHOR.pattern}\n"
              f"    main 锚点: {PULLER_MAIN_ANCHOR.pattern}")
        return False

    # 逐组件更新：仅写入与现行实现不一致的组件
    rec = dict(saved or {})
    overwrite: dict[str, bytes] = {}
    if cur_script != script_bytes:
        overwrite[spec["script_entry"]] = script_bytes
    if not idx_tagged:
        overwrite[TPS_INDEX_PATH] = idx_bytes.replace(b"</body>", spec["tag"].encode() + b"\n</body>", 1)
        rec.setdefault("index_original_b64", base64.b64encode(idx_bytes).decode())
    if not pre_synced:
        if pre_clean is None:
            print(f"[!] {asar}\n    preload 已注入但形态不符（旧版/被改过），无法安全更新，拒绝"
                  f"（先 --revert 或重装 ZCode）")
            return False
        anchor = PULLER_PRELOAD_ANCHOR.search(pre_clean).end()
        overwrite[PULLER_PRELOAD_PATH] = (pre_clean[:anchor]
                                          + spec["preload_block"](pre_m[0].decode())
                                          + pre_clean[anchor:])
        rec.setdefault("preload_original_b64", base64.b64encode(pre_clean).decode())
    if not main_synced:
        if main_clean is None:
            print(f"[!] {asar}\n    main 已注入但形态不符（旧版/被改过），无法安全更新，拒绝"
                  f"（先 --revert 或重装 ZCode）")
            return False
        anchor = PULLER_MAIN_ANCHOR.search(main_clean).start()
        overwrite[PULLER_MAIN_PATH] = (main_clean[:anchor]
                                       + spec["main_block"](main_m[0].decode())
                                       + main_clean[anchor:])
        rec.setdefault("main_original_b64", base64.b64encode(main_clean).decode())

    if dry_run:
        print(f"[~] {asar}\n    将写入组件: {'+'.join(sorted(overwrite)) or '（无变化）'}")
        return True

    if _ensure_backup(bak, asar, version) is None:
        return False

    try:
        new_size = _repack_asar(asar, overwrite, set())
    except OSError as e:
        print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
        return False
    _mark_backup_patched(bak, asar)
    rec.update({
        "asar_size": new_size,
        "index_path": TPS_INDEX_PATH,
        "script_entry": spec["script_entry"],
        "preload_path": PULLER_PRELOAD_PATH,
        "main_path": PULLER_MAIN_PATH,
    })
    side.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    _refresh_chart_sidecar(asar)
    done = "+".join(k for k, v in (("renderer", True), ("index", TPS_INDEX_PATH in overwrite),
                                   ("preload", PULLER_PRELOAD_PATH in overwrite),
                                   ("main", PULLER_MAIN_PATH in overwrite)) if v)
    print(f"[+] {asar}\n    {label}注入完成（{done}，{src_path.name} {len(script_bytes):,} 字节）\n"
          f"    原件备份: {bak.name} | 记录: {side.name}")
    return True


def process_model_puller(asar: Path, check_only: bool, revert: bool, puller_src: Path | None, *,
                         dry_run: bool = False, version: str | None = None) -> bool:
    """模型拉取按钮（设置页「⚡️ 自动拉取模型」）。"""
    return _process_ipc_patch(asar, check_only, revert, puller_src, PULLER_SPEC,
                              dry_run=dry_run, version=version)


def process_enhance_prompt(asar: Path, check_only: bool, revert: bool, enhance_src: Path | None, *,
                           dry_run: bool = False, version: str | None = None) -> bool:
    """增强提示词（输入框「增强提示词」按钮，用当前选中的模型润色草稿）。"""
    return _process_ipc_patch(asar, check_only, revert, enhance_src, ENHANCE_SPEC,
                              dry_run=dry_run, version=version)


# ---------------------------------------------------------------- 品牌名替换 / 窗口 ID 修复
# 这两项的共同点：都是「按上下文定位一段字节 → 替换成另一段」，长度可能变化。
# 因此不能走用量图那种同长度原地覆盖，必须整包重打包（_repack_asar 会重排 offset、
# 重算 integrity、流式搬运未改动条目）。判据与还原记录沿用 sidecar 机制。

def _walk_script_entries(header: dict):
    """产出 (路径, entry) 且只含脚本类文件（名字补丁只在脚本里找）。"""
    for path, ent in _asar_walk_entries(header):
        if Path(path).suffix.lower() in SCRIPT_EXTS:
            yield path, ent


def _find_display_name_spans(raw: bytes, data_start: int, header: dict):
    """定位「显示名兜底字面量」，返回 [(路径, 文件内偏移, 长度, 字面量), ...]。

    多级兜底（压缩器可能重排 / 拆分表达式）：
      1. displayName … username … `字面量`     （主特征）
      2. username … displayName … `字面量`     （反向顺序）
      3. 已知品牌字面量出现在 displayName/username 附近
      4. 全包唯一的品牌字面量（标签被移到独立 i18n 文件时）
    头像首字母兜底（`Z`)[0]?.toUpperCase()）必须排除，否则会把头像字母改掉。
    """
    ents = {}
    for path, ent in _walk_script_entries(header):
        ents[path] = (data_start + int(ent["offset"]), int(ent["size"]))

    def _scan(pattern, allow_initial=False):
        hits = []
        for path, (off, size) in ents.items():
            blob = raw[off:off + size]
            for m in pattern.finditer(blob):
                lit_start, lit_end = m.start(2), m.end(2)
                if not allow_initial and RE_NAME_INITIAL_TAIL.match(blob, m.end()):
                    continue          # 头像首字母，不是显示名
                hits.append((path, lit_start, lit_end - lit_start, bytes(m.group(2))))
        return hits

    for pattern in (RE_NAME_PRIMARY, RE_NAME_PRIMARY_REV):
        hits = _scan(pattern)
        if hits:
            return hits

    # 3) 表达式被拆开/换了变量名：在 displayName/username 附近找品牌字面量
    brand_alt = b"|".join(re.escape(b.encode("utf-8")) for b in DEFAULT_BRANDS)
    near = re.compile(
        rb"(?:displayName|username)[\s\S]{0,320}?"
        rb"(?:\|\||\?\?)\s*([`\"'])(" + brand_alt + rb")\1"
    )
    hits = _scan(near, allow_initial=True)
    if hits:
        return hits

    # 4) 最后手段：全包中唯一的品牌字面量
    brand_pat = re.compile(
        rb"([`\"'])(" + brand_alt + rb")\1"
    )
    hits = _scan(brand_pat, allow_initial=True)
    literals = {h[3] for h in hits}
    if len(literals) == 1:
        return hits
    return []


def _describe_current_literal(spans) -> str:
    """把当前命中的字面量汇总成一句可读文本（用于 --check 报告）。

    用户经常问「现在界面到底是什么名字」——只报「已是目标内容 / 待写入」
    答不了这个问题，而直接读 asar 又太麻烦。这里把命中的原文一并给出。
    """
    try:
        vals = sorted({lit.decode("utf-8", "replace") for _p, _o, _l, lit in spans})
    except Exception:
        return ""
    if not vals:
        return ""
    if len(vals) == 1:
        return vals[0]
    return "、".join(vals[:5]) + ("…" if len(vals) > 5 else "")


def _apply_span_replacements(blob: bytes, spans) -> bytes:
    """按偏移倒序替换（倒序保证前面的偏移不被后面的长度变化影响）。"""
    out = bytearray(blob)
    for start, length, new in sorted(spans, key=lambda s: s[0], reverse=True):
        out[start:start + length] = new
    return bytes(out)


def _process_asar_text_patch(asar: Path, check_only: bool, revert: bool, *,
                             label: str, side_suffix: str,
                             find_spans, make_replacement,
                             absent_ok: bool = False,
                             dry_run: bool = False) -> bool:
    """「按上下文定位 → 替换文本」的通用链路（品牌名 / 窗口 ID 修复共用）。

    find_spans(raw, data_start, header) -> [(路径, 偏移, 长度, 原字面量), ...]
    make_replacement(原字面量) -> bytes      （新内容；长度可不同）
    absent_ok=True 表示「一个都没找到 = 目标状态已达成」而不是失败
    （缺陷修复类：上游自己修掉之后，这里就不该再报错）。

    写入走 _repack_asar：它会重排 offset、重算 integrity、原子替换，
    这样长度变化也不会破坏 asar 结构（用量图那种同长度覆盖不适用）。
    原始条目字节记进 sidecar，便于精确还原。
    """
    side = asar.with_name(asar.name + side_suffix)

    try:
        asar_size = asar.stat().st_size
        raw, header, data_start = _asar_header_raw(asar)
    except (OSError, ValueError) as e:
        print(f"[!] {asar}\n    无法读取：{e}")
        return False

    if revert:
        # ★ 这里**不能**按 asar_size 过滤 sidecar：本补丁会让条目长度变化，
        #   重打包后 asar 总大小必然与打补丁前不同。用大小做指纹会把记录全部作废，
        #   表现为「有备份却还原不了」。改按路径 + 当前 header 是否仍有该条目来判断。
        saved = _load_sidecar(side)
        live_paths = {p for p, _ in _asar_walk_entries(header)}
        had_records = bool(saved)
        saved = [r for r in saved if r.get("path") in live_paths]
        if not saved:
            cur = _describe_current_literal(_find_display_name_spans(raw, data_start, header)) \
                if side_suffix == ".name-patch.json" else ""
            if had_records:
                # 记录里的文件在当前版本已不存在（客户端升级换了哈希文件名）→ 记录失效，
                # 此时当前值不是客户端原值，不能误称「即客户端原样」。
                print(f"[.] {asar}\n    {label}: 没有可用的 sidecar 备份"
                      f"（旧版本的记录已失效，重打一次补丁会按当前版本重建）"
                      + (f"（当前值：{cur}）" if cur else ""))
            else:
                print(f"[.] {asar}\n    {label}: 没有可用的 sidecar 备份，跳过"
                      + (f"（当前值：{cur}，即客户端原样）" if cur else ""))
            return True
        if dry_run:
            print(f"[~] {asar}\n    {label}: 将还原 {len(saved)} 个文件")
            return True
        if check_only:
            # --check 是只读的：这里必须拦住，否则「体检」会真的改写 asar
            cur = _describe_current_literal(_find_display_name_spans(raw, data_start, header)) \
                if side_suffix == ".name-patch.json" else ""
            print(f"    [ ] {_short(asar)} | {label}: 待还原 {len(saved)} 个文件"
                  + (f"（当前值：{cur}）" if cur else ""))
            return True
        overwrite = {r["path"]: base64.b64decode(r["original_b64"]) for r in saved}
        _repack_asar(asar, overwrite, set())
        side.unlink(missing_ok=True)
        print(f"[+] {asar}\n    {label}: 已还原 {len(overwrite)} 个文件")
        return True

    spans = find_spans(raw, data_start, header)
    if not spans:
        if absent_ok:
            print(f"    [=] {_short(asar)} | {label}: 目标不存在（已修复/无需处理）")
            return True
        print(f"    [!] {asar}\n    {label}: 未定位到目标（结构可能已变），拒绝盲改")
        return False

    by_path: dict[str, list] = {}
    for path, off, length, lit in spans:
        ent = _asar_find_entry(header, path)
        if ent is None:
            continue
        by_path.setdefault(path, []).append((off, length, make_replacement(lit)))

    overwrite: dict[str, bytes] = {}
    for path, repls in by_path.items():
        ent = _asar_find_entry(header, path)
        blob = _asar_entry_bytes(raw, data_start, ent)
        new_blob = _apply_span_replacements(blob, repls)
        if new_blob != blob:
            overwrite[path] = new_blob

    # 已经全部是目标内容 → 幂等跳过（但补 sidecar，保证还能还原）
    if not overwrite:
        cur = _describe_current_literal(spans)
        print(f"    [=] {_short(asar)} | {label}: 已是目标内容，跳过"
              + (f"（当前值：{cur}）" if cur else ""))
        return True

    if check_only:
        cur = _describe_current_literal(spans)
        for path in overwrite:
            print(f"    [ ] {_short(path)} | {label}: 待写入"
                  + (f"（当前值：{cur}）" if cur else ""))
        return True

    if dry_run:
        print(f"[~] {asar}\n    {label}: 将重打包 {len(overwrite)} 个文件")
        return True

    # sidecar 记录「改之前的原始字节」，首次创建；但如果旧记录里的文件在当前版本已不存在
    # （客户端升级换了哈希文件名），继续沿用会让 --revert 永远还原不了 —— 此时按当前版本重建。
    saved_records = []
    if side.is_file():
        try:
            saved_records = _load_sidecar(side)
        except Exception:
            saved_records = []
    live_paths = {p for p, _ in _asar_walk_entries(header)}
    need_rebuild = (not side.is_file() or not saved_records
                    or any(r.get("path") not in live_paths for r in saved_records))
    if need_rebuild:
        records = []
        for path in overwrite:
            ent = _asar_find_entry(header, path)
            records.append({
                "path": path,
                "asar_size": asar_size,
                "original_b64": base64.b64encode(
                    _asar_entry_bytes(raw, data_start, ent)).decode("ascii"),
            })
        side.write_text(json.dumps({"patches": records}, ensure_ascii=False),
                        encoding="utf-8")
        if saved_records:
            print(f"    [·] 旧 sidecar 记录已失效（升级后路径变化），已按当前版本重建")

    _repack_asar(asar, overwrite, set())
    print(f"[+] {asar}\n    {label}: 已写入 {len(overwrite)} 个文件（备份 {side.name}）")
    return True


def _short(p: str | Path) -> str:
    return str(p).replace("\\", "/").split("/")[-1]


def process_display_name(asar: Path, check_only: bool, revert: bool, *,
                         name: str | None = None,
                         dry_run: bool = False) -> bool:
    """把渲染层的显示名兜底字面量换成 name。

    **name=None 等价于「强制写回 ZCodium」**：
    用户跑 `/zcode-patch-setdisplayname` 不带参数时，期望就是看到 `ZCodium`，
    而不是「恢复 asar 里原本的字面量」——后者由发行版决定，本机 ZCodium 1.0.2
    实际是 `Bludoge`，还原出来仍不是用户要的 ZCodium。

    `revert=True` 仍走 sidecar 还原（回到打补丁前的字节），
    这是给「精确撤销」用的，与无参语义不同。
    """
    if name is None and not revert:
        # 无参 = 强制写回 ZCodium（不依赖 sidecar / 发行版原值）
        name = DEFAULT_DISPLAY_TARGET

    if name is None:
        # 仅 revert 路径会到这里：从 sidecar 还原原始字节。
        # ⚠️ 必须把 check_only/dry_run 原样传下去：否则 `--check` 会真的去写盘。
        return _process_asar_text_patch(
            asar, check_only, True,
            label="品牌名替换（还原）",
            side_suffix=".name-patch.json",
            find_spans=lambda raw, ds, h: _find_display_name_spans(raw, ds, h),
            make_replacement=lambda _old: b"",       # 还原分支不会用到
            dry_run=dry_run)

    def find(raw, data_start, header):
        return _find_display_name_spans(raw, data_start, header)

    def repl(_old: bytes) -> bytes:
        return name.encode("utf-8")

    return _process_asar_text_patch(
        asar, check_only, revert,
        # 还原时不要显示「→ 名字」：那个名字对还原没有意义（原文来自 sidecar）
        label=("品牌名替换（还原）" if revert
               else f"品牌名替换 → {name}"),
        side_suffix=".name-patch.json",
        find_spans=find, make_replacement=repl, dry_run=dry_run)


# ---------------------------------------------------------------- 更新下载镜像
# 客户端自带完整更新链路：electron-updater + generic provider，检测读 `<feed>/latest.yml`，
# 下载/安装交给 electron-updater。这里在 out/main/index.js（主进程 bundle，ESM）上做三件事：
#
#   ① feed 基址改写：`https://github.com/<owner>/<repo>/releases/latest/download/`
#      → `<镜像前缀>https://github.com/<owner>/<repo>/releases/latest/download/`
#      这条常量是 updater 的兜底 feed（启动参数 --zcode-update-feed-url / 环境变量
#      ZCODE_UPDATE_FEED_URL 仍是更高优先级的官方覆盖入口，不动它）。
#      latest.yml 里的下载项是**相对路径**（实测 `url: ZCodium-1.19.0-win-x64.exe`），
#      electron-updater 用 `new URL(relative, baseUrl)` 解析，因此改基址即可让
#      latest.yml、安装包、.blockmap 全部走镜像，不必逐个改写。
#
#   ② 多线程分块下载器（0.6.45 新增）：接管 electron-updater 的安装包下载
#      （httpExecutor.download），每次下载前对全部内置镜像并发测速，选最快的可用镜像，
#      用 16~32 个连接做 Range 分块下载（分块原位写入临时文件后原子替换），测速/下载失败
#      自动切换下一个镜像，全部失败抛出带逐镜像原因的明确错误。同时关闭差分下载
#      （disableDifferentialDownload = true）：差分下载器是单连接串行 Range 请求，
#      实测只有 10~20KB/s，是「下了一点很慢」的根因。下载器代码在
#      zcode-update-downloader.js，注入时作为标记块的一部分写进 main bundle 末尾。
#
#   ③ 下载失败提示：客户端把错误原样透传给界面（message 取 exception.message），
#      于是用户只看到一句 "net::ERR_..."。补丁在 `message` 取值处包一层，
#      附加镜像专属提示（重试 / 手动升级地址），不改变既有错误文案与状态机。
#
# 镜像列表统一来自 github_download.GITHUB_MIRRORS（5 个内置镜像的唯一配置源）；
# 连接数默认 DEFAULT_CONNECTIONS，可用 --connections 覆盖（16~32，超界夹紧）。
#
# 为什么用「注入语句 + 标记定界」而不是同长度字节替换：
#   feed 常量前后长度不同（加前缀），且以后可能换镜像地址——重打包级链路
#   （_repack_asar 重排 offset + 重算 integrity）本来就是本框架处理变长改写的标准做法，
#   幂等判定与精确还原也随之复用（sidecar 记原始字节）。

UPDATE_MIRROR_BLOCK = "zcode-update-mirror"

#: 默认镜像前缀：`<镜像前缀><原始 HTTPS 地址>` 即代理地址（gh-proxy 的 URL 形式）。
#: 可用 --mirror 换成任意同形态的反代（例如自建 `https://proxy.example.com/`）。
DEFAULT_UPDATE_MIRROR = "https://gh-proxy.com/"

#: 内置镜像列表（统一配置源在 github_download.GITHUB_MIRRORS）。
UPDATE_MIRRORS = tuple(
    {"name": str(m["name"]), "url": str(m["url"])} for m in _ghdl.GITHUB_MIRRORS)
DEFAULT_UPDATE_CONNECTIONS = int(_ghdl.DEFAULT_CONNECTIONS)
MIN_UPDATE_CONNECTIONS = int(_ghdl.MIN_CONNECTIONS)
MAX_UPDATE_CONNECTIONS = int(_ghdl.MAX_CONNECTIONS)
#: 下载器模板（与 zcode_patcher.py 同目录；注入时替换 __ZP_UPDATER__ / __ZP_LOGGER__）
UPDATE_DOWNLOADER_TEMPLATE = "zcode-update-downloader.js"

#: 官方发行仓库的 releases 下载基址（兜底 feed）。只匹配 releases/latest/download 这一形态，
#: 其它 GitHub 链接（issue、官网、页面地址）一律不动。
UPDATE_FEED_RE = re.compile(
    rb'"(https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/releases/latest/download/)"')
#: 已经被镜像包过一层的形态，用于幂等判定与「换镜像地址」的重写。
UPDATE_MIRRORED_RE = re.compile(
    rb'"(https://[A-Za-z0-9.-]+(?::\d+)?/)(https://github\.com/[A-Za-z0-9_.-]+/'
    rb'[A-Za-z0-9_.-]+/releases/latest/download/)"')
#: 主 bundle 里 autoUpdater 的别名：`var{autoUpdater:Ie}=Ik` → Ie（压缩器改名后仍能定位）。
UPDATE_UPDATER_RE = re.compile(rb'autoUpdater\s*:\s*([A-Za-z_$][\w$]*)')
#: 主进程 logger 的别名：`var b={debug:...,info:...}`（压缩器改名后按字面量 info 方法定位）。
UPDATE_LOGGER_RE = re.compile(
    rb'(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*\{\s*debug\s*:\s*i\(\(\.\.\.')

#: 下载失败提示的注入点：updater 的错误归一化 `function lo(t,e){let r=<expr>,`。
#:
#: ⚠️ 这里**必须**带 updater 专属前缀，不能只认 `let X=<var> instanceof Error?...`：
#: 1.19.0 里那个惯用式在 9 个完全不同的错误路径都出现（日志 zip 导出、open-external、
#: MCP 保存、web-remote-control 的 platform/workspace bridge…），只认惯用式会命中 9 处，
#: 落盘自检「提示包裹恰好 1 处」不通过 → 补丁被拒绝写入，看护每次退出都重试并失败，
#: 还会连带触发一轮「退出 → 失败 → 自动重启」（0.6.42 实测踩过）。
#:
#: 前缀分两段，各自独立选，保证跨版本仍能定位：
#:   ① `function <别名>(t,e){` —— 压缩器重命名不影响，函数签名形态稳定；
#:   ② 紧邻的 `let ... instanceof Error?....message:String(...)` 错误归一化。
#: 两段之间用 `\([^)]{0,40}\)` 之类的窄通配，容忍参数名/形态的小漂移，但不跨语句。
#: 分组：1=函数签名 2=`let 名=` 3=变量名 4=惯用式 5=收尾符号
UPDATE_HINT_ANCHOR = re.compile(
    rb'(function [\w$]+\([\w$]+,[\w$]+\)\{)'
    rb'(let [\w$]+=)([\w$]+)( instanceof Error\?\3\.message:String\(\3\))([,;)])')
#: 已包过的形态（幂等判定 + 还原时摘掉包裹）。
#: 分组：1=函数签名 2=`let 名=` 3=`__zpUpdateHint(` 4=变量名 5=惯用式 6=`)` 7=收尾符号
UPDATE_HINT_WRAPPED = re.compile(
    rb'(function [\w$]+\([\w$]+,[\w$]+\)\{)'
    rb'(let [\w$]+=)(__zpUpdateHint\()([\w$]+)'
    rb'( instanceof Error\?\4\.message:String\(\4\))(\))([,;)])')
#: 手动升级地址（客户端 macOS 分支与「未找到可安装更新」文案用的同一个 URL）。
DEFAULT_RELEASE_PAGE = "https://github.com/ZCodium-project/ZCodium/releases/latest"


def _update_downloader_js(updater_alias: str = "Ie", logger_alias: str = "b") -> str:
    """读取多线程下载器模板，并代入客户端里 autoUpdater / logger 的实际别名。"""
    tpl_path = Path(__file__).resolve().parent / UPDATE_DOWNLOADER_TEMPLATE
    text = tpl_path.read_text(encoding="utf-8")
    text = re.sub(r"\b__ZP_UPDATER__\b", updater_alias, text)
    text = re.sub(r"\b__ZP_LOGGER__\b", logger_alias, text)
    return text


def _detect_updater_alias(blob: bytes) -> str:
    """从 main bundle 里定位 autoUpdater 的压缩别名（`var{autoUpdater:Ie}=Ik`）。"""
    m = UPDATE_UPDATER_RE.search(blob or b"")
    return m.group(1).decode("ascii") if m else "Ie"


def _detect_logger_alias(blob: bytes) -> str:
    """从 main bundle 里定位主进程 logger 的压缩别名（`var b={debug:i((...`）。"""
    m = UPDATE_LOGGER_RE.search(blob or b"")
    return m.group(1).decode("ascii") if m else "b"


def _update_mirrors(mirror: str | None, target_mirror: str) -> list[dict]:
    """候选镜像列表：默认用统一配置里的全部内置镜像；显式 --mirror 时只用它。"""
    if mirror is not None and str(mirror).strip():
        return [{"name": "custom", "url": target_mirror}]
    return [dict(m) for m in UPDATE_MIRRORS]


def _normalize_connections(value) -> int:
    """连接数规范到 16~32：空值用默认值，超界夹紧，非整数报错。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_UPDATE_CONNECTIONS
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"连接数必须是整数：{value!r}")
    return max(MIN_UPDATE_CONNECTIONS, min(MAX_UPDATE_CONNECTIONS, n))


def _update_mirror_block(mirror: str, *, mirrors: list[dict] | None = None,
                         connections: int | None = None,
                         updater_alias: str = "Ie",
                         logger_alias: str = "b") -> bytes:
    """生成注入块：镜像/连接数常量 + 失败提示函数 + 多线程分块下载器。

    追加在 main bundle **末尾**（不插进任何既有语句中间）。函数声明在模块顶层会被提升，
    因此前面已有的代码在运行期调用它时它一定已定义；`const` 只被该函数体引用，
    届时也早已初始化。mirror 已做合法性校验（见 _normalize_mirror）。
    """
    m = json.dumps(mirror, ensure_ascii=False)
    page = json.dumps(DEFAULT_RELEASE_PAGE, ensure_ascii=False)
    mirror_list = mirrors if mirrors is not None else _update_mirrors(None, mirror)
    ms = json.dumps(mirror_list, ensure_ascii=False)
    conn = int(connections if connections is not None
               else DEFAULT_UPDATE_CONNECTIONS)
    downloader = _update_downloader_js(updater_alias, logger_alias)
    # 前导 `\n;` 必须在**标记块内部**：它既是与前一语句的安全分隔（bundle 末尾可能不是
    # 分号结尾），也保证摘除本块时把它一起带走——否则每次还原都会留下一个多余的空语句，
    # 幂等重建与精确还原都会失配（实测踩过）。
    body = f'''
;const __ZP_MIRROR__={m};
const __ZP_MIRRORS__={ms};
const __ZP_CONNECTIONS__={conn};
const __ZP_RELEASE_PAGE__={page};
function __zpUpdateHint(v){{
try{{
if(typeof v!=="string"||!v)return v;
if(v.indexOf("镜像")>=0)return v;
if(!/download|ERR_|ECONN|ETIMEDOUT|EAI_AGAIN|socket|network|aborted|timeout/i.test(v))return v;
return v+"（本次更新经镜像下载；若仍失败可重试，或手动到 "+__ZP_RELEASE_PAGE__+" 下载安装包）";
}}catch(_){{}}
return v;
}}
{downloader}
'''.encode()
    return _wrap_block(UPDATE_MIRROR_BLOCK, body)


def _feed_to_mirror(blob: bytes, mirror: str) -> bytes:
    """把 GitHub 原始 feed 字面量包上镜像前缀（已是镜像形态的先剥前缀，避免套娃）。"""
    def _one(match: re.Match) -> bytes:
        return b'"' + mirror.encode() + match.group(1) + b'"'

    return UPDATE_FEED_RE.sub(_one, _feed_to_direct(blob))


def _feed_to_direct(blob: bytes) -> bytes:
    """把带镜像前缀的 feed 字面量还原成 GitHub 原始地址。"""
    return UPDATE_MIRRORED_RE.sub(lambda m: b'"' + m.group(2) + b'"', blob)


def _hint_wrap(blob: bytes) -> bytes:
    """给 updater 的错误归一化表达式包一层提示增强（已包过则原样返回）。"""
    if UPDATE_HINT_WRAPPED.search(blob) is not None:
        return blob

    def _one(match: re.Match) -> bytes:
        # 1=函数签名 2=`let 名=` 3=变量名 4=惯用式 5=收尾符号
        return (match.group(1) + match.group(2) + b"__zpUpdateHint("
                + match.group(3) + match.group(4) + b")" + match.group(5))

    return UPDATE_HINT_ANCHOR.sub(_one, blob)


def _hint_unwrap(blob: bytes) -> bytes:
    """摘掉提示增强的外层包裹，恢复原始表达式。"""
    # 1=函数签名 2=`let 名=` 3=`__zpUpdateHint(` 4=变量名 5=惯用式 6=`)` 7=收尾符号
    return UPDATE_HINT_WRAPPED.sub(
        lambda m: m.group(1) + m.group(2) + m.group(4) + m.group(5) + m.group(7), blob)


def _normalize_mirror(mirror: str | None) -> str:
    """校验并规范化镜像前缀：必须是 http(s) URL，且以 `/` 结尾。

    非 http(s)、含空白/引号、或解析不出主机名时抛 ValueError —— 这类值写进 asar 会
    让整段注入在运行时抛错（feed 换不成还算轻的，最坏是更新模块初始化失败）。
    """
    raw = (mirror or DEFAULT_UPDATE_MIRROR).strip()
    if not raw:
        raw = DEFAULT_UPDATE_MIRROR
    if any(ch in raw for ch in " \t\r\n\"'`\\"):
        raise ValueError(f"镜像地址含非法字符：{raw!r}")
    if not re.match(r"^https?://[^/]+", raw, re.I):
        raise ValueError(f"镜像地址必须是 http(s) URL：{raw!r}")
    return raw if raw.endswith("/") else raw + "/"


def _update_mirror_state(blob: bytes | None, mirror: str, *,
                         mirrors: list[dict] | None = None,
                         connections: int | None = None,
                         updater_alias: str = "Ie",
                         logger_alias: str = "b"):
    """判定注入状态，返回 (has_block, synced, clean, direct_count)。

    has_block    —— 标记块存在（说明本补丁写过）
    synced       —— 块逐字节等于当前期望内容，且没有残留的 GitHub 原始 feed
    clean        —— 摘掉本块后的内容（保留其它补丁的改动；供还原/重新组装用）
    direct_count —— 仍指向 GitHub 原始地址的 feed 条数
    """
    if blob is None:
        return False, False, None, 0
    want = _update_mirror_block(mirror, mirrors=mirrors, connections=connections,
                                updater_alias=updater_alias, logger_alias=logger_alias)
    span = _block_span(blob, UPDATE_MIRROR_BLOCK)
    clean = None
    if span is not None:
        clean = blob[:span[0]] + blob[span[1]:]
    has_block = span is not None
    rest = clean if clean is not None else blob
    direct_count = len(UPDATE_FEED_RE.findall(rest))
    synced = has_block and blob[span[0]:span[1]] == want and direct_count == 0
    return has_block, synced, clean, direct_count


def _process_update_mirror(asar: Path, check_only: bool, revert: bool, *,
                           mirror: str | None = None,
                           connections: int | None = None,
                           dry_run: bool = False, version: str | None = None) -> bool:
    """更新下载镜像（--update-mirror）：feed 基址换镜像 + 多线程分块下载 + 下载失败提示。

    复用客户端自带的 electron-updater 链路：
      * feed 基址：GitHub releases 原始地址 → `<镜像前缀><原始地址>`
      * 多线程下载：接管 httpExecutor.download，测速选最快镜像 + 16~32 连接分块下载，
        失败自动切换镜像；同时关闭单连接串行的差分下载
      * 失败提示：错误归一化表达式外包一层，附加「可重试 / 手动下载」说明
    """
    label = "更新下载镜像"
    side = asar.with_name(asar.name + ".update-mirror-patch.json")
    bak = asar.with_name(asar.name + ".update-mirror.bak")
    try:
        target_mirror = _normalize_mirror(mirror)
        target_connections = _normalize_connections(connections)
    except ValueError as e:
        print(f"[!] {e}")
        return False

    try:
        asar_size = asar.stat().st_size
        raw, header, data_start = _asar_header_raw(asar)
    except (OSError, ValueError) as e:
        print(f"[!] {asar}\n    无法读取：{e}")
        return False

    ent = _asar_find_entry(header, PULLER_MAIN_PATH)
    if ent is None:
        print(f"[!] {asar}\n    未找到 {PULLER_MAIN_PATH}，版本结构可能已变，跳过")
        return False
    main_blob = _asar_entry_bytes(raw, data_start, ent)
    target_mirrors = _update_mirrors(mirror, target_mirror)
    updater_alias = _detect_updater_alias(main_blob)
    logger_alias = _detect_logger_alias(main_blob)
    has_block, synced, clean, direct_count = _update_mirror_state(
        main_blob, target_mirror, mirrors=target_mirrors,
        connections=target_connections, updater_alias=updater_alias,
        logger_alias=logger_alias)
    hint_ok = (UPDATE_HINT_ANCHOR.search(main_blob) is not None
               or UPDATE_HINT_WRAPPED.search(main_blob) is not None)

    saved = None
    if side.is_file():
        try:
            rec = json.loads(side.read_text(encoding="utf-8"))
            if rec.get("asar_size") == asar_size:
                saved = rec
        except Exception:
            saved = None

    # 当前实际生效的镜像前缀（--check 报告用）
    cur_mirror = None
    m = UPDATE_MIRRORED_RE.search(main_blob)
    if m is not None:
        cur_mirror = (m.group(1) + m.group(2)).decode()

    if check_only:
        back = f"sidecar: {'有' if saved else '无'} | 备份: {'有' if bak.is_file() else '无'}"
        extra = (f"候选镜像: {len(target_mirrors)} 个 | 连接数: {target_connections} | "
                 f"失败提示: {'有' if hint_ok else '无'}")
        if synced:
            print(f"[*] {asar}\n    {label}: 已打 | 镜像: {cur_mirror or target_mirror} | "
                  f"{extra} | {back}")
        elif has_block or cur_mirror:
            print(f"[*] {asar}\n    {label}: 已打（含旧版组件，重跑可自动更新）| "
                  f"镜像: {cur_mirror or '未知'} → 期望 {target_mirror} | "
                  f"{extra} | {back}")
        elif direct_count:
            print(f"[*] {asar}\n    {label}: 未打 | feed 仍指向 GitHub 原始地址"
                  f"（{direct_count} 处）| 目标镜像: {target_mirror} | {extra} | {back}")
        else:
            print(f"[*] {asar}\n    {label}: 未打（未定位到更新 feed，客户端结构可能已变）| {back}")
        return True

    if revert:
        if not has_block and saved is None:
            print(f"[.] {asar}\n    未打{label}，跳过")
            return True
        if dry_run:
            print(f"[~] {asar}\n    将还原{label}（摘除注入块 + 摘掉提示包裹 + feed 回到 GitHub 原始地址）")
            return True
        # 外科手术式还原：按标记块摘除 + 摘掉提示包裹 + 剥掉镜像前缀，
        # 不动其它补丁对同一文件的改动；块缺失（被手工改过）时退回 sidecar 原始字节。
        restored = None
        if clean is not None:
            restored = _feed_to_direct(_hint_unwrap(clean))
        elif saved and saved.get("main_original_b64"):
            restored = base64.b64decode(saved["main_original_b64"])
        if restored is None:
            print(f"[!] {asar}\n    注入段形态不符且无可用 sidecar，拒绝还原"
                  f"（可先重装客户端）")
            return False
        if b"__zpUpdateHint(" in restored or UPDATE_MIRRORED_RE.search(restored):
            print(f"[!] {asar}\n    还原后仍残留注入痕迹，拒绝写入（可能被其它工具改过）")
            return False
        try:
            new_size = _repack_asar(asar, {PULLER_MAIN_PATH: restored}, set())
        except OSError as e:
            print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
            return False
        side.unlink(missing_ok=True)
        bak.unlink(missing_ok=True)
        _backup_meta(bak).unlink(missing_ok=True)
        _refresh_chart_sidecar(asar)
        print(f"[+] {asar}\n    已还原{label}（feed 回到 GitHub 原始地址，新大小 {new_size:,} 字节）")
        return True

    if not hint_ok:
        print(f"[!] {asar}\n    未定位到更新错误归一化锚点，版本结构可能已变，拒绝盲改\n"
              f"    锚点: {UPDATE_HINT_ANCHOR.pattern.decode()}")
        return False
    # 幂等：块已是当前期望内容且无残留直连 feed → 跳过
    # ⚠️ 必须排在「有没有 feed」之前判：打完补丁后 direct_count 本来就是 0，
    # 先判 direct_count 会把「已是最新」误报成「找不到 feed」并拒绝（实测踩过）。
    if synced:
        print(f"[=] {asar}\n    已打{label}（镜像 {target_mirror}，失败提示就位），跳过")
        return True
    # 一处 feed 都没有（既无直连也无镜像形态）= 客户端结构变了，无可改目标
    if direct_count == 0 and cur_mirror is None:
        print(f"[!] {asar}\n    未定位到 GitHub 更新 feed 字面量，版本结构可能已变，拒绝盲改\n"
              f"    锚点: {UPDATE_FEED_RE.pattern.decode()}")
        return False

    # 组装新 main bundle（可反复重跑：先归一化再改，避免套娃/重复包裹）
    #   base = 去掉本注入块后的内容（保留其它补丁的改动）
    #   → 摘掉旧的提示包裹 → feed 包镜像前缀 → 重新包提示 → 末尾追加注入块
    base = clean if clean is not None else main_blob
    normalized = _hint_unwrap(base)
    mirrored = _feed_to_mirror(normalized, target_mirror)
    hinted = _hint_wrap(mirrored)
    injected_main = hinted + _update_mirror_block(
        target_mirror, mirrors=target_mirrors, connections=target_connections,
        updater_alias=updater_alias, logger_alias=logger_alias)

    # 落盘前自检：结果必须恰好「1 处镜像 feed、0 处直连 feed、1 处提示包裹」
    problems = []
    if len(UPDATE_MIRRORED_RE.findall(injected_main)) != 1:
        problems.append(f"镜像 feed {len(UPDATE_MIRRORED_RE.findall(injected_main))} 处（期望 1）")
    if UPDATE_FEED_RE.search(injected_main) is not None:
        problems.append("仍有直连 GitHub 的 feed")
    if len(UPDATE_HINT_WRAPPED.findall(injected_main)) != 1:
        problems.append(f"提示包裹 {len(UPDATE_HINT_WRAPPED.findall(injected_main))} 处（期望 1）")
    if problems:
        print(f"[!] {asar}\n    {label}自检未通过：{'；'.join(problems)}，拒绝写入")
        return False

    if dry_run:
        print(f"[~] {asar}\n    将重打包 {PULLER_MAIN_PATH}：feed → {target_mirror} + "
              f"多线程分块下载（{len(target_mirrors)} 个候选镜像，{target_connections} 连接）"
              f" + 下载失败提示（旧 {len(main_blob):,} → 新 {len(injected_main):,} 字节）")
        return True

    if _ensure_backup(bak, asar, version) is None:
        return False

    try:
        new_size = _repack_asar(asar, {PULLER_MAIN_PATH: injected_main}, set())
    except OSError as e:
        print(f"[!] {asar}\n    文件被占用或无写入权限：{e}\n    请完全退出 ZCode 后重试")
        return False
    _mark_backup_patched(bak, asar)
    rec = dict(saved or {})
    rec.setdefault("main_path", PULLER_MAIN_PATH)
    rec.setdefault("main_original_b64", base64.b64encode(main_blob).decode())
    rec.update({"asar_size": new_size, "mirror": target_mirror,
                "mirrors": target_mirrors, "connections": target_connections})
    side.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    _refresh_chart_sidecar(asar)
    print(f"[+] {asar}\n    {label}注入完成（feed → {target_mirror}，"
          f"{len(target_mirrors)} 个候选镜像测速 + {target_connections} 连接分块下载，"
          f"含下载失败提示）\n"
          f"    原件备份: {bak.name} | 记录: {side.name}")
    return True


def process_update_mirror(asar: Path, check_only: bool, revert: bool, *,
                          mirror: str | None = None,
                          connections: int | None = None,
                          dry_run: bool = False, version: str | None = None) -> bool:
    """更新下载镜像（--update-mirror）：feed 换镜像 + 多线程分块下载 + 失败提示。"""
    return _process_update_mirror(asar, check_only, revert, mirror=mirror,
                                  connections=connections,
                                  dry_run=dry_run, version=version)


def _asar_sync_integrity(asar: Path, entry_path: str, new_bytes: bytes, *,
                         dry_run: bool = False) -> None:
    """同长度原地交换 asar 头里该条目的 integrity 记录，使记录与内容一致。
    sha256 hex 定长（64），头部长度与全部 offset 零改动，保持零重打包特性。
    实现要点：**只替换「该条目自己的 integrity 对象」那一段文本**——早期版本按哈希字符串
    全局查找替换，当同一哈希串在头部出现两次（≤4MB 文件的整文件哈希 == 唯一块哈希，或
    另一个内容完全相同的条目）时会误改到别的条目，此处改为整对象唯一定位。"""
    with open(asar, "rb") as f:
        head = f.read(16)
        json_len = struct.unpack("<I", head[12:16])[0]
        f.seek(16)
        hdr = f.read(json_len)
    ent = _asar_find_entry(json.loads(hdr.decode("utf-8")), entry_path)
    itg = (ent or {}).get("integrity")
    if not itg:
        return
    new_itg = _asar_integrity(new_bytes)
    if itg == new_itg:
        return
    if len(itg.get("blocks") or []) != len(new_itg["blocks"]):
        print(f"    [!] {entry_path} 的分块数变化，跳过 integrity 同步")
        return
    old_text = json.dumps(itg, separators=(",", ":")).encode()
    new_text = json.dumps(new_itg, separators=(",", ":")).encode()
    if len(old_text) != len(new_text):
        print(f"    [!] {entry_path} 的 integrity 段长度变化，跳过同步")
        return

    # 定位方式①（首选）：用条目自己的 size/offset 前缀锚定，再核对紧随其后的对象文本。
    # offset 唯一，因此这对锚点在整个头部里唯一，同内容条目也不会互相误伤。
    pos = -1
    try:
        prefix = f'"size":{int(ent["size"])},"offset":"{ent["offset"]}","integrity":'.encode()
        if hdr.count(prefix) == 1:
            start = hdr.find(prefix) + len(prefix)
            if hdr[start:start + len(old_text)] == old_text:
                pos = start
    except (KeyError, TypeError, ValueError):
        pass
    # 定位方式②（兜底）：整段对象文本在头部唯一
    if pos < 0 and hdr.count(old_text) == 1:
        pos = hdr.find(old_text)
    if pos < 0:
        print(f"    [!] {entry_path} 的 integrity 段无法唯一定位，跳过同步（内容已改、记录未同步）")
        return
    if dry_run:
        print(f"    [~] 将同步 {entry_path} 的 integrity 记录")
        return
    with open(asar, "r+b") as f:
        f.seek(16 + pos)
        f.write(new_text)


def _pad_display(text: str, width: int) -> str:
    """按终端显示宽度补齐（中日韩字符占两列），让汇总表对齐。"""
    w = sum(2 if ord(ch) > 0x2E7F else 1 for ch in text)
    return text + " " * max(1, width - w)


def prune_artifacts(asars: list[Path], deep: bool, dry_run: bool = False) -> int:
    """清理补丁产物，返回回收的字节数。

    默认只删「确定没用的」：`.stale-*` 归档（升级前的旧版本整包）、`*.tps-tmp` / `*.tmp` 残留。
    `--deep` 连当前 `.bak`、sidecar 与配置备份一起删 —— **之后将无法还原**，需要重打才有记录。
    只删本工具自己命名的文件，不碰目录里其它任何东西。"""
    targets: list[Path] = []

    def collect(folder: Path, patterns) -> None:
        if not folder.is_dir():
            return
        for pat in patterns:
            targets.extend(p for p in folder.glob(pat) if p.is_file())

    for asar in asars:
        folder = asar.parent
        collect(folder, (f"{asar.name}*.stale-*", f"{asar.name}*.tps-tmp", f"{asar.name}.*.tmp"))
        if deep:
            collect(folder, (f"{asar.name}*.bak", f"{asar.name}*.bak.meta.json",
                             f"{asar.name}*-patch.json"))
        # 内核备份与档位配置备份（若存在）
        collect(folder / "glm", ("zcode.cjs.bak", "zcode.cjs.bak.meta.json"))
        if deep:
            collect(folder / "glm", ("zcode.cjs.bak.stale-*",))

    if deep:
        # puller 的 CLI 版写的是 ~/.zcode（或 ~/.zcodium）/v2 下的备份，一并清理
        home = Path.home()
        for name in ("zcode", "zcodium"):
            v2 = home / name / "v2"
            if v2.is_dir():
                collect(v2, ("config.json.puller-bak",
                             "provider_config.json.puller-bak", "provider_config.json.tmp"))

    targets = sorted(set(targets))
    if not targets:
        print("[.] 没有可清理的补丁产物")
        return 0

    total = sum(p.stat().st_size for p in targets)
    print(f"[*] {'将' if dry_run else ''}清理 {len(targets)} 个文件，共 {total / 1048576:.1f} MB：")
    for p in targets:
        print(f"      {p.name:<44} {p.stat().st_size / 1048576:>9.1f} MB")
    if deep:
        print("    [!] --deep 已包含当前备份与 sidecar：清理后将无法用 --revert 还原，需重打才有记录")
    if dry_run:
        print("    （--dry-run 未删除）")
        return 0

    freed = 0
    for p in targets:
        try:
            size = p.stat().st_size
            p.unlink()
            freed += size
        except OSError as e:
            print(f"    [!] 删除失败 {p.name}: {e}")
    print(f"[+] 已清理，回收 {freed / 1048576:.1f} MB")
    return freed


def _resolve_asars(target: str | None) -> list[Path]:
    asars = []
    for cjs in resolve_target(target):
        asar = cjs.parent.parent / "app.asar"   # resources/glm/zcode.cjs -> resources/app.asar
        if asar.is_file() and asar not in asars:
            asars.append(asar)
    if not asars:
        raise SystemExit("[!] 未找到 app.asar")
    return asars


def _pid_commandline(pid: str) -> "str | None":
    """POSIX：返回进程完整命令行；进程已消失/查询失败返回 None。"""
    try:
        r = subprocess.run(["ps", "-o", "command=", "-p", pid],
                           capture_output=True, timeout=5, **no_window_kwargs())
        if r.returncode != 0:
            return None
        return r.stdout.decode(errors="replace").strip()
    except Exception:
        return None


def _pgrep_hits_are_alive(pids: "list[str]", cmdline_of=None) -> bool:
    """对 pgrep -f ZCode 命中的 PID 逐个核对命令行，排除 crashpad 后判应用是否存活。

    ★ 为什么必须逐个核对（2026-09-24 macOS 实测）：ZCode 每次退出都会泄漏一个
    chrome_crashpad_handler（ppid=1 的崩溃报告进程，命令行仍含 ZCode.app 路径），
    pgrep -f ZCode 因此永远非零——退出后看护等不到「退出」，重打包级补丁永远写不
    进去。本机曾堆积 3.9.1 / 3.10.1 时代的多个泄漏进程，应用本体早已不在。应用真正
    存活时主进程 / ZCode Helper 必然在列且非 crashpad，不受此排除影响。
    cmdline_of 返回 None（进程在 pgrep 与 ps 之间消失）按已退出处理。
    """
    cmdline_of = cmdline_of or _pid_commandline
    for pid in pids:
        cmd = cmdline_of(pid)
        if cmd is None or "chrome_crashpad_handler" in cmd:
            continue          # 已消失的 / crashpad 僵尸：不代表应用存活
        return True
    return False


def zcode_running() -> bool:
    """客户端是否在运行（打补丁前预检：运行中会锁住 app.asar，配置也可能被回写覆盖）。

    同时识别 ZCode.exe 与 ZCodium.exe —— 只看前者会让 ZCodium 用户绕过预检，
    在客户端运行时写 asar（重打包期间被读走会得到半成品）。
    """
    try:
        if os.name == "nt":
            # 用 bytes 检索：tasklist 输出是 GBK，text=True 会在读线程抛 UnicodeDecodeError
            out = subprocess.run(["tasklist"], capture_output=True, timeout=15,
                                 **no_window_kwargs()).stdout or b""
            return any(p.encode("ascii", "ignore") in out for p in PROCESS_NAMES)
        r = subprocess.run(["pgrep", "-f", "|".join(Path(p).stem for p in PROCESS_NAMES)],
                           capture_output=True, timeout=10)  # no-window-ok: 只在 POSIX 分支执行
        if r.returncode != 0:
            return False
        pids = r.stdout.decode(errors="replace").split()
        return _pgrep_hits_are_alive(pids)
    except Exception:
        return False


def main() -> int:
    safe_stdio()          # 输出被重定向时 cp936 会编不出 ✓/✗，先把这条路封死
    ap = argparse.ArgumentParser(
        description="ZCodium / ZCode 客户端补丁工具：用量页去截断 + 模型弹窗加宽 + TPS 统计栏"
                    " + 思考滑条 + 模型拉取按钮 + 增强提示词 + 品牌名替换（自动探测安装位置）")
    ap.add_argument("target", nargs="?", help="可选：安装根目录或 zcode.cjs 路径；缺省自动探测全部")
    mode_g = ap.add_mutually_exclusive_group()
    mode_g.add_argument("--check", action="store_true", help="只检查状态，不修改")
    mode_g.add_argument("--revert", action="store_true", help="从备份还原")
    ap.add_argument("--dry-run", action="store_true", help="只报告将要做的改动，不写盘")
    ap.add_argument("--force", action="store_true",
                    help="跳过备份指纹校验（备份与当前文件不是同一版本时强制继续，慎用）")
    ap.add_argument("--verbose", action="store_true", help="打印安装探测的每一步结果")
    ap.add_argument("--all", action="store_true",
                    help="对所有功能生效（等价于同时给出全部补丁参数）："
                         "`--all --check` 一条命令体检全部功能，`--all` 全部打上，"
                         "`--all --revert` 全部还原")
    ap.add_argument("--usage-chart", action="store_true",
                    help="补丁用量页：去掉趋势图 Top6 与饼图 Top5+其他模型 的截断，全部模型展示")
    ap.add_argument("--model-width", action="store_true",
                    help="加宽模型选择弹窗（含渠道子菜单）192px→320px，长模型名不再被截断")
    ap.add_argument("--tps-footer", action="store_true",
                    help="注入 TPS 统计栏：输入框下方常驻统计条（本轮指标 + 会话累计），asar 重打包级")
    ap.add_argument("--tps-src", default=None,
                    help="指定注入脚本路径（默认本目录 zcode-tps.js）")
    ap.add_argument("--thought-slider", action="store_true",
                    help="注入思考强度吸附滑条：原生「思考级别」下拉旁的拖拽刻度条，档位即时生效，asar 重打包级")
    ap.add_argument("--slider-src", default=None,
                    help="指定注入脚本路径（默认本目录 zcode-thought-slider.js）")
    ap.add_argument("--model-puller", action="store_true",
                    help="注入模型拉取按钮：设置页「自动拉取模型」，经 preload/main IPC 读写 config，asar 重打包级")
    ap.add_argument("--puller-src", default=None,
                    help="指定注入的 zcode-model-puller.js 路径（默认用本脚本同目录自带的）")
    ap.add_argument("--enhance-prompt", action="store_true",
                    help="注入「增强提示词」按钮：输入框旁一键用当前选中的模型润色草稿，asar 重打包级")
    ap.add_argument("--enhance-src", default=None,
                    help="指定注入的 zcode-enhance-prompt.js 路径（默认用本脚本同目录自带的）")
    ap.add_argument("--display-name", action="store_true",
                    help="把渲染层的显示名兜底字面量换成 --name 指定的名字；"
                         "不给出 --name 时强制写回 ZCodium")
    ap.add_argument("--update-mirror", action="store_true",
                    help="更新下载走镜像：把更新 feed 基址换成 --mirror 前缀（默认内置 5 个镜像），"
                         "并接管安装包下载为测速选优 + 多线程分块（16~32 连接），"
                         "给下载失败文案附加提示")
    ap.add_argument("--mirror", default=None,
                    help=f"配合 --update-mirror：只用这一个镜像前缀（默认使用内置 5 个镜像："
                         f"{' / '.join(m['url'] for m in UPDATE_MIRRORS)}）")
    ap.add_argument("--connections", default=None,
                    help=f"配合 --update-mirror：分块下载并发连接数 "
                         f"{MIN_UPDATE_CONNECTIONS}~{MAX_UPDATE_CONNECTIONS}"
                         f"（默认 {DEFAULT_UPDATE_CONNECTIONS}，超界自动夹紧）")
    ap.add_argument("--name", default=None,
                    help=f"配合 --display-name：目标名字（示例：{DEFAULT_DISPLAY_NAME}）。"
                         f"不给出时强制写回 ZCodium")
    ap.add_argument("--prune", action="store_true",
                    help="清理安装目录里的补丁产物（旧版本归档 / 临时文件残留）")
    ap.add_argument("--deep", action="store_true",
                    help="配合 --prune：连当前 .bak 与 sidecar 一起清（之后无法 --revert，慎用）")
    args = ap.parse_args()

    if args.all:
        _expand_all(args)

    global VERBOSE
    VERBOSE = args.verbose

    # ---------- 清理产物（不涉及打补丁，不需要预检进程） ----------
    if args.prune:
        try:
            asars = _resolve_asars(args.target)
        except SystemExit as e:
            print(e)
            return 1
        print(f"=== 清理补丁产物，目标 {len(asars)} 处安装"
              f"{'（含当前备份，清理后无法 --revert）' if args.deep else '（仅归档与临时文件）'} ===")
        try:
            prune_artifacts(asars, args.deep, dry_run=args.dry_run)
        except Exception as e:
            print(f"[!] 清理失败：{type(e).__name__}: {e}")
            return 1
        return 0

    asar_flags = any((args.usage_chart, args.model_width, args.tps_footer,
                      args.thought_slider, args.model_puller, args.enhance_prompt,
                      args.display_name, args.update_mirror))
    mode = "检查" if args.check else ("还原" if args.revert else ("预演" if args.dry_run else "打补丁"))
    fails: list[str] = []
    results: list[tuple[str, str, bool]] = []      # (补丁名, 目标, 是否成功)

    def run_step(title: str, target: Path, fn) -> None:
        """统一执行 + 记录结果：任何异常都收敛成「失败」，不把裸堆栈甩给用户。"""
        try:
            ok = bool(fn(target))
        except Exception as e:
            print(f"[!] {target}\n    执行失败：{type(e).__name__}: {e}")
            ok = False
        results.append((title, str(target), ok))
        if not ok:
            fails.append(f"{title} @ {target}")

    # ---------- 预检：运行中一律不打补丁（asar 被锁、配置会被回写） ----------
    if asar_flags and not args.check and not args.dry_run:
        if zcode_running():
            print("[!] 检测到 ZCode 正在运行 —— 打补丁/还原前请完全退出 ZCode")
            print("    运行中 app.asar 会被锁定；config.json / provider_config.json 也可能被客户端回写覆盖")
            print("    只查看状态：加 --check；预演改动：加 --dry-run")
            return 2

    if asar_flags:
        try:
            asars = _resolve_asars(args.target)
        except SystemExit as e:
            print(e)
            return 1
        version = asar_version(asars[0])
        print(f"=== 客户端版本 {version or '未知'} | 目标 {len(asars)} 处 | 模式：{mode} ===")
        # 只读模式（--check / --dry-run）不落盘，连打扫也不做，避免体检悄悄改动安装目录。
        if not args.check and not args.dry_run:
            for a in asars:
                _auto_prune_stale(a)

        steps = [
            (args.usage_chart, "用量页去截断补丁",
             lambda a: process_usage_chart(a, args.check, args.revert, dry_run=args.dry_run)),
            (args.model_width, "模型弹窗加宽补丁",
             lambda a: process_model_width(a, args.check, args.revert, dry_run=args.dry_run)),
            (args.tps_footer, "TPS 统计栏注入",
             lambda a: process_tps_footer(a, args.check, args.revert,
                                          Path(args.tps_src) if args.tps_src else None,
                                          dry_run=args.dry_run, version=version)),
            (args.thought_slider, "思考强度滑条注入",
             lambda a: process_thought_slider(a, args.check, args.revert,
                                              Path(args.slider_src) if args.slider_src else None,
                                              dry_run=args.dry_run, version=version)),
            (args.model_puller, "模型拉取按钮注入",
             lambda a: process_model_puller(a, args.check, args.revert,
                                            Path(args.puller_src) if args.puller_src else None,
                                            dry_run=args.dry_run, version=version)),
            (args.enhance_prompt, "增强提示词注入",
             lambda a: process_enhance_prompt(a, args.check, args.revert,
                                              Path(args.enhance_src) if args.enhance_src else None,
                                              dry_run=args.dry_run, version=version)),
            (args.display_name, "品牌名替换",
             lambda a: process_display_name(a, args.check, args.revert,
                                            name=args.name, dry_run=args.dry_run)),
            (args.update_mirror, "更新下载镜像",
             lambda a: process_update_mirror(a, args.check, args.revert,
                                             mirror=args.mirror,
                                             connections=args.connections,
                                             dry_run=args.dry_run, version=version)),
        ]
        for enabled, title, fn in steps:
            if not enabled:
                continue
            print(f"=== {title}，目标 {len(asars)} 处，模式：{mode} ===")
            for a in asars:
                run_step(title, a, fn)
        # 写入模式下再扫一次：本次归档产生的 .stale-*（升级重建备份时刚生成）
        # 在启动时还不存在，等下次写入才清会长期占着几百 MB。
        if not args.check and not args.dry_run and not args.revert:
            for a in asars:
                _auto_prune_stale(a)


    if results:
        print(f"\n=== 执行汇总（模式：{mode}）===")
        for title, target, ok in results:
            p_ = Path(target)
            shown = target if p_.is_dir() else p_.name
            print(f"  {ok_mark() if ok else bad_mark()} {_pad_display(title, 22)}{shown}")
        ok_n = sum(1 for *_, ok in results if ok)
        print(f"  合计 {len(results)} 项：成功 {ok_n}，失败 {len(results) - ok_n}")

    if not args.check and not args.revert and not args.dry_run:
        print("=== 提示：完全退出并重启 ZCode 后生效；升级后需重新执行本脚本 ===")

    if fails:
        print(f"\n[!] 执行完成，但有 {len(fails)} 项未成功：")
        for f in fails:
            print("    -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
