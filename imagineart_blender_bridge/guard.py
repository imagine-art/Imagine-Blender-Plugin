# SPDX-License-Identifier: GPL-3.0-or-later
"""Code safety for the agent's Python (the `exec` command), plus `api_lookup` (does this bpy property exist?).

Exec modes (the add-on preference `exec_mode`; a call may ask for a stricter one, never a looser one):
- off:     exec is refused.
- guarded: (default) two layers. A static AST check refuses the known escape and harm routes before anything runs;
           then the script runs with a restricted builtins table (no eval/exec/compile/__import__ tricks; a guarded
           import, open, getattr and setattr) and proxy `os`, `shutil` and `sys` modules whose file writes and
           deletes are only allowed under the blend's folder or a temp folder. After the run the plugin's own
           permission preferences and the render output path are checked and put back if the script changed them.
- full:    the plain Python of Blender (the old behaviour). Only read_only still applies.
read_only (any mode but off): refuses scene mutation (best effort, static) AND compares a scene snapshot before
and after the run: any change is rolled back (undo, else the journal of batch.py) and reported as an error.

This is a guard on what an agent can be talked into (prompt injection through asset names, web pages, user
files), not a sandbox against a determined attacker who controls the Blender process.

Portions adapted from MCP for Blender, ahujasid/blender-mcp `src/blender_mcp/safe_mode.py`
(Copyright (C) the MCP for Blender authors; GPL-3.0-or-later; itself adapted from blender-mcp-desktop
`security/sandbox.py`): the dunder escape ladder, the forbidden bpy path and operator-prefix tables, the
"bare attribute" backstop, the stored-expression assignment rule, the `use_scripts=` keyword rule, the unrooted
navigation check and the source size limits. The off/guarded/full modes and the second, run-time layer follow the
design of EL4CTEO/rust-blender-mcp (Apache-2.0; ideas only, no code copied).
"""
import ast
import builtins
import contextlib
import difflib
import io
import json
import os
import re
import shutil as _shutil
import sys as _sys
import tempfile
import types

import bpy

MODES = ("off", "guarded", "full")
DEFAULT_MODE = "guarded"
MAX_CODE_BYTES = 200_000
MAX_AST_NODES = 60_000
MAX_DEPTH = 60

# ---------------------------------------------------------------- policy tables
FORBIDDEN_CALLS = {
    "eval": "eval() runs arbitrary code", "exec": "exec() runs arbitrary code",
    "compile": "compile() makes code objects", "__import__": "__import__() bypasses the import check",
    "globals": "globals() exposes the namespace", "locals": "locals() exposes the namespace",
    "vars": "vars() exposes __dict__", "breakpoint": "breakpoint() opens a debugger",
    "input": "input() blocks Blender on stdin", "exit": "exit() quits Blender", "quit": "quit() quits Blender",
    "help": "help() imports arbitrary modules", "SystemExit": "SystemExit quits Blender",
    "KeyboardInterrupt": "KeyboardInterrupt aborts Blender's main loop",
}
DUNDER_OK = {"__name__", "__doc__", "__init__", "__len__", "__repr__", "__str__", "__eq__", "__hash__", "__iter__",
             "__next__", "__enter__", "__exit__", "__getitem__", "__contains__", "__lt__", "__add__"}
ESCAPE_ATTRS = {"mro", "gi_frame", "gi_code", "cr_frame", "cr_code", "ag_frame", "f_globals", "f_locals",
                "f_builtins", "f_back", "f_code", "tb_frame", "tb_next", "func_globals", "func_code"}
# attribute names refused on any receiver (static and at run time): persistence, code execution, quitting
BARE_ATTRS = {
    "handlers": "bpy.app.handlers registration persists code past this script",
    "app_handlers": "handler registration persists code",
    "timers": "bpy.app.timers persist code past this script",
    "driver_namespace": "driver_namespace injects globals into driver Python",
    "register_class": "registering classes persists code", "unregister_class": "class registration",
    "register_classes_factory": "class registration", "register_module": "module registration",
    "execfile": "runs a file from disk", "load_scripts": "runs scripts from disk",
    "modules_from_path": "imports modules from disk", "python_file_run": "runs a Python file",
    "run_script": "runs a text datablock", "as_module": "runs a text datablock as a module",
    "save_homefile": "overwrites the startup file", "save_userpref": "writes the user's preferences",
    "read_factory_settings": "wipes the open scene", "read_homefile": "wipes the open scene",
    "quit_blender": "quits Blender", "url_open": "opens a URL", "url_open_preset": "opens a URL",
    "path_open": "opens a path with the OS", "console_toggle": "opens a console",
    "addon_install": "installs an add-on", "addon_remove": "removes an add-on", "addon_enable": "enables an add-on",
    "addon_disable": "disables an add-on", "addon_refresh": "add-on management",
    "package_install": "installs an extension", "package_install_files": "installs an extension",
    "package_uninstall": "removes an extension", "repo_add": "adds an extension repository",
    "repo_remove": "removes an extension repository", "app_template_install": "installs an app template",
    "script_directories": "adds a script path Blender loads code from", "as_pointer": "raw memory addresses",
    "attrgetter": "computed attribute access", "methodcaller": "computed method calls",
    "tofile": "writes arrays to any file", "savetxt": "writes arrays to any file", "savez": "writes arrays to any file",
    "savez_compressed": "writes arrays to any file", "memmap": "maps files into memory",
    "open_memmap": "maps files into memory", "FileIO": "raw file access", "_getframe": "frame access",
    "addaudithook": "audit hooks", "settrace": "tracing hooks", "setprofile": "profiling hooks",
    "meta_path": "import machinery", "path_hooks": "import machinery", "_exit": "quits Blender",
}
ASSIGN_ATTRS = {"script": "script nodes run their text", "use_scripts_auto_execute": "turns on auto-run scripts",
                "use_module": "registers a text to run when the file loads", "use_self": "driver Python access",
                "script_directory": "redirects the script path"}
FORBIDDEN_PATHS = (  # resolved dotted chains (C = bpy.context, D = bpy.data)
    ("bpy.ops.script", "bpy.ops.script.* runs Python"), ("bpy.ops.text", "bpy.ops.text.* runs text datablocks"),
    ("bpy.ops.preferences", "bpy.ops.preferences.* installs/enables add-ons and writes preferences"),
    ("bpy.ops.extensions", "bpy.ops.extensions.* installs extensions"), ("bpy.ops.console", "the console runs Python"),
    ("bpy.ops.wm.quit_blender", "quits Blender"), ("bpy.ops.wm.save_homefile", "overwrites the startup file"),
    ("bpy.ops.wm.save_userpref", "writes preferences"), ("bpy.ops.wm.read_factory_settings", "wipes the scene"),
    ("bpy.ops.wm.read_homefile", "wipes the scene"), ("bpy.ops.wm.url_open", "opens a URL"),
    ("bpy.ops.wm.path_open", "opens a path with the OS"), ("bpy.ops.render.play_rendered_anim", "launches a player"),
    ("bpy.app.handlers", "handlers persist code"), ("bpy.app.timers", "timers persist code"),
    ("bpy.app.driver_namespace", "driver globals"), ("bpy.utils.execfile", "runs a file"),
    ("bpy.utils.register_class", "registers classes"), ("bpy.props", "registers properties"),
)
BLOCKED_MODULES = {
    "subprocess", "socket", "ssl", "ctypes", "cffi", "importlib", "imp", "runpy", "pickle", "_pickle", "cPickle",
    "marshal", "shelve", "dbm", "copyreg", "code", "codeop", "pty", "tty", "termios", "signal", "multiprocessing",
    "threading", "_thread", "concurrent", "asyncio", "selectors", "select", "http", "urllib", "urllib3", "requests",
    "ftplib", "smtplib", "telnetlib", "poplib", "imaplib", "xmlrpc", "socketserver", "webbrowser", "addon_utils",
    "bl_pkg", "bl_ext", "imagineart_blender_bridge", "_bpy", "builtins", "__builtin__", "gc", "inspect", "pathlib",
    "zipimport", "resource", "mmap", "fcntl", "posix", "nt", "_posixsubprocess", "faulthandler", "sqlite3",
    "timeit", "doctest", "pdb", "bdb", "trace", "profile", "cProfile", "pydoc", "site", "distutils", "setuptools",
    "pip", "ensurepip", "venv", "_io", "zipfile", "tarfile", "ftplib", "sysconfig", "_ctypes", "uuid_",
}
MODULE_DENY = {  # names refused from otherwise allowed modules (static: attr/from-import; run time: the proxies)
    "os": {"system", "popen", "execv", "execve", "execl", "execle", "execlp", "execlpe", "execvp", "execvpe",
           "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "fork",
           "forkpty", "kill", "killpg", "_exit", "abort", "startfile", "putenv", "unsetenv", "posix_spawn",
           "posix_spawnp", "setuid", "setgid", "seteuid", "setegid", "chroot", "fdopen", "pipe", "openpty",
           "register_at_fork", "add_dll_directory", "system_call"},
    "sys": {"modules", "meta_path", "path_hooks", "path_importer_cache", "settrace", "setprofile", "_getframe",
            "exit", "addaudithook", "setrecursionlimit", "breakpointhook", "excepthook", "displayhook", "stdin",
            "_current_frames", "set_asyncgen_hooks", "setswitchinterval", "remote_exec"},
    "io": {"open", "FileIO", "open_code"}, "codecs": {"open"},
    "operator": {"attrgetter", "methodcaller"},
    "numpy": {"save", "savez", "savez_compressed", "savetxt", "tofile", "memmap", "ctypeslib"},
    "logging": {"config"},
}
FILE_WRITE_FUNCS = {  # module -> {function: indices of path args that get written/deleted}
    "os": {"remove": (0,), "unlink": (0,), "rmdir": (0,), "removedirs": (0,), "rename": (0, 1), "renames": (0, 1),
           "replace": (0, 1), "mkdir": (0,), "makedirs": (0,), "truncate": (0,), "utime": (0,), "chmod": (0,),
           "chown": (0,), "link": (1,), "symlink": (1,), "lchmod": (0,), "mkfifo": (0,)},
    "shutil": {"rmtree": (0,), "move": (0, 1), "copy": (1,), "copy2": (1,), "copyfile": (1,), "copytree": (1,),
               "copymode": (1,), "copystat": (1,), "chown": (0,), "make_archive": (0,), "unpack_archive": (1,)},
}
KW_PATHS = {0: ("path", "src", "name", "base_name", "filename"), 1: ("dst", "extract_dir")}
# Path args that get READ by a copy, link or archive call: (position, keyword). A copy is how a script could take a
# file out of a credentials folder into temp and then open it there, so these sources get the same secret check as
# open(). make_archive takes its folder as root_dir (third positional argument).
FILE_READ_ARGS = {
    "os": {"link": ((0, "src"),), "symlink": ((0, "src"),)},
    "shutil": {"copy": ((0, "src"),), "copy2": ((0, "src"),), "copyfile": ((0, "src"),), "copytree": ((0, "src"),),
               "make_archive": ((2, "root_dir"),), "unpack_archive": ((0, "filename"),)},
}
SECRET_DIRS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.netrc", "~/.config/gh", "~/.docker", "~/.kube",
               "~/Library/Keychains", "~/.git-credentials", "~/.npmrc", "~/.pypirc")
WRITER_OP = re.compile(r"(export|save|write|bake|render_frame|snapshot)", re.I)
MUTATOR = re.compile(r"^(new|remove|clear|link|unlink|append|extend|insert|pop|add|move|rename|update_tag|"
                     r"keyframe_insert|keyframe_delete|select_set|hide_set|foreach_set|from_pydata|transform|"
                     r"rotate|translate|driver_add|driver_remove|user_clear|user_remap|make_local|frame_set|"
                     r"reload|pack|unpack|save|save_render|filepath_from_user|asset_mark|asset_clear|"
                     r"normal_update|calc_normals|validate|shade_smooth|shade_flat|resize|"
                     r"animation_data_create|animation_data_clear|discard|sort|swap|reverse|setdefault|"
                     r"update_from_editmode)$|_(add|remove|new|set|clear|create|insert|delete|ensure|"
                     r"assign|apply|link|unlink|reset|tag)$")
READ_OK_CALLS = {"to_mesh_clear", "evaluated_get", "path_resolve", "get", "keys", "values", "items", "find",
                 "copy_to", "update", "select_get", "hide_get", "visible_get", "is_property_set", "to_list"}
VALUE_METHODS = {"copy", "to_tuple", "normalized", "to_euler", "to_quaternion", "to_matrix", "inverted", "transposed",
                 "to_3x3", "to_4x4", "to_list", "decompose", "resized", "to_2d", "to_3d", "to_4d", "lerp", "slerp",
                 "cross", "dot", "length", "keys", "items", "values", "to_dict"}  # return plain values, not bpy data
BPY_ROOTS = {"bpy": "bpy", "C": "bpy.context", "D": "bpy.data"}


# ---------------------------------------------------------------- paths
def _real(p):
    return os.path.realpath(os.path.abspath(os.path.expanduser(p)))


def allowed_roots(project_dir):
    roots = [project_dir] if project_dir else []
    roots += [tempfile.gettempdir(), getattr(bpy.app, "tempdir", None), "/tmp", os.environ.get("TMPDIR")]
    out = []
    for r in roots:
        if r:
            rr = _real(r)
            if rr not in out and rr != os.sep:
                out.append(rr)
    return out


def resolve(p, project_dir, base=None):
    if isinstance(p, bytes):
        p = p.decode("utf-8", "replace")
    p = os.fspath(p)
    if p.startswith("//"):  # blend-relative
        p = os.path.join(project_dir or tempfile.gettempdir(), p[2:])
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(base or os.getcwd(), p)
    return os.path.realpath(p)


def path_ok(p, project_dir, base=None):
    try:
        rp = resolve(p, project_dir, base)
    except Exception:
        return False
    return any(rp == r or rp.startswith(r + os.sep) for r in allowed_roots(project_dir))


def _secret(p):
    try:
        rp = resolve(p, None)
    except Exception:
        return True
    dirs = [_real(d) for d in SECRET_DIRS]
    try:
        from . import link
        dirs.append(_real(link.state_dir()))
    except Exception:
        pass
    return any(rp == d or rp.startswith(d + os.sep) for d in dirs)


def project_dir_now():
    fp = bpy.data.filepath
    return os.path.dirname(os.path.abspath(fp)) if fp else None


# ---------------------------------------------------------------- the static check
def _chain(node, aliases):
    """`a.b.c` for an Attribute chain rooted at a Name (aliases mapped: C -> bpy.context) or at a literal
    getattr(x, "name"), else None."""
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        return ".".join([aliases.get(cur.id, cur.id)] + parts[::-1])
    if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name) and cur.func.id == "getattr" and \
            len(cur.args) >= 2 and _str(cur.args[1]) is not None:
        inner = _chain(cur.args[0], aliases)
        return ".".join([inner, cur.args[1].value] + parts[::-1]) if inner else None
    return None


def _root_name(node):
    """The Name at the bottom of an attribute/subscript/call chain (or None)."""
    cur = node
    while True:
        if isinstance(cur, ast.Attribute):
            cur = cur.value
        elif isinstance(cur, ast.Subscript):
            cur = cur.value
        elif isinstance(cur, ast.Call):
            cur = cur.func
        elif isinstance(cur, ast.Starred):
            cur = cur.value
        else:
            return cur.id if isinstance(cur, ast.Name) else None


def _segments(node):
    out, cur = [], node
    while True:
        if isinstance(cur, ast.Attribute):
            out.append(cur.attr)
            cur = cur.value
        elif isinstance(cur, (ast.Subscript, ast.Starred)):
            cur = cur.value
        elif isinstance(cur, ast.Call):
            cur = cur.func
        else:
            return out


def _str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def arg_tainted_any(call, chk):
    return any(_root_name(a) in chk.taint or _root_name(a) in BPY_ROOTS for a in call.args)


class _Check(ast.NodeVisitor):
    def __init__(self, mode, read_only, project_dir):
        self.mode, self.read_only, self.project_dir = mode, read_only, project_dir
        self.reasons = []
        self.aliases = dict(BPY_ROOTS)  # local name -> module / bpy path
        self.modules = {}  # local name -> real module name
        self.taint = set()  # names that hold bpy data (read_only)
        self.pref_taint = set()  # names that hold preferences

    def bad(self, node, msg):
        line = getattr(node, "lineno", None)
        r = f"line {line}: {msg}" if line else msg
        if r not in self.reasons and len(self.reasons) < 12:
            self.reasons.append(r)

    @property
    def guarded(self):
        return self.mode == "guarded"

    # ---- taint pre-pass (fixpoint over assignments and for-loops)
    def prepass(self, tree):
        def names(t):
            return [n.id for n in ast.walk(t) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]

        passthru = {"list", "sorted", "tuple", "reversed", "filter", "next", "iter", "enumerate", "zip", "max", "min"}

        def tainted(expr, pool):
            """Does the value hold Blender data (not a plain Python value computed from it)?"""
            if isinstance(expr, ast.Name):
                return expr.id in BPY_ROOTS or expr.id in pool or self.modules.get(expr.id) == "bpy"
            if isinstance(expr, (ast.Attribute, ast.Subscript, ast.Starred)):
                return tainted(expr.value, pool)
            if isinstance(expr, ast.Call):
                if isinstance(expr.func, ast.Name):
                    return expr.func.id in passthru and any(tainted(a, pool) for a in expr.args)
                return isinstance(expr.func, ast.Attribute) and expr.func.attr not in VALUE_METHODS and \
                    tainted(expr.func.value, pool)
            if isinstance(expr, ast.IfExp):
                return tainted(expr.body, pool) or tainted(expr.orelse, pool)
            if isinstance(expr, ast.BoolOp):
                return any(tainted(v, pool) for v in expr.values)
            if isinstance(expr, (ast.Tuple, ast.List)):
                return any(tainted(v, pool) for v in expr.elts)
            return False

        def has_pref(expr):
            if isinstance(expr, ast.Name):
                return expr.id in self.pref_taint
            if isinstance(expr, (ast.Attribute, ast.Subscript, ast.Call)):
                return "preferences" in _segments(expr) or _root_name(expr) in self.pref_taint or \
                    (isinstance(expr, ast.Call) and any(_str(a) == "preferences" for a in expr.args))
            return False

        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    local = a.asname or a.name.split(".")[0]
                    self.modules[local] = a.name if a.asname else a.name.split(".")[0]
                    if a.asname:
                        self.aliases[a.asname] = a.name
            elif isinstance(n, ast.ImportFrom) and n.module:
                for a in n.names:
                    full = f"{n.module}.{a.name}"
                    self.aliases[a.asname or a.name] = full
                    if n.module.split(".")[0] == "bpy":
                        self.taint.add(a.asname or a.name)
        for _ in range(6):
            before = (len(self.taint), len(self.pref_taint))
            for n in ast.walk(tree):
                pairs = []
                if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and n.value is not None:
                    tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                    pairs = [(t, n.value) for t in tgts]
                elif isinstance(n, (ast.For, ast.comprehension)):
                    pairs = [(n.target, n.iter)]
                elif isinstance(n, ast.withitem) and n.optional_vars is not None:
                    pairs = [(n.optional_vars, n.context_expr)]
                elif isinstance(n, ast.NamedExpr):
                    pairs = [(n.target, n.value)]
                for t, v in pairs:
                    if tainted(v, self.taint):
                        self.taint.update(names(t))
                    if has_pref(v):
                        self.pref_taint.update(names(t))
            if before == (len(self.taint), len(self.pref_taint)):
                break
        if self.mode == "guarded":  # a bpy namespace held in a value would hide later paths from the checks
            parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
            for n in ast.walk(tree):
                if not isinstance(n, (ast.Name, ast.Attribute)) or not isinstance(n.ctx, ast.Load):
                    continue
                par = parents.get(n)
                if isinstance(par, ast.Attribute) and par.value is n:
                    continue  # the start of a longer chain: checked there
                path = _chain(n, self.aliases)
                if path and (path == "bpy" or path in ("bpy.ops", "bpy.app", "bpy.utils", "bpy.props") or
                             re.fullmatch(r"bpy\.ops\.\w+", path)) and not (
                        isinstance(par, ast.Call) and isinstance(par.func, ast.Name) and par.func.id == "isinstance"):
                    self.bad(n, f"{path} may only start a dotted path (holding the namespace in a value hides "
                                f"what it reaches)")

    # ---- names
    def visit_Name(self, node):
        if self.guarded and isinstance(node.ctx, ast.Load):
            if node.id in FORBIDDEN_CALLS:
                self.bad(node, f"{node.id} is not allowed: {FORBIDDEN_CALLS[node.id]}")
            elif node.id.startswith("__") and node.id.endswith("__") and node.id != "__name__":
                self.bad(node, f"dunder name {node.id!r} is not allowed")
        if self.guarded and isinstance(node.ctx, ast.Store) and node.id in ("bpy", "C", "D"):
            self.bad(node, f"rebinding {node.id!r} hides bpy from the checks; use another name")

    # ---- imports
    def _import(self, node, module, names):
        root = module.split(".")[0]
        if root in BLOCKED_MODULES or module in BLOCKED_MODULES:
            self.bad(node, f"import of {module!r} is not allowed in guarded mode")
            return
        deny = MODULE_DENY.get(root, set())
        for nm in names:
            if nm == "*":
                self.bad(node, f"'from {module} import *' hides what enters the script")
            elif nm in deny or nm in BARE_ATTRS or (nm.startswith("__") and nm.endswith("__")):
                self.bad(node, f"importing {nm!r} from {module!r} is not allowed")

    def visit_Import(self, node):
        if self.guarded:
            for a in node.names:
                self._import(node, a.name, [])

    def visit_ImportFrom(self, node):
        if self.guarded:
            if node.level:
                self.bad(node, "relative imports are not allowed")
            else:
                self._import(node, node.module or "", [a.name for a in node.names])

    # ---- attributes
    def visit_Attribute(self, node):
        attr = node.attr
        if self.guarded:
            if attr.startswith("__") and attr.endswith("__") and attr not in DUNDER_OK:
                self.bad(node, f"attribute {attr!r} is an interpreter escape route")
            elif attr in ESCAPE_ATTRS:
                self.bad(node, f"attribute {attr!r} is an interpreter escape route")
            elif attr in BARE_ATTRS:
                self.bad(node, f"{attr!r} is not allowed: {BARE_ATTRS[attr]}")
            segs = _segments(node)[::-1]
            for a, b in zip(segs, segs[1:]):
                if a == "ops" and b in ("script", "text", "console", "extensions", "preferences"):
                    self.bad(node, f"bpy.ops.{b}.* is not allowed (runs code or installs add-ons)")
            if isinstance(node.ctx, (ast.Store, ast.Del)) and attr in ASSIGN_ATTRS:
                self.bad(node, f"setting {attr!r} is not allowed: {ASSIGN_ATTRS[attr]}")
            path = _chain(node, self.aliases)
            if path:
                for prefix, why in FORBIDDEN_PATHS:
                    if path == prefix or path.startswith(prefix + "."):
                        self.bad(node, f"{path} is not allowed: {why}")
                        break
                root = path.split(".")[0]
                mod = self.modules.get(root, root)
                rest = path.split(".")[1:]
                if rest and rest[0] in MODULE_DENY.get(mod, ()):
                    self.bad(node, f"{mod}.{rest[0]} is not allowed in guarded mode")
                if isinstance(node.ctx, ast.Store) and path.startswith("bpy.types."):
                    self.bad(node, f"assigning {path} registers a property on a Blender type")
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._store(node)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._store(node)
        self.generic_visit(node)

    def _store(self, target):
        segs = _segments(target)
        root = _root_name(target)
        if self.guarded and ("preferences" in segs or root in self.pref_taint):
            self.bad(target, "writing Blender preferences is not allowed (also the add-on's own permissions)")
        if self.read_only and (root in BPY_ROOTS or root in self.taint or self.modules.get(root) == "bpy"):
            self.bad(target, "read_only: this assignment changes Blender data")
        if self.guarded and isinstance(target, ast.Attribute) and target.attr in ("filepath", "filepath_raw",
                                                                                  "directory"):
            # literal targets are checked here; computed ones at run time (render output) or not at all
            pass

    def visit_Assign(self, node):
        if self.guarded:
            for t in node.targets:
                if isinstance(t, ast.Attribute):
                    if t.attr == "expression":
                        s = _str(node.value)
                        if s is None or re.search(r"__|import|eval|exec|open|getattr|lambda|compile", s):
                            self.bad(node, "driver expressions must be a plain literal formula "
                                           "(no names like __, import, eval, open)")
                    if t.attr in ("filepath", "filepath_raw", "directory") and _str(node.value) is not None:
                        if not path_ok(_str(node.value), self.project_dir, self.project_dir):
                            self.bad(node, f"{t.attr} {_str(node.value)!r} is outside the blend's folder and temp")
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self.generic_visit(node)

    # ---- calls
    def visit_Call(self, node):
        f = node.func
        fname = f.id if isinstance(f, ast.Name) else None
        path = _chain(f, self.aliases) if isinstance(f, ast.Attribute) else (self.aliases.get(fname) or fname)
        if self.guarded:
            for kw in node.keywords:
                if kw.arg == "use_scripts":
                    self.bad(node, "use_scripts= lets a loaded .blend run its embedded scripts")
            if fname in ("getattr", "setattr", "delattr", "hasattr") and len(node.args) >= 2:
                s = _str(node.args[1])
                if s is not None:
                    if (s.startswith("__") and s.endswith("__") and s not in DUNDER_OK) or s in ESCAPE_ATTRS \
                            or s in BARE_ATTRS:
                        self.bad(node, f"{fname}(..., {s!r}) reaches a blocked attribute")
                    if fname in ("setattr", "delattr") and s in ASSIGN_ATTRS:
                        self.bad(node, f"{fname}(..., {s!r}): {ASSIGN_ATTRS[s]}")
                if fname in ("setattr", "delattr") and (
                        "preferences" in _segments(node.args[0]) or _root_name(node.args[0]) in self.pref_taint):
                    self.bad(node, "writing Blender preferences is not allowed")
            if fname == "open" and node.args:
                p = _str(node.args[0])
                mode = _str(node.args[1]) if len(node.args) > 1 else next(
                    (_str(k.value) for k in node.keywords if k.arg == "mode"), "r")
                if p is not None and mode and any(c in mode for c in "wax+") and not path_ok(p, self.project_dir):
                    self.bad(node, f"open({p!r}, {mode!r}) writes outside the blend's folder and temp")
                if p is not None and _secret(p):
                    self.bad(node, f"open({p!r}) reads a credentials folder")
            if isinstance(f, ast.Attribute) and isinstance(f.attr, str) and f.attr == "format" and \
                    isinstance(f.value, ast.Constant) and isinstance(f.value.value, str) and \
                    re.search(r"\{[^}]*(\.|\[)", f.value.value) and "__" in f.value.value:
                self.bad(node, "format strings that reach dunder attributes are not allowed")
            if path:
                parts = path.split(".")
                mod = self.modules.get(parts[0], parts[0])
                fn = parts[-1] if len(parts) == 2 else None
                if fn and mod in FILE_WRITE_FUNCS and fn in FILE_WRITE_FUNCS[mod]:
                    for i in FILE_WRITE_FUNCS[mod][fn]:
                        p = _str(node.args[i]) if len(node.args) > i else None
                        if p is not None and not path_ok(p, self.project_dir):
                            self.bad(node, f"{mod}.{fn} on {p!r}: outside the blend's folder and temp")
                if fn and fn in FILE_READ_ARGS.get(mod, {}):
                    for i, kw in FILE_READ_ARGS[mod][fn]:
                        arg = node.args[i] if len(node.args) > i else next((k.value for k in node.keywords
                                                                            if k.arg == kw), None)
                        p = _str(arg) if arg is not None else None
                        if p is not None and _secret(p):
                            self.bad(node, f"{mod}.{fn} reads {p!r}, a credentials folder")
                if path.startswith("bpy.ops.") and WRITER_OP.search(path[8:]):
                    for k in node.keywords:
                        p = _str(k.value)
                        if k.arg in ("filepath", "directory", "filename") and p is not None and \
                                not path_ok(p, self.project_dir, self.project_dir):
                            self.bad(node, f"{path} writes {p!r}: outside the blend's folder and temp")
            if isinstance(f, ast.Attribute) and f.attr in ("save", "save_render") and node.keywords:
                for k in node.keywords:
                    p = _str(k.value)
                    if k.arg == "filepath" and p is not None and not path_ok(p, self.project_dir, self.project_dir):
                        self.bad(node, f".{f.attr}(filepath={p!r}) is outside the blend's folder and temp")
        if self.read_only:
            if path and path.startswith("bpy.ops."):
                self.bad(node, f"read_only: {path}() is an operator (operators change Blender)")
            elif isinstance(f, ast.Attribute) and f.attr not in READ_OK_CALLS and MUTATOR.search(f.attr):
                root = _root_name(f)
                if root in BPY_ROOTS or root in self.taint or self.modules.get(root) == "bpy":
                    self.bad(node, f"read_only: .{f.attr}() changes Blender data")
            elif isinstance(f, ast.Attribute) and f.attr == "to_mesh" and arg_tainted_any(node, self):
                self.bad(node, "read_only: bmesh.to_mesh() writes into a Blender mesh")
            elif fname in ("setattr", "delattr") and node.args and (
                    _root_name(node.args[0]) in BPY_ROOTS or _root_name(node.args[0]) in self.taint):
                self.bad(node, f"read_only: {fname}() on Blender data")
        self.generic_visit(node)


def check(code, mode=DEFAULT_MODE, read_only=False, project_dir=None):
    """-> (ok, reasons). Static check of the agent's Python for one exec mode (off | guarded | full)."""
    if mode not in MODES:
        raise ValueError(f"unknown exec mode {mode!r} (one of {list(MODES)})")
    if mode == "off":
        return False, ["Python is off in this Blender (ImagineArt > Permissions > Run Python mode)"]
    if not isinstance(code, str):
        return False, ["code must be a string"]
    if len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return False, [f"script is over {MAX_CODE_BYTES} bytes"]
    if "\x00" in code:
        return False, ["script contains a NUL byte"]
    try:
        tree = ast.parse(code, "<agent>", "exec")
    except SyntaxError as e:
        return False, [f"line {e.lineno}: syntax error: {e.msg}"]
    except (ValueError, MemoryError, RecursionError) as e:
        return False, [f"unparseable script: {type(e).__name__}"]
    if mode == "full" and not read_only:
        return True, []
    count, stack = 0, [(tree, 0)]
    while stack:
        n, d = stack.pop()
        count += 1
        if count > MAX_AST_NODES:
            return False, [f"script has over {MAX_AST_NODES} syntax nodes"]
        if d > MAX_DEPTH:
            return False, [f"line {getattr(n, 'lineno', '?')}: script nests deeper than {MAX_DEPTH}"]
        stack.extend((c, d + 1) for c in ast.iter_child_nodes(n))
    c = _Check(mode, read_only, project_dir)
    c.prepass(tree)
    c.visit(tree)
    return (not c.reasons), c.reasons


# ---------------------------------------------------------------- the run-time layer (guarded)
class _Refused(PermissionError):
    pass


def _deny_attr(name, obj=None):
    if not isinstance(name, str):
        raise TypeError("attribute name must be a string")
    if (name.startswith("__") and name.endswith("__") and name not in DUNDER_OK) or name in ESCAPE_ATTRS or \
            name in BARE_ATTRS:
        return True
    if isinstance(obj, types.ModuleType):
        mod = getattr(obj, "__name__", "").split(".")[0]
        if name in MODULE_DENY.get(mod, ()) or name in ("open", "fdopen", "FileIO"):
            return True
    return False


class _Proxy(types.ModuleType):
    """A module stand-in: allowed names pass through, file writers check their paths, denied names are missing."""

    def __init__(self, real, deny, wrap):
        super().__init__(real.__name__)
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_deny", deny)
        object.__setattr__(self, "_wrap", wrap)

    def __getattr__(self, name):
        if name in self._deny or (name.startswith("__") and name.endswith("__") and name != "__name__"):
            raise AttributeError(f"{self._real.__name__}.{name} is not available in guarded mode")
        if name in self._wrap:
            return self._wrap[name]
        return getattr(self._real, name)

    def __setattr__(self, name, value):
        raise _Refused(f"guarded mode: can't set {self._real.__name__}.{name}")

    def __dir__(self):
        return [n for n in dir(self._real) if n not in self._deny and not n.startswith("__")]


def _runtime(project_dir):
    """The restricted builtins table for one guarded run."""
    def checked(mod, fn, real, idx):
        reads = FILE_READ_ARGS.get(mod, {}).get(fn, ())

        def w(*a, **k):
            for i in idx:
                p = a[i] if len(a) > i else next((k[n] for n in KW_PATHS[i] if n in k), None)
                if p is not None and not isinstance(p, int) and not path_ok(p, project_dir):
                    raise _Refused(f"guarded mode: {mod}.{fn} on {os.fspath(p)!r} is outside the blend's folder "
                                   f"and temp ({', '.join(allowed_roots(project_dir))})")
            for i, kw in reads:  # the source of a copy, link or archive is read like open() reads
                p = a[i] if len(a) > i else k.get(kw)
                if p is not None and not isinstance(p, int) and _secret(p):
                    raise _Refused(f"guarded mode: {mod}.{fn} reads {os.fspath(p)!r}, a credentials folder")
            return real(*a, **k)
        w.__name__ = fn
        return w

    def os_open(path, flags, *a, **k):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND) and not path_ok(path, project_dir):
            raise _Refused(f"guarded mode: os.open for writing {path!r} is outside the blend's folder and temp")
        if _secret(path):
            raise _Refused(f"guarded mode: {path!r} is in a credentials folder")
        return os.open(path, flags, *a, **k)

    os_wrap = {fn: checked("os", fn, getattr(os, fn), idx) for fn, idx in FILE_WRITE_FUNCS["os"].items()
               if hasattr(os, fn)}
    os_wrap["open"] = os_open
    os_wrap["environ"] = dict(os.environ)
    sh_wrap = {fn: checked("shutil", fn, getattr(_shutil, fn), idx) for fn, idx in FILE_WRITE_FUNCS["shutil"].items()
               if hasattr(_shutil, fn)}
    proxies = {"os": _Proxy(os, MODULE_DENY["os"] - {"open"}, os_wrap),
               "shutil": _Proxy(_shutil, set(), sh_wrap),
               "sys": _Proxy(_sys, MODULE_DENY["sys"], {})}
    proxies["os"]._wrap["path"] = os.path

    real_import = builtins.__import__

    def g_import(name, globals=None, locals=None, fromlist=(), level=0):
        root = name.split(".")[0]
        if level or root in BLOCKED_MODULES or name in BLOCKED_MODULES:
            raise ImportError(f"guarded mode: import of {name!r} is not allowed")
        for nm in fromlist or ():
            if nm in MODULE_DENY.get(root, ()) or nm in BARE_ATTRS:
                raise ImportError(f"guarded mode: {nm!r} from {name!r} is not allowed")
        if root in proxies and (name == root or not fromlist):
            return proxies[root]  # os.path and other submodules imported by name are the real (read-only) ones
        mod = real_import(name, globals, locals, fromlist, level)
        return mod

    def g_open(file, mode="r", *a, **k):
        if isinstance(file, int):
            raise _Refused("guarded mode: open() on a file descriptor is not allowed")
        if any(c in mode for c in "wax+") and not path_ok(file, project_dir):
            raise _Refused(f"guarded mode: writing {os.fspath(file)!r} is outside the blend's folder and temp "
                           f"({', '.join(allowed_roots(project_dir))})")
        if _secret(file):
            raise _Refused(f"guarded mode: {os.fspath(file)!r} is in a credentials folder")
        return io.open(file, mode, *a, **k)

    def g_getattr(obj, name, *default):
        if _deny_attr(name, obj):
            raise _Refused(f"guarded mode: attribute {name!r} is not allowed")
        return getattr(obj, name, *default)

    def g_hasattr(obj, name):
        return False if _deny_attr(name, obj) else hasattr(obj, name)

    def _pref_obj(obj):
        n = type(obj).__name__
        return n.startswith("Preferences") or isinstance(obj, getattr(bpy.types, "AddonPreferences", ()))

    def g_setattr(obj, name, value):
        if _deny_attr(name, obj) or name in ASSIGN_ATTRS:
            raise _Refused(f"guarded mode: setting {name!r} is not allowed")
        if _pref_obj(obj):
            raise _Refused("guarded mode: writing Blender preferences is not allowed")
        return setattr(obj, name, value)

    def g_delattr(obj, name):
        if _deny_attr(name, obj) or _pref_obj(obj):
            raise _Refused(f"guarded mode: deleting {name!r} is not allowed")
        return delattr(obj, name)

    table = {k: v for k, v in builtins.__dict__.items() if k not in FORBIDDEN_CALLS and k not in
             ("open", "getattr", "setattr", "delattr", "hasattr", "memoryview", "copyright", "credits", "license")}
    table.update(__import__=g_import, open=g_open, getattr=g_getattr, setattr=g_setattr, delattr=g_delattr,
                 hasattr=g_hasattr)
    return table


# ---------------------------------------------------------------- the exec command
def _pref_mode():
    try:
        from . import link
        p = link.prefs()
        if getattr(p, "exec_policy", "allow") == "deny":
            return "off"
        m = getattr(p, "exec_mode", DEFAULT_MODE)
        return m if m in MODES else DEFAULT_MODE
    except Exception:
        return DEFAULT_MODE


def _watch():
    """Settings a guarded script may not change: the add-on's permissions and every scene's render output."""
    w = {}
    try:
        from . import link
        p = link.prefs()
        for k in ("exec_policy", "exec_mode", "spend_policy", "agent_enabled"):
            if hasattr(p, k):
                w[("pref", k)] = getattr(p, k)
    except Exception:
        pass
    try:
        pr = bpy.context.preferences
        w[("bpref", "use_scripts_auto_execute")] = pr.filepaths.use_scripts_auto_execute
        w[("bpref", "script_directories")] = len(pr.filepaths.script_directories)
    except Exception:
        pass
    for s in bpy.data.scenes:
        w[("render", s.name)] = s.render.filepath
    return w


def _restore(before, project_dir):
    notes = []
    after = _watch()
    try:
        from . import link
        p = link.prefs()
    except Exception:
        p = None
    for key, old in before.items():
        new = after.get(key)
        kind, name = key
        if kind == "render":
            s = bpy.data.scenes.get(name)
            if s and new != old and new and not path_ok(new, project_dir, project_dir):
                s.render.filepath = old
                notes.append(f"render output {new!r} was outside the blend's folder and temp: put back to {old!r}")
        elif new != old:
            if kind == "pref" and p is not None:
                try:
                    setattr(p, name, old)
                except Exception:
                    pass
            elif kind == "bpref" and name == "use_scripts_auto_execute":
                bpy.context.preferences.filepaths.use_scripts_auto_execute = old
            notes.append(f"the script changed the protected setting {name!r}: put back")
    return notes


def _strictest(a, b):
    return min(a, b, key=MODES.index)  # off < guarded < full


def guarded_exec(args):
    """args: {code, read_only?: bool, mode?: "off"|"guarded"|"full" (may only be stricter than the Blender setting)}.
    The last expression's value is returned, with stdout/stderr, the mode it ran in and (read_only) the check."""
    code = args.get("code", "")
    read_only = bool(args.get("read_only"))
    mode = _pref_mode()
    if args.get("mode"):
        if args["mode"] not in MODES:
            raise ValueError(f"unknown mode {args['mode']!r} (one of {list(MODES)})")
        mode = _strictest(mode, args["mode"])
    pdir = project_dir_now()
    ok, reasons = check(code, mode, read_only, pdir)
    if not ok:
        raise PermissionError(f"refused ({mode}{', read_only' if read_only else ''}): " + "; ".join(reasons) +
                              (" | file writes are allowed under: " + ", ".join(allowed_roots(pdir))
                               if mode == "guarded" else ""))
    from . import batch
    snap = batch.snapshot() if read_only else None
    watch = _watch() if mode == "guarded" else None
    if read_only:
        batch.undo_push("ImagineArt agent: read-only exec")
    ns = {"bpy": bpy, "C": bpy.context, "D": bpy.data, "__name__": "__iab__"}
    if mode == "guarded":
        ns["__builtins__"] = _runtime(pdir)
    tree = ast.parse(code, "<agent>", "exec")
    last = ast.Expression(tree.body.pop().value) if tree.body and isinstance(tree.body[-1], ast.Expr) else None
    out, err = io.StringIO(), io.StringIO()
    result, error = None, None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            exec(compile(tree, "<agent>", "exec"), ns)
            if last is not None:
                result = eval(compile(last, "<agent>", "eval"), ns)
        except (SystemExit, KeyboardInterrupt) as e:  # never let a script stop Blender
            error = RuntimeError(f"the script tried to stop Blender ({type(e).__name__}); refused")
        except Exception as e:  # noqa: BLE001
            error = e
    notes = _restore(watch, pdir) if watch is not None else []
    changed = None
    if read_only:
        d = batch.diff(snap, batch.snapshot())
        if batch.diff_empty(d):
            changed = None
        else:
            changed = d
            rb = batch.rollback(snap)
            raise PermissionError(f"read_only: the script changed the scene ({batch.diff_text(d)}); "
                                  f"rolled back by {rb['method']}{'' if rb['complete'] else ' (partly)'}")
    if error is not None:
        raise error
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    res = {"result": result, "stdout": out.getvalue()[-20000:], "stderr": err.getvalue()[-20000:], "mode": mode}
    if read_only:
        res["read_only"] = True
    if notes:
        res["put_back"] = notes
    return res


def check_command(args):
    """args: {code, read_only?, mode?}: dry-run the safety check without running anything."""
    mode = _pref_mode()
    if args.get("mode"):
        mode = _strictest(mode, args["mode"])
    pdir = project_dir_now()
    ok, reasons = check(args.get("code", ""), mode, bool(args.get("read_only")), pdir)
    return {"ok": ok, "mode": mode, "reasons": reasons,
            "writes_allowed_under": allowed_roots(pdir) if mode == "guarded" else "anywhere"}


# ---------------------------------------------------------------- api_lookup
_INDEX = {}


def _build_index():
    if _INDEX:
        return _INDEX
    entries = []
    structs = {}
    for cname in dir(bpy.types):
        cls = getattr(bpy.types, cname, None)
        rna = getattr(cls, "bl_rna", None)
        if rna is None:
            continue
        structs[rna.identifier] = rna
        base = rna.base
        base_props = set(base.properties.keys()) if base else set()
        base_funcs = set(base.functions.keys()) if base else set()
        for p in rna.properties:
            if p.identifier == "rna_type" or p.identifier in base_props:
                continue
            e = {"struct": rna.identifier, "name": p.identifier, "type": p.type, "readonly": p.is_readonly,
                 "description": (p.description or "")[:140]}
            if p.type == "ENUM":
                items = [i.identifier for i in p.enum_items]
                if items:
                    e["enum"] = items[:40]
            elif p.type == "POINTER" or p.type == "COLLECTION":
                ft = getattr(p, "fixed_type", None)
                if ft is not None:
                    e["of"] = ft.identifier
            elif p.type in ("FLOAT", "INT") and getattr(p, "array_length", 0):
                e["array"] = p.array_length
            entries.append(e)
        for f in rna.functions:
            if f.identifier in base_funcs:
                continue
            entries.append({"struct": rna.identifier, "name": f.identifier, "type": "FUNCTION",
                            "description": (f.description or "")[:140],
                            "params": [q.identifier for q in f.parameters][:12]})
    for sub in dir(bpy.ops):
        if sub.startswith("_"):
            continue
        try:
            for op in dir(getattr(bpy.ops, sub)):
                if not op.startswith("_"):
                    entries.append({"struct": "bpy.ops", "name": op, "type": "OPERATOR", "op": f"{sub}.{op}"})
        except Exception:
            pass
    # where each struct is usually reached: a breadth-first walk from the common roots
    paths = {}
    queue = [("bpy.context.scene", "Scene"), ("bpy.context.object", "Object"), ("bpy.data", "BlendData"),
             ("bpy.context.preferences", "Preferences"), ("bpy.context.view_layer", "ViewLayer"),
             ("bpy.context.scene.world", "World"), ("bpy.context.object.data", "Mesh"),
             ("bpy.data.lights[...]", "Light"), ("bpy.data.cameras[...]", "Camera")]
    for p, s in queue:
        paths.setdefault(s, p)
    i = 0
    while i < len(queue) and i < 5000:
        path, sname = queue[i]
        i += 1
        rna = structs.get(sname)
        if rna is None or path.count(".") + path.count("[") > 6:
            continue
        for p in rna.properties:
            if p.type not in ("POINTER", "COLLECTION") or p.identifier in ("rna_type", "original", "id_data"):
                continue
            ft = getattr(p, "fixed_type", None)
            if ft is None:
                continue
            np = f"{path}.{p.identifier}" + ("[...]" if p.type == "COLLECTION" else "")
            if ft.identifier not in paths:
                paths[ft.identifier] = np
                queue.append((np, ft.identifier))
    for e in entries:
        if e["type"] == "OPERATOR":
            e["path"] = f"bpy.ops.{e.pop('op')}"
        elif e["struct"] in paths:
            e["path"] = f"{paths[e['struct']]}.{e['name']}"
    _INDEX["entries"] = entries
    _INDEX["structs"] = sorted(structs)
    return _INDEX


def api_lookup(args):
    """args: {query, struct?: "SceneEEVEE", kind?: "property"|"function"|"operator", limit?: 20}.
    Searches the live bpy RNA (every bpy.types.* property and function, every bpy.ops operator) of THIS Blender,
    so an agent can check a name exists before using it. `query` may be "use_motion_blur", "Type.name" or words."""
    q = str(args.get("query", "")).strip()
    if not q:
        raise ValueError("query is empty: give a property, function or operator name (or words from one)")
    idx = _build_index()
    limit = max(1, min(int(args.get("limit", 20)), 100))
    want_struct = args.get("struct")
    kind = args.get("kind")
    if "." in q and not q.startswith("bpy."):
        want_struct, q = q.rsplit(".", 1)[0].split(".")[-1], q.rsplit(".", 1)[1]
    elif q.startswith("bpy."):
        q = q.rsplit(".", 1)[-1]
    ql = q.lower()
    words = [w for w in re.split(r"[\s_]+", ql) if w]
    scored = []
    for e in idx["entries"]:
        if kind == "property" and e["type"] in ("FUNCTION", "OPERATOR"):
            continue
        if kind == "function" and e["type"] != "FUNCTION":
            continue
        if kind == "operator" and e["type"] != "OPERATOR":
            continue
        if want_struct and want_struct.lower() not in (e["struct"].lower(), e.get("path", "").lower()) and \
                want_struct.lower() not in e.get("path", "").lower().split("."):
            if want_struct.lower() != e["struct"].lower():
                continue
        n = e["name"].lower()
        s = 0
        if n == ql:
            s = 100
        elif n.startswith(ql):
            s = 60
        elif ql in n:
            s = 45
        elif words and all(w in n for w in words):
            s = 30
        elif words and len(ql) > 3 and all(w in (e.get("description", "").lower() + " " + n) for w in words):
            s = 10
        if s:
            scored.append((-s, len(e.get("path", "~" * 99)), e["struct"], e["name"], e))
    scored.sort(key=lambda t: t[:4])
    out = []
    for *_, e in scored[:limit]:
        r = {"where": f"{e['struct']}.{e['name']}" if e["type"] != "OPERATOR" else e["path"], "type": e["type"]}
        for k in ("path", "readonly", "enum", "of", "array", "params", "description"):
            if k in e and not (k == "path" and e["type"] == "OPERATOR"):
                r[k] = e[k]
        out.append(r)
    res = {"query": args.get("query"), "blender": bpy.app.version_string, "count": len(scored), "matches": out}
    if not out:
        names = sorted({e["name"] for e in idx["entries"]})
        res["did_you_mean"] = difflib.get_close_matches(q, names, n=8, cutoff=0.6)
        if want_struct and want_struct not in idx["structs"]:
            res["structs_like"] = difflib.get_close_matches(want_struct, idx["structs"], n=5)
    return res


COMMANDS = {
    "exec": (guarded_exec, "code"),        # replaces commands.run_python when this module is merged (STAGING)
    "exec_check": (check_command, "read"),
    "api_lookup": (api_lookup, "read"),
}
