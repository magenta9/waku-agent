"""DETERMINISTIC EVAL — "did the meeting trigger?" This is a unit test.

No LLM judges anything here. Each case asserts a binary, checkable outcome:
the right tool fired (or didn't), with the right arguments, and the artifact
(DB row / outbox file) exists. 0 or 1. This is the half of eval that most
teams skip and shouldn't.

Two tiers:
  offline  — scripted model, always runs, tests OUR code (loop, tools, wiring)
  live     — real model, runs when the active provider has a key, tests the
             MODEL+PROMPT behavior on evals/dataset.jsonl (the real eval)
"""

from __future__ import annotations

import os

import pytest

from evals.helpers import HAS_KEY, ScriptedClient, make_waku, response, text_block, tool_block
from waku.ops import scoring

RUN_LIVE_EVALS = os.getenv("WAKU_RUN_LIVE_EVALS") == "1"

DATASET = scoring.load_cases()

# ---------- offline tier: our plumbing is deterministic-testable without any model


def test_create_event_writes_db_and_ics(tmp_path):
    gate = response([text_block('{"retrieve": false, "query": "", "reason": "test"}')])
    turn = [
        response([tool_block("create_event", {"title": "Coffee with Alex", "start": "2026-07-14T09:00"})], "tool_use"),
        response([text_block("Booked!")]),
    ]
    app = make_waku(tmp_path / "home", client=ScriptedClient([gate] + turn))
    result = app.respond("coffee with alex tuesday 9am")

    assert [c["tool"] for c in result.tool_calls] == ["create_event"]
    row = app.conn.execute("SELECT title, start FROM calendar_events").fetchone()
    assert row["title"] == "Coffee with Alex"
    assert row["start"] == "2026-07-14T09:00"
    assert "SUMMARY:Coffee with Alex" in (tmp_path / "home" / "calendar.ics").read_text(encoding="utf-8")


def test_create_event_is_idempotent(tmp_path):
    """Regression: first live test triple-booked a meeting — the model re-ran
    create_event on follow-up turns. Same title+start must never duplicate."""
    gate = response([text_block('{"retrieve": false, "query": "", "reason": "test"}')])
    args = {"title": "Swim with Sergey", "start": "2026-07-11T17:00"}
    script = [gate] + [
        response([tool_block("create_event", args, "tu_1"),
                  tool_block("create_event", {**args, "start": "2026-07-11T17:00:00"}, "tu_2")], "tool_use"),
        response([text_block("Booked once.")]),
    ]
    app = make_waku(tmp_path / "home", client=ScriptedClient(script))
    result = app.respond("swim with sergey saturday 5pm")

    rows = app.conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
    assert rows == 1, f"expected 1 event, got {rows}"
    assert "already exists" in result.tool_calls[1]["output"]
    ics = (tmp_path / "home" / "calendar.ics").read_text(encoding="utf-8")
    assert ics.count("SUMMARY:Swim with Sergey") == 1


def test_history_records_tool_use(tmp_path):
    """Regression companion: the next turn's working memory must show the
    [tools used: ...] line so the model knows it already acted."""
    gate = response([text_block('{"retrieve": false, "query": "", "reason": "test"}')])
    script = [gate] + [
        response([tool_block("create_event", {"title": "X", "start": "2026-07-14T09:00"})], "tool_use"),
        response([text_block("Done.")]),
    ]
    app = make_waku(tmp_path / "home", client=ScriptedClient(script))
    app.respond("book X monday 9am")
    assert "[tools used: create_event" in app.session.history[-1]["content"]


def test_no_tool_turn_ends_loop_in_one_iteration(tmp_path):
    script = [
        response([text_block('{"retrieve": false, "query": "", "reason": "test"}')]),
        response([text_block("Paris.")]),
    ]
    app = make_waku(tmp_path / "home", client=ScriptedClient(script))
    result = app.respond("capital of france?")
    assert result.reply == "Paris." and result.iterations == 1 and result.tool_calls == []


def test_iteration_guardrail_stops_runaway_loop(tmp_path):
    gate = response([text_block('{"retrieve": false, "query": "", "reason": "test"}')])
    runaway = [
        response([tool_block("save_note", {"subject": "x", "content": "y"}, f"tu_{i}")], "tool_use")
        for i in range(99)
    ]
    app = make_waku(tmp_path / "home", client=ScriptedClient([gate] + runaway), max_iterations=3)
    result = app.respond("loop forever")
    assert result.iterations == 3 and "iteration limit" in result.reply


def test_acp_dataset_case_reads_the_seeded_checkout(tmp_path):
    case = next(c for c in DATASET if c["id"] == "acp-current-port")
    client = ScriptedClient([
        response([text_block("READ")]),
        response([text_block('{"retrieve": false, "query": "", "reason": "config lookup"}')]),
        response([tool_block("read_repository", {"path": "settings.toml"})], "tool_use"),
        response([text_block("The server uses port 6812 (settings.toml).")]),
    ])
    app = make_waku(tmp_path / "home", client=client, semantic_store="sqlite")
    result = scoring.run_case(app, case)
    assert scoring.check_case(case, result.tool_calls, result.reply) == (True, "ok")
    assert not scoring.check_case(case, result.tool_calls, "The server uses port 6812.")[0]


# ---------- live tier: the actual model eval over the dataset


@pytest.mark.skipif(not (HAS_KEY and RUN_LIVE_EVALS),
                    reason="set WAKU_RUN_LIVE_EVALS=1 and configure an API key to run live evals")
@pytest.mark.parametrize("case", DATASET, ids=[c["id"] for c in DATASET])
def test_dataset_case(case, tmp_path):
    app = make_waku(tmp_path / "home")
    result = scoring.run_case(app, case)
    passed, reason = scoring.check_case(case, result.tool_calls, result.reply)
    assert passed, reason
