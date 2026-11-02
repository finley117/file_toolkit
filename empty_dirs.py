"""垃圾清理页的清理逻辑：扫描空文件夹与小文件，并把它们移到回收目录。

只做“扫描 + 移动”，不做真删除：
- 空目录：没有任何文件、子目录也都为空（连锁，子目录排在父目录前面）
- 小文件：小于给定字节数的文件；隐藏 / 系统文件会标记出来，由界面决定默认勾不勾
- 系统目录、联接点 / 符号链接、隐藏目录一律跳过
"""

import os

from util import (ATTR_HIDDEN, ATTR_REPARSE, ATTR_SYSTEM, SKIP_DIRS, has_attr,
                  long_path, transfer, unique_path)


def _bump(stats, key):
    stats[key] = stats.get(key, 0) + 1


def is_thumb_name(name):
    """缩略图缓存（Thumbs.db / thumb.db / thumbcache_xxx …）。

    只看文件名里带不带 thumb（不区分大小写），不看大小——这类文件往往不小，
    按“小于 N KB”是扫不到的，所以单独列出来交给用户判断。
    """
    return "thumb" in os.path.splitext(name)[0].lower()


def scan_junk(root, min_bytes, cancel=None, stats=None, on_progress=None):
    """扫出空文件夹与小文件，返回 (条目列表, 统计)。

    条目是 {"kind": "dir"/"file", "path", "size", "hidden"}；
    目录一定排在它的父目录前面，按列表顺序移动即可。
    """
    stats = stats if stats is not None else {}
    root = os.path.abspath(root)
    items = []
    seen = [0]

    def stopped():
        return cancel is not None and cancel.is_set()

    def walk(cur, is_root, depth=0):
        try:
            with os.scandir(long_path(cur)) as it:
                entries = list(it)
        except OSError:
            _bump(stats, "目录无法访问")
            return False
        seen[0] += 1
        if on_progress is not None and seen[0] % 200 == 0:
            on_progress(seen[0], cur, len(items))

        has_content = False
        all_sub_empty = True
        for entry in entries:
            if stopped():
                return False
            full = os.path.join(cur, entry.name)
            try:
                st = entry.stat(follow_symlinks=False)
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                _bump(stats, "读取失败")
                has_content = True
                continue
            if has_attr(st, ATTR_REPARSE):
                _bump(stats, "链接/联接点")
                has_content = True
                continue
            if is_dir:
                if entry.name.lower() in SKIP_DIRS:
                    _bump(stats, "系统目录")
                    all_sub_empty = False
                    continue
                if has_attr(st, ATTR_HIDDEN) or has_attr(st, ATTR_SYSTEM):
                    _bump(stats, "隐藏目录")
                    all_sub_empty = False
                    continue
                if depth >= 200:
                    _bump(stats, "层级过深")
                    all_sub_empty = False
                    continue
                if not walk(full, False, depth + 1):
                    all_sub_empty = False
                continue

            has_content = True
            thumb = is_thumb_name(entry.name)
            if thumb or st.st_size < min_bytes:
                hidden = bool(has_attr(st, ATTR_HIDDEN) or has_attr(st, ATTR_SYSTEM))
                items.append({"kind": "file", "path": full, "size": st.st_size,
                              "hidden": hidden, "thumb": thumb})

        if has_content or not all_sub_empty:
            return False
        if not is_root and not stopped():
            items.append({"kind": "dir", "path": cur, "size": None, "hidden": False})
        return True

    walk(root, True)
    return items, stats


def move_items(items, files_dir, dirs_dir, cancel=None, on_progress=None):
    """把条目移动到回收目录（文件进 files_dir，空目录进 dirs_dir）。

    每个目录移动前再确认一次仍为空：勾了父目录、没勾子目录时，父目录其实不空，
    直接搬会把没勾的子目录一起带走，所以这里跳过。
    """
    for folder in (files_dir, dirs_dir):
        os.makedirs(long_path(folder), exist_ok=True)
    ok = failed = skipped = 0
    stopped = False
    records = []
    total = len(items)
    for i, it in enumerate(items, 1):
        if cancel is not None and cancel.is_set():
            stopped = True
            break
        path = it["path"]
        kind = "目录" if it["kind"] == "dir" else "文件"
        try:
            if it["kind"] == "dir":
                with os.scandir(long_path(path)) as sc:
                    if next(sc, None) is not None:
                        skipped += 1
                        records.append([kind, path, "", "跳过",
                                        "目录里还有内容（可能有未勾选的子目录）"])
                        continue
                target = unique_path(dirs_dir, os.path.basename(path))
            else:
                target = unique_path(files_dir, os.path.basename(path))
            good, why = transfer(path, target)
            if good:
                ok += 1
                records.append([kind, path, target, "成功", ""])
            else:
                failed += 1
                records.append([kind, path, target, "失败", why])
        except OSError as e:
            failed += 1
            records.append([kind, path, "", "失败", str(e)])
        if on_progress is not None and (i % 20 == 0 or i == total):
            on_progress(i, total)
    return {"ok": ok, "failed": failed, "skipped": skipped,
            "stopped": stopped, "records": records}
