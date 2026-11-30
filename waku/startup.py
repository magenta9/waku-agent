"""Select the personal T3 installation before Waku loads its process-wide settings."""
from __future__ import annotations

import os
from pathlib import Path

personal_home: Path | None = None


def enter_personal_home() -> None:
    global personal_home
    personal_home = Path(os.environ.get("WAKU_HOME") or Path.home() / ".waku").expanduser().resolve()
    personal_home.mkdir(parents=True, exist_ok=True)
    os.environ["WAKU_HOME"] = str(personal_home)
    os.chdir(personal_home)
    import waku.config  # noqa: F401 — load the selected home before constructing any client
