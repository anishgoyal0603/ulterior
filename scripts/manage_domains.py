"""
Verified domains, operator side (2.17, DG1).

    python -m scripts.manage_domains list [--org parkhya]
    python -m scripts.manage_domains check --org parkhya --domain shop.example.com
    python -m scripts.manage_domains approve --org parkhya --domain shop.example.com --reason "signed LOA 2026-12-01"
    python -m scripts.manage_domains sandbox --org parkhya --domain staging.shop.example.com --on

`approve` records an operator verification (method "operator") for a site
whose owner proved control another way -- a signed letter of authorisation,
for example. Keep that evidence; the reason is stored with the record.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(argv=None) -> int:
    from app.db import SessionLocal, init_db
    from app import domains, models
    ap = argparse.ArgumentParser(prog="manage_domains")
    sub = ap.add_subparsers(dest="cmd", required=True)
    l = sub.add_parser("list")
    l.add_argument("--org")
    for name in ("check", "approve", "sandbox"):
        p = sub.add_parser(name)
        p.add_argument("--org", required=True)
        p.add_argument("--domain", required=True)
        if name == "approve":
            p.add_argument("--reason", required=True)
        if name == "sandbox":
            g = p.add_mutually_exclusive_group(required=True)
            g.add_argument("--on", action="store_true")
            g.add_argument("--off", action="store_true")
    args = ap.parse_args(argv)
    init_db()
    with SessionLocal() as db:
        if args.cmd == "list":
            q = db.query(models.VerifiedDomain)
            if args.org:
                q = q.filter(models.VerifiedDomain.org == args.org)
            for r in q.order_by(models.VerifiedDomain.org, models.VerifiedDomain.domain).all():
                print(f"{r.org:20} {r.domain:40} {'verified ' + str(r.verified_at) if r.verified_at else 'pending'}"
                      f" {r.method or ''} {'SANDBOX' if r.sandbox_payments else ''}")
            return 0
        row = domains.start(db, args.org, args.domain)
        if args.cmd == "check":
            ok, how = domains.check(row)
            if ok:
                row.verified_at = row.verified_at or models._utcnow_naive()
                row.method = how
                db.commit()
            print(("verified by " + how) if ok else "not verified yet", domains.describe(row)["how_to_verify"])
        elif args.cmd == "approve":
            row.verified_at = row.verified_at or models._utcnow_naive()
            row.method = "operator"
            db.commit()
            import logging
            from app.logging_setup import configure_logging
            configure_logging()
            logging.getLogger("ulterior.domains").warning(
                "domain approved by operator", extra={"event": "domain_operator_approved", "org": args.org,
                                                      "domain": row.domain, "reason": args.reason})
            print(f"{row.domain} approved for {row.org} (operator): {args.reason}")
        elif args.cmd == "sandbox":
            if not row.verified_at:
                print("verify the domain first", file=sys.stderr)
                return 1
            row.sandbox_payments = 1 if args.on else 0
            db.commit()
            print(f"{row.domain}: sandbox payments {'ON' if args.on else 'off'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
