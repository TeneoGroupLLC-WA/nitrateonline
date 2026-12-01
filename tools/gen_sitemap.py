#!/usr/bin/env python3
"""
tools/gen_sitemap.py
Generate sitemap.xml for nitrateonline.com from the pages in the repo.

Usage:
  python3 tools/gen_sitemap.py            # write sitemap.xml
  python3 tools/gen_sitemap.py --stdout   # print instead of writing
  python3 tools/gen_sitemap.py --check    # exit 1 if sitemap.xml's URL list is stale (CI)

Rules:
  * Every git-tracked .html page is listed, at the URL Cloudflare Pages serves
    (/page.html -> /page, /dir/index.html -> /dir/).
  * Skipped: pages with <meta name="robots" content="noindex...">, meta-refresh
    redirect stubs, paths disallowed in robots.txt, and the EXCLUDE set below.
  * <lastmod> is the date of the page's last git commit (today if it has
    uncommitted changes). No <priority>/<changefreq>: Google ignores both.

--check compares only the set of URLs, not dates, so it doesn't fail on the
lastmod shifting by a day between a local run and the merge commit.
"""

import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = 'https://nitrateonline.com'
SITEMAP = ROOT / 'sitemap.xml'

# Utility pages that are never search landing pages
EXCLUDE = {
    '404.html',
    'search.html',
    'google1a87e5c217b58a76.html',  # Search Console verification file
}

NOINDEX = re.compile(r'<meta\s[^>]*name=["\']robots["\'][^>]*content=["\'][^"\']*noindex', re.I)
REFRESH = re.compile(r'<meta\s[^>]*http-equiv=["\']refresh["\']', re.I)


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout


def robots_disallowed():
    robots = ROOT / 'robots.txt'
    if not robots.is_file():
        return []
    return [line.split(':', 1)[1].strip().lstrip('/')
            for line in robots.read_text().splitlines()
            if line.lower().startswith('disallow:') and line.split(':', 1)[1].strip()]


def last_commit_dates():
    """Map path -> YYYY-MM-DD of the newest commit touching it (one git call)."""
    dates, current = {}, None
    for line in git('log', '--format=%x00%cs', '--name-only').splitlines():
        if line.startswith('\0'):
            current = line[1:]
        elif line and line not in dates:
            dates[line] = current
    return dates


def page_url(rel):
    if rel == 'index.html':
        return f'{BASE}/'
    if rel.endswith('/index.html'):
        return f'{BASE}/{rel[:-len("index.html")]}'
    return f'{BASE}/{rel[:-len(".html")]}'


def sort_key(rel):
    # Home first, then top-level pages, then year archives — each alphabetical
    return (rel != 'index.html', '/' in rel, rel)


def collect():
    disallowed = robots_disallowed()
    dates = last_commit_dates()
    dirty = {line[3:] for line in git('status', '--porcelain').splitlines()}
    today = date.today().isoformat()

    entries = []
    for rel in sorted(git('ls-files', '*.html').split(), key=sort_key):
        if rel in EXCLUDE or any(rel.startswith(d) for d in disallowed):
            continue
        html = (ROOT / rel).read_text(encoding='utf-8', errors='replace')
        if NOINDEX.search(html) or REFRESH.search(html):
            continue
        lastmod = today if rel in dirty else dates.get(rel, today)
        entries.append((page_url(rel), lastmod))
    return entries


def render(entries):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod in entries:
        lines.append(f'  <url><loc>{loc}</loc><lastmod>{lastmod}</lastmod></url>')
    lines.append('</urlset>')
    return '\n'.join(lines) + '\n'


def check(entries):
    want = {loc for loc, _ in entries}
    have = set(re.findall(r'<loc>([^<]+)</loc>', SITEMAP.read_text()))
    if want == have:
        print(f'sitemap.xml is up to date ({len(want)} URLs)')
        return 0
    for loc in sorted(want - have):
        print(f'missing from sitemap.xml: {loc}')
    for loc in sorted(have - want):
        print(f'should not be in sitemap.xml: {loc}')
    print('\nRun: python3 tools/gen_sitemap.py  (and commit sitemap.xml)')
    return 1


def main():
    entries = collect()
    if '--check' in sys.argv:
        sys.exit(check(entries))
    xml = render(entries)
    if '--stdout' in sys.argv:
        sys.stdout.write(xml)
    else:
        SITEMAP.write_text(xml)
        print(f'Wrote {SITEMAP.name} ({len(entries)} URLs)')


if __name__ == '__main__':
    main()
