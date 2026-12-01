#!/usr/bin/env python3
"""
tools/gen_sitemap.py
Generate sitemap.xml for nitrateonline.com from the pages in the repo.

Usage:
  python3 tools/gen_sitemap.py            # write sitemap.xml
  python3 tools/gen_sitemap.py --stdout   # print instead of writing
  python3 tools/gen_sitemap.py --check    # exit 1 if sitemap.xml's URL list is stale

Which pages are listed is decided by check_site.indexable_pages(), the same rule
CI checks against: every git-tracked .html page except noindex pages, meta-refresh
stubs, robots.txt-disallowed paths and utility pages (check_site.SITEMAP_EXCLUDE).
Each is listed at the URL Cloudflare Pages serves (/page.html -> /page,
/dir/index.html -> /dir/).

<lastmod> is the date of the page's last git commit (today if it has uncommitted
changes). No <priority>/<changefreq>: Google ignores both.
"""

import subprocess
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_site  # noqa: E402  (shared page rules)

ROOT = check_site.ROOT
SITEMAP = ROOT / 'sitemap.xml'


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout


def last_commit_dates():
    """Map path -> YYYY-MM-DD of the newest commit touching it (one git call)."""
    dates, current = {}, None
    for line in git('log', '--format=%x00%cs', '--name-only').splitlines():
        if line.startswith('\0'):
            current = line[1:]
        elif line and line not in dates:
            dates[line] = current
    return dates


def sort_key(rel):
    # Home first, then top-level pages, then year archives — each alphabetical
    return (rel != 'index.html', '/' in rel, rel)


def collect():
    dates = last_commit_dates()
    dirty = {line[3:] for line in git('status', '--porcelain').splitlines()}
    today = date.today().isoformat()
    return [(check_site.page_url(rel), today if rel in dirty else dates.get(rel, today))
            for rel in sorted(check_site.indexable_pages(), key=sort_key)]


def render(entries):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod in entries:
        lines.append(f'  <url><loc>{loc}</loc><lastmod>{lastmod}</lastmod></url>')
    lines.append('</urlset>')
    return '\n'.join(lines) + '\n'


def main():
    if '--check' in sys.argv:
        check_site.check_sitemap()
        sys.exit(1 if check_site.errors else 0)
    xml = render(collect())
    if '--stdout' in sys.argv:
        sys.stdout.write(xml)
    else:
        SITEMAP.write_text(xml)
        print(f'Wrote {SITEMAP.name} ({xml.count("<url>")} URLs)')


if __name__ == '__main__':
    main()
