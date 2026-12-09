"""Per-request features for the SSEC cohort comparison notebook.

Streams the successful requests of the two cohorts in ``v_spendlogs_cohort``
from a locally restored LiteLLM database and reduces each one to counts and
labels. Request and response bodies are read to compute those reductions and
are never stored in the feature table: it holds no prompt text, no tool
arguments, and no API key hashes or user ids (people become labels such as
"Engineer 3").

The one exception is ``write_prompts``, which copies typed prompt text into
local files for the word clouds. Those files are as sensitive as the logs.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import psycopg
from wordcloud import STOPWORDS

DB_URL = os.environ.get(
    "LITELLM_DB_URL", "postgresql://postgres:litellm@127.0.0.1:5432/litellm_db"
)

COHORT_LABELS = {"ssec_team": "Engineers", "ssec_grs_keys": "Students"}

QUERY = """
SELECT c.request_id, c."startTime" AS start_time, c.cohort, c.api_key, c.call_type,
       c.model_group, c.prompt_tokens, c.completion_tokens, c.spend, c.end_user,
       l.proxy_server_request AS request, l.response, l.metadata->'usage_object' AS usage,
       u.user_id
FROM v_spendlogs_cohort c
JOIN "LiteLLM_SpendLogs" l USING (request_id)
LEFT JOIN "LiteLLM_UserTable" u ON u.user_id = c.key_user_id
WHERE c.status = 'success' AND c.cohort = ANY(%s)
"""

# LiteLLM caps each stored string and records how much it cut, which lets the
# original length be recovered: stored length + skipped characters.
_TRUNCATED = re.compile(r"litellm_truncated skipped (\d+)")
# The whole marker with its punctuation, so that it can be cut out of prompt text.
_TRUNCATION_MARKER = re.compile(
    r"(?:\.{3}\s*)?\(?litellm_truncated skipped \d+(?: chars)?\)?(?:\s*\.{3})?"
)
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")
MIN_WORD_CHARS = 3

PROMPT_QUERY = """
SELECT request_id, proxy_server_request AS request
FROM "LiteLLM_SpendLogs"
WHERE request_id = ANY(%s)
"""
_SESSION = re.compile(r"session(?:_id)?\W+([0-9a-f-]{8,})")

# Text a client writes into the user slot. Anything opening with an XML-style
# tag is injected context (reminders, environment blocks, command output); the
# rest are fixed openings of skill bodies, side-call instructions and notices.
CLIENT_TEXT_PREFIXES = (
    "<",
    "[Request interrupted",
    "Base directory for this skill:",
    "Describe your most recent acti",
    "CRITICAL: Respond with TEXT ON",
    "Tool loaded.",
    "[SUGGESTION MODE:",
)

# Lower-cased tool name -> category. Anything unlisted is "other".
TOOL_CATEGORIES = {
    "read_search": [
        "read",
        "glob",
        "grep",
        "view",
        "ls",
        "list",
        "rg",
        "notebookread",
        "toolsearch",
    ],
    "edit_write": [
        "edit",
        "write",
        "multiedit",
        "notebookedit",
        "apply_patch",
        "create",
        "str_replace_editor",
    ],
    "shell": [
        *[
            "bash",
            "shell",
            "exec_command",
            "local_shell",
            "bashoutput",
            "killshell",
            "killbash",
        ],
        *["write_bash", "read_bash", "stop_bash", "list_bash", "write_stdin"],
    ],
    "web": ["webfetch", "websearch", "web_fetch", "web_search"],
    "planning": [
        *["todowrite", "todoread", "taskcreate", "taskupdate", "tasklist", "taskget"],
        *["update_plan", "exitplanmode", "enterplanmode", "report_intent"],
    ],
    "delegation": ["task", "agent", "skill", "read_agent", "list_agents"],
    "ask_user": ["askuserquestion", "question"],
}
_CATEGORY_OF = {
    name: category for category, names in TOOL_CATEGORIES.items() for name in names
}
CATEGORIES = [*TOOL_CATEGORIES, "mcp", "other"]


def tool_category(name: str) -> str:
    """Map a tool name to a coarse category; MCP tools are grouped by their prefix."""
    lowered = name.lower()
    if lowered.startswith(("mcp__", "mcp_", "github-mcp-server")):
        return "mcp"
    return _CATEGORY_OF.get(lowered, "other")


def classify_agent(offered: set[str]) -> str:
    """Name the coding agent from the tool names it sent with the request."""
    if not offered:
        return "No tools"
    if "report_intent" in offered:
        return "Copilot CLI"
    if len(offered & {"Bash", "Read", "Edit", "Grep", "Glob"}) >= 2:
        return "Claude Code"
    if len(offered & {"bash", "read", "edit", "grep", "glob"}) >= 2:
        return "OpenCode"
    if offered & {"apply_patch", "shell", "exec_command", "update_plan"}:
        return "Codex"
    return "Other tools"


def _names(items: Any) -> list[str]:
    """Tool names from a list of tool definitions or tool calls, in any of the three API shapes."""
    if not isinstance(items, list):
        return []
    names = []
    for item in items:
        if not isinstance(item, dict):
            continue
        function = item.get("function")
        name = item.get("name") or (
            function.get("name") if isinstance(function, dict) else None
        )
        if name:
            names.append(str(name))
    return names


def _tool_calls(response: Any) -> list[str]:
    """Names of the tools the model called in this response."""
    if not isinstance(response, dict):
        return []
    if isinstance(response.get("output"), list):  # Responses API
        calls = []
        for item in response["output"]:
            kind = item.get("type", "") if isinstance(item, dict) else ""
            if kind in ("function_call", "custom_tool_call"):
                calls.append(str(item.get("name", "other")))
            elif kind.endswith("_call"):  # local_shell_call, web_search_call
                calls.append(kind.removesuffix("_call"))
        return calls
    try:
        return _names(response["choices"][0]["message"].get("tool_calls"))
    except (KeyError, IndexError, TypeError, AttributeError):
        return []


def _true_length(text: str) -> int:
    return len(text) + sum(int(n) for n in _TRUNCATED.findall(text))


def _human_prompt_blocks(request: Any) -> list[str] | None:
    """Text blocks a person typed, if this request starts a human turn.

    An agent sends one request per step. Most steps end with tool results, not
    with something a person wrote, so a request counts as a human turn only
    when its last message is a user message that carries typed text. System
    messages a client appends after that message are ignored. Text can sit
    next to a tool result, which is how a prompt typed while the agent was
    working arrives. Text opening with one of ``CLIENT_TEXT_PREFIXES`` was
    written by the client and is skipped.
    Returns None when the request is not a human turn.
    """
    if not isinstance(request, dict):
        return None
    items = request.get("messages", request.get("input"))
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    if not isinstance(items, list):
        return None
    last = next(
        (
            m
            for m in reversed(items)
            if not (isinstance(m, dict) and m.get("role") == "system")
        ),
        None,
    )
    if not isinstance(last, dict) or last.get("role") != "user":
        return None
    content = last.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return None
    blocks = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and not text.lstrip().startswith(CLIENT_TEXT_PREFIXES):
            blocks.append(text)
    return blocks or None


def human_prompt_chars(request: Any) -> int | None:
    """Length of the prompt a person typed, or None when the request is not a human turn."""
    blocks = _human_prompt_blocks(request)
    return None if blocks is None else sum(_true_length(text) for text in blocks)


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def features(row: dict[str, Any]) -> dict[str, Any]:
    """Reduce one request row to its non-sensitive features."""
    request = row["request"] if isinstance(row["request"], dict) else {}
    usage = row["usage"] if isinstance(row["usage"], dict) else {}
    offered = set(_names(request.get("tools")))
    calls = _tool_calls(row["response"])
    by_category = Counter(tool_category(name) for name in calls)
    prompt_blocks = _human_prompt_blocks(request)
    prompt_chars = (
        None
        if prompt_blocks is None
        else sum(_true_length(text) for text in prompt_blocks)
    )
    session = _SESSION.search(row["end_user"] or "")
    conversation = request.get("messages", request.get("input"))
    completion_details = usage.get("completion_tokens_details") or {}
    prompt_details = usage.get("prompt_tokens_details") or {}
    return {
        "request_id": row["request_id"],
        "start_time": row["start_time"],
        "cohort": COHORT_LABELS[row["cohort"]],
        "api_key": row["api_key"],
        # Transient: load_features turns this and api_key into a label and drops both.
        "user_id": row["user_id"],
        "call_type": row["call_type"],
        "model": row["model_group"],
        "prompt_tokens": _int(row["prompt_tokens"]),
        "completion_tokens": _int(row["completion_tokens"]),
        "spend": row["spend"] or 0.0,
        "cache_read_tokens": _int(usage.get("cache_read_input_tokens"))
        or _int(prompt_details.get("cached_tokens")),
        "reasoning_tokens": _int(completion_details.get("reasoning_tokens")),
        "thinking_requested": any(
            k in request for k in ("thinking", "reasoning", "reasoning_effort")
        ),
        "n_messages": len(conversation) if isinstance(conversation, list) else 1,
        "n_tools_offered": len(offered),
        "agent": classify_agent(offered),
        "is_human_turn": prompt_chars is not None,
        "prompt_chars": prompt_chars,
        # Transient: load_features turns this into repeat counts and drops it before anything is saved.
        "prompt_hash": (
            hashlib.md5("\n".join(prompt_blocks).encode()).hexdigest()
            if prompt_blocks
            else None
        ),
        "n_tool_calls": len(calls),
        **{
            f"calls_{category}": by_category.get(category, 0) for category in CATEGORIES
        },
        # Only recognized built-in tools keep their name; MCP and custom tools may name internal systems.
        "tool_names": [
            (
                name.lower()
                if tool_category(name) not in ("mcp", "other")
                else tool_category(name)
            )
            for name in calls
        ],
        "session": (
            hashlib.md5(session.group(1).encode()).hexdigest()[:12] if session else None
        ),
    }


def _label_users(df: pd.DataFrame) -> pd.DataFrame:
    """Replace key hashes and user ids with one label per person, ranked by request volume within each cohort.

    Keys that belong to the same LiteLLM user are one person. A key with no
    user id stands for one person on its own, which is the case for every
    student key.
    """
    df = df.assign(owner=df["user_id"].fillna(df["api_key"]))
    counts = df.groupby(["cohort", "owner"]).size().rename("n").reset_index()
    counts["rank"] = (
        counts.groupby("cohort")["n"].rank(method="first", ascending=False).astype(int)
    )
    counts["user"] = (
        counts["cohort"].str.removesuffix("s") + " " + counts["rank"].astype(str)
    )
    return df.merge(counts[["owner", "user"]], on="owner").drop(
        columns=["api_key", "user_id", "owner"]
    )


def _count_prompt_repeats(df: pd.DataFrame) -> pd.DataFrame:
    """Replace the prompt hash with how often, and under how many keys, that exact prompt occurs.

    The same long text arriving many times, or from several keys, was written by
    a client or a script and not typed by a person. The counts let the analysis
    set that threshold without the cache holding anything derived from the text.
    """
    same_prompt = df.groupby("prompt_hash")
    df["prompt_repeats"] = same_prompt["request_id"].transform("size")
    df["prompt_keys"] = same_prompt["api_key"].transform("nunique")
    return df.drop(columns="prompt_hash")


def load_features(db_url: str = DB_URL) -> pd.DataFrame:
    """Read every successful request of both cohorts and return one feature row per request."""
    with (
        psycopg.connect(db_url) as conn,
        conn.cursor(name="cohort_features", row_factory=psycopg.rows.dict_row) as cur,
    ):
        cur.itersize = 200
        cur.execute(QUERY, (list(COHORT_LABELS),))
        df = pd.DataFrame([features(row) for row in cur])
    return _label_users(_count_prompt_repeats(df)).sort_values(
        "start_time", ignore_index=True
    )


def prompt_file(user: str, out_dir: Path) -> Path:
    """File that holds the typed prompts of one person: "Engineer 1" maps to engineer1_prompts.txt."""
    return Path(out_dir) / f"{user.lower().replace(' ', '')}_prompts.txt"


def write_prompts(
    request_users: Mapping[str, str], out_dir: Path, db_url: str = DB_URL
) -> None:
    """Write the typed prompt text of the given requests to one file per person, replacing earlier files.

    ``request_users`` maps a request id to the label of the person who sent it.
    The caller picks the requests, so every filter the analysis applies to
    human turns also applies here. The files hold raw prompt text: keep them
    out of the repository and out of anything printed.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*_prompts.txt"):
        stale.unlink()
    prompts: dict[str, list[str]] = {}
    with (
        psycopg.connect(db_url) as conn,
        conn.cursor(name="cohort_prompts", row_factory=psycopg.rows.dict_row) as cur,
    ):
        cur.itersize = 200
        cur.execute(PROMPT_QUERY, (list(request_users),))
        for row in cur:
            blocks = _human_prompt_blocks(row["request"]) or []
            text = _TRUNCATION_MARKER.sub(" ", "\n".join(blocks))
            prompts.setdefault(request_users[row["request_id"]], []).append(text)
    for user, texts in prompts.items():
        prompt_file(user, out_dir).write_text("\n\n".join(texts), encoding="utf-8")


def word_counts(text: str) -> Counter[str]:
    """Count the words of a text, lower-cased, without stopwords and words under ``MIN_WORD_CHARS`` letters."""
    words = _WORD.findall(text.lower())
    return Counter(w for w in words if len(w) >= MIN_WORD_CHARS and w not in STOPWORDS)


def word_shares(counts_by_user: Mapping[str, Counter[str]]) -> pd.DataFrame:
    """Per word: the median over the people of its share of each person's words, and how many of them used it.

    Working from per-person shares, and not pooled counts, gives each person
    the same weight however much text they typed. The median, and not the
    mean, keeps one person who leans on a word from setting the cohort's
    value. A person who never used a word counts as a share of zero.
    """
    counts = pd.DataFrame(counts_by_user, dtype=float).fillna(0)
    return pd.DataFrame(
        {
            "share": counts.div(counts.sum()).median(axis=1),
            "users": (counts > 0).sum(axis=1),
        }
    )


def excess_shares(shares: pd.Series, other: pd.Series) -> pd.Series:
    """Subtract from each word's share the smaller of its two cohort shares and keep what is left above zero."""
    other = other.reindex(shares.index, fill_value=0)
    excess = shares - np.minimum(shares, other)
    return excess[excess > 0]
