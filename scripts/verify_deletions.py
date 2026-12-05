"""
Check that deleted audits are really gone (2.17, RET1).

    python -m scripts.verify_deletions [--days 30] [--json]

Re-checks every deletion of the last N days (row, findings, evidence folder,
attempt folders), removes anything that belongs to no audit (orphan evidence
folders, orphan finding rows), and exits non-zero if a deleted audit has
anything left. Backups are separate: an audit deleted today remains in
backups until `python -m scripts.backup prune` removes them.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(argv=None) -> int:
    from app.db import init_db
    from app.retention import deletion_report, reconcile_storage
    ap = argparse.ArgumentParser(prog="verify_deletions")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    init_db()
    cleanup = reconcile_storage()
    report = deletion_report(args.days)
    report["cleanup"] = cleanup
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"Deletions in the last {args.days} days: {report['deletions']}")
        print(f"Orphan evidence folders removed: {cleanup['orphan_folders']}; orphan findings: {cleanup['orphan_findings']}")
        for p in report["problems"]:
            print(f"  PROBLEM audit {p['job_id']} ({p['org']}): {', '.join(p['leftovers']) or 'not verified at deletion'}")
        print("ALL DELETIONS VERIFIED" if not report["problems"] else "DELETION PROBLEMS FOUND")
    return 0 if not report["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
