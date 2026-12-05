# Project Agent Instructions

## Project context

Orca Autopilot is a bilingual (ZH/EN) Orca plugin and pure-terminal console for unattended GitHub Issue repair,
review, and PR merging. The four bundled Agent Skills power the loop, and `README.md` is the authoritative user documentation.

## Mandatory workflow for implementation changes

Any task that creates, modifies, renames, or deletes implementation-related project files must load and follow both `$gitwork` and `$good-readme`.

Implementation-related files include source code, configuration, dependencies, scripts, tests, assets, build files, CI/CD workflows, migrations, and other files that can affect project behavior or delivery.

1. **Establish the baseline** — load both skills completely, then follow `$gitwork` to record the Git state and protect unrelated user work before editing.
2. **Implement and verify** — make the smallest change that satisfies the request and run the checks relevant to the changed area.
3. **Run the documentation gate** — complete the `$good-readme` end-of-turn gate. Update the bilingual `README.md` when repository evidence requires it; otherwise report `README: unchanged` with the reason.
4. **Commit the isolated task** — return to `$gitwork`, review task-owned artifacts, stage only this task's changes, run its required checks, and create the task commit when safe.
5. **Report honestly** — do not mark the task complete until both skill workflows are complete or an exact blocker is reported.

These requirements are mandatory even when the user does not mention Git or README. Never treat a qualifying change as exempt because it is small, internal, test-only, or documentation-adjacent.

## Verification

| Area | Command |
| :--- | :--- |
| Python engine, scripts, and tests | `python3 -m unittest discover -s tests -v` |
| Orca plugin and TUI | Follow [`orca-plugin/AGENTS.md`](orca-plugin/AGENTS.md) |
