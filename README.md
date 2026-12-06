# Proton Drive folder backup

`proton_sync.py` backs up a local folder to an existing Proton Drive folder using
the Proton Drive CLI already included in this project. It is intentionally
one-way: it uploads local files but does not download, rename, or delete remote
files.

## Requirements

- Python 3.10 or later (standard library only)
- Proton Drive CLI 0.9.0 or a compatible version
- An authenticated Proton Drive CLI session

Log in once with:

```sh
./proton-drive auth login
```

## Usage

```sh
python3 proton_sync.py /path/to/local-folder /my-files/backup
```

You can also pass a single file; it is checked and uploaded to the specified
remote folder using the same name and update rules:

```sh
python3 proton_sync.py /path/to/local-file /my-files/backup
```

The remote destination must already exist. Preview actions without changing
Drive by adding `--dry-run`:

```sh
python3 proton_sync.py --dry-run /path/to/local-folder /my-files/backup
```

Dry-run messages are written to `dry-run.log` by default. Use `--log-file`
to choose another path:

```sh
python3 proton_sync.py --dry-run --log-file /tmp/proton-sync.log /path/to/local-folder /my-files/backup
```

Sync status lines are color-coded in terminal output: up-to-date files are
green, new files are blue, and newer local files to update are yellow.

The CLI executable is selected from `PROTON_DRIVE_CLI`, then `PATH`, then the
`proton-drive` binary beside the script. Override it with `--cli` if needed.

New local files are uploaded. For same-name files, the script uploads only when
the local modification time is newer than Proton Drive's modification time.
Uploads use Proton Drive's `create-new-revision` conflict strategy so updates
become revisions of the existing remote file. Files and folders that are newer
remotely, or have the same timestamp, are left unchanged. Symbolic links are
skipped. If the CLI does not provide a remote modification time, the script
refuses to overwrite that file.

The remote destination itself is not created automatically; missing
subdirectories inside it are created as needed. Remote-only files remain in
Drive. If Proton Drive lists an item without a readable name, it is skipped
with a warning because it cannot be matched safely to a local file.

Run the tests with:

```sh
python3 -m unittest -v
```
