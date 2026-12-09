"""Tests for cohort_features. Run with ``pixi run -e notebooks pytest notebooks``."""

from __future__ import annotations

from typing import Any

import cohort_features as cf
import pandas as pd
import pytest

TOOL_RESULT = {"type": "tool_result", "content": "ok"}


def prompt_chars(*messages: tuple[str, Any]) -> int | None:
    """Prompt length for a request built from (role, content) pairs."""
    return cf.human_prompt_chars({"messages": [{"role": role, "content": content} for role, content in messages]})


def text(value: str) -> dict[str, str]:
    """Build one text content block."""
    return {"type": "text", "text": value}


def test_trailing_system_messages_are_skipped() -> None:
    """A reminder the client appends after the prompt does not hide the prompt."""
    assert prompt_chars(("user", "fix it"), ("system", "<system-reminder>x</system-reminder>")) == 6
    assert prompt_chars(("assistant", "done"), ("system", "note")) is None


def test_text_sent_with_a_tool_result_counts() -> None:
    """Text typed while the agent was working arrives next to a tool result."""
    assert prompt_chars(("user", [TOOL_RESULT, text("stop")])) == 4
    assert prompt_chars(("user", [TOOL_RESULT])) is None


@pytest.mark.parametrize("prefix", cf.CLIENT_TEXT_PREFIXES)
def test_client_written_text_is_not_a_prompt(prefix: str) -> None:
    """Text the client writes into the user slot is skipped, alone or beside a typed prompt."""
    assert prompt_chars(("user", [TOOL_RESULT, text(f"{prefix} and more")])) is None
    assert prompt_chars(("user", [text(f"  {prefix} and more"), text("hello")])) == 5


def test_keys_of_one_user_share_a_label() -> None:
    """Keys with the same user id are one person; a key without a user id stands alone."""
    df = pd.DataFrame(
        {
            "cohort": ["Engineers"] * 5 + ["Students"],
            "api_key": ["a", "a", "b", "c", "c", "d"],
            "user_id": ["u1", "u1", "u1", None, None, None],
        }
    )
    labeled = cf._label_users(df)
    assert labeled["user"].tolist() == ["Engineer 1"] * 3 + ["Engineer 2"] * 2 + ["Student 1"]
    assert not {"api_key", "user_id"} & set(labeled.columns)


def test_truncation_marker_is_cut_from_prompt_text() -> None:
    """The gateway's truncation marker is not something the person typed."""
    assert cf._TRUNCATION_MARKER.sub(" ", "fix... (litellm_truncated skipped 120 chars) ...now").split() == [
        "fix",
        "now",
    ]


def test_word_shares_take_the_median_person() -> None:
    """A word's cohort share is the median of the per-person shares, so one heavy user does not set it."""
    texts = {"A": "The dataset, the DATASET and a plot", "B": "plot plot plot plot", "C": "plot dataset test test"}
    counts = {user: cf.word_counts(text) for user, text in texts.items()}
    assert counts["A"] == {"dataset": 2, "plot": 1}
    shares = cf.word_shares(counts)
    assert shares["share"].to_dict() == pytest.approx({"dataset": 1 / 4, "plot": 1 / 3, "test": 0})
    assert shares["users"].to_dict() == {"dataset": 2, "plot": 3, "test": 1}


def test_excess_shares_keep_only_what_exceeds_the_other_cohort() -> None:
    """The shared part of a word's frequency is removed from both cohorts."""
    students = pd.Series({"dataset": 43.0, "plot": 5.0})
    engineers = pd.Series({"dataset": 34.0, "deploy": 2.0})
    assert cf.excess_shares(students, engineers).to_dict() == {"dataset": 9.0, "plot": 5.0}
    assert cf.excess_shares(engineers, students).to_dict() == {"deploy": 2.0}
