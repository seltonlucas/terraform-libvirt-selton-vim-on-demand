"""Run P1 and P2 as one chain, repeat it, and return the lab to its initial state after every chain.

One chain is the workflow ``ODIM VIM provisioning`` with ``core=free5gc``: it builds the VM and hands over to
``Deploy functions``, which deploys free5GC through OSM. A row keeps the job and step times of both runs, the wall
clock between them and a check of the evidence the two pipelines upload. ``OSM teardown`` (catalogue included) and
``ODIM VM cleanup`` follow every chain, so each one starts with no VM, no network service, no VIM account and no
descriptors. A teardown or cleanup that does not succeed is tried again after a pause, up to three runs in all. A chain whose P1 or P2 run failed stays as a failed row and the
series goes on after the lab is emptied; it stops after two failed chains in a row, at a chain without a handoff, with a cancelled run or with
evidence that does not match, and at a teardown or cleanup that fails every try, because the lab may need a look. ``--resume`` continues it in the same files.
The rows hold only what GitHub reports about the runs and what the pipelines upload; no token is written anywhere.
"""
import argparse
import base64
import datetime
import json
from pathlib import Path
import sys
import time

from . import odim_experiment as ex, odim_profiles

P1_REPO = "seltonlucas/terraform-libvirt-selton-vim-on-demand"
P2_REPO = "seltonlucas/free5gc-osm"
# The Terraform group: it names the node (cp01) and becomes the OSM VIM account and the cluster registration.
GROUP = "cp"
PARAMS_PATH = "free5gc/free5gc/params.yaml"
# free5GC does not fit on two vCPUs.
VCPUS = 4
HANDOVER_STEP = "Hand over to the core"
NS_STEP = "Monitor NS readiness"
# What P2 does, in groups that do not overlap. The rest of its job (checkout, SSH, evidence upload) belongs to no group.
P2_PHASES = (
    ("gate", ("Wait for Kubernetes readiness",)),
    ("setup", ("Get an OSM token", "Onboard the Helm repository and descriptors", "Register the VIM", "Get the kubeconfig")),
    ("register", ("Register the cluster",)),
    ("create", ("Write the NS config", "Create the network service")),
    ("monitor", (NS_STEP,)),
)
P1_TIMEOUT_S, P2_TIMEOUT_S, HOUSEKEEPING_TIMEOUT_S = 7200, 4800, 3600
# A teardown or a cleanup that does not succeed is run again after a pause, up to three runs in all: the OSM API goes quiet for a few minutes now and then
# (curl exit 28), and two runs 11 s apart both failed once. A chain itself is never run again.
HOUSEKEEPING_TRIES = 3
HOUSEKEEPING_PAUSE_S = 180
# A chain whose P1 or P2 run ended in a plain failure is a result: its row stays, the lab is emptied and the series goes on. Anything else (no handoff,
# a cancelled or timed-out run, evidence that does not match) stops the series, and so does this many failed chains in a row.
RECOVERABLE = ("p1_failure", "p2_failure")
MAX_FAILED_IN_A_ROW = 2
# P2's run is created by P1's handover step, so it exists when P1 ends; this only covers a slow listing.
HANDOFF_ATTEMPTS, HANDOFF_DELAY_S = 24, 5
RUNS = "/repos/%s/actions/runs?event=workflow_dispatch&per_page=30"

parse_time = ex._parse_time
seconds = ex._seconds


def say(text, stream=None):
    print(time.strftime("%H:%M:%S") + " " + text, file=stream or sys.stdout, flush=True)


def dispatch_workflow(api, repo, workflow, ref, inputs):
    # A POST is never repeated: a second one could start a second run.
    status = api.request("POST", "/repos/%s/actions/workflows/%s/dispatches" % (repo, workflow), {"ref": ref, "inputs": inputs})[0]
    if status != 204:
        raise ex.ExperimentError("dispatch of %s answered %d" % (workflow, status))


def run_ids(api, repo):
    return {run["id"] for run in api.json(RUNS % repo)["workflow_runs"]}


def find_named_run(api, repo, name, since, known=frozenset(), attempts=18, delay=5):
    """The newest run called ``name`` that was created after ``since`` and is not in ``known``; None when it never appears."""
    earliest = parse_time(since) - datetime.timedelta(seconds=ex.CLOCK_SKEW_S)
    for attempt in range(attempts):
        runs = api.json(RUNS % repo)["workflow_runs"]
        mine = [run for run in runs if run["name"] == name and run["id"] not in known and parse_time(run["created_at"]) >= earliest]
        if mine:
            return max(mine, key=lambda run: run["created_at"])["id"]
        if attempt + 1 < attempts:
            time.sleep(delay)
    return None


def read_job(api, repo, run_id):
    """The first job of a run: its times and, for every step, the seconds (None for a step that has no times)."""
    job = api.json("/repos/%s/actions/runs/%d/jobs" % (repo, run_id))["jobs"][0]
    steps = []
    for step in job["steps"]:
        began, ended = step.get("started_at"), step.get("completed_at")
        steps.append({"name": step["name"], "conclusion": step.get("conclusion"), "seconds": seconds(began, ended) if began and ended else None, "completed_at": ended})
    return {"started_at": job["started_at"], "completed_at": job["completed_at"], "conclusion": job.get("conclusion"), "seconds": seconds(job["started_at"], job["completed_at"]), "steps": steps}


def phase_seconds(job, names):
    """The seconds of the steps with these names, added up; None when the job was not read or a step is missing or has no times."""
    if not job:
        return None
    by_name = {step["name"]: step["seconds"] for step in job["steps"]}
    if any(by_name.get(name) is None for name in names):
        return None
    return sum(by_name[name] for name in names)


def step_end(job, name):
    for step in (job or {}).get("steps", ()):
        if step["name"] == name:
            return step["completed_at"]
    return None


def _between(start, end):
    return seconds(start, end) if start and end else None


def _steps(job):
    return {step["name"]: step["seconds"] for step in (job or {}).get("steps", ()) if step["seconds"] is not None}


def conclusion_of(p1, p2):
    if p1["run"]["conclusion"] != "success":
        return "p1_" + str(p1["run"]["conclusion"])
    if p2 is None:
        return "no_handoff"
    if p2["run"]["conclusion"] != "success":
        return "p2_" + str(p2["run"]["conclusion"])
    return "success"


def evidence_problem(experiment_id, p1, p2):
    """What is wrong with the evidence of a chain whose two runs succeeded, as one short sentence; None when it all matches."""
    run1, run2 = p1["run"], p2["run"]
    if run1.get("run_attempt") != 1 or run2.get("run_attempt") != 1:
        return "a run was re-run (its attempt is not 1)"
    handoff = p1["dispatch"]
    if not isinstance(handoff, dict) or handoff.get("status") != "accepted" or handoff.get("read_back_verified") is not True or str(handoff.get("workflow_run_id")) != str(run2["id"]):
        return "the handoff record does not show P2 run %d as accepted and read back" % run2["id"]
    for label, document in (("ns-readiness", p2["ns"]), ("cluster-readiness", p2["cluster"])):
        if not isinstance(document, dict):
            return "%s.json could not be read" % label
        if document.get("status") != "ready" or document.get("ready") is not True or document.get("experiment_id") != experiment_id or str(document.get("upstream_run_id")) != str(run1["id"]):
            return "%s.json is not a ready report of this chain" % label
    return None


def make_row(profile, experiment_id, p1, p2):
    """One row. ``p1`` holds what was read of the P1 run (``run``, ``job``, ``timings``, ``dispatch``, ``fetch``), ``p2`` the same for P2
    (``run``, ``job``, ``ns``, ``cluster``) or None when P2 never appeared. None marks a value that could not be read, 0 a step that did not run."""
    run1, timings, job1 = p1["run"], p1["timings"] or {}, p1["job"]
    run2, job2 = (p2 or {}).get("run"), (p2 or {}).get("job")
    fetch = p1["fetch"] if isinstance(p1["fetch"], dict) else {}
    images = fetch.get("images")
    image = images[0] if isinstance(images, list) and images and isinstance(images[0], dict) else {}
    parts = ("fetch", "apply", "provision", "gate")
    ns = (p2 or {}).get("ns")
    row = {"profile": profile, "experiment_id": experiment_id, "conclusion": conclusion_of(p1, p2),
           "p1_run_id": run1["id"], "p1_sha": run1.get("head_sha"), "p1_attempt": run1.get("run_attempt"),
           "p2_run_id": run2["id"] if run2 else None, "p2_sha": run2.get("head_sha") if run2 else None, "p2_attempt": run2.get("run_attempt") if run2 else None,
           "image": image.get("name"), "image_bytes": image.get("bytes"), "fetch_mb_per_s": image.get("mb_per_s"),
           "fetch_s": timings.get("fetch"), "apply_s": timings.get("apply"), "provision_s": timings.get("provision"), "gate_s": timings.get("gate"),
           "p1_ready_s": sum(timings[key] for key in parts) if all(key in timings for key in parts) else None,
           "handover_s": phase_seconds(job1, (HANDOVER_STEP,)), "p1_job_s": timings.get("job")}
    for key, names in P2_PHASES:
        row["p2_%s_s" % key] = phase_seconds(job2, names)
    row["p2_job_s"] = job2["seconds"] if job2 else None
    row["ns_elapsed_s"] = round(ns["elapsed_s"], 1) if isinstance(ns, dict) and isinstance(ns.get("elapsed_s"), (int, float)) else None
    row["sum_jobs_s"] = row["p1_job_s"] + row["p2_job_s"] if row["p1_job_s"] is not None and row["p2_job_s"] is not None else None
    row["request_at"] = run1.get("created_at")
    row["wall_s"] = _between(run1.get("created_at"), job2["completed_at"]) if job2 else None
    row["ns_ready_wall_s"] = _between(run1.get("created_at"), step_end(job2, NS_STEP))
    row["evidence"] = "n/a" if row["conclusion"] != "success" else (evidence_problem(experiment_id, p1, p2) or "ok")
    row["p1_steps"], row["p2_steps"] = _steps(job1), _steps(job2)
    return row


def read_p1(api, repo, run):
    run_id = run["id"]
    read = ex._read_after_run
    return {"run": run, "job": read(run_id, "jobs", read_job, api, repo, run_id), "timings": read(run_id, "step timings", ex.step_timings, api, repo, run_id),
            "dispatch": read(run_id, "handoff record", ex.artifact_json, api, repo, run_id, "dispatch.json"),
            "fetch": read(run_id, "image fetch report", ex.artifact_json, api, repo, run_id, "image-fetch.json")}


def read_p2(api, repo, run):
    run_id = run["id"]
    read = ex._read_after_run
    return {"run": run, "job": read(run_id, "jobs", read_job, api, repo, run_id),
            "ns": read(run_id, "NS readiness report", ex.artifact_json, api, repo, run_id, "ns-readiness.json"),
            "cluster": read(run_id, "cluster readiness report", ex.artifact_json, api, repo, run_id, "cluster-readiness.json")}


def fetch_params(api, repo, ref):
    """The commit ``ref`` points at, the blob of the NS parameter file at that commit, and the file as the handoff carries it (base64)."""
    commit = api.json("/repos/%s/commits/%s" % (repo, ref))["sha"]
    document = api.json("/repos/%s/contents/%s?ref=%s" % (repo, PARAMS_PATH, commit))
    if document.get("encoding") != "base64":
        raise ex.ExperimentError("the parameter file %s did not come as base64" % PARAMS_PATH)
    raw = base64.b64decode(document["content"])
    return commit, document["sha"], base64.b64encode(raw).decode("ascii")


def run_chain(api, p1_repo, p2_repo, ref, profile, public_key, config_b64, core_ref=None, number=1):
    """Dispatch P1 with the core, follow the handoff to P2 and read both runs. Housekeeping is not part of it."""
    # The number keeps two chains of one series apart even when the clock reads the same second.
    experiment_id = "chain-%s-%s-%d" % (profile, datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dt%H%M%S"), number)
    inputs = odim_profiles.dispatch_inputs(profile, public_key, experiment_id, group=GROUP, vcpus=VCPUS, destroy_after=False)
    inputs.update({"core": "free5gc", "config_base64": config_b64})
    if core_ref:
        inputs["core_ref"] = core_ref
    started = ex.now_utc()
    ex.dispatch(api, p1_repo, ref, inputs)
    first_id = ex.find_run(api, p1_repo, experiment_id, started)
    say("P1 run %d dispatched (%s)" % (first_id, experiment_id))
    first = read_p1(api, p1_repo, ex.wait(api, p1_repo, first_id, timeout=P1_TIMEOUT_S))
    second = None
    if first["run"]["conclusion"] == "success":
        second_id = find_named_run(api, p2_repo, "ODIM-" + experiment_id, started, attempts=HANDOFF_ATTEMPTS, delay=HANDOFF_DELAY_S)
        if second_id:
            say("P2 run %d follows" % second_id)
            second = read_p2(api, p2_repo, ex.wait(api, p2_repo, second_id, timeout=P2_TIMEOUT_S))
    return make_row(profile, experiment_id, first, second)


def housekeeping(api, p1_repo, p2_repo, experiment_id):
    """Remove what the chain left: the NS, the cluster registration, the VIM account and the descriptors in OSM, then the VM.

    Both workflows fail when something they planned to remove is still there, so a success means the lab is empty again.
    A step that does not succeed is run again after a pause, up to three runs in all, because the OSM API goes quiet for a few minutes now and then
    (curl exit 28) and a later run only removes what is left; every run of the step stays in the record under ``<step>_tries``. ``failed`` names the step that did not
    succeed in the end, and the later step is not started.
    """
    record = {"experiment_id": experiment_id}
    steps = (("teardown", p2_repo, "teardown.yaml", "OSM teardown apply " + GROUP, {"mode": "apply", "cluster_name": GROUP, "confirm": GROUP, "remove_catalogue": "true", "wait_seconds": "300"}),
             ("cleanup", p1_repo, "cleanup.yaml", "ODIM-cleanup-%s-apply" % GROUP, {"group": GROUP, "mode": "apply", "confirm": GROUP}))
    for label, repo, workflow, name, inputs in steps:
        tries = []
        for attempt in range(HOUSEKEEPING_TRIES):
            if attempt:
                say("%s: pausing %d s before try %d of %d" % (label, HOUSEKEEPING_PAUSE_S, attempt + 1, HOUSEKEEPING_TRIES))
                time.sleep(HOUSEKEEPING_PAUSE_S)
            known = run_ids(api, repo)
            started = ex.now_utc()
            dispatch_workflow(api, repo, workflow, "main", inputs)
            run_id = find_named_run(api, repo, name, started, known)
            if run_id is None:
                raise ex.ExperimentError("the %s run did not appear" % label)
            say("%s run %d dispatched%s" % (label, run_id, " (try %d)" % (attempt + 1) if attempt else ""))
            final = ex.wait(api, repo, run_id, timeout=HOUSEKEEPING_TIMEOUT_S)
            tries.append((run_id, final))
            if final["conclusion"] == "success":
                break
            say("%s run %d ended %s" % (label, run_id, final["conclusion"]), sys.stderr)
        run_id, final = tries[-1]
        record.update({label + "_run_id": run_id, label + "_conclusion": final["conclusion"], label + "_s": _between(final.get("created_at"), final.get("updated_at"))})
        if len(tries) > 1:
            record[label + "_tries"] = [{"run_id": found, "conclusion": done["conclusion"]} for found, done in tries]
        if final["conclusion"] != "success":
            record["failed"] = label
            break
    return record


COLUMNS = (("block", "block"), ("conclusion", "result"), ("p1_run_id", "P1 run"), ("fetch_s", "fetch"), ("apply_s", "apply"), ("provision_s", "prov"), ("gate_s", "gate"),
           ("p1_ready_s", "ready"), ("p1_job_s", "P1 job"), ("p2_job_s", "P2 job"), ("p2_monitor_s", "NS"), ("sum_jobs_s", "sum"), ("wall_s", "wall"))


def format_table(rows):
    cells = [[title for _, title in COLUMNS]] + [["-" if row.get(key) is None else str(row[key]) for key, _ in COLUMNS] for row in rows]
    widths = [max(len(line[index]) for line in cells) for index in range(len(COLUMNS))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in cells]
    lines.append("seconds; ready = fetch + apply + provision + gate; sum = P1 job + P2 job; wall = request to the end of P2")
    return "\n".join(lines) + "\n"


def check_new_file(path):
    """A series gets its own files: the runner appends, so a reused file would mix two series."""
    if Path(path).exists() and Path(path).stat().st_size > 0:
        raise ex.ExperimentError("%s already has rows; use a new file for every series" % path)
    ex.check_results_file(path)


def append(path, record):
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")


def read_records(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ex.ExperimentError("cannot read %s: %s" % (path, getattr(error, "strerror", None) or error)) from error
    records = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                records.append(json.loads(line))
            except ValueError:
                raise ex.ExperimentError("%s line %d is not valid JSON" % (path, number)) from None
    return records


def usable(row):
    return row.get("conclusion") == "success" and row.get("evidence") == "ok"


def trailing_failures(rows):
    """How many of the last rows are chains that gave no usable row."""
    count = 0
    for row in reversed(rows):
        if usable(row):
            break
        count += 1
    return count


def resume_point(results_path, housekeeping_path, recovered, accept_failed=False):
    """Where a stopped series goes on: (the number of the next chain, the series stamp, the failed row whose lab must be emptied first or None,
    the failed chains at the end of the file).

    It refuses what a resume cannot stand on: no rows or blocks out of order; a last chain that is neither a success nor a plain failure (the author
    decides); a plain failure unless --accept-failed says that it stays in the series as a failed chain; a last cleanup that did not finish unless
    the lab was emptied by hand and checked and --recovered says so. The lab of a failed chain that nobody emptied (the runner stopped before) is
    emptied by the runner first, unless --recovered says it was done by hand.
    """
    rows, records = read_records(results_path), read_records(housekeeping_path)
    if not rows:
        raise ex.ExperimentError("%s has no rows: there is nothing to resume" % results_path)
    if [row.get("block") for row in rows] != list(range(1, len(rows) + 1)):
        raise ex.ExperimentError("the blocks in %s are not 1 to %d in order" % (results_path, len(rows)))
    last = rows[-1]
    if not usable(last) and last.get("conclusion") not in RECOVERABLE:
        raise ex.ExperimentError("chain %d is %s with evidence %s: decide what to do with it before resuming" % (last["block"], last.get("conclusion"), last.get("evidence")))
    if usable(last) and accept_failed:
        raise ex.ExperimentError("--accept-failed is only for a series whose last chain failed")
    if not usable(last) and not accept_failed:
        raise ex.ExperimentError("chain %d failed (%s): add --accept-failed to keep it in the series as a failed chain and go on" % (last["block"], last["conclusion"]))
    mine = [record for record in records if record.get("block") == last["block"]]
    clean = bool(mine) and not mine[-1].get("failed")
    pending = None
    if clean:
        if recovered:
            raise ex.ExperimentError("--recovered is only for a series whose last cleanup did not finish")
    elif not recovered:
        if mine or usable(last):
            raise ex.ExperimentError("the cleanup of chain %d did not finish: empty the lab, check it, then add --recovered" % last["block"])
        pending = last
    return last["block"] + 1, last.get("series"), pending, trailing_failures(rows)


def run_series(api, args, public_key, config_b64, first=1, series=None, pending=None, failed_in_a_row=0):
    series = series or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    housekeeping_path = str(Path(args.results).with_suffix(".housekeeping.jsonl"))
    rows = []

    def empty_the_lab(row):
        record = dict(housekeeping(api, args.p1_repo, args.p2_repo, row["experiment_id"]), series=series, block=row["block"], chain=row["conclusion"])
        append(housekeeping_path, record)
        if record.get("failed"):
            say("chain %d: the %s did not succeed; stopping so the lab can be looked at" % (row["block"], record["failed"]), sys.stderr)
            return False
        return True

    try:
        if pending is not None:
            say("chain %d failed (%s) and its lab was not emptied: emptying it before the next chain" % (pending["block"], pending["conclusion"]))
            if not empty_the_lab(pending):
                return 1
        for number in range(first, first + args.repeat):
            say("chain %d of %d" % (number, first + args.repeat - 1))
            row = dict(run_chain(api, args.p1_repo, args.p2_repo, args.ref, args.profile, public_key, config_b64, args.core_ref, number), series=series, block=number)
            rows.append(row)
            append(args.results, row)
            if not usable(row) and row["conclusion"] not in RECOVERABLE:
                say("chain %d: %s, evidence %s; stopping so nothing else starts on a lab that may need cleanup" % (number, row["conclusion"], row["evidence"]), sys.stderr)
                return 1
            if not empty_the_lab(row):
                return 1
            if usable(row):
                failed_in_a_row = 0
                continue
            failed_in_a_row += 1
            say("chain %d failed (%s); the lab is empty again; %d failed in a row" % (number, row["conclusion"], failed_in_a_row))
            if failed_in_a_row >= args.max_failed_in_a_row:
                say("%d chains failed in a row; stopping so the cause can be looked at" % failed_in_a_row, sys.stderr)
                return 1
    finally:
        if rows:
            print(format_table(rows))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the P1 -> P2 chain as a series, with the lab emptied after every chain")
    parser.add_argument("--profile", choices=sorted(odim_profiles.PROFILES), default="prebuilt")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--ref", default="main", help="the branch of P1 to dispatch; the teardown and the cleanup always run from main")
    parser.add_argument("--core-ref", help="the branch of P2 that the handoff dispatches (default: the registry's ref)")
    parser.add_argument("--p1-repo", default=P1_REPO)
    parser.add_argument("--p2-repo", default=P2_REPO)
    parser.add_argument("--token-file", default=str(Path.home() / ".config/odim/github-actions.env"))
    parser.add_argument("--pubkey-file", default=str(Path.home() / ".ssh/id_ed25519_odim_cluster.pub"))
    parser.add_argument("--api-base", default="https://api.github.com")
    parser.add_argument("--results", required=True, help="a new JSON-lines file for the chain rows; the cleanup records go to a file beside it")
    parser.add_argument("--check", action="store_true", help="read what the series needs (token, key, commits, parameter file), print it and stop before the first dispatch")
    parser.add_argument("--resume", action="store_true", help="continue a stopped series: --results and the cleanup file beside it must exist; the new chains are appended and numbered after the last one")
    parser.add_argument("--recovered", action="store_true", help="with --resume: the cleanup of the last chain did not finish and the lab was emptied by hand and checked")
    parser.add_argument("--accept-failed", action="store_true", help="with --resume: the last chain failed; it stays in the series as a failed chain and the series goes on (its lab is emptied first when nobody did)")
    parser.add_argument("--max-failed-in-a-row", type=int, default=MAX_FAILED_IN_A_ROW, help="stop the series after this many failed chains in a row (default %(default)s)")
    args = parser.parse_args(argv)
    if not 1 <= args.repeat <= 30:
        parser.error("--repeat must be between 1 and 30 (the chains of this invocation)")
    if args.recovered and not args.resume:
        parser.error("--recovered goes with --resume")
    if args.accept_failed and not args.resume:
        parser.error("--accept-failed goes with --resume")
    if args.max_failed_in_a_row < 1:
        parser.error("--max-failed-in-a-row must be at least 1")
    try:
        api = ex.Api(args.api_base, ex.read_token(args.token_file))
        public_key = ex.read_public_key(args.pubkey_file)
        housekeeping_path = str(Path(args.results).with_suffix(".housekeeping.jsonl"))
        first, series, pending, failed_in_a_row = 1, None, None, 0
        if args.resume:
            first, series, pending, failed_in_a_row = resume_point(args.results, housekeeping_path, args.recovered, args.accept_failed)
        else:
            check_new_file(args.results)
            check_new_file(housekeeping_path)
        first_commit = api.json("/repos/%s/commits/%s" % (args.p1_repo, args.ref))["sha"]
        second_commit, params_blob, config_b64 = fetch_params(api, args.p2_repo, args.core_ref or "main")
        say("P1 %s at %s; P2 %s at %s; %s blob %s; profile %s (%s)" % (args.p1_repo, first_commit[:12], args.p2_repo, second_commit[:12], PARAMS_PATH, params_blob[:12], args.profile, odim_profiles.PROFILES[args.profile]["image"]))
        if args.resume:
            say("resuming the series %s at chain %d%s" % (series, first, "; the lab of the failed chain %d is emptied first" % pending["block"] if pending else ""))
        if args.check:
            say("check passed; nothing was dispatched")
            return 0
        return run_series(api, args, public_key, config_b64, first, series, pending, failed_in_a_row)
    except ex.ExperimentError as error:
        print("experiment stopped: %s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
