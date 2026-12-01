"""A disconnected personal installation continues its conversation and catches up on restart."""

import asyncio

from evals.fixtures.acp_project import acp_project_chat, acp_project_gateway, git  # noqa: F401


def test_existing_home_opens_after_sync_destinations_were_added(tmp_path, gateway, chat):
    import sqlite3

    home = tmp_path / "machine"
    home.mkdir()
    database = home / "state.db"
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE personal_sync (assistant_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                                        archive INTEGER NOT NULL);
            CREATE TABLE personal_sync_clock (singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                                              observed_at TEXT NOT NULL);
            INSERT INTO personal_sync VALUES (12, 11, 1);
            INSERT INTO personal_sync_clock VALUES (1, '2026-01-01');
            CREATE TABLE chat_log (id INTEGER PRIMARY KEY, role TEXT NOT NULL, content TEXT NOT NULL,
                                   consolidated INTEGER DEFAULT 0, created_at TEXT);
            INSERT INTO chat_log VALUES (11, 'user', 'legacy message', 0, '2026-01-01');
            INSERT INTO chat_log VALUES (12, 'assistant', 'legacy reply', 0, '2026-01-01');
            CREATE TRIGGER drop_personal_sync AFTER DELETE ON chat_log BEGIN
                DELETE FROM personal_sync WHERE assistant_id=old.id OR user_id=old.id;
            END;
        """)

    async def exercise():
        assert "没有记忆" in await chat(home, tmp_path, "早上好")
        assert "synced" in await chat(home, tmp_path, "/sync")

    asyncio.run(asyncio.wait_for(exercise(), 45))
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT * FROM personal_sync WHERE assistant_id=12").fetchone() == (12, 11, 1, "")
        assert conn.execute("SELECT observed_at FROM personal_sync_clock WHERE destination=''").fetchone() == ("2026-01-01",)
        assert conn.execute("SELECT 1 FROM personal_sync_clock WHERE destination=?", (gateway.endpoint,)).fetchone()
        assert conn.execute("SELECT content FROM chat_log WHERE id=11").fetchone() == ("legacy message",)
        conn.execute("INSERT INTO personal_distillations VALUES (11,12,'[]')")
        conn.execute("DELETE FROM chat_log WHERE id=11")
        assert not conn.execute("SELECT 1 FROM personal_distillations WHERE first_id=11").fetchone()
        assert not conn.execute("SELECT 1 FROM personal_sync WHERE assistant_id=12").fetchone()


def test_restart_recovers_a_disconnected_exchange(tmp_path, gateway, chat):
    home, repo = tmp_path / "machine", tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "https://github.com/demo/disconnected.git")
    decision = "选择数据库：选择 Supabase，因为蓝莓部署需要换机恢复。"

    async def exercise():
        gateway.archive["offline"] = True
        reply = await chat(home, repo, decision)
        assert "没有记忆" in reply and "sync pending" in reply
        assert "2 exchanges" in await chat(home, repo, "继续。")
        assert not gateway.archive["rows"]
        gateway.archive["offline"] = False
        reply = await chat(home, repo, "现在为什么选择数据库？")
        assert "蓝莓部署" in reply and "synced" in reply
        await chat(home, repo, "继续。")
        assert sum(row["content"] == decision for row in gateway.archive["rows"].values()) == 1
        assert sum("蓝莓部署" in row["text"] for row in gateway.archive["facts"]) == 1

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_idle_retry_skips_expired_originals_and_respects_remote_changes(tmp_path, gateway, chat):
    import sqlite3

    from evals.fixtures.acp_project import prompt

    repo = tmp_path / "repo"
    git("init", repo)
    offline, other = tmp_path / "offline", tmp_path / "other"
    decision = "选择数据库：选择 Supabase，因为蓝莓部署需要换机恢复。"
    old = "午餐我只吃蜜柚沙拉。默认使用英文回复。"

    async def exercise():
        gateway.archive["offline"] = True
        assert "sync pending" in await chat(offline, repo, decision)
        assert "sync pending" in await chat(offline, repo, old)
        gateway.archive["offline"] = False
        await chat(other, repo, "纠正一下，今后默认使用中文回复。", "请忘掉我的午餐偏好。")
        gateway.archive["clock_offset"] = 35 * 86400
        async with gateway(offline, repo, env_overrides={"TEST_RETRY_INTERVAL": "0.2"}) as (agent, client):
            with sqlite3.connect(offline / "state.db") as conn:
                while conn.execute("SELECT count(*) FROM personal_sync").fetchone()[0]:
                    await asyncio.sleep(0.1)
            session = (await agent.new_session(cwd=str(repo), mcp_servers=[])).session_id
            await prompt(agent, session, "/sync")
            assert "synced" in client.updates[-1][2]
        assert not any(r["content"] in (decision, old) for r in gateway.archive["rows"].values())
        assert "蓝莓部署" in await chat(other, repo, "现在为什么选择数据库？")
        assert await chat(other, repo, "Suggest a simple dinner.") == "番茄炒蛋。"
        assert not any("蜜柚" in r["text"] or "英文" in r["text"] for r in gateway.archive["facts"])

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_lost_write_ack_and_archive_opt_out_preserve_decision(tmp_path, gateway, chat):
    import json
    import sqlite3

    repo, home = tmp_path / "repo", tmp_path / "machine"
    git("init", repo)
    decision = "选择数据库：选择 Supabase，因为蓝莓部署需要换机恢复。"

    async def exercise():
        gateway.archive["drop_ack"] = "/rest/v1/rpc/keep_waku_project_decision"
        assert "sync pending" in await chat(home, repo, decision)
        assert sum("蓝莓部署" in r["text"] for r in gateway.archive["facts"]) == 1
        gateway.archive.pop("drop_ack")
        await chat(home, repo, "继续。")
        assert sum("蓝莓部署" in r["text"] for r in gateway.archive["facts"]) == 1
        gateway.archive["offline"] = True
        await chat(home, repo, "我平时默认使用中文回复。")
        gateway.archive["offline"] = False
        text = await chat(home, repo, "Suggest a simple dinner.", env_overrides={"WAKU_TRANSCRIPT_ARCHIVE": "0"})
        assert "番茄炒蛋。" in text
        assert not any(r["content"] == "我平时默认使用中文回复。" for r in gateway.archive["rows"].values())
        await chat(home, repo, "周五用蓝纸。")
        with sqlite3.connect(home / "state.db") as conn:
            meta, = conn.execute("SELECT meta FROM chat_log WHERE role='assistant' ORDER BY id DESC LIMIT 1").fetchone()
            assert json.loads(meta)["receipt"]["memory"]["kept"]

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_a_lost_forget_receipt_cannot_erase_a_later_explicit_save(tmp_path, gateway, chat):
    first, other = tmp_path / "offline", tmp_path / "other"

    async def exercise():
        gateway.archive["offline"] = True
        assert "pending" in await chat(first, tmp_path, "重新保存我的午餐习惯。")
        gateway.archive["offline"] = False
        await chat(first, tmp_path, "/sync")
        assert sum("蜜柚" in r["text"] for r in gateway.archive["facts"]) == 1
        gateway.archive["drop_ack"] = "/rest/v1/rpc/forget_waku_preference_once"
        assert "pending" in await chat(first, tmp_path, "请忘掉我的午餐偏好。")
        assert not any("蜜柚" in r["text"] for r in gateway.archive["facts"])
        await chat(other, tmp_path, "重新保存我的午餐习惯。")
        gateway.archive.pop("drop_ack")
        assert "synced" in await chat(first, tmp_path, "/sync")
        assert sum("蜜柚" in r["text"] for r in gateway.archive["facts"]) == 1

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_consolidation_commit_survives_a_crash_before_dequeue(tmp_path, gateway, chat):
    import sqlite3

    home = tmp_path / "machine"

    async def exercise():
        await chat(home, tmp_path, "周五用蓝纸。")
        with sqlite3.connect(home / "state.db") as conn:
            user, assistant = [r[0] for r in conn.execute("SELECT id FROM chat_log ORDER BY id")]
            assert conn.execute("SELECT consolidated FROM chat_log WHERE id=?", (assistant,)).fetchone() == (1,)
            conn.execute("INSERT INTO personal_sync(assistant_id,user_id,archive,destination) VALUES(?,?,0,?)",
                         (assistant, user, gateway.endpoint))
        assert "synced" in await chat(home, tmp_path, "/sync")
        with sqlite3.connect(home / "state.db") as conn:
            assert not conn.execute("SELECT 1 FROM personal_sync").fetchone()
        assert sum("蓝纸" in r["text"] for r in gateway.archive["facts"]) == 1

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_uncertain_screening_leaves_explicit_save_pending(tmp_path, gateway, chat):
    first, other = tmp_path / "first", tmp_path / "other"

    async def exercise():
        gateway.archive["offline"] = True
        await chat(first, tmp_path, "请保存我的纸张偏好。")
        gateway.archive["offline"] = False
        await chat(other, tmp_path, "请忘掉我的午餐偏好。")
        flag = first / "screen-unavailable"
        flag.touch()
        assert "pending" in await chat(first, tmp_path, "继续。")
        assert not any("紫纸" in r["text"] for r in gateway.archive["facts"])
        flag.unlink()
        assert "synced" in await chat(first, tmp_path, "/sync")
        assert sum("紫纸" in r["text"] for r in gateway.archive["facts"]) == 1

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_fast_offline_clock_cannot_forget_a_newer_other_machine_save(tmp_path, gateway, chat):
    first, other = tmp_path / "first", tmp_path / "other"

    async def exercise():
        gateway.archive["clock_offset"] = -7200
        await chat(first, tmp_path, "重新保存我的午餐习惯。")
        gateway.archive["offline"] = True
        await chat(first, tmp_path, "请忘掉我的午餐偏好。")
        gateway.archive["offline"] = False
        await chat(other, tmp_path, "重新保存我的午餐习惯。")
        await chat(first, tmp_path, "/sync")
        assert sum("蜜柚" in r["text"] for r in gateway.archive["facts"]) == 1

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_explicit_and_extracted_project_decisions_share_one_write(tmp_path, gateway, chat):
    home, repo = tmp_path / "machine", tmp_path / "repo"
    git("init", repo)

    async def exercise():
        gateway.archive["offline"] = True
        await chat(home, repo, "请记住蓝莓部署选择数据库 Supabase 以便换机恢复。另一个决定是保留三份回滚包。")
        gateway.archive["offline"] = False
        await chat(home, repo, "/sync")
        await chat(home, repo, "/sync")
        project = [r["text"] for r in gateway.archive["facts"] if (r["memory_scope"] or "").startswith("repo-")]
        assert sum("蓝莓部署" in text for text in project) == 1
        assert sum("回滚包" in text for text in project) == 1

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_delayed_project_note_excludes_forgotten_personal_reason(tmp_path, gateway, chat):
    first, other, repo = tmp_path / "first", tmp_path / "other", tmp_path / "repo"
    git("init", repo)

    async def exercise():
        gateway.archive["offline"] = True
        await chat(first, repo, "保存供餐决定和理由。")
        gateway.archive["offline"] = False
        await chat(other, repo, "请忘掉我的午餐偏好。")
        flag = first / "screen-unavailable"
        flag.touch()
        assert "pending" in await chat(first, repo, "/sync")
        assert not any("蜜柚" in r["text"] for r in gateway.archive["facts"])
        flag.unlink()
        assert "synced" in await chat(first, repo, "/sync")
        project = [r["text"] for r in gateway.archive["facts"] if (r["memory_scope"] or "").startswith("repo-")]
        assert project == ["供餐选甲方。"]
        recalled = await chat(other, repo, "供餐决定是什么？")
        assert "甲方" in recalled and "蜜柚" not in recalled

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_forget_between_project_commit_and_its_receipt_scrubs_the_remote_row(tmp_path, gateway, chat):
    first, other, repo = tmp_path / "first", tmp_path / "other", tmp_path / "repo"
    git("init", repo)

    async def exercise():
        for message, expected in (("保存供餐决定和理由。", "供餐选甲方。"), ("保存项目午餐。", "")):
            gateway.archive["drop_ack"] = "/rest/v1/rpc/keep_waku_project_decision"
            assert "pending" in await chat(first, repo, message)
            leaked = [r for r in gateway.archive["facts"] if "蜜柚" in r["text"]]
            assert len(leaked) == 1
            key = leaked[0]["chunk_id"]
            await chat(other, repo, "请忘掉我的午餐偏好。")
            assert "蜜柚" not in await chat(other, repo, "供餐决定是什么？")
            gateway.archive.pop("drop_ack")
            await chat(first, repo, "/sync")
            clean = [r for r in gateway.archive["facts"] if r["chunk_id"] == key]
            assert [r["text"] for r in clean] == ([expected] if expected else [])
            if clean:
                assert clean[0]["embedding"][0] == 0.1
            assert "蜜柚" not in await chat(other, repo, "供餐决定是什么？")

    asyncio.run(asyncio.wait_for(exercise(), 60))
