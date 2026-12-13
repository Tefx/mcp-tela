"""Bounded, deterministic audit history queries over the real store."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

from hypothesis import given, settings
from hypothesis import strategies as st
import pytest

from tela.core.models import (
    AuditLevel,
    ConnectionContext,
    EnforcementResult,
    EnforcementVerdict,
)
from tela.shell.audit import (
    audit_query_paginated,
    audit_write,
    build_audit_entry,
    clear_audit_entries,
    get_recent_audit_entries,
)


@pytest.fixture(autouse=True)
def _empty_history() -> Iterator[None]:
    clear_audit_entries()
    yield
    clear_audit_entries()


async def _seed_entries(count: int) -> list[str]:
    clear_audit_entries()
    connection = ConnectionContext(
        connection_id="c1",
        profile_id="dev",
        connected_at="2026-01-01T00:00:00Z",
    )
    allow = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
    names = [f"tool_{i:04d}" for i in range(count)]
    for name in names:
        entry = build_audit_entry(AuditLevel.L1, connection, name, "srv", allow).value
        assert entry is not None
        assert (await audit_write(entry)).is_ok
    return names


@pytest.mark.parametrize("requested", [None, 99_999])
def test_history_first_page_is_bounded_and_distinct_from_recent_summary(
    requested: int | None,
) -> None:
    async def exercise() -> None:
        names = await _seed_entries(250)
        page = (await audit_query_paginated(limit=requested)).value
        assert page is not None and page.has_more and page.next_cursor == "offset:100"
        assert [entry.tool_name for entry in page.entries] == names[:100]
        recent = get_recent_audit_entries(requested).value
        assert recent is not None
        assert [entry.tool_name for entry in recent] == names[-100:]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "cursor",
    ["", "offset:", "offset:-1", "offset:1_0", "offset:1e1", "offset:" + "9" * 100],
)
def test_history_rejects_malformed_cursor(cursor: str) -> None:
    result = asyncio.run(audit_query_paginated(cursor=cursor))
    assert result.error == "AUDIT_QUERY_ERROR: invalid cursor"


@given(limit=st.integers(min_value=-1_000, max_value=100_000))
@settings(max_examples=150)
def test_paginated_audit_limit_bounds_property(limit: int) -> None:
    async def exercise() -> None:
        names = await _seed_entries(300)
        result = await audit_query_paginated(limit=limit)
        page = result.value
        assert page is not None, result.error
        size = 100 if limit <= 0 else min(limit, 100)
        assert [entry.tool_name for entry in page.entries] == names[:size]
        assert page.has_more and page.next_cursor == f"offset:{size}"

    asyncio.run(exercise())


@given(page_size=st.integers(min_value=1, max_value=50))
@settings(max_examples=100)
def test_paginated_audit_cursor_determinism_property(page_size: int) -> None:
    async def exercise() -> None:
        names = await _seed_entries(200)
        seen: list[str] = []
        cursor = None
        for _ in range(200):
            first = (await audit_query_paginated(cursor=cursor, limit=page_size)).value
            second = (await audit_query_paginated(cursor=cursor, limit=page_size)).value
            assert first is not None and first == second
            seen.extend(entry.tool_name for entry in first.entries)
            assert first.has_more is (first.next_cursor is not None)
            cursor = first.next_cursor
            if cursor is None:
                break
        assert cursor is None and seen == names

    asyncio.run(exercise())
