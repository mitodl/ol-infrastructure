"""Guard the step that publishes course-image Jupyter static files to S3.

The bucket is shared by every course image and is the only origin the edge may
cache static files from. The properties that keep that safe: only files named
by their content are published, the key is the request path below
``/user/<name>/``, and a published key is never replaced.
"""

import base64
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from bridge.lib.constants import JUPYTER_STATIC_BUCKET
from ol_concourse.pipelines.container_images.jupyter_courses import (
    pipeline_for_github,
    pipeline_for_s3,
)
from ol_concourse.pipelines.container_images.scripts.publish_jupyter_static import (
    object_key,
    publish_file,
    static_files,
)

LAB = "opt/conda/share/jupyter/lab/static"
NOTEBOOK = "opt/conda/lib/python3.12/site-packages/notebook/static"
HASH = "ab" * 10


@pytest.mark.parametrize(
    ("image_path", "key"),
    [
        (f"{LAB}/main.{HASH}.js", f"static/lab/main.{HASH}.js"),
        (f"{LAB}/{HASH}.woff", f"static/lab/{HASH}.woff"),
        (f"{LAB}/4105.{HASH}.js.map", f"static/lab/4105.{HASH}.js.map"),
        (
            "opt/conda/share/jupyter/labextensions/@jupyterlab/git/static/"
            f"remoteEntry.{HASH}.js",
            f"lab/extensions/@jupyterlab/git/static/remoteEntry.{HASH}.js",
        ),
        (f"{NOTEBOOK}/4105.{HASH}.js", f"static/notebook/4105.{HASH}.js"),
        # The Python version in the path differs between images.
        (
            f"usr/lib/python3.14/site-packages/notebook/static/4105.{HASH}.js",
            f"static/notebook/4105.{HASH}.js",
        ),
        # Not named by content, so two images could disagree about the bytes.
        (f"{LAB}/index.html", None),
        (f"{LAB}/third-party-licenses.json", None),
        ("opt/conda/lib/python3.12/site-packages/jupyter_server/static/logo.png", None),
        # A hash in a directory name says nothing about the file.
        (f"{LAB}/{HASH}.d/style.js", None),
        (f"home/jovyan/work/main.{HASH}.js", None),
    ],
)
def test_object_key(image_path: str, key: str | None) -> None:
    assert object_key(image_path) == key


def _layer(entries: dict[str, bytes | str | None], *, compress: bool = False) -> bytes:
    """Build a layer: bytes is a file, str a hardlink to that path, None a whiteout."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as layer:
        for name, content in entries.items():
            info = tarfile.TarInfo(name)
            data = content if isinstance(content, bytes) else b""
            if isinstance(content, str):
                info.type = tarfile.LNKTYPE
                info.linkname = content
            info.size = len(data)
            layer.addfile(info, io.BytesIO(data))
    return gzip.compress(buffer.getvalue()) if compress else buffer.getvalue()


def _image(tmp_path: Path, layers: list[bytes]) -> str:
    names = [f"blobs/sha256/{index}" for index in range(len(layers))]
    blobs = dict(zip(names, layers, strict=True))
    blobs["manifest.json"] = json.dumps([{"Layers": names}]).encode()
    path = tmp_path / "image.tar"
    with tarfile.open(path, mode="w") as image:
        for name, blob in blobs.items():
            info = tarfile.TarInfo(name)
            info.size = len(blob)
            image.addfile(info, io.BytesIO(blob))
    return str(path)


def test_static_files_reads_what_the_final_filesystem_holds(tmp_path: Path) -> None:
    image = _image(
        tmp_path,
        [
            _layer(
                {
                    f"{LAB}/kept.{HASH}.js": b"kept",
                    f"{LAB}/deleted.{HASH}.js": b"deleted",
                    f"{LAB}/replaced.{HASH}.js": b"old",
                    f"{LAB}/index.html": b"not published",
                    f"{NOTEBOOK}/wiped.{HASH}.js": b"wiped",
                }
            ),
            _layer(
                {
                    f"{LAB}/.wh.deleted.{HASH}.js": None,
                    f"{LAB}/replaced.{HASH}.js": b"new",
                    f"{NOTEBOOK}/.wh..wh..opq": None,
                    f"{NOTEBOOK}/added.{HASH}.js": b"added",
                    # conda: the cache holds the data, the install is a link.
                    f"opt/conda/pkgs/x/linked.{HASH}.js": b"linked",
                    f"./{LAB}/linked.{HASH}.js": f"opt/conda/pkgs/x/linked.{HASH}.js",
                },
                compress=True,
            ),
        ],
    )

    assert static_files(image) == {
        f"static/lab/kept.{HASH}.js": b"kept",
        f"static/lab/replaced.{HASH}.js": b"new",
        f"static/lab/linked.{HASH}.js": b"linked",
        f"static/notebook/added.{HASH}.js": b"added",
    }


def test_static_files_rejects_two_contents_for_one_key(tmp_path: Path) -> None:
    image = _image(
        tmp_path,
        [
            _layer(
                {
                    f"{LAB}/main.{HASH}.js": b"one",
                    f"usr/local/share/jupyter/lab/static/main.{HASH}.js": b"two",
                }
            )
        ],
    )

    with pytest.raises(ValueError, match=f"static/lab/main.{HASH}.js"):
        static_files(image)


class FakeBucket:
    """The S3 calls publish_file makes, with If-None-Match honoured."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})
        self.puts: list[dict[str, Any]] = []
        self.appears_before_put: dict[str, bytes] = {}

    def head_object(self, *, Key: str, **_: Any) -> dict[str, str]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        digest = hashlib.sha256(self.objects[Key]).digest()
        return {"ChecksumSHA256": base64.b64encode(digest).decode()}

    def put_object(self, *, Key: str, Body: bytes, **kwargs: Any) -> None:
        self.objects.update(self.appears_before_put)
        self.puts.append({"Key": Key, **kwargs})
        if Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body


KEY = f"static/lab/main.{HASH}.js"


def test_publish_uploads_a_missing_key_conditionally() -> None:
    bucket = FakeBucket()

    assert publish_file(bucket, "b", KEY, b"content") == "uploaded"
    assert bucket.objects == {KEY: b"content"}
    # The bucket policy refuses a put without If-None-Match.
    assert bucket.puts[0]["IfNoneMatch"] == "*"
    assert bucket.puts[0]["ContentType"] == "text/javascript"


def test_publish_leaves_an_existing_key_alone() -> None:
    same = FakeBucket({KEY: b"content"})
    different = FakeBucket({KEY: b"other image's bytes"})

    assert publish_file(same, "b", KEY, b"content") == "present"
    assert publish_file(different, "b", KEY, b"content") == "conflict"
    assert same.puts == different.puts == []
    assert different.objects == {KEY: b"other image's bytes"}


def test_publish_does_not_overwrite_a_key_that_appears_mid_upload() -> None:
    bucket = FakeBucket()
    bucket.appears_before_put = {KEY: b"other image's bytes"}

    assert publish_file(bucket, "b", KEY, b"content") == "conflict"
    assert bucket.objects == {KEY: b"other image's bytes"}


@pytest.mark.parametrize("build_pipeline", [pipeline_for_github, pipeline_for_s3])
def test_both_pipeline_bodies_publish_after_pushing_the_image(
    build_pipeline: Any,
) -> None:
    rendered = json.loads(
        build_pipeline().model_dump_json(by_alias=True, exclude_none=True)
    )
    (job,) = rendered["jobs"]
    steps = [
        step.get("task") or step.get("put") or step.get("get") for step in job["plan"]
    ]

    # After the put, so a publish failure never holds back a course image.
    assert steps[-2:] == ["course_image", "publish-jupyter-static"]
    config = job["plan"][-1]["config"]
    assert config["inputs"] == [{"name": "image"}]
    assert config["params"]["STATIC_BUCKET"] == JUPYTER_STATIC_BUCKET
    assert config["run"]["args"][-1] == "image/image.tar"
    compile(config["run"]["args"][1], "publish_jupyter_static.py", "exec")
