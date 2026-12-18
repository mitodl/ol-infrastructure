from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION

from .base import BASE_STATEMENTS, WORKER_LIFECYCLE_ACTIONS

# base without the lifecycle actions on every worker pool's ASG, for a pool with
# a vault_policy_file: its builds run code that shouldn't be able to replace
# another pool's workers. __main__.py grants the pool WORKER_LIFECYCLE_ACTIONS
# on its own ASG.
__all__ = ["WORKER_LIFECYCLE_ACTIONS", "policy_definition"]

policy_definition = {
    "Version": IAM_POLICY_VERSION,
    "Statement": BASE_STATEMENTS,
}
