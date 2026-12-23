# imagineart-blender-plugin

The Blender extension `imagineart_blender_bridge`. It is the live end of the MCP in the sibling repo
`imagineart-blender-mcp`; the protocol is in that repo's `docs/ARCHITECTURE.md`. Read [README.md](README.md) (users) and
[CONTRIBUTING.md](CONTRIBUTING.md) (build, layout, tests) first. History and decisions: [CHANGELOG.md](CHANGELOG.md).
Repo: github imagine-art/Imagine-Blender-Plugin (since 2026-12-23).

## Rules
- **Blender opens no port.** The extension only dials out to 127.0.0.1, and it honours `bpy.app.online_access`.
- **bpy runs only on the main thread.** The socket thread only queues commands; `bpy.app.timers` runs them.
- **Protocol changes land in both repos together.** Bump `PROTOCOL` when you make one. Tests live in the MCP repo
  (`npm test` there runs this add-on in a background Blender). Run them before every commit here.
- **Before packaging:** `blender --command extension validate imagineart_blender_bridge`. Manifest strings must be 64
  characters or fewer. Then `./package.sh`.
- Bump `version` in `blender_manifest.toml` for every release, add it to CHANGELOG.md, and update the README badge
  line and its 0.18.0 download link. Never overwrite a saved `_v###`.
- **Shareable repo:** no client, show or people's names, home paths or hosts. Licence is GPL-3.0-or-later.
