"""Tests for tools/check_external_links.py — all offline (fake network, fake clock, tiny dataset)."""

import contextlib
import csv
import gzip
import io
import json
import os
import socket
import ssl
import tempfile
import time
import unittest
import urllib.error
from email.message import Message
from pathlib import Path

from helpers import Site, page

import check_external_links as cel


def headers(**kv):
    m = Message()
    for k, v in kv.items():
        m[k.replace('_', '-')] = v
    return m


class FakeResponse:
    def __init__(self, status, hdrs=None):
        self.status, self.headers = status, hdrs or headers()

    def read(self, n=-1):
        return b''

    def close(self):
        pass


class FakeClock:
    """Stands in for the `time` module inside check_external_links: sleeping advances the clock."""

    def __init__(self):
        self.now, self.slept = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s

    def time(self):
        return time.time()


class FakeNet:
    """Maps (method, url) -> status / (status, Location) / Exception. Records request times."""

    def __init__(self, routes, clock):
        self.routes, self.clock, self.calls, self.errors_raised = routes, clock, [], []

    def open(self, req, timeout=None):
        url, method = req.full_url, req.get_method()
        self.calls.append((self.clock.now, method, url))
        self.clock.now += 0.05  # each request takes a little time
        r = self.routes.get((method, url), self.routes.get(('*', url), 404))
        if isinstance(r, Exception):
            raise r
        status, loc = r if isinstance(r, tuple) else (r, None)
        hdrs = headers(Location=loc) if loc else headers()
        if status >= 300:
            err = urllib.error.HTTPError(url, status, 'x', hdrs, io.BytesIO())
            self.errors_raised.append(err)
            raise err
        return FakeResponse(status, hdrs)


class NetTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self._time, self._opener = cel.time, cel.OPENER
        cel.time = self.clock
        cel._last_request = 0.0

    def tearDown(self):
        cel.time, cel.OPENER = self._time, self._opener

    def net(self, routes):
        cel.OPENER = FakeNet(routes, self.clock)
        return cel.OPENER


class Pacing(NetTestCase):
    def test_at_least_one_second_between_every_request_including_hops(self):
        net = self.net({('HEAD', 'http://a.example/'): (301, 'https://a.example/'),
                        ('HEAD', 'https://a.example/'): 200,
                        ('HEAD', 'http://b.example/'): 405, ('GET', 'http://b.example/'): 200,
                        ('HEAD', 'http://c.example/'): 200})
        for u in ('http://a.example/', 'http://b.example/', 'http://c.example/'):
            cel.check_one(u)
        times = [t for t, _, _ in net.calls]
        self.assertEqual(len(times), 5)  # 2 hops + HEAD/GET fallback + 1
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertTrue(all(g >= cel.DELAY - 1e-9 for g in gaps), gaps)

    def test_retry_after_is_honored_and_capped(self):
        net = self.net({('*', 'http://r.example/'): 429})
        cel.OPENER.open = lambda req, timeout=None: (_ for _ in ()).throw(
            urllib.error.HTTPError(req.full_url, 429, 'x', headers(Retry_After='5000'), io.BytesIO()))
        cel.check_one('http://r.example/')
        self.assertIn(cel.MAX_RETRY_AFTER, self.clock.slept)


class CheckOne(NetTestCase):
    def test_redirect_chain_recorded(self):
        self.net({('HEAD', 'http://x.example/a'): (301, '/b'), ('HEAD', 'http://x.example/b'): 200})
        r = cel.check_one('http://x.example/a')
        self.assertEqual((r['status'], r['final']), (200, 'http://x.example/b'))
        self.assertEqual(r['chain'][0]['status'], 301)

    def test_head_rejected_falls_back_to_get(self):
        net = self.net({('HEAD', 'http://x.example/'): 403, ('GET', 'http://x.example/'): 200})
        self.assertEqual(cel.check_one('http://x.example/')['status'], 200)
        self.assertEqual([m for _, m, _ in net.calls], ['HEAD', 'GET'])

    def test_network_errors_classified(self):
        cases = {'dns': urllib.error.URLError(socket.gaierror(8, 'nodename nor servname')),
                 'timeout': urllib.error.URLError(socket.timeout('timed out')),
                 'refused': urllib.error.URLError(ConnectionRefusedError())}
        for want, exc in cases.items():
            with self.subTest(want=want):
                self.net({('*', 'http://e.example/'): exc})
                self.assertEqual(cel.check_one('http://e.example/')['error'], want)
        self.net({('*', 'http://t.example/'): urllib.error.URLError(ssl.SSLError(1, 'CERTIFICATE_VERIFY_FAILED'))})
        self.assertTrue(cel.check_one('http://t.example/')['error'].startswith('tls'))

    def test_redirect_loop_stops(self):
        self.net({('HEAD', 'http://l.example/a'): (302, '/b'), ('HEAD', 'http://l.example/b'): (302, '/a')})
        self.assertEqual(cel.check_one('http://l.example/a')['error'], 'too many redirects')


class Classify(unittest.TestCase):
    def r(self, status=None, error=None, chain=(), final=None, **kw):
        return {'status': status, 'error': error, 'chain': list(chain), 'final': final, **kw}

    def test_table(self):
        hop = lambda s, a, b: {'status': s, 'url': a, 'to': b}
        cases = [
            ('dead', 'http://x.example/p', self.r(404)),
            ('dead', 'http://x.example/p', self.r(410)),
            ('dead', 'http://x.example/p', self.r(error='dns')),
            ('dead', 'http://x.example/p', self.r(error='tls: CERTIFICATE_VERIFY_FAILED')),
            ('blocked', 'https://www.imdb.com/title/tt1/', self.r(202)),
            ('blocked', 'http://x.example/p', self.r(403)),
            ('blocked', 'http://x.example/p', self.r(429)),
            ('error', 'http://x.example/p', self.r(error='timeout')),
            ('error', 'http://x.example/p', self.r(503)),
            ('ok', 'http://x.example/p', self.r(200, final='http://x.example/p')),
            # geocities-style soft 404: deep link now lands on a home page
            ('dead', 'http://www.geocities.com/a/b.html',
             self.r(200, chain=[hop(301, 'http://www.geocities.com/a/b.html', 'https://www.yahoo.com/')],
                    final='https://www.yahoo.com/')),
            # TMDB adds a slug: same page
            ('ok', 'https://www.themoviedb.org/movie/100',
             self.r(200, chain=[hop(301, 'x', 'y')], final='https://www.themoviedb.org/movie/100-lock-stock')),
            # http->https or www only: not "moved"
            ('ok', 'http://x.example/p',
             self.r(200, chain=[hop(301, 'x', 'y')], final='https://www.x.example/p/')),
            ('moved', 'http://x.example/old',
             self.r(200, chain=[hop(301, 'x', 'y')], final='https://y.example/new')),
            # temporary redirect is not "moved"
            ('ok', 'http://x.example/old',
             self.r(200, chain=[hop(302, 'x', 'y')], final='https://y.example/new')),
        ]
        for want, url, result in cases:
            with self.subTest(url=url, result=result):
                self.assertEqual(cel.classify(url, result), want)


class TitlesAndFilms(unittest.TestCase):
    def test_norm_title(self):
        self.assertEqual(cel.norm_title('The Devil’s Own'), cel.norm_title("Devil's Own"))
        self.assertEqual(cel.norm_title('Your Friends & Neighbors'), 'your friends and neighbors')
        self.assertEqual(cel.norm_title('Ma Vie en Rosé'), 'ma vie en rose')
        self.assertEqual(cel.norm_title('Something&#x27;s Gotta Give'), 'somethings gotta give')

    def test_wrong_film(self):
        refs = [{'file': '2003/rfilm.html', 'line': 1}]
        cel._page_titles.clear()
        cel._page_titles['2003/rfilm.html'] = 'The Matrix — Nitrate Online'
        ok = {'via': 'browser', 'status': 200, 'imdb_title': 'The Matrix (1999)'}
        bad = {'via': 'browser', 'status': 200, 'imdb_title': 'Sir Thaddeus (1999)'}
        self.assertFalse(cel.wrong_film('u', ok, refs))
        self.assertTrue(cel.wrong_film('u', bad, refs))
        # features (f*.html) cover many films: never flagged
        self.assertFalse(cel.wrong_film('u', bad, [{'file': '2003/ffest.html', 'line': 1}]))


@contextlib.contextmanager
def pointed_at(root):
    """Point the module's paths at a fixture site."""
    saved = {k: getattr(cel, k) for k in ('ROOT', 'OUT', 'URLS', 'RESULTS', 'WAYBACK', 'DATASET', 'FLAGGED')}
    cel.ROOT, cel.OUT = root, root / '.linkcheck'
    cel.URLS, cel.RESULTS, cel.WAYBACK = cel.OUT / 'urls.json', cel.OUT / 'results.json', cel.OUT / 'wayback.json'
    cel.DATASET, cel.FLAGGED = cel.OUT / 'title.basics.tsv.gz', cel.OUT / 'imdb-flagged.json'
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            yield
    finally:
        for k, v in saved.items():
            setattr(cel, k, v)


def movie_ld(name, year, tt=None):
    obj = {'@type': 'Movie', 'name': name, 'dateCreated': year}
    if tt:
        obj['sameAs'] = f'https://www.imdb.com/title/{tt}/'
    return f'<script type="application/ld+json">{json.dumps(obj)}</script>'


class Collect(unittest.TestCase):
    def test_dedupes_and_records_locations_skipping_own_host(self):
        files = {
            '2003/ra.html': page('A', '<a href="https://www.imdb.com/title/tt0000001/">x</a>'
                                      '<a href="https://nitrateonline.com/archive">own</a>'),
            '2003/rb.html': page('B', '<a href="https://www.imdb.com/title/tt0000001/">x</a>'
                                      '<img src="http://img.example/p.gif">'),
        }
        with Site(files) as s, pointed_at(s.root):
            cel.collect()
            urls = json.loads(cel.URLS.read_text())['urls']
        self.assertEqual(set(urls), {'https://www.imdb.com/title/tt0000001/', 'http://img.example/p.gif'})
        self.assertEqual(sorted(x['file'] for x in urls['https://www.imdb.com/title/tt0000001/']),
                         ['2003/ra.html', '2003/rb.html'])


class ImdbDataset(unittest.TestCase):
    ROWS = [
        ('tt0133093', 'movie', 'The Matrix', 'The Matrix', '0', '1999'),
        ('tt0170351', 'movie', 'Sir Thaddeus', 'Sir Thaddeus', '0', '1999'),
        ('tt0120623', 'movie', "A Bug's Life", "A Bug's Life", '0', '1998'),
        ('tt9999999', 'tvEpisode', "A Bug's Life", "A Bug's Life", '0', '1998'),
    ]

    def test_flags_missing_mismatched_and_suggests_ids(self):
        files = {
            '1999/rmatrix.html': page('The Matrix', movie_ld('The Matrix', '1999', 'tt0133093')
                                      + '<a href="https://www.imdb.com/title/tt0133093/">IMDb</a>'),
            '1999/rlastdays.html': page('The Last Days', movie_ld('The Last Days', '1999', 'tt0170351')
                                        + '<a href="https://www.imdb.com/title/tt0170351/">IMDb</a>'),
            '1999/rgone.html': page('Gone', movie_ld('Gone', '1999', 'tt0000002')
                                    + '<a href="https://www.imdb.com/title/tt0000002/">IMDb</a>'),
            '1998/rbugslife.html': page("A Bug's Life", movie_ld("A Bug's Life", '1998')),
            '2003/rfuture.html': page('Future', movie_ld('Stone Reader', '2016')),
            '2003/rstub.html': '<meta http-equiv="refresh" content="0; url=rfuture">',
            'data/imdb_missing.csv': 'imdb_id,title,review_url,label\ntt0133093,The Matrix,u,Nitrate Online\n',
        }
        with Site(files) as s, pointed_at(s.root):
            cel.OUT.mkdir()
            with gzip.open(cel.DATASET, 'wt', encoding='utf-8') as f:
                f.write('tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres\n')
                for row in self.ROWS:
                    f.write('\t'.join(row) + '\t\\N\t90\tDrama\n')
            os.utime(cel.DATASET)  # fresh: no download attempted
            cel.ensure_dataset = lambda refresh: None
            try:
                cel.imdb_dataset(refresh=False)
            finally:
                cel.ensure_dataset = type(self).real_ensure
            with open(cel.OUT / 'imdb-dataset.csv', newline='') as f:
                rows = list(csv.DictReader(f))
            flagged = json.loads(cel.FLAGGED.read_text())['ids']
        by = {(r['issue'], r['page']): r for r in rows}
        self.assertIn(('not-current', '1999/rgone.html'), by)
        self.assertIn(('mismatch', '1999/rlastdays.html'), by)
        self.assertNotIn(('mismatch', '1999/rmatrix.html'), by)
        self.assertEqual(by[('unlinked', '1998/rbugslife.html')]['tt'], 'tt0120623')  # movie, not the tvEpisode
        self.assertIn('after publication', by[('unlinked', '2003/rfuture.html')]['detail'])
        self.assertNotIn(('unlinked', '2003/rstub.html'), by)
        self.assertEqual(sorted(flagged), ['tt0000002', 'tt0170351'])


ImdbDataset.real_ensure = staticmethod(cel.ensure_dataset)


if __name__ == '__main__':
    unittest.main()
