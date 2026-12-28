# SPDX-License-Identifier: GPL-3.0-or-later
"""Music timing and the multi-shot timeline: beat markers from the scene's music (beats), a cut list of cine.shot
cameras bound to timeline markers (sequence), a storyboard sheet of it (shot_sheet) and pulses on the beat
(on_beats). Commands follow commands.py: fn(args) -> short JSON-able dict, friendly errors, idempotent re-runs.

Audio is decoded with Blender's `aud` module (mp3 / wav / ogg / flac, whatever the scene's sound strips play),
falling back to the `wave` module for WAV. Tempo: spectral-flux onset strength, autocorrelation with a tempo prior;
beats: dynamic programming (Ellis 2007). numpy only. Blender 5.x: slotted actions (no Action.fcurves).

Importable standalone by file path (it then loads cine.py from the same folder).
"""
import difflib
import importlib
import importlib.util
import json
import math
import os
import sys
import time

import bpy
import numpy as np

try:
    from bpy_extras import anim_utils as _anim
except Exception:  # pragma: no cover
    _anim = None

BEAT_PREFIX = "IA Beat "
BAR_PREFIX = "IA Bar "
CUT_PREFIX = "IA Cut "
SEQ_PREFIX = "IA Seq "
BEATS_KEY = "ia_beats"
SEQ_KEY = "ia_sequence"
PULSE_KEY = "ia_on_beats"
SR = 11025          # analysis sample rate
NFFT = 512
HOP = 128           # 86.1 onset frames per second
LATENCY_S = 0.0     # measured on click tracks (see test_timeline.py); onsets are refined to the envelope peak
BPM_MIN, BPM_MAX = 50.0, 220.0
PROPS = ("scale", "location", "rotation_euler", "emission")


# ---------------- helpers ----------------
def _cine():
    """cine.py from the package, or loaded by file path next to this file (standalone tests)."""
    if __package__:
        try:
            return importlib.import_module(f"{__package__}.cine")
        except ImportError:
            pass
    mod = sys.modules.get("cine") or sys.modules.get("_ia_cine_standalone")
    if mod is not None and hasattr(mod, "shot"):
        return mod
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cine.py")
    spec = importlib.util.spec_from_file_location("_ia_cine_standalone", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules["_ia_cine_standalone"] = mod
    return mod


def _fps(sc):
    return sc.render.fps / sc.render.fps_base


def _strips(sc):
    se = sc.sequence_editor
    if se is None:
        return []
    allst = getattr(se, "strips_all", None)
    if allst is None:
        allst = getattr(se, "sequences_all", [])
    return list(allst)


def _sound_strips(sc):
    return [s for s in _strips(sc) if s.type == 'SOUND']


def _strip_path(st):
    snd = getattr(st, "sound", None)
    return bpy.path.abspath(snd.filepath) if snd is not None and snd.filepath else ""


def _markers(prefixes):
    sc = bpy.context.scene
    for m in [m for m in sc.timeline_markers if m.name.startswith(prefixes)]:
        sc.timeline_markers.remove(m)


def _obj(name):
    o = bpy.data.objects.get(name) if isinstance(name, str) else None
    if o is None:
        keys = list(bpy.data.objects.keys())
        near = [n for n in keys if str(name).lower() in n.lower()][:5]
        near += [n for n in difflib.get_close_matches(str(name), keys, n=3) if n not in near]
        raise KeyError(f"no object named {name!r}" + (f" (did you mean {near[:5]}?)" if near else ""))
    return o


# ---------------- audio ----------------
def _decode(path):
    """-> mono float32 samples at SR."""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no audio file at {path}")
    try:
        import aud
        s = aud.Sound(path).rechannel(1)
        try:
            s = s.resample(SR, True)
        except TypeError:
            s = s.resample(SR, False)
        y = np.asarray(s.data(), dtype=np.float32).reshape(-1)
        if y.size:
            return y
    except Exception:
        pass
    import wave
    try:
        with wave.open(path, "rb") as w:
            ch, sw, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            raw = w.readframes(n)
    except Exception as e:
        raise RuntimeError(f"could not decode {os.path.basename(path)} (Blender's aud and the wave module both "
                           f"failed: {e})")
    if sw == 3:
        b = np.frombuffer(raw, np.uint8).reshape(-1, 3)
        x = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
        x = np.where(x >= 1 << 23, x - (1 << 24), x).astype(np.float32) / (1 << 23)
    else:
        dt = {1: np.uint8, 2: np.int16, 4: np.int32}[sw]
        x = np.frombuffer(raw, dt).astype(np.float32)
        x = (x - 128) / 128 if sw == 1 else x / float(np.iinfo(dt).max)
    x = x.reshape(-1, ch).mean(axis=1)
    if rate != SR:
        t = np.arange(int(len(x) * SR / rate)) * (rate / SR)
        x = np.interp(t, np.arange(len(x)), x).astype(np.float32)
    return x


def _onset(y):
    """Spectral-flux onset strength, one value per HOP (frame t is centred on sample t * HOP)."""
    y = np.concatenate([np.zeros(NFFT // 2, np.float32), y, np.zeros(NFFT // 2, np.float32)])
    n = max(1, 1 + (len(y) - NFFT) // HOP)
    win = np.hanning(NFFT).astype(np.float32)
    idx = np.arange(NFFT)[None, :]
    out = np.zeros(n, np.float32)
    prev = None
    for a in range(0, n, 2048):   # chunked: a 3-minute song stays small in memory
        b = min(n, a + 2048)
        fr = y[(np.arange(a, b) * HOP)[:, None] + idx] * win
        mag = np.log1p(1000.0 * np.abs(np.fft.rfft(fr, axis=1)))
        stack = mag if prev is None else np.vstack([prev[None, :], mag])
        d = np.maximum(0.0, np.diff(stack, axis=0)).sum(axis=1)
        out[b - len(d):b] = d   # frame 0 has no predecessor and stays 0
        prev = mag[-1]
    return out


def _smooth(x, sigma):
    r = max(1, int(3 * sigma))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / max(sigma, 1e-3)) ** 2)
    return np.convolve(x, k / k.sum(), mode="same")


def _tempo(o, fr):
    """-> (bpm, confidence 0..1)."""
    x = _smooth(o, 1.0)
    x = x - x.mean()
    n = len(x)
    f = np.fft.rfft(x, 2 * n)
    ac = np.fft.irfft(f * np.conj(f))[:n]
    if ac[0] <= 0:
        return None, 0.0
    ac = ac / ac[0]
    lags = np.arange(n)
    bpms = np.arange(BPM_MIN, BPM_MAX + 0.01, 0.05)
    L = 60.0 * fr / bpms

    def at(lag):
        return np.where(lag < n - 1, np.interp(lag, lags, ac), 0.0)
    raw = at(L)
    score = raw + 0.5 * at(2 * L)
    prior = np.exp(-0.5 * (np.log2(bpms / 120.0) / 1.0) ** 2)
    i = int(np.argmax(score * prior))
    return float(bpms[i]), float(max(0.0, min(1.0, raw[i])))


def _track(o, fr, bpm, tightness=100.0):
    """Beat frames (onset-frame indices) by dynamic programming."""
    period = 60.0 * fr / bpm
    on = o / (o.std() + 1e-9)
    local = _smooth(on, period / 32.0)
    n = len(local)
    window = np.arange(-int(round(2 * period)), -int(round(period / 2)) + 1)
    txwt = -tightness * np.log(-window / period) ** 2
    cum = local.copy()
    back = -np.ones(n, dtype=np.int64)
    for i in range(n):
        idx = i + window
        ok = idx >= 0
        if not ok.any():
            continue
        cand = cum[idx[ok]] + txwt[ok]
        k = int(np.argmax(cand))
        if cand[k] > 0:
            cum[i] = local[i] + cand[k]
            back[i] = idx[ok][k]
    peaks = [i for i in range(1, n - 1) if cum[i] >= cum[i - 1] and cum[i] > cum[i + 1]]
    if not peaks:
        return np.array([], dtype=np.int64)
    thr = 0.5 * np.median(cum[peaks])
    last = max(i for i in peaks if cum[i] >= thr)
    beats = [last]
    while back[beats[-1]] >= 0:
        beats.append(int(back[beats[-1]]))
    beats = np.array(beats[::-1], dtype=np.int64)
    # drop weak beats at either end (silence before / after the music)
    s = local[beats]
    keep = s >= 0.5 * np.sqrt(np.mean(s ** 2))
    if keep.any():
        a = int(np.argmax(keep))
        b = len(keep) - int(np.argmax(keep[::-1]))
        beats = beats[a:b]
    # snap each beat to the onset peak within +-8% of a period (the DP grid can sit a frame early or late)
    r = max(1, int(round(0.08 * period)))
    sm = _smooth(on, 0.7)
    beats = np.array([max(0, b - r) + int(np.argmax(sm[max(0, b - r):b + r + 1])) for b in beats])
    return beats


def analyse(path, bpm=None):
    """-> dict(times=[s], bpm, confidence, downbeat_phase, duration). Times are in seconds from the file start."""
    y = _decode(path)
    if y.size < SR // 2:
        raise ValueError(f"{os.path.basename(path)} is too short to find a tempo (under half a second)")
    fr = SR / HOP
    o = _onset(y)
    est, conf = _tempo(o, fr)
    fixed = bool(bpm)
    if bpm:
        bpm = float(bpm)
        if not 20 <= bpm <= 400:
            raise ValueError("bpm must be 20 to 400")
    elif est is None:
        raise ValueError(f"{os.path.basename(path)} is silent: no tempo to find")
    else:
        bpm = est
    beats = _track(o, fr, bpm)
    times = beats * HOP / SR - LATENCY_S
    # refine bpm from the beats found (median spacing), unless the caller fixed it
    if len(times) >= 4 and est is not None and not fixed:
        med = float(np.median(np.diff(times)))
        if med > 0 and abs(60.0 / med - bpm) / bpm < 0.04:
            fit = np.polyfit(np.arange(len(times)), times, 1)[0]
            if fit > 0 and abs(60.0 / fit - bpm) / bpm < 0.04:
                bpm = 60.0 / fit
    # the bar's downbeat: the phase (of 4) with the strongest onsets
    phase = 0
    if len(beats) >= 8:
        st = [float(np.mean(o[beats[p::4]])) for p in range(4)]
        phase = int(np.argmax(st)) if max(st) > 1.15 * min(st) else 0
    return {"times": [round(float(t), 4) for t in times], "bpm": round(float(bpm), 2),
            "confidence": round(conf, 2), "downbeat_phase": phase, "duration": round(len(y) / SR, 3)}


# ---------------- beats ----------------
def _pick_strip(sc, sound):
    strips = _sound_strips(sc)
    if sound:
        st = next((s for s in strips if s.name == sound), None)
        if st is not None:
            return st, _strip_path(st)
        if os.path.isabs(str(sound)):
            p = os.path.normpath(sound)
            st = next((s for s in strips if os.path.normpath(_strip_path(s)) == p), None)
            if not os.path.isfile(p):
                raise FileNotFoundError(f"no audio file at {p}")
            return st, p
        names = [s.name for s in strips]
        near = difflib.get_close_matches(str(sound), names, n=3)
        raise KeyError(f"no sound strip named {sound!r}" + (f" (did you mean {near}?)" if near else "") +
                       (f"; sound strips: {names[:8]}" if names else "; the scene has no sound strips") +
                       ". Pass a strip name or an absolute audio file path.")
    if not strips:
        raise RuntimeError("the scene has no sound strip: add music first (ia.music, or the add-sound command), "
                           "or pass sound: an absolute audio file path")
    music = [s for s in strips if "music" in (s.name + _strip_path(s)).lower() and not s.mute]
    st = sorted(music or [s for s in strips if not s.mute] or strips,
                key=lambda s: (s.frame_final_start, s.channel))[0]
    return st, _strip_path(st)


def beats(args):
    """args: {sound?: sound strip name | absolute audio path (default: the music strip, else the first sound strip),
    bpm?: override the tempo, markers?: true}. Finds the tempo and the beat times and puts "IA Beat N" timeline
    markers on them ("IA Bar N" on every bar's downbeat). Re-run replaces them."""
    sc = bpy.context.scene
    t0 = time.time()
    st, path = _pick_strip(sc, args.get("sound"))
    if not path:
        raise RuntimeError(f"sound strip {st.name!r} has no file on disk to analyse")
    a = analyse(path, args.get("bpm"))
    fps = _fps(sc)
    if st is not None:
        base = float(st.frame_start)
        lo, hi = st.frame_final_start, st.frame_final_end
    else:
        base, lo, hi = float(sc.frame_start), sc.frame_start, sc.frame_start + a["duration"] * fps
    frames, times = [], []
    for t in a["times"]:
        f = int(round(base + t * fps))
        if lo <= f < hi and (not frames or f > frames[-1]):
            frames.append(f)
            times.append(t)
    if not frames:
        raise RuntimeError(f"no beats found in {os.path.basename(path)} inside the strip's frames {lo}-{hi}")
    phase = a["downbeat_phase"] % 4
    bars = [i for i in range(len(frames)) if i % 4 == phase]
    if args.get("markers", True):
        _markers((BEAT_PREFIX, BAR_PREFIX))
        for i, f in enumerate(frames):
            sc.timeline_markers.new(f"{BEAT_PREFIX}{i + 1}", frame=f)
        for j, i in enumerate(bars):
            sc.timeline_markers.new(f"{BAR_PREFIX}{j + 1}", frame=frames[i])
    period = fps * 60.0 / a["bpm"]
    data = {"strip": st.name if st else None, "file": path, "bpm": a["bpm"], "fps": fps, "frames": frames,
            "times": times, "bars": [frames[i] for i in bars], "period_frames": round(period, 3),
            "confidence": a["confidence"]}
    sc[BEATS_KEY] = json.dumps(data)
    res = {"sound": st.name if st else os.path.basename(path), "bpm": a["bpm"], "confidence": a["confidence"],
           "beats": len(frames), "bars": len(bars), "beat_every_frames": round(period, 2),
           "first_frames": frames[:16], "bar_frames": data["bars"][:8],
           "markers": bool(args.get("markers", True)), "seconds": round(time.time() - t0, 2)}
    if a["confidence"] < 0.25:
        res["note"] = ("weak beat (low confidence): the music may be ambient or rubato; pass bpm to fix the tempo, "
                       "or cut on seconds")
    return res


def _beat_data(sc, need=True):
    """Stored beats for the current fps (re-analysed if the fps changed), or None."""
    raw = sc.get(BEATS_KEY)
    data = json.loads(raw) if raw else None
    if data and abs(data.get("fps", 0) - _fps(sc)) > 1e-6:
        beats({"sound": data.get("strip") or data.get("file"), "markers": any(
            m.name.startswith(BEAT_PREFIX) for m in sc.timeline_markers)})
        data = json.loads(sc[BEATS_KEY])
    if data is None and need:
        if not _sound_strips(sc):
            raise RuntimeError("no beats: the scene has no music. Add a sound strip (ia.music) and run beats, "
                               "or cut on seconds")
        beats({})
        data = json.loads(sc[BEATS_KEY])
    return data


def _beat_frame(data, i):
    fr = data["frames"]
    if i < len(fr):
        return fr[i]
    return int(round(fr[-1] + (i - len(fr) + 1) * data["period_frames"]))


# ---------------- sequence ----------------
def _remove_object(o):
    acts = []
    for idb in (o, o.data):
        ad = getattr(idb, "animation_data", None) if idb is not None else None
        if ad and ad.action:
            acts.append(ad.action)
    data = o.data
    bpy.data.objects.remove(o, do_unlink=True)
    if data is not None and getattr(data, "users", 1) == 0 and isinstance(data, bpy.types.Camera):
        bpy.data.cameras.remove(data)
    for a in acts:
        if a.users == 0:
            bpy.data.actions.remove(a)


def _clear_sequence(sc):
    raw = sc.get(SEQ_KEY)
    names = set()
    if raw:
        for s in json.loads(raw).get("shots", []):
            names.add(s["camera"])
            names.add(s["camera"] + " Aim")
    names |= {o.name for o in bpy.data.objects if o.name.startswith(SEQ_PREFIX)}
    for n in names:
        o = bpy.data.objects.get(n)
        if o is not None:
            _remove_object(o)
    _markers((CUT_PREFIX,))


def sequence(args):
    """args: {shots: [{name?, rig, target, duration_s? | beats?: n, lens?, keep?, handheld?, side?, fill?, dof?, ...
    any cine.shot arg}], start?: frame (scene start), cut_on?: "beats" | "seconds" (beats when the scene has music),
    transition?: "cut", aspect?, fps?}. One camera per shot (cine.shot), laid end to end, each bound to an
    "IA Cut NN name" timeline marker so the scene camera switches on the cut. Re-run replaces the whole sequence."""
    sc = bpy.context.scene
    cine = _cine()
    shots = args.get("shots")
    if not isinstance(shots, list) or not shots or not all(isinstance(s, dict) for s in shots):
        raise ValueError("shots must be a non-empty list of {name, rig, target, duration_s | beats, ...}")
    if len(shots) > 60:
        raise ValueError("at most 60 shots in one sequence")
    tr = str(args.get("transition", "cut")).lower()
    if tr != "cut":
        raise ValueError("transition: only \"cut\" (no compositor; dissolves are out of scope)")
    aspects = {s["aspect"] for s in shots if s.get("aspect")} | ({args["aspect"]} if args.get("aspect") else set())
    if len(aspects) > 1:
        raise ValueError(f"one aspect for the whole film, got {sorted(aspects)}")
    if aspects:
        a = aspects.pop()
        if a not in cine.ASPECTS:
            raise ValueError(f"aspect must be one of {', '.join(cine.ASPECTS)}")
        sc.render.resolution_x, sc.render.resolution_y = cine.ASPECTS[a]
        sc.render.pixel_aspect_x = sc.render.pixel_aspect_y = 1.0
    if args.get("fps"):
        sc.render.fps, sc.render.fps_base = int(args["fps"]), 1.0
    fps = _fps(sc)
    for i, s in enumerate(shots):   # validate before anything is deleted
        rig = str(s.get("rig", "static")).lower().replace("-", "_").replace(" ", "_")
        if rig not in cine.RIGS:
            near = difflib.get_close_matches(rig, cine.RIGS, n=2)
            raise ValueError(f"shot {i + 1}: unknown rig {rig!r}" + (f" (did you mean {near}?)" if near else "") +
                             f"; rigs: {', '.join(cine.RIGS)}")
        if s.get("target") is None:
            raise ValueError(f"shot {i + 1}: target is required (an object name, names, or [x, y, z])")
        cine._target(s["target"])
    cut_on = args.get("cut_on")
    data = _beat_data(sc, need=(cut_on == "beats"))
    if cut_on is None:
        cut_on = "beats" if data else "seconds"
    if cut_on not in ("beats", "seconds"):
        raise ValueError("cut_on must be \"beats\" or \"seconds\"")
    start = int(args.get("start", sc.frame_start))

    # the cut list
    ranges, i_beat = [], None
    if cut_on == "beats":
        fr = data["frames"]
        i_beat = next((i for i, f in enumerate(fr) if f >= start), len(fr))
        if i_beat == len(fr):
            i_beat = len(fr) + int(math.ceil((start - fr[-1]) / data["period_frames"]))
        s0 = start
        for k, s in enumerate(shots):
            if s.get("beats") is not None:
                n = int(s["beats"])
            elif s.get("duration_s") is not None:
                n = int(round(float(s["duration_s"]) * data["bpm"] / 60.0))
            else:
                n = 4
            if n < 1:
                raise ValueError(f"shot {k + 1}: at least one beat")
            i_beat += n
            e = _beat_frame(data, i_beat) - 1
            if e - s0 + 1 < 2:
                raise ValueError(f"shot {k + 1} would be under 2 frames: give it more beats")
            ranges.append((s0, e, n))
            s0 = e + 1
    else:
        s0 = start
        for k, s in enumerate(shots):
            if s.get("beats") is not None:
                raise ValueError(f"shot {k + 1}: beats needs cut_on \"beats\" (and music); use duration_s")
            n = int(round(float(s.get("duration_s", 3)) * fps))
            if n < 2:
                raise ValueError(f"shot {k + 1}: duration_s gives under 2 frames")
            ranges.append((s0, s0 + n - 1, None))
            s0 += n

    _clear_sequence(sc)
    out, cams = [], []
    for k, (s, (f0, f1, nb)) in enumerate(zip(shots, ranges)):
        name = str(s.get("name") or f"Shot {k + 1}")[:40]
        cam_name = f"{SEQ_PREFIX}{k + 1:02d} {name}"[:60]
        sargs = {kk: v for kk, v in s.items() if kk not in ("name", "beats", "duration_s", "fps", "aspect",
                                                              "camera", "start")}
        sargs.update(camera=cam_name, start=f0, duration_s=(f1 - f0 + 1) / fps)
        try:
            r = cine.shot(sargs)
        except Exception as e:
            raise type(e)(f"shot {k + 1} ({name}): {e}") from e
        cam = bpy.data.objects[r["camera"]]
        cams.append(cam)
        m = sc.timeline_markers.new(f"{CUT_PREFIX}{k + 1:02d} {name}"[:60], frame=f0)
        m.camera = cam
        row = {"shot": k + 1, "name": name, "camera": cam.name, "rig": r["rig"], "frames": [f0, f1],
               "duration_s": round((f1 - f0 + 1) / fps, 3), "lens": r["lens"],
               "target": s.get("target"), "fill": r["fill"]["measured"]}
        if nb is not None:
            row["beats"] = nb
        if "keep" in r:
            row["keep_ok"] = r["keep"]["satisfied"]
        out.append(row)
    sc.frame_start, sc.frame_end = ranges[0][0], ranges[-1][1]
    sc.camera = cams[0]
    sc.frame_set(ranges[0][0])
    total = ranges[-1][1] - ranges[0][0] + 1
    rec = {"shots": out, "cut_on": cut_on, "fps": fps, "bpm": data["bpm"] if (data and cut_on == "beats") else None,
           "frames": [ranges[0][0], ranges[-1][1]]}
    sc[SEQ_KEY] = json.dumps(rec)
    res = {"shots": [{kk: v for kk, v in o.items() if kk != "target"} for o in out], "cut_on": cut_on,
           "frames": rec["frames"], "duration_s": round(total / fps, 3), "fps": fps,
           "resolution": [sc.render.resolution_x, sc.render.resolution_y]}
    if rec["bpm"]:
        res["bpm"] = rec["bpm"]
    snd = [st for st in _sound_strips(sc) if not st.mute]
    if snd:
        end_audio = max(st.frame_final_end for st in snd) - 1
        if end_audio < rec["frames"][1]:
            res["note"] = f"the music ends at frame {end_audio}, before the last cut ends ({rec['frames'][1]})"
    return res


# ---------------- shot_sheet ----------------
_FONT = {
    'A': "01110 10001 10001 11111 10001 10001 10001", 'B': "11110 10001 10001 11110 10001 10001 11110",
    'C': "01110 10001 10000 10000 10000 10001 01110", 'D': "11110 10001 10001 10001 10001 10001 11110",
    'E': "11111 10000 10000 11110 10000 10000 11111", 'F': "11111 10000 10000 11110 10000 10000 10000",
    'G': "01110 10001 10000 10111 10001 10001 01111", 'H': "10001 10001 10001 11111 10001 10001 10001",
    'I': "01110 00100 00100 00100 00100 00100 01110", 'J': "00111 00010 00010 00010 00010 10010 01100",
    'K': "10001 10010 10100 11000 10100 10010 10001", 'L': "10000 10000 10000 10000 10000 10000 11111",
    'M': "10001 11011 10101 10101 10001 10001 10001", 'N': "10001 10001 11001 10101 10011 10001 10001",
    'O': "01110 10001 10001 10001 10001 10001 01110", 'P': "11110 10001 10001 11110 10000 10000 10000",
    'Q': "01110 10001 10001 10001 10101 10010 01101", 'R': "11110 10001 10001 11110 10100 10010 10001",
    'S': "01111 10000 10000 01110 00001 00001 11110", 'T': "11111 00100 00100 00100 00100 00100 00100",
    'U': "10001 10001 10001 10001 10001 10001 01110", 'V': "10001 10001 10001 10001 10001 01010 00100",
    'W': "10001 10001 10001 10101 10101 10101 01010", 'X': "10001 10001 01010 00100 01010 10001 10001",
    'Y': "10001 10001 01010 00100 00100 00100 00100", 'Z': "11111 00001 00010 00100 01000 10000 11111",
    '0': "01110 10001 10011 10101 11001 10001 01110", '1': "00100 01100 00100 00100 00100 00100 01110",
    '2': "01110 10001 00001 00010 00100 01000 11111", '3': "11110 00001 00001 01110 00001 00001 11110",
    '4': "00010 00110 01010 10010 11111 00010 00010", '5': "11111 10000 11110 00001 00001 10001 01110",
    '6': "00110 01000 10000 11110 10001 10001 01110", '7': "11111 00001 00010 00100 01000 01000 01000",
    '8': "01110 10001 10001 01110 10001 10001 01110", '9': "01110 10001 10001 01111 00001 00010 01100",
    '.': "00000 00000 00000 00000 00000 01100 01100", ':': "00000 01100 01100 00000 01100 01100 00000",
    '/': "00001 00010 00010 00100 01000 01000 10000", '-': "00000 00000 00000 11111 00000 00000 00000",
    '_': "00000 00000 00000 00000 00000 00000 11111", '(': "00010 00100 01000 01000 01000 00100 00010",
    ')': "01000 00100 00010 00010 00010 00100 01000", '+': "00000 00100 00100 11111 00100 00100 00000",
    '#': "01010 01010 11111 01010 11111 01010 01010", ' ': "00000 00000 00000 00000 00000 00000 00000",
}


def _text(arr, text, x, y, px, rgb=(1.0, 1.0, 1.0), max_w=None):
    """Burn text into a top-down RGBA float array at (x, y). Returns the width used."""
    text = str(text).upper()
    if max_w is not None:
        text = text[:max(1, max_w // (6 * px))]
    for i, ch in enumerate(text):
        rows = _FONT.get(ch, _FONT[' ']).split()
        for ry, row in enumerate(rows):
            for rx, bit in enumerate(row):
                if bit == "1":
                    yy, xx = y + ry * px, x + (i * 6 + rx) * px
                    if yy + px <= arr.shape[0] and xx + px <= arr.shape[1]:
                        arr[yy:yy + px, xx:xx + px, :3] = rgb
    return len(text) * 6 * px


def _load_rgba(path):
    im = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = im.size
        px = np.empty(w * h * 4, dtype=np.float32)
        im.pixels.foreach_get(px)
    finally:
        bpy.data.images.remove(im)
    return px.reshape(h, w, 4)[::-1].copy()


def shot_sheet(args):
    """args: {file: absolute .png, scale?: 20 (% of the render size), samples?: 4, frame?: "mid" | "start" | "end",
    cols?: (3)}. A storyboard of the sequence: one small EEVEE still per shot labelled with shot, name, rig, frames,
    duration (and beats), plus a JSON shot list beside it (<file>.json). Restores every render setting."""
    sc = bpy.context.scene
    cine = _cine()
    out = args.get("file", "")
    if not (isinstance(out, str) and os.path.isabs(out) and out.lower().endswith(".png")):
        raise ValueError("file must be an absolute path ending in .png (a PDF is not made; the PNG is the sheet)")
    if os.path.exists(out):
        raise FileExistsError(f"{out} exists: pick a new name")
    raw = sc.get(SEQ_KEY)
    if not raw:
        raise RuntimeError("no sequence in this scene: run sequence first")
    rec = json.loads(raw)
    shots = rec["shots"]
    missing = [s["camera"] for s in shots if bpy.data.objects.get(s["camera"]) is None]
    if missing:
        raise RuntimeError(f"the sequence's cameras {missing} were deleted: run sequence again")
    where = str(args.get("frame", "mid")).lower()
    if where not in ("mid", "start", "end"):
        raise ValueError("frame must be mid, start or end")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fdir = out[:-4] + "_frames"
    os.makedirs(fdir, exist_ok=True)
    k = cine._Keep()
    frame0, cam0 = sc.frame_current, sc.camera
    stills = []
    t0 = time.time()
    try:
        cine._use_eevee(k, sc, args.get("samples", 4))
        cine._still_png(k, sc)
        k.set(sc.render, "resolution_percentage", max(5, min(100, int(args.get("scale", 20)))))
        k.set(sc.render, "use_compositing", False)
        k.set(sc.render, "use_sequencer", False)
        k.set(sc.render, "filepath", sc.render.filepath)
        for s in shots:
            f0, f1 = s["frames"]
            f = {"mid": (f0 + f1) // 2, "start": f0, "end": f1}[where]
            sc.camera = bpy.data.objects[s["camera"]]
            sc.frame_set(f)
            sc.camera = bpy.data.objects[s["camera"]]   # markers rebind the camera on frame_set
            p = cine._render_still(sc, os.path.join(fdir, f"shot{s['shot']:02d}_f{f:05d}.png"))
            stills.append((p, s, f))
    finally:
        k.restore()
        sc.camera = cam0
        sc.frame_set(frame0)

    tiles = [(_load_rgba(p), s, f) for p, s, f in stills]
    th = max(a.shape[0] for a, _, _ in tiles)
    tw = max(a.shape[1] for a, _, _ in tiles)
    n = len(tiles)
    cols = int(args.get("cols", 0) or (3 if n > 4 else 2 if n > 1 else 1))
    cols = max(1, min(cols, n))
    rows = (n + cols - 1) // cols
    px = max(2, tw // 180)
    line = 9 * px
    cap = 3 * line + 3 * px
    pad = 6 * px
    head = line + 3 * pad
    W = cols * tw + (cols + 1) * pad
    H = head + rows * (th + cap) + (rows + 1) * pad
    sheet = np.zeros((H, W, 4), dtype=np.float32)
    sheet[..., :3] = 0.07
    sheet[..., 3] = 1.0
    fps = rec["fps"]
    total = (rec["frames"][1] - rec["frames"][0] + 1) / fps
    title = f"SEQUENCE  {n} SHOTS  {total:.1f}S  {int(round(fps))} FPS"
    if rec.get("bpm"):
        title += f"  {rec['bpm']:.0f} BPM  CUT ON BEATS"
    _text(sheet, title, pad, pad + pad // 2, px, (0.95, 0.95, 0.95), W - 2 * pad)
    acc = (1.0, 0.78, 0.3)
    for i, (a, s, f) in enumerate(tiles):
        r, c = divmod(i, cols)
        x, y = pad + c * (tw + pad), head + pad + r * (th + cap + pad)
        sheet[y:y + a.shape[0], x:x + a.shape[1], :3] = a[..., :3]
        cy = y + th + px * 2
        wnum = _text(sheet, f"{s['shot']:02d}", x, cy, px, acc)
        _text(sheet, s["name"], x + wnum + 6 * px, cy, px, (1, 1, 1), tw - wnum - 6 * px)
        lens = s.get("lens") or [0, 0]
        lens_txt = f"{lens[0]:.0f}MM" if lens[0] == lens[1] else f"{lens[0]:.0f}-{lens[1]:.0f}MM"
        _text(sheet, f"{s['rig'].replace('_', ' ')}  {lens_txt}", x, cy + line, px, (0.75, 0.75, 0.75), tw)
        dur = f"F{s['frames'][0]}-{s['frames'][1]}  {s['duration_s']:.2f}S"
        if s.get("beats"):
            dur += f"  {s['beats']} BEATS"
        _text(sheet, dur, x, cy + 2 * line, px, (0.75, 0.75, 0.75), tw)
    img = bpy.data.images.new("ia_shot_sheet", W, H, alpha=False)
    try:
        img.pixels.foreach_set(sheet[::-1].ravel())
        img.filepath_raw = out
        img.file_format = 'PNG'
        img.save()
    finally:
        bpy.data.images.remove(img)
    js = out[:-4] + ".json"
    with open(js, "w") as fh:
        json.dump({"file": out, "fps": fps, "frames": rec["frames"], "duration_s": round(total, 3),
                   "cut_on": rec["cut_on"], "bpm": rec.get("bpm"),
                   "resolution": [sc.render.resolution_x, sc.render.resolution_y],
                   "shots": [dict(s, still=p, still_frame=f) for p, s, f in stills]}, fh, indent=2)
    return {"file": out, "json": js, "size": [W, H], "shots": n, "stills": [p for p, _, _ in stills],
            "seconds": round(time.time() - t0, 1)}


# ---------------- on_beats ----------------
def _channelbag(idb):
    ad = getattr(idb, "animation_data", None)
    if not ad or not ad.action:
        return None
    if _anim is not None and hasattr(_anim, "animdata_get_channelbag_for_assigned_slot"):
        return _anim.animdata_get_channelbag_for_assigned_slot(ad)
    return ad.action  # Blender < 4.4


def _fcurves_for(idb, path):
    cb = _channelbag(idb)
    return (cb, [fc for fc in cb.fcurves if fc.data_path == path]) if cb is not None else (None, [])


def _emission_socket(o):
    mat = o.active_material
    if mat is None or not mat.use_nodes:
        raise ValueError(f"{o.name} has no node material to glow: give it a material (ia.texture) or pulse scale")
    bsdf = next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if bsdf is None:
        raise ValueError(f"{o.name}'s material {mat.name!r} has no Principled BSDF to glow")
    strength = bsdf.inputs.get("Emission Strength")
    color = bsdf.inputs.get("Emission Color") or bsdf.inputs.get("Emission")
    if strength is None or color is None:
        raise ValueError(f"{mat.name!r}: no emission inputs on its Principled BSDF")
    return mat, bsdf, strength, color


def on_beats(args):
    """args: {object, property: scale | location | rotation_euler | emission, amount?, every?: 1 | 2 | 4,
    axis?: X | Y | Z (location / rotation; Z), decay?: frames back to rest (60% of a beat), beats?: [frames]}.
    Keys a pulse on every beat (every 4 = on the bars' downbeats): scale grows by amount (0.15 = +15%), location
    moves amount m along axis (0.2), rotation turns amount degrees (15), emission adds amount strength (5).
    Re-run replaces the pulse on that property."""
    sc = bpy.context.scene
    o = _obj(args.get("object"))
    prop = str(args.get("property", "scale")).lower()
    if prop == "rotation":
        prop = "rotation_euler"
    if prop not in PROPS:
        near = difflib.get_close_matches(prop, PROPS, n=2)
        raise ValueError(f"property {prop!r} can't pulse" + (f" (did you mean {near}?)" if near else "") +
                         f"; one of {', '.join(PROPS)}")
    every = int(args.get("every", 1))
    if every not in (1, 2, 4):
        raise ValueError("every must be 1, 2 or 4 (4 = once a bar)")
    axis = str(args.get("axis", "Z")).upper()
    if axis not in "XYZ" or len(axis) != 1:
        raise ValueError("axis must be X, Y or Z")
    ai = "XYZ".index(axis)
    default = {"scale": 0.15, "location": 0.2, "rotation_euler": 15.0, "emission": 5.0}[prop]
    amount = float(args.get("amount", default))

    if args.get("beats"):
        frames = sorted(int(f) for f in args["beats"])
        period = float(np.median(np.diff(frames))) if len(frames) > 1 else _fps(sc) / 2
        bars = frames[::4]
    else:
        data = _beat_data(sc, need=True)
        frames, period, bars = data["frames"], data["period_frames"], data.get("bars") or data["frames"][::4]
    if every == 4:
        picks = list(bars)
    elif every == 2:
        b0 = frames.index(bars[0]) % 2 if bars and bars[0] in frames else 0
        picks = frames[b0::2]
    else:
        picks = list(frames)
    if not picks:
        raise RuntimeError("no beats to pulse on")
    gap = period * every
    decay = int(args.get("decay") or max(2, round(0.6 * gap)))

    notes = []
    recs = json.loads(o.get(PULSE_KEY, "{}"))
    if prop == "emission":
        mat, bsdf, sock, col = _emission_socket(o)
        idb, path = mat.node_tree, sock.path_from_id("default_value")
        cb, old = _fcurves_for(idb, path)
        if old and prop not in recs:
            raise ValueError(f"{mat.name!r} emission strength is already animated; remove those keys first")
        for fc in old:
            cb.fcurves.remove(fc)
        base = float(recs.get(prop, {}).get("base", sock.default_value)) if prop in recs else float(sock.default_value)
        c = col.default_value
        if max(c[0], c[1], c[2]) < 1e-4:
            bc = bsdf.inputs.get("Base Color")
            c[:] = tuple(bc.default_value)[:3] + (1.0,) if bc is not None and max(bc.default_value[:3]) > 0.05 \
                else (1.0, 1.0, 1.0, 1.0)
            notes.append("the emission colour was black: set to the base colour so the glow shows")
        if mat.users > 1:
            notes.append(f"material {mat.name!r} is shared by {mat.users} users: they all pulse")

        def put(f, v):
            sock.default_value = v
            sock.keyframe_insert("default_value", frame=f)
        rest, peak = base, base + amount
        idx = None
    else:
        idb, path = o, prop
        cb, old = _fcurves_for(o, path)
        if old and prop not in recs:
            raise ValueError(f"{o.name}.{prop} is already animated; pulse another property (scale, emission), or "
                             f"parent {o.name} to an empty and pulse that")
        pulsed = {fc.array_index for fc in old}
        for fc in old:
            cb.fcurves.remove(fc)
        if prop == "rotation_euler" and o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:
            eul = o.matrix_basis.to_3x3().to_euler('XYZ')
            o.rotation_mode = 'XYZ'
            o.rotation_euler = eul
        cur = list(getattr(o, prop))
        base = list(cur)
        if prop in recs:  # only the axes the last pulse keyed go back to rest: the object may have been moved since
            for i in pulsed:
                base[i] = recs[prop]["base"][i]
        setattr(o, prop, base)
        if prop == "scale":
            peakv = [b * (1 + amount) for b in base]
            idx = -1
        elif prop == "location":
            peakv = list(base)
            peakv[ai] += amount
            idx = ai
        else:
            peakv = list(base)
            peakv[ai] += math.radians(amount)
            idx = ai

        def put(f, v):
            setattr(o, prop, v)
            o.keyframe_insert(prop, index=idx, frame=f)
        rest, peak = base, peakv

    keyed = []
    last_release = -10 ** 9
    for i, b in enumerate(picks):
        nxt = picks[i + 1] if i + 1 < len(picks) else b + gap
        d = max(1, min(decay, int(nxt - b) - 1))
        if b - 1 > last_release:
            put(b - 1, rest)
        put(b, peak)
        put(b + d, rest)
        last_release = b + d
        keyed.append(b)
    put_rest = rest
    if prop == "emission":
        sock.default_value = put_rest
    else:
        setattr(o, prop, put_rest)
    # shape: snap up, ease back down
    _, fcs = _fcurves_for(idb, path)
    peak_frames = set(keyed)
    for fc in fcs:
        for kp in fc.keyframe_points:
            if int(round(kp.co[0])) in peak_frames:
                kp.interpolation = 'EXPO'
                kp.easing = 'EASE_OUT'
            else:
                kp.interpolation = 'LINEAR'
        fc.update()
    recs[prop] = {"base": base if prop == "emission" else list(base), "amount": amount, "every": every}
    o[PULSE_KEY] = json.dumps(recs)
    res = {"object": o.name, "property": prop, "pulses": len(keyed), "every": every, "amount": amount,
           "decay_frames": decay, "first_frames": keyed[:12], "rest": rest if prop == "emission" else
           [round(v, 4) for v in rest]}
    if notes:
        res["notes"] = notes
    return res


COMMANDS = {
    "beats": (beats, "edit"),
    "sequence": (sequence, "edit"),
    "shot_sheet": (shot_sheet, "file"),
    "on_beats": (on_beats, "edit"),
}
