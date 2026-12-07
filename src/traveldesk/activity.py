"""Activity log: every API call, model call and logged step, for the /activity page.

Each process (web service, Slack bot, ops scheduler) calls `install(<name>)` at
start-up. From then on this module records, into the `activity_log` table:

* http_out  every outgoing HTTP call made through httpx (LetsFG, Anthropic/Claude,
            the local model, Open-Meteo, Wikipedia, DigiLocker …) or urllib (the
            Slack SDK): method, service, host + path, status, time, size.
* ai        every model call, from db.record_ai_usage: provider (local or
            Anthropic), model, task, tokens, time, and why it fell back if it did.
* http_in   every request the web service answered (server.py): method, path,
            status, time. The /activity page's own polling is left out.
* log       every INFO-and-above line from the `traveldesk.*` loggers: the steps
            the bot and services already describe (search started, booking …).

What is NOT recorded: query strings (they can hold codes or user ids), request
and response bodies, headers. Log lines are stored as the loggers already
write them to the console and log files.

Writes go through a queue to one background thread, so a request never waits
on the database, and a full queue drops events rather than slowing anything.
Only the newest MAX_ROWS rows are kept. Each process also writes a heartbeat to
`activity_procs`, so the page shows which processes are running.

Nothing is recorded until `install()` runs, so tests and scripts are unaffected.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import queue
import threading
import time
import urllib.request
from datetime import date, datetime
from urllib.parse import urlsplit

import httpx

from traveldesk.storage import db

MAX_ROWS = 20_000
MESSAGE_MAX = 600
HEARTBEAT_SECONDS = 15
_QUEUE_MAX = 10_000

_q: queue.Queue[tuple] = queue.Queue(maxsize=_QUEUE_MAX)
_process = ""
_installed = False
_install_lock = threading.Lock()
_in_handler = threading.local()

log = logging.getLogger("traveldesk.activity")


# --- what a host is ------------------------------------------------------------------


def _local_model_netloc() -> str:
    from traveldesk import config

    return urlsplit(getattr(config, "LOCAL_LLM_BASE_URL", "") or "").netloc.lower()


_SERVICES = (
    ("anthropic.com", "Claude (Anthropic)"),  # == ANTHROPIC
    ("slack.com", "Slack"),
    ("letsfg", "LetsFG"),
    ("open-meteo.com", "Open-Meteo"),
    ("wikipedia.org", "Wikipedia"),
    ("wikimedia.org", "Wikipedia"),
    ("digilocker", "DigiLocker"),
    ("meripehchaan", "DigiLocker"),
    ("tboair", "TBO"),
    ("tektravels", "TBO"),
)


def service_of(url: str) -> str:
    """A readable name for where a request went."""
    parts = urlsplit(url)
    netloc = parts.netloc.lower()
    if netloc and netloc == _local_model_netloc():
        return "Local model"
    host = parts.hostname or ""
    for needle, name in _SERVICES:
        if needle in host:
            return name
    if host in ("127.0.0.1", "localhost"):
        return "Local service :" + str(parts.port or "")
    if _is_private_host(host):
        return f"Local service {host}" + (f":{parts.port}" if parts.port else "")
    return host or "unknown"


def _is_private_host(host: str) -> bool:
    """This machine or the local network (a model box on the LAN, a *.local name)."""
    if host.endswith((".local", ".localhost", ".internal")) or host == "host.docker.internal":
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


# --- where a call went: Anthropic, another outside API, or inside this system --------

ANTHROPIC = "Claude (Anthropic)"
ORIGINS = ("anthropic", "external", "local")
_OUTBOUND = ("http_out", "ai")


def origin_of(kind: str, service: str) -> str:
    """'anthropic' (a call to Claude), 'external' (any other outside API: LetsFG, Slack, TBO …)
    or 'local' (in-system: the local model, services on this machine or LAN, incoming
    requests, logged steps, process events)."""
    if kind not in _OUTBOUND:
        return "local"
    if service == ANTHROPIC:
        return "anthropic"
    if service == "Local model" or (service or "").startswith("Local service"):
        return "local"
    return "external"


# The same rule as origin_of, for SQL (the feed is filtered and paged in the database).
_LOCAL_SQL = "(kind NOT IN ('http_out','ai') OR service = 'Local model' OR service LIKE 'Local service%')"
_ORIGIN_SQL = {
    "anthropic": f"(kind IN ('http_out','ai') AND service = '{ANTHROPIC}')",
    "local": _LOCAL_SQL,
    "external": f"(NOT {_LOCAL_SQL} AND service <> '{ANTHROPIC}')",
}


def _target(url: str) -> str:
    """host + path, without the query string (it can hold codes or ids)."""
    p = urlsplit(url)
    return (p.netloc + p.path)[:300]


# --- recording -------------------------------------------------------------------


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def record(
    kind: str,
    *,
    service: str = "",
    method: str = "",
    target: str = "",
    status: int | None = None,
    ms: int | None = None,
    size: int | None = None,
    level: str = "INFO",
    source: str = "",
    message: str = "",
    detail: str = "",
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cache_read: int | None = None,
    cache_write: int | None = None,
    cost_usd: float | None = None,
) -> None:
    """Queue one event. A no-op until install() has run in this process."""
    if not _installed:
        return
    row = (
        _now(),
        _process,
        os.getpid(),
        kind,
        service[:80],
        method[:10],
        target[:300],
        status,
        ms,
        size,
        level[:10],
        source[:80],
        message[:MESSAGE_MAX],
        detail[:MESSAGE_MAX],
        tokens_in,
        tokens_out,
        cache_read,
        cache_write,
        cost_usd,
    )
    try:
        _q.put_nowait(row)
    except queue.Full:
        pass  # never slow the app down for the log


def record_ai(
    *,
    provider: str,
    model: str,
    task_kind: str,
    input_tokens: int,
    output_tokens: int,
    duration_ms: int | None,
    fallback_reason: str | None,
    fallback_detail: str | None,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cost_usd: float | None = None,
) -> None:
    """One model call (db.record_ai_usage calls this). cost_usd: None when the model's price
    isn't known (never shown as free); 0 for the local model."""
    who = (
        "Local model"
        if provider == "local"
        else ANTHROPIC
        if provider in ("anthropic", "claude") or "claude" in (model or "").lower()
        else provider
    )
    ok = not fallback_reason
    msg = f"{task_kind}: {model} · {input_tokens}→{output_tokens} tokens"
    if not ok:
        msg += f" · fell back ({fallback_reason})"
    record(
        "ai",
        service=who,
        method="MODEL",
        target=model,
        ms=duration_ms,
        level="INFO" if ok else "WARNING",
        source=task_kind,
        message=msg,
        detail=fallback_detail or "",
        tokens_in=input_tokens,
        tokens_out=output_tokens,
        cache_read=cache_read_tokens or None,
        cache_write=cache_creation_tokens or None,
        cost_usd=cost_usd,
    )


# --- hooks -----------------------------------------------------------------------


def _patch_httpx() -> None:
    real_send = httpx.Client.send
    real_async_send = httpx.AsyncClient.send

    def note(
        request: httpx.Request, started: float, response: httpx.Response | None, error: BaseException | None
    ):
        url = str(request.url)
        size = None
        if response is not None:
            try:
                size = int(response.headers.get("content-length") or 0) or None
            except ValueError:
                size = None
        record(
            "http_out",
            service=service_of(url),
            method=request.method,
            target=_target(url),
            status=response.status_code if response is not None else None,
            ms=int((time.monotonic() - started) * 1000),
            size=size,
            level="ERROR"
            if error is not None or (response is not None and response.status_code >= 500)
            else "WARNING"
            if response is not None and response.status_code >= 400
            else "INFO",
            message=f"{request.method} {urlsplit(url).path or '/'}"
            + (f" failed: {type(error).__name__}" if error else ""),
        )

    def send(self, request, *args, **kwargs):
        started = time.monotonic()
        try:
            response = real_send(self, request, *args, **kwargs)
        except BaseException as e:
            note(request, started, None, e)
            raise
        note(request, started, response, None)
        return response

    async def async_send(self, request, *args, **kwargs):
        started = time.monotonic()
        try:
            response = await real_async_send(self, request, *args, **kwargs)
        except BaseException as e:
            note(request, started, None, e)
            raise
        note(request, started, response, None)
        return response

    httpx.Client.send = send
    httpx.AsyncClient.send = async_send


def _patch_urllib() -> None:
    """The Slack SDK's WebClient talks to Slack through urllib."""
    real_open = urllib.request.OpenerDirector.open

    def open_(self, fullurl, data=None, *args, **kwargs):
        url = fullurl if isinstance(fullurl, str) else fullurl.full_url
        method = fullurl.get_method() if not isinstance(fullurl, str) else ("POST" if data else "GET")
        started = time.monotonic()
        status, error = None, None
        try:
            resp = real_open(self, fullurl, data, *args, **kwargs)
            status = getattr(resp, "status", None)
            return resp
        except BaseException as e:
            error = e
            status = getattr(e, "code", None)
            raise
        finally:
            record(
                "http_out",
                service=service_of(url),
                method=method,
                target=_target(url),
                status=status,
                ms=int((time.monotonic() - started) * 1000),
                level="ERROR"
                if error is not None and not status
                else "WARNING"
                if (status or 0) >= 400
                else "INFO",
                message=f"{method} {urlsplit(url).path or '/'}"
                + (f" failed: {type(error).__name__}" if error else ""),
            )

    urllib.request.OpenerDirector.open = open_


def _is_request_line(rec: logging.LogRecord) -> bool:
    """The web service's own per-request lines (timing, access log): recorded as http_in instead."""
    msg = str(rec.msg)
    return msg.startswith("http method=") or (rec.name == "traveldesk.web" and msg == "%s %s")


class _LogHandler(logging.Handler):
    """INFO+ lines from traveldesk.* loggers become `log` events."""

    def emit(self, rec: logging.LogRecord) -> None:
        if rec.name.startswith("traveldesk.activity") or getattr(_in_handler, "busy", False):
            return
        if _is_request_line(rec):
            return
        _in_handler.busy = True
        try:
            msg = rec.getMessage()
            if rec.exc_info and rec.exc_info[0] is not None:
                msg += f" [{rec.exc_info[0].__name__}]"
            record("log", level=rec.levelname, source=rec.name, message=msg)
        except Exception:  # noqa: BLE001 — a bad log line must never break the caller
            pass
        finally:
            _in_handler.busy = False


# --- storage ---------------------------------------------------------------------


_COST_COLUMNS = (
    ("tokens_in", "INTEGER"),
    ("tokens_out", "INTEGER"),
    ("cache_read", "INTEGER"),
    ("cache_write", "INTEGER"),
    ("cost_usd", "REAL"),
)
_INSERT = (
    "INSERT INTO activity_log (at, process, pid, kind, service, method, target, status, ms, size, level, source, "
    "message, detail, tokens_in, tokens_out, cache_read, cache_write, cost_usd) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def _ensure_tables(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS activity_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, process TEXT, pid INTEGER, kind TEXT NOT NULL, "
        "service TEXT, method TEXT, target TEXT, status INTEGER, ms INTEGER, size INTEGER, level TEXT, "
        "source TEXT, message TEXT, detail TEXT)"
    )
    have = {r[1] for r in c.execute("PRAGMA table_info(activity_log)")}
    for col, typ in _COST_COLUMNS:
        if col not in have:  # tables made before tokens and cost were recorded
            c.execute(f"ALTER TABLE activity_log ADD COLUMN {col} {typ}")
    c.execute("CREATE INDEX IF NOT EXISTS activity_log_kind ON activity_log (kind, id)")
    c.execute(
        "CREATE TABLE IF NOT EXISTS activity_fx ("
        "on_day TEXT PRIMARY KEY, rate REAL NOT NULL, rate_date TEXT, source TEXT)"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS activity_procs ("
        "process TEXT PRIMARY KEY, pid INTEGER, started_at TEXT, last_seen TEXT)"
    )


def ensure_tables() -> None:
    with db._lock, db._conn() as c:
        _ensure_tables(c)


def _writer(started_at: str) -> None:
    written = 0
    last_beat = 0.0
    while True:
        rows = []
        try:
            rows.append(_q.get(timeout=1.0))
            while len(rows) < 500:
                rows.append(_q.get_nowait())
        except queue.Empty:
            pass
        now = time.monotonic()
        try:
            with db._lock, db._conn() as c:
                if rows:
                    c.executemany(
                        _INSERT,
                        rows,
                    )
                    written += len(rows)
                if now - last_beat >= HEARTBEAT_SECONDS:
                    c.execute(
                        "INSERT INTO activity_procs (process, pid, started_at, last_seen) VALUES (?,?,?,?) "
                        "ON CONFLICT(process) DO UPDATE SET pid=excluded.pid, started_at=excluded.started_at, "
                        "last_seen=excluded.last_seen",
                        (_process, os.getpid(), started_at, _now()),
                    )
                    last_beat = now
                if written >= 500:
                    c.execute(
                        "DELETE FROM activity_log WHERE id <= (SELECT MAX(id) FROM activity_log) - ?",
                        (MAX_ROWS,),
                    )
                    written = 0
        except Exception:  # noqa: BLE001 — keep the writer alive (a locked database, a full disk …)
            time.sleep(2)


def flush() -> int:
    """Write everything queued right now (the writer thread does this on its own; tests call it)."""
    rows = []
    while True:
        try:
            rows.append(_q.get_nowait())
        except queue.Empty:
            break
    if rows:
        with db._lock, db._conn() as c:
            _ensure_tables(c)
            c.executemany(
                _INSERT,
                rows,
            )
    return len(rows)


def install(process: str) -> None:
    """Start recording for this process. Safe to call more than once."""
    global _installed, _process
    with _install_lock:
        if _installed:
            return
        _process = process
        ensure_tables()
        _patch_httpx()
        _patch_urllib()
        handler = _LogHandler(level=logging.INFO)
        root = logging.getLogger("traveldesk")
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        started_at = _now()
        _installed = True
        threading.Thread(target=_writer, args=(started_at,), name="activity-writer", daemon=True).start()
    record("process", level="INFO", source=process, message=f"{process} started (pid {os.getpid()})")


# --- reading (the /activity page) ------------------------------------------------

KINDS = ("http_out", "ai", "http_in", "log", "process")


def read(query: dict) -> dict:
    """Newest events first. Query: after (id, for live updates), before (id, for paging back),
    kind, origin (anthropic / external / local, see origin_of), level (warning = WARNING and
    above), service, process, q (text search), limit. Each event and last_hour row carries its origin."""
    try:
        limit = max(1, min(int(query.get("limit") or 200), 500))
    except ValueError:
        limit = 200
    where, args = [], []

    def as_int(name: str) -> int | None:
        try:
            return int(query[name]) if query.get(name) not in (None, "") else None
        except ValueError:
            return None

    if (after := as_int("after")) is not None:
        where.append("id > ?")
        args.append(after)
    if (before := as_int("before")) is not None:
        where.append("id < ?")
        args.append(before)
    if (kind := query.get("kind")) in KINDS:
        where.append("kind = ?")
        args.append(kind)
    if (origin := query.get("origin")) in ORIGINS:
        where.append(_ORIGIN_SQL[origin])
    if query.get("level") == "warning":
        where.append("level IN ('WARNING','ERROR','CRITICAL')")
    for col in ("service", "process"):
        if query.get(col):
            where.append(f"{col} = ?")
            args.append(str(query[col]))
    if q := str(query.get("q") or "").strip():
        where.append("(message LIKE ? OR target LIKE ? OR service LIKE ? OR source LIKE ?)")
        args += [f"%{q}%"] * 4
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    since = datetime.fromtimestamp(time.time() - 3600).isoformat(timespec="seconds")
    with db._lock, db._conn() as c:
        _ensure_tables(c)
        cols = [
            "id",
            "at",
            "process",
            "pid",
            "kind",
            "service",
            "method",
            "target",
            "status",
            "ms",
            "size",
            "level",
            "source",
            "message",
            "detail",
            "tokens_in",
            "tokens_out",
            "cache_read",
            "cache_write",
            "cost_usd",
        ]
        rows = c.execute(
            f"SELECT {', '.join(cols)} FROM activity_log{sql_where} ORDER BY id DESC LIMIT ?", (*args, limit)
        ).fetchall()
        summary = c.execute(
            "SELECT service, COUNT(*), SUM(CASE WHEN level IN ('WARNING','ERROR','CRITICAL') THEN 1 ELSE 0 END), "
            "CAST(AVG(ms) AS INTEGER), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd), "
            "SUM(CASE WHEN kind = 'ai' AND tokens_in IS NOT NULL AND cost_usd IS NULL THEN 1 ELSE 0 END) "
            "FROM activity_log WHERE at >= ? AND kind IN ('http_out','ai') "
            "GROUP BY service ORDER BY COUNT(*) DESC",
            (since,),
        ).fetchall()
        procs = c.execute(
            "SELECT process, pid, started_at, last_seen FROM activity_procs ORDER BY process"
        ).fetchall()
        latest = c.execute("SELECT MAX(id) FROM activity_log").fetchone()[0] or 0
    alive_after = datetime.fromtimestamp(time.time() - HEARTBEAT_SECONDS * 3).isoformat(
        timespec="milliseconds"
    )
    return {
        "events": [
            {**ev, "origin": origin_of(ev["kind"], ev["service"])}
            for ev in (dict(zip(cols, r, strict=True)) for r in rows)
        ],
        "latest": latest,
        "last_hour": [
            {
                "service": s,
                "origin": origin_of("http_out", s),
                "calls": n,
                "problems": p or 0,
                "avg_ms": a,
                "tokens_in": ti,
                "tokens_out": to,
                "cost_usd": cost,
                "unpriced": unpriced or 0,
            }
            for s, n, p, a, ti, to, cost, unpriced in summary
        ],
        "fx": usd_inr(),
        "processes": [
            {
                "process": p,
                "pid": pid,
                "started_at": st,
                "last_seen": seen,
                "running": (seen or "") >= alive_after,
            }
            for p, pid, st, seen in procs
        ],
    }


# --- USD → INR for model costs ---------------------------------------------------------

_fx_lock = threading.Lock()
_fx_mem: dict | None = None  # {"day", "rate", "rate_date", "source"}
_fx_retry_at = 0.0  # after a failed fetch, don't ask again before this (monotonic)
FX_RETRY_SECONDS = 600


def usd_inr() -> dict | None:
    """Today's INR per 1 USD: the ECB reference rate via Frankfurter (ops/fx.py), fetched once a day
    and kept in activity_fx. If it can't be fetched, the newest kept rate, with its own date; None if
    there has never been one (the page then shows USD only, never a made-up rate)."""
    global _fx_mem, _fx_retry_at
    today = date.today().isoformat()
    with _fx_lock:
        if _fx_mem and _fx_mem["day"] == today:
            return _fx_mem
        with db._lock, db._conn() as c:
            _ensure_tables(c)
            row = c.execute(
                "SELECT on_day, rate, rate_date, source FROM activity_fx WHERE on_day = ?", (today,)
            ).fetchone()
        if row is None and time.monotonic() >= _fx_retry_at:
            try:
                from traveldesk.ops import fx

                rate, rate_date = fx._fetch("USD", date.today())
                row = (today, float(rate), rate_date.isoformat(), fx.SOURCE)
                with db._lock, db._conn() as c:
                    c.execute("INSERT OR REPLACE INTO activity_fx VALUES (?,?,?,?)", row)
            except Exception as e:  # noqa: BLE001 — no network, API down: fall back below
                log.debug("activity: no USD→INR rate today: %s", e)
                _fx_retry_at = time.monotonic() + FX_RETRY_SECONDS
        if row is None:
            with db._lock, db._conn() as c:
                row = c.execute(
                    "SELECT on_day, rate, rate_date, source FROM activity_fx ORDER BY on_day DESC LIMIT 1"
                ).fetchone()
            if row is None:
                return None
            return {"day": row[0], "rate": row[1], "rate_date": row[2], "source": row[3], "stale": True}
        _fx_mem = {"day": row[0], "rate": row[1], "rate_date": row[2], "source": row[3], "stale": False}
        return _fx_mem
