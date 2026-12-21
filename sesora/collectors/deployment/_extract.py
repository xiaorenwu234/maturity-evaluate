"""Deployment/StatefulSet/DaemonSet/Service/HPA 文档 -> 统一 Evidence 的共享提取逻辑。

DESIRED_CONFIG（Git manifest）与 OBSERVED_CONFIG（集群实际）分别提取，
两份证据并存，不互相覆盖（方案 §4.2 管线 2）。
容器级证据覆盖 containers 与 initContainers（restartPolicy=Always 的原生
sidecar 标记 role=sidecar，其余 init 容器标记 role=init）。
"""
from __future__ import annotations

from common.models import Evidence


def _ev(kind, subject, attrs, location, view, system_id, version, source, method):
    return Evidence(kind=kind, layer="deployment", subject=subject, attrs=attrs,
                    source=source, method=method, location=location,
                    config_view=view, system_id=system_id, version=version)


def extract_deployment(doc: dict, view: str, system_id: str, version: str,
                       source: str) -> list[Evidence]:
    return extract_workload(doc, view, system_id, version, source)


def extract_workload(doc: dict, view: str, system_id: str, version: str,
                     source: str, *, workload_kind: str = "Deployment",
                     loc_prefix: str = "deployment") -> list[Evidence]:
    """Pod 模板型工作负载（Deployment/StatefulSet/DaemonSet）通用提取。"""
    meta = doc.get("metadata", {})
    name = meta.get("name", "unknown")
    spec = doc.get("spec", {})
    tmpl = spec.get("template", {}).get("spec", {})
    loc = f"{loc_prefix}/{name}"
    method = f"{source}:{view}"
    evs = []

    evs.append(_ev("replica_count", name,
                   {"replicas": spec.get("replicas", 1),
                    "ready_replicas": doc.get("status", {}).get("readyReplicas"),
                    "workload_kind": workload_kind},
                   loc, view, system_id, version, source, method))
    evs.append(_ev("update_strategy", name,
                   {"type": spec.get("strategy", {}).get("type", "RollingUpdate"),
                    "rolling_update": spec.get("strategy", {}).get("rollingUpdate", {})},
                   loc, view, system_id, version, source, method))
    evs.append(_ev("termination_configuration", name,
                   {"grace_period_s": tmpl.get("terminationGracePeriodSeconds", 30)},
                   loc, view, system_id, version, source, method))

    tagged = [(c, "app") for c in (tmpl.get("containers") or [])]
    for c in tmpl.get("initContainers") or []:
        role = "sidecar" if c.get("restartPolicy") == "Always" else "init"
        tagged.append((c, role))
    for c, role in tagged:
        cname = c.get("name", name)
        pod_security = tmpl.get("securityContext") or {}
        container_security = c.get("securityContext") or {}
        evs.append(_ev("security_context", name,
                       {"container": cname, "role": role,
                        **pod_security, **container_security},
                       loc, view, system_id, version, source, method))
        evs.append(_ev("container_image", name,
                       {"container": cname, "role": role, "image": c.get("image", ""),
                        "digest": c.get("imageID", "") if view == "OBSERVED_CONFIG" else ""},
                       loc, view, system_id, version, source, method))
        res = c.get("resources", {}) or {}
        evs.append(_ev("resource_configuration", name,
                       {"container": cname, "role": role,
                        "requests": res.get("requests", {}),
                        "limits": res.get("limits", {})},
                       loc, view, system_id, version, source, method))
        evs.append(_ev("probe_configuration", name,
                       {"container": cname, "role": role,
                        "readiness": c.get("readinessProbe"),
                        "liveness": c.get("livenessProbe"),
                        "startup": c.get("startupProbe")},
                       loc, view, system_id, version, source, method))
        evs.append(_ev("lifecycle_configuration", name,
                       {"container": cname, "role": role,
                        "pre_stop": (c.get("lifecycle") or {}).get("preStop")},
                       loc, view, system_id, version, source, method))
        envs = c.get("env", []) or []
        evs.append(_ev("env_configuration", name,
                       {"container": cname, "role": role,
                        "env": {e.get("name"): e.get("value", "<ref>") for e in envs},
                        "env_from": [list(x.keys())[0] for x in (c.get("envFrom") or [])]},
                       loc, view, system_id, version, source, method))
        evs.append(_ev("port_configuration", name,
                       {"container": cname, "role": role,
                        "ports": [p.get("containerPort") for p in (c.get("ports") or [])]},
                       loc, view, system_id, version, source, method))

    vols = tmpl.get("volumes", []) or []
    evs.append(_ev("volume_configuration", name,
                   {"volumes": [{k: v for k, v in v.items() if k != "name"} | {"name": v.get("name")}
                                for v in vols],
                    "host_path": any(v.get("hostPath") or v.get("host_path") for v in vols),
                    "empty_dir": any("emptyDir" in v for v in vols)},
                   loc, view, system_id, version, source, method))
    evs.append(_ev("service_account", name,
                   {"service_account": tmpl.get("serviceAccountName", "default")},
                   loc, view, system_id, version, source, method))
    evs.append(_ev("labels_annotations", name,
                   {"labels": meta.get("labels", {}),
                    "pod_labels": spec.get("template", {}).get("metadata", {}).get("labels", {}),
                    "annotations": meta.get("annotations", {})},
                   loc, view, system_id, version, source, method))
    return evs


def extract_service(doc: dict, view: str, system_id: str, version: str,
                    source: str) -> list[Evidence]:
    meta = doc.get("metadata", {})
    name = meta.get("name", "unknown")
    spec = doc.get("spec", {})
    return [_ev("service_routing", name,
                {"selector": spec.get("selector", {}),
                 "ports": spec.get("ports", []),
                 "type": spec.get("type", "ClusterIP")},
                f"service/{name}", view, system_id, version, source,
                f"{source}:{view}")]


def extract_statefulset(doc: dict, view: str, system_id: str, version: str,
                        source: str) -> list[Evidence]:
    spec = doc.get("spec", {}) or {}
    # updateStrategy 归一到通用提取器的 strategy 字段
    norm = {**doc, "spec": {**spec, "strategy": spec.get("updateStrategy") or {}}}
    evs = extract_workload(norm, view, system_id, version, source,
                           workload_kind="StatefulSet", loc_prefix="statefulset")
    name = (doc.get("metadata") or {}).get("name", "unknown")
    evs.append(_ev("statefulset_configuration", name,
                   {"service_name": spec.get("serviceName"),
                    "pod_management_policy": spec.get("podManagementPolicy", "OrderedReady"),
                    "volume_claim_templates": spec.get("volumeClaimTemplates") or []},
                   f"statefulset/{name}", view, system_id, version, source,
                   f"{source}:{view}"))
    return evs


def extract_daemonset(doc: dict, view: str, system_id: str, version: str,
                      source: str) -> list[Evidence]:
    spec = doc.get("spec", {}) or {}
    status = doc.get("status") or {}
    # DaemonSet 无 replicas 字段：期望实例数取 status.desiredNumberScheduled
    norm = {**doc, "spec": {**spec,
                            "strategy": spec.get("updateStrategy") or {},
                            "replicas": status.get("desiredNumberScheduled")}}
    evs = extract_workload(norm, view, system_id, version, source,
                           workload_kind="DaemonSet", loc_prefix="daemonset")
    name = (doc.get("metadata") or {}).get("name", "unknown")
    evs.append(_ev("daemonset_configuration", name,
                   {"desired_number_scheduled": status.get("desiredNumberScheduled"),
                    "number_ready": status.get("numberReady")},
                   f"daemonset/{name}", view, system_id, version, source,
                   f"{source}:{view}"))
    return evs


def extract_hpa(doc: dict, view: str, system_id: str, version: str,
                source: str) -> list[Evidence]:
    meta = doc.get("metadata", {})
    spec = doc.get("spec", {})
    ref = spec.get("scaleTargetRef", {})
    return [_ev("hpa_configuration", ref.get("name", meta.get("name", "unknown")),
                {"min_replicas": spec.get("minReplicas"),
                 "max_replicas": spec.get("maxReplicas"),
                 "metrics": spec.get("metrics", []),
                 "hpa_name": meta.get("name")},
                f"hpa/{meta.get('name')}", view, system_id, version, source,
                f"{source}:{view}")]
