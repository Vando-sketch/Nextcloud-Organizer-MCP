"""The one answer format of every tool that changes something.

`{"tasks"|"events"|"notes"|"items": [...], "failed": [...]}`: what was changed,
and what could not be. `failed` is left out when nothing failed, and a call in
which everything failed is an error instead of an empty success.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .errors import TaskMcpError

#: One tool call should stay one bounded unit of work: a caller asking to touch
#: thousands of objects is better served by several calls it can check in between.
BATCH_LIMIT = 200

#: How many single errors the message of a call that failed as a whole repeats.
_LISTED_ERRORS = 5


def check_batch_size(
    items: Sequence[Any], *, param: str, noun: str, error: type[TaskMcpError]
) -> None:
    """Refuse an empty or oversized batch before anything is changed."""
    if not items:
        raise error(f"{param} must not be empty. Name at least one {noun}.")
    if len(items) > BATCH_LIMIT:
        raise error(
            f"One call takes at most {BATCH_LIMIT} {noun}s, got {len(items)}. "
            "Split it into several calls."
        )


def answer(
    rows_key: str,
    rows: list[dict[str, Any]],
    failed: list[tuple[Any, TaskMcpError]],
    *,
    id_key: str,
) -> dict[str, Any]:
    """Build the common answer from the changed rows and the (id, error) pairs."""
    if failed and not rows:
        if len(failed) == 1:
            raise failed[0][1]
        listed = " ".join(str(error) for _, error in failed[:_LISTED_ERRORS])
        more = len(failed) - _LISTED_ERRORS
        raise TaskMcpError(
            f"All {len(failed)} failed. {listed}" + (f" And {more} more." if more > 0 else "")
        )
    result: dict[str, Any] = {rows_key: rows}
    if failed:
        result["failed"] = [{id_key: key, "error": str(error)} for key, error in failed]
    return result


def aborted(
    cause: TaskMcpError, noun: str, label: str, done: list[str], still_to_do: list[str]
) -> TaskMcpError:
    """Re-raise a call-scoped failure with what the batch had already done.

    Some failures are worth stopping for - the server is unreachable, the
    credentials are wrong, a write keeps failing however often it is retried.
    Continuing through 200 objects would then just produce 200 copies of the
    same error, slowly.

    But an exception carries no result, and "which of the thirteen went
    through?" is the exact question a half-finished migration leaves behind. So
    the report is folded into the message: what stopped it, where, and what is
    still to do. The class is kept, so callers that distinguish e.g. an
    authentication failure still can. A call about a single object needs no
    such report.
    """
    total = len(done) + len(still_to_do)
    if total == 1:
        return cause
    detail = f"{cause} Stopped at {noun} '{label}': {len(done)} of {total} were done"
    detail += f" ({', '.join(done)})." if done else "."
    detail += f" Still to do: {', '.join(still_to_do)}. Re-run with those once the cause is gone."
    return type(cause)(detail)
