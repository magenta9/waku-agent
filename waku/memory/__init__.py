"""Memory facade — the three pillars behind one small interface.

    procedural  SKILL.md files      how to act
    semantic    facts table (FTS5)  what is durably true
    episodic    episodes table      what happened, when

Plus the two agents that manage them:
    retrieval_gate   decides IF a turn needs memory   (hero moment #1)
    consolidation    distills chats into facts, every N exchanges
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import anthropic

from waku.config import Settings
from waku.memory import consolidation, retrieval_gate, slot_gate
from waku.memory.episodic.store import SqliteEpisodeStore
from waku.memory.procedural.loader import SkillLoader
from waku.memory.semantic.store import SqliteFactStore
from waku.ops.tracing import metered


def bundled_skill_dirs() -> list[Path]:
    """Where the skills that SHIP with Waku live — and why there are two answers.

    Contributors add skills to `skills/` at the repo root: that is what
    CONTRIBUTING.md documents, what CI validates, and what a checkout has. But
    the wheel only packages the `waku/` directory, so a `pip install waku-agent`
    would have found nothing there and silently started with zero skills —
    procedural memory, one of the four pillars, quietly missing. (It did, until
    2026-07-31.) pyproject force-includes the same folder into the wheel at
    `waku/skills`, so an installed Waku finds it next to the code.

    Exactly one of these exists at a time — the package copy only in a built
    wheel, the repo copy only in a checkout — so returning both is not a
    double-load, it is "wherever you installed from, the skills came too".
    """
    here = Path(__file__).resolve()
    return [p for p in (here.parents[1] / "skills", here.parents[2] / "skills") if p.is_dir()]


def _fact_file_text(row: sqlite3.Row) -> str:
    """One fact as the file the waku-memory importer reads (spec 003).

    Front matter first, then the fact. The text depends only on the row, so an
    unchanged fact produces an identical file and re-importing it is free.
    """
    def one_line(value) -> str:
        return " ".join(str(value or "").split())

    return (f"---\nsubject: {one_line(row['subject'])}\nsource: {one_line(row['source'])}\n"
            f"created_at: {one_line(row['created_at'])}\n---\n{row['content'].strip()}\n")


class Memory:
    def __init__(self, conn: sqlite3.Connection, settings: Settings, client: anthropic.Anthropic,
                 episode_store=None):
        # episode_store: inject an already-built store (the dashboard caches ONE
        # NotionEpisodeStore process-wide — its constructor hits the network,
        # so building one per Memory would re-query Notion on every poll).
        self.personal = None
        self.transcripts = None
        self.conn = conn
        self.settings = settings
        self.client = client
        self.facts = self._make_fact_store(conn, settings, client)
        self.episodes = episode_store if episode_store is not None else self._make_episode_store(conn, settings)
        # Spec 021: an enabled plugin's skills load like the person's own.
        from waku.plugins import store

        plugin_skills = [p.skills_dir for p in store.enabled(settings.home) if p.skills_dir]
        self.skills = SkillLoader([*bundled_skill_dirs(), settings.home / "skills", *plugin_skills])
        # Spec 006: sends each fact consolidation keeps to Waku Memory. app.py
        # sets it once the MCP servers have connected; None means no send.
        self.remember = None
        # Spec 021 review: True when an enabled plugin's Stop hook sends each
        # turn to the Waku Memory this agent is connected to. Consolidation
        # then sends no captured turn's facts, whatever mode is saved, so no
        # turn reaches Waku Memory twice. A paused turn's facts it still sends
        # (spec 021 amendment E2). app.py sets it.
        self.plugin_captures = False

    def open_project(self, folder: Path, session_id: str) -> None:
        if self.settings.personal_memory and self.settings.semantic_store == "supabase":
            from waku.memory.project import thread_project

            self.personal = self.personal_session(thread_project(self.conn, session_id, folder), session_id)

    def personal_session(self, project, session_id):
        from waku.memory import sync
        from waku.memory.semantic.personal import PersonalFacts
        from waku.memory.transcripts import ProjectTranscripts

        if self.settings.transcript_archive and self.facts.ollama_model:
            self.transcripts = ProjectTranscripts(self.facts)

        # Sample before fetching the rules: a background forget can finish during that fetch.
        pending_forget = sync.pending_forget(self)
        personal = PersonalFacts(self.facts, project, session_id, self.client, self.settings.small_model)
        personal.pending_forget = pending_forget
        personal.archive_since = personal.started_at
        if personal.available:
            sync.record_contact(self.conn, self.facts.destination, personal.started_at)
        else:
            from datetime import datetime, timedelta

            # Order disconnected requests on this machine without moving an old write to its retry time.
            personal.trusted_time = False
            with self.conn:
                self.conn.execute("INSERT OR IGNORE INTO personal_sync_clock(destination,observed_at) VALUES(?,?)",
                                  (self.facts.destination, "0001-01-01T00:00:00+00:00"))
                last, personal.archive_since = self.conn.execute(
                    "SELECT observed_at,server_at FROM personal_sync_clock WHERE destination=?", (self.facts.destination,)
                ).fetchone()
                personal.started_at = (datetime.fromisoformat(last) + timedelta(microseconds=1)).isoformat()
                self.conn.execute("UPDATE personal_sync_clock SET observed_at=? WHERE destination=?",
                                  (personal.started_at, self.facts.destination))
        return personal

    def retry_personal_sync(self, stopped, active_sessions):
        from waku.memory import sync

        if self.settings.personal_memory and self.settings.semantic_store == "supabase":
            destination = self.facts.destination
            pending = self.conn.execute("SELECT 1 FROM personal_sync WHERE destination=? UNION ALL "
                                        "SELECT 1 FROM personal_sync_actions WHERE destination=? LIMIT 1",
                                        (destination, destination)).fetchone()
            if pending:
                sync.drain(self, self.personal_session(None, None), stopped=stopped, active_sessions=active_sessions)

    @staticmethod
    def _make_fact_store(conn, settings, client=None):
        # Every branch here returns something that satisfies FactStore
        # (semantic/base.py) and is held to it by the conformance suite — which
        # is the whole reason a hosted service can stand in for local SQLite
        # without anything upstream noticing.
        if settings.semantic_store == "supabase":
            from waku.memory.semantic.supabase_store import SupabaseFactStore

            return SupabaseFactStore(settings, client)
        if settings.semantic_store == "mem0":
            from waku.memory.semantic.mem0_store import Mem0FactStore

            return Mem0FactStore(settings)
        if settings.semantic_store == "zep":
            from waku.memory.semantic.zep_store import ZepFactStore

            return ZepFactStore(settings)
        if settings.semantic_store == "langmem":
            from waku.memory.semantic.langmem_store import LangMemFactStore

            return LangMemFactStore(settings)
        return SqliteFactStore(conn)

    @staticmethod
    def _make_episode_store(conn, settings):
        if settings.episodic_store == "notion":
            from waku.memory.episodic.notion_store import NotionEpisodeStore

            return NotionEpisodeStore()
        return SqliteEpisodeStore(conn)

    # ---- retrieval (gated — see retrieval_gate.py for why)
    def gated_retrieve(self, message: str, notify=None, *, excerpts: list | None = None) -> str:
        # Spec 011 A2: with a notify, the gate's model call is counted too.
        client = metered(self.client, "gate", notify) if notify else self.client
        if self.personal:
            retrieve, query, reason, past = retrieval_gate.decide(client, self.settings.small_model, message, personal=True)
        else:
            retrieve, query, reason = retrieval_gate.should_retrieve(client, self.settings.small_model, message)
            past = False
        if notify:
            notify("gate", {"decision": "retrieve" if retrieve else "skip", "reason": reason})
        if not retrieve:
            return ""
        facts = (self.personal or self.facts).search(query, self.settings.retrieval_top_k)
        # Spec 005: Jev keeps only the facts that change the answer. Off by
        # default, and it fails open, so without WAKU_SLOT_GATE=jev this is
        # every fact, as before.
        if past:
            history = self.personal.former_preferences(query, self.settings.retrieval_top_k)
            facts.extend(history or ["No recorded former value. Explain when the available evidence is insufficient."])
        facts, verdicts = slot_gate.select(message, facts)
        if notify and verdicts:
            notify("slot", {"verdicts": verdicts})
        if excerpts is not None and self.personal and self.transcripts:
            passages = self.transcripts.missing_evidence(client, self.settings.small_model, self.personal.project, message, facts)
            excerpts.extend(row for row in self.personal.visible(passages) if row["content"])
        found = facts if self.personal else facts + self.episodes.search(query, top_k=3)
        return "\n".join(found)

    # ---- procedural
    def matching_skills(self, message: str) -> str:
        matched = self.skills.match(message)
        return "\n\n".join(f"### {s.name}\n{s.body}" for s in matched)

    # ---- write paths
    def log_chat(self, user_message: str, reply: str, session_id: str = "default",
                 source: str = "cli", meta: dict | None = None) -> int:
        """Store one exchange and return the assistant row's id, which
        `update_meta` takes once the turn's receipt is built."""
        import json as _json
        from datetime import UTC, datetime

        scope = self.personal.scope if self.personal else None
        observed = self.personal.started_at if self.personal else None
        offline_order = None
        if self.personal and not self.personal.trusted_time:
            offline_order, observed = observed, self.personal.archive_since
        destination = self.facts.destination if self.personal else None
        recorded = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f" if scope else "%Y-%m-%d %H:%M:%S")
        user = self.conn.execute(
            "INSERT INTO chat_log (role, content, session_id, source, memory_scope, memory_destination, created_at, preference_observed_at, offline_order_at) "
            "VALUES ('user', ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_message, session_id, source, scope, destination, recorded, observed, offline_order),
        )
        # meta (gate/latency/iterations/tools) rides on the assistant row so a
        # reopened thread can render the full turn card, not just the text.
        row = self.conn.execute(
            "INSERT INTO chat_log (role, content, session_id, source, meta, memory_scope, memory_destination, created_at, preference_observed_at, offline_order_at) "
            "VALUES ('assistant', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (reply, session_id, source, _json.dumps(meta) if meta else None, scope, destination, recorded, observed, offline_order),
        )
        if source == "acp" and self.personal:
            self.conn.execute("INSERT INTO personal_sync(assistant_id,user_id,archive,destination,archive_since) VALUES(?,?,?,?,?)",
                              (row.lastrowid, user.lastrowid, int(bool(self.transcripts)), self.facts.destination, self.personal.archive_since))
        self.conn.commit()
        return row.lastrowid

    def update_meta(self, row_id: int, meta: dict) -> None:
        """Replace one assistant row's meta. The turn's receipt (spec 011)
        counts what consolidation kept, and consolidation reads the chat log
        the exchange was just written to, so the receipt is added after."""
        import json as _json
        self.conn.execute("UPDATE chat_log SET meta = ? WHERE id = ?",
                          (_json.dumps(meta), row_id))
        self.conn.commit()

    # ---- sessions (for the dashboard's chat history + "New chat")
    def visible_soul(self, soul: str) -> str:
        """Apply this database's forgets to local learned rules in every chat gateway."""
        from waku.memory import sync
        from waku.memory.semantic.personal import PersonalFacts

        if not self.facts.scoped_schema:
            return soul
        base, _, learned = soul.partition("## Learned rules")
        if sync.pending_forget(self):
            return base
        view = self.personal or PersonalFacts(self.facts, None, None, self.client, self.settings.small_model)
        if not view.available:
            return base
        if not view.forgotten:
            return soul
        safe = view.visible([{"content": learned}])[0]["content"]
        return base + ("## Learned rules" + safe if safe.strip() else "")

    def visible_history(self, session_id: str, limit: int) -> list[dict]:
        import json

        from waku.memory import tool_note

        rows = self.conn.execute("SELECT role,content,meta,preference_observed_at AS recorded_at FROM chat_log "
                                 "WHERE session_id=? AND memory_destination=? ORDER BY id DESC LIMIT ?",
                                 (session_id, self.facts.destination, limit)).fetchall()
        history = [dict(r) for r in reversed(rows)]
        notes = []
        for index, row in enumerate(history):
            raw_meta = row.pop("meta")
            if row["role"] == "assistant":
                try:
                    meta = json.loads(raw_meta or "{}")
                except ValueError:
                    meta = {}
                lengths = meta.get("tool_note_lengths") if isinstance(meta, dict) else None
                row["content"], calls = tool_note.split_calls(row["content"], lengths)
                notes.extend({"index": index, "content": call, "recorded_at": row["recorded_at"]} for call in calls)
        screened = self.personal.visible(history + notes)
        safe_calls = {}
        for original, checked in zip(notes, screened[len(history):]):
            if checked["content"] and checked["content"] == original["content"]:
                safe_calls.setdefault(original["index"], []).append(checked["content"])
        messages = screened[:len(history)]
        for index, calls in safe_calls.items():
            note = tool_note.PREFIX + "; ".join(calls) + "]"
            messages[index]["content"] = (messages[index]["content"] + "\n" + tool_note.clip(note)).lstrip("\n")
        return [{"role": row["role"], "content": row["content"]} for row in messages if row["content"]]

    def session_history(self, session_id: str) -> list[tuple[str, str]]:
        """The (user, assistant) exchanges of one past session, in order — used
        to reload working memory when the user switches back to a conversation."""
        rows = self.conn.execute(
            "SELECT role, content FROM chat_log WHERE session_id = ? AND memory_destination IS ? "
            "AND (memory_scope IS NULL OR memory_destination IS NOT NULL) ORDER BY id",
            (session_id, self.facts.destination if self.personal else None),
        ).fetchall()
        pairs, pending = [], None
        for r in rows:
            if r["role"] == "user":
                pending = r["content"]
            elif pending is not None:
                pairs.append((pending, r["content"]))
                pending = None
        return pairs

    def list_sessions(self) -> list[dict]:
        """One row per conversation: id, first user message (the title), message
        count, and when it started — newest first."""
        rows = self.conn.execute(
            """SELECT session_id,
                      COUNT(*) AS messages,
                      MIN(created_at) AS started_at,
                      MAX(created_at) AS last_at
               FROM chat_log GROUP BY session_id ORDER BY last_at DESC"""
        ).fetchall()
        out = []
        for r in rows:
            first = self.conn.execute(
                "SELECT content FROM chat_log WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1",
                (r["session_id"],),
            ).fetchone()
            out.append({
                "id": r["session_id"],
                "title": (first["content"][:60] if first else "(empty)"),
                "messages": r["messages"],
                "started_at": r["started_at"],
                "last_at": r["last_at"],
            })
        return out

    def export_markdown(self) -> None:
        """Mirror memory to a human-readable MEMORY.md next to state.db — so the
        whiteboard's `~/.waku/MEMORY.md` box is literally real, and "your memory
        is a file you can open" is true. state.db stays the queryable source of
        truth; this file is a generated view, refreshed after each turn."""
        facts = self.conn.execute(
            "SELECT subject, content FROM facts ORDER BY subject, id"
        ).fetchall()
        eps = self.conn.execute(
            "SELECT happened_at, summary FROM episodes ORDER BY happened_at DESC, id DESC"
        ).fetchall()
        lines = [
            "# Waku memory",
            "",
            ("_A human-readable mirror of what Waku remembers. The source of truth is "
            "`state.db` (the `facts` and `episodes` tables, keyword-searchable via FTS5); "
            "this file is regenerated after every turn._"),
            "",
            f"## Facts — semantic memory ({len(facts)})",
            "",
        ]
        lines += [f"- **{f['subject']}** — {f['content']}" for f in facts] or ["_none yet_"]
        lines += ["", f"## Episodes — episodic memory ({len(eps)})", ""]
        lines += [f"- **{e['happened_at']}** — {e['summary']}" for e in eps] or ["_none yet_"]
        (self.settings.home / "MEMORY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.export_fact_files()

    def export_fact_files(self) -> None:
        """Write each fact to <home>/memory/<id>.md, one file per fact.

        This is the shape Claude Code's memory already has, so the waku-memory
        importer can upload Waku's facts one memory each. Episodes stay in
        state.db. Only files named <id>.md are ever removed, and only when
        their fact is gone; anything else in the folder is left alone.
        """
        folder = self.settings.home / "memory"
        folder.mkdir(parents=True, exist_ok=True)
        rows = self.conn.execute(
            "SELECT id, subject, content, source, created_at FROM facts").fetchall()
        current = set()
        for row in rows:
            path = folder / f"{row['id']}.md"
            current.add(path.name)
            text = _fact_file_text(row)
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                path.write_text(text, encoding="utf-8")
        for path in folder.glob("*.md"):
            if path.stem.isdigit() and path.name not in current:
                path.unlink()

    def _server_extracts(self) -> bool:
        """Whether Waku Memory takes this agent's turns from the Stop hook:
        the saved mode says so, or an enabled plugin's Stop hook reaches
        Waku Memory whatever the mode (spec 021 review fix 10). Both answer
        the amendment's question the same way: a paused turn's facts are
        sent by consolidation."""
        return self.settings.memory_mode == "plugin" or self.plugin_captures

    def maybe_consolidate(self, notify=None, report: str = "", recalled: str = "", *, personal=None, through_id=None) -> None:
        """`report` is the research report this turn saved, if it saved one
        (spec 009 B): its findings stay in it, not in loose facts. `recalled`
        is the memory this turn read: a fact that only repeats it is not kept
        again."""
        kept = consolidation.kept_if_due(
            self.conn,
            metered(self.client, "consolidation", notify) if notify else self.client,
            self.settings.small_model,
            self.settings.consolidate_every,
            self.facts,
            self.episodes,
            # Spec 021: under "plugin" the server extracts from the Stop hook,
            # so consolidation keeps facts here and sends none. The amendment
            # (E2): a batch with a turn whose capture was paused sends its
            # facts itself, and facts an earlier send failed on are sent
            # again. save_note and the report upload still use self.remember:
            # the person asked for them.
            remember=None if self._server_extracts() else self.remember,
            personal=personal or self.personal, through_id=through_id,
            report=report,
            recalled=recalled,
            send_if_paused=self.remember if self._server_extracts() else None,
        )
        # Spec 006: `kept` lists each fact (subject, content, project, its
        # Waku Memory id when the send succeeded, and `sent`), so a chat panel
        # can show what the turn kept, link each one, and say which ones Waku
        # Memory did not take. `new_facts` stays the count.
        if kept and notify:
            notify("consolidation", {"new_facts": len(kept), "kept": kept})
