"""Regression tests for Static SDC Instance Anchors, hw_req_src_clk CDC closure,
Manifest v1.2 incremental fields, and end-to-end ETM pruning simulation.
"""

from __future__ import annotations

import contextlib
import io
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import crg_diff
import crg_gen
from crg_tool.gen_docs import analyzed_crg_to_ir_dict
from crg_tool.gen_rdl import _resolve_peakrdl_env
from crg_tool.graph import analyze_crg
from crg_tool.schema import SpecValidationError, export_spec_to_xlsx, load_crg_spec
from crg_tool.soc_stitch import stitch_soc_crgs
from crg_tool.yaml_io import dump_yaml, load_yaml
from verify_artifacts import _TclSdcRunner, _verify_static_anchors, verify


def _prune_sdc_for_etm(
    sdc_text: str,
    pruned_crgs: set[str],
    shared_root_clocks: list[dict],
    clock_periods_ns: dict[str, float],
    *,
    hp_prefix: str = "",
) -> str:
    """Simulate soc_sdc zero-regex ETM pruning using only @crg_* anchors and Manifest v1.2."""
    out: list[str] = []
    skip_until: str | None = None
    sr_by_clk = {r["clock"]: r for r in shared_root_clocks}

    for line in sdc_text.splitlines():
        s = line.strip()
        if skip_until is not None:
            if s == skip_until:
                skip_until = None
            continue
        if s.startswith("# @crg_inst_begin "):
            cid = s.split()[2]
            if cid in pruned_crgs:
                skip_until = f"# @crg_inst_end {cid}"
                continue
        if s.startswith("# @crg_hw_req_cross_begin "):
            parts = s.split()
            dst_c, src_c, hw_p = parts[2], parts[3], parts[4]
            if dst_c in pruned_crgs or src_c in pruned_crgs:
                skip_until = f"# @crg_hw_req_cross_end {dst_c} {src_c} {hw_p}"
                continue
        if s.startswith("# @crg_shared_root_begin "):
            clk = s.split()[2]
            rec = sr_by_clk.get(clk)
            if rec and any(p["crg_id"] in pruned_crgs for p in rec["pins"]):
                surviving = [p["rel_pin"] for p in rec["pins"] if p["crg_id"] not in pruned_crgs]
                if rec.get("target_kind", "crg_pins") != "crg_pins":
                    if not surviving:
                        skip_until = "# @crg_shared_root_end"
                        continue
                    out.append(line)
                    continue
                skip_until = "# @crg_shared_root_end"
                if surviving:
                    per = float(rec["period_ns"])
                    fall = round(per * float(rec["duty_cycle"]) / 100.0, 4)
                    if len(surviving) == 1:
                        tgt = f'[get_pins "{hp_prefix}{surviving[0]}"]'
                    else:
                        plist = " ".join(f'"{hp_prefix}{p}"' for p in surviving)
                        tgt = f"[get_pins [list {plist}]]"
                    out.append(f"create_clock -name {clk} -period {per:.4f} -waveform {{0 {fall:.4f}}} {tgt}")
                continue
        out.append(line)
    return "\n".join(out) + "\n"


class TestEtmAnchorsAndHwReq(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def _run_gen(self, out_name: str, *specs: Path, peakrdl: bool = True) -> Path:
        out = self.d / out_name
        argv = [*map(str, specs), "-o", str(out)]
        if peakrdl and _resolve_peakrdl_env() is not None:
            argv.append("--run-peakrdl")
        self.assertEqual(crg_gen.main(argv), 0)
        return out

    def test_hw_req_drc_and_xlsx_warning_and_rtl_sig(self):
        """DRC negative cases, YAML-only export warning, and _rtl_sig invariance."""
        base = {
            "config": {
                "module_name": "drc_crg", "crg_role": "TOP", "subsys_name": "SYS",
                "apb_base_addr": "0x0", "apb_clk_name": "osc",
                "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
                {"name": "pll", "src_type": "PLL", "freq_mhz_max": 400, "async_group": "g_pll"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "SYS", "clk_name": "clk_ce", "clk_src": "pll", "div_type": "CLKEN", "div_ratio": "2", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_a", "clk_src": "pll", "icg_mode": "SW_ON_HW", "hw_req_src_clk": "osc", "export_port": True},
            ],
            "reset_tree": [],
        }
        p = self.d / "valid.yaml"
        p.write_text(dump_yaml(base), encoding="utf-8")
        spec = load_crg_spec(p)
        crg = analyze_crg(spec)
        # export_spec_to_xlsx prints warning to stderr for YAML-only hw_req_src_clk
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            export_spec_to_xlsx(spec, self.d / "valid.xlsx")
        self.assertIn("hw_req_src_clk", buf.getvalue())

        # Negative 1: hw_cg=False with hw_req_src_clk -> SpecValidationError
        bad1 = load_yaml(dump_yaml(base))
        bad1["clock_tree"][1]["icg_mode"] = "SW_ON"
        p1 = self.d / "bad1.yaml"
        p1.write_text(dump_yaml(bad1), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "hw_req_src_clk"):
            load_crg_spec(p1)

        # Negative 2: target CLKEN pulse node -> SpecValidationError
        bad2 = load_yaml(dump_yaml(base))
        bad2["clock_tree"][1]["hw_req_src_clk"] = "clk_ce"
        p2 = self.d / "bad2.yaml"
        p2.write_text(dump_yaml(bad2), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "CLKEN"):
            analyze_crg(load_crg_spec(p2))

        # Negative 3: unknown local clock -> SpecValidationError
        bad3 = load_yaml(dump_yaml(base))
        bad3["clock_tree"][1]["hw_req_src_clk"] = "no_such_clk"
        p3 = self.d / "bad3.yaml"
        p3.write_text(dump_yaml(bad3), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "not found"):
            analyze_crg(load_crg_spec(p3))

        # Negative 4: Full stitch unknown src_crg -> SpecValidationError
        bad4 = load_yaml(dump_yaml(base))
        bad4["clock_tree"][1]["hw_req_src_clk"] = "ghost_crg.clk_x"
        p4 = self.d / "bad4.yaml"
        p4.write_text(dump_yaml(bad4), encoding="utf-8")
        # Single-CRG compile degrades gracefully (resolved_in_crg=false + stderr warning)
        buf2 = io.StringIO()
        with contextlib.redirect_stderr(buf2):
            out4 = self._run_gen("out_degrade", p4, peakrdl=False)
        self.assertIn("degraded to resolved_in_crg=false", buf2.getvalue())
        man4 = load_yaml((out4 / "sdc/drc_crg_sdc_manifest.yaml").read_text(encoding="utf-8"))
        hw4 = man4["hw_req_inputs"][0]
        self.assertFalse(hw4["resolved_in_crg"])
        self.assertIsNone(hw4["src_crg_id"])
        self.assertEqual(hw4["crg_id"], "drc_crg")
        # Full stitch with TOP + sub referencing ghost_crg must raise SpecValidationError
        sub_ok = {
            "config": {
                "module_name": "sub_ok", "crg_role": "SUBSYS", "subsys_name": "SUB",
                "hier_instance": "u_sub/u_crg", "apb_base_addr": "0x1000",
                "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [{"name": "osc", "src_type": "TOP_IN", "freq_mhz_max": 24, "from_crg": "drc_crg", "async_group": "g_osc"}],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [{"subsystem": "SUB", "clk_name": "clk_s", "clk_src": "osc", "icg_mode": "SW_ON_HW",
                            "hw_req_src_clk": "ghost_crg.clk_x", "export_port": True}],
            "reset_tree": [],
        }
        p_sub = self.d / "sub_ok.yaml"
        p_sub.write_text(dump_yaml(sub_ok), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "unknown CRG 'ghost_crg'"):
            stitch_soc_crgs([crg, analyze_crg(load_crg_spec(p_sub))])

        # Multi-instance _rtl_sig must ignore hw_req_src_clk (two instances with same module_name, different hw_req_src_clk)
        s_a = load_yaml(dump_yaml(sub_ok))
        s_b = load_yaml(dump_yaml(sub_ok))
        s_a["config"]["hier_instance"] = "u_sub0/u_crg"
        s_a["config"]["apb_base_addr"] = "0x1000"
        s_a["clock_tree"][0]["hw_req_src_clk"] = "drc_crg.pll"
        s_b["config"]["hier_instance"] = "u_sub1/u_crg"
        s_b["config"]["apb_base_addr"] = "0x2000"
        s_b["clock_tree"][0]["hw_req_src_clk"] = "EXTERNAL"
        pa, pb = self.d / "sa.yaml", self.d / "sb.yaml"
        pa.write_text(dump_yaml(s_a), encoding="utf-8")
        pb.write_text(dump_yaml(s_b), encoding="utf-8")
        c_sa = analyze_crg(load_crg_spec(pa))
        c_sb = analyze_crg(load_crg_spec(pb))
        c_sa.spec.config.mount_path = "sub0"
        c_sb.spec.config.mount_path = "sub1"
        soc_mi = stitch_soc_crgs([crg, c_sa, c_sb])
        self.assertEqual(len(soc_mi.crgs), 3)

    @unittest.skipUnless(shutil.which("verilator") and _resolve_peakrdl_env() is not None, "requires Verilator & PeakRDL")
    def test_hw_req_modes_vector_bit_order_and_cross_crg(self):
        """Same-CRG async/same-domain/OFF modes, cross-CRG hw_req anchors, SYNC_DIV LSB & CBC MSB vector expansion."""
        top_doc = {
            "config": {
                "module_name": "top_hw_crg", "crg_role": "TOP", "subsys_name": "TOP",
                "hier_instance": "u_top_crg", "apb_base_addr": "0x0",
                "apb_clk_name": "clk_apb", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                "cdc_sync_stages": 2,
            },
            "modes": [
                {"name": "TURBO", "voltage_mv": 900, "sub_modes": {"sub": "TURBO"}},
                {"name": "MID", "voltage_mv": 800, "sub_modes": {"sub": "MID"}},
                {"name": "LP", "voltage_mv": 700, "sub_modes": {"sub": "LP"}},
            ],
            "clk_sources": [
                {"name": "osc_24m", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "dom_osc"},
                {"name": "pll_sys", "src_type": "PLL", "freq_mhz_max": 1000, "async_group": "dom_pll"},
                {"name": "ext_ref", "src_type": "PLL", "freq_mhz_max": 200, "duty_cycle": 40, "source_pin": "CRG_PIN", "async_group": "dom_ext"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "TOP", "clk_name": "clk_apb", "clk_src": "osc_24m", "icg_mode": "FIXED_ON", "export_port": True},
                # Launch source that is PLL in TURBO (async to osc_24m), osc_24m in MID (same domain), OFF in LP
                {"subsystem": "TOP", "clk_name": "clk_ctrl", "clk_src": "osc_24m, pll_sys", "mux_type": "GF_MUX",
                 "sta_mux_policy": "LOCK_MAX", "icg_mode": "SW_ON",
                 "modes": {"TURBO": "pll_sys", "MID": "osc_24m", "LP": "OFF"}, "export_port": True},
                # Same-CRG scalar hw_req captured by osc_24m, launched by clk_ctrl
                {"subsystem": "TOP", "clk_name": "clk_same_hw", "clk_src": "osc_24m", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "clk_ctrl", "export_port": True},
                # 2-channel SYNC_DIV (LSB-first: ch0->bit0 resolved, ch1->bit1 EXTERNAL)
                {"subsystem": "TOP", "clk_name": "clk_sdiv0", "clk_src": "pll_sys", "div_type": "SYNC_ICG",
                 "div_ratio": "2", "sync_group": "sg_fab", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "osc_24m", "export_port": True},
                {"subsystem": "TOP", "clk_name": "clk_sdiv1", "clk_src": "pll_sys", "div_type": "SYNC_ICG",
                 "div_ratio": "4", "sync_group": "sg_fab", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "EXTERNAL", "export_port": True},
                # 2-channel CBC (MSB-first: ch0->bit1 resolved, ch1->bit0 EXTERNAL)
                {"subsystem": "TOP", "clk_name": "clk_cbc0", "clk_src": "pll_sys", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "osc_24m", "export_port": True},
                {"subsystem": "TOP", "clk_name": "clk_cbc1", "clk_src": "pll_sys", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "EXTERNAL", "export_port": True},
            ],
            "reset_tree": [
                {"subsystem": "TOP", "rst_name": "rst_cbc_n", "rst_src": "por_rst_n", "sync_clk": "pll_sys",
                 "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_cbc0, clk_cbc1", "sw_rst": "SW_REL", "export_port": True},
            ],
        }
        sub_doc = {
            "config": {
                "module_name": "sub_hw_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                "hier_instance": "u_sub/u_sub_crg", "apb_base_addr": "0x1000",
                "apb_clk_name": "ext_ref", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                "cdc_sync_stages": 2,
            },
            "modes": [
                {"name": "TURBO", "voltage_mv": 900},
                {"name": "MID", "voltage_mv": 800},
                {"name": "LP", "voltage_mv": 700},
            ],
            "clk_sources": [
                {"name": "ext_ref", "src_type": "TOP_IN", "freq_mhz_max": 200, "from_crg": "top_hw_crg", "async_group": "dom_ext"},
                {"name": "pll_sub", "src_type": "LOCAL_PLL", "freq_mhz_max": 500, "async_group": "dom_sub"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                # Cross-CRG hw_req: dst=sub_hw_crg (dom_sub), src=top_hw_crg.clk_apb (dom_osc)
                {"subsystem": "SUB", "clk_name": "clk_sub_core", "clk_src": "pll_sub", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "top_hw_crg.clk_apb", "export_port": True},
            ],
            "reset_tree": [],
        }
        p_top = self.d / "top_hw.yaml"
        p_sub = self.d / "sub_hw.yaml"
        p_top.write_text(dump_yaml(top_doc), encoding="utf-8")
        p_sub.write_text(dump_yaml(sub_doc), encoding="utf-8")
        out = self._run_gen("out_hw_soc", p_top, p_sub, peakrdl=True)
        # Full Verilator AST + Anchor + Manifest v1.2 conservation + bit_index verification
        verify(out)

        ov_sdc = out / "soc_overview/sdc"
        man = load_yaml((ov_sdc / "soc_full_sdc_manifest.yaml").read_text(encoding="utf-8"))
        hw_by_port = {h["port"]: h for h in man["hw_req_inputs"]}

        # SYNC_DIV LSB-first: sdiv0 -> bit_index=0 (resolved), sdiv1 -> bit_index=1 (EXTERNAL)
        self.assertTrue(hw_by_port["hw_clk_req_clk_sdiv0"]["is_vector"])
        self.assertEqual(hw_by_port["hw_clk_req_clk_sdiv0"]["bit_index"], 0)
        self.assertEqual(hw_by_port["hw_clk_req_clk_sdiv0"]["data_pin_suffixes"], ["/d_async[0]"])
        self.assertTrue(hw_by_port["hw_clk_req_clk_sdiv0"]["resolved_in_crg"])
        self.assertEqual(hw_by_port["hw_clk_req_clk_sdiv1"]["bit_index"], 1)
        self.assertFalse(hw_by_port["hw_clk_req_clk_sdiv1"]["resolved_in_crg"])

        # CBC MSB-first: cbc0 -> bit_index=1 (resolved), cbc1 -> bit_index=0 (EXTERNAL)
        self.assertTrue(hw_by_port["hw_clk_req_clk_cbc0"]["is_vector"])
        self.assertEqual(hw_by_port["hw_clk_req_clk_cbc0"]["bit_index"], 1)
        self.assertEqual(hw_by_port["hw_clk_req_clk_cbc0"]["data_pin_suffixes"], ["/d_async[1]"])
        self.assertTrue(hw_by_port["hw_clk_req_clk_cbc0"]["resolved_in_crg"])
        self.assertEqual(hw_by_port["hw_clk_req_clk_cbc1"]["bit_index"], 0)
        self.assertFalse(hw_by_port["hw_clk_req_clk_cbc1"]["resolved_in_crg"])

        # Cross-CRG hw_req metadata
        self.assertTrue(hw_by_port["hw_clk_req_clk_sub_core"]["resolved_in_crg"])
        self.assertEqual(hw_by_port["hw_clk_req_clk_sub_core"]["crg_id"], "sub_hw_crg")
        self.assertEqual(hw_by_port["hw_clk_req_clk_sub_core"]["src_crg_id"], "top_hw_crg")
        self.assertEqual(hw_by_port["hw_clk_req_clk_sub_core"]["src_clk"], "top_hw_crg.clk_apb")

        # Multi-pin shared root `ext_ref` promoted to shared_root_clocks with self-contained period_ns + duty_cycle
        sr_clks = man["default_view"]["shared_root_clocks"]
        self.assertEqual([r["clock"] for r in sr_clks], ["ext_ref"])
        self.assertEqual(sr_clks[0]["owner_crg"], "top_hw_crg")
        self.assertEqual(sr_clks[0]["period_ns"], 5.0)
        self.assertEqual(sr_clks[0]["duty_cycle"], 40.0)
        self.assertEqual(len(sr_clks[0]["pins"]), 2)

        # Verify per-mode hw_req CDC behavior across TURBO (async), MID (same domain), LP (OFF)
        turbo_core = (ov_sdc / "cadence/modes/soc_full_mode_turbo_core.sdc").read_text(encoding="utf-8")
        mid_core = (ov_sdc / "cadence/modes/soc_full_mode_mid_core.sdc").read_text(encoding="utf-8")
        lp_core = (ov_sdc / "cadence/modes/soc_full_mode_lp_core.sdc").read_text(encoding="utf-8")

        # TURBO: clk_same_hw (osc_24m vs pll_sys -> min(1ns, 41.67ns)=1ns) inside @crg_inst top_hw_crg
        self.assertIn("u_top_crg/u_clk_tree/u_clk_same_hw/gen_hw_req/u_sync_hw_req/d_async", turbo_core)
        self.assertIn("set_max_delay 1 -ignore_clock_latency -from [get_clocks {pll_sys}]", turbo_core)
        # MID (same domain osc_24m) and LP (clk_ctrl OFF): clk_same_hw CDC skipped
        self.assertNotIn("u_clk_same_hw/gen_hw_req/u_sync_hw_req", mid_core)
        self.assertNotIn("u_clk_same_hw/gen_hw_req/u_sync_hw_req", lp_core)

        # Vector bit-exactness: SYNC_DIV bit 0 only (not bit 1), CBC bit 1 only (not bit 0)
        self.assertIn(r"u_sync_grp_sg_fab/gen_hw_req/u_sync_hw_req/d_async\[0\]", turbo_core)
        self.assertNotIn(r"u_sync_grp_sg_fab/gen_hw_req/u_sync_hw_req/d_async\[1\]", turbo_core)
        self.assertIn(r"u_cbc_rst_cbc_n/gen_hw_req/u_sync_hw_req/d_async\[1\]", turbo_core)
        self.assertNotIn(r"u_cbc_rst_cbc_n/gen_hw_req/u_sync_hw_req/d_async\[0\]", turbo_core)

        # Cross-CRG hw_req wrapped in @crg_hw_req_cross_begin/end OUTSIDE @crg_inst
        self.assertIn("# @crg_hw_req_cross_begin sub_hw_crg top_hw_crg hw_clk_req_clk_sub_core", turbo_core)
        self.assertIn("# @crg_hw_req_cross_end sub_hw_crg top_hw_crg hw_clk_req_clk_sub_core", turbo_core)
        self.assertIn("# @crg_shared_root_begin ext_ref", turbo_core)

        # Gate 3: Real ETM pruning simulation on shared_root owner_crg (`top_hw_crg`) AND downstream (`sub_hw_crg`)
        def_core = (ov_sdc / "cadence/modes/soc_full_default_core.sdc").read_text(encoding="utf-8")
        # 3a. Prune owner_crg (`top_hw_crg`): ext_ref re-emitted on surviving u_sub/u_sub_crg/ext_ref; sub_hw_crg runs cleanly
        pruned_top = _prune_sdc_for_etm(
            def_core,
            {"top_hw_crg"},
            man["default_view"]["shared_root_clocks"],
            man["default_view"]["clock_periods_ns"],
        )
        self.assertNotIn("u_top_crg", pruned_top)
        self.assertNotIn("@crg_hw_req_cross_begin", pruned_top)
        self.assertIn('create_clock -name ext_ref -period 5.0000 -waveform {0 2.0000}', pruned_top)
        self.assertIn('u_sub/u_sub_crg/ext_ref', pruned_top)
        runner = _TclSdcRunner(None, set(), set(), set(), dialect="cadence")
        runner.run(pruned_top, {"CRG_HIER_PREFIX": ""}, {})
        self.assertIn("ext_ref", runner.run_defined_clocks)
        self.assertIn("pll_sub", runner.run_defined_clocks)

        # 3b. Prune downstream (`sub_hw_crg`): ext_ref re-emitted on surviving u_top_crg/ext_ref; top_hw_crg runs cleanly
        pruned_sub = _prune_sdc_for_etm(
            def_core,
            {"sub_hw_crg"},
            man["default_view"]["shared_root_clocks"],
            man["default_view"]["clock_periods_ns"],
        )
        self.assertNotIn("u_sub/u_sub_crg", pruned_sub)
        self.assertNotIn("@crg_hw_req_cross_begin", pruned_sub)
        runner2 = _TclSdcRunner(None, {"osc_24m"}, set(), set(), dialect="cadence")
        runner2.run(pruned_sub, {"CRG_HIER_PREFIX": ""}, {})
        self.assertIn("ext_ref", runner2.run_defined_clocks)
        self.assertIn("pll_sys", runner2.run_defined_clocks)

    @unittest.skipUnless(shutil.which("verilator") and _resolve_peakrdl_env() is not None, "requires Verilator & PeakRDL")
    def test_etm_pruning_on_hierarchical_soc_and_bidirectional_waves(self):
        """End-to-end ETM pruning of `npu` on hierarchical soc_full (default/TURBO/atspeed_capture) + bidirectional multi-wave."""
        # 1. Hierarchical soc_full ETM pruning of `npu`
        out_hier = self._run_gen("out_hier", ROOT / "examples/hierarchical/top_crg.yaml", peakrdl=True)
        verify(out_hier)
        ov_sdc = out_hier / "soc_overview/sdc"
        man = load_yaml((ov_sdc / "soc_full_sdc_manifest.yaml").read_text(encoding="utf-8"))
        self.assertIn("crg_instances", man)
        self.assertEqual(set(man["crg_instances"]), {"top_crg", "cpu_cluster0", "cpu_cluster1", "npu", "peri"})

        for dialect in ("synopsys", "cadence", "vivado"):
            for rel, view_d in (
                (f"{dialect}/modes/soc_full_default_core.sdc", man["default_view"]),
                (f"{dialect}/modes/soc_full_mode_turbo_core.sdc", next(m for m in man["modes"] if m["name"] == "TURBO")),
                (f"{dialect}/dft_modes/soc_full_dft_atspeed_capture.sdc", man["default_view"]),
            ):
                txt = (ov_sdc / rel).read_text(encoding="utf-8")
                pruned = _prune_sdc_for_etm(
                    txt,
                    {"npu"},
                    view_d["shared_root_clocks"],
                    view_d["clock_periods_ns"],
                )
                self.assertNotIn("u_npu_sub/u_npu_crg", pruned, f"{rel}: residual npu path after ETM prune")
                runner = _TclSdcRunner(None, {"osc_24m", "osc_32k"}, set(), set(), dialect=dialect)
                runner.run(pruned, {"CRG_HIER_PREFIX": ""}, {})
                if "dft_modes" not in rel:
                    for npu_clk in view_d["inst_clocks"]["npu"]:
                        self.assertNotIn(npu_clk, runner.run_defined_clocks)
                    self.assertIn("pll_sys", runner.run_defined_clocks)

        # 2. Bidirectional multi-wave stitch: PHY recovered clock returning to TOP CRG
        top_bi = {
            "config": {
                "module_name": "top_bi_crg", "crg_role": "TOP", "subsys_name": "TOP",
                "hier_instance": "u_top_crg", "apb_base_addr": "0x0",
                "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
                {"name": "clk_phy_rec", "src_type": "TOP_IN", "freq_mhz_max": 125, "from_crg": "phy_bi_crg", "async_group": "g_phy"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "TOP", "clk_name": "clk_ref_out", "clk_src": "osc", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "TOP", "clk_name": "clk_mac_rx", "clk_src": "clk_phy_rec", "div_type": "INT", "div_ratio": "2", "icg_mode": "SW_ON", "export_port": True},
            ],
            "reset_tree": [],
        }
        phy_bi = {
            "config": {
                "module_name": "phy_bi_crg", "crg_role": "SUBSYS", "subsys_name": "PHY",
                "hier_instance": "u_phy/u_phy_crg", "apb_base_addr": "0x1000",
                "apb_clk_name": "clk_ref_out", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "clk_ref_out", "src_type": "TOP_IN", "freq_mhz_max": 24, "from_crg": "top_bi_crg", "async_group": "g_osc"},
                {"name": "pll_phy", "src_type": "LOCAL_PLL", "freq_mhz_max": 250, "async_group": "g_phy"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "PHY", "clk_name": "clk_phy_rec", "clk_src": "pll_phy", "div_type": "INT", "div_ratio": "2", "icg_mode": "SW_ON", "export_port": True},
            ],
            "reset_tree": [],
        }
        p_tb, p_pb = self.d / "top_bi.yaml", self.d / "phy_bi.yaml"
        p_tb.write_text(dump_yaml(top_bi), encoding="utf-8")
        p_pb.write_text(dump_yaml(phy_bi), encoding="utf-8")
        out_bi = self._run_gen("out_bi", p_tb, p_pb, peakrdl=True)
        verify(out_bi)
        bi_core = (out_bi / "soc_overview/sdc/cadence/modes/soc_full_default_core.sdc").read_text(encoding="utf-8")
        # top_bi_crg spans >= 2 closed @crg_inst blocks (init + cont + CDC)
        self.assertGreaterEqual(bi_core.count("# @crg_inst_begin top_bi_crg u_top_crg"), 2)
        self.assertEqual(
            bi_core.count("# @crg_inst_begin top_bi_crg u_top_crg"),
            bi_core.count("# @crg_inst_end top_bi_crg"),
        )

        # 3. Partial Stitch (no TOP): external_boundary_clocks outside @crg_inst + out-of-scope hw_req degrades
        sub1 = {
            "config": {
                "module_name": "p_sub1_crg", "crg_role": "SUBSYS", "subsys_name": "S1",
                "hier_instance": "u_s1/u_crg", "apb_base_addr": "0x1000",
                "apb_clk_name": "osc_ext", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc_ext", "src_type": "TOP_IN", "freq_mhz_max": 24, "from_crg": "top_missing", "async_group": "g_osc"},
                {"name": "pll_s1", "src_type": "LOCAL_PLL", "freq_mhz_max": 400, "async_group": "g_s1"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "S1", "clk_name": "clk_s1", "clk_src": "pll_s1", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "top_missing.clk_top", "export_port": True},
            ],
            "reset_tree": [],
        }
        sub2 = {
            "config": {
                "module_name": "p_sub2_crg", "crg_role": "SUBSYS", "subsys_name": "S2",
                "hier_instance": "u_s2/u_crg", "apb_base_addr": "0x2000",
                "apb_clk_name": "osc_ext", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc_ext", "src_type": "TOP_IN", "freq_mhz_max": 24, "from_crg": "top_missing", "async_group": "g_osc"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "S2", "clk_name": "clk_s2", "clk_src": "osc_ext", "icg_mode": "SW_ON", "export_port": True},
            ],
            "reset_tree": [],
        }
        p_s1, p_s2 = self.d / "p_sub1.yaml", self.d / "p_sub2.yaml"
        p_s1.write_text(dump_yaml(sub1), encoding="utf-8")
        p_s2.write_text(dump_yaml(sub2), encoding="utf-8")
        out_p = self._run_gen("out_partial", p_s1, p_s2, peakrdl=True)
        verify(out_p)
        p_man_path = next(out_p.glob("*_overview/sdc/*_sdc_manifest.yaml"))
        p_man = load_yaml(p_man_path.read_text(encoding="utf-8"))
        self.assertEqual(p_man["default_view"]["external_boundary_clocks"], ["osc_ext"])
        hw_p = {h["port"]: h for h in p_man["hw_req_inputs"]}["hw_clk_req_clk_s1"]
        self.assertFalse(hw_p["resolved_in_crg"])
        self.assertIsNone(hw_p["src_crg_id"])
        self.assertEqual(hw_p["crg_id"], "p_sub1_crg")
        p_core = next(out_p.glob("*_overview/sdc/cadence/modes/*_default_core.sdc")).read_text(encoding="utf-8")
        self.assertIn("# @crg_ext_root_begin osc_ext", p_core)

    def test_review_regressions_and_anchor_negative_cases(self):
        """Cover negative anchor checks, shared port/macro roots, standalone hw_req input_delay, clk_obs, SCAN/unexported DRC, and crg_diff."""
        # 1. Negative _verify_static_anchors cases
        dummy_p = self.d / "bad.sdc"
        hier = {"top": "u_top", "sub": "u_sub"}
        bad_cases = [
            ("# @crg_inst_begin top u_top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\n# @crg_inst_end top\n", "nested"),
            ("# @crg_inst_begin top u_top\n# @crg_inst_end sub\n", "unmatched"),
            ("# @crg_inst_begin top u_top\nset_case_analysis 0 [get_pins u_top/x]\n", "unclosed"),
            ("# @crg_inst_begin top u_top\n# @crg_inst_end top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\nset_false_path -from [all_inputs]\n", "stray"),
            ("# @crg_inst_begin top u_top\n# @crg_inst_end top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\nunset -nocomplain _crg_hp; set_false_path -from [all_inputs]\n", "stray"),
            ("# @crg_inst_begin top u_top\n# @crg_unknown_tag foo\n# @crg_inst_end top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\n", "unknown @crg_"),
            ("# @crg_inst_begin top u_top\n# @crg_ext_root_begin osc\n# @crg_ext_root_end\n# @crg_inst_end top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\n", "invalid @crg_ext_root_begin"),
            ("# @crg_inst_begin top u_top\n# @crg_shared_root_begin osc\n# @crg_shared_root_end\n# @crg_inst_end top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\n", "must sit outside"),
        ]
        for txt, pat in bad_cases:
            with self.assertRaisesRegex(ValueError, pat):
                _verify_static_anchors(
                    dummy_p, txt, hier,
                    allow_ext_root=True, allow_nested_ext=False,
                    allow_shared_root=True, allow_hw_req_cross=True,
                )
        with self.assertRaisesRegex(ValueError, "missing expected standalone section marker"):
            _verify_static_anchors(
                dummy_p,
                "# @crg_inst_begin top u_top\n# @crg_inst_end top\n# @crg_inst_begin sub u_sub\n# @crg_inst_end sub\n",
                hier,
                stop_at_marker="# Unified Static Clock Groups & Layer 1 Bounds",
            )

        # 2. Single-CRG standalone hw_req input_delay binding + CLKEN hw_req + clk_obs user clock + SCAN DRC + crg_diff
        single_doc = {
            "config": {
                "module_name": "s_rev_crg", "crg_role": "TOP", "subsys_name": "TOP",
                "hier_instance": "u_s_rev", "apb_base_addr": "0x0",
                "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                "enable_clk_obs": False,
            },
            "clk_sources": [
                {"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
                {"name": "pll", "src_type": "PLL", "freq_mhz_max": 400, "async_group": "g_pll"},
                {"name": "scan_clk", "src_type": "SCAN", "freq_mhz_max": 50},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "TOP", "clk_name": "clk_hw", "clk_src": "pll", "icg_mode": "SW_ON_HW",
                 "hw_req_src_clk": "osc", "export_port": True},
                {"subsystem": "TOP", "clk_name": "clk_ce", "clk_src": "pll", "div_type": "CLKEN", "div_ratio": "4",
                 "icg_mode": "SW_ON_HW", "hw_req_src_clk": "osc", "export_port": True},
                {"subsystem": "TOP", "clk_name": "clk_obs", "clk_src": "osc, pll", "mux_type": "GF_MUX",
                 "sta_mux_policy": "LOCK_MAX", "icg_mode": "NONE", "export_port": True},
                {"subsystem": "TOP", "clk_name": "clk_priv", "clk_src": "pll", "div_type": "INT", "div_ratio": "2",
                 "icg_mode": "SW_ON", "export_port": False},
            ],
            "reset_tree": [],
        }
        p_s = self.d / "s_rev.yaml"
        p_s.write_text(dump_yaml(single_doc), encoding="utf-8")
        out_s = self._run_gen("out_s_rev", p_s, peakrdl=False)
        sa_txt = (out_s / "sdc/cadence/modes/s_rev_crg_default_standalone.sdc").read_text(encoding="utf-8")
        # Resolved hw_clk_req bound to launch clock `osc`, NOT vclk_async_rst
        self.assertIn("set_input_delay 0 -clock [get_clocks osc] [get_ports hw_clk_req_clk_hw]", sa_txt)
        self.assertNotIn("set_input_delay 0 -clock vclk_async_rst [get_ports hw_clk_req_clk_hw]", sa_txt)
        self.assertIn("set_input_delay 0 -clock [get_clocks osc] [get_ports hw_clk_req_clk_ce]", sa_txt)
        # User clock named `clk_obs` with enable_clk_obs=False retains its MUX case analysis
        self.assertIn("u_clk_tree/u_clk_obs/sel_1hot", sa_txt)

        # Synopsys DC underscore-flattened vector pattern check
        from crg_tool.gen_sdc import _first_stage_cells_bit
        bit_pats = _first_stage_cells_bit(["u/s"], 1)
        self.assertIn("u/s/gen_sync_bit_1/sync_ff0_q_reg*", bit_pats)
        self.assertIn("u/s/gen_sync_bit_1/gen_rst*/u_sync_cell", bit_pats)

        # Negative DRC: targeting SCAN clock
        bad_scan = load_yaml(dump_yaml(single_doc))
        bad_scan["clock_tree"][0]["hw_req_src_clk"] = "scan_clk"
        p_scan = self.d / "bad_scan.yaml"
        p_scan.write_text(dump_yaml(bad_scan), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "SCAN"):
            analyze_crg(load_crg_spec(p_scan))

        # crg_diff: detect hw_req_src_clk addition (non-breaking) vs change/removal (breaking)
        ir_with = analyzed_crg_to_ir_dict(analyze_crg(load_crg_spec(p_s)))
        doc_no = load_yaml(dump_yaml(single_doc))
        doc_no["clock_tree"][0].pop("hw_req_src_clk")
        p_no = self.d / "s_no.yaml"
        p_no.write_text(dump_yaml(doc_no), encoding="utf-8")
        ir_no = analyzed_crg_to_ir_dict(analyze_crg(load_crg_spec(p_no)))
        br_add, nb_add = crg_diff.diff_ir_dicts(ir_no, ir_with)
        self.assertEqual(br_add, [])
        self.assertTrue(any("hw_req_src_clk added" in m for m in nb_add))
        br_rm, _ = crg_diff.diff_ir_dicts(ir_with, ir_no)
        self.assertTrue(any("hw_req_src_clk changed" in m for m in br_rm))

        # 3. Cross-CRG unexported internal clock rejected + shared top-port & macro-pin promoted outside owner @crg_inst
        sub_priv = {
            "config": {
                "module_name": "sub_priv_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                "hier_instance": "u_sub/u_crg", "apb_base_addr": "0x1000",
                "apb_clk_name": "osc", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc", "src_type": "TOP_IN", "freq_mhz_max": 24, "from_crg": "s_rev_crg", "async_group": "g_osc"},
                {"name": "pll", "src_type": "TOP_IN", "freq_mhz_max": 400, "from_crg": "s_rev_crg", "async_group": "g_pll"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "SUB", "clk_name": "clk_s", "clk_src": "pll", "div_type": "INT", "div_ratio": "2",
                 "icg_mode": "SW_ON_HW", "hw_req_src_clk": "s_rev_crg.clk_priv", "export_port": True},
            ],
            "reset_tree": [],
        }
        p_sp = self.d / "sub_priv.yaml"
        p_sp.write_text(dump_yaml(sub_priv), encoding="utf-8")
        with self.assertRaisesRegex(SpecValidationError, "unexported internal clock"):
            stitch_soc_crgs([analyze_crg(load_crg_spec(p_s)), analyze_crg(load_crg_spec(p_sp))])

        # Shared top port `osc` + shared external macro pin `pll` (u_pll/OUT)
        top_sh = load_yaml(dump_yaml(single_doc))
        top_sh["clk_sources"][1]["source_pin"] = "u_pll/OUT"
        sub_sh = load_yaml(dump_yaml(sub_priv))
        sub_sh["clock_tree"][0]["hw_req_src_clk"] = "EXTERNAL"
        p_tsh, p_ssh = self.d / "top_sh.yaml", self.d / "sub_sh.yaml"
        p_tsh.write_text(dump_yaml(top_sh), encoding="utf-8")
        p_ssh.write_text(dump_yaml(sub_sh), encoding="utf-8")
        out_sh = self._run_gen("out_sh", p_tsh, p_ssh, peakrdl=False)
        man_sh = load_yaml((out_sh / "soc_overview/sdc/soc_full_sdc_manifest.yaml").read_text(encoding="utf-8"))
        sr_map = {r["clock"]: r for r in man_sh["default_view"]["shared_root_clocks"]}
        self.assertEqual(sr_map["osc"]["target_kind"], "port")
        self.assertEqual(sr_map["osc"]["target"], "osc")
        self.assertEqual(sr_map["pll"]["target_kind"], "macro_pin")
        self.assertEqual(sr_map["pll"]["target"], "u_pll/OUT")
        sh_core = (out_sh / "soc_overview/sdc/cadence/modes/soc_full_default_core.sdc").read_text(encoding="utf-8")
        self.assertIn("# @crg_shared_root_begin osc", sh_core)
        self.assertIn("# @crg_shared_root_begin pll", sh_core)
        # Prune owner `s_rev_crg`: both `osc` and `pll` survive for `sub_priv_crg`!
        pruned_sh = _prune_sdc_for_etm(
            sh_core, {"s_rev_crg"},
            man_sh["default_view"]["shared_root_clocks"],
            man_sh["default_view"]["clock_periods_ns"],
        )
        self.assertNotIn("u_s_rev", pruned_sh)
        runner_sh = _TclSdcRunner(None, {"osc"}, {"u_pll/OUT"}, set(), dialect="cadence")
        runner_sh.run(pruned_sh, {"CRG_HIER_PREFIX": ""}, {})
        self.assertIn("osc", runner_sh.run_defined_clocks)
        self.assertIn("pll", runner_sh.run_defined_clocks)
        self.assertIn("clk_s", runner_sh.run_defined_clocks)


if __name__ == "__main__":
    unittest.main()
