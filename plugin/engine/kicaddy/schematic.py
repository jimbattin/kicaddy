"""Headless schematic builder on the KiCad IPC API: the engine behind a design's `build.py`.

A design script defines `build(sch)` that places symbols and wires on a grid, and returns the nets it
expects; `run()` does the rest: headless server, save, connectivity check, ERC, plots, cropped PNG.

    def build(sch):
        sch.symbol("R1", "Device:R", (40, 30), value="10k")
        sch.power("GND", (40, 36))
        sch.wire("R1.2", (40, 36))
        return [{"R1.2"}]  # expected nets as sets of "REF.PIN"; power-symbol pins are ignored

    if __name__ == "__main__":
        sys.exit(run(build, "my_design", page="A4", title="My design"))

Coordinates are in units of the 1.27 mm connection grid, Y down. A point given as "REF.PIN" resolves
to that pin's connection point (pin number, not name). `kicaddy pins Lib:Sym ...` prints pin offsets,
body boxes and default field anchors in grid units for planning a layout; `kicaddy symbol TABLE.json --dir DIR`
writes a custom symbol from a pin table into the project's library (symbols.py) and prints its offsets.

Methods: `symbol` (rotation, mirror, value, footprint, datasheet, user fields such as MPN), `field` (move,
show, turn, align, or change the text of a field), `flags` (do not populate, exclude from the BOM or the board),
`power` (any rail name with `symbol=`), `wire`, `label`, `global_label`, `hier_label`, `no_connect`, `note`,
`text_box` (text KiCad wraps in a frame), `rectangle` (a section frame), `junction` for a deliberate four-way dot,
`sheet` (a child sheet drawn by its own build function, with sheet pins from its hierarchical labels), and
`net_class`. `Project` holds what the sheets share and writes the project scaffold (.kicad_pro, empty board,
library tables, datasheets/ and analysis/); `run()` builds into it.
`Project.open` loads an existing project into the same model (`Schematic.load`, text boxes, frames and tables
included), where an edit batch may also `move`, `remove`, `remove_wire`, `remove_label`, `remove_no_connect`,
`note_text`, `remove_note` items already in the document and `Project.rename_net`, and change a project library's
symbol (`Project.library_symbol`, LibrarySymbol: pins and fields; the placed symbols follow). `commit` adds junctions
where KiCad's rule finds 3+ wire directions or pins meeting (sch_geometry.junctions) and deletes the dots an edit
leaves without one. `lint` reports overlapping bodies and text, fields over their own symbol's drawing, and wires
crossing pins, bodies, and text (sch_geometry.lint); a text box counts as text with its frame as the box.

Requires the runtime set up by `kicaddy doctor`; run a design script with `kicaddy run build.py [--out DIR]`.
"""

import argparse
import contextlib
import copy
import importlib
import json
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import bootstrap, crop, runtime, sch_geometry, symbols

GRID_MM = 1.27
PLOT_DPI = 300  # source resolution for the cropped PNG; crop downsamples to fit
REGION_PAD = 12  # grid units kept around the parts of a region render
SHEET_DPI = 200  # full-sheet PNG

_proto = None  # namespace of generated modules, filled by bind()
_live = None  # the omp extension's session daemon (daemon.Session): run() builds on its warm server

PROJECT_STATE = ("pin_ids", "units", "auto", "libraries_ready", "net_classes", "files")  # edit-batch rollback
SHEET_STATE = ("pins", "placements", "_items", "_wires", "_labels", "_notes", "_graphics", "_tables", "_sheets",
               "_junctions", "_junctions_created", "_existing", "_no_connects", "_updates", "_deletes", "_touched")
# KiCadObjectType names of the sheet items the model loads and the daemon fingerprints
ITEM_KINDS = ("KOT_SCH_SYMBOL", "KOT_SCH_LINE", "KOT_SCH_JUNCTION", "KOT_SCH_NO_CONNECT", "KOT_SCH_LABEL",
              "KOT_SCH_GLOBAL_LABEL", "KOT_SCH_HIER_LABEL", "KOT_SCH_TEXT", "KOT_SCH_SHEET", "KOT_SCH_TEXTBOX",
              "KOT_SCH_SHAPE", "KOT_SCH_TABLE")
BATCH_ERROR = "{} is not available in an edit batch; add it to build.py and rebuild"


def bind(bindings):
    """Load the generated bindings at `bindings` for this module."""
    global _proto
    _proto = runtime.load_bindings(bindings)
    return _proto


def _server(project_dir=None, paths=()):
    """Load bindings recorded by `kicaddy doctor` and start a locked server; `paths` are more directories the
    server reads (mounted under Flatpak)."""
    current = bootstrap.load_current()
    bind(current["bindings"])
    return runtime.server(current["launcher"], Path(current["config_home"]), project_dir, paths)


def _unit_items(definition, unit, body_style=1):
    """The children of a library symbol that `unit` (None: unit 1) draws in `body_style` (1: the normal body,
    2: De Morgan); those of unit 0 and of style 0 belong to every unit and style."""
    for child in definition.items:
        if child.HasField("unit") and child.unit.unit not in (0, unit or 1):
            continue
        if child.HasField("body_style") and child.body_style.style not in (0, body_style):
            continue
        yield child


def _pins(definition, unit, body_style=1):
    """Yield (pin, dx, dy), library offsets in grid units, for the pins of `unit` in `body_style`
    (_unit_items)."""
    for child in _unit_items(definition, unit, body_style):
        if child.item.Is(_proto.sch.SchematicPin.DESCRIPTOR):
            pin = _unpack(child.item, _proto.sch.SchematicPin)
            yield pin, pin.position.x_nm / 1e6 / GRID_MM, pin.position.y_nm / 1e6 / GRID_MM


def _grid(v):
    """nm -> grid units; an int when on the grid."""
    g = round(v / 1e6 / GRID_MM, 6)
    return int(g) if g == int(g) else g


def _point(vector):
    return (_grid(vector.x_nm), _grid(vector.y_nm))


def _unpack(item, kind):
    message = kind()
    item.Unpack(message)
    return message


def _spin(style):
    """SchematicLabelSpinStyle -> "left", "up", "right", "bottom"."""
    return _proto.sch.SchematicLabelSpinStyle.Name(style)[5:].lower()


def _shape(shape):
    """SchematicLabelShape -> a Schematic.SHAPES key; "passive" for the shapes the builder does not draw."""
    name = _proto.sch.SchematicLabelShape.Name(shape)
    return next((k for k, v in Schematic.SHAPES.items() if v == name), "passive")


def _shape_points(shape):
    """(x_nm, y_nm) points whose bounding box covers a library GraphicShape (arcs: start, mid, end)."""
    kind = shape.WhichOneof("geometry")
    g = getattr(shape, kind) if kind else None
    if kind in ("segment", "rectangle", "arc", "bezier"):
        names = {"segment": ("start", "end"), "rectangle": ("top_left", "bottom_right"),
                 "arc": ("start", "mid", "end"), "bezier": ("start", "control1", "control2", "end")}[kind]
        vectors = [getattr(g, n) for n in names]
    elif kind == "polygon":
        vectors = [v for polygon in g.polygons for node in polygon.outline.nodes
                   for v in ([node.point] if node.HasField("point") else [node.arc.start, node.arc.mid, node.arc.end])]
    elif kind in ("circle", "ellipse", "ellipse_arc"):
        c = g.center
        r = (math.hypot(g.radius_point.x_nm - c.x_nm, g.radius_point.y_nm - c.y_nm) if kind == "circle"
             else g.major_radius.value_nm)
        return [(c.x_nm - r, c.y_nm - r), (c.x_nm + r, c.y_nm + r)]
    else:
        return []
    return [(v.x_nm, v.y_nm) for v in vectors]


def _shape_strokes(shape):
    """((x_nm, y_nm), (x_nm, y_nm)) segments approximating the outline a library GraphicShape draws: arcs and
    beziers as chords through their points, circles and ellipses as 16-gons."""
    kind = shape.WhichOneof("geometry")
    g = getattr(shape, kind) if kind else None
    if kind == "rectangle":
        (x0, y0), (x1, y1) = (g.top_left.x_nm, g.top_left.y_nm), (g.bottom_right.x_nm, g.bottom_right.y_nm)
        chains = [[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]]
    elif kind in ("segment", "arc", "bezier"):
        chains = [_shape_points(shape)]
    elif kind == "polygon":
        chains = [[(v.x_nm, v.y_nm) for node in polygon.outline.nodes
                   for v in ([node.point] if node.HasField("point") else [node.arc.start, node.arc.mid, node.arc.end])]
                  for polygon in g.polygons]
    elif kind in ("circle", "ellipse", "ellipse_arc"):
        (x0, y0), (x1, _) = _shape_points(shape)
        cx, cy, r = (x0 + x1) / 2, y0 + (x1 - x0) / 2, (x1 - x0) / 2
        chains = [[(cx + r * math.cos(k * math.pi / 8), cy + r * math.sin(k * math.pi / 8)) for k in range(17)]]
    else:
        return []
    return [(a, b) for chain in chains for a, b in zip(chain, chain[1:]) if a != b]


def _body_box(definition, unit):
    """(x0, y0, x1, y1) in library grid units around the shapes `unit` draws in the normal body style, or None
    when it draws none (the supply unit of an op-amp): the body LINT checks."""
    shape = _proto.sch.SchematicGraphicShape
    points = [point for child in _unit_items(definition, unit) if child.item.Is(shape.DESCRIPTOR)
              for point in _shape_points(_unpack(child.item, shape).shape)]
    if not points:
        return None
    xs, ys = [x / 1e6 / GRID_MM for x, _ in points], [y / 1e6 / GRID_MM for _, y in points]
    return (min(xs), min(ys), max(xs), max(ys))


def _justify(text):
    """"left", "center", or "right": the stored horizontal alignment of a Text."""
    en = _proto.enums
    return {en.HA_LEFT: "left", en.HA_RIGHT: "right"}.get(text.attributes.horizontal_alignment, "center")


def _xy(point):
    """"(x, y)" of a grid point, to 0.01 unit."""
    return f"({round(point[0], 2) + 0.0:g}, {round(point[1], 2) + 0.0:g})"


def _graphic_line(shape):
    """The `kicaddy_query items` line of a sheet-level GraphicShape: kind, bounding box, a rectangle's line
    style, a polygon's point count."""
    kind = shape.WhichOneof("geometry") or "shape"
    points = [(x / 1e6 / GRID_MM, y / 1e6 / GRID_MM) for x, y in _shape_points(shape)]
    if not points:
        return kind
    xs, ys = [x for x, _ in points], [y for _, y in points]
    line = f"{kind} {_xy((min(xs), min(ys)))}-{_xy((max(xs), max(ys)))}"
    if kind == "rectangle":
        line += " " + _proto.enums.StrokeLineStyle.Name(shape.attributes.stroke.style)[4:].lower()
    elif kind == "polygon":
        line += f" {len(points)} points"
    return line


def _table_box(table):
    """(x0, y0, x1, y1) in grid units around the cells of a table, or None for one without cells."""
    corners = [_point(v) for c in table.cells for v in (c.text_box.textbox.top_left, c.text_box.textbox.bottom_right)]
    if not corners:
        return None
    xs, ys = zip(*corners)
    return (min(xs), min(ys), max(xs), max(ys))


def _table_line(table, box):
    """The `kicaddy_query items` line of a table: the box around its cells (_table_box), columns, cells."""
    span = f" {_xy(box[:2])}-{_xy(box[2:])}" if box else ""
    return f"table{span} {table.column_count} columns, {len(table.cells)} cells"


@dataclass
class _Placement:
    """One placed symbol item (each unit of a multi-unit symbol is its own item)."""
    name: str  # R1, or U1A, U1B, ... for multi-unit symbols
    ref: str
    unit: int
    origin: tuple  # grid point
    rotation: int
    mirror: object  # None, "x", "y"
    instance: object  # SchematicSymbolInstance, definition cleared
    definition: object  # SchematicSymbol
    pins: dict  # pin number -> grid point
    # True until commit() sends the instance. Every new symbol goes through UpdateItems once: one placed by
    # PlaceSymbolFromLibrary alone has pins the server's junction cleanup does not see, and the cleanup then
    # deletes every junction dot that depends on them (observed headless, KiCad 10.99.0-6860).
    dirty: bool = True
    existing: bool = False  # loaded from the document (Schematic.load), not placed by this batch


@dataclass
class _Note:
    """A text (SchematicText) or a text box (SchematicTextBox) on a sheet."""
    at: tuple  # the text's anchor, or the box's top-left corner: the point note_text() and remove_note() take
    item: object  # the proto; a new one is also in Schematic._items until commit
    existing: bool = False  # loaded from the document


SHEET_SIDES = {"left": "SHS_LEFT", "right": "SHS_RIGHT", "top": "SHS_TOP", "bottom": "SHS_BOTTOM"}
SHEET_PIN_SPIN = {"left": "right", "right": "left", "top": "bottom", "bottom": "up"}  # text inside the box (probed)


@dataclass
class _SheetBox:
    """One child sheet drawn on its parent."""
    name: str
    box: tuple  # (x0, y0, x1, y1) grid
    pins: dict  # label -> (point, spin, shape)
    fields: list  # Text protos: Sheetname, Sheetfile


MANDATORY = {"Reference": "reference_field", "Value": "value_field", "Footprint": "footprint_field",
             "Datasheet": "datasheet_field", "Description": "description_field"}

# builder argument -> (SchematicSymbolAttributes field, word in query and batch output)
FLAGS = {"dnp": ("do_not_populate", "dnp"), "exclude_from_bom": ("exclude_from_bill_of_materials", "no-bom"),
         "exclude_from_board": ("exclude_from_board", "no-board")}


def _flags(**given):
    """{SchematicSymbolAttributes field: bool} of the part flags that are not None."""
    for name, value in given.items():
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"{name} must be True, False, or None, not {value!r}")
    return {FLAGS[name][0]: value for name, value in given.items() if value is not None}


def flag_text(instance):
    """"dnp no-bom no-board": the part flags set on a symbol instance, "" for none."""
    return " ".join(word for field, word in FLAGS.values() if getattr(instance.attributes, field))


def _pack(message):
    from google.protobuf import any_pb2

    packed = any_pb2.Any()
    packed.Pack(message)
    return packed


def _check(results, request_status, what):
    """Raise unless an item request and each of its item results succeeded."""
    t = _proto.types
    if request_status != t.IRS_OK:
        raise RuntimeError(f"{what}: {t.ItemRequestStatus.Name(request_status)}")
    for r in results:
        if r.status.code != _proto.editor.ISC_OK:
            raise RuntimeError(f"{what}: {r.status}")


def get_netlist(api, document, pin_ids):
    """[(net name, {"REF.PIN", ...})] over the whole hierarchy of `document`; pins missing from `pin_ids`
    (KIID -> "REF.PIN"), power-symbol and flag pins dropped."""
    response = api(_proto.sch_cmd.GetSchematicNetlist(document=document, types=[_proto.enums.KOT_SCH_PIN]))
    nets = []
    for net in response.nets:
        members = {pin_ids[i.value] for s in net.sheets for i in s.items if i.value in pin_ids}
        members = {m for m in members if not m.startswith("#")}
        if members:
            nets.append((net.name, members))
    return sorted(nets, key=lambda n: n[0])


def run_erc(api, document):
    """ERC violations over every sheet of `document`'s hierarchy."""
    tasks = _proto.tasks
    token = api(_proto.sch_tasks.StartErcTask(document=document)).token
    while (status := api(tasks.GetTaskStatus(token=token))).state == tasks.TS_RUNNING:
        time.sleep(0.05)
    if status.state != tasks.TS_COMPLETED:
        raise RuntimeError(f"ERC task: {tasks.TaskState.Name(status.state)} {status.error_message}")
    return list(api(_proto.sch_tasks.GetErcTaskResult(token=token)).violations)


# Routine lines of KiCad's Update PCB from Schematic report: what it does to each footprint and net. The rest are
# the errors and warnings it counts, and anything it says that this list does not know.
BOARD_ROUTINE = ("Processing ", "Add ", "Added ", "Change ", "Changed ", "Update ", "Updated ", "Connect ",
                 "Connected ", "Reconnect ", "Reconnected ", "Disconnect ", "Disconnected ", "Remove ", "Removed ",
                 "Footprint of ", "Total warnings")
BOARD_LIST = 40  # names or changes one line of a board sync report shows


def saved_release(path, full_version):
    """(format version, "KiCad 10.0", "10.99") when the KiCad file at `path` was last saved by another release
    than the running one (`full_version`), else None. KiCad saves only its own file format."""
    head = Path(path).read_text(errors="replace")[:2000]
    saved = re.search(r'\(generator_version "([^"]*)"\)', head)
    ours = ".".join(full_version.split(".")[:2])
    if saved and saved[1] == ours:
        return None
    version = re.search(r"\(version (\d+)\)", head)
    return (version[1] if version else "unknown", f"KiCad {saved[1]}" if saved else "another KiCad release", ours)


def board_footprints(api, board):
    """{ref: {"value", "footprint" ("Lib:Name"), "fields" ({name: text}: Datasheet, Description, user fields),
    "flags" ("dnp no-bom"), "pads" ({pad number: net name})}} of the footprints on the open `board`."""
    bt = importlib.import_module("board.board_types_pb2")
    found = {}
    header = _proto.types.ItemHeader(document=board)
    for item in api(_proto.editor.GetItems(header=header, types=[_proto.enums.KOT_PCB_FOOTPRINT])).items:
        f = _unpack(item, bt.FootprintInstance)
        pads, fields = {}, {"Datasheet": f.datasheet_field.text.text.text,
                            "Description": f.description_field.text.text.text}
        for child in f.definition.items:
            if child.Is(bt.Pad.DESCRIPTOR):
                pad = _unpack(child, bt.Pad)
                pads[pad.number] = pad.net.name
            elif child.Is(bt.Field.DESCRIPTOR):
                field = _unpack(child, bt.Field)
                fields[field.name] = field.text.text.text
        a, lib = f.attributes, f.definition.id
        found[f.reference_field.text.text.text] = {
            "value": f.value_field.text.text.text, "footprint": f"{lib.library_nickname}:{lib.entry_name}",
            "fields": fields, "pads": pads,
            "flags": " ".join(n for n, on in (("dnp", a.do_not_populate), ("no-bom", a.exclude_from_bill_of_materials))
                              if on)}
    return found


def _changes(old, new):
    """'key a -> b' for each key of two dicts whose value differs; '-' for a missing one."""
    return [f"{k} {old.get(k) or '-'} -> {new.get(k) or '-'}" for k in sorted(old.keys() | new.keys(), key=_ref_order)
            if old.get(k) != new.get(k)]


def _ref_order(ref):
    """Sort key: R2 before R10."""
    m = re.fullmatch(r"(.*?)(\d+)", ref)
    return (m[1], int(m[2])) if m else (ref, -1)


def _listed(label, items, sep=" "):
    """'  label: a b c', at most BOARD_LIST items and the number left out."""
    more = f" (and {len(items) - BOARD_LIST} more)" if len(items) > BOARD_LIST else ""
    return f"  {label}: {sep.join(items[:BOARD_LIST])}{more}"


def board_changes(before, after, from_schematic):
    """Report lines of the footprints `after` adds, removes, and changes against `before` (board_footprints),
    and of those on it that `from_schematic` (the references the schematic puts on the board) lacks."""
    added = sorted(after.keys() - before.keys(), key=_ref_order)
    removed = sorted(before.keys() - after.keys(), key=_ref_order)
    changed, refs = [], set()
    for ref in sorted(before.keys() & after.keys(), key=_ref_order):
        old, new = before[ref], after[ref]
        found = [f"{key} {old[key] or '-'} -> {new[key] or '-'}" for key in ("value", "footprint", "flags")
                 if old[key] != new[key]]
        found += [f"{label} {', '.join(c)}" for label, c in (("fields", _changes(old["fields"], new["fields"])),
                                                              ("pad nets", _changes(old["pads"], new["pads"]))) if c]
        if found:
            refs.add(ref)
            changed.append(f"{ref} {', '.join(found)}")
    lines = [f"footprints: {len(after)} on the board, {len(added)} added, {len(removed)} removed, "
             f"{len(refs)} changed"]
    if added:
        lines += [_listed("added", added),
                  "  (new footprints sit in a group beside the board origin; placing them is layout work)"]
    if removed:
        lines.append(_listed("removed", removed))
    if changed:
        lines.append(_listed("changed", changed, "; "))
    extra = sorted(after.keys() - set(from_schematic), key=_ref_order)
    if extra:
        lines.append(_listed("not from the schematic, kept (delete_extra removes them)", extra))
    return lines


class Project:
    """One KiCad project in `directory`: the root sheet `root` (a Schematic), its child sheets, and what they
    share: references, power-symbol numbering, net classes, the title block, and the board file."""

    def __init__(self, api, directory, name, page="A4", title="", comments=()):
        t = _proto.types
        self._state(api, directory, name, page)
        path = self.directory / f"{name}.kicad_sch"
        for suffix in (".kicad_sch", ".kicad_pro", ".kicad_prl"):  # never the board
            path.with_suffix(suffix).unlink(missing_ok=True)
        for table in ("sym_lib_table", "fp_lib_table"):  # project-local tables; an existing one is kept
            file = self.directory / table.replace("_", "-")
            if not file.exists():
                file.write_text(f"({table}\n  (version 7)\n)\n")
        for sub in ("datasheets", "analysis"):  # where kicad-happy looks
            (self.directory / sub).mkdir(exist_ok=True)
        self.title_block = (time.strftime("%Y-%m-%d"), "1", tuple(comments[:4]))
        doc = api(_proto.project.CreateDocument(type=t.DOCTYPE_SCHEMATIC, path=str(path))).document
        root = api(_proto.sch_cmd.GetSchematicHierarchy(document=doc)).top_level_sheets[0].path
        spec = t.DocumentSpecifier(type=t.DOCTYPE_SCHEMATIC, sheet_path=root, project=doc.project)
        self.root = Schematic(self, spec, name, path, "/")
        self.root._page(page, title)

    def _state(self, api, directory, name, page):
        self.api = api
        self.directory = Path(directory)
        self.name = name
        self.page = page
        self.pin_ids = {}  # pin KIID -> "REF.PIN", every sheet
        self.units = {}  # (ref, unit) -> name of the sheet it is placed on
        self.auto = {"#PWR": set(), "#FLG": set()}  # numbers of the #PWR/#FLG references in use, every sheet
        self.libraries_ready = set()
        self.net_classes = []  # (NetClass proto, [net-name patterns])
        self.sheets = []  # every Schematic, root first, in creation order
        self.files = {name}  # sheet file stems in use
        self.in_batch = False  # set by the daemon while an edit batch runs
        self.script = None  # the design script (run()), for the library hint
        self.library_edits = _LibraryEdits()  # library_symbol() changes of the running edit batch

    @classmethod
    def open(cls, api, root):
        """The project whose root sheet is the existing file `root` (.kicad_sch), opened and loaded."""
        t = _proto.types
        root = Path(root)
        self = cls.__new__(cls)
        self._state(api, root.parent, root.stem, None)
        doc = api(_proto.project.OpenDocument(type=t.DOCTYPE_SCHEMATIC, path=str(root))).document
        top = api(_proto.sch_cmd.GetSchematicHierarchy(document=doc)).top_level_sheets[0]

        def walk(node, stem):
            spec = t.DocumentSpecifier(type=t.DOCTYPE_SCHEMATIC, sheet_path=node.path, project=doc.project)
            Schematic(self, spec, stem, root.parent / node.filename, node.path.path_human_readable or "/")
            self.files.add(stem)
            for child in node.children:
                walk(child, Path(child.filename).stem)

        walk(top, root.stem)
        self.root = self.sheets[0]
        self.load()
        return self

    def load(self):
        """Read every sheet from the document (Schematic.load) and rebuild the pin, unit, and power-symbol
        numbering tables from it."""
        sch = _proto.sch
        for s in self.sheets:
            s.load()
        self.pin_ids, self.units = {}, {}
        self.auto = {"#PWR": set(), "#FLG": set()}
        for s in self.sheets:
            for p in s.placements.values():
                self.units[(p.ref, p.unit)] = s.name
                for child in p.definition.items:  # every unit's pins: the netlist reports any of them
                    if child.item.Is(sch.SchematicPin.DESCRIPTOR):
                        pin = _unpack(child.item, sch.SchematicPin)
                        self.pin_ids[pin.id.value] = f"{p.ref}.{pin.number}"
                m = re.fullmatch(r"#(PWR|FLG)(\d+)", p.ref)
                if m:
                    self.auto[f"#{m[1]}"].add(int(m[2]))

    def components(self):
        """{ref: value} of every placed symbol, power symbols and flags excluded."""
        found = {}
        for s in self.sheets:
            for key in sorted(s.placements):
                p = s.placements[key]
                if not p.ref.startswith("#"):
                    found.setdefault(p.ref, p.instance.value_field.text.text)
        return found

    def part_flags(self):
        """{ref: flag_text} of every placed symbol, power symbols and flags excluded; the first unit's, as
        components()."""
        found = {}
        for s in self.sheets:
            for key in sorted(s.placements):
                p = s.placements[key]
                if not p.ref.startswith("#"):
                    found.setdefault(p.ref, flag_text(p.instance))
        return found

    def rename_net(self, name, text):
        """Rename net `name` (the full name kicaddy_query nets prints) by changing the text of the local or
        global labels that name it to `text`. Labels placed in the same batch are not seen."""
        en = _proto.enums
        if not isinstance(text, str) or not text or any(c.isspace() for c in text):
            raise ValueError(f"net label text {text!r}: a non-empty name without spaces")
        nets = getattr(self, "_label_nets", None)
        if nets is None:
            nets = self.api(_proto.sch_cmd.GetSchematicNetlist(
                document=self.root.document, types=[en.KOT_SCH_PIN, en.KOT_SCH_LABEL, en.KOT_SCH_GLOBAL_LABEL])).nets
        net = next((n for n in nets if n.name == name), None)
        if net is None:
            raise ValueError(f"no net {name!r}; use the name kicaddy_query nets prints")
        sheets = {tuple(k.value for k in s.document.sheet_path.path): s for s in self.sheets}
        found = []
        for contents in net.sheets:
            s = sheets.get(tuple(k.value for k in contents.path.path))
            for i in contents.items:
                if self.pin_ids.get(i.value, "").startswith("#PWR"):
                    raise ValueError(f"net {name} is named by a power symbol; replace the power symbols instead")
                if s is not None and i.value in s._existing:
                    found.append((s, i.value))
        if not found:
            raise ValueError(f"net {name} has no local or global label to rename")
        texts = {s._existing[k].text.text for s, k in found}
        if len(texts) > 1:
            raise ValueError(f"net {name} has labels {sorted(texts)}; remove all but one name first")
        for s, k in found:
            s._change(k, lambda label: setattr(label.text, "text", text))

    def commit(self):
        """Create every sheet's pending items, send the net classes, create the board once, and save."""
        if self.in_batch:
            raise ValueError("commit() runs when the batch ends; do not call it in an edit batch")
        t = _proto.types
        for s in self.sheets:
            s.commit()
        project = self.root.document.project
        if self.net_classes:
            self.api(_proto.project.SetNetClasses(net_classes=[c for c, _ in self.net_classes],
                                                  merge_mode=t.MMM_MERGE, project=project))
            patterns = [_proto.project_settings.NetClassPatternAssignment(pattern=p, netclass=c.name)
                        for c, nets in self.net_classes for p in nets]
            self.api(_proto.project.SetNetClassAssignments(pattern_assignments=patterns,
                                                           merge_mode=t.MMM_MERGE, project=project))
        board = self.directory / f"{self.name}.kicad_pcb"
        if not board.exists():
            doc = self.api(_proto.project.CreateDocument(type=t.DOCTYPE_PCB, path=str(board))).document
            self.api(_proto.project.SaveDocument(document=doc))
            self.api(_proto.project.CloseDocument(document=doc))
        self.api(_proto.project.SaveDocument(document=self.root.document))

    def netlist(self):
        """[(net name, {"REF.PIN", ...})] over the whole hierarchy; power-symbol and flag pins dropped."""
        return get_netlist(self.api, self.root.document, self.pin_ids)

    def erc(self):
        """ERC violations over every sheet."""
        return run_erc(self.api, self.root.document)

    def sync_board(self, dry_run=False, delete_extra=False):
        """Update the board `<name>.kicad_pcb` from the schematic, as KiCad's Update PCB from Schematic (matched
        by symbol UUID): add footprints, change footprints and values, set pad nets, and with `delete_extra`
        remove the footprints no symbol places. The board is read from its file and closed again, so changes
        made to it outside kicaddy are kept. Saved unless `dry_run` or KiCad reports an error. Returns
        (report lines, True unless KiCad reported an error)."""
        try:
            annotation = importlib.import_module("common.commands.annotation_commands_pb2")
        except ModuleNotFoundError:
            raise ValueError("this KiCad build has no UpdateBoardFromSchematic: board sync needs a KiCad "
                             "10.99.0-7200 or later nightly") from None
        t = _proto.types
        path = self.directory / f"{self.name}.kicad_pcb"
        opener = _proto.project.OpenDocument if path.exists() else _proto.project.CreateDocument
        board = self.api(opener(type=t.DOCTYPE_PCB, path=str(path))).document
        try:
            before = board_footprints(self.api, board)
            settings = annotation.ForwardAnnotationSettings(match_mode=annotation.AMM_UUID, update_footprints=True,
                                                            update_fields=True,
                                                            delete_extra_footprints=delete_extra)
            result = self.api(annotation.UpdateBoardFromSchematic(board=board, schematic=self.root.document,
                                                                  settings=settings))
            after = board_footprints(self.api, board)
            ok = not result.error_count
            if ok and not dry_run:
                self.api(_proto.project.SaveDocument(document=board))
        finally:  # unsaved changes go with the document
            self.api(_proto.project.CloseDocument(document=board))
        flags = self.part_flags()
        lines = [f"board: {path.resolve()}",
                 f"KiCad: {result.error_count} error(s), {result.warning_count} warning(s)"]
        said = [line for line in (s.strip() for s in result.report.splitlines())
                if line and not line.startswith(BOARD_ROUTINE)]
        lines += [f"  {line}" for line in said[:BOARD_LIST]]
        if len(said) > BOARD_LIST:
            lines.append(f"  (and {len(said) - BOARD_LIST} more)")
        lines += board_changes(before, after, [r for r in self.components() if "no-board" not in flags.get(r, "")])
        if not ok:
            lines.append("not saved: KiCad reported errors; the board file is unchanged. A part without a "
                         "footprint needs footprint= (or exclude_from_board=True); a footprint KiCad cannot find "
                         "needs its Library:Name corrected")
        elif dry_run:
            lines.append("dry run: the board file is unchanged")
        else:
            lines.append(f"saved: {path.resolve()}")
        return lines, ok

    def snapshot(self):
        """Copy of the builder state an edit batch changes, for restore()."""
        return copy.deepcopy(({k: getattr(self, k) for k in PROJECT_STATE},
                              [{k: getattr(s, k) for k in SHEET_STATE} for s in self.sheets]))

    def restore(self, snapshot):
        """Put back the state of snapshot(); the sheet list is unchanged (sheet() is refused in a batch)."""
        project, sheets = copy.deepcopy(snapshot)
        for k, v in project.items():
            setattr(self, k, v)
        for s, state in zip(self.sheets, sheets):
            for k, v in state.items():
                setattr(s, k, v)

    def library_symbol(self, lib_id):
        """The symbol `lib_id` ("library:name") of a writable library, for changing its pins and fields in an
        edit batch (LibrarySymbol). The batch puts the placed symbols of it on the new version."""
        if not self.in_batch:
            raise ValueError("library_symbol() is available in a kicaddy_edit batch")
        return LibrarySymbol(self, lib_id)

    def refresh_library_symbols(self):
        """Put every placed symbol of a library symbol this batch changed on the library's new version (each
        unit, every sheet); returns their references."""
        edits = self.library_edits
        if not edits.symbols:
            return []
        sch, t = _proto.sch, _proto.types
        ids = [t.LibraryIdentifier(library_nickname=i.split(":", 1)[0], entry_name=i.split(":", 1)[1])
               for i in sorted(edits.symbols)]
        found = self.api(_proto.library.GetItemsFromLibrary(type=_proto.library_types.LT_SYMBOL,
                                                            document=self.root.document, item_ids=ids)).items
        new = {_lib_id(s.id): s for s in (_unpack(item, sch.SchematicSymbol) for item in found)}
        refs = set()
        for s in self.sheets:
            updates = []
            for item in self.api(_proto.editor.GetItems(header=s.header, types=[_proto.enums.KOT_SCH_SYMBOL])).items:
                instance = _unpack(item, sch.SchematicSymbolInstance)
                definition = new.get(_lib_id(instance.definition.id))
                if definition is not None:
                    instance.definition.CopyFrom(definition)
                    updates.append(_pack(instance))
                    refs.add(instance.reference_field.text.text)
            if updates:
                r = self.api(_proto.editor.UpdateItems(header=s.header, items=updates))
                _check(r.updated_items, r.status, "update placed symbols from the library")
        return sorted(refs, key=_ref_order)

    def end_library_edits(self, keep):
        """Close the symbol document of the batch's library edits; unless `keep`, write their library files back
        as they were before the batch and reload those libraries. Returns the changed "library:name" ids."""
        edits, self.library_edits = self.library_edits, _LibraryEdits()
        if edits.document is not None:
            with contextlib.suppress(RuntimeError):
                self.api(_proto.project.CloseDocument(document=edits.document))
        if not keep and edits.files:
            for path, data in edits.files.items():
                path.write_bytes(data)
            runtime.reload_symbol_libraries(self.api, edits.nicknames)
        return edits.symbols


def _lib_id(identifier):
    return f"{identifier.library_nickname}:{identifier.entry_name}"


def library_mismatch(violation, lib_ids):
    """True for ERC's "Symbol 'X' doesn't match copy in library 'L'" about one of `lib_ids`: an updated placed
    symbol carries it until the sheet is saved and read again, though it matches the library."""
    m = re.fullmatch(r"Symbol '(.*)' doesn't match copy in library '(.*)'", violation.description)
    return bool(m) and f"{m[2]}:{m[1]}" in lib_ids


class _LibraryEdits:
    """What the library_symbol() calls of one edit batch changed."""

    def __init__(self):
        self.files = {}  # library file -> its bytes before the batch
        self.nicknames = set()  # libraries changed
        self.symbols = set()  # "library:name" changed
        self.lib_id = None  # the symbol open in KiCad's symbol editor document (one at a time)
        self.document = None


# pin type word (as in pin tables) -> ElectricalPinType; the side of the body a pin is on -> its orientation, the
# direction from its connection point toward the body
PIN_TYPES = {"input": "EPT_INPUT", "output": "EPT_OUTPUT", "bidirectional": "EPT_BIDIRECTIONAL",
             "tri_state": "EPT_TRISTATE", "passive": "EPT_PASSIVE", "free": "EPT_FREE",
             "unspecified": "EPT_UNSPECIFIED", "power_in": "EPT_POWER_INPUT", "power_out": "EPT_POWER_OUTPUT",
             "open_collector": "EPT_OPEN_COLLECTOR", "open_emitter": "EPT_OPEN_EMITTER",
             "no_connect": "EPT_NO_CONNECT", "not_connected": "EPT_NO_CONNECT"}
PIN_SIDES = {"left": "SPO_RIGHT", "right": "SPO_LEFT", "top": "SPO_DOWN", "bottom": "SPO_UP"}


class LibrarySymbol:
    """A symbol of a writable symbol library, changed through KiCad's symbol editor document in an edit batch
    (Project.library_symbol). Each change is saved to the library file at once; when the batch commits, its
    placed symbols move to the new version (their pins as the netlist check sees them), and when it is dropped
    the library files are written back. Coordinates are grid units from the symbol origin, Y down, as
    `kicaddy pins` prints them; `side` is the side of the body a pin is on."""

    def __init__(self, project, lib_id):
        if not isinstance(lib_id, str) or lib_id.count(":") != 1:
            raise ValueError(f"library symbol {lib_id!r}: give \"library:name\"")
        self.project, self.lib_id = project, lib_id
        self.library, self.name = lib_id.split(":")
        api = project.api
        if self.library not in runtime.symbol_libraries(api):
            raise ValueError(runtime.unknown_library(self.library, runtime.symbol_libraries(api)))
        runtime.wait_for_symbol_libraries(api, {self.library})
        entry = runtime.symbol_library_rows(api)[self.library].entry  # `writable` is known once it is loaded
        if not entry.writable:
            raise ValueError(f"library {self.library!r} is read-only: copy the symbol into a project library "
                             f"first (kicaddy symbol --copy {lib_id} <library>:{self.name} --dir <project>)")
        self.file = Path(os.path.expandvars(entry.uri.replace("${KIPRJMOD}", str(project.directory)))).resolve()
        self._open()
        symbol = _unpack(self._items("KOT_LIB_SYMBOL")[0], _proto.sch.SchematicSymbol)
        if symbol.HasField("extends") and symbol.extends.entry_name:
            raise ValueError(f"{lib_id} is derived from {self.library}:{symbol.extends.entry_name}, whose pins it "
                             "uses: change that symbol")
        self.units = symbol.unit_count or 1

    def _open(self):
        edits = self.project.library_edits
        if edits.lib_id != self.lib_id:  # KiCad keeps one symbol document open; opening another replaces it
            try:
                edits.document = self.project.api(_proto.project.OpenDocument(
                    type=_proto.types.DOCTYPE_SYMBOL, path=self.lib_id)).document
            except RuntimeError as e:
                raise ValueError(f"cannot open {self.lib_id}: {e}") from None
            edits.lib_id = self.lib_id
        self.header = _proto.types.ItemHeader(document=edits.document)

    def _items(self, kind):
        self._open()
        return list(self.project.api(_proto.editor.GetItems(header=self.header,
                                                            types=[getattr(_proto.enums, kind)])).items)

    def _pins(self):
        found = {}
        for item in self._items("KOT_SCH_PIN"):
            pin = _unpack(item, _proto.sch.SchematicPin)
            found.setdefault(pin.number, []).append(pin)
        return found

    def _pin(self, number):
        pins = self._pins().get(str(number), [])
        if len(pins) != 1:
            raise ValueError(f"{self.lib_id} has {'no' if not pins else len(pins)} pin(s) numbered {number!r}")
        return pins[0]

    def _fields(self):
        return {f.name: f for f in (_unpack(i, _proto.sch.SchematicField) for i in self._items("KOT_SCH_FIELD"))}

    def _save(self):
        edits = self.project.library_edits
        if self.file not in edits.files:
            edits.files[self.file] = self.file.read_bytes()
        try:
            self.project.api(_proto.project.SaveDocument(document=edits.document))
        except RuntimeError as e:
            raise ValueError(f"{self.lib_id}: {e}") from None
        edits.nicknames.add(self.library)
        edits.symbols.add(self.lib_id)

    def __str__(self):
        sch, t = _proto.sch, _proto.types
        lines = [f"{self.lib_id}  units={self.units}"]
        pins = self._pins()
        for number in sorted(pins, key=_ref_order):
            for pin in pins[number]:
                orientation = sch.SchematicPinOrientation.Name(pin.orientation)
                side = next((s for s, o in PIN_SIDES.items() if o == orientation), "?")
                kind = t.ElectricalPinType.Name(pin.electrical_type)
                kind = next((k for k, v in PIN_TYPES.items() if v == kind), kind)
                lines.append(f"  pin {pin.number:>3} {pin.name or '~':12s} {_xy(_point(pin.position))} {side} {kind} "
                             f"length {_grid(pin.length.value_nm):g}{'' if pin.visible else ' hidden'}")
        lines += [f"  field {name} {field.text.text!r}" for name, field in self._fields().items()]
        return "\n".join(lines)

    def _set_pin(self, pin, name, type, at, side, length, visible):
        sch, t = _proto.sch, _proto.types
        if name is not None:
            if not isinstance(name, str) or any(c.isspace() for c in name):
                raise ValueError(f"pin name {name!r}: a string without spaces (\"\" for none)")
            pin.name = name
        if type is not None:
            if type not in PIN_TYPES:
                raise ValueError(f"pin type {type!r}: one of {', '.join(PIN_TYPES)}")
            pin.electrical_type = t.ElectricalPinType.Value(PIN_TYPES[type])
        if at is not None:
            x, y = at
            if x != int(x) or y != int(y):
                raise ValueError(f"pin at {at}: whole grid units, or it does not connect")
            pin.position.x_nm, pin.position.y_nm = round(x * GRID_MM * 1e6), round(y * GRID_MM * 1e6)
        if side is not None:
            if side not in PIN_SIDES:
                raise ValueError(f"pin side {side!r}: one of {', '.join(PIN_SIDES)}")
            pin.orientation = sch.SchematicPinOrientation.Value(PIN_SIDES[side])
        if length is not None:
            pin.length.value_nm = round(length * GRID_MM * 1e6)
        if visible is not None:
            pin.visible = bool(visible)

    def pin(self, number, name=None, type=None, at=None, side=None, length=None, visible=None):
        """Change pin `number`: its name, electrical type (as in pin tables), connection point `at`, the body
        `side` it is on, its length (grid units), or whether it is shown."""
        pin = self._pin(number)
        self._set_pin(pin, name, type, at, side, length, visible)
        r = self.project.api(_proto.editor.UpdateItems(header=self.header, items=[_pack(pin)]))
        _check(r.updated_items, r.status, f"{self.lib_id} pin {number}")
        self._save()

    def add_pin(self, number, name, type, at, side, length=2):
        """A new pin `number` with its connection point at `at` on the body's `side`; text sizes as the symbol's
        other pins. Only for single-unit symbols: the API does not say which unit a pin belongs to."""
        if self.units > 1:
            raise ValueError(f"{self.lib_id} has {self.units} units: add_pin() works on single-unit symbols")
        pins = self._pins()
        if str(number) in pins:
            raise ValueError(f"{self.lib_id} already has pin {number}")
        pin = _proto.sch.SchematicPin()
        template = next(iter(pins.values()), None)
        if template:
            pin.CopyFrom(template[0])
            pin.ClearField("id")
            pin.ClearField("alternates")
        else:
            pin.name_text_size.value_nm = pin.number_text_size.value_nm = 1_270_000
            pin.shape, pin.visible = _proto.sch.SPS_LINE, True
        pin.number = str(number)
        self._set_pin(pin, name, type, at, side, length, True)
        r = self.project.api(_proto.editor.CreateItems(header=self.header, items=[_pack(pin)]))
        _check(r.created_items, r.status, f"{self.lib_id} add pin {number}")
        self._save()

    def remove_pin(self, number):
        """Delete pin `number`; a wire or no-connect flag at it on a sheet is left in place."""
        pin = self._pin(number)
        r = self.project.api(_proto.editor.DeleteItems(header=self.header, item_ids=[pin.id]))
        e, t = _proto.editor, _proto.types
        if r.status != t.IRS_OK or any(d.status != e.IDS_OK for d in r.deleted_items):
            raise RuntimeError(f"{self.lib_id} remove pin {number}: {t.ItemRequestStatus.Name(r.status)} "
                               f"{[e.ItemDeletionStatus.Name(d.status) for d in r.deleted_items]}")
        self._save()

    def field(self, name, text):
        """Set the text of library field `name` (Reference is the prefix, e.g. "U"; Value, Footprint, Datasheet,
        Description, or a user field the symbol has): placed symbols take it when they keep the library's."""
        fields = self._fields()
        if name not in fields:
            raise ValueError(f"{self.lib_id} has no field {name!r}; fields: {', '.join(fields)}")
        found = fields[name]
        found.text.text = str(text)
        r = self.project.api(_proto.editor.UpdateItems(header=self.header, items=[_pack(found)]))
        _check(r.updated_items, r.status, f"{self.lib_id} field {name}")
        self._save()


class Schematic:
    PAGES = {"A5": "PS_A5", "A4": "PS_A4", "A3": "PS_A3", "A2": "PS_A2", "A": "PS_ANSI_A", "B": "PS_ANSI_B"}
    LABEL_SIZE = 1_270_000  # nm
    SHAPES = {"input": "SLSH_INPUT", "output": "SLSH_OUTPUT", "bidirectional": "SLSH_BIDI",
              "tri_state": "SLSH_TRISTATE", "passive": "SLSH_PASSIVE"}
    RECTANGLE_STYLES = ("solid", "dash", "dot", "dashdot", "dashdotdot")

    def __init__(self, project, spec, name, path, hier_path):
        """One sheet of `project`, addressed by `spec`; `hier_path` is "/" for the root, "/amp/" for a child."""
        self.project = project
        self.api = project.api
        self.document = spec  # DocumentSpecifier of this sheet
        self.header = _proto.types.ItemHeader(document=spec)
        self.name = name
        self.path = Path(path)
        self.hier_path = hier_path
        self._reset()
        project.sheets.append(self)

    def _reset(self):
        self.pins = {}  # "REF.PIN" and "<sheet>.<LABEL>" -> (x, y) grid
        self.placements = {}  # (ref, unit) -> _Placement
        self._items = []  # protos for the next CreateItems
        self._wires = []  # ((x1, y1), (x2, y2)) grid segments
        self._labels = []  # (kind, text, point, spin, shape)
        self._notes = []  # _Note: texts and text boxes
        self._graphics = []  # kicaddy_query items lines of frames, graphic lines, shapes and tables
        self._tables = []  # (x0, y0, x1, y1) of each table: one LINT box, never edited
        self._sheets = []  # child sheet boxes (_SheetBox)
        self._junctions = set()  # explicit junction points
        self._junctions_created = set()
        self._existing = {}  # KIID -> proto of a wire, label, no-connect marker, or junction in the document
        self._no_connects = set()  # no-connect marker points
        self._updates = {}  # KIID -> changed proto, for UpdateItems at commit
        self._deletes = set()  # KIIDs to delete at commit
        self._touched = set()  # points whose junction commit() decides again

    def _page(self, page, title):
        """Page size and title block of a sheet this builder creates."""
        t = _proto.types
        self.api(_proto.editor.SetPageSettings(document=self.document, page_settings=t.PageSettings(
            page_size=t.PageSize.Value(self.PAGES[page]), orientation=t.PO_LANDSCAPE)))
        date, revision, comments = self.project.title_block
        block = t.TitleBlockInfo(title=title, date=date, revision=revision)
        for i, comment in enumerate(comments, 1):
            setattr(block, f"comment{i}", comment)
        self.api(_proto.editor.SetTitleBlockInfo(document=self.document, title_block=block))

    def load(self):
        """Replace the model with this sheet as the document holds it: placements with absolute pin points,
        wires, junctions, no-connect markers, labels, notes and text boxes, child sheet boxes, and the lines of
        the graphics (frames, graphic lines, shapes, tables). Everything loaded is existing: an edit batch may
        move, change, or remove it."""
        sch, en = _proto.sch, _proto.enums
        self._reset()
        kinds = [getattr(en, k) for k in ITEM_KINDS]
        rotations = {sch.SSO_0: 0, sch.SSO_90: 90, sch.SSO_180: 180, sch.SSO_270: 270}
        existing = (sch.SchematicLine, sch.Junction, sch.NoConnectMarker, sch.LocalLabel, sch.GlobalLabel,
                    sch.HierarchicalLabel)
        for item in self.api(_proto.editor.GetItems(header=self.header, types=kinds)).items:
            if item.Is(sch.SchematicSymbolInstance.DESCRIPTOR):
                instance = _unpack(item, sch.SchematicSymbolInstance)
                definition = sch.SchematicSymbol()
                definition.CopyFrom(instance.definition)
                instance.ClearField("definition")
                ref = instance.reference_field.text.text
                unit = instance.unit.unit or 1
                rotation = rotations.get(instance.transform.orientation, 0)
                mirror = "x" if instance.transform.mirror_x else "y" if instance.transform.mirror_y else None
                if instance.transform.mirror_x and instance.transform.mirror_y:
                    rotation, mirror = (rotation + 180) % 360, None
                body = instance.body_style.style if instance.HasField("body_style") else 1
                origin = instance.position
                pins = {}
                for pin, _, _ in _pins(definition, unit, body or 1):
                    dx, dy = sch_geometry.orient(pin.position.x_nm, pin.position.y_nm, rotation, mirror)
                    pins[pin.number] = self.pins[f"{ref}.{pin.number}"] = (_grid(origin.x_nm + dx),
                                                                           _grid(origin.y_nm + dy))
                name = ref + chr(64 + unit) if definition.unit_count > 1 else ref
                self.placements[(ref, unit)] = _Placement(name, ref, unit, _point(origin), rotation, mirror, instance,
                                                          definition, pins, dirty=False, existing=True)
            elif item.Is(sch.SheetSymbol.DESCRIPTOR):
                sym = _unpack(item, sch.SheetSymbol)
                (x, y), (w, h) = _point(sym.position), _point(sym.size)
                name = sym.name_field.text.text
                box = _SheetBox(name, (x, y, x + w, y + h), {}, [sym.name_field.text, sym.filename_field.text])
                for pin in sym.pins:
                    point = _point(pin.position)
                    box.pins[pin.text.text] = (point, _spin(pin.spin_style), _shape(pin.shape))
                    self.pins[f"{name}.{pin.text.text}"] = point
                self._sheets.append(box)
            elif item.Is(sch.SchematicText.DESCRIPTOR):
                m = _unpack(item, sch.SchematicText)
                self._notes.append(_Note(_point(m.text.position), m, True))
            elif item.Is(sch.SchematicTextBox.DESCRIPTOR):
                m = _unpack(item, sch.SchematicTextBox)
                self._notes.append(_Note(_point(m.textbox.top_left), m, True))
            elif item.Is(sch.SchematicGraphicShape.DESCRIPTOR):
                self._graphics.append(_graphic_line(_unpack(item, sch.SchematicGraphicShape).shape))
            elif item.Is(sch.SchematicTable.DESCRIPTOR):
                table = _unpack(item, sch.SchematicTable)
                box = _table_box(table)
                self._graphics.append(_table_line(table, box))
                if box:
                    self._tables.append(box)
            else:
                kind = next((k for k in existing if item.Is(k.DESCRIPTOR)), None)
                if kind is None:  # directive labels
                    continue
                proto = _unpack(item, kind)
                if kind is sch.SchematicLine and proto.type != sch.SLT_WIRE:  # buses, graphic lines
                    if proto.type == sch.SLT_GRAPHIC:
                        self._graphics.append(f"line {_xy(_point(proto.start))}-{_xy(_point(proto.end))}")
                    continue
                self._existing[proto.id.value] = proto
                self._swap(*self._entry(proto), None)
        self._junctions_created = {p for kind, p in map(self._entry, self._existing.values()) if kind == "junction"}
        self._junctions_created |= self._auto_junctions()

    def _auto_junctions(self):
        """Points where KiCad's rule puts a junction (sch_geometry.junctions) in the model as it stands."""
        return sch_geometry.junctions(
            self._wires, [set(p.pins.values()) for p in self.placements.values()]
            + [{p for p, _, _ in b.pins.values()} for b in self._sheets],
            {point for _, _, point, _, _ in self._labels})

    # -- existing items -----------------------------------------------------------------------------
    @staticmethod
    def _entry(proto):
        """(kind, model entry) of an existing item: ("wire", (a, b)), ("label", (kind, text, point, spin,
        shape)), ("no_connect", point), or ("junction", point)."""
        sch = _proto.sch
        if isinstance(proto, sch.SchematicLine):
            return "wire", (_point(proto.start), _point(proto.end))
        if isinstance(proto, sch.NoConnectMarker):
            return "no_connect", _point(proto.position)
        if isinstance(proto, sch.Junction):
            return "junction", _point(proto.position)
        kind = {sch.LocalLabel: "label", sch.GlobalLabel: "global", sch.HierarchicalLabel: "hier"}[type(proto)]
        return "label", (kind, proto.text.text, _point(proto.position), _spin(proto.spin_style),
                         None if kind == "label" else _shape(proto.shape))

    def _swap(self, kind, new, old):
        """Put model entry `new` in place of `old` (None: add `new`; `new` None: remove `old`)."""
        if kind == "no_connect":
            self._no_connects.discard(old)
            if new is not None:
                self._no_connects.add(new)
            return
        entries = {"wire": self._wires, "label": self._labels}.get(kind)
        if entries is None:
            return
        if old is None:
            entries.append(new)
        elif new is None:
            entries.remove(old)
        else:
            entries[entries.index(old)] = new

    def _change(self, kiid, change):
        """Apply `change(proto)` to the existing item `kiid`; commit() sends it."""
        proto = self._existing[kiid]
        kind, old = self._entry(proto)
        change(proto)
        self._updates[kiid] = proto
        self._swap(kind, self._entry(proto)[1], old)

    def _delete(self, kiid):
        """Delete the existing item `kiid` at commit."""
        proto = self._existing.pop(kiid)
        self._updates.pop(kiid, None)
        self._deletes.add(kiid)
        kind, old = self._entry(proto)
        self._swap(kind, None, old)

    def _existing_of(self, kind):
        """[(kiid, entry)] of the existing items of `kind` ("wire", "label", "no_connect", "junction")."""
        return [(k, e) for k, (t, e) in ((k, self._entry(v)) for k, v in self._existing.items()) if t == kind]

    # -- geometry ---------------------------------------------------------------------------------
    @staticmethod
    def mm(point):
        x, y = point
        return _proto.types.Vector2(x_nm=round(x * GRID_MM * 1e6), y_nm=round(y * GRID_MM * 1e6))

    def at(self, point):
        """A grid point as given, or the connection point of "REF.PIN" (or "<sheet>.<LABEL>")."""
        if not isinstance(point, str):
            return point
        if point in self.pins:
            return self.pins[point]
        ref, _, pin = point.partition(".")
        pins = sorted(k[len(ref) + 1:] for k in self.pins if k.startswith(f"{ref}."))
        if pins:
            raise ValueError(f"{ref} has no pin {pin!r} on sheet {self.hier_path}; its pins here: {' '.join(pins)}")
        raise ValueError(f"no {point!r}: {ref} is not placed on sheet {self.hier_path}; place it before the first call "
                         "that names its pins")

    # -- symbols ----------------------------------------------------------------------------------
    def symbol(self, ref, lib_id, at, value=None, rotation=0, unit=None, footprint=None, mirror=None,
               datasheet=None, fields=None, dnp=None, exclude_from_bom=None, exclude_from_board=None):
        """Place a library symbol with its origin at grid point `at`; return {pin number: (x, y)}.
        `mirror` ("x": top-bottom, "y": left-right) applies to the library drawing before `rotation`;
        `fields` adds or sets hidden user fields (MPN, Manufacturer, ...). `dnp`, `exclude_from_bom`,
        `exclude_from_board` set the part flags (flags()); None keeps the library symbol's."""
        sch, t = _proto.sch, _proto.types
        rotation, mirror = sch_geometry.canonical(rotation, mirror)
        sch_geometry.orient(0, 0, rotation, mirror)  # validates both
        for name in fields or {}:
            if name in MANDATORY:
                raise ValueError(f"{name} is a mandatory field; use value=, footprint=, datasheet=")
        _flags(dnp=dnp, exclude_from_bom=exclude_from_bom, exclude_from_board=exclude_from_board)  # before placing
        key = (ref, unit or 1)
        if key in self.project.units:
            raise ValueError(f"{ref} unit {unit or 1} is already placed on sheet {self.project.units[key]}")
        self.project.units[key] = self.name
        library, entry = lib_id.split(":", 1)
        if library not in self.project.libraries_ready:
            try:
                runtime.wait_for_symbol_libraries(self.api, {library})
            except RuntimeError as e:
                script, out = self.project.script, self.project.directory
                if (str(e).startswith(f"no symbol library {library!r}") and script is not None
                        and script.parent != out and symbols.has_library(script.parent, library)):
                    raise RuntimeError(f"no symbol library {library!r} in {out / 'sym-lib-table'}; {script.name}'s "
                                       f"directory has it: build without --out, or run kicaddy symbol … --dir {out}"
                                       ) from None
                raise
            self.project.libraries_ready.add(library)
        request = _proto.sch_cmd.PlaceSymbolFromLibrary(
            header=self.header,
            lib_id=t.LibraryIdentifier(library_nickname=library, entry_name=entry),
            position=self.mm(at),
            orientation={0: sch.SSO_0, 90: sch.SSO_90, 180: sch.SSO_180, 270: sch.SSO_270}[rotation],
            reference=ref,
        )
        if unit:
            request.unit.unit = unit
        placed = sch.SchematicSymbolInstance()
        self.api(request).item.Unpack(placed)
        definition = sch.SchematicSymbol()
        definition.CopyFrom(placed.definition)
        placed.ClearField("definition")  # keeps the instance matching its library symbol on update
        result = {}
        for pin, dx, dy in _pins(definition, unit):
            dx, dy = sch_geometry.orient(dx, dy, rotation, mirror)
            if abs(dx - round(dx)) > 1e-6 or abs(dy - round(dy)) > 1e-6:
                raise RuntimeError(f"{ref}.{pin.number} is off the connection grid")
            point = (at[0] + round(dx), at[1] + round(dy))
            self.pins[f"{ref}.{pin.number}"] = result[pin.number] = point
            self.project.pin_ids[pin.id.value] = f"{ref}.{pin.number}"
        name = ref + chr(64 + (unit or 1)) if definition.unit_count > 1 else ref
        p = _Placement(name, ref, unit or 1, tuple(at), rotation, mirror, placed, definition, result)
        self.placements[(ref, p.unit)] = p

        if mirror:
            placed.transform.mirror_x = mirror == "x"
            placed.transform.mirror_y = mirror == "y"
            origin = self.mm(at)
            for field in self._fields(placed):  # move the fields with the drawing, as the GUI does
                rel = (field.text.position.x_nm - origin.x_nm, field.text.position.y_nm - origin.y_nm)
                x, y = sch_geometry.orient(*sch_geometry.unorient(*rel, rotation), rotation, mirror)
                field.text.position.x_nm, field.text.position.y_nm = origin.x_nm + x, origin.y_nm + y

        for field, text in ((placed.value_field, value), (placed.footprint_field, footprint),
                            (placed.datasheet_field, datasheet)):
            if text is not None:
                field.text.text = text
        for name, text in (fields or {}).items():
            field = next((f for f in placed.user_fields if f.name == name), None)
            if field is None:
                field = placed.user_fields.add(name=name, visible=False, show_name=False)
                field.text.CopyFrom(placed.value_field.text)
                field.text.position.CopyFrom(self.mm(at))
                field.text.attributes.visible = False
            field.text.text = text
        twin = next((o for sheet in self.project.sheets for o in sheet.placements.values()
                     if o.ref == ref and o is not p), None)
        if twin is not None:  # KiCad stores the flags per unit; the units of one part carry the same
            for name, _ in FLAGS.values():
                setattr(placed.attributes, name, getattr(twin.instance.attributes, name))
        self.flags(ref, dnp, exclude_from_bom, exclude_from_board)
        return result

    @staticmethod
    def _fields(instance):
        return [getattr(instance, attr) for attr in MANDATORY.values()] + list(instance.user_fields)

    def _placement(self, ref, unit=None):
        units = sorted(u for r, u in self.placements if r == ref)
        if not units:
            raise ValueError(f"no symbol {ref}")
        if unit is None:
            if len(units) > 1:
                raise ValueError(f"{ref} has units {units}; pass unit=")
            unit = units[0]
        if (ref, unit) not in self.placements:
            raise ValueError(f"{ref} has units {units}; no unit {unit}")
        return self.placements[(ref, unit)]

    def field(self, ref, name, at=None, visible=None, unit=None, text=None, angle=None, justify=None):
        """Move (`at`: absolute grid point, half-grid allowed), show/hide, turn (`angle`: 0 or 90, as read on the
        sheet), align (`justify`: "left", "center", "right": the part of the text, as read, that sits on its
        anchor), or change the `text` of a field of a placed symbol. A turn keeps the alignment as read."""
        if angle not in (None, 0, 90):
            raise ValueError(f"angle must be 0 or 90 (as read on the sheet), not {angle!r}")
        if justify not in (None, "left", "center", "right"):
            raise ValueError(f'justify must be "left", "center" or "right", not {justify!r}')
        p = self._placement(ref, unit)
        if name in MANDATORY:
            field = getattr(p.instance, MANDATORY[name])
        else:
            field = next((f for f in p.instance.user_fields if f.name == name), None)
            if field is None:
                raise ValueError(f"{ref} has no field {name!r}")
        if text is not None:
            if name == "Reference":
                raise ValueError("change a reference by removing and placing the symbol")
            field.text.text = text
        if at is not None:
            field.text.position.CopyFrom(self.mm(at))
        if visible is not None:
            field.visible = field.text.attributes.visible = visible
        if angle is not None or justify is not None:
            en, attributes = _proto.enums, field.text.attributes
            wanted = justify or self._seen(p, field)[1]
            if angle is not None:  # stored against the symbol: a quarter turn of the symbol turns the text
                attributes.angle.value_degrees = 90 if (angle == 90) != (p.rotation in (90, 270)) else 0
            if wanted != "center" and sch_geometry.text_flipped(self._upright(field.text), p.rotation, p.mirror):
                wanted = "right" if wanted == "left" else "left"
            attributes.horizontal_alignment = {"left": en.HA_LEFT, "center": en.HA_CENTER,
                                               "right": en.HA_RIGHT}[wanted]
        p.dirty = True

    def flags(self, ref, dnp=None, exclude_from_bom=None, exclude_from_board=None):
        """Part flags of a placed symbol: do not populate, exclude from the BOM, exclude from the board. True
        sets one, False clears it, None leaves it. They belong to the part: every unit of `ref`, on any sheet,
        gets them."""
        given = _flags(dnp=dnp, exclude_from_bom=exclude_from_bom, exclude_from_board=exclude_from_board)
        units = [p for sheet in self.project.sheets for p in sheet.placements.values() if p.ref == ref]
        if not units:
            raise ValueError(f"no symbol {ref}")
        for p in units:
            changed = [name for name, value in given.items() if getattr(p.instance.attributes, name) != value]
            for name in changed:
                setattr(p.instance.attributes, name, given[name])
            if changed:
                p.dirty = True

    @staticmethod
    def _new_in_batch(what, instead):
        return ValueError(f"{what} was added in this batch; {instead}")

    def _translate(self, p, d):
        """Move placement `p` and its fields by `d` grid units."""
        dx, dy = round(d[0] * GRID_MM * 1e6), round(d[1] * GRID_MM * 1e6)
        for field in self._fields(p.instance):
            field.text.position.x_nm += dx
            field.text.position.y_nm += dy
        p.instance.position.x_nm += dx
        p.instance.position.y_nm += dy
        p.origin = _point(p.instance.position)
        p.pins = {n: (q[0] + d[0], q[1] + d[1]) for n, q in p.pins.items()}
        for n, q in p.pins.items():
            self.pins[f"{p.ref}.{n}"] = q
        p.dirty = True

    def move(self, ref, at, unit=None):
        """Translate a symbol already in the document so its origin lands on grid point `at` (no rotation);
        return {pin number: (x, y)}. On each pin: a wire ending there follows, stretched or with one dog-leg
        corner (deleted when it would shrink to nothing); labels and no-connect markers there move with it; a
        power symbol alone on the pin moves too; any other contact (a pin, a sheet pin, a wire passing
        through) gets a stub wire from the old pin point. The netlist diff of the batch shows the result."""
        sch = _proto.sch
        p = self._placement(ref, unit)
        if not p.existing:
            raise self._new_in_batch(p.name, "place it at its final position instead")
        at = tuple(at)
        d = (at[0] - p.origin[0], at[1] - p.origin[1])
        if d == (0, 0):
            return dict(p.pins)
        moved = set(p.pins.values())

        def shift(q):
            return (q[0] + d[0], q[1] + d[1])

        fresh = {q for o in self.placements.values() if not o.existing for q in o.pins.values()}
        for item in self._items:
            if isinstance(item, sch.SchematicLine):
                fresh |= {_point(item.start), _point(item.end)}
            elif isinstance(item, (sch.LocalLabel, sch.GlobalLabel, sch.HierarchicalLabel, sch.NoConnectMarker)):
                fresh.add(_point(item.position))
        if moved & fresh:
            raise ValueError(f"{p.name}: move it before wiring its pins in the same batch")

        # classify on the model before any change
        wires = [(k, e) for k, e in self._existing_of("wire")]
        ends, followers, stubs = {}, [], []  # wire kiid -> moved ends; placements to translate; stub points
        anchored = [k for kind in ("label", "no_connect") for k, e in self._existing_of(kind)
                    if (e[2] if kind == "label" else e) in moved]
        for q in moved:
            ending = [k for k, (a, b) in wires if q in (a, b)]
            for k in ending:
                ends.setdefault(k, set()).add(q)
            through = [k for k, w in wires if q not in w and sch_geometry._contains(w, q)]
            others = [o for o in self.placements.values() if o is not p and q in o.pins.values()]
            sheet_pins = [b for b in self._sheets if q in {pt for pt, _, _ in b.pins.values()}]
            if (len(others) == 1 and not sheet_pins and not ending and not through and others[0].existing
                    and others[0].ref.startswith("#") and set(others[0].pins.values()) == {q}):
                followers.append(others[0])
            elif others or sheet_pins or through:
                stubs.append(q)

        def set_end(line, old, new):
            end = line.start if _point(line.start) == old else line.end
            end.CopyFrom(self.mm(new))

        for k, points in ends.items():
            a, b = dict(wires)[k]
            self._touched |= {a, b}
            if len(points) == 2 or a == b:
                self._change(k, lambda line: (line.start.CopyFrom(self.mm(shift(a))),
                                              line.end.CopyFrom(self.mm(shift(b)))))
                self._touched |= {shift(a), shift(b)}
                continue
            old = next(iter(points))
            other = b if old == a else a
            new = shift(old)
            self._touched.add(new)
            if new == other:
                self._delete(k)
            elif new[0] == other[0] or new[1] == other[1]:
                self._change(k, lambda line: set_end(line, old, new))
            else:
                corner = (new[0], other[1]) if other[1] == old[1] else (other[0], new[1])
                self._change(k, lambda line: set_end(line, old, corner))
                self.wire(corner, new)
                self._touched.add(corner)
        for k in anchored:
            self._change(k, lambda item: item.position.CopyFrom(self.mm(shift(_point(item.position)))))
        for q in stubs:
            new = shift(q)
            if new[0] == q[0] or new[1] == q[1]:
                self.wire(q, new)
            else:
                self.wire(q, (new[0], q[1]), new)
                self._touched.add((new[0], q[1]))
            self._touched |= {q, new}
        for o in [p, *followers]:
            self._translate(o, d)
        self._touched |= moved | {shift(q) for q in moved}
        return dict(p.pins)

    def remove(self, ref, unit=None):
        """Delete a symbol already in the document: every unit of `ref` on this sheet, or just `unit`, and the
        no-connect markers on its pins. Wires and labels on its pins stay: remove them with remove_wire and
        remove_label."""
        keys = [k for k in self.placements if k[0] == ref and unit in (None, k[1])]
        if not keys:
            raise ValueError(f"no symbol {ref} on this sheet" if unit is None else f"no unit {unit} of {ref} on "
                             "this sheet")
        for key in keys:
            if not self.placements[key].existing:
                raise self._new_in_batch(self.placements[key].name, "leave it out of the batch instead")
        for key in keys:
            p = self.placements.pop(key)
            self._deletes.add(p.instance.id.value)
            points = set(p.pins.values())
            for k, point in self._existing_of("no_connect"):
                if point in points:
                    self._delete(k)
            kept = {n for o in self.placements.values() if o.ref == ref for n in o.pins}
            for n in p.pins:
                if n not in kept:
                    self.pins.pop(f"{ref}.{n}", None)
            self.project.units.pop(key, None)
            self._touched |= points

    def remove_wire(self, a, b):
        """Delete the wires already in the document that lie on the straight run from `a` to `b` (grid points
        or "REF.PIN"); a wire on that line reaching past either end is refused."""
        a, b = tuple(self.at(a)), tuple(self.at(b))
        if a == b:
            raise ValueError(f"zero-length wire at {a}")
        if a[0] != b[0] and a[1] != b[1]:
            raise ValueError(f"diagonal wire {a} -> {b}")
        axis = 0 if a[1] == b[1] else 1  # 0: horizontal
        lo, hi = sorted((a[axis], b[axis]))
        found = []
        for k, w in self._existing_of("wire"):
            if not all(q[1 - axis] == a[1 - axis] for q in w):
                continue
            wlo, whi = sorted((w[0][axis], w[1][axis]))
            if lo <= wlo and whi <= hi:
                found.append((k, w))
            elif max(lo, wlo) < min(hi, whi):
                raise ValueError(f"wire {w} extends past {a}-{b}; pass its full extent")
        if not found:
            raise ValueError(f"no wire between {a} and {b}")
        for k, w in found:
            self._delete(k)
            self._touched |= set(w)
        self._touched |= {a, b}

    def remove_label(self, text, at=None):
        """Delete the local or global labels `text` already in the document on this sheet; with `at`, only
        the one anchored there."""
        point = None if at is None else tuple(self.at(at))
        found = [(k, e) for k, e in self._existing_of("label") if e[1] == text and point in (None, e[2])]
        if any(e[0] == "hier" for _, e in found):
            raise ValueError("hierarchical labels pair with sheet pins; not supported")
        if not found:
            raise ValueError(f"no label {text!r}" + ("" if point is None else f" at {point}") + " on this sheet")
        for k, e in found:
            self._delete(k)
            self._touched.add(e[2])

    def remove_no_connect(self, at):
        """Delete the no-connect marker already in the document at `at`."""
        point = tuple(self.at(at))
        found = [k for k, e in self._existing_of("no_connect") if e == point]
        if not found:
            raise ValueError(f"no no-connect marker at {point} on this sheet")
        for k in found:
            self._delete(k)

    def _notes_at(self, at):
        """The notes and text boxes already in the document whose anchor `kicaddy_query items` prints as `at`."""
        found = [n for n in self._notes if abs(n.at[0] - at[0]) <= 0.0051 and abs(n.at[1] - at[1]) <= 0.0051]
        if not found:
            raise ValueError(f"no note or text box at {_xy(at)} on this sheet; kicaddy_query items prints their "
                             "anchors")
        if not all(n.existing for n in found):
            raise self._new_in_batch(f"the note at {_xy(at)}", "write its final text where it is placed instead")
        return found

    def note_text(self, at, text):
        """Change the text of the note or text box already in the document anchored at `at` (a note's point, a text
        box's top-left corner)."""
        found = self._notes_at(at)
        if len(found) > 1:
            raise ValueError(f"{len(found)} notes at {_xy(at)}; remove them with remove_note and place one")
        item = found[0].item
        (item.textbox if isinstance(item, _proto.sch.SchematicTextBox) else item.text).text = text
        self._updates[item.id.value] = item

    def remove_note(self, at):
        """Delete the notes and text boxes already in the document anchored at `at`."""
        for note in self._notes_at(at):
            self._notes.remove(note)
            self._updates.pop(note.item.id.value, None)
            self._deletes.add(note.item.id.value)

    def power(self, name, at, rotation=0, symbol=None):
        """Place power:<name> (GND, +5V, PWR_FLAG, ...) with an automatic #PWR/#FLG reference, one above the highest
        on this sheet (above the project's highest on a sheet with none), skipping numbers in use on other sheets;
        its pin lands on `at`, a grid point or "REF.PIN". With `symbol` ("VCC", "+5V", ...) place power:<symbol>
        with its Value set to `name`: a power symbol's Value names its net, so a rail of any name can be drawn as a
        power symbol."""
        prefix = "#FLG" if name == "PWR_FLAG" else "#PWR"
        taken = self.project.auto[prefix]
        here = [int(m[1]) for p in self.placements.values() if (m := re.fullmatch(rf"{prefix}(\d+)", p.ref))]
        n = max(here or taken or [0]) + 1
        while n in taken:
            n += 1
        taken.add(n)
        ref = f"{prefix}0{n}"  # as KiCad annotates a power symbol: a 0 before the number
        try:
            self.symbol(ref, f"power:{symbol or name}", self.at(at), value=name if symbol else None, rotation=rotation)
        except RuntimeError as e:
            if symbol is None and f"'power:{name}' not found" in str(e):
                raise RuntimeError(f"{e}; to draw a rail named {name!r} with another power symbol, pass symbol=: "
                                   f's.power({name!r}, at, symbol="VCC")') from None
            raise
        return ref

    # -- connections and annotations ------------------------------------------------------------
    def wire(self, *points):
        """Polyline through grid points and/or "REF.PIN" names; one wire segment per leg."""
        pts = [self.at(p) for p in points]
        for a, b in zip(pts, pts[1:]):
            if a == b:
                raise ValueError(f"zero-length wire at {a}")
            if a[0] != b[0] and a[1] != b[1]:
                raise ValueError(f"diagonal wire {a} -> {b}")
            self._items.append(_proto.sch.SchematicLine(start=self.mm(a), end=self.mm(b), type=_proto.sch.SLT_WIRE))
            self._wires.append((tuple(a), tuple(b)))

    def junction(self, *points):
        """Explicit junction dot, for a deliberate four-way connection; T junctions are automatic."""
        self._junctions.update(tuple(self.at(p)) for p in points)

    def _label(self, item, kind, text, at, spin, shape=None):
        sch = _proto.sch
        point = tuple(self.at(at))
        item.position.CopyFrom(self.mm(point))
        item.spin_style = sch.SchematicLabelSpinStyle.Value(f"SLSS_{spin.upper()}")
        item.text.text = text
        item.text.attributes.size.CopyFrom(_proto.types.Vector2(x_nm=self.LABEL_SIZE, y_nm=self.LABEL_SIZE))
        self._items.append(item)
        self._labels.append((kind, text, point, spin, shape))

    def label(self, text, at, spin="right"):
        """Local net label; `spin` is the side the text extends to: left, right, up, bottom."""
        self._label(_proto.sch.LocalLabel(), "label", text, at, spin)

    def global_label(self, text, at, spin="right", shape="passive"):
        """Global net label; `shape`: input, output, bidirectional, tri_state, passive."""
        if shape not in self.SHAPES:
            raise ValueError(f"shape must be one of {', '.join(self.SHAPES)}, not {shape!r}")
        item = _proto.sch.GlobalLabel(shape=_proto.sch.SchematicLabelShape.Value(self.SHAPES[shape]))
        self._label(item, "global", text, at, spin, shape)

    def hier_label(self, text, at, spin="right", shape="input"):
        """Hierarchical label on a child sheet: becomes the sheet pin `text` on the parent's sheet box;
        `shape`: input, output, bidirectional, tri_state, passive."""
        if self.project.root is self:
            raise ValueError("hier_label belongs on a child sheet; the root sheet has no parent")
        if shape not in self.SHAPES:
            raise ValueError(f"shape must be one of {', '.join(self.SHAPES)}, not {shape!r}")
        item = _proto.sch.HierarchicalLabel(shape=_proto.sch.SchematicLabelShape.Value(self.SHAPES[shape]))
        self._label(item, "hier", text, at, spin, shape)

    def no_connect(self, at):
        point = tuple(self.at(at))
        self._items.append(_proto.sch.NoConnectMarker(position=self.mm(point)))
        self._no_connects.add(point)

    def note(self, text, at, size=1.27):
        item = _proto.sch.SchematicText()
        item.text.position.CopyFrom(self.mm(at))
        item.text.text = text
        item.text.attributes.horizontal_alignment = _proto.enums.HA_LEFT
        item.text.attributes.size.CopyFrom(_proto.types.Vector2(x_nm=round(size * 1e6), y_nm=round(size * 1e6)))
        self._items.append(item)
        self._notes.append(_Note(tuple(at), item))

    def text_box(self, text, at, size, text_size=1.27, border=True):
        """Framed text that KiCad wraps: top-left corner `at`, `size` (w, h) in grid units, `text_size` in mm.
        LINT takes the frame as the text's box. `border=False` saves a frameless box (KiCad 10.99.0-6860 still
        plots the frame)."""
        en, t = _proto.enums, _proto.types
        if len(size) != 2 or not all(isinstance(v, (int, float)) and v > 0 for v in size) or text_size <= 0:
            raise ValueError(f"text_box size {size!r}: (w, h) in grid units, both positive; text_size in mm")
        item = _proto.sch.SchematicTextBox()
        box = item.textbox
        box.top_left.CopyFrom(self.mm(at))
        box.bottom_right.CopyFrom(self.mm((at[0] + size[0], at[1] + size[1])))
        box.text = text
        box.border_enabled = border
        box.attributes.size.CopyFrom(t.Vector2(x_nm=round(text_size * 1e6), y_nm=round(text_size * 1e6)))
        box.attributes.horizontal_alignment = en.HA_LEFT
        box.attributes.vertical_alignment = en.VA_TOP
        box.attributes.multiline = True
        item.graphic_attributes.stroke.style = en.SLS_SOLID
        item.graphic_attributes.fill.fill_type = t.GFT_UNFILLED
        self._items.append(item)
        self._notes.append(_Note(tuple(at), item))

    def rectangle(self, a, b, style="dash"):
        """Frame from corner `a` to corner `b` (grid points) around a block; LINT ignores it."""
        if style not in self.RECTANGLE_STYLES:
            raise ValueError(f"style must be one of {', '.join(self.RECTANGLE_STYLES)}, not {style!r}")
        if a[0] == b[0] or a[1] == b[1]:
            raise ValueError(f"rectangle {tuple(a)}-{tuple(b)}: the corners must differ in x and in y")
        item = _proto.sch.SchematicGraphicShape()
        item.shape.rectangle.top_left.CopyFrom(self.mm((min(a[0], b[0]), min(a[1], b[1]))))
        item.shape.rectangle.bottom_right.CopyFrom(self.mm((max(a[0], b[0]), max(a[1], b[1]))))
        item.shape.attributes.stroke.style = _proto.enums.StrokeLineStyle.Value(f"SLS_{style.upper()}")
        item.shape.attributes.fill.fill_type = _proto.types.GFT_UNFILLED
        self._items.append(item)
        self._graphics.append(_graphic_line(item.shape))

    # -- hierarchy --------------------------------------------------------------------------------
    def sheet(self, name, build, at, size, pins=None, page=None, title=None):
        """Child sheet `name`, file <name>.kicad_sch, drawn as a box with its top-left corner at `at` and
        `size` (w, h) in grid units; `build(child)` draws the child and returns None. Sheet pins come from
        the child's hierarchical labels: automatic (outputs on the right, the rest on the left, 2 units apart
        from the top in label order) or `pins={label: (side, offset)}`, offset from the top (left, right) or
        left (top, bottom) edge. Returns {label: (x, y)}; each pin is also "<name>.<label>"."""
        if self.project.in_batch:
            raise ValueError(BATCH_ERROR.format("sheet()"))
        sch, t, e, enums = _proto.sch, _proto.types, _proto.editor, _proto.enums
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError(f"sheet name {name!r}: letters, digits, _ and - only")
        if name in self.project.files:
            raise ValueError(f"sheet name {name!r} is already used in this project")
        for pair in (at, size):
            if len(pair) != 2 or not all(isinstance(v, int) for v in pair):
                raise ValueError(f"sheet {name}: at and size are (x, y) integer grid pairs, not {pair!r}")
        (x, y), (w, h) = at, size
        if w <= 0 or h <= 0:
            raise ValueError(f"sheet {name}: size {size!r} must be positive")
        if any(k.startswith(f"{name}.") for k in self.pins):
            raise ValueError(f"sheet name {name!r} clashes with a reference on this sheet")

        self.project.files.add(name)
        file = f"{name}.kicad_sch"
        (self.path.parent / file).unlink(missing_ok=True)  # a stale file is not loaded; keep the folder clean
        sym = sch.SheetSymbol(position=self.mm(at), size=self.mm(size),
                              page_number=str(len(self.project.sheets) + 1))
        for field, text, point, valign in ((sym.name_field, name, (x, y - 1), enums.VA_BOTTOM),
                                           (sym.filename_field, file, (x, y + h + 1), enums.VA_TOP)):
            field.visible = field.text.attributes.visible = True  # hidden at (0, 0) by default
            field.text.text = text
            field.text.position.CopyFrom(self.mm(point))
            field.text.attributes.size.CopyFrom(t.Vector2(x_nm=self.LABEL_SIZE, y_nm=self.LABEL_SIZE))
            field.text.attributes.horizontal_alignment = enums.HA_LEFT
            field.text.attributes.vertical_alignment = valign
        commit = self.api(e.BeginCommit(header=self.header))  # the hierarchy shows the child only once created
        result = self.api(e.CreateItems(header=self.header, items=[_pack(sym)]))
        _check(result.created_items, result.status, f"sheet {name}")
        self.api(e.EndCommit(id=commit.id, action=e.CMA_COMMIT, message=f"sheet {name}", header=self.header))
        result.created_items[0].item.Unpack(sym)

        def find(node):
            if node.filename == file:  # file names are unique project-wide
                return node
            return next((n for n in map(find, node.children) if n is not None), None)

        top = self.api(_proto.sch_cmd.GetSchematicHierarchy(document=self.project.root.document)).top_level_sheets[0]
        node = find(top)
        if node is None:
            raise RuntimeError(f"sheet {name}: not in the hierarchy after create")
        spec = t.DocumentSpecifier(type=t.DOCTYPE_SCHEMATIC, sheet_path=node.path, project=self.document.project)
        child = Schematic(self.project, spec, name, self.path.parent / file, node.path.path_human_readable)
        child._page(page or self.project.page, title or name)
        if build(child) is not None:
            raise ValueError(f"sheet {name}: a sheet build function returns None; return every net from the "
                             "root build")

        labels = {}  # text -> shape, first occurrence
        for kind, text, _, _, shape in child._labels:
            if kind == "hier":
                labels.setdefault(text, shape)
        if pins is None:
            sides = {"left": [l for l, s in labels.items() if s != "output"],
                     "right": [l for l, s in labels.items() if s == "output"]}
            for side, names in sides.items():
                if names and 2 * len(names) > h - 2:
                    raise ValueError(f"sheet {name}: {len(names)} pins on the {side} need height >= "
                                     f"{2 * len(names) + 2}")
            layout = {label: (side, 2 * (i + 1)) for side, names in sides.items() for i, label in enumerate(names)}
        else:
            if set(pins) != set(labels):
                raise ValueError(f"sheet {name}: pins without a hierarchical label: {sorted(set(pins) - set(labels))}; "
                                 f"hierarchical labels without a pin: {sorted(set(labels) - set(pins))}")
            layout = {}
            for label in labels:
                side, offset = pins[label]
                if side not in SHEET_SIDES:
                    raise ValueError(f"sheet {name}: pin {label} side must be one of {', '.join(SHEET_SIDES)}, "
                                     f"not {side!r}")
                span = h if side in ("left", "right") else w
                if not isinstance(offset, int) or not 0 < offset < span:
                    raise ValueError(f"sheet {name}: pin {label} offset {offset} is not inside the {side} edge")
                layout[label] = (side, offset)
        points = {}
        for label, (side, off) in layout.items():
            point = {"left": (x, y + off), "right": (x + w, y + off), "top": (x + off, y),
                     "bottom": (x + off, y + h)}[side]
            other = next((l for l, p in points.items() if p == point), None)
            if other is not None:
                raise ValueError(f"sheet {name}: pins {other} and {label} share {point}")
            points[label] = point

        for label, (side, _) in layout.items():
            pin = sym.pins.add(
                position=self.mm(points[label]), side=sch.SheetSide.Value(SHEET_SIDES[side]),
                shape=sch.SchematicLabelShape.Value(self.SHAPES[labels[label]]),
                spin_style=sch.SchematicLabelSpinStyle.Value(f"SLSS_{SHEET_PIN_SPIN[side].upper()}"))
            pin.text.text = label
            pin.text.attributes.size.CopyFrom(t.Vector2(x_nm=self.LABEL_SIZE, y_nm=self.LABEL_SIZE))
        if layout:
            result = self.api(e.UpdateItems(header=self.header, items=[_pack(sym)]))
            _check(result.updated_items, result.status, f"sheet {name} pins")

        self._sheets.append(_SheetBox(
            name, (x, y, x + w, y + h),
            {label: (points[label], SHEET_PIN_SPIN[side], labels[label]) for label, (side, _) in layout.items()},
            [sym.name_field.text, sym.filename_field.text]))
        for label, point in points.items():
            self.pins[f"{name}.{label}"] = point
        return dict(points)

    def net_class(self, name, nets, track_width=None, clearance=None):
        """Project net class `name` for the net-name patterns `nets` (full names: "+9V", "/amp/OUT_L", "*"
        wildcards); `track_width`, `clearance` in mm, unset ones inherit from Default."""
        if self.project.in_batch:
            raise ValueError(BATCH_ERROR.format("net_class()"))
        classes = self.project.net_classes
        if name == "Default" or any(c.name == name for c, _ in classes):
            raise ValueError(f"net class {name!r} is already defined")
        if isinstance(nets, str) or not nets:
            raise ValueError(f"net class {name!r}: nets is a non-empty list of net-name patterns")
        net_class = _proto.project_settings.NetClass(name=name, priority=len(classes))
        if track_width is not None:
            net_class.board.track_width.value_nm = round(track_width * 1e6)
        if clearance is not None:
            net_class.board.clearance.value_nm = round(clearance * 1e6)
        classes.append((net_class, list(nets)))

    # -- finishing --------------------------------------------------------------------------------
    def commit(self, staged=False):
        """Send this sheet's pending field updates, changed and deleted items, new items, and junctions; the
        project saves. `staged`: no commit of its own, the caller (an edit batch) holds one."""
        if self.project.in_batch:
            raise ValueError("commit() runs when the batch ends; do not call it in an edit batch")
        e, t = _proto.editor, _proto.types
        dirty = [p for p in self.placements.values() if p.dirty]
        if dirty:
            result = self.api(e.UpdateItems(header=self.header, items=[_pack(p.instance) for p in dirty]))
            _check(result.updated_items, result.status, "UpdateItems")
            for p, updated in zip(dirty, result.updated_items):  # the server's version, for lint
                updated.item.Unpack(p.instance)
                p.instance.ClearField("definition")
                p.dirty = False
        points = self._junctions | self._auto_junctions()
        for k, point in self._existing_of("junction"):  # dots an edit left without a T or a crossing
            if point in self._touched and point not in points and not sch_geometry.crossing(self._wires, point):
                self._delete(k)
                self._junctions_created.discard(point)
        for point in sorted(points - self._junctions_created):
            self._items.append(_proto.sch.Junction(position=self.mm(point)))
        self._junctions_created |= points
        if self._updates or self._deletes or self._items:
            commit = None if staged else self.api(e.BeginCommit(header=self.header))
            if self._updates:
                result = self.api(e.UpdateItems(header=self.header, items=[_pack(i) for i in self._updates.values()]))
                _check(result.updated_items, result.status, "UpdateItems")
            if self._deletes:
                result = self.api(e.DeleteItems(header=self.header,
                                                item_ids=[t.KIID(value=k) for k in sorted(self._deletes)]))
                if result.status != t.IRS_OK:
                    raise RuntimeError(f"DeleteItems: {t.ItemRequestStatus.Name(result.status)}")
                for r in result.deleted_items:
                    if r.status != e.IDS_OK:
                        raise RuntimeError(f"DeleteItems: {r.id.value} {e.ItemDeletionStatus.Name(r.status)}")
            if self._items:
                result = self.api(e.CreateItems(header=self.header, items=[_pack(i) for i in self._items]))
                _check(result.created_items, result.status, "CreateItems")
            if commit is not None:
                self.api(e.EndCommit(id=commit.id, action=e.CMA_COMMIT, message="build", header=self.header))
        self._updates, self._deletes, self._touched, self._items = {}, set(), set(), []

    # -- lint -------------------------------------------------------------------------------------
    @staticmethod
    def _upright(text):
        """True for a Text drawn at 90 or 270 degrees."""
        return round(text.attributes.angle.value_degrees / 90) % 2 == 1

    def _extents(self, text, ink=True):
        """Box (x0, y0, x1, y1) in nm of a Text at its position, rotated by its angle: KiCad's text box
        (EDA_TEXT::GetTextBox), or with `ink` that box less its stroke-font padding: KiCad inflates the
        glyph box by 1.5 pen widths where the ink reaches 0.5, then adds 17 % of that height. Stock
        symbols stack Reference and Value so that the padded boxes overlap with no ink touching.
        The server takes about 10 ms per text and the box only shifts with the position, so each distinct
        text and attribute set is asked once per KiCad build, at the origin (runtime.server keeps the answers in
        kicaddy's cache)."""
        probe = _proto.types.Text()
        probe.CopyFrom(text)
        probe.ClearField("position")
        key = probe.SerializeToString(deterministic=True)
        box = self.api.text_boxes.get(key)
        if box is None:
            answer = self.api(_proto.base.GetTextExtents(text=probe))
            box = self.api.text_boxes[key] = (answer.position.x_nm, answer.position.y_nm,
                                              answer.size.x_nm, answer.size.y_nm)
        x0, y0 = text.position.x_nm + box[0], text.position.y_nm + box[1]
        x1, y1 = x0 + box[2], y0 + box[3]
        if not ink:
            return (x0, y0, x1, y1)
        a = text.attributes
        size = min(a.size.x_nm, a.size.y_nm)
        pen = a.stroke_width.value_nm if a.stroke_width.value_nm > 1 else round(a.size.x_nm / 8)
        pen = min(pen, round(size * 0.25))  # GetEffectiveTextPenWidth, ClampTextPenSize
        along, across = pen, pen + round(0.17 * (a.size.y_nm + 3 * pen)) / 2
        if round(a.angle.value_degrees / 90) % 2:  # vertical text: its height runs along x
            along, across = across, along
        return (x0 + along, y0 + across, x1 - along, y1 - across)

    def _field_box(self, p, field):
        """SCH_FIELD::GetBoundingBox: the text box in library coordinates, then the symbol transform."""
        origin = self.mm(p.origin)
        rel = (field.text.position.x_nm - origin.x_nm, field.text.position.y_nm - origin.y_nm)
        text = _proto.types.Text()
        text.CopyFrom(field.text)
        local = sch_geometry.unorient(*rel, p.rotation, p.mirror)
        text.position.x_nm, text.position.y_nm = round(local[0]), round(local[1])
        x0, y0, x1, y1 = self._extents(text)
        corners = [sch_geometry.orient(x, y, p.rotation, p.mirror) for x in (x0, x1) for y in (y0, y1)]
        xs = [(origin.x_nm + x) / 1e6 / GRID_MM for x, _ in corners]
        ys = [(origin.y_nm + y) / 1e6 / GRID_MM for _, y in corners]
        return (min(xs), min(ys), max(xs), max(ys))

    PIN_TEXT_GAP = 0.1016 / GRID_MM  # between a pin line and its name or number: 24 mil x text offset ratio 0.15
    # PIN_LAYOUT_CACHE::transformBoxForPin, by the direction the pin points on the sheet: from the PIN_RIGHT frame
    PIN_TURN = {(1, 0): lambda x, y: (x, y), (-1, 0): lambda x, y: (-x, y),
                (0, -1): lambda x, y: (y, -x), (0, 1): lambda x, y: (y, x)}
    PIN_DIRECTIONS = {"SPO_RIGHT": (1, 0), "SPO_LEFT": (-1, 0), "SPO_UP": (0, -1), "SPO_DOWN": (0, 1)}

    def _pin_texts(self, p, near):
        """Boxes (x0, y0, x1, y1) on the sheet of the pin names and numbers placement `p` draws, as
        PIN_LAYOUT_CACHE places them for the pin as it points on the sheet: a name inside the body after the
        pin's end when the symbol has a pin-name offset, else above the pin line (left of a vertical one); a
        number above the pin line (left of it), on the other side when the name is there. Only the texts whose
        rough box (one text height per character, plus one) reaches a box in `near` are measured: the server
        answers each distinct text once."""
        d, sch = p.definition, _proto.sch
        unit = 1e6 * GRID_MM  # nm per grid unit
        inside = d.pin_name_offset.value_nm / unit if d.show_pin_names else 0
        gap = self.PIN_TEXT_GAP
        found = []
        for child in _unit_items(d, p.unit):
            if not child.item.Is(sch.SchematicPin.DESCRIPTOR):
                continue
            pin = _unpack(child.item, sch.SchematicPin)
            direction = self.PIN_DIRECTIONS.get(sch.SchematicPinOrientation.Name(pin.orientation))
            if not pin.visible or direction is None:
                continue
            turn = self.PIN_TURN[sch_geometry.orient(*direction, p.rotation, p.mirror)]
            ox, oy = sch_geometry.orient(pin.position.x_nm / unit, pin.position.y_nm / unit, p.rotation, p.mirror)
            ox, oy = p.origin[0] + ox, p.origin[1] + oy
            length = pin.length.value_nm / unit
            name = "" if pin.name == "~" else pin.name
            named = bool(d.show_pin_names and pin.name_text_size.value_nm > 0 and name)
            texts = [(name, pin.name_text_size.value_nm, "name")] if named else []
            if d.show_pin_numbers and pin.number:
                texts.append((pin.number, pin.number_text_size.value_nm, "number"))
            for text, size, kind in texts:
                if size <= 0:
                    continue

                def box(w, h):  # w, h in grid units; in the PIN_RIGHT frame, then turned and put on the pin
                    if kind == "name":
                        cx, cy = (length + inside + w / 2, 0) if inside > 0 else (length / 2, -(h / 2 + gap))
                    else:
                        cx, cy = length / 2, (h / 2 + gap) * (1 if named and inside == 0 else -1)
                    corners = [turn(x, y) for x in (cx - w / 2, cx + w / 2) for y in (cy - h / 2, cy + h / 2)]
                    xs, ys = [ox + x for x, _ in corners], [oy + y for _, y in corners]
                    return (min(xs), min(ys), max(xs), max(ys))

                if not any(sch_geometry._overlap(box((len(text) + 1) * size / unit, size / unit), b) for b in near):
                    continue
                probe = _proto.types.Text(text=text)
                probe.attributes.size.CopyFrom(_proto.types.Vector2(x_nm=size, y_nm=size))
                probe.attributes.horizontal_alignment = _proto.enums.HA_CENTER
                probe.attributes.vertical_alignment = _proto.enums.VA_CENTER
                x0, y0, x1, y1 = self._extents(probe)
                found.append(box((x1 - x0) / unit, (y1 - y0) / unit))
        return found

    def _note_box(self, note):
        """Box (x0, y0, x1, y1) of a note as drawn; for a text box its frame: KiCad wraps the text inside it."""
        if isinstance(note.item, _proto.sch.SchematicTextBox):
            (x0, y0), (x1, y1) = _point(note.item.textbox.top_left), _point(note.item.textbox.bottom_right)
            return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        text = _proto.types.Text()
        text.CopyFrom(note.item.text)
        text.attributes.multiline = True
        if text.attributes.vertical_alignment == _proto.enums.VA_UNKNOWN:
            text.attributes.vertical_alignment = _proto.enums.VA_CENTER  # multi-line notes centre vertically
        return tuple(v / 1e6 / GRID_MM for v in self._extents(text))

    def _label_box(self, kind, text, anchor, spin, shape):
        enums = _proto.enums
        ax, ay = anchor
        item = _proto.types.Text(text=text, position=self.mm(anchor))
        item.attributes.size.CopyFrom(_proto.types.Vector2(x_nm=self.LABEL_SIZE, y_nm=self.LABEL_SIZE))
        item.attributes.vertical_alignment = enums.VA_BOTTOM
        h = self.LABEL_SIZE / 1e6 / GRID_MM
        vertical = spin in ("up", "bottom")
        if kind in ("global", "hier"):  # a hierarchical label's flag fits inside the global-label outline
            item.attributes.horizontal_alignment = enums.HA_LEFT
            x0, _, x1, _ = (v / 1e6 / GRID_MM for v in self._extents(item, ink=False))  # as the outline
            margin = 0.375 * h  # label size ratio, eeschema/default_values.h
            half = h / 2 + margin
            length = x1 - x0 + 2 * margin + {"passive": 0, "input": half, "output": half,
                                              "bidirectional": 2 * half, "tri_state": 2 * half}[shape]
            lo, hi = {"right": (0, length), "left": (-length, 0), "up": (-length, 0), "bottom": (0, length)}[spin]
            if vertical:
                return (ax - half, ay + lo, ax + half, ay + hi)
            return (ax + lo, ay - half, ax + hi, ay + half)
        item.attributes.horizontal_alignment = enums.HA_LEFT if spin in ("right", "up") else enums.HA_RIGHT
        if vertical:
            item.attributes.angle.value_degrees = 90
        x0, y0, x1, y1 = (v / 1e6 / GRID_MM for v in self._extents(item))
        dist = 0.15 * h + 0.1524 / GRID_MM  # text offset ratio and default line width
        if vertical:
            x0, x1 = x0 - dist, x1 - dist
        else:
            y0, y1 = y0 - dist, y1 - dist
        return (min(x0, ax), min(y0, ay), max(x1, ax), max(y1, ay))

    def body_box(self, p):
        """Box (x0, y0, x1, y1) on the sheet around the drawing of placement `p`, or None (_body_box)."""
        box = _body_box(p.definition, p.unit)
        if box is None:
            return None
        corners = [sch_geometry.orient(x, y, p.rotation, p.mirror) for x in box[::2] for y in box[1::2]]
        xs, ys = [p.origin[0] + x for x, _ in corners], [p.origin[1] + y for _, y in corners]
        return (min(xs), min(ys), max(xs), max(ys))

    def extent(self, p):
        """Box (x0, y0, x1, y1) around everything placement `p` draws: body, pins, and visible fields."""
        boxes = [(x, y, x, y) for x, y in p.pins.values()] or [(*p.origin, *p.origin)]
        body = self.body_box(p)
        boxes += [body] if body else []
        boxes += [self._field_box(p, f) for f in self._fields(p.instance) if f.visible and f.text.text]
        return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))

    def _seen(self, p, field):
        """(vertical, justify) of a symbol field as drawn: its stored angle and alignment through the symbol's
        rotation and mirror (sch_geometry.text_flipped). justify: "left" (the text starts on its anchor),
        "center", or "right"."""
        upright = self._upright(field.text)
        justify = _justify(field.text)
        if justify != "center" and sch_geometry.text_flipped(upright, p.rotation, p.mirror):
            justify = "right" if justify == "left" else "left"
        return upright != (p.rotation in (90, 270)), justify

    def lint(self):
        """Layout issues: overlapping bodies and text, fields over their own symbol's lines, wires over pins,
        bodies, and text (sch_geometry.lint)."""
        sch, g = _proto.sch, sch_geometry
        directions = {sch.SPO_RIGHT: (1, 0), sch.SPO_LEFT: (-1, 0), sch.SPO_UP: (0, -1), sch.SPO_DOWN: (0, 1)}
        bodies, texts, pin_lines = [], [], []
        for p in self.placements.values():
            def place(x, y):  # library nm -> screen grid point
                dx, dy = g.orient(x / 1e6 / GRID_MM, y / 1e6 / GRID_MM, p.rotation, p.mirror)
                return (p.origin[0] + dx, p.origin[1] + dy)

            strokes = []
            for child in _unit_items(p.definition, p.unit):
                if child.item.Is(sch.SchematicGraphicShape.DESCRIPTOR):
                    shape = sch.SchematicGraphicShape()
                    child.item.Unpack(shape)
                    strokes += [(place(*a), place(*b)) for a, b in _shape_strokes(shape.shape)]
                elif child.item.Is(sch.SchematicPin.DESCRIPTOR):
                    pin = sch.SchematicPin()
                    child.item.Unpack(pin)
                    if not pin.visible or pin.length.value_nm <= 0 or pin.orientation not in directions:
                        continue
                    dx, dy = directions[pin.orientation]
                    n = pin.length.value_nm
                    start = place(pin.position.x_nm, pin.position.y_nm)
                    end = place(pin.position.x_nm + dx * n, pin.position.y_nm + dy * n)
                    pin_lines.append(g.PinLine(f"pin {p.ref}.{pin.number}", start, end))
            fields = [(name, getattr(p.instance, attr)) for name, attr in MANDATORY.items()]
            own = [g.TextBox(f"{p.name}.{name}", self._field_box(p, field), p.name, None, self._seen(p, field)[0])
                   for name, field in fields + [(f.name, f) for f in p.instance.user_fields]
                   if field.visible and field.text.text]
            texts += own
            box = self.body_box(p)
            if box:
                pin_texts = tuple(self._pin_texts(p, [t.box for t in own]))
                bodies.append(g.Body(p.name, box, frozenset(p.pins.values()), tuple(strokes), pin_texts))
        for kind, text, anchor, spin, shape in self._labels:
            texts.append(g.TextBox(f"{kind} {text!r}", self._label_box(kind, text, anchor, spin, shape), None, anchor,
                                   spin in ("up", "bottom")))
        for b in self._sheets:
            bodies.append(g.Body(f"sheet {b.name}", b.box, frozenset(p for p, _, _ in b.pins.values())))
            for i, text in enumerate(b.fields):
                box = tuple(v / 1e6 / GRID_MM for v in self._extents(text))
                texts.append(g.TextBox(f"sheet {b.name}.{'Sheetname' if i == 0 else 'Sheetfile'}", box,
                                       f"sheet {b.name}", None, self._upright(text)))
            for label, (point, spin, shape) in b.pins.items():
                texts.append(g.TextBox(f"sheet pin {b.name}.{label}", self._label_box("hier", label, point, spin, shape),
                                       f"sheet {b.name}", point, spin in ("up", "bottom")))
        for note in self._notes:
            boxed = isinstance(note.item, sch.SchematicTextBox)
            name = f"text box {_xy(note.at)}" if boxed else f"note ({note.at[0]:g}, {note.at[1]:g})"
            texts.append(g.TextBox(name, self._note_box(note), None, None,
                                   self._upright(note.item.textbox if boxed else note.item.text)))
        for box in self._tables:
            texts.append(g.TextBox(f"table {_xy(box[:2])}", box, None, None))
        return g.lint(bodies, texts, pin_lines, self._wires)


def plot(api, document, kind, output, drawing_sheet=True, dpi=None, all_sheets=False):
    """Plot the sheet `document`, or with `all_sheets` (the root) every sheet: one page each in a PDF."""
    sj = _proto.sch_jobs
    job = {"png": sj.RunSchematicJobExportPng, "svg": sj.RunSchematicJobExportSvg,
           "pdf": sj.RunSchematicJobExportPdf}[kind]()
    job.plot_settings.CopyFrom(sj.SchematicPlotSettings(
        plot_drawing_sheet=drawing_sheet, page_size=sj.SJPS_AUTO,
        sheet_mode=sj.SJSM_ALL_SHEETS if all_sheets else sj.SJSM_SINGLE_SHEET))
    job.job_settings.CopyFrom(_proto.jobs.RunJobSettings(document=document, output_path=str(output)))
    if kind == "png":
        job.dpi = dpi or SHEET_DPI
        job.plot_background_color = True
    result = api(job)
    if result.status != _proto.jobs.JS_SUCCESS:
        raise RuntimeError(f"{type(job).__name__}: {_proto.jobs.JobStatus.Name(result.status)} {result.message}")
    return Path(output)


def plot_cropped(api, document, output, scratch=None):
    """Crop heuristic, docs/05-cropping-schematic-plots.md: plot without the drawing sheet at
    PLOT_DPI, trim to ink, pad, downsample to fit, or tile when that would make text illegible. The raw plot
    goes to a temporary directory in `scratch` (default: beside `output`)."""
    from PIL import Image

    with tempfile.TemporaryDirectory(dir=scratch or Path(output).parent, prefix=".crop-") as tmp:
        raw = plot(api, document, "png", Path(tmp) / "raw.png", drawing_sheet=False, dpi=PLOT_DPI)
        with Image.open(raw) as image:
            return crop.save(crop.crop(image, PLOT_DPI), output)


def around_box(s, refs):
    """Grid box (x0, y0, x1, y1) for a render around the symbols `refs` of sheet `s`: their extent with
    REGION_PAD units around it, grown to hold whole each other symbol, label, note, text box, table and sheet box
    the padded box cuts, smallest first, while the box still fits one legible image; then 1 unit more."""
    def union(a, b):
        return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))

    mine = [s.extent(p) for p in s.placements.values() if p.ref in refs]
    box = mine[0]
    for b in mine[1:]:
        box = union(box, b)
    box = (box[0] - REGION_PAD, box[1] - REGION_PAD, box[2] + REGION_PAD, box[3] + REGION_PAD)
    limit = [n / crop.MIN_DPI * 25.4 / GRID_MM for n in crop.MAX_SIZE]  # 213 x 160 units
    others = [s.extent(p) for p in s.placements.values() if p.ref not in refs]
    others += [s._label_box(*label) for label in s._labels]
    others += [s._note_box(note) for note in s._notes] + s._tables + [b.box for b in s._sheets]
    cut = [b for b in others if sch_geometry._overlap(b, box) and union(b, box) != box]
    for b in sorted(cut, key=lambda b: ((b[2] - b[0]) * (b[3] - b[1]), b)):
        grown = union(box, b)
        if grown[2] - grown[0] <= limit[0] and grown[3] - grown[1] <= limit[1]:
            box = grown
    return (box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1)


def plot_region(api, document, box, output, scratch):
    """One PNG of the grid box (x0, y0, x1, y1) of sheet `document`, scaled down to fit one image: (path,
    (w, h) in px, True when its text is still legible)."""
    from PIL import Image

    with tempfile.TemporaryDirectory(dir=scratch, prefix=".crop-") as tmp:
        raw = plot(api, document, "png", Path(tmp) / "raw.png", drawing_sheet=False, dpi=PLOT_DPI)
        with Image.open(raw) as image:
            part, scale = crop.region(image, PLOT_DPI, tuple(v * GRID_MM for v in box))
            part.save(output)
    return Path(output), part.size, PLOT_DPI * scale >= crop.MIN_DPI


def print_nets(nets, here=None):
    """One line per net; the single-pin nets KiCad names `unconnected-(...)` share one `unconnected:` line.
    With `here` (a sheet's "REF.PIN" names) only the nets with a pin among them, each with those pins and the
    number of its pins on other sheets."""
    loose = []
    for net, members in nets:
        shown = members if here is None else members & here
        if not shown:
            continue
        if len(members) == 1 and net.startswith("unconnected-("):
            loose += shown
        else:
            more = f"  +{len(members) - len(shown)} on other sheets" if len(shown) < len(members) else ""
            print(f"net {net:28s} {' '.join(sorted(shown))}{more}")
    if loose:
        print(f"unconnected: {' '.join(sorted(loose))}")


def format_violation(v):
    return (f"{_proto.types.RuleSeverity.Name(v.severity)} {v.description} @ "
            f"({v.position.x_nm / 1e6 / GRID_MM:g}, {v.position.y_nm / 1e6 / GRID_MM:g}) "
            f"on {v.sheet_specific_path.path_human_readable or '/'}")


def print_erc(violations):
    print(f"ERC: {len(violations)} violation(s)")
    for v in violations:
        print(f"  {format_violation(v)}")


def lint_issues(project, sheet=None):
    """LINT lines "<sheet path> kind: ..." of every sheet, or of `sheet` only."""
    return [f"{s.hier_path} {i}" for s in ([sheet] if sheet else project.sheets) for i in s.lint()]


def symbol_detail(s, p):
    """The lines under a symbol in `kicaddy_query symbols` with refs: its pin points, its body box, each visible
    field with anchor, alignment, box and direction as drawn on sheet `s`, and the hidden fields that have a
    text (Datasheet and Description left out)."""
    lines = ["  pins: " + "  ".join(f"{n} ({x:g}, {y:g})" for n, (x, y) in p.pins.items())]
    box = s.body_box(p)
    if box:
        lines.append(f"  body {sch_geometry.span(box)}")
    fields = [(name, getattr(p.instance, attr)) for name, attr in MANDATORY.items()]
    for name, field in fields + [(f.name, f) for f in p.instance.user_fields]:
        if not field.text.text:
            continue
        text = json.dumps(field.text.text, ensure_ascii=False)
        if field.visible:
            vertical, justify = s._seen(p, field)
            lines.append(f"  {name} {text} at {_xy(_point(field.text.position))} {justify} box "
                         f"{sch_geometry.span(s._field_box(p, field))} {'vertical' if vertical else 'horizontal'}")
        elif name not in ("Datasheet", "Description"):
            lines.append(f"  {name} {text} hidden")
    return lines


def sheet_items(project, s, net=None):
    """The lines of `kicaddy_query items`: what `symbols` leaves out of sheet `s`, from a model loaded from the
    document: power symbols and flags (reference, value, pin point), wires, junctions, no-connect markers,
    labels, notes, text boxes, frames, graphic lines, shapes, tables, and child sheet boxes. With `net` (a full
    net name) only that net's power symbols, pins, wires, junctions, and labels on the sheet."""
    en = _proto.enums
    entries = {k: s._entry(proto) for k, proto in s._existing.items()}
    power = {p.ref: p for p in s.placements.values() if p.ref.startswith("#")}
    pins = []
    if net is not None:
        nets = project.api(_proto.sch_cmd.GetSchematicNetlist(document=project.root.document, types=[
            en.KOT_SCH_PIN, en.KOT_SCH_LINE, en.KOT_SCH_JUNCTION, en.KOT_SCH_LABEL, en.KOT_SCH_GLOBAL_LABEL,
            en.KOT_SCH_HIER_LABEL])).nets
        found = next((n for n in nets if n.name == net), None)
        if found is None:
            raise ValueError(f"no net {net!r}; use the name kicaddy_query nets prints")
        paths = {tuple(k.value for k in sheet.document.sheet_path.path): sheet for sheet in project.sheets}
        ids = set()
        for contents in found.sheets:
            if paths.get(tuple(k.value for k in contents.path.path)) is s:
                ids |= {i.value for i in contents.items}
        if not ids:
            keys = (tuple(k.value for k in contents.path.path) for contents in found.sheets)
            on = sorted(paths[key].hier_path for key in keys if key in paths)
            return [f"{s.hier_path} no item of net {net}; it is on: {' '.join(on)}"]
        entries = {k: e for k, e in entries.items() if k in ids}
        pins = sorted(project.pin_ids[i] for i in ids if i in project.pin_ids)
        power = {ref: p for ref, p in power.items() if any(pin.startswith(f"{ref}.") for pin in pins)}
        pins = [pin for pin in pins if not pin.startswith("#")]
    lines = [f"power {ref} {p.instance.value_field.text.text} {_xy(next(iter(p.pins.values()), p.origin))}"
             for ref, p in sorted(power.items())]
    if pins:
        lines.append(f"pins {' '.join(pins)}")
    wires = sorted(tuple(sorted(e)) for kind, e in entries.values() if kind == "wire")
    lines += [f"wire {_xy(a)}-{_xy(b)}" for a, b in wires]
    lines += [f"junction {_xy(e)}" for e in sorted(e for kind, e in entries.values() if kind == "junction")]
    lines += [f"no-connect {_xy(e)}" for e in sorted(e for kind, e in entries.values() if kind == "no_connect")]
    labels = sorted((e for kind, e in entries.values() if kind == "label"), key=lambda e: e[:3])
    lines += [f"{kind} {text!r} {_xy(point)} {spin}{' ' + shape if shape else ''}"
              for kind, text, point, spin, shape in labels]
    if net is None:
        lines += [f"note {_xy(n.at)} {json.dumps(n.item.text.text, ensure_ascii=False)}"
                  for n in sorted(s._notes, key=lambda n: n.at) if isinstance(n.item, _proto.sch.SchematicText)]
        for n in sorted(s._notes, key=lambda n: n.at):
            if isinstance(n.item, _proto.sch.SchematicTextBox):
                box = n.item.textbox
                lines.append(f"text box {_xy(_point(box.top_left))}-{_xy(_point(box.bottom_right))} "
                             f"{json.dumps(box.text, ensure_ascii=False)}")
        lines += sorted(s._graphics)
        for b in s._sheets:
            pin_text = "  ".join(f"{label} {_xy(point)}" for label, (point, _, _) in b.pins.items())
            lines.append(f"sheet {b.name} {sch_geometry.span(b.box)}" + (f" pins: {pin_text}" if pin_text else ""))
    return [f"{s.hier_path} {len(lines)} item(s)" + (f" of net {net}" if net else ""), *lines]


def crossing_hints(project):
    """One `hint:` line per point where two wire ends meet on a crossing without a junction
    (sch_geometry.end_crossings), from the model as the builder calls left it: KiCad merges the two ends when
    the commit ends, so a model loaded from the document no longer has them."""
    return [f"hint: wire ends meet on a crossing at ({x:g}, {y:g}) on {s.hier_path}: "
            f"s.junction(({x:g}, {y:g})) joins all four"
            for s in project.sheets for x, y in sch_geometry.end_crossings(s._wires, s._junctions_created)]


def print_lint(issues):
    print(f"LINT: {len(issues)} issue(s)")
    for issue in issues:
        print(f"  {issue}")


def print_library_pins(api, document, lib_ids):
    """Print pin offsets, each unit's body box, and the visible Reference and Value anchors (grid units, Y down,
    rotation 0) of library symbols, looked up through `document`'s library tables, then one `not found:` line
    per id that is not there, with the names it may have meant. Returns the "lib:name" ids printed."""
    lt = _proto.library_types
    libraries = runtime.symbol_libraries(api)
    wanted = [i for i in lib_ids if ":" in i and i.split(":", 1)[0] in libraries]
    items = []
    if wanted:
        runtime.wait_for_symbol_libraries(api, {i.split(":", 1)[0] for i in wanted})
        ids = [_proto.types.LibraryIdentifier(library_nickname=i.split(":", 1)[0], entry_name=i.split(":", 1)[1])
               for i in wanted]
        try:
            items = api(_proto.library.GetItemsFromLibrary(type=lt.LT_SYMBOL, document=document, item_ids=ids)).items
        except RuntimeError as e:  # the request fails only when every id is missing
            if "none of the requested items were found" not in str(e):
                raise
    found = set()
    for item in items:  # not in request order
        symbol = _proto.sch.SchematicSymbol()
        item.Unpack(symbol)
        found.add(f"{symbol.id.library_nickname}:{symbol.id.entry_name}")
        print(f"{symbol.id.library_nickname}:{symbol.id.entry_name}  units={symbol.unit_count or 1}")
        for child in symbol.items:
            if child.item.Is(_proto.sch.SchematicPin.DESCRIPTOR):
                pin = _proto.sch.SchematicPin()
                child.item.Unpack(pin)
                unit = child.unit.unit if child.HasField("unit") else "*"
                print(f"  unit {unit}  pin {pin.number:>3} {pin.name:12s} "
                      f"({pin.position.x_nm / 1e6 / GRID_MM:g}, {pin.position.y_nm / 1e6 / GRID_MM:g})  "
                      f"{_proto.types.ElectricalPinType.Name(pin.electrical_type)}")
        for unit in range(1, (symbol.unit_count or 1) + 1):
            box = _body_box(symbol, unit)
            print(f"  unit {unit}  body {sch_geometry.span(box) if box else 'none'}")
        for name, field in (("Reference", symbol.reference_field), ("Value", symbol.value_field)):
            if field.visible:
                print(f"  {name} at {_xy(_point(field.text.position))} {_justify(field.text)} "
                      f"{'vertical' if Schematic._upright(field.text) else 'horizontal'}")
    names = {}  # library -> its symbol names, for the hints
    for lib_id in lib_ids:
        if lib_id in found:
            continue
        library, colon, entry = lib_id.partition(":")
        if not colon:
            hint = "use Library:Symbol"
        elif library not in libraries:
            hint = runtime.unknown_library(library, libraries)
        else:
            if library not in names:
                listed = api(_proto.library.GetLibraryItems(type=lt.LT_SYMBOL, nickname=[library])).items
                names[library] = [i.entry_name for i in listed]
            close = runtime.close_names(entry, names[library])
            hint = f"{library} has {', '.join(close)}" if close else f"nothing like it in {library}"
        print(f"not found: {lib_id} ({hint})")
    return found


def pins_command(api, lib_ids, directory):
    """print_library_pins through a document created as `directory`/probe.kicad_sch (the server's project
    directory) before the libraries load, so the project's sym-lib-table rows exist."""
    doc = api(_proto.project.CreateDocument(type=_proto.types.DOCTYPE_SCHEMATIC,
                                            path=str(Path(directory) / "probe.kicad_sch"))).document
    return print_library_pins(api, doc, lib_ids)


def probe_pins(lib_ids, project_dir=None):
    """pins_command on a server in a temporary directory (the project stays unlocked and free of probe
    files), with `project_dir`'s sym-lib-table rows made absolute."""
    with tempfile.TemporaryDirectory(prefix="kicaddy-pins-") as tmp:
        paths = ()
        if project_dir is not None:
            project_dir = Path(project_dir).resolve()
            symbols.probe_table(project_dir, Path(tmp))
            paths = (project_dir,)
        with _server(Path(tmp), paths) as api:
            return pins_command(api, lib_ids, Path(tmp))


def copy_symbols(pairs, project_dir):
    """[symbols.Copy] of `pairs` ([("Lib:Name", "library:name")]) on a probe server (as probe_pins, the project's
    own libraries included): each source symbol as KiCad's SaveCopyOfDocument writes it, renamed, with the
    symbols it is derived from under their own names."""
    copies = []
    project_dir = Path(project_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="kicaddy-copy-") as tmp:
        tmp = Path(tmp)
        symbols.probe_table(project_dir, tmp)
        with _server(tmp, (project_dir,)) as api:
            e, t = _proto.editor, _proto.types
            api(_proto.project.CreateDocument(type=t.DOCTYPE_SCHEMATIC, path=str(tmp / "probe.kicad_sch")))
            for source, target in pairs:
                if source.count(":") != 1 or target.count(":") != 1:
                    raise ValueError(f"--copy {source} {target}: give Library:Name twice")
                library, name = source.split(":")
                new_library, new_name = target.split(":")
                runtime.wait_for_symbol_libraries(api, {library})
                chain, current = [], name
                while current:
                    try:
                        doc = api(_proto.project.OpenDocument(type=t.DOCTYPE_SYMBOL,
                                                              path=f"{library}:{current}")).document
                    except RuntimeError as err:
                        raise ValueError(f"--copy: no symbol {library}:{current} ({err})") from None
                    file = tmp / f"copy{len(copies)}_{len(chain)}.kicad_sym"
                    api(e.SaveCopyOfDocument(document=doc, path=str(file), options=e.SaveOptions(overwrite=True)))
                    api(_proto.project.CloseDocument(document=doc))
                    block = symbols.symbol_blocks(file.read_text())[current]
                    chain.append((current, block))
                    current = symbols.extends(block)
                copies.append(symbols.Copy(new_library, new_name, symbols.renamed(chain[0][1], name, new_name),
                                           chain[:0:-1]))
    return copies


def symbol_command(tables, directory, copies=()):
    """`kicaddy symbol`: write pin tables and symbols copied from other libraries (`copies`: (source, target)
    "Library:Name" pairs) into project libraries, then load them through KiCad and print their pin offsets.
    Exit status 1 on a bad table or copy, or a library KiCad does not load."""
    try:
        specs = [symbols.load(t) for t in tables]
        copied = copy_symbols(copies, directory) if copies else []
        for line in symbols.write(Path(directory).resolve(), specs, copied):
            print(line)
    except (ValueError, OSError, RuntimeError) as e:  # bad table or copy, unwritable file, no runtime, busy
        print(f"error: {e}")
        return 1
    ids = [f"{s.library}:{s.name}" for s in specs] + [f"{c.library}:{c.name}" for c in copied]
    try:
        found = probe_pins(ids, directory)
    except RuntimeError as e:
        print(f"KiCad could not load the library: {e}")
        return 1
    missing = [i for i in ids if i not in found]
    if missing:
        print(f"KiCad did not load: {' '.join(missing)}")
        return 1
    return 0


def board_command(path, dry_run=False, delete_extra=False, upgrade=False):
    """`kicaddy board`: update a saved project's board from its schematic (Project.sync_board) on a server of
    its own. Exit status 1 when KiCad reports an error, the board is in another release's format without
    `upgrade`, or the project is busy."""
    try:
        root = runtime.project_root(path)
        board = root.with_suffix(".kicad_pcb")
        current = bootstrap.load_current()
        foreign = board.exists() and saved_release(board, current["full_version"])
        if foreign and not dry_run and not upgrade:
            version, saved, ours = foreign
            print(f"error: {board.name} is in file format {version}, saved by {saved}; a save rewrites it in that "
                  f"of KiCad {ours}, which {saved} cannot open. Pass --upgrade when that is wanted, or --dry-run")
            return 1
        with _server(root.parent) as api:
            lines, ok = Project.open(api, root).sync_board(dry_run, delete_extra)
    except (ValueError, RuntimeError, bootstrap.SetupError) as e:  # no runtime, old KiCad, a busy project
        print(f"error: {e}")
        return 1
    print("\n".join(lines))
    return 0 if ok else 1


def _arguments(extra=None):
    parser = argparse.ArgumentParser()
    if extra:
        extra(parser)
    return parser.parse_args()


def run(build, name, page="A4", title="", comments=(), out_dir=None):
    """Entry point for a design script. Exit status 1 on netlist mismatch, any ERC violation, or any lint
    issue. The plots are written only on exit status 0; a failing build removes the ones an earlier build
    left, so no drawing on disk shows another state than the saved files."""
    args = _arguments(lambda p: p.add_argument("--out", default=out_dir, help="output directory"))
    out = Path(args.out or Path(sys.argv[0]).resolve().parent).resolve()
    out.mkdir(parents=True, exist_ok=True)
    server = _live.attach(out) if _live is not None else _server(out)
    with server as api:
        project = Project(api, out, name, page=page, title=title, comments=comments)
        project.script = Path(sys.argv[0]).resolve()
        expected = build(project.root)
        project.commit()
        if _live is not None:
            _live.adopt(project)

        actual = project.netlist()
        print_nets(actual)
        got, want = {frozenset(m) for _, m in actual}, {frozenset(n) for n in expected}
        ok = got == want
        if not ok:
            print(f"NETLIST MISMATCH\n  missing:    {[sorted(n) for n in want - got]}\n"
                  f"  unexpected: {[sorted(n) for n in got - want]}")
            for hint in crossing_hints(project):
                print(hint)

        violations = project.erc()
        print_erc(violations)
        issues = lint_issues(project)
        print_lint(issues)

        passed = ok and not violations and not issues
        if passed:
            for s in project.sheets:
                stem = s.path.stem
                for kind in ("png", "svg"):
                    print(f"{kind}: {plot(api, s.document, kind, out / f'{stem}.{kind}')}")
                for path in plot_cropped(api, s.document, out / f"{stem}_crop.png"):
                    print(f"crop: {path}")
            print(f"pdf: {plot(api, project.root.document, 'pdf', out / f'{name}.pdf', all_sheets=True)}")
        else:
            for stem in (s.path.stem for s in project.sheets):
                for old in (out / f"{stem}.png", out / f"{stem}.svg", out / f"{stem}_crop.png",
                            *out.glob(f"{stem}_crop_r*c*.png")):
                    old.unlink(missing_ok=True)
            (out / f"{name}.pdf").unlink(missing_ok=True)
            print("plots: none (the build failed)")
    return 0 if passed else 1


if __name__ == "__main__":
    command = sys.argv.pop(1) if len(sys.argv) > 1 else None
    if command == "pins":
        args = _arguments(lambda p: (p.add_argument("lib_ids", nargs="+", help="Library:Symbol"),
                                     p.add_argument("--dir", type=Path, help="project directory")))
        try:
            found = probe_pins(args.lib_ids, args.dir)
        except RuntimeError as e:  # no runtime, a busy project, a library that does not load
            print(f"error: {e}")
            sys.exit(1)
        sys.exit(0 if found >= set(args.lib_ids) else 1)
    elif command == "symbol":
        args = _arguments(lambda p: (p.add_argument("tables", nargs="*", type=Path, help="pin table JSON"),
                                     p.add_argument("--copy", nargs=2, action="append", default=[],
                                                    metavar=("SOURCE", "TARGET")),
                                     p.add_argument("--dir", type=Path, required=True, help="project directory")))
        sys.exit(symbol_command(args.tables, args.dir, [tuple(c) for c in args.copy]))
    elif command == "board":
        args = _arguments(lambda p: (p.add_argument("path", help="project directory, .kicad_pro, or root .kicad_sch"),
                                     p.add_argument("--dry-run", action="store_true"),
                                     p.add_argument("--delete-extra", action="store_true"),
                                     p.add_argument("--upgrade", action="store_true")))
        sys.exit(board_command(args.path, args.dry_run, args.delete_extra, args.upgrade))
    else:
        print(__doc__)
