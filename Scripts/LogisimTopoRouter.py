#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LogisimTopoRouter - topological sorter / planner for Logisim & Logisim-evolution schematics.

Reads a Logisim project (``.circ``), rebuilds a bit-exact netlist of every schematic it
contains and writes a re-planned version of the design:

* ``<name>_topo.circ``    - the same project with every circuit re-drawn in topological order
                            (primary inputs on the left, logic in level columns, primary outputs
                            on the right; one sheet per circuit, i.e. an *atlas*);
* ``<name>_topo.png`` / ``.svg`` (``<name>_topo_<circuit>.*`` for every sheet of a larger
                            project) - pictures in a Xilinx PlanAhead flavoured style: framed
                            pages with a title block, cut into pages when a sheet is huge, plus
                            an atlas index (hierarchy tree, totals, legend);
* ``<name>_topo.v``       - a declarative (structural) Verilog netlist, one module per circuit.

Statistics (cells, gate types, feedback cycles, I/O tables, bidirectional buses) are printed to
the console and can be dumped as JSON.

The look of the sheets, the layout and the routing policy live in ``LogisimTopoRouter.style.json``
next to this script (``--style`` overrides it).

How the netlist is rebuilt
--------------------------
* wires are split where a port or another wire end touches them, then unioned by shared points;
* tunnels with equal labels are joined bit by bit;
* splitters are resolved at the *bit* level (``bit<i>`` attributes), so buses, bit taps and
  bus re-assembly are exact and splitters/tunnels become transparent for the analysis;
* port positions come from the Logisim sources (2.7.1 and evolution 3.8.0): gates, plexers,
  wiring, memory, I/O and the two default sub-circuit appearances plus custom ``<appear>``.

How the sheets are planned
--------------------------
* levels are the longest combinational paths; flip-flops / RAM / hierarchical blocks cut the
  data flow (their outputs start a new level) and the remaining feedback loops are reported;
* cells are placed in level columns; rows are ordered by bary-centre sweeps to minimise crossings;
* local connections are drawn as wires by a maze router, everything far away becomes a *named*
  net (tunnel tags), which is how large schematics stay readable - and how the author of these
  schematics draws them by hand;
* Logisim has no bidirectional ports: such buses are kept as ``X_in``/``X_out`` pin pairs driven
  by tri-state buffers, are reported, and optionally become ``inout`` in the Verilog output.

Usage
-----
    python3 LogisimTopoRouter.py Logisim/Evolution/PPU_Evo.circ
    python3 LogisimTopoRouter.py Logisim/2C0x_PPU.circ -o out/ --circuit PPU_2C02G --routing wires
    python3 LogisimTopoRouter.py 6502.circ --no-route --json stats.json      # analysis only

Author: emu-russia/breaks, issue #1391.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import heapq
import json
import math
import os
import re
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque

__version__ = "3.0"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STYLE_FILE = os.path.join(HERE, "LogisimTopoRouter.style.json")

GRID = 10                                   # Logisim's coordinate grid, in pixels
DIRS = ("east", "west", "north", "south")
REVERSE = {"east": "west", "west": "east", "north": "south", "south": "north"}


# ======================================================================================
# Logisim geometry primitives (data/Location.java, data/Bounds.java)
# ======================================================================================

def translate(dx, dy, facing, dist, right=0):
    """Location.translate(Direction facing, int dist, int right)."""
    if facing == "east":
        return (dx + dist, dy + right)
    if facing == "west":
        return (dx - dist, dy - right)
    if facing == "north":
        return (dx + right, dy - dist)
    return (dx - right, dy + dist)           # south


def rotate_point(dx, dy, to, frm="east"):
    """Location.rotate(from, to): east->north 90deg (y,-x), 180deg (-x,-y), 270deg (-y,x)."""
    deg = (DIRS.index(to) - DIRS.index(frm)) % 4
    if deg == 1:
        return (dy, -dx)
    if deg == 2:
        return (-dx, -dy)
    if deg == 3:
        return (-dy, dx)
    return (dx, dy)


def rotate_bounds(x, y, w, h, to, frm="east"):
    """Bounds.rotate(from, to, 0, 0) - Java semantics (truncating division)."""
    deg = (DIRS.index(to) - DIRS.index(frm)) % 4
    h2 = -(-h // 2) if h < 0 else h // 2     # Java's -h / 2 truncates towards zero
    if deg == 1:
        return (y, -x - w, h, w)
    if deg == 2:
        return (-x - w, -y - h, w, h)
    if deg == 3:
        return (-y - h, x, h, w)
    return (x, y, w, h)


def jdiv(a, b):
    """Integer division with Java semantics (truncation towards zero)."""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def bounds_union(boxes):
    xs0 = [b[0] for b in boxes]
    ys0 = [b[1] for b in boxes]
    xs1 = [b[0] + b[2] for b in boxes]
    ys1 = [b[1] + b[3] for b in boxes]
    return (min(xs0), min(ys0), max(xs1) - min(xs0), max(ys1) - min(ys0))


# ======================================================================================
# Style
# ======================================================================================

DEFAULT_STYLE = {
    "format": 2,
    "name": "plan-ahead",
    "description": "Xilinx PlanAhead flavoured schematic style.",
    "sheet": {
        "margin": 60,              # distance between the outer and the inner frame
        "frame_color": "#7a0000",
        "frame_width": 2,
        "inner_frame": True,
        "title_block": True,
        "background": "#ffffff",
        "header": True,            # level headers on top of every column
        "guides": True,            # dotted lines between the columns / bands
        "grid_refs": True,         # numbered / lettered zones in the frame
        "band_labels": True,       # "BAND n" left of every band of a wrapped sheet
    },
    "layout": {
        "column_gap": 70,          # routing channel between two level columns
        "row_gap": 30,             # vertical clearance between two rows
        "band_gap": 140,           # clearance between the bands of a wrapped sheet
        "max_rows": 44,            # wrap into bands when a column gets higher (0 = never)
        "io_columns": True,        # inputs in the first / outputs in the last column
        "io_pitch": 20,            # row pitch of the I/O pins
        "sweeps": 24,              # crossing-minimisation effort
        "margin_top": 120,         # title and notes above the first row
        "margin_bottom": 60,
        "pin_margin": 150,         # room for the I/O pins and their labels
    },
    "routing": {
        "mode": "auto",            # auto | wires | labels
        "max_row_span": 8,         # a branch is wired when it spans at most ... rows
        "max_column_span": 3,      # ... and at most ... columns
        "backward": "label",       # label | wire : branches that go against the flow
        "stub": 20,                # length of the pin stubs
        "track_pitch": 10,
        "bend_penalty": 40,
        "max_detour": 2.5,         # give up wiring when the detour exceeds len*max_detour
        "bus_wire_max": 4,         # a port with more bits than this gets net names, not a cable
        "search_limit": 60000,     # A* expansions per wire
        "heuristic_weight": 1.0,   # > 1: weighted A*, faster but longer wires
        "wire_names": True,        # print the net name next to local wires
    },
    "symbols": {
        "shape": "ansi",           # ansi | box
        "gate_size": 50,
        "not_size": 30,
        "show_idle_inputs": True,
        "stroke": "#000000",
        "stroke_width": 2,
        "fill": "#fffbe6",
        "memory_fill": "#e8f0ff",
        "block_fill": "#f4f4f4",
        "io_fill": "#ffffff",
        "pin_font": 12,
        "label_font": 11,
        "name_font": 14,
        "instance_names": True,    # U12 above every cell
    },
    "colors": {
        "wire": "#000000",
        "bus": "#000000",
        "bus_width": 3.5,
        "wire_width": 1.5,
        "junction": "#000000",
        "junction_radius": 3,
        "input": "#0000aa",
        "output": "#aa0000",
        "power": "#aa0000",
        "ground": "#0000aa",
        "label": "#006000",
        "label_fill": "#eeffee",
        "net_name": "#333333",
        "instance": "#555555",
        "clock": "#007700",
        "clock_fill": "#fff6c8",
        "constant": "#666666",
        "constant_fill": "#f4f4f4",
        "state": "#1a1a7a",
        "idle": "#bbbbbb",
        "note": "#444444",
        "warning": "#cc0000",
        "header": "#7a0000",
    },
    "text": {
        "font": "SansSerif",
        "size": 12,
        "title_size": 22,
        "small": 10,
    },
    "png": {
        "enabled": True,
        "scale": 2,                # pixels per Logisim unit
        "supersample": 2,
        "max_dimension": 16000,    # a sheet that would exceed these becomes several pages
        "max_pixels": 48000000,
        "min_scale": 0.4,          # ... rather than being scaled below this
        "page_overlap": 40,        # what a page shows beyond its cut
        "index": True,             # draw the atlas index sheet
    },
    "svg": {
        "enabled": True,
        "index": True,
    },
    "verilog": {
        "enabled": True,
        "gate_style": "primitive",  # primitive | assign
        "merge_bidir": True,        # X_in/X_out pin pairs become one inout port
        "clock": "input",           # input | comment : how a Logisim Clock is emitted
        "indent": "  ",
    },
    "bidir": {
        # pin pairs that describe one external bidirectional bus (Logisim has no Bidir pins);
        # the output of a pair must be driven by tri-state elements to be merged into an inout
        "pair_patterns": ["^(?P<base>.+?)[_/](?P<dir>in|out)$"],
    },
}


def deep_merge(base, extra):
    out = dict(base)
    for key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def load_style(path=None):
    """Load the style JSON on top of the built-in defaults."""
    candidates = [path] if path else []
    candidates.append(DEFAULT_STYLE_FILE)
    for cand in candidates:
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                return deep_merge(DEFAULT_STYLE, json.load(fh))
        except FileNotFoundError:
            if cand == path:
                raise SystemExit("error: style file not found: %s" % cand)
            continue
        except (OSError, ValueError) as exc:
            raise SystemExit("error: cannot read style %s (%s)" % (cand, exc))
    return json.loads(json.dumps(DEFAULT_STYLE))


def rgb(text, default=(0, 0, 0)):
    """'#rrggbb' -> (r, g, b)."""
    if isinstance(text, (tuple, list)):
        return tuple(text[:3])
    h = str(text or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except (ValueError, IndexError):
        return tuple(default)


def hexc(color):
    return "#%02x%02x%02x" % tuple(color[:3])


def mix(color, other, t):
    """Blend two rgb tuples (t = share of `other`)."""
    return tuple(int(round(c * (1 - t) + o * t)) for c, o in zip(color, other))


# ======================================================================================
# Small helpers
# ======================================================================================

class UnionFind:
    __slots__ = ("parent",)

    def __init__(self):
        self.parent = {}

    def add(self, item):
        if item not in self.parent:
            self.parent[item] = item

    def find(self, item):
        parent = self.parent
        if item not in parent:
            parent[item] = item
            return item
        root = item
        while parent[root] != root:
            root = parent[root]
        while parent[item] != root:            # path compression
            parent[item], item = root, parent[item]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb
            return True
        return False

    def groups(self):
        out = defaultdict(list)
        for item in self.parent:
            out[self.find(item)].append(item)
        return out


LOC_RE = re.compile(r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)")


def parse_loc(text):
    if text is None:
        return None
    m = LOC_RE.match(str(text).strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def fmt_loc(pt):
    return "(%d,%d)" % (int(pt[0]), int(pt[1]))


VER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def parse_version(text):
    m = VER_RE.search(text or "")
    if not m:
        return None
    return tuple(int(g) for g in m.groups() if g is not None) + ((0,) if m.group(3) is None else ())


def version_cmp(a, b):
    a = a or (0,)
    b = b or (0,)
    pad = max(len(a), len(b))
    a = a + (0,) * (pad - len(a))
    b = b + (0,) * (pad - len(b))
    return (a > b) - (a < b)


def text_width(text, size):
    """Rough AWT-like string width (SansSerif)."""
    return int(round(len(text) * size * 0.56))


def snap(v, grid=GRID):
    return int(math.floor(v / float(grid) + 0.5)) * grid


def indent_text(text, pad):
    return "\n".join((pad + line) if line else line for line in text.splitlines())

# ======================================================================================
# XML model
# ======================================================================================

PORT_IN, PORT_OUT, PORT_IO, PORT_LINK, PORT_NC, PORT_PULL = "in", "out", "io", "link", "nc", "pull"


class Port:
    """One connection point of a component: offset from `loc`, electrical role, name, width."""
    __slots__ = ("dx", "dy", "dir", "name", "width")

    def __init__(self, dx, dy, dir=PORT_IN, name="", width=1):
        self.dx, self.dy = int(dx), int(dy)
        self.dir = dir
        self.name = name
        self.width = width

    @property
    def pos(self):
        return (self.dx, self.dy)

    def __repr__(self):
        return "Port(%d,%d,%s,%s,%d)" % (self.dx, self.dy, self.dir, self.name, self.width)


class Comp:
    """A component instance ("cell") of a circuit, in document order."""
    __slots__ = ("idx", "name", "lib_key", "lib", "loc", "attrs", "elem", "facing", "ports", "bbox",
                 "sub", "kind", "exact", "split_map", "split_widths", "notes", "port_sigs", "port_net",
                 "pins", "through", "block_through", "sink_ports", "src_ports", "level", "col", "row",
                 "band", "iname", "bit_key", "new_loc", "new_facing", "new_attrs", "sym", "tap",
                 "ext", "app")

    def __init__(self, idx, name, lib_key, lib, loc, attrs, elem):
        self.idx = idx
        self.name = name
        self.lib_key = lib_key          # value of the `lib` attribute (None for sub-circuits)
        self.lib = lib                  # library description, e.g. "#Gates"
        self.loc = loc
        self.attrs = attrs
        self.elem = elem
        self.facing = attrs.get("facing") or default_facing(name)
        self.ports = []                 # original geometry
        self.bbox = (0, 0, 0, 0)
        self.sub = ""                   # referenced circuit (sub-circuit instances)
        self.kind = "other"
        self.exact = False              # ports come from the geometry model
        self.split_map = None           # splitter: [(end, thread)] per incoming bit
        self.split_widths = None        # splitter: width of the combined end + every split end
        self.notes = []
        self.port_sigs = {}             # port index -> [Sig id] (one per bit)
        self.port_net = {}              # port index -> PhysNet id
        self.pins = []                  # sub-circuit: the Pin of the referenced circuit per port
        self.through = {}               # analysis: {out port: [in ports]}
        self.block_through = None
        self.sink_ports = []
        self.src_ports = []
        self.level = 0                  # analysis: topological level
        self.col = self.row = self.band = 0     # layout: column / row / band
        self.iname = ""                 # instance name
        self.bit_key = None             # bit index inside a bit-sliced structure
        self.new_loc = None             # layout: new location / facing / attributes / symbol
        self.new_facing = None
        self.new_attrs = None
        self.sym = None
        self.tap = None
        self.ext = False                  # an instance of a circuit loaded from another file
        self.app = None                   # sub-circuit: the Appearance of the referenced circuit

    # -- attributes -------------------------------------------------------------------
    def a(self, name, default=None):
        return self.attrs.get(name, default)

    def abool(self, name, default=False):
        raw = self.attrs.get(name)
        return default if raw is None else str(raw).strip().lower() == "true"

    def aint(self, name, default=0):
        raw = self.attrs.get(name)
        if raw is None:
            return default
        try:
            return int(str(raw).strip(), 0)
        except ValueError:
            try:
                return int(float(str(raw).strip()))
            except ValueError:
                return default

    @property
    def label(self):
        return (self.attrs.get("label") or "").strip()

    def port_pos(self, i):
        p = self.ports[i]
        return (self.loc[0] + p.dx, self.loc[1] + p.dy)

    def __repr__(self):
        return "<Comp #%d %s %s>" % (self.idx, self.name, fmt_loc(self.loc))


# electrical role of a pin by its port direction, used all over the tool
SOURCE_KINDS = ("source", "io_in")       # cells that only drive nets
WIRING_KINDS = ("wiring", "text")


def default_facing(name):
    """Logisim omits attributes equal to their default."""
    if name in ("Ground", "Pull Resistor"):
        return "south"
    if name == "Power":
        return "north"
    if name == "LED":
        return "west"
    return "east"


def _elem_attrs(elem):
    out = {}
    for a in elem.findall("a"):
        name = a.get("name")
        if name is None:
            continue
        val = a.get("val")
        if val is None:
            val = (a.text or "").strip("\n")
        out[name] = val
    return out


class Circuit:
    def __init__(self, elem):
        self.elem = elem
        self.name = elem.get("name") or "?"
        self.attrs = _elem_attrs(elem)
        self.appear = elem.find("appear")
        self.comps = []
        self.wires = []                  # [(a, b)]
        self.warnings = []
        self.notes = []
        self.nets = []                   # physical nets [PhysNet]
        self.sigs = []                   # bit-level signals [Sig]
        self.cells = []                  # comps that take part in the schematic
        # analysis results (filled by analyse_circuit)
        self.levels = {}
        self.out_level = {}
        self.cycles = []
        self.loop_groups = []
        self.stats = {}
        self.order = 0                   # hierarchy sheet number
        self.children = []               # [(Comp, Circuit)] in order of first use
        self.comb = None                 # combinational input->output paths of the block
        self.texts = []

    def pin_comps(self, outputs=None):
        out = []
        for c in self.comps:
            if c.name == "Pin" and c.lib_key is not None and c.kind == "io":
                if outputs is None or c.abool("output") == outputs:
                    out.append(c)
        return out

    def warn(self, text):
        if text not in self.warnings:
            self.warnings.append(text)

    def abool(self, name, default=False):
        raw = self.attrs.get(name)
        return default if raw is None else str(raw).strip().lower() == "true"

    @property
    def sheet_label(self):
        """Human readable title of the sheet: custom appearance title or the circuit name."""
        if self.appear is not None:
            texts = [(float(el.get("font-size", 12) or 12), (el.text or "").strip())
                     for el in self.appear if el.tag == "text" and (el.text or "").strip()]
            if texts:
                big = [t for t in texts if t[0] >= 12]
                if big:
                    return big[0][1]
        return self.name


class Project:
    def __init__(self, path, base=None):
        self.path = path
        self.base = base or os.path.dirname(os.path.abspath(path))   # where its libraries live
        self.tree = ET.parse(path)
        self.root = self.tree.getroot()
        if self.root.tag != "project":
            raise SystemExit("error: %s is not a Logisim project (<project> expected, got <%s>)"
                             % (path, self.root.tag))
        self.source = self.root.get("source") or ""
        self.version = parse_version(self.source)
        major = self.version[0] if self.version else 2
        self.dialect = "evolution" if major >= 3 else "classic"
        self.libs = {}
        self.loaded = {}                  # path -> Project | False: circuits other files contribute
        self.load_errors = {}             # path -> why a library file could not be read
        self.loading = set()
        for lib in self.root.findall("lib"):
            self.libs[lib.get("name")] = lib.get("desc", "")
        main = self.root.find("main")
        self.main = main.get("name") if main is not None else ""
        self.circuits = []
        self.by_name = {}
        for ce in self.root.findall("circuit"):
            circ = Circuit(ce)
            circ.project = self
            for el in ce:
                if el.tag == "comp":
                    key = el.get("lib")
                    lib = self.libs.get(key, "") if key is not None else ""
                    attrs = _elem_attrs(el)
                    comp = Comp(len(circ.comps), el.get("name") or "?", key, lib,
                                parse_loc(el.get("loc")) or (0, 0), attrs, el)
                    circ.comps.append(comp)
                elif el.tag == "wire":
                    a, b = parse_loc(el.get("from")), parse_loc(el.get("to"))
                    if a is not None and b is not None and a != b:
                        circ.wires.append((a, b))
            self.circuits.append(circ)
            if circ.name not in self.by_name:
                self.by_name[circ.name] = circ

    def ver_le(self, major, minor, patch=0):
        return self.version is not None and version_cmp(self.version, (major, minor, patch)) <= 0

    def circuit(self, name):
        return self.by_name.get(name)

    def external(self, lib_key):
        """The project a `file#name.circ` library stands for: logisim-evolution lets a project
        use the circuits of another file as a library.  None when the file cannot be read; the
        circuits of that file are analysed like the ones of this project."""
        path = os.path.join(self.base, lib_key[5:])
        if path in self.loading:
            return None
        proj = self.loaded.get(path)
        if proj is None:
            self.loading.add(path)
            try:
                proj = Project(path)
                proj.style = getattr(self, "style", None) or json.loads(json.dumps(DEFAULT_STYLE))
                classify(proj)
                for circ in proj.circuits:
                    build_netlist(circ, proj, Health())
                for circ in hierarchy_order(proj):
                    analyse_circuit(circ, proj)
                    name_circuit(circ, proj)
            except (SystemExit, OSError, ET.ParseError, ValueError) as exc:
                proj = False
                self.load_errors[path] = str(exc)
            finally:
                self.loading.discard(path)
            self.loaded[path] = proj
        return None if proj is False else proj

    def block_ref(self, comp):
        """(project, circuit) behind a sub-circuit instance of this project or of a loaded file."""
        owner = self.external(comp.lib) if comp.ext else self
        return owner, (owner.by_name.get(comp.sub) if owner is not None else None)


def classify(project):
    """Attach kind / geometry / sub-circuit reference to every component of the project."""
    for circ in project.circuits:
        for comp in circ.comps:
            comp.kind = comp_kind(comp, project)
            if comp.kind == "block":
                comp.sub = comp.name
    for circ in project.circuits:
        _subcircuit_geometry(circ, project)
        for comp in circ.comps:
            if comp.kind == "block":
                continue
            res = None
            if comp.kind != "other":
                res = lib_ports(comp, project)
            if res is None:
                if comp.kind == "text":
                    comp.kind = "text"
                elif comp.kind not in WIRING_KINDS:
                    comp.kind = "other"          # unknown library part: ports are inferred later
                comp.ports, comp.bbox, comp.exact = [], (0, 0, 0, 0), False
            else:
                comp.ports, comp.bbox = res
                comp.exact = True


def comp_kind(comp, project):
    name = comp.name
    lib = comp.lib or ""
    if comp.lib_key is None or lib.startswith("file#") or lib.startswith("jar#"):
        if comp.lib_key is None and name in project.by_name:
            return "block"
        if lib.startswith("file#") and project.external(lib) is not None:
            comp.ext = True
            return "block"
        return "other"
    if name == "Pin":
        return "io"
    if name in ("Tunnel", "Splitter", "Probe", "NoConnect"):
        return "wiring"
    if name in GATE_FUNCS or name == "Bit Extender":
        return "gate"
    if name in ("Multiplexer", "Demultiplexer", "Decoder", "Priority Encoder", "BitSelector"):
        return "plexer"
    if name in ("D Flip-Flop", "T Flip-Flop", "J-K Flip-Flop", "S-R Flip-Flop", "Register", "Counter",
                "Shift Register", "RAM", "ROM", "Random"):
        return "memory"
    if name in ("Constant", "Clock", "Power", "Ground"):
        return "source"
    if name == "Pull Resistor":
        return "pull"
    if name in ("Transistor", "Transmission Gate"):
        return "pass"
    if name == "Text":
        return "text"
    if name in ("LED", "Button", "Hex Digit Display", "7-Segment Display", "DotMatrix"):
        return "io"
    if name in ("Adder", "Subtractor", "Multiplier", "Divider", "Negator", "Comparator", "Shifter",
                "BitAdder", "BitFinder", "FPAdder", "FPDivider", "FPMultiplier"):
        return "arith"
    return "other"


# ======================================================================================
# Component geometry (port offsets and bounds), ported from the Logisim sources
# ======================================================================================
#
# `lib_ports(comp, project)` returns (ports, bbox) for a library component in its *original*
# orientation.  The port order is Logisim's `Port[]` order.  Sources: logisim-evolution 3.8.0
# (std/gates, std/plexers, std/wiring, std/memory, circuit/Splitter*, circuit/appear/*) and
# Logisim 2.7.1 for the classic dialect.

GATE_FUNCS = {
    "NOT Gate": "not", "Buffer": "buf", "AND Gate": "and", "OR Gate": "or", "NAND Gate": "nand",
    "NOR Gate": "nor", "XOR Gate": "xor", "XNOR Gate": "xnor", "Odd Parity": "xor",
    "Even Parity": "xnor", "Controlled Buffer": "tbuf", "Controlled Inverter": "tnot",
}


def gate_input_dy(n, size, index):
    """AbstractGate.getInputOffset(): the dy term."""
    if n <= 3:
        if size < 40:
            s0, sd, se = -5, 10, 10
        elif size < 60 or n <= 2:
            s0, sd, se = -10, 20, 20
        else:
            s0, sd, se = -15, 30, 30
    elif n == 4 and size >= 60:
        s0, sd, se = -5, 20, 0
    else:
        s0, sd, se = -5, 10, 10
    if n % 2 == 1:
        return s0 * (n - 1) + sd * index
    dy = s0 * n + sd * index
    if index >= n // 2:
        dy += se
    if n == 4 and size >= 60:
        dy -= 10
    return dy


def _box(w, h, facing, out_neg=0):
    """Bounds of a body drawn to the west of the origin (-w..0, -h/2..h/2)."""
    return rotate_bounds(-w, -(h // 2) if facing in ("east", "west") else 0, w, h, facing)


def _gate_input_xy(dx, dy, facing):
    if facing == "north":
        return (dy, dx)
    if facing == "south":
        return (dy, -dx)
    if facing == "west":
        return (dx, dy)
    return (-dx, dy)


def _gate(c, project):
    facing = c.facing
    size = c.aint("size", 50)
    n = max(2, c.aint("inputs", 5))
    width = c.aint("width", 1)
    fn = GATE_FUNCS[c.name]
    bonus = 10 if c.name in ("XOR Gate", "XNOR Gate") else 0
    neg_out = 10 if fn in ("nand", "nor", "xnor") else 0
    axis = size + bonus + neg_out
    any_neg = False
    ports = [Port(0, 0, PORT_OUT, "Y", width)]
    for i in range(n):
        neg = c.abool("negate%d" % i)
        any_neg = any_neg or neg
        dx = axis + (10 if neg else 0)
        x, y = _gate_input_xy(dx, gate_input_dy(n, size, i), facing)
        ports.append(Port(x, y, PORT_IN, "I%d" % (i + 1), width))
    w = size + bonus + neg_out + (10 if any_neg else 0)
    ni = n + 1 if n % 2 == 0 else n
    h = max(10 * ni, size)
    return ports, rotate_bounds(-w, -(h // 2), w, h, facing)


def _not(c, project):
    width = c.aint("width", 1)
    narrow = c.a("size", "30") == "20"
    dx, dy = translate(0, 0, REVERSE[c.facing], 20 if narrow else 30)
    w = 20 if narrow else 30
    bbox = {"south": (-9, -w, 18, w), "north": (-9, 0, 18, w),
            "west": (0, -9, w, 18)}.get(c.facing, (-w, -9, w, 18))
    return [Port(0, 0, PORT_OUT, "Y", width), Port(dx, dy, PORT_IN, "A", width)], bbox


def _buffer(c, project):
    width = c.aint("width", 1)
    dx, dy = translate(0, 0, REVERSE[c.facing], 20)
    bbox = {"south": (-9, -20, 18, 20), "north": (-9, 0, 18, 20),
            "west": (0, -9, 20, 18)}.get(c.facing, (-20, -9, 20, 18))
    return [Port(0, 0, PORT_OUT, "Y", width), Port(dx, dy, PORT_IN, "A", width)], bbox


def _controlled(c, project):
    width = c.aint("width", 1)
    inverter = c.name == "Controlled Inverter"
    w = 30 if (inverter and c.a("size", "30") != "20") else 20
    d = w - 20
    rev = REVERSE[c.facing]
    ax, ay = translate(0, 0, rev, 20 + d)
    cx, cy = translate(0, 0, rev, 10 + d, 10 if c.a("control", "right") == "left" else -10)
    bbox = {"north": (-10, 0, 20, w), "south": (-10, -w, 20, w),
            "west": (0, -10, w, 20)}.get(c.facing, (-w, -10, w, 20))
    return [Port(0, 0, PORT_OUT, "Y", width), Port(ax, ay, PORT_IN, "A", width),
            Port(cx, cy, PORT_IN, "EN", 1)], bbox


def _pin(c, project):
    return [Port(0, 0, PORT_IN if c.abool("output") else PORT_OUT, c.label or "PIN",
                 c.aint("width", 1))], _pin_box(c)


def _pin_box(c):
    """Pin.java: a small square behind the connection point."""
    bits = c.aint("width", 1)
    chars = 1 if bits <= 1 else (bits + 3) // 4
    w = 20 if chars <= 2 else 10 * chars
    facing = c.facing
    if facing == "west":
        return (0, -10, w, 20)
    if facing == "north":
        return (-w // 2, 0, w, 20)
    if facing == "south":
        return (-w // 2, -20, w, 20)
    return (-w, -10, w, 20)


def _tunnel(c, project):
    return [Port(0, 0, PORT_LINK, c.label, c.aint("width", 1))], _tunnel_box(c)


def _tunnel_box(c):
    size = font_size(c.a("font", c.a("labelfont", "SansSerif plain 12")), 12)
    text = c.label or ""
    bw = max(10, size * len(text) // 2)
    bh = max(10, size)
    return (-bw // 2 - 3, -bh // 2 - 3, bw + 6, bh + 6)


def font_size(font, default=12):
    m = re.search(r"(\d+)\s*$", font or "")
    return int(m.group(1)) if m else default


def _single(c, project, dir, name, width=None):
    return [Port(0, 0, dir, name or c.label or name, c.aint("width", 1) if width is None else width)], (0, 0, 0, 0)


def _constant(c, project):
    bits = c.aint("width", 1)
    chars = (bits + 3) // 4
    w = 16 if chars <= 2 else 6 + 10 * chars
    facing = c.facing
    if facing == "east":
        bbox = (-w, -8, w, 16)
    elif facing == "west":
        bbox = (0, -8, w, 16)
    elif facing == "south":
        bbox = (-w // 2, -16, w, 16)
    else:
        bbox = (-w // 2, 0, w, 16)
    return [Port(0, 0, PORT_OUT, "C", bits)], bbox


def _clock(c, project):
    return [Port(0, 0, PORT_OUT, c.label or "CLK", 1)], _pin_box(c)


def _transistor(c, project):
    facing = c.facing
    dx, dy = {"north": (0, 1), "east": (-1, 0), "south": (0, -1), "west": (1, 0)}[facing]
    width = c.aint("width", 1)
    if project.dialect == "evolution":
        top_right = c.a("selloc", "tr") == "tr"
        flip = (facing in ("north", "west")) == top_right
        delta = 0 if top_right else 20
    else:
        # Logisim 2.7.1: attribute `gate` = "tl" / "br"
        top_left = c.a("gate", "tl") == "tl"
        flip = (facing in ("south", "west")) == top_left
        delta = -20 if top_left else 0
    if flip:
        gx, gy = 20 * (dx + dy), 20 * (-dx + dy)
    else:
        gx, gy = 20 * (dx - dy), 20 * (dx + dy)
    bbox = {"north": (-20 + delta, 0, 20, 40), "south": (-20 + delta, -40, 20, 40),
            "west": (0, -delta, 40, 20)}.get(facing, (-40, -delta, 40, 20))
    # as in Transistor.java: the source end is declared OUTPUT, the drain end INPUT (the
    # cell kind "pass" remembers that the two ends are electrically symmetric)
    return [Port(0, 0, PORT_OUT, "S", width), Port(40 * dx, 40 * dy, PORT_IN, "D", width),
            Port(gx, gy, PORT_IN, "G", 1)], bbox


def _transgate(c, project):
    facing = c.facing
    dx, dy = {"north": (0, 1), "east": (-1, 0), "south": (0, -1), "west": (1, 0)}[facing]
    width = c.aint("width", 1)
    top_left = c.a("gate", "tl") == "tl"
    flip = (facing in ("south", "west")) == top_left
    g1 = (20 * (dx - dy), 20 * (dx + dy))
    g0 = (20 * (dx + dy), 20 * (-dx + dy))
    if flip:
        g0, g1 = g1, g0
    bbox = rotate_bounds(0, -20, 40, 40, facing, "west")
    return [Port(0, 0, PORT_OUT, "S", width), Port(40 * dx, 40 * dy, PORT_IN, "D", width),
            Port(g0[0], g0[1], PORT_IN, "G0", 1), Port(g1[0], g1[1], PORT_IN, "G1", 1)], bbox


def _bitextender(c, project):
    iw, ow = c.aint("in_width", 8), c.aint("out_width", 16)
    ports = [Port(0, 0, PORT_OUT, "Y", ow), Port(-40, 0, PORT_IN, "A", iw)]
    if c.a("type", "zero") == "input":
        ports.append(Port(-20, -20, PORT_IN, "CTRL", 1))
    return ports, (-40, -20, 40, 40)


def _probe(c, project):
    return [Port(0, 0, PORT_IN, "P", c.aint("width", 16))], (0, 0, 0, 0)


def _noconnect(c, project):
    return [Port(0, 0, PORT_NC, "NC", c.aint("width", 1))], (-5, -5, 10, 10)


def _text(c, project):
    return [], (0, 0, 0, 0)


# -- splitters -------------------------------------------------------------------------

def splitter_default_map(fanout, bits, order=1):
    """SplitterAttributes.computeDistribution(): bit -> end (0-based), -1 when nowhere."""
    ret = [0] * bits
    if order >= 0:
        if fanout >= bits:
            for i in range(bits):
                ret[i] = i
        else:
            per = bits // fanout
            extra = bits % fanout
            cur, left = -1, 0
            for i in range(bits):
                if left == 0:
                    cur += 1
                    left = per
                    if extra > 0:
                        left += 1
                        extra -= 1
                ret[i] = cur
                left -= 1
    else:
        if fanout >= bits:
            for i in range(bits):
                ret[i] = fanout - 1 - i
        else:
            per = bits // fanout
            extra = bits % fanout
            cur, left = -1, 0
            for i in range(bits - 1, -1, -1):
                if left == 0:
                    cur += 1
                    left = per
                    if extra > 0:
                        left += 1
                        extra -= 1
                ret[i] = cur
                left -= 1
    return ret


def _splitter(c, project):
    fanout = max(1, c.aint("fanout", 2))
    incoming = max(1, c.aint("incoming", 1))
    facing = c.facing
    if project.dialect == "evolution":
        appear = c.a("appear", "left")
        gap = c.aint("spacing", 1) * 10
    else:
        appear = c.a("appear", "legacy" if project.ver_le(2, 6, 3) else "left")
        gap = 10
    justify = 0 if appear in ("center", "legacy") else (1 if appear == "right" else -1)
    width = 20
    if facing in ("north", "south"):
        m = 1 if facing == "north" else -1
        if justify == 0:
            dx0 = gap * (((fanout + 1) // 2) - 1)
        else:
            dx0 = -10 if m * justify < 0 else 10 + gap * (fanout - 1)
        dy0 = -m * width
        ddx, ddy = -gap, 0
    else:
        m = -1 if facing == "west" else 1
        dx0 = m * width
        if justify == 0:
            dy0 = -gap * (fanout // 2)
        else:
            dy0 = 10 if m * justify > 0 else -(10 + gap * (fanout - 1))
        ddx, ddy = 0, gap
    ends = [(dx0 + i * ddx, dy0 + i * ddy) for i in range(fanout)]
    # bit -> end
    bit_end = [0] * incoming
    default = splitter_default_map(fanout, incoming, 1)
    for i in range(incoming):
        raw = c.attrs.get("bit%d" % i)
        if raw is None or raw == "none":
            bit_end[i] = default[i] if raw is None else -1
            continue
        try:
            val = int(raw)
        except ValueError:
            bit_end[i] = -1
            continue
        bit_end[i] = val if 0 <= val < fanout else -1
    # Splitter.configurePorts(): thread of a bit inside its end, width of every end
    end_width = [0] * (fanout + 1)
    thread = [0] * incoming
    for i, e in enumerate(bit_end):
        if e >= 0:
            thread[i] = end_width[e]
            end_width[e] += 1
    c.split_map = list(zip(bit_end, thread))
    c.split_widths = [incoming] + end_width
    ports = [Port(0, 0, PORT_LINK, "B", incoming)]
    for i, (x, y) in enumerate(ends):
        ports.append(Port(x, y, PORT_LINK, "B%d" % i, end_width[i]))
    xs = [0] + [p[0] for p in ends]
    ys = [0] + [p[1] for p in ends]
    return ports, (min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)


# -- plexers ---------------------------------------------------------------------------

def _plexer_enable(c, project):
    """The enable pin of the evolution plexers appeared after 2.6.4 and is off since 3.6.2."""
    if project.dialect == "classic":
        return c.abool("enable", False)
    return c.abool("enable", project.ver_le(3, 6, 1))


def _plexer_sel(c):
    selloc = c.a("selloc", "bl")
    return selloc == "bl", (1 if selloc == "bl" else -1)


def _mux(c, project):
    facing = c.facing
    wide = c.a("size", "40") != "20"
    bot_left, sel_mult = _plexer_sel(c)
    data_w = c.aint("width", 1)
    sel_w = c.aint("select", 1)
    enable = _plexer_enable(c, project)
    inputs = 1 << sel_w
    if inputs == 2:
        w, s = (30 if wide else 20), (20 if wide else 10)
        if facing == "west":
            ends, sel = [(w, -10), (w, 10)], (s, sel_mult * 20)
        elif facing == "north":
            ends, sel = [(-10, w), (10, w)], (sel_mult * -20, s)
        elif facing == "south":
            ends, sel = [(-10, -w), (10, -w)], (sel_mult * -20, -s)
        else:
            ends, sel = [(-w, -10), (-w, 10)], (-s, sel_mult * 20)
    else:
        w, s = (40 if wide else 20), (20 if wide else 10)
        dx, dy = -(inputs // 2) * 10, -(inputs // 2) * 10
        if facing == "west":
            dx, sel = w, (s, sel_mult * (dy + 10 * inputs))
            ends = [(dx, dy + 10 * i) for i in range(inputs)]
        elif facing == "north":
            dy, sel = w, (sel_mult * dx, s)
            ends = [(dx + 10 * i, dy) for i in range(inputs)]
        elif facing == "south":
            dy, sel = -w, (sel_mult * dx, -s)
            ends = [(dx + 10 * i, dy) for i in range(inputs)]
        else:
            dx, sel = -w, (-s, sel_mult * (dy + 10 * inputs))
            ends = [(dx, dy + 10 * i) for i in range(inputs)]
    if not wide and facing in ("east", "west") and bot_left:
        sel = (sel[0] - 10, sel[1])
    elif not wide and facing in ("north", "south") and not bot_left:
        sel = (sel[0], sel[1] - 10)
    ports = [Port(x, y, PORT_IN, "I%d" % i, data_w) for i, (x, y) in enumerate(ends)]
    ports.append(Port(sel[0], sel[1], PORT_IN, "SEL", sel_w))
    if enable:
        ex, ey = translate(sel[0], sel[1], facing, 10)
        ports.append(Port(ex, ey, PORT_IN, "EN", 1))
    ports.append(Port(0, 0, PORT_OUT, "Y", data_w))
    if inputs == 2:
        w = 30 if wide else 20
        bbox = rotate_bounds(-w, -20, w, 40, facing)
    else:
        w = 40 if wide else 20
        offs = -(inputs // 2) * 10 - 10
        length = inputs * 10 + 20 + (0 if wide else -5)
        if not wide and facing in ("south", "west"):
            offs += 5
        bbox = rotate_bounds(-w, offs, w, length, facing)
    return ports, bbox


def _demux(c, project):
    facing = c.facing
    bot_left, sel_mult = _plexer_sel(c)
    data_w = c.aint("width", 1)
    sel_w = c.aint("select", 1)
    enable = _plexer_enable(c, project)
    outputs = 1 << sel_w
    if outputs == 2:
        if facing == "west":
            ends, sel = [(-30, -10), (-30, 10)], (-20, sel_mult * 20)
        elif facing == "north":
            ends, sel = [(-10, -30), (10, -30)], (sel_mult * -20, -20)
        elif facing == "south":
            ends, sel = [(-10, 30), (10, 30)], (sel_mult * -20, 20)
        else:
            ends, sel = [(30, -10), (30, 10)], (20, sel_mult * 20)
    else:
        dx = -(outputs // 2) * 10
        dy = dx
        if facing == "west":
            dx, sel = -40, (-20, sel_mult * (dy + 10 * outputs))
            ends = [(dx, dy + 10 * i) for i in range(outputs)]
        elif facing == "north":
            dy, sel = -40, (sel_mult * dx, -20)
            ends = [(dx + 10 * i, dy) for i in range(outputs)]
        elif facing == "south":
            dy, sel = 40, (sel_mult * dx, 20)
            ends = [(dx + 10 * i, dy) for i in range(outputs)]
        else:
            dx, sel = 40, (20, sel_mult * (dy + 10 * outputs))
            ends = [(dx, dy + 10 * i) for i in range(outputs)]
    ports = [Port(x, y, PORT_OUT, "Y%d" % i, data_w) for i, (x, y) in enumerate(ends)]
    ports.append(Port(sel[0], sel[1], PORT_IN, "SEL", sel_w))
    if enable:
        ex, ey = translate(sel[0], sel[1], facing, -10)
        ports.append(Port(ex, ey, PORT_IN, "EN", 1))
    ports.append(Port(0, 0, PORT_IN, "A", data_w))
    if outputs == 2:
        bbox = rotate_bounds(0, -25, 30, 50, facing)
    else:
        bbox = rotate_bounds(0, -(outputs // 2) * 10 - 10, 40, outputs * 10 + 20, facing)
    return ports, bbox


def _decoder(c, project):
    facing = c.facing
    top_right = c.a("selloc", "bl") == "tr"
    sel_w = c.aint("select", 1)
    enable = _plexer_enable(c, project)
    outputs = 1 << sel_w
    vertical = facing in ("north", "south")
    if outputs == 2:
        if vertical:
            y = -10 if facing == "north" else 10
            ends = [(-30, y), (-10, y)] if top_right else [(10, y), (30, y)]
        else:
            x = -10 if facing == "west" else 10
            ends = [(x, 10), (x, 30)] if top_right else [(x, -30), (x, -10)]
    else:
        if vertical:
            dy = -20 if facing == "north" else 20
            dx = -10 * outputs if top_right else 0
            ends = [(dx + 10 * i, dy) for i in range(outputs)]
        else:
            dx = -20 if facing == "west" else 20
            dy = 0 if top_right else -10 * outputs
            ends = [(dx, dy + 10 * i) for i in range(outputs)]
    ports = [Port(x, y, PORT_OUT, "Y%d" % i, 1) for i, (x, y) in enumerate(ends)]
    ports.append(Port(0, 0, PORT_IN, "SEL", sel_w))
    ex, ey = translate(0, 0, facing, -10)
    if enable:
        ports.append(Port(ex, ey, PORT_IN, "EN", 1))
    reversed_ = (facing == "west" or facing == "north") != top_right
    if outputs == 2:
        y = 0 if reversed_ else -40
        bbox = rotate_bounds(-20, y - 5, 30, 50, facing)
    else:
        y = -10 if reversed_ else -(outputs * 10 + 10)
        bbox = rotate_bounds(-20, y, 40, outputs * 10 + 20, facing)
    return ports, bbox


# -- memory ----------------------------------------------------------------------------

FF_INPUTS = {"D Flip-Flop": 1, "T Flip-Flop": 1, "J-K Flip-Flop": 2, "S-R Flip-Flop": 2}


def _flipflop(c, project):
    n = FF_INPUTS[c.name]
    classic = project.dialect == "classic" or c.a("appearance") == "classic"
    if classic:
        ports = ([Port(-40, 20, PORT_IN, "D"), Port(-40, 0, PORT_IN, "CLK")] if n == 1 else
                 [Port(-40, 0, PORT_IN, "J"), Port(-40, 20, PORT_IN, "K"), Port(-40, 10, PORT_IN, "CLK")])
        ports += [Port(0, 0, PORT_OUT, "Q"), Port(0, 20, PORT_OUT, "nQ"),
                  Port(-10, 30, PORT_IN, "CLR"), Port(-30, 30, PORT_IN, "PRE")]
        return ports, (-40, -10, 40, 40)
    ports = ([Port(-10, 10, PORT_IN, "D"), Port(-10, 50, PORT_IN, "CLK")] if n == 1 else
             [Port(-10, 10, PORT_IN, "J"), Port(-10, 30, PORT_IN, "K"), Port(-10, 50, PORT_IN, "CLK")])
    ports += [Port(50, 10, PORT_OUT, "Q"), Port(50, 50, PORT_OUT, "nQ"),
              Port(20, 60, PORT_IN, "CLR"), Port(20, 0, PORT_IN, "PRE")]
    return ports, (-10, 0, 60, 60)


def _register(c, project):
    w = c.aint("width", 8)
    classic = project.dialect == "classic" or c.a("appearance") == "classic"
    if classic:
        ports = [Port(0, 0, PORT_OUT, "Q", w), Port(-30, 0, PORT_IN, "D", w),
                 Port(-20, 20, PORT_IN, "CLK"), Port(-10, 20, PORT_IN, "CLR"), Port(-30, 10, PORT_IN, "EN")]
        return ports, (-30, -20, 30, 40)
    xs = 10 * max(4, (8 * w + 50) // 10 + 1)
    ports = [Port(60, 30, PORT_OUT, "Q", w), Port(0, 30, PORT_IN, "D", w),
             Port(0, 70, PORT_IN, "CLK"), Port(30, 90, PORT_IN, "CLR"), Port(0, 50, PORT_IN, "EN")]
    return ports, (0, 0, xs, 100)


def _shift_register(c, project):
    w = c.aint("width", 1)
    length = max(1, c.aint("length", 8))
    parallel = c.abool("parallel", True)
    classic = project.dialect == "classic" or c.a("appearance") == "classic"
    if classic:
        box_w = 20 + 10 * length if parallel else 30
        ports = [Port(0, 0, PORT_IN, "IN", w), Port(0, -10, PORT_IN, "SH"), Port(0, 10, PORT_IN, "CK"),
                 Port(10, 20, PORT_IN, "CLR"), Port(box_w, 0, PORT_OUT, "OUT", w)]
        if parallel:
            ports.append(Port(10, -20, PORT_IN, "LD"))
            for i in range(length):
                ports.append(Port(20 + 10 * i, -20, PORT_IN, "TAP%d" % i, w))
                ports.append(Port(20 + 10 * i, 20, PORT_OUT, "TAPO%d" % i, w))
        return ports, ((0, -20, 20 + 10 * length, 40) if parallel else (0, -20, 30, 40))
    # ShiftRegister.java (evolution appearance): 100 px wide block, 20 px per stage
    ports = [Port(120, 70 + 20 * length, PORT_OUT, "OUT", w), Port(0, 80, PORT_IN, "IN", w),
             Port(0, 40, PORT_IN, "SH"), Port(0, 50, PORT_IN, "CK"), Port(0, 20, PORT_IN, "CLR")]
    if parallel:
        ports.append(Port(0, 30, PORT_IN, "LD"))
        for i in range(length):
            ports.append(Port(0, 90 + 20 * i, PORT_IN, "TAP%d" % i, w))
            if i < length - 1:
                ports.append(Port(120, 90 + 20 * i, PORT_OUT, "TAPO%d" % i, w))
    return ports, (0, 0, 120, 80 + 20 * length)


def _counter(c, project):
    w = c.aint("width", 8)
    if project.dialect == "classic" or c.a("appearance") == "classic":
        # Counter.java: OUT, IN, CK, CLR, LD, UD, EN, CARRY
        ports = [Port(0, 0, PORT_OUT, "Q", w), Port(-30, 0, PORT_IN, "D", w),
                 Port(-20, 20, PORT_IN, "CLK"), Port(-10, 20, PORT_IN, "CLR"),
                 Port(-30, -10, PORT_IN, "LD"), Port(-20, -20, PORT_IN, "UD"),
                 Port(-30, 10, PORT_IN, "EN"), Port(0, 10, PORT_OUT, "CARRY")]
        return ports, (-30, -20, 30, 40)
    # Counter.java, evolution appearance
    sym = 150 + jdiv(w - 8, 5) * 10
    y = 120 if w == 1 else 110
    ports = [Port(sym + 40, y, PORT_OUT, "Q", w), Port(0, y, PORT_IN, "D", w),
             Port(0, 80, PORT_IN, "CLK"), Port(0, 20, PORT_IN, "CLR"),
             Port(0, 30, PORT_IN, "LD"), Port(0, 50, PORT_IN, "UD"),
             Port(0, 70, PORT_IN, "EN"), Port(sym + 40, 50, PORT_OUT, "CARRY")]
    return ports, (0, 0, sym + 40, 110 + 20 * w)


def _random(c, project):
    """Logisim 2.7.1 "Random": the counter without load / direction / carry."""
    w = c.aint("width", 8)
    return [Port(0, 0, PORT_OUT, "Q", w), Port(-30, 0, PORT_IN, "D", w),
            Port(-20, 20, PORT_IN, "CLK"), Port(-10, 20, PORT_IN, "CLR"),
            Port(-30, 10, PORT_IN, "EN")], (-30, -20, 30, 40)


def _ram(c, project):
    aw, dw = c.aint("addrWidth", 8), c.aint("dataWidth", 8)
    classic = project.dialect == "classic"
    if not classic and c.a("appearance") != "classic":
        classic_shape = False
    else:
        classic_shape = True
    if project.dialect == "classic":
        ports = [Port(0, 0, PORT_IO, "DATA", dw), Port(-140, 0, PORT_IN, "ADDR", aw),
                 Port(-90, 40, PORT_IN, "CS")]
        bus = c.a("bus", "combined")
        if bus == "combined":
            ports += [Port(-70, 40, PORT_IN, "CLK"), Port(-30, 40, PORT_IN, "CLR"), Port(-50, 40, PORT_IN, "OE")]
        elif bus == "asynch":
            ports += [Port(-30, 40, PORT_IN, "CLR"), Port(-50, 40, PORT_IN, "OE")]
        else:
            ports += [Port(-140, 20, PORT_IN, "DIN", dw), Port(-110, 40, PORT_IN, "WE"),
                      Port(-70, 40, PORT_IN, "CLK"), Port(-30, 40, PORT_IN, "CLR"), Port(-50, 40, PORT_IN, "OE")]
        return ports, (-140, -40, 140, 80)
    is_rom = c.name == "ROM"
    sep = c.a("databus", "bibus") == "bibus"
    line = c.a("line", "single")
    line_en = (not is_rom) and c.a("enables", "byte") == "line"
    trig = c.a("trigger", "rising")
    sync = trig in ("rising", "falling")
    # RamAppearance: port counts
    if line_en:
        nr_le = {"dual": 2, "quad": 4, "octo": 8}.get(line, 0)
        nr_dout = nr_le if nr_le else 1
    else:
        nr_le, nr_dout = 0, 1
    nr_din = nr_dout if sep else 0
    nr_oe = 0 if is_rom else (1 if (not sep or not line_en) else 0)
    nr_we = 0 if is_rom else 1
    nr_clk = 0 if is_rom else (0 if (not sync and not line_en) else 1)
    nr_be = 0
    if not is_rom and not line_en and sync and c.a("byteenables", "NobyteEnables") == "byteEnables":
        nr_be = 0 if dw < 9 else (dw + 7) >> 3
    nr_clr = 1 if c.abool("clearpin") else 0
    ctrl = 60
    if not is_rom and line_en:
        ctrl += (0 if classic_shape else 30) + nr_le * 10
    elif not is_rom:
        ctrl += 20 + (10 if sync else 0) + nr_be * 10
    data_y = ctrl + (10 if (not classic_shape and dw == 1) else 0)
    xoffset = 40 if sep else 50
    ports = [Port(0, 10, PORT_IN, "ADDR", aw)]
    for i in range(nr_din):
        ports.append(Port(0, data_y + 10 * i, PORT_IN, "DIN%d" % i, dw))
    for i in range(nr_dout):
        x = 240 + (0 if sep else 10)
        ports.append(Port(x, data_y + 10 * i, PORT_OUT if sep else PORT_IO, "DOUT%d" % i, dw))
    base = 40 if (line_en and classic_shape) else 70
    if nr_oe:
        ports.append(Port(0, 20 if (line_en and classic_shape) else 60, PORT_IN, "OE"))
    if nr_we:
        ports.append(Port(0, 30 if (line_en and classic_shape) else 50, PORT_IN, "WE"))
    if nr_clk:
        ports.append(Port(0, base + nr_le * 10 + nr_be * 10, PORT_IN, "CLK"))
    for i in range(nr_le):
        ports.append(Port(0, base + 10 * i, PORT_IN, "LE%d" % i))
    for i in range(nr_be):
        ports.append(Port(0, base + (nr_be - i - 1) * 10, PORT_IN, "BE%d" % i))
    if nr_clr:
        ports.append(Port(40, 0, PORT_IN, "CLR"))
    if classic_shape:
        return ports, (0, 0, 200 + xoffset, 140)
    length = max(dw * 20, (nr_le + 1) * 10)
    return ports, (0, 0, 200 + xoffset, ctrl + length)


def _io_ports(c, project):
    if c.name == "LED":
        return [Port(0, 0, PORT_IN, c.label or "LED", c.aint("width", 1))], rotate_bounds(0, -10, 20, 20, c.facing, "west")
    if c.name == "Button":
        return [Port(0, 0, PORT_OUT, c.label or "BTN", 1)], rotate_bounds(-20, -10, 20, 20, c.facing)
    if c.name == "Hex Digit Display":
        return [Port(0, 0, PORT_IN, "D", 4), Port(10, 0, PORT_IN, "DP", 1)], (-15, -60, 40, 60)
    if c.name == "7-Segment Display":
        coords = [(20, 0), (30, 0), (20, 60), (10, 60), (0, 60), (10, 0), (0, 0), (30, 60)]
        return [Port(x, y, PORT_IN, "S%d" % i) for i, (x, y) in enumerate(coords)], (-5, 0, 40, 60)
    if c.name == "DotMatrix":
        cols, rows = max(1, c.aint("matrixcols", 5)), max(1, c.aint("matrixrows", 7))
        mode = c.a("inputtype", "column")
        if mode == "column":
            return [Port(10 * i, 0, PORT_IN, "C%d" % i, rows) for i in range(cols)], (-5, -10 * rows, 10 * cols, 10 * rows)
        if mode == "row":
            return [Port(0, 10 * i, PORT_IN, "R%d" % i, cols) for i in range(rows)], (0, -5, 10 * cols, 10 * rows)
        return [Port(0, 0, PORT_IN, "SEL", cols)], (0, -5, 10 * cols, 10)
    return None


def _arith_box(ports):
    return ports, (-140, -40, 140, 80)


def _comparator(c, project):
    w = c.aint("width", 8)
    return [Port(0, -10, PORT_OUT, "GT"), Port(0, 0, PORT_OUT, "EQ"), Port(0, 10, PORT_OUT, "LT"),
            Port(-140, -10, PORT_IN, "A", w), Port(-140, 10, PORT_IN, "B", w)], (-140, -40, 140, 80)


def _adder(c, project):
    w = c.aint("width", 8)
    gs = c.abool("sub", False)
    ports = [Port(0, 0, PORT_OUT, "S", w), Port(0, 10, PORT_OUT, "COUT"),
             Port(-140, 0, PORT_IN, "A", w), Port(-140, 10, PORT_IN, "B", w)]
    ports.append(Port(-140, 20, PORT_IN, "CIN" if c.name == "Adder" else "BI", 1))
    return ports, (-140, -40, 140, 80)


LIB_PORTS = {
    "NOT Gate": _not, "Buffer": _buffer, "AND Gate": _gate, "OR Gate": _gate, "NAND Gate": _gate,
    "NOR Gate": _gate, "XOR Gate": _gate, "XNOR Gate": _gate, "Odd Parity": _gate, "Even Parity": _gate,
    "Controlled Buffer": _controlled, "Controlled Inverter": _controlled,
    "Pin": _pin, "Probe": _probe, "Tunnel": _tunnel, "Constant": _constant, "Clock": _clock,
    "Ground": lambda c, p: _single(c, p, PORT_OUT, "GND"), "Power": lambda c, p: _single(c, p, PORT_OUT, "VCC"),
    "Pull Resistor": lambda c, p: _single(c, p, PORT_PULL, "PULL", 0),
    "Transistor": _transistor, "Transmission Gate": _transgate, "Bit Extender": _bitextender,
    "Splitter": _splitter, "Text": _text, "Multiplexer": _mux, "Demultiplexer": _demux,
    "Decoder": _decoder, "D Flip-Flop": _flipflop, "T Flip-Flop": _flipflop, "J-K Flip-Flop": _flipflop,
    "S-R Flip-Flop": _flipflop, "Register": _register, "Counter": _counter, "Shift Register": _shift_register,
    "RAM": _ram, "ROM": _ram, "Random": _random, "Adder": _adder, "Comparator": _comparator,
    "Subtractor": _adder, "LED": _io_ports, "Button": _io_ports, "Hex Digit Display": _io_ports,
    "7-Segment Display": _io_ports, "DotMatrix": _io_ports, "NoConnect": _noconnect,
}


def lib_ports(comp, project):
    fn = LIB_PORTS.get(comp.name)
    if fn is None:
        return None
    try:
        res = fn(comp, project)
    except (KeyError, ValueError, TypeError, ZeroDivisionError, IndexError):
        return None
    return res


# ======================================================================================
# Sub-circuit appearances
# ======================================================================================

class Appearance:
    """Ports of a sub-circuit box: offsets from the anchor in the appearance's own facing."""
    __slots__ = ("ports", "bbox", "facing", "shapes", "custom", "style", "anchor")

    def __init__(self, ports, bbox, facing="east", shapes=None, custom=False, style="default",
                 anchor=(0, 0)):
        self.ports = ports              # [(dx, dy, pin Comp)]
        self.bbox = bbox
        self.facing = facing
        self.anchor = anchor            # the anchor inside the appearance drawing
        self.shapes = shapes or []      # custom drawing: [(tag, attrs, text)]
        self.custom = custom
        self.style = style              # default | holycross


def _shape_bounds(el):
    try:
        tag = el.tag
        if tag == "rect":
            x, y = float(el.get("x")), float(el.get("y"))
            return (int(x), int(y), int(float(el.get("width"))), int(float(el.get("height"))))
        if tag == "ellipse":
            cx, cy = float(el.get("cx")), float(el.get("cy"))
            rx, ry = float(el.get("rx")), float(el.get("ry"))
            return (int(cx - rx), int(cy - ry), int(2 * rx), int(2 * ry))
        if tag == "line":
            x1, y1, x2, y2 = (float(el.get(k)) for k in ("x1", "y1", "x2", "y2"))
            return (int(min(x1, x2)), int(min(y1, y2)), int(abs(x2 - x1)), int(abs(y2 - y1)))
        nums = [float(v) for v in re.split(r"[ ,]+", (el.get("points") or "").strip()) if v]
        if tag in ("polygon", "polyline") and len(nums) >= 2:
            xs, ys = nums[0::2], nums[1::2]
            return (int(min(xs)), int(min(ys)), int(max(xs) - min(xs)), int(max(ys) - min(ys)))
        if tag == "path":
            nums = [float(v) for v in re.findall(r"-?\d+\.?\d*", el.get("d") or "")]
            xs, ys = nums[0::2], nums[1::2]
            if xs and ys:
                return (int(min(xs)), int(min(ys)), int(max(xs) - min(xs)), int(max(ys) - min(ys)))
    except (TypeError, ValueError):
        pass
    return None


def _num(el, name, default):
    try:
        return float(el.get(name, default))
    except (TypeError, ValueError):
        return default


def _snap5(v):
    return int(math.floor(v / 5.0 + 0.5)) * 5


def _parse_pair(text):
    """'120,130' -> (120, 130) (the `pin` attribute of a circ-port)."""
    if not text:
        return None
    try:
        parts = [float(v) for v in re.split(r"[ ,;]+", text.strip())]
        return (int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        return None


def appearance_mode(circ, project):
    """Which appearance Logisim uses for instances of `circ` (see XmlCircuitReader)."""
    mode = circ.attrs.get("appearance")
    if mode is None:
        if circ.appear is not None and any(el.tag == "circ-port" for el in circ.appear):
            return "custom"
        if project.dialect != "classic" and project.source.endswith("-HC"):
            return "evolution"
        return "classic"
    if mode == "fpga":
        return "evolution"
    return mode


def circuit_appearance(circ, project):
    """The port geometry of instances of `circ`.

    XmlCircuitReader: a saved <appear> is honoured only for `appearance="custom"`; otherwise
    the appearance is recomputed from the pins - "classic" -> DefaultClassicAppearance,
    "evolution" -> DefaultHolyCrossAppearance, "logisim_evolution" -> DefaultEvolutionAppearance
    (evolution 3.8.0 circuit/appear/*.java)."""
    circ.app_mode = mode = appearance_mode(circ, project)
    has_shapes = circ.appear is not None and any(el.tag == "circ-port" for el in circ.appear)
    if mode == "custom" and has_shapes:
        return _custom_appearance(circ)
    if mode == "classic":
        return _classic_appearance(circ)
    if mode in ("evolution", "fpga"):
        return _holycross_appearance(circ)
    return _evolution_appearance(circ, "circuitnamedboxfixedsize" in circ.attrs
                                 and circ.abool("circuitnamedboxfixedsize"))


def _appear_loc(el):
    """Location of a <circ-port> / <circ-anchor>: the centre of its rectangle, on the 10 px grid
    (AppearanceSvgReader.getLocation); without width / height the point itself."""
    if el.get("width") is not None and el.get("height") is not None:
        px = int(math.floor(_num(el, "x", 0) + _num(el, "width", 0) / 2.0 + 0.5))
        py = int(math.floor(_num(el, "y", 0) + _num(el, "height", 0) / 2.0 + 0.5))
    else:
        px, py = int(_num(el, "x", 0)), int(_num(el, "y", 0))
    return int(math.floor((px + 5) / 10.0)) * 10, int(math.floor((py + 5) / 10.0)) * 10


def _port_is_input(el):
    """Whether a <circ-port> stands for an input pin: its `dir`, else its size (radius 4 = in, 5 = out)."""
    if el.get("dir") is not None:
        return el.get("dir").strip() == "in"
    return int(math.floor(float(el.get("width") or 0) / 2.0 + 0.5)) == 4


def _custom_appearance(circ):
    anchor, facing = (0, 0), "east"
    for el in circ.appear:
        if el.tag == "circ-anchor":
            anchor = _appear_loc(el)
            facing = el.get("facing") or "east"
    by_loc = {}
    for c in circ.comps:
        if c.name == "Pin":
            by_loc[c.loc] = c
    out, boxes = [], []
    for el in circ.appear:
        if el.tag != "circ-port":
            continue
        pin = by_loc.get(_parse_pair(el.get("pin")))
        if pin is None:
            continue
        try:
            if _port_is_input(el) == pin.abool("output"):
                continue                # a port that contradicts its pin is not created
        except ValueError:
            continue
        x, y = _appear_loc(el)
        out.append((x - anchor[0], y - anchor[1], pin))
        boxes.append((x - anchor[0], y - anchor[1], 0, 0))
    shapes = []
    for el in circ.appear:
        if el.tag in ("circ-port", "circ-anchor", "circ-origin"):
            continue
        b = _shape_bounds(el)
        if b:
            boxes.append((b[0] - anchor[0], b[1] - anchor[1], b[2], b[3]))
        shapes.append((el.tag, dict(el.attrib), (el.text or "").strip()))
    bbox = bounds_union(boxes) if boxes else (0, 0, 0, 0)
    return Appearance(out, bbox, facing, shapes, custom=True, anchor=anchor)


# DefaultHolyCrossAppearance: widths of the printable ASCII characters in a 10pt font
_ASCII_W10 = [
    3, 4, 5, 8, 6, 10, 9, 3, 4, 4, 5, 8, 3, 4, 3, 3,
    6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 3, 3, 8, 8, 8, 5,
    11, 7, 7, 8, 8, 7, 6, 8, 8, 3, 3, 7, 6, 9, 8, 8,
    7, 8, 7, 7, 5, 8, 7, 9, 6, 7, 6, 4, 3, 4, 8, 5,
    5, 6, 6, 5, 6, 6, 4, 6, 6, 2, 2, 5, 2, 10, 6, 6,
    6, 6, 4, 5, 4, 6, 6, 8, 6, 6, 5, 6, 3, 6,
]


def _text_w10(text):
    w = 0
    for ch in text:
        w += _ASCII_W10[ord(ch) - 32] if " " <= ch <= "~" else 8
    return w


def _holycross_appearance(circ):
    """`appearance="evolution"`: 10 px pin pitch, anchor on the east side, name on top."""
    pins = circ.pin_comps()
    west = sorted([p for p in pins if not p.abool("output")], key=_pin_sort_key)
    east = sorted([p for p in pins if p.abool("output")], key=_pin_sort_key)
    max_left = max([_text_w10(p.label) for p in west] or [0])
    max_right = max([_text_w10(p.label) for p in east] or [0])
    num_east, num_west = len(east), len(west)
    width = max(100, (2 * 5 + max_left + max_right + 15 + 9) // 10 * 10)
    height = max(40, 10 * max(num_east, num_west) + 30 + 5)
    if num_east > 0:
        anchor = (width, 30)
    elif num_west > 0:
        anchor = (0, 30)
    else:
        anchor = (0, 0)
    rx, ry = 0, 0
    ports = []
    for i, pin in enumerate(west):
        ports.append((rx - anchor[0], ry + 30 + 10 * i - anchor[1], pin))
    for i, pin in enumerate(east):
        ports.append((rx + width - anchor[0], ry + 30 + 10 * i - anchor[1], pin))
    return Appearance(ports, (rx - anchor[0], ry - anchor[1], width, height), style="holycross")


def _pin_sort_key(c):
    return (c.loc[1], c.loc[0])          # Location.sortVertical: top before bottom


def _classic_appearance(circ):
    edge = {d: [] for d in DIRS}
    for pin in circ.pin_comps():
        edge[REVERSE[pin.facing]].append(pin)
    for d in DIRS:
        edge[d].sort(key=_pin_sort_key)
    n_n, n_s, n_e, n_w = len(edge["north"]), len(edge["south"]), len(edge["east"]), len(edge["west"])
    max_vert, max_horz = max(n_n, n_s), max(n_e, n_w)

    def dim(this, others):
        if this < 3:
            return 30
        return 10 * this if others == 0 else 10 * this + 10

    def offs(nf, no, mo):
        mt = max(nf, no)
        if mt <= 1:
            base = 15 if mo == 0 else 10
        elif mt == 2:
            base = 10
        else:
            base = 5 if mo == 0 else 10
        return base + 10 * jdiv(mt - nf, 2)

    width, height = dim(max_vert, max_horz), dim(max_horz, max_vert)
    o_e, o_w = offs(n_e, n_w, max_vert), offs(n_w, n_e, max_vert)
    o_n, o_s = offs(n_n, n_s, max_horz), offs(n_s, n_n, max_horz)
    if n_e > 0:
        ax, ay = width, o_e
    elif n_n > 0:
        ax, ay = o_n, 0
    elif n_w > 0:
        ax, ay = 0, o_w
    elif n_s > 0:
        ax, ay = o_s, height
    else:
        ax = ay = 0
    r_x = int(math.floor((50 + ax) / 10.0 + 0.5)) * 10
    r_y = int(math.floor((50 + ay) / 10.0 + 0.5)) * 10
    ports = []
    for i, pin in enumerate(edge["west"]):
        ports.append((r_x - (r_x + ax), r_y + o_w + 10 * i - (r_y + ay), pin))
    for i, pin in enumerate(edge["east"]):
        ports.append((r_x + width - (r_x + ax), r_y + o_e + 10 * i - (r_y + ay), pin))
    for i, pin in enumerate(edge["north"]):
        ports.append((r_x + o_n + 10 * i - (r_x + ax), r_y - (r_y + ay), pin))
    for i, pin in enumerate(edge["south"]):
        ports.append((r_x + o_s + 10 * i - (r_x + ax), r_y + height - (r_y + ay), pin))
    return Appearance(ports, (r_x - (r_x + ax), r_y - (r_y + ay), width, height))


def _evolution_appearance(circ, fixed):
    pins = circ.pin_comps()
    west = sorted([p for p in pins if not p.abool("output")], key=_pin_sort_key)
    east = sorted([p for p in pins if p.abool("output")], key=_pin_sort_key)
    dy = 20                                   # ((12 + 3 + 5) / 10) * 10
    thight = 20                               # ((12 + 10) / 10) * 10
    max_left = max([len(p.label) for p in west] or [0])
    max_right = max([len(p.label) for p in east] or [0])
    name = circ.name or ""
    title_w = len(name) * 8
    text_w = 200 if fixed else max((max_left + max_right) * 8 + 35, title_w + 15)
    width = (text_w // 10) * 10 + 20
    max_vert = max(len(east), len(west))
    height = max_vert * dy + thight if max_vert > 0 else 10 + thight
    if east:
        anchor = (width, 10)
    elif west:
        anchor = (0, 10)
    else:
        anchor = (0, 0)
    rx, ry = 0, 0                             # only the offset to the anchor matters
    ports = []
    for i, pin in enumerate(west):
        ports.append((rx - anchor[0], ry + 10 + dy * i - anchor[1], pin))
    for i, pin in enumerate(east):
        ports.append((rx + width - anchor[0], ry + 10 + dy * i - anchor[1], pin))
    return Appearance(ports, (rx - anchor[0], ry - anchor[1], width, height))


def _subcircuit_geometry(circ, project):
    """Ports and bounds of every sub-circuit instance of `circ` (SubcircuitFactory.computePorts)."""
    cache = {}
    for comp in circ.comps:
        if comp.kind != "block":
            continue
        owner, ref = project.block_ref(comp)
        if ref is None:
            comp.ports, comp.bbox, comp.exact, comp.pins = [], (0, 0, 0, 0), False, []
            circ.warn("sub-circuit %s: referenced circuit not found" % comp.sub)
            continue
        app = cache.get(id(ref))
        if app is None:
            app = cache[id(ref)] = circuit_appearance(ref, owner)
        comp.app = app
        facing = comp.facing
        items = []
        for dx, dy, pin in app.ports:
            if facing != app.facing:
                dx, dy = rotate_point(dx, dy, facing, app.facing)
            items.append((dx, dy, pin))
        items.sort(key=lambda t: (t[0], t[1]))          # TreeMap<Location, ...>: x then y
        comp.pins = [pin for _, _, pin in items]
        ports = []
        for dx, dy, pin in items:
            ports.append(Port(dx, dy, PORT_IN if not pin.abool("output") else PORT_OUT,
                              pin.label or ("P%d" % len(ports)), pin.aint("width", 1)))
        comp.ports = ports
        bx, by, bw, bh = app.bbox
        if facing != app.facing:
            comp.bbox = rotate_bounds(bx, by, bw, bh, facing, app.facing)
        else:
            comp.bbox = (bx, by, bw, bh)
        comp.exact = True
        if not comp.ext and (comp, ref) not in circ.children:
            circ.children.append((comp, ref))           # a loaded file is no sheet of this project

# ======================================================================================
# Netlist extraction
# ======================================================================================
#
# physical net : all points joined by wires (wires are split wherever a port or another
#                wire end lies on them - Logisim connects a pin that sits anywhere on a wire)
# signal (sig) : one bit of connectivity = physical-net bit + tunnels (by label)
#                + splitters (by their `bit<i>` mapping)

from bisect import bisect_left


class PhysNet:
    __slots__ = ("id", "points", "ports", "width", "conflict", "tunnel")

    def __init__(self, id):
        self.id = id
        self.points = set()
        self.ports = []                 # [(Comp, port index)]
        self.width = 1
        self.conflict = False
        self.tunnel = ""                # tunnel label on this net, if any


class Sig:
    """One bit-signal of the circuit (after tunnels and splitters)."""
    __slots__ = ("id", "atoms", "terms", "drivers", "sinks", "ios", "name", "word", "width_conflict")

    def __init__(self, id):
        self.id = id
        self.atoms = []                 # [(PhysNet id, bit)]
        self.terms = []                 # [(Comp, port index, bit in port)]
        self.drivers = []               # terms that drive the signal
        self.sinks = []                 # terms that read the signal
        self.ios = []                   # pass / weak / inout terms
        self.name = ""
        self.word = None                # WordNet this bit belongs to
        self.width_conflict = False

    def comps(self):
        seen = []
        for c, _, _ in self.terms:
            if c not in seen:
                seen.append(c)
        return seen

    def has_port(self, comp, pi):
        return any(c is comp and i == pi for c, i, _ in self.terms)

    def __repr__(self):
        return "<Sig #%d %s (%d terminals)>" % (self.id, self.name, len(self.terms))


class Health:
    """How well the geometry model explained the wiring of a project."""
    def __init__(self):
        self.leaf_ends = 0
        self.unattributed = 0
        self.near_miss = Counter()      # type -> leaf ends that miss a modelled port by a few px
        self.inferred = Counter()       # unknown type -> ports inferred from wiring
        self.dangling = 0
        self.conflict_width = 0
        self.undriven = 0
        self.multi_driver = 0


def repair_wires(wires, points):
    """The wires as Logisim keeps them in memory (WireRepair, run after every change and after
    loading): a wire is cut wherever the end of another wire or a pin lies on it, and pieces
    lying over each other become one.  [(a, b)] along the axis, without duplicates; the
    wires may carry more (a net)."""
    on_x, on_y = defaultdict(set), defaultdict(set)      # y -> x on a horizontal wire, x -> y on a vertical
    for w in wires:
        a, b = w[0], w[1]
        for x, y in (a, b):                             # an end cuts wires in both directions
            on_x[y].add(x)
            on_y[x].add(y)
    for x, y in points:
        on_x[y].add(x)
        on_y[x].add(y)
    out = set()
    for w in wires:
        a, b = w[0], w[1]
        if a[1] == b[1]:
            lo, hi = sorted((a[0], b[0]))
            line = sorted(x for x in on_x[a[1]] if lo <= x <= hi)
            pts = [(x, a[1]) for x in line]
        elif a[0] == b[0]:
            lo, hi = sorted((a[1], b[1]))
            line = sorted(y for y in on_y[a[0]] if lo <= y <= hi)
            pts = [(a[0], y) for y in line]
        else:
            continue                                    # not axis parallel: no wire
        out.update(zip(pts, pts[1:]))
    return sorted(out)


def build_netlist(circ, project, health=None):
    comps = circ.comps
    health = health or Health()
    port_points = defaultdict(list)
    for c in comps:
        for i in range(len(c.ports)):
            port_points[c.port_pos(i)].append((c, i))
    circ.wires = repair_wires(circ.wires, port_points)   # what Logisim makes of the file

    # -- wires: split at every port and at every wire end lying on them ----------------
    cand = set(port_points)
    for a, b in circ.wires:
        cand.add(a)
        cand.add(b)
    xs_by_y, ys_by_x = defaultdict(set), defaultdict(set)
    for (x, y) in cand:
        xs_by_y[y].add(x)
        ys_by_x[x].add(y)
    xs_by_y = {k: sorted(v) for k, v in xs_by_y.items()}
    ys_by_x = {k: sorted(v) for k, v in ys_by_x.items()}
    uf = UnionFind()
    degree = Counter()
    segs = []
    for a, b in circ.wires:
        pts = [a]
        if a[0] == b[0] and a[1] != b[1]:
            lo, hi = sorted((a[1], b[1]))
            ys = ys_by_x.get(a[0], ())
            i = bisect_left(ys, lo)
            while i < len(ys) and ys[i] < hi:
                pts.append((a[0], ys[i]))
                i += 1
        elif a[1] == b[1] and a[0] != b[0]:
            lo, hi = sorted((a[0], b[0]))
            xs = xs_by_y.get(a[1], ())
            i = bisect_left(xs, lo)
            while i < len(xs) and xs[i] < hi:
                pts.append((xs[i], a[1]))
                i += 1
        pts.append(b)
        for p, q in zip(pts, pts[1:]):
            if p != q:
                segs.append((p, q))
                uf.union(p, q)
                degree[p] += 1
                degree[q] += 1
    circ.segs = segs

    # -- wire ends that the geometry model does not explain ---------------------------
    leaves = [p for p, d in degree.items() if d == 1 and p not in port_points]
    health.leaf_ends += sum(1 for p, d in degree.items() if d == 1)
    if leaves:
        exact_pts = [(c.port_pos(i), c) for c in comps if c.exact for i in range(len(c.ports))]
        unknown = [c for c in comps if not c.exact and c.kind == "other"]
        found = defaultdict(list)          # a library part without a geometry model: its pins
        for p in leaves:                   # are where the wires end
            best = None
            for c in unknown:
                d = max(abs(c.loc[0] - p[0]), abs(c.loc[1] - p[1]))
                if d <= 80 and (best is None or d < best[0]):
                    best = (d, c)
            if best is None:
                near = None
                for q, c in exact_pts:
                    d = max(abs(q[0] - p[0]), abs(q[1] - p[1]))
                    if d <= 15 and (near is None or d < near[0]):
                        near = (d, c)
                if near is not None:
                    health.near_miss[near[1].name] += 1
                else:
                    health.dangling += 1
            else:
                found[id(best[1])].append(p)
        # the pins in a fixed geometric order, so that the re-drawn circuit numbers them alike
        for c in unknown:
            offs = found.get(id(c), [])
            if not offs:
                continue
            for p in sorted(set(offs), key=lambda p: (p[1] - c.loc[1], p[0] - c.loc[0])):
                off = (p[0] - c.loc[0], p[1] - c.loc[1])
                if not any(off == (q.dx, q.dy) for q in c.ports):
                    c.ports.append(Port(off[0], off[1], PORT_IO, "P%d" % (len(c.ports) - 1), 0))
                    port_points[p].append((c, len(c.ports) - 1))
                    health.inferred[c.name] += 1
            if c.ports:
                c.bbox = bounds_union([(q.dx, q.dy, 0, 0) for q in c.ports])
        health.unattributed += len(leaves)

    # -- physical nets -----------------------------------------------------------------
    nets_by_root = {}
    circ.nets = []
    port_net = {}
    for c in comps:
        for i in range(len(c.ports)):
            pt = c.port_pos(i)
            root = uf.find(pt)
            net = nets_by_root.get(root)
            if net is None:
                net = nets_by_root[root] = PhysNet(len(circ.nets))
                circ.nets.append(net)
            net.ports.append((c, i))
            net.points.add(pt)
            port_net[(c, i)] = net.id
            c.port_net[i] = net.id
    for net in circ.nets:
        widths = sorted({c.ports[i].width for c, i in net.ports if c.ports[i].width > 0})
        net.width = widths[-1] if widths else 1
        if len(widths) > 1:
            net.conflict = True
            health.conflict_width += 1
        for c, i in net.ports:
            if c.name == "Tunnel" and c.label:
                net.tunnel = net.tunnel or c.label

    # -- bit-level signals ---------------------------------------------------------------
    sig_uf = UnionFind()
    for net in circ.nets:
        for c, i in net.ports:
            w = c.ports[i].width or net.width
            for b in range(w):
                sig_uf.add((net.id, b))
    tunnels = defaultdict(list)
    for net in circ.nets:
        for c, i in net.ports:
            if c.name == "Tunnel" and c.label:
                tunnels[c.label].append((net.id, c.ports[i].width or 1))
    for label, items in tunnels.items():
        if len(items) < 2:
            continue
        ref, wref = items[0]
        for net_id, w in items[1:]:
            if w != wref:
                circ.warn("tunnel %r mixes widths %d and %d" % (label, wref, w))
            for b in range(min(w, wref)):
                sig_uf.union((ref, b), (net_id, b))
    for c in comps:
        if c.split_map is None:
            continue
        comb = port_net.get((c, 0))
        for i, (end, thread) in enumerate(c.split_map):
            if end < 0 or comb is None:
                continue
            enet = port_net.get((c, end + 1))
            if enet is None:
                continue
            sig_uf.union((comb, i), (enet, thread))
    groups = defaultdict(list)
    for atom in sig_uf.parent:
        groups[sig_uf.find(atom)].append(atom)
    terms_by_sig = defaultdict(list)
    sig_of_atom = {}
    circ.sigs = []
    for root in sorted(groups, key=lambda r: min(groups[r])):
        atoms = groups[root]
        sig = Sig(len(circ.sigs))
        sig.atoms = atoms
        for atom in atoms:
            sig_of_atom[atom] = sig.id
        circ.sigs.append(sig)
    for net in circ.nets:
        for c, i in net.ports:
            w = c.ports[i].width or net.width
            ids = []
            for b in range(w):
                sid = sig_of_atom[(net.id, b)]
                ids.append(sid)
                circ.sigs[sid].terms.append((c, i, b))
            c.port_sigs[i] = ids
    for sig in circ.sigs:
        for term in sig.terms:
            d = term[0].ports[term[1]].dir
            if d == PORT_OUT:
                sig.drivers.append(term)
            elif d == PORT_IN:
                sig.sinks.append(term)
            elif d != PORT_LINK:
                sig.ios.append(term)
        if sig.sinks and not sig.drivers and not sig.ios:
            health.undriven += 1
        elif len(sig.drivers) > 1 and any(c.name not in ("Controlled Buffer", "Controlled Inverter")
                                          for c, _, _ in sig.drivers):
            health.multi_driver += 1
    return circ


def netlist_signature(circuits, keep=None):
    """Partition of all (circuit, cell, port, bit) atoms into signals.

    Two projects have the same logical netlist iff their signatures are equal; tunnels and
    splitters are transparent, so a re-planned project compares equal to its source."""
    keep = keep or {}
    out = []
    for circ in circuits:
        skip = keep.get(circ.name, set())
        atoms = []
        for sig in circ.sigs:
            group = []
            for c, i, b in sig.terms:
                if c.name in ("Tunnel", "Splitter", "NoConnect") or c.idx in skip:
                    continue
                group.append((circ.name, c.idx, i, b))
            if len(group) > 1:
                atoms.append(frozenset(group))
        out.append(frozenset(atoms))
    return out

# ======================================================================================
# Analysis: combinational paths, levels, feedback loops, statistics
# ======================================================================================
#
# Terminal = (cell, port).  A signal connects driver terminals to sink terminals, a cell
# connects its sink terminals to those of its output terminals that combinationally depend
# on them ("through" paths).  Flip-flops, registers, the RAM write path and the state outputs
# of hierarchical blocks have no through paths: they cut the data flow, so whatever cycles
# are left in the cell graph are real combinational feedback loops.

TRANSPARENT = ("wiring", "text")
DRIVER_DIRS = (PORT_OUT, PORT_IO, PORT_PULL)
SINK_DIRS = (PORT_IN, PORT_IO)


def through_paths(comp, project):
    """{out port: [in ports]} - the combinational dependencies inside one cell."""
    kind, name = comp.kind, comp.name
    if kind == "block":
        return dict(comp.block_through or {})
    ins = [i for i, p in enumerate(comp.ports) if p.dir in SINK_DIRS]
    outs = [i for i, p in enumerate(comp.ports) if p.dir in DRIVER_DIRS]
    if kind in ("gate", "plexer", "arith"):
        return {o: list(ins) for o in outs}
    if kind == "memory" and name in ("RAM", "ROM"):
        outs = [i for i in outs if comp.ports[i].name.startswith("DOUT") or comp.ports[i].name == "DATA"]
        ins = [i for i in ins if comp.ports[i].name.startswith("ADDR") or comp.ports[i].name in ("OE", "CS")]
        return {o: list(ins) for o in outs}
    if kind == "pass":
        return {0: [1]} if len(comp.ports) >= 2 else {}
    if kind == "other":                      # unknown part: assume it is combinational
        return {o: list(ins) for o in outs}
    return {}


def _block_through(comp, ref):
    """Through paths of a sub-circuit instance, from the pin dependencies of `ref`."""
    port_of = {id(pin): i for i, pin in enumerate(comp.pins)}
    out = {}
    for o, p in enumerate(comp.ports):
        if p.dir != PORT_OUT:
            continue
        lst = []
        for dep in ref.pin_comb.get(id(comp.pins[o]), ()):
            pi = port_of.get(id(dep))
            if pi is not None and pi not in lst:
                lst.append(pi)
        if lst:
            out[o] = lst
    return out


def hierarchy_order(project):
    """Circuits children-first (post-order over the sub-circuit edges)."""
    state = {}
    order = []
    for circ in project.circuits:
        if state.get(circ.name):
            continue
        state[circ.name] = 1
        stack = [(circ, iter(circ.children))]
        while stack:
            top, it = stack[-1]
            advanced = False
            for comp, ref in it:
                st = state.get(ref.name, 0)
                if st == 0:
                    state[ref.name] = 1
                    stack.append((ref, iter(ref.children)))
                    advanced = True
                    break
            if not advanced:
                state[top.name] = 2
                order.append(top)
                stack.pop()
    return order


def sheet_order(project):
    """Sheet numbers: parents before children, the main circuit first."""
    instantiated = set()
    for par in project.circuits:
        for comp, _ in par.children:
            instantiated.add(comp.sub)
    roots = [c for c in project.circuits if c.name not in instantiated]
    main = project.circuit(project.main)
    if main is not None:
        if main in roots:
            roots.remove(main)
        roots.insert(0, main)
    numbered = []
    seen = set()

    def visit(circ):
        if circ.name in seen:
            return
        seen.add(circ.name)
        numbered.append(circ)
        for comp, ref in circ.children:
            visit(ref)

    for r in roots:
        visit(r)
    for c in project.circuits:                  # circuits no instance refers to
        visit(c)
    for i, circ in enumerate(numbered, 1):
        circ.order = i
    project.sheet_list = numbered
    return numbered


def tarjan_scc(nodes, succ):
    """Iterative Tarjan; the components come out in reverse topological order."""
    index, low = {}, {}
    on_stack = set()
    stack = []
    result = []
    counter = [0]
    for start in nodes:
        if start in index:
            continue
        work = [(start, iter(succ.get(start, ())))]
        index[start] = low[start] = counter[0]
        counter[0] += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            node, it = work[-1]
            advanced = False
            for nxt in it:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter[0]
                    counter[0] += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(succ.get(nxt, ()))))
                    advanced = True
                    break
                if nxt in on_stack and index[nxt] < low[node]:
                    low[node] = index[nxt]
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                if low[node] < low[parent]:
                    low[parent] = low[node]
            if low[node] == index[node]:
                group = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    group.append(w)
                    if w == node:
                        break
                result.append(group)
    return result


def simple_cycles(nodes, succ, limit=12, budget=40000):
    """Elementary cycles of a strongly connected sub-graph, each once (anchored at its
    smallest node); bounded by `limit` cycles and a search budget."""
    nodes = sorted(nodes)
    cycles = []
    if len(nodes) > 64:
        return cycles
    for s in nodes:
        if len(cycles) >= limit or budget <= 0:
            break
        allowed = set(n for n in nodes if n >= s)
        stack = [(s, (s,))]
        while stack and len(cycles) < limit and budget > 0:
            v, path = stack.pop()
            for w in succ.get(v, ()):
                budget -= 1
                if w == s:
                    cycles.append(list(path))
                elif w in allowed and w not in path and len(path) < len(nodes):
                    stack.append((w, path + (w,)))
    return cycles


def loop_kind(cells):
    """A short classification of a feedback loop."""
    names = [c.name for c in cells]
    gates = set(names)
    if any(c.kind == "block" for c in cells):
        return "block loop"
    if any(c.kind == "pass" for c in cells):
        return "pass-transistor latch"
    if names and all(n in ("Multiplexer", "NOT Gate", "Buffer") for n in names):
        return "mux latch"
    if gates <= {"NOR Gate", "NOT Gate", "Buffer"}:
        return "NOR latch"
    if gates <= {"NAND Gate", "NOT Gate", "Buffer"}:
        return "NAND latch"
    if names and all(n in ("NOT Gate",) for n in names) and len(names) % 2 == 1:
        return "ring oscillator"
    if gates <= {"NOR Gate", "NAND Gate", "NOT Gate", "Buffer", "AND Gate", "OR Gate"}:
        return "gate latch"
    return "combinational loop"


GATE_LABEL = {"not": "NOT", "buf": "BUF", "and": "AND", "or": "OR", "nand": "NAND", "nor": "NOR",
              "xor": "XOR", "xnor": "XNOR", "tbuf": "TBUF", "tnot": "TNOT"}
LIB_TITLE = {"Multiplexer": "MUX", "Demultiplexer": "DEMUX", "D Flip-Flop": "DFF",
             "Controlled Buffer": "TRI-BUF", "Controlled Inverter": "TRI-NOT", "Bit Extender": "EXT",
             "S-R Flip-Flop": "SR-FF", "J-K Flip-Flop": "JK-FF", "T Flip-Flop": "T-FF"}


def short_name(comp):
    return LIB_TITLE.get(comp.name, comp.name)

def analyse_circuit(circ, project):
    cells = [c for c in circ.comps if c.kind not in TRANSPARENT]
    circ.cells = cells
    idx_of = {c.idx: c for c in cells}
    for c in cells:
        if c.kind == "block":
            c.block_through = _block_through(c, project.block_ref(c)[1])
        c.through = through_paths(c, project)
        c.sink_ports = [i for i, p in enumerate(c.ports) if p.dir in SINK_DIRS]
        c.src_ports = [i for i, p in enumerate(c.ports) if p.dir in DRIVER_DIRS]
        c.level = 0
        c.col = 0
        c.row = 0
        c.band = 0
        c.iname = ""
        c.bit_key = None
    circ.input_pins = [c for c in cells if c.name == "Pin" and not c.abool("output")]
    circ.output_pins = [c for c in cells if c.name == "Pin" and c.abool("output")]
    circ.texts = [(c.a("text") or "").strip() for c in circ.comps if c.kind == "text"]
    circ.texts = [t for t in circ.texts if t]

    def is_comb_driver(cell, pi):
        return not cell.sink_ports or pi in cell.through

    # -- the terminal graph ------------------------------------------------------------------
    #   driver terminal -> sink terminal (through a signal); sink terminal -> output terminal
    #   (through the cell, along combinational paths only)
    term_succ = {}
    drivers_of = defaultdict(list)      # sink terminal -> [(driver cell idx, driver port)]
    for sig in circ.sigs:
        drivers, sinks = [], []
        for c, i, _ in sig.terms:
            if c.kind in TRANSPARENT:
                continue
            d = c.ports[i].dir
            if d in DRIVER_DIRS:
                drivers.append((c.idx, i))
            if d in SINK_DIRS:
                sinks.append((c.idx, i))
        for key in sinks:
            lst = drivers_of[key]
            for dkey in drivers:
                if dkey[0] == key[0]:
                    continue
                if dkey not in lst:
                    lst.append(dkey)
                term_succ.setdefault(dkey, []).append(key)
    for c in cells:
        for i in c.sink_ports + c.src_ports:
            term_succ.setdefault((c.idx, i), [])
        for o, ins in c.through.items():
            for q in ins:
                term_succ.setdefault((c.idx, q), []).append((c.idx, o))
            term_succ.setdefault((c.idx, o), [])
    sccs = tarjan_scc(list(term_succ.keys()), term_succ)
    group_of = {}
    for gi, g in enumerate(sccs):
        for t in g:
            group_of[t] = gi
    circ.term_succ = term_succ
    circ.term_sccs = sccs
    circ.is_comb_driver = is_comb_driver

    # -- levels: longest combinational path; the outputs of state cells are new sources --------
    base = [0] * len(sccs)
    out_level = {}

    def out_level_of(d, p):
        if not is_comb_driver(d, p):
            return 0                            # state output: starts a new level
        ins = d.through.get(p)
        if not ins:
            return 0                            # pure source (pin, constant, ...)
        return max(base[group_of[(d.idx, q)]] for q in ins)

    for gi in range(len(sccs) - 1, -1, -1):     # topological order: sources first
        g = sccs[gi]
        gset = set(g)
        b = 0
        for t in g:
            for dkey in drivers_of.get(t, ()):
                if dkey in gset:
                    continue                     # inside the loop
                lv = out_level_of(idx_of[dkey[0]], dkey[1]) + 1
                if lv > b:
                    b = lv
        base[gi] = b
    level_of = {}
    for c in cells:
        level_of[c.idx] = max([base[group_of[(c.idx, q)]] for q in c.sink_ports] or [0])
        c.level = level_of[c.idx]
        for p in c.src_ports:
            out_level[(c.idx, p)] = out_level_of(c, p)
    circ.cell_level = level_of
    circ.out_level = out_level
    circ.cells_by_level = defaultdict(list)
    for c in cells:
        circ.cells_by_level[c.level].append(c)
    circ.n_levels = (max(level_of.values()) + 1) if level_of else 0

    _pin_dependencies(circ, project, cells, sccs, idx_of, drivers_of)

    # -- feedback loops ------------------------------------------------------------------------
    loop_groups, loops = [], []
    for g in sccs:
        if len(g) == 1 and g[0] not in term_succ.get(g[0], ()):
            continue
        loop_groups.append(sorted(set(n for n, _ in g)))
        seen = set()
        for path in simple_cycles(g, term_succ):
            seq = []
            for n, _ in path:
                if not seq or seq[-1] != n:
                    seq.append(n)
            if len(seq) > 1 and seq[0] == seq[-1]:
                seq.pop()
            # the same cell loop may be found through several of its terminals
            rotations = [tuple(seq[i:] + seq[:i]) for i in range(len(seq))]
            key = min(rotations)
            if key in seen:
                continue
            seen.add(key)
            loops.append(list(key))
    circ.loop_groups = loop_groups
    circ.loops = loops
    circ.n_cycles = len(loop_groups)
    circ.stats = circuit_stats(circ, project)
    return circ


def _merge_dep(dst, src, add=0):
    for k, v in src.items():
        nv = v + add
        if k not in dst or dst[k] < nv:
            dst[k] = nv


def _pin_dependencies(circ, project, cells, sccs, idx_of, drivers_of):
    """For every terminal: {input pin: longest combinational path from that pin, in cells}."""
    in_pins = circ.input_pins
    dep_in = defaultdict(dict)       # (cell idx, port) -> {input pin idx: depth}
    dep_out = defaultdict(dict)
    for i, c in enumerate(in_pins):
        dep_out[(c.idx, 0)] = {i: 0}
    comb_drivers = {}                 # sink terminal -> combinational driver terminals
    for t, lst in drivers_of.items():
        comb_drivers[t] = [k for k in lst if circ.is_comb_driver(idx_of[k[0]], k[1])]
    for group in reversed(sccs):             # topological order: sources first
        is_cyclic = len(group) > 1 or group[0] in circ.term_succ.get(group[0], ())
        for _ in range(len(group) + 1 if is_cyclic else 1):
            for n, i in group:
                cell = idx_of[n]
                if i in cell.sink_ports:
                    dd = dep_in[(n, i)]
                    for dkey in comb_drivers.get((n, i), ()):
                        _merge_dep(dd, dep_out.get(dkey, {}))
                if i in cell.through:
                    dd = dep_out[(n, i)]
                    for q in cell.through[i]:
                        src = dep_in.get((n, q), {})
                        if cell.kind == "block":
                            internal = project.block_ref(cell)[1].pin_depth.get(
                                (id(cell.pins[q]), id(cell.pins[i])), 1)
                            _merge_dep(dd, src, internal)
                        else:
                            _merge_dep(dd, src, 1)
    circ.pin_comb = {}
    circ.pin_depth = {}
    for o_pin in circ.output_pins:
        dd = dep_in.get((o_pin.idx, 0), {})
        if dd:
            circ.pin_comb[id(o_pin)] = [in_pins[k] for k in sorted(dd)]
            for k, v in dd.items():
                circ.pin_depth[(id(in_pins[k]), id(o_pin))] = int(v)
    circ.dep_in = dep_in
    circ.dep_out = dep_out
    circ.logic_depth = 0                 # longest combinational path, counted in cells
    for dd in dep_out.values():
        for v in dd.values():
            if v > circ.logic_depth:
                circ.logic_depth = v
    circ.out_driver = {}
    circ.in_fanout = {}
    for o_pin in circ.output_pins:
        names = []
        for sid in (o_pin.port_sigs.get(0) or []):
            for c, i, _ in circ.sigs[sid].terms:
                if c.kind not in TRANSPARENT and c is not o_pin and c.ports[i].dir in DRIVER_DIRS:
                    if c not in names:
                        names.append(c)
        circ.out_driver[id(o_pin)] = names
    for i_pin in in_pins:
        readers = []
        for sid in (i_pin.port_sigs.get(0) or []):
            for c, i, _ in circ.sigs[sid].terms:
                if c.kind not in TRANSPARENT and c is not i_pin and c.ports[i].dir in SINK_DIRS:
                    if c not in readers:
                        readers.append(c)
        circ.in_fanout[id(i_pin)] = readers
    return circ


def circuit_stats(circ, project):
    cells = circ.cells
    gates = Counter()
    fanin = Counter()
    plexers = Counter()
    memory = Counter()
    blocks = Counter()
    io = Counter()
    sources = Counter()
    others = Counter()
    n_logic = n_state = n_block = n_io = n_src = 0
    for c in cells:
        k = c.kind
        if k == "gate":
            fn = GATE_FUNCS.get(c.name, c.name)
            gates[fn] += 1
            used = sum(1 for i in c.sink_ports if len(circ.sigs[c.port_sigs[i][0]].terms) > 1) if c.sink_ports else 0
            fanin["%s%d" % (fn, used)] += 1
            n_logic += 1
        elif k == "plexer":
            plexers[c.name] += 1
            n_logic += 1
        elif k == "arith" or k == "pass":
            others[c.name] += 1
            n_logic += 1
        elif k == "memory":
            memory[c.name] += 1
            n_state += 1
        elif k == "block":
            blocks[c.sub] += 1
            n_block += 1
        elif k == "io":
            io[("output" if c.abool("output") else "input") if c.name == "Pin" else c.name] += 1
            n_io += 1
        elif k == "source":
            sources[c.name] += 1
            n_src += 1
        else:
            others[c.name] += 1
            n_logic += 1
    buses = 0
    for c in cells:
        for i in c.src_ports:
            if len(c.port_sigs.get(i, ())) > 1:
                buses += 1
    return {
        "name": circ.name,
        "cells": len(cells),
        "n_logic": n_logic, "n_state": n_state, "n_blocks": n_block, "n_io": n_io, "n_sources": n_src,
        "gates": dict(gates), "gate_fanin": dict(fanin), "plexers": dict(plexers),
        "memory": dict(memory), "blocks": dict(blocks), "io_types": dict(io),
        "sources": dict(sources), "other": dict(others),
        "signals": len(circ.sigs), "buses": buses,
        "levels": circ.n_levels, "depth": circ.logic_depth,
        "cycles": circ.n_cycles, "loops": len(circ.loops),
        "n_in": len(circ.input_pins), "n_out": len(circ.output_pins),
    }

# ======================================================================================
# Naming: instances, nets (word level), Verilog identifiers
# ======================================================================================

VERILOG_KEYWORDS = set("""always and assign automatic begin buf bufif0 bufif1 case casex casez cell cmos
config deassign default defparam design disable edge else end endcase endconfig endfunction
endgenerate endmodule endprimitive endspecify endtable endtask event for force forever fork
function generate genvar highz0 highz1 if ifnone incdir include initial inout input instance
integer join large liblist library localparam macromodule medium module nand negedge nmos nor
noshowcancelled not notif0 notif1 or output parameter pmos posedge primitive pull0 pull1
pulldown pullup pulsestyle_onevent pulsestyle_ondetect rcmos real realtime reg release repeat
rnmos rpmos rtran rtranif0 rtranif1 scalared showcancelled signed small specify specparam
strong0 strong1 supply0 supply1 table task time tran tranif0 tranif1 tri tri0 tri1 triand
trior trireg unsigned use uwire vectored wait wand weak0 weak1 while wire wor xnor xor""".split())

TRISTATE_PARTS = ("Controlled Buffer", "Controlled Inverter", "Transistor", "Transmission Gate")
PASS_THROUGH_PARTS = ("NOT Gate", "Buffer")


def vl_id(text, fallback="n"):
    """A legal Verilog identifier; active-low signals written as /NAME become n_NAME."""
    s = (text or "").strip()
    if s[:1] in ("/", "~", "!"):
        s = "n_" + s[1:]
    s = re.sub(r"[^A-Za-z0-9_]", "_", s)
    if not s or s[0].isdigit():
        s = ("n_" + s) if s else fallback
    if s in VERILOG_KEYWORDS:
        s += "_s"
    return s


class Names:
    """Unique Verilog identifiers for one module."""

    def __init__(self):
        self.used = {}

    def get(self, text, fallback="n"):
        base = vl_id(text, fallback)
        name = base
        n = 2
        while name in self.used:
            name = "%s_%d" % (base, n)
            n += 1
        self.used[name] = text
        return name


class Cluster:
    """A word-level net: the signals driven by one port (or by several tri-state ports)."""
    __slots__ = ("id", "drivers", "sigs", "name", "width", "kind", "label_src", "bidir", "tristate",
                 "sinks", "vname", "port")

    def __init__(self, id):
        self.id = id
        self.drivers = []         # [(Comp, port)]
        self.sigs = []            # ordered Sig ids
        self.name = ""            # name on the schematic
        self.vname = ""           # Verilog expression
        self.width = 1
        self.kind = "internal"    # input | output | internal
        self.label_src = ""       # pin | tunnel | output pin | bus | auto
        self.bidir = False        # external input and internal drivers (needs inout)
        self.tristate = False     # every internal driver can float
        self.sinks = []           # [(Comp, port)]
        self.port = None          # the Pin this net *is* (input / output port)

    def __repr__(self):
        return "<Cluster %s[%d] %s>" % (self.name, self.width, self.kind)


def _driver_priority(term):
    c, i = term
    if c.name == "Pin" and not c.abool("output"):
        return (0, c.idx, i)
    if c.kind == "source":
        return (1, c.idx, i)
    return (2, c.idx, i)


def is_input_pin(c):
    return c.name == "Pin" and not c.abool("output")


def is_output_pin(c):
    return c.name == "Pin" and c.abool("output")


def name_circuit(circ, project):
    """Instance names, word-level nets and signal names of a circuit."""
    names = Names()
    circ.names = names
    used = set()
    for c in circ.cells:
        base = c.label if c.label else "U%d" % c.idx
        iname = base
        n = 2
        while iname in used:
            iname = "%s_%d" % (base, n)
            n += 1
        used.add(iname)
        c.iname = iname

    # -- driver ports: ports sharing a signal form one (possibly tri-state) net ---------------
    ports_uf = UnionFind()
    sig_drivers = defaultdict(list)       # sig id -> [(Comp, port)]
    for sig in circ.sigs:
        for c, i, _ in sig.terms:
            if c.kind in TRANSPARENT or c.ports[i].dir not in DRIVER_DIRS:
                continue
            key = (c.idx, i)
            ports_uf.add(key)
            if (c, i) not in sig_drivers[sig.id]:
                sig_drivers[sig.id].append((c, i))
    for sid, lst in sig_drivers.items():
        first = (lst[0][0].idx, lst[0][1])
        for c, i in lst[1:]:
            ports_uf.union(first, (c.idx, i))
    groups = defaultdict(list)
    for key in ports_uf.parent:
        groups[ports_uf.find(key)].append(key)
    idx_of = {c.idx: c for c in circ.cells}
    circ.clusters = []
    circ.cluster_of_sig = {}
    roots = sorted(groups.values(), key=lambda g: min(_driver_priority((idx_of[k[0]], k[1])) for k in g))
    used_names = set()
    for root in roots:
        cl = Cluster(len(circ.clusters))
        cl.drivers = sorted(((idx_of[k[0]], k[1]) for k in root), key=_driver_priority)
        for c, i in cl.drivers:
            for sid in c.port_sigs.get(i, ()):
                if sid not in cl.sigs:
                    cl.sigs.append(sid)
        cl.width = len(cl.sigs)
        circ.clusters.append(cl)
        for sid in cl.sigs:
            circ.cluster_of_sig[sid] = cl
        sinks = []
        for sid in cl.sigs:
            for c, i, _ in circ.sigs[sid].terms:
                if c.kind not in TRANSPARENT and c.ports[i].dir in SINK_DIRS and (c, i) not in sinks:
                    sinks.append((c, i))
        cl.sinks = sinks
        internal = [(c, i) for c, i in cl.drivers if not is_input_pin(c)]
        if is_input_pin(cl.drivers[0][0]):
            cl.kind = "input"
            cl.port = cl.drivers[0][0]
        if len(internal) > 1:
            cl.tristate = all(c.name in TRISTATE_PARTS for c, _ in internal)
        cl.bidir = cl.kind == "input" and bool(internal)

    # -- names -----------------------------------------------------------------------------------
    for cl in circ.clusters:
        text, src = "", "auto"
        if cl.kind == "input":
            text, src = cl.port.label or "in_%d" % cl.port.idx, "pin"
        if not text:
            tunnels = []
            for sid in cl.sigs:
                for atom in circ.sigs[sid].atoms:
                    label = circ.nets[atom[0]].tunnel
                    if label and label not in tunnels:
                        tunnels.append(label)
            if tunnels:
                text, src = tunnels[0], "tunnel"
        if not text:
            # an output pin that is the only reader names the net (val_out / val_out[3])
            readers = set(c.idx for c, _ in cl.sinks)
            outs = [c for c, _ in cl.sinks if is_output_pin(c) and c.label]
            if outs and len(outs) == len(readers):
                pin = outs[0]
                if cl.width == len(pin.port_sigs[0]) or len(pin.port_sigs[0]) == 1:
                    text, src = pin.label, "output pin"
                elif cl.width == 1:
                    text = "%s[%d]" % (pin.label, pin.port_sigs[0].index(cl.sigs[0]))
                    src = "output pin"
        if not text and len(cl.drivers) > 1:
            # a tri-state bus takes the port name shared by its drivers (DB_out)
            common = Counter(c.ports[i].name.lower() for c, i in cl.drivers)
            best, n = common.most_common(1)[0]
            if n >= 2:
                text = next(c.ports[i].name for c, i in cl.drivers if c.ports[i].name.lower() == best)
                src = "bus"
        if not text:
            c, i = cl.drivers[0]
            text, src = "%s_%s" % (c.iname, c.ports[i].name), "auto"
        name = text
        n = 2
        while name in used_names:
            name = "%s_%d" % (text, n)
            n += 1
        used_names.add(name)
        cl.name = name
        cl.label_src = src
        if src == "output pin":
            cl.kind = "output"
            cl.port = next(c for c, _ in cl.sinks if is_output_pin(c))
    circ.loose = [s for s in circ.sigs if s.id not in sig_drivers]
    circ.loose_name = {s.id: names.get("n%d" % s.id) for s in circ.loose if len(s.terms) > 1}   # report only
    # bit index of a cell inside the buses it is attached to (keeps bit slices ordered)
    for c in circ.cells:
        best = None
        for i in c.sink_ports + c.src_ports:
            for sid in c.port_sigs.get(i, ()):
                cl = circ.cluster_of_sig.get(sid)
                if cl is not None and cl.width > 1:
                    k = cl.sigs.index(sid)
                    if best is None or k < best:
                        best = k
        c.bit_key = best
    _verilog_ports(circ, project)
    for cl in circ.clusters:
        if cl.kind == "input":
            cl.vname = circ.port_name[id(cl.port)]
        elif cl.kind == "output":
            pin = cl.port
            if cl.width == len(pin.port_sigs[0]):
                cl.vname = circ.port_name[id(pin)]
            else:
                cl.vname = "%s[%d]" % (circ.port_name[id(pin)], pin.port_sigs[0].index(cl.sigs[0]))
        else:
            cl.vname = names.get(cl.name, "net")
    return circ


def output_is_tristate(circ, pin, strict=False):
    """True when an output pin is driven through tri-state / pass elements (or directly by
    an input pin): only such outputs may be merged with an input into an inout.
    With `strict` a direct feed from an input pin does not count."""
    stack = [pin]
    seen = set()
    while stack:
        cell = stack.pop()
        for d, p in _drivers_of_cell_input(circ, cell):
            if d.name in TRISTATE_PARTS:
                return True
            if is_input_pin(d):
                return not strict
            if d.kind == "block" and _block_port_tristate(circ, d, p):
                return True
            if d.name in PASS_THROUGH_PARTS and d.idx not in seen:
                seen.add(d.idx)
                stack.append(d)
    return False


def _block_port_tristate(circ, block, port):
    """True when output `port` of a sub-circuit instance behaves like a tri-state driver,
    i.e. the corresponding pin of the sub-circuit is (or feeds) an inout / tri-state bus."""
    ref = circ.project.circuit(block.sub)
    if ref is None or port >= len(block.pins):
        return False
    pin = block.pins[port]
    if id(pin) in ref.port_merged:
        return True
    cl = ref.cluster_of_sig.get((pin.port_sigs.get(0) or [None])[0])
    return cl is not None and bool(cl.tristate)


def _drivers_of_cell_input(circ, cell):
    """[(driver cell, driver port)] of the net(s) at the (single) input of `cell`."""
    pi = 0 if cell.name == "Pin" else 1
    out = []
    for sid in cell.port_sigs.get(pi, ()):
        for c, i, _ in circ.sigs[sid].terms:
            if c is cell or c.kind in TRANSPARENT:
                continue
            if c.ports[i].dir in DRIVER_DIRS and (c, i) not in out:
                out.append((c, i))
    return out


def _verilog_ports(circ, project):
    """Port names of the module; X_in/X_out pin pairs become one inout (Logisim has no Bidir)."""
    names = circ.names
    style = getattr(project, "style", None) or DEFAULT_STYLE
    circ.port_name = {}                 # id(Pin) -> Verilog name
    circ.port_merged = {}               # id(output Pin) -> input Pin it is merged with
    circ.inout_pins = []                # [input Pin]
    ins = list(circ.input_pins)
    outs = list(circ.output_pins)
    pairs = []
    if style["verilog"].get("merge_bidir", True):
        pats = [re.compile("(?i)%s" % p if "(?i)" not in p else p) for p in style["bidir"]["pair_patterns"]]
        taken = set()
        for o in outs:
            if not o.label or not output_is_tristate(circ, o):
                continue
            hit = None
            for p in ins:
                if id(p) in taken or p.aint("width", 1) != o.aint("width", 1) or not p.label:
                    continue
                if p.label == o.label:                       # the classic style: D0 in / D0 out
                    hit = (p, p.label)
                    break
                for pat in pats:
                    mo, mi = pat.match(o.label), pat.match(p.label)
                    if mo and mi and mi.group("base") == mo.group("base") and mi.group("dir") != mo.group("dir"):
                        hit = (p, mo.group("base"))
                        break
                if hit:
                    break
            if hit is None:
                continue
            cl_in = circ.cluster_of_sig.get((hit[0].port_sigs.get(0) or [None])[0])
            cl_out = circ.cluster_of_sig.get((o.port_sigs.get(0) or [None])[0])
            if cl_out is not None and cl_out is not cl_in:
                # the output has a net of its own: it must really be driven by tri-state
                # elements and must not be the net of another input pin
                if cl_out.kind == "input" or not output_is_tristate(circ, o, strict=True):
                    continue
            pairs.append((hit[0], o, hit[1]))
            taken.add(id(hit[0]))
    circ.bidir_pairs = pairs
    merged_out = {id(o) for _, o, _ in pairs}
    pair_of = {id(p): b for p, _, b in pairs}
    for p in ins:
        if id(p) in pair_of:
            circ.inout_pins.append(p)
            circ.port_name[id(p)] = names.get(pair_of[id(p)], "io_%d" % p.idx)
        else:
            circ.port_name[id(p)] = names.get(p.label or "in_%d" % p.idx, "in_%d" % p.idx)
    for p, o, _ in pairs:
        circ.port_merged[id(o)] = p
        circ.port_name[id(o)] = circ.port_name[id(p)]
    for p in outs:
        if id(p) not in merged_out:
            circ.port_name[id(p)] = names.get(p.label or "out_%d" % p.idx, "out_%d" % p.idx)


    # bit level: the bits behind both pins of a merged pair *are* the inout port; the tri-state
    # drivers of the output side drive the port directly
    circ.merged_bit = {}                # sig id -> (port name, bit index or None for a scalar port)
    for p, o, _ in pairs:
        name = circ.port_name[id(p)]
        psigs = p.port_sigs.get(0) or []
        for k, sid in enumerate(psigs):
            circ.merged_bit[sid] = (name, k if len(psigs) > 1 else None)
        for k, sid in enumerate(o.port_sigs.get(0) or []):
            circ.merged_bit[sid] = (name, k if len(psigs) > 1 else None)
    return circ


def sig_expr(circ, sid):
    """Verilog expression for one bit-signal."""
    m = circ.merged_bit.get(sid)
    if m is not None:
        return m[0] if m[1] is None else "%s[%d]" % m
    cl = circ.cluster_of_sig.get(sid)
    if cl is None:
        return "1'bx"                           # nothing drives this bit
    return cl.vname if cl.width == 1 else "%s[%d]" % (cl.vname, cl.sigs.index(sid))


def _slice_start(sigs, part):
    """Index of `part` inside the ordered list `sigs`, or None when it is not a contiguous run."""
    try:
        k = sigs.index(part[0])
    except ValueError:
        return None
    return k if sigs[k:k + len(part)] == part else None


def bus_expr(circ, sigs):
    """Verilog expression for the bits of a port (bit 0 first): a vector, a part select, a
    bit select or - when the bits come from different nets - a concatenation."""
    if not sigs:
        return ""
    runs = []                       # [(owner, [sigs])] in bit order
    for sid in sigs:
        m = circ.merged_bit.get(sid)
        cl = None if m else circ.cluster_of_sig.get(sid)
        owner = ("m", m[0]) if m else (("c", id(cl), cl) if cl else ("x",))
        if runs and runs[-1][0] == owner:
            runs[-1][1].append(sid)
        else:
            runs.append([owner, [sid]])
    parts = []
    for owner, run in runs:
        if owner[0] == "x":
            parts.append("%d'bx" % len(run))
            continue
        if owner[0] == "m":
            name = owner[1]
            ks = [circ.merged_bit[s][1] for s in run]
            if len(run) == 1:
                parts.append(name if ks[0] is None else "%s[%d]" % (name, ks[0]))
            elif None not in ks and ks == list(range(ks[0], ks[0] + len(run))):
                parts.append("%s[%d:%d]" % (name, ks[-1], ks[0]))
            else:
                parts.append("{" + ", ".join(reversed([sig_expr(circ, s) for s in run])) + "}")
            continue
        cl = owner[2]
        k = _slice_start(cl.sigs, run)
        if k is None:
            parts.append("{" + ", ".join(reversed([sig_expr(circ, s) for s in run])) + "}")
        elif k == 0 and len(run) == len(cl.sigs):
            parts.append(cl.vname)
        elif len(run) > 1:
            parts.append("%s[%d:%d]" % (cl.vname, k + len(run) - 1, k))
        else:
            parts.append("%s[%d]" % (cl.vname, k))
    return parts[0] if len(parts) == 1 else "{" + ", ".join(reversed(parts)) + "}"


# ======================================================================================
# Verilog writer - declarative (structural) netlist, one module per Logisim circuit
# ======================================================================================
#
# * tunnels and splitters are resolved, so every net has one name and buses are vectors;
# * gates are Verilog primitives (gates with negated inputs become assigns);
# * flip-flops / registers / counters / memories are instances of small behavioural modules
#   that are appended once per file - they follow the Logisim semantics (unconnected enable
#   = enabled, asynchronous clear / preset, level-triggered variants = latches);
# * Logisim has no bidirectional pins: an X_in / X_out pin pair whose output is driven by
#   tri-state elements becomes one `inout` port.

PRIM_GATE = {"and": "and", "or": "or", "nand": "nand", "nor": "nor", "xor": "xor", "xnor": "xnor"}
OP_SYM = {"and": "&", "or": "|", "xor": "^", "xnor": "^~"}
FF_KIND = {"D Flip-Flop": "d", "T Flip-Flop": "t", "J-K Flip-Flop": "jk", "S-R Flip-Flop": "sr"}
EDGE_SUFFIX = {"rising": "", "falling": "_n", "high": "_lh", "low": "_ll"}
DISPLAY_PARTS = ("LED", "Button", "Hex Digit Display", "7-Segment Display", "Clock")
FF_NEXT = {
    "d": "D",
    "t": "(T ? ~Q : Q)",
    "jk": "(({J, K} == 2'b10) ? 1'b1 : ({J, K} == 2'b01) ? 1'b0 : ({J, K} == 2'b11) ? ~Q : Q)",
    "sr": "(({S, R} == 2'b10) ? 1'b1 : ({S, R} == 2'b01) ? 1'b0 : ({S, R} == 2'b11) ? 1'bx : Q)",
}


def parse_constant(text, width):
    """Value of a Logisim Constant (0x.., 0b.., decimal), masked to its width."""
    s = (text or "0x0").strip().lower()
    try:
        if s.startswith("0x"):
            val = int(s[2:], 16)
        elif s.startswith("0b"):
            val = int(s[2:], 2)
        elif s.startswith("-0x"):
            val = -int(s[3:], 16)
        else:
            val = int(s, 10)
    except ValueError:
        return 0
    return val & ((1 << width) - 1) if width > 0 else val


def const_literal(val, width):
    digits = (width + 3) // 4
    return "%d'h%0*X" % (width, digits, val & ((1 << width) - 1)) if width > 0 else str(val)


def vbits(width, bit):
    """A vector literal of repeated bits ('0', '1', 'z', 'x')."""
    return "%d'b%s" % (width, bit * width) if width > 1 else "1'b%s" % bit


def parse_mem(text):
    """Words of a Logisim ROM/RAM `contents` attribute ("v2.0 raw" followed by hex words)."""
    words = []
    for tok in (text or "").replace(",", " ").split():
        if tok in ("v2.0", "v1.0", "raw", "addr/data"):
            continue
        try:
            words.append(int(tok, 16))
        except ValueError:
            break
    return words


def _trigger(c, default="rising"):
    t = c.a("trigger", default)
    return t if t in EDGE_SUFFIX else default


def _ports_block(ports):
    lines = []
    for i, (dirn, name) in enumerate(ports):
        lines.append("    %s %s%s" % (dirn, name, "," if i < len(ports) - 1 else ""))
    return lines


def _ff_source(mod, kind, trig):
    """The Logisim flip-flops as behavioural modules (level triggers = transparent latches)."""
    ins = {"d": ["D"], "t": ["T"], "jk": ["J", "K"], "sr": ["S", "R"]}[kind]
    nxt = FF_NEXT[kind]
    desc = {"d": "D Flip-Flop", "t": "T Flip-Flop", "jk": "J-K Flip-Flop", "sr": "S-R Flip-Flop"}[kind]
    how = {"rising": "rising clock edge", "falling": "falling clock edge",
           "high": "transparent latch, active while CLK = 1", "low": "transparent latch, active while CLK = 0"}[trig]
    ports = [("input  wire", p) for p in ins] + [("input  wire", "CLK"), ("output reg  ", "Q"),
             ("output wire ", "nQ"), ("input  wire", "CLR"), ("input  wire", "PRE")]
    lines = ["", '// Logisim "%s": %s, asynchronous clear / preset' % (desc, how),
             "module %s (" % mod] + _ports_block(ports) + [");", "  assign nQ = ~Q;"]
    if trig in ("high", "low"):
        cond = "CLK" if trig == "high" else "!CLK"
        lines += ["  always @(%s) begin" % " or ".join(["CLK"] + ins + ["CLR", "PRE"]),
                  "    if (CLR) Q <= 1'b0;",
                  "    else if (PRE) Q <= 1'b1;",
                  "    else if (%s) Q <= %s;" % (cond, nxt),
                  "  end"]
    else:
        edge = "posedge" if trig == "rising" else "negedge"
        lines += ["  always @(%s CLK or posedge CLR or posedge PRE) begin" % edge,
                  "    if (CLR) Q <= 1'b0;",
                  "    else if (PRE) Q <= 1'b1;",
                  "    else Q <= %s;" % nxt,
                  "  end"]
    lines.append("endmodule")
    return "\n".join(lines)


def _register_source(mod, trig):
    ports = [("input  wire [DATA_WIDTH-1:0]", "D"), ("output reg  [DATA_WIDTH-1:0]", "Q"),
             ("input  wire", "CLK"), ("input  wire", "CLR"), ("input  wire", "EN")]
    lines = ["", '// Logisim "Register": DATA_WIDTH bits, EN unconnected = enabled, asynchronous clear',
             "module %s #(parameter DATA_WIDTH = 8)" % mod + " ("] + _ports_block(ports) + [");"]
    if trig in ("high", "low"):
        cond = "CLK" if trig == "high" else "!CLK"
        lines += ["  always @(CLK or D or CLR or EN) begin",
                  "    if (CLR) Q <= {DATA_WIDTH{1'b0}};",
                  "    else if (EN !== 1'b0 && %s) Q <= D;" % cond]
    else:
        edge = "posedge" if trig == "rising" else "negedge"
        lines += ["  always @(%s CLK or posedge CLR) begin" % edge,
                  "    if (CLR) Q <= {DATA_WIDTH{1'b0}};",
                  "    else if (EN !== 1'b0) Q <= D;"]
    lines += ["  end", "endmodule"]
    return "\n".join(lines)


def _counter_source(mod):
    ports = [("input  wire [WIDTH-1:0]", "D"), ("output reg  [WIDTH-1:0]", "Q"),
             ("input  wire", "CLK"), ("input  wire", "CLR"), ("input  wire", "LD"),
             ("input  wire", "UD"), ("input  wire", "EN"), ("output wire ", "CARRY")]
    return "\n".join([
        "", '// Logisim "Counter": up/down, load (LD) / count (EN), asynchronous clear;',
        "// ON_GOAL: 0 = wrap, 1 = stay, 2 = load, 3 = continue",
        "module %s #(" % mod,
        "    parameter WIDTH = 8,",
        "    parameter [31:0] MAX = 32'h%08X," % 0xFFFFFFFF,
        "    parameter ON_GOAL = 0) ("] + _ports_block(ports) + [
        ");",
        "  always @(posedge CLK or posedge CLR) begin",
        "    if (CLR) Q <= {WIDTH{1'b0}};",
        "    else if (LD) Q <= D & MAX;",
        "    else if (EN !== 1'b0) begin",
        "      if (UD !== 1'b0) begin",
        "        if (Q == MAX) begin",
        "          case (ON_GOAL)",
        "            0: Q <= {WIDTH{1'b0}};",
        "            1: Q <= Q;",
        "            2: Q <= D & MAX;",
        "            default: Q <= Q + 1'b1;",
        "          endcase",
        "        end else Q <= Q + 1'b1;",
        "      end else begin",
        "        if (Q == 0) begin",
        "          case (ON_GOAL)",
        "            0: Q <= MAX;",
        "            1: Q <= Q;",
        "            2: Q <= D & MAX;",
        "            default: Q <= Q - 1'b1;",
        "          endcase",
        "        end else Q <= Q - 1'b1;",
        "      end",
        "    end",
        "  end",
        "  assign CARRY = (UD !== 1'b0) ? (Q == MAX) : (Q == {WIDTH{1'b0}});",
        "endmodule"])


def _shift_source(mod, w, length, parallel, trig):
    ports = [("input  wire [%d:0]" % (w - 1) if w > 1 else "input  wire ", "IN"),
             ("output wire [%d:0]" % (w - 1) if w > 1 else "output wire ", "OUT"),
             ("input  wire", "SH"), ("input  wire", "CK"), ("input  wire", "CLR")]
    if parallel:
        ports.append(("input  wire", "LD"))
        for i in range(length):
            ports.append(("input  wire [%d:0]" % (w - 1) if w > 1 else "input  wire ", "TAP%d" % i))
        for i in range(length - 1):
            ports.append(("output wire [%d:0]" % (w - 1) if w > 1 else "output wire ", "TAPO%d" % i))
    total = w * length
    edge = "negedge" if trig == "falling" else "posedge"
    lines = ["", '// Logisim "Shift Register": %d stages of %d bit(s)%s, shift when SH (unconnected = shift)'
             % (length, w, " with parallel load" if parallel else ", serial only"),
             "module %s (" % mod] + _ports_block(ports) + [
        ");",
        "  reg [%d:0] data;" % (total - 1),
        "  always @(%s CK or posedge CLR) begin" % edge,
        "    if (CLR) data <= {%d{1'b0}};" % total]
    if parallel:
        taps = ", ".join("TAP%d" % i for i in range(length - 1, -1, -1))
        lines.append("    else if (LD) data <= {%s};" % taps)
    lines += ["    else if (SH !== 1'b0) data <= {IN, data[%d:%d]};" % (total - 1, w),
              "  end",
              "  assign OUT = data[%d:0];" % (w - 1)]
    for i in range(length - 1 if parallel else 0):
        lines.append("  assign TAPO%d = data[%d:%d];" % (i, w * (length - i) - 1, w * (length - i - 1)))
    lines.append("endmodule")
    return "\n".join(lines)


def _mem_header(mod, title, aw, dw, ports):
    return ["", "// %s" % title,
            "module %s #(" % mod,
            "    parameter ADDR_WIDTH = %d," % aw,
            "    parameter DATA_WIDTH = %d) (" % dw] + _ports_block(ports) + [
        ");",
        "  reg [DATA_WIDTH-1:0] mem [0:(1 << ADDR_WIDTH) - 1];"]


def _ram_source(kind, trig, clr):
    """RAM models: kind sync | async | bidir | cs (Logisim 2.7.1 combined bus)."""
    mod = "logisim_ram" if kind == "sync" and not clr else "logisim_ram_%s%s" % (kind, "_clr" if clr else "")
    if kind == "bidir":
        ports = [("inout  wire [DATA_WIDTH-1:0]", "DATA"), ("input  wire [ADDR_WIDTH-1:0]", "ADDR"),
                 ("input  wire", "OE"), ("input  wire", "WE"), ("input  wire", "CLK")]
        body = ["  reg [DATA_WIDTH-1:0] mem [0:(1 << ADDR_WIDTH) - 1];",
                "  always @(posedge CLK) if (WE) mem[ADDR] <= DATA;",
                "  assign DATA = OE ? mem[ADDR] : {DATA_WIDTH{1'bz}};"]
        title = 'Logisim "RAM": one bidirectional data bus, synchronous write when WE'
    else:
        name = "DATA" if kind == "cs" else "DOUT"
        ports = [("inout  wire [DATA_WIDTH-1:0]" if kind == "cs" else "output reg  [DATA_WIDTH-1:0]", name),
                 ("input  wire [ADDR_WIDTH-1:0]", "ADDR")]
        if kind != "cs":
            ports.append(("input  wire [DATA_WIDTH-1:0]", "DIN"))
            ports.append(("input  wire", "OE"))
        ports.append(("input  wire", "WE" if kind != "cs" else "CS"))
        if kind != "async":
            ports.append(("input  wire", "CLK"))
        if clr:
            ports.append(("input  wire", "CLR"))
        lines = ["  reg [DATA_WIDTH-1:0] mem [0:(1 << ADDR_WIDTH) - 1];", "  integer i;"]
        if clr:
            lines.append("  always @(posedge CLR) for (i = 0; i < (1 << ADDR_WIDTH); i = i + 1) mem[i] = {DATA_WIDTH{1'b0}};")
        if kind == "cs":
            lines.append("  always @(posedge CLK) if (CS) mem[ADDR] <= DATA;")
            lines.append("  assign DATA = OE ? mem[ADDR] : {DATA_WIDTH{1'bz}};")
            title = 'Logisim 2.7.1 "RAM": combined data bus, write on the clock edge when CS'
        elif kind == "async":
            cond = "WE" if trig != "low" else "!WE"
            lines.append("  always @(*) if (%s) mem[ADDR] = DIN;" % cond)
            lines.append("  always @(*) DOUT = OE ? mem[ADDR] : {DATA_WIDTH{1'bz}};")
            title = 'Logisim "RAM": asynchronous write while %s, read when OE' % ("WE = 1" if trig != "low" else "WE = 0")
        else:
            edge = "negedge" if trig == "falling" else "posedge"
            sens = "%s CLK" % edge + (" or posedge CLR" if clr else "")
            lines.append("  always @(%s) if (WE) mem[ADDR] <= DIN;" % sens)
            lines.append("  always @(*) DOUT = OE ? mem[ADDR] : {DATA_WIDTH{1'bz}};")
            title = 'Logisim "RAM": separate data buses, %s write when WE, read when OE' % (
                "falling-edge" if trig == "falling" else "rising-edge")
        body = lines
    return "\n".join(_mem_header(mod, title, 8, 8, ports) + body + ["endmodule"]), mod


def _rom_source(mod, words, dw):
    ports = [("input  wire [ADDR_WIDTH-1:0]", "ADDR"), ("output reg  [DATA_WIDTH-1:0]", "DOUT")]
    lines = _mem_header(mod, 'Logisim "ROM"' + (" (contents exported from the schematic)" if words else ""),
                        8, dw, ports)
    lines.append("  integer i;")
    lines.append("  initial begin")
    lines.append("    for (i = 0; i < (1 << ADDR_WIDTH); i = i + 1) mem[i] = {DATA_WIDTH{1'b0}};")
    for i, w in enumerate(words):
        lines.append("    mem[%d] = %d'h%X;" % (i, dw, w & ((1 << dw) - 1)))
    lines += ["  end", "  always @(*) DOUT = mem[ADDR];", "endmodule"]
    return "\n".join(lines)


class VerilogWriter:
    def __init__(self, project, style):
        self.project = project
        self.style = style
        self.vstyle = style.get("verilog", {})
        self.ind = str(self.vstyle.get("indent", "  "))
        self.prims = {}                # module name -> source
        self.warn = []
        self.lines = []
        self.strict = False
        self.rom_seq = 0
        self.modnames = {}              # id(Circuit) -> Verilog module name
        self.modname_pool = Names()

    # -- helpers ------------------------------------------------------------------------------
    def add_prim(self, name, text):
        self.prims.setdefault(name, text)

    def expr(self, circ, c, i):
        """Verilog expression of the net(s) attached to port `i` of cell `c`."""
        sigs = c.port_sigs.get(i) or []
        return bus_expr(circ, sigs) if sigs else "1'bx"

    def out(self, circ, c, i):
        """Verilog expression driven by output port `i`; an unconnected output gets a dummy wire."""
        sigs = c.port_sigs.get(i)
        if sigs:
            return bus_expr(circ, sigs)
        name = "%s_%s" % (c.iname, c.ports[i].name) if c.ports[i].name else "%s_p%d" % (c.iname, i)
        name = vl_id("nc_" + name)
        if name not in circ._vdummy:
            circ._vdummy.append(name)
        return name

    def driven(self, circ, c, i):
        """True when port `i` is attached to a net that has a driver."""
        for sid in (c.port_sigs.get(i) or ()):
            for d, p, _ in circ.sigs[sid].terms:
                if d is not c and d.kind not in TRANSPARENT and d.ports[p].dir in DRIVER_DIRS:
                    return True
        return False

    def vinst(self, circ, c):
        """A unique, legal instance name."""
        name = vl_id(c.iname, "U%d" % c.idx)
        used = circ._vinst
        out = name
        n = 2
        while out in used:
            out = "%s_%d" % (name, n)
            n += 1
        used.add(out)
        return out

    def _inst(self, module, inst, conns, params=()):
        ind = self.ind
        head = "%s%s %s (" % (ind, module, inst)
        if params:
            head = "%s%s #(%s) %s (" % (ind, module, ", ".join(".%s(%s)" % (k, v) for k, v in params), inst)
        return [head] + [ind * 2 + x + ("," if k < len(conns) - 1 else "") for k, x in enumerate(conns)] + \
               ["%s);" % ind]

    def _named(self, circ, c, module, inst, names, params=()):
        """Instance by port *names* (ports are found through the geometry model).
        `names` = [(Logisim port name, default expression or None)]."""
        by_name = {p.name: i for i, p in enumerate(c.ports)}
        conns = []
        for pn, default in names:
            i = by_name.get(pn)
            if i is None:
                continue
            sigs = c.port_sigs.get(i) or []
            if c.ports[i].dir == PORT_IN:
                if not sigs or not self.driven(circ, c, i):
                    if default is None:
                        continue
                    conns.append(".%s(%s)" % (vl_id(pn, "P"), default))
                    continue
                conns.append(".%s(%s)" % (vl_id(pn, "P"), self.expr(circ, c, i)))
            elif sigs:
                conns.append(".%s(%s)" % (vl_id(pn, "P"), self.out(circ, c, i)))
        return self._inst(module, inst, conns, params)

    # -- file ------------------------------------------------------------------------------------
    def write(self, path, circuits):
        self.lines = []
        self.prims = {}
        proj = self.project
        dialect = "logisim-evolution" if proj.dialect == "evolution" else "Logisim"
        head = ["// %s" % ("=" * 78),
                "//  %s" % os.path.basename(path),
                "//  source : %s  (%s %s)" % (os.path.basename(proj.path), dialect, proj.source or ""),
                "//  tool   : LogisimTopoRouter v%s - declarative (structural) netlist" % __version__,
                "//",
                "//  * one module per Logisim circuit, in sheet order (parents first);",
                "//  * tunnels and splitters are resolved: every net carries its name, buses are",
                "//    vectors and bit taps become bit selects;",
                "//  * gates are Verilog primitives (gates with negated inputs are assigns);",
                "//  * Logisim has no bidirectional pins: X_in / X_out pin pairs whose output is driven",
                "//    by tri-state buffers are merged into a single inout port;",
                "//  * the Logisim library parts that have no Verilog equivalent are modelled by the",
                "//    small behavioural modules at the end of the file.",
                "// %s" % ("=" * 78)]
        for circ in circuits:
            try:
                self.module(circ)
            except Exception as exc:                    # a writer bug must not kill the run
                if self.strict:
                    raise
                self.warn.append("%s: Verilog generation failed (%s: %s)" % (circ.name, type(exc).__name__, exc))
                self.lines += ["", "// !!! %s: Verilog generation failed: %s" % (circ.name, exc)]
        tail = []
        if self.prims:
            tail = ["", "// %s" % ("=" * 78),
                    "// Logisim primitives used above - behavioural models of the library parts",
                    "// %s" % ("=" * 78)]
            for mod in sorted(self.prims):
                tail.append(self.prims[mod])
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(head + self.lines + tail).rstrip("\n") + "\n")
        return path

    # -- one module -----------------------------------------------------------------------------
    def module(self, circ):
        ind = self.ind
        st = circ.stats
        circ._vinst = set()
        circ._vdummy = []
        circ._valias = []
        gate_list = ", ".join("%s x%d" % (k, v) for k, v in sorted(st["gates"].items()))
        plex_list = ", ".join("%s x%d" % (k, v) for k, v in sorted(st["plexers"].items()))
        blk_list = ", ".join("%s x%d" % (k, v) for k, v in sorted(st["blocks"].items()))
        parents = [p.name for p in self.project.circuits if any(ref is circ for _, ref in p.children)]
        out = ["", "// %s" % ("-" * 78),
               "// %s" % circ.name,
               "//   sheet %d of %d   parents: %s" % (circ.order, len(self.project.sheet_list),
                                                     ", ".join(parents) or "-"),
               "//   cells %d = logic %d%s%s | state %d | blocks %d | io %d | sources %d" % (
                   st["cells"], st["n_logic"], " (%s)" % gate_list if gate_list else "",
                   " (%s)" % plex_list if plex_list else "", st["n_state"], st["n_blocks"],
                   st["n_io"], st["n_sources"]),
               "//   signals %d (buses %d) | levels %d | logic depth %d | feedback loops %d" % (
                   st["signals"], st["buses"], st["levels"], st["depth"], st["cycles"])]
        if blk_list:
            out.append("//   sub-circuits: %s" % blk_list)
        for text in circ.texts:
            out.append("//   note: %s" % text)

        # -- ports: inputs, outputs (X_in/X_out pairs merged), then the I/O library parts ---------
        ports = []
        inout_ids = set(id(x) for x in circ.inout_pins)
        for p in circ.input_pins:
            cl = circ.cluster_of_sig.get((p.port_sigs.get(0) or [None])[0])
            dirn = "inout" if (id(p) in inout_ids or (cl is not None and cl.bidir)) else "input"
            ports.append((dirn, p.aint("width", 1), circ.port_name[id(p)]))
        for p in circ.output_pins:
            if id(p) not in circ.port_merged:
                ports.append(("output", p.aint("width", 1), circ.port_name[id(p)]))
        for c in circ.cells:
            if c.name == "Clock":
                if str(self.vstyle.get("clock", "input")) != "input":
                    continue
                name = circ.port_name.get(id(c))
                if not name:
                    name = circ.port_name[id(c)] = circ.names.get(c.label or "clk_%d" % c.idx, "clk_%d" % c.idx)
                ports.append(("input", 1, name))
            elif c.name == "LED":
                ports.append(("output", c.aint("width", 1), circ.names.get(c.label or "led_%d" % c.idx, "led_%d" % c.idx)))
            elif c.name == "Button":
                ports.append(("input", 1, circ.names.get(c.label or "btn_%d" % c.idx, "btn_%d" % c.idx)))
            elif c.name == "Hex Digit Display":
                ports.append(("output", 4, circ.names.get(c.label or "hex_%d" % c.idx, "hex_%d" % c.idx)))
            elif c.name == "7-Segment Display":
                ports.append(("output", 8, circ.names.get(c.label or "seg_%d" % c.idx, "seg_%d" % c.idx)))
        decl = []
        for dirn, w, name in ports:
            rng = " [%d:0]" % (w - 1) if w > 1 else ""
            decl.append(("%s wire%s" % (dirn, rng), name))
        width = max(len(d) for d, _ in decl) if decl else 0
        out.append("module %s (" % vl_id(circ.name, "circuit_%d" % circ.order))
        for i, (d, name) in enumerate(decl):
            out.append("%s%-*s %s%s" % (ind, width, d, name, "," if i < len(decl) - 1 else ""))
        if not decl:
            out[-1] = "module %s;" % vl_id(circ.name, "circuit_%d" % circ.order)
            out.pop(-2)
        else:
            out.append(");")
        out.append("")

        # -- cells: in the order they have on the sheet (column by column, top to bottom), which
        # is the level order; without a sheet in level order as well
        body = []
        last_level = None
        order = sorted(circ.cells, key=(lambda c: (c.col, c.row, c.idx)) if circ.sheet is not None
                       else (lambda c: (c.level, c.col, c.row, c.idx)))
        for c in order:
            if c.name == "Pin" or c.name in DISPLAY_PARTS:
                continue
            if c.level != last_level:
                body.append("%s// ---- level %d" % (ind, c.level))
                last_level = c.level
            try:
                lines = self.cell(circ, c)
            except Exception as exc:
                if self.strict:
                    raise
                self.warn.append("%s: %s (%s) not converted (%s: %s)" % (
                    circ.name, c.iname, c.name, type(exc).__name__, exc))
                lines = ["%s// !!! %s (%s) not converted: %s: %s" % (ind, c.iname, c.name,
                                                                    type(exc).__name__, exc)]
            if c.notes:
                lines += ["%s// %s: %s" % (ind, c.iname, n) for n in c.notes]
            body += lines

        # -- nets (declared after the cells so that the dummy wires of unconnected outputs are known)
        wires = []
        for cl in circ.clusters:
            if cl.kind != "internal" or all(s in circ.merged_bit for s in cl.sigs):
                continue
            comment = ""
            if cl.bidir:
                comment = "   // external input and internal tri-state drivers"
            elif cl.tristate:
                comment = "   // tri-state bus, %d drivers" % len(cl.drivers)
            wires.append("%swire %s%s;%s" % (ind, "[%d:0] " % (cl.width - 1) if cl.width > 1 else "",
                                              cl.vname, comment))
        undriven = [s for s in circ.loose if s.sinks]
        if undriven:
            wires.append("%s// %d input(s) are connected to bits nothing drives (1'bx above)" % (ind, len(undriven)))
        for name in circ._vdummy:
            wires.append("%swire %s;   // output left unconnected" % (ind, name))
        if wires:
            out.append("%s// nets" % ind)
            out += wires + [""]
        if body:
            out.append("%s// netlist" % ind)
            out += body + [""]
        else:
            out.append("%s// (empty schematic: ports only)" % ind)
        if circ._valias:
            out.append("%s// X_in / X_out pairs of sub-circuits that sit on different nets here" % ind)
            out += ["%s%s" % (ind, a) for a in circ._valias] + [""]
        out.append("endmodule")
        self.lines += out

    # -- one cell -------------------------------------------------------------------------------
    def cell(self, circ, c):
        ind = self.ind
        kind, name = c.kind, c.name
        if kind == "gate":
            return self.gate(circ, c)
        if kind == "plexer":
            return self.plexer(circ, c)
        if kind == "source":
            return self.source(circ, c)
        if kind == "memory":
            return self.memory(circ, c)
        if kind == "block":
            return self.block(circ, c)
        if kind == "pass":
            inst = self.vinst(circ, c)
            y, a = self.out(circ, c, 0), self.expr(circ, c, 1)
            if name == "Transistor":
                ntype = (c.a("type", "p") or "p").lower() == "n"
                return ["%s%s %s (%s, %s, %s);" % (ind, "tranif1" if ntype else "tranif0", inst, y, a,
                                                    self.expr(circ, c, 2))]
            # transmission gate: conducts while G1 = 1 and G0 = 0
            return ["%stranif1 %s (%s, %s, %s);" % (ind, inst, y, a, self.expr(circ, c, 3))]
        if kind == "pull":
            up = str(c.a("pull", "0")).strip() == "1"
            return ["%s%s %s (%s);" % (ind, "pullup" if up else "pulldown", self.vinst(circ, c),
                                       self.expr(circ, c, 0))]
        if kind == "arith":
            return self.arith(circ, c)
        if kind == "io":
            return ["%s// %s %s (%s)" % (ind, c.iname, c.label or "", name)]
        if kind == "wiring":
            return ["%s// %s (%s)" % (ind, c.iname, name)]
        return ["%s// %s (%s): no conversion rule" % (ind, c.iname, name)]

    def block(self, circ, c):
        ref = self.project.block_ref(c)[1]
        inst = self.vinst(circ, c)
        by_port = {}                       # module port name -> [expression at an input pin, at an output pin]
        order = []
        for i, p in enumerate(c.ports):
            pin = c.pins[i] if i < len(c.pins) else None
            pname = ref.port_name.get(id(pin)) if (pin is not None and ref is not None) else None
            sigs = c.port_sigs.get(i) or []
            if p.dir == PORT_IN:
                if not sigs or not self.driven(circ, c, i):
                    continue                               # unconnected input: floats, as in Logisim
                expr = self.expr(circ, c, i)
            else:
                if not sigs:
                    continue                               # unconnected output
                expr = self.out(circ, c, i)
            if pname is None:
                pname = "P%d" % i
            slot = by_port.get(pname)
            if slot is None:
                by_port[pname] = slot = [None, None]
                order.append(pname)
            slot[0 if p.dir == PORT_IN else 1] = expr
        conns = []
        for pname in order:
            ie, oe = by_port[pname]
            if ie is not None and oe is not None and ie != oe:
                # an X_in / X_out pair merged into an inout: the input net is the bus, the
                # readers of the old output net follow it
                circ._valias.append("assign %s = %s;   // %s.%s" % (oe, ie, inst, pname))
            conns.append(".%s(%s)" % (vl_id(pname, "P"), ie if ie is not None else oe))
        return self._inst(self._modname(ref) if ref is not None else vl_id(c.sub, "block"), inst, conns)

    def gate(self, circ, c):
        ind = self.ind
        if c.name == "Bit Extender":
            return self.bit_extender(circ, c)
        fn = GATE_FUNCS[c.name]
        y = self.out(circ, c, 0)
        if fn in ("tbuf", "tnot"):
            a, en = self.expr(circ, c, 1), self.expr(circ, c, 2)
            if fn == "tbuf" and not y.startswith("{"):
                return ["%sbufif1 %s (%s, %s, %s);" % (ind, self.vinst(circ, c), y, a, en)]
            data = a if fn == "tbuf" else "(%s ^ 1'b1)" % a
            return ["%sassign %s = %s ? %s : 1'bz;   // tri-state %s" % (
                ind, y, en, data, "buffer" if fn == "tbuf" else "inverter")]
        ins = [i for i in c.sink_ports if self.driven(circ, c, i)]
        if not ins:
            return ["%sassign %s = 1'bx;   // %s: no input connected" % (ind, y, c.iname)]
        xs = [self.expr(circ, c, i) for i in ins]
        negs = [c.abool("negate%d" % (i - 1)) for i in ins]
        if fn in ("not", "buf") or len(xs) == 1:
            expr = ("~" + xs[0]) if negs[0] else xs[0]
            if fn == "not":
                expr = "~" + expr
            return ["%sassign %s = %s;" % (ind, y, expr)]
        if self.vstyle.get("gate_style", "primitive") == "primitive" and not any(negs):
            return ["%s%s %s (%s, %s);" % (ind, PRIM_GATE[fn], self.vinst(circ, c), y, ", ".join(xs))]
        terms = [("~" + x) if n else x for x, n in zip(xs, negs)]
        expr = "(%s)" % (" %s " % OP_SYM["and" if fn == "nand" else "or" if fn == "nor" else fn]).join(terms)
        if fn in ("nand", "nor", "xnor"):
            expr = "~" + expr
        return ["%sassign %s = %s;" % (ind, y, expr)]

    def bit_extender(self, circ, c):
        iw, ow = c.aint("in_width", 8), c.aint("out_width", 16)
        y, a = self.out(circ, c, 0), self.expr(circ, c, 1)
        pad = ow - iw
        if pad <= 0:
            return ["%sassign %s = %s;" % (self.ind, y, a)]
        t = c.a("type", "zero")
        fill = {"zero": "1'b0", "one": "1'b1"}.get(t)
        if t == "sign":
            fill = "%s[%d]" % (a, iw - 1)
        elif fill is None:
            fill = self.expr(circ, c, 2)
        return ["%sassign %s = {%d{%s}, %s};   // bit extender (%s)" % (self.ind, y, pad, fill, a, t)]

    def plexer(self, circ, c):
        ind = self.ind
        w = c.aint("width", 1)
        sel_w = c.aint("select", 1)
        n = 1 << sel_w
        has_en = _plexer_enable(c, self.project)
        if c.name == "Multiplexer":
            sel = self.expr(circ, c, n)
            en = self.expr(circ, c, n + 1) if has_en else None
            y = self.out(circ, c, len(c.ports) - 1)
            data = [self.expr(circ, c, i) for i in range(n)]
            off = vbits(w, "z") if c.a("disabled", "0") == "Z" else vbits(w, "0")
            if n == 2:
                inner = "%s ? %s : %s" % (sel, data[1], data[0])
            else:
                inner = data[0]
                for k in range(n - 1, 0, -1):
                    inner = "(%s == %d'd%d) ? %s : %s" % (sel, sel_w, k, data[k], inner)
            if en is not None:
                inner = "%s ? (%s) : %s" % (en, inner, off)
            return ["%sassign %s = %s;   // %d-to-1 multiplexer" % (ind, y, inner, n)]
        if c.name in ("Demultiplexer", "Decoder"):
            sel = self.expr(circ, c, n)
            en = self.expr(circ, c, n + 1) if has_en else None
            a = self.expr(circ, c, len(c.ports) - 1) if c.name == "Demultiplexer" else "1'b1"
            off = vbits(w, "z") if (c.abool("tristate") or c.a("disabled", "0") == "Z") else vbits(w, "0")
            lines = []
            for k in range(n):
                expr = "(%s == %d'd%d) ? %s : %s" % (sel, sel_w, k, a, off)
                if en is not None:
                    expr = "%s ? (%s) : %s" % (en, expr, off)
                lines.append("%sassign %s = %s;" % (ind, self.out(circ, c, k), expr))
            return lines
        return ["%s// %s (%s): no conversion rule" % (ind, c.iname, c.name)]

    def source(self, circ, c):
        ind = self.ind
        y = self.out(circ, c, 0)
        w = c.aint("width", 1)
        if c.name == "Constant":
            return ["%sassign %s = %s;   // constant" % (ind, y, const_literal(parse_constant(c.a("value"), w), w))]
        if c.name == "Ground":
            return ["%sassign %s = %s;   // ground" % (ind, y, vbits(w, "0"))]
        if c.name == "Power":
            return ["%sassign %s = %s;   // power" % (ind, y, vbits(w, "1"))]
        return []

    def arith(self, circ, c):
        ind = self.ind
        by = {p.name: i for i, p in enumerate(c.ports)}
        if c.name in ("Adder", "Subtractor"):
            s, co, a, b, ci = ("S", "COUT", "A", "B", "CIN" if c.name == "Adder" else "BI")
            op = "+" if c.name == "Adder" else "-"
            return ["%sassign {%s, %s} = %s %s %s %s %s;" % (ind, self.out(circ, c, by[co]),
                                                              self.out(circ, c, by[s]), self.expr(circ, c, by[a]), op,
                                                              self.expr(circ, c, by[b]), op, self.expr(circ, c, by[ci]))]
        if c.name == "Comparator":
            a, b = self.expr(circ, c, by["A"]), self.expr(circ, c, by["B"])
            if c.a("mode", "unsigned") == "signed":
                a, b = "$signed(%s)" % a, "$signed(%s)" % b
            return ["%sassign %s = (%s > %s);" % (ind, self.out(circ, c, by["GT"]), a, b),
                    "%sassign %s = (%s == %s);" % (ind, self.out(circ, c, by["EQ"]), a, b),
                    "%sassign %s = (%s < %s);" % (ind, self.out(circ, c, by["LT"]), a, b)]
        return ["%s// %s (%s): no conversion rule" % (ind, c.iname, c.name)]

    def memory(self, circ, c):
        ind = self.ind
        name = c.name
        inst = self.vinst(circ, c)
        trig = _trigger(c)
        if name in FF_KIND:
            kind = FF_KIND[name]
            mod = "logisim_%sff%s" % (kind, EDGE_SUFFIX[trig])
            self.add_prim(mod, _ff_source(mod, kind, trig))
            names = [(p, None) for p in ("D", "T", "J", "K", "S", "R")[:FF_INPUTS[name]]] + [
                ("CLK", None), ("Q", None), ("nQ", None), ("CLR", "1'b0"), ("PRE", "1'b0")]
            return self._named(circ, c, mod, inst, names)
        if name == "Register":
            mod = "logisim_register%s" % EDGE_SUFFIX[trig]
            self.add_prim(mod, _register_source(mod, trig))
            return self._named(circ, c, mod, inst, [("D", None), ("Q", None), ("CLK", None),
                                                    ("CLR", "1'b0"), ("EN", "1'b1")],
                               [("DATA_WIDTH", c.aint("width", 8))])
        if name == "Counter":
            mod = "logisim_counter%s" % EDGE_SUFFIX.get(trig, "")
            self.add_prim(mod, _counter_source(mod))
            try:
                vmax = int(str(c.a("max", "0x%x" % ((1 << c.aint("width", 8)) - 1))), 16)
            except ValueError:
                vmax = (1 << c.aint("width", 8)) - 1
            goal = {"wrap": 0, "stay": 1, "load": 2, "continue": 3}.get(c.a("ongoal", "wrap"), 0)
            return self._named(circ, c, mod, inst, [("D", None), ("Q", None), ("CLK", None), ("CLR", "1'b0"),
                                                    ("LD", "1'b0"), ("UD", "1'b1"), ("EN", "1'b1"), ("CARRY", None)],
                               [("WIDTH", c.aint("width", 8)), ("MAX", "32'h%08X" % (vmax & 0xFFFFFFFF)),
                                ("ON_GOAL", goal)])
        if name == "Shift Register":
            w = c.aint("width", 1)
            length = max(1, c.aint("length", 8))
            parallel = c.abool("parallel", True)
            mod = "logisim_shift_register_w%d_l%d%s%s" % (w, length, "" if parallel else "_s", EDGE_SUFFIX[trig])
            self.add_prim(mod, _shift_source(mod, w, length, parallel, trig))
            names = [("IN", None), ("OUT", None), ("SH", "1'b1"), ("CK", None), ("CLR", "1'b0"), ("LD", "1'b0")]
            names += [("TAP%d" % i, "1'b0") for i in range(length)]
            names += [("TAPO%d" % i, None) for i in range(length - 1)]
            return self._named(circ, c, mod, inst, names)
        if name in ("RAM", "ROM"):
            by = {p.name: i for i, p in enumerate(c.ports)}
            aw, dw = c.aint("addrWidth", 8), c.aint("dataWidth", 8)
            if name == "ROM":
                words = parse_mem(c.a("contents", ""))
                mod = "logisim_rom"
                if words:
                    self.rom_seq += 1
                    mod = "logisim_rom_%d" % self.rom_seq
                self.add_prim(mod, _rom_source(mod, words, dw))
                return self._named(circ, c, mod, inst, [("ADDR", None), ("DOUT", None), ("DATA", None)],
                                   [("ADDR_WIDTH", aw), ("DATA_WIDTH", dw)])
            clr = "CLR" in by
            if "DATA" in by:
                kind = "cs"
            elif "CLK" not in by:
                kind = "async"
            elif any(k.startswith("DIN") for k in by):
                kind = "sync"
            else:
                kind = "bidir"
            text, mod = _ram_source(kind, trig, clr)
            self.add_prim(mod, text)
            return self._named(circ, c, mod, inst, [("ADDR", None), ("DIN0", None), ("DOUT0", None),
                                                    ("DATA", None), ("OE", "1'b1"), ("WE", "1'b0"),
                                                    ("CS", "1'b0"), ("CLK", None), ("CLR", None)],
                               [("ADDR_WIDTH", aw), ("DATA_WIDTH", dw)])
        return ["%s// %s (%s): no conversion rule" % (ind, c.iname, name)]

    def _modname(self, circ):
        key = id(circ)
        if key not in self.modnames:
            self.modnames[key] = self.modname_pool.get(circ.name, "circuit_%d" % circ.order)
        return self.modnames[key]


# ======================================================================================
# Placement
# ======================================================================================
#
# Every schematic is re-drawn from left to right: primary inputs, one column of cells per
# topological level, primary outputs.  Cells face east and are right-aligned by their symbol,
# so all outputs leave on one vertical line.  Nets between cells far apart become *named*
# nets - a Logisim tunnel next to the pin, like the net names next to the pins in Xilinx
# PlanAhead; local nets are wired by the maze router.

INLINE_SOURCES = ("Constant", "Power", "Ground")
SIDE_VEC = {"left": (-1, 0), "right": (1, 0), "top": (0, -1), "bottom": (0, 1)}
TUNNEL_FACING = {"left": "east", "right": "west", "top": "south", "bottom": "north"}
TAP_FACING = {"left": "east", "right": "west", "top": "south", "bottom": "north"}
COMBINE_FACING = {"left": "west", "right": "east", "top": "north", "bottom": "south"}
BODY_FACING = {"Constant": {"left": "east", "right": "west", "top": "south", "bottom": "north"},
               "Power": {"left": "west", "right": "east", "top": "north", "bottom": "south"},
               "Ground": {"left": "west", "right": "east", "top": "north", "bottom": "south"}}
OUTWARD = {"east": "right", "west": "left", "north": "top", "south": "bottom"}
SIDE_DIR = {"left": "west", "right": "east", "top": "north", "bottom": "south"}
FACING_VEC = {"east": (GRID, 0), "west": (-GRID, 0), "north": (0, -GRID), "south": (0, GRID)}
ENTRY_ORDER = {"left": ("west", "north", "south"), "right": ("east", "north", "south"),
               "top": ("north", "west", "east"), "bottom": ("south", "west", "east")}


def pin_box(width, facing):
    """Pin.java: a small square behind the connection point."""
    w = pin_box_w(width)
    if facing == "west":
        return (0, -10, w, 20)
    if facing == "north":
        return (-w // 2, 0, w, 20)
    if facing == "south":
        return (-w // 2, -20, w, 20)
    return (-w, -10, w, 20)


def item_extent(t, side):
    """How far what is attached at a term (tunnel, constant copy, stub) reaches out of the cell."""
    vx = SIDE_VEC[side][0]
    if t.mode == "tunnel":
        w, h = tunnel_size(t.label, 12)
        return t.stub + (w if vx else h)
    if t.mode == "inline":
        return inline_box((0, 0), side, t.source)[2 if vx else 3]
    return 20 if t.mode == "wire" else 0


ARRIVAL = 60          # room the wired terms of an adapter need beyond their stubs to fan out


def arrival(terms):
    """How much room beyond the stubs an adapter leaves for the wires that still have to be
    routed to its terms (nothing when every term is a name or a constant)."""
    return ARRIVAL if any(t.mode == "wire" for t in terms) else 0


def src_adapter_ends(dp):
    """Ends (relative to the cell) of the splitter that fans a mixed driver port out into bits."""
    vx, vy = SIDE_VEC[dp.side]
    s1 = (dp.rel[0] + vx * 20, dp.rel[1] + vy * 20)
    return [(s1[0] + ex, s1[1] + ey) for ex, ey in splitter_ends(SIDE_DIR[dp.side], len(dp.terms), 10)]


def src_extent(dp):
    """How far the items at a driver port reach out of the cell."""
    vx = SIDE_VEC[dp.side][0]
    if not dp.terms:
        w, h = tunnel_size(dp.label, 12)
        return dp.stub + (w if vx else h)
    return 20 + max(20 + item_extent(t, dp.side) for t in dp.terms)


def exit_steps(pin, bbox, side):
    """Grid steps from a port to the first grid point outside the symbol box, on `side`."""
    x, y, w, h = bbox
    vx, vy = SIDE_VEC[side]
    if vx:
        return max(0, (pin[0] - (x if vx < 0 else x + w)) // GRID * (1 if vx < 0 else -1) + 1)
    return max(0, (pin[1] - (y if vy < 0 else y + h)) // GRID * (1 if vy < 0 else -1) + 1)


def slice_lines(pl):
    """(lines between the two splitters, ends of the splitter at the port) of a slice adapter.
    A port that repeats one line on every one of its bits gets a splitter with as many ends
    as the port has bits, all soldered to that line."""
    src = pl.terms[0].bit
    n = len(set(src))
    return n, (len(src) if n == 1 else n)


def along_spread(side, points, boxes=()):
    """How far points and boxes (relative to a pin) reach along a horizontal side: above, below."""
    if SIDE_VEC[side][1]:                   # a top / bottom side: things grow out of the pin
        return 0, 0
    ys = [y for x, y in points]
    for bx, by, bw, bh in boxes:
        ys += [by, by + bh]
    return max(0, -min(ys)), max(0, max(ys))


def pin_spread(pl, font):
    """How far what a pin carries reaches along its side, above and below the pin (the splitter
    of a bus with an even number of bits, for example, reaches further up than down)."""
    if pl is None or not pl.terms:
        return 0, 0
    boxes = [item_box(t, pl.side, font) for t in pl.terms if t.mode != "open"]
    return along_spread(pl.side, [(0, 0)] + [t.rel for t in pl.terms], boxes)


def source_spread(dp, font):
    """The same for the bit tunnels of a pin that carries a bus of several nets."""
    if dp is None or len(dp.terms) < 2:
        return 0, 0
    ends = splitter_ends(SIDE_DIR[dp.side], len(dp.terms), 10)
    boxes = [tunnel_rect(dp.side, e, t.stub, *tunnel_size(t.label, font)) for t, e in zip(dp.terms, ends)]
    return along_spread(dp.side, [(0, 0)] + ends, boxes)


def pin_reach(pl):
    """How far the adapter of a pin reaches out of it when its wires leave upwards or downwards
    (the tap in front of a north-facing output pin, then its stub); 0 otherwise."""
    if pl is None or not pl.terms:
        return 0
    vy = SIDE_VEC[pl.side][1]
    if not vy:
        return 0
    if pl.kind == "tap":
        base = 20
    elif pl.kind == "slice":
        base = pl.push + 40 + pl.gap * (slice_lines(pl)[1] - 1) // 2
    elif pl.kind == "combine":
        base = pl.push + 20 + pl.gap * (len(pl.terms) - 1) // 2
    else:
        base = 0
    return base + max(item_extent(t, pl.side) for t in pl.terms)


def pin_awkward(pin):
    """A pin whose wires leave other than towards the logic (it needs room)."""
    return OUTWARD[pin.facing] != ("left" if pin.abool("output") else "right")


def down(v, grid=GRID):
    return int(math.floor(v / float(grid))) * grid


def up(v, grid=GRID):
    return int(math.ceil(v / float(grid))) * grid


def tunnel_size(label, size=12):
    """(width, height) of a Logisim Tunnel shape around `label`."""
    return max(20, int(size * len(label) / 2.0) + 6), max(20, size + 4)


def block_spine(sh, loc, facing, ends):
    """Block the spine of a splitter (appearance "center"): 10 px in front of its combined
    end, over the rows / columns of its ends.  The combined end and the ends stay free: a
    wire may arrive at the combined end from any side."""
    fx, fy = FACING_VEC[facing]
    if fy:
        y = loc[1] + fy
        for x in range(min(e[0] for e in ends), max(e[0] for e in ends) + 1, GRID):
            sh.block.add((x, y))
    else:
        x = loc[0] + fx
        for y in range(min(e[1] for e in ends), max(e[1] for e in ends) + 1, GRID):
            sh.block.add((x, y))


def grid_points(rect, inset=0):
    """Grid points covered by a rectangle (x, y, w, h), edges included (minus `inset` px)."""
    x, y, w, h = rect
    x0, y0 = up(x + inset), up(y + inset)
    x1, y1 = down(x + w - inset), down(y + h - inset)
    if x1 < x0 or y1 < y0:
        return
    for yy in range(y0, y1 + 1, GRID):
        for xx in range(x0, x1 + 1, GRID):
            yield (xx, yy)


def bbox_of(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))


def bbox_union(boxes):
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    return (x0, y0, x1 - x0, y1 - y0)


def east_geometry(c, project):
    """(ports, bbox) of `c` as if it was facing east; the port order is preserved."""
    if c.kind == "block":
        ref = project.block_ref(c)[1]
        if ref is not None and c.pins:
            app = c.app or circuit_appearance(ref, project.block_ref(c)[0])
            offs = {id(pin): rotate_point(dx, dy, "east", app.facing) for dx, dy, pin in app.ports}
            ports = []
            for i, p in enumerate(c.ports):
                dx, dy = offs.get(id(c.pins[i]), rotate_point(p.dx, p.dy, "east", c.facing))
                ports.append(Port(dx, dy, p.dir, p.name, p.width))
            box = app.bbox if app.facing == "east" else rotate_bounds(*app.bbox, "east", app.facing)
            return ports, box
    if c.kind == "other":                 # a part without a geometry model is never turned
        return list(c.ports), c.bbox
    if c.exact:
        old = c.facing
        c.facing = "east"
        try:
            res = lib_ports(c, project)
        finally:
            c.facing = old
        if res is not None:
            return res[0], res[1]
    ports = []
    for p in c.ports:
        dx, dy = rotate_point(p.dx, p.dy, "east", c.facing)
        ports.append(Port(dx, dy, p.dir, p.name, p.width))
    return ports, rotate_bounds(*c.bbox, "east", c.facing)


def side_of(port, bbox, ports=()):
    """Side of the symbol box a port is wired from.  Gate inputs sit on the flat side of the
    symbol, a few pixels inside the box when the gate is tall or an input is negated; a column
    of inputs is therefore "left" even when the outer ones come close to the top / bottom edge."""
    x, y, w, h = bbox
    if port.dir in SINK_DIRS and port.dx < x + w / 2.0 and port.dx - x <= 12:
        if port.dx - x <= 5 or sum(1 for p in ports if p.dx == port.dx and p.dy != port.dy
                                   and p.dir in SINK_DIRS) >= 2:
            return "left"
    if abs(port.dx - x) <= 5:
        return "left"
    if abs(port.dx - (x + w)) <= 5:
        return "right"
    if abs(port.dy - (y + h)) <= 5:
        return "bottom"
    # not on an edge within 5 px (a bubble, a label or a port of a custom appearance sticks
    # out of the body): the nearest edge, a side edge before a top / bottom one
    near = [("left", port.dx - x), ("right", x + w - port.dx), ("top", port.dy - y),
            ("bottom", y + h - port.dy)]
    want = "left" if port.dir in SINK_DIRS else "right"
    return min(near, key=lambda t: (abs(t[1]), t[0] not in ("left", "right"), t[0] != want))[0]


def splitter_ends(facing, fanout, gap):
    """End offsets of a Logisim splitter with appearance "center" (SplitterParameters)."""
    if facing == "east":
        return [(20, -gap * (fanout // 2) + i * gap) for i in range(fanout)]
    if facing == "west":
        return [(-20, -gap * (fanout // 2) + i * gap) for i in range(fanout)]
    dx0 = gap * (((fanout + 1) // 2) - 1)
    dy = -20 if facing == "north" else 20
    return [(dx0 - i * gap, dy) for i in range(fanout)]


def pin_box_w(width):
    chars = 1 if width <= 1 else (width + 3) // 4
    return 20 if chars <= 2 else 10 * chars


def inline_size(src):
    if src.name == "Constant":
        chars = (src.aint("width", 1) + 3) // 4
        return (16 if chars <= 2 else 6 + 10 * chars), 16
    return 20, 20


def inline_box(point, side, src):
    """Box of a copy of the constant / power / ground `src` whose pin sits at `point`,
    the symbol hanging along `side` (away from the cell)."""
    w, h = inline_size(src)
    x, y = point
    if src.name == "Constant":
        if side == "left":
            return (x - w, y - 8, w, 16)
        if side == "right":
            return (x, y - 8, w, 16)
        if side == "top":
            return (x - w // 2, y - 16, w, 16)
        return (x - w // 2, y, w, 16)
    vx, vy = SIDE_VEC[side]
    return (x - 10 + vx * 10, y - 10 + vy * 10, 20, 20)


def tunnel_attrs(label, width, font_attr):
    """Attributes of a Tunnel carrying the `width`-bit net `label`."""
    attrs = {"label": label, "font": font_attr}
    if width > 1:
        attrs["width"] = str(width)
    return attrs


def tunnel_rect(side, point, stub, w, h):
    """Box of the tunnel whose tip sits `stub` px in front of `point` on `side`: the tag points
    at the pin (Tunnel.java: the tip is the location, the body lies behind it)."""
    vx, vy = SIDE_VEC[side]
    x, y = point[0] + vx * stub, point[1] + vy * stub
    if vy < 0:
        return (x - w // 2, y - h, w, h)
    if vy > 0:
        return (x - w // 2, y, w, h)
    return (x - w, y - h // 2, w, h) if vx < 0 else (x, y - h // 2, w, h)


def item_box(t, side, font):
    """Box (relative or absolute, like `t.rel`) of what is attached at a term."""
    if t.mode == "tunnel":
        w, h = tunnel_size(t.label, font)
        return tunnel_rect(side, t.rel, t.stub, w, h)
    if t.mode == "inline":
        return inline_box(t.rel, side, t.source)
    vx, vy = SIDE_VEC[side]
    return (t.rel[0] + vx * 10 - 1, t.rel[1] + vy * 10 - 1, 2, 2)


def resolve_stubs(items, side, font):
    """Stagger the stubs of tunnels that share one side of a cell so the boxes never overlap."""
    vy = SIDE_VEC[side][1]
    boxes = []                                    # (along0, along1, stub, depth)
    for t in sorted(items, key=(lambda t: (t.rel[1], t.rel[0])) if vy == 0 else (lambda t: (t.rel[0], t.rel[1]))):
        w, h = tunnel_size(t.label, font)
        stub = t.stub
        while True:
            if vy == 0:
                a0, a1, d = t.rel[1] - h / 2.0, t.rel[1] + h / 2.0, stub + w
            else:
                a0, a1, d = t.rel[0] - w / 2.0, t.rel[0] + w / 2.0, stub + h
            hit = next((b for b in boxes if b[0] < a1 and a0 < b[1] and stub < b[3]), None)
            if hit is None:
                break
            stub = up(hit[3] + 6)
        boxes.append((a0, a1, stub, d))
        t.stub = stub


class Gen:
    """A component generated by the planner (tunnel, splitter, copy of a constant, ...)."""
    __slots__ = ("name", "loc", "facing", "attrs", "ports", "net", "src", "bbox", "label")

    def __init__(self, name, loc, facing="east", attrs=None, ports=(), net=None, src=None, bbox=None,
                 label=""):
        self.name = name
        self.loc = loc
        self.facing = facing
        self.attrs = dict(attrs or {})
        self.ports = list(ports)           # absolute connection points
        self.net = net                     # net key (drawing)
        self.src = src                     # original component this was copied from
        self.bbox = bbox                   # absolute (x, y, w, h) when it matters
        self.label = label


class Term:
    """A net that has to arrive at a sink port (or at one end of the port's splitter)."""
    __slots__ = ("cluster", "bit", "rel", "point", "mode", "label", "source", "origin", "stub",
                 "nested", "net", "side", "width")

    def __init__(self, cluster, bit):
        self.cluster = cluster             # Cluster, or None when nothing drives it
        self.bit = bit                     # index inside the cluster, None for a whole bus
        self.rel = (0, 0)                  # arrival point, relative to the cell location
        self.point = None                  # arrival point, absolute
        self.mode = "open"                 # wire | tunnel | inline | open
        self.label = ""
        self.source = None                 # inline source Comp
        self.origin = None                 # (driver cell, driver port) of a wired term
        self.stub = 20
        self.nested = False                # a bit of a bus at a combiner end: own tap splitter
        self.net = None
        self.side = "left"
        self.width = 1                    # bits the tunnel of this term carries


class PortPlan:
    """How the sink port of a cell is fed."""
    __slots__ = ("cell", "port", "kind", "side", "terms", "gap", "pin", "split", "split_facing", "width",
                 "push", "members", "bits", "pitch")

    def __init__(self, cell, port, kind, terms):
        self.cell = cell
        self.port = port
        self.kind = kind                   # direct | tap | slice | combine | open | ladder | member
        self.members = []                  # ladder: the ports whose pins are the splitter ends
        self.bits = []                     # ladder: the bus bit at each of them
        self.pitch = 10                    # ladder: distance between those pins
        self.width = 1                     # bits the slice adapter hands to the port
        self.push = 0                      # distance between the port and its splitter
        self.side = "left"
        self.terms = terms
        self.gap = 10
        self.pin = (0, 0)                  # relative to the cell location
        self.split = None                  # splitter location, relative
        self.split_facing = "east"


class DrvPlan:
    """What leaves an output port of a cell."""
    __slots__ = ("cell", "port", "side", "cluster", "tunnel", "stub", "rel", "label", "width", "terms",
                 "net")

    def __init__(self, cell, port, cluster):
        self.net = None                   # router key of what leaves the port
        self.cell = cell
        self.port = port
        self.side = "right"
        self.cluster = cluster
        self.tunnel = False
        self.stub = 20
        self.rel = (0, 0)
        self.label = cluster.name            # name on the wire / tunnel leaving the port
        self.width = cluster.width           # its width
        self.terms = []                      # one tunnel per bit when the port mixes nets


class Sheet:
    """The planned layout of one circuit."""

    def __init__(self, circ, project, style):
        self.circ = circ
        self.project = project
        self.style = style
        self.cells = []
        self.geom = {}                     # cell idx -> (ports, bbox) facing east
        self.sinks = {}                    # (cell idx, port) -> PortPlan
        self.sources = {}                  # (cell idx, port) -> DrvPlan
        self.plans = []                    # [(cell, PortPlan)] of the cells and the output pins
        self.gen = []
        self.wires = []                    # [(a, b, net)] every wire of the sheet
        self.fixed = []                    # [(a, b, net, origin key or None)] stubs, known before routing
        self.block = set()                 # grid points no wire may use
        self.columns = []                  # (x_left, x_right) of every cell column
        self.col_of = {}                   # level -> column index (same thing, by level)
        self.rows = []                     # centre y of every row (None for empty rows)
        self.bands = []                    # (y_top, y_bottom) of every band
        self.x_in = self.x_out = 0
        self.width = self.height = 0
        self.origin = (0, 0)               # top-left of the drawing area
        self.port_abs = {}                 # (cell idx, port) -> absolute position
        self.n_wire = self.n_tunnel = self.n_inline = 0
        self.failed = []                   # wires the router could not place
        self.route_req = []                # (net, Term, target point, entry direction)
        self.bus_req = []                  # (net, port, splitter, entry direction, width): routed first
        self.routed = []                   # [(Term, origin)] wired by the router
        self.drc = []                      # (point, text) conflicts found in the wiring
        self.live = set()                  # points that conduct: ports, splitter ends, tunnel tips
        self.reserve = {}                  # point -> net: room for a tunnel a driver may still need
        self.texts = []                    # Text components of the source
        self.probes = []                   # Probe components of the source
        self.title_loc = (30, 24)
        self.title_text = ""
        self.ncol = self.nrow = 0
        self.back_edges = []                 # [(driver cell, reader cell)] loops broken for the layout
        self.pending = []                    # [(point, label, net, width)]: tunnels to be placed again


def pull_source(cl):
    """The constant / power / ground that feeds a net nothing reads (the source of a pass
    transistor): it is drawn at the one other terminal of that net."""
    if cl.sinks:
        return None
    pull = [d for d, _ in cl.drivers if d.name not in INLINE_SOURCES]
    if len(pull) > 1:
        return None
    return next((d for d, _ in cl.drivers if d.name in INLINE_SOURCES), None)


def _is_inline(c, circ):
    """A constant / power / ground that drives a net of its own: it is drawn at every pin it
    feeds (a copy per sink), or at the one transistor terminal of a net nothing reads, so it
    never needs a wire."""
    if c.name not in INLINE_SOURCES:
        return False
    for i in c.src_ports:
        for sid in c.port_sigs.get(i, ()):
            cl = circ.cluster_of_sig.get(sid)
            if cl is None or not any(d is c for d, _ in cl.drivers):
                return False
            if len(cl.drivers) == 1:
                continue
            src = pull_source(cl)
            if src is None or any(d.name not in INLINE_SOURCES and d is not c for d, _ in cl.drivers):
                return False
    return True


def mixed_clusters(circ):
    """Clusters whose driver ports do not all carry the same signals (a tri-state bus of which
    some drivers wire a few bits elsewhere).  Such a bus is never one net: every bit of it
    gets its own name (`name[k]`), at every driver and every sink."""
    out = set()
    for cl in circ.clusters:
        if len({tuple(c.port_sigs.get(i) or ()) for c, i in cl.drivers}) > 1:
            out.add(id(cl))
    return out


def emit_tunnel(sh, t, side, net, font, font_attr, key=None):
    """The tunnel of term `t` together with its stub."""
    vx, vy = SIDE_VEC[side]
    w, h = tunnel_size(t.label, font)
    tip = (t.point[0] + vx * t.stub, t.point[1] + vy * t.stub)
    rect = tunnel_rect(side, t.point, t.stub, w, h)
    sh.gen.append(Gen("Tunnel", tip, TUNNEL_FACING[side], tunnel_attrs(t.label, t.width, font_attr),
                      [tip], net, bbox=rect, label=t.label))
    sh.wires.append((t.point, tip, net))
    sh.fixed.append((t.point, tip, net, key))
    sh.block.update(q for q in grid_points(rect, 5) if q != tip)
    sh.live.add(tip)
    sh.n_tunnel += 1


def floating_clusters(circ, keep, pins_out):
    """Nets that nobody drives but several pins read stay one net: each gets a cluster of
    its own (tunnel label `float_n`), so the readers remain tied together."""
    taken = {cl.name for cl in circ.clusters}
    taken |= {(c.a("label") or "") for c in circ.comps if c.name == "Tunnel"}
    out = {}
    n = 0
    for sid, sig in enumerate(circ.sigs):
        if sid in circ.cluster_of_sig:
            continue
        readers = [(c, i) for c, i, _ in sig.terms
                   if i < len(c.ports) and c.ports[i].dir in SINK_DIRS and (c.idx in keep or c in pins_out)]
        if len(readers) < 2:
            continue
        n += 1
        name = "float_%d" % n
        while name in taken:
            name += "_"
        taken.add(name)
        cl = Cluster(-n)
        cl.name = cl.vname = name
        cl.label_src = "auto"
        cl.sigs = [sid]
        cl.sinks = readers
        out[sid] = cl
    return out


def _port_terms(circ, c, i, cls_of=None, mixed=()):
    """(kind, [(cluster, bit)]) of sink port `i` of cell `c`."""
    sigs = c.port_sigs.get(i) or []
    if not sigs:
        return "open", []
    cls_of = cls_of if cls_of is not None else circ.cluster_of_sig
    cls = [cls_of.get(s) for s in sigs]
    if all(cl is None for cl in cls):
        return "open", []
    if len(sigs) == 1:
        if cls[0].width > 1 and id(cls[0]) not in mixed:
            return "tap", [(cls[0], cls[0].sigs.index(sigs[0]))]
        return "direct", [(cls[0], None if cls[0].width == 1 else cls[0].sigs.index(sigs[0]))]
    if all(cl is cls[0] for cl in cls):
        if id(cls[0]) in mixed:
            return "combine", [(cls[0], cls[0].sigs.index(x)) for x in sigs]      # one name per bit
        start = _slice_start(cls[0].sigs, sigs)
        if start == 0 and len(sigs) == cls[0].width:
            return "direct", [(cls[0], None)]
        return "slice", [(cls[0], tuple(cls[0].sigs.index(x) for x in sigs))]   # window / permutation
    return "combine", [(cl, None if cl is None or cl.width == 1 else cl.sigs.index(s))
                       for s, cl in zip(sigs, cls)]


def layout_circuit(circ, project, style, route=True, hint=None):
    lay, rt = style["layout"], style["routing"]
    font = int(style["text"].get("size", 12))
    font_attr = "SansSerif plain %d" % font
    base = int(rt.get("stub", 20))
    sh = Sheet(circ, project, style)
    cellset = {c.idx: c for c in circ.cells if c.name != "Pin" and not _is_inline(c, circ)}
    cells = list(cellset.values())
    sh.cells = cells
    pins_in = sorted(circ.input_pins, key=lambda p: p.idx)
    pins_out = sorted(circ.output_pins, key=lambda p: p.idx)
    allpins = pins_in + pins_out
    sh.texts = [c for c in circ.comps if c.kind == "text"]
    sh.probes = [c for c in circ.comps if c.name == "Probe"]
    cls_of = dict(circ.cluster_of_sig)
    cls_of.update(floating_clusters(circ, cellset, pins_out))
    mixed = mixed_clusters(circ)

    def net_key(cl, bit=None):
        """Router key of what a term or a driver port carries: a bit of a mixed bus is a net of
        its own (the bus as such never is one)."""
        return (id(cl), bit) if id(cl) in mixed else id(cl)
    for c in circ.comps:
        c.new_loc = c.new_facing = None
    if not cells and not allpins:
        sh.origin = (60, 60)
        sh.width, sh.height = 600, 300
        return sh

    # -- columns: topological levels of the cell graph ----------------------------------------------
    # Feedback loops are broken at one edge per loop - preferably where a state element or a
    # hierarchical block feeds its own inputs, otherwise where the fewest wires have to go
    # back - so that every cell sits right of everything that feeds it.
    csucc = {n: {} for n in cellset}                  # u -> {v: [state outputs, edges]}
    indeg = defaultdict(int)
    for t, lst in circ.term_succ.items():
        n, p = t
        if n not in cellset:
            continue
        state_out = 0 if p not in cellset[n].through else 1
        for m, _ in lst:
            if m != n and m in cellset:
                e = csucc[n].setdefault(m, [1, 0])
                e[0] = min(e[0], state_out)
                e[1] += 1
    back = set()
    while True:
        sccs = tarjan_scc(sorted(csucc), csucc)
        cyclic = [g for g in sccs if len(g) > 1 or g[0] in csucc[g[0]]]
        if not cyclic:
            break
        for g in cyclic:
            gs = set(g)
            edges = [(u, v) for u in g for v in csucc[u] if v in gs]
            u, v = min(edges, key=lambda e: (csucc[e[0]][e[1]][0], csucc[e[0]][e[1]][1], -len(cellset[e[1]].sink_ports)))
            del csucc[u][v]
            back.add((u, v))
    lev = {n: 0 for n in csucc}
    for g in reversed(sccs):                           # sources first
        for n in g:
            for m in csucc[n]:
                if lev[m] < lev[n] + 1:
                    lev[m] = lev[n] + 1
    sh.back_edges = [(cellset[u], cellset[v]) for u, v in back]
    colmap = {level: k for k, level in enumerate(sorted(set(lev.values())))}
    for c in cells:
        c.col = colmap[lev[c.idx]]
    ncol = len(colmap)
    for p in pins_in:
        p.col = -1
    for p in pins_out:
        p.col = ncol

    # -- rows: bary-centre sweeps ---------------------------------------------------------------
    bycol = defaultdict(list)
    for c in cells:
        bycol[c.col].append(c)
    nrow = max(len(v) for v in bycol.values()) if bycol else 1
    pred, succ = defaultdict(set), defaultdict(set)
    for c in cells:
        for i in c.sink_ports:
            for sid in c.port_sigs.get(i, ()):
                cl = cls_of.get(sid)
                if cl is not None:
                    for d, _ in cl.drivers:
                        if d.idx in cellset and d is not c:
                            pred[c.idx].add(d.idx)
                            succ[d.idx].add(c.idx)
    row = {}

    def tie(c):
        return (c.bit_key if c.bit_key is not None else 999, c.loc[1], c.loc[0], c.idx)

    for k in bycol:
        for r, c in enumerate(sorted(bycol[k], key=tie)):
            row[c.idx] = r
    max_rows = int(lay.get("max_rows", 0) or 0)
    per_band = max_rows if 0 < max_rows < nrow else nrow

    def assign_rows(order, target):
        out = []
        prev = -1
        for c in order:
            r = max(int(round(target[c.idx])), prev + 1)
            out.append(r)
            prev = r
        hi = nrow - 1
        for j in range(len(out) - 1, -1, -1):
            out[j] = min(out[j], hi)
            hi = out[j] - 1
        return out

    def sweep(k, forward):
        lst = bycol[k]
        target = {}
        for c in lst:
            ns = (pred if forward else succ)[c.idx]
            vals = [row[d] for d in ns if (cellset[d].col < k if forward else cellset[d].col > k)]
            target[c.idx] = (sum(vals) / float(len(vals))) if vals else row[c.idx]
        order = sorted(lst, key=lambda c: (target[c.idx], tie(c)))
        changed = False
        for c, r in zip(order, assign_rows(order, target)):
            if row[c.idx] != r:
                row[c.idx] = r
                changed = True
        return changed

    for _ in range(int(lay.get("sweeps", 24))):
        changed = False
        for k in sorted(bycol):
            changed = sweep(k, True) or changed
        for k in sorted(bycol, reverse=True):
            changed = sweep(k, False) or changed
        if not changed:
            break
    for c in cells:
        c.row = row[c.idx]
        c.band = c.row // per_band

    # -- pins: rows from the cells they feed / are fed by -----------------------------------------
    prow = {}

    def pin_target(p):
        vals = []
        cls = []
        for sid in (p.port_sigs.get(0) or ()):
            cl = cls_of.get(sid)
            if cl is not None and cl not in cls:
                cls.append(cl)
        for cl in cls:
            if p.abool("output"):
                for d, _ in cl.drivers:
                    if d.idx in cellset:
                        vals.append(row[d.idx])
                    elif not d.abool("output") and prow.get(id(d)) is not None:
                        vals.append(prow[id(d)])
            else:
                for c, _ in cl.sinks:
                    if c.idx in cellset:
                        vals.append(row[c.idx])
                    elif c.abool("output") and prow.get(id(c)) is not None:
                        vals.append(prow[id(c)])
        return (sum(vals) / float(len(vals))) if vals else None

    for p in pins_in:
        prow[id(p)] = pin_target(p)
    for p in pins_out:
        prow[id(p)] = pin_target(p)
    loose = [p for p in allpins if prow[id(p)] is None]
    for k, p in enumerate(loose):                       # connected to nothing: park them at the bottom
        prow[id(p)] = nrow - 1 + (k + 1) / float(len(loose) + 1)

    def srow(x):
        return row[x.idx] if x.idx in cellset else prow[id(x)]

    def sband(x):
        if x.idx not in cellset and hint is not None and id(x) in hint:
            return hint[id(x)]
        return int(math.floor(srow(x))) // per_band

    # -- which nets are wired and which become tunnels --------------------------------------------
    mode = str(rt.get("mode", "auto"))
    max_col = int(rt.get("max_column_span", 3))
    max_row = int(rt.get("max_row_span", 8))
    origins = {}

    def origins_of(cl):
        if id(cl) not in origins:
            origins[id(cl)] = [(c, i) for c, i in cl.drivers if c.idx in cellset or c.name == "Pin"]
        return origins[id(cl)]

    def choose(cl, sink):
        best = None
        for o, opi in origins_of(cl):
            if o.idx in cellset:
                dcol = sink.col - o.col
            elif not o.abool("output"):
                dcol = sink.col + 1
            else:
                continue
            drow = abs(srow(o) - srow(sink))
            if mode == "labels":
                ok = False
            elif mode == "wires":
                ok = dcol >= 1
            else:
                ok = 1 <= dcol <= max_col + (1 if o.name == "Pin" else 0) and drow <= max_row \
                    and sband(o) == sband(sink)
            if ok and (best is None or (dcol, drow) < best[0]):
                best = ((dcol, drow), o, opi)
        return best

    bus_max = int(rt.get("bus_wire_max", 4))       # a wider port gets names, not a cable

    def make_plan(cell, port, kind, items):
        terms = []
        named = kind in ("slice", "combine") and bus_max > 0 and len(items) > bus_max
        for cl, bit in items:
            t = Term(cl, bit)
            if cl is not None:
                t.label = cl.name
                t.width = cl.width
                t.net = net_key(cl, bit)
                if id(cl) in mixed:                 # one bit, its own name and its own wire
                    t.label = "%s[%d]" % (cl.name, bit)
                    t.width = 1
                else:
                    t.nested = bit is not None and kind == "combine"
                if cl.drivers and all(d.name in INLINE_SOURCES for d, _ in cl.drivers):
                    t.mode = "inline"
                    t.source = cl.drivers[0][0]
                elif len(cl.drivers) > 1:
                    t.mode = "tunnel"                   # tri-state bus: every driver gets the name
                else:
                    best = None if named else choose(cl, cell)
                    if best is None:
                        t.mode = "tunnel"
                    else:
                        t.mode = "wire"
                        t.origin = (best[1], best[2])
            terms.append(t)
        return PortPlan(cell, port, kind, terms)

    sinks = {}
    for c in cells:
        for i in c.sink_ports:
            kind, items = _port_terms(circ, c, i, cls_of, mixed)
            sinks[(c.idx, i)] = make_plan(c, i, kind, items)
    for p in pins_out:
        kind, items = _port_terms(circ, p, 0, cls_of, mixed)
        sinks[(p.idx, 0)] = make_plan(p, 0, kind, items)
    tunnel_nets = set(id(t.cluster) for pl in sinks.values() for t in pl.terms
                      if t.mode == "tunnel" and t.cluster is not None)
    tunnel_nets.update(id(cl) for cl in circ.clusters             # a node several cells drive and
                      if not cl.sinks and sum(1 for d, _ in cl.drivers if d.idx in cellset) > 1)   # nothing reads
    wired_origins = set((t.origin[0].idx, t.origin[1]) for pl in sinks.values() for t in pl.terms
                        if t.mode == "wire")
    sh.sinks = sinks

    # -- geometry of every cell facing east ---------------------------------------------------------
    geom = {}
    for c in cells:
        geom[c.idx] = east_geometry(c, project)
    # Pins keep their facing and their order: Logisim derives the symbol of a sub-circuit
    # from the facings and positions of its pins, so the instances in the parent sheets stay
    # the same.  Their wires leave in the facing direction.
    for p in pins_in:
        geom[p.idx] = ([Port(0, 0, PORT_OUT, p.label or "", p.aint("width", 1))],
                       pin_box(p.aint("width", 1), p.facing))
        p.new_facing = p.facing
    for p in pins_out:
        geom[p.idx] = ([Port(0, 0, PORT_IN, p.label or "", p.aint("width", 1))],
                       pin_box(p.aint("width", 1), p.facing))
        p.new_facing = p.facing
    sh.geom = geom

    def name_sources(dp, sigs):
        """What a driver port of a named net carries: the whole net, a window of it, or - when
        the port mixes bits of the net with other signals - one tunnel per bit."""
        cl = dp.cluster
        dp.net = id(cl)
        if id(cl) not in mixed or len(sigs) <= 1:
            if id(cl) in mixed and len(sigs) == 1:
                k = cl.sigs.index(sigs[0])
                dp.label = "%s[%d]" % (cl.name, k)
                dp.width = 1
                dp.net = net_key(cl, k)
            return
        for k, sid in enumerate(sigs):
            t = Term(cl, cl.sigs.index(sid))
            t.label = "%s[%d]" % (cl.name, t.bit)
            t.mode = "tunnel"
            t.stub = base
            t.side = dp.side
            t.net = net_key(cl, t.bit)
            dp.terms.append(t)

    sources = {}
    for c in cells:
        ports, bb = geom[c.idx]
        for i in c.src_ports:
            cl = circ.cluster_of_sig.get((c.port_sigs.get(i) or [None])[0])
            if cl is None:
                continue
            dp = DrvPlan(c, i, cl)
            dp.side = side_of(ports[i], bb, ports) if i < len(ports) else "right"
            dp.rel = (ports[i].dx, ports[i].dy) if i < len(ports) else (0, 0)
            dp.stub = base
            dp.tunnel = id(cl) in tunnel_nets
            name_sources(dp, c.port_sigs.get(i) or [])
            sources[(c.idx, i)] = dp
    for p in pins_in:
        cl = circ.cluster_of_sig.get((p.port_sigs.get(0) or [None])[0])
        if cl is not None:
            dp = DrvPlan(p, 0, cl)
            dp.side = OUTWARD[p.facing]
            dp.stub = base
            dp.tunnel = id(cl) in tunnel_nets
            name_sources(dp, p.port_sigs.get(0) or [])
            sources[(p.idx, 0)] = dp
    sh.sources = sources

    # -- sink sides, relative arrival points, splitters --------------------------------------------
    plans = []
    shapes = [(c, geom[c.idx][0], geom[c.idx][1], i) for c in cells for i in c.sink_ports]
    for p in pins_out:
        w = pin_box_w(p.aint("width", 1))
        shapes.append((p, geom[p.idx][0], geom[p.idx][1], 0))
    for cell, ports, bb, i in shapes:
        pl = sinks[(cell.idx, i)]
        plans.append((cell, pl))
        pl.side = side_of(ports[i], bb, ports) if i < len(ports) else "left"
        pl.pin = (ports[i].dx, ports[i].dy) if i < len(ports) else (0, 0)
        if not pl.terms:
            continue
        px, py = pl.pin
        vx, vy = SIDE_VEC[pl.side]
        if pl.kind == "tap":
            pl.gap = 10
            pl.width = 1
            pl.split = (px + vx * 20, py + vy * 20)          # bus -> the one bit the port takes
            pl.split_facing = TAP_FACING[pl.side]
            pl.terms[0].rel = pl.split
        else:
            pl.gap = 10
            if pl.kind == "combine":
                pl.split_facing = COMBINE_FACING[pl.side]
            elif pl.kind == "slice":
                pl.width = len(pl.terms[0].bit)
                pl.split_facing = TAP_FACING[pl.side]
            pl.split = (px, py)
            for t in pl.terms:                               # adapters move out below
                t.rel = (px, py)
        for t in pl.terms:
            t.stub = base
            t.side = pl.side

    # -- runs of 1-bit ports of one side that all tap one bus: one splitter, its ends on the pins --
    by_side = defaultdict(list)
    for cell, pl in plans:
        if pl.terms:
            by_side[(cell.idx, pl.side)].append(pl)
    for (idx, side), group in by_side.items():
        cell = group[0].cell
        horiz = not SIDE_VEC[side][1]                 # left / right: the pins are stacked
        key = (lambda pl: (pl.pin[1], pl.pin[0])) if horiz else (lambda pl: (pl.pin[0], pl.pin[1]))

        def tappable(pl):
            return (pl.kind == "tap" and len(pl.terms) == 1 and pl.terms[0].bit is not None
                    and (idx, pl.port) not in sources)

        def closes(run):                              # one bus, one pitch, every bit once
            cl = run[0].terms[0].cluster
            bits = [pl.terms[0].bit for pl in run]
            pins = [pl.pin[1] if horiz else pl.pin[0] for pl in run]
            pitch = pins[1] - pins[0]
            first = run[0].terms[0]
            depth = {pl.pin[0] if horiz else pl.pin[1] for pl in run}      # the pins lie in one row
            return (len(set(bits)) == len(bits) and 0 < pitch <= 8 * GRID and pitch % GRID == 0 and len(depth) == 1
                    and all(q - p == pitch for p, q in zip(pins, pins[1:]))
                    and all(pl.terms[0].cluster is cl and pl.terms[0].mode == first.mode
                            and pl.terms[0].origin == first.origin for pl in run)
                    and (pitch == GRID or sh.project.dialect == "evolution"))

        run = []
        for pl in sorted(group, key=key) + [None]:
            if pl is not None and tappable(pl) and (not run or closes(run + [pl])):
                run.append(pl)
                continue
            if len(run) >= 2 and closes(run):
                first, n = run[0], len(run)
                gap = run[1].pin[1] - run[0].pin[1] if horiz else run[1].pin[0] - run[0].pin[0]
                vx, vy = SIDE_VEC[side]
                old = first.terms[0]
                bits = [pl.terms[0].bit for pl in run]
                t = Term(old.cluster, tuple(bits))
                t.label, t.width, t.net, t.mode = old.label, old.width, old.net, old.mode
                t.origin, t.stub, t.side = old.origin, base, side
                first.kind, first.terms = "ladder", [t]
                first.members = [pl.port for pl in run]
                first.bits = bits
                first.pitch, first.gap, first.width = gap, gap, old.cluster.width
                first.split_facing = TAP_FACING[side]
                if horiz:                             # end i sits on pin i
                    first.split = (first.pin[0] + vx * 20, first.pin[1] + gap * (n // 2))
                else:                                 # the ends run from the right to the left
                    dx0 = gap * (((n + 1) // 2) - 1)
                    first.split = (run[-1].pin[0] - dx0, first.pin[1] + vy * 20)
                t.rel = first.split
                for pl in run[1:]:
                    pl.kind, pl.terms = "member", []
            run = [pl] if pl is not None and tappable(pl) else []
    sh.plans = plans

    # -- what is attached to a port, and how far it reaches out of the cell -------------------------
    def stagger(items, side):
        if len(items) > 1:
            resolve_stubs(items, side, font)

    def place_adapters(group, side):
        """One side of a cell: the tunnels of plain ports are staggered, then every adapter (bus
        slice / combiner) is pushed beyond whatever its neighbours carry and - when their ends
        would overlap - beyond the adapters before it."""
        vx, vy = SIDE_VEC[side]
        plain = [pl for pl in group if pl.kind in ("direct", "tap", "ladder")]
        stagger([t for pl in plain for t in pl.terms if t.mode == "tunnel"], side)
        depth = max([item_extent(t, side) for pl in plain for t in pl.terms] or [0])
        placed = []                                    # (along0, along1, depth of the far end)
        for pl in plain:                               # a ladder keeps its rows free for its splitter
            if pl.kind == "ladder":
                pins = [sinks[(pl.cell.idx, p)].pin for p in pl.members]
                along = [(q[1] if vy == 0 else q[0]) for q in pins]
                placed.append((min(along) - 6, max(along) + 6, 20 + item_extent(pl.terms[0], side)))
        idx = group[0].cell.idx
        for dp in sources.values():                    # the bit adapter of a driver port of this side
            if dp.cell.idx != idx or dp.side != side or not dp.terms:
                continue
            along = [(e[1] if vy == 0 else e[0]) for e in src_adapter_ends(dp)]
            reach = max(item_extent(t, dp.side) for t in dp.terms)
            placed.append((min(along) - 6, max(along) + 6,
                           dp.rel[0] * vx + dp.rel[1] * vy + 20 + reach + arrival(dp.terms)))
        ads = sorted((pl for pl in group if pl.kind in ("slice", "combine")),
                     key=lambda p: (p.pin[1] if vy == 0 else p.pin[0], p.pin[0]))
        for pl in ads:
            repeat = False
            if pl.kind == "slice":
                repeat, w = (slice_lines(pl)[0] == 1), slice_lines(pl)[1]
            else:
                w = len(pl.terms)
            ahead = 40 if pl.kind == "slice" else 0
            if pl.kind == "combine" and sh.project.dialect == "evolution"                     and (len(ads) > 1 or any(t.mode == "tunnel" for t in pl.terms)):
                pl.gap = 30                             # labels at a 30 px pitch never stagger
            dpin = pl.pin[0] * vx + pl.pin[1] * vy      # depth of the pin (grows outwards)
            box = (sh.geom[pl.cell.idx][1] if pl.cell.idx in sh.geom else (0, 0, 0, 0))
            push = max(GRID * exit_steps(pl.pin, box, side) + GRID,      # its feed leaves the symbol first
                       up(depth + 10) if depth else 0)
            while True:
                split = (pl.pin[0] + vx * push, pl.pin[1] + vy * push)
                ends = [(split[0] + vx * ahead + ex, split[1] + vy * ahead + ey)
                        for ex, ey in splitter_ends(pl.split_facing, w, pl.gap)]
                along = [(e[1] if vy == 0 else e[0]) for e in ends]
                a0, a1 = min(along) - 6, max(along) + 6
                hit = [p for p in placed if p[0] < a1 and a0 < p[1] and dpin + push < p[2]]
                if not hit:
                    break
                push = up(max(p[2] for p in hit) + 20 - dpin)   # clear of its stubs and labels
            pl.push = push
            if pl.kind == "slice":
                pl.split = (pl.pin[0] + vx * (push + 40), pl.pin[1] + vy * (push + 40))
                if repeat:
                    # the line arrives one step beyond the first end of the repeating splitter
                    offs = splitter_ends(COMBINE_FACING[side], w, pl.gap)
                    e0, e1 = offs[0], offs[1]
                    top = (pl.pin[0] + vx * push + e0[0] + (-10 if e0[0] < e1[0] else 10 if e0[0] > e1[0] else 0),
                           pl.pin[1] + vy * push + e0[1] + (-10 if e0[1] < e1[1] else 10 if e0[1] > e1[1] else 0))
                    if pl.terms[0].cluster.width > 1:    # bus -> the one line: its end is that point
                        tap = splitter_ends(TAP_FACING[side], 1, 10)[0]
                        top = (top[0] - tap[0], top[1] - tap[1])
                    pl.split = top
                pl.terms[0].rel = pl.split
                far = push + 40 + item_extent(pl.terms[0], side) + arrival(pl.terms)
            else:
                pl.split = split
                for t, e in zip(pl.terms, ends):
                    t.rel = e if not t.nested else (e[0] + vx * 20, e[1] + vy * 20)
                stagger([t for t in pl.terms if t.mode == "tunnel"], side)
                far = push + 20 + max(20 + item_extent(t, side) if t.nested else item_extent(t, side)
                                      for t in pl.terms) + arrival(pl.terms)
            placed.append((a0, a1, dpin + far))

    groups = defaultdict(list)
    for cell, pl in plans:
        if pl.terms:
            groups[(cell.idx, pl.side)].append(pl)
    for dp in sources.values():                        # bit tunnels of a mixed driver port
        if len(dp.terms) > 1:
            resolve_stubs(dp.terms, dp.side, font)
    for (idx, side), group in groups.items():
        place_adapters(group, side)
    src_groups = defaultdict(list)
    for dp in sources.values():                        # tunnels of the driver ports of one side
        if dp.tunnel and not dp.terms:
            src_groups[(dp.cell.idx, dp.side)].append(dp)
    for group in src_groups.values():
        if len(group) > 1:
            resolve_stubs(group, group[0].side, font)
    out_tunnels = [t for p in pins_out for t in sinks[(p.idx, 0)].terms if t.mode == "tunnel"]

    # -- what every cell needs beyond its symbol box (label zones, splitters, constants) ------------
    relbox = {}
    for c in cells:
        bx, by, bw, bh = geom[c.idx][1]
        rects = [(bx, by, bw, bh)]
        for i in c.sink_ports:
            pl = sinks[(c.idx, i)]
            if not pl.terms:
                continue
            pts = [pl.pin]
            if pl.kind in ("tap", "slice", "ladder"):
                pts.append(pl.split)
            if pl.kind == "slice":                       # the ends of the splitter at the port
                vx, vy = SIDE_VEC[pl.side]
                pts += [(pl.pin[0] + vx * pl.push + ex, pl.pin[1] + vy * pl.push + ey)
                        for ex, ey in splitter_ends(COMBINE_FACING[pl.side], slice_lines(pl)[1], pl.gap)]
            elif pl.kind == "combine":
                pts += [pl.split] + [t.rel for t in pl.terms]
            rects.append(bbox_of(pts))
            for t in pl.terms:
                if t.mode == "open":
                    continue
                if t.nested:
                    vx, vy = SIDE_VEC[pl.side]
                    rects.append(bbox_of([t.rel, (t.rel[0] - vx * 20, t.rel[1] - vy * 20)]))
                rects.append(item_box(t, pl.side, font))
        for i in c.src_ports:
            dp = sources.get((c.idx, i))
            if dp is not None and not dp.tunnel and pull_source(dp.cluster) is not None                     and dp.cell.name not in INLINE_SOURCES:
                rects.append(inline_box(dp.rel, dp.side, pull_source(dp.cluster)))
            if dp is not None and dp.tunnel:
                if dp.terms:
                    rects.append(bbox_of([dp.rel] + [(e[0] + dp.rel[0], e[1] + dp.rel[1]) for e in src_adapter_ends(dp)]))
                    rects += [item_box(t, dp.side, font) for t in dp.terms]
                else:
                    rects.append(tunnel_rect(dp.side, dp.rel, dp.stub, *tunnel_size(dp.label, font)))
        relbox[c.idx] = bbox_union(rects)

    # -- rows and bands -------------------------------------------------------------------------------
    row_gap = int(lay.get("row_gap", 30))
    band_gap = int(lay.get("band_gap", 140))
    pitch = int(lay.get("io_pitch", 20))
    row_h = {}
    for c in cells:
        x0, y0, x1, y1 = relbox[c.idx]
        row_h[c.row] = max(row_h.get(c.row, 0), up(y1 - y0, 20))
    band_rows = defaultdict(list)
    for r in range(nrow):
        band_rows[r // per_band].append(r)
    nband = len(band_rows)
    pin_count = defaultdict(int)

    def pin_spreads(group):
        """(above, below) of what every pin of the group carries."""
        spread = {}
        for p in group:
            pl, dp = sinks.get((p.idx, 0)), sources.get((p.idx, 0))
            a, b = pin_spread(pl, font)
            a2, b2 = source_spread(dp, font)
            a, b = max(a, a2), max(b, b2)
            if dp is not None and len(dp.terms) > 1 and not (a2 or b2):
                a = b = max(a, b, 5 * len(dp.terms) + 10)     # they grow out of a top / bottom pin
            if pin_awkward(p):
                a, b = max(a, 25), max(b, 25)
            if p.abool("output"):                             # the adapter may grow out of the pin
                r = pin_reach(pl)
                a, b = max(a, r + 5), max(b, r + 5)
            spread[id(p)] = (a, b)
        return spread

    spread = pin_spreads(allpins)
    for p in allpins:                                 # vertical room the pins of a band need
        a, b = spread[id(p)]
        pin_count[sband(p)] += max(pitch, a + b)
    band_top, band_bottom = {}, {}
    y = 0
    for b in range(nband):
        band_top[b] = y
        h = sum(row_h[r] + row_gap for r in band_rows[b] if r in row_h)
        y += max(h, 20 + pin_count.get(b, 0))
        band_bottom[b] = y
        y += band_gap
    row_y = {}
    for b in range(nband):
        yy = band_top[b]
        for r in band_rows[b]:
            if r in row_h:
                row_y[r] = yy + row_h[r] // 2
                yy += row_h[r] + row_gap
    dr = sorted(row_y)

    def row_to_y(f):
        if not dr:
            return 40 + f * 40
        if f <= dr[0]:
            return row_y[dr[0]] + (f - dr[0]) * 40
        if f >= dr[-1]:
            return row_y[dr[-1]] + (f - dr[-1]) * 40
        for a, b2 in zip(dr, dr[1:]):
            if a <= f <= b2:
                return row_y[a] + (f - a) * (row_y[b2] - row_y[a]) / float(b2 - a)
        return row_y[dr[-1]]

    def place_pins(group):
        """Rows of a group of pins.  The order is the order of the pins in the source (it
        defines the symbol of the circuit); the rows follow the cells the pins connect to; what
        the pins carry keeps 10 px of clearance from what the next pin carries."""
        ys = {}
        order = sorted(group, key=lambda p: (p.loc[1], p.loc[0], p.idx))
        prev = None
        for p in order:
            a, b = spread[id(p)]
            yv = up(max(snap(pin_oy + row_to_y(prow[id(p)])), pin_oy + max(0, a - 10)))
            if prev is not None:
                yv = up(max(yv, ys[id(prev)] + max(pitch, spread[id(prev)][1] + a + 10)))
            ys[id(p)] = yv
            prev = p
        limit = down(pin_oy + band_bottom[nband - 1] - 10)
        nxt = None
        for p in reversed(order):
            if nxt is not None:
                limit = down(min(limit, ys[id(nxt)] - max(pitch, spread[id(p)][1] + spread[id(nxt)][0] + 10)))
            ys[id(p)] = yv = min(ys[id(p)], limit)
            nxt = p
        return ys

    pin_oy = up(int(lay.get("margin_top", 120)) + 16 * len(sh.texts))   # the notes sit above the pins
    y_in = place_pins(pins_in)
    y_out = place_pins(pins_out)

    # -- columns ---------------------------------------------------------------------------------------
    sym_w, zone_l, zone_r = defaultdict(int), defaultdict(int), defaultdict(int)
    for c in cells:
        bx, by, bw, bh = geom[c.idx][1]
        x0, y0, x1, y1 = relbox[c.idx]
        sym_w[c.col] = max(sym_w[c.col], up(bw))
        zone_l[c.col] = max(zone_l[c.col], up(bx - x0) + 10)
        zone_r[c.col] = max(zone_r[c.col], up(x1 - (bx + bw)) + 10)
    chan = max(int(lay.get("column_gap", 70)), 60)
    margin = int(lay.get("pin_margin", 150))
    lm = max([text_width(p.label or "", font) + pin_box_w(p.aint("width", 1)) + 50 for p in pins_in] or [0])
    rm = max([text_width(p.label or "", font) + pin_box_w(p.aint("width", 1)) + 50 for p in pins_out] or [0])
    in_zone = max([src_extent(dp) for dp in sources.values()
                   if dp.tunnel and dp.cell.name == "Pin"] or [0])
    out_left = out_right = 0                   # what the output pins carry next to them
    for p in pins_out:
        pl = sinks.get((p.idx, 0))
        if pl is None:
            continue
        vx, vy = SIDE_VEC[pl.side]
        for t in pl.terms:
            reach = (t.rel[0] * vx + t.rel[1] * vy if vx else 0) + item_extent(t, pl.side)
            if vx < 0:
                out_left = max(out_left, reach)
            elif vx > 0:
                out_right = max(out_right, reach)
    if any(p.facing == "west" for p in pins_in):
        lm += 80                                   # wires of west-facing input pins go round the pin
    if any(p.facing == "east" for p in pins_out):
        rm += 80
    x = max(margin, up(lm))
    x_in = x
    x += max(chan, up(in_zone + 20))
    columns = [None] * ncol
    for k in range(ncol):
        x += zone_l[k]
        left = x
        x += sym_w[k]
        columns[k] = (left, x)
        x += zone_r[k] + chan
    x_out = max(x, (columns[ncol - 1][1] + zone_r[ncol - 1] if ncol else x_in) + out_left + 20)
    oy = pin_oy
    st = circ.stats
    sh.title_loc = (30, 24)
    sh.title_text = "%s   -   sheet %d of %d   -   %d cells, %d columns, %d combinational levels, %d feedback loop(s)" % (
        circ.name, circ.order, len(project.sheet_list), st["cells"], ncol, st["levels"], st["cycles"])
    for k, t in enumerate(sh.texts):
        t.new_loc = (30, int(lay.get("margin_top", 120)) - 56 + 16 * k)
        sh.block.update(grid_points((30, t.new_loc[1] - 4, text_width(t.a("text") or "", font) + 10, 20), 4))
    sh.block.update(grid_points((30, 24, text_width(sh.title_text, int(style["text"].get("title_size", 16))) + 10, 22), 4))
    sh.width = x_out + max(margin, up(rm)) + out_right
    sh.height = oy + band_bottom[nband - 1] + int(lay.get("margin_bottom", 60))
    sh.columns = columns
    sh.x_in, sh.x_out = x_in, x_out
    sh.origin = (0, oy)
    sh.ncol, sh.nrow = ncol, nrow
    sh.rows = [row_y.get(r) for r in range(nrow)]
    sh.bands = [(oy + band_top[b], oy + band_bottom[b]) for b in range(nband)]

    # -- absolute positions ------------------------------------------------------------------------------
    locs = {}
    for c in cells:
        bx, by, bw, bh = geom[c.idx][1]
        lx = snap(columns[c.col][1] - bx - bw)
        ly = snap(oy + row_y[c.row] - by - bh / 2.0)
        locs[c.idx] = (lx, ly)
        c.new_loc = (lx, ly)
        c.new_facing = c.facing if c.kind == "other" else "east"
        sh.block.update(grid_points((lx + bx, ly + by, bw, bh)))
    port_abs = {}
    for c in cells:
        lx, ly = locs[c.idx]
        for i, p in enumerate(geom[c.idx][0]):
            port_abs[(c.idx, i)] = (lx + p.dx, ly + p.dy)
    for p in pins_in + pins_out:
        p.new_loc = (x_in if not p.abool("output") else x_out, (y_in if not p.abool("output") else y_out)[id(p)])
        p.row = int(math.floor(prow[id(p)]))
        p.band = sband(p)
        port_abs[(p.idx, 0)] = p.new_loc
        bx, by, bw, bh = geom[p.idx][1]
        sh.block.update(grid_points((p.new_loc[0] + bx, p.new_loc[1] + by, bw, bh)))
    sh.port_abs = port_abs
    sh.locs = locs

    # -- generated components: driver-side stubs and tunnels ----------------------------------------------
    for key, dp in sources.items():
        pin = port_abs[key]
        if dp.tunnel and not dp.terms and key in sinks:      # the port reads and drives the
            if any(t.mode == "tunnel" and t.net == dp.net for t in sinks[key].terms):
                continue                                    # net: the sink's tunnel does
        src = pull_source(dp.cluster)                # a node nothing reads: its power /
        if src is not None and dp.cell.name not in INLINE_SOURCES and not dp.tunnel:   # ground
            rect = inline_box(pin, dp.side, src)     # sits on the terminal
            attrs = {k: v for k, v in src.attrs.items() if k != "facing"}
            sh.gen.append(Gen(src.name, pin, BODY_FACING.get(src.name, {}).get(dp.side, "east"), attrs,
                              [pin], dp.net, src=src, bbox=rect))
            sh.block.update(q for q in grid_points(rect) if q != pin)
            sh.n_inline += 1
            continue
        if not dp.tunnel:
            if key in wired_origins:                 # reserve the first step out of the pin
                vx, vy = SIDE_VEC[dp.side]
                end = (pin[0] + vx * 10, pin[1] + vy * 10)
                sh.wires.append((pin, end, dp.net))
                sh.fixed.append((pin, end, dp.net, key))
            continue
        vx, vy = SIDE_VEC[dp.side]
        if dp.terms:                                   # one tunnel per bit of the port
            n = len(dp.terms)
            s1 = (pin[0] + vx * 20, pin[1] + vy * 20)
            ends = [(s1[0] + ex, s1[1] + ey) for ex, ey in splitter_ends(SIDE_DIR[dp.side], n, 10)]
            attrs = {"fanout": str(n), "incoming": str(n), "appear": "center"}
            for j in range(n):
                attrs["bit%d" % j] = str(j)
            g = Gen("Splitter", s1, SIDE_DIR[dp.side], attrs, [s1] + ends, dp.net,
                    bbox=bbox_of([s1] + ends))
            sh.gen.append(g)
            block_spine(sh, s1, SIDE_DIR[dp.side], ends)
            sh.wires.append((pin, s1, dp.net))
            sh.fixed.append((pin, s1, dp.net, key))
            for t, e in zip(dp.terms, ends):
                t.point = e
                emit_tunnel(sh, t, dp.side, t.net, font, font_attr, key)
            continue
        w, h = tunnel_size(dp.label, font)
        tip = (pin[0] + vx * dp.stub, pin[1] + vy * dp.stub)
        rect = tunnel_rect(dp.side, pin, dp.stub, w, h)
        sh.gen.append(Gen("Tunnel", tip, TUNNEL_FACING[dp.side], tunnel_attrs(dp.label, dp.width, font_attr),
                          [tip], dp.net, bbox=rect, label=dp.label))
        sh.wires.append((pin, tip, dp.net))
        sh.fixed.append((pin, tip, dp.net, key))
        sh.block.update(q for q in grid_points(rect, 5) if q != tip)
        sh.live.add(tip)
        sh.n_tunnel += 1

    # -- generated components at the sinks ------------------------------------------------------------------
    def feed_start(pl, ploc, net):
        """Start of the routed part of an adapter feed: the fixed stub leaves the symbol box."""
        steps = exit_steps(pl.pin, sh.geom[pl.cell.idx][1], pl.side)
        if steps <= 0:
            return ploc
        vx, vy = SIDE_VEC[pl.side]
        end = (ploc[0] + vx * steps * GRID, ploc[1] + vy * steps * GRID)
        sh.wires.append((ploc, end, net))
        sh.fixed.append((ploc, end, net, None))
        return end

    for cell, pl in plans:
        loc = locs.get(cell.idx, cell.new_loc)
        lx, ly = loc
        vx, vy = SIDE_VEC[pl.side]
        if pl.kind == "member":                        # fed by the ladder of its neighbour
            continue
        if not pl.terms:                                     # nothing connected: say so
            pt = (lx + pl.pin[0], ly + pl.pin[1])
            sh.gen.append(Gen("NoConnect", pt, "east", {}, [pt]))
            continue
        ploc = (lx + pl.pin[0], ly + pl.pin[1])
        dp = sources.get((cell.idx, pl.port))
        if dp is not None and dp.terms:                     # the port reads and drives the same
            dnets = set(t.net for t in dp.terms)           # bits: the driver's adapter names them
            if all(t.mode == "tunnel" and t.net in dnets for t in pl.terms):
                continue
        if pl.kind == "ladder":                        # one splitter, its ends on the pins of the run
            t = pl.terms[0]
            n = len(pl.members)
            sloc = (lx + pl.split[0], ly + pl.split[1])
            ends = [(sloc[0] + ex, sloc[1] + ey) for ex, ey in splitter_ends(pl.split_facing, n, pl.gap)]
            end_of = {b: k for k, b in enumerate(pl.bits)}          # bus bit -> the end (pin) it goes to
            if SIDE_VEC[pl.side][1]:                                 # top / bottom: the ends run right to left
                end_of = {b: n - 1 - k for b, k in end_of.items()}
            attrs = {"fanout": str(n), "incoming": str(t.cluster.width), "appear": "center"}
            if pl.gap != GRID:
                attrs["spacing"] = str(pl.gap // GRID)
            for j in range(t.cluster.width):                         # every bit is written down
                attrs["bit%d" % j] = str(end_of[j]) if j in end_of else "none"
            g = Gen("Splitter", sloc, pl.split_facing, attrs, [sloc] + ends, t.net,
                    bbox=bbox_of([sloc] + ends))
            sh.gen.append(g)
            block_spine(sh, sloc, pl.split_facing, ends)
            t.point = sloc
        elif pl.kind in ("tap", "slice"):
            t = pl.terms[0]
            src = t.bit if isinstance(t.bit, tuple) else (t.bit,)            # source bit per port bit
            lines = sorted(set(src))                                  # the source bits the port takes
            w = len(lines)
            line_of = {b: k for k, b in enumerate(lines)}
            repeat = pl.kind == "slice" and w == 1 < len(src)          # one line on every port bit
            box = None
            top = cloc = ends2 = None
            if pl.kind == "slice":                       # bits -> bus, in front of the port
                f2 = COMBINE_FACING[pl.side]
                cloc = (ploc[0] + vx * pl.push, ploc[1] + vy * pl.push)
                ends2 = [(cloc[0] + ex, cloc[1] + ey)
                         for ex, ey in splitter_ends(f2, slice_lines(pl)[1], pl.gap)]
                if repeat:
                    # every end of this splitter carries one bit of the port; a wire through all
                    # the ends solders them to the one line (the trick the source uses)
                    attrs = {"fanout": str(len(src)), "incoming": str(len(src)), "appear": "center"}
                    for k in range(len(src)):
                        attrs["bit%d" % k] = str(k)
                    top = (lx + pl.split[0], ly + pl.split[1])      # where the line arrives
                    if t.cluster.width > 1:                        # ... out of the bus tap
                        tap = splitter_ends(pl.split_facing, 1, 10)[0]
                        top = (top[0] + tap[0], top[1] + tap[1])
                    sh.wires.append((top, ends2[-1], t.net))
                    sh.fixed.append((top, ends2[-1], t.net, None))
                else:
                    # port bit k carries source bit src[k], i.e. line line_of[src[k]]
                    attrs = {"fanout": str(w), "incoming": str(len(src)), "appear": "center"}
                    for k, b in enumerate(src):
                        attrs["bit%d" % k] = str(line_of[b])
                g = Gen("Splitter", cloc, f2, attrs, [cloc] + ends2, id(pl), bbox=bbox_of([cloc] + ends2))
                sh.gen.append(g)
                box = g.bbox
                block_spine(sh, cloc, f2, ends2)
                if pl.push:
                    sh.bus_req.append((id(pl), feed_start(pl, ploc, id(pl)), cloc, ENTRY_ORDER[pl.side], len(src)))
            # the bus -> lines splitter (nothing of the kind when the bus is the one line)
            if not repeat or t.cluster.width > 1:
                sloc = (lx + pl.split[0], ly + pl.split[1])
                ends = [(sloc[0] + ex, sloc[1] + ey) for ex, ey in splitter_ends(pl.split_facing, w, pl.gap)]
                # "bit j" names the end (0-based) the j-th bit of the bus goes to; every bit is written
                attrs = {"fanout": str(w), "incoming": str(t.cluster.width), "appear": "center"}
                for j in range(t.cluster.width):
                    attrs["bit%d" % j] = str(line_of[j]) if j in line_of else "none"
                g = Gen("Splitter", sloc, pl.split_facing, attrs, [sloc] + ends, t.net,
                        bbox=bbox_of([sloc] + ends))
                sh.gen.append(g)
                box = g.bbox if box is None else bbox_union([box, g.bbox])
                block_spine(sh, sloc, pl.split_facing, ends)
                t.point = sloc
            else:
                t.point = top
        elif pl.kind == "combine":
            n = len(pl.terms)
            cloc = (lx + pl.split[0], ly + pl.split[1])
            ends = [(cloc[0] + ex, cloc[1] + ey) for ex, ey in splitter_ends(pl.split_facing, n, pl.gap)]
            attrs = {"fanout": str(n), "incoming": str(n), "appear": "center"}
            if pl.gap != 10:
                attrs["spacing"] = str(pl.gap // 10)
            for j in range(n):
                attrs["bit%d" % j] = str(j)
            g = Gen("Splitter", cloc, pl.split_facing, attrs, [cloc] + ends, None, bbox=bbox_of([cloc] + ends))
            sh.gen.append(g)
            block_spine(sh, cloc, pl.split_facing, ends)
            if pl.push:
                sh.bus_req.append((id(pl), feed_start(pl, ploc, id(pl)), cloc, ENTRY_ORDER[pl.side], n))
            for t, e in zip(pl.terms, ends):
                t.point = e
        else:
            for t in pl.terms:
                t.point = (lx + t.rel[0], ly + t.rel[1])
        for t in pl.terms:
            if t.nested:
                cl = t.cluster
                sloc = (lx + t.rel[0], ly + t.rel[1])
                ex, ey = splitter_ends(TAP_FACING[pl.side], 1, 10)[0]
                end = (sloc[0] + ex, sloc[1] + ey)
                attrs = {"fanout": "1", "incoming": str(cl.width), "appear": "center"}
                for j in range(cl.width):
                    attrs["bit%d" % j] = "0" if j == t.bit else "none"
                g = Gen("Splitter", sloc, TAP_FACING[pl.side], attrs, [sloc, end], t.net, bbox=bbox_of([sloc, end]))
                sh.gen.append(g)
                block_spine(sh, sloc, TAP_FACING[pl.side], [end])
                t.point = sloc
        for t in pl.terms:
            if t.mode == "open":
                sh.gen.append(Gen("NoConnect", t.point, "east", {}, [t.point]))
            elif t.mode == "inline":
                src = t.source
                rect = inline_box(t.point, pl.side, src)
                attrs = {k: v for k, v in src.attrs.items() if k != "facing"}
                sh.gen.append(Gen(src.name, t.point, BODY_FACING.get(src.name, {}).get(pl.side, "east"), attrs,
                                  [t.point], t.net, src=src, bbox=rect))
                sh.block.update(q for q in grid_points(rect) if q != t.point)
                sh.n_inline += 1
            elif t.mode == "tunnel":
                emit_tunnel(sh, t, pl.side, t.net, font, font_attr)
            else:                                   # wired: a fixed 20 px stub, the router meets its end
                end = (t.point[0] + vx * 20, t.point[1] + vy * 20)
                sh.wires.append((t.point, end, t.net))
                sh.fixed.append((t.point, end, t.net, None))
                sh.route_req.append((t.net, t, end, (-vx, -vy)))
    sh.n_wire = len(sh.route_req)
    sh.live = set(port_abs.values())
    for g in sh.gen:
        sh.live.update(g.ports)
    for key, dp in sources.items():                    # a wired driver may still need its name:
        if dp.tunnel or key not in wired_origins:      # keep the place in front of its port free
            continue
        pin = port_abs[key]
        vx, vy = SIDE_VEC[dp.side]
        w, h = tunnel_size(dp.label, font)
        pts = [(pin[0] + vx * GRID * k, pin[1] + vy * GRID * k) for k in range(1, dp.stub // GRID + 1)]
        pts += list(grid_points(tunnel_rect(dp.side, pin, dp.stub, w, h), 5))
        for q in pts:
            sh.reserve.setdefault(q, dp.net)
    if hint is None:                               # second pass: the pins know their band now
        hint = {}
        for p in allpins:
            yb = max(0, p.new_loc[1] - pin_oy)
            hint[id(p)] = max(b for b in range(nband) if band_top[b] <= yb)
        return layout_circuit(circ, project, style, route, hint)
    if route:
        route_sheet(sh, style)
        place_probes(sh, circ)
    return sh


# ======================================================================================
# Routing: a maze router for the local nets
# ======================================================================================
#
# Logisim joins wires wherever a wire *ends* on another wire, while two wires crossing each
# other in their interiors stay separate.  So every grid point records what the nets do there:
# 'H' / 'V' = inside a straight horizontal / vertical segment, 'N' = end, bend or junction.
# A new wire may cross other wires (interior over interior), may never touch a node of
# another net and may never run along another wire.

DIR_STEP = {"east": (GRID, 0), "west": (-GRID, 0), "north": (0, -GRID), "south": (0, GRID)}
AXIS = {"east": "H", "west": "H", "north": "V", "south": "V"}
VEC_DIR = {v: k for k, v in DIR_STEP.items()}
SIDE_OF_DIR = {"west": "left", "east": "right", "north": "top", "south": "bottom"}


def _dir(a, b):
    return (1 if b[0] > a[0] else -1 if b[0] < a[0] else 0, 1 if b[1] > a[1] else -1 if b[1] < a[1] else 0)


def straight(a, b, c):
    """b lies on the straight line a -> c (same direction, no turn, no reversal)."""
    d1, d2 = _dir(a, b), _dir(b, c)
    return d1 == d2


def merge_collinear(pts, net):
    """Longest straight wires out of a polyline."""
    out = []
    a = pts[0]
    for i in range(1, len(pts) - 1):
        b, c = pts[i], pts[i + 1]
        if straight(a, b, c):
            continue
        if a != b:
            out.append((a, b, net))
        a = b
    if a != pts[-1]:
        out.append((a, pts[-1], net))
    return out


class Router:
    def __init__(self, sh, style):
        rt = style["routing"]
        self.sh = sh
        self.block = sh.block
        self.node = {}                      # point -> net (ends, bends, junctions)
        self.h = defaultdict(set)           # point -> nets running horizontally through it
        self.v = defaultdict(set)
        self.tree = defaultdict(set)        # net -> every point the net already occupies
        self.conn = defaultdict(set)        # (net, origin key) -> points wired to that driver
        self.paths = []                     # [[net, origin, polyline, request]] of every routed wire
        self.users = defaultdict(set)       # point -> path indices using it (-1: a fixed wire)
        self.fixed_nets = defaultdict(set)  # point -> nets of the fixed wires using it
        self.bend = max(1, int(rt.get("bend_penalty", 40)) // GRID)
        self.max_detour = float(rt.get("max_detour", 2.5))
        self.limit = int(rt.get("search_limit", 60000))
        self.drc = []                       # conflicts added while routing
        self.notes = []                     # what could not be done properly (never cleared)
        self.weight = max(1.0, float(rt.get("heuristic_weight", 1.0)))
        self.x0, self.y0, self.x1, self.y1 = 0, 0, sh.width, sh.height
        for a, b, net, origin in sh.fixed:
            self.add_wire(a, b, net, origin)
        self.drc_fixed = self.drc           # conflicts between the fixed parts
        self.drc = []

    def add_wire(self, a, b, net, origin=None):
        """Register a straight wire of `net`; with `origin` it belongs to that driver."""
        if (a[0] != b[0]) and (a[1] != b[1]):
            raise ValueError("wire %s-%s is not axis parallel" % (a, b))
        dx = (1 if b[0] > a[0] else -1) if a[0] != b[0] else 0
        dy = (1 if b[1] > a[1] else -1) if a[1] != b[1] else 0
        n = (abs(b[0] - a[0]) + abs(b[1] - a[1])) // GRID
        horiz = dy == 0
        for i in range(n + 1):
            p = (a[0] + dx * GRID * i, a[1] + dy * GRID * i)
            if i == 0 or i == n:
                other = self.node.get(p)
                if other is not None and other != net:
                    self.drc.append((p, "node of %s meets node of %s" % (other, net)))
                self.node[p] = net
            else:
                same = (self.h if horiz else self.v)[p]
                other = self.node.get(p)
                if (other is not None and other != net) or any(x != net for x in same):
                    self.drc.append((p, "wire of %s runs over a wire / node of another net" % net))
                same.add(net)
            self.tree[net].add(p)
            self.users[p].add(-1)
            self.fixed_nets[p].add(net)
            if origin is not None:
                self.conn[(net, origin)].add(p)

    def ok(self, p, net, kind):
        """May `net` use point `p` as an interior point along `kind` ('H'/'V') or as a node ('N')?"""
        n = self.node.get(p)
        if n is not None and n != net:
            return False
        if kind == "H":
            return all(x == net for x in self.h[p])
        if kind == "V":
            return all(x == net for x in self.v[p])
        return all(x == net for x in self.h[p]) and all(x == net for x in self.v[p])

    def enter(self, q, net, d):
        if not (self.x0 <= q[0] <= self.x1 and self.y0 <= q[1] <= self.y1):
            return False
        if q in self.block and q not in self.tree[net]:
            return False
        if self.sh.reserve.get(q, net) != net and q not in self.tree[net]:
            return False                            # room kept for another driver's name
        if q in self.sh.live and q not in self.tree[net]:
            return False                            # a port / a splitter end / another tip
        return self.ok(q, net, AXIS[d])

    def route(self, net, starts, target, entry, limit=None, bound=True):
        """Cheapest polyline (list of grid points) from any of `starts` to `target`, entering
        the target in direction `entry`; None when there is none within the budget.
        `routing.heuristic_weight` above 1 inflates the heuristic (weighted A*): faster, but
        the paths may be longer than the shortest ones.  `bound`: the caller refuses wires
        longer than `max_detour` times the distance, so the search stops at that length."""
        limit = limit or self.limit
        if not self.ok(target, net, "N"):
            return None
        tree_n = self.tree[net]
        tree_n.add(target)                  # it becomes this net's point
        tx, ty = target
        w = self.weight
        base = min((abs(s[0] - tx) + abs(s[1] - ty)) // GRID for s in starts)
        max_len = int(self.max_detour * (base + 2)) if bound else 10 ** 9
        block, live, reserve = self.block, self.sh.live, self.sh.reserve
        node, hmap, vmap = self.node, self.h, self.v
        x0, y0, x1, y1 = self.x0, self.y0, self.x1, self.y1
        bend, alone = self.bend, {net}

        def f(q, g):
            return g + w * ((abs(q[0] - tx) + abs(q[1] - ty)) // GRID)

        best, parent, closed, steps = {}, {}, set(), {}
        heap = []
        counter = 0
        for s in starts:
            is_node = node.get(s) == net
            if not is_node and not self.ok(s, net, "N"):
                continue                               # the start becomes a node of this net:
            for d, (dx, dy) in DIR_STEP.items():       # no other net may pass through it
                q = (s[0] + dx, s[1] + dy)
                if not self.enter(q, net, d):
                    continue
                st = (q, d)
                if 1 < best.get(st, 1e18):
                    best[st] = 1
                    steps[st] = 1
                    parent[st] = (s, None)
                    heapq.heappush(heap, (f(q, 1), counter, st))
                    counter += 1
        expands = 0
        while heap:
            _, _, st = heapq.heappop(heap)
            if st in closed:
                continue
            closed.add(st)
            g = best[st]
            p, d_in = st
            if p == target and d_in == entry:
                pts = [p]
                while parent[st][1] is not None:
                    st = parent[st]
                    pts.append(st[0])
                pts.append(parent[st][0])
                pts.reverse()
                return pts
            if steps[st] >= max_len:
                continue
            expands += 1
            if expands > limit:
                return None
            px, py = p
            back = REVERSE.get(d_in)
            for d, (dx, dy) in DIR_STEP.items():
                if d == back:
                    continue                           # no spikes: a wire never doubles back
                q = (px + dx, py + dy)
                # enter(q, net, d) - inlined: this is the hot loop
                if not (x0 <= q[0] <= x1 and y0 <= q[1] <= y1):
                    continue
                if q not in tree_n and (q in block or q in live or reserve.get(q, net) != net):
                    continue
                axis = AXIS[d]
                o = node.get(q)
                if o is not None and o != net:
                    continue
                same = hmap.get(q) if axis == "H" else vmap.get(q)
                if same and not same <= alone:
                    continue
                # ok(p, net, axis when going straight on, else "N")
                if d == d_in:
                    same = hmap.get(p) if axis == "H" else vmap.get(p)
                    if same and not same <= alone:
                        continue
                else:
                    o = node.get(p)
                    if o is not None and o != net:
                        continue
                    same, same2 = hmap.get(p), vmap.get(p)
                    if (same and not same <= alone) or (same2 and not same2 <= alone):
                        continue
                st2 = (q, d)
                if st2 in closed:
                    continue
                g2 = g + 1 + (0 if d == d_in else bend)
                if g2 < best.get(st2, 1e18):
                    best[st2] = g2
                    steps[st2] = steps[st] + 1
                    parent[st2] = st
                    heapq.heappush(heap, (f(q, g2), counter, st2))
                    counter += 1
        return None

    def register(self, pts, net, origin, owner):
        """Usage bookkeeping of one polyline (`owner` = its path index)."""
        n = len(pts)
        self.tree[net].update(pts)
        if origin is not None:
            self.conn[(net, origin)].update(pts)
        for i, p in enumerate(pts):
            self.users[p].add(owner)
            if i == 0 or i == n - 1:
                self.node[p] = net
            elif straight(pts[i - 1], p, pts[i + 1]):
                (self.h if pts[i - 1][1] == p[1] else self.v)[p].add(net)
            else:
                self.node[p] = net

    def commit(self, pts, net, origin, req=None):
        """Place a routed polyline: wires on the sheet and usage bookkeeping."""
        self.paths.append([net, origin, list(pts), req])
        self.register(pts, net, origin, len(self.paths) - 1)
        self.sh.wires.extend(merge_collinear(pts, net))

    def others(self, q, net):
        """(rippable path indices, fixed conflict) of other nets that use point `q`."""
        rip = set()
        hard = bool(self.fixed_nets[q] - {net})
        for k in self.users[q]:
            if k < 0 or self.paths[k][0] == net:
                continue
            if self.paths[k][3] is None:
                hard = True                  # a port -> splitter feed: it has to stay
            else:
                rip.add(k)
        return rip, hard

    def rebuild(self):
        for d in (self.node, self.h, self.v, self.tree, self.conn, self.users, self.fixed_nets):
            d.clear()
        for a, b, net, origin in self.sh.fixed:
            self.add_wire(a, b, net, origin)
        self.drc = []                          # only the fixed parts' conflicts; notes survive
        for k, (net, origin, pts, req) in enumerate(self.paths):
            self.register(pts, net, origin, k)

    def rip(self, victims):
        """Take routed wires off the sheet; they are routed again.  Returns their requests.
        The other wires of the same net and driver go with them: they may have reached their
        pins only through a wire that is removed."""
        drivers = {(self.paths[k][0], self.paths[k][1]) for k in victims}
        victims = {k for k, p in enumerate(self.paths) if p[3] is not None and (p[0], p[1]) in drivers}
        reqs = []
        for k in sorted(victims, reverse=True):
            net, origin, pts, req = self.paths.pop(k)
            for seg in merge_collinear(pts, net):
                self.sh.wires.remove(seg)
            if req[3].mode != "tunnel":             # one that got its name meanwhile is done
                reqs.append(req)
        self.rebuild()
        return reqs


def prepare_stubs(sh):
    """No fixed stub may run over a port, a splitter end or a tunnel tip of another net (ports
    10 px apart on one side of a block).  A stub that would is cut short; a tunnel that loses
    its stub this way is taken off the sheet and gets a place of its own from the router."""
    def way(f):                                   # (start, direction) of a fixed stub
        a, b = f[0], f[1]
        return (a, 0 if a[0] == b[0] else (1 if b[0] > a[0] else -1), 0 if a[1] == b[1] else (1 if b[1] > a[1] else -1))

    def length(f):
        return abs(f[1][0] - f[0][0]) + abs(f[1][1] - f[0][1])

    longest = {}                                  # (start, direction) -> the longest stub
    for f in sh.fixed:
        if f[0][0] != f[1][0] and f[0][1] != f[1][1]:
            continue
        k = way(f)
        if k not in longest or length(f) > length(longest[k]):
            longest[k] = f
    for f in [f for f in sh.fixed if longest.get(way(f)) != f]:   # a port that reads and drives:
        sh.fixed.remove(f)                        # one wire leaves it
        if (f[0], f[1], f[2]) in sh.wires:
            sh.wires.remove((f[0], f[1], f[2]))
    own = defaultdict(set)                        # net -> live points that belong to it
    touch = defaultdict(set)                      # net -> every point of its fixed wires
    port_pts = set(sh.port_abs.values())          # every port, every splitter end
    tips = {g.loc: g.net for g in sh.gen if g.name == "Tunnel"}
    splitters = defaultdict(list)                 # point -> splitters with a port there
    for g in sh.gen:
        if g.name == "Splitter":
            port_pts.update(g.ports)
            for q in g.ports:
                splitters[q].append(g)
    for a, b, net, key in sh.fixed:
        own[net].add(a)                           # the port / the end the stub starts at
        touch[net].update((a, b))
        if b not in port_pts and tips.get(b, net) == net:
            own[net].add(b)                       # its own far end: a tip, a stub end
    for net, pts in touch.items():                # the ends of a splitter a net wires belong to it
        for g in {g for q in pts for g in splitters.get(q, ())}:
            own[net].update(g.ports)
    live = sh.live
    keep, cut = [], {}
    for a, b, net, key in sh.fixed:
        dx = (1 if b[0] > a[0] else -1) if a[0] != b[0] else 0
        dy = (1 if b[1] > a[1] else -1) if a[1] != b[1] else 0
        n = (abs(b[0] - a[0]) + abs(b[1] - a[1])) // GRID
        q = a
        for i in range(1, n + 1):
            p = (a[0] + dx * GRID * i, a[1] + dy * GRID * i)
            if p in live and p not in own[net]:
                break
            q = p
        if q == b:
            keep.append((a, b, net, key))
            continue
        sh.wires.remove((a, b, net))
        if q != a:
            keep.append((a, q, net, key))
            sh.wires.append((a, q, net))
        cut[(a, b, net)] = q
    if not cut:
        return
    sh.fixed[:] = keep
    tunnels = {g.loc: g for g in sh.gen if g.name == "Tunnel"}
    for (a, b, net), q in cut.items():
        g = tunnels.get(b)
        if g is None:
            continue                                # a stub the router starts from anyway
        sh.gen.remove(g)                            # the tunnel is placed again, with a way to it
        sh.block.difference_update(grid_points(g.bbox, 5))
        sh.live.discard(b)
        sh.n_tunnel -= 1
        sh.pending.append((a, g.label, net, int(g.attrs.get("width", 1))))
    feeds = []
    for net, a, b, entries, width in sh.bus_req:     # a feed whose start moved
        q = next((q for (p, e, n), q in cut.items() if e == a and n == net), a)
        feeds.append((net, q, b, entries, width))
    sh.bus_req[:] = feeds
    reqs = []
    for net, t, target, entry in sh.route_req:       # wired terms whose stub was cut
        q = next((q for (p, e, n), q in cut.items() if p == t.point and n == net), target)
        reqs.append((net, t, q, entry if q == target else None))
    sh.route_req[:] = reqs


def route_sheet(sh, style):
    """Wire the local nets; whatever the router cannot place becomes a named net."""
    font = int(style["text"].get("size", 12))
    prepare_stubs(sh)
    r = Router(sh, style)
    sh.router = r

    def escape(point, net, w, h):
        """The cheapest way from `point` to a place where a label of w x h fits: (polyline,
        side of the label body, ripped paths), or None.  The way may cross routed wires (they
        are routed again) and may run through symbol bodies or reserved lanes at a price; it
        never touches a port, a splitter end, a tip or a fixed wire of another net.  A label
        body conducts nothing: whatever lies under it only costs."""
        tree_n = r.tree[net]
        block, live, reserve = sh.block, sh.live, sh.reserve
        fixed = r.fixed_nets
        best = None
        cost_of, parent = {}, {}
        heap = [(0, 0, point, None)]
        counter = 1
        expands = 0
        while heap:
            cost, _, p, d_in = heapq.heappop(heap)
            if best is not None and cost >= best[0]:
                break
            st = (p, d_in)
            if cost_of.get(st, 1e18) < cost:
                continue
            cost_of[st] = cost
            expands += 1
            if expands > 20000:
                break
            # a turn and the tip make p a node of the net: no other wire may pass there
            node_ok = d_in is None or r.ok(p, net, "N")
            if d_in is not None and node_ok:
                for side in SIDE_VEC:                      # where the label body lies
                    price = 10
                    for q in grid_points(tunnel_rect(side, p, 0, w, h), 5):
                        if q == p or q in tree_n:
                            continue
                        if q in block:
                            price += 40                   # another label, a symbol
                        elif q in live:
                            price += 25                   # a port under the label
                        elif reserve.get(q, net) != net:
                            price += 20
                        if not r.ok(q, net, "N"):
                            price += 12                   # a wire under the label
                    if side == SIDE_OF_DIR[d_in]:
                        price -= 10                       # straight on: the tidiest
                    elif side == SIDE_OF_DIR[REVERSE[d_in]]:
                        price += 15                       # over the wire just drawn
                    else:
                        price += 5
                    if best is None or cost + price < best[0]:
                        pts, s = [p], st
                        while s[1] is not None:
                            s = parent[s]
                            pts.append(s[0])
                        pts.reverse()
                        best = (cost + price, pts, side)
            if cost > 900:
                continue
            for d, (dx, dy) in DIR_STEP.items():
                if d == REVERSE.get(d_in) or (d != d_in and not node_ok):
                    continue
                q = (p[0] + dx, p[1] + dy)
                if not (r.x0 <= q[0] <= r.x1 and r.y0 <= q[1] <= r.y1):
                    continue
                price = 0
                victims = set()
                if q not in tree_n:
                    if q in live or (fixed[q] - {net}):
                        continue                           # conducts: never crossed
                    if q in block:
                        price += 40                       # through a symbol body
                    elif reserve.get(q, net) != net:
                        price += 20
                    if not r.ok(q, net, AXIS[d]):
                        rip, hard = r.others(q, net)
                        if hard:
                            continue                       # a bus feed: it has to stay
                        victims = rip
                        price += 30 * max(1, len(rip))
                c2 = cost + GRID + (0 if d == d_in else 20) + price
                st2 = (q, d)
                if c2 < cost_of.get(st2, 1e18):
                    cost_of[st2] = c2
                    parent[st2] = st
                    heapq.heappush(heap, (c2, counter, q, d))
                    counter += 1
        return best

    def place_tunnel(point, label, net, width, key):
        """A tunnel for `net` connected to `point`: a way out is searched for (see `escape`),
        the way becomes fixed wiring and the label stands at its end.  Routed wires in the way
        are ripped up and routed again; nothing fixed is ever crossed."""
        w, h = tunnel_size(label, font)
        found = escape(point, net, w, h)
        if found is None:
            r.notes.append((point, "no room for the label %s" % label))
            return 0
        _, pts, side = found
        victims = set()                              # wires the way runs along: they go
        for i, q in enumerate(pts[1:], 1):
            if q in r.tree[net]:
                continue
            if i == len(pts) - 1:
                free = r.ok(q, net, "N")
            else:
                free = r.ok(q, net, AXIS[VEC_DIR[(pts[i + 1][0] - q[0], pts[i + 1][1] - q[1])]])
            if not free:
                victims |= r.others(q, net)[0]
        if victims:
            queue.extend(r.rip(victims))
        segs = merge_collinear(pts, net)
        sh.wires.extend(segs)
        for a, b, _ in segs:
            sh.fixed.append((a, b, net, key))
            r.add_wire(a, b, net, key)
        tip = pts[-1]
        rect = tunnel_rect(side, tip, 0, w, h)
        sh.gen.append(Gen("Tunnel", tip, TUNNEL_FACING[side],
                          tunnel_attrs(label, width, "SansSerif plain %d" % font), [tip], net,
                          bbox=rect, label=label))
        sh.block.update(q for q in grid_points(rect, 5) if q != tip)
        sh.live.add(tip)
        sh.n_tunnel += 1
        return (abs(tip[0] - point[0]) + abs(tip[1] - point[1])) // GRID

    for point, label, net, width in sh.pending:  # planned tunnels whose straight stub had no room
        place_tunnel(point, label, net, width, None)

    for net, a, b, entries, width in sh.bus_req:       # port -> splitter feeds: they have to exist
        r.node[a] = net
        r.tree[net].add(a)
        pts = None
        for entry in entries:                            # straight in if possible
            pts = r.route(net, {a}, b, entry, 8 * r.limit, bound=False)   # search harder
            if pts is not None:
                break
        if pts is None:                                 # last resort: an L, flagged
            def free(q):
                return q in r.tree[net] or (r.ok(q, net, "N") and q not in sh.block and q not in sh.live
                                            and sh.reserve.get(q, net) == net)
            if a[0] == b[0] or a[1] == b[1]:
                pts = [a, b]
            else:
                cands = [[a, (a[0], b[1]), b], [a, (b[0], a[1]), b]]
                pts = next((c for c in cands if all(free(q) for q in c)), cands[0])
            for p, q in zip(pts, pts[1:]):
                r.add_wire(p, q, net)
            r.notes.append((a, "bus feed of width %d could not be routed" % width))
        r.commit(pts, net, None)

    queue = []
    for net, t, target, entry in sh.route_req:
        entry = VEC_DIR[(entry[0] * GRID, entry[1] * GRID)] if entry else None
        origin = sh.port_abs.get((t.origin[0].idx, t.origin[1]))
        dist = (abs(origin[0] - target[0]) + abs(origin[1] - target[1])) // GRID if origin else 10 ** 6
        queue.append((dist, len(queue), net, t, target, entry, origin))
    queue.sort(key=lambda q: (q[0], q[1]))

    def fallback(net, t, origin):
        """The router could not place this net: both ends get a tunnel."""
        sh.failed.append((t, origin))
        t.stub = place_tunnel(t.point, t.label, net, t.width, None)
        if origin is not None:
            key = (t.origin[0].idx, t.origin[1])
            dp = sh.sources.get(key)
            if dp is not None and not dp.tunnel:
                dp.tunnel = True
                dp.stub = place_tunnel(origin, dp.label, net, dp.width, key)
        t.mode = "tunnel"

    pos = 0
    while pos < len(queue):
        dist, _, net, t, target, entry, origin = queue[pos]
        pos += 1
        if t.mode == "tunnel":                       # it got its name when it was ripped
            continue
        if origin is None:
            fallback(net, t, None)
            continue
        key = (t.origin[0].idx, t.origin[1])
        starts = set(r.conn[(net, key)]) | {origin}
        entries = (entry,) if entry else ENTRY_ORDER[t.side] + tuple(
            d for d in DIR_STEP if d not in ENTRY_ORDER[t.side])
        pts = None
        for e in entries:                            # a stub that was cut: any free direction
            pts = r.route(net, starts, target, e)
            if pts is not None:
                break
        if pts is not None and (len(pts) - 1) <= r.max_detour * (dist + 2):
            r.commit(pts, net, key, (dist, len(queue), net, t, target, entry, origin))
            stub = [(t.point[0] + (target[0] - t.point[0]) * k // 2, t.point[1] + (target[1] - t.point[1]) * k // 2)
                    for k in range(3)]
            r.conn[(net, key)].update(stub)         # the sink stub is connected from now on
        else:
            fallback(net, t, origin)
    sh.routed = [(req[3], req[6]) for net, origin, pts, req in r.paths if req is not None]
    sh.n_wire = len(sh.routed)
    sh.n_tunnel = sum(1 for g in sh.gen if g.name == "Tunnel")
    sh.drc = r.drc_fixed + r.drc + r.notes
    return sh


def place_probes(sh, circ):
    """The probes of the source stay: every one sits on a short spur of its net.  A wire ending
    on a wire of the same net is a junction for Logisim and for the netlist alike, so the spur
    may leave any point of the net; a place nothing else uses is looked for next to a tunnel
    of the net first, then along its wires."""
    r = getattr(sh, "router", None)
    if r is None or not sh.probes:
        return
    mixed = mixed_clusters(circ)

    def free(q):
        return (q not in sh.live and q not in sh.block and q not in sh.reserve
                and r.node.get(q) is None and not r.h.get(q) and not r.v.get(q))

    def spur(q, order):
        for dx, dy in order:
            q2 = (q[0] + dx * GRID, q[1] + dy * GRID)
            if free(q2):
                return q2
        return None

    for p in sorted(sh.probes, key=lambda p: p.idx):
        sid = (p.port_sigs.get(0) or [None])[0]
        cl = circ.cluster_of_sig.get(sid)
        if cl is None or sid not in cl.sigs:
            continue
        net = (id(cl), cl.sigs.index(sid)) if id(cl) in mixed else id(cl)
        done = False
        for g in sh.gen:                               # next to a tunnel of the net
            if done or g.name != "Tunnel" or g.net != net:
                continue
            if g.facing in ("east", "west"):
                q2 = spur(g.loc, [(0, 1), (0, -1), (-1 if g.facing == "east" else 1, 0)])
            else:
                q2 = spur(g.loc, [(1, 0), (-1, 0), (0, 1 if g.facing == "north" else -1)])
            if q2 is not None:
                _probe(sh, r, p, net, g.loc, q2)
                done = True
        if done:
            continue
        for q in sorted(r.tree.get(net, ())):          # anywhere along its wires
            horiz = bool(r.h.get(q))
            q2 = spur(q, ([(0, 1), (0, -1), (1, 0), (-1, 0)] if horiz else [(1, 0), (-1, 0), (0, 1), (0, -1)]))
            if q2 is not None:
                _probe(sh, r, p, net, q, q2)
                break


def _probe(sh, r, p, net, q, q2):
    """The spur q -> q2 with the probe (a copy of `p`) at its end."""
    dx, dy = (q2[0] - q[0]) // GRID, (q2[1] - q[1]) // GRID     # one grid step
    facing = {(1, 0): "east", (-1, 0): "west", (0, -1): "north", (0, 1): "south"}[(dx, dy)]
    if facing == "east":
        box = (q2[0] - 40, q2[1] - 10, 40, 20)
    elif facing == "west":
        box = (q2[0], q2[1] - 10, 40, 20)
    elif facing == "north":
        box = (q2[0] - 20, q2[1], 40, 20)
    else:
        box = (q2[0] - 20, q2[1] - 20, 40, 20)
    sh.wires.append((q, q2, net))
    sh.fixed.append((q, q2, net, None))
    r.add_wire(q, q2, net)
    sh.live.add(q2)
    sh.block.update(gq for gq in grid_points(box) if gq != q2)
    sh.gen.append(Gen("Probe", q2, facing, {k: v for k, v in p.attrs.items() if k != "facing"}, [q2], net,
                      src=p, bbox=box, label=p.a("label")))
    sh.n_probe = getattr(sh, "n_probe", 0) + 1


# ======================================================================================
# .circ writer, verification
# ======================================================================================

SOURCE_LIB = {"Tunnel": "#wiring", "Splitter": "#wiring", "NoConnect": "#wiring", "Text": "#text",
              "Probe": "#wiring"}


def _lib_key(project, name):
    """Library key the project itself uses for components of this name."""
    for circ in project.circuits:
        for c in circ.comps:
            if c.name == name and c.lib_key is not None:
                return c.lib_key
    want = SOURCE_LIB.get(name, "")
    for el in project.root.findall("lib"):
        if (el.get("desc") or "").lower().startswith(want):
            return el.get("name")
    return None


def _write_comp(ce, lib, name, loc, attrs, facing=None, own=None):
    at = {}
    if lib is not None:
        at["lib"] = lib
    at["loc"] = fmt_loc(loc)
    at["name"] = name
    el = ET.SubElement(ce, "comp", at)
    if facing is not None:                       # the planned orientation replaces the old one
        attrs = {k: v for k, v in attrs.items() if k != "facing"}
    if own is not None:
        for key, val in own:
            ET.SubElement(el, "a", {"name": key, "val": val})
    for key, val in attrs.items():
        ET.SubElement(el, "a", {"name": key, "val": str(val)})
    if facing and facing != default_facing(name):
        ET.SubElement(el, "a", {"name": "facing", "val": facing})
    return el


def write_circ(project, path, style):
    """The re-planned project: every circuit of `project.sheet_list` with its layout."""
    root = ET.Element("project", {"source": project.root.get("source") or "3.8.0", "version": "1.0"})
    out_dir = os.path.dirname(os.path.abspath(path))
    for el in project.root:
        if el.tag != "circuit":
            el = copy.deepcopy(el)
            desc = el.get("desc") or ""
            if el.tag == "lib" and desc.startswith("file#"):   # a library file: from where this
                el.set("desc", "file#" + os.path.relpath(os.path.join(project.base, desc[5:]),
                                                         out_dir).replace("\\", "/"))
            root.append(el)
    text_lib = _lib_key(project, "Text")
    project.out_map = {}
    for circ in project.sheet_list:
        if circ.sheet is None:                     # not re-planned: the circuit goes out as it is
            root.append(copy.deepcopy(circ.elem))
            project.out_map[circ.name] = list(range(len(circ.comps)))
            continue
        sh = circ.sheet
        ce = ET.SubElement(root, "circuit", dict(circ.elem.attrib))
        for a in circ.elem.findall("a"):             # circuit attributes (appearance, ...)
            ce.append(copy.deepcopy(a))
        retained = [c for c in circ.cells if c.new_loc is not None] + [c for c in sh.texts if c.new_loc is not None]
        retained.sort(key=lambda c: c.idx)
        project.out_map[circ.name] = [c.idx for c in retained]
        for c in retained:
            _write_comp(ce, c.lib_key, c.name, c.new_loc, c.attrs, c.new_facing)
        if text_lib is not None:
            own = [("text", sh.title_text), ("font", "SansSerif bold %d" % int(style["text"].get("title_size", 16))),
                   ("halign", "left"), ("valign", "top")]
            _write_comp(ce, text_lib, "Text", sh.title_loc, {}, None, own=own)
        for g in sh.gen:
            if g.name == "Text":
                continue
            lib = g.src.lib_key if g.src is not None else _lib_key(project, g.name)
            _write_comp(ce, lib, g.name, g.loc, g.attrs, g.facing)
        pins = set(sh.port_abs.values())             # every pin of the sheet: wires are cut there
        for g in sh.gen:
            pins.update(g.ports)
        for a, b in repair_wires(sh.wires, pins):     # and wherever another wire ends (Logisim's
            ET.SubElement(ce, "wire", {"from": fmt_loc(a), "to": fmt_loc(b)})   # own repair, written out)
        if appearance_mode(circ, project) == "custom" and circ.appear is not None:
            ap = copy.deepcopy(circ.appear)
            pins = {"%d,%d" % p.loc: p.new_loc for p in circ.input_pins + circ.output_pins}
            for el in ap.iter("circ-port"):
                new = pins.get((el.get("pin") or "").replace(" ", ""))
                if new is not None:
                    el.set("pin", "%d,%d" % new)
            ce.append(ap)
    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    with open(path, "wb") as fh:
        fh.write(ET.tostring(root, encoding="utf-8", xml_declaration=True))
    return path


def _const_sig(c):
    return (c.name, c.a("value"), c.aint("width", 1))


def _atom(c, i, b):
    """Identity of a port bit for the comparison: the port number - except for a part without
    a geometry model, whose ports are inferred and may be numbered differently."""
    if c.kind == "other" and i < len(c.ports):
        p = c.ports[i]
        return (c.idx, "at", p.dx, p.dy, b)
    return (c.idx, i, b)


def _partition(circ, keep):
    """Netlist of the retained components; constants are normalised to one copy per sink
    (the planner draws them that way), tunnels / splitters are transparent."""
    inline = {c.idx for c in circ.comps if _is_inline(c, circ)}
    groups = []
    for sig in circ.sigs:
        atoms, srcs = [], []
        for c, i, b in sig.terms:
            if c.idx in keep and c.name not in ("Tunnel", "Splitter", "NoConnect", "Probe"):
                atoms.append(_atom(c, i, b))
            elif c.idx in inline:
                srcs.append(c)
        if srcs:
            if len(srcs) > 1:
                return None
            for a in atoms:
                groups.append(frozenset([a, ("const", _const_sig(srcs[0]), a)]))
        elif len(atoms) > 1:
            groups.append(frozenset(atoms))
    return Counter(groups)


def wire_drc(circ):
    """Geometry check of the wiring of a circuit: different nets may only cross."""
    point_net = {}
    for net in circ.nets:
        for pt in net.points:
            point_net[pt] = net.id
    axes = defaultdict(set)                 # (net, point) -> axes of wires through it
    ends = set()
    for a, b in circ.wires:
        net = point_net.get(a)
        if net is None:
            continue
        dx = 1 if b[0] > a[0] else (-1 if b[0] < a[0] else 0)
        dy = 1 if b[1] > a[1] else (-1 if b[1] < a[1] else 0)
        n = (abs(b[0] - a[0]) + abs(b[1] - a[1])) // GRID
        ends.add((net, a))
        ends.add((net, b))
        for i in range(n + 1):
            axes[(net, (a[0] + dx * GRID * i, a[1] + dy * GRID * i))].add("H" if dy == 0 else "V")
    by_point = defaultdict(dict)
    for (net, pt), ax in axes.items():
        by_point[pt][net] = ax
    issues = []
    for pt, nets in by_point.items():
        if len(nets) < 2:
            continue
        nodes = [n for n, ax in nets.items() if len(ax) == 2 or (n, pt) in ends]
        if nodes:
            issues.append((pt, "nets %s touch at a wire end" % ", ".join(str(n) for n in nets)))
        elif len(set(next(iter(ax)) for ax in nets.values())) < len(nets):
            issues.append((pt, "nets %s overlap" % ", ".join(str(n) for n in nets)))
    return issues


def verify_output(project, path):
    """Re-read the written project and prove that its netlist equals the source netlist."""
    out = Project(path)                          # its library paths are relative to its own place
    out.style = project.style
    classify(out)
    for circ in out.circuits:
        build_netlist(circ, out, Health())
    for circ in hierarchy_order(out):
        analyse_circuit(circ, out)
        name_circuit(circ, out)
    result = {"ok": True, "circuits": 0, "mismatched": [], "drc": [], "atoms": 0}
    for circ in project.sheet_list:
        oc = out.by_name.get(circ.name)
        if oc is None:
            result["mismatched"].append((circ.name, "circuit missing in the output"))
            result["ok"] = False
            continue
        orig = project.out_map.get(circ.name, [])
        keep_in = set(orig)
        keep_out = {j: i for j, i in enumerate(orig)}
        pin = _partition(circ, keep_in)
        pout = _partition_mapped(oc, keep_out, circ, project, out)
        if pin != pout:
            result["mismatched"].append((circ.name, _diff(pin, pout)))
            result["ok"] = False
        result["circuits"] += 1
        result["atoms"] += sum(len(g) for g in pin)
        for pt, text in wire_drc(oc):
            result["drc"].append((circ.name, pt, text))
    return result


def _pin_key(pin, ref):
    """Identity of a pin inside its circuit: label, direction and - among equals - its number."""
    same = [p for p in ref.input_pins + ref.output_pins
            if (p.label, p.abool("output")) == (pin.label, pin.abool("output"))]
    return (pin.label, pin.abool("output"), same.index(pin))


def _port_map(c_in, c_out, ref_in, ref_out):
    """Output port number -> source port number of a sub-circuit instance.  Both models number the
    ports by position, which a turn of the instance changes; the appearance port names the pin.
    None when the pins behind the ports are not the same (then the numbers are compared as is)."""
    if not c_in.pins or len(c_in.pins) != len(c_out.pins) or c_in.app is None or c_out.app is None:
        return None
    pos_in, pos_out = {}, {}
    for pos, app in ((pos_in, c_in.app), (pos_out, c_out.app)):
        for dx, dy, pin in app.ports:
            pos.setdefault(id(pin), (dx, dy))
    want = {}
    for j, pin in enumerate(c_in.pins):
        want.setdefault(pos_in.get(id(pin)), j)
    res = {}
    for i, pin in enumerate(c_out.pins):
        j = want.get(pos_out.get(id(pin)))
        if j is None or _pin_key(c_in.pins[j], ref_in) != _pin_key(pin, ref_out):
            return None
        res[i] = j
    return res


def _port_maps(circ, idxmap, source, proj_in, proj_out):
    """The port maps of every sub-circuit instance of an output circuit."""
    maps = {}
    src = {c.idx: c for c in source.comps}
    for c in circ.comps:
        if c.kind == "block" and c.idx in idxmap and idxmap[c.idx] in src:
            cin = src[idxmap[c.idx]]
            try:
                m = _port_map(cin, c, proj_in.block_ref(cin)[1], proj_out.block_ref(c)[1])
            except (AttributeError, ValueError):
                m = None
            if m is not None:
                maps[c.idx] = m
    return maps


def _partition_mapped(circ, idxmap, source=None, proj_in=None, proj_out=None):
    """_partition() for the output circuit, with its component indices mapped back."""
    inline = {c.idx for c in circ.comps if _is_inline(c, circ)}
    pmaps = _port_maps(circ, idxmap, source, proj_in, proj_out) if source is not None else {}
    groups = []
    for sig in circ.sigs:
        atoms, srcs = [], []
        for c, i, b in sig.terms:
            if c.idx in idxmap and c.name not in ("Tunnel", "Splitter", "NoConnect", "Probe"):
                key = idxmap[c.idx]
                if c.kind == "other" and i < len(c.ports):      # numbered as in the source
                    p = c.ports[i]
                    atoms.append((key, "at", p.dx, p.dy, b))
                else:
                    atoms.append((key, pmaps[c.idx].get(i, i) if c.idx in pmaps else i, b))
            elif c.idx in inline:
                srcs.append(c)
        if srcs:
            if len(srcs) > 1:
                return None
            for a in atoms:
                groups.append(frozenset([a, ("const", _const_sig(srcs[0]), a)]))
        elif len(atoms) > 1:
            groups.append(frozenset(atoms))
    return Counter(groups)


def _diff(a, b):
    if a is None or b is None:
        return "a net mixes several constants"
    gone = a - b
    extra = b - a
    text = []
    for g in list(gone)[:3]:
        text.append("lost %s" % sorted(g, key=str))
    for g in list(extra)[:3]:
        text.append("added %s" % sorted(g, key=str))
    return "; ".join(text) or "identical"


# ======================================================================================
# Pictures: a drawing surface, symbols
# ======================================================================================
#
# Everything is drawn in Logisim units through a small canvas that has a Pillow (PNG) and an
# SVG backend, so both pictures come out of the same code.  The symbols follow the Logisim
# shapes (the gates are the "shaped" painter of logisim-evolution, the boxes carry their port
# names); the sheet around them - frame, title block, level headers - is PlanAhead's.

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:                  # the pictures are optional: .circ and .v go without them
    Image = ImageDraw = ImageFont = None

FONT_DIRS = [os.path.join(os.environ.get("WINDIR") or r"C:\Windows", "Fonts"),
             "/usr/share/fonts/truetype/msttcorefonts", "/usr/share/fonts/truetype/dejavu",
             "/usr/share/fonts/truetype/liberation", "/usr/share/fonts/truetype/noto",
             "/usr/share/fonts/TTF", "/Library/Fonts", "/System/Library/Fonts/Supplemental"]
FONT_FILES = {
    False: ["arial.ttf", "Arial.ttf", "Helvetica.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf",
            "NotoSans-Regular.ttf", "OpenSans-Regular.ttf", "FreeSans.ttf", "Verdana.ttf"],
    True: ["arialbd.ttf", "Arial-Bold.ttf", "Helvetica-Bold.ttf", "LiberationSans-Bold.ttf",
           "DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf", "OpenSans-Bold.ttf", "FreeSansBold.ttf",
           "Verdana-Bold.ttf"],
}
SVG_FONT = "Arial, Helvetica, 'Liberation Sans', sans-serif"
TITLE_HEIGHT = 96                    # the title block under every sheet
PAGE_PAD = 6                         # white margin around the outer frame


def safe_name(text):
    """A circuit name as a file name."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("._") or "sheet"


class FontBook:
    """Whatever sans-serif font the machine has, by size in pixels."""

    def __init__(self):
        self.cache = {}
        self.files = {}
        for bold in (False, True):
            for name in FONT_FILES[bold]:
                for folder in FONT_DIRS:
                    path = os.path.join(folder, name)
                    if os.path.isfile(path):
                        self.files[bold] = path
                        break
                if bold in self.files:
                    break

    def get(self, px, bold=False):
        px = max(6, int(round(px)))
        key = (px, bold)
        if key not in self.cache:
            path = self.files.get(bold) or self.files.get(False)
            try:
                font = ImageFont.truetype(path, px) if path else None
            except (OSError, ValueError):
                font = None
            if font is None:
                try:
                    font = ImageFont.load_default(size=px)
                except TypeError:       # older Pillow
                    font = ImageFont.load_default()
            self.cache[key] = font
        return self.cache[key]

    def width(self, text, px, bold=False):
        if ImageFont is None:             # no Pillow: the rough estimate the planner uses too
            return len(text) * px * 0.56
        return self.get(px, bold).getlength(text)


def quad(p0, p1, p2, n=10):
    """Points of the quadratic curve p0 -> p2 with control p1 (p0 left out)."""
    out = []
    for i in range(1, n + 1):
        t = i / float(n)
        a, b, c = (1 - t) * (1 - t), 2 * t * (1 - t), t * t
        out.append((a * p0[0] + b * p1[0] + c * p2[0], a * p0[1] + b * p1[1] + c * p2[1]))
    return out


def arc(cx, cy, r, a0, a1, n=14):
    """Points of an arc (degrees, screen coordinates: y down)."""
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / float(n))),
             cy - r * math.sin(math.radians(a0 + (a1 - a0) * i / float(n)))) for i in range(n + 1)]


def row_hits(pts, y):
    """x values where a polyline crosses the horizontal line y."""
    out = []
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if (y1 - y) * (y2 - y) <= 0 and y1 != y2:
            out.append(x1 + (x2 - x1) * (y - y1) / float(y2 - y1))
    return out


def svg_path_points(d):
    """Corner points of an SVG path (the curves by their end points)."""
    pts = []
    toks = re.findall(r"[MmLlHhVvQqCcSsTtZz]|-?\d+\.?\d*(?:[eE]-?\d+)?", d or "")
    x = y = 0.0
    i = 0
    cmd = None
    try:
        while i < len(toks):
            t = toks[i]
            if t[:1].isalpha():
                cmd = t
                i += 1
                if cmd in "Zz":
                    continue
            elif cmd is None:
                break
            elif cmd in "Mm":                        # a second pair after a move is a line
                cmd = "l" if cmd.islower() else "L"
            rel = cmd.islower()
            up = cmd.upper()
            count = {"M": 2, "L": 2, "H": 1, "V": 1}.get(up, 4 if up in "QT" else 6)
            vals = [float(v) for v in toks[i:i + count]]
            if len(vals) < count:
                break
            if up in ("M", "L"):
                x, y = (x + vals[0], y + vals[1]) if rel else (vals[0], vals[1])
            elif up == "H":
                x = x + vals[0] if rel else vals[0]
            elif up == "V":
                y = y + vals[0] if rel else vals[0]
            else:
                x, y = (x + vals[-2], y + vals[-1]) if rel else (vals[-2], vals[-1])
            pts.append((x, y))
            i += count
    except ValueError:
        pass
    return pts


# ======================================================================================
# Canvases
# ======================================================================================

class PngCanvas:
    """A raster canvas in sheet units: `scale` pixels per unit, drawn `supersample` times
    larger and reduced when saved (that is the anti-aliasing)."""

    def __init__(self, width, height, scale, supersample=1, background="#ffffff"):
        self.k = scale * supersample
        self.ss = supersample
        self.img = Image.new("RGB", (int(math.ceil(width * self.k)), int(math.ceil(height * self.k))),
                             background)
        self.draw = ImageDraw.Draw(self.img)
        self.fonts = FontBook()

    def _w(self, width):
        return max(1, int(round(width * self.k)))

    def line(self, pts, color, width=1.0):
        self.draw.line([(x * self.k, y * self.k) for x, y in pts], fill=color, width=self._w(width),
                       joint="curve")

    def polygon(self, pts, fill=None, outline=None, width=1.0):
        p = [(x * self.k, y * self.k) for x, y in pts]
        if fill:
            self.draw.polygon(p, fill=fill)
        if outline:
            self.draw.line(p + [p[0]], fill=outline, width=self._w(width), joint="curve")

    def rect(self, box, fill=None, outline=None, width=1.0):
        x, y, w, h = box
        self.polygon([(x, y), (x + w, y), (x + w, y + h), (x, y + h)], fill, outline, width)

    def rrect(self, box, radius, fill=None, outline=None, width=1.0):
        x, y, w, h = box
        r = [x * self.k, y * self.k, (x + w) * self.k, (y + h) * self.k]
        if fill:
            self.draw.rounded_rectangle(r, radius * self.k, fill=fill)
        if outline:
            self.draw.rounded_rectangle(r, radius * self.k, outline=outline, width=self._w(width))

    def ellipse(self, box, fill=None, outline=None, width=1.0):
        x, y, w, h = box
        r = [x * self.k, y * self.k, (x + w) * self.k, (y + h) * self.k]
        if fill:
            self.draw.ellipse(r, fill=fill)
        if outline:
            self.draw.ellipse(r, outline=outline, width=self._w(width))

    def text(self, x, y, text, size, color, anchor="ls", bold=False):
        self.draw.text((x * self.k, y * self.k), text, fill=color, font=self.fonts.get(size * self.k, bold),
                       anchor=anchor)

    def text_width(self, text, size, bold=False):
        return self.fonts.width(text, size * self.k, bold) / self.k

    def finish(self, path, crop=None):
        """Reduce to the final size and save; `crop` (x0, y0, x1, y1 in canvas units) first
        cuts the picture down to the page."""
        img = self.img
        if crop:
            img = img.crop((int(crop[0] * self.k), int(crop[1] * self.k),
                            int(crop[2] * self.k), int(crop[3] * self.k)))
        if self.ss > 1:
            img = img.resize((max(1, img.width // self.ss), max(1, img.height // self.ss)), Image.LANCZOS)
        img.save(path, "PNG")
        return img.size


class SvgCanvas:
    """The same drawing calls, as text."""

    def __init__(self, width, height, scale=1.0, background="#ffffff"):
        self.w, self.h, self.scale = width, height, scale
        self.background = background
        self.parts, self.defs = [], []
        self.fonts = FontBook()
        self.n_clip = 0

    @staticmethod
    def _pts(pts):
        return " ".join("%.1f,%.1f" % (x, y) for x, y in pts)

    def line(self, pts, color, width=1.0):
        self.parts.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="%.2f" '
                          'stroke-linecap="round" stroke-linejoin="round"/>' % (self._pts(pts), color, width))

    def polygon(self, pts, fill=None, outline=None, width=1.0):
        self.parts.append('<polygon points="%s" fill="%s" stroke="%s" stroke-width="%.2f" '
                          'stroke-linejoin="round"/>' % (self._pts(pts), fill or "none", outline or "none",
                                                         width if outline else 0))

    def rect(self, box, fill=None, outline=None, width=1.0):
        x, y, w, h = box
        self.parts.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="%s" stroke="%s" '
                          'stroke-width="%.2f"/>' % (x, y, w, h, fill or "none", outline or "none",
                                                     width if outline else 0))

    def rrect(self, box, radius, fill=None, outline=None, width=1.0):
        x, y, w, h = box
        self.parts.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="%.1f" fill="%s" stroke="%s" '
                          'stroke-width="%.2f"/>' % (x, y, w, h, radius, fill or "none", outline or "none",
                                                     width if outline else 0))

    def ellipse(self, box, fill=None, outline=None, width=1.0):
        x, y, w, h = box
        self.parts.append('<ellipse cx="%.1f" cy="%.1f" rx="%.1f" ry="%.1f" fill="%s" stroke="%s" '
                          'stroke-width="%.2f"/>' % (x + w / 2.0, y + h / 2.0, w / 2.0, h / 2.0,
                                                     fill or "none", outline or "none", width if outline else 0))

    def text(self, x, y, text, size, color, anchor="ls", bold=False):
        align = {"l": "start", "m": "middle", "r": "end"}[anchor[0]]
        base = {"s": 0.0, "m": 0.36, "a": 0.84, "t": 0.84, "b": -0.22}[anchor[1]]
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.parts.append('<text x="%.1f" y="%.1f" font-family="%s" font-size="%.1f" font-weight="%s" '
                          'fill="%s" text-anchor="%s">%s</text>' % (
                              x, y + base * size, SVG_FONT, size, "bold" if bold else "normal", color,
                              align, text))

    def text_width(self, text, size, bold=False):
        return self.fonts.width(text, size, bold)

    def begin_clip(self, box):
        """Everything up to end_clip() stays inside the rectangle (canvas units)."""
        x, y, w, h = box
        self.n_clip += 1
        self.defs.append('<clipPath id="clip%d"><rect x="%.1f" y="%.1f" width="%.1f" height="%.1f"/></clipPath>'
                         % (self.n_clip, x, y, w, h))
        self.parts.append('<g clip-path="url(#clip%d)">' % self.n_clip)

    def end_clip(self):
        self.parts.append("</g>")

    def finish(self, path, crop=None):
        w, h = (crop[2] - crop[0], crop[3] - crop[1]) if crop else (self.w, self.h)
        head = ('<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" '
                'width="%d" height="%d" viewBox="%.1f %.1f %.1f %.1f">\n' % (
                    w * self.scale, h * self.scale, crop[0] if crop else 0, crop[1] if crop else 0, w, h))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(head)
            fh.write("<defs>%s</defs>\n<rect x=\"%.1f\" y=\"%.1f\" width=\"%.1f\" height=\"%.1f\" fill=\"%s\"/>\n"
                     % ("".join(self.defs), crop[0] if crop else 0, crop[1] if crop else 0, w, h, self.background))
            fh.write("\n".join(self.parts))
            fh.write("\n</svg>\n")
        return (w, h)


class View:
    """The sheet seen through one page: sheet units, shifted by (dx, dy); `clip` (sheet units)
    lets the drawing skip what the page cannot show."""

    def __init__(self, cv, dx, dy, clip=None):
        self.cv, self.dx, self.dy, self.clip = cv, dx, dy, clip

    def visible(self, x0, y0, x1, y1):
        c = self.clip
        return c is None or not (x1 < c[0] or x0 > c[2] or y1 < c[1] or y0 > c[3])

    def _t(self, pts):
        return [(x + self.dx, y + self.dy) for x, y in pts]

    def line(self, pts, color, width=1.0):
        self.cv.line(self._t(pts), color, width)

    def polygon(self, pts, fill=None, outline=None, width=1.0):
        self.cv.polygon(self._t(pts), fill, outline, width)

    def rect(self, box, fill=None, outline=None, width=1.0):
        self.cv.rect((box[0] + self.dx, box[1] + self.dy, box[2], box[3]), fill, outline, width)

    def ellipse(self, box, fill=None, outline=None, width=1.0):
        self.cv.ellipse((box[0] + self.dx, box[1] + self.dy, box[2], box[3]), fill, outline, width)

    def rrect(self, box, radius, fill=None, outline=None, width=1.0):
        self.cv.rrect((box[0] + self.dx, box[1] + self.dy, box[2], box[3]), radius, fill, outline, width)

    def text(self, x, y, text, size, color, anchor="ls", bold=False):
        self.cv.text(x + self.dx, y + self.dy, text, size, color, anchor, bold)

    def text_width(self, text, size, bold=False):
        return self.cv.text_width(text, size, bold)


# ======================================================================================
# Symbols
# ======================================================================================

BOX_TITLES = {"D Flip-Flop": "DFF", "T Flip-Flop": "TFF", "J-K Flip-Flop": "JKFF", "S-R Flip-Flop": "SRFF",
              "Register": "REG", "Counter": "CTR", "Shift Register": "SR", "Random": "RND", "RAM": "RAM",
              "ROM": "ROM", "Multiplexer": "MUX", "Demultiplexer": "DEMUX", "Decoder": "DEC",
              "Priority Encoder": "PE", "BitSelector": "SEL", "Adder": "ADD", "Subtractor": "SUB",
              "Comparator": "CMP", "Multiplier": "MUL", "Divider": "DIV", "Negator": "NEG", "Shifter": "SH",
              "BitAdder": "BADD", "BitFinder": "BFIND", "Clock": "CLK", "LED": "LED", "Button": "BTN",
              "Hex Digit Display": "HEX", "7-Segment Display": "7SEG", "DotMatrix": "DOT",
              "Pull Resistor": "PULL",
              "Transistor": "NMOS", "Transmission Gate": "TG", "Bit Extender": "EXT", "Buffer": "BUF"}
ACTIVE_LOW = ("nQ", "CLR", "PRE", "OE", "CS")          # drawn with a bubble inside the box
CLOCK_NAMES = ("CLK", "CK")


def or_body(size, height):
    """The OR-shaped gate body of logisim-evolution (PainterShaped), the output tip at
    (0, 0): (fill polygon, outline strokes, the back as polylines)."""
    if size < 40:
        top, shield, bottom, half = (quad((0, 0), (-10, -15), (-30, -15)), quad((-30, -15), (-22, 0), (-30, 15)),
                                     quad((-30, 15), (-10, 15), (0, 0)), 15)
    elif size < 60:
        top, shield, bottom, half = (quad((0, 0), (-20, -25), (-50, -25)), quad((-50, -25), (-37, 0), (-50, 25)),
                                     quad((-50, 25), (-20, 25), (0, 0)), 25)
    else:
        top, shield, bottom, half = (quad((0, 0), (-25, -35), (-70, -35)), quad((-70, -35), (-50, 0), (-70, 35)),
                                     quad((-70, 35), (-25, 35), (0, 0)), 35)
    hh = half
    back = [shield]
    if height > size:                                # wings: the back grows, the front stays
        hh = height // 2
        dx = min(20, (hh - half) // 4)
        wing_top = quad((-size, -hh), (-size + dx, -(half + hh) // 2), (-size, -half))
        wing_bot = quad((-size, half), (-size + dx, (half + hh) // 2), (-size, hh))
        back = [wing_top + shield + wing_bot]
    poly = [(0, 0)] + top + [(-size, -hh), (-size, hh)] + bottom
    return poly, [top + shield + bottom], back


def or_back_x(back, y):
    """x of the back of an OR body at row y."""
    xs = [x for line in back for x in row_hits(line, y)]
    return min(xs) if xs else None


class SymbolPainter:
    """Draws the cells of a sheet in Logisim's shapes, facing east; the look is in `style`."""

    def __init__(self, v, sh, style, project):
        self.v, self.sh, self.project = v, sh, project
        self.sym = style["symbols"]
        self.col = style["colors"]
        self.stroke = self.sym.get("stroke", "#000000")
        self.sw = float(self.sym.get("stroke_width", 2))
        self.fill = self.sym.get("fill", "#fffbe6")
        self.small = int(style["text"].get("small", 10))
        self.label_px = int(self.sym.get("label_font", 11))
        self.names = bool(self.sym.get("instance_names", True))
        self.marks = []                      # texts drawn around the cells
        self.near = defaultdict(list)        # wires and generated items, by 100 px square
        for g in self.sh.gen:
            if g.bbox:
                self.index(g.bbox)
        for a, b, _ in self.sh.wires:
            self.index((min(a[0], b[0]), min(a[1], b[1]), max(1, abs(a[0] - b[0])), max(1, abs(a[1] - b[1]))))
        for x0, x1, y, text, _ in wire_labels(self.sh):      # the names over the routed wires
            self.marks.append(self.text_rect(text, (x0 + x1) / 2.0, y - 2, self.small, "ms"))

    # -- helpers ------------------------------------------------------------------------
    def bubble(self, cx, cy, r=5):
        self.v.ellipse((cx - r, cy - r, 2 * r, 2 * r), fill="#ffffff", outline=self.stroke, width=self.sw)

    def cell_box(self, c):
        """Absolute (bbox, location) of a cell."""
        bx, by, bw, bh = self.sh.geom[c.idx][1]
        lx, ly = c.new_loc
        return (lx + bx, ly + by, bw, bh), (lx, ly)

    def text_rect(self, text, x, y, size, anchor):
        """Box a text occupies (the anchors of the canvases)."""
        w = self.v.text_width(text, size)
        x0 = x - w if anchor[0] == "r" else (x - w / 2.0 if anchor[0] == "m" else x)
        if anchor[1] == "t":
            y0 = y
        elif anchor[1] == "b":
            y0 = y - size
        elif anchor[1] == "m":
            y0 = y - size / 2.0
        else:
            y0 = y - size * 0.8
        return (x0, y0, w, size)

    @staticmethod
    def overlaps(a, b, pad=0):
        """Whether box `a` (grown by `pad`) meets box `b`."""
        return (a[0] - pad < b[0] + b[2] and b[0] < a[0] + a[2] + pad
                and a[1] - pad < b[1] + b[3] and b[1] < a[1] + a[3] + pad)

    def index(self, b):
        """File a box under the 100 px squares it touches."""
        for i in range(b[0] // 100, (b[0] + b[2]) // 100 + 1):
            for j in range(b[1] // 100, (b[1] + b[3]) // 100 + 1):
                self.near[(i, j)].append(b)

    def obstacles(self, box):
        """Boxes of the wires and of the generated items (tunnels, constants, splitters) around
        a cell, and of the texts drawn so far (port names, net names over the wires)."""
        bx, by, bw, bh = box
        out = list(self.marks)
        for i in range((bx - 60) // 100, (bx + bw + 60) // 100 + 1):
            for j in range((by - 60) // 100, (by + bh + 60) // 100 + 1):
                out.extend(self.near.get((i, j), ()))
        return out

    def beside(self, name, x, y, x0, x1, va):
        """The name of a top / bottom port next to the stub that leaves it (within x0..x1, its
        bottom / top edge at y), where no text lies yet; over the stub when nothing fits."""
        for sx, anchor in ((x + 4, "l" + va), (x - 4, "r" + va), (x, "m" + va)):
            rect = self.text_rect(name, sx, y, self.small, anchor)
            if (rect[0] >= x0 - 2 and rect[0] + rect[2] <= x1 + 2
                    and not any(self.overlaps(rect, b) for b in self.marks)):
                break
        self.marks.append(rect)
        self.v.text(sx, y, name, self.small, self.col.get("label", "#006000"), anchor)

    def port_name(self, box, ports, i, lx, ly):
        """Name of port i inside a box, next to the port."""
        p = ports[i]
        name = p.name or ""
        if not name or (name.startswith("P") and name[1:].isdigit()):
            return
        bx, by, bw, bh = box
        v = self.v
        px, py = lx + p.dx, ly + p.dy
        col = self.col.get("label", "#006000")
        if p.dir in SINK_DIRS and px <= bx + 12:                 # left side
            if name in ACTIVE_LOW:
                self.bubble(bx + 4, py, 3)
            elif name in CLOCK_NAMES:
                v.polygon([(bx + 1, py - 4), (bx + 7, py), (bx + 1, py + 4)], outline=self.stroke, width=1)
            v.text(bx + 9, py, name, self.small, col, "lm")
        elif p.dir == PORT_OUT and px >= bx + bw - 12:           # right side
            if name in ACTIVE_LOW:
                self.bubble(bx + bw - 4, py, 3)
                v.text(bx + bw - 9, py, name, self.small, col, "rm")
            else:
                v.text(bx + bw - 4, py, name, self.small, col, "rm")
        elif py <= by + 12:                                     # top: beside the stub
            self.beside(name, px, by - 1, bx, bx + bw, "b")
        elif py >= by + bh - 12:                                # bottom: beside the stub
            self.beside(name, px, by + bh + 1, bx, bx + bw, "t")
        else:
            v.text(px + 5, py - 3, name, self.small, col, "ls")

    def title(self, box, text, color=None):
        if not text:
            return
        bx, by, bw, bh = box
        size = min(self.label_px, max(8, bh // 3))
        self.v.text(bx + bw / 2.0, by + 3, text, size, color or self.col.get("state", "#1a1a7a"), "mt", True)

    def cell_text(self, c, box):
        """Instance name above a cell, its label below - or in another corner when the tunnels,
        constants and splitters at its pins (or a text already drawn) claim the place."""
        if not self.names and not c.label:
            return
        bx, by, bw, bh = box
        busy = self.obstacles(box)
        top, bottom = by - 2, by + bh + self.label_px + 1
        far = self.label_px + 3                   # a second row of places, further out
        corners = ((bx - 3, top, "rs"), (bx + bw + 3, top, "ls"), (bx - 3, bottom, "rs"), (bx + bw + 3, bottom, "ls"),
                   (bx - 3, top - far, "rs"), (bx + bw + 3, top - far, "ls"),
                   (bx - 3, bottom + far, "rs"), (bx + bw + 3, bottom + far, "ls"),
                   (bx - 3, by + bh / 2.0, "rm"), (bx + bw + 3, by + bh / 2.0, "lm"))
        for text, color, spots in ((c.iname if self.names else None, self.col.get("instance", "#555555"),
                                    corners), (c.label, self.col.get("label", "#006000"), corners[2:] + corners[:2])):
            if not text:
                continue
            rect = None
            for x, y, anchor in spots:
                rect = self.text_rect(text, x, y, self.label_px, anchor)
                if not any(self.overlaps(rect, b, 4) for b in busy):
                    break
            else:
                x, y, anchor = spots[0]
                rect = self.text_rect(text, x, y, self.label_px, anchor)
            busy.append(rect)
            self.marks.append(rect)
            self.v.text(x, y, text, self.label_px, color, anchor)

    # -- gates ---------------------------------------------------------------------------
    def gate(self, c):
        v, sh = self.v, self.sh
        ports, bb = sh.geom[c.idx]
        box, (lx, ly) = self.cell_box(c)
        name = c.name
        stroke, sw, fill = self.stroke, self.sw, self.fill

        def T(pts):
            return [(lx + x, ly + y) for x, y in pts]

        if name in ("NOT Gate", "Buffer"):
            narrow = c.a("size", "30") == "20"
            if name == "Buffer":
                tri, r = [(0, 0), (-20, -10), (-20, 10)], 0
            elif narrow:
                tri, r = [(-6, 0), (-19, -6), (-19, 6)], 3
            else:
                tri, r = [(-10, 0), (-29, -7), (-29, 7)], 4.5
            v.polygon(T(tri), fill=fill, outline=stroke, width=sw)
            if r:
                self.bubble(lx - r, ly, r)
            if c.abool("negate0"):
                self.bubble(lx + ports[1].dx + 5, ly + ports[1].dy)
            return self.cell_text(c, box)
        if name in ("Controlled Buffer", "Controlled Inverter"):
            d = 10 if name == "Controlled Inverter" and c.a("size", "30") != "20" else 0
            v.polygon(T([(-20 - d, -10), (-20 - d, 10), (-d, 0)]), fill=fill, outline=stroke, width=sw)
            if d:
                self.bubble(lx - 5, ly, 5)
            en = ports[2]                              # the control reaches the triangle
            v.line([(lx + en.dx, ly + en.dy), (lx + en.dx, ly + (4 if en.dy > 0 else -4))], stroke, sw)
            return self.cell_text(c, box)
        fn = GATE_FUNCS.get(name)
        if fn is None:                                 # not a shaped gate: a box
            return self.box(c, BOX_TITLES.get(name, name))
        size = c.aint("size", 50)
        n = max(2, c.aint("inputs", 5))
        neg_out = 10 if fn in ("nand", "nor", "xnor") else 0
        bonus = 10 if fn in ("xor", "xnor") else 0
        h = max(10 * (n + 1 if n % 2 == 0 else n), size)
        ox, oy = lx, ly                                # the output tip
        if fn in ("and", "nand"):
            half, r = h // 2, size // 2
            cx = ox - neg_out - r                      # centre of the round front
            x0 = cx - r                                # the flat side
            poly = [(x0, oy - half), (cx, oy - half)]
            poly += [(x, oy + y) for x, y in arc(cx, 0, r, 90, -90)]
            poly += [(x0, oy + half)]
            v.polygon(poly, fill=fill, outline=stroke, width=sw)
            back = None
        else:
            poly, strokes, back = or_body(size - bonus, h)
            tip = ox - neg_out
            v.polygon([(tip + x, oy + y) for x, y in poly], fill=fill)
            for line in strokes:
                v.line([(tip + x, oy + y) for x, y in line], stroke, sw)
            if bonus:                                  # XOR / XNOR: the back once more, 10 px behind
                for line in back:
                    v.line([(tip + x - 10, oy + y) for x, y in line], stroke, sw)
        if neg_out:
            self.bubble(ox - 5, oy, 5)
        for i in range(n):
            p = ports[i + 1]
            px, py = lx + p.dx, ly + p.dy
            neg = c.abool("negate%d" % i)
            if back is not None:                       # OR shapes: the input meets the curved back
                xb = or_back_x(back, py - oy)
                if xb is not None:
                    start, end = px + (10 if neg else 0), ox - neg_out + xb
                    if start < end:
                        v.line([(start, py), (end, py)], stroke, sw)
            if neg:
                self.bubble(px + 5, py)
        self.cell_text(c, box)

    # -- boxes ---------------------------------------------------------------------------
    def box(self, c, title=None, fill=None, shape="rect"):
        """A rectangular symbol: title on top, the port names inside."""
        box, (lx, ly) = self.cell_box(c)
        bx, by, bw, bh = box
        v = self.v
        if fill is None:
            if c.kind == "memory":
                fill = self.sym.get("memory_fill", "#e8f0ff")
            elif c.kind == "block":
                fill = self.sym.get("block_fill", "#f4f4f4")
            else:
                fill = self.fill
        k = min(10, bh // 4)
        if shape == "mux":                             # wide at the inputs, narrow at the output
            v.polygon([(bx, by), (bx + bw, by + k), (bx + bw, by + bh - k), (bx, by + bh)], fill, self.stroke, self.sw)
        elif shape == "demux":
            v.polygon([(bx + bw, by), (bx, by + k), (bx, by + bh - k), (bx + bw, by + bh)], fill, self.stroke, self.sw)
        else:
            v.rect(box, fill=fill, outline=self.stroke, width=self.sw)
        ports = self.sh.geom[c.idx][0]
        if c.kind == "plexer":                         # Logisim's plexers carry no port names
            if bh >= 50:
                self.title(box, title or c.name)
            for i in range(len(ports)):
                if (ports[i].name or "").upper().startswith(("SEL", "EN")):
                    self.port_name(box, ports, i, lx, ly)
        else:
            self.title(box, title or c.name)
            for i in range(len(ports)):
                self.port_name(box, ports, i, lx, ly)
        self.cell_text(c, box)

    def block(self, c):
        """A sub-circuit instance: its custom appearance when it has one, else a box."""
        owner, ref = self.project.block_ref(c)
        if ref is None:
            return self.box(c, c.sub)
        app = c.app or circuit_appearance(ref, owner)
        if not (app.custom and app.shapes):
            return self.box(c, ref.sheet_label)
        box, (lx, ly) = self.cell_box(c)
        ax, ay = app.anchor

        def T(p):
            dx, dy = rotate_point(p[0] - ax, p[1] - ay, "east", app.facing)
            return lx + dx, ly + dy

        for tag, at, text in app.shapes:
            self.shape(tag, at, text, T)
        self.cell_text(c, box)

    def shape(self, tag, at, text, T):
        """One shape of a custom appearance (Logisim's SVG subset), through `T`."""
        v = self.v
        fill, stroke = at.get("fill"), at.get("stroke")
        width = float(at.get("stroke-width") or 1)
        try:
            if tag == "rect":
                x, y, w, h = (float(at["x"]), float(at["y"]), float(at["width"]), float(at["height"]))
                p = T((x, y))
                v.rect((p[0], p[1], w, h), None if fill in (None, "none") else fill,
                       None if stroke in (None, "none") else stroke, width)
            elif tag in ("ellipse", "circle"):
                cx, cy = float(at.get("cx", 0)), float(at.get("cy", 0))
                rx = float(at.get("rx", at.get("r", 0)))
                ry = float(at.get("ry", at.get("r", 0)))
                p = T((cx - rx, cy - ry))
                v.ellipse((p[0], p[1], 2 * rx, 2 * ry), None if fill in (None, "none") else fill,
                          None if stroke in (None, "none") else stroke, width)
            elif tag == "line":
                v.line([T((float(at["x1"]), float(at["y1"]))), T((float(at["x2"]), float(at["y2"])))],
                       stroke or "#000000", width)
            elif tag in ("polyline", "polygon"):
                vals = [float(x) for x in re.split(r"[ ,]+", (at.get("points") or "").strip()) if x]
                pts = [T(p) for p in zip(vals[0::2], vals[1::2])]
                if tag == "polygon":
                    v.polygon(pts, None if fill in (None, "none") else fill, stroke or "#000000", width)
                else:
                    v.line(pts, stroke or "#000000", width)
            elif tag == "path" and at.get("d"):
                pts = [T(p) for p in svg_path_points(at["d"])]
                if pts:
                    if "z" in at["d"].lower():
                        v.polygon(pts, None if fill in (None, "none") else fill, stroke or "#000000", width)
                    else:
                        v.line(pts, stroke or "#000000", width)
            elif tag == "text":
                p = T((float(at.get("x", 0)), float(at.get("y", 0))))
                anchor = {"start": "ls", "middle": "ms", "end": "rs"}.get(at.get("text-anchor"), "ls")
                v.text(p[0], p[1], text, float(at.get("font-size") or 12), fill or stroke or "#000000", anchor)
        except (KeyError, ValueError):
            pass

    # -- sources --------------------------------------------------------------------------
    def source(self, c):
        """A Clock / Constant / Power / Ground that is a cell of a level."""
        box, (lx, ly) = self.cell_box(c)
        bx, by, bw, bh = box
        v = self.v
        name = c.name
        if name == "Clock":
            v.rect(box, fill=self.col.get("clock_fill", "#fff6c8"), outline=self.stroke, width=self.sw)
            pts = []
            for k in range(25):
                t = k / 24.0
                pts.append((bx + 5 + t * (bw - 10), by + bh / 2.0 - math.sin(t * 2 * math.pi) * (bh / 2.0 - 5)))
            v.line(pts, self.col.get("clock", "#007700"), 1.5)
            return self.cell_text(c, box)
        if name == "Constant":
            w, val = c.aint("width", 1), c.a("value", "0x0")
            try:
                n = int(str(val), 0)
            except ValueError:
                n = 0
            text = str(n) if w <= 1 else "0x%X" % n
            v.rect(box, fill=self.col.get("constant_fill", "#f4f4f4"), outline=self.col.get("constant", "#666666"), width=self.sw)
            v.text(bx + bw / 2.0, by + bh / 2.0, text, fit_text(self.v, text, bw - 4, self.small, True),
                   self.col.get("constant", "#666666"), "mm", True)
            return self.cell_text(c, box)
        if name in ("Power", "Ground"):
            col = self.col.get("power", "#aa0000") if name == "Power" else self.col.get("ground", "#0000aa")
            out = c.src_ports[0] if c.src_ports else 0
            if out < len(c.ports):
                px, py = lx + c.ports[out].dx, ly + c.ports[out].dy
            else:
                px, py = lx, ly
            cx, cy = bx + bw / 2.0, by + bh / 2.0
            dx, dy = cx - px, cy - py
            n = max(1, int(round(math.hypot(dx, dy) / 10.0)))
            ux, uy = dx / float(n * 10), dy / float(n * 10)
            v.line([(px, py), (cx, cy)], col, self.sw)
            if name == "Power":
                v.line([(cx - uy * 8, cy + ux * 8), (cx + uy * 8, cy - ux * 8)], col, self.sw + 1)
            else:
                for k, half in enumerate((8, 5, 2)):
                    qx, qy = cx + ux * 5 * k, cy + uy * 5 * k
                    v.line([(qx - uy * half, qy + ux * half), (qx + uy * half, qy - ux * half)], col, self.sw)
            return self.cell_text(c, box)
        return self.box(c, name)

    # -- pass elements --------------------------------------------------------------------
    def transistor(self, c):
        """A MOS transistor: source and drain on one line, the gate plate beside the channel."""
        ports, bb = self.sh.geom[c.idx]
        v, sh = self.v, self.sh
        box, (lx, ly) = self.cell_box(c)
        by_name = {p.name: p for p in ports}
        s_port, d_port, g_port = by_name.get("S"), by_name.get("D"), by_name.get("G")
        if s_port is None or d_port is None or g_port is None:
            return self.box(c, "FET")
        sx, sy = lx + s_port.dx, ly + s_port.dy
        dx, dy = lx + d_port.dx, ly + d_port.dy
        gx, gy = lx + g_port.dx, ly + g_port.dy
        stroke, sw = self.stroke, self.sw
        cy = (sy + dy) / 2.0                         # the row of source and drain
        left, right = min(sx, dx), max(sx, dx)
        ch = cy - 5                                  # the channel bar, over the leads
        v.line([(sx, sy), (sx, ch)], stroke, sw)             # source
        v.line([(dx, dy), (dx, ch)], stroke, sw)             # drain
        v.line([(left, ch), (right, ch)], stroke, sw)        # channel
        v.line([(gx - 8, ch - 5), (gx + 8, ch - 5)], stroke, sw)   # the gate plate
        v.line([(gx, gy), (gx, ch - 5)], stroke, sw)         # gate
        if c.a("type", "n") == "p":                            # p-type: the bubble on the source
            self.bubble(sx + (4 if sx < right else -4), ch, 3)
        self.marks.append((left, ch - 8, right - left, cy - ch + 8))     # its body is drawn above
        self.marks.append((gx, gy, 1, ch - 5 - gy))                      # its bounds: no text there
        return self.cell_text(c, box)

    # -- dispatch ------------------------------------------------------------------------
    def cell(self, c):
        kind, name = c.kind, c.name
        if kind == "source":
            return self.source(c)
        if name == "Transistor":
            return self.transistor(c)
        if kind == "pull":                            # a pull resistor: a small box at its pin
            box, (lx, ly) = self.cell_box(c)
            if box[2] <= 0 or box[3] <= 0:
                box = (lx - 10, ly - 10, 20, 20)
            self.v.rect(box, fill=self.fill, outline=self.stroke, width=self.sw)
            self.v.text(lx, ly, "R", self.small, self.stroke, "mm", True)
            return self.cell_text(c, box)
        if kind == "gate":
            return self.gate(c)
        if kind == "block":
            return self.block(c)
        if kind == "plexer":
            if name == "Multiplexer":
                return self.box(c, BOX_TITLES.get(name), shape="mux")
            if name == "Demultiplexer":
                return self.box(c, BOX_TITLES.get(name), shape="demux")
        return self.box(c, BOX_TITLES.get(name, name))


# ======================================================================================
# Sheets: pages, frame, wiring, the atlas
# ======================================================================================
#
# A sheet is drawn in Logisim units through the canvases above: the wiring first, then the
# generated items (tunnels, splitters, constants), the cells (Logisim's symbol shapes) and
# the pins; around it the frame of an engineering drawing - reference grid, title block -
# the way Xilinx PlanAhead frames its schematic sheets.  A sheet wider or higher than the
# picture limits is cut into pages in the channels between the columns and the gaps
# between the bands; the atlas page lists the hierarchy and the sheets.

ZONE = 500                               # reference grid of the frame, in Logisim units
MIN_SHEET = (1100, 520)                  # smallest drawing area: the title block needs its width


def net_widths(sh, circ):
    """Router key -> width in bits of everything wired on the sheet."""
    w = {}
    for cl in circ.clusters:
        w[id(cl)] = max(1, cl.width)
    for cell, pl in sh.plans:
        for t in pl.terms:
            w[t.net] = max(1, t.width)
    for dp in sh.sources.values():
        w[dp.net] = max(1, dp.width)
        for t in dp.terms:
            w[t.net] = max(1, t.width)
    for net, a, b, entries, width in sh.bus_req:
        w[net] = max(1, width)
    return w


def junction_points(wires):
    """Points where a wire ends on another wire of its net, or where three wires meet."""
    dirs = defaultdict(set)
    nets = defaultdict(set)
    horiz = defaultdict(list)            # y -> [(x0, x1, net)]
    vert = defaultdict(list)             # x -> [(y0, y1, net)]
    for a, b, net in wires:
        if a[0] != b[0] and a[1] != b[1]:
            continue
        if a[1] == b[1]:
            d = (1 if b[0] > a[0] else -1, 0)
            horiz[a[1]].append((min(a[0], b[0]), max(a[0], b[0]), net))
        else:
            d = (0, 1 if b[1] > a[1] else -1)
            vert[a[0]].append((min(a[1], b[1]), max(a[1], b[1]), net))
        dirs[a].add(d)
        dirs[b].add((-d[0], -d[1]))
        nets[a].add(net)
        nets[b].add(net)
    dots = set(p for p, ds in dirs.items() if len(ds) >= 3)
    for p, ds in dirs.items():
        if len(ds) != 1:
            continue
        x, y = p
        own = nets[p]
        if any(x0 < x < x1 and n in own for x0, x1, n in horiz.get(y, ())):
            dots.add(p)
        elif any(y0 < y < y1 and n in own for y0, y1, n in vert.get(x, ())):
            dots.add(p)
    return dots


def wire_labels(sh, min_len=70):
    """(x0, x1, y, text, width): the name of a routed net over its longest horizontal piece."""
    out = []
    r = getattr(sh, "router", None)
    if r is None:
        return out
    done = set()
    for net, origin, pts, req in r.paths:
        if req is None or net in done:
            continue
        best = None
        for p, q in zip(pts, pts[1:]):
            if p[1] == q[1] and abs(q[0] - p[0]) >= min_len and (best is None or abs(q[0] - p[0]) > best[0]):
                best = (abs(q[0] - p[0]), min(p[0], q[0]), max(p[0], q[0]), p[1])
        if best is None:
            continue
        t = req[3]
        done.add(net)
        out.append((best[1], best[2], best[3], t.label, max(1, t.width)))
    return out


def page_plan(sh, style):
    """([(x0, y0, x1, y1)], scale): the regions of a sheet that become one picture each, and
    the picture scale.  The whole sheet is one page when it fits the picture limits at
    `png.scale`; otherwise it is cut in the channels between the columns and in the gaps
    between the bands, and every page shows `png.page_overlap` beyond its cut."""
    png = style["png"]
    scale = float(png.get("scale", 2))
    min_scale = float(png.get("min_scale", 0.4))
    max_dim = float(png.get("max_dimension", 16000)) - 2 * PAGE_PAD
    max_px = float(png.get("max_pixels", 48000000))
    margin = int(style["sheet"].get("margin", 60))
    tb = TITLE_HEIGHT if style["sheet"].get("title_block", True) else 0
    W, H = max(GRID, sh.width), max(GRID, sh.height)

    def fit(w, h):
        cw, ch = max(w, MIN_SHEET[0]) + 2 * margin, max(h, MIN_SHEET[1]) + 2 * margin + tb
        return min(scale, max_dim / cw, max_dim / ch, math.sqrt(max_px / float(cw * ch)))

    s = fit(W, H)
    if s >= min_scale or min_scale <= 0:
        return [(0, 0, W, H)], s
    nx = max(1, int(math.ceil(W / (max_dim / min_scale - 2 * margin))))
    ny = max(1, int(math.ceil(H / (max_dim / min_scale - 2 * margin - tb))))
    while fit(max(W / float(nx), 1), max(H / float(ny), 1)) < min_scale:   # the pixel limit
        if W / float(nx) > H / float(ny):
            nx += 1
        else:
            ny += 1
    overlap = int(png.get("page_overlap", 40))

    def cuts(ideals, candidates):
        out = []
        for v in ideals:
            c = min(candidates, key=lambda c: (abs(c - v), c)) if candidates else None
            if c is None or c <= (out[-1] if out else 0) + 100:
                c = snap(v)
            out.append(c)
        return out

    cols = sh.columns or []
    xc = [snap((cols[k][1] + cols[k + 1][0]) / 2.0) for k in range(len(cols) - 1)]
    yc = [snap((sh.bands[k][1] + sh.bands[k + 1][0]) / 2.0) for k in range(len(sh.bands) - 1)]
    xs = cuts([W * k / float(nx) for k in range(1, nx)], xc)
    ys = cuts([H * k / float(ny) for k in range(1, ny)], yc)
    xs, ys = [0] + xs + [W], [0] + ys + [H]
    pages = []
    for j in range(len(ys) - 1):
        for i in range(len(xs) - 1):
            pages.append((max(0, xs[i] - overlap), max(0, ys[j] - overlap),
                          min(W, xs[i + 1] + overlap), min(H, ys[j + 1] + overlap)))
    return pages, min(scale, fit(max(x1 - x0 for x0, y0, x1, y1 in pages),
                                 max(y1 - y0 for x0, y0, x1, y1 in pages)))


def dashed(v, p, q, color, width=1.0, dash=8, gap=6):
    """A dashed line from p to q (axis parallel)."""
    dx, dy = q[0] - p[0], q[1] - p[1]
    n = max(abs(dx), abs(dy))
    if not n:
        return
    ux, uy = dx / float(n), dy / float(n)
    s = 0
    while s < n:
        e = min(n, s + dash)
        v.line([(p[0] + ux * s, p[1] + uy * s), (p[0] + ux * e, p[1] + uy * e)], color, width)
        s = e + gap


def fit_text(cv, text, box_w, size, bold=False):
    """The largest font size up to `size` at which `text` fits in `box_w`."""
    while size > 6 and cv.text_width(text, size, bold) > box_w:
        size -= 0.5
    return size


class SheetPainter:
    """One page of a sheet on a canvas of `size` (canvas units)."""

    def __init__(self, cv, size, circ, project, style, region, number, count, info=None):
        self.cv, self.size, self.circ, self.project, self.style = cv, size, circ, project, style
        self.sh = circ.sheet
        self.col = style["colors"]
        self.st = style["sheet"]
        self.font = int(style["text"].get("size", 12))
        self.small = int(style["text"].get("small", 10))
        self.margin = int(self.st.get("margin", 60))
        self.tb = TITLE_HEIGHT if self.st.get("title_block", True) else 0
        self.region = region
        iw = max(region[2] - region[0], MIN_SHEET[0])     # the drawing area: a small sheet is
        ih = max(region[3] - region[1], MIN_SHEET[1])     # centred in it
        self.inner = (PAGE_PAD + self.margin, PAGE_PAD + self.margin, iw, ih)
        self.ox = self.inner[0] + (iw - (region[2] - region[0])) / 2.0 - region[0]   # sheet -> canvas
        self.oy = self.inner[1] + (ih - (region[3] - region[1])) / 2.0 - region[1]
        self.v = View(cv, self.ox, self.oy, region)
        self.number, self.count, self.info = number, count, info or {}

    def sees(self, x0, y0, x1, y1):
        r = self.region
        return not (x1 < r[0] or x0 > r[2] or y1 < r[1] or y0 > r[3])

    # -- the sheet ------------------------------------------------------------------------
    def paint(self):
        self.cv.rect((0, 0, self.size[0], self.size[1]), fill=self.st.get("background", "#ffffff"))
        self.guides()
        self.wiring()
        self.generated()
        sym = SymbolPainter(self.v, self.sh, self.style, self.project)
        for c in self.sh.cells:
            bx, by, bw, bh = self.sh.geom[c.idx][1]
            lx, ly = c.new_loc
            if self.sees(lx + bx - 20, ly + by - 20, lx + bx + bw + 20, ly + by + bh + 40):
                sym.cell(c)
        self.pins()
        self.headers()
        self.frame()

    def guides(self):
        """Dotted lines in the channels between the columns and between the bands."""
        if not self.st.get("guides", True):
            return
        sh, v = self.sh, self.v
        color = self.col.get("idle", "#bbbbbb")
        cols = sh.columns or []
        for k in range(len(cols) - 1):
            x = snap((cols[k][1] + cols[k + 1][0]) / 2.0)
            if self.sees(x, sh.origin[1], x, sh.origin[1] + 10):
                dashed(v, (x, sh.origin[1] + 10), (x, sh.height - 10), color, 1.0)
        for k in range(len(sh.bands) - 1):
            y = snap((sh.bands[k][1] + sh.bands[k + 1][0]) / 2.0)
            if self.sees(10, y, sh.width - 10, y):
                dashed(v, (10, y), (sh.width - 10, y), color, 1.0)

    def wiring(self):
        sh, v, col = self.sh, self.v, self.col
        widths = net_widths(sh, self.circ)
        wire_col, bus_col = col.get("wire", "#000000"), col.get("bus", "#000000")
        wire_w, bus_w = float(col.get("wire_width", 2)), float(col.get("bus_width", 4))
        wires = []
        for w in sh.wires:
            if self.sees(min(w[0][0], w[1][0]), min(w[0][1], w[1][1]), max(w[0][0], w[1][0]), max(w[0][1], w[1][1])):
                wires.append(w)
        for a, b, net in sorted(wires, key=lambda w: widths.get(w[2], 1)):     # buses under wires
            if widths.get(net, 1) > 1:
                v.line([a, b], bus_col, bus_w)
            else:
                v.line([a, b], wire_col, wire_w)
        r = float(col.get("junction_radius", 3))
        for p in junction_points(wires):
            v.ellipse((p[0] - r, p[1] - r, 2 * r, 2 * r), fill=col.get("junction", "#000000"))
        if self.style["routing"].get("wire_names", True):
            for x0, x1, y, text, width in wire_labels(sh):
                if self.sees(x0, y, x1, y):
                    self.v.text((x0 + x1) / 2.0, y - 2, text, self.small, self.col.get("net_name", "#333333"), "ms")

    # -- generated items ------------------------------------------------------------------
    def tunnel(self, g):
        v = self.v
        x, y = g.loc
        bx, by, bw, bh = g.bbox if g.bbox else (x - 20, y - 10, 40, 20)
        d = 10                                   # the point of the tag
        ty = by + bh / 2.0                       # the middle of the tag's body
        if g.facing == "east":
            pts = [(x, y), (x - d, by), (bx, by), (bx, by + bh), (x - d, by + bh)]
            tx, tw = (bx + x - d) / 2.0, x - d - bx - 4
        elif g.facing == "west":
            ex = bx + bw
            pts = [(x, y), (x + d, by), (ex, by), (ex, by + bh), (x + d, by + bh)]
            tx, tw = (x + d + ex) / 2.0, ex - x - d - 4
        elif g.facing == "north":                # the point up, the body below it
            ey = by + bh
            pts = [(x, y), (bx, y + d), (bx, ey), (bx + bw, ey), (bx + bw, y + d)]
            tx, tw, ty = bx + bw / 2.0, bw - 4, (y + d + ey) / 2.0
        else:                                    # the point down, the body above it
            pts = [(x, y), (bx, y - d), (bx, by), (bx + bw, by), (bx + bw, y - d)]
            tx, tw, ty = bx + bw / 2.0, bw - 4, (by + y - d) / 2.0
        bus = int(g.attrs.get("width", 1) or 1) > 1
        label = g.label or g.attrs.get("label", "")
        v.polygon(pts, fill=self.col.get("label_fill", "#eeffee"), outline=self.col.get("label", "#006000"),
                  width=2 if bus else 1)
        size = fit_text(self.cv, label, tw, self.font)
        self.v.text(tx, ty, label, size, self.col.get("label", "#006000"), "mm", bus)

    def splitter(self, g):
        v = self.v
        loc, ends = g.ports[0], list(g.ports[1:])
        if not ends:
            return
        e0, e1 = ends[0], ends[-1]
        mx, my = (e0[0] + e1[0]) / 2.0, (e0[1] + e1[1]) / 2.0          # middle of the ends
        sx, sy = (loc[0] + mx) / 2.0, (loc[1] + my) / 2.0              # middle of the spine
        bus = int(g.attrs.get("incoming", 1) or 1) > 1
        col = self.col.get("bus" if bus else "wire", "#000000")
        width = float(self.col.get("bus_width" if bus else "wire_width", 2))
        v.line([loc, (sx, sy)], col, width)
        v.line([((e0[0] + loc[0]) / 2.0, (e0[1] + loc[1]) / 2.0), ((e1[0] + loc[0]) / 2.0, (e1[1] + loc[1]) / 2.0)],
               col, width)
        thin = float(self.col.get("wire_width", 2))
        for e in ends:
            v.line([((e[0] + loc[0]) / 2.0, (e[1] + loc[1]) / 2.0), e], self.col.get("wire", "#000000"), thin)

    def source(self, g):
        """A copy of a constant / power / ground next to the pin it feeds."""
        v, col = self.v, self.col
        x, y = g.ports[0]
        name = g.src.name if g.src is not None else g.name
        if name == "Constant":
            w = int(g.src.aint("width", 1)) if g.src is not None else int(g.attrs.get("width", 1))
            val = g.attrs.get("value", "0x0")
            try:
                n = int(str(val), 0)
            except ValueError:
                n = 0
            text = str(n) if w <= 1 else "0x%X" % n
            bx, by, bw, bh = g.bbox
            v.rect(g.bbox, fill=self.col.get("constant_fill", "#ffffff"), outline=self.col.get("constant", "#666666"), width=1)
            v.text(bx + bw / 2.0, by + bh / 2.0, text, fit_text(self.cv, text, bw - 2, self.small, True),
                   self.col.get("constant", "#666666"), "mm", True)
            return
        ux, uy = FACING_VEC[g.facing]                 # one step away from the pin
        ux, uy = ux / float(GRID), uy / float(GRID)
        col_pow = self.col.get("power", "#aa0000")
        col_gnd = self.col.get("ground", "#0000aa")
        if name == "Power":
            v.line([(x, y), (x + ux * 20, y + uy * 20)], col_pow, 2)
            v.line([(x + ux * 20 - uy * 8, y + uy * 20 - ux * 8), (x + ux * 20 + uy * 8, y + uy * 20 + ux * 8)],
                   col_pow, 3)
            v.text(x + ux * 28 + uy * 14, y + uy * 28 + ux * 14, "VCC", self.small, col_pow, "mm", True)
        else:
            for k, half in enumerate((8, 5, 2)):
                d = 6 + 5 * k
                v.line([(x + ux * d - uy * half, y + uy * d - ux * half), (x + ux * d + uy * half, y + uy * d + ux * half)],
                       col_gnd, 2)
            v.line([(x, y), (x + ux * 6, y + uy * 6)], col_gnd, 2)

    def generated(self):
        sh, v = self.sh, self.v
        for g in sh.gen:
            x, y = g.loc
            if not self.sees(x - 80, y - 40, x + 80, y + 40):
                continue
            if g.name == "Tunnel":
                self.tunnel(g)
            elif g.name == "Splitter":
                self.splitter(g)
            elif g.name == "NoConnect":
                c = self.col.get("warning", "#cc0000")
                v.line([(x - 5, y - 5), (x + 5, y + 5)], c, 2)
                v.line([(x - 5, y + 5), (x + 5, y - 5)], c, 2)
            elif g.name in ("Constant", "Power", "Ground"):
                self.source(g)
            elif g.name == "Probe":
                bx, by, bw, bh = g.bbox or (x, y - 10, 30, 20)
                v.rect((bx, by, bw, bh), fill=self.col.get("io_fill", "#ffffff"), outline=self.col.get("state", "#1a1a7a"), width=1)
                v.text(bx + 3, by + bh / 2.0, g.label or "", self.small, self.col.get("state", "#1a1a7a"), "lm")
        for c in sh.texts:                             # the notes of the source
            if c.new_loc and self.sees(c.new_loc[0] - 4, c.new_loc[1] - 16, c.new_loc[0] + 4, c.new_loc[1] + 4):
                for k, line in enumerate((c.a("text") or "").split("\n")):
                    v.text(c.new_loc[0], c.new_loc[1] + 16 * k, line, self.font, self.col.get("note", "#444444"), "ls")
        if sh.title_text and self.sees(0, 0, 10, 10):
            v.text(sh.title_loc[0], sh.title_loc[1] - 6, self.circ.name, int(self.style["text"].get("title_size", 22)) * 0.75,
                   self.col.get("header", "#7a0000"), "ls", True)

    # -- pins, headers --------------------------------------------------------------------
    def pins(self):
        v, col = self.v, self.col
        for p in self.circ.input_pins + self.circ.output_pins:
            if p.idx not in self.sh.geom:
                continue
            bx, by, bw, bh = self.sh.geom[p.idx][1]
            x, y = p.new_loc
            if not self.sees(x + bx - 120, y + by - 20, x + bx + bw + 120, y + by + bh + 20):
                continue
            out = p.abool("output")
            color = col.get("output" if out else "input", "#0000aa")
            fill = hexc(mix(rgb(color), (255, 255, 255), 0.78))
            box = (x + bx, y + by, bw, bh)
            if out:
                v.rrect(box, 4, fill=fill, outline=color, width=2)
            else:
                v.rect(box, fill=fill, outline=color, width=2)
            width = p.aint("width", 1)
            label = (p.label or "") + ("[%d..0]" % (width - 1) if width > 1 else "")
            size = self.font
            facing = p.new_facing or p.facing
            if facing == "west":                        # the wire leaves west, the body is east
                v.text(x + bx + bw + 4, y, label, size, color, "lm")
            elif facing == "east":
                v.text(x + bx - 4, y, label, size, color, "rm")
            elif facing == "north":
                v.text(x + bx + bw / 2.0, y + by + bh + 3, label, size, color, "mt")
            else:
                v.text(x + bx + bw / 2.0, y + by - 3, label, size, color, "mb")

    def headers(self):
        sh, v = self.sh, self.v
        color = self.col.get("header", "#7a0000")
        top = sh.origin[1]
        if self.st.get("header", True):
            counts = defaultdict(int)
            for c in sh.cells:
                counts[c.col] += 1
            for k, (left, right) in enumerate(sh.columns):
                if not self.sees(left, top - 30, right, top):
                    continue
                text = "LEVEL %d" % (k + 1)
                size = self.font
                v.text((left + right) / 2.0, top - 6, text, size, color, "ms", True)
                v.text((left + right) / 2.0, top - 6 - size - 2, "%d cell%s" % (counts[k], "" if counts[k] == 1 else "s"),
                       self.small, color, "ms")
                v.line([(left, top - 3), (right, top - 3)], color, 1)
        if len(sh.bands) > 1 and self.st.get("band_labels", True):
            for b, (y0, y1) in enumerate(sh.bands):
                if self.sees(0, y0, 10, y0 + 10):
                    v.text(12, y0 + 12, "BAND %d" % (b + 1), self.small, color, "ls", True)

    # -- the frame ------------------------------------------------------------------------
    def frame(self):
        cv, col, st = self.cv, self.col, self.st
        cw, ch = self.size
        x0, y0, x1, y1 = self.region
        m = self.margin
        fcol = st.get("frame_color", "#7a0000")
        fw = float(st.get("frame_width", 2))
        outer = (PAGE_PAD, PAGE_PAD, cw - 2 * PAGE_PAD, ch - 2 * PAGE_PAD)
        inner = self.inner
        cv.rect(outer, outline=fcol, width=fw)
        cv.rect(inner, outline=fcol, width=1)
        if st.get("grid_refs", True):                  # reference zones like on a drawing
            bottom = inner[1] + inner[3]
            right = inner[0] + inner[2]
            for zx in range(int(math.floor(x0 / float(ZONE))) * ZONE, x1 + 1, ZONE):
                a, b = max(zx, x0), min(zx + ZONE, x1)
                if b <= a:
                    continue
                for ty in (PAGE_PAD, bottom):
                    cv.text(self.ox + (a + b) / 2.0, ty + m / 2.0, str(zx // ZONE + 1), self.small, fcol, "mm")
                if x0 < zx < x1:
                    cv.line([(self.ox + zx, PAGE_PAD), (self.ox + zx, PAGE_PAD + m)], fcol, 1)
                    cv.line([(self.ox + zx, bottom), (self.ox + zx, bottom + m)], fcol, 1)
            for zy in range(int(math.floor(y0 / float(ZONE))) * ZONE, y1 + 1, ZONE):
                a, b = max(zy, y0), min(zy + ZONE, y1)
                if b <= a:
                    continue
                name = chr(ord("A") + (zy // ZONE) % 26) * (1 + zy // ZONE // 26)
                for tx in (PAGE_PAD, right):
                    cv.text(tx + m / 2.0, self.oy + (a + b) / 2.0, name, self.small, fcol, "mm")
                if y0 < zy < y1:
                    cv.line([(PAGE_PAD, self.oy + zy), (PAGE_PAD + m, self.oy + zy)], fcol, 1)
                    cv.line([(right, self.oy + zy), (right + m, self.oy + zy)], fcol, 1)
        if self.tb:
            self.title_block(inner, outer, fcol)

    def title_block(self, inner, outer, fcol):
        cv, col, info = self.cv, self.col, self.info
        sh, circ = self.sh, self.circ
        x, y, w = inner[0], inner[1] + inner[3] + self.margin, inner[2]
        h = outer[1] + outer[3] - y - 1
        cv.rect((x, y, w, h), outline=fcol, width=1)
        parts = [0, 0.36, 0.60, 0.80, 1.0]
        for f in parts[1:-1]:
            cv.line([(x + w * f, y), (x + w * f, y + h)], fcol, 1)
        cells = [(x + w * parts[i] + 8, x + w * parts[i + 1] - 6) for i in range(4)]
        line1, line2, line3 = y + 24, y + 50, y + 74
        dark, grey = col.get("net_name", "#333333"), col.get("instance", "#555555")
        title = info.get("title") or ""
        # 1: what this is
        size = fit_text(cv, title, cells[0][1] - cells[0][0], 18, True)
        cv.text(cells[0][0], line1, title, size, dark, "ls", True)
        name = "Sheet %d of %d: %s" % (self.number, info.get("sheets", self.number), circ.name)
        cv.text(cells[0][0], line2, name, fit_text(cv, name, cells[0][1] - cells[0][0], self.font), dark, "ls")
        sub = "Logisim Topo Router  ·  style %s  ·  %s" % (self.style.get("name", ""), info.get("date", ""))
        cv.text(cells[0][0], line3, sub, self.small, grey, "ls")
        # 2: sheet and page numbers, size
        cx = (cells[1][0] + cells[1][1]) / 2.0
        cv.text(cx, line1 - 10, "SHEET", self.small, grey, "ms")
        cv.text(cx, line1 + 12, "%d / %d" % (self.number, info.get("sheets", self.count)), 20, fcol, "ms", True)
        if self.count > 1:
            cv.text(cx, line2 + 4, "page %d of %d" % (info.get("page", 1), self.count), self.font, dark, "ms")
        cv.text(cx, line3, "%d x %d" % (sh.width, sh.height), self.small, grey, "ms")
        # 3: statistics
        st = circ.stats
        cv.text(cells[2][0], line1 - 8, "CELLS %d   WIRES %d   TUNNELS %d" % (st["cells"], sh.n_wire, sh.n_tunnel),
                self.small, dark, "ls")
        cv.text(cells[2][0], line1 + 10, "LEVELS %d   LOOPS %d   COLUMNS %d" % (st["levels"], st["cycles"], sh.ncol),
                self.small, dark, "ls")
        cv.text(cells[2][0], line1 + 28, "INPUTS %d   OUTPUTS %d   SIGNALS %d" % (st["n_in"], st["n_out"], st["signals"]),
                self.small, dark, "ls")
        cv.text(cells[2][0], line3, "gates %s" % " ".join("%s x%d" % (k, v) for k, v in sorted(st["gates"].items())[:3]),
                self.small, grey, "ls")
        # 4: where the page lies on the sheet (or the legend of one page)
        if self.count > 1:
            bw, bh = cells[3][1] - cells[3][0] - 4, 34
            k = min(bw / float(sh.width), bh / float(sh.height))
            bw, bh = sh.width * k, sh.height * k
            bx, by = (cells[3][0] + cells[3][1]) / 2.0 - bw / 2.0, y + (h - bh) / 2.0 - 6
            cv.rect((bx, by, bw, bh), outline=grey, width=1)
            r = self.region
            cv.rect((bx + r[0] * k, by + r[1] * k, max(1, (r[2] - r[0]) * k), max(1, (r[3] - r[1]) * k)),
                    fill=hexc(mix(rgb(fcol), (255, 255, 255), 0.5)), outline=fcol, width=1)
        else:
            lx, ly = cells[3][0], line1 - 6
            cv.line([(lx, ly), (lx + 28, ly)], col.get("wire", "#000000"), float(col.get("wire_width", 2)))
            cv.line([(lx, ly + 14), (lx + 28, ly + 14)], col.get("bus", "#000000"), float(col.get("bus_width", 4)))
            cv.text(lx + 34, ly, "wire", self.small, dark, "lm")
            cv.text(lx + 34, ly + 14, "bus", self.small, dark, "lm")
            tx, ty = cells[3][0], line3 - 4
            cv.polygon([(tx, ty), (tx + 6, ty - 8), (tx + 40, ty - 8), (tx + 40, ty + 2), (tx + 6, ty + 2)],
                       fill=col.get("label_fill", "#eeffee"), outline=col.get("label", "#006000"), width=1)
            cv.text(tx + 23, ty - 3, "net name", 8, col.get("label", "#006000"), "mm")


def render_page(circ, project, style, base, region, scale, number, count, info, kinds):
    """Draw one page of a sheet as PNG and / or SVG (`base` = path without extension); the
    files written."""
    x0, y0, x1, y1 = region
    st = style["sheet"]
    m = int(st.get("margin", 60))
    tb = TITLE_HEIGHT if st.get("title_block", True) else 0
    w = max(x1 - x0, MIN_SHEET[0]) + 2 * (PAGE_PAD + m)
    h = max(y1 - y0, MIN_SHEET[1]) + 2 * (PAGE_PAD + m) + tb
    if count > 1:
        base += "_p%d" % number
    files = []
    if "png" in kinds:
        ss = int(style["png"].get("supersample", 2))
        if w * h * scale * scale > 8000000:             # big pictures: no supersampling
            ss = 1
        cv = PngCanvas(w, h, scale, max(1, ss), st.get("background", "#ffffff"))
        SheetPainter(cv, (w, h), circ, project, style, region, circ.order, count, info).paint()
        path = base + ".png"
        cv.finish(path)
        files.append(path)
    if "svg" in kinds:
        cv = SvgCanvas(w, h, 1.0, st.get("background", "#ffffff"))
        SheetPainter(cv, (w, h), circ, project, style, region, circ.order, count, info).paint()
        path = base + ".svg"
        cv.finish(path)
        files.append(path)
    return files


def render_sheet(circ, project, style, stem, out_dir, kinds, info=None, single=False):
    """All pages of one laid-out sheet: `<stem>.png` when it is the only sheet of the project,
    else `<stem>_<sheet>.png` (a second page adds `_p2`, ...)."""
    sh = circ.sheet
    if sh is None or not kinds:
        return []
    base = os.path.join(out_dir, stem if single else "%s_%s" % (stem, safe_name(circ.name)))
    pages, scale = page_plan(sh, style)
    info = dict(info or {})
    info.setdefault("date", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    files = []
    for k, region in enumerate(pages, 1):
        info["page"] = k
        files += render_page(circ, project, style, base, region, scale, k, len(pages), info, kinds)
    return files


def hierarchy_depths(project):
    """Circuit name -> depth in the hierarchy (0 = never instantiated), and its parents."""
    parents = defaultdict(list)
    for par in project.circuits:
        for comp, ref in par.children:
            if par.name not in parents[ref.name]:
                parents[ref.name].append(par.name)
    depth = {}

    def d(name, seen):
        if name in depth:
            return depth[name]
        if name in seen or not parents[name]:
            depth[name] = 0
            return 0
        seen.add(name)
        v = 1 + min(d(p, seen) for p in parents[name])
        depth[name] = v
        return v

    for circ in project.sheet_list:
        d(circ.name, set())
    return depth, parents


def render_atlas(project, style, stem, out_dir, kinds, info=None):
    """The index page: the hierarchy, a line per sheet, the totals and the legend."""
    if not kinds:
        return []
    info = dict(info or {})
    info.setdefault("date", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    sheets = [c for c in project.sheet_list if c.sheet is not None]
    col, st = style["colors"], style["sheet"]
    dark, grey = col.get("net_name", "#333333"), col.get("instance", "#555555")
    fcol = st.get("frame_color", "#7a0000")
    font, small = int(style["text"].get("size", 12)), int(style["text"].get("small", 10))
    m = int(st.get("margin", 60))
    W = 1500
    H = max(460, 330 + 20 * len(project.sheet_list))
    w, h = W + 2 * (PAGE_PAD + m), H + 2 * (PAGE_PAD + m) + TITLE_HEIGHT
    depth, parents = hierarchy_depths(project)
    totals = defaultdict(int)
    gates = defaultdict(int)
    for circ in sheets:
        st_c = circ.stats
        for key in ("cells", "signals", "n_in", "n_out"):
            totals[key] += st_c[key]
        for k, v in st_c["gates"].items():
            gates[k] += v
        totals["wires"] += circ.sheet.n_wire
        totals["tunnels"] += circ.sheet.n_tunnel
        totals["levels"] = max(totals["levels"], st_c["levels"])
        totals["loops"] += st_c["cycles"]

    def paint(cv):
        cv.rect((PAGE_PAD, PAGE_PAD, w - 2 * PAGE_PAD, h - 2 * PAGE_PAD), fill=st.get("background", "#ffffff"),
                outline=fcol, width=float(st.get("frame_width", 2)))
        x = PAGE_PAD + m
        y = PAGE_PAD + m
        cv.text(x, y + 34, "%s  —  topological atlas" % (info.get("title") or stem), 26, dark, "ls", True)
        cv.text(x, y + 58, "%s  ·  %d sheets  ·  %s  ·  Logisim Topo Router, style %s" % (
            info.get("source", ""), len(sheets), info["date"], style.get("name", "")), font, grey, "ls")
        cv.line([(x, y + 70), (x + W, y + 70)], fcol, 1)
        # the tree
        cv.text(x, y + 94, "SHEET  HIERARCHY", small, fcol, "ls", True)
        cx1 = x + 460                                 # column: cells
        cx2 = x + 560                                 # column: in / out
        cv.text(cx1 + 60, y + 94, "CELLS", small, fcol, "rs", True)
        cv.text(cx2 + 60, y + 94, "IN · OUT", small, fcol, "rs", True)
        yy = y + 112
        for circ in sheets:
            d = depth[circ.name]
            sh = circ.sheet
            cv.text(x + 30, yy, "%d" % circ.order, small, grey, "rs")
            if d:
                cv.line([(x + 44, yy - 10), (x + 44, yy), (x + 52 + 14 * d, yy)], grey, 1)
            cv.text(x + 58 + 14 * d, yy, circ.name, font, dark, "ls")
            cv.text(cx1 + 60, yy, "%d" % circ.stats["cells"], font, dark, "rs")
            cv.text(cx2 + 60, yy, "%d · %d" % (circ.stats["n_in"], circ.stats["n_out"]), font, dark, "rs")
            yy += 20
        # the totals
        tx = x + 680
        cv.text(tx, y + 94, "TOTALS", small, fcol, "ls", True)
        rows = [("sheets", len(sheets)), ("cells", totals["cells"]), ("signals", totals["signals"]),
                ("inputs", totals["n_in"]), ("outputs", totals["n_out"]), ("local wires", totals["wires"]),
                ("named nets (tunnels)", totals["tunnels"]), ("feedback loops", totals["loops"])]
        yy = y + 114
        for k, v in rows:
            cv.text(tx, yy, k, font, grey, "ls")
            cv.text(tx + 240, yy, str(v), font, dark, "rs", True)
            yy += 20
        yy += 10
        cv.text(tx, yy, "GATES", small, fcol, "ls", True)
        yy += 20
        for k, v in sorted(gates.items(), key=lambda kv: -kv[1]):
            cv.text(tx, yy, k, font, grey, "ls")
            cv.text(tx + 240, yy, str(v), font, dark, "rs")
            yy += 18
        # the legend
        lx, ly = x + 1000, y + 94
        cv.text(lx, ly, "LEGEND", small, fcol, "ls", True)
        ly += 20
        cv.line([(lx, ly), (lx + 30, ly)], col.get("wire", "#000000"), float(col.get("wire_width", 2)))
        cv.text(lx + 40, ly, "wire (1 bit)", font, dark, "lm")
        ly += 20
        cv.line([(lx, ly), (lx + 30, ly)], col.get("bus", "#000000"), float(col.get("bus_width", 4)))
        cv.text(lx + 40, ly, "bus", font, dark, "lm")
        ly += 22
        cv.polygon([(lx, ly), (lx + 6, ly - 8), (lx + 52, ly - 8), (lx + 52, ly + 2), (lx + 6, ly + 2)],
                   fill=col.get("label_fill", "#eeffee"), outline=col.get("label", "#006000"), width=1)
        cv.text(lx + 29, ly - 3, "name", 8, col.get("label", "#006000"), "mm")
        cv.text(lx + 62, ly - 3, "net name (tunnel)", font, dark, "lm")
        ly += 20
        cv.ellipse((lx + 12, ly - 9, 6, 6), fill=col.get("junction", "#000000"))
        cv.text(lx + 40, ly - 6, "junction", font, dark, "lm")
        ly += 22
        for out in (False, True):
            color = col.get("output" if out else "input", "#0000aa")
            fill = hexc(mix(rgb(color), (255, 255, 255), 0.78))
            if out:
                cv.rrect((lx, ly - 16, 30, 16), 4, fill=fill, outline=color, width=2)
            else:
                cv.rect((lx, ly - 16, 30, 16), fill=fill, outline=color, width=2)
            cv.text(lx + 40, ly - 8, "output pin" if out else "input pin", font, dark, "lm")
            ly += 22
        # the title block
        ty = PAGE_PAD + m + H + m / 2.0
        cv.rect((x, ty, W, PAGE_PAD + h - PAGE_PAD - ty - 1), outline=fcol, width=1)
        cv.text(x + 8, ty + 24, info.get("title") or stem, 18, dark, "ls", True)
        cv.text(x + 8, ty + 48, "atlas of %d sheets, parents before children" % len(sheets), font, dark, "ls")
        cv.text(x + 8, ty + 72, "Logisim Topo Router  ·  style %s  ·  %s" % (style.get("name", ""), info["date"]),
                small, grey, "ls")

    files = []
    base = os.path.join(out_dir, "%s_atlas" % stem)
    if "png" in kinds and len(sheets) > 0:
        cv = PngCanvas(w, h, float(style["png"].get("scale", 2)), int(style["png"].get("supersample", 2)),
                       st.get("background", "#ffffff"))
        paint(cv)
        cv.finish(base + ".png")
        files.append(base + ".png")
    if "svg" in kinds and len(sheets) > 0:
        cv = SvgCanvas(w, h, 1.0, st.get("background", "#ffffff"))
        paint(cv)
        cv.finish(base + ".svg")
        files.append(base + ".svg")
    return files


def render_kinds(style, want_png=None, want_svg=None):
    """The picture formats that are switched on."""
    kinds = []
    if want_png in (None, True) and style["png"].get("enabled", True):
        kinds.append("png")
    if want_svg in (None, True) and style["svg"].get("enabled", True):
        kinds.append("svg")
    return [k for k in kinds if (k == "png" and Image is not None) or k == "svg"]


def render_project(project, style, stem, out_dir, kinds=None, info=None, atlas=False):
    """Every laid-out sheet of the project, and the atlas when there are several sheets (or
    `atlas` is asked for).  `stem` is the output name without extension."""
    kinds = kinds if kinds is not None else render_kinds(style)
    files = []
    if not kinds:
        return files
    info = dict(info or {})
    laid = [c for c in project.sheet_list if c.sheet is not None]
    info.setdefault("sheets", len(project.sheet_list))
    info.setdefault("title", stem)
    info.setdefault("date", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    single = len(laid) == 1 and len(project.sheet_list) == 1 and not atlas
    for circ in project.sheet_list:
        if circ.sheet is not None:
            files += render_sheet(circ, project, style, stem, out_dir, kinds, info, single)
    if len(laid) > 1 or (atlas and laid):
        if "png" in kinds and style["png"].get("index", True) or "svg" in kinds and style["svg"].get("index", True):
            files += render_atlas(project, style, stem, out_dir, [k for k in kinds if (
                k == "png" and style["png"].get("index", True)) or (k == "svg" and style["svg"].get("index", True))], info)
    return files


# ======================================================================================
# Console report, command line
# ======================================================================================

GATE_DISPLAY = {fn: name for name, fn in GATE_FUNCS.items()}


def _table(rows, headers):
    """Plain text table."""
    rows = [[str(c) for c in row] for row in rows]
    if not rows:
        return []
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    out = ["  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
           "  " + "  ".join("-" * w for w in widths)]
    for row in rows:
        out.append("  " + "  ".join(c.ljust(widths[i]) for i, c in enumerate(row)))
    return out


def io_rows(circ, pins, is_out):
    """The I/O tables: name, width, the net(s) behind the pin, how many cells read / drive it."""
    rows = []
    for p in sorted(pins, key=lambda p: ((p.new_loc or p.loc)[1], (p.new_loc or p.loc)[0], p.idx)):
        cls = []
        for sid in p.port_sigs.get(0) or ():
            cl = circ.cluster_of_sig.get(sid)
            if cl is not None and cl.name not in [c.name for c in cls]:
                cls.append(cl)
        names = [cl.name for cl in cls]
        net = (", ".join(names[:3]) + (", ..." if len(names) > 3 else "")) if names else "-"
        count = sum(len(cl.drivers if is_out else cl.sinks) for cl in cls)
        rows.append([p.label or "pin%d" % p.idx, p.aint("width", 1), net, count])
    return rows


def parents_of(circ):
    """The circuits that instantiate `circ`."""
    out = []
    for par in circ.project.circuits:
        if par.name not in out and any(ref is circ for _, ref in par.children):
            out.append(par.name)
    return out


def sheet_problems(circ, verify):
    """(different nets, wire conflicts) the verification found for this sheet."""
    if verify is None:
        return [], []
    return ([m for n, m in verify["mismatched"] if n == circ.name],
            [d for d in verify["drc"] if d[0] == circ.name])


def report_sheet(circ, verify=None):
    """Console lines of one sheet."""
    sh, st = circ.sheet, circ.stats
    out = ["", "=" * 78, "SHEET %d  %s" % (circ.order, circ.name), "=" * 78]
    parents = parents_of(circ)
    if parents:
        out.append("  instantiated in  : %s" % ", ".join(parents))
    out.append("  cells            : %d   (logic %d, state %d, sub-circuits %d, i/o %d, sources %d)" % (
        st["cells"], st["n_logic"], st["n_state"], st["n_blocks"], st["n_io"], st["n_sources"]))
    out.append("  signals          : %d   (buses %d)      primary inputs %d, outputs %d" % (
        st["signals"], st["buses"], st["n_in"], st["n_out"]))
    out.append("  levels           : %d   longest combinational path %d cells   feedback loops %d" % (
        st["levels"], st["depth"], st["cycles"]))
    if sh is not None:
        widths = net_widths(sh, circ)
        buses = len(set(w[2] for w in sh.wires if widths.get(w[2], 1) > 1))
        out.append("  sheet            : %d x %d units, %d column(s), %d band(s)" % (
            sh.width, sh.height, sh.ncol, len(sh.bands)))
        out.append("  wiring           : %d wire segments (%d buses), %d nets wired locally, %d named nets "
                   "(tunnels), %d constant(s)" % (len(sh.wires), buses, sh.n_wire, sh.n_tunnel, sh.n_inline))
        if sh.probes:
            out.append("  probes           : %d kept, on a spur of their nets" % len(sh.probes))
        notes = ((["%d net(s) named instead of wired" % len(sh.failed)] if sh.failed else [])
                 + (["%d placement note(s)" % len(sh.drc)] if sh.drc else []))
        if notes:
            out.append("  router notes     : " + ", ".join(notes))
    lost, drc = sheet_problems(circ, verify)
    if verify is not None:
        if not lost and not drc:
            out.append("  verified         : the written .circ has this netlist (round trip identical)")
        else:
            out.append("  verified         : DIFFERENT after the round trip - %d net(s), %d wire conflict(s)" % (
                len(lost), len(drc)))
            out.extend("      %s" % text[:150] for text in lost[:5])
            out.extend("      wire conflict at %s: %s" % (d[1], d[2]) for d in drc[:5])
    out.append("")
    out.append("  Cells by type:")
    kinds = [["gate/%s" % GATE_DISPLAY.get(fn, fn), n]
             for fn, n in sorted(st["gates"].items(), key=lambda kv: (-kv[1], kv[0]))]
    for title, table in (("plexer", st["plexers"]), ("memory", st["memory"]), ("sub-circuit", st["blocks"]),
                         ("i/o", st["io_types"]), ("source", st["sources"]), ("other", st["other"])):
        kinds += [["%s/%s" % (title, name), n] for name, n in sorted(table.items(), key=lambda kv: (-kv[1], kv[0]))]
    out.extend(_table(kinds, ["type", "count"]))
    if st["gate_fanin"]:
        out.append("")
        out.append("  Gate histogram (inputs used):")
        rows = []
        for key, n in sorted(st["gate_fanin"].items(), key=lambda kv: (-kv[1], kv[0])):
            fn = key.rstrip("0123456789")
            rows.append([GATE_DISPLAY.get(fn, fn), key[len(fn):], n])
        out.extend(_table(rows, ["gate", "fan-in", "count"]))
    if circ.loop_groups:
        out.append("")
        out.append("  Feedback loops (cells that depend on their own outputs):")
        by_idx = {c.idx: c for c in circ.cells}
        for n, grp in enumerate(circ.loop_groups[:12]):
            names = Counter(by_idx[idx].name for idx in set(grp) if idx in by_idx)
            out.append("    #%d: %d cells - %s" % (n + 1, sum(names.values()),
                                                   ", ".join("%s x%d" % kv for kv in names.most_common(5))))
        if len(circ.loop_groups) > 12:
            out.append("    ... %d more" % (len(circ.loop_groups) - 12))
    for title, pins, is_out, what in (("Input signals", circ.input_pins, False, "fanout"),
                                      ("Output signals", circ.output_pins, True, "drivers")):
        if pins:
            out.append("")
            out.append("  %s:" % title)
            out.extend(_table(io_rows(circ, pins, is_out), ["signal", "width", "net", what]))
    bidir = [cl for cl in circ.clusters if cl.bidir]
    if bidir:
        out.append("")
        out.append("  Bidirectional nets (Logisim has no inout pin: an input pin and internal drivers")
        out.append("  on one net; the Verilog gets an inout when the drivers can float):")
        out.extend("    %-24s %d driver(s)%s" % (cl.name, len(cl.drivers), "   -> inout" if cl.tristate else "")
                   for cl in bidir[:20])
        if len(bidir) > 20:
            out.append("    ... %d more" % (len(bidir) - 20))
    warnings = list(circ.warnings)
    if sh is not None:
        warnings += ["router: %s at %s" % (text, pt) for pt, text in sh.drc[:10]]
    if warnings:
        out.append("")
        out.append("  Warnings:")
        out.extend("    - %s" % w[:150] for w in warnings[:40])
        if len(warnings) > 40:
            out.append("    ... %d more" % (len(warnings) - 40))
    return out


def hierarchy_lines(project):
    """The tree of the sheets as text."""
    depth, _ = hierarchy_depths(project)
    out = []
    for circ in project.sheet_list:
        st = circ.stats
        out.append("    %s%-30s %4d cells   in %d / out %d   loops %d" % (
            "    " * depth[circ.name], "%d %s" % (circ.order, circ.name), st["cells"], st["n_in"], st["n_out"],
            st["cycles"]))
    return out


def sheet_entry(circ, verify=None):
    """What goes into the JSON for one sheet."""
    sh, st = circ.sheet, circ.stats
    by_idx = {c.idx: c for c in circ.cells}
    lost, drc = sheet_problems(circ, verify)
    entry = {
        "sheet": circ.order, "name": circ.name, "parents": parents_of(circ),
        "cells": st["cells"], "logic": st["n_logic"], "state": st["n_state"], "subcircuits": st["n_blocks"],
        "gates": dict(st["gates"]), "gate_fanin": dict(st["gate_fanin"]), "plexers": dict(st["plexers"]),
        "memory": dict(st["memory"]), "blocks": dict(st["blocks"]),
        "signals": st["signals"], "buses": st["buses"], "inputs": st["n_in"], "outputs": st["n_out"],
        "levels": st["levels"], "logic_depth": st["depth"], "feedback_loops": st["cycles"],
        "loops": [sorted(set(by_idx[idx].name for idx in grp if idx in by_idx)) for grp in circ.loop_groups],
        "bidir_nets": [cl.name for cl in circ.clusters if cl.bidir],
        "warnings": list(circ.warnings)[:50],
        "input_signals": io_rows(circ, circ.input_pins, False),
        "output_signals": io_rows(circ, circ.output_pins, True),
    }
    if sh is not None:
        widths = net_widths(sh, circ)
        entry["layout"] = {"width": sh.width, "height": sh.height, "columns": sh.ncol, "bands": len(sh.bands),
                           "seconds": round(getattr(sh, "seconds", 0.0), 2)}
        entry["wiring"] = {"segments": len(sh.wires), "bus_segments": sum(1 for w in sh.wires if widths.get(w[2], 1) > 1),
                           "local_nets": sh.n_wire, "tunnels": sh.n_tunnel, "constants": sh.n_inline,
                           "named_instead_of_wired": len(sh.failed), "probes": len(sh.probes),
                           "router_notes": ["%s at (%d, %d)" % (text, pt[0], pt[1]) for pt, text in sh.drc][:50]}
    if verify is not None:
        entry["verification"] = {"identical": not lost and not drc, "different_nets": lost[:20],
                                 "wire_conflicts": ["%s: %s" % (d[1], d[2]) for d in drc[:20]]}
    return entry


def build_arg_parser():
    p = argparse.ArgumentParser(
        prog="LogisimTopoRouter.py",
        description="Topologically sort, route and document Logisim / Logisim-evolution schematics "
                    "(issue #1391): a re-routed .circ, pictures of every sheet, a declarative "
                    "Verilog netlist and the statistics.")
    p.add_argument("inputs", nargs="+", help="input .circ file(s)")
    p.add_argument("-o", "--output", default=None, help="output directory (default: next to the input file)")
    p.add_argument("--suffix", default="_topo", help="suffix of the generated files (default: _topo)")
    p.add_argument("--style", default=None, help="style JSON (default: next to this script)")
    p.add_argument("--atlas", action="store_true",
                   help="write the atlas sheet (hierarchy, totals, legend) even for a single-circuit project")
    p.add_argument("--circuit", action="append", default=None,
                   help="re-plan only this circuit (repeatable); the others are copied unchanged")
    p.add_argument("--no-route", action="store_true", help="analysis only: no .circ / .v / pictures")
    p.add_argument("--no-circ", action="store_true", help="do not write the re-routed .circ")
    p.add_argument("--no-verilog", action="store_true", help="do not write Verilog")
    p.add_argument("--verilog", default=None, help="Verilog output path (single input only)")
    p.add_argument("--no-png", action="store_true", help="do not render PNG pictures")
    p.add_argument("--png", action="store_true", help="render PNG pictures even when the style switches them off")
    p.add_argument("--png-scale", type=float, default=None, help="pixels per Logisim unit in the PNG")
    p.add_argument("--no-svg", action="store_true", help="do not write SVG pictures")
    p.add_argument("--svg", action="store_true", help="write SVG pictures even when the style switches them off")
    p.add_argument("--max-rows", type=int, default=None,
                   help="wrap a column into bands after this many rows (layout.max_rows; 0 = never)")
    p.add_argument("--routing", choices=("auto", "wires", "labels"), default=None,
                   help="routing.mode: wires = wire everything possible, labels = name everything possible")
    p.add_argument("--verify", action="store_true",
                   help="re-read the written .circ and compare its netlist with the input's")
    p.add_argument("--json", default=None, help="write the statistics as JSON here")
    p.add_argument("--quiet", action="store_true", help="only the summary")
    p.add_argument("-v", "--verbose", action="store_true", help="a traceback for every failure")
    p.add_argument("--version", action="version", version="LogisimTopoRouter " + __version__)
    return p


def load_project(path, style):
    """Read, classify and analyse a project; `project.sheet_list` is in sheet order."""
    project = Project(path)
    project.style = style
    project.health = Health()
    classify(project)
    for circ in project.circuits:
        circ.project = project
        build_netlist(circ, project, project.health)
    for circ in hierarchy_order(project):
        analyse_circuit(circ, project)
        name_circuit(circ, project)
    sheet_order(project)
    return project


def process_file(path, args, style):
    """One input file: analysis, layout and every output asked for; a dict for the console and
    the JSON (keys starting with "_" stay out of the JSON)."""
    result = {"file": path, "dialect": "", "circuits": [], "errors": [], "notes": [], "outputs": [],
              "pictures": []}
    try:
        project = load_project(path, style)
    except Exception as exc:                        # report, never crash
        result["errors"].append("cannot read %s: %s: %s" % (path, type(exc).__name__, exc))
        if args.verbose:
            traceback.print_exc()
        return result
    result["_project"] = project
    result["dialect"] = ("logisim-evolution " if project.dialect == "evolution" else "Logisim ") + (project.source or "")
    for name, err in sorted(project.load_errors.items()):
        result["errors"].append("library %s could not be loaded (%s)" % (name, err))
    wanted = set(args.circuit or [])
    missing = sorted(n for n in wanted if project.by_name.get(n) is None)
    if missing:
        result["errors"].append("no such circuit in %s: %s" % (os.path.basename(path), ", ".join(missing)))
    todo = [c for c in project.sheet_list if not wanted or c.name in wanted]
    for circ in project.sheet_list:                 # not selected: copied unchanged
        circ.sheet = None
    if not todo:
        result["errors"].append("no circuit to process in %s" % path)
        return result
    if project.health.inferred:
        result["notes"].append("ports of %d part(s) without a geometry model were read off the wiring (%s)" % (
            sum(project.health.inferred.values()),
            ", ".join("%s x%d" % kv for kv in sorted(project.health.inferred.items()))))

    # -- layout ---------------------------------------------------------------------------
    for circ in todo:
        t = time.time()
        try:
            if not args.no_route:
                circ.sheet = layout_circuit(circ, project, style)
                circ.sheet.seconds = time.time() - t
        except Exception as exc:
            result["errors"].append("circuit %s failed: %s: %s" % (circ.name, type(exc).__name__, exc))
            if args.verbose:
                traceback.print_exc()
    result["_sheets"] = [c for c in todo if c.sheet is not None or args.no_route]
    if args.no_route:
        result["circuits"] = [sheet_entry(c) for c in result["_sheets"]]
        return result

    # -- outputs ---------------------------------------------------------------------------
    base = os.path.splitext(os.path.basename(path))[0]
    out_dir = args.output or os.path.dirname(os.path.abspath(path))
    stem = base + args.suffix
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        result["errors"].append("cannot create %s: %s" % (out_dir, exc))
        return result
    verify = None
    result["_verify"] = None
    if not args.no_circ:
        out_circ = os.path.join(out_dir, stem + ".circ")
        try:
            write_circ(project, out_circ, style)
            result["outputs"].append(["routed schematic", out_circ])
            if args.verify:
                verify = verify_output(project, out_circ)
                result["_verify"] = verify
                result["verification"] = {"ok": verify["ok"], "circuits": verify["circuits"],
                                          "mismatched": [[n, m] for n, m in verify["mismatched"]],
                                          "wire_conflicts": [[d[0], "%s" % d[1], d[2]] for d in verify["drc"]]}
                if not verify["ok"]:
                    result["errors"].append("verification: %d sheet(s) of %s differ from their source" % (
                        len(set(n for n, _ in verify["mismatched"])), os.path.basename(path)))
        except Exception as exc:
            result["errors"].append("cannot write %s: %s: %s" % (out_circ, type(exc).__name__, exc))
            if args.verbose:
                traceback.print_exc()
    if not args.no_verilog:
        out_v = args.verilog or os.path.join(out_dir, stem + ".v")
        try:
            writer = VerilogWriter(project, style)
            writer.write(out_v, project.sheet_list)
            result["outputs"].append(["Verilog", out_v])
            result["verilog_warnings"] = list(writer.warn)[:50]
        except Exception as exc:
            result["errors"].append("cannot write %s: %s: %s" % (out_v, type(exc).__name__, exc))
            if args.verbose:
                traceback.print_exc()
    kinds = render_kinds(style, True if args.png else (False if args.no_png else None),
                         True if args.svg else (False if args.no_svg else None))
    if not args.no_circ and kinds:
        try:
            result["pictures"] = render_project(project, style, stem, out_dir, kinds,
                                                {"source": path, "title": base}, atlas=args.atlas)
        except Exception as exc:
            result["errors"].append("cannot draw the pictures: %s: %s" % (type(exc).__name__, exc))
            if args.verbose:
                traceback.print_exc()
    result["circuits"] = [sheet_entry(c, verify) for c in result["_sheets"]]
    return result


def print_result(res, quiet):
    """The report of one input file on the console."""
    print("")
    print("### %s%s" % (res["file"], "   (%s)" % res["dialect"] if res.get("dialect") else ""))
    for err in res["errors"]:
        print("  ERROR: %s" % err)
    for note in res["notes"]:
        print("  note : %s" % note)
    if not quiet:
        for circ in res["_sheets"]:
            for line in report_sheet(circ, res.get("_verify")):
                print(line)
        if len(res["_sheets"]) > 1:
            print("")
            print("  Hierarchy (parents before children):")
            for line in hierarchy_lines(res["_project"]):
                print(line)
    v = res.get("verification")
    if v is not None:
        print("")
        print("  Verification: %d sheet(s), %s" % (
            v["circuits"], "all identical to the source" if v["ok"] else
            "%d differ, %d wire conflict(s)" % (len(v["mismatched"]), len(v["wire_conflicts"]))))
    for name, path in res["outputs"]:
        print("  %-18s %s" % (name, path))
    if res["pictures"]:
        print("  %-18s %d file(s): %s ... %s" % ("pictures", len(res["pictures"]),
                                                 os.path.basename(res["pictures"][0]),
                                                 os.path.basename(res["pictures"][-1])))
    for w in res.get("verilog_warnings", [])[:10]:
        print("  Verilog warning: %s" % w)


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")    # a name the console cannot show must not stop the run
    except (AttributeError, ValueError):
        pass
    style = load_style(args.style)
    if args.png_scale:
        style["png"]["scale"] = max(0.1, float(args.png_scale))
    if args.max_rows is not None:
        style["layout"]["max_rows"] = max(0, int(args.max_rows))
    if args.routing:
        style["routing"]["mode"] = args.routing
    results = []
    for path in args.inputs:
        try:
            results.append(process_file(path, args, style))
        except Exception as exc:                    # a bug must not eat the results of the other files
            if args.verbose:
                traceback.print_exc()
            results.append({"file": path, "circuits": [], "errors": ["internal error: %s: %s" % (
                type(exc).__name__, exc)], "notes": [], "outputs": [], "pictures": [], "_sheets": []})
    rows = []
    for res in results:
        print_result(res, args.quiet)
        for entry in res["circuits"]:
            lay = entry.get("layout") or {}
            rows.append([os.path.basename(res["file"]), entry["name"], entry["cells"], entry["signals"],
                         entry["levels"], entry["feedback_loops"], entry["inputs"], entry["outputs"],
                         lay.get("width", "-"), lay.get("height", "-")])
    print("")
    print("Summary")
    for line in _table(rows, ["file", "circuit", "cells", "signals", "levels", "loops", "in", "out", "width", "height"]):
        print(line)
    if args.json:
        clean = [{k: v for k, v in res.items() if not k.startswith("_")} for res in results]
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2, sort_keys=True, default=str)
        print("  %-18s %s" % ("statistics", args.json))
    return 1 if any(r["errors"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
