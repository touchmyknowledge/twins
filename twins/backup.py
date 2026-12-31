"""Apply a plan with a backup and a manifest, and roll a manifest back."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil

from twins.plan import TWINS_BRIDGES, Link, state_of
from twins.unmerge import HOOK_FILES, SERVER_FILES, create_clean_text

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
        if path.name in (*HOOK_FILES, *SERVER_FILES):
            entry["written"] = str(directory / f"{index:04d}.written")
            write_new(
                Path(entry["written"]),
                content.encode(),
                PRIVATE,
            )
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


def clean_changed(path, entry, directory, problems):
    """Take the parts of Twins out of a file the user changed; return the lists of the report it belongs to."""
    if path.is_symlink() or not path.is_file():
        return ["kept"]
    data = path.read_bytes()
    try:
        current = data.decode()
        original = Path(entry["backup"]).read_text() if "backup" in entry else ""
        written = Path(entry["written"]).read_text() if "written" in entry else None
    except UnicodeDecodeError:
        problems.append(f"{path}: not UTF-8, so Twins could not look for its parts")
        return ["kept"]
    line_end = "\r\n" if "\r\n" in current else "\n"
    current = current.replace("\r\n", "\n")
    try:
        text, has_leftovers = create_clean_text(
            path.name,
            original,
            written,
            current,
        )
    except (ValueError, AttributeError, TypeError, KeyError) as error:
        problems.append(f"{path}: Twins could not take its parts out ({type(error).__name__})")
        return ["kept"]
    if text == current:
        return ["kept"]
    write_new(
        directory / f"{secrets.token_hex(8)}.before-rollback",
        data,
        PRIVATE,
    )
    if path.read_bytes() != data:
        raise RuntimeError(f"{path} changed during the rollback")
    replace_with(
        path,
        text.replace("\n", line_end),
        path,
        False,
    )
    return ["cleaned", "kept"] if has_leftovers else ["cleaned"]


def is_bridge_in_use(path, kept):
    """True when `path` is a bridge, or a file beside it, that a settings file left as it is still names."""
    files = [Path(item) for item in kept]
    bridges = [bridge for bridge in TWINS_BRIDGES if Path(f"{path.parent.parent}{bridge}").exists()]
    texts = [item.read_text(errors="replace").replace("\\/", "/") for item in files if item.is_file()]
    return path.parent.name == "twins" and any(bridge in text for bridge in bridges for text in texts)


def is_policy_in_use(path):
    """True for the limit of a skill that stays: its adapter is of an earlier apply or the user changed it."""
    if path.name != "openai.yaml" or not (path.parent.parent / "SKILL.md").exists():
        return False
    return "allow_implicit_invocation: false" in path.read_text(errors="replace")


def find_done(directory):
    """The paths an earlier rollback of this backup has finished with."""
    store = directory / DONE
    if not store.is_file():
        return set()
    earlier = json.loads(store.read_text())
    done = [path for key in ("restored", "removed", "cleaned", "already") for path in earlier.get(key, [])]
    return set(done) - set(earlier.get("kept", []))


def rollback(home, backup=None):
    """Restore what Twins wrote; in a file changed since, remove only the parts of Twins or keep and report it."""
    directory = Path(backup) if backup else latest_backup(home)
    manifest = json.loads((directory / "manifest.json").read_text())
    result = {"backup": str(directory), "restored": [], "removed": [], "cleaned": [], "kept": [], "already": [], "problems": []}
    done = find_done(directory)
    for entry in reversed(manifest["entries"]):
        path = Path(entry["path"])
        current = state_of(path)
        if current == original_state(entry):
            result["already"].append(str(path))
            continue
        if current != written_state(entry) and str(path) in done:
            result["already"].append(str(path))
            continue
        if current != written_state(entry):
            for key in clean_changed(path, entry, directory, result["problems"]):
                result[key].append(str(path))
            continue
        if is_policy_in_use(path) or (entry["created"] and is_bridge_in_use(path, result["kept"])):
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
