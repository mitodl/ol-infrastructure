"""Python shared by local-dev's Pulumi programs, scripts and tests.

Only code with no production counterpart belongs here: local-dev's own root
CA, the k3d plumbing that renders an app's deployed ``definition.py``, the
worktree frontend slots. Anything that changes how an app runs goes in its
``definition.py``, parameterized where local-dev needs a different value, so
local-dev and production run the same code.

pyproject.toml builds this directory into the project as the ``local_dev``
package, so code anywhere in the repository imports it without a ``sys.path``
insert, and ty resolves those imports. It stays outside ``src/ol_infrastructure``
because every deploy pipeline watches ``src/ol_infrastructure/lib/``
(``PULUMI_WATCHED_PATHS`` in ``src/ol_concourse/pipelines/constants.py``), so a
local-dev change there re-runs them all. Nothing deployed imports this package.
"""
