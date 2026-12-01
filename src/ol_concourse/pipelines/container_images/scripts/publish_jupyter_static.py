"""Publish a course image's Jupyter static bundles to S3.

Runs in Concourse as ``python3 -c <this file> image/image.tar`` after the image
build, with ``STATIC_BUCKET`` set.

The bucket is the only origin the edge may cache Jupyter static files from: a
learner can rewrite the copies in their own pod. An object's key is the request
path with ``/user/<name>/`` removed. Every image publishes into the same
namespace, so only files whose name carries a webpack content hash are
published -- for those the name identifies the bytes -- and a key is never
overwritten. Anything else stays with the pod.
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import boto3
from botocore.exceptions import ClientError

# Path inside the image -> key prefix. The key is also the URL path below
# /user/<name>/.
STATIC_ROOTS = (
    (re.compile(r"(?:^|/)share/jupyter/lab/static/(.+)"), "static/lab/"),
    (re.compile(r"(?:^|/)share/jupyter/labextensions/(.+)"), "lab/extensions/"),
    (re.compile(r"(?:^|/)site-packages/notebook/static/(.+)"), "static/notebook/"),
    (re.compile(r"(?:^|/)site-packages/jupyter_server/static/(.+)"), "static/"),
)
# webpack's [contenthash]: 4105.5144c29f0bbce103fec4.js, 1cb1c39ea642f26a4dfe.woff
HASHED_NAME = re.compile(r"(?:^|[.\-_])[0-9a-f]{20}\.")
OPAQUE_MARKER = ".wh..wh..opq"
WHITEOUT_PREFIX = ".wh."
CACHE_CONTROL = "public, max-age=31536000, immutable"


def object_key(image_path: str) -> str | None:
    """Return the key a file is published under, or None if it is not published."""
    if not HASHED_NAME.search(image_path.rpartition("/")[2]):
        return None
    for pattern, prefix in STATIC_ROOTS:
        if match := pattern.search(image_path):
            return prefix + match.group(1)
    return None


def removed_by(layer_paths: list[str]) -> list[str]:
    """Return the paths a layer's whiteout entries delete from lower layers.

    Each one removes that path and everything under it. An opaque marker names
    its directory, which only ever holds files from lower layers here.
    """
    removed = []
    for path in layer_paths:
        parent, _, name = path.rpartition("/")
        if name == OPAQUE_MARKER:
            removed.append(parent)
        elif name.startswith(WHITEOUT_PREFIX):
            target = name.removeprefix(WHITEOUT_PREFIX)
            removed.append(f"{parent}/{target}" if parent else target)
    return removed


def read_layer(layer: tarfile.TarFile) -> tuple[list[str], dict[str, bytes]]:
    """Return the paths a layer removes and the publishable files it adds."""
    members = {member.name.removeprefix("./"): member for member in layer}
    wanted = []
    for path, member in members.items():
        if object_key(path) is None or member.name.rpartition("/")[2].startswith(
            WHITEOUT_PREFIX
        ):
            continue
        # conda hardlinks installed files to its package cache, so the copy
        # under share/jupyter is often a link entry with no data of its own.
        source: tarfile.TarInfo | None = member
        if member.islnk():
            source = members.get(member.linkname.removeprefix("./"))
        if source is None or not source.isreg():
            sys.stderr.write(f"skipped, not a regular file: {path}\n")
            continue
        wanted.append((source.offset_data, path, source))
    files = {}
    # In offset order, so a compressed layer is read through once.
    for _, path, source in sorted(wanted, key=lambda entry: entry[0]):
        files[path] = layer.extractfile(source).read()  # type: ignore[union-attr]
    return removed_by(list(members)), files


def static_files(image_tar: str) -> dict[str, bytes]:
    """Return {key: content} for the publishable files in a ``docker save`` tarball."""
    by_path: dict[str, bytes] = {}
    with tarfile.open(image_tar) as image:
        manifest = json.load(image.extractfile("manifest.json"))  # type: ignore[arg-type]
        for layer_name in manifest[0]["Layers"]:
            with tarfile.open(
                fileobj=image.extractfile(layer_name), mode="r:*"
            ) as layer:
                removed, added = read_layer(layer)
            by_path = {
                path: content
                for path, content in by_path.items()
                if not any(
                    path == gone or path.startswith(f"{gone}/") for gone in removed
                )
            } | added

    by_key: dict[str, bytes] = {}
    for path, content in by_path.items():
        key = object_key(path)
        if key and by_key.setdefault(key, content) != content:
            msg = f"two files in this image map to {key} with different content"
            raise ValueError(msg)
    return by_key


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
    """Publish the image tarball named on the command line; fail on a conflict."""
    bucket = os.environ["STATIC_BUCKET"]
    files = static_files(sys.argv[1])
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
