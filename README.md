<p align="center">
  <img src="docs/logo_256.png" width="120" alt="ImagineArt for Blender">
</p>

<h1 align="center">ImagineArt for Blender</h1>

<p align="center">
  Generate images, video, materials, skies, cutouts, sound and 3D models inside Blender,<br>
  and let any AI app (Claude, ChatGPT, Cursor, Codex…) build scenes for you, with you in control.
</p>

<p align="center">
  <b>v0.18.0</b> · Blender 4.2+ · macOS, Windows, Linux · Open source (<a href="LICENSE">GPL-3.0-or-later</a>) · <a href="CHANGELOG.md">Changelog</a>
</p>

<p align="center">
  <a href="https://cdn-imagine.vyro.ai/imagine-static-pages/plugins/downloads/imagineart_blender_bridge-0.18.0.zip"><img src="https://img.shields.io/badge/Download-v0.18.0%20.zip-8C3FFE?style=for-the-badge&logo=blender&logoColor=white" alt="Download v0.18.0"></a>
  &nbsp;
  <a href="../../releases"><img src="https://img.shields.io/badge/All-releases-30363d?style=for-the-badge&logo=github&logoColor=white" alt="All releases"></a>
</p>

![The ImagineArt sidebar and the Generations gallery in a Blender scene](docs/screenshots/overview.jpg)

## What it does

**On its own, inside Blender.** Open the sidebar (N) > **ImagineArt**, sign in with your ImagineArt account, type a
prompt and press Generate. Every result lands in the right place in your scene: a texture on the selected mesh, a
sky as the world, a cutout standing at the 3D cursor, music in the Sequencer. Every result is also kept in the
**Generations** gallery, so you can drag it in later.

**Driven by your AI app.** Together with the
[`imagineart-blender-mcp`](https://www.npmjs.com/package/imagineart-blender-mcp) server, any MCP client can read your
scene and edit it, light it, move the camera, animate cars and people, generate on ImagineArt, render, look at the
frames and fix what's weak. Everything shows up in your Blender, live, and every change is one Ctrl+Z away.

Generations run on your ImagineArt credits, in the organization you pick (personal or team).

## Install

You need Blender 4.2 or newer and an ImagineArt account.

### One command (recommended)

With [Node.js](https://nodejs.org) 20 or newer installed:

```bash
npx -y imagineart-blender-mcp setup --yes
```

This finds Blender, downloads this plugin from ImagineArt's CDN, checks its sha256 and installs it, then adds the
ImagineArt for Blender server to the AI apps it finds (Claude Desktop, Cursor, Windsurf, Codex, Claude Code). Restart
your AI app afterwards. Until 0.1.0 is released, use `imagineart-blender-mcp@next`.

### By hand

1. Download the zip ([0.18.0](https://cdn-imagine.vyro.ai/imagine-static-pages/plugins/downloads/imagineart_blender_bridge-0.18.0.zip),
   also on the [Releases](../../releases) page), or build it from this repo with `./package.sh`.
2. In Blender: **Edit > Preferences > Get Extensions**, then the menu at the top right > **Install from Disk…**, and
   pick the zip.
3. **Preferences > System > Network:** turn on **Allow Online Access**. Blender blocks every add-on connection
   without it, including this one.

### First run

1. In the 3D viewport press **N** and open the **ImagineArt** tab.
2. **Account > Sign in to ImagineArt.** Your browser opens the ImagineArt sign-in. Then pick the organization that should pay for
   generations.
3. To let an AI app drive Blender, turn on **Let AI apps use Blender**. **Set up an AI app** has the one-line setup
   and copy-paste config for each app.

## Features

### Generate

| Group | What you get |
|---|---|
| **Image** | An image from a prompt, optionally from the viewport, the camera view or a file. Also enhance and remove background |
| **Video** | A video from a prompt or an image; in Studio, a shot from your scene's own animation |
| **Material** | A seamless texture tiled on the selected meshes at a real-world size (no UVs needed); building facades |
| **Sky and backdrop** | A 360° sky as the world (needs a paid ImagineArt plan), or a backdrop plate that fills the camera's view far behind the scene |
| **Cutout** | A person, tree or prop without its background, standing at the 3D cursor and facing the camera; from a prompt, an image or as a moving video cutout |
| **Sound** | Music, sound effects and voiceover, placed as strips in the Sequencer at the current frame |
| **3D** | A textured 3D model from a prompt or an image (Meshy 7.5 by default, also Meshy 7.1 and Hi3D 3.0), simplified to a usable size and stood on the ground |

Each group has a **model picker** with ImagineArt's current models, an **Advanced** fold for aspect, duration, seed
and extra fields, and the **cost** of a run, measured from your last one (ImagineArt prices can change at any time).

Results are saved beside your `.blend` in `imagineart/<kind>/` and linked relatively, so the project still works
after you move it. Nothing is ever overwritten.

<table>
  <tr>
    <td align="center" valign="top" width="50%"><img src="docs/screenshots/sidebar.jpg" width="300" alt="The ImagineArt sidebar"><br><sub>The ImagineArt sidebar (N panel)</sub></td>
    <td align="center" valign="top" width="50%"><img src="docs/screenshots/model-picker.jpg" width="300" alt="The model picker"><br><sub>The model picker, with search</sub></td>
  </tr>
</table>

### Generations gallery

![The Generations gallery](docs/screenshots/gallery.jpg)

The **Generations** button at the bottom right of every 3D viewport opens a strip with everything you or an agent
generated, newest first, with running jobs on top and filters for Images, Video, 3D, Worlds and Sound.

- **Drag a tile** onto a mesh (it becomes its texture), onto the camera (a background reference) or onto empty
  floor. You can also drag into the Shader Editor (an image or environment node), the Image Editor, the Sequencer
  (a strip at that frame) or the Outliner.
- **Double-click** adds it to the scene. Every drop is one undo step.
- **Right-click** to add it, use it as input (image to 3D, image to video, edit, upscale, remove background),
  generate again, copy the prompt, show the file, or remove it from the gallery (the file stays).
- Running tiles show their step (uploading, waiting in line, generating, downloading) and can be cancelled. Failed
  tiles stay red with the reason and a Retry.
- Previews are made by a separate background Blender, so your session never stalls.

### Studio

![Studio: the live camera view, a rendered frame and the prompt box](docs/screenshots/studio.jpg)

**Studio** (the button in the sidebar) opens a live viewer beside your 3D view, like a real-time renderer's viewer.
It follows the scene camera (or the 3D view) as you work. Type a look in the prompt box, then:

- **Render Frame** turns the current camera view into a finished image in that look.
- **Render Shot** sends the scene's own animation to a video model that takes a reference video, and comes back as
  a video of your shot.

Drag across a result to compare it with the live view. Nothing generates until you press a button.

### What an AI app can do through it

With the MCP server, an agent gets typed commands for everything above, plus:

- reading the scene (objects, materials, render settings) and screenshots of the viewport or the camera;
- typed edits (transform, material, light, camera, keyframe, select, delete), 200 per call in one undo step, and
  Python, guarded and on Blender's main thread;
- whole environments (city, street, interior, landscape, studio) built from generated kit pieces, scatter, anchors;
- light and look presets (golden hour, blue hour, neon night, noir, storm…), cinematic camera moves, a framing check;
- motion: cars that drive with turning wheels and working lamps, people walking, crowds, turntables;
- weather and physics (rain, snow, fog, sparks, rigid bodies, cloth), beat markers from music, multi-shot sequences;
- generated-model checks (real size, front, on the ground), export for game engines, the web or printing, and
  background video renders.

The full tool list is in the MCP server's README.

### Made with it

![Six scenes built in Blender with the plugin](docs/screenshots/scenes.jpg)

<sub>Rendered in Blender. The models, textures, skies and backdrops are ImagineArt generations placed by the plugin;
the layout, light and camera were set up in Blender.</sub>

## Safety and privacy

- **AI apps are off until you allow them** (Let AI apps use Blender). Turning it off disconnects them at once.
- **Run Python** and **Paid generations** are each Allow or Never, for agents. Your own clicks are never gated.
- **Undo:** a checkpoint is saved before every agent edit and every Python run.
- **Blender opens no port.** The plugin only dials out to a local bridge on `127.0.0.1`, and it respects
  **Allow Online Access**.
- **Your ImagineArt sign-in never enters Blender.** It's held by the bridge, in your system keychain. There are no
  API keys in Blender and no telemetry.
- The panel shows which AI app is connected and lists its last 50 commands with their results.

## Troubleshooting

| Problem | Fix |
|---|---|
| The panel never connects | Turn on **Preferences > System > Network > Allow Online Access** (or start Blender with `--online-mode`), then restart your AI app |
| "Sign in again" | Your ImagineArt sign-in expired: press Sign in |
| Sky fails on a free plan | 360° skies need a paid ImagineArt plan |
| The AI app can't find Blender | Run the setup command again. It writes the config; restart the app afterwards |
| Port in use | Change **Bridge port** in the add-on preferences (default 9346), and `IAB_BLENDER_PORT` for the server to match |

## Preferences

**Edit > Preferences > Add-ons > ImagineArt for Blender:** Let AI apps use Blender, Run Python, Python safety,
Paid generations, Connect when Blender starts, the bridge port, and the Generations button in the viewport.

## Open source

The plugin is open source, so you can change it to fit your work:

- **Fix or add something for yourself:** fork this repo, change the code in `imagineart_blender_bridge/`, build the zip
  with `./package.sh` and install it in Blender like the release.
- **Share it back:** open a pull request. Bug fixes, new features and docs are all welcome. [CONTRIBUTING.md](CONTRIBUTING.md)
  explains the code layout, how to test, and the few rules (Blender opens no port, bpy only on the main thread).
- **Found a problem?** Open an issue with the bug report template.

The connector your AI app talks to, [`imagineart-blender-mcp`](https://www.npmjs.com/package/imagineart-blender-mcp),
is MIT-licensed on npm.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for building, the code layout and tests. The protocol between this plugin and
the server is shared and versioned (protocol 7), so change both together.

## License

[GPL-3.0-or-later](LICENSE), as Blender add-ons must be. The MCP server is a separate package under its own license.
