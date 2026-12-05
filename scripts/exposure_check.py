"""
Historical exposure check for the v2.16 tenant-isolation bugs.

Before 2.17, DELETE /audits/{id} and DELETE /audits checked only that the key
was an ADMIN key, not that the audit belonged to the key's organisation. This
script reads EXPORTED server logs (Railway, Docker, uvicorn access logs --
text or JSON lines) and lists every call that could have used that gap, so
it can be checked against the organisations that held admin keys.

    python -m scripts.exposure_check railway-logs-*.txt > exposure.csv

It only reads files you give it and never changes anything. Export and keep
the ORIGINAL logs first (see docs/security/exposure-investigation.md);
run this on copies.
"""
import csv
import re
import sys

_LINE = re.compile(
    r'"?(?P<method>DELETE|GET|POST) '
    r'(?P<path>/audits(?:/\d+)?(?:/[a-z-]+(?:\.pdf)?)?(?:\?[^ "]*)?)[^"]*"?\s+(?P<status>\d{3})?')
_IP = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?![\d.])")
_TS = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})")


def scan(paths):
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, 1):
                m = _LINE.search(line)
                if not m:
                    continue
                method, p = m.group("method"), m.group("path")
                risky = method == "DELETE"
                ts = _TS.search(line)
                yield {"file": path, "line": n, "time": ts.group(1) if ts else "", "client": (_IP.search(line[:m.start()]) or [None, ""])[1],
                       "method": method, "path": p, "status": m.group("status") or "",
                       "concern": "deletion (v2.16 did not check the organisation)" if risky else "read"}


def main(argv=None) -> int:
    paths = (argv if argv is not None else sys.argv[1:])
    if not paths:
        print(__doc__)
        return 2
    w = csv.DictWriter(sys.stdout, fieldnames=["file", "line", "time", "client", "method", "path", "status", "concern"])
    w.writeheader()
    deletions = 0
    for row in scan(paths):
        deletions += row["method"] == "DELETE"
        w.writerow(row)
    print(f"# {deletions} DELETE call(s) on /audits found -- check each against the key and organisation that made it",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
