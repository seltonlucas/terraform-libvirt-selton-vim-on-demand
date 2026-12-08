import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from scripts import odim_chain_report as report
from scripts.odim_report import ReportError


def row(number, **changes):
    values = {"conclusion": "success", "evidence": "ok", "p1_sha": "a" * 40, "p2_sha": "b" * 40, "block": number,
              "fetch_s": 57, "apply_s": 476, "provision_s": 0, "gate_s": 83, "handover_s": 5, "p1_job_s": 650 + number,
              "p2_gate_s": 38, "p2_setup_s": 31, "p2_register_s": 65, "p2_create_s": 8, "p2_monitor_s": 288, "p2_job_s": 450 + number,
              "sum_jobs_s": 1100 + 2 * number, "wall_s": 1090 + 2 * number, "ns_ready_wall_s": 1080 + 2 * number}
    values.update(changes)
    return values


class AnalyseTests(unittest.TestCase):
    def test_the_mean_and_the_ci_come_from_the_usable_chains(self):
        result = report.analyse([row(number) for number in (1, 2, 3, 4)])
        stat = result["stats"]["p1_job_s"]
        self.assertEqual(stat["n"], 4)
        self.assertAlmostEqual(stat["mean"], 652.5)
        self.assertAlmostEqual(stat["ci"], 3.182 * 1.2909944 / 2, places=3)

    def test_the_total_has_its_own_ci_from_the_totals_of_the_chains(self):
        rows = [row(1, sum_jobs_s=1000), row(2, sum_jobs_s=1100), row(3, sum_jobs_s=900)]
        stat = report.analyse(rows)["stats"]["sum_jobs_s"]
        self.assertAlmostEqual(stat["mean"], 1000)
        self.assertAlmostEqual(stat["ci"], 4.303 * 100 / 3 ** 0.5, places=2)

    def test_rows_that_cannot_be_used_are_counted_by_reason(self):
        rows = [row(1), row(2, conclusion="p2_failure"), row(3, evidence="ns-readiness.json is not a ready report of this chain"), row(4, p2_monitor_s=None),
                row(5, wall_s=True), row(6, evidence=None), row(7)]
        counts = report.analyse(rows)["counts"]
        self.assertEqual(counts, {"rows": 7, "usable": 2, "failed": 1, "unverified": 2, "unread": 2})

    def test_nothing_usable_is_an_error(self):
        with self.assertRaisesRegex(ReportError, "no usable chain in 1 rows"):
            report.analyse([row(1, conclusion="failure")])

    def test_more_than_one_commit_under_test_is_flagged(self):
        text = report.text_summary(report.analyse([row(1), row(2, p2_sha="c" * 40)]))
        self.assertIn("P2 commits: " + "b" * 12 + ", " + "c" * 12, text)
        self.assertIn("WARNING", text)
        one = report.text_summary(report.analyse([row(1), row(2)]))
        self.assertIn("P1 commit: " + "a" * 12, one)
        self.assertNotIn("WARNING", one)

    def test_one_chain_has_a_mean_and_no_ci(self):
        text = report.text_summary(report.analyse([row(1)]))
        self.assertRegex(text, r"P1 job\s+651\.0\s+-\n")


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = self.dir / "results.jsonl"
        self.path.write_text("".join(json.dumps(row(number)) + "\n" for number in (1, 2, 3)))

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_the_table_is_a_tabular_without_caption_with_dots_or_commas(self):
        table = self.dir / "t.tex"
        code, out, err = self.main(str(self.path), "--table", str(table))
        self.assertEqual((code, err), (0, ""))
        text = table.read_text()
        self.assertTrue(text.startswith("% scripts.odim_chain_report: seconds; mean and 95 % CI of Student's t over 3 chains\n\\begin{tabular}"))
        self.assertIn("P1 job & 652.0 & 2.", text)
        self.assertIn("Hand over to the core & 5.0 & 0.0", text)
        self.assertNotIn("\\caption", text)
        self.assertTrue(text.rstrip().endswith("\\end{tabular}"))
        self.main(str(self.path), "--table", str(table), "--decimal-comma")
        self.assertIn("P1 job & 652{,}0 & 2{,}", table.read_text())

    def test_the_header_row_is_valid_latex_and_no_row_hides_behind_a_comment(self):
        table = self.dir / "t.tex"
        for extra in ((), ("--decimal-comma",)):
            self.main(str(self.path), "--table", str(table), *extra)
            lines = table.read_text().splitlines()
            self.assertEqual(lines[3], r" & \textbf{Mean (s)} & \textbf{95 \% CI ($\pm$ s)} \\")
            for number, line in enumerate(lines[1:], 2):
                self.assertNotIn("%", line.replace("\\%", ""), "line %d: a bare percent sign makes the rest of the row a comment: %r" % (number, line))
                self.assertEqual(line.count("{"), line.count("}"), "line %d: unbalanced braces: %r" % (number, line))
                if "&" in line:
                    self.assertTrue(line.endswith("\\\\"), "line %d: a row must end with a line break: %r" % (number, line))

    def test_the_summary_is_printed_and_nothing_else_is_written(self):
        before = sorted(os.listdir(self.dir))
        code, out, err = self.main(str(self.path))
        self.assertEqual(code, 0)
        self.assertIn("chains: 3 rows, 3 usable, 0 failed, 0 unverified, 0 unread", out)
        self.assertEqual(sorted(os.listdir(self.dir)), before)

    def test_a_missing_file_and_a_bad_line_stop_the_report(self):
        code, out, err = self.main(str(self.dir / "absent.jsonl"))
        self.assertEqual(code, 2)
        self.assertIn("report stopped: cannot read", err)
        self.path.write_text("not json\n")
        self.assertIn("line 1 is not valid JSON", self.main(str(self.path))[2])


if __name__ == "__main__":
    unittest.main()
