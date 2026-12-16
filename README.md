# imagineart-blender-plugin

**Status 2026-12-16:** v0.4.0 (Phase 2 on fal; see the MCP repo's `docs/PRODUCT_PLAN.md`).
- **Prompt box in the viewport** (new in 0.4.0, `promptbar.py`; sheet: `docs/prompt_box_v0.4.0.png`):
  - Styled after ImagineArt's web prompt box: a dark pill with +, "Describe what you'd want to generate", mic and
    send.
  - Click it to open the card: tabs (Agent, Image, Video, 3D, Environment, Tools), model / aspect / duration chips,
    the cost, and "What will you create today?" above it.
  - Also: a status capsule for running jobs, the agent panel at the bottom right, and approval cards above the box.
  - Driven with real simulated clicks and keys in Blender 5.2.2: open, type, switch tab, pick a model, send, Esc,
    approve.
  - The mic is a placeholder: it says voice is coming.
- **No-key pilot:** all 22 features were run in a UI Blender with real fal example outputs. Every one downloaded,
  imported and was placed beside the scene. Only the paid queue call was faked. The real fal and OpenRouter servers
  reject a missing key with a clear message.
- **Generate** (sidebar): 22 features in 5 tabs: Image, Video, 3D, Environment, Tools.
  - The input can be the viewport, the scene camera, an image file or the selected mesh.
  - Results land in the scene: image and video planes, GLB/FBX in their own collection, panoramas as the world.
  - Runs on fal.ai with the user's key; the catalog is `catalog.json`, with fields checked against each endpoint's
    public schema.
- **Agent** (sidebar prompt box): chat with a model over any OpenAI-compatible endpoint (OpenRouter now, the
  ImagineArt gateway billed in credits later).
  - It can look at the viewport, read the scene, import, run Python and generate.
  - It goes through the same safety rules as external agents.
- **External agents (MCP):** protocol 2 plus `list_features`, `generate`, `job_status`.
- **Safety:**
  - External agents are off until allowed.
  - Python (Run Python policy) and paid generations from any agent (Agent generations policy) ask first by default.
    Unanswered requests expire.
  - Generations the user starts from the sidebar need no extra click.
  - Undo checkpoints before edits; an activity log.
- **Tested:**
  - End to end with fake fal and chat servers in background Blender (MCP repo `test/generate.test.mjs`).
  - All 22 catalog features build valid arguments.
  - The UI was captured in Blender 5.2.2 (`docs/sidebar_v0.3.0.png`).
- **Not yet run against the paid services:** no fal or OpenRouter key has been used yet; the CDN upload path in
  particular is untested. The popup and Ctrl+Z still need a hand check.

The Blender side of `imagineart-blender-mcp` (sibling repo). It connects **out** to the local bridge (127.0.0.1) and
runs the agent's commands on Blender's main thread, with the user in control. Blender itself opens no port.

![Sidebar: approval, agent chat, Generate](docs/sidebar_v0.3.0.png)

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

## Providers (switchable)
- Generation: `providers/fal.py`, the fal queue (submit, status, result, cancel; CDN upload with inline fallback).
  The base URL is a setting, so it can point at the ImagineArt gateway later.
- Chat: `providers/llm.py`, OpenAI-compatible `/chat/completions` with tools. Defaults: OpenRouter,
  `anthropic/claude-sonnet-5.5`.
- Keys: Settings panel (Blender preferences file) or env `FAL_KEY` / `IAB_FAL_KEY`, `OPENROUTER_API_KEY` /
  `IAB_LLM_KEY`. Later: ImagineArt sign-in replaces both.
- Results: `<blend folder>/imagineart/<group>/`, or the state folder for unsaved files. Never overwritten.
  History is in `history.json`, the chat in `chat.json`.

## Decisions log
- 2026-12-16: the prompt box follows the reference plugin's structure: a collapsed pill that opens into a card with
  mode tabs and chips; a status capsule; a separate agent panel; while typing, only text keys are taken. Owner:
  "look at how higgs does it and we'll be doing it similiar", with ImagineArt's web prompt box as the look. We draw
  it with Blender's gpu + blf instead of bundling Skia, and use an invisible gizmo plus a modal that runs only while
  the box is open, so autosave is never blocked.
- 2026-12-16: generation on fal and chat on OpenRouter for now, both later through ImagineArt with credits
  (owner: "we'll use fal for now and reroute them thru imagineart later on", "route openrouter thru imagineart and
  use credits for it"). Both are base-URL + key settings, so the reroute needs no code change.
- 2026-12-16: paid generations by any agent are a gated kind ("spend") with their own ask / allow / never policy;
  the user's own clicks are not gated.
- 2026-12-16: plain standard-library HTTP, no vendored wheels (the fal research recommends this; Blender ships certifi).
- 2026-12-16: Split from the MCP into its own repo. The protocol is shared, so change both repos together.
- 2026-12-16: Dial out over TCP with JSON lines and a token hello. It honours Blender's Allow Online Access setting.
- 2026-12-16 (0.2.0): Phase 1. Product name "ImagineArt for Blender", protocol 2, the user stays in control (connections off by default, Python approval, undo, activity log). The design comes from studying Higgsfield's plugin and its weak spots; none of its code is used.
- 2026-12-16 (0.1.1): Connect means "stay connected" and retries every 3 s. The first real pilot found the link stayed
  down after a bridge restart.
