#!/usr/bin/env python3
"""
tools/check_site.py
Static checks for the site, run in CI on every PR into main (and locally).

Usage:
  python3 tools/check_site.py                    # run every check
  python3 tools/check_site.py --only redirects   # links | redirects | sitemap | third-party | deploy | secrets

Checks:
  links        Every internal href / meta-refresh target resolves to a page or file and
               uses the extensionless form (no "page.html"; Cloudflare 308s those), and
               every file a page or stylesheet loads (img/script/source/link/srcset/
               CSS url()) exists. Names must match case exactly, as on Cloudflare.
  redirects    _redirects: each internal destination exists; no chains (destination is
               another rule's source); no rule whose source is a real page; no duplicate
               sources; no rule hidden behind an earlier wildcard; within Cloudflare's
               2,000 static / 100 dynamic limits.
  sitemap      sitemap.xml lists exactly the indexable pages (see indexable_pages()),
               at their extensionless URLs.
  third-party  No page or stylesheet loads scripts, styles, fonts, images or frames from
               another host (the privacy policy promises this). Cloudflare's analytics
               beacon is injected at the edge, so it never appears in the repo.
  deploy       Every top-level entry is classified in tools/build_site.py as site (deployed
               to dist/) or NOT_SITE (repo-only), and no junk (__pycache__, *.pyc, *.tmp,
               .DS_Store) is tracked. Keeps tools/data/docs off the public site.
  secrets      No hard-coded credentials in tracked files: API keys/tokens assigned in code,
               GitHub/AWS/Anthropic/OpenAI/Slack token formats, private key blocks. Keys
               belong in the environment (.envrc, gitignored), never in the repo.

Reads only the repo: no network, no build. Errors are printed as GitHub Actions
annotations, so they show up inline on the PR.
"""

import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
BASE = 'https://nitrateonline.com'
STATIC_LIMIT, DYNAMIC_LIMIT = 2000, 100

# Pages that exist but are never search landing pages
SITEMAP_EXCLUDE = {
    '404.html',
    'search.html',
    'google1a87e5c217b58a76.html',  # Search Console verification file
}

NOINDEX = re.compile(r'<meta\s[^>]*name=["\']robots["\'][^>]*content=["\'][^"\']*noindex', re.I)
REFRESH = re.compile(r'<meta\s[^>]*http-equiv=["\']refresh["\'][^>]*content=["\'][^"\']*url=([^"\'>\s]+)', re.I)
HREF = re.compile(r'<a\s[^>]*?href="([^"]*)"', re.I)
SCHEME = re.compile(r'^[a-z][\w+.\-]*:', re.I)

errors = []


MAX_PRINTED = 40  # per check; the summary line still counts every error


def error(check, msg, file=None, line=None):
    errors.append((check, msg))
    if sum(1 for c, _ in errors if c == check) > MAX_PRINTED:
        return
    loc = ''
    if file:
        loc = f' file={file}' + (f',line={line}' if line else '')
    print(f'::error{loc}::[{check}] {msg}')


def git_ls(*patterns):
    out = subprocess.run(['git', 'ls-files', *patterns], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    return out.split()


def read(rel):
    return (ROOT / rel).read_text(encoding='utf-8', errors='replace')


def line_of(text, pos):
    return text.count('\n', 0, pos) + 1


_listing = {}


def _exact(rel):
    """Is repo-relative path `rel` a file, matching case exactly? Cloudflare's file
    lookup is case-sensitive even when the local filesystem (macOS) is not."""
    d = ROOT
    parts = rel.split('/')
    for i, part in enumerate(parts):
        if d not in _listing:
            try:
                _listing[d] = set(p.name for p in d.iterdir())
            except (FileNotFoundError, NotADirectoryError):
                _listing[d] = set()
        if part not in _listing[d]:
            return False
        d = d / part
    return d.is_file()


def resolves(path):
    """Does a site path (no leading slash) map to something Cloudflare serves?"""
    p = path.strip('/')
    if p == '':
        return True
    return _exact(p) or _exact(f'{p}/index.html') or _exact(f'{p}.html')


def page_url(rel):
    """URL Cloudflare Pages serves for a tracked .html file."""
    if rel == 'index.html':
        return f'{BASE}/'
    if rel.endswith('/index.html'):
        return f'{BASE}/{rel[:-len("index.html")]}'
    return f'{BASE}/{rel[:-len(".html")]}'


def robots_disallowed():
    robots = ROOT / 'robots.txt'
    if not robots.is_file():
        return []
    return [line.split(':', 1)[1].strip().lstrip('/')
            for line in robots.read_text().splitlines()
            if line.lower().startswith('disallow:') and line.split(':', 1)[1].strip()]


def indexable_pages():
    """Tracked .html pages that belong in the sitemap, as repo-relative paths."""
    disallowed = robots_disallowed()
    pages = []
    for rel in git_ls('*.html'):
        if rel in SITEMAP_EXCLUDE or any(rel.startswith(d) for d in disallowed):
            continue
        html = read(rel)
        if NOINDEX.search(html) or REFRESH.search(html):
            continue
        pages.append(rel)
    return pages


def normalize(target, page_rel):
    """Resolve an internal link target against the page it appears on -> site path."""
    target = target.split('#', 1)[0].split('?', 1)[0]
    if target.startswith('/'):
        p = PurePosixPath(target.lstrip('/'))
    else:
        p = PurePosixPath(page_rel).parent / target
    parts = []
    for x in p.parts:
        if x == '..':
            if parts:
                parts.pop()
        elif x != '.':
            parts.append(x)
    return '/'.join(parts)


# ── links ──────────────────────────────────────────────────────────────────────

ASSET_SRC = re.compile(r'<(?:img|script|source|iframe|video|audio|embed|input)\s[^>]*?\bsrc="([^"]+)"', re.I)
ASSET_SRCSET = re.compile(r'\bsrcset="([^"]+)"', re.I)
ASSET_LINK = re.compile(r'<link\s(?![^>]*\brel="(?:canonical|alternate|preconnect|dns-prefetch)")[^>]*?\bhref="([^"]+)"', re.I)
CSS_LOCAL_URL = re.compile(r'url\(\s*["\']?([^"\')]+)', re.I)


def _internal(target):
    return target and not target.startswith(('#', '//', 'data:')) and not SCHEME.match(target)


def check_links():
    for rel in git_ls('*.html'):
        html = read(rel)
        # page links: must resolve and be extensionless
        targets = [(m.group(1), m.start(1)) for m in HREF.finditer(html)]
        targets += [(m.group(1), m.start(1)) for m in REFRESH.finditer(html)]
        for target, pos in targets:
            if not _internal(target):
                continue
            path = normalize(target, rel)
            if not resolves(path):
                error('links', f'broken internal link "{target}" (/{path})', rel, line_of(html, pos))
            elif target.split('#', 1)[0].split('?', 1)[0].endswith('.html'):
                error('links', f'link "{target}" uses .html; use the extensionless URL', rel, line_of(html, pos))
        # files the page loads: images, scripts, stylesheets, icons, fonts
        assets = [(m.group(1), m.start(1)) for m in ASSET_SRC.finditer(html)]
        assets += [(m.group(1), m.start(1)) for m in ASSET_LINK.finditer(html)]
        for m in ASSET_SRCSET.finditer(html):
            assets += [(part.strip().split(' ')[0], m.start(1)) for part in m.group(1).split(',')]
        for target, pos in assets:
            if _internal(target) and not resolves(normalize(target, rel)):
                error('links', f'missing file "{target}" (/{normalize(target, rel)})', rel, line_of(html, pos))
    for rel in git_ls('*.css'):
        css = read(rel)
        blanked = re.sub(r'/\*.*?\*/', lambda c: ' ' * len(c.group(0)), css, flags=re.S)
        for m in CSS_LOCAL_URL.finditer(blanked):
            target = m.group(1).strip()
            if _internal(target) and not resolves(normalize(target, rel)):
                error('links', f'missing file "{target}"', rel, line_of(css, m.start(1)))


# ── redirects ──────────────────────────────────────────────────────────────────

def parse_redirects():
    rules = []
    path = ROOT / '_redirects'
    if not path.is_file():
        return rules
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split()
        if len(parts) not in (2, 3):
            error('redirects', f'malformed rule: {line}', '_redirects', n)
            continue
        src, dst = parts[0], parts[1]
        code = parts[2] if len(parts) == 3 else '302'
        dynamic = '*' in src or ':' in src
        rules.append({'n': n, 'src': src, 'dst': dst, 'code': code, 'dynamic': dynamic})
    return rules


def pattern(src):
    rx = re.escape(src).replace(r'\*', '.*')
    rx = re.sub(r':\w+', '[^/]+', rx)
    return re.compile(f'^{rx}$')


def check_redirects():
    rules = parse_redirects()
    static = [r for r in rules if not r['dynamic']]
    dynamic = [r for r in rules if r['dynamic']]
    if len(static) > STATIC_LIMIT:
        error('redirects', f'{len(static)} static rules exceeds Cloudflare limit of {STATIC_LIMIT}', '_redirects')
    if len(dynamic) > DYNAMIC_LIMIT:
        error('redirects', f'{len(dynamic)} dynamic rules exceeds Cloudflare limit of {DYNAMIC_LIMIT}', '_redirects')

    sources = {}
    for r in static:
        if r['src'] in sources:
            error('redirects', f'duplicate source {r["src"]} (first on line {sources[r["src"]]})', '_redirects', r['n'])
        else:
            sources[r['src']] = r['n']

    earlier_dynamic = []
    for r in rules:
        src, dst, n = r['src'], r['dst'], r['n']
        if r['code'] not in {'200', '301', '302', '303', '307', '308', '404'}:
            error('redirects', f'unsupported status {r["code"]} for {src}', '_redirects', n)
        if not r['dynamic']:
            # first match wins: a static rule after a matching wildcard never fires
            for d in earlier_dynamic:
                if pattern(d['src']).match(src):
                    error('redirects', f'{src} is unreachable: wildcard on line {d["n"]} ({d["src"]}) matches first',
                          '_redirects', n)
                    break
            src_path = src.strip('/')
            page = src_path[:-5] if src_path.endswith('.html') else src_path
            if src_path and ((ROOT / src_path).is_file() or Path(str(ROOT / page) + '.html').is_file()
                             or (ROOT / page / 'index.html').is_file()):
                error('redirects', f'source {src} is an existing page; the rule shadows it or never fires',
                      '_redirects', n)
        else:
            earlier_dynamic.append(r)

        if SCHEME.match(dst) or ':' in dst or '*' in dst:
            continue  # external or placeholder destination
        dst_path = dst.split('#', 1)[0].split('?', 1)[0]
        if dst_path in sources:
            error('redirects', f'{src} -> {dst}: chain, {dst} is itself redirected (line {sources[dst_path]})',
                  '_redirects', n)
        elif not resolves(dst_path.lstrip('/')):
            error('redirects', f'{src} -> {dst}: destination does not exist', '_redirects', n)
        elif dst_path.endswith('.html'):
            error('redirects', f'{src} -> {dst}: use the extensionless destination (saves a 308 hop)',
                  '_redirects', n)


# ── sitemap ────────────────────────────────────────────────────────────────────

def check_sitemap():
    path = ROOT / 'sitemap.xml'
    if not path.is_file():
        error('sitemap', 'sitemap.xml is missing')
        return
    text = path.read_text()
    locs = re.findall(r'<loc>([^<]+)</loc>', text)
    have = set(locs)
    want = {page_url(rel) for rel in indexable_pages()}
    for loc in sorted(want - have):
        error('sitemap', f'missing indexable page {loc}', 'sitemap.xml')
    for loc in sorted(have - want):
        error('sitemap', f'{loc} should not be listed (not an indexable page)', 'sitemap.xml')
    if len(locs) != len(have):
        error('sitemap', f'{len(locs) - len(have)} duplicate <loc> entries', 'sitemap.xml')
    if any(c == 'sitemap' for c, _ in errors):
        print('Fix: python3 tools/gen_sitemap.py, then commit sitemap.xml')


# ── third-party ────────────────────────────────────────────────────────────────

RESOURCE = re.compile(
    r'<(?:script|img|iframe|source|video|audio|embed|object)\s[^>]*?\b(?:src|srcset|data)="([^"]+)"'
    r'|<link\s(?=[^>]*\brel="(?:stylesheet|preload|modulepreload|icon|shortcut icon|apple-touch-icon|manifest)")'
    r'[^>]*?\bhref="([^"]+)"',
    re.I)
CSS_URL = re.compile(r'(?:url\(\s*["\']?|@import\s+["\'])(https?:)?//([^/"\')\s]+)', re.I)
OWN_HOSTS = {'nitrateonline.com'}


def host_of(url):
    m = re.match(r'^(?:https?:)?//([^/:]+)', url.strip(), re.I)
    return m.group(1).lower() if m else None


def check_third_party():
    for rel in git_ls('*.html'):
        html = read(rel)
        for m in RESOURCE.finditer(html):
            url = m.group(1) or m.group(2)
            for candidate in url.split(','):
                host = host_of(candidate)
                if host and host not in OWN_HOSTS:
                    error('third-party', f'loads a resource from {host}: {candidate.strip()[:100]}',
                          rel, line_of(html, m.start()))
    for rel in git_ls('*.css'):
        css = read(rel)
        css_no_comments = re.sub(r'/\*.*?\*/', lambda c: ' ' * len(c.group(0)), css, flags=re.S)
        for m in CSS_URL.finditer(css_no_comments):
            host = m.group(2).lower()
            if host not in OWN_HOSTS:
                error('third-party', f'stylesheet loads from {host}', rel, line_of(css, m.start()))


# ── deploy ─────────────────────────────────────────────────────────────────────

def check_deploy():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_site
    seen = set()
    for rel in git_ls():
        top, _, rest = rel.partition('/')
        if build_site.is_junk(rel):
            error('deploy', f'junk file tracked in git: {rel} (git rm --cached it)', rel)
        if (top, bool(rest)) in seen:
            continue
        seen.add((top, bool(rest)))
        if build_site.classify_top(top, bool(rest)) is None:
            kind = 'folder' if rest else 'file'
            error('deploy', f'top-level {kind} "{top}" is not classified: add it to SITE_* (deployed) or '
                            f'NOT_SITE (repo-only) in tools/build_site.py', rel)


# ── secrets ────────────────────────────────────────────────────────────────────

_Q = '["\\\']'  # a quote character, single or double
SECRET_PATTERNS = [
    ('hard-coded API key/token/secret',
     re.compile(r'(?i)\b[\w-]*(?:api[_-]?key|apikey|secret|token|passw(?:or)?d)[\w-]*' + _Q + r'?\s*[:=]\s*'
                + _Q + r'([A-Za-z0-9_\-./+=]{16,})' + _Q)),
    ('GitHub token', re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}')),
    ('AWS access key', re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('Anthropic/OpenAI key', re.compile(r'\bsk-(?:ant-)?[A-Za-z0-9_\-]{32,}')),
    ('Slack token', re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}')),
    ('private key', re.compile(r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----')),
]
SECRET_ALLOW = 'check_site: allow-secret'   # put on a line to accept a known false positive
SECRET_SKIP_DIRS = ('images/', 'fonts/')


def check_secrets():
    for rel in git_ls():
        if rel.startswith(SECRET_SKIP_DIRS):
            continue
        try:
            text = (ROOT / rel).read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue  # binary
        for label, rx in SECRET_PATTERNS:
            for m in rx.finditer(text):
                line_start = text.rfind('\n', 0, m.start()) + 1
                line_end = text.find('\n', m.end())
                line = text[line_start:line_end if line_end != -1 else None]
                if SECRET_ALLOW in line:
                    continue
                value = m.group(1) if m.groups() and m.group(1) else m.group(0)
                if label.startswith('hard-coded') and (value.isalpha() and value.islower()):
                    continue  # a placeholder word, not a secret
                masked = value[:4] + '…' + value[-2:] if len(value) > 8 else '…'
                error('secrets', f'{label} ({masked}): move it to the environment (.envrc) and rotate it',
                      rel, line_of(text, m.start()))


CHECKS = {
    'links': check_links,
    'redirects': check_redirects,
    'sitemap': check_sitemap,
    'third-party': check_third_party,
    'deploy': check_deploy,
    'secrets': check_secrets,
}


def main():
    only = None
    if '--only' in sys.argv:
        only = sys.argv[sys.argv.index('--only') + 1].split(',')
        unknown = set(only) - set(CHECKS)
        if unknown:
            sys.exit(f'unknown check(s): {", ".join(sorted(unknown))}; choose from {", ".join(CHECKS)}')
    for name, fn in CHECKS.items():
        if only and name not in only:
            continue
        before = len(errors)
        fn()
        found = len(errors) - before
        more = f' (first {MAX_PRINTED} shown)' if found > MAX_PRINTED else ''
        print(f'{"✗" if found else "✓"} {name}: {found} error(s){more}')
    sys.exit(1 if errors else 0)


if __name__ == '__main__':
    main()
