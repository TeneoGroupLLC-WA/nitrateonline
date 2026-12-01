"""Shared fixtures: build a tiny throwaway site (a real git repo) in a temp directory."""

import contextlib
import io
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

PAGE = '''<!doctype html><html><head>
<title>{title} — Nitrate Online</title>
<meta name="robots" content="{robots}">
<link rel="canonical" href="https://nitrateonline.com/{url}">
<link rel="stylesheet" href="/nitrate.css">
</head><body>{body}</body></html>
'''


def page(title='Page', body='', robots='index, follow', url=''):
    return PAGE.format(title=title, body=body, robots=robots, url=url)


class Site:
    """A temp git repo with the given files committed; use as a context manager."""

    def __init__(self, files):
        self.files = files

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        for rel, content in self.files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                p.write_bytes(content)
            else:
                p.write_text(content, encoding='utf-8')
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false']
        subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
        subprocess.run(git + ['add', '-A'], cwd=root, check=True)
        subprocess.run(git + ['commit', '-q', '-m', 'fixture'], cwd=root, check=True)
        self.root = root
        return self

    def __exit__(self, *exc):
        self._tmp.cleanup()


def run_check(module, root, fn_name):
    """Point a check_site-style module at `root`, run one check, return its error messages."""
    module.ROOT = root
    module.errors.clear()
    if hasattr(module, '_listing'):
        module._listing.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        getattr(module, fn_name)()
    return [msg for _, msg in module.errors]
