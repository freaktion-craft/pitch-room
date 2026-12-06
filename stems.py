"""Stem separation, beat tracking and export for the Stems page.

Songs live in ./library/<id>/ :
    source.*        the original audio (the YouTube download; a file, for a song added from one by an older version)
    video.*         older songs only: the YouTube video's picture, no longer fetched or shown
    <stem>.mp3      separated stems (drums, bass, other, vocals; guitar and piano once Other's been divided: start_other,
                    with other-whole.mp3, the Other there was)
    lead.mp3        the lead vocal alone (backing vocals, harmonies and vocal chops taken out)
    backing.mp3     the rest of the vocal stem: vocals.mp3 = lead.mp3 + backing.mp3
    melody.json     the note bars for Practice, from lead.mp3 (or vocals.mp3 without the lead model), backing.mp3
                    checked for leakage, cut where the lyrics' syllables start once there are lyrics (melody.py)
    lyrics.json     the lyrics, each line timed to the voice (Practice's phrases), or none found; once asked for (lyrics.py)
    syllables.json  every sung syllable of lyrics.json on lead.mp3: the bars' onsets, and the lines as they're sung (syllables.py)
    truth.json      line starts tapped by hand in Practice (Developer tools), to score alignments against; no alignment writes it
    cover.jpg       the album art, as the library shows it (covers.py)
    meta.json       title, duration, bpm, beat times, key, stems, model, keep (parts of tracks that play while muted)
    keys/<n>/       the pitched tracks n semitones up or down (keys/+2/bass.mp3), made the first time a key is chosen
    takes/          you, singing along in Practice: <take>.flac and <take>.json (when, which part, key, scores)

Heavy packages (torch, demucs, librosa, yt-dlp) are optional and installed from the
page on first use, so the base app stays small.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import os
import re
import secrets
import shutil
import sysconfig
import subprocess
import sys
import tempfile
import threading
import time
import wave

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
# what's yours (the library, the models, the settings, ffmpeg's link): beside the code, or where $PITCHROOM_DATA says
# (the desktop app's own folder, as its code is read-only and replaced by each update)
DATA = os.path.abspath(os.environ.get("PITCHROOM_DATA") or ROOT)
LIB = os.path.join(DATA, "library")
SR = 44100
MODELS = {"htdemucs": "4 stems", "htdemucs_6s": "6 stems (+ guitar, piano)"}
HEAVY = ["torch", "demucs", "librosa", "whisper", "stable_whisper"]  # (yt-dlp: a base package, for finding a song before these are in)
# Lead-vocal separation (audio-separator) is optional: without it the bars come from the whole vocal stem.
# BS-Roformer karaoke by frazer & becruily (195 MB, ~45 s for a 4-minute song on an RTX 4070 Ti). On a song with
# vocal chops, the bars it took out were the stretches a search for exact bar-to-bar loops had flagged. Two other
# karaoke models (Mel-Roformer by becruily, 1.6 GB; by aufr33 & viperx, 871 MB) put backing in the same places.
LEAD_MODEL = "bs_roformer_karaoke_frazer_becruily.ckpt"
# How many of the model's overlapping windows read each moment. Its own config says 4, which was 324 s of a 9-minute
# add on an M2 Pro; 2 takes half the time (83 s to 42 s on the 4070 Ti). On the one song tried the two leads were
# 40 dB apart and the bars the same but for 2 more in 500.
LEAD_OVERLAP = 2
MODEL_DIR = os.path.join(DATA, "models")

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_work_lock = threading.Lock()  # one separation at a time; others wait as "queued"
# the jobs waiting for _work_lock (the one holding it first), in the order they asked; a song being added from as it
# starts, its download and all (_pipeline)
_line: list[str] = []
FETCH_AHEAD = 2  # songs downloaded ahead of the one being split, at most (_fetch_turn)
_model_cache: dict = {}


# ---------- jobs ----------
def _new_job(kind: str, name: str = "") -> dict:
    """name: what a song being added is called, as far as it's known (a file's name; a link's video's title, once
    it's been got, the link until then)."""
    job = {"id": secrets.token_hex(6), "kind": kind, "status": "queued", "stage": "Waiting", "progress": 0.0,
           "error": None, "songId": None, "log": [], "started": time.time(), "cancel": False, "name": name, "link": None}
    with _jobs_lock:
        _jobs[job["id"]] = job
    return job


# A song being added: its stems and the rest (SPLIT_SHARE of its progress), then its lyrics found and timed (the rest;
# _lyrics_phase). Their progress is shown as one (_shown).
SPLIT_SHARE = 0.8
# At this sure or less of the record a link was taken for (covers.confidence, as the picker shows it: a whole %), a
# song being added stops before its lyrics to be asked which song it is (_lyrics_phase). 40 %, the owner's pick: asked
# less often than at 60 % (which, of 140 titles, caught 74 % of the wrong ones, asking 28 % of all).
ASK_AT = 0.4
def _ask(sure) -> bool:
    return isinstance(sure, (int, float)) and round(sure * 100) <= round(ASK_AT * 100)


def _shown(job: dict) -> float:
    """How far a job is, for the page: a song being added's as a whole (its lyrics' part after its stems'); stopped
    where its lyrics were while they're wanted (needLyrics)."""
    if job["kind"] != "separate":
        return job["progress"]
    if job.get("needLyrics"):
        return SPLIT_SHARE + (1 - SPLIT_SHARE) * job.get("stoppedAt", 0.0)
    if job.get("needPick") or job.get("needStart"):  # (stopped before its lyrics, to be told which song it is, or where a cover's first line starts)
        return SPLIT_SHARE
    if job["status"] == "done":
        return 1.0
    if job.get("phase") == "lyrics":  # (pasted after it stopped: on from there, not back)
        base = job.get("lyricsFrom", 0.0)
        return SPLIT_SHARE + (1 - SPLIT_SHARE) * (base + (1 - base) * job["progress"])
    return SPLIT_SHARE * job["progress"]


def _settled(job: dict):
    """A song stopped wanting its lyrics (needLyrics) that doesn't any more: deleted, or given them another way (its
    Info page, or Practice without them). Under _jobs_lock."""
    if (job.get("needPick") or job.get("needStart")) and job.get("songId") and not os.path.isfile(os.path.join(LIB, job["songId"], "meta.json")):
        job["needPick"] = job["needStart"] = False  # (deleted meanwhile)
    if not job.get("needLyrics") or not job.get("songId"):
        return
    folder = os.path.join(LIB, job["songId"])
    try:
        data = _load_json(os.path.join(folder, "lyrics.json")) if os.path.isfile(os.path.join(folder, "lyrics.json")) else None
    except ValueError:
        data = None
    if not os.path.isfile(os.path.join(folder, "meta.json")) or (data and (data.get("lines") or data.get("dropped"))):
        job["needLyrics"] = False


def _stopped(j: dict) -> bool:  # a song being added stopped, to be told something: its lyrics, which song it is, or where a cover's first line starts
    return bool(j.get("needLyrics") or j.get("needPick") or j.get("needStart"))


def active_jobs() -> list[dict]:
    """Songs being added right now, oldest first, so a page opened (or reloaded) meanwhile can show their progress;
    and those stopped wanting their lyrics pasted (needLyrics), till they are or that's let go."""
    with _jobs_lock:
        for j in _jobs.values():
            _settled(j)
        jobs = [j for j in _jobs.values() if j["kind"] == "separate" and (j["status"] in ("queued", "running") or _stopped(j))]
        out = [{k: j.get(k) for k in ("id", "kind", "status", "stage", "cancel", "name", "link", "songId", "phase", "needLyrics", "lyricsError", "waiting", "needPick",
                                    "coverOf", "needStart", "startAt", "voice")}
               | {"progress": _shown(j)} for j in sorted(jobs, key=lambda j: j["started"])]
    for j in out:
        if j.get("songId"):
            j["song"] = _found(j["songId"])
    return out


def _found(song_id) -> dict | None:
    """What a song being added was found to be, for its row in the drawer: {title, artist, cover} (cover: meta's, with
    its at and thumb, once there's a picture), from its meta.json (the lookup's: _look_up); None before it's written."""
    try:
        meta = _load_json(os.path.join(LIB, song_id, "meta.json")) if song_id else None
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    c = meta.get("cover")
    return {"title": meta.get("title"), "artist": meta.get("artist") or "", "cover": c if isinstance(c, dict) and c.get("at") else None}


def get_job(job_id: str) -> dict | None:
    """A job as it stands; a song waiting its turn says how many songs are ahead of it (ahead); one being added, once
    it's in its folder, what it was found to be (song: _found)."""
    out = _get_job(job_id)
    if out and out["kind"] == "separate" and out.get("songId"):
        out["song"] = _found(out["songId"])
    return out


def _get_job(job_id: str) -> dict | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        _settled(job)
        out = {k: v for k, v in job.items() if k != "log"} | {"log": job["log"][-6:], "progress": _shown(job)}
        if "pkgs" in job:
            out["pkgs"] = dict(job["pkgs"])  # (a copy: the install's thread goes on changing it)
        if job["kind"] == "separate" and job["status"] == "queued" and job_id in _line:
            out["ahead"] = _ahead(job_id)
        return out


def _ahead(job_id: str) -> int:
    """How many songs being added, and such songs' lyrics, are ahead of a job in _line. Under _jobs_lock."""
    return sum(1 for j in _line[: _line.index(job_id)] if _jobs.get(j, {}).get("kind") == "separate" or _jobs.get(j, {}).get("front"))


def _set(job, **kw):
    with _jobs_lock:
        job.update(kw)


class Cancelled(BaseException):
    """Raised in a job's thread at its next checkpoint once the job is cancelled. A BaseException, so the
    `except Exception` around optional steps (the key) lets it through."""


def cancel_job(job_id: str) -> str:
    """Ask a song that's being added, or a key change being rendered, to stop. It stops at its next checkpoint (within
    a second or so), its unfinished files are removed and its status becomes "cancelled". Returns the status it has now."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job["kind"] not in ("separate", "key"):
            raise ValueError("Unknown job.")
        if job.get("phase") == "lyrics":  # its lyrics' part isn't stopped; one stopped wanting them is let go, song and all
            if _stopped(job) and job["status"] == "done":
                job.update(needLyrics=False, needPick=False, needStart=False, status="cancelled", stage="Cancelled")
                if job.get("songId"):
                    shutil.rmtree(os.path.join(LIB, job["songId"]), ignore_errors=True)
            return job["status"]
        if job["status"] in ("queued", "running"):
            job["cancel"] = True
        return job["status"]


def _check(job):
    if job and job["cancel"]:
        raise Cancelled


def _stage(job, stage: str, progress: float):
    """Move a job on to its next step, unless it was cancelled."""
    _check(job)
    _set(job, stage=stage, progress=progress)


@contextlib.contextmanager
def _turn(job):
    """Hold _work_lock for a job, once the jobs that asked before it have had theirs (_in_line, then _held)."""
    with _in_line(job), _held(job):
        yield


@contextlib.contextmanager
def _in_line(job):
    """A job's place in _line, from when it asks for its turn (a song being added: as it starts, _pipeline) till its
    turn's over."""
    with _jobs_lock:
        if job.get("front"):  # a song just added's lyrics (_lyrics_phase): next, after the one working and the others of theirs
            at = 0 if _line and _jobs.get(_line[0], {}).get("fetching") else 1  # (one first in line still getting its audio isn't working)
            while at < len(_line) and _jobs.get(_line[at], {}).get("front"):
                at += 1
            _line.insert(min(at, len(_line)), job["id"])
        else:
            _line.append(job["id"])
    try:
        yield
    finally:
        with _jobs_lock:
            _line.remove(job["id"])


@contextlib.contextmanager
def _held(job):
    """_work_lock for a job in _line once it's first there (a lock alone would let any of the waiting ones in next),
    waiting in short steps so a job cancelled while queued stops at once."""
    while True:
        _check(job)
        with _jobs_lock:
            first = _line[0] == job["id"]
        if first and _work_lock.acquire(timeout=0.25):
            break
        if not first:
            time.sleep(0.1)
    try:
        _check(job)
        with _held_low(job):
            yield
    finally:
        try:
            _free_gpu()
        finally:  # (even should freeing it fail, as it does after a CUDA error: else every job after would wait for ever)
            _work_lock.release()


def _fetch_turn(job) -> bool:
    """A song being added, in _line, waits its turn to download: till it's among the first FETCH_AHEAD + 1 songs there
    (the one being split and the next ones), in short steps so one cancelled meanwhile stops at once. So the next songs'
    audio is in when their turns come, yet few are downloaded ahead (each one's left behind should the app be quit, till
    sweep_unfinished), and YouTube isn't asked for a playlist's all at once. Returns whether it's first in line: being
    worked on from now, not downloaded ahead of its turn."""
    while True:
        _check(job)
        with _jobs_lock:
            at = _line.index(job["id"])
            if sum(1 for j in _line[:at] if _jobs.get(j, {}).get("kind") == "separate") <= FETCH_AHEAD:
                return at == 0
        time.sleep(0.1)


def _low_priority(on: bool):
    """A playlist's songs are worked on below normal priority, so the PC stays smooth for whatever else runs (a DAW):
    the whole app, while one has its turn (the ffmpeg it runs inherits it), back to normal after. Windows only; elsewhere
    a process can't raise its priority back once lowered."""
    if os.name != "nt":
        return
    import ctypes
    k = ctypes.windll.kernel32
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    k.SetPriorityClass(k.GetCurrentProcess(), 0x4000 if on else 0x20)  # BELOW_NORMAL_PRIORITY_CLASS, NORMAL_PRIORITY_CLASS


_low_n = 0  # a playlist's songs' work running now (_held_low)


@contextlib.contextmanager
def _held_low(job):
    """_low_priority for a playlist's song's work, kept till the last such work running is done: two can overlap (one's
    tracks saved while the next is split, _pipeline), and the first done mustn't put the other back to normal."""
    global _low_n
    if not job.get("low"):
        yield
        return
    with _jobs_lock:
        _low_n += 1
        if _low_n == 1:
            _low_priority(True)
    try:
        yield
    finally:
        with _jobs_lock:
            _low_n -= 1
            if _low_n == 0:
                _low_priority(False)


def _free_gpu():
    """Give the GPU back the memory a model is done with. PyTorch keeps what it frees for its own next use, and Windows
    lets a program go past the card's memory into the computer's (many times slower) rather than fail: with Whisper's
    and the separation's leftovers held, the lead-vocal step took over ten minutes instead of one."""
    if "torch" not in sys.modules:
        return
    import gc

    import torch
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def _run(job, fn, *args):
    def body():
        try:
            fn(job, *args)
            _set(job, status="done", progress=1.0, stage="Done")
        except Cancelled:
            _set(job, status="cancelled", stage="Cancelled")
        except Exception as e:  # noqa: BLE001
            _set(job, status="error", error=str(e) or e.__class__.__name__)
    threading.Thread(target=body, daemon=True).start()
    return job["id"]


# ---------- install ----------
def installed() -> bool:
    return all(importlib.util.find_spec(m) is not None for m in HEAVY)


def freshen_finders():
    """yt-dlp kept up to date in the desktop app (it breaks as YouTube changes, and has a new version every few weeks):
    at most once a day, in the background, into the app's environment in your folder (the copy that came with the app
    can't be changed; the new one's found first). Nothing in a run from the source (no PITCHROOM_DATA), where it's yours.
    Ten seconds after the server starts, not as it does: a server the app stops as soon as it's up (it found a newer
    version of itself, within 5 s: desktop/main.js, haltEngine) isn't stopped in the middle of an install. No later:
    it's done before a link is likely pasted, and yt-dlp in use."""
    if not os.environ.get("PITCHROOM_DATA") or sys.prefix == sys.base_prefix:
        return
    stamp = os.path.join(DATA, ".yt-dlp-checked")
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(stamp) < 86400:
            return

    def run():
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location", "-q", "-U", "yt-dlp[default]"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                           timeout=600, **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        if r.returncode == 0:
            with contextlib.suppress(OSError), open(stamp, "w") as f:
                f.write(str(round(time.time())))
        else:
            print("yt-dlp update:", (r.stderr or r.stdout).strip()[-400:], file=sys.stderr)

    later = threading.Timer(10, run)
    later.daemon = True
    later.start()


def can_find() -> bool:
    """Whether a link can be looked up before it's added (yt-dlp, a base package): its name, length and channel."""
    return importlib.util.find_spec("yt_dlp") is not None


def device() -> str:
    if not installed():
        return "unknown"
    import torch
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def has_nvidia() -> bool:
    """An NVIDIA driver is present (nvidia-smi ships with it on Windows and Linux)."""
    return sys.platform != "darwin" and shutil.which("nvidia-smi") is not None


def gpu_status() -> dict:
    dev = device()
    name = None
    if dev == "cuda":
        import torch
        name = torch.cuda.get_device_name(0)
    drv = driver_cuda() if has_nvidia() else None
    return {"device": dev, "deviceName": name, "nvidia": has_nvidia(), "driverOld": bool(drv and drv < (12, 4)),
            # an NVIDIA card is there but the CPU-only PyTorch build is installed (pip's default on Windows)
            "gpuUnused": dev == "cpu" and has_nvidia(), "restartNeeded": _restart_needed}


# PyTorch publishes CUDA builds on its own index; newest first, the first one with a matching wheel wins.
CUDA_INDEXES = ["cu130", "cu128", "cu126", "cu124"]
_install_job: dict | None = None
_restart_needed = False


def start_install(gpu_only: bool = False, update: bool = False) -> str:
    """The song tools in (the first steps, the library's banner), or, update (Settings' Song tools), brought up to date
    where they are: everything but PyTorch upgraded (pip's own on Windows is the CPU build, which would take an NVIDIA
    card's GPU build's place; it's only moved if what's upgraded needs a newer one), the models fetched if missing."""
    global _install_job
    if _install_job and _install_job["status"] in ("queued", "running"):
        return _install_job["id"]
    _install_job = _new_job("install")
    return _run(_install_job, _install, gpu_only, update)


# What Settings' Song tools Check says (check_tools): each tool's version (by its pip name), whether each loads (by
# its import name, in a Python of its own, so a broken one can't take the server with it), the device, the models.
CHECK_DISTS = ("torch", "torchaudio", "demucs", "audio-separator", "librosa", "openai-whisper", "stable-ts", "numpy", "yt-dlp")
CHECK_IMPORTS = ("torch", "torchaudio", "demucs", "audio_separator", "librosa", "whisper", "stable_whisper")


def check_tools() -> dict:
    from importlib import metadata
    versions = {}
    for d in CHECK_DISTS:
        try:
            versions[d] = metadata.version(d)
        except metadata.PackageNotFoundError:
            versions[d] = None
    code = ("import importlib, json, sys\nout = {}\nfor m in sys.argv[1:]:\n    try:\n        importlib.import_module(m); out[m] = ''\n"
            "    except BaseException as e:\n        out[m] = (type(e).__name__ + ': ' + str(e))[:300]\nprint(json.dumps(out))")
    try:
        r = subprocess.run([sys.executable, "-c", code, *CHECK_IMPORTS], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=180,
                           **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        loads = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {"python": (r.stderr or "no answer").strip()[-300:]}
    except (subprocess.TimeoutExpired, ValueError, OSError) as e:
        loads = {"python": f"{type(e).__name__}: {e}"[:300]}
    models = []
    if os.path.isdir(MODEL_DIR):
        for n in sorted(os.listdir(MODEL_DIR)):
            p = os.path.join(MODEL_DIR, n)
            size = os.path.getsize(p) if os.path.isfile(p) else sum(os.path.getsize(os.path.join(a, f)) for a, _, fs in os.walk(p) for f in fs)
            models.append({"name": n, "mb": round(size / 1e6)})
    return {"python": sys.version.split()[0], "installed": installed(), "versions": versions, "loads": loads,
            "models": models, **gpu_status()}


# The song tools the first steps show a box each for (onboard.js, TOOL_BOXES), and how each is going, as pip says it:
# getting (being collected, its files coming down), got (down: pip's on to the next), setting (pip putting them in),
# done (installed, or there already). job["pkgs"], by the name as pip writes it, lower case, _ as -. The models after
# them are lyrics-model and melody-model (_install). Read from each line whole: the log keeps only its last 160
# characters, and the page sees only its last 6 lines
TOOL_PKGS = ("torch", "torchaudio", "demucs", "audio-separator", "librosa", "openai-whisper", "stable-ts")


def _pkg_name(s: str) -> str:
    return re.split(r"[\[<>=!~;\s(]", s.strip(), maxsplit=1)[0].lower().replace("_", "-")


def _pip_line(job, line: str):
    pkgs = job.get("pkgs")
    if pkgs is None:
        return
    def put(name, state):
        if name in TOOL_PKGS and pkgs.get(name) != "done":
            pkgs[name] = state
    if m := re.match(r"Collecting (\S+)", line):
        name = _pkg_name(m.group(1))
        for k, v in pkgs.items():  # what came before it is down
            if v == "getting" and k != name:
                pkgs[k] = "got"
        put(name, "getting")
    elif m := re.match(r"Requirement already satisfied: (\S+)", line):
        put(_pkg_name(m.group(1)), "done")
    elif line.startswith("Installing collected packages:"):
        for k, v in pkgs.items():
            if v in ("getting", "got"):
                pkgs[k] = "setting"
    elif line.startswith("Successfully installed "):
        for spec in line[len("Successfully installed "):].split():
            put(spec.rsplit("-", 1)[0].lower().replace("_", "-"), "done")  # name-version


def _pip(job, args: list[str], share: tuple[float, float]) -> int:
    # pip told to write UTF-8 and read as UTF-8: its lines carry paths, and a Korean user name in one isn't the
    # code page's (the desktop app already sets PYTHONIOENCODING, which pip inherits)
    p = subprocess.Popen([sys.executable, "-m", "pip", *args, "--disable-pip-version-check", "--progress-bar", "off"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                         bufsize=1, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    n = 0
    try:
        for line in p.stdout:
            line = line.strip()
            if not line:
                continue
            n += 1
            with _jobs_lock:
                _pip_line(job, line)
                job["log"].append(line[-160:])
                job["progress"] = share[0] + (share[1] - share[0]) * min(1.0, n / 120)
    except BaseException:  # stopped reading: pip mustn't sit blocked on a full pipe, half done
        p.kill()
        p.wait()
        raise
    return p.wait()


def driver_cuda() -> tuple[int, int] | None:
    """Highest CUDA version the installed NVIDIA driver supports, from nvidia-smi's header."""
    try:
        out = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=15).stdout
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"CUDA Version:\s*(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _cuda_candidates() -> list[str]:
    drv = driver_cuda()
    if drv is None:
        return CUDA_INDEXES
    # cu128 → (12, 8); a build only runs if the driver supports at least that CUDA version
    return [i for i in CUDA_INDEXES if (int(i[2:-1]), int(i[-1])) <= drv]


def _install_cuda_torch(job, replace: bool) -> bool:
    if replace:
        _pip(job, ["uninstall", "-y", "torch", "torchvision", "torchaudio"], (0.0, 0.05))
    candidates = _cuda_candidates()
    if not candidates:
        with _jobs_lock:
            job["log"].append("The NVIDIA driver is too old for current PyTorch GPU builds (needs CUDA 12.4+). Update the driver to use the GPU.")
        return False
    for idx in candidates:
        _set(job, stage=f"Installing PyTorch for your NVIDIA GPU ({idx}, ≈2–3 GB)…")
        # torchvision from the same index: the lead-vocal package needs it, and PyPI would bring a CPU build
        if _pip(job, ["install", "torch", "torchvision", "torchaudio", "--index-url", f"https://download.pytorch.org/whl/{idx}"], (0.05, 0.6)) == 0:
            return True
        with _jobs_lock:
            job["log"].append(f"No matching {idx} build, trying an older CUDA version…")
    return False


def _install(job, gpu_only: bool = False, update: bool = False):
    global _restart_needed
    if update:
        return _update(job)
    _set(job, status="running", stage="Downloading and installing (≈3–4 GB, a few minutes)…")
    with _jobs_lock:
        job["pkgs"] = {}  # how each tool's going (_pip_line), and the two models (below)
    def model(name, state):
        with _jobs_lock:
            job["pkgs"][name] = state
    torch_was_loaded = "torch" in sys.modules
    if has_nvidia():
        ok = _install_cuda_torch(job, replace=gpu_only)
        if not ok:
            with _jobs_lock:
                job["log"].append("Couldn’t get a CUDA build of PyTorch; using the CPU build instead.")
            if gpu_only:
                raise RuntimeError("No CUDA build of PyTorch matched this system. Separation will keep using the CPU.")
    if not gpu_only:
        _set(job, stage="Installing Demucs, librosa and Whisper…")
        if _pip(job, ["install", "-r", os.path.join(ROOT, "requirements-stems.txt")], (0.6, 0.9)) != 0:
            raise RuntimeError("Installing failed. The last lines of the log above say why.")
    importlib.invalidate_caches()
    if not gpu_only:
        try:  # the lyrics model now rather than at the first song (it's fetched then if this fails)
            model("lyrics-model", "getting")
            _fetch_whisper(job, (0.9, 0.99))
            model("lyrics-model", "done")
        except Exception as e:  # noqa: BLE001
            model("lyrics-model", "later")
            with _jobs_lock:
                job["log"].append(f"The lyrics model will be downloaded with the first song ({e}).")
        try:  # and the melody's pitch tracker (≈180 MB)
            model("melody-model", "getting")
            _fetch_rmvpe(job, (0.99, 1.0))
            model("melody-model", "done")
        except Exception as e:  # noqa: BLE001
            model("melody-model", "later")
            with _jobs_lock:
                job["log"].append(f"The melody model will be downloaded with the first song ({e}).")
    if torch_was_loaded:  # the old PyTorch is already in memory; a fresh start picks up the new one
        _restart_needed = True


def _update(job):
    """start_install(update=True): requirements-stems.txt but PyTorch, upgraded (only-if-needed for what they need),
    then the models fetched if they're missing; a restart wanted once anything new's in and the old's in memory."""
    global _restart_needed
    _set(job, status="running", stage="Updating the song tools…")
    with _jobs_lock:
        job["pkgs"] = {}
    loaded = any(m in sys.modules for m in ("torch", "demucs", "whisper", "librosa"))
    with open(os.path.join(ROOT, "requirements-stems.txt"), encoding="utf-8") as f:
        wanted = [ln for ln in (x.split("#", 1)[0].strip() for x in f) if ln and _pkg_name(ln) not in ("torch", "torchaudio")]
    req = os.path.join(DATA, ".tools-update.txt")
    with open(req, "w", encoding="utf-8") as f:
        f.write("\n".join(wanted) + "\n")
    try:
        before = len(job["log"])
        if _pip(job, ["install", "-U", "--upgrade-strategy", "only-if-needed", "-r", req], (0.02, 0.9)) != 0:
            raise RuntimeError("Updating failed. The last lines of the log say why.")
        changed = any(ln.startswith("Successfully installed ") for ln in job["log"][before:])
    finally:
        with contextlib.suppress(OSError):
            os.remove(req)
    importlib.invalidate_caches()
    for name, fetch, share in (("lyrics-model", _fetch_whisper, (0.9, 0.97)), ("melody-model", _fetch_rmvpe, (0.97, 1.0))):
        try:
            fetch(job, share)
            with _jobs_lock:
                job["pkgs"][name] = "done"
        except Exception as e:  # noqa: BLE001
            with _jobs_lock:
                job["pkgs"][name] = "later"
                job["log"].append(f"{name}: {e}")
    _set(job, update=True, changed=changed)  # (Settings says: up to date, or updated)
    if changed and loaded:  # the old versions are in memory: a fresh start takes up the new ones
        _restart_needed = True


# ---------- library ----------
def _song_dir(song_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{12}", song_id or ""):
        raise ValueError("Unknown song.")
    return os.path.join(LIB, song_id)


_meta_lock = threading.Lock()


def _retry(fn, *args):
    """fn(*args), tried again for a moment while Windows says the file is busy: a file open in another thread can't be
    replaced, and one being replaced can't be opened."""
    for i in range(40):
        try:
            return fn(*args)
        except PermissionError:
            if i == 39:
                raise
            time.sleep(0.025)


def _write_json(path: str, data, **kw):
    """Write a json file whole or not at all: to a temporary file first, then renamed over the old one. Read at any
    moment, or after the app stopped halfway, it's the old file or the new one, never a part of one."""
    tmp = f"{path}.{secrets.token_hex(4)}.part"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, **kw)
        _retry(os.replace, tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _load_json(path: str):
    def load():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return _retry(load)


def _read_meta(folder: str) -> dict:
    path = os.path.join(folder, "meta.json")
    if not os.path.isfile(path):
        raise ValueError("Unknown song.")
    return _load_json(path)


def _update_meta(folder: str, **kw):
    """Change some fields of meta.json, leaving the rest as they are on disk now."""
    with _meta_lock:
        meta = _read_meta(folder)
        meta.update(kw)
        _write_json(os.path.join(folder, "meta.json"), meta, ensure_ascii=False)


# ---------- settings ----------
# The page's settings (language, colour, mic, each song's key and tempo…), kept beside the app in settings.json so
# they're the same in every tab and browser, at whatever port the app runs. A change is sent as the keys it touches,
# merged here, so two tabs changing different settings don't undo each other.
SETTINGS = os.path.join(DATA, "settings.json")
_settings_lock = threading.Lock()


def get_settings() -> dict:
    try:
        data = _load_json(SETTINGS) if os.path.isfile(SETTINGS) else {}
    except ValueError:
        data = {}  # damaged: start again
    return data if isinstance(data, dict) else {}


def set_settings(changes) -> dict:
    """Merge {key: value} into the settings (a value of None drops the key); returns them all."""
    if not isinstance(changes, dict) or not all(isinstance(k, str) and re.fullmatch(r"\w{1,64}", k) for k in changes):
        raise ValueError("Send the settings as {name: value}.")
    with _settings_lock:
        data = get_settings()
        for k, v in changes.items():
            if v is None:
                data.pop(k, None)
            else:
                data[k] = v
        if len(json.dumps(data)) > 500_000:
            raise ValueError("That's more settings than there's room for.")
        _write_json(SETTINGS, data, ensure_ascii=False)
        return data


# ---------- a beta's songs, brought in ----------
# The desktop app keeps what's yours in its own folder; a copy run from its files (the beta) kept it beside them. Picked
# in Settings (Import beta library), that folder's are copied in: the songs not here yet (their rendered keys left
# behind, made again when asked for), the settings not set here yet, the models not downloaded here yet. The beta's
# folder stays as it was.
_import: dict = {"status": "idle"}  # running: {done, total}; done: {songs, settings}; error: {error}; covers: the songs in so far with one
_import_lock = threading.Lock()


def _beta_folders(path) -> tuple[str, str]:
    """(its library, the folder its settings and models are in) from the folder picked: the beta's own, or its library."""
    path = os.path.abspath(str(path or "")) if path else ""
    if path and os.path.isdir(os.path.join(path, "library")):
        return os.path.join(path, "library"), path
    if path and os.path.isdir(path) and any(os.path.isfile(os.path.join(path, d, "meta.json")) for d in os.listdir(path)):
        return path, os.path.dirname(path)
    raise ValueError("No Pitchroom songs in that folder.")


def import_state() -> dict:
    with _import_lock:
        return {k: list(v) if isinstance(v, list) else v for k, v in _import.items()}


def start_import(path) -> dict:
    src_lib, src = _beta_folders(path)
    if os.path.normcase(src_lib) == os.path.normcase(LIB):
        raise ValueError("That’s this app’s own library.")
    songs = [d for d in sorted(os.listdir(src_lib)) if re.fullmatch(r"[0-9a-f]{12}", d)
             and os.path.isfile(os.path.join(src_lib, d, "meta.json")) and not os.path.exists(os.path.join(LIB, d))]
    models = os.path.join(src, "models")
    models = [n for n in sorted(os.listdir(models)) if not os.path.exists(os.path.join(MODEL_DIR, n))] if os.path.isdir(models) else []
    with _import_lock:
        if _import["status"] == "running":
            raise ValueError("Already importing.")
        _import.clear()
        _import.update(status="running", done=0, total=len(songs) + len(models), covers=[])
    threading.Thread(target=_import_run, args=(src_lib, src, songs, models), daemon=True).start()
    return import_state()


def _import_run(src_lib: str, src: str, songs: list[str], models: list[str]):
    stage = os.path.join(DATA, ".import")  # each copied whole here, then moved in: one half copied is never taken for one

    def bring(a: str, to: str):
        b = os.path.join(stage, os.path.basename(a))
        if os.path.isdir(a):
            shutil.copytree(a, b, ignore=shutil.ignore_patterns("keys", "*.part"))
        else:
            shutil.copy2(a, b)
        os.replace(b, os.path.join(to, os.path.basename(a)))
        with _import_lock:
            _import["done"] += 1

    try:
        shutil.rmtree(stage, ignore_errors=True)
        for d in (stage, LIB, MODEL_DIR):
            os.makedirs(d, exist_ok=True)
        for d in songs:
            bring(os.path.join(src_lib, d), LIB)
            if os.path.isfile(os.path.join(LIB, d, "cover.jpg")):  # (the first steps float it on the water)
                with _import_lock:
                    _import["covers"].append(d)
        for n in models:
            bring(os.path.join(src, "models", n), MODEL_DIR)
        old = os.path.join(src, "settings.json")
        old = _load_json(old) if os.path.isfile(old) else {}
        here, add = get_settings(), {}
        for k, v in (old.items() if isinstance(old, dict) else ()):
            if k not in here:
                add[k] = v
            elif isinstance(v, dict) and isinstance(here[k], dict) and v.keys() - here[k].keys():  # each song's key and tempo…
                add[k] = {**v, **here[k]}
        if add:
            set_settings(add)
        with _import_lock:
            _import.update(status="done", songs=len(songs), settings=len(add))
    except Exception as e:  # noqa: BLE001  (what's in is in; the rest can be tried again)
        with _import_lock:
            _import.update(status="error", error=f"Couldn’t copy: {e}")
    finally:
        shutil.rmtree(stage, ignore_errors=True)


_backfilled: set[str] = set()


def library() -> list[dict]:
    """Every song's meta.json, newest first, with split: whether it has lead.mp3 and backing.mp3. Songs whose lead
    vocal was separated before backing.mp3 was saved get theirs made in the background (a few seconds each)."""
    out = []
    if os.path.isdir(LIB):
        for d in os.listdir(LIB):
            folder = os.path.join(LIB, d)
            if not os.path.isfile(os.path.join(folder, "meta.json")):
                continue
            try:
                meta = _read_meta(folder)
                if not isinstance(meta, dict) or not isinstance(meta.get("title"), str) or not isinstance(meta.get("stems"), list):
                    raise ValueError("fields missing")
            except (OSError, ValueError) as e:  # one damaged song shouldn't hide the others
                print(f"Skipped library/{d}: its meta.json can't be read ({e})", file=sys.stderr)
                continue
            if meta.get("adding"):
                with _jobs_lock:
                    going = any(j.get("songId") == d and j["kind"] == "separate" and (j["status"] in ("queued", "running") or _stopped(j)) for j in _jobs.values())
                if going:
                    continue
                meta.pop("adding", None)  # (cut off: the app closed meanwhile; in as it is)
            meta["split"] = _has_split(folder)
            dividing = _jobs.get(_other_jobs.get(d, ""))  # its Other being divided (start_other): the job, for a page opened meanwhile to follow
            if dividing and dividing["status"] in ("queued", "running"):
                meta["dividing"] = dividing["id"]
            if _upgrading["id"] == d:  # being brought up to date (start_upgrades): how far it's got
                up = get_job(_upgrading["job"]) or {"status": "queued"}  # (no job yet: it's next, giving way)
                meta["upgrade"] = 1.0 if up.get("status") not in ("queued", "running") else round(up.get("progress") or 0, 3)
            elif _timing_run and _outdated_seen(folder):  # its turn still to come in the update going through them
                meta["pending"] = True
            if not meta["split"] and os.path.isfile(os.path.join(folder, "lead.mp3")) and d not in _backfilled:
                _backfilled.add(d)
                threading.Thread(target=_ensure_split, args=(folder,), daemon=True).start()
            if _lookup_wanted(meta):
                _want_lookup(d)
            elif _album_wanted(meta):  # looked up before albums were kept: its album alone
                _want_album(d)
            c = meta.get("cover")
            if isinstance(c, dict) and "hash" not in c and not c.get("none"):
                _want_extras(d)
            out.append(meta)
    return sorted(out, key=lambda m: m.get("created", 0), reverse=True)


# What a song being added has in its folder before its meta.json (_pipeline): its download (yt-dlp's own files too), its
# tracks, its melody, and files still being written
_ADDING_FILES = re.compile(r"source\..+|[\w-]+\.mp3|melody\.json|.+\.part")


def sweep_unfinished():
    """A song whose adding was cut off (the app quit or closed meanwhile) leaves a folder with no meta.json, which
    library() never lists and nothing else removes: removed as the server starts, if all it holds is what an add writes
    (_ADDING_FILES: never takes or notes) and nothing in it changed within the hour (another server on the same data
    could still be adding it)."""
    try:
        names = os.listdir(LIB)
    except OSError:
        return
    now = time.time()
    for d in names:
        folder = os.path.join(LIB, d)
        if not re.fullmatch(r"[0-9a-f]{12}", d) or not os.path.isdir(folder) or os.path.exists(os.path.join(folder, "meta.json")):
            continue
        try:
            files = [os.path.join(at, f) for at, _, fs in os.walk(folder) for f in fs]
            newest = max([os.path.getmtime(folder)] + [os.path.getmtime(p) for p in files])
        except OSError:
            continue
        if now - newest >= 3600 and all(_ADDING_FILES.fullmatch(os.path.basename(p)) for p in files):
            shutil.rmtree(folder, ignore_errors=True)
            print(f"Removed library/{d}: a song whose adding was cut off (it had no meta.json)", file=sys.stderr)


# A cover saved before there were these (or since): its small copy, colour and BlurHash (covers.extras), made in the
# background one at a time (two ffmpeg runs, about a tenth of a second) so the listing doesn't wait, into meta.json's
# cover as thumb (its size), tone and hash; the next listing has them.
_extras_line: list[str] = []
_extras_lock = threading.Lock()


def _want_extras(song_id: str):
    with _extras_lock:
        if song_id in _extras_line:
            return
        _extras_line.append(song_id)
        if len(_extras_line) == 1:
            threading.Thread(target=_extras_worker, daemon=True).start()


def _extras_worker():
    import covers
    while True:
        with _extras_lock:
            if not _extras_line:
                return
            song_id = _extras_line[0]
        folder = _song_dir(song_id)
        try:
            at = (_read_meta(folder).get("cover") or {}).get("at")
            x = covers.extras(ffmpeg_exe(), folder)
            x = dict(x, thumb=covers.THUMB) if x else {"none": True}  # (none: not tried again on every listing)
            with _meta_lock:
                disk = _read_meta(folder)
                if isinstance(disk.get("cover"), dict) and disk["cover"].get("at") == at:  # still the cover it was made from
                    disk["cover"].update(x)
                    _write_json(os.path.join(folder, "meta.json"), disk, ensure_ascii=False)
        except (OSError, ValueError) as e:  # deleted meanwhile, or unreadable: the cover shows as it is
            print(f"Couldn't make library/{song_id}'s small cover: {e}", file=sys.stderr)
        with _extras_lock:
            _extras_line.pop(0)
            if not _extras_line:
                return


# What a song is (covers.py), looked up one song at a time in the background: as it's added, and for the songs added
# before (or while offline, or with a cover saved smaller than covers.SIZE) as the library is listed. In meta.json:
#   title        the record's title (or "… (Cover)"), once found; unless the song was renamed ("named")
#   artist       the record's artist, or a cover's singer; "" when not known; absent until looked up
#   sourceTitle  the video's or file's own title, which lyrics and covers are looked for by
#   cover        {"from": "file", "itunes", "deezer" or "youtube", "at", "px"} once cover.jpg is saved, None when
#                there's none to be had; with thumb, tone and hash (cover-96.jpg, its colour, a BlurHash: _want_extras)
#   album        the record's album (covers.album_name), or a file's own; "" when not known (a cover: the record is the
#                song it covers, not this one's); absent till looked up (songs from before it: _want_album)
_lookup_line: list[str] = []
_lookup_asked: set[str] = set()
_lookup_lock = threading.Lock()


def _lookup_wanted(meta: dict) -> bool:
    import covers
    c = meta.get("cover", False)
    # named from before covers.own_name: by the record's translation of its own name (a link's, not renamed since; a
    # file's own tags name it as they are)
    translated = (not meta.get("named") and not meta.get("picked") and bool(re.match(r"^https?://", meta.get("source") or ""))
                  and bool(covers.own_name(meta.get("sourceTitle") or "", meta.get("title") or "")))
    return "artist" not in meta or translated or (c is not None and (not c or c.get("px", 0) < covers.SIZE))


def _want_lookup(song_id: str):
    with _lookup_lock:
        if song_id in _lookup_asked:
            return
        _lookup_asked.add(song_id)
        _lookup_line.append(song_id)
        if len(_lookup_line) == 1:
            threading.Thread(target=_lookup_worker, daemon=True).start()


def _looked_up(song_id: str, wait: float = 30.0):
    """Wait (wait seconds at most) while a song is waiting to be looked up or being looked up."""
    end = time.time() + wait
    while time.time() < end:
        with _lookup_lock:
            if song_id not in _lookup_line:
                return
        time.sleep(0.25)


def _lookup_worker():
    while True:
        with _lookup_lock:
            if not _lookup_line:
                return
            song_id = _lookup_line[0]
        try:
            _look_up(song_id)
        except Exception as e:  # noqa: BLE001  (the song works without; it's looked up again next time)
            print(f"Couldn't look up library/{song_id}: {e}", file=sys.stderr)
        with _lookup_lock:
            _lookup_line.pop(0)
            if not _lookup_line:
                return
        time.sleep(1)  # the sites ask for a few searches a second at most


def on_path(d: str):
    """Put a folder at the front of PATH, once: it's asked for on every download, and a PATH grown past 32767
    characters can't be set on Windows."""
    have = [os.path.normcase(os.path.normpath(x)) for x in os.environ.get("PATH", "").split(os.pathsep) if x]
    if os.path.normcase(os.path.normpath(d)) not in have:
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")


def deno_on_path():
    """yt-dlp needs a JavaScript runtime for YouTube: the `deno` package's, put on PATH. It's beside this Python in a
    copy run from source; in the desktop app (a venv over its own Python) it's in that Python's scripts folder."""
    exe = "deno" + (".exe" if os.name == "nt" else "")
    base = {"base": sys.base_prefix, "platbase": sys.base_prefix}
    for d in (os.path.dirname(sys.executable), sysconfig.get_path("scripts"), sysconfig.get_path("scripts", vars=base)):
        if os.path.isfile(os.path.join(d, exe)):
            on_path(d)
            return


def _channel(url: str) -> str:
    """Who put a video up (its channel), asked of YouTube; "" if it can't be had."""
    import yt_dlp
    deno_on_path()
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
    except Exception:  # noqa: BLE001
        return ""
    return info.get("channel") or info.get("uploader") or ""


def find(url: str) -> dict:
    """What a YouTube link is, before it's added (onboarding's first song) and with nothing but the base packages: its
    video's title, length, channel and picture (yt-dlp, nothing downloaded), then the record it most likely is
    (covers.online, as _look_up names a song once it's in): {title, artist, art (the album's, or the video's picture),
    square (art is an album's), video (its own title), duration}."""
    import covers
    import lyrics
    import yt_dlp
    deno_on_path()
    if vid := _video_id(url):  # the video alone: a link from a mix or a playlist (&list=…&index=…) is read as the playlist, with no title
        url = "https://www.youtube.com/watch?v=" + vid
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
    except Exception as e:  # noqa: BLE001
        raise ValueError("Couldn’t find that video.") from e
    own, dur = info.get("title") or "", float(info.get("duration") or 0)
    channel, thumb = info.get("channel") or info.get("uploader") or "", covers.youtube(url) or info.get("thumbnail") or ""
    cover = covers.is_cover(own)
    record, seen = None, []
    with contextlib.suppress(RuntimeError):
        got = covers.search_records(own, dur, "", cover=cover, channel="" if cover else channel, least=3)  # (3 to pick from, at least)
        record, seen = got["pick"], got["seen"]
    if cover:  # a cover: the song it covers, sung by whoever the title says, or the channel
        song = lyrics.split_title(covers.COVER.sub(" ", covers.COVER_BY.sub(" ", own)))[1] or own
        name = (f"{(record or {}).get('track') or song} (Cover)", covers.cover_by(own) or channel)
    elif record:
        name = (covers.own_name(own, record["track"], record["artist"]) or record["track"], record["artist"])
    else:
        artist, song = lyrics.split_title(own)
        name = (song or own, artist or channel)
    square = bool(record and record.get("art") and not cover)
    return {"title": name[0][:TITLE_MAX], "artist": name[1][:TITLE_MAX], "art": record["art"] if square else thumb, "square": square,
            "video": own, "duration": round(dur), **_candidates(own, thumb, record, seen, cover, channel)}


CANDIDATES = 4  # records a song's row offers to pick from, besides its video's own name (3 at least, where seen)


def _candidates(own: str, thumb: str, record: dict | None, seen: list[dict], cover: bool, channel: str) -> dict:
    """The records a link could be, to pick from (the drawer's picker): the one taken first, then the likeliest others,
    CANDIDATES in all where there are as many; each {title (as it'd be named), artist, album, art, duration, pct (how
    sure, %), pick (the one taken), record (what's sent back to pick it: pick_record)}; and own, its video's own name,
    with how sure it is that it's none of them (pct)."""
    import covers
    import lyrics
    p, none = covers.confidence(seen, record) if seen else ([], 1.0)
    order = sorted(range(len(seen)), key=lambda i: -p[i])
    if record is not None:
        first = next((i for i in order if seen[i]["artist"] == record["artist"] and seen[i]["track"] == record["track"]), None)
        if first is not None:
            order.remove(first)
            order.insert(0, first)
    out = []
    for i in order[:CANDIDATES]:
        r = seen[i]
        title = f"{r['track']} (Cover)" if cover else covers.own_name(own, r["track"], r["artist"]) or r["track"]
        out.append({"title": title[:TITLE_MAX], "artist": r["artist"][:TITLE_MAX], "album": covers.album_name(r.get("album") or "")[:TITLE_MAX],
                    "art": r.get("art") or "", "duration": round(r["duration"] or 0), "pct": round(100 * p[i]),
                    "pick": record is not None and i == order[0],
                    "record": {k: r.get(k) for k in ("artist", "track", "album", "art", "duration", "site")}})
    artist, song = lyrics.split_title(own)
    return {"candidates": out, "own": {"title": (song or own)[:TITLE_MAX], "artist": (artist or channel)[:TITLE_MAX], "art": thumb,
                                       "pct": round(100 * none), "pick": record is None}}


# A record picked for a song being added, of the candidates its row offers (find's "candidates"; the drawer's picker),
# or its video's own name ({"own": True}): kept on its job till the song's in its folder, then in its meta ("picked"),
# and its lookup takes it instead of searching (_look_up). Picked once it's named: named again with it (_repick).
PICK_ART = re.compile(r"^https://[\w.-]+\.(?:mzstatic\.com|dzcdn\.net)/")  # (a picked record's art: only the stores' own)


def _clean_pick(rec) -> dict:
    if isinstance(rec, dict) and rec.get("keep"):
        return {"keep": True}  # (the name it has, as it was found: a paused one with nothing else to pick from)
    if rec is None or (isinstance(rec, dict) and rec.get("own")):
        return {"own": True}
    if not isinstance(rec, dict):
        raise ValueError("Pick a song.")
    out = {k: " ".join(str(rec.get(k) or "").split())[:TITLE_MAX] for k in ("artist", "track", "album", "site")}
    if not out["artist"] or not out["track"]:
        raise ValueError("Pick a song.")
    art = str(rec.get("art") or "")
    out["art"] = art if PICK_ART.match(art) else ""
    try:
        out["duration"] = float(rec.get("duration") or 0)
    except (TypeError, ValueError):
        out["duration"] = 0.0
    return out


def pick_record(job_id: str, rec) -> str:
    """A song being added, told which record it is (or that it's its video's own name): see PICK_ART. One stopped to
    be asked (needPick) goes on to its lyrics, by that name; one stopped wanting its lyrics (needLyrics) looks for
    them again by it, as one whose lyrics were found by its old name does (_relyric)."""
    rec = _clean_pick(rec)
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job["kind"] != "separate":
            raise ValueError("Unknown job.")
        job["pick"] = rec
        song_id = job.get("songId")
        resume = bool(song_id) and job["status"] == "done" and _stopped(job)
        if resume:
            job.update(status="running", needPick=False, needLyrics=False, lyricsError=None, lyricsFrom=0.0)
    if resume:
        def body():
            try:
                _repick(song_id, rec)
                _lyrics_phase(job, song_id, None)
            finally:
                _set(job, status="done", progress=1.0, stage="Done")
        threading.Thread(target=body, daemon=True).start()
        return "running"
    if song_id:
        low = bool(job.get("low"))
        threading.Thread(target=lambda: _repick(song_id, rec) and _relyric(song_id, low), daemon=True).start()
    return "ok"


def _relyric(song_id: str, low: bool = False):
    """A song renamed by a pick (its title or artist changed: _repick), its lyrics found (or not) by its old name:
    looked for again by the new one, once any finding of them going on is done (however long it waits its turn).
    Not lyrics pasted or let go, nor a cover's (looked for by its video's title, which a pick doesn't change)."""
    import covers
    folder = os.path.join(LIB, song_id)
    while True:
        running = get_job(_lyrics_jobs.get(song_id, ""))
        if not (running and running["status"] in ("queued", "running")):
            break
        if not os.path.isfile(os.path.join(folder, "meta.json")):
            return  # deleted meanwhile
        time.sleep(1)
    try:
        meta = _read_meta(folder)
        data = _load_json(os.path.join(folder, "lyrics.json")) if os.path.isfile(os.path.join(folder, "lyrics.json")) else None
    except (OSError, ValueError):
        return
    if data is None or covers.is_cover(meta.get("title") or "") or (data.get("source") or {}).get("site") == "pasted" or data.get("dropped"):
        return  # none yet (they'll be looked for by the new name), a cover's, pasted, or let go
    with contextlib.suppress(ValueError):
        start_lyrics(song_id, None, low=low)


def _job_pick(song_id: str) -> dict | None:
    with _jobs_lock:
        return next((j["pick"] for j in _jobs.values() if j.get("songId") == song_id and j.get("pick")), None)


def _repick(song_id: str, rec: dict) -> bool:
    """Named as picked (a "keep": as it is). True when that changed its name (its title or artist)."""
    if rec.get("keep"):
        return False
    try:
        before = _read_meta(_song_dir(song_id))
        _look_up(song_id, force=True, pick=rec)
        after = _read_meta(_song_dir(song_id))
        return (before.get("title"), before.get("artist")) != (after.get("title"), after.get("artist"))
    except Exception as e:  # noqa: BLE001
        print(f"Couldn't name library/{song_id} as picked: {e}", file=sys.stderr)
        return False


_naming: dict[str, threading.Lock] = {}  # a song's naming, one at a time: a pick made while it's searching waits, then wins


def _look_up(song_id: str, force: bool = False, pick: dict | None = None):
    """pick: written into its meta first, under the same lock (picks one after another: the last one names it)."""
    with _lookup_lock:
        lock = _naming.setdefault(song_id, threading.Lock())
    with lock:
        if pick is not None:
            with _meta_lock:
                path = os.path.join(LIB, song_id, "meta.json")
                if not os.path.isfile(path):
                    return
                meta = _load_json(path)
                meta["picked"] = pick
                _write_json(path, meta, ensure_ascii=False)
        _look_up_now(song_id, force)


def _look_up_now(song_id: str, force: bool):
    import covers
    import lyrics
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not force and not _lookup_wanted(meta):
        return
    if meta.get("coverOf"):  # a cover kept under its song: who sings it, and its video's picture
        return _name_cover(folder, meta)
    picked = meta.get("picked") or _job_pick(song_id)
    if picked and picked.get("keep"):
        picked = None  # (kept as found: searched as ever)
    own, dur = meta.get("sourceTitle") or meta["title"], float(meta["duration"])
    out, art, name, record, failed = os.path.join(folder, "cover.jpg"), None, None, None, None
    src = _saved(folder, "source")
    from_link = bool(re.match(r"^https?://", meta.get("source") or ""))
    cover = covers.is_cover(own)
    file_album = ""
    if src and not from_link:  # an uploaded file: its own name, album and picture, if it has them
        path = os.path.join(folder, src)
        t = covers.tags(ffmpeg_exe(), path)
        file_album = t.get("album", "")
        if t.get("title"):
            name = (t["title"], t.get("artist", ""))
        if (i := covers.attached(ffmpeg_exe(), path)) is not None and covers.save(ffmpeg_exe(), path, out, stream=i):
            art = "file"
    tagged = bool(name)  # a file's own tags name it as it is, a cover or not
    hint = f"{name[1]} {name[0]}" if name else ""
    if not hint:
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            s = _load_json(os.path.join(folder, "lyrics.json")).get("source") or {}
            hint = f"{s['artist']} {s['track']}" if s.get("artist") else ""
    # a title that's the song's name alone: whose channel it's on may say whose song it is
    channel = meta.get("channel") or ""
    if from_link and not cover and not hint and not lyrics.split_title(own)[0] and not channel:
        channel = _channel(meta["source"])
    sure = None  # how sure it is of the record taken (or, none taken, that it's none of them): a link's, for ASK_AT
    if picked:  # picked from its candidates: that record, or its video's own name; nothing searched
        record = None if picked.get("own") else picked
    else:
        try:
            got = covers.search_records(own, dur, hint, cover=cover, channel="" if cover else channel)
            record = got["pick"]
            if from_link and not tagged and got["seen"]:
                p, none = covers.confidence(got["seen"], record)
                sure = next((p[i] for i, r in enumerate(got["seen"]) if record and r["artist"] == record["artist"] and r["track"] == record["track"]), none)
        except RuntimeError as e:
            failed = e
    if record and not name:
        name = (covers.own_name(own, record["track"], record["artist"]) or record["track"], record["artist"])
    if cover and not tagged:  # the song it covers, sung by: whoever the title says, or the artist before " - " if
        # that isn't the record's, or the channel
        song = name[0] if name else lyrics.split_title(covers.COVER.sub(" ", covers.COVER_BY.sub(" ", own)))[1] or own
        before = lyrics.split_title(own)[0]
        singer = covers.cover_by(own) or (before if before and not lyrics._words(before) & lyrics._words(record["artist"] if record else "") else "")
        if not singer and from_link:
            singer = channel or _channel(meta["source"])
        name = (f"{song} (Cover)", singer)
    if not art and record and record.get("art") and not (cover and from_link):
        with contextlib.suppress(RuntimeError):
            if (data := covers.fetch(record["art"])) and covers.save(ffmpeg_exe(), data, out):
                art = record["site"]
    if not art and from_link and (url := covers.youtube(meta["source"])):
        with contextlib.suppress(RuntimeError):
            if (data := covers.fetch(url)) and covers.save(ffmpeg_exe(), data, out, letterboxed=True):
                art = "youtube"
    if failed and not record:
        raise failed  # couldn't ask: left to look up again
    if not name:
        artist, song = lyrics.split_title(own)
        # (its video's own name picked: as the picker showed it, the channel's for an artist the title doesn't give)
        name = (song or own, artist or (channel if picked and picked.get("own") else ""))
    # its album: the file's own, else the record's; a cover's record is the song it covers, not this one's (tagged or not)
    album = file_album or ("" if cover else covers.album_name((record or {}).get("album", "")))
    with _meta_lock:  # read again: renamed meanwhile, the new name stays
        path = os.path.join(folder, "meta.json")
        if not os.path.isfile(path):
            return  # deleted meanwhile
        meta = _load_json(path)
        meta.update(sourceTitle=own, artist=name[1][:TITLE_MAX], album=album[:TITLE_MAX],
                    cover={"from": art, "at": round(time.time()), "px": covers.SIZE} if art else None)
        if channel and not meta.get("channel"):
            meta["channel"] = channel
        if cover and not tagged and record:
            meta["covered"] = record["artist"][:TITLE_MAX]  # whose song it's a cover of (_its_song)
        if picked:
            meta["picked"] = picked
            meta.pop("sure", None)
        elif sure is not None:
            meta["sure"] = round(sure, 3)
        if not meta.get("named") or picked:  # (a pick's the user's word too: it names it)
            meta["title"] = name[0][:TITLE_MAX]
        _write_json(path, meta, ensure_ascii=False)


def _name_cover(folder: str, meta: dict):
    """A cover kept under its song (meta "coverOf", see COVER_LEAD): the song's title stays its own; its artist is who
    sings this one, as its video's title says ("cover by …", or the name before " - " where that isn't the song's
    artist), else its channel; its picture the video's. No record's looked for: that's the song's, not this one's."""
    import covers
    import lyrics
    own, channel = meta.get("sourceTitle") or meta["title"], meta.get("channel") or ""
    try:
        song = _read_meta(_song_dir(meta["coverOf"]))
    except (OSError, ValueError):
        song = {}  # (its song deleted meanwhile: named as it is)
    before = lyrics.split_title(own)[0]
    singer = covers.cover_by(own) or (before if before and not lyrics._words(before) & lyrics._words(song.get("artist") or "") else "")
    if not singer:
        singer = channel or _channel(meta.get("source") or "")
    art = None
    if url := covers.youtube(meta.get("source") or ""):
        with contextlib.suppress(RuntimeError):
            if (data := covers.fetch(url)) and covers.save(ffmpeg_exe(), data, os.path.join(folder, "cover.jpg"), letterboxed=True):
                art = "youtube"
    with _meta_lock:
        path = os.path.join(folder, "meta.json")
        if not os.path.isfile(path):
            return  # deleted meanwhile
        meta = _load_json(path)
        meta.update(sourceTitle=own, artist=singer[:TITLE_MAX], album="", named=True,
                    cover={"from": art, "at": round(time.time()), "px": covers.SIZE} if art else None)
        if song.get("title"):
            meta["title"] = song["title"]
        _write_json(path, meta, ensure_ascii=False)


# The album of a song looked up before albums were kept (the library's Album view): that alone, in a line of its own
# that gives way to new songs' lookups (it waits while any's in _lookup_line, so they never wait behind it or meet a
# site's limit it ran into), one song every ALBUM_GAP s, gently for the sites. Nothing else of it changes: not its
# title (a renamed one's least), its artist or its cover. A file's from its own tag, if it has one; a cover's is "";
# else the record searched for again (as _look_up would), taken only if it's by the artist the song has (so it's this
# song's album). The sites out of reach: nothing written, so it's asked again the next time the server starts.
ALBUM_GAP = 6.0
_album_line: list[str] = []
_album_asked: set[str] = set()
_album_lock = threading.Lock()


def _album_wanted(meta: dict) -> bool:
    return "artist" in meta and "album" not in meta and not _lookup_wanted(meta)  # (a lookup to come keeps it itself)


def _want_album(song_id: str):
    with _album_lock:
        if song_id in _album_asked:
            return
        _album_asked.add(song_id)
        _album_line.append(song_id)
        if len(_album_line) == 1:
            threading.Thread(target=_album_worker, daemon=True).start()


def _album_worker():
    while True:
        with _album_lock:
            if not _album_line:
                return
            song_id = _album_line[0]
        while True:  # a song being added, or others being looked up: theirs first
            with _lookup_lock:
                if not _lookup_line:
                    break
            time.sleep(1)
        try:
            _album_only(song_id)
        except Exception as e:  # noqa: BLE001  (the song works without; asked again the next time the server starts)
            print(f"Couldn't find library/{song_id}'s album: {e}", file=sys.stderr)
        with _album_lock:
            _album_line.pop(0)
            if not _album_line:
                return
        time.sleep(ALBUM_GAP)


def _album_only(song_id: str):
    import covers
    import lyrics
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not _album_wanted(meta):
        return
    own, dur = meta.get("sourceTitle") or meta["title"], float(meta.get("duration") or 0)
    src = _saved(folder, "source")
    album = ""
    if src and not re.match(r"^https?://", meta.get("source") or ""):  # an uploaded file: its own tag first
        album = covers.tags(ffmpeg_exe(), os.path.join(folder, src)).get("album", "")
    if not album and not covers.is_cover(own) and meta.get("artist"):
        hint = ""
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            s = _load_json(os.path.join(folder, "lyrics.json")).get("source") or {}
            hint = f"{s['artist']} {s['track']}" if s.get("artist") else ""
        if not hint and not meta.get("named"):  # (a renamed song's title is yours, not the record's: not searched by)
            hint = f"{meta['artist']} {meta['title']}"
        record = covers.online(own, dur, hint, cover=False, channel=meta.get("channel") or "")  # (out of reach: raised, nothing written)
        if record and lyrics._words(record.get("artist") or "") & lyrics._words(meta["artist"]):
            album = covers.album_name(record.get("album") or "")
    with _meta_lock:  # read again: only its album added, if it's still without one
        path = os.path.join(folder, "meta.json")
        if not os.path.isfile(path):
            return
        disk = _load_json(path)
        if "album" in disk:
            return
        disk["album"] = album[:TITLE_MAX]
        _write_json(path, disk, ensure_ascii=False)


def _covers_of(song_id: str) -> list[str]:
    """The covers kept under a song: the ids of the songs whose meta's "coverOf" is it."""
    out = []
    for d in os.listdir(LIB) if os.path.isdir(LIB) else []:
        try:
            if _load_json(os.path.join(LIB, d, "meta.json")).get("coverOf") == song_id:
                out.append(d)
        except (OSError, ValueError, AttributeError):
            continue
    return out


def delete_song(song_id: str):
    """A song goes with the covers kept under it (the page asks first, saying so); a cover goes alone."""
    folder = _song_dir(song_id)
    for d in _covers_of(song_id):
        shutil.rmtree(os.path.join(LIB, d), ignore_errors=True)
    shutil.rmtree(folder, ignore_errors=True)


TITLE_MAX = 200


def rename_song(song_id: str, title) -> str:
    """Give a song a new title. Runs of whitespace (line breaks too) become one space, since a title is a single line
    of text, and it's cut to TITLE_MAX characters. Returns the title as saved."""
    folder = _song_dir(song_id)
    if not isinstance(title, str):
        raise ValueError("Send the new title as text.")
    title = " ".join(title.split())[:TITLE_MAX].rstrip()
    if not title:
        raise ValueError("A song needs a title.")
    _update_meta(folder, title=title, named=True)  # not named again by what it's found to be
    for d in _covers_of(song_id):  # its covers go by its title
        with contextlib.suppress(OSError, ValueError):
            _update_meta(os.path.join(LIB, d), title=title)
    return title


# ---------- separation pipeline ----------
def start_youtube(url: str, model: str, find=None, low: bool = False, name=None, ask: bool = True, cover_of=None) -> str:
    """A song from a link. find: {artist, title, duration} for a playlist's song from Spotify, looked for on YouTube once
    its turn comes (playlists.match) rather than linked. low: a playlist's, worked on at low priority (_low_priority).
    name: what to call it until its video's title is known. ask: False, never stopped to be asked which song it is
    (the first steps' first song, which has nowhere to pick it: named as it's found). cover_of: a song's id, for a
    cover of it, kept under that song (COVER_LEAD); a link only."""
    if cover_of is not None:
        find = None
        song = _read_meta(_song_dir(str(cover_of)))
        cover_of = song.get("coverOf") or song["id"]  # (asked from a cover's page: under the same song)
    if find is not None:
        if not isinstance(find, dict) or not isinstance(find.get("title"), str) or not find["title"].strip():
            raise ValueError("Send the song’s title to look for.")
        find = {"artist": str(find.get("artist") or "")[:TITLE_MAX], "title": find["title"][:TITLE_MAX],
                "duration": find["duration"] if isinstance(find.get("duration"), (int, float)) else None}
        name = f"{find['artist']} – {find['title']}" if find["artist"] else find["title"]
    elif not re.match(r"^https?://", url or ""):
        raise ValueError("Paste a full link that starts with https://")
    else:
        import playlists
        if playlists.is_playlist(url):
            raise ValueError("That’s a playlist: add it from the Add song form.")
        name = name[:TITLE_MAX] if isinstance(name, str) and name.strip() else url  # a playlist's video: its title, known already
    job = _new_job("separate", name)
    job["link"], job["low"], job["noAsk"] = url or None, bool(low), not ask or bool(cover_of)
    job["coverOf"] = cover_of
    return _run(job, _pipeline, {"kind": "url", "url": url, "find": find, "coverOf": cover_of}, model)


def playlist(url: str) -> dict:
    """What's on a playlist (playlists.read), each song with have: whether it's in the library already or being added.
    A video: the same one, or a song's name and artist both in its title and channel. A Spotify track: its name among
    a song's (or a song being added's) words, and its artist's too."""
    import playlists
    found = playlists.read(url)
    songs = library()
    with _jobs_lock:
        adding = [j for j in _jobs.values() if j["kind"] == "separate" and (j["status"] in ("queued", "running") or _stopped(j))]
    ids = {v for s in [m.get("source") or "" for m in songs] + [j["link"] or "" for j in adding] if (v := _video_id(s))}
    known = [(_words_of(playlists._base(m.get("title") or "")), _words_of(m.get("artist") or ""), _words_of(f"{m.get('title')} {m.get('sourceTitle') or ''}"),
              _words_of(f"{m.get('artist') or ''} {m.get('channel') or ''} {m.get('sourceTitle') or ''}")) for m in songs]
    known += [(set(), set(), _words_of(j["name"] or ""), _words_of(j["name"] or "")) for j in adding]
    for it in found["items"]:
        if it["url"]:
            said = _words_of(f"{it['title']} {it['artist']}")
            it["have"] = _video_id(it["url"]) in ids or any(t and a and t <= said and a <= said for t, a, _, _ in known)
        else:
            t, a = _words_of(playlists._base(it["title"])), _words_of(it["artist"])
            it["have"] = any(t and t <= names and (not a or a & who) for _, _, names, who in known)
    return found


def _video_id(url: str) -> str | None:
    import covers
    m = covers.YT_ID.search(url)
    return m.group(1) if m else None


def _words_of(s: str) -> set[str]:
    import lyrics
    return lyrics._words(s)


@lru_cache(maxsize=1)
def ffmpeg_exe() -> str:
    """System ffmpeg if installed, else the static binary shipped with imageio-ffmpeg."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _decode_stereo(path: str) -> np.ndarray:
    raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", path, "-ac", "2", "-ar", str(SR), "-f", "f32le", "pipe:1"],
                         capture_output=True, check=False).stdout
    if not raw:
        raise ValueError("Couldn’t read that audio.")
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).T.copy()


def _encode_mp3(samples: np.ndarray, path: str, bitrate: str = "256k"):
    """samples: (channels, n) float32 at SR."""
    data = np.ascontiguousarray(np.clip(samples, -1, 1).T, dtype=np.float32).tobytes()
    out = subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", str(samples.shape[0]), "-i", "pipe:0",
                          "-c:a", "libmp3lame", "-b:a", bitrate, path], input=data, capture_output=True, check=False)
    if out.returncode != 0:
        raise RuntimeError("MP3 encoding failed: " + out.stderr.decode(errors="ignore")[-200:])


def _ytdl(job, folder: str, name: str, fmt: str, p0: float, p1: float):
    """A YoutubeDL that saves <folder>/<name>.<ext> and reports download progress as p0..p1 of the job."""
    import yt_dlp

    def hook(d):
        _check(job)
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                _set(job, progress=p0 + (p1 - p0) * d.get("downloaded_bytes", 0) / total)

    deno_on_path()
    return yt_dlp.YoutubeDL({"format": fmt, "outtmpl": os.path.join(folder, name + ".%(ext)s"), "noplaylist": True,
                             "quiet": True, "no_warnings": True, "progress_hooks": [hook], "ffmpeg_location": ffmpeg_exe()})


def _saved(folder: str, name: str) -> str | None:
    return next((f for f in os.listdir(folder) if f.startswith(name + ".") and not f.endswith((".part", ".ytdl"))), None)


def _unfit(info: dict) -> str:
    """Why a video can't be a song, said before it's downloaded (a live stream never ends; a mix hours long would be
    fetched and read whole only to be turned away), or ""."""
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return "Live streams can’t be added. Add it once it’s over."
    if float(info.get("duration") or 0) > 20 * 60:
        return "Songs up to 20 minutes, please."
    return ""


def _download(job, url: str, folder: str) -> tuple[str, str, str]:
    why = ""
    try:
        with _ytdl(job, folder, "source", "bestaudio/best", 0.02, 0.2) as ydl:
            # what it is first, nothing downloaded: a link to it followed (a channel's /live); a channel, a search or a
            # set turned away before its videos are each looked up (minutes, with nothing to cancel it at)
            info = ydl.extract_info(url, download=False, process=False)
            for _ in range(3):
                if info.get("_type") != "url":
                    break
                info = ydl.extract_info(info["url"], download=False, process=False, ie_key=info.get("ie_key"))
            if info.get("_type") in ("playlist", "multi_video"):
                why = "That’s a channel or a playlist. Add one song’s link."
            else:
                info = ydl.process_ie_result(info, download=False)
                if not (why := _unfit(info)):
                    info = ydl.process_ie_result(info, download=True)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        raise ValueError("Couldn’t download that link. " + (msg.split("ERROR:")[-1].strip()[:200] if msg else "")) from None
    if why:
        raise ValueError(why)
    name = _saved(folder, "source")
    if not name:
        raise ValueError("The download finished but no audio file was saved.")
    return os.path.join(folder, name), info.get("title") or "YouTube audio", info.get("channel") or info.get("uploader") or ""


def _get_model(name: str):
    if name not in _model_cache:
        from demucs.pretrained import get_model
        m = get_model(name)
        m.eval()
        _model_cache[name] = m
    return _model_cache[name]


def _separate(job, wav: np.ndarray, model_name: str, share: tuple[float, float] = (0.25, 0.7)):
    import torch
    from demucs.apply import apply_model

    model = _get_model(model_name)
    x = torch.from_numpy(wav)
    ref = x.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    x = (x - mean) / std
    length = x.shape[-1]
    seg = int(float(getattr(model, "segment", 7.8)) * SR)
    done = {"max": 0.0}

    def cb(d):
        _check(job)
        if d.get("state") == "end":
            frac = min(1.0, (d.get("segment_offset", 0) + seg) / length)
            done["max"] = max(done["max"], frac)
            _set(job, progress=share[0] + (share[1] - share[0]) * done["max"])

    dev = device()
    with torch.no_grad():
        out = apply_model(model, x[None], device=dev, shifts=1, split=True, overlap=0.25, progress=False, callback=cb)[0]
    out = (out * std + mean).cpu().numpy()
    return list(model.sources), out


SLOW = 70  # BPM: a beat found slower than this may be every other one of a slow groove (_double_time)
BEATS_VERSION = 2  # meta's "beatsV": 2, half-time beats doubled (songs added before are checked once: _tempo_upgrade)


def _pulse(drums: np.ndarray, mix: np.ndarray) -> np.ndarray:
    """What the beat is read from, mono at 22.05 kHz: the drums, which carry the pulse best, or the full mix if the drum
    stem is nearly silent."""
    import librosa
    y = drums if np.sqrt((drums ** 2).mean()) > 0.15 * np.sqrt((mix ** 2).mean()) else mix
    return librosa.resample(y.astype(np.float32), orig_sr=SR, target_sr=22050)


def _double_time(y: np.ndarray, period: float) -> bool:
    """Whether beats period s apart are every other beat of y (_pulse): under SLOW BPM, when the tempo of y's onsets is
    twice theirs. librosa's beat tracker hears the kick and snare above all, so a slow groove's half-time backbeat can
    pull it to half the tempo (ALL: 49 BPM for its 99); its tempo estimate from every band's onsets, leaning toward 120
    BPM, isn't pulled that way."""
    import librosa
    if 60 / period >= SLOW:
        return False
    est = float(librosa.feature.tempo(onset_envelope=librosa.onset.onset_strength(y=y, sr=22050), sr=22050)[0])
    return abs(est * period / 120 - 1) < 0.04


def _halved(beats: list) -> list:
    """A beat grid with a beat put halfway between each two."""
    out = []
    for a, b in zip(beats[:-1], beats[1:]):
        out += [a, (a + b) / 2]
    return out + list(beats[-1:])


def _tempo_upgrade(folder: str):
    """A song added before BEATS_VERSION 2, its beat under SLOW BPM, checked once (a few seconds) for being every other
    beat (_double_time): if it is, the beats between are put in and its tempo doubled. Then marked checked ("beatsV")."""
    meta = _read_meta(folder)
    beats = meta.get("beats") or []
    if meta.get("beatsV", 1) >= BEATS_VERSION or not meta.get("bpm") or meta["bpm"] >= SLOW or len(beats) < 2:
        return
    wavs = {t: _decode_stereo(os.path.join(folder, t + ".mp3")).mean(0) for t in meta.get("stems", []) if os.path.isfile(os.path.join(folder, t + ".mp3"))}
    if wavs:
        n = min(len(w) for w in wavs.values())
        mix = sum(w[:n] for w in wavs.values())  # the stems together, for the song as it came
        if _double_time(_pulse(wavs["drums"][:n] if "drums" in wavs else mix, mix), 60 / meta["bpm"]):
            _update_meta(folder, bpm=round(meta["bpm"] * 2, 1), beats=[round(b, 3) for b in _halved(beats)], beatsV=BEATS_VERSION)
            return
    _update_meta(folder, beatsV=BEATS_VERSION)


def _beats(drums: np.ndarray, mix: np.ndarray, dur: float) -> tuple[float | None, list[float]]:
    import librosa
    y = _pulse(drums, mix)
    _, beats = librosa.beat.beat_track(y=y, sr=22050, units="time")
    beats = np.asarray(beats, dtype=float)
    if len(beats) < 4:
        return None, []
    med = float(np.median(np.diff(beats)))
    # Beat times snap to ~23 ms analysis frames; a straight-line fit through all of them gives a finer
    # average period. Keep it only when it agrees with the median (i.e. the tempo is steady).
    slope = float(np.polyfit(np.arange(len(beats)), beats, 1)[0])
    period = slope if abs(slope - med) / med < 0.03 else med
    if _double_time(y, period):  # the beats found are on every other one: the ones between put in
        beats, period = np.asarray(_halved(list(beats))), period / 2
    # Fill the grid so the metronome also runs through drum-less intros, breaks and outros.
    grid = list(np.arange(beats[0] - period, -1e-6, -period)[::-1])
    for a, b in zip(beats[:-1], beats[1:]):
        grid.append(a)
        k = int(round((b - a) / period)) - 1
        if (b - a) > 1.6 * period and k > 0:
            grid.extend(a + (b - a) * (i + 1) / (k + 1) for i in range(k))
    grid.append(beats[-1])
    grid.extend(np.arange(beats[-1] + period, dur, period))
    return round(60.0 / period, 1), [round(float(b), 3) for b in grid]


def _pipeline(job, src: dict, model_name: str):
    """The song into the library: its stems, beat and key, then (in a job of their own) its lyrics."""
    if not installed():
        raise RuntimeError("Pitchroom’s tools aren’t installed yet.")
    if model_name not in MODELS:
        model_name = "htdemucs"
    song_id = secrets.token_hex(6)
    folder = os.path.join(LIB, song_id)
    try:
        with contextlib.ExitStack() as held:
            # in line from the start, so songs are split in the order they were sent; its audio comes down once its turn's
            # near (_fetch_turn), so the next song's is in while this one's split. One downloaded ahead of its turn still
            # waits it, "queued" (the drawer's Pending, its time left not timed yet); the first in line is being worked on.
            # (fetching: till its audio's in, a song just added's lyrics go ahead of it, _in_line)
            _set(job, stage="Waiting to download", fetching=True)
            turn = held.enter_context(contextlib.ExitStack())
            turn.enter_context(_in_line(job))
            first = _fetch_turn(job)
            os.makedirs(folder, exist_ok=True)
            _set(job, status="running" if first else "queued", stage="Getting the audio", progress=0.02)
            channel = ""
            # from a link (YouTube, or a Spotify playlist's song looked for there): the only way a song comes in
            if src.get("find"):  # a Spotify playlist's song: the likeliest video of it
                import playlists
                _set(job, stage="Finding it on YouTube")
                f = src["find"]
                try:
                    src["url"] = playlists.match(f["artist"], f["title"], f["duration"])
                except Exception:  # noqa: BLE001
                    raise ValueError("Couldn’t search YouTube. Is this computer online?") from None
                if not src["url"]:
                    raise ValueError("Not found on YouTube.")
                _set(job, link=src["url"])
                _check(job)
            path, title, channel = _download(job, src["url"], folder)
            # (waiting: its pixels still and no time left, should the GPU still be another's: one first in line is running)
            _set(job, name=title, progress=0.2, fetching=False, waiting=True, stage="Waiting for the previous song to finish")
            source = src["url"]
            turn.enter_context(_held(job))
            _set(job, status="running", waiting=False)
            _stage(job, "Reading the audio", 0.2)
            wav = _decode_stereo(path)
            dur = wav.shape[1] / SR
            if dur < 3:
                raise ValueError("The audio is shorter than 3 seconds.")
            if dur > 20 * 60:
                raise ValueError("Songs up to 20 minutes, please.")
            _stage(job, f"Loading the separation model ({MODELS[model_name]})", 0.22)
            _get_model(model_name)
            _stage(job, f"Separating on {device().upper()}", 0.25)
            names, stems = _separate(job, wav, model_name)
            _free_gpu()  # room for the lead-vocal model
            drum_stem = stems[names.index("drums")].mean(0) if "drums" in names else None
            if "vocals" in names:
                vox = stems[names.index("vocals")]
                lead = _lead_vocal(vox, job, (0.71, 0.85))
                if lead is not None:
                    _check(job)
                    _write_split(folder, vox, lead)
                try:
                    _fetch_rmvpe(job, (0.85, 0.86))
                except Exception:  # noqa: BLE001  (offline: read with pYIN now, again once the model is there)
                    pass
                _stage(job, "Reading the vocal melody", 0.86)
                n = vox.shape[1] if lead is None else min(vox.shape[1], lead.shape[1])
                _save_melody(folder, (vox if lead is None else lead).mean(0), drum_stem, lead is not None,
                             None if lead is None else (vox[:, :n] - lead[:, :n]).mean(0))  # = backing.mp3
            # what's left (the beat, the key, the tracks to mp3) is the CPU's: with a GPU, the turn's given up for it,
            # so the next song's split starts meanwhile. (On the CPU alone, both at once would only slow each other.)
            if device() != "cpu":
                held.enter_context(_held_low(job))  # a playlist's song still below normal till it's in (held first: no moment at normal between)
                turn.close()
            _stage(job, "Finding the beat", 0.88)
            bpm, beats = _beats(wav.mean(0) if drum_stem is None else drum_stem, wav.mean(0), dur)
            _stage(job, "Finding the key", 0.89)
            try:
                key = _key(sum(stems[i].mean(0) for i, n in enumerate(names) if n != "drums"))
            except Exception:  # noqa: BLE001  (the song works without it)
                key = None
            _stage(job, "Saving tracks", 0.9)
            order = [n for n in ["vocals", "drums", "bass", "guitar", "piano", "other"] if n in names]
            for i, name in enumerate(order):
                _check(job)
                _encode_mp3(stems[names.index(name)], os.path.join(folder, name + ".mp3"))
                _set(job, progress=0.9 + 0.09 * (i + 1) / len(order))
            _check(job)  # the last chance: once meta.json is written the song is in the library
            meta = {"id": song_id, "title": title, "source": source, "duration": round(dur, 2), "bpm": bpm, "beats": beats,
                    "beatsV": BEATS_VERSION, "key": key, "stems": order, "model": model_name, "created": time.time(),
                    "adding": True}  # (out of the library till its lyrics are in: _lyrics_phase)
            if channel:
                meta["channel"] = channel  # who put the video up: a cover's singer, often
            cover_of = src.get("coverOf")
            if cover_of:  # a cover: under its song, by that song's title (its song deleted meanwhile: a song of its own)
                try:
                    meta.update(coverOf=cover_of, title=_read_meta(_song_dir(cover_of))["title"], sourceTitle=title, named=True)
                except (OSError, ValueError, KeyError):
                    cover_of = None
            _write_json(os.path.join(folder, "meta.json"), meta, ensure_ascii=False)
            _set(job, songId=song_id)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    _want_lookup(song_id)
    if not cover_of:  # a cover's video sent as any link: under its song too, where that's in the library
        _set(job, phase="lyrics", stage="Finding out which song it is", progress=0.0, needLyrics=False, needPick=False, lyricsError=None)
        try:
            cover_of = _its_song(song_id)
        except Exception as e:  # noqa: BLE001  (a song of its own, as ever)
            print(f"Couldn't tell whether library/{song_id} covers a song here: {e}", file=sys.stderr)
        if cover_of:
            _set(job, coverOf=cover_of)
    if cover_of:
        _cover_phase(job, song_id)
    else:
        _lyrics_phase(job, song_id, None)


# A cover: another singer's version of a song in the library, added by its YouTube link from that song's page
# (start_youtube's cover_of). It's a song folder like any, with a band, tracks, bars, lyrics and takes of its own; its
# meta's "coverOf" is the song it's a version of, and the page lists it under that song (the singer menu in its title)
# rather than as a row. It goes by that song's title (rename_song), its artist is who sings it (_name_cover), and it's
# deleted with the song (delete_song). Covers start anywhere (a word to the camera, another intro), so once its tracks
# are in, the add stops (needStart, as needPick does) for the page to mark where the first line is sung on its vocal
# (startAt: its first note, to start from); mark_start then cuts every track to begin COVER_LEAD s before the mark
# (_cut_start) and goes on to the lyrics: the song's own lines, lined up with this voice like pasted ones (changes in
# them are made by hand in Practice's Edit: change_lyric_lines), or looked for as ever where the song has none.
# A cover's video sent from Add song like any link is kept under its song as well, when the library has that song
# (_its_song); with no such song it's a song of its own, named "… (Cover)", as before.
COVER_LEAD = 8.0  # s of a cover kept before its first line
CUT_MIN = 0.5  # s: a cut shorter than this isn't made


def _its_song(song_id: str) -> str | None:
    """A song just added that its lookup named a cover ("… (Cover)", of a record by its meta's "covered"): the id of the
    song in the library it's a cover of, if there's just one of that title by that artist. It's then kept under that
    song (its meta's coverOf, that song's title). None: a song of its own."""
    import lyrics
    _looked_up(song_id, wait=60)
    folder = os.path.join(LIB, song_id)
    meta = _read_meta(folder)
    title, covered = meta.get("title") or "", lyrics._words(meta.get("covered") or "")
    if not title.endswith(" (Cover)") or not covered or meta.get("named"):
        return None
    name, found = lyrics._words(title[: -len(" (Cover)")]), []
    for d in os.listdir(LIB):
        try:
            m = _load_json(os.path.join(LIB, d, "meta.json"))
        except (OSError, ValueError):
            continue
        if d != song_id and isinstance(m, dict) and not m.get("coverOf") and not m.get("adding") and name and lyrics._words(m.get("title") or "") == name \
                and lyrics._words(m.get("artist") or "") & covered:
            found.append(m)
    if len(found) != 1:
        return None
    _update_meta(folder, coverOf=found[0]["id"], title=found[0]["title"], named=True)
    return found[0]["id"]


def _cover_phase(job, song_id: str):
    _set(job, phase="lyrics", stage="Finding out who sings it", progress=0.0, needLyrics=False, needPick=False, lyricsError=None)
    _looked_up(song_id, wait=60)
    folder, first = os.path.join(LIB, song_id), 0.0
    with contextlib.suppress(OSError, ValueError, KeyError, IndexError, TypeError):
        first = float(_load_json(os.path.join(folder, "melody.json"))["notes"][0][0])
    _set(job, needStart=True, startAt=round(first, 2), voice="lead" if os.path.isfile(os.path.join(folder, "lead.mp3")) else "vocals",
         stoppedAt=0.0, stage="Where does the first line start?")


def mark_start(job_id: str, at, text=None) -> str:
    """A cover being added, stopped to be shown where its first line starts (needStart): at, in seconds. Its start is
    cut, and it goes on to its lyrics: text, where this singer's words aren't the song's (a line left out, other
    words: changed on the page before they're lined up, so nothing unsung is given a place), else the song's own lines.
    Returns its status (running again)."""
    try:
        at = float(at)
        if not 0 <= at < 20 * 60:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Send where the first line starts, in seconds.") from None
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            _settled(job)
        if job is None or job["kind"] != "separate" or not job.get("needStart") or job["status"] != "done":
            raise ValueError("Unknown job.")
        job.update(status="running", needStart=False, lyricsError=None, lyricsFrom=0.0, stage="Cutting the start", progress=0.0)
    song_id = job["songId"]

    def body():
        try:
            try:
                _cut_start(song_id, at)
            except Exception as e:  # noqa: BLE001  (in as it is, uncut: its lines can still be lined up)
                print(f"Couldn't cut library/{song_id}'s start: {e}", file=sys.stderr)
            how = {"text": text[:50_000]} if isinstance(text, str) and text.strip() else None
            if how is None:
                with contextlib.suppress(OSError, ValueError, KeyError):
                    own = _lyrics_data(_song_dir(_read_meta(_song_dir(song_id))["coverOf"]))
                    how = {"text": "\n".join(line["text"] for line in own["lines"])[:50_000]} if own else None
            _lyrics_phase(job, song_id, how)
        finally:
            _set(job, status="done", progress=1.0, stage="Done")
    threading.Thread(target=body, daemon=True).start()
    return "running"


def _cut_start(song_id: str, at: float) -> float:
    """A cover's start cut, so it begins COVER_LEAD s before its first line (at): every track of it (its stems, lead
    and backing) read, cut and written again, all of them made before any takes its track's place; then its length and
    beats in meta (with "cut", how much went), and its bars. Returns the seconds cut (0: under CUT_MIN, nothing done)."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    dur = float(meta["duration"])
    cut = round(min(max(0.0, at - COVER_LEAD), max(0.0, dur - 3)), 2)
    if cut < CUT_MIN:
        return 0.0
    n = int(round(cut * SR))
    names = sorted(f for f in os.listdir(folder) if re.fullmatch(r"[a-z]+\.mp3", f))
    made = []
    try:
        for f in names:
            tmp = os.path.join(folder, "cut-" + f)
            made.append((tmp, os.path.join(folder, f)))
            _encode_mp3(_decode_stereo(os.path.join(folder, f))[:, n:], tmp)
        for tmp, path in made:
            _retry(os.replace, tmp, path)
    finally:
        for tmp, _ in made:
            with contextlib.suppress(OSError):
                os.remove(tmp)
    beats = [round(b - cut, 3) for b in meta.get("beats") or [] if b - cut >= 0]
    _update_meta(folder, duration=round(dur - cut, 2), beats=beats, cut=round(float(meta.get("cut") or 0) + cut, 2))
    with _melody_lock:  # its bars, read before the cut: moved with it (they're read again once its lyrics are in)
        path = os.path.join(folder, "melody.json")
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            data = _load_json(path)
            data["notes"] = [[round(x[0] - cut, 3), round(x[1] - cut, 3), *x[2:]] for x in data["notes"] if x[0] - cut >= 0]
            data["contour"] = [[round(c[0] - cut, 3), *c[1:]] for c in data["contour"] if c[0] - cut >= 0]
            data.pop("full", None)
            _write_json(path, data, separators=(",", ":"))
    return cut


def _lyrics_phase(job, song_id: str, how):
    """A song being added's last part: its lyrics found and timed (start_lyrics, how as there), that job's steps shown
    as this one's (phase "lyrics"); only then is it in the library (its meta's "adding" taken off). None found, or it
    failed: this one stops there (needLyrics, with why in lyricsError when it failed), the song still out of the
    library, for them to be pasted (resume_lyrics), or the song let go (cancel_job: it's deleted).
    A link not surely the record it was taken for (ASK_AT sure or less, its meta's "sure": _look_up) stops
    before them (needPick): they're found by its name, so it's asked which song it is first (its candidates, in the
    drawer), and goes on once it's picked (pick_record); a song picked already doesn't."""
    if how is None:
        _set(job, phase="lyrics", stage="Finding out which song it is", progress=0.0, needLyrics=False, needPick=False, lyricsError=None)
        _looked_up(song_id, wait=60)
        try:
            meta = _read_meta(_song_dir(song_id))
        except ValueError:
            return  # deleted meanwhile
        if not job.get("noAsk") and not meta.get("picked") and not _job_pick(song_id) and _ask(meta.get("sure")):
            _set(job, needPick=True, stoppedAt=0.0, stage="Which song is it?")
            return
    _set(job, phase="lyrics", stage="Finding the lyrics" if how is None else "Lining the lyrics up with the voice", progress=0.0, needLyrics=False, lyricsError=None)
    try:
        lid = start_lyrics(song_id, how, low=bool(job.get("low")), front=True)
    except Exception as e:  # noqa: BLE001  (pasted ones that can't be used, a job already running: said, and pasted again)
        _set(job, needLyrics=True, lyricsError=str(e) or e.__class__.__name__, stoppedAt=job.get("lyricsFrom", 0.0))
        return
    seen = 0.0
    while True:
        lj = get_job(lid)
        if lj is None or lj["status"] not in ("queued", "running"):
            break
        seen = lj["progress"]
        with _jobs_lock:
            waiting = lid in _line and _line[0] != lid
        _set(job, stage="Waiting to find the lyrics" if waiting else lj["stage"], progress=seen, waiting=waiting)  # (waiting: its pixels still)
        time.sleep(0.4)
    _set(job, waiting=False)
    base = job.get("lyricsFrom", 0.0)
    held = base + (1 - base) * seen  # where it stopped, of its lyrics' part
    folder = os.path.join(LIB, song_id)
    if not os.path.isfile(os.path.join(folder, "meta.json")):
        return  # deleted meanwhile: nothing to ask for
    if lj is not None and lj["status"] == "done" and _lyrics_data(folder):  # in, lyrics and all: into the library now
        with _meta_lock:
            meta = _read_meta(folder)
            meta.pop("adding", None)
            _write_json(os.path.join(folder, "meta.json"), meta, ensure_ascii=False)
        return
    if lj is None or lj["status"] != "done":
        _set(job, needLyrics=True, lyricsError=(lj or {}).get("error") or "That didn’t work.", stoppedAt=held)
    elif not _lyrics_data(_song_dir(song_id)):
        _set(job, needLyrics=True, lyricsError=None, stoppedAt=held)  # none found that's sung in it


def resume_lyrics(job_id: str, text) -> str:
    """A song added whose lyrics weren't found (needLyrics): them pasted in, timed as the rest of its adding. Returns
    its status (running again)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Paste the lyrics, a line of the song to each line.")
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            _settled(job)
        if job is None or job["kind"] != "separate" or not job.get("needLyrics") or job["status"] != "done":
            raise ValueError("Unknown job.")
        job.update(status="running", needLyrics=False, lyricsError=None, lyricsFrom=job.get("stoppedAt", 0.0))

    def body():
        try:
            _lyrics_phase(job, job["songId"], {"text": text})
        finally:
            _set(job, status="done", progress=1.0, stage="Done")
    threading.Thread(target=body, daemon=True).start()
    return "running"


# ---------- lyrics ----------
# lyrics.json: {"lines": [{t0, t1, text, words}], "match", "source": {site: "lrclib", id, artist, track} or {site:
# "pasted"}, "at", "lrc"}, or {"lines": null} when none were found (so Practice doesn't look each time it opens). lrc:
# LRCLIB's own timing of the lines, {times, duration} (its recording's length), where it has one (_anchors). match: the
# share of the words Whisper is fairly sure it hears where they've been put (probability over 0.5). The song's own
# lyrics score about 0.75 and another song's 0 to 0.05, so an entry under MATCH_MIN is taken for another song.
MATCH_MIN = 0.3
# Before lining up entries found by searching (each a pass of Whisper over the whole song), the 30 s where the lead
# sings most is heard once (_heard), and an entry with under SCREEN_MIN of it (lyrics.heard_share) is passed over: a
# song's own lyrics have 0.45 or more of it, other songs' up to 0.35, the same name's in another language under 0.25.
# Of the rest, the likeliest are tried first, at most TRIES, and lyrics already tried under another entry aren't again.
# None left: the best still gets a try (those 30 s can be a verse it has another version of, or words Whisper made up), and MATCH_MIN decides.
SCREEN_MIN, TRIES = 0.25, 3
# lyrics.json's "v": how its lines were lined up. 4: lines also looked for again where LRCLIB's timing puts them
# (_placed), or pulled apart over a long pause; a line still not found spread over where it should be (_spread), not
# heaped on one moment; 3: lines put where the lead is silent looked for again, on the lead, then on the whole vocal
# (_reheard); 2: only lines squeezed into nothing, on the whole vocal; 1 (no "v"), on the lead alone. Bump it when that
# changes: songs' lyrics are lined up again (start_upgrades). (What's sung is timed again from the text by syllables.py
# whichever these are, in Korean and English (other lines keep Whisper's words from these, brackets and all), so leaving
# brackets out of them, lyrics.lead_text, and stamps under lyrics.STAMP_MIN out of _anchors, didn't need it.)
LYRICS_VERSION = 4
GAP_MAX = 6.0  # s: a pause this long between two words of a line means Whisper dragged one off elsewhere
OFF_MAX = 3.0  # s: a line starting this far from where LRCLIB's timing puts it was put in the wrong place


def _whisper_bar(job, share: tuple[float, float]):
    """Stands in for tqdm in Whisper's model download: the job's progress, and a stop once it's cancelled."""
    class Bar:
        def __init__(self, total=None, **_kw):
            self.total, self.n = total or 1, 0

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def update(self, k):
            self.n += k
            _check(job)
            _set(job, progress=share[0] + (share[1] - share[0]) * min(1.0, self.n / self.total))
    return Bar


def _fetch_whisper(job, share: tuple[float, float]):
    """Whisper's model file in models/, downloaded if it isn't there (≈1.5 GB)."""
    import whisper

    import lyrics
    if os.path.isfile(os.path.join(MODEL_DIR, lyrics.WHISPER_FILE)):
        return
    _stage(job, "Downloading the lyrics model (first time only, ≈1.5 GB)", share[0])
    whisper.tqdm = _whisper_bar(job, share)
    os.makedirs(MODEL_DIR, exist_ok=True)
    whisper._download(whisper._MODELS[lyrics.WHISPER_MODEL], MODEL_DIR, False)  # checks the file's SHA-256


def _fetch_file(url: str, path: str, size: int, sha256: str, job=None, share: tuple[float, float] = (0.0, 1.0)):
    """A model file into models/, downloaded once: written under a temporary name and kept only when its size and
    SHA-256 are the expected ones."""
    import hashlib
    import urllib.request
    if os.path.isfile(path) and os.path.getsize(path) == size:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp, h, done = path + ".part", hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if job:
                    _check(job)
                    _set(job, progress=share[0] + (share[1] - share[0]) * min(1.0, done / size))
        if done != size or h.hexdigest() != sha256:
            raise RuntimeError(f"{os.path.basename(path)} didn't come whole (or isn't the expected file).")
        os.replace(tmp, path)
    finally:
        if os.path.isfile(tmp):
            os.remove(tmp)


def _fetch_rmvpe(job=None, share: tuple[float, float] = (0.0, 1.0)):
    """The melody's pitch tracker, models/rmvpe.pt (≈180 MB, MIT). Without it the melody is read with pYIN."""
    import melody
    path = os.path.join(MODEL_DIR, "rmvpe.pt")
    if os.path.isfile(path) and os.path.getsize(path) == melody.RMVPE_BYTES:
        return
    if job:
        _stage(job, "Downloading the melody model (first time only, ≈180 MB)", share[0])
    _fetch_file(melody.RMVPE_URL, path, melody.RMVPE_BYTES, melody.RMVPE_SHA256, job, share)


def _fetch_syllable_models(langs: list[str], job=None, share: tuple[float, float] = (0.0, 1.0)):
    """The speech models that time the lyrics' syllables, models/w2v_ko (Korean, ≈1.3 GB) and models/w2v_en
    (English, ≈380 MB), both Apache-2.0: those the lyrics need that aren't there yet."""
    import syllables
    todo = []
    for lang in langs:
        folder, repo, rev, files = syllables.MODEL_FILES[lang]
        for name, (size, sha) in files.items():
            p = os.path.join(MODEL_DIR, folder, name)
            if not (os.path.isfile(p) and os.path.getsize(p) == size):
                todo.append((f"https://huggingface.co/{repo}/resolve/{rev}/{name}", p, size, sha))
    total = sum(t[2] for t in todo)
    if not todo:
        return
    if job:
        _stage(job, f"Downloading the syllable model (first time only, ≈{max(0.1, total / 1e9):.1f} GB)", share[0])
    done = 0
    for url, p, size, sha in todo:
        span = share[1] - share[0]
        _fetch_file(url, p, size, sha, job, (share[0] + span * done / total, share[0] + span * (done + size) / total))
        done += size


@contextlib.contextmanager
def _whisper(job, share: tuple[float, float]):
    """Whisper, loaded for a step (on the GPU if there's an NVIDIA one) and let go after: it holds ≈2 GB of memory."""
    import stable_whisper

    import lyrics
    _fetch_whisper(job, share)
    dev = "cuda" if device() == "cuda" else "cpu"
    model = stable_whisper.load_model(lyrics.WHISPER_MODEL, device=dev, download_root=MODEL_DIR)
    try:
        yield model
    finally:
        model.cpu()  # its weights leave the GPU even while the caller still holds the model
        del model
        _free_gpu()


def _align(model, voice: np.ndarray, lines: list[str], job, share: tuple[float, float], whole: np.ndarray | None = None,
           lrc: dict | None = None) -> tuple[list, float]:
    """Lines of lyrics put where they're sung in voice (mono, 16 kHz): lyrics.json's lines, and how well they match.
    whole: the whole vocal stem, when voice is the lead split from it, for the lines the lead doesn't sing (_reheard).
    lrc: LRCLIB's timing of the lines, where it has one (_anchors)."""
    import lyrics
    _check(job)
    sung = [lyrics.lead_text(x) for x in lines]
    with _creep(job, share, len(voice) / 16000 * (0.05 if device() == "cuda" else 0.5)):
        r = model.align(voice, "\n".join(sung), language=lyrics.language(sung), original_split=True, verbose=None)
    probs = [w.probability for s in r.segments for w in s.words]
    out = lyrics.aligned(r)
    if len(out) == len(lines):
        _check(job)
        out = [lyrics.with_brackets(line, text) for line, text in zip(_tidy(_reheard(model, voice, whole, sung, out, lrc)), lines)]
    return _tidy(out), round(sum(p > 0.5 for p in probs) / max(1, len(probs)), 3)


def _tidy(out: list[dict]) -> list[dict]:
    """Lines one after another: one that runs on past where the next starts (by a breath, as Whisper or a line looked
    for again can leave it) ends there, its words too."""
    for prev, line in zip(out, out[1:]):
        if line["t0"] < prev["t1"]:
            end = max(prev["t0"], line["t0"])
            prev["t1"] = end
            prev["words"] = [[min(a, end), min(b, end), w] for a, b, w in prev["words"]]
    return out


def _unheard(line: dict) -> bool:
    """A line Whisper couldn't find: half its words or more squeezed to nothing (under 0.1 s)."""
    w = line["words"]
    return not w or 2 * sum(b - a < 0.1 for a, b, _ in w) >= len(w)


def _loudness(voice: np.ndarray) -> np.ndarray:
    """voice's loudness (dB) every 50 ms (mono, 16 kHz)."""
    n = len(voice) // 800
    return 20 * np.log10(np.sqrt((voice[: n * 800].reshape(n, 800) ** 2).mean(1)) + 1e-9)


def _apart(line: dict) -> bool:
    """A line pulled apart: a pause of over GAP_MAX between two of its words, one dragged off to another part of the song."""
    w = line["words"]
    return any(w[k + 1][0] - w[k][1] > GAP_MAX for k in range(len(w) - 1))


def _misplaced(line: dict, loud: np.ndarray, quiet: float) -> bool:
    """A line Whisper put where it isn't sung: squeezed into nothing (_unheard), pulled apart (_apart), or with a word
    where the voice (loud) is silent all through it and 0.1 s either side (under quiet): pushed into the rest before the
    line, or a line the lead doesn't sing at all."""
    if _unheard(line) or _apart(line):
        return True
    for a, b, _ in line["words"]:
        span = loud[max(0, int((a - 0.1) / 0.05)): int((b + 0.1) / 0.05) + 1]
        if len(span) and span.max() < quiet:
            return True
    return False


def _shifted(line: dict, a: float) -> dict:
    """A line lined up on a stretch of the voice starting a s in, in the song's time."""
    return {"t0": round(line["t0"] + a, 3), "t1": round(line["t1"] + a, 3), "text": line["text"],
            "words": [[round(w0 + a, 3), round(w1 + a, 3), w] for w0, w1, w in line["words"]]}


def _spread(texts: list[str], a: float, b: float, loud: np.ndarray, quiet: float) -> list[dict]:
    """Lines Whisper couldn't find, laid over a to b where the voice (loud) sings in it (all of it, if it hardly does):
    their words one after another, each its letters' share of the time. Roughly where they're sung, and in order,
    rather than heaped on one moment."""
    frames = np.arange(int(a / 0.05), max(int(a / 0.05) + 1, int(np.ceil(b / 0.05))))
    sung = frames[(frames < len(loud)) & (loud[np.minimum(frames, len(loud) - 1)] > quiet)]
    if len(sung) * 0.05 < 0.3 * (b - a):
        sung = frames  # (hardly sung there: the lines are someone else's, or the voice is too quiet to tell)
    starts = np.maximum(sung * 0.05, a)
    lens = np.minimum(starts + 0.05, b) - starts  # each sung frame's share of a to b
    at = np.concatenate([[0.0], np.cumsum(lens)])
    when = lambda x: float(np.interp(x, at, np.concatenate([starts, [starts[-1] + lens[-1]]])))  # noqa: E731  sung time to song time
    words = [[k, w] for k, t in enumerate(texts) for w in t.split()]
    weight = np.cumsum([0] + [len(w) + 1 for _, w in words])
    out = [{"t0": 0.0, "t1": 0.0, "text": t, "words": []} for t in texts]
    for (k, w), w0, w1 in zip(words, weight[:-1], weight[1:]):
        out[k]["words"].append([round(when(at[-1] * w0 / weight[-1]), 3), round(when(at[-1] * w1 / weight[-1]), 3), " " + w])
    for line in out:
        if line["words"]:
            line["t0"], line["t1"] = line["words"][0][0], line["words"][-1][1]
        else:
            line["t0"] = line["t1"] = round(a, 3)
    return out


def _anchors(out: list[dict], lrc: dict | None, dur: float, bad) -> list | None:
    """Where LRCLIB's timing puts each line in this recording (None for a line it has no time for): its times moved by
    how far this recording runs from LRCLIB's, the middle of that over the lines Whisper put well. None without a
    timing, for another edit of the song (more than 10 s or 8 % longer or shorter: one offset wouldn't hold), or when
    too few of those lines agree on it (within a second), or, the lengths apart, the first or last five agree on another (a cut or an
    insert: moved by this one, the lines past it would leave right times for wrong ones)."""
    import lyrics
    times = (lrc or {}).get("times")
    if not times or len(times) != len(out) or not lrc.get("duration") or abs(lrc["duration"] - dur) > max(10.0, 0.08 * dur):
        return None
    times = [None if t is None or t < lyrics.STAMP_MIN else t for t in times]
    gaps = [line["t0"] - t for line, t in zip(out, times) if t is not None and not bad(line)]
    if len(gaps) < 5:
        return None
    off = float(np.median(gaps))
    if sum(abs(g - off) < 1 for g in gaps) < 0.6 * len(gaps):
        return None
    if abs(lrc["duration"] - dur) > OFF_MAX and any(abs(np.median(r) - off) > OFF_MAX and sum(abs(g - np.median(r)) < 1 for g in r) >= 4 for r in (gaps[:5], gaps[-5:])):
        return None
    return [None if t is None else t + off for t in times]


def _placed(model, voice: np.ndarray, whole: np.ndarray | None, lines: list[str], out: list[dict], exp: list, loud: np.ndarray,
            quiet: float) -> list[dict]:
    """Lines lined up again by LRCLIB's timing (exp, _anchors), in order: one put where it isn't sung (_misplaced),
    starting more than OFF_MAX from where it should, or running past where the next one should start, is looked for
    again alone between its own start and the next's, on the lead, then (a line the lead doesn't sing) on the whole
    vocal; not found there either, its words are spread over that stretch (_spread). A line squeezed to nothing between
    its neighbours after all that is placed again with the one crowding it (running on into its time, or starting early
    into it), each in its own, taking back the time the one before ran on into (_tidy ends that one there)."""
    import lyrics
    dur = len(voice) / 16000
    nxt = lambda i: next((exp[k] for k in range(i + 1, len(exp)) if exp[k] is not None), None)  # noqa: E731

    def wrong(i: int, line: dict, lead: bool = True) -> bool:  # lead: heard on the lead (on the whole vocal, it may sing where the lead doesn't)
        if _misplaced(line, loud, quiet) if lead else _unheard(line) or _apart(line):
            return True
        if exp[i] is None:
            return False
        n = nxt(i)
        return abs(line["t0"] - exp[i]) > OFF_MAX or (n is not None and line["t1"] > n + 1.5)

    def place(i: int, reclaim: bool = False):  # reclaim: from inside the line before, not after it
        n = nxt(i)
        end = n if n is not None else exp[i] + max(4.0, 0.6 * len(lines[i].split()))
        a, b = max(0.0, exp[i] - 1.5, (out[i - 1]["t0"] + 0.3 if reclaim else out[i - 1]["t1"] - 0.2) if i else 0.0), min(dur, end + 1.0)
        found = None
        for src, lead in ((voice, True), (whole, False)):
            if src is None or b - a < 0.5:
                continue
            r = model.align(src[int(a * 16000): int(b * 16000)], lines[i], language=lyrics.language([lines[i]]), original_split=True, verbose=None)
            again = [_shifted(line, a) for line in lyrics.aligned(r)]
            if len(again) == 1 and not wrong(i, again[0], lead):
                found = again[0]
                break
        out[i] = found or _spread([lines[i]], max(a, exp[i] - 0.2), max(max(a, exp[i] - 0.2) + 0.3, min(b, end)), loud, quiet)[0]

    for i in range(len(out)):
        if exp[i] is not None and wrong(i, out[i]):
            place(i)
    _tidy(out)
    for i in range(len(out)):
        if exp[i] is None or not _unheard(out[i]):
            continue
        crowd = [k for k in (i - 1, i + 1) if 0 <= k < len(out) and exp[k] is not None
                 and (out[k]["t1"] > exp[i] + 0.3 if k < i else out[k]["t0"] < exp[k] - 0.5)]
        for k in sorted([i] + crowd):
            place(k, k == i and i - 1 in crowd)
        _tidy(out)
    return out


def _reheard(model, voice: np.ndarray, whole: np.ndarray | None, lines: list[str], out: list[dict], lrc: dict | None = None) -> list[dict]:
    """Lines Whisper put where they aren't sung (_misplaced), looked for again. With LRCLIB's timing (lrc), each where
    that puts it (_placed). Without, each run of them in the stretch between the lines either side of it: on the lead
    (voice) first, then, for those the lead doesn't sing (the backing vocals have them alone: a scat, a call between the
    lead's lines), on the whole vocal stem (whole, when the lead was split from it). A line is kept where it's found if
    it's sung there; a run still not found is spread over its stretch (_spread)."""
    import lyrics
    loud = _loudness(voice)
    quiet = max(float(np.percentile(loud, 90)) - 35, -70.0)  # silence, by the voice's own loudness when it sings (-70 dB at least: a voice in under a tenth of the song leaves that percentile in the hiss)
    bad = lambda line: _misplaced(line, loud, quiet)  # noqa: E731
    i, dur = 0, len(voice) / 16000
    exp = _anchors(out, lrc, dur, bad)
    if exp:
        return _placed(model, voice, whole, lines, out, exp, loud, quiet)
    while i < len(out):
        if not bad(out[i]):
            i += 1
            continue
        j = i
        while j + 1 < len(out) and bad(out[j + 1]):
            j += 1
        a, b = out[i - 1]["t1"] if i else 0.0, out[j + 1]["t0"] if j + 1 < len(out) else dur
        run = lines[i: j + 1]
        # on the lead, taken only if it sings every line of the run there (one it doesn't sing is pulled onto the one it
        # does); on the whole vocal, each line taken that's found sung
        for src, lead in ((voice, True), (whole, False)):
            if src is None or b - a < 0.5 or not any(bad(out[k]) for k in range(i, j + 1)):
                continue
            r = model.align(src[int(a * 16000): int(b * 16000)], "\n".join(run), language=lyrics.language(run), original_split=True, verbose=None)
            again = [_shifted(line, a) for line in lyrics.aligned(r)]
            if len(again) != len(run) or (lead and any(bad(line) for line in again)):
                continue
            for k, line in enumerate(again):
                if bad(out[i + k]) and not _unheard(line):
                    out[i + k] = line
        left = [k for k in range(i, j + 1) if _unheard(out[k]) or bad(out[k]) and not (a <= out[k]["t0"] and out[k]["t1"] <= b)]
        if left:  # still heaped up, or out of its stretch: the run spread over it, in order
            out[i: j + 1] = _spread(run, a, max(b, a + 0.3), loud, quiet)
        i = j + 1
    return out


def _heard(model, voice: np.ndarray, span: float = 30.0) -> str:
    """What Whisper hears in the span s of voice (mono, 16 kHz) where it sings most, as text ("" if it hardly sings)."""
    loud = _loudness(voice)
    sung = (loud > max(float(np.percentile(loud, 90)) - 35, -70.0)).astype(float)
    w = int(span / 0.05)
    if sung.sum() < 0.2 * w:
        return ""
    a = int(np.argmax(np.convolve(sung, np.ones(w), "valid"))) * 800 if len(sung) > w else 0
    return model.transcribe(voice[a: a + w * 800], verbose=None, condition_on_previous_text=False).text


def _song_lyrics(job, title: str, duration: float, voice: np.ndarray, share: tuple[float, float], how: dict | None = None, hint: str = "",
                 whole: np.ndarray | None = None) -> dict:
    """lyrics.json for a song: found on LRCLIB by its title (the first of the likely entries that turns out to be sung
    in it, screened first: SCREEN_MIN), or how={"id": n}, that LRCLIB entry, or how={"text": …}, lyrics pasted in; those two are kept however
    well they match. voice: the lead vocal, mono at 16 kHz; whole: the vocal stem it was split from (_align). Uses the
    GPU: the caller holds _work_lock."""
    import lyrics
    lo, hi = share
    mid = lo + 0.5 * (hi - lo)  # the first half for finding them (and the model's download, the first time)
    if how and how.get("lines") is not None:  # the lines the song has, lined up again (start_lyrics again=True)
        found = [(how.get("source") or {"site": "pasted"}) | {"lines": how["lines"], "lrc": how.get("lrc")}]
    elif how and how.get("text") is not None:
        found = [{"site": "pasted", "lines": lyrics.lines_of(how["text"])}]
        if not found[0]["lines"]:
            raise ValueError("Paste the lyrics, a line of the song to each line.")
    elif how:
        entry = lyrics.get(how["id"])
        if not entry or not entry["lines"]:
            raise ValueError("That LRCLIB entry has no lyrics.")
        found = [entry | {"site": "lrclib"}]
    else:
        _stage(job, "Finding the lyrics", lo)
        found = [e | {"site": "lrclib"} for e in lyrics.candidates(title, duration, most=2 * TRIES, hint=hint)]
        if not found:
            return {"lines": None, "at": time.time()}
    with _whisper(job, (lo, mid)) as model:
        if not how:
            _stage(job, "Listening to the song", mid)
            _check(job)
            heard = _heard(model, voice)
            if heard.strip():  # (hardly sung, or heard as nothing: every entry lined up as before)
                scored = sorted(((lyrics.heard_share(heard, e["lines"]), -k, e) for k, e in enumerate(found)), reverse=True)
                found = [e for s, _, e in scored if s >= SCREEN_MIN] or [scored[0][2]]
        tried, kept = set(), []
        for e in found:  # the same lyrics under another entry: tried once
            if tuple(e["lines"]) not in tried:
                tried.add(tuple(e["lines"]))
                kept.append(e)
        found = kept[:TRIES]
        step = (hi - mid) / max(1, len(found))
        for i, entry in enumerate(found):
            _stage(job, "Lining the lyrics up with the voice", mid + i * step)
            lrc = entry.get("lrc") or ({"times": entry["times"], "duration": entry.get("duration")} if entry.get("times") else None)
            lines, match = _align(model, voice, entry["lines"], job, (mid + i * step, mid + (i + 1) * step), whole, lrc)
            if how or match >= MATCH_MIN:
                source = {"site": "pasted"} if entry["site"] == "pasted" else {k: entry.get(k) for k in ("site", "id", "artist", "track")}
                return {"lines": lines, "match": match, "source": source, "at": time.time(), "v": LYRICS_VERSION, "lrc": lrc}
    return {"lines": None, "at": time.time()}


def _voice16k(folder: str, whole: bool = False) -> np.ndarray:
    """The lead vocal (or the whole vocal stem before it's split, or with whole), mono at 16 kHz, as Whisper hears it."""
    path = os.path.join(folder, "lead.mp3" if not whole and os.path.isfile(os.path.join(folder, "lead.mp3")) else "vocals.mp3")
    if not os.path.isfile(path):
        raise ValueError("This song has no vocal track.")
    raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", path, "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def _lrc_of(old: dict) -> dict | None:
    """LRCLIB's timing for lyrics lined up before it was kept (LYRICS_VERSION 3 and older), asked of LRCLIB again, if
    its lines are still the ones the song has; None if it has none, or can't be reached."""
    import lyrics
    src = old.get("source") or {}
    if src.get("site") != "lrclib" or not isinstance(src.get("id"), int):
        return None
    try:
        e = lyrics.get(src["id"])
    except Exception:  # noqa: BLE001  (lined up again without it)
        return None
    if not e or not e.get("times") or e["lines"] != [line["text"] for line in old["lines"]]:
        return None
    return {"times": e["times"], "duration": e.get("duration")}


_lyrics_jobs: dict[str, str] = {}  # song id -> its lyrics job, so Practice opened twice doesn't start two


def _sung(folder: str, data: dict) -> list | None:
    """The lines of lyrics.json (data) as they're sung, once their syllables are timed (_syllables), else None."""
    import syllables
    path = os.path.join(folder, "syllables.json")
    try:
        syl = _load_json(path) if data.get("lines") and os.path.isfile(path) else None
    except ValueError:
        return None
    if not syl or syl.get("at") != data.get("at") or not _showable(syl.get("v"), syllables) or len(syl.get("lines") or []) != len(data["lines"]):
        return None  # (timed by an older logic that can still be shown: kept until the song's timed again, see _melody_outdated)
    data["offLines"] = syl.get("offLines")  # (_off_lines: the page's note, with the syllables it came from)
    return syl["lines"]


def get_lyrics(song_id: str) -> dict:
    """{lyrics: lyrics.json (its lines as they're sung, once that's known), or None (never looked for), job: the id of the
    job finding them, if one is running}."""
    folder = _song_dir(song_id)
    _read_meta(folder)
    path = os.path.join(folder, "lyrics.json")
    try:
        data = _load_json(path) if os.path.isfile(path) else None
    except ValueError:
        data = None  # damaged: as if never looked for
    if data and (sung := _sung(folder, data)):
        data = data | {"lines": sung}
    running = get_job(_lyrics_jobs.get(song_id, ""))
    return {"lyrics": data, "job": running["id"] if running and running["status"] in ("queued", "running") else None}


def start_lyrics(song_id: str, how, again: bool = False, low: bool = False, front: bool = False) -> str:
    """Find a song's lyrics and line them up with its voice, in the background (half a minute at most on a GPU; the
    first time, Whisper's model is downloaded too). how: None to look on LRCLIB by the title, {"id": n} for an entry
    picked from search_lyrics, {"text": …} for lyrics pasted in. again: the lines the song has, lined up again as the
    app does now (start_upgrades; nothing downloaded for it). Returns the job's id; one already running for the song
    is returned rather than a second started, unless this one asks for something in particular."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not installed():
        raise ValueError("Lyrics need Whisper: install the stem tools on the Library page first.")
    if how is not None and not again:
        if not isinstance(how, dict) or not (isinstance(how.get("text"), str) or isinstance(how.get("id"), int)):
            raise ValueError("Send an LRCLIB entry's id or the lyrics' text.")
        if len(how.get("text") or "") > 50_000:
            raise ValueError("That's longer than a song's lyrics.")
        if isinstance(how.get("text"), str) and not how["text"].strip():
            raise ValueError("Paste the lyrics, a line of the song to each line.")
    running = get_job(_lyrics_jobs.get(song_id, ""))
    if running and running["status"] in ("queued", "running"):
        if how is None:
            return running["id"]
        raise ValueError("This song's lyrics are being lined up already. Try again in a moment.")

    def work(job):
        import covers
        import lyrics
        _set(job, status="running", stage="Lining the lyrics up with the voice" if again else "Finding the lyrics", progress=0.02)
        _looked_up(song_id)  # a song just added: what it is (its artist, its title) is asked of iTunes and Deezer first
        meta = _read_meta(folder)
        ask = how
        if again:
            old = _lyrics_data(folder)
            if not old:
                return
            ask = {"lines": [line["text"] for line in old["lines"]], "source": old.get("source"), "lrc": old.get("lrc") or _lrc_of(old)}
        voice = _voice16k(folder)
        whole = _voice16k(folder, whole=True) if os.path.isfile(os.path.join(folder, "lead.mp3")) else None
        mel = None
        with _turn(job):  # one model on the GPU at a time
            # whose song it was found to be (not a cover's: that's named for whoever sings it)
            named = f"{meta['artist']} {meta['title']}" if meta.get("artist") and not covers.is_cover(meta["title"]) else ""
            if meta.get("coverOf"):  # a cover kept under its song: that song's artist, not who sings this one
                with contextlib.suppress(OSError, ValueError):
                    named = f"{_read_meta(_song_dir(meta['coverOf'])).get('artist') or ''} {meta['title']}".strip()
            if not named and meta.get("channel") and not covers.is_cover(meta["title"]):  # not known yet: its channel's may be the artist's
                named = f"{lyrics._clean(meta['channel'])} {meta['title']}"
            data = _song_lyrics(job, meta.get("sourceTitle") or meta["title"], float(meta["duration"]), voice, (0.05, 0.6), ask, named, whole)
            if data.get("lines") and _has_split(folder):  # the bars, cut where the new lyrics' syllables start
                syl = _syllables(folder, data, job, (0.6, 0.85), fetch=not again)
                _stage(job, "Fitting the bars to the lyrics", 0.85)
                mel = _melody_of(folder, True, syl)
        if os.path.isfile(os.path.join(folder, "meta.json")) and (not again or _lyrics_data(folder)):  # not deleted meanwhile, nor an upgrade's over lyrics dropped meanwhile
            _write_json(os.path.join(folder, "lyrics.json"), data, ensure_ascii=False)
            if mel is not None:
                with _melody_lock:
                    _write_json(os.path.join(folder, "melody.json"), mel, separators=(",", ":"))

    job = _new_job("lyrics")
    job["songId"] = song_id
    job["upgrade"] = again
    job["low"] = low  # a playlist's song's: at low priority too
    job["front"] = front  # a song just added's: next in line (_turn)
    _lyrics_jobs[song_id] = _run(job, work)
    return _lyrics_jobs[song_id]


def search_lyrics(q) -> list[dict]:
    """LRCLIB's entries for words typed in (a title, an artist, a line of the lyrics)."""
    import lyrics
    if not isinstance(q, str) or not q.strip():
        raise ValueError("Type a title or an artist to look for.")
    return lyrics.search(q.strip()[:200])


def set_lyric_nudge(song_id: str, nudge) -> dict:
    """Save a song's lyrics as moved by hand in Practice (meta "lyricNudge": {all: s, lines: {index: {at, head, text}}}). Returns
    what was saved."""
    folder = _song_dir(song_id)
    _read_meta(folder)
    try:
        lines = nudge.get("lines") or {}
        out = {"all": max(-10.0, min(10.0, round(float(nudge.get("all") or 0), 3))),
               "lines": {str(int(i)): ({"at": max(0.0, round(float(x["at"]), 3)), **({"head": 1} if x.get("head") else {})} if "at" in x else {"s": max(-10.0, min(10.0, round(float(x["s"]), 3)))}) | {"text": str(x["text"])[:2000]} for i, x in list(lines.items())[:2000]}}
    except (AttributeError, TypeError, ValueError, KeyError):
        raise ValueError("Send it as {all, lines: {index: {at, text}}}.") from None
    _update_meta(folder, lyricNudge=out)
    return out


def set_lyric_edits(song_id: str, edits) -> dict:
    """Save a song's lines as set word by word in Practice's Edit (meta "lyricEdits": {lines: {index: {text, words: [[t0, t1] or
    None, ...]}}}, times less the whole song's nudge). They're also where the singing really is, for measuring the aligner. Returns
    what was saved."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    top = float(meta.get("duration") or 0) + 10
    try:
        out = {}
        for i, x in list((edits.get("lines") or {}).items())[:2000]:
            ws = []
            for w in list(x["words"])[:400]:
                if w is None:
                    ws.append(None)
                    continue
                a, b = float(w[0]), float(w[1])
                if not (-10 <= a <= b <= top):
                    raise ValueError
                ws.append([round(a, 3), round(b, 3)])
            out[str(int(i))] = {"text": str(x["text"])[:2000], "words": ws}
    except (AttributeError, TypeError, ValueError, KeyError, IndexError):
        raise ValueError("Send it as {lines: {index: {text, words: [[t0, t1], ...]}}}.") from None
    _update_meta(folder, lyricEdits={"lines": out})
    return {"lines": out}


def change_lyric_lines(song_id: str, op) -> dict:
    """Practice's Edit, on a run of one line's words (op {line, from, to}: word indices, words as the line's text splits on spaces):
    "split" puts the run on a line of its own (what's before and after it stay lines of their own too); "backing" puts it in
    brackets, backing vocals, or with {on: false} takes the brackets off it. lyrics.json is changed in place (Whisper's words go
    with the line they fall in), the hand edits and nudges go with their lines, and the song is timed again (a melody job).
    Its words by hand too, where what's sung isn't what was found (a cover's changed line, most of all): "text" retypes a line
    ({line, text}), "delete" takes one out ({line}), "add" puts one in where it's sung ({at: s, text}); see _retype_lines.
    Returns {job, lyricEdits, lyricNudge}."""
    import unicodedata
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    data = _lyrics_data(folder)
    if isinstance(op, dict) and op.get("op") in ("text", "delete", "add"):
        if not data:
            raise ValueError("This song has no lyrics yet.")
        edits, nudge = _retype_lines(data, meta, op)
        data["at"] = time.time()  # the lines changed: their syllables are worked out again
        _write_json(os.path.join(folder, "lyrics.json"), data, ensure_ascii=False)
        _update_meta(folder, lyricEdits={"lines": edits}, lyricNudge=nudge)
        job = _new_job("melody")
        job["songId"] = song_id
        return {"job": _run(job, _melody_job, song_id), "lyricEdits": {"lines": edits}, "lyricNudge": nudge}
    try:
        kind, i, a, b = op["op"], int(op["line"]), int(op["from"]), int(op["to"])
        line = data["lines"][i]
        words = re.findall(r"\S+", unicodedata.normalize("NFC", line["text"] or ""))
        if kind not in ("split", "backing") or not 0 <= a <= b < len(words):
            raise ValueError
    except (TypeError, ValueError, KeyError, IndexError):
        raise ValueError("Send {op: split or backing, line, from, to}.") from None
    edits = dict((meta.get("lyricEdits") or {}).get("lines") or {})
    nudge = dict(meta.get("lyricNudge") or {"all": 0, "lines": {}})
    nudge["lines"] = dict(nudge.get("lines") or {})
    if kind == "backing":
        if op.get("on", True):
            words[a], words[b] = "(" + words[a], words[b] + ")"
        else:
            words[a: b + 1] = [w.replace("(", "").replace(")", "").replace("[", "").replace("]", "") or w for w in words[a: b + 1]]
        text = " ".join(words)
        line["text"] = text
        for d in (edits, nudge["lines"]):
            if str(i) in d:
                d[str(i)] = {**d[str(i)], "text": text}
        shift, new = 0, [line]
    else:
        parts = [(x, y) for x, y in ((0, a - 1), (a, b), (b + 1, len(words) - 1)) if x <= y]
        if len(parts) < 2:
            raise ValueError("That's the whole line already.")
        try:  # where each part starts as sung (else as Whisper has its words, by count)
            sung = (_load_json(os.path.join(folder, "syllables.json")).get("lines") or [])[i]["words"]
            at = [float(sung[x][0]) for x, _ in parts] + [float(sung[-1][1])]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            ww = line.get("words") or []
            at = [float(ww[min(x, len(ww) - 1)][0]) if ww else float(line["t0"]) + x for x, _ in parts] + [float(line["t1"])]
        new = []
        for k, (x, y) in enumerate(parts):
            t0, t1 = at[k], max(at[k + 1], at[k] + 0.05)
            ww = [w for w in (line.get("words") or []) if (k == 0 or float(w[0]) >= t0 - 0.05) and (k == len(parts) - 1 or float(w[0]) < t1 - 0.05)]
            new.append({**line, "t0": round(t0, 3), "t1": round(t1, 3), "text": " ".join(words[x: y + 1]), "words": ww})
        shift = len(new) - 1
        e = edits.pop(str(i), None)
        nudge["lines"].pop(str(i), None)
        if e and len(e.get("words") or []) == len(words):
            for (x, y), ln in zip(parts, new):
                edits[f"_{i}_{x}"] = {"text": ln["text"], "words": e["words"][x: y + 1]}
    data["lines"][i: i + 1] = new
    if data.get("lrc") and isinstance(data["lrc"].get("times"), list) and shift:
        t = data["lrc"]["times"]
        t[i + 1: i + 1] = [None] * shift
    moved = lambda d: {(str(int(k) + shift) if not k.startswith("_") and int(k) > i else k): v for k, v in d.items()}  # noqa: E731
    edits, nudge["lines"] = moved(edits), moved(nudge["lines"])
    for k in [k for k in edits if k.startswith("_")]:  # the parts of the line split, at their new places
        _, li, x = k.split("_")
        edits[str(int(li) + next(n for n, (p, _) in enumerate(parts) if p == int(x)))] = edits.pop(k)
    data["at"] = time.time()  # the lines changed: their syllables are worked out again
    _write_json(os.path.join(folder, "lyrics.json"), data, ensure_ascii=False)
    _update_meta(folder, lyricEdits={"lines": edits}, lyricNudge=nudge)
    job = _new_job("melody")
    job["songId"] = song_id
    return {"job": _run(job, _melody_job, song_id), "lyricEdits": {"lines": edits}, "lyricNudge": nudge}


def _typed_words(text: str, t0: float, t1: float, old: list | None = None) -> list:
    """A line typed by hand as Whisper's words are kept ([start, end, " word"]): at the times it had, word for word,
    where there are as many as before; else spread evenly over the line (its syllables are timed on the voice after)."""
    words = re.findall(r"\S+", text)
    if old and len(old) == len(words):
        return [[w[0], w[1], " " + x] for w, x in zip(old, words)]
    step = (t1 - t0) / max(1, len(words))
    return [[round(t0 + k * step, 3), round(t0 + (k + 1) * step, 3), " " + x] for k, x in enumerate(words)]


def _retype_lines(data: dict, meta: dict, op: dict) -> tuple[dict, dict]:
    """change_lyric_lines' "text", "delete" and "add", on lyrics.json's data in place. A line retyped keeps its place
    (and, with as many words as before, their times and its hand edits); one added starts where it was put (at, the
    playhead) and runs 3 s or up to the next line, the one before it ending there. The hand edits and nudges of the
    lines after go with them. Returns (lyricEdits' lines, lyricNudge) as they are now."""
    import unicodedata
    lines = data["lines"]
    edits = dict((meta.get("lyricEdits") or {}).get("lines") or {})
    nudge = dict(meta.get("lyricNudge") or {"all": 0, "lines": {}})
    nudge["lines"] = dict(nudge.get("lines") or {})
    kind = op["op"]
    text = " ".join(unicodedata.normalize("NFC", str(op.get("text") or "")).split())[:2000]
    if kind != "delete" and not text:
        raise ValueError("Type the line’s words.")
    try:
        i = int(op["line"]) if kind != "add" else 0
        at = float(op["at"]) if kind == "add" else 0.0
        if kind != "add" and not 0 <= i < len(lines):
            raise ValueError
    except (TypeError, ValueError, KeyError):
        raise ValueError("Send {op: text, delete or add, line or at, text}.") from None
    times = data["lrc"]["times"] if data.get("lrc") and isinstance(data["lrc"].get("times"), list) else None
    def moved(d: dict, at_line: int, by: int) -> dict:  # the lines from at_line on, by places further (or back)
        return {(str(int(k) + by) if int(k) >= at_line else k): v for k, v in d.items()}
    if kind == "text":
        line = lines[i]
        n = len(re.findall(r"\S+", line.get("text") or ""))
        line["words"] = _typed_words(text, float(line["t0"]), float(line["t1"]), line.get("words"))
        line["text"] = text
        e = edits.pop(str(i), None)
        if e and len(e.get("words") or []) == n == len(line["words"]):
            edits[str(i)] = {"text": text, "words": e["words"]}
        if str(i) in nudge["lines"]:
            nudge["lines"][str(i)] = {**nudge["lines"][str(i)], "text": text}
    elif kind == "delete":
        if len(lines) < 2:
            raise ValueError("That’s the only line.")
        del lines[i]
        if times is not None and i < len(times):
            del times[i]
        for d in (edits, nudge["lines"]):
            d.pop(str(i), None)
        edits, nudge["lines"] = moved(edits, i + 1, -1), moved(nudge["lines"], i + 1, -1)
    else:
        at = round(max(0.0, min(at - float(nudge.get("all") or 0), float(meta.get("duration") or 0))), 3)  # (as lyrics.json keeps times: less the whole song's nudge)
        j = next((k for k, x in enumerate(lines) if float(x["t0"]) > at), len(lines))
        end = max(at + 0.3, min(at + 3.0, float(lines[j]["t0"]) - 0.05 if j < len(lines) else at + 3.0))
        lines.insert(j, {"t0": at, "t1": round(end, 3), "text": text, "words": _typed_words(text, at, end)})
        if times is not None:
            times[j:j] = [None]
        edits, nudge["lines"] = moved(edits, j, 1), moved(nudge["lines"], j, 1)
        _tidy(lines)
    return edits, nudge


def drop_lyrics(song_id: str):
    """No lyrics for a song: Practice goes back to phrases between breaths, and doesn't look for lyrics again."""
    folder = _song_dir(song_id)
    _read_meta(folder)
    _write_json(os.path.join(folder, "lyrics.json"), {"lines": None, "dropped": True, "at": time.time()})


# ---------- key ----------
# Krumhansl–Kessler key profiles (Krumhansl 1990, Cognitive Foundations of Musical Pitch), from C.
KK_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KK_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def _key(mono: np.ndarray) -> dict:
    """Most likely key of the pitched stems (drums left out): the song's average chroma correlated with each of the
    24 rotated profiles. pc: tonic pitch class (0 = C); r: the correlation; alt: the runner-up, often the relative key."""
    import librosa
    y = librosa.resample(mono.astype(np.float32), orig_sr=SR, target_sr=22050)
    chroma = librosa.feature.chroma_cqt(y=y, sr=22050, hop_length=4096).mean(axis=1)
    scores = sorted(((float(np.corrcoef(chroma, np.roll(prof, pc))[0, 1]), pc, mode)
                     for mode, prof in (("major", KK_MAJOR), ("minor", KK_MINOR)) for pc in range(12)), reverse=True)
    (r, pc, mode), (r2, pc2, mode2) = scores[0], scores[1]
    return {"pc": pc, "mode": mode, "r": round(r, 3), "alt": {"pc": pc2, "mode": mode2, "r": round(r2, 3)}}


def song_info(song_id: str) -> dict:
    """meta.json without the beat list, plus the vocal range. Songs added before keys were read get theirs worked out
    (a few seconds) and saved the first time."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    tonal = [n for n in meta.get("stems", []) if n != "drums"]
    if "key" not in meta and tonal and importlib.util.find_spec("librosa"):
        parts = [_decode_stereo(os.path.join(folder, n + ".mp3")).mean(0) for n in tonal]
        n = min(len(p) for p in parts)
        meta["key"] = _key(sum(p[:n] for p in parts))
        _update_meta(folder, key=meta["key"])
    info = {k: v for k, v in meta.items() if k != "beats"}
    info["beatCount"] = len(meta.get("beats") or [])
    info["split"] = _has_split(folder)
    if "vocals" in meta.get("stems", []):
        data = get_melody(song_id)
        ends = _extremes(data["notes"])
        if ends:
            (lo, lo_at), (hi, hi_at), mostly = ends
            info["vocals"] = {"lo": lo, "hi": hi, "mostly": mostly, "loAt": lo_at, "hiAt": hi_at}
        else:
            info["vocals"] = None
    return info


HELD, ENOUGH, LEAP = 0.2, 0.4, 4  # s a note lasts, s sung at a pitch, semitones to the next pitch in
PHRASE_GAP, SLIP = 1.0, 7  # s to the nearest note for it to be in a phrase; semitones away from every neighbour


def _extremes(notes: list) -> tuple | None:
    """The melody's lowest and highest notes that were really sung, each with the longest stretch to hear it, and
    where it mostly sits: ((midi, [t0, t1]), (midi, [t0, t1]), [lo, hi]). Left out: notes shorter than HELD (breaths,
    consonants), notes with no other note within PHRASE_GAP (a stray sound in a rest), and notes more than SLIP
    semitones from every neighbour (the pitch tracker jumping an octave). A pitch then needs ENOUGH time in all, and
    one more than LEAP semitones beyond the rest at either end goes too. Where it mostly sits is the 3rd to 97th
    percentile of the notes kept, so it's never outside the lowest and highest (melody.json's "range", of every note,
    can be). None when nothing is left."""
    def sung_note(i):
        a, b, m = notes[i]
        near = [notes[j][2] for j in (i - 1, i + 1) if 0 <= j < len(notes)
                and (notes[j][0] - b if j > i else a - notes[j][1]) <= PHRASE_GAP]
        return b - a >= HELD and near and any(abs(m - x) <= SLIP for x in near)
    held = [n for i, n in enumerate(notes) if sung_note(i)]
    time: dict[int, float] = {}
    for a, b, m in held:
        time[m] = time.get(m, 0.0) + b - a
    sung = sorted(m for m, t in time.items() if t >= ENOUGH)
    while len(sung) > 2 and sung[1] - sung[0] > LEAP:
        sung.pop(0)
    while len(sung) > 2 and sung[-1] - sung[-2] > LEAP:
        sung.pop()
    if not sung:
        return None
    at = lambda m: max((n for n in held if n[2] == m), key=lambda n: n[1] - n[0])[:2]  # noqa: E731
    mids = [m for _, _, m in held if sung[0] <= m <= sung[-1]]
    return (sung[0], at(sung[0])), (sung[-1], at(sung[-1])), [int(np.percentile(mids, 3)), int(np.percentile(mids, 97))]


# ---------- lead vocal ----------
def lead_available() -> bool:
    return importlib.util.find_spec("audio_separator") is not None


def _ffmpeg_on_path():
    """audio-separator runs plain "ffmpeg"; when none is installed, expose the bundled binary under that name."""
    if shutil.which("ffmpeg"):
        return
    d = os.path.join(DATA, ".ffmpeg")
    exe = os.path.join(d, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not os.path.isfile(exe):
        os.makedirs(d, exist_ok=True)
        try:
            os.link(ffmpeg_exe(), exe)  # a hard link takes no extra space
        except OSError:
            shutil.copy2(ffmpeg_exe(), exe)
    on_path(d)


@contextlib.contextmanager
def _creep(job, share: tuple[float, float], expected: float):
    """Move a job's progress through `share` over about `expected` seconds, for a step that reports none."""
    if job is None:
        yield
        return
    stop = threading.Event()

    def tick():
        t0 = time.time()
        while not stop.wait(0.5):
            _set(job, progress=share[0] + (share[1] - share[0]) * (1 - np.exp(-(time.time() - t0) / expected)))
    threading.Thread(target=tick, daemon=True).start()
    try:
        yield
    finally:
        stop.set()


_in_thread = threading.local()  # .job: the job whose lead vocal is being separated in this thread


def _checked(iterable, *_args, **_kw):
    """Stands in for tqdm in audio-separator's model code: the same loop with no progress bar in the terminal, and a
    stop at the next chunk once the job is cancelled."""
    for item in iterable:
        _check(getattr(_in_thread, "job", None))
        yield item


def _lead_vocal(vocals: np.ndarray, job=None, share: tuple[float, float] = (0.0, 1.0)) -> np.ndarray | None:
    """The lead vocal alone, (2, n) at SR, from the vocal stem: a karaoke model moves backing vocals, harmonies and
    vocal chops out of it. None when the model's package isn't installed."""
    if not lead_available():
        return None
    import logging

    import soundfile as sf
    if importlib.util.find_spec("audioread") is None:  # set up before librosa 1.0 stopped bringing it along
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q", "audioread>=3.0"])
        importlib.invalidate_caches()
    from audio_separator.separator import Separator
    from audio_separator.separator.architectures import mdxc_separator
    mdxc_separator.tqdm = _checked  # the model's loop over the song's chunks then stops when the job is cancelled
    _ffmpeg_on_path()
    if job:
        first = not os.path.isfile(os.path.join(MODEL_DIR, LEAD_MODEL))
        _stage(job, "Downloading the lead-vocal model (first time only, ≈200 MB)" if first else "Taking out backing vocals and chops",
               share[0])
    expected = vocals.shape[1] / SR * (0.2 if device() == "cuda" else 1.5)
    _in_thread.job = job
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, _creep(job, share, expected):
            src = os.path.join(tmp, "vocals.wav")
            sf.write(src, vocals.T, SR)
            sep = Separator(log_level=logging.WARNING, model_file_dir=MODEL_DIR, output_dir=tmp, output_format="WAV",
                            mdxc_params={"overlap": LEAD_OVERLAP})
            sep.load_model(model_filename=LEAD_MODEL)
            if job:
                _check(job)
                _set(job, stage="Taking out backing vocals and chops")
            lead = [f for f in sep.separate(src) if "(Vocals)" in os.path.basename(f)][0]
            y, sr = sf.read(os.path.join(tmp, os.path.basename(lead)), dtype="float32", always_2d=True)
            del sep
    finally:
        _in_thread.job = None
        _free_gpu()
    if sr != SR:
        raise RuntimeError(f"The lead-vocal model returned {sr} Hz audio.")
    return y.T.copy()


# ---------- lead and backing vocals ----------
# The player shows the vocal stem as two tracks, lead and backing.
_split_lock = threading.Lock()


def _has_split(folder: str) -> bool:
    return all(os.path.isfile(os.path.join(folder, n)) for n in ("lead.mp3", "backing.mp3"))


def _write_split(folder: str, vocals: np.ndarray, lead: np.ndarray, lead_too: bool = True):
    n = min(vocals.shape[1], lead.shape[1])
    if lead_too:
        _encode_mp3(lead[:, :n], os.path.join(folder, "lead.mp3"))
    _encode_mp3(vocals[:, :n] - lead[:, :n], os.path.join(folder, "backing.mp3"))


def _ensure_split(folder: str, job=None, share: tuple[float, float] = (0.0, 1.0)) -> bool:
    """lead.mp3 and backing.mp3, separating the lead vocal first if there is none yet (about a minute). False when the
    song has no vocal stem or the lead model isn't installed."""
    with _split_lock:
        if _has_split(folder):
            return True
        vocals = os.path.join(folder, "vocals.mp3")
        if not os.path.isfile(vocals):
            return False
        vox, lead_path = _decode_stereo(vocals), os.path.join(folder, "lead.mp3")
        if os.path.isfile(lead_path):
            _write_split(folder, vox, _decode_stereo(lead_path), lead_too=False)
            return True
        if job:
            _set(job, status="queued", stage="Waiting for the previous song to finish")
        with _work_lock:  # one model on the GPU at a time
            if job:
                _set(job, status="running")
            lead = _lead_vocal(vox, job, share)
        if lead is None:
            return False
        _write_split(folder, vox, lead)
        return True


_split_jobs: dict[str, str] = {}  # song id -> its split job, so a page opened twice doesn't start two


def start_split(song_id: str) -> str:
    """Split the vocal stem of a song added before backing vocals were split off. The page asks when it opens such a
    song; a split already under way for it is returned instead of starting another."""
    folder = _song_dir(song_id)
    if not os.path.isfile(os.path.join(folder, "vocals.mp3")):
        raise ValueError("This song has no vocal track.")
    if not lead_available():
        raise ValueError("The lead-vocal model isn’t installed.")
    running = get_job(_split_jobs.get(song_id, ""))
    if running and running["status"] in ("queued", "running"):
        return running["id"]

    def work(job):
        _ensure_split(folder, job, (0.02, 0.95))
        _set(job, songId=song_id)

    _split_jobs[song_id] = _run(_new_job("split"), work)
    return _split_jobs[song_id]


# ---------- guitar and keys ----------
# A song's Other track divided into guitar, keys and what's left, asked for on that track in the Studio. The 6-stem
# model (OTHER_MODEL) is given the whole song, the kind of audio it was trained on, but it only says how Other
# divides: at each moment and pitch (an STFT, OTHER_FFT samples a frame), its guitar, piano and other tracks' powers
# are the shares of the song's own Other that go to each (a Wiener filter). So the three add up to the Other there
# was, sample for sample, and the song sounds as it did till one of them is moved; nothing of the voice, drums or bass
# comes into them, and those three stay the 4-stem model's, the better ones. The model's piano takes in organs and
# synths, and other instruments at times (why a song isn't split in 6 as it's added): the page calls its track Keys.
# OTHER_FFT is the frame the model itself works in. Checked on made-up tones only: nobody has listened to a real
# song's yet.
OTHER_MODEL = "htdemucs_6s"
OTHER_FFT = 4096  # samples a frame (93 ms), a quarter of it between frames
OTHER_WHOLE = "other-whole.mp3"  # Other as it was before, kept beside the three: a split cut off halfway starts from it again
_other_jobs: dict[str, str] = {}  # song id -> its job, so a page opened twice doesn't start two


def _frames_of(x: np.ndarray, at: int, count: int) -> np.ndarray:
    """count frames of x (n,) from frame at, windowed, as their spectra (count, OTHER_FFT / 2 + 1). x was padded with a
    frame of silence at each end, so every sample of the song is under four whole windows."""
    hop = OTHER_FFT // 4
    view = np.lib.stride_tricks.sliding_window_view(x[at * hop: (at + count - 1) * hop + OTHER_FFT], OTHER_FFT)[::hop]
    return np.fft.rfft(view * _other_window())


@lru_cache(maxsize=1)
def _other_window() -> np.ndarray:
    """The square root of a Hann window: applied going in and coming out, four overlapping make a constant 2."""
    return np.sqrt(0.5 - 0.5 * np.cos(2 * np.pi * np.arange(OTHER_FFT) / OTHER_FFT)).astype(np.float32)


def _divide_other(other: np.ndarray, guitar: np.ndarray, piano: np.ndarray, rest: np.ndarray, progress=None) -> tuple:
    """other (2, n), a song's Other track, as (guitar, keys, what's left), each (2, n), adding up to it: its share at
    each moment and pitch that the model's guitar and piano tracks have of the model's three (guitar, piano, rest, each
    (2, m), by their powers). Where the model heard nothing, Other stays whole in what's left. progress(0…1) as it goes."""
    n, hop, win = other.shape[1], OTHER_FFT // 4, _other_window()
    count = (n + OTHER_FFT) // hop + 1  # frames, over a frame of silence before the song and one after

    def padded(x):  # as long as other, in silence past its own end, between two frames of it
        out = np.zeros((count - 1) * hop + OTHER_FFT, dtype=np.float32)
        out[OTHER_FFT: OTHER_FFT + min(n, x.shape[0])] = x[:n]
        return out

    out = [np.zeros((2, (count - 1) * hop + OTHER_FFT), dtype=np.float32) for _ in range(2)]
    block = 256  # frames at a time (about 6 s): a few MB each, however long the song
    for c in range(2):
        src, model = padded(other[c]), [padded(x[c]) for x in (guitar, piano, rest)]
        for at in range(0, count, block):
            k = min(block, count - at)
            power = [np.abs(_frames_of(x, at, k)) ** 2 for x in model]
            spec = _frames_of(src, at, k) / (power[0] + power[1] + power[2] + 1e-10)
            for part, pw in zip(out, power[:2]):
                frames = np.fft.irfft(spec * pw, OTHER_FFT).astype(np.float32) * win
                for r in range(4):  # every fourth frame lies end to end with the next: added in at once
                    f = frames[r::4]
                    a = (at + r) * hop
                    part[c, a: a + len(f) * OTHER_FFT] += f.reshape(-1)
            if progress:
                progress((c + (at + k) / count) / 2)
    g, p = (x[:, OTHER_FFT: OTHER_FFT + n] / 2 for x in out)
    return g, p, other - g - p


def start_other(song_id: str) -> str:
    """Divide a song's Other track into guitar, keys (piano.mp3) and what's left (other.mp3), in the background: the
    6-stem model over the song's original audio (about as long as its first split took; the first time, the model is
    downloaded too, 50 MB), then _divide_other. Its tracks then are vocals, drums, bass, guitar, piano, other; the two
    new ones take Other's volume, mute, solo and kept parts, so the song plays as it did. Returns the job's id; one
    already under way for the song is returned instead of starting another."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not installed():
        raise ValueError("Pitchroom’s tools aren’t installed yet.")
    if "other" not in meta["stems"] or not os.path.isfile(os.path.join(folder, "other.mp3")):
        raise ValueError("This song has no Other track.")
    if "guitar" in meta["stems"] or "piano" in meta["stems"]:
        raise ValueError("This song’s guitar and keys are split out already.")
    source = _saved(folder, "source")
    if not source:
        raise ValueError("This song’s original audio isn’t in its folder any more.")
    running = get_job(_other_jobs.get(song_id, ""))
    if running and running["status"] in ("queued", "running"):
        return running["id"]

    def work(job):
        _set(job, status="running")
        _stage(job, "Reading the audio", 0.02)
        wav = _decode_stereo(os.path.join(folder, source))
        whole = os.path.join(folder, OTHER_WHOLE)
        other = _decode_stereo(whole if os.path.isfile(whole) else os.path.join(folder, "other.mp3"))
        _set(job, status="queued", stage="Waiting for the previous song to finish")
        with _turn(job):  # one model on the GPU at a time
            _set(job, status="running")
            _stage(job, f"Loading the separation model ({MODELS[OTHER_MODEL]})", 0.04)
            _get_model(OTHER_MODEL)
            _stage(job, f"Separating on {device().upper()}", 0.06)
            names, stems = _separate(job, wav, OTHER_MODEL, (0.06, 0.8))
            _model_cache.pop(OTHER_MODEL, None)  # asked for once a song at most: not kept in memory beside the 4-stem model
        cut = int(round(float(meta.get("cut") or 0) * SR))  # a cover's tracks start that far into its video (_cut_start)
        model = [stems[names.index(k)][:, cut:] for k in ("guitar", "piano", "other")]
        del wav, stems
        parts = _divide_other(other, *model, progress=lambda f: (_check(job), _set(job, progress=0.8 + 0.1 * f)))
        _stage(job, "Saving tracks", 0.9)
        made = [(os.path.join(folder, f"split-{k}.mp3"), os.path.join(folder, k + ".mp3")) for k in ("guitar", "piano", "other")]
        try:
            for i, ((tmp, _), x) in enumerate(zip(made, parts)):
                _check(job)
                _encode_mp3(x, tmp)
                _set(job, progress=0.9 + 0.09 * (i + 1) / 3)
            while True:  # in their places once no key or tempo of this song is being made (it would be of the old Other), and none starts meanwhile
                with _key_lock:
                    with _jobs_lock:
                        busy = any(k[0] == song_id and _jobs.get(j, {}).get("status") in ("queued", "running") for k, j in _key_jobs.items())
                    if not busy:
                        _set(job, stems=_put_other(folder, whole, made))  # (its tracks now: the page, with the song open, takes them up)
                        break
                _check(job)
                time.sleep(0.25)
        finally:
            for tmp, _ in made:
                with contextlib.suppress(OSError):
                    os.remove(tmp)

    job = _new_job("other")
    job["songId"] = song_id
    job["front"] = True  # asked for by someone looking at the song: next in line, ahead of songs still to be added (_in_line)
    _other_jobs[song_id] = _run(job, work)
    return _other_jobs[song_id]


def _put_other(folder: str, whole: str, made: list) -> list[str]:
    """The three tracks into their places (made: [(written, place)], Other's last), and the song's meta with them: the
    Other there was is kept (OTHER_WHOLE) before what's left takes its name, so a moment's power cut between the two
    leaves a song that can be split again. The keys and tempos made of the old Other go: they're made again when chosen.
    Returns the song's stems as they are now."""
    if not os.path.isfile(os.path.join(folder, "meta.json")):  # deleted meanwhile
        raise Cancelled
    for tmp, path in made[:2]:
        _retry(os.replace, tmp, path)
    if not os.path.isfile(whole):
        _retry(os.replace, made[2][1], whole)
    _retry(os.replace, *made[2])
    with _meta_lock:
        meta = _read_meta(folder)
        meta["stems"] = [n for n in ["vocals", "drums", "bass", "guitar", "piano", "other"] if n in meta["stems"] or n in ("guitar", "piano")]
        meta["otherModel"] = OTHER_MODEL
        for field in ("keep", "mix"):  # Other's kept parts and its place in the mix: the two new tracks' too
            had = meta.get(field) if isinstance(meta.get(field), dict) else None
            box = had.get("tracks") if field == "mix" and had else had
            if isinstance(box, dict) and "other" in box:
                box["guitar"] = box["piano"] = box["other"]
        _write_json(os.path.join(folder, "meta.json"), meta, ensure_ascii=False)
    keys = os.path.join(folder, "keys")
    for d in os.listdir(keys) if os.path.isdir(keys) else []:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(keys, d, "other.mp3"))
    return meta["stems"]


# Kept parts (meta "keep": {track: [[t0, t1], …]}): stretches of a track that play even while it's muted, so a muted
# lead can still sing the bits left to it. The page plays them; export() and the takes' mixes take them as "only".
FADE = 0.03  # s: fade at the edges of a kept part


def _parts(dur: float, ranges) -> list:
    """Stretches as [[start, end], …] in seconds: sorted, clipped to the song, at least 0.2 s, ones that touch joined."""
    parts = []
    for r in ranges or []:
        try:
            a, b = sorted((float(r[0]), float(r[1])))
        except (TypeError, ValueError, IndexError):
            raise ValueError("Each part is a start and an end in seconds.") from None
        a, b = max(0.0, a), min(dur, b)
        if b - a >= 0.2:
            parts.append([round(a, 2), round(b, 2)])
    out = []
    for a, b in sorted(parts):
        if out and a <= out[-1][1] + 2 * FADE:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def set_keep(song_id: str, keep) -> dict:
    """Save a song's kept parts, {track: parts} for its own tracks (each tidied by _parts; tracks without any left out).
    Songs that kept their vocals whole in parts ("unsplit", from before) have those taken over as the lead's by the
    page; saving clears them. Returns what was saved."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not isinstance(keep, dict):
        raise ValueError("Send the kept parts as {track: [[start, end], …]}.")
    names = set(_tracks(folder, meta)) | {"vocals"}
    out = {}
    for name, ranges in keep.items():
        if name in names and (parts := _parts(float(meta["duration"]), ranges)):
            out[name] = parts
    _update_meta(folder, keep=out, unsplit=[])
    return out


# Phrase marks (meta "phraseMarks": [{t, kind, by}], with Developer tools on in the settings): where Practice's phrases
# should have been cut ("split", t in the phrase) or joined ("merge", t in the gap between two), and whether those
# phrases were the lyrics' lines or the stretches between breaths ("lyrics" | "breaths"). Copied from Practice into a
# chat, to fix how phrases are made.
def set_phrase_marks(song_id: str, marks) -> list:
    """Save a song's phrase marks, sorted, at most 500. Returns what was saved."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not isinstance(marks, list) or len(marks) > 500:
        raise ValueError("Send the marks as [{t, kind, by}, …], 500 at most.")
    out = []
    for m in marks:
        try:
            t = float(m["t"])
        except (TypeError, ValueError, KeyError):
            raise ValueError("Each mark is a time in seconds.") from None
        if m.get("kind") not in ("split", "merge") or m.get("by") not in ("lyrics", "breaths"):
            raise ValueError("A mark is a split or a merge, of lyrics' or breaths' phrases.")
        if 0 <= t <= float(meta["duration"]):
            out.append({"t": round(t, 2), "kind": m["kind"], "by": m["by"]})
    out.sort(key=lambda m: m["t"])
    _update_meta(folder, phraseMarks=out)
    return out


# Truth marks (truth.json, tapped in Practice with Developer tools on): {marks: [{line, text, t, rate}]}, a lyric line by its
# place, its text then (changed lyrics don't score against old marks), where it was heard to start, and the speed it played at.
def get_truth(song_id: str) -> dict:
    """truth.json, or no marks yet. A damaged file raises, so nothing saves over it."""
    folder = _song_dir(song_id)
    _read_meta(folder)
    path = os.path.join(folder, "truth.json")
    return _load_json(path) if os.path.isfile(path) else {"marks": []}


def set_truth(song_id: str, marks) -> list:
    """Save a song's truth marks, one a line, by line, 2000 at most. Returns what was saved."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not isinstance(marks, list) or len(marks) > 2000:
        raise ValueError("Send the marks as [{line, text, t, rate}, …], 2000 at most.")
    out = {}
    try:
        for m in marks:
            line, t, rate = int(m["line"]), float(m["t"]), float(m["rate"])
            if line >= 0 and 0 <= t <= float(meta["duration"]) and rate > 0:
                out[line] = {"line": line, "text": str(m["text"])[:2000], "t": round(t, 3), "rate": round(rate, 3)}
    except (TypeError, ValueError, KeyError):
        raise ValueError("Each mark is {line, text, t, rate}.") from None
    saved = [out[k] for k in sorted(out)]
    _write_json(os.path.join(folder, "truth.json"), {"marks": saved}, ensure_ascii=False)
    return saved


# Notes (notes.json, dropped on Practice's timeline with T): {notes: [{t, text, line}]}: where in the song, what was said
# about it, and the lyric line showing then (so whoever reads them knows where to look).
def get_notes(song_id: str) -> dict:
    """notes.json, or no notes yet."""
    folder = _song_dir(song_id)
    _read_meta(folder)
    path = os.path.join(folder, "notes.json")
    return _load_json(path) if os.path.isfile(path) else {"notes": []}


def set_notes(song_id: str, notes) -> list:
    """Save a song's notes, in time order, 500 at most. Returns what was saved."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not isinstance(notes, list) or len(notes) > 500:
        raise ValueError("Send the notes as [{t, text, line}, …], 500 at most.")
    out = []
    try:
        for n in notes:
            t = float(n["t"])
            if 0 <= t <= float(meta["duration"]):
                out.append({"t": round(t, 3), "text": str(n.get("text") or "")[:2000], "line": str(n.get("line") or "")[:500]})
    except (TypeError, ValueError, KeyError):
        raise ValueError("Each note is {t, text, line}.") from None
    out.sort(key=lambda n: n["t"])
    path = os.path.join(folder, "notes.json")
    if not out and os.path.isfile(path) and (_load_json(path).get("notes") or []):  # cleared for a new round: the old round is kept beside it
        os.replace(path, os.path.join(folder, time.strftime("notes-%Y%m%d-%H%M%S.json")))
        return out
    _write_json(path, {"notes": out}, ensure_ascii=False)
    return out


def set_mix(song_id: str, mix) -> dict:
    """Save a song's mix as set in the Studio: {tracks: {name: {vol, mute, solo}}, click: {mute, solo, vol, bpb,
    offset}}, for its own tracks; volumes 0…1.5. Returns what was saved."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not isinstance(mix, dict) or not isinstance(mix.get("tracks"), dict):
        raise ValueError("Send the mix as {tracks: {name: {vol, mute, solo}}, click: {…}}.")
    names = set(_tracks(folder, meta))

    def one(t, extra=()):
        if not isinstance(t, dict):
            raise ValueError("Each track's mix is {vol, mute, solo}.")
        try:
            out = {"vol": round(min(1.5, max(0.0, float(t.get("vol", 1)))), 2), "mute": bool(t.get("mute")), "solo": bool(t.get("solo"))}
        except (TypeError, ValueError):
            raise ValueError("A track's volume is a number.") from None
        return out | {k: t[k] for k in extra if k in t}

    out = {"tracks": {n: one(t) for n, t in mix["tracks"].items() if n in names}}
    if isinstance(mix.get("click"), dict):
        c = one(mix["click"])
        bpb = mix["click"].get("bpb", 4)
        c["bpb"] = bpb if bpb in (2, 3, 4, 6) else 4
        off = mix["click"].get("offset", 0)
        c["offset"] = off if isinstance(off, int) and 0 <= off < c["bpb"] else 0
        out["click"] = c
    _update_meta(folder, mix=out)
    return out


def _parts_mask(n: int, ranges: list) -> np.ndarray:
    """Per sample: 1 inside the parts, 0 outside, ramping over FADE at their edges."""
    m = np.zeros(n, dtype=np.float32)
    for a, b in ranges:
        i0, i1 = max(0, int((a - FADE) * SR)), min(n, int((b + FADE) * SR) + 1)
        if i0 < i1:
            t = np.arange(i0, i1, dtype=np.float32)
            m[i0:i1] = np.maximum(m[i0:i1], np.clip(1 - np.maximum(a * SR - t, t - b * SR) / (FADE * SR), 0, 1))
    return m


def _vocal_parts(folder: str, key: int = 0, speed: float = 1.0) -> dict:
    """{lead, backing}, (2, n) each, in that key at that speed, cut to the same length."""
    lead, back = _decode_stereo(_track_path(folder, "lead", key, speed)), _decode_stereo(_track_path(folder, "backing", key, speed))
    n = min(lead.shape[1], back.shape[1])
    return {"lead": lead[:, :n], "backing": back[:, :n]}

def _tracks(folder: str, meta: dict) -> list[str]:
    """The player's tracks: the stems, with vocals as lead + backing once split."""
    split = _has_split(folder)
    return [t for n in meta["stems"] for t in (["lead", "backing"] if n == "vocals" and split else [n])]


# ---------- melody (Practice) ----------
_melody_lock = threading.Lock()  # one rebuild at a time, so two pages asking at once don't both build it


def _save_melody(folder: str, vocals_mono: np.ndarray, drums_mono: np.ndarray | None = None, lead: bool = False,
                 backing_mono: np.ndarray | None = None, syl: dict | None = None, device: str | None = None) -> dict:
    """melody.json: the bars of the lead vocal (or of the whole vocal stem without the lead model), with the backing
    stem checked for leakage and, once the song has lyrics, cuts where their syllables start (syl: _syllables())."""
    data = _melody_data(vocals_mono, drums_mono, lead, backing_mono, syl, device)
    _write_json(os.path.join(folder, "melody.json"), data, separators=(",", ":"))
    return data


def _melody_data(vocals_mono, drums_mono=None, lead=False, backing_mono=None, syl=None, device=None, st=None) -> dict:
    import melody
    try:
        _fetch_rmvpe()
    except Exception as e:  # noqa: BLE001  (offline: read with pYIN now, and again once the model is there)
        print(f"Couldn't get the melody model: {e}", file=sys.stderr)
    data = melody.extract(vocals_mono, drums=drums_mono, backing=backing_mono,
                          syllables=syl["onsets"] if syl else None, device=device, st=st)
    data["lead"] = lead  # built from the lead vocal alone
    data["lyricsAt"] = syl["at"] if syl else None  # the lyrics.json whose syllables cut the bars
    data["sylFailed"] = bool(syl and syl.get("failed"))  # its syllables couldn't be had (a model missing, offline)
    return data


def _melody_of(folder: str, split: bool, syl: dict | None = None, device: str | None = None) -> dict:
    """_melody_data from the song's files: lead.mp3 and backing.mp3 once split, else vocals.mp3."""
    st = (syl or {}).pop("st", None)
    if st and st["rm"]:  # _syllables has just read both stems (with pYIN, for want of rmvpe.pt: read again, _melody_data fetches it)
        return _melody_data(None, lead=True, syl=syl, device=device, st=st)
    if split:
        lead = _decode_stereo(os.path.join(folder, "lead.mp3")).mean(0)
        back = _decode_stereo(os.path.join(folder, "backing.mp3")).mean(0)
    else:
        lead, back = _decode_stereo(os.path.join(folder, "vocals.mp3")).mean(0), None
    return _melody_data(lead, lambda: _drums_mono(folder), split, back, syl, device)


def _lyrics_data(folder: str) -> dict | None:
    """lyrics.json when it has lines (the bars then follow their syllables), else None."""
    path = os.path.join(folder, "lyrics.json")
    try:
        data = _load_json(path) if os.path.isfile(path) else None
    except ValueError:
        return None
    return data if data and data.get("lines") else None


OFF_RUN, OFF_REGRET, OFF_SHARE, OFF_MATCH = 8, -12.0, 0.2, 0.6  # _off_lines: lines in a row, their mean regret, share of the song's lines, lyrics.json's match


def _off_lines(lines: list, match: float | None) -> int:
    """How many of syllables.align_lyrics' lines look unsung in this recording (another edit's verse), if a good share do, else 0: lines dropped over silence
    (_unsung), and any OFF_RUN lines in a row the chain fits badly (one line alone says nothing: right and wrong ones overlap). Only with a low match too: a verse
    nobody sings takes that much off it. For a note on the page; it moves nothing."""
    if match is None or match >= OFF_MATCH:
        return 0
    fit, off = [x for x in lines if x.get("regret") is not None], {x["i"] for x in lines if x.get("dropped")}
    for k in range(len(fit) - OFF_RUN + 1):
        if sum(x["regret"] for x in fit[k: k + OFF_RUN]) < OFF_REGRET * OFF_RUN:
            off |= {x["i"] for x in fit[k: k + OFF_RUN]}
    return len(off) if len(off) >= max(4, OFF_SHARE * len(lines)) else 0


def _syllables(folder: str, lyr: dict | None, job=None, share: tuple[float, float] = (0.0, 1.0),
               device: str | None = None, fetch: bool = True) -> dict | None:
    """{at, onsets, lines}: every sung syllable of lyrics.json (lyr) on lead.mp3, kept in syllables.json for the
    lyrics.json it came from (its "at"): where the bars may be cut, and the lines as they're sung (get_lyrics). None
    without lyrics or a lead vocal; {at, onsets: [], failed} when the syllable models can't be had (the bars are then
    cut by the sound alone, and again once they're there; the page has Whisper's words). fetch: download the models if
    they're missing (a lyrics job does; Practice opening a song doesn't wait for a GB)."""
    if not lyr or not os.path.isfile(os.path.join(folder, "lead.mp3")):
        return None
    path = os.path.join(folder, "syllables.json")
    try:
        old = _load_json(path) if os.path.isfile(path) else None
    except ValueError:
        old = None
    import melody
    import syllables
    st = None  # both stems' read, once made: handed on to the bars (_melody_of)
    if old and old.get("at") == lyr.get("at") and old.get("v") == syllables.VERSION:
        return old
    try:
        if fetch:
            _fetch_syllable_models(syllables.languages(lyr["lines"]), job, (share[0], share[0] + 0.8 * (share[1] - share[0])))
        if job:
            _stage(job, "Timing the lyrics' syllables", share[0] + 0.8 * (share[1] - share[0]))
        lead = _decode_stereo(os.path.join(folder, "lead.mp3")).mean(0)
        whole = os.path.join(folder, "vocals.mp3")
        st = melody.analyse(lead, 440.0, _decode_stereo(os.path.join(folder, "backing.mp3")).mean(0), device)  # the bars' read too: RMVPE loaded once
        al = syllables.align_lyrics(lead, lyr["lines"], dev=device, cues=melody.cues(lead, device, st), lrc=lyr.get("lrc"),
                                    whole=_decode_stereo(whole).mean(0) if os.path.isfile(whole) else None)
    except Exception as e:  # noqa: BLE001
        print(f"No syllables for library/{os.path.basename(folder)}: {e}", file=sys.stderr)
        return {"at": lyr.get("at"), "onsets": [], "failed": str(e)[:200] or e.__class__.__name__, "v": syllables.VERSION, "st": st}
    data = {"at": lyr.get("at"), "onsets": [[round(t, 3), s] for t, s in al["onsets"]], "lines": al["sung"], "skipped": al.get("skipped"), "offLines": _off_lines(al["lines"], lyr.get("match")), "v": syllables.VERSION}
    _write_json(path, data, ensure_ascii=False, separators=(",", ":"))
    data["st"] = st  # (not saved: _melody_of's, which lets it go)
    return data


def _showable(v, module) -> bool:
    """What a song has, worked out by version v of melody or syllables, can still be shown (their SHOWN_FROM)."""
    return isinstance(v, int) and v >= module.SHOWN_FROM


def _melody_outdated(folder: str, data: dict, versions: bool = True) -> bool:
    """melody.json (data) is to be read again: the extraction changed (melody.VERSION), it came from the whole vocal
    stem and the lead model is installed now, the lyrics changed or their syllables were worked out differently, or it
    was read without a model that's there now (_stale). Without versions: only what can't wait. A song whose melody or
    syllables are just from an older logic (and can still be shown, _showable) is opened as it is: working it out again takes
    the GPU for a while and moves what the singer has got used to, so its page asks (update_state, retime_song)."""
    import melody
    import syllables
    running = get_job(_lyrics_jobs.get(os.path.basename(folder), ""))
    if data and running and running["status"] in ("queued", "running"):  # being lined up: the bars follow when it's done
        return False
    lyr = _lyrics_data(folder) if data.get("lead") else None
    old = (lambda v, module: v != module.VERSION) if versions else (lambda v, module: not _showable(v, module))
    if old(data.get("v"), melody) or not (data.get("lead") or not lead_available()) or data.get("lyricsAt") != (lyr or {}).get("at"):
        return True
    path = os.path.join(folder, "syllables.json")
    try:
        syl = _load_json(path) if lyr and os.path.isfile(path) else None
    except ValueError:
        syl = None
    running = get_job(_lyrics_jobs.get(os.path.basename(folder), ""))
    if running and running["status"] in ("queued", "running"):  # being lined up: its syllables.json runs ahead of lyrics.json till it's done, and the bars follow
        return False
    # (its syllables couldn't be had: left as it is until they can, _stale)
    return (not data.get("sylFailed") and bool(syl and (old(syl.get("v"), syllables) or syl.get("at") != lyr.get("at") or os.path.getmtime(path) > os.path.getmtime(os.path.join(folder, "melody.json"))))) or _stale(data, lyr, os.path.getmtime(os.path.join(folder, "melody.json")))  # (syllables.json is written first: newer means the bars never came)


_STARTED = time.time()


def _stale(data: dict, lyr: dict | None, read_at: float = 0.0) -> bool:
    """melody.json (written at read_at) was read with less than the app has now: pYIN for want of rmvpe.pt, or without the syllables of its
    lyrics for want of their models, and those are there now. Models there and it failed all the same: again once a run, not at every open."""
    import melody
    if data.get("tracker") == "pyin" and importlib.util.find_spec("torch") and any(os.path.isfile(p) for p in melody.RMVPE_PATHS):
        return True
    if data.get("sylFailed") and lyr:
        import syllables
        models = [os.path.join(MODEL_DIR, syllables.MODEL_FILES[g][0], "model.safetensors") for g in syllables.languages(lyr["lines"])]
        return all(os.path.isfile(p) for p in models) and (read_at < _STARTED or any(os.path.getmtime(p) > read_at for p in models))
    return False


def _drums_mono(folder: str) -> np.ndarray | None:
    drums = os.path.join(folder, "drums.mp3")
    return _decode_stereo(drums).mean(0) if os.path.isfile(drums) else None


def _splice(data: dict, ranges: list) -> dict:
    """The lead vocal's notes and contour, with those of all the vocals (data["full"]) inside the unsplit parts."""
    inside = lambda t: any(a <= t < b for a, b in ranges)  # noqa: E731
    full = data["full"]
    notes = sorted([n for n in data["notes"] if not inside((n[0] + n[1]) / 2)] + [n for n in full["notes"] if inside((n[0] + n[1]) / 2)])
    gaps = [[t, None] for a, b in ranges for t in (a, b)]  # break the line where the source changes
    contour = sorted([c for c in data["contour"] if not inside(c[0])] + [c for c in full["contour"] if inside(c[0])] + gaps,
                     key=lambda c: c[0])
    mids = [n[2] for n in notes]
    rng = [int(np.percentile(mids, 3)), int(np.percentile(mids, 97))] if mids else None
    return {k: v for k, v in data.items() if k != "full"} | {"notes": notes, "contour": contour, "range": rng}


def get_melody(song_id: str, renew: bool = False) -> dict:
    """Cached melody.json. Rebuilt when it came from the whole vocal stem and the lead model is installed now (the lead
    vocal is separated first: about a minute, once per song), when the lyrics changed (their syllables cut the bars: the
    first time they're timed on the lead vocal, 10-20 s on a GPU), or when it was read without a model that's there now;
    and, with renew, when the logic that read it or timed its syllables has moved on (else it's opened as it is, see
    _melody_outdated). On the GPU unless a separation has it (then on the CPU, a minute or so). With unsplit parts, those
    take the notes of all the vocals, read once (a few seconds) and kept in melody.json as "full"."""
    import melody
    folder = _song_dir(song_id)
    path = os.path.join(folder, "melody.json")
    try:  # ready as it is: no waiting for another song's being built
        ready = _load_json(path) if os.path.isfile(path) else None
    except ValueError:
        ready = None
    if ready and "full" in ready and ready.get("lead") and (ranges := _read_meta(folder).get("unsplit")) and not _melody_outdated(folder, ready, renew):
        return _splice(ready, ranges)  # (read already: no waiting either)
    if ready and not _melody_outdated(folder, ready, renew) and not (_read_meta(folder).get("unsplit") and ready.get("lead")):
        return {k: v for k, v in ready.items() if k != "full"}
    with _melody_lock:
        data = None
        if os.path.isfile(path):
            try:
                data = _load_json(path)
            except ValueError:
                data = {}  # damaged: built again below
            if _melody_outdated(folder, data, renew):
                data = None
        vocals = os.path.join(folder, "vocals.mp3")
        if data is None:
            if not os.path.isfile(vocals):
                raise ValueError("This song has no vocal track to practice with.")
            try:
                split = _ensure_split(folder)
                gpu = _work_lock.acquire(blocking=False)  # the GPU, unless a separation or a lyrics job has it
                try:
                    dev = None if gpu else "cpu"
                    syl = _syllables(folder, _lyrics_data(folder), device=dev, fetch=False) if split else None
                    data = _melody_of(folder, split, syl, dev)
                finally:
                    if gpu:
                        _work_lock.release()
            except Exception as e:  # noqa: BLE001  (the bars it had still play; still outdated, so tried again next time)
                if not ready or not ready.get("notes"):
                    raise
                print(f"Couldn't read library/{song_id}'s melody again: {e}", file=sys.stderr)
                ranges = _read_meta(folder).get("unsplit")
                return _splice(ready, ranges) if ranges and ready.get("lead") and "full" in ready else {k: v for k, v in ready.items() if k != "full"}
            _write_json(path, data, separators=(",", ":"))
        ranges = _read_meta(folder).get("unsplit") or []
        if not ranges or not data.get("lead"):
            return {k: v for k, v in data.items() if k != "full"}
        if "full" not in data:
            gpu = _work_lock.acquire(blocking=False)  # (as above: the GPU unless a job has it)
            try:
                full = melody.extract(_decode_stereo(vocals).mean(0), drums=lambda: _drums_mono(folder), device=None if gpu else "cpu")
            finally:
                if gpu:
                    _work_lock.release()
            data["full"] = {"notes": full["notes"], "contour": full["contour"]}
            _write_json(path, data, separators=(",", ":"))
        return _splice(data, ranges)


# Songs made by older logic, brought up to date in the background once that's asked for (a song's own button or the
# library's Update: update_state), one at a time, newest first: their lyrics lined up again when LYRICS_VERSION has
# moved on (their syllables and bars follow), else their bars read again when melody.VERSION or syllables.VERSION has.
# Until then a song opens with what it has. The library shows the one being done (its cover
# dimmed under a ring, library()'s "upgrade"); Practice opened on it meanwhile waits for its bars (on a lyrics
# job: has what it had, then the new). Only the bars' own models (rmvpe.pt, the lead vocal's) are downloaded for it.
# Lyrics that would need a Whisper model that isn't here are left as they are; bars whose syllable models aren't here are
# read by the sound alone, and again once they are (_stale).
_upgrading = {"id": None, "job": None}  # the song being brought up to date and its job (None while it gives way); held till the next one's


def _lyrics_outdated(folder: str) -> bool:
    import lyrics
    data = _lyrics_data(folder)
    return bool(data) and data.get("v", 1) < LYRICS_VERSION and os.path.isfile(os.path.join(MODEL_DIR, lyrics.WHISPER_FILE))


def _melody_job(job, song_id: str):
    _set(job, status="running", stage="Reading the melody again", progress=0)
    get_melody(song_id, renew=True)


_singing_until = 0.0  # a page is playing a song until about then (singing)


def singing():
    """A page says so every 5 s while a song plays. 12 s: a missed one is nothing; a page closed mid-song lets go."""
    global _singing_until
    _singing_until = time.monotonic() + 12


def _give_way(song_id: str):
    """Before an upgrade starts a song: none beside a song being sung, and none on the CPU because a job or a page has
    the GPU or the melody. Holds no lock, so nothing it waits for can be waiting for it. A song opened doesn't wait for
    this (get_melody)."""
    _upgrading.update(id=song_id, job=None)  # library(): spinning until it's started
    while time.monotonic() < _singing_until or _work_lock.locked() or _line or _melody_lock.locked():
        time.sleep(1)


_outdated_at: dict = {}


def _outdated_seen(folder: str) -> bool:
    """_outdated, kept for as long as its lyrics, melody and meta haven't changed (the library's asked for every second
    or so while an update's going)."""
    key = tuple(os.path.getmtime(p) if os.path.isfile(p) else 0 for p in (os.path.join(folder, f) for f in ("lyrics.json", "melody.json", "meta.json")))
    hit = _outdated_at.get(folder)
    if not hit or hit[0] != key:
        hit = _outdated_at[folder] = (key, _outdated(folder))
    return hit[1]


def _outdated(folder: str) -> bool:
    """Its lyrics or its melody and syllables are to be worked out again (what start_upgrades does with timing on)."""
    try:
        path = os.path.join(folder, "melody.json")
        return _lyrics_outdated(folder) or (os.path.isfile(path) and _melody_outdated(folder, _load_json(path)))
    except Exception:  # noqa: BLE001  (a damaged song: it says so when it's opened)
        return False


# Re-timing songs after an update takes minutes and the GPU, and moves what the singer has got used to, so nothing of it starts
# by itself: a song keeps the timing it has, and its page asks (update_state: the button left of Download, opened by itself on
# the first song after an update). There: this song (retime_song) or all of them (answer_update: start_upgrades with timing).
# The library's Update is all of them too.
_update_answer = None
_timing_run = False  # start_upgrades with timing is going through the songs
UPDATE_SONG_S = 15  # about how long a song takes, for the question's estimate


def update_offer() -> dict | None:
    """Nothing: the question the page asked as it opened (index.html's SAVED_UPDATE, app.js askUpdate) is now asked on a song's page."""
    return None


def update_state(song_id: str | None = None) -> dict:
    """For the library's Update button and a song's own: {songs, min} waiting to be worked out again, whether that's under way, v (the logic
    now, as one word: what the page has asked about already), and for song_id: old (it's one of them), job (it's being done now)."""
    import melody
    import syllables
    n = sum(_outdated(_song_dir(m["id"])) for m in library()) if installed() else 0
    out = {"songs": n, "min": max(1, round(n * UPDATE_SONG_S / 60)) if n else 0, "running": _timing_run, "v": f"{LYRICS_VERSION}.{melody.VERSION}.{syllables.VERSION}"}
    if song_id:
        job = get_job(_retiming.get(song_id, "")) or (get_job(_upgrading["job"] or "") if _upgrading["id"] == song_id else None)
        out["job"] = job["id"] if job and job["status"] in ("queued", "running") else None
        out["old"] = bool(installed() and not out["job"] and _outdated(_song_dir(song_id)))
    return out


_retiming: dict[str, str] = {}  # song id -> the job timing it again by itself (retime_song)


def retime_song(song_id: str) -> str | None:
    """One song worked out again now, asked for on its page: its lyrics lined up again where that logic moved on (its syllables and melody
    follow), else its melody and syllables read again. Returns its job, or None with nothing to do or all of them under way (it gets its turn)."""
    folder = _song_dir(song_id)
    running = get_job(_retiming.get(song_id, ""))
    if running and running["status"] in ("queued", "running"):
        return running["id"]
    if _timing_run or not installed():
        return None
    if _lyrics_outdated(folder):
        job_id = start_lyrics(song_id, None, again=True)
    elif os.path.isfile(os.path.join(folder, "melody.json")) and _melody_outdated(folder, _load_json(os.path.join(folder, "melody.json"))):
        job = _new_job("melody")
        job["songId"] = song_id
        job_id = _run(job, _melody_job, song_id)
    else:
        return None
    _retiming[song_id] = job_id
    return job_id


def answer_update(now: bool) -> bool:
    """All the songs that wait, worked out again (now): a song's own button with "all songs" ticked, or the library's Update. Returns
    whether songs are being worked out again."""
    global _update_answer
    first = _update_answer is None
    if now or first:
        _update_answer = "now" if now else "later"
    if now and not _timing_run:
        start_upgrades(timing=True)
    elif first:
        start_upgrades(timing=False)
    return _timing_run


def start_upgrades(timing: bool = True):
    """Songs made by an older version brought up to date in the background: their beat, and with timing their lyrics, melody and
    syllables (see update_offer)."""
    global _timing_run

    def run():
        global _timing_run
        try:
            songs(run_timing=timing)
        finally:
            if timing:
                _timing_run = False

    def songs(run_timing):
        for meta in library() if installed() else []:
            song_id, folder = meta["id"], _song_dir(meta["id"])
            try:
                _tempo_upgrade(folder)
            except Exception as e:  # noqa: BLE001  (its beat stays as it was)
                print(f"Couldn't check library/{song_id}'s tempo: {e}", file=sys.stderr)
            if not run_timing:
                continue
            try:
                if _lyrics_outdated(folder):
                    _give_way(song_id)
                    if not _lyrics_outdated(folder):  # (it can have waited long: done meanwhile)
                        continue
                    job_id = start_lyrics(song_id, None, again=True)
                elif os.path.isfile(os.path.join(folder, "melody.json")) and _melody_outdated(folder, _load_json(os.path.join(folder, "melody.json"))):
                    _give_way(song_id)
                    job = _new_job("melody")
                    job["songId"] = song_id
                    job_id = _run(job, _melody_job, song_id)
                else:
                    continue
            except Exception as e:  # noqa: BLE001  (it's brought up to date when it's next opened)
                print(f"Couldn't bring library/{song_id} up to date: {e}", file=sys.stderr)
                continue
            _upgrading.update(id=song_id, job=job_id)  # (the last one's, done, until now: the list sees no gap between)
            while (get_job(job_id) or {}).get("status") in ("queued", "running"):
                time.sleep(0.5)
            if (get_job(job_id) or {}).get("status") == "error":
                print(f"Couldn't bring library/{song_id} up to date: {get_job(job_id)['error']}", file=sys.stderr)
        _upgrading.update(id=None, job=None)
    if timing:
        _timing_run = True
    threading.Thread(target=run, daemon=True).start()


# ---------- key and tempo ----------
# A song can be moved up to KEYS semitones up or down, and played slower or faster (RATE_MIN to RATE_MAX times its
# tempo) without its pitch changing. Each version is rendered once, with ffmpeg's rubberband filter: in key n at the
# song's own tempo into keys/<n>/, the pitched tracks only (the drums aren't pitched and keep playing from the
# original), each as long as the original and in time with it; at speed s into keys/<n>@<s>/, every track, drums too,
# each 1/s as long, song time t at t/s. Voices keep their formants, so they sound like the same singer rather than sped
# up or slowed down. A track is written under a temporary name and renamed once complete, so a cancelled or failed
# render leaves nothing that looks finished.
KEYS = 6
RATE_MIN, RATE_MAX = 0.5, 1.5
VOCALS = ("vocals", "lead", "backing")
PREPAD = 8192  # samples of silence fed in first: going up, the filter's output runs early and would lose the start
_key_jobs: dict[tuple[str, int], str] = {}  # (song id, n) -> its render, so a key asked for twice renders once
_key_lock = threading.Lock()


def _semitones(n) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise ValueError("The key change is a whole number of semitones.") from None
    if abs(n) > KEYS:
        raise ValueError(f"The key goes up or down by {KEYS} semitones at most.")
    return n


def _speed(s) -> float:
    """A speed (1 the song's own tempo, 0.75 three quarters of it), to the thousandth, as versions are named."""
    try:
        s = float(s)
    except (TypeError, ValueError):
        raise ValueError("The tempo is a number.") from None
    if not math.isfinite(s) or not RATE_MIN <= s <= RATE_MAX:
        raise ValueError(f"The tempo goes from {RATE_MIN:.0%} to {RATE_MAX:.0%} of the song's.")
    return round(s, 3)


def _key_dir(folder: str, n: int, s: float = 1.0) -> str:
    return os.path.join(folder, "keys", f"{n:+d}" + ("" if s == 1 else f"@{s:.3f}"))


def _key_file(folder: str, n: int, name: str, s: float = 1.0) -> str:
    return os.path.join(_key_dir(folder, n, s), name + ".mp3")


def _track_path(folder: str, name: str, key: int = 0, speed: float = 1.0) -> str:
    """A track's file in key n at speed s: the rendered one, except the original for drums at the song's own tempo (and
    for every track in its own key and tempo)."""
    if speed != 1:
        return _key_file(folder, key, name, speed)
    return _key_file(folder, key, name) if key and name != "drums" else os.path.join(folder, name + ".mp3")


def _pitched(folder: str, meta: dict) -> list[str]:
    """The tracks a key change renders: every stem but the drums, and the lead and backing vocals once split. The
    vocal stem is rendered too when split, for Info's "In the song" in a part kept whole."""
    return [n for n in [*meta["stems"], "lead", "backing"] if n != "drums" and os.path.isfile(os.path.join(folder, n + ".mp3"))]


@lru_cache(maxsize=1)
def _rubberband_ffmpeg() -> str:
    """An ffmpeg with the rubberband filter: the system one if it has it, else the one imageio-ffmpeg ships."""
    import imageio_ffmpeg
    for exe in dict.fromkeys([ffmpeg_exe(), imageio_ffmpeg.get_ffmpeg_exe()]):
        out = subprocess.run([exe, "-hide_banner", "-h", "filter=rubberband"], capture_output=True, text=True, check=False)
        if "rubberband AVOptions" in out.stdout:
            return exe
    raise ValueError("This copy of ffmpeg can’t change the key (it has no rubberband filter).")


def _rubberband(n: int, vocal: bool, s: float = 1.0) -> str:
    return ("rubberband=" + (f"tempo={s:.6f}:" if s != 1 else "") + f"pitch={2 ** (n / 12):.8f}:transients=crisp"
            + (":formant=preserved" if vocal else ""))


@lru_cache(maxsize=64)
def _key_offset(n: int, vocal: bool, s: float = 1.0) -> int:
    """Samples by which the rubberband filter moves the audio at this shift and speed (in the output's samples): later
    going down, earlier going up (about ±690 at 6 semitones with ffmpeg 7.1), so measured once per version. The probe
    is noise switched on and off every 50 ms; its loudness envelope survives a pitch shift (and, laid out at the new
    tempo, a stretch), so cross-correlating the envelopes before and after finds the offset to within a few samples."""
    rng = np.random.default_rng(12)
    size = 4 * SR
    x = (rng.standard_normal(size) * np.repeat(rng.random(size // 2205 + 1) < 0.5, 2205)[:size] * 0.2).astype(np.float32)
    out = subprocess.run([_rubberband_ffmpeg(), "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "pipe:0",
                          "-af", f"adelay=delays={PREPAD}S:all=1,apad=pad_len={SR},{_rubberband(n, vocal, s)}", "-f", "f32le", "pipe:1"],
                         input=np.repeat(x, 2).tobytes(), capture_output=True, check=False)
    y = np.frombuffer(out.stdout, dtype=np.float32).reshape(-1, 2).mean(1)
    pre, stretched = round(PREPAD / s), round(size / s)
    if len(y) < stretched:
        raise RuntimeError("Changing the key failed: " + out.stderr.decode(errors="ignore").strip()[-200:])

    def env(s):
        e = np.convolve(np.abs(s), np.ones(256) / 256, "same")
        return e - e.mean()
    a, b = env(x), env(y)
    if s != 1:  # where each moment of the probe lands at this tempo
        a = np.interp(np.arange(stretched) * s, np.arange(size), a)
    m = len(a) + len(b)
    c = np.fft.irfft(np.fft.rfft(b, m) * np.conj(np.fft.rfft(a, m)), m)  # c[k]: a against b k samples later
    lo = pre - 4096
    return lo + int(np.argmax(c[lo: pre + 4096])) - pre


def _frames(path: str) -> int:
    """Samples per channel of an audio file, as ffmpeg decodes it."""
    p = subprocess.Popen([_rubberband_ffmpeg(), "-v", "error", "-nostdin", "-i", path, "-ac", "1", "-f", "s16le", "pipe:1"],
                         stdout=subprocess.PIPE)
    n = sum(len(chunk) for chunk in iter(lambda: p.stdout.read(1 << 20), b""))
    p.wait()
    return n // 2


def _shift_track(folder: str, name: str, n: int, stop, progress, s: float = 1.0):
    """One track n semitones up or down at speed s, into its version's folder: 1/s as many samples as the original
    (as many at its own tempo), the original's sample t at t/s (the filter's offset is trimmed off), encoded like the
    original. The drums keep their pitch. stop() says when to give up (raises Cancelled); progress(0…1) as it goes."""
    src, dst = os.path.join(folder, name + ".mp3"), _key_file(folder, n, name, s)
    shift = 0 if name == "drums" else n
    frames = _frames(src)
    out = round(frames / s)
    start = round(PREPAD / s) + _key_offset(shift, name in VOCALS, s)
    af = (f"adelay=delays={PREPAD}S:all=1,apad=pad_len={SR},{_rubberband(shift, name in VOCALS, s)},"
          f"atrim=start_sample={start}:end_sample={start + out},asetpts=PTS-STARTPTS,apad=whole_len={out}")
    tmp = dst + ".part"
    p = subprocess.Popen([_rubberband_ffmpeg(), "-v", "error", "-nostdin", "-y", "-i", src, "-af", af, "-c:a", "libmp3lame",
                          "-b:a", "256k", "-f", "mp3", "-progress", "pipe:1", "-nostats", tmp],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")  # (paths in its errors)
    errors = []
    try:
        for line in p.stdout:  # key=value lines about twice a second; anything else is an error message
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                progress(min(1.0, int(value) / 1e6 * SR / out))
            elif line.strip() and not re.fullmatch(r"\w+", key):
                errors.append(line.strip())
            stop()
        if p.wait() != 0:
            raise RuntimeError(("Changing the key failed: " if s == 1 else "Changing the tempo failed: ") + " ".join(errors)[-200:])
        os.replace(tmp, dst)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        with contextlib.suppress(OSError):
            os.remove(tmp)


def _render_key(folder: str, n: int, names: list[str], job=None, s: float = 1.0):
    """Render names in key n at speed s into their version's folder, one ffmpeg per track, side by side. Stops early
    when the job is cancelled, a track fails or the song is deleted."""
    out = _key_dir(folder, n, s)
    os.makedirs(out, exist_ok=True)
    done, failed = [0.0] * len(names), threading.Event()

    def stop():
        _check(job)
        if failed.is_set() or not os.path.isfile(os.path.join(folder, "meta.json")):
            raise Cancelled

    def one(i, name):
        def progress(f):
            done[i] = f
            if job:
                _set(job, progress=0.02 + 0.96 * sum(done) / len(done))
        try:
            _shift_track(folder, name, n, stop, progress, s)
        except BaseException:
            failed.set()  # the others stop too
            raise

    try:
        with ThreadPoolExecutor(max_workers=min(len(names), os.cpu_count() or 4)) as pool:
            futures = [pool.submit(one, i, name) for i, name in enumerate(names)]
        errors = [e for e in (f.exception() for f in futures) if e is not None]
        if errors:  # the error that stopped the others, rather than their Cancelled
            raise next((e for e in errors if not isinstance(e, Cancelled)), errors[0])
    finally:
        if not os.path.isfile(os.path.join(folder, "meta.json")):
            shutil.rmtree(folder, ignore_errors=True)  # deleted meanwhile: its files were still open then
        with contextlib.suppress(OSError):
            os.rmdir(out)  # only goes if nothing was finished (cancelled at once)


def start_key(song_id: str, n, speed=1) -> dict:
    """A song's tracks n semitones up or down at speed s (1: its own tempo): {"ready": True} when they're there (or
    it's the original), else {"job": id} of their render, which takes about as long as one track takes alone since they
    run side by side (about 10 s for a 4-minute song at its own tempo, longer slowed down). A render already under way
    for the same version is returned instead of starting another."""
    folder, n, s = _song_dir(song_id), _semitones(n), _speed(speed)
    names = _pitched(folder, _read_meta(folder))
    if s != 1:  # every track, the drums too; not the whole vocal stem once split (only Info plays it, at its own tempo)
        names = [t for t in names if not (t == "vocals" and "lead" in names)] + ["drums"] * os.path.isfile(os.path.join(folder, "drums.mp3"))
    with _key_lock:
        todo = [t for t in names if (n or s != 1) and not os.path.isfile(_key_file(folder, n, t, s))]
        if not todo:
            return {"ready": True}
        running = get_job(_key_jobs.get((song_id, n, s), ""))
        if running and running["status"] in ("queued", "running"):
            return {"job": running["id"]}
        job = _new_job("key")
        _key_jobs[(song_id, n, s)] = job["id"]

    def work(job):
        _set(job, status="running", stage="Changing key" if s == 1 else "Changing tempo" if not n else "Changing key and tempo", songId=song_id)
        _render_key(folder, n, todo, job, s)

    return {"job": _run(job, work)}


def _key_ready(song_id: str, n: int, s: float = 1.0):
    """Wait until a song's tracks in key n at speed s are there, rendering them first if needed."""
    r = start_key(song_id, n, s)
    while r.get("job"):
        j = get_job(r["job"])
        if j["status"] in ("queued", "running"):
            time.sleep(0.25)
            continue
        if j["status"] == "error":
            raise ValueError(j["error"])
        r = start_key(song_id, n, s)  # done: ready now; cancelled (another version was chosen meanwhile): start it again


# ---------- export ----------
def _click_track(beats: list[float], dur: float, offset: int, beats_per_bar: int) -> np.ndarray:
    n = int(dur * SR)
    out = np.zeros(n, dtype=np.float32)
    t = np.arange(int(0.03 * SR)) / SR
    env = np.exp(-t * 90)
    hi = (np.sin(2 * np.pi * 1760 * t) * env * 0.9).astype(np.float32)
    lo = (np.sin(2 * np.pi * 1175 * t) * env * 0.6).astype(np.float32)
    for i, b in enumerate(beats):
        s = int(b * SR)
        if s >= n:
            break
        tick = hi if (i - offset) % beats_per_bar == 0 else lo
        e = min(n, s + len(tick))
        out[s:e] += tick[: e - s]
    return np.vstack([out, out])


# The limiter the page plays through (js/audio.js LIMIT), for exports and take WAVs, so they peak where the song did as
# you heard it, rather than being turned down as a whole. Per sample: R, how far down the louder channel must go to stay
# under LIMIT_CEILING, held and falling back over LIMIT_RELEASE s; its largest over the last LIMIT_LOOK samples; that
# averaged over LIMIT_LOOK samples, eased in ahead of each peak.
LIMIT_CEILING, LIMIT_LOOK, LIMIT_RELEASE = 10 ** (-0.3 / 20), 64, 0.12


def _limit(x: np.ndarray, sr: int = SR) -> np.ndarray:
    """x (channels, n), its peaks over LIMIT_CEILING turned down."""
    peak = np.abs(x).max(0).astype(np.float64)
    if not x.shape[1] or peak.max() <= LIMIT_CEILING:
        return x
    look = LIMIT_LOOK
    r = np.concatenate([np.where(peak > LIMIT_CEILING, 1 - LIMIT_CEILING / np.maximum(peak, 1e-12), 0.0), np.zeros(look - 1)])
    # R[i] = max(r[i], a R[i - 1]) all at once: in logs, a running maximum of log r[i] - i log a
    la, i = -1 / (LIMIT_RELEASE * sr), np.arange(len(r))
    with np.errstate(divide="ignore"):
        R = np.exp(np.maximum.accumulate(np.log(r) - i * la) + i * la)
    h, w = R.copy(), 1  # the largest R over the last `look` samples, the window doubling each step
    while w < look:
        step = min(w, look - w)
        h[step:] = np.maximum(h[step:], h[:-step])
        w += step
    c = np.concatenate([np.zeros(look), np.cumsum(h)])
    g = 1 - (c[look:] - c[:-look]) / look  # averaged over the last `look` samples
    return (x * g[look - 1:]).astype(x.dtype)  # the gain worked out look - 1 samples on (the page plays that late)


def export(song_id: str, tracks: list[dict], click: dict | None, key=0, speed=1, span=None) -> tuple[bytes, str]:
    """tracks: [{name, gain, only?}] of the tracks heard (only: a muted track's kept parts, where alone it plays); click:
    {gain, offset, beatsPerBar} or None; key: semitones up or down, and speed, the tempo, as played; span: [start, end]
    in song seconds to export just that stretch, or None for the whole song. Returns (mp3 bytes, filename)."""
    folder, key, speed = _song_dir(song_id), _semitones(key), _speed(speed)
    meta = _read_meta(folder)
    names, vocal = _tracks(folder, meta), None
    if not any(t.get("name") in names and t.get("name") != "drums" and float(t.get("gain", 1)) > 0 for t in tracks):
        key = 0  # the drums (or the click) alone sound the same in any key
    if key or speed != 1:
        _key_ready(song_id, key, speed)
    mix = None
    used = []
    for t in tracks:
        name, gain = t.get("name"), float(t.get("gain", 1))
        if name not in names or gain <= 0:
            continue
        if name in ("lead", "backing"):
            vocal = vocal or _vocal_parts(folder, key, speed)
            wav = vocal[name] * gain
        else:
            wav = _decode_stereo(_track_path(folder, name, key, speed)) * gain
        if "only" in t:  # a muted track: just its kept parts (song times, where they fall at this tempo)
            wav = wav * _parts_mask(wav.shape[1], [[a / speed, b / speed] for a, b in _parts(float(meta["duration"]), t["only"])])
        mix = wav if mix is None else mix[:, : wav.shape[1]] + wav[:, : mix.shape[1]]
        used.append(name)
    if click and meta.get("beats") and float(click.get("gain", 1)) > 0:
        n = mix.shape[1] if mix is not None else int(meta["duration"] / speed * SR)
        ck = _click_track([b / speed for b in meta["beats"]], n / SR, int(click.get("offset", 0)), int(click.get("beatsPerBar", 4))) * float(click.get("gain", 1))
        ck = ck[:, :n]
        mix = ck if mix is None else mix[:, : ck.shape[1]] + ck
        used.append("click")
    if mix is None:
        raise ValueError("Turn on at least one track to export.")
    if span is not None:  # just the stretch picked on a waveform, faded in and out over FADE so it starts and ends clean
        cut = _parts(float(meta["duration"]), [span])
        if not cut:
            raise ValueError("Pick a stretch at least 0.2 s long.")
        span = cut[0]
        i0, i1 = int(span[0] / speed * SR), min(mix.shape[1], int(span[1] / speed * SR))
        mix = mix[:, i0:i1] * _parts_mask(i1 - i0, [[FADE, (i1 - i0) / SR - FADE]])
    mix = _limit(mix)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "out.mp3")
        _encode_mp3(mix.astype(np.float32), path, "320k")
        with open(path, "rb") as f:
            data = f.read()
    safe = _file_title(meta)
    on = [u for u in used if u != "click"]
    off = [s for s in names if s not in on]
    if not on:
        label = "click"
    elif not off:
        label = "full mix"
    elif len(on) == 1:
        label = on[0]
    elif len(off) == 1:
        label = "no " + off[0]
    else:
        label = " + ".join(on)
    if "click" in used and on:
        label += f" + click {round(meta['bpm'] * speed)} BPM" if meta.get("bpm") else " + click"
    said = "click" in used and on and meta.get("bpm")  # the click's BPM already says the tempo
    tags = [f"{key:+d}" if key else "", (f"{round(meta['bpm'] * speed)} BPM" if meta.get("bpm") else f"{speed:.0%}") if speed != 1 and not said else ""]
    if any(tags):
        label += f" ({', '.join(t for t in tags if t)})"
    if span is not None:
        label += f" {_clock(span[0])}-{_clock(span[1])}"
    return data, f"{safe} - {label}.mp3"


def _clock(t: float) -> str:
    """Song seconds as 1m05s: a time a file name can hold (Windows forbids the colon)."""
    return f"{int(t) // 60}m{int(t) % 60:02d}s"


def _file_title(meta: dict) -> str:
    """The song's title as the start of a file name: no characters Windows forbids, at most 80 characters."""
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|]+', " ", meta["title"])).strip()[:80] or "song"


# ---------- takes (Practice) ----------
# A take is you singing along in Practice, recorded by the page from the song's own audio clock: it starts at song
# time "start", and the page has already allowed for the delay of the speakers and the mic, so sample 0 of the take
# goes with the band at "start". takes/<id>.flac holds the mic as recorded (mono, 16-bit, at the browser's rate);
# takes/<id>.json says when, which stretch, which key and how it went. One json per take, so saving one never has to
# rewrite (or lock) a file that others are in. Where the page's guess at the delay was off (a DAW's own buffers, which
# the browser can't see), the take's "sync" moves its voice against the band: seconds as heard, below 0 earlier.
TAKE_MIN = 2.0  # s: anything shorter was a Play pressed by mistake
TAKE_GAIN = (0.25, 16.0)  # how far a take is turned down or up to match the singer (-12 dB … +24 dB)
TAKE_VOLUME = 2.0  # the most a take's own volume goes, set on its clip in the Takes Studio (1: as matched to the singer)
TAKE_SYNC = 1.0  # s: the most a take's voice is moved earlier or later against the band, set in the Takes Studio


def _take_dir(song_id: str) -> str:
    folder = _song_dir(song_id)
    _read_meta(folder)  # a song that's there
    return os.path.join(folder, "takes")


def _take(song_id: str, tid: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{12}", tid or ""):
        raise ValueError("Unknown take.")
    path = os.path.join(_take_dir(song_id), tid + ".json")
    if not os.path.isfile(path):
        raise ValueError("That take is gone.")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _num(info: dict, key: str, lo: float, hi: float) -> float:
    try:
        v = float(info.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"The take came without its {key}.") from None
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"The take's {key} is out of range.")
    return v


def _loud(x: np.ndarray, sr: int) -> float:
    """How loud the loud parts of mono audio are: the 99th percentile of the RMS of its 50 ms windows. The top of the
    range, so a take that's mostly rests still measures the singing in it."""
    w = max(1, int(0.05 * sr))
    n = len(x) // w
    if not n:
        return 0.0
    return float(np.percentile(np.sqrt((x[: n * w].reshape(n, w).astype(np.float64) ** 2).mean(1)), 99))


@lru_cache(maxsize=16)
def _singer_loud(path: str, _mtime: float) -> float:
    return _loud(_decode_stereo(path).mean(0), SR)


def save_take(song_id: str, data: bytes, info: dict) -> dict:
    """Keep a take. data: a 16-bit PCM WAV of the mic. info: start (song time of its first sample, s), key (semitones
    the song played in), speed (its tempo, 1 its own: a take at 0.8 covers 0.8 s of the song a second), oct (the bars'
    octave, -1…1) and latency (the speaker and mic delay allowed for, s).
    Returns the take's json: those, plus id, created, end, duration, sampleRate and gain: how much to turn the take up or down to sound as loud as the song's own singer, so "Your voice"
    at 100% sits in the band like the original vocal (the file keeps the recording as it was)."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    try:
        with wave.open(io.BytesIO(data)) as w:
            ch, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        raise ValueError("Send the take as a WAV file.") from None
    if width != 2 or not 8000 <= rate <= 192000 or not ch:
        raise ValueError("Send the take as 16-bit PCM.")
    x = np.frombuffer(frames, dtype="<i2")[: len(frames) // (2 * ch) * ch].reshape(-1, ch).mean(1) / 32768
    dur = len(x) / rate
    if dur < TAKE_MIN:
        raise ValueError(f"Takes under {TAKE_MIN:g} seconds aren’t kept.")
    start = _num(info, "start", 0, float(meta["duration"]))
    key, speed = _semitones(info.get("key", 0)), _speed(info.get("speed", 1))
    singer = next((p for p in (os.path.join(folder, n + ".mp3") for n in ("lead", "vocals")) if os.path.isfile(p)), None)
    loud, ref = _loud(x, rate), singer and _singer_loud(singer, os.path.getmtime(singer))
    take = {"id": secrets.token_hex(6), "created": round(time.time(), 3), "start": round(start, 4),
            "end": round(start + dur * speed, 4), "duration": round(dur, 4), "key": key, "speed": speed, "oct": int(_num(info, "oct", -1, 1)),
            "latency": round(_num(info, "latency", 0, 2), 4), "sampleRate": rate,
            "gain": round(float(np.clip(ref / loud, *TAKE_GAIN)), 3) if ref and loud > 1e-4 else 1.0}
    out = os.path.join(folder, "takes")
    os.makedirs(out, exist_ok=True)
    flac, js = os.path.join(out, take["id"] + ".flac"), os.path.join(out, take["id"] + ".json")
    pcm = np.clip(np.round(x * 32768), -32768, 32767).astype("<i2").tobytes()
    p = subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
                        "-c:a", "flac", "-f", "flac", flac + ".part"], input=pcm, capture_output=True, check=False)
    if p.returncode != 0:
        with contextlib.suppress(OSError):
            os.remove(flac + ".part")
        raise RuntimeError("Saving the take failed: " + p.stderr.decode(errors="ignore")[-200:])
    os.replace(flac + ".part", flac)
    with open(js + ".part", "w", encoding="utf-8") as f:  # the json last: a take is listed once both are complete
        json.dump(take, f)
    os.replace(js + ".part", js)
    def pitch():  # read now, in the background, so the line's there by the time the take is played
        with contextlib.suppress(Exception):
            take_pitch(song_id, take["id"])
    threading.Thread(target=pitch, daemon=True).start()
    return take


def list_takes(song_id: str) -> list[dict]:
    """A song's takes, newest first."""
    d, out = _take_dir(song_id), []
    for name in os.listdir(d) if os.path.isdir(d) else []:
        tid, ext = os.path.splitext(name)
        if ext != ".json" or not os.path.isfile(os.path.join(d, tid + ".flac")):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            continue  # damaged: leave it out rather than fail the whole list
    return sorted(out, key=lambda t: t.get("created", 0), reverse=True)


def take_pitch(song_id: str, tid: str) -> list:
    """A take's pitch as Practice draws your line: [[t, midi or None], …] every 20 ms, t in seconds into the take as
    recorded (the page lays it onto the song at the take's tempo), read the way the song's melody is (RMVPE, the quiet
    frames dropped, slips smoothed; midi from A440: the page moves it onto the song's a4) and kept beside the take (<take>.pitch.json) after the first time (a second or two)."""
    import melody
    t = _take(song_id, tid)
    d = _take_dir(song_id)
    path = os.path.join(d, tid + ".pitch.json")
    if os.path.isfile(path):
        try:
            return _load_json(path)
        except ValueError:
            pass  # damaged: read again
    raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", os.path.join(d, tid + ".flac"), "-ac", "1", "-ar", str(melody.SR),
                          "-f", "f32le", "pipe:1"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, dtype=np.float32).copy()
    if len(x) < melody.SR * 0.2:
        return []
    tt, f0 = melody._track(x)
    db, loud = melody._levels(x, tt, f0)
    voiced = (f0 > 0) & (db > loud - melody.GATE_DB)
    midi = np.full(len(f0), np.nan)
    midi[voiced] = 69 + 12 * np.log2(f0[voiced] / 440.0)
    sm = melody._smooth(midi)
    out = [[round(float(tt[k]), 2), None if np.isnan(sm[k]) else round(float(sm[k]), 2)] for k in range(0, len(sm), 2)]
    out = [c for j, c in enumerate(out) if c[1] is not None or j == 0 or out[j - 1][1] is not None]  # one None per silence
    if os.path.isfile(os.path.join(d, tid + ".json")):  # not deleted meanwhile
        _write_json(path, out)
    return out


def set_take_volume(song_id: str, tid: str, volume) -> dict:
    """A take's own volume, 0…TAKE_VOLUME, as set on its clip in the Takes Studio: on top of its gain (which stays what
    matches it to the singer) wherever it's heard or exported. Returns the take's json with it."""
    take = _take(song_id, tid)
    try:
        v = float(volume)
    except (TypeError, ValueError):
        raise ValueError("The volume is a number.") from None
    if not math.isfinite(v) or not 0 <= v <= TAKE_VOLUME:
        raise ValueError(f"The volume is between 0 and {TAKE_VOLUME:g}.")
    take["volume"] = round(v, 3)
    _write_json(os.path.join(_take_dir(song_id), tid + ".json"), take)
    return take


def set_take_sync(song_id: str, tid: str, sync) -> dict:
    """A take's sync, -TAKE_SYNC…TAKE_SYNC s, as set in the Takes Studio: how far its voice is moved against the band
    (below 0 earlier), in seconds as heard at the take's tempo, wherever it's heard or exported. Returns the take's json with it."""
    take = _take(song_id, tid)
    try:
        v = float(sync)
    except (TypeError, ValueError):
        raise ValueError("The sync is a number.") from None
    if not math.isfinite(v) or not -TAKE_SYNC <= v <= TAKE_SYNC:
        raise ValueError(f"The sync is between -{TAKE_SYNC * 1000:g} and {TAKE_SYNC * 1000:g} ms.")
    take["sync"] = round(v, 4)
    _write_json(os.path.join(_take_dir(song_id), tid + ".json"), take)
    return take


def delete_take(song_id: str, tid: str):
    _take(song_id, tid)
    d = _take_dir(song_id)
    for ext in (".json", ".flac", ".pitch.json"):  # the json first, so a take half deleted isn't listed
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(d, tid + ext))


def _gain(mix: dict, key: str, default: float) -> float:
    try:
        v = float(mix.get(key, default))
    except (TypeError, ValueError):
        raise ValueError("Each volume is a number.") from None
    if not math.isfinite(v) or not 0 <= v <= 4:
        raise ValueError("Each volume is between 0 and 4.")
    return v


def _wav(samples: np.ndarray) -> bytes:
    """(channels, n) float32 at SR as a 16-bit PCM WAV file."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(samples.shape[0])
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.round(np.clip(samples, -1, 1).T * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def _take_band(song_id: str, folder: str, meta: dict, key: int, speed: float, band: float, guide: float, s0: int, n: int) -> np.ndarray:
    """The band as takes are heard with it, n samples from s0 (at the tempo they were sung at): every track but the
    guide vocal times band, as with Practice's Band slider; the guide vocal (all the singing: the lead and the backing
    vocals once split, else the vocal stem, as Practice's Guide vocal slider has it) times guide; in the key they were
    sung in."""
    names = _tracks(folder, meta)
    parts = [(t, g) for t, g in [(t, guide if t in ("vocals", "lead", "backing") else band) for t in names] if g > 0]
    if (key and any(t != "drums" for t, _ in parts)) or speed != 1:
        _key_ready(song_id, key, speed)
    out, vocal = np.zeros((2, n), dtype=np.float32), None
    for t, g in parts:
        if t in ("lead", "backing"):
            vocal = vocal or _vocal_parts(folder, key, speed)
            wav = vocal[t]
        else:
            wav = _decode_stereo(_track_path(folder, t, key, speed))
        seg = wav[:, s0: s0 + n]
        out[:, : seg.shape[1]] += seg * g
    return out


def _take_voice(song_id: str, take: dict, gain: float) -> np.ndarray:
    """A take's recording, mono at SR, times gain, the take's own gain and its volume (set_take_volume)."""
    raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", os.path.join(_take_dir(song_id), take["id"] + ".flac"), "-ac", "1",
                          "-ar", str(SR), "-f", "f32le", "pipe:1"], capture_output=True, check=False).stdout
    return np.frombuffer(raw, dtype=np.float32) * (gain * float(take.get("gain", 1)) * float(take.get("volume", 1)))


def _lay(out: np.ndarray, v: np.ndarray, at: int):
    """Mono v added into both channels of out from sample at; what falls before 0 or past the end is left out."""
    v = v[max(0, -at):]
    at = max(0, at)
    v = v[: max(0, out.shape[1] - at)]
    out[:, at: at + len(v)] += v


def _version_tags(meta: dict, key: int, speed: float) -> str:
    """" (+2, 110 BPM)" for a key and tempo other than the song's own, else ""."""
    tags = [f"{key:+d}" if key else "", (f"{round(meta['bpm'] * speed)} BPM" if meta.get("bpm") else f"{speed:.0%}") if speed != 1 else ""]
    return f" ({', '.join(t for t in tags if t)})" if any(tags) else ""


def take_wav(song_id: str, tid: str, mix: dict) -> tuple[bytes, str]:
    """A take as heard in Practice: your voice (times the take's gain and volume) over the band and, if asked for, the guide
    vocal (_take_band). mix: {voice, band, guide}, gains 0…4. Returns (16-bit stereo 44.1 kHz WAV, file name), the
    take's stretch of the song from its first sample to its last, the voice moved by its sync (set_take_sync)."""
    folder = _song_dir(song_id)
    meta, take = _read_meta(folder), _take(song_id, tid)
    voice, band, guide = _gain(mix, "voice", 1), _gain(mix, "band", 1), _gain(mix, "guide", 0)
    key, speed = _semitones(take["key"]), _speed(take.get("speed", 1))
    s0, n = int(round(take["start"] / speed * SR)), int(round(take["duration"] * SR))  # the band at the take's tempo
    out = _take_band(song_id, folder, meta, key, speed, band, guide, s0, n)
    if voice > 0:
        _lay(out, _take_voice(song_id, take, voice), int(round(float(take.get("sync", 0)) * SR)))
    out = _limit(out)
    for i, k in ((slice(0, int(0.005 * SR)), 1), (slice(max(0, n - int(0.02 * SR)), n), -1)):  # no click at either end
        m = out[:, i].shape[1]
        out[:, i] *= np.linspace(0, 1, m, dtype=np.float32)[::k]
    when = time.strftime("%Y-%m-%d %H-%M", time.localtime(take["created"]))
    return _wav(out), f"{_file_title(meta)} - take {when}{_version_tags(meta, key, speed)}.wav"


def takes_mp3(song_id: str, ids: list, mix: dict) -> tuple[bytes, str]:
    """The Takes Studio as heard: the whole song in the takes' version, the band and guide vocal as with take_wav,
    and each take in ids where it was sung (moved by its sync). ids: takes all sung in one key and tempo. mix: {voice, band, guide}.
    Returns (320 kbps MP3, file name)."""
    folder = _song_dir(song_id)
    meta = _read_meta(folder)
    if not isinstance(ids, list) or not ids or len(ids) > 500 or not all(isinstance(t, str) for t in ids):
        raise ValueError("Turn on at least one take to export.")
    takes = [_take(song_id, t) for t in dict.fromkeys(ids)]
    vers = {(_semitones(t["key"]), _speed(t.get("speed", 1))) for t in takes}
    if len(vers) > 1:
        raise ValueError("Those takes were sung in different keys or tempos: export one version at a time.")
    (key, speed), = vers
    voice = _gain(mix, "voice", 1)
    n = int(round(float(meta["duration"]) / speed * SR))
    out = _take_band(song_id, folder, meta, key, speed, _gain(mix, "band", 1), _gain(mix, "guide", 0), 0, n)
    for take in takes if voice > 0 else []:
        _lay(out, _take_voice(song_id, take, voice), int(round((take["start"] / speed + float(take.get("sync", 0))) * SR)))
    out = _limit(out)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "out.mp3")
        _encode_mp3(out, path, "320k")
        with open(path, "rb") as f:
            data = f.read()
    what = "1 take" if len(takes) == 1 else f"{len(takes)} takes"
    return data, f"{_file_title(meta)} - {what}{_version_tags(meta, key, speed)}.mp3"

