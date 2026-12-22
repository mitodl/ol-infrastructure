# Pod evidence runbook

How to find out what a pod ran and what it printed, during or after an incident,
including pods that have already been deleted.

Dagster run pods, Airbyte job pods and OpenMetadata job pods are deleted soon
after they finish. Their spec and output outlive them, in two places:

| | Where | CI | QA | Production |
|---|---|---|---|---|
| Spec (image, command, env, mounts), and who created it | EKS audit log, CloudWatch group `/aws/eks/<cluster>/cluster` | 30 days | 30 days | 90 days |
| Output | Grafana Cloud (`grafanacloud-logs`) | not collected | 31 days | 31 days |
| Output | Telemetry archive (`archive-loki`) | not collected | 30 days | 395 days |

Files a container wrote and its memory are kept nowhere. Capture a pod that is
still there first (see below).

A pod spec holds the values of env vars that were set directly instead of from a
Secret, so treat query results as credentials.

## Find a deleted pod's spec

In CloudWatch Logs Insights, on the cluster's group:

```text
fields @timestamp, verb, user.username, responseObject.metadata.name
| filter @logStream like /audit/
    and verb in ["create", "patch"]
    and objectRef.resource = "pods"
    and not ispresent(objectRef.subresource)
    and responseStatus.code = 201
    and objectRef.namespace = "dagster"
| sort @timestamp asc
| limit 1000
```

Swap the namespace for the one you are investigating (`airbyte` and
`open-metadata` hold the other two kinds of job pod).

Keep `patch` in the filter. Airbyte creates its job pods with server-side apply,
which is a `patch` that returns 201, so a search for `create` alone finds none of
them.

`user.username` is the service account that created the pod. For a Dagster run it
is always Kubernetes' own `job-controller`; search `objectRef.resource = "jobs"`
to see who created the Job.

For one pod, filter on its name and read the whole event. The spec is in
`responseObject.spec`. It has too many fields for Insights to list them all, so
naming one in `fields` (e.g. the image) can come back empty:

```text
fields @message
| filter @logStream like /audit/
    and objectRef.resource = "pods"
    and responseStatus.code = 201
    and responseObject.metadata.name = "<pod>"
```

## Read a deleted pod's output

In Grafana Cloud (`grafanacloud-logs`), `pod` is structured metadata, not a
stream label, so it goes after the selector:

```logql
{cluster="data-production", namespace="dagster"} | pod="<pod>"
```

To list the pods that printed something in a window:

```logql
sum by (pod) (count_over_time({cluster="data-production", namespace="airbyte"} | pod=~"replication-job-.*" [6h]))
```

The archive (`archive-loki`) names the same things differently, and there the pod
is a stream label. The queries above match nothing in it:

```logql
{k8s_cluster_name="data-production", k8s_namespace_name="dagster", k8s_pod_name="<pod>"}
```

An empty result is not proof that a pod printed nothing. A container that lives
for a few seconds can be gone before the collector finds its log file.

## Capture a pod that is still there

Do this before deleting the pod, its Job or its node. Write to a directory only
you can read, then move it to the incident's evidence store.

```bash
umask 077
kubectl --context <context> -n <namespace> get pod <pod> -o yaml > pod.yaml
kubectl --context <context> -n <namespace> describe pod <pod> > describe.txt
kubectl --context <context> -n <namespace> logs <pod> --all-containers --prefix --timestamps > logs.txt
kubectl --context <context> -n <namespace> get events -o yaml > events.yaml
sha256sum pod.yaml describe.txt logs.txt events.yaml > SHA256SUMS
```

`kubectl logs` returns only the current container. If a container restarted, run
it again with `--previous`.

## Before the logs expire

In an incident that will outlast the retention above, export the audit log for
the window to the evidence store. The CI and QA groups have only 30 days.
