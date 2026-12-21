import pytest


@pytest.mark.parametrize(("page", "size", "expected"), [
    (0, -1, (1, 1, 0)),
    (-1, 200, (1, 100, 0)),
    (3, 0, (3, 1, 2)),
    (4, 20, (4, 20, 60)),
    (2, 101, (2, 100, 100)),
])
def test_page_bounds_are_applied_before_calculating_offset(page, size, expected):
    from app.shared import pagination

    assert pagination.page_window(page, size) == expected
