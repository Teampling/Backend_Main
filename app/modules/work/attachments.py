"""Private work uploads. No public paths or browser-executable inline documents."""
import re
import struct
import unicodedata
import zlib
from io import BytesIO
from urllib.parse import quote

from fastapi import Request, Response
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.exceptions import AppError

MAX_BYTES = 10 * 1024 * 1024
MAX_BODY = MAX_BYTES + 64 * 1024
MULTIPART = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}}
}}}}}


def dimensions(width, height):
    return 0 < width <= 16384 and 0 < height <= 16384 and width * height <= 24_000_000


def png(data: bytes) -> bool:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    pixels = False
    while offset + 12 <= len(data):
        length, tag = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + length
        if end + 4 > len(data) or zlib.crc32(data[offset + 4:end]) != int.from_bytes(data[end:end + 4]):
            return False
        if offset == 8:
            if tag != b"IHDR" or length != 13 or not dimensions(*struct.unpack_from(">II", data, 16)):
                return False
        elif tag == b"IDAT":
            pixels |= length > 0
        elif tag == b"IEND":
            return pixels and length == 0 and end + 4 == len(data)
        elif tag in (b"IHDR", b"acTL"):
            return False
        offset = end + 4
    return False


def jpeg(data: bytes) -> bool:
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return False
    offset = 2
    sized = False
    while offset + 4 <= len(data) and data[offset] == 255:
        marker = data[offset + 1]
        size = int.from_bytes(data[offset + 2:offset + 4])
        if size < 2 or offset + 2 + size > len(data):
            return False
        if marker in (0xC0, 0xC1, 0xC2):
            if size < 8 or not dimensions(*struct.unpack_from(">HH", data, offset + 5)):
                return False
            sized = True
        if marker == 0xDA:
            return sized and offset + size + 4 < len(data)
        offset += size + 2
    return False


def webp(data: bytes) -> bool:
    if (data[:4] != b"RIFF" or data[8:12] != b"WEBP" or
            int.from_bytes(data[4:8], "little") + 8 != len(data)):
        return False
    offset = 12
    while offset + 8 <= len(data):
        tag, length = struct.unpack_from("<4sI", data, offset)
        start = offset + 8
        offset = start + length + length % 2
        if offset > len(data):
            return False
        if tag == b"VP8X" and length == 10:
            if data[start] & 2 or not dimensions(int.from_bytes(data[start + 4:start + 7], "little") + 1,
                                                 int.from_bytes(data[start + 7:start + 10], "little") + 1):
                return False
        if tag == b"VP8 " and length > 10 and data[start + 3:start + 6] == b"\x9d\x01\x2a":
            return dimensions(*struct.unpack_from("<HH", data, start + 6))
        if tag == b"VP8L" and length > 5 and data[start] == 0x2F:
            bits = int.from_bytes(data[start + 1:start + 5], "little")
            return dimensions((bits & 16383) + 1, ((bits >> 14) & 16383) + 1)
    return False


# Reject encrypted and object-stream PDFs rather than inspect opaque dictionaries.
UNSAFE_PDF = re.compile(
    rb"/(?:JS|JavaScript|AA|OpenAction|Launch|EmbeddedFile|Filespec|FileAttachment|AcroForm|XFA|"
    rb"RichMedia|Movie|Sound|Rendition|SubmitForm|ImportData|GoToR|GoToE|URI|Encrypt|ObjStm|3D)"
    rb"(?=[\x00\s()<>\[\]{}/%]|$)|<script|<html|<svg", re.I,
)


def pdf(data: bytes) -> bool:
    if not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[\r\n]", data) or not data.rstrip().endswith(b"%%EOF"):
        return False
    decoded = re.sub(rb"#([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), data)
    return (b"/Catalog" in decoded and b"/Page" in decoded and b"startxref" in data
            and b"endobj" in data and not UNSAFE_PDF.search(decoded))


FORMATS = {
    "image/png": (("png",), png), "image/jpeg": (("jpg", "jpeg"), jpeg),
    "image/webp": (("webp",), webp), "application/pdf": (("pdf",), pdf),
}
IMAGE_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


async def read_upload(request: Request, *, images_only: bool = False) -> tuple[str, str, bytes]:
    # Bound the actual multipart stream (including chunked transfers) before spooling.
    total = 0

    async def limited():
        nonlocal total
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_BODY:
                raise MultiPartException("upload too large")
            yield chunk

    if request.headers.get("content-type", "").split(";")[0].lower() != "multipart/form-data":
        raise AppError.bad_request("multipart/form-data 형식이 필요해요.")
    try:
        form = await MultiPartParser(request.headers, limited(), max_files=1, max_fields=0).parse()
    except (MultiPartException, ValueError) as exc:
        if total > MAX_BODY:
            raise AppError(413, "FILE_TOO_LARGE", "최대 10MiB까지 첨부할 수 있어요.") from exc
        raise AppError.bad_request("올바른 파일을 첨부해 주세요.") from exc
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise AppError.bad_request("파일이 필요해요.")
        filename = (file.filename or "").strip()
        mime = file.content_type or ""
        data = await file.read(MAX_BYTES + 1)
    finally:
        await form.close()
    if len(data) > MAX_BYTES:
        raise AppError(413, "FILE_TOO_LARGE", "최대 10MiB까지 첨부할 수 있어요.")
    if not 1 <= len(filename) <= 180 or any(c in "/\\" or unicodedata.category(c)[0] == "C" for c in filename):
        raise AppError.bad_request("파일 이름을 확인해 주세요.")
    allowed = IMAGE_FORMATS if images_only else FORMATS
    if (mime not in allowed or filename.rpartition(".")[2].lower() not in FORMATS[mime][0]
            or not await run_in_threadpool(FORMATS[mime][1], data)):
        message = "PNG, JPEG, WebP 이미지가 필요해요." if images_only else "PNG, JPEG, WebP 이미지 또는 정적 PDF가 필요해요."
        raise AppError(415, "UNSUPPORTED_FILE", message)
    return filename, mime, data


THUMBNAIL_MAX_BYTES = 120_000


def make_thumbnail(mime: str, data: bytes) -> bytes | None:
    return render_image(mime, data, edges=(512, 384, 256, 128), max_bytes=THUMBNAIL_MAX_BYTES)


def render_image(mime: str, data: bytes, *, edges: tuple[int, ...], max_bytes: int) -> bytes | None:
    """Decode a static image and return only a bounded, metadata-free JPEG."""
    image_format = IMAGE_FORMATS.get(mime)
    if image_format is None or len(data) > MAX_BYTES or not FORMATS[mime][1](data):
        return None

    try:
        with Image.open(BytesIO(data), formats=[image_format]) as image:
            if not dimensions(*image.size) or getattr(image, "is_animated", False):
                return None
            image.thumbnail((edges[0], edges[0]), Image.Resampling.LANCZOS)
            oriented = ImageOps.exif_transpose(image).convert("RGBA")
            background = Image.new("RGB", oriented.size, "white")
            background.paste(oriented, mask=oriented.getchannel("A"))
        for edge in edges:
            background.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            output = BytesIO()
            background.save(output, format="JPEG", quality=80)
            if output.tell() <= max_bytes:
                return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    return None


def private_response(filename: str, mime: str, data: bytes) -> Response:
    disposition = "inline" if mime.startswith("image/") else "attachment"
    return Response(data, media_type=mime, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
    })
