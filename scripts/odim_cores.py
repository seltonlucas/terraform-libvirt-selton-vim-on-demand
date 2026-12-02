# The 5G cores P1 can hand a ready cluster over to. Each core lives in its own repository and is
# listed in cores.json at the repository root; nothing else in the pipeline names a core.
import json
import re
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "cores.json"
CORE = re.compile(r"[a-z][a-z0-9-]{0,31}")
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
WORKFLOW = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.ya?ml")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
TOKEN_SECRET = re.compile(r"[A-Z][A-Z0-9_]{0,60}_DISPATCH_TOKEN")
ENTRY_KEYS = {"repository", "workflow", "ref", "token_secret"}


def valid_ref(ref):
    return isinstance(ref, str) and bool(REF.fullmatch(ref)) and ".." not in ref and "//" not in ref and not ref.endswith("/")


def valid_repository(value):
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return len(parts) == 2 and bool(OWNER.fullmatch(parts[0])) and bool(REPOSITORY_NAME.fullmatch(parts[1])) and parts[1] not in (".", "..")


def valid_workflow(value):
    return isinstance(value, str) and bool(WORKFLOW.fullmatch(value))


def valid_token_secret(value):
    return isinstance(value, str) and bool(TOKEN_SECRET.fullmatch(value))


def load(path=None):
    path = Path(path) if path else DEFAULT_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("the core registry could not be read") from None
    registry = data.get("cores") if isinstance(data, dict) else None
    if not isinstance(registry, dict) or not registry:
        raise ValueError("the core registry has no cores")
    for name, entry in registry.items():
        if not CORE.fullmatch(name):
            raise ValueError("invalid core name in the registry")
        if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
            raise ValueError("core " + name + " must have exactly repository, workflow, ref and token_secret")
        if not valid_repository(entry["repository"]) or not valid_workflow(entry["workflow"]) or not valid_ref(entry["ref"]) or not valid_token_secret(entry["token_secret"]):
            raise ValueError("core " + name + " has an invalid repository, workflow, ref or token secret")
    return registry


def names(path=None):
    return sorted(load(path))


def resolve(core, path=None):
    registry = load(path)
    if not isinstance(core, str) or core not in registry:
        raise ValueError("unknown core")
    return dict(registry[core])
