# Profile details

## Instances

Select `--variant code|insiders|codium` and use `--code-bin PATH` for a custom CLI. For a new isolated instance, use a fresh `--user-data-dir DIR` consistently. The helper adds `--extensions-dir DIR/extensions`. For an existing instance, specify its actual extension directory if different. Changing that directory alone retains named profile membership. A custom `--user-dir` is for files only.

[VS Code CLI](https://code.visualstudio.com/docs/configure/command-line) · [Settings Sync](https://code.visualstudio.com/docs/configure/settings-sync)

## Shared resources

A [partial profile](https://code.visualstudio.com/docs/configure/profiles) can use entire categories from Default. To change only one profile, make that category independent in the Profiles editor. For authorised updates to a shared extension collection, explicitly target Default.

Individual settings listed in Default's `workbench.settings.applyToAllProfiles` take precedence over named profile values. Check **Apply Setting to all Profiles** or **Apply Extension to all Profiles** in VS Code before making a shared item independent. Application-scoped settings belong to Default. Check [workspace and language overrides](https://code.visualstudio.com/docs/configure/settings) if the active value differs.

Use local registration for names and Sync metadata only as a fallback. Confirm uncertain identities in the UI. Settings Sync can propagate changes to other devices. Local extension lists do not establish what is installed in SSH, WSL or containers.

## Backups and restores

Treat archives and snapshots as sensitive. A backup contains profile-owned configuration and an extension inventory when available. A snapshot shows configuration for inspection and omits MCP contents by default.

Preview `restore --archive PATH`. Check the target instance, profile ID and files. Close VS Code before a multi-file restore. When authorised, repeat with `--confirm`. The helper backs up existing configuration before overlaying archived files. Extra files remain. Extensions, registration, sharing, associations and UI state are outside the restore. Use native profile import/export to transfer profiles.

## MCP

Use environment or input references for secrets in [MCP configuration](https://code.visualstudio.com/docs/agent-customization/mcp-servers). Adding a server does not authorise trusting or starting it. Leave those decisions to the user in VS Code.
