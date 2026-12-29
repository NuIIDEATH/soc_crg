"""Regression coverage for warm-reset interlocks and release validation."""
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import crg_diff
import crg_gen
from crg_tool.gen_rdl import _resolve_peakrdl_env
from crg_tool.graph import analyze_crg
from crg_tool.schema import SpecValidationError, load_crg_spec
from crg_tool.soc_stitch import stitch_soc_crgs
from crg_tool.yaml_io import dump_yaml, load_yaml
from verify_artifacts import verify


class TestR4(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def test_interlocks(self):
        top = load_yaml("""
config:
  module_name: top_crg
  apb_base_addr: "0x0"
  crg_role: TOP
  subsys_name: SYS
  apb_clk_name: refclk
  apb_rst_name: warm_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - {name: refclk, src_type: OSC, freq_mhz_max: 1000, async_group: dom_ref}
  - {name: slowclk, src_type: OSC, freq_mhz_max: 100, async_group: dom_remote}
  - {name: auxclk, src_type: OSC, freq_mhz_max: 50, async_group: dom_aux}
rst_sources:
  - {name: por_rst_n, src_type: POR, active_low: true}
  - {name: warm_rst_n, src_type: EXT, active_low: true}
clock_tree:
  - {subsystem: SYS, clk_name: clk_fast, clk_src: refclk, icg_mode: SW_ON, export_port: true}
reset_tree:
  - {subsystem: SYS, rst_name: rst_parent_n, rst_src: por_rst_n, sync_clk: refclk, rst_mode: SYNC, sw_rst: SW_REL, export_port: true}
  - {subsystem: SYS, rst_name: rst_fast_n, rst_src: rst_parent_n, sync_clk: clk_fast, rst_mode: CBC_ASYNC, sw_rst: SW_HOLD, export_port: true}
""")
        child = load_yaml("""
config:
  module_name: leaf_crg
  crg_role: SUBSYS
  subsys_name: SYS
  apb_clk_name: refclk
  apb_rst_name: warm_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - {name: refclk, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 1000, async_group: dom_ref}
  - {name: slowclk, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 100, async_group: dom_remote}
  - {name: auxclk, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 50, async_group: dom_aux}
  - {name: clk_fast, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 1000, async_group: dom_ref}
rst_sources:
  - {name: por_rst_n, src_type: POR, active_low: true}
  - {name: warm_rst_n, src_type: EXT, active_low: true}
clock_tree:
  - {subsystem: SYS, clk_name: clk_out, clk_src: "slowclk,clk_fast,auxclk", mux_type: GF_MUX, export_port: true}
reset_tree: []
""")
        mid = load_yaml("""
config:
  module_name: mid_crg
  crg_role: SUBSYS
  subsys_name: SYS
  apb_clk_name: refclk
  apb_rst_name: warm_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - {name: refclk, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 1000, async_group: dom_ref}
  - {name: slowclk, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 100, async_group: dom_remote}
  - {name: auxclk, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 50, async_group: dom_aux}
  - {name: clk_fast, src_type: TOP_IN, from_crg: top_crg, freq_mhz_max: 1000, async_group: dom_ref}
rst_sources:
  - {name: por_rst_n, src_type: POR, active_low: true}
  - {name: warm_rst_n, src_type: EXT, active_low: true}
clock_tree:
  - {subsystem: SYS, clk_name: clk_bridge, clk_src: clk_fast, export_port: true}
reset_tree: []
""")
        child["config"]["apb_base_addr"] = "0x1000"
        mid["config"]["apb_base_addr"] = "0x2000"

        def block(doc):
            p = self.d / (doc["config"]["module_name"] + ".yaml")
            p.write_text(dump_yaml(doc))
            return analyze_crg(load_crg_spec(p))

        def link(*others):
            stitch_soc_crgs([block(doc) for doc in (top, *others, child)])

        with self.assertRaisesRegex(SpecValidationError, "branch 1.*top_crg.rst_fast_n"):
            link()
        src = child["clk_sources"][-1]
        src.update(from_crg="mid_crg", src_signal="clk_bridge")
        with self.assertRaisesRegex(SpecValidationError, "clk_bridge.*top_crg.rst_fast_n"):
            link(mid)
        gate = top["clock_tree"][0]
        cbc = top["reset_tree"][1]
        cbc["sw_rst"] = "SW_REL"
        top["reset_tree"][0]["rst_src"] = "warm_rst_n"
        with self.assertRaisesRegex(SpecValidationError, "warm_rst_n.*non-POR"):
            link(mid)
        top["clock_tree"].append(child["clock_tree"][0])
        with self.assertRaisesRegex(SpecValidationError, "warm_rst_n.*non-POR"):
            block(top)
        top["reset_tree"][0]["rst_src"] = "por_rst_n"
        cbc.update(sw_rst="SW_HOLD", rst_src="por_rst_n")
        block(top)
        top["clock_tree"].pop()
        cbc["subsystem"] = "AON"
        link(mid)
        top["reset_tree"] = []
        link(mid)
        gate["icg_mode"] = "SW_OFF"
        with self.assertRaisesRegex(SpecValidationError, "clk_bridge.*SW_OFF"):
            link(mid)
        top["clock_tree"].append(child["clock_tree"][0])
        block(top)

    def test_string_cache(self):
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        with zipfile.ZipFile(ROOT / "examples/subsys_cpu_crg.xlsx") as z:
            files = {name: z.read(name) for name in z.namelist()}
        path = self.d / "cpu.xlsx"
        clocks = "xl/worksheets/sheet2.xml"
        tree = ET.fromstring(files[clocks])
        for ref in ("T2", "O3"):
            cell = tree.find(f".//{ns}c[@r='{ref}']")
            cell.clear()
            cell.attrib.update(r=ref, t="str")
            ET.SubElement(cell, ns + "f").text = 'IF(1,"","")'
            if ref == "T2":
                ET.SubElement(cell, ns + "v")
        files[clocks] = ET.tostring(tree)
        for cached in (True, False):
            key = "xl/worksheets/sheet3.xml"
            xml = ET.fromstring(files[key])
            cell = xml.find(f".//{ns}c[@r='H4']")
            cell.clear()
            cell.attrib.update(r="H4", t="str")
            ET.SubElement(cell, ns + "f").text = '"SW_HOLD"'
            if cached:
                ET.SubElement(cell, ns + "v").text = "SW_HOLD"
            with zipfile.ZipFile(path, "w") as z:
                for name, data in files.items():
                    z.writestr(name, ET.tostring(xml) if name == key else data)
            if cached:
                block = analyze_crg(load_crg_spec(path))
                rst = block.rst_nodes_map["rst_cpu_cluster_n"]
                self.assertTrue(rst.sw_ctrl)
                self.assertEqual(rst.default_deassert, 0)
                self.assertIn("reg_sw_rst_n_rst_cpu_cluster_n",
                              {f.signal_name for reg in block.registers for f in reg.fields})
            else:
                with self.assertRaisesRegex(ValueError, "cpu.xlsx.*3_Reset_Tree.*H4"):
                    load_crg_spec(path)

    @contextmanager
    def change(self, file, old=None, new="TYPO"):
        text = file.read_text()
        if old is None:
            file.unlink()
        else:
            self.assertIn(old, text)
            file.write_text(text.replace(old, new))
        try:
            yield
        finally:
            file.write_text(text)

    def generate(self, name, *args):
        path = self.d / name
        self.assertEqual(crg_gen.main([*map(str, args), "--run-peakrdl", "-o", str(path)]), 0)
        return path

    @unittest.skipUnless(shutil.which("verilator") and _resolve_peakrdl_env() is not None, "requires RTL tools")
    def test_full(self):
        src = self.d / "src"
        shutil.copytree(ROOT / "examples/hierarchical", src)
        top = src / "top_crg.yaml"
        doc = load_yaml(top.read_text())
        pll = next(s for s in doc["clk_sources"] if s["name"] == "pll_sys")
        pll["source_pin"] = "u_pll/OUT"
        top.write_text(dump_yaml(doc))
        out = self.generate("full", top)
        verify(out, external_pins={"u_pll/OUT"})
        with self.assertRaisesRegex(ValueError, "external_source_pins"):
            verify(out, external_pins=set())
        for target in ("soc_overview/docs/soc_full_ir.yaml", "soc_overview/sdc/soc_full_vc_cdc.sdc",
                       "cpu_subsys_crg/sdc/cpu_subsys_crg_vc_cdc.sdc"):
            with self.change(out / target), self.assertRaisesRegex(ValueError, "missing"):
                verify(out, tool="none")
        entry = out / "soc_overview/constraints/soc_full_vc_cdc.tcl"
        with self.change(entry, "soc_full_vc_cdc.sdc"), self.assertRaisesRegex(ValueError, "read_sdc"):
            verify(out, tool="none")
        pll["source_pin"] = "board_sys_clk"
        top.write_text(dump_yaml(doc))
        out = self.generate("alias", top)
        verify(out)
        with self.change(out / "soc_overview/sdc/soc_full_vc_cdc.sdc", "board_sys_clk"), self.assertRaisesRegex(ValueError, "TYPO"):
            verify(out)

    @unittest.skipUnless(shutil.which("verilator") and _resolve_peakrdl_env() is not None, "requires RTL tools")
    def test_partial(self):
        def build(pin, legacy=False):
            files = []
            for i, mod in enumerate(("cpu", "npu")):
                p = self.d / f"subsys_{mod}_crg.yaml"
                doc = load_yaml((ROOT / "examples/hierarchical" / p.name).read_text())
                doc["config"].update(apb_base_addr=hex(i*4096), block_hier=f"u_wrap/u_{mod}" if legacy else "")
                if not i:
                    next(s for s in doc["clk_sources"] if s["name"] == "clk_sys_root")["source_pin"] = pin
                p.write_text(dump_yaml(doc))
                files.append(p)
            return self.generate("legacy" if legacy else pin.split("/")[0], *files, *(["--legacy-sdc"] if legacy else []))

        pin = "u_top_pll/OUT"
        out = build(pin)
        verify(out, external_pins={pin})
        for rel, prefix in (
            ("cadence/modes/cpu_subsys_crg_default_core.sdc", "${_crg_blk_hp}"),
            ("cpu_subsys_crg_vc_cdc.sdc", "${_cdc_blk}"),
        ):
            path = out / f"cpu_subsys_crg/sdc/{rel}"
            with self.change(path, prefix + pin, prefix + "u_top_pll/TYPO"), self.assertRaisesRegex(ValueError, "TYPO"):
                verify(out, external_pins={pin})
        func = out / "cpu_subsys_crg/sdc/cadence/modes/cpu_subsys_crg_default_core.sdc"
        with self.change(func, "${_crg_blk_hp}", "${unknown}"), self.assertRaisesRegex(ValueError, "unknown.*no such variable"):
            verify(out, external_pins={pin})
        alias = build("board_sys_clk")
        for suffix in ("", "_overview"):
            ir = f"cpu_subsys_crg{suffix}/docs/cpu_subsys_crg_ir.yaml"
            self.assertEqual(crg_diff.main([str(alias / ir), str(out / ir), "--fail-on-breaking"]), 1)
        # #12: --legacy-sdc must NOT mutate hierarchy; single-block --hier sets applied_block_hier
        old = build(pin, True)
        old_ir = load_yaml((old / "cpu_subsys_crg/docs/cpu_subsys_crg_ir.yaml").read_text())
        self.assertEqual(old_ir["provenance"]["applied_hier"], "")
        self.assertEqual(old_ir["provenance"]["applied_block_hier"], "")
        p_single_cpu = self.d / "subsys_cpu_crg.yaml"
        doc_sc = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text())
        doc_sc["config"].update(apb_base_addr="0x0", block_hier="u_wrap/u_cpu")
        next(s for s in doc_sc["clk_sources"] if s["name"] == "clk_sys_root")["source_pin"] = pin
        p_single_cpu.write_text(dump_yaml(doc_sc))
        out_single = self.generate("single_hier", p_single_cpu, "--hier", "u_wrap/u_cpu/u_cpu_crg")
        ir = load_yaml((out_single / "docs/cpu_subsys_crg_ir.yaml").read_text())
        self.assertEqual(ir["provenance"]["applied_block_hier"], "u_wrap/u_cpu")
        self.assertNotIn("applied_block_hier", ir["config"])
        # #03: TOP_IN macro pin retains scope=external_top_in AND exposes target_scope=block_pin
        man_sc = load_yaml((out_single / "sdc/cpu_subsys_crg_sdc_manifest.yaml").read_text())
        cs_root = man_sc["default_view"]["clock_sources"]["clk_sys_root"]
        self.assertEqual(cs_root["scope"], "external_top_in")
        self.assertEqual(cs_root["target_scope"], "block_pin")
        verify(out_single, external_pins={pin})
        with self.assertRaisesRegex(ValueError, "external_source_pins"):
            verify(out_single, external_pins=set())
        with self.change(out_single / "sdc/cadence/modes/cpu_subsys_crg_default_core.sdc", pin), self.assertRaisesRegex(ValueError, "TYPO"):
            verify(out_single, external_pins={pin})

    def test_v222_audit_regressions(self):
        """Lock down #02, #03, #04, #06, #14, #17, #19 regressions."""
        from crg_tool.graph import analyze_crg
        from crg_tool.gen_docs import analyzed_crg_to_ir_dict
        from crg_tool.gen_rtl import generate_top_sv
        from crg_tool.schema import load_crg_spec

        # #04: apb_addr_oob gated by s_apb_psel (no X propagation when idle)
        top_crg = analyze_crg(load_crg_spec(ROOT / "examples/hierarchical/top_crg.yaml"))
        top_sv = generate_top_sv(top_crg)
        self.assertIn("assign apb_addr_oob = s_apb_psel & (|s_apb_paddr[", top_sv)

        # #03: Single-CRG port alias uses crg_pin scope matching targets[].kind == 'pin'
        alias_doc = load_yaml((ROOT / "examples/hierarchical/top_crg.yaml").read_text())
        alias_doc.pop("sub_crgs", None)
        next(s for s in alias_doc["clk_sources"] if s["name"] == "osc_24m")["source_pin"] = "i_osc_24m"
        p_al = self.d / "alias_single.yaml"
        p_al.write_text(dump_yaml(alias_doc))
        out_al = self.d / "out_alias_single"
        self.assertEqual(crg_gen.main([str(p_al), "-o", str(out_al)]), 0)
        man_al = load_yaml((out_al / "sdc/top_crg_sdc_manifest.yaml").read_text())
        self.assertEqual(man_al["default_view"]["clock_sources"]["osc_24m"]["scope"], "crg_pin")
        self.assertEqual(man_al["default_view"]["clock_sources"]["osc_24m"]["target_scope"], "crg_pin")

        # #02 + #06: Partial stitch of 2 SUBSYS CRGs with POR + aliased TOP_IN reset keeps por_rst_n & vclk_async_rst
        sub_a = {
            "config": {"module_name": "sub_a_crg", "crg_role": "SUBSYS", "subsys_name": "A",
                       "hier_instance": "u_a/u_crg", "apb_base_addr": "0x0",
                       "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
            "clk_sources": [{"name": "refclk", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g_ref", "from_crg": "top_crg"}],
            "rst_sources": [
                {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                {"name": "rst_a_in_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg", "src_signal": "rst_sys_n"},
            ],
            "clock_tree": [{"subsystem": "A", "clk_name": "clk_a", "clk_src": "refclk", "icg_mode": "SW_ON", "export_port": True}],
            "reset_tree": [{"subsystem": "A", "rst_name": "rst_a_n", "rst_src": "rst_a_in_n", "sync_clk": "refclk", "rst_mode": "SYNC", "export_port": True}],
        }
        sub_b = {
            "config": {"module_name": "sub_b_crg", "crg_role": "SUBSYS", "subsys_name": "B",
                       "hier_instance": "u_b/u_crg", "apb_base_addr": "0x1000",
                       "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
            "clk_sources": [{"name": "refclk", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g_ref", "from_crg": "top_crg"}],
            "rst_sources": [
                {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                {"name": "rst_b_in_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg", "src_signal": "rst_sys_n"},
            ],
            "clock_tree": [{"subsystem": "B", "clk_name": "clk_b", "clk_src": "refclk", "icg_mode": "SW_ON", "export_port": True}],
            "reset_tree": [{"subsystem": "B", "rst_name": "rst_b_n", "rst_src": "rst_b_in_n", "sync_clk": "refclk", "rst_mode": "SYNC", "export_port": True}],
        }
        p_a, p_b = self.d / "sub_a.yaml", self.d / "sub_b.yaml"
        p_a.write_text(dump_yaml(sub_a))
        p_b.write_text(dump_yaml(sub_b))
        out_p = self.d / "out_partial_por"
        self.assertEqual(crg_gen.main([str(p_a), str(p_b), "-o", str(out_p)]), 0)
        sa_sdc = (out_p / "sub_a_crg_overview/sdc/cadence/modes/sub_a_crg_default_standalone.sdc").read_text()
        self.assertIn("create_clock -name vclk_async_rst", sa_sdc)
        self.assertIn("set_input_delay 0 -clock vclk_async_rst [get_ports por_rst_n]", sa_sdc)
        self.assertIn("set_false_path -from [get_ports por_rst_n]", sa_sdc)
        self.assertIn('u_a/u_crg/rst_a_in_n', sa_sdc)
        self.assertIn('u_b/u_crg/rst_b_in_n', sa_sdc)
        self.assertNotIn("[get_ports rst_a_in_n]", sa_sdc)
        self.assertNotIn("[get_ports rst_b_in_n]", sa_sdc)
        man_p = load_yaml((out_p / "sub_a_crg_overview/sdc/sub_a_crg_sdc_manifest.yaml").read_text())
        rst_by_port = {r["port"]: r for r in man_p["reset_inputs"]}
        self.assertEqual(len(rst_by_port["rst_sys_n"]["targets"]), 2)

        # #14 + #19: crg_diff float normalization (20 vs 20.0), source_pin_scope, src_type, removed mode clk
        ir_mem = analyzed_crg_to_ir_dict(top_crg)
        ir_disk = load_yaml(dump_yaml(ir_mem))
        self.assertEqual(crg_diff.diff_ir_dicts(ir_mem, ir_disk)[0], [])
        ir_mod = load_yaml(dump_yaml(ir_mem))
        ir_mod["clk_sources"][0]["src_type"] = "PAD"
        ir_mod["sdc_clock_inputs"][0]["source_pin_scope"] = "block_pin"
        brk, _ = crg_diff.diff_ir_dicts(ir_disk, ir_mod)
        self.assertTrue(any("src_type changed" in m for m in brk), brk)
        self.assertTrue(any("source_pin_scope changed" in m for m in brk), brk)
        ir_m1 = load_yaml(dump_yaml(ir_mem))
        ir_m2 = load_yaml(dump_yaml(ir_mem))
        ir_m1["modes"] = [{"name": "LP", "voltage_mv": 650, "gated_off": [], "clk_freqs": {"clk_a": 100.0}}]
        ir_m2["modes"] = [{"name": "LP", "voltage_mv": 650, "gated_off": [], "clk_freqs": {}}]
        brk_m, _ = crg_diff.diff_ir_dicts(ir_m1, ir_m2)
        self.assertTrue(any("removed from clk_freqs" in m for m in brk_m), brk_m)

        # 新-01: LOCAL_PLL with external ref_clk or SLEEP mode (all consumers OFF) must NOT fail
        lpll_doc = {
            "config": {"module_name": "lpll_crg", "crg_role": "SUBSYS", "subsys_name": "LP",
                       "apb_base_addr": "0x0", "apb_clk_name": "osc_24m",
                       "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
            "clk_sources": [
                {"name": "osc_24m", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
                {"name": "pll_ext", "src_type": "LOCAL_PLL", "freq_mhz_max": 400, "ref_clk": "ext_ref_clk", "async_group": "g_pe"},
                {"name": "pll_int", "src_type": "LOCAL_PLL", "freq_mhz_max": 400, "ref_clk": "clk_ref_gated", "async_group": "g_pi"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "modes": [{"name": "SLEEP", "voltage_mv": 700}],
            "clock_tree": [
                {"subsystem": "LP", "clk_name": "clk_ref_gated", "clk_src": "osc_24m", "icg_mode": "SW_ON", "modes": {"SLEEP": "OFF"}, "export_port": False},
                {"subsystem": "LP", "clk_name": "clk_pe", "clk_src": "pll_ext", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "LP", "clk_name": "clk_pi", "clk_src": "pll_int", "icg_mode": "SW_ON", "modes": {"SLEEP": "OFF"}, "export_port": True},
            ],
            "reset_tree": [],
        }
        p_lp = self.d / "lpll.yaml"
        p_lp.write_text(dump_yaml(lpll_doc))
        analyze_crg(load_crg_spec(p_lp))
        # Active consumer of pll_int when clk_ref_gated is OFF must fail
        lpll_doc["clock_tree"][2]["modes"] = {}
        p_lp.write_text(dump_yaml(lpll_doc))
        with self.assertRaisesRegex(SpecValidationError, "pll_int.*clk_ref_gated"):
            analyze_crg(load_crg_spec(p_lp))

        # 新-04 + 新-06: standalone DFT epilogue & -from get_ports, and missing ${_crg_hp} prefix rejected
        dft_sa = (out_al / "sdc/cadence/dft_modes/top_crg_dft_atspeed_capture_standalone.sdc").read_text()
        self.assertIn("set_false_path -from [get_ports dft_rst_n]", dft_sa)
        self.assertIn("unset -nocomplain _crg_hp", dft_sa)
        core_al = out_al / "sdc/cadence/modes/top_crg_default_core.sdc"
        with self.change(core_al, '"${_crg_hp}dft_scan_mode"', '"dft_scan_mode"'), self.assertRaises(ValueError):
            verify(out_al, tool="none")

    def test_full_repo_audit_regressions(self):
        """Lock down full-repo audit findings across schema, graph, stitch, diff, sdc, constraints, sva."""
        from crg_tool.gen_constraints import generate_dont_touch_tcl
        from crg_tool.gen_sva import generate_sva_sv

        # SCH-8: single-CRG PLL ref_clk cycle rejected
        cyc_doc = {
            "config": {"module_name": "cyc_crg", "crg_role": "TOP", "subsys_name": "SYS",
                       "apb_base_addr": "0x0", "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
            "clk_sources": [
                {"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
                {"name": "pll_a", "src_type": "PLL", "freq_mhz_max": 400, "ref_clk": "clk_a", "async_group": "g_pa"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [{"subsystem": "SYS", "clk_name": "clk_a", "clk_src": "pll_a", "export_port": True}],
            "reset_tree": [],
        }
        p_cyc = self.d / "cyc.yaml"
        p_cyc.write_text(dump_yaml(cyc_doc))
        with self.assertRaisesRegex(SpecValidationError, "Cycle detected|cycle"):
            analyze_crg(load_crg_spec(p_cyc))

        # SCH-9: invalid YAML auto-registered mode name rejected
        badm_doc = {
            "config": {"module_name": "badm_crg", "crg_role": "TOP", "subsys_name": "SYS",
                       "apb_base_addr": "0x0", "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
            "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"}],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [{"subsystem": "SYS", "clk_name": "clk_a", "clk_src": "osc", "icg_mode": "SW_ON",
                            "modes": {"LP/1": "OFF"}, "export_port": True}],
            "reset_tree": [],
        }
        p_badm = self.d / "badm.yaml"
        p_badm.write_text(dump_yaml(badm_doc))
        with self.assertRaises(SpecValidationError):
            load_crg_spec(p_badm)

        # CON-1 + SVA-1: dft_occ_mode=INTERNAL with 0 OCC omits shift_active*; cbc_post_cycles=0 SVA uses $past
        occ0_doc = {
            "config": {"module_name": "occ0_crg", "crg_role": "TOP", "subsys_name": "SYS",
                       "apb_base_addr": "0x0", "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                       "dft_occ_mode": "INTERNAL", "cbc_post_cycles": 0},
            "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g_osc"}],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [{"subsystem": "SYS", "clk_name": "clk_a", "clk_src": "osc", "icg_mode": "SW_ON", "export_port": True}],
            "reset_tree": [{"subsystem": "SYS", "rst_name": "rst_a_n", "rst_src": "por_rst_n", "sync_clk": "osc",
                            "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_a", "sw_rst": "SW_REL", "export_port": True}],
        }
        p_occ0 = self.d / "occ0.yaml"
        p_occ0.write_text(dump_yaml(occ0_doc))
        c_occ0 = analyze_crg(load_crg_spec(p_occ0))
        self.assertNotIn("shift_active", generate_dont_touch_tcl(c_occ0))
        self.assertIn("$past(", generate_sva_sv(c_occ0))

        # SCH-3 + SDC-1: partial stitch shared external freq conflict rejected; mixed port+pin emits single create_clock
        def _ext_sub(name, addr, freq, sp, alow=True):
            p = self.d / f"{name}.yaml"
            p.write_text(dump_yaml({
                "config": {"module_name": name, "crg_role": "SUBSYS", "subsys_name": "S",
                           "hier_instance": f"u_{name}", "apb_base_addr": addr,
                           "apb_clk_name": "clk_in", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
                "clk_sources": [{"name": "clk_in", "src_type": "TOP_IN", "freq_mhz_max": freq,
                                 "from_crg": "top_crg", "src_signal": "clk_sys", "source_pin": sp, "async_group": "g_s"}],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "rst_in_n", "src_type": "TOP_IN", "active_low": alow, "from_crg": "top_crg", "src_signal": "rst_sys_n"},
                ],
                "clock_tree": [{"subsystem": "S", "clk_name": "clk_o", "clk_src": "clk_in", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [],
            }))
            return p

        with self.assertRaisesRegex(SpecValidationError, "freq_mhz_max conflict"):
            stitch_soc_crgs([analyze_crg(load_crg_spec(_ext_sub("fa", "0x0", 100, ""))),
                             analyze_crg(load_crg_spec(_ext_sub("fb", "0x1000", 400, "")))])
        with self.assertRaisesRegex(SpecValidationError, "active_low polarity conflict"):
            stitch_soc_crgs([analyze_crg(load_crg_spec(_ext_sub("pa", "0x0", 100, "", True))),
                             analyze_crg(load_crg_spec(_ext_sub("pb", "0x1000", 100, "", False)))])
        out_mix = self.d / "out_mix"
        self.assertEqual(crg_gen.main([str(_ext_sub("ma", "0x0", 100, "board_clk")),
                                       str(_ext_sub("mb", "0x1000", 100, "")), "--run-peakrdl", "-o", str(out_mix)]), 0)
        mix_cad = (out_mix / "ma_overview/sdc/cadence/modes/ma_default_core.sdc").read_text()
        mix_viv = (out_mix / "ma_overview/sdc/vivado/modes/ma_default_core.sdc").read_text()
        self.assertIn("[add_to_collection [get_ports board_clk]", mix_cad)
        self.assertIn("[concat [get_ports board_clk]", mix_viv)
        self.assertNotIn(" -add ", mix_cad)
        verify(out_mix, tool="none")

        # DIFF-1 + DIFF-2 + DIFF-3 + DIFF-4
        from crg_tool.gen_docs import analyzed_crg_to_ir_dict
        ir0 = analyzed_crg_to_ir_dict(c_occ0)
        ir_soc0 = load_yaml(dump_yaml(ir0))
        ir_soc1 = load_yaml(dump_yaml(ir0))
        ir_soc0["config"].update(apb_base_addr="0x00000000", apb_base_addr_explicit=False)
        ir_soc1["config"].update(apb_base_addr="0x40010000", apb_base_addr_explicit=True)
        brk_own, nb_own = crg_diff.diff_ir_dicts(ir_soc0, ir_soc1)
        self.assertEqual(brk_own, [])
        self.assertTrue(any("ownership changed" in m for m in nb_own), nb_own)
        ir_anc = load_yaml(dump_yaml(ir0))
        ir_anc["config"]["auto_clk_anchor"] = False
        brk_anc, _ = crg_diff.diff_ir_dicts(ir0, ir_anc)
        self.assertTrue(any("auto_clk_anchor" in m for m in brk_anc), brk_anc)
