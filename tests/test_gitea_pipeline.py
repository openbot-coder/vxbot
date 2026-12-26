from __future__ import annotations

import json
import tempfile
import urllib.error

import pytest

from scripts import gitea_pipeline as gp


class FakeClient:
    """内存 Gitea：记录写调用，状态与幂等语义对齐 REST API。"""

    def __init__(self, issues: dict[int, dict] | None = None) -> None:
        self.issues = issues or {}
        self.calls: list[tuple] = []

    def get_issue(self, number: int) -> dict:
        return self.issues.get(number, {})

    def set_issue_labels(self, number: int, labels: list[str]) -> None:
        self.calls.append(("labels", number, list(labels)))
        self.issues[number]["labels"] = [{"name": name} for name in labels]

    def close_issue(self, number: int) -> None:
        self.calls.append(("close", number))
        self.issues[number]["state"] = "closed"

    def comment(self, number: int, body: str) -> None:
        self.calls.append(("comment", number, body))

    def create_label(self, name: str, color: str, description: str) -> None:
        self.calls.append(("label", name, color, description))


def issue(number: int, labels: list[str], state: str = "open") -> dict:
    return {"number": number, "state": state, "labels": [{"name": name} for name in labels]}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("feat: add x\nCloses #12, fixes #7 and RESOLVES #12", [12, 7]),
        ("no link here", []),
        ("close #3 fix #4 resolve #5", [3, 4, 5]),
        ("closes#9", []),
    ],
)
def test_parse_linked_issues(text: str, expected: list[int]) -> None:
    assert gp.parse_linked_issues(text) == expected


def test_stage_helpers() -> None:
    assert gp.current_stage(["type:bug", "stage:approved", "priority:p0"]) == "approved"
    assert gp.current_stage(["type:bug"]) is None
    assert gp.set_stage(["type:bug", "stage:triage", "priority:p0"], "approved") == [
        "type:bug",
        "priority:p0",
        "stage:approved",
    ]


def test_opened_issue_gets_triage_and_is_idempotent() -> None:
    client = FakeClient({1: issue(1, ["type:feature"]), 2: issue(2, ["stage:approved"])})
    gp.handle_event(client, {"action": "opened", "issue": {"number": 1}}, gp.DEFAULT_APPROVERS)
    gp.handle_event(client, {"action": "opened", "issue": {"number": 2}}, gp.DEFAULT_APPROVERS)
    assert client.calls == [("labels", 1, ["type:feature", "stage:triage"])]


def test_approve_requires_whitelist_and_freezes_once() -> None:
    client = FakeClient({1: issue(1, ["stage:triage"]), 2: issue(2, ["stage:triage"])})

    def payload(n, who, body):
        return {
            "action": "created",
            "issue": {"number": n},
            "comment": {"user": {"login": who}, "body": body},
        }

    gp.handle_event(client, payload(1, "outsider", "/approve"), gp.DEFAULT_APPROVERS)
    assert client.calls == []
    gp.handle_event(client, payload(2, "worker-chen", "looks good\n/approve"), gp.DEFAULT_APPROVERS)
    assert client.calls == []
    gp.handle_event(client, payload(1, "worker-chen", "/approve"), gp.DEFAULT_APPROVERS)
    assert len(client.calls) == 2
    assert client.calls[0] == ("labels", 1, ["stage:approved"])
    assert "stage:approved" in client.calls[1][2]
    gp.handle_event(client, payload(1, "vex1023", "/approve"), gp.DEFAULT_APPROVERS)
    assert len(client.calls) == 2  # 幂等，无重复回评


def test_pr_opened_moves_only_approved_linked_issues() -> None:
    client = FakeClient(
        {1: issue(1, ["stage:approved"]), 2: issue(2, ["stage:triage"]), 3: issue(3, ["stage:approved"], "closed")}
    )
    pr = {"number": 58, "title": "feat: pipeline", "body": "Closes #1, fixes #2, closes #3"}
    gp.handle_event(client, {"action": "opened", "pull_request": pr}, gp.DEFAULT_APPROVERS)
    assert client.calls == [("labels", 1, ["stage:in-progress"])]


def test_pr_merged_closes_linked_issues_and_comments() -> None:
    client = FakeClient({7: issue(7, ["type:feature", "stage:in-progress"]), 8: issue(8, ["stage:done"], "closed")})
    pr = {
        "number": 60,
        "title": "feat: x",
        "body": "Closes #7 Fixes #8",
        "merged": True,
        "base": {"ref": "develop"},
        "merge_commit_sha": "abcdef1234567890",
    }
    gp.handle_event(client, {"action": "closed", "pull_request": pr}, gp.DEFAULT_APPROVERS)
    assert client.calls[0] == ("labels", 7, ["type:feature", "stage:done"])
    assert client.calls[1] == ("close", 7)
    assert "PR #60" in client.calls[2][2] and "develop" in client.calls[2][2] and "abcdef12" in client.calls[2][2]
    assert client.issues[7]["state"] == "closed"


def test_pr_closed_without_merge_does_nothing() -> None:
    client = FakeClient({7: issue(7, ["stage:in-progress"])})
    pr = {"number": 60, "title": "x", "body": "Closes #7", "merged": False}
    gp.handle_event(client, {"action": "closed", "pull_request": pr}, gp.DEFAULT_APPROVERS)
    assert client.calls == []


def test_bootstrap_labels_and_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    gp.bootstrap_labels(client)
    names = [call[1] for call in client.calls]
    assert "stage:approved" in names and "priority:p0" in names

    real = gp.GiteaClient("http://example.invalid/api/v1", "vxquant/vxbot", "tok", dry_run=True)
    real.create_label("stage:triage", "d4a72c", "desc")
    assert real.plan == [
        'POST /repos/vxquant/vxbot/labels {"name": "stage:triage", "color": "d4a72c", "description": "desc"}'
    ]

    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as fh:
        json.dump({"action": "opened", "issue": {"number": 1}}, fh)
        fh.flush()
        event = fh.name
        monkeypatch.setenv("GITHUB_EVENT_PATH", event)
        assert gp.main(["--event", event, "--dry-run", "--token", "tok"]) == 0
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("PIPELINE_TOKEN", raising=False)


def test_request_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_req, **_kw):
        raise urllib.error.HTTPError("http://x", 409, "conflict", {}, None)

    monkeypatch.setattr(gp.urllib.request, "urlopen", boom)
    client = gp.GiteaClient("http://x/api/v1", "vxquant/vxbot", "tok")
    assert client.create_label("stage:triage", "d4a72c", "d") is None
    monkeypatch.setattr(
        gp.urllib.request,
        "urlopen",
        lambda _req, **_kw: (_ for _ in ()).throw(urllib.error.HTTPError("http://x", 500, "err", {}, None)),
    )
    with pytest.raises(RuntimeError, match="HTTP 500"):
        client.create_label("stage:triage", "d4a72c", "d")
