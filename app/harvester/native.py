"""Backends that are driven from Python rather than with one command line.

Two kinds live here:
  * built-in readers - formats no outside tool opens, read by the app itself
    (Oddworld: Stranger's Wrath .smb bundles)
  * per-file loops - tools that take one archive per run, so a game with a few
    hundred sound banks is a loop, not a few hundred jobs (vgmstream)

Each driver walks the job's target itself - the scan's file list is capped and
is only evidence, not the work list - and returns a process-style exit code.
"""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Callable

from . import smb

Log = Callable[[str], None]
Cancelled = Callable[[], bool]

# vgmstream reads these as sound containers. .xsb/.fev/.acb-companions are
# metadata it picks up by itself from beside the bank, so they are not listed.
AUDIO_EXTS = {".fsb", ".bank", ".xwb", ".bnk", ".wem", ".acb", ".awb", ".xma", ".at9",
              ".hca", ".adx", ".bcwav", ".bfstm", ".brstm", ".lopus", ".sab", ".msf"}

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _walk(target: Path, want: Callable[[Path], bool]) -> list[Path]:
    if target.is_file():
        return [target] if want(target) else []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if want(p):
                found.append(p)
    return found


def _relative_dir(path: Path, root: Path) -> Path:
    try:
        return path.parent.relative_to(root if root.is_dir() else root.parent)
    except ValueError:
        return Path()


# --------------------------------------------------------------------------
# Oddworld: Stranger's Wrath
# --------------------------------------------------------------------------

def run_smb(target: Path, out_dir: Path, log: Log, cancelled: Cancelled,
            on_proc: Callable[[subprocess.Popen | None], None]) -> int:
    bundles = _walk(target, lambda p: p.suffix.lower() == ".smb" and smb.is_smb(p))
    if not bundles:
        log("   no Stranger's Wrath .smb bundles found under the target")
        return 1
    log(f"   {len(bundles)} bundle(s) to read - textures to .dds, geometry to .obj, "
        f"animations kept as .gr2")
    totals = smb.export_folder(bundles, out_dir, log=log, cancelled=cancelled)
    log(f"   bundles read: {totals['bundles']}, unreadable: {totals['failed']}")
    log(f"   textures {totals['textures']}, meshes {totals['meshes']}, "
        f"animations {totals['animations']}, fonts {totals['fonts']}, other {totals['raw']}, "
        f"skipped {totals['skipped']}")
    return 0 if (totals["textures"] or totals["meshes"]) else 1


# --------------------------------------------------------------------------
# vgmstream
# --------------------------------------------------------------------------

def audio_files(target: Path) -> list[Path]:
    files = _walk(target, lambda p: p.suffix.lower() in AUDIO_EXTS)
    # an .awb is the data half of an .acb: open the .acb (names come with it)
    acb = {p.with_suffix("").as_posix().lower() for p in files if p.suffix.lower() == ".acb"}
    return [p for p in files
            if not (p.suffix.lower() == ".awb" and p.with_suffix("").as_posix().lower() in acb)]


def _bnk_has_audio(path: Path) -> bool:
    """A Wwise SoundBank only carries sound if it has a DATA chunk. Most are
    event lists (BKHD + HIRC) pointing at audio streamed from somewhere else."""
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            pos = 0
            while pos + 8 <= size:
                fh.seek(pos)
                tag, length = struct.unpack("<4sI", fh.read(8))
                if pos == 0 and tag != b"BKHD":
                    return True          # not a Wwise bank at all: let vgmstream decide
                if tag == b"DATA":
                    return length > 0
                pos += 8 + length
    except (OSError, struct.error):
        return True
    return False


def run_vgmstream(exe: Path, target: Path, out_dir: Path, log: Log, cancelled: Cancelled,
                  on_proc: Callable[[subprocess.Popen | None], None]) -> int:
    files = audio_files(target)
    if not files:
        log("   no sound banks found under the target")
        return 1
    hollow = [p for p in files if p.suffix.lower() == ".bnk" and not _bnk_has_audio(p)]
    if hollow:
        skip = set(hollow)
        files = [p for p in files if p not in skip]
        log(f"   {len(hollow):,} Wwise bank(s) hold only event data, no sound - the audio "
            f"they play is stored elsewhere in the game. Skipped.")
        if not files:
            log("   that leaves nothing to decode: this game keeps its audio inside its "
                "main archives, not in these banks")
            return 1
    log(f"   {len(files)} sound file(s) to decode to .wav")
    ok = failed = 0
    for n, src in enumerate(files, 1):
        if cancelled():
            log("   cancelled")
            break
        dest = out_dir / _relative_dir(src, target) / src.stem
        dest.mkdir(parents=True, exist_ok=True)
        # -i: play once, no loop-and-fade; -S 0: every subsong in the bank
        argv = [str(exe), "-i", "-S", "0", "-o", str(dest / "?s ?n.wav"), str(src)]
        try:
            proc = subprocess.Popen(argv, cwd=str(exe.parent), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    creationflags=_NO_WINDOW)
            on_proc(proc)
            try:
                text, _ = proc.communicate(timeout=900)
            except subprocess.TimeoutExpired:
                proc.kill()
                text, _ = proc.communicate()
            rc = proc.returncode
        except OSError as exc:
            log(f"   could not run vgmstream: {exc}")
            return 1
        finally:
            on_proc(None)
        if rc == 0 and any(dest.iterdir()):
            ok += 1
        else:
            failed += 1
            tail = (text or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            if failed <= 5:
                log(f"   {src.name}: not decoded ({tail[0][:160]})")
            elif failed == 6:
                log("   ...further failures are counted, not listed")
            try:
                dest.rmdir()
            except OSError:
                pass
        if n % 25 == 0 or n == len(files):
            log(f"   {n}/{len(files)} sound file(s) done, {failed} failed")
    return 0 if ok else 1


# --------------------------------------------------------------------------
# Loose files
# --------------------------------------------------------------------------

def run_loose(target: Path, out_dir: Path, log: Log, cancelled: Cancelled,
              on_proc: Callable[[subprocess.Popen | None], None]) -> int:
    from .detect import LOOSE_EXTS
    root = target if target.is_dir() else target.parent
    out_res = out_dir.resolve()
    copied = same = failed = 0
    kinds: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        if cancelled():
            log("   cancelled")
            break
        here = Path(dirpath)
        # an output folder inside the game folder must not be copied into itself
        dirnames[:] = sorted(d for d in dirnames if (here / d).resolve() != out_res
                             and out_res not in (here / d).resolve().parents)
        for name in filenames:
            src = here / name
            ext = src.suffix.lower()
            if ext not in LOOSE_EXTS:
                continue
            dest = out_dir / src.relative_to(root)
            try:
                if dest.is_file() and dest.stat().st_size == src.stat().st_size:
                    same += 1
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                copied += 1
                kinds[ext] = kinds.get(ext, 0) + 1
            except OSError as exc:
                failed += 1
                if failed <= 5:
                    log(f"   {src.name}: {exc}")
            if (copied + same) % 2000 == 0 and copied + same:
                log(f"   {copied + same:,} file(s) so far")
    top = ", ".join(f"{n:,} {e}" for e, n in sorted(kinds.items(), key=lambda kv: -kv[1])[:8])
    log(f"   copied {copied:,} file(s)" + (f": {top}" if top else "")
        + (f"; {same:,} already there" if same else "")
        + (f"; {failed:,} could not be copied" if failed else ""))
    if kinds.get(".nif"):
        log("   .nif models are NetImmerse/Gamebryo files, copied as they are - Blender "
            "opens them with the NifTools add-on")
    return 0 if copied or same else 1


DRIVERS = {"smb", "vgmstream", "loose"}


def run(driver: str, exe: Path | None, target: Path, out_dir: Path, log: Log,
        cancelled: Cancelled, on_proc: Callable[[subprocess.Popen | None], None]) -> int:
    if driver == "smb":
        return run_smb(target, out_dir, log, cancelled, on_proc)
    if driver == "loose":
        return run_loose(target, out_dir, log, cancelled, on_proc)
    if driver == "vgmstream":
        if exe is None:
            raise RuntimeError("vgmstream is not installed - Backends tab -> Get missing")
        return run_vgmstream(exe, target, out_dir, log, cancelled, on_proc)
    raise RuntimeError(f"no driver called {driver}")
