"""Check the Supabase embedding request without a database or model server."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import openai
import pytest

from waku.memory.semantic.supabase_store import SupabaseFactStore


def test_local_qwen_embeds_facts_and_queries(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "test")
    monkeypatch.setenv("WAKU_OLLAMA_EMBED_MODEL", "qwen3-embedding:4b")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setitem(sys.modules, "supabase", SimpleNamespace(create_client=Mock(), ClientOptions=Mock()))
    constructor = Mock()
    monkeypatch.setattr(openai, "OpenAI", constructor)
    store = SupabaseFactStore(SimpleNamespace(retrieval_top_k=4, personal_memory=True))
    constructor.assert_called_once_with(base_url="http://127.0.0.1:11434/v1", api_key="ollama")
    embed = constructor.return_value.embeddings.create
    embed.return_value.data = [SimpleNamespace(embedding=[0.1] * 1536)]
    store.add("user", "likes jasmine tea")
    embed.assert_called_with(model="qwen3-embedding:4b", dimensions=1536,
                             input=["user: likes jasmine tea"])
    store.supabase.rpc.return_value.execute.return_value.data = []
    for search in (store.search, store.search_with_ids):
        embed.reset_mock()
        search("What tea?")
        embed.assert_called_once_with(model="qwen3-embedding:4b", dimensions=1536, input=[
            "Instruct: Given a question about the user, retrieve the personal memory that answers it.\nQuery: What tea?"
        ])
    embed.return_value.data = [SimpleNamespace(embedding=[0.1])]
    with pytest.raises(ValueError, match="1536"):
        store.add("user", "likes coffee")
