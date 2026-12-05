# KiCad 11 IPC API: analysis of the nightly AppImage

Subject: `kicad-nightly-10.99.0.6860.gbdd2930d2b-x86_64.AppImage` (KiCad `10.99.0-6860-gbdd2930d2b`, source commit
`bdd2930d2be6000ed615d81deff253bbafd414bb`). Analysis date: 2026-11-21. Only this build and its matching source were
used; no other KiCad installation.

Later build: `10.99.0-7200-g88ed4ce40d` (2026-12-04). The plugin's design corpus and daemon check pass on it; its API
differences from `6860` (forward and back annotation added, cross-probe moved to `kiapi.internal`) are in
[03](03-command-reference.md#later-builds).

## Verdict

The build is a workable base for headless, agent-driven schematic and PCB work using only the IPC API.

- `kicad-cli api-server` runs the IPC API server with no display and no GUI process.
- The headless server can create, open, edit, save, and close projects, schematics, boards, and library items.
- A complete flow ran end to end through the API alone: new schematic → placed and wired symbols → ERC → netlist
  → new board → netlist import → footprint placement → tracks, via, zone → zone fill → DRC → Gerber, drill, SVG,
  STEP, position, and raytraced render output. API DRC results matched `kicad-cli pcb drc` on the saved file.
- The legacy SWIG `pcbnew` Python module is not in this build: no legacy fallback.
- API-drawn schematics come out readable with little layout work. A small builder
  (`plugin/engine/kicaddy/schematic.py`) and a crop heuristic ([05](05-cropping-schematic-plots.md)) produced seven
  ERC-clean designs whose netlists matched their scripts' intent, one of them on a symbol generated from a pin table.
  In a head-to-head test it cost 1.7× fewer tokens and 1.8× less time than an agent free to draw any other way
  ([06](06-method-comparison-headphone-amp.md)).

Main limits: no routing commands (tracks are placed as raw geometry), no stackup write, no library-table editing,
and no selection, view, or `RunAction` commands in headless mode. See [04-workflows.md](04-workflows.md#gaps).

## Documents

| File | Content |
|---|---|
| [01-appimage-runtime.md](01-appimage-runtime.md) | What the AppImage contains, how to launch tools from it, configuration and library setup |
| [02-ipc-protocol.md](02-ipc-protocol.md) | Transport, envelope, status codes, server modes, document model, items, commits, tasks, jobs, client bindings |
| [03-command-reference.md](03-command-reference.md) | All 134 registered commands with headless availability; changes in later builds; declared-but-unimplemented commands; creatable item types |
| [04-workflows.md](04-workflows.md) | Verified end-to-end recipes, behaviors that differ from what the protos suggest, and gaps |
| [05-cropping-schematic-plots.md](05-cropping-schematic-plots.md) | Heuristic for cropping schematic plots to readable images (fit or tile), with results on four example designs |
| [06-method-comparison-headphone-amp.md](06-method-comparison-headphone-amp.md) | Time and token cost of the KiCad IPC method against a free-choice method, on the same headphone-amp task |
| [examples/minimal_client.py](examples/minimal_client.py) | Self-contained client: starts the headless server, reads a document, shuts down |
| [../plugin/](../plugin/) | The `kicaddy` plugin (0.7.0): `bin/kicaddy` (`doctor` resolves the chosen KiCad and sets up cached bindings, pinned venv, isolated config, and warns when the build is not on the tested-builds list `engine/kicaddy/tested_builds.json`; `run`, `pins`, `symbol` (pin tables, or `--copy` of library symbols), `copy` (a project into a new directory), `bom`, `board`, `config`, `view`, `sweep`), the engine (`engine/kicaddy/`: runtime, project and schematic builder `schematic.py` with hierarchical sheets, net classes, automatic junctions, per-sheet power-symbol numbering, text boxes and section frames, a layout lint (overlaps, text boxes and tables included, text over a symbol's own lines and pin names, wires over pins; text sizes cached per KiCad build), a read model of existing projects (text boxes, frames and tables included) with move/remove/rename and note-editing operations, library symbol edits whose placed symbols follow, and a board sync from the schematic (`UpdateBoardFromSchematic`, KiCad 10.99.0-7200 or later), geometry `sch_geometry.py`, netlist diff and declared-change check `netdiff.py`, pin-table symbol generator `symbols.py`, crop tool `crop.py`, session daemon `daemon.py`), the omp / pi extension (`extension/index.ts`: build, open (or open a copy), query, render (sheet crops, at most 4 returned as images, or one region), edit-batch, and board-sync tools on a server kept warm per session, edits of built or opened projects checked against a declared netlist change and undone with `RevertDocument` when dropped, optionally strict about new ERC and LINT lines, an edit guard, `/kicaddy`), and the `kicaddy` skill (`SKILL.md`: the single-sheet workflow through one image review; five reference files beside it, read when the task needs them: editing an existing project and its library symbols, custom symbols, hierarchical sheets, a circuit check with kicad-happy's simulator, BOM, board sync and kicad-happy handoff; a one-sheet and a two-sheet example). Installable from the repository's marketplace catalog, [`../.omp-plugin/marketplace.json`](../.omp-plugin/marketplace.json) |
| [../schematics/](../schematics/) | Example designs on the builder: NE555 blinker, buzzer, AM radio, 16-bit SRAM, headphone amp, the headphone amp as a three-sheet project (`headphone_amp_hier`), and a Daisy Seed3 demo on a generated project symbol library (`daisy_seed3`). The KiCad files are tracked; the plots (PNG, SVG, PDF, crops) are git-ignored and written by `kicaddy run` |
| [../tools/](../tools/) | Repository tools, not shipped: `corpus.py` rebuilds every `schematics/*/build.py` and the skill's two-sheet example (its project and each sheet's bench) into a temporary directory on the configured KiCad, or with `--latest` on the newest nightly downloaded into `~/.cache/kicaddy-nightly/`, and with `--record` adds the build to the tested-builds list; `daemon_check.py` runs the session daemon through build (with the `--out` library hint), query (with body and field geometry, one sheet, `lint` and `items` with text boxes, frames and tables), render (sheet crops, more than 4 counted per sheet instead of returned, regions that keep a cut text box whole, nothing written into an opened project), edit batches (the split hint, `strict`), part flags, field angle and alignment, named rails, power references per sheet, note and text-box edits, LINT inside text boxes and tables and over a symbol's own pin names, the file-format gate, board sync, project copies, library symbol edits and `kicaddy symbol --copy`, a library reloaded after its file appeared, and no lock file after shutdown in a temporary directory; `clean/run.sh` installs the plugin from the marketplace catalog in a clean container with only a KiCad AppImage, configures it, builds the NE555 example and its BOM, and smoke-tests it on upstream pi |

## Evidence labels

- **[live]**: observed against the running headless server from this AppImage.
- **[src]**: read from KiCad source at the matching commit; not executed here.

Unlabelled statements in the protocol and workflow documents are **[live]**.

## Milestone labels

`M1`–`M8` in these documents name the stages in which the plugin was built: M1 runtime bootstrap (`doctor`),
M2 installable plugin with the skill, M3 builder completeness and layout lint, M4 projects and hierarchy,
M5 custom symbols, M6 extension with a session server, M7 editing schematics the plugin did not author,
M8 hardening and release.

## Numbers

| Measure | Value |
|---|---|
| Commands with a registered handler | 134 |
| of which usable in headless mode | 116 fully, 2 partly |
| of which exercised successfully here | 63 |
| Commands declared in the protos with no handler | 8 |
| Server start to socket ready | about 0.5 s extracted, about 1.2 s via the AppImage mount |
| Typical request round trip | about 10 ms |

## Running the examples

The `schematics/` scripts run on the runtime set up by `python3 plugin/bin/kicaddy doctor` (chosen KiCad resolved,
bindings generated and cached per KiCad build, pinned venv, isolated `KICAD_CONFIG_HOME`, all under
`~/.cache/kicaddy/`); run them with `python3 plugin/bin/kicaddy run schematics/<design>/build.py`.
