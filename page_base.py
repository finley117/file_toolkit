"""各页签的共同基类。

所有页签都是「放一个 Frame 进 Notebook，界面里只跟 self.app 打交道」。基类把重复的初始化
（保存 app 引用、把 ttk/tk/mb/fd/root 从 app 取过来）收归一处，并给
handle / request_stop / save_cfg / load_cfg 提供空默认实现，这样 App 就能无差别地遍历所有页签调用，
不用再写 `self.chk.xxx / self.ded.xxx` 这种特判。

继承时只要实现 `_build_ui(parent)`（建界面）和 `set_enabled(flag)`（运行锁定时禁用控件）。
"""


class PageBase:
    tag = ""  # 子线程回传消息时用来派发到本页签

    def __init__(self, parent, app):
        self.app = app
        self.parent = parent
        self.ttk = app.ttk
        self.tk = app.tk
        self.mb = app.mb
        self.fd = app.fd
        self.root = app.root

    def _build_ui(self, parent):
        raise NotImplementedError

    def set_enabled(self, flag):
        raise NotImplementedError

    def request_stop(self):
        """关窗时给各页签一次停下来的机会；返回正在跑的工作线程（没有就 None）。"""
        return None

    def append_log(self, widget, msg, limit=2000):
        """往界面消息框追加一行；超过 limit 行就截掉最早的，避免越积越卡。"""
        try:
            if not widget.winfo_exists():
                return
            widget.insert("end", str(msg) + "\n")
            lines = int(widget.index("end-1c").split(".")[0])
            if lines > limit:
                widget.delete("1.0", "%d.0" % (lines - limit + 1))
            widget.see("end")
        except self.tk.TclError:
            pass

    def handle(self, kind, payload):
        """子线程通过 app.post 回传的消息；不需要接收的页签留空即可。"""

    def save_cfg(self):
        """关窗时写回配置；不需要落盘的页签留空即可。"""

    def load_cfg(self):
        """启动时读回配置；不需要的页签留空即可。"""
