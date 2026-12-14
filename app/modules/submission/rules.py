import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, is_dataclass
from io import BytesIO
from urllib.parse import urlsplit
from zipfile import ZIP_STORED, ZipFile

FORMAT_MIME = {
    "pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "webp": "image/webp",
}
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_ZIP_FILES = 20


@dataclass(frozen=True)
class Review:
    request_id: str
    approval_id: str
    version: int | None
    attachment_id: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class Evidence:
    id: str
    kind: str
    owner: str
    latest_id: str
    latest_version: int | None = None
    attachment_id: str | None = None
    filename: str | None = None
    content_type: str | None = None
    size: int | None = None
    url: str | None = None
    review: Review | None = None


def fingerprint(*values) -> str:
    payload = [asdict(value) if is_dataclass(value) else value for value in values]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def safe_url(url: str | None) -> bool:
    if not url or len(url) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def evidence_issue(evidence: Evidence | None, condition: dict) -> str | None:
    if not evidence or (evidence.kind == "file" and evidence.size is None):
        return "missing"
    if evidence.id != evidence.latest_id:
        return "superseded"
    if evidence.kind == "file":
        name = evidence.filename or ""
        suffix = name.rpartition(".")[2].lower()
        required_format = condition.get("format")
        if (suffix not in FORMAT_MIME or FORMAT_MIME[suffix] != evidence.content_type
                or (required_format and suffix != required_format)):
            return "format"
        if condition.get("filename") and unicodedata.normalize("NFC", name) != condition["filename"]:
            return "filename"
        if not 0 < evidence.size <= (condition.get("max_bytes") or MAX_FILE_BYTES):
            return "size"
    elif not safe_url(evidence.url):
        return "link"
    review = evidence.review
    if not review or review.version != evidence.latest_version:
        return "review"
    if evidence.kind == "file" and review.attachment_id != evidence.attachment_id:
        return "review"
    if evidence.kind == "link" and review.url and review.url != evidence.url:
        return "review"
    return None


def zip_files(files: list[tuple[str, str, bytes]]) -> bytes:
    if not 0 < len(files) <= MAX_ZIP_FILES or sum(len(data) for _, _, data in files) > MAX_ZIP_BYTES:
        raise ValueError("ZIP limits exceeded")
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_STORED, allowZip64=False) as archive:
        for number, (filename, extension, data) in enumerate(files, 1):
            if extension not in FORMAT_MIME or not 0 < len(data) <= MAX_FILE_BYTES:
                raise ValueError("Invalid file")
            stem = unicodedata.normalize("NFC", filename).rpartition(".")[0]
            stem = re.sub(r"[^\w -]", "", stem)[:48].strip() or "file"
            archive.writestr(f"{number:02d}-{stem}.{extension}", data)
    return buffer.getvalue()
