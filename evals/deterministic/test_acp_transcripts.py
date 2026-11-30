"""Recall raw project details from a new ACP installation and age them out."""
import asyncio
import sqlite3

from evals.fixtures.acp_project import acp_project_chat, acp_project_gateway, git  # noqa: F401


def test_lookup_reads_facts_then_unexpired_same_project_messages(tmp_path, chat, gateway):
    repo, fork = tmp_path / "repo", tmp_path / "fork"
    for folder in (repo, fork):
        git("init", folder)
        git("-C", folder, "remote", "add", "origin", f"https://github.com/demo/{folder.name}.git")
    names = ("竹青", "秋芒", "春霭")

    async def exercise():
        await chat(tmp_path / "a", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。我喜欢先看结论。")
        await chat(tmp_path / "a", repo, "工位名暂定三个备选，前两个是竹青和秋芒，请建议第三个。")
        gateway.archive["calls"].clear()
        answer = await chat(tmp_path / "b", repo, "我们为什么选择数据库？")
        assert "蓝莓部署" in answer and gateway.archive["calls"] == ["facts"]
        gateway.archive["calls"].clear()
        answer = await chat(tmp_path / "b", repo, "工位名的三个备选分别是什么？")
        assert all(name in answer for name in names)
        assert gateway.archive["calls"] == ["facts", "transcripts"]
        answer = await chat(tmp_path / "b", repo, "工位名的三个备选是什么，只列名字？")
        assert all(name in answer for name in names)
        answer = await chat(tmp_path / "b", fork, "工位名的三个备选分别是什么？")
        assert not any(name in answer for name in names)
        expired = set(gateway.archive["rows"])
        gateway.archive["day"] += 30
        answer = await chat(tmp_path / "c", repo, "工位名的三个备选分别是什么？")
        assert not any(name in answer for name in names)
        gateway.archive["purge"]()
        assert expired.isdisjoint(gateway.archive["rows"])
        assert "蓝莓部署" in await chat(tmp_path / "c", repo, "我们为什么选择数据库？")
        with sqlite3.connect(tmp_path / "a" / "state.db") as conn:
            assert conn.execute("SELECT 1 FROM chat_log WHERE content LIKE '%秋芒%'").fetchone()
    asyncio.run(asyncio.wait_for(exercise(), 100))


def test_raw_embedding_requires_archive_opt_in_and_local_ollama(tmp_path, chat, gateway):
    message = "Just acknowledge the temporary exhibit nickname."

    async def exercise():
        for key in ("WAKU_TRANSCRIPT_ARCHIVE", "WAKU_OLLAMA_EMBED_MODEL"):
            await chat(tmp_path / key, tmp_path, message, env_overrides={key: ""})
        assert not gateway.archive["embedded"]
        assert not gateway.archive["rows"]

    asyncio.run(exercise())
