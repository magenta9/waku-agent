"""Build model-visible excerpts of older messages after a personal preference was forgotten."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime


class ScreeningUnavailable(Exception):
    """An older source must stay pending until it can be screened."""


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def visible_messages(rows: list[dict], rules: list[dict], client, model: str, *, for_extraction=False) -> list[dict]:
    """Select original clauses only. An uncertain or incomplete classification withholds that batch."""
    from waku.memory.consolidation import distill

    if not rules:
        return rows
    output = [dict(row) for row in rows]
    pieces = []
    for index, row in enumerate(rows):
        stamp = row.get("recorded_at")
        topics = [r["topic"] for r in rules if not stamp or _utc(stamp) <= _utc(r["forgotten_at"])]
        if not topics:
            continue
        output[index]["content"] = ""
        for clause in re.split(r"(?<=[。！？；;，,\n])|(?<=[.!?])(?=\s)", row["content"]):
            if clause:
                pieces.append((index, clause, topics))
    for start in range(0, len(pieces), 24):
        batch = pieces[start:start + 24]
        data = [{"id": n, "text": part, "omit_topics": topics} for n, (_, part, topics) in enumerate(batch)]
        decision = distill(client, model, (
            "Screen private historical excerpts. Select only self-contained clauses clearly unrelated to their "
            "omit_topics. Omit a clause if it contains, paraphrases, confirms, or could reveal the forgotten "
            "preference, including through context. For a mixed clause, you may select a self-contained "
            "unrelated substring verbatim. Never complete or invent text. Omit anything uncertain. "
            'Return only {"safe":[safe numeric ids],"partial":[{"id":id,"quote":"safe exact substring"}]}.\n' + json.dumps(data, ensure_ascii=False)))
        safe = decision.get("safe") if decision else None
        partial = decision.get("partial", []) if decision else []
        selected = {}
        if isinstance(safe, list) and all(type(n) is int and 0 <= n < len(batch) for n in safe):
            selected = {n: batch[n][1] for n in safe}
        else:
            partial = None
        if not isinstance(partial, list):
            if for_extraction:
                raise ScreeningUnavailable()
            continue
        for part in partial:
            if isinstance(part, dict):
                n, quote = part.get("id"), part.get("quote")
                if type(n) is int and 0 <= n < len(batch) and isinstance(quote, str) and quote and quote in batch[n][1]:
                    selected[n] = quote
                    continue
            if for_extraction:
                raise ScreeningUnavailable()
            selected.clear()
            break
        for n, clause in sorted(selected.items()):
            output[batch[n][0]]["content"] += clause
    return output
