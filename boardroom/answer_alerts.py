"""Alerts for answers Workbench does not have: refused for good, or still unsent after sync.LONG_UNSENT."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from boardroom import collectors, sync

ANSWER_REFUSED = "ask_answer_refused"
ANSWER_UNSENT = "ask_answer_unsent"


def check_answers(connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """Raise one alert per undelivered answer; it closes when the answer, or a later one to that ask, is delivered."""
    refused: dict[str, str] = {}
    unsent: dict[str, str] = {}
    for answer in sync.undelivered_resolutions(connection, now):
        key = f"answer-{answer['id']}"
        what = f"the answer {answer['outcome']} to Workbench ask {answer['ask_id']!r}"
        if answer["refused"]:
            refused[key] = f"{what} was not delivered and will not be sent again: {answer['error']}"
        else:
            unsent[key] = f"{what} has not been delivered since {answer['queued_at']}. Last error: {answer['error']}"
    return [
        *collectors.reconcile_alerts(connection, ANSWER_REFUSED, refused, now),
        *collectors.reconcile_alerts(connection, ANSWER_UNSENT, unsent, now),
    ]
