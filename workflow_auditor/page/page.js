"use strict";
/* Draws the visual report. Python computed every figure; here they are only formatted, placed and drawn.
   A figure is a pair [value, state]. State: "" exact, "+" at least, "~" the known part of a total that is
   withheld, "?" unknown. Names come from logs, so they reach the page as text and never as markup. */
{
const DATA = JSON.parse(document.getElementById("data").textContent);
const $ = id => document.getElementById(id);
const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
};
const svg = (tag, attributes) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const name in attributes) node.setAttribute(name, attributes[name]);
  return node;
};
const put = (id, ...children) => $(id).replaceChildren(...children);
const color = tool => `var(--${DATA.tools[tool].colour})`;

/* ---- what is shown ---- */

const chosen = { period: DATA.periods.length - 1, tool: 0, run: 0, rows: {} };  // `rows`: how many of each long list
let view, period;
const single = () => chosen.tool > 0;  // One tool, picked among several.
const shownTools = () => DATA.tools.map((_, i) => i).filter(i => !single() || i === chosen.tool - 1);
const slight = (() => {  // Tools with under 1% of the hours of the longest period: shown, and quietly.
  const { h: [all], t } = DATA.periods[DATA.periods.length - 1].views[0];
  return new Set(DATA.tools.map((_, i) => i).filter(i => all && t[i][1] !== "?" && t[i][0] < all * .01));
})();
const quiet = i => slight.has(i) && !single();

/* ---- words ---- */

const recorded = DATA.activity === "recorded";  // Hours from the times in the logs, and not from ten-minute blocks.
const meanwhile = recorded ? "at the same time" : "within the same ten minutes";
const down = (v, digits) => Math.floor(v * 10 ** digits + 1e-6) / 10 ** digits;
const number = (v, state) => {  // With a state the figure is not the total: it is rounded down, never above what is known.
  const near = state ? down(v, v < 10 ? 1 : 0) : v;
  return !v ? "0" : near < .05 ? "<0.1" : near < 9.95 ? near.toFixed(1) : Math.round(near).toLocaleString("en-US");
};
const bare = ([v, state]) => state !== "+" ? number(v, state) : v < .1 ? ">\u20090" : `≥\u2009${number(v, state)}`;
const worded = ([v, state]) => state === "~" ? `${number(v, state)} known` : state !== "+" ? number(v) : v < .1 ? "more than 0" : `at least ${number(v, state)}`;
const short = (figure, unit = "") => figure[1] === "?" ? "unknown" : bare(figure) + unit;  // For tight places.
const spoken = (figure, unit) => `${figure[1] === "?" ? "unknown" : worded(figure)} ${unit}`;
/* When the whole view is partial, the headline and each panel say so once, and the figures stay clean. */
const stated = (label, state) => label + (state === "+" ? ", at least" : state === "~" && view.status !== "partial" ? ", known part" : "");
const duration = ([v, state]) => {
  if (state === "?") return "Unknown";
  if (v > 0 && v * 60 < 1) return state === "+" ? ">\u20090 min" : "<1 min";
  const minutes = state ? down(v * 60, 0) : Math.round(v * 60), rest = minutes % 60;
  if (v >= 100) return `${state === "+" ? "≥\u2009" : ""}${number(v, state)} h`;
  return (state === "+" ? "≥\u2009" : "") + (minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`);
};
const percent = share => share == null ? "" : share > 0 && share < .005 ? "<1%" : share < 1 && share >= .995 ? ">99%" : `${Math.round(share * 100)}%`;
const big = ([v, state]) => {
  const [size, letter] = [[1e9, "B"], [1e6, "M"], [1e3, "K"]].find(([size]) => v >= size) ?? [1, ""];
  return letter ? (state ? down(v / size, 1) : v / size).toFixed(1) + letter : String(v);
};
const plural = (n, one, many) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
const LONG = { weekday: "long", month: "long", day: "numeric" };
const FULL = { month: "long", day: "numeric", year: "numeric" };
const date = (day, options = { month: "short", day: "numeric" }) =>
  new Date(`${day}T00:00:00Z`).toLocaleDateString("en-US", { ...options, timeZone: "UTC" });

const amount = (v, unit, state) => {
  const digits = v !== 0 && v < 100 ? 2 : 0, near = state ? down(v, digits) : v, sign = unit === "USD" ? "$" : "";
  if (v > 0 && near < .005) return state === "+" ? `>\u2009${sign}0` : `<${sign}0.01`;
  return sign + near.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
};
const cost = ({ unit, min, max, s }) => {
  if (unit == null) return "No price";
  if (!unit) return "0";  // Usage known to be zero: nothing in any unit.
  const low = amount(min, unit, s), high = amount(max, unit, s);
  return (low === high ? high : `${low} to ${high}`) + (unit === "USD" ? "" : ` ${unit}`);
};

/* "No activity" is only for dates known to be empty. */
const opening = ([v, state], length) => state === "?" ? [`Hours unknown for these ${length}.`]
  : v ? [`${worded([v, state]).replace(/^./, c => c.toUpperCase())} `, "agent-hours", ` in ${length}. `]
    : [`No ${state ? "known " : ""}${recorded ? "active time" : "activity"} in ${length}.`];
const noRuns = ([n, state], unknown) => n || state === "?"  // The hours of a run can be known to be 0.
  ? `No run in these dates has ${recorded ? `${state || unknown ? "known " : ""}active time` : state || unknown ? "known hours" : "activity"}, so none can be drawn.` : `No ${state ? "known " : ""}runs in these dates.`;
const atWork = (once, from, to) => {  // The most agents at once in a slot of the timeline.
  const most = Math.max(0, ...once.filter(([x], i) => x < to && (i + 1 < once.length ? once[i + 1][0] : x) > from).map(([, n]) => n));
  const agents = plural(most, "agent", "agents");
  return recorded && most ? `up to ${agents}` : `${agents} working`;  // No longer than the other: a phone has no more room.
};
const during = (bars, from, to) => bars.some(([a, b]) => a < to && b > from);
const agentsLabel = ([outside, idle] = [0, 0]) =>  // Why the timeline has more rows than agents are counted, or fewer.
  ["Agents", outside && `without ${outside} dated outside`, idle && `${idle} never active`].filter(Boolean).join(", ");
const compared = ({ why, percent: change }, v, days) => {
  const rounded = Math.round(change);
  return why === "none" ? (v ? ` No ${recorded ? "active time" : "activity"} was recorded in ${days}.` : "")
    : why === "unknown" ? ` There is no comparison with ${days}, because one of the two totals is not known.`
      : why === "start" ? ` There is no comparison with ${days}, because the history of a tool starts after they do.`
        : rounded ? ` That is ${Math.abs(rounded).toLocaleString("en-US")}% ${rounded > 0 ? "more" : "less"} than was recorded in ${days}.`
          : ` That is the same as was recorded in ${days}.`;
};

/* ---- names ---- */

const ROLES = { lead: "Lead", implementer: "Implementation", reviewer: "Review", scout: "Research", unknown: "Not recorded" };
const STANDARD = { repos: { unattributed: "Not tied to a repository" }, roles: ROLES, models: { unknown: "Not recorded" } };
const HIDDEN = { repos: "Repository", labels: "Task", roles: "Role", limits: "Limit" };
const name = (kind, index) => {
  const entry = (kind === "limits" ? DATA.limits.names : DATA[kind])[index];
  if (entry.standard) return STANDARD[kind][entry.standard];
  return HIDDEN[kind] && $("hide").checked ? `${HIDDEN[kind]} ${index + 1}` : entry.name;
};
const named = (tag, className, text) => {  // A name can be long or run right to left: isolate it, and give it whole on hover.
  const node = el(tag, className), isolated = el("bdi", "", text);
  node.title = text;
  node.append(isolated);
  return node;
};

/* ---- the floating label ---- */

const tip = $("tip");
const hideTip = () => { tip.hidden = true; };
const showTip = (at, title, rows) => {
  tip.replaceChildren(el("p", "", title), ...rows.map(([paint, value, label]) => {
    const row = el("div"), dot = el("i");
    dot.style.background = paint || "transparent";
    row.append(dot, el("strong", "", value), el("span", "", label));
    return row;
  }));
  tip.hidden = false;
  const left = Math.min(innerWidth - tip.offsetWidth - 8, at.x + 14), top = at.y - tip.offsetHeight - 12;
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.max(8, top)}px`;
};
const explain = (node, title, rows) => {
  const box = () => { const b = node.getBoundingClientRect(); return { x: b.left + b.width / 2, y: b.top }; };
  node.addEventListener("pointermove", e => showTip({ x: e.clientX, y: e.clientY }, title, rows));
  node.addEventListener("focus", () => showTip(box(), title, rows));
  node.addEventListener("pointerleave", hideTip);
  node.addEventListener("blur", hideTip);
};
const byTool = parts => shownTools().filter(i => parts[i][0] !== 0).map(i => [color(i), short(parts[i], " h"), DATA.tools[i].name]);
const listing = parts => byTool(parts).map(([, value, label]) => `${label} ${value}`).join(", ");
const known = parts => parts.map(([v]) => v ?? 0);  // For drawing.

/* ---- the days ---- */

let day = null;  // The day pointed at, or null.
const stack = () => {
  const node = el("div", "stack");
  node.append(...DATA.tools.map(tool => el("i", tool.colour)));
  return node;
};
const fill = (node, height, parts, least = "2px") => {  // `height` is a share of the chart; the parts share it out.
  const most = Math.max(...parts);
  node.style.height = `${height * 100}%`;
  node.style.minHeight = height ? least : "0";
  parts.forEach((value, i) => {
    node.children[i].style.flexGrow = value * 1e6;  // Growths that add up to less than 1 would leave a gap.
    node.children[i].style.display = value > most * .01 ? "" : "none";  // Thinner than the gap beside it.
  });
};
const readout = () => {
  const now = day == null ? null : view.days[day], total = now ? now.h : view.average.h;
  const part = total[1] === "~" ? ", known part" : "";
  put("read-label", ...(now ? [date(now.d, LONG) + part] : [el("span", "dash"), `Average per day${part}`]));
  const value = $("read-value");
  if (total[1] === "?") value.textContent = "Unknown";
  else value.replaceChildren(bare(total), el("small", "", "agent-hours"));
  const entry = (label, [v, state], colour) => {
    const box = el("div"), term = el("dt"), figure = el("dd", "", state === "?" ? "Unknown" : bare([v, state]));
    if (colour) term.append(el("i", colour));
    term.append(el("span", "", label));
    if (state !== "?") figure.append(el("small", "", "h"));
    box.append(term, figure);
    return box;
  };
  const parts = now ? now.t : view.average.t;
  put("legend", ...shownTools().filter(i => !quiet(i)).map(i => entry(DATA.tools[i].name, parts[i], DATA.tools[i].colour)),
    entry("On the clock", now ? now.c : view.average.c));
  put("slight", ...shownTools().filter(quiet).map(i => {
    const one = el("span");
    one.append(el("i", DATA.tools[i].colour), `${DATA.tools[i].name} ${short(parts[i], " h")}`);
    return one;
  }));
  const plot = $("plot"), index = day ?? view.days.length - 1, at = view.days[index];
  plot.classList.toggle("pick", !!now);
  [...$("cols").children].forEach((column, i) => column.classList.toggle("at", i === day));
  plot.setAttribute("aria-valuenow", index);
  plot.setAttribute("aria-valuetext", `${date(at.d, LONG)}: ${spoken(at.h, "agent-hours")}, ${spoken(at.c, "hours on the clock")}`);
};
const drawDays = () => {
  const days = view.days, highest = Math.max(1, ...days.map(d => d.h[0] ?? 0));
  const step = [1, 2, 5, 10, 20, 50, 100, 200, 500].find(s => highest / s <= 5) || 1000, top = Math.ceil(highest / step) * step;
  const lines = [];
  for (let v = 0; v <= top; v += step) {
    const line = el("div", "line");
    line.style.bottom = `${v / top * 100}%`;
    line.append(el("span", "", v.toLocaleString("en-US")));
    lines.push(line);
  }
  put("grid", ...lines);
  const cols = $("cols");
  if (cols.children.length !== days.length) cols.replaceChildren(...days.map((_, i) => {
    const column = el("div", "col");
    column.style.setProperty("--k", i);
    column.append(stack());
    return column;
  }));
  days.forEach((d, i) => {
    const node = cols.children[i].firstChild;
    node.classList.toggle("unknown", d.h[1] === "?");
    fill(node, (d.h[0] ?? 0) / top, known(d.t));
  });
  $("average").style.bottom = `${(view.average.h[0] ?? 0) / top * 100}%`;
  $("average").hidden = !view.average.h[0];
  const plot = $("plot"), week = days.length < 10;
  plot.setAttribute("aria-valuemin", 0);
  plot.setAttribute("aria-valuemax", days.length - 1);
  put("dates", ...days.map((d, i) => {
    const node = el("span", !week && i === days.length - 1 ? "end" : "");
    if (week) node.append(el("b", "", date(d.d, { weekday: "short" })));
    else if (new Date(`${d.d}T00:00:00Z`).getUTCDay() === 1) node.append(el("b", "", date(d.d)));
    return node;
  }));
};
const table = (head, lines, words = 1) => {  // The first `words` columns hold words, and the others figures.
  const row = (tag, cells) => {
    const line = el("tr");
    line.append(...cells.map((text, i) => { const cell = el(tag, i < words ? "" : "r", text); if (tag === "th") cell.scope = "col"; return cell; }));
    return line;
  };
  const node = el("table"), thead = el("thead"), tbody = el("tbody");
  thead.append(row("th", head));
  tbody.append(...lines.map(cells => row("td", cells)));
  node.append(thead, tbody);
  return node;
};
const dayTable = () => {
  const tools = shownTools(), several = tools.length > 1;
  const some = view.days.some(d => d.h[1] === "~") && !view.days.every(d => d.h[1] === "~");
  put("day-table", table(["Day", ...tools.map(i => DATA.tools[i].name), ...(several ? ["All tools"] : []), "On the clock"],
    view.days.map(d => [date(d.d, { weekday: "short", month: "short", day: "numeric" }) + (some && d.h[1] === "~" ? ", known part" : ""),
      ...tools.map(i => short(d.t[i])), ...(several ? [short(d.h)] : []), short(d.c)])));
};

/* ---- one run: how many agents at once, one row per agent, and a cursor through both ---- */

const FEW_AGENTS = 13, FIRST = 8, MORE = 24, SLOT = 600;
let moveCursor = () => {}, drawnAt = 0;
const pad = n => String(n).padStart(2, "0");
const local = (run, x) => {  // The zone's own clock, from the offsets Python gives.
  const offset = run.tz.reduce((found, [from, seconds]) => from <= x ? seconds : found, run.tz[0][1]);
  return new Date((run.at + x + offset) * 1000);
};
const clock = (run, x) => { const t = local(run, x); return `${pad(t.getUTCHours())}:${pad(t.getUTCMinutes())}`; };
const dayOf = (run, x) => local(run, x).toISOString().slice(0, 10);
const end = run => run.spans[run.spans.length - 1][1];
const title = run => run.labels.length ? run.labels.slice(0, 2).map(i => name("labels", i)).join(", ") +
  (run.labels.length > 2 ? ` and ${run.labels.length - 2} more` : "") : place(run);
const place = run => run.repos.slice(0, 2).map(i => name("repos", i)).join(", ") +
  (run.repos.length > 2 ? ` and ${run.repos.length - 2} more` : "");

const ordered = run => {  // A few agents in the order they started; of many, the lead and then those with most hours.
  if (run.agents.length <= FEW_AGENTS) return run.agents;
  const lead = run.agents.find(a => DATA.roles[a.r].standard === "lead"), hours = a => a.iv.length ? a.h[0] : -1;
  return [...(lead ? [lead] : []), ...run.agents.filter(a => a !== lead).sort((a, b) => hours(b) - hours(a))];
};
const drawTimeline = run => {
  const slider = $("timeline"), sizes = getComputedStyle(slider);
  const wide = slider.clientWidth - parseFloat(sizes.getPropertyValue("--a")) - parseFloat(sizes.getPropertyValue("--b"));
  drawnAt = slider.clientWidth;
  const length = run.spans.reduce((n, [a, b]) => n + b - a, 0), breaks = run.spans.length - 1;
  const gap = breaks ? Math.min(3, 24 / breaks) : 0, scale = (100 - gap * breaks) / length;
  const starts = [];  // Where each stretch of work begins, in % of the width.
  run.spans.reduce((at, [a, b], i) => { starts[i] = at; return at + (b - a) * scale + gap; }, 0);
  const stretch = x => { const i = run.spans.findIndex(([, b]) => x <= b); return i < 0 ? run.spans.length - 1 : i; };
  const position = x => { const i = stretch(x); return starts[i] + Math.max(0, x - run.spans[i][0]) * scale; };
  const between = (node, a, b) => { node.style.left = `${position(a)}%`; node.style.width = `${position(b) - position(a)}%`; return node; };

  let path = "", before = 0;  // One outline for each time somebody works; nothing is drawn over a pause.
  for (const [x, n] of run.once) {
    const at = (before ? position(x) : starts[run.spans.findIndex(([, b]) => x < b)] + (x - run.spans.find(([, b]) => x < b)[0]) * scale) * 10;
    path += `${before ? "L" : "M"}${at},${run.peak - before}L${at},${run.peak - n}`;
    before = n;
  }
  const drawing = svg("svg", { viewBox: `0 0 1000 ${run.peak}`, preserveAspectRatio: "none", "aria-hidden": true });
  drawing.append(svg("path", { class: "area", d: path }), svg("path", { class: "edge", d: path, "vector-effect": "non-scaling-stroke" }));
  const atOnce = el("div", "row at-once"), holder = el("div");
  holder.append(drawing);
  atOnce.append(el("span", "", "At once"), holder, el("span", "v", `up to ${run.peak}`));

  const roleless = agent => !agent.whole && DATA.roles[agent.r].standard === "unknown";
  const many = run.agents.length > FEW_AGENTS, agents = many ? ordered(run).slice(0, chosen.rows.agents ?? FIRST) : run.agents;
  const labelled = (agent, n) => agent.whole ? "Run total" : roleless(agent) ? `Agent ${n + 1}` : name("roles", agent.r);
  const rows = agents.map((agent, n) => {
    const row = el("div", "row"), track = el("div", "track"), bars = [];
    const label = labelled(agent, n);
    for (const [a, b] of agent.iv) {  // Pieces closer than two pixels are drawn as one: a screen cannot show the space.
      const last = bars[bars.length - 1], together = last && stretch(last[1]) === stretch(b);
      if (together && (a - last[1]) * scale / 100 * wide < 2) last[1] = b;
      else {
        if (together) track.append(between(el("i", "wait"), last[1], a));
        bars.push([a, b]);
      }
    }
    track.append(...bars.map(([a, b]) => {
      const bar = between(el("i", DATA.tools[agent.t].colour), a, b);
      bar.style.borderRadius = `${Math.min(breaks ? 5 : 8, Math.max(1, (b - a) * scale / 100 * wide * .3))}px`;  // A short bar stays a bar, not an oval.
      return bar;
    }));
    if (!agent.iv.length) {
      track.classList.add("unknown");
      track.append("hours unknown", el("em"));
    }
    row.append(named("span", roleless(agent) ? "plain" : "", label), track, el("span", "v", agent.iv.length ? duration(agent.h) : ""));
    row.addEventListener("pointermove", e => showTip({ x: e.clientX, y: row.getBoundingClientRect().bottom + tip.offsetHeight + 18 },
      roleless(agent) ? `${label}, role not recorded` : label, [[color(agent.t), duration(agent.h), agent.m.map(i => name("models", i)).join(", ")]]));
    row.addEventListener("pointerleave", hideTip);
    return row;
  });
  const lanes = el("div", "lanes");
  lanes.append(...rows);
  put("agent-table", table(["Agent", "Tool", "Models", "Agent-hours"], agents.map((agent, n) => [labelled(agent, n), DATA.tools[agent.t].name,
    agent.m.map(i => name("models", i)).join(", "), agent.iv.length ? duration(agent.h) : "unknown"]), 3));

  const axis = el("div", "axis"), last = end(run), several = dayOf(run, 0) !== dayOf(run, last);
  const mark = x => several ? `${date(dayOf(run, x))}, ${clock(run, x)}` : clock(run, x);
  if (several) axis.classList.add("dated");
  const wanted = [0];  // The first tick is the start; the others are round hours.
  if (breaks) wanted.push(...run.spans.slice(1).map(([a]) => a));
  else {
    const step = [1, 2, 3, 6, 12, 18, 36, 72, 144].map(n => n * SLOT).find(n => last / n <= 5) ?? 144 * SLOT;
    const past = (local(run, 0) / 1000) % step;
    for (let x = step - past; x < last; x += step) wanted.push(x);
  }
  [...wanted, last].forEach((x, i) => {
    const tick = el("span", i === wanted.length ? "last" : i ? "" : "first");
    if (several) tick.append(el("b", "", date(dayOf(run, x))), el("b", "", clock(run, x)));
    else tick.textContent = clock(run, x);
    tick.style.left = `${position(x)}%`;
    axis.append(tick);
  });

  const stretches = el("div", "stretches");  // With long pauses, each stretch of work stands on its own ground.
  if (breaks) stretches.append(...run.spans.map(([a, b], i) => {
    const node = el("i");
    node.style.left = `${starts[i]}%`;
    node.style.width = `${(b - a) * scale}%`;
    return node;
  }));
  const cursor = el("div", "cursor"), line = el("i"), bubble = el("b");
  cursor.append(line, bubble);
  put("timeline", stretches, atOnce, lanes, axis, cursor);
  fitAxis();

  const notes = [], without = run.agents.filter(roleless).length;
  if (many) {
    notes.push(...steps("agents", run.agents.length, "agents"));
    if (agents.length < run.agents.length) notes.push(`${roleless(agents[0]) ? "The" : "The lead and the"} ${agents.length - (roleless(agents[0]) ? 0 : 1)} agents with most hours.`);
  }
  if (without) notes.push(`${without === run.agents.length && without > 1 ? "No agent has a recorded role." : `${without.toLocaleString("en-US")} of the ${run.agents.length.toLocaleString("en-US")} agents ${without === 1 ? "has" : "have"} no recorded role.`}`);
  if (breaks) notes.push("The gaps are pauses of more than two hours, drawn short.");
  put("run-notes", ...notes.filter(n => n instanceof Node), el("p", "aside", notes.filter(n => typeof n === "string").join(" ")));

  const slots = run.spans.flatMap(([a, b]) => Array.from({ length: Math.ceil((b - a) / SLOT) }, (_, i) => a + i * SLOT));
  const middle = i => Math.min(slots[i] + SLOT / 2, last);
  const text = i => `${mark(slots[i])}, ${atWork(run.once, slots[i], slots[i] + SLOT)}`;
  let at = null;
  slider.setAttribute("aria-valuemin", 0);
  slider.setAttribute("aria-valuemax", slots.length - 1);
  slider.setAttribute("aria-valuenow", 0);
  slider.setAttribute("aria-valuetext", text(0));
  moveCursor = i => {
    at = i;
    cursor.classList.toggle("on", i != null);
    rows.forEach((row, j) => row.classList.toggle("off", i != null && !during(agents[j].iv, slots[i], slots[i] + SLOT)));
    if (i == null) return;
    const left = position(middle(i));
    line.style.left = bubble.style.left = `${left}%`;
    bubble.textContent = text(i);
    bubble.style.transform = `translateX(${-left}%)`;
    slider.setAttribute("aria-valuenow", i);
    slider.setAttribute("aria-valuetext", text(i));
  };
  slider.onpointermove = e => {
    const box = cursor.getBoundingClientRect(), x = (e.clientX - box.left) / box.width * 100;
    if (x < 0 || x > 100) return moveCursor(null);
    let nearest = 0;
    slots.forEach((_, i) => { if (Math.abs(position(middle(i)) - x) < Math.abs(position(middle(nearest)) - x)) nearest = i; });
    moveCursor(nearest);
  };
  slider.onpointerleave = slider.onblur = () => moveCursor(null);
  slider.onkeydown = e => { const next = arrow(e, at ?? -1, slots.length); if (next !== undefined) moveCursor(next); };
};
const fitAxis = () => {  // Keeps the first and the last tick, and the others that fit between them.
  const ticks = [...document.querySelectorAll(".axis span")];
  ticks.forEach(tick => { tick.hidden = false; });
  const boxes = ticks.map(tick => tick.getBoundingClientRect()), last = boxes[boxes.length - 1];
  let edge = boxes[0]?.right;
  ticks.slice(1, -1).forEach((tick, i) => {
    const box = boxes[i + 1];
    if (box.left < edge + 12 || box.right > last.left - 12) tick.hidden = true;
    else edge = box.right;
  });
};
const arrow = (e, i, n) => {
  const next = { ArrowRight: i + 1, ArrowUp: i + 1, ArrowLeft: i - 1, ArrowDown: i - 1, Home: 0, End: n - 1, Escape: null };
  if (!(e.key in next)) return undefined;
  e.preventDefault();
  return next[e.key] == null ? null : Math.max(0, Math.min(n - 1, next[e.key]));
};
const steps = (list, total, many) => {  // A long list grows by steps, and closes again.
  const shown = Math.min(total, chosen.rows[list] ?? FIRST), next = Math.min(total, shown + MORE);
  const button = (id, text, rows) => {
    const node = el("button", "more", text);
    node.type = "button";
    node.id = id;
    node.onclick = () => {
      if (rows) chosen.rows[list] = rows; else delete chosen.rows[list];
      render();
      ($(id) ?? $(`more-${list}`) ?? $(`fewer-${list}`)).focus({ preventScroll: true });
    };
    return node;
  };
  return [...(shown < total ? [button(`more-${list}`, `Show ${next - shown} more ${many}`, next)] : []),
    ...(shown > FIRST ? [button(`fewer-${list}`, "Show fewer", 0)] : [])];
};

const definition = ([label, value]) => {
  const box = el("div");
  box.append(el("dt", "", label), el("dd", "", value));
  return box;
};
const drawRuns = () => {
  const runs = view.largest, [all, state] = view.runs;
  $("runs-tile").hidden = !runs.length;
  $("runs-none").hidden = !!runs.length;
  if (!runs.length) {
    ["runs", "run-title", "run-when", "run-facts", "timeline", "agent-table", "run-notes"].forEach(id => put(id));  // No name stays behind.
    $("runs-none").textContent = noRuns(view.runs, view.runs_without_hours);
    return;
  }
  chosen.run = Math.min(chosen.run, runs.length - 1);
  const buttons = runs.map((run, i) => {
    const button = el("button", "run"), text = el("span"), last = dayOf(run, end(run));
    const when = `${date(dayOf(run, 0))}${end(run) < 48 * 3600 ? `, ${clock(run, 0)}` : ` to ${date(last)}`}`;
    button.type = "button";
    button.setAttribute("aria-pressed", i === chosen.run);
    const where = el("small");
    if (run.labels.length) where.append(named("span", "", place(run)), ",\u00a0");
    where.append(run.labels.length ? when : named("span", "", place(run)));
    text.append(run.labels.length ? named("b", "", title(run)) : el("b", "", when), where);  // First what tells the runs apart.
    button.append(text, el("span", "v", short(run.h, " h")));
    button.onclick = () => { chosen.run = i; delete chosen.rows.agents; render(); $("runs").children[i].focus({ preventScroll: true }); };
    return button;
  });
  const lines = [];
  if (all > runs.length || state === "+") lines.push(`The ${runs.length > 1 ? `${runs.length} ` : ""}largest of ${state === "+" ? "at least " : ""}${plural(all, "run", "runs")}.`);
  if (view.status === "partial") lines.push("Their hours are the known part.");
  if (view.runs_without_hours) lines.push(`${plural(view.runs_without_hours, "run has", "runs have")} unknown hours.`);
  put("runs", ...buttons, ...(lines.length ? [el("p", "aside", lines.join(" "))] : []));

  const run = runs[chosen.run], last = end(run), sameDay = dayOf(run, 0) === dayOf(run, last);
  $("run-title").replaceChildren(el("bdi", "", title(run)));
  put("run-when", ...(run.labels.length ? [el("bdi", "", place(run)), ", "] : []),
    sameDay ? `${date(dayOf(run, 0), LONG)}, ${clock(run, 0)} to ${clock(run, last)}`
      : `${date(dayOf(run, 0), LONG)}, ${clock(run, 0)} to ${date(dayOf(run, last), LONG)}, ${clock(run, last)}`);
  put("run-facts", ...[[stated("On the clock", run.c[1]), duration(run.c).replace("≥\u2009", "")],
    [stated("Agent-hours", run.h[1]), number(...run.h)], [agentsLabel(run.apart), `${run.n.toLocaleString("en-US")}${run.peak > 1 ? `, up to ${run.peak} at once` : ""}`],
    [stated("List price", run.cost[0]?.s), run.cost.map(cost).join(" and ") || "Unknown"]].map(definition));
  drawTimeline(run);
};

/* ---- where the hours went ---- */

const listed = (id, groups) => groups.length <= FIRST + 1 ? groups : groups.slice(0, chosen.rows[id] ?? FIRST);
const extras = (id, groups, many, more) => [
  ...(groups.length > FIRST + 1 ? steps(id, groups.length, many) : []),
  ...(more ? [el("p", "aside", more)] : [])];
const drawRepos = () => {
  const groups = view.repos.list, highest = Math.max(0, ...groups.flatMap(g => g.d.map(([, h]) => h[0] ?? 0))) || 1;
  put("repos", ...listed("repos", groups).map(group => {
    const text = name("repos", group.i), row = el("div", "repo"), mini = el("div", "mini");
    const cells = view.days.map(() => el("div")), days = new Map(group.d.map(([i, h, parts]) => [i, [h, parts]]));
    days.forEach(([h, parts], i) => {
      const node = stack();
      node.classList.toggle("unknown", h[1] === "?");
      fill(node, (h[0] ?? 0) / highest, known(parts), "1px");
      cells[i].append(node);
      cells[i].addEventListener("pointermove", e => showTip({ x: e.clientX, y: e.clientY }, date(view.days[i].d, LONG), byTool(parts)));
      cells[i].addEventListener("pointerleave", hideTip);
    });
    mini.append(...cells);
    walk(mini, `${text}, agent-hours per day`, cells.length, group.d[group.d.length - 1]?.[0] ?? 0,
      i => date(view.days[i].d, LONG) + (days.has(i) ? `: ${listing(days.get(i)[1])}` : `: no ${view.days[i].h[1] ? "known " : ""}hours`),
      i => {
        cells.forEach((cell, k) => cell.classList.toggle("at", k === i));
        if (i == null) return hideTip();
        const box = cells[i].getBoundingClientRect(), found = days.get(i);
        showTip({ x: box.left + box.width / 2, y: box.top }, date(view.days[i].d, LONG),
          found ? byTool(found[1]) : [["", view.days[i].h[1] ? "No known hours" : "No hours", ""]]);
      });
    row.append(named("span", "n", text), mini, el("span", "v", percent(group.s)), el("span", group.h[1] === "?" ? "v unknown" : "v", short(group.h, " h")));
    return row;
  }), ...(groups.length ? [] : [el("p", "none", "Nothing in these dates.")]),
  ...extras("repos", groups, "repositories", view.repos.over && `An agent that worked in two repositories ${meanwhile} counts in both, so these add up to more than the total.`));
};
const walk = (node, label, n, first, text, show) => {  // The arrow keys show in a small chart what the pointer shows.
  let at = null;
  const move = i => {
    at = i;
    node.setAttribute("aria-valuenow", i ?? first);
    node.setAttribute("aria-valuetext", text(i ?? first));
    show(i);
  };
  for (const [name, value] of [["role", "slider"], ["tabindex", 0], ["aria-label", label], ["aria-valuemin", 0], ["aria-valuemax", n - 1],
    ["aria-valuenow", first], ["aria-valuetext", text(first)]]) node.setAttribute(name, value);
  node.addEventListener("keydown", e => { const next = arrow(e, at ?? first, n); if (next !== undefined) move(next); });
  node.addEventListener("focus", () => { if (node.matches(":focus-visible")) move(first); });
  node.addEventListener("blur", () => { at = null; show(null); });
};
const drawBars = (id, many, over) => {
  const groups = view[id].list, box = $(id), highest = groups[0]?.h[0] || 1;
  const widest = Math.max(0, ...groups.map(g => short(g.h).length));
  box.style.setProperty("--v", `${Math.max(34, widest * 9.4 + 4)}px`);
  const bars = el("div", "bars"), rows = listed(id, groups);
  bars.style.setProperty("--rows", Math.ceil(rows.length / 2));
  bars.append(...rows.map(group => {
    const text = name(id, group.i), row = el("div", "bar"), track = el("div"), bar = el("span", "s");
    row.tabIndex = 0;
    row.setAttribute("role", "img");
    const share = group.s == null ? "" : `, ${percent(group.s)} of the ${view.h[1] ? "known hours" : "total"}`, unknown = group.h[1] === "?";
    row.setAttribute("aria-label", `${text}: ${spoken(group.h, "agent-hours")}${share}${unknown ? "" : `. ${listing(group.t)}`}`);
    bar.style.width = `${(group.h[0] ?? 0) / highest * 100}%`;
    const parts = known(group.t);
    shownTools().forEach(i => {
      if (parts[i] <= Math.max(...parts) * .01) return;
      const part = el("i", DATA.tools[i].colour);
      part.style.flexGrow = parts[i] * 1e6;
      bar.append(part);
    });
    if (group.h[0]) track.append(bar);
    row.append(named("span", "n", text), track, el("span", unknown ? "v unknown" : "v", short(group.h)));
    explain(row, text + share, unknown ? [["", "Hours unknown", ""]] : byTool(group.t));
    return row;
  }));
  put(id, ...(groups.length ? [bars] : [el("p", "none", "Nothing in these dates.")]), ...extras(id, groups, many, view[id].over && over));
};

/* ---- the whole page ---- */

const headline = () => {
  const [v, state] = view.h, first = view.repos.list[0];
  const lines = opening(view.h, `${period.n}\u00a0days`).map((text, i) => i === 1 ? el("b", "", text) : text);
  if (v && first?.s) {
    const where = el("span"), text = name("repos", first.i);
    where.append(`${percent(first.s)} `, state ? "of them " : "", DATA.repos[first.i].standard ? "were not tied to a repository" : "went to ");
    if (!DATA.repos[first.i].standard) where.append(el("bdi", "", text));
    where.append(".");
    lines.push(where);
  }
  put("headline", ...lines);

  const partial = view.status === "partial";
  const said = partial ? "" : compared(view.change, v, `the ${period.n} days before`);
  const from = date(period.since, period.since.slice(0, 4) === DATA.until.slice(0, 4) ? { month: "long", day: "numeric" } : FULL);
  const lead = [`${from} to ${date(DATA.until, FULL)}.${said}`];
  if (partial) {
    const link = el("a", "", "See why");
    link.href = "#notes-section";
    lead.push(" Part of the history is missing or in doubt, so these are the known figures, not totals. ", link, ".");
  }
  put("lead", ...lead);
};
const drawFacts = () => {  // A figure that is not known has nothing to say here: the headline, the legend or the notes say it.
  const facts = [view.c[1] !== "?" && [stated("on the clock", view.c[1]), `${number(...view.c)} h`],
    view.parallel != null && ["agents at once, on average", view.parallel.toFixed(1)],
    ...view.costs.filter(c => c.unit || !quiet(c.tool)).map(c => [stated(`${DATA.tools[c.tool].name} at list price`, c.s), cost(c)]),
    view.input[1] !== "?" && [stated(view.cached == null ? "input tokens" : `input tokens, ${percent(view.cached)} from cache`, view.input[1]), big(view.input)],
    view.runs[1] !== "?" && [stated("runs", view.runs[1]), view.runs[0].toLocaleString("en-US")]].filter(Boolean);
  put("facts", ...facts.map(([label, value]) => { const box = definition([label, value]); box.prepend(box.lastChild); return box; }));
  fitFacts();
};
const fitFacts = () => {  // One row if every tile keeps its lines whole; if not, two or three even rows.
  const box = $("facts"), tiles = [...box.children];
  const whole = () => box.scrollWidth <= box.clientWidth && tiles.every(tile => [...tile.children].every(line => line.scrollWidth <= line.clientWidth));
  box.classList.add("measure");
  for (const rows of [1, 2, 3]) {
    box.classList.toggle("many", rows > 1);
    box.style.setProperty("--n", Math.ceil(tiles.length / rows));
    if (whole()) break;
  }
  box.classList.remove("measure");
};
const drawNotes = () => put("notes", ...view.notes.map(([what, action]) => {
  const item = el("li"), text = el("span");
  text.append(...action.split(/(--[a-z-]+)/).map((part, i) => i % 2 ? el("span", "option", part) : part));  // An option stays on one line.
  item.append(el("b", "", what), text);
  return item;
}));
const drawSummary = () => {
  const [, state] = view.h, tool = single() ? DATA.tools[chosen.tool - 1].name : "all tools";
  const text = state === "?" ? `Hours unknown, ${period.n} days` : `${short(view.h, state === "~" ? " h known" : " h")} in ${period.n} days`;  // The panels are out of sight below it.
  $("brand-live").textContent = $("summary-text").textContent = text;
  put("summary-dots", ...shownTools().filter(i => !quiet(i)).map(i => el("i", DATA.tools[i].colour)));
  $("summary").setAttribute("aria-label", `${text}, ${tool}. Period and tools`);
  fitSummary();
};
const fitSummary = () => {  // As wide as its words: a width in pixels can move, one from the content cannot.
  const button = $("summary");
  button.style.width = "max-content";
  const wide = Math.ceil(button.getBoundingClientRect().width);
  button.style.width = "";
  $("island").style.setProperty("--w", `${wide}px`);
};
const render = () => {
  period = DATA.periods[chosen.period];
  view = period.views[chosen.tool];
  day = null;
  hideTip();
  document.body.classList.toggle("partial", view.status === "partial");
  headline();
  drawDays();
  readout();
  dayTable();
  drawFacts();
  drawRuns();
  drawRepos();
  drawBars("roles", "kinds", `An agent that did two kinds of work ${meanwhile} counts in both, so these add up to more than the total.`);
  drawBars("models", "models", `An agent that used two models ${meanwhile} counts in both, so these add up to more than the total.`);
  const rows = id => Math.min(FIRST, view[id].list.length);
  $("two").classList.toggle("apart", Math.abs(rows("roles") - rows("models")) > 2);  // Side by side, one would be half empty.
  drawNotes();
  drawSummary();
  limits?.draw();
};

/* ---- controls ---- */

const segments = (id, options, value, change) => {
  const box = $(id);
  box.style.setProperty("--n", options.length);
  box.append(...options.map((text, i) => {
    const label = el("label"), input = el("input");
    input.type = "radio";
    input.name = id;
    input.checked = i === value;
    input.value = i;
    input.addEventListener("change", () => change(i));
    label.append(input, el("span", "", text));
    return label;
  }));
};
const pick = (key, i) => {
  chosen[key] = i;
  chosen.run = 0;
  chosen.rows = {};
  render();
};
segments("period", DATA.periods.map(p => `${p.n} days`), chosen.period, i => pick("period", i));
const choices = (label, values, change) => {
  const list = el("select");
  list.setAttribute("aria-label", label);
  list.append(...values.map(([text, value]) => { const option = el("option", "", text); option.value = value; return option; }));
  list.addEventListener("change", () => change(Number(list.value)));
  return list;
};
const tools = [["All tools", 0], ...DATA.tools.map((t, i) => [t.name, i + 1])];
const main = tools.filter(([, i]) => !slight.has(i - 1)), others = tools.filter(([, i]) => slight.has(i - 1));
if (tools.length < 3) $("tool").remove();
else if (main.length > 4) {
  $("tool").className = "select";
  $("tool").append(choices("Tool", tools, i => pick("tool", i)));
} else {
  const inputs = () => [...$("tool").querySelectorAll("input")];
  const box = $("other"), text = el("span"), list = others.length && choices("Other tools", [["Other tools", 0], ...others], i => {
    inputs().forEach((input, k) => { input.checked = !i && !k; });
    tell(i);
    pick("tool", i);
  });
  const tell = i => { text.textContent = i ? DATA.tools[i - 1].name : "Other tools"; box.classList.toggle("on", !!i); $("tool").classList.toggle("none", !!i); };
  segments("tool", main.map(([text]) => text), 0, k => { if (list) { list.value = 0; tell(0); } pick("tool", main[k][1]); });
  if (list) { tell(0); box.append(text, list); box.hidden = false; }
}
if (main.length === 4) $("bar").classList.add("four");
if (DATA.hidden) $("hide-label").hidden = true;
$("hide").addEventListener("change", render);

const plot = $("plot");
const pointDay = e => {
  const box = $("cols").getBoundingClientRect(), n = view.days.length;
  day = Math.max(0, Math.min(n - 1, Math.floor((e.clientX - box.left) / box.width * n)));
  readout();
};
const rest = () => { day = null; readout(); };
plot.addEventListener("pointermove", pointDay);
plot.addEventListener("pointerdown", pointDay);
plot.addEventListener("pointerleave", rest);
plot.addEventListener("blur", rest);
plot.addEventListener("keydown", e => {
  const n = view.days.length, next = arrow(e, day ?? (e.key === "ArrowLeft" || e.key === "ArrowDown" ? n : -1), n);
  if (next !== undefined) { day = next; readout(); }
});

$("prices").textContent = !DATA.prices.any ? "No price list was given, so there are no costs."
  : `Costs are what this usage would cost at ${DATA.prices.as_of ? `the public list prices of ${/^\d{4}-\d\d-\d\d$/.test(DATA.prices.as_of) ? date(DATA.prices.as_of, FULL) : DATA.prices.as_of}` : "a price list without a date"}. They are not your bill.`;
$("made").textContent = `Made on ${date(DATA.made, FULL)} on this computer, with no network access. Days and times are in ${DATA.zone}. ` +
  "The report holds no prompts, answers, code or file paths. " +
  (DATA.hidden ? "The names of repositories, tasks, roles and private providers were left out of the file. The names of models are in it."
    : "The switch hides the names of repositories, tasks and roles, and only on the screen: they stay in the file. To leave them out, make the report with --hide-names; the names of models stay.");

/* ---- the weekly limits ---- */

/* Under the headline: closed, one line; open, a bar for each limit. Python gives the words and the kind of each limit,
   so that its icon and its warning rest on one decision. */
const limits = DATA.limits && (() => {
  const SIGNS = { below: "M9 5v8M5.8 9.9L9 13l3.2-3.1", above: "M9 13V5M5.8 8.1L9 5l3.2 3.1", even: "M5.8 7.4h6.4M5.8 10.8h6.4", up: "M9 4.8v5M9 13v.1",
    old: "M9 5.2V9l2.6 1.7", reset: "M6.9 7.1a2.1 2.1 0 1 1 2.9 2c-.6.3-.8.6-.8 1.1M9 13v.1" };
  const add = (node, ...children) => { node.append(...children); return node; };
  const drawn = (attributes, ...shapes) => add(svg("svg", { "aria-hidden": true, ...attributes }), ...shapes.map(([tag, a]) => svg(tag, a)));
  const sign = kind => drawn({ class: `sign ${kind}`, viewBox: "0 0 18 18" }, ["circle", { cx: 9, cy: 9, r: 9 }], ["path", { d: SIGNS[kind] }]);
  const called = limit => limit.name + (limit.label == null ? "" : ` (${name("limits", limit.label)})`);
  const own = (tag, { colour, kind }) => { const node = el(tag, `lim ${kind}`); node.style.setProperty("--c", `var(--${colour})`); return node; };

  const ring = ({ used, gone, kind }) => {
    const r = 13.5, polar = (share, at) => [20 + at * Math.sin(share * 2 * Math.PI), 20 - at * Math.cos(share * 2 * Math.PI)].map(x => x.toFixed(2)).join(" ");
    const arc = (from, to, part) => ["path", { class: part, d: `M${polar(from, r)}A${r} ${r} 0 ${to - from > .5 ? 1 : 0} 1 ${polar(to, r)}` }];
    const cap = 2.5 / (2 * Math.PI * r), inset = kind === "old" ? 0 : cap, u = Math.min(used ?? 0, 100) / 100, g = gone / 100;  // The round ends are inside.
    const parts = [["circle", { class: "back", cx: 20, cy: 20, r }]];
    if (used != null && u < g) parts.push(arc(Math.max(u - cap, g - .999), g, "room"));
    if (u >= 1) parts.push(["circle", { class: "used", cx: 20, cy: 20, r }]);
    else if (u) parts.push(arc(inset, Math.max(inset + .001, u - inset), "used"));
    if (gone != null) parts.push(["path", { class: "now", d: `M${polar(g, r - 5)}L${polar(g, r + 5)}` }]);
    return drawn({ class: "ring", viewBox: "0 0 40 40" }, ...parts);
  };
  const item = limit => add(own("span", limit), ring(limit), el("span", "name", called(limit)),
    el("b", "", limit.used == null ? "–" : `${limit.used}%`), sign(limit.kind), el("span", `word${limit.due ? " brief" : ""}`, limit.word),
    ...(limit.due ? [el("span", "word due", limit.kind === "old" ? `${limit.word}, ${limit.due}` : limit.due)] : []));

  const bar = limit => {
    const node = el("div", "level"), part = (className, side, value) => { const i = el("i", className); i.style[side] = `${value}%`; return i; };
    node.setAttribute("role", "img");
    node.setAttribute("aria-label", [called(limit) + (limit.used == null ? ": use not known" : `: ${limit.used}% used`), limit.week].filter(Boolean).join(", "));
    if (limit.used != null && limit.used < limit.gone) node.append(part("room", "width", limit.gone));
    if (limit.used) node.append(part("used", "width", Math.min(limit.used, 100)));
    if (limit.gone != null) node.append(part("mark", "left", limit.gone));
    return node;
  };
  const block = limit => {
    const amount = el("p", limit.used == null ? "pct gap" : "pct", limit.used ?? "Unknown"), gone = el("p", limit.week?.endsWith("then") ? "gone then" : "gone");
    if (limit.used != null) amount.append(el("small", "", "%"), el("em", "", "used"));
    gone.style.setProperty("--l", limit.gone);
    if (limit.week) gone.append(el("span", "", limit.week));
    const facts = limit.facts.map(([label, text, weekday, rest]) =>  // A phone has no room for the weekday.
      add(el("div"), el("dt", "", label), add(el("dd", "", text), ...(rest ? [el("span", "weekday", weekday), rest] : []))));
    return add(own("div", limit),
      add(el("div", "head"), add(el("div"), add(el("p", "who"), el("i"), called(limit)), amount), add(el("p", "said"), sign(limit.kind), el("span", "", limit.state))),
      bar(limit), gone, add(el("dl", "when"), ...facts), ...limit.lines.map(text => el("p", "under", text)));
  };

  const host = el("div"), isle = el("div", "isle num"), pill = el("button", "pill"), body = el("div", "body"), inside = el("span", "inside");
  const items = el("span", "items"), dues = el("span", "dues"), shares = el("details"), asked = el("span"), grid = el("div", "shares");
  host.id = "limits";
  body.id = "limits-body";
  pill.type = "button";
  pill.setAttribute("aria-expanded", false);
  pill.setAttribute("aria-controls", body.id);
  add(inside, add(el("span", "title", "This week’s limits. "), el("span", "", "Used so far, for the whole account.")), items, dues);
  add(isle, add(el("h2"), add(pill, inside, drawn({ class: "chev", viewBox: "0 0 12 12" }, ["path", { d: "M1.5 4L6 8.5 10.5 4" }]))), body);
  add(shares, add(el("summary"), asked, drawn({ viewBox: "0 0 12 12" }, ["path", { d: "M4 1.5L8.5 6 4 10.5" }])), grid,
    el("p", "aside", "Shares of each tool’s use in these logs, by list price. The percentages above cover the whole account, with other machines and chat, so these are not parts of them."));
  $("top").append(host);

  const draw = () => {
    const [week, lines, by] = [DATA.limits.week, DATA.limits.lines, DATA.limits.shares].map(list => list.filter(l => !single() || l.tool === chosen.tool - 1));
    items.classList.toggle("many", week.length > 3);
    items.replaceChildren(...week.map(item));
    dues.replaceChildren(...week.filter(l => l.due).map(l => el("span", "", `${called(l)} ${l.kind === "up" ? "is " : ""}${l.due}`)));
    dues.hidden = !dues.firstChild;
    asked.textContent = `What used ${week.length > 1 ? "them" : "it"}, an estimate`;
    grid.style.setProperty("--n", Math.min(by.length, 3));
    grid.replaceChildren(...by.map(share => add(el("div"), el("h4", "", called(share) + share.since),
      ...share.by.map(([repo, part]) => add(el("p"), repo == null ? el("span", "", "Others") : named("span", "", name("repos", repo)), el("b", "", percent(part)))),
      ...share.notes.map(text => el("small", "", text)))));
    body.replaceChildren(...week.map(block), ...(by.length ? [shares] : []),
      el("p", "under", "Run-out times are estimates, to the nearest hour."), ...lines.map(l => el("p", "under", `${called(l)}, ${l.line}`)));
    host.replaceChildren(week.length ? isle : el("p", "isle nothing", "No reading of this tool’s limit."));
  };

  const still = matchMedia("(prefers-reduced-motion: reduce)");
  let motion = [];
  const toggle = (open, move) => {
    if (!isle.isConnected || isle.classList.contains("open") === open) return;
    const size = () => { const { width, height } = isle.getBoundingClientRect(); return { width: `${width}px`, height: `${height}px` }; }, from = size();
    motion.forEach(m => m.cancel());
    isle.classList.remove("moving");
    body.style.width = "";
    isle.classList.toggle("open", open);
    pill.setAttribute("aria-expanded", open);
    if (!move || still.matches) return;
    const to = size(), grow = isle.animate([from, to], { duration: open ? 420 : 320, easing: "cubic-bezier(.32, .72, 0, 1)" });
    motion = [grow, ...(open ? [body, inside] : [inside]).map(part => part.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 260, delay: 60, fill: "backwards" }))];
    isle.classList.add("moving");
    body.style.width = to.width;  // The words do not move while the card grows.
    grow.onfinish = () => { isle.classList.remove("moving"); body.style.width = ""; };
  };
  pill.onclick = () => toggle(!isle.classList.contains("open"), true);

  const tab = add(el("a"), drawn({ viewBox: "0 0 24 24" }, ["path", { d: "M5.6 17.6a8.6 8.6 0 1 1 12.8 0M12 12.6l3.4-3.6" }]), "Limits");
  tab.href = "#limits";
  tab.onclick = () => toggle(true, false);  // Opened first, so that the link scrolls to its final place.
  $("tabs").classList.add("five");
  $("tabs").firstElementChild.after(tab);
  const seen = () => {  // Whether the open card, and not what follows it, is what is read now.
    const { top, bottom } = isle.getBoundingClientRect();
    return isle.isConnected && isle.classList.contains("open") && (bottom > innerHeight * .42 || (top + bottom) / 2 > 88);
  };
  return { draw, seen };
})();

/* ---- the islands ---- */

const bar = $("bar"), summary = $("summary");
const openIsland = open => { bar.classList.toggle("open", open); summary.setAttribute("aria-expanded", open); };
summary.onclick = () => openIsland(!bar.classList.contains("open"));
addEventListener("pointerdown", e => { if (!e.target.closest("#island")) openIsland(false); });
bar.addEventListener("keydown", e => {
  if (e.key === "Escape" && bar.classList.contains("open")) { openIsland(false); summary.focus({ preventScroll: true }); }
});
bar.addEventListener("focusout", e => { if (e.relatedTarget && !bar.contains(e.relatedTarget)) openIsland(false); });

const tabs = [...document.querySelectorAll(".tabs a")], sections = tabs.map(a => document.querySelector(a.hash));
const locate = () => {
  bar.classList.toggle("on", scrollY > 8);
  bar.classList.toggle("far", scrollY > 220);
  $("tabs").classList.toggle("out", scrollY > 120);
  let current = 0;
  sections.forEach((section, i) => { if (section.getBoundingClientRect().top < innerHeight * .42) current = i; });
  if (scrollY > 8 && innerHeight + scrollY >= document.documentElement.scrollHeight - 4) current = sections.length - 1;
  if (tabs[current].hash === "#limits" && !limits.seen()) current = 0;
  $("tabs").style.setProperty("--i", current);
  tabs.forEach((a, i) => i === current ? a.setAttribute("aria-current", "true") : a.removeAttribute("aria-current"));
};
addEventListener("scroll", locate, { passive: true });
const fit = () => {
  fitFacts();
  fitSummary();
  if (view.largest.length && $("timeline").clientWidth !== drawnAt) drawTimeline(view.largest[chosen.run]);
  fitAxis();
};
addEventListener("resize", () => { locate(); fit(); });

render();
locate();
document.fonts.ready.then(fit);
setTimeout(() => plot.classList.remove("intro"), 1400);
}
