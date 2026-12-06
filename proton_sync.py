#!/usr/bin/env python3
"""Back up a local folder to Proton Drive using the Proton Drive CLI."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


class SyncError(Exception):
    """Raised when a sync cannot safely continue."""


class _MissingRemoteNameError(SyncError):
    """Raised when a listed remote node has no usable name."""


ANSI_GREEN = "\033[32m"
ANSI_BLUE = "\033[34m"
ANSI_YELLOW = "\033[33m"
ANSI_RESET = "\033[0m"


def _colorize_log_message(message: str) -> str:
    if "Up to date" in message:
        color = ANSI_GREEN
    elif "new file" in message:
        color = ANSI_BLUE
    elif "newer local file" in message:
        color = ANSI_YELLOW
    else:
        return message
    return f"{color}{message}{ANSI_RESET}"


@dataclass(frozen=True)
class RemoteNode:
    name: str
    kind: str
    modified_at: datetime | None
    proton_modified_at: datetime | None = None


def _find_nodes(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        if not all(isinstance(item, dict) for item in payload):
            raise SyncError("Drive listing contains an invalid node entry.")
        return payload
    if isinstance(payload, dict):
        for key in ("nodes", "items", "children", "entries", "files"):
            value = payload.get(key)
            if isinstance(value, list):
                return _find_nodes(value)
        for key in ("data", "result"):
            if key in payload:
                try:
                    return _find_nodes(payload[key])
                except SyncError:
                    pass
        if any(key in payload for key in ("name", "filename", "displayName")):
            return [payload]
    raise SyncError("Could not recognize the JSON format returned by Proton Drive.")


def _walk_mappings(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        # Proton Drive timestamps may be expressed in seconds or milliseconds.
        seconds = value / 1000 if abs(value) >= 100_000_000_000 else value
        try:
            parsed = datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        try:
            numeric = float(value)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return _parse_timestamp(numeric)
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _truncate_to_milliseconds(value: datetime) -> datetime:
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


def _timestamp_from_mappings(
    mappings: list[dict[str, Any]], keys: tuple[str, ...]
) -> datetime | None:
    for mapping in mappings:
        for key in keys:
            if key in mapping:
                timestamp = _parse_timestamp(mapping[key])
                if timestamp is not None:
                    return timestamp
    return None


def _matching_remote_node(
    remote_nodes: list[RemoteNode], local_name: str, remote_folder: str
) -> RemoteNode | None:
    matches = [node for node in remote_nodes if node.name == local_name]
    if len(matches) > 1:
        raise SyncError(
            f"Multiple Proton Drive items are named {local_name!r} in {remote_folder!r}."
        )
    return matches[0] if matches else None


def _remote_node(
    raw: dict[str, Any],
    *,
    fallback_name: str | None = None,
    fallback_kind: str | None = None,
) -> RemoteNode:
    mappings = list(_walk_mappings(raw))
    name = fallback_name
    for mapping in mappings:
        for key in ("name", "filename", "displayName"):
            value = mapping.get(key)
            if isinstance(value, dict) and value.get("ok") is True:
                value = value.get("value")
            if isinstance(value, str) and value:
                name = value
                break
        if name:
            break
    if not name:
        fields = ", ".join(sorted(raw)) or "(none)"
        raise _MissingRemoteNameError(
            f"A Proton Drive node has no recognizable name (available fields: {fields})."
        )

    kind = fallback_kind
    for mapping in mappings:
        for key in ("type", "nodeType", "node_type", "kind", "category"):
            value = mapping.get(key)
            if isinstance(value, str):
                normalized = value.lower().rsplit(".", 1)[-1]
                if normalized in ("file", "folder", "album", "photo"):
                    kind = normalized
                    break
        if kind in ("file", "folder", "album", "photo"):
            break
        if mapping.get("isFolder") is True or mapping.get("isDirectory") is True:
            kind = "folder"
            break
        if mapping.get("isFile") is True:
            kind = "file"
            break
    if kind not in ("file", "folder", "album", "photo"):
        raise SyncError(f"Could not determine the type of remote node {name!r}.")

    proton_modified_at = _timestamp_from_mappings(mappings, ("modificationTime",))
    modified_at = _timestamp_from_mappings(
        mappings,
        (
            "claimedModificationTime",
            "lastModifiedTime",
            "lastModified",
            "modifiedAt",
            "modifiedTime",
            "updatedAt",
            "mtime",
        ),
    )
    return RemoteNode(name, kind, modified_at, proton_modified_at)


def _escape_remote_name(name: str) -> str:
    return name.replace("\\", "\\\\").replace("/", "\\/")


def _remote_child_path(parent: str, name: str) -> str:
    return f"{parent.rstrip('/')}/{_escape_remote_name(name)}"


class ProtonDriveClient:
    def __init__(self, executable: str, output: Callable[[str], None] = print):
        self.executable = executable
        self.output = output

    def _run(self, args: list[str], *, json_output: bool = False) -> Any:
        command = [self.executable, *args]
        if json_output:
            command.append("--json")
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False)
        except OSError as error:
            raise SyncError(f"Could not run Proton Drive CLI {self.executable!r}: {error}") from error
        if result.returncode:
            details = result.stderr.strip() or result.stdout.strip()
            message = f"Proton Drive CLI failed (exit {result.returncode}): {' '.join(command)}"
            if details:
                message += f"\n{details}"
            raise SyncError(message)
        if result.stderr.strip():
            self.output(result.stderr.strip())
        if not json_output:
            if result.stdout.strip():
                self.output(result.stdout.strip())
            return None
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise SyncError(f"Proton Drive CLI returned invalid JSON for {' '.join(command)}.") from error

    def list_folder(self, remote_path: str) -> list[RemoteNode]:
        payload = self._run(["fs", "list", remote_path], json_output=True)
        nodes = []
        for raw in _find_nodes(payload):
            try:
                nodes.append(_remote_node(raw))
            except _MissingRemoteNameError as error:
                self.output(f"Warning: skipping an unrecognized remote item: {error}")
        return nodes

    def get_info(self, remote_path: str, node: RemoteNode) -> RemoteNode:
        payload = self._run(["fs", "info", remote_path], json_output=True)
        if not isinstance(payload, dict):
            raise SyncError(f"Could not read metadata for remote file {remote_path!r}.")
        return _remote_node(payload, fallback_name=node.name, fallback_kind=node.kind)

    def create_folder(self, parent_path: str, name: str) -> None:
        self._run(["fs", "create-folder", parent_path, name])

    def upload_file(self, local_path: Path, remote_parent: str) -> None:
        self._run(
            [
                "fs",
                "upload",
                "--file-conflict-strategy",
                "create-new-revision",
                "--folder-conflict-strategy",
                "merge",
                str(local_path),
                remote_parent,
            ]
        )


class FolderSynchronizer:
    def __init__(
        self,
        client: ProtonDriveClient,
        *,
        dry_run: bool = False,
        output: Callable[[str], None] = print,
        log_file: str | Path | None = None,
    ):
        self.client = client
        self.dry_run = dry_run
        self.output = output
        self.log_file = Path(log_file) if log_file is not None else None
        self._log_handle = None

    def _emit(self, message: str) -> None:
        self.output(_colorize_log_message(message))
        if self.dry_run and message.startswith("Would ") and self._log_handle is not None:
            self._log_handle.write(message + "\n")

    def sync(self, local_folder: Path, remote_folder: str) -> None:
        if not local_folder.is_dir() and not local_folder.is_file():
            raise SyncError(
                f"Local path does not exist or is not a file or directory: {local_folder}"
            )
        if self.dry_run and self.log_file is not None:
            try:
                with self.log_file.open("w", encoding="utf-8") as self._log_handle:
                    self._sync_path(local_folder, remote_folder)
            finally:
                self._log_handle = None
        else:
            self._sync_path(local_folder, remote_folder)

    def _sync_path(self, local_path: Path, remote_folder: str) -> None:
        if local_path.is_dir():
            self._sync_folder(local_path, remote_folder)
        elif local_path.is_symlink():
            self._emit(f"Skipping symbolic link: {local_path}")
        else:
            self._sync_file(local_path, remote_folder)

    def _sync_folder(
        self,
        local_folder: Path,
        remote_folder: str,
        remote_nodes: list[RemoteNode] | None = None,
    ) -> None:
        if remote_nodes is None:
            remote_nodes = self.client.list_folder(remote_folder)
        for local_path in sorted(local_folder.iterdir(), key=lambda path: path.name):
            if local_path.is_symlink():
                self._emit(f"Skipping symbolic link: {local_path}")
                continue
            if local_path.is_dir():
                remote_node = _matching_remote_node(
                    remote_nodes, local_path.name, remote_folder
                )
                remote_path = _remote_child_path(remote_folder, local_path.name)
                if remote_node is not None and remote_node.kind != "folder":
                    raise SyncError(
                        f"Cannot sync local folder {local_path} because a remote {remote_node.kind} "
                        "has that name."
                    )
                if remote_node is None:
                    self._emit(f"{'Would create' if self.dry_run else 'Creating'} remote folder: {remote_path}")
                    if self.dry_run:
                        self._sync_folder(local_path, remote_path, [])
                        continue
                    self.client.create_folder(remote_folder, local_path.name)
                    self._sync_folder(local_path, remote_path)
                    continue
                self._sync_folder(local_path, remote_path)
                continue

            if not local_path.is_file():
                self._emit(f"Skipping non-regular file: {local_path}")
                continue
            self._sync_file(local_path, remote_folder, remote_nodes)

    def _sync_file(
        self,
        local_path: Path,
        remote_folder: str,
        remote_nodes: list[RemoteNode] | None = None,
    ) -> None:
        if remote_nodes is None:
            remote_nodes = self.client.list_folder(remote_folder)
        remote_node = _matching_remote_node(
            remote_nodes, local_path.name, remote_folder
        )
        remote_path = _remote_child_path(remote_folder, local_path.name)
        local_modified_at = datetime.fromtimestamp(local_path.stat().st_mtime, tz=timezone.utc)

        if remote_node is not None and remote_node.kind != "file":
            raise SyncError(
                f"Cannot sync local file {local_path} because a remote {remote_node.kind} "
                "has that name."
            )
        if remote_node is None:
            self._upload(
                local_path,
                remote_folder,
                "new file",
                local_modified_at=local_modified_at,
            )
            return

        if remote_node.modified_at is None:
            remote_node = self.client.get_info(remote_path, remote_node)
        if remote_node.modified_at is None:
            raise SyncError(
                f"Proton Drive did not provide a modification time for {remote_path!r}; "
                "refusing to overwrite it without confirming the local file is newer."
            )
        local_comparison_at = _truncate_to_milliseconds(local_modified_at)
        remote_comparison_at = _truncate_to_milliseconds(remote_node.modified_at)
        if local_comparison_at > remote_comparison_at:
            self._upload(
                local_path,
                remote_folder,
                "newer local file",
                local_modified_at=local_modified_at,
                claimed_modified_at=remote_node.modified_at,
                proton_modified_at=remote_node.proton_modified_at,
            )
        else:
            proton_modified = (
                remote_node.proton_modified_at.isoformat()
                if remote_node.proton_modified_at is not None
                else "unavailable"
            )
            self._emit(
                f"Up to date; leaving remote file unchanged: {remote_path} "
                f"(local modified: {local_modified_at.isoformat()}, "
                f"Proton Drive modified: {proton_modified}, "
                f"claimed modification time: {remote_node.modified_at.isoformat()})"
            )

    def _upload(
        self,
        local_path: Path,
        remote_folder: str,
        reason: str,
        *,
        local_modified_at: datetime,
        claimed_modified_at: datetime | None = None,
        proton_modified_at: datetime | None = None,
    ) -> None:
        remote_path = _remote_child_path(remote_folder, local_path.name)
        details = f"local modified: {local_modified_at.isoformat()}"
        if proton_modified_at is not None:
            details += f", Proton Drive modified: {proton_modified_at.isoformat()}"
        else:
            details += ", Proton Drive modified: unavailable"
        if claimed_modified_at is not None:
            details += f", claimed modification time: {claimed_modified_at.isoformat()}"
        elif reason == "new file":
            details += " (no matching remote file)"
        self._emit(
            f"{'Would upload' if self.dry_run else 'Uploading'} {reason}: "
            f"{local_path} -> {remote_path} ({details})"
        )
        if not self.dry_run:
            self.client.upload_file(local_path, remote_folder)


def _default_cli() -> str:
    configured = os.environ.get("PROTON_DRIVE_CLI")
    if configured:
        return configured
    on_path = shutil.which("proton-drive")
    if on_path:
        return on_path
    bundled = Path(__file__).with_name("proton-drive")
    return str(bundled) if bundled.is_file() else "proton-drive"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Back up new and newer local files to Proton Drive without deleting remote files."
    )
    parser.add_argument("local_folder", type=Path, help="Local folder or file to back up")
    parser.add_argument("remote_folder", help="Existing Proton Drive folder, for example /my-files/backup")
    parser.add_argument(
        "--cli",
        default=_default_cli(),
        help="Proton Drive CLI executable (default: PROTON_DRIVE_CLI, PATH, or bundled binary)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without modifying Drive")
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Write dry-run messages to this file (default: dry-run.log)",
    )
    arguments = parser.parse_args(argv)
    log_file = arguments.log_file
    if log_file is None and arguments.dry_run:
        log_file = Path("dry-run.log")
    try:
        FolderSynchronizer(
            ProtonDriveClient(arguments.cli),
            dry_run=arguments.dry_run,
            log_file=log_file,
        ).sync(arguments.local_folder, arguments.remote_folder)
    except SyncError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
