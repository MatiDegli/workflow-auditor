"""Write eight weeks of invented Claude Code, Codex and GLM logs, to try the reports without logs of your own.

    python3 demo_month.py data/demo

Nothing in them happened: the repositories, tasks and figures are made up, and the same on every run. GLM runs
inside Codex here. The folder must be new or empty; it gets the logs, sources.json and labels.json.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import json
import os
import sys

FIRST, DAYS = datetime(2026, 10, 22, tzinfo=timezone.utc), 58  # From a Thursday to a Friday.
REPOS = ("shop-web", "shop-web", "shop-web", "orders-api", "orders-api", "docs-site")  # Repeated: worked on more.
LABELS = (("New checkout", "shop-web", 27, 30), ("Order search", "orders-api", 40, 44), ("Faster start page", "shop-web", 54, 58))


def text(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def pick(low, high, *key):
    """A whole number from low to high that depends only on the key: `random` may change between Python versions."""
    return low + int.from_bytes(sha256(repr(key).encode()).digest()[:8], "big") % (high - low + 1)


def requests(start, minutes, *key):
    """One agent's requests, one about every five minutes: when it is asked and answered, whether the answer calls a tool, which
    runs until the next is asked, then fresh, cached and written input, output. Without a tool the turn ends."""
    context = pick(14_000, 26_000, *key, "context")
    for n in range(minutes // 5):
        moment = start + timedelta(minutes=5 * n, seconds=pick(5, 200, *key, n))
        asked = max(start, moment - timedelta(seconds=pick(20, 100, *key, n, "asked")))  # The last answer was over 100 s before.
        tool = n + 1 < minutes // 5 and pick(0, 3, *key, n, "tool") > 0
        written = context if n == 0 else pick(1_500, 6_000, *key, n, "written")
        yield asked, moment, tool, pick(200, 1_800, *key, n, "fresh"), context if n else 0, written, pick(400, 2_600, *key, n, "output")
        context += written if n else 0


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def claude(folder, session, repo, model, stretches, agent=None, role=None):
    """One agent of a Claude Code session; its stretches of work are (start, minutes) pairs."""
    rows, common = [], {"sessionId": session, "cwd": f"/work/{repo}", **({"agentId": agent} if agent else {})}
    for part, (begin, length) in enumerate(stretches):
        given = "An invented prompt."
        for n, (asked, moment, tool, fresh, cached, written, output) in enumerate(requests(begin, length, session, agent, part)):
            name = f"{session}-{agent or 'main'}-{part}-{n}"
            calls = [{"type": "tool_use", "id": f"tool-{name}", "name": "Bash", "input": {"command": "make test"}}] if tool else []
            rows.append({"type": "user", "timestamp": text(asked), "message": {"role": "user", "content": given}, **common})
            rows.append({"type": "assistant", "timestamp": text(moment), "requestId": f"req-{name}", "message": {
                "id": f"msg-{name}", "model": model, "role": "assistant", "content": calls, "usage": {
                    "input_tokens": fresh, "cache_read_input_tokens": cached, "cache_creation_input_tokens": written,
                    "cache_creation": {"ephemeral_5m_input_tokens": written, "ephemeral_1h_input_tokens": 0},
                    "output_tokens": output, "speed": "standard", "inference_geo": ""}}, **common})
            given = [{"type": "tool_result", "tool_use_id": f"tool-{name}", "content": "ok"}] if tool else "Another invented prompt."
    write(folder / "claude" / repo / (f"{session}/subagents/agent-{agent}.jsonl" if agent else f"{session}.jsonl"), rows)
    if agent:
        write(folder / "claude" / repo / f"{session}/subagents/agent-{agent}.meta.json", [{"agentType": role}])


def team(folder, session, repo, start):
    """A lead plans, several agents write at once, others review at once, and the lead closes."""
    plan, build, review, close = (10 * pick(low, high, session, high) for low, high in ((1, 3), (4, 9), (2, 4), (1, 2)))
    built = start + timedelta(minutes=plan)
    reviewed = built + timedelta(minutes=build)
    claude(folder, session, repo, "claude-opus-5-6", ((start, plan), (reviewed + timedelta(minutes=review), close)))
    for n in range(pick(2, 4, session, "writers")):
        claude(folder, session, repo, "claude-sonnet-5-6", ((built, build - 10 * n),), f"write{n + 1}", "implementer")
    for n in range(pick(1, 2, session, "reviewers")):
        claude(folder, session, repo, "claude-opus-5-6", ((reviewed, review),), f"review{n + 1}", "reviewer")


def codex(folder, session, repo, start, minutes, provider="openai", model="gpt-6.1-sol"):
    """A Codex session: its log repeats the running total after every request."""
    names = [f"{name}_tokens" for name in ("input", "cached_input", "cache_write_input", "output", "reasoning_output")]
    rows = [("session_meta", start, {"id": session, "cwd": f"/work/{repo}", "source": "exec", "model_provider": provider}),
            ("turn_context", start, {"model": model})]
    total, prompt = [0] * len(names), {"type": "message", "role": "user", "content": []}
    given = prompt
    for n, (asked, moment, tool, fresh, cached, written, output) in enumerate(requests(start, minutes, session)):
        last = [fresh + cached + written, cached, 0, output, output // 3]
        total = [a + b for a, b in zip(total, last)]
        call = {"call_id": f"call-{session}-{n}"}
        rows.append(("response_item", asked, given))
        rows.append(("response_item", moment, {"type": "function_call", "name": "shell", "arguments": "{\"command\": \"make test\"}", **call} if tool
                     else {"type": "message", "role": "assistant", "content": []}))
        given = {"type": "function_call_output", "output": "ok", **call} if tool else prompt
        rows.append(("event_msg", moment, {"type": "token_count", "info": {
            "total_token_usage": dict(zip(names, total)), "last_token_usage": dict(zip(names, last))}}))
    write(folder / "codex" / f"rollout-{start:%Y-%m-%dT%H-%M-%S}-{session}.jsonl",
          [{"type": kind, "timestamp": text(moment), "payload": payload} for kind, moment, payload in rows])


def month(folder):
    for day in range(DAYS):
        date, workday = FIRST + timedelta(days=day), day % 7 not in (2, 3)
        def begin(hour, name):
            return date + timedelta(hours=hour, minutes=10 * pick(0, 5, day, name))
        def repo(name):
            return next((r for _, r, since, until in LABELS if since <= day < until), REPOS[pick(0, 5, day, name)])
        for n in range(pick(1, 2, day, "teams") if workday and day > 22 else workday):
            team(folder, f"claude-{day}-{n}", repo(n), begin(9 + 5 * n, n))
        for n in range(pick(1, 2, day, "codex") if workday else pick(0, 1, day, "weekend")):
            codex(folder, f"codex-{day}-{n}", repo(f"c{n}"), begin(11 + 4 * n, f"c{n}"), 10 * pick(3, 12 if workday else 6, day, n, "length"))
        if workday and (day < 2 or pick(0, 2, day, "glm") == 0):
            codex(folder, f"glm-{day}", repo("g"), begin(13, "g"), 10 * pick(3, 9, day, "g-length"), "zai-coding", "zai-coding/glm-5.3")
    write(folder / "sources.json", [{
        "notes": "Invented logs, written by demo_month.py.", "price_book": "prices-20261223.json",
        "repo_aliases": {f"/work/{name}": name for name in sorted(set(REPOS))},
        "sources": [{"name": f"demo-{kind}", "kind": kind, "roots": [str(folder / kind)]} for kind in ("claude", "codex")]}])
    write(folder / "labels.json", [{"schema": "workflow_auditor.labels.v1", "labels": [
        {"name": name, "repos": [repo], "since": text(FIRST + timedelta(days=since)), "until": text(FIRST + timedelta(days=until))}
        for name, repo, since, until in LABELS]}])


def overlaps_real_logs(folder):
    """Whether the folder and one of the clients' folders hold one another, wherever their links lead."""
    homes = [os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude", os.environ.get("CODEX_HOME") or "~/.codex", "~/.claude", "~/.codex"]
    real = [(Path(home).expanduser() / part).resolve() for home in homes for part in ("", "projects", "sessions")]
    return any(folder.is_relative_to(path) or path.is_relative_to(folder) for path in real)


def main(argv):
    if len(argv) != 1 or not argv[0].strip() or argv[0].startswith("-"):
        print("usage: python3 demo_month.py FOLDER    (a new or empty folder)", file=sys.stderr)
        return 2
    try:
        folder = Path(argv[0]).expanduser().resolve()
        real = overlaps_real_logs(folder)
        if real or folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
            print(f"demo_month: {folder} {'overlaps the folders of real logs' if real else 'is not an empty folder'}", file=sys.stderr)
            return 2
        month(folder)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a home that is not known, or links in a circle.
        print(f"demo_month: cannot write to {argv[0]}: {getattr(exc, 'strerror', None) or exc}", file=sys.stderr)
        return 2
    print(f"Invented logs written to {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
