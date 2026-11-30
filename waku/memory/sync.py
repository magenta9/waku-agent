"""Retry personal ACP exchanges from the local chat log, including other threads' turns."""

from __future__ import annotations

from contextlib import contextmanager
from copy import copy
from uuid import uuid4

from waku.memory import tool_note
from waku.memory.forgetting import ScreeningUnavailable


@contextmanager
def remote_access(personal):
    """Only optional storage/embedding clients can put a personal turn into offline mode."""
    from httpx import RequestError
    from openai import APIConnectionError, APIStatusError
    from postgrest.exceptions import APIError

    try:
        yield
    except (RequestError, APIError, APIConnectionError, APIStatusError):
        personal.available = False


def apply_action(memory, personal, row):
    scoped = copy(personal)
    scoped.session_id = row["session_id"]
    scoped.project = None if row["scope"] == "personal" else row["scope"]
    scoped.started_at = row["observed_at"]
    scoped.trusted_time = bool(row["trusted"])
    if row["operation"] == "forget":
        applied = scoped.forget(row["subject"], request_id=row["request_id"])
        personal.forgotten = scoped.forgotten
    else:
        try:
            applied = scoped.keep(row["subject"], row["content"], row["operation"])
        except ScreeningUnavailable:
            return None
    if applied is not None:
        with memory.conn:
            memory.conn.execute("DELETE FROM personal_sync_actions WHERE request_id=?", (row["request_id"],))
    return applied


def write_action(memory, operation, subject, content=""):
    personal, conn = memory.personal, memory.conn
    if operation == "project" and not personal.project:
        return False
    request_id = str(uuid4())
    observed = personal.started_at
    with conn:
        conn.execute("INSERT INTO personal_sync_actions(request_id,destination,session_id,scope,operation,"
                     "subject,content,observed_at,trusted) VALUES(?,?,?,?,?,?,?,?,?)",
                     (request_id, memory.facts.destination, personal.session_id, personal.scope,
                      operation, subject, content, observed, personal.trusted_time))
    if operation == "project":
        personal.saved_project_decisions.append({"subject": subject, "content": content})
    if personal.available:
        row = conn.execute("SELECT * FROM personal_sync_actions WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return True
        with remote_access(personal):
            return apply_action(memory, personal, row)
    return None


def action_count(memory):
    return memory.conn.execute("SELECT count(*) FROM personal_sync_actions WHERE destination=?",
                               (memory.facts.destination,)).fetchone()[0]


def counts(memory):
    return memory.conn.execute(
        "SELECT count(*),count(*) FILTER (WHERE a.consolidated=0),coalesce(sum(q.archive),0) "
        "FROM personal_sync q JOIN chat_log a ON a.id=q.assistant_id WHERE q.destination=?", (memory.facts.destination,)
    ).fetchone()


def drain(memory, personal, *, current_row=None, notify=None):
    conn = memory.conn
    current = current_row is not None
    with conn:
        conn.execute("DELETE FROM personal_sync WHERE destination=? AND archive=0 AND EXISTS "
                     "(SELECT 1 FROM chat_log WHERE id=assistant_id AND consolidated=1)", (memory.facts.destination,))
    actions = conn.execute("SELECT * FROM personal_sync_actions WHERE destination=? ORDER BY id LIMIT 32",
                           (memory.facts.destination,)).fetchall()
    for action in actions:
        if personal.available:
            with remote_access(personal):
                apply_action(memory, personal, action)
    if actions and conn.execute("SELECT 1 FROM personal_sync_actions WHERE destination=? AND operation='forget' LIMIT 1",
                                (memory.facts.destination,)).fetchone():
        personal.available = False
    pending = conn.execute(
        "SELECT q.*,a.session_id,a.memory_scope,a.content AS reply,a.created_at,a.preference_observed_at,"
        "u.content AS message FROM personal_sync q JOIN chat_log a ON a.id=q.assistant_id "
        "JOIN chat_log u ON u.id=q.user_id WHERE (a.consolidated=0 OR (q.archive=1 AND ?)) "
        "AND q.destination=? AND (? IS NULL OR q.assistant_id=?) ORDER BY q.assistant_id LIMIT 32",
        (memory.transcripts is not None, memory.facts.destination, current_row, current_row)
    ).fetchall()
    for row in pending:
        if not personal.available:
            break
        scoped = copy(personal)
        scoped.session_id = row["session_id"]
        scoped.project = None if row["memory_scope"] == "personal" else row["memory_scope"]
        with remote_access(personal):
            if row["archive"] and memory.transcripts:
                memory.transcripts.save(
                    f"{scoped.session_id}/{row['assistant_id']}", scoped.project, row["message"],
                    row["reply"].partition("\n" + tool_note.PREFIX)[0], row["preference_observed_at"],
                    original_time=None if current else row["created_at"])
                with conn:
                    conn.execute("UPDATE personal_sync SET archive=0 WHERE assistant_id=?", (row["assistant_id"],))
            if not conn.execute("SELECT consolidated FROM chat_log WHERE id=?", (row["assistant_id"],)).fetchone()[0]:
                memory.maybe_consolidate(notify=notify if current else None, personal=scoped)
            with conn:
                conn.execute("DELETE FROM personal_sync WHERE assistant_id=? AND archive=0 "
                             "AND EXISTS (SELECT 1 FROM chat_log WHERE id=assistant_id AND consolidated=1)",
                             (row["assistant_id"],))
    return len(pending) + len(actions)
