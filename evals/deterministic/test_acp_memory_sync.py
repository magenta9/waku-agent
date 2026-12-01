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
            CREATE TABLE personal_sync_actions (
                id INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL, scope TEXT NOT NULL,
                operation TEXT NOT NULL, subject TEXT NOT NULL, content TEXT NOT NULL, observed_at TEXT NOT NULL,
                trusted INTEGER NOT NULL
            );
            INSERT INTO personal_sync_actions VALUES (1,'legacy-note','default','personal','personal',
                                                      '纸张','旧安装使用紫纸。','2026-01-01T00:00:00+00:00',1);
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
        status = await chat(home, tmp_path, "/sync")
        assert "2 pending memory writes" in status and "Memory synced." not in status
        assert f"/sync bind {gateway.endpoint}" in status
        assert "Confirm the original Supabase URL" in await chat(home, tmp_path, "/sync bind https://elsewhere.test")
        assert not any(row["content"] == "legacy message" for row in gateway.archive["rows"].values())
        assert not any("紫纸" in row["text"] for row in gateway.archive["facts"])

    asyncio.run(asyncio.wait_for(exercise(), 45))
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT assistant_id,user_id,archive,destination FROM personal_sync WHERE assistant_id=12").fetchone() == (12, 11, 1, "")
        assert conn.execute("SELECT observed_at FROM personal_sync_clock WHERE destination=''").fetchone() == ("2026-01-01",)
        assert conn.execute("SELECT 1 FROM personal_sync_clock WHERE destination=?", (gateway.endpoint,)).fetchone()
        assert conn.execute("SELECT content FROM chat_log WHERE id=11").fetchone() == ("legacy message",)
        conn.execute("INSERT INTO personal_distillations VALUES (11,12,'[]')")
    assert "synced" in asyncio.run(chat(home, tmp_path, f"/sync bind {gateway.endpoint}"))
    assert any("紫纸" in row["text"] for row in gateway.archive["facts"])
    with sqlite3.connect(database) as conn:
        assert not conn.execute("SELECT 1 FROM personal_sync_actions WHERE request_id='legacy-note'").fetchone()
        assert not conn.execute("SELECT 1 FROM personal_sync WHERE assistant_id=12").fetchone()
        assert conn.execute("SELECT consolidated FROM chat_log WHERE id=12").fetchone() == (1,)
        assert not conn.execute("SELECT 1 FROM personal_distillations WHERE first_id=11").fetchone()
        assert not conn.execute("SELECT 1 FROM personal_sync_clock WHERE destination=''").fetchone()


def test_restart_recovers_a_disconnected_exchange(tmp_path, gateway, chat):
    home, repo = tmp_path / "machine", tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "https://github.com/demo/disconnected.git")
    decision = "选择数据库：选择 Supabase，因为蓝莓部署需要换机恢复。"

    async def exercise():
        await chat(home, repo, "早上好")
        gateway.archive["offline"] = True
        reply = await chat(home, repo, decision)
        assert "没有记忆" in reply and "sync pending" in reply
        assert "2 exchanges" in await chat(home, repo, "继续。")
        assert not any(row["content"] == decision for row in gateway.archive["rows"].values())
        gateway.archive["offline"] = False
        assert "synced" in await chat(home, repo, "/sync")
        reply = await chat(home, repo, "现在为什么选择数据库？")
        assert "蓝莓部署" in reply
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
        text = await chat(home, repo, "/sync", "Suggest a simple dinner.", env_overrides={"WAKU_TRANSCRIPT_ARCHIVE": "0"})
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


def test_user_can_chat_while_another_threads_recovery_is_blocked(tmp_path, gateway, chat):
    from threading import Event

    from evals.fixtures.acp_project import prompt

    home = tmp_path / "machine"
    backlog = "旧会话的待归档消息。"

    async def exercise():
        await chat(home, tmp_path, "早上好")
        gateway.archive["offline"] = True
        assert "pending" in await chat(home, tmp_path, backlog)
        gateway.archive.update(offline=False, hold_restore=backlog, retry_started=Event(), release_retry=Event())
        async with gateway(home, tmp_path, env_overrides={"TEST_RETRY_INTERVAL": "0.1"}) as (agent, client):
            try:
                assert await asyncio.to_thread(gateway.archive["retry_started"].wait, 10)
                session = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
                await asyncio.wait_for(prompt(agent, session, "周五用蓝纸。"), timeout=10)
                assert "sync pending" in client.updates[-1][2]
                assert any("蓝纸" in r["text"] for r in gateway.archive["facts"])
            finally:
                gateway.archive["release_retry"].set()
        assert "synced" in await chat(home, tmp_path, "/sync")
        assert sum(r["content"] == backlog for r in gateway.archive["rows"].values()) == 1

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_recovery_uses_server_time_for_online_and_offline_turns_with_a_fast_local_clock(tmp_path, gateway, chat):
    import sqlite3

    home = tmp_path / "machine"
    # An archive outage leaves an online turn with a trusted observation.
    online = "周五用蓝纸。"
    offline = "离线原话。"

    async def exercise():
        gateway.archive["clock_offset"] = -31 * 86400
        gateway.archive["archiving_unavailable"] = True
        assert "pending" in await chat(home, tmp_path, online)
        gateway.archive["offline"] = True
        assert "pending" in await chat(home, tmp_path, offline)
        unknown = "第一次连接前的离线原话。"
        fresh = tmp_path / "first-contact"
        assert "pending" in await chat(fresh, tmp_path, unknown)
        gateway.archive["embedded"].clear()
        gateway.archive.update(offline=False, archiving_unavailable=False, clock_offset=0)
        with sqlite3.connect(home / "state.db") as conn:
            assert conn.execute("SELECT count(*) FROM personal_sync WHERE archive=1").fetchone() == (2,)
            conn.execute("UPDATE chat_log SET created_at='2099-01-01 00:00:00'")
        assert "synced" in await chat(fresh, tmp_path, "/sync")
        assert not any(r["content"] == unknown for r in gateway.archive["rows"].values())
        assert "synced" in await chat(home, tmp_path, "/sync")
        assert not any(r["content"] in (online, offline) for r in gateway.archive["rows"].values())
        assert offline not in gateway.archive["embedded"]
        assert any("蓝纸" in r["text"] for r in gateway.archive["facts"])

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_pending_forget_blocks_recall_until_background_recovery_can_apply_it(tmp_path, gateway, chat):
    home = tmp_path / "machine"

    async def exercise():
        await chat(home, tmp_path, "重新保存我的午餐习惯。")
        gateway.archive["offline"] = True
        assert "pending" in await chat(home, tmp_path, "请忘掉我的午餐偏好。")
        gateway.archive.update(offline=False, drop_ack="/rest/v1/rpc/waku_forget_candidates")
        assert any("蜜柚" in r["text"] for r in gateway.archive["facts"])
        gateway.archive["calls"].clear()
        reply = await chat(home, tmp_path, "我有什么饮食习惯？")
        assert "pending" in reply and "蜜柚" not in reply
        assert "facts" not in gateway.archive["calls"]
        gateway.archive.pop("drop_ack")
        assert "synced" in await chat(home, tmp_path, "/sync")
        assert not any("蜜柚" in r["text"] for r in gateway.archive["facts"])

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_unconfirmed_forget_blocks_search_and_save_until_retry(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace
    from unittest.mock import Mock

    from waku.db import connect
    from waku.memory import sync
    from waku.tools import notes
    from waku.tools.memory_admin import make_manage_memory_tool

    forget = Mock(return_value=None)
    keep = Mock(return_value=True)
    personal = SimpleNamespace(session_id="thread", scope="personal", started_at="2026-01-01", trusted_time=True,
                               project=None, available=True, forgotten=[], forget=forget, keep=keep)
    with closing(connect(tmp_path)) as conn:
        memory = SimpleNamespace(conn=conn, facts=SimpleNamespace(destination="db"), episodes=None, personal=personal)
        manage = make_manage_memory_tool(memory).fn
        save = notes.make_tool(conn, memory, scoped=True).fn
        assert "pending" in manage("forget", subject="lunch")
        assert "unavailable" in manage("search", query="lunch")
        assert "pending" in save("lunch", "salad", "personal")
        keep.assert_not_called()

        personal.available = True
        sync.drain(memory, personal)
        assert forget.call_count == 2
        keep.assert_not_called()
        queued = conn.execute("SELECT operation FROM personal_sync_actions ORDER BY id")
        assert [row[0] for row in queued] == ["forget", "personal"]


def test_active_threads_do_not_consume_the_background_batch_limit(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace

    from waku.db import connect
    from waku.memory import sync

    delivered = []
    monkeypatch.setattr(sync, "apply_action", lambda memory, personal, row: delivered.append(("action", row["session_id"])))
    monkeypatch.setattr(sync, "_deliver_exchange", lambda memory, personal, row: delivered.append(("exchange", row["session_id"])))
    with closing(connect(tmp_path)) as conn:
        for number, session in enumerate(["busy"] * 32 + ["idle"]):
            user, assistant = (conn.execute("INSERT INTO chat_log(role,content,session_id) VALUES(?,'queued',?)",
                                           (role, session)).lastrowid for role in ("user", "assistant"))
            conn.execute("INSERT INTO personal_sync(assistant_id,user_id,archive,destination) VALUES(?,?,0,'db')",
                         (assistant, user))
            conn.execute("INSERT INTO personal_sync_actions(request_id,destination,session_id,scope,operation,"
                         "subject,content,observed_at,trusted) VALUES(?,'db',?,'personal','personal','test','','2026-01-01',1)",
                         (str(number), session))
        conn.commit()
        memory = SimpleNamespace(conn=conn, facts=SimpleNamespace(destination="db"), transcripts=None)
        sync.drain(memory, SimpleNamespace(available=True), active_sessions=lambda: ("busy",))
    assert delivered == [("action", "idle"), ("exchange", "idle")]

def test_offline_resave_after_acknowledged_forget_survives_reconnection(tmp_path, gateway, chat):
    home = tmp_path / "writer"

    async def exercise():
        await chat(home, tmp_path, "重新保存我的午餐习惯。")
        await chat(home, tmp_path, "请忘掉我的午餐偏好。")
        assert all("蜜柚" not in row["text"] for row in gateway.archive["facts"])
        gateway.archive["offline"] = True
        assert "pending" in await chat(home, tmp_path, "重新保存我的午餐习惯。")
        gateway.archive["offline"] = False
        for _ in range(2):
            assert "synced" in await chat(home, tmp_path, "/sync")
        assert "蜜柚" in await chat(tmp_path / "fresh", tmp_path, "我有什么饮食习惯？")
        assert sum("蜜柚" in row["text"] for row in gateway.archive["facts"]) == 1

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_repeatedly_unresolved_saves_do_not_starve_a_forget_or_another_save(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace

    from waku.db import connect
    from waku.memory import sync

    done = []
    with closing(connect(tmp_path)) as conn:
        for n in range(34):
            operation = "forget" if n == 32 else "personal"
            conn.execute("INSERT INTO personal_sync_actions(request_id,destination,session_id,scope,operation,"
                         "subject,content,observed_at,trusted) VALUES(?,'db','thread','personal',?,'topic','','now',1)",
                         (str(n), operation))
        conn.commit()

        def classify(memory, personal, row):
            if int(row["request_id"]) < 32:
                return None
            done.append(row["request_id"])
            with conn:
                conn.execute("DELETE FROM personal_sync_actions WHERE id=?", (row["id"],))
            return True

        monkeypatch.setattr(sync, "apply_action", classify)
        memory = SimpleNamespace(conn=conn, facts=SimpleNamespace(destination="db"), transcripts=None)
        for _ in range(2):
            sync.drain(memory, SimpleNamespace(available=True))
        assert done == ["32", "33"]
        assert sync.action_count(memory) == 32

def test_background_sync_respects_forget_from_busy_thread_or_unknown_destination(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace
    from unittest.mock import Mock

    from waku.db import connect
    from waku.memory import sync

    apply = Mock()
    monkeypatch.setattr(sync, "apply_action", apply)
    with closing(connect(tmp_path)) as conn:
        for operation, session in (("personal", "idle"), ("forget", "busy")):
            conn.execute("INSERT INTO personal_sync_actions(request_id,destination,session_id,scope,operation,"
                         "subject,content,observed_at,trusted) VALUES(?,'db',?,'personal',?,'topic','','now',1)",
                         (operation, session, operation))
        conn.commit()
        memory = SimpleNamespace(conn=conn, facts=SimpleNamespace(destination="db"), transcripts=None)
        for destination in ("db", ""):
            with conn:
                conn.execute("UPDATE personal_sync_actions SET destination=? WHERE operation='forget'", (destination,))
            sync.drain(memory, SimpleNamespace(available=True), active_sessions=lambda: {"busy"})
            apply.assert_not_called()
