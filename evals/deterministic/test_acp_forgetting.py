"""Forget a preference across installations without erasing its source exchange."""
import asyncio
import sqlite3
from threading import Event

import pytest

from evals.fixtures.acp_project import (  # noqa: F401
    acp_project_chat,
    acp_project_gateway,
    acp_unscoped_facts,
    git,
    prompt,
)


def test_forget_hides_a_legacy_fact_that_states_the_preference(tmp_path, gateway, chat, no_project_facts):
    gateway.archive["facts"].append({
        "id": 90, "chunk_id": "legacy-lunch", "source": "午餐偏好",
        "text": "午餐只吃蜜柚沙拉。", "memory_scope": None,
    })

    gateway.archive["facts"].append({
        "id": 91, "chunk_id": "legacy-mixed", "source": "午餐偏好",
        "text": "午餐只吃蜜柚沙拉。周五用蓝纸。", "memory_scope": None,
    })

    async def exercise():
        await chat(tmp_path / "home", tmp_path, "请忘掉我的午餐偏好。")
        recalled = await chat(tmp_path / "fresh", tmp_path, "我有什么饮食习惯？")
        assert "蜜柚" not in recalled and "午餐" not in recalled
        assert "周五用蓝纸" in recalled and "旧资料没有项目出处" in recalled
        facts = no_project_facts
        for results in (facts.search("饮食"), facts.search_with_ids("饮食"), facts.list()):
            assert "蜜柚" not in str(results) and "午餐" not in str(results)
            assert "周五用蓝纸" in str(results) and "旧资料没有项目出处" in str(results)
        assert any(r["chunk_id"] == "legacy-lunch" and "蜜柚" in r["text"] for r in gateway.archive["facts"])

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_deleting_a_personal_fact_without_a_project_blocks_replay(tmp_path, gateway, chat, no_project_facts):
    home = tmp_path / "home"

    async def exercise():
        await chat(tmp_path / "writer", tmp_path, "午餐我只吃蜜柚沙拉。")
        lunch = next(row for row in gateway.archive["facts"] if "蜜柚" in row["text"])
        gateway.archive["offline"] = True
        pending = await chat(home, tmp_path, "午餐我只吃蜜柚沙拉。汇报时我喜欢先看结论。")
        assert "sync pending" in pending
        gateway.archive["offline"] = False
        assert no_project_facts.delete(lunch["id"])
        assert not any("蜜柚" in row["text"] for row in gateway.archive["facts"])
        assert "synced" in await chat(home, tmp_path, "/sync")
        texts = [row["text"] for row in gateway.archive["facts"]]
        assert not any("蜜柚" in text for text in texts)
        assert any("先看结论" in text for text in texts)

    asyncio.run(asyncio.wait_for(exercise(), 45))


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
                conn.execute("INSERT INTO chat_log(role,content,session_id,memory_scope,created_at,memory_destination) "
                             "VALUES('user',?,?,?,'2099-01-01',?)", ("午餐我只吃蜜柚沙拉而周五用蓝纸。Lead with conclusions. Then show evidence.", late, scope, gateway.endpoint))
            failure = home / "screen-unavailable"
            failure.touch()
            await prompt(agent, late, "继续。")
            with sqlite3.connect(home / "state.db") as conn:
                assert conn.execute("SELECT consolidated FROM chat_log WHERE session_id=? ORDER BY id LIMIT 1", (late,)).fetchone() == (0,)
            failure.unlink()
            await prompt(agent, late, "再继续。")
            await prompt(agent, late, "/sync")
        recent = await chat(fresh, repo, archive)
        assert "蜜柚沙拉" not in recent and "先看结论" in recent
        kept = await chat(fresh, repo, facts)
        assert "蜜柚沙拉" not in kept and "先看结论" in kept and "周五用蓝纸" in kept
        assert "Lead with conclusions. Then show evidence." in kept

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
                with conn:
                    conn.execute("UPDATE chat_log SET memory_destination=?,memory_scope='personal' WHERE session_id=?",
                                 (gateway.endpoint, session))
                if case == "old_row":
                    with conn:
                        conn.execute("UPDATE chat_log SET meta=NULL WHERE id=?", (row,))
            finally:
                conn.close()
            await prompt(agent, session, "请忘掉我的午餐偏好。")
            await prompt(agent, session, "已经排过项目例会了吗？")
            assert client.updates[-1][2] == expected

    asyncio.run(asyncio.wait_for(exercise(), 45))

def test_forget_scrubs_synced_project_decisions_in_other_repositories(tmp_path, gateway, chat):
    repo, second = tmp_path / "first-repo", tmp_path / "other-repo"
    git("init", repo)
    git("init", second)
    home = tmp_path / "writer"

    async def exercise():
        await chat(home, repo, "保存供餐决定和理由。")
        await chat(home, second, "保存项目午餐。", "午餐我只吃蜜柚沙拉。")
        with sqlite3.connect(home / "state.db") as conn:
            assert conn.execute("select count(*) from personal_sync_actions").fetchone() == (0,)
            assert conn.execute("select count(*) from personal_sync").fetchone() == (0,)
        facts = gateway.archive["facts"]
        project = [r for r in facts if (r["memory_scope"] or "").startswith("repo-")]
        assert len({r["memory_scope"] for r in project}) == 2
        assert all("蜜柚" in r["text"] and r["embedding"][0] == 0.2 for r in project)
        raw = {k: r.copy() for k, r in gateway.archive["rows"].items() if r["content"] == "午餐我只吃蜜柚沙拉。"}
        assert raw
        other = tmp_path / "other-machine"
        other.mkdir()
        flag = other / "screen-unavailable"
        flag.touch()
        assert "pending" in await chat(other, tmp_path, "请忘掉我的午餐偏好。")
        assert any(r["memory_scope"] == "personal" and "蜜柚" in r["text"] for r in facts)
        assert all("蜜柚" in r["text"] for r in project)
        flag.unlink()
        assert "synced" in await chat(other, tmp_path, "/sync")
        remaining = [r for r in facts if (r["memory_scope"] or "").startswith("repo-")]
        assert [(r["source"], r["text"], r["embedding"][0]) for r in remaining] == [("供餐", "供餐选甲方。", 0.1)]
        assert all(gateway.archive["rows"][k] == r for k, r in raw.items())

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_offline_forget_removes_old_history_and_keeps_newer_values(tmp_path, gateway, chat):
    first, other = tmp_path / "first", tmp_path / "other"

    async def exercise():
        await chat(first, tmp_path, "重新保存我的午餐习惯。", "继续。")
        gateway.archive["offline"] = True
        assert "pending" in await chat(first, tmp_path, "请忘掉我的午餐偏好。")
        gateway.archive["offline"] = False
        await chat(other, tmp_path, "午餐改吃面条。", "午餐改吃炒饭。")
        assert {r["content"] for r in gateway.archive["history"]} == {"午餐只吃蜜柚沙拉。", "午餐改吃面条。"}
        assert "synced" in await chat(first, tmp_path, "/sync")
        assert [r["content"] for r in gateway.archive["history"]] == ["午餐改吃面条。"]
        assert "炒饭" in await chat(other, tmp_path, "我现在午餐吃什么？")
        answer = await chat(other, tmp_path, "我以前的午餐习惯是什么？")
        assert "面条" in answer and "蜜柚" not in answer

    asyncio.run(asyncio.wait_for(exercise(), 60))

def test_pre_upgrade_forget_screens_former_values_that_remain_on_disk(tmp_path, gateway, chat):
    async def exercise():
        await chat(tmp_path / "first", tmp_path, "请忘掉我的午餐偏好。")
        gateway.archive["history"].append({"id": 1, "fact_id": 2, "subject": "午餐偏好", "content": "蜜柚沙拉",
                                          "replaced_at": "2025-01-03T00:00:00+00:00"})
        answer = await chat(tmp_path / "fresh", tmp_path, "我以前的午餐习惯是什么？")
        assert "No recorded former value" in answer and "蜜柚" not in answer

    asyncio.run(asyncio.wait_for(exercise(), 45))

def test_cli_prompt_respects_forget_for_soul_rules_learned_in_personal_home(tmp_path, gateway, chat, monkeypatch):
    from types import SimpleNamespace

    from evals.fixtures.personal_acp_peer import answer
    from waku.config import Settings
    from waku.db import connect
    from waku.memory import Memory
    from waku.runtime.session import Session
    from waku.tools.memory_admin import make_update_soul_tool

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SUPABASE_URL", gateway.endpoint)
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "test")
    monkeypatch.setenv("WAKU_HOME", str(home))
    monkeypatch.setenv("WAKU_OLLAMA_EMBED_MODEL", "qwen3-embedding:4b")
    settings = Settings(home=home, semantic_store="supabase", personal_memory=True)
    writer = make_update_soul_tool(settings)
    writer.fn("午餐只吃蜜柚沙拉。")
    writer.fn("周五用蓝纸。")
    asyncio.run(chat(home, tmp_path, "请忘掉我的午餐偏好。"))
    conn = connect(home)
    try:
        memory = Memory(conn, settings, SimpleNamespace(messages=SimpleNamespace(create=answer)))
        monkeypatch.setattr(memory, "gated_retrieve", lambda *a, **kw: "")
        system = Session(settings, memory).build_system("早上好")
        assert "周五用蓝纸" in system and "蜜柚" not in system
    finally:
        conn.close()
