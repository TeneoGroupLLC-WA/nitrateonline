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

  python3 tools/check_external_links.py imdb-dataset [--refresh]
      Checks every IMDb title ID offline against IMDb's official dataset (title.basics.tsv.gz,
      personal/non-commercial use; downloaded to .linkcheck/ on first run and when >30 days
      old). Flags IDs that are not current titles (404, or merged into another ID), IDs whose
      title/year doesn't match the film in the review page's JSON-LD, the same for the IDs
      queued for IMDb submission (data/imdb_missing.csv), and suggests IDs for review pages
      with no IMDb link. Writes .linkcheck/imdb-dataset.md/.csv and imdb-flagged.json.

  uv run --with playwright python3 tools/check_external_links.py imdb-browser [--only-flagged] [--limit N] [--delay S]
      www.imdb.com answers plain HTTP clients with a bot challenge (202), so `check` skips it.
      This drives your installed Chrome (Playwright, channel "chrome", visible window, own
      profile in .linkcheck/chrome-profile) one page at a time, --delay seconds apart (default 4).
      Records each page's status and IMDb title/year. --only-flagged loads just the IDs
      imdb-dataset flagged, to see whether each is a 404 or redirects (and where).
      If a CAPTCHA appears it PAUSES (up to 5 min) for you to solve it in the window, then
      continues; the profile keeps the verification cookie. It never solves one itself; if
      unsolved it stops with progress saved.

  python3 tools/check_external_links.py report [--wayback]
      Classify results (dead / moved / blocked / error / ok) and write .linkcheck/report.md
      and report.csv listing every page + line to fix. --wayback looks up an archived copy
      of each dead link near the article's year (also 1 s apart, cached).

A full `check` (~2,600 non-IMDb URLs) takes about an hour; `imdb-browser` (~1,400 pages at 4 s)
about 1.5-2 hours. The report also flags review pages whose IMDb link points at a differently
titled film ("wrong film?").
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
PROFILE = OUT / 'chrome-profile'
IMDB = re.compile(r'^https?://www\.imdb\.com/', re.I)
BROWSER_DELAY = 4.0    # seconds between IMDb page loads in imdb-browser
DATASET = OUT / 'title.basics.tsv.gz'
DATASET_URL = 'https://datasets.imdbws.com/title.basics.tsv.gz'
DATASET_MAX_AGE = 30   # days before re-downloading
FLAGGED = OUT / 'imdb-flagged.json'
TT = re.compile(r'imdb\.com/title/(tt\d{7,9})', re.I)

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
        e.close()  # release the connection (3xx/4xx/5xx responses carry one too)
        return e.code, e.headers, None
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, socket.gaierror):
            return None, None, 'dns'
        if isinstance(reason, ssl.SSLError):
            return None, None, f'tls: {getattr(reason, "reason", None) or reason}'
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


def check(limit, host_filter, max_age, include_imdb=False):
    if not URLS.is_file():
        sys.exit('Run "collect" first.')
    urls = list(load_json(URLS, {})['urls'])
    results = load_json(RESULTS, {})
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
    todo = [u for u in urls
            if (include_imdb or not IMDB.match(u))
            and (not host_filter or host_filter.lower() in (urllib.parse.urlsplit(u).hostname or ''))
            and not (u in results and max_age > 0
                     and datetime.fromisoformat(results[u]['checked']) > cutoff)]
    if limit:
        todo = todo[:limit]
    skipped = '' if include_imdb else ' www.imdb.com skipped: use imdb-browser.'
    print(f'{len(todo)} to check ({len(urls)} collected, {len(results)} already in results).{skipped} '
          'Ctrl-C to stop; re-run resumes.')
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


# ── phase 2b: IMDb via a real browser ─────────────────────────────────────────

CAPTCHA_WAIT = 300  # seconds to wait for a human to solve a CAPTCHA in the visible window
CAPTCHA_MARKERS = ('captcha-container', 'awswaf-captcha', 'amzn-captcha', 'Enter the characters you see')


def imdb_browser(limit, delay, max_age, headless, only_flagged=False):
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        sys.exit('Playwright not installed. Run:\n'
                 '  uv run --with playwright python3 tools/check_external_links.py imdb-browser')
    if not URLS.is_file():
        sys.exit('Run "collect" first.')
    urls = [u for u in load_json(URLS, {})['urls'] if IMDB.match(u)]
    if only_flagged:
        if not FLAGGED.is_file():
            sys.exit('Run "imdb-dataset" first.')
        flagged = set(load_json(FLAGGED, {}).get('ids', []))
        urls = [u for u in urls if (m := TT.search(u)) and m.group(1) in flagged]
        max_age = 0  # always re-load flagged pages
    results = load_json(RESULTS, {})
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
    todo = [u for u in urls
            if not (u in results and results[u].get('via') == 'browser' and max_age > 0
                    and datetime.fromisoformat(results[u]['checked']) > cutoff)]
    if limit:
        todo = todo[:limit]
    print(f'{len(todo)} IMDb pages to load, {delay:g} s apart (~{len(todo) * (delay + 2) / 3600:.1f} h). '
          'Ctrl-C to stop; re-run resumes.')
    if not todo:
        return
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(PROFILE), channel='chrome', headless=headless,
                                                    viewport={'width': 1200, 'height': 900})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        last = 0.0
        try:
            for i, url in enumerate(todo, 1):
                wait = delay - (time.monotonic() - last)
                if wait > 0:
                    time.sleep(wait)
                last = time.monotonic()
                r = {'via': 'browser', 'chain': [], 'final': url, 'error': None, 'status': None}
                try:
                    resp = page.goto(url, wait_until='domcontentloaded', timeout=45000)
                    r['status'] = resp.status if resp else None
                    # A 202 challenge page runs JS and reloads itself; wait for the real page.
                    try:
                        page.wait_for_function("document.title && /IMDb/.test(document.title)", timeout=25000)
                    except PWTimeout:
                        pass
                    html = page.content()
                    hit = next((m for m in CAPTCHA_MARKERS if m in html), None)
                    if hit and not headless:
                        print(f'[{i}/{len(todo)}] CAPTCHA ("{page.title()}"). Solve it in the Chrome window — '
                              f'waiting up to {CAPTCHA_WAIT // 60} min ...', flush=True)
                        try:
                            page.wait_for_function(
                                "document.title && /IMDb/.test(document.title) && "
                                "!document.querySelector('#captcha-container')", timeout=CAPTCHA_WAIT * 1000)
                            html, hit = page.content(), None
                            print('  solved, continuing.', flush=True)
                        except PWTimeout:
                            pass
                    if hit:
                        shot = OUT / 'captcha.png'
                        page.screenshot(path=str(shot))
                        print(f'[{i}/{len(todo)}] CAPTCHA not solved at {url} (screenshot {shot.relative_to(ROOT)}) '
                              '— stopping. Progress saved; re-run to resume.')
                        break
                    status = page.evaluate("(performance.getEntriesByType('navigation')[0] || {}).responseStatus || 0")
                    r['status'] = status or r['status']
                    r['final'] = page.url
                    r['imdb_title'] = page.title().removesuffix(' - IMDb').strip()
                    if r['imdb_title'].startswith('404') or r['status'] == 404:
                        r['status'] = 404
                    elif not r['imdb_title'] or 'IMDb' not in page.title():
                        r['error'] = 'no IMDb page loaded (challenge did not clear?)'
                except PWTimeout:
                    r['error'] = 'timeout'
                except Exception as e:  # browser/network errors: record and move on
                    r['error'] = f'error: {type(e).__name__}: {str(e)[:120]}'
                r['checked'] = now_iso()
                results[url] = r
                RESULTS.write_text(json.dumps(results, indent=1, sort_keys=True))
                print(f'[{i}/{len(todo)}] {r["error"] or r["status"]}  {url}  {r.get("imdb_title", "")}', flush=True)
        except KeyboardInterrupt:
            print('\nStopped; progress saved. Re-run "imdb-browser" to resume.')
        finally:
            ctx.close()


STOP = {'the', 'a', 'an', 'of', 'and', 'in', 'on', 'la', 'le', 'les', 'el', 'de', 'review', 'nitrate', 'online'}


def words(text):
    return {w for w in re.findall(r'[a-z0-9]+', text.lower().replace("'", '')) if w not in STOP and len(w) > 1}


_page_titles = {}


def page_title(rel):
    if rel not in _page_titles:
        try:
            html = (ROOT / rel).read_text(encoding='utf-8', errors='replace')
            m = re.search(r'<title>(.*?)</title>', html, re.S | re.I)
            _page_titles[rel] = re.sub(r'\s+', ' ', m.group(1)) if m else ''
        except OSError:
            _page_titles[rel] = ''
    return _page_titles[rel]


def wrong_film(url, r, refs):
    """IMDb title shares no words with the review page that links to it (review pages only)."""
    t = r.get('imdb_title')
    if r.get('via') != 'browser' or r.get('status') != 200 or not t:
        return False
    imdb_words = words(re.sub(r'\(\d{4}.*?\)$', '', t))
    reviews = [x for x in refs if re.match(r'^\d{4}/r', x['file'])]
    return bool(imdb_words) and bool(reviews) and all(not (imdb_words & words(page_title(x['file']))) for x in reviews)


# ── phase 2c: IMDb IDs against the official dataset (offline) ─────────────────

def ensure_dataset(refresh):
    fresh = DATASET.is_file() and (time.time() - DATASET.stat().st_mtime) < DATASET_MAX_AGE * 86400
    if fresh and not refresh:
        return
    OUT.mkdir(exist_ok=True)
    print(f'Downloading {DATASET_URL} (~200 MB; IMDb datasets are for personal and '
          'non-commercial use: https://developer.imdb.com/non-commercial-datasets/) ...', flush=True)
    part = DATASET.with_suffix('.part')
    req = urllib.request.Request(DATASET_URL, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp, open(part, 'wb') as f:
        total = int(resp.headers.get('Content-Length') or 0)
        done = 0
        while chunk := resp.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if total:
                print(f'\r  {done >> 20} / {total >> 20} MB', end='', flush=True)
    print()
    part.replace(DATASET)


def norm_title(t):
    import unicodedata
    t = unicodedata.normalize('NFKD', html_unescape(t)).encode('ascii', 'ignore').decode().lower()
    t = t.replace('&', ' and ')
    t = re.sub(r"[\'’]", '', t)
    t = re.sub(r'[^a-z0-9]+', ' ', t).strip()
    t = re.sub(r'^(the|a|an) ', '', t)
    t = re.sub(r', (the|a|an)$', '', t)
    return t


def html_unescape(t):
    import html as _html
    return _html.unescape(t)


def page_movies(rel):
    """Film name/year/IMDb ID from a page's JSON-LD Movie objects."""
    text = (ROOT / rel).read_text(encoding='utf-8', errors='replace')
    out = []
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', text, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                if x.get('@type') == 'Movie' and x.get('name'):
                    same = x.get('sameAs') or ''
                    same = ' '.join(same) if isinstance(same, list) else same
                    tt = TT.search(same)
                    year = str(x.get('dateCreated') or x.get('datePublished') or '')[:4]
                    out.append({'name': x['name'], 'year': year if year.isdigit() else '',
                                'tt': tt.group(1) if tt else None})
                stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    return out, text


SUGGEST_TYPES = {'movie', 'tvMovie', 'video', 'short', 'tvSpecial', 'tvMiniSeries', 'tvSeries', 'tvShort'}


def imdb_dataset(refresh):
    ensure_dataset(refresh)
    pages = subprocess.run(['git', 'ls-files', '*.html'], cwd=ROOT, capture_output=True,
                           text=True, check=True).stdout.split()
    refs = {}          # tt -> [{file, line}]
    expect = {}        # tt -> [(file, film name, year)] from review-page JSON-LD
    unlinked = []      # review pages with no IMDb title link: (file, name, year)
    for rel in pages:
        movies, text = page_movies(rel)
        for m in TT.finditer(text):
            refs.setdefault(m.group(1), []).append({'file': rel, 'line': text.count('\n', 0, m.start()) + 1})
        is_review = bool(re.match(r'^\d{4}/r', rel))
        for mv in movies:
            if mv['tt'] and is_review:
                expect.setdefault(mv['tt'], []).append((rel, mv['name'], mv['year']))
        if is_review and not TT.search(text) and not re.search(r'http-equiv=["\']refresh', text, re.I):
            if movies:
                unlinked.append((rel, re.sub(r'^(Review|Feature):\s*', '', movies[0]['name']), movies[0]['year']))
            else:
                t = re.search(r'<title>(.*?)</title>', text, re.S | re.I)
                name = re.sub(r'\s*[—|-]\s*Nitrate Online.*$', '', t.group(1)).strip() if t else rel
                unlinked.append((rel, re.sub(r'^(Review|Feature):\s*', '', name), ''))
    queued = {}
    missing_csv = ROOT / 'data' / 'imdb_missing.csv'
    if missing_csv.is_file():
        with open(missing_csv, newline='') as f:
            for row in csv.DictReader(f):
                queued[row['imdb_id']] = row

    want_ids = set(refs) | set(queued)
    want_titles = {norm_title(name) for _, name, _ in unlinked}  # computed after cleanup above
    found, candidates = {}, {}
    import gzip
    print(f'Reading {DATASET.name} for {len(want_ids)} IDs and {len(unlinked)} unlinked reviews ...', flush=True)
    with gzip.open(DATASET, 'rt', encoding='utf-8', newline='') as f:
        next(f)
        for line in f:
            tconst, ttype, primary, original, _adult, start = line.split('\t', 6)[:6]
            if tconst in want_ids:
                found[tconst] = {'type': ttype, 'title': primary, 'original': original, 'year': start}
            if ttype in SUGGEST_TYPES:
                for t in {norm_title(primary), norm_title(original)}:
                    if t in want_titles:
                        candidates.setdefault(t, []).append((tconst, primary, start, ttype))

    def title_ok(name, rec):
        n = norm_title(name)
        a, b = norm_title(rec['title']), norm_title(rec['original'])
        return n in (a, b) or (len(n) > 3 and (n in a or a in n or n in b or b in n))

    def year_ok(year, rec):
        return not year or not rec['year'].isdigit() or abs(int(year) - int(rec['year'])) <= 2

    rows = []
    flagged = set()
    for tt in sorted(want_ids):
        rec = found.get(tt)
        where = refs.get(tt, [])
        src = 'site' if where else 'queued'
        if not rec:
            flagged.add(tt)
            rows.append({'issue': 'not-current', 'tt': tt, 'detail': 'not in IMDb dataset: 404 or merged',
                         'imdb': '', 'page': where[0]['file'] if where else queued[tt]['review_url'],
                         'source': src})
            continue
        for rel, name, year in expect.get(tt, []):
            if not (title_ok(name, rec) and year_ok(year, rec)):
                flagged.add(tt)
                rows.append({'issue': 'mismatch', 'tt': tt, 'detail': f'page: {html_unescape(name)} ({year or "?"})',
                             'imdb': f'{rec["title"]} ({rec["year"]}, {rec["type"]})', 'page': rel, 'source': src})
        if tt in queued and tt not in expect:
            q = queued[tt]
            if not title_ok(q['title'], rec):
                flagged.add(tt)
                rows.append({'issue': 'mismatch', 'tt': tt, 'detail': f'queued as: {q["title"]}',
                             'imdb': f'{rec["title"]} ({rec["year"]}, {rec["type"]})',
                             'page': q['review_url'], 'source': 'queued'})
    for rel, name, year in unlinked:
        dir_year = int(rel[:4])
        note = ''
        # A film can't be newer than its review; a page year after publication is bad metadata.
        if year and int(year) > dir_year + 1:
            note = f' — page year {year} is after publication; metadata suspect'
            year = ''
        cands = candidates.get(norm_title(name), [])
        lo, hi = (int(year) - 1, int(year) + 1) if year else (dir_year - 4, dir_year + 1)
        good = [c for c in cands if c[2].isdigit() and lo <= int(c[2]) <= hi]
        good.sort(key=lambda c: (c[3] != 'movie', abs(int(c[2]) - (int(year) if year else dir_year))))
        sugg = '; '.join(f'{c[0]} {c[1]} ({c[2]}, {c[3]})' for c in good[:3]) or 'no match — search by hand'
        rows.append({'issue': 'unlinked', 'tt': good[0][0] if good else '', 'detail': f'{html_unescape(name)} ({year or "?"}){note}',
                     'imdb': sugg, 'page': rel, 'source': 'site'})

    with open(OUT / 'imdb-dataset.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['issue', 'tt', 'detail', 'imdb', 'page', 'source'])
        w.writeheader()
        w.writerows(rows)
    FLAGGED.write_text(json.dumps({'generated': now_iso(), 'ids': sorted(flagged)}, indent=1))
    counts = {k: sum(1 for r in rows if r['issue'] == k) for k in ('not-current', 'mismatch', 'unlinked')}
    md = ['# IMDb IDs vs. the IMDb dataset', '',
          f'Generated {now_iso()} · {len(refs)} IDs linked on the site · {len(queued)} queued for submission · '
          f'dataset {datetime.fromtimestamp(DATASET.stat().st_mtime).date()}', '',
          f'- **not-current** ({counts["not-current"]}): ID is not a current IMDb title (404, or merged into '
          'another ID). Run `imdb-browser --only-flagged` to see which, and where it redirects.',
          f'- **mismatch** ({counts["mismatch"]}): IMDb title/year differs from the film named on the page or '
          'in the submission queue. Many are just English vs. original titles (this dataset has no alternate '
          'titles); the rest are likely wrong IDs.',
          f'- **unlinked** ({counts["unlinked"]}): review page has no IMDb link; suggested IDs from title + year.', '']
    for issue in ('not-current', 'mismatch', 'unlinked'):
        sel = [r for r in rows if r['issue'] == issue]
        if not sel:
            continue
        md += [f'## {issue} ({len(sel)})', '', '| ID | Page | Detail | IMDb |', '|---|---|---|---|']
        md += [f'| {r["tt"]} | {r["page"]} | {r["detail"]} | {r["imdb"]} |' for r in sel]
        md.append('')
    (OUT / 'imdb-dataset.md').write_text('\n'.join(md) + '\n')
    print(' · '.join(f'{k}: {v}' for k, v in counts.items()))
    print(f'Wrote .linkcheck/imdb-dataset.md, imdb-dataset.csv; {len(flagged)} flagged IDs -> {FLAGGED.name}')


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
    groups = {'dead': [], 'wrong-film': [], 'moved': [], 'blocked': [], 'error': [], 'ok': []}
    for url, r in results.items():
        cls = classify(url, r)
        if cls == 'ok' and wrong_film(url, r, urls.get(url, [])):
            cls = 'wrong-film'
        groups[cls].append((url, r))

    if wayback:
        print(f'Looking up Wayback snapshots for {len(groups["dead"])} dead URLs (1 request/s)...')
    rows = []
    for cls in ('dead', 'wrong-film', 'moved', 'blocked', 'error'):
        for url, r in sorted(groups[cls]):
            refs = urls.get(url, [])
            years = sorted({m.group(1) for ref in refs if (m := YEAR_DIR.match(ref['file']))})
            suggestion = ''
            if cls == 'moved':
                suggestion = r['final']
            elif cls == 'dead' and wayback:
                suggestion = wayback_lookup(url, years[0] if years else '2000', cache) or ''
            detail = r.get('error') or str(r.get('status'))
            if cls == 'wrong-film':
                suggestion = f'IMDb says: {r["imdb_title"]}' 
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
          f'| wrong-film | {len(groups["wrong-film"])} | IMDb page title shares no words with the review linking to it — check the ID |',
          f'| moved | {len(groups["moved"])} | permanent redirect to a different URL — update the link |',
          f'| blocked | {len(groups["blocked"])} | 202 bot challenge or 401/403/429 — the site refused an automated check; verify by hand |',
          f'| error | {len(groups["error"])} | timeout, TLS or 5xx — often temporary; re-check later |',
          f'| ok | {len(groups["ok"])} | fine |', '']
    titles = {'dead': 'Dead', 'wrong-film': 'Wrong film? (check the IMDb ID)', 'moved': 'Moved',
              'blocked': 'Blocked (check by hand)', 'error': 'Errors (re-check)'}
    for cls in ('dead', 'wrong-film', 'moved', 'blocked', 'error'):
        if not groups[cls]:
            continue
        md += [f'## {titles[cls]} ({len(groups[cls])})', '']
        for url, r in sorted(groups[cls]):
            refs = urls.get(url, [])
            md.append(f'- `{url}` — {r.get("error") or r.get("status")}')
            sugg = r['final'] if cls == 'moved' else (cache.get(f'{url}|{next((m.group(1) for ref in refs if (m := YEAR_DIR.match(ref["file"]))), "2000")}') if cls == 'dead' else None)
            if cls == 'wrong-film':
                sugg = None
                titles_in = '; '.join(sorted({page_title(x['file']) for x in refs if re.match(r'^\d{4}/r', x['file'])}))
                md.append(f'  - IMDb says: {r["imdb_title"]} — page: {titles_in}')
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
    c.add_argument('--include-imdb', action='store_true', help='also check www.imdb.com over HTTP (expect 202s)')
    d = sub.add_parser('imdb-dataset', help='check IMDb IDs offline against the official dataset')
    d.add_argument('--refresh', action='store_true', help='re-download the dataset even if fresh')
    b = sub.add_parser('imdb-browser', help='check www.imdb.com links in a real Chrome via Playwright')
    b.add_argument('--only-flagged', action='store_true', help='only IDs flagged by imdb-dataset')
    b.add_argument('--limit', type=int, default=0, help='load at most N pages this run')
    b.add_argument('--delay', type=float, default=BROWSER_DELAY, help='seconds between page loads (default 4)')
    b.add_argument('--max-age', type=int, default=30, help='skip pages checked within N days (0 = recheck all)')
    b.add_argument('--headless', action='store_true', help='no visible window (more likely to be challenged)')
    r = sub.add_parser('report', help='write .linkcheck/report.md and report.csv')
    r.add_argument('--wayback', action='store_true', help='suggest Wayback Machine snapshots for dead links')
    a = ap.parse_args()
    if a.cmd == 'collect':
        collect()
    elif a.cmd == 'check':
        check(a.limit, a.host, a.max_age, a.include_imdb)
    elif a.cmd == 'imdb-dataset':
        imdb_dataset(a.refresh)
    elif a.cmd == 'imdb-browser':
        imdb_browser(a.limit, a.delay, a.max_age, a.headless, a.only_flagged)
    else:
        report(a.wayback)


if __name__ == '__main__':
    main()
