"""traces.find_traces(): list AI traces in a file without changing it."""
import os
import shutil
import struct
import sys
import types
from pathlib import Path

import pytest
from conftest import FIXTURES, HAS_FFMPEG, make_jpeg, make_mp4, make_png, seg

from strip_metadata import traces, watermark
from strip_metadata.core import C2PA_UUID

XMP_HEAD = b"http://ns.adobe.com/xap/1.0/\0"


@pytest.fixture
def no_lib(monkeypatch):
    monkeypatch.setattr(watermark, "available", lambda: False)


def jpeg_with(path: Path, *segments: bytes) -> Path:
    d = (FIXTURES / "base.jpg").read_bytes()
    app0_end = 2 + 2 + struct.unpack(">H", d[4:6])[0] if d[2:4] == b"\xff\xe0" else 2
    path.write_bytes(d[:app0_end] + b"".join(segments) + d[app0_end:])
    return path


def xmp_jpeg(path: Path, body: bytes) -> Path:
    return jpeg_with(path, seg(0xE1, XMP_HEAD + b"<x:xmpmeta>" + body + b"</x:xmpmeta>"))


def webp_with(path: Path, fourcc: bytes, payload: bytes) -> Path:
    d = (FIXTURES / "base.webp").read_bytes()
    chunk = fourcc + struct.pack("<I", len(payload)) + payload + (b"\0" if len(payload) & 1 else b"")
    nb = b"WEBP" + d[12:] + chunk
    path.write_bytes(b"RIFF" + struct.pack("<I", len(nb)) + nb)
    return path


def test_jpeg_with_c2pa(tmp_path, no_lib):
    assert traces.find_traces(make_jpeg(tmp_path / "a.jpg")) == ["內容憑證（C2PA）"]


def test_png_with_openai_c2pa_and_workflow(tmp_path, no_lib):
    assert traces.find_traces(make_png(tmp_path / "a.png")) == ["內容憑證（C2PA）：OpenAI",
                                                                 "AI 工作流程（ComfyUI 等）"]


def test_jpeg_c2pa_vendor_lookup(tmp_path, no_lib):
    p = jpeg_with(tmp_path / "a.jpg", seg(0xEB, b"JP\0\x01jumb c2pa Adobe Firefly"))
    assert traces.find_traces(p) == ["內容憑證（C2PA）：Adobe"]


def test_webp_c2pa_chunk(tmp_path, no_lib):
    p = webp_with(tmp_path / "a.webp", b"C2PA", b"jumb c2pa Google Gemini")
    assert traces.find_traces(p) == ["內容憑證（C2PA）：Google"]


def test_xmp_trained_algorithmic_media(tmp_path, no_lib):
    p = xmp_jpeg(tmp_path / "a.jpg", b'Iptc4xmpExt:DigitalSourceType="http://cv.iptc.org/newscodes/'
                                     b'digitalsourcetype/trainedAlgorithmicMedia"')
    assert traces.find_traces(p) == ["標記為 AI 生成"]


def test_xmp_composite_with_trained_algorithmic_media(tmp_path, no_lib):
    p = xmp_jpeg(tmp_path / "a.jpg", b"digitalsourcetype/compositeWithTrainedAlgorithmicMedia")
    result = traces.find_traces(p)
    assert "標記為 AI 修改過" in result and "標記為 AI 生成" not in result


def test_webp_xmp_aigc(tmp_path, no_lib):
    p = webp_with(tmp_path / "a.webp", b"XMP ", b"<x:xmpmeta>AIGC Label=1</x:xmpmeta>")
    assert traces.find_traces(p) == ["AIGC 標示"]


def test_png_itxt_source_type(tmp_path, no_lib):
    from conftest import png_chunk

    d = (FIXTURES / "base.png").read_bytes()
    chunk = png_chunk(b"iTXt", b"XML:com.adobe.xmp\0\0\0\0\0<x>trainedAlgorithmicMedia</x>")
    p = tmp_path / "a.png"
    p.write_bytes(d[:33] + chunk + d[33:])
    assert traces.find_traces(p) == ["標記為 AI 生成"]


@pytest.mark.parametrize("name", ["base.jpg", "base.png", "base.webp"])
def test_plain_fixtures_have_no_traces(name, no_lib):
    assert traces.find_traces(FIXTURES / name) == []


def test_plain_xmp_is_not_a_trace(tmp_path, no_lib):
    assert traces.find_traces(xmp_jpeg(tmp_path / "a.jpg", b"SECRET GPS Adobe Photoshop")) == []


@pytest.mark.parametrize("data", [b"", b"\xff\xd8\xff\xeb\x00", b"garbage" * 10, b"\xff\xd8\xff"])
def test_garbage_returns_empty(tmp_path, no_lib, data):
    p = tmp_path / "bad.jpg"
    p.write_bytes(data)
    assert traces.find_traces(p) == []


def test_missing_file_returns_empty(tmp_path, no_lib):
    assert traces.find_traces(tmp_path / "nope.png") == []


def test_file_is_not_modified(tmp_path):
    p = make_png(tmp_path / "a.png")
    os.utime(p, (1_600_000_000, 1_600_000_000))
    before, mtime = p.read_bytes(), p.stat().st_mtime_ns
    traces.find_traces(p)
    traces.find_traces(p, deep=True)
    assert p.read_bytes() == before and p.stat().st_mtime_ns == mtime


@pytest.mark.skipif(not HAS_FFMPEG, reason="needs ffmpeg")
def test_mp4(tmp_path, no_lib):
    p = make_mp4(tmp_path / "clip.mp4")
    assert traces.find_traces(p) == []
    q = tmp_path / "c2pa.mp4"
    shutil.copyfile(p, q)
    payload = C2PA_UUID + b"\0\0\0\0manifest\0jumb c2pa OpenAI Sora"
    q.write_bytes(q.read_bytes() + struct.pack(">I", 8 + len(payload)) + b"uuid" + payload)
    assert traces.find_traces(q) == ["內容憑證（C2PA）"]


def _fake_lib(monkeypatch, identify):
    monkeypatch.setattr(watermark, "available", lambda: True)
    monkeypatch.setitem(sys.modules, "remove_ai_watermarks", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "remove_ai_watermarks.identify", types.SimpleNamespace(identify=identify))


@pytest.mark.parametrize("deep", [False, True])
def test_library_labels_are_appended(tmp_path, monkeypatch, deep):
    calls = []

    def identify(path, check_visible, check_invisible):
        calls.append((Path(path), check_visible, check_invisible))
        return types.SimpleNamespace(platform="Google Gemini", watermarks=["Gemini sparkle"])

    _fake_lib(monkeypatch, identify)
    p = make_jpeg(tmp_path / "a.jpg")
    # Without `deep` the library's mark list only restates the metadata found above, so it is left out.
    assert traces.find_traces(p, deep=deep) == ["內容憑證（C2PA）", "可能來源：Google Gemini",
                                                *(["偵測到：Gemini sparkle"] if deep else [])]
    assert calls == [(p, deep, False)]


def test_library_failure_is_skipped(tmp_path, monkeypatch):
    def identify(*a, **k):
        raise RuntimeError("boom")

    _fake_lib(monkeypatch, identify)
    assert traces.find_traces(make_png(tmp_path / "a.png"), deep=True) == ["內容憑證（C2PA）：OpenAI",
                                                                           "AI 工作流程（ComfyUI 等）"]
