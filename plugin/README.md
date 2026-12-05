# kicaddy

Headless KiCad schematic building for pi / oh-my-pi agents. An agent writes
a Python `build.py` that places library symbols and wires them by pin, optionally split into hierarchical sheets
(one build function per sheet); kicaddy runs it against KiCad's IPC API (`kicad-cli api-server`, no GUI), saves a
KiCad project (`.kicad_pro`, every `.kicad_sch`, net classes, an empty `.kicad_pcb` created once, project-local
library tables, `datasheets/` and `analysis/` for kicad-happy), checks the netlist against the nets the script
declares, runs ERC and a layout lint (overlapping symbols and text, text over a symbol's own lines, wires over
pins), and, when all three pass, plots PNG/SVG plus a cropped PNG per sheet the agent can read, and one
multi-page PDF (a failing build removes the plots of an earlier one). Parts missing from the stock libraries get
a symbol generated from a pin table (JSON) into a project library. Through the omp extension, existing projects
(built or not) can be edited in batches whose netlist change is checked against the change the agent declares,
project library symbols changed with their placed parts following (stock symbols are copied into a project library
first), a project opened as a copy, and the board updated from the schematic (footprints and pad nets, KiCad
10.99.0-7200 or later).

The plugin ships:

- `bin/kicaddy`: the command line (stdlib Python; the runtime it sets up lives in its own venv).
- `engine/kicaddy/`: the engine (runtime bootstrap, IPC client, schematic builder and read model of existing
  projects, schematic geometry and lint, netlist diff, pin-table symbol generator, crop tool, and the session daemon
  behind the extension).
- `extension/index.ts`: the omp / pi extension: tools on a KiCad server kept warm per session, a guard on the
  schematic files it holds open, and `/kicaddy`.
- `skills/kicaddy/`: the `kicaddy` skill (`SKILL.md`: a single-sheet build from stock symbols), five reference
  files it names and an agent reads when the task needs them (`edit.md`, `custom-symbols.md`, `hierarchy.md`,
  `circuit-check.md`, `bom-handoff.md`), worked examples (one sheet; two sheet modules with a bench for each
  sheet), and an example pin table.

## Prerequisites

- `python3` 3.9 or later.
- [`uv`](https://docs.astral.sh/uv/) (creates the pinned venv).
- `git`, and network access on the first `doctor` for each KiCad build (fetches the API protos of that build).
- A KiCad **10.99 nightly** or later. Stable 10.0.x has no `kicad-cli api-server`.

## Platforms

| Platform | Status |
|---|---|
| Linux | tested (Arch Linux with the nightly AppImage, and a clean Debian 12 container with only an extracted AppImage) |
| macOS | expected to work, untested |
| Flatpak KiCad | supported, untested |
| Windows | not supported |

## Install

oh-my-pi, from the marketplace catalog of the GitHub repository (`.omp-plugin/marketplace.json`):

```sh
omp plugin marketplace add jimbattin/kicaddy
omp plugin install kicaddy@kicaddy
```

Below, `<clone>` is a clone of `https://github.com/jimbattin/kicaddy` (`omp plugin marketplace add <clone>` adds
the catalog from it instead).

or linked to a working copy:

```sh
omp plugin link <clone>/plugin
```

Upstream pi (smoke-tested: tools, guard, and commands with a scripted model):

```sh
pi install <clone>/plugin
```

Then set up the runtime once (or let the agent do it from the skill):

```sh
python3 <clone>/plugin/bin/kicaddy doctor
```

## KiCad nightly AppImage

```sh
python3 <clone>/plugin/bin/kicaddy config kicad /path/to/kicad-nightly-….AppImage
```

A symlink to the AppImage works too, and is recommended: point the config at a stable symlink
(e.g. `~/.local/bin/kicad-nightly`) and re-point the symlink on updates. kicaddy notices the change and asks for a
new `doctor`.

The AppImage needs FUSE. Without FUSE, run `<AppImage> --appimage-extract`, which extracts into `./AppDir`, and
point the config at that directory; kicaddy uses its `bin/kicad-cli`.

## Choosing KiCad

A KiCad choice is one of:

| Choice | Meaning |
|---|---|
| `system` | `kicad-cli` on `PATH`, else `/usr/bin/kicad-cli`, `/usr/local/bin/kicad-cli` (Linux) or `/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli`, `/Applications/KiCad.app/Contents/MacOS/kicad-cli` (macOS) |
| `flatpak`, `flatpak:<APP_ID>` | the Flatpak app (default `org.kicad.KiCad`) |
| any other value | a path: a KiCad AppImage (or a symlink to one), a `kicad-cli` binary, an install directory (`bin/kicad-cli` or `kicad-cli` inside), or an app bundle (`KiCad.app`, or a directory holding it) |

Precedence, first set wins: `doctor --kicad <choice>` > `KICADDY_KICAD` > config file > `system`.

The config file is `${XDG_CONFIG_HOME:-~/.config}/kicaddy/config.json`; `kicaddy config kicad <choice>` validates
the choice and writes it there. `--kicad` and `KICADDY_KICAD` override it for one `doctor` run without changing it.

## doctor

`kicaddy doctor [--kicad CHOICE] [--refresh]` checks, in order, and stops at the first failure:

| Check | What it does |
|---|---|
| `platform` | Linux or macOS |
| `kicad` | resolves the choice to a `kicad-cli` launcher |
| `api-server` | reads the KiCad version, requires `kicad-cli api-server`, and finds the build's source commit (or its release tag) |
| `tested` | not a check: `warn` when this KiCad build is not on the plugin's tested-builds list (`engine/kicaddy/tested_builds.json`, the builds the design corpus was rebuilt on), `ok` when it is |
| `config` | an isolated `KICAD_CONFIG_HOME` with the stock library tables, so your own KiCad settings are untouched |
| `venv` | a pinned venv (pynng, protobuf, grpcio-tools, Pillow), created with `uv` |
| `bindings` | Python bindings generated from the `api/proto` tree of that KiCad build |
| `server` | starts the headless server, checks version, settings directory, and libraries, and builds, saves, and reads back the netlist of a two-resistor schematic |

`--refresh` rebuilds the venv and bindings even if cached. On success doctor records the runtime and prints the
`cli:` line to use. Afterwards, `run`, `pins`, `symbol`, `bom`, `view`, and `env` refuse to start if the KiCad file (or
Flatpak commit) changed, or if the config file's `kicad` changed, until doctor runs again.

Locations:

| What | Where |
|---|---|
| cache (venv, bindings, isolated KiCad config, `current.json`, text sizes for LINT per KiCad build in `text-extents/`, region renders) | `$KICADDY_CACHE`, else `${XDG_CACHE_HOME:-~/.cache}/kicaddy` |
| server sockets and project locks | `$XDG_RUNTIME_DIR/kicaddy`, else `/tmp/kicaddy-<uid>` |
| config | `${XDG_CONFIG_HOME:-~/.config}/kicaddy/config.json` |

## CLI

| Command | What it does |
|---|---|
| `kicaddy doctor [--kicad CHOICE] [--refresh]` | set up and check the runtime |
| `kicaddy config kicad [CHOICE]` | show the KiCad choice and its source, or validate and save one |
| `kicaddy run SCRIPT [ARGS…]` | run a Python script (a design `build.py`) on the runtime's venv, with the engine importable |
| `kicaddy pins LIB:SYM… [--dir PROJECT]` | print pin offsets, each unit's body box, and the Reference and Value field positions (grid units, Y down, rotation 0) of library symbols; `--dir` adds the project's `sym-lib-table`. An id that does not exist gets a `not found:` line with the closest names, and the exit status is 1 |
| `kicaddy symbol [TABLE.json…] [--copy LIB:NAME LIBRARY:NAME]… --dir PROJECT` | write pin-table JSON files, or copies of library symbols (a stock one, say, to edit it; a derived symbol comes with the symbols it is derived from, under their own names), into a project symbol library, register it in `sym-lib-table`, and print the pin offsets |
| `kicaddy copy PROJECT DEST` | copy a project's directory (without version-control data, backups and lock files) into a new or empty directory; library table rows pointing outside the project are made absolute in the copy |
| `kicaddy env` | print shell exports: `KICADDY_PYTHON`, `KICADDY_KICAD_PATH`, `KICAD_API_BINDINGS`, `KICAD_CONFIG_HOME` |
| `kicaddy view FILE` | open a schematic in eeschema on the isolated KiCad config (your own settings stay untouched; the first launch shows KiCad's startup wizard once) |
| `kicaddy sweep` | stop `api-server`s whose kicaddy process was killed, and remove their socket directories |
| `kicaddy bom PROJECT [-o FILE]` | write a grouped BOM CSV (Reference, Value, Footprint, Qty, MPN, Manufacturer, Datasheet, DNP; one row per Value, Footprint, MPN, and DNP state) of a saved project (directory, `.kicad_pro`, or root `.kicad_sch`) with `kicad-cli sch export bom`; default `<root stem>_bom.csv` next to the root sheet |
| `kicaddy board PROJECT [--dry-run] [--delete-extra] [--upgrade]` | update a saved project's board (`<name>.kicad_pcb`) from its schematic with KiCad's `UpdateBoardFromSchematic` (KiCad 10.99.0-7200 or later): footprints added for new symbols, values, fields and footprints changed, pad nets set; `--delete-extra` also removes footprints no symbol places. Prints the footprints added, removed and changed and KiCad's errors; saves nothing with `--dry-run` or on an error (a part without a footprint, a footprint KiCad cannot find; exit status 1). A board saved by another KiCad release needs `--upgrade`. Fails as busy while a session holds the project: use `kicaddy_board` there |

`kicaddy` here means `python3 <clone>/plugin/bin/kicaddy`.

## Using the skill

Ask the agent to draw or build a schematic; the `kicaddy` skill tells it to look up pin offsets, write a pin table
and run `kicaddy symbol` for any part the stock libraries lack, write `build.py` in your project directory, build it
until the netlist matches and ERC and the layout lint are clean, and review each sheet's cropped PNG. With the
extension it does this through the tools below; without it, it runs `kicaddy doctor` first and builds with
`kicaddy run build.py`. If `doctor` fails at `kicad` or `api-server`, the agent asks which KiCad nightly to use and
saves your answer with `kicaddy config kicad`.

## omp extension

With the plugin linked into omp (or installed in pi), each session gets a daemon (`kicaddy daemon`, started on the
first tool call) that keeps one `kicad-cli api-server` running for the session's project, and stops it when the
session ends or omp exits. A session start also runs `kicaddy sweep`, which stops servers left by a killed session.
A tool call the user aborts that is still running 5 s later stops the daemon; the next call starts a new one.

omp lists these tools as commands of its `bash` tool (`kicaddy_build build.py --out DIR`, `kicaddy_edit -j '{…}'`);
pi exposes them as tools.

| Tool | What it does |
|---|---|
| `kicaddy_build` | run a design `build.py` (`script`, optional `out` directory) on the warm server: same output and files as `kicaddy run` |
| `kicaddy_open` | open an existing project (directory, `.kicad_pro`, root `.kicad_sch`) for query, render, and edit; a project saved by another KiCad release opens for query and render only, until `upgrade: true` is passed. `copy_to` (a new or empty directory) copies the project there, as `kicaddy copy`, and opens the copy, editable; the original is not opened |
| `kicaddy_query` | placed symbols (with `refs`: those symbols with their pin points, body box and fields), nets, ERC, or LINT of the open project, each limited to one sheet with `sheet`; `items`: the power symbols, wires, junctions, no-connects, labels, notes, text boxes, frames and tables of a sheet, or of one `net` on it; library pin offsets, body boxes and field positions (`lib_ids`), with or without an open project; `dir` (or, with nothing open, the session directory) supplies the project's `sym-lib-table` for `lib_ids` |
| `kicaddy_render` | cropped PNGs of every sheet (or one), up to 4 returned as images, above that the number per sheet instead; with `around` (references) or `box` (`[x0, y0, x1, y1]` in grid units), one image of that region; an `around` region grows to keep whole the parts, labels, notes, text boxes, tables and sheet boxes at its edge |
| `kicaddy_edit` | builder calls on the open project (built or opened) as one batch, plus moving, removing, and changing items already in it (`s.move`, `s.remove`, `s.remove_wire`, `s.remove_label`, `s.remove_no_connect`, `s.note_text`, `s.remove_note`, `s.field(..., text=, angle=, justify=)`, `s.flags`, `project.rename_net`) and symbols of project libraries (`project.library_symbol`, below); reports the netlist change and the ERC and LINT issues it added. `expect` declares the netlist change (required for opened projects); a batch whose change differs is dropped and every sheet read again from its saved file (KiCad's `RevertDocument`), and so is a batch that adds an ERC violation or a LINT line when `strict: true` is passed. Any exception, or `exit()`, drops the batch and leaves the document unchanged; a committed batch is saved (for a built project not into `build.py`; a rebuild discards it) |
| `kicaddy_board` | update the open project's board from its schematic, as `kicaddy board` (`dry_run`, `delete_extra`); the board is read from its file and closed again, so changes made to it in KiCad are kept. A board saved by another KiCad release is refused unless `dry_run`, or the project was opened with `upgrade: true` |

In a `kicaddy_edit` batch, `project.library_symbol("mylib:Name")` changes a symbol of a writable (project) library: `print()` lists its pins and fields; `pin(number, name=, type=, at=, side=, length=, visible=)`, `add_pin` (single-unit symbols), `remove_pin`, and `field(name, text)` save each change to the library file. When the batch commits, the placed symbols of it on every sheet move to the new version; `expect` declares pins they gain or lose with `add_pins` and `remove_pins`. A dropped batch writes the library files back. Stock libraries are read-only: copy a symbol into a project library with `kicaddy symbol --copy` first. A library row that could not load when the project opened (its file missing or broken) is reloaded when a batch needs it.

For a project opened with `kicaddy_open`, nothing is written into the project by open, query, or render: the images go to kicaddy's cache (`~/.cache/kicaddy/renders/`). While it is open KiCad holds `~<name>.kicad_pro.lck` in the project directory and removes it on close; `.kicad_prl` appears only with a committed `kicaddy_edit` batch.

While a project is open, the agent's `edit`/`write` calls on its `.kicad_sch`/`.kicad_pro` files are blocked.

KiCad saves only its own file format. A project last saved by another release (stable 10.0, say) opens for `kicaddy_query` and `kicaddy_render`, which change nothing; `kicaddy_open` prints a `file format:` line and `kicaddy_edit` is refused. With `upgrade: true` the first committed batch rewrites every sheet in the nightly's format, which the earlier release can no longer open; `copy_to` opens a copy instead, so the original stays usable there.

| Command | What it does |
|---|---|
| `/kicaddy config [CHOICE]` | show the KiCad choice, or set it and run `doctor` |
| `/kicaddy doctor` | stop the session's server and run `doctor` |
| `/kicaddy status` | daemon and server pids, open project, edit batches, KiCad version |
| `/kicaddy view [FILE]` | open the file (default: the open project's root sheet) in eeschema |
