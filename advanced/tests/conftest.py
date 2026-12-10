"""Cấu hình chung cho test bài nâng cao."""

from __future__ import annotations

import pytest


# ---------------------------------------------------------------------------
# Tác dụng: Chạy các test async bằng plugin anyio (có sẵn qua gói mcp), backend asyncio.
# Đầu vào: không có.
# Đầu ra: tên backend "asyncio".
# ---------------------------------------------------------------------------
@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"

