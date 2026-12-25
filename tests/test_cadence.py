"""Cadence handoff checks. Tcl stubs check argument expansion, not vendor semantics."""
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from crg_gen import main
from crg_tool.gen_constraints import generate_jaspergold_cdc_tcl, generate_vc_spyglass_tcl
from crg_tool.graph import analyze_crg
from crg_tool.schema import load_crg_spec


class TestCadenceHandoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.out = Path(tmp.name) / "nested" / "out"
        specs = sorted(p for p in (ROOT / "examples").glob("*.xlsx") if not p.name.startswith("~$"))
        if main([*map(str, specs), "-o", str(cls.out), "--legacy-sdc", "--json-report"]):
            raise AssertionError("Example generation failed")

    def test_artifacts_and_constraints(self):
        for path in self.out.rglob("*"):
            if path.suffix in {".tcl", ".sdc", ".sh", ".f"}:
                header = path.read_text()[:300]
                self.assertRegex(header, r"V2\.2\.2(?: \| \d{4}-\d\d-\d\dT.*)?\n")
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
            self.assertIn("RST_RS_FOUT", cdc)
            for line in cdc.splitlines():
                if "-waiver -add" in line:
                    self.assertTrue(line.startswith("# "))
                    self.assertIn("-reason SEE_COMMENTS", line)
                    self.assertRegex(line, r" -(destination_unit|local_source_reset|source_unit|occurrence) \{")
                    self.assertNotRegex(line, r" -(from|to) \{")
            lint = path.with_name(base + "_jg_superlint_waiver.tcl").read_text()
            self.assertIn("-tag RST_IS_DCMB -module crg_dft_rst_mux", lint)
            self.assertNotIn("-instance", lint)
        for path in self.out.rglob("*"):
            if path.suffix not in (".sdc", ".tcl"):
                continue
            for line in path.read_text().splitlines():
                line = line.strip().removeprefix("_crg_dft_apply ")
                if line.startswith("set_max_delay "):
                    self.assertRegex(line, r"^set_max_delay (?:[0-9.e+-]+|\$budget|\$_cdc_default_max) -ignore_clock_latency ")
                if line.startswith("create_generated_clock "):
                    self.assertIn("-master_clock ", line)
                    self.assertIn(" -add ", line)
                    self.assertEqual(sum(opt in line for opt in ("-combinational", "-divide_by", "-edges")), 1)
        top = (self.out / "top_crg/sdc/top_crg_func.sdc").read_text()
        sva = (self.out / "top_crg/dv/top_crg_sva.sv").read_text()
        self.assertIn("u_rst_cause.eff_por_rst_n", sva)
        sticky = re.findall(r"property p_rst_cause_sticky_\w+;(.*?)endproperty", sva, re.S)
        self.assertGreater(len(sticky), 1)
        for prop in sticky:
            self.assertIn("disable iff (!cause_por_sync_n", prop)
            self.assertIn("$past(cause_por_sync_n)", prop)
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
        for node in design.rst_nodes:
            if node.rst_mode == "SYNC":
                node.sync_stages = 2
        block = analyze_crg(design)
        self.assertIn("configure_cdc_asyncrst_nff_sync -depth 2", generate_vc_spyglass_tcl(block))
        jg = generate_jaspergold_cdc_tcl(block, "chip/u0")
        self.assertIn("{n_min = 3}", jg)
        self.assertIn("{reset_min_dff = 2}", jg)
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
        preserve = (cons / "soc_full_dont_touch.tcl").read_text()
        for primitive, wrapper in (("crg_sync_div_grp", "u_sync_icg"), ("crg_sync_div_grp", "u_sync_out_icg"),
                                   ("crg_clk_mux_n", "u_ch_icg")):
            self.assertIn("/" + wrapper, preserve)
            self.assertRegex((ROOT / "crg_lib" / (primitive + ".sv")).read_text(), rf"\b{wrapper}\s*\(")
        self.assertNotIn("u_ch_dead_mask", preserve)
        tcl.eval("set CRG_RST_SYNC_MAP {{reset rst_in_n} {dout rst_out_n}}")
        tcl.eval("set CRG_HIER(cpu_subsys_crg) chip/cpu/u0")
        tcl.call("source", str(cons / "soc_full_jaspergold_cdc.tcl"))
        self.assertIn(("config_rtlds", "-reset", "-async", "chip.cpu.u0.por_rst_n", "-polarity", "low"), calls)
        self.assertTrue(any(c[-1] == "high" and c[1] == "-reset" for c in calls))
        self.assertEqual([c for c in calls if c == ("check_cdc", "-extract")], [("check_cdc", "-extract")])
        extract_idx = calls.index(("check_cdc", "-extract"))
        # ndff, reset and -set_order must all precede check_cdc -extract (no WCDC248/WCD010)
        self.assertTrue(any("ndff" in c and "crg_cdc_sync" in c for c in calls[:extract_idx]))
        self.assertTrue(any("reset" in c and "crg_rst_sync" in c for c in calls[:extract_idx]))
        self.assertTrue(any("-set_order" in c for c in calls[:extract_idx]))
        self.assertFalse(any("sync_enabler" in c for c in calls))
        func = cons.parent / "sdc/soc_full_vc_cdc.sdc"
        self.assertIn(("read_sdc", str(func)), calls)
        self.assertNotIn("set_false_path -through", func.read_text())
        self.assertIn("get_ports -quiet ext_pad_rst_n", func.read_text())
        self.assertFalse(any("-waiver" in c for c in calls))
        for path in cons.glob("*_waiver.tcl"):
            tcl.eval(path.read_text())
        self.assertEqual(sum("-waiver" in c for c in calls), 0)
        tcl.eval("""
            proc get_pins {args} {return {}}
            set stage elaborated
            proc current_design {} {return design}
            proc get_db {kind {pat {}} args} {
                if {$kind eq "current_design" && $pat eq ".state"} {return $::stage}
                if {$kind eq "insts" && [string match *u_clk_buf* $pat]} {return {tech generic incomplete}}
                if {$kind eq "insts" && [string match *u_anchor_* $pat] && $::stage eq "mapped"} {return tech}
                if {$kind eq "generic" && $pat eq ".base_cell"} {return CDN_GENERIC}
                if {$kind eq "incomplete" && $pat eq ".base_cell"} {return no_timing}
                if {$kind eq "no_timing" && $pat eq ".is_timing_defined"} {return {}}
                if {$kind eq "tech" && $pat eq ".base_cell"} {return cell}
                if {$kind ne "unmapped" && $pat eq ".lib_cells"} {return lib}
                if {$kind eq "cell" && $pat eq ".is_timing_defined"} {return true}
                if {$kind eq "program_name"} {return genus}
                if {$kind eq "insts" && [string match *u_sync_*/gen_extra_asic.* $pat]} {return extra_stage}
                if {$kind in {sync_leaf extra_stage} && $pat eq ".base_cell"} {return cell}
                if {$kind eq "hinsts" && $pat in {u_top_crg chip chip/cpu chip/cpu/u0}} {return "hinst_$pat"}
                if {[string match "hinst_*" $kind] && $pat eq ".module"} {return "mod_$kind"}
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
        self.assertIn(("set_db", "mux_leaf", ".ungroup_ok", "strict_no"), calls)
        self.assertIn(("set_db", "hinst_u_top_crg", ".ungroup_ok", "strict_no"), calls)
        self.assertIn(("set_db", "hinst_chip", ".ungroup_ok", "strict_no"), calls)
        self.assertIn(("set_db", "hinst_chip/cpu", ".ungroup_ok", "strict_no"), calls)
        self.assertIn(("set_db", "hinst_chip/cpu/u0", ".ungroup_ok", "strict_no"), calls)
        self.assertIn(("set_db", "mux_module", ".boundary_opto", "false"), calls)
        self.assertNotIn(("set_db", "mux_leaf", ".boundary_opto", "false"), calls)
        self.assertIn(("set_db", "buf_module", ".preserve", "true"), calls)
        self.assertFalse(any("unmapped" in str(call) for call in calls))
        self.assertIn(("set_db", "sync_leaf", ".preserve", "true"), calls)
        self.assertIn(("set_db", "extra_stage", ".preserve", "true"), calls)
        self.assertIn(("set_db", "tech", ".preserve", "size_ok"), calls)
        self.assertNotIn("_crg_create_sync_skew_group", (cons / "soc_full_dont_touch.tcl").read_text())
        self.assertNotIn("_crg_cts_ignore_clk_pins", (cons / "soc_full_dont_touch.tcl").read_text())
        calls.clear()
        tcl.setvar("stage", "mapped")
        tcl.call("source", str(cons / "soc_full_dont_touch.tcl"))
        self.assertIn(("set_db", "tech", ".preserve", "size_ok"), calls)
        self.assertNotIn(("set_db", "buf_module", ".preserve", "true"), calls)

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
                if {[string match *gen_gf_n*u_ch_icg/en* $paths]} {
                    foreach p $paths {
                        if {[string match *gen_gf_n.gen_ch*.u_ch_icg/en $p]} {return $p}
                    }
                    error "Missing Genus pin"
                }
                return $paths
            }
            proc get_cells {args} {return {}}
            proc all_clocks {} {return clk}
            proc set_clock_sense {option pin} {if {$pin eq ""} {error "empty stop pin"}}
            proc set_sense {args} {if {[lindex $args end] eq ""} {error "empty stop pin"}}
            proc set_case_analysis {value pin} {
                if {$pin eq ""} {error "Empty case"}
                lappend ::applied [list $value $pin]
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
        for size_api in (False, True):
            with self.subTest(sizeof_collection=size_api):
                if size_api:
                    tcl.eval("proc sizeof_collection {items} {return [llength $items]}")
                tcl.setvar("warnings", 0)
                for path in self.out.rglob("*_dft_crg_case.tcl"):
                    tcl.eval(path.read_text())
                    cmd = "apply_" + path.stem
                    for mode in ("stuckat_shift", "stuckat_capture", "atspeed_shift", "atspeed_capture", "mbist"):
                        tcl.eval("set applied {}")
                        tcl.setvar("cases", 0)
                        tcl.call(cmd, "-hier", "", "-mode", mode)
                        self.assertGreater(int(tcl.getvar("cases")), 0)
                        if mode == "atspeed_shift" and path.name == "soc_full_dft_crg_case.tcl":
                            for pll in ("pll_sys", "pll_ddr"):
                                self.assertRegex(tcl.eval("set applied"), rf"1 [^ ]*{pll}_lock")
                self.assertGreater(int(tcl.getvar("warnings")), 0)

    def test_vc_spyglass_reference(self):
        scripts = list(self.out.rglob("*_vc_spyglass.tcl"))
        self.assertEqual(len(scripts), 5)
        for script in scripts:
            prefix = script.name.removesuffix("_vc_spyglass.tcl")
            body = script.read_text()
            self.assertIn(f"read_sdc [file join $_crg_dir {{{prefix}_vc_cdc.sdc}}]", body)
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
            try:
                import tkinter
            except ImportError:
                continue
            def _eval_sdc_cmds(text: str) -> list[tuple]:
                t_i = tkinter.Tcl()
                ev: list[tuple] = []
                for cmd in ("create_clock", "create_generated_clock", "set_case_analysis"):
                    t_i.createcommand(cmd, lambda *a, c=cmd: ev.append((c, *a)) or "")
                for cmd in ("set_sense", "set_clock_sense", "set_false_path", "set_input_delay",
                            "set_output_delay", "set_clock_groups", "set_max_delay"):
                    t_i.createcommand(cmd, lambda *a: "")
                t_i.eval("""
                    proc get_ports {args} {return "PORT:[lindex $args end]"}
                    proc get_pins {args} {return "PIN:[lindex $args end]"}
                    proc get_cells {args} {return "CELL:[lindex $args end]"}
                    proc get_clocks {args} {return "CLK:[lindex $args end]"}
                    proc all_clocks {} {return {clk vclk_async_rst}}
                    proc remove_from_collection {a b} {return $a}
                    proc sizeof_collection {x} {return [llength $x]}
                """)
                t_i.eval(text)
                return [c for c in ev if not (c[0] == "create_clock" and "vclk_async_rst" in c)]
            self.assertEqual(_eval_sdc_cmds(sta), _eval_sdc_cmds(cdc), prefix)

    def test_vc_tcl_arguments(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        tcl = tkinter.Tcl()
        calls = []
        for name in ("define_glitch_free_mux", "set_rdc_synchronizer", "set_rdc_define_assertion_sequence",
                     "read_sdc", "create_reset", "create_static", "configure_cdc_data_sync",
                     "configure_cdc_glitch", "configure_cdc_nff_sync", "configure_cdc_asyncrst_nff_sync"):
            tcl.createcommand(name, lambda *args, cmd=name: calls.append((cmd, *args)) or "")
        tcl.eval("""
            proc get_nets {pin} {return $pin}
            proc get_ports {pin} {return $pin}
            proc get_pins {pin} {return $pin}
            proc append_to_collection {name pin} {upvar 1 $name dst; lappend dst $pin}
        """)
        script = self.out / "soc_overview/constraints/soc_full_vc_spyglass.tcl"
        tcl.call("source", str(script))
        self.assertIn(("read_sdc", str(script.parents[1] / "sdc/soc_full_vc_cdc.sdc")), calls)
        self.assertIn(("set_rdc_synchronizer", "-sync_cell", "crg_cdc_sync"), calls)
        self.assertIn(("configure_cdc_asyncrst_nff_sync", "-uds_modules", "crg_rst_sync"), calls)
        self.assertTrue(any(c[0] == "define_glitch_free_mux" and "crg_clk_mux_n" in c for c in calls))
        resets = [c for c in calls if c[0] == "create_reset"]
        declared = {c[c.index("-name") + 1] for c in resets}
        for call in calls:
            for arg in ("-from_reset", "-to_reset"):
                if arg in call:
                    self.assertIn(call[call.index(arg) + 1], declared)
        self.assertFalse(any("rst_out_n" in c[-1] for c in resets))
        self.assertFalse(any("u_csr/field_storage." in c[-1] for c in resets))
        cbc = [c[2] for c in resets if c[-1].endswith("/rst_fsm_n_q")]
        self.assertEqual(len(cbc), 18)
        async_names = set()
        for spec in sorted(p for p in (ROOT / "examples").glob("*.xlsx") if not p.name.startswith("~$")):
            crg = analyze_crg(load_crg_spec(spec))
            for cb in crg.cbc_bindings:
                if not cb.sync_rst_ip:
                    async_names.add(f"cbc_{crg.spec.config.crg_id}_{cb.rst_node}")
                self.assertFalse(any(c[-1].endswith("/reg_sw_rst_n_" + cb.rst_node) for c in resets))
        for name in cbc:
            self.assertEqual(any(name in c and "-to_clock" in c for c in calls), name in async_names)
            self.assertTrue(any(name in c and "-to_reset" in c for c in calls))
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
            self.assertEqual(enable.split("/u_clk_tree/")[0], data.rsplit("/", 1)[0])
            self.assertRegex(data, r"/div_tx_buf_\w+_q\*$")

    def test_inline_cdc_and_boundary_contract(self):
        soc = (self.out / "soc_overview/sdc/soc_full_func.sdc").read_text()
        self.assertFalse(list(self.out.rglob("*_cdc_skew.sdc")))
        files = list(self.out.rglob("*_func.sdc"))
        self.assertEqual(len(files), 5)
        for path in files:
            prefix = path.name.removesuffix("_func.sdc")
            func = path.read_text()
            cdc = path.with_name(prefix + "_vc_cdc.sdc").read_text()
            self.assertNotIn("set_max_delay", cdc)
            self.assertNotIn("-allow_paths", cdc)
            for view in [func, *(p.read_text() for p in path.parent.glob("*_mode_*.sdc"))]:
                self.assertNotRegex(view, r"set_input_delay .*\[get_pins")
                self.assertEqual(view.count("create_clock -name vclk_async_rst "), int(prefix == "soc_full"))
                if prefix == "soc_full":
                    self.assertIn("set_input_delay 0 -clock vclk_async_rst", view)
                self.assertIn("-allow_paths", view)
                self.assertNotIn("set_output_delay", view)
            if prefix == "soc_full":
                continue
            for line in func.splitlines():
                if line.startswith("set_input_delay ") and not line.endswith('/rst_sys_warm_n"]'):
                    self.assertIn(line, soc)
                if line.startswith("create_generated_clock "):
                    source = line.split(" -source ")[1].split(" -master_clock ")[0]
                    self.assertIn(f" -source {source} -master_clock ", soc)
            rtl = (path.parents[1] / "rtl" / (prefix + ".sv")).read_text()
            shadows = set(re.findall(r"\b(div_tx_buf_\w+_q)\s*<=", rtl))
            for name in re.findall(r"div_tx_buf_\w+_q(?=\*)", func):
                self.assertIn(name, shadows)
            self.assertNotIn("-from [all_clocks]", func)

    def test_cts_both_interfaces(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        path = self.out / "soc_overview/constraints/soc_full_cts_innovus.tcl"
        for legacy in (False, True):
            tcl = tkinter.Tcl()
            groups = []
            pins = []
            tcl.createcommand("create_ccopt_skew_group" if legacy else "create_skew_group",
                              lambda *args: groups.append(args) or "")
            tcl.createcommand("set_ccopt_property" if legacy else "set_db",
                              lambda *args: pins.append(args) or "")
            tcl.eval("""
                proc get_pins {args} {return [lindex $args end]}
                proc get_clocks {args} {
                    if {[lsearch -exact $args -of_objects] >= 0 && [info commands create_skew_group] ne ""} {
                        error "TCLCMD-1268: Unsupported extra argument '-of_objects' in command 'get_clocks'"
                    }
                    return [lindex $args end]
                }
                proc get_object_name {obj} {return $obj}
                proc sizeof_collection {obj} {return [llength $obj]}
                proc foreach_in_collection {var objs body} {
                    uplevel 1 [list foreach $var $objs $body]
                }
                set ::_mock_clks {
                    clk_ahb_fab u_top_crg/u_clk_tree/u_anchor_clk_ahb_fab/clk_out
                    clk_apb_sys u_top_crg/u_clk_tree/u_anchor_clk_apb_sys/clk_out
                    clk_axi_fab u_top_crg/u_clk_tree/u_anchor_clk_axi_fab/clk_out
                }
                proc get_db {obj args} {
                    if {$obj eq "clocks" && [llength $args] == 0} {
                        return [dict keys $::_mock_clks]
                    }
                    if {$obj eq "pins" && [llength $args] == 2 && [lindex $args 0] eq "-if"} {
                        return {}
                    }
                    if {$obj eq "hpins" && [llength $args] == 2 && [lindex $args 0] eq "-if"} {
                        upvar 1 _p target_p
                        return [list "hpin:$target_p"]
                    }
                    if {$obj eq "pins" || $obj eq "clocks"} {return [lindex $args 0]}
                    set attr [lindex $args 0]
                    if {$attr eq ".clocks.base_name"} {
                        error "IMPDBTCL-248: 'clocks' is not a recognized attribute for 'hpin'"
                    }
                    if {$attr eq ".base_name"} {return $obj}
                    if {$attr eq ".sources.name"} {return [list [dict get $::_mock_clks $obj]]}
                    if {$attr eq ".net.driver_pins.name"} {
                        set raw [string range $obj 5 end]
                        return [list "${raw}_u_clk_buf/Z"]
                    }
                    return $obj
                }
            """)
            tcl.call("source", str(path))
            self.assertTrue(any("sg_top_crg_sys_fab" in row for row in groups))
            self.assertTrue(any("ignore" in row for row in pins))
            self.assertTrue(all(len(tcl.splitlist(row[-1])) >= 2 for row in groups))
            if not legacy:
                # Stylus CUI must resolve hierarchical anchor hpins to leaf driver pins
                sg_top = [row for row in groups if "sg_top_crg_sys_fab" in row][0]
                self.assertTrue(all(s.endswith("_u_clk_buf/Z") for s in tcl.splitlist(sg_top[-1])), sg_top)

    def test_dont_touch_before_portable_sdc_and_top_integ_hpin(self):
        """Regression for P0-1 (CRG_HIER array vs scalar) & Sibling-1 (_crg_detect_pin_clks hpin)."""
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            p_out = Path(tmp) / "portable"
            specs = sorted(p for p in (ROOT / "examples").glob("*.xlsx") if not p.name.startswith("~$"))
            self.assertEqual(main([*map(str, specs), "-o", str(p_out), "--json-report"]), 0)
            for label, dt_path, sdc_path in (
                ("block", p_out / "npu_subsys_crg/constraints/npu_subsys_crg_dont_touch.tcl",
                 p_out / "npu_subsys_crg/sdc/npu_subsys_crg.sdc"),
                ("soc", p_out / "soc_overview/constraints/soc_full_dont_touch.tcl",
                 p_out / "soc_overview/sdc/soc_full.sdc"),
            ):
                with self.subTest(scope=label):
                    tcl = tkinter.Tcl()
                    clks = []
                    tcl.createcommand("create_clock", lambda *args: clks.append(args) or "")
                    tcl.eval("""
                        foreach cmd {get_ports get_clocks get_pins get_cells} {
                            proc $cmd {args} {return [lindex $args end]}
                        }
                        foreach cmd {create_generated_clock set_case_analysis set_sense set_clock_sense
                                     set_false_path set_input_delay set_output_delay set_clock_groups
                                     set_max_delay set_ungroup set_boundary_optimization set_dont_touch
                                     set_size_only} {proc $cmd {args} {}}
                        proc all_clocks {} {return {clk vclk_async_rst}}
                        proc remove_from_collection {a b} {return [lsearch -all -inline -not -exact $a $b]}
                        proc sizeof_collection {x} {return [llength $x]}
                        proc get_object_name {x} {return $x}
                    """)
                    tcl.call("source", str(dt_path))
                    self.assertEqual(tcl.eval("array exists CRG_HIER"), "0")
                    tcl.call("source", str(sdc_path))
                    self.assertGreater(len(clks), 0)

    def test_audit_2026_12_21_r5_regressions(self):
        """Lock down all R5 findings (R5-01..06 & R5-V1)."""
        import shutil
        import subprocess
        from crg_tool.schema import SpecValidationError
        from crg_tool.yaml_io import dump_yaml

        # R5-01 (R6-01 updated): dead-clock DRC removed; gate -> SYNC_50DUTY -> GF_MUX is valid and emits zero dead_clr
        base_doc = {
            "config": {
                "module_name": "demo_crg", "crg_role": "TOP", "subsys_name": "SYS",
                "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 1000, "async_group": "dom_ref"},
                {"name": "slowclk", "src_type": "PAD", "has_lock": True, "freq_mhz_max": 100, "async_group": "dom_remote"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "SYS", "clk_name": "clk_root", "clk_src": "slowclk", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_gate", "clk_src": "clk_root", "div_type": "SYNC_50DUTY",
                 "sync_group": "phase_grp", "div_ratio": "4", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_peer", "clk_src": "clk_root", "div_type": "SYNC_50DUTY",
                 "sync_group": "phase_grp", "div_ratio": "2", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,slowclk,clk_gate",
                 "mux_type": "GF_MUX", "export_port": True},
            ],
            "reset_tree": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            p_ok = t / "sync50_ok.yaml"
            p_ok.write_text(dump_yaml(base_doc), encoding="utf-8")
            analyze_crg(load_crg_spec(p_ok))

            icg_doc = {**base_doc, "clock_tree": [
                dict(row, div_type="SYNC_ICG") if row.get("div_type") == "SYNC_50DUTY" else dict(row)
                for row in base_doc["clock_tree"]
            ]}
            p_icg = t / "sync_icg_ok.yaml"
            p_icg.write_text(dump_yaml(icg_doc), encoding="utf-8")
            analyze_crg(load_crg_spec(p_icg))

            direct_doc = {**base_doc, "clock_tree": [
                {"subsystem": "SYS", "clk_name": "clk_gate", "clk_src": "slowclk", "div_type": "SYNC_50DUTY",
                 "sync_group": "phase_grp", "div_ratio": "4", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_peer", "clk_src": "slowclk", "div_type": "SYNC_50DUTY",
                 "sync_group": "phase_grp", "div_ratio": "2", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,slowclk,clk_gate",
                 "mux_type": "GF_MUX", "export_port": True},
            ]}
            p_dir = t / "sync50_direct_ok.yaml"
            p_dir.write_text(dump_yaml(direct_doc), encoding="utf-8")
            analyze_crg(load_crg_spec(p_dir))

            # R5-02: same-root splits rely on structural recognition
            split_base = {
                "config": {
                    "module_name": "split_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "ca", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 800, "async_group": "root"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "ca", "clk_src": "osc", "div_type": "INT", "div_ratio": "4", "export_port": True},
                    {"subsystem": "SYS", "clk_name": "cb", "clk_src": "osc", "div_type": "INT", "div_ratio": "2", "export_port": True},
                    {"subsystem": "SYS", "clk_name": "cc", "clk_src": "cb", "div_type": "INT", "div_ratio": "2-8(4)", "export_port": True},
                ],
                "clock_groups": [{"group_name": "split", "relation": "ASYNC", "groups": [["ca"], ["cb"]]}],
                "reset_tree": [],
            }
            p_sp1 = t / "split1.yaml"
            p_sp1.write_text(dump_yaml(split_base), encoding="utf-8")
            jg1 = generate_jaspergold_cdc_tcl(analyze_crg(load_crg_spec(p_sp1)))
            self.assertNotIn("sync_enabler", jg1)
            self.assertNotIn("[list srcdomain osc] [list dstdomain osc]", jg1)

            split_grp = {**split_base, "clock_groups": [], "clock_tree": [
                dict(row, async_group="diff") if row["clk_name"] == "cb" else dict(row)
                for row in split_base["clock_tree"]
            ]}
            p_sp2 = t / "split2.yaml"
            p_sp2.write_text(dump_yaml(split_grp), encoding="utf-8")
            jg2 = generate_jaspergold_cdc_tcl(analyze_crg(load_crg_spec(p_sp2)))
            self.assertNotIn("sync_enabler", jg2)

            same_dom = {**split_base, "clock_groups": []}
            p_sp3 = t / "split_same.yaml"
            p_sp3.write_text(dump_yaml(same_dom), encoding="utf-8")
            jg3 = generate_jaspergold_cdc_tcl(analyze_crg(load_crg_spec(p_sp3)))
            self.assertNotIn("sync_enabler", jg3)

            # R5-03: mixed top/sub cdc_target_flow emits unified stop command across all 5 full-chip views
            for label, top_flow, sub_flow, want_cmd, forbid_rx in (
                ("top_asic_sub_fpga", "asic", "fpga", "set_sense -type clock -stop_propagation",
                 r"(?m)^\s*(?:_crg_dft_apply\s+)?set_clock_sense\b"),
                ("top_fpga_sub_asic", "fpga", "asic", None,
                 r"(?m)^\s*(?:_crg_dft_apply\s+)?set_sense\b"),
            ):
                with self.subTest(mixed_flow=label):
                    spec_dir = t / f"mix_{label}"
                    shutil.copytree(ROOT / "examples/hierarchical", spec_dir)
                    for fname, flow in (("top_crg.yaml", top_flow), ("subsys_cpu_crg.yaml", sub_flow)):
                        yp = spec_dir / fname
                        ytxt = yp.read_text(encoding="utf-8")
                        ytxt = ytxt.replace("config:\n", f"config:\n  cdc_target_flow: {flow}\n", 1)
                        yp.write_text(ytxt, encoding="utf-8")
                    out_p = t / f"out_{label}_p"
                    out_l = t / f"out_{label}_l"
                    self.assertEqual(main([str(spec_dir / "top_crg.yaml"), "-o", str(out_p), "--json-report"]), 0)
                    self.assertEqual(main([str(spec_dir / "top_crg.yaml"), "-o", str(out_l), "--legacy-sdc", "--json-report"]), 0)
                    views = [
                        out_p / "soc_overview/sdc/soc_full.sdc",
                        out_l / "soc_overview/sdc/soc_full_func.sdc",
                        out_l / "soc_overview/sdc/soc_full_vc_cdc.sdc",
                        out_p / "soc_overview/constraints/soc_full_dft_crg_case.tcl",
                    ]
                    for vp in views:
                        txt = vp.read_text(encoding="utf-8")
                        if want_cmd:
                            self.assertIn(want_cmd, txt, str(vp))
                        else:
                            self.assertNotIn("set_clock_sense -stop_propagation", txt)
                        self.assertNotRegex(txt, forbid_rx, str(vp))
                    # Evaluate portable SDC with a strict single-dialect Tcl stub (only target command registered)
                    try:
                        import tkinter
                    except ImportError:
                        pass
                    else:
                        tcl_m = tkinter.Tcl()
                        target_proc = "set_clock_sense" if top_flow == "fpga" else "set_sense"
                        tcl_m.eval(f"""
                            foreach cmd {{get_ports get_clocks get_pins get_cells get_object_name}} {{
                                proc $cmd {{args}} {{return [lindex $args end]}}
                            }}
                            foreach cmd {{create_clock create_generated_clock set_case_analysis {target_proc}
                                         set_false_path set_input_delay set_output_delay set_clock_groups
                                         set_max_delay}} {{proc $cmd {{args}} {{}}}}
                            proc all_clocks {{}} {{return {{clk vclk_async_rst}}}}
                            proc remove_from_collection {{a b}} {{return [lsearch -all -inline -not -exact $a $b]}}
                            proc sizeof_collection {{x}} {{return [llength $x]}}
                        """)
                        tcl_m.eval((out_p / "soc_overview/sdc/soc_full.sdc").read_text(encoding="utf-8"))

            # R5-04 & R5-05: scalar/sdc/array CRG_HIER in BOTH load orders + double-underscore prefixes & multi-input
            try:
                import tkinter
            except ImportError:
                pass
            else:
                out_cpu = t / "cpu_block"
                self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"), "-o", str(out_cpu), "--json-report"]), 0)
                sdc_cpu = out_cpu / "sdc/cpu_subsys_crg.sdc"
                dt_cpu = out_cpu / "constraints/cpu_subsys_crg_dont_touch.tcl"
                cts_cpu = out_cpu / "constraints/cpu_subsys_crg_cts_innovus.tcl"
                for mode in ("scalar", "sdc", "array"):
                    for pfx, root_clks, exp_n in (("cpu0_", "{pll_sys}", 2), ("cpu0__", "{pll_sys}", 2),
                                                  ("cpu0__", "{pll__a pll__b}", 3)):
                        for order in ("sdc_first", "dt_first"):
                            with self.subTest(hier_mode=mode, prefix=pfx, roots=root_clks, order=order):
                                tcl_p = tkinter.Tcl()
                                tcl_p.eval(f"""
                                    set CRG_CLK_PREFIX "{pfx}"
                                    set CRG_IN_CLKS(osc_24m_buf) {{osc_24m}}
                                    set CRG_IN_PERIOD(osc_24m_buf) 41.6667
                                    set CRG_IN_CLKS(clk_sys_root) {root_clks}
                                    set CRG_IN_PERIOD(clk_sys_root) 0.833333
                                    set CRG_IN_CLKS(clk_sys_div4) {{clk_sys_div4}}
                                    set CRG_IN_PERIOD(clk_sys_div4) 3.333333
                                    set CRG_SYNC_PAIRS {{{{clk_sys_root clk_sys_div4}}}}
                                    set CRG_DFT_MODE 0
                                    set h u_cpu_sub/u_cpu_crg
                                    if {{"{mode}" eq "scalar"}} {{ set CRG_HIER $h }}
                                    if {{"{mode}" eq "array"}}  {{ set CRG_HIER(cpu_subsys_crg) $h }}
                                    if {{"{mode}" eq "sdc"}}    {{ set CRG_SDC_HIER $h }}
                                    foreach cmd {{get_ports get_pins get_cells get_object_name}} {{
                                        proc $cmd {{args}} {{return [lindex $args end]}}
                                    }}
                                    foreach cmd {{create_clock set_case_analysis set_sense set_clock_sense
                                                 set_false_path set_input_delay set_output_delay set_clock_groups
                                                 set_max_delay set_ungroup set_boundary_optimization set_dont_touch
                                                 set_size_only set_db}} {{proc $cmd {{args}} {{}}}}
                                    proc sizeof_collection {{v}} {{return [llength $v]}}
                                    proc foreach_in_collection {{v items body}} {{uplevel 1 [list foreach $v $items $body]}}
                                    proc create_generated_clock {{args}} {{
                                        set n [lindex $args [expr {{[lsearch $args -name]+1}}]]
                                        set p [lindex $args end]
                                        lappend ::all_clks $n
                                        set ::src($n) $p
                                    }}
                                    set ::all_clks {{}}
                                    proc get_clocks {{args}} {{return [lindex $args end]}}
                                    proc get_db {{obj args}} {{
                                        if {{$obj eq "clocks" && [llength $args] == 0}} {{return $::all_clks}}
                                        if {{$obj eq "pins" && [lindex $args 0] eq "-if"}} {{upvar 1 _p tp; return [list $tp]}}
                                        if {{$obj eq "clocks"}} {{return [lindex $args 0]}}
                                        if {{[lindex $args 0] eq ".base_name"}} {{return $obj}}
                                        if {{[lindex $args 0] eq ".sources.name"}} {{return [list $::src($obj)]}}
                                        if {{$obj eq "program_name"}} {{return place}}
                                        return {{}}
                                    }}
                                    proc create_skew_group {{args}} {{lappend ::skew [lindex $args 1]}}
                                    set skew {{}}
                                """)
                                if order == "sdc_first":
                                    tcl_p.call("source", str(sdc_cpu))
                                    tcl_p.call("source", str(dt_cpu))
                                else:
                                    tcl_p.call("source", str(dt_cpu))
                                    tcl_p.call("source", str(sdc_cpu))
                                tcl_p.call("source", str(cts_cpu))
                                groups = tcl_p.splitlist(tcl_p.eval("set skew"))
                                self.assertEqual(len(groups), exp_n, f"{mode}/{pfx}/{root_clks}/{order}: {groups}")
                                self.assertEqual(tcl_p.eval("_crg_hp cpu_subsys_crg"), "u_cpu_sub/u_cpu_crg/")

            # R5-V1: formal/properties.sv JASPER branch binds global clocking to primary input gclk (no self-loop)
            prop_txt = (ROOT / "formal/properties.sv").read_text(encoding="utf-8")
            self.assertIn("input logic gclk", prop_txt)
            self.assertIn("global clocking @(posedge gclk); endclocking", prop_txt)
            self.assertNotIn("global clocking @(posedge clk)", prop_txt)

    def test_audit_2026_12_21_r6_regressions(self):
        """Lock down all 6 active R6 findings (R6-01, R6-03..07)."""
        import shutil
        import subprocess
        from crg_tool.yaml_io import dump_yaml

        # R6-01: Zero forced dead-clock mask/fallback artifacts in primitive, RTL, SDC, constraints
        mux_sv = (ROOT / "crg_lib/crg_clk_mux_n.sv").read_text(encoding="utf-8")
        for forbidden in ("clk_dead_clr", "DEAD_ACTIVE_LOW", "dead_clr_force_n_q",
                          "u_ch_dead_mask", "u_sync_dead_ch0", "u_sync_dead_i", "u_sync_en_rst"):
            self.assertNotIn(forbidden, mux_sv)
        for p in self.out.rglob("*"):
            if p.suffix in {".sv", ".sdc", ".tcl"}:
                txt = p.read_text(encoding="utf-8")
                for forbidden in ("clk_dead_clr", "dead_clr_force_n_q", "u_ch_dead_mask", "u_sync_dead"):
                    self.assertNotIn(forbidden, txt, f"{p}: leaked {forbidden}")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # R6-01 live simulation: PAD+lock -> /4 -> GF_MUX; planned switch-away has 0 truncated pulses,
            # and unlock while selected ch2 never triggers forced AND-mask truncation (20ns pulse intact or clean gate)
            verilator = shutil.which("verilator")
            if verilator:
                pad_div_doc = {
                    "config": {
                        "module_name": "paddiv_crg", "crg_role": "TOP", "subsys_name": "SYS",
                        "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 1000, "async_group": "dom_ref"},
                        {"name": "slowclk", "src_type": "PAD", "has_lock": True, "freq_mhz_max": 100, "async_group": "dom_slow"},
                    ],
                    "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                    "clock_tree": [
                        {"subsystem": "SYS", "clk_name": "clk_div4", "clk_src": "slowclk",
                         "div_type": "INT", "div_ratio": "4", "export_port": True},
                        {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,slowclk,clk_div4",
                         "mux_type": "GF_MUX", "export_port": True},
                    ],
                    "reset_tree": [],
                }
                p_pd = t / "paddiv.yaml"
                p_pd.write_text(dump_yaml(pad_div_doc), encoding="utf-8")
                out_pd = t / "out_pd"
                self.assertEqual(main([str(p_pd), "-o", str(out_pd), "--run-peakrdl"]), 0)
                from crg_tool.yaml_io import load_yaml
                ir_pd = load_yaml((out_pd / "docs/paddiv_crg_ir.yaml").read_text(encoding="utf-8"))
                regs_by_name = {r["name"]: int(r["offset"], 16) for r in ir_pd["registers"]}
                sel_off = regs_by_name["CLK_SEL_CLK_OUT"]
                stat_off = next(v for k, v in regs_by_name.items() if k.startswith("MUX_STATUS"))
                tb_r601 = t / "tb_r601.sv"
                tb_r601.write_text(
                    "`timescale 1ps/1ps\n"
                    "module tb_r601;\n"
                    "  bit refclk, slowclk, lock_i = 1, rst_n, psel, pen, pwr;\n"
                    "  bit [11:0] addr; bit [31:0] wdata;\n"
                    "  wire ready, err, div4_clk, outclk; wire [31:0] rdata;\n"
                    "  int phase, cnt; time rise, high_pw;\n"
                    "  always #500 refclk = !refclk;\n"
                    "  initial begin\n"
                    "    if (!$value$plusargs(\"phase=%d\", phase)) phase = 400;\n"
                    "    #(phase); forever #5000 slowclk = !slowclk;\n"
                    "  end\n"
                    "  paddiv_crg dut(.refclk, .slowclk, .slowclk_lock(lock_i), .por_rst_n(rst_n),\n"
                    "    .dft_scan_clk(0), .dft_scan_mode(0), .dft_atpg_mode(0), .dft_atspeed_mode(0),\n"
                    "    .dft_scan_en(0), .dft_cg_en(0), .dft_occ_bypass(0), .dft_pll_bypass(0),\n"
                    "    .dft_rst_bypass(0), .dft_rst_n(1), .s_apb_psel(psel), .s_apb_penable(pen),\n"
                    "    .s_apb_pwrite(pwr), .s_apb_paddr(addr), .s_apb_pwdata(wdata), .s_apb_pready(ready),\n"
                    "    .s_apb_pslverr(err), .s_apb_prdata(rdata), .clk_div4(div4_clk), .clk_out(outclk));\n"
                    "  task automatic apb_wr(input bit [11:0] a, input bit [31:0] d);\n"
                    "    @(negedge refclk); addr=a; wdata=d; pwr=1; psel=1; pen=0;\n"
                    "    @(negedge refclk); pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err) else $fatal(1, \"apb_wr a=%h ready=%b err=%b\", a, ready, err);\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  task automatic apb_rd(input bit [11:0] a, output bit [31:0] d);\n"
                    "    @(negedge refclk); addr=a; pwr=0; psel=1; pen=0;\n"
                    "    @(negedge refclk); pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err) else $fatal(1, \"apb_rd a=%h ready=%b err=%b\", a, ready, err); d=rdata;\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  always @(posedge outclk) begin rise = $time; cnt++; end\n"
                    "  always @(negedge outclk) high_pw = $time - rise;\n"
                    "  initial begin\n"
                    "    bit [31:0] st; int polls;\n"
                    "    #10000 rst_n = 1; #60000;\n"
                    "    // Select ch2 (clk_div4) and poll MUX_STATUS until active_sel==3'b100 && switch_busy==0\n"
                    f"    apb_wr(12'h{sel_off:03x}, 32'd2);\n"
                    f"    polls = 0; do begin #5000; apb_rd(12'h{stat_off:03x}, st); polls++; end while (st !== 32'h0000_0004 && polls < 80);\n"
                    "    if (st !== 32'h0000_0004) $fatal(1, \"failed switch to ch2 st=%h\", st);\n"
                    "    if ($test$plusargs(\"unlock_selected\")) begin\n"
                    "      // Drop lock 1ns after outclk rises: WITHOUT forced mask, outclk must NOT drop at ~4ns!\n"
                    "      @(posedge outclk); #1000; lock_i = 0; #12000;\n"
                    "      if (outclk !== 1'b1) $fatal(1, \"R6-01 forced truncation still active! high_pw=%0t\", high_pw);\n"
                    "    end else begin\n"
                    "      // Planned switch-away: switch back to ch0, poll active_sel==1 & busy==0, THEN unlock old source\n"
                    f"      apb_wr(12'h{sel_off:03x}, 32'd0);\n"
                    f"      polls = 0; do begin #5000; apb_rd(12'h{stat_off:03x}, st); polls++; end while (st !== 32'h0000_0001 && polls < 80);\n"
                    "      if (st !== 32'h0000_0001) $fatal(1, \"failed switch back to ch0 st=%h\", st);\n"
                    "      lock_i = 0; cnt = 0; #100000;\n"
                    "      if (cnt < 95) $fatal(1, \"planned switch-away ch0 stalled cnt=%0d\", cnt);\n"
                    "    end\n"
                    "    $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                bld = subprocess.run(
                    [verilator, "--binary", "--timing", "--assert", "--no-sched-zero-delay",
                     "-Wno-MULTIDRIVEN", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM",
                     "--top-module", "tb_r601", "--Mdir", str(t / "bld_r601"),
                     "-f", str(out_pd / "rtl/crg_filelist_abs.f"), str(tb_r601)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld.returncode, 0, bld.stderr)
                for ph in (100, 200, 400, 600, 800, 900, 990):
                    for extra in ([], ["+unlock_selected"]):
                        sim = subprocess.run([str(t / "bld_r601/Vtb_r601"), f"+phase={ph}", *extra],
                                             capture_output=True, text=True, check=False)
                        self.assertEqual(sim.returncode, 0, f"R6-01 ph={ph} {extra}:\n{sim.stdout}\n{sim.stderr}")

            # R6-03: Repeated ASYNC rules do not introduce manual enablers
            parent_doc = {
                "config": {
                    "module_name": "p_crg", "crg_role": "TOP", "subsys_name": "TOP",
                    "hier_instance": "u_p", "apb_base_addr": "0x40000000",
                    "apb_clk_name": "ca", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 800, "async_group": "root"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "TOP", "clk_name": "ca", "clk_src": "osc", "div_type": "INT", "div_ratio": "4", "export_port": True},
                    {"subsystem": "TOP", "clk_name": "cb", "clk_src": "osc", "div_type": "INT", "div_ratio": "2", "export_port": True},
                ],
                "clock_groups": [{"group_name": "split", "relation": "ASYNC", "groups": [["ca"], ["cb"]]}],
                "reset_tree": [],
                "sub_crgs": [{"mount_id": "sub", "spec_file": "sub_crg.yaml", "hier_path": "u_sub", "apb_offset": "0x00010000"}],
            }
            sub_doc = {
                "config": {
                    "module_name": "sub_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "hier_instance": "u_sub_crg", "apb_base_addr": "0x00000000",
                    "apb_clk_name": "ca", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "ca", "src_type": "TOP_IN", "from_crg": "p_crg", "freq_mhz_max": 200, "async_group": "root"},
                    {"name": "cb", "src_type": "TOP_IN", "from_crg": "p_crg", "freq_mhz_max": 400, "async_group": "root"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "SUB", "clk_name": "cc", "clk_src": "cb", "div_type": "INT", "div_ratio": "2-8(4)", "export_port": True},
                ],
                "reset_tree": [],
            }
            for dup in (False, True):
                d_r603 = t / f"r603_{int(dup)}"
                d_r603.mkdir()
                (d_r603 / "p_crg.yaml").write_text(dump_yaml(parent_doc), encoding="utf-8")
                sd = {**sub_doc, "clock_groups": [{"group_name": "sub_split", "relation": "ASYNC", "groups": [["ca"], ["cb"]]}]} if dup else sub_doc
                (d_r603 / "sub_crg.yaml").write_text(dump_yaml(sd), encoding="utf-8")
                out_603 = t / f"out_603_{int(dup)}"
                self.assertEqual(main([str(d_r603 / "p_crg.yaml"), "-o", str(out_603)]), 0)
                jg_txt = (out_603 / "soc_overview/constraints/soc_full_jaspergold_cdc.tcl").read_text(encoding="utf-8")
                self.assertNotIn("sync_enabler", jg_txt)

            try:
                import tkinter
            except ImportError:
                pass
            else:
                # R6-04: Single-block generated WITH --hier must NOT double-prepend scalar CRG_HIER / CRG_SDC_HIER
                # and empty-env dt->sdc must NOT pollute caller's global CRG_HIER array
                out_hier = t / "cpu_hier"
                self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"),
                                       "--hier", "u_cpu_sub/u_cpu_crg", "-o", str(out_hier)]), 0)
                sdc_h = out_hier / "sdc/cpu_subsys_crg.sdc"
                dt_h = out_hier / "constraints/cpu_subsys_crg_dont_touch.tcl"
                cts_h = out_hier / "constraints/cpu_subsys_crg_cts_innovus.tcl"
                for mode in ("scalar", "sdc", "array"):
                    for order in ("sdc_first", "dt_first"):
                        with self.subTest(r604_mode=mode, order=order):
                            tcl4 = tkinter.Tcl()
                            tcl4.eval(f"""
                                set CRG_CLK_PREFIX "cpu0_"
                                set CRG_IN_CLKS(osc_24m_buf) {{osc_24m}}
                                set CRG_IN_PERIOD(osc_24m_buf) 41.6667
                                set CRG_IN_CLKS(clk_sys_root) {{pll_sys}}
                                set CRG_IN_PERIOD(clk_sys_root) 0.833333
                                set CRG_IN_CLKS(clk_sys_div4) {{clk_sys_div4}}
                                set CRG_IN_PERIOD(clk_sys_div4) 3.333333
                                set CRG_SYNC_PAIRS {{{{clk_sys_root clk_sys_div4}}}}
                                set CRG_DFT_MODE 0
                                set h u_cpu_sub/u_cpu_crg
                                if {{"{mode}" eq "scalar"}} {{ set CRG_HIER $h }}
                                if {{"{mode}" eq "array"}}  {{ set CRG_HIER(cpu_subsys_crg) $h }}
                                if {{"{mode}" eq "sdc"}}    {{ set CRG_SDC_HIER $h }}
                                foreach cmd {{get_ports get_pins get_cells get_object_name}} {{
                                    proc $cmd {{args}} {{return [lindex $args end]}}
                                }}
                                foreach cmd {{create_clock set_case_analysis set_sense set_clock_sense
                                             set_false_path set_input_delay set_output_delay set_clock_groups
                                             set_max_delay set_ungroup set_boundary_optimization set_dont_touch
                                             set_size_only set_db}} {{proc $cmd {{args}} {{}}}}
                                proc sizeof_collection {{v}} {{return [llength $v]}}
                                proc foreach_in_collection {{v items body}} {{uplevel 1 [list foreach $v $items $body]}}
                                proc create_generated_clock {{args}} {{
                                    set n [lindex $args [expr {{[lsearch $args -name]+1}}]]
                                    set p [lindex $args end]
                                    lappend ::all_clks $n
                                    set ::src($n) $p
                                }}
                                set ::all_clks {{}}
                                proc get_clocks {{args}} {{return [lindex $args end]}}
                                proc get_db {{obj args}} {{
                                    if {{$obj eq "clocks" && [llength $args] == 0}} {{return $::all_clks}}
                                    if {{$obj eq "pins" && [lindex $args 0] eq "-if"}} {{upvar 1 _p tp; return [list $tp]}}
                                    if {{$obj eq "clocks"}} {{return [lindex $args 0]}}
                                    if {{[lindex $args 0] eq ".base_name"}} {{return $obj}}
                                    if {{[lindex $args 0] eq ".sources.name"}} {{return [list $::src($obj)]}}
                                    if {{$obj eq "program_name"}} {{return place}}
                                    return {{}}
                                }}
                                proc create_skew_group {{args}} {{lappend ::skew [lindex $args 1]}}
                                set skew {{}}
                            """)
                            if order == "sdc_first":
                                tcl4.call("source", str(sdc_h))
                                tcl4.call("source", str(dt_h))
                            else:
                                tcl4.call("source", str(dt_h))
                                tcl4.call("source", str(sdc_h))
                            tcl4.call("source", str(cts_h))
                            self.assertEqual(tcl4.eval("_crg_hp cpu_subsys_crg"), "u_cpu_sub/u_cpu_crg/")
                            self.assertEqual(len(tcl4.splitlist(tcl4.eval("set skew"))), 2)

                # Empty-env dt_h -> sdc_h must stay standalone (no CRG_IN_CLKS error, no global CRG_HIER pollution)
                tcl4e = tkinter.Tcl()
                tcl4e.eval("""
                    foreach cmd {get_ports get_pins get_cells get_clocks get_object_name} {
                        proc $cmd {args} {return [lindex $args end]}
                    }
                    foreach cmd {create_clock create_generated_clock set_case_analysis set_sense
                                 set_clock_sense set_false_path set_input_delay set_output_delay
                                 set_clock_groups set_max_delay set_ungroup set_boundary_optimization
                                 set_dont_touch set_size_only set_db} {proc $cmd {args} {}}
                    proc all_clocks {} {return {clk vclk_async_rst}}
                    proc remove_from_collection {a b} {return $a}
                    proc sizeof_collection {x} {return [llength $x]}
                """)
                tcl4e.call("source", str(dt_h))
                self.assertEqual(tcl4e.eval("info exists CRG_HIER"), "0")
                tcl4e.call("source", str(sdc_h))
                # Scalar assignment after dont_touch must succeed cleanly
                tcl4e.eval("set CRG_HIER u_cpu_sub/u_cpu_crg")
                self.assertEqual(tcl4e.eval("_crg_hp cpu_subsys_crg"), "u_cpu_sub/u_cpu_crg/")

                # R6-05: Bare single-block CDC + runtime CRG_HIER override moves roots, gen clocks, resets & enablers in lockstep
                out_bare = t / "cpu_bare"
                self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"), "-o", str(out_bare)]), 0)
                jg_bare = out_bare / "constraints/cpu_subsys_crg_jaspergold_cdc.tcl"
                for ovr_cmd in ("set CRG_HIER u_cpu_sub/u_cpu_crg",
                                "set CRG_SDC_HIER u_cpu_sub/u_cpu_crg",
                                "set CRG_HIER(cpu_subsys_crg) u_cpu_sub/u_cpu_crg"):
                    with self.subTest(r605=ovr_cmd):
                        tcl5 = tkinter.Tcl()
                        ev5 = []
                        for cmd in ("config_rtlds", "check_cdc", "create_clock", "create_generated_clock",
                                    "set_case_analysis", "set_input_delay"):
                            tcl5.createcommand(cmd, lambda *a, c=cmd: ev5.append((c, *a)) or "")
                        for cmd in ("set_sense", "set_clock_sense", "set_false_path", "set_clock_groups"):
                            tcl5.createcommand(cmd, lambda *a: "")
                        tcl5.eval("""
                            proc get_ports {args} {return "PORT:[lindex $args end]"}
                            proc get_pins {args} {return "PIN:[lindex $args end]"}
                            proc get_clocks {args} {return "CLK:[lindex $args end]"}
                            proc all_clocks {} {return {clk vclk_async_rst}}
                            proc remove_from_collection {a b} {return $a}
                            proc sizeof_collection {x} {return [llength $x]}
                            proc read_sdc {f} {uplevel 1 [list source $f]}
                        """)
                        tcl5.eval(ovr_cmd)
                        tcl5.call("source", str(jg_bare))
                        rsts = [c for c in ev5 if c[0] == "config_rtlds" and "-reset" in c]
                        self.assertTrue(any("u_cpu_sub.u_cpu_crg.por_rst_n" in c for c in rsts), rsts)
                        roots = [c for c in ev5 if c[0] == "create_clock" and "vclk_async_rst" not in c]
                        self.assertEqual(len(roots), 4)
                        for rc in roots:
                            self.assertTrue(rc[-1].startswith("PIN:u_cpu_sub/u_cpu_crg/"), rc)
                        gens = [c for c in ev5 if c[0] == "create_generated_clock"]
                        self.assertTrue(gens)
                        for gc in gens:
                            self.assertTrue(gc[-1].startswith("PIN:u_cpu_sub/u_cpu_crg/u_clk_tree/"), gc)
                        idlys = [c for c in ev5 if c[0] == "set_input_delay"]
                        self.assertTrue(idlys)
                        for ic in idlys:
                            self.assertTrue(ic[-1].startswith("PIN:u_cpu_sub/u_cpu_crg/"), ic)

                # R6-06: Reusing single-block CTS script across 2 instances produces 4 unique skew groups with disjoint sources
                sdc_b = out_bare / "sdc/cpu_subsys_crg.sdc"
                cts_b = out_bare / "constraints/cpu_subsys_crg_cts_innovus.tcl"
                tcl6 = tkinter.Tcl()
                tcl6.eval("""
                    foreach cmd {get_ports get_pins get_cells get_object_name} {
                        proc $cmd {args} {return [lindex $args end]}
                    }
                    foreach cmd {create_clock set_case_analysis set_sense set_clock_sense
                                 set_false_path set_input_delay set_output_delay set_clock_groups
                                 set_max_delay set_db} {proc $cmd {args} {}}
                    proc sizeof_collection {v} {return [llength $v]}
                    proc foreach_in_collection {v items body} {uplevel 1 [list foreach $v $items $body]}
                    proc create_generated_clock {args} {
                        set n [lindex $args [expr {[lsearch $args -name]+1}]]
                        set p [lindex $args end]
                        lappend ::all_clks $n
                        set ::src($n) $p
                    }
                    set ::all_clks {}
                    proc get_clocks {args} {return [lindex $args end]}
                    proc get_db {obj args} {
                        if {$obj eq "clocks" && [llength $args] == 0} {return $::all_clks}
                        if {$obj eq "pins" && [lindex $args 0] eq "-if"} {upvar 1 _p tp; return [list $tp]}
                        if {$obj eq "clocks"} {return [lindex $args 0]}
                        if {[lindex $args 0] eq ".base_name"} {return $obj}
                        if {[lindex $args 0] eq ".sources.name"} {return [list $::src($obj)]}
                        if {$obj eq "program_name"} {return place}
                        return {}
                    }
                    proc create_skew_group {args} {
                        set nm [lindex $args [expr {[lsearch $args -name]+1}]]
                        set sr [lindex $args [expr {[lsearch $args -sources]+1}]]
                        lappend ::sgs [list $nm $sr]
                    }
                    set sgs {}
                """)
                for pfx, inst in (("cpu0_", "u_cpu_sub/u_cpu0_crg"), ("cpu1_", "u_cpu_sub/u_cpu1_crg")):
                    tcl6.eval(f"""
                        set CRG_HIER {inst}
                        set CRG_CLK_PREFIX {pfx}
                        set CRG_IN_CLKS(osc_24m_buf) {{osc_24m}}
                        set CRG_IN_PERIOD(osc_24m_buf) 41.6667
                        set CRG_IN_CLKS(clk_sys_root) {{pll_sys}}
                        set CRG_IN_PERIOD(clk_sys_root) 0.833333
                        set CRG_IN_CLKS(clk_sys_div4) {{clk_sys_div4}}
                        set CRG_IN_PERIOD(clk_sys_div4) 3.333333
                        set CRG_SYNC_PAIRS {{{{clk_sys_root clk_sys_div4}}}}
                        set CRG_DFT_MODE 0
                    """)
                    tcl6.call("source", str(sdc_b))
                    tcl6.call("source", str(cts_b))
                sgs = [tcl6.splitlist(x) for x in tcl6.splitlist(tcl6.eval("set sgs"))]
                names = [g[0] for g in sgs]
                self.assertEqual(len(names), 4, sgs)
                self.assertEqual(len(set(names)), 4, f"Duplicate CTS skew group names: {names}")
                c0_srcs = [s for nm, sr in sgs if "cpu0_" in nm for s in tcl6.splitlist(sr)]
                c1_srcs = [s for nm, sr in sgs if "cpu1_" in nm for s in tcl6.splitlist(sr)]
                self.assertTrue(c0_srcs and all("u_cpu0_crg/" in s for s in c0_srcs), c0_srcs)
                self.assertTrue(c1_srcs and all("u_cpu1_crg/" in s for s in c1_srcs), c1_srcs)

        # R6-07: No vendor/product brand names in updated doc sections
        for rel in ("docs/USER_GUIDE.md", "docs/USER_GUIDE_EN.md",
                    "docs/DEVELOPER_GUIDE.md", "docs/DEVELOPER_GUIDE_EN.md"):
            dtxt = (ROOT / rel).read_text(encoding="utf-8")
            for bad in ("Innovus Stylus", "Legacy CCOPT", "Synopsys ICC2", "_cts_innovus.tcl"):
                self.assertNotIn(bad, dtxt, f"{rel}: contains {bad}")
            self.assertIn("constraints/*_cts_*.tcl", dtxt, rel)

    def test_audit_2026_12_21_r7_regressions(self):
        """Lock down all 6 R7 findings (R7-01..R7-06)."""
        import shutil
        import subprocess
        from crg_tool.schema import SpecValidationError
        from crg_tool.yaml_io import dump_yaml, load_yaml
        import verify_artifacts

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # R7-01: External warm reset on SW_OFF gate -> GF_MUX must hold in-use branch until ch0 settles, then shut OFF
            warm_doc = {
                "config": {
                    "module_name": "warm_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "refclk", "apb_rst_name": "warm_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 1000, "async_group": "dom_ref"},
                    {"name": "slowclk", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "dom_remote"},
                    {"name": "auxclk", "src_type": "OSC", "freq_mhz_max": 50, "async_group": "dom_aux"},
                ],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "warm_rst_n", "src_type": "EXT", "active_low": True},
                ],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_fast", "clk_src": "refclk", "icg_mode": "SW_OFF", "export_port": True},
                    {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "slowclk,clk_fast,auxclk", "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [],
            }
            p_warm = t / "warmosc.yaml"
            p_warm.write_text(dump_yaml(warm_doc), encoding="utf-8")
            out_warm = t / "out_warm"
            self.assertEqual(main([str(p_warm), "-o", str(out_warm), "--run-peakrdl"]), 0)
            spec_md = (out_warm / "docs/warm_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("Arbitration Clock Rule", spec_md)

            verilator = shutil.which("verilator")
            if verilator:
                verify_artifacts.verify(out_warm)
                ir_w = load_yaml((out_warm / "docs/warm_crg_ir.yaml").read_text(encoding="utf-8"))
                regs_w = {r["name"]: int(r["offset"], 16) for r in ir_w["registers"]}
                en_off = regs_w["CLK_EN_SYS"]
                en_st_off = regs_w["CLK_EN_STATUS_SYS"]
                sel_off = regs_w["CLK_SEL_CLK_OUT"]
                mux_st_off = regs_w["MUX_STATUS_CLK_OUT"]
                tb_w = t / "tb_r701.sv"
                tb_w.write_text(
                    "`timescale 1ps/1ps\n"
                    "module tb_r701;\n"
                    "  bit refclk, slowclk, auxclk, por_n, warm_n, psel, pen, pwr;\n"
                    "  bit [11:0] addr; bit [31:0] wdata;\n"
                    "  wire ready, err, fast_o, outclk; wire [31:0] rdata;\n"
                    "  int phase, cnt, short_pulse; time last_e = 0;\n"
                    "  always #500 refclk = !refclk;\n"
                    "  initial begin\n"
                    "    if (!$value$plusargs(\"phase=%d\", phase)) phase = 400;\n"
                    "    #(phase); forever #5000 slowclk = !slowclk;\n"
                    "  end\n"
                    "  initial begin #250; forever #10000 auxclk = !auxclk; end\n"
                    "  warm_crg dut(.refclk, .slowclk, .auxclk, .por_rst_n(por_n), .warm_rst_n(warm_n),\n"
                    "    .dft_scan_clk(0), .dft_scan_mode(0), .dft_atpg_mode(0), .dft_atspeed_mode(0),\n"
                    "    .dft_scan_en(0), .dft_cg_en(0), .dft_occ_bypass(0), .dft_pll_bypass(0),\n"
                    "    .dft_rst_bypass(0), .dft_rst_n(1), .s_apb_psel(psel), .s_apb_penable(pen),\n"
                    "    .s_apb_pwrite(pwr), .s_apb_paddr(addr), .s_apb_pwdata(wdata), .s_apb_pready(ready),\n"
                    "    .s_apb_pslverr(err), .s_apb_prdata(rdata), .clk_fast(fast_o), .clk_out(outclk));\n"
                    "  task automatic apb_wr(input bit [11:0] a, input bit [31:0] d);\n"
                    "    @(negedge refclk); addr=a; wdata=d; pwr=1; psel=1; pen=0;\n"
                    "    @(negedge refclk); pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err);\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  task automatic apb_rd(input bit [11:0] a, output bit [31:0] d);\n"
                    "    @(negedge refclk); addr=a; pwr=0; psel=1; pen=0;\n"
                    "    @(negedge refclk); pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err); d=rdata;\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  always @(posedge outclk) cnt++;\n"
                    "  always @(outclk) begin\n"
                    "    if (por_n && last_e > 0 && ($time - last_e) < 490) $fatal(1, \"R7-01 runt %0t\", $time - last_e);\n"
                    "    if (por_n) last_e = $time;\n"
                    "  end\n"
                    "  initial begin\n"
                    "    bit [31:0] st, en_st; int polls, w1, w2;\n"
                    "    short_pulse = $test$plusargs(\"short_warm\");\n"
                    "    #20000 por_n = 1; warm_n = 1; #60000;\n"
                    f"    apb_wr(12'h{en_off:03x}, 32'd1); #100000;\n"
                    f"    apb_wr(12'h{sel_off:03x}, 32'd1);\n"
                    f"    polls = 0; do begin #5000; apb_rd(12'h{mux_st_off:03x}, st); polls++; end while (st !== 32'h0000_0002 && polls < 80);\n"
                    "    if (st !== 32'h0000_0002) $fatal(1, \"failed switch to ch1 st=%h\", st);\n"
                    "    cnt = 0; #100000;\n"
                    "    if (cnt < 95) $fatal(1, \"ch1 edges too low: %0d\", cnt);\n"
                    "    // External async warm reset without SW switching away first\n"
                    "    warm_n = 0; #(short_pulse != 0 ? 5000 : 100000); warm_n = 1;\n"
                    "    #200000; cnt = 0; #100000; w1 = cnt;\n"
                    f"    apb_rd(12'h{mux_st_off:03x}, st); apb_rd(12'h{en_st_off:03x}, en_st);\n"
                    "    #200000; cnt = 0; #100000; w2 = cnt;\n"
                    "    if (st !== 32'h0000_0001 || en_st !== 32'd0 || w1 < 9 || w2 < 9)\n"
                    "      $fatal(1, \"R7-01 recovery failed st=%h en_st=%h w1=%0d w2=%0d\", st, en_st, w1, w2);\n"
                    "    $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                bld_w = subprocess.run(
                    [verilator, "--binary", "--timing", "--assert", "--no-sched-zero-delay",
                     "-Wno-MULTIDRIVEN", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM",
                     "--top-module", "tb_r701", "--Mdir", str(t / "bld_r701"),
                     "-f", str(out_warm / "rtl/crg_filelist_abs.f"), str(tb_w)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld_w.returncode, 0, bld_w.stderr)
                for ph in (100, 200, 400, 600, 800, 900, 990):
                    for extra in ([], ["+short_warm"]):
                        sim_w = subprocess.run([str(t / "bld_r701/Vtb_r701"), f"+phase={ph}", *extra],
                                               capture_output=True, text=True, check=False)
                        self.assertEqual(sim_w.returncode, 0, f"R7-01 ph={ph} {extra}:\n{sim_w.stdout}\n{sim_w.stderr}")

            # R7-02: Mode gating OFF GF_MUX arbitration ch0 must be REJECTED (both single-block & cross-CRG)
            arb_doc = {
                "config": {
                    "module_name": "arb_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 200, "async_group": "dom_ref"},
                    {"name": "slowclk", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "dom_slow"},
                    {"name": "auxclk", "src_type": "OSC", "freq_mhz_max": 50, "async_group": "dom_aux"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "modes": [{"name": "LP", "voltage_mv": 750}],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_arb", "clk_src": "refclk",
                     "icg_mode": "SW_ON", "export_port": True, "modes": {"LP": "OFF"}},
                    {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "clk_arb,slowclk,auxclk",
                     "mux_type": "GF_MUX", "export_port": True, "modes": {"LP": "100 MHz (slowclk/1)"}},
                ],
                "reset_tree": [],
            }
            p_arb = t / "arb_bad.yaml"
            p_arb.write_text(dump_yaml(arb_doc), encoding="utf-8")
            with self.assertRaises(SpecValidationError) as ctx_arb:
                analyze_crg(load_crg_spec(p_arb))
            self.assertIn("arbitration channel 0", str(ctx_arb.exception))
            self.assertIn("clk_arb", str(ctx_arb.exception))

            # Cross-CRG R7-02: parent LP gates OFF clock feeding child GF_MUX ch0 -> rejected during stitch
            d_xarb = t / "xarb"
            d_xarb.mkdir()
            (d_xarb / "top.yaml").write_text(dump_yaml({
                "config": {
                    "module_name": "xtop_crg", "crg_role": "TOP", "subsys_name": "TOP",
                    "hier_instance": "u_xtop", "apb_base_addr": "0x40000000",
                    "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 200, "async_group": "dom_ref"},
                    {"name": "slowclk", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "dom_slow"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "modes": [{"name": "LP", "voltage_mv": 750}],
                "clock_tree": [
                    {"subsystem": "TOP", "clk_name": "clk_arb_out", "clk_src": "refclk",
                     "icg_mode": "SW_ON", "export_port": True, "modes": {"LP": "OFF"}},
                    {"subsystem": "TOP", "clk_name": "clk_slow_out", "clk_src": "slowclk",
                     "export_port": True},
                ],
                "reset_tree": [],
                "sub_crgs": [{"mount_id": "sub", "spec_file": "sub.yaml", "hier_path": "u_sub", "apb_offset": "0x10000"}],
            }), encoding="utf-8")
            (d_xarb / "sub.yaml").write_text(dump_yaml({
                "config": {
                    "module_name": "xsub_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "hier_instance": "u_xsub", "apb_base_addr": "0x0",
                    "apb_clk_name": "clk_slow_out", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "clk_arb_out", "src_type": "TOP_IN", "from_crg": "xtop_crg", "freq_mhz_max": 200, "async_group": "dom_ref"},
                    {"name": "clk_slow_out", "src_type": "TOP_IN", "from_crg": "xtop_crg", "freq_mhz_max": 100, "async_group": "dom_slow"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "SUB", "clk_name": "clk_sub_mux", "clk_src": "clk_arb_out,clk_slow_out",
                     "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [],
            }), encoding="utf-8")
            self.assertNotEqual(main([str(d_xarb / "top.yaml"), "--check-only"]), 0)

            try:
                import tkinter
            except ImportError:
                pass
            else:
                def _eval_cdc(sdc_path: Path, setup_tcl: str = ""):
                    ti = tkinter.Tcl()
                    ev = []
                    for cmd in ("create_clock", "create_generated_clock"):
                        ti.createcommand(cmd, lambda *a, c=cmd: ev.append((c, *a)) or "")
                    for cmd in ("set_case_analysis", "set_sense", "set_clock_sense",
                                "set_false_path", "set_input_delay", "set_clock_groups"):
                        ti.createcommand(cmd, lambda *a: "")
                    ti.eval("""
                        proc get_ports {args} {return "PORT:[lindex $args end]"}
                        proc get_pins {args} {return "PIN:[lindex $args end]"}
                        proc get_clocks {args} {return "CLK:[lindex $args end]"}
                        proc all_clocks {} {return {clk vclk_async_rst}}
                        proc remove_from_collection {a b} {return $a}
                        proc sizeof_collection {x} {return [llength $x]}
                    """)
                    if setup_tcl:
                        ti.eval(setup_tcl)
                    ti.call("source", str(sdc_path))
                    return ev

                # R7-03: Partial-stitch CDC alias port & macro pin both honor runtime CRG_HIER on root & derived -source
                for label, src_pin, bare_exp, mnt_exp in (
                    ("alias", "board_sys_clk", "PORT:board_sys_clk", "PIN:chip/partition/board_sys_clk"),
                    ("macro", "u_top_pll/OUT", "PIN:u_top_pll/OUT", "PIN:chip/partition/u_top_pll/OUT"),
                ):
                    with self.subTest(r703=label):
                        d_p = t / f"partial_{label}"
                        d_p.mkdir()
                        cpu_d = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                        npu_d = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
                        cpu_d["config"]["apb_base_addr"] = "0x0"
                        npu_d["config"]["apb_base_addr"] = "0x1000"
                        for s in cpu_d["clk_sources"]:
                            if s["name"] == "clk_sys_root":
                                s["source_pin"] = src_pin
                        p_c = d_p / "cpu.yaml"
                        p_n = d_p / "npu.yaml"
                        p_c.write_text(dump_yaml(cpu_d), encoding="utf-8")
                        p_n.write_text(dump_yaml(npu_d), encoding="utf-8")
                        out_p = t / f"out_partial_{label}"
                        self.assertEqual(main([str(p_c), str(p_n), "-o", str(out_p)]), 0)
                        cdc_p = next((out_p / "cpu_subsys_crg_overview/sdc").glob("*_vc_cdc.sdc"))
                        for ovr, expected in (("", bare_exp), ("set CRG_HIER chip/partition", mnt_exp)):
                            ev = _eval_cdc(cdc_p, ovr)
                            root_c = next(c for c in ev if c[0] == "create_clock" and "clk_sys_root" in c)
                            self.assertEqual(root_c[-1], expected, (label, ovr, root_c))
                            gen_c = [c for c in ev if c[0] == "create_generated_clock" and "-master_clock" in c
                                     and c[c.index("-master_clock") + 1] == "clk_sys_root"]
                            self.assertTrue(gen_c)
                            for gc in gen_c:
                                src_arg = gc[gc.index("-source") + 1]
                                self.assertEqual(src_arg, expected, (label, ovr, gc))

                # R7-04: Standalone block CDC with LOCAL_PLL source_pin: u_pll/OUT uses port when bare, macro pin when mounted
                cpu_m = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                for s in cpu_m["clk_sources"]:
                    if s["name"] == "pll_cpu":
                        s["source_pin"] = "u_pll/OUT"
                p_cm = t / "cpu_macro.yaml"
                p_cm.write_text(dump_yaml(cpu_m), encoding="utf-8")
                out_cm = t / "out_cpu_macro"
                self.assertEqual(main([str(p_cm), "-o", str(out_cm)]), 0)
                cdc_cm = out_cm / "sdc/cpu_subsys_crg_vc_cdc.sdc"
                for ovr, expected in (
                    ("", "PORT:pll_cpu"),
                    ("set CRG_HIER u_cpu_sub/u_cpu_crg", "PIN:u_cpu_sub/u_pll/OUT"),
                    ("set CRG_HIER u_cpu_sub/u_cpu_crg; set CRG_BLK_HIER u_alt", "PIN:u_alt/u_pll/OUT"),
                ):
                    ev = _eval_cdc(cdc_cm, ovr)
                    rc = next(c for c in ev if c[0] == "create_clock" and "pll_cpu" in c)
                    self.assertEqual(rc[-1], expected, (ovr, rc))

                # R7-05: Distinct legal prefixes differing only in trailing underscores (cpu0_ vs cpu0__) get 4 unique CTS groups
                out_c5 = t / "cpu_r705"
                self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"), "-o", str(out_c5)]), 0)
                sdc5 = out_c5 / "sdc/cpu_subsys_crg.sdc"
                cts5 = out_c5 / "constraints/cpu_subsys_crg_cts_innovus.tcl"
                tcl5 = tkinter.Tcl()
                tcl5.eval("""
                    foreach cmd {get_ports get_pins get_cells get_object_name} {
                        proc $cmd {args} {return [lindex $args end]}
                    }
                    foreach cmd {create_clock set_case_analysis set_sense set_clock_sense
                                 set_false_path set_input_delay set_output_delay set_clock_groups
                                 set_max_delay set_db} {proc $cmd {args} {}}
                    proc sizeof_collection {v} {return [llength $v]}
                    proc foreach_in_collection {v items body} {uplevel 1 [list foreach $v $items $body]}
                    proc create_generated_clock {args} {
                        set n [lindex $args [expr {[lsearch $args -name]+1}]]
                        set p [lindex $args end]
                        lappend ::all_clks $n
                        set ::src($n) $p
                    }
                    set ::all_clks {}
                    proc get_clocks {args} {return [lindex $args end]}
                    proc get_db {obj args} {
                        if {$obj eq "clocks" && [llength $args] == 0} {return $::all_clks}
                        if {$obj eq "pins" && [lindex $args 0] eq "-if"} {upvar 1 _p tp; return [list $tp]}
                        if {$obj eq "clocks"} {return [lindex $args 0]}
                        if {[lindex $args 0] eq ".base_name"} {return $obj}
                        if {[lindex $args 0] eq ".sources.name"} {return [list $::src($obj)]}
                        if {$obj eq "program_name"} {return place}
                        return {}
                    }
                    proc create_skew_group {args} {
                        set nm [lindex $args [expr {[lsearch $args -name]+1}]]
                        set sr [lindex $args [expr {[lsearch $args -sources]+1}]]
                        lappend ::sgs [list $nm $sr]
                    }
                    set sgs {}
                """)
                for pfx, inst in (("cpu0_", "u_cpu_sub/u_cpu0_crg"), ("cpu0__", "u_cpu_sub/u_cpu1_crg")):
                    tcl5.eval(f"""
                        set CRG_HIER {inst}
                        set CRG_CLK_PREFIX {pfx}
                        set CRG_IN_CLKS(osc_24m_buf) {{osc_24m}}
                        set CRG_IN_PERIOD(osc_24m_buf) 41.6667
                        set CRG_IN_CLKS(clk_sys_root) {{pll_sys}}
                        set CRG_IN_PERIOD(clk_sys_root) 0.833333
                        set CRG_IN_CLKS(clk_sys_div4) {{clk_sys_div4}}
                        set CRG_IN_PERIOD(clk_sys_div4) 3.333333
                        set CRG_SYNC_PAIRS {{{{clk_sys_root clk_sys_div4}}}}
                        set CRG_DFT_MODE 0
                    """)
                    tcl5.call("source", str(sdc5))
                    tcl5.call("source", str(cts5))
                sgs5 = [tcl5.splitlist(x) for x in tcl5.splitlist(tcl5.eval("set sgs"))]
                names5 = [g[0] for g in sgs5]
                self.assertEqual(len(names5), 4, sgs5)
                self.assertEqual(len(set(names5)), 4, f"R7-05 colliding CTS group names: {names5}")
                src_sets = [set(tcl5.splitlist(sr)) for _, sr in sgs5]
                self.assertTrue(all(all("u_cpu0_crg/" in p for p in s) for s in src_sets[:2]))
                self.assertTrue(all(all("u_cpu1_crg/" in p for p in s) for s in src_sets[2:]))

    def test_registered_status_and_latch(self):
        for mod, signal in (("clk_div_int", "div_busy"), ("clken_gen", "div_busy"),
                            ("sync_div_grp", "grp_busy"), ("cbc", "cbc_busy")):
            rtl = (ROOT / "crg_lib" / f"crg_{mod}.sv").read_text()
            self.assertNotRegex(rtl, rf"assign\s+{signal}\s*=")
            self.assertRegex(rtl, rf"always_ff @\(posedge [^\n]+\n\s+if [^\n]+{signal} <= .*\n\s+else {signal} <=")
        icg = (ROOT / "crg_lib/crg_icg.sv").read_text()
        self.assertNotRegex(icg, r"en_latched\s*<=")
        self.assertIn("en_latched = en | scan_en", icg)

    def test_vc_cdc_waiver_template(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("Tcl interpreter unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            out_blk = t / "blk"
            out_soc = t / "soc"
            self.assertEqual(main([str(ROOT / "examples/top_crg.xlsx"), "-o", str(out_blk)]), 0)
            self.assertEqual(main([str(p) for p in sorted((ROOT / "examples").glob("*.xlsx")) if not p.name.startswith("~$")] + ["-o", str(out_soc)]), 0)

            for label, cons, name, pfx in (
                ("standalone", out_blk / "constraints", "top_crg", ""),
                ("full_soc", out_soc / "soc_overview/constraints", "soc_full", "u_top_crg/"),
            ):
                with self.subTest(scope=label):
                    waiver = cons / f"{name}_vc_cdc_waiver.tcl"
                    self.assertTrue(waiver.is_file(), f"Missing {waiver}")
                    vc_main = (cons / f"{name}_vc_spyglass.tcl").read_text(encoding="utf-8")
                    self.assertNotIn(waiver.name, vc_main)
                    wtxt = waiver.read_text(encoding="utf-8")
                    for ln in wtxt.splitlines():
                        if ln.strip():
                            self.assertTrue(ln.startswith("#"), f"Uncommented line in {waiver.name}: {ln}")
                    self.assertIn(f"{pfx}u_clk_tree/u_clk_sys_root/gen_gf_n/gen_ch[0]", wtxt)
                    self.assertIn(f"{pfx}u_rst_cause/u_sync_por_rst", wtxt)
                    self.assertIn("SETUP_RESET_ASSERT_MISSING", wtxt)
                    self.assertNotIn("dead_clr_sync_ch0", wtxt)
                    tcl = tkinter.Tcl()
                    called = []
                    tcl.createcommand("waive_violation", lambda *a: called.append(a) or "")
                    tcl.call("source", str(waiver))
                    self.assertEqual(called, [])

    def test_iso26262_phase1_features(self):
        import shutil
        import crg_diff
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.yaml_io import dump_yaml, load_yaml
        import verify_artifacts

        base_doc = {
            "config": {
                "module_name": "safe_crg", "crg_role": "TOP", "subsys_name": "SAFE",
                "apb_clk_name": "osc_24m", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "osc_24m", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "grp_osc"},
            ],
            "rst_sources": [
                {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                {"name": "wdt_rst_n", "src_type": "WDT", "active_low": True},
                {"name": "dbg_rst_n", "src_type": "DBG", "active_low": True},
            ],
            "clock_tree": [
                {"subsystem": "SAFE", "clk_name": "clk_core", "clk_src": "osc_24m", "icg_mode": "SW_ON", "export_port": True},
            ],
            "reset_tree": [
                {"subsystem": "SAFE", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc_24m", "rst_mode": "SYNC", "export_port": True},
                {"subsystem": "SAFE", "rst_name": "rst_core_n", "rst_src": "por_rst_n,wdt_rst_n,dbg_rst_n", "sync_clk": "osc_24m", "rst_mode": "SYNC", "sw_rst": "SW_REL", "export_port": True},
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            verilator = shutil.which("verilator")

            # 1a. rst_mask_mode=DISABLED
            doc_dis = load_yaml(dump_yaml(base_doc))
            doc_dis["config"]["rst_mask_mode"] = "DISABLED"
            p_dis = t / "safe_dis.yaml"
            p_dis.write_text(dump_yaml(doc_dis), encoding="utf-8")
            out_dis = t / "out_dis"
            self.assertEqual(main([str(p_dis), "-o", str(out_dis), "--run-peakrdl"]), 0)
            ir_dis = load_yaml((out_dis / "docs/safe_crg_ir.yaml").read_text(encoding="utf-8"))
            self.assertFalse(any(r["name"] == "RST_MASK" for r in ir_dis["registers"]))
            self.assertFalse(any(p["name"] == "lcs_debug_en" for p in ir_dis["top_ports"]))
            self.assertNotIn("crg_rst_or2", (out_dis / "rtl/safe_crg_rst_tree.sv").read_text(encoding="utf-8"))
            if verilator:
                verify_artifacts.verify(out_dis)

            # 1b. rst_mask_mode=DEBUG_GATED
            doc_dbg = load_yaml(dump_yaml(base_doc))
            doc_dbg["config"]["rst_mask_mode"] = "DEBUG_GATED"
            p_dbg = t / "safe_dbg.yaml"
            p_dbg.write_text(dump_yaml(doc_dbg), encoding="utf-8")
            out_dbg = t / "out_dbg"
            self.assertEqual(main([str(p_dbg), "-o", str(out_dbg), "--run-peakrdl"]), 0)
            ir_dbg = load_yaml((out_dbg / "docs/safe_crg_ir.yaml").read_text(encoding="utf-8"))
            self.assertTrue(any(r["name"] == "RST_MASK" for r in ir_dbg["registers"]))
            self.assertTrue(any(p["name"] == "lcs_debug_en" for p in ir_dbg["top_ports"]))
            top_sv = (out_dbg / "rtl/safe_crg.sv").read_text(encoding="utf-8")
            self.assertIn("input  logic", top_sv)
            self.assertIn("lcs_debug_en", top_sv)
            self.assertIn("assign eff_rst_mask_wdt_rst_n = reg_rst_mask_wdt_rst_n & lcs_debug_en;", top_sv)
            sdc_dbg = (out_dbg / "sdc/safe_crg.sdc").read_text(encoding="utf-8")
            self.assertIn("set_false_path -from [get_ports lcs_debug_en]", sdc_dbg)
            self.assertIn('set_false_path -through [get_pins "${_hier}lcs_debug_en"]', sdc_dbg)
            vc_dbg = (out_dbg / "constraints/safe_crg_vc_spyglass.tcl").read_text(encoding="utf-8")
            self.assertIn('create_static -name "${_hp}lcs_debug_en"', vc_dbg)
            jg_dbg = (out_dbg / "constraints/safe_crg_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            self.assertIn('"${_jg_hp}lcs_debug_en"', jg_dbg)
            sva_dbg = (out_dbg / "dv/safe_crg_sva.sv").read_text(encoding="utf-8")
            self.assertIn("(reg_rst_mask_wdt_rst_n && lcs_debug_en)", sva_dbg)
            self.assertIn("a_rst_mask_mission_wdt_rst_n", sva_dbg)
            if verilator:
                verify_artifacts.verify(out_dbg)

            # 2. asil_level cross-CRG FFI DRC
            def _make_pair(top_asil: str, sub_asil: str, allow_lower: bool = False):
                td = {
                    "config": {
                        "module_name": "asil_top_crg", "crg_role": "TOP", "subsys_name": "TOP",
                        "apb_clk_name": "osc", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                        "asil_level": top_asil,
                    },
                    "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g_osc"}],
                    "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                    "clock_tree": [{"subsystem": "TOP", "clk_name": "clk_to_sub", "clk_src": "osc", "icg_mode": "FIXED_ON", "export_port": True}],
                    "reset_tree": [{"subsystem": "TOP", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc", "rst_mode": "SYNC", "export_port": True}],
                }
                sd = {
                    "config": {
                        "module_name": "asil_sub_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                        "apb_base_addr": "0x1000", "apb_clk_name": "clk_to_sub",
                        "apb_rst_name": "rst_sub_apb_n", "por_rst_name": "por_rst_n",
                        "asil_level": sub_asil,
                    },
                    "clk_sources": [{
                        "name": "clk_to_sub", "src_type": "TOP_IN", "freq_mhz_max": 100,
                        "async_group": "g_osc", "from_crg": "asil_top_crg", "allow_lower_asil": allow_lower,
                    }],
                    "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                    "clock_tree": [{"subsystem": "SUB", "clk_name": "clk_sub", "clk_src": "clk_to_sub", "icg_mode": "SW_ON", "export_port": True}],
                    "reset_tree": [{"subsystem": "SUB", "rst_name": "rst_sub_apb_n", "rst_src": "por_rst_n", "sync_clk": "clk_to_sub", "rst_mode": "SYNC", "export_port": True}],
                }
                pt, ps = t / f"top_{top_asil}_{sub_asil}_{int(allow_lower)}.yaml", t / f"sub_{top_asil}_{sub_asil}_{int(allow_lower)}.yaml"
                pt.write_text(dump_yaml(td), encoding="utf-8")
                ps.write_text(dump_yaml(sd), encoding="utf-8")
                return pt, ps

            pt_err, ps_err = _make_pair("QM", "ASIL_B", allow_lower=False)
            with self.assertRaisesRegex(SpecValidationError, "Cross-CRG FFI Violation"):
                stitch_soc_crgs([analyze_crg(load_crg_spec(pt_err)), analyze_crg(load_crg_spec(ps_err))])

            pt_ok, ps_ok = _make_pair("QM", "ASIL_B", allow_lower=True)
            out_ffi = t / "out_ffi"
            self.assertEqual(main([str(pt_ok), str(ps_ok), "-o", str(out_ffi)]), 0)
            soc_ov = (out_ffi / "soc_overview/docs/soc_full_overview.md").read_text(encoding="utf-8")
            self.assertIn("| ASIL |", soc_ov)
            self.assertIn("ASIL_B", soc_ov)
            soc_ir = load_yaml((out_ffi / "soc_overview/docs/soc_full_ir.yaml").read_text(encoding="utf-8"))
            self.assertEqual({i["instance_name"]: i["asil_level"] for i in soc_ir["instances"]},
                             {"asil_top_crg": "QM", "asil_sub_crg": "ASIL_B"})

            # ASIL_D -> QM & ASIL_B -> ASIL_B pass without FFI warning
            for ta, sa in (("ASIL_D", "QM"), ("ASIL_B", "ASIL_B")):
                pt_p, ps_p = _make_pair(ta, sa, allow_lower=False)
                st_p = stitch_soc_crgs([analyze_crg(load_crg_spec(pt_p)), analyze_crg(load_crg_spec(ps_p))])
                self.assertFalse(any("FFI" in w for w in st_p.warnings), st_p.warnings)

            # All-QM omits ASIL column
            pt_qm, ps_qm = _make_pair("QM", "QM", allow_lower=False)
            out_qm = t / "out_qm"
            self.assertEqual(main([str(pt_qm), str(ps_qm), "-o", str(out_qm)]), 0)
            self.assertNotIn("| ASIL |", (out_qm / "soc_overview/docs/soc_full_overview.md").read_text(encoding="utf-8"))

            # 3. Spec-SHA256 provenance consistency & crg_diff ignores provenance
            sha_dbg = ir_dbg["provenance"]["spec_sha256"]
            self.assertEqual(len(sha_dbg), 64)
            self.assertIn(f"// Spec-SHA256 : {sha_dbg}", top_sv)
            self.assertIn(f"// Spec-SHA256 : {sha_dbg}", sva_dbg)
            self.assertIn(f"// Spec-SHA256 : {sha_dbg}", (out_dbg / "csr/safe_crg_csr.rdl").read_text(encoding="utf-8"))
            self.assertIn(f"# Spec-SHA256: {sha_dbg}", sdc_dbg)
            self.assertIn(f"# Spec-SHA256: {sha_dbg}", (out_dbg / "constraints/safe_crg_dont_touch.tcl").read_text(encoding="utf-8"))
            self.assertIn(f"// Spec-SHA256: {sha_dbg}", (out_dbg / "rtl/crg_filelist.f").read_text(encoding="utf-8"))

            # Comment-only change alters Spec-SHA256 but crg_diff reports zero drift
            p_dbg2 = t / "safe_dbg_comment.yaml"
            p_dbg2.write_text("# comment-only tweak\n" + p_dbg.read_text(encoding="utf-8"), encoding="utf-8")
            out_dbg2 = t / "out_dbg2"
            self.assertEqual(main([str(p_dbg2), "-o", str(out_dbg2)]), 0)
            ir_dbg2 = load_yaml((out_dbg2 / "docs/safe_crg_ir.yaml").read_text(encoding="utf-8"))
            self.assertNotEqual(ir_dbg["provenance"]["spec_sha256"], ir_dbg2["provenance"]["spec_sha256"])
            self.assertEqual(crg_diff.diff_ir_dicts(ir_dbg, ir_dbg2), ([], []))

    def test_soc1_audit_regressions(self):
        """Lock down P0-1 and P1-1..P1-8 fixes from soc1.md."""
        import shutil
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.yaml_io import dump_yaml, load_yaml
        import verify_artifacts

        verilator = shutil.which("verilator")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # P0-1 & P1-4: Warm APB reset + SW_HOLD CBC feeding GF_MUX non-zero branch (no AttributeError + nonscan exclusion)
            warm_cbc_doc = {
                "config": {
                    "module_name": "warm_cbc_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "refclk", "apb_rst_name": "warm_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g_ref"},
                    {"name": "auxclk", "src_type": "OSC", "freq_mhz_max": 200, "async_group": "g_aux"},
                ],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "warm_rst_n", "src_type": "EXT", "active_low": True},
                ],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_cbc_ch", "clk_src": "auxclk", "icg_mode": "SW_ON", "export_port": True},
                    {"subsystem": "SYS", "clk_name": "clk_mux_out", "clk_src": "refclk,clk_cbc_ch", "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "SYS", "rst_name": "rst_cbc_n", "rst_src": "por_rst_n", "sync_clk": "clk_cbc_ch",
                     "rst_mode": "CBC_ASYNC", "sw_rst": "SW_HOLD", "export_port": True},
                ],
            }
            p_wcbc = t / "warm_cbc.yaml"
            p_wcbc.write_text(dump_yaml(warm_cbc_doc), encoding="utf-8")
            out_wcbc = t / "out_wcbc"
            self.assertEqual(main([str(p_wcbc), "-o", str(out_wcbc), "--run-peakrdl"]), 0)
            nonscan = (out_wcbc / "constraints/warm_cbc_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertIn("apb_post_rst_*", nonscan)
            self.assertIn("reg_sw_rst_n_rst_cbc_n_eff_q*", nonscan)
            if verilator:
                verify_artifacts.verify(out_wcbc)

            # P1-1: PAD(has_lock=Y) with zero local clk_nodes fanout compiles cleanly with Verilator -Wall
            pad_doc = {
                "config": {
                    "module_name": "pad_lock_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "osc", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"},
                    {"name": "pad_ext", "src_type": "PAD", "freq_mhz_max": 50, "async_group": "g_pad", "has_lock": True},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [{"subsystem": "SYS", "clk_name": "clk_sys", "clk_src": "osc", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "SYS", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc", "rst_mode": "SYNC", "export_port": True}],
            }
            p_pad = t / "pad_lock.yaml"
            p_pad.write_text(dump_yaml(pad_doc), encoding="utf-8")
            out_pad = t / "out_pad"
            self.assertEqual(main([str(p_pad), "-o", str(out_pad), "--run-peakrdl"]), 0)
            if verilator:
                verify_artifacts.verify(out_pad)

            # P1-5: SW_HOLD CBC on APB clock or GF_MUX sel=0 must be rejected by DRC
            bad_p0_doc = load_yaml(dump_yaml(warm_cbc_doc))
            bad_p0_doc["clock_tree"][1]["clk_src"] = "clk_cbc_ch,refclk"
            p_bad_p0 = t / "bad_p0.yaml"
            p_bad_p0.write_text(dump_yaml(bad_p0_doc), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "SW_HOLD reset"):
                analyze_crg(load_crg_spec(p_bad_p0))

            # P1-7: Same module_name with differing rst_mask_mode must fail _rtl_sig check
            base_m = {
                "config": {
                    "module_name": "dup_crg", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "apb_clk_name": "osc", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_osc"}],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "wdt_rst_n", "src_type": "WDT", "active_low": True},
                ],
                "clock_tree": [{"subsystem": "SUB", "clk_name": "clk_s", "clk_src": "osc", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "SUB", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc", "rst_mode": "SYNC", "export_port": True}],
            }
            m1 = load_yaml(dump_yaml(base_m))
            m2 = load_yaml(dump_yaml(base_m))
            m1["config"].update(hier_instance="u_a/u_dup", apb_base_addr="0x0", rst_mask_mode="ALWAYS")
            m2["config"].update(hier_instance="u_b/u_dup", apb_base_addr="0x1000", rst_mask_mode="DEBUG_GATED")
            p1, p2 = t / "dup1.yaml", t / "dup2.yaml"
            p1.write_text(dump_yaml(m1), encoding="utf-8")
            p2.write_text(dump_yaml(m2), encoding="utf-8")
            c1, c2 = analyze_crg(load_crg_spec(p1)), analyze_crg(load_crg_spec(p2))
            c1.spec.config.instance_name, c2.spec.config.instance_name = "dup_a", "dup_b"
            with self.assertRaisesRegex(SpecValidationError, "incompatible CRG specs"):
                stitch_soc_crgs([c1, c2])

            # P1-8: Partial stitch with non-empty common LCA passes verify_artifacts.verify cleanly
            lca_a = load_yaml(dump_yaml(base_m))
            lca_b = load_yaml(dump_yaml(base_m))
            lca_a["config"].update(module_name="lca_a_crg", hier_instance="u_sub_wrap/u_a_crg", apb_base_addr="0x0")
            lca_b["config"].update(module_name="lca_b_crg", hier_instance="u_sub_wrap/u_b_crg", apb_base_addr="0x1000")
            lca_b["clk_sources"] = [{"name": "clk_s", "src_type": "TOP_IN", "freq_mhz_max": 24, "async_group": "g_osc", "from_crg": "lca_a_crg"}]
            lca_b["config"]["apb_clk_name"] = "clk_s"
            lca_b["clock_tree"] = [{"subsystem": "SUB", "clk_name": "clk_b", "clk_src": "clk_s", "icg_mode": "SW_ON", "export_port": True}]
            lca_b["reset_tree"][0]["sync_clk"] = "clk_s"
            pa, pb = t / "lca_a.yaml", t / "lca_b.yaml"
            pa.write_text(dump_yaml(lca_a), encoding="utf-8")
            pb.write_text(dump_yaml(lca_b), encoding="utf-8")
            out_lca = t / "out_lca"
            self.assertEqual(main([str(pa), str(pb), "-o", str(out_lca), "--run-peakrdl"]), 0)
            if verilator:
                verify_artifacts.verify(out_lca)

    def test_round2_closeout_p1_regressions(self):
        """Lock down all 3 round-2 P1 fixes: ref-only OSC + PAD(has_lock=Y), warm AON-only dyn DIV, APB with OCC."""
        import shutil
        from crg_tool.yaml_io import dump_yaml
        import verify_artifacts

        verilator = shutil.which("verilator")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Ref-only OSC (_ref_only=True) + PAD(has_lock=Y) -> no u_dft_scan_mux_* in dont_touch.tcl
            d1 = {
                "config": {
                    "module_name": "ref_pad_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "pad_clk", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "osc_ref", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "g_ref"},
                    {"name": "pll_main", "src_type": "PLL", "freq_mhz_max": 400, "async_group": "g_pll", "ref_clk": "osc_ref", "has_lock": True},
                    {"name": "pad_clk", "src_type": "PAD", "freq_mhz_max": 50, "async_group": "g_pad", "has_lock": True},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_main", "clk_src": "pll_main", "icg_mode": "SW_ON", "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "SYS", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "pad_clk", "rst_mode": "SYNC", "export_port": True},
                ],
            }
            p1, o1 = t / "ref_pad.yaml", t / "o1"
            p1.write_text(dump_yaml(d1), encoding="utf-8")
            self.assertEqual(main([str(p1), "-o", str(o1), "--run-peakrdl"]), 0)
            self.assertNotIn("u_dft_scan_mux_", (o1 / "constraints/ref_pad_crg_dont_touch.tcl").read_text(encoding="utf-8"))
            if verilator:
                verify_artifacts.verify(o1)

            # 2. Warm APB reset + all dynamic dividers in cold AON subsystem -> no cold_boot_done_q* in nonscan
            d2 = {
                "config": {
                    "module_name": "aon_div_crg", "crg_role": "TOP", "subsys_name": "AON",
                    "apb_clk_name": "osc", "apb_rst_name": "warm_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g_osc"}],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "warm_rst_n", "src_type": "EXT", "active_low": True},
                ],
                "clock_tree": [
                    {"subsystem": "AON", "clk_name": "clk_aon_div", "clk_src": "osc", "div_type": "INT", "div_ratio": "2-8 2", "export_port": True},
                ],
                "reset_tree": [],
            }
            p2, o2 = t / "aon_div.yaml", t / "o2"
            p2.write_text(dump_yaml(d2), encoding="utf-8")
            self.assertEqual(main([str(p2), "-o", str(o2), "--run-peakrdl"]), 0)
            ns2 = (o2 / "constraints/aon_div_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertNotIn("cold_boot_done_q*", ns2)
            self.assertNotIn("warm_rst_resync_pending*", ns2)
            if verilator:
                verify_artifacts.verify(o2)

            # 3. apb_clk channel with OCC -> no u_dft_apb_clk_mux in dont_touch.tcl
            d3 = {
                "config": {
                    "module_name": "occ_apb_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "clk_apb", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g_osc"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_apb", "clk_src": "osc", "icg_mode": "FIXED_ON", "occ": True, "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "SYS", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "clk_apb", "rst_mode": "SYNC", "export_port": True},
                ],
            }
            p3, o3 = t / "occ_apb.yaml", t / "o3"
            p3.write_text(dump_yaml(d3), encoding="utf-8")
            self.assertEqual(main([str(p3), "-o", str(o3), "--run-peakrdl"]), 0)
            self.assertNotIn("u_dft_apb_clk_mux", (o3 / "constraints/occ_apb_crg_dont_touch.tcl").read_text(encoding="utf-8"))
            if verilator:
                verify_artifacts.verify(o3)

    def test_wp1_to_wp5_cadence_signoff_regressions(self):
        """Verify WP2 u_csr protection + guarded SDC, WP3 JG waivers/FPV, WP5 verify_artifacts --tool none & crg_diff legacy IR."""
        import crg_diff
        import verify_artifacts
        from crg_tool.yaml_io import load_yaml

        # WP2 P0-4: u_csr preserved in dont_touch, guarded _sw_csr with u_csr_* in portable/soc_full SDC, single-line in dft_crg_case
        dt_top = (self.out / "top_crg/constraints/top_crg_dont_touch.tcl").read_text(encoding="utf-8")
        self.assertIn('"u_csr"', dt_top)
        with tempfile.TemporaryDirectory() as tmp_p:
            out_p = Path(tmp_p) / "portable"
            specs = sorted(p for p in (ROOT / "examples").glob("*.xlsx") if not p.name.startswith("~$"))
            self.assertEqual(main([*map(str, specs), "--run-peakrdl", "-o", str(out_p)]), 0)
            sdc_top = (out_p / "top_crg/sdc/top_crg.sdc").read_text(encoding="utf-8")
            sdc_soc = (out_p / "soc_overview/sdc/soc_full.sdc").read_text(encoding="utf-8")
            for label, s in (("block", sdc_top), ("soc_full", sdc_soc)):
                self.assertIn("set _sw_csr ", s, label)
                self.assertIn("set _sw_rst ", s, label)
                self.assertIn("u_csr_*", s, label)
                self.assertIn("set_false_path -from $_sw_csr -through $_sw_rst", s, label)
                self.assertIn("_sw_csr _sw_rst", s, label)
            self.assertIn('"${_hier}u_csr_*"', sdc_top)
            # WP5 P2-4: verify_artifacts --tool none works purely in Python without Verilator
            mods, lookups = verify_artifacts.verify(out_p, tool="none")
            self.assertEqual(mods, 4)
            self.assertEqual(lookups, 0)
        dft_case = (self.out / "top_crg/constraints/top_crg_dft_crg_case.tcl").read_text(encoding="utf-8")
        self.assertIn("_crg_dft_apply set_false_path -from [get_cells", dft_case)
        self.assertNotIn("set _sw_csr", dft_case)

        # WP3 P1-3-R2: standalone *_vc_cdc.sdc has zero set_false_path -from [get_ports ...]
        vc_top = (self.out / "top_crg/sdc/top_crg_vc_cdc.sdc").read_text(encoding="utf-8")
        self.assertNotIn("set_false_path -from [get_ports", vc_top)

        # WP3 P1-4: formal/properties.sv JASPER branch exposes grst_n
        prop_txt = (ROOT / "formal/properties.sv").read_text(encoding="utf-8")
        self.assertIn("input logic grst_n", prop_txt)
        self.assertIn("wire rst_n = grst_n && (age >= 6'd4);", prop_txt)

        # WP5 P2-5: crg_diff flags asil_level/rst_mask_mode drift even against legacy IRs lacking those keys
        ir_new = load_yaml((self.out / "top_crg/docs/top_crg_ir.yaml").read_text(encoding="utf-8"))
        ir_old = load_yaml((self.out / "top_crg/docs/top_crg_ir.yaml").read_text(encoding="utf-8"))
        ir_old["config"].pop("asil_level", None)
        ir_old["config"].pop("rst_mask_mode", None)
        self.assertEqual(crg_diff.diff_ir_dicts(ir_old, ir_new)[0], [])
        ir_new["config"]["asil_level"] = "ASIL_B"
        ir_new["config"]["rst_mask_mode"] = "DEBUG_GATED"
        brk, _ = crg_diff.diff_ir_dicts(ir_old, ir_new)
        self.assertTrue(any("asil_level" in b for b in brk), brk)
        self.assertTrue(any("rst_mask_mode" in b for b in brk), brk)

    def test_soc_md_2026_12_22_regressions(self):
        """Lock down all 7 items (T-01..T-07) from soc.md."""
        import shutil
        import subprocess
        import openpyxl
        import crg_diff
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.yaml_io import dump_yaml, load_yaml
        import verify_artifacts

        verilator = shutil.which("verilator")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # T-01: Warm-reset GF_MUX cold serialized commit + extended hold_sig + no switch_busy bounce
            warm_doc = {
                "config": {
                    "module_name": "warm_gf_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "refclk", "apb_rst_name": "warm_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 1000, "async_group": "dom_ref"},
                    {"name": "slowclk", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "dom_remote"},
                    {"name": "auxclk", "src_type": "OSC", "freq_mhz_max": 50, "async_group": "dom_aux"},
                ],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "warm_rst_n", "src_type": "EXT", "active_low": True},
                ],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_fast", "clk_src": "refclk", "icg_mode": "SW_OFF", "export_port": True},
                    {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "slowclk,clk_fast,auxclk", "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [],
            }
            p_w = t / "warm_gf.yaml"
            p_w.write_text(dump_yaml(warm_doc), encoding="utf-8")
            out_w = t / "out_w"
            self.assertEqual(main([str(p_w), "-o", str(out_w), "--run-peakrdl"]), 0)
            rtl_w = (out_w / "rtl/warm_gf_crg.sv").read_text(encoding="utf-8")
            self.assertIn("mux_sel_1hot_warm_q_clk_out", rtl_w)
            self.assertIn("u_sync_warm_mux_sel_clk_out", rtl_w)
            self.assertIn("mux_sel_1hot_cold_sync_clk_out", rtl_w)
            self.assertIn("mux_sel_1hot_clk_out[1]", rtl_w)
            self.assertNotIn("$onehot", rtl_w)
            sva_w = (out_w / "dv/warm_gf_crg_sva.sv").read_text(encoding="utf-8")
            self.assertIn("mux_sel_1hot_warm_q_clk_out", sva_w)
            ns_w = (out_w / "constraints/warm_gf_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertIn("apb_post_rst_*", ns_w)
            if verilator:
                verify_artifacts.verify(out_w)
                ir_w = load_yaml((out_w / "docs/warm_gf_crg_ir.yaml").read_text(encoding="utf-8"))
                regs_w = {r["name"]: int(r["offset"], 16) for r in ir_w["registers"]}
                en_off = regs_w["CLK_EN_SYS"]
                sel_off = regs_w["CLK_SEL_CLK_OUT"]
                st_off = regs_w["MUX_STATUS_CLK_OUT"]
                tb = t / "tb_t01.sv"
                tb.write_text(
                    "`timescale 1ps/1ps\n"
                    "module tb_t01;\n"
                    "  bit refclk, slowclk, auxclk, por_n, warm_n, psel, pen, pwr;\n"
                    "  bit [11:0] addr; bit [31:0] wdata;\n"
                    "  wire ready, err, fast_o, outclk; wire [31:0] rdata;\n"
                    "  int phase, delay_ps, rst_w_ps, cnt;\n"
                    "  bit prev_busy, seen_zero, bounce, monitor_bounce = 0;\n"
                    "  always #500 refclk = !refclk;\n"
                    "  initial begin\n"
                    "    if (!$value$plusargs(\"phase=%d\", phase)) phase = 400;\n"
                    "    #(phase); forever #5000 slowclk = !slowclk;\n"
                    "  end\n"
                    "  initial begin #250; forever #10000 auxclk = !auxclk; end\n"
                    "  warm_gf_crg dut(.refclk, .slowclk, .auxclk, .por_rst_n(por_n), .warm_rst_n(warm_n),\n"
                    "    .dft_scan_clk(0), .dft_scan_mode(0), .dft_atpg_mode(0), .dft_atspeed_mode(0),\n"
                    "    .dft_scan_en(0), .dft_cg_en(0), .dft_occ_bypass(0), .dft_pll_bypass(0),\n"
                    "    .dft_rst_bypass(0), .dft_rst_n(1), .s_apb_psel(psel), .s_apb_penable(pen),\n"
                    "    .s_apb_pwrite(pwr), .s_apb_paddr(addr), .s_apb_pwdata(wdata), .s_apb_pready(ready),\n"
                    "    .s_apb_pslverr(err), .s_apb_prdata(rdata), .clk_fast(fast_o), .clk_out(outclk));\n"
                    "  always @(posedge outclk) cnt++;\n"
                    "  always @(posedge refclk) begin\n"
                    "    if (monitor_bounce) begin\n"
                    "      if (dut.mux_switch_busy_clk_out && seen_zero) bounce = 1;\n"
                    "      if (prev_busy && !dut.mux_switch_busy_clk_out) seen_zero = 1;\n"
                    "      prev_busy = dut.mux_switch_busy_clk_out;\n"
                    "    end\n"
                    "  end\n"
                    "  task automatic apb_wr(input bit [11:0] a, input bit [31:0] d);\n"
                    "    @(negedge refclk); addr=a; wdata=d; pwr=1; psel=1; pen=0;\n"
                    "    @(negedge refclk); pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err);\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  task automatic apb_rd(input bit [11:0] a, output bit [31:0] d);\n"
                    "    @(negedge refclk); addr=a; pwr=0; psel=1; pen=0;\n"
                    "    @(negedge refclk); pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err); d=rdata;\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  initial begin\n"
                    "    bit [31:0] st; int w;\n"
                    "    if (!$value$plusargs(\"delay_ps=%d\", delay_ps)) delay_ps = 10000;\n"
                    "    if (!$value$plusargs(\"rst_w_ps=%d\", rst_w_ps)) rst_w_ps = 6000;\n"
                    "    #20000 por_n = 1; warm_n = 1; #60000;\n"
                    f"    apb_wr(12'h{en_off:03x}, 32'd1); #100000;\n"
                    f"    apb_wr(12'h{sel_off:03x}, 32'd1);\n"
                    "    #(delay_ps);\n"
                    "    warm_n = 0; #(rst_w_ps); warm_n = 1;\n"
                    "    prev_busy = 1; seen_zero = 0; bounce = 0; monitor_bounce = 1;\n"
                    "    #400000; monitor_bounce = 0;\n"
                    f"    apb_rd(12'h{st_off:03x}, st);\n"
                    "    cnt = 0; #100000; w = cnt;\n"
                    "    if (st !== 32'h0000_0001 || w < 9 || bounce)\n"
                    "      $fatal(1, \"T-01 failed delay=%0d rst=%0d phase=%0d st=%h edges=%0d bounce=%0d\", delay_ps, rst_w_ps, phase, st, w, bounce);\n"
                    "    $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                bld = subprocess.run(
                    [verilator, "--binary", "--timing", "--assert", "--no-sched-zero-delay",
                     "-Wno-MULTIDRIVEN", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM",
                     "--top-module", "tb_t01", "--Mdir", str(t / "bld_t01"),
                     "-f", str(out_w / "rtl/crg_filelist_abs.f"), str(tb)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld.returncode, 0, bld.stderr[:1600])
                sim_bin = t / "bld_t01/Vtb_t01"
                for phase in (100, 500, 990):
                    for d_ps in (100, 10000, 25000, 55000):
                        for rw_ps in (2000, 6000, 10000):
                            r = subprocess.run(
                                [str(sim_bin), f"+phase={phase}", f"+delay_ps={d_ps}", f"+rst_w_ps={rw_ps}"],
                                capture_output=True, text=True, check=False,
                            )
                            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")

            # T-02: Cross-CRG boot deadlock DRC (modeless specs) for GF_MUX ch0 & apb_clk
            p_top_off = t / "t02_top.yaml"
            p_sub_mux = t / "t02_sub_mux.yaml"
            p_sub_apb = t / "t02_sub_apb.yaml"
            p_top_off.write_text(dump_yaml({
                "config": {
                    "module_name": "t02_top", "crg_role": "TOP", "subsys_name": "TOP",
                    "apb_clk_name": "osc", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g0"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "TOP", "clk_name": "clk_off_gate", "clk_src": "osc", "icg_mode": "SW_OFF", "export_port": True},
                    {"subsystem": "TOP", "clk_name": "clk_safe", "clk_src": "osc", "icg_mode": "FIXED_ON", "export_port": True},
                ],
                "reset_tree": [{"subsystem": "TOP", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc", "rst_mode": "SYNC", "export_port": True}],
            }), encoding="utf-8")
            p_sub_mux.write_text(dump_yaml({
                "config": {
                    "module_name": "t02_sub_mux", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "apb_base_addr": "0x1000", "apb_clk_name": "clk_safe", "apb_rst_name": "rst_sub_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "clk_off_gate", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g0", "from_crg": "t02_top"},
                    {"name": "clk_safe", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g0", "from_crg": "t02_top"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [{"subsystem": "SUB", "clk_name": "clk_mx", "clk_src": "clk_off_gate,clk_safe", "mux_type": "GF_MUX", "export_port": True}],
                "reset_tree": [{"subsystem": "SUB", "rst_name": "rst_sub_n", "rst_src": "por_rst_n", "sync_clk": "clk_safe", "rst_mode": "SYNC", "export_port": True}],
            }), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "Cross-CRG Boot Deadlock.*clk_mx.*t02_top\\.clk_off_gate"):
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_top_off)), analyze_crg(load_crg_spec(p_sub_mux))])

            p_sub_apb.write_text(dump_yaml({
                "config": {
                    "module_name": "t02_sub_apb", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "apb_base_addr": "0x1000", "apb_clk_name": "clk_off_gate", "apb_rst_name": "rst_sub_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "clk_off_gate", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g0", "from_crg": "t02_top"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [{"subsystem": "SUB", "clk_name": "clk_s", "clk_src": "clk_off_gate", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "SUB", "rst_name": "rst_sub_n", "rst_src": "por_rst_n", "sync_clk": "clk_off_gate", "rst_mode": "SYNC", "export_port": True}],
            }), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "Cross-CRG CSR Boot Deadlock.*clk_off_gate.*t02_top\\.clk_off_gate"):
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_top_off)), analyze_crg(load_crg_spec(p_sub_apb))])

            # T-03: Empty <v/> formula cache in visible spec sheet must raise ValueError
            wb_src = ROOT / "examples/top_crg.xlsx"
            wb_dst = t / "uncached_formula.xlsx"
            wb = openpyxl.load_workbook(wb_src)
            ws = wb["1_Overview"]
            target_row = None
            for r_i in range(1, ws.max_row + 1):
                if str(ws.cell(r_i, 1).value or "").strip() == "cdc_sync_stages":
                    target_row = r_i
                    break
            self.assertIsNotNone(target_row)
            ws.cell(target_row, 2).value = "=2+2"
            wb.save(wb_dst)
            wb.close()
            with self.assertRaisesRegex(ValueError, rf"1_Overview.*B{target_row}"):
                load_crg_spec(wb_dst)

            # T-04: Full-chip IR exports rst_mask_mode & crg_diff flags change as BREAKING
            t04_top = t / "t04_top.yaml"
            t04_sub = t / "t04_sub.yaml"
            t04_top_doc = {
                "config": {
                    "module_name": "t04_top", "crg_role": "TOP", "subsys_name": "TOP",
                    "apb_clk_name": "osc", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                    "rst_mask_mode": "ALWAYS",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g0"}],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "wdt_rst_n", "src_type": "WDT", "active_low": True},
                ],
                "clock_tree": [{"subsystem": "TOP", "clk_name": "clk_s", "clk_src": "osc", "icg_mode": "FIXED_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "TOP", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc", "rst_mode": "SYNC", "export_port": True}],
            }
            t04_sub_doc = {
                "config": {
                    "module_name": "t04_sub", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "apb_base_addr": "0x1000", "apb_clk_name": "clk_s", "apb_rst_name": "rst_sub_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "clk_s", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g0", "from_crg": "t04_top"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [{"subsystem": "SUB", "clk_name": "clk_sub", "clk_src": "clk_s", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "SUB", "rst_name": "rst_sub_n", "rst_src": "por_rst_n", "sync_clk": "clk_s", "rst_mode": "SYNC", "export_port": True}],
            }
            t04_sub.write_text(dump_yaml(t04_sub_doc), encoding="utf-8")
            t04_top.write_text(dump_yaml(t04_top_doc), encoding="utf-8")
            out_04_a = t / "out_04_a"
            self.assertEqual(main([str(t04_top), str(t04_sub), "-o", str(out_04_a)]), 0)
            t04_top_doc["config"]["rst_mask_mode"] = "DISABLED"
            t04_top.write_text(dump_yaml(t04_top_doc), encoding="utf-8")
            out_04_b = t / "out_04_b"
            self.assertEqual(main([str(t04_top), str(t04_sub), "-o", str(out_04_b)]), 0)
            ir_04_a = out_04_a / "soc_overview/docs/soc_full_ir.yaml"
            ir_04_b = out_04_b / "soc_overview/docs/soc_full_ir.yaml"
            self.assertEqual(
                crg_diff.main([str(ir_04_a), str(ir_04_b), "--fail-on-breaking"]),
                1,
            )
            brk_04, _ = crg_diff.diff_ir_dicts(load_yaml(ir_04_a.read_text()), load_yaml(ir_04_b.read_text()))
            self.assertTrue(any("instances: 't04_top' rst_mask_mode changed (ALWAYS -> DISABLED)" in b for b in brk_04), brk_04)

            # T-05 & T-06: Module name containing '_cts_' + strict CTS skew group / member validation
            p_cts_mod = t / "io_cts_crg.yaml"
            p_cts_mod.write_text(dump_yaml({
                "config": {
                    "module_name": "io_cts_crg", "crg_role": "TOP", "subsys_name": "IO",
                    "apb_clk_name": "osc", "apb_rst_name": "rst_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g0"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "IO", "clk_name": "clk_g0", "clk_src": "osc", "div_type": "SYNC_ICG", "div_ratio": "2-4 2", "sync_group": "io_grp", "export_port": True},
                    {"subsystem": "IO", "clk_name": "clk_g1", "clk_src": "osc", "div_type": "SYNC_ICG", "div_ratio": "2-4 4", "sync_group": "io_grp", "export_port": True},
                ],
                "reset_tree": [{"subsystem": "IO", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc", "rst_mode": "SYNC", "export_port": True}],
            }), encoding="utf-8")
            out_cts = t / "out_cts"
            self.assertEqual(main([str(p_cts_mod), "-o", str(out_cts), "--run-peakrdl"]), 0)
            if verilator:
                verify_artifacts.verify(out_cts)
                cts_p = out_cts / "constraints/io_cts_crg_cts_innovus.tcl"
                orig_cts = cts_p.read_text(encoding="utf-8")
                # Drop 1 member pin -> must fail
                cts_p.write_text(orig_cts.replace(' "${_hp}u_clk_tree/u_anchor_clk_g1/clk_out"', ""), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "member mismatch"):
                    verify_artifacts.verify(out_cts)
                # Drop entire skew group -> must fail
                cts_p.write_text("\n".join(ln for ln in orig_cts.splitlines() if not ln.startswith("_crg_create_sync_skew_group ")) + "\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "skew group mismatch"):
                    verify_artifacts.verify(out_cts)
                cts_p.write_text(orig_cts, encoding="utf-8")

            # T-07: Partial stitch with external macro source_pin + --external-pins validation
            p_p1 = t / "t07_a.yaml"
            p_p2 = t / "t07_b.yaml"
            p_p1.write_text(dump_yaml({
                "config": {
                    "module_name": "t07_a_crg", "crg_role": "SUBSYS", "subsys_name": "A",
                    "apb_base_addr": "0x0", "apb_clk_name": "clk_ext", "apb_rst_name": "rst_a_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "clk_ext", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g0", "source_pin": "u_top_pll/OUT"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [{"subsystem": "A", "clk_name": "clk_a", "clk_src": "clk_ext", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "A", "rst_name": "rst_a_n", "rst_src": "por_rst_n", "sync_clk": "clk_ext", "rst_mode": "SYNC", "export_port": True}],
            }), encoding="utf-8")
            p_p2.write_text(dump_yaml({
                "config": {
                    "module_name": "t07_b_crg", "crg_role": "SUBSYS", "subsys_name": "B",
                    "apb_base_addr": "0x1000", "apb_clk_name": "clk_a", "apb_rst_name": "rst_b_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "clk_a", "src_type": "TOP_IN", "freq_mhz_max": 100, "async_group": "g0", "from_crg": "t07_a_crg"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [{"subsystem": "B", "clk_name": "clk_b", "clk_src": "clk_a", "icg_mode": "SW_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "B", "rst_name": "rst_b_n", "rst_src": "por_rst_n", "sync_clk": "clk_a", "rst_mode": "SYNC", "export_port": True}],
            }), encoding="utf-8")
            out_07 = t / "out_07"
            self.assertEqual(main([str(p_p1), str(p_p2), "-o", str(out_07), "--run-peakrdl"]), 0)
            ov_ir_07 = load_yaml((out_07 / "t07_a_crg_overview/docs/t07_a_crg_ir.yaml").read_text(encoding="utf-8"))
            self.assertEqual(ov_ir_07.get("external_source_pins"), ["u_top_pll/OUT"])
            if verilator:
                # Default verify passes with pending external pin notice
                verify_artifacts.verify(out_07)
                # Empty external-pins manifest must fail
                with self.assertRaisesRegex(ValueError, "u_top_pll/OUT"):
                    verify_artifacts.verify(out_07, external_pins=set())
                # Matching external-pins manifest passes
                verify_artifacts.verify(out_07, external_pins={"u_top_pll/OUT"})
                # Undeclared typo macro pin must fail
                sdc_07 = out_07 / "t07_a_crg_overview/sdc/t07_a_crg.sdc"
                sdc_07.write_text(sdc_07.read_text(encoding="utf-8").replace("u_top_pll/OUT", "u_top_pll/TYPO"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "u_top_pll/TYPO"):
                    verify_artifacts.verify(out_07)

    def test_r2_2026_12_22_regressions(self):
        """Lock down R2-01..R2-05 fixes."""
        import shutil
        import zipfile
        import xml.etree.ElementTree as ET
        import openpyxl
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.xlsx_io import read_xlsx
        from crg_tool.yaml_io import dump_yaml, load_yaml
        import verify_artifacts

        verilator = shutil.which("verilator")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # R2-01: Single-block warm-reset parent SW_HOLD -> CBC (SW_REL) -> clk_fast -> GF_MUX ch1
            def _make_r201_doc(parent_sub: str, parent_sw: str) -> dict:
                return {
                    "config": {
                        "module_name": "r201_crg", "crg_role": "TOP", "subsys_name": "SYS",
                        "apb_clk_name": "refclk", "apb_rst_name": "warm_rst_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g0"},
                        {"name": "auxclk", "src_type": "OSC", "freq_mhz_max": 50, "async_group": "g1"},
                    ],
                    "rst_sources": [
                        {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                        {"name": "warm_rst_n", "src_type": "EXT", "active_low": True},
                    ],
                    "clock_tree": [
                        {"subsystem": "SYS", "clk_name": "clk_fast", "clk_src": "refclk", "icg_mode": "SW_ON", "export_port": True},
                        {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "auxclk,clk_fast", "mux_type": "GF_MUX", "export_port": True},
                    ],
                    "reset_tree": [
                        {"subsystem": parent_sub, "rst_name": "rst_parent_n", "rst_src": "por_rst_n", "sync_clk": "refclk",
                         "rst_mode": "SYNC", "sw_rst": parent_sw, "export_port": True},
                        {"subsystem": "SYS", "rst_name": "rst_fast_n", "rst_src": "rst_parent_n", "sync_clk": "clk_fast",
                         "rst_mode": "CBC_ASYNC", "sw_rst": "SW_REL", "export_port": True},
                    ],
                }

            p_r201_bad = t / "r201_bad.yaml"
            p_r201_bad.write_text(dump_yaml(_make_r201_doc("SYS", "SW_HOLD")), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "GF_MUX 'clk_out'.*rst_parent_n.*warm-reset SW_HOLD"):
                analyze_crg(load_crg_spec(p_r201_bad))

            for label, sub, sw in (("sw_rel", "SYS", "SW_REL"), ("cold_aon", "AON", "SW_HOLD")):
                p_ok = t / f"r201_{label}.yaml"
                p_ok.write_text(dump_yaml(_make_r201_doc(sub, sw)), encoding="utf-8")
                analyze_crg(load_crg_spec(p_ok))

            # R2-01 cross-CRG: parent warm SW_HOLD -> child CBC (SW_REL) -> GF_MUX ch1
            p_r201_pt = t / "r201_pt.yaml"
            p_r201_ch = t / "r201_ch.yaml"
            p_r201_pt.write_text(dump_yaml({
                "config": {
                    "module_name": "r201_pt", "crg_role": "TOP", "subsys_name": "TOP",
                    "apb_clk_name": "osc", "apb_rst_name": "warm_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g0"}],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "warm_rst_n", "src_type": "EXT", "active_low": True},
                ],
                "clock_tree": [{"subsystem": "TOP", "clk_name": "clk_s", "clk_src": "osc", "icg_mode": "FIXED_ON", "export_port": True}],
                "reset_tree": [{"subsystem": "TOP", "rst_name": "rst_parent_n", "rst_src": "por_rst_n", "sync_clk": "osc",
                                "rst_mode": "SYNC", "sw_rst": "SW_HOLD", "export_port": True}],
            }), encoding="utf-8")
            p_r201_ch.write_text(dump_yaml({
                "config": {
                    "module_name": "r201_ch", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "apb_base_addr": "0x1000", "apb_clk_name": "osc_ch", "apb_rst_name": "rst_ch_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "osc_ch", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g1"},
                    {"name": "aux_ch", "src_type": "OSC", "freq_mhz_max": 50, "async_group": "g2"},
                ],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "rst_parent_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "r201_pt"},
                ],
                "clock_tree": [
                    {"subsystem": "SUB", "clk_name": "clk_ch_fast", "clk_src": "osc_ch", "icg_mode": "SW_ON", "export_port": True},
                    {"subsystem": "SUB", "clk_name": "clk_ch_mux", "clk_src": "aux_ch,clk_ch_fast", "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "SUB", "rst_name": "rst_ch_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc_ch", "rst_mode": "SYNC", "export_port": True},
                    {"subsystem": "SUB", "rst_name": "rst_fast_n", "rst_src": "rst_parent_n", "sync_clk": "clk_ch_fast",
                     "rst_mode": "CBC_ASYNC", "sw_rst": "SW_REL", "export_port": True},
                ],
            }), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "Cross-CRG Warm-Reset GF_MUX Deadlock.*r201_pt\\.rst_parent_n"):
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_r201_pt)), analyze_crg(load_crg_spec(p_r201_ch))])

            # R2-02: Cross-CRG boot deadlock when ONLY reset crosses CRG boundary (local clock CBC -> upstream SW_HOLD)
            p_r202_ch = t / "r202_ch.yaml"
            p_r202_ch.write_text(dump_yaml({
                "config": {
                    "module_name": "r202_ch", "crg_role": "SUBSYS", "subsys_name": "SUB",
                    "apb_base_addr": "0x1000", "apb_clk_name": "clk_ch_fast", "apb_rst_name": "rst_ch_apb_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "osc_ch", "src_type": "OSC", "freq_mhz_max": 100, "async_group": "g1"},
                    {"name": "aux_ch", "src_type": "OSC", "freq_mhz_max": 50, "async_group": "g2"},
                ],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "rst_parent_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "r201_pt"},
                ],
                "clock_tree": [
                    {"subsystem": "SUB", "clk_name": "clk_ch_fast", "clk_src": "osc_ch", "icg_mode": "SW_ON", "export_port": True},
                    {"subsystem": "SUB", "clk_name": "clk_ch_mux", "clk_src": "clk_ch_fast,aux_ch", "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "SUB", "rst_name": "rst_ch_apb_n", "rst_src": "por_rst_n", "sync_clk": "osc_ch", "rst_mode": "SYNC", "export_port": True},
                    {"subsystem": "SUB", "rst_name": "rst_fast_n", "rst_src": "rst_parent_n", "sync_clk": "clk_ch_fast",
                     "rst_mode": "CBC_ASYNC", "sw_rst": "SW_REL", "export_port": True},
                ],
            }), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "Cross-CRG (CSR )?Boot Deadlock.*r201_pt\\.rst_parent_n"):
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_r201_pt)), analyze_crg(load_crg_spec(p_r202_ch))])

            # R2-03: Boolean formula cell missing/empty/whitespace <v> must raise ValueError; 0/1 parse cleanly
            wb_src = ROOT / "examples/top_crg.xlsx"
            wb_ro = openpyxl.load_workbook(wb_src, read_only=True, data_only=True)
            ws_ro = wb_ro["1_Overview"]
            en_row = next(r_i for r_i, row in enumerate(ws_ro.iter_rows(values_only=True), 1) if row and str(row[0] or "").strip() == "enable_clk_en_status")
            wb_ro.close()
            ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
            ET.register_namespace("", ns)
            with zipfile.ZipFile(wb_src, "r") as zin:
                files = {n: zin.read(n) for n in zin.namelist()}
            for mode, inner_xml, expect_err in (
                ("missing_v", "<f>1=1</f>", True),
                ("empty_v", "<f>1=1</f><v/>", True),
                ("ws_v", "<f>1=1</f><v> </v>", True),
                ("val_0", "<f>1=0</f><v>0</v>", False),
                ("val_1", "<f>1=1</f><v>1</v>", False),
            ):
                xml = ET.fromstring(files["xl/worksheets/sheet1.xml"])
                cell = xml.find(f".//{{{ns}}}c[@r='B{en_row}']")
                cell.clear()
                cell.attrib.update(r=f"B{en_row}", t="b")
                for child in ET.fromstring(f"<r xmlns='{ns}'>{inner_xml}</r>"):
                    cell.append(child)
                out_x = t / f"r203_{mode}.xlsx"
                with zipfile.ZipFile(out_x, "w") as zout:
                    for k, v in files.items():
                        zout.writestr(k, ET.tostring(xml, encoding="utf-8") if k == "xl/worksheets/sheet1.xml" else v)
                if expect_err:
                    with self.assertRaisesRegex(ValueError, rf"1_Overview.*B{en_row}"):
                        load_crg_spec(out_x)
                else:
                    sp = load_crg_spec(out_x)
                    self.assertEqual(sp.config.enable_clk_en_status, mode == "val_1")

            # R2-04: External macro pin in shared list / ${_cdc_outer} must be checked (no any() short-circuit)
            cpu_y = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            npu_y = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
            cpu_y["config"]["apb_base_addr"] = "0x0"
            npu_y["config"]["apb_base_addr"] = "0x1000"
            for s in cpu_y["clk_sources"]:
                if s["name"] == "clk_sys_root":
                    s["source_pin"] = "u_top_pll/OUT"
            for s in npu_y["clk_sources"]:
                if s["name"] == "osc_24m_buf":
                    s["source_pin"] = "u_osc/OUT"
            pc, pn = t / "r204_cpu.yaml", t / "r204_npu.yaml"
            pc.write_text(dump_yaml(cpu_y), encoding="utf-8")
            pn.write_text(dump_yaml(npu_y), encoding="utf-8")
            out_204 = t / "out_204"
            self.assertEqual(main([str(pc), str(pn), "-o", str(out_204), "--run-peakrdl"]), 0)
            if verilator:
                with self.assertRaisesRegex(ValueError, "missing external_source_pins"):
                    verify_artifacts.verify(out_204, external_pins={"u_unrelated/clk"})
                verify_artifacts.verify(out_204, external_pins={"u_top_pll/OUT", "u_osc/OUT"})
                vc_204 = next((out_204 / "cpu_subsys_crg_overview/sdc").glob("*_vc_cdc.sdc"))
                vc_orig = vc_204.read_text(encoding="utf-8")
                self.assertIn("u_top_pll/OUT", vc_orig)
                vc_204.write_text(vc_orig.replace("u_top_pll/OUT", "u_top_pll/TYPO"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "u_top_pll/TYPO"):
                    verify_artifacts.verify(out_204, external_pins={"u_top_pll/OUT", "u_osc/OUT"})

            # R2-05: CTS verifier checks script's own _CRG_DEFAULT_HIER against IR
            if verilator:
                out_205 = t / "out_205"
                self.assertEqual(main([str(ROOT / "examples/hierarchical/top_crg.yaml"), "--run-peakrdl", "-o", str(out_205)]), 0)
                cts_205 = out_205 / "soc_overview/constraints/soc_full_cts_innovus.tcl"
                cts_orig = cts_205.read_text(encoding="utf-8")
                cts_bad, n_sub = re.subn(
                    r'(set\s+_CRG_DEFAULT_HIER\(cpu_cluster1\)\s+")[^"]+(")',
                    r'\1u_cpu_sub/u_cluster0/u_cpu_crg\2',
                    cts_orig,
                )
                self.assertEqual(n_sub, 1, "Expected _CRG_DEFAULT_HIER(cpu_cluster1) in CTS script")
                cts_205.write_text(cts_bad, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "_CRG_DEFAULT_HIER\\(cpu_cluster1\\)"):
                    verify_artifacts.verify(out_205)

    def test_r3_2026_12_22_regressions(self):
        """Lock down R3-01..R3-06 fixes."""
        import shutil
        import subprocess
        import verify_artifacts
        from crg_gen import main
        from crg_tool.graph import analyze_crg
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.yaml_io import dump_yaml, load_yaml

        def _make_r301_pair(t: Path, mode: str, *, parent_sw: str = "SW_HOLD", parent_sub: str = "SYS"):
            """Build parent+child specs for clock_only / rst_only / both cross-CRG warm-reset tests."""
            if mode == "clock_only":
                parent = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": "p_r301", "crg_role": "TOP", "subsys_name": "SYS",
                        "apb_base_addr": "0x0", "apb_clk_name": "clk_ref",
                        "apb_rst_name": "rst_warm_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "clk_ref", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "dom_ref"},
                        {"name": "clk_fast_src", "src_type": "OSC", "freq_mhz_max": 200, "async_group": "dom_fast"},
                    ],
                    "clock_tree": [
                        {"subsystem": "SYS", "clk_name": "clk_fast", "clk_src": "clk_fast_src", "icg_mode": "SW_ON", "export_port": True},
                    ],
                    "rst_sources": [
                        {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                        {"name": "rst_warm_n", "src_type": "EXT", "active_low": True},
                    ],
                    "reset_tree": [
                        {"subsystem": parent_sub, "rst_name": "rst_parent_n", "rst_src": "por_rst_n",
                         "rst_mode": "SYNC", "sync_clk": "clk_ref", "sw_rst": parent_sw, "export_port": True},
                        {"subsystem": "SYS", "rst_name": "rst_fast_n", "rst_src": "rst_parent_n",
                         "rst_mode": "CBC_ASYNC", "sync_clk": "clk_fast", "sw_rst": "SW_REL", "export_port": True},
                    ],
                    "sub_crgs": [{"mount_id": "sub", "spec_file": "c_r301.yaml", "hier_path": "u_sub"}],
                }
                child = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": "c_r301", "crg_role": "SUBSYS", "subsys_name": "SUB",
                        "apb_base_addr": "0x1000", "apb_clk_name": "clk_ref",
                        "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "clk_ref", "src_type": "TOP_IN", "from_crg": "p_r301", "src_signal": "clk_ref", "freq_mhz_max": 24, "async_group": "dom_ref"},
                        {"name": "clk_fast", "src_type": "TOP_IN", "from_crg": "p_r301", "src_signal": "clk_fast", "freq_mhz_max": 200, "async_group": "dom_fast"},
                    ],
                    "clock_tree": [
                        {"subsystem": "SUB", "clk_name": "clk_mux", "clk_src": "clk_ref,clk_fast", "mux_type": "GF_MUX", "export_port": True},
                    ],
                    "rst_sources": [
                        {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    ],
                    "reset_tree": [],
                }
            else:
                parent_clk_export = mode == "both"
                parent = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": "p_r301", "crg_role": "TOP", "subsys_name": "SYS",
                        "apb_base_addr": "0x0", "apb_clk_name": "clk_ref",
                        "apb_rst_name": "rst_warm_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "clk_ref", "src_type": "OSC", "freq_mhz_max": 24, "async_group": "dom_ref"},
                        *([{"name": "clk_fast_src", "src_type": "OSC", "freq_mhz_max": 200, "async_group": "dom_fast"}] if parent_clk_export else []),
                    ],
                    "clock_tree": (
                        [{"subsystem": "SYS", "clk_name": "clk_fast", "clk_src": "clk_fast_src", "export_port": True}]
                        if parent_clk_export else []
                    ),
                    "rst_sources": [
                        {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                        {"name": "rst_warm_n", "src_type": "EXT", "active_low": True},
                    ],
                    "reset_tree": [
                        {"subsystem": parent_sub, "rst_name": "rst_parent_n", "rst_src": "por_rst_n",
                         "rst_mode": "SYNC", "sync_clk": "clk_ref", "sw_rst": parent_sw, "export_port": True},
                    ],
                    "sub_crgs": [{"mount_id": "sub", "spec_file": "c_r301.yaml", "hier_path": "u_sub"}],
                }
                child = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": "c_r301", "crg_role": "SUBSYS", "subsys_name": "SUB",
                        "apb_base_addr": "0x1000", "apb_clk_name": "clk_ref",
                        "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "clk_ref", "src_type": "TOP_IN", "from_crg": "p_r301", "src_signal": "clk_ref", "freq_mhz_max": 24, "async_group": "dom_ref"},
                        (
                            {"name": "clk_fast", "src_type": "TOP_IN", "from_crg": "p_r301", "src_signal": "clk_fast", "freq_mhz_max": 200, "async_group": "dom_fast"}
                            if parent_clk_export else
                            {"name": "clk_fast_loc", "src_type": "OSC", "freq_mhz_max": 200, "async_group": "dom_fast"}
                        ),
                    ],
                    "clock_tree": [
                        (
                            {"subsystem": "SUB", "clk_name": "clk_fast_g", "clk_src": "clk_fast", "icg_mode": "SW_ON", "export_port": True}
                            if parent_clk_export else
                            {"subsystem": "SUB", "clk_name": "clk_fast_g", "clk_src": "clk_fast_loc", "icg_mode": "SW_ON", "export_port": True}
                        ),
                        {"subsystem": "SUB", "clk_name": "clk_mux", "clk_src": "clk_ref,clk_fast_g", "mux_type": "GF_MUX", "export_port": True},
                    ],
                    "rst_sources": [
                        {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                        {"name": "rst_parent_n", "src_type": "TOP_IN", "from_crg": "p_r301", "src_signal": "rst_parent_n", "active_low": True},
                    ],
                    "reset_tree": [
                        {"subsystem": "SUB", "rst_name": "rst_fast_n", "rst_src": "rst_parent_n",
                         "rst_mode": "CBC_ASYNC", "sync_clk": "clk_fast_g", "sw_rst": "SW_REL", "export_port": True},
                    ],
                }
            d = t / f"r301_{mode}_{parent_sw}_{parent_sub}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "p_r301.yaml").write_text(dump_yaml(parent), encoding="utf-8")
            (d / "c_r301.yaml").write_text(dump_yaml(child), encoding="utf-8")
            return d

        verilator = shutil.which("verilator") is not None
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # R3-01: clock_only, rst_only, both must fail; SW_REL and AON cold controls must pass
            for mode in ("clock_only", "rst_only", "both"):
                d_bad = _make_r301_pair(t, mode, parent_sw="SW_HOLD", parent_sub="SYS")
                with self.assertRaisesRegex(SpecValidationError, "Cross-CRG Warm-Reset GF_MUX Deadlock"):
                    stitch_soc_crgs([analyze_crg(load_crg_spec(d_bad / "p_r301.yaml")),
                                     analyze_crg(load_crg_spec(d_bad / "c_r301.yaml"))])
            for kw in ({"parent_sw": "SW_REL", "parent_sub": "SYS"}, {"parent_sw": "SW_HOLD", "parent_sub": "AON"}):
                d_ok = _make_r301_pair(t, "clock_only", **kw)
                stitch_soc_crgs([analyze_crg(load_crg_spec(d_ok / "p_r301.yaml")),
                                 analyze_crg(load_crg_spec(d_ok / "c_r301.yaml"))])

            # R3-02: partial stitch external_port_aliases (no slash)
            cpu_y = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            npu_y = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
            cpu_y["config"]["apb_base_addr"] = "0x0"
            npu_y["config"]["apb_base_addr"] = "0x1000"
            for s in cpu_y["clk_sources"]:
                if s["name"] == "clk_sys_root":
                    s["source_pin"] = "board_sys_clk"
            cpu_302 = t / "r302_cpu.yaml"
            npu_302 = t / "r302_npu.yaml"
            cpu_302.write_text(dump_yaml(cpu_y), encoding="utf-8")
            npu_302.write_text(dump_yaml(npu_y), encoding="utf-8")
            out_302 = t / "out_302"
            self.assertEqual(main([str(cpu_302), str(npu_302), "--run-peakrdl", "-o", str(out_302)]), 0)
            ov_ir_302 = load_yaml((out_302 / "cpu_subsys_crg_overview/docs/cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8"))
            self.assertTrue(any(a["alias"] == "board_sys_clk" for a in ov_ir_302.get("external_port_aliases", [])))
            if verilator:
                verify_artifacts.verify(out_302)
                vc_302 = next((out_302 / "cpu_subsys_crg_overview/sdc").glob("*_vc_cdc.sdc"))
                vc_orig = vc_302.read_text(encoding="utf-8")
                self.assertIn("board_sys_clk", vc_orig)
                vc_302.write_text(vc_orig.replace("board_sys_clk", "board_sys_clk_TYPO"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "board_sys_clk_TYPO"):
                    verify_artifacts.verify(out_302)

            # R3-03: missing block IR & --tool none must still enforce external_source_pins
            cpu_y3 = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            npu_y3 = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
            cpu_y3["config"]["apb_base_addr"] = "0x0"
            npu_y3["config"]["apb_base_addr"] = "0x1000"
            for s in npu_y3["clk_sources"]:
                if s["name"] == "osc_24m_buf":
                    s["source_pin"] = "u_osc/OUT"
            cpu_303 = t / "r303_cpu.yaml"
            npu_303 = t / "r303_npu.yaml"
            cpu_303.write_text(dump_yaml(cpu_y3), encoding="utf-8")
            npu_303.write_text(dump_yaml(npu_y3), encoding="utf-8")
            out_303 = t / "out_303"
            self.assertEqual(main([str(cpu_303), str(npu_303), "--run-peakrdl", "-o", str(out_303)]), 0)
            npu_ir_p = out_303 / "npu_subsys_crg/docs/npu_subsys_crg_ir.yaml"
            npu_ir_bak = npu_ir_p.read_text(encoding="utf-8")
            npu_ir_p.unlink()
            with self.assertRaisesRegex(ValueError, "missing block IR.*npu_subsys_crg"):
                verify_artifacts.verify(out_303, tool="none", external_pins=set())
            npu_ir_p.write_text(npu_ir_bak, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "u_osc/OUT"):
                verify_artifacts.verify(out_303, tool="none", external_pins=set())
            verify_artifacts.verify(out_303, tool="none", external_pins={"u_osc/OUT"})

            # R3-04: missing _CRG_DEFAULT_HIER in dft_nonscan / dont_touch must fail
            if verilator:
                out_304 = t / "out_304"
                self.assertEqual(main([str(ROOT / "examples/hierarchical/top_crg.yaml"), "--run-peakrdl", "-o", str(out_304)]), 0)
                for fname in ("soc_full_dft_nonscan.tcl", "soc_full_dont_touch.tcl"):
                    fp = out_304 / "soc_overview/constraints" / fname
                    orig = fp.read_text(encoding="utf-8")
                    bad, n_del = re.subn(r'^set\s+_CRG_DEFAULT_HIER\(cpu_cluster1\).*\n', '', orig, flags=re.M)
                    self.assertEqual(n_del, 1, f"Expected _CRG_DEFAULT_HIER(cpu_cluster1) in {fname}")
                    fp.write_text(bad, encoding="utf-8")
                    try:
                        with self.assertRaisesRegex(ValueError, rf"{re.escape(fname)}:\d+:.*cpu_cluster1"):
                            verify_artifacts.verify(out_304)
                    finally:
                        fp.write_text(orig, encoding="utf-8")

            # R3-05: provenance.applied_hier for standalone --hier runs + crg_diff clean
            if verilator:
                out_def = t / "r305_def"
                out_u = t / "r305_u"
                out_c = t / "r305_c"
                cpu_xlsx = str(ROOT / "examples/subsys_cpu_crg.xlsx")
                self.assertEqual(main([cpu_xlsx, "--run-peakrdl", "-o", str(out_def)]), 0)
                self.assertEqual(main([cpu_xlsx, "--hier", "u_cpu_crg", "--run-peakrdl", "-o", str(out_u)]), 0)
                self.assertEqual(main([cpu_xlsx, "--hier", "chip/inst1", "--run-peakrdl", "-o", str(out_c)]), 0)
                verify_artifacts.verify(out_def)
                verify_artifacts.verify(out_u)
                verify_artifacts.verify(out_c)
                ir_def = out_def / "docs/cpu_subsys_crg_ir.yaml"
                ir_c = out_c / "docs/cpu_subsys_crg_ir.yaml"
                self.assertEqual(load_yaml(ir_c.read_text(encoding="utf-8"))["provenance"]["applied_hier"], "chip/inst1")
                diff_run = subprocess.run(
                    [sys.executable, str(ROOT / "tools/crg_diff.py"), "--fail-on-breaking", str(ir_def), str(ir_c)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(diff_run.returncode, 0, diff_run.stdout + diff_run.stderr)

            # R3-06: block-level external_source_pins with --legacy-sdc
            if verilator:
                cpu_y6 = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                npu_y6 = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
                cpu_y6["config"]["apb_base_addr"] = "0x0"
                npu_y6["config"]["apb_base_addr"] = "0x1000"
                for s in cpu_y6["clk_sources"]:
                    if s["name"] == "clk_sys_root":
                        s["source_pin"] = "u_top_pll/OUT"
                cpu_306 = t / "r306_cpu.yaml"
                npu_306 = t / "r306_npu.yaml"
                cpu_306.write_text(dump_yaml(cpu_y6), encoding="utf-8")
                npu_306.write_text(dump_yaml(npu_y6), encoding="utf-8")
                out_306 = t / "out_306"
                self.assertEqual(main([str(cpu_306), str(npu_306), "--legacy-sdc", "--run-peakrdl", "-o", str(out_306)]), 0)
                verify_artifacts.verify(out_306, external_pins={"u_top_pll/OUT"})
                with self.assertRaisesRegex(ValueError, "u_top_pll/OUT"):
                    verify_artifacts.verify(out_306, external_pins=set())
                func_306 = out_306 / "cpu_subsys_crg/sdc/cpu_subsys_crg_func.sdc"
                func_orig = func_306.read_text(encoding="utf-8")
                self.assertIn("u_top_pll/OUT", func_orig)
                func_306.write_text(func_orig.replace("u_top_pll/OUT", "u_top_pll/TYPO"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "u_top_pll/TYPO"):
                    verify_artifacts.verify(out_306, external_pins={"u_top_pll/OUT"})

    def test_r5_2026_12_22_regressions(self):
        """Lock down R5-01..R5-06 fixes."""
        import shutil
        import subprocess
        import verify_artifacts
        from crg_gen import main
        from crg_tool.yaml_io import dump_yaml, load_yaml

        verilator = shutil.which("verilator") is not None
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # R5-01: shared external root clock `internal` flag & target order independent of module name
            def _run_r501(npu_mod: str) -> tuple[dict, str]:
                cpu_y = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                npu_y = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
                cpu_y["config"]["apb_base_addr"] = "0x0"
                npu_y["config"]["apb_base_addr"] = "0x1000"
                npu_y["config"]["module_name"] = npu_mod
                for s in npu_y["clk_sources"]:
                    if s["name"] == "osc_24m_buf":
                        s["source_pin"] = "u_osc/OUT"
                p_cpu = t / f"r501_{npu_mod}_cpu.yaml"
                p_npu = t / f"r501_{npu_mod}_npu.yaml"
                p_cpu.write_text(dump_yaml(cpu_y), encoding="utf-8")
                p_npu.write_text(dump_yaml(npu_y), encoding="utf-8")
                out = t / f"out_r501_{npu_mod}"
                self.assertEqual(main([str(p_cpu), str(p_npu), "--run-peakrdl", "-o", str(out)]), 0)
                ov_sdc = (out / "cpu_subsys_crg_overview/sdc/cpu_subsys_crg.sdc").read_text(encoding="utf-8")
                ov_man = load_yaml((out / "cpu_subsys_crg_overview/sdc/cpu_subsys_crg_sdc_manifest.yaml").read_text(encoding="utf-8"))
                return ov_man, ov_sdc

            man_a, sdc_a = _run_r501("npu_subsys_crg")
            man_b, sdc_b = _run_r501("a_npu_subsys_crg")
            for man in (man_a, man_b):
                osc_entries = [c for c in man["clock_inputs"] if c["port"] == "osc_24m_buf"]
                self.assertEqual(len(osc_entries), 1)
                self.assertFalse(osc_entries[0].get("internal", False))
            self.assertIn('[get_pins [list "u_cpu_crg/osc_24m_buf" "u_osc/OUT"]]', sdc_a)
            self.assertIn('[get_pins [list "u_cpu_crg/osc_24m_buf" "u_osc/OUT"]]', sdc_b)
            if shutil.which("tclsh"):
                for lbl, sdc_txt in (("npu_subsys_crg", sdc_a), ("a_npu_subsys_crg", sdc_b)):
                    sdc_p = t / f"r501_{lbl}.sdc"
                    sdc_p.write_text(sdc_txt, encoding="utf-8")
                    drv_p = t / f"r501_{lbl}_drv.tcl"
                    drv_p.write_text(
                        "set CRG_HIER u_top\n"
                        "array set CRG_IN_CLKS {clk_sys_div2 c2 clk_sys_div4 c4 clk_sys_root cr}\n"
                        "array set CRG_IN_PERIOD {clk_sys_div2 1.6 clk_sys_div4 3.3 clk_sys_root 0.8}\n"
                        "proc get_ports {args} { return $args }\n"
                        "proc get_pins {args} { return $args }\n"
                        "proc get_cells {args} { return {} }\n"
                        "proc sizeof_collection {x} { return 0 }\n"
                        "proc create_clock {args} {}\n"
                        "proc create_generated_clock {args} {}\n"
                        "proc set_clock_groups {args} {}\n"
                        "proc set_false_path {args} {}\n"
                        "proc set_max_delay {args} {}\n"
                        "proc set_multicycle_path {args} {}\n"
                        "proc set_case_analysis {args} {}\n"
                        "proc set_clock_sense {args} {}\n"
                        "proc set_sense {args} {}\n"
                        f"source {{{sdc_p}}}\n",
                        encoding="utf-8",
                    )
                    run = subprocess.run(["tclsh", str(drv_p)], text=True, capture_output=True, check=False)
                    self.assertNotEqual(run.returncode, 0, f"{lbl}: expected missing CRG_IN_CLKS(osc_24m_buf) error")
                    self.assertIn("osc_24m_buf", run.stderr + run.stdout)

            # R5-02: per-clock external macro pin binding check in full hierarchical SoC
            if verilator:
                hier_dir = t / "r502_hier"
                shutil.copytree(ROOT / "examples/hierarchical", hier_dir)
                cpu_h = load_yaml((hier_dir / "subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                for s in cpu_h["clk_sources"]:
                    if s["name"] == "pll_cpu":
                        s["source_pin"] = "u_pll/OUT"
                (hier_dir / "subsys_cpu_crg.yaml").write_text(dump_yaml(cpu_h), encoding="utf-8")
                out_502 = t / "out_502"
                self.assertEqual(main([str(hier_dir / "top_crg.yaml"), "--run-peakrdl", "-o", str(out_502)]), 0)
                ext_502 = {"u_pll/OUT", "u_cpu_sub/u_cluster0/u_pll/OUT", "u_cpu_sub/u_cluster1/u_pll/OUT"}
                verify_artifacts.verify(out_502, external_pins=ext_502)
                sdc_502 = out_502 / "soc_overview/sdc/soc_full.sdc"
                orig_502 = sdc_502.read_text(encoding="utf-8")
                self.assertIn("u_cpu_sub/u_cluster1/u_pll/OUT", orig_502)
                sdc_502.write_text(
                    orig_502.replace("u_cpu_sub/u_cluster1/u_pll/OUT", "u_cpu_sub/u_cluster0/u_pll/OUT"),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "unauthorized external macro pin"):
                    verify_artifacts.verify(out_502, external_pins=ext_502)

            # R5-03 & R5-04: set _src_* validation, CDC root clock completeness, and read_sdc forms
            if verilator:
                cpu_y3 = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                npu_y3 = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
                cpu_y3["config"]["apb_base_addr"] = "0x0"
                npu_y3["config"]["apb_base_addr"] = "0x1000"
                for s in cpu_y3["clk_sources"]:
                    if s["name"] == "clk_sys_root":
                        s["source_pin"] = "u_top_pll/OUT"
                p_cpu3 = t / "r503_cpu.yaml"
                p_npu3 = t / "r503_npu.yaml"
                p_cpu3.write_text(dump_yaml(cpu_y3), encoding="utf-8")
                p_npu3.write_text(dump_yaml(npu_y3), encoding="utf-8")
                out_503 = t / "out_503"
                self.assertEqual(main([str(p_cpu3), str(p_npu3), "--run-peakrdl", "-o", str(out_503)]), 0)
                verify_artifacts.verify(out_503, external_pins={"u_top_pll/OUT"})

                vc_sdc = out_503 / "cpu_subsys_crg/sdc/cpu_subsys_crg_vc_cdc.sdc"
                vc_orig = vc_sdc.read_text(encoding="utf-8")
                # R5-03 (1): unknown var ${_cdc_blx} + typo pin
                self.assertIn("${_cdc_blk}u_top_pll/OUT", vc_orig)
                vc_sdc.write_text(vc_orig.replace("${_cdc_blk}u_top_pll/OUT", "${_cdc_blx}u_top_pll/TYPO"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "_cdc_blx.*no such variable"):
                    verify_artifacts.verify(out_503, external_pins={"u_top_pll/OUT"})
                # R5-03 (2): bad port in standalone branch
                vc_sdc.write_text(vc_orig.replace("get_ports clk_sys_root", "get_ports bad_root"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "bad_root"):
                    verify_artifacts.verify(out_503, external_pins={"u_top_pll/OUT"})
                # R5-04 (1): truncated vc_cdc.sdc missing root clocks
                vc_sdc.write_text('set _hp ""\n', encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "missing expected root clock"):
                    verify_artifacts.verify(out_503, external_pins={"u_top_pll/OUT"})
                vc_sdc.write_text(vc_orig, encoding="utf-8")
                # R5-04 (2): quoted TYPO.sdc in vc_cdc.tcl
                vc_tcl = out_503 / "cpu_subsys_crg/constraints/cpu_subsys_crg_vc_cdc.tcl"
                tcl_orig = vc_tcl.read_text(encoding="utf-8")
                self.assertIn("{cpu_subsys_crg_vc_cdc.sdc}", tcl_orig)
                vc_tcl.write_text(tcl_orig.replace("{cpu_subsys_crg_vc_cdc.sdc}", '"TYPO.sdc"'), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "TYPO\\.sdc"):
                    verify_artifacts.verify(out_503, external_pins={"u_top_pll/OUT"})

            # R5-05: multi-port alias list [get_ports [list cpu_ref_ext npu_ref_ext]]
            if verilator:
                cpu_y5 = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                npu_y5 = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
                cpu_y5["config"]["apb_base_addr"] = "0x0"
                npu_y5["config"]["apb_base_addr"] = "0x1000"
                for s in cpu_y5["clk_sources"]:
                    if s["name"] == "osc_24m_buf":
                        s["source_pin"] = "cpu_ref_ext"
                for s in npu_y5["clk_sources"]:
                    if s["name"] == "osc_24m_buf":
                        s["source_pin"] = "npu_ref_ext"
                p_cpu5 = t / "r505_cpu.yaml"
                p_npu5 = t / "r505_npu.yaml"
                p_cpu5.write_text(dump_yaml(cpu_y5), encoding="utf-8")
                p_npu5.write_text(dump_yaml(npu_y5), encoding="utf-8")
                out_505 = t / "out_505"
                self.assertEqual(main([str(p_cpu5), str(p_npu5), "--run-peakrdl", "-o", str(out_505)]), 0)
                verify_artifacts.verify(out_505)
                ov_vc5 = out_505 / "cpu_subsys_crg_overview/sdc/cpu_subsys_crg_vc_cdc.sdc"
                ov_vc5_orig = ov_vc5.read_text(encoding="utf-8")
                self.assertIn("npu_ref_ext", ov_vc5_orig)
                ov_vc5.write_text(ov_vc5_orig.replace("npu_ref_ext", "npu_ref_bad"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "npu_ref_bad"):
                    verify_artifacts.verify(out_505)

            # R5-06: module named `*_overview` must not be confused with an overview directory
            if verilator:
                cpu_y6 = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
                npu_y6 = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
                cpu_y6["config"]["apb_base_addr"] = "0x0"
                npu_y6["config"]["apb_base_addr"] = "0x1000"
                npu_y6["config"]["module_name"] = "npu_overview"
                p_cpu6 = t / "r506_cpu.yaml"
                p_npu6 = t / "r506_npu.yaml"
                p_cpu6.write_text(dump_yaml(cpu_y6), encoding="utf-8")
                p_npu6.write_text(dump_yaml(npu_y6), encoding="utf-8")
                out_506 = t / "out_506"
                self.assertEqual(main([str(p_cpu6), str(p_npu6), "--run-peakrdl", "-o", str(out_506)]), 0)
                verify_artifacts.verify(out_506)
                real_ov_ir = out_506 / "cpu_subsys_crg_overview/docs/cpu_subsys_crg_ir.yaml"
                real_ov_ir.unlink()
                with self.assertRaisesRegex(ValueError, "missing overview IR"):
                    verify_artifacts.verify(out_506)

    def test_r6_2026_12_23_regressions(self):
        """Lock down R6-01..R6-03 fixes."""
        import shutil
        import subprocess
        import verify_artifacts
        from crg_gen import main
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.yaml_io import dump_yaml, load_yaml

        verilator = shutil.which("verilator") is not None
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # R6-01 (1): pll_sys.duty_cycle = 40 -> 0.3333 falling edge in all 4 SDCs
            hier_40 = t / "hier_40"
            shutil.copytree(ROOT / "examples/hierarchical", hier_40)
            top_y40 = load_yaml((hier_40 / "top_crg.yaml").read_text(encoding="utf-8"))
            for s in top_y40["clk_sources"]:
                if s["name"] == "pll_sys":
                    s["duty_cycle"] = 40
            (hier_40 / "top_crg.yaml").write_text(dump_yaml(top_y40), encoding="utf-8")
            out_40 = t / "out_40"
            self.assertEqual(main([str(hier_40 / "top_crg.yaml"), "--run-peakrdl", "-o", str(out_40)]), 0)
            for rel_sdc in (
                "top_crg/sdc/top_crg.sdc",
                "top_crg/sdc/top_crg_vc_cdc.sdc",
                "soc_overview/sdc/soc_full_vc_cdc.sdc",
                "soc_overview/sdc/soc_full.sdc",
            ):
                txt = (out_40 / rel_sdc).read_text(encoding="utf-8")
                self.assertRegex(
                    txt,
                    r'create_clock\s+-name\s+(?:\$\{_pfx\})?pll_sys\s+.*-waveform\s+\{0\.0000\s+0\.3333\}',
                    f"{rel_sdc}: expected pll_sys 40% duty waveform 0.3333",
                )

            # R6-01 (2): unmodified top_crg.yaml -> soc_full_sdc_manifest.yaml keeps pll_sys (not clk_sys_root)
            out_orig = t / "out_orig"
            self.assertEqual(main([str(ROOT / "examples/hierarchical/top_crg.yaml"), "--run-peakrdl", "-o", str(out_orig)]), 0)
            soc_man = load_yaml((out_orig / "soc_overview/sdc/soc_full_sdc_manifest.yaml").read_text(encoding="utf-8"))
            in_ports = [c["port"] for c in soc_man["clock_inputs"]]
            self.assertIn("pll_sys", in_ports)
            self.assertNotIn("clk_sys_root", in_ports)
            for co in soc_man["clock_outputs"]:
                if co["port"] == "clk_sys_root":
                    self.assertNotIn("clk_sys_root", co["derived_from"])

            # R6-01 (3): internal linked TOP_IN must keep parent `internal: true` even if renamed `aa_clk`
            for rx_name in ("clk_fast", "aa_clk"):
                d_r6 = t / f"r601_int_{rx_name}"
                d_r6.mkdir(parents=True, exist_ok=True)
                p_doc = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": "p_r601", "crg_role": "TOP", "subsys_name": "SYS",
                        "apb_base_addr": "0x0", "apb_clk_name": "refclk",
                        "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 24, "source_pin": "u_osc/OUT", "async_group": "dom_ref"},
                    ],
                    "clock_tree": [
                        {"subsystem": "SYS", "clk_name": "clk_fast", "clk_src": "refclk", "icg_mode": "SW_ON", "export_port": True},
                    ],
                    "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                    "reset_tree": [],
                    "sub_crgs": [{"mount_id": "sub", "spec_file": "c_r601.yaml", "hier_path": "u_sub"}],
                }
                c_doc = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": "c_r601", "crg_role": "SUBSYS", "subsys_name": "SUB",
                        "apb_base_addr": "0x1000", "apb_clk_name": "refclk",
                        "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "refclk", "src_type": "TOP_IN", "from_crg": "p_r601", "src_signal": "refclk", "freq_mhz_max": 24, "async_group": "dom_ref"},
                        {"name": rx_name, "src_type": "TOP_IN", "from_crg": "p_r601", "src_signal": "clk_fast", "freq_mhz_max": 24, "async_group": "dom_ref"},
                    ],
                    "clock_tree": [
                        {"subsystem": "SUB", "clk_name": "clk_sub", "clk_src": rx_name, "export_port": True},
                    ],
                    "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                    "reset_tree": [],
                }
                (d_r6 / "p_r601.yaml").write_text(dump_yaml(p_doc), encoding="utf-8")
                (d_r6 / "c_r601.yaml").write_text(dump_yaml(c_doc), encoding="utf-8")
                out_r6 = t / f"out_r601_int_{rx_name}"
                self.assertEqual(main([str(d_r6 / "p_r601.yaml"), "-o", str(out_r6)]), 0)
                m_r6 = load_yaml((out_r6 / "soc_overview/sdc/soc_full_sdc_manifest.yaml").read_text(encoding="utf-8"))
                by_p = {c["port"]: c for c in m_r6["clock_inputs"]}
                self.assertTrue(by_p["refclk"].get("internal", False))
                self.assertNotIn("clk_fast", by_p)
                self.assertNotIn("aa_clk", by_p)

            # R6-01 (4): partial stitch duty_cycle conflict across shared external TOP_IN -> SpecValidationError
            cpu_dc = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            npu_dc = load_yaml((ROOT / "examples/hierarchical/subsys_npu_crg.yaml").read_text(encoding="utf-8"))
            cpu_dc["config"]["apb_base_addr"] = "0x0"
            npu_dc["config"]["apb_base_addr"] = "0x1000"
            for s in cpu_dc["clk_sources"]:
                if s["name"] == "osc_24m_buf":
                    s["duty_cycle"] = 40
            for s in npu_dc["clk_sources"]:
                if s["name"] == "osc_24m_buf":
                    s["duty_cycle"] = 50
            p_cdc = t / "r601_dc_cpu.yaml"
            p_ndc = t / "r601_dc_npu.yaml"
            p_cdc.write_text(dump_yaml(cpu_dc), encoding="utf-8")
            p_ndc.write_text(dump_yaml(npu_dc), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "duty_cycle conflict"):
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_cdc)), analyze_crg(load_crg_spec(p_ndc))])

            # R6-02: commenting out all create_generated_clock in vc_cdc.sdc must fail verify_artifacts
            if verilator:
                cpu_vc = out_orig / "cpu_subsys_crg/sdc/cpu_subsys_crg_vc_cdc.sdc"
                cpu_vc_orig = cpu_vc.read_text(encoding="utf-8")
                cpu_vc_bad = "\n".join(
                    ("# " + ln if "create_generated_clock" in ln else ln)
                    for ln in cpu_vc_orig.splitlines()
                ) + "\n"
                cpu_vc.write_text(cpu_vc_bad, encoding="utf-8")
                try:
                    with self.assertRaisesRegex(ValueError, "missing expected generated clock|undefined clock clk_cpu_bus_mux"):
                        verify_artifacts.verify(out_orig)
                finally:
                    cpu_vc.write_text(cpu_vc_orig, encoding="utf-8")

            # R6-03: crg_diff detects duty_cycle change & sdc_clock_inputs contract drift, ignores --hier
            top_ir_50 = out_orig / "top_crg/docs/top_crg_ir.yaml"
            top_ir_40 = out_40 / "top_crg/docs/top_crg_ir.yaml"
            soc_ir_50 = out_orig / "soc_overview/docs/soc_full_ir.yaml"
            soc_ir_40 = out_40 / "soc_overview/docs/soc_full_ir.yaml"
            for old_p, new_p in ((top_ir_50, top_ir_40), (soc_ir_50, soc_ir_40)):
                dr = subprocess.run(
                    [sys.executable, str(ROOT / "tools/crg_diff.py"), "--fail-on-breaking", str(old_p), str(new_p)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(dr.returncode, 1, dr.stdout + dr.stderr)
                self.assertIn("duty_cycle", dr.stdout + dr.stderr)
            # Simulated sdc_clock_inputs port rename / internal flip
            soc_tamper = load_yaml(soc_ir_50.read_text(encoding="utf-8"))
            for ci in soc_tamper["sdc_clock_inputs"]:
                if ci["port"] == "pll_sys":
                    ci["port"] = "clk_sys_root"
            soc_ir_tamper = t / "soc_ir_tamper.yaml"
            soc_ir_tamper.write_text(dump_yaml(soc_tamper), encoding="utf-8")
            dr_t = subprocess.run(
                [sys.executable, str(ROOT / "tools/crg_diff.py"), "--fail-on-breaking", str(soc_ir_50), str(soc_ir_tamper)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(dr_t.returncode, 1, dr_t.stdout + dr_t.stderr)
            # --hier runtime change only -> return 0
            out_h1 = t / "out_r603_h1"
            out_h2 = t / "out_r603_h2"
            self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"), "-o", str(out_h1)]), 0)
            self.assertEqual(main([str(ROOT / "examples/subsys_cpu_crg.xlsx"), "--hier", "chip/inst1", "-o", str(out_h2)]), 0)
            dr_h = subprocess.run(
                [sys.executable, str(ROOT / "tools/crg_diff.py"), "--fail-on-breaking",
                 str(out_h1 / "docs/cpu_subsys_crg_ir.yaml"), str(out_h2 / "docs/cpu_subsys_crg_ir.yaml")],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(dr_h.returncode, 0, dr_h.stdout + dr_h.stderr)

    def test_full_audit_2026_12_25_regressions(self):
        import shutil
        import subprocess
        from crg_tool.gen_diagram import _build_full_soc_clock_layout
        from crg_tool.gen_sva import generate_sva_sv
        from crg_tool.graph import SpecValidationError
        from crg_tool.soc_stitch import stitch_soc_crgs
        from crg_tool.xlsx_io import read_xlsx
        from crg_tool.yaml_io import dump_yaml, load_yaml

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)

            # 1. P0: Stitched FPGA portable SDC must retain SW-reset set_false_path (no orphaned _sw_csr/_sw_rst)
            out_fpga = t / "out_fpga"
            rc = main([
                str(ROOT / "examples/hierarchical/top_crg.yaml"),
                "--cdc-target-flow", "fpga",
                "-o", str(out_fpga),
            ])
            self.assertEqual(rc, 0)
            fpga_sdc = (out_fpga / "soc_overview/sdc/soc_full.sdc").read_text(encoding="utf-8")
            self.assertIn("set _sw_csr", fpga_sdc)
            self.assertIn("set_false_path -from $_sw_csr -through $_sw_rst", fpga_sdc)

            # 2. P1: Verilator -Wall passes on crg_clk_mux_n (CRG_FORMAL+JASPER) and crg_cbc edge cycle params
            verilator = shutil.which("verilator")
            if verilator:
                crg_lib = ROOT / "crg_lib"
                mux_cmd = [
                    verilator, "--lint-only", "-Wall", "-DCRG_FORMAL", "-DJASPER",
                    f"-I{crg_lib}", "-y", str(crg_lib), "+libext+.sv",
                    str(crg_lib / "crg_clk_mux_n.sv"),
                    "--top-module", "crg_clk_mux_n",
                ]
                r_mux = subprocess.run(mux_cmd, capture_output=True, text=True, check=False)
                self.assertEqual(r_mux.returncode, 0, r_mux.stdout + r_mux.stderr)
                for post_cyc in (0, 1):
                    cbc_cmd = [
                        verilator, "--lint-only", "-Wall",
                        f"-I{crg_lib}", "-y", str(crg_lib), "+libext+.sv",
                        "-GPRE_CYC=1", "-GHOLD_CYC=1", f"-GPOST_CYC={post_cyc}",
                        str(crg_lib / "crg_cbc.sv"),
                        "--top-module", "crg_cbc",
                    ]
                    r_cbc = subprocess.run(cbc_cmd, capture_output=True, text=True, check=False)
                    self.assertEqual(r_cbc.returncode, 0, r_cbc.stdout + r_cbc.stderr)

            # 3. P1: Mode target '/<div_ratio>' on divider-less channel with pll_hint must fail DRC
            cpu_yaml = load_yaml((ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            # Add a divider-less BUF channel off pll_cpu and request pll_cpu@1600/2 in turbo mode
            cpu_yaml["clock_tree"].append({
                "clk_name": "clk_cpu_direct",
                "clk_src": "pll_cpu",
                "div_type": "NONE",
                "icg_mode": "FIXED_ON",
                "subsystem": "CPU",
                "modes": {"turbo": "pll_cpu@2000/2"},
            })
            bad_mode_p = t / "bad_mode_cpu.yaml"
            bad_mode_p.write_text(dump_yaml(cpu_yaml), encoding="utf-8")
            with self.assertRaisesRegex(SpecValidationError, "without divider"):
                analyze_crg(load_crg_spec(bad_mode_p))

            # 4. P1: Regenerated hierarchical top_crg.xlsx has blank Lock Gate on OSC/SCAN & csr_cpuif row
            wb_rows = read_xlsx(ROOT / "examples/hierarchical/top_crg.xlsx")["1_Overview"]
            cfg_map = {str(r[0]).strip(): str(r[1]).strip() for _, r in wb_rows if len(r) >= 2 and str(r[0]).strip()}
            self.assertEqual(cfg_map.get("csr_cpuif"), "apb3-flat")
            in_clk_src = False
            lock_col = None
            checked_src = set()
            for _, r in wb_rows:
                c0 = str(r[0]).strip() if r else ""
                if c0.startswith("[CLK_SOURCES]"):
                    in_clk_src = True
                    continue
                if in_clk_src and c0.startswith("["):
                    break
                if in_clk_src and c0 == "Source Name":
                    lock_col = [str(x).strip() for x in r].index("Lock Gate")
                    continue
                if in_clk_src and c0 and lock_col is not None and len(r) >= 2:
                    stype = str(r[1]).strip().upper()
                    if stype in {"OSC", "TOP_IN", "SCAN"}:
                        lock_val = str(r[lock_col]).strip() if lock_col < len(r) else ""
                        self.assertEqual(lock_val, "", f"Lock Gate should be blank for {c0} ({stype})")
                        checked_src.add(c0)
            self.assertIn("osc_24m", checked_src)
            self.assertIn("dft_scan_clk", checked_src)

            # 5. P1: Full-SoC clock diagram must not show false ASYNC split on direct source->node edges
            from crg_tool.schema import expand_sub_crgs
            _, hier_specs, _ = expand_sub_crgs(ROOT / "examples/hierarchical/top_crg.yaml")
            soc = stitch_soc_crgs([analyze_crg(s) for s in hier_specs])
            lg = _build_full_soc_clock_layout(soc)
            edge_map = {(e.src, e.dst): e for e in lg.edges}
            for pair in (
                ("peri__ext_gmac_rx_clk", "peri__clk_gmac_rx"),
                ("peri__pll_audio", "peri__clk_i2s0_div"),
            ):
                self.assertIn(pair, edge_map, f"Missing expected edge {pair}")
                self.assertFalse(edge_map[pair].async_split, f"False async_split on {pair}")

            # 6. P1: SVA CBC protocol assertion disables during dft_cg_en
            top_crg = analyze_crg(load_crg_spec(ROOT / "examples/hierarchical/top_crg.yaml"))
            sva_text = generate_sva_sv(top_crg)
            self.assertIn("property p_cbc_proto_", sva_text)
            for blk in re.findall(r"property p_cbc_proto_.*?endproperty", sva_text, flags=re.S):
                self.assertIn("dft_cg_en", blk)
