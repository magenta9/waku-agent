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


def record_contact(conn, destination, observed_at):
    with conn:
        conn.execute("INSERT INTO personal_sync_clock(destination,observed_at,server_at) VALUES (?1,?2,?2) "
                     "ON CONFLICT(destination) DO UPDATE SET observed_at=max(observed_at,excluded.observed_at), "
                     "server_at=max(coalesce(server_at,excluded.server_at),excluded.server_at)", (destination, observed_at))


def apply_action(memory, personal, row):
    scoped = copy(personal)
    scoped.session_id = row["session_id"]
    scoped.project = None if row["scope"] == "personal" else row["scope"]
    scoped.started_at = row["observed_at"]
    scoped.trusted_time = bool(row["trusted"])
    scoped.archive_since = row["screening_since"]
    if row["operation"] == "forget":
        applied = scoped.forget(row["subject"], request_id=row["request_id"])
        personal.forgotten = scoped.forgotten
        if applied:
            record_contact(memory.conn, row["destination"], scoped.archive_since)
        if applied is None:
            personal.available = False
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
                     "subject,content,observed_at,trusted,screening_since) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (request_id, memory.facts.destination, personal.session_id, personal.scope,
                      operation, subject, content, observed, personal.trusted_time,
                      observed if personal.trusted_time else personal.archive_since))
    if operation == "project":
        personal.saved_project_decisions.append({"subject": subject, "content": content})
    if personal.available:
        row = conn.execute("SELECT * FROM personal_sync_actions WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return True
        with remote_access(personal):
            return apply_action(memory, personal, row)
    return None


def pending_forget(memory):
    return memory.conn.execute("SELECT 1 FROM personal_sync_actions WHERE destination IN (?, '') "
                               "AND operation='forget' LIMIT 1", (memory.facts.destination,)).fetchone() is not None


def unbound_count(memory):
    return memory.conn.execute("SELECT (SELECT count(*) FROM personal_sync WHERE destination='') + "
                               "(SELECT count(*) FROM personal_sync_actions WHERE destination='')").fetchone()[0]


def bind_original(memory, destination):
    if destination != memory.facts.destination:
        return False
    conn = memory.conn
    with conn:
        # Older installations may also lack a stored project scope. Such turns have personal scope only.
        conn.execute("UPDATE chat_log SET memory_scope=coalesce(memory_scope,'personal'), memory_destination=? "
                     "WHERE id IN (SELECT user_id FROM personal_sync WHERE destination='' UNION ALL "
                     "SELECT assistant_id FROM personal_sync WHERE destination='')", (destination,))
        for table in ("personal_sync", "personal_sync_actions"):
            conn.execute(f"UPDATE {table} SET destination=? WHERE destination=''", (destination,))
        conn.execute("INSERT INTO personal_sync_clock(destination,observed_at) SELECT ?,observed_at "
                     "FROM personal_sync_clock WHERE destination='' ON CONFLICT(destination) DO UPDATE "
                     "SET observed_at=max(observed_at,excluded.observed_at)", (destination,))
        conn.execute("DELETE FROM personal_sync_clock WHERE destination=''")
    return True


def sync_command(memory, personal, words):
    if words[1:] and (len(words) != 3 or words[1] != "bind" or not bind_original(memory, words[2])):
        return "Confirm the original Supabase URL with /sync bind <original Supabase URL>."
    drain(memory, personal)
    if unbound_count(memory) or counts(memory)[0] or action_count(memory):
        return "Memory writes are pending."
    return "Memory synced." if personal.available else "Remote memory is unavailable."


def status(memory):
    pending = counts(memory)
    actions = action_count(memory)
    notices = []
    if pending[0] or actions:
        unit = "exchange" if pending[0] == 1 else "exchanges"
        notices.append(f"Memory sync pending: {pending[0]} {unit}; {pending[1]} awaiting long-term memory processing"
                       f", {pending[2]} awaiting transcript archiving, {actions} pending explicit memory changes.")
    if count := unbound_count(memory):
        writes = "write has" if count == 1 else "writes have"
        notices.append(f"{count} pending memory {writes} no recorded destination. If {memory.facts.destination} "
                       f"is their original Supabase project, send /sync bind {memory.facts.destination}.")
    return "\n\n".join(notices)


def action_count(memory):
    return memory.conn.execute("SELECT count(*) FROM personal_sync_actions WHERE destination=?",
                               (memory.facts.destination,)).fetchone()[0]


def counts(memory):
    return memory.conn.execute(
        "SELECT count(*),count(*) FILTER (WHERE a.consolidated=0),coalesce(sum(q.archive),0) "
        "FROM personal_sync q JOIN chat_log a ON a.id=q.assistant_id WHERE q.destination=? "
        "AND (q.archive=1 OR a.consolidated=0)", (memory.facts.destination,)
    ).fetchone()


_EXCHANGES = (
    "SELECT q.*,a.session_id,a.memory_scope,a.content AS reply,a.preference_observed_at,"
    "u.content AS message FROM personal_sync q JOIN chat_log a ON a.id=q.assistant_id "
    "JOIN chat_log u ON u.id=q.user_id WHERE q.destination=? "
)


def _deliver_exchange(memory, personal, row, *, current=False, notify=None):
    conn = memory.conn
    scoped = copy(personal)
    scoped.session_id = row["session_id"]
    scoped.project = None if row["memory_scope"] == "personal" else row["memory_scope"]
    with remote_access(personal):
        if row["archive"] and memory.transcripts:
            # Last server contact is a lower bound on an offline turn's time.
            # Without it the age is unknown, so the original stays local.
            original = row["preference_observed_at"] or row["archive_since"]
            if original:
                memory.transcripts.save(
                    f"{scoped.session_id}/{row['assistant_id']}", scoped.project, row["message"],
                    row["reply"].partition("\n" + tool_note.PREFIX)[0], row["preference_observed_at"],
                    original_time=None if current else original)
            with conn:
                conn.execute("UPDATE personal_sync SET archive=0 WHERE assistant_id=?", (row["assistant_id"],))
        # The server acknowledges personal preference sources in thread order.
        older = current and conn.execute(
            "SELECT 1 FROM personal_sync q JOIN chat_log a ON a.id=q.assistant_id WHERE q.destination=? "
            "AND a.session_id=? AND a.consolidated=0 AND q.assistant_id<? LIMIT 1",
            (memory.facts.destination, scoped.session_id, row["assistant_id"]),
        ).fetchone()
        if not older and conn.execute("SELECT 1 FROM chat_log WHERE id=? AND consolidated=0", (row["assistant_id"],)).fetchone():
            memory.maybe_consolidate(notify=notify, personal=scoped, through_id=row["assistant_id"])
        with conn:
            conn.execute("DELETE FROM personal_sync WHERE assistant_id=? AND archive=0 "
                         "AND EXISTS (SELECT 1 FROM chat_log WHERE id=assistant_id AND consolidated=1)",
                         (row["assistant_id"],))


def finish_turn(memory, personal, row_id, notify):
    if personal.available and not pending_forget(memory):
        row = memory.conn.execute(_EXCHANGES + "AND q.assistant_id=?", (memory.facts.destination, row_id)).fetchone()
        if row:
            _deliver_exchange(memory, personal, row, current=True, notify=notify)


def drain(memory, personal, *, stopped=None, active_sessions=frozenset):
    conn = memory.conn
    dest = memory.facts.destination
    busy = tuple(active_sessions())
    slots = ",".join("?" for _ in busy)
    actions = conn.execute("SELECT * FROM personal_sync_actions WHERE destination=? "
                           f"AND session_id NOT IN ({slots}) ORDER BY (operation='forget') DESC,last_attempt,id LIMIT 32", (dest, *busy))
    for action in actions.fetchall():
        if action["session_id"] in active_sessions():
            continue
        if not personal.available or (stopped and stopped.is_set()):
            return
        if action["operation"] != "forget" and pending_forget(memory):
            personal.available = False
            return
        with remote_access(personal):
            if apply_action(memory, personal, action) is None:
                with conn:
                    conn.execute("UPDATE personal_sync_actions SET last_attempt=strftime('%Y-%m-%d %H:%M:%f','now') "
                                 "WHERE request_id=?", (action["request_id"],))
    if pending_forget(memory):
        personal.available = False
        return
    pending = conn.execute(_EXCHANGES + f"AND a.session_id NOT IN ({slots}) "
                           "AND (a.consolidated=0 OR (q.archive=1 AND ?)) ORDER BY q.last_attempt,q.assistant_id LIMIT 32",
                           (dest, *busy, memory.transcripts is not None)).fetchall()
    for row in pending:
        if row["session_id"] in active_sessions():
            continue
        if not personal.available or (stopped and stopped.is_set()):
            return
        _deliver_exchange(memory, personal, row)
        with conn:
            conn.execute("UPDATE personal_sync SET last_attempt=strftime('%Y-%m-%d %H:%M:%f','now') "
                         "WHERE assistant_id=?", (row["assistant_id"],))
    with conn:
        conn.execute("DELETE FROM personal_sync WHERE destination=? AND archive=0 AND EXISTS "
                     "(SELECT 1 FROM chat_log WHERE id=assistant_id AND consolidated=1)", (dest,))


def retry_in_background(settings, interval, stopped, wake, client_factory, active_sessions):
    """Run recovery with a connection and model client owned by this thread."""
    import logging
    from contextlib import closing

    from waku.db import connect
    from waku.memory import Memory

    if not settings.personal_memory or settings.semantic_store != "supabase":
        return
    with closing(connect(settings.home)) as conn:
        memory = None
        while True:
            wake.wait(interval)
            wake.clear()
            if stopped.is_set():
                return
            try:
                if not conn.execute("SELECT 1 FROM personal_sync WHERE destination<>'' UNION ALL "
                                    "SELECT 1 FROM personal_sync_actions WHERE destination<>'' LIMIT 1").fetchone():
                    continue
                if memory is None:
                    memory = Memory(conn, settings, client_factory(settings))
                memory.retry_personal_sync(stopped, active_sessions)
            except Exception:
                logging.getLogger(__name__).exception("Personal memory retry failed")
