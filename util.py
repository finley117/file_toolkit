"""通用工具：大小格式化、路径判断、长路径前缀、移动/复制。

只放与具体业务无关的东西，谁都能用；业务内核在 common.py。
"""

import os
import re
import shutil

# Windows 文件属性位
ATTR_HIDDEN = 0x2
ATTR_SYSTEM = 0x4
ATTR_REPARSE = 0x400

# 系统目录一律不扫描（只拦子目录，用户手选的根目录不拦）
SKIP_DIRS = {'$recycle.bin', '$recycler', 'recycled',
             'system volume information',
             'windows', 'program files', 'program files (x86)',
             'programdata', 'recovery', 'boot', 'efi', 'perflogs',
             'config.msi', '$winreagent', '$sysreset', 'windows.old',
             'msocache', 'documents and settings'}

# 快捷方式：内容同样是“指向别处”，和链接一样一律不处理
_SKIP_EXT = (".lnk",)
_PROGRESS_EVERY = 500      # 单个目录内每这么多个文件补一次进度回调


def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


def has_attr(st, flag):
    attr = getattr(st, "st_file_attributes", None)
    return bool(attr is not None and attr & flag)


_RESERVED_RE = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)


def is_reserved_name(name):
    """Windows 保留名（CON / NUL / COM1…）；带扩展名也算。"""
    return bool(_RESERVED_RE.match(name or ""))


def norm_path(p):
    return os.path.normcase(os.path.abspath(p))


def paths_overlap(a, b):
    try:
        common = os.path.commonpath([norm_path(a), norm_path(b)])
    except ValueError:
        return False
    return common in (norm_path(a), norm_path(b))


def is_drive_root(path):
    p = os.path.abspath(path).rstrip("\\/")
    return len(p) <= 2 or p.endswith(":")


def unique_path(folder, name):
    target = os.path.join(folder, name)
    if not os.path.exists(long_path(target)):
        return target
    stem, ext = os.path.splitext(name)
    i = 2
    while True:
        cand = os.path.join(folder, f"{stem} ({i}){ext}")
        if not os.path.exists(long_path(cand)):
            return cand
        i += 1


def long_path(path):
    """Windows 长路径前缀；非 Windows 平台原样返回，短路径也原样返回。"""
    if os.name != "nt":
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if len(p) < 240:
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def scan_files(root, recursive=True, min_bytes=0, skip_hidden=False,
               cancel=None, on_progress=None, on_error=None, stats=None,
               on_skip=None):
    """深度优先遍历目录，逐个产出普通文件：(路径, 文件名, 层级, stat)。

    只负责“遍历 + 目录级跳过”，不做业务判断：
    - 自动加长路径前缀；读不了的目录计入 stats，不中断
    - 跳过符号链接 / 目录联接点 / .lnk（一律不处理）
    - 跳过系统目录（按名字黑名单，只拦子目录）；隐藏目录照常进
    - recursive=False 只扫一层（层级恒为 0）
    - skip_hidden：跳过带隐藏/系统属性的**文件**（目录不受影响）
    - cancel：threading.Event，置位后尽快停下
    - on_progress(已发现文件数, 当前目录)：每处理完一个目录、或目录内每 500 个文件回调
    - on_error(目录, 异常)：读不了的目录，交给调用方决定要不要记日志
    - on_skip(路径, 原因)：每个被跳过的条目回调一次，供调用方导出明细
    - stats：传入的字典，累计各类跳过数（目录无法访问 / 读取失败 / 链接/联接点 /
      系统目录 / 非普通文件 / 快捷方式 / 隐藏/系统 / 小于阈值）
    """
    stats = stats if stats is not None else {}

    def bump(key, path=None):
        stats[key] = stats.get(key, 0) + 1
        if on_skip is not None and path is not None:
            on_skip(path, key)

    def stopped():
        return cancel is not None and cancel.is_set()

    stack = [(os.path.abspath(root), 0)]
    found = 0
    while stack:
        if stopped():
            return
        cur, depth = stack.pop()
        try:
            with os.scandir(long_path(cur)) as it:
                entries = list(it)
        except OSError as e:
            bump("目录无法访问", cur)
            if on_error is not None:
                on_error(cur, e)
            continue
        for entry in entries:
            if stopped():
                return
            full = os.path.join(cur, entry.name)
            try:
                st = entry.stat(follow_symlinks=False)
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                bump("读取失败", full)
                continue
            if has_attr(st, ATTR_REPARSE):
                bump("链接/联接点", full)
                continue
            if is_dir:
                if not recursive:
                    continue
                if entry.name.lower() in SKIP_DIRS:
                    bump("系统目录", full)
                    continue
                # 用未加前缀的目录拼路径：前缀只用于本次 scandir，不能漏进结果
                stack.append((full, depth + 1))
                continue
            if not is_file:
                bump("非普通文件", full)
                continue
            if entry.name.lower().endswith(_SKIP_EXT):
                bump("快捷方式", full)
                continue
            if skip_hidden and (has_attr(st, ATTR_HIDDEN) or has_attr(st, ATTR_SYSTEM)):
                bump("隐藏/系统", full)
                continue
            if st.st_size < min_bytes:
                bump("小于阈值", full)
                continue
            found += 1
            yield full, entry.name, depth, st
            if on_progress is not None and found % _PROGRESS_EVERY == 0:
                on_progress(found, cur)
        if on_progress is not None:
            on_progress(found, cur)


def _discard(path):
    """删掉本次写入目标端的残留。

    只在确认目标原本不存在之后才调用，所以删的一定是自己刚写的那份。
    注意：“原本不存在”是进入搬运函数时判断的；若另一个实例恰好在检查与写入之间
    建了同名文件，这里会把它删掉。两个实例同时操作同一目录才会碰到，未加锁处理。
    """
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.lexists(path):
            os.remove(path)
    except OSError:
        pass


def transfer(src, dst, mode="move"):
    """移动或复制一个文件，返回 (ok, 错误说明)。

    ok=False 时源文件一定还在原处，本次写到目标端的半个文件也已被清掉；
    目标已存在时不会覆盖。
    """
    src_p, dst_p = long_path(src), long_path(dst)
    try:
        if not os.path.exists(src_p):
            return False, "源文件已不存在"
        if os.path.exists(dst_p):
            return False, "目标已存在同名项"
    except OSError as e:
        return False, str(e)
    try:
        if mode == "copy":
            shutil.copy2(src_p, dst_p)
        else:
            shutil.move(src_p, dst_p)
        return True, ""
    except OSError as e:
        _discard(dst_p)
        return False, str(e)
