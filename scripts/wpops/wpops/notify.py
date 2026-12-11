"""Notifications: e-mail (SMTP from .env) and an optional webhook (the bot)."""

from __future__ import annotations

import json
import smtplib
import ssl
import time
import urllib.request
from email.message import EmailMessage
from typing import Any

from . import state
from .config import load_env, node_config

EVENTS_FILE = state.STATE_DIR / "events.jsonl"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


# The webhook token must not follow a redirect to another host or scheme.
_OPENER = urllib.request.build_opener(_NoRedirect())


def _next_seq() -> int:
    """Monotonic event number (state/events.seq). Timestamps alone cannot be a
    cursor: several events can share one second."""
    path = EVENTS_FILE.with_name("events.seq")
    try:
        cur = int(path.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        cur = 0
    if not cur and EVENTS_FILE.exists():
        # First numbered event on a node with older, unnumbered events.
        cur = len(EVENTS_FILE.read_text(encoding="utf-8").splitlines())
    cur += 1
    state.write_private_text(path, f"{cur}\n")
    return cur


def record_event(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """Append to state/events.jsonl; the bot reads these through the API."""
    state.ensure_dirs()
    with state.locked("events", timeout=30):
        ev = {"ts": int(time.time()), "seq": _next_seq(), "kind": kind, **data}
        with open(EVENTS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, sort_keys=True) + "\n")
    return ev


def recent_events(since: int = 0, limit: int = 100, after: int | None = None) -> list[dict[str, Any]]:
    """Events newer than `since` (unix time) or, when given, with seq > `after`."""
    if not EVENTS_FILE.exists():
        return []
    out = []
    for line in EVENTS_FILE.read_text(encoding="utf-8").splitlines()[-2000:]:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if after is not None:
            if int(ev.get("seq") or 0) > after:
                out.append(ev)
        elif ev.get("ts", 0) > since:
            out.append(ev)
    return out[:limit] if after is not None else out[-limit:]


def send_email(subject: str, body: str, to: list[str] | None = None) -> dict[str, Any]:
    cfg = node_config()["notify"]
    env = load_env()
    to = to or cfg.get("email_to") or []
    if not to:
        return {"sent": False, "reason": "no recipients configured (notify.email_to)"}
    host = env.get("SMTP_HOST")
    if not host:
        return {"sent": False, "reason": "SMTP_HOST not set in .env"}
    port = int(env.get("SMTP_PORT") or 587)
    user = env.get("SMTP_USER", "")
    password = env.get("SMTP_PASS", "")
    secure = env.get("SMTP_SECURE", "").lower() in ("1", "true", "ssl")
    sender = cfg.get("email_from") or env.get("SMTP_FROM") or user or f"wpops@{host}"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if secure:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            if user:
                s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.ehlo()
            if s.has_extn("starttls"):
                s.starttls(context=ctx)
                s.ehlo()
            elif user:
                raise RuntimeError(f"SMTP {host}:{port} offers no STARTTLS; refusing to send credentials in clear (use SMTP_SECURE or a TLS port)")
                s.ehlo()
            if user:
                s.login(user, password)
            s.send_message(msg)
    return {"sent": True, "to": to}


def post_webhook(event: dict[str, Any]) -> dict[str, Any]:
    cfg = node_config()["notify"]
    url = cfg.get("webhook_url")
    if not url:
        return {"posted": False, "reason": "no webhook_url"}
    env = load_env()
    headers = {"Content-Type": "application/json", "User-Agent": "wpops/1"}
    if env.get("WPOPS_WEBHOOK_TOKEN"):
        headers["Authorization"] = "Bearer " + env["WPOPS_WEBHOOK_TOKEN"]
    req = urllib.request.Request(url, data=json.dumps(event).encode(), headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=20) as resp:
            return {"posted": True, "status": resp.status}
    except Exception as exc:  # noqa: BLE001
        return {"posted": False, "reason": str(exc)}


def event(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """Record the event and post it to the webhook (no e-mail): routine changes
    such as a site joining or leaving the registry."""
    ev = record_event(kind, data)
    try:
        post_webhook(ev)
    except Exception:  # noqa: BLE001
        pass
    return ev


# None: state.STATE_DIR / "notify-sent.json", resolved at call time so a
# patched or relocated state directory is followed (tests pin it).
NOTICES_FILE: "Path | None" = None
DEFAULT_REPEAT_WINDOW = 6 * 3600

# Failover run modes. "planned": an operator or a planned procedure moves
# traffic on purpose (switch-backs, cutovers); nothing is e-mailed and the
# event carries a kind the bot only lists. "unplanned": the outage checker
# moved sites because they were down; one notice per event.
PLANNED, UNPLANNED = "planned", "unplanned"
MODES = (PLANNED, UNPLANNED)


def check_mode(mode: str | None) -> str:
    """The run mode, planned when not given: a forgotten flag never e-mails."""
    mode = (mode or PLANNED).strip().lower()
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)} (got {mode!r})")
    return mode


def repeat_window() -> int:
    try:
        return max(0, int((node_config().get("notify") or {}).get("repeat_window_seconds", DEFAULT_REPEAT_WINDOW)))
    except (TypeError, ValueError):
        return DEFAULT_REPEAT_WINDOW


def claim_notice(key: str, now: float | None = None) -> bool:
    """True the first time `key` is seen within the repeat window (and record
    it), False for a repeat. Kept in state/notify-sent.json under a lock, so
    concurrent runs on one node agree."""
    now = time.time() if now is None else now
    window = repeat_window()
    path = NOTICES_FILE if NOTICES_FILE is not None else state.STATE_DIR / "notify-sent.json"
    state.ensure_dirs()
    with state.locked("notify-sent", timeout=30):
        try:
            sent = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(sent, dict):
                sent = {}
        except (OSError, ValueError):
            sent = {}
        sent = {k: v for k, v in sent.items() if isinstance(v, (int, float)) and now - v < max(window, 1)}
        fresh = key not in sent or window == 0
        if fresh:
            sent[key] = int(now)
        state.write_private_text(path, json.dumps(sent, sort_keys=True) + "\n")
    return fresh


def failover_notice(kind: str, key: str, mode: str, alert: bool, subject: str, body: str,
                    data: dict[str, Any], every_time: bool = False) -> dict[str, Any]:
    """One notice for one failover invocation (all its sites together).

    Only an alert uses `kind` (the bot e-mails it). every_time=True (an
    unplanned failover that switched sites) e-mails every invocation once;
    otherwise (a failure) only the first time `key` is seen within
    notify.repeat_window_seconds. Everything else is recorded as
    `<kind>.planned` (`<kind>.unplanned` for a quiet unplanned run) or
    `<kind>.repeat`: listed, never e-mailed."""
    data = {**data, "mode": mode}
    if not alert:
        return {"event": event(f"{kind}.{mode}", {"subject": subject, **data}), "notified": False, "reason": mode}
    if not every_time and not claim_notice(key):
        return {"event": event(f"{kind}.repeat", {"subject": subject, "key": key, **data}), "notified": False,
                "reason": "repeat within notify.repeat_window_seconds"}
    out = notify(kind, subject, body, {"key": key, **data})
    out["notified"] = True
    return out


def notify(kind: str, subject: str, body: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record the event, then e-mail and webhook on a best-effort basis."""
    ev = record_event(kind, {"subject": subject, **(data or {})})
    out: dict[str, Any] = {"event": ev}
    try:
        out["email"] = send_email(subject, body)
    except Exception as exc:  # noqa: BLE001
        out["email"] = {"sent": False, "reason": str(exc)}
    out["webhook"] = post_webhook({**ev, "body": body})
    return out
