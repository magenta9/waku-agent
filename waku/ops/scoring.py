"""Deterministic Completion scoring for the eval battery — the ONE scorer.

Both `scripts/shootout.py` (the CLI table) and the Compare arena (the live
dashboard scoreboard) score a model's run the same way: did the expected tool
fire, with the expected args, and did enough of the loop actually run. Keeping
that judgment here means the terminal number and the on-screen number can never
drift apart.

A "case" is one line of `evals/dataset.jsonl`: an input prompt plus its expected
outcome (`expect_tool` / `expect_in_args` / `expect_min_tool_calls` /
`setup_fact`). Completion is the honest, judge-free axis — it's the local mirror
of a tau-bench / SWE-bench style outcome check (did the end-state match), not a
vibe. See docs/benchmarks.md.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

_DATASET = Path(__file__).resolve().parents[2] / "evals" / "dataset.jsonl"


def load_cases() -> list[dict]:
    """Every battery case in file order; empty list if the dataset is missing."""
    if not _DATASET.exists():
        return []
    lines = _DATASET.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def benchmark_settings(**options):
    """Keep every benchmark trial's facts and source messages in its temporary home."""
    from waku.config import Settings

    return Settings(semantic_store="sqlite", episodic_store="sqlite", personal_memory=False,
                    transcript_archive=False, **options)


def run_case(app, case: dict, **turn_options):
    """Run a battery prompt in the same gateway context as its user."""
    if "setup_fact" in case:
        app.memory.facts.add(case["setup_fact"]["subject"], case["setup_fact"]["content"])
    if "setup_acp_config" not in case:
        return app.respond(case["input"], **turn_options)

    from waku.memory.project import git_environment

    with TemporaryDirectory(prefix="waku-eval-checkout-") as folder:
        checkout = Path(folder)
        subprocess.run(["git", "init", "-q", folder], check=True, env=git_environment())
        (checkout / "settings.toml").write_text(case["setup_acp_config"], encoding="utf-8")
        subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", folder, "add", "--", "settings.toml"],
                       check=True, env=git_environment())
        app.open_project_session("acp-repository-eval", checkout)
        return app.respond(case["input"], **{**turn_options, "source": "acp", "repository": checkout})


def check_case(case: dict, tool_calls: list[dict], reply: str = "") -> tuple[bool, str]:
    """The deterministic contract: right tool, right args, enough calls. Returns
    (passed, why) — why is 'ok' on success, else the first failed expectation
    (short enough to show under a race column or speak)."""
    fired = [c["tool"] for c in tool_calls]
    if case.get("expect_tool") is None:
        return (not fired, "no tool expected" if not fired else f"called {fired}")
    if case["expect_tool"] not in fired:
        return (False, f"expected {case['expect_tool']}, called {fired or 'nothing'}")
    calls = [c for c in tool_calls if c["tool"] == case["expect_tool"]]
    if case.get("expect_in_output"):
        calls = [c for c in calls if case["expect_in_output"] in str(c.get("output", ""))]
        if not calls:
            return False, "expected value missing from tool output"
    args = calls[0]["args"]
    for key, needle in case.get("expect_in_args", {}).items():
        if needle.lower() not in str(args.get(key, "")).lower():
            return (False, f"'{needle}' not in args[{key}]")
    want = case.get("expect_min_tool_calls", 0)
    if len(fired) < want:
        return (False, f"only {len(fired)} tool calls, wanted >= {want}")
    for needle in case.get("expect_in_reply", []):
        if needle not in reply:
            return False, f"reply missing {needle!r}"
    return (True, "ok")


def case_for_message(message: str, cases: list[dict] | None = None) -> dict | None:
    """The battery case whose input matches this arena prompt (trimmed exact
    match), so a race on a KNOWN task gets a Completion score. Returns None for a
    free-form prompt — the arena still shows speed/cost/tokens, just no score."""
    msg = (message or "").strip()
    for case in (cases if cases is not None else load_cases()):
        if (case.get("input") or "").strip() == msg:
            return case
    return None
