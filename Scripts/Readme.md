# Scripts

Various scripts, to automate the chip researcher's activities.

## APU_DAC_Generator

APU DAC table generator, separately for AUX A/B channels.

Produced by simple calculations based on the internal resistance of the APU DAC transistors and external resistance on the motherboard.

|![auxa](auxa.jpg)|![auxb](auxb.jpg)|
|---|---|

:warning: A simplified FET model with linear resistance is used. Actually there is some tricky formula with cubic relationship to input voltage, but for low voltages this will do.

To run:
```
python3 APU_DAC_Generator.py
```

## bin2hex

A script to convert a binary file into HEX Logisim format (+modified version that works with 32-bit data).

## TopoShredder

A script for slicing the topology/tran pictures into small pieces. I'm tired of doing it by hand every time.

To run:
```
python3 TopoShredder.py -apu
python3 TopoShredder.py -ppu
```

## LogisimTopoRouter

A script for topological sorting (re-planning) of Logisim / Logisim-evolution schematics (issue #1391).

It reads a `.circ` project (Logisim 2.7.1 and logisim-evolution files), rebuilds its netlist and re-plans every
schematic it contains:

* a **re-routed `.circ`**: primary inputs on the left, primary outputs on the right, the cells in one column per
  logic level (all facing east); a column that gets too high is wrapped into bands. Nets between neighbouring
  levels are drawn as wires by a maze router, everything else becomes a **named net** - a Logisim tunnel with the
  net name at every pin, like the net names next to the pins in Xilinx PlanAhead. Buses keep their width (splitters
  are placed where a bus is tapped or assembled), constants, power and ground are drawn at the pins they feed,
  probes are kept, the custom appearance of a sub-circuit is kept, and so are the circuits the project loads from
  other files (`file#...` libraries). A project with several circuits becomes an **atlas** of sheets;
* **pictures** of every sheet in a Xilinx PlanAhead-like style (PNG and SVG): a framed page with reference zones
  and a title block, level headers, Logisim's gate shapes, boxes with their port names, buses thicker than wires,
  net name tags. A sheet too large for one picture is cut into pages in the channels between the columns; a
  project with several sheets also gets an **atlas page** (hierarchy, totals, legend);
* a **declarative Verilog** netlist (one module per Logisim circuit, the cells in the order they have on the
  sheet) with a small primitive library;
* **statistics** on the console: cells by type, the gate histogram, the feedback loops (per sheet), the input and
  output signal tables with their fan-out and drivers, bidirectional nets, and - with `--verify` - the proof that
  the written `.circ` has the netlist of the source.

To run:
```
python3 LogisimTopoRouter.py 6502.circ                       # -> 6502_topo.circ, .v, .png, .svg
python3 LogisimTopoRouter.py Logisim/2C0x_PPU.circ -o out/   # 2C0x_PPU_topo_<sheet>.png/.svg + 2C0x_PPU_topo_atlas.png
python3 LogisimTopoRouter.py 6502.circ --no-route            # analysis only
python3 LogisimTopoRouter.py Logisim/PPU_Evo.circ --verify --json stats.json
```

Options that matter:

| option | meaning |
|---|---|
| `-o DIR` | where to put the generated files (default: next to the input) |
| `--circuit NAME` | re-plan only the named circuit (repeatable); the others are copied unchanged |
| `--atlas` | write the atlas page even for a single-circuit project |
| `--no-route` | analysis only (no `.circ` / `.v` / pictures) |
| `--no-circ`, `--no-verilog`, `--verilog FILE` | skip the re-routed `.circ` / the Verilog, or name the `.v` file |
| `--no-png`, `--no-svg` (`--png`, `--svg`) | skip (force) the PNG / SVG pictures |
| `--png-scale N` | pixels per Logisim grid unit in the PNG (default 2) |
| `--max-rows N` | wrap a column into bands after N rows (`layout.max_rows`, 0 = never) |
| `--routing MODE` | `auto`, `wires` (wire as much as possible) or `labels` (name as much as possible) |
| `--verify` | re-read the written `.circ` and compare its netlist with the input's |
| `--json FILE` | machine readable statistics (per sheet: cells, gates, loops, I/O tables, wiring, verification) |
| `--style FILE` | style JSON (default `LogisimTopoRouter.style.json` next to the script) |
| `--quiet`, `-v` | only the summary / a traceback for every failure |

The graphical style lives in `LogisimTopoRouter.style.json`: the sheet frame and title block (`sheet`), the
spacing and the band wrapping (`layout`: `column_gap`, `row_gap`, `band_gap`, `max_rows`), how much is wired
(`routing`: a net is wired when it spans at most `max_row_span` rows and `max_column_span` columns; ports wider
than `bus_wire_max` bits get net names instead of a cable; `max_detour` and `search_limit` bound the router), the
symbols, the colours, the texts, the picture limits (`png`: `scale`, `max_dimension`, `max_pixels`, `min_scale`,
`page_overlap`), SVG, the Verilog options and the pin pairs that stand for one external bidirectional bus. Every
key is explained in the `_doc` section of the file; keys the tool does not know are ignored. Copy the file, edit
it and pass it with `--style`.

Notes on the implementation (verified against the Logisim 2.7.1 and logisim-evolution 3.8.0 sources):

* both dialects write `<project version="1.0" source="...">`; the dialect is discriminated by `source=`, and the
  generated file keeps the dialect of its input (a splitter's `spacing` attribute, for example, only exists in
  logisim-evolution);
* a crossing never connects; a wire end or a pin lying on a wire does - Logisim itself cuts every wire
  there (`WireRepair`, run after the file is loaded), the netlist builder does the same, and the written
  wires are already cut;
* pin geometry comes from the real Logisim formulas (gates, wiring, plexers, arithmetic, memory, I/O); a
  sub-circuit box is taken from the referenced circuit's appearance (`<appear>` with its `circ-port` /
  `circ-anchor` entries, the anchor's facing included), so that a sub-circuit's pins land exactly where Logisim
  expects them; the pins of a re-planned circuit keep their facing and their order, so the symbols in the parent
  sheets do not change; anything unknown falls back to reading the pins off the drawing;
* the layout is a planner, not a painter: every cell knows what hangs off its pins (tunnels, splitters, constants)
  before the rows and columns are assigned - neighbouring 1-bit ports that read one bus get a single splitter
  with its ends on the pins - the router works on a 10-unit grid with rip-up and reroute, and whatever it cannot
  place within its budget ends up as a named net - the console says how many;
* **Logisim has no bidirectional (Bidir) ports.** A net that carries both an external input pin and an internal
  driver (i.e. one that would need an `inout` in Verilog) is reported, and in the Verilog the `X_in` / `X_out` pin
  pairs whose output is driven by tri-state elements become one `inout` port (the others stay split);
* `--verify` re-parses the written file and compares its netlist with the input's. All twelve projects in this
  repository (6502, 2C02/6538, 2A03, the `Logisim/Evolution` variants, `NMOS_CheatSheet` - 535 circuits in total)
  round-trip with an identical netlist, and the result is reproducible: the same input and style give the
  same `.circ` and `.v`;
* sheets can be very wide: the columns are folded automatically (`layout.max_rows`) to keep a usable aspect
  ratio, and pictures that would exceed `png.max_dimension` / `png.max_pixels` are cut into pages (down to
  `png.min_scale`, then cut).

Example (the `AOI` sheet of `Logisim/NMOS_CheatSheet.circ`):

![LogisimTopoRouter example](LogisimTopoRouter_example.png)
