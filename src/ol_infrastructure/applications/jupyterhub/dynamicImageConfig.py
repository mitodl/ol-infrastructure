import os

from kubespawner import KubeSpawner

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


# JupyterHub defines `c` in the namespace it execs this file in.
c.JupyterHub.spawner_class = QueryStringKubeSpawner  # ty: ignore[unresolved-reference]  # noqa: F821
c.Authenticator.allow_all = True  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.db_url = os.environ["DATABASE_URL"]  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.tornado_settings["cookie_options"] = {"expires_days": 1}  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.logo_file = "/opt/mit_learn.svg"  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.template_vars = {"logo_url": "https://learn.mit.edu/dashboard"}  # ty: ignore[unresolved-reference]  # noqa: F821
