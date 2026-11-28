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


def run_vgmstream(exe: Path, target: Path, out_dir: Path, log: Log, cancelled: Cancelled,
                  on_proc: Callable[[subprocess.Popen | None], None]) -> int:
    files = audio_files(target)
    if not files:
        log("   no sound banks found under the target")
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
            log(f"   {src.name}: not decoded ({tail[0][:160]})")
            try:
                dest.rmdir()
            except OSError:
                pass
        if n % 25 == 0 or n == len(files):
            log(f"   {n}/{len(files)} sound file(s) done, {failed} failed")
    return 0 if ok else 1


DRIVERS = {"smb", "vgmstream"}


def run(driver: str, exe: Path | None, target: Path, out_dir: Path, log: Log,
        cancelled: Cancelled, on_proc: Callable[[subprocess.Popen | None], None]) -> int:
    if driver == "smb":
        return run_smb(target, out_dir, log, cancelled, on_proc)
    if driver == "vgmstream":
        if exe is None:
            raise RuntimeError("vgmstream is not installed - Backends tab -> Get missing")
        return run_vgmstream(exe, target, out_dir, log, cancelled, on_proc)
    raise RuntimeError(f"no driver called {driver}")
