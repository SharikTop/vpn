"""Authenticated, owner-triggered SQLite exports; no automatic live restore."""
import argparse
import getpass
import hashlib
import os
import re
import tempfile
from pathlib import Path

from services import security

MAX_BYTES = 16 * 1024 * 1024
KEY_ENV = "NORDKEY_BACKUP_KEY"
PATTERN = r"nordkey-[0-9]{8}T[0-9]{12}Z\.sqlite3\.fernet"


def cipher(key=None):
    from cryptography.fernet import Fernet
    key = os.getenv(KEY_ENV, "") if key is None else key
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}=", key):
        raise ValueError("Invalid backup key")
    return Fernet(key.encode("ascii"))


def key_status():
    try:
        if not os.getenv(KEY_ENV):
            return "missing"
        cipher()
        return "ready"
    except ImportError:
        return "dependency"
    except (ValueError, TypeError):
        return "invalid"


def exports(folder):
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if re.fullmatch(PATTERN, p.name)
                   and not p.is_symlink() and p.is_file()), reverse=True)


def bounded_read(path, limit):
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Backup size exceeds supported limit")
    return data


def write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def create(source, folder, key=None):
    f = cipher(key)
    security.verify_backup(source, source.parent)
    raw = bounded_read(source, MAX_BYTES)
    token = f.encrypt(raw)
    if f.decrypt(token) != raw:
        raise RuntimeError("Encryption verification failed")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    target = folder / (source.name + ".fernet")
    with tempfile.TemporaryDirectory(prefix=".export-", dir=folder) as temp:
        staging = Path(temp) / "encrypted"
        write_new(staging, token)
        # A hard link publishes the complete file without replacing an existing one.
        os.link(staging, target)
    for old in exports(folder)[7:]:
        old.unlink()
    return target, hashlib.sha256(token).hexdigest()


def verified_data(path, key=None):
    if not re.fullmatch(PATTERN, path.name) or path.is_symlink():
        raise ValueError("Not a NordKey encrypted export")
    token = bounded_read(path, 2 * MAX_BYTES)
    raw = cipher(key).decrypt(token)
    if len(raw) > MAX_BYTES:
        raise ValueError("Backup size exceeds supported limit")
    with tempfile.TemporaryDirectory(prefix="nordkey-check-") as temp:
        folder = Path(temp)
        source = folder / path.name.removesuffix(".fernet")
        write_new(source, raw)
        result = security.verify_backup(source, folder)
    return raw, result, hashlib.sha256(token).hexdigest()


def restore_copy(path, destination, key=None):
    raw, result, digest = verified_data(path, key)
    write_new(destination, raw)
    return result, digest


def main():
    parser = argparse.ArgumentParser(description="Check or decrypt a NordKey backup into a NEW file.")
    parser.add_argument("action", choices=["check", "restore-copy"])
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path, nargs="?")
    args = parser.parse_args()
    if (args.action == "restore-copy") != bool(args.destination):
        parser.error("restore-copy requires a new destination; check does not")
    key = os.getenv(KEY_ENV) or getpass.getpass("Backup key (hidden): ")
    try:
        if args.action == "check":
            _, result, digest = verified_data(args.source, key)
        else:
            result, digest = restore_copy(args.source, args.destination, key)
    except Exception:
        parser.exit(1, "Verification/restore failed (key, file, size, database or destination).\n")
    print("Verified:", result["name"], "SHA256:", digest)


if __name__ == "__main__":
    main()
