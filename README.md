# VS Code Profiles Manager

Manage VS Code, VS Code Insiders and VSCodium profiles by name in Codex. Create profiles, change settings, update extensions and back up or restore configuration.

## Install

From this repository, run

```sh
codex plugin marketplace add .
codex plugin add vscode-profiles-manager@vscode-profiles-tools
```

Start a new chat and ask to manage a VS Code profile, or use `$vscode-profiles-manager:vscode-profiles-manager`. Reinstall after local source changes to refresh the cached copy. For the standalone skill, copy `skills/vscode-profiles-manager` to `~/.agents/skills/`.

The helper runs locally with Python 3.10+ and the standard library. Opening profiles and managing extensions requires `code`, `code-insiders`, `codium` or `--code-bin PATH`.

## Examples

- Show which settings my Python profile shares with Default.
- Enable format on save in my Rust profile.
- Update Ruff in my Python profile and check its version.

For direct use, run the helper from the repository root.

```sh
helper=skills/vscode-profiles-manager/scripts/vscode_profile_manager.py
python3 "$helper" show-profile --profile Python
python3 "$helper" backup --profile Python
python3 "$helper" merge-settings --profile Python --set-json '{"editor.formatOnSave":true}' --dry-run
python3 "$helper" install-extensions --profile Python --extensions charliermarsh.ruff --force
python3 "$helper" update-extensions --profile Python
```

Remove `--dry-run` to apply a settings edit. Use `--force` to update selected extension IDs, or `update-extensions` to update all installed extensions in the selected profile. Extension changes return the installed versions. A failed operation produces a non-zero exit status even with `--continue-on-error`.

## Scope and recovery

- Back up Default before changing shared resources. Edit shared settings separately using `--allow-shared-settings`. Target Default explicitly for shared extensions.
- For isolation, use a fresh `--user-data-dir DIR`. The helper now uses `DIR/extensions` unless you specify `--extensions-dir PATH`. Supply the existing extension path when reusing an older instance.
- Preview `restore --archive PATH` before applying with `--confirm`. Restore overlays archived configuration files. Extensions are recorded for reference only.

See [profile details](skills/vscode-profiles-manager/references/vscode-profiles-research.md) or run `python3 "$helper" --help`. Run `python3 -m unittest discover -s tests` for helper tests. [Skill evaluation cases](tests/skill-evals.md) cover selection and workflows.
