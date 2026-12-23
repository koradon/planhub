"""What sync and push send to GitHub, and what their summaries say about it.

Intent: a dry run announces exactly the writes the full sync makes, and items that
match GitHub are not sent (see "Push rules" in docs/specs/20260719-github-sync.md).
"""

from __future__ import annotations

import copy
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from planhub.cli.app import app
from planhub.documents import load_issue_document, load_milestone_document
from planhub.github import GitHubAPIError
from planhub.layout import PlanLayout, ensure_layout


class GitHubStandIn:
    """Keeps issues and milestones as GitHub would and records each write request."""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.milestones: dict[int, dict] = {}
        self.writes: list[tuple[str, str]] = []
        self.rejected_titles: set[str] = set()

    def add_milestone(self, number: int, title: str, description: str = "") -> dict:
        self.milestones[number] = {
            "number": number,
            "title": title,
            "description": description,
            "due_on": None,
            "state": "open",
        }
        return self.milestones[number]

    def add_issue(self, number: int, title: str, body: str | None, **fields) -> dict:
        self.issues[number] = {
            "number": number,
            "title": title,
            "body": body,
            "state": "open",
            "state_reason": None,
            "labels": [],
            "assignees": [],
            "milestone": None,
            "type": None,
            "created_at": "2026-07-19T10:00:00Z",
            **fields,
        }
        return self.issues[number]

    def list_issues(self, owner, repo, state="open"):
        return copy.deepcopy(list(self.issues.values()))

    def list_milestones(self, owner, repo, state="open"):
        return copy.deepcopy(list(self.milestones.values()))

    def create_milestone(self, owner, repo, title, description=None, due_on=None, state=None):
        self.writes.append(("create milestone", title))
        number = max(self.milestones, default=0) + 1
        return copy.deepcopy(self.add_milestone(number, title, description or ""))

    def update_milestone(self, owner, repo, number, **fields):
        self.writes.append(("update milestone", fields["title"]))
        sent = {key: value for key, value in fields.items() if value is not None}
        self.milestones[number].update(sent)
        return copy.deepcopy(self.milestones[number])

    def create_issue(self, owner, repo, title, **fields):
        self.writes.append(("create issue", title))
        number = max(self.issues, default=0) + 1
        issue = self.add_issue(number, title, None)
        self._store(issue, fields)
        issue["milestone"] = self.milestones.get(fields["milestone"])
        return copy.deepcopy(issue)

    def update_issue(self, owner, repo, number, **fields):
        self.writes.append(("update issue", fields["title"]))
        if fields["title"] in self.rejected_titles:
            raise GitHubAPIError(status_code=422, message="Validation Failed")
        self._store(self.issues[number], fields)
        return copy.deepcopy(self.issues[number])

    @staticmethod
    def _store(issue: dict, fields: dict) -> None:
        for key in ("title", "body"):
            if fields.get(key) is not None:
                issue[key] = fields[key]
        issue["labels"] = [{"name": name} for name in fields["labels"]]
        issue["assignees"] = [{"login": login} for login in fields["assignees"]]
        if fields["issue_type"] is not None:
            issue["type"] = {"name": fields["issue_type"]}


@pytest.fixture
def github():
    stand_in = GitHubStandIn()
    with (
        patch("planhub.cli.commands.sync.get_auth_token", return_value="token"),
        patch(
            "planhub.cli.commands.sync.get_github_repo_from_git", return_value=("acme", "roadmap")
        ),
        patch("planhub.cli.commands.sync.GitHubClient", return_value=stand_in),
    ):
        yield stand_in


@pytest.fixture
def layout(tmp_path, monkeypatch) -> PlanLayout:
    monkeypatch.chdir(tmp_path)
    return ensure_layout(tmp_path)


def _run(*args: str, exit_code: int = 0) -> str:
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == exit_code, result.output
    return result.output


def _files(layout: PlanLayout) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in layout.root.rglob("*") if path.is_file()}


def _replace(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _write_issue(layout: PlanLayout, name: str, front_matter: str, body: str = "Body") -> Path:
    path = layout.issues_dir / name
    path.write_text(f"---\n{front_matter}\n---\n\n{body}\n", encoding="utf-8")
    return path


def _write_milestone(layout: PlanLayout, slug: str, front_matter: str, body: str = "") -> Path:
    path = layout.milestones_dir / slug / "milestone.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\n{front_matter}\n---\n\n{body}\n", encoding="utf-8")
    return path


def _prepare_every_kind_of_write(github: GitHubStandIn, layout: PlanLayout) -> None:
    """One create and one update of each kind, beside items that need no write."""
    routing = github.add_milestone(1, "Routing")
    github.add_milestone(2, "Bootstrap")
    github.add_issue(31, "Only on GitHub", "First line\r\nSecond line\r\n", milestone=routing)
    github.add_issue(32, "Edited locally", "Old body")
    github.add_issue(33, "Filed on both sides", "Same body")

    _write_milestone(layout, "routing", "title: Routing\nnumber: 1", "Notes added locally.")
    _write_milestone(layout, "bootstrap", "title: Bootstrap")
    _write_milestone(layout, "stage-3", "title: Stage 3")
    _write_issue(layout, "edited.md", "title: Edited locally\nnumber: 32", "New body")
    _write_issue(layout, "both.md", "title: Filed on both sides", "Same body")
    _write_issue(layout, "new.md", "title: New issue")


def test_sync_dry_run_announces_the_writes_of_the_full_sync(github, layout) -> None:
    _prepare_every_kind_of_write(github, layout)
    files_before = _files(layout)

    dry_output = _run("sync", "--dry-run", "--verbose")
    writes_of_dry_run = list(github.writes)
    files_after_dry_run = _files(layout)
    real_output = _run("sync")

    assert writes_of_dry_run == []
    assert files_after_dry_run == files_before
    assert sorted(github.writes) == [
        ("create issue", "New issue"),
        ("create milestone", "Stage 3"),
        ("update issue", "Edited locally"),
        ("update milestone", "Routing"),
    ]
    assert "Issues: would create 1, would update 1," in dry_output
    assert "Milestones: would create 1, would update 1." in dry_output
    assert "Issues: create 1, update 1," in real_output
    assert "Milestones: create 1, update 1." in real_output
    assert f"~ issue update: {layout.issues_dir / 'edited.md'}" in dry_output


def test_sync_dry_run_reports_errors_with_the_real_path(github, layout) -> None:
    path = _write_issue(layout, "broken.md", "labels: [bug]")

    output = _run("sync", "--dry-run", exit_code=1)

    assert f"Error: {path}: Missing or invalid 'title'." in output


def test_sync_sends_nothing_after_a_fresh_import(github, layout) -> None:
    (layout.root / "config.yaml").write_text(
        "sync:\n  github:\n    default_labels: [triage]\n    default_assignees: [alice]\n",
        encoding="utf-8",
    )
    routing = github.add_milestone(1, "Routing", "Node routing\r\nand failover\n")
    github.add_issue(31, "Web form body", "First line\r\nSecond line\r\n", milestone=routing)
    github.add_issue(32, " Padded title ", "\n    indented\u2028line\n\n", labels=[{"name": "Bug"}])
    github.add_issue(33, "No body", None, assignees=[{"login": "koradon"}])

    dry_output = _run("sync", "--dry-run")
    real_output = _run("sync")

    assert github.writes == []
    assert "would create 3 issues" in dry_output
    assert "would create 1 milestones" in dry_output
    assert "Import: create 3 issues" in real_output
    assert "create 1 milestones" in real_output
    assert "Issues: create 0, update 0," in real_output
    assert "Milestones: create 0, update 0." in real_output


@pytest.mark.parametrize("command", ["sync", "push"])
def test_nothing_is_sent_again_without_edits(command, github, layout) -> None:
    _prepare_every_kind_of_write(github, layout)
    _run("sync")
    github.writes.clear()

    output = _run(command)

    assert github.writes == []
    assert "Issues: create 0, update 0," in output
    assert "Milestones: create 0, update 0." in output


@pytest.mark.parametrize("command", ["sync", "push"])
def test_issue_closed_on_github_is_archived_without_a_write(command, github, layout) -> None:
    issue = github.add_issue(31, "Done elsewhere", "Body")
    path = _write_issue(layout, "done.md", "title: Done elsewhere\nnumber: 31\nstate: open")
    issue.update(state="closed", state_reason="completed")

    output = _run(command)

    assert github.writes == []
    assert not path.exists()
    archived = load_issue_document(layout.root / "archive" / "issues" / "done.md")
    assert archived.state.value == "closed"
    assert archived.state_reason.value == "completed"
    assert "archive 1" in output


def test_push_follows_a_milestone_change_made_on_github_without_a_write(github, layout) -> None:
    routing = github.add_milestone(1, "Routing")
    github.add_issue(31, "Moved in", "Body", milestone=routing)
    github.add_issue(32, "Moved out", "Body")
    _write_milestone(layout, "routing", "title: Routing\nnumber: 1")
    issues_dir = layout.milestones_dir / "routing" / "issues"
    issues_dir.mkdir()
    _write_issue(layout, "in.md", "title: Moved in\nnumber: 31")
    _write_issue(layout, "out.md", "title: Moved out\nnumber: 32\nmilestone: 1").rename(
        issues_dir / "out.md"
    )

    _run("push")

    assert github.writes == []
    assert load_issue_document(issues_dir / "in.md").milestone_number == 1
    assert load_issue_document(layout.issues_dir / "out.md").milestone_number is None


def test_push_keeps_a_milestone_edit_when_its_issues_are_unchanged(github, layout) -> None:
    routing = github.add_milestone(1, "Routing", "Old scope")
    github.add_issue(31, "In routing", "Body", milestone=routing)
    _run("pull")
    milestone_path = layout.milestones_dir / "routing" / "milestone.md"
    _replace(milestone_path, "Old scope", "New scope")

    output = _run("push")

    assert github.writes == [("update milestone", "Routing")]
    assert github.milestones[1]["description"] == "New scope"
    assert load_milestone_document(milestone_path).description == "New scope"
    assert "Milestones: create 0, update 1." in output


def test_sync_counts_a_body_edit_as_an_update(github, layout) -> None:
    """Source: GitHub issue #34, an edited body was sent but reported as `update 0`."""
    github.add_issue(31, "Ship it", "Old body")
    _run("sync")
    _replace(layout.issues_dir / "20260719-ship-it.md", "Old body", "New body")

    output = _run("sync")

    assert github.writes == [("update issue", "Ship it")]
    assert github.issues[31]["body"] == "New body"
    assert "Issues: create 0, update 1," in output


def test_rejected_update_fails_the_sync(github, layout) -> None:
    github.add_issue(31, "Ship it", "Old body")
    github.rejected_titles.add("Ship it")
    _write_issue(layout, "issue.md", "title: Ship it\nnumber: 31", "New body")

    output = _run("sync", exit_code=1)

    assert "GitHub API error 422: Validation Failed" in output
    assert "Sync completed" not in output


@pytest.mark.parametrize("arguments", [["push"], ["push", "--dry-run"]])
def test_push_fails_when_github_cannot_be_read(arguments, github, layout) -> None:
    _write_issue(layout, "issue.md", "title: Ship it\nnumber: 31")
    error = GitHubAPIError(status_code=502, message="Bad gateway")

    with patch.object(github, "list_issues", side_effect=error):
        output = _run(*arguments, exit_code=1)

    assert github.writes == []
    assert "Failed to read GitHub issues/milestones: GitHub API error 502" in output


@pytest.mark.parametrize(
    ("front_matter", "updates"),
    [
        ("title: Ship it\nlabels: [Bug, p1]\nassignees: [Alice]\ntype: task", 0),
        ("title: Ship it\nlabels: [p1, bug]\nassignees: [alice]", 0),
        ("title: Ship it now\nlabels: [bug, p1]\nassignees: [alice]", 1),
        ("title: Ship it\nlabels: [bug]\nassignees: [alice]", 1),
        ("title: Ship it\nlabels: [bug, p1]\nassignees: []", 1),
        ("title: Ship it\nlabels: [bug, p1]\nassignees: [alice]\ntype: feature", 1),
    ],
)
def test_push_compares_each_field_it_sends(front_matter, updates, github, layout) -> None:
    github.add_issue(
        31,
        "Ship it",
        "Body",
        labels=[{"name": "bug"}, {"name": "p1"}],
        assignees=[{"login": "alice"}],
        type={"name": "Task"},
    )
    _write_issue(layout, "issue.md", f"number: 31\n{front_matter}")

    output = _run("push")

    assert len(github.writes) == updates
    assert f"Issues: create 0, update {updates}," in output


@pytest.mark.parametrize(
    ("due_on", "updates"), [("2026-03-01T00:00:00Z", 0), ("2026-03-02T00:00:00Z", 1)]
)
def test_push_compares_milestone_due_dates_by_day(due_on, updates, github, layout) -> None:
    github.add_milestone(1, "Routing")["due_on"] = "2026-03-01T08:00:00Z"
    _write_milestone(layout, "routing", f"title: Routing\nnumber: 1\ndue_on: '{due_on}'")

    output = _run("push")

    assert len(github.writes) == updates
    assert f"Milestones: create 0, update {updates}." in output
