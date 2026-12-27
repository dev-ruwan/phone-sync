"""Windows features used by the app, through ctypes so nothing extra is needed:
Explorer thumbnails, the folder chooser and the Recycle Bin."""
import ctypes
import os
import struct
import uuid
import winreg
from ctypes import POINTER, byref, c_int, c_uint, c_void_p, c_wchar_p, wintypes

ole32, shell32 = ctypes.OleDLL("ole32"), ctypes.WinDLL("shell32")
gdi32, user32 = ctypes.WinDLL("gdi32"), ctypes.WinDLL("user32")
gdi32.GetObjectW.argtypes = [c_void_p, c_int, c_void_p]
gdi32.DeleteObject.argtypes = [c_void_p]
gdi32.GetDIBits.argtypes = [c_void_p, c_void_p, c_uint, c_uint, c_void_p, c_void_p, c_uint]
user32.GetDC.argtypes, user32.GetDC.restype = [c_void_p], c_void_p
user32.ReleaseDC.argtypes = [c_void_p, c_void_p]
user32.GetForegroundWindow.restype = c_void_p


def guid(text):
    return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)


class Com:
    """COM for the current thread, closed again on exit."""

    def __enter__(self):
        ole32.CoInitializeEx(None, 2)

    def __exit__(self, *_):
        ctypes.WinDLL("ole32").CoUninitialize()


def call(ptr, index, types, *args):
    table = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *types)(table[index])(ptr, *args)


def release(ptr):
    table = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    ctypes.WINFUNCTYPE(c_uint, c_void_p)(table[2])(ptr)


class BITMAP(ctypes.Structure):
    _fields_ = [("type", c_int), ("w", c_int), ("h", c_int), ("stride", c_int),
                ("planes", wintypes.WORD), ("bpp", wintypes.WORD), ("bits", c_void_p)]


def thumbnail(path, size):
    """The thumbnail Explorer shows, as BMP bytes. Raises OSError if there is none."""
    with Com():
        item, bitmap = c_void_p(), c_void_p()
        ole32_create = ctypes.OleDLL("shell32").SHCreateItemFromParsingName
        ole32_create(c_wchar_p(os.path.normpath(path)), None, guid("bcc18b79-ba16-442f-80c4-8a59c30c463b"), byref(item))
        try:
            call(item, 3, [wintypes.SIZE, c_int, c_void_p], wintypes.SIZE(size, size), 0x8, byref(bitmap))
        finally:
            release(item)
        dc = user32.GetDC(None)
        try:
            info = BITMAP()
            gdi32.GetObjectW(bitmap, ctypes.sizeof(info), byref(info))
            w, h = info.w, abs(info.h)
            header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
            raw, head = ctypes.create_string_buffer(w * h * 4), ctypes.create_string_buffer(header, 40)
            if not gdi32.GetDIBits(dc, bitmap, 0, h, raw, head, 0):
                raise OSError("No thumbnail.")
        finally:
            user32.ReleaseDC(None, dc)
            gdi32.DeleteObject(bitmap)
        return b"BM" + struct.pack("<IHHI", 54 + len(raw.raw), 0, 0, 54) + header + raw.raw


class Pictures:
    """Reads pictures as tiny colour samples, using the image support built into Windows.

    Use from one thread, inside `with`."""

    def __enter__(self):
        ole32.CoInitializeEx(None, 0)
        self.factory = c_void_p()
        ole32.CoCreateInstance(guid("cacaf262-9370-4615-a13b-9f5539da4c0a"), None, 1,
                               guid("ec5ec8a9-c395-4314-9c77-54d7a935ff70"), byref(self.factory))
        return self

    def __exit__(self, *_):
        release(self.factory)
        ctypes.WinDLL("ole32").CoUninitialize()

    def sample(self, path, side):
        """Return (width, height, side*side BGR pixels, how it is turned). Raises OSError if unreadable."""
        open_ = []

        def new(owner, index, types, *args):
            out = c_void_p()
            call(owner, index, [*types, c_void_p], *args, byref(out))
            open_.append(out)
            return out

        try:
            decoder = new(self.factory, 3, [c_wchar_p, c_void_p, c_uint, c_int], path, None, 0x80000000, 0)
            frame = new(decoder, 13, [c_uint], 0)
            w, h = c_uint(), c_uint()
            call(frame, 3, [c_void_p, c_void_p], byref(w), byref(h))
            scaler = new(self.factory, 11, [])
            call(scaler, 8, [c_void_p, c_uint, c_uint, c_int], frame, side, side, 3)  # 3 averages the pixels
            pixels = new(self.factory, 10, [])
            call(pixels, 8, [c_void_p, c_void_p, c_int, c_void_p, ctypes.c_double, c_int], scaler,
                 guid("6fddc324-4e03-4bfe-b185-3d77768dc90c"), 0, None, 0.0, 0)
            stride = (side * 3 + 3) & ~3
            raw = ctypes.create_string_buffer(stride * side)
            call(pixels, 7, [c_void_p, c_uint, c_uint, c_void_p], None, stride, len(raw), raw)
            data = b"".join(raw.raw[y * stride:y * stride + side * 3] for y in range(side))
            return w.value, h.value, data, self.turn(frame, new)
        finally:
            for item in reversed(open_):
                release(item)

    @staticmethod
    def turn(frame, new):
        """The camera's rotation note (EXIF orientation), 1 to 8. 1 means upright."""
        value = ctypes.create_string_buffer(24)
        try:
            call(new(frame, 8, []), 5, [c_wchar_p, c_void_p], "System.Photo.Orientation", value)
        except OSError:
            return 1
        kind, number = struct.unpack_from("<H6xH", value.raw)
        ole32.PropVariantClear(value)
        return number if kind == 18 and 1 <= number <= 8 else 1


# Media Foundation names used below.
MF_VIDEO = "73646976-0000-0010-8000-00aa00389b71"
MF_NV12 = "3231564e-0000-0010-8000-00aa00389b71"
MF_MAJOR, MF_SUBTYPE = "48eba18e-f8c9-4687-bf11-0a74c9f96a8f", "f7e34c9a-42e8-4714-b74b-cb29d72c35e5"
MF_FRAME_SIZE, MF_ROTATION = "1652c33d-d6b2-4012-b834-72030849a37d", "c380465d-2271-428c-9b83-ecea3b4a85c1"
MF_DURATION, MF_CONVERT = "6c990d33-bb8e-477a-8598-0d5d96fcd88a", "0f81da2c-b537-4672-a8b2-a681b17307a3"
VIDEO_STREAM, ALL_STREAMS, WHOLE_FILE = 0xFFFFFFFC, 0xFFFFFFFE, 0xFFFFFFFF


class Videos(Pictures):
    """Reads tiny grey samples from videos, using the decoders built into Windows.

    Use from one thread, inside `with`."""

    def __enter__(self):
        super().__enter__()
        self.mf, self.rw = ctypes.OleDLL("mfplat"), ctypes.OleDLL("mfreadwrite")
        self.mf.MFStartup(0x20070, 0)
        return self

    def __exit__(self, *_):
        self.mf.MFShutdown()
        super().__exit__()

    def samples(self, path, side, places, stopped):
        """Return (width, height, seconds, turn, [side*side grey pixels at each place]).

        places are fractions of the length. turn is an EXIF-style number. Raises OSError if unreadable."""
        open_ = []

        def new(make, *args):
            out = c_void_p()
            make(*args, byref(out))
            open_.append(out)
            return out

        def number(item, name, wide=False):
            value = ctypes.c_uint64() if wide else c_uint()
            try:
                call(item, 8 if wide else 7, [c_void_p, c_void_p], guid(name), byref(value))
            except OSError:
                return 0
            return value.value

        def get(owner, index, types, *args):
            return new(lambda *a: call(owner, index, [*types, c_void_p], *a), *args)

        try:
            options = c_void_p()
            self.mf.MFCreateAttributes(byref(options), 1)
            open_.append(options)
            call(options, 21, [c_void_p, c_uint], guid(MF_CONVERT), 1)
            reader = new(self.rw.MFCreateSourceReaderFromURL, c_wchar_p(path), options)
            call(reader, 4, [c_uint, c_int], ALL_STREAMS, 0)
            call(reader, 4, [c_uint, c_int], VIDEO_STREAM, 1)
            native = get(reader, 5, [c_uint, c_uint], VIDEO_STREAM, 0)
            size, turned = number(native, MF_FRAME_SIZE, True), number(native, MF_ROTATION)
            w, h = size >> 32, size & 0xFFFFFFFF
            wanted = new(self.mf.MFCreateMediaType)
            call(wanted, 24, [c_void_p, c_void_p], guid(MF_MAJOR), guid(MF_VIDEO))
            call(wanted, 24, [c_void_p, c_void_p], guid(MF_SUBTYPE), guid(MF_NV12))
            call(reader, 7, [c_uint, c_void_p, c_void_p], VIDEO_STREAM, None, wanted)
            length = ctypes.create_string_buffer(24)
            call(reader, 12, [c_uint, c_void_p, c_void_p], WHOLE_FILE, guid(MF_DURATION), length)
            length = struct.unpack_from("<Q", length.raw, 8)[0]
            if not (w and h and length):
                raise OSError("Not a video Windows can read.")
            frames = [self.frame(reader, int(length * at), w, h, side, stopped) for at in places]
            return w, h, length / 1e7, {90: 6, 180: 3, 270: 8}.get(turned, 1), frames
        finally:
            for item in reversed(open_):
                release(item)

    def frame(self, reader, at, w, h, side, stopped):
        """The grey picture shown at a time (in 100 ns steps). Seeking lands early, so read on from there."""
        call(reader, 8, [c_void_p, c_void_p], ctypes.create_string_buffer(16),
             ctypes.create_string_buffer(struct.pack("<H6xq8x", 20, at), 24))
        last = None
        try:
            for _ in range(1500):
                if stopped():
                    raise OSError("Stopped.")
                flags, time, sample = c_uint(), ctypes.c_int64(), c_void_p()
                call(reader, 9, [c_uint, c_uint, c_void_p, c_void_p, c_void_p, c_void_p],
                     VIDEO_STREAM, 0, None, byref(flags), byref(time), byref(sample))
                if sample:
                    if last:
                        release(last)
                    last = sample
                if flags.value & 3 or sample and time.value >= at:  # failed, ended or arrived
                    break
            if not last:
                raise OSError("No picture at this point.")
            kind = c_void_p()
            call(reader, 6, [c_uint, c_void_p], VIDEO_STREAM, byref(kind))
            packed = ctypes.c_uint64()
            try:
                call(kind, 8, [c_void_p, c_void_p], guid(MF_FRAME_SIZE), byref(packed))
            finally:
                release(kind)
            return self.shrink(last, packed.value >> 32, packed.value & 0xFFFFFFFF, w, h, side)
        finally:
            if last:
                release(last)

    def shrink(self, sample, full_w, full_h, w, h, side):
        buffer, data, used = c_void_p(), c_void_p(), c_uint()
        call(sample, 41, [c_void_p], byref(buffer))
        open_ = [buffer]
        try:
            call(buffer, 3, [c_void_p, c_void_p, c_void_p], byref(data), None, byref(used))
            try:
                # NV12 starts with one brightness byte per pixel. Decoders may pad it, so crop to the real size.
                stride = used.value * 2 // 3 // full_h
                if stride < full_w:
                    raise OSError("Unexpected picture layout.")
                bitmap, scaler = c_void_p(), c_void_p()
                call(self.factory, 20, [c_uint, c_uint, c_void_p, c_uint, c_uint, c_void_p, c_void_p],
                     min(w, full_w), min(h, full_h), guid("6fddc324-4e03-4bfe-b185-3d77768dc908"),
                     stride, stride * min(h, full_h), data, byref(bitmap))
                open_.append(bitmap)
            finally:
                call(buffer, 4, [])
            call(self.factory, 11, [c_void_p], byref(scaler))
            open_.append(scaler)
            call(scaler, 8, [c_void_p, c_uint, c_uint, c_int], bitmap, side, side, 3)
            raw = ctypes.create_string_buffer(side * side)
            call(scaler, 7, [c_void_p, c_uint, c_uint, c_void_p], None, side, len(raw), raw)
            return raw.raw
        finally:
            for item in reversed(open_):
                release(item)


def pick_folder(title):
    """Show the Windows folder chooser. Returns "" when cancelled."""
    with Com():
        dialog, item, name = c_void_p(), c_void_p(), c_void_p()
        ole32.CoCreateInstance(guid("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7"), None, 1,
                               guid("d57c7288-d4ad-4768-be02-9d969532d960"), byref(dialog))
        try:
            call(dialog, 9, [c_uint], 0x20 | 0x40 | 0x800)  # folders only, real paths, must exist
            call(dialog, 17, [c_wchar_p], title)
            try:
                call(dialog, 3, [c_void_p], user32.GetForegroundWindow())
            except OSError as e:
                if e.winerror & 0xFFFFFFFF == 0x800704C7:  # cancelled
                    return ""
                raise
            call(dialog, 20, [c_void_p], byref(item))
            try:
                call(item, 5, [c_uint, c_void_p], 0x80058000, byref(name))
                path = ctypes.wstring_at(name)
                ctypes.WinDLL("ole32").CoTaskMemFree(name)
                return path
            finally:
                release(item)
        finally:
            release(dialog)


class FILEOP(ctypes.Structure):
    _fields_ = [("hwnd", c_void_p), ("func", c_uint), ("src", c_wchar_p), ("dst", c_wchar_p),
                ("flags", wintypes.WORD), ("aborted", wintypes.BOOL), ("map", c_void_p), ("title", c_wchar_p)]


BIN_KEY = "Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\BitBucket\\Volume\\"


def fits_bin(path):
    """False if Windows would delete the file permanently instead of recycling it."""
    root, name = ctypes.create_unicode_buffer(300), ctypes.create_unicode_buffer(60)
    kernel32 = ctypes.WinDLL("kernel32")
    path = os.path.normpath(path)
    if not kernel32.GetVolumePathNameW(path, root, 300):
        return False
    if kernel32.GetDriveTypeW(root.value) != 3:  # USB sticks and network drives have no Recycle Bin
        return False
    if not kernel32.GetVolumeNameForVolumeMountPointW(root.value, name, 60):
        return False
    volume = "{" + name.value.partition("{")[2].rstrip("\\")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, BIN_KEY + volume) as key:
            if winreg.QueryValueEx(key, "NukeOnDelete")[0]:
                return False
            return os.path.getsize(path) < winreg.QueryValueEx(key, "MaxCapacity")[0] << 20
    except FileNotFoundError:
        return True  # never changed from the defaults; Windows still warns if it can't recycle


def recycle(path):
    """Move a file to the Recycle Bin. Windows warns first if the drive has none."""
    op = FILEOP(None, 3, os.path.normpath(path) + "\0", None, 0x40 | 0x10 | 0x4 | 0x400 | 0x4000)
    with Com():
        code = shell32.SHFileOperationW(byref(op))
    if code or op.aborted or os.path.exists(path):
        raise OSError(0, "could not be moved to the Recycle Bin")
