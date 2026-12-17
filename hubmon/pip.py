"""Play a video on the panel as a stored GFM1 animation, framed like a device.

The panel cannot stream full-screen video over USB -- 108.8 KiB per frame at
~780 KiB/s caps a live stream near 7 fps -- but it can play an animation held
in its own flash at up to 45 fps. The vendor's ``usb_send_gif.exe`` writes that
animation; this module builds the payload itself instead of going through a GIF,
because GFM1 stores raw big-endian RGB565 per frame (56-byte header, then a u16
delay and 108800 bytes per frame), so a GIF's 256-colour palette would only cost
quality.

The picture is a picture-in-picture layout: the clip fills four fifths of the
screen (256x136, centred) inside a static bezel drawn once and reused for every
frame -- screws, brushed rails and a camera label, so the panel reads as a small
monitor rather than a bare video rectangle.

    python -m hubmon.pip clip.mp4 --seconds 3 --fps 30
"""
from __future__ import annotations

import argparse
import os
import struct
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from . import transport

W, H = transport.W, transport.H
VID_W, VID_H = 256, 136                     # four fifths of 320x170, centred
VID_X, VID_Y = (W - VID_W) // 2, (H - VID_H) // 2
ROUND = 6                                   # video window corner radius
HEADER = struct.Struct("<4sHHHHI40s")        # magic, version, w, h, frames, bytes, name
MAX_FRAMES = 109                            # vendor reference for this panel
DEFAULT_TOOL = r"D:\佳点V1PRO\usb_send_gif.exe"

INK = (18, 21, 26)
INK_HI = (44, 50, 58)
INK_LO = (8, 9, 12)
LABEL = (104, 116, 128)
ACCENT = (86, 200, 255)
REC = (226, 74, 62)

TOOL_ENV = "HUBMON_GFM1_TOOL"
FFMPEG_ENV = "HUBMON_FFMPEG"
VENDOR_FFMPEG = r"D:\佳点V1PRO\imageio_ffmpeg\binaries\ffmpeg-win-x86_64-v7.1.exe"


def _font(size):
    for name in ("consola.ttf", "segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(os.path.join(os.environ["WINDIR"], "Fonts", name), size)
        except Exception:
            continue
    return ImageFont.load_default()


def _brushed(d, box, step=3):
    """Vertical brushed-metal stripes inside ``box``; static, drawn once."""
    x0, y0, x1, y1 = box
    for x in range(x0, x1, step):
        shade = 30 + ((x // step) * 7) % 9
        d.line([(x, y0), (x, y1)], fill=(shade, shade + 3, shade + 7))


def chrome():
    """The static bezel: drawn once, then reused under every video frame."""
    im = Image.new("RGB", (W, H), INK)
    d = ImageDraw.Draw(im)
    # panel bevel: light top edge, dark bottom edge, both inset by a pixel
    d.rectangle([0, 0, W - 1, H - 1], outline=INK_LO)
    d.line([(1, 1), (W - 2, 1)], fill=INK_HI)
    d.line([(1, 1), (1, H - 2)], fill=INK_HI)
    d.line([(1, H - 2), (W - 2, H - 2)], fill=INK_LO)
    d.line([(W - 2, 1), (W - 2, H - 2)], fill=INK_LO)

    # side rails and top/bottom bars get the brushed treatment
    _brushed(d, (3, 3, VID_X - 3, H - 4))
    _brushed(d, (VID_X + VID_W + 3, 3, W - 4, H - 4))
    _brushed(d, (VID_X - 3, 3, VID_X + VID_W + 3, VID_Y - 3))
    _brushed(d, (VID_X - 3, VID_Y + VID_H + 3, VID_X + VID_W + 3, H - 4))

    # screws in all four corners
    for cx, cy in ((10, 10), (W - 11, 10), (10, H - 11), (W - 11, H - 11)):
        d.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill=(26, 30, 36), outline=INK_LO)
        d.arc([cx - 4, cy - 4, cx + 4, cy + 4], 200, 340, fill=(96, 106, 118))
        d.line([(cx - 3, cy), (cx + 2, cy - 1)], fill=(12, 14, 18))

    # video window: recessed well with a highlight on the top-left lip
    d.rounded_rectangle([VID_X - 3, VID_Y - 3, VID_X + VID_W + 2, VID_Y + VID_H + 2],
                        radius=ROUND + 2, fill=INK_LO)
    d.rounded_rectangle([VID_X - 2, VID_Y - 2, VID_X + VID_W + 1, VID_Y + VID_H + 1],
                        radius=ROUND + 1, outline=(70, 80, 92))
    d.line([(VID_X - 1, VID_Y - 1), (VID_X + VID_W + 1, VID_Y - 1)], fill=(20, 24, 30))

    # left rail: camera label running up the strip
    rail = Image.new("RGB", (12, 74), INK)
    rd = ImageDraw.Draw(rail)
    rd.text((1, 0), "CAM 01", font=_font(9), fill=LABEL)
    im.paste(rail.rotate(90, expand=True), (6, VID_Y + 4))

    # status LEDs under the label
    for i, col in enumerate(((70, 200, 120), (230, 180, 70), (60, 70, 80))):
        y = VID_Y + 84 + i * 10
        d.ellipse([9, y, 13, y + 4], fill=col, outline=INK_LO)

    # right rail: accent tick column, like a level scale
    for i in range(9):
        y = VID_Y + 6 + i * 15
        wdt = 6 if i % 3 else 10
        d.line([(W - 10 - wdt, y), (W - 10, y)], fill=ACCENT if i % 3 == 0 else (62, 72, 84))

    # top bar: recording dot and clip tag
    d.ellipse([VID_X + VID_W - 46, 6, VID_X + VID_W - 40, 12], fill=REC)
    d.text((VID_X + VID_W - 35, 3), "REC", font=_font(9), fill=(210, 120, 112))
    d.text((VID_X + 2, 4), "PIP", font=_font(9), fill=ACCENT)

    # bottom bar: resolution on the left, frame rate on the right
    d.text((VID_X + 2, H - 14), "%dx%d" % (W, H), font=_font(9), fill=LABEL)
    return im


def _mask():
    m = Image.new("L", (VID_W, VID_H), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, VID_W - 1, VID_H - 1], radius=ROUND, fill=255)
    return m


def _ffmpeg():
    for cand in (os.environ.get(FFMPEG_ENV), "ffmpeg", VENDOR_FFMPEG):
        if not cand:
            continue
        if cand == "ffmpeg" or os.path.exists(cand):
            return cand
    raise SystemExit("ffmpeg not found; set %s" % FFMPEG_ENV)


def probe(path):
    """(width, height, duration_seconds); ffprobe sits next to ffmpeg."""
    ff = _ffmpeg()
    probe_ = os.path.join(os.path.dirname(ff), "ffprobe.exe") if os.path.dirname(ff) else "ffprobe"
    exe = probe_ if (os.path.exists(probe_) or not os.path.dirname(ff)) else "ffprobe"
    p = subprocess.run([exe, "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height:format=duration",
                        "-of", "csv=p=0", path],
                       capture_output=True, text=True, errors="replace")
    vals = [v for v in p.stdout.replace(",", "\n").split() if v]
    try:
        w, h = int(vals[0]), int(vals[1])
        dur = float(vals[2])
    except (IndexError, ValueError):
        raise SystemExit("cannot read video: %s" % path)
    return w, h, dur


def frames(path, fps, start=0.0, seconds=None, count=None):
    """Decode the clip into 256x136 RGB frames, filling and cropping to fit."""
    ff = _ffmpeg()
    vf = ("fps=%g,scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d"
          % (fps, VID_W, VID_H, VID_W, VID_H))
    cmd = [ff, "-v", "error"]
    if start:
        cmd += ["-ss", "%.3f" % start]
    if seconds:
        cmd += ["-t", "%.3f" % seconds]
    cmd += ["-i", path, "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    npx = VID_W * VID_H * 3
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while count is None or count:
            buf = p.stdout.read(npx)
            if len(buf) < npx:
                break
            yield Image.frombytes("RGB", (VID_W, VID_H), buf)
            if count is not None:
                count -= 1
    finally:
        p.stdout.close()
        p.terminate()
        p.wait()


def compose(clip_frame, base, mask):
    im = base.copy()
    im.paste(clip_frame, (VID_X, VID_Y), mask)
    return im


def build(items, delay_ms, name=b"hubmon"):
    """GFM1 blob: header, then a u16 delay and raw big-endian RGB565 per frame."""
    body = b"".join(struct.pack("<H", delay_ms) + px for px in items)
    head = HEADER.pack(b"GFM1", 1, W, H, len(items), HEADER.size + len(body), name[:40])
    return head + body


def encode(path, fps, start, seconds, max_frames):
    """Video file -> GFM1 payload bytes, with the bezel baked into every frame."""
    base, mask = chrome(), _mask()
    delay = int(round(1000.0 / fps))
    seen = 0
    frames_ = []
    for clip in frames(path, fps, start, seconds, max_frames):
        arr = np.asarray(compose(clip, base, mask))
        rgb565, _, _ = transport.to_rgb565_be(arr)
        frames_.append(rgb565)
        seen += 1
        if seen >= max_frames:
            break
    if not frames_:
        raise SystemExit("no frames decoded; check --start/--seconds and the file")
    return build(frames_, delay), seen


def send(blob, tool=None):
    tool = tool or os.environ.get(TOOL_ENV) or DEFAULT_TOOL
    if not os.path.exists(tool):
        raise SystemExit("usb_send_gif not found: %s (set %s)" % (tool, TOOL_ENV))
    fd, path = tempfile.mkstemp(suffix=".gfm1")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        p = subprocess.run([tool, "--send-payload", path], capture_output=True,
                           text=True, errors="replace")
        out = (p.stdout + p.stderr).strip()
        if p.returncode != 0:
            print(out)
            raise SystemExit("upload failed (exit %s)" % p.returncode)
        return out.splitlines()[-1].strip() if out else ""
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hubmon.pip",
                                 description="Upload a video as a 4/5-screen GFM1 animation")
    ap.add_argument("video")
    ap.add_argument("--fps", type=float, default=30, help="frames per second (max 45)")
    ap.add_argument("--start", type=float, default=0.0, help="start time in seconds")
    ap.add_argument("--seconds", type=float, default=None,
                    help="clip length; defaults to what max frames allow")
    ap.add_argument("--max-frames", type=int, default=MAX_FRAMES)
    ap.add_argument("--tool", default=None, help="path to usb_send_gif.exe")
    ap.add_argument("--dry-run", action="store_true", help="encode only, write the .gfm1")
    ap.add_argument("--out", default=None, help="where --dry-run writes the payload")
    args = ap.parse_args(argv)

    fps = max(1.0, min(45.0, args.fps))
    w, h, dur = probe(args.video)
    seconds = args.seconds
    if seconds is None:
        seconds = args.max_frames / fps
    print("source %dx%d %.2fs -> %dx%d window, %g fps, %.2fs, <=%d frames"
          % (w, h, dur, VID_W, VID_H, fps, seconds, args.max_frames))
    blob, count = encode(args.video, fps, args.start, seconds, args.max_frames)
    print("payload %d B, %d frames, %.2fs at %d ms/frame"
          % (len(blob), count, count / fps, int(round(1000 / fps))))
    if args.dry_run:
        out = args.out or os.path.join(tempfile.gettempdir(), "hubmon_pip.gfm1")
        with open(out, "wb") as f:
            f.write(blob)
        print("wrote", out)
        return 0
    msg = send(blob, args.tool)
    print("uploaded:", msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
