"""Drive the same stdio protocol as T3 with a scripted Waku model."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from evals.fixtures.acp_project import Client

SCRIPTED_GATEWAY = """
import os
from pathlib import Path
from types import SimpleNamespace
from evals.helpers import make_waku, response, text_block, tool_block
from waku.gateway.acp import serve
def answer(**request):
    messages = request['messages']
    if request.get('tools'):
        last = messages[-1]['content']
        if last == '查日历':
            return response([tool_block('list_events', {})], stop_reason='tool_use')
        if isinstance(last, list) and any(block.get('type') == 'tool_result' for block in last):
            return response([text_block('已核对。')])
        text = '|'.join(str(row['content']) for row in messages if row['role'] == 'user')
    else:
        text = '{"retrieve": false}'
    return response([text_block(text)])
def factory():
    return make_waku(Path(os.environ['WAKU_HOME']), client=SimpleNamespace(
        messages=SimpleNamespace(create=answer)), semantic_store='sqlite', consolidate_every=999)
serve(factory)
"""


def test_missing_acp_extra_explains_how_to_install_it(tmp_path):
    result = subprocess.run(
        [sys.executable, "-S", "-c", "from waku.gateway.acp import main; main()"],
        cwd=tmp_path,
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[2]), "WAKU_HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "waku-agent[acp]" in result.stderr
    assert "Traceback" not in result.stderr


def test_waku_threads_resume_without_sharing_working_history(tmp_path):
    acp = pytest.importorskip("acp")
    from acp.schema import TextContentBlock

    async def exercise():
        client = Client()
        env = {
            "WAKU_HOME": str(tmp_path),
            "HOME": str(tmp_path),
            "PATH": str(Path(sys.prefix) / "bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "PYTHON_DOTENV_DISABLED": "1",
            "WAKU_HISTORY_TURNS": "1",
        }

        def launch():
            return acp.spawn_agent_process(client, sys.executable, "-c", SCRIPTED_GATEWAY, env=env, cwd=tmp_path)

        async def ask(agent, session, text):
            result = await agent.prompt(session_id=session, prompt=[TextContentBlock(text=text)])
            assert result.stop_reason == "end_turn"
            thread, kind, answer = client.updates[-1]
            assert (thread, kind) == (session, "agent_message_chunk")
            return answer

        async with launch() as (agent, _):
            hello = await agent.initialize(protocol_version=1)
            assert hello.agent_capabilities.load_session
            a = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            b = (await agent.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
            assert "茉莉" in await ask(agent, a, "茉莉")
            assert "茉莉" not in await ask(agent, b, "水仙")
            reply = await ask(agent, a, "接着说")
            assert "茉莉" in reply and "水仙" not in reply
            assert await ask(agent, a, "查日历") == "已核对。"

        async with launch() as (agent, _):
            await agent.initialize(protocol_version=1)
            client.updates.clear()
            await agent.load_session(session_id=a, cwd=str(tmp_path), mcp_servers=[])
            assert client.updates[-1] == (a, "agent_message_chunk", "已核对。")
            assert client.updates[0] == (a, "user_message_chunk", "茉莉")
            reply = await ask(agent, a, "继续")
            assert "查日历" in reply and "茉莉" not in reply

    asyncio.run(asyncio.wait_for(exercise(), timeout=40))


def test_cancel_during_session_open_preserves_retention_preview():
    from threading import Event
    from unittest.mock import Mock

    pytest.importorskip("acp")
    from waku.gateway.acp import TurnCancelled, WakuAgent

    cancel = Event()
    waku = Mock()
    waku.open_project_session.side_effect = lambda *args: cancel.set()
    agent = WakuAgent(lambda: waku, None, None)
    agent.active["thread"] = Path.cwd()
    with pytest.raises(TurnCancelled):
        agent._respond("thread", "/retention confirm ticket", cancel)
    waku.respond.assert_not_called()
