#!/usr/bin/env python3
"""Crop Video - a minimal video viewer/cropper modeled on Crop View. See README.md for keys."""
import ctypes
import functools
import os
import re
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import av
from PySide6.QtCore import Qt, QRectF, QPointF, QSize, QUrl, QThread, Signal, QTimer
from PySide6.QtGui import (QAction, QColor, QPainterPath, QGuiApplication, QIcon, QImage,
                           QKeySequence, QPainter, QPalette, QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QFileDialog, QLabel, QMainWindow,
                               QMessageBox, QStatusBar, QToolBar, QToolButton, QWidget,
                               QHBoxLayout, QVBoxLayout, QSlider, QProgressBar)

APP_NAME = "Crop Video"
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".ts", ".mts", ".wmv", ".flv")
HANDLE_CURSORS = {"tl": Qt.SizeFDiagCursor, "br": Qt.SizeFDiagCursor,
                  "tr": Qt.SizeBDiagCursor, "bl": Qt.SizeBDiagCursor,
                  "l": Qt.SizeHorCursor, "r": Qt.SizeHorCursor,
                  "t": Qt.SizeVerCursor, "b": Qt.SizeVerCursor,
                  "move": Qt.SizeAllCursor}


# ---------------------------------------------------------------- helpers
def natural_key(name):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name.casefold())]


# ------------------------------------------------------- Files (Nautilus) sort
# Nautilus 42 stores a folder's sort in GVFS metadata. Icon view (the default
# viewer here) uses "name", "size", "type", "modification date", "access date",
# "creation date"; list view uses column attributes such as "date_modified".
ICON_SORT = ("metadata::nautilus-icon-view-sort-by", "metadata::nautilus-icon-view-sort-reversed")
LIST_SORT = ("metadata::nautilus-list-view-sort-column", "metadata::nautilus-list-view-sort-reversed")
SORT_ALIASES = {
    "name": "name",
    "size": "size",
    "type": "type", "detailed_type": "type",
    "modification date": "mtime", "modification-date": "mtime", "mtime": "mtime", "date_modified": "mtime",
    "access date": "atime", "access-date": "atime", "atime": "atime", "date_accessed": "atime",
    "creation date": "btime", "creation-date": "btime", "btime": "btime", "date_created": "btime",
    "starred": "name",
    "trashed": "mtime", "trashed_on": "mtime", "trash-time": "mtime",
    "recency": "mtime",
}


def _gio_attrs(path, attrs):
    out = {}
    try:
        r = subprocess.run(["gio", "info", "-a", attrs, "--", path], capture_output=True, text=True, timeout=10)
    except Exception:
        return out
    for line in r.stdout.splitlines():
        m = re.match(r"\s+([\w:.\-]+):\s?(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def _gsettings(key):
    try:
        r = subprocess.run(["gsettings", "get", "org.gnome.nautilus.preferences", key],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip().strip("'") if r.returncode == 0 else ""
    except Exception:
        return ""


def _truthy(v):
    return str(v).strip().lower() in ("true", "1", "yes")


def folder_sort(folder):
    # Returns (mode, reversed, source) as Files would sort this folder.
    md = _gio_attrs(folder, "metadata::*")
    view = _gsettings("default-folder-viewer") or "icon-view"
    order = [LIST_SORT, ICON_SORT] if view == "list-view" else [ICON_SORT, LIST_SORT]
    for by_key, rev_key in order:
        if by_key in md or rev_key in md:
            by = md.get(by_key)
            rev = md.get(rev_key)
            if by is None:
                by = _gsettings("default-sort-order") or "name"
            if rev is None:
                rev = _gsettings("default-sort-in-reverse-order") or "false"
            return SORT_ALIASES.get(by.strip().lower(), "name"), _truthy(rev), by_key.split("::")[1]
    by = _gsettings("default-sort-order") or "name"
    rev = _gsettings("default-sort-in-reverse-order") or "false"
    return SORT_ALIASES.get(by.lower(), "name"), _truthy(rev), "gsettings default"


try:
    _glib = ctypes.CDLL("libglib-2.0.so.0")
    _glib.g_utf8_collate_key_for_filename.restype = ctypes.c_void_p
    _glib.g_utf8_collate_key_for_filename.argtypes = [ctypes.c_char_p, ctypes.c_ssize_t]
    _glib.g_free.argtypes = [ctypes.c_void_p]
except Exception:
    _glib = None


def name_sort_key(name):
    # Same collation Nautilus uses; names starting with '.' or '#' sort last.
    last = 1 if name[:1] in (".", "#") else 0
    if _glib is not None:
        p = _glib.g_utf8_collate_key_for_filename(name.encode("utf-8", "surrogateescape"), -1)
        if p:
            k = ctypes.string_at(p)
            _glib.g_free(p)
            return (last, k)
    return (last, tuple(natural_key(name)))


_libc = None


def birth_time(path, st):
    global _libc
    try:
        import struct
        if _libc is None:
            _libc = ctypes.CDLL(None, use_errno=True)
        buf = ctypes.create_string_buffer(256)
        if _libc.statx(-100, os.fsencode(path), 0, 0x800, buf) == 0:
            mask = struct.unpack_from("I", buf.raw, 0)[0]
            if mask & 0x800:
                sec = struct.unpack_from("q", buf.raw, 80)[0]
                nsec = struct.unpack_from("I", buf.raw, 88)[0]
                return sec + nsec / 1e9
    except Exception:
        pass
    return st.st_ctime


_TYPE_DESC = None


def type_description(path):
    # Mime type description as Files shows it ("PNG image"), from the shared-mime-info cache.
    global _TYPE_DESC
    import mimetypes
    mime = mimetypes.guess_type(path)[0] or ""
    ext = os.path.splitext(path)[1].lower()
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".tif": "image/tiff", ".tiff": "image/tiff",
            ".bmp": "image/bmp", ".webp": "image/webp", ".png": "image/png", ".gif": "image/gif",
            ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska", ".mov": "video/quicktime",
            ".webm": "video/webm", ".avi": "video/x-msvideo", ".ts": "video/mp2t", ".mts": "video/mp2t",
            ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv"}.get(ext, mime)
    if _TYPE_DESC is None:
        _TYPE_DESC = {}
        try:
            import glob
            import xml.etree.ElementTree as ET
            lang = (os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or "C").split(".")[0]
            for f in glob.glob("/usr/share/mime/packages/*.xml"):
                try:
                    root = ET.parse(f).getroot()
                except Exception:
                    continue
                for mt in root.iter():
                    if not mt.tag.endswith("mime-type"):
                        continue
                    name = mt.get("type") or ""
                    if not name.startswith(("image/", "video/")):
                        continue
                    plain, local = None, None
                    for c in mt:
                        if not c.tag.endswith("comment"):
                            continue
                        lg = c.get("{http://www.w3.org/XML/1998/namespace}lang")
                        if lg is None:
                            plain = c.text
                        elif lg == lang or (lang.startswith(lg) and local is None):
                            local = c.text
                    desc = local or plain
                    if desc:
                        _TYPE_DESC[name] = desc
        except Exception:
            _TYPE_DESC = {}
    return _TYPE_DESC.get(mime) or mime or ext


def sort_files(paths, mode, reversed_):
    def st(p):
        try:
            return os.stat(p)
        except OSError:
            return None
    items = []
    for p in paths:
        s = st(p)
        items.append((p, s))
    nk = lambda it: name_sort_key(os.path.basename(it[0]))
    if mode == "size":
        key = lambda it: (it[1].st_size if it[1] else -1, nk(it))
    elif mode == "type":
        key = lambda it: (type_description(it[0]).casefold(), nk(it))
    elif mode == "mtime":
        key = lambda it: (it[1].st_mtime if it[1] else 0, nk(it))
    elif mode == "atime":
        key = lambda it: (it[1].st_atime if it[1] else 0, nk(it))
    elif mode == "btime":
        key = lambda it: (birth_time(it[0], it[1]) if it[1] else 0, nk(it))
    else:
        key = nk
    items.sort(key=key, reverse=reversed_)
    return [it[0] for it in items]


def list_videos(folder):
    out = []
    with os.scandir(folder) as it:
        for e in it:
            if e.is_file() and e.name.lower().endswith(VIDEO_EXTS):
                out.append(os.path.join(folder, e.name))
    mode, rev, _src = folder_sort(folder)
    return sort_files(out, mode, rev)



def home_trash(path):
    """FreeDesktop-spec move into ~/.local/share/Trash (works across filesystems)."""
    import datetime
    import urllib.parse
    base = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "Trash")
    files_dir, info_dir = os.path.join(base, "files"), os.path.join(base, "info")
    os.makedirs(files_dir, exist_ok=True)
    os.makedirs(info_dir, exist_ok=True)
    name = os.path.basename(path)
    stem, ext = os.path.splitext(name)
    cand, n = name, 1
    while os.path.lexists(os.path.join(files_dir, cand)) or os.path.lexists(os.path.join(info_dir, cand + ".trashinfo")):
        n += 1
        cand = "%s.%d%s" % (stem, n, ext)
    info = os.path.join(info_dir, cand + ".trashinfo")
    with open(info, "w") as f:
        f.write("[Trash Info]\nPath=%s\nDeletionDate=%s\n" % (
            urllib.parse.quote(os.path.abspath(path)), datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")))
    try:
        shutil.move(path, os.path.join(files_dir, cand))
    except Exception:
        if os.path.exists(info):
            os.unlink(info)
        raise


def trash_file(path):
    """Move to Trash (recoverable). Returns (ok, error_text).
    gio trash first; on drives where gio cannot create a trash folder (e.g. the
    root-owned writable USB), fall back to the home Trash."""
    err = ""
    try:
        r = subprocess.run(["gio", "trash", "--", path], capture_output=True, text=True, timeout=60)
        if r.returncode == 0 and not os.path.exists(path):
            return True, ""
        err = (r.stderr or r.stdout or "gio trash failed").strip()
    except Exception as e:  # gio missing etc.
        err = str(e)
    try:
        home_trash(path)
        return True, ""
    except Exception as e:
        return False, "%s; fallback: %s" % (err, e)





# ------------------------------------------------------------ video reading
def probe(path):
    """ffprobe summary of a file: dict with video/audio stream info, or raises."""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", "--", path],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise IOError((r.stderr or "ffprobe failed").strip())
    import json
    return json.loads(r.stdout)


def count_frames(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", "--", path],
                       capture_output=True, text=True, timeout=3600)
    try:
        return int(r.stdout.strip().split(",")[0])
    except Exception:
        return -1


def audio_md5(path):
    """MD5 of the audio stream packets (stream copy), or None if no audio."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a", "-c", "copy", "-f", "md5", "-"],
                       capture_output=True, text=True, timeout=3600)
    out = r.stdout.strip()
    return out.split("=", 1)[1] if out.startswith("MD5=") else None


class VideoSource:
    """Frame-accurate random access to a video's frames, oriented as players show them.

    Frames are indexed in display (presentation) order.  Seeking uses the container
    index to land on the keyframe at or before the target, then decodes forward
    until the wanted frame; recently shown frames are kept in a small cache so
    stepping back is instant.
    """
    CACHE = 48

    def __init__(self, path):
        self.path = path
        self.container = av.open(path)
        if not self.container.streams.video:
            raise IOError("No video stream")
        self.stream = self.container.streams.video[0]
        try:
            self.stream.thread_type = "AUTO"
        except Exception:
            pass
        self.audio_streams = len(self.container.streams.audio)
        cc = self.stream.codec_context
        self.codec = cc.name
        self.pix_fmt = cc.pix_fmt or ""
        self.stored_w, self.stored_h = cc.width, cc.height
        self.sar = self.stream.sample_aspect_ratio
        self.time_base = self.stream.time_base
        # NB: average_rate is frames / track duration, which is wrong when the track
        # duration is inflated (e.g. a QuickTime tmcd timecode track makes the video
        # track report ~27 s for a 3.7 s clip).  The real rate is measured from the
        # decoded frame timestamps below.
        self.guessed_fps = float(self.stream.guessed_rate) if self.stream.guessed_rate else 0.0
        self.fps = self.guessed_fps or 25.0
        self.rotation = 0
        # decode every frame once to learn the exact presentation order / timestamps
        pts = []
        first = None
        for f in self.container.decode(self.stream):
            if first is None:
                first = f
                self.rotation = self._norm_rotation(getattr(f, "rotation", 0) or 0)
            pts.append(f.pts if f.pts is not None else (f.dts if f.dts is not None else 0))
        if not pts:
            raise IOError("No decodable video frames")
        self.pts = pts
        self.n = len(pts)
        self.start_pts = pts[0]
        tb = float(self.time_base)
        self.times = [(p - self.start_pts) * tb for p in pts]
        # duration of the last frame
        if self.n >= 2:
            last_d = self.times[-1] - self.times[-2]
        else:
            last_d = 1.0 / self.fps if self.fps else 0.04
        self.duration = self.times[-1] + max(last_d, 0.0)
        deltas = sorted(b - a for a, b in zip(self.times, self.times[1:]) if b - a > 1e-9)
        if deltas:
            self.fps = 1.0 / deltas[len(deltas) // 2]      # median frame interval
        elif self.n == 1:
            self.fps = self.guessed_fps or 25.0
        self.ten_bit = "10" in self.pix_fmt or "12" in self.pix_fmt or "p010" in self.pix_fmt
        # restart decoding from the beginning
        self._gen = None
        self._next = 0           # index the sequential decoder will yield next
        self.cache = {}
        self.order = []
        self.pos = 0
        w, h = self.stored_w, self.stored_h
        if self.rotation in (90, 270):
            w, h = h, w
        self.width, self.height = w, h

    @staticmethod
    def _norm_rotation(r):
        r = int(round(float(r))) % 360
        return r if r in (0, 90, 180, 270) else 0

    def close(self):
        try:
            self.container.close()
        except Exception:
            pass

    def _orient(self, arr):
        # frame.rotation is the counter-clockwise angle; numpy rot90 is counter-clockwise
        if self.rotation:
            arr = np.rot90(arr, k=self.rotation // 90)
        return np.ascontiguousarray(arr)

    def _decode_to(self, i):
        """Decode sequentially (seeking first if needed) until frame i is cached."""
        if self._gen is None or i < self._next or i > self._next + 60:
            self.container.seek(self.pts[i], stream=self.stream, backward=True)
            self._gen = self.container.decode(self.stream)
            self._next = None
        guard = 0
        while i not in self.cache:
            try:
                f = next(self._gen)
            except StopIteration:
                self._gen = None
                raise IOError("Could not decode frame %d" % i)
            p = f.pts if f.pts is not None else f.dts
            if self._next is None:
                # locate this frame in the index (first occurrence at or after the seek point)
                try:
                    idx = self.pts.index(p)
                except ValueError:
                    idx = min(range(self.n), key=lambda k: abs(self.pts[k] - (p or 0)))
                self._next = idx
            idx = self._next
            self._next += 1
            if idx >= self.n:
                break
            self._put(idx, self._orient(f.to_ndarray(format="rgb24")))
            guard += 1
            if guard > 100000:
                raise IOError("Decoder did not reach frame %d" % i)
        if i not in self.cache:
            raise IOError("Could not decode frame %d" % i)

    def _put(self, i, arr):
        self.cache[i] = arr
        self.order.append(i)
        while len(self.order) > self.CACHE:
            old = self.order.pop(0)
            if old != i:
                self.cache.pop(old, None)

    def frame(self, i):
        i = max(0, min(self.n - 1, int(i)))
        if i not in self.cache:
            self._decode_to(i)
        self.pos = i
        # keep sequential decoder aligned when we came from the cache going forward
        return self.cache[i]

    def next_sequential(self, i):
        """Playback helper: get frame i preferring sequential decoding."""
        return self.frame(i)


def rgb_to_qimage(arr):
    h, w = arr.shape[:2]
    arr = np.ascontiguousarray(arr)
    q = QImage(arr.data, w, h, arr.strides[0], QImage.Format_RGB888)
    return q.copy()


# ------------------------------------------------------------ edit model
# Edits are kept as an ordered list of operations applied to the oriented source
# frames: ("crop", x0, y0, x1, y1) in the pixels of the frame at that point,
# ("cw",), ("ccw",), ("flip",).  The preview and the ffmpeg filter chain are both
# generated from this list, so they match.
def apply_ops(arr, ops):
    for op in ops:
        k = op[0]
        if k == "crop":
            _x0, y0, x1, y1 = op[1:]
            arr = arr[y0:y1, op[1]:x1]
        elif k == "cw":
            arr = np.rot90(arr, k=-1)
        elif k == "ccw":
            arr = np.rot90(arr, k=1)
        elif k == "flip":
            arr = arr[:, ::-1]
    return np.ascontiguousarray(arr)


def ops_size(w, h, ops):
    for op in ops:
        if op[0] == "crop":
            w, h = op[3] - op[1], op[4] - op[2]
        elif op[0] in ("cw", "ccw"):
            w, h = h, w
    return w, h


def snap_even_box(box, iw, ih):
    """Snap a crop box to even offsets and even width/height (yuv420 / H.264)."""
    x0, y0, x1, y1 = [int(v) for v in box]
    x0 -= x0 % 2
    y0 -= y0 % 2
    w = x1 - x0
    h = y1 - y0
    w -= w % 2
    h -= h % 2
    maxw = iw - x0
    maxh = ih - y0
    if w > maxw:
        w = maxw - maxw % 2
    if h > maxh:
        h = maxh - maxh % 2
    if w < 2 or h < 2:
        return None
    return [x0, y0, x0 + w, y0 + h]


def build_filters(rotation, ops, trim=None):
    fl = []
    if trim is not None:
        in_f, out_f = trim
        fl.append("trim=start_frame=%d:end_frame=%d" % (in_f, out_f + 1))
        fl.append("setpts=PTS-STARTPTS")
    # ffmpeg autorotation is disabled on input (-noautorotate) and done here explicitly.
    if rotation == 90:        # PyAV/ffprobe rotation 90 = display by turning 90 counter-clockwise
        fl.append("transpose=2")
    elif rotation == 270:     # rotation -90 / 270 = display by turning 90 clockwise
        fl.append("transpose=1")
    elif rotation == 180:
        fl += ["hflip", "vflip"]
    for op in ops:
        if op[0] == "crop":
            x0, y0, x1, y1 = op[1:]
            fl.append("crop=%d:%d:%d:%d:exact=1" % (x1 - x0, y1 - y0, x0, y0))
        elif op[0] == "cw":
            fl.append("transpose=1")
        elif op[0] == "ccw":
            fl.append("transpose=2")
        elif op[0] == "flip":
            fl.append("hflip")
    fl.append("setsar=1")
    return ",".join(fl)


# ------------------------------------------------------------ export
def tmp_dir():
    """Folder for the temporary export file.

    CROPVIDEO_TMPDIR, if set, names the folder to use (handy when the system temp
    folder is on a small disk).  Otherwise the standard system temp folder is used:
    tempfile.gettempdir(), which honours $TMPDIR / $TEMP / $TMP and falls back to /tmp.
    If the chosen folder can't be created or written, the system temp folder is used.
    """
    candidates = []
    custom = os.environ.get("CROPVIDEO_TMPDIR")
    if custom:
        candidates.append(os.path.expanduser(custom))
    candidates.append(os.path.join(tempfile.gettempdir(), "cropvideo"))
    for d in candidates:
        try:
            os.makedirs(d, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
        except OSError:
            pass
    return tempfile.gettempdir()


_NVENC_OK = None


def nvenc_ok(codec="h264_nvenc"):
    global _NVENC_OK
    if codec == "h264_nvenc" and _NVENC_OK is not None:
        return _NVENC_OK
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=256x256:rate=1:duration=1",
                            "-c:v", codec, "-f", "null", "-"], capture_output=True, timeout=60)
        ok = r.returncode == 0
    except Exception:
        ok = False
    if codec == "h264_nvenc":
        _NVENC_OK = ok
    return ok


def encoder_chain(ext, ten_bit, src_codec=""):
    """Ordered list of (label, video encoder args) to try for this output."""
    ext = ext.lower()
    if ext == ".webm":
        if ten_bit:
            return [("VP9", ["-c:v", "libvpx-vp9", "-crf", "18", "-b:v", "0", "-pix_fmt", "yuv420p10le", "-row-mt", "1"])]
        return [("VP9", ["-c:v", "libvpx-vp9", "-crf", "18", "-b:v", "0", "-pix_fmt", "yuv420p", "-row-mt", "1"])]
    out = []
    if ten_bit:
        if nvenc_ok("hevc_nvenc"):
            out.append(("HEVC NVENC", ["-c:v", "hevc_nvenc", "-preset", "p7", "-tune", "hq", "-cq", "18",
                                       "-pix_fmt", "p010le", "-profile:v", "main10"]))
        out.append(("x265", ["-c:v", "libx265", "-crf", "18", "-pix_fmt", "yuv420p10le"]))
        return out
    if nvenc_ok():
        out.append(("H.264 NVENC", ["-c:v", "h264_nvenc", "-preset", "p7", "-tune", "hq", "-cq", "18", "-pix_fmt", "yuv420p"]))
    out.append(("x264", ["-c:v", "libx264", "-crf", "18", "-preset", "slow", "-pix_fmt", "yuv420p"]))
    return out


def build_ffmpeg_cmd(src, dst, rotation, ops, venc, ext, trim=None, audio_trim=None, has_audio=True):
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-noautorotate", "-i", src,
           "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0",
           "-vf", build_filters(rotation, ops, trim=trim)] + venc
    if trim is not None and has_audio and audio_trim is not None:
        t0, t1 = audio_trim
        cmd += ["-af", "atrim=start=%.6f:end=%.6f,asetpts=PTS-STARTPTS" % (t0, t1)]
        if ext.lower() == ".webm":
            cmd += ["-c:a", "libopus", "-b:a", "128k"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-metadata:s:v:0", "rotate=0", "-vsync", "0"]
    if ext.lower() in (".mp4", ".mov", ".m4v"):
        # never write a tmcd timecode track: a copied timecode (e.g. 01:00:27:13)
        # inflates the video track / movie duration reported by ffprobe and players
        cmd += ["-movflags", "+faststart", "-write_tmcd", "0"]
        if any(a in ("hevc_nvenc", "libx265") for a in venc):
            cmd += ["-tag:v", "hvc1"]
    cmd += ["-progress", "pipe:1", "-nostats", dst]
    return cmd


def strip_rotation(path):
    """ffmpeg 4.4 copies the source display matrix into a re-encoded MP4/MOV even with
    -metadata rotate=0.  If the output still carries a rotation, remux (stream copy)
    with rotate=0, which drops it.  Pixels are untouched; audio stays bit-identical."""
    try:
        info = probe(path)
    except Exception:
        return
    rot = 0
    for st in info.get("streams", []):
        if st.get("codec_type") != "video":
            continue
        for sd in st.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = int(round(float(sd["rotation"])))
        try:
            rot = rot or int(round(float((st.get("tags") or {}).get("rotate", 0))))
        except ValueError:
            pass
    if rot % 360 == 0:
        return
    ext = os.path.splitext(path)[1]
    tmp = path + ".norot" + ext
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-i", path, "-map", "0",
           "-c", "copy", "-metadata:s:v:0", "rotate=0"]
    if ext.lower() in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart", "-write_tmcd", "0"]
    cmd.append(tmp)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
        os.replace(tmp, path)
    elif os.path.exists(tmp):
        os.unlink(tmp)


class ExportJob:
    """Runs ffmpeg, reporting progress 0..1.  Runs in a worker thread."""
    def __init__(self, src, dst, rotation, ops, ten_bit, duration, src_codec="",
                 trim=None, audio_trim=None, has_audio=True):
        self.src, self.dst = src, dst
        self.rotation, self.ops = rotation, list(ops)
        self.ten_bit, self.duration, self.src_codec = ten_bit, duration, src_codec
        self.trim, self.audio_trim, self.has_audio = trim, audio_trim, has_audio
        self.proc = None
        self.cancelled = False
        self.encoder_used = None

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass

    def run(self, progress=None):
        ext = os.path.splitext(self.dst)[1]
        errors = []
        for label, venc in encoder_chain(ext, self.ten_bit, self.src_codec):
            if self.cancelled:
                raise IOError("Cancelled")
            cmd = build_ffmpeg_cmd(self.src, self.dst, self.rotation, self.ops, venc, ext,
                                   trim=self.trim, audio_trim=self.audio_trim, has_audio=self.has_audio)
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for line in self.proc.stdout:
                line = line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        t = int(line.split("=", 1)[1]) / 1e6
                        if progress and self.duration > 0:
                            progress(max(0.0, min(0.999, t / self.duration)))
                    except ValueError:
                        pass
            err = self.proc.stderr.read()
            rc = self.proc.wait()
            if self.cancelled:
                raise IOError("Cancelled")
            if rc == 0 and os.path.exists(self.dst) and os.path.getsize(self.dst) > 0:
                self.encoder_used = label
                strip_rotation(self.dst)
                if progress:
                    progress(1.0)
                return label
            errors.append("%s: %s" % (label, (err or "ffmpeg exit %d" % rc).strip()[-800:]))
            if os.path.exists(self.dst):
                os.unlink(self.dst)
        raise IOError("Encoding failed.\n" + "\n".join(errors))


def verify_output(src_info, dst, expect_w, expect_h):
    """Check the encoded file before it replaces anything.  Returns (ok, message)."""
    try:
        info = probe(dst)
    except Exception as e:
        return False, "ffprobe could not read the output: %s" % e
    vs = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if not vs:
        return False, "The output has no video stream."
    v = vs[0]
    if (int(v.get("width", 0)), int(v.get("height", 0))) != (expect_w, expect_h):
        return False, "Output size is %sx%s, expected %dx%d." % (v.get("width"), v.get("height"), expect_w, expect_h)
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd and int(round(float(sd["rotation"]))) % 360 != 0:
            return False, "The output still carries a rotation tag."
    n_out = count_frames(dst)
    if src_info.get("frames") is not None and n_out != src_info["frames"]:
        return False, "Output has %d frames, expected %d." % (n_out, src_info["frames"])
    a_out = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if len(a_out) != src_info.get("audio", 0):
        return False, "Output has %d audio streams, the source has %d." % (len(a_out), src_info.get("audio", 0))
    if src_info.get("trimmed"):
        exp_dur = src_info.get("expect_duration")
        if exp_dur is not None:
            try:
                got_dur = float(info.get("format", {}).get("duration") or v.get("duration") or 0)
            except ValueError:
                got_dur = 0.0
            tol = max(0.25, 2.0 / max(1.0, float(src_info.get("fps") or 24.0)))
            if abs(got_dur - exp_dur) > tol:
                return False, "Output duration is %.2fs, expected %.2fs." % (got_dur, exp_dur)
    elif src_info.get("audio", 0):
        if audio_md5(dst) != src_info.get("audio_md5"):
            return False, "The audio in the output differs from the source."
    return True, ""

# ----------------------------------------------------------------- canvas
class Canvas(QWidget):
    HIT = 8
    DRAG_START = 4   # px of movement before a drag outside crop mode starts crop mode
    FIT_MARGIN = 16  # px of dark margin left around the frame when fitted, so a crop can start outside it

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.qimage = None
        self.iw = self.ih = 0
        self.message = "No video"
        self.crop_mode = False
        self.box = None          # [x0, y0, x1, y1] in original image pixels
        self.drag = None
        self.last_pos = None
        # press outside crop mode: (widget pos, image anchor, started outside the frame)
        self.pending = None
        self._cache = None
        # zoom: None = fit to window; otherwise absolute scale (widget px per image px)
        self.zoom = None
        self.pan = [0.0, 0.0]    # top-left of the image in widget coordinates when zoomed
        self.pan_drag = None     # (last widget pos) while panning with middle button / Space+drag
        self.space_down = False
        self.space_panned = False
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(240, 160)
        self.setAutoFillBackground(False)

    # ---- image / geometry
    def set_image(self, q, message="", keep_box=False):
        """Show a QImage (already transformed). Crop box/mode survive frame changes when keep_box."""
        if not keep_box:
            self.box = None
            self.drag = None
            self.pending = None
        self._cache = None
        if q is None or q.isNull():
            self.qimage = None
            self.iw = self.ih = 0
            self.message = message or "No video"
        else:
            self.qimage = q
            self.iw, self.ih = q.width(), q.height()
        self.update_cursor(None)
        self.update()

    def update_frame(self, q):
        """Replace the displayed frame (playback / stepping) without touching crop state."""
        if q is None or q.isNull():
            return
        if (q.width(), q.height()) != (self.iw, self.ih):
            self.set_image(q, keep_box=True)
            return
        self.qimage = q
        self._cache = None
        self.update()

    def fit_margin(self):
        # never let the margin eat the whole viewport (tiny windows)
        return max(0.0, min(float(self.FIT_MARGIN), (min(self.width(), self.height()) - 8) / 2.0))

    def fit_scale(self):
        if not self.iw:
            return 1.0
        m = self.fit_margin()
        return min(1.0, (self.width() - 2 * m) / self.iw, (self.height() - 2 * m) / self.ih)

    def scale(self):
        if not self.iw:
            return 1.0
        if self.zoom is None:
            return self.fit_scale()
        return self.zoom

    def origin(self):
        s = self.scale()
        if self.zoom is None:
            return (self.width() - self.iw * s) / 2.0, (self.height() - self.ih * s) / 2.0
        self.clamp_pan()
        return self.pan[0], self.pan[1]

    def clamp_pan(self):
        s = self.zoom if self.zoom is not None else self.fit_scale()
        for i, (view, size) in enumerate(((self.width(), self.iw), (self.height(), self.ih))):
            total = size * s
            if total <= view:
                # smaller than the view: keep it fully inside, but don't force centring
                # (so the point under the cursor stays put while zooming)
                self.pan[i] = max(0.0, min(view - total, self.pan[i]))
            else:
                self.pan[i] = max(view - total, min(0.0, self.pan[i]))

    def min_zoom(self):
        return min(self.fit_scale(), 0.10)

    MAX_ZOOM = 32.0

    def reset_zoom(self):
        self.zoom = None
        self.pan = [0.0, 0.0]
        self._cache = None
        self.update()
        self.win.update_status()

    def zoom_by(self, factor, anchor=None):
        """Multiply the zoom by factor, keeping the image point under anchor fixed."""
        if not self.iw or factor <= 0:
            return
        if anchor is None:
            anchor = QPointF(self.width() / 2.0, self.height() / 2.0)
        s0 = self.scale()
        ox, oy = self.origin()
        ix = (anchor.x() - ox) / s0
        iy = (anchor.y() - oy) / s0
        s1 = max(self.min_zoom(), min(self.MAX_ZOOM, s0 * factor))
        fit = self.fit_scale()
        if abs(s1 - s0) < 1e-9:
            return
        # zooming out from above fit snaps to fit-to-window when it reaches fit;
        # zooming out again from fit goes below fit (down to min_zoom)
        if factor < 1 and s0 > fit + 1e-9 and s1 <= fit + 1e-9:
            self.reset_zoom()
            return
        self.zoom = s1
        self.pan = [anchor.x() - ix * s1, anchor.y() - iy * s1]
        self.clamp_pan()
        self._cache = None
        self.update()
        self.win.update_status()

    def zoom_percent(self):
        return int(round(self.scale() * 100))

    def pan_by(self, dx, dy):
        if self.zoom is None:
            return
        self.pan[0] += dx
        self.pan[1] += dy
        self.clamp_pan()
        self.update()

    def can_pan(self):
        if self.zoom is None:
            return False
        s = self.zoom
        return self.iw * s > self.width() + 0.5 or self.ih * s > self.height() + 0.5

    def to_img(self, p):
        s = self.scale()
        ox, oy = self.origin()
        x = round((p.x() - ox) / s)
        y = round((p.y() - oy) / s)
        return max(0, min(self.iw, x)), max(0, min(self.ih, y))

    def to_wid(self, x, y):
        s = self.scale()
        ox, oy = self.origin()
        return QPointF(ox + x * s, oy + y * s)

    # ---- crop box logic
    def on_image(self, p):
        if not self.qimage:
            return False
        ox, oy = self.origin()
        s = self.scale()
        return ox <= p.x() <= ox + self.iw * s and oy <= p.y() <= oy + self.ih * s

    def square_from(self, a, p):
        ax, ay = a
        dx, dy = p[0] - ax, p[1] - ay
        sx = 1 if dx > 0 else -1 if dx < 0 else (1 if self.iw - ax >= ax else -1)
        sy = 1 if dy > 0 else -1 if dy < 0 else (1 if self.ih - ay >= ay else -1)
        avx = self.iw - ax if sx > 0 else ax
        avy = self.ih - ay if sy > 0 else ay
        n = min(max(abs(dx), abs(dy)), avx, avy)
        if n <= 0:
            return None
        return self.norm(ax, ay, ax + sx * n, ay + sy * n)

    @staticmethod
    def norm(x0, y0, x1, y1):
        return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]

    def rect_from(self, a, p, square):
        if square:
            return self.square_from(a, p)
        b = self.norm(a[0], a[1], p[0], p[1])
        return b if b[2] > b[0] and b[3] > b[1] else None

    def hit(self, p):
        if not self.box:
            return None
        tl = self.to_wid(self.box[0], self.box[1])
        br = self.to_wid(self.box[2], self.box[3])
        x0, y0, x1, y1 = tl.x(), tl.y(), br.x(), br.y()
        t = max(3.0, min(float(self.HIT), min(x1 - x0, y1 - y0) / 3.0))
        px, py = p.x(), p.y()
        L, R = abs(px - x0) <= t, abs(px - x1) <= t
        T, B = abs(py - y0) <= t, abs(py - y1) <= t
        inx = x0 - t <= px <= x1 + t
        iny = y0 - t <= py <= y1 + t
        if L and T: return "tl"
        if R and T: return "tr"
        if L and B: return "bl"
        if R and B: return "br"
        if T and inx: return "t"
        if B and inx: return "b"
        if L and iny: return "l"
        if R and iny: return "r"
        if x0 < px < x1 and y0 < py < y1: return "move"
        return None

    def set_crop_mode(self, on):
        self.crop_mode = on
        self.box = None
        self.drag = None
        self.pending = None
        self.update_cursor(None)
        self.update()
        self.win.crop_mode_changed()

    # ---- interaction (called by event handlers and by tests)
    def press(self, p, shift=False):
        self.pending = None
        if not self.qimage:
            return
        if not self.crop_mode:
            # remember the press; crop mode starts only if the mouse is dragged
            # (a press outside the frame anchors the crop on the nearest edge and waits
            # until the drag actually enters the frame)
            self.pending = (QPointF(p), self.to_img(p), not self.on_image(p))
            return
        pt = self.to_img(p)
        h = self.hit(p)
        self.last_pos = p
        if h == "move":
            self.drag = {"mode": "move", "start": pt, "box0": list(self.box), "h": h}
        elif h:
            self.drag = {"mode": "resize", "h": h, "box0": list(self.box)}
        else:
            self.drag = {"mode": "new", "anchor": pt, "h": None, "outside": not self.on_image(p)}
            self.box = None
        self.update_cursor(p)
        self.update()

    def move(self, p, shift=False):
        self.last_pos = p
        if self.pending is not None:
            p0, anchor, outside = self.pending
            if max(abs(p.x() - p0.x()), abs(p.y() - p0.y())) < self.DRAG_START:
                return
            if outside and not self.on_image(p):
                return           # started outside the frame: wait until the drag enters it
            self.pending = None
            self.crop_mode = True
            self.box = None
            self.drag = {"mode": "new", "anchor": anchor, "h": None}
            self.win.crop_mode_changed()
        d = self.drag
        if not d:
            self.update_cursor(p)
            return
        pt = self.to_img(p)
        if d["mode"] == "new":
            if d.get("outside"):
                if not self.on_image(p):
                    self.box = None      # still outside the frame: no rectangle yet
                else:
                    d["outside"] = False
                    self.box = self.rect_from(d["anchor"], pt, shift)
            else:
                self.box = self.rect_from(d["anchor"], pt, shift)
        elif d["mode"] == "move":
            b0 = d["box0"]
            w, h = b0[2] - b0[0], b0[3] - b0[1]
            nx = max(0, min(self.iw - w, b0[0] + pt[0] - d["start"][0]))
            ny = max(0, min(self.ih - h, b0[1] + pt[1] - d["start"][1]))
            self.box = [nx, ny, nx + w, ny + h]
        else:
            b0, hd = d["box0"], d["h"]
            if len(hd) == 2:  # corner: opposite corner is the anchor
                a = (b0[2] if "l" in hd else b0[0], b0[3] if "t" in hd else b0[1])
                nb = self.rect_from(a, pt, shift)
                if nb:
                    self.box = nb
            else:
                b = list(b0)
                if hd == "l": b[0] = min(pt[0], b[2] - 1)
                if hd == "r": b[2] = max(pt[0], b[0] + 1)
                if hd == "t": b[1] = min(pt[1], b[3] - 1)
                if hd == "b": b[3] = max(pt[1], b[1] + 1)
                self.box = b
        self.update()
        self.win.update_status()

    def release(self):
        self.pending = None      # a plain click outside crop mode does nothing
        d, self.drag = self.drag, None
        if d and d["mode"] == "new" and self.box and (self.box[2] - self.box[0] < 1 or self.box[3] - self.box[1] < 1):
            self.box = None
        self.update_cursor(self.last_pos)
        self.update()
        self.win.update_status()

    def update_cursor(self, p):
        if not (self.crop_mode and self.qimage):
            self.setCursor(Qt.ArrowCursor)
            return
        if self.drag:
            h = self.drag.get("h")
        else:
            h = self.hit(p) if p is not None else None
        self.setCursor(HANDLE_CURSORS.get(h, Qt.CrossCursor))

    def mousePressEvent(self, e):
        if e.button() == Qt.MiddleButton or (e.button() == Qt.LeftButton and self.space_down):
            self.setFocus()
            if self.can_pan():
                self.pan_drag = QPointF(e.position())
                self.space_panned = True
                self.setCursor(Qt.ClosedHandCursor)
            elif e.button() == Qt.LeftButton and self.space_down:
                self.space_panned = True   # Space held: never starts a crop
            return
        if e.button() == Qt.LeftButton:
            self.setFocus()
            self.press(e.position(), bool(e.modifiers() & Qt.ShiftModifier))

    def mouseMoveEvent(self, e):
        if self.pan_drag is not None:
            d = e.position() - self.pan_drag
            self.pan_drag = QPointF(e.position())
            self.pan_by(d.x(), d.y())
            return
        self.move(e.position(), bool(e.modifiers() & Qt.ShiftModifier))

    def mouseReleaseEvent(self, e):
        if self.pan_drag is not None and e.button() in (Qt.MiddleButton, Qt.LeftButton):
            self.pan_drag = None
            self.update_cursor(e.position())
            return
        if e.button() == Qt.LeftButton:
            self.release()

    def wheelEvent(self, e):
        dy = e.angleDelta().y()
        if dy == 0:
            dy = e.pixelDelta().y()
        if dy == 0 or not self.iw:
            e.ignore()
            return
        self.zoom_by(1.15 ** (dy / 120.0), e.position())
        e.accept()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self.space_down = True
            self.space_panned = False
            if self.can_pan():
                self.setCursor(Qt.OpenHandCursor)
            return
        if e.key() == Qt.Key_Shift and self.drag and self.last_pos is not None:
            self.move(self.last_pos, True)
        else:
            super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat():
            self.space_down = False
            if self.pan_drag is None:
                self.update_cursor(None)
            if not self.space_panned:
                self.win.toggle_play()      # a Space tap (no pan drag) = play / pause
            self.space_panned = False
            return
        if e.key() == Qt.Key_Shift and self.drag and self.last_pos is not None:
            self.move(self.last_pos, False)
        else:
            super().keyReleaseEvent(e)

    # ---- painting
    def resizeEvent(self, e):
        self._cache = None
        if self.zoom is not None:
            self.clamp_pan()
        super().resizeEvent(e)
        self.win.place_nav_buttons()

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#1e1e1e"))
        if not self.qimage or self.qimage.isNull():
            p.setPen(QColor("#aaaaaa"))
            p.drawText(self.rect(), Qt.AlignCenter, self.message)
            return
        s = self.scale()
        ox, oy = self.origin()
        tw, th = max(1, round(self.iw * s)), max(1, round(self.ih * s))
        if s < 1.0:
            if self._cache is None or self._cache.size() != QSize(tw, th):
                self._cache = QPixmap.fromImage(self.qimage.scaled(tw, th, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
            p.drawPixmap(round(ox), round(oy), self._cache)
        elif s > 1.0:
            # zoomed in: draw only the visible part, pixel-sharp above 200%
            p.save()
            p.setClipRect(self.rect())
            vis = QRectF((0 - ox) / s, (0 - oy) / s, self.width() / s, self.height() / s)
            src = vis.adjusted(-1, -1, 1, 1).intersected(QRectF(0, 0, self.iw, self.ih))
            p.setRenderHint(QPainter.SmoothPixmapTransform, s < 2.0)
            target = QRectF(ox + src.left() * s, oy + src.top() * s, src.width() * s, src.height() * s)
            p.drawImage(target, self.qimage, src)
            p.restore()
        else:
            p.drawImage(round(ox), round(oy), self.qimage)
        if self.crop_mode and self.box:
            a = self.to_wid(self.box[0], self.box[1])
            b = self.to_wid(self.box[2], self.box[3])
            r = QRectF(a, b)
            img = QRectF(ox, oy, self.iw * s, self.ih * s)
            dim = QColor(0, 0, 0, 150)
            p.fillRect(QRectF(img.left(), img.top(), img.width(), r.top() - img.top()), dim)
            p.fillRect(QRectF(img.left(), r.bottom(), img.width(), img.bottom() - r.bottom()), dim)
            p.fillRect(QRectF(img.left(), r.top(), r.left() - img.left(), r.height()), dim)
            p.fillRect(QRectF(r.right(), r.top(), img.right() - r.right(), r.height()), dim)
            p.setPen(QPen(QColor("#000000"), 3))
            p.drawRect(r)
            p.setPen(QPen(QColor("#ffffff"), 1))
            p.drawRect(r)
            hs = 4.0
            cx, cy = (r.left() + r.right()) / 2, (r.top() + r.bottom()) / 2
            for x, y in ((r.left(), r.top()), (cx, r.top()), (r.right(), r.top()),
                         (r.left(), cy), (r.right(), cy),
                         (r.left(), r.bottom()), (cx, r.bottom()), (r.right(), r.bottom())):
                p.setPen(QPen(QColor("#000000"), 1))
                p.setBrush(QColor("#ffffff"))
                p.drawRect(QRectF(x - hs, y - hs, 2 * hs, 2 * hs))
            label = "%d \u00d7 %d" % (self.box[2] - self.box[0], self.box[3] - self.box[1])
            fm = p.fontMetrics()
            lw, lh = fm.horizontalAdvance(label) + 12, fm.height() + 6
            ly = r.top() - lh - 6 if r.top() - lh - 6 >= 0 else r.top() + 6
            lr = QRectF(max(0.0, r.left()), ly, lw, lh)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 190))
            p.drawRoundedRect(lr, 3, 3)
            p.setPen(QColor("#ffffff"))
            p.drawText(lr, Qt.AlignCenter, label)


class NavButton(QToolButton):
    """Semi-transparent rounded chevron button overlaid on the image edge."""
    W, H = 40, 76

    def __init__(self, direction, parent):
        super().__init__(parent)
        self.direction = direction          # -1 = previous (left), +1 = next (right)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedSize(self.W, self.H)
        self.setCursor(Qt.ArrowCursor)
        self.setToolTip("Previous video (Left)" if direction < 0 else "Next video (Right)")
        self.setAttribute(Qt.WA_Hover, True)

    # swallow mouse events even when disabled, so a press here never starts a drag-to-crop
    def mousePressEvent(self, e):
        if self.isEnabled():
            super().mousePressEvent(e)
        else:
            e.accept()

    def mouseMoveEvent(self, e):
        if self.isEnabled():
            super().mouseMoveEvent(e)
        else:
            e.accept()

    def mouseReleaseEvent(self, e):
        if self.isEnabled():
            super().mouseReleaseEvent(e)
        else:
            e.accept()

    def mouseDoubleClickEvent(self, e):
        if self.isEnabled():
            super().mouseDoubleClickEvent(e)
        else:
            e.accept()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        enabled = self.isEnabled()
        hover = enabled and self.underMouse() and not self.isDown()
        alpha = (200 if self.isDown() else 170 if hover else 125) if enabled else 55
        path = QPainterPath()
        path.addRoundedRect(r, 10, 10)
        p.fillPath(path, QColor(20, 20, 20, alpha))
        # light outline keeps the button visible on dark images
        p.setPen(QPen(QColor(255, 255, 255, 110 if enabled else 35), 1.2))
        p.drawPath(path)
        cx, cy = r.center().x(), r.center().y()
        dx, dy = 7.0, 13.0
        chev = QPainterPath()
        if self.direction < 0:
            chev.moveTo(cx + dx / 2, cy - dy)
            chev.lineTo(cx - dx / 2, cy)
            chev.lineTo(cx + dx / 2, cy + dy)
        else:
            chev.moveTo(cx - dx / 2, cy - dy)
            chev.lineTo(cx + dx / 2, cy)
            chev.lineTo(cx - dx / 2, cy + dy)
        pen = QPen(QColor(255, 255, 255, 235 if enabled else 70), 3.2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(chev)





# ------------------------------------------------------------ transport bar
def fmt_time(t):
    t = max(0.0, float(t))
    m = int(t // 60)
    s = t - 60 * m
    if m >= 60:
        h = m // 60
        m = m % 60
        return "%d:%02d:%05.2f" % (h, m, s)
    return "%02d:%05.2f" % (m, s)


class TimelineSlider(QWidget):
    """Custom timeline scrubber with a large grab handle, click-to-seek, and In/Out trim highlight."""
    sliderMoved = Signal(int)
    valueChanged = Signal(int)

    HANDLE_W = 16
    HANDLE_H = 26
    TRACK_H = 8
    MARGIN = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self._min = 0
        self._max = 0
        self._val = 0
        self._dragging = False
        self._hover = False
        self._trim = None        # None when no In/Out set; otherwise (in_frame, out_frame)
        self.setFixedHeight(32)
        self.setMinimumWidth(140)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_Hover, True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setToolTip("Timeline (click or drag to seek)")

    def minimum(self):
        return self._min

    def maximum(self):
        return self._max

    def value(self):
        return self._val

    def isSliderDown(self):
        return self._dragging

    def setMinimum(self, v):
        self._min = int(v)
        self._val = max(self._min, min(self._max, self._val))
        self.update()

    def setMaximum(self, v):
        self._max = max(self._min, int(v))
        self._val = max(self._min, min(self._max, self._val))
        self.update()

    def setValue(self, v):
        v = max(self._min, min(self._max, int(v)))
        if v != self._val:
            self._val = v
            self.update()
            self.valueChanged.emit(v)
        else:
            self.update()

    def set_trim_range(self, in_f, out_f):
        new = None if (in_f is None or out_f is None) else (int(in_f), int(out_f))
        if new != self._trim:
            self._trim = new
            self.update()

    def trim_range(self):
        return self._trim

    def track_rect(self):
        m = self.MARGIN
        w = max(1.0, self.width() - 2.0 * m)
        y = (self.height() - self.TRACK_H) / 2.0
        return QRectF(m, y, w, self.TRACK_H)

    def x_for_value(self, v):
        tr = self.track_rect()
        if self._max <= self._min:
            return tr.left()
        frac = (v - self._min) / float(self._max - self._min)
        frac = max(0.0, min(1.0, frac))
        return tr.left() + frac * tr.width()

    def value_for_x(self, x):
        tr = self.track_rect()
        if self._max <= self._min or tr.width() <= 0:
            return self._min
        frac = max(0.0, min(1.0, (x - tr.left()) / tr.width()))
        return int(round(self._min + frac * (self._max - self._min)))

    def handle_rect(self):
        cx = self.x_for_value(self._val)
        y = (self.height() - self.HANDLE_H) / 2.0
        return QRectF(cx - self.HANDLE_W / 2.0, y, self.HANDLE_W, self.HANDLE_H)

    def _seek_to_x(self, x):
        v = self.value_for_x(x)
        changed = v != self._val
        self._val = v
        self.update()
        self.sliderMoved.emit(v)
        if changed:
            self.valueChanged.emit(v)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.isEnabled():
            self._dragging = True
            self.setCursor(Qt.ClosedHandCursor)
            self._seek_to_x(e.position().x())
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._dragging and self.isEnabled():
            self._seek_to_x(e.position().x())
            e.accept()
            return
        if self.isEnabled():
            hr = self.handle_rect().adjusted(-6, -4, 6, 4)
            self._hover = hr.contains(e.position())
            self.setCursor(Qt.OpenHandCursor if self._hover else Qt.PointingHandCursor)
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._dragging:
            self._dragging = False
            hr = self.handle_rect().adjusted(-6, -4, 6, 4)
            self._hover = hr.contains(e.position())
            self.setCursor(Qt.OpenHandCursor if self._hover else Qt.PointingHandCursor)
            self.update()
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        if not self._dragging:
            self.setCursor(Qt.ArrowCursor)
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        enabled = self.isEnabled()
        tr = self.track_rect()
        rad = tr.height() / 2.0

        # base track groove
        p.setPen(QPen(QColor("#4a4a4a" if enabled else "#363636"), 1.0))
        p.setBrush(QColor("#171717" if enabled else "#222222"))
        p.drawRoundedRect(tr, rad, rad)

        if enabled and self._max > self._min:
            if self._trim is not None:
                in_f, out_f = self._trim
                x0 = self.x_for_value(in_f)
                x1 = self.x_for_value(out_f)
                band = QRectF(x0, tr.top(), max(2.0, x1 - x0), tr.height())
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#f5a623"))
                p.drawRoundedRect(band, rad, rad)
                # crisp In/Out endpoint markers extending above & below the groove
                m_top = tr.top() - 5.0
                m_bot = tr.bottom() + 5.0
                p.setPen(QPen(QColor("#ffd27a"), 2.5))
                p.drawLine(QPointF(x0, m_top), QPointF(x0, m_bot))
                p.drawLine(QPointF(x1, m_top), QPointF(x1, m_bot))
                # small inward ticks forming [ and ] caps
                p.drawLine(QPointF(x0, m_top), QPointF(x0 + 4.0, m_top))
                p.drawLine(QPointF(x0, m_bot), QPointF(x0 + 4.0, m_bot))
                p.drawLine(QPointF(x1, m_top), QPointF(x1 - 4.0, m_top))
                p.drawLine(QPointF(x1, m_bot), QPointF(x1 - 4.0, m_bot))
            else:
                # no trim active: subtle played fill up to current handle, no trim highlight
                hx = self.x_for_value(self._val)
                if hx > tr.left() + 1.0:
                    fill = QRectF(tr.left(), tr.top(), hx - tr.left(), tr.height())
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor("#3584e4"))
                    p.drawRoundedRect(fill, rad, rad)

        # large, easy-to-grab thumb handle
        hr = self.handle_rect()
        if not enabled:
            fill_col = QColor("#555555")
            border_col = QColor("#333333")
        elif self._dragging:
            fill_col = QColor("#ffffff")
            border_col = QColor("#3584e4")
        elif self._hover:
            fill_col = QColor("#f2f2f2")
            border_col = QColor("#5aa2f8")
        else:
            fill_col = QColor("#dcdcdc")
            border_col = QColor("#1a1a1a")
        p.setPen(QPen(border_col, 1.6))
        p.setBrush(fill_col)
        p.drawRoundedRect(hr, 5.0, 5.0)

        # grip lines inside handle
        if enabled:
            cx = hr.center().x()
            gy0, gy1 = hr.top() + 6.0, hr.bottom() - 6.0
            p.setPen(QPen(QColor("#666666"), 1.2))
            p.drawLine(QPointF(cx - 2.2, gy0), QPointF(cx - 2.2, gy1))
            p.drawLine(QPointF(cx + 2.2, gy0), QPointF(cx + 2.2, gy1))


class TransportBar(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(6)
        self.btn_back = QToolButton()
        self.btn_back.setText("\u25c0| -1f")
        self.btn_back.setToolTip("1 frame back (,)")
        self.btn_play = QToolButton()
        self.btn_play.setText("\u25b6 Play")
        self.btn_play.setToolTip("Play / Pause (P, K or Space)")
        self.btn_play.setMinimumWidth(84)
        self.btn_fwd = QToolButton()
        self.btn_fwd.setText("+1f |\u25b6")
        self.btn_fwd.setToolTip("1 frame forward (.)")
        self.btn_in = QToolButton()
        self.btn_in.setText("[")
        self.btn_in.setToolTip("Mark In ([)")
        self.btn_in.setMinimumWidth(28)
        self.btn_out = QToolButton()
        self.btn_out.setText("]")
        self.btn_out.setToolTip("Mark Out (])")
        self.btn_out.setMinimumWidth(28)
        self.btn_clear_trim = QToolButton()
        self.btn_clear_trim.setText("\u2715")
        self.btn_clear_trim.setToolTip("Clear In/Out trim (X)")
        self.btn_clear_trim.setMinimumWidth(26)
        self.slider = TimelineSlider()
        self.label = QLabel("00:00.00 / 00:00.00 \u00b7 frame 0 / 0")
        self.label.setMinimumWidth(250)
        for b in (self.btn_back, self.btn_play, self.btn_fwd, self.btn_in, self.btn_out, self.btn_clear_trim, self.slider):
            b.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(self.btn_back)
        lay.addWidget(self.btn_play)
        lay.addWidget(self.btn_fwd)
        lay.addWidget(self.btn_in)
        lay.addWidget(self.btn_out)
        lay.addWidget(self.btn_clear_trim)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.label)
        self.btn_back.clicked.connect(lambda: win.step(-1))
        self.btn_fwd.clicked.connect(lambda: win.step(1))
        self.btn_play.clicked.connect(win.toggle_play)
        self.btn_in.clicked.connect(win.mark_in)
        self.btn_out.clicked.connect(win.mark_out)
        self.btn_clear_trim.clicked.connect(win.clear_trim)
        self.slider.sliderMoved.connect(win.seek_frame)
        self.slider.valueChanged.connect(self._value_changed)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setRange(0, 100)
        self.progress.hide()
        lay.addWidget(self.progress)

    def _value_changed(self, v):
        # programmatic setValue or clicks on the slider
        if not self.slider.isSliderDown() and v != self.win.frame_index and self.win.source is not None:
            self.win.seek_frame(v)

    def set_playing(self, playing):
        self.btn_play.setText("\u23f8 Pause" if playing else "\u25b6 Play")


class ExportWorker(QThread):
    progress = Signal(float)
    done = Signal(bool, str)

    def __init__(self, job):
        super().__init__()
        self.job = job

    def run(self):
        try:
            label = self.job.run(lambda p: self.progress.emit(p))
            self.done.emit(True, label)
        except Exception as e:
            self.done.emit(False, str(e))


# ------------------------------------------------------------ main window
class Viewer(QMainWindow):
    def __init__(self, path=None):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.files = []
        self.index = -1
        self.source = None
        self.ops = []
        self.trim_in = None
        self.trim_out = None
        self.frame_index = 0
        self.playing = False
        self.export_worker = None
        self.canvas = Canvas(self)
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(self.canvas, 1)
        self.transport = TransportBar(self)
        v.addWidget(self.transport)
        self.setCentralWidget(central)
        self.status_label = QLabel()
        self.status_label.setContentsMargins(6, 0, 6, 0)
        sb = QStatusBar()
        sb.setSizeGripEnabled(False)
        sb.addWidget(self.status_label, 1)
        self.setStatusBar(sb)
        self._build_actions()
        self.btn_prev = NavButton(-1, self.canvas)
        self.btn_next = NavButton(1, self.canvas)
        self.btn_prev.clicked.connect(lambda: self.navigate(-1))
        self.btn_next.clicked.connect(lambda: self.navigate(1))
        self.place_nav_buttons()
        self.play_timer = QTimer(self)
        self.play_timer.setTimerType(Qt.PreciseTimer)
        self.play_timer.timeout.connect(self._play_tick)
        self.resize(1200, 860)
        if path:
            self.open_path(path)
        else:
            self.refresh()

    # ---- UI construction
    def _act(self, text, keys, slot, icons=(), tip=None, checkable=False):
        a = QAction(text, self)
        for n in icons:
            ic = QIcon.fromTheme(n)
            if not ic.isNull():
                a.setIcon(ic)
                break
        if keys:
            a.setShortcuts([QKeySequence(k) if isinstance(k, str) else QKeySequence(k) for k in keys])
        a.setShortcutContext(Qt.WindowShortcut)
        a.setCheckable(checkable)
        a.triggered.connect(slot)
        hint = ", ".join(QKeySequence(k).toString() for k in keys[:2]) if keys else ""
        a.setToolTip("%s%s" % (tip or text, " (%s)" % hint if hint else ""))
        return a

    def _build_actions(self):
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setIconSize(QSize(20, 20))
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(tb)
        self.act_prev = self._act("Prev", [Qt.Key_Left, Qt.Key_PageUp], lambda: self.navigate(-1), ["go-previous"], "Previous video")
        self.act_next = self._act("Next", [Qt.Key_Right, Qt.Key_PageDown], lambda: self.navigate(1), ["go-next"], "Next video")
        self.act_crop = self._act("Crop", [Qt.Key_C], self.toggle_crop, ["transform-crop", "edit-cut"], "Crop mode", True)
        self.act_ccw = self._act("Rotate \u21ba", [Qt.Key_L, Qt.SHIFT | Qt.Key_R], lambda: self.transform("ccw"),
                                 ["object-rotate-left"], "Rotate counter-clockwise")
        self.act_cw = self._act("Rotate \u21bb", [Qt.Key_R], lambda: self.transform("cw"),
                                ["object-rotate-right"], "Rotate clockwise")
        self.act_flip = self._act("Flip", [Qt.Key_H], lambda: self.transform("flip"),
                                  ["object-flip-horizontal"], "Flip horizontal")
        self.act_save = self._act("Save", [QKeySequence.Save], self.do_save, ["document-save"], "Save (overwrite the video)")
        self.act_saveas = self._act("Save As\u2026", [QKeySequence.SaveAs], self.do_save_as, ["document-save-as"], "Save As")
        self.act_delete = self._act("Delete", [Qt.Key_Delete], self.delete_current, ["user-trash", "edit-delete"], "Move to Trash")
        for a in (self.act_prev, self.act_next, None, self.act_crop, self.act_ccw, self.act_cw, self.act_flip,
                  None, self.act_save, self.act_saveas, None, self.act_delete):
            if a is None:
                tb.addSeparator()
            else:
                tb.addAction(a)
        for w in tb.findChildren(QWidget):
            w.setFocusPolicy(Qt.NoFocus)
        self.act_apply = self._act("Apply crop", [Qt.Key_Return, Qt.Key_Enter], self.apply_crop)
        self.act_cancel = self._act("Cancel crop", [Qt.Key_Escape], self.cancel_crop)
        self.act_open = self._act("Open", [QKeySequence.Open], self.open_dialog)
        self.act_quit = self._act("Close", [QKeySequence.Quit, QKeySequence.Close], self.close)
        self.act_fit = self._act("Fit", [Qt.Key_0, Qt.Key_F], self.canvas.reset_zoom)
        self.act_zin = self._act("Zoom in", [Qt.Key_Plus, Qt.Key_Equal, Qt.CTRL | Qt.Key_Plus], lambda: self.canvas.zoom_by(1.15))
        self.act_zout = self._act("Zoom out", [Qt.Key_Minus, Qt.CTRL | Qt.Key_Minus], lambda: self.canvas.zoom_by(1 / 1.15))
        self.act_back = self._act("1 frame back", [Qt.Key_Comma], lambda: self.step(-1))
        self.act_fwd = self._act("1 frame forward", [Qt.Key_Period], lambda: self.step(1))
        self.act_play = self._act("Play/Pause", [Qt.Key_P, Qt.Key_K], self.toggle_play)
        self.act_mark_in = self._act("Mark In", [Qt.Key_BracketLeft], self.mark_in)
        self.act_mark_out = self._act("Mark Out", [Qt.Key_BracketRight], self.mark_out)
        self.act_clear_trim = self._act("Clear Trim", [Qt.Key_X, Qt.SHIFT | Qt.Key_BracketLeft, Qt.SHIFT | Qt.Key_BracketRight], self.clear_trim)
        self.act_home = self._act("First", [Qt.Key_Home], lambda: self.goto(0))
        self.act_end = self._act("Last", [Qt.Key_End], lambda: self.goto(len(self.files) - 1))
        for a in (self.act_fit, self.act_zin, self.act_zout, self.act_apply, self.act_cancel, self.act_open,
                  self.act_quit, self.act_home, self.act_end, self.act_back, self.act_fwd, self.act_play,
                  self.act_mark_in, self.act_mark_out, self.act_clear_trim):
            self.addAction(a)
        self.act_apply.setEnabled(False)
        self.act_cancel.setEnabled(False)

    # ---- overridable dialogs (replaced in tests)
    def ask_unsaved(self):
        name = os.path.basename(self.files[self.index]) if 0 <= self.index < len(self.files) else "This video"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("Unsaved changes")
        box.setText('"%s" has unsaved changes.' % name)
        box.setInformativeText("Save re-encodes and overwrites the original video.")
        b_save = box.addButton("Save", QMessageBox.AcceptRole)
        b_as = box.addButton("Save As\u2026", QMessageBox.ActionRole)
        b_dis = box.addButton("Discard", QMessageBox.DestructiveRole)
        b_can = box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(b_save)
        box.setEscapeButton(b_can)
        box.exec()
        c = box.clickedButton()
        return {b_save: "save", b_as: "saveas", b_dis: "discard"}.get(c, "cancel")

    def confirm_delete(self, path):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Delete video")
        box.setText('Delete "%s"?' % os.path.basename(path))
        box.setInformativeText("The file will be moved to the Trash.")
        yes = box.addButton("Delete", QMessageBox.DestructiveRole)
        no = box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        box.setEscapeButton(no)
        box.exec()
        return box.clickedButton() is yes

    def _video_filter(self):
        return "Videos (%s)" % " ".join("*" + e for e in VIDEO_EXTS)

    def pick_save_path(self, default):
        path, _ = QFileDialog.getSaveFileName(self, "Save As", default, self._video_filter())
        return path or None

    def pick_open_path(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open video", self.current_dir(), self._video_filter())
        return path or None

    def show_error(self, text):
        QMessageBox.warning(self, APP_NAME, text)

    # ---- state
    def has_trim(self):
        return self.trim_in is not None or self.trim_out is not None

    def effective_trim(self):
        if self.source is None or self.source.n <= 0:
            return 0, 0
        in_f = 0 if self.trim_in is None else max(0, min(self.source.n - 1, self.trim_in))
        out_f = (self.source.n - 1) if self.trim_out is None else max(0, min(self.source.n - 1, self.trim_out))
        if in_f > out_f:
            out_f = self.source.n - 1
        return in_f, out_f

    def is_trimmed(self):
        if self.source is None or not self.has_trim():
            return False
        in_f, out_f = self.effective_trim()
        return in_f > 0 or out_f < self.source.n - 1

    @property
    def dirty(self):
        return bool(self.ops) or self.is_trimmed()

    def has_unsaved(self):
        return self.dirty or (self.canvas.crop_mode and self.canvas.box is not None)

    def current_path(self):
        return self.files[self.index] if 0 <= self.index < len(self.files) else None

    def current_dir(self):
        p = self.current_path()
        return os.path.dirname(p) if p else os.path.expanduser("~")

    def refresh(self):
        self.update_status()

    def place_nav_buttons(self):
        c = self.canvas
        m = 10
        y = max(0, (c.height() - NavButton.H) // 2)
        self.btn_prev.move(m, y)
        self.btn_next.move(max(m, c.width() - NavButton.W - m), y)
        self.btn_prev.raise_()
        self.btn_next.raise_()

    def display_size(self):
        if self.source is None:
            return 0, 0
        return ops_size(self.source.width, self.source.height, self.ops)

    def current_rgb(self):
        if self.source is None:
            return None
        return apply_ops(self.source.frame(self.frame_index), self.ops)

    def show_frame(self, keep_box=True):
        arr = self.current_rgb()
        if arr is None:
            return
        self.canvas.update_frame(rgb_to_qimage(arr)) if keep_box else self.canvas.set_image(rgb_to_qimage(arr))

    def update_transport(self):
        t = self.transport
        src = self.source
        if src is None:
            t.slider.blockSignals(True)
            t.slider.setMaximum(0)
            t.slider.setValue(0)
            t.slider.set_trim_range(None, None)
            t.slider.blockSignals(False)
            t.label.setText("00:00.00 / 00:00.00 \u00b7 frame 0 / 0")
            for b in (t.btn_back, t.btn_fwd, t.btn_play, t.btn_in, t.btn_out, t.btn_clear_trim, t.slider):
                b.setEnabled(False)
            return
        idle = self.export_worker is None
        for b in (t.btn_back, t.btn_fwd, t.btn_play, t.btn_in, t.btn_out, t.slider):
            b.setEnabled(idle)
        t.btn_clear_trim.setEnabled(idle and self.is_trimmed())
        t.slider.blockSignals(True)
        t.slider.setMaximum(max(0, src.n - 1))
        t.slider.setValue(self.frame_index)
        if self.is_trimmed():
            t.slider.set_trim_range(*self.effective_trim())
        else:
            t.slider.set_trim_range(None, None)
        t.slider.blockSignals(False)
        t.label.setText("%s / %s \u00b7 frame %d / %d" % (fmt_time(src.times[self.frame_index]), fmt_time(src.duration),
                                                      self.frame_index + 1, src.n))
        t.btn_back.setEnabled(idle and self.frame_index > 0)
        t.btn_fwd.setEnabled(idle and self.frame_index < src.n - 1)
        t.set_playing(self.playing)

    def update_status(self):
        p = self.current_path()
        if not p:
            self.status_label.setText("No videos")
            self.setWindowTitle(APP_NAME)
        else:
            parts = [os.path.basename(p), "%d/%d" % (self.index + 1, len(self.files))]
            if self.source is not None:
                w, h = self.display_size()
                parts.append("%d \u00d7 %d" % (w, h))
                parts.append("%.3g fps" % self.source.fps)
            text = "   \u2502   ".join(parts)
            c = self.canvas
            if c.crop_mode:
                if c.box:
                    sb = snap_even_box(c.box, c.iw, c.ih)
                    if sb:
                        text += "   \u2502   crop %d \u00d7 %d at (%d, %d)" % (sb[2] - sb[0], sb[3] - sb[1], sb[0], sb[1])
                else:
                    text += "   \u2502   crop: drag a box (Shift = square, Enter = apply, Esc = cancel)"
            if self.is_trimmed():
                in_f, out_f = self.effective_trim()
                text += "   \u2502   trim %d\u2013%d (%df)" % (in_f + 1, out_f + 1, out_f - in_f + 1)
            if self.source is not None and c.zoom is not None:
                text += "   \u2502   zoom %d%%" % c.zoom_percent()
            if self.dirty:
                text += '   \u2502   <span style="color:#ffb454">\u25cf modified</span>'
            if self.export_worker is not None:
                text += "   \u2502   saving\u2026"
            self.status_label.setText(text)
            self.setWindowTitle("%s%s \u2014 %d/%d \u2014 %s" % ("\u25cf " if self.dirty else "", os.path.basename(p),
                                                              self.index + 1, len(self.files), APP_NAME))
        busy = self.export_worker is not None
        self.act_save.setEnabled(self.dirty and not busy)
        self.act_prev.setEnabled(self.index > 0 and not busy)
        self.act_next.setEnabled(0 <= self.index < len(self.files) - 1 and not busy)
        cropping = self.canvas.crop_mode
        self.btn_prev.setEnabled(self.index > 0 and not cropping and not busy)
        self.btn_next.setEnabled(0 <= self.index < len(self.files) - 1 and not cropping and not busy)
        has = self.source is not None and not busy
        for a in (self.act_crop, self.act_ccw, self.act_cw, self.act_flip, self.act_saveas):
            a.setEnabled(has)
        self.act_delete.setEnabled(self.current_path() is not None and not busy)
        self.act_apply.setEnabled(self.canvas.crop_mode and self.canvas.box is not None)
        self.update_transport()

    def crop_mode_changed(self):
        self.act_crop.blockSignals(True)
        self.act_crop.setChecked(self.canvas.crop_mode)
        self.act_crop.blockSignals(False)
        self.act_cancel.setEnabled(self.canvas.crop_mode)
        self.update_status()

    def close_source(self):
        self.pause()
        if self.source is not None:
            self.source.close()
        self.source = None

    def load_current(self, keep_frame=False):
        p = self.current_path()
        prev_frame = self.frame_index if keep_frame else 0
        self.close_source()
        self.ops = []
        self.trim_in = None
        self.trim_out = None
        self.frame_index = 0
        if p is None:
            self.canvas.set_image(None, "No videos in this folder")
        else:
            try:
                self.source = VideoSource(p)
                self.frame_index = max(0, min(self.source.n - 1, prev_frame))
                self.canvas.set_image(rgb_to_qimage(self.current_rgb()))
            except Exception as e:
                self.source = None
                self.canvas.set_image(None, "Can't open %s\n%s" % (os.path.basename(p), e))
        self.canvas.zoom = None
        self.canvas.pan = [0.0, 0.0]
        self.canvas.set_crop_mode(self.canvas.crop_mode and self.source is not None)
        self.update_status()

    def resort_files(self, keep="current"):
        p = self.current_path() if keep == "current" else keep
        folder = os.path.dirname(p) if p else (os.path.dirname(self.files[0]) if self.files else None)
        if not folder:
            return
        try:
            mode, rev, _src = folder_sort(folder)
            self.files = sort_files(self.files, mode, rev)
        except Exception:
            return
        if p in self.files:
            self.index = self.files.index(p)
        self.update_status()

    def open_path(self, path):
        if path.startswith("file://"):
            path = QUrl(path).toLocalFile()
        path = os.path.abspath(os.path.expanduser(path))
        if os.path.isdir(path):
            try:
                self.files = list_videos(path)
            except OSError:
                self.files = []
            self.index = 0 if self.files else -1
            self.load_current()
            return
        try:
            self.files = list_videos(os.path.dirname(path))
        except OSError:
            self.files = []
        if path not in self.files and os.path.isfile(path):
            self.files.append(path)
            mode, rev, _src = folder_sort(os.path.dirname(path))
            self.files = sort_files(self.files, mode, rev)
        self.index = self.files.index(path) if path in self.files else -1
        self.load_current()

    def open_dialog(self):
        if not self.resolve_unsaved(closing=False):
            return
        p = self.pick_open_path()
        if p:
            self.open_path(p)

    # ---- navigation
    def navigate(self, delta):
        self.goto(self.index + delta)

    def goto(self, new):
        if self.export_worker is not None:
            return
        if not self.files or new == self.index or not (0 <= new < len(self.files)):
            return
        if not self.resolve_unsaved(closing=False):
            return
        self.index = new
        self.load_current()

    def resolve_unsaved(self, closing):
        if not self.has_unsaved():
            return True
        choice = self.ask_unsaved()
        if choice == "discard":
            self.ops = []
            self.trim_in = None
            self.trim_out = None
            self.canvas.set_crop_mode(False)
            return True
        if choice == "save":
            ok = self.do_save()
        elif choice == "saveas":
            ok = self.do_save_as()
        else:
            return False
        # saving runs in the background; stay on this video (and don't close) until it finishes
        return False if ok else False

    def closeEvent(self, e):
        if self.export_worker is not None:
            e.ignore()
            return
        if self.resolve_unsaved(closing=True):
            self.pause()
            e.accept()
        else:
            e.ignore()

    # ---- transport
    def seek_frame(self, i):
        if self.source is None:
            return
        i = max(0, min(self.source.n - 1, int(i)))
        if self.playing:
            self._play_anchor(i)
        self.frame_index = i
        try:
            self.show_frame()
        except Exception as e:
            self.show_error("Could not decode frame %d:\n%s" % (i + 1, e))
        self.update_transport()

    def step(self, delta):
        if self.source is None:
            return
        self.pause()
        self.seek_frame(self.frame_index + delta)

    def toggle_play(self):
        if self.source is None or self.export_worker is not None:
            return
        if self.playing:
            self.pause()
        else:
            self.play()

    def play(self):
        if self.source is None or self.source.n < 2:
            return
        if self.frame_index >= self.source.n - 1:
            self.frame_index = 0
            self.show_frame()
        self.playing = True
        self._play_anchor(self.frame_index)
        self.play_timer.start(5)
        self.update_transport()

    def _play_anchor(self, i):
        import time
        self._play_t0 = time.monotonic()
        self._play_f0 = i

    def pause(self):
        if self.playing:
            self.playing = False
            self.play_timer.stop()
            self.update_transport()

    def _play_tick(self):
        import time
        src = self.source
        if not self.playing or src is None:
            return
        elapsed = time.monotonic() - self._play_t0
        target_t = src.times[self._play_f0] + elapsed
        # latest frame whose timestamp <= target
        i = self.frame_index
        while i + 1 < src.n and src.times[i + 1] <= target_t + 1e-6:
            i += 1
        if i != self.frame_index:
            self.frame_index = i
            try:
                self.show_frame()
            except Exception:
                self.pause()
                return
            self.update_transport()
        if self.frame_index >= src.n - 1 and target_t >= src.duration:
            self.pause()

    def mark_in(self):
        if self.source is None or self.export_worker is not None:
            return
        f = self.frame_index
        last = self.source.n - 1
        if self.trim_out is not None and f > self.trim_out:
            self.trim_out = None
        if f == 0 and (self.trim_out is None or self.trim_out == last):
            self.trim_in = None
            self.trim_out = None
        else:
            self.trim_in = f
        self.update_status()

    def mark_out(self):
        if self.source is None or self.export_worker is not None:
            return
        f = self.frame_index
        last = self.source.n - 1
        if self.trim_in is not None and f < self.trim_in:
            self.trim_in = None
        if f == last and (self.trim_in is None or self.trim_in == 0):
            self.trim_in = None
            self.trim_out = None
        else:
            self.trim_out = f
        self.update_status()

    def clear_trim(self):
        if self.source is None or self.export_worker is not None:
            return
        if self.has_trim():
            self.trim_in = None
            self.trim_out = None
            self.update_status()

    # ---- editing
    def toggle_crop(self):
        if self.source is None:
            self.act_crop.setChecked(False)
            return
        self.canvas.set_crop_mode(not self.canvas.crop_mode)

    def cancel_crop(self):
        if self.canvas.crop_mode:
            self.canvas.set_crop_mode(False)

    def apply_crop(self):
        c = self.canvas
        if not (c.crop_mode and c.box and self.source is not None):
            return
        sb = snap_even_box(c.box, c.iw, c.ih)
        c.set_crop_mode(False)
        if sb is None:
            return
        w, h = self.display_size()
        if sb == [0, 0, w, h]:
            self.show_frame()
            self.update_status()
            return
        self.ops.append(("crop",) + tuple(sb))
        self.canvas.reset_zoom()
        self.show_frame(keep_box=False)
        self.update_status()

    def transform(self, kind):
        if self.source is None:
            return
        self.ops.append((kind,))
        self.canvas.set_crop_mode(False)
        self.canvas.reset_zoom()
        self.show_frame(keep_box=False)
        self.update_status()

    # ---- saving
    def _ops_for_save(self):
        ops = list(self.ops)
        c = self.canvas
        if c.crop_mode and c.box:
            sb = snap_even_box(c.box, c.iw, c.ih)
            if sb:
                ops.append(("crop",) + tuple(sb))
        return ops

    def do_save(self):
        p = self.current_path()
        if p is None or self.source is None or not self.has_unsaved() or self.export_worker is not None:
            return False
        return self._start_export(p, overwrite=True)

    def do_save_as(self):
        p = self.current_path()
        if p is None or self.source is None or self.export_worker is not None:
            return False
        target = self.pick_save_path(p)
        if not target:
            return False
        if not os.path.splitext(target)[1]:
            target += os.path.splitext(p)[1] or ".mp4"
        target = os.path.abspath(target)
        if os.path.realpath(target) == os.path.realpath(p):
            return self.do_save() if self.has_unsaved() else False
        return self._start_export(target, overwrite=False)

    def _start_export(self, target, overwrite):
        src = self.current_path()
        ops = self._ops_for_save()
        ext = os.path.splitext(target)[1] or os.path.splitext(src)[1]
        d = tmp_dir()
        fd, tmp_out = tempfile.mkstemp(prefix="cropvideo-", suffix=ext, dir=d)
        os.close(fd)
        os.unlink(tmp_out)
        trim = self.effective_trim() if self.is_trimmed() else None
        audio_trim = None
        if trim is not None:
            in_f, out_f = trim
            t0 = self.source.times[in_f]
            t1 = self.source.times[out_f + 1] if out_f + 1 < self.source.n else self.source.duration
            audio_trim = (t0, t1)
            expect_frames = out_f - in_f + 1
            expect_dur = max(0.0, t1 - t0)
            info = {"frames": expect_frames, "audio": self.source.audio_streams,
                    "trimmed": True, "expect_duration": expect_dur, "fps": self.source.fps}
            job_dur = expect_dur
        else:
            info = {"frames": self.source.n, "audio": self.source.audio_streams,
                    "audio_md5": audio_md5(src) if self.source.audio_streams else None,
                    "trimmed": False}
            job_dur = self.source.duration
        ew, eh = ops_size(self.source.width, self.source.height, ops)
        job = ExportJob(src, tmp_out, self.source.rotation, ops, self.source.ten_bit, job_dur,
                        self.source.codec, trim=trim, audio_trim=audio_trim,
                        has_audio=self.source.audio_streams > 0)
        self._export_ctx = {"target": target, "overwrite": overwrite, "tmp": tmp_out, "info": info,
                            "size": (ew, eh), "src": src, "frame": self.frame_index, "trimmed": trim is not None}
        self.pause()
        worker = ExportWorker(job)
        worker.progress.connect(self._export_progress)
        worker.done.connect(self._export_done)
        self.export_worker = worker
        self.transport.progress.setValue(0)
        self.transport.progress.show()
        self.update_status()
        if os.environ.get("CROPVIDEO_SYNC_EXPORT"):
            ok, msg = True, ""
            try:
                msg = job.run()
            except Exception as e:
                ok, msg = False, str(e)
            self._export_done(ok, msg)
        else:
            worker.start()
        return True

    def _export_progress(self, p):
        self.transport.progress.setValue(int(p * 100))

    def _export_done(self, ok, msg):
        ctx = self._export_ctx
        worker = self.export_worker
        self.export_worker = None
        self.transport.progress.hide()
        if worker is not None and worker.isRunning():
            worker.wait(5000)
        err = None
        if not ok:
            err = msg
        else:
            good, why = verify_output(ctx["info"], ctx["tmp"], *ctx["size"])
            if not good:
                err = "The saved video did not verify, nothing was replaced:\n" + why
        staged = None
        if err is None:
            target = ctx["target"]
            folder = os.path.dirname(target)
            try:
                staged = os.path.join(folder, ".tmp_" + os.path.basename(target))
                n = 1
                while os.path.lexists(staged):
                    n += 1
                    staged = os.path.join(folder, ".tmp_%d_" % n + os.path.basename(target))
                shutil.copyfile(ctx["tmp"], staged)
                if os.path.exists(target):
                    shutil.copymode(target, staged)
                else:
                    os.chmod(staged, 0o644)
                good, why = verify_output(ctx["info"], staged, *ctx["size"])
                if not good:
                    raise IOError("The copied video did not verify: " + why)
                os.replace(staged, target)
                staged = None
            except Exception as e:
                err = "Could not write %s:\n%s" % (os.path.basename(target), e)
            finally:
                if staged and os.path.exists(staged):
                    os.unlink(staged)
        if os.path.exists(ctx["tmp"]):
            try:
                os.unlink(ctx["tmp"])
            except OSError:
                pass
        if err is not None:
            self.update_status()
            self.show_error(err)
            self.last_save_ok = False
            return
        self.last_save_ok = True
        self.ops = []
        self.trim_in = None
        self.trim_out = None
        self.canvas.set_crop_mode(False)
        if ctx["overwrite"]:
            self.load_current(keep_frame=not ctx["trimmed"])
            self.resort_files()
        else:
            self.open_path(ctx["target"])
        self.update_status()

    def wait_for_export(self):
        """Test helper: process events until a background export finishes."""
        while self.export_worker is not None:
            QApplication.processEvents()

    # ---- delete
    def delete_current(self):
        p = self.current_path()
        if p is None or self.export_worker is not None:
            return
        if not self.confirm_delete(p):
            return
        self.close_source()
        ok, err = trash_file(p)
        if not ok:
            self.load_current()
            self.show_error("Could not move %s to the Trash:\n%s" % (os.path.basename(p), err))
            return
        after = self.files[self.index + 1] if self.index + 1 < len(self.files) else None
        before = self.files[self.index - 1] if self.index > 0 else None
        del self.files[self.index]
        self.resort_files(keep=None)
        if after in self.files:
            self.index = self.files.index(after)
        elif before in self.files:
            self.index = self.files.index(before)
        elif self.files:
            self.index = 0
        else:
            self.index = -1
        self.load_current()


def main():
    app = QApplication(sys.argv)
    QGuiApplication.setDesktopFileName("cropvideo")
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    try:
        theme = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"],
                               capture_output=True, text=True, timeout=3).stdout.strip().strip("'")
        if theme:
            QIcon.setThemeName(theme)
    except Exception:
        pass
    pal = QPalette()
    for role, col in ((QPalette.Window, "#2b2b2b"), (QPalette.WindowText, "#e6e6e6"), (QPalette.Base, "#1e1e1e"),
                      (QPalette.AlternateBase, "#2b2b2b"), (QPalette.Text, "#e6e6e6"), (QPalette.Button, "#383838"),
                      (QPalette.ButtonText, "#e6e6e6"), (QPalette.ToolTipBase, "#383838"),
                      (QPalette.ToolTipText, "#e6e6e6"), (QPalette.Highlight, "#3584e4"),
                      (QPalette.HighlightedText, "#ffffff")):
        pal.setColor(role, QColor(col))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, QColor("#777777"))
    pal.setColor(QPalette.Disabled, QPalette.WindowText, QColor("#777777"))
    app.setPalette(pal)
    path = sys.argv[1] if len(sys.argv) > 1 else None
    w = Viewer(path)
    w.show()
    w.canvas.setFocus()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
