"""Where the APISIX gateway pods run, for NetworkPolicies that admit only them.

Kept apart from ``components/services/k8s.py`` so a project that needs only the
selector does not also import the version pins that module reads, which would
redeploy it whenever one of them moves.
"""

GATEWAY_NAMESPACE = "operations"
GATEWAY_POD_LABELS = {
    "app.kubernetes.io/name": "apache-apisix",
    "app.kubernetes.io/component": "gateway",
}
