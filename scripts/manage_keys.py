"""
Manage API keys (2.17, WS2). Keys are stored hashed; a new key is printed
ONCE and cannot be shown again.

    python -m scripts.manage_keys create --org team --role superadmin --label "operator"
    python -m scripts.manage_keys create --org parkhya --role org_admin --label "Parkhya admin"
    python -m scripts.manage_keys create --org parkhya --role member --label "dashboard" --expires-days 90
    python -m scripts.manage_keys list [--org parkhya]
    python -m scripts.manage_keys revoke <key_id>
    python -m scripts.manage_keys import-env      # move API_KEYS into the database (hashed)

Roles: member (run and read its organisation's audits), org_admin (also
delete them and manage its organisation's keys), superadmin (the Ulterior
operator: every organisation, global purge).
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(argv=None) -> int:
    from app.db import SessionLocal, init_db
    from app import keys, models
    ap = argparse.ArgumentParser(prog="manage_keys", description="Ulterior API keys")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--org", required=True)
    c.add_argument("--role", choices=keys.ROLES, default="member")
    c.add_argument("--label", default="")
    c.add_argument("--expires-days", type=int, default=None)
    l = sub.add_parser("list")
    l.add_argument("--org", default=None)
    r = sub.add_parser("revoke")
    r.add_argument("key_id")
    sub.add_parser("import-env")
    args = ap.parse_args(argv)

    init_db()
    with SessionLocal() as db:
        if args.cmd == "create":
            try:
                plaintext, row = keys.create_key(db, args.org, args.role, args.label, created_by="cli",
                                                 expires_days=args.expires_days)
            except keys.KeyError_ as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
            print(f"key_id: {row.key_id}  org: {row.org}  role: {row.role}")
            print(f"KEY (shown once, store it now): {plaintext}")
        elif args.cmd == "list":
            q = db.query(models.ApiKey)
            if args.org:
                q = q.filter(models.ApiKey.org == args.org)
            for k in q.order_by(models.ApiKey.org, models.ApiKey.created_at).all():
                state = "REVOKED" if k.revoked_at else ("expires " + str(k.expires_at) if k.expires_at else "active")
                print(f"{k.key_id:14} {k.org:20} {k.role:11} {state:28} last used {k.last_used_at or '-'}  {k.label or ''}")
        elif args.cmd == "revoke":
            if not keys.revoke_key(db, args.key_id):
                print("no such key", file=sys.stderr)
                return 1
            print(f"revoked {args.key_id}")
        elif args.cmd == "import-env":
            done = keys.import_env_keys(db)
            print(f"imported {len(done)} key(s): {', '.join(done) or '-'}")
            print("They keep working as before. Now remove API_KEYS / ADMIN_API_KEYS from the environment "
                  "and set ALLOW_LEGACY_ENV_KEYS=false.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
