"""垃圾清理页：扫描空文件夹 + 小于 N KB 的文件，勾选后**移动**到回收目录。

不做真删除；回收目录里分 files / dirs 两个子目录，重名自动加序号，结束后写台账。
"""

import csv
import os
import threading
import traceback
from datetime import datetime

import config
import empty_dirs
from common import APP
from page_base import PageBase
from util import human_size, is_drive_root, paths_overlap


class CleanupPage(PageBase):
    tag = "clean"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.cancel = threading.Event()
        self.worker = None
        self.items = []
        self._filling = False          # 正在分批插表
        self._render_token = 0
        self._auto_recycle = ""        # 自动填过的回收目录，换目录时跟着换
        self._build_ui(parent)

    # ------------------------------------------------------------ 界面

    def _build_ui(self, parent):
        ttk, tk = self.ttk, self.tk
        self.frame = ttk.Frame(parent)

        self.log = tk.Text(self.frame, height=6, wrap="word", font=("Consolas", 9))
        self.log.pack(side="bottom", fill="x", padx=10, pady=(6, 10))

        wrap = ttk.Frame(self.frame, padding=10)
        wrap.pack(fill="both", expand=True)

        row1 = ttk.Frame(wrap)
        row1.pack(fill="x")
        ttk.Label(row1, text="目录", width=8).pack(side="left")
        self.var_dir = tk.StringVar()
        ttk.Entry(row1, textvariable=self.var_dir, width=60).pack(side="left", padx=8)
        ttk.Button(row1, text="选择…", width=8, command=self._pick_dir).pack(side="left")
        ttk.Label(row1, text="小于").pack(side="left", padx=(14, 4))
        self.var_kb = tk.IntVar(value=1)
        self.sp_kb = ttk.Spinbox(row1, from_=0, to=1024 * 1024, width=6,
                                 textvariable=self.var_kb)
        self.sp_kb.pack(side="left")
        ttk.Label(row1, text="KB 的文件").pack(side="left", padx=(4, 0))

        row2 = ttk.Frame(wrap)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Label(row2, text="回收目录", width=8).pack(side="left")
        self.var_recycle = tk.StringVar()
        ttk.Entry(row2, textvariable=self.var_recycle, width=60).pack(side="left", padx=8)
        ttk.Button(row2, text="选择…", width=8, command=self._pick_recycle).pack(side="left")
        # 换了扫描目录就把回收目录清空，下次扫描按新目录重新自动填
        self.var_dir.trace_add("write", self._on_dir_changed)

        row3 = ttk.Frame(wrap)
        row3.pack(fill="x", pady=(8, 6))
        self.btn_scan = ttk.Button(row3, text="扫描", width=10, command=self._on_scan)
        self.btn_scan.pack(side="left")
        self.btn_move = ttk.Button(row3, text="移动到回收", width=12, style="Write.TButton",
                                   command=self._on_move, state="disabled")
        self.btn_move.pack(side="left", padx=8)
        self.btn_stop = ttk.Button(row3, text="停止", width=8, command=self._on_stop,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=8)
        self.btn_all = ttk.Button(row3, text="全选", width=6,
                                  command=lambda: self._set_all(True))
        self.btn_all.pack(side="left", padx=(12, 0))
        self.btn_none = ttk.Button(row3, text="全不选", width=7,
                                   command=lambda: self._set_all(False))
        self.btn_none.pack(side="left", padx=6)
        self.lbl_info = ttk.Label(row3, text="只移动、不删除；单击一行切换勾选")
        self.lbl_info.pack(side="left", padx=12)

        box = ttk.Frame(wrap)
        box.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(box, columns=("sel", "kind", "size", "path"),
                                 show="headings", height=12)
        self.tree.heading("sel", text="选")
        self.tree.heading("kind", text="类型")
        self.tree.heading("size", text="大小")
        self.tree.heading("path", text="路径")
        self.tree.column("sel", width=40, anchor="center")
        self.tree.column("kind", width=70, anchor="center")
        self.tree.column("size", width=80, anchor="e")
        self.tree.column("path", width=620, anchor="w")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._on_click)

    def set_enabled(self, flag):
        state = "normal" if flag else "disabled"
        self.btn_scan.config(state=state)
        for w in (self.btn_all, self.btn_none):
            w.config(state=state)
        self.btn_stop.config(state="disabled")
        if flag and self.items:
            self.btn_move.config(state="normal")
        else:
            self.btn_move.config(state="disabled")

    def request_stop(self):
        """关窗前让扫描 / 移动停下来。"""
        self.cancel.set()
        return self.worker

    def _log(self, msg):
        self.append_log(self.log, msg)

    def _on_dir_changed(self, *_):
        """换了扫描目录：回收目录回到空，下次扫描按新目录重新填。"""
        self._auto_recycle = ""
        if self.var_recycle.get():
            self.var_recycle.set("")

    def _pick_dir(self):
        d = self.app.fd.askdirectory(title="选择要清理的目录")
        if d:
            self.var_dir.set(os.path.normpath(d))

    def _pick_recycle(self):
        d = self.app.fd.askdirectory(title="选择回收目录（不存在会自动创建）")
        if d:
            self.var_recycle.set(os.path.normpath(d))

    # ------------------------------------------------------------ 勾选

    def _on_click(self, ev):
        row = self.tree.identify_row(ev.y)
        if not row or self.app.busy:
            return
        try:
            idx = int(row)
        except ValueError:
            return
        it = self.items[idx]
        it["checked"] = not it["checked"]
        self.tree.set(row, "sel", "☑" if it["checked"] else "☐")
        self._update_stats()

    def _set_all(self, flag):
        if self.app.busy or self._filling or not self.items:
            return
        for idx, it in enumerate(self.items):
            it["checked"] = flag
            self.tree.set(str(idx), "sel", "☑" if flag else "☐")
        self._update_stats()

    def _checked(self):
        return [it for it in self.items if it["checked"]]

    def _update_stats(self):
        files = sum(1 for it in self.items if it["kind"] == "file")
        dirs = len(self.items) - files
        pick = len(self._checked())
        self.lbl_info.config(text="共 %d 项（文件 %d / 目录 %d），已勾选 %d"
                             % (len(self.items), files, dirs, pick))

    # ------------------------------------------------------------ 扫描

    def _on_scan(self):
        src = self.var_dir.get().strip()
        if not src or not os.path.isdir(src):
            self.app.mb.showerror(APP, "请先选择要清理的目录")
            return
        if is_drive_root(src):
            self.app.mb.showerror(APP, "不能扫描盘根，请选择盘根下的目录")
            return
        try:
            kb = max(0, int(self.var_kb.get()))
        except Exception:
            self.app.mb.showerror(APP, "「小于 N KB」必须填数字")
            return
        # 回收目录留空或是上次自动填的：按当前目录重新填一个（稳定的名字，重复扫描不会散成多个）
        cur_rec = self.var_recycle.get().strip()
        if not cur_rec or cur_rec == self._auto_recycle:
            auto = "%s_回收" % src.rstrip("\\/")
            self.var_recycle.set(auto)
            self._auto_recycle = auto
        recycle = self.var_recycle.get().strip()
        if paths_overlap(src, recycle):
            self.app.mb.showerror(APP, "回收目录不能选在被扫描目录里面，请换一个位置")
            return
        if not self.app.acquire(self):
            return
        self.cancel.clear()
        self.items = []
        self._render_token += 1        # 作废还没插完的旧列表
        self._filling = False
        self.tree.delete(*self.tree.get_children())
        self.btn_move.config(state="disabled")
        self.btn_scan.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.app.progress_start("扫描空文件夹与小文件…")
        self._log("[i] 开始扫描：%s（小于 %d KB）" % (src, kb))
        min_bytes = kb * 1024
        post = self.app.post

        def work():
            try:
                items, stats = empty_dirs.scan_junk(
                    src, min_bytes, cancel=self.cancel,
                    on_progress=lambda n, cur, m: post(self.tag, "prog", (n, m)))
                post(self.tag, "scan_done", (items, stats))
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

    def _on_scan_done(self, items, stats):
        self.app.release()
        self.app.progress_done()
        self.btn_scan.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.items = items
        for it in items:
            # 隐藏/系统文件、缩略图缓存默认不勾，其余默认勾选
            it["checked"] = not (it["hidden"] or it.get("thumb"))
        self.tree.delete(*self.tree.get_children())
        self.btn_move.config(state="disabled")
        self._filling = True
        self._render_token += 1
        self._fill_rows(0, self._render_token)

        skip = "，".join("%s %d" % (k, v) for k, v in sorted(stats.items()))
        files = sum(1 for it in items if it["kind"] == "file")
        self._log("[i] 扫描完成：空文件夹 %d 个、小文件 %d 个%s%s"
                  % (len(items) - files, files, ("；跳过：" + skip) if skip else "",
                     "（已停止，结果不完整）" if self.cancel.is_set() else ""))
        hid = sum(1 for it in items if it["hidden"])
        if hid:
            self._log("[i] 其中 %d 个是隐藏/系统文件，默认未勾选" % hid)
        thumb = sum(1 for it in items if it.get("thumb"))
        if thumb:
            self._log("[i] 其中 %d 个是缩略图缓存（Thumbs.db 之类），默认未勾选" % thumb)
        if stats.get("隐藏目录"):
            self._log("[i] 另有 %d 个隐藏空目录未处理（跳过）" % stats["隐藏目录"])

    def _fill_rows(self, start, token):
        """分批插表，几万条也不会一次卡住界面。"""
        if token != self._render_token:
            return
        end = min(start + 400, len(self.items))
        for idx in range(start, end):
            it = self.items[idx]
            if it["kind"] == "dir":
                kind = "空文件夹"
            else:
                kind = "缩略图" if it.get("thumb") else "文件"
            size = "" if it["size"] is None else human_size(it["size"])
            self.tree.insert("", "end", iid=str(idx),
                             values=("☑" if it["checked"] else "☐", kind, size, it["path"]))
        if end < len(self.items):
            self.frame.after(1, lambda: self._fill_rows(end, token))
        else:
            self._filling = False
            self.btn_move.config(state="normal" if self.items else "disabled")
            self._update_stats()

    # ------------------------------------------------------------ 移动

    def _on_move(self):
        if self._filling:
            return                     # 列表还没插完，等它插完再动
        picked = self._checked()
        if not picked:
            self.app.mb.showinfo(APP, "没有勾选任何条目")
            return
        src = self.var_dir.get().strip()
        if not src:
            self.app.mb.showerror(APP, "请先选择要清理的目录")
            return
        recycle = self.var_recycle.get().strip()
        if not recycle:
            self.app.mb.showerror(APP, "请先指定回收目录")
            return
        recycle = os.path.abspath(recycle)
        if paths_overlap(src, recycle):
            self.app.mb.showerror(APP, "回收目录不能选在被扫描目录里面，请换一个位置")
            return
        files_dir = os.path.join(recycle, "files")
        dirs_dir = os.path.join(recycle, "dirs")
        n_file = sum(1 for it in picked if it["kind"] == "file")
        n_dir = len(picked) - n_file
        sample = "\n".join("· " + it["path"] for it in picked[:10])
        more = "\n……另有 %d 项" % (len(picked) - 10) if len(picked) > 10 else ""
        msg = ("将移动 %d 项到回收目录（不删除，可从回收目录取回）：\n\n"
               "· 文件 %d 个 → %s\n· 空文件夹 %d 个 → %s\n\n%s%s\n\n继续？"
               % (len(picked), n_file, files_dir, n_dir, dirs_dir, sample, more))
        if not self.app.mb.askyesno("确认移动", msg, icon="warning"):
            return
        if not self.app.acquire(self):
            return
        self.cancel.clear()
        self.btn_scan.config(state="disabled")
        self.btn_move.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.app.progress_start("移动到回收目录…")
        post = self.app.post

        def work():
            try:
                res = empty_dirs.move_items(
                    picked, files_dir, dirs_dir, cancel=self.cancel,
                    on_progress=lambda d, t: post(self.tag, "mprog", (d, t)))
                ledger, err = self._write_ledger(res["records"])
                post(self.tag, "move_done", (res, ledger, err))
            except Exception:
                post(self.tag, "error", traceback.format_exc())

        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except Exception as e:
            self.app.release()
            self.app.progress_done()
            self._log("[x] 无法启动移动线程：%s" % e)
            self.app.mb.showerror(APP, "无法启动移动线程：\n%s" % e)
            return
        self.worker = worker

    def _on_move_done(self, res, ledger, ledger_err=""):
        self.app.release()
        self.app.progress_done()
        self.items = []
        self.tree.delete(*self.tree.get_children())
        self.btn_scan.config(state="normal")
        self.btn_move.config(state="disabled")
        self.btn_stop.config(state="disabled")
        text = "移动完成：成功 %d，失败 %d，跳过 %d%s" % (
            res["ok"], res["failed"], res["skipped"],
            "（已停止）" if res["stopped"] else "")
        self.lbl_info.config(text=text)
        if ledger_err:
            self._log("[!] 台账写入失败：%s" % ledger_err)
        self._log("[OK] " + text + (("，台账：%s" % ledger) if ledger else ""))

    def _write_ledger(self, records):
        """写台账；返回 (路径, 错误说明)。只在工作线程里调用，不碰界面。"""
        if not records:
            return None, ""
        path = os.path.join(os.path.dirname(config.config_path()),
                            "垃圾清理台账_%s.csv" % datetime.now().strftime("%Y%m%d_%H%M%S"))
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["时间", "类型", "原路径", "新路径", "结果", "说明"])
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for kind, src, dst, result, note in records:
                    w.writerow([stamp, kind, src, dst, result, note])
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
        if kind == "prog":
            n, m = payload
            self.app.set_status("扫描中…已检查 %d 个目录，发现 %d 项" % (n, m))
        elif kind == "mprog":
            d, t = payload
            self.app.progress_det(d, t, "移动到回收目录 %d/%d" % (d, t))
        elif kind == "scan_done":
            self._on_scan_done(*payload)
        elif kind == "move_done":
            self._on_move_done(*payload)
        elif kind == "error":
            self.app.release()
            self.app.progress_done()
            self.btn_stop.config(state="disabled")
            self.btn_scan.config(state="normal")
            self.btn_move.config(state="normal" if self.items else "disabled")
            self._log("[x] " + payload.splitlines()[-1])
            self.app.mb.showerror(APP, payload)
