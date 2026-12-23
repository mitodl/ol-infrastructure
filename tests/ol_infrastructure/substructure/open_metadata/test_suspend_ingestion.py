"""``suspend_ingestion`` must not suspend the job that enforces roles and admin access.

The stack's ``__main__`` reads stack references when imported, so these tests
compile ``_make_cronjob`` out of its source and read its calls from the tree.
"""

import ast
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from ol_infrastructure.substructure import open_metadata

TREE = ast.parse((Path(open_metadata.__path__[0]) / "__main__.py").read_text())
MAKE_CRONJOB = next(
    node
    for node in TREE.body
    if isinstance(node, ast.FunctionDef) and node.name == "_make_cronjob"
)


def _suspend(*, suspend_ingestion: bool, **kwargs: Any) -> bool:
    """Return the ``suspend`` value ``_make_cronjob`` gives the CronOMJob."""
    namespace: dict[str, Any] = {
        node.id: MagicMock()
        for node in ast.walk(MAKE_CRONJOB)
        if isinstance(node, ast.Name)
        and node.id not in {"str", "bool", "dict", "list", "object"}
    }
    namespace["om_config"].get_bool.side_effect = lambda key, default: (
        suspend_ingestion if key == "suspend_ingestion" else default
    )
    module = ast.Module(body=[MAKE_CRONJOB], type_ignores=[])
    exec(compile(module, "__main__.py", "exec"), namespace)  # noqa: S102
    namespace["_make_cronjob"](
        name="job", schedule="0 0 * * *", python_script="", **kwargs
    )
    custom_resource = namespace["kubernetes"].apiextensions.CustomResource
    return custom_resource.call_args.kwargs["spec"]["suspend"]


@pytest.mark.parametrize(
    ("suspend_ingestion", "kwargs", "expected"),
    [
        (True, {}, True),
        (True, {"ingestion": False}, False),
        (False, {}, False),
        (False, {"ingestion": False}, False),
    ],
)
def test_suspend_ingestion_only_suspends_ingestion_jobs(
    *, suspend_ingestion: bool, kwargs: dict[str, bool], expected: bool
) -> None:
    """The flag suspends a job unless the job opts out with ``ingestion=False``."""
    assert _suspend(suspend_ingestion=suspend_ingestion, **kwargs) is expected


def test_only_the_keycloak_sync_is_exempt() -> None:
    """No other job may opt out, and the sync must."""
    exempt = [
        ast.literal_eval(keywords["name"])
        for call in ast.walk(TREE)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "_make_cronjob"
        and "ingestion"
        in (keywords := {keyword.arg: keyword.value for keyword in call.keywords})
    ]
    assert exempt == ["team-keycloak-sync"]
