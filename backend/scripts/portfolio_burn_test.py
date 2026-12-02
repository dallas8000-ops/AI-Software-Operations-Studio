#!/usr/bin/env python
"""Live portfolio burn test: read-only checks against every catalog app over the public internet.

Per app: DNS, TLS, health, landing page, 404 handling, webhook rejection of unsigned posts, auth
boundaries, a short concurrent load, and repeated-request stability. Nothing is written to any app:
the only POSTs are deliberately invalid and must be rejected.

    python scripts/portfolio_burn_test.py --json results.json --markdown results.md

If the local resolver cannot resolve a host (e.g. after a VPN change) it falls back to DNS-over-HTTPS.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import http.client
import json
import os
import re
import socket
import ssl
import statistics
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from apps.stripe_core.portfolio_catalog import PORTFOLIO_CATALOG, catalog_live_urls, is_stripe_exempt_slug  # noqa: E402

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
UA = "OperationsStudio-BurnTest/1.0"
TIMEOUT = 40
LOAD_REQUESTS = 30
LOAD_WORKERS = 10
STABILITY_ROUNDS = 6
MIN_CERT_DAYS = 14
LOAD_P95_LIMIT_S = 6.0
_ctx = ssl.create_default_context()


# --------------------------------------------------------------------------- transport
def doh_resolve(host: str) -> str | None:
    request = urllib.request.Request(
        f"https://1.1.1.1/dns-query?name={host}&type=A", headers={"Accept": "application/dns-json", "User-Agent": UA}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            for answer in json.loads(response.read()).get("Answer", []):
                if answer.get("type") == 1:
                    return answer["data"]
    except Exception:
        return None
    return None


_dns_note: dict[str, str] = {}


def resolve(host: str) -> str:
    try:
        ip = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        _dns_note.setdefault(host, "system")
        return ip
    except socket.gaierror:
        ip = doh_resolve(host)
        if not ip:
            raise
        _dns_note.setdefault(host, "doh-fallback")
        return ip


class Response:
    def __init__(self, status: int, headers: dict[str, str], body: bytes, elapsed: float, url: str, cert_days: int | None):
        self.status, self.headers, self.body, self.elapsed, self.url, self.cert_days = status, headers, body, elapsed, url, cert_days

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def request(url: str, method: str = "GET", body: bytes | None = None, headers: dict[str, str] | None = None,
            follow: int = 4, timeout: float = TIMEOUT) -> Response:
    started = time.monotonic()
    for _ in range(follow + 1):
        parts = urlparse(url)
        host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        ip = resolve(host)
        sock = socket.create_connection((ip, port), timeout=timeout)
        cert_days = None
        if parts.scheme == "https":
            sock = _ctx.wrap_socket(sock, server_hostname=host)
            cert = sock.getpeercert()
            if cert and cert.get("notAfter"):
                cert_days = int((ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) // 86400)
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = sock
        send = {"User-Agent": UA, "Accept": "*/*", **(headers or {})}
        try:
            conn.request(method, path, body=body, headers=send)
            reply = conn.getresponse()
            data = reply.read(400_000)
            hdrs = {k.lower(): v for k, v in reply.getheaders()}
            status = reply.status
        finally:
            conn.close()
        if status in (301, 302, 303, 307, 308) and hdrs.get("location") and follow:
            url, follow = urljoin(url, hdrs["location"]), follow - 1
            if status in (301, 302, 303):
                method, body = "GET", None
            continue
        return Response(status, hdrs, data, time.monotonic() - started, url, cert_days)
    return Response(status, hdrs, data, time.monotonic() - started, url, cert_days)


# --------------------------------------------------------------------------- results
RESULTS: list[dict] = []


def record(app: str, test: str, status: str, detail: str = "", ms: float | None = None) -> None:
    RESULTS.append({"app": app, "test": test, "status": status, "detail": detail, "ms": None if ms is None else round(ms)})
    print(f"[{status}] {app:<34} {test:<28} {detail[:150]}", flush=True)


def safely(app: str, test: str, fn) -> None:
    try:
        fn()
    except Exception as exc:  # a crash in one check is itself a failed check
        record(app, test, FAIL, f"{type(exc).__name__}: {str(exc)[:140]}")


def looks_html(text: str) -> bool:
    return text.lstrip("\ufeff \r\n\t").lower().startswith(("<!doctype", "<html"))


def unhealthy_body(body: str) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    if data.get("ok") is False:
        return "ok=false"
    for key in ("db", "database"):
        if data.get(key) is False:
            return f"{key}=false"
    status = str(data.get("status", "")).strip().lower()
    if status in {"error", "unhealthy", "down", "fail", "failed", "degraded"}:
        return f"status={status}"
    for key, value in data.items():
        if key != "status" and isinstance(value, str) and value.strip().lower() in {"error", "down", "unhealthy", "failed", "unreachable", "disconnected"}:
            return f"{key}={value.strip().lower()}"
    return ""


# --------------------------------------------------------------------------- per-app checks
def check_app(entry: dict) -> None:
    name = str(entry.get("projectSlug") or entry["id"])
    api = str(entry["productionUrl"]).rstrip("/")
    host = urlparse(api).hostname
    urls = catalog_live_urls(entry)
    landing = urls.get("portfolioDemoUrl") or urls.get("webUrl") or api
    health = api + "/" + str(entry.get("healthPath") or "/health/").lstrip("/")

    def dns() -> None:
        ip = resolve(host)
        record(name, "dns", PASS, f"{host} -> {ip} ({_dns_note.get(host)})")

    def tls() -> None:
        r = request(api + "/")
        if r.cert_days is None:
            record(name, "tls", FAIL, "no certificate presented")
        elif r.cert_days < MIN_CERT_DAYS:
            record(name, "tls", FAIL, f"certificate expires in {r.cert_days} days")
        else:
            record(name, "tls", PASS, f"valid, {r.cert_days} days left")

    def http_redirect() -> None:
        try:
            r = request(f"http://{host}/", follow=0, timeout=15)
        except OSError as exc:
            record(name, "http->https", PASS, f"plain http refused ({type(exc).__name__})")
            return
        ok = r.status in (301, 302, 307, 308) and r.headers.get("location", "").startswith("https://")
        record(name, "http->https", PASS if ok else FAIL, f"status {r.status}")

    def health_check() -> None:
        r = request(health)
        problem = (
            f"HTTP {r.status}" if not 200 <= r.status < 300
            else "returned a web page, not a health response" if looks_html(r.text) and urlparse(health).path not in ("", "/")
            else unhealthy_body(r.text)
        )
        record(name, "health", FAIL if problem else PASS, problem or f"HTTP {r.status}, {r.text[:60].strip()!r}", r.elapsed * 1000)

    def landing_page() -> None:
        r = request(landing)
        title = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.I | re.S)
        title_text = re.sub(r"\s+", " ", title.group(1)).strip() if title else ""
        if r.status >= 400:
            record(name, "landing page", FAIL, f"{landing} -> HTTP {r.status}", r.elapsed * 1000)
        elif not looks_html(r.text):
            record(name, "landing page", FAIL, f"{landing} did not return a web page (JSON/other)", r.elapsed * 1000)
        elif not title_text:
            record(name, "landing page", FAIL, f"{landing} has no page title", r.elapsed * 1000)
        else:
            record(name, "landing page", PASS, f"{title_text[:70]!r}", r.elapsed * 1000)

    def not_found() -> None:
        r = request(f"{api}/burn-test-{uuid.uuid4().hex[:8]}/nothing-here")
        leaked = any(s in r.text for s in ("Traceback (most recent call last)", "django.core", "File \"/"))
        if r.status >= 500:
            record(name, "unknown path -> 404", FAIL, f"HTTP {r.status}")
        elif leaked:
            record(name, "unknown path -> 404", FAIL, "response leaks a stack trace")
        else:
            record(name, "unknown path -> 404", PASS, f"HTTP {r.status}, no stack trace")

    def webhook() -> None:
        path = entry.get("webhookPath")
        if is_stripe_exempt_slug(str(entry.get("projectSlug") or "")) or not path:
            record(name, "webhook rejects unsigned", SKIP, "app takes no Stripe webhooks")
            return
        r = request(api + path, "POST", b"{}", {"Content-Type": "application/json"})
        if r.status in (400, 401, 403):
            record(name, "webhook rejects unsigned", PASS, f"HTTP {r.status} (signature required)", r.elapsed * 1000)
        elif r.status == 404 or (200 <= r.status < 300 and looks_html(r.text)):
            record(name, "webhook rejects unsigned", FAIL, f"route {path} is not served (HTTP {r.status})", r.elapsed * 1000)
        elif 200 <= r.status < 300:
            record(name, "webhook rejects unsigned", FAIL, f"HTTP {r.status}: accepted an UNSIGNED event", r.elapsed * 1000)
        else:
            record(name, "webhook rejects unsigned", FAIL, f"HTTP {r.status}: handler error on an unsigned post", r.elapsed * 1000)

    def load() -> None:
        request(health)  # wake a sleeping app before measuring
        timings: list[float] = []
        errors: list[str] = []

        def one(_):
            try:
                r = request(health, timeout=60)
                if not 200 <= r.status < 300:
                    errors.append(f"HTTP {r.status}")
                return r.elapsed
            except Exception as exc:
                errors.append(type(exc).__name__)
                return None

        with cf.ThreadPoolExecutor(LOAD_WORKERS) as pool:
            for elapsed in pool.map(one, range(LOAD_REQUESTS)):
                if elapsed is not None:
                    timings.append(elapsed)
        if not timings:
            record(name, f"load {LOAD_REQUESTS}x{LOAD_WORKERS}", FAIL, f"all requests failed: {errors[:3]}")
            return
        p95 = sorted(timings)[max(0, int(len(timings) * 0.95) - 1)]
        detail = f"ok {len(timings)}/{LOAD_REQUESTS}, p50 {statistics.median(timings) * 1000:.0f}ms, p95 {p95 * 1000:.0f}ms"
        bad = errors or p95 > LOAD_P95_LIMIT_S
        record(name, f"load {LOAD_REQUESTS}x{LOAD_WORKERS}", FAIL if bad else PASS, detail + (f", errors {errors[:3]}" if errors else ""))

    def stability() -> None:
        fails = []
        for _ in range(STABILITY_ROUNDS):
            r = request(health)
            if not 200 <= r.status < 300 or unhealthy_body(r.text):
                fails.append(r.status)
            time.sleep(0.5)
        record(name, f"stability x{STABILITY_ROUNDS}", FAIL if fails else PASS, f"{STABILITY_ROUNDS - len(fails)}/{STABILITY_ROUNDS} healthy")

    def advisory_headers() -> None:
        r = request(landing)
        missing = [h for h in ("strict-transport-security", "x-content-type-options") if h not in r.headers]
        record(name, "security headers (advisory)", WARN if missing else PASS, f"missing {', '.join(missing)}" if missing else "HSTS + nosniff present")

    for label, fn in (
        ("dns", dns), ("tls", tls), ("http->https", http_redirect), ("health", health_check), ("landing page", landing_page),
        ("unknown path -> 404", not_found), ("webhook rejects unsigned", webhook), (f"load {LOAD_REQUESTS}x{LOAD_WORKERS}", load),
        (f"stability x{STABILITY_ROUNDS}", stability), ("security headers (advisory)", advisory_headers),
    ):
        safely(name, label, fn)


# --------------------------------------------------------------------------- functional checks
def functional_checks() -> None:
    def kistie() -> None:
        r = request("https://kistie-store-production.up.railway.app/shop/")
        listed = re.search(r"(\d+)\s+items", r.text)
        buttons = len(re.findall(r"(?i)add to cart", r.text))
        ok = r.status == 200 and buttons >= 5
        record("kistie-store", "shop shows products", PASS if ok else FAIL, f"HTTP {r.status}, {listed.group(1) if listed else '?'} items listed, {buttons} add-to-cart buttons", r.elapsed * 1000)

    def dbops_login() -> None:
        r = request("https://dbops.gilliomfrontlinedigital.com/auth/login", "POST", b'{"email":"nobody@example.invalid","password":"wrong-password"}', {"Content-Type": "application/json"})
        record("dbops-control-center", "bad login rejected cleanly", PASS if r.status in (400, 401, 422) else FAIL, f"HTTP {r.status}", r.elapsed * 1000)

    def dbops_api_and_web() -> None:
        web = request("https://dbops.gilliomfrontlinedigital.com/")
        billing = request("https://dbops.gilliomfrontlinedigital.com/health/billing")
        okb = billing.status == 200 and '"status":"ok"' in billing.text.replace(" ", "")
        record("dbops-control-center", "web app + billing health", PASS if web.status == 200 and looks_html(web.text) and okb else FAIL, f"web {web.status}, billing {billing.status} {'ok' if okb else 'not ok'}")

    def studio_auth() -> None:
        for path in ("/api/v1/projects/", "/api/v1/portfolio-sweep/findings/"):
            r = request("https://studio.gilliomfrontlinedigital.com" + path)
            record("stripe-installer", f"anonymous blocked {path}", PASS if r.status in (401, 403) else FAIL, f"HTTP {r.status}", r.elapsed * 1000)

    def studio_health() -> None:
        r = request("https://studio.gilliomfrontlinedigital.com/health/")
        record("stripe-installer", "studio web /health/", PASS if r.status == 200 and not looks_html(r.text) else FAIL, f"HTTP {r.status}", r.elapsed * 1000)

    def memory_auth() -> None:
        r = request("https://ai-memory-engine-production.up.railway.app/memories", "POST", b'{"text":"burn test"}', {"Content-Type": "application/json"})
        record("ai-memory-engine", "writes need auth", PASS if r.status in (401, 403) else FAIL, f"HTTP {r.status}" + (" (an anonymous write was accepted)" if r.status < 300 else ""), r.elapsed * 1000)

    def demos() -> None:
        for slug, url in (("elite-fintech-systems", "https://elite-fintech-web-production.up.railway.app/demo"),
                          ("agripay-logistics-ai", "https://agripay-api-production.up.railway.app/demo"),
                          ("specwright", "https://specwright-web-production.up.railway.app/")):
            r = request(url)
            record(slug, "public demo/web loads", PASS if r.status == 200 and looks_html(r.text) else FAIL, f"{url} -> HTTP {r.status}", r.elapsed * 1000)

    for fn in (kistie, dbops_login, dbops_api_and_web, studio_auth, studio_health, memory_auth, demos):
        safely(fn.__name__, "functional", fn)


# --------------------------------------------------------------------------- reporting
def markdown(started: str) -> str:
    counts = {s: sum(1 for r in RESULTS if r["status"] == s) for s in (PASS, FAIL, WARN, SKIP)}
    lines = [f"Run started {started}. **{counts[PASS]} passed, {counts[FAIL]} failed, {counts[WARN]} advisory, {counts[SKIP]} skipped** ({len(RESULTS)} checks).", ""]
    apps = list(dict.fromkeys(r["app"] for r in RESULTS))
    lines += ["| App | Pass | Fail | Advisory | Skipped |", "|---|---|---|---|---|"]
    for app in apps:
        rows = [r for r in RESULTS if r["app"] == app]
        lines.append(f"| {app} | " + " | ".join(str(sum(1 for r in rows if r['status'] == s)) for s in (PASS, FAIL, WARN, SKIP)) + " |")
    lines += ["", "| Result | App | Check | Detail |", "|---|---|---|---|"]
    order = {FAIL: 0, WARN: 1, PASS: 2, SKIP: 3}
    for r in sorted(RESULTS, key=lambda r: (order[r["status"]], r["app"], r["test"])):
        lines.append(f"| {r['status']} | {r['app']} | {r['test']} | {r['detail'].replace('|', '/')[:160]} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json")
    parser.add_argument("--markdown")
    parser.add_argument("--only", action="append", help="catalog projectSlug to test (repeatable)")
    args = parser.parse_args()
    started = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    entries = [e for e in PORTFOLIO_CATALOG if not e.get("merged") and e.get("productionUrl")]
    if args.only:
        entries = [e for e in entries if e.get("projectSlug") in args.only]
    print(f"\n=== Portfolio burn test: {len(entries)} apps, {started} ===\n")
    for entry in entries:
        safely(str(entry.get("projectSlug")), "app checks", lambda e=entry: check_app(e))
    if not args.only:
        functional_checks()
    if args.json:
        Path(args.json).write_text(json.dumps({"startedAt": started, "results": RESULTS}, indent=2), encoding="utf-8")
    report = markdown(started)
    if args.markdown:
        Path(args.markdown).write_text(report, encoding="utf-8")
    failed = sum(1 for r in RESULTS if r["status"] == FAIL)
    print(f"\n=== {sum(1 for r in RESULTS if r['status'] == PASS)} passed, {failed} failed, {sum(1 for r in RESULTS if r['status'] == WARN)} advisory ===")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
