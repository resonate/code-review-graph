"""How a reply says that it holds one page of a longer list.

A capped list already returns ``next_cursor`` (and ``offset`` after the first page). A
reader of the summary alone could not tell a first page from a whole list, nor that a
cursor exists. These helpers give every such reply the same three facts in both places:
the fields ``rows_total`` and ``rows_shown`` next to ``next_cursor``, and one summary
fragment naming all three. A whole list gets neither, so its reply is unchanged.

Query-side only: nothing here is read by a build.
"""

from __future__ import annotations

from typing import Any, Optional

__all__ = ["page_row_fields", "page_row_sentence", "paged_fields", "paged_sentence"]


def _partial(shown: int, total: Optional[int], offset: int, next_cursor: Optional[str]) -> bool:
    return bool(offset) or next_cursor is not None or (total is not None and shown < total)


def page_row_fields(
    shown: int, total: Optional[int], offset: int = 0, next_cursor: Optional[str] = None,
) -> dict[str, Any]:
    """``rows_total`` and ``rows_shown`` of a partial page; empty for a whole list.

    *total* is ``None`` when the list has no known length (a walk cut by a budget):
    ``rows_total`` is then null and ``rows_total_known`` false.
    """
    if not _partial(shown, total, offset, next_cursor):
        return {}
    fields: dict[str, Any] = {"rows_total": total, "rows_shown": shown}
    if total is None:
        fields["rows_total_known"] = False
    return fields


def page_row_sentence(
    shown: int, total: Optional[int], offset: int = 0, next_cursor: Optional[str] = None,
) -> str:
    """The summary fragment of a partial page, naming the three fields; empty for a whole list."""
    if not _partial(shown, total, offset, next_cursor):
        return ""
    if total is None:
        count = f"rows_shown={shown}, rows_total is not known (the walk stopped at its budget)"
    else:
        count = f"rows_shown={shown} of rows_total={total}"
    if offset:
        count += f" from offset {offset}"
    if next_cursor is not None:
        return f" [{count}; pass next_cursor as cursor for the next page]"
    if total is not None and offset + shown < total:
        return f" [{count}; no next_cursor: raise max_results to read more]"
    return f" [{count}; last page, no next_cursor]"


def paged_fields(page: Any) -> dict[str, Any]:
    """:func:`page_row_fields` of a ``paging.Page``."""
    return page_row_fields(len(page.items), page.total, page.offset, page.next_cursor)


def paged_sentence(page: Any) -> str:
    """:func:`page_row_sentence` of a ``paging.Page``."""
    return page_row_sentence(len(page.items), page.total, page.offset, page.next_cursor)
