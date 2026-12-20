"""Exercise the randomized bench and formal jobs in isolated build directories."""
from pathlib import Path
import importlib.util
import os
import shutil
import sys
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class TestPrimitives(unittest.TestCase):
    def run_tool(self, command, cwd):
        env = os.environ.copy()
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        result = subprocess.run(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=300, text=True)
        self.assertEqual(result.returncode, 0, result.stdout[-4000:])
        return result.stdout

    @unittest.skipUnless(shutil.which("verilator"), "requires verilator")
    def test_stress(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_tool(["verilator", "--binary", "--timing", "--no-sched-zero-delay",
                           "--assert", "--top-module", "tb_stress_primitives", "--Mdir", tmp,
                           "-Icrg_lib", *sorted((ROOT/"crg_lib").glob("*.sv")),
                           "tb/tb_stress_primitives.sv"], ROOT)
            for seed in (2026, 42):
                with self.subTest(seed=seed):
                    log = self.run_tool([Path(tmp)/"Vtb_stress_primitives",
                                         f"+verilator+seed+{seed}"], tmp)
                    self.assertIn("PASS: 5000 transactions per variant", log)

    @unittest.skipUnless(all(shutil.which(cmd) for cmd in ("sby", "yosys", "z3"))
                         and importlib.util.find_spec("click"), "requires formal dependencies")
    def test_formal(self):
        with tempfile.TemporaryDirectory() as tmp:
            for mod in ("crg_clk_mux_n", "crg_cbc", "crg_occ", "crg_sync_div_grp"):
                with self.subTest(module=mod):
                    self.run_tool(["sby", "--prefix", str(Path(tmp)/mod), mod+".sby"], ROOT/"formal")
                    tasks = ["bmc", "prove", "cover"]
                    if mod == "crg_clk_mux_n":
                        tasks.append("induct")
                    for task in tasks:
                        status = (Path(tmp)/f"{mod}_{task}"/"status").read_text()
                        self.assertEqual(status.split()[0], "PASS", status)
