"""一键打包：读版本号 → 校验 CHANGELOG → 打包 → 平铺到 dist → 清理。

用法：
    python build.py             # 只打 onedir（平时够用）
    python build.py --onefile   # 同时打 onefile（必须先 onedir 后 onefile）
    python build.py --smoke     # 打完自动启动一次，确认能起来
    python build.py --keep-temp # 不删临时目录、旧 _internal 改名留档（批量删除受限的环境用）

为什么要写它：
  1. 手打 PyInstaller 命令容易漏 --hidden-import，漏了在 exe 里是运行时才报错；
  2. 直接清空 dist 会顺手删掉 media_index.db / config.json——那是用户的运行数据，
     不是构建产物（踩过一次），所以这里先挪走、打完再放回。
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, "dist")
STAGE = os.path.join(ROOT, "_stage")
APP = "FileToolkit"
HIDDEN = ["piexif", "exifread", "PIL.Image"]
RUNTIME_FILES = ["media_index.db", "config.json"]


def read_version():
    """版本号只在 common.py 的 VER 常量里定义，这里读同一处。"""
    with open(os.path.join(ROOT, "common.py"), encoding="utf-8") as f:
        m = re.search(r'^VER\s*=\s*"([^"]+)"', f.read(), re.M)
    return m.group(1) if m else None


def changelog_has(ver):
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
        return ("## v%s" % ver) in f.read()


def find_heic(dist):
    """产物里与 HEIC 相关的文件；空列表表示没带上 HEIC 支持。"""
    hits = []
    for cur, _dirs, files in os.walk(os.path.join(dist, "_internal")):
        for name in files:
            if "heif" in name.lower():
                hits.append(os.path.join(cur, name))
    return hits


def run(cmd):
    print("  $ " + " ".join(cmd))
    if subprocess.call(cmd, cwd=ROOT) != 0:
        raise SystemExit("命令失败，已中止")


def pyinstaller(mode, stage):
    name = "%s_%s" % (APP, mode)
    distpath = stage if mode == "onedir" else DIST
    cmd = [sys.executable, "-m", "PyInstaller", "--%s" % mode, "--windowed", "--noconfirm",
           "--name", name, "file_toolkit.py",
           "--distpath", distpath,
           "--workpath", os.path.join(ROOT, "build_%s" % mode),
           "--specpath", os.path.join(ROOT, "build_%s" % mode)]
    for h in HIDDEN:
        cmd += ["--hidden-import", h]
    run(cmd)
    return os.path.join(distpath, name)


def backup_runtime():
    """把 dist 里的运行数据先挪到一边（改名加 .keep），打完再放回原位。"""
    saved = {}
    for name in RUNTIME_FILES:
        src = os.path.join(DIST, name)
        if os.path.isfile(src):
            tmp = src + ".keep"
            shutil.move(src, tmp)
            saved[name] = tmp
    return saved


def restore_runtime(saved):
    for name, tmp in saved.items():
        shutil.move(tmp, os.path.join(DIST, name))


def show_products():
    total = 0
    for name in sorted(os.listdir(DIST)):
        if name.startswith("_internal_old"):
            continue                      # 留档目录不算产物体积
        full = os.path.join(DIST, name)
        if os.path.isfile(full):
            size = os.path.getsize(full)
            total += size
            print("  %-30s %8.2f MB" % (name, size / 1048576))
        else:
            files = [os.path.join(r, f) for r, _, fs in os.walk(full) for f in fs]
            size = sum(os.path.getsize(f) for f in files)
            total += size
            print("  %-30s %d 个文件 / %.2f MB" % (name + os.sep, len(files), size / 1048576))
    print("  合计 %.2f MB" % (total / 1048576))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onefile", action="store_true", help="同时打 onefile")
    ap.add_argument("--smoke", action="store_true", help="打完启动一次确认能起来")
    ap.add_argument("--keep-temp", action="store_true",
                    help="临时目录不删、旧 _internal 改名留档（批量删除受限的环境用）")
    args = ap.parse_args()

    ver = read_version()
    if not ver:
        raise SystemExit("读不到 common.py 里的 VER")
    if not changelog_has(ver):
        raise SystemExit("CHANGELOG.md 里没有 v%s 小节，先补记录再打包" % ver)
    print("版本：v%s" % ver)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    stage = os.path.join(ROOT, "_stage_%s" % stamp) if args.keep_temp else STAGE
    if not args.keep_temp:
        shutil.rmtree(STAGE, ignore_errors=True)
    for mode in ("onedir", "onefile"):
        shutil.rmtree(os.path.join(ROOT, "build_%s" % mode), ignore_errors=True)
    os.makedirs(DIST, exist_ok=True)
    saved = backup_runtime()
    try:
        print("[1/3] 打包 onedir")
        out = pyinstaller("onedir", stage)
        exe_name = "%s_onedir.exe" % APP
        internal = os.path.join(DIST, "_internal")
        new_internal = "%s_new_%s" % (internal, stamp)
        try:
            # 新树先拷到旁边，再靠改名换上去；中途失败 dist 还是原来那一份
            shutil.copytree(os.path.join(out, "_internal"), new_internal)
            shutil.copy2(os.path.join(out, exe_name), os.path.join(DIST, exe_name))
        except Exception:
            shutil.rmtree(new_internal, ignore_errors=True)
            raise
        old_internal = ""
        if os.path.isdir(internal):
            old_internal = "%s_old_%s" % (internal, stamp)
            os.replace(internal, old_internal)      # 改名是 O(1)，不触发批量删除
        os.replace(new_internal, internal)
        if old_internal:
            if args.keep_temp:
                print("     旧 _internal 已改名：%s（可手动删除）" % os.path.basename(old_internal))
            else:
                shutil.rmtree(old_internal, ignore_errors=True)
        if args.keep_temp:
            print("     临时目录保留：%s（可手动删除）" % os.path.basename(stage))
        else:
            shutil.rmtree(stage, ignore_errors=True)

        # HEIC 是照片页的必需能力，缺了不报错、只是静默降级，所以在这里拦一道
        heic = find_heic(DIST)
        if not heic:
            raise SystemExit("产物里没有 HEIC 支持（pillow_heif / libheif）："
                             "检查打包参数，必要时加 --collect-all pillow_heif")
        print("      HEIC 支持已就位：%s"
              % "、".join(sorted(os.path.basename(p) for p in heic)))

        if args.onefile:
            print("[2/3] 打包 onefile")
            pyinstaller("onefile", stage)
        else:
            print("[2/3] onefile 跳过（需要时加 --onefile）")
            stale = os.path.join(DIST, "%s_onefile.exe" % APP)
            if os.path.isfile(stale):      # 旧版单文件留在 dist 里会被误当成品发出去
                try:
                    os.remove(stale)
                    print("      已删除旧版 %s" % os.path.basename(stale))
                except OSError as e:
                    print("      旧版 %s 删不掉（是否正在运行？）：%s" % (os.path.basename(stale), e))
    finally:
        restore_runtime(saved)
        for d in ("build_onedir", "build_onefile", "__pycache__"):
            shutil.rmtree(os.path.join(ROOT, d), ignore_errors=True)

    print("[3/3] 产物：")
    show_products()

    if args.smoke:
        exe = os.path.join(DIST, "%s_onedir.exe" % APP)
        print("启动冒烟：%s" % exe)
        proc = subprocess.Popen([exe])
        time.sleep(5)
        alive = proc.poll() is None
        if alive:
            proc.terminate()
        print("  5 秒后仍在运行：%s" % alive)
        if not alive:
            raise SystemExit("exe 启动后立刻退出，检查是不是漏了依赖")
    return 0


if __name__ == "__main__":
    sys.exit(main())
