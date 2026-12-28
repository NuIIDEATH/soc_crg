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

    @unittest.skipUnless(shutil.which("verilator") and shutil.which("peakrdl"), "requires RTL tools")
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

    @unittest.skipUnless(shutil.which("verilator") and shutil.which("peakrdl"), "requires RTL tools")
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
        old = build(pin, True)
        ir = load_yaml((old / "cpu_subsys_crg/docs/cpu_subsys_crg_ir.yaml").read_text())
        self.assertEqual(ir["provenance"]["applied_block_hier"], "u_wrap/u_cpu")
        self.assertNotIn("applied_block_hier", ir["config"])
        pins = {pin, "u_cpu/" + pin}
        verify(old, external_pins=pins)
        for missing in pins:
            with self.assertRaisesRegex(ValueError, "external_source_pins"):
                verify(old, external_pins=pins - {missing})
        with self.change(old / "cpu_subsys_crg/sdc/cadence/modes/cpu_subsys_crg_default_core.sdc", pin), self.assertRaisesRegex(ValueError, "TYPO"):
            verify(old, external_pins=pins)
