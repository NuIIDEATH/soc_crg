"""Exercise the same Tcl verification paths used by the release CLI."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from crg_gen import main
from crg_tool.gen_rdl import _resolve_peakrdl_env
from crg_tool.yaml_io import dump_yaml, load_yaml
from verify_artifacts import PathMatcher, _TclSdcRunner, verify

HAS_PEAKRDL = _resolve_peakrdl_env() is not None


class TestSandbox(unittest.TestCase):
    @unittest.skipUnless(shutil.which("verilator"), "requires RTL lint")
    def test_primitive_macro_guards(self):
        for defines in ([], ["-DCRG_FORMAL"], ["-DCRG_FORMAL", "-DJASPER"]):
            subprocess.run(["verilator", "--lint-only", "-Wall", "-Icrg_lib",
                            *defines, "crg_lib/crg_occ.sv"], cwd=ROOT, check=True)
        # No global buffer model provided. Any use in the observation tree fails lint.
        subprocess.run(["verilator", "--lint-only", "-Wall", "-Icrg_lib",
                        "-DCRG_TECH_FPGA", "-DCRG_FPGA_MUX_USE_BUFGMUX",
                        "-GALLOW_DIV1=1'b1", "crg_lib/crg_clk_obs.sv"], cwd=ROOT, check=True)

    @unittest.skipUnless(HAS_PEAKRDL and shutil.which("verilator"), "requires CSR and RTL tools")
    def test_fpga_portable(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"),
                                   "--cdc-target-flow", "fpga", "--run-peakrdl", "-o", tmp]), 0)
            sdc = (out / "sdc/vivado/modes/cpu_subsys_crg_default_standalone.sdc").read_text()
            self.assertIn("read_xdc -unmanaged", sdc)
            self.assertNotIn("set_clock_sense", sdc)
            self.assertNotIn("set_sense", sdc)
            self.assertIn("DIRECTION == IN && !IS_CLOCK", sdc)
            self.assertIn("-datapath_only", sdc)
            self.assertNotIn("sync_enabler", (out / "constraints/cpu_subsys_crg_jaspergold_cdc.tcl").read_text())
            self.assertGreater(verify(out)[0], 0)

    def test_objects_and_clocks(self):
        matcher = PathMatcher({"u/gen[0]/ff", "u/clk", "u/out"})
        self.assertTrue(matcher.match(r"/u/gen\[0\].ff_reg[*]"))
        self.assertTrue(matcher.match("u/gen?0?/*"))
        self.assertFalse(matcher.match("v/*"))
        script = """
            create_clock -name c -period 2 [get_ports [list a b]]
            create_generated_clock -name d -master_clock c -source [get_pins u/clk] [get_pins u/out]
            set_clock_groups -asynchronous -group [get_clocks c] -group [get_clocks d]
            set_case_analysis 0 [get_pins -quiet [list absent u/clk]]
        """
        for extra in ("", "set_case_analysis 1 bare", "get_ports [list a no_port]",
                      "get_pins -quiet absent", "set_clock_groups -group {c missing}",
                      "create_clock -name x bare", "get_clocks -quiet missing",
                      'puts stderr "CRG warning: no shadow"', "set x $missing"):
            with self.subTest(extra=extra):
                runner = _TclSdcRunner(matcher, {"a", "b"}, set(), set())
                if extra:
                    with self.assertRaises(ValueError):
                        runner.run(script + extra, {}, ())
                else:
                    runner.run(script, {}, ())
                    self.assertEqual(runner.run_gens, {"d"})

    def test_sync_input_collection(self):
        for matcher in (PathMatcher({"sync", "sync/d_async"}), None):
            for filt in (
                "pin_direction == in && is_clock_pin == false",
                "direction == in && is_clock == false",
                "DIRECTION == IN && !IS_CLOCK",
            ):
                script = f"""
                    create_clock -name c -period 2 [get_ports a]
                    set cells [get_cells -quiet sync]
                    set pins [get_pins -quiet -of_objects $cells -filter "{filt}"]
                    if {{$pins ne "pin:sync/D"}} {{error "unexpected endpoint"}}
                    set_max_delay 1 -ignore_clock_latency -from [get_clocks c] -through [get_pins sync/d_async] -to $pins
                    foreach bad {{{{}} sync cell:unknown}} {{
                        if {{[llength [get_pins -quiet -of_objects $bad -filter "{filt}"]]}} {{error "invalid owner"}}
                    }}
                """
                _TclSdcRunner(matcher, {"a"}, set(), set()).run(script, {}, ())
                for bad in ("get_pins -of_objects sync", "set_max_delay 1 -through [get_pins sync/d_async] -to $cells"):
                    with self.assertRaises(ValueError):
                        _TclSdcRunner(matcher, {"a"}, set(), set()).run(script + bad, {}, ())
        # #01 + #16: Vivado dialect must reject empty -of_objects even with -quiet
        with self.assertRaisesRegex(ValueError, "Common 17-55"):
            _TclSdcRunner(None, {"a"}, set(), set(), dialect="vivado").run(
                'set c {}\nget_pins -quiet -of_objects $c -filter "DIRECTION == IN && !IS_CLOCK"\n', {}, ()
            )

    def test_no_backend(self):
        with patch.dict(sys.modules, tkinter=None), patch("shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "tkinter.*tclsh"):
                _TclSdcRunner(None, set(), set(), set()).run("", {}, ())

    @unittest.skipUnless(shutil.which("tclsh"), "requires tclsh")
    def test_tclsh(self):
        with patch.dict(sys.modules, tkinter=None):
            self.test_objects_and_clocks()
            self.test_sync_input_collection()
            with self.assertRaisesRegex(ValueError, "exec"):
                _TclSdcRunner(None, set(), set(), set()).run("exec echo pwned", {}, ())


@unittest.skipUnless(HAS_PEAKRDL, "requires the CSR generator")
class TestGeneratedSandbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        src = cls.base / "inputs"
        shutil.copytree(ROOT / "examples/hierarchical", src)
        cpu = src / "subsys_cpu_crg.yaml"
        spec = load_yaml(cpu.read_text())
        next(s for s in spec["clk_sources"] if s["name"] == "pll_cpu")["source_pin"] = "u_pll/OUT"
        cpu.write_text(dump_yaml(spec))
        cls.full = cls.base / "full"
        cls.partial = cls.base / "partial"
        cls.tiny = cls.base / "tiny"
        cls.generate(cls.full, src / "top_crg.yaml")
        npu = src / "subsys_npu_crg.yaml"
        spec = load_yaml((ROOT / "examples/hierarchical" / cpu.name).read_text())
        spec["config"]["apb_base_addr"] = "0x0"
        next(s for s in spec["clk_sources"] if s["name"] == "clk_sys_root")["source_pin"] = "u_top_pll/OUT"
        cpu.write_text(dump_yaml(spec))
        second = load_yaml(npu.read_text())
        second["config"]["apb_base_addr"] = "0x1000"
        npu.write_text(dump_yaml(second))
        cls.generate(cls.partial, cpu, npu)
        tiny = src / "tiny.yaml"
        tiny.write_text("""config:
  module_name: tiny
  apb_clk_name: refclk
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - {name: refclk, src_type: OSC, freq_mhz_max: 100, async_group: dom}
rst_sources:
  - {name: por_rst_n, src_type: POR, active_low: true}
clock_tree:
  - {subsystem: SYS, clk_name: clk_buf, clk_src: refclk, export_port: true}
reset_tree: []
""")
        cls.generate(cls.tiny, tiny)

    @staticmethod
    def generate(out, *specs):
        if main([*map(str, specs), "--run-peakrdl", "--no-emit-manifest", "-o", str(out)]):
            raise AssertionError("fixture generation failed")

    @contextmanager
    def changed(self, path, updated):
        text = path.read_text()
        self.assertNotEqual(text, updated)
        try:
            path.write_text(updated)
            yield
        finally:
            path.write_text(text)

    def test_full_branch_isolation(self):
        core_def = self.full / "soc_overview/sdc/cadence/modes/soc_full_default_core.sdc"
        core_lp = self.full / "soc_overview/sdc/cadence/modes/soc_full_mode_lp_core.sdc"
        self.assertFalse((self.full / "soc_overview/sdc/soc_full_sdc_manifest.yaml").exists())
        self.assertEqual(verify(self.full, tool="none"), (4, 0))
        with self.changed(core_lp, core_lp.read_text() + "\nget_pins $missing_in_lp\n"):
            with self.assertRaisesRegex(ValueError, r"mode_lp.*missing_in_lp"):
                verify(self.full, tool="none")
        # Older releases may have neither a manifest nor embedded input records.
        ir_path = self.full / "soc_overview/docs/soc_full_ir.yaml"
        ir = load_yaml(ir_path.read_text())
        ir.pop("sdc_clock_inputs")
        with self.changed(ir_path, dump_yaml(ir)):
            self.assertEqual(verify(self.full, tool="none"), (4, 0))
        text = core_def.read_text()
        old = "u_cpu_sub/u_cluster1/u_pll/OUT"
        new = "u_cpu_sub/u_cluster1/u_cpu_crg/pll_cpu"
        with self.changed(core_def, text.replace("${_crg_hp}" + old, "${_crg_hp}" + new, 1)):
            with self.assertRaisesRegex(ValueError, "macro pin"):
                verify(self.full, tool="none")
        with self.changed(core_def, "\n".join(l for l in text.splitlines() if old not in l)):
            with self.assertRaises(ValueError):
                verify(self.full, tool="none")

    def test_cdc_branches(self):
        path = self.partial / "cpu_subsys_crg/sdc/cpu_subsys_crg_vc_cdc.sdc"
        text = path.read_text()
        pins = {"u_top_pll/OUT"}
        self.assertEqual(verify(self.partial, tool="none", external_pins=pins), (2, 0))
        query = '[get_pins "${_cdc_blk}u_top_pll/OUT"]'
        for old, new in ((query, "[get_pins $bad_macro]"),
                         ("$_src_cpu_subsys_crg__clk_sys_root", "$bad_src"),
                         ("set _src_cpu_subsys_crg__clk_sys_root " + query, ""),
                         ("get_ports clk_sys_root", "get_ports bogus"),
                         ("create_generated_clock", "# create_generated_clock")):
            with self.subTest(old=old), self.changed(path, text.replace(old, new)):
                with self.assertRaises(ValueError):
                    verify(self.partial, tool="none", external_pins=pins)
        func = self.partial / "cpu_subsys_crg/sdc/cadence/modes/cpu_subsys_crg_default_core.sdc"
        with self.changed(func, func.read_text().replace("${_crg_blk_hp}u_top_pll/OUT", "${_crg_hp}clk_sys_root")):
            with self.assertRaisesRegex(ValueError, "macro pin"):
                verify(self.partial, tool="none", external_pins=pins)

    def test_structure_without_ast(self):
        path = self.full / "soc_overview/constraints/soc_full_dft_nonscan.tcl"
        with self.changed(path, "\n".join(l for l in path.read_text().splitlines()
                                         if not l.startswith("set _CRG_DEFAULT_HIER(cpu_cluster1)"))):
            with self.assertRaisesRegex(ValueError, "cpu_cluster1"):
                verify(self.full, tool="none")

    def test_safe_interpreter(self):
        func = self.tiny / "sdc/cadence/modes/tiny_default_core.sdc"
        self.assertEqual(verify(self.tiny, tool="none"), (1, 0))
        victim = self.base / "must-not-exist"
        for injected in ("exec echo pwned", f"open {{{victim}}} w", "set value $bad_src"):
            with self.changed(func, func.read_text() + "\n" + injected):
                with self.assertRaises(ValueError):
                    verify(self.tiny, tool="none")
            self.assertFalse(victim.exists())
