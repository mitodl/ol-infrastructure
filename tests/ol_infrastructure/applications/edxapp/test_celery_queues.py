"""Unit tests for edxapp celery queue subscriptions."""


def test_lms_worker_consumes_the_ora_workflow_queue():
    # Imported here: k8s_configmaps builds a boto client at import, which needs
    # the AWS env that the autouse set_aws_env_vars fixture sets after collection.
    from ol_infrastructure.applications.edxapp.k8s_configmaps import (  # noqa: PLC0415
        LMS_DEFAULT_WORKER_CELERY_QUEUES,
    )

    assert "edx.lms.core.ora_workflow_update" in LMS_DEFAULT_WORKER_CELERY_QUEUES
