from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from planhub.documents import (
    DocumentError,
    IssueDocument,
    issue_document_to_metadata,
    load_issue_document,
    render_markdown,
    rewrite_document,
    update_front_matter,
)
from planhub.layout import PlanLayout, discover_all_milestones, discover_root_issues
from planhub.milestone_sync import ensure_milestone_from_github
from planhub.slug import slugify


@dataclass(frozen=True)
class ImportResult:
    issues_created: int
    issues_moved: int
    milestones_created: int
    issues_skipped: int
    issues_overwritten: int = 0


def import_existing_issues(
    layout: PlanLayout,
    owner: str,
    repo: str,
    *,
    client: Any,
    dry_run: bool,
    force: bool = False,
) -> ImportResult:
    issues = client.list_issues(owner, repo, state="all")
    issues_created = 0
    issues_moved = 0
    issues_overwritten = 0
    milestones_created = 0
    issues_skipped = 0
    existing_issues = _collect_existing_issues(layout)
    existing_by_content = _collect_existing_by_content(layout)

    for issue in issues:
        if issue.get("pull_request"):
            continue

        number = issue.get("number")
        if not number:
            issues_skipped += 1
            continue

        milestone = issue.get("milestone")
        milestone_title = None
        milestone_dir = None
        issue_state = issue.get("state")
        if milestone:
            milestone_title = milestone.get("title")
            if milestone_title:
                milestone_dir = ensure_milestone_from_github(layout, milestone, dry_run=dry_run)
                if milestone_dir and milestone_dir[1]:
                    milestones_created += 1

        if number in existing_issues:
            existing_path = existing_issues[number]
            if milestone_dir is None and milestone:
                milestone_title = milestone.get("title")
                if milestone_title:
                    milestone_dir = ensure_milestone_from_github(layout, milestone, dry_run=dry_run)
                    if milestone_dir and milestone_dir[1]:
                        milestones_created += 1
            moved_path = _maybe_move_issue(existing_path, milestone_dir, dry_run=dry_run)
            did_move = moved_path is not None
            if did_move:
                issues_moved += 1
                if not dry_run:
                    existing_path = moved_path
            did_overwrite = force and _overwrite_issue_from_github(
                existing_path, issue, milestone_title=milestone_title, dry_run=dry_run
            )
            if did_overwrite:
                issues_overwritten += 1
            if not did_move and not did_overwrite:
                issues_skipped += 1
            continue
        if (issue.get("title") or "") and issue.get("body") is not None:
            content_key = _content_key(issue.get("title", ""), issue.get("body"))
            if content_key in existing_by_content:
                existing_path = existing_by_content[content_key]
                if not dry_run:
                    update_front_matter(existing_path, {"number": number})
                if milestone_dir is None and milestone:
                    milestone_title = milestone.get("title")
                    if milestone_title:
                        milestone_dir = ensure_milestone_from_github(
                            layout, milestone, dry_run=dry_run
                        )
                        if milestone_dir and milestone_dir[1]:
                            milestones_created += 1
                if _maybe_move_issue(existing_path, milestone_dir, dry_run=dry_run) is not None:
                    issues_moved += 1
                else:
                    issues_skipped += 1
                continue

        # Import open issues always. Import closed issues only when they belong
        # to a milestone (they live inside the milestone folder). Skip closed
        # backlog/root issues — those are archived/deleted by closed-issue policy
        # and are not mirrored into .plan/issues.
        should_import = issue_state == "open" or (
            issue_state == "closed" and milestone_dir is not None
        )
        if not should_import:
            issues_skipped += 1
            continue

        target_dir = milestone_dir[0] if milestone_dir else layout.issues_dir
        issue_path = _issue_path_for_import(target_dir, issue)
        if issue_path.exists():
            issues_skipped += 1
            continue

        issue_doc = _issue_document_from_api(issue, issue_path, milestone_title=milestone_title)
        if not dry_run:
            _write_issue(issue_doc)
        issues_created += 1

    return ImportResult(
        issues_created=issues_created,
        issues_moved=issues_moved,
        milestones_created=milestones_created,
        issues_skipped=issues_skipped,
        issues_overwritten=issues_overwritten,
    )


def _maybe_move_issue(
    existing_path: Path,
    milestone_dir: tuple[Path, bool] | None,
    *,
    dry_run: bool,
) -> Path | None:
    """Move an already-imported issue file to its milestone dir, if needed.

    Returns the new path when a move happened (or, under `dry_run`, would
    happen), or None when no move was needed. Under `dry_run` the file is
    NOT actually moved, even though a path is returned.
    """
    if milestone_dir is None:
        return None
    target_dir = milestone_dir[0]
    target_path = target_dir / existing_path.name
    if existing_path == target_path or target_path.exists():
        return None
    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)
        existing_path.rename(target_path)
    return target_path


def _overwrite_issue_from_github(
    path: Path,
    issue: Mapping[str, Any],
    *,
    milestone_title: str | None,
    dry_run: bool,
) -> bool:
    """Rewrite an already-imported issue file's title/body/labels/etc. from GitHub.

    Local-only front matter (like `id`) survives via `rewrite_document`'s merge.
    Returns whether the file would change (or changed), without writing when
    `dry_run` is set.
    """
    doc = _issue_document_from_api(issue, path, milestone_title=milestone_title)
    updates = issue_document_to_metadata(doc)
    if dry_run:
        try:
            existing_doc = load_issue_document(path)
        except DocumentError:
            return True
        existing_metadata = issue_document_to_metadata(existing_doc)
        merged = dict(existing_metadata)
        merged.update(updates)
        return merged != existing_metadata or doc.body != existing_doc.body
    return rewrite_document(path, updates, doc.body)


def _collect_existing_issues(layout: PlanLayout) -> dict[int, Path]:
    numbers: dict[int, Path] = {}
    for issue_path in discover_root_issues(layout):
        _try_add_issue_number(issue_path, numbers)
    for entry in discover_all_milestones(layout):
        for issue_path in entry.issue_files:
            _try_add_issue_number(issue_path, numbers)
    return numbers


def _collect_existing_by_content(layout: PlanLayout) -> dict[tuple[str, str], Path]:
    entries: dict[tuple[str, str], Path] = {}
    for issue_path in discover_root_issues(layout):
        _try_add_issue_content(issue_path, entries)
    for entry in discover_all_milestones(layout):
        for issue_path in entry.issue_files:
            _try_add_issue_content(issue_path, entries)
    return entries


def _try_add_issue_number(issue_path: Path, numbers: dict[int, Path]) -> None:
    try:
        issue_doc = load_issue_document(issue_path)
    except DocumentError:
        return
    if issue_doc.number is not None:
        numbers.setdefault(issue_doc.number, issue_path)


def _try_add_issue_content(issue_path: Path, entries: dict[tuple[str, str], Path]) -> None:
    try:
        issue_doc = load_issue_document(issue_path)
    except DocumentError:
        return
    if issue_doc.number is not None:
        return
    key = _content_key(issue_doc.title, issue_doc.body)
    entries.setdefault(key, issue_path)


def _content_key(title: str, body: str | None) -> tuple[str, str]:
    return title.strip(), (body or "").strip()


def _issue_document_from_api(
    issue: Mapping[str, Any], path: Path, *, milestone_title: str | None
) -> IssueDocument:
    labels = tuple(label["name"] for label in issue.get("labels", []))
    assignees = tuple(assignee["login"] for assignee in issue.get("assignees", []))
    state = issue.get("state")
    state_reason = issue.get("state_reason")
    return IssueDocument(
        path=path,
        title=str(issue.get("title", "")).strip(),
        body=(issue.get("body") or "").strip(),
        issue_id=None,
        number=issue.get("number"),
        labels=labels,
        labels_set=True,
        milestone=milestone_title,
        milestone_number=None,
        milestone_set=milestone_title is not None,
        assignees=assignees,
        assignees_set=True,
        issue_type=None,
        state=None if not state else _parse_state(state),
        state_reason=None if not state_reason else _parse_state_reason(state_reason),
    )


def _write_issue(issue: IssueDocument) -> None:
    # Empty lists are written out: a missing key would mean "use the configured
    # defaults", which the next push would then add to the issue on GitHub.
    front_matter: dict[str, Any] = {
        "title": issue.title,
        "number": issue.number,
        "labels": list(issue.labels),
        "assignees": list(issue.assignees),
    }
    if issue.milestone is not None:
        front_matter["milestone"] = issue.milestone
    if issue.milestone_number is not None:
        front_matter["milestone"] = issue.milestone_number
    if issue.state:
        front_matter["state"] = issue.state.value
    if issue.state_reason:
        front_matter["state_reason"] = issue.state_reason.value
    content = render_markdown(front_matter, issue.body)
    issue.path.parent.mkdir(parents=True, exist_ok=True)
    issue.path.write_text(content, encoding="utf-8")


def _issue_path_for_import(directory: Path, issue: Mapping[str, Any]) -> Path:
    created_at = issue.get("created_at")
    created_at_str = _format_date(created_at)
    title = slugify(str(issue.get("title", "")).strip(), fallback="milestone") or "issue"
    base_name = f"{created_at_str}-{title}"
    path = directory / f"{base_name}.md"
    if not path.exists():
        return path
    number = issue.get("number")
    if number:
        with_number = directory / f"{base_name}-{number}.md"
        if not with_number.exists():
            return with_number
    index = 2
    while True:
        candidate = directory / f"{base_name}-{index}.md"
        if not candidate.exists():
            return candidate
        index += 1


def _format_date(value: str | None) -> str:
    if not value:
        return "00000000"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return "00000000"
    return parsed.strftime("%Y%m%d")


def _parse_state(value: str):
    from planhub.github import IssueState

    return IssueState(value)


def _parse_state_reason(value: str):
    from planhub.github import IssueStateReason

    return IssueStateReason(value)
