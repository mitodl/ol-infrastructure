from ol_infrastructure.applications.edxapp.k8s_configmaps import (
    LMS_DEFAULT_WORKER_CELERY_QUEUES,
)


def test_lms_worker_consumes_the_ora_workflow_queue():
    assert "edx.lms.core.ora_workflow_update" in LMS_DEFAULT_WORKER_CELERY_QUEUES
