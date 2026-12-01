#!/usr/bin/env python3
"""
tools/build_site.py
Assemble the deployable site in dist/: every git-tracked file EXCEPT repo-only material
(tools, data, docs, CI config, editor settings) and junk (__pycache__, *.pyc, *.tmp).

Cloudflare Pages runs this as the build command (output directory: dist), so nothing
outside the site is ever uploaded — not the tools, not the data, not CLAUDE.md.

Usage:
  python3 tools/build_site.py          # (re)build dist/
  npx wrangler pages dev dist          # preview locally

Every top-level entry in the repo must be classified here: site (deployed) or NOT_SITE
(repo-only). check_site.py's "deploy" check fails CI on anything unclassified, so a new
top-level file or folder can't slip into production unnoticed.
"""

import fnmatch
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_NAME = 'dist'

# Repo-only top-level entries: never deployed.
NOT_SITE = {
    '.claude',      # Claude Code project settings
    '.github',      # CI workflows
    '.gitignore',
    'CLAUDE.md',
    'LICENSE',      # repo license text; the public licence page is license.html
    'README.md',
    'data',         # audit / IMDb working data
    'dist',         # build output
    'tools',        # scripts and their tests
}

# Deployed top-level entries: the year archives plus these.
SITE_DIRS = {'fonts', 'images'} | {str(y) for y in range(1996, 2005)}
SITE_FILES = {'_headers', '_redirects', 'robots.txt', 'sitemap.xml', 'BingSiteAuth.xml'}
SITE_PATTERNS = ('*.html', '*.css', '*.js', '*.svg', '*.xml', '*.ico', '*.txt', '*.webmanifest')

# Never deployed, anywhere in the tree.
JUNK = ('__pycache__', '*.pyc', '*.tmp', '.DS_Store', '*~', '*.swp')


def is_junk(rel):
    return any(fnmatch.fnmatch(part, pat) for part in rel.split('/') for pat in JUNK)


def classify_top(name, is_dir):
    """'site', 'not-site', or None (unclassified: a CI error)."""
    if name in NOT_SITE:
        return 'not-site'
    if is_dir:
        return 'site' if name in SITE_DIRS else None
    if name in SITE_FILES or any(fnmatch.fnmatch(name, p) for p in SITE_PATTERNS):
        return 'site'
    return None


def tracked_files(root=ROOT):
    """git ls-files, so untracked files (.envrc, .linkcheck/) are never deployed.

    Build containers (Cloudflare Pages) may own the checkout as another user, which makes git
    refuse with "dubious ownership"; retry with safe.directory. If git is unusable there, fall
    back to walking the tree: a fresh CI clone contains only tracked files anyway. Locally (a
    developer checkout, where untracked secrets may exist) the fallback is refused.
    """
    for cmd in (['git', 'ls-files', '-z'], ['git', '-c', f'safe.directory={root}', 'ls-files', '-z']):
        try:
            out = subprocess.run(cmd, cwd=root, capture_output=True, check=True).stdout
            return [p for p in out.decode('utf-8').split('\0') if p]
        except (OSError, subprocess.CalledProcessError) as e:
            last = e
    if not os.environ.get('CF_PAGES') and not os.environ.get('CI'):
        sys.exit(f'build_site: git ls-files failed ({last}); refusing to guess which files are tracked')
    print('build_site: git unavailable; walking the checkout (CI clone)', file=sys.stderr)
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        dirnames[:] = [d for d in dirnames if not d.startswith('.') and not (rel_dir == '.' and d == DIST_NAME)]
        for f in filenames:
            if rel_dir == '.' and f.startswith('.'):
                continue
            files.append(f if rel_dir == '.' else f'{rel_dir}/{f}'.replace(os.sep, '/'))
    return sorted(files)


def site_files(root=ROOT):
    """Tracked files that belong in the deployed site."""
    files = []
    for rel in tracked_files(root):
        top, _, rest = rel.partition('/')
        if classify_top(top, bool(rest)) != 'site' or is_junk(rel):
            continue
        files.append(rel)
    return files


def write_version(dist):
    """dist/version.txt: which branch/commit this deployment was built from (Cloudflare Pages sets
    CF_PAGES_BRANCH / CF_PAGES_COMMIT_SHA). Lets anyone check what staging/production are serving."""
    branch = os.environ.get('CF_PAGES_BRANCH', '')
    commit = os.environ.get('CF_PAGES_COMMIT_SHA', '')
    if not commit:
        try:
            commit = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=dist.parent, capture_output=True,
                                    text=True, check=True).stdout.strip()
            branch = branch or subprocess.run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'], cwd=dist.parent,
                                              capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            commit = 'unknown'
    try:
        committed = subprocess.run(['git', '-c', f'safe.directory={dist.parent}', 'log', '-1', '--format=%cI',
                                    commit], cwd=dist.parent, capture_output=True, text=True,
                                   check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        committed = 'unknown'
    built = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    (dist / 'version.txt').write_text(f'branch: {branch or "unknown"}\ncommit: {commit}\n'
                                      f'committed: {committed}\nbuilt: {built}\n')


def build(root=ROOT, quiet=False):
    dist = root / DIST_NAME
    if dist.exists():
        shutil.rmtree(dist)
    files = site_files(root)
    for rel in files:
        dst = dist / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dst)
    write_version(dist)
    if not quiet:
        size = sum((dist / r).stat().st_size for r in files)
        print(f'Built {DIST_NAME}/: {len(files)} files, {size / 1e6:.1f} MB (python {sys.version.split()[0]})')
    return files


if __name__ == '__main__':
    build()
