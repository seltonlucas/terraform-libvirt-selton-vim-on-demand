# A ready cluster is a precondition for a handoff, not proof of a deployed NS.
from datetime import datetime, timezone
import json
from . import odim_cores, odim_http
from .odim_context import config_value, identifier, literal_address
from .odim_guard import READY_CONSECUTIVE
import time
import urllib.error
import urllib.request

API_VERSION = "2026-03-10"
READBACK_ATTEMPTS = 5
READBACK_SLEEP = 2
# Seconds the dispatch request and each read-back request may take.
POST_TIMEOUT_S = 20
READBACK_TIMEOUT_S = 10
# Readiness evidence counts when it is at most this old, or at most this far ahead of this clock.
EVIDENCE_MAX_AGE_S = 120
EVIDENCE_CLOCK_SKEW_S = 5
# GitHub's limit for the payload of a workflow_dispatch request.
PAYLOAD_MAX_BYTES = 65535


def _build_payload(context, report, now=None):
    if context.get("stage") != "p1" or not context.get("core"):
        raise ValueError("automatic dispatch is not enabled")
    if report.get("status") != "ready" or report.get("ready") is not True:
        raise ValueError("cluster is not ready")
    if report.get("experiment_id") != context.get("experiment_id") or report.get("producer_run_id") != context.get("run_id") or report.get("producer_run_attempt") != context.get("run_attempt"):
        raise ValueError("readiness evidence belongs to another request or attempt")
    observed = datetime.fromisoformat(report["observed_at_utc"].replace("Z", "+00:00"))
    if observed.tzinfo is None:
        raise ValueError("readiness timestamp must include timezone")
    age = ((now or datetime.now(timezone.utc)) - observed).total_seconds()
    if not -EVIDENCE_CLOCK_SKEW_S <= age <= EVIDENCE_MAX_AGE_S:
        raise ValueError("readiness evidence is stale")
    if report.get("consecutive_ready", 0) < READY_CONSECUTIVE:
        raise ValueError("stable readiness has not been observed")
    observations = report.get("observations", [])
    if not isinstance(observations, list) or len(observations) < READY_CONSECUTIVE:
        raise ValueError("missing readiness observations")
    for item in observations[-READY_CONSECUTIVE:]:
        if not isinstance(item, dict) or any(type(item.get(key)) is not int for key in ["ready_node_count", "observed_node_count", "schedulable_ready_count"]):
            raise ValueError("invalid readiness counts")
        if item.get("ready") is not True or item.get("api_ready") is not True or item.get("ready_node_count", 0) < context["minimum_ready_nodes"] or item.get("ready_node_count") != item.get("observed_node_count") or item.get("schedulable_ready_count", 0) < 1:
            raise ValueError("readiness observations are incomplete")
    target = report["target"]
    literal_address(target["address"])
    if context.get("cluster_ip") and context["cluster_ip"] != target["address"]:
        raise ValueError("target differs from the requested endpoint")
    if target["name"] != context["cluster_name"]:
        raise ValueError("target cluster name changed")
    inputs = {
        "cluster_ip": target["address"],
        "cluster_name": identifier(target["name"], "cluster_name"),
        "config_base64": config_value(context["config_base64"], True),
        "experiment_id": identifier(context["experiment_id"], "experiment_id"),
        "minimum_ready_nodes": str(context["minimum_ready_nodes"]),
        "readiness_timeout_s": str(context["readiness_timeout_s"]),
        "cluster_user": context["cluster_user"],
        "upstream_run_id": context["run_id"],
        "upstream_run_attempt": str(context["run_attempt"]),
    }
    payload = {"ref": context["core_ref"], "inputs": inputs}
    if len(json.dumps(payload).encode()) > PAYLOAD_MAX_BYTES:
        raise ValueError("dispatch payload is too large")
    return payload


def build_payload(context, report, now=None):
    try:
        return _build_payload(context, report, now)
    except (KeyError, TypeError, AttributeError, OverflowError):
        raise ValueError("malformed readiness evidence") from None




class DispatchUncertain(RuntimeError):
    def __init__(self, message, workflow_run_id=None, target_ref=None, target_repository=None):
        super().__init__(message)
        self.workflow_run_id = workflow_run_id
        self.target_repository = target_repository
        self.target_ref = target_ref


class DispatchRejected(RuntimeError):
    pass


def post_dispatch(payload, token, target, sender=None, sleep=time.sleep):
    if not isinstance(token, str) or not token:
        raise ValueError("ODIM_DISPATCH_TOKEN is required")
    if not isinstance(target, dict) or not odim_cores.valid_repository(target.get("repository")) or not odim_cores.valid_workflow(target.get("workflow")):
        raise ValueError("invalid dispatch target")
    repository = target["repository"]
    sender = sender or odim_http.build_opener().open
    base = "https://api.github.com/repos/" + repository
    headers = {
        "User-Agent": "ODIM-readiness-handoff",
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "X-GitHub-Api-Version": API_VERSION,
    }
    request = urllib.request.Request(base + "/actions/workflows/" + target["workflow"] + "/dispatches", data=json.dumps(payload).encode(), headers={**headers, "Content-Type": "application/json"}, method="POST")
    try:
        with sender(request, timeout=POST_TIMEOUT_S) as response:
            if response.status != 200:
                raise DispatchUncertain("dispatch response has no verifiable run ID")
            data = json.loads(response.read())
        if not isinstance(data, dict):
            raise DispatchUncertain("dispatch response is not an object")
        run_id = data.get("workflow_run_id")
        if type(run_id) is not int or run_id < 1:
            raise DispatchUncertain("dispatch response has no valid run ID")
    except urllib.error.HTTPError as error:
        error.close()
        if 400 <= error.code < 500 and error.code != 408:
            raise DispatchRejected("dispatch rejected: http_" + str(error.code)) from None
        raise DispatchUncertain("dispatch outcome unknown; reconcile before retry") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise DispatchUncertain("dispatch outcome unknown; reconcile before retry") from None
    for attempt in range(READBACK_ATTEMPTS):
        try:
            request = urllib.request.Request(base + "/actions/runs/" + str(run_id), headers=headers)
            with sender(request, timeout=READBACK_TIMEOUT_S) as response:
                if response.status != 200:
                    raise ValueError("unexpected run response")
                run = json.loads(response.read())
            if not isinstance(run, dict):
                raise ValueError("run response is not an object")
            if run.get("id") != run_id or run.get("head_branch") != payload["ref"] or run.get("event") != "workflow_dispatch":
                raise DispatchUncertain("created run identity could not be verified", workflow_run_id=run_id, target_ref=payload["ref"], target_repository=repository)
            if run.get("display_title") == "ODIM-" + payload["inputs"]["experiment_id"]:
                return {
                    "status": "accepted",
                    "workflow_run_id": run_id,
                    "read_back_verified": True,
                    "target_repository": repository,
                    "target_ref": payload["ref"],
                }
            # Right after a dispatch GitHub still shows the workflow's own name; the run-name follows within seconds.
            if attempt == READBACK_ATTEMPTS - 1:
                raise DispatchUncertain("created run identity could not be verified", workflow_run_id=run_id, target_ref=payload["ref"], target_repository=repository)
            sleep(READBACK_SLEEP)
        except DispatchUncertain:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            if attempt < READBACK_ATTEMPTS - 1:
                sleep(READBACK_SLEEP)
    raise DispatchUncertain("run was accepted but read-back failed; do not resend automatically", workflow_run_id=run_id, target_ref=payload["ref"], target_repository=repository)
