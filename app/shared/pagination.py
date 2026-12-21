def page_window(page: int, size: int) -> tuple[int, int, int]:
    """Return the bounded one-based page, size and zero-based query offset."""
    page = max(page, 1)
    size = min(max(size, 1), 100)
    return page, size, (page - 1) * size
