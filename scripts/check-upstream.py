#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check-upstream.py — Multi-source reference repository tracker & triage tool for wb-proxy.

Pure Python stdlib (no third-party dependencies). Supports both legacy single-repo baseline JSON
and schema_version=2 multi-source radar JSON (`sources: [...]`). Works locally (via `GITHUB_TOKEN`,
`GH_TOKEN`, `gh auth token`, or unauthenticated GitHub REST API) and in GitHub Actions.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASELINE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "docs",
    "upstream-baseline.json",
)
GITHUB_API = "https://api.github.com"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

P0_KEYWORDS = (
    "11-128", "11140", "11101", "11102", "12403", "12153", "12155", "6020", "6004",
    "capacityunit", "user-agent", "ua_style", "device_header", "device-token",
    "x-device-token", "x-device", "turing", "turing-sdk", "cn_linux",
    "/v3/config", "/console/chat", "refresh token", "refreshtoken",
    "invalid_grant", "billing", "credit", "point", "gzip", "waf", "ban", "risk",
    "fingerprint", "model_identity", "5.11", "5.12", "5.13", "6.0",
    "session_heartbeat", "httpdns",
    "风控", "封禁", "渠道校验", "指纹", "资源点", "图灵",
)
P1_KEYWORDS = (
    "stream", "sse", "tool_call", "tool call", "anthropic", "responses",
    "compensation", "trial", "region", "checkin", "check-in", "travel",
    "keepalive", "fallback", "modalit", "cross_realm", "cross-realm",
    "concurrency", "in_flight", "timeout", "socks5", "proxy", "trace", "tap",
    "watchdog", "pricing", "quota", "oauth", "login", "skip_tasks", "429",
    "502", "503", "401", "403", "400", "slow_mode", "inference_direct",
    "pool_scope", "annual_report", "blind", "buddy",
    "流式", "保活", "需重登", "积分", "补偿", "签到", "限流", "令牌", "续期",
    "并发", "超时", "工具调用", "模态", "模型映射", "活动码", "抽奖", "年度报告",
)
P0_PATH_PREFIXES = ("upstream/", "backend/wb_", "gateway/")
P0_PATH_BASENAMES = ("native_modalities.json", "pricing.json", "wb_identity.py", "wb_accounts.py", "wb_proxy.py")
P1_PATH_PREFIXES = ("backend/app/services/", "scripts/")
P1_PATH_BASENAMES = ("CHANGELOG.md", "wb_tasks.py")
LOW_ONLY_PREFIXES = ("frontend/", "web/", "ui/", "deploy/", "nginx/", "docker-monitor/", "docs/")

TARGET_MAPPINGS = [
    (("user-agent", "ua_style", "device_header", "x-device", "turing", "cn_linux", "5.11", "5.12", "5.13", "version", "/v3/config", "12403", "httpdns"),
     "app/wb_identity.py"),
    (("11-128", "11101", "6020", "stream", "sse", "tool_call", "tool call", "anthropic", "responses",
      "gzip", "/console/chat", "model_identity", "timeout", "compat", "max_tokens", "image", "inference_direct", "pool_scope"),
     "app/wb_proxy.py / app/wb_compat.py"),
    (("capacityunit", "credit", "billing", "11140", "12153", "12155", "refresh", "oauth", "login", "risk", "401", "ban", "keepalive", "6004", "session_heartbeat"),
     "app/wb_accounts.py / app/wb_scheduler.py / app/wb_account_risk.py"),
    (("compensation", "checkin", "check-in", "travel", "school", "skip_tasks", "trial", "region", "annual_report", "活动码", "抽奖", "buddy"),
     "app/wb_tasks.py / app/wb_region.py"),
    (("modalit", "11102", "fallback", "pricing", "catalog", "native_modalities"),
     "app/native_modalities.json / app/wb_model_recovery.py"),
    (("concurrency", "in_flight", "cross_realm", "cross-realm", "socks5", "watchdog", "tap", "slow_mode"),
     "app/wb_settings.py / app/wb_watchdog.py / app/wb_tap.py"),
]


def resolve_token():
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = str(os.environ.get(key) or "").strip()
        if val:
            return val
    if shutil.which("gh"):
        try:
            proc = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            tok = (proc.stdout or "").strip()
            if proc.returncode == 0 and tok:
                return tok
        except Exception:
            pass
    return ""


def github_get_json(path, token=""):
    url = path if path.startswith("http") else f"{GITHUB_API}{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "wb-proxy-upstream-tracker/2.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _norm_tag(tag):
    return str(tag or "").strip()


def _escape_issue_refs(text):
    """Wrap bare #123 in backticks so GitHub does not auto-link to this repo."""
    return re.sub(r"(?<![A-Za-z0-9_/`])#(\d+)", r"`#\1`", str(text or ""))


def classify_change(text, files=None):
    """Classify a release or commit into P0 / P1 / Low with matched reasons and wb-proxy targets."""
    low_text = str(text or "").lower()
    file_list = [str(f or "").replace("\\", "/") for f in (files or [])]

    p0_hits = [kw for kw in P0_KEYWORDS if kw in low_text]
    p1_hits = [kw for kw in P1_KEYWORDS if kw in low_text]

    path_p0 = [
        f for f in file_list
        if f.startswith(P0_PATH_PREFIXES) or os.path.basename(f) in P0_PATH_BASENAMES
    ]
    path_p1 = [
        f for f in file_list
        if f.startswith(P1_PATH_PREFIXES) or os.path.basename(f) in P1_PATH_BASENAMES
    ]

    if p0_hits or path_p0:
        priority = "P0"
        reasons = sorted(set(p0_hits[:5] + (["core-path"] if path_p0 else [])))
    elif p1_hits or path_p1:
        priority = "P1"
        reasons = sorted(set(p1_hits[:5] + ([os.path.basename(path_p1[0])] if path_p1 else [])))
    elif file_list and all(f.startswith(LOW_ONLY_PREFIXES) for f in file_list):
        priority = "Low"
        reasons = ["ui/deploy/docs-only"]
    else:
        priority = "Low"
        reasons = ["general"]

    targets = []
    combined = low_text + " " + " ".join(f.lower() for f in file_list)
    for keywords, target in TARGET_MAPPINGS:
        if any(kw in combined for kw in keywords):
            if target not in targets:
                targets.append(target)
    if not targets and priority in ("P0", "P1"):
        targets.append("app/wb_proxy.py")

    return {
        "priority": priority,
        "reasons": reasons,
        "targets": targets,
    }


def collect_upstream_diff(baseline, fetcher=None, token=""):
    """Collect releases, commits, and triage summary for a single reference repository."""
    repo = str(baseline.get("repo") or "ithtelab/workbuddy-manager").strip()
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid GitHub repo: {repo!r}")

    last_tag = _norm_tag(baseline.get("last_tag"))
    last_sha = str(baseline.get("last_commit_sha") or "").strip()
    tier = str(baseline.get("tier") or "primary").strip()
    role = str(baseline.get("role") or "").strip()
    get_json = fetcher or (lambda p: github_get_json(p, token=token))

    # 1. Releases
    releases_raw = get_json(f"/repos/{repo}/releases?per_page=10")
    new_releases = []
    latest_tag = last_tag
    if isinstance(releases_raw, list) and releases_raw:
        latest_tag = _norm_tag(releases_raw[0].get("tag_name")) or last_tag
        for rel in releases_raw:
            tag = _norm_tag(rel.get("tag_name"))
            if not tag:
                continue
            if last_tag and tag == last_tag:
                break
            title = str(rel.get("name") or tag).strip()
            body = str(rel.get("body") or "").strip()
            triage = classify_change(f"{tag}\n{title}\n{body}")
            new_releases.append({
                "tag": tag,
                "name": title,
                "published_at": str(rel.get("published_at") or ""),
                "url": str(rel.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}"),
                "body": body,
                "triage": triage,
            })

    # 2. Commits & changed files since baseline SHA
    commits_out = []
    changed_files = []
    latest_sha = last_sha
    compare_status = "unknown"
    total_ahead = 0
    compare_url = f"https://github.com/{repo}/commits"

    compare_data = None
    if last_sha:
        try:
            compare_data = get_json(f"/repos/{repo}/compare/{urllib.parse.quote(last_sha)}...HEAD")
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 422):
                raise
            compare_data = None

    if isinstance(compare_data, dict):
        compare_status = str(compare_data.get("status") or "ahead")
        total_ahead = int(compare_data.get("ahead_by") or 0)
        compare_url = str(compare_data.get("html_url") or compare_url)
        raw_files = compare_data.get("files") or []
        changed_files = [str(f.get("filename") or "") for f in raw_files if isinstance(f, dict) and f.get("filename")]
        raw_commits = compare_data.get("commits") or []
        if raw_commits:
            latest_sha = str(raw_commits[-1].get("sha") or last_sha)
        for c in reversed(raw_commits[-40:]):
            sha = str(c.get("sha") or "")
            msg = str(((c.get("commit") or {}).get("message") or "")).strip()
            subj = msg.splitlines()[0] if msg else ""
            date = str((((c.get("commit") or {}).get("author") or {}).get("date")) or "")
            url = str(c.get("html_url") or f"https://github.com/{repo}/commit/{sha}")
            triage = classify_change(msg)
            commits_out.append({
                "sha": sha[:8],
                "full_sha": sha,
                "subject": subj,
                "date": date,
                "url": url,
                "triage": triage,
            })
    else:
        recent = get_json(f"/repos/{repo}/commits?per_page=20")
        compare_status = "fallback_recent"
        if isinstance(recent, list) and recent:
            latest_sha = str(recent[0].get("sha") or last_sha)
            for c in recent:
                sha = str(c.get("sha") or "")
                if last_sha and sha.startswith(last_sha):
                    break
                msg = str(((c.get("commit") or {}).get("message") or "")).strip()
                subj = msg.splitlines()[0] if msg else ""
                date = str((((c.get("commit") or {}).get("author") or {}).get("date")) or "")
                url = str(c.get("html_url") or f"https://github.com/{repo}/commit/{sha}")
                triage = classify_change(msg)
                commits_out.append({
                    "sha": sha[:8],
                    "full_sha": sha,
                    "subject": subj,
                    "date": date,
                    "url": url,
                    "triage": triage,
                })
            total_ahead = len(commits_out)

    file_triage = classify_change("", files=changed_files) if changed_files else {"priority": "Low", "reasons": [], "targets": []}
    p0_commits = [c for c in commits_out if c["triage"]["priority"] == "P0"]
    p1_commits = [c for c in commits_out if c["triage"]["priority"] == "P1"]
    low_commits = [c for c in commits_out if c["triage"]["priority"] == "Low"]

    has_updates = bool(new_releases or total_ahead > 0)
    has_important = bool(
        new_releases
        or p0_commits
        or p1_commits
        or (changed_files and file_triage["priority"] in ("P0", "P1"))
    )

    all_targets = []
    for item in new_releases + p0_commits + p1_commits:
        for tgt in item["triage"]["targets"]:
            if tgt not in all_targets:
                all_targets.append(tgt)
    for tgt in file_triage["targets"]:
        if tgt not in all_targets:
            all_targets.append(tgt)

    return {
        "repo": repo,
        "tier": tier,
        "role": role,
        "ok": True,
        "error": "",
        "checked_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseline_tag": last_tag,
        "baseline_sha": last_sha,
        "latest_tag": latest_tag,
        "latest_sha": latest_sha,
        "latest_short_sha": latest_sha[:8] if latest_sha else "",
        "compare_status": compare_status,
        "compare_url": compare_url,
        "ahead_by": total_ahead,
        "has_updates": has_updates,
        "has_important_updates": has_important,
        "new_releases": new_releases,
        "commits": commits_out,
        "p0_count": len(p0_commits),
        "p1_count": len(p1_commits),
        "low_count": len(low_commits),
        "changed_files": changed_files,
        "file_triage": file_triage,
        "suggested_targets": all_targets,
    }


def normalize_sources(baseline):
    """Return a list of source baseline dicts from either v2 multi-source or legacy single-repo JSON."""
    if not isinstance(baseline, dict):
        return []
    if isinstance(baseline.get("sources"), list):
        return [dict(s) for s in baseline["sources"] if isinstance(s, dict) and s.get("repo")]
    if baseline.get("repo"):
        return [dict(baseline)]
    return []


def collect_multi_source_diff(baseline, fetcher=None, token="", source_filter=""):
    """Collect and aggregate diffs across all configured reference sources with per-source error isolation."""
    sources = normalize_sources(baseline)
    needle = str(source_filter or "").strip().lower()
    if needle:
        sources = [s for s in sources if needle in str(s.get("repo") or "").lower()]

    checked_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = []
    for src in sources:
        repo = str(src.get("repo") or "").strip()
        try:
            res = collect_upstream_diff(src, fetcher=fetcher, token=token)
            results.append(res)
        except Exception as exc:
            results.append({
                "repo": repo,
                "tier": str(src.get("tier") or "secondary"),
                "role": str(src.get("role") or ""),
                "ok": False,
                "error": str(exc)[:300],
                "checked_at": checked_at,
                "baseline_tag": _norm_tag(src.get("last_tag")),
                "baseline_sha": str(src.get("last_commit_sha") or "").strip(),
                "latest_tag": _norm_tag(src.get("last_tag")),
                "latest_sha": str(src.get("last_commit_sha") or "").strip(),
                "latest_short_sha": str(src.get("last_commit_sha") or "")[:8],
                "compare_status": "error",
                "compare_url": f"https://github.com/{repo}",
                "ahead_by": 0,
                "has_updates": False,
                "has_important_updates": False,
                "new_releases": [],
                "commits": [],
                "p0_count": 0,
                "p1_count": 0,
                "low_count": 0,
                "changed_files": [],
                "file_triage": {"priority": "Low", "reasons": [], "targets": []},
                "suggested_targets": [],
            })

    changed_sources = [r["repo"] for r in results if r.get("has_updates")]
    important_sources = [r["repo"] for r in results if r.get("has_important_updates")]
    failed_sources = [r["repo"] for r in results if not r.get("ok")]

    fp_parts = sorted(
        f"{r['repo']}:{r.get('latest_tag') or '-'}:{r.get('latest_short_sha') or '-'}"
        for r in results
        if r.get("has_updates")
    )
    state_fingerprint = hashlib.sha1("|".join(fp_parts).encode("utf-8")).hexdigest()[:12] if fp_parts else "clean"

    suggested_targets = []
    for r in results:
        for tgt in r.get("suggested_targets") or []:
            if tgt not in suggested_targets:
                suggested_targets.append(tgt)

    return {
        "schema_version": 2,
        "checked_at": checked_at,
        "source_count": len(results),
        "changed_sources": changed_sources,
        "important_sources": important_sources,
        "failed_sources": failed_sources,
        "has_updates": bool(changed_sources),
        "has_important_updates": bool(important_sources),
        "total_new_releases": sum(len(r.get("new_releases") or []) for r in results),
        "total_p0": sum(int(r.get("p0_count") or 0) for r in results),
        "total_p1": sum(int(r.get("p1_count") or 0) for r in results),
        "total_low": sum(int(r.get("low_count") or 0) for r in results),
        "state_fingerprint": state_fingerprint,
        "suggested_targets": suggested_targets,
        "sources": results,
    }


def render_markdown(summary):
    """Render Markdown report for a single reference repository summary."""
    repo = summary["repo"]
    lines = [
        f"# 参照仓库变更追踪（`{repo}`）",
        "",
        f"- **检查时间（UTC）**：`{summary['checked_at']}`",
        f"- **参照仓库**：https://github.com/{repo}",
        f"- **上次记录**：`{summary['baseline_tag'] or '-'}`（`{(summary['baseline_sha'] or '-')[:8]}`）",
        f"- **最新状态**：`{summary['latest_tag'] or '-'}`（`{summary['latest_short_sha'] or '-'}`）",
        f"- **新增提交**：`{summary['ahead_by']}` 条（P0 高优 `{summary['p0_count']}` · P1 建议看 `{summary['p1_count']}` · Low 可忽略 `{summary['low_count']}`）",
        f"- **完整对比**：{summary['compare_url']}",
        "",
    ]

    if not summary["has_updates"]:
        lines.append(f"参照仓库 `{repo}` 相对上次记录无新发布或新提交，无需操作。")
        return "\n".join(lines) + "\n"

    if summary["suggested_targets"]:
        lines.append("## 建议优先排查的 `wb-proxy` 文件")
        for tgt in summary["suggested_targets"]:
            lines.append(f"- `{tgt}`")
        lines.append("")

    if summary["new_releases"]:
        lines.append("## 新增 Release")
        for rel in summary["new_releases"]:
            tri = rel["triage"]
            lines.append(f"### [{rel['tag']}]({rel['url']}) — `{tri['priority']}`（发布时间：`{rel['published_at']}`）")
            if tri["reasons"]:
                lines.append(f"- 命中标签：`{', '.join(tri['reasons'])}`")
            if tri["targets"]:
                lines.append(f"- 对应 `wb-proxy` 位置：`{', '.join(tri['targets'])}`")
            body = _escape_issue_refs((rel.get("body") or "").strip())
            if body:
                snippet = body if len(body) <= 1800 else body[:1800].rstrip() + "\n...（已截断，请点击上方 Release 链接查看完整说明）"
                lines.extend(["", "<details><summary>Release Notes 摘要</summary>", "", snippet, "", "</details>"])
            lines.append("")

    important_commits = [c for c in summary["commits"] if c["triage"]["priority"] in ("P0", "P1")]
    if important_commits:
        lines.append("## 高优 / 协议相关提交（P0 & P1）")
        lines.append("| 优先级 | Commit | 说明 | 命中词 | 对应 `wb-proxy` |")
        lines.append("| --- | --- | --- | --- | --- |")
        for c in important_commits:
            subj = _escape_issue_refs(c["subject"]).replace("|", "\\|")
            reasons = ", ".join(c["triage"]["reasons"])
            targets = ", ".join(c["triage"]["targets"])
            lines.append(f"| **{c['triage']['priority']}** | [`{c['sha']}`]({c['url']}) | {subj} | `{reasons}` | `{targets}` |")
        lines.append("")

    low_commits = [c for c in summary["commits"] if c["triage"]["priority"] == "Low"]
    if low_commits:
        lines.append(f"<details><summary>其余 {len(low_commits)} 条 Low 优先级提交（多为 UI/部署/杂项，默认可跳过）</summary>")
        lines.append("")
        for c in low_commits[:25]:
            lines.append(f"- [`{c['sha']}`]({c['url']}) {_escape_issue_refs(c['subject'])}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if summary["changed_files"]:
        key_files = [
            f for f in summary["changed_files"]
            if f.startswith(P0_PATH_PREFIXES + P1_PATH_PREFIXES) or os.path.basename(f) in (P0_PATH_BASENAMES + P1_PATH_BASENAMES)
        ]
        if key_files:
            lines.append("## 涉及关键路径的变更文件")
            for f in key_files[:30]:
                lines.append(f"- `{f}`")
            lines.append("")

    lines.extend([
        "---",
        "审查/移植完成后，可在本地执行以下命令推进基线，避免重复提醒：",
        "```bash",
        "python scripts/check-upstream.py --update-baseline",
        "```",
        "",
    ])
    return "\n".join(lines)


def render_multi_markdown(agg):
    """Render an aggregated Markdown report across all configured reference sources."""
    lines = [
        "# 多源参照仓库变更汇总",
        "",
        f"- **检查时间（UTC）**：`{agg['checked_at']}`",
        f"- **监控源总数**：`{agg['source_count']}`（有更新 `{len(agg['changed_sources'])}` · 需关注 `{len(agg['important_sources'])}` · 异常 `{len(agg['failed_sources'])}`）",
        f"- **新增概览**：Release `{agg['total_new_releases']}` · P0 高优 `{agg['total_p0']}` · P1 建议看 `{agg['total_p1']}` · Low `{agg['total_low']}`",
        "",
        "## 各参照源状态总览",
        "| 级别 | 参照仓库 | 关注领域 | 基线 -> 最新 | 变动统计 | 状态 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]

    for s in agg["sources"]:
        repo = s["repo"]
        tier_lbl = "主源" if s.get("tier") == "primary" else "辅源"
        role = (s.get("role") or "-").replace("|", "\\|")
        base_lbl = f"`{s.get('baseline_tag') or '-'}` (`{(s.get('baseline_sha') or '-')[:7]}`)"
        latest_lbl = f"`{s.get('latest_tag') or '-'}` (`{s.get('latest_short_sha') or '-'}`)"
        if not s.get("ok"):
            stat_txt = "-"
            state_txt = "拉取失败"
        elif not s.get("has_updates"):
            stat_txt = "无变化"
            state_txt = "已同步"
        else:
            stat_txt = f"Rel {len(s.get('new_releases') or [])} / +{s.get('ahead_by', 0)} (P0:{s.get('p0_count', 0)} P1:{s.get('p1_count', 0)})"
            state_txt = "**高优关注**" if s.get("has_important_updates") else "低优变动"
        lines.append(f"| {tier_lbl} | [`{repo}`](https://github.com/{repo}) | {role} | {base_lbl} -> {latest_lbl} | {stat_txt} | {state_txt} |")

    lines.append("")

    if not agg["has_updates"] and not agg["failed_sources"]:
        lines.append("全部参照仓库相对当前基线均无新发布或新提交，无需操作。")
        return "\n".join(lines) + "\n"

    if agg["suggested_targets"]:
        lines.append("## 建议优先排查的 `wb-proxy` 文件")
        for tgt in agg["suggested_targets"]:
            lines.append(f"- `{tgt}`")
        lines.append("")

    for s in agg["sources"]:
        if not s.get("ok"):
            lines.extend([
                f"## [异常] `{s['repo']}`",
                f"- 拉取失败：`{s.get('error')}`",
                "",
            ])
            continue
        if not s.get("has_updates"):
            continue
        lines.extend([
            f"## [`{s['repo']}`](https://github.com/{s['repo']})（{s.get('role') or s.get('tier')}）",
            f"- 对比链接：{s['compare_url']}（新增 `{s['ahead_by']}` 提交，P0 `{s['p0_count']}` · P1 `{s['p1_count']}` · Low `{s['low_count']}`）",
            "",
        ])
        for rel in s.get("new_releases") or []:
            tri = rel["triage"]
            lines.append(f"### Release [{rel['tag']}]({rel['url']}) — `{tri['priority']}`（{rel['published_at'][:10]}）")
            if tri["reasons"]:
                lines.append(f"- 命中标签：`{', '.join(tri['reasons'])}`")
            if tri["targets"]:
                lines.append(f"- 对应 `wb-proxy`：`{', '.join(tri['targets'])}`")
            body = _escape_issue_refs((rel.get("body") or "").strip())
            if body:
                snippet = body if len(body) <= 1200 else body[:1200].rstrip() + "\n...（已截断）"
                lines.extend(["", "<details><summary>Release Notes 摘要</summary>", "", snippet, "", "</details>"])
            lines.append("")

        imp = [c for c in s.get("commits") or [] if c["triage"]["priority"] in ("P0", "P1")]
        if imp:
            lines.append("| 优先级 | Commit | 说明 | 命中词 | 对应 `wb-proxy` |")
            lines.append("| --- | --- | --- | --- | --- |")
            for c in imp[:20]:
                subj = _escape_issue_refs(c["subject"]).replace("|", "\\|")
                reasons = ", ".join(c["triage"]["reasons"])
                targets = ", ".join(c["triage"]["targets"])
                lines.append(f"| **{c['triage']['priority']}** | [`{c['sha']}`]({c['url']}) | {subj} | `{reasons}` | `{targets}` |")
            lines.append("")

    lines.extend([
        "---",
        "审查/移植完成后，可在本地执行以下命令推进全部基线，避免重复提醒：",
        "```bash",
        "python scripts/check-upstream.py --update-baseline",
        "```",
        "",
    ])
    return "\n".join(lines)


def load_baseline(path):
    if not os.path.isfile(path):
        return {"repo": "ithtelab/workbuddy-manager", "last_tag": "", "last_commit_sha": ""}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_baseline(path, baseline, summary):
    """Save single-repo baseline (legacy helper kept for backward compatibility)."""
    updated = dict(baseline)
    if summary.get("latest_tag"):
        updated["last_tag"] = summary["latest_tag"]
    if summary.get("latest_sha"):
        updated["last_commit_sha"] = summary["latest_sha"]
    updated["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(updated, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return updated


def save_multi_baseline(path, baseline, agg):
    """Advance tag/SHA in a multi-source baseline JSON for every successfully checked source."""
    if not isinstance(baseline.get("sources"), list):
        first = (agg.get("sources") or [None])[0]
        if first and first.get("ok"):
            return save_baseline(path, baseline, first)
        return baseline
    by_repo = {r["repo"]: r for r in (agg.get("sources") or []) if r.get("ok")}
    updated = dict(baseline)
    new_sources = []
    for src in baseline["sources"]:
        item = dict(src)
        res = by_repo.get(item.get("repo"))
        if res and res.get("has_updates"):
            if res.get("latest_tag"):
                item["last_tag"] = res["latest_tag"]
            if res.get("latest_sha"):
                item["last_commit_sha"] = res["latest_sha"]
        new_sources.append(item)
    updated["sources"] = new_sources
    updated["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(updated, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return updated


def main(argv=None):
    parser = argparse.ArgumentParser(description="Track reference repositories for wb-proxy.")
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, help="Path to upstream-baseline.json")
    parser.add_argument("--source", default="", help="Optional substring filter for a single source repo")
    parser.add_argument("--output", default="", help="Write Markdown report to file (default: stdout)")
    parser.add_argument("--json-out", default="", help="Write JSON summary to file")
    parser.add_argument("--update-baseline", action="store_true", help="Advance baseline JSON to latest observed tag/SHA")
    parser.add_argument("--fail-on-important", action="store_true", help="Exit with code 2 when important updates exist")
    args = parser.parse_args(argv)

    baseline = load_baseline(args.baseline)
    token = resolve_token()

    if isinstance(baseline.get("sources"), list):
        agg = collect_multi_source_diff(baseline, token=token, source_filter=args.source)
        report = render_multi_markdown(agg)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                fh.write(report)
        else:
            sys.stdout.write(report)
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump(agg, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
        if args.update_baseline and agg.get("has_updates"):
            save_multi_baseline(args.baseline, baseline, agg)
            sys.stderr.write(f"Updated {args.baseline} ({len(agg['changed_sources'])} source(s) advanced)\n")
        if args.fail_on_important and agg.get("has_important_updates"):
            return 2
        return 0

    summary = collect_upstream_diff(baseline, token=token)
    report = render_markdown(summary)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(report)
    else:
        sys.stdout.write(report)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    if args.update_baseline and summary.get("has_updates"):
        save_baseline(args.baseline, baseline, summary)
        sys.stderr.write(
            f"Updated {args.baseline} -> tag={summary['latest_tag']} sha={summary['latest_short_sha']}\n"
        )
    if args.fail_on_important and summary.get("has_important_updates"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
