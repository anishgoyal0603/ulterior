"""
Structured logs with secrets removed (2.17, OPS1).

Two problems this fixes:
  * Logs were free text. Finding every action taken with one key, or every
    deletion, meant grepping prose.
  * Nothing stopped a secret reaching a log line: an exception message with a
    database URL and its password, an Authorization header echoed in a
    debug message, a key pasted into a field that was then logged.

configure_logging() installs, on the root logger and on uvicorn's loggers:
  * a formatter writing ONE JSON object per line (LOG_FORMAT=json, the
    production default) with time, level, logger, message, the request's
    correlation id and key id when known, and any `extra={...}` fields;
  * a filter that redacts secrets from the message, the arguments, the
    extras and the exception text: Ulterior API keys (keeping the public key
    id), Bearer tokens, Anthropic keys, passwords in URLs, and the literal
    values of KEY_PEPPER, BACKUP_PASSPHRASE, API_KEYS and ANTHROPIC_API_KEY.
"""
import contextvars
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone

CORRELATION_ID: contextvars.ContextVar = contextvars.ContextVar("ulterior_correlation_id", default=None)
KEY_ID: contextvars.ContextVar = contextvars.ContextVar("ulterior_key_id", default=None)
# A per-request dict set by the middleware BEFORE the endpoint runs. The key
# id is written INTO it (not into a context variable) by the auth dependency:
# a sync dependency runs in a worker thread on a copy of the context, so a
# KEY_ID.set() there was lost as soon as it returned. Mutating the shared
# dict is seen by the endpoint, the error handler and the middleware.
REQUEST_INFO: contextvars.ContextVar = contextvars.ContextVar("ulterior_request_info", default=None)


def current_key_id():
    info = REQUEST_INFO.get()
    return KEY_ID.get() or (info.get("key_id") if isinstance(info, dict) else None)

_PATTERNS = [
    (re.compile(r"\b(ult_[0-9a-f]{12})_[A-Za-z0-9_-]{16,}"), r"\1_[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"), "sk-ant-[REDACTED]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s@/]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api_key|apikey)(['\"]?\s*[:=]\s*['\"]?)[^\s'\",;&}]+"),
     r"\1\2[REDACTED]"),
]
_STANDARD = set(vars(logging.LogRecord("x", 0, "", 0, "", (), None)).keys()) | {"message", "asctime"}


def _literal_secrets():
    out = []
    for name in ("KEY_PEPPER", "BACKUP_PASSPHRASE", "ANTHROPIC_API_KEY", "POSTGRES_PASSWORD"):
        v = (os.environ.get(name) or "").strip()
        if len(v) >= 8:
            out.append(v)
    for entry in (os.environ.get("API_KEYS", "") + "," + os.environ.get("ADMIN_API_KEYS", "")).split(","):
        key = entry.split(":", 1)[-1].strip()
        if len(key) >= 8:
            out.append(key)
    return sorted(set(out), key=len, reverse=True)


def redact_secrets(text: str) -> str:
    if not text:
        return text
    text = str(text)
    for secret in _literal_secrets():
        text = text.replace(secret, "[REDACTED]")
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


# Keys whose VALUE is a secret whatever it looks like: {"password": "hunter2"}.
# Not "key_id" -- the public half of an API key, logged on purpose.
_SECRET_KEY_RE = re.compile(r"(?i)(?:^|[-_])(password|passwd|pwd|secret|token|api[-_]?key|apikey|authorization|"
                            r"cookie|set-cookie|pepper|passphrase|private[-_]?key)$")


def _redact_value(value, depth: int = 0):
    """Strings redacted; dicts, lists and tuples walked (secrets inside
    `extra={"request": {...}}` were logged as they were). A value under a
    secret-named key is replaced outright."""
    if depth > 6:
        return value
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if isinstance(k, str) and _SECRET_KEY_RE.search(k) and v not in (None, "")
                    else _redact_value(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_redact_value(v, depth + 1) for v in value)
    return value


class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.name.startswith("uvicorn.access") and isinstance(record.args, tuple) and record.args:
                # uvicorn's AccessFormatter unpacks these five values itself;
                # emptying them crashed every request line in text mode.
                record.msg = redact_secrets(str(record.msg))
                record.args = tuple(_redact_value(a) for a in record.args)
            else:
                record.msg = redact_secrets(record.getMessage())
                record.args = ()
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
            for k, v in list(vars(record).items()):
                if k in _STANDARD:
                    continue
                # extra={"password": "..."}: the NAME says it is a secret.
                if _SECRET_KEY_RE.search(k) and v not in (None, ""):
                    setattr(record, k, "[REDACTED]")
                elif isinstance(v, (str, dict, list, tuple)):
                    setattr(record, k, _redact_value(v))
            if getattr(record, "correlation_id", None) is None:
                record.correlation_id = CORRELATION_ID.get()
            if getattr(record, "key_id", None) is None:
                record.key_id = current_key_id()
        except Exception:
            pass
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for k, v in vars(record).items():
            if k in _STANDARD or k.startswith("_") or v is None:
                continue
            try:
                json.dumps(v)
                out[k] = v
            except (TypeError, ValueError):
                out[k] = str(v)
        if record.exc_text:
            out["exc"] = record.exc_text
        elif record.exc_info:
            out["exc"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(out, ensure_ascii=False)


_configured = False


def configure_logging(fmt: str = None, level: int = logging.INFO) -> None:
    """Idempotent. Safe to call from the API, the worker and scripts."""
    global _configured
    from . import config
    fmt = (fmt or config.LOG_FORMAT or "text").lower()
    root = logging.getLogger()
    if not _configured:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter() if fmt == "json" else
                             logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        handler.addFilter(SecretRedactionFilter())
        handler._ulterior = True
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > level:
            root.setLevel(level)
        _configured = True
    # Every handler anyone else attached (uvicorn's, a test's) redacts too.
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "app", "capture", "detectors"):
        lg = logging.getLogger(name)
        for h in lg.handlers:
            if not any(isinstance(f, SecretRedactionFilter) for f in h.filters):
                h.addFilter(SecretRedactionFilter())
    # uvicorn's own loggers do not propagate to the root and keep their own
    # plain-text handlers, so under LOG_FORMAT=json the access and error
    # lines were the only ones not in JSON. Their handlers get the JSON
    # formatter too.
    if fmt == "json":
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            for h in logging.getLogger(name).handlers:
                if not isinstance(h.formatter, JsonFormatter):
                    h.setFormatter(JsonFormatter())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, SecretRedactionFilter) for f in lg.filters):
            lg.addFilter(SecretRedactionFilter())
