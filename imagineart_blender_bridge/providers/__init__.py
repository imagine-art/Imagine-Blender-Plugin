# SPDX-License-Identifier: GPL-3.0-or-later
"""Providers: the only code that talks to generation services.

Everything goes through ImagineArt (owner, 2026-12-17: fal removed): providers/imagineart.py asks the local bridge,
which holds the sign-in. This file keeps the shared HTTP helpers (download of results, data URIs).

Everything here is plain standard-library Python (no wheels), and runs off the main thread: no bpy.
"""
import base64
import json
import mimetypes
import os
import ssl
import urllib.error
import urllib.request

for _ext, _mime in ((".glb", "model/gltf-binary"), (".gltf", "model/gltf+json"), (".fbx", "application/octet-stream"),
                   (".obj", "model/obj"), (".webp", "image/webp")):
    mimetypes.add_type(_mime, _ext)

try:
    import certifi
    _CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:  # Blender ships certifi; fall back to the system store
    _CTX = ssl.create_default_context()

USER_AGENT = "imagineart-blender/0.3.0"


class ProviderError(RuntimeError):
    pass


def request(method, url, body=None, headers=None, timeout=60, raw=False):
    data = None
    h = {"User-Agent": USER_AGENT, **(headers or {})}
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    ctx = _CTX if url.startswith("https:") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            payload = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:2000].decode(errors="replace")
        raise ProviderError(f"{method} {url.split('?')[0]} -> HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise ProviderError(f"{method} {url.split('?')[0]} failed: {e.reason}") from None
    if raw:
        return payload
    return json.loads(payload) if payload else {}


def download(url, path, max_bytes=512 * 1024 * 1024, timeout=600):
    """Stream a result file to a new path (never overwrites). Returns the path."""
    if os.path.exists(path):
        raise FileExistsError(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    ctx = _CTX if url.startswith("https:") else None
    n = 0
    tmp = path + ".part"
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            n += len(chunk)
            if n > max_bytes:
                f.close()
                os.remove(tmp)
                raise ProviderError(f"download over {max_bytes} bytes: {url}")
            f.write(chunk)
        size = r.headers.get("Content-Length")
    if size and n < int(size):  # read(amt) ends quietly when the connection drops
        os.remove(tmp)
        raise ProviderError(f"download cut off at {n} of {size} bytes: {url.split('?')[0]}")
    os.replace(tmp, path)
    return path


def data_uri(path, max_bytes=20 * 1024 * 1024):
    """A local file as a data: URI (input validation; ImagineArt inputs are uploaded through the bridge)."""
    size = os.path.getsize(path)
    if size > max_bytes:
        raise ProviderError(f"{os.path.basename(path)} is {size // 1024 // 1024} MB; inline upload limit is "
                            f"{max_bytes // 1024 // 1024} MB")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        return f"data:{mime};base64,{base64.b64encode(f.read()).decode()}"
