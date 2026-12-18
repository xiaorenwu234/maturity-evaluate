"""Git 仓库追踪与分析采集器：traceability（SCM）维度证据。

覆盖三类事实：
- 工程过程：仓库基线 / 提交历史规范 / 分支与 Release / CI 配置 / 仓库卫生；
- GitOps 可追溯：部署清单是否版本化在 Git 仓库内（集群侧覆盖由分析器联图判定）；
- 变更历史：热点文件 / 代码 churn / 按画像 source_dir 归属的服务修改活跃度。

软失败约定：repo_path 未配置时不产出证据（契约不进入评估）；
配置了但不是 git 仓库时产出 available=False 的 repo_metadata（契约判 INCONCLUSIVE）；
单个分析段失败只记入 status["errors"]，不阻塞主链路。
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

from common.models import Evidence

_CONVENTIONAL = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([^)]+\))?!?:\s", re.I)
_SEMVER = re.compile(r"^v?\d+\.\d+(\.\d+)?(-[\w.]+)?$")
_TEST_STAGE = re.compile(r"\b(tests?|pytest|jest|mocha|junit|unittest)\b", re.I)
_BUILD_STAGE = re.compile(r"\b(build|compile|kaniko|docker build|make)\b", re.I)
_SENSITIVE_PATTERNS = (
    ".env", ".env.*", "id_rsa", "id_rsa.*", "id_dsa", "id_ecdsa", "id_ed25519",
    "*.pem", "*.key", "*.p12", "*.pfx", "*credentials*",
)
_CI_PROVIDERS = (
    ("github", lambda p: p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml"))),
    ("gitlab", lambda p: p == ".gitlab-ci.yml"),
    ("jenkins", lambda p: Path(p).name.startswith("Jenkinsfile")),
    ("circleci", lambda p: p == ".circleci/config.yml"),
    ("azure", lambda p: p == "azure-pipelines.yml"),
    ("travis", lambda p: p == ".travis.yml"),
    ("cloudbuild", lambda p: p == "cloudbuild.yaml"),
    ("bitbucket", lambda p: p == "bitbucket-pipelines.yml"),
    ("drone", lambda p: p == ".drone.yml"),
)
_SKIP_DIRS = {"node_modules", "vendor", "genproto", "dist", "build", ".git"}


def _git(repo, *args, timeout=60):
    p = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout


def _is_sensitive(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in _SENSITIVE_PATTERNS)


def _numstat_path(raw: str) -> str:
    """numstat 重命名路径 '{old => new}/file' / 'old => new' 取新路径。"""
    if " => " not in raw:
        return raw
    while "{" in raw and " => " in raw:
        pre, rest = raw.split("{", 1)
        inner, post = rest.split("}", 1)
        raw = pre + inner.split(" => ", 1)[1] + post
    return raw.split(" => ", 1)[-1]


def _skipped(path: str) -> bool:
    return any(part in _SKIP_DIRS for part in Path(path).parts)


def collect(cfg, profile):
    settings = cfg.get("scm", {}) or {}
    history_days = int(settings.get("history_days", 365))
    max_commits = int(settings.get("max_commits", 2000))
    recent_n = int(settings.get("recent_commits", 200))
    large_mb = float(settings.get("large_file_mb", 5))

    repo_path = cfg.source.get("repo_path")
    if not repo_path:
        return [], {"available": False, "reason": "source.repo_path not configured"}
    repo = cfg.resolve(repo_path)
    subject = f"repo/{cfg.system_id}"
    sid = cfg.system_id

    def ev(kind, attrs, method, version=""):
        return Evidence(kind, "source", subject, attrs, "git", method,
                        str(repo), system_id=sid, version=version)

    rc, _ = _git(repo, "rev-parse", "--git-dir")
    if rc != 0:
        return [ev("repo_metadata", {"available": False, "reason": "not a git repository"},
                   "git rev-parse --git-dir")], \
            {"available": False, "reason": "not a git repository"}

    evidence, status, errors = [], {"available": True}, {}
    since = f"--since={history_days}.days"
    limit = f"--max-count={max_commits}"

    # ---- 仓库基线元数据 ----
    _, head = _git(repo, "rev-parse", "HEAD")
    head = head.strip()
    _, branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _, shallow = _git(repo, "rev-parse", "--is-shallow-repository")
    _, remotes_out = _git(repo, "remote", "-v")
    remotes = sorted({line.split()[1] for line in remotes_out.splitlines()
                      if len(line.split()) >= 2})
    _, porcelain = _git(repo, "status", "--porcelain")
    _, branches_out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    _, tags_out = _git(repo, "for-each-ref", "--sort=-creatordate",
                       "--format=%(refname:short)%09%(objectname)%09%(*objectname)%09%(creatordate:unix)",
                       "refs/tags")
    tags = []
    for line in tags_out.splitlines():
        parts = line.split("\t")
        if parts and parts[0]:
            tags.append({"name": parts[0],
                         "commit": (parts[2] or parts[1]) if len(parts) > 2 else parts[1],
                         "created_at": int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None})
    _, count_out = _git(repo, "rev-list", "--count", "HEAD")
    _, last_out = _git(repo, "log", "-1", "--format=%ct")
    _, roots_out = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    first_at = None
    root = roots_out.splitlines()[0] if roots_out.strip() else None
    if root:
        _, first_out = _git(repo, "log", "-1", "--format=%ct", root)
        first_at = int(first_out) if first_out.strip().isdigit() else None
    _, recent_out = _git(repo, "log", f"--max-count={recent_n}", "--format=%H")
    recent_commits = recent_out.split()
    last_at = int(last_out) if last_out.strip().isdigit() else None
    meta_attrs = {
        "available": True, "head_commit": head, "branch": branch.strip(),
        "branches": branches_out.split(), "remotes": remotes,
        "shallow": shallow.strip() == "true", "dirty": bool(porcelain.strip()),
        "total_commits": int(count_out) if count_out.strip().isdigit() else None,
        "first_commit_at": first_at, "last_commit_at": last_at,
        "tags": [t["name"] for t in tags][:100], "recent_commits": recent_commits,
    }
    evidence.append(ev("repo_metadata", meta_attrs, "git repository baseline snapshot", head))
    status["head_commit"] = head

    # ---- 提交历史统计（窗口内） ----
    try:
        _, log_out = _git(repo, "log", since, limit, "--format=%H%x1f%ct%x1f%an%x1f%P%x1f%s")
        records = []
        for line in log_out.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 5:
                records.append({"sha": parts[0], "ts": int(parts[1]), "author": parts[2],
                                "merge": len(parts[3].split()) > 1, "subject": parts[4]})
        n = len(records)
        authors = Counter(r["author"] for r in records)
        weeks = Counter(r["ts"] // 604800 for r in records)
        history_attrs = {
            "window_days": history_days, "commits": n, "authors": len(authors),
            "merge_ratio": round(sum(r["merge"] for r in records) / n, 3) if n else None,
            "conventional_ratio": round(sum(bool(_CONVENTIONAL.match(r["subject"]))
                                            for r in records) / n, 3) if n else None,
            "short_message_ratio": round(sum(len(r["subject"].strip()) < 10
                                             for r in records) / n, 3) if n else None,
            "avg_message_len": round(sum(len(r["subject"]) for r in records) / n, 1) if n else None,
            "top_author_share": round(max(authors.values()) / n, 3) if n else None,
            "active_weeks": len(weeks),
            "commits_per_week": round(n / max(1.0, history_days / 7), 2),
        }
        evidence.append(ev("commit_history", history_attrs, "git log window statistics", head))
        status["commits_in_window"] = n
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        errors["commit_history"] = str(error)

    # ---- 变更热点与服务活跃度 ----
    try:
        _, hot_out = _git(repo, "log", since, limit, "--numstat", "--format=%x1e%H%x1f%ct")
        file_commits, file_churn, file_last = Counter(), Counter(), {}
        touched = []  # [(ts, [paths])]
        total = 0
        for chunk in hot_out.split("\x1e"):
            lines = chunk.strip().splitlines()
            if not lines or "\x1f" not in lines[0]:
                continue
            _, ts_raw = lines[0].split("\x1f", 1)
            ts = int(ts_raw) if ts_raw.isdigit() else 0
            total += 1
            paths = []
            for line in lines[1:]:
                cols = line.split("\t")
                if len(cols) != 3:
                    continue
                path = _numstat_path(cols[2])
                if _skipped(path):
                    continue
                paths.append(path)
                file_commits[path] += 1
                added = int(cols[0]) if cols[0].isdigit() else 0
                deleted = int(cols[1]) if cols[1].isdigit() else 0
                file_churn[path] += added + deleted
                file_last[path] = max(file_last.get(path, 0), ts)
            touched.append((ts, paths))
        top_files = [{"path": p, "commits": c, "churn": file_churn[p],
                      "last_commit_age_days": round((time.time() - file_last[p]) / 86400, 1)}
                     for p, c in file_commits.most_common(15)]
        now = time.time()
        activity = []
        for svc, m in (profile.get("service_mapping") or {}).items():
            src_dir = (m.get("source_dir") or "").strip("/")
            if not src_dir:
                continue
            prefix = src_dir + "/"
            hits = [(ts, p) for ts, paths in touched for p in paths
                    if p == src_dir or p.startswith(prefix)]
            last_ts = max((ts for ts, _ in hits), default=None)
            activity.append({
                "service": svc, "source_dir": src_dir, "commits": len(hits),
                "last_commit_age_days": round((now - last_ts) / 86400, 1) if last_ts else None,
            })
        hot_attrs = {
            "window_days": history_days, "total_commits": total,
            "top_file_share": round(top_files[0]["commits"] / total, 3) if top_files and total else None,
            "top_files": top_files, "service_activity": activity,
        }
        evidence.append(ev("change_hotspots", hot_attrs, "git log numstat hotspot analysis", head))
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        errors["change_hotspots"] = str(error)

    # ---- 仓库卫生（跟踪文件权威扫描） ----
    tracked = []
    try:
        _, tree_out = _git(repo, "ls-tree", "-r", "-l", "HEAD")
        for line in tree_out.splitlines():
            cols = line.split("\t", 1)
            if len(cols) != 2:
                continue
            fields = cols[0].split()
            size = int(fields[3]) if len(fields) > 3 and fields[3].isdigit() else 0
            tracked.append((cols[1], size))
        sensitive = [p for p, _ in tracked if _is_sensitive(Path(p).name)]
        large = [{"path": p, "size_mb": round(s / 1048576, 2)}
                 for p, s in tracked if s > large_mb * 1048576]
        evidence.append(ev("repo_hygiene", {
            "gitignore_present": (repo / ".gitignore").exists(),
            "tracked_files": len(tracked),
            "total_size_mb": round(sum(s for _, s in tracked) / 1048576, 2),
            "sensitive_files": sensitive[:50], "large_files": large[:50],
        }, "git ls-tree tracked file scan", head))
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        errors["repo_hygiene"] = str(error)

    # ---- CI 配置 ----
    try:
        paths = [p for p, _ in tracked]
        providers = sorted({name for name, match in _CI_PROVIDERS if any(match(p) for p in paths)})
        workflow_files = [p for p in paths if any(match(p) for _, match in _CI_PROVIDERS)]
        has_test = has_build = False
        for p in workflow_files[:20]:
            try:
                text = (repo / p).read_text(errors="ignore")[:20000]
            except OSError:
                continue
            has_test |= bool(_TEST_STAGE.search(text))
            has_build |= bool(_BUILD_STAGE.search(text))
        evidence.append(ev("ci_configuration", {
            "providers": providers, "workflow_files": workflow_files[:50],
            "has_test": has_test, "has_build": has_build,
        }, "tracked CI pipeline file scan", head))
    except (OSError, ValueError) as error:
        errors["ci_configuration"] = str(error)

    # ---- Release 管理 ----
    try:
        semver_tags = [t["name"] for t in tags if _SEMVER.match(t["name"])]
        latest = tags[0] if tags else None
        since_tag = None
        if latest:
            rc, out = _git(repo, "rev-list", "--count", f"{latest['name']}..HEAD")
            since_tag = int(out) if rc == 0 and out.strip().isdigit() else None
        evidence.append(ev("release_management", {
            "tag_count": len(tags), "semver_tag_count": len(semver_tags),
            "latest_tag": latest["name"] if latest else None,
            "latest_tag_age_days": round((time.time() - latest["created_at"]) / 86400, 1)
            if latest and latest["created_at"] else None,
            "commits_since_last_tag": since_tag,
            "recent_tags": [t["name"] for t in tags[:20]],
        }, "git tag release analysis", head))
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        errors["release_management"] = str(error)

    # ---- GitOps：部署清单是否版本化在仓库内 ----
    try:
        manifest_dir = cfg.kubernetes.get("manifest_dir")
        in_repo, tracked_manifests = False, 0
        if manifest_dir:
            mpath = cfg.resolve(manifest_dir)
            try:
                rel = mpath.resolve().relative_to(repo.resolve())
                in_repo = True
                prefix = str(rel)
                tracked_manifests = sum(
                    1 for p, _ in tracked
                    if p.startswith(prefix + "/") and p.endswith((".yaml", ".yml")))
            except ValueError:
                in_repo = False
        evidence.append(ev("gitops_manifest_source", {
            "manifest_dir_configured": bool(manifest_dir),
            "manifest_dir_in_repo": in_repo,
            "tracked_manifest_files": tracked_manifests,
        }, "manifest directory git tracking check", head))
    except (OSError, ValueError) as error:
        errors["gitops_manifest_source"] = str(error)

    status["evidence"] = len(evidence)
    if errors:
        status["errors"] = errors
    return evidence, status