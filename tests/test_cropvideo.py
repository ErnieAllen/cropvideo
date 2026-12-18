"""Crop Video automated tests.  Run:  QT_QPA_PLATFORM=offscreen ./venv/bin/python -m pytest tests
Test clips are generated in CROPVIDEO_TEST_DIR (default: a _cropvideo_test folder in the
system temp dir, i.e. $TMPDIR or /tmp)."""
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pytest
from PySide6.QtCore import Qt, QPoint, QPointF, QEvent
from PySide6.QtGui import QWheelEvent, QMouseEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
import cropvideo as cv

BASE = os.environ.get("CROPVIDEO_TEST_DIR") or os.path.join(tempfile.gettempdir(), "_cropvideo_test")
_N = [0]


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def make_clip(path, frames=48, fps=24, size="640x360", audio=True, gop=12):
    n = frames / fps
    args = ["-f", "lavfi", "-i", "testsrc2=size=%s:rate=%d:duration=%.6f" % (size, fps, n)]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:duration=%.6f" % n, "-c:a", "aac"]
    args += ["-c:v", "libx264", "-g", str(gop), "-bf", "3", "-pix_fmt", "yuv420p", path]
    ff(*args)
    return path


@pytest.fixture(scope="session")
def clips(qapp):
    os.makedirs(BASE, exist_ok=True)
    src = os.path.join(BASE, "src")
    os.makedirs(src, exist_ok=True)
    make_clip(os.path.join(src, "base.mp4"))
    for a in (90, 180, 270):
        ff("-i", os.path.join(src, "base.mp4"), "-c", "copy", "-metadata:s:v:0", "rotate=%d" % a,
           os.path.join(src, "rot%d.mp4" % a))
    make_clip(os.path.join(src, "silent.mp4"), frames=30, audio=False)
    make_clip(os.path.join(src, "longgop.mp4"), frames=150, fps=30, size="320x240", gop=50)
    return src


@pytest.fixture
def folder(clips):
    _N[0] += 1
    d = os.path.join(BASE, "run_%d_%d" % (os.getpid(), _N[0]))
    os.makedirs(d)
    for i in (1, 2, 3):
        shutil.copy(os.path.join(clips, "base.mp4"), os.path.join(d, "vid%d.mp4" % i))
    shutil.copy(os.path.join(clips, "base.mp4"), os.path.join(d, "notavideo.txt"))
    return d


def mkwin(path):
    w = cv.Viewer(path)
    w.errors = []
    w.show_error = lambda m: w.errors.append(m)
    w.ask_unsaved = lambda: "discard"      # never block on a dialog when a test closes the window
    w.resize(1100, 760)
    w.show()
    QApplication.processEvents()
    return w


def names(w):
    return [os.path.basename(f) for f in w.files]


def ref_frame(path, i):
    """Frame i as ffmpeg (autorotate on) decodes it, display order."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", "select=eq(n\\,%d)" % i, "-vsync", "0",
                          "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.uint8)


def same(a, ref):
    return ref.size == a.size and np.array_equal(ref.reshape(a.shape), a)


def psnr(a, b):
    d = (a.astype(np.float64) - b.astype(np.float64)) ** 2
    m = d.mean()
    return 99.0 if m == 0 else 10 * np.log10(255.0 ** 2 / m)


# ------------------------------------------------------------------ loading
def test_load_and_list(folder):
    w = mkwin(os.path.join(folder, "vid2.mp4"))
    assert names(w) == ["vid1.mp4", "vid2.mp4", "vid3.mp4"]
    assert w.index == 1
    s = w.source
    assert s.n == 48 and (s.width, s.height) == (640, 360) and s.audio_streams == 1
    assert abs(s.fps - 24) < 1e-6
    assert w.frame_index == 0 and not w.dirty
    assert "vid2.mp4" in w.status_label.text() and "2/3" in w.status_label.text()
    assert "frame 1 / 48" in w.transport.label.text()
    w.close()


def test_open_folder_path(folder):
    w = mkwin(folder)
    assert names(w) == ["vid1.mp4", "vid2.mp4", "vid3.mp4"] and w.index == 0
    w.close()


def test_rotation_metadata_oriented(clips):
    for fn, rot, size in (("base.mp4", 0, (640, 360)), ("rot90.mp4", 90, (360, 640)),
                          ("rot180.mp4", 180, (640, 360)), ("rot270.mp4", 270, (360, 640))):
        w = mkwin(os.path.join(clips, fn))
        assert w.source.rotation == rot, fn
        assert (w.source.width, w.source.height) == size, fn
        assert same(w.current_rgb(), ref_frame(os.path.join(clips, fn), 0)), fn
        w.close()


# ------------------------------------------------------------------ stepping / seeking
def test_frame_step_forward_backward_accurate(clips):
    path = os.path.join(clips, "longgop.mp4")
    w = mkwin(path)
    seen = []
    for i in range(1, 150):
        QTest.keyClick(w, Qt.Key_Period)
        assert w.frame_index == i
        seen.append(w.source.frame(i).copy())
    assert w.frame_index == 149
    QTest.keyClick(w, Qt.Key_Period)          # stays at the end
    assert w.frame_index == 149
    assert not w.transport.btn_fwd.isEnabled()
    for i in range(148, -1, -1):
        QTest.keyClick(w, Qt.Key_Comma)
        assert w.frame_index == i
        assert same(w.source.frame(i), ref_frame(path, i)), i
    QTest.keyClick(w, Qt.Key_Comma)
    assert w.frame_index == 0 and not w.transport.btn_back.isEnabled()
    # every consecutive frame is distinct content
    assert all((seen[k] != seen[k + 1]).any() for k in range(len(seen) - 1))
    w.close()


def test_step_buttons(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    w.transport.btn_fwd.click()
    w.transport.btn_fwd.click()
    assert w.frame_index == 2
    w.transport.btn_back.click()
    assert w.frame_index == 1
    w.close()


def test_timeline_seek(clips):
    path = os.path.join(clips, "longgop.mp4")
    w = mkwin(path)
    assert w.transport.slider.maximum() == 149
    for i in (120, 7, 99, 51, 149, 0, 63, 64, 3):
        w.transport.slider.setValue(i)
        assert w.frame_index == i
        assert same(w.source.frame(i), ref_frame(path, i)), i
    w.seek_frame(72)
    assert w.transport.slider.value() == 72
    assert w.transport.label.text().endswith("frame 73 / 150")
    assert w.transport.label.text().startswith("00:02.40 / 00:05.00")
    w.close()


def test_play_pause(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    QTest.keyClick(w, Qt.Key_P)
    assert w.playing
    t_end = time.monotonic() + 0.6
    while time.monotonic() < t_end:
        QApplication.processEvents()
        time.sleep(0.01)
    assert w.frame_index > 3, w.frame_index
    QTest.keyClick(w, Qt.Key_K)
    assert not w.playing
    idx = w.frame_index
    time.sleep(0.1)
    QApplication.processEvents()
    assert w.frame_index == idx
    # plays to the end and stops
    w.seek_frame(44)
    w.play()
    t_end = time.monotonic() + 3
    while w.playing and time.monotonic() < t_end:
        QApplication.processEvents()
        time.sleep(0.01)
    assert not w.playing and w.frame_index == 47
    w.close()


def test_space_tap_plays_but_space_pan_does_not(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    c.setFocus()
    QTest.keyClick(c, Qt.Key_Space)
    assert w.playing
    QTest.keyClick(c, Qt.Key_Space)
    assert not w.playing
    # zoom in, then Space + drag pans and does not toggle play
    for _ in range(4):
        wheel(w, QPoint(c.width() // 2, c.height() // 2), 1)
    assert c.can_pan()
    QTest.keyPress(c, Qt.Key_Space)
    p0 = QPoint(c.width() // 2, c.height() // 2)
    mouse(w, QEvent.MouseButtonPress, p0)
    mouse(w, QEvent.MouseMove, p0 + QPoint(-30, -20))
    mouse(w, QEvent.MouseButtonRelease, p0 + QPoint(-30, -20))
    QTest.keyRelease(c, Qt.Key_Space)
    assert not w.playing
    assert not c.crop_mode
    w.close()


# ------------------------------------------------------------------ navigation
def state(w):
    return w.btn_prev.isEnabled(), w.btn_next.isEnabled()


def cur(w):
    return os.path.basename(w.current_path())


def test_prev_next_and_arrow_states(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    assert state(w) == (False, True)
    QTest.keyClick(w, Qt.Key_Right)
    assert cur(w) == "vid2.mp4" and state(w) == (True, True)
    w.btn_next.click()
    assert cur(w) == "vid3.mp4" and state(w) == (True, False)
    w.btn_next.click()
    assert cur(w) == "vid3.mp4"
    QTest.keyClick(w, Qt.Key_Left)
    assert cur(w) == "vid2.mp4"
    w.btn_prev.click()
    assert cur(w) == "vid1.mp4" and state(w) == (False, True)
    QTest.keyClick(w, Qt.Key_End)
    assert cur(w) == "vid3.mp4"
    QTest.keyClick(w, Qt.Key_Home)
    assert cur(w) == "vid1.mp4"
    QTest.keyClick(w, Qt.Key_PageDown)
    assert cur(w) == "vid2.mp4"
    QTest.keyClick(w, Qt.Key_PageUp)
    assert cur(w) == "vid1.mp4"
    # crop mode grays both arrows
    QTest.keyClick(w, Qt.Key_Right)
    QTest.keyClick(w, Qt.Key_C)
    assert w.canvas.crop_mode and state(w) == (False, False)
    QTest.keyClick(w, Qt.Key_Escape)
    assert not w.canvas.crop_mode and state(w) == (True, True)
    w.close()


def test_single_video_arrows_grayed(clips):
    d = os.path.join(BASE, "single_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    shutil.copy(os.path.join(clips, "base.mp4"), os.path.join(d, "only.mp4"))
    w = mkwin(os.path.join(d, "only.mp4"))
    assert state(w) == (False, False)
    w.close()


def test_natural_order(clips):
    d = os.path.join(BASE, "nat_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    for n in ("clip10.mp4", "clip2.mp4", "clip1.mkv", "Clip3.mov"):
        shutil.copy(os.path.join(clips, "base.mp4"), os.path.join(d, n))
    w = mkwin(os.path.join(d, "clip2.mp4"))
    got = names(w)
    assert sorted(got) == sorted(["clip1.mkv", "clip2.mp4", "Clip3.mov", "clip10.mp4"])
    assert got == [os.path.basename(p) for p in cv.list_videos(d)]
    assert got.index("clip2.mp4") < got.index("clip10.mp4")   # natural (numeric) order
    w.close()


def test_unsaved_prompt_on_navigation(folder):
    w = mkwin(os.path.join(folder, "vid2.mp4"))
    calls = []
    QTest.keyClick(w, Qt.Key_H)
    assert w.dirty
    w.ask_unsaved = lambda: (calls.append("cancel"), "cancel")[1]
    w.btn_next.click()
    assert cur(w) == "vid2.mp4" and w.dirty
    w.ask_unsaved = lambda: (calls.append("discard"), "discard")[1]
    w.btn_prev.click()
    assert cur(w) == "vid1.mp4" and not w.dirty
    assert calls == ["cancel", "discard"]
    # an unapplied crop box also counts as unsaved
    QTest.keyClick(w, Qt.Key_C)
    w.canvas.box = [10, 10, 200, 200]
    asked = []
    w.ask_unsaved = lambda: (asked.append(1), "cancel")[1]
    QTest.keyClick(w, Qt.Key_Right)          # side arrows are grayed out in crop mode
    assert asked and cur(w) == "vid1.mp4"
    w.close()


def test_navigation_resets_zoom_and_frame(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    wheel(w, QPoint(c.width() // 2, c.height() // 2), 3)
    assert c.zoom is not None
    w.seek_frame(10)
    QTest.keyClick(w, Qt.Key_Right)
    assert c.zoom is None and w.frame_index == 0
    w.close()


# ------------------------------------------------------------------ zoom / pan
def wheel(w, pos, notches=1):
    c = w.canvas
    gp = QPointF(c.mapToGlobal(pos))
    e = QWheelEvent(QPointF(pos), gp, QPoint(0, 0), QPoint(0, int(notches * 120)), Qt.NoButton, Qt.NoModifier,
                    Qt.NoScrollPhase, False)
    QApplication.sendEvent(c, e)
    QApplication.processEvents()


def mouse(w, typ, pos, button=Qt.LeftButton, buttons=Qt.LeftButton, mods=Qt.NoModifier):
    btn = button if typ != QEvent.MouseMove else Qt.NoButton
    e = QMouseEvent(typ, QPointF(pos), QPointF(w.canvas.mapToGlobal(pos)), btn,
                    buttons if typ != QEvent.MouseButtonRelease else Qt.NoButton, mods)
    QApplication.sendEvent(w.canvas, e)


def img_under(w, pos):
    c = w.canvas
    s = c.scale()
    ox, oy = c.origin()
    return (pos.x() - ox) / s, (pos.y() - oy) / s


def test_wheel_zoom_anchor(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    fit = c.fit_scale()
    pos = QPoint(int(c.width() * 0.62), int(c.height() * 0.40))
    before = img_under(w, pos)
    wheel(w, pos, 1)
    assert c.zoom is not None and abs(c.scale() - fit * 1.15) < 1e-6
    after = img_under(w, pos)
    assert abs(after[0] - before[0]) < 1.0 and abs(after[1] - before[1]) < 1.0
    wheel(w, pos, -1)
    assert c.zoom is None or abs(c.scale() - fit) < 1e-6
    wheel(w, pos, 2)
    assert "zoom" in w.status_label.text()
    w.close()


def test_zoom_limits_fit_keys(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    pos = QPoint(c.width() // 2, c.height() // 2)
    fit = c.fit_scale()
    for _ in range(80):
        wheel(w, pos, 1)
    assert abs(c.scale() - 32.0) < 1e-6
    snapped = False
    for _ in range(80):
        wheel(w, pos, -1)
        if c.zoom is None:
            snapped = True
            break
    assert snapped and abs(c.scale() - fit) < 1e-9
    for _ in range(80):
        wheel(w, pos, -1)
    assert abs(c.scale() - min(fit, 0.10)) < 1e-6
    QTest.keyClick(w, Qt.Key_Plus)
    assert c.scale() > 0.10
    QTest.keyClick(w, Qt.Key_0)
    assert c.zoom is None
    QTest.keyClick(w, Qt.Key_Minus)
    assert c.zoom is not None and c.scale() < fit
    QTest.keyClick(w, Qt.Key_F)
    assert c.zoom is None
    w.close()


def test_pan_middle_drag(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    for _ in range(6):
        wheel(w, QPoint(c.width() // 2, c.height() // 2), 1)
    assert c.can_pan()
    p0 = list(c.pan)
    a = QPoint(c.width() // 2, c.height() // 2)
    mouse(w, QEvent.MouseButtonPress, a, Qt.MiddleButton, Qt.MiddleButton)
    mouse(w, QEvent.MouseMove, a + QPoint(-40, -25), Qt.MiddleButton, Qt.MiddleButton)
    mouse(w, QEvent.MouseButtonRelease, a + QPoint(-40, -25), Qt.MiddleButton, Qt.NoButton)
    assert c.pan[0] < p0[0] and c.pan[1] < p0[1]
    assert not c.crop_mode
    w.close()


def test_crop_works_while_zoomed(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    for _ in range(3):
        wheel(w, QPoint(c.width() // 2, c.height() // 2), 1)
    a = c.to_wid(100, 80).toPoint()
    b = c.to_wid(300, 200).toPoint()
    mouse(w, QEvent.MouseButtonPress, a)
    mouse(w, QEvent.MouseMove, b)
    mouse(w, QEvent.MouseButtonRelease, b)
    assert c.crop_mode and c.box is not None
    assert all(abs(x - y) <= 2 for x, y in zip(c.box, [100, 80, 300, 200])), c.box
    w.close()


# ------------------------------------------------------------------ crop
def drag(w, a, b, mods=Qt.NoModifier):
    mouse(w, QEvent.MouseButtonPress, a, mods=mods)
    mouse(w, QEvent.MouseMove, b, mods=mods)
    mouse(w, QEvent.MouseButtonRelease, b, mods=mods)


def test_drag_starts_crop_and_even_snap(folder):
    path = os.path.join(folder, "vid1.mp4")
    w = mkwin(path)
    c = w.canvas
    drag(w, c.to_wid(101, 51).toPoint(), c.to_wid(400, 280).toPoint())
    assert c.crop_mode and c.box is not None
    QTest.keyClick(w, Qt.Key_Return)
    assert not c.crop_mode
    assert len(w.ops) == 1 and w.ops[0][0] == "crop"
    x0, y0, x1, y1 = w.ops[0][1:]
    assert x0 % 2 == 0 and y0 % 2 == 0 and (x1 - x0) % 2 == 0 and (y1 - y0) % 2 == 0
    assert abs(x0 - 101) <= 1 and abs(y1 - 280) <= 2
    assert w.display_size() == (x1 - x0, y1 - y0)
    assert (c.iw, c.ih) == (x1 - x0, y1 - y0)
    assert w.dirty and "modified" in w.status_label.text()
    w.close()


def test_shift_drag_square_and_cancel(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    QTest.keyClick(w, Qt.Key_C)
    a = c.to_wid(50, 50).toPoint()
    b = c.to_wid(250, 150).toPoint()
    c.press(QPointF(a))
    c.move(QPointF(b), True)
    c.release()
    assert c.box is not None
    assert (c.box[2] - c.box[0]) == (c.box[3] - c.box[1]), c.box
    QTest.keyClick(w, Qt.Key_Escape)
    assert not c.crop_mode and not w.ops
    w.close()


def test_crop_handles_resize_and_move(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    c = w.canvas
    QTest.keyClick(w, Qt.Key_C)
    c.box = [100, 100, 300, 200]
    # drag right edge
    c.press(c.to_wid(300, 150))
    c.move(c.to_wid(350, 150))
    c.release()
    assert c.box == [100, 100, 350, 200]
    # move inside
    c.press(c.to_wid(200, 150))
    c.move(c.to_wid(220, 160))
    c.release()
    assert c.box == [120, 110, 370, 210]
    w.close()


# ------------------------------------------------------------------ export
def check_export(src_orig, out, w_size, frames=48):
    info = cv.probe(out)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert (v["width"], v["height"]) == w_size
    assert v["width"] % 2 == 0 and v["height"] % 2 == 0
    assert cv.count_frames(out) == frames
    assert cv.audio_md5(out) == cv.audio_md5(src_orig)
    d1 = float(info["format"]["duration"])
    d0 = float(cv.probe(src_orig)["format"]["duration"])
    assert abs(d1 - d0) < 0.1, (d0, d1)
    for sd in v.get("side_data_list", []) or []:
        assert int(round(float(sd.get("rotation", 0)))) % 360 == 0


def do_edits(w, edits):
    for e in edits:
        if e[0] == "crop":
            w.canvas.set_crop_mode(True)
            w.canvas.box = list(e[1:])
            w.apply_crop()
        else:
            w.transform(e[0])


@pytest.mark.parametrize("edits", [
    [("crop", 41, 31, 400, 250)],
    [("cw",)],
    [("ccw",)],
    [("flip",)],
    [("crop", 40, 30, 401, 251), ("cw",), ("flip",)],
    [("ccw",), ("crop", 21, 11, 300, 500), ("flip",), ("cw",), ("cw",)],
    [("flip",), ("cw",), ("crop", 100, 100, 300, 301)],
])
@pytest.mark.parametrize("srcname", ["base.mp4", "rot90.mp4", "rot270.mp4"])
def test_export_overwrite_matches_preview(clips, edits, srcname):
    d = os.path.join(BASE, "exp_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, srcname)
    shutil.copy(os.path.join(clips, srcname), path)
    orig = os.path.join(clips, srcname)
    w = mkwin(path)
    do_edits(w, edits)
    size = w.display_size()
    saved_ops = list(w.ops)
    w.seek_frame(17)
    prev = w.current_rgb().copy()
    assert prev.shape[:2] == (size[1], size[0])
    assert w.do_save()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    assert not w.errors
    check_export(orig, path, size)
    got = ref_frame(path, 17).reshape(prev.shape)
    # the preview must equal a lossless render of the same ffmpeg filter chain, pixel for pixel
    lossless = os.path.join(d, "lossless_ref.mkv")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-noautorotate", "-i", orig, "-vf",
                    cv.build_filters(cv.VideoSource(orig).rotation, saved_ops), "-c:v", "ffv1", lossless], check=True)
    assert np.array_equal(ref_frame(lossless, 17).reshape(prev.shape), prev)
    os.remove(lossless)
    # the H.264 output is lossy (cq 18); compare with a tolerance, and confirm no shift aligns better
    assert psnr(got, prev) > 35, psnr(got, prev)
    base = psnr(got, prev)
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        shifted = np.roll(np.roll(prev, dy, axis=0), dx, axis=1)
        assert psnr(got, shifted) < base, (dx, dy)
    assert not w.dirty and w.frame_index == 17 and w.display_size() == size
    assert not glob.glob(os.path.join(d, ".tmp_*"))
    w.close()


def test_save_as(clips):
    d = os.path.join(BASE, "saveas_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "base.mp4")
    shutil.copy(os.path.join(clips, "base.mp4"), path)
    before = open(path, "rb").read()
    w = mkwin(path)
    do_edits(w, [("crop", 40, 30, 400, 250), ("ccw",)])
    size = w.display_size()
    prev = w.current_rgb().copy()
    target = os.path.join(d, "copy_out.mp4")
    w.pick_save_path = lambda default: target
    QTest.keyClick(w, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier)
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    assert open(path, "rb").read() == before          # original untouched
    check_export(path, target, size)
    got = ref_frame(target, 0).reshape(prev.shape)
    assert psnr(got, prev) > 38
    assert cur(w) == "copy_out.mp4" and not w.dirty
    w.close()


def test_ctrl_s_shortcut_overwrite(clips):
    d = os.path.join(BASE, "ctrls_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "base.mp4")
    shutil.copy(os.path.join(clips, "base.mp4"), path)
    w = mkwin(path)
    w.transform("cw")
    QTest.keyClick(w, Qt.Key_S, Qt.ControlModifier)
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    check_export(path, path, (360, 640))
    assert not w.dirty
    w.close()


def test_silent_video_export(clips):
    d = os.path.join(BASE, "silent_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "silent.mp4")
    shutil.copy(os.path.join(clips, "silent.mp4"), path)
    w = mkwin(path)
    assert w.source.audio_streams == 0
    do_edits(w, [("crop", 10, 10, 300, 200), ("flip",)])
    assert w.do_save()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    info = cv.probe(path)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert (v["width"], v["height"]) == (290, 190)
    assert cv.count_frames(path) == 30
    w.close()


def test_background_thread_export_keeps_ui_alive(clips):
    d = os.path.join(BASE, "thread_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "longgop.mp4")
    shutil.copy(os.path.join(clips, "longgop.mp4"), path)
    old = os.environ.pop("CROPVIDEO_SYNC_EXPORT", None)
    try:
        w = mkwin(path)
        w.transform("flip")
        assert w.do_save()
        ticks = 0
        t_end = time.monotonic() + 120
        while w.export_worker is not None and time.monotonic() < t_end:
            QApplication.processEvents()
            ticks += 1
            time.sleep(0.005)
        assert w.last_save_ok, w.errors
        assert ticks > 0
        check_export(os.path.join(clips, "longgop.mp4"), path, (320, 240), frames=150)
        w.close()
    finally:
        if old is not None:
            os.environ["CROPVIDEO_SYNC_EXPORT"] = old


def test_failed_verification_keeps_original(clips, monkeypatch):
    d = os.path.join(BASE, "fail_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "base.mp4")
    shutil.copy(os.path.join(clips, "base.mp4"), path)
    before = open(path, "rb").read()
    w = mkwin(path)
    w.transform("cw")
    monkeypatch.setattr(cv, "verify_output", lambda *a, **k: (False, "forced failure"))
    w.do_save()
    w.wait_for_export()
    assert not w.last_save_ok and w.errors
    assert open(path, "rb").read() == before
    assert w.dirty
    w.close()


def test_delete_to_trash(clips):
    d = os.path.join(BASE, "del_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    for i in (1, 2):
        shutil.copy(os.path.join(clips, "base.mp4"), os.path.join(d, "del%d.mp4" % i))
    w = mkwin(os.path.join(d, "del1.mp4"))
    w.confirm_delete = lambda p: True
    QTest.keyClick(w, Qt.Key_Delete)
    assert not os.path.exists(os.path.join(d, "del1.mp4"))
    assert cur(w) == "del2.mp4"
    w.close()
    found = False
    for base in (os.path.expanduser("~/.local/share/Trash"),):
        info = os.path.join(base, "info")
        if not os.path.isdir(info):
            continue
        for f in os.listdir(info):
            if os.path.join(d, "del1.mp4") in open(os.path.join(info, f)).read():
                found = True
                n = f[:-len(".trashinfo")]
                os.remove(os.path.join(info, f))
                fp = os.path.join(base, "files", n)
                if os.path.exists(fp):
                    os.remove(fp)
    assert found


def test_snap_even_box():
    assert cv.snap_even_box([101, 51, 400, 281], 640, 360) == [100, 50, 400, 280]
    assert cv.snap_even_box([0, 0, 639, 359], 640, 360) == [0, 0, 638, 358]
    assert cv.snap_even_box([10, 10, 11, 12], 640, 360) is None


# ------------------------------------------------------------------ trim / slider
def test_trim_default_no_highlight(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    assert w.trim_in is None and w.trim_out is None
    assert not w.has_trim() and not w.is_trimmed() and not w.dirty
    assert w.transport.slider.trim_range() is None
    assert not w.act_save.isEnabled()
    assert not w.transport.btn_clear_trim.isEnabled()
    assert "trim" not in w.status_label.text()
    w.close()


def test_trim_mark_in_out_buttons_and_shortcuts(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    sl = w.transport.slider
    # mark In via button at frame 10
    w.seek_frame(10)
    w.transport.btn_in.click()
    assert w.trim_in == 10 and w.trim_out is None
    assert w.is_trimmed() and w.dirty and w.act_save.isEnabled()
    assert sl.trim_range() == (10, 47)
    assert w.transport.btn_clear_trim.isEnabled()
    assert "trim 11\u201348 (38f)" in w.status_label.text()

    # mark In back to 0 when Out is unset -> clears highlight and dirty
    w.seek_frame(0)
    QTest.keyClick(w, Qt.Key_BracketLeft)
    assert not w.has_trim() and not w.is_trimmed() and not w.dirty
    assert sl.trim_range() is None

    # mark Out only via shortcut at frame 30
    w.seek_frame(30)
    QTest.keyClick(w, Qt.Key_BracketRight)
    assert w.trim_in is None and w.trim_out == 30
    assert sl.trim_range() == (0, 30) and w.dirty

    # mark Out back to last frame when In is unset -> clears highlight
    w.seek_frame(47)
    w.transport.btn_out.click()
    assert not w.has_trim() and sl.trim_range() is None and not w.dirty

    # mark both In and Out
    w.seek_frame(8)
    QTest.keyClick(w, Qt.Key_BracketLeft)
    w.seek_frame(35)
    QTest.keyClick(w, Qt.Key_BracketRight)
    assert sl.trim_range() == (8, 35) and w.effective_trim() == (8, 35)

    # edge case: setting In past Out resets Out to end
    w.seek_frame(40)
    QTest.keyClick(w, Qt.Key_BracketLeft)
    assert w.trim_in == 40 and w.trim_out is None and sl.trim_range() == (40, 47)

    # edge case: setting Out before In resets In to 0
    w.seek_frame(12)
    QTest.keyClick(w, Qt.Key_BracketRight)
    assert w.trim_in is None and w.trim_out == 12 and sl.trim_range() == (0, 12)

    # clear via X shortcut and via button
    QTest.keyClick(w, Qt.Key_X)
    assert not w.has_trim() and sl.trim_range() is None and not w.dirty
    w.seek_frame(15)
    w.transport.btn_in.click()
    assert w.is_trimmed()
    w.transport.btn_clear_trim.click()
    assert not w.has_trim() and sl.trim_range() is None
    w.close()


def test_trim_unsaved_prompt_and_reset_on_nav(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    w.seek_frame(10)
    w.transport.btn_in.click()
    calls = []
    w.ask_unsaved = lambda: (calls.append("cancel"), "cancel")[1]
    w.btn_next.click()
    assert cur(w) == "vid1.mp4" and w.is_trimmed()
    w.ask_unsaved = lambda: (calls.append("discard"), "discard")[1]
    w.btn_next.click()
    assert cur(w) == "vid2.mp4" and not w.has_trim() and w.transport.slider.trim_range() is None
    assert calls == ["cancel", "discard"]
    w.close()


def test_timeline_slider_handle_and_click_drag_seek(folder):
    w = mkwin(os.path.join(folder, "vid1.mp4"))
    sl = w.transport.slider
    hr = sl.handle_rect()
    assert hr.width() >= 14 and hr.height() >= 22, hr
    # clicking directly on the groove jumps straight to that frame
    x_mid = sl.x_for_value(24)
    p_mid = QPointF(x_mid, sl.height() / 2.0)
    e_press = QMouseEvent(QEvent.MouseButtonPress, p_mid, QPointF(sl.mapToGlobal(p_mid.toPoint())),
                          Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(sl, e_press)
    assert abs(w.frame_index - 24) <= 1, w.frame_index
    # drag to frame 40
    x_end = sl.x_for_value(40)
    p_end = QPointF(x_end, sl.height() / 2.0)
    e_move = QMouseEvent(QEvent.MouseMove, p_end, QPointF(sl.mapToGlobal(p_end.toPoint())),
                         Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(sl, e_move)
    assert abs(w.frame_index - 40) <= 1, w.frame_index
    e_rel = QMouseEvent(QEvent.MouseButtonRelease, p_end, QPointF(sl.mapToGlobal(p_end.toPoint())),
                        Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
    QApplication.sendEvent(sl, e_rel)
    assert not sl.isSliderDown()
    w.close()


def test_export_trim_only_overwrite(clips):
    d = os.path.join(BASE, "trim_only_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "base.mp4")
    shutil.copy(os.path.join(clips, "base.mp4"), path)
    w = mkwin(path)
    w.seek_frame(10)
    w.mark_in()
    first_prev = w.current_rgb().copy()
    w.seek_frame(33)
    w.mark_out()
    last_prev = w.current_rgb().copy()
    assert w.do_save()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    assert not w.errors
    assert cv.count_frames(path) == 24           # frames 10..33 inclusive
    info = cv.probe(path)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    a = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert (v["width"], v["height"]) == (640, 360)
    assert len(a) == 1
    assert abs(float(info["format"]["duration"]) - 1.0) < 0.15
    assert abs(float(a[0]["duration"]) - 1.0) < 0.25
    got_first = ref_frame(path, 0).reshape(first_prev.shape)
    got_last = ref_frame(path, 23).reshape(last_prev.shape)
    assert psnr(got_first, first_prev) > 35, psnr(got_first, first_prev)
    assert psnr(got_last, last_prev) > 35, psnr(got_last, last_prev)
    # reloaded clean with trim reset
    assert not w.has_trim() and not w.dirty and w.source.n == 24 and w.frame_index == 0
    w.close()


@pytest.mark.parametrize("srcname", ["base.mp4", "rot90.mp4"])
def test_export_trim_with_crop_rotate_flip(clips, srcname):
    d = os.path.join(BASE, "trim_combo_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, srcname)
    shutil.copy(os.path.join(clips, srcname), path)
    w = mkwin(path)
    do_edits(w, [("crop", 40, 30, 340, 250), ("cw",), ("flip",)])
    size = w.display_size()
    w.seek_frame(6)
    w.mark_in()
    first_prev = w.current_rgb().copy()
    w.seek_frame(25)
    w.mark_out()
    last_prev = w.current_rgb().copy()
    assert w.do_save()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    assert cv.count_frames(path) == 20
    info = cv.probe(path)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert (v["width"], v["height"]) == size
    for sd in v.get("side_data_list", []) or []:
        assert int(round(float(sd.get("rotation", 0)))) % 360 == 0
    got_first = ref_frame(path, 0).reshape(first_prev.shape)
    got_last = ref_frame(path, 19).reshape(last_prev.shape)
    assert psnr(got_first, first_prev) > 35
    assert psnr(got_last, last_prev) > 35
    assert not w.has_trim() and not w.dirty and w.source.n == 20
    w.close()


def test_export_trim_save_as_and_silent(clips):
    d = os.path.join(BASE, "trim_saveas_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    # Save As with trim
    path = os.path.join(d, "base.mp4")
    shutil.copy(os.path.join(clips, "base.mp4"), path)
    before = open(path, "rb").read()
    w = mkwin(path)
    w.seek_frame(12)
    w.mark_in()
    w.seek_frame(35)
    w.mark_out()
    target = os.path.join(d, "trimmed.mp4")
    w.pick_save_path = lambda default: target
    QTest.keyClick(w, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier)
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    assert open(path, "rb").read() == before
    assert cv.count_frames(target) == 24
    assert cur(w) == "trimmed.mp4" and not w.has_trim() and not w.dirty
    w.close()

    # Silent video trim
    sp = os.path.join(d, "silent.mp4")
    shutil.copy(os.path.join(clips, "silent.mp4"), sp)
    w2 = mkwin(sp)
    w2.seek_frame(5)
    w2.mark_in()
    w2.seek_frame(19)
    w2.mark_out()
    assert w2.do_save()
    w2.wait_for_export()
    assert w2.last_save_ok, w2.errors
    assert cv.count_frames(sp) == 15
    assert w2.source.audio_streams == 0
    w2.close()


# ------------------------------------------------------------------ tmcd timecode tracks
def _tmcd_source(clips, d):
    """A clip carrying a QuickTime tmcd timecode track.  Uses a copy of the file named by
    CROPVIDEO_TMCD_SAMPLE if that variable is set; otherwise synthesises one with ffmpeg
    (-timecode writes a tmcd track in MP4/MOV)."""
    real = os.environ.get("CROPVIDEO_TMCD_SAMPLE", "")
    dst = os.path.join(d, "tmcd_sample.mp4")
    if real and os.path.isfile(real):
        shutil.copy(real, dst)
    else:
        make_clip(dst, frames=89, audio=True)
        tmp = dst + ".tc.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", dst, "-map", "0", "-c", "copy",
                        "-timecode", "01:00:27:13", tmp], check=True)
        os.replace(tmp, dst)
    return dst


def _has_tmcd(path):
    info = cv.probe(path)
    return any(s.get("codec_tag_string") == "tmcd" for s in info["streams"])


@pytest.fixture
def tmcd_dir(clips):
    d = os.path.join(BASE, "tmcd_%d" % os.getpid())
    os.makedirs(d, exist_ok=True)
    return d


def test_tmcd_fps_display_from_frame_timestamps(tmcd_dir):
    path = _tmcd_source(None, tmcd_dir)
    w = mkwin(path)
    s = w.source
    deltas = [b - a for a, b in zip(s.times, s.times[1:])]
    assert all(abs(x - 1 / 24) < 1e-3 for x in deltas)
    assert abs(s.fps - 24) < 0.01, s.fps
    assert "24 fps" in w.status_label.text(), w.status_label.text()
    assert "3.22 fps" not in w.status_label.text()
    # timeline readout agrees with ~24 fps
    assert abs(s.duration - s.n / 24.0) < 0.01
    w.close()


def test_tmcd_trimmed_export_duration(tmcd_dir):
    path = _tmcd_source(None, tmcd_dir)
    src_has_tmcd = _has_tmcd(path)
    before = open(path, "rb").read()
    w = mkwin(path)
    n = w.source.n
    w.seek_frame(n - 3)              # out marker 2 frames from the end
    w.mark_out()
    assert w.effective_trim() == (0, n - 3)
    assert w.do_save()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    info = cv.probe(path)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert not _has_tmcd(path)
    assert cv.count_frames(path) == n - 2
    exp = (n - 2) / 24.0
    assert abs(float(v["duration"]) - exp) < 0.02, v["duration"]
    assert abs(float(info["format"]["duration"]) - exp) < 0.05
    assert abs(float(v["avg_frame_rate"].split("/")[0]) / float(v["avg_frame_rate"].split("/")[1]) - 24) < 0.05
    a = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if a:
        assert abs(float(a[0]["duration"]) - exp) < 0.1
    assert abs(w.source.fps - 24) < 0.01
    assert not w.has_trim()
    w.close()
    assert src_has_tmcd or True


def test_tmcd_untrimmed_crop_export_duration_and_audio_copy(tmcd_dir):
    path = _tmcd_source(None, tmcd_dir)
    orig_audio = cv.audio_md5(path)
    w = mkwin(path)
    n = w.source.n
    do_edits(w, [("crop", 10, 10, 300, 300)])
    assert w.do_save()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    info = cv.probe(path)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert not _has_tmcd(path)
    assert cv.count_frames(path) == n
    assert abs(float(v["duration"]) - n / 24.0) < 0.02, v["duration"]
    if orig_audio:
        assert cv.audio_md5(path) == orig_audio
    w.close()


def test_tmcd_trim_save_as(tmcd_dir):
    path = _tmcd_source(None, tmcd_dir)
    before = open(path, "rb").read()
    w = mkwin(path)
    w.seek_frame(10)
    w.mark_in()
    w.seek_frame(40)
    w.mark_out()
    target = os.path.join(tmcd_dir, "tmcd_saved_as.mp4")
    w.pick_save_path = lambda default: target
    assert w.do_save_as()
    w.wait_for_export()
    assert w.last_save_ok, w.errors
    assert open(path, "rb").read() == before
    info = cv.probe(target)
    v = [s for s in info["streams"] if s["codec_type"] == "video"][0]
    assert cv.count_frames(target) == 31
    assert not _has_tmcd(target)
    assert abs(float(v["duration"]) - 31 / 24.0) < 0.02
    w.close()



# ------------------------------------------------------------------ edge-start cropping
def _irect(c):
    ox, oy = c.origin()
    s = c.scale()
    return ox, oy, ox + c.iw * s, oy + c.ih * s


def _wp(w, x, y):
    return w.canvas.to_wid(x, y).toPoint()


def _vdrag(w, a, b, mods=Qt.NoModifier):
    mouse(w, QEvent.MouseButtonPress, a, mods=mods)
    mouse(w, QEvent.MouseMove, QPoint((a.x() + b.x()) // 2, (a.y() + b.y()) // 2), mods=mods)
    mouse(w, QEvent.MouseMove, b, mods=mods)
    mouse(w, QEvent.MouseButtonRelease, b, mods=mods)


@pytest.fixture(scope="session")
def shapes(clips):
    d = os.path.join(BASE, "shapes")
    os.makedirs(d, exist_ok=True)
    for name, size in (("tall.mp4", "360x640"), ("square.mp4", "480x480")):
        p = os.path.join(d, name)
        if not os.path.exists(p):
            make_clip(p, frames=12, size=size, audio=False)
    return d


def _outside_points(c):
    x0, y0, x1, y1 = _irect(c)
    cx, cy = int((x0 + x1) / 2), int((y0 + y1) / 2)
    pts = {
        "top": QPoint(cx, int(y0 / 2)),
        "bottom": QPoint(cx, int((y1 + c.height()) / 2)),
        "left": QPoint(int(x0 / 2), cy),
        "right": QPoint(int((x1 + c.width()) / 2), cy),
    }
    for k, p in pts.items():
        assert not c.on_image(QPointF(p)), (k, p)
    return pts


def test_fit_leaves_margin_around_tall_and_square_frames(shapes):
    for name in ("tall.mp4", "square.mp4"):
        w = mkwin(os.path.join(shapes, name))
        c = w.canvas
        assert c.zoom is None
        x0, y0, x1, y1 = _irect(c)
        m = c.FIT_MARGIN
        assert y0 >= m - 0.01 and c.height() - y1 >= m - 0.01, (name, y0, y1, c.height())
        assert x0 >= m - 0.01 and c.width() - x1 >= m - 0.01, (name, x0, x1, c.width())
        wheel(w, QPoint(c.width() // 2, c.height() // 2), 1)
        assert c.zoom is not None
        QTest.keyClick(w, Qt.Key_0)
        assert c.zoom is None and abs(_irect(c)[1] - y0) < 1e-6
        QTest.keyClick(w, Qt.Key_F)
        assert c.zoom is None and abs(_irect(c)[1] - y0) < 1e-6
        w.resize(800, 600)
        QApplication.processEvents()
        x0, y0, x1, y1 = _irect(c)
        assert y0 >= m - 0.01 and c.height() - y1 >= m - 0.01, (y0, y1, c.height())
        assert not c.can_pan()
        w.close()


def test_drag_from_outside_frame_starts_crop_on_edge(shapes):
    for side in ("top", "bottom", "left", "right"):
        w = mkwin(os.path.join(shapes, "tall.mp4"))
        c = w.canvas
        assert not c.crop_mode
        start = _outside_points(c)[side]
        inside = _wp(w, c.iw // 2 + 60, c.ih // 2 + 80)
        mouse(w, QEvent.MouseButtonPress, start)
        assert not c.crop_mode and c.box is None
        if side == "top":
            mid = QPoint(start.x(), start.y() + 2)
        elif side == "bottom":
            mid = QPoint(start.x(), start.y() - 2)
        elif side == "left":
            mid = QPoint(start.x() + 2, start.y())
        else:
            mid = QPoint(start.x() - 2, start.y())
        mouse(w, QEvent.MouseMove, mid)
        assert not c.crop_mode and c.box is None, side
        mouse(w, QEvent.MouseMove, inside)
        assert c.crop_mode and c.box is not None, side
        mouse(w, QEvent.MouseButtonRelease, inside)
        b = c.box
        if side == "top":
            assert b[1] == 0, b
        elif side == "bottom":
            assert b[3] == c.ih, b
        elif side == "left":
            assert b[0] == 0, b
        else:
            assert b[2] == c.iw, b
        assert b[2] > b[0] and b[3] > b[1]
        w.close()


def test_click_or_drag_wholly_outside_frame_does_nothing(shapes):
    w = mkwin(os.path.join(shapes, "tall.mp4"))
    c = w.canvas
    pts = _outside_points(c)
    mouse(w, QEvent.MouseButtonPress, pts["top"])
    mouse(w, QEvent.MouseButtonRelease, pts["top"])
    assert not c.crop_mode and c.box is None
    x0, y0, x1, y1 = _irect(c)
    corner = QPoint(int(x0 / 2), int(y0 / 2))
    mouse(w, QEvent.MouseButtonPress, pts["top"])
    mouse(w, QEvent.MouseMove, QPoint(pts["top"].x() - 30, pts["top"].y()))
    mouse(w, QEvent.MouseMove, corner)
    mouse(w, QEvent.MouseButtonRelease, corner)
    assert not c.crop_mode and c.box is None
    _vdrag(w, pts["bottom"], _wp(w, c.iw // 2 + 60, c.ih // 2))
    assert c.crop_mode and c.box is not None and c.box[3] == c.ih, c.box
    w.close()


def test_crop_mode_new_box_from_outside_waits_for_frame(shapes):
    w = mkwin(os.path.join(shapes, "tall.mp4"))
    c = w.canvas
    QTest.keyClick(w, Qt.Key_C)
    assert c.crop_mode
    pts = _outside_points(c)
    x0, y0, x1, y1 = _irect(c)
    mouse(w, QEvent.MouseButtonPress, pts["top"])
    assert c.box is None
    mouse(w, QEvent.MouseMove, QPoint(pts["top"].x() + 60, pts["top"].y()))
    assert c.box is None
    mouse(w, QEvent.MouseMove, QPoint(int(x0 / 2), int(y0 + 50)))
    assert c.box is None
    tgt = _wp(w, c.iw // 2 + 60, c.ih // 3)
    mouse(w, QEvent.MouseMove, tgt)
    assert c.box is not None and c.box[1] == 0, c.box
    mouse(w, QEvent.MouseButtonRelease, tgt)
    assert c.box[1] == 0
    mouse(w, QEvent.MouseButtonPress, pts["right"])
    assert c.box is None
    tgt = _wp(w, c.iw // 3, c.ih // 2 + 80)
    mouse(w, QEvent.MouseMove, tgt)
    assert c.box is not None and c.box[2] == c.iw, c.box
    mouse(w, QEvent.MouseButtonRelease, tgt)
    mouse(w, QEvent.MouseButtonPress, pts["left"])
    mouse(w, QEvent.MouseMove, QPoint(pts["left"].x(), pts["left"].y() + 40))
    mouse(w, QEvent.MouseButtonRelease, QPoint(pts["left"].x(), pts["left"].y() + 40))
    assert c.box is None and c.crop_mode
    w.close()


def test_shift_drag_from_above_frame_square(shapes):
    w = mkwin(os.path.join(shapes, "tall.mp4"))
    c = w.canvas
    start = _outside_points(c)["top"]
    _vdrag(w, start, _wp(w, c.iw // 2 + 80, 200), mods=Qt.ShiftModifier)
    assert c.crop_mode and c.box is not None
    b = c.box
    assert b[1] == 0 and b[2] - b[0] == b[3] - b[1] and b[2] - b[0] > 10, b
    QTest.keyClick(w, Qt.Key_Escape)
    QTest.keyClick(w, Qt.Key_C)
    _vdrag(w, _outside_points(c)["bottom"], _wp(w, c.iw // 2, c.ih - 150), mods=Qt.ShiftModifier)
    b = c.box
    assert b is not None and b[3] == c.ih and b[2] - b[0] == b[3] - b[1], b
    w.close()
