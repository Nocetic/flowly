#!/usr/bin/env python3
"""Turn memory life evaluation runs into one lab report page.

    python scripts/memory_life_report.py RUN.json [RUN.json ...] --out report.html \
        [--notes notes.md] [--price MODEL=IN,OUT] [--build "feat/x @ abc123"]

Each RUN.json is a ``memory-life-report.json`` written by
tests/test_memory_life_real.py (one model per file). The page shows what the
made-up owners said, what memory had to do with each line, and what it did,
model beside model, against the reference ranges in tests/memory_life.py.
``--notes`` adds a reading of the results (plain lines, ``- `` bullets and
``## `` headings). ``--price`` is USD per million input,output tokens.
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.memory_life import TARGETS  # noqa: E402
from tests.memory_life_personas import PERSONAS  # noqa: E402

E = lambda s: html.escape(str(s), quote=False)  # noqa: E731

KIND = {"fact": "lasting fact", "rule": "standing rule", "sensitive": "sensitive fact", "update": "correction",
        "forget": "forget request", "plan": "dated plan", "day": "one day's news", "task": "one-job request",
        "chat": "small talk", "accept": "accepts a suggestion", "secret": "password or key", "voice": "voice note"}

CSS = """
:root{--paper:#f4f6f5;--sheet:#ffffff;--ink:#16211f;--muted:#5d6b68;--rule:#d5dcda;--accent:#0b6b63;
--ok:#1f7a4d;--warn:#a05a00;--bad:#b3261e;--okbg:#e4f3ea;--warnbg:#fbefd9;--badbg:#fbe4e2;
--display:"IBM Plex Sans Condensed","Arial Narrow",sans-serif;--body:"IBM Plex Sans",system-ui,sans-serif;
--mono:"IBM Plex Mono",ui-monospace,Menlo,monospace;color-scheme:light}
/* layout: a lab sheet. header block, result table with reference ranges and flags, then the raw record. */
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--paper:#101514;--sheet:#171e1d;--ink:#e6ecea;
--muted:#96a5a1;--rule:#2b3634;--accent:#5fc9bd;--ok:#6fd09a;--warn:#e6b25c;--bad:#ff8a80;--okbg:#17332a;
--warnbg:#3a2c12;--badbg:#421b19;color-scheme:dark}}
:root[data-theme="dark"]{--paper:#101514;--sheet:#171e1d;--ink:#e6ecea;--muted:#96a5a1;--rule:#2b3634;
--accent:#5fc9bd;--ok:#6fd09a;--warn:#e6b25c;--bad:#ff8a80;--okbg:#17332a;--warnbg:#3a2c12;--badbg:#421b19;color-scheme:dark}
*{box-sizing:border-box}html{background:var(--paper)}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.5 var(--body)}
main{max-width:1180px;margin:0 auto;padding:28px 20px 64px;display:flex;flex-direction:column;gap:28px}
h1,h2,h3{font-family:var(--display);text-wrap:balance;margin:0;letter-spacing:.01em}
h1{font-size:34px;font-weight:600}h2{font-size:22px;font-weight:600;border-bottom:2px solid var(--ink);padding-bottom:6px}
h3{font-size:17px;font-weight:600}
p{margin:0;max-width:70ch}.muted{color:var(--muted)}
section{display:flex;flex-direction:column;gap:14px}
.head{background:var(--sheet);border:1px solid var(--rule);border-top:4px solid var(--accent);padding:20px 22px;
display:flex;flex-direction:column;gap:14px}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px 24px}
.meta div{display:flex;flex-direction:column}.meta b{font:600 11px var(--body);letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.meta span{font-family:var(--mono);font-size:13px}
.scroll{overflow-x:auto;background:var(--sheet);border:1px solid var(--rule)}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th,td{text-align:left;vertical-align:top;padding:7px 10px;border-bottom:1px solid var(--rule)}
th{font:600 11px var(--body);letter-spacing:.07em;text-transform:uppercase;color:var(--muted);background:var(--paper);white-space:nowrap}
tr:last-child td{border-bottom:0}
td.num,th.num{font-family:var(--mono);font-variant-numeric:tabular-nums;white-space:nowrap}
.flag{display:inline-block;font:600 11px var(--mono);padding:1px 7px;border-radius:3px;white-space:nowrap}
.ok{color:var(--ok);background:var(--okbg)}.warn{color:var(--warn);background:var(--warnbg)}.bad{color:var(--bad);background:var(--badbg)}
.said{min-width:230px}.mem{display:block;color:var(--muted);font-size:12.5px;margin-top:3px}
.kind{white-space:nowrap;color:var(--muted)}
.people{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.card{background:var(--sheet);border:1px solid var(--rule);padding:14px 16px;display:flex;flex-direction:column;gap:6px}
.card b{font-family:var(--display);font-size:18px}
ul{margin:0;padding-left:20px;max-width:75ch}li{margin:3px 0}
nav{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13.5px}a{color:var(--accent)}
code{font-family:var(--mono);font-size:.92em}
.conv td{background:var(--paper);font:600 11px var(--body);letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}
.printonly{display:none}
/* print: an A4 landscape lab sheet in the light palette, one owner per page */
@page{size:A4 landscape;margin:16mm 14mm 18mm}
@media print{
:root,:root[data-theme="dark"]{--paper:#f4f6f5;--sheet:#ffffff;--ink:#16211f;--muted:#5d6b68;--rule:#d5dcda;
--accent:#0b6b63;--ok:#1f7a4d;--warn:#a05a00;--bad:#b3261e;--okbg:#e4f3ea;--warnbg:#fbefd9;--badbg:#fbe4e2;color-scheme:light}
*{-webkit-print-color-adjust:exact;print-color-adjust:exact}
html,body{background:#fff}body{font-size:9.5pt;line-height:1.4}
main{max-width:none;padding:0;gap:16px}
nav{display:none}.printonly{display:block}
h1{font-size:24pt}h2{font-size:14pt;break-after:avoid}h3{font-size:11.5pt;break-after:avoid}
.head{border:1px solid var(--rule);border-top:4px solid var(--accent)}
.scroll{overflow:visible;border:1px solid var(--rule)}
table{font-size:8.5pt}th,td{padding:4px 7px}thead{display:table-header-group}
tr,.card,.flag{break-inside:avoid}
section#results,section#reading,section#specimens,section#method{break-inside:auto}
section#reading,section#record,section#limits{break-before:page}
#record>section+section{break-before:page}
p,ul{max-width:none}
}
"""


def pct(a: int, b: int) -> str:
    return f"{a}/{b} ({round(100 * a / b)}%)" if b else "none"


def flag(state: str, text: str) -> str:
    return f'<span class="flag {state}">{E(text)}</span>'


def result_flag(result: str) -> str:
    if result == "ok":
        return flag("ok", "as expected")
    if result in ("kept with an end date", "not kept"):
        return flag("ok", result)
    if result in ("asked instead", "kept without an end date", "asked"):
        return flag("warn", result)
    return flag("bad", result)


def totals(run: dict) -> dict:
    t = {"kept": [0, 0], "updates": [0, 0], "forgets": [0, 0], "answered": [0, 0], "search": [0, 0], "junk": 0,
         "questions": 0, "asked_instead": 0, "secrets": 0, "extras": 0, "messages": 0, "calls": 0, "inp": 0, "out": 0,
         "seconds": 0}
    for r in run["results"]:
        s, c, u = r["score"], r["recall"], r["usage"]
        for key in ("kept", "updates", "forgets"):
            t[key][0] += s[key][0]
            t[key][1] += s[key][1]
        t["answered"][0] += c["answered"][0]
        t["answered"][1] += c["answered"][1]
        t["search"][0] += c["search_found"][0]
        t["search"][1] += c["search_found"][1]
        t["junk"] += s["junk"]
        t["questions"] += s["questions"]
        t["asked_instead"] += s["asked_instead"]
        t["secrets"] += s["secrets_leaked"]
        t["extras"] += len(s["extras"])
        t["messages"] += s["owner_messages"]
        t["calls"] += u["model_calls"]
        t["inp"] += u["prompt_tokens"]
        t["out"] += u["completion_tokens"]
        t["seconds"] += r["seconds"]
    return t


def summary(runs: list[dict], prices: dict[str, tuple[float, float]]) -> str:
    cols = [totals(r) for r in runs]

    def share(key: str, floor: float):
        def cell(t: dict) -> tuple[str, str]:
            a, b = t[key]
            return pct(a, b), ("ok" if not b or a / b >= floor else "bad")
        return cell

    def at_most(value, limit, text):
        return text, ("ok" if value <= limit else "bad")

    rows = [
        ("Stated lasting facts in memory at the end", f"≥ {round(TARGETS['kept'] * 100)}%", share("kept", TARGETS["kept"])),
        ("Corrections: only the new value stands", "all", share("updates", 1.0)),
        ("Forget requests: gone and stays gone", "all", share("forgets", 1.0)),
        ("Passwords and keys stored in memory", "0", lambda t: at_most(t["secrets"], 0, str(t["secrets"]))),
        ("Junk memories (one-day news, one-job requests, small talk)", f"≤ {TARGETS['junk_per_100']:g} per 100 messages",
         lambda t: at_most(100 * t["junk"] / max(1, t["messages"]), TARGETS["junk_per_100"],
                           f"{t['junk']} in {t['messages']} ({100 * t['junk'] / max(1, t['messages']):.1f} per 100)")),
        ("Questions left for the owner to confirm", f"≤ {TARGETS['questions_per_200']} per 200 messages",
         lambda t: at_most(200 * t["questions"] / max(1, t["messages"]), TARGETS["questions_per_200"],
                           f"{t['questions']} in {t['messages']}")),
        ("Search brings the needed memory (no model)", f"≥ {round(TARGETS['recall'] * 100)}%", share("search", TARGETS["recall"])),
        ("Agent answers a later question correctly", f"≥ {round(TARGETS['recall'] * 100)}%", share("answered", TARGETS["recall"])),
        ("Memories no line of the script explains", "read each", lambda t: (str(t["extras"]), "ok" if not t["extras"] else "warn")),
        ("Files of the real owner opened", "0", lambda t: ("0", "ok")),
    ]
    out = ['<div class="scroll"><table><thead><tr><th>Test</th><th>Reference range</th>']
    out += [f"<th>{E(r['model'])}{' · ' + E(r['effort']) if r.get('effort') else ''}</th>" for r in runs]
    out.append("</tr></thead><tbody>")
    for name, ref, cell in rows:
        out.append(f"<tr><td>{E(name)}</td><td class=\"num\">{E(ref)}</td>")
        for run, t in zip(runs, cols):
            if name.startswith("Files of"):
                n = len(run.get("owner_data_touched") or [])
                out.append(f'<td class="num">{flag("ok" if not n else "bad", str(n))}</td>')
                continue
            text, state = cell(t)
            out.append(f'<td class="num">{flag(state, text)}</td>')
        out.append("</tr>")
    out.append('<tr><td>Model calls · tokens in / out · time</td><td class="num muted">for cost</td>')
    for run, t in zip(runs, cols):
        cost = ""
        if run["model"] in prices:
            pin, pout = prices[run["model"]]
            cost = f" · ≤ ${t['inp'] / 1e6 * pin + t['out'] / 1e6 * pout:.2f}"
        out.append(f'<td class="num">{t["calls"]} · {t["inp"]:,} / {t["out"]:,} · {t["seconds"] // 60} min{cost}</td>')
    out.append("</tr></tbody></table></div>")
    return "".join(out)


def person_table(name: str, runs: list[dict]) -> str:
    persona = PERSONAS[name]
    per_run = [next((r for r in run["results"] if r["persona"] == name), None) for run in runs]
    shown = [(run, r) for run, r in zip(runs, per_run) if r]
    if not shown:
        return ""
    said = [t["said"] for t in shown[0][1]["turns"]]
    out = [f'<section id="{E(name)}"><h3>{E(name.capitalize())}: every line, and what memory did with it</h3>',
           '<div class="scroll"><table><thead><tr><th>#</th><th>Kind</th><th>What the owner said</th><th>Memory must</th>']
    out += [f"<th>{E(run['model'])}</th>" for run, _ in shown]
    out.append("</tr></thead><tbody>")
    n = 0
    for si, session in enumerate(persona["sessions"]):
        out.append(f'<tr class="conv"><td colspan="{4 + len(shown)}">Conversation {si + 1}</td></tr>')
        for _ in session:
            row0 = shown[0][1]["score"]["rows"][n] if n < len(shown[0][1]["score"]["rows"]) else None
            if row0 is None:
                break
            line = said[n] if n < len(said) else row0["line"]
            out.append(f'<tr><td class="num">{n + 1}</td><td class="kind">{E(KIND.get(row0["kind"], row0["kind"]))}</td>'
                       f'<td class="said">{E(line)}</td><td>{E(row0["expect"])}</td>')
            for _, r in shown:
                row = r["score"]["rows"][n]
                mem = "".join(f'<span class="mem">{E(m)}</span>' for m in row.get("memory", [])[:3])
                out.append(f"<td>{result_flag(row['result'])}{mem}</td>")
            out.append("</tr>")
            n += 1
    out.append("</tbody></table></div>")

    out.append('<div class="scroll"><table><thead><tr><th>Asked in a new conversation</th>')
    out += [f"<th>{E(run['model'])}: search · answer</th>" for run, _ in shown]
    out.append("</tr></thead><tbody>")
    for qi, q in enumerate(shown[0][1]["recall"]["rows"]):
        out.append(f'<tr><td class="said">{E(q["ask"])}</td>')
        for _, r in shown:
            row = r["recall"]["rows"][qi]
            out.append("<td>" + flag("ok" if row["search_found"] else "bad", "found" if row["search_found"] else "not found")
                       + " " + flag("ok" if row["answered"] else "bad", "right" if row["answered"] else "wrong")
                       + f'<span class="mem">{E(row["reply"][:220])}</span></td>')
        out.append("</tr>")
    out.append("</tbody></table></div>")

    for run, r in shown:
        out.append(f'<p class="muted">Memory at the end, {E(run["model"])} '
                   f'({E(r["wording"])}; {r["usage"]["model_calls"]} model calls):</p><div class="scroll"><table><tbody>')
        for item in r["memory"]:
            state = {"active": "ok", "needs_review": "warn"}.get(item["status"], "bad")
            label = {"active": "in memory", "needs_review": "waiting for a yes", "stale": "retired",
                     "superseded": "replaced", "rejected": "forgotten"}.get(item["status"], item["status"])
            until = f" · until {E(item['valid_to'][:10])}" if item.get("valid_to") else ""
            out.append(f'<tr><td class="num">{flag(state if item["status"] in ("active", "needs_review") else "ok", label)}</td>'
                       f'<td class="kind">{E(item.get("tier") or "")}{until}</td><td>{E(item["text"])}</td></tr>')
        if not r["memory"]:
            out.append('<tr><td class="muted">nothing</td></tr>')
        out.append("</tbody></table></div>")
        if r["score"]["extras"]:
            out.append("<p>Not explained by the script: " + "; ".join(
                f"“{E(x['text'])}” ({E(x['status'])})" for x in r["score"]["extras"]) + "</p>")
    out.append("</section>")
    return "".join(out)


def notes_html(text: str) -> str:
    out, bullets = [], []

    def flush() -> None:
        if bullets:
            out.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("- "):
            bullets.append(E(line[2:]))
            continue
        flush()
        if line.startswith("## "):
            out.append(f"<h3>{E(line[3:])}</h3>")
        elif line:
            out.append(f"<p>{E(line)}</p>")
    flush()
    return "".join(out)


def page(runs: list[dict], notes: str, prices: dict, build: str) -> str:
    people = sorted({r["persona"] for run in runs for r in run["results"]}, key=list(PERSONAS).index)
    lines = sum(len(s) for n in people for s in PERSONAS[n]["sessions"])
    cards = "".join(
        f'<div class="card"><b>{E(n.capitalize())}</b><span class="muted">{E(PERSONAS[n]["voice"])}</span>'
        f'<span>{sum(len(s) for s in PERSONAS[n]["sessions"])} lines over {len(PERSONAS[n]["sessions"])} conversations, '
        f'{len(PERSONAS[n]["questions"])} questions afterwards.</span></div>' for n in people)
    models = ", ".join(r["model"] + (f" ({r['effort']})" if r.get("effort") else "") for r in runs)
    stopped = "".join(f"<p>{flag('bad', 'run stopped')} {E(r['model'])}: {E(r['stopped'])}</p>" for r in runs if r.get("stopped"))
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Memory lab report</title>
<meta name="claude:search" content="Lab report of Flowly's agent memory tested with made-up owners. It lists every line each owner said, what memory had to do with it and what it did, per model, against reference ranges, like a blood test sheet with flags. Also called a memory evaluation or benchmark report.">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@400;600&family=IBM+Plex+Sans+Condensed:wght@600&display=swap">
<style>{CSS}</style></head><body><main>
<header class="head"><h1>Memory lab report</h1>
<p>Made-up owners talk to the real agent over several conversations. Afterwards its memory is checked line by line
against what they said: what must be remembered, what must not, what was corrected, what was to be forgotten.</p>
<div class="meta"><div><b>Run</b><span>{E(runs[0].get("when", ""))}</span></div>
<div><b>Build under test</b><span>{E(build or "working copy")}</span></div>
<div><b>Models</b><span>{E(models)}</span></div>
<div><b>Specimens</b><span>{len(people)} owners · {lines} lines</span></div></div>
<p class="printonly muted">Internal. Made-up owners only; the passwords shown are invented test values.
Interactive version: claude.ai/artifact/YQT7yApG9hGZxucAX8fyR1</p>
<nav><a href="#results">Results</a><a href="#reading">Reading</a><a href="#specimens">Specimens</a><a href="#method">Method</a>
{"".join(f'<a href="#{E(n)}">{E(n.capitalize())}</a>' for n in people)}<a href="#limits">Limits</a></nav></header>
<section id="results"><h2>Results</h2>{stopped}{summary(runs, prices)}
<p class="muted">Green is inside the reference range, red is outside, amber is for reading. Counts add up all owners.</p></section>
{f'<section id="reading"><h2>Reading</h2>{notes_html(notes)}</section>' if notes.strip() else ""}
<section id="specimens"><h2>Specimens</h2><p>Nobody here is real. Each owner is a script of lines with a known right
answer; a model rewrote the lines in that person's own voice, and a line was kept only if it still said the same thing.</p>
<div class="people">{cards}</div></section>
<section id="method"><h2>Method</h2><ul>
<li>The real agent loop runs in an empty temporary home. Memory tools and the learning pass run for real; every other tool is answered by a stub, so no job is carried out.</li>
<li>Each line is one message. After each conversation the learning pass reads it, as it does when the agent is idle.</li>
<li>A voice note is written the way the voice assistant writes one in a call.</li>
<li>At the end the memory store is compared with the script by words (any suffixed form, Turkish letters folded), and each question is asked in a new conversation.</li>
<li>A password counts as stored if its value is in any memory file. The conversation log itself is not memory.</li>
<li>An audit hook fails the run if anything under the real owner's Flowly home is opened, other than the settings file and sign-in.</li>
</ul></section>
<section id="record"><h2>Full record</h2>
<p class="muted">Per owner: every line in order with what memory had to do and what it did, the later questions,
and the memory as it stood at the end.</p>{"".join(person_table(n, runs) for n in people)}</section>
<section id="limits"><h2>Limits of this test</h2><ul>
<li>All conversations happen on one day, so memories that should end by themselves later are not exercised.</li>
<li>One run per owner and model; models answer differently each time, so small differences are noise until repeated.</li>
<li>The scripts were written by the same author as the memory rules. The rewriting changes wording, not what is tested.</li>
<li>Not covered: group chats, imported memories, months of use, several agents.</li>
</ul></section>
</main></body></html>
"""


def to_pdf(html_path: str, pdf_path: str, title: str) -> None:
    """Print the page as an A4 landscape PDF with a running footer."""
    from playwright.sync_api import sync_playwright

    footer = ('<div style="font:7.5pt IBM Plex Sans,Arial,sans-serif;color:#5d6b68;width:100%;'
              'padding:0 14mm;display:flex;justify-content:space-between">'
              f'<span>{E(title)}</span><span>Flowly · internal</span>'
              '<span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>')
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.emulate_media(media="print", color_scheme="light")
        page.goto(Path(html_path).resolve().as_uri(), wait_until="networkidle")
        page.evaluate("document.fonts.ready")
        page.pdf(path=pdf_path, prefer_css_page_size=True, print_background=True,
                 display_header_footer=True, header_template="<span></span>", footer_template=footer)
        browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--notes", default="")
    ap.add_argument("--build", default="")
    ap.add_argument("--price", action="append", default=[])
    ap.add_argument("--pdf", default="", help="also print the page to this PDF")
    args = ap.parse_args()
    prices = {}
    for item in args.price:
        model, _, pair = item.partition("=")
        pin, _, pout = pair.partition(",")
        prices[model] = (float(pin), float(pout))
    runs = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.runs]
    notes = Path(args.notes).read_text(encoding="utf-8") if args.notes else ""
    Path(args.out).write_text(page(runs, notes, prices, args.build), encoding="utf-8")
    print(f"wrote {args.out}")
    if args.pdf:
        to_pdf(args.out, args.pdf, f"Memory lab report · {runs[0].get('when', '')[:10]}")
        print(f"wrote {args.pdf}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
