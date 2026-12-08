import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core.access import AccessSession, Level, LocalBackend, hash_code
from app.core.workspace_files_service import (
    WorkspaceAuthorizationError,
    WorkspaceFilesService,
    WorkspacePathSecurityError,
)


class WorkspaceFilesServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "application"
        self.root.mkdir()
        self.outside = Path(self._tmp.name) / "outside.txt"
        self.outside.write_text("outside", encoding="utf-8")
        self.session = AccessSession(LocalBackend({
            "master": hash_code("MAST-AAAA-BBBB-CCCC"),
            "admin": hash_code("ADMN-1111-2222-3333"),
            "systems": {"SYS-01": hash_code("KEY1-AAAA-BBBB")},
        }))
        self.opened = []
        self.trashed = []
        self.service = WorkspaceFilesService(
            self.root,
            self.session,
            trash_fn=lambda path: self.trashed.append(Path(path)),
            open_fn=lambda path: self.opened.append(path),
            reveal_fn=lambda path: None,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_master_key_gates_browsing_and_file_management_stays_inside_root(self):
        with self.assertRaises(WorkspaceAuthorizationError):
            self.service.list_directory()
        with self.assertRaises(WorkspaceAuthorizationError):
            self.service.create_file("", "blocked.txt")

        self.assertTrue(self.session.unlock(Level.SYSTEM, "KEY1-AAAA-BBBB", "SYS-01"))
        with self.assertRaises(WorkspaceAuthorizationError):
            self.service.list_directory()

        self.assertTrue(self.session.unlock(Level.MASTER, "MAST-AAAA-BBBB-CCCC"))
        (self.root / ".env").write_text("APP_SETTING=1", encoding="utf-8")
        source_dir = self.service.create_folder("", "source")
        source_file = self.service.create_file("source", "original.txt")
        source_file.write_text("workspace data", encoding="utf-8")
        renamed = self.service.rename_item("source/original.txt", "renamed.txt")
        copy_dir = self.service.create_folder("", "copy")
        copied = self.service.copy_item("source/renamed.txt", "copy")
        self.assertEqual(copied.read_text(encoding="utf-8"), "workspace data")
        move_dir = self.service.create_folder("", "archive")
        moved = self.service.move_item("copy/renamed.txt", "archive")

        self.assertEqual(renamed.read_text(encoding="utf-8"), "workspace data")
        self.assertEqual(moved.read_text(encoding="utf-8"), "workspace data")
        self.assertTrue(source_dir.is_dir())
        self.assertTrue(copy_dir.is_dir())
        self.assertTrue(move_dir.is_dir())
        self.assertEqual(
            {entry.name for entry in self.service.list_directory().entries},
            {".env", "archive", "copy", "source"},
        )
        self.service.open_item("archive/renamed.txt")
        self.assertEqual(self.opened, [moved.resolve()])

        with self.assertRaises(WorkspacePathSecurityError):
            self.service.resolve_safe_path("../outside.txt")
        with self.assertRaises(WorkspacePathSecurityError):
            self.service.resolve_safe_path(self.outside)
        with self.assertRaises(WorkspacePathSecurityError):
            self.service.summarize_targets([""])
        with self.assertRaises(FileExistsError):
            self.service.copy_item("source/renamed.txt", "archive")

        result = self.service.delete_items(["archive/renamed.txt"])
        self.assertEqual(result.deleted, [moved.resolve()])
        self.assertEqual(self.trashed, [moved.resolve()])

    def test_reparse_points_are_rejected_and_skipped(self):
        (self.root / "junction").mkdir()
        (self.root / "visible.txt").write_text("visible", encoding="utf-8")
        self.assertTrue(self.session.unlock(Level.MASTER, "MAST-AAAA-BBBB-CCCC"))
        with mock.patch(
            "app.core.workspace_files_service.is_reparse_or_symlink",
            side_effect=lambda path: Path(path).name == "junction",
        ):
            listing = self.service.list_directory()
            self.assertEqual([entry.name for entry in listing.entries], ["visible.txt"])
            with self.assertRaises(WorkspacePathSecurityError):
                self.service.resolve_safe_path("junction")


if __name__ == "__main__":
    unittest.main(verbosity=2)
