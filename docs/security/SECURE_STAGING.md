# Ulterior 2.17 — Secure Staging Release

This is the plan and the evidence for the milestone after the December 2026
external audit: a **secure, independently verified staging deployment** —
not a customer pilot, and not production.

**Verdict until every box below is ticked: controlled staging only.**

## Milestone checklist

| # | Item | Code (2.17) | Verified where | Still needed |
|---|------|-------------|----------------|--------------|
| 1 | Tenant isolation passes | Done | `tests/test_tenant_isolation.py` (SQLite **and** PostgreSQL 16) | Re-run on the staging host |
| 2 | No cross-tenant data access or deletion | Done | Same tests. Every data route is called with another organisation's keys. | — |
| 3 | Linux / Docker / PostgreSQL works | Compose stack defined | Whole fast suite passed on PostgreSQL 16 with TLS. Compose file validated. | `docker compose up` on a Linux VM |
| 4 | Browser egress isolation runtime-verified | Done | `scripts/verify_isolation.py` passed inside a container on an internal Docker network. | Re-run on the staging host and keep the JSON. Test the public leg and DNS rebinding there. |
| 5 | Action / payment restrictions pass | Done | Unit tests, plus a real browser posting to a local server | — |
| 6 | Backup restoration demonstrated | Done | Encrypted PostgreSQL backup restored into a scratch database, with counts and evidence verified | Schedule it on staging and keep the reports |
| 7 | Automatic deletion verified | Done | Deletion records, `scripts/verify_deletions.py`, orphan sweep | Run on staging |
| 8 | Historical exposure assessment documented | Runbook and tool | — | **You:** export the logs, run the tool, write it up (`exposure-investigation.md`) |
| 9 | Independent security review scheduled | Scope written | — | **You:** book a tester (`pentest-scope.md`) |

The rest of this file explains each area: what was wrong, what changed, and
how to check it.

---

## WS2 — Tenant isolation and keys

### What was wrong in v2.16

- `DELETE /audits/{id}` checked only that the key was in `ADMIN_API_KEYS`. It did not check the audit's organisation.
  - An organisation given its own admin key could delete another organisation's audit.
  - Reproduced on v2.16: response `204`.
- `DELETE /audits` deleted **every** organisation's audits for any admin key.
  - Reproduced on v2.16: org A's admin key deleted org B's audits.
- "Admin" meant "sees every organisation".
- Keys were plaintext in an environment variable. They could not be revoked one by one, and nothing recorded when a key was used.

### What 2.17 does

- **Keys live in the database.** Only `HMAC-SHA256(KEY_PEPPER, secret)` is stored.
  - Format: `ult_<key_id>_<secret>`. The `key_id` is public and safe in logs.
  - Each key has **one organisation and one role**, taken from the key and never from the request:
    - `member`: runs and reads its organisation's audits.
    - `org_admin`: also deletes them and manages its organisation's keys.
    - `superadmin`: the Ulterior operator.
  - Keys can be revoked (`DELETE /keys/{key_id}`, or the CLI) and given an expiry. `last_used_at` is recorded.
- **Deletion is scoped like every read.**
  - `DELETE /audits/{id}`: another organisation's audit answers `404`, as if it did not exist.
  - `DELETE /audits` deletes only the caller's organisation.
  - A global purge needs `scope=all`, the `superadmin` role **and** `confirm=DELETE-EVERY-ORGANISATION`.
- **Every route that touches data is tested** with another organisation's keys. A test also fails if a new route can be called without a key.

### Running on your own computer (no deployment): nothing to do

With `APP_ENV=development` (what `run_demo.ps1` / `run_demo.sh` and a plain
`uvicorn app.main:app` use), no `KEY_PEPPER`, no API keys and no migration
are needed: the server runs as before, with auth off for local use. The
steps below apply only when you start a production deployment
(`APP_ENV=production`, `docker compose up`, or a hosting platform).

### First start of a new `docker compose` deployment

In production the api refuses to start while the database holds no key, so
the first key is made in a one-off container BEFORE the first `up`
(`docker compose exec` needs a running api, which there is not yet):

```
docker compose run --rm api python -m scripts.manage_keys create --org team --role superadmin --label operator
docker compose up -d
```

`manage_keys` creates the tables itself on an empty database. Copy the key it
prints; it is shown once.

### Migrating a running deployment (e.g. Railway) — only if one exists

A 2.17+ production deployment refuses to start without `KEY_PEPPER`. It also
refuses keys in `API_KEYS` unless the migration flag is set.

1. In the platform's variables, add:
   - `KEY_PEPPER`: generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"`
   - `ALLOW_LEGACY_ENV_KEYS=true`
2. Push 2.17. Your existing keys keep working through the migration flag.
3. `railway run python -m scripts.manage_keys import-env`
   This hashes the existing keys into the database, with the same roles.
4. Make new per-organisation keys:
   `railway run python -m scripts.manage_keys create --org <org> --role org_admin --label "<who>"`
   Hand them out, then revoke the old ones with `revoke <key_id>`.
5. Remove `API_KEYS` and `ADMIN_API_KEYS`, and set `ALLOW_LEGACY_ENV_KEYS=false`.

**Order matters for the exposure investigation:** export the logs (see
`exposure-investigation.md`) **before** step 4. Rotating keys and changing
logging can remove what you need to see.

---

## WS1 — Browser network isolation

- **docker-compose.yml** has three networks:
  - `backend` is `internal: true`, so Docker gives it no route to the internet. postgres, api, worker and egress are on it.
  - `outbound` is used by the **egress** service only.
  - `frontend` carries the API's published port.
- The **worker**, which runs the browsers, is on `backend` only. A packet that does not go to the egress proxy or the database has nowhere to go. This covers raw sockets, WebRTC/STUN, QUIC/UDP and IPv6, whatever the page does.
- The **egress proxy** (`python -m capture.egress_proxy`) is a separate container. It checks the real address of every connection: private ranges, cloud metadata, IPv4-mapped and NAT64 forms, and names that resolve to them (DNS rebinding). It refuses clients that are not on a private network, so it can never act as an open proxy.
- **Production refuses to start** with the proxy off.

### Verification

Run on the staging host after every deploy:

    docker compose exec worker python -m scripts.verify_isolation --json > isolation-$(date +%F).json

What it checks:

- **Direct connections must fail:** TCP on IPv4 and IPv6, and UDP.
- **The proxy must refuse:**
  - metadata, loopback and private addresses, in IPv4, IPv6 and mapped forms;
  - CONNECT tunnels to those addresses;
  - names that resolve to private addresses.
- **The browser must have:** WebRTC removed, and a WebSocket to the metadata address refused.
- **The action policy** is checked too.
- **One public page** must load through the proxy.

**2.17 sandbox result:** every required check passed (exit 0), with the worker
in a container on an internal Docker network and the proxy in a second
container.

Two things could not be tested there:

- **The public-page leg.** The sandbox has no direct internet, so `example.com` answered 403.
- **The DNS-rebinding checks.** They returned 403, but without internet DNS that may be a failed lookup rather than the rebinding defence.

Both must be confirmed on the staging host.

### Stable outbound IP

Give the egress service a static public IP. Examples:

- a cloud VM with a reserved IP;
- a NAT gateway with an Elastic IP.

Set `EGRESS_PUBLIC_IP` to it. `POST /domains` shows that IP to customers so
they can allowlist the crawler.

Railway does not offer an internal-only network or a static egress IP on
every plan. **Run staging on a Linux VM with Docker Compose.**

### A VM without Docker

If you run the worker directly on a host, enforce the same rule in nftables.
The worker's system user may connect only to the proxy:

    table inet ulterior {
      chain output {
        type filter hook output priority 0; policy accept;
        meta skuid "ulterior-worker" oif "lo" tcp dport 8899 accept
        meta skuid "ulterior-worker" oif "lo" tcp dport 5432 accept
        meta skuid "ulterior-worker" drop
      }
    }

---

## AG1 — Action and payment guard

`NEVER_CLICK` (button words) is still the first line, but it is no longer the
safety mechanism. `capture/action_policy.py` runs on **every request** the
browser makes, at the network boundary, whatever was clicked.

Under `read_only`, the default and the only policy production allows:

1. **Payment gateways** (Razorpay, Paytm, PayU, Cashfree, CCAvenue, Stripe, PayPal, banks, card networks and others): only GET of scripts and images. No POST, and no navigation to them.
2. **Order, payment, booking and subscription commits** are refused:
   - a non-GET to a commit path (`/place-order`, `/checkout/complete`, `/payments`, `/orders`, `/bookings`, `/subscribe` and similar);
   - a GraphQL mutation such as `placeOrder` or `createPayment`;
   - a GET to a commit path that navigates the page.
3. **A form POST that navigates** is refused, unless it goes to a cart or checkout page.
4. **Card data** is refused under every policy: a Luhn-valid card number, or a card-number or CVV field.

Other POSTs (add to cart, price quotes, analytics) are allowed and counted.
Blocking every POST would audit a different site from the one shoppers see.
Each refusal is recorded on the audit with the host and the rule.

`staging_sandbox` (rule 4 only) applies to an audit only if **every** target
URL is on a verified domain the operator marked:

    python -m scripts.manage_domains sandbox --org X --domain staging.shop.com --on

Use it only for a shop's own staging copy with sandbox payments.

---

## DG1 — Domain verification and limits

A pasted-URL audit needs the organisation to have proved control of the
domain first. Subdomains are covered. This is always on in production.

1. `POST /domains {"domain": "shop.example.com"}` returns a token.
2. Publish the token by **either** method:
   - **DNS:** a TXT record at `_ulterior-verify.shop.example.com` with the value `ulterior-verify=<token>`
   - **HTTP:** a file at `https://shop.example.com/.well-known/ulterior-verify.txt` containing `<token>`
3. Call `POST /domains/shop.example.com/verify`.

For an owner who proved control another way (a signed letter of authorisation):

    python -m scripts.manage_domains approve --org X --domain D --reason "..."

Keep the letter with the record.

**Limits per 24 hours:**
- `MAX_AUDITS_PER_DOMAIN_PER_DAY`, default 20
- `MAX_AUDITS_PER_ORG_PER_DAY`, default 100

## COST1 — Cost per audit

Each finished audit stores `cost` (`AuditJob.cost_json`), and `GET /usage?days=30` sums it per organisation. The figures are measured, not guessed:

- browser seconds
- pages captured
- evidence bytes
- LLM calls and tokens (from the model's own usage counts)

The rupee amount is an **estimate**. It is calculated from the `COST_INR_*` rates, which you set from the real bills.

## OPS1 — Logs, backups and restores

- **Logs:**
  - `LOG_FORMAT=json` (the production default) writes one JSON object per line, with the correlation id and key id.
  - A filter redacts API keys (keeping the key id), Bearer tokens, Anthropic keys, passwords in URLs and the literal secret values in the environment. It covers messages, arguments, extras and exceptions.
- **Backups:** `scripts/backup.py`
  - Each backup holds the database (`pg_dump` custom format) and the evidence folder.
  - It is encrypted with AES-256-GCM using a scrypt-derived key, in authenticated chunks. A truncated, reordered or edited file fails to decrypt.
  - `BACKUP_PASSPHRASE` must be kept apart from the backups.
- **The restore proof:** `python -m scripts.backup verify <file> --scratch-database-url <empty db>`
  - It decrypts the backup and restores it into scratch space.
  - It checks every table's row count, and every finished audit's evidence status against the status recorded at backup time.
  - **2.17 sandbox result:** PostgreSQL 16 backup restored, 242 rows, 28 audits checked, no problems.
- **Schedule on staging** (cron):

      15 2 * * *  cd /srv/ulterior && docker compose exec -T worker python -m scripts.backup create --out /backups
      45 2 * * 0  cd /srv/ulterior && docker compose exec -T worker python -m scripts.backup verify $(ls -t /backups/*.ubk | head -1) --scratch-database-url $SCRATCH_DB --report /backups/restore-$(date +\%F).json
      30 3 * * *  cd /srv/ulterior && docker compose exec -T worker python -m scripts.backup prune --dir /backups --keep-days 30

## RET1 — Deletion you can prove

- **Every deletion writes a `DeletionRecord`** saying what was deleted, why, by which key, how many rows and files, and whether a check afterwards found anything left. This covers API deletes, organisation purges, the global purge and the retention sweep.
  - Read the records with `GET /deletions`.
- **The retention sweep also reconciles storage.** It removes evidence folders and finding rows that belong to no audit.
- **`python -m scripts.verify_deletions`** re-checks the last 30 days and exits non-zero if anything has come back.
- **Backups keep deleted data until they are pruned.** The backup `--keep-days` must not exceed the retention you promise customers.

## Detection accuracy

Unchanged in 2.17. Having implementations for all 13 patterns is not proven
accuracy.

The next step after secure staging:
1. Build an independently labelled set of real checkout pages, labelled by someone who did not write the detectors.
2. Report per-pattern precision, recall and F1.

Train or fine-tune a model only where that benchmark shows a weakness.

---

## 2.19 additions (fifteenth review)

- **Pages load only from verified domains.** With domain verification on, the
  browser refuses to open a page on any other host: a link, a form, a
  script-driven navigation, and a redirect (each page load is fetched without
  following redirects, and a redirect out of scope is refused; a longer chain
  that lands elsewhere is closed before anything is captured). Before this,
  verifying `attacker.example` and redirecting to another site audited that
  site. A hosted checkout on another company's domain is therefore not
  followed; the refusal is listed on the audit.
- **The sandbox applies per host.** `staging_sandbox` relaxes the action rules
  only on the organisation's sandbox domains. Every other host -- production,
  a payment gateway -- gets the read-only rules in the same audit.
- **Limits and usage survive deletion.** A small usage ledger row (organisation,
  time, host names asked for; status and cost copied at deletion; no audited
  content) is written with every audit and kept for `USAGE_RECORD_DAYS`.
  Deleting audits no longer resets the 24-hour limits or erases `/usage`.
  The per-domain limit counts a verified domain and its subdomains together,
  and built-in audits count towards the organisation's limit.
- **Domain verification fetch** connects to the address it checked (no second
  DNS lookup), needs HTTP 200 and the token on a line of its own, and has its
  own rate limit (`RATE_LIMIT_DOMAIN_VERIFY_PER_MINUTE`, default 10).
- **Logs:** uvicorn's access and error lines are JSON too under
  `LOG_FORMAT=json`, and secrets inside nested log fields are redacted. A
  failed `last_used_at` write no longer rejects a valid key.
