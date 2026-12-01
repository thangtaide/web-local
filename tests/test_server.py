from pathlib import Path
import shutil
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.paths import AppPaths
from app.scanner import scan_library, write_library
from app.server import LanServerManager, parse_library_js
from tests.web_support import create_library

ROOT = Path(__file__).resolve().parent.parent


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        shutil.copytree(ROOT / 'web', self.base / 'web')
        self.library_dir = self.base / 'Truyện Wi-Fi # % &'
        create_library(self.library_dir, 2)
        self.paths = AppPaths(ROOT, self.base / 'data', self.base / 'web')
        library = scan_library(self.library_dir)
        write_library(self.paths.library, library)
        self.lan = LanServerManager(self.paths, host='127.0.0.1', preferred_port=0)
        self.lan.start(self.library_dir)
        self.addCleanup(self.lan.stop)
        self.origin = f'http://127.0.0.1:{self.lan.port}'

    def test_serves_web_rewritten_library_and_media_safely(self):
        with urlopen(self.origin + '/') as resp:
            html = resp.read().decode('utf-8')
            self.assertEqual(resp.status, 200)
            self.assertIn('Manga Reader', html)

        with urlopen(self.origin + '/js/library.js') as resp:
            lib_js = resp.read().decode('utf-8')
            parsed = parse_library_js(lib_js)
            self.assertEqual(len(parsed['stories']), 2)
            cover_url = parsed['stories'][0]['cover']
            first_img = parsed['stories'][0]['chapters'][0]['images'][0]
            self.assertTrue(cover_url.startswith('/media/'))
            self.assertTrue(first_img.startswith('/media/'))

        with urlopen(self.origin + first_img) as resp:
            data = resp.read()
            etag = resp.headers.get('ETag')
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get('Content-Type'), 'image/png')
            self.assertGreater(len(data), 20)

        req = Request(self.origin + first_img, headers={'If-None-Match': etag})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req)
        self.assertEqual(ctx.exception.code, 304)
        ctx.exception.close()

        for bad in ('/media/../web/index.html', '/media/%2e%2e/web/index.html', '/data/settings.json'):
            with self.assertRaises(HTTPError) as ctx:
                urlopen(self.origin + bad)
            self.assertIn(ctx.exception.code, (403, 404))
            ctx.exception.close()
