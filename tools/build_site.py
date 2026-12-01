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
import shutil
import subprocess
import sys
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
    try:
        out = subprocess.run(['git', 'ls-files', '-z'], cwd=root, capture_output=True, check=True).stdout
        return [p for p in out.decode('utf-8').split('\0') if p]
    except (OSError, subprocess.CalledProcessError):
        sys.exit('build_site: needs a git checkout (uses git ls-files so untracked files like .envrc '
                 'are never deployed)')


def site_files(root=ROOT):
    """Tracked files that belong in the deployed site."""
    files = []
    for rel in tracked_files(root):
        top, _, rest = rel.partition('/')
        if classify_top(top, bool(rest)) != 'site' or is_junk(rel):
            continue
        files.append(rel)
    return files


def build(root=ROOT, quiet=False):
    dist = root / DIST_NAME
    if dist.exists():
        shutil.rmtree(dist)
    files = site_files(root)
    for rel in files:
        dst = dist / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dst)
    if not quiet:
        size = sum((dist / r).stat().st_size for r in files)
        print(f'Built {DIST_NAME}/: {len(files)} files, {size / 1e6:.1f} MB')
    return files


if __name__ == '__main__':
    build()
