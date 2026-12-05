# Fetch guest images from the private image bucket onto the runner, check them against the digests pinned in git,
# time them, and point the Terraform inputs at the local copy.
import datetime
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.qcow2"
# The Terraform inputs name an image as image://<name>.qcow2. The bucket, the region and the credentials come from
# the runner's configuration, never from the inputs.
IMAGE_URL = re.compile(r"image://(" + NAME + ")")
PINNED_LINE = re.compile(r"([0-9a-f]{64})  (" + NAME + ")")
BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]{1,2}")
# Only the tests set an endpoint: a fake bucket on a loopback port, addressed path-style over plain HTTP.
ENDPOINT = re.compile(r"http://127\.0\.0\.1:[0-9]{2,5}")
DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / "images.sha256"
MAX_BYTES = 20 << 30
CHUNK = 1 << 20
# Seconds one request to the bucket may take.
HTTP_TIMEOUT_S = 60
# Seconds a presigned request stays valid. S3 checks it when the request arrives, not while the body streams.
PRESIGN_EXPIRES_S = 900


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
    # Only image:// references are fetched; anything else stays with the provider.
    if variables["mode"] == "hcl":
        candidates = re.findall(r'"([^"]+)"', variables["value"])
    else:
        candidates = list(_strings(variables["value"]))
    found = []
    for candidate in candidates:
        if not candidate.startswith("image://"):
            continue
        if not IMAGE_URL.fullmatch(candidate):
            raise FetchError("malformed image reference")
        if candidate not in found:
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


def load_manifest(path):
    """The pinned digests: one '<sha256>  <name>.qcow2' line per image, the format of sha256sum."""
    label = Path(path).name
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise FetchError("cannot read " + label) from error
    pinned = {}
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        match = PINNED_LINE.fullmatch(line)
        if not match:
            raise FetchError("%s line %d is not '<sha256>  <name>.qcow2'" % (label, number))
        digest, name = match.groups()
        if name in pinned:
            raise FetchError("%s pins %s twice" % (label, name))
        pinned[name] = digest
    if not pinned:
        raise FetchError(label + " pins no image")
    return pinned


def _quote(text):
    return urllib.parse.quote(text, safe="")


def _sign(key, text):
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def presigned_get(base, host, path, region, credentials, moment, expires=PRESIGN_EXPIRES_S):
    """A URL that reads one S3 object, signed in its query string (AWS Signature Version 4, unsigned payload, host header only)."""
    access_key, secret_key, token = credentials
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    day = stamp[:8]
    scope = "/".join((day, region, "s3", "aws4_request"))
    uri = urllib.parse.quote(path, safe="/")
    query = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": access_key + "/" + scope, "X-Amz-Date": stamp,
             "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host"}
    if token:
        query["X-Amz-Security-Token"] = token
    canonical_query = "&".join(_quote(name) + "=" + _quote(value) for name, value in sorted(query.items()))
    request = "\n".join(("GET", uri, canonical_query, "host:" + host + "\n", "host", "UNSIGNED-PAYLOAD"))
    to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode("utf-8")).hexdigest()))
    key = _sign(("AWS4" + secret_key).encode("utf-8"), day)
    for part in (region, "s3", "aws4_request"):
        key = _sign(key, part)
    signature = hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return "%s%s?%s&X-Amz-Signature=%s" % (base, uri, canonical_query, signature)


def object_url(bucket, name, region, credentials, moment, endpoint=None):
    key = "images/" + name
    if endpoint is None:
        host = "%s.s3.%s.amazonaws.com" % (bucket, region)
        return presigned_get("https://" + host, host, "/" + key, region, credentials, moment)
    return presigned_get(endpoint, endpoint.split("//", 1)[1], "/%s/%s" % (bucket, key), region, credentials, moment)


def _release(error):
    # An HTTPError keeps the response open until it is closed.
    if isinstance(error, urllib.error.HTTPError):
        error.close()


def _why(error):
    # A short reason for a failed request. The URL carries the session token, so it never goes into a message.
    if isinstance(error, urllib.error.HTTPError):
        try:
            found = re.search(rb"<Code>([A-Za-z]{3,40})</Code>", error.read(2048))
        except (OSError, http.client.HTTPException):
            found = None
        return "HTTP %d%s" % (error.code, " " + found.group(1).decode("ascii") if found else "")
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return type(reason if isinstance(reason, BaseException) else error).__name__


def fetch_image(url, directory, pinned, environ=None):
    """Download image://<name> from the bucket and keep it only if it hashes to the digest pinned for that name.

    The bucket (ODIM_IMAGE_BUCKET), the region (AWS_REGION) and the role session (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,
    AWS_SESSION_TOKEN) come from the environment. The role may only read images/*; the pin is what makes the bytes trusted.
    """
    match = IMAGE_URL.fullmatch(url)
    if not match:
        raise FetchError("not an image reference")
    name = match.group(1)
    if name not in pinned:
        raise FetchError(name + " has no digest in images.sha256")
    environ = os.environ if environ is None else environ
    bucket, region = environ.get("ODIM_IMAGE_BUCKET", "").strip(), environ.get("AWS_REGION", "").strip()
    credentials = tuple(environ.get(key, "") for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"))
    missing = [label for label, found in (("ODIM_IMAGE_BUCKET", BUCKET.fullmatch(bucket)), ("ODIM_AWS_REGION", REGION.fullmatch(region)),
                                          ("ODIM_AWS_ROLE_ARN", all(credentials))) if not found]
    if missing:
        raise FetchError("the image bucket is not set up, check the repository secrets " + ", ".join(missing))
    endpoint = environ.get("AWS_ENDPOINT_URL_S3") or None
    if endpoint is not None and not ENDPOINT.fullmatch(endpoint):
        raise FetchError("unexpected S3 endpoint")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / name
    signed = object_url(bucket, name, region, credentials, datetime.datetime.now(datetime.timezone.utc), endpoint)
    digest = hashlib.sha256()
    total = 0
    started = time.monotonic()
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as out, urllib.request.urlopen(signed, timeout=HTTP_TIMEOUT_S) as response:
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
        if digest.hexdigest() != pinned[name]:
            raise FetchError("checksum mismatch for " + name)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
        reason = _why(error)
        _release(error)
        target.unlink(missing_ok=True)
        raise FetchError("download of %s failed (%s)" % (name, reason)) from None
    except FetchError:
        target.unlink(missing_ok=True)
        raise
    return {"name": name, "path": str(target), "bytes": total, "seconds": round(seconds, 3), "mb_per_s": round(total / seconds / 1e6, 2), "sha256": digest.hexdigest(), "verified": True}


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
