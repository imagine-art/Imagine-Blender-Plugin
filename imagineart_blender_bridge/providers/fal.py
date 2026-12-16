# SPDX-License-Identifier: GPL-3.0-or-later
"""fal.ai queue client: submit -> status -> result (-> cancel). Off the main thread only.

Queue protocol (docs.fal.ai, model endpoints / queue): POST <base>/<endpoint> with the input JSON and
"Authorization: Key <key>" returns {request_id, status_url, response_url, cancel_url}. Poll status_url until
COMPLETED, then GET response_url for the output JSON. We always follow the URLs fal returns.
Base URL is configurable so the same client later talks to the ImagineArt gateway.
"""
import time

import mimetypes
import os

from . import ProviderError, data_uri, request

DEFAULT_BASE = "https://queue.fal.run"
REST = "https://rest.fal.ai"
CDN = "https://v3.fal.media"


class FalClient:
    def __init__(self, key, base=DEFAULT_BASE, auth_scheme="Key"):
        if not key:
            raise ProviderError("no fal key: add it in ImagineArt > Settings (or set FAL_KEY)")
        self.base = base.rstrip("/")
        self.headers = {"Authorization": f"{auth_scheme} {key}"}

    def upload(self, path):
        """A local file as a URL fal can read. On fal itself: its CDN (two steps, per the fal-client source), with a
        bounded timeout and one retry (a stalled upload once hung for 60 s). Elsewhere (ImagineArt gateway, test
        servers) or if both tries fail: an inline data: URI."""
        if self.base == DEFAULT_BASE:
            for attempt in (1, 2):
                url = self._cdn_upload(path)
                if url:
                    return url
        return data_uri(path)

    def _cdn_upload(self, path):
        if True:
            try:
                tok = request("POST", f"{REST}/storage/auth/token?storage_type=fal-cdn-v3", {}, self.headers, timeout=30)
                with open(path, "rb") as f:
                    body = f.read()
                import json as _json
                import urllib.request as _u
                from . import _CTX, USER_AGENT
                req = _u.Request(f"{tok.get('base_url') or CDN}/files/upload", data=body, method="POST", headers={
                    "Authorization": f"{tok.get('token_type', 'Bearer')} {tok['token']}",
                    "Content-Type": mimetypes.guess_type(path)[0] or "application/octet-stream",
                    "X-Fal-File-Name": os.path.basename(path), "User-Agent": USER_AGENT})
                # about 60 s plus 1 s per 250 KB: a 3 MB image gets 72 s (it normally takes 4)
                with _u.urlopen(req, timeout=60 + len(body) / 250_000, context=_CTX) as r:
                    return _json.loads(r.read()).get("access_url")
            except Exception:
                return None

    def submit(self, endpoint, args):
        r = request("POST", f"{self.base}/{endpoint.strip('/')}", args, self.headers, timeout=120)
        if "request_id" not in r:
            raise ProviderError(f"unexpected submit reply: {str(r)[:300]}")
        return r

    def status(self, sub):
        url = sub.get("status_url") or f"{self.base}/{sub['endpoint']}/requests/{sub['request_id']}/status"
        return request("GET", url, headers=self.headers, timeout=30)

    def result(self, sub):
        url = sub.get("response_url") or f"{self.base}/{sub['endpoint']}/requests/{sub['request_id']}"
        return request("GET", url, headers=self.headers, timeout=120)

    def cancel(self, sub):
        url = sub.get("cancel_url")
        if url:
            try:
                request("PUT", url, headers=self.headers, timeout=30)
            except ProviderError:
                pass

    def run(self, endpoint, args, on_status=None, timeout=900, poll=1.5, should_stop=None, on_submit=None):
        """Blocking: submit, poll until done, return (submission, output). on_submit(sub) runs right after the
        submit so the caller can save the request (a job then survives Blender closing)."""
        sub = self.submit(endpoint, args)
        sub.setdefault("endpoint", endpoint)
        if on_submit:
            on_submit(sub)
        return self.wait(sub, on_status, timeout, poll, should_stop)

    def wait(self, sub, on_status=None, timeout=900, poll=1.5, should_stop=None):
        """Poll a submitted request until done: (submission, output). Also used to resume after a restart."""
        endpoint = sub.get("endpoint", "")
        t0 = time.time()
        while True:
            if should_stop and should_stop():
                self.cancel(sub)
                raise ProviderError("cancelled")
            st = self.status(sub)
            s = st.get("status", "")
            if on_status:
                on_status(s, st)
            if s == "COMPLETED":
                if st.get("error"):
                    raise ProviderError(f"{endpoint} failed: {st['error']}")
                return sub, self.result(sub)
            if s in ("FAILED", "ERROR", "CANCELLED"):
                raise ProviderError(f"{endpoint} {s.lower()}: {st.get('error') or st}")
            if time.time() - t0 > timeout:
                self.cancel(sub)
                raise ProviderError(f"{endpoint} timed out after {timeout} s")
            time.sleep(poll)
