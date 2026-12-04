"""Summarize the result rows of the experiment runner for two image profiles.

It reads the JSON lines that scripts.odim_experiment appends with --results and uses the successful runs that carry
every timing. It gives the mean and the 95 % confidence interval (Student's t) of each phase per profile, the paired
difference per block, a LaTeX tabular and an SVG figure. It only reads the results file and writes the files it is
asked for.
"""
import argparse
import json
import math
from pathlib import Path
import statistics
import sys
from xml.sax.saxutils import escape, quoteattr

PHASES = (("fetch_s", "Fetch images"), ("apply_s", "Apply Terraform"), ("provision_s", "Provision the target node"), ("gate_s", "Wait for readiness"))
ROWS = PHASES + (("ready_s", "Ready"), ("destroy_s", "Destroy"), ("total_s", "Total"))
METRICS = tuple(key for key, _ in ROWS)
LABELS = {"prebuilt": "Prebuilt image", "clean": "Clean image"}
DEFAULT_PROFILES = ["prebuilt", "clean"]

# Two-sided 95 % critical values of Student's t for 1 to 30 degrees of freedom; beyond that, a series in 1/df.
T_CRITICAL = (12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
              2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042)
Z_CRITICAL = 1.959964
AXIS_STEPS = (10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000, 10000)

WIDTH, LEFT, RIGHT, TOP, ROW_PITCH, BAR_HEIGHT, LABEL_MIN = 900, 170, 30, 80, 110, 34, 40
COLORS = {"fetch_s": "#56B4E9", "apply_s": "#E69F00", "provision_s": "#009E73", "gate_s": "#CC79A7"}
INK, MUTED, GRID = "#1f2937", "#4b5563", "#e5e7eb"

_TEX = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


class ReportError(Exception):
    pass


def t_critical(df):
    if df < 1:
        raise ValueError("the degrees of freedom must be at least 1")
    if df <= len(T_CRITICAL):
        return T_CRITICAL[df - 1]
    z = Z_CRITICAL
    return z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)


def summarize(values):
    count = len(values)
    if count == 0:
        return {"n": 0, "mean": None, "sd": None, "ci": None}
    mean = statistics.fmean(values)
    if count == 1:
        return {"n": 1, "mean": mean, "sd": None, "ci": None}
    spread = statistics.stdev(values)
    return {"n": count, "mean": mean, "sd": spread, "ci": t_critical(count - 1) * spread / math.sqrt(count)}


def nice_axis(top):
    """The end of the axis and the distance between its ticks: a round step with at most eight of them."""
    top = max(top, 1)
    for step in AXIS_STEPS:
        if math.ceil(top / step) <= 8:
            return math.ceil(top / step) * step, step
    step = AXIS_STEPS[-1]
    return math.ceil(top / step) * step, step


def read_rows(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ReportError("cannot read %s: %s" % (path, getattr(error, "strerror", None) or error)) from error
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise ReportError("%s line %d is not valid JSON" % (path, number)) from None
        if not isinstance(row, dict):
            raise ReportError("%s line %d is not a JSON object" % (path, number))
        rows.append(row)
    return rows


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_ready(row):
    if abs(row["ready_s"] - sum(row[key] for key, _ in PHASES)) > 1e-6:
        raise ReportError("run %s: ready_s is not fetch + apply + provision + gate" % row.get("run_id"))


def analyse(rows, first, second):
    if first == second:
        raise ReportError("compare two different profiles")
    names = (first, second)
    counts = {name: {"runs": 0, "usable": 0, "failed": 0, "unread": 0} for name in names}
    values = {name: {key: [] for key in METRICS} for name in names}
    blocks = {name: {} for name in names}
    ignored = 0
    for row in rows:
        name = row.get("profile")
        if name not in counts:
            ignored += 1
            continue
        counts[name]["runs"] += 1
        if row.get("conclusion") != "success":
            counts[name]["failed"] += 1
        elif not all(_is_number(row.get(key)) for key in METRICS):
            counts[name]["unread"] += 1
        else:
            _check_ready(row)
            counts[name]["usable"] += 1
            for key in METRICS:
                values[name][key].append(row[key])
            series, block = row.get("series"), row.get("block")
            if isinstance(series, str) and isinstance(block, int):
                if (series, block) in blocks[name]:
                    raise ReportError("two usable runs of %s share block %d of series %s" % (name, block, series))
                blocks[name][(series, block)] = row
    paired = sorted(set(blocks[first]) & set(blocks[second]))
    differences = {key: [blocks[first][pair][key] - blocks[second][pair][key] for pair in paired] for key in METRICS}
    return {"profiles": names, "counts": counts, "ignored": ignored, "values": values,
            "stats": {name: {key: summarize(values[name][key]) for key in METRICS} for name in names},
            "pairs": {"n": len(paired), "stats": {key: summarize(differences[key]) for key in METRICS}}}


def _tex(text):
    return "".join(_TEX.get(char, char) for char in text)


def _fixed(value):
    text = "%.1f" % value
    return "0.0" if text == "-0.0" else text


def _figures(summary, signed):
    """The mean and the CI of a summary as text (None for what a single run or no run cannot give)."""
    if summary["n"] == 0:
        return None, None
    mean = summary["mean"]
    text = "%d" % mean if summary["n"] == 1 and float(mean).is_integer() else _fixed(mean)
    if signed and float(text) > 0:
        text = "+" + text
    return text, (None if summary["n"] == 1 else _fixed(summary["ci"]))


def _cell(summary, comma=False, signed=False):
    mean, ci = _figures(summary, signed)
    if mean is None:
        return "--"
    if comma:
        mean, ci = mean.replace(".", "{,}"), ci and ci.replace(".", "{,}")
    return "$%s$" % mean if ci is None else "$%s \\pm %s$" % (mean, ci)


def _plain(summary, signed=False):
    mean, ci = _figures(summary, signed)
    if mean is None:
        return "-"
    return mean if ci is None else "%s +/- %s" % (mean, ci)


def latex_table(result, decimal_comma=False):
    """A tabular only: the caption, the label and the language of the text around it are the author's."""
    first, second = result["profiles"]
    pairs = result["pairs"]
    lines = ["%% scripts.odim_report: seconds; mean and 95 %% CI of Student's t; the difference is %s - %s, paired by block" % (first, second),
             "\\begin{tabular}{@{}lccc@{}}",
             "\\toprule",
             " & \\textbf{%s} & \\textbf{%s} & \\textbf{%s $-$ %s} \\\\" % (_tex(LABELS.get(first, first)), _tex(LABELS.get(second, second)), _tex(first), _tex(second)),
             " & $n = %d$ & $n = %d$ & $n = %d$ pairs \\\\" % (result["counts"][first]["usable"], result["counts"][second]["usable"], pairs["n"]),
             "\\midrule"]
    for key, label in ROWS:
        if key == "ready_s":
            lines.append("\\midrule")
        row = [_cell(result["stats"][first][key], decimal_comma), _cell(result["stats"][second][key], decimal_comma), _cell(pairs["stats"][key], decimal_comma, signed=True)]
        lines.append("%s & %s \\\\" % (label, " & ".join(row)))
    lines += ["\\bottomrule", "\\end{tabular}"]
    return "\n".join(lines) + "\n"


def text_summary(result):
    first, second = result["profiles"]
    lines = []
    for name in result["profiles"]:
        counts = result["counts"][name]
        lines.append("%s: %d runs, %d usable, %d failed, %d unread" % (name, counts["runs"], counts["usable"], counts["failed"], counts["unread"]))
    if result["ignored"]:
        lines.append("%d rows of other profiles ignored" % result["ignored"])
    table = [["", first, second, "%s - %s (%d pairs)" % (first, second, result["pairs"]["n"])]]
    for key, label in ROWS:
        table.append([label, _plain(result["stats"][first][key]), _plain(result["stats"][second][key]), _plain(result["pairs"]["stats"][key], signed=True)])
    widths = [max(len(line[index]) for line in table) for index in range(4)]
    lines += ["  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in table]
    lines.append("seconds; mean +/- 95 % CI of Student's t; ready = fetch + apply + provision + gate")
    return "\n".join(lines) + "\n"


def _tag(name, text=None, **attributes):
    pairs = " ".join("%s=%s" % (key.rstrip("_").replace("_", "-"), quoteattr(str(value))) for key, value in attributes.items())
    if text is None:
        return "<%s %s/>" % (name, pairs)
    return "<%s %s>%s</%s>" % (name, pairs, escape(text), name)


def svg_figure(result):
    """Stacked bars of the mean seconds of each phase, then, under each bar, a dot per run and the mean ready time with its CI."""
    names = result["profiles"]
    for name in names:
        if not result["counts"][name]["usable"]:
            raise ReportError("no usable run of %s to draw" % name)
    reach = 0
    for name in names:
        ready = result["stats"][name]["ready_s"]
        reach = max(reach, max(result["values"][name]["ready_s"]), ready["mean"] + (ready["ci"] or 0))
    top, step = nice_axis(reach)
    plot_width = WIDTH - LEFT - RIGHT
    scale = plot_width / top
    axis_y = TOP + ROW_PITCH * len(names) - 8
    height = axis_y + 92

    def x(seconds):
        return LEFT + seconds * scale

    def fmt(value):
        return "%.2f" % value

    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d" role="img" aria-labelledby="title desc" font-family="DejaVu Sans, Arial, sans-serif" font-size="13" fill="%s">'
           % (WIDTH, height, WIDTH, height, INK),
           _tag("title", "Time to a ready Kubernetes cluster by image profile", id="title"),
           _tag("desc", "Stacked bars give the mean seconds of each phase. Dots give the ready time of each run. The diamond and the whisker give the mean ready time and its 95 % confidence interval.", id="desc"),
           _tag("rect", width=WIDTH, height=height, fill="#ffffff")]
    for tick in range(0, top + 1, step):
        out.append(_tag("line", class_="grid", x1=fmt(x(tick)), x2=fmt(x(tick)), y1=TOP - 6, y2=fmt(axis_y), stroke=GRID))
    cursor = LEFT
    for key, label in PHASES:
        out.append(_tag("rect", x=fmt(cursor), y=18, width=14, height=14, fill=COLORS[key]))
        out.append(_tag("text", label, x=fmt(cursor + 20), y=30))
        cursor += 20 + 7.6 * len(label) + 26
    for index, name in enumerate(names):
        row_y = TOP + ROW_PITCH * index
        stats = result["stats"][name]
        out.append(_tag("text", LABELS.get(name, name), class_="row-label", x=LEFT - 14, y=fmt(row_y + 16), text_anchor="end", font_size=14))
        out.append(_tag("text", "n = %d" % result["counts"][name]["usable"], class_="row-n", x=LEFT - 14, y=fmt(row_y + 34), text_anchor="end", font_size=12, fill=MUTED))
        position = LEFT
        for key, _ in PHASES:
            mean = stats[key]["mean"]
            width = mean * scale
            out.append(_tag("rect", class_="segment", data_profile=name, data_phase=key, data_mean_s="%.1f" % mean, x=fmt(position), y=fmt(row_y), width=fmt(width), height=BAR_HEIGHT, fill=COLORS[key]))
            if width >= LABEL_MIN:
                out.append(_tag("text", "%d" % round(mean), class_="segment-value", data_profile=name, data_phase=key, x=fmt(position + width / 2), y=fmt(row_y + BAR_HEIGHT / 2 + 5), text_anchor="middle"))
            position += width
        dots_y = row_y + BAR_HEIGHT + 18
        strip_y = dots_y + 22
        out.append(_tag("line", class_="strip", x1=fmt(x(0)), x2=fmt(x(top)), y1=fmt(dots_y), y2=fmt(dots_y), stroke=GRID))
        out.append(_tag("text", "runs", class_="strip-label", x=LEFT - 14, y=fmt(dots_y + 4), text_anchor="end", font_size=11, fill=MUTED))
        out.append(_tag("text", "mean, 95 % CI", class_="strip-label", x=LEFT - 14, y=fmt(strip_y + 4), text_anchor="end", font_size=11, fill=MUTED))
        ready = stats["ready_s"]
        if ready["n"] > 1:
            low, high = x(ready["mean"] - ready["ci"]), x(ready["mean"] + ready["ci"])
            out.append(_tag("line", class_="ci", data_profile=name, data_ci_s="%.1f" % ready["ci"], x1=fmt(low), x2=fmt(high), y1=fmt(strip_y), y2=fmt(strip_y), stroke=INK, stroke_width=2))
            for edge in (low, high):
                out.append(_tag("line", class_="ci-cap", data_profile=name, x1=fmt(edge), x2=fmt(edge), y1=fmt(strip_y - 8), y2=fmt(strip_y + 8), stroke=INK, stroke_width=2))
        for dot, value in enumerate(sorted(result["values"][name]["ready_s"])):
            out.append(_tag("circle", class_="run", data_profile=name, data_ready_s="%d" % value, cx=fmt(x(value)), cy=fmt(dots_y + ((dot % 3) - 1) * 4), r=3.5, fill=INK, fill_opacity=0.6))
        centre = x(ready["mean"])
        corners = ((centre - 5, strip_y), (centre, strip_y - 5), (centre + 5, strip_y), (centre, strip_y + 5))
        out.append(_tag("polygon", class_="mean", data_profile=name, data_mean_s="%.1f" % ready["mean"], points=" ".join("%s,%s" % (fmt(px), fmt(py)) for px, py in corners), fill="#ffffff", stroke=INK, stroke_width=2))
    out.append('<g id="axis" data-max-s="%d" data-step-s="%d">' % (top, step))
    out.append(_tag("line", x1=fmt(x(0)), x2=fmt(x(top)), y1=fmt(axis_y), y2=fmt(axis_y), stroke=INK))
    for tick in range(0, top + 1, step):
        out.append(_tag("line", x1=fmt(x(tick)), x2=fmt(x(tick)), y1=fmt(axis_y), y2=fmt(axis_y + 5), stroke=INK))
        out.append(_tag("text", "%d" % tick, class_="tick", x=fmt(x(tick)), y=fmt(axis_y + 21), text_anchor="middle"))
    out.append(_tag("text", "Time to a ready cluster (seconds)", class_="axis-title", x=fmt(LEFT + plot_width / 2), y=fmt(axis_y + 46), text_anchor="middle"))
    out.append("</g>")
    out.append(_tag("text", "Bars: mean seconds of each phase. Dots: one run each. Diamond and whisker: mean and 95 % CI of the ready time.", class_="note", x=LEFT, y=height - 16, font_size=12, fill=MUTED))
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _write(path, text):
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError as error:
        raise ReportError("cannot write %s: %s" % (path, error.strerror or error)) from error


def main(argv=None):
    parser = argparse.ArgumentParser(description="Summarize the result rows of the experiment runner for two image profiles")
    parser.add_argument("results", help="the JSON lines file that scripts.odim_experiment --results appends to")
    parser.add_argument("--compare", nargs=2, metavar=("FIRST", "SECOND"), default=DEFAULT_PROFILES, help="the two profiles; the difference is FIRST - SECOND")
    parser.add_argument("--table", help="write the LaTeX tabular to this file")
    parser.add_argument("--figure", help="write the SVG figure to this file")
    parser.add_argument("--decimal-comma", action="store_true", help="write 1{,}5 instead of 1.5 in the table")
    args = parser.parse_args(argv)
    try:
        result = analyse(read_rows(args.results), *args.compare)
        outputs = []
        if args.table:
            outputs.append((args.table, latex_table(result, args.decimal_comma)))
        if args.figure:
            outputs.append((args.figure, svg_figure(result)))
        for path, text in outputs:
            _write(path, text)
    except ReportError as error:
        print("report stopped: %s" % error, file=sys.stderr)
        return 2
    print(text_summary(result), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
