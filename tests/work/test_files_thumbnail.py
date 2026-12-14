from io import BytesIO
from random import Random

from PIL import Image

from app.modules.work import attachments


def test_thumbnail_is_bounded_and_strips_original_metadata():
    original = Image.frombytes("RGB", (1000, 750), Random(1).randbytes(1000 * 750 * 3))
    stream = BytesIO()
    original.save(stream, "JPEG", quality=95, comment=b"private metadata")
    data = attachments.make_thumbnail("image/jpeg", stream.getvalue())
    assert 0 < len(data) <= 120_000
    with Image.open(BytesIO(data)) as thumbnail:
        assert thumbnail.format == "JPEG"
        assert max(thumbnail.size) <= 512
        assert "comment" not in thumbnail.info


def test_thumbnail_declines_invalid_or_unsupported_data():
    assert attachments.make_thumbnail("image/png", b"invalid") is None
    assert attachments.make_thumbnail("application/pdf", b"%PDF") is None
    assert attachments.MAX_BYTES == 10 * 1024 * 1024
