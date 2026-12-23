from __future__ import annotations

import shutil
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from planhub.config import PlanHubConfig
from planhub.documents import (
    DocumentError,
    IssueDocument,
    MilestoneDocument,
    issue_document_to_metadata,
    load_issue_document,
    load_milestone_document,
    milestone_document_to_metadata,
    update_front_matter,
)
from planhub.github import GitHubClient, IssueState, IssueStateReason
from planhub.layout import (
    PlanLayout,
    discover_milestones,
    discover_root_issues,
    find_existing_milestone_dir,
    milestone_archive_root,
    milestone_dir_for_slug,
)
from planhub.milestone_sync import ensure_milestone_from_github
from planhub.slug import slugify

MAX_WORKERS = 5  # Conservative limit to avoid GitHub rate limits


class SyncPlan:
    def __init__(self) -> None:
        self.milestones_to_create: list[tuple[Path, MilestoneDocument]] = []
        self.milestones_to_update: list[tuple[Path, MilestoneDocument]] = []
        self.issues_to_create: list[tuple[Path, IssueDocument, str | None]] = []
        self.issues_to_update: list[tuple[Path, IssueDocument, str | None]] = []
        # Synced issues that need no GitHub write, with the payload to reconcile from.
        self.issues_unchanged: list[tuple[Path, IssueDocument, Mapping[str, object]]] = []
        self.milestone_numbers: dict[str, int] = {}
        self.milestone_titles_by_dir: dict[Path, str] = {}

    def relocate(self, source_root: Path, target_root: Path) -> None:
        """Point the listed documents at the same place under another root."""

        def moved(path: Path) -> Path:
            return target_root / path.relative_to(source_root)

        self.milestones_to_create = [(moved(p), doc) for p, doc in self.milestones_to_create]
        self.milestones_to_update = [(moved(p), doc) for p, doc in self.milestones_to_update]
        self.issues_to_create = [(moved(p), doc, t) for p, doc, t in self.issues_to_create]
        self.issues_to_update = [(moved(p), doc, t) for p, doc, t in self.issues_to_update]


@dataclass(frozen=True)
class ClosedIssueArchiveStats:
    archived_count: int = 0
    deleted_count: int = 0


@dataclass(frozen=True)
class SyncExecutionStats:
    issues_created: int = 0
    issues_updated: int = 0
    milestones_created: int = 0
    milestones_updated: int = 0


def _github_milestone_info_from_issue_payload(
    issue_payload: Mapping[str, object] | object,
) -> tuple[bool, Mapping[str, object] | None, str | None, int | None]:
    if not isinstance(issue_payload, Mapping):
        return False, None, None, None
    sentinel_missing = object()
    milestone_payload = issue_payload.get("milestone", sentinel_missing)
    if milestone_payload is sentinel_missing:
        # Treat missing `milestone` as "unknown" instead of "milestone cleared".
        return False, None, None, None
    if milestone_payload is None:
        return True, None, None, None
    if not isinstance(milestone_payload, Mapping):
        return True, None, None, None
    raw_title = milestone_payload.get("title")
    milestone_title = raw_title if isinstance(raw_title, str) and raw_title.strip() else None
    raw_number = milestone_payload.get("number")
    milestone_number = raw_number if isinstance(raw_number, int) else None
    return True, milestone_payload, milestone_title, milestone_number


def _ensure_milestone_dir_and_doc(
    layout: PlanLayout,
    *,
    milestone_slug: str,
    milestone_payload: Mapping[str, object],
) -> Path:
    """Ensure milestone directory structure exists and milestone.md is present."""
    ensured = ensure_milestone_from_github(layout, milestone_payload, dry_run=False)
    if ensured is not None:
        return ensured[0]
    milestone_dir = find_existing_milestone_dir(layout, milestone_slug)
    if milestone_dir is None:
        milestone_dir = milestone_dir_for_slug(layout, milestone_slug, closed=False)
    issues_dir = milestone_dir / "issues"
    issues_dir.mkdir(parents=True, exist_ok=True)
    return issues_dir


def _move_issue_to_dir(issue_path: Path, *, target_dir: Path) -> Path:
    """Move an issue markdown file to a new directory without overwriting."""
    if issue_path.parent == target_dir:
        return issue_path

    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / issue_path.name
    if not target_path.exists():
        issue_path.rename(target_path)
        return target_path

    for index in range(1, 1000):
        candidate = target_path.with_name(f"{target_path.stem}-{index}{target_path.suffix}")
        if not candidate.exists():
            issue_path.rename(candidate)
            return candidate

    # If all candidates are taken, fall back to raising; collision is unexpected.
    raise FileExistsError(f"Unable to move {issue_path} into {target_dir} due to collisions.")


def build_sync_plan(
    layout: PlanLayout,
) -> tuple[SyncPlan, int, int, list[str]]:
    plan = SyncPlan()
    errors: list[str] = []
    parsed_milestones = 0
    parsed_issues = 0
    for entry in discover_milestones(layout):
        if not entry.milestone_file.exists():
            errors.append(f"{entry.milestone_file}: missing milestone.md")
            continue
        try:
            milestone_doc = load_milestone_document(entry.milestone_file)
        except DocumentError as exc:
            errors.append(str(exc))
            continue
        plan.milestone_titles_by_dir[entry.directory] = milestone_doc.title
        if milestone_doc.number is not None:
            plan.milestone_numbers[milestone_doc.title] = milestone_doc.number
            plan.milestones_to_update.append((entry.milestone_file, milestone_doc))
        else:
            plan.milestones_to_create.append((entry.milestone_file, milestone_doc))
        parsed_milestones += 1
        parsed_issues += _collect_issues_for_entry(entry, plan, errors)

    parsed_issues += _collect_root_issues(layout, plan, errors)
    return plan, parsed_milestones, parsed_issues, errors


def issue_update_fields(issue_doc: IssueDocument, config: PlanHubConfig) -> dict[str, Any]:
    """The issue fields a write sends; the client leaves None out of the request."""
    github = config.sync.github
    return {
        "title": issue_doc.title,
        "body": issue_doc.body or None,
        "labels": list(issue_doc.labels if issue_doc.labels_set else github.default_labels),
        "assignees": list(
            issue_doc.assignees if issue_doc.assignees_set else github.default_assignees
        ),
        "issue_type": issue_doc.issue_type,
    }


def milestone_update_fields(milestone_doc: MilestoneDocument) -> dict[str, Any]:
    """The milestone fields an update sends; the client leaves None out of the request."""
    return {
        "title": milestone_doc.title,
        "description": milestone_doc.description,
        "due_on": milestone_doc.due_on,
    }


def apply_sync_plan(
    client: GitHubClient,
    owner_repo: tuple[str, str] | None,
    plan: SyncPlan,
    errors: list[str],
    config: PlanHubConfig,
    layout: PlanLayout,
) -> SyncExecutionStats:
    if owner_repo is None:
        errors.append("Missing repository information for sync.")
        return SyncExecutionStats()
    owner, repo = owner_repo
    milestones_created = _create_missing_milestones(client, owner, repo, plan, errors)
    milestones_updated = _update_existing_milestones(client, owner, repo, plan, errors)
    issues_created = _create_missing_issues(client, owner, repo, plan, errors, config)
    issues_updated = _update_existing_issues(client, layout, owner, repo, plan, errors, config)
    return SyncExecutionStats(
        issues_created=issues_created,
        issues_updated=issues_updated,
        milestones_created=milestones_created,
        milestones_updated=milestones_updated,
    )


def _collect_issues_for_entry(entry, plan: SyncPlan, errors: list[str]) -> int:
    parsed = 0
    for issue_file in entry.issue_files:
        try:
            issue_doc = load_issue_document(issue_file)
        except DocumentError as exc:
            errors.append(str(exc))
            continue
        if _validate_issue_state(issue_doc, issue_file, errors):
            continue
        if issue_doc.number is None:
            plan.issues_to_create.append(
                (
                    issue_file,
                    issue_doc,
                    plan.milestone_titles_by_dir.get(entry.directory),
                )
            )
        else:
            plan.issues_to_update.append(
                (
                    issue_file,
                    issue_doc,
                    plan.milestone_titles_by_dir.get(entry.directory),
                )
            )
        parsed += 1
    return parsed


def _collect_root_issues(layout: PlanLayout, plan: SyncPlan, errors: list[str]) -> int:
    parsed = 0
    for issue_file in discover_root_issues(layout):
        try:
            issue_doc = load_issue_document(issue_file)
        except DocumentError as exc:
            errors.append(str(exc))
            continue
        if _validate_issue_state(issue_doc, issue_file, errors):
            continue
        if issue_doc.number is None:
            plan.issues_to_create.append((issue_file, issue_doc, None))
        else:
            plan.issues_to_update.append((issue_file, issue_doc, None))
        parsed += 1
    return parsed


def _validate_issue_state(issue_doc: IssueDocument, issue_path: Path, errors: list[str]) -> bool:
    if issue_doc.state_reason and issue_doc.state != IssueState.CLOSED:
        errors.append(f"{issue_path}: state_reason requires state='closed'.")
        return True
    return False


def _create_missing_milestones(
    client: GitHubClient,
    owner: str,
    repo: str,
    plan: SyncPlan,
    errors: list[str],
) -> int:
    modified_count = 0
    for milestone_path, milestone_doc in plan.milestones_to_create:
        created = client.create_milestone(
            owner,
            repo,
            milestone_doc.title,
            description=milestone_doc.description,
            due_on=milestone_doc.due_on,
            state=milestone_doc.state.value if milestone_doc.state else None,
        )
        number = created.get("number")
        if isinstance(number, int):
            cached_metadata = milestone_document_to_metadata(milestone_doc)
            if update_front_matter(
                milestone_path,
                {"number": number},
                cached_metadata=cached_metadata,
                cached_body=milestone_doc.body,
            ):
                modified_count += 1
            plan.milestone_numbers[milestone_doc.title] = number
        else:
            errors.append(f"{milestone_path}: GitHub did not return a number.")
    return modified_count


def _update_existing_milestones(
    client: GitHubClient,
    owner: str,
    repo: str,
    plan: SyncPlan,
    errors: list[str],
) -> int:
    errors_lock = Lock()
    updated_count = 0
    updated_count_lock = Lock()

    def update_single_milestone(milestone_path: Path, milestone_doc: MilestoneDocument) -> None:
        nonlocal updated_count
        if milestone_doc.number is None:
            with errors_lock:
                errors.append(f"{milestone_path}: missing milestone number.")
            return
        client.update_milestone(
            owner,
            repo,
            milestone_doc.number,
            **milestone_update_fields(milestone_doc),
        )
        with updated_count_lock:
            updated_count += 1

    _run_parallel(
        plan.milestones_to_update,
        lambda item: update_single_milestone(item[0], item[1]),
        errors,
        errors_lock,
    )
    return updated_count


def _resolve_milestone_number(
    plan: SyncPlan,
    issue_path: Path,
    issue_doc: IssueDocument,
    milestone_title: str | None,
    errors: list[str],
) -> tuple[int | None, bool]:
    if issue_doc.milestone_number is not None:
        return issue_doc.milestone_number, False
    if issue_doc.milestone_set and issue_doc.milestone is None:
        return None, True
    milestone_number = None
    effective_title = issue_doc.milestone or milestone_title
    if effective_title:
        milestone_number = plan.milestone_numbers.get(effective_title)
        if milestone_number is None:
            errors.append(f"{issue_path}: milestone '{effective_title}' has no number.")
    return milestone_number, False


def _create_missing_issues(
    client: GitHubClient,
    owner: str,
    repo: str,
    plan: SyncPlan,
    errors: list[str],
    config: PlanHubConfig,
) -> int:
    errors_lock = Lock()
    modified_count = 0
    modified_count_lock = Lock()

    def create_single_issue(
        issue_path: Path, issue_doc: IssueDocument, milestone_title: str | None
    ) -> None:
        nonlocal modified_count
        local_errors: list[str] = []
        milestone_number, clear_milestone = _resolve_milestone_number(
            plan, issue_path, issue_doc, milestone_title, local_errors
        )
        if local_errors:
            with errors_lock:
                errors.extend(local_errors)
            return
        if clear_milestone:
            milestone_number = None
        if (issue_doc.milestone or milestone_title) and milestone_number is None:
            return
        created = client.create_issue(
            owner,
            repo,
            **issue_update_fields(issue_doc, config),
            milestone=milestone_number,
        )
        issue_number = created.get("number")
        if isinstance(issue_number, int):
            cached_metadata = issue_document_to_metadata(issue_doc)
            state_updates = _state_updates_from_github_issue(created)
            changed = update_front_matter(
                issue_path,
                {"number": issue_number, **state_updates},
                cached_metadata=cached_metadata,
                cached_body=issue_doc.body,
            )
            if changed:
                with modified_count_lock:
                    modified_count += 1
        else:
            with errors_lock:
                errors.append(f"{issue_path}: GitHub did not return a number.")
            return

    _run_parallel(
        plan.issues_to_create,
        lambda item: create_single_issue(item[0], item[1], item[2]),
        errors,
        errors_lock,
    )
    return modified_count


def _update_existing_issues(
    client: GitHubClient,
    layout: PlanLayout,
    owner: str,
    repo: str,
    plan: SyncPlan,
    errors: list[str],
    config: PlanHubConfig,
) -> int:
    """Send planned issue updates, then settle every synced issue's local file.

    Unchanged issues are settled from the payload GitHub listed, updated ones from
    the update's response. Returns the number of updates GitHub accepted.
    """
    errors_lock = Lock()
    milestone_creation_lock = Lock()
    move_locks_by_dir: dict[Path, Lock] = {}
    move_locks_registry_lock = Lock()
    updated_count = 0
    updated_count_lock = Lock()
    # The listed payloads predate this run's milestone updates. Without these
    # fields on top, settling an issue would undo the milestone edit locally.
    sent_milestone_fields = {
        doc.number: {
            key: value for key, value in milestone_update_fields(doc).items() if value is not None
        }
        for _, doc in plan.milestones_to_update
    }

    def _move_lock_for_dir(target_dir: Path) -> Lock:
        with move_locks_registry_lock:
            lock = move_locks_by_dir.get(target_dir)
            if lock is None:
                lock = Lock()
                move_locks_by_dir[target_dir] = lock
            return lock

    def update_single_issue(issue_path: Path, issue_doc: IssueDocument) -> None:
        nonlocal updated_count
        if issue_doc.number is None:
            with errors_lock:
                errors.append(f"{issue_path}: missing issue number.")
            return
        updated_issue = client.update_issue(
            owner,
            repo,
            issue_doc.number,
            **issue_update_fields(issue_doc, config),
            # Keep issue state authoritative on GitHub during sync.
            state=None,
            state_reason=None,
        )
        with updated_count_lock:
            updated_count += 1
        settle_local_issue(issue_path, issue_doc, updated_issue)

    def settle_local_issue(
        issue_path: Path, issue_doc: IssueDocument, issue_payload: Mapping[str, object]
    ) -> None:
        state_updates = _state_updates_from_github_issue(issue_payload)

        (
            milestone_field_present,
            milestone_payload,
            milestone_title_github,
            milestone_number_github,
        ) = _github_milestone_info_from_issue_payload(issue_payload)
        if milestone_payload is not None and milestone_number_github in sent_milestone_fields:
            milestone_payload = {
                **milestone_payload,
                **sent_milestone_fields[milestone_number_github],
            }

        milestone_updates: dict[str, object] = {}
        if milestone_field_present:
            if milestone_title_github is None and milestone_number_github is None:
                # GitHub indicates no milestone.
                target_parent_dir = layout.issues_dir
            else:
                milestone_slug = slugify(
                    milestone_title_github or str(milestone_number_github),
                    fallback="milestone",
                )
                # Ensure local milestone structure exists so the rename/move succeeds.
                if milestone_payload is not None:
                    with milestone_creation_lock:
                        target_parent_dir = _ensure_milestone_dir_and_doc(
                            layout,
                            milestone_slug=milestone_slug,
                            milestone_payload=milestone_payload,
                        )
                else:
                    # Fallback: ensure directory even if milestone payload is incomplete.
                    milestone_dir = find_existing_milestone_dir(layout, milestone_slug)
                    if milestone_dir is None:
                        milestone_dir = milestone_dir_for_slug(layout, milestone_slug, closed=False)
                    target_parent_dir = milestone_dir / "issues"
                    target_parent_dir.mkdir(parents=True, exist_ok=True)

            if issue_path.parent != target_parent_dir:
                # Serialize moves per target directory to avoid rename races.
                with _move_lock_for_dir(target_parent_dir):
                    issue_path = _move_issue_to_dir(issue_path, target_dir=target_parent_dir)

            if milestone_title_github is not None or milestone_number_github is not None:
                if milestone_number_github is not None:
                    milestone_updates["milestone"] = milestone_number_github
                else:
                    milestone_updates["milestone"] = milestone_title_github
            elif issue_doc.milestone_set:
                milestone_updates["milestone"] = None

        updates: dict[str, object] = {}
        updates.update(state_updates)
        updates.update(milestone_updates)
        if updates:
            update_front_matter(issue_path, updates)

    _run_parallel(
        plan.issues_to_update,
        lambda item: update_single_issue(item[0], item[1]),
        errors,
        errors_lock,
    )
    _run_parallel(
        plan.issues_unchanged,
        lambda item: settle_local_issue(item[0], item[1], item[2]),
        errors,
        errors_lock,
    )
    return updated_count


def _run_parallel(
    items: list,
    func: Callable,
    errors: list[str],
    errors_lock: Lock,
) -> None:
    """Run a function in parallel over a list of items."""
    if not items:
        return

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(func, item): item for item in items}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                with errors_lock:
                    errors.append(f"Parallel execution error: {exc}")


def _state_updates_from_github_issue(
    issue_payload: Mapping[str, object] | object,
) -> dict[str, str | None]:
    if not isinstance(issue_payload, Mapping):
        return {}
    raw_state = issue_payload.get("state")
    if raw_state not in (IssueState.OPEN.value, IssueState.CLOSED.value):
        return {}
    updates: dict[str, str | None] = {"state": raw_state}
    raw_reason = issue_payload.get("state_reason")
    if raw_state == IssueState.CLOSED.value and isinstance(raw_reason, str):
        valid_reasons = {reason.value for reason in IssueStateReason}
        updates["state_reason"] = raw_reason if raw_reason in valid_reasons else None
        return updates
    updates["state_reason"] = None
    return updates


def archive_closed_issues_in_filesystem(
    layout: PlanLayout,
    config: PlanHubConfig,
    *,
    errors: list[str],
    dry_run: bool,
) -> ClosedIssueArchiveStats:
    """Archive or delete locally-synced GitHub-closed issues.

    We scan root issues (`.plan/issues`)
    and move/delete issue documents whose `state` is `closed` and which have
    a known GitHub `number` (i.e., they are already synced).
    """

    policy = config.sync.closed_issues.policy
    archive_dir = config.sync.closed_issues.archive_dir

    def iter_issue_files() -> list[Path]:
        return list(discover_root_issues(layout))

    issue_files = iter_issue_files()
    archived_count = 0
    deleted_count = 0
    for issue_path in issue_files:
        try:
            issue_doc = load_issue_document(issue_path)
        except DocumentError as exc:
            errors.append(str(exc))
            continue

        if issue_doc.number is None:
            continue
        if issue_doc.state != IssueState.CLOSED:
            continue

        if policy == "delete":
            deleted_count += 1
            if not dry_run:
                try:
                    issue_path.unlink()
                except FileNotFoundError:
                    # Best-effort cleanup.
                    pass
            continue

        if policy != "archive":
            errors.append(f"{issue_path}: Unsupported closed issue policy: {policy}.")
            continue

        target_dir = archive_dir
        target_path = target_dir / issue_path.name

        if target_path == issue_path:
            continue

        if target_path.exists():
            # Avoid overwriting; add numeric suffix.
            for index in range(1, 1000):
                candidate = target_path.with_name(f"{target_path.stem}-{index}{target_path.suffix}")
                if not candidate.exists():
                    target_path = candidate
                    break
            else:
                errors.append(
                    f"{issue_path}: archive target collision; all suffixes 1..999 are taken for "
                    f"{target_path}."
                )
                continue

        archived_count += 1
        if not dry_run:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            issue_path.rename(target_path)
    return ClosedIssueArchiveStats(archived_count=archived_count, deleted_count=deleted_count)


def reconcile_milestone_archive_locations(
    layout: PlanLayout,
    *,
    errors: list[str],
    dry_run: bool,
    move_open_to_active: bool,
    move_closed_to_archive: bool,
) -> None:
    """Move milestone directories between active and archive roots based on state."""
    milestone_archive_root_path = milestone_archive_root(layout)

    def _iter_milestone_dirs(parent: Path) -> tuple[Path, ...]:
        if not parent.exists():
            return ()
        return tuple(sorted(path for path in parent.iterdir() if path.is_dir()))

    def _move_milestone_dir(
        source_dir: Path,
        target_root: Path,
        *,
        on_collision: str,
    ) -> None:
        """Move a milestone directory, resolving duplicate slug collisions.

        on_collision:
          - "keep_target": target already holds the canonical copy; drop source.
          - "keep_source": source is authoritative; replace target then move.
        """
        target_dir = target_root / source_dir.name
        if dry_run:
            return
        target_root.mkdir(parents=True, exist_ok=True)
        if target_dir.exists():
            if on_collision == "keep_target":
                shutil.rmtree(source_dir)
            elif on_collision == "keep_source":
                shutil.rmtree(target_dir)
                shutil.move(str(source_dir), str(target_dir))
            else:
                errors.append(
                    f"{source_dir}: unsupported milestone collision policy: {on_collision}."
                )
            return
        shutil.move(str(source_dir), str(target_dir))

    if move_open_to_active:
        for archived_dir in _iter_milestone_dirs(milestone_archive_root_path):
            milestone_path = archived_dir / "milestone.md"
            if not milestone_path.exists():
                continue
            try:
                milestone_doc = load_milestone_document(milestone_path)
            except DocumentError as exc:
                errors.append(str(exc))
                continue
            if milestone_doc.state == IssueState.OPEN:
                _move_milestone_dir(
                    archived_dir,
                    layout.milestones_dir,
                    on_collision="keep_source",
                )

    if move_closed_to_archive:
        for entry in discover_milestones(layout):
            try:
                milestone_doc = load_milestone_document(entry.milestone_file)
            except DocumentError as exc:
                errors.append(str(exc))
                continue
            if milestone_doc.state == IssueState.CLOSED:
                _move_milestone_dir(
                    entry.directory,
                    milestone_archive_root_path,
                    on_collision="keep_target",
                )
