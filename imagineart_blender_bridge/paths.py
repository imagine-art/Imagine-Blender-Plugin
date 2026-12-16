# SPDX-License-Identifier: GPL-3.0-or-later
"""Generated files are linked relative to the saved .blend (//imagineart/...), so a project survives being moved or
rendered on another machine (B-32). Files outside the .blend's folder, or on another drive, keep their own path."""
import os

import bpy


def rel(path):
    """`path` as a //-relative path when it lives inside the saved .blend's folder, else unchanged."""
    if not path or path.startswith("//") or not bpy.data.filepath:
        return path
    root = os.path.dirname(os.path.abspath(bpy.data.filepath))
    p = os.path.abspath(path)
    try:
        if os.path.commonpath([root, p]) != root:
            return path
        return bpy.path.relpath(p)
    except ValueError:  # another drive on Windows
        return path


def relink(block):
    """Point an image, movie clip or sound at its relative path. Returns the block."""
    fp = getattr(block, "filepath", "") if block is not None else ""
    if fp:
        r = rel(bpy.path.abspath(fp))
        if r != fp:
            block.filepath = r
    return block


def relink_strip(st):
    """The same for a Sequencer strip: sound, movie or image."""
    if getattr(st, "sound", None) is not None:
        relink(st.sound)
    elif st.type == 'MOVIE' and st.filepath:
        r = rel(bpy.path.abspath(st.filepath))
        if r != st.filepath:
            st.filepath = r
    elif st.type == 'IMAGE' and st.directory:
        r = rel(bpy.path.abspath(st.directory).rstrip("/\\"))
        if r.startswith("//"):
            st.directory = r + "/"
    return st


def load_image(path):
    return relink(bpy.data.images.load(path, check_existing=True))


def load_clip(path):
    return relink(bpy.data.movieclips.load(path, check_existing=True))
