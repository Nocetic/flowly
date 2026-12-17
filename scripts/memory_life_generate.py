#!/usr/bin/env python3
"""Write the owners' own wording for the memory life evaluation.

Each made-up owner in tests/memory_life_personas.py is a script of beats in
the author's words. This asks a model to say every beat the way that owner
would (their voice, their typos), so the evaluation is not only testing lines
its author wrote. A rewritten line is kept only when it still says the beat's
``say`` words; otherwise the script's line stays. The result is committed
(tests/fixtures/memory_life/<name>.json): runs are the same until someone
regenerates.

    python scripts/memory_life_generate.py --config ~/.flowly/config.json [--only elif]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROMPT = """You are writing chat messages for a made-up person, to test a personal agent's memory.

THE PERSON: {voice}

Below is a script: the messages this person sends to their agent, in order, each with the \
words it must still contain. Rewrite every message the way this person would really type it: \
their rhythm, their slang, their typos, sometimes with a few words of lead-in or an aside.

Rules:
- Same meaning, nothing added: do not add any new fact about the person (no new names, places, \
habits, numbers, dates, preferences) and do not drop anything the message says.
- Keep each message's MUST CONTAIN words exactly as written, in the same language.
- Keep it one message, about the same length (at most twice as long).
- Do not write the agent's replies.

Return ONLY a JSON array of {count} strings, one per message, in the same order.

SCRIPT:
{script}
"""


async def write(provider, model: str, persona: dict) -> dict:
    from tests.memory_life import said

    sessions, kept, total = [], 0, 0
    for session in persona["sessions"]:
        beats = [b for b in session if b["kind"] != "voice"]
        script = "\n".join(
            f'{n + 1}. {b["line"]}\n   MUST CONTAIN: {", ".join(b["say"]) or "(nothing special)"}'
            for n, b in enumerate(beats))
        response = await provider.chat(
            messages=[{"role": "user", "content": PROMPT.format(voice=persona["voice"], count=len(beats), script=script)}],
            model=model)
        raw = response.content or ""
        try:
            lines = json.loads(raw[raw.index("["): raw.rindex("]") + 1])
        except ValueError:
            lines = []
        lines = [x if isinstance(x, str) else "" for x in lines] + [""] * len(beats)
        written = iter(lines)
        row = []
        for b in session:
            if b["kind"] == "voice":
                row.append(b["line"])
                continue
            line = next(written).strip()
            total += 1
            if line and said(line, b["say"]) and len(line) <= max(80, len(b["line"]) * 3):
                row.append(line)
                kept += 1
            else:
                row.append(b["line"])
        sessions.append(row)
    return {"persona": persona["name"], "model": model, "kept": f"{kept}/{total}", "sessions": sessions}


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.providers.factory import build_provider
    from tests.memory_life_personas import PERSONAS

    config = load_config(Path(args.config).expanduser())
    active = resolve_active_provider(config)
    if active is None:
        print("no provider configured", file=sys.stderr)
        return 2
    model = config.agents.defaults.model
    provider = build_provider(active, default_model=model, config=config)
    out_dir = ROOT / "tests" / "fixtures" / "memory_life"
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in [n for n in args.only.split(",") if n] or list(PERSONAS):
        result = await write(provider, model, PERSONAS[name])
        (out_dir / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"{name}: {result['kept']} lines rewritten by {model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
