"""Unit tests for k8s_configmaps module."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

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


@pytest.mark.parametrize("deployment", ["mitx", "mitx-staging", "mitxonline", "xpro"])
def test_service_config_sources_have_matching_merge_semantics(
    monkeypatch: pytest.MonkeyPatch, deployment: str
) -> None:
    """Concatenation and deep merge must agree on service features and schedules."""
    k8s_configmaps = import_module(
        "ol_infrastructure.applications.edxapp.k8s_configmaps"
    )
    config_builder = import_module(
        "ol_infrastructure.applications.edxapp.config_builder"
    )

    config = Mock()
    config.require.side_effect = lambda key: f"{key}.example"
    config.require_object.return_value = {
        "lms": "lms.example",
        "studio": "studio.example",
        "preview": "preview.example",
    }
    config.get.return_value = None
    config.get_bool.return_value = False
    config.get_object.side_effect = lambda _key, default=None: default
    monkeypatch.setattr(k8s_configmaps, "Config", Mock(return_value=config))
    output = Mock()
    output.from_input.side_effect = lambda value: value
    output.all.side_effect = lambda **values: SimpleNamespace(
        apply=lambda callback: callback(values)
    )
    monkeypatch.setattr(k8s_configmaps, "Output", output)
    monkeypatch.setattr(
        k8s_configmaps.kubernetes.core.v1,
        "ConfigMap",
        lambda _name, **values: SimpleNamespace(**values),
    )
    stack_info = StackInfo(
        name="CI",
        namespace="ol-application-edxapp",
        env_prefix=deployment,
        env_suffix="ci",
        full_name=f"organization/ol-application-edxapp/{deployment}.CI",
        k8s_name=f"ol-application-edxapp.{deployment}.ci",
        project_name="ol-application-edxapp",
    )
    configmaps = k8s_configmaps.create_k8s_configmaps(
        stack_info,
        "openedx",
        {},
        config,
        Mock(address="cache.example"),
        Mock(require_output=Mock(return_value="notes.example")),
        None,
    )
    general_yaml = configmaps.general.data["50-general-config.yaml"]
    general = yaml.safe_load(general_yaml)
    cms = yaml.safe_load(configmaps.cms_general.data["71-cms-general-config.yaml"])
    lms = yaml.safe_load(configmaps.lms_general.data["81-lms-general-config.yaml"])
    expected_general = config_builder.build_general_config(deployment)
    assert "FEATURES" not in general
    assert "CELERYBEAT_SCHEDULE" not in general
    for service in (lms, cms):
        assert service["FEATURES"] == {
            **expected_general["FEATURES"],
            **(
                {
                    "ENABLE_INSTRUCTOR_BACKGROUND_TASKS": True,
                    "MAX_PROBLEM_RESPONSES_COUNT": 10000,
                }
                if deployment in ("mitx", "mitx-staging")
                else {}
            ),
        }
        assert yaml.safe_load(
            general_yaml + yaml.safe_dump(service)
        ) == config_builder.deep_merge(general, service)
    assert lms["MAILCHIMP_NEW_USER_LIST_ID"] == ""
    if deployment in ("mitx", "mitxonline"):
        assert set(lms["CELERYBEAT_SCHEDULE"]) == {"sync_canvas_due_dates"}
    else:
        assert lms.get("CELERYBEAT_SCHEDULE") == expected_general.get(
            "CELERYBEAT_SCHEDULE"
        )
    assert cms.get("CELERYBEAT_SCHEDULE") == expected_general.get("CELERYBEAT_SCHEDULE")
    interpolated = yaml.safe_load(
        configmaps.interpolated.data["60-interpolated-config.yaml"]
    )
    assert interpolated["CMS_BASE_URL"] == "https://studio.example"
    assert interpolated["LMS_BASE_URL"] == "https://lms.example"
