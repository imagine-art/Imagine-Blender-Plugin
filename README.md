# imagineart-blender-plugin

**Status 2026-12-16:** v0.2.0 "ImagineArt for Blender" (Phase 1 of the product plan).
- **Protocol 2:** scene summary, object detail, viewport and camera screenshots, model import, run Python, save
  version.
- **Safety:**
  - Agent connections are off until the user allows them.
  - Python needs approval in the sidebar (Run it / Deny); unanswered requests expire.
  - An undo checkpoint is saved before every edit.
  - An activity log shows what the agent did.
- **Tested** live in the Blender 5.2.2 UI (`docs/sidebar_approval_v0.2.0.png`) and in background Blender from the
  MCP repo's tests (11 passing).
- **Not verified by automation:** the popup (Blender's screenshot doesn't capture popups) and Ctrl+Z after an agent
  edit (undo can't be triggered from a script timer). Check both by hand.

The Blender side of `imagineart-blender-mcp` (sibling repo). It connects **out** to the local bridge (127.0.0.1) and
runs the agent's commands on Blender's main thread, with the user in control. Blender itself opens no port.

![Approval in the sidebar](docs/sidebar_approval_v0.2.0.png)

## Install
1. Build the zip: `./package.sh`. It writes `dist/imagineart_blender_bridge-<version>.zip` and needs Blender on
   `BLENDER_PATH` or at `/opt/homebrew/bin/blender`.
2. In Blender, go to Edit > Preferences > Get Extensions > (menu) Install from Disk and pick the zip.
3. Go to Preferences > System > Network and turn on **Allow Online Access**. Blender blocks every add-on socket without
   it, even this one, which is local only.
   For a one-off session you can instead start Blender with `--online-mode`.
4. Start the bridge from your AI tool (`blender_status` or `blender_bridge_start`). Then in the 3D viewport, open
   the sidebar (N) > ImagineArt, tick **Allow agent connections** and press Connect.

Preferences: Allow agent connections, Run Python policy, approval timeout, "Connect when Blender starts", and the bridge port (default 9346). The token is read
from `~/Library/Application Support/ImagineArtBlender/token` (macOS), `%APPDATA%\ImagineArtBlender\token` (Windows),
or `~/.local/share/ImagineArtBlender/token` (Linux), or from `IAB_STATE_DIR`.

## Commands (protocol 2; see the MCP repo's docs/ARCHITECTURE.md)
| cmd | kind | does |
|---|---|---|
| `info` | read | file, version, scene, frame, selection, counts, units |
| `scene_summary` | read | render settings, world, collection tree, objects (type, parent, collection, location, size, visibility) |
| `object_detail` | read | transform, bounds, modifiers, constraints, materials, mesh stats, light/camera data, animation, custom props |
| `screenshot` | file | `view: viewport` (what the user sees) or `camera` (OpenGL render through the scene camera) to a new PNG |
| `save_version` | file | saves as the next free `_v###` and never overwrites |
| `import_asset` | edit | .blend/.glb/.gltf/.fbx/.obj/.stl/.ply/.usd* into its own new collection; undo checkpoint first |
| `exec` | code | Python on the main thread. Follows the Run Python policy (ask / always allow / never); undo checkpoint first |

## Safety model
- **Allow agent connections** is off by default. Turning it off disconnects, and any waiting requests are denied.
- **Run Python** policy:
  - "Ask me each time" (the default) shows the code in the sidebar with Run it / Deny, plus a popup when possible.
  - Unanswered requests fail after the approval timeout (90 s by default).
- **Undo:** an undo checkpoint is saved before every edit and every approved run, so Ctrl+Z takes the agent's change
  back.
- **Activity:** the last 50 commands are listed with their results.
- **No telemetry.** The plugin honours Allow Online Access.

## Code layout
`link.py` (outbound connection, reconnect), `commands.py` (what an agent can do), `safety.py` (dispatch, approvals,
undo, activity), `__init__.py` (preferences, sidebar, operators).

## Licence
GPL-3.0-or-later (see LICENSE), as Blender add-ons must be.

## Decisions log
- 2026-12-16: Split from the MCP into its own repo. The protocol is shared, so change both repos together.
- 2026-12-16: Dial out over TCP with JSON lines and a token hello. It honours Blender's Allow Online Access setting.
- 2026-12-16 (0.2.0): Phase 1. Product name "ImagineArt for Blender", protocol 2, the user stays in control (connections off by default, Python approval, undo, activity log). The design comes from studying Higgsfield's plugin and its weak spots; none of its code is used.
- 2026-12-16 (0.1.1): Connect means "stay connected" and retries every 3 s. The first real pilot found the link stayed
  down after a bridge restart.
