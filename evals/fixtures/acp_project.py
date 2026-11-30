"""Shared ACP sessions backed by a local PostgREST and embedding stand-in."""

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
from uuid import uuid4

import pytest

from evals.deterministic.test_acp_gateway import Client

PEER = Path(__file__).resolve().parent / "personal_acp_peer.py"


@contextmanager
def remote(archive):
    rows = [{"id": 1, "chunk_id": "old", "source": "旧事实", "text": "旧资料没有项目出处。", "memory_scope": None}]

    def retention(params):
        action = params["operation"]
        days = archive["days"]
        state = {"days": days, "state": "active"}
        pending = archive.get("pending")
        if action == "status":
            return state
        if action in ("confirm", "cancel"):
            if not pending or pending["ticket"] != params["ticket"]:
                return dict(state, state="stale")
            if action == "cancel":
                archive.pop("pending")
                return dict(state, state="cancelled")
            target = pending["requested"]
        else:
            target = params["requested_days"]
        if days == target:
            return state
        expired = [k for k, r in archive["rows"].items() if r["day"] <= archive["day"] - min(target, days)]
        count = len({k[:2] for k in expired})
        if target < days and (action == "set" or pending["messages"] != count):
            if not pending or (pending["requested"], pending["messages"]) != (target, count):
                archive["pending"] = dict(state, state="preview", requested=target, messages=count, ticket=str(uuid4()))
            return archive["pending"]
        for key in expired:
            del archive["rows"][key]
        archive["days"] = target
        archive.pop("pending", None)
        return {"state": "applied", "days": target}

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
                archive["embedded"].extend(body["input"])
                self.reply({"model": "qwen3-embedding:4b", "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1] * 1536}]})
            elif path == "/rest/v1/rag_chunks":
                row = dict(body, id=len(rows) + 1)
                if not any(old["chunk_id"] == row["chunk_id"] for old in rows):
                    rows.append(row)
                self.reply([row])
            elif path == "/rest/v1/waku_transcript_passages":
                for row in body:
                    key = (row["exchange_id"], row["role"], row["part"])
                    archive["rows"].setdefault(key, dict(row, day=archive["day"]))
                self.reply([])
            elif path == "/rest/v1/rpc/configure_transcript_retention":
                self.reply(retention(body))
            elif path == "/rest/v1/rpc/match_project_passages":
                archive["calls"].append("transcripts")
                selected = [r for r in archive["rows"].values()
                            if r["project_scope"] == body["wanted_project"] and r["day"] > archive["day"] - archive["days"]]
                self.reply([{"role": r["role"], "content": r["content"]} for r in selected][:body["match_count"]])
            elif path == "/rest/v1/rpc/match_personal_facts":
                archive["calls"].append("facts")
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


@pytest.fixture(name="gateway")
def acp_project_gateway():
    acp = pytest.importorskip("acp")
    pytest.importorskip("supabase")
    archive = {"rows": {}, "calls": [], "embedded": [], "days": 30, "day": 0}

    def purge():
        for key, row in list(archive["rows"].items()):
            if row["day"] <= archive["day"] - archive["days"]:
                del archive["rows"][key]

    archive["purge"] = purge
    with remote(archive) as endpoint:
        @asynccontextmanager
        async def connect(home, folder, personal=True, env_overrides=None):
            home.mkdir(exist_ok=True)
            env = {
                "WAKU_HOME": str(home), "HOME": str(home), "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "PYTHON_DOTENV_DISABLED": "1",
                "WAKU_TRANSCRIPT_ARCHIVE": "1",
                "SUPABASE_URL": endpoint, "SUPABASE_SERVICE_KEY": "test",
                "WAKU_OLLAMA_EMBED_MODEL": "qwen3-embedding:4b", "WAKU_PERSONAL_MEMORY": "1" if personal else "0",
            }
            if env_overrides:
                env.update(env_overrides)
            client = Client()
            async with acp.spawn_agent_process(client, sys.executable, str(PEER), env=env, cwd=folder) as (agent, _):
                await agent.initialize(protocol_version=1)
                yield agent, client

        connect.endpoint = endpoint
        connect.archive = archive
        yield connect


async def prompt(agent, session, question):
    from acp.schema import TextContentBlock

    result = await agent.prompt(session_id=session, prompt=[TextContentBlock(text=question)])
    assert result.stop_reason == "end_turn"


@pytest.fixture(name="chat")
def acp_project_chat(gateway):
    async def send(home, folder, *questions, personal=True, env_overrides=None):
        async with gateway(home, folder, personal, env_overrides) as (agent, client):
            session = await agent.new_session(cwd=str(folder), mcp_servers=[])
            for question in questions:
                await prompt(agent, session.session_id, question)
            return client.updates[-1][2]

    return send
