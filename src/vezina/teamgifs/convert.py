"""Check a proposed team GIF really is one, and turn it into something an embed shows.

`rehost.media_extension` only reads the leading bytes; here the whole file is
decoded, so a file that merely starts like a GIF (or a corrupt or oversized
one) is refused before moderators ever see it. Discord embed images can't be
video, so MP4s are converted to GIF (PyAV decodes them); WebP is converted
too, since not every Discord client animates it. GIF and PNG are kept as they
are unless over rehost.MAX_BYTES. Converted GIFs are scaled to fit MAX_SIDE,
sampled at MAX_FPS and cut at MAX_SECONDS, and scaled down further if they'd
still be over rehost.MAX_BYTES.

Memory and CPU stay bounded whatever the file: each frame is scaled to
MAX_SIDE as soon as it is decoded (only small frames are kept), images whose
width x height x frames exceeds MAX_TOTAL_PIXELS are refused before any frame
is decoded (and each frame's size is checked again before it is decoded: a GIF
frame can grow the canvas past the header's size), and a video stops being
decoded after MAX_VIDEO_PIXELS. A GIF/PNG that is kept as it is still has
every frame decoded, so a truncated or corrupt last frame is refused too.

Pure and CPU-bound: run it in a thread (one at a time, see cogs.team_gifs).
"""

from __future__ import annotations

import io
import math
from collections.abc import Iterator

import av
from av.error import FFmpegError
from PIL import Image, ImageSequence

from vezina.teamgifs.rehost import MAX_BYTES, NotMedia

MAX_SIDE = 480  # px, longest side of a converted GIF
SMALLER_SIDES = (MAX_SIDE, 360, 270, 200)  # tried in turn until the GIF fits MAX_BYTES
MAX_FPS = 15
MAX_SECONDS = 12
MAX_FRAMES = 1000  # in a kept GIF/PNG or a WebP: more is refused, not truncated
MAX_PIXELS = 4096 * 4096  # per frame, before decoding (decompression bombs)
MAX_TOTAL_PIXELS = 300_000_000  # width x height x frames of an image, before decoding
MAX_VIDEO_PIXELS = 1_600_000_000  # decoded from a video (~12 s of 1080p at 60 fps)
MIN_FRAME_MS = 20  # browsers slow anything shorter down to 100 ms


def to_postable(data: bytes, ext: str) -> tuple[bytes, str]:
    """(bytes, extension) to store for a file `rehost.media_extension` called
    `ext`: GIF/PNG verified and kept (re-encoded smaller if over MAX_BYTES),
    WebP and MP4 converted to GIF.
    Raises NotMedia if the file doesn't decode or can't be made small enough."""
    if ext in (".gif", ".png"):
        image = _open_image(data)
        if len(data) <= MAX_BYTES:
            for _ in _frames(image):  # every frame must decode: we keep all of them
                pass
            return data, ext
        frames, durations = _image_frames(image)  # too big to post: scale it down
    elif ext == ".webp":
        frames, durations = _image_frames(_open_image(data))
    elif ext == ".mp4":
        frames, durations = _video_frames(data)
    else:
        raise NotMedia(f"can't use {ext} files")
    return _encode_gif(frames, durations), ".gif"


def _open_image(data: bytes) -> Image.Image:
    """The image, its size and frame count checked (nothing decoded yet)."""
    try:
        image = Image.open(io.BytesIO(data))
        width, height = image.size
        count = getattr(image, "n_frames", 1)  # read from headers, not decoded
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise NotMedia("that file doesn't open as an image") from exc
    if width < 1 or height < 1 or width * height > MAX_PIXELS:
        raise NotMedia("that image is too large")
    if count > MAX_FRAMES:
        raise NotMedia("that animation has too many frames")
    if width * height * count > MAX_TOTAL_PIXELS:
        raise NotMedia("that animation is too large")
    return image


def _frames(image: Image.Image) -> Iterator[Image.Image]:
    """Every frame, fully decoded (a truncated or corrupt file raises NotMedia).

    A GIF frame may extend past the size in the header, and Pillow then grows
    the canvas when it seeks to that frame: so each frame's size is checked
    again (MAX_PIXELS, and MAX_TOTAL_PIXELS across frames) before it is decoded."""
    total = 0
    try:
        for frame in ImageSequence.Iterator(image):
            pixels = frame.width * frame.height
            total += pixels
            if pixels > MAX_PIXELS:
                raise NotMedia("that image is too large")
            if total > MAX_TOTAL_PIXELS:
                raise NotMedia("that animation is too large")
            frame.load()
            yield frame
    except Image.DecompressionBombError as exc:
        raise NotMedia("that image is too large") from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise NotMedia("that file is damaged") from exc


def _next_due(at: float, step: float) -> float:
    """The first sampling time after `at` on a grid of `step`: at most one
    frame is kept per step, however short or uneven the source frames are."""
    return (math.floor(at / step + 1e-6) + 1) * step


def _image_frames(image: Image.Image) -> tuple[list[Image.Image], list[int]]:
    """Frames (scaled to MAX_SIDE as they are decoded) and their durations (ms)
    of a still or animated image, sampled at MAX_FPS and cut at MAX_SECONDS.
    A skipped frame's time is added to the kept frame before it."""
    step, limit = 1000 / MAX_FPS, MAX_SECONDS * 1000
    frames: list[Image.Image] = []
    durations: list[int] = []
    at = due = 0.0
    for frame in _frames(image):
        if at >= limit:
            break
        duration = max(MIN_FRAME_MS, int(frame.info.get("duration") or 100))
        if frames and at + 1e-6 < due:
            durations[-1] += duration
        else:
            frames.append(_fit(frame.convert("RGBA"), MAX_SIDE))
            durations.append(duration)
            due = _next_due(at, step)
        at += duration
    return frames, durations


def _scaled_size(width: int, height: int, side: int) -> tuple[int, int]:
    """(width, height) fitting `side`, aspect kept, never enlarged."""
    scale = min(1.0, side / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def _video_frames(data: bytes) -> tuple[list[Image.Image], list[int]]:
    """Frames of a video sampled at MAX_FPS, up to MAX_SECONDS (or until
    MAX_VIDEO_PIXELS were decoded), each scaled to MAX_SIDE as it is decoded."""
    step = 1 / MAX_FPS
    frames: list[Image.Image] = []
    try:
        # only the MP4 demuxer: never let FFmpeg probe for another format
        with av.open(io.BytesIO(data), mode="r", format="mp4") as container:
            if not container.streams.video:
                raise NotMedia("that video has no picture")
            stream = container.streams.video[0]
            if stream.width * stream.height > MAX_PIXELS:
                raise NotMedia("that video is too large")
            due = 0.0
            decoded = 0
            for index, frame in enumerate(container.decode(stream)):
                pixels = frame.width * frame.height
                if pixels > MAX_PIXELS:
                    raise NotMedia("that video is too large")
                at = frame.time if frame.time is not None else index * step
                decoded += pixels
                if at > MAX_SECONDS or decoded > MAX_VIDEO_PIXELS:
                    break
                if at + 1e-6 >= due:
                    width, height = _scaled_size(frame.width, frame.height, MAX_SIDE)
                    frames.append(
                        frame.reformat(width=width, height=height, format="rgb24").to_image()
                    )
                    due = _next_due(at, step)
    except FFmpegError as exc:
        raise NotMedia("that video doesn't play") from exc
    if not frames:
        raise NotMedia("that video has no frames")
    return frames, [round(1000 / MAX_FPS)] * len(frames)


def _fit(frame: Image.Image, side: int) -> Image.Image:
    size = _scaled_size(frame.width, frame.height, side)
    if size == frame.size:
        return frame
    return frame.resize(size, Image.Resampling.LANCZOS, reducing_gap=2.0)


def _palette(frame: Image.Image) -> Image.Image:
    """A 256-colour frame; transparency is flattened onto black."""
    if frame.mode != "RGB":
        background = Image.new("RGB", frame.size)
        rgba = frame.convert("RGBA")
        background.paste(rgba, mask=rgba.getchannel("A"))
        frame = background
    return frame.quantize(colors=256, method=Image.Quantize.MEDIANCUT)


def _encode_gif(frames: list[Image.Image], durations: list[int]) -> bytes:
    for side in SMALLER_SIDES:
        sized = [_palette(_fit(f, side)) for f in frames]
        out = io.BytesIO()
        sized[0].save(
            out,
            format="GIF",
            save_all=True,
            append_images=sized[1:],
            duration=durations,
            loop=0,
            disposal=2,
        )
        if out.tell() <= MAX_BYTES:
            return out.getvalue()
    raise NotMedia("that GIF is too large even scaled down")
