"""Local LAN HTTP server so phones on the same Wi-Fi can read the library without modifying original files."""
import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import stat
import threading
from urllib.parse import unquote

from app.paths import get_paths, io_path, prepare_web
from app.scanner import IMAGE_EXTENSIONS, scan_library, write_library
from app.settings import SettingsError, load_settings

DEFAULT_PORT = 8080
LIBRARY_PREFIX = 'window.MANGA_LIBRARY = '

CONTENT_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.ico': 'image/x-icon',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
    '.avif': 'image/avif',
}


def get_lan_ip():
    """Return the IPv4 address used to reach the local router/internet."""
    for target in (('192.168.1.1', 80), ('8.8.8.8', 80), ('1.1.1.1', 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(target)
                ip = sock.getsockname()[0]
                if ip and not ip.startswith('127.'):
                    return ip
        except OSError:
            continue
    try:
        candidates = [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        for ip in candidates:
            if ip.startswith(('192.168.', '10.')):
                return ip
        for ip in candidates:
            if not ip.startswith('127.'):
                return ip
    except OSError:
        pass
    return '127.0.0.1'


def resolve_library_folder(paths):
    """Find configured library folder from current paths or installed AppData settings."""
    candidates = [paths.settings]
    appdata = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'MangaReader/settings.json'
    if appdata not in candidates:
        candidates.append(appdata)
    for settings_path in candidates:
        try:
            folder = load_settings(settings_path)
            if folder and io_path(Path(folder).expanduser().absolute()).is_dir():
                return folder
        except SettingsError:
            continue
    return ''


def _normalize_root(folder):
    value = str(folder)
    if os.name == 'nt' and value.startswith('\\\\?\\UNC\\'):
        value = '\\\\' + value[8:]
    elif os.name == 'nt' and value.startswith('\\\\?\\'):
        value = value[4:]
    return Path(value).expanduser().resolve()


def parse_library_js(text):
    stripped = text.strip()
    if not stripped.startswith(LIBRARY_PREFIX):
        raise ValueError('library.js không đúng định dạng.')
    payload = stripped[len(LIBRARY_PREFIX):]
    if payload.endswith(';'):
        payload = payload[:-1]
    return json.loads(payload)


def rewrite_library_for_http(library):
    """Convert local file:// image URIs into relative /media/... HTTP URLs."""
    source_uri = str(library.get('source', {}).get('uri', '')).rstrip('/')
    prefix = source_uri + '/' if source_uri else ''
    prefix_lower = prefix.lower()

    def convert_uri(uri):
        text = str(uri)
        if prefix and text[:len(prefix)].lower() == prefix_lower:
            return '/media/' + text[len(prefix):]
        return text

    stories = []
    for story in library.get('stories', []):
        chapters = []
        for chapter in story.get('chapters', []):
            chapters.append({
                **chapter,
                'images': [convert_uri(url) for url in chapter.get('images', [])],
            })
        stories.append({
            **story,
            'cover': convert_uri(story.get('cover', '')),
            'chapters': chapters,
        })
    rewritten = {**library, 'stories': stories}
    serialized = json.dumps(rewritten, ensure_ascii=True, allow_nan=False, separators=(',', ':'))
    serialized = serialized.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return ('window.MANGA_LIBRARY = ' + serialized + ';\n').encode('utf-8')


def _safe_subpath(root, url_subpath):
    parts = []
    for raw in url_subpath.split('/'):
        if not raw:
            continue
        segment = unquote(raw)
        if segment in ('.', '..') or '/' in segment or '\\' in segment or ':' in segment or '\x00' in segment:
            return None
        parts.append(segment)
    if not parts:
        return None
    candidate = root.joinpath(*parts)
    try:
        current = root
        for part in parts:
            current = current / part
            info = os.stat(io_path(current), follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
        if not stat.S_ISREG(info.st_mode):
            return None
    except OSError:
        return None
    return candidate, info


class _MangaHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        if getattr(self.server, 'quiet', True):
            return
        super().log_message(format, *args)

    def do_HEAD(self):
        self._serve(send_body=False)

    def do_GET(self):
        self._serve(send_body=True)

    def _serve(self, send_body):
        try:
            raw_path = self.path.split('?', 1)[0].split('#', 1)[0]
            if raw_path in ('', '/'):
                raw_path = '/index.html'
            if raw_path == '/favicon.ico':
                ico = self.server.paths.resources / 'assets/app.ico'
                if ico.is_file():
                    self._send_file(ico, ico.stat(), 'image/x-icon', 'public, max-age=86400', send_body)
                else:
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                return
            if raw_path == '/js/library.js':
                payload = self.server.get_http_library_bytes()
                self._send_bytes(payload, 'application/javascript; charset=utf-8', 'no-cache', send_body)
                return
            if raw_path.startswith('/media/'):
                library_root = self.server.get_library_root()
                if library_root is None:
                    self._send_error_plain(HTTPStatus.NOT_FOUND, 'Not Found')
                    return
                resolved = _safe_subpath(library_root, raw_path[len('/media/'):])
                if resolved is None:
                    self._send_error_plain(HTTPStatus.NOT_FOUND, 'Not Found')
                    return
                file_path, info = resolved
                suffix = file_path.suffix.lower()
                if suffix not in IMAGE_EXTENSIONS:
                    self._send_error_plain(HTTPStatus.FORBIDDEN, 'Forbidden')
                    return
                self._send_file(file_path, info, CONTENT_TYPES.get(suffix, 'application/octet-stream'),
                                'public, max-age=3600', send_body)
                return

            web_root = self.server.web_root
            resolved = _safe_subpath(web_root, raw_path.lstrip('/'))
            if resolved is None:
                self._send_error_plain(HTTPStatus.NOT_FOUND, 'Not Found')
                return
            file_path, info = resolved
            suffix = file_path.suffix.lower()
            content_type = CONTENT_TYPES.get(suffix)
            if not content_type:
                self._send_error_plain(HTTPStatus.FORBIDDEN, 'Forbidden')
                return
            self._send_file(file_path, info, content_type, 'no-cache', send_body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _send_bytes(self, data, content_type, cache_control, send_body):
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache_control)
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _send_file(self, file_path, info, content_type, cache_control, send_body):
        etag = f'"{info.st_mtime_ns:x}-{info.st_size:x}"'
        if self.headers.get('If-None-Match') == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', cache_control)
            self.end_headers()
            return
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(info.st_size))
        self.send_header('Cache-Control', cache_control)
        self.send_header('ETag', etag)
        self.end_headers()
        if not send_body:
            return
        with io_path(file_path).open('rb') as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _send_error_plain(self, status, message):
        body = message.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def find_existing_library_file(paths, folder=''):
    """Return an existing valid library.js matching folder (from current paths or AppData) if available."""
    expected_uri = _normalize_root(folder).as_uri().rstrip('/').lower() if folder else ''
    candidates = [paths.library]
    appdata_lib = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'MangaReader/web/js/library.js'
    if appdata_lib not in candidates:
        candidates.append(appdata_lib)
    for candidate in candidates:
        try:
            raw = io_path(candidate).read_text(encoding='utf-8')
            parsed = parse_library_js(raw)
            uri = str(parsed.get('source', {}).get('uri', '')).rstrip('/').lower()
            if not expected_uri or uri == expected_uri:
                return candidate, parsed
        except (OSError, ValueError):
            continue
    return None, None


class MangaHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, paths, library_folder='', quiet=True):
        self.paths = paths
        prepare_web(paths)
        self.web_root = paths.web.resolve()
        self._lock = threading.Lock()
        self._library_root = _normalize_root(library_folder) if library_folder else None
        self._cached_sig = None
        self._cached_bytes = b'window.MANGA_LIBRARY = {"schema_version":1,"stories":[]};\n'
        self.quiet = quiet
        super().__init__(server_address, _MangaHandler)

    def set_library_folder(self, folder):
        with self._lock:
            self._library_root = _normalize_root(folder) if folder else None
            self._cached_sig = None

    def get_library_root(self):
        with self._lock:
            return self._library_root

    def get_http_library_bytes(self):
        candidates = [self.paths.library]
        appdata_lib = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'MangaReader/web/js/library.js'
        if appdata_lib not in candidates:
            candidates.append(appdata_lib)
        with self._lock:
            for lib_file in candidates:
                try:
                    info = os.stat(io_path(lib_file))
                    sig = (str(lib_file), info.st_mtime_ns, info.st_size, str(self._library_root))
                    if sig == self._cached_sig:
                        return self._cached_bytes
                    raw = io_path(lib_file).read_text(encoding='utf-8')
                    parsed = parse_library_js(raw)
                    uri = str(parsed.get('source', {}).get('uri', ''))
                    if self._library_root is not None:
                        expected = self._library_root.as_uri().rstrip('/').lower()
                        if uri.rstrip('/').lower() != expected:
                            continue
                    elif uri.startswith('file:///'):
                        local_str = unquote(uri[8:] if os.name == 'nt' else uri[7:])
                        candidate = _normalize_root(local_str)
                        if io_path(candidate).is_dir():
                            self._library_root = candidate
                    self._cached_bytes = rewrite_library_for_http(parsed)
                    self._cached_sig = sig
                    return self._cached_bytes
                except (OSError, ValueError):
                    continue
            return self._cached_bytes


class LanServerManager:
    """Lifecycle wrapper for starting/updating the LAN HTTP server in a background thread."""
    def __init__(self, paths, host='0.0.0.0', preferred_port=DEFAULT_PORT):
        self.paths = paths
        self.host = host
        self.preferred_port = preferred_port
        self.server = None
        self.thread = None

    @property
    def running(self):
        return self.server is not None

    @property
    def port(self):
        return self.server.server_port if self.server else None

    def url(self):
        if not self.server:
            return ''
        return f'http://{get_lan_ip()}:{self.server.server_port}/#/library'

    def start(self, library_folder=''):
        if self.server is not None:
            if library_folder:
                self.server.set_library_folder(library_folder)
            return self.url()
        ports = [self.preferred_port] + list(range(self.preferred_port + 1, self.preferred_port + 20)) + [0]
        last_error = None
        for port in ports:
            try:
                self.server = MangaHttpServer((self.host, port), self.paths, library_folder=library_folder, quiet=True)
                break
            except OSError as exc:
                last_error = exc
        if self.server is None:
            raise OSError(f'Không mở được cổng mạng nội bộ: {last_error}')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.url()

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.thread = None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Chạy Manga Reader qua mạng Wi-Fi / LAN nội bộ.')
    parser.add_argument('--host', default='0.0.0.0', help='Địa chỉ lắng nghe (mặc định: 0.0.0.0)')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT, help=f'Cổng HTTP (mặc định: {DEFAULT_PORT})')
    parser.add_argument('--folder', default='', help='Đường dẫn thư mục truyện (tùy chọn)')
    parser.add_argument('--scan', action='store_true', help='Quét lại toàn bộ thư mục truyện trước khi chạy')
    args = parser.parse_args(argv)

    paths = get_paths()
    folder = args.folder or resolve_library_folder(paths)
    if not folder:
        raise SystemExit('Chưa có thư mục truyện. Hãy mở Manga Manager chọn thư mục hoặc truyền --folder "<đường dẫn>".')
    prepare_web(paths)
    existing_file, library = (None, None) if args.scan else find_existing_library_file(paths, folder)
    if library is None:
        print(f'Đang quét thư viện: {folder} ...', flush=True)
        library = scan_library(folder)
        write_library(paths.library, library)
    elif existing_file != paths.library:
        write_library(paths.library, library)
    stats = library['stats']
    server = MangaHttpServer((args.host, args.port), paths, library_folder=folder, quiet=False)
    lan_ip = get_lan_ip()
    actual_port = server.server_port
    print('=' * 62)
    print('  MANGA READER — SERVER WI-FI NỘI BỘ ĐÃ SẴN SÀNG')
    print(f"  Thư viện : {stats['stories']} truyện · {stats['chapters']} tập · {stats['images']} ảnh")
    print(f'  Trên PC  : http://localhost:{actual_port}/#/library')
    print(f'  Điện thoại (cùng Wi-Fi): http://{lan_ip}:{actual_port}/#/library')
    print('=' * 62)
    print('Nhấn Ctrl+C để dừng server.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nĐã dừng server.')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
