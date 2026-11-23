"""找不重复页：对比主目录与次目录，把次目录里主目录没有的文件拷贝出来。

是「查重清理」的反向操作：那边找重复移走，这边找独有留一份。
单独一页，避免和去重流程互相干扰。
"""

import os
import subprocess
import threading
import time
import traceback
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tkinter import messagebox, ttk

from common import APP, SRC_BASE, SRC_EXTRA, hash_items, preflight, scan_rows
from page_base import PageBase
from util import human_size, is_drive_root, long_path, paths_overlap, transfer


def _cache_key(row):
    """缓存键：路径 + 大小 + 修改时间。文件一改，键就变，旧指纹自然失效。"""
    return (os.path.normcase(row["path"]), row["size"], row["mtime"])


def find_unique(base_rows, extra_rows, extra_root, workers, stop, algo,
                on_hash, stat=None, base_cache=None, extra_cache=None):
    """找出次目录中、主目录里没有相同内容的文件。

    大小先预筛：主目录里根本没有这个大小的文件，一定独有，不必哈希。
    只有大小在两边都出现的文件才需要算哈希。
    base_cache / extra_cache 是内存里的指纹缓存（键见 _cache_key）：
    命中就跳过读盘，算完把成功的指纹写回去；读失败的不缓存，下次还会重试。
    返回 (items, counts)；items 每项带 rel（相对次目录的路径）与 checked=True。
    """
    base_sizes = {r["size"] for r in base_rows}
    extra_sizes = {r["size"] for r in extra_rows}

    reused = 0

    def seed(rows, cache):
        nonlocal reused
        if not cache:
            return
        for r in rows:
            hit = cache.get(_cache_key(r))
            if hit:
                r["hash"] = hit
                reused += 1

    seed(base_rows, base_cache)
    seed(extra_rows, extra_cache)

    need = [r for r in base_rows if r["size"] in extra_sizes and r["hash"] is None]
    need += [r for r in extra_rows if r["size"] in base_sizes and r["hash"] is None]
    fail = 0
    if need:
        on_hash(0, len(need))
        fail = hash_items(need, workers, stop, algo, on_hash)
    if stat is not None:
        if fail:
            stat["哈希失败"] = fail
        if reused:
            stat["缓存复用"] = reused

    def save(rows, cache):
        if cache is None:
            return
        for r in rows:
            if r["hash"]:
                cache[_cache_key(r)] = r["hash"]

    save(base_rows, base_cache)
    save(extra_rows, extra_cache)

    base_hashes = {(r["size"], r["hash"]) for r in base_rows if r["hash"]}
    # 同大小、但主目录那份读不出来：没法比较，保守判「无法判断」
    unreadable = {r["size"] for r in base_rows
                  if r["size"] in extra_sizes and not r["hash"]}

    items, dup, unknown = [], 0, 0
    for r in extra_rows:
        if stop.is_set():
            break
        if r["size"] not in base_sizes:
            pass                                    # 大小都没出现过，直接独有
        elif r["hash"] is None:
            unknown += 1
            continue
        elif (r["size"], r["hash"]) in base_hashes:
            dup += 1
            continue
        elif r["size"] in unreadable:
            unknown += 1
            continue

        r = dict(r)
        r["rel"] = os.path.relpath(r["path"], extra_root)
        r["checked"] = True
        items.append(r)

    items.sort(key=lambda it: it["rel"].lower())
    return items, {"unique": len(items), "dup": dup, "unknown": unknown}


def copy_unique(items, dst, stop, on_progress):
    """把独有文件按 rel 结构拷贝到 dst；清单写在 dst 的同级，不混进结果目录。"""
    os.makedirs(long_path(dst), exist_ok=True)
    lines = ["%s  独有文件清单  %s" % (APP, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
             "目标目录 %s" % dst, ""]
    ok = fail = skip = 0
    total = len(items)
    made_dirs = set()
    for i, it in enumerate(items, 1):
        if stop.is_set():
            break
        target = os.path.join(dst, it["rel"])
        parent = os.path.dirname(target)
        status, why_txt = "", ""
        try:
            if parent and parent not in made_dirs:
                os.makedirs(long_path(parent), exist_ok=True)
                made_dirs.add(parent)
            if os.path.exists(long_path(target)):
                skip += 1
                status, why_txt = "跳过", "目标已存在"
            else:
                good, msg = transfer(it["path"], target, "copy")
                if good:
                    ok += 1
                    status = "成功"
                else:
                    fail += 1
                    status, why_txt = "失败", msg
        except OSError as e:
            fail += 1
            status, why_txt = "失败", str(e)
        lines.append("[%s] %s -> %s%s"
                     % (status, it["path"], target, ("：" + why_txt) if why_txt else ""))
        on_progress(i, total)
    if not stop.is_set():
        on_progress(total, total)
    lines.append("")
    lines.append("结果：拷贝成功 %d，失败 %d，跳过 %d%s"
                 % (ok, fail, skip, "（已中断）" if stop.is_set() else ""))

    base = os.path.normpath(os.path.abspath(dst))
    manifest = os.path.join(os.path.dirname(base), os.path.basename(base) + "_清单.txt")
    summary = {"ok": ok, "fail": fail, "skip": skip, "stopped": stop.is_set(),
               "manifest": None, "manifest_error": ""}
    try:
        with open(long_path(manifest), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        summary["manifest"] = manifest
    except OSError as e:
        summary["manifest_error"] = str(e)
    return summary


BYTE_CHUNK = 4096
MEM_CAP = 64 << 20          # 单个文件整份读入内存的上限（超过走流式）


def _read_all(path):
    with open(long_path(path), "rb") as f:
        return f.read()


def _same_file(a, b, stop):
    """流式比较两个文件，一有不同立即返回；读不了返回 None。"""
    try:
        with open(long_path(a), "rb") as fa, open(long_path(b), "rb") as fb:
            while True:
                if stop.is_set():
                    return False
                x = fa.read(BYTE_CHUNK)
                y = fb.read(BYTE_CHUNK)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return None


def compare_size_group(base_items, extra_items, stop, cap=MEM_CAP):
    """同一尺寸的一组：主目录读进内存，再逐个比次目录文件。

    返回 (独有列表, 重复数, 无法判断数)；这一组比完，内存里的主目录副本随函数返回释放。
    """
    loaded = []
    for r in base_items:
        if stop.is_set():
            break
        buf = None
        if r["size"] <= cap:
            try:
                buf = _read_all(r["path"])
            except OSError:
                buf = None
        loaded.append((r["path"], buf))

    unique, dup, unknown = [], 0, 0
    for r in extra_items:
        if stop.is_set():
            break
        buf = None
        if r["size"] <= cap:
            try:
                buf = _read_all(r["path"])
            except OSError:
                unknown += 1
                continue
        same = bad = False
        for path, bbuf in loaded:
            if bbuf is not None and buf is not None:
                if bbuf == buf:
                    same = True
                    break
            else:                                   # 有一边太大，退回流式
                res = _same_file(r["path"], path, stop)
                if res is None:
                    bad = True
                    continue
                if res:
                    same = True
                    break
        if same:
            dup += 1
        elif bad:
            unknown += 1
        else:
            unique.append(r)
    return unique, dup, unknown


def find_unique_bytes(base_rows, extra_rows, extra_root, workers, stop,
                      on_progress, cap=MEM_CAP):
    """逐字节模式：按尺寸分组，每组把主目录读进内存再比。返回 (items, counts)。"""
    base_by_size, extra_by_size = {}, {}
    for r in base_rows:
        base_by_size.setdefault(r["size"], []).append(r)
    for r in extra_rows:
        extra_by_size.setdefault(r["size"], []).append(r)

    unique, groups = [], []
    for size, rows in extra_by_size.items():
        if size in base_by_size:
            groups.append((base_by_size[size], rows))
        else:
            unique.extend(rows)                     # 主目录没这个尺寸，直接独有

    lock = threading.Lock()
    done = [0]
    total = sum(len(g[1]) for g in groups)
    state = {"dup": 0, "unknown": 0}

    def one(group):
        u, d, un = compare_size_group(group[0], group[1], stop, cap)
        with lock:
            unique.extend(u)
            state["dup"] += d
            state["unknown"] += un
            done[0] += len(group[1])
            n = done[0]
        if n % 20 == 0 or n == total:
            on_progress(n, total)

    if groups:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(one, groups))

    out = []
    for r in unique:
        item = dict(r)
        item["rel"] = os.path.relpath(item["path"], extra_root)
        item["checked"] = True
        out.append(item)
    out.sort(key=lambda it: it["rel"].lower())
    return out, {"unique": len(out), "dup": state["dup"], "unknown": state["unknown"]}


class UniquePage(PageBase):
    tag = "uniq"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.cancel = threading.Event()
        self.worker = None
        self.items = []
        self._by_path = {}
        self._counts = {"unique": 0, "dup": 0, "unknown": 0}
        self._filling = False
        self._render_token = 0
        self._base_cache = {}        # 主目录指纹缓存（只在内存里）
        self._extra_cache = {}       # 次目录指纹缓存
        self._pending = None         # 扫描完、等待比对的中间结果
        self._scan_extra = ""        # 本次扫描用的次目录（防止中途改输入框）
        self._t0 = 0.0
        self._build_ui(parent)

    # ------------------------------------------------------------ 界面

    def _build_ui(self, parent):
        ttk_, tk = self.ttk, self.tk
        self.frame = ttk.Frame(parent)

        self.log = tk.Text(self.frame, height=6, wrap="word", font=("Consolas", 9))
        self.log.pack(side="bottom", fill="x", padx=10, pady=(6, 10))

        wrap = ttk_.Frame(self.frame, padding=10)
        wrap.pack(fill="both", expand=True)

        row1 = ttk_.Frame(wrap)
        row1.pack(fill="x")
        ttk_.Label(row1, text="主目录", width=8).pack(side="left")
        self.var_base = tk.StringVar()
        ttk_.Entry(row1, textvariable=self.var_base, width=58).pack(side="left", padx=8)
        ttk_.Button(row1, text="选择…", width=8, command=self._pick_base).pack(side="left")
        ttk_.Label(row1, text="（参照，不动）", foreground="#5F5E5A").pack(side="left", padx=6)

        row2 = ttk_.Frame(wrap)
        row2.pack(fill="x", pady=(8, 0))
        # 换目录就清空对应那边的缓存，避免拿旧目录的指纹去比新目录
        self.var_base.trace_add("write", lambda *_: self._clear_cache(self._base_cache, "主目录"))

        ttk_.Label(row2, text="次目录", width=8).pack(side="left")
        self.var_extra = tk.StringVar()
        self.var_extra.trace_add("write", lambda *_: self._clear_cache(self._extra_cache, "次目录"))
        ttk_.Entry(row2, textvariable=self.var_extra, width=58).pack(side="left", padx=8)
        ttk_.Button(row2, text="选择…", width=8, command=self._pick_extra).pack(side="left")
        ttk_.Label(row2, text="最小").pack(side="left", padx=(10, 4))
        self.var_kb = tk.IntVar(value=1)
        ttk_.Spinbox(row2, from_=0, to=1024 * 1024, width=6,
                     textvariable=self.var_kb).pack(side="left")
        ttk_.Label(row2, text="KB").pack(side="left", padx=(4, 0))
        self.btn_start = ttk_.Button(row2, text="开始扫描", width=10, command=self._start)
        self.btn_start.pack(side="left", padx=(12, 0))
        self.btn_stop = ttk_.Button(row2, text="停止", width=6, command=self._on_stop,
                                    state="disabled")
        self.btn_stop.pack(side="left", padx=6)

        row3 = ttk_.Frame(wrap)
        row3.pack(fill="x", pady=(8, 0))
        ttk_.Label(row3, text="拷贝到", width=8).pack(side="left")
        self.var_out = tk.StringVar()
        ttk_.Entry(row3, textvariable=self.var_out, width=58).pack(side="left", padx=8)
        ttk_.Button(row3, text="选择…", width=8, command=self._pick_out).pack(side="left")
        self.btn_all = ttk_.Button(row3, text="全选", width=6,
                                   command=lambda: self._set_all(True))
        self.btn_all.pack(side="left", padx=(10, 0))
        self.btn_none = ttk_.Button(row3, text="全不选", width=7,
                                    command=lambda: self._set_all(False))
        self.btn_none.pack(side="left", padx=6)
        self.btn_copy = ttk_.Button(row3, text="拷贝", width=8, style="Write.TButton",
                                    command=self._do_copy, state="disabled")
        self.btn_copy.pack(side="left")

        table = ttk_.Frame(wrap)
        table.pack(fill="both", expand=True, pady=(8, 0))
        self.tree = ttk_.Treeview(table, columns=("sel", "size", "rel"),
                                  show="headings", height=14)
        for key, text, width, anchor in (("sel", "拷贝", 48, "center"),
                                         ("size", "大小", 90, "e"),
                                         ("rel", "相对路径（次目录下）", 700, "w")):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "rel"))
        sb = ttk_.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("even", background="#FFFFFF")
        self.tree.tag_configure("odd", background="#F5F7FA")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._open_location)

        self.stats = ttk_.Label(wrap, text="主目录作参照；只列出次目录里主目录没有的文件，"
                                           "执行是拷贝，源目录不动")
        self.stats.pack(fill="x", pady=(6, 0))

    def set_enabled(self, flag):
        state = "normal" if flag else "disabled"
        self.btn_start.config(state=state)
        for w in (self.btn_all, self.btn_none):
            w.config(state=state)
        self.btn_stop.config(state="disabled")
        if not flag:
            self.btn_copy.config(state="disabled")
        else:
            self._refresh_copy_btn()

    def request_stop(self):
        self.cancel.set()
        return self.worker

    def _log(self, msg):
        self.append_log(self.log, msg)

    def _clear_cache(self, cache, label):
        if cache:
            cache.clear()
            self._log("[i] %s已更换，%s的指纹缓存已清空" % (label, label))

    def _pick_base(self):
        d = self.app.fd.askdirectory(title="选择主目录（参照）")
        if d:
            self.var_base.set(os.path.normpath(d))

    def _pick_extra(self):
        d = self.app.fd.askdirectory(title="选择次目录（从这里找独有文件）")
        if d:
            self.var_extra.set(os.path.normpath(d))

    def _pick_out(self):
        d = self.app.fd.askdirectory(title="选择拷贝到哪个目录（不存在会自动创建）")
        if d:
            self.var_out.set(os.path.normpath(d))

    # ------------------------------------------------------------ 扫描

    def _start(self):
        base = self.var_base.get().strip()
        extra = self.var_extra.get().strip()
        if not base or not os.path.isdir(base):
            self.app.mb.showerror(APP, "请先选择有效的主目录")
            return
        if not extra or not os.path.isdir(extra):
            self.app.mb.showerror(APP, "请先选择有效的次目录")
            return
        if is_drive_root(base) or is_drive_root(extra):
            self.app.mb.showerror(APP, "暂不支持盘根，请选择盘内的具体目录")
            return
        if paths_overlap(base, extra):
            self.app.mb.showerror(APP, "主目录与次目录不能相同，也不能互相包含")
            return
        try:
            kb = max(0, int(self.var_kb.get()))
            workers = max(1, int(self.app.var_workers.get()))
        except Exception:
            self.app.mb.showerror(APP, "「最小(KB)」必须填数字")
            return
        try:
            with os.scandir(long_path(extra)) as it:
                empty = next(it, None) is None
        except OSError as e:
            self.app.mb.showerror(APP, "次目录无法读取：%s" % e)
            return
        if empty:
            self.app.mb.showinfo(APP, "次目录是空的，没有可检查的文件")
            return
        if not self.app.acquire(self):
            return
        self.cancel.clear()
        self.items = []
        self._by_path = {}
        self._scan_extra = extra
        self._render_token += 1
        self._filling = False
        self.tree.delete(*self.tree.get_children())
        self.btn_copy.config(state="disabled")
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.app.progress_start("扫描中…")
        self._t0 = time.time()
        self._log("[i] 开始扫描：主目录 %s ｜ 次目录 %s（最小 %d KB）" % (base, extra, kb))
        min_bytes = kb * 1024
        stop = self.cancel
        algo = self.app.var_algo.get()
        post = self.app.post

        def work():
            try:
                base_rows, skipped = scan_rows(base, min_bytes, False, stop, SRC_BASE,
                                               lambda n: post(self.tag, "scan", ("主", n)))
                extra_rows, sk2 = scan_rows(extra, min_bytes, False, stop, SRC_EXTRA,
                                            lambda n: post(self.tag, "scan", ("次", n)))
                for k, v in sk2.items():
                    skipped[k] = skipped.get(k, 0) + v
                post(self.tag, "scanned",
                     (base_rows, extra_rows, skipped,
                      len(base_rows), len(extra_rows)))
            except Exception:
                post(self.tag, "error", traceback.format_exc())

        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except Exception as e:
            self.app.release()
            self.app.progress_done()
            self._log("[x] 无法启动扫描线程：%s" % e)
            self.app.mb.showerror(APP, "无法启动扫描线程：\n%s" % e)
            return
        self.worker = worker

    def _on_scanned(self, base_rows, extra_rows, skipped, n_base, n_extra):
        """扫描完：按模式决定比对方式，逐字节模式下先做两次提示。"""
        t_scan = time.time() - self._t0
        self._pending = (base_rows, extra_rows, skipped, n_base, n_extra)
        use_hash = bool(self.app.var_use_hash.get())

        def abort():
            self._pending = None
            self.app.release()
            self.app.progress_done()
            self.btn_start.config(state="normal")
            self.btn_stop.config(state="disabled")
            self.app.set_status("已取消")

        if not use_hash and not self.cancel.is_set():
            base_sizes, extra_sizes = {}, {}
            for r in base_rows:
                base_sizes.setdefault(r["size"], []).append(r)
            for r in extra_rows:
                extra_sizes.setdefault(r["size"], []).append(r)
            groups = [(base_sizes[s], extra_sizes[s])
                      for s in extra_sizes if s in base_sizes]

            big = max((len(b) for b, _ in groups), default=0)
            if big > 8:
                mem = 0
                for b, _ in groups:
                    if len(b) == big:
                        mem = sum(r["size"] for r in b)
                        break
                if not self.app.mb.askyesno(
                        "文件较多",
                        "有一个尺寸下有 %d 个文件，逐字节模式会把主目录这一批\n"
                        "全部读进内存（约 %s）再比对。\n\n继续吗？"
                        % (big, human_size(mem)), icon="warning"):
                    self._log("[i] 已取消比对（尺寸组过大）")
                    abort()
                    return

            huge = sum(1 for b, e in groups for r in (b + e) if r["size"] > MEM_CAP)
            if huge:
                ans = self.app.mb.askyesnocancel(
                    "大文件较多",
                    "有 %d 个文件超过 %d MB，逐字节模式对它们会走流式比较，速度较慢。\n\n"
                    "是：继续逐字节\n否：本次改用哈希\n取消：放弃本次扫描"
                    % (huge, MEM_CAP // (1024 * 1024)))
                if ans is None:
                    self._log("[i] 已取消比对（大文件）")
                    abort()
                    return
                if ans is False:
                    use_hash = True

        self._run_compare(use_hash, t_scan)

    def _run_compare(self, use_hash, t_scan):
        base_rows, extra_rows, skipped, n_base, n_extra = self._pending
        self._pending = None
        extra = self._scan_extra or self.var_extra.get().strip()
        workers = max(1, int(self.app.var_workers.get()))
        algo = self.app.var_algo.get()
        stop = self.cancel
        post = self.app.post
        self.app.progress_start("比对中…")
        self._log("[i] 比对方式：%s" % ("哈希" if use_hash else "逐字节"))
        t0 = time.time()

        def work():
            try:
                if use_hash:
                    stat = {}
                    items, counts = find_unique(
                        base_rows, extra_rows, os.path.abspath(extra), workers, stop, algo,
                        lambda d, t: post(self.tag, "hash", (d, t)), stat=stat,
                        base_cache=self._base_cache, extra_cache=self._extra_cache)
                    skipped.update(stat)
                else:
                    items, counts = find_unique_bytes(
                        base_rows, extra_rows, os.path.abspath(extra), workers, stop,
                        lambda d, t: post(self.tag, "hash", (d, t)))
                post(self.tag, "done",
                     (items, counts, skipped, n_base, n_extra, t_scan, time.time() - t0))
            except Exception:
                post(self.tag, "error", traceback.format_exc())

        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except Exception as e:
            self.app.release()
            self.app.progress_done()
            self._log("[x] 无法启动比对线程：%s" % e)
            self.app.mb.showerror(APP, "无法启动比对线程：\n%s" % e)
            return
        self.worker = worker

    def _on_stop(self):
        if self.app.busy:
            self.cancel.set()
            self.btn_stop.config(state="disabled")
            self.app.set_status("正在停止…")

    # ------------------------------------------------------------ 结果

    def _render(self, items, counts, skipped, n_base, n_extra, t_scan=0.0, t_cmp=0.0):
        self.app.release()
        self.app.progress_done()
        self.items = items
        self._counts = counts
        self._by_path = {it["path"]: it for it in items}
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self._filling = True
        self._render_token += 1
        self.tree.delete(*self.tree.get_children())
        self._fill_rows(0, self._render_token)

        reused = skipped.pop("缓存复用", 0)
        skip_txt = "，".join("%s %d" % (k, v) for k, v in sorted(skipped.items()))
        stopped = "（已停止，结果不完整）" if self.cancel.is_set() else ""
        self._log("[i] 完成%s：主目录 %d 个文件，次目录 %d 个，独有 %d 个，"
                  "主目录已有 %d 个，无法判断 %d 个"
                  % (stopped, n_base, n_extra, counts["unique"], counts["dup"],
                     counts["unknown"]))
        self._log("[i] 耗时：扫描 %.1fs ｜ 比对 %.1fs ｜ 合计 %.1fs"
                  % (t_scan, t_cmp, t_scan + t_cmp))
        if n_base == 0:
            self._log("[!] 主目录里没有文件，次目录的文件会全部判为独有")
        if reused:
            self._log("[i] 复用上次的指纹 %d 个（没有重新读盘）" % reused)
        if skip_txt:
            self._log("[i] 跳过明细：" + skip_txt)
        if not self.var_out.get().strip() and self._scan_extra:
            self.var_out.set(self._default_out(self._scan_extra))

    def _fill_rows(self, start, token):
        if token != self._render_token:
            return
        end = min(start + 400, len(self.items))
        for idx in range(start, end):
            it = self.items[idx]
            tag = "even" if idx % 2 == 0 else "odd"
            self.tree.insert("", "end", iid=it["path"], tags=(tag,),
                             values=("☑" if it["checked"] else "☐",
                                     human_size(it["size"]), it["rel"]))
        if end < len(self.items):
            self.frame.after(1, lambda: self._fill_rows(end, token))
        else:
            self._filling = False
            self._refresh_copy_btn()
            self._update_stats()

    def _default_out(self, extra):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return "%s_独有_%s" % (os.path.abspath(extra).rstrip("\\/"), stamp)

    # ------------------------------------------------------------ 勾选

    def _checked(self):
        return [it for it in self.items if it["checked"]]

    def _on_click(self, ev):
        if self.app.busy or self._filling:
            return
        if self.tree.identify_region(ev.x, ev.y) != "cell":
            return
        if self.tree.identify_column(ev.x) != "#1":
            return
        it = self._by_path.get(self.tree.identify_row(ev.y))
        if it is None:
            return
        it["checked"] = not it["checked"]
        self.tree.set(it["path"], "sel", "☑" if it["checked"] else "☐")
        self._update_stats()

    def _set_all(self, flag):
        if self.app.busy or self._filling or not self.items:
            return
        for it in self.items:
            it["checked"] = flag
            self.tree.set(it["path"], "sel", "☑" if flag else "☐")
        self._update_stats()

    def _update_stats(self):
        picked = self._checked()
        size = sum(it["size"] for it in picked)
        c = self._counts
        self.stats.config(
            text="独有 %d 个 / 合计 %s　|　主目录已有 %d 个（不列）　|　无法判断 %d 个"
                 "　|　已勾选 %d 个　|　☑ 待拷贝（单击切换）　双击定位"
                 % (len(self.items), human_size(sum(it["size"] for it in self.items)),
                    c.get("dup", 0), c.get("unknown", 0), len(picked)))
        self._refresh_copy_btn()

    def _refresh_copy_btn(self):
        ok = bool(self._checked()) and not self._filling and not self.app.busy
        self.btn_copy.config(state="normal" if ok else "disabled")

    # ------------------------------------------------------------ 拷贝

    def _do_copy(self):
        if self._filling:
            return
        picked = self._checked()
        if not picked:
            self.app.mb.showinfo(APP, "没有勾选任何文件")
            return
        base = self.var_base.get().strip()
        extra = self.var_extra.get().strip()
        dst = self.var_out.get().strip()
        if not dst:
            self.app.mb.showwarning(APP, "请先指定拷贝到目录")
            return
        dst = os.path.abspath(dst)
        created = not os.path.isdir(dst)

        def drop_created():
            if created:
                try:
                    os.rmdir(dst)
                except OSError:
                    pass

        try:
            os.makedirs(long_path(dst), exist_ok=True)
        except OSError as e:
            self.app.mb.showerror(APP, "拷贝到目录不可用：%s" % e)
            return
        need = sum(it["size"] for it in picked)
        problems = preflight(dst, [("主目录", base), ("次目录", extra)],
                             dst_label="拷贝到目录", must_be_empty=True, need_bytes=need)
        if problems:
            drop_created()
            self.app.mb.showerror(APP, "以下问题会阻止执行：\n\n· " + "\n· ".join(problems))
            return
        msg = ("即将执行拷贝（源文件保留不动）：\n\n"
               "· 拷贝 %d 个文件 → %s\n"
               "· 保留次目录下的相对路径结构\n"
               "· 需要空间约 %s\n\n确认继续？"
               % (len(picked), dst, human_size(need)))
        if not self.app.mb.askyesno("确认拷贝", msg, icon="warning"):
            drop_created()
            return
        if not self.app.acquire(self):
            drop_created()
            return
        self._log("[i] 开始拷贝：%d 个文件 → %s" % (len(picked), dst))
        self.btn_copy.config(state="disabled")
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.app.progress_det(0, len(picked), "拷贝中…")
        stop = self.cancel
        stop.clear()
        post = self.app.post

        def work():
            try:
                r = copy_unique(picked, dst, stop,
                                lambda d, t: post(self.tag, "cprog", (d, t)))
                post(self.tag, "copied", r)
            except Exception:
                post(self.tag, "error", traceback.format_exc())

        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except Exception as e:
            self.app.release()
            self.app.progress_done()
            self._log("[x] 无法启动拷贝线程：%s" % e)
            self.app.mb.showerror(APP, "无法启动拷贝线程：\n%s" % e)
            return
        self.worker = worker

    def _copied(self, r):
        self.app.release()
        self.app.progress_done()
        self.btn_start.config(state="normal")
        self.btn_copy.config(state="disabled")
        self.btn_stop.config(state="disabled")
        text = ("拷贝完成：成功 %d，失败 %d，跳过 %d%s"
                % (r["ok"], r["fail"], r.get("skip", 0),
                   "（已中断）" if r["stopped"] else ""))
        self.stats.config(text=text)
        self.app.set_status(text)
        self._log("[OK] " + text)
        if r.get("manifest"):
            self._log("[i] 清单：%s" % r["manifest"])
        if r.get("manifest_error"):
            self._log("[!] 清单写入失败：%s" % r["manifest_error"])
        if r["fail"]:
            self.app.mb.showwarning(APP, "有 %d 个文件拷贝失败，详见清单或日志" % r["fail"])

    def _open_location(self, ev):
        """只有双击「相对路径」列才定位文件，双击其它列不动。"""
        if self.tree.identify_column(ev.x) != "#3":
            return
        it = self._by_path.get(self.tree.identify_row(ev.y))
        if it is None:
            return
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(it["path"])])
        except OSError as e:
            self._log("[!] 无法打开所在文件夹：%s" % e)

    # ------------------------------------------------------------ 消息

    def handle(self, kind, payload):
        if kind == "scan":
            stage, n = payload
            self.app.set_status("扫描中（%s）… 已发现 %d 个文件" % (stage, n))
        elif kind == "hash":
            d, t = payload
            self.app.progress_det(d, t, "比对中 %d/%d" % (d, t))
        elif kind == "scanned":
            self._on_scanned(*payload)
        elif kind == "done":
            self._render(*payload)
        elif kind == "cprog":
            d, t = payload
            self.app.progress_det(d, t, "拷贝中 %d/%d" % (d, t))
        elif kind == "copied":
            self._copied(payload)
        elif kind == "error":
            self.app.release()
            self.app.progress_done()
            self.btn_stop.config(state="disabled")
            self.btn_start.config(state="normal")
            self._log("[x] " + payload.splitlines()[-1])
            self.app.mb.showerror(APP, payload)
