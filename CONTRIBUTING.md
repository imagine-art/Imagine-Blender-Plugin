# Contributing

## Build and install

```bash
blender --command extension validate imagineart_blender_bridge   # manifest strings must be 64 characters or fewer
./package.sh                                                      # writes dist/imagineart_blender_bridge-<version>.zip
blender --command extension install-file -r user_default -e dist/imagineart_blender_bridge-<version>.zip
```

`package.sh` uses `BLENDER_PATH`, or `/opt/homebrew/bin/blender`. Bump `version` in
`imagineart_blender_bridge/blender_manifest.toml` for every release, and add it to [CHANGELOG.md](CHANGELOG.md).

A release goes out as the zip on ImagineArt's CDN. The MCP server's `setup` downloads it and installs it only if its
sha256 matches `PLUGIN_RELEASE` in its `src/setup.js`, so a new plugin release also needs that entry updated.

## Tests

The tests live with the MCP server (`imagineart-blender-mcp`). Its `npm test` runs this add-on in a background
Blender against a stand-in ImagineArt server, with no credits spent. Check out both repos side by side:

```
imagineart-blender-mcp/
imagineart-blender-plugin/   <- this repo
```

and run `npm test` in `imagineart-blender-mcp` before every commit here.

## How it works

- **Blender opens no port.** The add-on dials out to the local bridge (`127.0.0.1`, default port 9346), sends a token
  hello and speaks JSON lines. It respects `bpy.app.online_access`.
- **bpy runs only on the main thread.** The socket thread only queues commands; `bpy.app.timers` runs them.
- **The protocol is shared** with the MCP server (its `docs/ARCHITECTURE.md`). A protocol change lands in both repos
  together and bumps `PROTOCOL` in `link.py` (now 7).
- **Generation** goes through the bridge, which holds the ImagineArt sign-in. No keys live in Blender.

## Code layout (`imagineart_blender_bridge/`)

| File | What |
|---|---|
| `__init__.py` | Preferences, the sidebar, operators |
| `link.py` | The outbound link to the bridge, reconnects |
| `safety.py` | Dispatch of every agent command on the main thread: Allow / Never, undo checkpoints, activity log |
| `commands.py` | Commands an agent can call (scene, objects, screenshots, import, edits, save) |
| `batch.py` | Many typed commands in one call and one undo step, optionally all-or-nothing |
| `guard.py` | Safety checks for agent Python, and `api_lookup` |
| `account.py` | Sign-in, organizations and credit balance, as the panel shows them |
| `catalog.py`, `catalog.json` | The feature catalog: what each ImagineArt feature does, its inputs and its output |
| `jobs.py` | Generation jobs: build, run off the main thread, download, place; resume after a restart |
| `providers/imagineart.py` | The only code that talks to ImagineArt (through the bridge) |
| `scene_kit.py` | Generated media to scene pieces: textures, backdrops, skies, cutouts, sound strips |
| `models.py` | Generated 3D models: size, ground, front, prep |
| `envgen.py` | Environments as kits: a layout filled by instancing generated pieces |
| `looks.py`, `cine.py` | Light and look presets; camera rigs, framing check, contact sheets |
| `motion.py`, `fx.py`, `timeline.py` | Motion (drive, walk, crowds, spin); weather and physics; beats and multi-shot sequences |
| `export.py` | Export for game engines, the web or printing, without touching the scene |
| `gallery.py`, `thumbs.py`, `thumb_worker.py` | The Generations gallery and its previews (made in a separate background Blender) |
| `studio.py` | Studio, the live viewer |
| `paths.py`, `platform_util.py` | Relative paths beside the .blend; macOS / Windows / Linux helpers |

## Rules

- Keep the repo shareable: no client, show or people's names, home paths or hosts.
- Never overwrite a saved `_v###` file or a generated result.
- License: GPL-3.0-or-later. Contributions are accepted under the same license.
