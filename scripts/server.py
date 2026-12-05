#!/usr/bin/env python3
"""HTTP server for ACSM-to-EPUB/PDF conversion using libgourou tools."""

import collections
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

import jinja2

try:
    import psycopg2
except ImportError:  # caching is optional; server still runs without it
    psycopg2 = None

# Set once a shutdown signal arrives: stop taking new work, let the conversion
# already in flight finish. Fly sends kill_signal (SIGINT by default) and
# SIGKILLs us kill_timeout later; without a handler Python dies instantly and
# takes acsmdownloader/adept_remove with it. That is not a recoverable failure
# -- a kill during fulfillment burns the single-use Adobe token (see the
# DOWNLOAD_TIMEOUT note below), permanently bricking that ACSM. So we drain.
_draining = threading.Event()
_server = None

WORK_DIR = os.environ.get("WORK_DIR", "/home/libgourou/work")
DATABASE_URL = os.environ.get("DATABASE_URL")

# Pages are Jinja2 templates (templates/), one per screen; the CSS and the
# conversion script they share are plain files (static/). Both only change on
# deploy, so static files are read once at startup and Jinja caches templates.
_HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = jinja2.Environment(
    loader=jinja2.FileSystemLoader(os.path.join(_HERE, "templates")),
    autoescape=True,
    trim_blocks=True,
    lstrip_blocks=True,
)
_STATIC_TYPES = {".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8",
                 ".txt": "text/plain; charset=utf-8",
                 ".ico": "image/x-icon",
                 ".png": "image/png",
                 ".svg": "image/svg+xml",
                 # pdf_decrypt.wasm, built by the Dockerfile's wasm stage. The
                 # type matters: browsers refuse to stream-compile anything else.
                 ".wasm": "application/wasm"}
STATIC_FILES = {}  # "/static/<name>" -> (bytes, content type); nothing else is served
for _name in sorted(os.listdir(os.path.join(_HERE, "static"))):
    _type = _STATIC_TYPES.get(os.path.splitext(_name)[1])
    if _type:
        with open(os.path.join(_HERE, "static", _name), "rb") as _f:
            STATIC_FILES["/static/" + _name] = (_f.read(), _type)
# Well-known files crawlers look for at the site root (robots.txt, and
# llms.txt per https://llmstxt.org), and the icons browsers request there
# whatever the page links (static/ icons come from scripts/make_pixel_art.py).
for _name in ("robots.txt", "llms.txt", "favicon.ico", "apple-touch-icon.png"):
    STATIC_FILES["/" + _name] = STATIC_FILES["/static/" + _name]
STATIC_FILES["/apple-touch-icon-precomposed.png"] = STATIC_FILES["/static/apple-touch-icon.png"]


def _static_url(name):
    """URL for a static file, versioned by its content. Cloudflare rewrites our
    Cache-Control to a multi-hour browser TTL, so without this a deploy keeps
    serving the old CSS/JS from browser caches; a changed file gets a new URL."""
    data, _ = STATIC_FILES["/static/" + name]
    return f"/static/{name}?v={hashlib.sha256(data).hexdigest()[:10]}"


TEMPLATES.globals["static_url"] = _static_url

CRED_FILES = ("device.xml", "activation.xml", "devicesalt")

# Hard ceilings so a stalled provider connection can't hang the request
# forever (which holds the convert lock and silently times out at the CDN).
ACTIVATE_TIMEOUT = 90    # adept_activate: a couple of Adobe round-trips
# acsmdownloader: fulfill the loan AND fetch the book over the net.
# Generous on purpose. Tripping this is not a recoverable "try again" -- fulfill()
# runs before download() in one process (vendor/libgourou/utils/acsmdownloader.cpp:85),
# the FulfillmentItem lives only in memory, and --resume only affects the file
# write. So a kill during download consumes a single-use fulfillment token and
# every retry goes back through /Fulfill, which some operators refuse with
# E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER -- permanently bricking that ACSM.
# Waiting on a slow provider is far cheaper than that, so err high.
DOWNLOAD_TIMEOUT = 600
# adept_remove: local processing, no network, but time scales with book size on a
# single shared vCPU. Raised alongside DOWNLOAD_TIMEOUT: the large books that
# used to die during download now reach this stage, so a tight ceiling here
# would just move the same failure one step later -- and by this point the
# fulfillment token is already spent, so timing out is equally unrecoverable.
DECRYPT_TIMEOUT = 480
# How long to wait for in-flight conversions at shutdown. Kept just under
# kill_timeout in fly.toml -- Fly SIGKILLs us at that deadline regardless, so
# leave a little room to log and exit cleanly. Conversions longer than this
# still lose (worst case is DOWNLOAD_TIMEOUT + DECRYPT_TIMEOUT, well past any
# allowed kill_timeout), but it covers the large majority of them.
DRAIN_TIMEOUT = 285
# Grace after the lock frees, so the last of the result body reaches the client
# before the interpreter exits and kills the (daemon) handler thread.
DRAIN_GRACE = 2
# How often to emit a keep-alive status event during a long-running step, so
# the CDN doesn't sever the (otherwise silent) connection mid-download.
HEARTBEAT_INTERVAL = 15
# Read size when streaming the result body to the client.
RESULT_CHUNK = 3 * 1024 * 1024
# Read size when spooling an uploaded book (POST /finish) to disk.
UPLOAD_CHUNK = 1024 * 1024
# POST /convert reads the ACSM into memory, so its size must be bounded: an
# unchecked Content-Length let one upload (or a few concurrently) OOM the machine.
# Real ACSMs are a few KB; anything bigger is a mistaken book upload or abuse.
MAX_ACSM_BYTES = 1024 * 1024
# Keep only the first SNIFF_BYTES of an oversized upload to identify its type.
SNIFF_BYTES = 1024
# How long a refused download can be finished via POST /finish. A Google
# download link still worked when opened by hand some minutes after its 429;
# its real lifetime is unknown. A day covers a user who wandered off and
# bounds how long we hold a copy of the device keys.
PENDING_TTL_HOURS = 24
# How often a queued request emits a "waiting" event. Doubles as the keep-alive
# for a connection that has nothing else to say yet.
QUEUE_HEARTBEAT = 10

# Conversions used to run one at a time behind a single global lock, because
# every step read credentials out of one fixed ~/.adept directory that each
# request wiped and repopulated -- two at once would clobber each other's device
# identity. Each request now gets its own adept directory inside its work dir
# (all three tools take a directory argument), which removes that constraint and
# lets the two expensive stages be governed independently:
#
#   download  acsmdownloader is network-bound and streams straight to an fd
#             (libgourou.cpp:616), so it is cheap in RAM and spends nearly all
#             its wall clock waiting on the provider. One slow provider used to
#             stall every other user behind it; several can run at once. Capped
#             anyway, to bound disk use and to avoid hammering one provider from
#             our single egress IP.
#   decrypt   adept_remove hands every rewritten zip entry to libzip as a
#             buffer and flushes nothing until zip_close, so peak RSS tracks
#             book size (250-350MB observed; see fly.toml). Two at once on a
#             2GB machine is a plausible OOM, and an OOM kill mid-pipeline
#             burns the single-use fulfillment token. It is also pure local
#             crypto on one shared vCPU, so parallelism would buy nothing.
#             This stays strictly serialised.
MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "4"))
MAX_CONCURRENT_DECRYPTS = 1


class _DrainAbort(Exception):
    """Raised to kick a still-queued request off the machine during a drain."""


# Browser disconnects: closed tab, sleeping phone, or dropped network.
# TimeoutError covers socket timeouts; subprocess and psycopg2 timeouts
# raise different exception types.
CLIENT_DISCONNECTED = (BrokenPipeError, ConnectionResetError, TimeoutError)


class FairGate:
    """FIFO admission gate allowing at most `capacity` concurrent holders.

    A plain Semaphore would do the limiting, but it promises nothing about
    ordering: under sustained load a waiter can be passed over indefinitely.
    The explicit waiter queue buys fairness and, as a bonus, an honest queue
    position to report back to the client.
    """

    def __init__(self, capacity):
        self._capacity = capacity
        self._cond = threading.Condition()
        self._held = 0
        self._waiters = collections.deque()

    def _ready(self, token):
        return self._held < self._capacity and self._waiters[0] is token

    @contextmanager
    def hold(self, on_wait=None):
        """Block until admitted, then yield.

        `on_wait(seconds_waited, position)` is called every QUEUE_HEARTBEAT
        while queued, with the lock released -- it writes to a client socket,
        which may block or raise, and must not stall the other waiters. It may
        raise to abandon the queue.
        """
        token = object()
        admitted = False
        with self._cond:
            self._waiters.append(token)
        try:
            waited = 0
            while not admitted:
                with self._cond:
                    if self._cond.wait_for(lambda: self._ready(token),
                                           timeout=QUEUE_HEARTBEAT):
                        self._waiters.popleft()
                        self._held += 1
                        admitted = True
                        continue
                    # 0 means "next up"; report 1-based to the client.
                    position = self._waiters.index(token)
                waited += QUEUE_HEARTBEAT
                if on_wait:
                    on_wait(waited, position)
            yield
        finally:
            with self._cond:
                if admitted:
                    self._held -= 1
                else:
                    try:
                        self._waiters.remove(token)
                    except ValueError:
                        pass
                # The head of the queue may have changed either way.
                self._cond.notify_all()


_download_gate = FairGate(MAX_CONCURRENT_DOWNLOADS)
_decrypt_gate = FairGate(MAX_CONCURRENT_DECRYPTS)

# Requests currently on the machine, for the drain to wait on. Ones still
# queued for a download slot are counted too, but they drop out on their own
# within QUEUE_HEARTBEAT of a drain starting (see _queue_notice), so in practice
# this converges on "requests that have actually fulfilled something".
_active = 0
_active_cond = threading.Condition()


@contextmanager
def _active_request():
    global _active
    with _active_cond:
        _active += 1
    try:
        yield
    finally:
        with _active_cond:
            _active -= 1
            _active_cond.notify_all()


# One lock per credential cache key, refcounted so the map does not grow
# without bound. Two concurrent requests for the same key that both miss the
# cache would each activate an anonymous device, burning a slot against
# provider device limits (see E_GOOGLE_DEVICE_LIMIT_REACHED); holding this
# makes the second request find the first one's device in the cache instead.
#
# This only covers one machine. Correctness across machines is claim_cached_creds'
# job -- see its docstring. This just keeps the common case cheap.
_key_locks = {}
_key_locks_guard = threading.Lock()


@contextmanager
def _credential_lock(cache_key):
    with _key_locks_guard:
        entry = _key_locks.get(cache_key)
        if entry is None:
            entry = _key_locks[cache_key] = [threading.Lock(), 0]
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _key_locks_guard:
            entry[1] -= 1
            if entry[1] == 0:
                _key_locks.pop(cache_key, None)


def _extract_user_id(acsm_bytes):
    """Pull the Adobe <userId> out of an ACSM file, if present."""
    match = re.search(rb"<userId>([^<]+)</userId>", acsm_bytes)
    return match.group(1).strip().decode("ascii", "ignore") if match else None


# OverDrive transaction IDs embed the patron:
#   examplelib~123-4567890-00012_0f8e1c2a-...-410
#   └─retailer + patron──┘ └loan┘ └title GUID┘ └format
# Every loan from one patron at one library shares the part before the loan
# number. OverDrive rate-limits *new* retailer+customer+Adobe-user combinations
# per patron per hour (E_ADEPT_DATABASE "... is rate limited, and exceeded its
# hourly limit"), and trips after roughly 8 -- so minting a fresh anonymous
# device per loan locks out anyone converting a stack of loans at once.
_OVERDRIVE_PATRON_RE = re.compile(r"^([^~\s]+~\d+-\d+)-\d+_")


def _cache_key(acsm_bytes):
    """Stable credential cache key, with the reason for logs.

    Returns (key, kind, legacy_key). legacy_key, when set, is an older key the
    same fulfillment may already be cached under; check it before `key`.

    Priority:
      1. <userId>      Adobe-account files (e.g. Google Play). Kept bare so it
                       still matches seeded rows and groups a user's loans onto
                       one device (respecting providers' per-user device limits).
      2. OverDrive     <transaction> in OverDrive's library~NNN-patron-loan_...
         patron        shape. Groups a patron's loans onto one device, the way
                       a single Adobe Digital Editions install would, so we don't
                       trip OverDrive's new-user rate limit (see
                       _OVERDRIVE_PATRON_RE). legacy_key is the per-loan txn key
                       these were cached under before: a loan already fulfilled
                       to that device must keep using it, or OverDrive rejects
                       the retry with E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER.
      3. <transaction> Other fulfillment tokens that carry no userId. Stable
                       within a given ACSM and unique per fulfillment, so a retry
                       reuses the device that already holds the loan instead of
                       minting a new one (which the provider rejects with
                       E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER).
      4. sha256(acsm)  Last resort when neither tag is present — still stable
                       per file, so retries stay idempotent without pinning
                       everything to one shared device.
    """
    user_id = _extract_user_id(acsm_bytes)
    if user_id:
        return user_id, "userId", None
    match = re.search(rb"<transaction>([^<]+)</transaction>", acsm_bytes)
    if match:
        txn = match.group(1).strip().decode("ascii", "ignore")
        patron = _OVERDRIVE_PATRON_RE.match(txn)
        if patron:
            return "overdrive:" + patron.group(1), "OverDrive patron", "txn:" + txn
        return "txn:" + txn, "transaction", None
    return "acsm:" + hashlib.sha256(acsm_bytes).hexdigest(), "sha256", None


def _caching_enabled():
    return bool(psycopg2 and DATABASE_URL)


def load_cached_creds(cache_key):
    """Return {filename: bytes} for a cached anonymous device, or None."""
    if not (_caching_enabled() and cache_key):
        return None
    try:
        with closing(psycopg2.connect(DATABASE_URL)) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT device_xml, activation_xml, devicesalt "
                "FROM adept_credentials WHERE id = %s",
                (cache_key,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return dict(zip(CRED_FILES, (bytes(col) for col in row)))
    except Exception as e:
        print(f"[creds] cache read failed: {e}", flush=True)
        return None


def claim_cached_creds(cache_key, creds):
    """Publish freshly activated creds, returning whichever device won the key.

    Normally that is `creds` (we inserted them). If another activation for the
    same key got there first -- two machines can race, since the in-process
    _credential_lock only covers one of them -- this returns the *cached*
    credentials instead, and the caller must fulfil with those.

    That matters more than the wasted activation: _cache_key's whole promise is
    that a retry reuses the device already holding the loan. A retry reads the
    cache, so if we fulfil with a device that lost the race and never got
    cached, the retry comes back on a different device and the provider answers
    E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER -- bricking that ACSM.

    A lock across both machines would avoid the duplicate activation, but it
    would have to be held across adept_activate (up to ACTIVATE_TIMEOUT), and a
    session-scoped Postgres advisory lock held that long is unsafe behind a
    transaction-mode pooler -- which the README invites people to use. Losing a
    race costs one throwaway anonymous device; getting it wrong costs a book.

    Best-effort: on any DB trouble we fall back to our own creds, which is what
    the uncached path does anyway.
    """
    if not (_caching_enabled() and cache_key):
        return creds
    try:
        with closing(psycopg2.connect(DATABASE_URL)) as conn:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO adept_credentials "
                    "(id, device_xml, activation_xml, devicesalt, created_at) "
                    "VALUES (%s, %s, %s, %s, NOW()) "
                    "ON CONFLICT (id) DO NOTHING "
                    "RETURNING id",
                    (
                        cache_key,
                        psycopg2.Binary(creds["device.xml"]),
                        psycopg2.Binary(creds["activation.xml"]),
                        psycopg2.Binary(creds["devicesalt"]),
                    ),
                )
                if cur.fetchone():
                    print(f"[creds] cached credentials for {cache_key}", flush=True)
                    return creds
                # Lost the race. ON CONFLICT DO NOTHING waits on the concurrent
                # inserter's transaction before reporting the conflict, and
                # READ COMMITTED takes a fresh snapshot per statement, so the
                # winning row is committed and visible to this SELECT.
                cur.execute(
                    "SELECT device_xml, activation_xml, devicesalt "
                    "FROM adept_credentials WHERE id = %s",
                    (cache_key,),
                )
                row = cur.fetchone()
        if not row:
            return creds  # row disappeared between statements; ours will do
        print(f"[creds] lost the activation race for {cache_key}; "
              "fulfilling with the cached device instead", flush=True)
        return dict(zip(CRED_FILES, (bytes(col) for col in row)))
    except Exception as e:
        print(f"[creds] cache write failed: {e}", flush=True)
        return creds


# --- Browser-assisted download ------------------------------------------------
#
# Google Play's book host (books.google.com/books/download/...) answers a large
# share of our downloads with HTTP 429 -- ~38% of Google conversions over Oct 30
# -Nov 5 2026, and never any other provider's. Fulfill itself succeeds: the 429
# lands on the plain GET of the book file, and retrying the same ACSM never got
# past it (0 of 164 files). The download URL is not tied to our IP, though, so
# the user's own browser can fetch it. When that happens we keep what the
# second half of the conversion needs -- Google's fulfill reply (license, rights,
# metadata) and the device that fulfilled it -- under a random token, and the
# client posts the downloaded file back to /finish?token=... to complete it
# without contacting the provider again.

def save_pending_fulfillment(fulfillment_xml, creds, download_url):
    """Store a refused download for /finish; return its token, or None."""
    if not _caching_enabled():
        return None
    token = secrets.token_urlsafe(32)
    try:
        with closing(psycopg2.connect(DATABASE_URL)) as conn:
            with conn, conn.cursor() as cur:
                # Prune here rather than on a timer: we have no scheduler, and
                # this is the only place rows are created.
                cur.execute(
                    "DELETE FROM pending_fulfillments "
                    "WHERE created_at < NOW() - make_interval(hours => %s)",
                    (PENDING_TTL_HOURS,),
                )
                cur.execute(
                    "INSERT INTO pending_fulfillments "
                    "(id, fulfillment_xml, device_xml, activation_xml, devicesalt, "
                    " download_url, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, NOW())",
                    (
                        token,
                        psycopg2.Binary(fulfillment_xml),
                        psycopg2.Binary(creds["device.xml"]),
                        psycopg2.Binary(creds["activation.xml"]),
                        psycopg2.Binary(creds["devicesalt"]),
                        download_url,
                    ),
                )
        return token
    except Exception as e:
        print(f"[pending] save failed: {e}", flush=True)
        return None


def load_pending_fulfillment(token):
    """Return (fulfillment_xml, creds) for a live token, or None."""
    if not (_caching_enabled() and token):
        return None
    try:
        with closing(psycopg2.connect(DATABASE_URL)) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT fulfillment_xml, device_xml, activation_xml, devicesalt "
                "FROM pending_fulfillments "
                "WHERE id = %s AND created_at >= NOW() - make_interval(hours => %s)",
                (token, PENDING_TTL_HOURS),
            )
            row = cur.fetchone()
        if not row:
            return None
        return bytes(row[0]), dict(zip(CRED_FILES, (bytes(col) for col in row[1:])))
    except Exception as e:
        print(f"[pending] load failed: {e}", flush=True)
        return None


def load_pending_download_url(token):
    """The provider download URL for a live token, or None. For rendering
    /download/<token>, which has no use for the stored device keys."""
    if not (_caching_enabled() and token):
        return None
    try:
        with closing(psycopg2.connect(DATABASE_URL)) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT download_url FROM pending_fulfillments "
                "WHERE id = %s AND created_at >= NOW() - make_interval(hours => %s)",
                (token, PENDING_TTL_HOURS),
            )
            row = cur.fetchone()
        return row[0] if row else None
    except Exception as e:
        print(f"[pending] load failed: {e}", flush=True)
        return None


def delete_pending_fulfillment(token):
    """Forget a token once its book has been delivered. Best-effort."""
    if not (_caching_enabled() and token):
        return
    try:
        with closing(psycopg2.connect(DATABASE_URL)) as conn:
            with conn, conn.cursor() as cur:
                cur.execute("DELETE FROM pending_fulfillments WHERE id = %s", (token,))
    except Exception as e:
        print(f"[pending] delete failed: {e}", flush=True)


# The index page's counter: books delivered in the last 24h, and how long ago
# the latest one was. Read from Postgres at most once per STATS_TTL per
# machine, so traffic to "/" never turns into database load. Every machine
# writes to the same table, so the count covers all of them.
STATS_TTL = 60
_stats_lock = threading.Lock()
# -inf, not 0: monotonic() can itself be near 0 on a freshly booted machine.
_stats = {"fetched": float("-inf"), "count": None, "last_at": None}


def record_conversion(filename, size_bytes, manual):
    """Count one delivered book. Best-effort: never fails a conversion.

    Also logs a `[done]` line, the success counterpart of `log_error`'s
    `[error]` line, so a log backend can compute error rates without the
    database. Same rule as the table: nothing identifying the book or reader.
    """
    ext = os.path.splitext(filename)[1].lower()
    fmt = {".epub": "epub", ".pdf": "pdf"}.get(ext, "other")
    print(f"[done] format={fmt} size={size_bytes} manual={str(manual).lower()}",
          flush=True)
    if not _caching_enabled():
        return
    try:
        with closing(psycopg2.connect(DATABASE_URL, connect_timeout=3)) as conn:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO conversions (format, size_bytes, manual) "
                    "VALUES (%s, %s, %s)",
                    (fmt, size_bytes, manual),
                )
    except Exception as e:
        print(f"[stats] record failed: {e}", flush=True)
        return
    # Show our own conversions straight away rather than after the next
    # refresh; other machines' ones arrive within STATS_TTL.
    with _stats_lock:
        if _stats["count"] is not None:
            _stats["count"] += 1
            _stats["last_at"] = time.time()


def conversion_stats():
    """{"count", "last_at"} for the index page, or None if unavailable.

    Serves the cached figures while one thread refreshes them, so a slow or
    unreachable database delays at most one page view per STATS_TTL.
    """
    if not _caching_enabled():
        return None
    with _stats_lock:
        stale = time.monotonic() - _stats["fetched"] > STATS_TTL
        if stale:
            _stats["fetched"] = time.monotonic()  # claim the refresh
    if stale:
        try:
            with closing(psycopg2.connect(DATABASE_URL, connect_timeout=2)) as conn, \
                    conn.cursor() as cur:
                cur.execute(
                    "SELECT (SELECT count(*) FROM conversions "
                    "        WHERE finished_at > NOW() - INTERVAL '24 hours'), "
                    "       (SELECT extract(epoch FROM max(finished_at)) "
                    "        FROM conversions)")
                count, last_at = cur.fetchone()
            with _stats_lock:
                _stats["count"] = count
                _stats["last_at"] = float(last_at) if last_at is not None else None
        except Exception as e:
            print(f"[stats] read failed: {e}", flush=True)
    with _stats_lock:
        if _stats["count"] is None or _stats["last_at"] is None:
            return None
        return {"count": _stats["count"], "last_at": _stats["last_at"]}


def _time_ago(seconds):
    """'just now', '4 minutes ago', '2 hours ago', ..."""
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def _fulfillment_download_url(fulfillment_xml):
    """The book's download URL from a fulfill reply, or None."""
    try:
        node = ET.fromstring(fulfillment_xml).find(
            ".//{*}fulfillmentResult/{*}resourceItemInfo/{*}src")
    except ET.ParseError:
        return None
    return node.text.strip() if node is not None and node.text else None


def _fulfillment_path(work_dir):
    """Where acsmdownloader saves (and later reads) the fulfill reply."""
    return os.path.join(work_dir, "meta", "fulfillment.xml")


def log_download_url(work_dir, result):
    """One line per book download the provider's Fulfill step approved.

    Format: `[download] result=ok url=https://host/path`, with `result` set to
    the error code (as in `[error]`) when the download fails. Lets us compare
    URLs that work with ones that don't (e.g. OverDrive CDN 404s), since
    libgourou only prints the URL on failure. The query string is dropped: some
    providers sign it, and the path is enough to spot a pattern. Nothing is
    logged when Fulfill itself failed, as there's no URL yet.
    """
    try:
        with open(_fulfillment_path(work_dir), "rb") as f:
            url = _fulfillment_download_url(f.read())
    except OSError:
        return
    if not url:
        return
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    print(f"[download] result={result} url={parts.scheme}://{host}{parts.path}",
          flush=True)


def _provider_name(url):
    """User-facing store name for a download URL, if we know it."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "google.com" or host.endswith(".google.com"):
        return "Google Play Store"
    return None

# Shared card for upstream 5xx responses (libgourou exception 0x5011,
# CLIENT_HTTP_ERROR). Raised whenever Adobe's ACS (adeactivate.adobe.com) or the
# provider's distributor answers with a gateway/server error. libgourou retries
# curl-level failures 5x but returns HTTP >= 400 straight to us with no retry
# (vendor/libgourou/utils/drmprocessorclientimpl.cpp), so one bad gateway kills
# the whole run. Nothing about the user's file or account is at fault.
UPSTREAM_UNAVAILABLE = {
    # Nothing for me to debug and nothing the user can do but wait, so the
    # frontend suppresses the "message me on Reddit" prompt for this card.
    "transient": True,
    "title": "Adobe's DRM servers are temporarily unavailable",
    "description": (
        "The converter got a server error (HTTP 5xx) from Adobe or your "
        "content provider. This is an outage on their side -- there is "
        "nothing wrong with your ACSM file or your account, and it clears "
        "on its own once their servers recover."
    ),
    "solutions": [
        {
            "heading": "Wait and try again",
            "text": (
                "These outages are usually short-lived. Wait 10-15 minutes "
                "and convert the same file again -- no need to download a "
                "new one."
            ),
        },
        {
            "heading": "If it persists for hours",
            "text": (
                "A longer Adobe outage affects every ACSM tool, not just "
                "this one. Nothing on your end will fix it; try again "
                "later in the day."
            ),
        },
    ],
}

# Known ADEPT error codes and user-friendly guidance
KNOWN_ERRORS = {
    "E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER": {
        "title": "This ACSM file has already been opened by another user",
        "description": (
            "This means the ACSM file was already converted or opened (fulfilled) "
            "by a different user account. This commonly happens if you previously "
            "opened it with Adobe Digital Editions, OverDrive, or another tool."
        ),
        "solutions": [
            {
                "heading": "Deauthorize Adobe Digital Editions",
                "text": (
                    "If you previously opened this file with Adobe Digital Editions, "
                    "deauthorize it: open ADE, log in with the same account you used "
                    "before, then go to Help > Erase Authorization."
                ),
            },
            {
                "heading": "Deauthorize OverDrive",
                "text": (
                    "If you previously opened this file in the OverDrive app, go to "
                    "the app's settings and deauthorize it."
                ),
            },
            {
                "heading": "Download a new ACSM file",
                "text": (
                    "In some cases, downloading a fresh ACSM file from your provider "
                    "can resolve this. Whether this works depends on your provider -- "
                    "for example, using a new account on Archive.org will give you a "
                    "new unfulfilled file."
                ),
            },
            {
                "heading": "Contact your content provider",
                "text": (
                    "If none of the above works, contact your content provider's "
                    "support (Archive.org, Kobo, Google, OverDrive, etc.) and ask "
                    "them to reset the authorization for your book."
                ),
            },
        ],
    },
    "E_GOOGLE_DEVICE_LIMIT_REACHED": {
        "title": "Google Play device limit reached",
        "description": (
            "This error is specific to Google Play books and means you've opened "
            "this ACSM file on too many devices according to Google's limit."
        ),
        "solutions": [
            {
                "heading": "Deauthorize a device",
                "text": (
                    "If you've used Adobe Digital Editions, OverDrive, or similar "
                    "software, try deauthorizing one of them to free up a device slot."
                ),
            },
            {
                "heading": "Contact Google Support",
                "text": (
                    "Many users have resolved this by contacting Google Support "
                    "directly and describing the issue."
                ),
            },
        ],
    },
    "E_ADEPT_REQUEST_EXPIRED": {
        "title": "ACSM file has expired",
        "description": (
            "ACSM files contain an expiration date. This error usually means too "
            "much time has passed since the file was downloaded, or that the clock "
            "on the device that originally opened it was misconfigured."
        ),
        "solutions": [
            {
                "heading": "Download a new ACSM file",
                "text": (
                    "Go back to your content provider and download a fresh copy "
                    "of the ACSM file. This usually resolves the issue."
                ),
            },
        ],
    },
    # OverDrive's fulfillment server has no license for the loan behind the
    # ACSM. Seen when re-converting a weeks-old ACSM for a loan the patron had
    # already returned; ADE fails the same way. Keyed on the code alone: the
    # "ACSM file expired" warning that came with it is mostly false alarms
    # (libgourou ignores the timezone offset) and can't be matched here anyway.
    "E_ADEPT_LIC_TOKEN_NULL_DATA": {
        "title": "This loan is no longer available",
        "description": (
            "Your library's server no longer has a license for this book. This "
            "usually means the loan was returned or has ended, or the ACSM file "
            "is from an older loan."
        ),
        "solutions": [
            {
                "heading": "Borrow the book again",
                "text": (
                    "If you returned the book or the loan ended, borrow it again "
                    "from your library, download a new ACSM file, and convert "
                    "that one."
                ),
            },
            {
                "heading": "Download a fresh ACSM file",
                "text": (
                    "If the book is still on loan, download its ACSM file again "
                    "from your library and convert the new file instead of an "
                    "old saved copy."
                ),
            },
        ],
    },
    "E_LIC_LICENSE_SIGN_ERROR": {
        "title": "Provider-side signing error",
        "description": (
            "This means the content provider (e.g. Google, Kobo) is experiencing "
            "an issue on their end."
        ),
        "solutions": [
            {
                "heading": "Try again",
                "text": (
                    "This is sometimes a temporary issue. Try converting again "
                    "in a few minutes."
                ),
            },
            {
                "heading": "Contact your content provider",
                "text": (
                    "If the issue persists (it can sometimes take a few days to "
                    "resolve), contact your content provider and let them know "
                    "you're seeing this error."
                ),
            },
        ],
    },
    # The provider's Adobe fulfillment server has no book behind the ACSM's
    # resource ID. Seen mostly from ProQuest (Ebook Central); an immediate retry
    # of the same file fails the same way, so this is not a "try again" card.
    "E_URLLINK_NO_SUCH_RESOURCE": {
        "title": "Your content provider can't find this book",
        "description": (
            "Your content provider's server says it has no book file for this "
            "ACSM file. This is a problem on their side: the book may have "
            "been withdrawn or not set up correctly. Adobe Digital Editions "
            "and other ACSM tools will fail on this file the same way."
        ),
        "solutions": [
            {
                "heading": "Download a fresh ACSM file",
                "text": (
                    "Go back to your library or store and download the ACSM "
                    "file again, then convert the new one."
                ),
            },
            {
                "heading": "Contact your library or store",
                "text": (
                    "If a fresh file fails the same way, let them know the "
                    "book can't be downloaded (error E_URLLINK_NO_SUCH_RESOURCE). "
                    "Only they or the publisher can fix it."
                ),
            },
        ],
    },
    # The provider's Adobe server couldn't reach its own license backend.
    # Generally works on retry.
    "E_LIC_CONNECTION_PROBLEM": {
        "transient": True,
        "title": "Your content provider's server had a connection problem",
        "description": (
            "Your content provider's DRM server couldn't connect to the system "
            "that issues the book's license. This is a temporary problem on "
            "their side, not with your file."
        ),
        "solutions": [
            {
                "heading": "Wait a minute and try again",
                "text": (
                    "Convert the same file again in a minute or two. There's "
                    "no need to download a new one."
                ),
            },
            {
                "heading": "If it keeps happening",
                "text": (
                    "If it still fails after a few hours, contact your "
                    "content provider and let them know you're seeing this "
                    "error."
                ),
            },
        ],
    },
    # Only shown when the browser-assisted download can't be offered (the 429
    # hit a step other than the book download, or there is no database). The
    # old advice to wait and retry the same file was wrong for the case we see
    # most: across 164 Google ACSMs retried after a 429, none ever succeeded.
    "HTTP Error code 429": {
        "title": "Rate limited by the content provider",
        "description": (
            "The content provider returned HTTP 429 (Too Many Requests) and "
            "refused to send the book to our server. Retrying the same ACSM "
            "file rarely gets past this."
        ),
        "solutions": [
            {
                "heading": "Get a fresh ACSM file",
                "text": (
                    "Download a new ACSM file for this book from your content "
                    "provider and convert that one instead. This sometimes "
                    "works where the old file keeps failing."
                ),
            },
            {
                "heading": "Try again later",
                "text": (
                    "If a fresh file fails the same way, the provider is "
                    "limiting our server. Wait a while before trying again "
                    "with another fresh ACSM file."
                ),
            },
        ],
    },
    # OverDrive's per-patron hourly limit on new Adobe users, which it reports
    # as E_ADEPT_DATABASE with the reason URL-encoded in the message ("New
    # RetailerID+CustomerID+UserID combination is rate limited, and exceeded its
    # hourly limit"). Keyed on the reason, not the code: a bare E_ADEPT_DATABASE
    # is a genuine Adobe database error and should still alert. Grouping a
    # patron's loans onto one device (_OVERDRIVE_PATRON_RE) makes this rare,
    # but anyone who already hit it still has to wait the hour out.
    "combination%20is%20rate%20limited": {
        # Shown to the user and (via _error_token) logged as
        # E_ADEPT_DATABASE_rate_limited, rather than as the match string.
        "error_code": "E_ADEPT_DATABASE (rate limited)",
        "transient": True,
        "title": "Your library is limiting new devices for now",
        "description": (
            "OverDrive (Libby) limits how many new devices one library card "
            "can send books to each hour, and your card has reached that "
            "limit. Nothing is wrong with your file or your loan."
        ),
        "solutions": [
            {
                "heading": "Wait an hour, then try again",
                "text": (
                    "Retrying straight away will fail the same way. After about "
                    "an hour, convert the same ACSM file again. If it has "
                    "expired by then, download a fresh one from your library."
                ),
            },
        ],
    },
    # Adobe/provider-side outages. Separate keys because _match_known_error does
    # plain substring matching; they all share one card.
    "HTTP Error code 500": UPSTREAM_UNAVAILABLE,
    "HTTP Error code 502": UPSTREAM_UNAVAILABLE,
    "HTTP Error code 503": UPSTREAM_UNAVAILABLE,
    "HTTP Error code 504": UPSTREAM_UNAVAILABLE,
    # libgourou's curl client (CURLE_OPERATION_TIMEDOUT, exception code 0x500b):
    # acsmdownloader exits rc=1 on its own with this text in stdout, so it
    # surfaces as a CalledProcessError, NOT our wrapper's TimeoutExpired.
    # drmprocessorclientimpl.cpp sets no CURLOPT_TIMEOUT/CONNECTTIMEOUT, so curl
    # only raises this on its ~300s connect/DNS default -- never on a slow but
    # progressing transfer, which runs until our ceiling. Since DOWNLOAD_TIMEOUT
    # is now 600s, curl wins that race for connection stalls (it used to lose to
    # the old 180s). See TIMEOUT_GUIDANCE["acsmdownloader"] for the card shown
    # when our ceiling fires instead, i.e. a genuinely slow transfer.
    "Timeout was reached": {
        "title": "The download timed out",
        "description": (
            "The converter reached your content provider's server, but the "
            "download didn't finish in time. This usually means the provider's "
            "server is slow, overloaded, or temporarily unreachable -- it's "
            "almost always a short-lived problem on their end, not with your file."
        ),
        "solutions": [
            {
                "heading": "Wait a few minutes and try again",
                "text": (
                    "Provider slowdowns are usually temporary. Wait a few "
                    "minutes and convert the same file again."
                ),
            },
            {
                "heading": "Try a fresh ACSM file",
                "text": (
                    "If it keeps timing out, download a new ACSM file from your "
                    "content provider and try converting that instead."
                ),
            },
        ],
    },
    # libgourou's curl client failing a DNS lookup (also exception code 0x500b).
    # Our server looking up the provider's host, so a blip on our side or theirs.
    "Couldn't resolve host name": {
        # Logged and shown as the libgourou code rather than the match string.
        "error_code": "CLIENT_NETWORK_ERROR",
        "transient": True,
        "title": "Couldn't reach your content provider",
        "description": (
            "The converter couldn't look up your content provider's server "
            "address. This is usually a brief network problem and clears on "
            "its own."
        ),
        "solutions": [
            {
                "heading": "Try again in a minute",
                "text": (
                    "Convert the same file again. There's no need to "
                    "download a new one."
                ),
            },
        ],
    },
}


# Friendly cards for our own wrapper timeouts (subprocess.TimeoutExpired —
# emitted when _run kills a hung child after its per-step ceiling). Keyed by
# command basename. Each entry mirrors the KNOWN_ERRORS shape so the frontend's
# showKnownError renders it as a structured card rather than a raw blob.
TIMEOUT_GUIDANCE = {
    "acsmdownloader": {
        "error_code": "Download timeout",
        "title": "The download timed out",
        "description": (
            "The converter took too long downloading your book from the content "
            "provider. This usually means the provider's server is slow or "
            "temporarily unreachable -- almost always a short-lived problem on "
            "their end."
        ),
        "solutions": [
            {
                "heading": "Wait a few minutes and try again",
                "text": (
                    "Provider slowdowns are usually temporary. Wait a few "
                    "minutes and convert the same file again."
                ),
            },
            {
                "heading": "Try a fresh ACSM file",
                "text": (
                    "If it keeps timing out, download a new ACSM file from your "
                    "content provider and try converting that instead."
                ),
            },
        ],
    },
    "adept_remove": {
        "error_code": "Decryption timeout",
        "title": "DRM removal took too long",
        "description": (
            "The local DRM-removal step ran past its time budget. This step "
            "doesn't touch the network -- it usually means the file is unusually "
            "large or the converter is under heavy load."
        ),
        "solutions": [
            {
                "heading": "Try again",
                "text": (
                    "Wait a moment and convert the same file again. If the "
                    "server was busy, the next attempt often succeeds."
                ),
            },
        ],
    },
    "adept_activate": {
        "error_code": "Activation timeout",
        "title": "Account activation timed out",
        "description": (
            "The converter couldn't activate a new anonymous Adobe account in "
            "time. This is a one-time setup step talking to Adobe and usually "
            "means Adobe's activation service is slow or temporarily unreachable."
        ),
        "solutions": [
            {
                "heading": "Try again",
                "text": "Wait a few minutes and try converting again.",
            },
        ],
    },
    # Fallback when a future _run call gets its own heartbeat_stage and timeout
    # but doesn't have a tailored card here.
    "_default": {
        "error_code": "Operation timeout",
        "title": "An internal step timed out",
        "description": (
            "Part of the conversion took too long and was aborted. This is "
            "usually a transient issue."
        ),
        "solutions": [
            {
                "heading": "Try again",
                "text": "Wait a moment and try converting the same file again.",
            },
        ],
    },
}

# Card for the silent-crash case: subprocess returncode < 0 means the child was
# killed by a signal (e.g. -9 SIGKILL on OOM, -11 SIGSEGV on segfault). These
# typically come back with empty stdout/stderr.
SIGNAL_GUIDANCE = {
    "title": "The converter crashed unexpectedly",
    "description": (
        "A part of the conversion was killed before it could finish -- usually "
        "a transient memory-pressure spike or an internal crash on an unusual "
        "file. Trying again often succeeds."
    ),
    "solutions": [
        {
            "heading": "Try again",
            "text": (
                "Wait a moment and convert the same file again. If it keeps "
                "failing on the same file, the file may be too large or unusual "
                "for the converter to handle right now."
            ),
        },
    ],
}

# POST /finish: the uploaded file couldn't be turned into the book we fulfilled.
# `retry_upload` tells the page to keep the upload box open, since the same
# token still works with the right file.
WRONG_FILE_GUIDANCE = {
    "error_code": "Downloaded file not recognized",
    "retry_upload": True,
    "title": "That doesn't look like the right file",
    "description": (
        "The file you chose couldn't be matched to this book. It may be a "
        "different book, a download that didn't finish, or an error page saved "
        "in place of the book."
    ),
    "solutions": [
        {
            "heading": "Choose the file again",
            "text": (
                "Look in your Downloads folder for the file that the download "
                "button in step 1 saved and choose it below. If you're not "
                "sure which file it is, download it again first."
            ),
        },
    ],
}

# POST /convert only: the upload is a book, not an ACSM. Logs from Nov 2026
# showed about 1% of uploads were 1-36 MB files that libgourou rejected as
# "Invalid ACSM file", i.e. people uploading the downloaded book file
# itself. Not used by /finish, where uploading the book is the whole point.
_NOT_ACSM_KINDS = {"epub": "an EPUB (or ZIP)", "pdf": "a PDF"}


def _not_acsm_guidance(kind):
    return {
        "error_code": f"Not an ACSM file ({kind.upper()})",
        "user_fixable": True,
        "title": "That's a book file, not an .acsm file",
        "description": (
            f"The file you chose is {_NOT_ACSM_KINDS[kind]} file. This converter "
            "needs the small .acsm file (usually only a few KB) that your "
            "library or bookstore gives you in place of the book. A book file "
            "downloaded through Adobe Digital Editions or a similar app is "
            "still DRM-protected, and it can't be converted here without its "
            ".acsm file."
        ),
        "solutions": [
            {
                "heading": "Upload the .acsm file instead",
                "text": (
                    "Go back to your library or bookstore and download the book "
                    "again. The file you get ends in .acsm; choose that one "
                    "here."
                ),
            },
            {
                "heading": "Check whether it already opens",
                "text": (
                    "If this file already opens in your e-reader app, it has no "
                    "DRM and doesn't need converting."
                ),
            },
        ],
    }


# POST /convert: over MAX_ACSM_BYTES and not recognizably a book either.
TOO_LARGE_GUIDANCE = {
    "error_code": "File too large",
    "user_fixable": True,
    "title": "That file is too large to be an .acsm file",
    "description": (
        "An .acsm file is a small download (usually only a few KB) that your "
        "library or bookstore gives you in place of the book. The file you "
        "chose is bigger than that, so it's probably the incorrect file."
    ),
    "solutions": [
        {
            "heading": "Upload the .acsm file instead",
            "text": (
                "Go back to your library or bookstore and download the book "
                "again. The file you get ends in .acsm; choose that one here."
            ),
        },
    ],
}


def _sniff_not_acsm(body):
    """'epub' or 'pdf' if the upload is plainly a book rather than an ACSM
    (an XML document), else None. Only the leading magic bytes are read."""
    head = body[:1024].lstrip()
    if head.startswith(b"PK\x03\x04"):
        return "epub"
    if head.startswith(b"%PDF-"):
        return "pdf"
    return None


def _signal_name(returncode):
    """Name of the signal that killed a subprocess, or None for normal exits.

    `subprocess` reports `returncode = -N` when the child was terminated by
    signal N (e.g. -9 = SIGKILL, -11 = SIGSEGV). Lets the error event
    distinguish a crash/OOM-kill from a regular non-zero exit.
    """
    if returncode is None or returncode >= 0:
        return None
    try:
        return signal.Signals(-returncode).name
    except ValueError:
        return f"signal {-returncode}"


def _match_known_error(output):
    """Extract a known error code from command output, if present."""
    for code in KNOWN_ERRORS:
        if code in output:
            return code, KNOWN_ERRORS[code]
    return None, None


def _error_token(code):
    """A KNOWN_ERRORS key as a single space-free token for the log line."""
    m = re.fullmatch(r"HTTP Error code (\d+)", code)
    return f"HTTP_{m.group(1)}" if m else re.sub(r"\W+", "_", code).strip("_")


# libgourou's own exception codes (vendor/libgourou/include/libgourou_common.h),
# printed as "Exception code : 0x1101". Named so a failure that isn't an Adobe
# E_* code still gets a useful code in the [error] log line.
LIBGOUROU_ERRORS = {
    0x1000: "GOUROU_DEVICE_DOES_NOT_MATCH", 0x1001: "GOUROU_INVALID_CLIENT", 0x1002: "GOUROU_TAG_NOT_FOUND", 0x1003: "GOUROU_ADEPT_ERROR", 0x1004: "GOUROU_FILE_ERROR", 0x1005: "GOUROU_INVALID_PROPERTY",
    0x1100: "FF_ACSM_FILE_NOT_EXISTS", 0x1101: "FF_INVALID_ACSM_FILE", 0x1102: "FF_NO_HMAC_IN_ACSM_FILE", 0x1103: "FF_NOT_ACTIVATED", 0x1104: "FF_NO_OPERATOR_URL", 0x1105: "FF_SERVER_INTERNAL_ERROR",
    0x1200: "DW_NO_ITEM", 0x1201: "DW_NO_EBX_HANDLER",
    0x1300: "SIGN_INVALID_CREDENTIALS",
    0x1400: "ACTIVATE_NOT_SIGNEDIN",
    0x2000: "DEV_MKPATH", 0x2001: "DEV_MAC_ERROR", 0x2002: "DEV_INVALID_DEVICE_FILE", 0x2003: "DEV_INVALID_DEVICE_KEY_FILE", 0x2004: "DEV_INVALID_DEV_PROPERTY",
    0x3000: "USER_MKPATH", 0x3001: "USER_INVALID_ACTIVATION_FILE", 0x3002: "USER_NO_AUTHENTICATION_URL", 0x3003: "USER_NO_PROPERTY", 0x3004: "USER_INVALID_INPUT",
    0x4000: "FFI_INVALID_FULFILLMENT_DATA", 0x4001: "FFI_INVALID_LOAN_TOKEN",
    0x5000: "CLIENT_BAD_PARAM", 0x5001: "CLIENT_INVALID_PKCS12", 0x5002: "CLIENT_INVALID_CERTIFICATE", 0x5003: "CLIENT_NO_PRIV_KEY", 0x5004: "CLIENT_NO_PUB_KEY", 0x5005: "CLIENT_RSA_ERROR", 0x5006: "CLIENT_BAD_CHAINING", 0x5007: "CLIENT_BAD_KEY_SIZE", 0x5008: "CLIENT_BAD_ZIP_FILE", 0x5009: "CLIENT_ZIP_ERROR", 0x500a: "CLIENT_GENERIC_EXCEPTION", 0x500b: "CLIENT_NETWORK_ERROR", 0x500c: "CLIENT_INVALID_PKCS8", 0x500d: "CLIENT_FILE_ERROR", 0x500e: "CLIENT_OSSL_ERROR", 0x500f: "CLIENT_CRYPT_ERROR", 0x5010: "CLIENT_DIGEST_ERROR", 0x5011: "CLIENT_HTTP_ERROR",
    0x6000: "DRM_ERR_ENCRYPTION_KEY", 0x6001: "DRM_VERSION_NOT_SUPPORTED", 0x6002: "DRM_FILE_ERROR", 0x6003: "DRM_FORMAT_NOT_SUPPORTED", 0x6004: "DRM_IN_OUT_EQUALS", 0x6005: "DRM_MISSING_PARAMETER", 0x6006: "DRM_INVALID_KEY_SIZE", 0x6007: "DRM_ERR_ENCRYPTION_KEY_FP", 0x6008: "DRM_INVALID_USER",
}


# Error codes (as `_error_code` names them) that are expected but get no
# KNOWN_ERRORS card: they log known=true so the "unknown error" alert stays
# quiet, while the user still sees the raw error. Each needs a reason.
IGNORED_ERRORS = {
    # Upload isn't parseable XML. Books uploaded by mistake are caught earlier
    # (_sniff_not_acsm); what's left is the odd empty or truncated file.
    "FF_INVALID_ACSM_FILE",
    # The store's download server has no file at the URL the ACSM points to:
    # pulled titles, distributor-side breakage, or very stale ACSMs.
    "HTTP_404",
}


def _classify_error(output, returncode):
    """(code, known) for a failed tool run, for `log_error`.

    `known` means somewhat expected: the code is in KNOWN_ERRORS (and the user
    got a card for it) or in IGNORED_ERRORS.
    """
    code, guidance = _match_known_error(output)
    if guidance:
        return _error_token(guidance.get("error_code", code)), True
    code = _error_code(output, returncode)
    return code, code in IGNORED_ERRORS


def _error_code(output, returncode):
    """Best single-token name for a failure with no KNOWN_ERRORS entry.

    An Adobe `E_*` code is still extracted, so a new one (e.g.
    E_ADEPT_RESET_PW_REQUIRED) shows up under its own name rather than as
    "unknown". Failing that, libgourou's own exception code is named (e.g.
    FF_INVALID_ACSM_FILE); it's checked after E_* and HTTP because those
    arrive wrapped in a generic one (GOUROU_ADEPT_ERROR, CLIENT_HTTP_ERROR).
    """
    m = re.search(r"\bE_[A-Z0-9_]+", output)
    if m:
        return m.group(0)
    m = re.search(r"HTTP Error code (\d+)", output)
    if m:
        return f"HTTP_{m.group(1)}"
    m = re.search(r"Exception code : 0x([0-9a-fA-F]+)", output)
    if m:
        n = int(m.group(1), 16)
        return LIBGOUROU_ERRORS.get(n, f"LIBGOUROU_0x{n:x}")
    sig = _signal_name(returncode)
    if sig:
        return re.sub(r"\W+", "_", sig)
    return "unknown"


def log_error(tag, command, code, known, returncode=None, context=""):
    """One structured line per failed conversion, for log-based alerting.

    Format: `[error] flow=convert command=acsmdownloader code=E_FOO known=false rc=1`,
    followed by `context` (see `_error_context`) when the ACSM was parsed.
    Only the code, never tool output: stdout can carry the book's title and
    download URL, and this line is meant to be shipped off-box.
    """
    rc = "" if returncode is None else f" rc={returncode}"
    print(f"[error] flow={tag.strip('[]')} command={command} code={code} "
          f"known={str(known).lower()}{rc}{context}", flush=True)


def _error_context(cache_key):
    """` key=...` for the `[error]` line.

    A short hash of the credential cache key: stable across retries of the
    same ACSM (and, for Adobe-account files, across one user's books), so
    alerts can count distinct people rather than retries. Hashed because the
    raw key is a transaction ID or Adobe userId.
    """
    return f" key={hashlib.sha256(cache_key.encode()).hexdigest()[:12]}"


def _download_name(filename):
    """A name the browser can sensibly save the book under.

    Deliberately separate from the name on disk. That one is built by
    acsmdownloader from the book's `dc:title` and is whatever the fulfilment
    metadata happened to hold -- one real ACSM yielded a title of "   .     ",
    so the file was literally "   .     .epub". Names like that are fine for
    our own file I/O and useless to a user, so the on-disk name stays verbatim
    everywhere we touch the filesystem and this is only ever the label in the
    `result` event.
    """
    ext = ".pdf" if filename.lower().endswith(".pdf") else ".epub"
    stem = filename[:-len(ext)] if filename.lower().endswith(ext) else filename
    stem = re.sub(r"[\x00-\x1f\x7f/\\]", " ", stem)  # control chars, separators
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    return (stem[:120].strip(" .") or "book") + ext


class ConvertHandler(BaseHTTPRequestHandler):
    # Appended to this request's `[error]` lines once its ACSM is parsed.
    _error_ctx = ""

    def _log_error(self, tag, command, code, known, returncode=None):
        log_error(tag, command, code, known, returncode, self._error_ctx)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            stats = conversion_stats()
            self._page(200, "index.html", counter=stats and {
                # Zero-padded like an old hit counter, one cell per digit.
                "digits": f"{stats['count']:07d}",
                "count": stats["count"],
                "ago": _time_ago(max(0, time.time() - stats["last_at"])),
            })
            return
        if path.startswith("/download/"):
            self._download_page(path[len("/download/"):])
            return
        if path in STATIC_FILES:
            data, content_type = STATIC_FILES[path]
            self._send_body(200, data, content_type, "no-cache")
            return
        if path == "/health":
            if _draining.is_set():
                # Fail the check so the proxy stops routing here while we drain.
                self._json_response(503, {"status": "draining"})
            else:
                self._json_response(200, {"status": "ok"})
            return
        self.send_response(404)
        self.end_headers()

    def _download_page(self, token):
        """GET /download/<token>: the user's browser fetches a book the
        provider refused to send us, then uploads it to /finish."""
        download_url = load_pending_download_url(token)
        if not download_url:
            self._page(410, "expired.html", ttl_hours=PENDING_TTL_HOURS)
            return
        # Only when the image was built with its wasm stage; a bare checkout
        # has no pdf_decrypt.* and the page then always uploads.
        names = {"worker": "pdf-worker.js", "module": "pdf_decrypt.js",
                 "wasm": "pdf_decrypt.wasm"}
        pdf_assets = None
        if all("/static/" + name in STATIC_FILES for name in names.values()):
            pdf_assets = {kind: _static_url(name) for kind, name in names.items()}
        self._page(
            200, "download.html",
            token=token,
            pdf_assets=pdf_assets,
            download_url=download_url,
            provider=_provider_name(download_url),
            is_pdf=urlsplit(download_url).path.lower().endswith(".pdf"),
        )

    def _page(self, status, template, **context):
        html = TEMPLATES.get_template(template).render(**context).encode()
        # no-cache: revalidate every visit so a deploy reaches users at once.
        # Pages carrying a token are never stored, and never sent as a
        # Referer (the store link is noreferrer too, belt and braces).
        private = "token" in context
        self._send_body(status, html, "text/html; charset=utf-8",
                        "no-store" if private else "no-cache",
                        {"Referrer-Policy": "no-referrer"} if private else None)

    def _send_body(self, status, data, content_type, cache_control, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path in ("/finish/key", "/finish/done"):
            self._finish_in_browser(path, query)
            return
        if path not in ("/convert", "/finish"):
            self.send_response(404)
            self.end_headers()
            return

        if _draining.is_set():
            # Shutting down: refuse rather than start a fulfillment we cannot
            # finish, since a kill mid-download burns the ACSM. Under bluegreen
            # a fresh machine is already serving, so the client can just retry.
            # (/finish fulfills nothing, but a retry is just as cheap there.)
            self._json_response(503, {"error": "Server is shutting down; please retry"})
            return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            content_length = -1
        if content_length < 0:
            # Can't drain a body of unknown length; refuse and let it close.
            # (A negative length must never reach rfile.read: read(-1) reads
            # until the client hangs up, however much that is.)
            self._json_response(400, {"error": "Invalid Content-Length"})
            return
        if content_length == 0:
            self._json_response(400, {"error": "Empty request body"})
            return

        if path == "/finish":
            token = parse_qs(query).get("token", [None])[0]
            pending = load_pending_fulfillment(token)
            if not pending:
                # Read the upload off the socket before answering: replying
                # mid-upload and closing makes browsers report a bare network
                # error instead of this message.
                self._discard_body(content_length)
                self._json_response(410, {"error": (
                    "This download has expired or was already completed. "
                    "Please convert your ACSM file again.")})
                return
            print(f"[finish] Receiving {content_length} bytes", flush=True)
            work = lambda: self._do_finish(token, pending, content_length)
        elif content_length > MAX_ACSM_BYTES:
            # Keep the head for _sniff_not_acsm and drop the rest as it
            # arrives, so memory stays flat however big the upload. It's read
            # to the end before replying: replying mid-upload makes browsers
            # show a bare network error instead of the card.
            head = self.rfile.read(SNIFF_BYTES)
            self._discard_body(content_length - len(head))
            print(f"[convert] Received {content_length} bytes "
                  f"(over the {MAX_ACSM_BYTES}-byte limit; kept {len(head)})", flush=True)
            work = lambda: self._do_convert(head, oversized=True)
        else:
            body = self.rfile.read(content_length)
            print(f"[convert] Received {content_length} bytes", flush=True)
            work = lambda: self._do_convert(body)

        # Start NDJSON streaming response. After this point, errors are
        # reported as {"type":"error",...} events, not via HTTP status.
        self._terminal_sent = False
        # Where this request has got to, for the disconnect log below. Kept up
        # to date by _send_event, so no stage has to remember to set it.
        self._stage = "queue"
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            self._send_event({"type": "queued"})
        except CLIENT_DISCONNECTED:
            print("[convert] Client disconnected while queued", flush=True)
            return

        try:
            with _active_request():
                work()
        except CLIENT_DISCONNECTED:
            print(f"[convert] Client disconnected during {self._stage}", flush=True)
        except _DrainAbort:
            # Still queued when the machine started draining. Nothing has been
            # fulfilled, so retrying costs the user nothing -- and under
            # bluegreen a fresh machine is already taking traffic.
            print("[convert] Drain started while queued; releasing client to retry",
                  flush=True)
            self._safe_terminal_event({
                "type": "error",
                "transient": True,
                "error_code": "Server restarting",
                "title": "The converter is restarting",
                "description": (
                    "The converter was restarted (a deploy or a routine machine "
                    "cycle) while your file was waiting in the queue. Nothing was "
                    "started on your file, so your ACSM is untouched."
                ),
                "solutions": [
                    {
                        "heading": "Convert the same file again",
                        "text": (
                            "Upload the same ACSM file again -- the replacement "
                            "converter is already running."
                        ),
                    },
                ],
            })
        finally:
            # The client interprets a stream that closes with no result/error
            # as "Conversion ended without a result." Guarantee a terminal event.
            if not self._terminal_sent:
                print("[convert] No terminal event sent; emitting fallback error", flush=True)
                self._safe_terminal_error("Conversion ended unexpectedly without a result")

    def _do_convert(self, body, oversized=False):
        """`oversized`: the upload was over MAX_ACSM_BYTES and `body` is only
        its first SNIFF_BYTES."""
        # Before any work: a book uploaded in place of the ACSM would otherwise
        # activate a device for nothing and fail with a raw libgourou error.
        kind = _sniff_not_acsm(body)
        if kind:
            print(f"[convert] upload is {kind}, not an ACSM", flush=True)
            log_error("[convert]", "upload", f"not_acsm_{kind}", True)
            self._send_event({"type": "error", **_not_acsm_guidance(kind)})
            return
        if oversized:
            log_error("[convert]", "upload", "too_large", True)
            self._send_event({"type": "error", **TOO_LARGE_GUIDANCE})
            return
        work_dir = tempfile.mkdtemp(dir=WORK_DIR)
        # This request's own credential directory. Keeping it per-request
        # (rather than one shared ~/.adept that each request wiped) is what
        # makes concurrent conversions safe at all. Note it must NOT exist yet:
        # adept_activate prompts on stdin when its --output-dir is already
        # there (adept_activate.cpp:253), and libgourou mkdir_p's it itself.
        adept_dir = os.path.join(work_dir, "adept")
        try:
            acsm_path = os.path.join(work_dir, "input.acsm")
            with open(acsm_path, "wb") as f:
                f.write(body)

            cache_key, key_kind, legacy_key = _cache_key(body)
            self._error_ctx = _error_context(cache_key)

            with _download_gate.hold(
                    on_wait=self._queue_notice("download", abort_on_drain=True)):
                self._prepare_credentials(cache_key, key_kind, adept_dir, legacy_key)

                self._send_event({"type": "status", "stage": "download",
                                  "message": "Downloading encrypted file"})
                print("[convert] starting download (acsmdownloader)", flush=True)
                # The fulfill reply is written before the download starts, so
                # it survives a refused download (see _offer_browser_download).
                # Kept in its own subdirectory: acsmdownloader names the book
                # after its title in cwd, and a title can be anything.
                os.makedirs(os.path.join(work_dir, "meta"))
                result = self._run(
                    ["acsmdownloader", "--adept-directory", adept_dir,
                     "--save-fulfillment", _fulfillment_path(work_dir), acsm_path],
                    cwd=work_dir,
                    timeout=DOWNLOAD_TIMEOUT,
                    heartbeat_stage="download",
                )
            log_download_url(work_dir, "ok")
            # Download slot released: whoever is next starts fetching now,
            # rather than waiting on the final step below.
            self._deliver(result, work_dir, adept_dir, "[convert]")

        except subprocess.CalledProcessError as e:
            self._log_process_error(e, "[convert]")
            if os.path.basename(e.cmd[0]) == "acsmdownloader":
                log_download_url(work_dir, _classify_error(
                    (e.stdout or "") + (e.stderr or ""), e.returncode)[0])
            if not self._offer_browser_download(e, work_dir, adept_dir):
                self._report_process_error(e)
        except subprocess.TimeoutExpired as e:
            if os.path.basename(e.cmd[0]) == "acsmdownloader":
                log_download_url(work_dir, "timeout")
            self._report_timeout(e, "[convert]")
        except (*CLIENT_DISCONNECTED, _DrainAbort):
            raise  # do_POST handles these; nothing to report here
        except Exception:
            # Anything else (e.g. a missing output file) would otherwise
            # propagate and close the socket silently — surface it instead.
            print("[convert] ERROR: Unexpected exception during conversion:", flush=True)
            traceback.print_exc()
            self._log_error("[convert]", "server", "exception", False)
            self._safe_terminal_error("Unexpected error during conversion")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _finish_in_browser(self, path, query):
        """POST /finish/key and /finish/done: the two calls around a PDF the
        user's browser finishes itself (static/pdf-worker.js), instead of
        uploading it to POST /finish.

        Plain JSON, not the NDJSON stream: both answer at once. Any failure
        here just sends the page down the upload path, so errors stay terse.
        """
        try:
            self._discard_body(max(0, int(self.headers.get("Content-Length", 0))))
        except ValueError:
            pass
        params = parse_qs(query)
        token = params.get("token", [None])[0]
        pending = load_pending_fulfillment(token)
        if not pending:
            self._json_response(410, {"error": "expired"})
            return

        if path == "/finish/key":
            book = self._book_key(pending)
            if not book:
                self._json_response(500, {"error": "key"})
                return
            key, name = book
            print("[finish] book key issued for in-browser decryption", flush=True)
            # no-store: this is the one secret the whole exchange turns on.
            self._send_body(200, json.dumps({
                "key": key,
                "filename": _download_name(name + ".pdf"),
            }).encode(), "application/json", "no-store")
            return

        # /finish/done. `error` set: the browser gave up and is about to upload
        # the file instead, so the token stays. Otherwise the book was saved.
        error = params.get("error", [None])[0]
        if error:
            # Not log_error: the upload that follows usually succeeds, and
            # `[error]` lines are what error-rate alerts count.
            code = re.sub(r"[^a-z0-9_]", "", error.lower())[:40] or "unknown"
            print(f"[finish] in-browser decryption failed code={code}; "
                  "the page falls back to uploading", flush=True)
        else:
            try:
                size = max(0, int(params.get("size", ["0"])[0]))
            except ValueError:
                size = 0
            print(f"[finish] Success! Decrypted in the browser ({size} bytes)", flush=True)
            delete_pending_fulfillment(token)
            record_conversion("book.pdf", size, manual=True)
        self._json_response(200, {"ok": True})

    @staticmethod
    def _book_key(pending):
        """(key as hex, book name) for a pending fulfillment, or None.

        Asked of acsmdownloader rather than computed here: unwrapping the key
        takes the device's private key and, for hardened licenses, libgourou's
        first pass. Not run through `_run`, which logs stdout -- the key.
        """
        fulfillment_xml, creds = pending
        work_dir = tempfile.mkdtemp(dir=WORK_DIR)
        try:
            adept_dir = os.path.join(work_dir, "adept")
            os.makedirs(adept_dir)
            for name, data in creds.items():
                with open(os.path.join(adept_dir, name), "wb") as f:
                    f.write(data)
            os.makedirs(os.path.join(work_dir, "meta"))
            with open(_fulfillment_path(work_dir), "wb") as f:
                f.write(fulfillment_xml)
            result = subprocess.run(
                ["acsmdownloader", "--adept-directory", adept_dir,
                 "--fulfillment", _fulfillment_path(work_dir), "--book-key"],
                cwd=work_dir, capture_output=True, text=True, timeout=30,
            )
            key = re.search(r"^Book key ([0-9a-f]{32})$", result.stdout, re.M)
            # Verbatim, like the `Created` line in _deliver: a title can
            # begin or end with spaces.
            name = re.search(r"^Book name (.*)$", result.stdout, re.M)
            if result.returncode != 0 or not key:
                # stdout holds no key on this path; what it has is the reason.
                print(f"[finish] --book-key failed rc={result.returncode}: "
                      f"{result.stdout.strip()[-300:]} {result.stderr.strip()[-300:]}",
                      flush=True)
                log_error("[finish]", "acsmdownloader", "book_key_failed", False,
                          result.returncode)
                return None
            return key.group(1), (name.group(1) if name else "") or "output"
        except Exception as e:
            print(f"[finish] --book-key error: {e}", flush=True)
            log_error("[finish]", "acsmdownloader", "book_key_exception", False)
            return None
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _do_finish(self, token, pending, content_length):
        """Complete a conversion whose download the provider refused, from the
        book file the user's browser fetched instead (POST /finish)."""
        fulfillment_xml, creds = pending
        work_dir = tempfile.mkdtemp(dir=WORK_DIR)
        adept_dir = os.path.join(work_dir, "adept")
        try:
            # The device that fulfilled this book, as it was then. Not the
            # credential cache: the license is only readable by this device.
            os.makedirs(adept_dir)
            for name, data in creds.items():
                with open(os.path.join(adept_dir, name), "wb") as f:
                    f.write(data)
            os.makedirs(os.path.join(work_dir, "meta"))
            with open(_fulfillment_path(work_dir), "wb") as f:
                f.write(fulfillment_xml)

            # Spool straight to disk: these can be several hundred MB.
            upload_path = os.path.join(work_dir, "meta", "upload")
            remaining = content_length
            with open(upload_path, "wb") as f:
                while remaining:
                    chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                    if not chunk:
                        raise ConnectionResetError("upload ended early")
                    f.write(chunk)
                    remaining -= len(chunk)
            print(f"[finish] received {content_length} bytes", flush=True)

            self._send_event({"type": "status", "stage": "prepare",
                              "message": "Checking the downloaded file"})
            # Same naming and rights handling as a normal download; only the
            # network fetch is replaced by the uploaded file.
            result = self._run(
                ["acsmdownloader", "--adept-directory", adept_dir,
                 "--from-file", upload_path, "--fulfillment", _fulfillment_path(work_dir)],
                cwd=work_dir,
                timeout=DECRYPT_TIMEOUT,
            )
            if self._deliver(result, work_dir, adept_dir, "[finish]"):
                delete_pending_fulfillment(token)

        except subprocess.CalledProcessError as e:
            crashed = e.returncode is not None and e.returncode < 0
            # A non-crash failure here gets the wrong-file card below, so log
            # it as that rather than as whatever the tool happened to print.
            self._log_process_error(e, "[finish]",
                                    None if crashed else ("wrong_file", True))
            if crashed:
                self._report_process_error(e)  # crash card, not "wrong file"
            else:
                # By far the likeliest cause is the wrong file: another book,
                # an unfinished download, or an error page saved as the book.
                # The token stays valid so they can try again with the right one.
                self._send_event({"type": "error", **WRONG_FILE_GUIDANCE})
        except subprocess.TimeoutExpired as e:
            self._report_timeout(e, "[finish]")
        except (*CLIENT_DISCONNECTED, _DrainAbort):
            raise  # do_POST handles these; nothing to report here
        except Exception:
            print("[finish] ERROR: Unexpected exception:", flush=True)
            traceback.print_exc()
            log_error("[finish]", "server", "exception", False)
            self._safe_terminal_error("Unexpected error while finishing the conversion")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _deliver(self, result, work_dir, adept_dir, tag):
        """Finish the book acsmdownloader just produced and send it.

        Shared by /convert and /finish. Returns True once the book was sent.
        """
        # acsmdownloader announces what it wrote as `Created <name>`
        # (acsmdownloader.cpp:119). Everything after that marker is the
        # name, and it is taken verbatim: it comes from the book's
        # `dc:title`, so it can legitimately begin or end with spaces.
        # Stripping it is what broke a title of "   .     " -- we went
        # looking for ".     .epub" while the file on disk was
        # "   .     .epub", then handed the missing path to adept_remove,
        # whose fileCopy() tests `!fd` against an open() that returns -1 on
        # failure. So it copied nothing, left an empty file, and libzip
        # rejected it: "Invalid zip file <output>", pointing at the output
        # for a fault in the input.
        #
        # The marker is searched for anywhere in the line rather than
        # anchored, because libgourou draws its progress meter with a
        # leading \r and no trailing newline (drmprocessorclientimpl.cpp:164).
        # It does emit one endl when the transfer ends, so today `Created`
        # starts its own line -- but a run that skips that endl would
        # otherwise glue "Download 100%" to the front of the name.
        output_filename = None
        for line in result.stdout.splitlines():
            _, marker, name = line.partition("Created ")
            if marker and name.lower().endswith((".epub", ".pdf")):
                output_filename = name
                break

        if not output_filename:
            self._log_error(tag, "acsmdownloader", "no_output_filename", False)
            self._send_event({
                "type": "error",
                "error": "Could not determine output filename",
                "stdout": result.stdout,
                "stderr": result.stderr,
            })
            return False

        encrypted_path = os.path.join(work_dir, output_filename)
        if not os.path.exists(encrypted_path):
            # The name we read back no longer matches what is on disk.
            # Stop here: passing a missing path to adept_remove reports
            # "Invalid zip file <output>" instead, which sends anyone
            # reading the log after the wrong file entirely.
            print(f"{tag} ERROR: parsed {output_filename!r} but no such file "
                  f"in {work_dir}: {os.listdir(work_dir)}", flush=True)
            self._log_error(tag, "acsmdownloader", "output_file_missing", False)
            self._send_event({
                "type": "error",
                "error": "Downloaded file not found",
                "stdout": result.stdout,
                "stderr": result.stderr,
            })
            return False

        decrypted_path = os.path.join(work_dir, "decrypted_" + output_filename)
        enc_size = os.path.getsize(encrypted_path)
        print(f"{tag} downloaded {output_filename!r} ({enc_size} bytes); removing DRM",
              flush=True)

        with _decrypt_gate.hold(on_wait=self._queue_notice("decrypt")):
            self._send_event({"type": "status", "stage": "decrypt",
                              "message": "Removing DRM"})
            self._run([
                "adept_remove",
                "--adept-directory", adept_dir,
                "--output-file", decrypted_path,
                encrypted_path,
            ], timeout=DECRYPT_TIMEOUT, heartbeat_stage="decrypt")

        content_type = (
            "application/epub+zip" if output_filename.lower().endswith(".epub")
            else "application/pdf"
        )
        download_name = _download_name(output_filename)
        out_size = os.path.getsize(decrypted_path)
        print(f"{tag} Success! Returning {download_name!r} "
              f"(on disk {output_filename!r}, {out_size} bytes)", flush=True)
        self._send_file_result(download_name, content_type, decrypted_path)
        record_conversion(output_filename, out_size, manual=(tag == "[finish]"))
        return True

    def _log_process_error(self, e, tag, classified=None):
        """Log a failed tool run. `classified` overrides `_classify_error`
        with a (code, known) pair when the caller knows better."""
        label = os.path.basename(e.cmd[0]) if isinstance(e.cmd, (list, tuple)) else str(e.cmd)
        sig = _signal_name(e.returncode)
        sig_suffix = f" ({sig})" if sig else ""
        print(f"{tag} ERROR: {label} failed rc={e.returncode}{sig_suffix}", flush=True)
        print(f"{tag} stdout: {e.stdout}", flush=True)
        print(f"{tag} stderr: {e.stderr}", flush=True)
        code, known = classified or _classify_error(
            (e.stdout or "") + (e.stderr or ""), e.returncode)
        self._log_error(tag, label, code, known, e.returncode)

    def _report_process_error(self, e):
        """Send the error card for a failed tool run."""
        output = (e.stdout or "") + (e.stderr or "")
        label = os.path.basename(e.cmd[0]) if isinstance(e.cmd, (list, tuple)) else str(e.cmd)
        sig = _signal_name(e.returncode)
        error_code, known = _match_known_error(output)
        if known:
            self._send_event({"type": "error", "error_code": error_code, **known})
        elif e.returncode is not None and e.returncode < 0:
            # Killed by a signal — empty stdout/stderr is typical.
            # Render a structured "internal failure" card so the user gets
            # retry guidance instead of a raw blob, and include
            # returncode/signal: the page keeps every event line and shows
            # them under "Show log", so those land in the bug report.
            self._send_event({
                "type": "error",
                **SIGNAL_GUIDANCE,
                "error_code": f"Internal failure ({sig or 'crash'})",
                "command": label,
                "returncode": e.returncode,
            })
        else:
            self._send_event({
                "type": "error",
                "error": f"{label} failed (exit {e.returncode})",
                "command": label,
                "returncode": e.returncode,
                "stdout": e.stdout or "",
                "stderr": e.stderr or "",
            })

    def _report_timeout(self, e, tag):
        label = os.path.basename(e.cmd[0]) if isinstance(e.cmd, (list, tuple)) else str(e.cmd)
        print(f"{tag} ERROR: {label} timed out after {e.timeout}s", flush=True)
        self._log_error(tag, label, "timeout", True)
        guidance = TIMEOUT_GUIDANCE.get(label, TIMEOUT_GUIDANCE["_default"])
        self._safe_terminal_event({
            "type": "error",
            **guidance,
            "command": label,
            "timeout_seconds": e.timeout,
        })

    def _offer_browser_download(self, e, work_dir, adept_dir):
        """On a 429 for the book file itself, hand the download to the user.

        Returns True if the client was sent a `manual_download` event instead
        of an error. Only the book download qualifies: a 429 on any earlier
        request (operator auth, Fulfill, ...) means we never got a license, so
        there is nothing for the user to fetch.
        """
        if os.path.basename(e.cmd[0]) != "acsmdownloader" or e.returncode != 1:
            return False
        # libgourou appends the request URL (local patch, vendor/README.md).
        refused = re.search(r"HTTP Error code 429 (\S+)", (e.stdout or "") + (e.stderr or ""))
        if not refused:
            return False
        try:
            with open(_fulfillment_path(work_dir), "rb") as f:
                fulfillment_xml = f.read()
            creds = {}
            for name in CRED_FILES:
                with open(os.path.join(adept_dir, name), "rb") as f:
                    creds[name] = f.read()
        except OSError:
            return False  # failed before the fulfill reply was saved
        download_url = _fulfillment_download_url(fulfillment_xml)
        if download_url != refused.group(1):
            print("[convert] 429 was not on the book download; no browser fallback",
                  flush=True)
            return False
        token = save_pending_fulfillment(fulfillment_xml, creds, download_url)
        if not token:
            return False
        provider = _provider_name(download_url)
        print(f"[convert] 429 on book download ({provider or 'unknown provider'}); "
              "offering browser download", flush=True)
        self._send_event({
            "type": "manual_download",
            "download_url": download_url,
            "token": token,
            "provider": provider,
        })
        return True

    def _queue_notice(self, stage, abort_on_drain=False):
        """Build the FairGate callback that reports queue progress upstream.

        `abort_on_drain` is only ever safe *before* the download: nothing has
        been fulfilled yet, so bailing out costs the user a retry and nothing
        more. A request queued for the final step has already spent its single-use
        fulfillment token -- dropping it there would brick the ACSM, so it
        rides the drain out instead (the drain waits on it via _active_request).
        """
        def notice(waited, position):
            if abort_on_drain and _draining.is_set():
                raise _DrainAbort()
            self._send_event({
                "type": "waiting",
                "stage": stage,
                "seconds_waited": waited,
                "queue_position": position + 1,
            })
        return notice

    def _prepare_credentials(self, cache_key, key_kind, adept_dir, legacy_key=None):
        """Populate `adept_dir` from the cache, activating a device on a miss.

        Credentials are cached per Adobe userId so we don't re-activate a fresh
        anonymous device on every request (which burns device slots and trips
        provider device limits). The container owns this cache directly; nothing
        credential-related travels over the response.

        Serialised per cache key: concurrent same-key misses would otherwise
        each mint a device. That does mean a burst of same-key requests can sit
        on download slots while the first one activates, but it is bounded by
        ACTIVATE_TIMEOUT and clears itself -- everyone after the first hits the
        cache.

        `legacy_key` (see _cache_key) is only ever read, never written, so it
        needs no lock: nothing new is cached under it any more.
        """
        print(f"[convert] cache_key={cache_key!r} (from {key_kind}) "
              f"caching={_caching_enabled()}", flush=True)
        with _credential_lock(cache_key):
            hit_key = cache_key
            cached = None
            if legacy_key:
                cached = load_cached_creds(legacy_key)
                hit_key = legacy_key
            if not cached:
                cached = load_cached_creds(cache_key)
                hit_key = cache_key
            if cached:
                print(f"[convert] credential cache HIT for {hit_key}", flush=True)
                self._send_event({"type": "status", "stage": "hydrate",
                                  "message": "Loading cached credentials"})
                os.makedirs(adept_dir, exist_ok=True)
                for name, data in cached.items():
                    with open(os.path.join(adept_dir, name), "wb") as f:
                        f.write(data)
                return

            print(f"[convert] credential cache MISS for {cache_key}; "
                  "activating a new anonymous device", flush=True)
            self._send_event({"type": "status", "stage": "activate",
                              "message": "Activating anonymous Adept account"})
            self._run(["adept_activate", "--anonymous", "--output-dir", adept_dir],
                      timeout=ACTIVATE_TIMEOUT, heartbeat_stage="activate")
            # Publish immediately, before the risky download — so a fresh
            # activation survives a later download/finishing failure and a
            # retry reuses the device that already holds the loan.
            fresh = {}
            for name in CRED_FILES:
                with open(os.path.join(adept_dir, name), "rb") as f:
                    fresh[name] = f.read()
            winner = claim_cached_creds(cache_key, fresh)
            if winner != fresh:
                # Another machine cached a device for this key first. Fulfil
                # with theirs, since that is what any retry will read back.
                for name, data in winner.items():
                    with open(os.path.join(adept_dir, name), "wb") as f:
                        f.write(data)

    def _run(self, cmd, *, timeout=None, heartbeat_stage=None, **kwargs):
        """Run a command, logging timing and output.

        Enforces `timeout` (raising subprocess.TimeoutExpired and killing the
        child) so a stalled network call can't hang the request forever. When
        `heartbeat_stage` is set, emits a periodic status event while the
        command runs so the CDN doesn't sever an otherwise-silent connection.
        """
        label = os.path.basename(cmd[0])
        print(f"[run] $ {' '.join(cmd)} (timeout={timeout}s)", flush=True)
        start = time.monotonic()
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs
        )
        last_beat = start
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=2)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                elapsed = now - start
                if timeout is not None and elapsed >= timeout:
                    proc.kill()
                    stdout, stderr = proc.communicate()
                    print(f"[run] {label} TIMED OUT after {elapsed:.0f}s", flush=True)
                    self._log_output(label, stdout, stderr)
                    raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
                if heartbeat_stage and now - last_beat >= HEARTBEAT_INTERVAL:
                    print(f"[run] {label} still running after {elapsed:.0f}s", flush=True)
                    try:
                        self._send_event({"type": "status", "stage": heartbeat_stage,
                                          "message": f"Still working ({int(elapsed)}s)"})
                    except CLIENT_DISCONNECTED:
                        # Client/CDN went away — stop wasting work on a dead socket.
                        print(f"[run] {label} client disconnected; killing", flush=True)
                        proc.kill()
                        proc.communicate()
                        raise
                    last_beat = now

        elapsed = time.monotonic() - start
        rc = proc.returncode
        print(f"[run] {label} exited rc={rc} in {elapsed:.1f}s "
              f"(stdout={len(stdout)}b stderr={len(stderr)}b)", flush=True)
        self._log_output(label, stdout, stderr)
        if rc != 0:
            raise subprocess.CalledProcessError(rc, cmd, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

    @staticmethod
    def _log_output(label, stdout, stderr):
        if stdout and stdout.strip():
            print(f"[run] {label} stdout: {stdout.strip()[:2000]}", flush=True)
        if stderr and stderr.strip():
            print(f"[run] {label} stderr: {stderr.strip()[:2000]}", flush=True)

    def _send_event(self, obj):
        kind = obj.get("type")
        if kind in ("result", "error", "manual_download"):
            self._terminal_sent = True
        elif kind == "status":
            self._stage = obj.get("stage", self._stage)
        elif kind == "waiting":
            self._stage = "%s queue" % obj.get("stage", "")
        line = json.dumps(obj).encode() + b"\n"
        self.wfile.write(line)
        self.wfile.flush()

    def _send_file_result(self, filename, content_type, path):
        """Emit the terminal `result` event, then the file's raw bytes to end of
        stream.

        The payload used to ride inside that event as base64. Streaming the
        encode from disk kept *our* memory flat, but it made the browser
        materialise the book several times over: a 335MB epub became a 447MB
        NDJSON line, which the client accumulated into a string, copied into its
        event log, copied again out of JSON.parse, atob'd, and finally walked
        byte by byte into a Uint8Array. Peak heap ran past 2GB, the tab was
        killed mid-download, and the user saw the page "refresh" with no error to
        report (the log died with the tab). Books over ~250MB never once made it
        through. Handing over raw bytes lets the client push each chunk straight
        into a Blob, which browsers spill to disk, and drops 25% off the wire.

        The bytes can simply run to end of stream: /convert answers with
        `Connection: close` and no Content-Length, so the connection close is
        already what delimits the body. `size` is what lets the client tell a
        complete download from a truncated one -- without it a dropped
        connection would silently save a corrupt book, which is a worse failure
        than the crash this replaces.
        """
        self._stage = "result upload"
        self._send_event({
            "type": "result",
            "filename": filename,
            "content_type": content_type,
            "size": os.path.getsize(path),
        })
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, RESULT_CHUNK)
        self.wfile.flush()

    def _safe_terminal_event(self, event):
        """Emit a terminal event, swallowing write failures."""
        try:
            self._send_event(event)
        except Exception:
            pass

    def _safe_terminal_error(self, message, **extra):
        """Emit a terminal error event, swallowing write failures."""
        self._safe_terminal_event({"type": "error", "error": message, **extra})

    def _discard_body(self, length):
        """Read and drop a request body we are about to refuse."""
        while length > 0:
            chunk = self.rfile.read(min(UPLOAD_CHUNK, length))
            if not chunk:
                break
            length -= len(chunk)

    def _json_response(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _handle_shutdown(signum, _frame):
    """Start draining. Runs on the main thread, interrupting serve_forever()."""
    if _draining.is_set():
        return  # already draining; ignore repeats
    _draining.set()
    print(f"[drain] {_signal_name(-signum)} received; refusing new conversions",
          flush=True)
    # Keep serving while we drain: /health now answers 503 and /convert is
    # refused, so the proxy sees us go unhealthy promptly. Stopping the accept
    # loop here instead would leave both endpoints hanging until the socket
    # closed, which reads as a timeout rather than a clean "not me". The drain
    # runs off-thread because shutdown() must not be called from the thread
    # running serve_forever() -- it waits for that loop to exit.
    threading.Thread(target=_drain_then_stop, daemon=True).start()


def _drain_then_stop():
    """Let the in-flight conversion finish, then stop the accept loop."""
    _drain()
    _server.shutdown()


def _drain():
    """Wait for in-flight conversions, if any, to finish.

    Handler threads are daemons, so exiting the interpreter would kill a running
    acsmdownloader mid-fulfillment -- exactly the unrecoverable case we are
    avoiding. Requests that are only queued drop out on their own within
    QUEUE_HEARTBEAT (see _queue_notice), so this waits on real work.
    """
    start = time.monotonic()
    with _active_cond:
        drained = _active_cond.wait_for(lambda: _active == 0, timeout=DRAIN_TIMEOUT)
        remaining = _active
    if drained:
        print(f"[drain] idle after {time.monotonic() - start:.0f}s; exiting",
              flush=True)
        time.sleep(DRAIN_GRACE)
    else:
        print(f"[drain] {remaining} conversion(s) still in flight after "
              f"{DRAIN_TIMEOUT}s; exiting anyway before Fly SIGKILLs us", flush=True)


if __name__ == "__main__":
    os.makedirs(WORK_DIR, exist_ok=True)
    _server = ThreadingHTTPServer(("0.0.0.0", 8080), ConvertHandler)
    # Fly's default kill_signal is SIGINT; take SIGTERM too so the drain runs
    # however we're stopped.
    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)
    print(f"Server listening on port 8080 "
          f"(max {MAX_CONCURRENT_DOWNLOADS} concurrent downloads, "
          f"{MAX_CONCURRENT_DECRYPTS} concurrent decrypt)", flush=True)
    _server.serve_forever()  # returns once _drain_then_stop calls shutdown()
    print("[drain] accept loop stopped; exiting", flush=True)
