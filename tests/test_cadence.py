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
        specs = sorted((ROOT / "examples").glob("*.xlsx"))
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
                    self.assertRegex(line, r" -(from|to) \{[^*]+\}")
            lint = path.with_name(base + "_jg_superlint_waiver.tcl").read_text()
            self.assertIn("-tag RST_IS_DCMB -hierarchy ", lint)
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
            if path.name.endswith("_top_integ.tcl"):
                self.assertNotIn("_crg_crg_sdc", path.read_text())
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
                                   ("crg_clk_mux_n", "u_ch_icg"), ("crg_clk_mux_n", "u_ch_dead_mask")):
            self.assertIn("/" + wrapper, preserve)
            self.assertRegex((ROOT / "crg_lib" / (primitive + ".sv")).read_text(), rf"\b{wrapper}\s*\(")
        tcl.eval("set CRG_RST_SYNC_MAP {{reset rst_in_n} {dout rst_out_n}}")
        tcl.eval("set CRG_HIER(cpu_subsys_crg) chip/cpu/u0")
        tcl.call("source", str(cons / "soc_full_jaspergold_cdc.tcl"))
        self.assertIn(("config_rtlds", "-reset", "-async", "chip.cpu.u0.por_rst_n", "-polarity", "low"), calls)
        self.assertTrue(any(c[-1] == "high" and c[1] == "-reset" for c in calls))
        self.assertEqual([c[1] for c in calls if c[-1] == "-find"],
                         ["-clock_domain", "-pair", "-scheme", "-reset", "-group"])
        pairs = calls.index(("check_cdc", "-pair", "-find"))
        schemes = calls.index(("check_cdc", "-scheme", "-find"))
        maps = [c[-1] for c in calls[pairs+1:schemes] if "sync_enabler" in c]
        self.assertTrue(any("chip.cpu.u0.u_clk_tree." in m and "srcdomain clk_cpu_apb" in m for m in maps))
        self.assertTrue(any("do_atomic_upd" in m for m in maps))
        self.assertTrue(all("/" not in m for m in maps))
        func = cons.parent / "sdc/soc_full_vc_cdc.sdc"
        self.assertIn(("read_sdc", str(func)), calls)
        domains = {}
        for line in func.read_text().splitlines():
            if line.startswith("set CRG_DOM_"):
                for clock in line.split("[list ")[1].split("]")[0].split():
                    domains[clock] = line.split()[1]
        for mapping in maps:
            _, src, dst = (tcl.splitlist(pair)[1] for pair in tcl.splitlist(mapping))
            self.assertNotEqual(domains[src], domains[dst])
        self.assertTrue(any("-set_order" in c for c in calls))
        for scheme, mod in (("ndff", "crg_cdc_sync"), ("reset", "crg_rst_sync")):
            self.assertTrue(any(scheme in c and mod in c for c in calls))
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
        self.assertIn(("set_db", "extra_stage", ".preserve", "true"), calls)
        self.assertIn(("set_db", "tech", ".preserve", "size_ok"), calls)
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
        for spec in (ROOT / "examples").glob("*.xlsx"):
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
                proc get_clocks {args} {return [lindex $args end]}
                proc get_object_name {obj} {return $obj}
                proc sizeof_collection {obj} {return [llength $obj]}
                proc foreach_in_collection {var objs body} {
                    uplevel 1 [list foreach $var $objs $body]
                }
                proc get_db {obj attr args} {
                    if {$obj eq "pins" || $obj eq "clocks"} {return $attr}
                    return $obj
                }
            """)
            tcl.call("source", str(path))
            self.assertTrue(any("sg_top_crg_sys_fab" in row for row in groups))
            self.assertTrue(any("ignore" in row for row in pins))
            self.assertTrue(all(len(tcl.splitlist(row[-1])) >= 2 for row in groups))

    def test_registered_status_and_latch(self):
        for mod, signal in (("clk_div_int", "div_busy"), ("clken_gen", "div_busy"),
                            ("sync_div_grp", "grp_busy"), ("cbc", "cbc_busy")):
            rtl = (ROOT / "crg_lib" / f"crg_{mod}.sv").read_text()
            self.assertNotRegex(rtl, rf"assign\s+{signal}\s*=")
            self.assertRegex(rtl, rf"always_ff @\(posedge [^\n]+\n\s+if [^\n]+{signal} <= .*\n\s+else {signal} <=")
        icg = (ROOT / "crg_lib/crg_icg.sv").read_text()
        self.assertNotRegex(icg, r"en_latched\s*<=")
        self.assertIn("en_latched = en | scan_en", icg)
