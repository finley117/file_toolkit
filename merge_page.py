"""子目录合并页：把某目录下所有子目录里的文件移动到该目录这一层。

- 顶层原有的文件不动；空子目录保留（可用「垃圾清理」页清掉）
- 重名按 `名字_001.ext` 递增，后缀在扩展名之前
- 预览只列出需要改名的文件，执行时移动全部
"""

import csv
import os
import threading
import time
import traceback
import tkinter as tk
from datetime import datetime
from tkinter import ttk

import config
from common import APP
from page_base import PageBase
from util import human_size, is_drive_root, long_path, scan_files, transfer


def _free_name(name, taken):
    """在 taken 里找一个没被占用的名字：原名 → 原名_001 → 原名_002 …"""
    low = name.lower()
    if low not in taken:
        taken.add(low)
        return name
    stem, ext = os.path.splitext(name)
    idx = 1
    while idx < 10000:
        cand = "%s_%03d%s" % (stem, idx, ext)
        low = cand.lower()
        if low not in taken:
            taken.add(low)
            return cand
        idx += 1
    raise RuntimeError("同名文件过多：%s" % name)


def plan_merge(root, include_hidden, stop=None, on_progress=None):
    """列出子目录里的文件并算好目标名，返回 (items, stats)。

    items: [{"src", "rel", "target", "renamed", "size"}]，按相对路径排序。
    """
    stop = stop or threading.Event()
    skipped = {}
    with os.scandir(long_path(root)) as it:
        taken = {e.name.lower() for e in it}      # 顶层已有的名字（文件 + 目录）

    rows = []
    for path, name, depth, st in scan_files(
            root, recursive=True, skip_hidden=not include_hidden,
            cancel=stop, stats=skipped,
            on_progress=(lambda n, cur: on_progress(n)) if on_progress else None):
        if depth == 0:
            continue                              # 顶层原有的不动
        rows.append((path, name, st.st_size))
        if on_progress is not None and len(rows) % 200 == 0:
            on_progress(len(rows))

    # 先按相对路径排序再分配名字：同名时谁先谁后是固定的，不会因遍历顺序而变
    rows.sort(key=lambda r: os.path.relpath(r[0], root).lower())
    items = []
    for path, name, size in rows:
        target = _free_name(name, taken)
        items.append({"src": path, "rel": os.path.relpath(path, root),
                      "target": target, "renamed": target != name,
                      "size": size})

    renamed = sum(1 for it in items if it["renamed"])
    return items, {"total": len(items), "renamed": renamed, "skipped": skipped}


def execute_merge(items, root, stop, on_progress):
    """把计划里的文件逐个移到顶层。返回统计与逐条记录。"""
    ok = fail = 0
    total = len(items)
    records = []
    for i, it in enumerate(items, 1):
        if stop.is_set():
            break
        dst = os.path.join(root, it["target"])
        try:
            good, why = transfer(it["src"], dst)
        except OSError as e:
            good, why = False, str(e)
        if good:
            ok += 1
            records.append([it["src"], dst, "成功", ""])
        else:
            fail += 1
            records.append([it["src"], dst, "失败", why])
        on_progress(i, total)
    return {"ok": ok, "fail": fail, "stopped": stop.is_set(), "records": records}


class MergePage(PageBase):
    tag = "merge"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.cancel = threading.Event()
        self.worker = None
        self.items = []
        self._valid = False          # 预览结果是否仍然对应当前参数
        self._plan_root = ""         # 本次预览对应的目录
        self._filling = False
        self._build_ui(parent)

    # ------------------------------------------------------------ 界面

    def _build_ui(self, parent):
        ttk_, tk = self.ttk, self.tk
        self.frame = ttk_.Frame(parent)

        self.log = tk.Text(self.frame, height=6, wrap="word", font=("Consolas", 9))
        self.log.pack(side="bottom", fill="x", padx=10, pady=(6, 10))

        wrap = ttk_.Frame(self.frame, padding=10)
        wrap.pack(fill="both", expand=True)

        row1 = ttk_.Frame(wrap)
        row1.pack(fill="x")
        ttk_.Label(row1, text="目录", width=8).pack(side="left")
        self.var_dir = tk.StringVar()
        self.ent_dir = ttk_.Entry(row1, textvariable=self.var_dir, width=58)
        self.ent_dir.pack(side="left", padx=8)
        ttk_.Button(row1, text="选择…", width=8, command=self._pick_dir).pack(side="left")
        self.var_hidden = tk.BooleanVar(value=bool(
            config.get_value(self.app.cfg, "merge.hidden", False)))
        self.chk_hidden = ttk_.Checkbutton(row1, text="包含隐藏/系统文件",
                                           variable=self.var_hidden,
                                           command=self._invalidate)
        self.chk_hidden.pack(side="left", padx=(12, 0))
        self.var_dir.trace_add("write", lambda *_: self._invalidate())
        self.var_hidden.trace_add("write", lambda *_: self._invalidate())

        row2 = ttk_.Frame(wrap)
        row2.pack(fill="x", pady=(8, 6))
        self.btn_preview = ttk_.Button(row2, text="预览", width=10, command=self._on_preview)
        self.btn_preview.pack(side="left")
        self.btn_run = ttk_.Button(row2, text="开始合并", width=12, style="Write.TButton",
                                   command=self._on_run, state="disabled")
        self.btn_run.pack(side="left", padx=8)
        self.btn_stop = ttk_.Button(row2, text="停止", width=8, command=self._on_stop,
                                    state="disabled")
        self.btn_stop.pack(side="left")
        self.stats = ttk_.Label(row2, text="预览只列出需要改名的文件；执行时移动全部")
        self.stats.pack(side="left", padx=12)

        table = ttk_.Frame(wrap)
        table.pack(fill="both", expand=True)
        self.tree = ttk_.Treeview(table, columns=("rel", "target", "size"),
                                  show="headings", height=12)
        for key, text, width, anchor in (("rel", "原路径（相对）", 520, "w"),
                                         ("target", "新文件名", 220, "w"),
                                         ("size", "大小", 90, "e")):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "rel"))
        sb = ttk_.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def set_enabled(self, flag):
        st = "normal" if flag else "disabled"
        self.ent_dir.config(state=st)
        self.chk_hidden.config(state=st)
        self.btn_preview.config(state=st)
        self.btn_stop.config(state="disabled")
        if flag and self._valid and self.items:
            self.btn_run.config(state="normal")
        else:
            self.btn_run.config(state="disabled")

    def request_stop(self):
        self.cancel.set()
        return self.worker

    def save_cfg(self):
        config.set_value(self.app.cfg, "merge.hidden", bool(self.var_hidden.get()))

    def _log(self, msg):
        self.append_log(self.log, msg)

    def _pick_dir(self):
        d = self.app.fd.askdirectory(title="选择要合并的目录")
        if d:
            self.var_dir.set(os.path.normpath(d))

    def _invalidate(self):
        """目录或选项变了，旧预览作废。"""
        if self.app.busy:
            return
        self._valid = False
        self.items = []
        self.tree.delete(*self.tree.get_children())
        self.btn_run.config(state="disabled")

    # ------------------------------------------------------------ 预览

    def _on_preview(self):
        root = self.var_dir.get().strip()
        if not root or not os.path.isdir(root):
            self.app.mb.showerror(APP, "请先选择有效目录")
            return
        if is_drive_root(root):
            self.app.mb.showerror(APP, "暂不支持盘根，请选择盘内的具体目录")
            return
        if not self.app.acquire(self):
            return
        self.cancel.clear()
        self.items = []
        self._valid = False
        self.tree.delete(*self.tree.get_children())
        self.btn_run.config(state="disabled")
        self.btn_preview.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.app.progress_start("扫描子目录…")
        self._log("[i] 开始预览：%s" % root)
        include_hidden = bool(self.var_hidden.get())
        t0 = time.time()
        stop = self.cancel
        post = self.app.post

        def work():
            try:
                items, stats = plan_merge(
                    root, include_hidden, stop=stop,
                    on_progress=lambda n: post(self.tag, "scan", (n,)))
                post(self.tag, "planned", (items, stats, time.time() - t0, root))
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

    def _on_planned(self, items, stats, used, root):
        self.app.release()
        self.app.progress_done()
        self.btn_preview.config(state="normal")
        self.btn_stop.config(state="disabled")
        if self.cancel.is_set():       # 预览开始时已置 _valid=False、清表，这里只提示
            self._log("[!] 预览已停止，结果不完整，请重新预览")
            return
        if root != self.var_dir.get().strip():
            self._valid = False
            self.items = []
            self._log("[!] 目录已改动，本次预览作废，请重新预览")
            return
        self.items = items
        self._plan_root = root
        self._valid = True
        self.tree.delete(*self.tree.get_children())
        for it in items:
            if it["renamed"]:
                self.tree.insert("", "end", values=(it["rel"], it["target"],
                                                    human_size(it["size"])))
        self.btn_run.config(state="normal" if items else "disabled")

        skip_txt = "，".join("%s %d" % (k, v) for k, v in sorted(stats["skipped"].items()))
        text = ("子目录内共 %d 个文件，需要改名 %d 个%s"
                % (stats["total"], stats["renamed"], ("；跳过：" + skip_txt) if skip_txt else ""))
        self.stats.config(text=text)
        self._log("[i] 预览完成（%.1fs）：%s" % (used, text))
        if not items:
            self._log("[i] 没有可合并的文件（子目录里没有文件，或都被过滤掉了）")

    # ------------------------------------------------------------ 执行

    def _on_run(self):
        if not self._valid or not self.items:
            return
        root = self._plan_root
        if not root or not os.path.isdir(root):
            self.app.mb.showerror(APP, "目录已失效，请重新预览")
            return
        n_all = len(self.items)
        n_ren = sum(1 for it in self.items if it["renamed"])
        sample = "\n".join("· %s → %s" % (it["rel"], it["target"])
                           for it in self.items[:10])
        more = "\n……另有 %d 个" % (n_all - 10) if n_all > 10 else ""
        msg = ("将把 %d 个文件移动到：\n%s\n\n其中 %d 个会改名。\n\n%s%s\n\n继续？"
               % (n_all, root, n_ren, sample, more))
        if not self.app.mb.askyesno("确认合并", msg, icon="warning"):
            return
        if not self.app.acquire(self):
            return
        self.cancel.clear()
        self.btn_run.config(state="disabled")
        self.btn_preview.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.app.progress_det(0, n_all, "合并中…")
        self._log("[i] 开始合并：%d 个文件" % n_all)
        t0 = time.time()
        items = list(self.items)
        stop = self.cancel
        post = self.app.post

        def work():
            try:
                res = execute_merge(items, root, stop,
                                    lambda d, t: post(self.tag, "mprog", (d, t)))
                ledger, err = self._write_ledger(res["records"])
                post(self.tag, "done", (res, ledger, err, time.time() - t0))
            except Exception:
                post(self.tag, "error", traceback.format_exc())

        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except Exception as e:
            self.app.release()
            self.app.progress_done()
            self._log("[x] 无法启动合并线程：%s" % e)
            self.app.mb.showerror(APP, "无法启动合并线程：\n%s" % e)
            return
        self.worker = worker

    def _on_done(self, res, ledger, ledger_err, used):
        self.app.release()
        self.app.progress_done()
        self._valid = False
        self.items = []
        self.tree.delete(*self.tree.get_children())
        self.btn_preview.config(state="normal")
        self.btn_run.config(state="disabled")
        self.btn_stop.config(state="disabled")
        text = ("合并完成：成功 %d，失败 %d%s，耗时 %.1fs"
                % (res["ok"], res["fail"],
                   "（已停止）" if res["stopped"] else "", used))
        self.stats.config(text=text)
        self._log("[OK] " + text)
        if ledger_err:
            self._log("[!] 台账写入失败：%s" % ledger_err)
        elif ledger:
            self._log("[i] 台账：%s" % ledger)
        self._log("[i] 子目录里的空目录保留了，需要的话用「垃圾清理」页清掉")
        if res["fail"]:
            self.app.mb.showwarning(APP, "有 %d 个文件移动失败，详见台账或日志" % res["fail"])

    def _write_ledger(self, records):
        """写台账；返回 (路径, 错误说明)。只在工作线程里调用。"""
        if not records:
            return None, ""
        path = os.path.join(os.path.dirname(config.config_path()),
                            "子目录合并台账_%s.csv" % datetime.now().strftime("%Y%m%d_%H%M%S"))
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["时间", "原路径", "新路径", "结果", "说明"])
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for src, dst, result, note in records:
                    w.writerow([stamp, src, dst, result, note])
        except OSError as e:
            return None, str(e)
        return path, ""

    def _on_stop(self):
        if self.app.busy:
            self.cancel.set()
            self.btn_stop.config(state="disabled")
            self.app.set_status("正在停止…")

    # ------------------------------------------------------------ 消息

    def handle(self, kind, payload):
        if kind == "scan":
            n, = payload
            self.app.set_status("扫描子目录…已发现 %d 个文件" % n)
        elif kind == "mprog":
            d, t = payload
            self.app.progress_det(d, t, "合并中 %d/%d" % (d, t))
        elif kind == "planned":
            self._on_planned(*payload)
        elif kind == "done":
            self._on_done(*payload)
        elif kind == "error":
            self.app.release()
            self.app.progress_done()
            self.btn_stop.config(state="disabled")
            self.btn_preview.config(state="normal")
            self.btn_run.config(state="normal" if (self._valid and self.items) else "disabled")
            self._log("[x] " + payload.splitlines()[-1])
            self.app.mb.showerror(APP, payload)
