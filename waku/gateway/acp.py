"""A local Agent Client Protocol gateway for Waku's personal installation."""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

try:
    import acp
    from acp import schema
except ModuleNotFoundError as error:
    if error.name != "acp":
        raise
    acp = None

from waku import __version__


class TurnCancelled(Exception):
    pass


class WakuAgent:
    def __init__(self, factory, sessions, worker, wake_retry):
        self.factory = factory
        self.sessions = sessions
        self.worker = worker
        self.wake_retry = wake_retry
        self.waku = None
        self.active = {}
        self.turns = {}

    def on_connect(self, conn):
        self.client = conn

    async def initialize(self, protocol_version, **kwargs):
        return schema.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=schema.Implementation(name="waku", title="Waku", version=__version__),
            agent_capabilities=schema.AgentCapabilities(load_session=True),
        )

    async def new_session(self, cwd, **kwargs):
        session_id = f"acp-{uuid4().hex}"
        folder = Path(cwd).resolve()
        self.sessions.register(session_id, folder)
        self.active[session_id] = folder
        return schema.NewSessionResponse(session_id=session_id)

    async def load_session(self, session_id, cwd, **kwargs):
        from waku.memory.project import ProjectIdentityError

        folder = Path(cwd).resolve()
        try:
            messages = self.sessions.replay(session_id, folder)
        except ProjectIdentityError as error:
            raise acp.RequestError.invalid_request({"reason": str(error)}) from None
        if messages is None:
            raise acp.RequestError.resource_not_found()
        for role, message in messages:
            chunk = schema.UserMessageChunk if role == "user" else schema.AgentMessageChunk
            await self.client.session_update(
                session_id=session_id, update=chunk(content=schema.TextContentBlock(text=message)),
            )
        self.active[session_id] = folder
        return schema.LoadSessionResponse()

    def _respond(self, session_id, text, cancelled):
        def observe(kind, event):
            if cancelled.is_set():
                raise TurnCancelled

        observe(None, None)
        if self.waku is None:
            self.waku = self.factory()
        self.waku.open_project_session(session_id, self.active[session_id])
        return self.waku.respond(text, source="acp", observer=observe, repository=self.active[session_id]).reply

    async def prompt(self, session_id, prompt, **kwargs):
        if session_id not in self.active:
            raise acp.RequestError.resource_not_found()
        if session_id in self.turns:
            raise acp.RequestError.invalid_request({"reason": "A turn is already running in this session"})
        if not prompt or any(not isinstance(block, schema.TextContentBlock) for block in prompt):
            raise acp.RequestError.invalid_params({"reason": "Waku accepts text messages"})
        text = "\n".join(block.text for block in prompt)
        if not text.strip():
            raise acp.RequestError.invalid_params({"reason": "Empty message"})
        from waku.memory.project import ProjectIdentityError

        cancelled = self.turns[session_id] = Event()
        try:
            loop = asyncio.get_running_loop()
            reply = await loop.run_in_executor(self.worker, self._respond, session_id, text, cancelled)
            if cancelled.is_set():
                return schema.PromptResponse(stop_reason="cancelled")
            await self.client.session_update(
                session_id=session_id, update=schema.AgentMessageChunk(content=schema.TextContentBlock(text=reply)),
            )
            return schema.PromptResponse(stop_reason="end_turn")
        except ProjectIdentityError as error:
            raise acp.RequestError.invalid_request({"reason": str(error)}) from None
        except TurnCancelled:
            return schema.PromptResponse(stop_reason="cancelled")
        except Exception:
            raise acp.RequestError.internal_error({"reason": "Waku could not complete this turn"}) from None
        finally:
            self.turns.pop(session_id, None)
            if text.split()[:1] != ["/sync"]:
                self.wake_retry()

    async def cancel(self, session_id, **kwargs):
        if session_id in self.turns:
            self.turns[session_id].set()

    def close(self):
        if self.waku is not None:
            try:
                self.waku.close()
            finally:
                self.waku.conn.close()


def serve(factory, *, retry_interval=30, retry_client=None):
    from waku.config import load_settings
    from waku.db import connect
    from waku.loop.models import get_client
    from waku.memory.sync import retry_in_background
    from waku.runtime.acp_sessions import AcpSessions

    async def run():
        reader, writer = await acp.stdio_streams(limit=4 * 1024 * 1024)
        settings = load_settings()
        with (
            redirect_stdout(sys.stderr),
            closing(connect(settings.ensure_home())) as conn,
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="waku-acp") as worker,
        ):
            stopped, wake = Event(), Event()
            agent = WakuAgent(factory, AcpSessions(conn), worker, wake.set)
            retry = Thread(name="waku-memory-retry", target=retry_in_background,
                           args=(settings, retry_interval, stopped, wake, retry_client or get_client, agent.turns))
            retry.start()
            try:
                await acp.run_agent(agent, input_stream=writer, output_stream=reader)
            finally:
                stopped.set()
                wake.set()
                for event in agent.turns.values():
                    event.set()
                await asyncio.get_running_loop().run_in_executor(worker, agent.close)
                await asyncio.to_thread(retry.join)

    asyncio.run(run())


def main():
    if acp is None:
        raise SystemExit("Install the ACP gateway with pip install 'waku-agent[acp]'.")
    from waku.startup import enter_personal_home

    enter_personal_home()
    from waku.app import Waku

    serve(Waku)
