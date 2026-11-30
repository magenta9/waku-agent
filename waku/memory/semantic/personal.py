"""The Supabase facts visible to one personal ACP conversation."""

from __future__ import annotations

import hashlib
import json

from waku.memory.semantic.supabase_store import SupabaseFactStore


class PersonalFacts:
    def __init__(self, store: SupabaseFactStore, project: str | None, session_id: str):
        self.store = store
        self.project = project
        self.session_id = session_id

    @property
    def scope(self) -> str:
        return self.project or "personal"

    def keep(self, subject: str, content: str, kind: str) -> bool:
        if kind == "personal":
            scope = "personal"
        elif kind == "project" and self.project:
            scope = self.project
        else:
            return False

        subject = subject.lower().strip()
        content = content.strip()
        identity = json.dumps([scope, subject, content], ensure_ascii=False)
        chunk_id = "fact-" + hashlib.sha256(identity.encode()).hexdigest()
        self.store.supabase.table("rag_chunks").upsert({
            "chunk_id": chunk_id, "memory_scope": scope, "source": subject, "text": content,
            "embedding": self.store.embed(f"{subject}: {content}"),
        }, on_conflict="chunk_id", ignore_duplicates=True).execute()
        return True

    def search_with_ids(self, query: str, top_k: int = 8) -> list[dict]:
        rows = self.store.supabase.rpc("match_personal_facts", {
            "query_embedding": self.store.embed(query, query=True),
            "project_scope": self.project, "match_count": top_k,
        }).execute().data
        found = []
        for row in rows or []:
            scope = row["memory_scope"]
            if scope is None:
                label = "legacy fact; project unknown"
            elif scope == "personal":
                label = "personal preference"
            else:
                label = "this project's decision"
            found.append({"id": row["id"], "subject": f"{label}: {row['source']}", "content": row["text"]})
        return found

    def search(self, query: str, top_k: int) -> list[str]:
        return [f"[{row['subject']}] {row['content']}" for row in self.search_with_ids(query, top_k)]

    def update(self, fact_id: int, content: str, subject: str | None = None) -> bool:
        return self.store.update(fact_id, content, subject, scopes=self.writable_scopes)

    def delete(self, fact_id: int) -> bool:
        return self.store.delete(fact_id, scopes=self.writable_scopes)

    @property
    def writable_scopes(self) -> tuple[str, ...]:
        return ("personal", self.project) if self.project else ("personal",)
