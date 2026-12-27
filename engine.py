"""Sync rules: compare a PC folder and a phone folder with what was there last time."""
import os
import re
import shutil
import sqlite3
import threading
import time

import winshell
from adb import AdbError, Cancelled, FileError, q

MEDIA = set("""jpg jpeg png gif webp heic heif avif bmp tif tiff dng raw cr2 nef arw
mp4 mov mkv avi webm 3gp m4v mpg mpeg ts wmv mp3 m4a aac flac wav ogg opus amr wma""".split())
JUNK = {"thumbs.db", "desktop.ini"}
PART = ".phonesync-part"
BAD_ON_WINDOWS = re.compile(r'[<>:"\\|?*\x00-\x1f\udc80-\udcff]|[ .]$')
RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)

# kind -> (what the user can choose, default choice)
CHOICES = {
    "new_phone": (("copy", "later", "leave", "delete"), "copy"),
    "new_pc": (("copy", "later", "leave", "delete_pc"), "copy"),
    "upd_phone": (("copy", "later"), "copy"),
    "upd_pc": (("copy", "later"), "copy"),
    "del_pc": (("later", "delete", "restore", "leave"), "later"),
    "del_phone": (("later", "restore", "leave", "delete_pc"), "later"),
    "conflict": (("later", "both", "pc", "phone"), "later"),
    "blocked": (("later",), "later"),
}

DELETES = ("delete", "delete_pc")
# What each sync screen covers. A one-sided or clashing file can be settled from either screen.
FLOWS = {
    "to_phone": ("new_pc", "upd_pc", "del_pc", "del_phone", "conflict"),
    "to_pc": ("new_phone", "upd_phone", "del_pc", "del_phone", "conflict", "blocked"),
}


def wanted(rel, media_only):
    parts = rel.split("/")
    if any(p.startswith(".") for p in parts) or parts[-1].lower() in JUNK:
        return False
    return not media_only or parts[-1].rpartition(".")[2].lower() in MEDIA


def windows_ok(rel):
    return not any(BAD_ON_WINDOWS.search(p) or RESERVED.match(p) for p in rel.split("/"))


class Store:
    """Remembers how each file looked on both sides after the last sync."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS base(pair TEXT, key TEXT,
            pc_size INT, pc_mtime INT, ph_size INT, ph_mtime INT, PRIMARY KEY(pair, key))""")
        self.db.commit()

    def load(self, pair):
        with self.lock:
            rows = self.db.execute("SELECT key,pc_size,pc_mtime,ph_size,ph_mtime FROM base WHERE pair=?", (pair,))
            return {k: ((a, b) if a is not None else None, (c, d) if c is not None else None)
                    for k, a, b, c, d in rows}

    def put_many(self, pair, rows):
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO base VALUES(?,?,?,?,?,?)",
                                [(pair, k, *(pc or (None, None)), *(ph or (None, None))) for k, pc, ph in rows])

    def put(self, pair, key, pc, ph):
        self.put_many(pair, [(key, pc, ph)])

    def forget(self, pair, key=None):
        with self.lock, self.db:
            if key is None:
                self.db.execute("DELETE FROM base WHERE pair=?", (pair,))
            else:
                self.db.execute("DELETE FROM base WHERE pair=? AND key=?", (pair, key))


def pc_stat(path):
    try:
        s = os.stat(path)
        return s.st_size, int(s.st_mtime)
    except FileNotFoundError:
        return None


def scan_pc(root, media_only):
    if not os.path.isdir(root):
        raise AdbError(f"The PC folder {root} was not found. Is its drive connected?")

    def fail(e):  # an unreadable folder must not look like deleted files
        raise AdbError(f"Could not read {e.filename} on the PC.")

    files = {}
    for folder, dirs, names in os.walk(root, onerror=fail):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in names:
            full = os.path.join(folder, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if wanted(rel, media_only) and (st := pc_stat(full)):
                files[rel.lower()] = (rel, st)
    return files


def scan_phone(dev, root, media_only, must_exist):
    code, _ = dev.shell(f"[ -d {q(root)} ]")
    if code:
        if must_exist:
            raise AdbError(f"The phone folder {root} was not found.")
        return {}
    top = root.rstrip("/") + "/"
    out = dev.run(f"find {q(top)} -name '.*' -prune -o -type f -exec stat -c '%s %Y %n' {{}} +",
                  f"Could not read all of {root} on the phone. Try again.", timeout=300)
    files = {}
    for line in filter(None, out.split("\n")):
        bits = line.split(" ", 2)
        if len(bits) != 3 or not bits[2].startswith(top) or not (bits[0] + bits[1]).lstrip("-").isdigit():
            raise AdbError(f"A file name in {root} on the phone could not be read.")
        rel = bits[2][len(top):].lstrip("/")
        if wanted(rel, media_only):
            files[rel.lower()] = (rel, (int(bits[0]), int(bits[1])))
    return files


def changed(now, before):
    return now[0] != before[0] or abs(now[1] - before[1]) > 2


def compare(pc, phone, base):
    """Return (items needing attention, records to store for files that already match)."""
    items, records = [], []
    for key in sorted(set(pc) | set(phone)):
        p, h = pc.get(key), phone.get(key)
        b = base.get(key)
        ps, hs = p and p[1], h and h[1]
        kind = None
        if p and h:
            if b and b[0] and b[1]:
                pc_new, ph_new = changed(ps, b[0]), changed(hs, b[1])
                if pc_new and ph_new:
                    kind = None if ps[0] == hs[0] else "conflict"
                elif pc_new:
                    kind = "upd_pc"
                elif ph_new:
                    kind = "upd_phone"
            elif ps[0] != hs[0]:
                kind = "conflict"
            if kind is None and (not b or b != (ps, hs)):
                records.append((key, ps, hs))
        elif b and not (b[0] and b[1]):
            # The user chose "leave as is" while only one side had the file.
            left = b[0] if p else b[1]
            if left and not changed(ps or hs, left):
                continue
            kind = "new_pc" if p else "new_phone"
        elif p:
            kind = "del_phone" if b else "new_pc"
        else:
            kind = "del_pc" if b else "new_phone"
        if kind:
            if h and not windows_ok(h[0]) and kind != "del_pc":
                kind = "blocked"
            size, mtime = (hs if kind in ("new_phone", "upd_phone", "del_pc", "blocked") else ps)
            items.append({"kind": kind, "key": key, "rel": (p or h)[0],
                          "pc_rel": p and p[0], "ph_rel": h and h[0], "pc": ps, "phone": hs,
                          "size": size, "mtime": mtime})
    gone = [k for k in base if k not in pc and k not in phone]
    return items, records, gone


def scan_pair(dev, pair, store):
    base = {k: v for k, v in store.load(pair["id"]).items() if wanted(k, pair["media_only"])}
    pc = scan_pc(pair["pc"], pair["media_only"])
    phone = scan_phone(dev, pair["phone"], pair["media_only"], must_exist=bool(base))
    items, records, gone = compare(pc, phone, base)
    if records:
        store.put_many(pair["id"], records)
    for key in gone:
        store.forget(pair["id"], key)
    for item in items:
        item["pair"] = pair["id"]
    return items, sum(1 for k in pc if k in phone)


class Skip(Exception):
    """This file cannot be handled safely now; leave it for the next check."""


class Runner:
    def __init__(self, dev, pairs, store, progress, cancel):
        self.dev, self.pairs, self.store = dev, {p["id"]: p for p in pairs}, store
        self.p, self.cancel = progress, cancel
        self.touched = []

    def _bytes(self, n):
        self.p["bytes"] += n

    def paths(self, item):
        pair = self.pairs[item["pair"]]
        pc = os.path.join(pair["pc"], *(item["pc_rel"] or item["ph_rel"]).split("/"))
        phone = pair["phone"].rstrip("/") + "/" + (item["ph_rel"] or item["pc_rel"])
        return pc, phone

    def to_pc(self, remote, local, expect_remote, expect_local):
        if self.dev.stat(remote) != expect_remote or pc_stat(local) != expect_local:
            raise Skip("changed since the last check")
        os.makedirs(os.path.dirname(local), exist_ok=True)
        part = os.path.join(os.path.dirname(local), f"{PART}-{os.getpid()}")
        try:
            self.dev.pull(remote, part, self._bytes, self.cancel.is_set)
            if os.path.getsize(part) != expect_remote[0]:
                raise Skip("the copy was incomplete")
            os.utime(part, (time.time(), max(0, expect_remote[1])))
            os.replace(part, local)
        finally:
            if os.path.exists(part):
                os.remove(part)
        return pc_stat(local)

    def to_phone(self, local, remote, expect_local, expect_remote):
        if pc_stat(local) != expect_local or self.dev.stat(remote) != expect_remote:
            raise Skip("changed since the last check")
        folder = remote.rpartition("/")[0]
        part = f"{folder}/{PART}"
        self.dev.run(f"mkdir -p {q(folder)}", f"Could not create {folder} on the phone.")
        done = False
        try:
            self.dev.push(local, part, expect_local[1], self._bytes, self.cancel.is_set)
            sent = self.dev.stat(part)
            if not sent or sent[0] != expect_local[0]:
                raise Skip("the copy was incomplete")
            self.dev.run(f"mv -f {q(part)} {q(remote)}", f"Could not save {remote} on the phone.")
            done = True
        finally:
            if not done:
                try:
                    self.dev.shell(f"rm -f {q(part)}", timeout=10)
                except AdbError:
                    pass
        self.touched.append(remote)
        return self.dev.stat(remote)

    def one(self, item, action):
        pair, key, kind = item["pair"], item["key"], item["kind"]
        local, remote = self.paths(item)
        pc, ph = item["pc"], item["phone"]
        if action == "leave":
            self.store.put(pair, key, pc, ph)
        elif action == "delete":  # only offered when the PC has no copy
            if pc_stat(local) is not None or self.dev.stat(remote) != ph:
                raise Skip("changed since the last check")
            self.dev.run(f"rm {q(remote)}", f"Could not delete {remote} on the phone.")
            self.touched.append(remote)
            self.store.forget(pair, key)
        elif action == "delete_pc":  # only offered when the phone has no copy
            if pc_stat(local) != pc or self.dev.stat(remote) is not None:
                raise Skip("changed since the last check")
            winshell.recycle(local)
            self.store.forget(pair, key)
        elif action == "both":
            stem, dot, ext = item["ph_rel"].rpartition(".")
            stem, ext = (stem, dot + ext) if dot and "/" not in ext else (item["ph_rel"], "")
            for n in range(1, 100):
                rel = f"{stem} (phone{'' if n == 1 else f' {n}'}){ext}"
                alt = self.paths({"pair": pair, "pc_rel": rel, "ph_rel": rel})
                if pc_stat(alt[0]) is None and self.dev.stat(alt[1]) is None:
                    break
            else:
                raise Skip("too many copies with this name")
            new_pc = self.to_pc(remote, alt[0], ph, None)
            self.dev.run(f"mv {q(remote)} {q(alt[1])}", f"Could not rename {remote} on the phone.")
            self.touched.append(remote)
            self.touched.append(alt[1])
            self.store.put(pair, rel.lower(), new_pc, self.dev.stat(alt[1]))
            self.store.put(pair, key, pc, self.to_phone(local, remote, pc, None))
        elif action == "phone" or (action in ("copy", "restore") and kind in ("new_phone", "upd_phone", "del_pc")):
            self.store.put(pair, key, self.to_pc(remote, local, ph, pc), ph)
        else:
            self.store.put(pair, key, pc, self.to_phone(local, remote, pc, ph))

    def run(self, work):
        """work: list of (item, action). Returns the summary for the history."""
        done, problems = {}, []
        self.check_space(work)
        try:
            # Copies first, deletions last, so an interrupted sync errs towards keeping files.
            for item, action in sorted(work, key=lambda w: w[1] in DELETES):
                if self.cancel.is_set():
                    raise Cancelled()
                self.p["file"] = item["rel"]
                before = self.p["bytes"]
                label = self.label(item, action)
                try:
                    self.one(item, action)
                    done[label] = done.get(label, 0) + 1
                except (Skip, FileError, OSError) as e:
                    why = (e.strerror or "could not be read or written") if isinstance(e, OSError) else str(e)
                    problems.append(f"{item['rel']}: {why}")
                    self.p["bytes"] = before + transfer_size(item, action)
                self.p["done"] += 1
        finally:
            self.refresh_gallery()
            self.p["result"] = {"done": done, "problems": problems}

    @staticmethod
    def label(item, action):
        if action == "delete":
            return "deleted from phone"
        if action == "delete_pc":
            return "moved to Recycle Bin"
        if action == "leave":
            return "left as is"
        if action == "both":
            return "kept both"
        return "to PC" if goes_to_pc(item, action) else "to phone"

    def check_space(self, work):
        need_phone, need_pc = {}, {}
        for item, action in work:
            size = transfer_size(item, action)
            root = self.pairs[item["pair"]]
            if size and (action == "both" or goes_to_pc(item, action)):
                drive = os.path.splitdrive(root["pc"])[0] or root["pc"]
                need_pc[drive] = need_pc.get(drive, 0) + item["phone"][0]
            if size and (action == "both" or not goes_to_pc(item, action)):
                vol = "/".join(root["phone"].split("/")[:3]) if root["phone"].startswith("/storage/") else "/sdcard"
                need_phone[vol] = need_phone.get(vol, 0) + item["pc"][0]
        for drive, need in need_pc.items():
            if shutil.disk_usage(drive + "\\").free < need + 50_000_000:
                raise AdbError(f"Not enough free space on {drive} for these files.")
        for vol, need in need_phone.items():
            free = phone_space(self.dev, vol)
            if free and free[0] < need + 50_000_000:
                raise AdbError("Not enough free space on the phone for these files.")

    def refresh_gallery(self):
        """Ask Android to index the changes so they show in the Gallery. Best effort."""
        if not self.touched:
            return
        try:
            sdk = int(self.dev.shell("getprop ro.build.version.sdk")[1].strip() or 0)
            if sdk >= 30:
                script = "content call --uri content://media --method scan_volume --arg external_primary"
            else:
                from urllib.parse import quote
                script = "\n".join("am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d "
                                   + q("file://" + quote(p.encode("utf-8", "surrogateescape"))) for p in self.touched[:2000])
            # Runs on the phone by itself: indexing can take a minute and the sync is already complete.
            self.dev.shell(f"nohup sh -c {q(script)} </dev/null >/dev/null 2>&1 &", timeout=10)
        except (AdbError, ValueError):
            pass


def goes_to_pc(item, action):
    return action == "phone" or (action in ("copy", "restore") and item["kind"] in ("new_phone", "upd_phone", "del_pc"))


def transfer_size(item, action):
    if action in ("later", "leave", *DELETES):
        return 0
    if action == "both":
        return item["pc"][0] + item["phone"][0]
    return item["phone"][0] if goes_to_pc(item, action) else item["pc"][0]


def phone_space(dev, path="/sdcard"):
    """(free, total) bytes, or None if the phone does not say."""
    try:
        cols = dev.shell(f"df -k {q(path)}")[1].strip().splitlines()[-1].split()
        return int(cols[3]) * 1024, int(cols[1]) * 1024
    except (IndexError, ValueError):
        return None
