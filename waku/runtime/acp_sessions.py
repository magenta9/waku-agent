"""Local thread registration and the original messages T3 replays on load."""

from contextlib import closing, contextmanager
from threading import Event, Thread

from waku.db import connect
from waku.loop.models import get_client
from waku.memory import sync, tool_note
from waku.memory.project import thread_project


class AcpSessions:
    def __init__(self, conn):
        self.conn = conn
        self.active = frozenset()
        self.wake = Event()

    @classmethod
    @contextmanager
    def open(cls, settings, interval, client_factory=None):
        with closing(connect(settings.ensure_home())) as conn:
            sessions = cls(conn)
            stopped = Event()
            worker = Thread(name="waku-memory-retry", target=sync.retry_in_background,
                            args=(settings, interval, stopped, sessions.wake, client_factory or get_client,
                                  lambda: sessions.active))
            worker.start()
            try:
                yield sessions
            finally:
                stopped.set()
                sessions.wake.set()
                worker.join()

    @contextmanager
    def turn(self, session_id, text):
        self.active |= {session_id}
        try:
            yield
        finally:
            self.active -= {session_id}
            if text.split(maxsplit=1)[:1] != ["/sync"]:
                self.wake.set()

    def register(self, session_id, folder):
        with self.conn:
            self.conn.execute("INSERT INTO acp_sessions(id, cwd) VALUES (?, ?)", (session_id, str(folder)))

    def replay(self, session_id, folder):
        row = self.conn.execute("SELECT cwd FROM acp_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None or row["cwd"] != str(folder):
            return None
        thread_project(self.conn, session_id, folder, replay=True)
        return ((role, tool_note.strip(text) if role == "assistant" else text)
                for role, text in self.conn.execute(
                    "SELECT role, content FROM chat_log WHERE session_id=? ORDER BY id", (session_id,)))
