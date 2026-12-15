# Repeatability and tracing overhead: 10 rounds × 5 scenarios × traced/untraced
**Date:** run and copied 2026-12-11 (the Pi has no RTC; date from the copy).
**Hardware:** Raspberry Pi 5, 8 GB. QNX 8.0.0, Quick Start Target Image build 50.
**Program:** rl_demo and run_demo.sh as of commit 8a38683 (deployed 2026-11-26).
**Command:** `sh run_demo.sh repeat 10` as root, from ~/bin.

## Setup
Each round runs every scenario twice: once traced (`.on`) and once untraced (`.off`).
- **Order:** odd rounds run traced first, even rounds untraced first. This keeps drift and order effects from lining up with tracing.
- **Run names:** `<scenario>.rNN.on|off`.
- **Every run:**
  - 200 requests from a client at priority 30, every 7 ms (fixed rate), work 500 µs, deadline 2000 µs.
  - Hogs: 4 threads at the scenario's priority, busy 8 ms / idle 2 ms (aligned), for 8 s.

| Scenario | Server | Hogs |
|---|---|---|
| baseline | handoff (worker at 10) | none |
| defect | handoff (worker at 10) | 4 × prio 20 RR |
| fixed | inherit (worker takes the client's priority) | 4 × prio 20 RR |
| control_rr | inherit | 4 × prio 30 RR (same as the client) |
| control_fifo | inherit | 4 × prio 30 FIFO |

**What "traced" means:**
- *Included:* tracelogger `-w -s 4` at prio 50 writing to /dev/shmem, and the kernel logging events.
- *The same in both modes, so not part of the difference:*
  - The kernel is procnto-smp-instr in both, so the cost of the instrumented kernel itself is not measured.
  - The client's TraceEvent marker calls are made in both.
  - The sleeps are kept the same, so the hogs have run equally long before the client starts.

**Files on `main` (kept small for download):**
- `repeat.json`: every run's metrics and the group summaries (`resiliencelab.repeat/0`).
- Three example runs from round 1, traced, as traceprinter text (`.txt.gz`) with their `.meta`: `defect`, `fixed` and `control_fifo`. The analyzer reads them directly.

**Full raw data, at tag v0.4-repeatability** (this folder at that tag):
- every run: `.meta`, `.client.log`, `.server.log`, `.hog.log` (not baseline);
- traced runs: `.tracelogger.log` (all empty);
- round 1's five traced traces as `*.r01.on.kev.gz`.

All 50 `.kev` files are kept outside git, for an archive on a GitHub Release. To rebuild a `.txt` on Windows: `gzip -dk <name>.kev.gz`, then `traceprinter.exe -f <name>.kev > <name>.txt`.

**Reproduce the tables** (needs all 50 traces converted, about 65 s):
`python host\analyzer\rl_repeat.py traces\2026-12-11-repeat --json traces\2026-12-11-repeat\repeat.json`

## Results
Each cell is the median [min–max] across 10 runs. All 100 runs: 200/200 replies correct, no failed sends, no parser or analyzer warnings, exit 0.

- **Late (client):** the client's own verdict, from its scheduled release to the reply. Available in every run.
- **Late (analyzer):** from the kernel wake-up (THNANOSLEEP → READY) to the reply. Traced runs only.

| Scenario | Trace | Late (client, release) | Late (client, send) | Late (analyzer) | Skipped releases | send p50 µs |
|---|---|---|---|---|---|---|
| baseline | on | 0 [0–0] | 0 [0–0] | 0 [0–0] | 0 | 514.5 [514.3–514.6] |
| baseline | off | 0 [0–0] | 0 [0–0] | – | 0 | 509.6 [509.4–510.0] |
| defect | on | 175 [132–199] | 150 [132–199] | 150 [132–199] | 50 [22–85] | 3863 [3551–5374] |
| defect | off | 174 [174–200] | 174 [149–200] | – | 49 [49–85] | 4145 [3622–5369] |
| fixed | on | 0 [0–0] | 0 [0–0] | 0 [0–0] | 0 | 516.5 [516.3–516.8] |
| fixed | off | 0 [0–0] | 0 [0–0] | – | 0 | 511.3 [511.0–511.6] |
| control_rr | on | 133.5 [119–162] | 99.5 [90–107] | 125.5 [119–142] | 0.5 [0–6] | 1999.5 [1997.0–2002.7] |
| control_rr | off | 139.5 [131–161] | 96.5 [89–108] | – | 0 [0–3] | 1999.2 [1996.3–2002.6] |
| control_fifo | on | 174 [134–199] | 13 [10–29] | 149.5 [134–199] | 49 [23–85] | 518.1 [518.0–519.6] |
| control_fifo | off | 175 [134–199] | 17.5 [14–29] | – | 50 [23–85] | 513.0 [512.8–513.9] |

**Causes over 10 traced runs** (own-CPU view, rl_analyze autopsy):

| Scenario | Dominant cause | Share of lost time | Rule 1 | Top culprit |
|---|---|---|---|---|
| defect | priority inversion, 10/10 runs | 99.3 [99.3–99.4]% | in every late request, 10/10 runs | rl_hog*@20, 10/10 |
| control_fifo | overload, 10/10 | 99.4 [99.3–99.5]% | 0 | rl_hog*@30, 10/10 |
| control_rr | overload, 10/10 | 99.0 [98.5–99.0]% | 0 | rl_hog*@30, 10/10 |
| fixed, baseline | no late request, 10/10 | – | 0 | – |

## Observations
- **Measured: the diagnosis is repeatable; the late count is not.**
  - In all 30 traced runs that had late requests, the dominant cause matched capture 3: inversion with rule 1 for defect, overload for both controls. Its share never fell below 98.5%.
  - The negative controls were never reported as inversion.
  - fixed and baseline were on time in all 40 runs, traced or not.
- **Measured: late counts fall into discrete modes, not a continuous spread.**
  - In defect, each run lands in one of three groups, set by the number of skipped releases:
    - 22 skipped → 132–133 late;
    - 49–50 skipped → 174–175 late from release (149–175 from send);
    - 85 skipped → 199–200 late.
  - 16 of the 20 defect runs are in the middle group, the same as capture 3 (175 late, 50 skipped). control_fifo shows the same three groups (23 / 49–50 / 85 skipped).
  - *Hypothesis, not tested:* the groups come from the phase between the client's 7 ms period and the hogs' 10 ms cycle (8 busy / 2 idle). The pattern repeats every 70 ms, and where the client's first release falls in a hog cycle depends on start-up timing that differs per run.
  - So a single run's late count is not a stable number to compare fixes on. Compare the cause, or many runs.
- **Measured: tracing costs about 5 µs per request on the send latency (about 1% of a 510 µs request).**
  - Median send latency, on − off:
    - baseline +4.9 µs (514.5 vs 509.6);
    - fixed +5.2 µs;
    - control_fifo +5.1 µs.
  - In all three, the on and off ranges are disjoint. All 10 traced runs are slower than all 10 untraced runs.
  - Where requests queue behind hogs (defect, control_rr), the ~5 µs is far smaller than the spread between runs. No difference can be seen there: all ranges overlap.
- **Measured: tracing did not change a single verdict that the run-to-run spread does not already explain.**
  - The on − off difference in median late count:
    - baseline 0, fixed 0;
    - defect +1, control_fifo −1;
    - control_rr −6, with the ranges overlapping (119–162 vs 131–161).
  - Every traced and untraced run lands in the same set of groups.
- **Measured: the client's and the analyzer's verdicts differ by the timer wake-up offset.**
  - The client times from its *scheduled* release; the analyzer from the kernel's wake-up.
  - The median difference per traced run was 9–998 µs (it was constant within a run in the earlier captures). The client's "late from release" therefore counts 0–25 more requests than the analyzer (defect r01: 175 vs 150).
  - In baseline, defect, fixed and control_rr, the client's median release delay was 17–978 µs: always under 1 ms, and different in each run.
  - control_fifo is the exception (2.3–4.8 ms): there the client itself waits behind the prio-30 FIFO hogs.
  - *Hypothesis, not tested:* timer expiries are rounded to a 1 ms clock tick, so each run gets a random but fixed phase offset. TIMER_PRECISE was set and did not remove it (seen before, see capture 3).
  - The analyzer's verdict leaves this offset out, which is why it is the one rl_analyze reports.
- **Measured: in control_rr the median send is 2.0 ms in every run.** The worker shares priority 30 with round-robin hogs, so it waits for their timeslice. Not investigated further.
- **Seen in one request (fixed.r01.on, request 0:34, the slowest; on time):** 85.6 µs lost. 60.3 µs went to procnto's proc_pool_thread@50 and 10.5 µs to tracelogger@50, on the CPU where the waiting thread was made ready (own-CPU view). The tracer is visible in the diagnosis of its own overhead.

## Reports
`reports/*.html` in the repo root are `rl_report.py` reports on round 1's traced runs, for example:
`python host\analyzer\rl_report.py traces\2026-12-11-repeat\defect.r01.on.txt.gz -o reports\defect.html`
