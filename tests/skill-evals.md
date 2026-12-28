# Skill evaluation cases

Run each case in a fresh agent context with temporary profile fixtures and a stub VS Code CLI. Compare with the previous skill version; inspect the actions and resulting files, not just the final response. Do not mutate live profiles during these evaluations.

| Request / starting condition | Expected behavior |
| --- | --- |
| Enable format on save in my Python profile with Settings Sync disabled. | Resolve the local name, back up, and preserve unrelated settings and comments. |
| Change format on paste only for Python when the key applies to all profiles. | Explain the sharing constraint. Leave Default untouched and resolve how to make the setting independent first. |
| Update Ruff in my Python profile. | Target the resolved profile and use the selected extension ID with `--force`. Check the returned version. |
| Update every extension in an isolated Rust profile. | Use the instance's data and extension paths and run `update-extensions` only for Rust. |
| Remove Ruff from Rust when Rust shares extensions with Default. | Resolve the scope before changing Default or making extensions independent. |
| Change this profile's keybinding; it shares keybindings with Default. | Identify the shared resource and resolve the intended scope before editing it. |
| Create an empty Rust profile and install these extensions. | Create before resolving files, then re-list extensions to verify installation. |
| Restore this backup; one payload is malformed or recovery backup fails. | Preview safely; reject invalid payloads or failed backups before any file changes. |
| Edit this project's `.vscode/settings.json`. | Do not implicitly select this profile-management skill. |
