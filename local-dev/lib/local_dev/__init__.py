"""Python shared by local-dev's Pulumi programs, scripts and tests.

pyproject.toml builds this directory into the project as the ``local_dev``
package, so code anywhere in the repository imports it without a ``sys.path``
insert, and ty resolves those imports. It stays outside ``src/ol_infrastructure``
because every deploy pipeline watches ``src/ol_infrastructure/lib/``
(``PULUMI_WATCHED_PATHS`` in ``src/ol_concourse/pipelines/constants.py``), so a
local-dev change there re-runs them all. Nothing deployed imports this package.
"""
