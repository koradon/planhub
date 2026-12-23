Feature: GitHub sync
  Keep local .plan Markdown artifacts and GitHub Issues/Milestones aligned.

  # Related spec: docs/specs/20260719-github-sync.md

  Scenario: Dry-run validates without writing planned creates
    Given an initialized `.plan` layout with a new local issue without a number
    And valid GitHub credentials
    When the user runs `planhub sync --dry-run`
    Then the CLI reports planned create counts
    And no GitHub issue is created
    And local files are not updated with a GitHub number from that plan apply

  Scenario: Dry-run announces the writes of the full sync
    Given a `.plan` layout with new and edited issues and milestones
    And GitHub issues and milestones not yet present locally
    And valid GitHub credentials
    When the user runs `planhub sync --dry-run`
    And the user then runs `planhub sync`
    Then both report the same issue and milestone create and update counts
    And those counts equal the writes GitHub received
    And the dry-run left `.plan` unchanged

  Scenario: Freshly imported items are not sent back
    Given an initialized `.plan` layout with no local issues
    And valid GitHub credentials
    When the user runs `planhub sync`
    Then the GitHub issues and milestones are imported
    And no GitHub issue or milestone is updated

  Scenario: Sync without edits sends nothing
    Given a completed `planhub sync`
    When the user runs `planhub sync` again without edits
    Then no GitHub issue or milestone is created or updated

  Scenario: Sync creates a GitHub issue and writes back the number
    Given a local root issue file without `number`
    And valid GitHub credentials for the repository remote
    When the user runs `planhub sync`
    Then a GitHub issue is created from the local title and body
    And the local front matter gains the GitHub `number`

  Scenario: Sync reconciles issue state from GitHub
    Given a synced local issue file with `state: open`
    And the matching GitHub issue is closed
    When the user runs `planhub sync`
    Then the local front matter `state` becomes `closed`
    And the state is read from GitHub without updating the issue
    And sync does not reopen the GitHub issue based on the stale local state

  Scenario: Closed root issues are archived by default
    Given a synced root issue with `state: closed` and a GitHub `number`
    And `sync.closed_issues.policy` is `archive`
    When the user runs `planhub sync`
    Then the issue file is moved under `.plan/archive/issues`

  Scenario: Closed milestones move as whole directories
    Given a milestone directory under `.plan/milestones/<slug>`
    And its `milestone.md` has `state: closed` after GitHub reconciliation
    When the user runs `planhub sync`
    Then the directory is moved to `.plan/archive/milestones/<slug>`
    And milestone issues remain inside that directory

  Scenario: Pull imports GitHub issues without writing to GitHub
    Given an initialized `.plan` layout with no local issues
    And valid GitHub credentials
    And an open GitHub issue not yet present locally
    When the user runs `planhub pull`
    Then a local issue file is created from the GitHub issue
    And no GitHub issue is created or updated

  Scenario: Push writes local changes without importing from GitHub
    Given a local root issue file without `number`
    And valid GitHub credentials for the repository remote
    When the user runs `planhub push`
    Then a GitHub issue is created from the local title and body
    And the local front matter gains the GitHub `number`
    And GitHub issues are never listed for import

  Scenario: Pull --force overwrites stale local content
    Given a synced local issue file with a stale title and body
    And the matching GitHub issue has a different title and body
    When the user runs `planhub pull --force`
    Then the local title and body are replaced with the GitHub content
    And local-only front matter keys (e.g. `id`) are preserved

  Scenario: Pull without --force leaves synced content untouched
    Given a synced local issue file with a stale title and body
    And the matching GitHub issue has a different title and body
    When the user runs `planhub pull`
    Then the local title and body remain unchanged
