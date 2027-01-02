"""Regression tests for 2027-01-02 audit findings (CRG-01, CRG-02, CRG-03)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import crg_gen
from crg_tool.graph import analyze_crg
from crg_tool.schema import SpecValidationError, export_spec_to_xlsx, load_crg_spec
from crg_tool.soc_stitch import stitch_soc_crgs
from crg_tool.yaml_io import dump_yaml, load_yaml


def _minimal_doc() -> dict:
    return {
        "schema_version": "2.0",
        "config": {
            "module_name": "audit_crg",
            "crg_role": "TOP",
            "subsys_name": "AUD",
            "hier_instance": "u_audit_crg",
            "apb_base_addr": "0x0",
            "apb_clk_name": "osc",
            "apb_rst_name": "por_rst_n",
            "por_rst_name": "por_rst_n",
        },
        "clk_sources": [
            {"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
            {"name": "pll", "src_type": "PLL", "freq_mhz_max": 600, "async_group": "g_pll"},
        ],
        "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
        "modes": [
            {"name": "LP", "voltage_mv": 650},
            {"name": "NOM", "voltage_mv": 800},
        ],
        "clock_tree": [
            {
                "subsystem": "AUD",
                "clk_name": "clk_div_test",
                "clk_src": "pll",
                "div_type": "INT",
                "div_ratio": "6",
                "icg_mode": "SW_ON",
                "export_port": True,
            },
        ],
        "reset_tree": [],
    }


class TestAudit20270102(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def test_crg01_fixed_and_dynamic_divider_upper_bounds(self):
        """CRG-01: cover 1, 2, odd, even, 2^31-1 (valid) and 2^31 (rejected, no RTL/SDC emitted)."""
        # Valid fixed ratios: 1, 2, 3 (odd), 4 (even), 2^31 - 1
        for ratio in ("1", "2", "3", "4", "2147483647"):
            doc = _minimal_doc()
            doc["clock_tree"][0]["div_ratio"] = ratio
            p = self.d / f"ok_{ratio}.yaml"
            p.write_text(dump_yaml(doc), encoding="utf-8")
            rc = crg_gen.main([str(p), "--check-only"])
            self.assertEqual(rc, 0, f"ratio={ratio} should pass --check-only")

        # Out-of-bounds: 2^31 on fixed INT, fixed CLKEN, fixed SYNC_ICG, and dynamic INT
        bad_cases = [
            ("INT", "2147483648", ""),
            ("CLKEN", "2147483648", ""),
            ("SYNC_ICG", "2147483648", "sg_huge"),
            ("INT", "2-2147483648", ""),
        ]
        for idx, (dtype, dratio, sgrp) in enumerate(bad_cases):
            doc = _minimal_doc()
            doc["clock_tree"][0]["div_type"] = dtype
            doc["clock_tree"][0]["div_ratio"] = dratio
            if sgrp:
                doc["clock_tree"][0]["sync_group"] = sgrp
            p = self.d / f"bad_{idx}.yaml"
            p.write_text(dump_yaml(doc), encoding="utf-8")
            # --check-only must fail
            self.assertNotEqual(crg_gen.main([str(p), "--check-only"]), 0, f"case {dtype}:{dratio} must fail")
            # Full build must fail and emit neither RTL nor SDC
            out = self.d / f"out_bad_{idx}"
            self.assertNotEqual(crg_gen.main([str(p), "-o", str(out)]), 0)
            self.assertFalse((out / "rtl").exists(), f"RTL must not be emitted for {dtype}:{dratio}")
            self.assertFalse((out / "sdc").exists(), f"SDC must not be emitted for {dtype}:{dratio}")

    @unittest.skipUnless(shutil.which("iverilog") and shutil.which("verilator"), "requires iverilog & verilator")
    def test_crg01_primitive_elaboration_guard(self):
        """CRG-01: crg_clk_div_fixed rejects DIV_RATIO < 1 (incl. 2^31 overflow) and accepts 1,2,3,4,2^31-1."""
        lib = ROOT / "crg_lib"
        sv_sources = [
            str(lib / "crg_clk_div_fixed.sv"),
            str(lib / "crg_clk_buf.sv"),
            str(lib / "crg_rst_sync.sv"),
            str(lib / "crg_dft_rst_mux.sv"),
            str(lib / "crg_clk_or2.sv"),
            str(lib / "crg_dft_clk_mux.sv"),
        ]

        # Illegal ratios: 2^31 (signed int overflow -> -2147483648) and 0
        for bad_ratio in ("2147483648", "0"):
            tb = self.d / f"tb_bad_{bad_ratio}.sv"
            tb.write_text(
                f"""module tb_bad_{bad_ratio};
  logic clk = 1'b0, rst_n = 1'b0;
  wire o;
  crg_clk_div_fixed #(.DIV_RATIO({bad_ratio})) dut (
    .clk_in(clk), .rst_n(rst_n), .scan_mode(1'b0), .atspeed_mode(1'b0),
    .clk_out(o), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1), .scan_en(1'b0)
  );
endmodule
""",
                encoding="utf-8",
            )
            iv = subprocess.run(
                ["iverilog", "-g2012", f"-I{lib}", "-s", f"tb_bad_{bad_ratio}", "-o", str(self.d / f"iv_{bad_ratio}"), str(tb), *sv_sources],
                capture_output=True, text=True,
            )
            self.assertNotEqual(iv.returncode, 0, f"iverilog must reject DIV_RATIO={bad_ratio}")
            self.assertIn("illegal DIV_RATIO", iv.stdout + iv.stderr)
            vl = subprocess.run(
                ["verilator", "--lint-only", "-Wall", f"-I{lib}", "--top-module", f"tb_bad_{bad_ratio}", str(tb), *sv_sources],
                capture_output=True, text=True,
            )
            self.assertNotEqual(vl.returncode, 0, f"verilator must reject DIV_RATIO={bad_ratio}")
            self.assertIn("illegal DIV_RATIO", vl.stdout + vl.stderr)

        # Valid ratios: 1, 2, 3, 4, 2147483647 (2^31 - 1)
        for ok_ratio in ("1", "2", "3", "4", "2147483647"):
            tb = self.d / f"tb_ok_{ok_ratio}.sv"
            tb.write_text(
                f"""`timescale 1ns/1ps
module tb_ok_{ok_ratio} (
  input  logic clk,
  input  logic rst_n,
  output logic o
);
  crg_clk_div_fixed #(.DIV_RATIO({ok_ratio})) dut (
    .clk_in(clk), .rst_n(rst_n), .scan_mode(1'b0), .atspeed_mode(1'b0),
    .clk_out(o), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1), .scan_en(1'b0)
  );
endmodule
""",
                encoding="utf-8",
            )
            iv = subprocess.run(
                ["iverilog", "-g2012", f"-I{lib}", "-s", f"tb_ok_{ok_ratio}", "-o", str(self.d / f"iv_ok_{ok_ratio}"), str(tb), *sv_sources],
                capture_output=True, text=True,
            )
            self.assertEqual(iv.returncode, 0, f"iverilog failed for DIV_RATIO={ok_ratio}: {iv.stderr}")
            vl = subprocess.run(
                ["verilator", "--lint-only", "-Wall", "-Wno-DECLFILENAME", f"-I{lib}", "--top-module", f"tb_ok_{ok_ratio}", str(tb), *sv_sources],
                capture_output=True, text=True,
            )
            self.assertEqual(vl.returncode, 0, f"verilator failed for DIV_RATIO={ok_ratio}: {vl.stderr}")

    def test_crg02_voltage_mv_non_negative_auto_and_inherited(self):
        """CRG-02: reject negative voltage_mv in YAML & XLSX; distinguish auto-registered 0 vs user input; verify cross-CRG inheritance."""
        # 1. Negative voltage in YAML rejected
        bad_yaml = _minimal_doc()
        bad_yaml["modes"][0]["voltage_mv"] = -650
        p_bad_y = self.d / "neg_v.yaml"
        p_bad_y.write_text(dump_yaml(bad_yaml), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "non-negative"):
            load_crg_spec(p_bad_y)
        self.assertNotEqual(crg_gen.main([str(p_bad_y), "--check-only"]), 0)

        # 2. Negative voltage in Excel rejected
        good_doc = _minimal_doc()
        p_good = self.d / "good_v.yaml"
        p_good.write_text(dump_yaml(good_doc), encoding="utf-8")
        good_spec = load_crg_spec(p_good)
        good_spec.modes[0].voltage_mv = -650
        p_bad_x = self.d / "neg_v.xlsx"
        export_spec_to_xlsx(good_spec, p_bad_x)
        with self.assertRaisesRegex(SpecValidationError, "non-negative"):
            load_crg_spec(p_bad_x)

        # 3. Auto-registered mode (voltage_mv=0, auto_registered=True) vs explicit user mode (auto_registered=False)
        auto_doc = _minimal_doc()
        auto_doc["modes"] = [{"name": "RET", "voltage_mv": 0}, {"name": "NOM", "voltage_mv": 800}]
        auto_doc["clock_tree"][0]["modes"] = {"AUTO_MODE": "OFF", "RET": "OFF"}
        p_auto = self.d / "auto_v.yaml"
        p_auto.write_text(dump_yaml(auto_doc), encoding="utf-8")
        spec_auto = load_crg_spec(p_auto)
        by_name = {m.name: m for m in spec_auto.modes}
        self.assertEqual(by_name["RET"].voltage_mv, 0)
        self.assertFalse(by_name["RET"].auto_registered)
        self.assertEqual(by_name["NOM"].voltage_mv, 800)
        self.assertFalse(by_name["NOM"].auto_registered)
        self.assertEqual(by_name["AUTO_MODE"].voltage_mv, 0)
        self.assertTrue(by_name["AUTO_MODE"].auto_registered)
        # Programmatic negative voltage caught by analyze_crg defense-in-depth
        spec_auto.modes[0].voltage_mv = -1
        with self.assertRaisesRegex(SpecValidationError, "non-negative"):
            analyze_crg(spec_auto)

        # 4. Cross-CRG inherited mode preserves parent non-negative voltage_mv
        sub_doc = {
            "schema_version": "2.0",
            "config": {
                "module_name": "sub_aud_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                "hier_instance": "u_sub/u_crg", "apb_base_addr": "0x1000",
                "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc", "src_type": "TOP_IN", "freq_mhz_max": 24, "from_crg": "audit_crg", "async_group": "g_osc"},
                {"name": "clk_div_test", "src_type": "TOP_IN", "freq_mhz_max": 100, "from_crg": "audit_crg", "async_group": "g_pll"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "SUB", "clk_name": "clk_s", "clk_src": "clk_div_test", "icg_mode": "SW_ON", "export_port": True},
            ],
            "reset_tree": [],
        }
        p_sub = self.d / "sub_aud.yaml"
        p_sub.write_text(dump_yaml(sub_doc), encoding="utf-8")
        soc = stitch_soc_crgs([analyze_crg(load_crg_spec(p_good)), analyze_crg(load_crg_spec(p_sub))])
        self.assertEqual(soc.mode_map["LP"]["sub_aud_crg"].mode.voltage_mv, 650)
        self.assertTrue(soc.mode_map["LP"]["sub_aud_crg"].inherited)
        self.assertEqual(soc.mode_map["NOM"]["sub_aud_crg"].mode.voltage_mv, 800)

    def test_crg03_yaml_float_roundtrip_precision(self):
        """CRG-03: YAML snapshot preserves full float round-trip precision beyond 6 significant digits."""
        # Direct yaml_io round-trip on >6-digit floats
        sample = {
            "f1": 600.00049,
            "f2": 1234567.890123,
            "f3": 33.33333333,
            "f4": 0.0000123456789,
            "f5": 600.0,
            "f6": -0.0,
        }
        loaded = load_yaml(dump_yaml(sample))
        self.assertEqual(loaded["f1"], 600.00049)
        self.assertEqual(loaded["f2"], 1234567.890123)
        self.assertEqual(loaded["f3"], 33.33333333)
        self.assertEqual(loaded["f4"], 0.0000123456789)
        self.assertEqual(loaded["f5"], 600.0)
        self.assertEqual(loaded["f6"], 0.0)

        # End-to-end crg_gen export: original == exported XLSX == exported YAML
        doc = _minimal_doc()
        doc["clk_sources"][1]["freq_mhz_max"] = 600.00049
        doc["clk_sources"][1]["duty_cycle"] = 49.123456
        p_orig = self.d / "prec.yaml"
        p_orig.write_text(dump_yaml(doc), encoding="utf-8")
        out = self.d / "out_prec"
        self.assertEqual(crg_gen.main([str(p_orig), "-o", str(out)]), 0)

        s_orig = load_crg_spec(p_orig)
        s_xlsx = load_crg_spec(out / "specs/audit_crg.xlsx")
        s_yaml = load_crg_spec(out / "specs/audit_crg.yaml")
        for s in (s_orig, s_xlsx, s_yaml):
            pll = next(c for c in s.clk_sources if c.name == "pll")
            self.assertEqual(pll.freq_mhz_max, 600.00049)
            self.assertEqual(pll.duty_cycle, 49.123456)


if __name__ == "__main__":
    unittest.main()
