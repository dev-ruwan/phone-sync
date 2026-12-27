"""Phone Sync: two-way media sync between this PC and an Android phone over USB.

Everything stays on this PC: the page is served only
to 127.0.0.1, and files travel only over ADB.
"""
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import adb
import dupes
import engine
import similar
import winshell

HERE = os.path.dirname(os.path.abspath(__file__))  # bundled files such as index.html
FROZEN = getattr(sys, "frozen", False)
DATA = os.environ.get("PHONESYNC_DATA") or os.path.join(adb.HOME, "data")
PORT = int(os.environ.get("PHONESYNC_PORT", 8737))
URL = f"http://127.0.0.1:{PORT}/"
TOKEN = secrets.token_urlsafe(24)
COOKIE = f"phonesync{PORT}"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STARTUP = os.environ.get("PHONESYNC_STARTUP") or os.path.join(
    os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
SHORTCUT = os.path.join(STARTUP, "Phone Sync.lnk")


# Duplicate and similar photos and videos are four separate features, each with its own results.
# The value is the setting that says whether that scan covers the paired PC folders.
DUP_CONFIG = {"photos": "dup_pairs", "videos": "dup_video_pairs", "similar": "similar_pairs", "similar_videos": "similar_video_pairs"}
DUP_NAMES = {"photos": "Duplicate photos", "videos": "Duplicate videos", "similar": "Similar photos",
             "similar_videos": "Similar videos"}


class UserError(Exception):
    pass


def read_json(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(name, value):
    path = os.path.join(DATA, name)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(value, f, indent=1)
    os.replace(path + ".tmp", path)


def pythonw():
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return exe if os.path.isfile(exe) else sys.executable


def set_autostart(on):
    if not on:
        if os.path.exists(SHORTCUT):
            os.remove(SHORTCUT)
        return
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:PS_LNK);"
              "$s.TargetPath=$env:PS_EXE;$s.Arguments=$env:PS_ARGS;$s.WorkingDirectory=$env:PS_DIR;$s.Save()")
    env = dict(os.environ, PS_LNK=SHORTCUT, PS_DIR=adb.HOME,
               PS_EXE=sys.executable if FROZEN else pythonw(),
               PS_ARGS="--background" if FROZEN else f'"{os.path.join(HERE, "app.py")}" --background')
    subprocess.run(["powershell", "-NoProfile", "-Command", script], env=env, creationflags=NO_WINDOW, timeout=30)
    if not os.path.exists(SHORTCUT):
        raise UserError("Windows did not allow the startup shortcut to be created.")


def open_window():
    for base in ("ProgramFiles(x86)", "ProgramFiles"):
        edge = os.path.join(os.environ.get(base, ""), "Microsoft", "Edge", "Application", "msedge.exe")
        if os.path.isfile(edge):
            subprocess.Popen([edge, f"--app={URL}", "--window-size=1180,820"])
            return
    webbrowser.open(URL)


def clean_phone_path(path):
    path = "/" + "/".join(p for p in str(path).strip().split("/") if p)
    if path == "/storage/emulated/0" or path.startswith("/storage/emulated/0/"):
        path = "/sdcard" + path[len("/storage/emulated/0"):]
    parts = path.split("/")
    if ".." in parts or "." in parts or parts[1] not in ("sdcard", "storage"):
        raise UserError("Choose a folder in the phone's storage.")
    return path


def overlaps(a, b):
    return inside(a, b) or inside(b, a)


def inside(a, b):
    """True if folder a is folder b, or somewhere in it."""
    a, b = (p.lower().replace("\\", "/").rstrip("/") + "/" for p in (a, b))
    return a.startswith(b)


class App:
    def __init__(self):
        os.makedirs(DATA, exist_ok=True)
        self.lock = threading.RLock()
        # pc_folders are not paired with a phone. Scans cover them, except those listed in scan_skip for that scan.
        self.config = {"pairs": [], "auto_sync": False, "phones": {}, "pc_folders": [], "scan_skip": {}, "clean_folders": [], "similar_level": "same",
                       **dict.fromkeys(DUP_CONFIG.values(), True), **read_json("config.json", {})}
        for old in ("dup_folders", "dup_video_folders", "similar_folders", "similar_video_folders"):  # once kept per scan
            for path in self.config.pop(old, []):
                if path not in self.config["pc_folders"]:
                    self.config["pc_folders"].append(path)
        self.history = read_json("history.json", [])
        self.store = engine.Store(os.path.join(DATA, "sync.db"))
        # The last phone is assumed until one connects, so its folder pairs show even if ADB has a problem.
        self.devices, self.serial, self.space = [], next(iter(self.config["phones"]), None), None
        self.adb_error = None
        self.plan = None
        self.job = None
        self.error = None
        self.cancel = threading.Event()
        self.missing = set()
        self.dups, self.dup_cancel = dict.fromkeys(DUP_CONFIG), threading.Event()
        self.last_seen = time.time()

    # ---- state -------------------------------------------------------------

    def save(self):
        write_json("config.json", self.config)

    def ready(self):
        return any(d["serial"] == self.serial and d["state"] == "device" for d in self.devices)

    def my_pairs(self, enabled=False):
        return [p for p in self.config["pairs"] if p["serial"] == self.serial and (p["enabled"] or not enabled)]

    def state(self):
        with self.lock:
            return {
                "devices": self.devices, "serial": self.serial, "ready": self.ready(),
                "phone_name": self.config["phones"].get(self.serial), "space": self.space,
                "adb_error": self.adb_error, "error": self.error, "pairs": self.my_pairs(),
                "plan": self.plan and {k: self.plan[k] for k in ("id", "time", "matched", "errors")},
                "job": self.job, "auto_sync": self.config["auto_sync"],
                "autostart": os.path.exists(SHORTCUT), "history": self.history[:30],
                "similar_level": self.config["similar_level"],
                "dups": {kind: {
                    "dup": dup and {k: v for k, v in dup.items() if k not in ("groups", "paths", "skipped", "scanned")},
                    "dup_pairs": self.config[DUP_CONFIG[kind]], "skip": self.config["scan_skip"].get(kind, []),
                } for kind, dup in self.dups.items()},
                "pair_count": len(self.config["pairs"]),
                "clean_folders": self.config["clean_folders"],
                "pc_folders": [{"path": f, "found": f not in self.missing} for f in self.config["pc_folders"]],
            }

    # ---- phone watcher -----------------------------------------------------

    def watch(self):
        while True:
            try:
                self.poll()
            except Exception as e:  # the watcher must survive anything ADB does
                with self.lock:
                    self.devices, self.adb_error = [], str(e) or "ADB is not responding."
            # Checked here because a disconnected network drive can take seconds to answer.
            self.missing = {f for f in list(self.config["pc_folders"]) if not os.path.isdir(f)}
            time.sleep(2)

    def poll(self):
        found = adb.devices()
        with self.lock:
            was_ready = self.ready()
            self.devices, self.adb_error = found, None
            online = [d for d in found if d["state"] == "device"]
            if online and not self.ready() and not self.job:
                self.serial = online[0]["serial"]
                self.plan = None
            elif not self.serial:
                self.serial = next(iter(self.config["phones"]), None)
            if was_ready and not self.ready():
                self.plan, self.space = None, None
            arrived = self.ready() and not was_ready
            if arrived:
                name = next(d["model"] for d in found if d["serial"] == self.serial)
                self.config["phones"][self.serial] = name
                self.save()
                self.error = None
        if arrived:
            if time.time() - self.last_seen > 90 and self.my_pairs(True):
                open_window()
            self.space = engine.phone_space(adb.Device(self.serial))
            if self.my_pairs(True):
                try:
                    self.start_scan(then_sync=self.config["auto_sync"])
                except UserError:
                    pass

    def select(self, serial):
        with self.lock:
            self.need_idle()
            if not any(d["serial"] == serial and d["state"] == "device" for d in self.devices):
                raise UserError("That phone is not connected.")
            self.serial, self.plan, self.space = serial, None, None
            self.config["phones"][serial] = next(d["model"] for d in self.devices if d["serial"] == serial)
            self.save()
        self.space = engine.phone_space(adb.Device(serial))
        if self.my_pairs(True):
            self.start_scan()

    # ---- jobs --------------------------------------------------------------

    def need_idle(self):
        if self.job:
            raise UserError("Wait for the current check or sync to finish.")

    def begin(self, job, target, *args, phone=True):
        with self.lock:
            self.need_idle()
            if phone and not self.ready():
                raise UserError("Connect the phone first.")
            self.cancel.clear()
            self.error, self.job = None, job
        threading.Thread(target=self.guard, args=(target, *args), daemon=True).start()

    def guard(self, target, *args):
        after = None
        try:
            after = target(*args)
        except adb.Cancelled:
            pass
        except Exception as e:
            with self.lock:
                self.error = str(e) or type(e).__name__
        finally:
            with self.lock:
                self.job = None
        if after:
            try:
                after()
            except UserError as e:
                self.error = str(e)

    def start_scan(self, then_sync=False):
        pairs = self.my_pairs(True)
        if not pairs:
            self.plan = None
            return
        self.begin({"type": "scan", "folder": ""}, self.scan, self.serial, pairs, then_sync)

    def scan(self, serial, pairs, then_sync=False):
        dev, items, matched, errors = adb.Device(serial), [], 0, []
        for pair in pairs:
            self.job["folder"] = pair["name"]
            try:
                found, same = engine.scan_pair(dev, pair, self.store)
                items += found
                matched += same
            except adb.AdbError as e:
                errors.append({"pair": pair["name"], "message": str(e)})
        for i, item in enumerate(items):
            item["id"] = i
        with self.lock:
            self.plan = {"id": uuid.uuid4().hex, "time": time.time(), "matched": matched,
                         "errors": errors, "items": items, "serial": serial}
            plan = self.plan["id"]
        self.space = engine.phone_space(dev)
        # Automatic sync only ever makes copies: deletions and conflicts default to "later".
        if then_sync and any(engine.CHOICES[i["kind"]][1] == "copy" for i in items):
            return lambda: self.start_sync(plan, {}, 0)

    def start_sync(self, plan_id, decisions, confirmed_deletes, flow=None):
        with self.lock:
            plan = self.plan
            if not plan or plan["id"] != plan_id:
                raise UserError("The list changed. Review it and press Sync again.")
            work = []
            for item in plan["items"]:
                if flow and item["kind"] not in engine.FLOWS[flow]:
                    continue
                allowed, default = engine.CHOICES[item["kind"]]
                action = decisions.get(str(item["id"]), default)
                if action not in allowed:
                    raise UserError("That choice is not available for this file.")
                if action != "later":
                    work.append((item, action))
            if sum(a in engine.DELETES for _, a in work) != confirmed_deletes:
                raise UserError("The deletions were not confirmed.")
            if not work:
                raise UserError("Nothing is selected to sync.")
            job = {"type": "sync", "file": "", "done": 0, "files": len(work), "bytes": 0,
                   "total": sum(engine.transfer_size(i, a) for i, a in work), "started": time.time()}
            self.begin(job, self.sync, job, plan["serial"], work)

    def sync(self, job, serial, work):
        pairs = [p for p in self.config["pairs"] if p["serial"] == serial]
        runner = engine.Runner(adb.Device(serial), pairs, self.store, job, self.cancel)
        status = "done"
        try:
            runner.run(work)
        except adb.Cancelled:
            status = "stopped"
        except Exception as e:
            status = "failed"
            job["message"] = str(e)
            raise
        finally:
            result = job.get("result", {"done": {}, "problems": []})
            with self.lock:
                self.plan = None
                self.history.insert(0, {
                    "time": time.time(), "phone": self.config["phones"].get(serial, serial), "status": status,
                    "done": result["done"], "problems": result["problems"][:100], "message": job.get("message")})
                del self.history[200:]
                write_json("history.json", self.history)
        return self.start_scan

    # ---- folders -----------------------------------------------------------

    def check_pair(self, pc, phone):
        """Normalise and validate one pair of folders."""
        pc = os.path.normpath(str(pc).strip())
        phone = clean_phone_path(phone)
        low = phone.lower() + "/"
        if not os.path.isabs(pc) or not os.path.isdir(pc):
            raise UserError("Choose a PC folder that exists.")
        if os.path.dirname(pc) == pc:
            raise UserError("Choose a folder, not a whole drive.")
        if phone.count("/") < (2 if phone.startswith("/sdcard") else 3) or "/android/data/" in low or "/android/obb/" in low \
                or low.endswith("/android/"):
            raise UserError("Choose a specific media folder on the phone, such as DCIM/Camera.")
        for other in self.my_pairs():
            if overlaps(other["phone"], phone) or overlaps(other["pc"], pc):
                raise UserError(f"“{os.path.basename(pc)}” overlaps the folder pair “{other['name']}”.")
        return pc, phone

    def save_pairs(self, folders, media_only):
        self.config["pairs"] += [{
            "id": uuid.uuid4().hex, "serial": self.serial, "name": phone.rsplit("/", 1)[1],
            "pc": pc, "phone": phone, "media_only": bool(media_only), "enabled": True} for pc, phone in folders]
        for path in [f for f in self.config["pc_folders"] if any(inside(f, pc) for pc, _ in folders)]:
            self.pc_folder_remove(path)
        self.save()

    def add_pair(self, pc, phone, media_only):
        with self.lock:
            self.need_idle()
            if not self.serial:
                raise UserError("Connect the phone first.")
            self.save_pairs([self.check_pair(pc, phone)], media_only)
        self.rescan()

    def add_children(self, pc, phone, names, media_only):
        """Pair chosen subfolders of a PC folder with same-named folders inside a phone folder."""
        if not self.ready():
            raise UserError("Connect the phone first.")
        available = {c["name"] for c in self.pc_children(pc)}
        if not names:
            raise UserError("Tick at least one subfolder.")
        if missing := [n for n in names if n not in available]:
            raise UserError(f"“{missing[0]}” is no longer in the PC folder.")
        with self.lock:
            self.need_idle()
            # Check everything first, so a problem with one folder changes nothing.
            folders = [self.check_pair(os.path.join(str(pc), n), f"{clean_phone_path(phone)}/{n}") for n in dict.fromkeys(names)]
            dev = adb.Device(self.serial)
            for _, path in folders:
                dev.run(f"mkdir -p {adb.q(path)}", f"The phone did not allow {path} to be created.")
            self.save_pairs(folders, media_only)
        self.rescan()

    def pc_children(self, path):
        """Visible subfolders of a PC folder, noting those already in a pair."""
        path = os.path.normpath(str(path).strip())
        if not os.path.isabs(path) or not os.path.isdir(path):
            raise UserError("Choose a PC folder that exists.")
        out = []
        try:
            for entry in os.scandir(path):
                hidden = entry.name.startswith((".", "$")) or (entry.is_dir() and entry.stat().st_file_attributes & 0x6)
                if entry.is_dir() and not hidden:
                    out.append({"name": entry.name, "paired": any(overlaps(p["pc"], entry.path) for p in self.my_pairs())})
        except OSError as e:
            raise UserError(f"Could not read {path} on the PC.") from e
        return sorted(out, key=lambda c: c["name"].lower())

    def edit_pair(self, pair_id, **change):
        with self.lock:
            self.need_idle()
            pair = next((p for p in self.config["pairs"] if p["id"] == pair_id), None)
            if not pair:
                raise UserError("That folder pair no longer exists.")
            if change.get("remove"):
                self.config["pairs"].remove(pair)
                self.store.forget(pair_id)
            for key in ("enabled", "media_only"):
                if key in change:
                    pair[key] = bool(change[key])
            self.save()
        self.rescan()

    def rescan(self):
        self.plan = None
        if self.ready():
            self.start_scan()

    # ---- gallery -----------------------------------------------------------

    def pair(self, pair_id):
        for pair in self.config["pairs"]:
            if pair["id"] == pair_id:
                return pair
        raise UserError("That folder pair no longer exists.")

    def media(self, pair_id):
        """Media files in a paired PC folder, newest first."""
        files = engine.scan_pc(self.pair(pair_id)["pc"], True).values()
        return sorted(([rel, size, mtime] for rel, (size, mtime) in files), key=lambda f: -f[2])

    def albums(self):
        out = []
        for pair in self.config["pairs"]:
            album = {k: pair[k] for k in ("id", "name", "pc")}
            try:
                files = self.media(pair["id"])
                album.update(count=len(files), size=sum(f[1] for f in files), covers=[f[0] for f in files[:4]])
            except adb.AdbError as e:
                album["error"] = str(e)
            out.append(album)
        return out

    def media_path(self, pair_id, rel):
        """Full path of a gallery file; refuses anything outside the paired folder."""
        root = os.path.realpath(self.pair(pair_id)["pc"])
        path = os.path.realpath(os.path.join(root, *str(rel).split("/")))
        if os.path.commonpath([root, path]) != root or not engine.wanted(str(rel), True) or not os.path.isfile(path):
            raise UserError("That file was not found.")
        return path

    # ---- duplicate photos and videos --------------------------------------------------

    def pc_folder_add(self, path):
        """Make a PC folder available to the scans without pairing it with the phone."""
        with self.lock:
            path = os.path.normpath(str(path).strip())
            system = [os.environ.get(v) for v in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")]
            if not os.path.isabs(path) or not os.path.isdir(path):
                raise UserError("Choose a PC folder that exists.")
            if os.path.dirname(path) == path:
                raise UserError("Choose a folder, not a whole drive.")
            if any(s and overlaps(s, path) for s in system):
                raise UserError("Windows and program folders can't be cleaned up. Choose a media folder.")
            for pair in self.config["pairs"]:
                if inside(path, pair["pc"]):
                    raise UserError(f"That folder is already included, through the folder pair “{pair['name']}”.")
            for other in self.config["pc_folders"]:
                if inside(path, other):
                    raise UserError(f"That folder is already included, through {other}.")
            self.config["pc_folders"].append(path)
            self.save()

    def pc_folder(self, path):
        if path not in self.config["pc_folders"]:
            raise UserError("That folder is no longer in the list.")
        return path

    def pc_folder_remove(self, path):
        with self.lock:
            self.config["pc_folders"].remove(self.pc_folder(path))
            for skip in self.config["scan_skip"].values():
                if path in skip:
                    skip.remove(path)
            self.save()

    def set_clean_folders(self, folders):
        """Save the folders whose duplicate copies the page selects to remove. Nothing is removed here."""
        old, new = self.config["clean_folders"], []
        for text in folders:
            text = str(text).strip().strip('"').strip()
            if not text:
                continue
            path = os.path.normpath(text)
            if not os.path.isabs(path):
                raise UserError(f"“{text}” is not a full folder path, such as D:\\Backup\\Photos.")
            if path not in old and not os.path.isdir(path):  # a listed drive may just be disconnected
                raise UserError(f"“{text}” was not found on this PC.")
            if not any(inside(path, f) for f in new):
                new = [f for f in new if not inside(f, path)] + [path]
        with self.lock:
            self.config["clean_folders"] = new
            self.save()

    def dup_setup(self, kind, pairs=None, folder=None, on=True, level=None):
        """Choose what one scan covers: the paired PC folders and any of the other PC folders."""
        with self.lock:
            if folder is not None:
                skip = self.config["scan_skip"].setdefault(kind, [])
                if self.pc_folder(folder) in skip:
                    skip.remove(folder)
                if not on:
                    skip.append(folder)
            if pairs is not None:
                self.config[DUP_CONFIG[kind]] = bool(pairs)
            if level is not None:
                if level not in similar.LEVELS:
                    raise UserError("Choose how close the photos must be.")
                self.config["similar_level"] = level
            self.save()

    def dup_scanning(self):
        return next((kind for kind, d in self.dups.items() if d and d["status"] == "scan"), None)

    def dup_scan(self, kind):
        with self.lock:
            self.need_idle()
            if running := self.dup_scanning():
                raise UserError(f"Another scan is running ({DUP_NAMES[running].lower()}). Wait for it to finish, or stop it first.")
            roots = [p["pc"] for p in self.config["pairs"]] if self.config[DUP_CONFIG[kind]] else []
            roots += [f for f in self.config["pc_folders"] if f not in self.config["scan_skip"].get(kind, [])]
            if not roots:
                raise UserError("Choose at least one folder to scan.")
            self.dup_cancel = threading.Event()
            dup = self.dups[kind] = {"id": uuid.uuid4().hex, "kind": kind, "rev": 0, "status": "scan", "count": 0,
                                     "total": 0, "done": 0, "bytes": 0, "total_bytes": 0, "matching": False, "stage": 1}
            if kind == "similar":
                dup["level"] = self.config["similar_level"]
            threading.Thread(target=self.dup_run, args=(dup, roots, self.dup_cancel), daemon=True).start()

    def dup_run(self, dup, roots, cancel):
        try:
            if dup["kind"].startswith("similar"):
                return self.similar_run(dup, roots, cancel)
            found, skipped = dupes.find(dup["kind"], roots, dup, cancel)
            paths, groups = [], []
            for g in found:
                files = []
                for path, mtime in g["files"]:
                    files.append({"id": len(paths), "dir": os.path.dirname(path), "name": os.path.basename(path), "mtime": mtime})
                    paths.append(path)
                groups.append({"size": g["size"], "files": files})
            with self.lock:
                dup.update(groups=groups, paths=paths, skipped=skipped, time=time.time(), status="done")
                self.dup_count(dup)
        except adb.Cancelled:
            with self.lock:
                self.dups[dup["kind"]] = None
        except Exception as e:
            with self.lock:
                dup.update(status="failed", error=str(e) or type(e).__name__)

    def similar_run(self, dup, roots, cancel):
        if dup["kind"] == "similar":
            found, skipped, exact = similar.find(roots, dup["level"], os.path.join(DATA, "looks.db"), dup, cancel)
        else:
            found, skipped, exact = similar.find_videos(roots, os.path.join(DATA, "clips.db"), dup, cancel)
        paths, groups, scanned = [], [], {}
        for g in found:
            files = []
            for f in g["files"]:
                path = f["path"]
                files.append({"id": len(paths), "dir": os.path.dirname(path), "name": os.path.basename(path),
                              "mtime": f["mtime"] // 10**9, "size": f["size"], "w": f["w"], "h": f["h"], "seconds": f.get("seconds")})
                scanned[path] = (f["size"], f["mtime"])
                paths.append(path)
            groups.append({"files": files})
        with self.lock:
            dup.update(groups=groups, paths=paths, skipped=skipped, scanned=scanned, exact=exact, time=time.time(), status="done")
            self.dup_count(dup)

    @staticmethod
    def dup_count(dup):
        dup["sets"] = len(dup["groups"])
        dup["extras"] = sum(len(g["files"]) - 1 for g in dup["groups"])
        dup["extra_size"] = sum(sum(sizes) - max(sizes) for g in dup["groups"]
                                if (sizes := [f.get("size", g.get("size")) for f in g["files"]]))

    def dup_list(self, kind):
        with self.lock:
            dup = self.dups.get(kind)
            if not dup or dup["status"] != "done":
                return {}
            return {k: dup[k] for k in ("id", "rev", "groups")} | {"skipped": dup["skipped"][:200], "skipped_count": len(dup["skipped"])}

    def dup_find(self, scan):
        return next((d for d in self.dups.values() if d and d["id"] == scan and d["status"] == "done"), None)

    def dup_path(self, scan, number):
        """Full path of a file in the current duplicate list; nothing else can be opened this way."""
        dup, number = self.dup_find(scan), int(number)
        if not dup or not 0 <= number < len(dup["paths"]) \
                or not os.path.isfile(dup["paths"][number]):
            raise UserError("That file was not found.")
        return dup["paths"][number]

    def dup_clean(self, scan, rev, remove, confirmed):
        with self.lock:
            dup = self.dup_find(scan)
            if not dup or dup["rev"] != rev:
                raise UserError("The list changed. Review it and try again.")
            remove, work = {int(n) for n in remove}, []
            for g in dup["groups"]:
                gone = [f["id"] for f in g["files"] if f["id"] in remove]
                keep = [dup["paths"][f["id"]] for f in g["files"] if f["id"] not in remove]
                if gone and not keep:
                    raise UserError("At least one file in every set must be kept.")
                work += [(dup["paths"][n], keep) for n in gone]
            if not work or len(work) != len(remove):
                raise UserError("Select the copies to remove.")
            if len(work) != confirmed:
                raise UserError("The deletions were not confirmed.")
            job = {"type": "clean", "file": "", "done": 0, "files": len(work), "started": time.time()}
            self.begin(job, self.dup_remove, job, dup, work, phone=False)

    def dup_remove(self, job, dup, work):
        removed, problems = dupes.clean(
            work, job, self.cancel, dupes.same_as_scanned(dup["scanned"]) if dup["kind"].startswith("similar") else dupes.identical)
        gone = set(removed)
        with self.lock:
            for g in dup["groups"]:
                g["files"] = [f for f in g["files"] if dup["paths"][f["id"]] not in gone]
            dup["groups"] = [g for g in dup["groups"] if len(g["files"]) > 1]
            dup["rev"] += 1
            dup["last"] = {"removed": len(removed), "problems": len(problems)}
            self.dup_count(dup)
            self.plan = None
            self.history.insert(0, {
                "time": time.time(), "phone": DUP_NAMES[dup["kind"]] + " on this PC", "type": "clean",
                "status": "stopped" if self.cancel.is_set() else "done",
                "done": {"moved to the Recycle Bin": len(removed)} if removed else {}, "problems": problems[:100], "message": None})
            del self.history[200:]
            write_json("history.json", self.history)
        return self.rescan

    def phone_folders(self, path):
        if not self.ready():
            raise UserError("Connect the phone first.")
        dev = adb.Device(self.serial)
        if not path:
            _, out = dev.shell("ls -1 /storage")
            cards = [n for n in out.split() if n not in ("emulated", "self")]
            common = ["/sdcard/DCIM/Camera", "/sdcard/DCIM/Screenshots", "/sdcard/Pictures", "/sdcard/Pictures/Screenshots",
                      "/sdcard/Movies", "/sdcard/Music", "/sdcard/Download",
                      "/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images",
                      "/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Video"]
            checks = "; ".join(f"[ -d {adb.q(c)} ] && echo {adb.q(c)}" for c in common)
            _, out = dev.shell(checks + "; true")
            return {"path": "", "folders": [{"name": "Phone storage", "path": "/sdcard"}] +
                    [{"name": f"SD card ({c})", "path": f"/storage/{c}"} for c in cards],
                    "common": [c for c in out.split("\n") if c]}
        path = clean_phone_path(path)
        out = dev.run(f"cd {adb.q(path)} && for d in */; do [ -d \"$d\" ] && echo \"$d\"; done; true",
                      "Could not open that folder.")
        names = sorted((n.rstrip("/") for n in out.split("\n") if n.strip("/")), key=str.lower)
        return {"path": path, "folders": [{"name": n, "path": f"{path}/{n}"} for n in names]}

    def make_phone_folder(self, parent, name):
        """Create a folder on the phone and return its path."""
        if not self.ready():
            raise UserError("Connect the phone first.")
        parent, name = clean_phone_path(parent or "/sdcard"), str(name).strip()
        if not name:
            raise UserError("Type a name for the folder.")
        if name.startswith("."):
            raise UserError("Folder names that start with a dot are hidden and don't sync.")
        if "/" in name or not engine.windows_ok(name) or len(name.encode("utf-8")) > 200:
            raise UserError("That name can't be used. Avoid / \\ : * ? \" < > | and very long names.")
        path = f"{parent}/{name}"
        dev = adb.Device(self.serial)
        if dev.stat(path):
            raise UserError(f"“{name}” already exists in this folder.")
        dev.run(f"mkdir {adb.q(path)}", "The phone did not allow a folder to be created here.")
        return {"path": path}


class Handler(BaseHTTPRequestHandler):
    app = None

    def log_message(self, *args):
        pass

    def reply(self, value, status=200, kind="application/json", headers=None):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (headers or {}):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for name, text in (headers or {}).items():
            self.send_header(name, text)
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path):
        """Send a photo or video, honouring byte ranges so videos can seek."""
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        wanted = self.headers.get("Range", "")
        if wanted.startswith("bytes=") and "," not in wanted and size:
            first, _, last = wanted[6:].partition("-")
            try:
                if first:
                    start, end = int(first), min(int(last or end), end)
                else:
                    start = max(0, size - int(last))
                status = 206
            except ValueError:
                pass
            if start > end:
                return self.reply({}, 416, headers={"Content-Range": f"bytes */{size}"})
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0 and (data := f.read(min(left, 1 << 18))):
                self.wfile.write(data)
                left -= len(data)

    def allowed(self, need_token=True):
        # Host check stops other websites reaching this page through DNS tricks;
        # the token stops them sending commands to it.
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return False
        return not need_token or secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def media_allowed(self):
        # <img> and <video> cannot send the token header, so they use a same-site cookie.
        cookies = [c.strip() for c in self.headers.get("Cookie", "").split(";")]
        return self.allowed(False) and f"{COOKIE}={TOKEN}" in cookies

    def do_GET(self):
        app = self.app
        if self.path == "/ping":
            return self.reply({"app": "phone-sync"})
        if self.path == "/" and self.allowed(False):
            with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                return self.reply(f.read().replace("__TOKEN__", TOKEN).encode(), kind="text/html",
                                  headers={"Set-Cookie": f"{COOKIE}={TOKEN}; SameSite=Strict; HttpOnly; Path=/"})
        url = urllib.parse.urlsplit(self.path)
        if url.path in ("/thumb", "/media"):
            return self.get_media(url)
        if not self.allowed():
            return self.reply({"error": "Not allowed."}, 403)
        if self.path == "/api/state":
            app.last_seen = time.time()
            return self.reply(app.state())
        if self.path == "/api/plan":
            return self.reply(app.plan or {})
        if self.path == "/api/albums":
            return self.reply(app.albums())
        if self.path.startswith("/api/dupes/"):
            return self.reply(app.dup_list(self.path.rpartition("/")[2]))
        self.reply({"error": "Not found."}, 404)

    def get_media(self, url):
        if not self.media_allowed():
            return self.reply({"error": "Not allowed."}, 403)
        args = dict(urllib.parse.parse_qsl(url.query))
        try:
            path = self.app.dup_path(args["s"], args.get("d", "")) if "s" in args else \
                self.app.media_path(args.get("p", ""), args.get("f", ""))
            if url.path == "/media":
                return self.send_file(path)
            image = winshell.thumbnail(path, 1600 if args.get("big") else 256)
            self.reply(image, kind="image/bmp", headers={"Cache-Control": "private, max-age=86400"})
        except ConnectionError:
            pass  # the page stopped loading it, for example after scrolling on
        except (UserError, OSError, ValueError):
            self.reply({"error": "Not found."}, 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.allowed():
            return self.reply({"error": "Not allowed."}, 403)
        try:
            self.reply(self.action(json.loads(body or b"{}")) or {"ok": True})
        except (UserError, adb.AdbError) as e:
            self.reply({"error": str(e)}, 400)
        except Exception as e:
            self.reply({"error": f"Unexpected problem: {e}"}, 500)

    def action(self, d):
        app = self.app
        match self.path:
            case "/api/scan":
                app.start_scan()
            case "/api/sync":
                app.start_sync(d["plan"], d["decisions"], int(d["confirmed_deletes"]), d["flow"])
            case "/api/cancel":
                app.cancel.set()
            case "/api/select":
                app.select(d["serial"])
            case "/api/pair/add":
                app.add_pair(d["pc"], d["phone"], d["media_only"])
            case "/api/pair/add-children":
                app.add_children(d["pc"], d["phone"], d["names"], d["media_only"])
            case "/api/pc-children":
                return {"folders": app.pc_children(d["path"])}
            case "/api/pair/edit":
                app.edit_pair(d.pop("id"), **d)
            case "/api/pc-folder":
                return {"path": winshell.pick_folder("Choose a folder on this PC")}
            case "/api/phone-folders":
                return app.phone_folders(d.get("path", ""))
            case "/api/phone-folder/new":
                return app.make_phone_folder(d.get("parent", ""), d["name"])
            case "/api/open":
                os.startfile(app.pc_folder(d["path"]) if "path" in d else app.pair(d["id"])["pc"])
            case "/api/gallery":
                return {"files": app.media(d["id"])}
            case "/api/open-file":
                path = app.dup_path(d["scan"], d["file"]) if "scan" in d else app.media_path(d["id"], d["rel"])
                if d.get("folder"):
                    subprocess.Popen(f'explorer /select,"{path}"')
                else:
                    os.startfile(path)
            case "/api/folder/add":
                app.pc_folder_add(d["path"])
            case "/api/folder/remove":
                app.pc_folder_remove(d["path"])
            case "/api/clean-folders":
                app.set_clean_folders(d["folders"])
            case "/api/dup/setup":
                app.dup_setup(**d)
            case "/api/dup/scan":
                app.dup_scan(d["kind"])
            case "/api/dup/stop":
                app.dup_cancel.set()
            case "/api/dup/clean":
                app.dup_clean(d["scan"], d["rev"], d["remove"], int(d["confirmed"]))
            case "/api/settings":
                if "auto_sync" in d:
                    app.config["auto_sync"] = bool(d["auto_sync"])
                    app.save()
                if "autostart" in d:
                    set_autostart(d["autostart"])
            case "/api/quit":
                app.need_idle()
                threading.Timer(0.3, os._exit, (0,)).start()
            case _:
                raise UserError("Not found.")


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows, reuse would let two copies share the port
    daemon_threads = True


def main():
    background = "--background" in sys.argv
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        try:
            with urllib.request.urlopen(URL + "ping", timeout=3) as r:
                running = json.load(r).get("app") == "phone-sync"
        except (OSError, ValueError):
            running = False
        if not running:
            sys.exit(f"Port {PORT} is used by another program.")
        if not background:
            open_window()  # already running: just show it
        return
    app = Handler.app = App()
    if background:
        app.last_seen = 0
    threading.Thread(target=app.watch, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not background and "--no-window" not in sys.argv:
        open_window()
    # Without "start with Windows", close down a while after the window is closed.
    while background or "--no-window" in sys.argv or app.job or app.dup_scanning() or os.path.exists(SHORTCUT) \
            or time.time() - app.last_seen < 300:
        time.sleep(5)


if __name__ == "__main__":
    main()
