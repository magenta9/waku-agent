"""A corrected preference is current across ACP threads and extraction replays."""
import asyncio
import sqlite3

import httpx

from evals.fixtures.acp_project import acp_project_chat, acp_project_gateway, prompt  # noqa: F401


def test_correction_survives_replay_and_history_requires_a_request(tmp_path, chat, gateway):
    home, fresh = tmp_path / "original", tmp_path / "fresh"
    current = "我的默认回复语言是什么？"
    past = "我以前的默认回复语言是什么？"

    async def exercise():
        async with gateway(home, tmp_path) as (agent, client):
            old = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            await prompt(agent, old, "我平时默认使用英文回复。")
            assert "No recorded former value" in await chat(fresh, tmp_path, past)
            # A pre-upgrade client kept each distinct value as a separate current row.
            async with httpx.AsyncClient(base_url=gateway.endpoint) as remote:
                for number in range(18):
                    added = await remote.post("/rest/v1/rag_chunks", json={
                        "memory_scope": "personal", "source": "回复语言", "text": f"法语回复，约定 {number}。",
                        "chunk_id": f"legacy-fr-{number}",
                    })
                    added.raise_for_status()
            new = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            await prompt(agent, new, "纠正一下，今后默认使用中文回复。")
            async with httpx.AsyncClient(base_url=gateway.endpoint) as remote:
                active = await remote.get("/rest/v1/rag_chunks", params={"memory_scope": "eq.personal"})
                assert [r["text"] for r in active.json()] == ["默认用中文回复。"]
            await prompt(agent, new, "Suggest a simple dinner.")
            assert client.updates[-1][2] == "番茄炒蛋。"
            await prompt(agent, new, current)
            assert "中文" in client.updates[-1][2] and "英文" not in client.updates[-1][2]
            # Replay the original source after the correction, including a fresh model extraction.
            with sqlite3.connect(home / "state.db") as conn:
                conn.execute("UPDATE chat_log SET consolidated=0 WHERE session_id=?", (old,))
            await prompt(agent, old, "请继续。")
            with sqlite3.connect(home / "state.db") as conn:
                assert not conn.execute("SELECT 1 FROM chat_log WHERE session_id=? AND consolidated=0", (old,)).fetchone()
            delayed = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            with sqlite3.connect(home / "state.db") as conn:
                conn.execute("INSERT INTO chat_log(role,content,session_id,memory_scope,created_at,memory_destination) "
                             "VALUES ('user',?,?,'personal','2020-01-01 00:00:00',?)", ("我平时默认使用英文回复。", delayed, gateway.endpoint))
            await prompt(agent, delayed, "请继续。")
        for installation in (home, fresh):
            reply = await chat(installation, tmp_path, current)
            assert "中文" in reply and "英文" not in reply and "法语" not in reply
            assert await chat(installation, tmp_path, "Suggest a simple dinner.") == "番茄炒蛋。"
        history = await chat(fresh, tmp_path, past)
        assert "former preference" in history and "英文" in history
        assert "中文" in history and "法语" in history

    asyncio.run(asyncio.wait_for(exercise(), 100))
