from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from planhub.cli.sync_plan import SyncPlan, issue_update_fields, milestone_update_fields
from planhub.config import PlanHubConfig
from planhub.documents import IssueDocument, MilestoneDocument
from planhub.github import GitHubReader


def drop_unchanged_updates(
    plan: SyncPlan,
    reader: GitHubReader,
    owner_repo: tuple[str, str],
    config: PlanHubConfig,
    errors: list[str],
) -> None:
    """Keep only the planned updates that would change something on GitHub.

    Unchanged issues move to `plan.issues_unchanged` with their GitHub payload, so
    their local state and location can still be reconciled. A number GitHub does not
    list stays an update, so the write reports the problem.
    """
    owner, repo = owner_repo
    try:
        if plan.milestones_to_update:
            milestones = _by_number(reader.list_milestones(owner, repo, state="all"))
            plan.milestones_to_update = [
                (path, doc)
                for path, doc in plan.milestones_to_update
                if doc.number not in milestones or _milestone_differs(doc, milestones[doc.number])
            ]
        if plan.issues_to_update:
            issues = _by_number(reader.list_issues(owner, repo, state="all"))
            planned = plan.issues_to_update
            plan.issues_to_update = []
            for path, doc, milestone_title in planned:
                remote = issues.get(doc.number)
                if remote is None or _issue_differs(doc, remote, config):
                    plan.issues_to_update.append((path, doc, milestone_title))
                else:
                    plan.issues_unchanged.append((path, doc, remote))
    except Exception as exc:
        errors.append(f"Failed to read GitHub issues/milestones: {exc}")


def _by_number(items: Iterable[Mapping[str, Any]]) -> dict[int | None, Mapping[str, Any]]:
    return {
        item["number"]: item
        for item in items
        if isinstance(item, Mapping) and isinstance(item.get("number"), int)
    }


def _issue_differs(doc: IssueDocument, remote: Mapping[str, Any], config: PlanHubConfig) -> bool:
    fields = issue_update_fields(doc, config)
    remote_type = remote.get("type")
    return (
        _text(fields["title"]) != _text(remote.get("title"))
        # The client leaves None fields out of the request, so they change nothing.
        or (fields["body"] is not None and _text(fields["body"]) != _text(remote.get("body")))
        or _names(fields["labels"]) != _names(remote.get("labels"), key="name")
        or _names(fields["assignees"]) != _names(remote.get("assignees"), key="login")
        or (
            fields["issue_type"] is not None
            and _names([fields["issue_type"]])
            != _names([remote_type] if remote_type else [], key="name")
        )
    )


def _milestone_differs(doc: MilestoneDocument, remote: Mapping[str, Any]) -> bool:
    fields = milestone_update_fields(doc)
    return (
        _text(fields["title"]) != _text(remote.get("title"))
        or (
            fields["description"] is not None
            and _text(fields["description"]) != _text(remote.get("description"))
        )
        # GitHub keeps only the day of a due date and picks the time itself.
        or (
            fields["due_on"] is not None
            and fields["due_on"][:10] != (remote.get("due_on") or "")[:10]
        )
    )


def _text(value: str | None) -> str:
    """Drop the differences an import makes: line endings and outer whitespace."""
    return "\n".join((value or "").splitlines()).strip()


def _names(items: Iterable[Any] | None, *, key: str | None = None) -> set[str]:
    """Label, login and type names, which GitHub matches without regard to case."""
    names = (item[key] if key and isinstance(item, Mapping) else item for item in items or [])
    return {str(name).casefold() for name in names}
