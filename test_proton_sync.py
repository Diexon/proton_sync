import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from proton_sync import (
    FolderSynchronizer,
    ProtonDriveClient,
    RemoteNode,
    SyncError,
    _parse_timestamp,
    _remote_node,
)


class FakeDrive:
    def __init__(self, folders=None, infos=None):
        self.folders = folders or {}
        self.infos = infos or {}
        self.created = []
        self.uploaded = []

    def list_folder(self, path):
        return self.folders.get(path, [])

    def get_info(self, path, node):
        return self.infos[path]

    def create_folder(self, parent, name):
        self.created.append((parent, name))
        path = f"{parent.rstrip('/')}/{name}"
        self.folders[path] = []

    def upload_file(self, local_path, remote_parent):
        self.uploaded.append((local_path.name, remote_parent))


class TimestampTests(unittest.TestCase):
    def test_parses_iso_and_millisecond_timestamps(self):
        expected = datetime(2025, 1, 2, tzinfo=timezone.utc)
        self.assertEqual(_parse_timestamp("2025-01-02T00:00:00Z"), expected)
        self.assertEqual(_parse_timestamp(1735776000000), expected)

    def test_remote_node_reads_nested_modification_time(self):
        node = _remote_node(
            {
                "name": "report.txt",
                "type": "FILE",
                "activeRevision": {
                    "value": {"claimedModificationTime": "2025-01-02T00:00:00Z"}
                },
            }
        )
        self.assertEqual(node.name, "report.txt")
        self.assertEqual(node.kind, "file")
        self.assertEqual(node.modified_at, datetime(2025, 1, 2, tzinfo=timezone.utc))

    def test_remote_node_reads_name_wrapped_in_proton_result(self):
        node = _remote_node(
            {
                "name": {"ok": True, "value": "YIAC0925.JPG"},
                "type": "file",
                "modificationTime": "2026-11-20T18:47:59.000Z",
                "activeRevision": {
                    "claimedModificationTime": "2014-02-08T20:17:29.010Z"
                },
            }
        )
        self.assertEqual(node.name, "YIAC0925.JPG")
        self.assertEqual(node.kind, "file")
        self.assertEqual(
            node.modified_at,
            datetime(2014, 2, 8, 20, 17, 29, 10000, tzinfo=timezone.utc),
        )
        self.assertEqual(
            node.proton_modified_at,
            datetime(2026, 11, 20, 18, 47, 59, tzinfo=timezone.utc),
        )


class SynchronizerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def make_file(self, name, mtime):
        path = self.root / name
        path.write_text("backup data", encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def test_uploads_new_files_and_newer_revisions_only(self):
        self.make_file("new.txt", 1_800_000_000)
        self.make_file("newer.txt", 1_800_000_000)
        self.make_file("older.txt", 1_600_000_000)
        drive = FakeDrive(
            {
                "/backup": [
                    RemoteNode("newer.txt", "file", datetime.fromtimestamp(1_700_000_000, timezone.utc)),
                    RemoteNode("older.txt", "file", datetime.fromtimestamp(1_700_000_000, timezone.utc)),
                ]
            }
        )
        messages = []
        FolderSynchronizer(drive, output=messages.append).sync(self.root, "/backup")
        self.assertCountEqual(
            drive.uploaded,
            [("new.txt", "/backup"), ("newer.txt", "/backup")],
        )
        self.assertTrue(any("Up to date" in message for message in messages))

    def test_recursively_creates_missing_folders_and_uploads_contents(self):
        nested = self.root / "documents"
        nested.mkdir()
        (nested / "draft.txt").write_text("draft", encoding="utf-8")
        drive = FakeDrive({"/backup": []})
        FolderSynchronizer(drive).sync(self.root, "/backup")
        self.assertEqual(drive.created, [("/backup", "documents")])
        self.assertEqual(drive.uploaded, [("draft.txt", "/backup/documents")])

    def test_uploads_a_single_file(self):
        local_file = self.make_file("single.txt", 1_800_000_000)
        drive = FakeDrive({"/backup": []})

        FolderSynchronizer(drive).sync(local_file, "/backup")

        self.assertEqual(drive.uploaded, [("single.txt", "/backup")])

    def test_submillisecond_local_mtime_is_not_considered_newer(self):
        local_path = self.make_file("same.stl", 0)
        local_modified_at = datetime(
            2026, 2, 17, 9, 57, 39, 581223, tzinfo=timezone.utc
        )
        mtime_ns = (
            int(local_modified_at.replace(microsecond=0).timestamp()) * 1_000_000_000
            + local_modified_at.microsecond * 1_000
        )
        os.utime(local_path, ns=(mtime_ns, mtime_ns))
        remote_modified_at = datetime(
            2026, 2, 17, 9, 57, 39, 581000, tzinfo=timezone.utc
        )
        drive = FakeDrive(
            {"/backup": [RemoteNode("same.stl", "file", remote_modified_at)]}
        )
        messages = []

        FolderSynchronizer(drive, output=messages.append).sync(
            self.root, "/backup"
        )

        self.assertEqual(drive.uploaded, [])
        self.assertTrue(any("Up to date" in message for message in messages))
        up_to_date = next(
            message for message in messages if "Up to date" in message
        )
        self.assertTrue(up_to_date.startswith("\033[32m"))

    def test_dry_run_does_not_change_drive(self):
        self.make_file("new.txt", 1_800_000_000)
        self.make_file("updated.txt", 1_800_000_000)
        drive = FakeDrive(
            {
                "/backup": [
                    RemoteNode(
                        "updated.txt",
                        "file",
                        datetime.fromtimestamp(1_700_000_000, timezone.utc),
                        datetime.fromtimestamp(1_710_000_000, timezone.utc),
                    )
                ]
            }
        )
        nested = self.root / "documents"
        nested.mkdir()
        (nested / "draft.txt").write_text("draft", encoding="utf-8")
        messages = []
        log_file = self.root / "dry-run.log"
        FolderSynchronizer(
            drive,
            dry_run=True,
            output=messages.append,
            log_file=log_file,
        ).sync(self.root, "/backup")
        self.assertEqual(drive.uploaded, [])
        self.assertEqual(drive.created, [])
        self.assertTrue(any("draft.txt" in message for message in messages))
        log = log_file.read_text(encoding="utf-8")
        self.assertIn("Would create remote folder:", log)
        self.assertIn("Would upload new file:", log)
        self.assertIn(
            "Proton Drive modified: unavailable (no matching remote file)",
            log,
        )
        self.assertIn(
            f"{self.root / 'updated.txt'} -> /backup/updated.txt "
            "(local modified: 2027-01-15T08:00:00+00:00, "
            "Proton Drive modified: 2024-03-09T16:00:00+00:00, "
            "claimed modification time: 2023-11-14T22:13:20+00:00)",
            log,
        )

    def test_dry_run_output_color_codes_statuses(self):
        self.make_file("new.txt", 1_800_000_000)
        self.make_file("updated.txt", 1_800_000_000)
        drive = FakeDrive(
            {
                "/backup": [
                    RemoteNode(
                        "updated.txt",
                        "file",
                        datetime.fromtimestamp(1_700_000_000, timezone.utc),
                    )
                ]
            }
        )
        messages = []

        FolderSynchronizer(drive, dry_run=True, output=messages.append).sync(
            self.root, "/backup"
        )

        new_message = next(message for message in messages if "new file" in message)
        updated_message = next(
            message for message in messages if "newer local file" in message
        )
        self.assertTrue(new_message.startswith("\033[34m"))
        self.assertTrue(updated_message.startswith("\033[33m"))
        self.assertTrue(all(message.endswith("\033[0m") for message in messages if "\033[" in message))

    def test_refuses_to_overwrite_when_remote_timestamp_is_unavailable(self):
        self.make_file("same.txt", 1_800_000_000)
        drive = FakeDrive(
            {"/backup": [RemoteNode("same.txt", "file", None)]},
            {"/backup/same.txt": RemoteNode("same.txt", "file", None)},
        )
        with self.assertRaisesRegex(SyncError, "refusing to overwrite"):
            FolderSynchronizer(drive).sync(self.root, "/backup")
        self.assertEqual(drive.uploaded, [])

    def test_client_requests_json_and_revision_conflict_strategy(self):
        client = ProtonDriveClient("proton-drive")
        listing = json.dumps([{"name": "a.txt", "type": "file"}])
        with patch("proton_sync.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stderr = ""
            run.side_effect = [
                subprocess.CompletedProcess([], 0, listing, ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            self.assertEqual(client.list_folder("/backup"), [RemoteNode("a.txt", "file", None)])
            client.upload_file(Path("/tmp/a.txt"), "/backup")
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(calls[0], ["proton-drive", "fs", "list", "/backup", "--json"])
        self.assertIn("create-new-revision", calls[1])

    def test_listing_skips_and_warns_for_remote_entries_without_names(self):
        client = ProtonDriveClient("proton-drive")
        listing = json.dumps(
            [
                {"name": "readable.txt", "type": "file"},
                {"type": "file", "uid": "unreadable-name"},
            ]
        )
        messages = []
        with patch("proton_sync.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, listing, "")
            client.output = messages.append
            nodes = client.list_folder("/backup")

        self.assertEqual(nodes, [RemoteNode("readable.txt", "file", None)])
        self.assertEqual(len(messages), 1)
        self.assertIn("skipping an unrecognized remote item", messages[0])


if __name__ == "__main__":
    unittest.main()
