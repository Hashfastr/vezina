"""Check a proposed team GIF really is one, and turn it into something an embed shows.

`rehost.media_extension` only reads the leading bytes; here the whole file is
decoded, so a file that merely starts like a GIF (or a corrupt or oversized
one) is refused before moderators ever see it. Discord embed images can't be
video, so MP4s are converted to GIF (PyAV decodes them); WebP is converted
too, since not every Discord client animates it. GIF and PNG are kept as they
are unless over rehost.MAX_BYTES. Converted GIFs are scaled to fit MAX_SIDE,
sampled at MAX_FPS and cut at MAX_SECONDS, and scaled down further if they'd
still be over rehost.MAX_BYTES.

Pure and CPU-bound: run it in a thread.
"""

from __future__ import annotations

import io
from collections.abc import Iterator

import av
from av.error import FFmpegError
from PIL import Image, ImageSequence

from vezina.teamgifs.rehost import MAX_BYTES, NotMedia

MAX_SIDE = 480  # px, longest side of a converted GIF
SMALLER_SIDES = (480, 360, 270, 200)  # tried in turn until the GIF fits MAX_BYTES
MAX_FPS = 15
MAX_SECONDS = 12
MAX_FRAMES = 1000  # in a kept GIF/PNG or a WebP: more is refused, not truncated
MAX_PIXELS = 4096 * 4096  # per frame, before decoding (decompression bombs)
MIN_FRAME_MS = 20  # browsers slow anything shorter down to 100 ms


def to_postable(data: bytes, ext: str) -> tuple[bytes, str]:
    """(bytes, extension) to store for a file `rehost.media_extension` called
    `ext`: GIF/PNG verified and kept (re-encoded smaller if over MAX_BYTES),
    WebP and MP4 converted to GIF.
    Raises NotMedia if the file doesn't decode or can't be made small enough."""
    if ext in (".gif", ".png"):
        _verify_image(data)
        if len(data) <= MAX_BYTES:
            return data, ext
        frames, durations = _image_frames(data)  # too big to post: scale it down
    elif ext == ".webp":
        frames, durations = _image_frames(data)
    elif ext == ".mp4":
        frames, durations = _video_frames(data)
    else:
        raise NotMedia(f"can't use {ext} files")
    return _encode_gif(frames, durations), ".gif"


def _open_image(data: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise NotMedia("that file doesn't open as an image") from exc
    width, height = image.size
    if width < 1 or height < 1 or width * height > MAX_PIXELS:
        raise NotMedia("that image is too large")
    if getattr(image, "n_frames", 1) > MAX_FRAMES:
        raise NotMedia("that animation has too many frames")
    return image


def _frames(image: Image.Image) -> Iterator[Image.Image]:
    """Every frame, fully decoded (a truncated or corrupt file raises NotMedia)."""
    try:
        for frame in ImageSequence.Iterator(image):
            frame.load()
            yield frame
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise NotMedia("that file is damaged") from exc


def _verify_image(data: bytes) -> None:
    for _ in _frames(_open_image(data)):
        pass


def _image_frames(data: bytes) -> tuple[list[Image.Image], list[int]]:
    """RGBA frames and their durations (ms) of a still or animated image."""
    image = _open_image(data)
    frames, durations = [], []
    for frame in _frames(image):
        frames.append(frame.convert("RGBA"))
        durations.append(max(MIN_FRAME_MS, int(frame.info.get("duration") or 100)))
    return frames, durations


def _video_frames(data: bytes) -> tuple[list[Image.Image], list[int]]:
    """Frames of a video sampled at MAX_FPS, up to MAX_SECONDS."""
    step = 1 / MAX_FPS
    frames: list[Image.Image] = []
    try:
        with av.open(io.BytesIO(data), mode="r") as container:
            if not container.streams.video:
                raise NotMedia("that video has no picture")
            stream = container.streams.video[0]
            if stream.width * stream.height > MAX_PIXELS:
                raise NotMedia("that video is too large")
            due = 0.0
            for index, frame in enumerate(container.decode(stream)):
                at = frame.time if frame.time is not None else index * step
                if at > MAX_SECONDS:
                    break
                if at + 1e-6 >= due:
                    frames.append(frame.to_image())
                    due += step
    except FFmpegError as exc:
        raise NotMedia("that video doesn't play") from exc
    if not frames:
        raise NotMedia("that video has no frames")
    return frames, [round(1000 / MAX_FPS)] * len(frames)


def _fit(frame: Image.Image, side: int) -> Image.Image:
    scale = min(1.0, side / max(frame.size))
    if scale >= 1.0:
        return frame
    size = (max(1, round(frame.width * scale)), max(1, round(frame.height * scale)))
    return frame.resize(size, Image.Resampling.LANCZOS)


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
        sized = [_palette(_fit(f, min(side, MAX_SIDE))) for f in frames]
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
