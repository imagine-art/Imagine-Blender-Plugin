#!/bin/zsh
# Build the installable add-on zip into dist/ (Blender: Get Extensions > Install from Disk).
set -e
cd "${0:A:h}"
mkdir -p dist
"${BLENDER_PATH:-/opt/homebrew/bin/blender}" --command extension build --source-dir imagineart_blender_bridge --output-dir dist
ls -la dist
