---
name: vscode-profiles-manager
description: Manage local VS Code, Insiders and VSCodium profiles, user settings, extensions and backups. Use for profile changes or isolated instances. Skip general coding and workspace-only .vscode configuration.
---

# VS Code Profiles Manager

Run `scripts/vscode_profile_manager.py` relative to this skill's directory with Python 3.10+ (`python3` or `py -3`). Use `--help` for flags and `doctor` if the installation is unclear.

## Choose the target

- Use `list-profiles` and `show-profile --profile NAME` to resolve an existing profile. Check `sharedWithDefault` for whole categories and `sharedSettings` for individual keys. Use the Profiles editor if the name is unresolved.
- Use `open-profile --profile NAME` to open or create an empty profile. Add `--workspace PATH` only for an intended association. Use the Profiles editor for copying, renaming, deleting, layout, import/export and associations.
- For shared changes, establish whether the user wants to change Default for everyone sharing the resource or make it independent first. Ask only if the scope is unclear.

## Make and verify changes

Back up the affected profile with `backup --profile NAME` before changes. Include Default when changing shared resources.

- **Settings** — Use `merge-settings --profile NAME --set-json '{"editor.formatOnSave":true}'`, `--remove-key KEY` to reset, or `--strategy deep` to retain nested members. Preview with `--dry-run`. Submit shared keys separately with `--allow-shared-settings` only for an authorised Default change. Preserve comments.
- **Extensions** — Use `install-extensions --profile NAME --extensions ID ...` to install, add `--force` to update selected IDs, or use `ID@VERSION`. Use `update-extensions --profile NAME` for all updates and `uninstall-extensions` for removals. Check individual results and returned versions against the original list.
- **Other files** — Edit only resolved keybindings, tasks, snippets or MCP configuration. Validate JSONC with `validate --file PATH`. Never edit internal VS Code storage, databases or extension metadata.

Report the profile, verified changes, backup location and any pending UI checks. File contents alone cannot confirm active behaviour.

Read [Profile details](references/vscode-profiles-research.md) for isolated instances, sharing, restores, Sync, remote windows or MCP trust.
