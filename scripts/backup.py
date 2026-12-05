"""
Encrypted backups, restore, and a restore TEST (2.17, OPS1).

    python -m scripts.backup create  --out /backups
    python -m scripts.backup verify  /backups/ulterior-20261201T020000Z.ubk [--scratch-database-url URL]
    python -m scripts.backup restore /backups/ulterior-....ubk --database-url URL --evidence-dir DIR --yes
    python -m scripts.backup prune   --dir /backups --keep-days 30

A backup is the database (pg_dump custom format, or the SQLite file) plus the
evidence folder, encrypted with AES-256-GCM under a key derived (scrypt) from
BACKUP_PASSPHRASE. It is written in authenticated chunks, each bound to its
position and to whether it is the last one, so a truncated, reordered or
edited backup fails to decrypt rather than restoring something partial.

`verify` is the restore proof: it decrypts the backup, restores it into a
SCRATCH database (a temporary SQLite file, or --scratch-database-url for
PostgreSQL) and a scratch folder, then checks
  * every table has the row count recorded when the backup was made, and
  * every finished audit's evidence still matches its fingerprints
    (app/integrity.verify_manifest) -- screenshots and findings together.
It prints a report and exits non-zero on any mismatch. Run it on a schedule
and keep the reports: "backups exist" is not evidence; "this backup was
restored and checked on <date>" is.

Deletion and backups: an audit deleted today still exists in older backups
until they are pruned. `prune --keep-days` must be no longer than the
retention promised to customers (docs/security/data-retention.md).
"""
import argparse
import datetime as dt
import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MAGIC = b"UBK1"
CHUNK = 8 * 1024 * 1024
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1


class BackupError(Exception):
    pass


# ------------------------------------------------------------------ crypto

def _key(passphrase: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P).derive(passphrase.encode("utf-8"))


def _passphrase() -> str:
    p = os.environ.get("BACKUP_PASSPHRASE", "")
    if len(p) < 16:
        raise BackupError("Set BACKUP_PASSPHRASE (16+ characters) -- store it apart from the backups.")
    return p


def encrypt_file(src: str, dst: str, passphrase: str) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, base = os.urandom(16), os.urandom(8)
    aes = AESGCM(_key(passphrase, salt))
    size = os.path.getsize(src)
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        fout.write(MAGIC + salt + base)
        index, done = 0, 0
        while True:
            chunk = fin.read(CHUNK)
            done += len(chunk)
            last = done >= size
            nonce = base + struct.pack(">I", index)
            aad = MAGIC + struct.pack(">I?", index, last)
            ct = aes.encrypt(nonce, chunk, aad)
            fout.write(struct.pack(">I?", len(ct), last) + ct)
            index += 1
            if last:
                break


def decrypt_file(src: str, dst: str, passphrase: str) -> None:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        head = fin.read(28)
        if len(head) != 28 or head[:4] != MAGIC:
            raise BackupError("Not an Ulterior backup (bad header).")
        salt, base = head[4:20], head[20:28]
        aes = AESGCM(_key(passphrase, salt))
        index = 0
        while True:
            hdr = fin.read(5)
            if len(hdr) != 5:
                raise BackupError("Backup is truncated.")
            n, last = struct.unpack(">I?", hdr)
            ct = fin.read(n)
            if len(ct) != n:
                raise BackupError("Backup is truncated.")
            try:
                pt = aes.decrypt(base + struct.pack(">I", index), ct, MAGIC + struct.pack(">I?", index, last))
            except InvalidTag:
                raise BackupError("Backup failed authentication (wrong passphrase, or the file was altered).")
            fout.write(pt)
            index += 1
            if last:
                if fin.read(1):
                    raise BackupError("Unexpected data after the last chunk.")
                break


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ------------------------------------------------------------------ database

def _db_kind(url: str) -> str:
    if url.startswith("sqlite"):
        return "sqlite"
    if url.startswith("postgres"):
        return "postgresql"
    raise BackupError(f"Unsupported database URL scheme: {url.split(':', 1)[0]}")


def _sqlite_path(url: str) -> str:
    return url.split("sqlite:///", 1)[1].split("?", 1)[0]


def _pg_url(url: str) -> str:
    # libpq tools want postgresql://, not SQLAlchemy's postgresql+psycopg2://
    return "postgresql://" + url.split("://", 1)[1]


def table_counts(url: str) -> dict:
    from sqlalchemy import create_engine, inspect, text
    eng = create_engine(url)
    try:
        with eng.connect() as conn:
            names = inspect(conn).get_table_names()
            return {t: conn.execute(text(f'SELECT COUNT(*) FROM "{t}"')).scalar() for t in sorted(names)}
    finally:
        eng.dispose()


def dump_database(url: str, out_path: str) -> None:
    kind = _db_kind(url)
    if kind == "sqlite":
        src = sqlite3.connect(_sqlite_path(url))
        dst = sqlite3.connect(out_path)
        with dst:
            src.backup(dst)          # a consistent copy even while the app writes
        src.close()
        dst.close()
    else:
        subprocess.run(["pg_dump", "--format=custom", "--no-owner", "--no-privileges",
                        f"--dbname={_pg_url(url)}", "-f", out_path], check=True)


def restore_database(url: str, dump_path: str, kind: str) -> None:
    if kind == "sqlite":
        target = _sqlite_path(url)
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        shutil.copyfile(dump_path, target)
    else:
        subprocess.run(["pg_restore", "--clean", "--if-exists", "--no-owner", "--no-privileges",
                        f"--dbname={_pg_url(url)}", dump_path], check=True)


# ------------------------------------------------------------------ commands

def create(out_dir: str, database_url: str, evidence_dir: str) -> str:
    passphrase = _passphrase()
    os.makedirs(out_dir, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with tempfile.TemporaryDirectory() as work:
        dump = os.path.join(work, "database.dump")
        dump_database(database_url, dump)
        ev = os.path.join(work, "evidence.tar.gz")
        with tarfile.open(ev, "w:gz") as tar:
            if os.path.isdir(evidence_dir):
                for name in sorted(os.listdir(evidence_dir)):
                    if name.endswith(".tmp"):
                        continue          # unfinished attempts are not evidence
                    tar.add(os.path.join(evidence_dir, name), arcname=name)
        manifest = {
            "format": "ulterior-backup/1", "created_at": stamp, "database": _db_kind(database_url),
            "table_counts": table_counts(database_url),
            "database_sha256": _sha256(dump), "evidence_sha256": _sha256(ev),
            "evidence_status": evidence_statuses(database_url, evidence_dir),
        }
        bundle = os.path.join(work, "bundle.tar")
        with tarfile.open(bundle, "w") as tar:
            data = json.dumps(manifest, indent=2).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            tar.add(dump, arcname="database.dump")
            tar.add(ev, arcname="evidence.tar.gz")
        target = os.path.join(out_dir, f"ulterior-{stamp}.ubk")
        encrypt_file(bundle, target + ".part", passphrase)
        os.replace(target + ".part", target)
    os.chmod(target, 0o600)
    return target


def _open_bundle(path: str, work: str) -> dict:
    bundle = os.path.join(work, "bundle.tar")
    decrypt_file(path, bundle, _passphrase())
    with tarfile.open(bundle) as tar:
        for member in tar.getmembers():
            if member.name not in ("manifest.json", "database.dump", "evidence.tar.gz") or not member.isfile():
                raise BackupError(f"Unexpected entry in backup: {member.name!r}")
        _safe_extract(tar, work)
    manifest = json.load(open(os.path.join(work, "manifest.json"), encoding="utf-8"))
    if _sha256(os.path.join(work, "database.dump")) != manifest["database_sha256"]:
        raise BackupError("Database dump does not match its checksum.")
    if _sha256(os.path.join(work, "evidence.tar.gz")) != manifest["evidence_sha256"]:
        raise BackupError("Evidence archive does not match its checksum.")
    return manifest


def _safe_extract(tar, dest: str) -> None:
    """Extract only regular files and folders, never outside `dest` (no
    absolute paths, "..", links or devices) -- on every Python version."""
    root = os.path.realpath(dest)
    for m in tar.getmembers():
        target = os.path.realpath(os.path.join(dest, m.name))
        if not (m.isfile() or m.isdir()) or os.path.isabs(m.name) or not (
                target == root or target.startswith(root + os.sep)):
            raise BackupError(f"Refusing unsafe entry in archive: {m.name!r}")
    try:
        tar.extractall(dest, filter="data")
    except TypeError:                      # Python without extraction filters
        tar.extractall(dest)


def _extract_evidence(work: str, evidence_dir: str) -> None:
    os.makedirs(evidence_dir, exist_ok=True)
    with tarfile.open(os.path.join(work, "evidence.tar.gz")) as tar:
        _safe_extract(tar, evidence_dir)


def restore(path: str, database_url: str, evidence_dir: str) -> dict:
    with tempfile.TemporaryDirectory() as work:
        manifest = _open_bundle(path, work)
        if _db_kind(database_url) != manifest["database"]:
            raise BackupError(f"This backup is a {manifest['database']} database; the target is not.")
        restore_database(database_url, os.path.join(work, "database.dump"), manifest["database"])
        _extract_evidence(work, evidence_dir)
    return manifest


def verify(path: str, scratch_database_url: str = None) -> dict:
    """Restore into scratch space and check everything. Returns the report."""
    report = {"backup": os.path.basename(path), "checked_at": dt.datetime.now(dt.timezone.utc)
              .strftime("%Y-%m-%dT%H:%M:%SZ"), "problems": []}
    with tempfile.TemporaryDirectory() as work:
        manifest = _open_bundle(path, work)
        report["created_at"] = manifest["created_at"]
        if manifest["database"] == "sqlite":
            url = "sqlite:///" + os.path.join(work, "restored.db").replace("\\", "/")
        elif scratch_database_url:
            url = scratch_database_url
        else:
            raise BackupError("A PostgreSQL backup needs --scratch-database-url (an EMPTY database to restore into).")
        restore_database(url, os.path.join(work, "database.dump"), manifest["database"])
        ev_dir = os.path.join(work, "evidence")
        _extract_evidence(work, ev_dir)

        got = table_counts(url)
        for table, n in manifest["table_counts"].items():
            if got.get(table) != n:
                report["problems"].append(f"table {table}: {got.get(table)} rows restored, {n} backed up")
        report["tables"] = got

        # Every finished audit's evidence must verify exactly as it did when
        # the backup was made: a restore must not turn "intact" into anything
        # else. (An audit already "changed" before the backup is reported as
        # a warning -- that is a finding about the live system, not the backup.)
        statuses = evidence_statuses(url, ev_dir)
        before = manifest.get("evidence_status", {})
        for job_id, was in before.items():
            now = statuses.get(job_id)
            if now != was:
                report["problems"].append(f"audit {job_id}: evidence was {was} when backed up, {now} after restore")
        report["warnings"] = [f"audit {j}: evidence already '{st}' in the live system when backed up"
                              for j, st in before.items() if st == "changed"]
        checked = len(statuses)
        intact = sum(1 for st in statuses.values() if st == "intact")
        report["audits_checked"] = checked
        report["audits_intact"] = intact
    report["passed"] = not report["problems"]
    return report


def evidence_statuses(url: str, evidence_dir: str) -> dict:
    """{audit id: intact | incomplete | changed} for every finished audit."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app import integrity, models
    out = {}
    eng = create_engine(url)
    try:
        with Session(eng) as db:
            for job in db.query(models.AuditJob).filter(models.AuditJob.status == "done",
                                                        models.AuditJob.evidence_manifest_json.isnot(None)):
                findings = [{"pattern_code": v.pattern_code, "step_name": v.step_name, "layer": v.layer,
                             "confidence": v.confidence, "explanation": v.explanation,
                             "evidence": json.loads(v.evidence_json or "{}")} for v in job.violations]
                try:
                    result = integrity.verify_manifest(json.loads(job.evidence_manifest_json),
                                                       os.path.join(evidence_dir, f"job_{job.id}"), findings)
                    out[str(job.id)] = result["status"]
                except Exception:          # a malformed manifest
                    out[str(job.id)] = "changed"
    finally:
        eng.dispose()
    return out


def prune(directory: str, keep_days: int) -> list:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=keep_days)
    removed = []
    for name in sorted(os.listdir(directory)):
        if not (name.startswith("ulterior-") and name.endswith(".ubk")):
            continue
        try:
            when = dt.datetime.strptime(name[len("ulterior-"):-len(".ubk")], "%Y%m%dT%H%M%SZ").replace(
                tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        if when < cutoff:
            os.remove(os.path.join(directory, name))
            removed.append(name)
    return removed


def main(argv=None) -> int:
    from app import config
    from capture.funnel_walker import DEFAULT_EVIDENCE_DIR
    ap = argparse.ArgumentParser(prog="backup", description="Ulterior encrypted backups")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--out", required=True)
    v = sub.add_parser("verify")
    v.add_argument("file")
    v.add_argument("--scratch-database-url")
    v.add_argument("--report", help="also write the JSON report here")
    r = sub.add_parser("restore")
    r.add_argument("file")
    r.add_argument("--database-url", required=True)
    r.add_argument("--evidence-dir", required=True)
    r.add_argument("--yes", action="store_true", help="confirm: this REPLACES the target database's contents")
    p = sub.add_parser("prune")
    p.add_argument("--dir", required=True)
    p.add_argument("--keep-days", type=int, required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "create":
            print(create(args.out, config.DATABASE_URL, DEFAULT_EVIDENCE_DIR))
        elif args.cmd == "verify":
            rep = verify(args.file, args.scratch_database_url)
            text = json.dumps(rep, indent=2, default=str)
            print(text)
            if args.report:
                open(args.report, "w", encoding="utf-8").write(text)
            return 0 if rep["passed"] else 1
        elif args.cmd == "restore":
            if not args.yes:
                print("Refusing without --yes: restore replaces the target database.", file=sys.stderr)
                return 2
            m = restore(args.file, args.database_url, args.evidence_dir)
            print(f"restored backup of {m['created_at']} ({m['database']})")
        elif args.cmd == "prune":
            for name in prune(args.dir, args.keep_days):
                print("removed", name)
    except BackupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
