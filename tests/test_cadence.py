"""Cadence handoff checks. Tcl stubs check argument expansion, not vendor semantics."""
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from crg_gen import main
from crg_tool.gen_constraints import generate_jaspergold_cdc_tcl
from crg_tool.graph import analyze_crg
from crg_tool.schema import load_crg_spec


class TestCadenceHandoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.out = Path(tmp.name) / "nested" / "out"
        specs = sorted((ROOT / "examples").glob("*.xlsx"))
        if main([*map(str, specs), "-o", str(cls.out), "--json-report"]):
            raise AssertionError("Example generation failed")

    def test_artifacts_and_constraints(self):
        for path in self.out.rglob("*"):
            if path.suffix in {".tcl", ".sdc", ".sh", ".f"}:
                header = path.read_text()[:300]
                self.assertRegex(header, r"V2\.2\.1 \| \d{4}-\d\d-\d\dT")
                self.assertIn("Tools:", header)
                self.assertIn("Run:", header)
        for fl in self.out.rglob("*crg_filelist.f"):
            for line in fl.read_text().splitlines():
                if "crg_lib/" in line and not line.startswith("//"):
                    self.assertFalse(Path(line).is_absolute())
                    self.assertTrue((fl.parent / line).is_file())
            absolute = fl.with_name(fl.stem + "_abs.f")
            for line in absolute.read_text().splitlines():
                if line and not line.startswith("//"):
                    self.assertTrue(Path(line.removeprefix("+incdir+")).is_absolute(), line)
        scripts = list(self.out.rglob("*_jaspergold_cdc.tcl"))
        self.assertEqual(len(scripts), 5)
        for path in scripts:
            text = path.read_text()
            for token in ("set_hierarchy_separator", "check_cdc -sdc", "check_rdc", "-setup",
                          "handshake_2phase", "-add_static", "-reset_sync", "-waiver", "-min_length"):
                self.assertNotIn(token, text)
            self.assertLess(text.index("check_cdc -init"), text.index("elaborate -top"))
            self.assertNotRegex(text, r"(?m)^config_rtlds -signal -constant")
            base = path.name.removesuffix("_jaspergold_cdc.tcl")
            cdc = path.with_name(base + "_jg_cdc_waiver.tcl").read_text()
            self.assertEqual(cdc.count("check_cdc -waiver -add -filter"), 4)
            lint = path.with_name(base + "_jg_superlint_waiver.tcl").read_text()
            self.assertIn("-tag RST_IS_DCMB -hierarchy crg_dft_rst_mux", lint)
            self.assertNotIn("-instance", lint)
        for path in self.out.rglob("*"):
            if path.suffix not in (".sdc", ".tcl"):
                continue
            for line in path.read_text().splitlines():
                line = line.strip().removeprefix("_crg_dft_apply ")
                if line.startswith("set_max_delay "):
                    self.assertRegex(line, r"^set_max_delay \d+\.\d+ -datapath_only ")
                if line.startswith("create_generated_clock "):
                    self.assertIn("-master_clock ", line)
                    self.assertIn(" -add ", line)
                    if "-combinational" in line:
                        self.assertIn("-divide_by 1 -combinational", line)
            if path.name.endswith("_top_integ.tcl"):
                self.assertNotIn("_crg_crg_sdc", path.read_text())
        top = (self.out / "top_crg/sdc/top_crg_func.sdc").read_text()
        groups = re.findall(r"^set CRG_DOM_\S+ \[list (.*)\]$", top, re.M)
        domain = [g.split() for g in groups if "pll_sys" in g.split()]
        self.assertEqual(len(domain), 1)
        self.assertTrue({"clk_sys_div2", "clk_sys_div4", "clk_apb_sys"} <= set(domain[0]))

    def test_static_and_reset_settings(self):
        spec = self.out / "static.yaml"
        self.assertEqual(main(["--init-yaml", str(spec)]), 0)
        design = load_crg_spec(spec)
        design.config.cdc_sync_stages = 3
        design.config.default_rst_sync_stages = 4
        jg = generate_jaspergold_cdc_tcl(analyze_crg(design), "chip/u0")
        self.assertIn("{n_min = 3}", jg)
        self.assertIn("{reset_min_dff = 4}", jg)
        self.assertIn("{chip.u0}", jg)
        self.assertNotIn("sync_enabler", jg)

    def test_tcl_expansion(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        tcl = tkinter.Tcl()
        calls = []
        for name in ("read_sdc", "config_rtlds", "check_cdc", "check_superlint", "set_db"):
            tcl.createcommand(name, lambda *args, cmd=name: calls.append((cmd, *args)) or "")
        cons = self.out / "soc_overview/constraints"
        tcl.eval("set CRG_HIER(cpu_subsys_crg) chip/cpu/u0")
        tcl.eval((cons / "soc_full_jaspergold_cdc.tcl").read_text())
        self.assertIn(("config_rtlds", "-reset", "-async", "chip.cpu.u0.por_rst_n", "-polarity", "low"), calls)
        self.assertTrue(any(c[-1] == "high" and c[1] == "-reset" for c in calls))
        self.assertEqual([c[1] for c in calls if c[-1] == "-find"],
                         ["-clock_domain", "-pair", "-scheme", "-reset", "-group"])
        pairs = calls.index(("check_cdc", "-pair", "-find"))
        schemes = calls.index(("check_cdc", "-scheme", "-find"))
        maps = [c[-1] for c in calls[pairs+1:schemes] if "sync_enabler" in c]
        self.assertTrue(any("chip.cpu.u0.u_clk_tree." in m and "chip.cpu.u0.u_csr.clk" in m for m in maps))
        self.assertTrue(any("do_atomic_upd" in m for m in maps))
        self.assertTrue(all("/" not in m for m in maps))
        self.assertFalse(any("-waiver" in c for c in calls))
        for path in cons.glob("*_waiver.tcl"):
            tcl.eval(path.read_text())
        self.assertEqual(sum("-waiver" in c for c in calls), 5)
        tcl.eval("""
            proc get_pins {args} {return {}}
            proc get_db {kind {pat {}} args} {
                if {$kind eq "program_name"} {return genus}
                if {$kind eq "sync_leaf" && $pat eq ".base_cell"} {return cell}
                if {$kind eq "hinsts" && [string match *u_anchor_* $pat]} {return anchor}
                if {$kind eq "anchor" && $pat eq ".subdesign"} {return buf_module}
                if {$kind eq "hinsts" && [string match *gen_gf_n.gen_ch*.u_ch_icg $pat]} {return mux_leaf}
                if {$kind eq "mux_leaf" && $pat eq ".module"} {return mux_module}
                if {[string match *gen_* $pat]} {error "Object not found"}
                if {$kind eq "hinsts" && [string match *u_ch_icg $pat]} {return mux_leaf}
                if {$kind eq "insts" && [string match *u_sync_* $pat]} {return {sync_leaf unmapped}}
                return {}
            }
        """)
        tcl.eval((cons / "soc_full_dont_touch.tcl").read_text())
        self.assertIn(("set_db", "mux_leaf", ".ungroup_ok", "false"), calls)
        self.assertIn(("set_db", "mux_module", ".boundary_opto", "false"), calls)
        self.assertNotIn(("set_db", "mux_leaf", ".boundary_opto", "false"), calls)
        self.assertIn(("set_db", "buf_module", ".preserve", "true"), calls)
        self.assertFalse(any("unmapped" in str(call) for call in calls))
        self.assertIn(("set_db", "sync_leaf", ".preserve", "true"), calls)

    def test_dft_missing_collections(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        tcl = tkinter.Tcl()
        tcl.eval("""
            set warnings 0
            proc puts {stream message} {
                if {$stream ne "stderr" || ![string match "CRG warning: skipped *" $message]} {
                    error $message
                }
                incr ::warnings
            }
            proc get_ports {args} {return [lindex $args end]}
            proc get_pins {args} {
                set paths [lindex $args end]
                if {[string match *u_clk_obs/* $paths]} {return {}}
                if {[string match *gen_gf_n* $paths]} {
                    foreach p $paths {
                        if {[string match *gen_gf_n.gen_ch*.u_ch_icg/en $p]} {return $p}
                    }
                    error "Missing Genus pin"
                }
                return $paths
            }
            proc get_cells {args} {return {}}
            proc all_clocks {} {return clk}
            proc set_case_analysis {value pin} {
                if {$pin eq ""} {error "Empty case"}
                incr ::cases
            }
            proc set_false_path {args} {
                if {[lsearch -exact $args {}] >= 0} {error "Empty exception"}
            }
            proc set_max_delay {delay args} {
                if {![string is double -strict $delay] || [lsearch -exact $args {}] >= 0} {
                    error "Invalid delay or empty endpoint"
                }
            }
        """)
        for path in self.out.rglob("*_dft_crg_case.tcl"):
            tcl.eval(path.read_text())
            cmd = "apply_" + path.stem
            for mode in ("stuckat_shift", "stuckat_capture", "atspeed_shift", "atspeed_capture", "mbist"):
                tcl.setvar("cases", 0)
                tcl.call(cmd, "-hier", "", "-mode", mode)
                self.assertGreater(int(tcl.getvar("cases")), 0)
        self.assertGreater(int(tcl.getvar("warnings")), 0)

    def test_vc_spyglass_reference(self):
        scripts = list(self.out.rglob("*_vc_spyglass.tcl"))
        self.assertEqual(len(scripts), 5)
        for script in scripts:
            prefix = script.name.removesuffix("_vc_spyglass.tcl")
            body = script.read_text()
            self.assertIn(f"read_sdc ../sdc/{prefix}_vc_cdc.sdc", body)
            self.assertIn("configure_cdc_glitch -glitch_on_sync_src", body)
            for obsolete in ("set_cdc_sync_cell", "set_cdc_reset_sync", "create_cdc_qualifier",
                             "-type async", "-type all", "cdc_enable_cdc_setup_check", "cdc_check_glitch_on_sync"):
                self.assertNotIn(obsolete, body)
            sdc = script.parents[1] / "sdc"
            sta = (sdc / f"{prefix}_func.sdc").read_text()
            cdc = (sdc / f"{prefix}_vc_cdc.sdc").read_text()
            if prefix == "soc_full":
                self.assertIn("-physically_exclusive", sta)
                self.assertIn("-asynchronous", cdc)
            self.assertNotRegex(cdc, r"-(physically|logically)_exclusive")
            for command in ("create_clock ", "create_generated_clock ", "set_case_analysis "):
                self.assertEqual([l for l in sta.splitlines() if l.startswith(command)],
                                 [l for l in cdc.splitlines() if l.startswith(command)])

    def test_vc_tcl_arguments(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        tcl = tkinter.Tcl()
        calls = []
        for name in ("read_sdc", "create_reset", "create_static", "configure_cdc_data_sync",
                     "configure_cdc_glitch", "configure_cdc_nff_sync", "configure_cdc_asyncrst_nff_sync"):
            tcl.createcommand(name, lambda *args, cmd=name: calls.append((cmd, *args)) or "")
        tcl.eval("""
            proc get_ports {pin} {return $pin}
            proc get_pins {pin} {return $pin}
            proc append_to_collection {name pin} {upvar 1 $name dst; lappend dst $pin}
        """)
        script = self.out / "soc_overview/constraints/soc_full_vc_spyglass.tcl"
        tcl.eval(script.read_text())
        resets = [c for c in calls if c[0] == "create_reset"]
        por = [c for c in resets if c[2] == "por_rst_n"]
        self.assertEqual(len(por), 1)
        self.assertEqual(por[0][3:6], ("-async", "-sense", "low"))
        self.assertEqual(len(tcl.splitlist(por[0][-1])), 4)
        self.assertTrue(any(c[5] == "high" for c in resets))
        self.assertIn(("create_static", "-name", "u_top_crg/reg_rst_mask_wdt_rst_req"), calls)
        qualifiers = [c for c in calls if c[0] == "configure_cdc_data_sync"]
        self.assertTrue(qualifiers)
        for _, option, enable, scope, data in qualifiers:
            self.assertEqual((option, scope), ("-des_qual", "-from_obj"))
            self.assertEqual(enable.rsplit("/", 1)[0], data.rsplit("/", 1)[0])
            self.assertTrue(data.endswith("/div_ratios" if enable.endswith("/do_atomic_upd") else "/div_ratio"))
