"""Unit tests for k8s_configmaps module."""

import pytest

from ol_infrastructure.lib.pulumi_helper import StackInfo


@pytest.mark.parametrize(
    ("env_suffix", "expected"),
    [("production", True), ("qa", False), ("ci", False)],
)
def test_uses_cms_export_queue_only_in_production(env_suffix, expected):
    """The export queue settings and its worker exist only in production."""
    # Imported here: k8s_configmaps builds a boto client at import, which needs
    # the AWS env that the autouse set_aws_env_vars fixture sets after collection.
    from ol_infrastructure.applications.edxapp.k8s_configmaps import (  # noqa: PLC0415
        uses_cms_export_queue,
    )

    stack_info = StackInfo(
        name=env_suffix.capitalize(),
        namespace="ol-application-edxapp",
        env_prefix="mitxonline",
        env_suffix=env_suffix,
        full_name=f"organization/ol-application-edxapp/mitxonline.{env_suffix}",
        k8s_name=f"ol-application-edxapp.mitxonline.{env_suffix}",
        project_name="ol-application-edxapp",
    )

    assert uses_cms_export_queue(stack_info) is expected


class _DomainsConfig:
    def require_object(self, key):
        assert key == "domains"
        return {"lms": "courses.learn.mit.edu"}


@pytest.mark.parametrize(
    ("env_prefix", "env_suffix", "expected_queue"),
    [
        ("mitxonline", "production", "edx.cms.core.dubbing"),
        ("mitxonline", "qa", "edx.cms.core.dubbing"),
        ("mitxonline", "ci", "edx.cms.core.default"),
        ("mitx", "production", None),
    ],
)
def test_course_dubbing_settings(env_prefix, env_suffix, expected_queue):
    """COURSE_DUBBING is MITx Online only, on the dubbing queue in production/QA."""
    from ol_infrastructure.applications.edxapp.k8s_configmaps import (  # noqa: PLC0415
        course_dubbing_settings,
        uses_video_dubbing,
    )

    stack_info = StackInfo(
        name=env_suffix.capitalize(),
        namespace="ol-application-edxapp",
        env_prefix=env_prefix,
        env_suffix=env_suffix,
        full_name=f"organization/ol-application-edxapp/{env_prefix}.{env_suffix}",
        k8s_name=f"ol-application-edxapp.{env_prefix}.{env_suffix}",
        project_name="ol-application-edxapp",
    )
    mediaconvert = (
        {"mediaconvert_role_arn": "arn:aws:iam::1:role/r"}
        if uses_video_dubbing(stack_info)
        else None
    )

    settings = course_dubbing_settings(
        stack_info, _DomainsConfig(), "storage-bucket", mediaconvert
    )

    if expected_queue is None:
        assert settings == {}
    else:
        assert settings["COURSE_DUBBING"]["queue"] == expected_queue
        assert settings["COURSE_DUBBING"]["storage_prefix"] == "media/dubbed-videos"
        assert (
            settings["COURSE_DUBBING"]["mediaconvert_role_arn"]
            == "arn:aws:iam::1:role/r"
        )
