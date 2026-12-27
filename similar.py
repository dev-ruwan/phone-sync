"""Finds photos that look alike, by comparing the pictures themselves.

Each photo is shrunk to a 32x32 sample. A 64-bit outline of the sample finds likely
matches quickly; the samples are then compared to confirm them.
"""
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations

import dupes
import winshell
from adb import Cancelled

SIDE = 32
WORKERS = max(2, (os.cpu_count() or 4) - 2)
VERSION = 1  # increase when look() changes, so saved results are not reused
MAX_BITS = 11
# level -> (outline bits, average difference, largest local difference, colour difference, shape difference)
LEVELS = {"same": (8, 3, 36, 8, 0.02), "alike": (11, 12, 255, 40, 0.06)}


def upright(data, turn):
    """Turn a square BGR sample the way the camera's rotation note says."""
    n, rows = SIDE, [[data[(y * SIDE + x) * 3:(y * SIDE + x) * 3 + 3] for x in range(SIDE)] for y in range(SIDE)]
    if turn in (5, 6, 7, 8):
        rows = [[rows[y][x] for y in range(n)] for x in range(n)]
    flip_x, flip_y = {2: (1, 0), 3: (1, 1), 4: (0, 1), 6: (1, 0), 7: (1, 1), 8: (0, 1)}.get(turn, (0, 0))
    rows = rows[::-1] if flip_y else rows
    return b"".join(b"".join(r[::-1] if flip_x else r) for r in rows)


def look(pictures, path):
    """(width, height, outline, grey sample, 8x8 colour sample). The outline is None for a plain picture."""
    w, h, data, turn = pictures.sample(path, SIDE)
    if turn != 1:
        data = upright(data, turn)
    if turn > 4:
        w, h = h, w
    grey = bytes([(b * 29 + g * 150 + r * 77) >> 8 for b, g, r in zip(data[::3], data[1::3], data[2::3])])

    def blocks(plane):
        return [sum(sum(plane[(y + j) * SIDE + x:(y + j) * SIDE + x + 4]) for j in range(4)) // 16
                for y in range(0, SIDE, 4) for x in range(0, SIDE, 4)]

    colour = bytes(v for channel in (data[::3], data[1::3], data[2::3]) for v in blocks(channel))
    cells, mean, outline = blocks(grey), sum(grey) / len(grey), None
    if sum(abs(v - mean) for v in grey) / len(grey) >= 4:
        outline = 0
        for i, v in enumerate(cells):
            outline = outline << 1 | (v > cells[i - 7 if i % 8 == 7 else i + 1])
    return w, h, outline, grey, colour


class Cache:
    """Keeps each photo's sample, so later scans only read new or changed photos."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        if self.db.execute("PRAGMA user_version").fetchone()[0] != VERSION:
            self.db.execute("DROP TABLE IF EXISTS looks")
            self.db.execute(f"PRAGMA user_version={VERSION}")
        self.db.execute("CREATE TABLE IF NOT EXISTS looks(path TEXT PRIMARY KEY, size INT, mtime INT, w INT, h INT, "
                        "outline BLOB, grey BLOB, colour BLOB)")
        self.db.commit()

    def load(self):
        with self.lock:
            return {r[0]: ((r[1], r[2]), (r[3], r[4], r[5] and int.from_bytes(r[5]), r[6], r[7]))
                    for r in self.db.execute("SELECT * FROM looks")}

    def save(self, rows):
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO looks VALUES(?,?,?,?,?,?,?,?)", [
                (path, size, mtime, w, h, None if o is None else o.to_bytes(8), grey, colour)
                for path, size, mtime, (w, h, o, grey, colour) in rows])

    def close(self):
        self.db.close()


def alike(a, b, level):
    """True if two looks are the same picture ("same") or nearly so ("alike")."""
    bits, average, local, colour, shape = LEVELS[level]
    if (a[2] ^ b[2]).bit_count() > bits:
        return False
    ratio = (a[0] * b[1]) / (a[1] * b[0])
    if not 1 - shape <= ratio <= 1 / (1 - shape):
        return False
    if sum(map(abs, map(int.__sub__, a[4], b[4]))) > colour * len(a[4]):
        return False
    gaps = list(map(int.__sub__, a[3], b[3]))
    if level == "alike":  # a brighter or darker version still counts
        shift = sum(gaps) // len(gaps)
        gaps = [g - shift for g in gaps]
    gaps = list(map(abs, gaps))
    return sum(gaps) <= average * len(gaps) and max(gaps) <= local


FLIPS = [0] + [1 << i for i in range(16)] + [1 << i | 1 << j for i, j in combinations(range(16), 2)]


def match(looks, level, cancel):
    """Group {path: look}. Every photo in a group matches the group's first, largest photo."""
    order = sorted((p for p in looks if looks[p][2] is not None), key=lambda p: (-looks[p][0] * looks[p][1], p.lower()))
    # Outlines within 11 bits of each other share a quarter that differs by at most 2 bits.
    index = [{} for _ in range(4)]
    for n, path in enumerate(order):
        for q in range(4):
            index[q].setdefault(looks[path][2] >> 16 * q & 0xFFFF, []).append(n)
    taken, groups = set(), []
    for n, path in enumerate(order):
        if cancel.is_set():
            raise Cancelled()
        if n in taken:
            continue
        near = set()
        for q in range(4):
            part, table = looks[path][2] >> 16 * q & 0xFFFF, index[q]
            for flip in FLIPS:
                if found := table.get(part ^ flip):
                    near.update(found)
        same = [m for m in sorted(near) if m > n and m not in taken and alike(looks[path], looks[order[m]], level)]
        if same:
            taken.update(same)
            groups.append([path] + [order[m] for m in same])
    return groups


def find(roots, level, cache_path, progress, cancel):
    """Return (groups, skipped, exact). exact counts groups left out because the files are plain copies."""
    skipped, stats = [], {}
    for path, st in dupes.walk("photos", roots, skipped, progress, cancel):
        stats[path] = st
    cache = Cache(cache_path)
    try:
        saved, looks, todo = cache.load(), {}, []
        for path, st in stats.items():
            hit = saved.get(path)
            if hit and hit[0] == (st.st_size, st.st_mtime_ns):
                looks[path] = hit[1]
            else:
                todo.append(path)
        del saved
        progress["total"], progress["done"] = len(stats), len(looks)
        lock, waiting = threading.Lock(), iter(todo)

        def work():
            rows = []
            with winshell.Pictures() as pictures:
                while not cancel.is_set():
                    with lock:
                        path = next(waiting, None)
                    if path is None:
                        break
                    try:
                        seen = look(pictures, path)
                        rows.append((path, stats[path].st_size, stats[path].st_mtime_ns, seen))
                    except OSError:
                        seen = None
                    with lock:
                        progress["done"] += 1
                        if seen:
                            looks[path] = seen
                        else:
                            skipped.append(f"{path}: Windows could not open this picture")
                    if len(rows) >= 100:
                        cache.save(rows)
                        rows = []
            cache.save(rows)  # also when stopped, so the next scan continues from here

        with ThreadPoolExecutor(WORKERS) as pool:
            for job in [pool.submit(work) for _ in range(WORKERS)]:
                job.result()
        if cancel.is_set():
            raise Cancelled()
    finally:
        cache.close()
    progress["matching"] = True
    groups, exact = [], 0
    for paths in match(looks, level, cancel):
        if len({stats[p].st_size for p in paths}) == 1 and [len(g) for g in dupes.split(paths, 0, [], cancel)] == [len(paths)]:
            exact += 1  # these belong on the Duplicate photos page
            continue
        groups.append({"files": [{"path": p, "size": stats[p].st_size, "mtime": stats[p].st_mtime_ns,
                                  "w": looks[p][0], "h": looks[p][1]} for p in paths]})
    groups.sort(key=lambda g: -sum(f["size"] for f in g["files"][1:]))
    return groups, skipped, exact
