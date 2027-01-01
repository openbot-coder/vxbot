#!/usr/bin/env python3
"""Gitea 项目流水线最小闭环：issue -> 契约冻结 -> 开发 -> 交付。

由 .gitea/workflows/project-pipeline.yml 在 issues / issue_comment / pull_request
事件触发；也可本地 `python3 scripts/gitea_pipeline.py --event <payload.json> --dry-run`。
仅用标准库；所有写操作幂等；不触碰 tag、UAT/prod 部署或主机配置。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

STAGES = ("triage", "approved", "in-progress", "done")
STAGE_LABELS = {stage: f"stage:{stage}" for stage in STAGES}
CLOSE_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", re.IGNORECASE)
APPROVE_RE = re.compile(r"^\s*/approve\b", re.IGNORECASE)
DEFAULT_APPROVERS = frozenset({"worker-chen", "vex1023"})
DEFAULT_API_URL = "https://git.vxquant.com/api/v1"
DEFAULT_REPO = "vxquant/vxbot"
LABELS_FILE = Path(__file__).with_name("gitea_pipeline_labels.json")


def parse_linked_issues(*texts: str) -> list[int]:
    """从 PR 标题/正文提取 Closes #N / Fixes #N / Resolves #N 关联的 issue 号（保序去重）。"""
    found: dict[int, None] = {}
    for text in texts:
        for match in CLOSE_RE.finditer(text or ""):
            found[int(match.group(1))] = None
    return list(found)


def set_stage(labels: list[str], stage: str) -> list[str]:
    """替换 stage:* 标签为指定阶段，保留其余标签（幂等）。"""
    kept = [name for name in labels if not name.startswith("stage:")]
    return [*kept, STAGE_LABELS[stage]]


def current_stage(labels: list[str]) -> str | None:
    for stage in STAGES:
        if STAGE_LABELS[stage] in labels:
            return stage
    return None


class GiteaClient:
    def __init__(self, api_url: str, repo: str, token: str, dry_run: bool = False) -> None:
        self.api_url = api_url.rstrip("/")
        self.repo = repo
        self.token = token
        self.dry_run = dry_run
        self.plan: list[str] = []

    def request(self, method: str, path: str, payload: dict | None = None) -> dict | list | None:
        url = self.api_url + path
        self.plan.append(f"{method} {path}" + (f" {json.dumps(payload, ensure_ascii=False)}" if payload else ""))
        if self.dry_run:
            return None
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": "token " + self.token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            # 409 = 标签已存在（bootstrap 幂等），404/410 = issue 已删除，均可忽略
            if exc.code in (404, 409, 410):
                return None
            raise RuntimeError(f"Gitea {method} {path} failed: HTTP {exc.code}") from exc

    def repo_path(self, suffix: str) -> str:
        owner, name = urllib.parse.quote(self.repo.split("/", 1)[0]), urllib.parse.quote(self.repo.split("/", 1)[1])
        return f"/repos/{owner}/{name}{suffix}"

    def get_issue(self, number: int) -> dict:
        result = self.request("GET", self.repo_path(f"/issues/{number}"))
        return result if isinstance(result, dict) else {}

    def set_issue_labels(self, number: int, labels: list[str]) -> None:
        self.request("PUT", self.repo_path(f"/issues/{number}/labels"), {"labels": labels})

    def close_issue(self, number: int) -> None:
        self.request("PATCH", self.repo_path(f"/issues/{number}"), {"state": "closed"})

    def comment(self, number: int, body: str) -> None:
        self.request("POST", self.repo_path(f"/issues/{number}/comments"), {"body": body})

    def create_label(self, name: str, color: str, description: str) -> None:
        self.request("POST", self.repo_path("/labels"), {"name": name, "color": color, "description": description})


def bootstrap_labels(client: GiteaClient) -> None:
    labels = json.loads(LABELS_FILE.read_text(encoding="utf-8"))
    for item in labels:
        client.create_label(item["name"], item["color"], item["description"])
    print(f"labels ensured: {len(labels)}")


def stage_issue(client: GiteaClient, number: int, stage: str) -> bool:
    """把 issue 的 stage 推进到目标阶段；已处于该阶段则不做任何写操作。"""
    issue = client.get_issue(number)
    if not issue or issue.get("state") != "open":
        return False
    labels = [label["name"] for label in issue.get("labels", []) if isinstance(label, dict) and "name" in label]
    if current_stage(labels) == stage:
        return False
    client.set_issue_labels(number, set_stage(labels, stage))
    return True


def handle_event(client: GiteaClient, payload: dict, approvers: frozenset[str]) -> None:
    action = payload.get("action")
    comment = payload.get("comment")
    issue = payload.get("issue")
    pr = payload.get("pull_request")

    # 1) 新 issue 仅在尚无 stage:* 时补 triage（不覆盖模板/人工预设阶段）
    if issue and action == "opened" and not comment:
        number = int(issue["number"])
        data = client.get_issue(number)
        labels = [label["name"] for label in data.get("labels", []) if isinstance(label, dict) and "name" in label]
        if data.get("state") == "open" and current_stage(labels) is None:
            client.set_issue_labels(number, set_stage(labels, "triage"))

    # 2) 白名单评论 /approve 冻结需求契约
    elif issue and comment and action == "created":
        author = (comment.get("user") or {}).get("login")
        body = comment.get("body") or ""
        if author in approvers and APPROVE_RE.match(body) and stage_issue(client, int(issue["number"]), "approved"):
            client.comment(
                int(issue["number"]),
                "✅ 需求已冻结（stage:approved），可按 develop 叠层 PR 开发；PR 请关联 `Closes #N`。",
            )

    # 3) PR 打开 -> 关联且已冻结的 issue 转 in-progress
    elif pr and action in ("opened", "reopened", "ready_for_review"):
        linked = parse_linked_issues(pr.get("title", ""), pr.get("body", ""))
        for number in linked:
            issue_data = client.get_issue(number)
            labels = [
                label["name"] for label in issue_data.get("labels", []) if isinstance(label, dict) and "name" in label
            ]
            if issue_data.get("state") == "open" and current_stage(labels) == "approved":
                stage_issue(client, number, "in-progress")

    # 4) PR 合并 -> 关联 issue 关单并标 done
    elif pr and action == "closed" and pr.get("merged"):
        linked = parse_linked_issues(pr.get("title", ""), pr.get("body", ""))
        base = (pr.get("base") or {}).get("ref", "develop")
        sha = (pr.get("merge_commit_sha") or pr.get("head", {}).get("sha") or "")[:8]
        for number in linked:
            issue_data = client.get_issue(number)
            labels = [
                label["name"] for label in issue_data.get("labels", []) if isinstance(label, dict) and "name" in label
            ]
            if not issue_data or issue_data.get("state") != "open":
                continue
            client.set_issue_labels(number, set_stage(labels, "done"))
            client.close_issue(number)
            client.comment(number, f"✅ 已随 PR #{pr['number']} 合并至 `{base}`（{sha}）交付；stage:done。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, help="Gitea webhook 事件 JSON 文件（默认读 GITHUB_EVENT_PATH）")
    parser.add_argument("--bootstrap", action="store_true", help="确保标准标签存在（幂等）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划执行的 API 调用，不做写入")
    parser.add_argument("--api-url", default=os.environ.get("GITEA_API_URL", DEFAULT_API_URL))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO))
    parser.add_argument("--token", default=os.environ.get("PIPELINE_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    args = parser.parse_args(argv)

    client = GiteaClient(args.api_url, args.repo, args.token, args.dry_run)
    if args.bootstrap:
        bootstrap_labels(client)
    elif args.event or os.environ.get("GITHUB_EVENT_PATH"):
        path = args.event or Path(os.environ["GITHUB_EVENT_PATH"])
        approvers = frozenset(
            x.strip()
            for x in os.environ.get("PIPELINE_APPROVERS", ",".join(sorted(DEFAULT_APPROVERS))).split(",")
            if x.strip()
        )
        handle_event(client, json.loads(path.read_text(encoding="utf-8")), approvers)
    else:
        parser.error("需要 --event / GITHUB_EVENT_PATH 或 --bootstrap")

    if args.dry_run:
        for line in client.plan:
            print(line)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"gitea-pipeline: {exc}", file=sys.stderr)
        sys.exit(1)
