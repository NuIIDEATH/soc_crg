"""Run consecutive writes through the generated APB CSR and bound assertions."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from crg_tool.yaml_io import dump_yaml, load_yaml


from crg_tool.gen_rdl import _resolve_peakrdl_env

@unittest.skipUnless(shutil.which("verilator") and _resolve_peakrdl_env() is not None, "requires RTL and CSR tools")
class TestMuxBackToBack(unittest.TestCase):
    def simulate(self, stages, *, cold=False):
        spec = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text())
        cfg = spec["config"]
        cfg["cdc_sync_stages"] = stages
        if cold:
            cfg["apb_rst_name"] = cfg["por_rst_name"]
            # Keep the same CSR map and 300 MHz / 3 APB clock, without the CPU DVFS table.
            spec["modes"] = []
            for row in spec["clock_tree"] + spec["clk_sources"]:
                row.pop("modes", None)
                if row.get("name") == "pll_cpu":
                    row["freq_mhz_max"] = 500

        with tempfile.TemporaryDirectory() as tmp:
            def run(*args):
                proc = subprocess.run(args, cwd=tmp, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, timeout=120)
                self.assertEqual(proc.returncode, 0, proc.stdout[-3000:])
                return proc.stdout

            Path(tmp, "cpu.yaml").write_text(dump_yaml(spec))
            run(sys.executable, ROOT / "tools/crg_gen.py", "cpu.yaml", "--run-peakrdl", "-o", "out")
            run("verilator", "--binary", "--timing", "--assert", "-j", "4",
                "-Wno-PINMISSING", "-Wno-fatal", "-DCRG_SVA_AUTO_BIND",
                "-f", "out/rtl/crg_filelist_abs.f", "out/dv/cpu_subsys_crg_sva.sv",
                ROOT / "tests/tb_mux_back_to_back.sv", "--top", "tb_mux_back_to_back")
            for request in ((0, 3) if cold else (0, 2)):
                with self.subTest(stages=stages, cold=cold, request=request):
                    log = run("obj_dir/Vtb_mux_back_to_back", f"+REQUEST={request}",
                              *(["+COLD"] if cold else []))
                    self.assertIn(f"PASS request={request} cycles=", log)

    def test_warm(self):
        for stages in (2, 3, 4):
            with self.subTest(stages=stages):
                self.simulate(stages)

    def test_cold(self):
        self.simulate(2, cold=True)
