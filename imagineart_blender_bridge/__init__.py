# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt for Blender: connects Blender to AI agents (through the imagineart-blender MCP) with the user in control.

Modules: link.py (the outbound connection), commands.py (what an agent can do), safety.py (approvals, undo
checkpoints, activity log), this file (preferences, sidebar, operators).
"""
import bpy

from . import commands, link, safety

link.PACKAGE = __package__


def _start_pump():
    if not bpy.app.timers.is_registered(safety.pump):
        bpy.app.timers.register(safety.pump, first_interval=0.05, persistent=True)


def connect():
    msg = link.connect()
    _start_pump()
    return msg


def _agent_toggled(self, context):
    if not self.agent_enabled:
        link.disconnect()
        for rid in list(safety.pending):
            safety.decide(False, rid)


# ---------------- preferences ----------------
class IAB_Prefs(bpy.types.AddonPreferences):
    bl_idname = __package__
    agent_enabled: bpy.props.BoolProperty(
        name="Allow agent connections", default=False, update=_agent_toggled,
        description="Let AI agents (Claude, Codex... through the imagineart-blender MCP) connect to this Blender")
    exec_policy: bpy.props.EnumProperty(
        name="Run Python", default="ask",
        items=[("ask", "Ask me each time", "Show the code and wait for Run it / Deny"),
               ("allow", "Always allow", "Agents may run any Python without asking"),
               ("deny", "Never", "Agents can read the scene, screenshot and import, but never run Python")])
    approval_timeout: bpy.props.IntProperty(name="Approval timeout (s)", default=90, min=10, max=900)
    port: bpy.props.IntProperty(name="Bridge port", default=9346, min=1024, max=65535)
    auto_connect: bpy.props.BoolProperty(name="Connect when Blender starts", default=False)

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "agent_enabled")
        col.prop(self, "exec_policy")
        col.prop(self, "approval_timeout")
        col.prop(self, "auto_connect")
        col.prop(self, "port")


# ---------------- operators ----------------
class IAB_OT_connect(bpy.types.Operator):
    bl_idname = "iab.connect"
    bl_label = "Connect"
    bl_description = "Connect to the local imagineart-blender bridge and stay connected"

    def execute(self, context):
        msg = connect()
        self.report({'INFO'} if msg in ("connecting", "already connected") else {'WARNING'}, f"ImagineArt: {msg}")
        return {'FINISHED'}


class IAB_OT_disconnect(bpy.types.Operator):
    bl_idname = "iab.disconnect"
    bl_label = "Disconnect"

    def execute(self, context):
        link.disconnect()
        return {'FINISHED'}


class IAB_OT_approve(bpy.types.Operator):
    bl_idname = "iab.approve"
    bl_label = "Run it"
    bl_description = "Run the agent's Python (an undo step is saved first)"

    def execute(self, context):
        safety.decide(True)
        return {'FINISHED'}


class IAB_OT_deny(bpy.types.Operator):
    bl_idname = "iab.deny"
    bl_label = "Deny"

    def execute(self, context):
        safety.decide(False)
        return {'FINISHED'}


# ---------------- sidebar ----------------
class _Base:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "ImagineArt"


class IAB_PT_main(_Base, bpy.types.Panel):
    bl_label = "ImagineArt"

    def draw(self, context):
        p = link.prefs()
        st = link.state
        col = self.layout.column()
        col.prop(p, "agent_enabled")
        icon = {'connected': 'LINKED', 'reconnecting': 'FILE_REFRESH'}.get(st["status"], 'UNLINKED')
        col.label(text=f"Agent link: {st['status']}", icon=icon)
        if st["error"] and st["status"] != "connected":
            col.label(text=st["error"][:90], icon='INFO')
        row = col.row()
        row.enabled = bool(p.agent_enabled)
        row.operator("iab.disconnect" if (st["sock"] or st["want"]) else "iab.connect")


class IAB_PT_approvals(_Base, bpy.types.Panel):
    bl_label = "Waiting for you"
    bl_parent_id = "IAB_PT_main"

    @classmethod
    def poll(cls, context):
        return bool(safety.pending)

    def draw(self, context):
        p = next(iter(safety.pending.values()))
        col = self.layout.column()
        col.label(text=f"Run Python? ({len(safety.pending)} waiting)", icon='QUESTION')
        box = col.box()
        lines = p["code"].strip().splitlines()
        for line in lines[:25]:
            box.label(text=line[:80])
        if len(lines) > 25:
            box.label(text=f"... {len(lines) - 25} more lines")
        row = col.row()
        row.operator("iab.approve", icon='CHECKMARK')
        row.operator("iab.deny", icon='CANCEL')


class IAB_PT_safety(_Base, bpy.types.Panel):
    bl_label = "Safety"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = link.prefs()
        col = self.layout.column()
        col.prop(p, "exec_policy")
        col.prop(p, "approval_timeout")
        col.label(text="Agent edits are undoable (Ctrl+Z).", icon='LOOP_BACK')


class IAB_PT_activity(_Base, bpy.types.Panel):
    bl_label = "Activity"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        col = self.layout.column()
        if not safety.activity:
            col.label(text="No agent activity yet")
        for a in list(safety.activity)[-12:][::-1]:
            col.label(text=f"{a['t']}  {a['cmd']}  {a['note']}"[:80], icon='CHECKMARK' if a["ok"] else 'ERROR')


CLASSES = (IAB_Prefs, IAB_OT_connect, IAB_OT_disconnect, IAB_OT_approve, IAB_OT_deny,
           IAB_PT_main, IAB_PT_approvals, IAB_PT_safety, IAB_PT_activity)


def _auto():
    try:
        p = link.prefs()
        if p.auto_connect and p.agent_enabled:
            connect()
    except Exception:
        pass
    return None


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.app.timers.register(_auto, first_interval=1.0)


def unregister():
    link.disconnect()
    for fn in (safety.pump, link._watch):
        if bpy.app.timers.is_registered(fn):
            bpy.app.timers.unregister(fn)
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
