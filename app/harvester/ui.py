"""Tkinter front end: one window, three tabs - Extract, Backends, Log."""
from __future__ import annotations

import queue
import threading
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Callable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import __version__, config, paths, scrolling, theme
from .backends import (REGISTRY, Backend, ENGINE_LABELS, ENGINE_PREFERENCE, install_from_zip,
                       dotnet_present, fetch_all, installed_version, probe_help)
from . import aeskey
from . import mappings as mapping_lib
from .detect import Detection, detect
from .jobs import (MESH_FORMATS, TEXTURE_FORMATS, UE_GAME_TAGS, ExportOptions, Job,
                   Runner, build_command, job_output_dir, plan_jobs, resolve_ue_tag)

PAD = 8


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"Game Asset Harvester {__version__}")
        self.geometry("1040x720")
        self.minsize(880, 600)

        self.opts = config.load()
        self.theme_name = theme.from_settings({"theme": self.opts.theme, "dark": self.opts.dark})
        self.dark = theme.is_dark(self.theme_name)
        self.detection: Detection | None = None      # the first game scanned
        self.detections: list[Detection] = []        # every game scanned, in order
        self.jobs: list[Job] = []
        self.prefer: dict[str, str] = {}
        # worker threads never touch widgets: they put log lines (str) or
        # callables on this queue and _drain runs them on the Tk thread
        self._q: queue.Queue = queue.Queue()
        self.runner = Runner(self.log, self._on_job_update)

        self._build()
        self._apply_theme()
        scrolling.install(self)     # two fingers / wheel scroll whatever is under the pointer
        for cls in ("all", "TEntry", "TCombobox", "Text"):   # Tk gives Ctrl-D to entries as "delete char"
            self.bind_class(cls, "<Control-d>", self._on_ctrl_d)
            self.bind_class(cls, "<Control-D>", self._on_ctrl_d)
        self.after(120, self._drain)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.log(f"Game Asset Harvester {__version__} - data folder: {paths.app_dir()}")
        self.after(400, self._startup_check)

    # ---------------------------------------------------------------- layout
    def _build(self) -> None:
        # status bar first, side=bottom, so a tall Extract tab can never squeeze it
        # off the bottom of the window
        bar = ttk.Frame(self)
        bar.pack(side="bottom", fill="x", padx=PAD, pady=(0, PAD))
        self.status = ttk.Label(bar, text="Ready")
        self.status.pack(side="left")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=180)
        self.progress.pack(side="right")
        self.btn_theme = ttk.Button(bar, text="Dark", width=9, style="Theme.TButton",
                                    command=self._toggle_theme)
        self.btn_theme.pack(side="right", padx=(0, PAD))
        ttk.Button(bar, text="Reset to Downloads", style="Theme.TButton",
                   command=lambda: self._set_save_dir("")).pack(side="right", padx=(0, PAD))
        ttk.Button(bar, text="Default save folder...", style="Theme.TButton",
                   command=self._pick_save_dir).pack(side="right", padx=(0, 4))

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=PAD, pady=PAD)
        self.nb = nb
        self.tab_extract = ttk.Frame(nb)
        self.tab_backends = ttk.Frame(nb)
        self.tab_log = ttk.Frame(nb)
        nb.add(self.tab_extract, text="Extract")
        nb.add(self.tab_backends, text="Backends")
        nb.add(self.tab_log, text="Log")
        self._build_extract(self.tab_extract)
        self._build_backends(self.tab_backends)
        self._build_log(self.tab_log)

    # ----------------------------------------------------------------- theme
    def _apply_theme(self) -> None:
        c = theme.apply(self, self.theme_name)
        self.c = c
        style = ttk.Style(self)
        style.configure("Theme.TButton", padding=(8, 1))   # fits the status bar
        mono = theme.mono_family(self)
        ui = theme.ui_family(self)
        # classic tk widgets are not covered by ttk styles: recolour by hand
        for widget, font in ((self.text, (mono, 10)), (self.detail, (ui, 10))):
            widget.configure(
                background=c["panel"], foreground=c["text"], font=font,
                insertbackground=c["accent"], selectbackground=c["sel"],
                selectforeground=c["text"], highlightthickness=1,
                highlightbackground=c["field_border"], highlightcolor=c["accent"],
                relief="flat", borderwidth=0, padx=6, pady=4)
        self.btn_theme.configure(text=theme.short_label(theme.next_theme(self.theme_name)))

    def _on_ctrl_d(self, _event=None) -> str:
        self._toggle_theme()
        return "break"

    def _toggle_theme(self) -> None:
        self.theme_name = theme.next_theme(self.theme_name)
        self.dark = theme.is_dark(self.theme_name)
        self._apply_theme()
        self.opts.theme = self.theme_name
        self.opts.dark = self.dark
        config.save(self.opts)

    def _build_extract(self, parent: ttk.Frame) -> None:
        src = ttk.LabelFrame(parent, text="Source")
        src.pack(fill="x", padx=PAD, pady=(PAD, 4))
        self.var_source = tk.StringVar()
        ttk.Entry(src, textvariable=self.var_source).grid(
            row=0, column=0, sticky="ew", padx=(PAD, 4), pady=PAD)
        ttk.Button(src, text="Game folder...", command=self._pick_folder).grid(row=0, column=1, padx=2)
        ttk.Button(src, text="Add another game...", command=self._add_folder).grid(row=0, column=2, padx=2)
        ttk.Button(src, text="Whole library...", command=self._pick_library).grid(row=0, column=3, padx=2)
        ttk.Button(src, text="Single file...", command=self._pick_file).grid(row=0, column=4, padx=2)
        ttk.Button(src, text="Scan", command=self._scan).grid(row=0, column=5, padx=(2, PAD))
        ttk.Label(src, text="Several games: add them one at a time, or pick a library folder "
                            "(e.g. steamapps\\common) to queue every game in it. "
                            "They are separated by ;").grid(
            row=1, column=0, columnspan=6, sticky="w", padx=PAD, pady=(0, PAD))
        src.columnconfigure(0, weight=1)

        found = ttk.LabelFrame(parent, text="What was found")
        found.pack(fill="both", expand=False, padx=PAD, pady=4)
        self.tree = ttk.Treeview(found, columns=("backend", "target", "status"),
                                 show="tree headings", height=10)
        self.tree.heading("#0", text="Engine / containers found")
        self.tree.column("#0", width=300, anchor="w")
        for col, label, width in (("backend", "Backend", 150),
                                  ("target", "Points at", 380), ("status", "Status", 200)):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=PAD, pady=PAD, side="left")
        sb = ttk.Scrollbar(found, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y", pady=PAD)
        self.tree.configure(yscrollcommand=sb.set)

        opt = ttk.LabelFrame(parent, text="Export options")
        opt.pack(fill="x", padx=PAD, pady=4)
        self.var_out = tk.StringVar(value=self.opts.output_root)
        self.var_mesh = tk.StringVar(value=self.opts.mesh_format)
        self.var_tex = tk.StringVar(value=self.opts.texture_format)
        self.var_include = tk.StringVar(value=self.opts.include)
        self.var_game = tk.StringVar(value=self.opts.ue_game_tag)
        self.var_aes = tk.StringVar(value=self.opts.aes_key)
        self.var_map = tk.StringVar(value=self.opts.mappings)
        self.var_unity = tk.StringVar(value=self.opts.unity_types)
        self.var_bms = tk.StringVar(value=self.opts.bms_script)
        self.var_extra = tk.StringVar(value=self.opts.extra_args)
        self.var_org = tk.BooleanVar(value=self.opts.organise)
        self.var_manifest = tk.BooleanVar(value=self.opts.write_manifest)

        r = 0
        ttk.Label(opt, text="Output folder").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_out).grid(row=r, column=1, columnspan=3, sticky="ew", pady=3)
        ttk.Button(opt, text="...", width=3, command=self._pick_out).grid(row=r, column=4, padx=(4, PAD))
        r += 1
        ttk.Label(opt, text="Meshes").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Combobox(opt, textvariable=self.var_mesh, values=list(MESH_FORMATS),
                     state="readonly", width=12).grid(row=r, column=1, sticky="w", pady=3)
        ttk.Label(opt, text="Textures").grid(row=r, column=2, sticky="e", padx=6)
        ttk.Combobox(opt, textvariable=self.var_tex, values=list(TEXTURE_FORMATS),
                     state="readonly", width=12).grid(row=r, column=3, sticky="w", pady=3)
        r += 1
        ttk.Label(opt, text="Include pattern").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_include, width=28).grid(row=r, column=1, sticky="w", pady=3)
        ttk.Label(opt, text="UE version").grid(row=r, column=2, sticky="e", padx=6)
        ttk.Combobox(opt, textvariable=self.var_game, values=UE_GAME_TAGS,
                     width=20).grid(row=r, column=3, sticky="w", pady=3)
        r += 1
        ttk.Label(opt, text="AES key (UE)").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_aes).grid(row=r, column=1, columnspan=3, sticky="ew", pady=3)
        r += 1
        ttk.Label(opt, text="Mappings .usmap").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_map).grid(row=r, column=1, columnspan=3, sticky="ew", pady=3)
        ttk.Button(opt, text="...", width=3,
                   command=lambda: self._pick_into(self.var_map, [("Mappings", "*.usmap")])
                   ).grid(row=r, column=4, padx=(4, PAD))
        r += 1
        ttk.Label(opt, text="Unity types").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_unity).grid(row=r, column=1, columnspan=3, sticky="ew", pady=3)
        r += 1
        ttk.Label(opt, text="QuickBMS script").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_bms).grid(row=r, column=1, columnspan=3, sticky="ew", pady=3)
        ttk.Button(opt, text="...", width=3,
                   command=lambda: self._pick_into(self.var_bms, [("BMS script", "*.bms")])
                   ).grid(row=r, column=4, padx=(4, PAD))
        r += 1
        ttk.Label(opt, text="Extra arguments").grid(row=r, column=0, sticky="w", padx=PAD, pady=3)
        ttk.Entry(opt, textvariable=self.var_extra).grid(row=r, column=1, columnspan=3, sticky="ew", pady=3)
        r += 1
        ttk.Checkbutton(opt, text="Sort output into Meshes / Textures / Audio folders",
                        variable=self.var_org).grid(row=r, column=0, columnspan=3, sticky="w",
                                                    padx=PAD, pady=(3, PAD))
        ttk.Checkbutton(opt, text="Write manifest.json", variable=self.var_manifest).grid(
            row=r, column=3, sticky="w", pady=(3, PAD))
        opt.columnconfigure(1, weight=1)
        opt.columnconfigure(3, weight=1)

        act = ttk.Frame(parent)
        act.pack(fill="x", padx=PAD, pady=(0, PAD))
        self.btn_brute = ttk.Button(act, text="Extract everything",
                                    style="Accent.TButton", command=self._run_brute)
        self.btn_brute.pack(side="left")
        self.btn_cancel = ttk.Button(act, text="Cancel", command=self.runner.cancel,
                                     state="disabled")
        self.btn_cancel.pack(side="left", padx=6)
        ttk.Label(act, text=(
            "Pick the game's folder, press Extract everything. It scans the whole folder, "
            "downloads what it needs, finds the mappings and tries every setting until "
            "assets come out.")).pack(side="left", padx=(12, 0))

        adv = ttk.Frame(parent)
        adv.pack(fill="x", padx=PAD, pady=(0, PAD))
        self.btn_run = ttk.Button(adv, text="Run once with these settings", command=self._run)
        self.btn_run.pack(side="left")
        ttk.Button(adv, text="Find mappings", command=self._find_mappings).pack(side="left", padx=6)
        ttk.Button(adv, text="Find AES key", command=self._find_key).pack(side="left", padx=6)
        ttk.Button(adv, text="Show command", command=self._show_command).pack(side="left", padx=6)
        ttk.Button(adv, text="Open output folder", command=self._open_out).pack(side="left", padx=6)

    def _build_backends(self, parent: ttk.Frame) -> None:
        top = ttk.Frame(parent)
        top.pack(fill="x", padx=PAD, pady=PAD)
        ttk.Label(top, text=(
            "Each tool is downloaded from its own official source. Nothing is redistributed "
            "with this app; the build script fetches them so the exe you build carries your copies."
        ), wraplength=960, justify="left").pack(anchor="w")

        self.btree = ttk.Treeview(parent, columns=("engine", "version", "state", "licence"),
                                  show="tree headings", height=8)
        self.btree.heading("#0", text="Backend")
        self.btree.column("#0", width=200)
        for col, label, width in (("engine", "Handles", 220), ("version", "Version", 130),
                                  ("state", "State", 160), ("licence", "Licence", 180)):
            self.btree.heading(col, text=label)
            self.btree.column(col, width=width, anchor="w")
        self.btree.pack(fill="both", expand=True, padx=PAD, pady=4)
        self.btree.bind("<<TreeviewSelect>>", lambda e: self._show_backend_detail())

        row = ttk.Frame(parent)
        row.pack(fill="x", padx=PAD, pady=4)
        ttk.Button(row, text="Get missing", command=lambda: self._fetch(False)).pack(side="left")
        ttk.Button(row, text="Re-download selected", command=self._refetch_selected).pack(side="left", padx=6)
        ttk.Button(row, text="Install from zip...", command=self._install_zip).pack(side="left", padx=6)
        ttk.Button(row, text="Check real flags", command=self._probe).pack(side="left", padx=6)
        ttk.Button(row, text="Open homepage", command=self._open_home).pack(side="left", padx=6)
        ttk.Button(row, text="Open backends folder", command=self._open_backends).pack(side="left", padx=6)

        self.detail = tk.Text(parent, height=10, wrap="word")
        self.detail.pack(fill="both", expand=True, padx=PAD, pady=(4, PAD))
        self.detail.configure(state="disabled")
        self._refresh_backends()

    def _build_log(self, parent: ttk.Frame) -> None:
        self.text = tk.Text(parent, wrap="none")
        self.text.pack(fill="both", expand=True, padx=PAD, pady=PAD, side="left")
        sb = ttk.Scrollbar(parent, orient="vertical", command=self.text.yview)
        sb.pack(side="right", fill="y", pady=PAD)
        self.text.configure(yscrollcommand=sb.set, state="disabled")

    # ------------------------------------------------------------- plumbing
    def log(self, line: str) -> None:
        self._q.put(line)

    def _post(self, fn: Callable[[], None]) -> None:
        """Run fn on the Tk thread. Safe to call from any thread."""
        self._q.put(fn)

    def _drain(self) -> None:
        wrote = False
        pending: list[str] = []

        def flush() -> None:
            # one widget insert and one log-file open per batch, not per line:
            # a busy backend queues hundreds of lines between ticks
            if not pending:
                return
            chunk = "".join(pending)
            pending.clear()
            self.text.configure(state="normal")
            self.text.insert("end", chunk)
            self.text.configure(state="disabled")
            try:
                with paths.log_path().open("a", encoding="utf-8") as fh:
                    fh.write(chunk)
            except OSError:
                pass

        try:
            while True:
                line = self._q.get_nowait()
                if callable(line):
                    flush()
                    try:
                        line()
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"!! {exc}")
                    continue
                pending.append(line + "\n")
                wrote = True
        except queue.Empty:
            pass
        flush()
        if wrote:
            self.text.see("end")
        self.after(120, self._drain)

    def _collect(self) -> ExportOptions:
        # replace(), not a fresh ExportOptions: settings with no widget here
        # (unity_group, out_format, godot_mode, overwrite) must survive a save
        self.opts = replace(
            self.opts,
            brute=False, backend_override="",
            output_root=self.var_out.get().strip(),
            mesh_format=self.var_mesh.get(),
            texture_format=self.var_tex.get(),
            include=self.var_include.get().strip() or "*",
            ue_game_tag=self.var_game.get().strip() or "auto",
            aes_key=self.var_aes.get().strip(),
            mappings=self.var_map.get().strip(),
            unity_types=self.var_unity.get().strip(),
            bms_script=self.var_bms.get().strip(),
            organise=bool(self.var_org.get()),
            write_manifest=bool(self.var_manifest.get()),
            extra_args=self.var_extra.get().strip(),
            dark=self.dark,
            theme=self.theme_name,
            save_dir=self.opts.save_dir,
        )
        config.save(self.opts)
        return self.opts

    # --------------------------------------------------------------- actions
    def _pick_folder(self) -> None:
        d = filedialog.askdirectory(title="Pick the game's install folder",
                                    initialdir=paths.default_save_dir())
        if d:
            self.var_source.set(d)
            self._scan()

    def _sources(self) -> list[Path]:
        """Every game folder / archive in the Source box. Several are separated by ;"""
        out: list[Path] = []
        for part in self.var_source.get().split(";"):
            part = part.strip().strip('"')
            if part and Path(part).exists() and Path(part) not in out:
                out.append(Path(part))
        return out

    def _add_folder(self) -> None:
        d = filedialog.askdirectory(title="Pick another game's install folder",
                                    initialdir=paths.default_save_dir())
        if d:
            have = [str(p) for p in self._sources()]
            if str(Path(d)) not in have:
                have.append(str(Path(d)))
            self.var_source.set("; ".join(have))
            self._scan()

    def _pick_library(self) -> None:
        """Queue every game in a library folder such as steamapps\\common."""
        d = filedialog.askdirectory(title="Pick a folder that holds several games "
                                          "(for example steamapps\\common)",
                                    initialdir=paths.default_save_dir())
        if not d:
            return
        try:
            games = sorted((p for p in Path(d).iterdir() if p.is_dir()),
                           key=lambda p: p.name.lower())
        except OSError as exc:
            messagebox.showinfo("Game Asset Harvester", f"Could not read that folder: {exc}")
            return
        if not games:
            messagebox.showinfo("Game Asset Harvester", "That folder has no game folders in it.")
            return
        self.var_source.set("; ".join(str(p) for p in games))
        self._scan()

    def _pick_file(self) -> None:
        f = filedialog.askopenfilename(title="Pick an archive")
        if f:
            self.var_source.set(f)
            self._scan()

    def _pick_out(self) -> None:
        d = filedialog.askdirectory(title="Where should extracted assets go?",
                                    initialdir=paths.default_save_dir())
        if d:
            self.var_out.set(d)

    def _pick_save_dir(self) -> None:
        d = filedialog.askdirectory(title="Default folder for everything this app saves",
                                    initialdir=paths.default_save_dir())
        if d:
            self._set_save_dir(d)

    def _set_save_dir(self, folder: str) -> None:
        """Persist "save_dir" (empty = Downloads) and re-point the output field if it
        was still on the old default."""
        old_default = str(paths.default_output_dir())
        self.opts.save_dir = folder
        config.save(self.opts)
        new_default = str(paths.default_output_dir())
        if self.var_out.get().strip() in ("", old_default):
            self.var_out.set(new_default)
        self.status.configure(text=f"Default save folder: {paths.default_save_dir()}")

    def _pick_into(self, var: tk.StringVar, types: list[tuple[str, str]]) -> None:
        f = filedialog.askopenfilename(filetypes=types + [("All files", "*.*")])
        if f:
            var.set(f)

    def _scan(self, then: Callable[[], None] | None = None) -> None:
        sources = self._sources()
        if not sources:
            messagebox.showinfo("Game Asset Harvester", "Pick a game folder or archive first.")
            return
        self.status.configure(text="Scanning the whole folder..." if len(sources) == 1
                              else f"Scanning {len(sources)} games...")
        self.progress.start(12)

        def work():
            dets = []
            for n, src in enumerate(sources, 1):
                if len(sources) > 1:
                    self.log(f"scanning {n}/{len(sources)}: {src}")
                try:
                    dets.append(detect(src))
                except Exception as exc:  # noqa: BLE001 - one bad folder must not stop the rest
                    self.log(f"  could not scan {src}: {exc}")
            self._post(lambda: self._scan_done(dets, then))

        threading.Thread(target=work, daemon=True).start()

    def _scan_done(self, dets: list[Detection],
                   then: Callable[[], None] | None = None) -> None:
        self.progress.stop()
        self.detections = dets
        self.detection = dets[0] if dets else None
        opts = self._collect()
        self.jobs = []
        for d in dets:
            self.log(d.summary())
            self.jobs += plan_jobs(d, opts, self.prefer)
        self._refresh_jobs()
        if len(dets) > 1:
            with_jobs = len({j.source for j in self.jobs})
            self.status.configure(
                text=f"{len(self.jobs)} job(s) ready across {with_jobs} of {len(dets)} game(s)"
                + ("" if with_jobs == len(dets) else
                   ' - "Extract everything" will still try the rest'))
            if then:
                then()
            return
        if not dets:
            self.status.configure(text="Nothing could be scanned - see the log")
            if then:
                then()
            return
        det = dets[0]
        weak = [f for f in det.findings if f.weak]
        if weak and not self.jobs:
            self.log("The only thing found was a handful of loose data files, which no "
                     "backend can open without a QuickBMS script for this specific game. "
                     '"Extract everything" will still try.')
        if not self.jobs:
            self.status.configure(text="Nothing recognised - try a deeper folder, or use Generic/QuickBMS")
            if then:
                then()
            return
        ue = next((f.ue for f in det.findings if f.ue and f.ue.major), None)
        if not ue:
            self.status.configure(text=f"{len(self.jobs)} job(s) ready")
            if then:
                then()
            return
        if (self.var_game.get() or "auto").lower() == "auto":
            self.status.configure(
                text=f"{len(self.jobs)} job(s) ready - detected {ue.label} "
                     f"({ue.tag}, {ue.confidence})")
        else:
            self.status.configure(
                text=f"{len(self.jobs)} job(s) ready - detected {ue.tag}, "
                     f"but you have forced {self.var_game.get()}")
        if ue.encrypted_index and not self.var_aes.get().strip():
            self.log("This game's pak index is encrypted - it needs an AES key or "
                     "almost nothing will extract.")
        if then:
            then()

    def _refresh_jobs(self) -> None:
        self.tree.delete(*self.tree.get_children())
        opts = self.opts
        for i, job in enumerate(self.jobs):
            backend = REGISTRY.get(job.backend_key)
            if job.status != "queued":
                state = job.status
            elif not (backend and backend.installed()):
                state = "backend missing"
            elif job.needs_key and not opts.aes_key.strip():
                state = "ready - needs an AES key"
            elif job.needs_mappings and not opts.mappings.strip():
                state = "ready - needs a .usmap"
            elif job.backend_key == "cue4parse":
                state = f"ready - {resolve_ue_tag(job, opts)}"
            else:
                state = "ready"
            if job.message:
                state = f"{job.status} - {job.message}"
            label = job.engine_label or ENGINE_LABELS.get(job.engine, job.engine)
            if len(self.detections) > 1:
                label = f"{job.game}:  {label}"
            files = self._files_for(job)
            if files:
                label = f"{label}  ({len(files)} container(s))"
            parent = self.tree.insert("", "end", iid=str(i), text=label, open=True, values=(
                backend.name if backend else "?", job.target, state))
            # list what was actually found, not just a one-line summary
            for n, f in enumerate(files[:200]):
                try:
                    rel = str(Path(f).relative_to(job.source))
                except (ValueError, TypeError):
                    rel = Path(f).name
                size = ""
                try:
                    size = f"{Path(f).stat().st_size / 1048576:.1f} MB"
                except OSError:
                    pass
                self.tree.insert(parent, "end", iid=f"{i}:{n}", text="   " + rel,
                                 values=("", size, ""))
            if len(files) > 200:
                self.tree.insert(parent, "end", iid=f"{i}:more",
                                 text=f"   ... and {len(files) - 200} more", values=("", "", ""))

    def _files_for(self, job: Job):
        """The container files the scan actually matched for this job - only the
        ones under its own target, so two Unity data folders (or two archives)
        each list their own files rather than both listing everything."""
        det = next((d for d in self.detections if str(d.root) == job.source), self.detection)
        if not det:
            return []
        target = Path(job.target)
        for f in det.findings:
            if f.engine == job.engine:
                mine = [p for p in f.files if Path(p) == target or target in Path(p).parents]
                return mine or ([target] if target.is_file() else [])
        return []

    def _on_job_update(self, job: Job) -> None:
        self._post(self._refresh_jobs)

    def _show_command(self) -> None:
        if not self.jobs:
            messagebox.showinfo("Game Asset Harvester", "Scan a folder first.")
            return
        opts = self._collect()
        lines = []
        for job in self.jobs:
            backend = REGISTRY.get(job.backend_key)
            try:
                argv = build_command(backend, job, opts, job_output_dir(job, opts))
                lines.append(" ".join(f'"{a}"' if " " in a else a for a in argv))
            except Exception as exc:  # noqa: BLE001
                lines.append(f"# {job.label}: {exc}")
        self.log("\n".join(lines))
        self.nb.select(self.tab_log)

    def _run(self) -> None:
        if not self.jobs:
            messagebox.showinfo("Game Asset Harvester", "Scan a folder first.")
            return
        opts = self._collect()
        missing = [REGISTRY[j.backend_key].name for j in self.jobs
                   if not REGISTRY[j.backend_key].installed()]
        if missing:
            if not messagebox.askyesno(
                    "Backends missing",
                    "These are not installed yet:\n  " + "\n  ".join(sorted(set(missing)))
                    + "\n\nDownload them now?"):
                return
            self._fetch(False, then=self._run)
            return
        for job in self.jobs:
            job.status = "queued"
            job.message = ""
        self.btn_run.configure(state="disabled")
        self.btn_brute.configure(state="disabled")   # one run at a time: the Runner is shared
        self.btn_cancel.configure(state="normal")
        self.progress.start(12)
        self.status.configure(text="Extracting...")
        self.nb.select(self.tab_log)
        opts = self._per_game(opts)
        self.runner.start(self.jobs, opts, on_finish=lambda jobs: self._post(self._run_done))

    def _per_game(self, opts: ExportOptions) -> ExportOptions:
        """With several games queued, the fields that only make sense for ONE game
        (AES key, mappings, UE version, QuickBMS script) are worked out per game
        instead of one typed value being forced onto all of them."""
        if len({j.source for j in self.jobs}) < 2:
            return opts
        typed = [name for name, value, default in (
            ("AES key", opts.aes_key, ""), ("mappings", opts.mappings, ""),
            ("UE version", (opts.ue_game_tag or "auto").lower(), "auto"),
            ("QuickBMS script", opts.bms_script, "")) if value.strip() != default]
        if typed:
            self.log(f"Several games are queued, so the {', '.join(typed)} you typed "
                     f"{'is' if len(typed) == 1 else 'are'} ignored for this run - each "
                     f"game gets its own, found automatically.")
        return replace(opts, aes_key="", mappings="", ue_game_tag="auto", bms_script="")

    def _find_mappings(self) -> None:
        """Get a .usmap for this game without going looking for one."""
        if not self.jobs:
            messagebox.showinfo("Game Asset Harvester", "Scan a game folder first.")
            return
        game = self.jobs[0].game or Path(self.jobs[0].source).name
        self.nb.select(self.tab_log)
        self.status.configure(text=f"Looking for mappings for {game}...")
        self.progress.start(12)

        source = self.jobs[0].source or "."

        def work():
            self.log(f"Looking for a .usmap for {game}")
            found, note = mapping_lib.resolve(
                game, extra_roots=[Path(source)],
                allow_download=True, log=self.log)
            self._post(lambda: self._mappings_done(found, note))

        threading.Thread(target=work, daemon=True).start()

    def _mappings_done(self, found, note) -> None:
        self.progress.stop()
        if found:
            self.var_map.set(str(found))
            self._collect()
            self._refresh_jobs()
            self.log(note)
            self.status.configure(text=f"Mappings set: {Path(found).name}")
        else:
            self.log(note or "No mappings found.")
            self.status.configure(text="No mappings found - see the log")

    def _find_key(self) -> None:
        """Pull the AES key out of the shipping exe and prove it against the pak."""
        sources = self._sources()
        if not sources:
            messagebox.showinfo("Game Asset Harvester", "Pick a game folder first.")
            return
        src = sources[0]            # with several games queued this is the first one
        root = src if src.is_dir() else src.parent
        if getattr(self, "detection", None):
            root = self.detection.root
        game = self.jobs[0].game if self.jobs else root.name
        self.nb.select(self.tab_log)
        self.status.configure(text=f"Looking for the AES key for {game}...")
        self.progress.start(12)

        def work():
            self.log(f"Looking for the AES key for {game}")
            try:
                result = aeskey.find(root, game, log=self.log)
            except Exception as exc:  # noqa: BLE001
                result = aeskey.KeySearch(notes=[f"key search failed: {exc}"])
            self._post(lambda: self._key_done(result))

        threading.Thread(target=work, daemon=True).start()

    def _key_done(self, result) -> None:
        self.progress.stop()
        for note in result.notes:
            self.log(note)
        if result.verified:
            self.var_aes.set(result.verified[0])
            self._collect()
            self.status.configure(text="AES key found and verified against the pak")
        elif result.unverified:
            self.var_aes.set(result.unverified[0])
            self._collect()
            self.status.configure(
                text=f"AES key guessed ({len(result.unverified)} candidate(s)) - not verified")
        else:
            self.status.configure(text="No AES key needed, or none found - see the log")

    def _run_brute(self, scanned: bool = False) -> None:
        """Point and go: scan, fetch what is missing, then try settings until
        something actually converts. This is the whole app in one button."""
        if not self.jobs and not scanned and self.var_source.get().strip():
            # never make him press Scan first. scanned=True on the way back, or a
            # folder with nothing queueable would rescan itself for ever
            self._scan(then=lambda: self._run_brute(True))
            return
        opts = self._collect()
        # brute force means brute force: include the findings too weak to queue normally
        if self.detections:
            self.jobs = []
            for d in self.detections:
                self.jobs += plan_jobs(d, opts, self.prefer, include_weak=True)
            self._refresh_jobs()
        if not self.jobs:
            messagebox.showinfo("Game Asset Harvester", "Scan a game folder first.")
            return
        missing = [REGISTRY[j.backend_key].name for j in self.jobs
                   if not REGISTRY[j.backend_key].installed()]
        if missing:
            if not messagebox.askyesno(
                    "Backends missing",
                    "These are not installed yet:\n  " + "\n  ".join(sorted(set(missing)))
                    + "\n\nDownload them now?"):
                return
            self._fetch(False, then=self._run_brute)
            return
        for job in self.jobs:
            job.status, job.message = "queued", ""
        self.btn_run.configure(state="disabled")
        self.btn_brute.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.progress.start(12)
        self.status.configure(text="Extracting everything - trying every setting...")
        self.nb.select(self.tab_log)
        self.log("")
        self.log("== extracting the whole folder. Every container found is covered, and "
                 "each job tries settings in turn until one converts something.")
        opts = self._per_game(opts)
        games = list(dict.fromkeys(j.source for j in self.jobs))
        if len(games) > 1:
            self.log(f"== {len(games)} games queued, done one after another:")
            for g in games:
                self.log(f"     {Path(g).name}")

        def work():
            try:
                current = ""
                for job in self.jobs:
                    if self.runner._cancel.is_set():
                        break
                    if len(games) > 1 and job.source != current:
                        current = job.source
                        self.log("")
                        self.log(f"######## game {games.index(current) + 1}/{len(games)}: "
                                 f"{Path(current).name}")
                    mapping = opts.mappings
                    if job.needs_mappings and not mapping:
                        found, note = mapping_lib.resolve(
                            job.game, extra_roots=[Path(job.source)],
                            allow_download=True, log=self.log)
                        if found:
                            mapping = str(found)
                            self.log(note)
                        else:
                            self.log(note or "No mappings found for this game.")
                    self.runner.run_brute(job, opts, mapping)
            except Exception as exc:  # noqa: BLE001 - never leave the buttons dead
                self.log(f"!! the run stopped on an unexpected error: {exc}")
            finally:
                self._post(self._run_done)

        self.runner.running = True
        self.runner._cancel.clear()     # Runner.start does this; an earlier Cancel must not stick
        threading.Thread(target=work, daemon=True).start()

    def _run_done(self) -> None:
        self.progress.stop()
        self.runner.running = False
        self.btn_run.configure(state="normal")
        self.btn_brute.configure(state="normal")
        self.btn_cancel.configure(state="disabled")
        ok = sum(1 for j in self.jobs if j.status == "done")
        total = sum(j.produced for j in self.jobs)
        self.status.configure(text=f"Finished: {ok}/{len(self.jobs)} job(s), {total} file(s)")
        games = list(dict.fromkeys(j.source for j in self.jobs))
        if len(games) > 1:
            self.log("")
            self.log("== summary")
            for g in games:
                mine = [j for j in self.jobs if j.source == g]
                files = sum(j.produced for j in mine)
                state = (f"{files:,} file(s)" if files else
                         "nothing extracted - " + (mine[0].message or mine[0].status))
                self.log(f"   {Path(g).name}: {state}")
            got = sum(1 for g in games if any(j.produced for j in self.jobs if j.source == g))
            self.status.configure(
                text=f"Finished: {got}/{len(games)} game(s) gave assets, {total:,} file(s)")
        self._refresh_jobs()
        if total:
            self._open_out()

    def _open_out(self) -> None:
        target = Path(self.var_out.get().strip() or paths.default_output_dir())
        target.mkdir(parents=True, exist_ok=True)
        _open_path(target)

    # -------------------------------------------------------------- backends
    def _refresh_backends(self) -> None:
        self.btree.delete(*self.btree.get_children())
        for key, b in REGISTRY.items():
            engines = ", ".join(ENGINE_LABELS.get(e, e) for e in b.engines)
            state = "installed" if b.installed() else "not installed"
            if b.needs_dotnet and b.installed() and not dotnet_present():
                state = "installed (.NET may be needed)"
            self.btree.insert("", "end", iid=key, text=b.name,
                              values=(engines, installed_version(b), state, b.licence))

    def _selected_backend(self) -> Backend | None:
        sel = self.btree.selection()
        return REGISTRY.get(sel[0]) if sel else None

    def _show_backend_detail(self) -> None:
        b = self._selected_backend()
        if not b:
            return
        exe = b.find_exe()
        body = [b.name, "", b.summary, "", f"Home: {b.homepage}", f"Licence: {b.licence}"]
        if b.notes:
            body += ["", f"Note: {b.notes}"]
        body += ["", f"Executable: {exe or ('built into the app' if b.builtin else 'not installed')}"]
        if b.needs_dotnet:
            body.append(f".NET runtime detected: {'yes' if dotnet_present() else 'no'}")
        self._set_detail("\n".join(body))

    def _set_detail(self, text: str) -> None:
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def _fetch(self, force: bool, only=None, then=None) -> None:
        self.progress.start(12)
        self.status.configure(text="Downloading backends...")
        self.nb.select(self.tab_log)

        def work():
            results = fetch_all(self.log, only=only, force=force)
            self._post(lambda: self._fetch_done(results, then))

        threading.Thread(target=work, daemon=True).start()

    def _fetch_done(self, results: dict, then) -> None:
        self.progress.stop()
        self._refresh_backends()
        bad = {k: v for k, v in results.items() if v != "ok"}
        self.status.configure(
            text=f"{len(results) - len(bad)}/{len(results)} backend(s) ready"
            + (f", {len(bad)} failed" if bad else ""))
        if bad:
            self.log("PROBLEMS FOUND:")
            for k, v in bad.items():
                self.log(f"  {k}: {v}")
        if then and not bad:
            then()

    def _refetch_selected(self) -> None:
        b = self._selected_backend()
        if not b:
            messagebox.showinfo("Game Asset Harvester", "Pick a backend in the list first.")
            return
        self._fetch(True, only=[b.key])

    def _install_zip(self) -> None:
        """For a backend whose site refuses the app's download: the user grabs the
        zip in a browser and points at it here."""
        b = self._selected_backend()
        if not b:
            messagebox.showinfo("Game Asset Harvester",
                                "Pick the backend in the list first, then the zip you downloaded.")
            return
        if b.builtin:
            messagebox.showinfo("Game Asset Harvester", f"{b.name} is built into the app.")
            return
        f = filedialog.askopenfilename(title=f"The {b.name} zip you downloaded",
                                       initialdir=str(paths.downloads_dir()),
                                       filetypes=[("Zip files", "*.zip"), ("All files", "*.*")])
        if not f:
            return
        self.nb.select(self.tab_log)

        def work():
            try:
                install_from_zip(b, Path(f), self.log)
                msg = f"{b.name} installed"
            except Exception as exc:  # noqa: BLE001
                msg = f"{b.name}: {exc}"
                self.log(msg)
            self._post(lambda: (self._refresh_backends(), self.status.configure(text=msg)))

        threading.Thread(target=work, daemon=True).start()

    def _probe(self) -> None:
        b = self._selected_backend()
        if not b:
            messagebox.showinfo("Game Asset Harvester", "Pick a backend in the list first.")
            return
        self.status.configure(text=f"Asking {b.name} for its options...")

        def work():
            text = probe_help(b)
            self._post(lambda: (self._set_detail(text), self.status.configure(text="Ready")))

        threading.Thread(target=work, daemon=True).start()

    def _open_home(self) -> None:
        b = self._selected_backend()
        if b:
            webbrowser.open(b.homepage)

    def _open_backends(self) -> None:
        _open_path(paths.backends_dir())

    # -------------------------------------------------------------- lifecycle
    def _startup_check(self) -> None:
        missing = [b.name for b in REGISTRY.values() if not b.installed()]
        if missing:
            self.log("Backends not yet present: " + ", ".join(missing))
            self.log("Use the Backends tab -> Get missing, or run: GameAssetHarvester.exe fetch-backends")

    def _close(self) -> None:
        try:
            self._collect()
        except Exception:  # noqa: BLE001
            pass
        self.runner.cancel()
        self.destroy()


def _open_path(path: Path) -> None:
    import os
    import subprocess
    import sys
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:  # noqa: BLE001
        pass


def run() -> int:
    app = App()
    app.mainloop()
    return 0
