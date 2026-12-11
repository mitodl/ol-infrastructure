"""Helpers for working with Pulumi stack names and stack references."""

import os
from dataclasses import dataclass, field
from typing import Any, TypedDict

import pulumi
import pulumi.log
from pulumi import Alias, ResourceOptions, StackReference, get_stack
from pulumi.runtime import sync_await


@dataclass
class StackInfo:
    """Container class for encapsulating standard information about a stack.

    After the project-scoped stack migration the fields carry these values:

    * ``name``         — the trailing stack stage segment, e.g. ``"QA"``
                         or ``"Production"``.  For the full short stack name
                         (including any tenant prefix) use ``get_stack()``
                         directly, or inspect ``namespace`` and combine:
                         ``f"{namespace}.{name}" if namespace else name``.
    * ``project_name`` — Pulumi project name from ``Pulumi.yaml``, e.g.
                         ``"ol-infrastructure-networking"``.
    * ``namespace``    — the tenant/cluster token before the env segment
                         (e.g. ``"mitx"``), or an empty string for
                         single-tenant stacks (stack name has no dot prefix).
    * ``env_suffix``   — lowercase trailing stage, e.g. ``"qa"``.
    * ``env_prefix``   — tenant or cluster discriminator for multi-tenant
                         projects (e.g. ``"mitx"``, ``"operations"``).
                         Empty string for single-tenant stacks.
    * ``full_name``    — fully-qualified stack reference:
                         ``"organization/{project}/{stack}"``.
    """

    name: str
    namespace: str
    env_suffix: str
    env_prefix: str
    full_name: str
    k8s_name: str
    project_name: str = field(default="")


def parse_stack() -> StackInfo:
    """Standardized method for extracting stack information.

    Expects the project-scoped short stack name format: ``"QA"`` for
    single-tenant stacks, ``"mitx.QA"`` for multi-tenant stacks.

    :returns: Parsed stack information for use in business logic.
    :rtype: StackInfo
    """
    stack = get_stack()
    project = pulumi.get_project()

    stack_name = stack.split(".")[-1]
    # For single-tenant stacks (e.g. "QA") there is no dot, so namespace is
    # empty.  For multi-tenant stacks (e.g. "mitx.QA") namespace is the token
    # before the trailing stage segment.
    namespace = stack.rsplit(".", 1)[0] if "." in stack else ""
    env_prefix = namespace.rsplit(".", 1)[-1] if namespace else ""

    return StackInfo(
        name=stack_name,
        namespace=namespace,
        env_suffix=stack_name.lower(),
        env_prefix=env_prefix,
        full_name=f"organization/{project}/{stack}",
        k8s_name=f"{project}.{stack}",
        project_name=project,
    )


def stack_ref(project_name: str, stack_name: str) -> str:
    """Build a project-scoped stack reference string.

    :param project_name: Pulumi project name constant from
        :mod:`ol_infrastructure.lib.pulumi_projects`.
    :param stack_name: Short stack name, e.g. ``"QA"``, ``"mitx.Production"``,
        ``"operations.CI"``.  Pass ``"default"`` for single-stack global
        projects (DNS, IAM, POLICIES …).
    :returns: Reference string suitable for :class:`pulumi.StackReference`.
    """
    return f"organization/{project_name}/{stack_name}"


def make_stack_reference(
    project_name: str,
    stack_name: str,
    *,
    opts: ResourceOptions | None = None,
) -> StackReference:
    """Create a StackReference with a legacy-name alias for state migration.

    After the project-scoped stack migration the resource name embedded in
    existing stack state files still uses the old flat-namespace dotted format
    (e.g. ``"infrastructure.aws.network.CI"``).  Without an alias Pulumi would
    plan a *delete* of the old resource followed by a *create* of the new one.
    The delete step tries to read outputs from the now-gone legacy stack and
    fails with "unknown stack".

    By supplying a ``pulumi.Alias`` from the old name to the new
    ``organization/{project}/{stack}`` name, Pulumi matches the existing state
    entry to the new code declaration and performs an in-place update instead,
    reading outputs only from the new (correctly named) stack.

    This is the preferred replacement for ``StackReference(stack_ref(...))``.

    :param project_name: Pulumi project name constant from
        :mod:`ol_infrastructure.lib.pulumi_projects`.
    :param stack_name: Short stack name, e.g. ``"QA"``, ``"operations.CI"``,
        ``"default"``.
    :param opts: Optional :class:`pulumi.ResourceOptions` to merge.
    :returns: A :class:`pulumi.StackReference` with the appropriate alias.
    """
    from ol_infrastructure.lib.pulumi_projects import (  # noqa: PLC0415
        LEGACY_STACK_REF_PREFIXES,
    )

    ref = stack_ref(project_name, stack_name)

    aliases: list[Alias] = []
    if project_name in LEGACY_STACK_REF_PREFIXES:
        legacy_prefix = LEGACY_STACK_REF_PREFIXES[project_name]
        legacy_name = (
            legacy_prefix
            if stack_name == "default"
            else f"{legacy_prefix}.{stack_name}"
        )
        aliases.append(Alias(name=legacy_name))

    merged_opts = ResourceOptions.merge(
        opts or ResourceOptions(),
        ResourceOptions(aliases=aliases),
    )
    return StackReference(ref, opts=merged_opts)


def require_stack_output_value(
    stack_reference: StackReference, output_name: str
) -> Any:
    """Return a concrete (eagerly-resolved) stack output value from a StackReference.

    This helper is intentionally synchronous and is only appropriate for
    program-bootstrapping code that must produce concrete Python values *before*
    any Pulumi resources are declared — for example, setting up a Kubernetes
    provider from a kubeconfig or driving conditional resource creation based on a
    storage-backend flag.  In those situations staying in the ``Output`` world via
    ``.apply()`` is not feasible.

    **Technical debt — private API:** The implementation calls
    ``pulumi.runtime.sync_await._sync_await``, an internal Pulumi function indicated
    by the leading underscore.  It is stable across current Pulumi 3.x releases but
    may break without a deprecation warning in a future version.  If breakage occurs,
    the migration path is to switch callers to the Pulumi Automation API's synchronous
    ``stack.outputs()`` method, or to restructure the program so that provider
    initialisation can be deferred into ``.apply()`` callbacks.

    **Secret outputs:** When *output_name* refers to a Pulumi secret, the raw
    plaintext value is returned as an ordinary Python object — Pulumi's
    secret-tracking is *not* preserved.  Only use this function with secret outputs
    when the value is consumed solely for bootstrapping (e.g. a kubeconfig passed
    directly to a provider constructor) and will *not* be re-exported, logged, or
    stored in a Pulumi resource input.
    """
    output_details = sync_await._sync_await(  # noqa: SLF001
        stack_reference.get_output_details(output_name)
    )
    if output_details.value is not None:
        return output_details.value
    if output_details.secret_value is not None:
        return output_details.secret_value

    msg = f"Missing required stack output: {output_name}"
    raise ValueError(msg)


def optional_stack_output_value(
    stack_reference: StackReference, output_name: str, default: Any = None
) -> Any:
    """``require_stack_output_value``, but ``default`` when the output is absent.

    For an output a consumer can do without — typically one newer than the
    producing stack's last deployment, where requiring it would block the
    consumer's deploy on an unrelated stack's next run. Every caveat on
    ``require_stack_output_value`` (private API, secrets losing their
    secret-ness) applies here too.

    An output that exists but is ``null`` is indistinguishable from a missing
    one and also yields *default*.
    """
    output_details = sync_await._sync_await(  # noqa: SLF001
        stack_reference.get_output_details(output_name)
    )
    if output_details.value is not None:
        return output_details.value
    if output_details.secret_value is not None:
        return output_details.secret_value
    return default


def merge_otel_resource_attributes(
    env_vars: dict[str, Any],
    k8s_labels: dict[str, str],
) -> None:
    """Append k8s label key/value pairs to OTEL_RESOURCE_ATTRIBUTES in-place.

    If OTEL_RESOURCE_ATTRIBUTES already exists in ``env_vars`` its existing value is
    preserved and the label attributes are appended with a comma separator.  When the
    key is absent it is created with only the label attributes.

    :param env_vars: Mutable dict of environment variables to update.
    :param k8s_labels: Kubernetes label key/value pairs to encode as OTEL attributes.
    """
    # No-op when there are no labels to merge; avoid clobbering or altering
    # OTEL_RESOURCE_ATTRIBUTES with an empty string or trailing comma.
    if not k8s_labels:
        return

    # Sort labels to ensure deterministic ordering and avoid spurious diffs.
    k8s_label_attrs = ",".join(f"{k}={v}" for k, v in sorted(k8s_labels.items()))
    base_otel = env_vars.get("OTEL_RESOURCE_ATTRIBUTES")
    if base_otel:
        env_vars["OTEL_RESOURCE_ATTRIBUTES"] = f"{base_otel},{k8s_label_attrs}"
    else:
        env_vars["OTEL_RESOURCE_ATTRIBUTES"] = k8s_label_attrs


def get_docker_image_tag(app_prefix: str) -> str:
    """Return the Docker image tag or digest value for an application.

    Reads ``{app_prefix}_DOCKER_TAG`` (a Git tag, e.g. ``v1.2.3``) or
    ``{app_prefix}_DOCKER_SHA`` (a Docker image digest, e.g.
    ``sha256:1d1ac890...``).  Exactly one of the two must be set; setting
    both is an error.

    :param app_prefix: Upper-case application prefix, e.g. ``"MIT_LEARN"``.
    :returns: The raw value of whichever variable is set.
    :raises OSError: If both variables are set, or if neither is set.
    """
    tag_var = f"{app_prefix}_DOCKER_TAG"
    sha_var = f"{app_prefix}_DOCKER_SHA"
    tag_value = os.environ.get(tag_var)
    sha_value = os.environ.get(sha_var)
    pulumi.log.info(
        f"get_docker_image_tag({app_prefix!r}): "
        f"{tag_var}={tag_value!r}, {sha_var}={sha_value!r}"
    )

    if tag_value and sha_value:
        msg = (
            f"Cannot set both {tag_var} and {sha_var}. "
            "Provide exactly one of a Git tag or a Docker image digest."
        )
        raise OSError(msg)
    image_ref = tag_value or sha_value
    if not image_ref:
        msg = f"Either {tag_var} or {sha_var} must be set."
        raise OSError(msg)
    return image_ref


def get_app_version(app_prefix: str) -> str:
    """Return the version an application reports: its release, else its image ref.

    The release-workflow pipelines deploy QA and Production by digest and name
    the release in ``{app_prefix}_RELEASE_VERSION``, because a digest does not
    say which release it is. CI and the legacy pipelines set no release version,
    and their ``{app_prefix}_DOCKER_TAG`` (or digest) is the version they report.

    :param app_prefix: Upper-case application prefix, e.g. ``"MIT_LEARN_NEXTJS"``.
    :returns: The release version if set, otherwise what
        :func:`get_docker_image_tag` returns.
    :raises OSError: As :func:`get_docker_image_tag`, whose checks always run.
    """
    image_ref = get_docker_image_tag(app_prefix)
    return os.environ.get(f"{app_prefix}_RELEASE_VERSION") or image_ref


def _normalize_digest(value: str) -> str:
    """Ensure a digest value has the ``sha256:`` prefix."""
    return value if value.startswith("sha256:") else f"sha256:{value}"


def format_docker_image_ref(repository: str, app_prefix: str) -> str:
    """Return a fully-qualified Docker image reference string.

    When ``{app_prefix}_DOCKER_TAG`` is set the reference uses the tag
    separator (``:``)::

        mitodl/myapp:v1.2.3

    When ``{app_prefix}_DOCKER_SHA`` is set the reference uses the digest
    separator (``@``)::

        mitodl/myapp@sha256:1d1ac890...

    :param repository: Image repository path, e.g. ``"mitodl/myapp"``.
    :param app_prefix: Upper-case application prefix, e.g. ``"MIT_LEARN"``.
    :returns: Formatted image reference string.
    """
    sha_value = os.environ.get(f"{app_prefix}_DOCKER_SHA")
    tag_value = os.environ.get(f"{app_prefix}_DOCKER_TAG")
    # Validate exactly one is set (raises OSError on violation)
    get_docker_image_tag(app_prefix)

    if sha_value:
        return f"{repository}@{_normalize_digest(sha_value)}"
    return f"{repository}:{tag_value}"


class DockerImageConfigKwargs(TypedDict, total=False):
    """The image fields of ``OLApplicationK8sConfig`` that
    ``docker_image_config_kwargs`` sets.
    """

    application_docker_tag: str
    application_image_digest: str
    application_version: str


def docker_image_config_kwargs(app_prefix: str) -> DockerImageConfigKwargs:
    """Return the correct ``OLApplicationK8sConfig`` kwargs for the image ref.

    When ``{app_prefix}_DOCKER_TAG`` is set returns::

        {"application_docker_tag": "<tag>"}

    When ``{app_prefix}_DOCKER_SHA`` is set returns::

        {"application_image_digest": "sha256:<digest>"}

    Either way, when ``{app_prefix}_RELEASE_VERSION`` is set it also returns
    ``"application_version": "<version>"``, which labels the pods with the
    release they run. The release-workflow pipelines set it alongside the
    digest, because a digest does not say which release it is.

    Use by unpacking into ``OLApplicationK8sConfig``::

        OLApplicationK8sConfig(
            **docker_image_config_kwargs("MIT_LEARN"),
            ...
        )

    :param app_prefix: Upper-case application prefix, e.g. ``"MIT_LEARN"``.
    :returns: Dict with exactly one of ``application_docker_tag`` or
        ``application_image_digest``, plus ``application_version`` when set.
    """
    sha_value = os.environ.get(f"{app_prefix}_DOCKER_SHA")
    # Validate exactly one is set (raises OSError on violation)
    get_docker_image_tag(app_prefix)

    kwargs: DockerImageConfigKwargs = (
        {"application_image_digest": _normalize_digest(sha_value)}
        if sha_value
        else {"application_docker_tag": os.environ[f"{app_prefix}_DOCKER_TAG"]}
    )
    if release_version := os.environ.get(f"{app_prefix}_RELEASE_VERSION"):
        kwargs["application_version"] = release_version
    return kwargs
