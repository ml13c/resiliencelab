"""Tests for rl_report.py: the treemap layout, and the report on synthetic and real traces.

Run from the repo root:  python -m unittest discover -s host\\analyzer -v
"""
from __future__ import annotations

import io
import os
import random
import sys
import tempfile
import unittest
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rl_analyze as rl  # noqa: E402
import rl_report as rp  # noqa: E402
from test_rl_autopsy import CAP3, H, REPO, START, autopsy, handoff_trace  # noqa: E402


class Squarify(unittest.TestCase):
    def test_areas_proportional_and_inside(self):
        rng = random.Random(7)
        for _ in range(200):
            vals = sorted((rng.uniform(0.01, 100) for _ in range(rng.randint(1, 12))), reverse=True)
            W, H_ = rng.uniform(50, 900), rng.uniform(50, 400)
            rects = rp.squarify(vals, 10, 20, W, H_)
            self.assertEqual(len(rects), len(vals))
            for v, (x, y, w, h) in zip(vals, rects):
                self.assertAlmostEqual(w * h, v * W * H_ / sum(vals), delta=1e-6 * W * H_)
                self.assertGreaterEqual(x, 10 - 1e-9)
                self.assertGreaterEqual(y, 20 - 1e-9)
                self.assertLessEqual(x + w, 10 + W + 1e-6)
                self.assertLessEqual(y + h, 20 + H_ + 1e-6)

    def test_degenerate(self):
        self.assertEqual(rp.squarify([0.0, 0.0], 0, 0, 10, 10), [(0, 0, 0.0, 0.0)] * 2)
        self.assertEqual(rp.squarify([1.0], 0, 0, 10, 5), [(0, 0, 10.0, 5.0)])

    def test_fit(self):
        self.assertEqual(rp.fit("rl_demo/rl_hog0@20", 500), "rl_demo/rl_hog0@20")
        self.assertEqual(rp.fit("rl_demo/rl_hog0@20", 68), "rl_demo/r…")  # 10 chars in all
        self.assertEqual(rp.fit("abc", 20), "")


class Checker(HTMLParser):
    """Collects ids, internal links and text; fails on tags closed out of order."""

    VOID = {"meta", "br", "img", "input", "link", "hr", "rect", "line"}

    def __init__(self):
        super().__init__()
        self.stack, self.ids, self.hrefs, self.text = [], set(), [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.add(a["id"])
        if tag == "a" and a.get("href", "").startswith("#"):
            self.hrefs.append(a["href"][1:])
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            raise AssertionError(f"</{tag}> closes <{self.stack[-1] if self.stack else None}>")
        self.stack.pop()

    def handle_data(self, data):
        self.text.append(data)


def check_html(tc, page):
    c = Checker()
    c.feed(page)
    c.close()
    tc.assertEqual(c.stack, [])                        # everything closed
    tc.assertTrue(set(c.hrefs) <= c.ids, set(c.hrefs) - c.ids)   # no dangling link
    return c


class Report(unittest.TestCase):
    def test_late_handoff_request(self):
        res = autopsy(handoff_trace(deadline=600), [0])
        page = rp.build_html(res)
        c = check_html(self, page)
        text = " ".join(c.text)
        self.assertIn("1 of 1", text)
        self.assertIn("priority inversion", text)
        self.assertIn("rule 1", text)
        self.assertIn('id="req-0:1"', page)
        # One timeline rect per segment, and the hog's 400 us box in a treemap tooltip.
        self.assertEqual(page.count('<svg class="timeline"'), 1)
        self.assertIn("300/1@20, 400.0 us", page)
        self.assertNotIn("http", page.replace("http-equiv", ""))   # nothing loaded from outside

    def test_on_time_shows_slowest(self):
        page = rp.build_html(autopsy(handoff_trace(deadline=5000), [0]))
        check_html(self, page)
        self.assertIn("No late requests", page)
        self.assertIn("on time", page)

    def test_names_are_escaped(self):
        names = ("t:0x3 CPU:00 PROCESS         :PROCCREATE_NAME   \n"
                 "                      ppid:1\n                       pid:300\n"
                 "                      name:bin/<script>x\n"
                 "t:0x4 CPU:00 PROCESS         :PROCTHREAD_NAME   \n"
                 "                       pid:300\n                       tid:1\n"
                 "                      name:hog&co\n")
        text = START + names + handoff_trace(deadline=600)[len(START):]
        res = autopsy(text, [0])
        self.assertEqual(res.timeline.name(H), "<script>x/hog&co")
        page = rp.build_html(res)
        check_html(self, page)
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;x/hog&amp;co", page)

    def test_main_writes_file(self):
        with tempfile.TemporaryDirectory() as d:
            trace = os.path.join(d, "t.txt")
            with open(trace, "w", encoding="utf-8") as f:
                f.write(handoff_trace(deadline=600))
            with open(os.path.join(d, "t.meta"), "w", encoding="utf-8") as f:
                f.write("cpus=0\n")
            old = sys.stdout, sys.stderr
            sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
            try:
                code = rp.main([trace])
                missing = rp.main([os.path.join(d, "missing.txt")])
                err = sys.stderr.getvalue()
            finally:
                sys.stdout, sys.stderr = old
            self.assertEqual(code, 0)
            self.assertTrue(os.path.exists(os.path.join(d, "t.report.html")))
            self.assertEqual(missing, 2)
            self.assertIn("rl_report: error:", err)

    def test_gzipped_trace(self):
        # Judges without the QNX SDK run on committed .txt.gz files: same result, .meta
        # found next to it with .gz stripped, output named after the stem.
        import gzip
        with tempfile.TemporaryDirectory() as d:
            trace = os.path.join(d, "t.txt.gz")
            with gzip.open(trace, "wt", encoding="utf-8") as f:
                f.write(handoff_trace(deadline=600))
            with open(os.path.join(d, "t.meta"), "w", encoding="utf-8") as f:
                f.write("cpus=0\n")
            old = sys.stdout
            sys.stdout = io.StringIO()
            try:
                code = rp.main([trace])
            finally:
                sys.stdout = old
            self.assertEqual(code, 0)
            with open(os.path.join(d, "t.report.html"), encoding="utf-8") as f:
                page = f.read()
            self.assertIn("Deadline autopsy: t<", page)
            self.assertIn("from t.meta", page)
            self.assertIn("1 of 1", page)

    def test_committed_examples(self):
        # The three example runs shipped on main (Pi, 2026-12-11, round 1, traced), so a
        # fresh download tests real data. Measured values; see the repeat NOTES.md.
        folder = REPO / "traces" / "2026-12-11-repeat"
        expect = {"defect": (150, "priority inversion", 150),
                  "fixed": (0, None, 0),
                  "control_fifo": (174, "overload", 0)}
        for scenario, (late, cause, rule1) in expect.items():
            path = str(folder / f"{scenario}.r01.on.txt.gz")
            with self.subTest(scenario=scenario):
                with rl.open_trace(path) as f:
                    res = rl.analyze(f, path)
                rl.run_autopsy(res, *rl.resolve_cpus(None, path, res.header))
                self.assertEqual(res.warnings, [])
                s, a = rl.summarize(res), rl.autopsy_summary(res)
                self.assertEqual((s["late"], s["judged"]), (late, 200))
                self.assertEqual(sum(a["rules"].values()), rule1)
                if cause:
                    self.assertEqual(dict(a["causes"]), {cause: late})

    def test_capture3_defect_cpu0(self):
        path = CAP3 / "defect_cpu0.txt"
        if not path.exists():
            self.skipTest(f"{path.name} missing (raw data not in this checkout: see tag "
                          "v0.4-repeatability, traces/2026-11-14-demo-precise)")
        with open(path, encoding="utf-8", errors="replace") as f:
            res = rl.analyze(f, str(path))
        rl.run_autopsy(res, *rl.resolve_cpus(None, str(path), res.header))
        page = rp.build_html(res)
        c = check_html(self, page)
        text = " ".join(c.text)
        self.assertIn("175 of 200", text)
        self.assertIn("priority inversion 175", text)
        self.assertEqual(page.count('<section class="req"'), 20)
        self.assertEqual(len(c.hrefs), 20)
        self.assertIn("rl_demo/rl_hog0@20", text)


if __name__ == "__main__":
    unittest.main()
