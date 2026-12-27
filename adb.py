"""Small client for the local ADB server: device list, shell commands, file transfer.

Speaks the ADB protocol directly rather than running adb.exe per file, which is
faster, avoids Windows quoting problems and gives byte-level progress and cancel.
"""
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys

HOST = ("127.0.0.1", 5037)
CHUNK = 64 * 1024
q = shlex.quote
# The folder the user sees: next to the exe, or next to this file when run from source.
HOME = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))


class AdbError(Exception):
    pass


class FileError(AdbError):
    """One file or folder failed; the connection itself is fine."""


class Cancelled(Exception):
    pass


def find_adb():
    for path in (
        os.path.join(HOME, "platform-tools", "adb.exe"),
        shutil.which("adb.exe"),  # plain "adb" can match adb.py in this folder
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk", "platform-tools", "adb.exe"),
    ):
        if path and os.path.isfile(path):
            return path
    return None


def start_server():
    exe = find_adb()
    if not exe:
        raise AdbError("ADB was not found. Put Google's platform-tools folder next to Phone Sync.")
    try:
        subprocess.run([exe, "start-server"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AdbError(f"ADB could not be started from {exe}.") from e


def _read(sock, n):
    parts = []
    while n:
        data = sock.recv(min(n, 1 << 20))
        if not data:
            raise AdbError("The phone was disconnected.")
        parts.append(data)
        n -= len(data)
    return b"".join(parts)


def _request(sock, service):
    data = service.encode("utf-8")
    sock.sendall(b"%04x" % len(data) + data)
    if _read(sock, 4) != b"OKAY":
        size = int(_read(sock, 4), 16)
        raise AdbError(_read(sock, size).decode("utf-8", "replace"))


def _connect(timeout=30):
    try:
        sock = socket.create_connection(HOST, timeout=2)
    except OSError:
        start_server()
        try:
            sock = socket.create_connection(HOST, timeout=5)
        except OSError as e:
            raise AdbError("Could not start ADB.") from e
    sock.settimeout(timeout)
    return sock


def devices():
    with _connect(10) as sock:
        _request(sock, "host:devices-l")
        text = _read(sock, int(_read(sock, 4), 16)).decode("utf-8", "replace")
    found = []
    for line in text.splitlines():
        bits = line.split()
        if len(bits) < 2:
            continue
        info = dict(b.split(":", 1) for b in bits[2:] if ":" in b)
        found.append({"serial": bits[0], "state": bits[1],
                      "model": info.get("model", "Android phone").replace("_", " ")})
    return found


class Device:
    def __init__(self, serial):
        self.serial = serial

    def _open(self, service, timeout):
        sock = _connect(timeout)
        try:
            _request(sock, "host:transport:" + self.serial)
            _request(sock, service)
            return sock
        except BaseException:
            sock.close()
            raise

    def shell(self, command, timeout=60):
        """Run a command; return (exit_code, stdout). Raises if output was cut short."""
        mark = "__PHONESYNC_EXIT__"
        out = bytearray()
        try:
            with self._open(f"exec:({command}) 2>/dev/null; echo {mark}$?", timeout) as sock:
                while data := sock.recv(1 << 16):
                    out += data
        except OSError as e:
            raise AdbError("The phone stopped responding.") from e
        body, sep, code = bytes(out).rpartition(mark.encode())
        # Without the end marker the output is incomplete. Never treat it as a result:
        # a half-finished listing would look like deleted files.
        if not sep or not code.strip().isdigit():
            raise AdbError("The phone was disconnected.")
        return int(code), body.decode("utf-8", "surrogateescape")

    def run(self, command, error, timeout=60):
        code, out = self.shell(command, timeout)
        if code:
            raise FileError(error)
        return out

    def stat(self, path):
        """(size, mtime) of a file, or None when it does not exist."""
        code, out = self.shell(f"if [ -e {q(path)} ]; then stat -c '%s %Y' {q(path)}; else echo none; fi")
        if out.strip() == "none":
            return None
        try:
            size, mtime = out.split()
            return int(size), int(mtime)
        except ValueError:
            raise AdbError(f"Could not read {path} on the phone.") from None

    def pull(self, remote, local, on_bytes, cancelled):
        try:
            with self._open("sync:", 60) as sock, open(local, "wb") as f:
                name = remote.encode("utf-8", "surrogateescape")
                sock.sendall(b"RECV" + struct.pack("<I", len(name)) + name)
                while True:
                    tag, size = struct.unpack("<4sI", _read(sock, 8))
                    if tag == b"DATA":
                        f.write(_read(sock, size))
                        on_bytes(size)
                        if cancelled():
                            raise Cancelled()
                    elif tag == b"DONE":
                        return
                    else:
                        raise FileError(_read(sock, size).decode("utf-8", "replace") or "Copy failed.")
        except (socket.timeout, ConnectionError) as e:
            raise AdbError("The phone stopped responding.") from e

    def push(self, local, remote, mtime, on_bytes, cancelled):
        try:
            with open(local, "rb") as f, self._open("sync:", 120) as sock:
                spec = f"{remote},{0o100644}".encode("utf-8", "surrogateescape")
                sock.sendall(b"SEND" + struct.pack("<I", len(spec)) + spec)
                while data := f.read(CHUNK):
                    if cancelled():
                        raise Cancelled()
                    sock.sendall(b"DATA" + struct.pack("<I", len(data)) + data)
                    on_bytes(len(data))
                sock.sendall(b"DONE" + struct.pack("<I", max(0, int(mtime)) & 0xFFFFFFFF))
                tag, size = struct.unpack("<4sI", _read(sock, 8))
                if tag != b"OKAY":
                    raise FileError(_read(sock, size).decode("utf-8", "replace") or "Copy failed.")
        except (socket.timeout, ConnectionError) as e:
            raise AdbError("The phone stopped responding.") from e
