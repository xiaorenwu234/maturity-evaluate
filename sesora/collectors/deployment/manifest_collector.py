"""Git/Helm 渲染后 Manifest 采集器：DESIRED_CONFIG 证据。

- 递归扫描 manifest_dir 下 *.yaml / *.yml（跳过 kustomization/Chart 元文件）；
- 自动发现目录内 Helm chart（含 Chart.yaml 的目录）并用 `helm template` 渲染，
  亦可通过 kubernetes.helm_charts 显式指定额外 chart、kubernetes.helm_values
  传入 -f values 文件；helm 不可用或渲染失败时记录到 manifest_meta.skipped，
  不中断采集；
- 覆盖 Deployment/StatefulSet/DaemonSet/Service/HPA 五类 kind 与 kind=List。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import yaml

from common.config import Config, git_commit
from common.models import Evidence
from collectors.deployment._extract import (extract_deployment, extract_service,
                                            extract_hpa, extract_statefulset,
                                            extract_daemonset)

_EXTRACTORS = {
    "Deployment": extract_deployment,
    "StatefulSet": extract_statefulset,
    "DaemonSet": extract_daemonset,
    "Service": extract_service,
    "HorizontalPodAutoscaler": extract_hpa,
}
_SKIP_NAMES = {"kustomization.yaml", "kustomization.yml", "Chart.yaml"}


def _iter_docs(text: str):
    for doc in yaml.safe_load_all(text):
        if isinstance(doc, dict) and doc.get("kind") == "List":
            for item in doc.get("items") or []:
                if isinstance(item, dict) and "kind" in item:
                    yield item
        elif isinstance(doc, dict) and "kind" in doc:
            yield doc


def _render_chart(chart: Path, cfg: Config) -> tuple[str, str | None]:
    """helm template 渲染 chart，返回 (yaml 文本, 错误信息)。"""
    cmd = ["helm", "template", cfg.system_id or chart.name, str(chart),
           "--namespace", cfg.kubernetes.get("namespace", "default")]
    for v in cfg.kubernetes.get("helm_values") or []:
        cmd += ["-f", str(cfg.resolve(v))]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "", str(e)
    if proc.returncode != 0:
        return "", (proc.stderr or "").strip()[:500]
    return proc.stdout, None


def collect(cfg: Config, profile: dict) -> dict:
    mdir = Path(cfg.kubernetes.manifest_dir)
    commit = cfg.source.get("commit") or git_commit(cfg.source.repo_path)
    evs: list[Evidence] = []
    docs = []
    meta = {"files": 0, "helm_charts": [], "skipped": []}

    def _ingest(doc: dict, source: str):
        docs.append(doc)
        fn = _EXTRACTORS.get(doc["kind"])
        if fn:
            evs.extend(fn(doc, "DESIRED_CONFIG", cfg.system_id, commit, source))

    # 1. Helm chart：目录内自动发现 + 配置显式指定
    chart_dirs = sorted({p.parent for p in mdir.rglob("Chart.yaml")})
    for extra in cfg.kubernetes.get("helm_charts") or []:
        p = cfg.resolve(extra)
        if p.is_dir() and p not in chart_dirs:
            chart_dirs.append(p)
    helm_ok = shutil.which("helm") is not None
    rendered_dirs = set()
    for chart in chart_dirs:
        if not helm_ok:
            meta["skipped"].append({"path": str(chart),
                                    "reason": "helm binary unavailable"})
            continue
        text, err = _render_chart(chart, cfg)
        if err:
            meta["skipped"].append({"path": str(chart),
                                    "reason": f"helm template failed: {err}"})
            continue
        try:
            for doc in _iter_docs(text):
                _ingest(doc, f"helm:{chart.name}")
        except yaml.YAMLError as e:
            meta["skipped"].append({"path": str(chart),
                                    "reason": f"rendered yaml parse error: {e}"})
            continue
        rendered_dirs.add(chart)
        meta["helm_charts"].append(str(chart))

    # 2. 普通 manifest：递归 *.yaml / *.yml
    files = sorted({p for pat in ("*.yaml", "*.yml") for p in mdir.rglob(pat)})
    for f in files:
        if f.name in _SKIP_NAMES:
            continue
        if any(f.is_relative_to(d) for d in rendered_dirs):
            continue  # 已渲染 chart 的原始文件（含 Go 模板）不再直接解析
        if any(f.is_relative_to(d) and "templates" in f.relative_to(d).parts
               for d in chart_dirs):
            continue  # 未渲染 chart 的 templates/ 无法直接解析
        try:
            file_docs = list(_iter_docs(f.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError) as e:
            meta["skipped"].append({"path": str(f), "reason": str(e)[:200]})
            continue
        meta["files"] += 1
        rel = f.relative_to(mdir).as_posix()  # 统一正斜杠，跨平台一致的 source 标识
        for doc in file_docs:
            _ingest(doc, f"manifest:{rel}")
    return {"evidence": evs, "manifest_docs": docs, "manifest_meta": meta}