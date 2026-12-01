"""Tests for tools/gen_sitemap.py — its output must satisfy check_site's sitemap check."""

import re
import unittest

from helpers import Site, page, run_check

import check_site as cs
import gen_sitemap as gs


class GenSitemap(unittest.TestCase):
    def test_generated_sitemap_passes_the_check(self):
        files = {
            'index.html': page('Home'),
            'archive.html': page('Archive', robots='noindex, follow'),
            '404.html': page('Not found'),
            '2003/index.html': page('2003'),
            '2003/rfilm.html': page('Film'),
            '2003/rstub.html': '<meta http-equiv="refresh" content="0; url=rfilm">',
            'sitemap.xml': '<urlset></urlset>',
        }
        with Site(files) as s:
            cs.ROOT = s.root
            gs.ROOT, gs.SITEMAP = s.root, s.root / 'sitemap.xml'
            xml = gs.render(gs.collect())
            (s.root / 'sitemap.xml').write_text(xml)
            self.assertEqual(run_check(cs, s.root, 'check_sitemap'), [])
        locs = re.findall(r'<loc>([^<]+)</loc>', xml)
        self.assertEqual(locs[0], 'https://nitrateonline.com/')  # home first
        self.assertEqual(set(locs), {'https://nitrateonline.com/', 'https://nitrateonline.com/2003/',
                                     'https://nitrateonline.com/2003/rfilm'})
        self.assertTrue(all(re.search(r'<lastmod>\d{4}-\d\d-\d\d</lastmod>', xml) for _ in locs))


if __name__ == '__main__':
    unittest.main()
