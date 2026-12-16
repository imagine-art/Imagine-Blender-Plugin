# imagineart-blender-plugin

**Status 2026-12-16:** v0.1.0. The extension builds and validates on Blender 5.2.2. Its commands are tested from the
MCP repo, with a background Blender answering through the bridge. The UI (N panel, viewport screenshot, auto connect)
has not been tried in a real session yet.

The Blender side of `imagineart-blender-mcp` (sibling repo). It's a Blender
extension that connects **out** to the local bridge (127.0.0.1) and runs the MCP's commands on Blender's main thread.
Blender itself opens no port.

## Install
1. Build the zip: `./package.sh`. It writes `dist/imagineart_blender_bridge-<version>.zip` and needs Blender on
   `BLENDER_PATH` or at `/opt/homebrew/bin/blender`.
2. In Blender, go to Edit > Preferences > Get Extensions > (menu) Install from Disk and pick the zip.
3. Go to Preferences > System > Network and turn on **Allow Online Access**. Blender blocks every add-on socket without
   it, even this one, which is local only.
4. Start the bridge from Claude (`blender_status` or `blender_bridge_start`). Then in the 3D viewport, open the
   sidebar (N) > ImagineArt > Connect.

Preferences: bridge port (default 9346, or env `IAB_BLENDER_PORT`) and "Connect when Blender starts". The token is read
from `~/Library/Application Support/ImagineArtBlender/token` (macOS), `%APPDATA%\ImagineArtBlender\token` (Windows),
or `~/.local/share/ImagineArtBlender/token` (Linux), or from `IAB_STATE_DIR`.

## Commands (protocol v1, see the MCP repo's docs/ARCHITECTURE.md)
| cmd | does |
|---|---|
| `info` | file, version, scene, frame, selection, active object, counts, units |
| `exec` | runs Python on the main thread (`bpy`, `C`, `D`) and returns the last expression and stdout |
| `screenshot` | renders the 3D viewport (OpenGL) to a new PNG |
| `save_version` | saves as the next free `_v###` beside the file and never overwrites |

## Licence
GPL-3.0-or-later (see LICENSE), as Blender add-ons must be.

## Decisions log
- 2026-12-16: Split from the MCP into its own repo. The protocol is shared, so change both repos together.
- 2026-12-16: Dial out over TCP with JSON lines and a token hello. It honours Blender's Allow Online Access setting.
