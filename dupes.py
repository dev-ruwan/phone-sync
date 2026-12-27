"""Finds photos or videos on this PC that are exact copies of each other, and removes the extras."""
import hashlib
import os

import winshell
from adb import Cancelled

KINDS = {
    "photos": set("jpg jpeg png gif webp heic heif avif bmp tif tiff dng raw cr2 nef arw".split()),
    # No "ts": outside phones it usually means program source code.
    "videos": set("mp4 mov mkv avi webm 3gp m4v mpg mpeg wmv".split()),
}
HEAD = 1 << 16
BLOCK = 1 << 20
HIDDEN, SYSTEM = 0x2, 0x4
ONLINE_ONLY = 0x1000 | 0x40000 | 0x400000  # cloud files that would be downloaded when read


def media(root, types, skipped, cancel):
    """Yield (path, stat) for each visible file of the given types under root. Problems are added to skipped."""
    stack = [root]
    while stack:
        folder = stack.pop()
        if cancel.is_set():
            raise Cancelled()
        try:
            with os.scandir(folder) as entries:
                for e in entries:
                    if e.name.startswith((".", "$")) or e.is_symlink() or e.is_junction():
                        continue
                    attrs = e.stat().st_file_attributes
                    if e.is_dir():
                        if not attrs & (HIDDEN | SYSTEM):
                            stack.append(e.path)
                    elif e.name.rpartition(".")[2].lower() in types:
                        if attrs & ONLINE_ONLY:
                            skipped.append(f"{e.path}: stored online only")
                            continue
                        try:
                            yield e.path, os.stat(e.path)  # unlike e.stat(), includes the file's identity
                        except OSError:
                            skipped.append(f"{e.path}: could not be read")
        except OSError:
            skipped.append(f"{folder}: could not be read")


def digest(path, limit, cancel, read=None):
    h = hashlib.blake2b(digest_size=20)
    with open(path, "rb") as f:
        if limit:
            h.update(f.read(limit))
        else:
            while data := f.read(BLOCK):
                if cancel.is_set():
                    raise Cancelled()
                h.update(data)
                if read:
                    read(len(data))
    return h.digest()


def split(paths, limit, skipped, cancel, tick=None, read=None):
    """Group paths whose first bytes (or whole contents, without a limit) are the same."""
    groups = {}
    for path in paths:
        if cancel.is_set():
            raise Cancelled()
        try:
            groups.setdefault(digest(path, limit, cancel, read), []).append(path)
        except OSError:
            skipped.append(f"{path}: could not be read")
        if tick:
            tick()
    return [g for g in groups.values() if len(g) > 1]


def walk(kind, roots, skipped, progress, cancel):
    """Yield (path, stat) once for each separate, non-empty file of this kind in the folders."""
    seen = set()
    for root in roots:
        if not os.path.isdir(root):
            skipped.append(f"{root}: folder not found")
            continue
        for path, st in media(root, KINDS[kind], skipped, cancel):
            # One file reached by two routes (overlapping folders, hard links) is not a duplicate.
            who = (st.st_dev, st.st_ino) if st.st_ino else os.path.normcase(os.path.realpath(path))
            if who in seen or not st.st_size:
                continue
            seen.add(who)
            progress["count"] = len(seen)
            yield path, st


def find(kind, roots, progress, cancel):
    """Return (groups, skipped). A group is {"size", "files": [(path, mtime)]} of identical files."""
    skipped, sizes, dates = [], {}, {}
    for path, st in walk(kind, roots, skipped, progress, cancel):
        sizes.setdefault(st.st_size, []).append(path)
        dates[path] = int(st.st_mtime)
    same_size = {s: p for s, p in sizes.items() if len(p) > 1}
    progress["total"] = sum(map(len, same_size.values()))

    def tick():
        progress["done"] += 1

    def read(n):
        progress["bytes"] += n

    # The first part of each file rules out most of them; only likely copies are read in full.
    likely = [(size, g) for size, paths in same_size.items() for g in split(paths, HEAD, skipped, cancel, tick)]
    progress["total_bytes"] = sum(size * len(g) for size, g in likely if size > HEAD)
    groups = []
    for size, paths in likely:
        for same in [paths] if size <= HEAD else split(paths, 0, skipped, cancel, read=read):
            groups.append({"size": size, "files": [(p, dates[p]) for p in sorted(same, key=str.lower)]})
    groups.sort(key=lambda g: -g["size"] * (len(g["files"]) - 1))
    return groups, skipped


def identical(a, b, cancel):
    """True only if a and b are two separate files with exactly the same contents right now."""
    try:
        if os.path.samefile(a, b) or os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as x, open(b, "rb") as y:
            while True:
                if cancel.is_set():
                    raise Cancelled()
                left, right = x.read(BLOCK), y.read(BLOCK)
                if left != right:
                    return False
                if not left:
                    return True
    except OSError:
        return False


def unchanged(path, before):
    """True if the file still has the (size, mtime_ns) it had when it was scanned."""
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns) == before
    except OSError:
        return False


def same_as_scanned(scanned):
    """A check for clean(): the photo and a kept one are both still what the user saw in the list."""
    def check(path, keep, cancel):
        return unchanged(path, scanned[path]) and unchanged(keep, scanned[keep]) and not os.path.samefile(path, keep)
    return check


def clean(work, job, cancel, check=identical):
    """Recycle each (path, copies being kept) for which check() accepts one of the kept copies. Returns (removed paths, problems)."""
    removed, problems = [], []
    for path, keep in work:
        if cancel.is_set():
            break
        job["file"] = os.path.basename(path)
        try:
            if not os.path.isfile(path):
                problems.append(f"{path}: no longer there")
            elif not winshell.fits_bin(path):
                problems.append(f"{path}: left alone, because the Recycle Bin on this drive is off or too small for it")
            elif not any(check(path, k, cancel) for k in keep):
                problems.append(f"{path}: left alone, because it or the copies being kept have changed")
            else:
                winshell.recycle(path)
                removed.append(path)
        except Cancelled:
            break
        except OSError as e:
            problems.append(f"{path}: {e.strerror or e}")
        job["done"] += 1
    return removed, problems
