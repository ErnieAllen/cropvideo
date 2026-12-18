# Crop Video 0.1

Minimal video cropper modeled on [Crop Image](https://github.com/ErnieAllen/cropimage).

![Crop Video preview](docs/preview.png)

## Features

- **Crop** like Crop Image: drag a selection or press `C`, hold Shift for a square crop, drag the
  handles, press Enter to apply (snapped to even pixels) or Esc to cancel.
- **Rotate and flip**: rotate clockwise (`R`), counter-clockwise (`Shift+R` / `L`), flip horizontal (`H`).
  Rotation is baked into the pixels on export, with no leftover rotation tag.
- **Previous / next video** with the side arrow buttons or the keyboard, in Files sort order.
- **Zoom and pan**: mouse wheel zooms around the pointer (10% to 3200%), middle-drag or
  Space + drag pans, `0` / `F` fits the window.
- **Frame-accurate transport**: previous/next frame, play/pause, and a **timeline slider** with a large,
  easy-to-grab handle that shows the timestamp and frame number.
- **In/Out trim**: `[` marks the In point at the current frame, `]` marks the Out point, and `X`
  clears the trim. The marked region is highlighted on the timeline slider. With only one marker
  set, In defaults to the start and Out defaults to the end. A save keeps only the frames from In
  through Out (inclusive).
- **Timecode-safe export**: the frame rate is measured from the decoded frame timestamps, so
  QuickTime `tmcd` timecode tracks (for example from DaVinci Resolve) don't show a wrong fps.
  MP4/MOV/M4V exports pass `-write_tmcd 0`, so no `tmcd` track is written and the saved duration is correct.
- **Safe saving**: the result is verified with ffprobe before it replaces the target atomically.

## Files
- App: `~/.local/opt/cropvideo/cropvideo.py` (Python + PySide6 + PyAV, venv in `./venv`)
- Launcher: `~/.local/bin/cropvideo` (copy in `packaging/`)
- Desktop entry copy: `packaging/cropvideo.desktop`; Files script copies: `packaging/Crop Image`, `packaging/Crop Video`
- Menu entry: `~/.local/share/applications/cropvideo.desktop`
- Icon: `~/.local/share/icons/hicolor/scalable/apps/cropvideo.svg`
- Right-click: Files > Scripts > **Crop** > **Crop Image** / **Crop Video**
- Tests: `QT_QPA_PLATFORM=offscreen ./venv/bin/python -m pytest tests`

## Keys
| Key | Action |
|---|---|
| Left / Right, PageUp / PageDown | previous / next video in the folder (Files sort order) |
| Home / End | first / last video |
| C | enter / leave crop mode; dragging on the frame also starts a crop |
| Shift + drag | square crop |
| Enter | apply crop (snapped to even pixels) |
| Esc | cancel crop |
| R | rotate clockwise |
| Shift+R or L | rotate counter-clockwise |
| H | flip horizontal |
| mouse wheel | zoom around the pointer (10% to 3200%) |
| + / - | zoom in / out |
| 0 or F | fit to window |
| middle-drag, or Space + drag | pan when zoomed |
| Space tap | play / pause |
| P or K | play / pause |
| . | 1 frame forward |
| , | 1 frame back |
| [ | mark current frame as In (defaults to start) |
| ] | mark current frame as Out (defaults to end) |
| X (or Shift+[ / Shift+]) | clear In/Out trim |
| Ctrl+S | save, overwriting the original video |
| Ctrl+Shift+S | Save As |
| Delete | move the video to the Trash |
| Ctrl+O | open another video |
| Ctrl+Q / Ctrl+W | close |

## Saving
Edits (crop, rotate, flip, and optional In/Out trim) are previewed on the current frame and applied on save.
The video is re-encoded with `h264_nvenc -preset p7 -tune hq -cq 18` (falls back to libx264;
VP9 for .webm; HEVC for 10-bit sources). Untrimmed saves copy audio bit-identically;
trimmed saves trim and re-encode audio to AAC (Opus for .webm) so start and end align cleanly.
Rotation metadata is baked into the pixels. The result is written to a temp file,
verified with ffprobe (dimensions, frame count, audio, no leftover rotation), copied
next to the target, verified again, and swapped in atomically.
Temp files: the standard system temp folder (`$TMPDIR`, or `/tmp` if it is unset), in a
`cropvideo/` subfolder. Set `CROPVIDEO_TMPDIR` to use a different folder, for example on a
larger drive when the system temp folder is on a small disk; if that folder can't be used,
the system temp folder is used instead.
Tests: `CROPVIDEO_TEST_DIR` chooses where the test clips are generated (default `$TMPDIR/_cropvideo_test`),
and `CROPVIDEO_TMCD_SAMPLE` can point the timecode tests at a real clip with a `tmcd` track
(by default they synthesise one).
Preview playback is silent.
