"""Local thread registration and the original messages T3 replays on load."""

from waku.memory import tool_note
from waku.memory.project import thread_project


class AcpSessions:
    def __init__(self, conn):
        self.conn = conn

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
