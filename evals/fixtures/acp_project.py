"""Shared ACP sessions backed by a local PostgREST and embedding stand-in."""

import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest


class Client:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id, update, **kwargs):
        self.updates.append((session_id, update.session_update, update.content.text))

PEER = Path(__file__).resolve().parent / "personal_acp_peer.py"


@contextmanager
def remote(archive):
    rows = [{"id": 1, "chunk_id": "old", "source": "旧事实", "text": "旧资料没有项目出处。", "memory_scope": None}]

    archive["facts"] = rows
    exclusions = {}
    applied_forgets = set()
    preferences = {"revision": 0, "progress": {}, "history": []}

    archive["history"] = preferences["history"]

    def archive_value(row, fact_id, replaced_at):
        history = preferences["history"]
        history.append({"id": max((r["id"] for r in history), default=0) + 1,
                        "fact_id": fact_id, "subject": row["source"], "content": row["text"],
                        "since": row.get("since"), "replaced_at": replaced_at})

    def now():
        return (datetime.now(UTC) + timedelta(seconds=archive.get("clock_offset", 0))).isoformat()

    def apply_preferences(params):
        session, source = params["source_session"], params["source_row"]
        if source is not None and source <= preferences["progress"].get(session, 0):
            return "replayed"
        if params["expected_revision"] != preferences["revision"]:
            return "retry"
        for record in params["records"]:
            matches = sorted((r for r in rows if r["id"] in record["matches"]),
                             key=lambda r: (r.get("since", ""), -r["id"]), reverse=True)
            target = matches[0] if matches else None
            observed = params["observed_at"] or datetime.now(UTC).isoformat()
            if target is None:
                if not any(r["chunk_id"] == record["chunk_id"] for r in rows):
                    rows.append({"id": max((r["id"] for r in rows), default=0) + 1, "source": record["subject"], "text": record["content"],
                                 "memory_scope": "personal", "chunk_id": record["chunk_id"], "since": observed,
                                 "reply_default": record["reply_default"]})
            elif observed > target.get("since", ""):
                for old in matches:
                    if old["id"] not in record["same"]:
                        archive_value(old, target["id"], observed)
                rows[:] = [r for r in rows if r not in matches[1:]]
                if target["id"] not in record["same"]:
                    target.update(text=record["content"], source=record["subject"])
                target.update(since=observed, reply_default=record["reply_default"])
            preferences["revision"] += 1
        if source is not None:
            preferences["progress"][session] = source
        return "applied"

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
            if self.command == "POST" and urlsplit(self.path).path == archive.get("drop_ack"):
                self.send_error(503, "Response lost")
                return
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
                value = params["id"][0]
                ids = value.removeprefix("in.(").removesuffix(")").split(",") if value.startswith("in.") else [value.removeprefix("eq.")]
                result = [r for r in result if str(r["id"]) in ids]
            if "or" in params:
                scopes = re.fullmatch(r"\(memory_scope.is.null,memory_scope.in.\(([^()]+)\)\)", params["or"][0])
                assert scopes
                result = [r for r in result if r["memory_scope"] is None or r["memory_scope"] in scopes[1].split(",")]
            if "memory_scope" in params:
                value = params["memory_scope"][0]
                if value == "is.null":
                    result = [r for r in result if r["memory_scope"] is None]
                else:
                    scopes = value.removeprefix("eq.").removeprefix("in.(").removesuffix(")").split(",")
                    result = [r for r in result if r["memory_scope"] in scopes]
            if "reply_default" in params:
                result = [r for r in result if r.get("reply_default")]
            return result

        def do_GET(self):
            if archive.get("legacy_schema") and parse_qs(urlsplit(self.path).query).get("select") == ["memory_scope"]:
                body = json.dumps({"code": "42703", "message": "column memory_scope does not exist",
                                   "details": None, "hint": None}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/hold-save":
                archive["save_started"].set()
                self.reply(archive["resume_save"].wait(25))
                return
            self.reply([{"project_source_at": None, **row} for row in self.selected()])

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
            if path.startswith("/rest/") and archive.get("offline"):
                self.send_error(503, "Memory unavailable")
                return
            if path == "/v1/embeddings":
                archive["embedded"].extend(body["input"])
                self.reply({"model": "qwen3-embedding:4b", "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.2 if "蜜柚" in body["input"][0] else 0.1] * 1536}]})
            elif path == "/rest/v1/rpc/keep_waku_project_decision":
                if body["expected_revision"] != preferences["revision"]:
                    self.reply("retry")
                    return
                old = next((r for r in rows if r["chunk_id"] == body["fact_key"]), None)
                if old is None or (old.get("since") or "") <= (body["source_time"] or ""):
                    if body["statement"] is None:
                        if old:
                            rows.remove(old)
                    else:
                        if old is None:
                            old = {"id": max((r["id"] for r in rows), default=0) + 1, "chunk_id": body["fact_key"]}
                            rows.append(old)
                        old.update(memory_scope=body["project_key"], source=body["subject"], text=body["statement"],
                                   embedding=body["embedding"], since=body["source_time"], project_source_at=body["source_time"])
                preferences["revision"] += 1
                self.reply("saved" if body["statement"] is not None else "withheld")
            elif path == "/rest/v1/rag_chunks":
                row = dict(body, id=max((r["id"] for r in rows), default=0) + 1)
                if not any(old["chunk_id"] == row["chunk_id"] for old in rows):
                    rows.append(row)
                    if row.get("memory_scope") is not None:
                        preferences["revision"] += 1
                self.reply([row])
            elif path == "/rest/v1/rpc/waku_transcript_cutoff":
                self.reply((datetime.fromisoformat(now()) - timedelta(days=archive["days"])).isoformat())
            elif path in ("/rest/v1/waku_transcript_passages", "/rest/v1/rpc/restore_waku_passages"):
                if archive.get("archiving_unavailable"):
                    self.send_error(503, "Archive unavailable")
                    return
                passages = body if isinstance(body, list) else body["passages"]
                recorded_at = now() if isinstance(body, list) else body["original_time"]
                if archive.get("hold_restore") and any(r["content"] == archive["hold_restore"] for r in passages):
                    archive["retry_started"].set()
                    if not archive["release_retry"].wait(30):
                        self.send_error(503, "Test recovery timed out")
                        return
                for row in passages:
                    key = (row["exchange_id"], row["role"], row["part"])
                    archive["rows"].setdefault(key, dict({"recorded_at": recorded_at}, **row, day=archive["day"]))
                self.reply([])
            elif path == "/rest/v1/rpc/edit_waku_project_decision":
                row = next((r for r in rows if r["id"] == body["fact_id"] and r["memory_scope"] == body["project_key"]
                            and body["prior_subject"] in (None, r["source"])), None)
                if row:
                    row.update(source=body["subject"], text=body["statement"], embedding=body["embedding"], project_source_at=now())
                    preferences["revision"] += 1
                self.reply(bool(row))
            elif path == "/rest/v1/rpc/waku_forgetting_rules":
                self.reply({"observed_at": now(), "revision": preferences["revision"], "rules": [{"topic": k, "forgotten_at": v} for k, v in exclusions.items()]})
            elif path == "/rest/v1/rpc/waku_forget_candidates":
                collection = body["collection"]
                if collection == "history_ids":
                    candidates = [{"id": h["id"], "fact_id": h["fact_id"], "source": h["subject"], "text": h["content"]}
                                  for h in preferences["history"] if (h.get("since") or "") <= body["requested_at"]]
                else:
                    candidates = [{"id": r["id"], "fact_id": r["id"], "source": r["source"], "text": r["text"]} for r in rows
                                  if r.get("memory_scope") and (collection == "fact_ids") == (r["memory_scope"] == "personal")
                                  and (r.get("since") or r.get("project_source_at") or "") <= body["requested_at"]]
                page = sorted((r for r in candidates if r["id"] > body["after_id"]), key=lambda r: r["id"])[:16]
                self.reply({"applied": body["request_key"] in applied_forgets, "revision": preferences["revision"],
                            "items": page, "next": page[-1]["id"] if len(page) == 16 else None})
            elif path == "/rest/v1/rpc/forget_waku_preference_once":
                if body["request_key"] in applied_forgets:
                    self.reply("forgotten")
                    return
                if body["expected_revision"] != preferences["revision"]:
                    self.reply("retry")
                    return
                applied_forgets.add(body["request_key"])
                cutoff = min(now(), body["requested_at"])
                exclusions[body["topic_name"]] = max(cutoff, exclusions.get(body["topic_name"], ""))
                ids = {r["id"] for r in rows if r["memory_scope"] == "personal" and r["id"] in body["fact_ids"] and r.get("since", "") <= cutoff}
                rows[:] = [r for r in rows if r["id"] not in ids]
                preferences["history"][:] = [r for r in preferences["history"]
                                             if not (r["id"] in body["history_ids"] and (r.get("since") or "") <= cutoff)]
                for row in preferences["history"]:
                    if row["fact_id"] in ids:
                        row["fact_id"] = None
                for change in body["project_changes"]:
                    target = next((r for r in rows if r["id"] == change["id"] and r["memory_scope"] not in (None, "personal")
                                   and (r.get("project_source_at") or "") <= cutoff), None)
                    if target:
                        if change["statement"] is None:
                            rows.remove(target)
                        else:
                            target.update(source=change["subject"], text=change["statement"], embedding=change["embedding"])
                preferences["revision"] += 1
                self.reply("forgotten")
            elif path == "/rest/v1/rpc/preference_candidates":
                page = sorted((r for r in rows if r["memory_scope"] == "personal" and r["id"] > body["after_id"]),
                              key=lambda r: r["id"])[:16]
                self.reply({"revision": preferences["revision"], "items": page, "next": page[-1]["id"] if len(page) == 16 else None})
            elif path == "/rest/v1/rpc/apply_waku_preferences":
                self.reply(apply_preferences(body))
            elif path == "/rest/v1/rpc/match_former_preferences":
                self.reply([dict(r, preference_since=r.get("since")) for r in preferences["history"]])
            elif path == "/rest/v1/rpc/configure_transcript_retention":
                result = retention(body)
                if body["operation"] == "confirm" and "confirmed" in archive:
                    archive["confirmed"].set()
                    archive["release_confirmation"].wait(10)
                self.reply(result)
            elif path == "/rest/v1/rpc/match_project_passages":
                archive["calls"].append("transcripts")
                selected = [r for r in archive["rows"].values()
                            if r["project_scope"] == body["wanted_project"] and r["day"] > archive["day"] - archive["days"]]
                self.reply([{"role": r["role"], "content": r["content"], "recorded_at": r.get("preference_observed_at", r.get("recorded_at"))}
                            for r in selected][:body["match_count"]])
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

    with remote(archive) as endpoint:
        @asynccontextmanager
        async def connect(home, folder, personal=True, env_overrides=None):
            home.mkdir(exist_ok=True)
            env = {
                "WAKU_HOME": str(home), "HOME": str(home), "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "PYTHON_DOTENV_DISABLED": "1",
                "WAKU_TRANSCRIPT_ARCHIVE": "1", "WAKU_SEMANTIC_STORE": "supabase",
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


@pytest.fixture(name="no_project_facts")
def acp_unscoped_facts(tmp_path, gateway, monkeypatch):
    from types import SimpleNamespace

    from evals.fixtures.personal_acp_peer import answer
    from waku.config import Settings
    from waku.db import connect
    from waku.memory import Memory

    monkeypatch.setenv("SUPABASE_URL", gateway.endpoint)
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "test")
    monkeypatch.setenv("WAKU_OLLAMA_EMBED_MODEL", "qwen3-embedding:4b")
    monkeypatch.setenv("WAKU_HOME", str(tmp_path))
    settings = Settings(home=tmp_path, personal_memory=True, semantic_store="supabase", episodic_store="sqlite")
    client = SimpleNamespace(messages=SimpleNamespace(create=answer))
    conn = connect(tmp_path)
    try:
        facts = Memory(conn, settings, client).facts
        facts.embed = lambda text, query=False: [0.1] * 1536
        yield facts
    finally:
        conn.close()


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
