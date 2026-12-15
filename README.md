# ResilienceLab: a deadline autopsy for QNX 8.0 message passing

When a request to a QNX server misses its deadline, ResilienceLab tells you **why**. It reads a kernel trace and, for every late request, reconstructs the chain of threads the request waited on:
- the client;
- the server's receive thread;
- the worker it handed off to;
- the client again.

It charges every microsecond to what that thread was doing: running, blocked, or READY while another thread had the CPU. Then it names the cause. A priority inversion is told apart from plain overload, and the inversion pattern behind it is identified. The result is a self-contained HTML report.

Everything below was measured on a Raspberry Pi 5 running QNX 8.0.

**Quick start: no Pi and no QNX SDK needed, only Python 3.12 (standard library).** From the repository root (`python3` on macOS/Linux):

```
python host/analyzer/rl_report.py traces/2026-12-11-repeat/defect.r01.on.txt.gz -o defect.html
```

Then open `defect.html` in a browser. More commands are in [Try it](#try-it-without-a-pi-or-the-qnx-sdk).

![Deadline autopsy of the defect scenario: 150 of 200 requests late, 99.3% of the lost time is priority inversion behind four priority-20 CPU hogs](reports/img/defect-summary.png)

## The bug it finds

The demo server ([target/rl_demo/rl_demo.cpp](target/rl_demo/rl_demo.cpp)) is a common QNX design:
1. A receive thread takes each message.
2. It queues the work to a worker thread (queue + condition variable).
3. The worker does the work and replies.

Through `MsgSend`/`MsgReceive`, QNX gives the receive thread the client's priority (30). The worker, though, is woken by a condvar, which carries no priority, so it runs at its own fixed priority of 10.

Add some unrelated CPU load at priority 20, which is *below* the client, and the client's requests wait behind it. That is a priority inversion: the high-priority client is held up by medium-priority work.

ResilienceLab's verdict on that run:

| | |
|---|---|
| Late requests | **150 of 200** (deadline 2 ms) |
| Cause | **priority inversion** in 150 of 150, with 99.3% of the lost time spent READY behind `rl_hog*@20` |
| Pattern | **rule 1: priority inheritance lost at handoff**. Request received at 30, replied by a thread at 10. |
| After the fix (worker takes the client's priority) | **0 of 200** late |

The detail for one late request: the worker was READY for 7.5 ms of the 8 ms behind the priority-20 hogs.

![One late request: a timeline from release to reply, almost all of it the worker READY behind priority-20 hogs, and a treemap of where its lost time went](reports/img/defect-request.png)

The full example reports are [reports/defect.html](reports/defect.html) and [reports/fixed.html](reports/fixed.html). GitHub shows HTML as source, so download them and open them in a browser. They are single offline files: no scripts, nothing loaded from the network.

## It does not cry wolf

The controls load the machine just as hard, but with no inversion to find. Their hogs run at the client's own priority (30), so the client's requests lose time to equal-priority load. ResilienceLab calls that **overload**, never inversion.

![The control scenario: 174 of 200 late, 99% overload behind priority-30 hogs](reports/img/control-fifo-summary.png)

## Repeatable, and tracing barely changes the result

Each scenario was run 10 times traced and 10 times untraced: 100 runs, with the traced/untraced order alternating each round. Full write-up: [traces/2026-12-11-repeat/NOTES.md](traces/2026-12-11-repeat/NOTES.md).

| Scenario | Setup | Late (10 traced runs: median [min–max]) | Cause, 10 of 10 runs |
|---|---|---|---|
| defect | handoff to a worker at 10, 4 hogs at 20 | 150 [132–199] | priority inversion, rule 1 in every late request |
| fixed | same, worker takes the client's priority | 0 [0–0] | (none late) |
| baseline | handoff, no hogs | 0 [0–0] | (none late) |
| control_rr | 4 round-robin hogs at 30, the client's priority | 125.5 [119–142] | overload |
| control_fifo | 4 FIFO hogs at 30 | 149.5 [134–199] | overload |

- **The diagnosis is stable; the late count is not.** Late counts fall into three discrete groups, tied to how many periodic releases a run skipped. Our explanation is a phase effect between the 7 ms client period and the 10 ms hog cycle; this is a hypothesis we have not tested. Whatever the reason, compare causes, not single-run late counts.
- **Tracing overhead.** Kernel tracing (`tracelogger` in wide mode) added about **5 µs** to the median send latency, about 1% of a 510 µs request. In every scenario where it could be seen, all 10 traced runs were slower than all 10 untraced runs. It changed no verdict beyond the normal run-to-run spread.

## How it works

1. **Markers in the kernel's clock.** The demo client and server mark each request with `TraceEvent(_NTO_TRACE_INSERTSUSEREVENT, ...)` at four points: sent, received, about to reply, reply received. Those markers land in the same trace, on the same clock, as the kernel's thread-state events.
2. **Capture.** `tracelogger -w` (wide mode, so every thread event carries its priority), converted to text with `traceprinter`.
3. **Who is the request waiting on?** For each request, the analyzer ([host/analyzer/rl_analyze.py](host/analyzer/rl_analyze.py)) follows the *holder*: the client until it sends, the receive thread until it receives, the replying thread (here, the worker) until it replies, then the client.
4. **Where did the time go?** [rl_autopsy.py](host/analyzer/rl_autopsy.py) walks the holder's kernel states over the request and charges every tick in exact fractions:
   - running;
   - blocked (and on what);
   - READY, and if so, behind which thread.

   READY time is charged to the thread running on the CPU where the kernel made the holder ready. We call this the *own-CPU view*. It follows QNX 8's documented multicore behaviour: a thread made ready on one CPU only preempts lower-priority work on that CPU. A *split view*, dividing the time across all allowed CPUs, is shown alongside as context. Tests check that the parts add up exactly to each request's response time.
5. **Name the cause,** by comparing each culprit with the *client's* priority:

   | Culprit's priority vs the client | Cause |
   |---|---|
   | at or below the client's, yet it beat the holder | priority inversion |
   | above the client's | higher-priority load |
   | equal, and the holder had the client's priority | overload |

   The cause that takes the most lost time wins; "mixed" means no cause reaches 50%. Rule 1 is flagged on a priority inversion when the request was received and replied by different threads and the replier ran below the client's priority.
6. **Report.** [rl_report.py](host/analyzer/rl_report.py) writes one HTML page with:
   - the verdict;
   - a treemap of all lost time, by cause and then by culprit thread;
   - the late requests;
   - for the slowest ones, a timeline coloured by what the holder was doing.

Deadlines are judged from each request's **release**: when the periodic client should have started, taken from the kernel's wake-up of the client. They are not judged from when it got around to sending. Otherwise a client that is itself starved would look on time.

## Try it without a Pi or the QNX SDK

You need only Python 3.12 (standard library). Three traced runs from the Pi are included as traceprinter text, gzipped: `defect`, `fixed` and `control_fifo`.

```
python host/analyzer/rl_report.py traces/2026-12-11-repeat/defect.r01.on.txt.gz -o defect.html
python host/analyzer/rl_report.py traces/2026-12-11-repeat/control_fifo.r01.on.txt.gz -o control.html
python host/analyzer/rl_analyze.py traces/2026-12-11-repeat/defect.r01.on.txt.gz --autopsy
python host/analyzer/rl_analyze.py traces/2026-12-11-repeat/fixed.r01.on.txt.gz
python -m unittest discover -s host/analyzer -v
```

- `rl_analyze` prints:
  - a per-request table: phases, send and response times, verdicts;
  - with `--autopsy`, one cause line per late request;
  - with `--json out.json`, machine-readable output.
- Exit codes: 0 analyzed cleanly, 1 analyzed with warnings, 2 could not analyze. A run with late requests still exits 0. Failing CI on late requests is not built yet.
- Tests: the suite includes expectations on the three included Pi runs. Tests that need the full raw data set skip with a message saying where to get it.

## Run it on QNX 8.0 (Raspberry Pi 5)

Build on the host with the QNX SDP 8.0 toolchain and copy to the target:

```
qnxsdp-env.bat
q++ -Vgcc_ntoaarch64le -O2 -Wall target\rl_demo\rl_demo.cpp -o rl_demo
tools\deploy rl_demo                         (scp to ~/bin on the target + chmod +x)
tools\deploy target\rl_demo\run_demo.sh
```

On the target, as root (kernel tracing needs it), from `~/bin`:

```
sh run_demo.sh all          # every scenario once, traced (~1 min), results in /tmp/rl
sh run_demo.sh repeat 10    # 10 rounds x 5 scenarios x traced/untraced (~11 min), /tmp/rl_repeat
```

Then copy the results to the host, convert, and analyze:

```
scp -r <target>:/tmp/rl traces\<new-folder>
traceprinter.exe -f traces\<new-folder>\defect.kev > traces\<new-folder>\defect.txt
python host\analyzer\rl_report.py traces\<new-folder>\defect.txt
python host\analyzer\rl_repeat.py <repeat-folder> --json repeat.json    (spread and overhead across runs)
```

`run_demo.sh` writes a `.meta` file next to each trace (scenario, server mode, allowed CPUs), which the analyzer reads.

## QNX technologies used

- **Synchronous message passing** (`MsgSend` / `MsgReceive` / `MsgReply`, `name_attach` / `name_open`) and its **priority inheritance**: the server's receive thread runs at the client's priority. This is visible in the trace and is the thing the defect loses.
- **Instrumented kernel tracing:** `tracelogger -w` and `traceprinter`. **User events** (`TraceEvent` with `_NTO_TRACE_INSERTSUSEREVENT`) put application markers on the kernel's own clock.
- **Scheduling:**
  - explicit priorities, `SCHED_RR` / `SCHED_FIFO`;
  - `ThreadCtl(_NTO_TCTL_RUNMASK)` to pin threads to a CPU;
  - `clock_nanosleep` with `TIMER_PRECISE` for the periodic client;
  - QNX 8's documented multicore thread-displacement behaviour, which the own-CPU view models.

## Repository

| Path | What |
|---|---|
| [host/analyzer/](host/analyzer/) | `rl_analyze.py` (parser, per-request table, JSON), `rl_autopsy.py` (time attribution, causes), `rl_report.py` (HTML), `rl_repeat.py` (spread across runs and tracing overhead), tests |
| [target/rl_demo/](target/rl_demo/) | the demo workload (client, server in handoff / inherit / direct mode, CPU hogs) and `run_demo.sh` |
| [traces/2026-12-11-repeat/](traces/2026-12-11-repeat/) | the repeatability experiment: `NOTES.md` (method and results), `repeat.json` (every run's numbers), and three example runs |
| [reports/](reports/) | the two example reports and the screenshots above |

**Raw data.** To keep the download small, `main` carries only the three example runs. The complete raw data stays in the repository at tag [v0.4-repeatability](https://github.com/ml13c/resiliencelab/tree/v0.4-repeatability/traces). It includes:
- all 100 repeatability runs (logs, metadata, round 1's `.kev` traces);
- the earlier captures, each with its `NOTES.md`;
- the feasibility probe used to check that a QNX 8 trace holds everything needed.

## Limits, stated plainly

- **One pattern.** Only one anti-pattern is detected by name: rule 1, inheritance lost at handoff. Three more are designed but not built:
  - a server with no thread left RECEIVE-blocked;
  - post-reply work at the inherited priority;
  - fixed-priority channels.

  Causes (inversion / load / overload) are reported for any request regardless.
- **One workload,** written to contain the defect. It has not yet been run on third-party QNX code.
- **Text parsing.** The analyzer parses `traceprinter` text, not the binary trace through `libtraceparser`.
- **Untested hypotheses** are labelled as hypotheses in each `NOTES.md`. The open ones are why late counts fall into discrete groups, and why the periodic timer fires 0–1 ms late by a per-run constant.

## How it was built

Built by Marcus for the QNX Global Hackathon 2026, with Claude Code as a coding assistant. Every number in this repository comes from traces captured on the Raspberry Pi 5; none comes from an emulator.

## License

[MIT](LICENSE)
