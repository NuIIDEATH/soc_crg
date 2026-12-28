"""Reproducible positive matrix, Tcl evaluation and single-fault mutations."""
import contextlib
import io
import importlib.util
import json
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"tools"))
import crg_diff
import crg_gen
from crg_tool.gen_rdl import _resolve_peakrdl_env
from crg_tool.graph import analyze_crg
from crg_tool.schema import load_crg_spec, SpecValidationError
from crg_tool.yaml_io import dump_yaml, load_yaml
from verify_artifacts import verify

SEED = 2026
requires_tools = unittest.skipUnless(
    shutil.which("verilator") and _resolve_peakrdl_env() and importlib.util.find_spec("tkinter"),
    "requires Verilator with JSON export, PeakRDL and Tcl",
)


def source(name, rate=100):
    return dict(name=name, src_type="OSC", freq_mhz_max=rate, async_group="dom_"+name)


def clock(name, parent="refclk", **options):
    return dict(subsystem="SYS", clk_name=name, clk_src=parent, export_port=True, **options)


def reset(name, **options):
    return dict(subsystem="SYS", rst_name=name, rst_src="por_rst_n",
                sync_clk="refclk", sync_stages=2, export_port=True, **options)


def case(i):
    rng = random.Random(SEED+i)
    cfg = dict(module_name="matrix_crg", crg_role="TOP", subsys_name="SYS",
               apb_clk_name="refclk", apb_rst_name="por_rst_n", por_rst_name="por_rst_n",
               csr_cpuif=rng.choice(["apb3-flat","apb4-flat","axi4-lite-flat"]),
               rst_mask_mode=rng.choice(["ALWAYS","DEBUG_GATED","DISABLED"]),
               cdc_sync_stages=rng.choice([2,3,4]), default_rst_sync_stages=rng.choice([2,3]),
               cdc_constraint_mode=["layered","strict-async"][(i>>1)%2],
               cdc_target_flow=["asic","fpga"][i%2], clk_obs_div_bits=rng.choice([1,3,6]),
               enable_clk_en_status=bool(i%3), enable_rst_status=bool(i%3),
               export_hw_status=i%3==0, auto_clk_anchor=i%3!=0)
    sources = [source("refclk")]
    clocks, resets = [], []
    doc = dict(config=cfg, clk_sources=sources, clock_tree=clocks, reset_tree=resets,
               rst_sources=[dict(name="por_rst_n", src_type="POR", active_low=True)])
    kind = i%7
    if kind==0:
        if i%3:
            clocks.append(clock("clk_root"))
    elif kind==1:
        for j in range(rng.randint(33,40)):
            c = clock(f"clk_gate{j}", icg_mode="SW_ON")
            r = reset(f"rst_ip{j}_n", rst_mode="SYNC", sw_rst="SW_REL")
            if not j:
                c["reg_offset"]="bit:35"
                r["bit_pos"]=35
            clocks.append(c)
            resets.append(r)
    elif kind==2:
        clocks.extend(clock(f"clk_ip{j}",icg_mode="SW_ON_HW") for j in range(3))
        resets.append(reset("rst_ip", rst_mode="CBC_SYNC_CLKON", sw_rst="SW_HOLD",
                            active_low=False, cbc_clks="clk_ip0,clk_ip1,clk_ip2"))
    elif kind in (3,4):
        cfg["dft_occ_mode"]="INTERNAL"
        sources.append(dict(source("pll_local",800),src_type="LOCAL_PLL",ref_clk="refclk",has_lock=False))
        sources.extend(source(f"ext{j}",rng.randint(50,200)) for j in range(6))
        clocks.append(clock("clk_select", ",".join(s["name"] for s in sources),
                            mux_type="GF_MUX",sta_mux_policy="EXPAND:refclk,pll_local,ext0"))
        for j in range(2):
            clocks.append(clock(f"clk_group{j}","clk_select", div_type="SYNC_50DUTY" if kind==3 else "SYNC_ICG",
                                sync_group="grp",div_ratio=f"1-8 {rng.randint(1,8)}",icg_mode="SW_ON"))
        clocks.append(clock("clk_capture","pll_local",occ=True))
    else:
        sources.append(source("fast",rng.randint(250,1200)))
        clocks.append(clock("clk_data","fast",div_type="INT" if kind==5 else "CLKEN",
                            div_ratio=rng.choice(["1-2 1","2-255 3"]),icg_mode="SW_ON_HW"))
        resets.append(reset("rst_ip_n",rst_mode="SYNC",sw_rst="SW_REL"))
    return doc


def invoke(args, expected=0):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        rc = crg_gen.main([*map(str,args),"--json-report"])
    result = json.loads(buf.getvalue())
    if rc != expected or (rc==0) != (result["status"]=="ok"):
        raise AssertionError((rc,result["errors"]))
    return result


def evaluate(directory, fpga):
    import tkinter
    for path in directory.rglob("*"):
        if path.suffix!=".sdc" and not path.name.endswith(("_dont_touch.tcl",
                                                       "_vc_spyglass.tcl","_jaspergold_cdc.tcl")):
            continue
        t = tkinter.Tcl()
        t.eval("""
            foreach cmd {get_pins get_cells get_clocks get_nets get_ports} {
                proc $cmd {args} {return [lindex $args end]}
            }
            proc all_clocks {} {return {refclk vclk_async_rst}}
            proc append_to_collection {name value} {upvar 1 $name c; lappend c $value}
            proc read_sdc {path} {if {![file exists $path]} {error "missing $path"}}
            foreach cmd {create_clock create_generated_clock set_clock_groups set_case_analysis
                set_clock_sense set_sense set_false_path set_max_delay set_input_delay set_output_delay
                create_reset create_static configure_cdc_asyncrst_nff_sync configure_cdc_data_sync
                configure_cdc_glitch configure_cdc_nff_sync define_glitch_free_mux
                set_rdc_define_assertion_sequence set_rdc_synchronizer config_rtlds check_cdc
                set_dont_touch set_ungroup set_boundary_optimization} {proc $cmd {args} {}}
        """)
        rel_parts = path.relative_to(directory).parts
        is_vivado_sdc = "vivado" in rel_parts
        is_asic_sdc = "synopsys" in rel_parts or "cadence" in rel_parts
        if (is_vivado_sdc or (fpga and not is_asic_sdc)) and not path.name.endswith(("_vc_cdc.sdc","_vc_spyglass.tcl","_jaspergold_cdc.tcl")):
            t.eval("proc set_property {args} {}")
        else:
            t.eval("""
                proc sizeof_collection {x} {llength $x}
                interp alias {} foreach_in_collection {} foreach
                proc get_object_name {x} {return $x}
                proc remove_from_collection {x y} {lsearch -all -inline -not -exact $x $y}
            """)
        try:
            t.call("source",str(path))
        except tkinter.TclError as exc:
            raise AssertionError(f"{path}: {t.eval('set errorInfo')}") from exc


def signature(path):
    a = analyze_crg(load_crg_spec(path))
    return (a.clk_topo_order,a.rst_topo_order,a.clk_freq_min,a.clk_freq_max,
            [(r.name,r.offset,r.reset_value) for r in a.registers])


class TestMatrix(unittest.TestCase):
    def exercise(self,i):
        doc = case(i)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            spec = base/"input.yaml"
            spec.write_text(dump_yaml(doc))
            out = base/"out"
            args = ["--legacy-sdc"] if i&4 else []
            invoke([spec,"-o",out,*args,"--run-peakrdl"])
            self.assertEqual(signature(spec),signature(out/"specs/matrix_crg.xlsx"))
            if i%7==1:
                regs = analyze_crg(load_crg_spec(spec)).registers
                for prefix in ("CLK_EN_", "SW_RST_"):
                    self.assertTrue(any(r.name.startswith(prefix) and r.name.endswith("_1") for r in regs))
            evaluate(out, doc["config"]["cdc_target_flow"]=="fpga")
            verify(out)
            doc["clock_tree"].append(clock("clk_added"))
            spec.write_text(dump_yaml(doc))
            invoke([spec,"-o",base/"new",*args])
            with contextlib.redirect_stdout(io.StringIO()) as diff:
                rc=crg_diff.main([str(root/"docs/matrix_crg_ir.yaml") for root in (out,base/"new")]+["--fail-on-breaking"])
            self.assertEqual(rc,0,diff.getvalue())

    @requires_tools
    def test_matrix(self):
        for i in range(100):
            with self.subTest(seed=SEED+i, index=i):
                try:
                    self.exercise(i)
                except Exception as exc:
                    raise AssertionError(f"seed={SEED+i} index={i}: {exc}\n{dump_yaml(case(i))}") from exc

    def reject(self,*docs):
        from crg_tool.soc_stitch import stitch_soc_crgs
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for j,doc in enumerate(docs):
                path = Path(tmp)/f"bad{j}.yaml"
                path.write_text(dump_yaml(doc))
                paths.append(path)
            with self.assertRaises(SpecValidationError) as error:
                blocks = [analyze_crg(load_crg_spec(p)) for p in paths]
                if len(blocks)>1:
                    stitch_soc_crgs(blocks)
            report = invoke([*paths,"--check-only","-o",tmp],1)
            self.assertTrue(report["errors"])
            return str(error.exception)

    def test_mutations(self):
        for key,val in [("apb_base_addr","0x1004"),("apb_addr_width",4),("unknown",True),
                        ("crg_role","bad"),("cdc_sync_stages",-1)]:
            with self.subTest(key=key):
                doc = case(1)
                doc["config"][key]=val
                self.reject(doc)
        overflow = case(5)
        overflow["config"].update(apb_addr_width=8)
        overflow["clock_tree"][0]["reg_offset"]="0x0100"
        self.assertIn("exceeds apb_addr_width",self.reject(overflow))
        multi = case(0)
        multi["config"].update(apb_base_addr="0x1004",cdc_sync_stages=0)
        errors=self.reject(multi)
        self.assertIn("apb_base_addr",errors)
        self.assertIn("cdc_sync_stages",errors)
        for word in ("logic","reset","class"):
            with self.subTest(word=word):
                self.reject(dict(case(0),clock_tree=[clock(word)]))
        self.reject(dict(case(0),clock_tree=[clock("clk_a","clk_b"),clock("clk_b","clk_a")]))
        doc = case(0)
        for a,b in (("ra_n","rb_n"),("rb_n","ra_n")):
            doc["reset_tree"].append(dict(reset(a,rst_mode="SYNC"),rst_src=b))
        self.reject(doc)
        doc = case(0)
        doc["rst_sources"][0]["active_low"]=False
        self.reject(doc)
        for opt in (dict(icg_mode="SW_OFF"),dict(div_type="CLKEN",div_ratio="1-4 2")):
            doc = case(0)
            doc["clock_tree"]=[clock("clk_bus",**opt)]
            doc["config"]["apb_clk_name"]="clk_bus"
            self.reject(doc)
        self.reject(dict(case(0),clock_tree=[clock("gated",icg_mode="SW_OFF"),
                    clock("clk_mux","gated,refclk",mux_type="GF_MUX")]))
        for mode in ("OFF","2000"):
            self.reject(dict(case(0),modes=[dict(name="LP",voltage_mv=700)],
                             clock_tree=[clock("clk_a",modes={"LP":mode})]))
        doc = case(0)
        doc["clk_sources"].append(dict(source("pll_shared",2000),src_type="LOCAL_PLL",has_lock=False))
        doc["modes"]=[dict(name="LP",voltage_mv=700)]
        doc["clock_tree"]=[clock(f"clk_{j}","refclk,pll_shared",mux_type="GF_MUX",
                           div_type="INT",div_ratio="1-4 1",modes={"LP":f"{rate} (pll_shared)"})
                           for j,rate in enumerate((1600,1800))]
        self.assertIn("conflict",self.reject(doc).lower())

    def network(self):
        docs = []
        for idx,name in enumerate(("host","mid_crg","leaf")):
            doc = case(0)
            root = name+"_osc"
            doc["config"].update(module_name=name,crg_role="TOP" if not idx else "SUBSYS",
                                 apb_clk_name=root,apb_base_addr=hex(idx*4096))
            doc["clk_sources"]=[source(root)]
            parent = root
            if idx:
                parent="clk_"+docs[-1]["config"]["module_name"]
                doc["clk_sources"].append(dict(source(parent),src_type="TOP_IN",
                                               from_crg=docs[-1]["config"]["module_name"]))
            doc["clock_tree"]=[clock("clk_"+name,parent,icg_mode="SW_ON")]
            docs.append(doc)
        return docs

    def test_cross_mutations(self):
        a,b,c = self.network()
        a["clk_sources"].append(dict(source("clk_leaf"),src_type="TOP_IN",from_crg="leaf"))
        a["clock_tree"][0]["clk_src"]="clk_leaf"
        self.assertIn("cyclic",self.reject(a,b,c).lower())
        a,b,_=self.network()
        b["config"]["apb_base_addr"]="0x0"
        self.assertIn("overlap",self.reject(a,b).lower())
        a,b,_=self.network()
        a["reset_tree"]=[dict(reset("ip_rst_n",rst_mode="SYNC"),sync_clk="host_osc")]
        b["rst_sources"].append(dict(name="ip_rst_n",src_type="TOP_IN",from_crg="host",active_low=False))
        self.assertIn("polarity",self.reject(a,b).lower())
        a,b,_=self.network()
        for doc,mode in [(a,"OFF"),(b,"100")]:
            doc["modes"]=[dict(name="LP",voltage_mv=700)]
            doc["clock_tree"][0]["modes"]={"LP":mode}
        self.assertIn("gated OFF", self.reject(a,b))

    @requires_tools
    def test_topologies(self):
        for kind in ("cascade","return","partial"):
            a,b,c=self.network()
            if kind=="cascade":
                a["modes"]=[dict(name="LP",voltage_mv=700)]
                a["clock_tree"][0]["modes"]={"LP":"OFF"}
            elif kind=="return":
                a["clk_sources"].append(dict(source("clk_leaf"),src_type="TOP_IN",from_crg="leaf"))
                a["clock_tree"].append(clock("clk_return","clk_leaf"))
            else:
                a["config"]["crg_role"]="SUBSYS"
            a["sub_crgs"]=[dict(mount_id="mid_crg",spec_file="mid_crg.yaml",hier_path="u_mid")]
            b["sub_crgs"]=[dict(mount_id="leaf",spec_file="leaf.yaml",hier_path="u_phy")]
            if kind=="return":
                b["sub_crgs"].append(dict(mount_id="spare",spec_file="leaf.yaml",hier_path="u_spare",apb_offset="0x2000"))
                a["clk_sources"][-1]["from_crg"]="mid_crg_leaf"
            with tempfile.TemporaryDirectory() as tmp,self.subTest(kind=kind):
                folder=Path(tmp)
                for doc in (a,b,c):
                    (folder/(doc["config"]["module_name"]+".yaml")).write_text(dump_yaml(doc))
                out=folder/"out"
                invoke([folder/"host.yaml","-o",out,"--run-peakrdl"])
                evaluate(out,False)
                verify(out)
                ir=load_yaml(next(out.glob("*_overview/docs/*_ir.yaml")).read_text())
                self.assertEqual(len(ir["instances"]),4 if kind=="return" else 3)
                if kind=="cascade":
                    self.assertEqual(ir["mode_map"]["LP"]["mid_crg_leaf"]["clk_freqs"]["clk_leaf"],0)

    @requires_tools
    def test_release_fixtures(self):
        if __package__:
            from .test_large_soc_stress import _build_flagship_stress_yamls
        else:
            from test_large_soc_stress import _build_flagship_stress_yamls
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for label, specs, expected in (
                ("examples", sorted(p for p in (ROOT/"examples").glob("*.xlsx") if not p.name.startswith("~$")), 4),
                ("flagship", _build_flagship_stress_yamls(base/"inputs"), 7),
            ):
                with self.subTest(label=label):
                    out = base/label
                    invoke([*specs,"-o",out,"--run-peakrdl"])
                    evaluate(out,False)
                    modules, count = verify(out)
                    self.assertEqual(modules, expected)
                    self.assertGreater(count, 0)

    @requires_tools
    def test_detect_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            spec=folder/"source.yaml"
            spec.write_text(dump_yaml(case(5)))
            out=folder/"out"
            invoke([spec,"-o",out,"--run-peakrdl"])
            verify(out)
            for rel, old, new in (
                ("sdc/cadence/modes/matrix_crg_default_core.sdc","","\nset_false_path -to [get_pins {u_clk_tree/no_such_pin}]\n"),
                ("sdc/cadence/modes/matrix_crg_default_standalone.sdc","create_clock ","# create_clock "),
                ("sdc/vivado/modes/matrix_crg_default_core.sdc","read_xdc -unmanaged","read_xdc"),
                ("sdc/matrix_crg_sdc_manifest.yaml","  domains:","  domains:\n    bogus_dom: [bogus_clk]"),
                ("constraints/matrix_crg_dft_nonscan.tcl","","\n_crg_mark_nonscan_leaf \"bad_missing_*\"\n"),
                ("csr/matrix_crg_csr.rdl","CRG_INFO @ 0x0;","CRG_INFO @ 0xFC;"),
                ("docs/matrix_crg_spec.md","`CRG_INFO`","`BAD_INFO`"),
                ("diagram/matrix_crg_clock_tree.html",'"CRG_INFO":','"BAD_INFO":'),
                ("rtl/matrix_crg.sv","input  logic","output logic"),
                ("dv/matrix_crg_sva.sv","bind matrix_crg ","bind bad_name "),
                ("rtl/crg_filelist.f","","\n../dv/matrix_crg_sva.sv\n"),
            ):
                with self.subTest(path=rel):
                    path=out/rel
                    original=path.read_text()
                    changed=original.replace(old,new) if old else original+new
                    self.assertNotEqual(original,changed)
                    path.write_text(changed)
                    try:
                        with self.assertRaises(ValueError):
                            verify(out)
                    finally:
                        path.write_text(original)
            # R7-06: removing or emptying standalone CTS script must fail verification
            cts_path = next((out / "constraints").glob("*_cts_*.tcl"))
            orig_cts = cts_path.read_text()
            try:
                cts_path.write_text("# empty\n")
                with self.assertRaises(ValueError):
                    verify(out)
                cts_path.unlink()
                with self.assertRaises(ValueError):
                    verify(out)
            finally:
                cts_path.write_text(orig_cts)
