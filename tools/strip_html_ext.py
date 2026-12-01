#!/usr/bin/env python3
"""
tools/strip_html_ext.py
Rewrite site URLs to the extensionless form Cloudflare Pages actually serves.

Cloudflare Pages always 308-redirects /path/page.html -> /path/page and
/path/index.html -> /path/. Canonicals, og:url, JSON-LD, the sitemap and
internal links must use the final URL, or Google sees conflicting signals
("Alternate page with proper canonical tag").

Rewrites, in every tracked .html file plus sitemap.xml:
  https://nitrateonline.com/2003/rfoo.html   -> https://nitrateonline.com/2003/rfoo
  https://nitrateonline.com/2003/index.html  -> https://nitrateonline.com/2003/
  href="/2003/rfoo.html#x"                   -> href="/2003/rfoo#x"
  href="rfoo.html" / href="../index.html"    -> href="rfoo" / href="../"
  <meta http-equiv="refresh" content="0; url=rfoo.html"> -> url=rfoo

Leaves alone: other domains, imdb-reviews.xml (external review links that
already redirect), and the Google site-verification file.

Idempotent. Usage: python3 tools/strip_html_ext.py [--dry-run]
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEEP = {'google1a87e5c217b58a76.html'}  # verification file must keep its name

ABS = re.compile(r'(https://nitrateonline\.com/(?:[\w.\-]+/)*)([\w.\-]+)\.html\b')
# href / meta-refresh targets with no scheme (root-relative or relative)
LOCAL = re.compile(r'((?:href="|url=))(?![a-z][\w+.\-]*:)([^"#?\s]*?)([\w.\-]+)\.html(?=[#?"\s])')


def _target(prefix, name):
    if name in ('index',):
        return prefix if prefix else './'
    return prefix + name


def rewrite(text):
    def abs_sub(m):
        if m.group(2) + '.html' in KEEP:
            return m.group(0)
        return _target(m.group(1), m.group(2))

    def local_sub(m):
        attr, prefix, name = m.groups()
        if name + '.html' in KEEP:
            return m.group(0)
        return attr + _target(prefix, name)

    return LOCAL.sub(local_sub, ABS.sub(abs_sub, text))


def main():
    dry = '--dry-run' in sys.argv
    files = subprocess.run(['git', 'ls-files', '*.html', 'sitemap.xml'], cwd=ROOT,
                           capture_output=True, text=True, check=True).stdout.split()
    changed = 0
    for rel in files:
        p = ROOT / rel
        old = p.read_text(encoding='utf-8')
        new = rewrite(old)
        if new != old:
            changed += 1
            if not dry:
                p.write_text(new, encoding='utf-8')
    print(f'{"Would change" if dry else "Changed"} {changed} of {len(files)} files')


if __name__ == '__main__':
    main()
