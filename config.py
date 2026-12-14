"""配置层：config.json 读写。

四个页签各占一段：app（共用条与窗口）、checker（查重清理）、dedup（查重(关键字)）、
photo（照片重命名）。没有"恢复默认"按钮——想让某项回到初始，直接删掉 config.json
（文件不存在时全部走 DEFAULTS）。

设计要点：
- 缺失或损坏一律返回默认值，不抛异常，保证主程序能起来
- 写入用「临时文件 + replace」原子替换，避免写一半断电留下坏文件
- 读取时与默认值递归合并，旧版本缺字段也能用
"""

import json
import os
import sys
import tempfile

CONFIG_NAME = "config.json"

DEFAULTS = {
    "version": 1,
    "app": {
        "algo": "xxh3-128",
        "workers": 4,
        "geometry": "",
        "last_tab": 0,
        "ffprobe_path": "",
    },
    "checker": {
        "min_kb": 1,
        "hidden": False,
        "only_extra": True,
    },
    "unique": {
        "fast": False,
    },
    "merge": {
        "hidden": False,
    },
    "photo": {
        "template": "{type}_{date}_{time}",
        "include_subdir": True,
        "date_basis": "拍摄日期",
        "alternate_date": "保留原文件名",
        "skip_extensions": "",
    },
    "dedup": {
        "keyword_rule": "",
        "min_kb": 1,
        "keep": "最早优先",
    },
}

# 这些字段以前会记住上次选的目录；现在目录框每次启动都是空的，读入时一并丢掉，
# 免得旧配置里还留着一堆没用的绝对路径。
_UNUSED_KEYS = (("checker", "base"), ("checker", "extra"), ("checker", "out"),
                ("photo", "source_dir"),
                ("unique", "use_hash"),
                ("dedup", "src"), ("dedup", "dst"), ("dedup", "quar"))


def _drop_unused(cfg):
    for section, key in _UNUSED_KEYS:
        part = cfg.get(section)
        if isinstance(part, dict):
            part.pop(key, None)
    return cfg


def config_path():
    """配置文件与 exe（或源码目录）同级，保持绿色版特性。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, CONFIG_NAME)


def _deep_merge(base, override):
    """把 override 合并进 base 的副本；只合并 dict，列表与标量整体替换。"""
    out = dict(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


LOAD_NOTE = ""        # 最近一次读配置出的问题，界面拿去提示


def _defaults():
    return _drop_unused(json.loads(json.dumps(DEFAULTS)))


def _quarantine(path):
    """读不出来就把原文件改名留档；否则关窗时默认值会把它盖掉，设置再也找不回。"""
    bad = path + ".bad"
    try:
        os.replace(path, bad)
    except OSError:
        return ""
    return bad


def load(path=None):
    global LOAD_NOTE
    LOAD_NOTE = ""
    path = path or config_path()
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except OSError:
        return _defaults()                  # 没有文件 / 读不了：正常情况，不留档
    except ValueError:                      # 含 UnicodeDecodeError：内容坏了
        bad = _quarantine(path)
        LOAD_NOTE = ("配置文件读不出来，已另存为 %s，本次使用默认设置"
                     % os.path.basename(bad) if bad else
                     "配置文件读不出来，本次使用默认设置")
        return _defaults()
    if not isinstance(data, dict):
        bad = _quarantine(path)
        LOAD_NOTE = ("配置文件内容不是对象，已另存为 %s，本次使用默认设置"
                     % os.path.basename(bad) if bad else
                     "配置文件内容不是对象，本次使用默认设置")
        return _defaults()
    return _drop_unused(_deep_merge(DEFAULTS, data))


def save(cfg, path=None):
    path = path or config_path()
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".config-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except OSError:
        return False


def get_value(cfg, dotted, default=None):
    """按 "photo.template" 这种点号路径取值。"""
    cur = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def set_value(cfg, dotted, value):
    parts = dotted.split(".")
    cur = cfg
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value
