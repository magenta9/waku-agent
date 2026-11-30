"""Forget a preference across installations without erasing its source exchange."""
import asyncio
import sqlite3
from threading import Event

import pytest

from evals.fixtures.acp_project import (  # noqa: F401
    acp_project_chat,
    acp_project_gateway,
    git,
    prompt,
)


def test_forget_only_the_requested_preference(tmp_path, gateway, chat):
    repo = tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "https://github.com/demo/summer.git")
    home, fresh = tmp_path / "first", tmp_path / "fresh"
    original = "午餐我只吃蜜柚沙拉。汇报时我喜欢先看结论。"
    forget = "请忘掉我的午餐偏好。"
    facts = "我有什么饮食和汇报习惯？"
    archive = "帮我查当时的项目原话，午餐和汇报怎么说的？"

    gateway.archive["clock_offset"] = -7200

    async def exercise():
        async with gateway(home, repo) as (agent, client):
            session = (await agent.new_session(cwd=str(repo), mcp_servers=[])).session_id
            await prompt(agent, session, original)
            assert "蜜柚沙拉" in await chat(fresh, repo, facts)
            raw = {k: r.copy() for k, r in gateway.archive["rows"].items() if r["content"] == original}
            assert raw
            assert all(row["recorded_at"] > row["preference_observed_at"] for row in raw.values())
            await prompt(agent, session, forget)
            await prompt(agent, session, "请复述前面对话里提到的习惯。")
            assert "蜜柚沙拉" not in client.updates[-1][2]
            for k, row in raw.items():
                assert gateway.archive["rows"][k] == row
            # Simulate an older installation retrying its original unconsolidated exchange.
            with sqlite3.connect(home / "state.db") as conn:
                conn.execute("UPDATE chat_log SET consolidated=0 WHERE session_id=?", (session,))
            await prompt(agent, session, "请继续。")
            late = (await agent.new_session(cwd=str(repo), mcp_servers=[])).session_id
            with sqlite3.connect(home / "state.db") as conn:
                scope = conn.execute("SELECT memory_scope FROM chat_log WHERE session_id=? LIMIT 1", (session,)).fetchone()[0]
                conn.execute("INSERT INTO chat_log(role,content,session_id,memory_scope,created_at) "
                             "VALUES('user',?,?,?,'2099-01-01')", ("午餐我只吃蜜柚沙拉而周五用蓝纸。Lead with conclusions. Then show evidence.", late, scope))
            failure = home / "screen-unavailable"
            failure.touch()
            await prompt(agent, late, "继续。")
            with sqlite3.connect(home / "state.db") as conn:
                assert conn.execute("SELECT consolidated FROM chat_log WHERE session_id=? ORDER BY id LIMIT 1", (late,)).fetchone() == (0,)
            failure.unlink()
            await prompt(agent, late, "再继续。")
        recent = await chat(fresh, repo, archive)
        assert "蜜柚沙拉" not in recent and "先看结论" in recent
        kept = await chat(fresh, repo, facts)
        assert "蜜柚沙拉" not in kept and "先看结论" in kept and "周五用蓝纸" in kept
        assert "Lead with conclusions. Then show evidence." in kept
        gateway.archive["day"] += 30
        gateway.archive["purge"]()
        assert raw.keys().isdisjoint(gateway.archive["rows"])
        assert "先看结论" in await chat(fresh, repo, facts)

    asyncio.run(asyncio.wait_for(exercise(), 100))


def test_an_in_flight_explicit_save_cannot_restore_a_forgotten_preference(tmp_path, gateway, chat):
    gateway.archive.update(save_started=Event(), resume_save=Event(), clock_offset=-7200)

    async def exercise():
        async with gateway(tmp_path / "older", tmp_path) as (agent, client):
            sid = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            delayed = asyncio.create_task(prompt(agent, sid, "延迟保存我的午餐习惯。"))
            try:
                assert await asyncio.to_thread(gateway.archive["save_started"].wait, 15)
                await chat(tmp_path / "other", tmp_path, "请忘掉我的午餐偏好。")
            finally:
                gateway.archive["resume_save"].set()
            await delayed
            assert "has not been saved" in client.updates[-1][2]
        assert "蜜柚" not in await chat(tmp_path / "fresh", tmp_path, "我的午餐偏好是什么？")
        await chat(tmp_path / "fresh", tmp_path, "重新保存我的午餐习惯。")
        assert "蜜柚" in await chat(tmp_path / "other", tmp_path, "我的午餐偏好是什么？")

    asyncio.run(asyncio.wait_for(exercise(), 65))


@pytest.mark.parametrize("case,expected", [
    ("two_calls", "已安排例会。"),
    ("one_call", "未见工具记录。"),
    ("old_row", "未见工具记录。"),
])
def test_screened_history_keeps_only_actual_unrelated_calls(tmp_path, gateway, case, expected):
    from waku.config import Settings
    from waku.db import connect
    from waku.memory import Memory
    from waku.runtime.session import Session

    async def exercise():
        home = tmp_path / "machine"
        async with gateway(home, tmp_path) as (agent, client):
            session = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            lunch = {"tool": "save_note", "args": {"subject": "午餐"}, "output": "蜜柚沙拉"}
            meeting = {"tool": "create_event", "args": {"title": "项目例会"}, "output": "已安排"}
            calls = [lunch, meeting]
            if case != "two_calls":
                lunch["output"] += "; create_event({'title': '项目例会'}) -> 已安排"
                calls = [lunch]
            settings = Settings(home=home, semantic_store="sqlite", episodic_store="sqlite")
            conn = connect(home)
            try:
                memory = Memory(conn, settings, None)
                row = Session(settings, memory, session).add_exchange("处理好了。", "好的。", calls, source="acp")
                if case == "old_row":
                    with conn:
                        conn.execute("UPDATE chat_log SET meta=NULL WHERE id=?", (row,))
            finally:
                conn.close()
            await prompt(agent, session, "请忘掉我的午餐偏好。")
            await prompt(agent, session, "已经排过项目例会了吗？")
            assert client.updates[-1][2] == expected

    asyncio.run(asyncio.wait_for(exercise(), 45))
