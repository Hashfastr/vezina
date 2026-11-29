import io

import av
import pytest
from PIL import Image

from vezina.teamgifs import convert, rehost


def gif(frames=3, size=(40, 30)) -> bytes:
    images = [Image.new("RGB", size, (i * 60, 20, 200)) for i in range(frames)]
    out = io.BytesIO()
    images[0].save(out, "GIF", save_all=True, append_images=images[1:], duration=80, loop=0)
    return out.getvalue()


def webp(frames=4, size=(50, 50), duration=100) -> bytes:
    images = [Image.new("RGBA", size, (200, i * 50 % 256, 0, 128)) for i in range(frames)]
    out = io.BytesIO()
    images[0].save(out, "WEBP", save_all=True, append_images=images[1:], duration=duration)
    return out.getvalue()


def durations(image: Image.Image) -> list[int]:
    result = []
    for i in range(frames(image)):
        image.seek(i)
        result.append(image.info["duration"])
    return result


def mp4(seconds=1.0, fps=30, size=(640, 360)) -> bytes:
    out = io.BytesIO()
    with av.open(out, "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=fps)
        stream.width, stream.height, stream.pix_fmt = size[0], size[1], "yuv420p"
        for i in range(int(seconds * fps)):
            frame = av.VideoFrame.from_image(Image.new("RGB", size, (i * 8 % 256, 90, 30)))
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return out.getvalue()


def decoded(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def frames(image: Image.Image) -> int:
    return getattr(image, "n_frames", 1)


def test_gif_and_png_are_kept():
    data = gif()
    assert convert.to_postable(data, ".gif") == (data, ".gif")
    png = io.BytesIO()
    Image.new("RGB", (10, 10)).save(png, "PNG")
    assert convert.to_postable(png.getvalue(), ".png") == (png.getvalue(), ".png")


def test_mp4_becomes_a_scaled_gif():
    data = mp4(seconds=1.0)
    assert rehost.media_extension(data) == ".mp4"
    out, ext = convert.to_postable(data, ".mp4")
    image = decoded(out)
    assert ext == ".gif" and image.format == "GIF"
    assert max(image.size) == convert.MAX_SIDE and image.size == (480, 270)
    assert 1 < frames(image) <= convert.MAX_FPS  # one second sampled at MAX_FPS


def test_mp4_is_cut_at_max_seconds(monkeypatch):
    monkeypatch.setattr(convert, "MAX_SECONDS", 0.5)
    out, _ = convert.to_postable(mp4(seconds=2.0, size=(64, 48)), ".mp4")
    assert frames(decoded(out)) <= round(0.5 * convert.MAX_FPS) + 1


def test_webp_becomes_a_gif():
    out, ext = convert.to_postable(webp(), ".webp")
    image = decoded(out)
    assert ext == ".gif" and frames(image) == 4


def test_fast_animation_is_sampled_at_max_fps_keeping_its_length():
    # 30 frames of 20 ms (50 fps, 600 ms): at most one frame per 1/MAX_FPS s
    out, _ = convert.to_postable(webp(frames=30, duration=20), ".webp")
    image = decoded(out)
    assert frames(image) <= round(0.6 * convert.MAX_FPS) + 1
    assert sum(durations(image)) == 600  # skipped frames' time goes to the kept ones


def test_long_animation_is_cut_at_max_seconds(monkeypatch):
    monkeypatch.setattr(convert, "MAX_SECONDS", 1)
    out, _ = convert.to_postable(webp(frames=20, duration=100), ".webp")
    image = decoded(out)
    assert frames(image) == 10 and sum(durations(image)) == 1000


def test_frames_are_scaled_as_they_are_decoded(monkeypatch):
    seen = []
    fit = convert._fit
    monkeypatch.setattr(convert, "_fit", lambda f, side: seen.append(f.size) or fit(f, side))
    out, _ = convert.to_postable(webp(frames=3, size=(1200, 600)), ".webp")
    assert decoded(out).size == (480, 240)
    # decoding scales each frame once; encoding then only sees small frames
    assert seen[:3] == [(1200, 600)] * 3 and set(seen[3:]) == {(480, 240)}


def test_animation_over_the_pixel_budget_is_refused_before_decoding(monkeypatch):
    monkeypatch.setattr(convert, "MAX_TOTAL_PIXELS", 50 * 50 * 3)
    monkeypatch.setattr(convert, "_frames", lambda image: pytest.fail("decoded"))
    for data, ext in ((webp(frames=4), ".webp"), (gif(frames=4, size=(50, 50)), ".gif")):
        with pytest.raises(rehost.NotMedia, match="too large"):
            convert.to_postable(data, ext)


def test_kept_gif_with_a_truncated_last_frame_is_refused():
    data = gif(frames=5, size=(64, 64))
    with pytest.raises(rehost.NotMedia):
        convert.to_postable(data[:-30], ".gif")


def test_video_stops_after_the_decoded_pixel_budget(monkeypatch):
    monkeypatch.setattr(convert, "MAX_VIDEO_PIXELS", 64 * 48 * 5)
    out, _ = convert.to_postable(mp4(seconds=2.0, size=(64, 48)), ".mp4")
    assert frames(decoded(out)) <= 3  # 5 frames decoded at 30 fps, sampled at 15


def test_oversized_gif_is_scaled_down(monkeypatch):
    data = gif(frames=2, size=(900, 600))
    monkeypatch.setattr(convert, "MAX_BYTES", len(data) - 1)
    out, ext = convert.to_postable(data, ".gif")
    assert ext == ".gif" and max(decoded(out).size) <= convert.MAX_SIDE


def test_gif_that_cannot_fit_is_refused(monkeypatch):
    monkeypatch.setattr(convert, "MAX_BYTES", 10)
    with pytest.raises(rehost.NotMedia, match="too large"):
        convert.to_postable(mp4(seconds=0.2, size=(64, 48)), ".mp4")


@pytest.mark.parametrize(
    ("data", "ext"),
    [
        (b"GIF89a" + b"\x00" * 40, ".gif"),  # only the header
        (gif()[:60], ".gif"),  # cut short
        (b"\x89PNG\r\n\x1a\n" + b"junk", ".png"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 junk", ".webp"),
        (b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64, ".mp4"),
    ],
)
def test_fake_or_damaged_files_are_refused(data, ext):
    with pytest.raises(rehost.NotMedia):
        convert.to_postable(data, ext)


def test_huge_dimensions_are_refused_before_decoding(monkeypatch):
    monkeypatch.setattr(convert, "MAX_PIXELS", 100)
    with pytest.raises(rehost.NotMedia, match="too large"):
        convert.to_postable(gif(size=(20, 20)), ".gif")
    with pytest.raises(rehost.NotMedia, match="too large"):
        convert.to_postable(mp4(seconds=0.1, size=(64, 48)), ".mp4")


def test_unknown_kind_is_refused():
    with pytest.raises(rehost.NotMedia):
        convert.to_postable(b"x", ".heic")


def growing_gif(width: int, height: int) -> bytes:
    """A GIF whose header says 1x1 and whose second frame claims width x height
    (Pillow grows the canvas when it seeks there; its pixel data is 1x1)."""
    header = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00"
    pixel = b"\x02\x02\x44\x01\x00"  # LZW data of one pixel

    def frame(w: int, h: int) -> bytes:
        return b"," + bytes(4) + w.to_bytes(2, "little") + h.to_bytes(2, "little") + b"\x00"

    return header + frame(1, 1) + pixel + frame(width, height) + pixel + b";"


def test_gif_frame_growing_past_the_header_size_is_refused_before_decoding(monkeypatch):
    data = growing_gif(5000, 5000)  # 25M pixels > MAX_PIXELS; the header says 1x1
    loaded = []
    load = Image.Image.load
    monkeypatch.setattr(Image.Image, "load", lambda self: (loaded.append(self.size), load(self))[1])
    with pytest.raises(rehost.NotMedia, match="too large"):
        convert.to_postable(data, ".gif")
    assert (5000, 5000) not in loaded


def test_gif_frames_growing_past_the_total_budget_are_refused(monkeypatch):
    monkeypatch.setattr(convert, "MAX_TOTAL_PIXELS", 500)
    with pytest.raises(rehost.NotMedia, match="animation is too large"):
        convert.to_postable(growing_gif(30, 30), ".gif")
