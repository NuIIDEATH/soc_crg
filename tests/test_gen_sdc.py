"""CDC timing contract for generated block, mode and stitched SDC files."""
import contextlib
import io
import itertools
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from crg_gen import main
from crg_tool.yaml_io import load_yaml
from crg_tool.schema import load_crg_spec, SpecValidationError

SPEC = """schema_version: "2.0"
config:
  module_name: crossing
  crg_role: TOP
  subsys_name: SYS
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 3
clk_sources:
  - name: osc
    src_type: OSC
    freq_mhz_max: 100
    async_group: slow
  - name: pll_fast
    src_type: PLL
    freq_mhz_max: 2000
    async_group: fast
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: SYS
    clk_name: clk_apb
    clk_src: osc
    export_port: true
  - subsystem: SYS
    clk_name: clk_data
    clk_src: pll_fast
    div_type: INT
    div_ratio: "2-8 4"
    export_port: true
  - subsystem: SYS
    clk_name: clk_grouped
    clk_src: pll_fast
    div_type: SYNC_ICG
    div_ratio: "2-8 4"
    sync_group: fast_group
    icg_mode: SW_ON
    export_port: true
  - subsystem: SYS
    clk_name: clk_enable
    clk_src: pll_fast
    div_type: CLKEN
    div_ratio: "2-8 4"
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: SYS
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
"""


class TestCdcTiming(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.yaml = self.root / "input.yaml"
        self.yaml.write_text(SPEC)

    def generate(self, *args, inputs=None, dialect="cadence", view="standalone", mode="default"):
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(main([*map(str, inputs or [self.yaml]), "-o", str(self.root), *args]), 0,
                             log.getvalue())
        if not inputs:
            tag = "default" if mode == "default" else f"mode_{mode.lower()}"
            return (self.root / f"sdc/{dialect}/modes/crossing_{tag}_{view}.sdc").read_text()

    def test_divider_waveforms_and_capture_cells(self):
        for mode, ratio, expected in (("SYNC_ICG", "2-8 4", "-edges {1 2 5}"),
                                      ("SYNC_50DUTY", "2-8 4", "-divide_by 2"),
                                      ("SYNC_ICG", "1-8 4", "-divide_by 1")):
            with self.subTest(mode=mode, ratio=ratio):
                self.yaml.write_text(SPEC.replace("SYNC_ICG", mode).replace("2-8 4", ratio))
                standalone = self.generate()
                core = (self.root / "sdc/cadence/modes/crossing_default_core.sdc").read_text()
                self.assertIn("/u_clk_data/div_latched_q*", standalone)
                structural = next(self.root.rglob("*_vc_cdc.sdc")).read_text()
                for view in (standalone, core, structural):
                    for name, waveform in (("clk_data", "-divide_by " + ratio[0]), ("clk_grouped", expected)):
                        lines = [l for l in view.splitlines() if "create_generated_clock" in l and "u_anchor_" + name in l]
                        self.assertTrue(lines, name)
                        for line in lines:
                            self.assertIn(waveform, line)

    def test_inline_budgets(self):
        s = self.generate()
        self.assertIn("set_clock_groups -asynchronous -allow_paths", s)
        self.assertIn("set_max_delay 20.0 -ignore_clock_latency", s)
        self.assertNotIn("-datapath_only", s)
        self.assertIn("-through $_data -to $_sync_pins", s)
        self.assertIn("set _sync_cell [get_cells", s)
        self.assertEqual(s.count("-from $_mb_src -to $_mb_dst"), 3)
        for inst in ("u_sync_load_tgl", "u_sync_upd_tgl", "u_sync_sw_en", "u_sync_div_ack_clk_data"):
            self.assertIn(inst + "/d_async", s)
        for sep in (".", "/"):
            self.assertIn(r"gen_ch_cnt\[0\]" + sep + "div_latched_q*", s)
        self.assertIn("sync_ff0_q_reg", s)
        self.assertIn("u_sync_cell", s)
        for pattern in ("gen_sync_bit*/sync_ff0_q_reg*", "gen_sync_bit*sync_ff0_q_reg*",
                        "gen_sync_bit*/gen_rst*/u_sync_cell", "gen_sync_bit*gen_rst*.u_sync_cell"):
            self.assertIn(pattern, s)
        self.assertNotIn("gen_extra_asic", s)
        self.assertNotIn("u_sync_hw_req", s)

    def test_input_pin_filter_fallback(self):
        self.generate()
        expected_filters = {
            "synopsys": "pin_direction == in && is_clock_pin == false",
            "cadence": "direction == in && is_clock == false",
            "vivado": "DIRECTION == IN && !IS_CLOCK",
        }
        for dialect, filt in expected_filters.items():
            view = (self.root / f"sdc/{dialect}/modes/crossing_default_standalone.sdc").read_text()
            self.assertNotIn("proc _crg_sync_in_pins", view)
            self.assertNotIn("-to $_sync_cell", view)
            self.assertIn(f'-filter "{filt}"', view)
            self.assertIn("-through $_data -to $_sync_pins", view)
            tcl, calls = self.interpreter(fpga=(dialect == "vivado"))
            tcl.eval(f"""
                proc get_pins {{args}} {{
                    if {{[lsearch -exact $args -of_objects] < 0}} {{return [lindex $args end]}}
                    if {{[lindex $args end] ne "{filt}"}} {{error "unsupported attribute"}}
                    return mapped/D
                }}
            """)
            tcl.eval(view)
            sync = [c for c in calls if c[0] == "set_max_delay" and "-through" in c]
            self.assertTrue(sync, dialect)
            self.assertTrue(all(c[-1] == "mapped/D" for c in sync), dialect)

    def test_recovery_and_exclusive_branches(self):
        self.yaml.write_text(SPEC.replace("src_type: PLL", "src_type: PLL\n    has_lock: true")
                             .replace("reset_tree:", """  - subsystem: SYS
    clk_name: clk_mux_out
    clk_src: osc,pll_fast
    mux_type: GF_MUX
    sta_mux_policy: EXPAND
    div_type: INT
    div_ratio: "2"
    export_port: true
reset_tree:"""))
        s = self.generate("--cdc-strict-audit")
        self.assertNotIn("u_sync_dead_ch0", s)
        self.assertNotIn("u_sync_dead_i", s)
        self.assertIn("u_sync_sel_match", s)
        self.assertIn("u_sync_en_vec", s)
        self.assertIn("u_sync_pll_lock_sync_pll_fast", s)
        for pin in ("u_sync_en_rst/rst_in_n", "u_ch_dead_mask/clk1", "dead_clr_force_n_q"):
            self.assertNotIn(pin, s)
        manifest = load_yaml((self.root / "sdc/crossing_sdc_manifest.yaml").read_text())
        branches = manifest["default_view"]["exclusive_pairs"][0]["branches"]
        self.assertEqual(len(branches), 2)
        self.assertTrue(all(len(branch) >= 2 for branch in branches))
        structural = next(self.root.rglob("crossing_vc_cdc.sdc")).read_text()
        self.assertNotIn("-physically_exclusive", structural)
        for branch in branches:
            for clock in branch:
                self.assertRegex(structural, r"-group .*\b" + re.escape(clock) + r"\b")
        tcl, calls = self.interpreter()
        tcl.eval(s)
        groups = [c for c in calls if c[0] == "set_clock_groups" and "-physically_exclusive" in c]
        self.assertTrue(groups)
        self.assertFalse(any("dead_clr_force_n_q" in str(c) for c in calls))
        self.yaml.write_text(self.yaml.read_text().replace("EXPAND", "LOCK_FIRST"))
        locked = self.generate()
        self.assertIn("u_ch_icg/clk_in", locked)
        self.assertNotIn("u_clk_mux_out_mux/clk_in", locked)
        for path in (
            self.root / "sdc/cadence/modes/crossing_default_core.sdc",
            self.root / "sdc/cadence/dft_modes/crossing_dft_atspeed_capture.sdc",
            self.root / "sdc/crossing_vc_cdc.sdc",
        ):
            self.assertRegex(path.read_text(), r"set_sense -type clock -stop_propagation .*u_ch_icg/clk_in")
        syn_core = (self.root / "sdc/synopsys/modes/crossing_default_core.sdc").read_text()
        self.assertRegex(syn_core, r"set_clock_sense -stop_propagation .*u_ch_icg/clk_in")

    def test_reference_and_cause_only_sources(self):
        self.yaml.write_text(SPEC.replace("  - name: pll_fast", """  - name: osc_ref
    src_type: OSC
    freq_mhz_max: 25
  - name: pll_fast
    ref_clk: osc_ref""").replace("clock_tree:", """  - name: ext_n
    src_type: EXT
    active_low: true
  - name: wdt_n
    src_type: WDT
    active_low: true
clock_tree:"""))
        self.generate()
        top = (self.root / "rtl/crossing.sv").read_text()
        resets = (self.root / "rtl/crossing_rst_tree.sv").read_text()
        clocks = (self.root / "rtl/crossing_clk_tree.sv").read_text()
        self.assertNotIn("u_dft_scan_mux_osc_ref", clocks)
        for name in ("ext_n", "wdt_n"):
            self.assertIn(name, top)
            self.assertNotIn(name, resets)
        self.assertIn("u_rst_cause", top)

    def test_invalid_spec_does_not_export(self):
        self.yaml.write_text(SPEC.replace("clk_src: pll_fast", "clk_src: missing"))
        export = self.root / "export"
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            result = main([str(self.yaml), "--check-only", "--export-yaml", str(export),
                           "--export-xlsx", str(export)])
        self.assertNotEqual(result, 0)
        self.assertFalse(export.exists())

    def test_cold_group_and_shadow_fanout(self):
        self.yaml.write_text(SPEC.replace("subsystem: SYS", "subsystem: AON")
                             .replace("SYNC_ICG", "SYNC_50DUTY"))
        s = self.generate()
        self.assertIn("u_clk_data/div_latched_q*", s)
        self.assertIn(r"gen_ch_cnt\[0\].div_latched_q*", s)
        self.assertIn(r"gen_ch_cnt\[0\]/div_latched_q*", s)
        rtl = (self.root / "rtl/crossing.sv").read_text()
        self.assertNotIn("warm_rst_resync_pulse", rtl)
        sva = (self.root / "dv/crossing_sva.sv").read_text()
        self.assertRegex(sva, r"\.tgl_rst_n\s*\(por_rst_apb_sync_n\)")
        self.assertIn("if (!por_rst_apb_sync_n) div_swmod_d1_clk_data_q", rtl)

    def test_same_source(self):
        self.yaml.write_text(SPEC.replace("clk_src: pll_fast", "clk_src: osc"))
        s = self.generate()
        self.assertNotRegex(s, r"(?m)^_crg_set_cdc_max_delay |^set _mb_src ")
        self.assertNotIn("u_sync_load_tgl/d_async", s)
        self.assertNotRegex(s, r"(?m)^    \{[^}]*clk_apb[^}]*\} \{[^}]*clk_data")

    def test_options_and_round_trip(self):
        stale = self.root / "sdc/crossing_cdc_skew.sdc"
        stale.parent.mkdir()
        stale.touch()
        for args in [("--strict-async-groups",), ("--cdc-constraint-mode", "strict-async")]:
            s = self.generate(*args)
            self.assertFalse(stale.exists())
            self.assertIn("set_clock_groups -asynchronous", s)
            self.assertNotIn("-allow_paths", s)
            self.assertNotIn("set_max_delay", s)
        for args in [("--cdc-strict-audit",), ("--cdc-default-max-delay", "0.0")]:
            self.assertIn("set_max_delay 0.0 -ignore_clock_latency", self.generate(*args))
        self.yaml.write_text(SPEC.replace("config:", """config:
  cdc_target_flow: fpga
  cdc_default_max_delay: 12
  cdc_sync_margin: 0.6
  cdc_constraint_mode: strict-async"""))
        self.assertNotIn("set_max_delay", self.generate())
        s_viv = self.generate("--cdc-constraint-mode", "layered", "--export-yaml", str(self.root),
                              "--export-xlsx", str(self.root), dialect="vivado")
        self.assertIn("set_max_delay 12.0 -datapath_only", s_viv)
        self.assertNotIn("set_false_path -hold", s_viv)
        self.assertNotIn("-ignore_clock_latency", s_viv)
        for ext in ("xlsx", "yaml"):
            cfg = load_crg_spec(self.root / f"crossing.{ext}").config
            self.assertEqual((cfg.cdc_constraint_mode, cfg.cdc_target_flow, cfg.cdc_sync_margin,
                              cfg.cdc_default_max_delay), ("strict-async", "fpga", 0.6, 12.0))
        for key, val in (("sync_margin", 0), ("sync_margin", 1.1), ("default_max_delay", -1),
                         ("constraint_mode", "bad"), ("target_flow", "bad")):
            self.yaml.write_text(SPEC.replace("config:", f"config:\n  cdc_{key}: {val}"))
            with self.assertRaises(SpecValidationError):
                load_crg_spec(self.yaml)

    def test_exclusive_and_bidirectional_coverage(self):
        self.generate(inputs=[ROOT / "examples/top_crg.xlsx", *sorted((ROOT / "examples").glob("subsys*.xlsx"))])
        paths = list(self.root.rglob("cadence/modes/*_standalone.sdc"))
        self.assertGreater(len(paths), 5)
        for path in paths:
            s = path.read_text()
            domains = re.findall(r"(?m)^set CRG_DOM_\S+ \[list (.*?)\]", s)
            expected = {(a, b) for x, y in itertools.permutations(domains, 2)
                        for a in x.split() for b in y.split()}
            tcl, calls = self.interpreter()
            tcl.eval(s)
            actual = set()
            layer = []
            holds = []
            for cmd in calls:
                if cmd[0] == "set_clock_groups":
                    groups = [tcl.splitlist(cmd[i+1]) for i, token in enumerate(cmd) if token == "-group"]
                    pairs = {(a,b) for x,y in itertools.permutations(groups, 2) for a in x for b in y}
                    if any("_exclusive" in token for token in cmd):
                        expected -= pairs
                    elif "-allow_paths" in cmd:
                        self.assertFalse(actual & pairs)
                        actual.update(pairs)
                if (cmd[0] == "set_max_delay" and cmd[1] == "20.0") or "-hold" in cmd:
                    target = layer if cmd[0] == "set_max_delay" else holds
                    target.extend(itertools.product(tcl.splitlist(cmd[cmd.index("-from")+1]),
                                                    tcl.splitlist(cmd[cmd.index("-to")+1])))
            self.assertEqual(expected, actual, path)
            self.assertCountEqual(layer, expected, path)
            self.assertCountEqual(holds, expected, path)

    def test_logical_exclusion_and_mixed_mux(self):
        self.yaml.write_text(SPEC + """clock_groups:
  - group_name: no_overlap
    relation: LOGICAL_EXCL
    groups:
      - [clk_apb]
      - [pll_fast]
""")
        s = self.generate()
        self.assertIn("-logically_exclusive", s)
        self.assertNotIn("div_tx_buf_", s)
        self.assertNotIn("u_sync_load_tgl/d_async", s)
        self.generate(inputs=[ROOT / "examples/subsys_cpu_crg.xlsx"])
        cpu = (self.root / "sdc/cadence/modes/cpu_subsys_crg_default_standalone.sdc").read_text()
        self.assertIn("Retain synchronous setup on mixed capture clocks", cpu)
        self.assertIn("set _sync_cell", cpu)

    def interpreter(self, *, fpga=False):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl unavailable")
        tcl = tkinter.Tcl()
        calls = []
        for cmd in ("create_clock", "create_generated_clock", "set_case_analysis", "set_clock_sense", "set_sense",
                    "set_false_path", "set_input_delay", "set_output_delay", "set_clock_groups", "set_max_delay"):
            tcl.createcommand(cmd, lambda *args, cmd=cmd: calls.append((cmd, *args)) or "")
        tcl.eval("""
            foreach cmd {get_ports get_clocks get_cells} {
                proc $cmd {args} {return [lindex $args end]}
            }
            proc get_pins {args} {
                set idx [lsearch -exact $args -of_objects]
                if {$idx >= 0} {
                    set objs [lindex $args [expr {$idx + 1}]]
                    if {[llength $objs] == 0} { return {} }
                    return $objs
                }
                return [lindex $args end]
            }
            proc all_clocks {} {return {clk vclk_async_rst}}
            proc remove_from_collection {items excluded} {return [lsearch -all -inline -not -exact $items $excluded]}
            proc sizeof_collection {value} {return [llength $value]}
            proc get_object_name {value} {return $value}
            proc foreach_in_collection {var items body} {uplevel 1 [list foreach $var $items $body]}
        """)
        if fpga:
            tcl.eval("""
                rename sizeof_collection {}
                rename remove_from_collection {}
                proc get_pins {args} {
                    set idx [lsearch -exact $args -of_objects]
                    if {$idx >= 0} {
                        set objs [lindex $args [expr {$idx + 1}]]
                        if {[llength $objs] == 0} { error "Common 17-55: empty -of_objects" }
                        return $objs
                    }
                    return [lindex $args end]
                }
                proc get_cells {args} {
                    set pos {}
                    set i 0
                    while {$i < [llength $args]} {
                        set a [lindex $args $i]
                        if {$a eq "-filter"} {
                            incr i
                            set filter [lindex $args $i]
                            if {[string match "NAME =~ *" $filter]} {return $filter}
                            if {$filter ne "IS_SEQUENTIAL"} {error "Unexpected cell filter $filter"}
                        } elseif {$a ne "-quiet"} {
                            lappend pos $a
                        }
                        incr i
                    }
                    return [lindex $pos end]
                }
            """)
        return tcl, calls

    def test_fpga_layered_views(self):
        specs = sorted(p for p in (ROOT / "examples").glob("*.xlsx") if not p.name.startswith("~$"))
        self.generate("--cdc-target-flow", "fpga", inputs=specs)
        structural = list(self.root.rglob("*_vc_cdc.sdc"))
        self.assertEqual(len(structural), 5)
        for path in structural:
            with self.subTest(structural=path.name):
                view = path.read_text()
                for token in ("-filter {NAME !=", "[llength ", "IS_SEQUENTIAL", "-datapath_only"):
                    self.assertNotIn(token, view)
                if "vclk_async_rst" in view:
                    self.assertIn("remove_from_collection [all_clocks] [get_clocks vclk_async_rst]", view)
                if path.name == "soc_full_vc_cdc.sdc":
                    self.assertIn("remove_from_collection", view)
                    self.assertIn("[sizeof_collection ", view)
                    self.assertNotIn("set_false_path -through", view)
                tcl, _ = self.interpreter()
                tcl.eval(view)
        vivado_paths = list(self.root.rglob("vivado/**/*.sdc"))
        self.assertGreaterEqual(len(vivado_paths), 30)
        for path in vivado_paths:
            with self.subTest(view=path.name):
                view = path.read_text()
                self.assertIn("read_xdc -unmanaged", view)
                self.assertNotIn("is_sequential == true", view)
                for token in ("sizeof_collection", "remove_from_collection", "-allow_paths",
                              "-ignore_clock_latency", "set_clock_sense", "set_sense", "set_false_path -hold"):
                    self.assertNotIn(token, view)
                self.assertNotRegex(view, r"set_clock_groups\s+-asynchronous")
                tcl, calls = self.interpreter(fpga=True)
                tcl.eval(view)
                for call in calls:
                    if call[0] == "set_clock_groups" and "-asynchronous" in call:
                        self.assertIn("grp_async_rst", call)
                    if call[0] == "set_max_delay":
                        self.assertIn("-datapath_only", call)
                if path.name == "soc_full_default_standalone.sdc":
                    self.assertIn('-filter "IS_SEQUENTIAL"', view)
                    self.assertTrue(any(c[0] == "set_max_delay" for c in calls))
                    self.assertTrue(any("-physically_exclusive" in c for c in calls))
        for path in self.root.rglob("*_dont_touch.tcl"):
            tcl, calls = self.interpreter(fpga=True)
            tcl.createcommand("set_property", lambda *args: calls.append(args) or "")
            tcl.eval(path.read_text())
            self.assertTrue(any(c[:2] == ("KEEP_HIERARCHY", "TRUE") for c in calls))
            if path.name == "soc_full_dont_touch.tcl":
                patterns = [c[-1] for c in calls if c[0] == "KEEP_HIERARCHY"]
                for scope, gate in (("gen_gf_n", "u_ch_icg"), ("gen_sync_icg", "u_sync_icg"),
                                    ("gen_sync_50duty", "u_sync_out_icg")):
                    for sep in ("/", "."):
                        target = sep.join((scope, "gen_ch*", gate))
                        self.assertTrue(any(target in pat for pat in patterns), target)

    def test_warm_reset_retained_status(self):
        from crg_tool.yaml_io import dump_yaml
        data = load_yaml(SPEC)
        data["clk_sources"][1]["has_lock"] = True
        for subsystem in ("AON", "SYS"):
            name = subsystem.lower()
            data["clock_tree"].append(dict(subsystem=subsystem, clk_name="clk_" + name, clk_src="osc",
                                           icg_mode="SW_ON", export_port=True))
            data["reset_tree"].append(dict(subsystem=subsystem, rst_name=f"rst_{name}_n", rst_src="por_rst_n",
                                           sync_clk="clk_" + name, rst_mode="CBC_ASYNC", sw_rst="SW_REL", export_port=True))
        self.yaml.write_text(dump_yaml(data))
        self.generate()
        rtl = (self.root / "rtl/crossing.sv").read_text()
        for signal in ("pll_lock_sync_pll_fast", "cbc_busy_rst_aon_n", "cbc_sw_ack_rst_aon_n",
                       "cbc_busy_rst_sys_n", "cbc_sw_ack_rst_sys_n"):
            reset = "rst_apb_n" if signal.endswith("sys_n") else "por_rst_apb_sync_n"
            inst = rtl.split(f") u_sync_{signal} (", 1)[1].split(");", 1)[0]
            self.assertRegex(inst, rf"\.rst_n\s*\({reset}\)", signal)

    def test_disabled_mux_subset(self):
        from crg_tool.graph import analyze_crg
        from crg_tool.yaml_io import dump_yaml
        data = load_yaml(SPEC)
        data["modes"] = [dict(name="SLEEP", voltage_mv=850)]
        for name in ("g1", "g2"):
            data["clock_tree"].append(dict(subsystem="SYS", clk_name=name, clk_src="pll_fast",
                                           icg_mode="SW_ON", modes={"SLEEP": "OFF"}, export_port=True))
        mux = dict(subsystem="SYS", clk_name="selected", clk_src="osc,g1,g2", mux_type="GF_MUX",
                   export_port=True)
        data["clock_tree"].append(mux)
        for policy in ("EXPAND:g1,g2", "LOCK:g1"):
            mux["sta_mux_policy"] = policy
            self.yaml.write_text(dump_yaml(data))
            mode = analyze_crg(load_crg_spec(self.yaml)).resolved_modes[0]
            self.assertIn("selected", mode.gated_off)
            self.assertEqual(mode.clk_freqs["selected"], 0)
            self.assertNotIn("selected", mode.mux_locks)

    def test_runtime_period_and_domain_lineage(self):
        self.yaml.write_text(SPEC.replace("src_type: PLL",
            "src_type: LOCAL_PLL\n    has_lock: true\n    source_pin: u_pll/OUT"))
        core = self.generate(view="core")
        self.assertIn("CRG_BLK_HIER_PREFIX", core)
        self.assertIn("# @crg_preamble_begin", core)
        self.assertIn("# @crg_epilogue", core)
        meta = load_yaml((self.root / "sdc/crossing_sdc_manifest.yaml").read_text())
        self.assertEqual(meta["schema_version"], "1.2")
        self.assertEqual(meta["hier_scope"], "crg_inst")
        self.assertEqual(meta["clock_inputs"][1]["source_pin_scope"], "block_pin")
        dv = meta["default_view"]
        self.assertAlmostEqual(dv["clock_periods_ns"]["pll_fast"], 0.5, delta=1e-4)
        self.assertAlmostEqual(dv["output_periods_ns"]["clk_data"], 1.0, delta=1e-4)
        self.assertEqual(dv["clken_parent_clocks"]["clk_enable"], ["pll_fast"])
        self.assertEqual(dv["clken_ratios"]["clk_enable"], 2)
        self.assertEqual(dv["domains"]["fast"], ["pll_fast", "clk_data", "clk_grouped"])
        tcl, calls = self.interpreter()
        tcl.eval("set CRG_HIER_PREFIX u_crg; set CRG_BLK_HIER_PREFIX u_blk")
        tcl.eval(core)
        self.assertTrue(any(c[0] == "create_clock" and c[-1] == "u_blk/u_pll/OUT" for c in calls))
        self.assertEqual(tcl.eval("info exists _crg_hp"), "0")

    def test_portable_switch_and_defer(self):
        import shutil
        from crg_tool.yaml_io import dump_yaml
        from verify_artifacts import verify
        data = load_yaml(SPEC)
        data["modes"] = [dict(name="TURBO", voltage_mv=900), dict(name="LP", voltage_mv=650)]
        data["clk_sources"][1]["async_group"] = "slow"
        data["clock_groups"] = [dict(group_name="cut", relation="ASYNC", groups=[["osc"], ["pll_fast"]])]
        data["clock_tree"][-1].update(div_ratio="1-8 4", icg_mode="SW_ON_HW", modes=dict(TURBO="/4", LP="OFF"))
        data["clock_tree"].extend([
            dict(subsystem="SYS", clk_name="clk_aux", clk_src="pll_fast", icg_mode="SW_ON",
                 modes=dict(LP="OFF"), export_port=True),
            dict(subsystem="SYS", clk_name="clk_mix", clk_src="osc,clk_aux", mux_type="GF_MUX",
                 sta_mux_policy="EXPAND", export_port=True),
        ])
        self.yaml.write_text(dump_yaml(data))
        from crg_tool.gen_rdl import _resolve_peakrdl_env
        csr = ["--run-peakrdl"] if _resolve_peakrdl_env() is not None else []
        turbo_core = self.generate(*csr, view="core", mode="TURBO")
        lp_core = (self.root / "sdc/cadence/modes/crossing_mode_lp_core.sdc").read_text()
        if csr:
            self.assertEqual(verify(self.root, tool="verilator" if shutil.which("verilator") else "none")[0], 1)
        self.assertNotIn("CRG_BLK_HIER_PREFIX", turbo_core)
        self.assertNotIn("ratio=/1,", turbo_core)
        self.assertIn("set_multicycle_path 3 -hold", turbo_core)
        meta = load_yaml((self.root / "sdc/crossing_sdc_manifest.yaml").read_text())
        self.assertEqual(meta["schema_version"], "1.2")
        self.assertEqual(meta["default_view"]["clock_periods_ns"]["clk_data"], 1.0)
        self.assertEqual(meta["default_view"]["clock_periods_ns"]["clk_grouped"], 1.0)
        self.assertEqual(meta["default_view"]["explicit_async_pairs"], [["osc", "pll_fast"]])
        turbo_m = next(m for m in meta["modes"] if m["name"] == "TURBO")
        lp_m = next(m for m in meta["modes"] if m["name"] == "LP")
        self.assertEqual(turbo_m["clken_ratios"]["clk_enable"], 4)
        self.assertEqual(turbo_m["clken_parent_clocks"]["clk_enable"], ["pll_fast"])
        self.assertEqual(lp_m["gated_off_outputs"], ["clk_aux", "clk_enable"])
        self.assertEqual(lp_m["voltage_mv"], 650)
        self.assertEqual(lp_m["exclusive_pairs"], [])
        tcl, calls = self.interpreter()
        tcl.eval("set CRG_HIER_PREFIX chip")
        tcl.eval(lp_core)
        for pin in ("sw_en", "hw_req", "clken_out"):
            self.assertIn(("set_case_analysis", "0", "chip/u_clk_tree/u_clk_enable/" + pin), calls)

    def test_stitched_portable_contract(self):
        import shutil
        from crg_tool.yaml_io import dump_yaml
        spec = self.root / "spec"
        shutil.copytree(ROOT / "examples/hierarchical", spec)
        npu = spec / "subsys_npu_crg.yaml"
        data = load_yaml(npu.read_text())
        next(c for c in data["clk_sources"] if c["name"] == "pll_npu")["source_pin"] = "board_npu"
        npu.write_text(dump_yaml(data))
        cpu = spec / "subsys_cpu_crg.yaml"
        data = load_yaml(cpu.read_text())
        data["clock_tree"].append(dict(subsystem="CPU", clk_name="clk_extra", clk_src="clk_cpu_core2",
                                       icg_mode="SW_ON_HW", export_port=True))
        cpu.write_text(dump_yaml(data))
        self.generate(inputs=[spec / "top_crg.yaml"])
        folder = self.root / "soc_overview/sdc"
        core_s = (folder / "cadence/modes/soc_full_default_core.sdc").read_text()
        meta = load_yaml((folder / "soc_full_sdc_manifest.yaml").read_text())
        self.assertEqual(meta["schema_version"], "1.2")
        self.assertEqual(meta["hier_scope"], "stitched_container")
        self.assertNotIn("CRG_BLK_HIER_PREFIX", core_s)
        self.assertFalse({"reset_outputs", "csr_bus"} & meta.keys())
        self.assertEqual([r["owner_when_integrated"] for r in meta["reset_inputs"] if r["port"] == "por_rst_n"],
                         ["parent"])
        self.assertTrue(any(r["owner_when_integrated"] == "crg" and r["crg_id"] == "top_crg"
                            for r in meta["reset_inputs"]))
        lp = next(m for m in meta["modes"] if m["name"] == "LP")
        self.assertEqual(lp["sub_modes"]["cpu_cluster0"], dict(mode="LP", voltage_mv=650))
        self.assertNotIn("voltage_mv", lp)
        self.assertIsNone(lp["output_periods_ns"]["cpu_cluster0__clk_extra"])
        # LP mode drift checks: cpu_cluster0_clk_cpu_bus in dom_osc24m, locked MUX omitted from LP.exclusive_pairs
        self.assertIn("cpu_cluster0_clk_cpu_bus", lp["domains"].get("dom_osc24m", []))
        self.assertFalse(any("clk_cpu_bus" in ep["name"] for ep in lp["exclusive_pairs"]))
        req = "cpu_cluster0__hw_clk_req_clk_extra"
        hw = next(x for x in meta["hw_req_inputs"] if x["port"] == req)
        self.assertEqual(hw["dst_root_ports"], ["pll_cpu", "pll_sys"])
        self.assertEqual(hw["crg_id"], "cpu_cluster0")
        self.assertEqual(hw["is_vector"], False)
        self.assertEqual(hw["data_pin_suffixes"], ["/d_async", "/d_async[0]"])
        self.assertEqual(len(hw["sync_inst_variants"]), 2)
        domain = next(d for d in meta["domain_metadata"] if d["name"] == "npu__dom_pll_npu")
        self.assertEqual(domain["source_ports"], ["board_npu"])
        self.assertEqual(domain["ownership"], "local")
        # Multi-target clock_sources & clken_parent_clocks
        self.assertIn("clken_parent_clocks", meta["default_view"])
        self.assertTrue(meta["default_view"]["clken_parent_clocks"].get("cpu_cluster0__aclken_cpu_dbg"))

    def test_tcl_all_views(self):
        self.generate(inputs=sorted(p for p in (ROOT / "examples").glob("*.xlsx") if not p.name.startswith("~$")))
        manifests = list(self.root.rglob("*_sdc_manifest.yaml"))
        self.assertEqual(len(manifests), 5)
        for mpath in manifests:
            meta = load_yaml(mpath.read_text())
            self.assertEqual(meta["schema_version"], "1.2")
            sdc_dir = mpath.parent
            dialects = meta["artifacts"]["sdc"]["dialects"]
            self.assertEqual(set(dialects.keys()), {"synopsys", "cadence", "vivado"})
            for d, cfg in dialects.items():
                for mode_key, pair in cfg["modes"].items():
                    for kind in ("core", "standalone"):
                        p = sdc_dir / pair[kind]
                        self.assertTrue(p.is_file(), p)
                        s = p.read_text()
                        self.assertNotRegex(s, r"(?m)^\s*(?:proc|foreach|switch)\s+|::CRG_|\$_view\b")
                        if kind == "core":
                            self.assertNotIn("set_clock_groups", s)
                            self.assertNotIn("vclk_async_rst", s)
                        if d == "synopsys":
                            self.assertNotIn("-datapath_only", s)
                            if "get_pins -quiet -of_objects" in s:
                                self.assertIn("pin_direction == in && is_clock_pin == false", s)
                        elif d == "cadence":
                            self.assertNotIn("-datapath_only", s)
                            if "get_pins -quiet -of_objects" in s:
                                self.assertIn("direction == in && is_clock == false", s)
                        elif d == "vivado":
                            self.assertIn("read_xdc -unmanaged", s)
                            for bad in ("set_sense", "set_clock_sense", "-allow_paths", "sizeof_collection"):
                                self.assertNotIn(bad, s)
                            if "get_pins -quiet -of_objects" in s:
                                self.assertIn("DIRECTION == IN && !IS_CLOCK", s)
                for dm, rel in cfg["dft_modes"].items():
                    p = sdc_dir / rel
                    self.assertTrue(p.is_file(), p)
                    s = p.read_text()
                    self.assertNotRegex(s, r"(?m)^\s*(?:proc|foreach|switch)\s+|::CRG_|\$_view\b")
                    for bad in ("create_clock", "create_generated_clock", "set_clock_groups"):
                        self.assertNotIn(bad, s)
                    self.assertIn("# @dft_scan_en", s)

    def test_tcl_endpoint_resolution(self):
        s = self.generate()
        tcl, calls = self.interpreter()
        tcl.eval(s)
        self.assertEqual(sum("-hold" in c for c in calls), 2)
        delays = [float(c[1]) for c in calls if c[0] == "set_max_delay"]
        self.assertEqual(set(delays), {20.0, 0.5, 0.8})
        self.assertEqual(delays.count(0.8), 3)
        core = (self.root / "sdc/cadence/modes/crossing_default_core.sdc").read_text()
        tcl.eval("rename puts native_puts; proc puts {channel msg} {lappend ::warnings $channel $msg}")
        tcl.eval("set CRG_HIER_PREFIX u_b; proc get_cells {args} {return {}}")
        calls.clear()
        tcl.eval(core)
        self.assertFalse(any(c[0] == "set_max_delay" for c in calls))
        warnings = tcl.eval("set ::warnings")
        self.assertIn("stderr", warnings)
        self.assertIn("missing CDC cells or input at u_b/u_clk_tree/u_clk_data/u_sync_load_tgl", warnings)
        # #01: Vivado empty get_cells must NOT invoke get_pins -of_objects "" (Common 17-55)
        viv_core = (self.root / "sdc/vivado/modes/crossing_default_core.sdc").read_text()
        tcl_v, calls_v = self.interpreter(fpga=True)
        tcl_v.eval("rename puts native_puts; proc puts {channel msg} {lappend ::warnings $channel $msg}")
        tcl_v.eval("set CRG_HIER_PREFIX u_b; proc get_cells {args} {return {}}")
        tcl_v.eval(viv_core)
        self.assertFalse(any(c[0] == "set_max_delay" for c in calls_v))
        # #05: Single-CRG standalone DFT mode SDC uses bare top-level get_ports
        dft_sa = (self.root / "sdc/cadence/dft_modes/crossing_dft_stuckat_shift_standalone.sdc").read_text()
        self.assertIn("[get_ports dft_scan_mode]", dft_sa)
        self.assertNotIn("CRG_HIER_PREFIX", dft_sa)

    def test_manifest_switch(self):
        self.generate("--emit-manifest")
        path = self.root / "sdc/crossing_sdc_manifest.yaml"
        data = load_yaml(path.read_text())
        self.assertEqual(data["schema_version"], "1.2")
        self.assertIn(dict(src_port="osc", dst_port="pll_fast", stages=3, has_multibit_bus=True),
                      data["internal_cdc_pairs"])
        self.generate("--no-emit-manifest")
        self.assertFalse(path.exists())

    def test_cascade_and_opt_in_hardware_request(self):
        self.yaml.write_text(SPEC.replace("icg_mode: SW_ON", "icg_mode: SW_ON_HW"))
        s = self.generate()
        tcl, calls = self.interpreter()
        tcl.eval(s)
        self.assertTrue(any(c[0] == "set_input_delay" and c[-1] == "hw_clk_req_clk_enable" for c in calls))
        self.assertTrue(any(c[0] == "set_output_delay" and c[-1] == "rst_apb_n" for c in calls))
        self.assertFalse(any("u_sync_hw_req" in str(c) for c in calls))
        meta = load_yaml((self.root / "sdc/crossing_sdc_manifest.yaml").read_text())
        hw = next(x for x in meta["hw_req_inputs"] if x["port"] == "hw_clk_req_clk_enable")
        self.assertEqual(hw["is_vector"], False)
        self.assertEqual(hw["data_pin_suffixes"], ["/d_async", "/d_async[0]"])
        self.assertEqual(hw["sync_stages"], 3)
        self.assertEqual(len(hw["sync_inst_variants"]), 2)

    def test_source_pin_and_integration_boundary(self):
        self.yaml.write_text(SPEC.replace("src_type: PLL", "src_type: LOCAL_PLL\n    has_lock: true\n    source_pin: u_pll/OUT"))
        standalone = self.generate(view="standalone")
        core = (self.root / "sdc/cadence/modes/crossing_default_core.sdc").read_text()
        tcl, calls = self.interpreter()
        tcl.eval(standalone)
        self.assertTrue(any(c[0] == "create_clock" and c[-1] == "pll_fast" for c in calls))
        self.assertTrue(any(c[0] == "set_false_path" and c[-1] == "por_rst_n" for c in calls))
        for pin in ("s_apb_psel", "s_apb_pready", "clk_enable"):
            self.assertTrue(any(c[0].endswith("_delay") and c[-1] == pin for c in calls), pin)
        calls.clear()
        tcl.eval("set CRG_HIER_PREFIX chip/sub; set CRG_BLK_HIER_PREFIX chip")
        tcl.eval(core)
        self.assertTrue(any(c[0] == "create_clock" and c[-1] == "chip/u_pll/OUT" for c in calls))
        self.assertTrue(any(c[0] == "set_false_path" and "chip/sub/pll_fast_lock" in c[-1] for c in calls))
        self.assertFalse(any(c[0] in {"set_input_delay", "set_output_delay"} for c in calls))
        self.assertFalse(any(c[0] == "set_false_path" and "por_rst_n" in c[-1] for c in calls))

    def test_explicit_async_and_reverse_switch(self):
        self.yaml.write_text(SPEC.replace("async_group: fast", "async_group: slow") + """
clock_groups:
  - group_name: override_pair
    relation: ASYNC
    groups: [
      [osc],
      [pll_fast]
    ]
""")
        s = self.generate()
        self.assertIn(" -asynchronous -allow_paths", s)
        self.assertIn("[list osc]", s)
        self.assertIn("[list pll_fast]", s)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(self.yaml), "-o", str(self.root), "--legacy-sdc"]), 0)
        self.assertTrue((self.root / "sdc/cadence/modes/crossing_default_standalone.sdc").is_file())
        self.assertFalse((self.root / "sdc/crossing_func.sdc").exists())
        self.assertFalse((self.root / "sdc/crossing.sdc").exists())

    def test_alignment_and_clock_group_drc(self):
        for spec in (SPEC.replace("config:", "config:\n  apb_base_addr: 0x1004"),
                     SPEC.replace("clk_src: osc", "clk_src: osc\n    async_group: extra")):
            self.yaml.write_text(spec)
            with self.assertRaises(SpecValidationError):
                load_crg_spec(self.yaml)

    def test_reproducible_script_header(self):
        from crg_tool.script_io import write_script
        from unittest.mock import patch
        import os
        path = self.root / "crossing_func.sdc"
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "0"}):
            write_script(path, "return\n")
        self.assertIn("1970-01-01T00:00:00", path.read_text())
        self.assertIn("$CRG_SDC_DIR", path.read_text())
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "invalid"}):
            write_script(path, "return\n")
        self.assertNotIn("1970-", path.read_text())

    def test_yaml_nested_scalar_and_flow(self):
        from crg_tool.yaml_io import dump_yaml
        import math
        for bad in ("value: [1, [2, 3]", "value: [{1: 2]]"):
            with self.assertRaises(ValueError):
                load_yaml(bad)
        data = load_yaml('items:\n  - - a\n    - b\nnote: |\n  a # b\n  c\nname: non-"standard" # text\nfold: >-\n  one\n  two')
        self.assertEqual(data, dict(items=[["a", "b"]], note="a # b\nc\n", name='non-"standard"', fold="one two"))
        data = load_yaml("a: ['it''s, fine', 'next\n  # line']\nb: |2-\n  hi\nc:\n  -  - a\n     - b")
        self.assertEqual(data, {"a": ["it's, fine", "next # line"], "b": "hi", "c": [["a", "b"]]})
        self.assertEqual(load_yaml(r'x: "\b\f\u03bb"')["x"], "\b\fλ")
        self.assertEqual(load_yaml("items:\n  - description: |\n    name: x\n  -   [a, b]\n")["items"],
                         [{"description": "", "name": "x"}, ["a", "b"]])
        self.assertEqual(load_yaml('x: "before\\\n  after"')["x"], "beforeafter")
        self.assertEqual(load_yaml(r"""x: "\'\0\a\x41" """)["x"], "'\0\aA")
        obj = load_yaml(dump_yaml(dict(nums=[float("nan"), float("inf"), float("-inf"), ".inf"])))
        self.assertTrue(math.isnan(obj["nums"][0]))
        self.assertEqual(obj["nums"][1:], [float("inf"), float("-inf"), ".inf"])

    def test_excel_special_values_and_divider_cache(self):
        from crg_tool.excel_template import _eval_mode_cell_freq
        from crg_tool.xlsx_io import RichSheet, FormulaCell, write_rich_xlsx
        for val in (float("inf"), FormulaCell("1/0", float("nan"))):
            with self.assertRaises(ValueError):
                write_rich_xlsx(self.root / "bad.xlsx", [RichSheet("bad", [(0, [val])])])
        for token, value in (("pll@800", 800), ("pll", 150), ("600MHz", 600), ("pll@800 /2", 400), ("pll / 2", 300), ("pll@800/2", 400), ("pll/2", 300), ("/2", 500)):
            self.assertEqual(_eval_mode_cell_freq(token, 1000, 4, {"pll": 600}), value)

    def test_diff_removed_override_and_fixed_branch(self):
        from crg_diff import _diff_block_ir
        import copy
        old = dict(clk_sources=[dict(name="pll", freq_mhz_max=1200, has_lock=True)],
                   clk_nodes=[dict(name="fixed")], rst_nodes=[dict(name="rst", sync_stages=3)],
                   modes=[dict(name="LP", pll_overrides={"pll": 600}, clk_freqs={"fixed": 300})])
        new = copy.deepcopy(old)
        new["modes"][0].update(pll_overrides={}, clk_freqs={"fixed": 600})
        new["rst_nodes"][0]["sync_stages"] = 2
        new["clk_sources"][0]["has_lock"] = False
        changes, _ = _diff_block_ir(old, new)
        for label in ("PLL 'pll'", "fixed", "rst_nodes", "has_lock"):
            self.assertTrue(any(label in msg for msg in changes), changes)

    def test_shared_pll_por_and_recursive_export(self):
        from crg_tool.schema import spec_to_yaml
        top = load_crg_spec(ROOT / "examples/top_crg.xlsx")
        child = load_crg_spec(ROOT / "examples/subsys_cpu_crg.xlsx")
        for src in child.clk_sources:
            if src.name == "clk_sys_root":
                src.src_signal = "pll_sys"
        for rst in child.rst_sources:
            if rst.name == "por_rst_n":
                rst.src_type, rst.from_crg = "POR", ""
        self.yaml.write_text(spec_to_yaml(top) + """
sub_crgs:
  - mount_id: cpu0
    spec_file: different_name.yaml
    hier_path: tile
""")
        (self.root / "different_name.yaml").write_text(spec_to_yaml(child))
        dest = self.root / "export"
        self.generate("--export-yaml", str(dest), "--cdc-strict-audit", inputs=[self.yaml])
        self.assertEqual(load_crg_spec(dest / "top_crg.yaml").sub_crgs[0].spec_file, "cpu_subsys_crg.yaml")
        self.assertEqual(load_crg_spec(dest / "cpu_subsys_crg.yaml").config.cdc_default_max_delay, 20)
        ov = self.root / "soc_overview"
        from crg_diff import _diff_soc_full_ir
        ir = load_yaml((ov / "docs/soc_full_ir.yaml").read_text())
        self.assertEqual(ir["entry_crg_id"], "top_crg")
        self.assertEqual(ir["config"]["cdc_default_max_delay"], 0)
        changed = dict(ir, config=dict(ir["config"], cdc_default_max_delay=20))
        breaking, _ = _diff_soc_full_ir(ir, changed)
        self.assertTrue(any("cdc_default_max_delay" in msg for msg in breaking))
        s = (ov / "sdc/cadence/modes/soc_full_default_standalone.sdc").read_text()
        target = next(line for line in s.splitlines() if "create_clock -name pll_sys " in line)
        self.assertIn("u_top_crg/pll_sys", target)
        self.assertIn("tile/u_cpu_sub/u_cpu_crg/clk_sys_root", target)
        meta = load_yaml((ov / "sdc/soc_full_sdc_manifest.yaml").read_text())
        self.assertEqual(
            [t["path"] for t in meta["default_view"]["clock_sources"]["pll_sys"]["targets"]],
            ["u_top_crg/pll_sys", "tile/u_cpu_sub/u_cpu_crg/clk_sys_root"],
        )
        script = (ov / "constraints/soc_full_vc_spyglass.tcl").read_text()
        self.assertEqual(script.count("create_reset -name por_rst_n "), 1)
        self.assertEqual(script.count('get_pins "${_hp_sr}por_rst_n"'), 2)
        self.assertNotRegex(s, r"set_input_delay .*get_pins")
        self.assertNotRegex(s, r"stop_propagation .*u_clk_sys_root/clk_in")
        self.assertIn(".u_ch_icg/clk_in", s)

    def test_excel_input_error_vs_display(self):
        import zipfile
        import xml.etree.ElementTree as ET
        from crg_tool.xlsx_io import read_xlsx
        path = self.root / "corrupt.xlsx"
        with zipfile.ZipFile(ROOT / "examples/top_crg.xlsx") as src:
            files = {p: src.read(p) for p in src.namelist()}
        for num, col in ((2, "O3"), (2, "A2"), (2, "C2"), (2, "C3"), (1, "A2")):
            sheet = f"xl/worksheets/sheet{num}.xml"
            xml = ET.fromstring(files[sheet])
            cell = xml.find(f".//{{*}}c[@r='{col}']")
            cell.clear()
            cell.attrib.update(r=col, t="e")
            ET.SubElement(cell, xml.tag.split("}")[0] + "}v").text = "#VALUE!"
            with zipfile.ZipFile(path, "w") as out:
                for key, value in files.items():
                    out.writestr(key, ET.tostring(xml) if key == sheet else value)
            if col == "O3":
                self.assertIn("2_Clock_Tree", read_xlsx(path))
            else:
                with self.assertRaisesRegex(ValueError, f"cell {col}"):
                    read_xlsx(path)

    def test_json_actions(self):
        import json
        for args in (["--print-contract"], ["--init-yaml", str(self.yaml)]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + ["--json-report"]), 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "ok")

    def test_reset_launch_clocks_with_disabled_gates(self):
        from crg_tool.yaml_io import dump_yaml
        data = load_yaml(SPEC)
        data["modes"] = [dict(name="SLEEP", voltage_mv=850)]
        # SYNC -> CBC -> CBC, with the three nominal sync clocks stopped.
        for gate, src, rst, parent, mode in [
            ("clk_a", "pll_fast", "rst_a_n", "por_rst_n", "SYNC"),
            ("clk_b", "osc", "rst_b_n", "rst_a_n", "CBC_ASYNC"),
            ("clk_c", "pll_fast", "rst_c_n", "rst_b_n", "CBC_SYNC_CLKON"),
        ]:
            data["clock_tree"].append(dict(subsystem="SYS", clk_name=gate, clk_src=src,
                                           icg_mode="SW_ON", modes={"SLEEP": "OFF"}, export_port=True))
            data["reset_tree"].append(dict(subsystem="SYS", rst_name=rst, rst_src=parent,
                                           sync_clk=gate, rst_mode=mode, sw_rst="SW_REL", export_port=True))
        self.yaml.write_text(dump_yaml(data))
        s = self.generate(mode="SLEEP")
        tcl, calls = self.interpreter()
        tcl.eval(s)
        for inst, launch in [
            ("u_sync_rst_stat_rst_a_n", "pll_fast"),
            ("u_rst_tree/u_cbc_rst_b_n/u_sync_parent_rst", "pll_fast"),
            ("u_rst_tree/u_cbc_rst_c_n/u_sync_parent_rst", "osc"),
        ]:
            matched = [c[c.index("-from")+1] for c in calls if c[0] == "set_max_delay"
                       and "-through" in c and inst + "/d_async" in c[c.index("-through")+1]]
            self.assertEqual(matched, [launch], inst)

    def test_signoff_comment_templates(self):
        from crg_tool.yaml_io import dump_yaml
        data = load_yaml(SPEC)
        data["config"]["cbc_post_cycles"] = 3
        data["config"]["auto_clk_anchor"] = True
        data["modes"] = [dict(name="SLEEP", voltage_mv=850)]
        data["clock_tree"].extend([
            dict(subsystem="SYS", clk_name="clk_cbc_lo", clk_src="pll_fast", icg_mode="SW_ON",
                 modes={"SLEEP": "OFF"}, export_port=True),
            dict(subsystem="SYS", clk_name="clk_cbc_hi", clk_src="pll_fast", icg_mode="SW_ON", export_port=True),
            dict(subsystem="SYS", clk_name="clk_dyn_div", clk_src="pll_fast", div_type="INT",
                 div_ratio="2-8 4", export_port=True),
            dict(subsystem="SYS", clk_name="clk_odd_div", clk_src="pll_fast", div_type="INT",
                 div_ratio="3", export_port=True),
            dict(subsystem="SYS", clk_name="clk_even_div", clk_src="pll_fast", div_type="INT",
                 div_ratio="4", export_port=True),
            dict(subsystem="SYS", clk_name="clk_s50_a", clk_src="pll_fast", div_type="SYNC_50DUTY",
                 div_ratio="2-6 3", sync_group="g50", export_port=True),
            dict(subsystem="SYS", clk_name="clk_s50_b", clk_src="pll_fast", div_type="SYNC_50DUTY",
                 div_ratio="2-6 6", sync_group="g50", export_port=True),
        ])
        data["reset_tree"].extend([
            dict(subsystem="SYS", rst_name="rst_cbc_lo_n", rst_src="por_rst_n", sync_clk="clk_cbc_lo",
                 rst_mode="CBC_ASYNC", sw_rst="SW_REL", active_low=True, export_port=True),
            dict(subsystem="SYS", rst_name="rst_cbc_hi", rst_src="por_rst_n", sync_clk="clk_cbc_hi",
                 rst_mode="CBC_SYNC_CLKON", sw_rst="SW_REL", active_low=False, export_port=True),
        ])
        self.yaml.write_text(dump_yaml(data))

        standalone_s = self.generate(view="standalone")
        core_s = (self.root / "sdc/cadence/modes/crossing_default_core.sdc").read_text()
        sleep_s = (self.root / "sdc/cadence/modes/crossing_mode_sleep_standalone.sdc").read_text()
        # Verify zero active calls to MCP / report_timing / create_waiver
        tcl, calls = self.interpreter()
        for cmd in ("set_multicycle_path", "report_timing", "create_waiver"):
            tcl.createcommand(cmd, lambda *a, c=cmd: calls.append((c, *a)) or "")
        tcl.eval(standalone_s)
        self.assertFalse([c for c in calls if c[0] in {"set_multicycle_path", "report_timing", "create_waiver"}])

        for label, text in (("standalone", standalone_s), ("core", core_s)):
            with self.subTest(sdc=label):
                self.assertRegex(text, r"(?m)^# set_multicycle_path 3 -setup -rise_from \[get_cells \"[^\"]*u_rst_tree/u_cbc_rst_cbc_lo_n/rst_fsm_n_q\*\"\]")
                self.assertRegex(text, r"(?m)^# set_multicycle_path 2 -hold  -rise_from \[get_cells \"[^\"]*u_rst_tree/u_cbc_rst_cbc_lo_n/rst_fsm_n_q\*\"\]")
                # P1-2: rst_fsm_n_q inside crg_cbc is ALWAYS active-low even when external reset is active-high
                self.assertRegex(text, r"(?m)^# set_multicycle_path 3 -setup -rise_from \[get_cells \"[^\"]*u_rst_tree/u_cbc_rst_cbc_hi/rst_fsm_n_q\*\"\]")
                self.assertRegex(text, r"(?m)^# set_multicycle_path 2 -hold  -rise_from \[get_cells \"[^\"]*u_rst_tree/u_cbc_rst_cbc_hi/rst_fsm_n_q\*\"\]")
                self.assertNotIn("-fall_from", text)
                self.assertRegex(text, r"(?m)^# report_timing -rise_from \[get_clocks [^\]]+\] -fall_to \[get_cells \"[^\"]*u_clk_tree/u_clk_dyn_div/clk_neg_q\*\"\]")
                self.assertRegex(text, r"(?m)^# report_timing -rise_from \[get_clocks [^\]]+\] -fall_to \[get_cells -quiet \[list \"[^\"]*u_clk_tree/u_clk_odd_div/gen_div_n\.gen_odd_duty\.clk_neg_q\*\" \"[^\"]*u_clk_tree/u_clk_odd_div/gen_div_n/gen_odd_duty/clk_neg_q\*\"\]\]")
                self.assertNotIn("u_clk_even_div/clk_neg_q", text)
                # P1-3: gen_ch[0] must be Tcl-escaped and include Cadence dot variant
                self.assertRegex(text, r"(?m)^# report_timing -rise_from \[get_clocks [^\]]+\] -fall_to \[get_cells -quiet \[list \"[^\"]*u_clk_tree/u_sync_grp_g50/gen_sync_50duty\.gen_ch\\\[0\\\]\.clk_neg_q\*\" \"[^\"]*u_clk_tree/u_sync_grp_g50/gen_sync_50duty/gen_ch\\\[0\\\]/clk_neg_q\*\"\]\]")
                self.assertRegex(text, r"(?m)^# create_waiver -rule HIER_001 -objects \[get_pins \"[^\"]*u_anchor_[^/]+/clk_out\"\]")
                for ln in text.splitlines():
                    if any(k in ln for k in ("set_multicycle_path", "report_timing", "create_waiver")):
                        self.assertTrue(ln.startswith("# "), ln)
        # Verify uncommenting all template commands in standalone SDC parses cleanly in Tcl (zero bracket errors)
        uncommented = "\n".join(
            ln[2:] if re.match(r"^# (set_multicycle_path|report_timing|create_waiver)\b", ln) else ln
            for ln in standalone_s.splitlines()
        )
        tcl_u, calls_u = self.interpreter()
        for cmd in ("set_multicycle_path", "report_timing", "create_waiver"):
            tcl_u.createcommand(cmd, lambda *a, c=cmd: calls_u.append((c, *a)) or "")
        tcl_u.eval(uncommented)
        self.assertTrue(any(c[0] == "set_multicycle_path" and "-rise_from" in c for c in calls_u))
        self.assertTrue(any(c[0] == "report_timing" and any("gen_ch[0]" in str(x) for x in c) for c in calls_u))
        self.assertTrue(any(c[0] == "create_waiver" for c in calls_u))
        # In SLEEP mode clk_cbc_lo is gated OFF, so its CBC MCP template must be omitted
        self.assertNotIn("u_cbc_rst_cbc_lo_n/rst_fsm_n_q", sleep_s)
        self.assertIn("u_cbc_rst_cbc_hi/rst_fsm_n_q", sleep_s)
