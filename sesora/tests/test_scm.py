"""Traceability (SCM) 维度单元测试：Git 采集器 + 确定性检查 + 风险生成接线。

不依赖集群/Neo4j/LLM，临时 git 仓库 + 桩图谱。
"""
import subprocess
import tempfile
import unittest
from pathlib import Path

from common.config import Config
from common.models import Evidence
from collectors import scm as scm_collector
from analyzers import scm
from analyzers.compliance_checker import check
from analyzers.risk_generator import generate
from contracts.loader import load_contracts


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=test@example.com",
         "-c", "user.name=Tester", "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True)


def _make_repo(root: Path, *, ci=True, sensitive=False, tag=True):
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("print('hello')\n")
    if ci:
        wf = repo / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yaml").write_text("jobs:\n  test:\n    steps:\n      - run: pytest\n")
    if sensitive:
        (repo / ".env").write_text("SECRET=abc\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "feat: initial commit")
    (repo / "src" / "main.py").write_text("print('hello world')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fix: greet the world")
    if tag:
        _git(repo, "tag", "v1.0.0")
    return repo


def _cfg(repo=None):
    return Config({"system_id": "test-system",
                   "source": {"repo_path": str(repo) if repo else None},
                   "kubernetes": {"manifest_dir": None},
                   "scm": {"history_days": 365, "max_commits": 100}})


class FakeGraph:
    """与 GraphQueries.evidence 语义一致的最小桩图谱。"""

    def __init__(self, evidence=(), profile=None):
        self._ev = [e.to_dict() if isinstance(e, Evidence) else e for e in evidence]
        self.profile = profile or {}

    def evidence(self, subject=None, kind=None, layer=None, view=None):
        out = []
        for e in self._ev:
            if subject and e.get("subject") != subject:
                continue
            if kind and e.get("kind") != kind:
                continue
            if layer and e.get("layer") != layer:
                continue
            if view and e.get("config_view") != view:
                continue
            out.append(e)
        return out

    def services(self):
        return sorted({e["subject"] for e in self._ev
                       if e.get("kind") == "container_image"})

    def service_props(self, svc):
        return {}


def _ev(kind, attrs, subject="repo/test-system", view=""):
    return Evidence(kind, "source", subject, attrs, "git", "test",
                    config_view=view, system_id="test-system")


def _contract(check_name, params=None):
    return next(c for c in load_contracts() if c.static_check == check_name)


class TestScmCollector(unittest.TestCase):
    def test_full_repo_facts(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), sensitive=True)
            evidence, status = scm_collector.collect(_cfg(repo), {})
            self.assertTrue(status["available"])
            kinds = {e.kind for e in evidence}
            self.assertEqual(kinds, {"repo_metadata", "commit_history", "change_hotspots",
                                     "repo_hygiene", "ci_configuration",
                                     "release_management", "gitops_manifest_source"})
            by_kind = {e.kind: e.attrs for e in evidence}
            self.assertTrue(by_kind["repo_metadata"]["available"])
            self.assertEqual(by_kind["commit_history"]["commits"], 2)
            self.assertEqual(by_kind["commit_history"]["conventional_ratio"], 1.0)
            self.assertEqual(by_kind["ci_configuration"]["providers"], ["github"])
            self.assertTrue(by_kind["ci_configuration"]["has_test"])
            self.assertIn(".env", by_kind["repo_hygiene"]["sensitive_files"])
            self.assertEqual(by_kind["release_management"]["tag_count"], 1)
            self.assertEqual(by_kind["release_management"]["commits_since_last_tag"], 0)
            self.assertEqual(status["commits_in_window"], 2)

    def test_non_git_dir_soft_fail(self):
        with tempfile.TemporaryDirectory() as d:
            evidence, status = scm_collector.collect(_cfg(Path(d)), {})
            self.assertFalse(status["available"])
            self.assertEqual(len(evidence), 1)
            self.assertFalse(evidence[0].attrs["available"])

    def test_unconfigured_repo_skipped(self):
        evidence, status = scm_collector.collect(_cfg(None), {})
        self.assertEqual(evidence, [])
        self.assertFalse(status["available"])

    def test_service_activity_by_source_dir(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            profile = {"service_mapping": {
                "svc-a": {"source_dir": "src"},
                "svc-b": {"source_dir": "elsewhere"}}}
            evidence, _ = scm_collector.collect(_cfg(repo), profile)
            hot = next(e.attrs for e in evidence if e.kind == "change_hotspots")
            activity = {s["service"]: s for s in hot["service_activity"]}
            self.assertEqual(activity["svc-a"]["commits"], 2)
            self.assertEqual(activity["svc-b"]["commits"], 0)


class TestScmChecks(unittest.TestCase):
    def test_repo_baseline(self):
        c = _contract("repo_baseline")
        clean = _ev("repo_metadata", {"available": True, "shallow": False,
                                      "remotes": ["https://example.com/r.git"], "dirty": False})
        self.assertEqual(check(FakeGraph([clean]), c, "repo/test-system")["state"], "COMPLIANT")
        shallow = _ev("repo_metadata", dict(clean.attrs, shallow=True))
        self.assertEqual(check(FakeGraph([shallow]), c, "repo/test-system")["state"],
                         "RISK_UNCONFIRMED")
        self.assertEqual(check(FakeGraph([]), c, "repo/test-system")["state"], "INCONCLUSIVE")

    def test_ci_absence_is_violation(self):
        c = _contract("ci_pipeline_present")
        absent = _ev("ci_configuration", {"providers": [], "workflow_files": [],
                                          "has_test": False, "has_build": False})
        self.assertEqual(check(FakeGraph([absent]), c, "repo/test-system")["state"], "VIOLATED")
        no_test = _ev("ci_configuration", {"providers": ["github"], "has_test": False})
        self.assertEqual(check(FakeGraph([no_test]), c, "repo/test-system")["state"],
                         "RISK_UNCONFIRMED")
        ok = _ev("ci_configuration", {"providers": ["github"], "has_test": True})
        self.assertEqual(check(FakeGraph([ok]), c, "repo/test-system")["state"], "COMPLIANT")

    def test_sensitive_files_convict(self):
        c = _contract("repo_hygiene")
        bad = _ev("repo_hygiene", {"gitignore_present": True,
                                   "sensitive_files": [".env"], "large_files": []})
        self.assertEqual(check(FakeGraph([bad]), c, "repo/test-system")["state"], "VIOLATED")
        soft = _ev("repo_hygiene", {"gitignore_present": False, "sensitive_files": [],
                                    "large_files": [{"path": "big.bin", "size_mb": 9.0}]})
        self.assertEqual(check(FakeGraph([soft]), c, "repo/test-system")["state"],
                         "RISK_UNCONFIRMED")

    def test_image_traceability(self):
        c = _contract("image_commit_traceability")
        meta = _ev("repo_metadata", {"available": True, "shallow": False,
                                     "tags": ["v1.2.0"], "recent_commits": ["a" * 40],
                                     "head_commit": "b" * 40})
        def img(tag):
            return Evidence("container_image", "deployment", "svc",
                            {"image": f"registry/svc:{tag}"}, "k8s_api", "test",
                            config_view="OBSERVED_CONFIG")
        tagged = FakeGraph([meta, img("v1.2.0")])
        self.assertEqual(check(tagged, c, "svc")["state"], "COMPLIANT")
        sha = FakeGraph([meta, img("a" * 12)])
        self.assertEqual(check(sha, c, "svc")["state"], "COMPLIANT")
        floating = FakeGraph([meta, img("latest")])
        self.assertEqual(check(floating, c, "svc")["state"], "RISK_UNCONFIRMED")
        unknown = FakeGraph([meta, img("build-42")])
        self.assertEqual(check(unknown, c, "svc")["state"], "RISK_UNCONFIRMED")

    def test_gitops_single_source(self):
        c = _contract("gitops_single_source")
        src = _ev("gitops_manifest_source", {"manifest_dir_configured": True,
                                             "manifest_dir_in_repo": True})
        def img(svc, view):
            return Evidence("container_image", "deployment", svc,
                            {"image": f"registry/{svc}:v1"}, "k8s_api", "test", config_view=view)
        consistent = FakeGraph([src, img("svc", "DESIRED_CONFIG"), img("svc", "OBSERVED_CONFIG")])
        self.assertEqual(check(consistent, c, "repo/test-system")["state"], "COMPLIANT")
        unmanaged = FakeGraph([src, img("svc", "DESIRED_CONFIG"),
                               img("svc", "OBSERVED_CONFIG"), img("rogue", "OBSERVED_CONFIG")])
        self.assertEqual(check(unmanaged, c, "repo/test-system")["state"], "VIOLATED")
        outside = _ev("gitops_manifest_source", {"manifest_dir_configured": True,
                                                 "manifest_dir_in_repo": False})
        g = FakeGraph([outside, img("svc", "DESIRED_CONFIG"), img("svc", "OBSERVED_CONFIG")])
        self.assertEqual(check(g, c, "repo/test-system")["state"], "VIOLATED")

    def test_commit_hygiene_and_maintenance_signals(self):
        c = _contract("commit_message_hygiene")
        poor = _ev("commit_history", {"commits": 30, "conventional_ratio": 0.1,
                                      "short_message_ratio": 0.5})
        self.assertEqual(check(FakeGraph([poor]), c, "repo/test-system")["state"],
                         "RISK_UNCONFIRMED")
        c = _contract("service_maintenance_activity")
        hot = _ev("change_hotspots", {
            "total_commits": 50,
            "service_activity": [{"service": "checkout", "commits": 0,
                                  "last_commit_age_days": None},
                                 {"service": "frontend", "commits": 10,
                                  "last_commit_age_days": 300.0}]})
        g = FakeGraph([hot], profile={"critical_services": ["checkout"]})
        res = check(g, c, "repo/test-system")
        self.assertEqual(res["state"], "RISK_UNCONFIRMED")
        self.assertIn("checkout (critical)", res["detail"])
        self.assertIn("frontend", res["detail"])

    def test_targets(self):
        meta = _ev("repo_metadata", {"available": True})
        img = Evidence("container_image", "deployment", "svc", {"image": "x:v1"},
                       config_view="OBSERVED_CONFIG")
        g = FakeGraph([meta, img])
        self.assertEqual(scm.targets(g, _contract("repo_baseline")), ["repo/test-system"])
        self.assertEqual(scm.targets(g, _contract("image_commit_traceability")), ["svc"])
        self.assertEqual(scm.targets(FakeGraph([]), _contract("repo_baseline")), [])


class TestScmWiring(unittest.TestCase):
    def test_risk_generator_direct_findings(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), ci=False, sensitive=True)
            evidence, _ = scm_collector.collect(_cfg(repo), {})
            g = FakeGraph(evidence)
            contracts = [c for c in load_contracts() if c.dimension == "traceability"]
            direct, hypotheses = generate(g, contracts, "test-system")
            self.assertEqual(hypotheses, [])  # 静态契约不进实验闭环
            states = {c.id: r["state"] for c, _, r in direct}
            self.assertEqual(states["SCM-004"], "VIOLATED")   # 无 CI
            self.assertEqual(states["SCM-005"], "VIOLATED")   # .env 入库
            self.assertEqual(states["SCM-001"], "RISK_UNCONFIRMED")  # 无 remote
            self.assertEqual(states["SCM-002"], "COMPLIANT")  # conventional 提交
            self.assertTrue(all(t == "repo/test-system" for _, t, _ in direct))

    def test_collector_to_check_pipeline(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            evidence, _ = scm_collector.collect(_cfg(repo), {})
            g = FakeGraph(evidence)
            for c in load_contracts():
                if c.dimension != "traceability" or c.static_check == "image_commit_traceability":
                    continue
                res = check(g, c, "repo/test-system")
                self.assertIn(res["state"], {"COMPLIANT", "VIOLATED",
                                             "RISK_UNCONFIRMED", "INCONCLUSIVE"})


if __name__ == "__main__":
    unittest.main()