"""Small random databases whose keys, runs, agents and times are so few that they meet, and what to ask of them.

`tree` is the package or another version of it with the same modules, so that two versions can be given the same
database and the same questions. A seed always gives the same ones."""
from dataclasses import replace
import json
import random

T0 = 1797465600.0  # 2026-12-17T00:00Z
HOUR = 3600
RATE = {"input": 1.25, "read": .125, "output": 10}
BOOK = {"as_of": "2026-12-01", "models": {
    "m0": {"unit": "usd", "tiers": [RATE]},
    "m1": {"unit": "credits", "tiers": [{**RATE, "max_context": 50}, {**RATE, "min_context": 51, "input": 3}]}}}
KINDS = ("claude", "claude", "codex", "codex", "normalized", "glm_report")
CLIENTS = {"claude": "claude_code", "codex": "codex"}


def some(R, likely, usual, others):
    return usual if R.random() < likely else R.choice(others)


def activity(R, kind, at):
    if kind == "normalized" and R.random() < .5:
        return {"activity_start": at, "activity_end": at + 99.5, "activity_basis": "own"}
    if kind in CLIENTS and R.random() < .4:
        native = {"activity_start": at - R.choice((0, 9.5, 20 * HOUR)), "activity_end": at + R.choice((0, 5000)), "activity_basis": "native"}
        return {**native, **R.choice(({}, {}, {"shell_until": at + 20 * HOUR}, {"unclear_until": at + 20 * HOUR, "shell_until": at + 5001}))}
    return {}


def events(R, Event, Tokens, kind, runs, calm):
    """The rows of one file, and the run it is a fork of. When calm, rows with one key do not contradict each other."""
    result, mine = [], R.sample(runs, 1 if calm else R.choice((1, 1, 1, 2)))
    vary = (lambda R, likely, usual, others: usual) if calm else some
    fork = R.choice(runs) if kind == "codex" and R.random() < .5 else None
    for n in range(R.choice((0, 1, 3, 8, 14))):
        run, k, extra = R.choice(mine), R.randrange(12), {}
        at = T0 + (k * 7 % 90 - 40) * HOUR  # One time for each key: copies tie.
        if R.random() < (.1 if calm else .4):
            at = R.choice((None, int(T0) + k, *[T0 + R.randrange(-40, 60) * HOUR / R.choice((1, 1, 7)) for _ in range(12)]))
        key = vary(R, .3, f"{kind}:{run}:{k}", [f"r:{k}"])
        if kind == "codex":
            key = f"c:{run}:{k}"
            if fork and R.random() < .8:
                extra["origin_keys"] = R.choice(((f"c:{fork}:{k}",), (f"c:{fork}:{k}", f"c:{fork}:{(k + 5) % 12}"), (f"c:{fork}:{k + 50}", f"c:{fork}:{k}")))
            if n == 0 and R.random() < .4:
                extra["base_keys"] = some(R, .3, (key,), [tuple(f"c:{R.choice(runs)}:{R.randrange(12)}" for _ in range(2))])
        aggregate = kind == "glm_report" or kind == "normalized" and R.random() < .3
        if aggregate:
            start = T0 + R.randrange(-40, 60) * HOUR
            extra.update(start=some(R, .9, start, [None]), end=start + R.choice((0, HOUR, 25 * HOUR)), cli_usd=R.choice((None, "0.10", "3")))
            at = some(R, .8, None, [start])
        elif at is not None:
            extra.update(activity(R, kind, at))
        agent = (f"{run}:main", f"{run}:main", f"{run}:a{k % 2}", None)[k // 3 if calm else R.randrange(4)]
        parent = vary(R, .97, f"{run}:main" if agent and not agent.endswith("main") else None, [f"{run}:a1"] if agent else [None])
        cached = k if calm else R.randrange(20)
        full = k * 10 + cached
        tokens = Tokens(full, cached, 0, 5, 0)
        if R.random() < .2 and not calm:
            tokens = R.choice((Tokens(full + 1, cached, R.choice((0, None, 1)), R.choice((5, 9, None))), Tokens(R.choice((2**70, 2**62)), 0, 0, 0, 0)))
        result.append(Event(key, CLIENTS.get(kind, "other"), vary(R, .97, "p0", ["p1"]), "fixture", vary(R, .9, f"m{k % 3}", ["m0", "m1", "m2"]),
                            vary(R, .8, f"repo{len(run) % 2}", ["repo0", "repo1", "unattributed"]), run, agent, parent,
                            vary(R, .9, "lead", ["reviewer", "unknown"]), "fixture", tokens, "aggregate" if aggregate else "point", at=at,
                            speed=vary(R, .93, "standard", ["fast", "unknown"]), geo="global", **extra))
    return result, fork


def build(store, tree, seed):
    """Fill an empty database."""
    R = random.Random(seed)
    runs = [f"s{'x' * (n % 2)}{n}" for n in range(R.choice((2, 4, 6)))]
    names = [{"name": f"{kind}{n}", "kind": kind, "roots": ["/" + kind], **some(R, .9, {}, [{"accounting_role": "corroborating"}])}
             for n, kind in enumerate(KINDS)]
    config = {"sources": names, "prices": BOOK}
    calm, sessions = R.random() < .4, []
    store.put_config(config, {"state": some(R, .95, "complete", ["running"])})
    for _ in range(R.choice((2, 5, 9, 16))):
        source = R.choice(names)
        rows, fork = events(R, tree.model.Event, tree.model.Tokens, source["kind"], runs, calm)
        if source["kind"] == "claude":
            if sessions and R.random() < .5:  # A resumed session: the responses of an earlier one, under its own run, and some more.
                run = R.choice(runs)
                rows = [replace(e, run=run, agent=e.agent and f"{run}:main", parent=None) for e in R.choice(sessions)] + [e for e in rows if e.run == run]
            sessions.append(rows)
        issues = [{"code": R.choice(("counter_reset_unresolved", "invalid_json")), "line": 3 + n,
                   **some(R, .8, {"when": [R.choice((None, T0 - 2 * HOUR)), R.choice((None, T0 + 2 * HOUR))]}, [{}])} for n in range(R.choice((0, 0, 0, 1, 2)))]
        copy = {**({"parent": fork, "meta_line": 1} if fork else {}), **({"base_line": 2} if any(e.base_keys for e in rows) else {}),
                **({"run": R.choice(runs)} if not rows and source["kind"] == "codex" else {})}
        store.replace_source(f"id{R.randrange(10**6):06}", source["name"], f"/{source['kind']}/{R.randrange(9)}", "d" * 64, rows,
                             {"kind": source["kind"], "issues": issues, **({"codex_copy": copy} if copy else {})}, "accounting_role" not in source)
    with store.db:
        for sid, in store.db.execute("SELECT id FROM sources ORDER BY id").fetchall():
            if R.random() < .12:
                store.db.execute("UPDATE sources SET status=? WHERE id=?", (R.choice(("retired", "rotated", "unavailable")), sid))
        if R.random() < .06:  # Rows that a conversion left as they were.
            scopes = store._scopes()
            for row in store.db.execute(f"SELECT {tree.store.COLUMNS} FROM observations ORDER BY source_id,event_key").fetchall():
                if R.random() < .1:
                    store.db.execute("UPDATE observations SET scope=NULL,at=NULL,more=? WHERE source_id=? AND event_key=?",
                                     (json.dumps(tree.store.unpack(scopes, row), indent=1), *row[:2]))
    if R.random() < .15:
        store.put_config({**config, "sources": names[1:]}, {"state": "complete"})


def questions(tree, seed, selections):
    """Every command that reads events, with each of some random selections: its name, its dates and a function of the store.
    A new way of counting hours must be added here: only then is what it leaves unread compared."""
    R, Q = random.Random(-seed - 1), tree.query

    def rule(name):
        return {"name": name, "since": "2026-12-16T12:00:00Z", "until": "2026-12-18T00:00:00Z",
                **R.choice(({"repos": ["repo0"]}, {"models": ["m0"]}, {"agents": ["s0:main"]}))}
    labels = tree.labels.parse_labels({"schema": tree.labels.SCHEMA, "labels": [rule("one"), rule("two")]}, "0" * 64)

    def acknowledged(store):
        rows = [(s["registration"], s["path"], issue["code"], issue["line"]) for s in store.sources() for issue in s.get("issues", [])[:1]
                + [{"code": "fork_parent_missing", "line": 1}] * ("parent" in s.get("codex_copy", {})) if issue["code"] != "counter_reset_unresolved"]
        return tree.acknowledgments.parse_acknowledgments(json.dumps({"schema": tree.acknowledgments.SCHEMA, "acknowledgments": [
            dict(zip(tree.acknowledgments.FIELDS, (name, path, "d" * 64, code, line))) for name, path, code, line in sorted(set(rows))]}).encode())

    for _ in range(selections):
        since = T0 + R.randrange(-45, 60) * HOUR / R.choice((1, 7))
        until = since + R.choice((HOUR, 10 * HOUR, 47 * HOUR)) + R.choice((0, .1))
        since, until = R.choice(((since, until),) * 6 + ((since, None), (None, until), (None, None)))
        one = lambda values, likely=.15: tuple(R.sample(values, 1)) if R.random() < likely else ()
        agents = one(["main", "a0", "s0:main", "sx1:a1"], .3)
        chosen = Q.Selection(since, until, one(["repo0", "repo1"]), one(["p0", "p1"]), one(["lead", "unknown"]), agents, one(["m0", "m2"]),
                             bool(agents) and R.random() < .6, tuple(R.sample(["repo", "provider", "role", "agent", "model", "client", "run"], R.randrange(4))),
                             R.choice(("buckets", "observed", "recorded", "recorded")))
        named = replace(chosen, labels=labels, group_by=("label",))
        label = replace(named, label=R.choice(("one", "unlabeled")))
        asked = [("report", lambda s: Q.report(s, chosen)), ("labels", lambda s: Q.report(s, named)), ("one label", lambda s: Q.report(s, label)),
                 ("acknowledgments", lambda s: Q.report(s, chosen, acknowledgments=acknowledged(s))), ("runs", lambda s: Q.run_ranking(s, chosen)),
                 ("context", lambda s: Q.context_sizes(s, chosen, None, 40)), ("categories", lambda s: Q.category_breakdown(s, chosen))]
        if None not in (since, until):
            later = replace(chosen, since=until + HOUR, until=until + 12 * HOUR)
            asked += [("series", lambda s: Q.series(s, named, "6h", None)), ("series filtered", lambda s: Q.series(s, chosen, "6h", None)),
                      ("compare", lambda s: Q.compare_periods(s, chosen, later))]
        for name, ask in asked:
            yield name, (since, until), ask
    yield "html", (None, None), lambda s: tree.visual.figures(s, now=T0 + 90 * HOUR, method="buckets")
    yield "html recorded", (None, None), lambda s: tree.visual.figures(s, now=T0 + 90 * HOUR, method="recorded")


def answer(ask, store):
    try:
        return json.dumps(ask(store))
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return f"{type(exc).__name__}: {exc}"


def kinds(store, text):
    """What a report of this database met; a kind that no database has is a hole in the comparison."""
    result = json.loads(text)
    coverage, found = result["coverage"], {result["status"]}
    found |= {name for name in ("conflicts", "copied_responses_reattributed", "copied_codex_history", "continued_codex_sessions", "hierarchy_issues",
                                "speed_geo_mismatches", "source_issues_outside_selection", "inactive_registrations", "rotated_sources",
                                "retained_history_excluded", "aggregate_detail_overlaps", "corroborating_sources_excluded_from_sums") if coverage.get(name)}
    found |= {name for name, n in coverage["omitted"].items() if n}
    found |= {issue["code"] for issue in coverage["source_issues"] + coverage["hierarchy_issues"] + coverage["conflicts"]}
    for name, where in (("stored once per run", "json_extract(more,'$.key')<>event_key"), ("base keys", "json_extract(more,'$.base_keys')<>''"),
                        ("native times", "active_from IS NOT NULL"), ("left as a payload", "scope IS NULL"), ("huge count", "input_total>=1<<62"),
                        ("aggregate with a time", "json_extract(more,'$.time_kind')='aggregate' AND at IS NOT NULL")):
        found |= {name} if store.db.execute(f"SELECT 1 FROM observations WHERE {where} LIMIT 1").fetchone() else set()
    return found
