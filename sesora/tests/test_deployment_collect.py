"""部署采集链单元测试：manifest 递归/Helm 渲染/STS/DS/initContainers 归一化。

不依赖集群/Neo4j/LLM，helm 渲染用 mock 桩。
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from collectors.deployment import manifest_collector as mc
from collectors.deployment import k8s_collector as kc
from collectors.deployment._extract import (extract_deployment, extract_statefulset,
                                            extract_daemonset)
from analyzers import compliance_checker as cc
from common.config import Config


def _cfg(mdir, **extra):
    k8s = {"manifest_dir": str(mdir), "namespace": "test-ns"}
    k8s.update(extra)
    return Config({"system_id": "test-sys", "kubernetes": k8s,
                   "source": {"commit": "c0ffee", "repo_path": "."}})


def _deploy_yaml(name):
    return (f"apiVersion: apps/v1\nkind: Deployment\n"
            f"metadata:\n  name: {name}\n"
            f"spec:\n  replicas: 2\n  template:\n    spec:\n"
            f"      containers:\n      - name: app\n"
            f"        image: repo/{name}:v1\n")


def _by_kind(evs, kind):
    return [e for e in evs if e.kind == kind]


class TestManifestCollector(unittest.TestCase):
    def test_recursive_yaml_and_yml(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            (mdir / "a.yaml").write_text(_deploy_yaml("alpha"))
            (mdir / "sub").mkdir()
            (mdir / "sub" / "b.yml").write_text(_deploy_yaml("beta"))
            (mdir / "kustomization.yaml").write_text("resources: [a.yaml]")
            res = mc.collect(_cfg(mdir), {})
            reps = _by_kind(res["evidence"], "replica_count")
            self.assertEqual({e.subject for e in reps}, {"alpha", "beta"})
            beta = next(e for e in reps if e.subject == "beta")
            self.assertEqual(beta.source, "manifest:sub/b.yml")
            self.assertEqual(res["manifest_meta"]["files"], 2)

    def test_kind_list_expanded(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            items = [yaml.safe_load(_deploy_yaml(n)) for n in ("alpha", "beta")]
            (mdir / "list.yaml").write_text(yaml.safe_dump(
                {"apiVersion": "v1", "kind": "List", "items": items}))
            res = mc.collect(_cfg(mdir), {})
            self.assertEqual({e.subject for e in _by_kind(res["evidence"], "replica_count")},
                             {"alpha", "beta"})

    def test_helm_chart_rendered(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            chart = mdir / "mychart"
            (chart / "templates").mkdir(parents=True)
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: mychart\nversion: 0.1.0")
            (chart / "templates" / "deploy.yaml").write_text(
                "kind: Deployment\nmetadata:\n  name: {{ .Values.name }}")
            proc = SimpleNamespace(returncode=0, stdout=_deploy_yaml("gamma"), stderr="")
            with mock.patch.object(mc.shutil, "which", return_value="/usr/bin/helm"), \
                    mock.patch.object(mc.subprocess, "run", return_value=proc) as run:
                res = mc.collect(_cfg(mdir), {})
            reps = _by_kind(res["evidence"], "replica_count")
            self.assertEqual([e.subject for e in reps], ["gamma"])
            self.assertEqual(reps[0].source, "helm:mychart")
            self.assertEqual(res["manifest_meta"]["helm_charts"], [str(chart)])
            self.assertEqual(res["manifest_meta"]["skipped"], [])
            self.assertIn("--namespace", run.call_args[0][0])

    def test_helm_unavailable_recorded_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            chart = mdir / "mychart"
            chart.mkdir()
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: mychart\nversion: 0.1.0")
            (mdir / "plain.yaml").write_text(_deploy_yaml("alpha"))
            with mock.patch.object(mc.shutil, "which", return_value=None):
                res = mc.collect(_cfg(mdir), {})
            self.assertEqual([e.subject for e in _by_kind(res["evidence"], "replica_count")],
                             ["alpha"])
            self.assertIn("helm binary unavailable",
                          res["manifest_meta"]["skipped"][0]["reason"])

    def test_helm_render_failure_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            chart = mdir / "mychart"
            chart.mkdir()
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: mychart\nversion: 0.1.0")
            proc = SimpleNamespace(returncode=1, stdout="", stderr="boom")
            with mock.patch.object(mc.shutil, "which", return_value="/usr/bin/helm"), \
                    mock.patch.object(mc.subprocess, "run", return_value=proc):
                res = mc.collect(_cfg(mdir), {})
            self.assertIn("helm template failed: boom",
                          res["manifest_meta"]["skipped"][0]["reason"])

    def test_broken_yaml_soft_fail(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            (mdir / "bad.yaml").write_text("a: [unclosed")
            (mdir / "good.yaml").write_text(_deploy_yaml("alpha"))
            res = mc.collect(_cfg(mdir), {})
            self.assertEqual([e.subject for e in _by_kind(res["evidence"], "replica_count")],
                             ["alpha"])
            self.assertEqual(len(res["manifest_meta"]["skipped"]), 1)

    def test_statefulset_daemonset_manifest_kinds(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = Path(d)
            (mdir / "sts.yaml").write_text(
                "apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: db\n"
                "spec:\n  replicas: 3\n  serviceName: db-headless\n"
                "  template:\n    spec:\n      containers:\n"
                "      - name: db\n        image: repo/db:v1\n")
            (mdir / "ds.yaml").write_text(
                "apiVersion: apps/v1\nkind: DaemonSet\nmetadata:\n  name: node-agent\n"
                "spec:\n  template:\n    spec:\n      containers:\n"
                "      - name: agent\n        image: repo/agent:v1\n")
            res = mc.collect(_cfg(mdir), {})
            kinds = {e.kind for e in res["evidence"]}
            self.assertIn("statefulset_configuration", kinds)
            self.assertIn("daemonset_configuration", kinds)
            sts_rep = next(e for e in _by_kind(res["evidence"], "replica_count")
                           if e.subject == "db")
            self.assertEqual(sts_rep.attrs["workload_kind"], "StatefulSet")
            self.assertEqual(sts_rep.attrs["replicas"], 3)


class TestExtractors(unittest.TestCase):
    def test_statefulset_update_strategy_and_storage(self):
        doc = {"metadata": {"name": "db"},
               "spec": {"replicas": 3, "serviceName": "db-headless",
                        "podManagementPolicy": "Parallel",
                        "updateStrategy": {"type": "OnDelete"},
                        "volumeClaimTemplates": [{"metadata": {"name": "data"}}],
                        "template": {"spec": {"containers": [{"name": "db", "image": "db:v1"}]}}}}
        evs = extract_statefulset(doc, "DESIRED_CONFIG", "sys", "v", "manifest:x")
        strat = _by_kind(evs, "update_strategy")[0]
        self.assertEqual(strat.attrs["type"], "OnDelete")
        self.assertEqual(strat.location, "statefulset/db")
        sc = _by_kind(evs, "statefulset_configuration")[0]
        self.assertEqual(sc.attrs["service_name"], "db-headless")
        self.assertEqual(sc.attrs["pod_management_policy"], "Parallel")
        self.assertEqual(len(sc.attrs["volume_claim_templates"]), 1)

    def test_daemonset_replicas_from_status(self):
        doc = {"metadata": {"name": "node-agent"},
               "status": {"desiredNumberScheduled": 3, "numberReady": 2},
               "spec": {"updateStrategy": {"type": "RollingUpdate"},
                        "template": {"spec": {"containers": [{"name": "a", "image": "a:v1"}]}}}}
        evs = extract_daemonset(doc, "OBSERVED_CONFIG", "sys", "v", "k8s_api")
        rep = _by_kind(evs, "replica_count")[0]
        self.assertEqual(rep.attrs["replicas"], 3)
        self.assertEqual(rep.attrs["workload_kind"], "DaemonSet")
        dc = _by_kind(evs, "daemonset_configuration")[0]
        self.assertEqual(dc.attrs["number_ready"], 2)

    def test_daemonset_desired_without_status_replicas_none(self):
        doc = {"metadata": {"name": "node-agent"},
               "spec": {"template": {"spec": {"containers": [{"name": "a", "image": "a:v1"}]}}}}
        evs = extract_daemonset(doc, "DESIRED_CONFIG", "sys", "v", "manifest:x")
        self.assertIsNone(_by_kind(evs, "replica_count")[0].attrs["replicas"])

    def test_init_and_sidecar_roles(self):
        doc = {"metadata": {"name": "web"},
               "spec": {"template": {"spec": {
                   "containers": [{"name": "app", "image": "app:v1"}],
                   "initContainers": [
                       {"name": "init-db", "image": "init:v1"},
                       {"name": "mesh", "image": "mesh:v1", "restartPolicy": "Always"}]}}}}
        evs = extract_deployment(doc, "DESIRED_CONFIG", "sys", "v", "manifest:x")
        roles = {e.attrs["container"]: e.attrs["role"]
                 for e in _by_kind(evs, "container_image")}
        self.assertEqual(roles, {"app": "app", "init-db": "init", "mesh": "sidecar"})
        # init/sidecar 同样产出资源与探针证据（带 role 标记）
        res_containers = {e.attrs["container"] for e in _by_kind(evs, "resource_configuration")}
        self.assertEqual(res_containers, {"app", "init-db", "mesh"})


class TestK8sNormalization(unittest.TestCase):
    def test_norm_pod_spec_init_volumes_envfrom(self):
        tmpl = {
            "containers": [{"name": "app", "image": "app:v1",
                            "env_from": [{"config_map_ref": {"name": "cm"}}]}],
            "init_containers": [{"name": "mesh", "image": "mesh:v1",
                                 "restart_policy": "Always"}],
            "volumes": [{"name": "data", "host_path": {"path": "/data"}},
                        {"name": "tmp", "empty_dir": {}}],
            "security_context": {"run_as_non_root": True},
        }
        out = kc._norm_pod_spec(tmpl)
        self.assertEqual(out["initContainers"][0]["restartPolicy"], "Always")
        self.assertEqual(out["containers"][0]["envFrom"], [{"configMapRef": {"name": "cm"}}])
        self.assertIn("hostPath", out["volumes"][0])
        self.assertIn("emptyDir", out["volumes"][1])
        self.assertEqual(out["securityContext"], {"runAsNonRoot": True})

    def test_owner_resolution_sts_ds(self):
        for kind, name in (("StatefulSet", "tsdb-mysql"), ("DaemonSet", "node-agent")):
            pod = {"metadata": {"owner_references": [{"kind": kind, "name": name}]}}
            self.assertEqual(kc._owner_deployment(pod), name)
        pod = {"metadata": {"owner_references": [{"kind": "ReplicaSet", "name": "web-abc123"}]}}
        self.assertEqual(kc._owner_deployment(pod), "web")


class TestCheckerRoleSemantics(unittest.TestCase):
    def test_probes_ignore_init_and_sidecar(self):
        evs = [{"attrs": {"container": "app", "role": "app",
                          "readiness": {"x": 1}, "liveness": {"x": 1}}},
               {"attrs": {"container": "init-db", "role": "init"}},
               {"attrs": {"container": "mesh", "role": "sidecar"}}]
        g = SimpleNamespace(evidence=lambda **kw: evs)
        self.assertEqual(cc._probes_replicas(g, None, "svc")["state"], "COMPLIANT")

    def test_resource_limits_ignore_init(self):
        evs = [{"attrs": {"container": "app", "role": "app",
                          "requests": {"cpu": "1"}, "limits": {"cpu": "1"}}},
               {"attrs": {"container": "init-db", "role": "init"}}]
        g = SimpleNamespace(evidence=lambda **kw: evs)
        self.assertEqual(cc._resource_limits(g, None, "svc")["state"], "COMPLIANT")

    def test_scaling_daemonset_compliant(self):
        rep = {"attrs": {"replicas": 1, "workload_kind": "DaemonSet"}, "evidence_id": "E1"}
        g = SimpleNamespace(latest_evidence=lambda svc, kind, view=None: rep
                            if kind == "replica_count" else None)
        self.assertEqual(cc._scaling_config(g, None, "svc")["state"], "COMPLIANT")


if __name__ == "__main__":
    unittest.main()