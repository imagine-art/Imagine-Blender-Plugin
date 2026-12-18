# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt generation from Blender (protocol 5): every call goes through the local bridge, which holds the user's
ImagineArt sign-in and organization. Blender never sees the token.

Runs on job worker threads (no bpy). A request is one {"type": "ia", "rid", "op", ...} line on the link; the bridge
answers {"type": "ia", "rid", "ok", "result" | "error"} and the link's reader thread hands it to on_answer.
Ops: upload {file} -> {url}; call {tool, arguments} -> raw MCP result; status {id} -> fetch_status (waits up to 45 s).
"""
import itertools
import re
import threading
import time

from . import ProviderError

_rid = itertools.count(1)
_waiting = {}  # rid -> [Event, answer]
_lock = threading.Lock()
PENDING = re.compile(r"queue|pend|process|generat|running|progress|start|submit|wait", re.I)
FAILED = re.compile(r"fail|error|cancel|reject|moderat|refus|nsfw", re.I)


def on_answer(m):
    with _lock:
        w = _waiting.pop(m.get("rid"), None)
    if w:
        w[1] = m
        w[0].set()


def _ask(op, timeout=180, link_wait=60, **kw):
    from .. import link
    t0 = time.time()
    while link.state.get("status") != "connected":  # e.g. resuming a job right after Blender starts
        if time.time() - t0 > link_wait:
            raise ProviderError("ImagineArt needs the bridge: connect (ImagineArt panel) and sign in from your AI app")
        time.sleep(1)
    rid = next(_rid)
    w = [threading.Event(), None]
    with _lock:
        _waiting[rid] = w
    if not link.send({"type": "ia", "rid": rid, "op": op, **kw}):
        with _lock:
            _waiting.pop(rid, None)
        raise ProviderError("the link to the bridge is down")
    if not w[0].wait(timeout):
        with _lock:
            _waiting.pop(rid, None)
        raise ProviderError(f"no answer from the bridge for ImagineArt {op}")
    m = w[1]
    if not m.get("ok"):
        raise ProviderError(f"ImagineArt {op}: {m.get('error') or 'failed'}")
    return m.get("result")


def _text(r):
    return " ".join(c.get("text", "") for c in (r or {}).get("content") or [] if c.get("type") == "text")


def _assets(r):
    """Images and videos come back as assets, music, speech and sound effects as tracks."""
    sc = (r or {}).get("structuredContent") or {}
    a = sc.get("assets") or sc.get("tracks")
    return a if isinstance(a, list) else []


_FATAL = re.compile(r"unauthori|access to the organi|forbidden|\b40[13]\b|sign-in expired", re.I)


def _status_error(r):
    """The text of a status reply that is an error (isError, or "Unable to fetch status ..."), else None."""
    if not isinstance(r, dict):
        return None
    txt = " ".join(c.get("text", "") for c in (r.get("content") or []) if isinstance(c, dict))
    if r.get("isError") or re.match(r"\s*unable to fetch status", txt, re.I):
        return txt or "error"
    return None


class ImagineArtClient:
    def upload(self, path):
        return _ask("upload", timeout=600, file=path)["url"]

    def submit(self, tool, args, status_tool=None):
        """Start a generation: returns the queued asset ids (or the finished assets in 'done')."""
        r = _ask("call", timeout=300, tool=tool, arguments=args)
        if r.get("isError"):
            raise ProviderError(f"{tool}: {_text(r)[:400] or 'failed'}")
        assets = _assets(r)
        if not assets:
            m = re.search(r"\b(?:uuid|id)\b\W{0,4}([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", _text(r), re.I)
            if not m:
                raise ProviderError(f"{tool} returned no job: {_text(r)[:300]}")
            assets = [{"id": m.group(1), "status": "queued"}]
        return {"provider": "imagineart", "tool": tool, "ids": [a["id"] for a in assets],
                "status_tool": status_tool or "fetch_status",
                "done": [a for a in assets if a.get("mediaUrl") and not PENDING.search(str(a.get("status", "")))]}

    def wait(self, sub, on_status=None, timeout=1800, should_stop=None):
        """Follow every asset to the end; returns their media URLs."""
        t0 = time.time()
        urls = []
        tools = [sub.get("status_tool") or "fetch_status"]
        tools += [t for t in ("fetch_status", "fetch_music_status") if t not in tools]
        ready = {a["id"]: a for a in sub.get("done") or []}
        for aid in sub["ids"]:
            a = ready.get(aid) or {"id": aid, "status": "queued"}
            errors = 0
            while True:
                st = str(a.get("status") or "")
                if a.get("errorMessage") or FAILED.search(st):
                    raise ProviderError(f"ImagineArt job {st or 'failed'}: {a.get('errorMessage') or ''}".strip())
                if a.get("mediaUrl") and not PENDING.search(st):
                    break
                if st and not PENDING.search(st):
                    raise ProviderError(f'ImagineArt job ended "{st}" without a file')
                if should_stop and should_stop():
                    raise ProviderError("cancelled (ImagineArt has no cancel: the job may still finish and charge)")
                if time.time() - t0 > timeout:
                    raise ProviderError(f"ImagineArt job still {st or 'queued'} after {timeout} s")
                if on_status:
                    on_status(st or "queued")
                try:
                    r = _ask("status", timeout=120, id=aid, tool=tools[0])
                    err = _status_error(r)
                except ProviderError as e:
                    r, err = None, str(e)
                if err:  # a status check that fails must fail the job, not look "queued" forever (B-49)
                    if _FATAL.search(err):
                        raise ProviderError(f"ImagineArt status check failed: {err[:300]}")
                    errors += 1
                    if errors >= 20:
                        raise ProviderError(f"ImagineArt status check failed {errors} times: {err[:300]}")
                    tools.append(tools.pop(0))  # music and sound answer on the other status tool: try it next
                    time.sleep(3 if errors <= len(tools) else min(30, 3 * errors))
                    continue
                errors = 0
                got = _assets(r)
                nxt = next((x for x in got if x.get("id") == aid), got[0] if len(got) == 1 else None)
                if nxt:
                    a = {**nxt, "id": aid}
                else:  # this status tool does not know the job: try the other one next time
                    tools.append(tools.pop(0))
                    time.sleep(3)
            urls.append(a["mediaUrl"])
        return urls
