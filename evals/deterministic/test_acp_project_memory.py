"""Talk to two fresh ACP installations backed by one in-process Supabase stand-in."""

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from evals.deterministic.test_acp_gateway import Client

PEER = Path(__file__).resolve().parents[1] / "fixtures" / "personal_acp_peer.py"


@contextmanager
def remote():
    rows = [{"id": 1, "chunk_id": "old", "source": "旧事实", "text": "旧资料没有项目出处。", "memory_scope": None}]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, obj):
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def selected(self):
            params = parse_qs(urlsplit(self.path).query)
            result = rows
            if "id" in params:
                result = [r for r in result if f"eq.{r['id']}" == params["id"][0]]
            if "or" in params:
                scopes = re.fullmatch(r"\(memory_scope.is.null,memory_scope.in.\(([^()]+)\)\)", params["or"][0])
                assert scopes
                result = [r for r in result if r["memory_scope"] is None or r["memory_scope"] in scopes[1].split(",")]
            if "memory_scope" in params:
                scopes = params["memory_scope"][0].removeprefix("in.(").removesuffix(")").split(",")
                result = [r for r in result if r["memory_scope"] in scopes]
            return result

        def do_GET(self):
            self.reply(self.selected())

        def do_PATCH(self):
            updated = self.selected()
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            for row in updated:
                row.update(body)
            self.reply(updated)

        def do_DELETE(self):
            deleted = self.selected()
            rows[:] = [r for r in rows if r not in deleted]
            self.reply(deleted)

        def do_POST(self):
            path = urlsplit(self.path).path
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if path == "/v1/embeddings":
                self.reply({"model": "qwen3-embedding:4b", "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1] * 1536}]})
            elif path == "/rest/v1/rag_chunks":
                row = dict(body, id=len(rows) + 1)
                if not any(old["chunk_id"] == row["chunk_id"] for old in rows):
                    rows.append(row)
                self.reply([row])
            elif path == "/rest/v1/rpc/match_personal_facts":
                visible = [r for r in rows if r["memory_scope"] in (None, "personal", body["project_scope"])]
                self.reply(visible[:body["match_count"]])
            elif path == "/rest/v1/rpc/match_chunks":
                self.reply(rows[:body["match_count"]])
            else:
                self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def git(*args):
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True)


@pytest.fixture
def gateway():
    acp = pytest.importorskip("acp")
    pytest.importorskip("supabase")
    with remote() as endpoint:
        @asynccontextmanager
        async def connect(home, folder, personal=True):
            home.mkdir(exist_ok=True)
            env = {
                "WAKU_HOME": str(home), "HOME": str(home), "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "PYTHON_DOTENV_DISABLED": "1",
                "SUPABASE_URL": endpoint, "SUPABASE_SERVICE_KEY": "test",
                "WAKU_OLLAMA_EMBED_MODEL": "qwen3-embedding:4b", "WAKU_PERSONAL_MEMORY": "1" if personal else "0",
            }
            client = Client()
            async with acp.spawn_agent_process(client, sys.executable, str(PEER), env=env, cwd=folder) as (agent, _):
                await agent.initialize(protocol_version=1)
                yield agent, client

        yield connect


async def prompt(agent, session, question):
    from acp.schema import TextContentBlock

    result = await agent.prompt(session_id=session, prompt=[TextContentBlock(text=question)])
    assert result.stop_reason == "end_turn"


@pytest.fixture
def chat(gateway):
    async def send(home, folder, *questions, personal=True):
        async with gateway(home, folder, personal) as (agent, client):
            session = await agent.new_session(cwd=str(folder), mcp_servers=[])
            for question in questions:
                await prompt(agent, session.session_id, question)
            return client.updates[-1][2]

    return send


def test_project_scope_across_installations_branches_worktrees_and_forks(tmp_path, chat):
    repo = tmp_path / "machine-one"
    clone = tmp_path / "machine-two"
    git("init", repo)
    git("-C", repo, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    git("-C", repo, "remote", "add", "origin", "git@github.com:demo/blueberry.git")
    git("clone", repo, clone)
    git("-C", clone, "remote", "set-url", "origin", "https://github.com/demo/blueberry.git")

    tree = tmp_path / "worktree"
    git("-C", repo, "worktree", "add", "-b", "new-work", tree)
    fork = tmp_path / "fork"
    git("clone", repo, fork)
    git("-C", fork, "remote", "set-url", "origin", "git@github.com:someone-else/blueberry.git")
    plain = tmp_path / "notes"
    plain.mkdir()

    async def exercise():
        await chat(tmp_path / "first", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。我喜欢先看结论。")
        answer = await chat(tmp_path / "fresh", clone, "为什么选择这个数据库，汇报要怎么写？")
        assert "蓝莓部署" in answer and "先看结论" in answer
        assert "legacy fact; project unknown: 旧事实" in answer
        git("-C", repo, "switch", "-c", "another-branch")
        for same in (tree, repo):
            answer = await chat(tmp_path / "another", same, "我们决定用什么，为什么？")
            assert "蓝莓部署" in answer
        for other in (fork, plain):
            answer = await chat(tmp_path / "fresh", other, "这里的项目决定和个人习惯是什么？")
            assert "蓝莓部署" not in answer
            assert "先看结论" in answer
            assert "legacy fact; project unknown: 旧事实" in answer
        from_tool = await chat(tmp_path / "fresh", fork, "请用工具查旧记录")
        assert "先看结论" in from_tool and "蓝莓部署" not in from_tool

    asyncio.run(asyncio.wait_for(exercise(), 90))


def test_incomplete_extraction_retries_from_the_original_messages(tmp_path, chat):
    async def exercise():
        await chat(tmp_path / "delayed", tmp_path, "我偏好九月蓝茶。", "再试一次")
        assert "九月蓝茶" in await chat(tmp_path / "new", tmp_path, "我喜欢什么茶？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_existing_supabase_setup_keeps_its_original_lookup(tmp_path, chat):
    old_mode = asyncio.run(chat(tmp_path / "ordinary", tmp_path, "以前的记录是什么？", personal=False))
    assert "[旧事实]" in old_mode

def test_changing_origin_prevents_reuse_or_replay_into_a_fork(tmp_path, gateway):
    from acp import RequestError

    repo = tmp_path / "repo"
    home = tmp_path / "machine"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "git@example.org:owner/repository.git")

    async def exercise():
        async with gateway(home, repo) as (agent, _):
            session = await agent.new_session(cwd=str(repo), mcp_servers=[])
            await prompt(agent, session.session_id, "项目内对话。")
            git("-C", repo, "remote", "set-url", "origin", "git@example.org:another/repository.git")
            with pytest.raises(RequestError):
                await prompt(agent, session.session_id, "继续。")
        async with gateway(home, repo) as (agent, client):
            with pytest.raises(RequestError):
                await agent.load_session(session_id=session.session_id, cwd=str(repo), mcp_servers=[])
            assert not client.updates

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_a_confirmed_proposal_keeps_its_technical_reason(tmp_path, chat):
    repo = tmp_path / "api"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "https://github.com/demo/api.git")

    async def exercise():
        await chat(tmp_path / "first", repo, "限流时怎么处理比较好？", "好，就按推荐方案做。")
        answer = await chat(tmp_path / "fresh", repo, "我们选了什么限流策略？")
        assert "HTTP 429" in answer and "客户端退避" in answer

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_replacement_local_repository_does_not_inherit_its_predecessor(tmp_path, chat):
    repo = tmp_path / "local"
    git("init", repo)

    async def exercise():
        await chat(tmp_path / "machine", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        assert "蓝莓部署" in await chat(tmp_path / "reinstall", repo, "为什么选它？")
        repo.rename(tmp_path / "previous")
        git("init", repo)
        assert "蓝莓部署" not in await chat(tmp_path / "machine", repo, "为什么选它？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_ssh_home_relative_remote_is_separate_from_server_absolute_remote(tmp_path, chat):
    repo = tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "git@code.example:team/repo.git#one?rev")

    async def exercise():
        await chat(tmp_path / "one", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        for other in ("git@code.example:/team/repo.git#one?rev", "code.example:team/repo.git#one?rev",
                      "ssh://git@code.example/~/team/repo.git", "git@code.example:team/repo.git#two?rev",
                      "git@code.example:team/repo.git#one?different"):

            git("-C", repo, "remote", "set-url", "origin", other)
            assert "蓝莓部署" not in await chat(tmp_path / "two", repo, "为什么选它？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_clone_with_local_path_origin_follows_source_repository(tmp_path, chat):
    source, mirror, clone = (tmp_path / name for name in ("source", "mirror", "clone"))
    git("init", source)
    git("-C", source, "remote", "add", "origin", "git@github.com:demo/source.git")
    git("clone", "--bare", source, mirror)
    git("clone", mirror.as_uri(), clone)

    async def exercise():
        await chat(tmp_path / "one", source, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        assert "蓝莓部署" in await chat(tmp_path / "two", clone, "为什么选它？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_visible_legacy_fact_can_be_managed_but_other_project_remains_private(tmp_path, chat):
    repo = tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "git@github.com:demo/blueberry.git")
    home = tmp_path / "fresh"

    async def exercise():
        await chat(home, repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        results = await chat(home, tmp_path, "请用工具查旧记录")
        legacy_id = int(re.search(r"#(\d+) \[legacy fact; project unknown", results)[1])
        for verb in ("update", "delete"):
            assert "No fact with id 2" in await chat(home, tmp_path, f"manage {verb} 2")
        assert f"Updated fact #{legacy_id}" in await chat(home, tmp_path, f"manage update {legacy_id}")
        results = await chat(home, tmp_path, "请用工具查旧记录")
        assert "legacy fact; project unknown" in results and "更正后的内容" in results
        assert f"Deleted fact #{legacy_id}" in await chat(home, tmp_path, f"manage delete {legacy_id}")
        assert "更正后的内容" not in await chat(home, repo, "请用工具查旧记录")
        assert "蓝莓部署" in await chat(home, repo, "请用工具查旧记录")

    asyncio.run(asyncio.wait_for(exercise(), 90))
