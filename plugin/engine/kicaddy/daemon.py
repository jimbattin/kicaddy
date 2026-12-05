"""Session daemon behind the omp extension: one warm KiCad `api-server` per omp session.

Protocol: one JSON object per line. Request {"id", "op", ...}; response {"id", "ok", "output", "images", "state"}
(plus "fingerprint" for `status`). Ops: status, open, build, query, render, edit, board, shutdown. The daemon exits
on stdin EOF (omp gone), SIGTERM, SIGHUP, or `shutdown`, and stops its server on the way out.

An edit batch runs builder calls on the open project, built this session or opened, in two commits: the batch
code runs inside the first, which holds the symbol placements (PlaceSymbolFromLibrary); the second sends the field
updates, the changed and deleted items, and the new items (a symbol placed inside an open commit does not exist
for UpdateItems until that commit ends). An exception in the code drops the first; a failure in the second drops
it and deletes the placed symbols. The model is loaded from the document before and after each batch; the netlist
difference is reported, and when the batch declares `expect` (required for opened projects) a difference from it
drops the batch and reads every sheet again from its saved file (RevertDocument); so does a new ERC or LINT line
when the batch is `strict`. Library symbols a batch changes (Project.library_symbol) are saved as it runs; the
batch then moves their placed symbols to the new version, and a dropped batch writes the library files back. A
batch starting on the document a batch last measured (same fingerprint) reuses that netlist, ERC and LINT.
`render` writes the images of an opened project to kicaddy's cache, never into the project, and returns at most 4
crops as images; it reopens the project first after a batch, since a plot shows the files as first plotted
(RevertDocument does not change that). A project whose root sheet was saved by another KiCad release opens for
query and render; `edit` is refused until `open` is sent with `upgrade`, because a save rewrites every sheet in
the running release's file format; `open` with `copy_to` copies the project directory and opens the copy instead.
`board` updates the project's board from its schematic (schematic.Project.sync_board); a board saved by another
release is refused the same way unless it is a dry run.
"""

import builtins
import contextlib
import hashlib
import io
import json
import linecache
import os
import re
import runpy
import signal
import sys
import traceback
from pathlib import Path

from . import bootstrap, netdiff, runtime, sch_geometry, schematic

NO_DOCUMENT = "no document: call kicaddy_build or kicaddy_open first"
NO_EXPECT = ("kicaddy_edit on a project opened with kicaddy_open needs expect: the netlist change the batch makes "
             "({} for none)")
NEEDS_UPGRADE = ("this project is in the file format of {saved}; a save rewrites every sheet in that of KiCad "
                 "{ours}, which {saved} cannot open. Reopen with upgrade: true when the user has agreed")
MAX_RENDER_IMAGES = 4  # crops one render returns as images; a 1600 x 1200 tile is about 2.6k tokens
GRID_NM = schematic.GRID_MM * 1e6


class OpError(Exception):
    """An expected failure: the message is the op's whole output."""


class _Stop(BaseException):
    """SIGTERM or SIGHUP. Not SystemExit, which op_build takes as the design script's own exit."""


def _stop(*_):
    raise _Stop


def _trace(first):
    """The traceback of the exception being handled, from the first frame in file `first` (the design script,
    or "<batch>") on: the daemon and runpy frames above it say nothing about the design. Code that does not
    compile has no such frame, and its SyntaxError names the line."""
    kind, error, tb = sys.exc_info()
    start = tb
    while start is not None and start.tb_frame.f_code.co_filename != first:
        start = start.tb_next
    if start is None and not isinstance(error, SyntaxError):
        start = tb
    return "".join(traceback.format_exception(kind, error, start))


def _capture(fn, *args):
    """(result, printed text) of fn(*args)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        result = fn(*args)
    return result, buf.getvalue()


class Session:
    def __init__(self, current):
        self.current = current
        self.stack = None  # ExitStack holding runtime.server()
        self.api = None
        self.directory = None  # the server's project directory
        self.project = None  # schematic.Project: built this session (run() adopts it) or opened
        self.built = False  # the project was built this session by kicaddy_build
        self.batches = 0
        self.foreign = None  # (format version, "KiCad 10.0", "10.99"): the opened root was saved by another release
        self.upgrade = False  # kicaddy_open was told that a save may rewrite such a project
        # The plot jobs draw the files as they were at the first plot after the document was opened, whatever
        # was committed and saved since (docs/02-ipc-protocol.md#export-jobs): reopen before plotting again.
        self.plots_stale = False
        # (fingerprint, (netlist snapshot, part flags, crossing hints, ERC keys, LINT lines)) of the document as an
        # edit batch last measured it: the next batch's before-state while the fingerprint is unchanged
        self.measured = None
        self.notes = []  # lines put before the current op's output

    # -- server and documents ------------------------------------------------------------------
    def _server_alive(self):
        return self.api is not None and self.api.process.poll() is None

    def _check_server(self):
        """A server found dead: drop it and the document state, and say so."""
        if self.api is not None and not self._server_alive():
            self.notes.append(f"KiCad server exited (code {self.api.process.returncode}): the open project is "
                              "closed; build or open it again")
            self.close()

    def ensure_server(self, directory):
        directory = Path(directory).resolve()
        self._check_server()
        if self._server_alive() and self.directory == directory:
            return
        self.close()
        stack = contextlib.ExitStack()
        try:
            self.api = stack.enter_context(runtime.server(self.current["launcher"], Path(self.current["config_home"]),
                                                          directory))
        except BaseException:
            stack.close()
            self.api = None
            raise
        self.stack, self.directory = stack, directory

    def reset_documents(self):
        if self._server_alive():
            self.api(schematic._proto.project.CloseAllDocuments(force=True))
        self.project = None
        self.built = False
        self.batches = 0
        self.plots_stale = False
        self.foreign, self.upgrade = None, False

    @contextlib.contextmanager
    def attach(self, out):
        """schematic.run()'s server: this session's, with every document closed."""
        self.ensure_server(out)
        self.reset_documents()
        yield self.api

    def adopt(self, project):
        self.project = project
        self.built = True
        self.batches = 0

    def reopen(self):
        """Close every document and open the project again from its saved files."""
        root, kept = self.project.root.path.resolve(), (self.built, self.batches, self.foreign, self.upgrade)
        self.reset_documents()
        self.project = schematic.Project.open(self.api, root)
        self.built, self.batches, self.foreign, self.upgrade = kept

    def revert(self, snapshot):
        """Undo a batch that ran: write back the library files it changed, put the model back to `snapshot`, and
        read every sheet again from its saved file (RevertDocument; the document stays open). Returns the
        "library:name" ids put back."""
        project = self.project
        restored = project.end_library_edits(keep=False)
        project.restore(snapshot)
        self.api(schematic._proto.editor.RevertDocument(document=project.root.document))
        project.load()
        return restored

    def close(self):
        stack, self.stack = self.stack, None
        self.api = self.directory = self.project = None
        self.built = False
        self.batches = 0
        self.plots_stale = False
        self.foreign, self.upgrade = None, False
        self.measured = None
        if stack is not None:
            stack.close()

    def require_document(self):
        self._check_server()
        if self.project is None:
            raise OpError(NO_DOCUMENT)

    def _sheet(self, request):
        """The sheet a query names with `sheet` (a file stem), or None when it names none."""
        stem = request.get("sheet")
        if not stem:
            return None
        found = next((s for s in self.project.sheets if s.path.stem == stem), None)
        if found is None:
            raise OpError(f"no sheet {stem!r}; sheets: {', '.join(s.path.stem for s in self.project.sheets)}")
        return found

    def _foreign(self, path):
        """(format version, saved by, running release) when the KiCad file at `path` was last saved by another
        release than the running one, else None."""
        return schematic.saved_release(path, self.current["full_version"])

    def root(self):
        """(root .kicad_sch path, root DocumentSpecifier) of the open document."""
        return self.project.root.path.resolve(), self.project.root.document

    def sheets(self):
        """[(file stem, hierarchical path, DocumentSpecifier, path)] of every sheet, root first."""
        return [(s.path.stem, s.hier_path, s.document, s.path.resolve()) for s in self.project.sheets]

    def files(self):
        if self.project is None:
            return []
        root, _ = self.root()
        return [str(path) for _, _, _, path in self.sheets()] + [str(root.with_suffix(".kicad_pro"))]

    def _hashes(self):
        """sha256 of every sheet file and the .kicad_pro on disk."""
        return [hashlib.sha256(Path(f).read_bytes()).hexdigest() if Path(f).exists() else None for f in self.files()]

    def fingerprint(self):
        """sha256 over every sheet's items (symbol instances without their library definition)."""
        p = schematic._proto
        kinds = [getattr(p.enums, k) for k in schematic.ITEM_KINDS]
        total = hashlib.sha256()
        for _, _, spec, _ in self.sheets():
            blobs = []
            for item in self.api(p.editor.GetItems(header=p.types.ItemHeader(document=spec), types=kinds)).items:
                if item.Is(p.sch.SchematicSymbolInstance.DESCRIPTOR):
                    instance = p.sch.SchematicSymbolInstance()
                    item.Unpack(instance)
                    instance.ClearField("definition")
                    blobs.append(instance.SerializeToString(deterministic=True))
                else:
                    blobs.append(item.SerializeToString(deterministic=True))
            sheet = hashlib.sha256()
            for blob in sorted(blobs):
                sheet.update(blob)
            total.update(sheet.digest())
        return total.hexdigest()

    def state(self):
        root = str(self.root()[0]) if self.project is not None else None
        return {"pid": os.getpid(), "server_pid": self.api.process.pid if self._server_alive() else None,
                "project_dir": str(Path(root).parent) if root else None, "root": root, "files": self.files(),
                "built": self.built, "batches": self.batches, "kicad": self.current["full_version"]}

    # -- ops ------------------------------------------------------------------------------------
    def op_status(self, request):
        self._check_server()
        document = self.project is not None
        lines = [f"daemon pid: {os.getpid()}",
                 f"server pid: {self.api.process.pid if self._server_alive() else 'none'}"]
        if document:
            lines.append(f"project: {self.root()[0]} ({'built this session' if self.built else 'opened'})")
            lines.append(f"batches: {self.batches}")
        else:
            lines.append("project: none")
        lines.append(f"kicad: {self.current['full_version']}")
        return {"output": "\n".join(lines), "fingerprint": self.fingerprint() if document else None}

    def op_open(self, request):
        try:
            root = runtime.project_root(request["path"])
        except ValueError as e:
            raise OpError(str(e)) from None
        self._check_server()
        lines = []
        copy_to = request.get("copy_to")
        if copy_to:  # a file copy: SaveCopyOfDocument and SaveDocumentAs write the root sheet only (10.99.0-7200)
            try:
                root, files, notes = runtime.copy_project(root, copy_to)
            except (ValueError, OSError) as e:
                raise OpError(str(e)) from None
            lines += [f"copied {files} files to {root.parent}: the original is not opened or changed", *notes]
        elif self.project is not None and self.built and self.project.root.path.resolve() == root:
            return {"output": "already open (built this session)"}

        self.ensure_server(root.parent)
        self.reset_documents()
        self.project = schematic.Project.open(self.api, root)
        self.foreign, self.upgrade = self._foreign(root), request.get("upgrade") is True or bool(copy_to)
        sheets = self.project.sheets
        symbols = sum(1 for s in sheets for p in s.placements.values() if not p.ref.startswith("#"))
        lines += [f"opened {root} ({len(sheets)} sheet(s): {' '.join(s.hier_path for s in sheets)})",
                  f"symbols: {symbols}"]
        if self.foreign:
            version, saved, ours = self.foreign
            lines.append(f"file format: {version}, saved by {saved}; this is KiCad {ours}. " + (
                f"The first committed kicaddy_edit batch rewrites every sheet of the copy in the {ours} format."
                if copy_to else
                f"upgrade: true given: the first committed kicaddy_edit batch rewrites every sheet in the {ours} "
                f"format, which {saved} cannot open." if self.upgrade else
                "kicaddy_query and kicaddy_render change nothing. kicaddy_edit is refused: a save rewrites every "
                f"sheet in the {ours} format, which {saved} cannot open. Ask the user; when they agree, reopen "
                "with upgrade: true, or open a copy with copy_to."))
        if not self.foreign or self.upgrade:
            lines.append("edit with kicaddy_edit; pass expect")
        return {"output": "\n".join(lines)}

    def op_build(self, request):
        script = Path(request["script"]).expanduser().resolve()
        if not script.is_file():
            raise OpError(f"no such script: {script}")
        saved_argv, saved_path, saved_cwd = sys.argv[:], sys.path[:], os.getcwd()
        modules = set(sys.modules)
        buf = io.StringIO()
        code = 0
        try:
            out = request.get("out")
            sys.argv = [str(script), *(["--out", out] if out else [])]
            sys.path.insert(0, str(script.parent))
            os.chdir(request.get("cwd") or script.parent)
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                try:
                    runpy.run_path(str(script), run_name="__main__")
                except SystemExit as e:
                    if e.code is None:
                        code = 0
                    elif isinstance(e.code, int):
                        code = e.code
                    else:
                        print(e.code)
                        code = 1
        except Exception:
            self.reset_documents()
            raise OpError(f"{buf.getvalue()}{_trace(str(script))}") from None
        finally:
            sys.argv = saved_argv
            sys.path[:] = saved_path
            os.chdir(saved_cwd)
            for name in set(sys.modules) - modules:  # the design's helper modules load fresh next time
                file = getattr(sys.modules[name], "__file__", None) or ""
                if file and Path(file).resolve().is_relative_to(script.parent):
                    del sys.modules[name]
        return {"output": f"{buf.getvalue()}exit: {code}"}

    def op_query(self, request):
        what = request.get("what")
        if what == "pins":
            lib_ids = request.get("lib_ids") or []
            if not lib_ids:
                raise OpError('pins needs lib_ids, e.g. ["Device:R"]')
            self._check_server()
            directory = request.get("dir")
            if directory is None and self.project is None:  # nothing open: the session directory's tables
                directory = request.get("cwd") or os.getcwd()
            if directory is None:
                return {"output": _capture(schematic.print_library_pins, self.api, self.root()[1], lib_ids)[1].rstrip()}
            if not Path(directory).is_dir():
                raise OpError(f"no such directory: {directory}")
            try:  # a short-lived server, as `kicaddy pins --dir`: the open project's server keeps its own tables
                return {"output": _capture(schematic.probe_pins, lib_ids, directory)[1].rstrip()}
            except RuntimeError as e:  # a library that does not load, as the CLI reports it
                raise OpError(f"error: {e}") from None
        self.require_document()
        sheet = self._sheet(request)
        if what == "symbols":
            refs = set(request.get("refs") or [])
            lines, seen = [], set()
            for s in [sheet] if sheet else self.project.sheets:
                for p in s.placements.values():
                    if p.ref.startswith("#") or (refs and p.ref not in refs):
                        continue
                    seen.add(p.ref)
                    lib = p.definition.id
                    unit = f" unit {p.unit}" if p.definition.unit_count > 1 else ""
                    turn = (f" rot {p.rotation}" if p.rotation else "") + (f" mirror {p.mirror}" if p.mirror else "")
                    flags = schematic.flag_text(p.instance)
                    lines.append(f"{s.hier_path} {p.ref}{unit}  {lib.library_nickname}:{lib.entry_name}  "
                                 f"{p.instance.value_field.text.text}  @ ({p.origin[0]:g}, {p.origin[1]:g}){turn}"
                                 f"{' ' + flags if flags else ''}")
                    if refs:
                        lines += schematic.symbol_detail(s, p)
            lines += [f"not found: {ref}" for ref in sorted(refs - seen)]
            return {"output": "\n".join(lines) or "no symbols"}
        if what == "nets":
            here = set(sheet.pins) if sheet else None
            return {"output": _capture(schematic.print_nets, self.project.netlist(), here)[1].rstrip() or "no nets"}
        if what == "erc":
            violations = self.project.erc()
            if sheet:
                violations = [v for v in violations
                              if (v.sheet_specific_path.path_human_readable or "/") == sheet.hier_path]
            return {"output": _capture(schematic.print_erc, violations)[1].rstrip()}
        if what == "lint":
            issues = schematic.lint_issues(self.project, sheet)
            return {"output": _capture(schematic.print_lint, issues)[1].rstrip()}
        if what == "items":
            self.project.load()  # the document as it is: a project built this session has no item ids until loaded
            try:
                lines = schematic.sheet_items(self.project, sheet or self.project.root, request.get("net") or None)
            except ValueError as e:
                raise OpError(str(e)) from None
            return {"output": "\n".join(lines)}
        raise OpError(f"what must be symbols, nets, erc, lint, items, or pins, not {what!r}")

    def _render_dir(self):
        """kicaddy's cache directory for the open project's images: a render writes nothing into a project."""
        path = bootstrap.cache_root() / "renders" / runtime.project_key(self.project.root.path.resolve().parent)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def op_render(self, request):
        self.require_document()
        if self.plots_stale:
            self.reopen()
        around, box = request.get("around") or [], request.get("box")
        if around and box is not None:
            raise OpError("pass around or box, not both")
        if not around and box is None:
            sheets = self.sheets()
            wanted = request.get("sheet")
            if wanted:
                sheets = [s for s in sheets if s[0] == wanted]
                if not sheets:
                    raise OpError(f"no sheet {wanted!r}; sheets: {', '.join(s[0] for s in self.sheets())}")
            out = self.root()[0].parent if self.built else self._render_dir()
            crops = [(stem, schematic.plot_cropped(self.api, spec, out / f"{stem}_crop.png",
                                                   scratch=self.api.scratch)) for stem, _, spec, _ in sheets]
            images = [str(path) for _, paths in crops for path in paths]
            if len(images) <= MAX_RENDER_IMAGES:
                return {"output": "\n".join(f"crop: {path}" for path in images), "images": images}
            counts = "  ".join(f"{stem} {len(paths)}" for stem, paths in crops)
            how = ("pass sheet for one sheet's crop, or box or around for one region" if len(crops) > 1 else
                   "pass box or around for one region of the sheet")
            return {"output": f"crops: {len(images)} images in {out}, not returned (more than "
                              f"{MAX_RENDER_IMAGES} at once)\n  {counts}\nnote: {how}"}
        if around:
            if not isinstance(around, list) or not all(isinstance(ref, str) for ref in around):
                raise OpError("around: a list of references")
            holding = {ref: [s for s in self.project.sheets if any(p.ref == ref for p in s.placements.values())]
                       for ref in around}
            missing = [ref for ref, found in holding.items() if not found]
            if missing:
                raise OpError(f"around: not placed: {' '.join(sorted(missing))}")
            sheet = self._sheet(request)
            if sheet is not None:
                off = [ref for ref, found in holding.items() if sheet not in found]
                if off:
                    raise OpError(f"around: not on sheet {sheet.path.stem}: {' '.join(sorted(off))}")
            else:
                common = [s for s in self.project.sheets if all(s in found for found in holding.values())]
                if len(common) != 1:
                    raise OpError(f"around: {' '.join(around)} are not on one sheet; pass sheet")
                sheet = common[0]
            region = schematic.around_box(sheet, set(around))
        else:
            if not (isinstance(box, list) and len(box) == 4
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in box)
                    and box[0] < box[2] and box[1] < box[3]):
                raise OpError("box: [x0, y0, x1, y1] in grid units, x0 < x1 and y0 < y1")
            sheet = self._sheet(request) or self.project.root
            region = tuple(box)
        output = self._render_dir() / f"{sheet.path.stem}_region.png"  # a view, not a build output
        try:
            path, (w, h), legible = schematic.plot_region(self.api, sheet.document, region, output, self.api.scratch)
        except ValueError as e:
            raise OpError(str(e)) from None
        lines = [f"region: {path} {sch_geometry.span(region)} on {sheet.hier_path}, {w} x {h} px"]
        if not legible:
            w_units, h_units = round(region[2] - region[0], 1), round(region[3] - region[1], 1)
            lines.append(f"note: the region is {w_units:g} x {h_units:g} units; one image shows about 213 x 160 "
                         "legibly: text may be unreadable, render a smaller box")
        return {"output": "\n".join(lines), "images": [str(path)]}

    @staticmethod
    def _erc_key(v):
        return (schematic._proto.types.RuleSeverity.Name(v.severity), v.description,
                round(v.position.x_nm / GRID_NM, 2), round(v.position.y_nm / GRID_NM, 2),
                v.sheet_specific_path.path_human_readable)

    def op_edit(self, request):
        self.require_document()
        if self.foreign and not self.upgrade:
            raise OpError(NEEDS_UPGRADE.format(saved=self.foreign[1], ours=self.foreign[2]))
        project, api, e = self.project, self.api, schematic._proto.editor
        stems = {s.path.stem: s for s in project.sheets}
        target = stems.get(request.get("sheet") or project.root.path.stem)
        if target is None:
            raise OpError(f"no sheet {request.get('sheet')!r}; sheets: {', '.join(stems)}")
        expect = request.get("expect")
        if expect is None and not self.built:
            raise OpError(NO_EXPECT)
        number = self.batches + 1
        code = request.get("code") or ""
        linecache.cache["<batch>"] = (len(code), None, code.splitlines(True), "<batch>")  # source in tracebacks
        project.load()  # the model equals the document at batch start
        fingerprint = self.fingerprint()
        if self.measured is not None and self.measured[0] == fingerprint:
            before, flags_before, hints_before, erc_before, lint_before = self.measured[1]
        else:
            before = netdiff.Snapshot(project.components(), project.netlist())
            flags_before = project.part_flags()
            hints_before = set(schematic.crossing_hints(project))
            erc_before = {self._erc_key(v) for v in project.erc()}
            lint_before = set(schematic.lint_issues(project))
            self.measured = (fingerprint, (before, flags_before, hints_before, erc_before, lint_before))
        if expect is not None:
            try:
                want = netdiff.expected(before, expect)
            except ValueError as err:
                raise OpError(f"expect: {err}") from None
        snapshot = project.snapshot()
        hashes = self._hashes()
        header = project.root.header
        buf = io.StringIO()
        placed = []  # (sheet, instance KIID) of symbols committed by the first commit
        refreshed = []  # references of placed symbols moved to a library symbol the batch changed
        commit = None
        try:
            commit = api(e.BeginCommit(header=header))
            project.in_batch = True
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                exec(compile(code, "<batch>", "exec"),
                     {"s": target, "project": project, "sheets": stems, "__builtins__": builtins})
            project.in_batch = False
            api(e.EndCommit(id=commit.id, action=e.CMA_COMMIT, message=f"kicaddy batch {number}: place",
                            header=header))
            commit = None
            placed = [(s, p.instance.id) for s in project.sheets for p in s.placements.values() if not p.existing]
            commit = api(e.BeginCommit(header=header))
            for s in project.sheets:
                s.commit(staged=True)
            api(e.EndCommit(id=commit.id, action=e.CMA_COMMIT, message=f"kicaddy batch {number}", header=header))
            commit = None
            if project.library_edits.symbols:
                commit = api(e.BeginCommit(header=header))
                refreshed = project.refresh_library_symbols()
                api(e.EndCommit(id=commit.id, action=e.CMA_COMMIT, message=f"kicaddy batch {number}: library",
                                header=header))
                commit = None
        except (Exception, SystemExit):
            # exit() in a batch drops the batch like any error; _Stop (SIGTERM) still propagates
            error = _trace("<batch>")
            project.in_batch = False
            if commit is not None:
                with contextlib.suppress(Exception):
                    api(e.EndCommit(id=commit.id, action=e.CMA_DROP, header=header))
            for s in {s for s, _ in placed}:
                with contextlib.suppress(Exception):
                    api(e.DeleteItems(header=s.header, item_ids=[i for t, i in placed if t is s]))
            restored = project.end_library_edits(keep=False)
            project.restore(snapshot)
            note = f"library symbols put back: {' '.join(sorted(restored))}\n" if restored else ""
            if self.fingerprint() == fingerprint:
                raise OpError(f"{buf.getvalue()}{error}{note}batch dropped: document unchanged") from None
            api(e.RevertDocument(document=project.root.document))
            project.load()
            raise OpError(f"{buf.getvalue()}{error}{note}batch dropped; read the saved files again "
                          f"({'unchanged' if self._hashes() == hashes else 'CHANGED'})") from None
        finally:
            project.in_batch = False

        hints = [h for h in schematic.crossing_hints(project) if h not in hints_before]  # before the reload merges
        project.load()
        after = netdiff.Snapshot(project.components(), project.netlist())
        changes = netdiff.diff(before, after)
        lines = [buf.getvalue().rstrip()]
        if changes:
            report = [f"netlist: {len(after.nets)} nets, {len(changes)} change(s)", *(f"  {c}" for c in changes)]
        else:
            report = ["netlist: unchanged"]
        flags_after = project.part_flags()
        report += [f"flags: {ref} {text or 'none'}" for ref, text in sorted(flags_after.items())
                   if text != flags_before.get(ref, "")]
        if expect is not None:
            mismatch = netdiff.check(want, after, set(expect.get("add", {})))
            if mismatch:
                restored = self.revert(snapshot)
                state = "unchanged" if self._hashes() == hashes else "CHANGED"
                split = netdiff.split_hint(before, after, expect)
                lines += [*report, "expect mismatch:", *(f"  {m}" for m in mismatch), *hints,
                          *([split] if split else []),
                          *([f"library symbols put back: {' '.join(sorted(restored))}"] if restored else []),
                          f"batch dropped: the netlist change does not match expect; read the saved files again "
                          f"({state})"]
                raise OpError("\n".join(line for line in lines if line))

        edited = set(project.library_edits.symbols)
        violations = [v for v in project.erc() if not schematic.library_mismatch(v, edited)]
        new = [v for v in violations if self._erc_key(v) not in erc_before]
        issues = schematic.lint_issues(project)
        fresh = [i for i in issues if i not in lint_before]
        if request.get("strict") is True and (new or fresh):
            restored = self.revert(snapshot)
            state = "unchanged" if self._hashes() == hashes else "CHANGED"
            counts = [f"{len(n)} new {what}{'' if len(n) == 1 else 's'}"
                      for n, what in ((new, "ERC violation"), (fresh, "LINT line")) if n]
            lines += [*report, f"batch dropped: {' and '.join(counts)}",
                      *(f"  {schematic.format_violation(v)}" for v in new), *(f"  {i}" for i in fresh),
                      *([f"library symbols put back: {' '.join(sorted(restored))}"] if restored else []),
                      f"read the saved files again ({state})"]
            raise OpError("\n".join(line for line in lines if line))

        api(schematic._proto.project.SaveDocument(document=project.root.document))
        project.end_library_edits(keep=True)
        if refreshed:  # ERC flags an updated symbol as unlike its library until the sheet is read again
            api(e.RevertDocument(document=project.root.document))
            project.load()
        self.measured = (self.fingerprint(), (after, flags_after, set(schematic.crossing_hints(project)),
                                              {self._erc_key(v) for v in violations}, set(issues)))
        self.batches = number
        self.plots_stale = True
        lines += [f"batch {number} committed (sheet {target.hier_path})", *report,
                  *([f"library: {' '.join(sorted(edited))} saved; placed symbols moved to it: "
                     f"{' '.join(refreshed) or 'none'}"] if edited else []),
                  "expect: matched" if expect is not None else "expect: not given"]
        lines += [f"ERC: {len(violations)} violation(s), {len(new)} new", *(f"  {schematic.format_violation(v)}"
                                                                         for v in new)]
        lines += [f"LINT: {len(issues)} issue(s), {len(fresh)} new", *(f"  {i}" for i in fresh)]
        lines.append(f"saved: {project.root.path.resolve()}")
        return {"output": "\n".join(line for line in lines if line)}

    def op_board(self, request):
        self.require_document()
        dry_run = request.get("dry_run") is True
        board = self.root()[0].with_suffix(".kicad_pcb")
        foreign = board.exists() and self._foreign(board)
        if foreign and not dry_run and not self.upgrade:
            version, saved, ours = foreign
            raise OpError(f"{board.name} is in file format {version}, saved by {saved}; a save rewrites it in that of "
                          f"KiCad {ours}, which {saved} cannot open. Pass dry_run, or reopen with upgrade: true when "
                          "the user has agreed")
        try:
            lines, ok = self.project.sync_board(dry_run, request.get("delete_extra") is True)
        except ValueError as e:
            raise OpError(str(e)) from None
        if not ok:
            raise OpError("\n".join(lines))
        return {"output": "\n".join(lines)}

    def op_shutdown(self, request):
        self.close()
        return {"output": "stopped"}

    def handle(self, request):
        self.notes = []
        result = {}
        op = request.get("op")
        handler = getattr(self, f"op_{op}", None) if isinstance(op, str) else None
        try:
            if handler is None:
                raise OpError(f"unknown op {op!r}")
            result = handler(request)
            ok, output = True, result.get("output", "")
        except (OpError, runtime.ProjectBusyError, bootstrap.SetupError) as e:
            ok, output = False, str(e)
        except Exception:
            ok, output = False, traceback.format_exc()
        response = {"id": request.get("id"), "ok": ok, "output": "\n".join([*self.notes, output]).strip(),
                    "images": result.get("images", []) if ok else [], "state": self.state()}
        if "fingerprint" in result:
            response["fingerprint"] = result["fingerprint"]
        return response


def main():
    with contextlib.suppress(OSError):
        os.setsid()  # terminal signals aimed at omp's process group reach neither the daemon nor its server
    protocol = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)  # stray prints and C-level writes go to stderr
    try:
        current = bootstrap.load_current()
    except bootstrap.SetupError as e:
        print(e, file=sys.stderr)
        return 1
    schematic.bind(current["bindings"])
    session = Session(current)
    schematic._live = session
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, _stop)
        while line := sys.stdin.readline():
            if not line.strip():
                continue
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("not an object")
            except ValueError as e:
                request = {"op": None}
                response = {"id": None, "ok": False, "output": f"bad request: {e}", "images": [],
                            "state": session.state()}
            else:
                response = session.handle(request)
            try:
                protocol.write(json.dumps(response) + "\n")
            except OSError:  # omp is gone
                break
            if request.get("op") == "shutdown":
                break
    except _Stop:
        pass
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
