"""Traceability (SCM) contracts evaluated against git repository facts.

证据强度约定与 architecture 一致：
- git 跟踪文件扫描是权威事实（CI 缺失 / 敏感文件入库可直接定罪）；
- 提交规范 / 热点集中 / 维护活跃度属倾向性迹象 -> signal 模式判 RISK_UNCONFIRMED；
- 仓库不可用 /  shallow 克隆 / 窗口无提交 -> INCONCLUSIVE，绝不判 VIOLATED。
"""
from __future__ import annotations

from analyzers.architecture import result


def _repo_ev(graph, kind):
    evs = graph.evidence(kind=kind, layer="source")
    return max(evs, key=lambda e: e.get("collected_at", 0)) if evs else None


def _available(graph):
    ev = _repo_ev(graph, "repo_metadata")
    return ev if ev and ev["attrs"].get("available") else None


def repo_baseline(graph, contract, service):
    ev = _available(graph)
    if not ev:
        return result()
    attrs = ev["attrs"]
    issues = []
    if attrs.get("shallow"):
        issues.append("shallow clone: commit history truncated")
    if not attrs.get("remotes"):
        issues.append("no git remote configured")
    if attrs.get("dirty"):
        issues.append("working tree has uncommitted changes")
    return result([ev], issues, signal=True)


def commit_message_hygiene(graph, contract, service):
    ev = _repo_ev(graph, "commit_history")
    if not ev:
        return result()
    attrs, params = ev["attrs"], contract.check_params
    issues = []
    if attrs.get("conventional_ratio") is not None and \
            attrs["conventional_ratio"] < params.get("min_conventional_ratio", 0.5):
        issues.append(f"conventional-commit ratio {attrs['conventional_ratio']:.0%} "
                      f"below {params.get('min_conventional_ratio', 0.5):.0%}")
    if attrs.get("short_message_ratio") is not None and \
            attrs["short_message_ratio"] > params.get("max_short_message_ratio", 0.3):
        issues.append(f"short commit messages account for {attrs['short_message_ratio']:.0%}")
    return result([ev], issues, signal=True, complete=bool(attrs.get("commits")))


def branch_release_management(graph, contract, service):
    meta = _available(graph)
    rel = _repo_ev(graph, "release_management")
    if not meta or not rel:
        return result()
    attrs, params = rel["attrs"], contract.check_params
    issues = []
    if not attrs.get("tag_count"):
        issues.append("no release tags in repository")
    elif not attrs.get("semver_tag_count"):
        issues.append("no semver-formatted release tags")
    since_tag = attrs.get("commits_since_last_tag")
    if since_tag is not None and since_tag > params.get("max_commits_since_tag", 100):
        issues.append(f"{since_tag} commits since last release tag")
    return result([meta, rel], issues, signal=True)


def ci_pipeline_present(graph, contract, service):
    ev = _repo_ev(graph, "ci_configuration")
    if not ev:
        return result()
    attrs = ev["attrs"]
    if not attrs.get("providers"):
        # 跟踪文件全量扫描是权威事实：无任何 CI 配置可直接定罪
        return result([ev], ["no CI pipeline configuration tracked in repository"])
    issues = [] if attrs.get("has_test") else ["CI pipelines contain no test stage"]
    return result([ev], issues, signal=bool(issues))


def repo_hygiene(graph, contract, service):
    ev = _repo_ev(graph, "repo_hygiene")
    if not ev:
        return result()
    attrs = ev["attrs"]
    sensitive = attrs.get("sensitive_files") or []
    if sensitive:
        # 有坏证据可定罪：敏感文件确实被 git 跟踪
        return result([ev], [f"tracked sensitive file: {p}" for p in sensitive[:10]])
    issues = []
    if not attrs.get("gitignore_present"):
        issues.append("no .gitignore in repository")
    issues.extend(f"large tracked file {f['path']} ({f['size_mb']}MB)"
                  for f in (attrs.get("large_files") or [])[:10])
    return result([ev], issues, signal=True)


def _image_tag(image: str):
    base = image.split("/")[-1]
    if "@" in base:
        return base.split("@", 1)[0], None, True
    name, _, tag = base.partition(":")
    return name, tag or None, False


def image_commit_traceability(graph, contract, service):
    imgs = graph.evidence(subject=service, kind="container_image", view="OBSERVED_CONFIG")
    if not imgs:
        return result()
    meta = _available(graph)
    if not meta:
        return result(imgs, complete=False)
    attrs, params = meta["attrs"], contract.check_params
    tags = set(attrs.get("tags") or [])
    shas = list(attrs.get("recent_commits") or [])
    if attrs.get("head_commit"):
        shas.append(attrs["head_commit"])
    min_len = int(params.get("sha_min_len", 7))
    issues = []
    for ev in imgs:
        image = ev["attrs"].get("image", "")
        _, tag, digest = _image_tag(image)
        if digest:
            issues.append(f"{image}: digest-pinned without git ref linkage")
        elif not tag or tag == "latest":
            issues.append(f"{image}: floating tag cannot be traced to a commit")
        elif tag in tags or (len(tag) >= min_len and any(s.startswith(tag) for s in shas)):
            continue
        else:
            issues.append(f"{image}: tag '{tag}' matches no git tag or recent commit")
    return result(imgs + [meta], issues, signal=True,
                  complete=bool(tags or shas) and not attrs.get("shallow"))


def gitops_single_source(graph, contract, service):
    ev = _repo_ev(graph, "gitops_manifest_source")
    if not ev:
        return result()
    attrs = ev["attrs"]
    if not attrs.get("manifest_dir_configured"):
        return result([ev], complete=False)
    desired = graph.evidence(kind="container_image", view="DESIRED_CONFIG")
    observed = graph.evidence(kind="container_image", view="OBSERVED_CONFIG")
    issues = []
    if not attrs.get("manifest_dir_in_repo"):
        issues.append("deployment manifests live outside the git repository")
    unmanaged = sorted({e["subject"] for e in observed} - {e["subject"] for e in desired})
    if unmanaged:
        issues.append(f"workloads not declared in git manifests: {', '.join(unmanaged)}")
    return result([ev] + desired + observed, issues, complete=bool(observed))


def change_hotspot_concentration(graph, contract, service):
    hot = _repo_ev(graph, "change_hotspots")
    if not hot:
        return result()
    hist = _repo_ev(graph, "commit_history")
    attrs, params = hot["attrs"], contract.check_params
    issues = []
    if attrs.get("total_commits", 0) >= params.get("min_commits", 20):
        share = attrs.get("top_file_share")
        if share is not None and share > params.get("top_file_share", 0.2):
            issues.append(f"top hotspot file accounts for {share:.0%} of commits")
        author_share = (hist or {}).get("attrs", {}).get("top_author_share")
        if author_share is not None and author_share > params.get("top_author_share", 0.8):
            issues.append(f"single author contributes {author_share:.0%} of commits (bus factor)")
    evidence = [hot] + ([hist] if hist else [])
    return result(evidence, issues, signal=True, complete=bool(attrs.get("total_commits")))


def service_maintenance_activity(graph, contract, service):
    hot = _repo_ev(graph, "change_hotspots")
    if not hot:
        return result()
    attrs, params = hot["attrs"], contract.check_params
    activity = attrs.get("service_activity") or []
    if not activity:
        return result([hot], complete=False)
    profile = getattr(graph, "profile", None) or {}
    critical = set(profile.get("critical_services") or [])
    repo_active = attrs.get("total_commits", 0) >= params.get("min_repo_commits", 10)
    stale_days = params.get("stale_days", 180)
    issues = []
    if repo_active:
        for s in activity:
            label = f"{s['service']} (critical)" if s["service"] in critical else s["service"]
            if not s.get("commits"):
                issues.append(f"{label} source unchanged in window while repository is active")
            elif s.get("last_commit_age_days") is not None and s["last_commit_age_days"] > stale_days:
                issues.append(f"{label} source last touched {s['last_commit_age_days']:.0f} days ago")
    return result([hot], issues, signal=True)


CHECKS = {fn.__name__: fn for fn in (
    repo_baseline, commit_message_hygiene, branch_release_management,
    ci_pipeline_present, repo_hygiene, image_commit_traceability,
    gitops_single_source, change_hotspot_concentration, service_maintenance_activity,
)}


def targets(graph, contract):
    if contract.static_check == "image_commit_traceability":
        return sorted({e["subject"] for e in
                       graph.evidence(kind="container_image", view="OBSERVED_CONFIG")})
    return sorted({e["subject"] for e in graph.evidence(kind="repo_metadata", layer="source")})