"""Expose the camera-storage worker through the existing portal only."""
import frontend_redirect
import shutil
import re
import urllib.error
import urllib.parse
import urllib.request
import storage_backend


class _FolderRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, newurl):
        return None


def install(handler, web):
    old_get = handler.do_GET
    old_post = handler.do_POST

    def proxy(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        body = None
        headers = {}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                return self.send_bytes(400, "application/json", b'{"error":"Invalid request length"}')
            maximum = 256 * 1024 if parsed.path == '/storage/library/delete' else 128 * 1024 if parsed.path.startswith('/storage/lifecycle/') else 2048
            if not 1 <= length <= maximum:
                return self.send_bytes(413, "application/json", b'{"error":"Recording request is too large"}')
            body = self.rfile.read(length)
            headers["Content-Type"] = self.headers.get("Content-Type", "application/octet-stream")
            if parsed.path.startswith('/storage/lifecycle/') or parsed.path == "/storage/analysis" or parsed.path in ("/storage/library/delete", "/storage/discovery/controls", "/storage/discovery/live-settings", "/storage/coral-queue/settings", "/storage/coral-queue/retention/settings", "/storage/coral-queue/retention/run", "/storage/manual-recording", "/storage/capture"):
                headers["Origin"] = self.headers.get("Origin", "")
                # The backend checks Origin against this trusted proxy value.
                # A browser-provided forwarded host must not choose that value.
                headers["X-Forwarded-Host"] = self.headers.get("Host", "")
        try:
            target = storage_backend.origin() + parsed.path.replace("/storage", "", 1)
        except storage_backend.ConfigurationError:
            return self.send_bytes(503, "application/json", b'{"error":"Storage backend configuration is unavailable. Camera captures continue on local storage."}')
        if parsed.query:
            target += "?" + parsed.query
        request = urllib.request.Request(target, data=body, headers=headers, method=method)
        try:
            media_timeout = 300 if parsed.path == "/storage/play" else 120 if parsed.path in ("/storage/export", "/storage/library/delete") else 20
            open_request = urllib.request.build_opener(_FolderRedirect()).open if parsed.path == '/storage/lifecycle/folder' else urllib.request.urlopen
            with open_request(request, timeout=25 if parsed.path == '/storage/lifecycle/folder' else media_timeout) as response:
                self.connection.settimeout(media_timeout)
                self.send_response(response.status)
                for name in ("Content-Type", "Content-Length", "Content-Disposition", "X-Content-SHA256", "Accept-Ranges", "Content-Range"):
                    if response.headers.get(name):
                        self.send_header(name, response.headers[name])
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(response, self.wfile, 256 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except urllib.error.HTTPError as error:
            if parsed.path == '/storage/lifecycle/folder' and error.code == 302:
                location = error.headers.get('Location', '')
                if not re.fullmatch(r'https://drive\.google\.com/drive/folders/[A-Za-z0-9_-]{1,256}', location):
                    return self.send_bytes(502, 'application/json', b'{"error":"Invalid cloud folder link"}')
                self.send_response(302); self.send_header('Location', location)
                self.send_header('Cache-Control', 'no-store'); self.send_header('Content-Length', '0'); self.end_headers()
                return
            self.send_bytes(error.code, "application/json", error.read(2048))
        except Exception:
            self.send_bytes(503, "application/json", b'{"error":"Archive is reconnecting. Camera captures continue on local storage."}')

    def get(self):
        target = frontend_redirect.destination(self.path)
        if target:
            self.send_response(307)
            self.send_header('Location', target)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == '/ccc_preferences.html':
            return self.send_bytes(200, 'text/html; charset=utf-8', (web / 'ccc_preferences.html').read_bytes())
        if parsed.path.startswith('/storage/lifecycle/'):
            return proxy(self, 'GET')
        if parsed.path in ('/library-workflows', '/library_workflows.css', '/library_workflows.js', '/library_workflow_manager.js', '/library_cloud.js', '/library_locations.js', '/library_lifecycle_badge.js', '/library_storage_overview.js', '/library_storage_overview.css'):
            asset = web / ('library_workflows.html' if parsed.path == '/library-workflows' else parsed.path[1:])
            kind = 'text/html' if asset.suffix == '.html' else 'text/css' if asset.suffix == '.css' else 'text/javascript'
            return self.send_bytes(200, kind + '; charset=utf-8', asset.read_bytes())
        if parsed.path in ('/media_zoom.js', '/media_zoom.css'):
            asset = web / parsed.path.lstrip('/')
            if not asset.is_file():
                return self.send_bytes(404, 'text/plain', b'Zoom controls unavailable')
            content_type = 'text/javascript; charset=utf-8' if asset.suffix == '.js' else 'text/css; charset=utf-8'
            return self.send_bytes(200, content_type, asset.read_bytes())
        if parsed.path.startswith('/storage/cloud/') or parsed.path in ("/storage/analysis", "/storage/library/item", "/storage/workload/status", "/storage/discovery/live-settings"):
            return proxy(self, "GET")
        if parsed.path == "/recordings":
            return self.send_bytes(200, "text/html; charset=utf-8", (web / "storage.html").read_bytes())
        if parsed.path == "/coral-queue":
            return self.send_bytes(200, "text/html; charset=utf-8", (web / "coral_queue.html").read_bytes())
        if parsed.path not in ("/storage/status", "/storage/manifest", "/storage/export", "/storage/list", "/storage/media", "/storage/thumbnail", "/storage/play", "/storage/recording", "/storage/discovery", "/storage/discovery/view-settings", "/storage/discovery/controls", "/storage/library", "/storage/library/purge-status", "/storage/coral-queue/status"):
            return old_get(self)
        return proxy(self, "GET")

    def post(self):
        if urllib.parse.urlsplit(self.path).path.startswith('/storage/lifecycle/'):
            return proxy(self, 'POST')
        if urllib.parse.urlsplit(self.path).path in ("/storage/analysis", "/storage/library/delete", "/storage/discovery/live-settings"):
            return proxy(self, "POST")
        if urllib.parse.urlsplit(self.path).path not in ("/storage/recording", "/storage/manual-recording", "/storage/capture", "/storage/discovery/select", "/storage/discovery/view-settings", "/storage/discovery/controls", "/storage/library/purge", "/storage/coral-queue/settings", "/storage/coral-queue/retention/settings", "/storage/coral-queue/retention/run"):
            return old_post(self)
        return proxy(self, "POST")

    handler.do_GET = get
    handler.do_POST = post
