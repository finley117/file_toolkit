import os

from util import scan_files

PHOTO_EXTS = {'jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'heic', 'heif', 'tif',
              'tiff', 'raw', 'cr2', 'nef', 'arw', 'dng', 'orf', 'rw2', 'srw'}

VIDEO_EXTS = {'mp4', 'mov', 'avi', 'mkv', 'flv', 'wmv', 'm4v', 'ts', 'webm',
              'mpg', 'mpeg', 'rm', 'rmvb', '3gp', 'ogv', 'm2ts', 'mts'}

AUDIO_EXTS = {'mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg', 'wma', 'ape', 'opus', 'aiff'}

TYPE_MAP = {'photo': PHOTO_EXTS, 'video': VIDEO_EXTS, 'audio': AUDIO_EXTS}

DEFAULT_KINDS = {'video'}


def classify(ext):
    for kind, exts in TYPE_MAP.items():
        if ext in exts:
            return kind
    return None


def scan(root, kinds=None, progress_cb=None, cancel=None):
    """扫描媒体文件，返回 (结果列表, 是否被取消)。

    遍历、长路径、链接与系统目录的跳过都在 util.scan_files；这里只做类型过滤。
    """
    kinds = set(kinds or DEFAULT_KINDS)
    results = []
    for path, name, _depth, st in scan_files(
            root, cancel=cancel,
            on_progress=(lambda n, cur: progress_cb(cur, n)) if progress_cb else None):
        stem, dot_ext = os.path.splitext(name)
        ext = dot_ext.lower().lstrip('.')
        kind = classify(ext)
        if kind is None or kind not in kinds:
            continue
        results.append((path, stem, ext, kind, st.st_size, st.st_mtime))
    return results, bool(cancel is not None and cancel.is_set())
