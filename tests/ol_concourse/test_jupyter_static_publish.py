"""Guard the step that publishes course-image Jupyter static files to S3.

The bucket is shared by every course image and is the only origin the edge may
cache static files from. The properties that keep that safe: the image supplies
package versions and never bytes, only files named by their content are
published, the key is the request path below ``/user/<name>/``, and a published
key is never replaced.
"""

import base64
import gzip
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from bridge.lib.constants import JUPYTER_STATIC_BUCKET
from ol_concourse.pipelines.container_images.jupyter_courses import (
    pipeline_for_github,
    pipeline_for_s3,
)
from ol_concourse.pipelines.container_images.scripts import publish_jupyter_static
from ol_concourse.pipelines.container_images.scripts.publish_jupyter_static import (
    installed_packages,
    object_key,
    publish_file,
    release_wheel,
    static_files,
)

LAB = "jupyterlab-4.4.5.data/data/share/jupyter/lab/static"
HASH = "ab" * 10
SITE = "opt/conda/lib/python3.12/site-packages"


@pytest.mark.parametrize(
    ("wheel_path", "key"),
    [
        (f"{LAB}/main.{HASH}.js", f"static/lab/main.{HASH}.js"),
        (f"{LAB}/{HASH}.woff", f"static/lab/{HASH}.woff"),
        (f"{LAB}/4105.{HASH}.js.map", f"static/lab/4105.{HASH}.js.map"),
        (
            "jupyterlab_git-0.51.2.data/data/share/jupyter/labextensions/"
            f"@jupyterlab/git/static/remoteEntry.{HASH}.js",
            f"lab/extensions/@jupyterlab/git/static/remoteEntry.{HASH}.js",
        ),
        (f"notebook/static/4105.{HASH}.js", f"static/notebook/4105.{HASH}.js"),
        # Current releases use a 16-character hash.
        (
            "notebook/static/1053.ae46e18526c3caef.js",  # pragma: allowlist secret
            "static/notebook/1053.ae46e18526c3caef.js",  # pragma: allowlist secret
        ),
        (f"{LAB}/main.abcdef0123.js", None),
        # Not named by content, so two releases could disagree about the bytes.
        (f"{LAB}/index.html", None),
        (f"{LAB}/third-party-licenses.json", None),
        # A hash in a directory name says nothing about the file.
        (f"{LAB}/{HASH}.d/style.js", None),
        # Only the install locations Jupyter serves from.
        (f"notebook/templates/main.{HASH}.js", None),
        (f"other/notebook/static/main.{HASH}.js", None),
    ],
)
def test_object_key(wheel_path: str, key: str | None) -> None:
    assert object_key(wheel_path) == key


def _tar(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def test_installed_packages_reads_versions_and_nothing_else(tmp_path: Path) -> None:
    layers = {
        "blobs/sha256/0": _tar(
            {
                f"{SITE}/notebook-7.4.5.dist-info/METADATA": b"",
                f"{SITE}/jupyterlab_widgets-3.0.15.dist-info/METADATA": b"",
                # Not a trusted package, whatever it installs.
                f"{SITE}/evil-1.0.dist-info/METADATA": b"",
                # A bundle in the image is never read, only a version.
                f"opt/conda/share/jupyter/lab/static/main.{HASH}.js": b"planted",
            }
        ),
        "blobs/sha256/1": gzip.compress(
            _tar({f"./{SITE}/JupyterLab-4.4.5.dist-info/METADATA": b""})
        ),
    }
    manifest = json.dumps([{"Layers": list(layers)}]).encode()
    image = tmp_path / "image.tar"
    image.write_bytes(_tar(layers | {"manifest.json": manifest}))

    assert installed_packages(str(image)) == {
        ("notebook", "7.4.5"),
        ("jupyterlab-widgets", "3.0.15"),
        ("jupyterlab", "4.4.5"),
    }


def _wheel(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def test_static_files_keeps_only_content_named_static_files() -> None:
    wheel = _wheel(
        {
            f"notebook/static/main.{HASH}.js": b"bundle",
            "notebook/static/third-party-licenses.json": b"{}",
            "notebook/app.py": b"",
        }
    )

    assert static_files(wheel) == {f"static/notebook/main.{HASH}.js": b"bundle"}


def _pypi(monkeypatch: pytest.MonkeyPatch, wheel: bytes, sha256: str) -> list[str]:
    """Serve one release with one pure wheel; return the URLs that get fetched."""
    release = {
        "urls": [
            {"filename": "notebook-7.4.5.tar.gz", "url": "sdist", "digests": {}},
            {
                "filename": "notebook-7.4.5-py3-none-any.whl",
                "url": "https://files.pythonhosted.org/notebook.whl",
                "digests": {"sha256": sha256},
            },
        ]
    }
    fetched = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        return wheel if url.endswith(".whl") else json.dumps(release).encode()

    monkeypatch.setattr(publish_jupyter_static, "fetch", fetch)
    return fetched


def test_release_wheel_comes_from_pypi(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = _pypi(monkeypatch, b"wheel", hashlib.sha256(b"wheel").hexdigest())

    assert release_wheel("notebook", "7.4.5") == b"wheel"
    assert fetched == [
        "https://pypi.org/pypi/notebook/7.4.5/json",
        "https://files.pythonhosted.org/notebook.whl",
    ]


def test_release_wheel_rejects_a_digest_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pypi(monkeypatch, b"wheel", hashlib.sha256(b"another wheel").hexdigest())

    with pytest.raises(ValueError, match="does not match"):
        release_wheel("notebook", "7.4.5")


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
