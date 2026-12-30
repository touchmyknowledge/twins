"""Apply a plan with a backup and a manifest, and roll a manifest back."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil

from twins.plan import Link, state_of

BACKUPS = Path(".twins/backups")
DONE = "rolled-back.json"
PRIVATE = 0o600
ORDINARY = 0o666


class ApplyError(RuntimeError):
    def __init__(self, message, backup):
        super().__init__(message)
        self.backup = backup


def digest(data):
    return hashlib.sha256(data).hexdigest()


def swap_in(path, create, finish):
    """Make a new file beside `path`, finish it, move it over; remove only what this call created."""
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.twins-tmp")
    create(temporary)
    try:
        finish(temporary)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_new(
    path,
    data,
    mode,
):
    """Create `path` with `mode` less the umask; fail when anything is already there."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with open(descriptor, "wb") as file:
            file.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def missing_parents(path):
    missing = []
    parent = path.parent
    while not parent.exists():
        missing.append(str(parent))
        parent = parent.parent
    return list(reversed(missing))


def replace_with(
    path,
    content,
    original,
    private,
):
    def create(temporary):
        if isinstance(content, Link):
            temporary.symlink_to(content.target)
            return
        write_new(
            temporary,
            content.encode(),
            PRIVATE if private or original is not None else ORDINARY,
        )

    def finish(temporary):
        if original is not None and not isinstance(content, Link):
            shutil.copymode(original, temporary)

    swap_in(
        path,
        create,
        finish,
    )


def restore(path, backup):
    data = Path(backup).read_bytes()

    def create(temporary):
        write_new(
            temporary,
            data,
            PRIVATE,
        )

    def finish(temporary):
        shutil.copystat(backup, temporary)

    swap_in(
        path,
        create,
        finish,
    )


def apply(plan, home):
    """Write every planned path; the manifest names each backup before its file changes."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    directory = home / BACKUPS / f"{stamp}-{plan.direction}"
    directory.mkdir(
        mode=0o700,
        parents=True,
        exist_ok=False,
    )
    try:
        write_all(plan, directory, stamp)
    except ApplyError:
        raise
    except (OSError, ValueError) as error:
        raise ApplyError(f"{type(error).__name__}: {error}", directory) from error
    return directory


def write_all(plan, directory, stamp):
    manifest = {"direction": plan.direction, "created": stamp, "entries": []}
    store = directory / "manifest.json"
    store.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    for index, (path, content) in enumerate(plan.writes.items()):
        if state_of(path) != plan.read_states.get(path):
            raise ApplyError(f"{path} changed after the plan was made; nothing was written to it", directory)
        entry = {"path": str(path), "created": not path.exists(), "directories": missing_parents(path)}
        if isinstance(content, Link):
            entry["symlink_target"] = str(content.target)
        else:
            entry["sha256"] = digest(content.encode())
        if not entry["created"]:
            saved = directory / f"{index:04d}"
            shutil.copy2(path, saved)
            entry["backup"] = str(saved)
        manifest["entries"].append(entry)
        store.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_with(
            path,
            content,
            None if entry["created"] else path,
            path in plan.private,
        )
        if state_of(path) != written_state(entry):
            raise ApplyError(f"Read-back check failed for {path}", directory)


def written_state(entry):
    if "symlink_target" in entry:
        return ("link", entry["symlink_target"])
    return ("file", entry["sha256"])


def original_state(entry):
    if entry["created"]:
        return None
    return ("file", digest(Path(entry["backup"]).read_bytes()))


def latest_backup(home):
    root = home / BACKUPS
    candidates = sorted(
        item for item in (root.iterdir() if root.is_dir() else [])
        if (item / "manifest.json").is_file() and not (item / DONE).exists()
    )
    if not candidates:
        raise FileNotFoundError(f"No backup to roll back under {root}")
    return candidates[-1]


def rollback(home, backup=None):
    """Restore what Twins wrote; keep and report every file changed since."""
    directory = Path(backup) if backup else latest_backup(home)
    manifest = json.loads((directory / "manifest.json").read_text())
    result = {"backup": str(directory), "restored": [], "removed": [], "kept": [], "already": []}
    for entry in reversed(manifest["entries"]):
        path = Path(entry["path"])
        current = state_of(path)
        if current == original_state(entry):
            result["already"].append(str(path))
            continue
        if current != written_state(entry):
            result["kept"].append(str(path))
            continue
        if entry["created"]:
            path.unlink()
            result["removed"].append(str(path))
            continue
        restore(path, entry["backup"])
        if state_of(path) != original_state(entry):
            raise RuntimeError(f"Read-back check failed while restoring {path}")
        result["restored"].append(str(path))
    remove_empty_directories(manifest["entries"])
    (directory / DONE).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


def remove_empty_directories(entries):
    created = {folder for entry in entries for folder in entry["directories"]}
    for folder in sorted(created, key=len, reverse=True):
        try:
            Path(folder).rmdir()
        except OSError:
            continue
