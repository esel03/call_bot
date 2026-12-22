"""Offline export and restore of a dedicated Agrobot Compose state volume."""
import argparse
from contextlib import closing
import fcntl
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile

ROOT = Path("/state")
MAIN = "session.sqlite"
STOCK = r"\.stock-[0-9a-f]{32}/catalog\.sqlite3"
LIMIT = 2 * 1024**3


def database(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3))


def validate(folder, names):
    if MAIN not in names:
        raise ValueError("Missing session database")
    for name in names:
        path = folder / name
        with database(path) as db:
            # Agrobot indexes use built-in json_extract, marked unsafe in older
            # SQLite builds under trusted_schema=OFF. Accept only own backups.
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Integrity check failed")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Foreign key check failed")
            if name == MAIN:
                db.execute("SELECT campaign_id FROM web_campaigns LIMIT 0")
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                                  "AND name='web_stock_catalogs'").fetchone():
                    continue
                required = {f".stock-{key}/catalog.sqlite3" for key, in
                            db.execute("SELECT folder_key FROM web_stock_catalogs")}
                if not required.issubset(names):
                    raise ValueError("Missing linked stock database")


def snapshot(temp):
    names = {MAIN}
    for path in ROOT.iterdir():
        if path.is_symlink():
            raise ValueError("Unexpected link")
        if path.is_dir() and re.fullmatch(r"\.stock-[0-9a-f]{32}", path.name):
            names.add(path.name + "/catalog.sqlite3")
    allowed = {"app.lock", temp.name}
    for name in names:
        allowed.add(str(Path(name).parent))
        allowed.update(name + ext for ext in ("", "-wal", "-shm", "-journal"))
    for path in ROOT.rglob("*"):
        if (path.is_symlink() or path.relative_to(ROOT).as_posix() not in allowed
                or not (path.is_file() or path.is_dir())):
            raise ValueError("Unexpected object in state volume")
    deadline = time.monotonic() + 120

    def progress(*_):
        if time.monotonic() > deadline:
            raise TimeoutError("Snapshot timed out")

    for name in sorted(names):
        source, target = ROOT / name, temp / name
        if not source.is_file():
            raise ValueError("Missing source database")
        target.parent.mkdir(exist_ok=True)
        with database(source) as src, closing(sqlite3.connect(target)) as dst:
            src.backup(dst, pages=128, progress=progress, sleep=0.05)
    if sum((temp / name).stat().st_size for name in names) > LIMIT:
        raise ValueError("Snapshot exceeds 2 GiB")
    validate(temp, names)
    if sys.stdout.isatty():
        raise ValueError("Redirect stdout into a new private file")
    with zipfile.ZipFile(sys.stdout.buffer, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for name in sorted(names):
            out.write(temp / name, name)
    return len(names)


def restore(temp):
    if any(p not in (temp, ROOT / "app.lock") for p in ROOT.iterdir()):
        raise ValueError("Restore requires a new empty volume")
    bundle = temp / "input.zip"
    with bundle.open("xb") as target:
        while chunk := sys.stdin.buffer.read(1024**2):
            if target.tell() + len(chunk) > LIMIT + 16 * 1024**2:
                raise ValueError("Archive too large")
            target.write(chunk)
    with zipfile.ZipFile(bundle) as src:
        names = set(src.namelist())
        if len(names) != len(src.infolist()) or sum(i.file_size for i in src.infolist()) > LIMIT:
            raise ValueError("Invalid archive")
        for name in sorted(names):
            if name != MAIN and not re.fullmatch(STOCK, name):
                raise ValueError("Invalid entry")
            target = temp / name
            target.parent.mkdir(exist_ok=True)
            with src.open(name) as stream, target.open("xb") as out:
                shutil.copyfileobj(stream, out)
    validate(temp, names)
    # Install main last. No overwrites even if a concurrent process ignores app.lock.
    for name in sorted(names, key=lambda n: n == MAIN):
        dest = ROOT / name
        dest.parent.mkdir(exist_ok=True)
        os.link(temp / name, dest)
    return len(names)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore"))
    action = parser.parse_args().action
    os.umask(0o077)
    with open(ROOT / "app.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            count = (snapshot if action == "backup" else restore)(Path(folder))
    print(f"PASS {action} SQLite integrity and foreign keys, databases={count}", file=sys.stderr)
