# Historical exposure investigation: the v2.16 tenant-isolation gaps

**What happened**

Up to v2.16, two routes checked only that the API key was an *admin* key. They did not check which organisation the audit belonged to:

- `DELETE /audits/{id}`
- `DELETE /audits`

Any key listed in `ADMIN_API_KEYS` could delete any organisation's audit, or all of them.

The read routes (`GET /audits/...`, reports, evidence, compare) already filtered by organisation. However, "admin" also meant "sees every organisation", so an admin key held by a customer organisation could read every organisation's audits.

**Who could have used it**

Only holders of an admin key. Check which admin keys existed and who held them:

- **If only the Ulterior team held admin keys** (the default before 2.17), the gap was not reachable by a customer.
- **If a customer organisation was ever given an admin key**, it could reach other organisations' data.

Do not assume there was no exposure because nothing turns up. Write down what was checked and what could not be checked.

## Order of work

**Steps 1–2 must happen before rotating keys or changing logging.**

1. **Preserve the evidence.**
   - **Logs:** export the Railway / Docker / reverse-proxy logs for the whole period the deployment has run, before rotating keys or changing logging. Keep the original files read-only. Record where they came from and when they were exported (`sha256sum *.log > SHA256SUMS`).
   - **Configuration history:** record the deployment and environment-variable history (Railway → Deployments / Variables history), especially every value `ADMIN_API_KEYS` ever had.
   - **Database snapshot:** take one and keep it encrypted:
     `python -m scripts.backup create --out <secure place>`
2. **List the risky calls.**
   `python -m scripts.exposure_check exported-logs/*.log > exposure.csv`
   This lists every `DELETE /audits` and `DELETE /audits/{id}`, plus the reads, with time, client address and status.
3. **Check each deletion** against the audits that disappeared and the organisation that owned them. For each `DELETE` with status 204/200, compare:
   - **Who it was meant for:** the audit id, which you can find in backups or earlier logs.
   - **Who sent it:** the client and the key in use at that time.
4. **Decide and document** in a short report: the period covered, the sources examined, the gaps (for example, logs older than retention), the findings, and the conclusion. One of three outcomes:
   - exposure ruled out;
   - exposure found;
   - **cannot be ruled out**.
5. **If exposure is found or cannot be ruled out:**
   - Involve qualified legal and privacy counsel before telling customers anything. India's DPDP Act and the contracts with each organisation decide what notice is owed.
   - Do not delete or alter the preserved evidence.
6. **Only then:** rotate every key (`scripts/manage_keys.py`), remove `API_KEYS` / `ADMIN_API_KEYS`, and set `ALLOW_LEGACY_ENV_KEYS=false`.
