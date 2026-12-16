# SPDX-License-Identifier: GPL-3.0-or-later
"""The ImagineArt account as Blender's panel shows it: organizations (personal, teams) and the credit balance.

Blender never holds the ImagineArt sign-in: it asks the local bridge over the link (protocol 4, message type
"account") and the bridge answers with the MCP's sign-in. Answers arrive on the link's reader thread; the panel
redraws from the main-thread pump.
"""
import itertools
import time

from . import link

_rid = itertools.count(1)
state = {"status": "idle", "error": "", "signed_in": None, "orgs": [], "balance": None, "at": 0.0, "rid": 0,
         "dirty": False}
STALE_S = 300.0


def request(op="get", org_id=None):
    """Ask the bridge (non-blocking). False if the link is down."""
    rid = next(_rid)
    msg = {"type": "account", "op": op, "rid": rid}
    if org_id is not None:
        msg["id"] = org_id
    if not link.send(msg):
        state.update(status="offline", error="")
        return False
    state.update(status="switching" if op == "set_org" else "loading", error="", rid=rid, at=time.time())
    return True


def on_answer(m):
    """Reader thread: store the answer (only the latest request counts)."""
    if m.get("rid") != state["rid"]:
        return
    if m.get("ok"):
        r = m.get("result") or {}
        state.update(status="ready", error="", signed_in=bool(r.get("signed_in")), orgs=r.get("orgs") or [],
                     balance=r.get("balance"), at=time.time())
    else:
        state.update(status="error", error=str(m.get("error") or "unknown error"), at=time.time())
    state["dirty"] = True


def current():
    return next((o for o in state["orgs"] if o.get("current")), None)


def maybe_refresh():
    """From the panel: load once after connecting, and again when old."""
    if link.state.get("status") != "connected":
        return
    if state["status"] in ("loading", "switching"):
        if time.time() - state["at"] > 60:  # no answer: let the user try again
            state.update(status="error", error="no answer from the bridge")
        return
    if state["status"] in ("idle", "offline") or time.time() - state["at"] > STALE_S:
        request("get")


def balance_text():
    b = state["balance"]
    if not b:
        return ""
    plan = f" · {b['plan']}" if b.get("plan") else ""
    return f"{b.get('display') or b.get('credits')} {b.get('unit') or 'credits'}{plan}"
