# Fetch guest images from the host's loopback image server (reached through the CI tunnel) onto the runner,
# time and verify them, and point the Terraform inputs at the local copy.
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

IMAGE_URL = re.compile(r"http://127\.0\.0\.1:[0-9]{2,5}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.qcow2")
MAX_BYTES = 20 << 30
CHUNK = 1 << 20
# Seconds one request to the image server may take.
HTTP_TIMEOUT_S = 60


class FetchError(Exception):
    pass


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def find_image_urls(variables):
    # Only loopback image-server URLs are fetched; anything else stays with the provider.
    if variables["mode"] == "hcl":
        candidates = re.findall(r'"([^"]+)"', variables["value"])
    else:
        candidates = list(_strings(variables["value"]))
    found = []
    for candidate in candidates:
        if IMAGE_URL.fullmatch(candidate) and candidate not in found:
            found.append(candidate)
    return found


def apply_image_map(variables, mapping):
    if not mapping:
        return variables
    if variables["mode"] == "hcl":
        text = variables["value"]
        for url, path in mapping.items():
            text = text.replace('"' + url + '"', '"' + path + '"')
        return {"mode": "hcl", "value": text}

    def walk(value):
        if isinstance(value, str):
            return mapping.get(value, value)
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return {"mode": "json", "value": walk(variables["value"])}


def _release(error):
    # An HTTPError keeps the response open until it is closed.
    if isinstance(error, urllib.error.HTTPError):
        error.close()


def _get(url, limit):
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as response:
            return response.read(limit + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
        _release(error)
        raise FetchError("could not read " + url.rsplit("/", 1)[-1]) from error


def fetch_image(url, directory):
    if not IMAGE_URL.fullmatch(url):
        raise FetchError("not an image-server URL")
    name = url.rsplit("/", 1)[1]
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    expected_line = _get(url + ".sha256", 4096).decode("ascii", "replace").split()
    if len(expected_line) != 2 or not re.fullmatch(r"[0-9a-f]{64}", expected_line[0]) or expected_line[1] != name:
        raise FetchError("missing or malformed checksum file for " + name)
    target = directory / name
    digest = hashlib.sha256()
    total = 0
    started = time.monotonic()
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as out, urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as response:
            while True:
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise FetchError("image larger than the allowed size")
                digest.update(chunk)
                out.write(chunk)
        seconds = max(time.monotonic() - started, 1e-6)
        if digest.hexdigest() != expected_line[0]:
            raise FetchError("checksum mismatch for " + name)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
        _release(error)
        target.unlink(missing_ok=True)
        raise FetchError("download of " + name + " failed") from error
    except FetchError:
        target.unlink(missing_ok=True)
        raise
    return {"name": name, "url": url, "path": str(target), "bytes": total, "seconds": round(seconds, 3), "mb_per_s": round(total / seconds / 1e6, 2), "sha256": digest.hexdigest(), "verified": True}


def load_map(directory):
    path = Path(directory) / "image-map.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {url: local for url, local in data.items() if IMAGE_URL.fullmatch(url) and isinstance(local, str) and local.startswith("/")}


def save_map(directory, mapping):
    path = Path(directory) / "image-map.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(mapping, stream)
