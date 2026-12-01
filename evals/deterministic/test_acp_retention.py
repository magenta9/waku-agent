"""Both configuration surfaces change one private archive policy."""
import asyncio
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from evals.fixtures.acp_project import acp_project_chat, acp_project_gateway, git  # noqa: F401


@pytest.mark.parametrize("surface", ["chat", "config"])
def test_shortening_needs_a_counted_confirmation_and_extending_is_immediate(tmp_path, chat, gateway, surface):
    repo, home = tmp_path / "repo", tmp_path / "home"
    git("init", repo)

    async def command(*args):
        if surface == "chat":
            message = "请把远端对话原文保留期改成7天。" if args == ("7",) else "/retention " + " ".join(args)
            return await chat(home, repo, message)
        env = {"HOME": str(home), "WAKU_HOME": str(home), "PATH": os.defpath,
               "SUPABASE_URL": gateway.endpoint, "SUPABASE_SERVICE_KEY": "test",
               "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "waku", "config", "retention", *args],
                                         cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
        return result.stdout

    async def exercise():
        await chat(home, repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。" + "x" * 2500)
        old = set(gateway.archive["rows"])
        assert len(old) > 2
        gateway.archive["day"] += 5
        await chat(home, repo, "谢谢。")
        gateway.archive["day"] += 5
        preview = await command("7")
        assert "2 messages" in preview and "30 days" in preview
        token = re.search(r"confirm ([0-9a-f-]+)", preview)[1]
        assert old <= gateway.archive["rows"].keys()
        assert "30 days" in await command("cancel", token)
        assert old <= gateway.archive["rows"].keys()
        preview = await command("7")
        token = re.search(r"confirm ([0-9a-f-]+)", preview)[1]
        gateway.archive["day"] += 3
        revised = await command("confirm", token)
        assert "4 messages" in revised and "30 days" in revised
        assert old <= gateway.archive["rows"].keys()
        assert "no longer current" in await command("confirm", token)
        fresh_token = re.search(r"confirm ([0-9a-f-]+)", revised)[1]
        assert fresh_token != token
        assert "7 days" in await command("confirm", fresh_token)
        assert old.isdisjoint(gateway.archive["rows"])
        assert "45 days" in await command("45")
        assert "45 days" in await command()
        assert "蓝莓部署" in await chat(tmp_path / "fresh", repo, "我们为什么选择数据库？")
        with sqlite3.connect(home / "state.db") as conn:
            assert conn.execute("SELECT 1 FROM chat_log WHERE content LIKE '%蓝莓部署%'").fetchone()

    asyncio.run(asyncio.wait_for(exercise(), timeout=100))


def test_config_and_t3_choose_the_same_personal_database(tmp_path, gateway):
    from evals.fixtures.acp_project import remote

    checkout = tmp_path / "checkout"
    legacy = checkout / ".waku"
    legacy.mkdir(parents=True)
    (legacy / "state.db").touch()
    user_home = tmp_path / "user"
    personal = user_home / ".waku"
    personal.mkdir(parents=True)
    env = {"HOME": str(user_home), "PATH": os.defpath, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    # Observe the real ACP entry point after it imports Waku and before it starts the model.
    probe = """
import os
from waku.gateway import acp
def observe(factory):
    from supabase import create_client
    from waku.ops.retention import configure
    if os.getenv("SUPABASE_URL"):
        client = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        print(configure(client, [], "/retention"))
    else:
        print("unconfigured")
acp.serve = observe
acp.main()
"""

    def check(expected):
        for args in (["-c", probe], ["-m", "waku", "config", "retention"]):
            r = subprocess.run([sys.executable, *args], cwd=checkout, env=env, capture_output=True, text=True, check=False)
            if expected is None:
                assert "days" not in r.stdout and ("unconfigured" in r.stdout or "Configure SUPABASE_URL" in r.stdout)
            else:
                assert r.returncode == 0 and f"is {expected} days" in r.stdout, r.stderr

    def settings(folder, url):
        (folder / ".env").write_text(f"SUPABASE_URL={url}\nSUPABASE_SERVICE_KEY=test\n", encoding="utf-8")

    with remote({"days": 77}) as decoy:
        settings(checkout, decoy)
        settings(user_home, decoy)
        settings(legacy, decoy)
        with (checkout / ".env").open("a") as f:
            f.write(f"WAKU_HOME={legacy}\n")
        check(None)
        settings(personal, gateway.endpoint)
        check(30)
        env["WAKU_HOME"] = str(legacy)
        check(77)
        env["WAKU_MAX_TOKENS"] = "not-a-number"
        result = subprocess.run([sys.executable, "-m", "waku", "config", "retention"], cwd=checkout,
                                env=env, capture_output=True, text=True, check=True)
        assert "is 77 days" in result.stdout


@pytest.mark.parametrize("full_width", [False, True])
def test_repeated_request_uses_a_fresh_preview(tmp_path, chat, gateway, full_width):
    async def exercise():
        home = tmp_path / "home"
        first = await chat(home, tmp_path, "请把远端对话原文保留期改成7天。")
        previous = re.search(r"confirm ([0-9a-f-]+)", first)[1]
        await chat(home, tmp_path, f"/retention cancel {previous}")
        displayed = previous.replace("4", "４", 1) if full_width else previous
        again = await chat(home, tmp_path, f"重新申请保留七天，旧码是 {displayed}")
        current = re.search(r"confirm\s+([0-9a-f-]+)", again)[1]
        assert current != previous and gateway.archive["pending"]["ticket"] == current

    asyncio.run(exercise())


def test_cancel_after_retention_confirmation_returns_the_committed_result(tmp_path, gateway):
    from threading import Event

    from acp.schema import TextContentBlock

    from evals.fixtures.acp_project import prompt

    async def exercise():
        async with gateway(tmp_path / "home", tmp_path) as (agent, client):
            session = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            await prompt(agent, session, "/retention 7")
            ticket = gateway.archive["pending"]["ticket"]
            confirmed, release = Event(), Event()
            gateway.archive.update(confirmed=confirmed, release_confirmation=release)
            turn = asyncio.create_task(agent.prompt(session_id=session, prompt=[
                TextContentBlock(text=f"/retention confirm {ticket}")]))
            try:
                assert await asyncio.to_thread(confirmed.wait, 8)
                await agent.cancel(session_id=session)
            finally:
                release.set()
            assert (await turn).stop_reason == "end_turn"
            assert "7 days" in client.updates[-1][2] and gateway.archive["days"] == 7

    asyncio.run(asyncio.wait_for(exercise(), 30))
