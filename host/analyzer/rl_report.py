#!/usr/bin/env python3
"""rl_report.py - static HTML "deadline autopsy" report for one trace.

Runs the analyzer and the autopsy (rl_analyze, rl_autopsy) on a traceprinter
text file and writes ONE self-contained HTML file: inline CSS and SVG, no
scripts, nothing loaded from the network, so it opens anywhere, offline.

Contents:
  1. Verdict: how many requests missed the deadline, judged on what.
  2. Where the late requests' lost time went: a treemap, area = lost time,
     nested cause -> culprit thread, with a table of the causes (own-CPU view,
     split view in [brackets]).
  3. Every late request: cause, share, rule, top culprit.
  4. Details for the worst requests (default 20, by response time): a timeline
     of the request from release to reply, coloured by what its current holder
     was doing (running, blocked, or READY behind whom), and the request's own
     treemap. With no late request, the slowest request is shown instead.

Every number comes from the autopsy's exact buckets. The timeline is drawn
from the same walk (Attribution.segments), so it cannot disagree with them.

Usage:  python rl_report.py <trace.txt> [-o report.html] [--cpus LIST] [--details N]
Exit:   as rl_analyze: 0 clean, 1 analyzer warnings, 2 fatal.
Stdlib only, Python 3.12.
"""
from __future__ import annotations

import argparse
import html
import os
import sys
from collections import Counter
from fractions import Fraction

import rl_analyze as rl
from rl_autopsy import CAUSES, CULPRIT_LABELS, OTHER, culprit_cause

# Colours: one per cause (shared by treemaps and timelines), plus timeline-only states.
COLOURS = {
    "priority inversion": "#c8414f",
    "higher-priority load": "#e09a2c",
    "overload": "#7a5ba8",
    "not migrated": "#2f8a8f",
    "wake-up switch": "#6f8faa",
    "other": "#9a9a9a",
    "running": "#4b9a5b",
    "blocked": "#56667a",
}
# Culprit labels compare the culprit with the HOLDER; the cause compares it with the CLIENT.
RELATION = {"higher": "above the holder's priority", "equal": "at the holder's priority",
            "lower": "below the holder's priority", "wake-up switch": "the thread that woke it"}
PHASE_TEXT = {"client": "release -> send", "recv": "send -> received",
              "work": "received -> reply", "reply": "reply -> client"}


def esc(s) -> str:
    return html.escape(str(s), quote=True)


# -- squarified treemap (Bruls, Huizing, van Wijk 2000) --

def squarify(values: list[float], x: float, y: float, w: float, h: float) -> list[tuple]:
    """Rectangles (x, y, w, h) for values sorted largest first, areas proportional.

    Rows are laid along the shorter side and grown while that keeps the worst
    aspect ratio from getting worse, which keeps the boxes close to square.
    """
    total = sum(values)
    if total <= 0 or w <= 0 or h <= 0:
        return [(x, y, 0.0, 0.0) for _ in values]
    areas = [v * w * h / total for v in values]

    def worst(row: list[float], side: float) -> float:
        s = sum(row)
        return max(max(side * side * r / (s * s), s * s / (side * side * r)) for r in row)

    rects, i = [], 0
    while i < len(areas):
        side = min(w, h)
        row = [areas[i]]
        i += 1
        while i < len(areas) and worst(row + [areas[i]], side) <= worst(row, side):
            row.append(areas[i])
            i += 1
        s = sum(row)
        if w >= h:                                   # a column along the left edge
            cw = s / h if h else 0.0
            yy = y
            for r in row:
                rh = r / cw if cw else 0.0
                rects.append((x, yy, cw, rh))
                yy += rh
            x, w = x + cw, w - cw
        else:                                        # a row along the top edge
            rh = s / w if w else 0.0
            xx = x
            for r in row:
                rw = r / rh if rh else 0.0
                rects.append((xx, y, rw, rh))
                xx += rw
            y, h = y + rh, h - rh
    return rects


def lost_items(res: rl.Result, r: rl.Row) -> Counter:
    """(cause, what) -> ticks for one request's lost time, own-CPU view.

    Culprit threads are named ('rl_demo/rl_hog0@20'); time not charged to a
    thread (idle core, switching, interrupt, blocked states) is listed under
    'other' by its bucket label. Adds up exactly to the cause's lost time.
    """
    a = r.autopsy
    client = r.thread(rl.REQ_START)
    cprio = client.prio if client else None
    items: Counter = Counter()
    for (pid, tid, prio, label), ticks in a.own.culprits.items():
        cause = culprit_cause(label, prio, cprio) if cprio is not None else OTHER
        items[(cause, f"{res.timeline.name((pid, tid))}@{prio}")] += ticks
    for label, ticks in a.own.buckets.items():
        if label != "running" and label not in CULPRIT_LABELS and ticks:
            items[(OTHER, label)] += ticks
    return items


def fit(text: str, width_px: float, char_px: float = 6.8) -> str:
    """text cut to fit width_px at about char_px per character (12 px font); '' if under 4."""
    n = int(width_px / char_px)
    if n < 4:
        return ""
    return text if len(text) <= n else text[:n - 1] + "…"


def treemap_svg(res: rl.Result, items: Counter, width: int = 900, height: int = 320) -> str:
    """Two levels: a box per cause, split into a box per culprit. Area = lost time."""
    if not items or sum(items.values()) <= 0:
        return '<p class="muted">No lost time.</p>'
    by_cause: Counter = Counter()
    for (cause, _), t in items.items():
        by_cause[cause] += t
    causes = [c for c, t in sorted(by_cause.items(), key=lambda kv: -kv[1]) if t > 0]
    total = sum(by_cause.values())
    out = [f'<svg class="treemap" viewBox="0 0 {width} {height}" role="img" '
           f'aria-label="Treemap of lost time by cause and culprit">']
    for cause, (cx, cy, cw, ch) in zip(causes, squarify([float(by_cause[c]) for c in causes],
                                                        0, 0, width, height)):
        kids = sorted(((what, t) for (c, what), t in items.items() if c == cause and t > 0),
                      key=lambda kv: -kv[1])
        pad = 2
        rects = squarify([float(t) for _, t in kids], cx + pad, cy + pad, cw - 2 * pad, ch - 2 * pad)
        for (what, t), (x, y, w, h) in zip(kids, rects):
            tip = (f"{cause}: {what}, {rl.fmt_us(t, res.cps)} us "
                   f"({100 * t / total:.1f}% of lost time)")
            out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w - 1, 0):.1f}" '
                       f'height="{max(h - 1, 0):.1f}" fill="{COLOURS[cause]}" class="tm">'
                       f'<title>{esc(tip)}</title></rect>')
            name = fit(what, w - 8)
            if name and h > 30:
                out.append(f'<text x="{x + 5:.1f}" y="{y + 15:.1f}" class="tml">{esc(name)}</text>'
                           f'<text x="{x + 5:.1f}" y="{y + 28:.1f}" class="tml dim">'
                           f'{esc(fit(rl.fmt_us(t, res.cps) + " us", w - 8))}</text>')
        # The cause's caption goes in the bottom-right corner of its largest culprit box,
        # only if that box can hold it below its own two lines (else it would cover a label).
        full = f"{cause} {100 * by_cause[cause] / total:.0f}%"
        bx, by, bw, bh = rects[0]
        if fit(full, bw - 12, 7.6) == full and bh > 52:
            out.append(f'<text x="{bx + bw - 7:.1f}" y="{by + bh - 8:.1f}" class="tmc" '
                       f'text-anchor="end">{esc(full)}</text>')
    out.append("</svg>")
    return "".join(out)


def _nice_step(span_us: float, target: int = 6) -> float:
    raw = span_us / target if span_us > 0 else 1.0
    mag = 10 ** len(str(int(raw))) / 10 if raw >= 1 else 0.1
    for m in (1, 2, 5, 10):
        if m * mag >= raw:
            return m * mag
    return 10 * mag


def timeline_svg(res: rl.Result, r: rl.Row, width: int = 900) -> str:
    """The request from release (or send) to reply, coloured by what its holder did."""
    a = r.autopsy
    segs = a.segments
    if not segs:
        return ""
    client = r.thread(rl.REQ_START)
    cprio = client.prio if client else None
    t0, t_end = segs[0].t0, segs[-1].t1
    us = lambda ticks: ticks * 1e6 / res.cps                     # noqa: E731
    deadline = r.deadline_us
    span = max(us(t_end - t0), deadline or 0) or 1.0
    left, right, bar_y, bar_h = 14, 28, 22, 34       # room for the first and last tick label
    plot_w = width - left - right
    px = lambda t_us: left + plot_w * t_us / span                # noqa: E731
    height = bar_y + bar_h + 34
    out = [f'<svg class="timeline" viewBox="0 0 {width} {height}" role="img" '
           f'aria-label="Timeline of request {esc(r.label)}">']
    for s in segs:
        if s.label == "running":
            colour, what = COLOURS["running"], "running"
        elif s.label.startswith("blocked:") or s.label in ("unknown", "unknown holder"):
            colour, what = COLOURS["blocked"], s.label
        elif s.culprit is not None and s.label in CULPRIT_LABELS and cprio is not None \
                and s.culprit[2] is not None:
            cause = culprit_cause(s.label, s.culprit[2], cprio)
            colour = COLOURS[cause]
            what = (f"READY behind {res.timeline.name(s.culprit[:2])}@{s.culprit[2]} "
                    f"({RELATION.get(s.label, s.label)}; counts as {cause})")
        else:
            colour, what = COLOURS[OTHER], f"READY ({s.label})"
        holder = res.timeline.name(s.holder) if s.holder else "?"
        tip = (f"{s.phase} ({PHASE_TEXT.get(s.phase, '')}), holder {holder}: {what}, "
               f"{rl.fmt_us(s.t1 - s.t0, res.cps)} us, at +{us(s.t0 - t0):.1f} us")
        x0, x1 = px(us(s.t0 - t0)), px(us(s.t1 - t0))
        out.append(f'<rect x="{x0:.2f}" y="{bar_y}" width="{max(x1 - x0, 0.6):.2f}" '
                   f'height="{bar_h}" fill="{colour}"><title>{esc(tip)}</title></rect>')
    # phase boundaries
    for s, nxt in zip(segs, segs[1:]):
        if nxt.phase != s.phase:
            x = px(us(nxt.t0 - t0))
            out.append(f'<line x1="{x:.2f}" x2="{x:.2f}" y1="{bar_y - 6}" y2="{bar_y + bar_h + 4}" '
                       f'class="phase"/>')
    if deadline:
        x = px(deadline)
        out.append(f'<line x1="{x:.2f}" x2="{x:.2f}" y1="4" y2="{bar_y + bar_h + 6}" class="ddl"/>'
                   f'<text x="{x - 4:.2f}" y="13" text-anchor="end" class="ax">deadline '
                   f'{deadline} us</text>')
    step = _nice_step(span)
    k = 0
    while k * step <= span + 1e-9:
        x = px(k * step)
        out.append(f'<line x1="{x:.2f}" x2="{x:.2f}" y1="{bar_y + bar_h}" y2="{bar_y + bar_h + 5}" '
                   f'class="tick"/><text x="{x:.2f}" y="{bar_y + bar_h + 18}" text-anchor="middle" '
                   f'class="ax">{k * step:g}</text>')
        k += 1
    out.append(f'<text x="{width - right}" y="{height - 2}" text-anchor="end" class="ax">'
               f'us since {"release" if r.release is not None else "send"}</text></svg>')
    return "".join(out)


def phases_table(res: rl.Result, r: rl.Row) -> str:
    rows = []
    for name, p0, p1, holder in rl.phases_of(r):
        ready = r.autopsy.ready.get(name, 0)
        rows.append(f"<tr><td>{esc(name)}</td><td>{esc(PHASE_TEXT.get(name, ''))}</td>"
                    f"<td>{esc(res.timeline.name(holder) if holder else '?')}</td>"
                    f"<td class=num>{rl.fmt_us(p1 - p0, res.cps)}</td>"
                    f"<td class=num>{rl.fmt_us(ready, res.cps)}</td></tr>")
    return ("<table class=phases><tr><th>phase</th><th>from -> to</th><th>holder</th>"
            "<th class=num>us</th><th class=num>READY us</th></tr>" + "".join(rows) + "</table>")


def legend() -> str:
    keys = list(CAUSES) + ["running", "blocked"]
    return '<div class="legend">' + "".join(
        f'<span><i style="background:{COLOURS[k]}"></i>{esc(k)}</span>' for k in keys) + "</div>"


def interval(r: rl.Row) -> int:
    return r.resp if r.release is not None else r.total


def _top(res: rl.Result, r: rl.Row) -> str:
    top = r.autopsy.own.culprits.most_common(1)
    if not top:
        return "-"
    (pid, tid, prio, _), t = top[0]       # the label is relative to the holder: left out here,
    return f"{res.timeline.name((pid, tid))}@{prio}: {rl.fmt_us(t, res.cps)} us"  # it misled


def detail(res: rl.Result, r: rl.Row) -> str:
    a = r.autopsy
    basis = "resp (release -> reply)" if r.release is not None else "send (no release in the trace)"
    verdict = ("LATE" if r.late else "on time") if r.late is not None else "no deadline"
    return (f'<section class="req" id="req-{esc(r.label)}"><h3>Request {esc(r.label)} '
            f'<span class="tag {"late" if r.late else "ok"}">{verdict}</span></h3>'
            f"<p>{esc(basis)}: <b>{rl.fmt_us(interval(r), res.cps)} us</b>"
            + (f", deadline {r.deadline_us} us" if r.deadline_us else "")
            + f". Lost (not running): {rl.fmt_us(a.cause.lost, res.cps)} us. "
            f"Cause: <b>{esc(rl._cause(a.cause))}</b>. "
            f'<span class="muted">Split view: {esc(rl._cause(a.cause_split))}.</span></p>'
            + timeline_svg(res, r) + phases_table(res, r)
            + "<h4>Where its lost time went</h4>" + treemap_svg(res, lost_items(res, r), height=220)
            + "</section>")


CSS = """
:root { --bg:#ffffff; --fg:#1d232a; --muted:#5d6670; --line:#d9dee3; --card:#f5f7f9;
        --late:#c8414f; --ok:#4b9a5b; color-scheme: light dark; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14181c; --fg:#e4e8ec; --muted:#9aa4ae; --line:#2d353d; --card:#1c2228; }
}
body { background:var(--bg); color:var(--fg); margin:0;
       font:15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width:960px; margin:0 auto; padding:24px 16px 64px; }
h1 { font-size:1.6rem; margin:0 0 4px; } h2 { margin-top:2.2rem; font-size:1.2rem; }
h3 { margin:0 0 6px; } h4 { margin:14px 0 6px; font-size:.95rem; color:var(--muted); }
.muted, .dim { color:var(--muted); } .big { font-size:1.15rem; }
table { border-collapse:collapse; width:100%; font-size:.9rem; margin:8px 0; }
th, td { text-align:left; padding:4px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-weight:600; } .num { text-align:right; font-variant-numeric:tabular-nums; }
.scroll { max-height:420px; overflow:auto; border:1px solid var(--line); border-radius:6px; }
.scroll table { margin:0; } .scroll th { position:sticky; top:0; background:var(--bg); }
svg { width:100%; height:auto; display:block; margin:6px 0; }
.treemap .tml { font-size:12px; fill:#fff; } .treemap .tml.dim { fill:rgba(255,255,255,.8); }
.treemap .tmc { font-size:13px; font-weight:600; fill:#fff; }
.timeline .ax { font-size:11px; fill:var(--muted); }
.timeline .tick { stroke:var(--muted); } .timeline .phase { stroke:var(--fg); stroke-width:1.5; }
.timeline .ddl { stroke:var(--late); stroke-width:2; stroke-dasharray:5 3; }
.legend { display:flex; flex-wrap:wrap; gap:6px 14px; font-size:.85rem; margin:8px 0; }
.legend i { display:inline-block; width:12px; height:12px; border-radius:2px; margin-right:5px;
            vertical-align:-1px; }
.req { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:14px 16px;
       margin:16px 0; }
.tag { font-size:.75rem; padding:1px 7px; border-radius:9px; color:#fff; vertical-align:2px; }
.tag.late { background:var(--late); } .tag.ok { background:var(--ok); }
a { color:inherit; } code { font-size:.9em; }
"""


def build_html(res: rl.Result, n_details: int = 20) -> str:
    s, a = rl.summarize(res), rl.autopsy_summary(res)
    done = [r for r in res.rows if r.autopsy is not None]
    late = [r for r in done if r.late]
    name = os.path.splitext(os.path.basename(res.source))[0]
    parts = [f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
             f'<meta name=viewport content="width=device-width, initial-scale=1">'
             f"<title>Deadline autopsy: {esc(name)}</title><style>{CSS}</style></head><body><main>"
             f"<h1>Deadline autopsy: {esc(name)}</h1>"
             f'<p class="muted">{esc(res.source)} · {res.n_events} kernel events · '
             f"CPUs {esc(rl.fmt_cpus(res.cpus))} ({esc(res.cpus_source)}) · "
             f"{s['warnings']} analyzer warnings</p>"]
    if s["judged"]:
        parts.append(f'<p class="big"><b>{s["late"]} of {s["judged"]}</b> requests missed their '
                     f"deadline (judged from each request's release, as a periodic deadline counts)."
                     + (f" Replies: {s['replies_correct']} correct, {s['replies_wrong']} wrong."
                        if s["replies_correct"] or s["replies_wrong"] else "") + "</p>")
    else:
        parts.append('<p class="big">No request carried a deadline.</p>')

    if late:
        items: Counter = Counter()
        for r in late:
            items.update(lost_items(res, r))
        own, split = a["lost"]["own"], a["lost"]["split"]
        total = sum(own.values(), Fraction(0))
        counts = ", ".join(f"{k} {n}" for k, n in a["causes"].most_common())
        rules = "; ".join(f"{n} of them {k}" for k, n in a["rules"].items())
        parts.append(
            "<h2>Where the late requests' time went</h2>"
            f"<p>Cause per late request: <b>{esc(counts)}</b>"
            + (f" ({esc(rules)})" if rules else "") + ". "
            f"Lost time in total: {float(total) / res.cps * 1e3:.1f} ms. Each box is lost time "
            "(response time minus the time the request's threads were running), grouped by "
            "cause and by the thread that ran instead.</p>"
            + legend() + treemap_svg(res, items)
            + "<table><tr><th>cause</th><th class=num>lost us</th><th class=num>share</th>"
              "<th class=num>[split view]</th></tr>"
            + "".join(f"<tr><td>{esc(c)}</td><td class=num>{rl.fmt_us(own[c], res.cps)}</td>"
                      f"<td class=num>{rl._pct(own[c], total)}</td>"
                      f"<td class=num>[{rl._pct(split[c], total)}]</td></tr>"
                      for c in CAUSES if own[c] or split[c])
            + "</table>")
        shown = sorted(late, key=interval, reverse=True)[:n_details]
        linked = {id(r) for r in shown}
        rows = "".join(
            (f'<tr><td><a href="#req-{esc(r.label)}">{esc(r.label)}</a></td>' if id(r) in linked
             else f"<tr><td>{esc(r.label)}</td>")
            + f"<td class=num>{rl.fmt_us(interval(r), res.cps)}</td>"
            f"<td class=num>{rl.fmt_us(r.autopsy.cause.lost, res.cps)}</td>"
            f"<td>{esc(rl._cause(r.autopsy.cause))}</td><td>{esc(_top(res, r))}</td></tr>"
            for r in late)
        parts.append(f"<h2>Late requests ({len(late)})</h2>"
                     '<div class="scroll"><table><tr><th>request</th><th class=num>response us</th>'
                     "<th class=num>lost us</th><th>cause</th><th>top culprit</th></tr>"
                     + rows + "</table></div>")
        parts.append(f"<h2>Details: the {len(shown)} slowest late requests</h2>"
                     "<p class=muted>Linked from the table above. "
                     "Hover a bar or box for its numbers.</p>" + legend())
    else:
        shown = sorted(done, key=interval, reverse=True)[:1]
        parts.append("<h2>No late requests</h2><p>Every request met its deadline. "
                     "The slowest one is shown, so its waiting is still visible.</p>" + legend())
    parts += [detail(res, r) for r in shown]
    parts.append(
        '<h2>How to read this</h2><p class="muted">The <b>holder</b> is the thread the request '
        "is waiting on: the client until it sends, the server thread until it receives, the "
        "replier (after a handoff, the worker) until it replies, then the client. While the "
        "holder is READY but not running, that time is charged to the thread running on the "
        "CPU where the kernel made the holder ready (<b>own-CPU view</b>; QNX 8 does not move a "
        "woken thread to another core by preempting it there). The split view, which divides "
        "the time across all allowed cores, is given in brackets. "
        "<b>Priority inversion</b>: a thread at or below the client's priority beat the holder, "
        "so the client's priority was not passed on. <b>Higher-priority load</b>: the thread "
        "outranked the client itself. <b>Overload</b>: equal priority. "
        "<b>Rule 1</b>: the request was handed off to a thread below the client's priority "
        "(priority inheritance lost at handoff).</p>"
        "<p class=muted>Generated by ResilienceLab rl_report.py.</p></main></body></html>")
    return "".join(parts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Static HTML deadline-autopsy report for one trace.")
    ap.add_argument("trace", help="traceprinter text output (from a tracelogger -w capture)")
    ap.add_argument("-o", "--out", metavar="PATH",
                    help="output file (default: <trace stem>.report.html next to the trace)")
    ap.add_argument("--cpus", metavar="LIST", help="as rl_analyze --cpus")
    ap.add_argument("--details", type=int, default=20, metavar="N",
                    help="detail sections for the N slowest late requests (default 20)")
    args = ap.parse_args(argv)
    out = args.out or os.path.splitext(args.trace)[0] + ".report.html"
    try:
        with open(args.trace, encoding="utf-8", errors="replace") as f:
            res = rl.analyze(f, args.trace)
        rl.run_autopsy(res, *rl.resolve_cpus(args.cpus, args.trace, res.header))
        page = build_html(res, args.details)
        with open(out, "w", encoding="utf-8") as f:
            f.write(page)
    except (OSError, rl.TraceError) as e:
        print(f"rl_report: error: {e}", file=sys.stderr)
        return 2
    print(f"wrote {out} ({len(page) // 1024} KB)")
    for w in res.warnings:
        print(f"warning: {w}", file=sys.stderr)
    return rl.exit_code(res)


if __name__ == "__main__":
    sys.exit(main())
