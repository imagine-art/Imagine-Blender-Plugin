# imagineart-blender-plugin

**Status 2026-12-16:** v0.1.1. Tested live in the Blender 5.2.2 UI on a real show asset: info, exec, viewport
screenshot and save_version all work. The connection now reconnects by itself after a bridge restart (retries every
3 s until you press Disconnect). The background-Blender tests in the MCP repo pass.

The Blender side of `imagineart-blender-mcp` (sibling repo). It's a Blender
extension that connects **out** to the local bridge (127.0.0.1) and runs the MCP's commands on Blender's main thread.
Blender itself opens no port.

## Install
1. Build the zip: `./package.sh`. It writes `dist/imagineart_blender_bridge-<version>.zip` and needs Blender on
   `BLENDER_PATH` or at `/opt/homebrew/bin/blender`.
2. In Blender, go to Edit > Preferences > Get Extensions > (menu) Install from Disk and pick the zip.
3. Go to Preferences > System > Network and turn on **Allow Online Access**. Blender blocks every add-on socket without
   it, even this one, which is local only.
   For a one-off session you can instead start Blender with `--online-mode`.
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
- 2026-12-16 (0.1.1): Connect means "stay connected" and retries every 3 s. The first real pilot found the link stayed
  down after a bridge restart.
