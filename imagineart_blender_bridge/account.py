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
         "models": {}, "pending": {}}  # pending: rid -> op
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
                     balance=r.get("balance"), at=time.time())
    else:
        state.update(status="error", error=str(m.get("error") or "unknown error"), at=time.time())
    state["dirty"] = True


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


def balance_text():
    b = state["balance"]
    if not b:
        return ""
    plan = f" · {b['plan']}" if b.get("plan") else ""
    return f"{b.get('display') or b.get('credits')} {b.get('unit') or 'credits'}{plan}"
