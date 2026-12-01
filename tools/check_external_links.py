#!/usr/bin/env python3
"""
tools/check_external_links.py
Find dead and moved external links across the archive. Run by hand, periodically —
never in CI (it needs the network, and big sites rate-limit automated requests).

Polite by design: single-threaded, one HTTP request per second (every redirect hop and
retry counts), honors Retry-After, and identifies itself as a link checker.

Three phases, each resumable:

  python3 tools/check_external_links.py collect
      Scan every tracked page for external http(s) links and resources, dedupe, and record
      where each appears. Writes .linkcheck/urls.json. No network.

  python3 tools/check_external_links.py check [--limit N] [--host SUBSTR] [--max-age DAYS]
      Check URLs one at a time, 1 s apart. Results are saved after every URL to
      .linkcheck/results.json, so Ctrl-C and re-run to resume. URLs checked within
      --max-age days (default 30) are skipped; --max-age 0 re-checks everything.

  python3 tools/check_external_links.py report [--wayback]
      Classify results (dead / moved / blocked / error / ok) and write .linkcheck/report.md
      and report.csv listing every page + line to fix. --wayback looks up an archived copy
      of each dead link near the article's year (also 1 s apart, cached).

A full check of ~4,000 URLs takes roughly 1.5-2 hours.
"""

import argparse
import csv
import http.client
import json
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / '.linkcheck'
URLS = OUT / 'urls.json'
RESULTS = OUT / 'results.json'
WAYBACK = OUT / 'wayback.json'

OWN_HOSTS = {'nitrateonline.com', 'www.nitrateonline.com', 'ppe.nitrateonline.com'}
DELAY = 1.0            # seconds between ANY two HTTP requests
TIMEOUT = 20           # seconds per request
MAX_HOPS = 6           # redirects followed per URL
MAX_RETRY_AFTER = 60   # cap on honoring Retry-After
USER_AGENT = 'Mozilla/5.0 (compatible; NitrateOnlineLinkCheck/1.0; +https://nitrateonline.com/)'

URL_ATTR = re.compile(r'\b(?:href|src)\s*=\s*["\'](https?://[^"\'\s<>]+)["\']', re.I)
YEAR_DIR = re.compile(r'^(199[6-9]|200[0-4])/')


# ── phase 1: collect ──────────────────────────────────────────────────────────

def collect():
    files = subprocess.run(['git', 'ls-files', '*.html'], cwd=ROOT, capture_output=True,
                           text=True, check=True).stdout.split()
    found = {}
    for rel in files:
        text = (ROOT / rel).read_text(encoding='utf-8', errors='replace')
        for m in URL_ATTR.finditer(text):
            url = m.group(1).replace('&amp;', '&')
            host = (urllib.parse.urlsplit(url).hostname or '').lower()
            if not host or host in OWN_HOSTS:
                continue
            line = text.count('\n', 0, m.start()) + 1
            found.setdefault(url, []).append({'file': rel, 'line': line})
    OUT.mkdir(exist_ok=True)
    URLS.write_text(json.dumps({'collected': now_iso(), 'urls': found}, indent=1, sort_keys=True))
    hosts = {}
    for url in found:
        h = urllib.parse.urlsplit(url).hostname.lower()
        hosts[h] = hosts.get(h, 0) + 1
    refs = sum(len(v) for v in found.values())
    print(f'{len(found)} unique external URLs ({refs} references in {len(files)} pages) -> {URLS.relative_to(ROOT)}')
    for h, n in sorted(hosts.items(), key=lambda x: -x[1])[:10]:
        print(f'  {n:6}  {h}')
    eta = len(found) * (DELAY + 0.3) / 3600
    print(f'Checking all of them takes roughly {eta:.1f} h at 1 request/s.')


# ── phase 2: check ────────────────────────────────────────────────────────────

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # we follow redirects ourselves, one paced hop at a time


OPENER = urllib.request.build_opener(NoRedirect)
_last_request = 0.0


def paced_request(url, method):
    """One HTTP request, never sooner than DELAY after the previous one."""
    global _last_request
    wait = DELAY - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, method=method, headers={
        'User-Agent': USER_AGENT, 'Accept': '*/*', 'Accept-Language': 'en'})
    try:
        resp = OPENER.open(req, timeout=TIMEOUT)
        status, headers = resp.status, resp.headers
        if method == 'GET':
            resp.read(1024)  # don't download whole pages
        resp.close()
        return status, headers, None
    except urllib.error.HTTPError as e:
        return e.code, e.headers, None
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, socket.gaierror):
            return None, None, 'dns'
        if isinstance(reason, ssl.SSLError):
            return None, None, f'tls: {reason.reason or reason}'
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return None, None, 'timeout'
        if isinstance(reason, ConnectionRefusedError):
            return None, None, 'refused'
        return None, None, f'error: {reason}'
    except (socket.timeout, TimeoutError):
        return None, None, 'timeout'
    except (http.client.HTTPException, ConnectionError, OSError, ValueError) as e:
        return None, None, f'error: {type(e).__name__}: {e}'
    finally:
        _last_request = time.monotonic()


def check_one(url):
    """Follow up to MAX_HOPS redirects. HEAD first; GET if the server rejects HEAD."""
    chain = []
    current = url
    for _ in range(MAX_HOPS + 1):
        status, headers, err = paced_request(current, 'HEAD')
        if status in (400, 403, 404, 405, 406, 429, 500, 501, 503) or err in ('timeout',):
            # Many servers mishandle HEAD; confirm with GET before judging.
            status, headers, err = paced_request(current, 'GET')
        if status in (429, 503) and headers and headers.get('Retry-After', '').isdigit():
            time.sleep(min(int(headers['Retry-After']), MAX_RETRY_AFTER))
            status, headers, err = paced_request(current, 'GET')
        if err:
            return {'status': None, 'error': err, 'chain': chain, 'final': current}
        if status in (301, 302, 303, 307, 308) and headers and headers.get('Location'):
            nxt = urllib.parse.urljoin(current, headers['Location'])
            chain.append({'status': status, 'url': current, 'to': nxt})
            if nxt == current:
                break
            current = nxt
            continue
        return {'status': status, 'error': None, 'chain': chain, 'final': current}
    return {'status': None, 'error': 'too many redirects', 'chain': chain, 'final': current}


def load_json(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def check(limit, host_filter, max_age):
    if not URLS.is_file():
        sys.exit('Run "collect" first.')
    urls = list(load_json(URLS, {})['urls'])
    results = load_json(RESULTS, {})
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
    todo = [u for u in urls
            if (not host_filter or host_filter.lower() in (urllib.parse.urlsplit(u).hostname or ''))
            and not (u in results and max_age > 0
                     and datetime.fromisoformat(results[u]['checked']) > cutoff)]
    if limit:
        todo = todo[:limit]
    print(f'{len(todo)} to check ({len(urls)} collected, {len(results)} already in results). Ctrl-C to stop; re-run resumes.')
    try:
        for i, url in enumerate(todo, 1):
            r = check_one(url)
            r['checked'] = now_iso()
            results[url] = r
            RESULTS.write_text(json.dumps(results, indent=1, sort_keys=True))
            label = r['error'] or r['status']
            moved = f' -> {r["final"]}' if r['chain'] and r['final'] != url else ''
            print(f'[{i}/{len(todo)}] {label}  {url}{moved}', flush=True)
    except KeyboardInterrupt:
        print('\nStopped; progress saved. Re-run "check" to resume.')


# ── phase 3: report ───────────────────────────────────────────────────────────

def classify(url, r):
    status, err = r.get('status'), r.get('error')
    # Browsers show an error page for a bad certificate too, so treat it as dead.
    if err in ('dns', 'refused') or (err or '').startswith('tls') or status in (404, 410):
        return 'dead'
    # 202 with no body is how AWS WAF (IMDb) answers a bot challenge.
    if status in (202, 401, 403, 429, 999):
        return 'blocked'
    if err or status is None or status >= 500:
        return 'error'
    if 200 <= status < 300:
        if not r.get('chain'):
            return 'ok'
        orig, final = urllib.parse.urlsplit(url), urllib.parse.urlsplit(r['final'])
        # Soft 404: a deep link that now lands on the site's (or another site's) home page.
        if orig.path.strip('/') and not final.path.strip('/') and not final.query:
            return 'dead'
        # Same page with a slug or trailing bits added (TMDB /movie/100 -> /movie/100-title).
        if (final.hostname or '').removeprefix('www.') == (orig.hostname or '').removeprefix('www.') \
                and final.path.startswith(orig.path.rstrip('/')) and orig.path.strip('/'):
            return 'ok'
        permanent = any(h['status'] in (301, 308) for h in r['chain'])
        if permanent and normalize(r['final']) != normalize(url):
            return 'moved'
        return 'ok'
    return 'error'


def normalize(u):
    """Ignore trivial differences (http->https, trailing slash, www.) when deciding 'moved'."""
    p = urllib.parse.urlsplit(u)
    host = (p.hostname or '').lower().removeprefix('www.')
    return f'{host}{p.path.rstrip("/")}?{p.query}'


def wayback_lookup(url, year, cache):
    key = f'{url}|{year}'
    if key in cache:
        return cache[key]
    api = 'https://archive.org/wayback/available?' + urllib.parse.urlencode(
        {'url': url, 'timestamp': f'{year}0101'})
    status, _, err = None, None, None
    snapshot = None
    global _last_request
    wait = DELAY - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    try:
        req = urllib.request.Request(api, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8', 'replace'))
        closest = data.get('archived_snapshots', {}).get('closest') or {}
        if closest.get('available') and str(closest.get('status', '200')).startswith('2'):
            snapshot = closest['url'].replace('http://web.archive.org', 'https://web.archive.org')
    except (urllib.error.URLError, OSError, ValueError):
        snapshot = None
    finally:
        _last_request = time.monotonic()
    cache[key] = snapshot
    WAYBACK.write_text(json.dumps(cache, indent=1, sort_keys=True))
    return snapshot


def report(wayback):
    urls = load_json(URLS, {}).get('urls', {})
    results = load_json(RESULTS, {})
    if not results:
        sys.exit('No results yet: run "check" first.')
    cache = load_json(WAYBACK, {})
    groups = {'dead': [], 'moved': [], 'blocked': [], 'error': [], 'ok': []}
    for url, r in results.items():
        groups[classify(url, r)].append((url, r))

    if wayback:
        print(f'Looking up Wayback snapshots for {len(groups["dead"])} dead URLs (1 request/s)...')
    rows = []
    for cls in ('dead', 'moved', 'blocked', 'error'):
        for url, r in sorted(groups[cls]):
            refs = urls.get(url, [])
            years = sorted({m.group(1) for ref in refs if (m := YEAR_DIR.match(ref['file']))})
            suggestion = ''
            if cls == 'moved':
                suggestion = r['final']
            elif cls == 'dead' and wayback:
                suggestion = wayback_lookup(url, years[0] if years else '2000', cache) or ''
            detail = r.get('error') or str(r.get('status'))
            for ref in refs or [{'file': '?', 'line': ''}]:
                rows.append({'class': cls, 'url': url, 'result': detail, 'suggestion': suggestion,
                             'file': ref['file'], 'line': ref['line'], 'checked': r.get('checked', '')})

    with open(OUT / 'report.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['class', 'url', 'result', 'suggestion', 'file', 'line', 'checked'])
        w.writeheader()
        w.writerows(rows)

    total = sum(len(v) for v in groups.values())
    md = [f'# External link report', '',
          f'Generated {now_iso()} from {total} checked URLs ({len(urls)} collected).', '',
          '| Class | URLs | Meaning |', '|---|---|---|',
          f'| dead | {len(groups["dead"])} | 404/410, domain gone, bad certificate, or a deep link that now lands on a home page — replace (Wayback) or remove |',
          f'| moved | {len(groups["moved"])} | permanent redirect to a different URL — update the link |',
          f'| blocked | {len(groups["blocked"])} | 202 bot challenge or 401/403/429 — the site refused an automated check; verify by hand |',
          f'| error | {len(groups["error"])} | timeout, TLS or 5xx — often temporary; re-check later |',
          f'| ok | {len(groups["ok"])} | fine |', '']
    titles = {'dead': 'Dead', 'moved': 'Moved', 'blocked': 'Blocked (check by hand)', 'error': 'Errors (re-check)'}
    for cls in ('dead', 'moved', 'blocked', 'error'):
        if not groups[cls]:
            continue
        md += [f'## {titles[cls]} ({len(groups[cls])})', '']
        for url, r in sorted(groups[cls]):
            refs = urls.get(url, [])
            md.append(f'- `{url}` — {r.get("error") or r.get("status")}')
            sugg = r['final'] if cls == 'moved' else (cache.get(f'{url}|{next((m.group(1) for ref in refs if (m := YEAR_DIR.match(ref["file"]))), "2000")}') if cls == 'dead' else None)
            if sugg:
                md.append(f'  - suggested: {sugg}')
            shown = ', '.join(f'{x["file"]}:{x["line"]}' for x in refs[:8])
            more = f' (+{len(refs) - 8} more)' if len(refs) > 8 else ''
            md.append(f'  - in: {shown}{more}')
        md.append('')
    (OUT / 'report.md').write_text('\n'.join(md) + '\n')
    print(' · '.join(f'{k}: {len(v)}' for k, v in groups.items()))
    print(f'Wrote {(OUT / "report.md").relative_to(ROOT)} and report.csv ({len(rows)} rows to fix)')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('collect', help='scan pages, dedupe external URLs (no network)')
    c = sub.add_parser('check', help='check URLs sequentially, 1 request/s, resumable')
    c.add_argument('--limit', type=int, default=0, help='check at most N URLs this run')
    c.add_argument('--host', default='', help='only URLs whose host contains this text')
    c.add_argument('--max-age', type=int, default=30, help='skip URLs checked within N days (0 = recheck all)')
    r = sub.add_parser('report', help='write .linkcheck/report.md and report.csv')
    r.add_argument('--wayback', action='store_true', help='suggest Wayback Machine snapshots for dead links')
    a = ap.parse_args()
    if a.cmd == 'collect':
        collect()
    elif a.cmd == 'check':
        check(a.limit, a.host, a.max_age)
    else:
        report(a.wayback)


if __name__ == '__main__':
    main()
