"""回归测试：不启动界面，直接调用核心函数跑一遍。

用法：
    python run_tests.py

全部通过时返回 0，有失败返回 1（可用于打包前的一道闸门）。
所有测试都在系统临时目录里造文件，不碰真实素材。
"""

import copy
import datetime
import json
import os
import shutil
import struct
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import common                        # noqa: E402
import config                        # noqa: E402
import dedup_page                    # noqa: E402
import empty_dirs                    # noqa: E402
import media_db                      # noqa: E402
import media_page                    # noqa: E402
import media_scanner                 # noqa: E402
import media_query                   # noqa: E402
import photo_media                   # noqa: E402
import photo_rename                  # noqa: E402
import unique_page                   # noqa: E402
import merge_page                    # noqa: E402
from checker_page import CheckerPage  # noqa: E402
from common import (DEFAULT_ALGO, SRC_BASE, SRC_EXTRA, checker_execute,  # noqa: E402
                    checker_groups, checker_plan, compile_keyword_rule, copy_mark,
                    dedup_analyze, dedup_execute, extract_keyword, preflight, scan_rows)
from util import (is_drive_root, long_path, paths_overlap,  # noqa: E402
                  scan_files, transfer, unique_path)

PASS = 0
FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [PASS] %s" % name)
    else:
        FAIL += 1
        print("  [FAIL] %s   %s" % (name, detail))


def make(path, size=100, fill=b"x"):
    """造一个指定大小的文件：fill 决定内容，同 fill 同 size 就是完全相同的两份。"""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "wb") as f:
        f.write(fill * size)


def mark_hidden(path):
    """给文件打上 Windows 的“隐藏+系统”属性。

    注意：查重页判断隐藏/系统看的是文件属性，不是名字里带不带点——
    所以 ".hidden.txt" 这种名字在 Windows 上依然会被扫描到。
    """
    if os.name != "nt":
        return
    import ctypes
    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02 | 0x04)


# ---------------------------------------------------------------- 关键字


def test_keyword():
    print("关键字提取")
    check("默认规则 report_2024 -> REPORT2024（字母大写）",
          extract_keyword("report_2024") == "REPORT2024", extract_keyword("report_2024"))
    check("字母不足 3 位不命中", extract_keyword("ab_2024") == "",
          extract_keyword("ab_2024"))
    prog = compile_keyword_rule(r"(\d{4})")
    check("自定义正则取第一个匹配", extract_keyword("abc_2024_def", prog) == "2024")
    check("空规则等于用默认", compile_keyword_rule("  ") is None)


def test_copy_mark():
    print("副本标记")
    check("(2) 认作副本", copy_mark("a (2)") == (True, 2), copy_mark("a (2)"))
    check("copy 认作副本", copy_mark("a copy") == (True, 1), copy_mark("a copy"))
    check("普通文件名不算副本", copy_mark("a") == (False, 0))


# ---------------------------------------------------------------- 路径


def test_config_drop_dirs(tmp):
    """目录框不再记忆：旧配置里的路径读入时丢掉，其它设置照常。"""
    print("配置：不记忆目录")
    p = os.path.join(tmp, "cfg.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"checker": {"base": "D:\\old", "min_kb": 2},
                   "dedup": {"src": "D:\\a"},
                   "photo": {"source_dir": "D:\\b", "template": "{date}"}}, f)
    cfg = config.load(p)
    check("旧配置里的目录字段被丢掉",
          "base" not in cfg["checker"] and "src" not in cfg["dedup"]
          and "source_dir" not in cfg["photo"], cfg)
    check("其它设置照常保留",
          cfg["checker"]["min_kb"] == 2 and cfg["photo"]["template"] == "{date}", cfg)


def test_config_bad_file(tmp):
    """读不出来的配置要留档，不能关窗时被默认值静默覆盖。"""
    print("配置：损坏留档 / 带 BOM")
    p = os.path.join(tmp, "cfg_bad.json")
    with open(p, "w", encoding="utf-8") as f:
        f.write("{ 这不是 json")
    cfg = config.load(p)
    check("损坏的配置回默认值",
          cfg["checker"] == config._defaults()["checker"], cfg["checker"])
    check("损坏的配置被改名留档",
          not os.path.exists(p) and os.path.exists(p + ".bad"), tmp)
    check("留档时给出提示", "另存为" in config.LOAD_NOTE, config.LOAD_NOTE)

    p2 = os.path.join(tmp, "cfg_bom.json")
    with open(p2, "w", encoding="utf-8-sig") as f:
        json.dump({"checker": {"min_kb": 7}}, f)
    cfg2 = config.load(p2)
    check("带 BOM 的配置能读出来", cfg2["checker"]["min_kb"] == 7, cfg2["checker"])
    check("正常读取不留提示", config.LOAD_NOTE == "", config.LOAD_NOTE)


def test_paths():
    print("路径校验")
    check("父子目录算重叠", paths_overlap(r"D:\a", r"D:\a\b"))
    check("跨盘不算重叠", not paths_overlap(r"D:\a", r"E:\b"))
    check("相同目录算重叠", paths_overlap(r"D:\a", r"D:\a"))
    check("盘根能识别", is_drive_root("D:\\") and not is_drive_root(r"D:\a"))
    check("短路径不加前缀", long_path(r"D:\a") == r"D:\a", long_path(r"D:\a"))
    long_p = "D:\\" + "x" * 250
    check("长路径加前缀", long_path(long_p).startswith("\\\\?\\"), long_path(long_p)[:6])
    check("加前缀可重复调用", long_path(long_path(long_p)) == long_path(long_p))


# ---------------------------------------------------------------- 扫描


def test_preflight(tmp):
    """破坏性操作前的最后一道检查（R-89：目录读不了要给提示、不抛异常）。"""
    print("执行前的路径检查")
    a = os.path.join(tmp, "pre_a")
    empty = os.path.join(tmp, "pre_empty")
    b = os.path.join(tmp, "pre_b")
    os.makedirs(a, exist_ok=True)
    os.makedirs(empty, exist_ok=True)
    make(os.path.join(b, "x.txt"), 10)

    check("同一目录被拦", bool(preflight(a, [("来源", a)])))
    check("互相包含被拦", bool(preflight(a, [("来源", os.path.join(a, "sub"))])))
    check("必须为空但已有内容被拦", bool(preflight(b, [], must_be_empty=True)))
    check("空目录可以执行", preflight(empty, [], must_be_empty=True) == [],
          preflight(empty, [], must_be_empty=True))
    check("空间不足被拦", bool(preflight(a, [], need_bytes=1 << 50)))

    def boom(_p="."):
        raise PermissionError("无权限")

    orig = os.listdir
    try:
        os.listdir = boom
        problems = preflight(b, [], dst_label="待移除目录", must_be_empty=True)
    finally:
        os.listdir = orig
    check("目录读不了时给提示而不是抛异常",
          bool(problems) and "无法读取" in problems[0], problems)


def test_unique_path(tmp):
    print("不重名副本")
    folder = os.path.join(tmp, "uniqdir")
    os.makedirs(folder, exist_ok=True)
    check("没有同名时用原名",
          unique_path(folder, "a.txt") == os.path.join(folder, "a.txt"))
    make(os.path.join(folder, "a.txt"), 5)
    check("撞一次加 (2)",
          unique_path(folder, "a.txt") == os.path.join(folder, "a (2).txt"))
    make(os.path.join(folder, "a (2).txt"), 5)
    check("再撞加 (3)",
          unique_path(folder, "a.txt") == os.path.join(folder, "a (3).txt"))


def test_transfer(tmp):
    print("搬运原语")
    a = os.path.join(tmp, "tf_a.txt")
    b = os.path.join(tmp, "tf_b.txt")
    make(a, 10)
    ok, why = transfer(a, b)
    check("移动成功：源已不在、目标在",
          ok and not os.path.exists(a) and os.path.exists(b), why)

    src2 = os.path.join(tmp, "tf_c.txt")
    dst2 = os.path.join(tmp, "tf_d.txt")
    make(src2, 10)
    make(dst2, 99, fill=b"z")
    ok2, _ = transfer(src2, dst2)
    check("目标已存在时拒绝，且不动对方已有的文件",
          not ok2 and os.path.exists(src2) and os.path.getsize(dst2) == 99, ok2)

    missing = os.path.join(tmp, "tf_e.txt")
    ok3, _ = transfer(os.path.join(tmp, "tf_missing.txt"), missing)
    check("源不存在时失败，也不创建目标", not ok3 and not os.path.exists(missing), ok3)

    src3 = os.path.join(tmp, "tf_f.txt")
    dst3 = os.path.join(tmp, "tf_g.txt")
    make(src3, 20)
    ok4, why4 = transfer(src3, dst3, "copy")
    check("复制模式：两边都在", ok4 and os.path.exists(src3) and os.path.exists(dst3), why4)


def test_transfer_cross_disk_cleanup(tmp):
    """R-67：跨盘 move 是「先 copy 再删源」，中途失败时不能留半个目标、源必须还在。"""
    print("搬运：跨盘失败清残件")
    import util as _util
    src = os.path.join(tmp, "xdisk_a.txt")
    dst = os.path.join(tmp, "xdisk_b.txt")
    make(src, 40)
    src_mtime = os.path.getmtime(src)
    orig_move = _util.shutil.move

    def fake_cross_disk(s, d):
        # 模拟跨盘搬运：先写出一部分，再失败（真实 shutil.move 跨盘也会先 copy）
        with open(d, "wb") as f:
            f.write(b"half")
        raise OSError("模拟跨盘搬运失败")

    _util.shutil.move = fake_cross_disk
    try:
        ok, why = transfer(src, dst)
    finally:
        _util.shutil.move = orig_move
    check("失败时返回 False", ok is False, why)
    check("源文件仍在原处且未改动",
          os.path.exists(src) and os.path.getmtime(src) == src_mtime, why)
    check("目标端不留半个文件", not os.path.exists(dst), "dst 仍有残留")


def test_scan_skip(tmp):
    print("扫描的跳过规则")
    root = os.path.join(tmp, "scan")
    make(os.path.join(root, "keep.txt"), 2000)
    make(os.path.join(root, "sub", "inside.txt"), 2000)
    make(os.path.join(root, "too_small.txt"), 10)
    make(os.path.join(root, "a.lnk"), 2000)
    hidden = os.path.join(root, "hidden.txt")
    make(hidden, 2000)
    mark_hidden(hidden)
    rows, skipped = scan_rows(root, 1024, False, threading.Event(),
                              SRC_BASE, lambda n: None)
    names = set(os.path.basename(r["path"]) for r in rows)
    check("正常文件被纳入", "keep.txt" in names, names)
    check("子目录里的文件也纳入", "inside.txt" in names, names)
    check("小于阈值的跳过", "too_small.txt" not in names)
    check("快捷方式跳过", "a.lnk" not in names)
    check("隐藏属性文件跳过",
          "hidden.txt" not in names and skipped.get("隐藏/系统", 0) >= 1, skipped)


def test_scan_long(tmp):
    r"""超长路径：能扫到，且结果里不带 \\?\ 前缀。"""
    print("超长路径扫描")
    deep = os.path.join(tmp, "long")
    for _ in range(10):
        deep = os.path.join(deep, "d" * 30)
    os.makedirs(long_path(deep))
    with open(long_path(os.path.join(deep, "deep.txt")), "w", encoding="utf-8") as f:
        f.write("x")

    rows, _ = scan_rows(deep, 0, False, threading.Event(), SRC_BASE)
    check("超长目录里的文件能扫到", len(rows) == 1, len(rows))
    check("扫出来的路径不带长路径前缀",
          bool(rows) and not rows[0]["path"].startswith("\\\\?\\"),
          rows[0]["path"][:8] if rows else "")


def test_photo_long_path(tmp):
    """R-91：深层目录里的照片能被打开（不再一律“读取失败”）。"""
    print("深层目录读元数据")
    deep = os.path.join(tmp, "deepmeta")
    for _ in range(10):
        deep = os.path.join(deep, "p" * 30)
    os.makedirs(long_path(deep))
    p = os.path.join(deep, "a.png")
    with open(long_path(p), "wb") as f:
        f.write(b"not a png file")   # 打得开 → “非 PNG”；打不开 → “PNG 读取失败”
    meta = photo_media.read_meta(p)
    check("深层路径下的文件能被打开", meta.get("Warning") == "非 PNG", meta.get("Warning"))


def test_meta_cache(tmp):
    """R-92：读取失败不写缓存，重跑分析能重新读一次。"""
    print("元数据缓存")
    p = os.path.join(tmp, "cache.jpg")
    make(p, 10)
    orig = photo_media._read_meta_uncached
    state = {"n": 0}

    def fake(_path):
        state["n"] += 1
        return photo_media.empty_meta("读取失败" if state["n"] == 1 else "")

    photo_media._read_meta_uncached = fake
    photo_media._META_CACHE.clear()
    try:
        m1 = photo_media.read_meta(p)
        m2 = photo_media.read_meta(p)
    finally:
        photo_media._read_meta_uncached = orig
        photo_media._META_CACHE.clear()
    check("失败不缓存，第二次会重新读",
          state["n"] == 2 and m1["Warning"] == "读取失败" and m2["Warning"] == "",
          (state["n"], m1["Warning"], m2["Warning"]))


def test_meta_warning_buckets(tmp):
    """没有内嵌日期只做普通提示，不算“元数据异常”。"""
    print("元数据提示分类")
    root = os.path.join(tmp, "warnb")
    os.makedirs(root, exist_ok=True)
    p = os.path.join(root, "noexif.png")
    with open(p, "wb") as f:      # 合法 PNG 签名 + 空 IEND，没有 eXIf 块
        f.write(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x00IEND\xaeB`\x82")
    logs = []
    photo_rename.plan_renames([p], "{type}_{date}", date_basis="修改日期",
                              alternate="保留原文件名", workers=1,
                              on_log=logs.append)
    text = "\n".join(logs)
    check("无 eXIf：走“没有内嵌日期”提示，不算异常",
          "没有内嵌日期" in text and "元数据异常" not in text, text)


def test_rename_folder_case(tmp):
    """R-93：库里路径大小写与磁盘不一致时，文件夹改名也能同步。"""
    print("文件夹改名的大小写")
    dbf = os.path.join(tmp, "case.db")
    orig = media_db.db_path
    media_db.db_path = lambda: dbf
    try:
        c = media_db.conn()
        media_db.init_db(c)
        old_root = os.path.join(tmp, "Shots", "2024")
        pid = media_db.upsert_scan_path(c, "t", old_root)
        fp = os.path.join(old_root, "abc123.mp4")
        media_db.insert_files(c, pid, [(fp, "abc123", "mp4", "video", 1, 1.0)])
        c.commit()

        new_root = os.path.join(tmp, "Shots", "2025")
        media_db.rename_folder(c, old_root.lower(), new_root)   # 用小写旧路径改名
        rows = [r[0] for r in c.execute("SELECT full_path FROM files")]
        roots = [r[0] for r in c.execute("SELECT root_path FROM scan_paths")]
        c.close()
    finally:
        media_db.db_path = orig
    check("小写旧路径也能匹配并同步",
          rows == [os.path.join(new_root, "abc123.mp4")] and roots == [new_root],
          (rows, roots))


def test_media_scan(tmp):
    print("媒体扫描")
    root = os.path.join(tmp, "media")
    make(os.path.join(root, "abc123.mp4"), 10)
    make(os.path.join(root, "sub", "IMG_2024.jpg"), 10)
    make(os.path.join(root, "note.txt"), 10)
    make(os.path.join(root, "Windows", "hidden.mp4"), 10)

    got, cancelled = media_scanner.scan(root, {"video"})
    names = sorted(os.path.basename(g[0]) for g in got)
    check("只收勾选的类型", names == ["abc123.mp4"], names)
    check("系统目录里的文件不进索引", "hidden.mp4" not in names, names)
    check("没被取消时标记为否", cancelled is False, cancelled)

    got, _ = media_scanner.scan(root, {"video", "photo"})
    check("多类型一起扫", len(got) == 2, [g[0] for g in got])

    ev = threading.Event()
    ev.set()
    got, cancelled = media_scanner.scan(root, {"video"}, cancel=ev)
    check("取消后立刻返回并标记已取消",
          got == [] and cancelled is True, (got, cancelled))


def test_root_conflict():
    print("文件夹改名撞已索引根")
    roots = [r"C:\a\ABC123", r"C:\b"]
    check("同名（只差大小写）算冲突", media_page.hits_indexed_root(r"c:\A\abc123", roots))
    check("不同目录不算冲突", not media_page.hits_indexed_root(r"C:\a\ABC124", roots))


def test_scan_files(tmp):
    print("统一遍历")
    root = os.path.join(tmp, "walk")
    make(os.path.join(root, "top.txt"), 10)
    make(os.path.join(root, "sub", "deep.txt"), 10)
    make(os.path.join(root, "Windows", "win.txt"), 10)
    make(os.path.join(root, "skip.lnk"), 10)

    def collect(**kw):
        got, stats = [], {}
        for path, name, depth, st in scan_files(root, stats=stats, **kw):
            got.append((name, depth))
        return sorted(got), stats

    names, stats = collect()
    check("递归扫描带上子目录", names == [("deep.txt", 1), ("top.txt", 0)], names)
    check("系统目录不进、快捷方式跳过",
          stats.get("系统目录") == 1 and stats.get("快捷方式") == 1, stats)

    names, _ = collect(recursive=False)
    check("单层扫描不含子目录", names == [("top.txt", 0)], names)

    names, stats = collect(min_bytes=100)
    check("大小门槛生效", names == [] and stats.get("小于阈值") == 2, (names, stats))

    ev = threading.Event()
    ev.set()
    got = list(scan_files(root, cancel=ev))
    check("取消后立刻停", got == [], got)

    skips = []
    list(scan_files(root, stats={}, on_skip=lambda p, r: skips.append((r, os.path.basename(p)))))
    check("跳过明细带原因与路径",
          ("系统目录", "Windows") in skips and ("快捷方式", "skip.lnk") in skips, skips)


# ---------------------------------------------------------------- 关键字页


def test_junk_scan(tmp):
    print("清理：扫描空文件夹与小文件")
    root = os.path.join(tmp, "junk")
    os.makedirs(os.path.join(root, "a", "b", "c"))
    os.makedirs(os.path.join(root, "keep"))
    make(os.path.join(root, "keep", "big.bin"), 2000)
    make(os.path.join(root, "small.txt"), 10)
    make(os.path.join(root, "sub", "tiny.txt"), 10)
    make(os.path.join(root, "sub", "large.txt"), 5000)
    make(os.path.join(root, "Thumbs.db"), 5000)        # 缩略图缓存：大于阈值也要列出来
    hidden = os.path.join(root, "hidden.cfg")
    make(hidden, 5)
    mark_hidden(hidden)

    items, stats = empty_dirs.scan_junk(root, 1024)
    dirs = [os.path.relpath(i["path"], root) for i in items if i["kind"] == "dir"]
    files = sorted(os.path.basename(i["path"]) for i in items
                   if i["kind"] == "file" and not i.get("thumb"))
    thumbs = sorted(os.path.basename(i["path"]) for i in items if i.get("thumb"))
    check("三层空目录从深到浅排好",
          dirs == [os.path.join("a", "b", "c"), os.path.join("a", "b"), "a"], dirs)
    check("只列小于阈值的文件（缩略图另算）",
          files == ["hidden.cfg", "small.txt", "tiny.txt"], files)
    check("缩略图缓存不看大小，单独列出", thumbs == ["Thumbs.db"], thumbs)
    hid = [i for i in items if i["path"] == hidden]
    check("隐藏文件被标记出来", bool(hid) and hid[0]["hidden"] is True, hid)
    check("有内容的目录不算空",
          not any(d.startswith("keep") or d == "sub" for d in dirs), dirs)


def test_junk_move(tmp):
    print("清理：移动到回收目录")
    root = os.path.join(tmp, "junk2")
    os.makedirs(os.path.join(root, "a", "b"))
    make(os.path.join(root, "x.tmp"), 5)
    items, _ = empty_dirs.scan_junk(root, 1024)
    rec = os.path.join(tmp, "recycle")
    files_dir, dirs_dir = os.path.join(rec, "files"), os.path.join(rec, "dirs")
    res = empty_dirs.move_items(items, files_dir, dirs_dir)
    check("文件与空目录都移走了",
          res["ok"] == 3 and not os.path.exists(os.path.join(root, "x.tmp"))
          and not os.path.isdir(os.path.join(root, "a"))
          and os.path.isfile(os.path.join(files_dir, "x.tmp"))
          and os.path.isdir(os.path.join(dirs_dir, "b")), res)
    check("根目录保留", os.path.isdir(root))

    root2 = os.path.join(tmp, "junk2b")
    os.makedirs(os.path.join(root2, "s1"))
    os.makedirs(os.path.join(root2, "s2"))
    make(os.path.join(root2, "s1", "dup.tmp"), 5)
    make(os.path.join(root2, "s2", "dup.tmp"), 5)
    items2, _ = empty_dirs.scan_junk(root2, 1024)
    files_dir2, dirs_dir2 = os.path.join(tmp, "recycle2", "files"), os.path.join(tmp, "recycle2", "dirs")
    empty_dirs.move_items(items2, files_dir2, dirs_dir2)
    names = sorted(os.listdir(files_dir2))
    check("同名文件加序号，不覆盖", names == ["dup (2).tmp", "dup.tmp"], names)

    root3 = os.path.join(tmp, "junk2c")
    os.makedirs(os.path.join(root3, "p", "q"))
    items3, _ = empty_dirs.scan_junk(root3, 1024)
    parent = [i for i in items3 if os.path.basename(i["path"]) == "p"][0]
    res3 = empty_dirs.move_items([parent], os.path.join(tmp, "recycle3", "files"),
                                 os.path.join(tmp, "recycle3", "dirs"))
    check("父目录还有未勾选的子目录时跳过",
          res3["skipped"] == 1 and os.path.isdir(os.path.join(root3, "p", "q")), res3)


def test_unique_extra(tmp):
    print("找不重复：内容比对 + 拷贝")
    base = os.path.join(tmp, "uniq_base")
    extra = os.path.join(tmp, "uniq_extra")
    make(os.path.join(base, "keep_a.jpg"), 100, fill=b"A")
    make(os.path.join(base, "keep_b.jpg"), 200, fill=b"B")
    make(os.path.join(extra, "copy_a.jpg"), 100, fill=b"A")     # 同内容不同名 → 重复
    make(os.path.join(extra, "keep_a.jpg"), 100, fill=b"Z")     # 同名不同内容 → 独有
    make(os.path.join(extra, "small.jpg"), 50, fill=b"S")       # 大小没出现过 → 独有
    make(os.path.join(extra, "copy_b.jpg"), 200, fill=b"B")     # 重复

    stop = threading.Event()
    base_rows, _ = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)
    extra_rows, _ = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)
    items, counts = unique_page.find_unique(base_rows, extra_rows, extra, 2, stop,
                                        DEFAULT_ALGO, lambda d, t: None)
    rels = [i["rel"] for i in items]
    check("按内容判独有：同名不同内容、大小没出现过都算独有",
          rels == ["keep_a.jpg", "small.jpg"], rels)
    check("相同内容的不同文件算重复",
          counts["dup"] == 2 and counts["unknown"] == 0, counts)

    dst = os.path.join(tmp, "uniq_out")
    res = unique_page.copy_unique(items, dst, stop, lambda d, t: None)
    check("拷贝成功且保留相对路径",
          res["ok"] == 2 and os.path.isfile(os.path.join(dst, "keep_a.jpg"))
          and os.path.isfile(os.path.join(dst, "small.jpg")), res)
    check("源目录文件仍在（拷贝不是移动）",
          os.path.isfile(os.path.join(extra, "keep_a.jpg")), None)
    check("清单写在输出目录同级",
          bool(res["manifest"]) and os.path.dirname(res["manifest"]) == tmp
          and os.path.basename(res["manifest"]) == "uniq_out_清单.txt", res["manifest"])

    res2 = unique_page.copy_unique(items, dst, stop, lambda d, t: None)
    check("目标已存在时跳过、不覆盖", res2["ok"] == 0 and res2["skip"] == 2, res2)

    # 主目录同尺寸的那份读不出来：不能判独有，记“无法判断”
    base2 = os.path.join(tmp, "uniq2_base")
    extra2 = os.path.join(tmp, "uniq2_extra")
    make(os.path.join(base2, "bad.jpg"), 300, fill=b"Q")
    make(os.path.join(extra2, "x.jpg"), 300, fill=b"R")
    orig = common.digest_file

    def fake(path, algo, stop_ev):
        if os.path.basename(path) == "bad.jpg":
            raise OSError("模拟读失败")
        return orig(path, algo, stop_ev)

    common.digest_file = fake
    try:
        b2, _ = scan_rows(base2, 0, False, stop, SRC_BASE, lambda n: None)
        e2, _ = scan_rows(extra2, 0, False, stop, SRC_EXTRA, lambda n: None)
        _, c2 = unique_page.find_unique(b2, e2, extra2, 2, stop, DEFAULT_ALGO, lambda d, t: None)
    finally:
        common.digest_file = orig
    check("主目录同尺寸文件读失败 → 判无法判断",
          c2["unknown"] == 1 and c2["unique"] == 0, c2)


def test_merge_plan(tmp):
    print("子目录合并：计划")
    root = os.path.join(tmp, "mg")
    make(os.path.join(root, "top.txt"), 10)
    make(os.path.join(root, "a", "x.jpg"), 10)
    make(os.path.join(root, "a", "top.txt"), 20)
    make(os.path.join(root, "b", "x.jpg"), 30)
    items, stats = merge_page.plan_merge(root, False)
    by_rel = {i["rel"]: i["target"] for i in items}
    check("只列子目录里的文件", stats["total"] == 3 and len(items) == 3, stats)
    check("与顶层同名 → _001",
          by_rel[os.path.join("a", "top.txt")] == "top_001.txt", by_rel)
    check("两个子目录同名 → 第二个 _001",
          by_rel[os.path.join("b", "x.jpg")] == "x_001.jpg", by_rel)
    check("不冲突的保持原名",
          by_rel[os.path.join("a", "x.jpg")] == "x.jpg", by_rel)

    hid = os.path.join(root, "c", "hidden.txt")
    make(hid, 5)
    mark_hidden(hid)
    items2, _ = merge_page.plan_merge(root, False)
    check("默认跳过隐藏/系统文件",
          all("hidden.txt" not in i["rel"] for i in items2), None)
    items3, _ = merge_page.plan_merge(root, True)
    check("勾选后包含隐藏文件",
          any("hidden.txt" in i["rel"] for i in items3), None)


def test_merge_execute(tmp):
    print("子目录合并：执行")
    root = os.path.join(tmp, "mg2")
    make(os.path.join(root, "top.txt"), 10)
    make(os.path.join(root, "a", "x.jpg"), 10)
    make(os.path.join(root, "a", "top.txt"), 20)
    make(os.path.join(root, "b", "x.jpg"), 30)
    items, _ = merge_page.plan_merge(root, False)
    res = merge_page.execute_merge(items, root, threading.Event(), lambda d, t: None)
    names = sorted(f for f in os.listdir(root) if os.path.isfile(os.path.join(root, f)))
    check("文件都移到顶层并按 _001 改名",
          res["ok"] == 3
          and names == ["top.txt", "top_001.txt", "x.jpg", "x_001.jpg"], (res, names))
    check("空子目录保留",
          os.path.isdir(os.path.join(root, "a"))
          and os.listdir(os.path.join(root, "a")) == [], None)


def test_checker_fast(tmp):
    print("查重清理：快速 hash 分组")
    base = os.path.join(tmp, "cf_base")
    extra = os.path.join(tmp, "cf_extra")
    head = b"H" * common.SAMPLE

    def w(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    w(os.path.join(base, "a1.jpg"), head + b"A" * 100)
    w(os.path.join(extra, "a2.jpg"), head + b"A" * 100)     # 与 a1 完全相同
    w(os.path.join(base, "b1.jpg"), head + b"B" * 100)
    w(os.path.join(extra, "b2.jpg"), head + b"C" * 100)     # 同尺寸、不同内容
    w(os.path.join(base, "d1.jpg"), head + b"D" * 100)
    w(os.path.join(extra, "d2.jpg"), head + b"E" * 100)     # 同尺寸、不同内容

    stop = threading.Event()
    b = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)[0]
    e = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)[0]
    rows = b + e

    def run(fast):
        r = copy.deepcopy(rows)
        calls = [0]
        orig = common.digest_file

        def spy(path, algo, stop_ev):
            calls[0] += 1
            return orig(path, algo, stop_ev)

        common.digest_file = spy
        try:
            groups = common.checker_groups(
                r, 2, threading.Event(), DEFAULT_ALGO, False, lambda d, t: None,
                fast=fast, sample_cache={})
        finally:
            common.digest_file = orig
        return groups, calls[0]

    normal, n_calls = run(False)
    fast, f_calls = run(True)

    def summary(gs):
        return sorted((len(g["members"]), g["size"]) for g in gs)

    check("快速 hash 与全量的分组结果一致", summary(fast) == summary(normal),
          (summary(fast), summary(normal)))
    check("快速 hash 不算全文哈希",
          n_calls == 6 and f_calls == 0, (n_calls, f_calls))


def test_unique_fast(tmp):
    print("找不重复：快速 hash")
    base = os.path.join(tmp, "uf_base")
    extra = os.path.join(tmp, "uf_extra")
    head = b"H" * common.SAMPLE

    def w(path, data, mtime=None):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if mtime is not None:
            os.utime(long_path(path), (mtime, mtime))

    w(os.path.join(base, "a.jpg"), head + b"A" * 100)          # 头同、尾不同
    w(os.path.join(extra, "b.jpg"), head + b"B" * 100)
    w(os.path.join(base, "same.jpg"), b"S" * 200, mtime=1600000000)      # 内容同、时间同
    w(os.path.join(extra, "same_copy.jpg"), b"S" * 200, mtime=1600000000)
    w(os.path.join(base, "late.jpg"), b"L" * 200, mtime=1600000000)      # 内容同、时间不同
    w(os.path.join(extra, "late_copy.jpg"), b"L" * 200, mtime=1700000000)

    stop = threading.Event()
    b = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)[0]
    e = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)[0]

    orig = common.digest_file
    calls = []

    def spy(path, algo, stop_ev):
        calls.append(os.path.basename(path))
        return orig(path, algo, stop_ev)

    common.digest_file = spy
    try:
        stat = {}
        items, counts = unique_page.find_unique_fast(
            b, e, extra, 2, stop, lambda d, t: None, stat=stat)
    finally:
        common.digest_file = orig

    check("快速 hash：头尾不同 → 判独有",
          [i["rel"] for i in items] == ["b.jpg"], [i["rel"] for i in items])
    check("快速 hash：采样相同即判重（不看时间、不读全文）",
          stat.get("采样判重") == 2 and not calls, (stat, calls))
    check("快速 hash：统计正确",
          counts == {"unique": 1, "dup": 2, "unknown": 0}, counts)


def test_unique_fast_middle(tmp):
    print("找不重复：快速 hash 的中段差异")
    base = os.path.join(tmp, "um_base")
    extra = os.path.join(tmp, "um_extra")
    head = b"H" * common.SAMPLE
    tail = b"T" * common.SAMPLE

    def w(path, middle, mtime):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(head + middle + tail)
        os.utime(path, (mtime, mtime))

    w(os.path.join(base, "m.jpg"), b"A" * 100, 1600000000)
    w(os.path.join(base, "m2.jpg"), b"C" * 100, 1600000000)     # 同头部，m 的“对照”
    w(os.path.join(extra, "m_copy.jpg"), b"B" * 100, 1700000000)  # 头尾同、中间不同

    stop = threading.Event()
    b = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)[0]
    e = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)[0]

    orig = common.digest_file
    calls = []

    def spy(path, algo, stop_ev):
        calls.append(os.path.basename(path))
        return orig(path, algo, stop_ev)

    common.digest_file = spy
    try:
        items, counts = unique_page.find_unique_fast(
            b, e, extra, 2, stop, lambda d, t: None)
    finally:
        common.digest_file = orig

    # 这是采样模式的已知取舍：只看头尾，中段不同也会判成重复
    check("头尾相同、中段不同 → 采样判重复（已知取舍）",
          counts["dup"] == 1 and counts["unique"] == 0 and not items, counts)
    check("头尾相同、中段不同 → 不读全文",
          not calls, calls)


def test_unique_fast_unknown(tmp):
    print("找不重复：快速 hash 的无法判断")
    base = os.path.join(tmp, "uk_base")
    extra = os.path.join(tmp, "uk_extra")
    # 主目录这份“读不出来”，次目录同尺寸的文件不能判独有
    make(os.path.join(base, "bad.jpg"), 300)
    make(os.path.join(extra, "x.jpg"), 300, fill=b"X")

    stop = threading.Event()
    b = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)[0]
    e = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)[0]

    orig = common.make_sample

    def fake(path, size):
        if os.path.basename(path) == "bad.jpg":
            raise OSError("模拟读失败")
        return orig(path, size)

    common.make_sample = fake
    try:
        items, counts = unique_page.find_unique_fast(
            b, e, extra, 2, stop, lambda d, t: None)
    finally:
        common.make_sample = orig

    check("主目录同尺寸采样失败 → 判无法判断",
          counts["unknown"] == 1 and counts["unique"] == 0 and not items, counts)


def test_unique_cache(tmp):
    print("找不重复：指纹缓存")
    base = os.path.join(tmp, "uc_base")
    extra = os.path.join(tmp, "uc_extra")
    make(os.path.join(base, "a.jpg"), 100, fill=b"A")
    make(os.path.join(extra, "a.jpg"), 100, fill=b"Z")
    make(os.path.join(extra, "b.jpg"), 100, fill=b"A")        # 与主目录同内容

    stop = threading.Event()
    bc, ec = {}, {}
    b1 = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)[0]
    e1 = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)[0]
    items1, c1 = unique_page.find_unique(b1, e1, extra, 2, stop, DEFAULT_ALGO,
                                         lambda d, t: None, base_cache=bc, extra_cache=ec)
    check("第一次算完两边都有缓存", bool(bc) and bool(ec), (len(bc), len(ec)))

    orig = common.digest_file

    def boom(*a, **k):
        raise AssertionError("缓存未命中，重新读盘了")

    common.digest_file = boom
    try:
        b2 = scan_rows(base, 0, False, stop, SRC_BASE, lambda n: None)[0]
        e2 = scan_rows(extra, 0, False, stop, SRC_EXTRA, lambda n: None)[0]
        items2, c2 = unique_page.find_unique(b2, e2, extra, 2, stop, DEFAULT_ALGO,
                                             lambda d, t: None,
                                             base_cache=bc, extra_cache=ec)
    finally:
        common.digest_file = orig
    check("第二次全部命中缓存、结果一致",
          [i["rel"] for i in items2] == [i["rel"] for i in items1] and c2 == c1,
          (c2, c1))


def test_scan_errors(tmp):
    print("遍历：目录读不了")
    stats, errs = {}, []
    missing = os.path.join(tmp, "no_such_dir")
    got = list(scan_files(missing, stats=stats,
                          on_error=lambda p, e: errs.append(p)))
    check("不存在的目录不产出条目、计数并回调",
          got == [] and stats.get("目录无法访问") == 1 and errs == [missing],
          (stats, errs))


def test_dedup(tmp):
    print("关键字页：分析 + 移动")
    src = os.path.join(tmp, "dsrc")
    make(os.path.join(src, "report_2024_a.txt"), 500)
    make(os.path.join(src, "report_2024_a (2).txt"), 500)
    make(os.path.join(src, "random.txt"), 500, fill=b"y")   # 同大小但内容不同
    dst, quar = os.path.join(tmp, "out"), os.path.join(tmp, "dup")
    r = dedup_analyze(src, dst, quar, 2, 0, "最早优先", DEFAULT_ALGO, "",
                         on_log=lambda m: None)
    check("三类计数正确", r["counts"] == {"移动": 1, "隔离": 1, "不动": 1}, r["counts"])
    res = dedup_execute(r["rows"], dst, quar, on_log=lambda m: None)
    check("移动 2 个且无失败", res["moved"] == 2 and res["failed"] == 0, res)
    check("命中文件进了目标目录", os.listdir(dst) == ["report_2024_a.txt"], os.listdir(dst))
    check("副本进了 hash 目录",
          os.listdir(quar) == ["report_2024_a (2).txt"], os.listdir(quar))
    check("源目录只剩无关文件", os.listdir(src) == ["random.txt"], os.listdir(src))

    check("空目录保持空，不会被转成当前目录", dedup_page.absolute_path("") == "")
    check("手填的相对路径转成完整路径",
          dedup_page.absolute_path("out") == os.path.abspath("out"),
          dedup_page.absolute_path("out"))


# ---------------------------------------------------------------- 查重页


def test_checker(tmp):
    print("查重页：分组 + 移除")
    src = os.path.join(tmp, "csrc")
    make(os.path.join(src, "a.txt"), 800)
    make(os.path.join(src, "b.txt"), 800)
    make(os.path.join(src, "c.txt"), 900)
    stop = threading.Event()
    rows, _ = scan_rows(src, 0, False, stop, SRC_BASE, lambda n: None)
    groups = checker_groups(rows, 2, stop, DEFAULT_ALGO, False, lambda d, t: None)
    check("找到 1 组重复", len(groups) == 1, len(groups))
    if groups:
        kept = sum(1 for m in groups[0]["members"] if m["kept"])
        drop = sum(1 for m in groups[0]["members"] if m["deletable"])
        check("1 个保留、1 个待移除", kept == 1 and drop == 1, (kept, drop))
        out = os.path.join(tmp, "moved")
        res = checker_execute(checker_plan(groups), out, stop,
                                 lambda d, t: None, DEFAULT_ALGO, False)
        check("移除 1 个且无失败", res["ok"] == 1 and res["fail"] == 0, res)
        check("清单已写出", os.path.isfile(os.path.join(out, "清单.txt")))


# ---------------------------------------------------------------- 照片页


def test_photo_override(tmp):
    print("照片：两者取较早 / 手动指定")
    d = os.path.join(tmp, "ovr")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "abc.jpg")
    make(p, 10)
    os.utime(long_path(p), (1577836800, 1577836800))      # 修改时间设为 2020-01-01

    dt, why = photo_media.resolve_date(p, photo_media.empty_meta(), "拍摄日期",
                                       photo_media.ALTERNATE_EARLIEST)
    check("两者取较早：修改时间更早时取它",
          dt is not None and dt.year == 2020, (dt, why))

    row = {"序号": 1, "所在目录": d, "原文件名": "abc.jpg", "新文件名": "",
           "拍摄日期": "", "相机": "", "状态": "skip", "原因": "",
           "大小": 10, "大小未知": False}
    photo_rename.replan_row(row, "{type}_{date}", dt, set())
    check("手动指定日期后变成可执行",
          row["状态"] == "ok" and bool(row["新文件名"]) and row["拍摄日期"], row)

    row2 = dict(row, 新文件名="", 状态="ok", 原因="")
    photo_rename.replan_row(row2, "{type}_{date}", dt, set(), keep_original=True)
    check("手动选“保持原名”后标成跳过",
          row2["状态"] == "skip" and row2["新文件名"] == ""
          and "保持原名" in row2["原因"], row2)


def test_param_key():
    print("结果与参数的绑定")
    p1 = {"base": "D:\\A\\", "extra": "", "min": 1, "hidden": False, "only": True}
    p2 = {"base": "d:/a", "extra": "", "min": 1, "hidden": False, "only": True}
    p3 = dict(p1, min=2)
    p4 = dict(p1, only=False)
    check("大小写与尾部斜杠算同一组参数",
          CheckerPage._param_key(p1) == CheckerPage._param_key(p2))
    check("最小大小不同则不是同一组",
          CheckerPage._param_key(p1) != CheckerPage._param_key(p3))
    check("比对模式不同则不是同一组",
          CheckerPage._param_key(p1) != CheckerPage._param_key(p4))


def test_photo(tmp):
    print("照片页：模板 + 执行")
    check("模板缺日期变量被拒", not photo_rename.validate_template("abc")[0])
    check("花括号未配对被拒", not photo_rename.validate_template("{date")[0])
    check("合法模板通过", photo_rename.validate_template("{type}_{date}_{time}")[0])
    meta = {"Camera": "Canon: EOS/R5",
            "DateTimeOriginal": datetime.datetime(2024, 5, 1, 10, 30)}
    stem = photo_rename.build_stem("{camera}_{date}_{time}", meta, ".jpg", original="x")
    check("相机值非法字符被清理（斜杠变短横）",
          ":" not in stem and "/" not in stem and "CANON EOS-R5" in stem, stem)

    ap = {"DateTimeOriginal": datetime.datetime(2024, 5, 1, 10, 30),
          "Aperture": "f/2.8", "Shutter": "1/500"}
    s2 = photo_rename.build_stem("{aperture}_{shutter}_{date}", ap, ".jpg")
    check("光圈 / 快门的斜杠变成短横", s2 == "F-2.8_1-500_20240501", s2)

    s3 = photo_rename.build_stem("{type}__{date}", ap, ".jpg")
    check("没有空变量时保留手写分隔符", s3 == "IMG__20240501", s3)

    s4 = photo_rename.build_stem("{type}_{camera}_{date}", ap, ".jpg")
    check("有变量取值为空时才折叠分隔符", s4 == "IMG_20240501", s4)

    sd = os.path.join(tmp, "skip")
    os.makedirs(sd, exist_ok=True)
    for n in ("a.jpg", "b.tar.gz", "c.png"):
        make(os.path.join(sd, n), 10)
    kept, info = photo_rename.collect_files(
        sd, False, skip_extensions=photo_rename.parse_skip_extensions("*.jpg tar.gz"))
    check("跳过扩展名支持 *.jpg 与多段后缀",
          [os.path.basename(p) for p in kept] == ["c.png"] and info["已跳过扩展名"] == 2,
          (kept, info))

    src = os.path.join(tmp, "psrc")
    os.makedirs(src, exist_ok=True)
    p = os.path.join(src, "a.jpg")
    make(p, 123)
    os.utime(p, (1700000000, 1700000000))
    paths, _ = photo_rename.collect_files(src, False)
    rows = photo_rename.plan_renames(paths, "{type}_{date}_{time}", date_basis="修改日期",
                                     alternate="保留原文件名", workers=1)
    check("计划里状态为 ok", bool(rows) and rows[0]["状态"] == "ok", rows[:1])

    plan_csv = os.path.join(tmp, "plan_check.csv")
    try:
        photo_rename.write_plan_csv(rows, plan_csv)
        with open(plan_csv, encoding="utf-8-sig") as f:
            head = f.readline().strip().split(",")
        ok = os.path.isfile(plan_csv) and head == photo_rename.PLAN_FIELDS
    except Exception as e:      # 内部字段没被忽略时这里会抛 ValueError
        ok, head = False, str(e)
    check("计划报表能正常写出（内部字段不报错）", ok, head)

    rdir = os.path.join(tmp, "report")
    os.makedirs(rdir, exist_ok=True)
    bad = [dict(rows[0], **{"大小": 999})]
    res_bad = photo_rename.apply_plan(bad, rdir)
    check("文件大小不符时拒绝", res_bad["failed"] == 1 and res_bad["moved"] == 0, res_bad)
    res = photo_rename.apply_plan(rows, rdir)
    check("正常执行成功", res["moved"] == 1 and res["failed"] == 0, res)
    check("台账文件名带时间戳",
          os.path.basename(res["manifest"]).startswith("manifest_"), res["manifest"])

    taken = {"IMG_1.JPG"}
    check("候选名等于自身时不递增（幂等）",
          photo_rename.unique_name("IMG_1", ".JPG", taken, own_name="IMG_1.JPG") == "IMG_1.JPG",
          taken)

    d = os.path.join(tmp, "uniq")
    os.makedirs(d, exist_ok=True)
    os.makedirs(os.path.join(d, "x.jpg"), exist_ok=True)
    got = photo_rename.unique_name("x", ".jpg", set(), directory=d)
    check("同名文件夹不被覆盖", got == "x_001.jpg", got)

    # R-84：保留名判断统一后，两处结论一致
    check("保留名判断一致",
          photo_rename.sanitize_check("CON")[0] is False
          and photo_rename.sanitize_check("CONSOLE")[0] is True
          and media_page.MediaPage._valid_name("CON.txt") is False
          and media_page.MediaPage._valid_name("console.mp4") is True, None)

    u = os.path.join(src, "u.jpg")
    make(u, 50)
    rows_u = [{"序号": 1, "所在目录": src, "原文件名": "u.jpg",
               "新文件名": "u_renamed.jpg", "拍摄日期": "", "相机": "",
               "状态": "ok", "原因": "", "大小": 0, "大小未知": True}]
    res_u = photo_rename.apply_plan(rows_u, rdir)
    check("大小未知时仍执行（跳过大小校验）",
          res_u["moved"] == 1 and res_u["failed"] == 0, res_u)


# ---------------------------------------------------------------- 时区


def test_timezone():
    print("视频日期时区")
    dt = photo_media._parse_iso_time("2024-05-01T02:30:00.000000Z")
    expect = datetime.datetime.fromtimestamp(
        datetime.datetime(2024, 5, 1, 2, 30).replace(
            tzinfo=datetime.timezone.utc).timestamp())
    check("带 Z 的时间转成本地", dt == expect, "%s != %s" % (dt, expect))
    naive = photo_media._parse_iso_time("2024-05-01T10:30:00")
    check("不带时区按本地处理", naive == datetime.datetime(2024, 5, 1, 10, 30), naive)
    plus8 = photo_media._parse_iso_time("2024-05-01T18:30:00+08:00")
    expect8 = datetime.datetime.fromtimestamp(
        datetime.datetime(2024, 5, 1, 10, 30, tzinfo=datetime.timezone.utc).timestamp())
    check("带 +08:00 偏移正确换算", plus8 == expect8, "%s != %s" % (plus8, expect8))


# ---------------------------------------------------------------- 媒体库 SQLite


def test_media_db(tmp):
    print("媒体库 SQLite 层")
    dbfile = os.path.join(tmp, "media_test.db")
    orig = media_db.db_path
    media_db.db_path = lambda: dbfile      # 路径注入：测试库放临时目录
    try:
        c = media_db.conn()
        media_db.init_db(c)
        check("没有路径时没有最后扫描日期", media_db.last_scanned_at(c) == "",
              media_db.last_scanned_at(c))
        root_a = os.path.join(tmp, "diskA")
        root_b = os.path.join(tmp, "diskB")
        pa = media_db.upsert_scan_path(c, "盘A", root_a)
        pb = media_db.upsert_scan_path(c, "盘B", root_b)
        check("最后扫描日期按本地日期给出",
              media_db.last_scanned_at(c) == datetime.date.today().strftime("%Y-%m-%d"),
              media_db.last_scanned_at(c))
        media_db.insert_files(c, pa, [
            (os.path.join(root_a, "abc123.mp4"), "abc123", "mp4", "video", 10, 1.0),
            (os.path.join(root_a, "zzz.mp4"), "zzz", "mp4", "video", 20, 2.0),
        ])
        media_db.insert_files(c, pb, [
            (os.path.join(root_b, "abc123.mp4"), "abc123", "mp4", "video", 10, 1.0),
            (os.path.join(root_b, "IMG_2024.jpg"), "IMG_2024", "jpg", "photo", 30, 3.0),
        ])
        c.commit()
        check("入库后各路径计数正确",
              [r[3] for r in media_db.list_paths(c)] == [2, 2],
              media_db.list_paths(c))
        dups = media_db.find_duplicates(c)
        check("跨盘同关键字命中 1 组",
              len(dups) == 1 and dups[0][0] == "ABC123", [d[0] for d in dups])
        check("该组含 2 个文件", bool(dups) and dups[0][1] == 2)

        # 改关键字（会写 manual），再整体重建规则，验证手工结果不被覆盖
        ok = media_db.rename_keyword(c, "ABC123", "XYZ789")
        media_db.apply_rule_to_keywords(c, media_db.DEFAULT_RULE)
        c.commit()
        dups2 = media_db.find_duplicates(c)
        check("改关键字在规则重建后仍保留",
              ok and len(dups2) == 1 and dups2[0][0] == "XYZ789",
              [d[0] for d in dups2])
        check("应用规则后 needs_rebuild 为 False", not media_db.needs_rebuild(c))

        # 单文件改成手工关键字：规则会算出 IMG_2024，重建后应被 manual 的 MYWORD 覆盖
        fp = os.path.join(root_b, "IMG_2024.jpg")
        media_db.rename_file_to_keyword(c, fp, fp, "MYWORD")
        media_db.apply_rule_to_keywords(c, media_db.DEFAULT_RULE)
        c.commit()
        kws = [w for w, _n, _d in media_db.list_path_keywords(c, pb)]
        check("手工关键字 MYWORD 覆盖规则结果",
              "MYWORD" in kws and "IMG_2024" not in kws, kws)

        pb_again = media_db.upsert_scan_path(c, "盘B改名", root_b)
        cnt = c.execute('SELECT COUNT(*) FROM files WHERE path_id=?', (pb,)).fetchone()[0]
        check("重复 upsert 保留 path id 与文件",
              pb_again == pb and cnt == 2, (pb_again, pb, cnt))

        before_kw = c.execute('SELECT COUNT(*) FROM file_keywords').fetchone()[0]
        ev = threading.Event()
        ev.set()
        ok_cancel = media_db.apply_rule_to_keywords(c, media_db.DEFAULT_RULE, cancel=ev)
        after_kw = c.execute('SELECT COUNT(*) FROM file_keywords').fetchone()[0]
        check("取消重建：不写库、关键字不变",
              ok_cancel is False and after_kw == before_kw,
              (ok_cancel, before_kw, after_kw))

        calls = []
        media_db.apply_rule_to_keywords(
            c, media_db.DEFAULT_RULE, on_progress=lambda d, t: calls.append((d, t)))
        check("重建进度回调收尾于 total/total",
              bool(calls) and calls[-1][0] == calls[-1][1], calls[-5:])

        # 目录改名同步前缀与索引根
        new_b = os.path.join(tmp, "diskB2")
        media_db.rename_folder(c, root_b, new_b)
        c.commit()
        old_n = c.execute("SELECT COUNT(*) FROM files WHERE full_path LIKE ?",
                          (root_b + os.sep + "%",)).fetchone()[0]
        new_n = c.execute("SELECT COUNT(*) FROM files WHERE full_path LIKE ?",
                          (new_b + os.sep + "%",)).fetchone()[0]
        check("目录改名后旧前缀 0 条、新前缀 2 条", old_n == 0 and new_n == 2, (old_n, new_n))
        roots = [r[2] for r in media_db.list_paths(c)]
        check("索引根已更新", new_b in roots and root_b not in roots, roots)

        # 删除路径 → 级联清文件
        media_db.delete_scan_path(c, pa)
        c.commit()
        left = c.execute("SELECT COUNT(*) FROM files WHERE path_id=?", (pa,)).fetchone()[0]
        check("删除路径后其文件级联清空", left == 0, left)
        c.close()
    finally:
        media_db.db_path = orig


def test_db_commit_flag(tmp):
    """R-56：批量改名时由调用方统一提交，数据库层不自己 commit。"""
    print("批量改名：整批提交")
    dbfile = os.path.join(tmp, "media_commit.db")
    orig = media_db.db_path
    media_db.db_path = lambda: dbfile
    try:
        c = media_db.conn()
        media_db.init_db(c)
        pid = media_db.upsert_scan_path(c, "测试", os.path.join(tmp, "root"))
        old = os.path.join(tmp, "root", "abc123.mp4")
        media_db.insert_files(c, pid, [(old, "abc123", "mp4", "video", 10, 1.0)])
        c.commit()

        new = os.path.join(tmp, "root", "abc999.mp4")
        found = media_db.rename_file_to_keyword(c, old, new, "ABC999", commit=False)
        other = media_db.conn()
        unseen = other.execute('SELECT COUNT(*) FROM files WHERE full_path=?',
                               (new,)).fetchone()[0]
        other.close()
        c.commit()
        c2 = media_db.conn()
        seen = c2.execute('SELECT COUNT(*) FROM files WHERE full_path=?',
                          (new,)).fetchone()[0]
        c2.close()
        check("整批提交：提交前别的连接看不到，提交后才可见",
              found and unseen == 0 and seen == 1, (found, unseen, seen))

        # R-79：批量改名时孤儿关键字留到统一清理，不在每个文件上清一次
        newer = os.path.join(tmp, "root", "abc777.mp4")
        media_db.rename_file_to_keyword(c, new, newer, "ABC777", commit=False, cleanup=False)
        orphan = c.execute('SELECT COUNT(*) FROM keywords WHERE word=?',
                           ("ABC999",)).fetchone()[0]
        media_db.cleanup_orphan_keywords(c)
        left = c.execute('SELECT COUNT(*) FROM keywords WHERE word=?',
                         ("ABC999",)).fetchone()[0]
        c.commit()
        check("批量改名：孤儿关键字留到统一清理",
              orphan == 1 and left == 0, (orphan, left))
        c.close()
    finally:
        media_db.db_path = orig


# ---------------------------------------------------------------- 照片/视频元数据


def test_photo_meta(tmp):
    print("照片/视频元数据提取")
    try:
        from PIL import Image
        import piexif
    except ImportError:
        print("  [SKIP] 未安装 Pillow/piexif")
        return

    exif = {"0th": {piexif.ImageIFD.Make: b"Canon", piexif.ImageIFD.Model: b"EOS R5"},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2024:05:01 10:30:00",
                     piexif.ExifIFD.ISOSpeedRatings: 400,
                     piexif.ExifIFD.FNumber: (28, 10),
                     piexif.ExifIFD.FocalLength: (50, 1)}}
    jpg = os.path.join(tmp, "exif.jpg")
    Image.new("RGB", (16, 12), (9, 9, 9)).save(jpg, exif=piexif.dump(exif))
    m = photo_media.read_meta(jpg)
    check("JPEG EXIF 拍摄日期",
          m["DateTimeOriginal"] == datetime.datetime(2024, 5, 1, 10, 30), m["DateTimeOriginal"])
    check("JPEG 相机＝厂商+型号", m["Camera"] == "Canon EOS R5", m["Camera"])
    check("光圈化简为 f/2.8", m["Aperture"] == "f/2.8", m["Aperture"])
    check("焦距带 mm", m["Focal"] == "50mm", m["Focal"])

    plain = os.path.join(tmp, "plain.jpg")
    Image.new("RGB", (16, 12), (1, 2, 3)).save(plain)
    m2 = photo_media.read_meta(plain)
    check("无 EXIF 的 JPEG 无日期且带告警",
          m2["DateTimeOriginal"] is None and bool(m2["Warning"]), m2["Warning"])
    st = os.stat(plain)
    os.utime(plain, (st.st_atime, st.st_mtime + 10))
    check("缓存键含 mtime：文件变化后重新读取",
          photo_media.read_meta(plain) is not m2)

    png = os.path.join(tmp, "plain.png")
    Image.new("RGB", (16, 12), (4, 5, 6)).save(png)
    m3 = photo_media.read_meta(png)
    check("无 eXIf 的 PNG 给出明确告警", "eXIf" in m3["Warning"], m3["Warning"])

    png2 = os.path.join(tmp, "with_exif.png")
    Image.new("RGB", (16, 12), (7, 8, 9)).save(png2)
    data = open(png2, "rb").read()
    ihdr_end = 8 + 8 + 13 + 4                     # 签名 + IHDR 头 + 数据 + CRC
    payload = b"Exif\x00\x00" + piexif.dump(exif)
    chunk = struct.pack(">I", len(payload)) + b"eXIf" + payload + struct.pack(">I", 0)
    open(png2, "wb").write(data[:ihdr_end] + chunk + data[ihdr_end:])
    m4 = photo_media.read_meta(png2)
    check("PNG eXIf 块读出日期",
          m4["DateTimeOriginal"] == datetime.datetime(2024, 5, 1, 10, 30), m4["DateTimeOriginal"])

    # MP4 mvhd：UTC 纪元换算 → 本地时间
    mp4 = os.path.join(tmp, "clip.mp4")
    utc = datetime.datetime(2024, 5, 1, 2, 30, 0, tzinfo=datetime.timezone.utc)
    secs = int((utc - datetime.datetime(1904, 1, 1, tzinfo=datetime.timezone.utc)).total_seconds())
    mvhd_body = (b"\x00\x00\x00\x00" + struct.pack(">II", secs, secs)
                 + struct.pack(">II", 1000, 5000) + b"\x00" * 80)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom" + b"\x00\x00\x02\x00"
    open(mp4, "wb").write(ftyp + moov)
    m5 = photo_media.read_meta(mp4)
    expect = datetime.datetime.fromtimestamp(secs - photo_media._MP4_EPOCH_OFFSET)
    check("MP4 mvhd 日期转本地", m5["DateTimeOriginal"] == expect,
          "%s != %s" % (m5["DateTimeOriginal"], expect))

    # 日期基准与备选回退
    exp_mtime = datetime.datetime.fromtimestamp(os.path.getmtime(plain))
    dt, _ = photo_media.resolve_date(plain, m2, "拍摄日期", "修改日期")
    check("无 EXIF 时回退修改日期", dt is not None and dt.date() == exp_mtime.date(),
          (dt, exp_mtime))
    dt2, _ = photo_media.resolve_date(jpg, m, "拍摄日期", "保留原文件名")
    check("有 EXIF 时优先拍摄日期",
          dt2 == datetime.datetime(2024, 5, 1, 10, 30))
    dt3, _ = photo_media.resolve_date(plain, m2, "拍摄日期", "保留原文件名")
    check("备选保留原名则无日期", dt3 is None)

    # 并发读取与 LRU 缓存
    res = photo_media.read_many([jpg, plain, png], workers=2)
    check("并发读取全部返回", len(res) == 3, list(res))
    check("LRU 缓存命中同一对象", photo_media.read_meta(jpg) is photo_media.read_meta(jpg))


def test_heic(tmp):
    """顺带完成 R-37 的外部验证：read_heif(decode_image=False) 是否可用。"""
    print("HEIC 元数据")
    try:
        import pillow_heif
        from PIL import Image
        import piexif
    except ImportError:
        print("  [SKIP] 未安装 pillow-heif / Pillow / piexif")
        return
    p = os.path.join(tmp, "t.heic")
    blob = piexif.dump({"0th": {},
                        "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2023:08:09 07:06:05"}})
    saved, errs = False, []
    attempts = (
        lambda: pillow_heif.save_heif(p, Image.new("RGB", (8, 8), (1, 2, 3)), exif=blob),
        lambda: pillow_heif.from_pillow(Image.new("RGB", (8, 8), (1, 2, 3))).save(p, exif=blob),
    )
    for fn in attempts:
        try:
            fn()
            saved = True
            break
        except Exception as e:
            errs.append(str(e))
    if not saved:
        print("  [SKIP] 无法构造 HEIC 样本：%s" % "; ".join(errs))
        return
    m = photo_media.read_meta(p)
    check("read_heif(decode_image=False) 读出 EXIF 日期",
          m["DateTimeOriginal"] == datetime.datetime(2023, 8, 9, 7, 6, 5), m)


# ---------------------------------------------------------------- 媒体关键字


def test_media_keywords():
    import re
    rule = re.compile(media_db.DEFAULT_RULE, re.IGNORECASE)
    print("媒体关键字")
    check("规则匹配不到 -> 回退 stem 原名",
          media_db.extract_keywords("IMG_2024", rule) == ["IMG_2024"],
          media_db.extract_keywords("IMG_2024", rule))
    check("规则命中 -> 取字母+数字",
          media_db.extract_keywords("DSC0001", rule) == ["DSC0001"],
          media_db.extract_keywords("DSC0001", rule))
    check("规则为空 -> 用 stem 原名",
          media_db.extract_keywords("x", None) == ["X"],
          media_db.extract_keywords("x", None))
    check("@ 文件名匹配不到 -> 回退完整 stem",
          media_db.extract_keywords("a@b", rule) == ["A@B"],
          media_db.extract_keywords("a@b", rule))
    check("@ 后缀匹配成功 -> 仍取后缀",
          media_db.extract_keywords("song@live1", rule) == ["LIVE1"],
          media_db.extract_keywords("song@live1", rule))
    check("@ 后缀失败 -> 用全名跑规则",
          media_db.extract_keywords("abc123@xyz", rule) == ["ABC123"],
          media_db.extract_keywords("abc123@xyz", rule))
    check("stem 自带点 -> 不被二次截断",
          media_db.extract_keywords("my.photo", rule) == ["MY.PHOTO"],
          media_db.extract_keywords("my.photo", rule))


def test_csv_export(tmp):
    print("媒体 CSV 导出")
    path = os.path.join(tmp, "dups.csv")
    media_query.export_csv(path, [
        ("=1+1", 2, [("@dev", "=root", "=path", ".jpg", 10, None)]),
    ])
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    check("CSV 公式前缀与 None 为空",
          "'=1+1" in text and "'@dev" in text and "'=root" in text
          and "'=path" in text and "None" not in text, text)


def main():
    tmp = tempfile.mkdtemp(prefix="ft_test_")
    print("临时目录：%s\n" % tmp)
    try:
        test_keyword()
        test_media_keywords()
        test_csv_export(tmp)
        test_copy_mark()
        test_config_drop_dirs(tmp)
        test_config_bad_file(tmp)
        test_paths()
        test_preflight(tmp)
        test_unique_path(tmp)
        test_transfer(tmp)
        test_transfer_cross_disk_cleanup(tmp)
        test_scan_skip(tmp)
        test_junk_scan(tmp)
        test_junk_move(tmp)
        test_merge_plan(tmp)
        test_merge_execute(tmp)
        test_unique_extra(tmp)
        test_checker_fast(tmp)
        test_unique_fast(tmp)
        test_unique_fast_middle(tmp)
        test_unique_fast_unknown(tmp)
        test_unique_cache(tmp)
        test_scan_files(tmp)
        test_scan_errors(tmp)
        test_scan_long(tmp)
        test_photo_long_path(tmp)
        test_meta_cache(tmp)
        test_meta_warning_buckets(tmp)
        test_rename_folder_case(tmp)
        test_media_scan(tmp)
        test_root_conflict()
        test_dedup(tmp)
        test_checker(tmp)
        test_param_key()
        test_photo(tmp)
        test_photo_override(tmp)
        test_timezone()
        test_media_db(tmp)
        test_db_commit_flag(tmp)
        test_photo_meta(tmp)
        test_heic(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n结果：通过 %d 项，失败 %d 项" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
