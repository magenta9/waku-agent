"""Semantic memory, vector edition — the Supabase pgvector upgrade path.

Same interface as SqliteFactStore, different retrieval: real embeddings and
cosine similarity instead of keyword BM25. Uses the exact schema and
`match_chunks` RPC from launch-rag / launch-agentic-rag
(github.com/ShenSeanChen/launch-agentic-rag) — if you followed those videos,
this is the same table. Run sql/init_supabase.sql on a fresh project, then:

    pip install 'waku-agent[supabase]'
    WAKU_SEMANTIC_STORE=supabase  SUPABASE_URL=...  SUPABASE_SERVICE_KEY=...
    OPENAI_API_KEY=...   # default embedding provider

For private personal memory, use sql/init_personal_memory.sql on a fresh project.
Set WAKU_OLLAMA_EMBED_MODEL=qwen3-embedding:4b for local embeddings.

When is this worth it over FTS5? When phrasing diverges from wording:
"my business partner" should find "Alex is my cofounder". Keywords can't;
vectors can. For a few hundred personal facts, both are instant.
"""

from __future__ import annotations

import os
import uuid

from waku.config import Settings
from waku.memory.forgetting import visible_messages
from waku.memory.semantic.base import env_or


class SupabaseFactStore:
    def __init__(self, settings: Settings, client=None):
        import openai
        from supabase import create_client

        self.settings = settings
        self.screening_client = client
        options = {}
        if getattr(settings, "personal_memory", False):
            from supabase import ClientOptions

            options["options"] = ClientOptions(postgrest_client_timeout=5)
        self.supabase = create_client(
            os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"], **options
        )
        self.destination = str(self.supabase.supabase_url).rstrip("/")
        self.ollama_model = os.getenv("WAKU_OLLAMA_EMBED_MODEL", "").strip()
        if self.ollama_model:
            self.client = openai.OpenAI(base_url="http://127.0.0.1:11434/v1", api_key="ollama")
        else:
            self.client = openai.OpenAI()
        self.embed_model = self.ollama_model or env_or("OPENAI_EMBED_MODEL", "text-embedding-3-small")
        self.top_k = settings.retrieval_top_k
        self._scoped_schema = bool(getattr(settings, "personal_memory", False))

    @property
    def scoped_schema(self) -> bool:
        if self._scoped_schema:
            return True
        from postgrest.exceptions import APIError

        try:
            self.supabase.table("rag_chunks").select("memory_scope").limit(0).execute()
        except APIError as error:
            if error.code == "42703":
                return False
            raise
        self._scoped_schema = True
        return True

    def embed(self, text: str, *, query: bool = False) -> list[float]:
        if not self.ollama_model:
            return self.client.embeddings.create(model=self.embed_model, input=[text]).data[0].embedding
        if query and self.ollama_model.split(":")[0] == "qwen3-embedding":
            text = ("Instruct: Given a question about the user, retrieve the personal "
                    f"memory that answers it.\nQuery: {text}")
        result = self.client.embeddings.create(model=self.ollama_model, input=[text], dimensions=1536)
        vector = result.data[0].embedding
        if len(vector) != 1536:
            raise ValueError(f"Supabase requires 1536 embedding dimensions, received {len(vector)}")
        return vector

    def add(self, subject: str, content: str, source: str = "user") -> None:
        # launch-rag column mapping: source=subject, text=the fact
        self.supabase.table("rag_chunks").upsert(
            {
                "chunk_id": f"fact-{uuid.uuid4().hex[:12]}",
                "source": subject.lower().strip(),
                "text": content,
                "embedding": self.embed(f"{subject}: {content}"),
            },
            on_conflict="chunk_id",
        ).execute()

    def ranked_rows(self, query: str, top_k: int, project: str | None = None) -> list[dict]:
        embedding = self.embed(query, query=True)
        if self.scoped_schema:
            rows = self.supabase.rpc("match_personal_facts", {
                "query_embedding": embedding, "project_scope": project, "match_count": top_k,
            }).execute().data or []
            return self._screen_historical(rows, project, ranked=True)
        return self.supabase.rpc(
            "match_chunks", {"query_embedding": embedding, "match_count": top_k},
        ).execute().data or []

    def _screen_historical(self, rows, project=None, *, ranked=False):
        historical = [r for r in rows if r["memory_scope"] != "personal"]
        if not historical:
            return rows
        rules = self.supabase.rpc("waku_forgetting_rules", {}).execute().data["rules"]
        if not rules:
            return rows
        if ranked:
            # The ranking RPC predates project_source_at. Read current text and its
            # observation time together so a newer decision survives an older forget.
            scope_by_id = {r["id"]: r["memory_scope"] for r in historical}
            query = (self.supabase.table("rag_chunks").select("id,source,text,memory_scope,project_source_at")
                     .in_("id", list(scope_by_id)))
            current = self._visible(query, (project,) if project else ()).execute().data or []
            historical = [r for r in current if r["memory_scope"] == scope_by_id[r["id"]]]
        fields = [{"content": r[key], "recorded_at": r.get("project_source_at") if r["memory_scope"] else None}
                  for r in historical for key in ("source", "text")]
        checked = iter(visible_messages(fields, rules, self.screening_client, self.settings.small_model))
        safe = {}
        for row in historical:
            title = next(checked)["content"].strip()
            body = next(checked)["content"].strip()
            if body:
                default = "project decision" if row["memory_scope"] else ""
                safe[row["id"]] = dict(row, source=title or default, text=body)
        return [r if r["memory_scope"] == "personal" else safe[r["id"]] for r in rows
                if r["memory_scope"] == "personal" or r["id"] in safe]

    def search(self, query: str, top_k: int = 4) -> list[str]:
        return [f"[{row['source']}] {row['text']}" for row in self.ranked_rows(query, top_k)]

    # --- CRUD ----------------------------------------------------------------
    # These four went missing until 2026-08-08 and nothing noticed, because
    # nothing described what a fact store owes its callers. See
    # semantic/base.py: the dashboard's memory page and manage_memory's
    # update/delete raised AttributeError here, and search_with_ids was worse —
    # a `hasattr` guard upstream turned it into "no matching facts" while the
    # facts sat in this table.
    #
    # Two schema notes, both inherited from launch-rag and neither obvious:
    #
    #   * `source` is the SUBJECT here, not provenance. SqliteFactStore keeps
    #     them apart (subject="alex", source="consolidation"); rag_chunks has
    #     one column and add() puts the subject in it. So `list()` below cannot
    #     report who claimed a fact. The protocol only promises id/subject/
    #     content, so this is honest rather than broken — but it is why the
    #     dashboard's provenance column is blank on this backend.
    #   * ids: rag_chunks has BOTH `id BIGSERIAL` and `chunk_id TEXT`. We expose
    #     the integer, because dashboard.py does `int(payload["id"])` and would
    #     reject a string outright. Strings are still accepted on the way back
    #     in (matched against chunk_id) the same way memory_admin coerces
    #     Notion's page ids — by shape, not by parsing.

    def _column_for(self, fact_id: int | str) -> str:
        return "id" if isinstance(fact_id, int) or str(fact_id).isdigit() else "chunk_id"

    def list(self, limit: int = 200) -> list[dict]:
        columns = "id, source, text, created_at" + (", memory_scope" if self.scoped_schema else "")
        query = self.supabase.table("rag_chunks").select(columns).order("id", desc=True)
        rows = self._visible(query, ()).limit(limit).execute().data or []
        if self.scoped_schema:
            rows = self._screen_historical(rows)
        return [
            {"id": r["id"], "subject": r["source"], "content": r["text"],
             "source": "", "created_at": r.get("created_at")}
            for r in rows
        ]

    def search_with_ids(self, query: str, top_k: int = 8) -> list[dict]:
        """Semantic search that also returns the ids update/delete need.

        match_chunks() returns chunk_id but not id, so this is two round trips:
        rank first, then resolve. Changing the SQL function would be one trip,
        but it ships in launch-rag and anyone who followed those videos already
        has it — silently requiring them to re-run a migration is a worse trade
        than an extra select on a query that already paid for an embedding."""
        ranked = self.ranked_rows(query, top_k)
        if self.scoped_schema:
            return [{"id": r["id"], "subject": r["source"], "content": r["text"]} for r in ranked]
        chunk_ids = [r["chunk_id"] for r in ranked]
        if not chunk_ids:
            return []
        rows = (
            self.supabase.table("rag_chunks")
            .select("id, chunk_id, source, text")
            .in_("chunk_id", chunk_ids)
            .execute()
        )
        by_chunk = {r["chunk_id"]: r for r in (rows.data or [])}
        # re-impose the RPC's similarity order; the `in_` select does not keep it
        return [
            {"id": by_chunk[c]["id"], "subject": by_chunk[c]["source"],
             "content": by_chunk[c]["text"]}
            for c in chunk_ids
            if c in by_chunk
        ]

    def _visible(self, query, scopes: tuple[str, ...]):
        if self.scoped_schema:
            allowed = ",".join(scopes or ("personal",))
            return query.or_(f"memory_scope.is.null,memory_scope.in.({allowed})")
        return query

    @staticmethod
    def _same_scope(query, row):
        scope = row["memory_scope"]
        return query.eq("memory_scope", scope) if scope is not None else query.is_("memory_scope", "null")

    def update(self, fact_id: int | str, content: str, subject: str | None = None, *,
               scopes: tuple[str, ...] = ()) -> bool:
        """Re-embeds. A vector store where update() rewrote the text but left
        the old embedding would keep answering the old question correctly and
        the new one not at all — the silent-wrong-answer failure this whole
        file is a reaction to."""
        column = self._column_for(fact_id)
        columns = "id,source,memory_scope" if self.scoped_schema else "source"
        lookup = self.supabase.table("rag_chunks").select(columns).eq(column, fact_id)
        current = self._visible(lookup, scopes).execute()
        if not current.data:
            return False
        row = current.data[0]
        new_subject = (subject or row["source"]).lower().strip()
        embedding = self.embed(f"{new_subject}: {content}")
        if self.scoped_schema and row["memory_scope"] not in (None, "personal"):
            return self.supabase.rpc("edit_waku_project_decision", {
                "fact_id": row["id"], "project_key": row["memory_scope"], "prior_subject": None if subject else row["source"],
                "subject": new_subject, "statement": content, "embedding": embedding,
            }).execute().data
        change = self.supabase.table("rag_chunks").update({
            "source": new_subject, "text": content, "embedding": embedding,
        }).eq(column, fact_id)
        if self.scoped_schema:
            change = self._same_scope(change, current.data[0])
            if not subject:
                change = change.eq("source", current.data[0]["source"])
        return bool(change.execute().data)

    def _forget_personal_fact(self, row: dict) -> bool:
        from waku.memory.semantic.personal import forget_preference

        context = self.supabase.rpc("waku_forgetting_rules", {}).execute().data
        return bool(forget_preference(self, self.screening_client, getattr(self.settings, "small_model", None), row["source"],
                                      str(uuid.uuid4()), context["observed_at"], fact_id=row["id"]))

    def delete(self, fact_id: int | str, *, scopes: tuple[str, ...] = ()) -> bool:
        column = self._column_for(fact_id)
        table = self.supabase.table("rag_chunks")
        change = table.delete().eq(column, fact_id)
        if self.scoped_schema:
            lookup = table.select("id,source,memory_scope").eq(column, fact_id)
            found = self._visible(lookup, scopes).execute().data
            if not found:
                return False
            row = found[0]
            if row["memory_scope"] == "personal":
                if scopes:
                    raise ValueError("Use manage_memory forget with the topic of this personal preference.")
                return self._forget_personal_fact(row)
            change = self._same_scope(change, row)
        return bool(change.execute().data)

    def settle(self, timeout: float = 120.0) -> bool:
        """Already settled. The embedding is computed before the INSERT, so the
        row is searchable as soon as Postgres commits it. Nothing is inferred
        here and nothing happens later — that is the trade this backend makes."""
        return True
