#!/usr/bin/env python3
"""Manage VS Code profile files and extensions using the standard library."""

from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_VARIANT = "code"  # code | insiders | codium | custom
DEFAULT_CODE_BIN_BY_VARIANT = {
    "code": "code",
    "insiders": "code-insiders",
    "codium": "codium",
    "custom": "code",
}
BACKUP_DIR_NAME = "vscode-profile-backups"
JSON_INDENT = 2


class VscodeProfileError(RuntimeError):
    pass


def print_json(value: Any) -> None:
    print(json.dumps(value, indent=2))


def now_stamp() -> str:
    """Return a collision-resistant, sortable local timestamp."""
    return _dt.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")


def expand_path(value: str | Path) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(value)))).resolve()


def app_folder_for_variant(variant: str) -> str:
    mapping = {
        "code": "Code",
        "insiders": "Code - Insiders",
        "codium": "VSCodium",
        "custom": "Code",
    }
    return mapping.get(variant, "Code")


def user_dir_for_variant(
    variant: str,
    user_dir_override: str | None = None,
    user_data_dir: str | None = None,
) -> Path:
    if (
        user_dir_override
        and user_data_dir
        and expand_path(user_dir_override) != expand_path(user_data_dir) / "User"
    ):
        raise VscodeProfileError(
            "Conflicting --user-dir and --user-data-dir; select one instance."
        )
    if user_dir_override:
        return expand_path(user_dir_override)
    if user_data_dir:
        return expand_path(user_data_dir) / "User"

    app = app_folder_for_variant(variant)
    system = platform.system().lower()
    home = Path.home()

    if system == "darwin":
        return home / "Library" / "Application Support" / app / "User"
    if system == "windows":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise VscodeProfileError(
                "APPDATA is not set; provide --user-dir explicitly."
            )
        return Path(appdata) / app / "User"
    # Linux and other Unix-like systems
    return home / ".config" / app / "User"


def code_bin_for_variant(variant: str, code_bin: str | None = None) -> str:
    return code_bin or DEFAULT_CODE_BIN_BY_VARIANT.get(variant, "code")


def user_dir_from_args(args: argparse.Namespace, variant: str | None = None) -> Path:
    return user_dir_for_variant(
        variant or args.variant,
        getattr(args, "user_dir", None),
        getattr(args, "user_data_dir", None),
    )


def code_context_args(args: argparse.Namespace) -> list[str]:
    user_dir_from_args(args)  # Keep the file and CLI targets in sync.
    data = getattr(args, "user_data_dir", None)
    extensions = getattr(args, "extensions_dir", None)
    context = []
    if data:
        root = expand_path(data)
        context += ["--user-data-dir", str(root)]
        extensions = extensions or root / "extensions"
    if extensions:
        context += ["--extensions-dir", str(expand_path(extensions))]
    return context


def cli_context_issue(
    args: argparse.Namespace, variant: str | None = None
) -> str | None:
    """Explain when the VS Code CLI cannot target the helper's selected User directory."""
    user_dir_from_args(args, variant)
    if getattr(args, "user_data_dir", None) or not getattr(args, "user_dir", None):
        return None
    selected_variant = variant or args.variant
    selected_user_dir = expand_path(args.user_dir)
    default_user_dir = user_dir_for_variant(selected_variant).resolve()
    if selected_user_dir == default_user_dir:
        return None
    return (
        f"The VS Code CLI cannot target custom --user-dir {selected_user_dir}. "
        "Use --user-data-dir for CLI-scoped profile or extension operations."
    )


def require_cli_context(args: argparse.Namespace, variant: str | None = None) -> None:
    issue = cli_context_issue(args, variant)
    if issue:
        raise VscodeProfileError(issue)


def validate_profile_id(profile_id: str) -> str:
    if (
        not isinstance(profile_id, str)
        or not profile_id
        or profile_id in {".", ".."}
        or "/" in profile_id
        or "\\" in profile_id
        or "\x00" in profile_id
    ):
        raise VscodeProfileError(
            "profileId must be one non-empty profile-folder name, not a path"
        )
    return profile_id


def ensure_within(path: Path, root: Path, label: str) -> Path:
    resolved = path.resolve()
    root_resolved = root.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise VscodeProfileError(
            f"{label} escapes the allowed directory {root_resolved}: {resolved}"
        ) from exc
    if resolved != root_resolved / path.relative_to(root):
        raise VscodeProfileError(f"{label} redirects through a link: {path}")
    return resolved


# Match strings first so comment markers and commas inside them remain literal.
STRING = r'"(?:[^"\\]|\\.)*"'
COMMENTS = re.compile(STRING + r"|//[^\r\n]*|/\*.*?\*/|/\*", re.DOTALL)
MEMBER = re.compile(r"\s*(" + STRING + r")\s*:\s*")
TRAILING_COMMAS = re.compile(STRING + r"|,(?=\s*[\]}])")


def mask_comments(text: str) -> str:
    """Preserve offsets so edits can be made against the original JSONC."""

    def mask(match: re.Match) -> str:
        token = match[0]
        if token == "/*":
            raise VscodeProfileError("Unterminated JSONC block comment")
        return token if token.startswith('"') else re.sub(r"[^\r\n]", " ", token)

    return COMMENTS.sub(mask, text)


def strip_trailing_commas(masked: str) -> str:
    return TRAILING_COMMAS.sub(lambda m: " " if m[0] == "," else m[0], masked)


def strip_jsonc(text: str) -> str:
    return strip_trailing_commas(mask_comments(text))


def has_jsonc_comments(text: str) -> bool:
    return any(m[0].startswith("/") for m in COMMENTS.finditer(text))


def parse_jsonc(text: str, label: str, default: Any | None = None) -> Any:
    if not text.strip():
        return default if default is not None else {}
    try:
        return json.loads(strip_jsonc(text))
    except (json.JSONDecodeError, VscodeProfileError) as exc:
        raise VscodeProfileError(f"Invalid JSON/JSONC in {label}: {exc}") from exc


def load_jsonc(path: Path, default: Any | None = None) -> Any:
    if not path.exists():
        if default is not None:
            return default
        raise FileNotFoundError(path)
    return parse_jsonc(path.read_text(encoding="utf-8"), str(path), default)


def atomic_write_bytes(path: Path, content: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = (path.stat().st_mode & 0o777) if path.exists() else None
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode if mode is not None else (existing_mode or 0o600))
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def write_json(path: Path, data: Any) -> None:
    content = (json.dumps(data, indent=JSON_INDENT, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    atomic_write_bytes(path, content)


def backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    backup = path.with_name(f"{path.name}.{now_stamp()}.bak")
    shutil.copy2(path, backup)
    return backup


def merge_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = merge_dict(dict(base[key]), value)
        else:
            base[key] = value
    return base


def merge_settings_data(
    base: dict[str, Any], patch: dict[str, Any], strategy: str
) -> dict[str, Any]:
    if strategy == "deep":
        return merge_dict(dict(base), patch)
    if strategy != "replace":
        raise VscodeProfileError("Use 'replace' or 'deep' for --strategy.")
    return base | patch


def edit_settings(
    text: str, before: dict, after: dict, allow_comment_loss: bool
) -> str:
    """Patch top-level values, leaving unrelated JSONC and whitespace intact."""
    if not text.strip():
        return json.dumps(after, indent=JSON_INDENT, ensure_ascii=False) + "\n"

    masked = mask_comments(text)
    clean = strip_trailing_commas(masked)
    close = clean.rindex("}")
    cursor = clean.index("{") + 1
    newline = "\r\n" if "\r\n" in text else "\n"
    multiline = "\n" in text[cursor:close]
    style = re.search(r'\n([ \t]*)"', text)
    indent = style[1] if style else " " * JSON_INDENT
    decoder = json.JSONDecoder()
    edits = []
    last_key = next(reversed(after), None)
    trailing = masked[:close].rstrip().endswith(",")
    colon = ": "
    separator = ", "

    def encode(value: Any) -> str:
        encoded = json.dumps(
            value, ensure_ascii=False, indent=indent if multiline else None
        )
        return encoded.replace("\n", newline + indent)

    for key, value in before.items():
        member = MEMBER.match(clean, cursor)
        if not member or json.loads(member[1]) != key:
            raise VscodeProfileError("Check settings.json for duplicate keys.")
        start, pos = member.start(1), member.end()
        _, end = decoder.raw_decode(clean, pos)
        comma = masked.find(",", end, close)
        if not multiline:
            colon = ":" if text[pos - 1] == ":" else ": "
            if comma >= 0 and comma + 1 < close:
                separator = ", " if text[comma + 1].isspace() else ","
        if key not in after:
            edits.append((start, end, ""))
        elif json.dumps(value) != json.dumps(after[key]):
            edits.append((pos, end, encode(after[key])))
        needs_comma = key in after and (key != last_key or trailing)
        if comma >= 0 and not needs_comma:
            edits.append((comma, comma + 1, ""))
        elif comma < 0 and needs_comma:
            edits.append((end, end, ","))
        cursor = comma + 1 if comma >= 0 else end
    if masked[cursor:close].strip():
        raise VscodeProfileError("Check settings.json for duplicate keys.")

    added = [
        json.dumps(key, ensure_ascii=False) + colon + encode(value)
        for key, value in after.items()
        if key not in before
    ]
    if added:
        if multiline:
            insert = text.rfind("\n", 0, close) + 1
            if text[insert:close].strip():
                insert = close
            prefix = newline if insert == close and text[close - 1] != "\n" else ""
            block = (
                prefix
                + indent
                + ("," + newline + indent).join(added)
                + ("," if trailing else "")
                + newline
            )
        else:
            insert = close
            prefix = (
                separator[1:]
                if before.keys() & after.keys() and not text[close - 1].isspace()
                else ""
            )
            block = prefix + separator.join(added) + ("," if trailing else "")
        edits.append((insert, insert, block))

    for start, end, replacement in reversed(edits):
        if not allow_comment_loss and has_jsonc_comments(text[start:end]):
            raise VscodeProfileError(
                "This value contains comments. Edit it in VS Code or use --allow-comment-loss."
            )
        text = text[:start] + replacement + text[end:]
    if json.dumps(parse_jsonc(text, "edited settings")) != json.dumps(after):
        raise VscodeProfileError(
            "Could not preserve the settings layout. Edit in VS Code."
        )
    return text


def build_paths(args: argparse.Namespace) -> dict[str, str | bool]:
    user_dir = user_dir_from_args(args)
    profiles_dir = user_dir / "profiles"
    return {
        "variant": args.variant,
        "user_dir": str(user_dir),
        "user_dir_exists": user_dir.exists(),
        "profiles_dir": str(profiles_dir),
        "profiles_dir_exists": profiles_dir.exists(),
        "default_settings": str(user_dir / "settings.json"),
        "default_keybindings": str(user_dir / "keybindings.json"),
        "default_tasks": str(user_dir / "tasks.json"),
        "default_mcp": str(user_dir / "mcp.json"),
        "default_snippets_dir": str(user_dir / "snippets"),
        "global_storage_dir": str(user_dir / "globalStorage"),
        "workspace_storage_dir": str(user_dir / "workspaceStorage"),
    }


def command_paths(args: argparse.Namespace) -> None:
    print_json(build_paths(args))


def read_local_profiles(user_dir: Path) -> dict[str, dict[str, Any]] | None:
    """Read VS Code's registered profiles without changing its internal state."""
    path = user_dir / "globalStorage" / "storage.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        profiles = raw.get("userDataProfiles", [])
        if not isinstance(profiles, list):
            return None
    except (OSError, ValueError, AttributeError):
        return None
    result: dict[str, dict[str, Any]] = {}
    for profile in profiles:
        if not isinstance(profile, dict) or not isinstance(profile.get("name"), str):
            continue
        location = profile.get("location")
        if isinstance(location, dict):
            # Older installations stored a serialized file URI instead of a folder ID.
            if location.get("scheme") != "file" or location.get("authority"):
                continue
            uri_path = location.get("path")
            if not isinstance(uri_path, str):
                continue
            if os.name == "nt" and uri_path.startswith("/"):
                uri_path = uri_path[1:]
            profile_path = Path(uri_path)
            if profile_path.parent.resolve() != (user_dir / "profiles").resolve():
                continue
            location = profile_path.name
        try:
            profile_id = validate_profile_id(location)
        except VscodeProfileError:
            continue
        result[profile_id] = profile
    return result


def read_sync_profiles(user_dir: Path) -> dict[str, dict[str, Any]]:
    sync_path = user_dir / "sync" / "profiles" / "lastSyncprofiles.json"
    if not sync_path.exists():
        return {}
    try:
        raw = load_jsonc(sync_path)
        sync_data = raw.get("syncData", {}) if isinstance(raw, dict) else {}
        content = sync_data.get("content")
        profiles = json.loads(content) if isinstance(content, str) else content
    except (AttributeError, OSError, ValueError, VscodeProfileError):
        return {}
    if not isinstance(profiles, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        profile_id = profile.get("id")
        name = profile.get("name")
        if isinstance(profile_id, str) and isinstance(name, str):
            try:
                validate_profile_id(profile_id)
            except VscodeProfileError:
                continue
            result[profile_id] = profile
    return result


def discover_profiles(user_dir: Path) -> list[dict[str, Any]]:
    profiles_dir = user_dir / "profiles"
    metadata = read_local_profiles(user_dir)
    metadata_source = "local-state"
    if metadata is None:
        metadata = read_sync_profiles(user_dir)
        metadata_source = "settings-sync"
    names = {profile_id: item["name"] for profile_id, item in metadata.items()}
    profile_ids: set[str] = set(metadata)
    if profiles_dir.exists():
        profile_ids.update(
            path.name
            for path in profiles_dir.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )

    profiles: list[dict[str, Any]] = []
    for profile_id in sorted(
        profile_ids, key=lambda value: (names.get(value) or value).lower()
    ):
        profile_dir = profiles_dir / profile_id
        flags = metadata.get(profile_id, {}).get("useDefaultFlags", {})
        flags = flags if isinstance(flags, dict) else {}
        flags = {key: True for key, value in flags.items() if value is True}
        profile = {
            "id": profile_id,
            "name": names.get(profile_id),
            "source": metadata_source if profile_id in metadata else "profiles-dir",
            "profileDir": str(profile_dir),
            "profileDirExists": profile_dir.exists(),
            "useDefaultFlags": flags,
            "sharedWithDefault": sorted(flags),
        }
        for category, filename, path_key, exists_key in (
            ("settings", "settings.json", "settingsFile", "hasSettings"),
            ("keybindings", "keybindings.json", "keybindingsFile", "hasKeybindings"),
            ("tasks", "tasks.json", "tasksFile", "hasTasks"),
            ("mcp", "mcp.json", "mcpFile", "hasMcp"),
            ("snippets", "snippets", "snippetsDir", "hasSnippets"),
        ):
            path = (user_dir if flags.get(category) else profile_dir) / filename
            profile[path_key] = str(path)
            profile[exists_key] = path.exists()
        profiles.append(profile)
    return profiles


def command_list_profiles(args: argparse.Namespace) -> None:
    user_dir = user_dir_from_args(args)
    print_json({"userDir": str(user_dir), "profiles": discover_profiles(user_dir)})


def default_profile_info(user_dir: Path) -> dict[str, Any]:
    return {
        "id": None,
        "name": "Default",
        "source": "default",
        "useDefaultFlags": {},
        "sharedWithDefault": [],
        "profileDir": str(user_dir),
        "profileDirExists": user_dir.exists(),
        "settingsFile": str(user_dir / "settings.json"),
        "keybindingsFile": str(user_dir / "keybindings.json"),
        "tasksFile": str(user_dir / "tasks.json"),
        "mcpFile": str(user_dir / "mcp.json"),
        "snippetsDir": str(user_dir / "snippets"),
        "hasSettings": (user_dir / "settings.json").exists(),
        "hasKeybindings": (user_dir / "keybindings.json").exists(),
        "hasTasks": (user_dir / "tasks.json").exists(),
        "hasMcp": (user_dir / "mcp.json").exists(),
        "hasSnippets": (user_dir / "snippets").exists(),
    }


def resolve_profile_reference(
    user_dir: Path, reference: str
) -> tuple[dict[str, Any], str]:
    """Resolve a profile display name first, with an exact ID as fallback."""
    if not reference.strip():
        raise VscodeProfileError("Profile name must not be empty")
    if reference.casefold() == "default":
        return default_profile_info(user_dir), "default"

    profiles = discover_profiles(user_dir)
    exact_names = [item for item in profiles if item.get("name") == reference]
    if len(exact_names) == 1:
        return exact_names[0], "name"
    if len(exact_names) > 1:
        raise VscodeProfileError(f"Profile name is ambiguous: {reference!r}")

    folded_names = [
        item
        for item in profiles
        if isinstance(item.get("name"), str)
        and item["name"].casefold() == reference.casefold()
    ]
    if len(folded_names) == 1:
        return folded_names[0], "name-case-insensitive"
    if len(folded_names) > 1:
        raise VscodeProfileError(f"Profile name is ambiguous: {reference!r}")

    id_matches = [item for item in profiles if item["id"] == reference]
    if len(id_matches) == 1:
        return id_matches[0], "id"

    known = [item["name"] or item["id"] for item in profiles]
    suffix = f" Known profiles: {', '.join(known)}" if known else ""
    raise VscodeProfileError(f"Profile not found: {reference!r}.{suffix}")


def require_profile_dir(profile: dict[str, Any], user_dir: Path) -> Path:
    profile_dir = ensure_within(
        Path(profile["profileDir"]), user_dir, "profile directory"
    )
    if not profile.get("profileDirExists"):
        raise VscodeProfileError(
            f"Profile files do not exist locally for {profile.get('name') or profile.get('id')!r}"
        )
    return profile_dir


ALL_PROFILES = "workbench.settings.applyToAllProfiles"


def shared_settings(user_dir: Path) -> list[str]:
    path = ensure_within(user_dir / "settings.json", user_dir, "Default settings")
    settings = load_jsonc(path, default={})
    keys = settings.get(ALL_PROFILES, []) if isinstance(settings, dict) else None
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise VscodeProfileError(f"Check {ALL_PROFILES} in Default settings.")
    return keys


def inspect_profile(args: argparse.Namespace, user_dir: Path):
    profile, matched_by = resolve_profile_reference(user_dir, args.profile)
    profile["sharedSettings"] = shared_settings(user_dir)
    name = profile["name"]
    issue = cli_context_issue(args)
    if not name or issue:
        extensions = {
            "profile": name,
            "extensions": [],
            "error": issue or "No verified display name for this profile ID.",
        }
    else:
        extensions = extension_snapshot_for_profile(
            code_bin_for_variant(args.variant, args.code_bin),
            None if matched_by == "default" else name,
            code_context_args(args),
        )
    return profile, matched_by, extensions


def command_show_profile(args: argparse.Namespace) -> None:
    user_dir = user_dir_from_args(args)
    profile, matched_by, extensions = inspect_profile(args, user_dir)
    print_json(
        {
            "userDir": str(user_dir),
            "matchedBy": matched_by,
            "profile": profile,
            "extensionContext": extensions,
        }
    )


@dataclass(frozen=True)
class BackupItem:
    source: Path
    archive_name: str


SAFE_PROFILE_FILES = ("settings.json", "keybindings.json", "tasks.json", "mcp.json")
BACKUP_MANIFEST_NAME = "backup-manifest.json"
EXTENSIONS_SNAPSHOT_NAME = "extensions-snapshot.json"


def collect_profile_backup_items(
    user_dir: Path, profile_id: str | None
) -> list[BackupItem]:
    folder = user_dir
    if profile_id:
        folder = user_dir / "profiles" / validate_profile_id(profile_id)
        ensure_within(folder, user_dir, "profile directory")
    files = [folder / name for name in SAFE_PROFILE_FILES]
    snippets = folder / "snippets"
    if not snippets.is_symlink():
        files.extend(sorted(snippets.rglob("*")))
    return [
        BackupItem(path, path.relative_to(user_dir).as_posix())
        for path in files
        if path.is_file() and not path.is_symlink()
    ]


def collect_backup_items(
    user_dir: Path, profile_id: str | None, default_only: bool = False
) -> list[BackupItem]:
    if profile_id:
        return collect_profile_backup_items(user_dir, profile_id)
    items = collect_profile_backup_items(user_dir, None)
    if default_only:
        return items
    profiles_dir = user_dir / "profiles"
    if profiles_dir.exists():
        for profile_dir in sorted(profiles_dir.iterdir()):
            if (
                profile_dir.is_dir()
                and not profile_dir.is_symlink()
                and not profile_dir.name.startswith(".")
            ):
                items.extend(collect_profile_backup_items(user_dir, profile_dir.name))
    return items


def extension_snapshot_for_profile(
    code_bin: str,
    profile: str | None,
    context_args: list[str],
    show_versions: bool = True,
) -> dict[str, Any]:
    cmd = [code_bin, "--list-extensions", *context_args]
    if show_versions:
        cmd.append("--show-versions")
    if profile:
        cmd += ["--profile", profile]
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    except OSError as exc:
        return {
            "profile": profile,
            "returncode": None,
            "extensions": [],
            "error": str(exc),
        }
    return {
        "profile": profile,
        "returncode": proc.returncode,
        "extensions": [
            line.strip() for line in proc.stdout.splitlines() if line.strip()
        ],
        "stderr": proc.stderr.strip() or None,
    }


def collect_extension_snapshots(
    args: argparse.Namespace,
    user_dir: Path,
    profile_id: str | None,
    profile_name: str | None,
    default_only: bool = False,
) -> list[dict[str, Any]]:
    if getattr(args, "skip_extensions", False):
        return []
    context_issue = cli_context_issue(args)
    if context_issue:
        return [
            {
                "profile": profile_name,
                "returncode": None,
                "extensions": [],
                "error": f"Extension snapshot skipped: {context_issue}",
            }
        ]
    code_bin = code_bin_for_variant(args.variant, getattr(args, "code_bin", None))
    context = code_context_args(args)
    if profile_id:
        name = profile_name or next(
            (p["name"] for p in discover_profiles(user_dir) if p["id"] == profile_id),
            None,
        )
        names = [name] if name else []
    else:
        names = [None]
        if not default_only:
            names.extend(
                p["name"]
                for p in discover_profiles(user_dir)
                if p["name"] and p["profileDirExists"]
            )
    return [extension_snapshot_for_profile(code_bin, name, context) for name in names]


def create_backup_archive(
    args: argparse.Namespace,
    user_dir: Path,
    out_dir: Path,
    profile_id: str | None = None,
    profile_name: str | None = None,
    default_only: bool = False,
    reason: str = "manual",
) -> tuple[Path, dict[str, Any]]:
    if profile_id and default_only:
        raise VscodeProfileError(
            "A backup cannot target a named and Default Profile together"
        )
    if profile_id:
        profile_id = validate_profile_id(profile_id)
    items = collect_backup_items(user_dir, profile_id, default_only=default_only)
    extension_snapshots = collect_extension_snapshots(
        args, user_dir, profile_id, profile_name, default_only=default_only
    )
    if not items and not extension_snapshots:
        raise VscodeProfileError(f"Nothing found to back up under {user_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    if profile_id:
        label = f"{args.variant}-profile-{profile_id}"
        scope = "profile"
    elif default_only:
        label = f"{args.variant}-default-profile"
        scope = "default-profile"
    else:
        label = f"{args.variant}-user-config"
        scope = "user-config"
    zip_path = out_dir / f"{label}-{now_stamp()}.zip"
    manifest = {
        "formatVersion": 1,
        "createdAt": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "variant": args.variant,
        "scope": scope,
        "profileId": profile_id,
        "profile": profile_name,
        "reason": reason,
        "userDir": str(user_dir),
        "files": [item.archive_name for item in items],
        "sharedWithDefault": (
            next(
                (
                    p["sharedWithDefault"]
                    for p in discover_profiles(user_dir)
                    if p["id"] == profile_id
                ),
                [],
            )
            if profile_id
            else []
        ),
        "extensionsSnapshot": EXTENSIONS_SNAPSHOT_NAME if extension_snapshots else None,
        "restoreNote": "Restores archived files only, not profile registration, inheritance, or extensions. Back up Default separately before changing shared resources.",
    }
    if zip_path.exists():
        raise VscodeProfileError(f"Backup destination already exists: {zip_path}")
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{zip_path.name}.", suffix=".tmp", dir=out_dir
    )
    temp_path = Path(temp_name)
    try:
        os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "w+b") as archive_handle:
            with zipfile.ZipFile(
                archive_handle, "w", compression=zipfile.ZIP_DEFLATED
            ) as zf:
                for item in items:
                    zf.write(item.source, arcname=item.archive_name)
                zf.writestr(
                    BACKUP_MANIFEST_NAME,
                    json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                )
                if extension_snapshots:
                    zf.writestr(
                        EXTENSIONS_SNAPSHOT_NAME,
                        json.dumps(extension_snapshots, indent=2, ensure_ascii=False)
                        + "\n",
                    )
            archive_handle.flush()
            os.fsync(archive_handle.fileno())
        os.replace(temp_path, zip_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return zip_path, manifest


def command_backup(args: argparse.Namespace) -> None:
    user_dir = user_dir_from_args(args)
    profile_id: str | None = None
    profile_name: str | None = None
    matched_by: str | None = None
    default_only = False
    if args.profile:
        profile, matched_by = resolve_profile_reference(user_dir, args.profile)
        require_profile_dir(profile, user_dir)
        default_only = matched_by == "default"
        profile_id = profile["id"]
        profile_name = profile["name"]
    out_dir = expand_path(args.out or (Path.home() / "Desktop" / BACKUP_DIR_NAME))
    zip_path, manifest = create_backup_archive(
        args,
        user_dir,
        out_dir,
        profile_id=profile_id,
        profile_name=profile_name,
        default_only=default_only,
    )
    print_json({"backup": str(zip_path), "matchedBy": matched_by, "manifest": manifest})


def command_validate(args: argparse.Namespace) -> None:
    path = expand_path(args.file)
    value = load_jsonc(path)
    print_json({"file": str(path), "valid": True, "type": type(value).__name__})


def settings_target(args: argparse.Namespace, keys: set[str]) -> tuple[Path, str]:
    user_dir = user_dir_from_args(args)
    if args.profile is not None:
        profile, matched_by = resolve_profile_reference(user_dir, args.profile)
        require_profile_dir(profile, user_dir)
    else:
        # Only accept the two supported layouts, before following any links.
        path = Path(os.path.expandvars(args.file)).expanduser().absolute()
        named = path.parent.parent.name == "profiles"
        root = path.parent.parent.parent if named else path.parent
        if path.name != "settings.json" or root.resolve() != user_dir.resolve():
            raise VscodeProfileError(
                "Target escapes the allowed Default or profile settings.json paths."
            )
        ensure_within(path, root, "settings file")
        profile = default_profile_info(user_dir)
        if named:
            profile = next(
                (p for p in discover_profiles(user_dir) if p["id"] == path.parent.name),
                None,
            )
            if not profile:
                raise VscodeProfileError("Unknown profile settings directory.")
        matched_by = "file"

    default = user_dir / "settings.json"
    target = Path(profile["settingsFile"])
    if profile["id"]:
        shared = (
            keys
            if "settings" in profile["sharedWithDefault"]
            else keys.intersection([ALL_PROFILES, *shared_settings(user_dir)])
        )
        if shared and shared != keys:
            raise VscodeProfileError(
                "Use separate edits for profile settings and shared Default keys: "
                + ", ".join(sorted(shared))
            )
        if shared:
            if not getattr(args, "allow_shared_settings", False):
                raise VscodeProfileError(
                    "This profile uses Default settings for "
                    + ", ".join(sorted(shared))
                    + ". Make them independent in VS Code or use --allow-shared-settings to change Default."
                )
            target = default
    return ensure_within(target, user_dir, "settings file"), matched_by


def command_merge_settings(args: argparse.Namespace) -> None:
    updates = json.loads(args.set_json) if args.set_json else {}
    if not isinstance(updates, dict):
        raise VscodeProfileError("--set-json must be a JSON object")
    removals = args.remove_key or []
    path, matched_by = settings_target(args, set(updates).union(removals))
    original = path.read_bytes().decode("utf-8") if path.exists() else ""
    current = parse_jsonc(original, str(path))
    if not isinstance(current, dict):
        raise VscodeProfileError(f"Expected a settings object in {path}")
    strategy = getattr(args, "strategy", "replace")
    updated = merge_settings_data(current, updates, strategy)
    for key in removals:
        updated.pop(key, None)

    changed = json.dumps(current) != json.dumps(updated)
    allow_loss = getattr(args, "allow_comment_loss", False)
    edited = (
        edit_settings(original, current, updated, allow_loss) if changed else original
    )
    if getattr(args, "dry_run", False):
        print(
            "".join(
                difflib.unified_diff(
                    original.splitlines(True),
                    edited.splitlines(True),
                    fromfile=str(path),
                    tofile=f"{path} (planned)",
                )
            ),
            end="",
        )
        return
    backup = None
    if changed:
        backup = backup_file(path)
        atomic_write_bytes(path, edited.encode("utf-8"))
        load_jsonc(path)
    print_json(
        {
            "file": str(path),
            "profile": args.profile,
            "matchedBy": matched_by,
            "changed": changed,
            "backup": str(backup) if backup else None,
            "set": list(updates),
            "removed": removals,
            "strategy": strategy,
            "commentLossAllowed": allow_loss,
        }
    )


def unverified_extension(
    action: str, requested: list[str | None], installed: list[str]
) -> str | None:
    """Return the first requested ID or pinned version missing its expected outcome."""
    versions = {line.casefold() for line in installed}
    ids = {line.partition("@")[0] for line in versions}
    for ext in requested:
        # Bulk updates and VSIX paths have no requested ID to compare.
        if not ext or ext.lower().endswith(".vsix"):
            continue
        name, _, version = ext.casefold().partition("@")
        if action == "uninstall-extensions":
            verified = name not in ids
        elif version and version != "prerelease":
            verified = ext.casefold() in versions
        else:
            verified = name in ids
        if not verified:
            return ext
    return None


def command_extensions(args: argparse.Namespace) -> int:
    require_cli_context(args)
    profile, _ = resolve_profile_reference(
        user_dir_from_args(args),
        args.profile,
    )
    name = profile["name"]
    if not name:
        raise VscodeProfileError("No verified display name for this profile ID.")
    listing = args.command == "list-extensions"
    if not listing and "extensions" in profile["sharedWithDefault"]:
        raise VscodeProfileError(
            "This profile shares extensions with Default. Make extensions independent "
            "in VS Code or target Default explicitly to change all sharing profiles."
        )
    code_bin = code_bin_for_variant(args.variant, args.code_bin)
    context = code_context_args(args)
    target = name if profile["id"] else None
    report: dict[str, Any] = {"profile": name}
    results = []
    if not listing:
        report["results"] = results
        for ext in args.extensions:
            command = [code_bin, *context, args.operation]
            if ext is not None:
                command.append(ext)
            if target:
                command += ["--profile", target]
            if args.force:
                command.append("--force")
            proc = subprocess.run(command, text=True, capture_output=True, check=False)
            results.append(
                {
                    "extension": ext,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
            )
            if proc.returncode and not args.continue_on_error:
                break

    succeeded = [r["extension"] for r in results if not r["returncode"]]
    if listing or succeeded:
        snapshot = extension_snapshot_for_profile(
            code_bin, target, context, not listing or args.show_versions
        )
        if snapshot["returncode"] != 0:
            report["error"] = (
                snapshot.get("error")
                or snapshot.get("stderr")
                or "Could not list extensions."
            )
        else:
            report["extensions"] = snapshot["extensions"]
            mismatch = unverified_extension(
                args.command, succeeded, snapshot["extensions"]
            )
            if mismatch:
                report["error"] = (
                    f"Installed extensions do not match the request for {mismatch}."
                )
    print_json(report)
    return int("error" in report or len(succeeded) != len(results))


def snapshot_profile_files(
    profile: dict[str, Any], include_mcp: bool = False
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for filename, path_key in (
        ("settings.json", "settingsFile"),
        ("keybindings.json", "keybindingsFile"),
        ("tasks.json", "tasksFile"),
    ):
        path = Path(profile[path_key])
        if path.exists():
            result[filename] = load_jsonc(path)
    snippets_dir = Path(profile["snippetsDir"])
    if snippets_dir.exists():
        result["snippets"] = {
            child.name: load_jsonc(child)
            for child in sorted(snippets_dir.iterdir())
            if child.is_file() and not child.is_symlink()
        }
    mcp_path = Path(profile["mcpFile"])
    if mcp_path.exists():
        result["mcp.json"] = (
            load_jsonc(mcp_path)
            if include_mcp
            else "omitted; pass --include-mcp to include potentially sensitive configuration"
        )
    return result


@dataclass
class FileState:
    path: Path
    existed: bool
    content: bytes | None
    mode: int | None


def restore_file_states(states: list[FileState]) -> list[str]:
    errors: list[str] = []
    for state in reversed(states):
        try:
            if state.existed and state.content is not None:
                atomic_write_bytes(state.path, state.content, state.mode)
            elif state.path.exists():
                state.path.unlink()
        except OSError as exc:
            errors.append(f"{state.path}: {exc}")
    return errors


def command_snapshot(args: argparse.Namespace) -> None:
    user_dir = user_dir_from_args(args)
    snapshot: dict[str, Any] = {
        "createdAt": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "variant": args.variant,
        "profile": args.profile,
        "userDir": str(user_dir),
    }
    if args.profile:
        profile, matched_by, extensions = inspect_profile(args, user_dir)
        require_profile_dir(profile, user_dir)
        files = snapshot_profile_files(profile, include_mcp=args.include_mcp)
        if (
            profile["id"]
            and profile["sharedSettings"]
            and "settings" not in profile["sharedWithDefault"]
        ):
            default = load_jsonc(user_dir / "settings.json")
            settings = files.setdefault("settings.json", {})
            for key in profile["sharedSettings"]:
                if key in default:
                    settings[key] = default[key]
                else:
                    settings.pop(key, None)
        snapshot.update(
            matchedBy=matched_by,
            resolvedProfile=profile,
            extensionSnapshot=extensions,
            profileFiles=files,
        )
    elif args.include_default_settings:
        snapshot["defaultSettings"] = load_jsonc(user_dir / "settings.json", default={})
    if args.out:
        out = expand_path(args.out)
        write_json(out, snapshot)
        print(out)
    else:
        print_json(snapshot)


def command_open_profile(args: argparse.Namespace) -> None:
    require_cli_context(args)
    workspace = expand_path(args.workspace) if args.workspace else None
    cmd = [code_bin_for_variant(args.variant, args.code_bin)]
    if workspace:
        cmd.append(str(workspace))
    cmd += [*code_context_args(args), "--profile", args.profile]
    if args.dry_run:
        print_json(
            {
                "dryRun": True,
                "profile": args.profile,
                "workspace": str(workspace) if workspace else None,
                "command": cmd,
            }
        )
        return
    if workspace and not workspace.exists():
        raise VscodeProfileError(f"Workspace path does not exist: {workspace}")
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise VscodeProfileError(
            proc.stderr.strip() or f"Command failed: {' '.join(cmd)}"
        )
    print_json(
        {
            "opened": True,
            "profile": args.profile,
            "workspace": str(workspace) if workspace else None,
        }
    )


def command_doctor(args: argparse.Namespace) -> None:
    code_bin = code_bin_for_variant(args.variant, args.code_bin)
    resolved_bin = (
        shutil.which(code_bin) if not Path(code_bin).is_absolute() else code_bin
    )
    user_dir = user_dir_from_args(args)
    report: dict[str, Any] = {
        "ok": bool(resolved_bin),
        "platform": platform.system(),
        "python": platform.python_version(),
        "variant": args.variant,
        "codeBin": code_bin,
        "resolvedCodeBin": resolved_bin,
        "userDir": str(user_dir),
        "userDirExists": user_dir.exists(),
        "profileCount": len(discover_profiles(user_dir)),
        "userDataDir": (
            str(expand_path(args.user_data_dir)) if args.user_data_dir else None
        ),
        "cliContext": code_context_args(args),
        "cliContextWarning": cli_context_issue(args),
    }
    if resolved_bin:
        proc = subprocess.run(
            [str(resolved_bin), "--version", *code_context_args(args)],
            text=True,
            capture_output=True,
            check=False,
        )
        report["cliReturnCode"] = proc.returncode
        report["cliVersion"] = (
            proc.stdout.splitlines()[0] if proc.stdout.splitlines() else None
        )
        report["cliStderr"] = proc.stderr.strip() or None
        report["ok"] = report["ok"] and proc.returncode == 0
    print_json(report)
    if not report["ok"]:
        raise SystemExit(1)


def read_backup_manifest(zf: zipfile.ZipFile) -> dict[str, Any]:
    manifest_infos = [
        info for info in zf.infolist() if info.filename == BACKUP_MANIFEST_NAME
    ]
    if len(manifest_infos) != 1:
        raise VscodeProfileError(
            "Archive must contain exactly one backup-manifest.json"
        )
    if manifest_infos[0].file_size > 1024 * 1024:
        raise VscodeProfileError("Backup manifest exceeds the 1 MiB safe limit")
    try:
        manifest = json.loads(zf.read(manifest_infos[0]))
    except json.JSONDecodeError as exc:
        raise VscodeProfileError(f"Invalid backup manifest: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("formatVersion") != 1:
        raise VscodeProfileError("Unsupported backup archive format")
    return manifest


def validate_restore_member_name(name: str, scope: str, profile_id: str | None) -> None:
    if (
        name in {BACKUP_MANIFEST_NAME, EXTENSIONS_SNAPSHOT_NAME}
        or name.startswith("/")
        or "\\" in name
    ):
        raise VscodeProfileError(f"Unsafe archive member: {name}")
    parts = name.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise VscodeProfileError(f"Unsafe archive member: {name}")

    def valid_profile_tail(tail: list[str]) -> bool:
        return (len(tail) == 1 and tail[0] in SAFE_PROFILE_FILES) or (
            len(tail) >= 2 and tail[0] == "snippets"
        )

    if scope not in {"profile", "default-profile", "user-config"}:
        raise VscodeProfileError(f"Unsupported backup scope: {scope}")
    if parts[0] == "profiles" and len(parts) >= 3 and scope != "default-profile":
        validate_profile_id(parts[1])
        if (scope == "user-config" or parts[1] == profile_id) and valid_profile_tail(
            parts[2:]
        ):
            return
    elif scope != "profile" and valid_profile_tail(parts):
        return
    raise VscodeProfileError(f"Unexpected {scope} backup member: {name}")


def restore_members(
    zf: zipfile.ZipFile, manifest: dict[str, Any], user_dir: Path
) -> list[tuple[zipfile.ZipInfo, Path]]:
    declared = manifest.get("files")
    if not isinstance(declared, list) or not all(
        isinstance(name, str) for name in declared
    ):
        raise VscodeProfileError("Backup manifest has an invalid files list")
    scope = manifest.get("scope")
    profile_id = manifest.get("profileId")
    if scope == "profile":
        profile_id = validate_profile_id(profile_id)
    elif scope not in {"default-profile", "user-config"}:
        raise VscodeProfileError(f"Unsupported backup scope: {scope}")
    if len(set(declared)) != len(declared):
        raise VscodeProfileError("Backup manifest contains duplicate file entries")
    archive_names = [info.filename for info in zf.infolist()]
    if len(set(archive_names)) != len(archive_names):
        raise VscodeProfileError("Backup archive contains duplicate member names")
    members: list[tuple[zipfile.ZipInfo, Path]] = []
    targets: set[Path] = set()
    total_size = 0
    for name in declared:
        validate_restore_member_name(name, scope, profile_id)
        try:
            info = zf.getinfo(name)
        except KeyError as exc:
            raise VscodeProfileError(
                f"Backup archive is missing declared member: {name}"
            ) from exc
        if info.is_dir():
            raise VscodeProfileError(f"Directory members are not allowed: {name}")
        if info.file_size > 20 * 1024 * 1024:
            raise VscodeProfileError(f"Archive member is unexpectedly large: {name}")
        total_size += info.file_size
        if total_size > 100 * 1024 * 1024:
            raise VscodeProfileError(
                "Backup archive exceeds the 100 MiB safe restore limit"
            )
        member_mode = (info.external_attr >> 16) & 0o170000
        if member_mode == stat.S_IFLNK:
            raise VscodeProfileError(f"Symlink members are not allowed: {name}")
        target = ensure_within(user_dir / Path(name), user_dir, "archive member")
        if target in targets:
            raise VscodeProfileError(
                f"Multiple archive members resolve to the same target: {target}"
            )
        targets.add(target)
        members.append((info, target))
    return members


def command_restore(args: argparse.Namespace) -> None:
    archive = expand_path(args.archive)
    if not archive.is_file():
        raise VscodeProfileError(f"Backup archive does not exist: {archive}")
    user_dir = user_dir_from_args(args)
    with zipfile.ZipFile(archive, "r") as zf:
        manifest = read_backup_manifest(zf)
        if manifest.get("variant") != args.variant and not args.allow_variant_mismatch:
            raise VscodeProfileError(
                f"Archive variant is {manifest.get('variant')!r}, but target variant is {args.variant!r}; use the matching --variant or --allow-variant-mismatch"
            )
        if (
            manifest.get("scope") == "profile"
            and manifest.get("profile")
            and not args.allow_profile_mismatch
        ):
            current = next(
                (
                    item
                    for item in discover_profiles(user_dir)
                    if item["id"] == manifest.get("profileId")
                ),
                None,
            )
            if (
                current
                and current.get("name")
                and current["name"] != manifest["profile"]
            ):
                raise VscodeProfileError(
                    f"Profile identity mismatch: archive is {manifest['profile']!r}, current ID is {current['name']!r}"
                )
        members = restore_members(zf, manifest, user_dir)
        # Read and validate every payload before a backup or any file changes.
        payloads = [(target, zf.read(info)) for info, target in members]
        for target, content in payloads:
            if target.suffix in {".json", ".jsonc", ".code-snippets"}:
                parse_jsonc(content.decode("utf-8"), str(target))
        plan = {
            "archive": str(archive),
            "targetUserDir": str(user_dir),
            "scope": manifest.get("scope"),
            "profileId": manifest.get("profileId"),
            "files": [str(target) for _, target in members],
            "extensionsRestored": False,
            "warning": "Close VS Code before confirming a multi-file restore. Extensions are not reconciled automatically.",
        }
        if not args.confirm:
            print_json({"dryRun": True, **plan})
            return
        recovery_path: Path | None = None
        backup_profile_id = (
            manifest.get("profileId") if manifest.get("scope") == "profile" else None
        )
        default_only = manifest.get("scope") == "default-profile"
        if collect_backup_items(user_dir, backup_profile_id, default_only=default_only):
            recovery_path, _ = create_backup_archive(
                args,
                user_dir,
                expand_path(
                    args.backup_dir or (Path.home() / "Desktop" / BACKUP_DIR_NAME)
                ),
                profile_id=backup_profile_id,
                profile_name=manifest.get("profile"),
                default_only=default_only,
                reason="pre-restore",
            )
        states = [
            FileState(
                target,
                target.exists(),
                target.read_bytes() if target.exists() else None,
                (target.stat().st_mode & 0o777) if target.exists() else None,
            )
            for _, target in members
        ]
        try:
            for target, content in payloads:
                atomic_write_bytes(target, content, 0o600)
        except Exception as exc:
            rollback_errors = restore_file_states(states)
            raise VscodeProfileError(
                f"Restore failed; rollback attempted: {exc}; rollback errors: {rollback_errors}"
            ) from exc
    print_json(
        {
            "restored": True,
            **plan,
            "recoveryArchive": str(recovery_path) if recovery_path else None,
        }
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect and safely maintain VS Code profiles by display name.",
    )
    parser.add_argument(
        "--variant",
        default=DEFAULT_VARIANT,
        choices=["code", "insiders", "codium", "custom"],
        help="VS Code variant",
    )
    parser.add_argument("--user-dir", help="Override the exact VS Code User directory")
    parser.add_argument(
        "--user-data-dir",
        help="Use an isolated VS Code --user-data-dir; its User child stores profile files",
    )
    parser.add_argument(
        "--extensions-dir",
        help="VS Code extension storage (defaults to <user-data-dir>/extensions for isolated instances)",
    )
    parser.add_argument("--code-bin", help="Override VS Code CLI binary/path")

    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("paths", help="Show likely VS Code User/profile paths")
    p.set_defaults(func=command_paths)

    p = sub.add_parser(
        "list-profiles", help="List known profile names, IDs, and configuration paths"
    )
    p.set_defaults(func=command_list_profiles)

    p = sub.add_parser(
        "show-profile",
        help="Resolve one profile name and show its files and extension context",
    )
    p.add_argument("--profile", required=True)
    p.set_defaults(func=command_show_profile)

    p = sub.add_parser(
        "doctor",
        help="Check Python, VS Code CLI, paths, and profile discovery without changing state",
    )
    p.set_defaults(func=command_doctor)

    p = sub.add_parser(
        "open-profile",
        help="Create or open a profile through the official VS Code CLI",
    )
    p.add_argument("--profile", required=True)
    p.add_argument("--workspace")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=command_open_profile)

    p = sub.add_parser(
        "backup", help="Create a timestamped zip backup of profile configuration"
    )
    p.add_argument(
        "--profile",
        help="Profile display name; omit to back up Default and all named profiles",
    )
    p.add_argument(
        "--skip-extensions",
        action="store_true",
        help="Do not call the VS Code CLI to snapshot extensions",
    )
    p.add_argument("--out", help="Output directory")
    p.set_defaults(func=command_backup)

    p = sub.add_parser(
        "restore",
        help="Preview or restore safe profile files from a helper-created backup",
    )
    p.add_argument("--archive", required=True)
    p.add_argument(
        "--confirm",
        action="store_true",
        help="Apply the restore; otherwise only print the plan",
    )
    p.add_argument(
        "--backup-dir", help="Directory for the automatic pre-restore recovery archive"
    )
    p.add_argument("--allow-variant-mismatch", action="store_true")
    p.add_argument("--allow-profile-mismatch", action="store_true")
    p.set_defaults(func=command_restore)

    p = sub.add_parser("validate", help="Validate a JSON/JSONC file")
    p.add_argument("--file", required=True)
    p.set_defaults(func=command_validate)

    p = sub.add_parser(
        "merge-settings", help="Safely merge top-level settings into a named profile"
    )
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--profile", help="Profile display name or exact ID fallback")
    target.add_argument(
        "--file", help="Exact settings.json path inside the selected User directory"
    )
    p.add_argument("--set-json", help="JSON object of settings to merge")
    p.add_argument(
        "--remove-key",
        action="append",
        help="Top-level setting key to remove; can be repeated",
    )
    p.add_argument(
        "--strategy",
        choices=["replace", "deep"],
        default="replace",
        help="Replace object-valued settings or deep-merge them",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="Print a diff without writing"
    )
    p.add_argument(
        "--allow-comment-loss",
        action="store_true",
        help="Allow discarding comments inside values being replaced or removed",
    )
    p.add_argument(
        "--allow-shared-settings",
        action="store_true",
        help="Change Default settings used by this profile and other sharing profiles",
    )
    p.set_defaults(func=command_merge_settings)

    for action, help_text in (
        ("list", "List installed extensions"),
        ("install", "Install extensions or update selected IDs with --force"),
        ("uninstall", "Uninstall extensions"),
        ("update", "Update all installed extensions in the selected profile"),
    ):
        p = sub.add_parser(f"{action}-extensions", help=help_text)
        p.add_argument(
            "--profile",
            required=action == "update",
            default="Default",
            help="Profile display name",
        )
        p.set_defaults(
            func=command_extensions,
            operation=f"--{action}-extension",
            force=False,
            continue_on_error=False,
        )
        if action == "list":
            p.add_argument("--show-versions", action="store_true")
        elif action == "update":
            p.set_defaults(operation="--update-extensions", extensions=[None])
        else:
            p.add_argument("--extensions", nargs="+", required=True)
            p.add_argument("--continue-on-error", action="store_true")
            if action == "install":
                p.add_argument(
                    "--force",
                    action="store_true",
                    help="Update existing extension IDs to the latest version",
                )

    p = sub.add_parser(
        "snapshot", help="Create a JSON snapshot of one profile's files and extensions"
    )
    p.add_argument("--profile")
    p.add_argument(
        "--include-default-settings",
        action="store_true",
        help="Include Default settings when no --profile is supplied",
    )
    p.add_argument(
        "--include-mcp",
        action="store_true",
        help="Include potentially sensitive mcp.json content",
    )
    p.add_argument("--out")
    p.set_defaults(func=command_snapshot)

    return parser


def normalize_global_args(argv: list[str]) -> list[str]:
    """Allow global options before or after the subcommand."""
    globals_with_values = {
        "--variant",
        "--user-dir",
        "--user-data-dir",
        "--extensions-dir",
        "--code-bin",
    }
    front: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        item = argv[i]
        if any(item.startswith(opt + "=") for opt in globals_with_values):
            front.append(item)
            i += 1
        elif item in globals_with_values and i + 1 < len(argv):
            front.extend([item, argv[i + 1]])
            i += 2
        else:
            rest.append(item)
            i += 1
    return front + rest


def main() -> int:
    parser = build_parser()
    args = parser.parse_args(normalize_global_args(sys.argv[1:]))
    try:
        return args.func(args) or 0
    except Exception as exc:  # noqa: BLE001 - CLI tool should print friendly errors
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
