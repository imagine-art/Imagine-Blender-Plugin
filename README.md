# imagineart-blender-plugin

<img src="docs/logo_256.png" width="128" alt="ImagineArt for Blender logo">


**Status 2026-12-18:** v0.17.0 (with MCP 0.16.x, protocol 7): staging for AI agents (looks, camera moves, cars that drive with turning wheels and working lamps, people walking, frame checks, background renders, the generated-model routine); everything on ImagineArt production (3D included). v0.16.0: **everything runs on ImagineArt; fal is removed** (owner). New **3D model** feature on ImagineArt's `generate_3d` (Meshy 7.5 by default, simplified to ~50k triangles; Meshy 7.1, Hi3D 3.0 in the picker). v0.15.1: Studio settings labels. v0.15.0: Studio's live view is real time (drawn from the GPU on every change, no files). v0.14.1: Studio fixes (prompt box in the view, settings in N, live view survives opening a file). Before that, v0.14.0: redesigned sidebar, Sign in button, model picker, no approval prompts. Tested on Blender 4.5.10 LTS, 5.1.0, 5.2.2 and 5.3.0 alpha (macOS) and 5.2.2 (Linux). Sky is premium (paid ImagineArt plans). New logo (rendered in Blender; `docs/logo_*.png`) in the panel header. One plugin for macOS, Windows and Linux.
- **Scene pieces from a prompt** (Generate panel, gallery "use as input", agents):
  - **Texture to material:** a seamless texture tiled on the selected meshes at a real-world size, no UVs needed.
  - **Backdrop plate:** an image card that fills the camera's view far behind the scene. **Sky:** a 360 world.
  - **Cutout card:** a person, tree or prop without its background, standing at the 3D cursor, facing the camera.
  - **Sound:** music, sound effects and voiceover as strips in the Sequencer at the current frame.

**Earlier, v0.9.0:**
- **ImagineArt is the default generator** for image and video (and enhance, remove background): first in the
  Generate panel and the gallery's "use as input" menu, and for agents (`ia.*` features). It runs on the picked
  organization's credits through the local bridge. (fal kept 3D, panoramas and mesh tools until 0.16.0.)

**Earlier, v0.8.0:**
- **ImagineArt account panel** (sidebar > ImagineArt > ImagineArt account): shows which ImagineArt organization
  (personal account or a team) spends the credits and keeps the generations, a menu to switch it, and its credit
  balance. Blender asks the local bridge, which uses the MCP's sign-in: the token never enters Blender. A switch
  is also sent to the agent as an event.

**Earlier, v0.7.0:**
- **Gallery: drag anywhere.**
  - In the 3D view: onto a mesh (it becomes the texture), onto a camera (it becomes the background reference),
    or onto the floor (planes stand up facing the viewer).
  - Into other editors: the Shader Editor (an Image or Environment Texture node at the cursor), the Image
    Editor, the Video Sequencer (a strip at that frame and channel) and the Outliner (adds it to the scene).
  - Right-click a tile:
    - add it to the scene;
    - use it as input (image to 3D, image to video, edit, upscale, remove background);
    - generate again;
    - copy the prompt, show the file, or remove it from the gallery (the file is kept).
  - The strip shrinks in short viewports.
- **Safety:**
  - Yes and No always answer the request on screen, never an older one.
  - Approvals show everything: every uploaded file, the settings and the price, with "Read the full request" for
    long code.
  - Agent inputs must be images or videos (50 MB at most).
  - ImagineArt spending follows the same "Agent generations" setting.
  - Generation respects "Allow Online Access".
- **Reliability:**
  - A job is saved the moment it is submitted, and resumes when Blender starts again. A job that was never
    submitted is marked failed: nothing was charged.
  - Agents can cancel jobs.
  - The CDN upload has a bounded timeout and one retry.
  - Events wait while the link is down.
  - Several open Blenders stay connected at once.
- **Results live with the project:** downloads move beside the .blend (`imagineart/<kind>/`). Models can be
  placed at a real-world height.
- **Typed edit commands:** transform, material, add object, light, camera, keyframe, select, delete, frame range
  (no Python, no prompt; one undo step each).
- **New panel, "Connect your AI app":** the one-line setup command plus copy-paste config for Claude Desktop,
  Cursor, Windsurf, Claude Code and Codex.

**Earlier, v0.6.1:** the **Generations gallery** (`docs/gallery_v0.6.1.png`) is a landscape strip along the bottom of the
viewport; scroll it sideways with the wheel, a trackpad swipe or by dragging its background. (0.6.0 had a
side drawer.)
- **Opening it:** a "Generations" button at the bottom right of every 3D viewport opens the strip with everything
  generated, whether by you or an agent. It shows thumbnails newest first, with running jobs on top, filter chips
  (Images, Video, 3D, Worlds), each item's kind, and who made it.
- **Drag a tile onto an object:** an image or video becomes its texture, on the material slot under the cursor.
  A 3D model stands on top of the object.
- **Drop it on empty space:** it lands on the floor there. An environment sets the world wherever you drop it.
- **Double-click a tile:** adds it beside the scene. Every drop is one undo step.
- **Previews** are made by a separate background Blender, so your session never stalls and your file gets no
  extra data. 3D models get a quick Workbench render; videos use a frame a third of the way in.
- **Agents do the same:** `gallery` and `place_item` commands (MCP tools `blender_live_gallery` and
  `blender_live_place`), plus `import_file` for results from anywhere, such as an ImagineArt URL.
- **Fixed:** undo checkpoints were never saved (`bpy.ed` does not exist; the call is `bpy.ops.ed.undo_push`, B-20).

**Earlier, v0.5.0:** The AI model lives in the user's own app (Claude, ChatGPT or any MCP client) and
drives Blender through tool calls. The plugin has no prompt box and no model of its own.
- **Two-way link** (protocol 3):
  - Agent to Blender: commands (scene, objects, screenshots, import, Python, generate, save).
  - Blender to agent: events the agent reads with `blender_live_events`: `job_done` / `job_failed` for
    generations, `imagineart_org` and `imagineart_signed_in`.
  - The sidebar shows which agent is driving Blender (the MCP client's own name).
- **Generation on ImagineArt:** 15 features, 13 in the panel (`catalog.json`, `ia.*`; until 0.16.0 also 22 on fal); results are placed beside the scene. The agent starts them
  with `blender_generate`, which waits for the result by default. The sidebar Generate panel stays for manual use.
- **Safety:**
  - External agents are off until allowed.
  - Python and paid generations ask first by default; unanswered requests expire.
  - Undo checkpoints before edits; an activity log.
- **Tested:**
  - 12 of 12 tests pass, among them generate, image landing and the `job_done` event coming back, plus spend deny
    and the events.
  - All 22 features ran with real fal example outputs (no-key pilot).
- **Paid pilot passed 2026-12-16** (`docs/paid_pilot_v0.5.0.png`): an MCP client drove a test Blender.
  - Seedream 5 Pro image: 32 s.
  - That image to 3D with Tripo H3.5: 83 s. Phases: upload 4 s, queue and generate 70 s, download 5 s, import 1 s.
  - The GLB imported, the `job_done` event reached the agent, and a version was saved.
  - Tripo models come in about 1 m tall, so the agent should scale them to real size.
  - The first try stalled in the upload phase for 60 s, so nothing was submitted or billed; the cause is not
    reproduced. Jobs now record timed phases (`phases` in job_status) so a stall shows where it stopped.
- **Removed in 0.5.0** (owner 2026-12-16): the in-Blender chat agent, the OpenRouter client and the viewport prompt
  box (`docs/prompt_box_v0.4.0_removed.png`; the code is in git history at 0.4.0).

The Blender side of `imagineart-blender-mcp` (sibling repo). It connects **out** to the local bridge (127.0.0.1) and
runs the agent's commands on Blender's main thread, with the user in control. Blender itself opens no port.



## Install
1. Build the zip: `./package.sh`. It writes `dist/imagineart_blender_bridge-<version>.zip` and needs Blender on
   `BLENDER_PATH` or at `/opt/homebrew/bin/blender`.
2. In Blender, go to Edit > Preferences > Get Extensions > (menu) Install from Disk and pick the zip.
3. Go to Preferences > System > Network and turn on **Allow Online Access**. Blender blocks every add-on socket without
   it, even this one, which is local only.
   For a one-off session you can instead start Blender with `--online-mode`.
4. Start the bridge from your AI tool (`blender_status` or `blender_bridge_start`). Then in the 3D viewport, open
   the sidebar (N) > ImagineArt, tick **Allow agent connections** and press Connect.

Preferences: Let AI apps use Blender, Run Python and Paid generations (Allow / Never), "Connect when Blender starts", and the bridge port (default 9346). The token is read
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
  - Allow (the default) runs at once; Never refuses. Nothing waits for a Yes in Blender (removed 2026-12-16).
- **Undo:** an undo checkpoint is saved before every edit and every Python run, so Ctrl+Z takes the agent's change
  back.
- **Activity:** the last 50 commands are listed with their results.
- **No telemetry.** The plugin honours Allow Online Access.

## Code layout
`link.py` (outbound connection, reconnect), `commands.py` (what an agent can do), `safety.py` (dispatch, Allow / Never,
undo, activity), `__init__.py` (preferences, sidebar, operators).

## Licence
GPL-3.0-or-later (see LICENSE), as Blender add-ons must be.

## Providers (switchable)
- Generation: `providers/imagineart.py` only (0.16.0): every call goes through the local bridge, which holds the
  ImagineArt sign-in and organization. Which ImagineArt server is the MCP's setting (`IAB_IMAGINEART_MCP`; dev for now).
- Keys: none in Blender. The ImagineArt sign-in lives in the MCP (OS keychain).
- Results: `<blend folder>/imagineart/<group>/`, or the state folder for unsaved files. Never overwritten.
  History is in `history.json`.

## Decisions log
- 2026-12-17 (0.16.0): fal removed, everything on ImagineArt (owner: "switch them and remove fal - when mcp dev is
  switched, we'll switch it to the actual mcp"). Gone with fal: its alternative image/video models, Tripo/TRELLIS/SAM 3D,
  the panorama, retexture, remesh, rig, motion, birefnet and SeedVR tools (no ImagineArt equivalent yet), the fal key
  setting and the Tools group. Added `ia.model3d` (generate_3d: prompt and/or one image; Meshy 7.5 default with
  `should_remesh` + `target_polycount 50000`, because unsimplified Meshy 7.5 came back at 3.5M triangles / 107 MB in
  the dev test) and `ia.model3d_views` (Hi3D multi-view, hidden: dev refuses it with "views is a required parameter").
  Catalog: `model_defaults` per model, `models` (a fixed picker list; list_options has no 3D catalog), `min_images`,
  `prompt_or_image`. A fal job left running from before 0.16 fails on resume with a clear message.
- 2026-12-17 (0.15.1): Studio Settings labels "Frame model" and "Shot model" (were both "Model"), right-aligned like
  the other settings.
- 2026-12-17 (0.15.0): Studio's live view is real time (owner: "studio camera needs to be real time and not caching
  on each camera update"). It was an OpenGL render to a PNG after every change (0.3 s wait, at most 4 a second,
  then a texture reload). Now the camera (or the followed 3D view) is drawn straight into a GPU offscreen buffer at
  the stage's size on every Studio redraw, and Studio redraws the moment the scene, the frame or the 3D view
  changes: playback and scrubbing play live. Overlays are off in that draw (a camera view, not the editor). The
  Live tile and drag-to-compare use the same draw. The capture path stays only as a fallback where offscreen
  drawing fails. Render Frame still captures its own input image when pressed. Demo: 40 crate moves, 46 live draws.
- 2026-12-17 (0.14.1): Studio fixes from the owner's first try of 0.14.0 ("the n panel in studio isnt opening",
  "there istn a clear designed prompt box", "the view in it isnt live"). A real prompt box at the bottom of the view
  (click and type, 3 lines, Enter / Esc, Cmd/Ctrl+V; keys never reach Blender's shortcuts) holding Render Frame,
  Render Shot and "..." (opens N). Settings back in the N sidebar, and N opens on its ImagineArt tab. The header is
  only Live / Back to Live, Next and the sidebar toggle. Handlers and the refresh timer are persistent, so the
  live view survives opening a file. Live From: Scene Camera (default) or 3D View. A long prompt shows its start
  with "…" when you're not typing.
- 2026-12-16 (0.14.0): Studio's controls move into its own editor header (owner: "why not just give it a prompt box
  with settings", "so the flow ... is simpler"): Live | prompt box + settings | Render Frame, Render Shot | Next menu;
  no sidebar; a strip of renders under the view. Add-ons cannot add entries to Blender's editor-type menu, so Studio
  opens from the sidebar's Studio button as a split beside the 3D view.
- 2026-12-16 (0.13.0): ImagineArt Studio, a live viewer beside the 3D view (owner: "like a octane real time renderer
  so it acts like a thing that works with the user", "not really auto generate", "push the entire blender scene as a
  ref to seedance with prompt", "it should feel like a panel thats frm within blender"). The view follows the camera
  for free; Render Frame and Render Shot run only when pressed. Render Shot sends a playblast as `video_url` to a
  model that takes a reference video (read live from ImagineArt; default seedance-2.5-draft).
- 2026-12-16 (0.12.0): Blender works on its own (sign in, account, Generate without an AI app; the plugin starts the
  connection itself); expired sign-ins say "Sign in again"; "Set it up for me" runs the setup; the Generate button
  shows the credit cost measured from the last run (owner: "generate needs to show credits costs which can change
  anytime"; ImagineArt publishes no prices).
- 2026-12-16 (0.11.2): the gallery. Material, backdrop and cutout results do the same thing when placed from the
  gallery as when made. Failed jobs stay as red tiles with the reason (right-click: Retry, Copy the error, Remove).
  Running tiles say Starting / Uploading input / Waiting in line / Generating / Downloading / a step name, for every
  provider, and have an X that cancels. Owner: "Fix those three".
- 2026-12-16 (0.11.1): the redesign hid too much. Owner: "all the options are now hidden and not easily visible
  and accessible". Group buttons show their names, Account and Permissions are always shown, Settings is back.
- 2026-12-16: no approval flow. Owner: "dont wait for the approval thing - remove that flow". Run Python and Paid
  generations are Allow (default) or Never; the Yes / No box, popup and timeout are gone.
- 2026-12-16: sidebar redesign (review by another model, applied): one toggle, one status line, Account with a
  Sign in button and the balance in its header, Generate with icon groups, a model search, Advanced folded, one
  reason line above a greyed Generate; setup is a popover, settings live in Preferences. The ImagineArt tab stays.
- 2026-12-16: Sky (360 world) is premium: it needs flux-3, which free ImagineArt plans don't get. Owner: "let it fail
  on free, this is a premium feature". No fallback model; the job fails with a message naming the paid plan.
- 2026-12-16: the logo is a chrome sparkle inside Blender-style rotate-gizmo rings, modelled and rendered in Blender
  (option G). Owner: "something shiny and something that looks like its made for blender", then "G works". It uses
  no Blender trademark artwork. Source: the private workspace's `dev/logo/render_logos.py`.
- 2026-12-16: scene pieces and sound on ImagineArt. Owner: "texture and material maker, skydrop and backdrop, cutouts
  and backdrops and sound too". Roughness and bump are guessed from the texture's tones (neutral, cheap); real PBR
  maps would need a model that makes them.
- 2026-12-16: ImagineArt is the default for image and video, fal the fallback and the 3D / panorama provider. Owner:
  "for testing and our purposes, yes" (after the first paid ImagineArt run passed).
- 2026-12-16: an organization switch in the side panel. Owner: "i need option on the side panel to change the org
  too". The first real sign-in showed ImagineArt defaults to the organization last used, which can be a team's.
- 2026-12-16: the gallery is a landscape strip tied to the bottom of the viewport that scrolls sideways. Owner:
  "the library should be landscape tied to the bottom screne and u can scroll thru it". Supersedes the side drawer.
- 2026-12-16: a generations gallery in the viewport with drag and drop. Owner: "there should be a panel or
  onscreen something with your generations in a beautiful ui ... u can just drag them to the scene if u want or
  drag it to the object".
- 2026-12-16: no model inside the plugin. Owner: "we'll just have claude direct and do everything", "claude or any
  mcp will run it so it probably needs a 2 way communication thing", "it can be claude, gpt or any other llm",
  "dont need prompt box anymore - the llm directs and gives the calls for it". So the bridge carries events back to
  the agent (long-poll), and the chat agent, the OpenRouter client and the prompt box were removed. Supersedes the
  OpenRouter and prompt box decisions below.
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
