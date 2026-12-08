"""Exercise update transactions with all project and backup writes in memory."""
from __future__ import annotations

from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
import copy
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("portable_updater", ROOT / "scripts/safe_update.py")
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)
PROJECT = Path("/virtual/project")
SOURCE = Path("/virtual/templates")


class MemoryPath:
    def __init__(self, files, directories, name="/virtual/home"):
        self.files, self.directories, self.name = files, directories, name

    def __truediv__(self, part):
        return MemoryPath(self.files, self.directories, self.name + "/" + str(part))

    def __str__(self):
        return self.name

    @property
    def parent(self):
        return MemoryPath(self.files, self.directories, self.name.rsplit("/", 1)[0])

    def mkdir(self, **kwargs):
        self.directories.append(self.name)

    def write_bytes(self, content):
        self.files[self.name] = (content, 0o600)

    def read_bytes(self):
        return self.files[self.name][0]

    def chmod(self, mode):
        self.files[self.name] = (self.read_bytes(), mode)

    def stat(self):
        return SimpleNamespace(st_mode=self.files[self.name][1])


class PortableUpdateTests(unittest.TestCase):
    def setUp(self):
        self.guide = ".harness/guides/example.md"
        prior = {"schema": 1, "component": "harness", "kind": "go-harness",
                 "version": "1" * 12, "revision": "1" * 40,
                 "source_path": None, "tag": None,
                 "files": {self.guide: updater.packed(updater.entry(b"old\n"))}}
        self.latest = copy.deepcopy(prior)
        self.latest.update(version="2" * 12, revision="2" * 40)
        self.latest["files"][self.guide] = updater.packed(updater.entry(b"new\n"))
        self.files = {
            self.guide: updater.entry(b"old\n"),
            ".harness/VERSION": updater.entry(b"harness: go-harness\nsource-commit: " + b"1" * 12 + b"\n", 0o600),
            ".harness/update-base.json": updater.entry(updater.json_bytes(prior), 0o600),
        }
        self.backups, self.directories, self.writes = {}, [], []

    def run_update(self, *, dry=False, fail_on=None):
        def write(root, rel, value, created):
            if rel == fail_on:
                raise OSError("injected write failure")
            self.writes.append(rel)
            if value is None:
                self.files.pop(rel, None)
            else:
                self.files[rel] = value

        with ExitStack() as stack:
            stack.enter_context(patch.object(Path, "is_dir", return_value=True))
            stack.enter_context(patch.object(Path, "home", return_value=MemoryPath(self.backups, self.directories)))
            stack.enter_context(patch.object(updater, "snapshot", return_value=self.latest))
            stack.enter_context(patch.object(updater, "project_file", side_effect=lambda root, rel: self.files.get(rel)))
            stack.enter_context(patch.object(updater, "atomic_write", side_effect=write))
            stack.enter_context(patch.object(updater, "locked", side_effect=lambda *args: nullcontext()))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            return updater.update(PROJECT, [("harness", SOURCE, "go-harness")], dry)

    def test_update_preserves_backup_bytes_permissions_and_is_idempotent(self):
        before = copy.deepcopy(self.files)
        self.assertEqual(self.run_update(), 0)
        self.assertEqual(self.files[self.guide][0], b"new\n")
        name = next(name for name in self.backups if name.endswith("/manifest.json"))
        manifest = json.loads(self.backups[name][0])
        self.assertEqual(manifest["project"], updater.project_identity(PROJECT))
        self.assertNotIn(str(PROJECT), json.dumps(manifest))
        for rel, value in before.items():
            self.assertEqual(updater.unpacked(manifest["files"][rel]), value)
            self.assertEqual(self.backups[name.rsplit("/", 1)[0] + "/files/" + rel], value)
        after = copy.deepcopy(self.files)
        self.writes.clear()
        self.assertEqual(self.run_update(), 0)
        self.assertEqual(self.files, after)
        self.assertEqual(self.writes, [])

    def test_failed_transaction_restores_original_values(self):
        before = copy.deepcopy(self.files)
        with self.assertRaisesRegex(OSError, "injected"):
            self.run_update(fail_on=".harness/update-base.json")
        self.assertEqual(self.files, before)

    def test_path_in_original_is_rejected_before_backup_or_update(self):
        self.files[self.guide] = updater.entry(str(PROJECT / "private.txt").encode())
        before = copy.deepcopy(self.files)
        with self.assertRaisesRegex(updater.UpdateError, "本机目录"):
            self.run_update()
        self.assertEqual(self.files, before)
        self.assertEqual((self.backups, self.directories, self.writes), ({}, [], []))

    def test_path_in_decoded_baseline_is_rejected_before_backup(self):
        prior = json.loads(self.files[".harness/update-base.json"][0])
        prior["files"][self.guide] = updater.packed(updater.entry(str(PROJECT).encode()))
        self.files[".harness/update-base.json"] = updater.entry(updater.json_bytes(prior))
        with self.assertRaisesRegex(updater.UpdateError, "本机目录"):
            self.run_update()
        self.assertEqual((self.backups, self.directories, self.writes), ({}, [], []))

    def test_path_in_proposed_result_never_reaches_project(self):
        self.latest["files"][self.guide] = updater.packed(updater.entry(str(PROJECT).encode()))
        before = copy.deepcopy(self.files)
        with self.assertRaisesRegex(updater.UpdateError, "本机目录"):
            self.run_update()
        self.assertEqual(self.files, before)
        self.assertEqual(self.writes, [])

    def test_conflict_does_not_overwrite_user_content(self):
        prior = json.loads(self.files[".harness/update-base.json"][0])
        prior["files"] = {}
        self.files[".harness/update-base.json"] = updater.entry(updater.json_bytes(prior))
        self.files[self.guide] = updater.entry(b"user content\n")
        before = copy.deepcopy(self.files)
        with self.assertRaises(updater.UpdateError):
            self.run_update()
        self.assertEqual(self.files, before)
        self.assertEqual(self.writes, [])

    def test_dry_run_never_creates_backup_or_project_files(self):
        before = copy.deepcopy(self.files)
        self.assertEqual(self.run_update(dry=True), 0)
        self.assertEqual(self.files, before)
        self.assertEqual((self.backups, self.directories, self.writes), ({}, [], []))

    def test_snapshot_rejects_source_path_in_template(self):
        with patch.object(updater, "templates", return_value={self.guide: updater.entry(str(SOURCE).encode())}):
            with self.assertRaisesRegex(updater.UpdateError, "本机目录"):
                updater.snapshot("harness", SOURCE, "go-harness")

    def test_escaped_unicode_path_is_detected(self):
        root = Path("/virtual/示例")
        content = json.dumps({"root": str(root)}, ensure_ascii=True).encode()
        with self.assertRaisesRegex(updater.UpdateError, "本机目录"):
            updater.check_local_paths({"settings.json": updater.entry(content)}, [root])


if __name__ == "__main__":
    unittest.main(verbosity=2)
