"""Publish the Jupyter static bundles a course image ships to S3.

Runs in Concourse as ``python3 -c <this file> image/image.tar`` after the image
build, with ``STATIC_BUCKET`` set.

The bucket is the only origin the edge may cache Jupyter static files from: a
learner can rewrite the copies in their own pod. An object's key is the request
path with ``/user/<name>/`` removed, and every course image publishes into that
one namespace. So nothing is copied from the image, which a course repository
controls: the image only says which versions of the packages below it has, and
the files come from those releases on PyPI. Only files whose name carries a
webpack content hash are published, because the same path in two releases must
mean the same bytes, and a key is never overwritten. Anything else stays with
the pod.
"""

import base64
import hashlib
import io
import json
import mimetypes
import os
import re
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import boto3
from botocore.exceptions import ClientError

# The PyPI projects whose static files are published, by normalized name. A
# project listed here can publish any key, so list only ones we trust to serve
# JavaScript to every learner.
TRUSTED_PACKAGES = frozenset(
    {
        "ipympl",
        "jupyterlab",
        "jupyterlab-git",
        "jupyterlab-pygments",
        "jupyterlab-widgets",
        "nbdime",
        "notebook",
    }
)
# Path inside a wheel -> key prefix. The key is also the URL path below
# /user/<name>/.
STATIC_ROOTS = (
    (re.compile(r"^[^/]+\.data/data/share/jupyter/lab/static/(.+)"), "static/lab/"),
    (
        re.compile(r"^[^/]+\.data/data/share/jupyter/labextensions/(.+)"),
        "lab/extensions/",
    ),
    (re.compile(r"^notebook/static/(.+)"), "static/notebook/"),
)
# webpack's [contenthash]: 4105.5144c29f0bbce103fec4.js, 1cb1c39ea642f26a4dfe.woff.
# 20 characters up to JupyterLab 4.4 and Notebook 7.4, 16 in current releases.
HASHED_NAME = re.compile(r"(?:^|[.\-_])[0-9a-f]{16,}\.")
INSTALLED_PACKAGE = re.compile(
    r"(?:^|/)site-packages/([A-Za-z0-9_.]+)-([A-Za-z0-9_.!+]+)\.dist-info/METADATA$"
)
CACHE_CONTROL = "public, max-age=31536000, immutable"


def object_key(wheel_path: str) -> str | None:
    """Return the key a wheel's file is published under, or None if it is not."""
    if not HASHED_NAME.search(wheel_path.rpartition("/")[2]):
        return None
    for pattern, prefix in STATIC_ROOTS:
        if match := pattern.search(wheel_path):
            return prefix + match.group(1)
    return None


def installed_packages(image_tar: str) -> set[tuple[str, str]]:
    """Return (name, version) of each trusted package in a ``docker save`` tarball.

    Every layer counts, including a version a later layer uninstalls: publishing
    a release the image no longer has is harmless.
    """
    found = set()
    with tarfile.open(image_tar) as image:
        manifest_file = image.extractfile("manifest.json")
        if manifest_file is None:
            msg = f"{image_tar} has no manifest.json file"
            raise ValueError(msg)
        manifest = json.load(manifest_file)
        for layer_name in manifest[0]["Layers"]:
            with tarfile.open(
                fileobj=image.extractfile(layer_name), mode="r:*"
            ) as layer:
                for member in layer:
                    if match := INSTALLED_PACKAGE.search(member.name):
                        name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
                        if name in TRUSTED_PACKAGES:
                            found.add((name, match.group(2)))
    return found


def fetch(url: str) -> bytes:
    """Return the body of a PyPI URL."""
    with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310
        return response.read()


def release_wheel(name: str, version: str) -> bytes | None:
    """Return a release's pure-Python wheel from PyPI, or None if it has none."""
    try:
        release = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
    except urllib.error.HTTPError as error:
        if error.code != 404:  # noqa: PLR2004
            raise
        return None
    for file in release["urls"]:
        if file["filename"].endswith("-none-any.whl"):
            wheel = fetch(file["url"])
            if hashlib.sha256(wheel).hexdigest() != file["digests"]["sha256"]:
                msg = f"{file['filename']} does not match its PyPI digest"
                raise ValueError(msg)
            return wheel
    return None


def static_files(wheel: bytes) -> dict[str, bytes]:
    """Return {key: content} for the publishable files in a wheel."""
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        return {
            key: archive.read(path)
            for path in archive.namelist()
            if (key := object_key(path))
        }


def publish_file(s3: Any, bucket: str, key: str, content: bytes) -> str:
    """Upload one file unless its key exists. Return uploaded, present or conflict."""
    checksum = base64.b64encode(hashlib.sha256(content).digest()).decode()
    try:
        existing = s3.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    except ClientError as error:
        if error.response["Error"]["Code"] != "404":
            raise
        existing = None
    if existing is None:
        try:
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=content,
                # The bucket policy rejects a put without this, and with it S3
                # rejects a put to a key that exists.
                IfNoneMatch="*",
                ChecksumSHA256=checksum,
                ContentType=mimetypes.guess_type(key)[0] or "application/octet-stream",
                CacheControl=CACHE_CONTROL,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "PreconditionFailed":
                raise
            # Another build published the key between the head and the put.
            existing = s3.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        else:
            return "uploaded"
    return "present" if existing.get("ChecksumSHA256") == checksum else "conflict"


def main() -> int:
    """Publish for the image tarball named on the command line; fail on a conflict."""
    bucket = os.environ["STATIC_BUCKET"]
    files: dict[str, bytes] = {}
    for name, version in sorted(installed_packages(sys.argv[1])):
        wheel = release_wheel(name, version)
        found = static_files(wheel) if wheel else {}
        sys.stdout.write(f"{name} {version}: {len(found)} files\n")
        for key, content in found.items():
            if files.setdefault(key, content) != content:
                msg = f"two packages in this image ship {key} with different content"
                raise ValueError(msg)
    s3 = boto3.client("s3")
    with ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = dict(
            zip(
                files,
                pool.map(lambda key: publish_file(s3, bucket, key, files[key]), files),
                strict=True,
            )
        )
    conflicts = sorted(
        key for key, outcome in outcomes.items() if outcome == "conflict"
    )
    counts = {
        outcome: list(outcomes.values()).count(outcome)
        for outcome in ("uploaded", "present", "conflict")
    }
    sys.stdout.write(f"s3://{bucket}: {len(files)} files, {counts}\n")
    for key in conflicts:
        sys.stderr.write(
            f"CONFLICT: {key} is already published with different content. It was "
            "not overwritten, so the edge would serve this image the wrong bytes.\n"
        )
    return 1 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
