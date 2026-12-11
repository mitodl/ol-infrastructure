import json
import os
from urllib.parse import urlparse

from jupyterhub.utils import get_accepted_mimetype
from kubespawner import KubeSpawner
from tmpauthenticator import TmpAuthenticateHandler, TmpAuthenticator
from tornado import web

GPU_NODE_AFFINITY_LIST = [
    {
        "matchExpressions": [
            {
                "key": "ol.mit.edu/gpu_node",
                "operator": "In",
                "values": ["true"],
            }
        ]
    }
]

KNOWN_COURSES = [
    "clustering_and_descriptive_ai",
    "deep_learning_foundations_and_applications",
    "supervised_learning_fundamentals",
    "introduction_to_data_analytics_and_machine_learning",
    "base_authoring_image",
    *[f"mitxt-6.3710.{module_num}x" for module_num in range(3, 6)],
    *[f"mitxt-6.7960.{module_num}x" for module_num in range(1, 6)],
]
# We have notebooks in UAI courses 6-13, excluding 10
KNOWN_COURSES.extend(
    [
        f"uai_source-uai.{i}"
        for i in [
            "intro",
            0,
            "0a",
            1,
            2,
            3,
            4,
            5,
            6,
            7,
            8,
            9,
            11,
            12,
            13,
            15,
            "st1",
            "mltl1",
            "pm1",
            "se1",
            "haim1",
            "edm1",
            "scm1",
            "scm2",
            "cls1",
        ]
    ]
)
# All courses which use the CUDA pytorch or tensorflow base image are below
GPU_ENABLED_COURSES = {
    "deep_learning_foundations_and_applications",
    "uai_source-uai.1",
    "uai_source-uai.2",
    "uai_source-uai.3",
    "uai_source-uai.4",
    "uai_source-uai.5",
    "uai_source-uai.8",
    "uai_source-uai.9",
    "uai_source-uai.11",
    "uai_source-uai.12",
    "uai_source-uai.13",
    "uai_source-uai.st1",
    "uai_source-uai.mltl1",
    "uai_source-uai.se1",
    "uai_source-uai.haim1",
    "uai_source-uai.15",
}


class QueryStringKubeSpawner(KubeSpawner):
    def start(self):
        image_base = (
            "610119931565.dkr.ecr.us-east-1.amazonaws.com/ol-course-notebooks:{}"
        )
        self.image = (
            "610119931565.dkr.ecr.us-east-1.amazonaws.com/"
            "ol-course-notebooks:base_authoring_image"
        )
        if self.handler:
            course = (
                self.handler.get_query_argument("course", "").lower()
                or self.user_options.get("course", "").lower()
            )
            # Notebook is case sensitive, and special characters
            # with query string meaning must be URL encoded i.e.
            # notebook=Assignment_2_Prediction_with_LogReg_%26_CART_%26_XGBoost.ipynb
            notebook = self.handler.get_query_argument("notebook", "")
            tag = self.handler.get_query_argument("tag", "").lower()

            # needs_gpu indicates whether the user wants a GPU-enabled environment
            # Its only intended use is to request a GPU when authoring courses
            needs_gpu = self.handler.get_query_argument("needs_gpu", default=False)
            if course in KNOWN_COURSES or tag:
                # Specifying tag will let you effectively
                # reference anything in the ECR registry
                # Is this an issue? If so, we should gate it to QA/CI envs or remove it.
                self.image = (
                    image_base.format(tag) if tag else image_base.format(course)
                )

                if needs_gpu or course in GPU_ENABLED_COURSES:
                    # This course requires a GPU, so we are adding a node affinity
                    # rule to schedule the pod on a node with a GPU.
                    self.node_affinity_required = GPU_NODE_AFFINITY_LIST
                    self.extra_resource_limits = {"nvidia.com/gpu": "1"}
                    self.extra_resource_guarantees = {"nvidia.com/gpu": "1"}

                # If we don't have a notebook, don't muck with default_url
                # This falls back to the tree view in Jupyterhub if not specified
                if notebook and notebook.endswith(".ipynb"):
                    self.default_url = f"/notebooks/{notebook}"
        return super().start()

    # It's safe to put this in as TmpAuthenticator doesn't render a login form
    # As a result, this only affects login on authoring subdomains
    def _options_form_default(self):
        return """
        <div class="form-group">
            <label for="course">Course Image Label</label>
            <input name="course" class="form-control"
                placeholder="e.g. uai_source-uai.st1"></input>
        </div>
        """

    def options_from_form(self, formdata):
        options = {}
        course = formdata.get("course", [""])[0].strip()
        options["course"] = course
        return options


class OrphanAwareTmpLoginHandler(TmpAuthenticateHandler):
    """Don't mint a tmp user for a request that the new user could never open.

    Once the culler deletes a user, an open JupyterLab tab keeps polling
    /user/<old>/api/...  The hub bounces it via /hub/login to /hub/tmplogin,
    which would mint a fresh user only for /hub/user/<old>/... to 404.  The
    404s aren't activity, so the culler deletes that user 20 minutes later and
    the next poll mints another, for as long as the tab stays open.
    """

    async def get(self):
        next_path = urlparse(self.get_argument("next", "")).path
        user_prefix = f"{self.hub.base_url}user/"
        if not next_path.startswith(user_prefix):
            return await super().get()

        # 424 is what the hub returns for a known user's stopped server, so
        # JupyterLab shows its "server not running" dialog and backs off.
        self.set_status(424)
        user_path = next_path[len(user_prefix) :]
        is_api = "api" in user_path.split("/") or (
            get_accepted_mimetype(
                self.request.headers.get("Accept", ""),
                choices=["application/json", "text/html"],
            )
            == "application/json"
        )
        message = (
            "This notebook session has ended. "
            "Relaunch the notebook from your course to start a new one."
        )
        if is_api:
            self.set_header("Content-Type", "application/json")
            self.finish(json.dumps({"message": message}))
            return None
        raise web.HTTPError(424, message)


class OrphanAwareTmpAuthenticator(TmpAuthenticator):
    def get_handlers(self, _app):
        # S108: a URL route, not a filesystem path.
        return [("/tmplogin", OrphanAwareTmpLoginHandler)]  # noqa: S108


# JupyterHub defines `c` in the namespace it execs this file in.
# This file is shared with the shared-password authoring hub, so only the tmp
# deployment (hub.config, loaded before extraConfig) gets the swap.
if c.JupyterHub.authenticator_class == "tmp":  # ty: ignore[unresolved-reference]  # noqa: F821
    c.JupyterHub.authenticator_class = OrphanAwareTmpAuthenticator  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.spawner_class = QueryStringKubeSpawner  # ty: ignore[unresolved-reference]  # noqa: F821
c.Authenticator.allow_all = True  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.db_url = os.environ["DATABASE_URL"]  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.tornado_settings["cookie_options"] = {"expires_days": 1}  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.logo_file = "/opt/mit_learn.svg"  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.template_vars = {"logo_url": "https://learn.mit.edu/dashboard"}  # ty: ignore[unresolved-reference]  # noqa: F821
