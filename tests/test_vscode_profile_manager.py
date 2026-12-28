from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (
    ROOT
    / "skills"
    / "vscode-profiles-manager"
    / "scripts"
    / "vscode_profile_manager.py"
)
module_spec = importlib.util.spec_from_file_location("vscode_profile_manager", SCRIPT)
vpm = importlib.util.module_from_spec(module_spec)
assert module_spec.loader is not None
sys.modules[module_spec.name] = vpm
module_spec.loader.exec_module(vpm)


def base_args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "variant": "code",
        "user_dir": None,
        "user_data_dir": None,
        "code_bin": "code",
        "profile": None,
        "skip_extensions": True,
        "out": None,
        "backup_dir": None,
        "allow_comment_loss": False,
        "include_mcp": False,
        "include_default_settings": False,
        "force": False,
        "dry_run": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def write_profile_names(user_dir: Path, profiles: list[dict[str, str]]) -> None:
    sync_file = user_dir / "sync" / "profiles" / "lastSyncprofiles.json"
    sync_file.parent.mkdir(parents=True, exist_ok=True)
    sync_file.write_text(
        json.dumps({"syncData": {"content": json.dumps(profiles)}}),
        encoding="utf-8",
    )


def write_local_profiles(user_dir: Path, profiles: list[dict]) -> Path:
    path = user_dir / "globalStorage" / "storage.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"userDataProfiles": profiles}), encoding="utf-8")
    return path


class JsoncTests(unittest.TestCase):
    def test_invalid_jsonc_comments_are_rejected(self) -> None:
        for text in ('{"value":1/*comment*/2}', '{"value":1}/*unterminated'):
            with self.subTest(text=text), self.assertRaises(vpm.VscodeProfileError):
                vpm.parse_jsonc(text, "settings.json")
        self.assertEqual(
            vpm.parse_jsonc('{/* valid */"value":1,}', "settings.json"), {"value": 1}
        )

    def test_strip_jsonc_preserves_comment_markers_and_commas_inside_strings(
        self,
    ) -> None:
        parsed = json.loads(
            vpm.strip_jsonc(
                '{"url":"https://example.test", "literal": ",}", "items":[1,2,],}'
            )
        )

        self.assertEqual(parsed["url"], "https://example.test")
        self.assertEqual(parsed["literal"], ",}")
        self.assertEqual(parsed["items"], [1, 2])

    def test_comment_detection_ignores_strings(self) -> None:
        self.assertFalse(vpm.has_jsonc_comments('{"url":"https://example.test"}'))
        self.assertTrue(vpm.has_jsonc_comments('{// note\n"enabled":true}'))

    def test_settings_replace_is_top_level_and_deep_merge_is_explicit(self) -> None:
        base = {"files.associations": {"*.old": "old"}}

        replaced = vpm.merge_settings_data(base, {"files.associations": {}}, "replace")
        deep = vpm.merge_settings_data(base, {"files.associations": {}}, "deep")

        self.assertEqual(replaced["files.associations"], {})
        self.assertEqual(deep["files.associations"], {"*.old": "old"})

    def test_merge_settings_refuses_comment_loss_inside_replaced_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(
                '{"files.exclude": {\n  // keep me\n  "old":true\n}}', encoding="utf-8"
            )
            args = base_args(
                user_dir=tmp,
                file=str(path),
                set_json='{"files.exclude":{"new":true}}',
                remove_key=[],
                strategy="replace",
            )

            with self.assertRaisesRegex(vpm.VscodeProfileError, "contains comments"):
                vpm.command_merge_settings(args)

            self.assertIn("// keep me", path.read_text(encoding="utf-8"))

    def test_settings_preserve_comments_layout_and_no_op_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            original = (
                b'{\r\n\t// editor\r\n\t"size": 14,\r\n\t"keep": [1,2,],\r\n}\r\n'
            )
            path.write_bytes(original)
            args = base_args(
                user_dir=tmp, file=str(path), set_json='{"size":14}', remove_key=[]
            )
            with contextlib.redirect_stdout(io.StringIO()):
                vpm.command_merge_settings(args)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(list(path.parent.glob("*.bak")))
                args.set_json = '{"size":16,"new":true}'
                args.dry_run = True
                vpm.command_merge_settings(args)
                self.assertEqual(path.read_bytes(), original)
                args.dry_run = False
                vpm.command_merge_settings(args)
            self.assertEqual(
                path.read_bytes(),
                original.replace(b"14", b"16").replace(
                    b"}\r\n", b'\t"new": true,\r\n}\r\n'
                ),
            )
            self.assertEqual(next(path.parent.glob("*.bak")).read_bytes(), original)

    def test_remove_keys_and_distinguish_json_numbers_from_booleans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text('{"a":1, "b":1, "c":1}', encoding="utf-8")
            args = base_args(
                user_dir=tmp,
                file=str(path),
                set_json='{"b":true}',
                remove_key=["a", "c"],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                vpm.command_merge_settings(args)
            result = json.loads(path.read_bytes())
            self.assertEqual(list(result), ["b"])
            self.assertIs(result["b"], True)

    def test_atomic_write_preserves_existing_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{}\n", encoding="utf-8")
            os.chmod(path, 0o640)

            vpm.write_json(path, {"ok": True})

            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"ok": True})


class PathAndDiscoveryTests(unittest.TestCase):
    def test_directory_overrides_must_target_the_same_instance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            args = base_args(user_dir=str(root / "wrong"), user_data_dir=str(root))
            for check in (
                vpm.user_dir_from_args,
                vpm.code_context_args,
                vpm.require_cli_context,
            ):
                with (
                    self.subTest(check=check.__name__),
                    self.assertRaisesRegex(vpm.VscodeProfileError, "Conflicting"),
                ):
                    check(args)
            args.user_dir = str(root / "User")
            self.assertEqual(vpm.user_dir_from_args(args), root / "User")
            self.assertIsNone(vpm.cli_context_issue(args))

    def test_local_registration_resolves_names_without_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            (user_dir / "profiles" / "abc123").mkdir(parents=True)
            registry = write_local_profiles(
                user_dir, [{"location": "abc123", "name": "Python"}]
            )
            original = registry.read_bytes()

            profile, matched_by = vpm.resolve_profile_reference(user_dir, "Python")

            self.assertEqual((profile["id"], matched_by), ("abc123", "name"))
            self.assertEqual(profile["source"], "local-state")
            self.assertEqual(registry.read_bytes(), original)

    def test_local_registration_overrides_stale_sync_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            (user_dir / "profiles" / "abc123").mkdir(parents=True)
            write_profile_names(user_dir, [{"id": "abc123", "name": "Old name"}])
            write_local_profiles(user_dir, [{"location": "abc123", "name": "New name"}])
            self.assertEqual(
                vpm.resolve_profile_reference(user_dir, "New name")[0]["id"], "abc123"
            )
            with self.assertRaisesRegex(vpm.VscodeProfileError, "not found"):
                vpm.resolve_profile_reference(user_dir, "Old name")
            write_local_profiles(user_dir, [])
            self.assertIsNone(vpm.discover_profiles(user_dir)[0]["name"])

    def test_legacy_local_uri_and_unsafe_locations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp).resolve() / "User"
            profile_dir = user_dir / "profiles" / "abc123"
            profile_dir.mkdir(parents=True)
            write_local_profiles(
                user_dir,
                [
                    {
                        "location": {"scheme": "file", "path": str(profile_dir)},
                        "name": "Python",
                    },
                    {"location": "../outside", "name": "Unsafe"},
                    {
                        "location": {
                            "scheme": "file",
                            "path": str(user_dir.parent / "outside"),
                        },
                        "name": "Outside",
                    },
                ],
            )
            self.assertEqual(
                vpm.resolve_profile_reference(user_dir, "Python")[0]["id"], "abc123"
            )
            self.assertEqual(len(vpm.discover_profiles(user_dir)), 1)

    def test_unavailable_local_metadata_falls_back_to_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            (user_dir / "profiles" / "abc123").mkdir(parents=True)
            registry = write_local_profiles(user_dir, [])
            registry.write_text("{invalid", encoding="utf-8")
            write_profile_names(user_dir, [{"id": "abc123", "name": "Python"}])
            self.assertEqual(
                vpm.resolve_profile_reference(user_dir, "Python")[0]["source"],
                "settings-sync",
            )

    def test_profile_id_rejects_path_components_on_every_platform(self) -> None:
        for value in ("../outside", "..\\outside", "/absolute", "", ".", ".."):
            with self.subTest(value=value), self.assertRaises(vpm.VscodeProfileError):
                vpm.validate_profile_id(value)

    def test_user_data_dir_maps_to_user_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = base_args(user_data_dir=tmp)

            self.assertEqual(vpm.user_dir_from_args(args), Path(tmp).resolve() / "User")
            self.assertEqual(
                vpm.code_context_args(args),
                [
                    "--user-data-dir",
                    str(Path(tmp).resolve()),
                    "--extensions-dir",
                    str(Path(tmp).resolve() / "extensions"),
                ],
            )
            args.extensions_dir = str(Path(tmp) / "custom")
            self.assertEqual(
                vpm.code_context_args(args)[-2:],
                ["--extensions-dir", str(Path(tmp).resolve() / "custom")],
            )

    def test_custom_user_dir_cannot_be_mistaken_for_a_cli_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = base_args(
                user_dir=str(Path(tmp) / "Custom" / "User"),
                profile="Python",
                show_versions=True,
            )
            with (
                mock.patch.object(vpm.subprocess, "run") as run,
                self.assertRaisesRegex(
                    vpm.VscodeProfileError, "cannot target custom --user-dir"
                ),
            ):
                vpm.command_extensions(args)
            run.assert_not_called()

            isolated = base_args(
                user_dir=None, user_data_dir=str(Path(tmp) / "instance")
            )
            self.assertIsNone(vpm.cli_context_issue(isolated))

    def test_platform_default_paths(self) -> None:
        with mock.patch.object(platform, "system", return_value="Darwin"):
            self.assertTrue(
                str(vpm.user_dir_for_variant("insiders")).endswith(
                    "Code - Insiders/User"
                )
            )
        with mock.patch.object(platform, "system", return_value="Linux"):
            self.assertTrue(
                str(vpm.user_dir_for_variant("codium")).endswith(
                    ".config/VSCodium/User"
                )
            )
        with (
            mock.patch.object(platform, "system", return_value="Windows"),
            mock.patch.dict(os.environ, {"APPDATA": "C:/Users/Test/AppData/Roaming"}),
        ):
            self.assertTrue(str(vpm.user_dir_for_variant("code")).endswith("Code/User"))

    def test_discovery_reports_mcp_and_synced_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            profile_dir = user_dir / "profiles" / "abc123"
            profile_dir.mkdir(parents=True)
            (profile_dir / "mcp.json").write_text('{"servers":{}}', encoding="utf-8")
            write_profile_names(user_dir, [{"id": "abc123", "name": "Python"}])

            profile = vpm.discover_profiles(user_dir)[0]

            self.assertEqual(profile["name"], "Python")
            self.assertTrue(profile["hasMcp"])
            self.assertEqual(profile["mcpFile"], str(profile_dir / "mcp.json"))

    def test_name_first_resolution_and_id_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            for profile_id in ("abc123", "unmapped"):
                (user_dir / "profiles" / profile_id).mkdir(parents=True)
            write_profile_names(user_dir, [{"id": "abc123", "name": "Python"}])

            named, named_match = vpm.resolve_profile_reference(user_dir, "python")
            by_id, id_match = vpm.resolve_profile_reference(user_dir, "unmapped")

            self.assertEqual(named["id"], "abc123")
            self.assertEqual(named_match, "name-case-insensitive")
            self.assertEqual(by_id["id"], "unmapped")
            self.assertEqual(id_match, "id")

    def test_unknown_and_ambiguous_profiles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            for profile_id in ("one", "two"):
                (user_dir / "profiles" / profile_id).mkdir(parents=True)
            write_profile_names(
                user_dir,
                [
                    {"id": "one", "name": "Python"},
                    {"id": "two", "name": "python"},
                ],
            )

            with self.assertRaisesRegex(vpm.VscodeProfileError, "ambiguous"):
                vpm.resolve_profile_reference(user_dir, "PYTHON")
            with self.assertRaisesRegex(vpm.VscodeProfileError, "Known profiles"):
                vpm.resolve_profile_reference(user_dir, "Rust")

    def test_default_profile_resolves_to_user_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            user_dir.mkdir()

            profile, matched_by = vpm.resolve_profile_reference(user_dir, "Default")

            self.assertEqual(matched_by, "default")
            self.assertIsNone(profile["id"])
            self.assertEqual(profile["settingsFile"], str(user_dir / "settings.json"))


class DirectProfileTests(unittest.TestCase):
    def test_all_profile_keys_use_default_only_with_explicit_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user, profile = self.create_target(Path(tmp))
            default = user / "settings.json"
            local = profile / "settings.json"
            default.write_text(
                '{"workbench.settings.applyToAllProfiles":["shared"],"shared":1}'
            )
            local.write_text('{"shared":0,"local":1}')
            args = base_args(
                user_dir=str(user),
                profile="python",
                set_json='{"shared":2}',
                remove_key=[],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                vpm.command_show_profile(args)
            self.assertEqual(
                json.loads(output.getvalue())["profile"]["sharedSettings"], ["shared"]
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                vpm.command_snapshot(args)
            self.assertEqual(
                json.loads(output.getvalue())["profileFiles"]["settings.json"],
                {"shared": 1, "local": 1},
            )
            for target in (
                {"profile": "Python"},
                {"profile": None, "file": str(local)},
            ):
                for patch, remove in [('{"shared":2}', []), ("{}", ["shared"])]:
                    with (
                        self.subTest(target=target, patch=patch),
                        self.assertRaisesRegex(vpm.VscodeProfileError, "Default"),
                    ):
                        vpm.command_merge_settings(
                            base_args(
                                user_dir=str(user),
                                set_json=patch,
                                remove_key=remove,
                                **target,
                            )
                        )
            args.allow_shared_settings = True
            args.set_json = '{"shared":2,"local":2}'
            with self.assertRaisesRegex(vpm.VscodeProfileError, "separate"):
                vpm.command_merge_settings(args)
            self.assertEqual(vpm.load_jsonc(default)["shared"], 1)
            args.set_json = '{"shared":2}'
            with contextlib.redirect_stdout(io.StringIO()):
                vpm.command_merge_settings(args)
            self.assertEqual(vpm.load_jsonc(default)["shared"], 2)
            self.assertEqual(vpm.load_jsonc(local), {"shared": 0, "local": 1})
            self.assertEqual(vpm.load_jsonc(next(user.glob("*.bak")))["shared"], 1)

    def test_settings_reject_internal_files_and_links_inside_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user, profile = self.create_target(Path(tmp))
            registry = write_local_profiles(
                user, [{"location": "abc123", "name": "Python"}]
            )
            default = user / "settings.json"
            default.write_text("{}")
            linked = profile / "settings.json"
            linked.symlink_to(default)
            for target in (
                {"file": str(registry)},
                {"file": str(user / "globalStorage" / "settings.json")},
                {"file": str(linked)},
                {"profile": "Python"},
            ):
                with (
                    self.subTest(target=target),
                    self.assertRaises(vpm.VscodeProfileError),
                ):
                    vpm.command_merge_settings(
                        base_args(
                            user_dir=str(user),
                            set_json='{"changed":true}',
                            remove_key=[],
                            **target,
                        )
                    )
            self.assertEqual(default.read_text(), "{}")
            self.assertNotIn("changed", vpm.load_jsonc(registry))
            self.assertFalse(list(user.rglob("*.bak")))

    def test_shared_resources_resolve_to_default_and_snapshot_effective_content(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir, profile_dir = self.create_target(Path(tmp))
            flags = {
                key: True
                for key in ("settings", "keybindings", "tasks", "snippets", "mcp")
            }
            write_local_profiles(
                user_dir,
                [{"location": "abc123", "name": "Python", "useDefaultFlags": flags}],
            )
            for filename, content in (
                ("settings.json", '{"editor.fontSize":14}'),
                ("keybindings.json", "[]"),
                ("tasks.json", '{"version":"2.0.0","tasks":[]}'),
                ("mcp.json", '{"servers":{}}'),
            ):
                (user_dir / filename).write_text(content, encoding="utf-8")
            (user_dir / "snippets").mkdir()
            (user_dir / "snippets" / "python.json").write_text("{}", encoding="utf-8")
            (profile_dir / "settings.json").write_text(
                '{"editor.fontSize":99}', encoding="utf-8"
            )
            profile, _ = vpm.resolve_profile_reference(user_dir, "Python")
            for key, filename in (
                ("settingsFile", "settings.json"),
                ("keybindingsFile", "keybindings.json"),
                ("tasksFile", "tasks.json"),
                ("mcpFile", "mcp.json"),
                ("snippetsDir", "snippets"),
            ):
                self.assertEqual(Path(profile[key]), user_dir / filename)
            self.assertEqual(set(profile["sharedWithDefault"]), set(flags))
            self.assertEqual(
                vpm.snapshot_profile_files(profile)["settings.json"]["editor.fontSize"],
                14,
            )
            archive, manifest = vpm.create_backup_archive(
                base_args(),
                user_dir,
                Path(tmp) / "backups",
                profile_id="abc123",
                profile_name="Python",
            )
            self.assertEqual(set(manifest["sharedWithDefault"]), set(flags))
            with zipfile.ZipFile(archive) as zf:
                self.assertNotIn("settings.json", zf.namelist())

    def test_shared_settings_edit_requires_explicit_scope_and_backs_up_default(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir, profile_dir = self.create_target(Path(tmp))
            registry = write_local_profiles(
                user_dir,
                [
                    {
                        "location": "abc123",
                        "name": "Python",
                        "useDefaultFlags": {"settings": True},
                    }
                ],
            )
            registry_before = registry.read_bytes()
            settings = user_dir / "settings.json"
            settings.write_text('{"editor.fontSize":14}', encoding="utf-8")
            args = base_args(
                user_dir=str(user_dir),
                profile="Python",
                set_json='{"editor.fontSize":16}',
                remove_key=[],
                strategy="replace",
            )
            with self.assertRaisesRegex(
                vpm.VscodeProfileError, "uses Default settings"
            ):
                vpm.command_merge_settings(args)
            self.assertEqual(vpm.load_jsonc(settings)["editor.fontSize"], 14)
            args.allow_shared_settings = True
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                vpm.command_merge_settings(args)
            backup = Path(json.loads(output.getvalue())["backup"])
            self.assertEqual(vpm.load_jsonc(backup)["editor.fontSize"], 14)
            self.assertEqual(vpm.load_jsonc(settings)["editor.fontSize"], 16)
            self.assertFalse((profile_dir / "settings.json").exists())
            self.assertEqual(registry.read_bytes(), registry_before)

    def test_merge_rejects_targets_outside_selected_user_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir, profile_dir = self.create_target(root)
            outside = root / "outside"
            outside.mkdir()
            settings = outside / "settings.json"
            settings.write_text("{}", encoding="utf-8")
            (user_dir / "profiles" / "linked").symlink_to(
                outside, target_is_directory=True
            )
            (profile_dir / "settings.json").symlink_to(settings)
            for profile, file in (
                ("linked", None),
                ("Python", None),
                (None, str(settings)),
            ):
                args = base_args(
                    user_dir=str(user_dir),
                    profile=profile,
                    file=file,
                    set_json='{"changed":true}',
                    remove_key=[],
                    strategy="replace",
                )
                with (
                    self.subTest(profile=profile),
                    self.assertRaisesRegex(vpm.VscodeProfileError, "escapes"),
                ):
                    vpm.command_merge_settings(args)
            self.assertEqual(settings.read_text(), "{}")
            self.assertEqual(list(outside.iterdir()), [settings])

    def test_open_profile_accepts_existing_workspace_files_and_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace_file = Path(tmp) / "example.code-workspace"
            workspace_file.write_text('{"folders":[]}', encoding="utf-8")
            for path in (Path(tmp), workspace_file):
                with (
                    self.subTest(path=path),
                    mock.patch.object(
                        vpm.subprocess, "run", return_value=mock.Mock(returncode=0)
                    ) as run,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    vpm.command_open_profile(
                        base_args(profile="Rust", workspace=str(path))
                    )
                self.assertEqual(run.call_args.args[0][1], str(path.resolve()))
            missing = Path(tmp) / "missing"
            with (
                mock.patch.object(vpm.subprocess, "run") as run,
                self.assertRaisesRegex(vpm.VscodeProfileError, "does not exist"),
            ):
                vpm.command_open_profile(
                    base_args(profile="Rust", workspace=str(missing))
                )
            run.assert_not_called()
            self.assertFalse(missing.exists())

    def test_cli_merge_works_from_an_unrelated_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir, profile_dir = self.create_target(Path(tmp))
            write_local_profiles(user_dir, [{"location": "abc123", "name": "Python"}])
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--user-dir",
                    str(user_dir),
                    "merge-settings",
                    "--profile",
                    "Python",
                    "--set-json",
                    '{"editor.formatOnSave":true}',
                ],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(
                vpm.load_jsonc(profile_dir / "settings.json")["editor.formatOnSave"]
            )

    def create_target(self, root: Path, name: str = "Python") -> tuple[Path, Path]:
        user_dir = root / "User"
        profile_dir = user_dir / "profiles" / "abc123"
        profile_dir.mkdir(parents=True)
        write_profile_names(user_dir, [{"id": "abc123", "name": name}])
        return user_dir, profile_dir

    def test_show_profile_reports_paths_and_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, profile_dir = self.create_target(root)
            (profile_dir / "settings.json").write_text("{}", encoding="utf-8")
            output = io.StringIO()
            args = base_args(user_data_dir=str(root), profile="Python")

            with (
                mock.patch.object(
                    vpm,
                    "extension_snapshot_for_profile",
                    return_value={
                        "profile": "Python",
                        "returncode": 0,
                        "extensions": ["publisher.extension@1.0.0"],
                        "stderr": None,
                    },
                ),
                contextlib.redirect_stdout(output),
            ):
                vpm.command_show_profile(args)

            result = json.loads(output.getvalue())
            self.assertEqual(result["matchedBy"], "name")
            self.assertEqual(
                result["profile"]["settingsFile"],
                str((profile_dir / "settings.json").resolve()),
            )
            self.assertEqual(
                result["extensionContext"]["extensions"],
                ["publisher.extension@1.0.0"],
            )

    def test_merge_settings_resolves_profile_name_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir, profile_dir = self.create_target(root)
            settings = profile_dir / "settings.json"
            settings.write_text('{"editor.fontSize":14}\n', encoding="utf-8")
            output = io.StringIO()
            args = base_args(
                user_dir=str(user_dir),
                profile="Python",
                file=None,
                set_json='{"editor.fontSize":16}',
                remove_key=[],
                strategy="replace",
            )

            with contextlib.redirect_stdout(output):
                vpm.command_merge_settings(args)

            result = json.loads(output.getvalue())
            self.assertEqual(result["matchedBy"], "name")
            self.assertEqual(vpm.load_jsonc(settings)["editor.fontSize"], 16)
            self.assertTrue(Path(result["backup"]).is_file())

    def test_backup_resolves_name_without_exposing_id_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir, _ = self.create_target(Path(tmp))
            args = base_args(
                user_dir=str(user_dir),
                profile="Python",
                out=str(Path(tmp) / "backups"),
            )

            with (
                mock.patch.object(
                    vpm,
                    "create_backup_archive",
                    return_value=(Path(tmp) / "backup.zip", {"scope": "profile"}),
                ) as create,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                vpm.command_backup(args)

            self.assertEqual(create.call_args.kwargs["profile_id"], "abc123")
            self.assertEqual(create.call_args.kwargs["profile_name"], "Python")

    def test_backup_default_profile_is_focused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            named_dir = user_dir / "profiles" / "abc123"
            named_dir.mkdir(parents=True)
            (user_dir / "settings.json").write_text("{}", encoding="utf-8")
            (named_dir / "settings.json").write_text("{}", encoding="utf-8")
            args = base_args(
                user_dir=str(user_dir),
                profile="Default",
                out=str(Path(tmp) / "backups"),
            )

            with (
                mock.patch.object(
                    vpm,
                    "create_backup_archive",
                    return_value=(
                        Path(tmp) / "backup.zip",
                        {"scope": "default-profile"},
                    ),
                ) as create,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                vpm.command_backup(args)

            self.assertTrue(create.call_args.kwargs["default_only"])
            self.assertIsNone(create.call_args.kwargs["profile_id"])
            self.assertEqual(create.call_args.kwargs["profile_name"], "Default")

    def test_snapshot_resolves_files_and_omits_mcp_content_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, profile_dir = self.create_target(root)
            (profile_dir / "settings.json").write_text(
                '{"editor.formatOnSave":true}', encoding="utf-8"
            )
            (profile_dir / "keybindings.json").write_text(
                '[{"key":"cmd+k","command":"example"}]', encoding="utf-8"
            )
            (profile_dir / "tasks.json").write_text(
                '{"version":"2.0.0","tasks":[]}', encoding="utf-8"
            )
            snippets = profile_dir / "snippets"
            snippets.mkdir()
            (snippets / "python.json").write_text(
                '{"Print":{"prefix":"pp","body":"print($1)"}}', encoding="utf-8"
            )
            (profile_dir / "mcp.json").write_text(
                '{"servers":{"private":{"env":{"API_KEY":"secret"}}}}',
                encoding="utf-8",
            )
            args = base_args(user_data_dir=str(root), profile="Python")
            output = io.StringIO()

            with (
                mock.patch.object(
                    vpm,
                    "extension_snapshot_for_profile",
                    return_value={
                        "profile": "Python",
                        "returncode": 0,
                        "extensions": [],
                        "stderr": None,
                    },
                ),
                contextlib.redirect_stdout(output),
            ):
                vpm.command_snapshot(args)

            result = json.loads(output.getvalue())
            files = result["profileFiles"]
            self.assertTrue(files["settings.json"]["editor.formatOnSave"])
            self.assertEqual(files["keybindings.json"][0]["key"], "cmd+k")
            self.assertEqual(files["tasks.json"]["version"], "2.0.0")
            self.assertEqual(files["snippets"]["python.json"]["Print"]["prefix"], "pp")
            self.assertIn("omitted", files["mcp.json"])
            self.assertNotIn("secret", output.getvalue())

    def test_open_profile_dry_run_does_not_require_workspace(self) -> None:
        args = base_args(profile="Rust", workspace=None, dry_run=True)
        output = io.StringIO()

        with (
            mock.patch.object(vpm.subprocess, "run") as run,
            contextlib.redirect_stdout(output),
        ):
            vpm.command_open_profile(args)

        result = json.loads(output.getvalue())
        self.assertIsNone(result["workspace"])
        self.assertEqual(result["command"], ["code", "--profile", "Rust"])
        run.assert_not_called()


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        write_local_profiles(
            self.root / "User",
            [
                {"name": "Python", "location": "abc"},
                {
                    "name": "Shared",
                    "location": "xyz",
                    "useDefaultFlags": {"extensions": True},
                },
            ],
        )

    def invoke(self, *argv):
        out = io.StringIO()
        with (
            mock.patch.object(
                sys, "argv", ["helper", "--user-data-dir", str(self.root), *argv]
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            status = vpm.main()
        return status, json.loads(out.getvalue()) if out.getvalue() else {}

    def test_shared_extensions_and_unknown_profiles_stop_before_mutation(self):
        with mock.patch.object(
            vpm.subprocess,
            "run",
            return_value=mock.Mock(returncode=0, stdout="", stderr=""),
        ) as run:
            for name in ("Shared", "Missing"):
                for cmd in (
                    "install-extensions",
                    "uninstall-extensions",
                    "update-extensions",
                ):
                    extra = (
                        [] if cmd == "update-extensions" else ["--extensions", "a.b"]
                    )
                    with self.subTest(name=name, cmd=cmd):
                        self.assertNotEqual(
                            self.invoke(cmd, "--profile", name, *extra)[0], 0
                        )
            run.assert_not_called()

    def test_extension_cli_resolves_names_and_verifies_versions(self):
        with mock.patch.object(
            vpm.subprocess,
            "run",
            return_value=mock.Mock(returncode=0, stdout="a.b@1.2.0\n", stderr=""),
        ) as run:
            for args, flags in [
                (
                    ["install-extensions", "--extensions", "a.b", "--force"],
                    ["--install-extension", "a.b", "--force"],
                ),
                (["update-extensions"], ["--update-extensions"]),
                (
                    ["list-extensions", "--show-versions"],
                    ["--list-extensions", "--show-versions"],
                ),
            ]:
                with self.subTest(args=args):
                    run.reset_mock()
                    status, report = self.invoke(*args, "--profile", "python")
                    self.assertEqual(status, 0)
                    for flag in flags:
                        self.assertIn(flag, run.call_args_list[0].args[0])
                    for call in run.call_args_list:
                        command = call.args[0]
                        self.assertEqual(
                            command[command.index("--profile") + 1], "Python"
                        )
                        self.assertEqual(
                            command[command.index("--extensions-dir") + 1],
                            str(self.root / "extensions"),
                        )
                    self.assertIn("--show-versions", run.call_args.args[0])
                    self.assertEqual(report["extensions"], ["a.b@1.2.0"])

    def test_zero_exit_is_not_enough_for_an_unfulfilled_extension_change(self):
        with mock.patch.object(
            vpm.subprocess,
            "run",
            return_value=mock.Mock(returncode=0, stdout="a.b@1.0.0\n", stderr=""),
        ):
            for action, extension in (
                ("install-extensions", "a.b@2.0.0"),
                ("install-extensions", "missing.id"),
                ("uninstall-extensions", "a.b"),
            ):
                with self.subTest(action=action, extension=extension):
                    status, report = self.invoke(
                        action, "--profile", "Python", "--extensions", extension
                    )
                    self.assertNotEqual(status, 0)
                    self.assertIn(extension, report["error"])

    def test_continue_on_error_processes_all_and_reports_failure(self):
        for cmd in ("install-extensions", "uninstall-extensions"):
            with (
                self.subTest(cmd=cmd),
                mock.patch.object(
                    vpm.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=2, stdout="", stderr="failed"),
                ),
            ):
                status, report = self.invoke(
                    cmd,
                    "--profile",
                    "Python",
                    "--extensions",
                    "a.b",
                    "c.d",
                    "--continue-on-error",
                )
                self.assertEqual(len(report["results"]), 2)
                self.assertNotEqual(status, 0)


class BackupRestoreTests(unittest.TestCase):
    def test_restore_rejects_existing_links_to_another_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = root / "User"
            profile = user / "profiles" / "abc"
            profile.mkdir(parents=True)
            local = profile / "settings.json"
            local.write_text('{"named":true}')
            archive, _ = vpm.create_backup_archive(
                base_args(), user, root / "out", profile_id="abc"
            )
            default = user / "settings.json"
            default.write_text('{"default":true}')
            local.unlink()
            local.symlink_to(default)
            for confirm in (False, True):
                args = base_args(
                    user_dir=str(user),
                    archive=str(archive),
                    confirm=confirm,
                    allow_variant_mismatch=False,
                    allow_profile_mismatch=False,
                    backup_dir=str(root / "out"),
                )
                with (
                    self.subTest(confirm=confirm),
                    self.assertRaises(vpm.VscodeProfileError),
                ):
                    vpm.command_restore(args)
                self.assertEqual(default.read_text(), '{"default":true}')

    def test_restore_validates_all_payloads_before_preview_or_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir = root / "User"
            user_dir.mkdir()
            settings = user_dir / "settings.json"
            settings.write_text('{"value":"current"}', encoding="utf-8")
            archive_path = root / "backup.zip"
            manifest = {
                "formatVersion": 1,
                "variant": "code",
                "scope": "default-profile",
                "files": ["settings.json", "keybindings.json"],
            }
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(vpm.BACKUP_MANIFEST_NAME, json.dumps(manifest))
                archive.writestr("settings.json", '{"value":"restored"}')
                archive.writestr("keybindings.json", "[ /*unterminated")
            for confirm in (False, True):
                args = base_args(
                    user_dir=str(user_dir),
                    archive=str(archive_path),
                    confirm=confirm,
                    allow_variant_mismatch=False,
                    allow_profile_mismatch=False,
                )
                with (
                    self.subTest(confirm=confirm),
                    mock.patch.object(vpm, "create_backup_archive") as backup,
                    self.assertRaisesRegex(
                        vpm.VscodeProfileError, "Invalid JSON/JSONC"
                    ),
                ):
                    vpm.command_restore(args)
                backup.assert_not_called()
                self.assertEqual(vpm.load_jsonc(settings), {"value": "current"})
                self.assertFalse((user_dir / "keybindings.json").exists())

    def test_restore_stops_on_backup_failure_but_allows_empty_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir = root / "User"
            user_dir.mkdir()
            settings = user_dir / "settings.json"
            settings.write_text('{"value":"current"}', encoding="utf-8")
            archive_path = root / "backup.zip"
            manifest = {
                "formatVersion": 1,
                "variant": "code",
                "scope": "default-profile",
                "files": ["settings.json"],
            }
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(vpm.BACKUP_MANIFEST_NAME, json.dumps(manifest))
                archive.writestr("settings.json", '{"value":"restored"}')
            args = base_args(
                user_dir=str(user_dir),
                archive=str(archive_path),
                confirm=True,
                allow_variant_mismatch=False,
                allow_profile_mismatch=False,
            )
            for error in (
                vpm.VscodeProfileError("backup failed"),
                OSError("disk full"),
            ):
                with (
                    self.subTest(error=type(error).__name__),
                    mock.patch.object(vpm, "create_backup_archive", side_effect=error),
                    self.assertRaises(type(error)),
                ):
                    vpm.command_restore(args)
                self.assertEqual(vpm.load_jsonc(settings), {"value": "current"})
            settings.unlink()
            output = io.StringIO()
            with (
                mock.patch.object(vpm, "create_backup_archive") as backup,
                contextlib.redirect_stdout(output),
            ):
                vpm.command_restore(args)
            backup.assert_not_called()
            self.assertIsNone(json.loads(output.getvalue())["recoveryArchive"])
            self.assertEqual(vpm.load_jsonc(settings), {"value": "restored"})

    def test_safe_backup_excludes_internal_state_and_includes_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            profile_dir = user_dir / "profiles" / "abc123"
            (profile_dir / "globalStorage").mkdir(parents=True)
            (profile_dir / "settings.json").write_text("{}", encoding="utf-8")
            (profile_dir / "mcp.json").write_text('{"servers":{}}', encoding="utf-8")
            (profile_dir / "extensions.json").write_text("[]", encoding="utf-8")
            (profile_dir / "globalStorage" / "state.vscdb").write_bytes(b"sqlite")

            names = [
                item.archive_name
                for item in vpm.collect_profile_backup_items(user_dir, "abc123")
            ]

            self.assertIn("profiles/abc123/settings.json", names)
            self.assertIn("profiles/abc123/mcp.json", names)
            self.assertNotIn("profiles/abc123/extensions.json", names)
            self.assertFalse(any("state.vscdb" in name for name in names))

    def test_backup_archive_has_manifest_unique_name_and_private_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            out_dir = Path(tmp) / "out"
            user_dir.mkdir()
            (user_dir / "settings.json").write_text("{}", encoding="utf-8")
            args = base_args(skip_extensions=True)

            first, _ = vpm.create_backup_archive(args, user_dir, out_dir)
            second, _ = vpm.create_backup_archive(args, user_dir, out_dir)

            self.assertNotEqual(first, second)
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            with zipfile.ZipFile(first) as archive:
                self.assertIn(vpm.BACKUP_MANIFEST_NAME, archive.namelist())
                self.assertIn("settings.json", archive.namelist())

    def test_default_profile_backup_excludes_named_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir = root / "User"
            named_dir = user_dir / "profiles" / "abc123"
            named_dir.mkdir(parents=True)
            (user_dir / "settings.json").write_text("{}", encoding="utf-8")
            (named_dir / "settings.json").write_text("{}", encoding="utf-8")

            archive_path, manifest = vpm.create_backup_archive(
                base_args(skip_extensions=True),
                user_dir,
                root / "backups",
                profile_name="Default",
                default_only=True,
            )

            self.assertEqual(manifest["scope"], "default-profile")
            with zipfile.ZipFile(archive_path) as archive:
                self.assertIn("settings.json", archive.namelist())
                self.assertFalse(
                    any(name.startswith("profiles/") for name in archive.namelist())
                )

    def test_restore_rejects_traversal_member(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "bad.zip"
            manifest = {
                "formatVersion": 1,
                "variant": "code",
                "scope": "user-config",
                "profileId": None,
                "files": ["../outside"],
            }
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(vpm.BACKUP_MANIFEST_NAME, json.dumps(manifest))
                archive.writestr("../outside", "bad")
            with (
                zipfile.ZipFile(archive_path) as archive,
                self.assertRaisesRegex(vpm.VscodeProfileError, "Unsafe"),
            ):
                vpm.restore_members(archive, manifest, Path(tmp) / "User")

    def test_restore_rejects_internal_state_and_duplicate_zip_members(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            internal_member = "profiles/abc123/globalStorage/state.vscdb"
            manifest = {
                "formatVersion": 1,
                "variant": "code",
                "scope": "user-config",
                "profileId": None,
                "files": [internal_member],
            }
            internal_archive = root / "internal.zip"
            with zipfile.ZipFile(internal_archive, "w") as archive:
                archive.writestr(vpm.BACKUP_MANIFEST_NAME, json.dumps(manifest))
                archive.writestr(internal_member, "sqlite")
            with (
                zipfile.ZipFile(internal_archive) as archive,
                self.assertRaisesRegex(
                    vpm.VscodeProfileError, "Unexpected user-config"
                ),
            ):
                vpm.restore_members(archive, manifest, root / "User")

            duplicate_archive = root / "duplicate.zip"
            duplicate_manifest = {**manifest, "files": ["settings.json"]}
            with zipfile.ZipFile(duplicate_archive, "w") as archive:
                archive.writestr(
                    vpm.BACKUP_MANIFEST_NAME, json.dumps(duplicate_manifest)
                )
                archive.writestr("settings.json", "{}")
                with self.assertWarns(UserWarning):
                    archive.writestr("settings.json", '{"duplicate":true}')
            with (
                zipfile.ZipFile(duplicate_archive) as archive,
                self.assertRaisesRegex(vpm.VscodeProfileError, "duplicate member"),
            ):
                vpm.restore_members(archive, duplicate_manifest, root / "User")

    def test_restore_previews_then_atomically_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "User"
            profile_dir = user_dir / "profiles" / "abc123"
            profile_dir.mkdir(parents=True)
            settings = profile_dir / "settings.json"
            settings.write_text('{"value":"current"}', encoding="utf-8")
            archive_path = Path(tmp) / "backup.zip"
            member = "profiles/abc123/settings.json"
            manifest = {
                "formatVersion": 1,
                "variant": "code",
                "scope": "profile",
                "profileId": "abc123",
                "profile": "Python",
                "files": [member],
            }
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(vpm.BACKUP_MANIFEST_NAME, json.dumps(manifest))
                archive.writestr(member, '{"value":"restored"}\n')
            preview_args = base_args(
                archive=str(archive_path),
                user_dir=str(user_dir),
                confirm=False,
                allow_variant_mismatch=False,
                allow_profile_mismatch=False,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                vpm.command_restore(preview_args)
            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8"))["value"], "current"
            )

            confirm_args = base_args(
                archive=str(archive_path),
                user_dir=str(user_dir),
                confirm=True,
                allow_variant_mismatch=False,
                allow_profile_mismatch=False,
            )
            with (
                mock.patch.object(
                    vpm,
                    "create_backup_archive",
                    return_value=(Path(tmp) / "recovery.zip", {}),
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                vpm.command_restore(confirm_args)

            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8"))["value"], "restored"
            )

    def test_full_user_backup_round_trips_default_and_named_profile_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir = root / "User"
            profile_dir = user_dir / "profiles" / "abc123"
            profile_dir.mkdir(parents=True)
            default_settings = user_dir / "settings.json"
            profile_settings = profile_dir / "settings.json"
            default_settings.write_text('{"scope":"default-backup"}', encoding="utf-8")
            profile_settings.write_text('{"scope":"profile-backup"}', encoding="utf-8")
            archive, _ = vpm.create_backup_archive(
                base_args(skip_extensions=True), user_dir, root / "backups"
            )
            default_settings.write_text('{"scope":"changed"}', encoding="utf-8")
            profile_settings.write_text('{"scope":"changed"}', encoding="utf-8")
            args = base_args(
                archive=str(archive),
                user_dir=str(user_dir),
                confirm=True,
                allow_variant_mismatch=False,
                allow_profile_mismatch=False,
                backup_dir=str(root / "recovery"),
            )

            with (
                contextlib.redirect_stdout(io.StringIO()),
                mock.patch.object(vpm.subprocess, "run") as run,
            ):
                vpm.command_restore(args)

            self.assertEqual(
                vpm.load_jsonc(default_settings)["scope"], "default-backup"
            )
            self.assertEqual(
                vpm.load_jsonc(profile_settings)["scope"], "profile-backup"
            )
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
