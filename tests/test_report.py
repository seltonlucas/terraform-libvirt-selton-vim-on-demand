import contextlib
import io
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET

from scripts import odim_experiment as exp
from scripts import odim_report as report

NS = "{http://www.w3.org/2000/svg}"
FIRST, SECOND = "prebuilt", "clean"
SERIES = "20261205T100000Z"
PHASE_KEYS = ["fetch_s", "apply_s", "provision_s", "gate_s"]
_ids = iter(range(1000, 100000))


def central_mass(t, df):
    """Probability that Student's t with df degrees of freedom lies in [-t, t]: Simpson's rule on the density."""
    scale = math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2)) / math.sqrt(df * math.pi)

    def density(x):
        return scale * (1 + x * x / df) ** (-(df + 1) / 2)

    steps = 4000
    width = t / steps
    total = density(0) + density(t) + sum((4 if i % 2 else 2) * density(i * width) for i in range(1, steps))
    return 2 * total * width / 3


def run(profile, fetch, apply, provision, gate, destroy=10, series=None, block=None, conclusion="success"):
    ready = fetch + apply + provision + gate
    row = {"profile": profile, "run_id": next(_ids), "conclusion": conclusion, "image": profile + ".qcow2", "image_bytes": 1000,
           "fetch_s": fetch, "fetch_mb_per_s": 10.0, "apply_s": apply, "provision_s": provision, "gate_s": gate,
           "ready_s": ready, "destroy_s": destroy, "total_s": ready + destroy + 25}
    if series is not None:
        row.update(series=series, block=block)
    return row


def unread(profile):
    row = run(profile, 1, 1, 1, 1)
    row.update({key: None for key in ("image", "image_bytes", "fetch_s", "fetch_mb_per_s", "apply_s", "provision_s", "gate_s", "ready_s", "destroy_s", "total_s")})
    return row


PREBUILT = [(320, 660, 0, 60), (324, 664, 0, 64), (322, 662, 0, 62)]
CLEAN = [(80, 170, 570, 30), (90, 174, 574, 34), (82, 172, 572, 32)]


def series_rows(series=SERIES):
    rows = []
    for block in (1, 2, 3):
        rows.append(run(FIRST, *PREBUILT[block - 1], series=series, block=block))
        rows.append(run(SECOND, *CLEAN[block - 1], series=series, block=block))
    return rows


def cells(tex):
    """The cells of every table line that ends a row."""
    return [[cell.strip() for cell in line[:-2].split("&")] for line in tex.splitlines() if line.endswith("\\\\")]


def table_rows(tex):
    return {row[0]: row[1:] for row in cells(tex)[2:]}


class StatisticsTests(unittest.TestCase):
    def test_the_critical_values_are_those_of_the_t_distribution(self):
        for df in list(range(1, 61)) + [100, 1000]:
            with self.subTest(df=df):
                self.assertAlmostEqual(central_mass(report.t_critical(df), df), 0.95, delta=1e-4)

    def test_a_few_published_values(self):
        self.assertEqual([report.t_critical(df) for df in (1, 2, 5, 10, 30)], [12.706, 4.303, 2.571, 2.228, 2.042])

    def test_the_phases_are_the_steps_the_runner_times(self):
        self.assertEqual([key for key, _ in report.PHASES] + ["destroy_s"], [value + "_s" for value in exp.STEPS.values()])
        self.assertEqual(list(report.METRICS[-3:]), ["ready_s", "destroy_s", "total_s"])

    def test_the_degrees_of_freedom_must_be_positive(self):
        with self.assertRaises(ValueError):
            report.t_critical(0)

    def test_three_values_give_the_mean_the_spread_and_the_ci_of_the_mean(self):
        got = report.summarize([10, 12, 14])
        self.assertEqual((got["n"], got["mean"], got["sd"]), (3, 12.0, 2.0))
        self.assertAlmostEqual(got["ci"], 4.303 * 2 / math.sqrt(3), places=9)

    def test_one_value_has_no_spread_and_no_value_has_no_mean(self):
        self.assertEqual(report.summarize([7]), {"n": 1, "mean": 7.0, "sd": None, "ci": None})
        self.assertEqual(report.summarize([]), {"n": 0, "mean": None, "sd": None, "ci": None})

    def test_the_axis_ends_on_a_round_step_past_the_data_with_at_most_eight_steps(self):
        self.assertEqual(report.nice_axis(1060.9), (1200, 200))
        self.assertEqual(report.nice_axis(95), (100, 20))
        self.assertEqual(report.nice_axis(0), (10, 10))
        self.assertEqual(report.nice_axis(1200), (1200, 200))


class ReadRowsTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def write(self, text):
        path = self.dir / "results.jsonl"
        path.write_text(text, encoding="utf-8")
        return path

    def test_blank_lines_are_skipped(self):
        path = self.write('{"profile": "clean"}\n\n  \n{"profile": "prebuilt"}\n')
        self.assertEqual([row["profile"] for row in report.read_rows(path)], ["clean", "prebuilt"])

    def test_a_line_that_is_not_json_is_named_by_its_number(self):
        with self.assertRaises(report.ReportError) as caught:
            report.read_rows(self.write('{"profile": "clean"}\nnot json\n'))
        self.assertTrue("line 2" in str(caught.exception), "names the line")

    def test_a_line_that_is_not_an_object_is_refused(self):
        with self.assertRaises(report.ReportError) as caught:
            report.read_rows(self.write("[1, 2]\n"))
        self.assertTrue("line 1" in str(caught.exception), "names the line")

    def test_a_missing_file_is_a_report_error(self):
        with self.assertRaises(report.ReportError):
            report.read_rows(self.dir / "absent.jsonl")


class AnalyseTests(unittest.TestCase):
    def test_only_successful_runs_with_every_timing_are_used_and_the_others_are_counted(self):
        rows = [run(FIRST, 1, 2, 3, 4), run(FIRST, 1, 2, 3, 4, conclusion="failure"), unread(FIRST), run(SECOND, 5, 6, 7, 8)]
        result = report.analyse(rows, FIRST, SECOND)
        self.assertEqual(result["counts"][FIRST], {"runs": 3, "usable": 1, "failed": 1, "unread": 1})
        self.assertEqual(result["counts"][SECOND], {"runs": 1, "usable": 1, "failed": 0, "unread": 0})
        self.assertEqual(result["stats"][FIRST]["ready_s"]["n"], 1)

    def test_rows_of_other_profiles_are_counted_apart(self):
        result = report.analyse([run("other", 1, 2, 3, 4), run(FIRST, 1, 2, 3, 4)], FIRST, SECOND)
        self.assertEqual(result["ignored"], 1)

    def test_the_values_of_every_usable_run_are_kept_in_file_order(self):
        result = report.analyse(series_rows(), FIRST, SECOND)
        self.assertEqual(result["values"][FIRST]["ready_s"], [1040, 1052, 1046])
        self.assertEqual(result["values"][SECOND]["fetch_s"], [80, 90, 82])

    def test_a_row_whose_ready_time_is_not_the_sum_of_its_phases_is_refused(self):
        bad = run(FIRST, 1, 2, 3, 4)
        bad["ready_s"] += 1
        with self.assertRaises(report.ReportError) as caught:
            report.analyse([bad], FIRST, SECOND)
        self.assertTrue("run %d" % bad["run_id"] in str(caught.exception), "names the run")

    def test_the_two_profiles_must_differ(self):
        with self.assertRaises(report.ReportError):
            report.analyse([], FIRST, FIRST)

    def test_the_difference_pairs_the_two_runs_of_a_block(self):
        result = report.analyse(series_rows(), FIRST, SECOND)
        self.assertEqual(result["pairs"]["n"], 3)
        fetch = result["pairs"]["stats"]["fetch_s"]
        self.assertEqual((fetch["n"], fetch["mean"]), (3, 238.0))
        self.assertAlmostEqual(fetch["ci"], 4.303 * 2, places=3)
        self.assertEqual(result["pairs"]["stats"]["provision_s"]["mean"], -572.0)

    def test_a_block_with_one_profile_gives_no_pair_but_its_run_still_counts(self):
        result = report.analyse(series_rows()[:-1], FIRST, SECOND)
        self.assertEqual(result["pairs"]["n"], 2)
        self.assertEqual(result["stats"][FIRST]["ready_s"]["n"], 3)
        self.assertEqual(result["stats"][SECOND]["ready_s"]["n"], 2)

    def test_runs_of_different_series_are_not_paired_even_with_the_same_block_number(self):
        rows = [row for row in series_rows("S1") if row["profile"] == FIRST] + [row for row in series_rows("S2") if row["profile"] == SECOND]
        self.assertEqual(report.analyse(rows, FIRST, SECOND)["pairs"]["n"], 0)

    def test_rows_without_a_block_give_no_pairs(self):
        result = report.analyse([run(FIRST, 1, 2, 3, 4), run(SECOND, 5, 6, 7, 8)], FIRST, SECOND)
        self.assertEqual(result["pairs"]["n"], 0)
        self.assertEqual(result["pairs"]["stats"]["ready_s"]["n"], 0)

    def test_two_usable_runs_of_one_profile_in_a_block_are_refused(self):
        rows = series_rows() + [run(FIRST, 1, 2, 3, 4, series=SERIES, block=1)]
        with self.assertRaises(report.ReportError) as caught:
            report.analyse(rows, FIRST, SECOND)
        self.assertTrue("block 1" in str(caught.exception), "names the block")


class LatexTests(unittest.TestCase):
    def setUp(self):
        self.result = report.analyse(series_rows(), FIRST, SECOND)

    def test_the_table_uses_booktabs_rules_and_leaves_the_caption_to_the_author(self):
        tex = report.latex_table(self.result)
        for wanted in (r"\begin{tabular}", r"\toprule", r"\midrule", r"\bottomrule", r"\end{tabular}"):
            self.assertTrue(wanted in tex, wanted)
        for prose in (r"\caption", r"\label", r"\begin{table"):
            self.assertFalse(prose in tex, prose)

    def test_the_rows_are_the_phases_then_ready_destroy_and_total(self):
        labels = [row[0] for row in cells(report.latex_table(self.result))]
        self.assertEqual(labels, ["", "", "Fetch images", "Apply Terraform", "Provision the target node", "Wait for readiness", "Ready", "Destroy", "Total"])

    def test_the_header_names_the_profiles_the_counts_and_the_sign_of_the_difference(self):
        header = cells(report.latex_table(self.result))[:2]
        self.assertEqual(header[0], ["", r"\textbf{Prebuilt image}", r"\textbf{Clean image}", r"\textbf{prebuilt $-$ clean}"])
        self.assertEqual(header[1], ["", "$n = 3$", "$n = 3$", "$n = 3$ pairs"])

    def test_cells_hold_the_mean_and_the_ci_and_the_difference_has_a_sign(self):
        rows = table_rows(report.latex_table(self.result))
        self.assertEqual(rows["Fetch images"], [r"$322.0 \pm 5.0$", r"$84.0 \pm 13.1$", r"$+238.0 \pm 8.6$"])
        self.assertEqual(rows["Apply Terraform"], [r"$662.0 \pm 5.0$", r"$172.0 \pm 5.0$", r"$+490.0 \pm 0.0$"])
        self.assertEqual(rows["Provision the target node"], [r"$0.0 \pm 0.0$", r"$572.0 \pm 5.0$", r"$-572.0 \pm 5.0$"])
        self.assertEqual(rows["Ready"], [r"$1046.0 \pm 14.9$", r"$860.0 \pm 27.7$", r"$+186.0 \pm 13.1$"])
        self.assertEqual(rows["Destroy"], [r"$10.0 \pm 0.0$", r"$10.0 \pm 0.0$", r"$0.0 \pm 0.0$"])

    def test_a_difference_that_rounds_to_zero_has_no_sign(self):
        rows = []
        for block in range(1, 26):
            rows.append(run(FIRST, 100, 1, 1, 1, series=SERIES, block=block))
            rows.append(run(SECOND, 101 if block == 1 else 100, 1, 1, 1, series=SERIES, block=block))
        # The differences are -1 once and 0 24 times: mean -0.04 and CI 0.08.
        tex = report.latex_table(report.analyse(rows, FIRST, SECOND))
        self.assertEqual(table_rows(tex)["Fetch images"][2], r"$0.0 \pm 0.1$")

    def test_a_decimal_comma_replaces_the_point_as_in_the_manuscript(self):
        rows = table_rows(report.latex_table(self.result, decimal_comma=True))
        self.assertEqual(rows["Fetch images"], [r"$322{,}0 \pm 5{,}0$", r"$84{,}0 \pm 13{,}1$", r"$+238{,}0 \pm 8{,}6$"])

    def test_a_single_run_shows_its_value_and_no_ci(self):
        result = report.analyse([run(FIRST, 1, 2, 3, 4), run(SECOND, 5, 6, 7, 8)], FIRST, SECOND)
        tex = report.latex_table(result)
        self.assertEqual(table_rows(tex)["Fetch images"], ["$1$", "$5$", "--"])
        self.assertEqual(cells(tex)[1], ["", "$n = 1$", "$n = 1$", "$n = 0$ pairs"])

    def test_a_profile_without_usable_runs_shows_dashes(self):
        result = report.analyse([run(FIRST, 1, 2, 3, 4)], FIRST, SECOND)
        self.assertEqual(table_rows(report.latex_table(result))["Ready"], ["$10$", "--", "--"])

    def test_profile_names_are_escaped_for_latex(self):
        tex = report.latex_table(report.analyse([], "a_b", "c&d"))
        self.assertTrue(r"\textbf{a\_b}" in tex and r"\textbf{c\&d}" in tex, "escaped")


class FigureTests(unittest.TestCase):
    def setUp(self):
        self.result = report.analyse(series_rows(), FIRST, SECOND)
        self.root = ET.fromstring(report.svg_figure(self.result).encode("utf-8"))

    def find(self, tag, **attributes):
        return [element for element in self.root.iter(NS + tag) if all(element.get(key.replace("_", "-")) == value for key, value in attributes.items())]

    def segments(self, profile):
        return [element for element in self.find("rect", data_profile=profile) if element.get("class") == "segment"]

    def scale_and_origin(self):
        first = self.segments(FIRST)[0]
        return float(first.get("width")) / float(first.get("data-mean-s")), float(first.get("x"))

    def test_it_is_a_well_formed_svg_with_a_title_and_a_description(self):
        self.assertEqual(self.root.tag, NS + "svg")
        self.assertTrue(self.root.find(NS + "title") is not None, "title")
        self.assertTrue(self.root.find(NS + "desc") is not None, "description")

    def test_each_profile_has_one_segment_per_phase_in_order(self):
        for profile in (FIRST, SECOND):
            self.assertEqual([segment.get("data-phase") for segment in self.segments(profile)], PHASE_KEYS)

    def test_the_segments_follow_one_scale_and_stack_without_gaps(self):
        scale, origin = self.scale_and_origin()
        for profile in (FIRST, SECOND):
            position = origin
            for segment in self.segments(profile):
                self.assertAlmostEqual(float(segment.get("x")), position, delta=0.05)
                width = float(segment.get("width"))
                self.assertAlmostEqual(width, float(segment.get("data-mean-s")) * scale, delta=0.05)
                position += width

    def test_wide_segments_carry_their_mean_in_seconds_and_narrow_ones_stay_blank(self):
        values = {(text.get("data-profile"), text.get("data-phase")): text.text for text in self.find("text") if text.get("class") == "segment-value"}
        self.assertEqual(values[(FIRST, "fetch_s")], "322")
        self.assertEqual(values[(SECOND, "provision_s")], "572")
        self.assertFalse((FIRST, "provision_s") in values, "a zero-width segment has no label")
        self.assertFalse((SECOND, "gate_s") in values, "a 32 s segment is too narrow for a label")

    def test_every_usable_run_is_a_dot_at_its_ready_time(self):
        scale, origin = self.scale_and_origin()
        dots = [dot for dot in self.find("circle") if dot.get("class") == "run"]
        self.assertEqual(sorted((dot.get("data-profile"), float(dot.get("data-ready-s"))) for dot in dots),
                         [(SECOND, 850.0), (SECOND, 858.0), (SECOND, 872.0), (FIRST, 1040.0), (FIRST, 1046.0), (FIRST, 1052.0)])
        for dot in dots:
            self.assertAlmostEqual(float(dot.get("cx")), origin + float(dot.get("data-ready-s")) * scale, delta=0.05)

    def test_the_mean_ready_time_sits_at_the_end_of_the_stack_with_its_ci_whisker(self):
        scale, origin = self.scale_and_origin()
        for profile, ready, ci in ((FIRST, 1046.0, 14.9), (SECOND, 860.0, 27.7)):
            marker = [element for element in self.find("polygon", data_profile=profile) if element.get("class") == "mean"]
            self.assertEqual(len(marker), 1)
            xs = [float(point.split(",")[0]) for point in marker[0].get("points").split()]
            self.assertAlmostEqual((min(xs) + max(xs)) / 2, origin + ready * scale, delta=0.05)
            whisker = [element for element in self.find("line", data_profile=profile) if element.get("class") == "ci"]
            self.assertEqual(len(whisker), 1)
            self.assertEqual(whisker[0].get("data-ci-s"), "%.1f" % ci)
            self.assertAlmostEqual(float(whisker[0].get("x2")) - float(whisker[0].get("x1")), 2 * ci * scale, delta=0.1)

    def test_each_profile_labels_its_row_of_dots_and_its_row_of_mean_and_ci(self):
        labels = [text.text for text in self.find("text") if text.get("class") == "strip-label"]
        self.assertEqual(labels, ["runs", "mean, 95 % CI"] * 2)

    def test_the_dots_and_the_mean_are_on_separate_rows_under_the_bar(self):
        bar = self.segments(FIRST)[0]
        bottom = float(bar.get("y")) + float(bar.get("height"))
        dots = [float(dot.get("cy")) for dot in self.find("circle", data_profile=FIRST)]
        marker = [float(point.split(",")[1]) for point in self.find("polygon", data_profile=FIRST)[0].get("points").split()]
        self.assertTrue(min(dots) > bottom, "dots start under the bar")
        self.assertTrue(min(marker) > max(dots) + 3.5, "the mean row is clear of the dots")

    def test_the_axis_reaches_past_the_longest_run_and_its_whisker(self):
        axis = self.find("g", id="axis")[0]
        top, step = float(axis.get("data-max-s")), float(axis.get("data-step-s"))
        self.assertTrue(top >= 1046 + 14.9 and top >= 1052, "covers the data")
        self.assertEqual(len([text for text in self.find("text") if text.get("class") == "tick"]), int(top / step) + 1)

    def test_the_axis_also_covers_the_upper_end_of_the_whisker(self):
        # The ready times 1000, 1190 and 1190 end before 1200, but their mean (1126.7) plus its CI (272.5) does not.
        rows = [run(FIRST, 1000, 0, 0, 0), run(FIRST, 1190, 0, 0, 0), run(FIRST, 1190, 0, 0, 0), run(SECOND, 5, 6, 7, 8)]
        root = ET.fromstring(report.svg_figure(report.analyse(rows, FIRST, SECOND)).encode("utf-8"))
        axis = [group for group in root.iter(NS + "g") if group.get("id") == "axis"][0]
        ready = report.summarize([1000, 1190, 1190])
        self.assertTrue(float(axis.get("data-max-s")) >= ready["mean"] + ready["ci"], "the axis covers the whisker")

    def test_a_single_run_has_a_dot_and_no_whisker(self):
        result = report.analyse([run(FIRST, 1, 2, 3, 4), run(SECOND, 5, 6, 7, 8)], FIRST, SECOND)
        root = ET.fromstring(report.svg_figure(result).encode("utf-8"))
        self.assertEqual([line for line in root.iter(NS + "line") if line.get("class") == "ci"], [])
        self.assertEqual(len([dot for dot in root.iter(NS + "circle") if dot.get("class") == "run"]), 2)

    def test_the_figure_needs_a_usable_run_of_each_profile(self):
        with self.assertRaises(report.ReportError) as caught:
            report.svg_figure(report.analyse([run(FIRST, 1, 2, 3, 4)], FIRST, SECOND))
        self.assertTrue(SECOND in str(caught.exception), "names the profile")

    def test_profile_names_are_escaped_in_the_svg(self):
        result = report.analyse([run("a<b", 1, 2, 3, 4), run("c&d", 5, 6, 7, 8)], "a<b", "c&d")
        root = ET.fromstring(report.svg_figure(result).encode("utf-8"))
        self.assertTrue(any(text.text == "a<b" for text in root.iter(NS + "text")), "the name survives the round trip")


class SummaryTests(unittest.TestCase):
    def test_the_summary_gives_the_counts_and_one_line_per_metric(self):
        text = report.text_summary(report.analyse(series_rows() + [run(FIRST, 1, 2, 3, 4, conclusion="failure")], FIRST, SECOND))
        self.assertTrue("prebuilt: 4 runs, 3 usable, 1 failed, 0 unread" in text, "counts of the first profile")
        self.assertTrue("clean: 3 runs, 3 usable, 0 failed, 0 unread" in text, "counts of the second profile")
        self.assertTrue("Fetch images" in text and "322.0 +/- 5.0" in text and "+238.0 +/- 8.6" in text, "a metric line")
        self.assertTrue(all(ord(char) < 128 for char in text), "ASCII only")


class MainTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.results = self.dir / "results.jsonl"
        self.results.write_text("".join(json.dumps(row) + "\n" for row in series_rows()), encoding="utf-8")

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main([str(self.results), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_it_prints_the_summary_and_writes_nothing_unless_asked(self):
        code, out, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertTrue("prebuilt: 3 runs, 3 usable, 0 failed, 0 unread" in out, "counts")
        self.assertEqual(list(self.dir.iterdir()), [self.results])

    def test_it_writes_the_table_and_the_figure_where_asked(self):
        table, figure = self.dir / "table.tex", self.dir / "figure.svg"
        code, out, err = self.run_main("--table", str(table), "--figure", str(figure))
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(table.read_text(encoding="utf-8").count(r"\\") == 9, "nine table rows")
        ET.fromstring(figure.read_bytes())

    def test_the_decimal_comma_option_reaches_the_table(self):
        table = self.dir / "table.tex"
        self.run_main("--table", str(table), "--decimal-comma")
        self.assertTrue("322{,}0" in table.read_text(encoding="utf-8"), "comma")

    def test_the_comparison_can_name_the_profiles_in_the_other_order(self):
        table = self.dir / "table.tex"
        self.run_main("--table", str(table), "--compare", SECOND, FIRST)
        self.assertEqual(cells(table.read_text(encoding="utf-8"))[0][1:], [r"\textbf{Clean image}", r"\textbf{Prebuilt image}", r"\textbf{clean $-$ prebuilt}"])

    def test_a_missing_results_file_stops_with_one_line_and_exit_2(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main([str(self.dir / "absent.jsonl")])
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertTrue(err.getvalue().startswith("report stopped: ") and err.getvalue().count("\n") == 1, "one line")

    def test_nothing_is_written_when_the_figure_cannot_be_drawn(self):
        self.results.write_text(json.dumps(run(FIRST, 1, 2, 3, 4)) + "\n", encoding="utf-8")
        table, figure = self.dir / "table.tex", self.dir / "figure.svg"
        code, out, err = self.run_main("--table", str(table), "--figure", str(figure))
        self.assertEqual(code, 2)
        self.assertFalse(table.exists() or figure.exists(), "no partial output")

    def test_an_unwritable_output_path_stops_with_exit_2(self):
        code, out, err = self.run_main("--table", str(self.dir / "absent-directory" / "table.tex"))
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("report stopped: cannot write "), "names the problem")


if __name__ == "__main__":
    unittest.main()
