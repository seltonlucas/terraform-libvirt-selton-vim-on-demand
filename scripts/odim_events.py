"""MQTT events that start the on-demand VIM pipeline.

``listen`` is the bridge: it subscribes to one topic, checks every message and turns a valid one into a ``repository_dispatch``
of type ``ondemand``, the trigger ``ondemand.yaml`` already has. ``publish`` stands in for the Monitoring and Automation
Manager and sends one event. Standard library only; see docs/events.md.
"""
import argparse
import base64
import collections
import dataclasses
from datetime import datetime, timedelta, timezone
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import urllib.error

from . import odim_chain, odim_cores, odim_context, odim_experiment as ex, odim_http, odim_mqtt, odim_profiles

TOPIC = "odim/config-vim/request"
EVENT_TYPE = "ondemand"
# What the architecture names as the events that call for new infrastructure. The kind is recorded, not interpreted.
EVENTS = ("handover", "horizontal-scaling", "service-migration")
MAX_EVENT_BYTES = 4096
# An event older than this is stale, one dated further ahead than the skew is refused.
MAX_AGE_S = 300
# At most one dispatch in this many seconds, counted from the ledger, so a restart does not reset it.
MIN_INTERVAL_S = 300
FUTURE_SKEW_S = 60
# The same limits odim_profiles.dispatch_inputs enforces: an event accepted here must not fail there.
MEMORY_MIB = (1024, 65536)
VCPUS = (1, 16)
# The experiment id of a run an event started, so that its run reads ODIM-VIM-mqtt-<event id>.
EXPERIMENT_PREFIX = "mqtt-"
# The limits of POST /repos/{owner}/{repo}/dispatches: client_payload has at most 10 top-level properties and under 64 KB.
PAYLOAD_MAX_PROPERTIES = 10
BODY_MAX_BYTES = 65535
API_VERSION = "2022-11-28"
# Seconds the dispatch request may take, and how often and how long the run is looked for afterwards.
POST_TIMEOUT_S = 20
READBACK_ATTEMPTS, READBACK_DELAY_S = 6, 5
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
EVENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{7,47}")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
FIELDS = {"event_id", "event", "issued_at", "resources", "core"}
REQUIRED = {"event_id", "event", "issued_at", "resources"}
RESOURCES = {"profile", "nodes", "pool", "memory", "vcpus"}
# A field name from the message is repeated back only when it is plain text: the message is not trusted.
PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}")


class EventRejected(ValueError):
    """The message is not an event this bridge acts on. ``code`` is stable, ``field`` names the culprit when there is one."""

    def __init__(self, code, field=""):
        super().__init__(code + (" (" + field + ")" if field else ""))
        self.code, self.field = code, field


def _shown(key):
    return key if PLAIN_NAME.fullmatch(key) else "?"


def _no_duplicates(pairs):
    found = {}
    for key, value in pairs:
        if key in found:
            raise EventRejected("duplicate_key", _shown(key))
        found[key] = value
    return found


def _no_constant(name):
    raise EventRejected("not_json")


def _keys(data, allowed, required, prefix):
    for key in sorted(data):
        if key not in allowed:
            raise EventRejected("unknown_field", prefix + _shown(key))
    for key in sorted(required):
        if key not in data:
            raise EventRejected("missing_field", prefix + key)


def _word(value, pattern, field):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise EventRejected("bad_field", field)
    return value


def _number(value, low_high, field):
    if type(value) is not int or not low_high[0] <= value <= low_high[1]:
        raise EventRejected("bad_field", field)
    return value


def parse_event(raw, now=None, max_age_s=MAX_AGE_S):
    """Check one MQTT payload and return the event as a flat dict, or raise EventRejected."""
    if len(raw) > MAX_EVENT_BYTES:
        raise EventRejected("too_large")
    try:
        data = json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except EventRejected:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise EventRejected("not_json") from None
    if not isinstance(data, dict):
        raise EventRejected("not_an_object")
    _keys(data, FIELDS, REQUIRED, "")
    event_id = _word(data["event_id"], EVENT_ID, "event_id")
    if data["event"] not in EVENTS:
        raise EventRejected("bad_field", "event")
    stamp = data["issued_at"]
    try:
        if not isinstance(stamp, str) or not STAMP.fullmatch(stamp):
            raise ValueError
        issued = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise EventRejected("bad_field", "issued_at") from None
    resources = data["resources"]
    if not isinstance(resources, dict):
        raise EventRejected("bad_field", "resources")
    _keys(resources, RESOURCES, RESOURCES, "resources.")
    if resources["profile"] not in odim_profiles.PROFILES or not isinstance(resources["profile"], str):
        raise EventRejected("bad_field", "resources.profile")
    nodes = resources["nodes"]
    if not isinstance(nodes, list) or len(nodes) != 1:
        raise EventRejected("bad_field", "resources.nodes")
    result = {"event_id": event_id, "event": data["event"], "issued_at": issued, "profile": resources["profile"],
              "node": _word(nodes[0], odim_profiles.NAME, "resources.nodes"), "pool": _word(resources["pool"], odim_profiles.NAME, "resources.pool"),
              "memory": _number(resources["memory"], MEMORY_MIB, "resources.memory"), "vcpus": _number(resources["vcpus"], VCPUS, "resources.vcpus"), "core": ""}
    if "core" in data:
        if not isinstance(data["core"], str) or data["core"] not in odim_cores.names():
            raise EventRejected("bad_field", "core")
        result["core"] = data["core"]
    age = ((now or datetime.now(timezone.utc)) - issued).total_seconds()
    if age > max_age_s:
        raise EventRejected("stale", "issued_at")
    if age < -FUTURE_SKEW_S:
        raise EventRejected("from_the_future", "issued_at")
    return result


@dataclasses.dataclass(frozen=True)
class Settings:
    """What the bridge decides, never the event: the SSH key of the VM, whether the VM is destroyed at the end, the core configurations."""
    public_key: str
    destroy_after: bool = True
    core_configs: dict = dataclasses.field(default_factory=dict)


def build_request(event, settings):
    """The body of the ``repository_dispatch`` for a parsed event: the inputs the experiment runner would give ``ondemand.yaml``."""
    core = event["core"]
    if core and core not in settings.core_configs:
        raise EventRejected("core_not_configured", "core")
    # A core deploys onto the VM, so the VM must outlive the run; without a core it is destroyed at the end unless the bridge keeps it.
    inputs = odim_profiles.dispatch_inputs(event["profile"], settings.public_key, EXPERIMENT_PREFIX + event["event_id"], node=event["node"], group=event["pool"],
                                           memory=event["memory"], vcpus=event["vcpus"], destroy_after=settings.destroy_after and not core)
    # dispatch_inputs gives the flags as the strings a workflow_dispatch takes. A repository_dispatch payload is read as it is, and the
    # destroy step of ondemand.yaml compares github.event.client_payload.destroy_after with true, which the string "true" never equals.
    for flag in ("destroy_after", "provision_guest"):
        inputs[flag] = inputs[flag] == "true"
    if core:
        inputs["core"] = core
        inputs["config_base64"] = settings.core_configs[core]
    body = {"event_type": EVENT_TYPE, "client_payload": inputs}
    if len(inputs) > PAYLOAD_MAX_PROPERTIES or len(json.dumps(body).encode()) > BODY_MAX_BYTES:
        raise EventRejected("too_large")
    return body


class LedgerError(Exception):
    """The ledger cannot be trusted, so nothing may be sent: it could hide an event that already started a run."""


class Ledger:
    """What the bridge did with each event, one JSON line per step, appended and flushed to disk.

    An event whose last record is ``sending``, ``accepted`` or ``unknown`` is spent: a request may have left, so it is never sent again.
    A ``rejected`` event (GitHub said no) can be sent again.
    """
    SPENT = ("sending", "accepted", "unknown")

    def __init__(self, path):
        self.path = Path(path)
        self._last, self._spent_at = {}, {}
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return
        except OSError as error:
            raise LedgerError("cannot read the ledger %s (%s)" % (self.path, type(error).__name__)) from None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise LedgerError("the ledger %s must be a regular file owned by you with mode 600" % self.path)
        for number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                try:
                    record = json.loads(line)
                    self._remember(record["event_id"], record["decision"], datetime.strptime(record["time"], TIME_FORMAT).replace(tzinfo=timezone.utc))
                except (ValueError, KeyError, TypeError):
                    raise LedgerError("line %d of the ledger %s is not a record" % (number, self.path)) from None

    def _remember(self, event_id, decision, when):
        self._last[event_id] = decision
        if decision in self.SPENT:
            self._spent_at[event_id] = when
        else:
            self._spent_at.pop(event_id, None)  # GitHub refused it: nothing started, so it holds nothing back

    def seen(self, event_id):
        return self._last.get(event_id) in self.SPENT

    def last_dispatch(self):
        """When a request that started (or may have started) something last left, or None."""
        return max(self._spent_at.values(), default=None)

    def record(self, event_id, decision, now=None, **fields):
        when = (now or datetime.now(timezone.utc)).replace(microsecond=0)
        line = json.dumps({"time": when.strftime(TIME_FORMAT), "event_id": event_id, "decision": decision, **fields}) + "\n"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(descriptor, line.encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self._remember(event_id, decision, when)


@dataclasses.dataclass(frozen=True)
class Target:
    """Where and as whom the dispatch goes. The token is kept out of repr, so a traceback or a log line cannot print it."""
    api_url: str
    repo: str
    token: str = dataclasses.field(repr=False)

    def __post_init__(self):
        if self.api_url != "https://api.github.com" and not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", self.api_url):
            raise ValueError("the API is https://api.github.com, or a server on 127.0.0.1 for tests")
        if not odim_cores.valid_repository(self.repo):
            raise ValueError("invalid repository")
        if not isinstance(self.token, str) or not self.token or not all(33 <= ord(character) <= 126 for character in self.token):
            raise ValueError("a token is required and holds no spaces or control characters")


Outcome = collections.namedtuple("Outcome", "decision status")


def post_dispatch(target, body, timeout=POST_TIMEOUT_S, opener=None):
    """Send the dispatch once, never again. ``accepted``: GitHub took it (204 means no run id comes back). ``rejected``: it did not,
    nothing started. ``unknown``: the answer was a server error or none at all, so the request may have been processed."""
    headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + target.token, "X-GitHub-Api-Version": API_VERSION,
               "User-Agent": "odim-events", "Content-Type": "application/json"}
    try:
        status, _, _ = odim_http.request("POST", "%s/repos/%s/dispatches" % (target.api_url, target.repo), headers=headers,
                                         body=json.dumps(body).encode(), timeout=timeout, opener=opener)
    except odim_http.HttpError as error:
        return Outcome("unknown" if error.status >= 500 else "rejected", error.status)
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        return Outcome("unknown", None)
    return Outcome("accepted" if 200 <= status < 300 else "rejected", status)


def find_run(api, repo, experiment_id, since, attempts=READBACK_ATTEMPTS, delay=READBACK_DELAY_S, sleep=time.sleep):
    """The run ``ODIM-VIM-<experiment id>`` that a repository_dispatch created, or None. The 204 answer carries no run id."""
    earliest = since - timedelta(seconds=ex.CLOCK_SKEW_S)
    name = "ODIM-VIM-" + experiment_id
    for attempt in range(attempts):
        runs = api.json("/repos/%s/actions/runs?event=repository_dispatch&per_page=30" % repo)["workflow_runs"]
        mine = [run for run in runs if run.get("name") == name and ex._parse_time(run["created_at"]) >= earliest]
        if mine:
            return max(mine, key=lambda run: run["created_at"])
        if attempt + 1 < attempts:
            sleep(delay)
    return None


def redact(body):
    """The request as it is shown in a dry run: everything but the core configuration, which is replaced by its length."""
    shown = dict(body["client_payload"])
    if "config_base64" in shown:
        shown["config_base64"] = "<%d characters>" % len(shown["config_base64"])
    return {"event_type": body["event_type"], "client_payload": shown}


class Bridge:
    """What ``listen`` does with one MQTT message. ``handle`` returns a record of its decision and never raises for a bad message.

    decision: ``ignored`` (not acted on, see ``reason``), ``duplicate``, ``rate_limited``, ``dry_run`` (valid, nothing sent), and after a
    send ``accepted``, ``rejected`` or ``unknown``, the words of dispatch.json in docs/pipeline.md.
    """

    def __init__(self, settings, ledger, target=None, send=False, max_age_s=MAX_AGE_S, min_interval_s=MIN_INTERVAL_S, clock=None, sleep=time.sleep, api_retries=2):
        if send and target is None:
            raise ValueError("sending needs a target")
        self.settings, self.ledger, self.target, self.send = settings, ledger, target, send
        self.max_age_s, self.min_interval_s, self.api_retries = max_age_s, min_interval_s, api_retries
        self._clock, self._sleep = clock or (lambda: datetime.now(timezone.utc)), sleep
        self.acted = 0

    @staticmethod
    def _decision(now, decision, **fields):
        return {"time": now.strftime(TIME_FORMAT), "decision": decision, **fields}

    def _ignored(self, now, reason, field="", **fields):
        return self._decision(now, "ignored", reason=reason, **({"field": field} if field else {}), **fields)

    def handle(self, message):
        now = self._clock()
        if message.retain:
            return self._ignored(now, "retained")
        try:
            event = parse_event(message.payload, now=now, max_age_s=self.max_age_s)
        except EventRejected as error:
            return self._ignored(now, error.code, error.field)
        event_id = event["event_id"]
        who = {"event_id": event_id, "event": event["event"], "experiment_id": EXPERIMENT_PREFIX + event_id}
        if self.ledger.seen(event_id):
            return self._decision(now, "duplicate", **who)
        last = self.ledger.last_dispatch()
        if last is not None and (now - last).total_seconds() < self.min_interval_s:
            return self._decision(now, "rate_limited", retry_in_s=math.ceil(self.min_interval_s - (now - last).total_seconds()), **who)
        try:
            body = build_request(event, self.settings)
        except EventRejected as error:
            return self._ignored(now, error.code, error.field, **who)
        if not self.send:
            self.acted += 1
            return self._decision(now, "dry_run", request=redact(body), **who)
        try:
            self.ledger.record(event_id, "sending", now=now, experiment_id=who["experiment_id"])
        except OSError:
            return self._ignored(now, "ledger_unwritable", **who)
        self.acted += 1
        outcome = post_dispatch(self.target, body)
        fields = {"status": outcome.status}
        if outcome.decision == "accepted":
            run = self._find_run(who["experiment_id"], now)
            fields.update(run_id=run["id"] if run else None, run_url=run["html_url"] if run else None)
        try:
            self.ledger.record(event_id, outcome.decision, now=self._clock(), experiment_id=who["experiment_id"], **fields)
        except OSError:
            fields["note"] = "the ledger could not be updated; the event stays spent"
        return self._decision(now, outcome.decision, **fields, **who)

    def _find_run(self, experiment_id, since):
        try:
            api = ex.Api(self.target.api_url, self.target.token, retries=self.api_retries, delay=2.0)
            return find_run(api, self.target.repo, experiment_id, since, sleep=self._sleep)
        except (ex.ExperimentError, KeyError, TypeError, ValueError):
            return None


class ConfigError(Exception):
    """Something the operator gave the command is wrong. The message never holds a secret."""


def parse_broker(text):
    """``host``, ``host:port`` or ``[address]:port`` as (host, port); the port defaults to 1883."""
    match = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::([0-9]+))?|([A-Za-z0-9._-]+)(?::([0-9]+))?", text or "")
    if not match:
        raise ValueError("a broker is host, host:port or [address]:port")
    port = int(match.group(2) or match.group(4) or 1883)
    if not 1 <= port <= 65535:
        raise ValueError("the port is 1 to 65535")
    return match.group(1) or match.group(3), port


def loopback_host(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _private_file(path, what):
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ConfigError("the %s file must be a regular file owned by you with mode 600" % what)
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ConfigError("cannot read the %s file %s (%s)" % (what, path, type(error).__name__)) from None


def read_password(path):
    password = _private_file(path, "password").rstrip("\n")
    if not password or "\n" in password:
        raise ConfigError("the password file must hold one line")
    return password


def read_core_config(argument):
    """``core=file``: the file as the handoff carries it (base64), checked as ``ondemand.yaml`` checks it."""
    name, _, path = argument.partition("=")
    if name not in odim_cores.names() or not path:
        raise ConfigError("--core-config is CORE=FILE with a core from cores.json")
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise ConfigError("cannot read the configuration %s (%s)" % (path, type(error).__name__)) from None
    try:
        return name, odim_context.config_value(base64.b64encode(raw).decode("ascii"), True)
    except ValueError as error:
        raise ConfigError("the configuration %s is not usable: %s" % (path, error)) from None


def _log(out, record):
    print(json.dumps(record), file=out, flush=True)


def _now():
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


def _publish(args, host, port, username, password, out, client_factory):
    now = datetime.now(timezone.utc)
    event = {"event_id": args.event_id or secrets.token_hex(8), "event": args.event, "issued_at": now.strftime(TIME_FORMAT),
             "resources": {"profile": args.profile, "nodes": [args.node], "pool": args.pool, "memory": args.memory, "vcpus": args.vcpus}}
    if args.core:
        event["core"] = args.core
    payload = json.dumps(event, separators=(",", ":")).encode()
    try:
        parse_event(payload, now=now)
        odim_mqtt.check_topic(args.topic)
    except (EventRejected, ValueError) as error:
        raise ConfigError("the event would be refused: %s" % error) from None
    with client_factory(host, port, username=username, password=password) as client:
        client.publish(args.topic, payload, qos=1)
    _log(out, {"time": _now(), "decision": "published", "event_id": event["event_id"], "event": event["event"], "topic": args.topic, "message": event})
    return 0


def _listen(args, host, port, username, password, out, err, stop, client_factory):
    public_key = ex.read_public_key(args.public_key_file)
    core_configs = dict(read_core_config(item) for item in args.core_config)
    if not odim_cores.valid_repository(args.repo):
        raise ConfigError("invalid --repo")
    try:
        odim_mqtt.check_filter(args.topic)
    except ValueError as error:
        raise ConfigError(str(error)) from None
    target = Target(args.api_url, args.repo, ex.read_token(args.token_file)) if args.send else None
    bridge = Bridge(Settings(public_key, destroy_after=not args.keep_vm, core_configs=core_configs), Ledger(args.state_file), target=target, send=args.send,
                    max_age_s=args.max_age_s, min_interval_s=args.min_interval_s)
    reason = "limit"
    try:
        with client_factory(host, port, username=username, password=password) as client:
            client.subscribe(args.topic, qos=1)
            _log(out, {"time": _now(), "decision": "listening", "mode": "send" if args.send else "dry_run", "broker": "%s:%d" % (host, port), "topic": args.topic,
                       "repo": args.repo, "max_events": args.max_events, "min_interval_s": args.min_interval_s, "max_age_s": args.max_age_s})
            client.listen(lambda message: _log(out, bridge.handle(message)), stop=lambda: bridge.acted >= args.max_events or (stop is not None and stop()))
            if bridge.acted < args.max_events:
                reason = "stopped"
    except odim_mqtt.MqttError as error:
        _log(out, {"time": _now(), "decision": "stopped", "reason": "broker: %s" % error})
        print("error: %s" % error, file=err)
        return 3
    except KeyboardInterrupt:
        _log(out, {"time": _now(), "decision": "stopped", "reason": "interrupted"})
        return 130
    _log(out, {"time": _now(), "decision": "stopped", "reason": reason})
    return 0


def _at_least(low):
    def parse(text):
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a whole number" % text) from None
        if value < low:
            raise argparse.ArgumentTypeError("must be at least %d" % low)
        return value
    return parse


def build_parser():
    parser = argparse.ArgumentParser(prog="python3 -m scripts.odim_events", description="Start the on-demand VIM pipeline from an MQTT event (docs/events.md).")
    commands = parser.add_subparsers(dest="command", required=True)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--broker", default="127.0.0.1:1883", help="host, host:port or [address]:port (default 127.0.0.1:1883)")
    shared.add_argument("--topic", default=TOPIC)
    shared.add_argument("--username")
    shared.add_argument("--password-file", help="one line, mode 600")
    shared.add_argument("--allow-plaintext", action="store_true", help="accept an unencrypted connection to a broker that is not on this machine")
    publish = commands.add_parser("publish", parents=[shared], help="send one event, as the Monitoring and Automation Manager would")
    publish.add_argument("--event", choices=EVENTS, default="horizontal-scaling")
    publish.add_argument("--event-id", help="8 to 48 characters; default a random one")
    publish.add_argument("--profile", choices=sorted(odim_profiles.PROFILES), default="prebuilt")
    publish.add_argument("--node", default="cp01")
    publish.add_argument("--pool", default="cp")
    publish.add_argument("--memory", type=int, default=6144, help="MiB")
    publish.add_argument("--vcpus", type=int, default=4)
    publish.add_argument("--core", choices=odim_cores.names(), help="hand the cluster to this core")
    listen = commands.add_parser("listen", parents=[shared], help="subscribe and turn each valid event into a repository_dispatch")
    listen.add_argument("--send", action="store_true", help="really dispatch; without it the request is only shown")
    listen.add_argument("--repo", default=odim_chain.P1_REPO)
    listen.add_argument("--public-key-file", default=str(Path.home() / ".ssh/id_ed25519_odim_cluster.pub"), help="the key the VM accepts: the public half of CLUSTER_SSH_KEY")
    listen.add_argument("--token-file", default=str(Path.home() / ".config/odim/github-actions.env"), help="read only with --send")
    listen.add_argument("--api-url", default="https://api.github.com")
    listen.add_argument("--state-file", default=str(Path.home() / ".local/state/odim/events.jsonl"))
    listen.add_argument("--max-events", type=_at_least(1), default=1, help="stop after acting on this many events (default 1)")
    listen.add_argument("--min-interval-s", type=_at_least(0), default=MIN_INTERVAL_S, help="at least this long between two dispatches")
    listen.add_argument("--max-age-s", type=_at_least(1), default=MAX_AGE_S, help="older events are stale")
    listen.add_argument("--keep-vm", action="store_true", help="do not destroy the VM at the end of the run")
    listen.add_argument("--core-config", action="append", default=[], metavar="CORE=FILE", help="the configuration an event that asks for CORE is sent with")
    return parser


def main(argv=None, out=None, err=None, stop=None, client_factory=odim_mqtt.Client):
    out, err = out or sys.stdout, err or sys.stderr
    args = build_parser().parse_args(argv)
    try:
        host, port = parse_broker(args.broker)
        if not loopback_host(host) and not args.allow_plaintext:
            raise ConfigError("the broker %s is not on this machine and the connection is not encrypted: add --allow-plaintext to accept that" % host)
        if args.password_file and not args.username:
            raise ConfigError("--password-file needs --username")
        password = read_password(args.password_file) if args.password_file else None
        if args.command == "publish":
            return _publish(args, host, port, args.username, password, out, client_factory)
        return _listen(args, host, port, args.username, password, out, err, stop, client_factory)
    except (ConfigError, ex.ExperimentError, LedgerError, ValueError) as error:
        print("error: %s" % error, file=err)
        return 2
    except odim_mqtt.MqttError as error:
        print("error: %s" % error, file=err)
        return 3


if __name__ == "__main__":
    sys.exit(main())
