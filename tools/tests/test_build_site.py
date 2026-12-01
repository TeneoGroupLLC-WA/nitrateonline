"""Tests for tools/build_site.py and check_site's deploy + secrets checks."""

import unittest

from helpers import Site, page, run_check

import build_site as bs
import check_site as cs

REPO = {
    'index.html': page('Home'),
    '2003/rfilm.html': page('Film'),
    'images/a.jpg': b'\xff\xd8\xff',
    'fonts/x.woff2': b'wOF2',
    'nitrate.css': 'body{}',
    '_redirects': '/a / 301\n',
    '_headers': '/*\n  X-Test: 1\n',
    'robots.txt': 'User-agent: *\n',
    'sitemap.xml': '<urlset></urlset>',
    'tools/check_site.py': '# tool\n',
    'tools/tests/test_x.py': '# test\n',
    'data/audit.csv': 'a,b\n',
    '.github/workflows/ci.yml': 'name: ci\n',
    '.claude/settings.json': '{}\n',
    'CLAUDE.md': '# notes\n',
    'README.md': '# readme\n',
    'LICENSE': 'license\n',
    '.gitignore': 'dist/\n',
}


class Build(unittest.TestCase):
    def test_dist_has_the_site_and_nothing_else(self):
        with Site(REPO) as s:
            files = set(bs.build(s.root, quiet=True))
            on_disk = {str(p.relative_to(s.root / 'dist')) for p in (s.root / 'dist').rglob('*') if p.is_file()}
            version = (s.root / 'dist' / 'version.txt').read_text()
        self.assertEqual(files | {'version.txt'}, on_disk)
        self.assertRegex(version, r'branch: .+\ncommit: [0-9a-f]{40}\ncommitted: \d{4}-\d\d-\d\dT.+\nbuilt: \d{4}-')
        self.assertEqual(files, {'index.html', '2003/rfilm.html', 'images/a.jpg', 'fonts/x.woff2', 'nitrate.css',
                                 '_redirects', '_headers', 'robots.txt', 'sitemap.xml'})

    def test_junk_and_untracked_files_never_deployed(self):
        repo = dict(REPO, **{'1999/rold.html.tmp': 'x', 'images/__pycache__/x.pyc': b'x'})
        with Site(repo) as s:
            (s.root / '.envrc').write_text('export TMDB_API_KEY=x\n')   # untracked, like the real one
            (s.root / '2003' / 'draft.html').write_text('untracked draft')
            files = set(bs.build(s.root, quiet=True))
        self.assertFalse({'1999/rold.html.tmp', 'images/__pycache__/x.pyc', '.envrc', '2003/draft.html'} & files)

    def test_rebuild_removes_stale_output(self):
        with Site(REPO) as s:
            (s.root / 'dist').mkdir()
            (s.root / 'dist' / 'stale.html').write_text('old')
            bs.build(s.root, quiet=True)
            self.assertFalse((s.root / 'dist' / 'stale.html').exists())


class DeployCheck(unittest.TestCase):
    def test_clean_repo_passes(self):
        with Site(REPO) as s:
            self.assertEqual(run_check(cs, s.root, 'check_deploy'), [])

    def test_unclassified_top_level_entry_fails(self):
        for extra in ({'notes/todo.txt': 'x'}, {'secrets.env': 'x'}, {'Makefile': 'x'}):
            with self.subTest(extra=extra), Site(dict(REPO, **extra)) as s:
                errs = run_check(cs, s.root, 'check_deploy')
                self.assertTrue(errs and 'not classified' in errs[0], errs)

    def test_tracked_junk_fails(self):
        with Site(dict(REPO, **{'tools/__pycache__/a.cpython-314.pyc': b'x', '1999/a.html.tmp': 'x'})) as s:
            errs = run_check(cs, s.root, 'check_deploy')
        self.assertEqual(sum('junk file' in e for e in errs), 2)


def fake(n=32):
    """A secret-shaped value, built at runtime so this file itself never trips the check."""
    return ('c8e5' * 10)[:n]


class SecretsCheck(unittest.TestCase):
    def errors(self, content, name='tools/x.py'):
        with Site(dict(REPO, **{name: content})) as s:
            return run_check(cs, s.root, 'check_secrets')

    def test_hard_coded_keys_caught(self):
        for line in (f"TMDB_API_KEY = '{fake()}'",
                     f'api_key: "{fake()}"',
                     f'"client_secret": "{fake(40)}"',
                     f"password = '{fake(20)}'"):
            with self.subTest(line=line):
                errs = self.errors(line + '\n')
                self.assertTrue(errs and 'hard-coded' in errs[0], errs)

    def test_token_formats_caught(self):
        samples = {'GitHub token': 'gh' + 'p_' + 'A' * 36,
                   'AWS access key': 'AK' + 'IA' + 'Q' * 16,
                   'Anthropic/OpenAI key': 's' + 'k-ant-' + 'b' * 40,
                   'private key': '-----BEGIN ' + 'RSA PRIVATE KEY-----'}
        for label, sample in samples.items():
            with self.subTest(label=label):
                errs = self.errors(f'x = 1\n{sample}\n', name='notes.txt' if False else 'tools/y.txt')
                self.assertTrue(errs and label in errs[0], errs)

    def test_secret_value_is_masked_in_the_message(self):
        errs = self.errors(f"API_KEY = '{fake()}'\n")
        self.assertNotIn(fake(), errs[0])

    def test_reading_from_environment_is_fine(self):
        self.assertEqual(self.errors("TMDB_API_KEY = os.environ.get('TMDB_API_KEY', '')\n"
                                     "key = os.environ['OMDB_API_KEY']\n"
                                     "api_key = 'placeholder'\n"), [])

    def test_allow_marker(self):
        self.assertEqual(self.errors(f"token = '{fake()}'  # check_site: allow-secret (public demo)\n"), [])

    def test_images_and_binaries_skipped(self):
        self.assertEqual(self.errors(b'\x00\x01' + f"api_key='{fake()}'".encode(), name='images/z.jpg'), [])


if __name__ == '__main__':
    unittest.main()
