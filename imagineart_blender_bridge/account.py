# SPDX-License-Identifier: GPL-3.0-or-later
"""The ImagineArt account as Blender's panel shows it: sign-in, organizations (personal, teams), the credit balance
and the model lists for the model picker.

Blender never holds the ImagineArt sign-in: it asks the local bridge over the link (message type "account"; ops
get, set_org (protocol 4), login and models (protocol 7)) and the bridge answers with the MCP's sign-in. Answers
arrive on the link's reader thread; the panel redraws from the main-thread pump.
"""
import itertools
import time

from . import link

_rid = itertools.count(1)
state = {"status": "idle", "error": "", "signed_in": None, "orgs": [], "balance": None, "at": 0.0, "dirty": False,
         "models": {}, "pending": {}, "expired": False, "costs": {}}  # pending: rid -> op
STALE_S = 300.0
WAIT_S = {"login": 660.0}  # the bridge answers a sign-in only when the browser part is done (10 min max)


def request(op="get", org_id=None, kind=None):
    """Ask the bridge (non-blocking). False if the link is down."""
    rid = next(_rid)
    msg = {"type": "account", "op": op, "rid": rid}
    if org_id is not None:
        msg["id"] = org_id
    if kind is not None:
        msg["kind"] = kind
    if not link.send(msg):
        if op != "models":
            state.update(status="offline", error="")
        return False
    state["pending"][rid] = (op, time.time())
    if op != "models":
        state.update(status={"set_org": "switching", "login": "signing_in"}.get(op, "loading"), error="", at=time.time())
    return True


def on_answer(m):
    """Reader thread: store the answer."""
    op, _t = state["pending"].pop(m.get("rid"), (None, 0))
    if op is None:
        return
    if op == "models":
        r = m.get("result") or {}
        if m.get("ok") and r.get("models"):
            state["models"][r.get("kind") or "image"] = r["models"]
        state["dirty"] = True
        return
    if any(o != "models" for o, _ in state["pending"].values()):
        return  # a newer account request is on its way: its answer counts
    if m.get("ok"):
        r = m.get("result") or {}
        state.update(status="ready", error="", signed_in=bool(r.get("signed_in")), orgs=r.get("orgs") or [],
                     balance=r.get("balance"), at=time.time(), expired=bool(r.get("expired")),
                     costs=r.get("costs") or state["costs"])
    else:
        state.update(status="error", error=str(m.get("error") or "unknown error"), at=time.time())
    state["dirty"] = True


def note_error(text):
    """A job or call failed because the sign-in ended: show Sign in again (any thread)."""
    if "sign-in expired" in str(text):
        state.update(signed_in=False, expired=True, orgs=[], balance=None, dirty=True)


def current():
    return next((o for o in state["orgs"] if o.get("current")), None)


def busy():
    return state["status"] in ("loading", "switching", "signing_in")


def maybe_refresh():
    """From the panel: load once after connecting, and again when old."""
    if link.state.get("status") != "connected":
        return
    if busy():
        limit = WAIT_S.get("login" if state["status"] == "signing_in" else "", 60.0)
        if time.time() - state["at"] > limit:  # no answer: let the user try again
            state["pending"].clear()
            state.update(status="error", error="no answer from the bridge")
        return
    if state["status"] in ("idle", "offline") or time.time() - state["at"] > STALE_S:
        request("get")


def models(kind):
    """The model list for a picker (loads it on first use): [{id, default}] or []."""
    got = state["models"].get(kind)
    if got is None and state.get("signed_in") and not any(o == "models" for o, _ in state["pending"].values()):
        state["models"][kind] = []  # asked once; filled by the answer
        request("models", kind=kind)
    return got or []


def cost_of(feature, model=""):
    """Credits the feature cost last time with this model (measured from the balance; ImagineArt publishes no
    prices and they change), or None when it hasn't run yet. Two-step features add their steps."""
    tools = [feature.get("tool")] + [c.get("tool") for c in feature.get("chain") or []]
    model = model or (feature.get("defaults") or {}).get("model") or "default"
    total = 0.0
    for i, t in enumerate(tools):
        c = state["costs"].get(f"{t}:{model if i == 0 else 'default'}")
        if c is None:
            return None
        total += float(c)
    return total


def refresh_soon(delay=8.0):
    """After a run: reload the balance and the measured costs (the bridge measures a few seconds after the result)."""
    import bpy

    def go():
        if link.state.get("status") == "connected":
            request("get")
        return None
    bpy.app.timers.register(go, first_interval=delay)


def balance_text():
    b = state["balance"]
    if not b:
        return ""
    plan = f" · {b['plan']}" if b.get("plan") else ""
    return f"{b.get('display') or b.get('credits')} {b.get('unit') or 'credits'}{plan}"
