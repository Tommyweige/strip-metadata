"""Read-only check for AI traces in a photo or video: 內容憑證, AI markers, AI 工作流程, 可見浮水印.

Containers are walked the same way core.py walks them, but nothing is ever written.
The optional `remove-ai-watermarks` library (see watermark.py) adds its own findings when installed.
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

from . import core

C2PA = "內容憑證（C2PA）"
# Generator names looked up in C2PA bytes, case-insensitive; the first match wins.
C2PA_VENDORS: tuple[tuple[bytes, str], ...] = (
    (b"openai", "OpenAI"), (b"chatgpt", "OpenAI"), (b"dall", "OpenAI"),
    (b"gemini", "Google"), (b"imagen", "Google"), (b"veo", "Google"), (b"google", "Google"),
    (b"firefly", "Adobe"), (b"adobe", "Adobe"),
    (b"microsoft", "Microsoft"), (b"bing", "Microsoft"), (b"designer", "Microsoft"),
    (b"midjourney", "Midjourney"),
    (b"meta ai", "Meta"), (b"meta.com", "Meta"),
    (b"tiktok", "TikTok"),
    (b"samsung", "Samsung"),
)
AI_EDITED = "標記為 AI 修改過"
AI_MADE = "標記為 AI 生成"
AIGC = "AIGC 標示"
WORKFLOW = "AI 工作流程（ComfyUI 等）"
PNG_TEXT = (b"tEXt", b"zTXt", b"iTXt")


def find_traces(path: Path, deep: bool = False) -> list[str]:
    """Human-readable AI traces found in the file (Traditional Chinese), in a stable order, no duplicates.

    Never writes or modifies anything. Returns [] when nothing AI-related is found.
    With `deep`, the optional library also looks at the pixels for 可見浮水印 (slow).
    """
    path = Path(path)
    ext = path.suffix.lower()
    try:
        labels = _builtin(path, ext)
    except (OSError, struct.error, ValueError, IndexError):
        return []
    labels += _library(path, ext, deep)
    return list(dict.fromkeys(labels))


# ---------------------------------------------------------------- built-in
def _builtin(path: Path, ext: str) -> list[str]:
    if ext in core.VIDEO_EXT:
        return [C2PA] if ext in core.BMFF_EXT and "C2PA" in core.bmff_metadata(path) else []
    if ext in core.JPEG_EXT:
        c2pa, blocks, workflow = _jpeg_blocks(path.read_bytes())
    elif ext in core.PNG_EXT:
        c2pa, blocks, workflow = _png_blocks(path.read_bytes())
    elif ext in core.WEBP_EXT:
        c2pa, blocks, workflow = _webp_blocks(path.read_bytes())
    else:
        return []
    labels = []
    if c2pa:
        joined = b"".join(c2pa).lower()
        vendor = next((name for needle, name in C2PA_VENDORS if needle in joined), None)
        labels.append(f"{C2PA}：{vendor}" if vendor else C2PA)
    text = b"".join(blocks)
    if b"compositeWithTrainedAlgorithmicMedia" in text:
        labels.append(AI_EDITED)
    elif b"trainedAlgorithmicMedia" in text:
        labels.append(AI_MADE)
    if b"AIGC" in text:
        labels.append(AIGC)
    if workflow:
        labels.append(WORKFLOW)
    return labels


def _jpeg_blocks(data: bytes) -> tuple[list[bytes], list[bytes], bool]:
    """(C2PA payloads, XMP/IPTC/C2PA payloads, has workflow) from the segments before the scan."""
    c2pa, blocks = [], []
    if data[:2] != b"\xff\xd8":
        return c2pa, blocks, False
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0x01, *range(0xD0, 0xD8)):
            pos += 2
            continue
        if marker in (0xDA, 0xD9):
            break
        seg_len = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if seg_len < 2 or pos + 2 + seg_len > len(data):
            break
        payload = data[pos + 4:pos + 2 + seg_len]
        pos += 2 + seg_len
        if marker == 0xEB:
            c2pa.append(payload)
            blocks.append(payload)
        elif marker == 0xED or (marker == 0xE1 and not payload.startswith(b"Exif\0\0")):
            blocks.append(payload)
    return c2pa, blocks, False


def _png_text(ctype: bytes, body: bytes) -> bytes:
    """Text of a PNG text chunk, inflated when compressed (raw bytes if that fails)."""
    try:
        if ctype == b"zTXt":
            key, rest = body.split(b"\0", 1)
            return key + b"\0" + zlib.decompress(rest[1:])
        if ctype == b"iTXt":
            key, rest = body.split(b"\0", 1)
            if rest[:1] == b"\1":  # compression flag
                lang, tkey, text = rest[2:].split(b"\0", 2)
                return key + b"\0" + zlib.decompress(text)
    except (ValueError, zlib.error):
        pass
    return body


def _png_blocks(data: bytes) -> tuple[list[bytes], list[bytes], bool]:
    c2pa, blocks, workflow = [], [], False
    if not data.startswith(core.PNG_SIG):
        return c2pa, blocks, False
    pos = 8
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"caBX":
            c2pa.append(body)
            blocks.append(body)
        elif ctype in PNG_TEXT:
            workflow = workflow or core.is_workflow_chunk(ctype, body)
            blocks.append(_png_text(ctype, body))
        elif ctype == b"IEND":
            break
    return c2pa, blocks, workflow


def _webp_blocks(data: bytes) -> tuple[list[bytes], list[bytes], bool]:
    c2pa, blocks = [], []
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return c2pa, blocks, False
    pos = 12
    while pos + 8 <= len(data):
        fourcc = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = data[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
        if fourcc == b"C2PA":
            c2pa.append(body)
            blocks.append(body)
        elif fourcc == b"XMP ":
            blocks.append(body)
    return c2pa, blocks, False


# ---------------------------------------------------------------- optional library
def _library(path: Path, ext: str, deep: bool) -> list[str]:
    from . import watermark

    try:
        if not watermark.available():
            return []
        if ext in core.IMAGE_EXT:
            return _identify_image(path, deep)
        if ext in core.VIDEO_EXT and deep and watermark.video_available():
            try:
                return [f"可見浮水印：{m}" for m in watermark.remove_video(path, None)]
            except watermark.WatermarkError:
                return []
    except Exception:  # the library is optional; any failure just means no extra findings
        return []
    return []


def _identify_image(path: Path, deep: bool) -> list[str]:
    from . import watermark

    watermark._prepare_env()
    with watermark._lock:
        # `identify` lives in a submodule of the same name; the package does not re-export it.
        from remove_ai_watermarks.identify import identify

        report = identify(path, check_visible=deep, check_invisible=False)
    labels = []
    if getattr(report, "platform", None):
        labels.append(f"可能來源：{report.platform}")
    if deep:  # without the pixel check the list only restates the metadata the built-in scan reports
        labels += [f"偵測到：{w}" for w in getattr(report, "watermarks", None) or ()]
    return labels
