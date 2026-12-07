"""Summarize the rows of scripts.odim_chain: the mean and the 95 % CI (Student's t) of every time over the usable chains.

A chain is usable when both runs succeeded, the evidence matched (``evidence`` is ``ok``) and the row carries every time
below. Each chain gives all its times together, so the total is measured chain by chain: its CI comes from the totals of
the chains, not from the CIs of the two pipelines. The report only reads the results file and writes the files it is asked for.
"""
import argparse
from pathlib import Path
import sys

from .odim_report import ReportError, read_rows, summarize

TOTALS = (("p1_job_s", "P1 job"), ("p2_job_s", "P2 job"), ("sum_jobs_s", "P1 job + P2 job"), ("wall_s", "Request to the end of P2"), ("ns_ready_wall_s", "Request to NS ready"))
P1_PHASES = (("fetch_s", "Fetch images"), ("apply_s", "Apply Terraform"), ("provision_s", "Provision the target node"), ("gate_s", "Wait for Kubernetes readiness"), ("handover_s", "Hand over to the core"))
P2_PHASES = (("p2_gate_s", "Wait for Kubernetes readiness"), ("p2_setup_s", "OSM token, descriptors, VIM, kubeconfig"), ("p2_register_s", "Register the cluster"),
             ("p2_create_s", "Create the network service"), ("p2_monitor_s", "Monitor NS readiness"))
GROUPS = (("Totals", TOTALS), ("P1 steps", P1_PHASES), ("P2 steps", P2_PHASES))
METRICS = tuple(key for _, rows in GROUPS for key, _ in rows)
_TEX = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def analyse(rows):
    counts = {"rows": 0, "usable": 0, "failed": 0, "unverified": 0, "unread": 0}
    values = {key: [] for key in METRICS}
    commits = {"p1_sha": set(), "p2_sha": set()}
    for row in rows:
        counts["rows"] += 1
        if row.get("conclusion") != "success":
            counts["failed"] += 1
        elif row.get("evidence") != "ok":
            counts["unverified"] += 1
        elif not all(_is_number(row.get(key)) for key in METRICS):
            counts["unread"] += 1
        else:
            counts["usable"] += 1
            for key in METRICS:
                values[key].append(row[key])
            for key in commits:
                commits[key].add(str(row.get(key)))
    if counts["usable"] == 0:
        raise ReportError("no usable chain in %d rows" % counts["rows"])
    return {"counts": counts, "values": values, "stats": {key: summarize(values[key]) for key in METRICS}, "commits": {key: sorted(found) for key, found in commits.items()}}


def _fixed(value):
    text = "%.1f" % value
    return "0.0" if text == "-0.0" else text


def _figures(summary):
    return _fixed(summary["mean"]), (None if summary["ci"] is None else _fixed(summary["ci"]))


def text_summary(result):
    counts = result["counts"]
    lines = ["chains: %d rows, %d usable, %d failed, %d unverified, %d unread" % (counts["rows"], counts["usable"], counts["failed"], counts["unverified"], counts["unread"])]
    for key, label in (("p1_sha", "P1"), ("p2_sha", "P2")):
        found = result["commits"][key]
        lines.append("%s commit%s: %s%s" % (label, "" if len(found) == 1 else "s", ", ".join(sha[:12] for sha in found), "" if len(found) == 1 else "  (WARNING: more than one commit was under test)"))
    table = [["seconds", "mean", "95 % CI +/-"]]
    for _, rows in GROUPS:
        for key, label in rows:
            mean, ci = _figures(result["stats"][key])
            table.append([label, mean, ci or "-"])
    widths = [max(len(line[index]) for line in table) for index in range(3)]
    lines += [line[0].ljust(widths[0]) + "  " + line[1].rjust(widths[1]) + "  " + line[2].rjust(widths[2]) for line in table]
    return "\n".join(lines) + "\n"


def latex_table(result, decimal_comma=False):
    """A tabular only: the caption, the label and the language of the text around it are the author's."""
    lines = ["%% scripts.odim_chain_report: seconds; mean and 95 %% CI of Student's t over %d chains" % result["counts"]["usable"],
             "\\begin{tabular}{@{}lcc@{}}", "\\toprule", " & \\textbf{Mean (s)} & \\textbf{95 \\%% CI ($\\pm$ s)} \\\\", "\\midrule"]
    for index, (_, rows) in enumerate(GROUPS):
        if index:
            lines.append("\\midrule")
        for key, label in rows:
            mean, ci = _figures(result["stats"][key])
            cells = [mean, ci or "--"]
            if decimal_comma:
                cells = [cell.replace(".", "{,}") for cell in cells]
            lines.append("%s & %s \\\\" % ("".join(_TEX.get(char, char) for char in label), " & ".join(cells)))
    lines += ["\\bottomrule", "\\end{tabular}"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Summarize the result rows of scripts.odim_chain")
    parser.add_argument("results", help="the JSON lines file that scripts.odim_chain --results wrote")
    parser.add_argument("--table", help="write the LaTeX tabular to this file")
    parser.add_argument("--decimal-comma", action="store_true", help="write 1{,}5 instead of 1.5 in the table")
    args = parser.parse_args(argv)
    try:
        result = analyse(read_rows(args.results))
        if args.table:
            try:
                Path(args.table).write_text(latex_table(result, args.decimal_comma), encoding="utf-8")
            except OSError as error:
                raise ReportError("cannot write %s: %s" % (args.table, error.strerror or error)) from error
    except ReportError as error:
        print("report stopped: %s" % error, file=sys.stderr)
        return 2
    print(text_summary(result), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
