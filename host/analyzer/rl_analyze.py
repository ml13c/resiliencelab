#!/usr/bin/env python3
"""rl_analyze.py - ResilienceLab analyzer v0.

Reads traceprinter text output from a tracelogger capture (wide mode, -w) and
rebuilds one row per request from its four user markers (ipc_probe, rl_demo):

    code  meaning                 d1 (0 = not reported)
    100   client request start    deadline in us
    101   server received         receiving thread's own priority
    102   server about to reply   replying thread's own priority
    103   client got reply        1 = reply correct, 2 = wrong
    d0 = request id; rl_demo uses client index << 24 | sequence number.

USREVENT lines carry a CPU number but no pid/tid, so each marker is attributed
to whichever thread the kernel last dispatched on that CPU (see running[cpu]
in analyze()). A request is keyed by (client thread, request id).

Two latencies per request:
  send = marker 100 -> 103: from when the client actually sent.
  resp = release -> 103: from when the request was due. The release is the
         moment the client's sleep ended (THNANOSLEEP -> READY in the kernel
         trace). The late/on-time verdict uses resp, as real-time deadlines
         count from the release. resp - send = wait, the time the client was
         ready but not yet sending (e.g. behind equal-priority load).
         Requests with no sleep before them (the first one) are judged on send.

After the table: the autopsy (rl_autopsy.py). For each late request, where its
time went and the cause, from the own-CPU view, with the split view in [brackets].

Usage:  python rl_analyze.py <traceprinter.txt> [--json PATH | --json -] [--cpus LIST] [--autopsy]
Exit:   0 = clean, 1 = warnings (printed to stderr), 2 = fatal (bad input).
        A request the capture ended before it finished gets status "cut off" and
        a note on stderr; that alone is not a warning.
Stdlib only, Python 3.12.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable, Iterator, NamedTuple

from rl_autopsy import CAUSES, Attribution, Cause, Timeline, View, attribute, classify

# Marker codes, mirroring the enum in target/ipc_probe/ipc_probe.cpp.
REQ_START, SRV_GOT, SRV_REPLY, REQ_END = 100, 101, 102, 103
MARKER_CODES = (REQ_START, SRV_GOT, SRV_REPLY, REQ_END)

HEADER_END = "-- KERNEL EVENTS --"
# "  TRACE_CYCLES_PER_SEC:: 54000000"
HEADER_RE = re.compile(r"^\s*(\w+)::\s*(.*?)\s*$")
# Every event starts with a line like
#   t:0x3888459f2d CPU:00 USREVENT        :EVENT:100         , d0:0x00000001 d1:0x00000000
# Indented continuation lines (info->pid:..., sched_priority:...) and blank
# lines don't match, so v0 skips them.
EVENT_RE = re.compile(r"^t:0x([0-9a-fA-F]+) CPU:(\d+) (\S+)\s*:(\S+)\s*(.*)$")
# THREAD events: "pid:13058101 tid:1 priority:30 policy:2". Priority is only
# present in wide mode, and THCREATE has none at all.
THREAD_RE = re.compile(r"pid:(\d+) tid:(\d+)(?: priority:(\d+))?")
USR_CODE_RE = re.compile(r"^EVENT:(\d+)$")
USR_DATA_RE = re.compile(r"d0:0x([0-9a-fA-F]+) d1:0x([0-9a-fA-F]+)")
# "CONTROL :TIME  msb:0x00000038 lsb(offset):0x869c9345"
TIME_RE = re.compile(r"msb:0x([0-9a-fA-F]+) lsb\(offset\):0x([0-9a-fA-F]+)")

LSB_MASK = 0xFFFF_FFFF
WRAP = 1 << 32
HALF_WRAP = 1 << 31   # 2^31 ticks = 39.8 s at 54 MHz


class TraceError(Exception):
    """Input we cannot analyze at all (exit code 2)."""


class Event(NamedTuple):
    t: int        # raw clock ticks (traceprinter already prints the full 64-bit value)
    cpu: int
    cls: str      # THREAD, USREVENT, KER_CALL, ...
    name: str     # THRUNNING, EVENT:101, MSG_SENDV/11, ...
    rest: str
    lineno: int
    more: tuple[str, ...] = ()   # its indented continuation lines, stripped ("pid:1", "name:...")


class Thread(NamedTuple):
    pid: int
    tid: int
    prio: int | None   # priority at the moment it was dispatched

    def label(self) -> str:
        return f"{self.pid}/{self.tid}@{'?' if self.prio is None else self.prio}"


class Marker(NamedTuple):
    code: int
    rid: int                # request id (d0)
    d1: int                 # meaning depends on the code; see the module docstring
    t: int
    cpu: int
    thread: Thread | None   # emitter from running[cpu]; None = unknown
    lineno: int
    woke: int | None = None  # when the emitter's last sleep ended, if after its previous marker


def req_label(rid: int) -> str:
    """'index:seq', the request id as rl_demo builds it (ipc_probe ids show as 0:n)."""
    return f"{rid >> 24}:{rid & 0xFFFFFF}"


ThreadKey = tuple[int, int]   # (pid, tid)


@dataclass
class Row:
    """One request: the first marker seen for each code."""
    rid: int
    m: dict[int, Marker]
    client: ThreadKey | None = None
    # ok | cut off (capture ended first) | incomplete (markers lost)
    # | wrong reply (functional failure) | check (other warning)
    status: str = "ok"
    late: bool | None = None       # None: no deadline, or not finished
    judged_from: str | None = None  # "release", or "send" when no release was found
    autopsy: Attribution | None = None   # where the time went (completed requests)

    @property
    def label(self) -> str:
        return req_label(self.rid)

    def ticks(self, a: int, b: int) -> int | None:
        if a in self.m and b in self.m:
            return self.m[b].t - self.m[a].t
        return None

    @property
    def recv(self) -> int | None:   # client start -> server has the message
        return self.ticks(REQ_START, SRV_GOT)

    @property
    def work(self) -> int | None:   # server handler time
        return self.ticks(SRV_GOT, SRV_REPLY)

    @property
    def reply(self) -> int | None:  # server replies -> client running again
        return self.ticks(SRV_REPLY, REQ_END)

    @property
    def total(self) -> int | None:  # "send" latency: client sent -> got reply
        return self.ticks(REQ_START, REQ_END)

    @property
    def release(self) -> int | None:  # client's sleep ended (kernel), before marker 100
        return self.m[REQ_START].woke if REQ_START in self.m else None

    @property
    def wait(self) -> int | None:   # release -> sent: ready but not yet sending
        r = self.release
        return None if r is None else self.m[REQ_START].t - r

    @property
    def resp(self) -> int | None:   # release -> got reply: what the deadline is about
        r = self.release
        return None if r is None or REQ_END not in self.m else self.m[REQ_END].t - r

    @property
    def deadline_us(self) -> int | None:
        return (self.m[REQ_START].d1 or None) if REQ_START in self.m else None

    def thread(self, code: int) -> Thread | None:
        return self.m[code].thread if code in self.m else None


@dataclass
class Result:
    source: str
    header: dict[str, str]
    cps: int                      # TRACE_CYCLES_PER_SEC
    n_events: int = 0
    n_markers: int = 0
    n_wraps: int = 0              # 32-bit wraps inferred between CONTROL TIME events
    t_end: int | None = None      # timestamp of the last event: where the capture ends
    rows: list[Row] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)   # make the exit code 1
    notes: list[str] = field(default_factory=list)      # information only
    timeline: Timeline = field(default_factory=Timeline)
    cpus: list[int] | None = None   # CPUs the request's threads may use (set by run_autopsy)
    cpus_source: str = ""


@dataclass
class _Group:
    """Markers of one request, before the checks turn them into a Row."""
    rid: int
    client: ThreadKey | None
    got: dict[int, list[Marker]] = field(default_factory=dict)
    flagged: bool = False          # a grouping warning was raised for it

    def add(self, mk: Marker) -> None:
        self.got.setdefault(mk.code, []).append(mk)

    def first_t(self) -> int:
        return min(mk.t for lst in self.got.values() for mk in lst)


@dataclass
class _Ctx:
    """Whole-trace facts the per-request checks need."""
    res: Result
    by_thread: dict[ThreadKey, list[Marker]] = field(default_factory=dict)  # markers per emitter, time order
    died: dict[ThreadKey, tuple[int, int]] = field(default_factory=dict)    # (t, lineno) of THDEAD/THDESTROY

    def warn(self, g: _Group, msg: str) -> None:
        self.res.warnings.append(f"req {req_label(g.rid)}: {msg}")
        g.flagged = True


def parse_header(numbered: Iterator[tuple[int, str]]) -> dict[str, str]:
    """Consume (lineno, line) pairs up to and including ' -- KERNEL EVENTS -- '."""
    header: dict[str, str] = {}
    for _, line in numbered:
        if HEADER_END in line:
            return header
        m = HEADER_RE.match(line)
        if m:
            header[m[1]] = m[2]
    raise TraceError(f"no '{HEADER_END}' line: is this traceprinter output?")


def iter_events(numbered: Iterable[tuple[int, str]]) -> Iterator[Event]:
    """Event lines, each with its continuation lines attached as .more.

    An event is yielded when the next event line (or the end) shows that its
    continuation lines are complete. The order and line numbers are unchanged.
    """
    pending: Event | None = None
    more: list[str] = []
    for lineno, line in numbered:
        m = EVENT_RE.match(line)
        if m:
            if pending is not None:
                yield pending._replace(more=tuple(more))
            pending, more = Event(int(m[1], 16), int(m[2]), m[3], m[4], m[5], lineno), []
        elif pending is not None and line.strip():
            more.append(line.strip())
    if pending is not None:
        yield pending._replace(more=tuple(more))


class Clock:
    """Rebuilds full 64-bit tick counts from traceprinter timestamps.

    Each trace event stores only the low 32 bits of the 54 MHz counter, which
    wraps every 79.5 s. The kernel also logs CONTROL TIME events (one at the
    start of every trace buffer: every <= 28 ms in the kill-check trace) that
    carry the high 32 bits ("msb"). The Pi's traceprinter combines them and
    prints all 64 bits; the host traceprinter.exe prints only the low 32.

    Rules, applied to every event in file order:
    1. t already above 32 bits -> it is a full value; use it as-is.
    2. CONTROL TIME -> authoritative: full = msb << 32 | lsb. If that differs
       from what rule 3 predicted, warn (and trust the kernel).
    3. Otherwise (32-bit t) -> wrap detection: pick the value with these low
       32 bits that lies nearest the previous full timestamp. Moving forward
       across 0xFFFFFFFF -> 0 increments the msb. This covers events between
       a wrap and the next TIME event. It only fails if consecutive events in
       the file are more than 2^31 ticks (39.8 s) apart.
    The reference is global, not per CPU: all cores read the same counter and
    traceprinter merges the CPUs into one time-ordered stream.
    """

    def __init__(self, warn):
        self.ref: int | None = None   # previous full timestamp
        self.warn = warn
        self.n_wraps = 0              # wraps found by rule 3 (not told by a TIME event)
        self._max_msb = 0
        self._warned_no_msb = False

    def _nearest(self, lsb: int) -> int:
        cand = (self.ref & ~LSB_MASK) | lsb
        if cand - self.ref > HALF_WRAP:      # just before a wrap the ref already passed
            cand -= WRAP
        elif self.ref - cand > HALF_WRAP:    # the low 32 bits wrapped: msb + 1
            cand += WRAP
        return cand

    def full(self, ev: Event) -> int:
        inferred = False
        if ev.t > LSB_MASK:                  # rule 1
            full = ev.t
        elif self.ref is None:               # very first event, msb not known yet
            full = ev.t
        else:                                # rule 3
            full = self._nearest(ev.t)
            inferred = True

        time_m = TIME_RE.search(ev.rest) if (ev.cls, ev.name) == ("CONTROL", "TIME") else None
        if time_m:                           # rule 2
            kernel = (int(time_m[1], 16) << 32) | int(time_m[2], 16)
            if self.ref is not None and kernel != full:
                self.warn(f"line {ev.lineno}: CONTROL TIME says 0x{kernel:x}, timestamps "
                          f"rebuilt so far say 0x{full:x}; using the kernel's value")
            full, inferred = kernel, False
        elif self.ref is None and ev.t <= LSB_MASK and not self._warned_no_msb:
            self._warned_no_msb = True
            self.warn(f"line {ev.lineno}: 32-bit timestamp before any CONTROL TIME; msb assumed 0")

        msb = full >> 32
        if inferred and msb > self._max_msb:
            self.n_wraps += msb - self._max_msb
        self._max_msb = max(self._max_msb, msb)
        self.ref = full
        return full


def analyze(lines: Iterable[str], source: str = "<input>") -> Result:
    # One shared numbered iterator: the header parser stops partway through the
    # file and the event loop continues from there, so line numbers stay true.
    numbered = enumerate(lines, 1)
    header = parse_header(numbered)
    try:
        cps = int(header["TRACE_CYCLES_PER_SEC"])
    except (KeyError, ValueError):
        raise TraceError("header has no usable TRACE_CYCLES_PER_SEC") from None
    if cps <= 0:
        raise TraceError(f"TRACE_CYCLES_PER_SEC is {cps}")
    res = Result(source, header, cps)
    warn = res.warnings.append
    ctx = _Ctx(res)

    # The Timeline tracks running[cpu]: the thread the kernel last dispatched on
    # that CPU (or None). A CPU runs one thread at a time, and TraceEvent() is a
    # kernel call made by the running thread, so running[cpu] at a USREVENT
    # names its emitter. It also keeps the whole history for the autopsy.
    tl = res.timeline
    last_t: dict[int, int] = {}
    markers: list[Marker] = []
    unknown_codes: Counter[int] = Counter()
    no_prio = 0
    # Release tracking: a thread's last THREAD state, when its last sleep ended,
    # and the time of its last marker (so a wake counts only for the next request).
    state: dict[ThreadKey, str] = {}
    woke: dict[ThreadKey, int] = {}
    last_mark: dict[ThreadKey, int] = {}

    clock = Clock(warn)
    for ev in iter_events(numbered):
        ev = ev._replace(t=clock.full(ev))   # from here on, t is a full 64-bit tick count
        res.n_events += 1
        res.t_end = ev.t if res.t_end is None else max(res.t_end, ev.t)
        # running[cpu] is only right if each CPU's events arrive in time order.
        if ev.t < last_t.get(ev.cpu, ev.t):
            warn(f"line {ev.lineno}: CPU {ev.cpu} timestamp went backwards")
        last_t[ev.cpu] = ev.t

        if ev.cls == "THREAD":
            m = THREAD_RE.search(ev.rest)
            if not m:
                continue
            th = Thread(int(m[1]), int(m[2]), int(m[3]) if m[3] else None)
            key = (th.pid, th.tid)
            # A sleep ends when the kernel makes the thread READY (timer fired),
            # or RUNNING directly. This can be logged on any CPU.
            if state.get(key) == "THNANOSLEEP" and ev.name in ("THREADY", "THRUNNING"):
                woke[key] = ev.t
            state[key] = ev.name
            if ev.name == "THRUNNING" and th.prio is None:
                no_prio += 1
            # THRUNNING: the kernel dispatched th onto this CPU. Any other state
            # logged on this CPU for the thread running there means it left the
            # CPU. Other threads' states don't change running[cpu] (see Timeline).
            tl.record_thread(ev.t, ev.cpu, ev.name, th.pid, th.tid, th.prio)
            if ev.name in ("THDEAD", "THDESTROY"):   # used to tell "killed" from "cut off"
                ctx.died.setdefault((th.pid, th.tid), (ev.t, ev.lineno))

        elif ev.cls == "PROCESS" and ev.name in ("PROCCREATE_NAME", "PROCTHREAD_NAME"):
            fields = dict(ln.split(":", 1) for ln in ev.more if ":" in ln)
            tl.record_name(ev.name, {k.strip(): v.strip() for k, v in fields.items()})

        elif ev.cls == "USREVENT":
            lineno = ev.lineno
            cm, dm = USR_CODE_RE.match(ev.name), USR_DATA_RE.search(ev.rest)
            if not (cm and dm):
                warn(f"line {lineno}: unparseable USREVENT: {ev.name} {ev.rest}")
                continue
            code = int(cm[1])
            if code not in MARKER_CODES:
                unknown_codes[code] += 1   # other apps may emit their own codes
                continue
            now = tl.running(ev.cpu)
            emitter = Thread(*now) if now is not None else None
            wake = None
            if emitter is not None:
                key = (emitter.pid, emitter.tid)
                w = woke.get(key)
                if w is not None and w > last_mark.get(key, -1):
                    wake = w
                last_mark[key] = ev.t
            mk = Marker(code, int(dm[1], 16), int(dm[2], 16), ev.t, ev.cpu, emitter, lineno, wake)
            res.n_markers += 1
            if emitter is None:
                warn(f"req {req_label(mk.rid)}: marker {code} (line {lineno}) on CPU {ev.cpu} has "
                     f"unknown emitter (no thread known to be running there)")
            else:
                ctx.by_thread.setdefault((emitter.pid, emitter.tid), []).append(mk)
            markers.append(mk)

    res.n_wraps = clock.n_wraps
    # An empty table with exit 0 would look like "all good"; say why it is empty.
    if res.n_events == 0:
        warn("no trace events recognised: is this traceprinter output with lines like "
             "'t:0x<ticks> CPU:<n> <CLASS> :<EVENT> ...'?")
    elif res.n_markers == 0:
        warn("no ipc_probe markers (user events 100-103) found: "
             "was the probe running during the capture?")
    if no_prio:
        warn(f"{no_prio} THRUNNING events without priority: was the trace captured with -w?")
    if unknown_codes:
        codes = ", ".join(f"{c} x{n}" for c, n in sorted(unknown_codes.items()))
        warn(f"ignored user events with non-probe codes: {codes}")

    for g in sorted(_group(markers, ctx), key=_Group.first_t):
        res.rows.append(_check_request(g, ctx))
    return res


def _group(markers: list[Marker], ctx: _Ctx) -> list[_Group]:
    """Assign markers (in time order) to requests keyed by (client thread, d0).

    Client markers carry the key directly: their emitter is the client thread.
    Server markers (101, 102) only carry d0, so they attach to the request with
    that d0 that is in flight, i.e. its 100 has been seen and its 103 not yet.
    rl_demo makes d0 unique per run (client index in the top 8 bits), so a
    second in-flight request with the same d0 means a collision: warned, never
    silently merged.
    """
    groups: list[_Group] = []
    inflight: dict[int, list[_Group]] = {}    # d0 -> requests between 100 and 103
    ended: dict[tuple, _Group] = {}           # (client, d0) -> last finished request
    pending: dict[int, list[Marker]] = {}     # server markers with no request in flight

    def who(mk: Marker) -> ThreadKey | None:
        return (mk.thread.pid, mk.thread.tid) if mk.thread else None

    def new(rid: int, client: ThreadKey | None) -> _Group:
        g = _Group(rid, client)
        groups.append(g)
        return g

    for mk in markers:
        c, live = who(mk), inflight.setdefault(mk.rid, [])
        if mk.code == REQ_START:
            same = [g for g in live if g.client == c]
            if same:                                    # a second 100 for a live request
                same[0].add(mk)
                continue
            g = new(mk.rid, c)
            g.add(mk)
            for other in live:
                for x in (g, other):
                    ctx.warn(x, f"request id collision: clients {_tk(g.client)} and "
                                f"{_tk(other.client)} both have it in flight")
            live.append(g)
        elif mk.code in (SRV_GOT, SRV_REPLY):
            if not live:
                pending.setdefault(mk.rid, []).append(mk)
                continue
            if len(live) > 1:
                ctx.warn(live[0], f"marker {mk.code} (line {mk.lineno}) matches {len(live)} "
                                  f"requests in flight; attached to the earliest")
            live[0].add(mk)
        else:                                           # REQ_END
            same = [g for g in live if g.client == c]
            if same:
                g = same[0]
            elif len(live) == 1 and (c is None or live[0].client is None):
                g = live[0]
            elif not live and (c, mk.rid) in ended:     # a second 103: a duplicate
                ended[(c, mk.rid)].add(mk)
                continue
            else:                                       # no 100 seen for it
                g = new(mk.rid, c)
                for p in pending.pop(mk.rid, []):
                    g.add(p)
            g.add(mk)
            if g in live:
                live.remove(g)
            ended[(g.client, mk.rid)] = g
    for rid, lst in pending.items():                    # server markers that never matched
        g = new(rid, None)
        for p in lst:
            g.add(p)
    return groups


def _tk(k: ThreadKey | None) -> str:
    return "?" if k is None else f"{k[0]}/{k[1]}"


def _why_not_cut_off(row: Row, ctx: _Ctx) -> str | None:
    """None if the capture ending explains the missing markers, else the reason it doesn't.

    A request counts as cut off at the trace end only when all of these hold:
    - it has its start (100) and only its LAST markers are missing (e.g. 100 101,
      no 102 103), as when the capture stops while the request is in flight;
    - its client thread starts no later request. MsgSend blocks until the reply,
      so a later request from the same thread proves this one finished inside
      the capture: its missing markers were lost, not cut off;
    - its client thread did not die (slay, crash) after starting it.
    """
    present = [c for c in MARKER_CODES if c in row.m]
    if REQ_START not in row.m:
        return "no start marker; the capture may have begun mid-request"
    if present != list(MARKER_CODES[:len(present)]):
        return "markers missing before later ones"
    client = row.thread(REQ_START)
    if client is None:
        return "client thread unknown"
    key, t0 = (client.pid, client.tid), row.m[REQ_START].t
    later = next((mk for mk in ctx.by_thread.get(key, []) if mk.t > t0 and mk.rid != row.rid), None)
    if later:
        return (f"client {client.label()} started request {req_label(later.rid)} later "
                f"(line {later.lineno})")
    death = ctx.died.get(key)
    if death and death[0] > t0:
        return f"client {client.label()} died at line {death[1]}"
    return None


def _check_request(g: _Group, ctx: _Ctx) -> Row:
    def warn(msg: str) -> None:
        ctx.warn(g, msg)

    for code, lst in g.got.items():
        if len(lst) > 1:
            lines = ", ".join(str(mk.lineno) for mk in lst)
            warn(f"marker {code} appears {len(lst)} times (lines {lines}); using the first")
    row = Row(g.rid, {code: lst[0] for code, lst in g.got.items()}, client=g.client)
    if any(mk.thread is None for mk in row.m.values()):
        g.flagged = True                    # its "unknown emitter" warning is already out

    missing = [c for c in MARKER_CODES if c not in row.m]
    if missing:
        names = ", ".join(map(str, missing))
        why_not = _why_not_cut_off(row, ctx)
        if why_not is None:
            row.status = "cut off"
            last = max(row.m.values(), key=lambda mk: mk.t)
            ctx.res.notes.append(
                f"req {row.label}: cut off at trace end (missing {names}); the capture ended "
                f"{fmt_us(ctx.res.t_end - last.t, ctx.res.cps)} us after marker {last.code}")
        else:
            warn(f"missing marker(s) {names} ({why_not})")

    present = [c for c in MARKER_CODES if c in row.m]
    order = sorted(present, key=lambda c: (row.m[c].t, c))
    if order != present:
        warn(f"markers out of order in time: {' '.join(map(str, order))}")

    tc, te = row.thread(REQ_START), row.thread(REQ_END)
    if tc and te and (tc.pid, tc.tid) != (te.pid, te.tid):
        warn(f"client thread differs: 100 from {tc.label()}, 103 from {te.label()}")
    # 101 and 102 from different threads of the SAME process is a handoff (the
    # receive thread passed the request to a worker): expected, shown in the
    # replier column. A different process would mean the markers are mixed up.
    ts, tr = row.thread(SRV_GOT), row.thread(SRV_REPLY)
    if ts and tr and ts.pid != tr.pid:
        warn(f"server process differs: 101 from {ts.label()}, 102 from {tr.label()}")

    # Priority cross-checks: the kernel's dispatch priority vs the priority the
    # thread read for itself (d1). Inherited priority shows up in both.
    for code, who in ((SRV_GOT, "receiving"), (SRV_REPLY, "replying")):
        th, mk = row.thread(code), row.m.get(code)
        if th and mk and mk.d1 and th.prio is not None and th.prio != mk.d1:
            warn(f"{who} thread self-reported priority {mk.d1} but kernel dispatched it at {th.prio}")

    wrong = REQ_END in row.m and row.m[REQ_END].d1 == 2
    if wrong:
        warn("wrong reply (marker 103 d1 = 2): a functional failure")

    # Deadline verdict: from the release when the trace shows one, else from send.
    if row.deadline_us is not None and REQ_END in row.m:
        lat, row.judged_from = (row.resp, "release") if row.resp is not None else (row.total, "send")
        row.late = lat * 1e6 / ctx.res.cps > row.deadline_us

    if wrong:
        row.status = "wrong reply"
    elif row.status != "cut off" and g.flagged:
        row.status = "incomplete" if missing else "check"
    return row


def open_trace(path: str):
    """A traceprinter text file, plain or gzipped (.gz), opened for reading as text."""
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def trace_stem(path: str) -> str:
    """'x/defect.r01.on.txt.gz' -> 'x/defect.r01.on': where its .meta and outputs go."""
    if path.endswith(".gz"):
        path = path[:-3]
    return os.path.splitext(path)[0]


def resolve_cpus(spec: str | None, trace_path: str | None, header: dict[str, str]) -> tuple[list[int], str]:
    """The CPUs the request's threads may run on, and where that came from.

    Order: --cpus (e.g. "0,2" or "all"), else the scenario's metadata file
    <trace stem>.meta next to the trace (key "cpus", written by run_demo.sh),
    else every CPU in the trace header. Never inferred from the trace itself.
    """
    try:
        ncpu = int(header.get("TRACE_CPU_NUM", ""))
    except ValueError:
        raise TraceError("header has no usable TRACE_CPU_NUM; pass --cpus") from None
    source = "--cpus"
    if spec is None and trace_path:
        meta = trace_stem(trace_path) + ".meta"
        if os.path.exists(meta):
            with open(meta, encoding="utf-8") as f:
                kv = dict(ln.split("=", 1) for ln in f.read().splitlines()
                          if "=" in ln and not ln.startswith("#"))
            spec, source = kv.get("cpus", "").strip() or None, f"from {os.path.basename(meta)}"
            if spec is None:
                raise TraceError(f"{meta} has no cpus= line")
    if spec is None:
        return list(range(ncpu)), "default: all cores"
    if spec == "all":
        return list(range(ncpu)), source
    try:
        cpus = sorted({int(x) for x in spec.split(",")})
    except ValueError:
        raise TraceError(f"bad CPU list {spec!r} ({source}); use e.g. 0,2 or all") from None
    bad = [c for c in cpus if not 0 <= c < ncpu]
    if bad or not cpus:
        raise TraceError(f"CPU(s) {bad or spec} ({source}) not in this trace's 0..{ncpu - 1}")
    return cpus, source


def phases_of(r: Row) -> list[tuple[str, int, int, ThreadKey | None]] | None:
    """The request's holders, phase by phase (see rl_autopsy). None if unfinished."""
    if any(c not in r.m for c in MARKER_CODES):
        return None

    def key(code: int) -> ThreadKey | None:
        th = r.thread(code)
        return (th.pid, th.tid) if th else None

    t = {c: r.m[c].t for c in MARKER_CODES}
    start = r.release if r.release is not None else t[REQ_START]
    return [("client", start, t[REQ_START], key(REQ_START)),
            ("recv", t[REQ_START], t[SRV_GOT], key(SRV_GOT)),
            ("work", t[SRV_GOT], t[SRV_REPLY], key(SRV_REPLY)),
            ("reply", t[SRV_REPLY], t[REQ_END], key(REQ_START))]


def handoff(r: Row) -> bool:
    """101 and 102 from different threads of one process: the receive thread
    handed the request to another thread (rule 1's shape)."""
    srv, rep = r.thread(SRV_GOT), r.thread(SRV_REPLY)
    return bool(srv and rep and srv.pid == rep.pid and srv.tid != rep.tid)


def handoff_below_client(r: Row) -> bool:
    """A handoff to a thread the kernel ran below the client's priority:
    the client's priority was not passed on (rule 1)."""
    rep, cl = r.thread(SRV_REPLY), r.thread(REQ_START)
    return (handoff(r) and cl is not None and rep.prio is not None and cl.prio is not None
            and rep.prio < cl.prio)


def run_autopsy(res: Result, cpus: list[int], source: str) -> None:
    """Attribute every completed request's time and name its cause (see rl_autopsy).

    Every completed request gets a cause, on time or not, so a slow on-time
    request can be explained too; the summary counts only the late ones.
    """
    res.cpus, res.cpus_source = cpus, source
    for r in res.rows:
        ph = phases_of(r)
        if ph is None:
            continue
        a = r.autopsy = attribute(ph, res.timeline, cpus)
        interval = r.resp if r.release is not None else r.total   # what the phases cover
        client = r.thread(REQ_START)
        deadline = Fraction(r.deadline_us * res.cps, 10**6) if r.deadline_us else None
        args = (interval, client.prio if client else None, deadline, handoff_below_client(r))
        a.cause = classify(a.own, *args)
        a.cause_split = classify(a.split, *args)


def fmt_cpus(cpus: list[int]) -> str:
    if len(cpus) > 1 and cpus == list(range(cpus[0], cpus[-1] + 1)):
        return f"{cpus[0]}-{cpus[-1]}"
    return ",".join(map(str, cpus))


def fmt_us(ticks: int | None, cps: int) -> str:
    """Ticks -> microseconds, 0.1 us resolution. Conversion happens only here."""
    return "-" if ticks is None else f"{ticks * 1e6 / cps:.1f}"


def print_table(res: Result, out=None) -> None:
    out = out or sys.stdout   # looked up at call time, so redirection works
    print(f"trace: {res.source}  cycles/sec: {res.cps}  "
          f"cpus: {res.header.get('TRACE_CPU_NUM', '?')}  events: {res.n_events}  "
          f"markers: {res.n_markers}  requests: {len(res.rows)}"
          + (f"  32-bit wraps rebuilt: {res.n_wraps}" if res.n_wraps else "")
          + (f"  autopsy cpus: {fmt_cpus(res.cpus)} ({res.cpus_source})" if res.cpus else ""),
          file=out)
    # wait = release -> send; send = 100 -> 103; resp = release -> 103 (the verdict's basis).
    cols = f"{'req':<8}{'client':<16}{'server':<16}{'replier':<10}" \
           f"{'wait_us':>9}{'recv_us':>9}{'work_us':>9}{'reply_us':>9}" \
           f"{'send_us':>9}{'resp_us':>9}{'ddl_us':>8}  {'late':<6}status"
    print(cols, file=out)

    def who(th: Thread | None) -> str:
        return th.label() if th else "?"

    def replier(r: Row) -> str:
        s, p = r.thread(SRV_GOT), r.thread(SRV_REPLY)
        if p is None:
            return "-" if SRV_REPLY not in r.m else "?"
        if s and (s.pid, s.tid) == (p.pid, p.tid):
            return "="                              # same thread received and replied
        if s and s.pid == p.pid:
            return f"/{p.tid}@{'?' if p.prio is None else p.prio}"   # handoff inside the server
        return p.label()

    for r in res.rows:
        cl = r.thread(REQ_START) or r.thread(REQ_END)
        sv = r.thread(SRV_GOT) or r.thread(SRV_REPLY)
        ddl = str(r.deadline_us) if r.deadline_us else "-"
        late = "-" if r.late is None else ("LATE" if r.late else "ok")
        if r.late is not None and r.judged_from == "send":
            late += "*"
        print(f"{r.label:<8}{who(cl):<16}{who(sv):<16}{replier(r):<10}"
              f"{fmt_us(r.wait, res.cps):>9}{fmt_us(r.recv, res.cps):>9}"
              f"{fmt_us(r.work, res.cps):>9}{fmt_us(r.reply, res.cps):>9}"
              f"{fmt_us(r.total, res.cps):>9}{fmt_us(r.resp, res.cps):>9}{ddl:>8}  "
              f"{late:<6}{r.status}", file=out)

    s = summarize(res)
    if s["judged"]:
        print(f"deadline: {s['late']}/{s['judged']} late, judged on resp (release -> reply)"
              + (f"; {s['judged_on_send']} marked * judged on send (no release in the trace)"
                 if s["judged_on_send"] else ""), file=out)
    if s["replies_correct"] or s["replies_wrong"]:
        print(f"replies: {s['replies_correct']} correct, {s['replies_wrong']} wrong", file=out)


def autopsy_summary(res: Result, top_n: int = 3) -> dict | None:
    """Autopsy totals, shared by the table and the JSON. Ticks are exact Fractions.

    Causes and lost time are over the LATE requests; READY time is over every
    completed request (for runs with nothing late, e.g. the fixed scenarios).
    """
    if res.cpus is None:
        return None
    done = [r for r in res.rows if r.autopsy is not None]
    late = [r for r in done if r.late]
    lost = {"own": Counter(), "split": Counter()}
    culprits: Counter = Counter()
    for r in late:
        a = r.autopsy
        lost["own"].update(a.cause.by_cause)
        lost["split"].update(a.cause_split.by_cause)
        culprits.update(a.own.culprits)
    ready = [sum(r.autopsy.ready.values(), Fraction(0)) for r in done]
    return {
        "completed": len(done),
        "late": len(late),
        "causes": Counter(r.autopsy.cause.name for r in late),
        "causes_split": Counter(r.autopsy.cause_split.name for r in late),
        "rules": Counter(r.autopsy.cause.rule for r in late if r.autopsy.cause.rule),
        "lost": lost,
        "top_culprits": culprits.most_common(top_n),
        "ready_mean": sum(ready) / len(ready) if ready else None,
        "ready_max": max(ready, default=None),
    }


def _pct(part, whole) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "-"


def _culprit(res: Result, key: tuple, ticks) -> str:
    pid, tid, prio, label = key
    return f"{res.timeline.name((pid, tid))}@{prio} {label} {fmt_us(ticks, res.cps)} us"


def _cause(c: Cause) -> str:
    if c.name == "service time":
        return f"service time (running {100 * c.share:.0f}% of the interval)"
    if c.name == "mixed":
        return f"mixed (largest: {c.top} {100 * c.share:.0f}%)"
    return f"{c.name} {100 * c.share:.0f}%" + (f" ({c.rule})" if c.rule else "")


def print_autopsy(res: Result, out=None, per_request: bool = False) -> None:
    """Autopsy summary after the table. The own-CPU view is primary; the split
    view's numbers follow in [brackets] as context."""
    out = out or sys.stdout
    s = autopsy_summary(res)
    if s is None:
        return
    where = f"cpus {fmt_cpus(res.cpus)} ({res.cpus_source})"
    if not s["late"]:
        print(f"autopsy: no late requests; {where}", file=out)
    else:
        def counts(c: Counter) -> str:
            return ", ".join(f"{k} {n}" for k, n in c.most_common())

        rules = "".join(f"; {n} of them {k}" for k, n in s["rules"].items())
        own, split = s["lost"]["own"], s["lost"]["split"]
        total = sum(own.values(), Fraction(0))
        shares = ", ".join(f"{c} {_pct(own[c], total)} [{_pct(split[c], total)}]"
                           for c in CAUSES if own[c] or split[c])
        print(f"autopsy: {s['late']} late requests, own-CPU view [split view]; {where}", file=out)
        print(f"  causes:    {counts(s['causes'])}{rules}  [split: {counts(s['causes_split'])}]", file=out)
        print(f"  lost time: {fmt_us(total, res.cps)} us = {shares}", file=out)
        if s["top_culprits"]:
            print("  culprits:  " + ", ".join(_culprit(res, k, v) for k, v in s["top_culprits"]),
                  file=out)
    if s["completed"]:
        print(f"  holder READY time over {s['completed']} completed requests: "
              f"mean {fmt_us(s['ready_mean'], res.cps)} us, max {fmt_us(s['ready_max'], res.cps)} us",
              file=out)
    if per_request:
        for r in res.rows:
            if not r.late or r.autopsy is None:
                continue
            a = r.autopsy
            top = a.own.culprits.most_common(1)
            print(f"  {r.label:<8}{'resp' if r.judged_from == 'release' else 'send'} {fmt_us(a.cause.lost + a.own.buckets['running'], res.cps)} us, "
                  f"lost {fmt_us(a.cause.lost, res.cps)} us: {_cause(a.cause)}"
                  + (f"; top {_culprit(res, *top[0])}" if top else "")
                  + f"  [split: {_cause(a.cause_split)}]", file=out)


def exit_code(res: Result) -> int:
    return 1 if res.warnings else 0


def summarize(res: Result) -> dict:
    """Run-level counts, shared by the table and the JSON so they can't disagree."""
    judged = [r for r in res.rows if r.late is not None]
    flags = [r.m[REQ_END].d1 for r in res.rows if REQ_END in r.m and r.m[REQ_END].d1]
    return {
        "requests": len(res.rows),
        "judged": len(judged),                       # requests with a deadline and a reply
        "late": sum(bool(r.late) for r in judged),
        "judged_on_send": sum(r.judged_from == "send" for r in judged),
        "replies_correct": flags.count(1),
        "replies_wrong": flags.count(2),
        "statuses": dict(Counter(r.status for r in res.rows)),
        "warnings": len(res.warnings),
        "exit_code": exit_code(res),
    }


# /1 (2026-11-20): per-request "autopsy", summary "autopsy". Nothing from /0 changed.
JSON_SCHEMA = "resiliencelab.analyze/1"   # bump when a field changes meaning or is removed
JSON_CULPRITS = 10                        # culprits listed per view and request


def to_json(res: Result) -> dict:
    """Machine-readable result: for the HTML report, CI, and comparing runs.

    Times appear twice: clock ticks (absolute timestamps and intervals), and
    microseconds rounded to 0.1 for reading. Ticks are exact integers, except
    autopsy shares in the split view, which can be fractions of a tick (dt/n,
    given to 3 decimals). Anything not known is null.
    """
    def us(ticks) -> float | None:
        return None if ticks is None else round(float(ticks * 1e6 / res.cps), 1)

    def tk(ticks) -> int | float:
        return int(ticks) if Fraction(ticks).denominator == 1 else round(float(ticks), 3)

    def amount(ticks) -> dict:
        return {"ticks": tk(ticks), "us": us(ticks)}

    def thread(th: Thread | None) -> dict | None:
        return None if th is None else {"pid": th.pid, "tid": th.tid, "prio": th.prio}

    def culprits(c: Counter, n: int) -> list[dict]:
        return [{"pid": pid, "tid": tid, "prio": prio, "name": res.timeline.name((pid, tid)),
                 "label": label, **amount(v)} for (pid, tid, prio, label), v in c.most_common(n)]

    def view(v: View) -> dict:
        return {"buckets": {k: amount(x) for k, x in sorted(v.buckets.items())},
                "culprits": culprits(v.culprits, JSON_CULPRITS)}

    def cause(c: Cause) -> dict:
        return {"name": c.name, "share": round(float(c.share), 4), "rule": c.rule, "top": c.top,
                "lost": amount(c.lost), "by_cause": {k: amount(c.by_cause[k]) for k in CAUSES}}

    def autopsy(a: Attribution | None) -> dict | None:
        if a is None:
            return None
        return {
            "ready": {k: amount(v) for k, v in a.ready.items()},   # holder READY, per phase
            "views": {"own": view(a.own), "split": view(a.split)},
            "cause": cause(a.cause),               # primary: own-CPU view
            "cause_split": cause(a.cause_split),   # context
            # The holder waited while lower-priority work ran on another allowed CPU.
            "not_migrated": amount(a.split.buckets.get("lower", 0)),
        }

    def summary_autopsy() -> dict | None:
        s = autopsy_summary(res, JSON_CULPRITS)
        if s is None:
            return None
        return {
            "cpus": res.cpus, "cpus_source": res.cpus_source, "primary_view": "own",
            "completed": s["completed"], "late": s["late"],
            "causes": dict(s["causes"]), "causes_split": dict(s["causes_split"]),
            "rules": dict(s["rules"]),
            "lost": {v: {k: amount(s["lost"][v][k]) for k in CAUSES} for v in ("own", "split")},
            "culprits": culprits(Counter(dict(s["top_culprits"])), JSON_CULPRITS),
            "ready_mean": None if s["ready_mean"] is None else amount(s["ready_mean"]),
            "ready_max": None if s["ready_max"] is None else amount(s["ready_max"]),
        }

    def request(r: Row) -> dict:
        srv, rep = r.thread(SRV_GOT), r.thread(SRV_REPLY)
        intervals = {"wait": r.wait, "recv": r.recv, "work": r.work, "reply": r.reply,
                     "send": r.total, "resp": r.resp}
        end_flag = r.m[REQ_END].d1 if REQ_END in r.m else 0
        return {
            "id": r.rid,
            "label": r.label,
            "client": thread(r.thread(REQ_START) or r.thread(REQ_END)),
            "server": thread(srv),
            "replier": thread(rep),
            "handoff": handoff(r),
            "release_t": r.release,
            "markers": {str(c): {"t": mk.t, "cpu": mk.cpu, "d1": mk.d1, "line": mk.lineno}
                        for c, mk in sorted(r.m.items())},
            "ticks": intervals,
            "us": {k: us(v) for k, v in intervals.items()},
            "deadline_us": r.deadline_us,
            "late": r.late,
            "judged_from": r.judged_from,
            "reply_ok": {1: True, 2: False}.get(end_flag),
            "status": r.status,
            "autopsy": autopsy(r.autopsy),
        }

    return {
        "schema": JSON_SCHEMA,
        "trace": res.source,
        "cycles_per_sec": res.cps,
        "cpus": int(res.header["TRACE_CPU_NUM"]) if res.header.get("TRACE_CPU_NUM", "").isdigit() else None,
        "events": res.n_events,
        "markers": res.n_markers,
        "wraps_rebuilt": res.n_wraps,
        "summary": summarize(res),
        "autopsy": summary_autopsy(),
        "requests": [request(r) for r in res.rows],
        "warnings": res.warnings,
        "notes": res.notes,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ResilienceLab analyzer v0: per-request table "
                                             "from traceprinter output.")
    ap.add_argument("trace", help="traceprinter text output (from a tracelogger -w capture)")
    ap.add_argument("--json", metavar="PATH",
                    help="also write the result as JSON to PATH; '-' prints JSON to stdout "
                         "instead of the table")
    ap.add_argument("--cpus", metavar="LIST",
                    help="CPUs the request's threads may run on, e.g. 0 or 0,2 or all "
                         "(default: <trace>.meta next to the trace, else all cores)")
    ap.add_argument("--autopsy", action="store_true",
                    help="also print one autopsy line per late request")
    args = ap.parse_args(argv)
    try:
        with open_trace(args.trace) as f:
            res = analyze(f, args.trace)
        run_autopsy(res, *resolve_cpus(args.cpus, args.trace, res.header))
    except (OSError, TraceError) as e:
        print(f"rl_analyze: error: {e}", file=sys.stderr)
        return 2
    if args.json == "-":
        json.dump(to_json(res), sys.stdout, indent=1)
        print()
    else:
        print_table(res)
        print_autopsy(res, per_request=args.autopsy)
        if args.json:
            try:
                with open(args.json, "w", encoding="utf-8") as f:
                    json.dump(to_json(res), f, indent=1)
                    f.write("\n")
            except OSError as e:
                print(f"rl_analyze: error: cannot write {args.json}: {e}", file=sys.stderr)
                return 2
    for n in res.notes:
        print(f"note: {n}", file=sys.stderr)
    for w in res.warnings:
        print(f"warning: {w}", file=sys.stderr)
    return exit_code(res)


if __name__ == "__main__":
    sys.exit(main())
