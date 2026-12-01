"""Tests for tools/check_site.py — each check against small fixture sites."""

import unittest

from helpers import Site, page, run_check

import check_site as cs

BASE_FILES = {
    'index.html': page('Home', '<a href="/2003/rfilm">Film</a> <a href="/archive">Archive</a>'),
    'archive.html': page('Archive', robots='noindex, follow'),
    '2003/rfilm.html': page('Film', '<img src="/images/a.jpg"> <a href="/">Home</a>'),
    'images/a.jpg': b'\xff\xd8\xff',
    'nitrate.css': 'body { background: url(/images/a.jpg); }',
    'robots.txt': 'User-agent: *\nDisallow: /tools\n',
    '_redirects': '/rfilm.html /2003/rfilm 301\n/*.htm /:splat 301\n',
    'sitemap.xml': ('<urlset><url><loc>https://nitrateonline.com/</loc></url>'
                    '<url><loc>https://nitrateonline.com/2003/rfilm</loc></url></urlset>'),
}


def site(**changes):
    files = dict(BASE_FILES)
    for k, v in changes.items():
        files[k.replace('__', '/').replace('_DOT_', '.')] = v
    return Site({k: v for k, v in files.items() if v is not None})


class GoodSite(unittest.TestCase):
    def test_clean_fixture_passes_every_check(self):
        with site() as s:
            for check in ('check_links', 'check_redirects', 'check_sitemap', 'check_third_party'):
                with self.subTest(check=check):
                    self.assertEqual(run_check(cs, s.root, check), [])


class Links(unittest.TestCase):
    def errors(self, body, **extra):
        with site(**{'2003__rfilm_DOT_html': page('Film', body)}, **extra) as s:
            return run_check(cs, s.root, 'check_links')

    def test_broken_link(self):
        self.assertIn('broken internal link', self.errors('<a href="/2003/nope">x</a>')[0])

    def test_relative_link_resolves_against_page_directory(self):
        self.assertEqual(self.errors('<a href="../archive">x</a> <a href="rfilm">self</a>'), [])
        self.assertTrue(self.errors('<a href="archive">x</a>'))  # -> /2003/archive, missing

    def test_html_extension_is_an_error_even_when_it_resolves(self):
        self.assertIn('uses .html', self.errors('<a href="/archive.html">x</a>')[0])

    def test_fragment_query_mailto_and_external_are_ignored(self):
        self.assertEqual(self.errors('<a href="#top">a</a><a href="/archive?x=1#y">b</a>'
                                     '<a href="mailto:x@y">c</a><a href="https://example.com/z">d</a>'), [])

    def test_meta_refresh_target_checked(self):
        errs = self.errors('<meta http-equiv="refresh" content="0; url=/2003/gone">')
        self.assertIn('broken internal link', errs[0])

    def test_missing_image_and_case_sensitivity(self):
        self.assertIn('missing file', self.errors('<img src="/images/b.jpg">')[0])
        # Exists as images/a.jpg; "Images/" must fail even on a case-insensitive disk (macOS).
        self.assertIn('missing file', self.errors('<img src="/Images/a.jpg">')[0])

    def test_srcset_and_css_url(self):
        self.assertTrue(self.errors('<img srcset="/images/a.jpg 1x, /images/missing.jpg 2x">'))
        with site(nitrate_DOT_css='body { background: url("/images/missing.png"); }') as s:
            self.assertIn('missing file', run_check(cs, s.root, 'check_links')[0])

    def test_css_comments_ignored(self):
        with site(nitrate_DOT_css='/* url(/images/missing.png) */ body{}') as s:
            self.assertEqual(run_check(cs, s.root, 'check_links'), [])


class Redirects(unittest.TestCase):
    def errors(self, rules):
        with site(_redirects=rules) as s:
            return run_check(cs, s.root, 'check_redirects')

    def test_missing_destination(self):
        self.assertIn('does not exist', self.errors('/old /2003/nope 301\n')[0])

    def test_chain(self):
        self.assertIn('chain', self.errors('/a /b 301\n/b /archive 301\n')[0])

    def test_duplicate_source(self):
        self.assertIn('duplicate source', self.errors('/a /archive 301\n/a / 301\n')[0])

    def test_source_is_an_existing_page(self):
        self.assertIn('existing page', self.errors('/2003/rfilm / 301\n')[0])
        self.assertIn('existing page', self.errors('/2003/rfilm.html / 301\n')[0])

    def test_rule_hidden_behind_earlier_wildcard(self):
        self.assertIn('unreachable', self.errors('/*.htm /:splat 301\n/x/y.htm / 301\n')[0])

    def test_html_destination(self):
        self.assertIn('extensionless', self.errors('/a /archive.html 301\n')[0])

    def test_external_and_placeholder_destinations_skipped(self):
        self.assertEqual(self.errors('/ext https://example.com/ 301\n/*.htm /:splat 301\n'), [])

    def test_bad_status_and_malformed_line(self):
        self.assertIn('unsupported status', self.errors('/a / 999\n')[0])
        self.assertIn('malformed', self.errors('/only-one-field\n')[0])

    def test_limits(self):
        many = ''.join(f'/s{i} / 301\n' for i in range(cs.STATIC_LIMIT + 1))
        self.assertTrue(any('exceeds' in e for e in self.errors(many)))


class Sitemap(unittest.TestCase):
    def test_missing_page_reported(self):
        with site(sitemap_DOT_xml='<urlset><url><loc>https://nitrateonline.com/</loc></url></urlset>') as s:
            self.assertIn('missing indexable page https://nitrateonline.com/2003/rfilm',
                          run_check(cs, s.root, 'check_sitemap')[0])

    def test_noindex_page_must_not_be_listed(self):
        xml = BASE_FILES['sitemap.xml'].replace('</urlset>', '<url><loc>https://nitrateonline.com/archive</loc></url></urlset>')
        with site(sitemap_DOT_xml=xml) as s:
            self.assertIn('should not be listed', run_check(cs, s.root, 'check_sitemap')[0])

    def test_refresh_stub_and_robots_disallowed_excluded(self):
        with site(**{'2003__rstub_DOT_html': '<meta http-equiv="refresh" content="0; url=rfilm">',
                     'tools__x_DOT_html': page('x')}) as s:
            cs.ROOT = s.root
            self.assertNotIn('2003/rstub.html', cs.indexable_pages())
            self.assertNotIn('tools/x.html', cs.indexable_pages())

    def test_page_url(self):
        self.assertEqual(cs.page_url('index.html'), 'https://nitrateonline.com/')
        self.assertEqual(cs.page_url('2003/index.html'), 'https://nitrateonline.com/2003/')
        self.assertEqual(cs.page_url('2003/rfilm.html'), 'https://nitrateonline.com/2003/rfilm')


class ThirdParty(unittest.TestCase):
    def errors(self, body='', css=None):
        changes = {'2003__rfilm_DOT_html': page('Film', body)}
        if css is not None:
            changes['nitrate_DOT_css'] = css
        with site(**changes) as s:
            return run_check(cs, s.root, 'check_third_party')

    def test_external_resources_flagged(self):
        for tag in ('<img src="https://evil.example/x.gif">',
                    '<script src="//cdn.example/x.js"></script>',
                    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=X">',
                    '<iframe src="https://video.example/embed"></iframe>'):
            with self.subTest(tag=tag):
                self.assertTrue(self.errors(tag))

    def test_external_links_and_own_host_allowed(self):
        self.assertEqual(self.errors('<a href="https://www.imdb.com/title/tt1/">IMDb</a>'
                                     '<img src="https://nitrateonline.com/images/a.jpg">'), [])

    def test_stylesheet_import_and_url(self):
        self.assertTrue(self.errors(css='@import "https://fonts.example/x.css";'))
        self.assertTrue(self.errors(css='body{background:url(https://img.example/bg.png)}'))
        self.assertEqual(self.errors(css='/* from https://fonts.googleapis.com */ body{}'), [])


if __name__ == '__main__':
    unittest.main()
