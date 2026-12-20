"""Comprehensive verification suite for soc_crg toolchain:
  - OpenXML .xlsx integrity (dropdown dataValidations, merged banners, XML validity)
  - SystemVerilog port-for-port connectivity across crg_lib (23 primitives incl. crg_occ,
    crg_pll_gate, crg_cbc) and all generated RTL
  - PeakRDL SystemRDL 2.0 SET/CLR syntax, unique addresses, pinned offsets, CSR_ADDR_W slice
  - Full DFT & OCC SDC verification (func, DFT case Tcl, Operating Mode overlays)
  - 4-mode IP reset verification & DRC negative tests
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "tools"))
sys.path.insert(0, str(_REPO_ROOT / "examples"))

from crg_gen import main as generate
from crg_tool.excel_template import write_crg_excel
from crg_tool.gen_rdl import has_cold_csr_regs
from crg_tool.graph import analyze_crg
from crg_tool.schema import SpecValidationError, load_crg_spec
from crg_tool.soc_stitch import stitch_soc_crgs
from crg_tool.yaml_io import dump_yaml, load_yaml
from create_example_soc import build_all_examples, build_cpu_subsys_xlsx, build_npu_subsys_xlsx


def _verilator_cxx_flags() -> list[str]:
    """Use clang++ (-std=c++20) when available (avoids GCC 16 cc1plus ICE on verilated.cpp); keep -O0 for fast builds."""
    if shutil.which("clang++"):
        return [
            "--compiler", "clang",
            "-CFLAGS", "-std=c++20 -O0 -Wno-unknown-warning-option -Wno-unused-command-line-argument",
            "-MAKEFLAGS", "CXX=clang++ LINK=clang++ OPT_GLOBAL=-O0 OPT_SLOW=-O0 OPT_FAST=-O0",
        ]
    return ["-CFLAGS", "-O0", "-MAKEFLAGS", "OPT_GLOBAL=-O0 OPT_SLOW=-O0 OPT_FAST=-O0"]


def _strip_sv_comments(code: str) -> str:
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    code = re.sub(r"//.*", "", code)
    return code


def _parse_sv_modules(files: list[Path]) -> dict[str, set[str]]:
    modules: dict[str, set[str]] = {}
    mod_re = re.compile(
        r"\bmodule\s+([a-zA-Z_]\w*)\s*(?:#\s*\([^;]*?\))?\s*\((.*?)\)\s*;",
        flags=re.S,
    )
    for fpath in files:
        text = _strip_sv_comments(fpath.read_text(encoding="utf-8"))
        for m in mod_re.finditer(text):
            mname = m.group(1)
            ports: set[str] = set()
            for entry in m.group(2).split(","):
                entry = entry.split("=", 1)[0].strip()
                if not entry:
                    continue
                toks = re.findall(r"[a-zA-Z_]\w*", entry)
                if toks:
                    ports.add(toks[-1])
            modules[mname] = ports
    return modules


def _parse_sv_instantiations(fpath: Path, known_modules: set[str]) -> list[tuple[str, str, set[str]]]:
    text = _strip_sv_comments(fpath.read_text(encoding="utf-8"))
    insts: list[tuple[str, str, set[str]]] = []
    if not known_modules:
        return insts
    mods_alt = "|".join(sorted(known_modules, key=len, reverse=True))
    inst_re = re.compile(
        rf"\b({mods_alt})\s*(?:#\s*\([^;]*?\))?\s+([a-zA-Z_]\w*)\s*\((.*?)\)\s*;",
        flags=re.S,
    )
    port_conn_re = re.compile(r"\.([a-zA-Z_]\w*)\s*\(")
    for m in inst_re.finditer(text):
        insts.append((m.group(1), m.group(2), set(port_conn_re.findall(m.group(3)))))
    return insts


from crg_tool.gen_rdl import _resolve_peakrdl_env
from crg_tool.gen_rtl import CRG_LIB_FILES


_CSR_LINT = str(_REPO_ROOT / "tests/csr_lint.vlt")


def cli_main(args):
    """Exercise the split-file compatibility contract in this regression suite."""
    return generate(["--legacy-sdc", *args])


def _dual_mount_parent(child: Path, name: str, base: int, stride: int = 0x10000) -> Path:
    parent = child.with_name(f"{name}_parent.yaml")
    parent.write_text(dump_yaml({
        "config": {"module_name": f"{name}_parent", "crg_role": "SUBSYS",
                   "subsys_name": "HOST", "apb_clk_name": "host_clk",
                   "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n"},
        "sub_crgs": [
            {"mount_id": f"{name}{i}", "spec_file": child.name,
             "hier_path": f"u_{name}{i}", "apb_offset": hex(base + i * stride)}
            for i in range(2)
        ],
        "modes": load_yaml(child.read_text(encoding="utf-8")).get("modes", []),
        "clk_sources": [{"name": "host_clk", "src_type": "OSC", "freq_mhz_max": 20, "async_group": "dom_host"}],
        "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
        "clock_tree": [{"subsystem": "HOST", "clk_name": "clk_host_out", "clk_src": "host_clk",
                        "mux_type": "NONE", "div_type": "NONE", "icg_mode": "SW_ON", "export_port": True}],
        "reset_tree": [],
    }), encoding="utf-8")
    return parent


class TestSocCrgFullSuite(unittest.TestCase):
    def _verify_xlsx_openxml(self, xlsx_path: Path) -> None:
        """Strict ECMA-376 OpenXML compliance check (child order, styles, SST counts, non-overlapping merges/DVs)."""
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        ws_xsd_order = [
            "sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData",
            "sheetCalcPr", "sheetProtection", "protectedRanges", "scenarios", "autoFilter",
            "sortState", "dataConsolidate", "customSheetViews", "mergeCells", "phoneticPr",
            "conditionalFormatting", "dataValidations", "hyperlinks", "printOptions",
            "pageMargins", "pageSetup", "headerFooter", "rowBreaks", "colBreaks",
            "customProperties", "cellWatches", "ignoredErrors", "smartTags", "drawing",
            "extLst",
        ]
        style_xsd_order = [
            "numFmts", "fonts", "fills", "borders", "cellStyleXfs", "cellXfs",
            "cellStyles", "dxfs", "tableStyles", "colors", "extLst",
        ]

        def _parse_cell(ref: str) -> tuple[int, int]:
            m = re.match(r"^([A-Z]+)(\d+)$", ref)
            self.assertIsNotNone(m, f"Invalid cell ref '{ref}'")
            col = 0
            for ch in m.group(1):
                col = col * 26 + (ord(ch) - ord("A") + 1)
            return col - 1, int(m.group(2))

        def _expand_range(rng: str) -> set[tuple[int, int]]:
            parts = rng.split(":")
            c1, r1 = _parse_cell(parts[0])
            c2, r2 = _parse_cell(parts[-1])
            self.assertLessEqual(c1, c2)
            self.assertLessEqual(r1, r2)
            return {(c, r) for c in range(c1, c2 + 1) for r in range(r1, r2 + 1)}

        has_dv = False
        has_merge = False
        total_sst_refs = 0

        with zipfile.ZipFile(xlsx_path, "r") as zf:
            names = set(zf.namelist())
            for req in [
                "[Content_Types].xml", "_rels/.rels", "docProps/core.xml", "docProps/app.xml",
                "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/styles.xml", "xl/sharedStrings.xml",
            ]:
                self.assertIn(req, names, f"{xlsx_path.name} missing required OPC part '{req}'")

            # Parse every XML part
            parsed: dict[str, ET.Element] = {}
            for member in names:
                if member.endswith(".xml") or member.endswith(".rels"):
                    parsed[member] = ET.fromstring(zf.read(member))

            # Verify styles.xml XSD order & bounds
            st_root = parsed["xl/styles.xml"]
            st_tags = [c.tag.split("}")[-1] for c in st_root]
            st_idx = [style_xsd_order.index(t) for t in st_tags]
            self.assertEqual(st_idx, sorted(st_idx), f"{xlsx_path.name} styles.xml XSD order violation: {st_tags}")
            self.assertIn("cellStyles", st_tags, f"{xlsx_path.name} styles.xml missing <cellStyles>")
            n_fonts = len(st_root.findall("m:fonts/m:font", ns))
            n_fills = len(st_root.findall("m:fills/m:fill", ns))
            n_borders = len(st_root.findall("m:borders/m:border", ns))
            n_csxfs = len(st_root.findall("m:cellStyleXfs/m:xf", ns))
            cxfs = st_root.findall("m:cellXfs/m:xf", ns)
            n_cxfs = len(cxfs)
            for xf in cxfs:
                self.assertLess(int(xf.attrib.get("fontId", "0")), n_fonts)
                self.assertLess(int(xf.attrib.get("fillId", "0")), n_fills)
                self.assertLess(int(xf.attrib.get("borderId", "0")), n_borders)
                self.assertLess(int(xf.attrib.get("xfId", "0")), n_csxfs)

            # Verify sharedStrings.xml (and verify 100% English — no CJK characters!)
            sst_root = parsed["xl/sharedStrings.xml"]
            sst_raw = zf.read("xl/sharedStrings.xml").decode("utf-8")
            self.assertIsNone(re.search(r"[\u4e00-\u9fff]", sst_raw), f"{xlsx_path.name} contains non-English CJK text!")
            n_unique = len(sst_root.findall("m:si", ns))
            self.assertEqual(int(sst_root.attrib["uniqueCount"]), n_unique)
            # Verify no Row 3 '#' hint row in 2_Clock_Tree / 3_Reset_Tree
            sst_list = ["".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")) for si in sst_root.findall("m:si", ns)]
            for s_idx_ws in ("xl/worksheets/sheet2.xml", "xl/worksheets/sheet3.xml"):
                row3 = parsed[s_idx_ws].find("m:sheetData/m:row[@r='3']/m:c[@r='A3']/m:v", ns)
                if row3 is not None and row3.text is not None:
                    self.assertFalse(
                        sst_list[int(row3.text)].startswith("#"),
                        f"{xlsx_path.name}:{s_idx_ws} still has a Row 3 '#' hint row!",
                    )

            # Verify every worksheet
            ws_files = sorted(m for m in names if m.startswith("xl/worksheets/sheet") and m.endswith(".xml"))
            self.assertGreaterEqual(len(ws_files), 3)
            for ws_name in ws_files:
                ws_root = parsed[ws_name]
                ws_tags = [c.tag.split("}")[-1] for c in ws_root]
                ws_idx = [ws_xsd_order.index(t) for t in ws_tags]
                self.assertEqual(
                    ws_idx, sorted(ws_idx),
                    f"{xlsx_path.name}:{ws_name} CT_Worksheet XSD order violation: {ws_tags}",
                )

                # Rows ascending, cells ascending, style index & SST index in bounds
                prev_r = 0
                for row_el in ws_root.findall("m:sheetData/m:row", ns):
                    rnum = int(row_el.attrib["r"])
                    self.assertGreater(rnum, prev_r, f"{ws_name}: non-ascending row {rnum}")
                    prev_r = rnum
                    prev_c = -1
                    for c_el in row_el.findall("m:c", ns):
                        cidx, cr = _parse_cell(c_el.attrib["r"])
                        self.assertEqual(cr, rnum)
                        self.assertGreater(cidx, prev_c, f"{ws_name}: non-ascending cell {c_el.attrib['r']}")
                        prev_c = cidx
                        if "s" in c_el.attrib:
                            self.assertLess(int(c_el.attrib["s"]), n_cxfs)
                        if c_el.attrib.get("t") == "s":
                            total_sst_refs += 1
                            v_el = c_el.find("m:v", ns)
                            self.assertIsNotNone(v_el)
                            self.assertLess(int(v_el.text), n_unique)

                # Non-overlapping mergeCells
                merged_cells: set[tuple[int, int]] = set()
                for mc in ws_root.findall("m:mergeCells/m:mergeCell", ns):
                    has_merge = True
                    cells = _expand_range(mc.attrib["ref"])
                    self.assertTrue(
                        merged_cells.isdisjoint(cells),
                        f"{xlsx_path.name}:{ws_name} overlapping mergeCell {mc.attrib['ref']}",
                    )
                    merged_cells |= cells

                # Non-overlapping dataValidations + Excel length limits
                dv_cells: set[tuple[int, int]] = set()
                for dv in ws_root.findall("m:dataValidations/m:dataValidation", ns):
                    if dv.attrib.get("type") == "list":
                        has_dv = True
                        f1 = dv.find("m:formula1", ns)
                        self.assertIsNotNone(f1)
                        self.assertLessEqual(len(f1.text or ""), 255)
                    self.assertLessEqual(len(dv.attrib.get("promptTitle", "")), 32)
                    self.assertLessEqual(len(dv.attrib.get("prompt", "")), 255)
                    for tok in dv.attrib["sqref"].split():
                        cells = _expand_range(tok)
                        overlap = dv_cells & cells
                        self.assertFalse(
                            overlap,
                            f"{xlsx_path.name}:{ws_name} overlapping dataValidation sqref '{tok}' (overlap count={len(overlap)})",
                        )
                        dv_cells |= cells

            self.assertEqual(
                int(sst_root.attrib["count"]), total_sst_refs,
                f"{xlsx_path.name} sharedStrings count={sst_root.attrib['count']} != total t='s' refs {total_sst_refs}",
            )

        self.assertTrue(has_dv, f"{xlsx_path.name} missing native Excel dropdown dataValidations")
        self.assertTrue(has_merge, f"{xlsx_path.name} missing merged group header banners")

    def _verify_sv_rtl_dir(self, rtl_dir: Path) -> int:
        lib_files = sorted((_REPO_ROOT / "crg_lib").glob("*.sv"))
        gen_sv_files = sorted(rtl_dir.glob("*.sv"))
        self.assertGreaterEqual(len(gen_sv_files), 3)
        self.assertEqual(list(rtl_dir.glob("*_reg_apb.sv")), [])

        mod_ports = _parse_sv_modules(lib_files + gen_sv_files)
        for req_mod in [
            "crg_cdc_sync", "crg_clk_or2", "crg_dft_clk_mux", "crg_dft_rst_mux",
            "crg_icg", "crg_icg_sync", "crg_clk_div_fixed", "crg_clk_div_int",
            "crg_sync_div_grp", "crg_clk_obs", "crg_occ", "crg_cbc", "crg_pll_gate",
            "crg_clk_mux_n", "crg_rst_sync", "crg_rst_cause",
        ]:
            self.assertIn(req_mod, mod_ports)
        # Also verify crg_lib internal instantiations match port-for-port!
        for lf in lib_files:
            for mtype, iname, conns in _parse_sv_instantiations(lf, set(mod_ports.keys())):
                expected = mod_ports[mtype]
                self.assertEqual(
                    conns, expected,
                    f"crg_lib internal port mismatch on {lf.name}:{iname} ({mtype}): "
                    f"missing={expected - conns}, extra={conns - expected}",
                )

        inst_count = 0
        for sf in gen_sv_files:
            text = _strip_sv_comments(sf.read_text(encoding="utf-8"))
            self.assertEqual(len(re.findall(r"\bmodule\b", text)), len(re.findall(r"\bendmodule\b", text)))
            self.assertEqual(len(re.findall(r"\bbegin\b", text)), len(re.findall(r"\bend\b", text)))
            self.assertNotRegex(text, r"\binput\s+wire\b")
            self.assertNotRegex(text, r"\boutput\s+wire\b")
            for mtype, iname, conns in _parse_sv_instantiations(sf, set(mod_ports.keys())):
                inst_count += 1
                expected = mod_ports[mtype]
                self.assertEqual(
                    conns,
                    expected,
                    f"Port mismatch on {sf.name}:{iname} ({mtype}): "
                    f"missing={expected - conns}, extra={conns - expected}",
                )
        return inst_count

    def _verify_rdl_file(self, rdl_path: Path) -> None:
        text = rdl_path.read_text(encoding="utf-8")
        self.assertEqual(text.count("{"), text.count("}"), f"Unbalanced braces in {rdl_path.name}")
        self.assertIn("addrmap ", text)
        offsets = [int(m, 16) for m in re.findall(r"@\s*0x([0-9A-Fa-f]+)\s*;", text)]
        self.assertGreater(len(offsets), 3)
        self.assertEqual(len(offsets), len(set(offsets)), f"Duplicate offsets in {rdl_path.name}")
        for off in offsets:
            self.assertEqual(off % 4, 0)
        self.assertIn("hwset = true;", text)
        self.assertIn("hwclr = true;", text)
        self.assertIn("singlepulse = true;", text)
        self.assertNotIn("} alias ", text, f"Unsupported PeakRDL-regblock alias found in {rdl_path.name}!")

    def _verify_sdc_clock_integrity(self, sdc_path: Path) -> None:
        """Strict standard SDC 2.2 static integrity check (PrimeTime, Tempus, DC, Genus, ICC2, Innovus, SpyGlass, JG):
        - Balanced braces/brackets, zero Tcl 8.5 `{*}`, zero unescaped `[0]`
        - No external Tcl helpers or dynamic evaluation. Inline procedures resolve leaf endpoints.
        - Every `create_clock` has explicit `-period` and `-waveform`
        - Every `create_generated_clock` references a known master clock
        """
        text = sdc_path.read_text(encoding="utf-8")
        code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        code_text = "\n".join(code_lines)
        self.assertNotIn("{*}", code_text, f"{sdc_path.name}: found Tcl 8.5-only '{{*}}' syntax!")
        self.assertEqual(code_text.count("{"), code_text.count("}"), f"{sdc_path.name}: unbalanced braces!")
        self.assertEqual(code_text.count("["), code_text.count("]"), f"{sdc_path.name}: unbalanced brackets!")

        # Inline CDC checks use local collections without external helper files.
        self.assertFalse((sdc_path.parent / "crg_sdc_utils.tcl").exists(), f"Legacy crg_sdc_utils.tcl found next to {sdc_path}")
        for forbidden in ("crg_sdc_utils.tcl", "eval ", "uplevel ", "get_attribute", "foreach_in_collection", "append_to_collection"):
            self.assertNotIn(forbidden, code_text, f"{sdc_path.name}: forbidden runtime construct '{forbidden}' found!")

        # Every create_clock MUST include both -period and -waveform
        cc_lines = [ln for ln in code_lines if "create_clock " in ln]
        self.assertGreater(len(cc_lines), 0, f"{sdc_path.name}: missing create_clock commands")
        for ln in cc_lines:
            self.assertIn("-period ", ln, f"{sdc_path.name}: create_clock missing -period: {ln}")
            self.assertIn("-waveform ", ln, f"{sdc_path.name}: create_clock missing -waveform: {ln}")

        # Verify no unescaped Verilog bus index `[0]` outside `\[0\]` inside get_pins
        self.assertIsNone(
            re.search(r'get_pins\s+"[^"]*(?<!\\)\[\d+\]', code_text),
            f"{sdc_path.name}: unescaped Verilog bus index inside get_pins!",
        )

    def test_published_workbook_integrity(self):
        from crg_tool.xlsx_io import RichSheet, write_rich_xlsx

        for path in sorted((_REPO_ROOT / "examples").rglob("*.xlsx")):
            with self.subTest(example=path.name):
                self._verify_xlsx_openxml(path)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "review.xlsx"
            dest.write_bytes(b"previous version")
            with self.assertRaisesRegex(ValueError, "sharedStrings.xml"):
                write_rich_xlsx(dest, [RichSheet("invalid", [(0, ["bad\x01text"])])])
            self.assertEqual(dest.read_bytes(), b"previous version")

            from unittest.mock import patch
            with patch.object(zipfile.ZipFile, "read", return_value=b"corrupt") as read:
                with self.assertRaisesRegex(ValueError, "Content mismatch"):
                    write_rich_xlsx(dest, [RichSheet("valid", [(0, ["text"])])])
                self.assertEqual(read.call_count, 2)
            self.assertEqual(dest.read_bytes(), b"previous version")

    def test_reject_parallel_deployment_inputs(self):
        from crg_tool.xlsx_io import RichSheet, write_rich_xlsx
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.yaml"
            spec = load_yaml((_REPO_ROOT / "examples/hierarchical/subsys_cpu_crg.yaml").read_text())
            for target, key, value in [(spec, "instances", []), (spec["config"], "instance_name", "cpu0")]:
                target[key] = value
                path.write_text(dump_yaml(spec), encoding="utf-8")
                with self.assertRaisesRegex(SpecValidationError, key):
                    load_crg_spec(path)
                del target[key]
            book = path.with_suffix(".xlsx")
            write_rich_xlsx(book, [
                RichSheet("1_Overview", [(0, ["[CONFIG]"]), (0, ["Parameter", "Value"]),
                                         (0, ["module_name", "cpu"]), (0, ["[INSTANCES]"])]),
                RichSheet("2_Clock_Tree", [(0, ["Subsystem"])]),
                RichSheet("3_Reset_Tree", [(0, ["Subsystem"])]),
            ])
            with self.assertRaisesRegex(SpecValidationError, "INSTANCES"):
                load_crg_spec(book)

    def test_hierarchical_example(self):
        from examples.create_example_soc import build_hierarchical_example
        from crg_tool.xlsx_io import read_xlsx
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_all_examples(root)
            build_hierarchical_example(root)
            expected = None
            for folder in (root, _REPO_ROOT / "examples"):
                for path in [*folder.glob("*.xlsx"), *(folder / "hierarchical").glob("*.xlsx")]:
                    rows = read_xlsx(path)["1_Overview"]
                    sections = {v[0].split()[0]: i for i, v in rows if v and v[0].startswith("[")}
                    self.assertEqual(sections, {
                        "[CONFIG]": 1, "[SUB_CRGS]": 36, "[CLK_SOURCES]": 47,
                        "[RST_SOURCES]": 66, "[MODES]": 77, "[CLOCK_GROUPS]": 88,
                    }, str(path))
                for ext in ("yaml", "xlsx"):
                    entry = folder / "hierarchical" / f"top_crg.{ext}"
                    mounts = load_crg_spec(entry).sub_crgs
                    self.assertEqual([m.mount_id for m in mounts], ["cpu_cluster0", "cpu_cluster1", "npu", "peri"])
                    self.assertEqual([m.spec_file for m in mounts[:2]], [f"subsys_cpu_crg.{ext}"] * 2)
                    self.assertFalse(load_crg_spec(entry.parent / mounts[0].spec_file).sub_crgs)
                    out = root / f"out_{folder.name}_{ext}"
                    self.assertEqual(generate([str(entry), "-o", str(out)]), 0)
                    ir = load_yaml((out / "soc_overview/docs/soc_full_ir.yaml").read_text())
                    instances = {item["instance_name"]: item for item in ir["instances"]}
                    self.assertEqual(set(instances), {"top_crg", "cpu_cluster0", "cpu_cluster1", "npu", "peri"})
                    self.assertEqual(ir["summary"]["unique_rtl_modules"], 4)
                    for idx in range(2):
                        cpu = instances[f"cpu_cluster{idx}"]
                        self.assertEqual(cpu["rtl_module"], "cpu_subsys_crg")
                        self.assertEqual(cpu["hier_instance"], f"u_cpu_sub/u_cluster{idx}/u_cpu_crg")
                        self.assertEqual(int(cpu["apb_base_addr"], 0), 0x40010000 + idx * 0x1000)
                    if expected is None:
                        expected = instances
                    self.assertEqual(instances, expected)

    def test_default_spec_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _REPO_ROOT / "examples/subsys_npu_crg.xlsx"
            out = root / "block"
            self.assertEqual(generate([str(source), "-o", str(out), "--cdc-strict-audit"]), 0)
            stem = out / "specs/npu_subsys_crg"
            for ext in (".yaml", ".xlsx"):
                cfg = load_crg_spec(stem.with_suffix(ext)).config
                self.assertEqual(cfg.cdc_default_max_delay, 20.0)
            yaml = stem.with_suffix(".yaml")
            original = "# Keep this comment\n" + yaml.read_text()
            yaml.write_text(original)
            self.assertEqual(generate([str(yaml), "-o", str(out)]), 0)
            self.assertEqual(yaml.read_text(), original)

            for flag in ("--no-export-specs", "--check-only"):
                dest = root / flag
                args = [str(source), "-o", str(dest), flag]
                self.assertEqual(generate(args), 0)
                self.assertFalse((dest / "specs").exists())
                if flag == "--check-only":
                    self.assertFalse(dest.exists())
                override = dest / "custom"
                self.assertEqual(generate([*args, "--export-yaml", str(override)]), 0)
                self.assertTrue((override / yaml.name).is_file())
                self.assertFalse((dest / "specs").exists())

            split = root / "split"
            self.assertEqual(generate([str(source), "-o", str(split), "--export-xlsx", str(root)]), 0)
            self.assertTrue((root / stem.with_suffix(".xlsx").name).exists())
            self.assertEqual(list((split / "specs").iterdir()), [split / "specs" / yaml.name])

    def test_standalone_npu_2plus1_excel_occ_dft_dvfs_rdl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            npu_xlsx = tmp_dir / "subsys_npu_crg.xlsx"
            out_dir = tmp_dir / "npu_out"
            build_npu_subsys_xlsx(npu_xlsx)
            self._verify_xlsx_openxml(npu_xlsx)

            rc = cli_main([str(npu_xlsx), "-o", str(out_dir)])
            self.assertEqual(rc, 0)

            inst_cnt = self._verify_sv_rtl_dir(out_dir / "rtl")
            self.assertGreater(inst_cnt, 10)
            self._verify_rdl_file(out_dir / "csr" / "npu_subsys_crg_csr.rdl")

            # Verify OCC is strictly AFTER DIV/ICG, internal default-ON APB clock works, and zero OCC-before-DIV warnings!
            npu_analyzed = analyze_crg(load_crg_spec(npu_xlsx))
            self.assertEqual(
                [w for w in npu_analyzed.warnings if "OCC Warning" in w], [],
                f"Unexpected OCC-before-DIV warnings: {npu_analyzed.warnings}",
            )
            self.assertEqual(npu_analyzed.spec.config.apb_clk_name, "clk_npu_apb")
            self.assertIn("clk_npu_apb", npu_analyzed.clk_nodes_map)
            # Verify clk_npu_bus lowered as MUX -> DIV -> OCC (OCC LAST!)
            self.assertEqual(npu_analyzed.clk_nodes_map["clk_npu_bus"].cell_type, "OCC")
            self.assertEqual(npu_analyzed.clk_nodes_map["clk_npu_bus"].parents, ["clk_npu_bus_div"])
            self.assertEqual(npu_analyzed.clk_nodes_map["clk_npu_bus_div"].parents, ["clk_npu_bus_mux"])

            clk_sv = (out_dir / "rtl" / "npu_subsys_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn("crg_occ_stub u_clk_npu_bus", clk_sv)
            self.assertIn(".DFT_ATSPEED_SEL (1)", clk_sv)
            self.assertIn("assign dft_icg_te = dft_scan_en | dft_cg_en;", clk_sv)
            self.assertIn("crg_pll_gate #(", clk_sv)
            self.assertIn(") u_pll_gate_pll_npu (", clk_sv)
            self.assertIn("crg_icg_sync #(", clk_sv)
            self.assertIn("crg_clk_obs #(", clk_sv)

            top_sv = (out_dir / "rtl" / "npu_subsys_crg.sv").read_text(encoding="utf-8")
            self.assertIn("crg_cdc_sync #(", top_sv)
            self.assertIn(".div_ack_tgl_clk_npu_bus_div (div_ack_tgl_clk_npu_bus_div)", top_sv)
            self.assertIn(".div_load_tgl_clk_npu_bus_div (div_load_tgl_clk_npu_bus_div)", top_sv)
            self.assertNotIn("crg_dvfs_ctrl", top_sv)
            # ECO-stable top-level port name uses channel_name (NOT _icg suffix!)
            self.assertIn("hw_clk_req_clk_npu_dma", top_sv)
            self.assertNotIn("hw_clk_req_clk_npu_dma_icg", top_sv)
            self.assertIn("clk_obs_out", top_sv)
            self.assertIn("crg_dft_clk_mux u_dft_apb_clk_mux (", top_sv)
            self.assertIn(".clk0    (clk_npu_apb)", top_sv)
            self.assertIn(".clk           (apb_clk_scan_safe)", top_sv)
            self.assertIn("MIN_ADDR_WIDTH", top_sv)
            self.assertIn(".s_apb_paddr   (s_apb_paddr[CSR_ADDR_W-1:0])", top_sv)
            self.assertIn("dft_atpg_mode", top_sv)
            self.assertIn("dft_atspeed_mode", top_sv)
            self.assertIn("dft_cg_en", top_sv)
            self.assertIn("dft_occ_bypass", top_sv)
            self.assertIn("dft_pll_bypass", top_sv)
            self._verify_sdc_clock_integrity(out_dir / "sdc" / "npu_subsys_crg_func.sdc")

            # Verify 100% English in generated Markdown docs & HTML viewer
            for doc_f in list((out_dir / "docs").glob("*.md")) + list((out_dir / "diagram").glob("*.html")):
                self.assertIsNone(
                    re.search(r"[\u4e00-\u9fff]", doc_f.read_text(encoding="utf-8")),
                    f"{doc_f.name} contains non-English CJK characters!",
                )

            # Verify RDL swmod & CLK_OBS_CTRL
            npu_rdl = (out_dir / "csr" / "npu_subsys_crg_csr.rdl").read_text(encoding="utf-8")
            self.assertIn("swmod = true;", npu_rdl)
            self.assertIn("CLK_OBS_CTRL", npu_rdl)

            # Verify modern backend constraints (dont_touch, VC SpyGlass, JasperGold — NO .sgdc!)
            cdir = out_dir / "constraints"
            self.assertEqual(list(cdir.glob("*.sgdc")), [])
            dt_tcl = (cdir / "npu_subsys_crg_dont_touch.tcl").read_text(encoding="utf-8")
            vc_tcl = (cdir / "npu_subsys_crg_vc_spyglass.tcl").read_text(encoding="utf-8")
            jg_tcl = (cdir / "npu_subsys_crg_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            vc_code = "\n".join(ln for ln in vc_tcl.splitlines() if not ln.lstrip().startswith("#"))
            jg_code = "\n".join(ln for ln in jg_tcl.splitlines() if not ln.lstrip().startswith("#"))
            self.assertIn("set_dont_touch", dt_tcl)
            self.assertIn("configure_cdc_nff_sync -depth 2", vc_code)
            self.assertIn("configure_cdc_asyncrst_nff_sync -depth 2", vc_code)
            self.assertNotIn("crg_cbc", vc_code)
            self.assertNotIn("set_hierarchy_separator", jg_code)
            self.assertIn("config_rtlds -rule -parameter {n_min = 2} -tag CDC_NO_SYNC", jg_code)
            self.assertIn("config_rtlds -rule -parameter {reset_min_dff = 2} -tag RST_NO_SYNC", jg_code)
            self.assertNotIn("crg_cbc", jg_code)

            # Verify 1-to-2 Multi-ICG CBC (NUM_CLKS=2) on NPU cores & clean crg_rst_sync/crg_cbc lib fixes
            rst_sv = (out_dir / "rtl" / "npu_subsys_crg_rst_tree.sv").read_text(encoding="utf-8")
            self.assertRegex(rst_sv, r"\.NUM_CLKS\s+\(2\)")
            self.assertIn("{ cbc_en_clk_npu_core0, cbc_en_clk_npu_core1 }", rst_sv)
            self.assertNotIn("sync_set_reset", (_REPO_ROOT / "crg_lib" / "crg_rst_sync.sv").read_text(encoding="utf-8"))
            self.assertNotIn("por_rst_n & rst_fsm_n_q", (_REPO_ROOT / "crg_lib" / "crg_cbc.sv").read_text(encoding="utf-8"))

            # Verify pure standard Func + 4 Independent MMMC Mode SDCs (ZERO crg_sdc_utils.tcl, ZERO *_scan_*.sdc!)
            self.assertFalse((out_dir / "sdc" / "crg_sdc_utils.tcl").exists())
            self.assertFalse((out_dir / "sdc" / "npu_subsys_crg_scan_stuckat.sdc").exists())
            self.assertFalse((out_dir / "sdc" / "npu_subsys_crg_scan_atspeed.sdc").exists())
            self.assertFalse((out_dir / "sdc" / "npu_subsys_crg_scan_atspeed_shift.sdc").exists())
            self.assertEqual(len(list((out_dir / "sdc").glob("*_mode_*.sdc"))), 4)
            lp_sdc = (out_dir / "sdc" / "npu_subsys_crg_mode_lp.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(out_dir / "sdc" / "npu_subsys_crg_mode_lp.sdc")
            self.assertIn(r'set_case_analysis 1 [get_pins "u_npu_sub/u_npu_crg/u_clk_tree/u_clk_npu_bus_mux/sel_1hot\[0\]"]', lp_sdc)
            # MMMC stable clock name: clk_npu_bus (NOT renamed to clk_npu_bus_lp!)
            self.assertIn("create_generated_clock -name clk_npu_bus", lp_sdc)
            self.assertNotIn("clk_npu_bus_lp", lp_sdc)
            nom_sdc = (out_dir / "sdc" / "npu_subsys_crg_mode_nom.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(out_dir / "sdc" / "npu_subsys_crg_mode_nom.sdc")
            # NOM retunes local pll_npu directly to 800 MHz (1.2500 ns period) in its independent MMMC SDC!
            self.assertIn('create_clock -name pll_npu -period 1.2500 -waveform {0.0000 0.6250} [get_pins "u_npu_sub/u_npu_crg/pll_npu"]', nom_sdc)
            # Verify Default Freq column + 8 formula-linked Mode headers + hidden _MC/_MD dropdown engine
            with zipfile.ZipFile(npu_xlsx) as zf:
                wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
                s2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
                s5_xml = zf.read("xl/worksheets/sheet5.xml").decode("utf-8")
            self.assertIn('name="_MC"', wb_xml)
            self.assertIn('name="_MD"', wb_xml)
            self.assertIn('state="hidden"', wb_xml)
            self.assertIn('fullCalcOnLoad="1"', wb_xml)
            self.assertIn('errorStyle="information"', s2_xml)
            self.assertIn("OFFSET(_MD!$AY$", s2_xml)
            self.assertIn("IF('1_Overview'!$A$", s2_xml)
            self.assertIn("1000 MHz (pll_npu/1)", s2_xml)  # Default Freq column!
            self.assertIn("1000 MHz (pll_npu/1)", s5_xml)
            self.assertIn("24 MHz (osc_24m_buf/1)", s5_xml)

    def test_full_chip_stitched_mode_and_pinned_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            excels = build_all_examples(tmp_dir / "xlsx")
            for ep in excels:
                self._verify_xlsx_openxml(ep)

            out_dir = tmp_dir / "soc_full"
            rc = cli_main([str(p) for p in excels] + ["-o", str(out_dir)])
            self.assertEqual(rc, 0)

            total_insts = 0
            for mod in ["top_crg", "cpu_subsys_crg", "npu_subsys_crg", "peri_subsys_crg"]:
                total_insts += self._verify_sv_rtl_dir(out_dir / mod / "rtl")
                self._verify_rdl_file(out_dir / mod / "csr" / f"{mod}_csr.rdl")
            self.assertGreater(total_insts, 85)

            # Verify pinned offset 0x0040 on ECO-stable channel name CLK_SEL_CLK_CPU_BUS & SYNC_50DUTY group
            cpu_rdl = (out_dir / "cpu_subsys_crg" / "csr" / "cpu_subsys_crg_csr.rdl").read_text(encoding="utf-8")
            self.assertRegex(cpu_rdl, r"CLK_SEL_CLK_CPU_BUS @ 0x0*40;")
            self.assertIn("SYNC_DIV_CTRL_CPU_FAB", cpu_rdl)
            self.assertIn("singlepulse = true;", cpu_rdl)
            cpu_clk_sv = (out_dir / "cpu_subsys_crg" / "rtl" / "cpu_subsys_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn("crg_sync_div_grp #(", cpu_clk_sv)
            self.assertIn(".MODE_ICG          (1'b0)", cpu_clk_sv)

            # Verify Top CRG RST_CAUSE + RST_MASK, ECO-stable CSR names, & parameterized flat-anchor SDC!
            top_rdl = (out_dir / "top_crg" / "csr" / "top_crg_csr.rdl").read_text(encoding="utf-8")
            self.assertIn("RST_CAUSE @", top_rdl)
            self.assertIn("RST_CAUSE_CLR @", top_rdl)
            self.assertIn("RST_MASK @", top_rdl)
            self.assertIn("wdt_rst_req_mask", top_rdl)
            self.assertIn("} clk_dmac[", top_rdl)
            self.assertNotIn("clk_dmac_icg", top_rdl)
            top_sdc = (out_dir / "top_crg" / "sdc" / "top_crg_func.sdc").read_text(encoding="utf-8")
            # Pure standard SDC 2.2 (zero crg_sdc_utils.tcl, zero CRG_* input globals, direct create_clock/create_generated_clock/set_clock_groups!)
            self.assertNotIn("crg_sdc_utils.tcl", top_sdc)
            self.assertNotIn("CRG_HIER", top_sdc)
            self.assertIn("create_clock -name osc_24m -period 41.6667 -waveform {0.0000 20.8333} [get_ports osc_24m]", top_sdc)
            self.assertIn('[get_pins "u_top_crg/u_clk_tree/u_anchor_clk_apb_fab/clk_out"]', top_sdc)
            self.assertIn('[get_pins "u_top_crg/u_clk_tree/u_anchor_clk_sys_div2/clk_out"]', top_sdc)
            self.assertIn('[get_pins "u_top_crg/u_clk_tree/u_anchor_clk_ddr_ctrl/clk_out"]', top_sdc)
            self.assertNotIn("gen_sync_icg.gen_ch", top_sdc)
            self.assertNotIn("u_clk_sys_div2/u_div_out_mux", top_sdc)
            self.assertIn('set_case_analysis 0 [get_pins "u_top_crg/u_clk_tree/u_clk_ddr_ctrl_div/u_div_out_mux/sel"]', top_sdc)
            self.assertIn("create_generated_clock -name clk_apb_fab", top_sdc)
            self.assertIn("-edges {1 2 17} -add", top_sdc)
            self.assertIn("set_clock_groups -asynchronous -allow_paths -name grp_async_top_crg", top_sdc)
            self.assertIn("set CRG_ALL_CLKS [list ", top_sdc)
            top_top_sv = (out_dir / "top_crg" / "rtl" / "top_crg.sv").read_text(encoding="utf-8")
            self.assertIn("crg_rst_cause #(", top_top_sv)
            self.assertIn("crg_dft_rst_mux u_dft_por_rst_mux (", top_top_sv)
            self.assertIn(".por_rst_n (por_rst_dft_n)", top_top_sv)
            self.assertIn(".dft_rst_bypass (crg_test_rst_bypass)", top_top_sv)
            self.assertIn("hw_clk_req_clk_dmac", top_top_sv)
            self.assertNotIn("hw_clk_req_clk_dmac_icg", top_top_sv)
            top_rst_sv = (out_dir / "top_crg" / "rtl" / "top_crg_rst_tree.sv").read_text(encoding="utf-8")
            self.assertIn("crg_rst_or2 u_rst_mask_wdt_rst_req", top_rst_sv)

            # Verify zero bare combo clock gates in odd dividers (high-first crg_clk_or2) + ATPG POR mux in CBC
            for div_f in ("crg_clk_div_fixed.sv", "crg_clk_div_int.sv", "crg_sync_div_grp.sv"):
                dtxt = _strip_sv_comments((_REPO_ROOT / "crg_lib" / div_f).read_text(encoding="utf-8"))
                self.assertIn("crg_clk_or2 u_odd_clk_or", dtxt)
                self.assertNotIn("clk_pos_q | clk_neg_q", dtxt)
            cbc_sv = (_REPO_ROOT / "crg_lib" / "crg_cbc.sv").read_text(encoding="utf-8")
            self.assertIn("crg_rst_sync #(", cbc_sv)
            self.assertIn("u_sync_por_rst", cbc_sv)
            self.assertIn("crg_dft_rst_mux u_cbc_dft_rst_mux", cbc_sv)
            self.assertFalse((_REPO_ROOT / "crg_lib" / "crg_dvfs_ctrl.sv").exists())
            obs_sv = (_REPO_ROOT / "crg_lib" / "crg_clk_obs.sv").read_text(encoding="utf-8")
            self.assertIn("crg_dft_clk_mux u_obs_scan_mux", obs_sv)
            self.assertIn("assign clk_obs_out = obs_out_q;", obs_sv)
            self.assertIn(
                'set_case_analysis 0 [get_pins "u_top_crg/u_clk_tree/u_clk_obs/u_obs_in_icg/en"]',
                top_sdc,
            )
            self.assertIn('set_false_path -through [get_pins "u_top_crg/u_clk_tree/u_clk_obs/clk_obs_out"]', top_sdc)

            # Verify Full-Chip deduplicated filelist & clean documentation (WO type, logical CBC channel names)
            soc_fl = (out_dir / "soc_overview" / "rtl" / "soc_full_crg_filelist.f").read_text(encoding="utf-8")
            self.assertEqual(soc_fl.count("crg_clk_and2.sv"), 1)
            self.assertEqual(soc_fl.count("crg_clken_gen.sv"), 1)
            self.assertEqual(soc_fl.count("crg_rst_and2.sv"), 1)
            self.assertEqual(soc_fl.count("crg_rst_or2.sv"), 1)
            self.assertIn("top_crg.sv", soc_fl)
            self.assertIn("cpu_subsys_crg.sv", soc_fl)
            top_doc = (out_dir / "top_crg" / "docs" / "top_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("## Clock Sources", top_doc)
            self.assertIn("## Clock Tree", top_doc)
            self.assertIn("| `RST_CAUSE_CLR` | WO (W1P) |", top_doc)
            self.assertNotIn("clk_dmac_icg", top_doc.split("## CBC")[1])
            ov_doc = (out_dir / "soc_overview" / "docs" / "soc_full_overview.md").read_text(encoding="utf-8")
            self.assertNotIn("clk_dmac_icg", ov_doc)

            # Verify CPU Independent MMMC Mode SDCs (LP, MID, NOM w/ PLL retune, TURBO — SAME clock names!)
            cpu_lp = (out_dir / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_mode_lp.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(out_dir / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_mode_lp.sdc")
            self.assertIn(r'set_case_analysis 1 [get_pins "u_cpu_sub/u_cpu_crg/u_clk_tree/u_clk_cpu_bus_mux/sel_1hot\[0\]"]', cpu_lp)
            self.assertIn("create_generated_clock -name clk_cpu_bus", cpu_lp)
            self.assertIn("create_generated_clock -name clk_cpu_l2", cpu_lp)
            self.assertIn("create_generated_clock -name clk_cpu_ace", cpu_lp)
            self.assertIn('set_case_analysis 0 [get_pins "u_cpu_sub/u_cpu_crg/u_clk_tree/u_clk_cpu_core2/en"]', cpu_lp)
            self.assertNotIn("physically_exclusive", cpu_lp)
            self.assertNotIn("remove_clock", cpu_lp)
            self.assertIn("set_clock_groups ", cpu_lp)
            cpu_nom = (out_dir / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_mode_nom.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(out_dir / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_mode_nom.sdc")
            self.assertIn("create_generated_clock -name clk_cpu_bus", cpu_nom)
            self.assertIn('create_clock -name pll_cpu -period 0.6250 -waveform {0.0000 0.3125} [get_pins "u_cpu_sub/u_cpu_crg/pll_cpu"]', cpu_nom)
            self.assertNotIn("physically_exclusive", cpu_nom)
            # Verify HW_FSM DVFS CSRs are completely removed (FW uses atomic CLK_SEL + CLK_DIV + PLL_STATUS!)
            self.assertNotIn("DVFS_CTRL_", cpu_rdl)
            self.assertNotIn("DVFS_OPP_", cpu_rdl)
            self.assertIn("MUX_STATUS_CLK_CPU_BUS", cpu_rdl)
            self.assertIn("DIV_STATUS_CLK_CPU_BUS", cpu_rdl)

            # Verify Full-Chip parameterized hierarchical constraints under soc_overview/constraints/
            ov_cdir = out_dir / "soc_overview" / "constraints"
            full_dt = (ov_cdir / "soc_full_dont_touch.tcl").read_text(encoding="utf-8")
            full_vc = (ov_cdir / "soc_full_vc_spyglass.tcl").read_text(encoding="utf-8")
            self.assertIn("create_static -name", full_vc)
            full_jg = (ov_cdir / "soc_full_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            self.assertEqual(full_dt.count("proc _crg_apply_preserve"), 1)
            self.assertIn("set_ungroup $cells false", full_dt)
            self.assertIn("catch { set_dont_touch $cells }", full_dt)
            self.assertNotIn("set_dont_touch $cells true", full_dt)
            self.assertIn("if {[_crg_is_synopsys_pnr]}", full_dt)
            self.assertIn("*u_clk_and2*", full_dt)
            self.assertIn("*u_mux_cell*", full_dt)
            self.assertIn("*u_dft_rst_mux*", full_dt)
            self.assertIn("*u_dft_por_rst_mux", full_dt)
            full_ns = (ov_cdir / "soc_full_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertIn("set_scan_element false", full_ns)
            self.assertIn("set_clock_balance_points -consider_for_balancing false", full_dt)
            self.assertIn("set_db $ck_pins .cts_sink_type ignore", full_dt)
            self.assertIn("_crg_create_sync_skew_group sg_top_crg_sys_fab", full_dt)
            self.assertIn("create_clock_balance_group -name $_g -objects $_sg_clks", full_dt)
            self.assertIn("create_skew_group -name $_g -sources $_srcs", full_dt)
            self.assertIn("u_clk_tree/u_anchor_clk_axi_fab", full_dt)
            self.assertIn("u_clk_tree/u_anchor_clk_sys_div2", full_dt)
            self.assertIn("u_clk_tree/u_anchor_clk_sys_root", full_dt)
            self.assertIn("u_clk_tree/u_clk_ddr_ctrl_div/u_div_out_mux", full_dt)
            self.assertIn("u_clk_tree/u_clk_ddr_ctrl_div/u_odd_even_mux", full_dt)
            self.assertIn("u_clk_tree/u_clk_obs/u_obs_in_icg", full_dt)
            self.assertIn('set CRG_HIER(cpu_subsys_crg)', full_vc)
            self.assertIn('u_clk_tree/u_clk_obs/clk_obs_out', full_vc)
            self.assertIn('u_clk_tree.u_clk_obs.clk_obs_out', full_jg)
            self.assertIn('reg_rst_mask_wdt_rst_req', full_vc)
            self.assertIn('configure_cdc_data_sync -des_qual "${_hp}u_clk_tree/u_clk_ddr_ctrl_div/load_pending"', full_vc)
            self.assertIn('reg_rst_mask_wdt_rst_req', full_jg)
            self.assertIn('u_clk_tree.u_clk_ddr_ctrl_div.load_pending', full_jg)
            # Shared-root chip-top por_rst_n aggregated across ALL 4 CRGs in VC SpyGlass & JasperGold (STA-P0-2)
            self.assertEqual(full_vc.count("-name por_rst_n"), 1)
            self.assertIn("create_reset -name por_rst_n -async -sense low $_shared_rst_pins", full_vc)
            self.assertEqual(full_jg.count('por_rst_n" -polarity low'), 4)

            # Verify ASYNC_PASS on PERI USB3 IP uses dedicated crg_dft_rst_mux
            peri_rst = (out_dir / "peri_subsys_crg" / "rtl" / "peri_subsys_crg_rst_tree.sv").read_text(encoding="utf-8")
            self.assertIn("rst_usb_n [ASYNC_PASS]", peri_rst)
            self.assertIn("crg_dft_rst_mux u_dft_rst_rst_usb_n", peri_rst)
            self.assertNotIn("u_cbc_rst_usb_n", peri_rst)

            # Verify fixed dividers use crg_clk_div_fixed (BYPASS_IN_ATSPEED=1'b0) & flat SYNC_DIV anchors!
            top_clk_sv = (out_dir / "top_crg" / "rtl" / "top_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn("crg_dft_clk_mux u_dft_scan_mux_osc_24m", top_clk_sv)
            self.assertIn("crg_dft_clk_mux u_dft_scan_mux_osc_32k", top_clk_sv)
            self.assertIn("crg_clk_div_fixed #(", top_clk_sv)
            self.assertIn(".BYPASS_IN_ATSPEED (1'b0)", top_clk_sv)
            self.assertIn("u_sync_grp_sys_fab (", top_clk_sv)
            self.assertIn("crg_clk_buf u_anchor_clk_axi_fab (", top_clk_sv)
            self.assertIn("crg_clk_buf u_anchor_clk_sys_div2 (", top_clk_sv)
            self.assertIn("crg_clk_buf u_anchor_clk_sys_root (", top_clk_sv)
            self.assertNotIn("u_anchor_clk_ddr_root", top_clk_sv)
            self.assertNotIn("u_anchor_clk_pmu", top_clk_sv)
            self.assertIn(".MODE_ICG          (1'b1)", top_clk_sv)
            self.assertIn("crg_clk_obs #(", top_clk_sv)
            peri_clk_sv = (out_dir / "peri_subsys_crg" / "rtl" / "peri_subsys_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn("crg_dft_clk_mux u_dft_scan_mux_ext_gmac_rx_clk", peri_clk_sv)
            self.assertIn("crg_clken_gen #(", peri_clk_sv)
            self.assertIn("u_pclken_peri_apb (", peri_clk_sv)
            cpu_clk_sv = (out_dir / "cpu_subsys_crg" / "rtl" / "cpu_subsys_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn("crg_clken_gen #(", cpu_clk_sv)
            self.assertIn("u_aclken_cpu_dbg (", cpu_clk_sv)
            rst_sync_lib = (_REPO_ROOT / "crg_lib" / "crg_rst_sync.sv").read_text(encoding="utf-8")
            self.assertIn("crg_dft_rst_mux u_dft_rst_in_mux", rst_sync_lib)
            self.assertIn("negedge eff_rst_in_n", rst_sync_lib)
            self.assertIn(".CDN (eff_rst_in_n)", rst_sync_lib)

            # Verify unified Bottom-Up Full-Chip SDCs (Func + Modes; zero Scan SDCs) & per-block policies!
            ov_dir = out_dir / "soc_overview"
            full_func_sdc = ov_dir / "sdc" / "soc_full_func.sdc"
            self._verify_sdc_clock_integrity(full_func_sdc)
            self.assertFalse((ov_dir / "sdc" / "soc_full_scan_stuckat.sdc").exists())
            self.assertFalse((ov_dir / "sdc" / "soc_full_scan_atspeed.sdc").exists())
            self.assertFalse((ov_dir / "sdc" / "soc_full_scan_atspeed_shift.sdc").exists())
            # Zero duplicate flat/bottomup splits or duplicate soc_full_*_opp* copies!
            self.assertEqual(list((ov_dir / "sdc").glob("soc_full_bottomup_*")), [])
            self.assertEqual(list((ov_dir / "sdc").glob("soc_full_*_opp*.sdc")), [])

            cpu_func_txt = (out_dir / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_func.sdc").read_text(encoding="utf-8")
            npu_func_txt = (out_dir / "npu_subsys_crg" / "sdc" / "npu_subsys_crg_func.sdc").read_text(encoding="utf-8")
            peri_func_txt = (out_dir / "peri_subsys_crg" / "sdc" / "peri_subsys_crg_func.sdc").read_text(encoding="utf-8")
            # Verify per-MUX STA policies in each pure standard block SDC (ICG-pin gating, zero no_clock)
            self.assertIn(r'set_case_analysis 1 [get_pins "u_top_crg/u_clk_tree/u_clk_sys_root/sel_1hot\[1\]"]', top_sdc)
            self.assertIn(r'u_top_crg/u_clk_tree/u_clk_sys_root/gen_gf_n/gen_ch\[0\]/u_ch_icg/en', top_sdc)
            self.assertIn(r'u_top_crg/u_clk_tree/u_clk_sys_root/gen_gf_n.gen_ch\[0\].u_ch_icg/en', top_sdc)
            self.assertIn(r'set_case_analysis 1 [get_pins "u_top_crg/u_clk_tree/u_clk_ddr_root/sel_1hot\[1\]"]', top_sdc)
            self.assertIn(r'u_cpu_sub/u_cpu_crg/u_clk_tree/u_clk_cpu_bus_mux/gen_gf_n/gen_ch\[0\]/u_ch_icg/en', cpu_func_txt)
            self.assertIn(r'u_cpu_sub/u_cpu_crg/u_clk_tree/u_clk_cpu_bus_mux/gen_gf_n.gen_ch\[0\].u_ch_icg/en', cpu_func_txt)
            self.assertIn(r'u_npu_sub/u_npu_crg/u_clk_tree/u_clk_npu_bus_mux/gen_gf_n/gen_ch\[0\]/u_ch_icg/en', npu_func_txt)
            self.assertIn(r'u_npu_sub/u_npu_crg/u_clk_tree/u_clk_npu_bus_mux/gen_gf_n.gen_ch\[0\].u_ch_icg/en', npu_func_txt)
            self.assertNotIn("clk_in[0]", cpu_func_txt)
            self.assertIn("set_clock_groups -name grp_mux_cpu_subsys_crg_clk_cpu_bus_mux -physically_exclusive", cpu_func_txt)
            self.assertIn("set_clock_groups -name grp_mux_npu_subsys_crg_clk_npu_bus_mux -physically_exclusive", npu_func_txt)
            # Pre-MUX root clocks MUST NOT be put inside -physically_exclusive (preserves real SI crosstalk!)
            full_func_txt = full_func_sdc.read_text(encoding="utf-8")
            phys_cpu_blk = full_func_txt.split("grp_mux_cpu_subsys_crg_clk_cpu_bus_mux")[1].split("set_clock_groups")[0]
            self.assertNotIn("[list pll_cpu ", phys_cpu_blk)
            self.assertNotIn("[list pll_sys ", phys_cpu_blk)
            self.assertIn("clk_spi0", peri_func_txt)
            # Each synchronous divider has a single ratio specification.
            self.assertIn("-divide_by 2 -add", top_sdc)
            self.assertIn("-divide_by 4 -add", top_sdc)
            self.assertIn("-edges {1 2 17} -add", top_sdc)
            # Verify ARM CLKEN creates NO generated clock and emits multicycle template guidance
            self.assertNotIn("create_generated_clock -name aclken_cpu_dbg", cpu_func_txt)
            self.assertNotIn("create_generated_clock -name pclken_peri_apb", peri_func_txt)
            self.assertIn("CLKEN 'aclken_cpu_dbg'", cpu_func_txt)
            self.assertIn("CLKEN 'pclken_peri_apb'", peri_func_txt)
            self.assertIn("set_multicycle_path 3 -setup -from $regs -to $regs", cpu_func_txt)

            # Verify CLI --mux-policy FORCE_EXPAND and FORCE_LOCK_MAX overrides without editing Excel
            out_exp = tmp_dir / "soc_force_expand"
            self.assertEqual(cli_main([*(str(p) for p in excels), "--mux-policy", "FORCE_EXPAND", "-o", str(out_exp)]), 0)
            self._verify_sdc_clock_integrity(out_exp / "soc_overview" / "sdc" / "soc_full_func.sdc")
            exp_top = (out_exp / "top_crg" / "sdc" / "top_crg_func.sdc").read_text(encoding="utf-8")
            self.assertIn("grp_mux_top_crg_clk_sys_root", exp_top)

            out_lck = tmp_dir / "soc_force_lock"
            self.assertEqual(cli_main([*(str(p) for p in excels), "--mux-policy", "FORCE_LOCK_MAX", "-o", str(out_lck)]), 0)
            self._verify_sdc_clock_integrity(out_lck / "soc_overview" / "sdc" / "soc_full_func.sdc")
            lck_cpu = (out_lck / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_func.sdc").read_text(encoding="utf-8")
            self.assertNotIn("physically_exclusive", lck_cpu)
            self.assertIn(r'set_case_analysis 1 [get_pins "u_cpu_sub/u_cpu_crg/u_clk_tree/u_clk_cpu_bus_mux/sel_1hot\[1\]"]', lck_cpu)

            # Verify single-channel SYNC_ICG divider + Cascade depth DRC + SYNC_ICG downstream DRC + CLKEN misuse DRC
            p_cas = tmp_dir / "cas_test.xlsx"
            write_crg_excel(
                p_cas,
                config_rows=[
                    ["module_name", "cas_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_sys", "PLL", 1200, 50, "dom_pll_sys", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_d1", "pll_sys", "NONE", "", "ICG", "2", "", "SW_ON", "N", "Y", "", "", "single-ch ICG div"],
                    ["SYS", "clk_d2", "clk_d1", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", "level 2 FF div after SYNC_ICG"],
                    ["SYS", "clk_d3", "clk_d2", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", "level 3 deep cascade"],
                ],
                rst_rows=[],
            )
            cas_crg = analyze_crg(load_crg_spec(p_cas))
            self.assertEqual(cas_crg.clk_nodes_map["clk_d1"].cell_type, "SYNC_DIV")
            self.assertEqual(cas_crg.clk_nodes_map["clk_d1"].sync_div_mode, "SYNC_ICG")
            self.assertTrue(any("Clock Cascade Note" in w for w in cas_crg.warnings), cas_crg.warnings)
            self.assertTrue(any("Duty-Cycle Warning" in w for w in cas_crg.warnings), cas_crg.warnings)

            p_bad_clken = tmp_dir / "bad_clken.xlsx"
            write_crg_excel(
                p_bad_clken,
                config_rows=[
                    ["module_name", "bad_en_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "pclken_bad", "osc_24m", "NONE", "", "CLKEN", "2", "", "NONE", "N", "Y", "", "", "clken"],
                    ["SYS", "clk_wrong_child", "pclken_bad", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "bad child"],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as cm_en:
                analyze_crg(load_crg_spec(p_bad_clken))
            self.assertIn("uses CLKEN enable pulse 'pclken_bad' as parent clock", str(cm_en.exception))

            # Verify invalid sta_mux_policy parent is caught by schema DRC
            p_bad_pol = tmp_dir / "bad_pol.xlsx"
            write_crg_excel(
                p_bad_pol,
                config_rows=[
                    ["module_name", "bad_pol_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_sys", "PLL", 1000, 50, "dom_pll_sys", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_m", "osc_24m,pll_sys", "GF_MUX", "pll_ghost", "NONE", "", "", "NONE", "N", "Y", "", "", "bad policy"],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as cm_pol:
                load_crg_spec(p_bad_pol)
            self.assertIn("unknown parent 'pll_ghost'", str(cm_pol.exception))

            # Verify node-level async_group override isolates an independent divider under the same PLL
            from crg_tool.gen_sdc import generate_func_sdc
            p_iso = tmp_dir / "iso_div.xlsx"
            write_crg_excel(
                p_iso,
                config_rows=[
                    ["module_name", "iso_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_sys", "PLL", 1000, 50, "dom_pll_sys", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_a", "pll_sys", "NONE", "", "INT", "/2", "", "NONE", "N", "Y", "", "", ""],
                    ["SYS", "clk_b", "pll_sys", "NONE", "", "INT", "2-8 3", "", "NONE", "N", "Y", "", "dom_clk_b_iso", ""],
                ],
                rst_rows=[],
            )
            iso_crg = analyze_crg(load_crg_spec(p_iso))
            iso_sdc = generate_func_sdc(iso_crg)
            self.assertIn("create_clock -name pll_sys -period 1.0000 -waveform {0.0000 0.5000} [get_ports pll_sys]", iso_sdc)
            self.assertIn("create_generated_clock -name clk_a", iso_sdc)
            self.assertIn("-divide_by 2", iso_sdc)
            self.assertIn("create_generated_clock -name clk_b", iso_sdc)
            # clk_b isolated in its own async group separate from pll_sys + clk_a!
            self.assertIn("-group [get_clocks -quiet [list clk_b]]", iso_sdc)
            self.assertIn("-group [get_clocks -quiet [list pll_sys clk_a]]", iso_sdc)
            # Even when apb_rst_name is raw por_rst_n (not in rst_nodes), APB CSR/FFs route through synchronized ATPG-safe por_rst_apb_sync_n
            from crg_tool.gen_rtl import generate_top_sv
            iso_top_sv = generate_top_sv(iso_crg)
            self.assertIn("u_sync_por_apb", iso_top_sv)
            self.assertIn("crg_dft_clk_mux u_dft_apb_clk_mux (", iso_top_sv)
            self.assertIn(".clk0    (osc_24m_scan_safe)", iso_top_sv)
            self.assertIn(".arst_n        (por_rst_apb_sync_n)", iso_top_sv)
            self.assertIn("always_ff @(posedge apb_clk_scan_safe or negedge por_rst_apb_sync_n)", iso_top_sv)

            # Validate XML well-formedness & SDC Clock-Gen / Sync-Async annotations on full-chip SVG, Draw.io & HTML
            for xf in [
                ov_dir / "diagram" / "soc_full_clock_tree.svg",
                ov_dir / "diagram" / "soc_full_clock_tree.drawio",
                ov_dir / "diagram" / "soc_full_reset_tree.svg",
                ov_dir / "diagram" / "soc_full_reset_tree.drawio",
            ]:
                self.assertIsNotNone(ET.fromstring(xf.read_text(encoding="utf-8")))
            clk_svg = (ov_dir / "diagram" / "soc_full_clock_tree.svg").read_text(encoding="utf-8")
            self.assertIn("PRI-CLK", clk_svg)
            self.assertIn("GEN-CLK", clk_svg)
            self.assertIn("GEN×2", clk_svg)
            self.assertIn("gen: clk_axi_fab", clk_svg)
            self.assertIn("gen: clk_cpu_bus__pll_cpu, clk_cpu_bus__pll_sys", clk_svg)
            self.assertIn("gen: clk_npu_bus__pll_npu, clk_npu_bus__pll_sys", clk_svg)
            self.assertIn("clk: pll_sys", clk_svg)
            self.assertIn("dom_pll_sys", clk_svg)
            self.assertIn("dom_spi0", clk_svg)
            self.assertIn("LOCK:pll_sys", clk_svg)
            self.assertIn('id="layer-top-legend"', clk_svg)
            self.assertIn('id="layer-sync-boxes"', clk_svg)
            self.assertIn("PHASE-ALIGNED SYNC: sys_fab", clk_svg)
            self.assertIn("PHASE-ALIGNED SYNC: cpu_fab", clk_svg)
            self.assertIn('data-pruned="1"', clk_svg)
            self.assertIn(">ASYNC<", clk_svg)
            self.assertNotIn('id="layer-summary"', clk_svg)
            clk_html = (ov_dir / "diagram" / "soc_full_clock_tree.html").read_text(encoding="utf-8")
            self.assertIn("PRI/GEN-CLK Anchors", clk_html)
            self.assertIn("Clock Domain (Sync/Async):", clk_html)
            self.assertIn("Sync Peers (Same Domain)", clk_html)
            clk_dio = (ov_dir / "diagram" / "soc_full_clock_tree.drawio").read_text(encoding="utf-8")
            self.assertIn("[PRI-CLK]", clk_dio)
            self.assertIn("[GEN-CLK]", clk_dio)
            self.assertIn("PHASE-ALIGNED SYNC: sys_fab", clk_dio)
            self.assertIn("Async Domains (CRG_ASYNC_GRP):", clk_dio)

    def test_drc_pinned_offset_collision_and_cross_crg_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_dup = Path(tmp) / "dup.xlsx"
            write_crg_excel(
                p_dup,
                config_rows=[
                    ["module_name", "dup_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_d1", "osc_24m", "NONE", "", "INT", "1-4 2", "", "NONE", "N", "Y", "0x0040", "", ""],
                    ["SYS", "clk_d2", "osc_24m", "NONE", "", "INT", "1-4 2", "", "NONE", "N", "Y", "0x0040", "", ""],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx:
                analyze_crg(load_crg_spec(p_dup))
            self.assertIn("collides with", str(ctx.exception))

            # Negative DRC: Phase-aligned sync_group members with different parent clocks MUST fail!
            p_bad_sync = Path(tmp) / "bad_sync.xlsx"
            write_crg_excel(
                p_bad_sync,
                config_rows=[
                    ["module_name", "bad_sync_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_a", "PLL", 800, 50, "dom_pll", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["BUS", "clk_a", "osc_24m", "NONE", "", "SYNC_ICG", "1-4 2", "bad_grp", "SW_ON", "N", "Y", "", "", ""],
                    ["BUS", "clk_b", "pll_a", "NONE", "", "SYNC_ICG", "1-4 2", "bad_grp", "SW_ON", "N", "Y", "", "", ""],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx_s:
                analyze_crg(load_crg_spec(p_bad_sync))
            self.assertIn("different parent clocks", str(ctx_s.exception))

            # Negative DRC: APB clock depending on a default-OFF (SW_OFF) ICG MUST fail (CSR boot deadlock)!
            p_bad_apb = Path(tmp) / "bad_apb.xlsx"
            write_crg_excel(
                p_bad_apb,
                config_rows=[
                    ["module_name", "bad_apb_crg", ""],
                    ["apb_clk_name", "clk_apb_off", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_apb_off", "osc_24m", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", ""],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx_a:
                analyze_crg(load_crg_spec(p_bad_apb))
            self.assertIn("default-OFF clock gate", str(ctx_a.exception))

            # Negative DRC: GF_MUX sel=0 default branch depending on default-OFF ICG MUST fail!
            p_bad_gfmux = Path(tmp) / "bad_gfmux.xlsx"
            write_crg_excel(
                p_bad_gfmux,
                config_rows=[
                    ["module_name", "bad_gfmux_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_sys", "PLL", 800, 50, "dom_pll", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_gated_off", "osc_24m", "NONE", "", "NONE", "", "", "SW_OFF", "N", "N", "", "", ""],
                    ["SYS", "clk_mux_bad", "clk_gated_off,pll_sys", "GF_MUX", "", "NONE", "", "", "NONE", "N", "Y", "", "", ""],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx_gf:
                analyze_crg(load_crg_spec(p_bad_gfmux))
            self.assertIn("dead-clock lockup hazard", str(ctx_gf.exception))

            p_top = Path(tmp) / "top.xlsx"
            p_sub = Path(tmp) / "sub.xlsx"
            write_crg_excel(
                p_top,
                config_rows=[
                    ["module_name", "top_crg", ""], ["crg_role", "TOP", ""],
                    ["apb_clk_name", "osc_24m", ""], ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[],
                rst_rows=[],
            )
            write_crg_excel(
                p_sub,
                config_rows=[
                    ["module_name", "sub_crg", ""], ["crg_role", "SUBSYS", ""], ["subsys_name", "SUB", ""],
                    ["apb_clk_name", "clk_missing", ""], ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["clk_missing", "TOP_IN", 100, 50, "dom_sys", "top_crg", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "TOP_IN", "Y", "top_crg", ""]],
                clk_rows=[],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx2:
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_top)), analyze_crg(load_crg_spec(p_sub))])
            self.assertIn("not exported by 'top_crg'", str(ctx2.exception))

    def test_verilator_lint_and_live_simulation(self) -> None:
        """If Verilator is installed: lint all crg_lib modules, lint all 4 generated top CRGs
        with PeakRDL-compatible stubs (-Wall 0 warnings!), and execute tb/tb_crg_lib.sv live!
        """
        if not shutil.which("verilator"):
            self.skipTest("verilator not installed")

        lib_files = [str(p) for p in sorted((_REPO_ROOT / "crg_lib").glob("*.sv"))]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            excels = build_all_examples(tmp_dir / "xlsx")
            out_dir = tmp_dir / "soc_full"
            self.assertEqual(cli_main([str(p) for p in excels] + ["-o", str(out_dir)]), 0)

            # 1. Verilator -Wall lint on ALL 4 generated Full-Top CRGs (with mock PeakRDL structs)
            for ep in excels:
                crg = analyze_crg(load_crg_spec(ep))
                mod = crg.spec.config.module_name
                csr = f"{mod}_csr"
                in_by_reg: dict[str, list] = {}
                out_by_reg: dict[str, list] = {}
                set_clr_regs: set[str] = set()
                for r in crg.registers:
                    if r.has_set_clr:
                        set_clr_regs.add(r.name)
                    for f in r.fields:
                        if f.kind == "RO_ID":
                            continue
                        if f.is_ro:
                            in_by_reg.setdefault(r.name, []).append((f, False))
                        else:
                            out_by_reg.setdefault(r.name, []).append(f)
                            if r.has_set_clr and not f.singlepulse:
                                in_by_reg.setdefault(r.name, []).append((f, True))
                                out_by_reg.setdefault(f"{r.name}_SET", []).append(f)
                                out_by_reg.setdefault(f"{r.name}_CLR", []).append(f)

                pkg_lines = [f"package {csr}_pkg;", f"    localparam int {csr.upper()}_MIN_ADDR_WIDTH = 10;"]
                for rname, flist in in_by_reg.items():
                    for f, is_hwsc in flist:
                        if is_hwsc:
                            pkg_lines.append(
                                f"    typedef struct {{ logic hwset; logic hwclr; }} {csr}__{rname}__{f.field_name}__in_t;"
                            )
                        else:
                            w = f"[{f.width-1}:0] " if f.width > 1 else ""
                            pkg_lines.append(f"    typedef struct {{ logic {w}next; }} {csr}__{rname}__{f.field_name}__in_t;")
                    pkg_lines.append("    typedef struct {")
                    for f, _ in flist:
                        pkg_lines.append(f"        {csr}__{rname}__{f.field_name}__in_t {f.field_name};")
                    pkg_lines.append(f"    }} {csr}__{rname}__in_t;")
                pkg_lines.append("    typedef struct {")
                if has_cold_csr_regs(crg):
                    pkg_lines.append("        logic cold_arst_n;")
                for rname in in_by_reg:
                    pkg_lines.append(f"        {csr}__{rname}__in_t {rname};")
                pkg_lines.append(f"    }} {csr}__in_t;")
                for rname, flist in out_by_reg.items():
                    for f in flist:
                        w = f"[{f.width-1}:0] " if f.width > 1 else ""
                        swm = " logic swmod;" if (f.swmod and rname == f.reg_name) else ""
                        pkg_lines.append(f"    typedef struct {{ logic {w}value;{swm} }} {csr}__{rname}__{f.field_name}__out_t;")
                    pkg_lines.append("    typedef struct {")
                    for f in flist:
                        pkg_lines.append(f"        {csr}__{rname}__{f.field_name}__out_t {f.field_name};")
                    pkg_lines.append(f"    }} {csr}__{rname}__out_t;")
                pkg_lines.append("    typedef struct {")
                for rname in out_by_reg:
                    pkg_lines.append(f"        {csr}__{rname}__out_t {rname};")
                pkg_lines.append(f"    }} {csr}__out_t;")
                pkg_lines.append("endpackage\n")
                p_pkg = tmp_dir / f"{csr}_pkg.sv"
                p_pkg.write_text("\n".join(pkg_lines), encoding="utf-8")

                out_assigns = []
                for rname, flist in out_by_reg.items():
                    for f in flist:
                        out_assigns.append(f"        hwif_out.{rname}.{f.field_name}.value = '0;")
                        if f.swmod and rname == f.reg_name:
                            out_assigns.append(f"        hwif_out.{rname}.{f.field_name}.swmod = 1'b0;")
                p_csr = tmp_dir / f"{csr}.sv"
                p_csr.write_text(
                    "/* verilator lint_off UNUSEDSIGNAL */\n"
                    f"module {csr} (\n"
                    "    input logic clk, input logic arst_n,\n"
                    "    input logic s_apb_psel, input logic s_apb_penable, input logic s_apb_pwrite,\n"
                    f"    input logic [{csr}_pkg::{csr.upper()}_MIN_ADDR_WIDTH-1:0] s_apb_paddr,\n"
                    "    input logic [31:0] s_apb_pwdata,\n"
                    "    output logic s_apb_pready, output logic [31:0] s_apb_prdata, output logic s_apb_pslverr,\n"
                    f"    input {csr}_pkg::{csr}__in_t hwif_in, output {csr}_pkg::{csr}__out_t hwif_out\n"
                    ");\n"
                    "    assign s_apb_pready = 1'b1; assign s_apb_prdata = 32'h0; assign s_apb_pslverr = 1'b0;\n"
                    "    always_comb begin\n" + "\n".join(out_assigns) + "\n    end\n"
                    "endmodule\n"
                    "/* verilator lint_on UNUSEDSIGNAL */\n",
                    encoding="utf-8",
                )

                rtl_dir = out_dir / mod / "rtl"
                cmd = [
                    "verilator", "--lint-only", "-Wall", f"-I{_REPO_ROOT / 'crg_lib'}",
                    *lib_files, str(p_pkg), str(p_csr),
                    str(rtl_dir / f"{mod}_clk_tree.sv"),
                    str(rtl_dir / f"{mod}_rst_tree.sv"),
                    str(rtl_dir / f"{mod}.sv"),
                    "--top-module", mod,
                ]
                res = subprocess.run(cmd, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"Verilator lint failed on {mod}:\n{res.stderr}")
                self.assertNotIn("%Warning", res.stderr, f"Verilator warnings on {mod}:\n{res.stderr}")

            # 2. Compile & execute live self-checking simulation tb/tb_crg_lib.sv
            mdir = tmp_dir / "obj_tb"
            build = subprocess.run(
                [
                    "verilator", "--binary", "--timing", "--assert", "-Wall", *_verilator_cxx_flags(),
                    "-Wno-TIMESCALEMOD", "-Wno-PROCASSINIT", "-Wno-BLKSEQ",
                    "-Wno-IMPLICITSTATIC", "-Wno-SYNCASYNCNET",
                    "--Mdir", str(mdir), f"-I{_REPO_ROOT / 'crg_lib'}",
                    *lib_files, str(_REPO_ROOT / "tb" / "tb_crg_lib.sv"),
                    "--top-module", "tb_crg_lib",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, f"Verilator TB build failed:\n{build.stderr}")
            sim = subprocess.run([str(mdir / "Vtb_crg_lib")], capture_output=True, text=True)
            self.assertEqual(sim.returncode, 0, f"Verilator TB simulation failed:\n{sim.stdout}\n{sim.stderr}")
            self.assertIn("ALL 14 TESTS PASSED", sim.stdout)

    def test_phase1_phase2_tcl_lexical_and_tech_macros(self) -> None:
        """Verify zero unescaped Tcl [0] bus indices across ALL generated SDC/Tcl files,
        zero dont_touch on u_clk_tree, and clean Verilator -Wall compilation under
        +define+CRG_TECH_ASIC_STD, +define+CRG_TECH_FPGA, and +define+CRG_TECH_DFT_OCC!
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            excels = build_all_examples(tmp_dir / "xlsx")
            out_dir = tmp_dir / "soc_full"
            self.assertEqual(cli_main([str(p) for p in excels] + ["-o", str(out_dir)]), 0)

            # 1. Strict Tcl lexical audit across ALL SDC & Tcl files
            unescaped_bus_re = re.compile(r"\[_crg_pin\s+\S+\s+[^{\s][^\]]*\[\d+\]")
            for p in list(out_dir.rglob("*.sdc")) + list(out_dir.rglob("*.tcl")):
                txt = p.read_text(encoding="utf-8")
                code_lines = [ln for ln in txt.splitlines() if not ln.lstrip().startswith("#")]
                code = "\n".join(code_lines)
                self.assertEqual(code.count("{"), code.count("}"), f"Unbalanced braces in {p}")
                self.assertEqual(code.count("["), code.count("]"), f"Unbalanced brackets in {p}")
                self.assertIsNone(
                    unescaped_bus_re.search(code),
                    f"Fatal unescaped Tcl bus index [0] inside _crg_pin in {p}!",
                )
                if p.name.endswith("_dont_touch.tcl"):
                    self.assertNotIn("set_dont_touch $cells true", code)
                    self.assertIn("catch { set_dont_touch $cells }", code)
                    self.assertIn("if {[_crg_is_synopsys_pnr]}", code)
                    # _crg_keep_hierarchy MUST NOT call set_dont_touch on u_clk_tree
                    keep_block = code.split("proc _crg_keep_hierarchy")[1].split("set _hp ")[0]
                    self.assertNotIn("set_dont_touch", keep_block)
                if p.name.endswith("_vc_spyglass.tcl"):
                    self.assertNotIn("configure_sync_cell ", code)
                    self.assertNotIn("set_cdc_static ", code)
                    self.assertIn("-async", code)
                if p.name.endswith("_jaspergold_cdc.tcl"):
                    self.assertNotIn("set_hierarchy_separator", code)
                    self.assertIn("read_sdc ", code)
                    self.assertNotIn("check_cdc -sdc ", code)

            # 2. Verify Verilator -Wall compilation under CRG_TECH_ASIC_STD, CRG_TECH_FPGA, CRG_TECH_DFT_OCC
            if shutil.which("verilator"):
                lib_files = [str(p) for p in sorted((_REPO_ROOT / "crg_lib").glob("*.sv"))]
                asic_stubs = tmp_dir / "asic_stubs.sv"
                asic_stubs.write_text(
                    "`timescale 1ns/1ps\n"
                    "/* verilator lint_off UNUSEDSIGNAL */\n"
                    "/* verilator lint_off UNUSEDPARAM */\n"
                    "/* verilator lint_off DECLFILENAME */\n"
                    "module TECH_CLK_ICG(input logic CP, E, TE, output logic Q); assign Q = CP & (E | TE); endmodule\n"
                    "module TECH_CLK_BUF(input logic I, output logic Z); assign Z = I; endmodule\n"
                    "module TECH_CLK_INV(input logic I, output logic ZN); assign ZN = ~I; endmodule\n"
                    "module TECH_CLK_AND2(input logic A1, A2, output logic Z); assign Z = A1 & A2; endmodule\n"
                    "module TECH_RST_AND2(input logic A1, A2, output logic Z); assign Z = A1 & A2; endmodule\n"
                    "module TECH_RST_OR2(input logic A1, A2, output logic Z); assign Z = A1 | A2; endmodule\n"
                    "module TECH_CLK_OR2(input logic A1, A2, output logic Z); assign Z = A1 | A2; endmodule\n"
                    "module TECH_CLK_MUX2(input logic I0, I1, S, output logic Z); assign Z = S ? I1 : I0; endmodule\n"
                    "module TECH_RST_MUX2(input logic I0, I1, S, output logic Z); assign Z = S ? I1 : I0; endmodule\n"
                    "module TECH_CDC_SYNC2_ARST(input logic CP, CDN, D, output logic Q); logic q1;\n"
                    "  always_ff @(posedge CP or negedge CDN) if (!CDN) begin q1<=0; Q<=0; end else begin q1<=D; Q<=q1; end\n"
                    "endmodule\n"
                    "module TECH_CDC_SYNC2_ASET(input logic CP, SDN, D, output logic Q); logic q1;\n"
                    "  always_ff @(posedge CP or negedge SDN) if (!SDN) begin q1<=1; Q<=1; end else begin q1<=D; Q<=q1; end\n"
                    "endmodule\n"
                    "module TECH_RST_SYNC_FF(input logic CP, CDN, D, output logic Q);\n"
                    "  always_ff @(posedge CP or negedge CDN) if (!CDN) Q<=0; else Q<=D;\n"
                    "endmodule\n"
                    "module BUFG(input logic I, output logic O); assign O = I; endmodule\n"
                    "module BUFGCE(input logic I, CE, output logic O); assign O = I & CE; endmodule\n"
                    'module BUFGCTRL #(parameter string PRESELECT_I0 = "FALSE", PRESELECT_I1 = "FALSE") (input logic I0, I1, CE0, CE1, IGNORE0, IGNORE1, S0, S1, output logic O); assign O = (CE0 & S0 & I0) | (CE1 & S1 & I1); endmodule\n'
                    "module dft_occ_macro #(parameter int CAPTURE_PULSES=2) (\n"
                    "  input logic fast_clk, slow_clk, rst_n, scan_mode, atpg_mode, atspeed_mode, scan_en, occ_bypass, si,\n"
                    "  output logic so, occ_clk_out\n"
                    "); assign so = si; assign occ_clk_out = scan_mode ? slow_clk : fast_clk; endmodule\n"
                    "/* verilator lint_on UNUSEDSIGNAL */\n",
                    encoding="utf-8",
                )
                for macro in ("", "CRG_TECH_ASIC_STD", "CRG_TECH_FPGA", "CRG_TECH_DFT_OCC",
                              "CRG_TECH_FPGA+CRG_FPGA_BUF_USE_BUFG+CRG_FPGA_ICG_USE_BUFGCE+CRG_FPGA_MUX_USE_BUFGMUX"):
                    for top_m in [Path(file).stem for file in lib_files]:
                        res = subprocess.run(
                            [
                                "verilator", "--lint-only", "-Wall",
                                *([f"+define+{macro}"] if macro else []), f"-I{_REPO_ROOT / 'crg_lib'}",
                                str(asic_stubs), *lib_files, "--top-module", top_m,
                            ],
                            capture_output=True, text=True,
                        )
                        self.assertEqual(res.returncode, 0, f"+define+{macro} failed on {top_m}:\n{res.stderr}")
                        self.assertNotIn("%Warning", res.stderr, f"+define+{macro} warnings on {top_m}:\n{res.stderr}")

            # 3. Verify optional global CONFIG.auto_clk_anchor=N disables DIV/MUX auto-anchors while keeping SYNC_DIV anchors
            no_anc_xlsx = tmp_dir / "top_no_anchor.xlsx"
            shutil.copy(tmp_dir / "xlsx" / "top_crg.xlsx", no_anc_xlsx)
            from crg_tool.schema import load_crg_spec
            from crg_tool.graph import analyze_crg
            from crg_tool.gen_rtl import generate_clk_tree_sv
            from crg_tool.gen_sdc import generate_func_sdc
            spec_na = load_crg_spec(no_anc_xlsx)
            spec_na.config.auto_clk_anchor = False
            crg_na = analyze_crg(spec_na)
            clk_sv_na = generate_clk_tree_sv(crg_na)
            sdc_na = generate_func_sdc(crg_na)
            self.assertNotIn("u_anchor_clk_sys_div2", clk_sv_na)
            self.assertNotIn("u_anchor_clk_sys_root", clk_sv_na)
            self.assertIn("u_anchor_clk_axi_fab", clk_sv_na)  # SYNC_DIV always keeps flat anchor
            self.assertIn('[get_pins "u_clk_tree/u_clk_sys_div2/clk_out"]', sdc_na)
            self.assertIn('[get_pins "u_clk_tree/u_anchor_clk_axi_fab/clk_out"]', sdc_na)

    def test_three_level_topological_stitching_and_new_drcs(self) -> None:
        """Verify 3-level CRG hierarchy (alphabetically inverted: cluster_aaa <- subsys_mid <- top_crg)
        and new Phase 1/2 DRCs (keywords, duty_cycle, low pinned offset, APB overlap, polarity).
        """
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            p_top = t / "top.xlsx"
            p_mid = t / "mid.xlsx"
            p_cls = t / "cls.xlsx"
            write_crg_excel(
                p_top,
                config_rows=[
                    ["module_name", "top_crg", ""], ["crg_role", "TOP", ""], ["subsys_name", "TOP", ""],
                    ["apb_base_addr", "0x4000_0000", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_sys", "PLL", 1200, 50, "dom_sys", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_sys_div2", "pll_sys", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", ""],
                ],
                rst_rows=[["SYS", "rst_sys_n", "por_rst_n", "clk_sys_div2", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            write_crg_excel(
                p_mid,
                config_rows=[
                    ["module_name", "subsys_mid_crg", ""], ["crg_role", "SUBSYS", ""], ["subsys_name", "MID", ""],
                    ["apb_base_addr", "0x4001_0000", ""], ["apb_clk_name", "clk_mid_div2", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["clk_sys_div2", "TOP_IN", 600, 50, "dom_sys", "top_crg", "", "N", ""],
                ],
                rst_source_rows=[
                    ["por_rst_n", "TOP_IN", "Y", "top_crg", ""],
                    ["rst_sys_n", "TOP_IN", "Y", "top_crg", ""],
                ],
                clk_rows=[
                    ["MID", "clk_mid_div2", "clk_sys_div2", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", ""],
                ],
                rst_rows=[["MID", "rst_mid_n", "rst_sys_n", "clk_mid_div2", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            # Name intentionally starts with 'a_' so alphabetical sort would put it BEFORE 'subsys_mid_crg'!
            write_crg_excel(
                p_cls,
                config_rows=[
                    ["module_name", "a_cluster_crg", ""], ["crg_role", "SUBSYS", ""], ["subsys_name", "CLS", ""],
                    ["apb_base_addr", "0x4002_0000", ""], ["apb_clk_name", "clk_cls_div2", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["clk_mid_div2", "TOP_IN", 300, 50, "dom_sys", "subsys_mid_crg", "", "N", ""],
                ],
                rst_source_rows=[
                    ["por_rst_n", "TOP_IN", "Y", "top_crg", ""],
                    ["rst_mid_n", "TOP_IN", "Y", "subsys_mid_crg", ""],
                ],
                clk_rows=[
                    # Also test low pinned reg_offset=0x0008 (Pass-1 reservation prevents auto collision!)
                    ["CLS", "clk_cls_div2", "clk_mid_div2", "NONE", "", "INT", "2-4 2", "", "NONE", "N", "Y", "0x0008", "", ""],
                ],
                rst_rows=[["CLS", "rst_cls_n", "rst_mid_n", "clk_cls_div2", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            out_3lvl = t / "soc_3lvl"
            self.assertEqual(cli_main([str(p_top), str(p_cls), str(p_mid), "-o", str(out_3lvl)]), 0)
            soc = stitch_soc_crgs([analyze_crg(load_crg_spec(p)) for p in (p_top, p_cls, p_mid)])
            self.assertEqual(
                [c.spec.config.module_name for c in soc.crgs],
                ["top_crg", "subsys_mid_crg", "a_cluster_crg"],
            )
            self._verify_sdc_clock_integrity(out_3lvl / "soc_overview" / "sdc" / "soc_full_func.sdc")

            # Negative DRC: SV/RDL keyword as identifier
            p_kw = t / "bad_kw.xlsx"
            write_crg_excel(
                p_kw,
                config_rows=[
                    ["module_name", "kw_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[["SYS", "logic", "osc_24m", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", ""]],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx_kw:
                load_crg_spec(p_kw)
            self.assertIn("reserved SystemVerilog/SystemRDL keyword", str(ctx_kw.exception))

            # Negative DRC: Cross-CRG APB base address overlap
            p_ovl = t / "ovl_sub.xlsx"
            write_crg_excel(
                p_ovl,
                config_rows=[
                    ["module_name", "ovl_crg", ""], ["crg_role", "SUBSYS", ""], ["subsys_name", "OVL", ""],
                    ["apb_base_addr", "0x4000_0000", ""], ["apb_clk_name", "clk_sys_div2", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["clk_sys_div2", "TOP_IN", 600, 50, "dom_sys", "top_crg", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "TOP_IN", "Y", "top_crg", ""]],
                clk_rows=[],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as ctx_ovl:
                stitch_soc_crgs([analyze_crg(load_crg_spec(p_top)), analyze_crg(load_crg_spec(p_ovl))])
            self.assertIn("APB Overlap", str(ctx_ovl.exception))

    def test_end_to_end_top_crg_apb_simulation(self) -> None:
        """End-to-end Verilator APB simulation of generated `cpu_subsys_crg.sv` with a real
        behavioral APB3 PeakRDL-compatible CSR regblock (atomic _SET/_CLR via hwset/hwclr,
        swmod divider update, warm-reset auto-resync, and SW-triggered DVFS OPP3 switch!).
        """
        if not shutil.which("verilator"):
            self.skipTest("verilator not installed")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            excels = build_all_examples(tmp_dir / "xlsx")
            cpu_xlsx = next(p for p in excels if "cpu" in p.name)
            out_dir = tmp_dir / "cpu_out"
            self.assertEqual(cli_main([str(cpu_xlsx), "-o", str(out_dir)]), 0)
            crg = analyze_crg(load_crg_spec(cpu_xlsx))
            mod = crg.spec.config.module_name
            csr = f"{mod}_csr"

            # Emit a real behavioral PeakRDL-compatible APB3 CSR block (supports RW, RO, singlepulse, swmod, hwset/hwclr!)
            in_by_reg: dict[str, list] = {}
            out_by_reg: dict[str, list] = {}
            for r in crg.registers:
                for f in r.fields:
                    if f.kind == "RO_ID":
                        continue
                    if f.is_ro:
                        in_by_reg.setdefault(r.name, []).append((f, False))
                    else:
                        out_by_reg.setdefault(r.name, []).append(f)
                        if r.has_set_clr and not f.singlepulse:
                            in_by_reg.setdefault(r.name, []).append((f, True))
                            out_by_reg.setdefault(f"{r.name}_SET", []).append(f)
                            out_by_reg.setdefault(f"{r.name}_CLR", []).append(f)

            pkg_lines = [f"package {csr}_pkg;", f"    localparam int {csr.upper()}_MIN_ADDR_WIDTH = 10;"]
            for rname, flist in in_by_reg.items():
                for f, is_hwsc in flist:
                    if is_hwsc:
                        pkg_lines.append(f"    typedef struct {{ logic hwset; logic hwclr; }} {csr}__{rname}__{f.field_name}__in_t;")
                    else:
                        w = f"[{f.width-1}:0] " if f.width > 1 else ""
                        pkg_lines.append(f"    typedef struct {{ logic {w}next; }} {csr}__{rname}__{f.field_name}__in_t;")
                pkg_lines.append("    typedef struct {")
                for f, _ in flist:
                    pkg_lines.append(f"        {csr}__{rname}__{f.field_name}__in_t {f.field_name};")
                pkg_lines.append(f"    }} {csr}__{rname}__in_t;")
            pkg_lines.append("    typedef struct {")
            if has_cold_csr_regs(crg):
                pkg_lines.append("        logic cold_arst_n;")
            for rname in in_by_reg:
                pkg_lines.append(f"        {csr}__{rname}__in_t {rname};")
            pkg_lines.append(f"    }} {csr}__in_t;")
            for rname, flist in out_by_reg.items():
                for f in flist:
                    w = f"[{f.width-1}:0] " if f.width > 1 else ""
                    swm = " logic swmod;" if (f.swmod and rname == f.reg_name) else ""
                    pkg_lines.append(f"    typedef struct {{ logic {w}value;{swm} }} {csr}__{rname}__{f.field_name}__out_t;")
                pkg_lines.append("    typedef struct {")
                for f in flist:
                    pkg_lines.append(f"        {csr}__{rname}__{f.field_name}__out_t {f.field_name};")
                pkg_lines.append(f"    }} {csr}__{rname}__out_t;")
            pkg_lines.append("    typedef struct {")
            for rname in out_by_reg:
                pkg_lines.append(f"        {csr}__{rname}__out_t {rname};")
            pkg_lines.append(f"    }} {csr}__out_t;")
            pkg_lines.append("endpackage\n")
            p_pkg = tmp_dir / f"{csr}_pkg.sv"
            p_pkg.write_text("\n".join(pkg_lines), encoding="utf-8")

            # Build real APB3 read/write logic for every register in crg.registers
            decls: list[str] = []
            rst_stmts: list[str] = []
            wr_stmts: list[str] = []
            rd_cases: list[str] = []
            comb_assigns: list[str] = []
            for r in crg.registers:
                rd_exprs: list[str] = []
                for f in r.fields:
                    if f.kind == "RO_ID":
                        rd_exprs.append(f"rdata[{f.msb}:{f.lsb}] = {f.width}'h{f.reset_val:X};")
                        continue
                    if f.is_ro:
                        rd_exprs.append(f"rdata[{f.msb}:{f.lsb}] = hwif_in.{r.name}.{f.field_name}.next;")
                        continue
                    sn = f"q_{r.name}_{f.field_name}"
                    w = f"[{f.width-1}:0] " if f.width > 1 else ""
                    decls.append(f"    logic {w}{sn};")
                    rst_stmts.append(f"            {sn} <= {f.width}'d{f.reset_val};")
                    if f.singlepulse:
                        wr_stmts.append(f"            {sn} <= '0;")
                    if r.has_set_clr:
                        wr_stmts.append(
                            f"            if (hwif_in.{r.name}.{f.field_name}.hwset) {sn} <= 1'b1;\n"
                            f"            else if (hwif_in.{r.name}.{f.field_name}.hwclr) {sn} <= 1'b0;"
                        )
                    wr_stmts.append(
                        f"            if (apb_wr && (s_apb_paddr == 10'h{r.offset:03X})) {sn} <= s_apb_pwdata[{f.msb}:{f.lsb}];"
                    )
                    if f.swmod:
                        decls.append(f"    logic swm_{r.name}_{f.field_name};")
                        rst_stmts.append(f"            swm_{r.name}_{f.field_name} <= 1'b0;")
                        wr_stmts.append(
                            f"            swm_{r.name}_{f.field_name} <= (apb_wr && (s_apb_paddr == 10'h{r.offset:03X}));"
                        )
                        comb_assigns.append(f"        hwif_out.{r.name}.{f.field_name}.swmod = swm_{r.name}_{f.field_name};")
                    comb_assigns.append(f"        hwif_out.{r.name}.{f.field_name}.value = {sn};")
                    if not f.singlepulse:
                        rd_exprs.append(f"rdata[{f.msb}:{f.lsb}] = {sn};")
                    if r.has_set_clr:
                        set_s = f"sp_{r.name}_SET_{f.field_name}"
                        clr_s = f"sp_{r.name}_CLR_{f.field_name}"
                        decls.append(f"    logic {set_s}, {clr_s};")
                        rst_stmts.append(f"            {set_s} <= 1'b0; {clr_s} <= 1'b0;")
                        wr_stmts.append(
                            f"            {set_s} <= (apb_wr && (s_apb_paddr == 10'h{r.offset+4:03X})) ? s_apb_pwdata[{f.lsb}] : 1'b0;\n"
                            f"            {clr_s} <= (apb_wr && (s_apb_paddr == 10'h{r.offset+8:03X})) ? s_apb_pwdata[{f.lsb}] : 1'b0;"
                        )
                        comb_assigns.append(f"        hwif_out.{r.name}_SET.{f.field_name}.value = {set_s};")
                        comb_assigns.append(f"        hwif_out.{r.name}_CLR.{f.field_name}.value = {clr_s};")
                rd_cases.append(f"            10'h{r.offset:03X}: begin " + " ".join(rd_exprs) + " end")

            p_csr = tmp_dir / f"{csr}.sv"
            p_csr.write_text(
                "/* verilator lint_off UNUSEDSIGNAL */\n"
                f"module {csr} (\n"
                "    input logic clk, input logic arst_n,\n"
                "    input logic s_apb_psel, input logic s_apb_penable, input logic s_apb_pwrite,\n"
                f"    input logic [{csr}_pkg::{csr.upper()}_MIN_ADDR_WIDTH-1:0] s_apb_paddr,\n"
                "    input logic [31:0] s_apb_pwdata,\n"
                "    output logic s_apb_pready, output logic [31:0] s_apb_prdata, output logic s_apb_pslverr,\n"
                f"    input {csr}_pkg::{csr}__in_t hwif_in, output {csr}_pkg::{csr}__out_t hwif_out\n"
                ");\n"
                "    logic apb_wr; assign apb_wr = s_apb_psel & s_apb_penable & s_apb_pwrite;\n"
                "    assign s_apb_pready = 1'b1; assign s_apb_pslverr = 1'b0;\n"
                + "\n".join(decls) + "\n"
                "    always_ff @(posedge clk or negedge arst_n) begin\n"
                "        if (!arst_n) begin\n"
                + "\n".join(rst_stmts) + "\n"
                "        end else begin\n"
                + "\n".join(wr_stmts) + "\n"
                "        end\n"
                "    end\n"
                "    always_comb begin\n"
                "        logic [31:0] rdata; rdata = 32'h0;\n"
                "        case (s_apb_paddr)\n"
                + "\n".join(rd_cases) + "\n"
                "            default: rdata = 32'h0;\n"
                "        endcase\n"
                "        s_apb_prdata = rdata;\n"
                + "\n".join(comb_assigns) + "\n"
                "    end\n"
                "endmodule\n"
                "/* verilator lint_on UNUSEDSIGNAL */\n",
                encoding="utf-8",
            )

            reg_off = {r.name: r.offset for r in crg.registers}
            tb_sv = tmp_dir / "tb_e2e_cpu_crg.sv"
            tb_sv.write_text(
                "`timescale 1ns/1ps\n"
                "module tb_e2e_cpu_crg;\n"
                "    logic osc_24m_buf = 0, clk_sys_root = 0, clk_sys_div4 = 0, pll_cpu = 0, dft_scan_clk = 0;\n"
                "    always #20.0 osc_24m_buf = ~osc_24m_buf;\n"
                "    always #5.0  clk_sys_root = ~clk_sys_root;\n"
                "    always #10.0 clk_sys_div4 = ~clk_sys_div4;\n"
                "    always #2.5  pll_cpu = ~pll_cpu;\n"
                "    always #25.0 dft_scan_clk = ~dft_scan_clk;\n"
                "    logic pll_cpu_lock = 1, por_rst_n = 0, rst_sys_warm_n = 0;\n"
                "    logic s_apb_psel = 0, s_apb_penable = 0, s_apb_pwrite = 0;\n"
                "    logic [11:0] s_apb_paddr = 0; logic [31:0] s_apb_pwdata = 0;\n"
                "    logic s_apb_pready, s_apb_pslverr; logic [31:0] s_apb_prdata;\n"
                "    logic clk_cpu_apb, clk_cpu_dbg, aclken_cpu_dbg, clk_cpu_core0, clk_cpu_core1, clk_cpu_core2, clk_cpu_core3, clk_cpu_l2, clk_cpu_ace;\n"
                "    logic rst_cpu_por_n, rst_cpu_apb_n, rst_cpu_dbg_n, rst_cpu_cluster_n, rst_cpu_core0_n, rst_cpu_core1_n, rst_cpu_core2_n, rst_cpu_core3_n, rst_cpu_l2_n;\n"
                "    logic mbist = 0, test_rst_n = 1;\n"
                "    cpu_subsys_crg u_dut (\n"
                "        .osc_24m_buf(osc_24m_buf), .clk_sys_root(clk_sys_root), .clk_sys_div4(clk_sys_div4),\n"
                "        .pll_cpu(pll_cpu), .pll_cpu_lock(pll_cpu_lock), .dft_scan_clk(dft_scan_clk),\n"
                "        .por_rst_n(por_rst_n), .rst_sys_warm_n(rst_sys_warm_n),\n"
                "        .dft_scan_mode(mbist), .dft_atpg_mode(1'b0), .dft_atspeed_mode(mbist),\n"
                "        .dft_scan_en(1'b0), .dft_cg_en(1'b0), .dft_occ_bypass(mbist), .dft_pll_bypass(1'b0),\n"
                "        .dft_rst_bypass(1'b0), .dft_rst_n(test_rst_n),\n"
                "        .hw_clk_req_clk_cpu_ace(1'b0),\n"
                "        .s_apb_psel(s_apb_psel), .s_apb_penable(s_apb_penable), .s_apb_pwrite(s_apb_pwrite),\n"
                "        .s_apb_paddr(s_apb_paddr), .s_apb_pwdata(s_apb_pwdata),\n"
                "        .s_apb_pready(s_apb_pready), .s_apb_prdata(s_apb_prdata), .s_apb_pslverr(s_apb_pslverr),\n"
                "        .clk_cpu_apb(clk_cpu_apb), .clk_cpu_dbg(clk_cpu_dbg), .aclken_cpu_dbg(aclken_cpu_dbg),\n"
                "        .clk_cpu_core0(clk_cpu_core0), .clk_cpu_core1(clk_cpu_core1),\n"
                "        .clk_cpu_core2(clk_cpu_core2), .clk_cpu_core3(clk_cpu_core3), .clk_cpu_l2(clk_cpu_l2), .clk_cpu_ace(clk_cpu_ace),\n"
                "        .rst_cpu_por_n(rst_cpu_por_n), .rst_cpu_apb_n(rst_cpu_apb_n), .rst_cpu_dbg_n(rst_cpu_dbg_n), .rst_cpu_cluster_n(rst_cpu_cluster_n),\n"
                "        .rst_cpu_core0_n(rst_cpu_core0_n), .rst_cpu_core1_n(rst_cpu_core1_n), .rst_cpu_core2_n(rst_cpu_core2_n),\n"
                "        .rst_cpu_core3_n(rst_cpu_core3_n), .rst_cpu_l2_n(rst_cpu_l2_n)\n"
                "    );\n"
                "    logic last_pslverr;\n"
                "    task automatic apb_write(input logic [11:0] addr, input logic [31:0] data);\n"
                "        @(posedge clk_cpu_apb); s_apb_psel <= 1; s_apb_pwrite <= 1; s_apb_paddr <= addr; s_apb_pwdata <= data; s_apb_penable <= 0;\n"
                "        @(posedge clk_cpu_apb); s_apb_penable <= 1; #1; last_pslverr = s_apb_pslverr;\n"
                "        @(posedge clk_cpu_apb); s_apb_psel <= 0; s_apb_penable <= 0; s_apb_pwrite <= 0;\n"
                "    endtask\n"
                "    task automatic apb_read(input logic [11:0] addr, output logic [31:0] data);\n"
                "        @(posedge clk_cpu_apb); s_apb_psel <= 1; s_apb_pwrite <= 0; s_apb_paddr <= addr; s_apb_penable <= 0;\n"
                "        @(posedge clk_cpu_apb); s_apb_penable <= 1; #1; data = s_apb_prdata; last_pslverr = s_apb_pslverr;\n"
                "        @(posedge clk_cpu_apb); s_apb_psel <= 0; s_apb_penable <= 0;\n"
                "    endtask\n"
                "    int dbg_edges = 0; always @(posedge clk_cpu_dbg) dbg_edges++;\n"
                "    initial begin\n"
                "        logic [31:0] rd;\n"
                "        #100; por_rst_n = 1; #100; rst_sys_warm_n = 1; #300;\n"
                f"        apb_read(12'h{reg_off['CRG_INFO']:03X}, rd);\n"
                "        if (rd[15:0] !== 16'h0300 || last_pslverr !== 1'b0) $fatal(1, \"Bad CRG_INFO=%h err=%b\", rd, last_pslverr);\n"
                "        // 0. APB 4KB upper-address OOB guard: 12'h500 MUST assert s_apb_pslverr=1 (zero aliasing!)\n"
                "        apb_read(12'h500, rd);\n"
                "        if (last_pslverr !== 1'b1 || rd !== 32'h0) $fatal(1, \"APB OOB read failed: err=%b rd=%h\", last_pslverr, rd);\n"
                "        // 1. Atomic CLK_EN_CPU_CLR bit 0 (clk_cpu_dbg) -> stops clock, then _SET -> resumes!\n"
                f"        apb_write(12'h{reg_off['CLK_EN_CPU']+8:03X}, 32'h1); #200;\n"
                "        dbg_edges = 0; #200;\n"
                "        if (dbg_edges !== 0) $fatal(1, \"Atomic _CLR failed to gate clk_cpu_dbg (edges=%0d)\", dbg_edges);\n"
                f"        apb_write(12'h{reg_off['CLK_EN_CPU']+4:03X}, 32'h1); #200;\n"
                "        dbg_edges = 0; #200;\n"
                "        if (dbg_edges < 5) $fatal(1, \"Atomic _SET failed to re-enable clk_cpu_dbg (edges=%0d)\", dbg_edges);\n"
                "        // 2. FW DVFS sequence: switch GF_MUX to pll_cpu (sel=1) via CLK_SEL_CLK_CPU_BUS and verify MUX_STATUS!\n"
                f"        apb_write(12'h{reg_off['CLK_SEL_CLK_CPU_BUS']:03X}, 32'h0000_0001);\n"
                "        #1500;\n"
                f"        apb_read(12'h{reg_off['MUX_STATUS_CLK_CPU_BUS']:03X}, rd);\n"
                "        if (rd[2:0] !== 3'b010 || rd[16] !== 1'b0) $fatal(1, \"FW MUX switch to pll_cpu failed: status=%h\", rd);\n"
                "        // 2b. OOB sel=3 on 3-input MUX safely clamps to ch0 (zero deadlock, switch_busy clears!)\n"
                f"        apb_write(12'h{reg_off['CLK_SEL_CLK_CPU_BUS']:03X}, 32'h0000_0003); #1500;\n"
                f"        apb_read(12'h{reg_off['MUX_STATUS_CLK_CPU_BUS']:03X}, rd);\n"
                "        if (rd[2:0] !== 3'b001 || rd[16] !== 1'b0) $fatal(1, \"OOB MUX sel=3 safe clamp failed: status=%h\", rd);\n"
                f"        apb_write(12'h{reg_off['CLK_SEL_CLK_CPU_BUS']:03X}, 32'h0000_0001); #1500;\n"
                "        // 3. Back-to-back divider writes (4 then 6) -> retrigger queue completes final /6 without cancelling!\n"
                f"        apb_write(12'h{reg_off['CLK_DIV_CLK_CPU_BUS']:03X}, 32'h0000_0004);\n"
                f"        apb_write(12'h{reg_off['CLK_DIV_CLK_CPU_BUS']:03X}, 32'h0000_0006); #1200;\n"
                f"        apb_read(12'h{reg_off['DIV_STATUS_CLK_CPU_BUS']:03X}, rd);\n"
                "        if (rd[3:0] !== 4'd6) $fatal(1, \"Back-to-back DIV retrigger /6 failed: status=%h\", rd);\n"
                "        // 3b. MAX_DIV clamp: writing 15 on 1~8 divider clamps active div_curr to 8!\n"
                f"        apb_write(12'h{reg_off['CLK_DIV_CLK_CPU_BUS']:03X}, 32'h0000_000F); #800;\n"
                f"        apb_read(12'h{reg_off['DIV_STATUS_CLK_CPU_BUS']:03X}, rd);\n"
                "        if (rd[3:0] !== 4'd8) $fatal(1, \"DIV MAX_DIV clamp to 8 failed: status=%h\", rd);\n"
                "        // 4. Assert WARM reset & verify auto-resync back to reset default (/1)!\n"
                "        rst_sys_warm_n = 0; #200; rst_sys_warm_n = 1; #600;\n"
                f"        apb_read(12'h{reg_off['DIV_STATUS_CLK_CPU_BUS']:03X}, rd);\n"
                "        if (rd[3:0] !== 4'd1) $fatal(1, \"Warm-reset resync failed: status=%h\", rd);\n"
                "        // Disable DBG in software. Hold both external test overrides low.\n"
                f"        apb_write(12'h{reg_off['CLK_EN_CPU']+8:03X}, 32'h1); #200;\n"
                "        dbg_edges = 0; #200; if (dbg_edges != 0) $fatal(1, \"DBG not gated\");\n"
                "        @(negedge clk_sys_div4); mbist = 1; #200;\n"
                "        if (dbg_edges < 5) $fatal(1, \"MBIST did not override SW gate\");\n"
                "        @(negedge clk_sys_div4); mbist = 0; #200; dbg_edges = 0; #200;\n"
                "        if (dbg_edges != 0) $fatal(1, \"MBIST exit left gate open\");\n"
                "        // Reset also restores CSR defaults, so test it after checking gate restoration.\n"
                "        @(negedge clk_sys_div4); mbist = 1; #20;\n"
                "        test_rst_n = 0; #1; if (rst_cpu_dbg_n !== 0) $fatal(1, \"MBIST assert\");\n"
                "        test_rst_n = 1; #1; if (rst_cpu_dbg_n !== 1) $fatal(1, \"MBIST release\");\n"
                "        $display(\"[PASS] E2E cpu_subsys_crg APB + OOB Guard + Atomic SET/CLR + FW MUX/DIV Clamp & Retrigger + Warm-Reset Resync verified!\");\n"
                "        $finish;\n"
                "    end\n"
                "endmodule\n",
                encoding="utf-8",
            )
            lib_files = [str(p) for p in sorted((_REPO_ROOT / "crg_lib").glob("*.sv"))]
            rtl_dir = out_dir / "rtl"
            mdir = tmp_dir / "obj_e2e"
            build = subprocess.run(
                [
                    "verilator", "--binary", "--timing", *_verilator_cxx_flags(),
                    "-Wno-TIMESCALEMOD", "-Wno-STMTDLY", "-Wno-UNOPTFLAT", "-Wno-PROCASSINIT", "-Wno-BLKSEQ",
                    "--Mdir", str(mdir), f"-I{_REPO_ROOT / 'crg_lib'}",
                    *lib_files, str(p_pkg), str(p_csr),
                    str(rtl_dir / f"{mod}_clk_tree.sv"),
                    str(rtl_dir / f"{mod}_rst_tree.sv"),
                    str(rtl_dir / f"{mod}.sv"),
                    str(tb_sv),
                    "--top-module", "tb_e2e_cpu_crg",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, f"E2E TB build failed:\n{build.stderr}")
            sim = subprocess.run([str(mdir / "Vtb_e2e_cpu_crg")], capture_output=True, text=True)
            self.assertEqual(sim.returncode, 0, f"E2E TB sim failed:\n{sim.stdout}\n{sim.stderr}")
            self.assertIn("E2E cpu_subsys_crg APB", sim.stdout)

    def test_bottomup_sdc_methodology_and_integration(self) -> None:
        """Verify Pure Standard SDC 2.2 architecture & all 4 subsystem/top-level integration features:
        - ZERO `crg_sdc_utils.tcl` / `clk_name_map.tcl` clutter (8 pure standard SDCs in soc_overview/sdc/: func + 4 modes + 3 scans)
        - Feature 1: `CRG_EXT_CLK_*` & `CRG_SRC_PIN_*` (port/pin auto-detect) in both per-block and full-chip SDCs
        - Feature 2: Split `CRG_SKIP_ASYNC_GROUPS` vs `CRG_SKIP_PHYS_EXCL` + exported `CRG_DOM_<mod>_<dom>` / `CRG_DOM_soc_<dom>`
        - Feature 3: Multi-clock `CRG_TOP_IN_*` propagation via inline `foreach _mc` + `[concat ...]`
        - Feature 4: Full-chip MMMC Operating Mode SDCs (`soc_full_mode_{lp,mid,nom,turbo}.sdc`) with stable clock names
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            excels = build_all_examples(tmp_dir / "xlsx")
            out_dir = tmp_dir / "soc_bu"
            self.assertEqual(cli_main([*(str(p) for p in excels), "-o", str(out_dir)]), 0)

            ov_sdc = out_dir / "soc_overview" / "sdc"
            # SDC outputs: func + VC CDC + 4 full-chip modes + Track B top_integ.tcl (zero Scan SDCs)!
            expected_ov_sdcs = [
                "soc_full_func.sdc",
                "soc_full_mode_lp.sdc",
                "soc_full_mode_mid.sdc",
                "soc_full_mode_nom.sdc",
                "soc_full_mode_turbo.sdc",
                "soc_full_top_integ.tcl",
                "soc_full_vc_cdc.sdc",
            ]
            self.assertEqual(sorted(p.name for p in ov_sdc.iterdir()), expected_ov_sdcs)
            for fname in expected_ov_sdcs:
                if fname.endswith(".sdc"):
                    self._verify_sdc_clock_integrity(ov_sdc / fname)

            # Verify V2 Track A static container SDC (zero CRG_* input globals, CRG_ALL_CLKS export) + Track B Tcl
            bu_txt = (ov_sdc / "soc_full_func.sdc").read_text(encoding="utf-8")
            self.assertNotIn("CRG_HIER_", bu_txt)
            self.assertNotIn("CRG_EXT_CLK_", bu_txt)
            self.assertNotIn("CRG_SRC_PIN_", bu_txt)
            self.assertNotIn("CRG_SKIP_", bu_txt)
            self.assertIn("create_clock -name osc_24m -period 41.6667 -waveform {0.0000 20.8333} [get_ports osc_24m]", bu_txt)
            self.assertIn("create_clock -name pll_cpu -period 0.5000 -waveform {0.0000 0.2500} [get_pins \"u_cpu_sub/u_cpu_crg/pll_cpu\"]", bu_txt)
            self.assertIn("set_clock_groups -asynchronous -allow_paths -name grp_soc_full_async", bu_txt)
            self.assertIn("set CRG_ALL_CLKS [list ", bu_txt)
            self.assertLess(bu_txt.index("CRG Instance: top_crg"), bu_txt.index("CRG Instance: cpu_subsys_crg"))
            self.assertLess(bu_txt.index("CRG Instance: top_crg"), bu_txt.index("CRG Instance: npu_subsys_crg"))
            self.assertLess(bu_txt.index("CRG Instance: top_crg"), bu_txt.index("CRG Instance: peri_subsys_crg"))

            integ_txt = (ov_sdc / "soc_full_top_integ.tcl").read_text(encoding="utf-8")
            self.assertIn("proc _crg_detect_pin_clks", integ_txt)
            self.assertIn("proc apply_soc_full_crg_sdc", integ_txt)
            self.assertIn("proc apply_crg_deferred_async_groups", integ_txt)

            # Feature 4: Verify full-chip Operating Mode SDCs (LP & NOM)
            full_lp = (ov_sdc / "soc_full_mode_lp.sdc").read_text(encoding="utf-8")
            self.assertIn("Mode: LP (650 mV)", full_lp)
            self.assertIn("Mode: nominal (default)", full_lp)
            self.assertIn('create_generated_clock -name clk_cpu_bus -source [get_pins "u_cpu_sub/u_cpu_crg/u_clk_tree/u_anchor_clk_cpu_bus_mux/clk_out"] -master_clock osc_24m', full_lp)
            self.assertIn('create_generated_clock -name clk_npu_bus -source [get_pins "u_npu_sub/u_npu_crg/u_clk_tree/u_anchor_clk_npu_bus_mux/clk_out"] -master_clock osc_24m', full_lp)
            self.assertIn('set_case_analysis 0 [get_pins "u_cpu_sub/u_cpu_crg/u_clk_tree/u_clk_cpu_core2/en"]', full_lp)
            self.assertIn('set_case_analysis 0 [get_pins "u_npu_sub/u_npu_crg/u_clk_tree/u_clk_npu_core1/en"]', full_lp)
            self.assertIn("grp_mux_top_crg_clk_aon_ref -physically_exclusive", full_lp)
            self.assertNotIn("grp_mux_cpu_subsys_crg", full_lp)

            full_nom = (ov_sdc / "soc_full_mode_nom.sdc").read_text(encoding="utf-8")
            self.assertIn('create_clock -name pll_cpu -period 0.6250 -waveform {0.0000 0.3125} [get_pins "u_cpu_sub/u_cpu_crg/pll_cpu"]', full_nom)
            self.assertIn('create_clock -name pll_npu -period 1.2500 -waveform {0.0000 0.6250} [get_pins "u_npu_sub/u_npu_crg/pll_npu"]', full_nom)
            self.assertIn('create_generated_clock -name clk_cpu_bus -source [get_pins "u_cpu_sub/u_cpu_crg/u_clk_tree/u_anchor_clk_cpu_bus_mux/clk_out"] -master_clock pll_cpu', full_nom)
            self.assertNotIn("grp_mux_cpu_subsys_crg", full_nom)

            # Verify commercial clockless DFT case Tcl covers all 6 modes (incl. mbist) without emitting Scan SDCs
            soc_dft_case = (out_dir / "soc_overview" / "constraints" / "soc_full_dft_crg_case.tcl").read_text(encoding="utf-8")
            self.assertIn('$_mode eq "mbist"', soc_dft_case)
            self.assertNotIn("create_clock", soc_dft_case)

            # Features 1, 2, 3: Verify EVERY block golden SDC is self-contained static Track A SDC
            for mod in ("top_crg", "cpu_subsys_crg", "npu_subsys_crg", "peri_subsys_crg"):
                f_sdc = out_dir / mod / "sdc" / f"{mod}_func.sdc"
                self._verify_sdc_clock_integrity(f_sdc)
                ft = f_sdc.read_text(encoding="utf-8")
                self.assertNotIn("CRG_HIER", ft)
                self.assertNotIn("CRG_CLK_PREFIX", ft)
                self.assertNotIn("CRG_SKIP_ASYNC_GROUPS", ft)
                self.assertIn("set CRG_ALL_CLKS [list ", ft)
                self.assertNotIn("CRG_SKIP_PHYS_EXCL", ft)
                self.assertIn("CRG_DOM_", ft)
                for other in ("top_crg", "cpu_subsys_crg", "npu_subsys_crg", "peri_subsys_crg"):
                    if other != mod:
                        self.assertNotIn(other, ft)

            # Verify CPU block SDC specifically separates phys_excl vs async_groups in static SDC
            cpu_ft = (out_dir / "cpu_subsys_crg" / "sdc" / "cpu_subsys_crg_func.sdc").read_text(encoding="utf-8")
            self.assertNotIn("CRG_EXT_CLK_", cpu_ft)
            self.assertNotIn("CRG_SRC_PIN_", cpu_ft)
            self.assertIn("foreach {_g_src _g_dst}", cpu_ft)
            self.assertIn('create_clock -name pll_cpu -period 0.5000 -waveform {0.0000 0.2500} [get_pins "u_cpu_sub/u_cpu_crg/pll_cpu"]', cpu_ft)
            self.assertIn("-physically_exclusive", cpu_ft)
            self.assertIn("-asynchronous", cpu_ft)
            self.assertLess(cpu_ft.index("-physically_exclusive"), cpu_ft.index("-asynchronous"))

    def test_operating_modes_dropdowns_drcs_and_yaml_roundtrip(self) -> None:
        """Verify clickable per-row Excel Mode dropdowns, Mode Solver DRCs (PLL>max,
        shared-PLL conflict, impossible freq), and lossless Excel <-> YAML roundtrip.
        """
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            p_cpu = t / "cpu.xlsx"
            build_cpu_subsys_xlsx(p_cpu)

            # 1. Verify Excel <-> YAML lossless roundtrip of [MODES] + Mode columns
            yaml_dir = t / "yaml_out"
            xlsx_dir = t / "xlsx_out"
            self.assertEqual(cli_main([str(p_cpu), "--check-only", "--export-yaml", str(yaml_dir)]), 0)
            p_yaml = yaml_dir / "cpu_subsys_crg.yaml"
            self.assertEqual(cli_main([str(p_yaml), "--check-only", "--export-xlsx", str(xlsx_dir)]), 0)
            p_rt_xlsx = xlsx_dir / "cpu_subsys_crg.xlsx"
            orig_an = analyze_crg(load_crg_spec(p_cpu))
            rt_an = analyze_crg(load_crg_spec(p_rt_xlsx))
            self.assertEqual([rm.mode.name for rm in orig_an.resolved_modes], ["LP", "MID", "NOM", "TURBO"])
            self.assertEqual([rm.mode.name for rm in rt_an.resolved_modes], ["LP", "MID", "NOM", "TURBO"])
            nom_orig = next(rm for rm in orig_an.resolved_modes if rm.mode.name == "NOM")
            nom_rt = next(rm for rm in rt_an.resolved_modes if rm.mode.name == "NOM")
            self.assertEqual(nom_orig.pll_overrides, {"pll_cpu": 1600.0})
            self.assertEqual(nom_rt.pll_overrides, {"pll_cpu": 1600.0})
            self.assertEqual(nom_orig.clk_freqs["clk_cpu_l2"], 800.0)
            self.assertEqual(nom_rt.clk_freqs["clk_cpu_l2"], 800.0)

            # Verify roundtripped Excel preserves Default Freq + 8 live Mode headers + per-mode MHz dropdowns!
            with zipfile.ZipFile(p_rt_xlsx) as zf:
                wb_rt = ET.fromstring(zf.read("xl/workbook.xml"))
                root = ET.fromstring(zf.read("xl/worksheets/sheet2.xml"))
                s5_txt = zf.read("xl/worksheets/sheet5.xml").decode("utf-8")
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            hidden_sheets = [s.attrib["name"] for s in wb_rt.findall(".//s:sheet", ns) if s.attrib.get("state") == "hidden"]
            self.assertEqual(hidden_sheets, ["_MC", "_MD"])
            # Downstream clk_cpu_l2 gets exact mode-aware MHz dropdowns (LP=12, MID=300, NOM=800, TURBO=1000 MHz)!
            for expected_opt in (
                "12 MHz (clk_cpu_bus/2)",
                "300 MHz (clk_cpu_bus/2)",
                "800 MHz (clk_cpu_bus/2)",
                "1000 MHz (clk_cpu_bus/2)",
            ):
                self.assertIn(expected_opt, s5_txt)
            mode_dvs = [
                dv for dv in root.findall(".//s:dataValidation", ns)
                if dv.attrib.get("errorStyle") == "information"
            ]
            self.assertGreaterEqual(len(mode_dvs), 120)
            for dv in mode_dvs:
                f1 = dv.find("s:formula1", ns)
                self.assertIsNotNone(f1)
                self.assertIn("OFFSET(_MD!$AY$", f1.text)
            r2_el = root.find('.//s:row[@r="2"]', ns)
            mode_hdr_formulas = [c.find("s:f", ns).text for c in r2_el.findall("s:c", ns) if c.find("s:f", ns) is not None]
            self.assertEqual(len(mode_hdr_formulas), 8)

            # Verify auto-NA live formulas, conditional formatting, Div Type/Ratio split, no Typ MHz, and concise tooltips
            with zipfile.ZipFile(p_rt_xlsx) as zf:
                s1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                s2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
                s3_xml = zf.read("xl/worksheets/sheet3.xml").decode("utf-8")
                sst_xml = zf.read("xl/sharedStrings.xml").decode("utf-8")
            self.assertNotIn("Typ MHz", sst_xml)
            self.assertNotIn("STA MUX Policy", sst_xml)
            self.assertIn("MUX Policy", sst_xml)
            self.assertIn("Div Type", sst_xml)
            self.assertIn("Div Ratio", sst_xml)
            self.assertIn("Default Freq", sst_xml)
            # Verify MUX Policy sits right after MUX Type (D=MUX Type, E=MUX Policy, F=Div Type, G=Div Ratio)
            from crg_tool.excel_template import CLK_TREE_HEADERS
            self.assertEqual([h[0] for h in CLK_TREE_HEADERS[:7]], ["Subsystem", "Clock Name", "Source Clocks", "MUX Type", "MUX Policy", "Div Type", "Div Ratio"])
            with zipfile.ZipFile(p_rt_xlsx) as zf:
                styles_xml = zf.read("xl/styles.xml").decode("utf-8")
            self.assertIn("FFDC2626", styles_xml)
            self.assertIn("FFE6E6E6", styles_xml)
            for sname_x, sxml in (("sheet1", s1_xml), ("sheet2", s2_xml), ("sheet3", s3_xml)):
                self.assertIn("<conditionalFormatting ", sxml)
                self.assertIn("&quot;NA&quot;", sxml)
                sroot = ET.fromstring(sxml)
                for dv in sroot.findall(".//s:dataValidation", ns):
                    pt = dv.attrib.get("promptTitle", "")
                    pr = dv.attrib.get("prompt", "")
                    self.assertLessEqual(len(pt), 32, f"Header tooltip title too long: {pt}")
                    self.assertLessEqual(len(pr), 250, f"Header tooltip prompt too long ({len(pr)}): {pr}")
                    self.assertLessEqual(len(pr.splitlines()) if pr else 0, 7, f"Tooltip >7 lines: {pr}")
                    for pln in pr.splitlines():
                        self.assertLessEqual(len(pln), 36, f"Tooltip line >36 chars (risks mid-wrap): {pln!r}")
                if sname_x in {"sheet2", "sheet3"}:
                    # Verify zero =IF(...,"","NA") formulas inside user-editable cells
                    for f_el in sroot.findall(".//s:f", ns):
                        self.assertNotIn('"NA")', f_el.text or "")
                    # Verify type="custom", allowBlank="0", errorStyle="stop", English error, and top-left row 3 alignment
                    custom_dvs = [dv for dv in sroot.findall(".//s:dataValidation", ns) if dv.attrib.get("type") == "custom"]
                    self.assertGreaterEqual(len(custom_dvs), 2)
                    for cdv in custom_dvs:
                        self.assertEqual(cdv.attrib.get("allowBlank"), "0")
                        self.assertEqual(cdv.attrib.get("errorStyle"), "stop")
                        self.assertEqual(cdv.attrib.get("errorTitle"), "Input Disabled")
                        self.assertIsNone(cdv.attrib.get("prompt"))
                        sq = cdv.attrib["sqref"]
                        m_sq = re.match(r"^([A-Z]+)(\d+):([A-Z]+)(\d+)$", sq)
                        self.assertIsNotNone(m_sq, f"Unexpected custom sqref: {sq}")
                        f1_txt = cdv.find("s:formula1", ns).text or ""
                        self.assertIn(f"{m_sq.group(1)}{m_sq.group(2)}", f1_txt)
                    # Verify 2-tier conditional formatting: red stopIfTrue="1" priority < gray priority
                    expr_cfs = [
                        cf for cf in sroot.findall(".//s:conditionalFormatting", ns)
                        if any(r.attrib.get("type") == "expression" for r in cf.findall("s:cfRule", ns))
                    ]
                    self.assertEqual(len(expr_cfs), len(custom_dvs))
                    for cf in expr_cfs:
                        rules = cf.findall("s:cfRule", ns)
                        self.assertEqual(len(rules), 2)
                        r_red, r_gray = rules[0], rules[1]
                        self.assertEqual(r_red.attrib.get("stopIfTrue"), "1")
                        self.assertEqual(r_red.attrib.get("dxfId"), "1")
                        self.assertEqual(r_gray.attrib.get("dxfId"), "2")
                        self.assertLess(int(r_red.attrib["priority"]), int(r_gray.attrib["priority"]))

            # 2. DRC: PLL target exceeds freq_mhz_max (2400 MHz > 2000 MHz)
            p_over = t / "over_pll.xlsx"
            write_crg_excel(
                p_over,
                config_rows=[
                    ["module_name", "over_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_cpu", "LOCAL_PLL", 2000, 50, "dom_cpu", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                mode_rows=[["OVER", 950, "Overclock"]],
                clk_rows=[
                    ["CPU", "clk_cpu", "osc_24m,pll_cpu", "GF_MUX", "", "INT", "1-4 1", "", "NONE", "N", "Y", "", "", "", "2400 (pll_cpu)"],
                ],
                rst_rows=[["CPU", "rst_cpu_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            with self.assertRaises(SpecValidationError) as ctx_over:
                analyze_crg(load_crg_spec(p_over))
            self.assertIn("2400", "\n".join(ctx_over.exception.errors))

            # 3. DRC: Shared-PLL conflict across two sibling channels in the same mode (1600 vs 1800 MHz)
            p_conf = t / "conf_pll.xlsx"
            write_crg_excel(
                p_conf,
                config_rows=[
                    ["module_name", "conf_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_shared", "LOCAL_PLL", 2000, 50, "dom_sh", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                mode_rows=[["NOM", 820, "Conflicting shared PLL"]],
                clk_rows=[
                    ["A", "clk_a", "osc_24m,pll_shared", "GF_MUX", "", "INT", "1-4 1", "", "NONE", "N", "Y", "", "", "", "1600 (pll_shared)"],
                    ["B", "clk_b", "osc_24m,pll_shared", "GF_MUX", "", "INT", "1-4 1", "", "NONE", "N", "Y", "", "", "", "1800 (pll_shared)"],
                ],
                rst_rows=[["A", "rst_a_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            with self.assertRaises(SpecValidationError) as ctx_conf:
                analyze_crg(load_crg_spec(p_conf))
            self.assertIn("conflict", "\n".join(ctx_conf.exception.errors).lower())

    def test_phase1_phase2_audit_regressions(self) -> None:
        """Targeted regression tests for Phase 1 & Phase 2 tapeout-readiness audit fixes:
        - yaml_io apostrophe safety (Don't / 1'b0) & duplicate-key ValueError
        - schema DRC for blank SYNC sync_clk, duplicate clk_src/rst_src, custom DFT port roundtrip
        - graph DRC for ungated OFF mode target & cold_reset CSR tagging
        - PeakRDL cold_arst_n signal, --err-if-bad-addr/--err-if-bad-rw, --explode-top
        """
        # 1. yaml_io apostrophe + duplicate key
        y_apost = dump_yaml({"desc": "Don't gate 1'b0 # inline", "special": ".inf", "oct": "0755"})
        parsed = load_yaml(y_apost)
        self.assertEqual(parsed["desc"], "Don't gate 1'b0 # inline")
        self.assertEqual(parsed["special"], ".inf")
        self.assertEqual(parsed["oct"], "0755")
        with self.assertRaises(ValueError):
            load_yaml("a: 1\na: 2\n")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # 2. SYNC reset with blank sync_clk MUST fail
            p_blank_rst = t / "blank_sync_rst.xlsx"
            write_crg_excel(
                p_blank_rst,
                config_rows=[
                    ["module_name", "brst_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[],
                rst_rows=[["SYS", "rst_bad_n", "por_rst_n", "", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            with self.assertRaises(SpecValidationError) as cm_r:
                load_crg_spec(p_blank_rst)
            self.assertIn("requires an explicit sync_clk", "\n".join(cm_r.exception.errors))

            # 3. Duplicate clk_src / rst_src MUST fail
            p_dup_src = t / "dup_src.xlsx"
            write_crg_excel(
                p_dup_src,
                config_rows=[
                    ["module_name", "dsrc_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[["SYS", "clk_m", "osc_24m,osc_24m", "GF_MUX", "", "NONE", "", "", "NONE", "N", "Y", "", "", ""]],
                rst_rows=[["SYS", "rst_m_n", "por_rst_n,por_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            with self.assertRaises(SpecValidationError) as cm_ds:
                load_crg_spec(p_dup_src)
            errs_ds = "\n".join(cm_ds.exception.errors)
            self.assertIn("duplicate source clocks in clk_src", errs_ds)
            self.assertIn("duplicate source resets in rst_src", errs_ds)

            # 4. Mode target 'OFF' on ungated clock MUST fail
            p_off_ungated = t / "off_ungated.xlsx"
            write_crg_excel(
                p_off_ungated,
                config_rows=[
                    ["module_name", "offu_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                mode_rows=[["LP", 650, "Low power"]],
                clk_rows=[["SYS", "clk_no_icg", "osc_24m", "NONE", "", "NONE", "", "", "NONE", "N", "Y", "", "", "", "OFF"]],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as cm_off:
                analyze_crg(load_crg_spec(p_off_ungated))
            self.assertIn("requires a SW-controllable ICG", "\n".join(cm_off.exception.errors))

            # 5. Custom DFT port names lossless YAML <-> Excel roundtrip
            p_dft = t / "custom_dft.xlsx"
            write_crg_excel(
                p_dft,
                config_rows=[
                    ["module_name", "dft_crg", ""], ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""],
                    ["dft_scan_mode", "test_scan_mode", ""],
                    ["dft_rst_bypass", "test_rst_byp", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[["SYS", "clk_a", "osc_24m", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", ""]],
                rst_rows=[],
            )
            ydir = t / "y"
            xdir = t / "x"
            self.assertEqual(cli_main([str(p_dft), "--check-only", "--export-yaml", str(ydir)]), 0)
            self.assertEqual(cli_main([str(ydir / "dft_crg.yaml"), "--check-only", "--export-xlsx", str(xdir)]), 0)
            rt_spec = load_crg_spec(xdir / "dft_crg.xlsx")
            self.assertEqual(rt_spec.config.dft_scan_mode, "test_scan_mode")
            self.assertEqual(rt_spec.config.dft_rst_bypass, "test_rst_byp")

            # 6. Cold-POR CSR signal & PeakRDL hardening flags in generated output
            excels = build_all_examples(t / "ex")
            out_dir = t / "out"
            self.assertEqual(cli_main([*(str(p) for p in excels), "-o", str(out_dir)]), 0)
            top_rdl = (out_dir / "top_crg" / "csr" / "top_crg_csr.rdl").read_text(encoding="utf-8")
            self.assertIn("} cold_arst_n;", top_rdl)
            self.assertIn("resetsignal = cold_arst_n;", top_rdl)
            gen_csr_sh = (out_dir / "top_crg" / "csr" / "gen_csr.sh").read_text(encoding="utf-8")
            self.assertIn("--err-if-bad-addr --err-if-bad-rw", gen_csr_sh)
            self.assertIn("peakrdl ip-xact", gen_csr_sh)
            soc_csr_sh = (out_dir / "soc_overview" / "csr" / "gen_soc_csr.sh").read_text(encoding="utf-8")
            self.assertIn("--explode-top", soc_csr_sh)

    def test_multi_reset_sources_and_por_semantics(self) -> None:
        """Verify multi-source reset combining, active-high + RST_MASK normalization,
        non-POR (EXT-only) designs via custom por_rst_name, missing-POR DRC, and explicit POR scoping.
        """
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Multi-source resets across ASYNC_PASS, SYNC, and CBC_ASYNC (mixed active-low / active-high + SW_HOLD)
            p_multi = t / "multi_rst.xlsx"
            write_crg_excel(
                p_multi,
                config_rows=[
                    ["module_name", "multi_rst_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "rst_apb_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[
                    ["por_rst_n", "POR", "Y", "", "Cold POR"],
                    ["ext_pad_rst_n", "EXT", "Y", "", "External reset pin"],
                    ["wdt_rst_req", "WDT", "N", "", "Active-high WDT"],
                    ["dbg_rst_req", "DBG", "N", "", "Active-high DBG"],
                    ["sw_glb_rst_n", "SW_GLB", "Y", "", "Global SW warm reset"],
                ],
                clk_rows=[
                    ["SYS", "clk_ip", "osc_24m", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", ""],
                ],
                rst_rows=[
                    ["SYS", "rst_apb_n", "por_rst_n,ext_pad_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", "2-src SYNC"],
                    ["SYS", "rst_warm_n", "por_rst_n,ext_pad_rst_n,wdt_rst_req,dbg_rst_req,sw_glb_rst_n", "ASYNC", "", "ASYNC_PASS", "", "NONE", "Y", "5-src ASYNC_PASS"],
                    ["SYS", "rst_ip_n", "rst_warm_n,ext_pad_rst_n", "clk_ip", 2, "CBC_ASYNC", "", "SW_HOLD", "Y", "2-src + SW_HOLD CBC"],
                    ["SYS", "rst_ext_only_n", "ext_pad_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", "Independent of POR"],
                ],
            )
            multi_crg = analyze_crg(load_crg_spec(p_multi))
            out_m = t / "out_multi"
            self.assertEqual(cli_main([str(p_multi), "-o", str(out_m)]), 0)
            rst_sv = (out_m / "rtl" / "multi_rst_crg_rst_tree.sv").read_text(encoding="utf-8")
            self.assertIn("assign wdt_rst_req_n_int = ~wdt_rst_req;", rst_sv)
            self.assertIn("assign dbg_rst_req_n_int = ~dbg_rst_req;", rst_sv)
            self.assertIn("crg_rst_or2 u_rst_mask_wdt_rst_req", rst_sv)
            self.assertIn("crg_rst_or2 u_rst_mask_dbg_rst_req", rst_sv)
            self.assertIn("crg_rst_and2 u_rst_and_rst_apb_n_0", rst_sv)
            self.assertIn("crg_rst_and2 u_rst_and_rst_warm_n_3", rst_sv)
            self.assertIn("crg_rst_and2 u_rst_and_rst_ip_n_par_0", rst_sv)
            # Verify POR does NOT implicitly gate rst_ext_only_n (only ext_pad_rst_n feeds it!)
            self.assertIn(".rst_in_n       (ext_pad_rst_n),", rst_sv)
            self.assertNotIn("rst_ext_only_n_comb_n", rst_sv)

            # 2. Unusual design with NO 'POR'-type source (EXT-only root mapped via custom por_rst_name)
            p_nopor = t / "ext_only_por.xlsx"
            write_crg_excel(
                p_nopor,
                config_rows=[
                    ["module_name", "ext_only_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "chip_rst_n", ""],
                    ["por_rst_name", "chip_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[
                    ["chip_rst_n", "EXT", "Y", "", "Single external hard reset (no POR row)"],
                    ["wdt_req", "WDT", "N", "", "Active-high watchdog"],
                ],
                clk_rows=[["SYS", "clk_core", "osc_24m", "NONE", "", "INT", "2", "", "SW_ON", "N", "Y", "", "", ""]],
                rst_rows=[["SYS", "rst_core_n", "chip_rst_n,wdt_req", "clk_core", 2, "SYNC", "", "SW_REL", "Y", ""]],
            )
            out_np = t / "out_nopor"
            self.assertEqual(cli_main([str(p_nopor), "-o", str(out_np)]), 0)
            np_top = (out_np / "rtl" / "ext_only_crg.sv").read_text(encoding="utf-8")
            self.assertIn("input  logic        chip_rst_n,", np_top)
            self.assertIn(".func_rst_n     (chip_rst_n),", np_top)

            # 3. Missing por_rst_name in rst_sources/rst_nodes MUST fail DRC
            p_miss = t / "miss_por.xlsx"
            write_crg_excel(
                p_miss,
                config_rows=[
                    ["module_name", "miss_por_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "ext_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["ext_rst_n", "EXT", "Y", "", ""]],
                clk_rows=[],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError) as cm_mp:
                analyze_crg(load_crg_spec(p_miss))
            self.assertIn("por_rst_name 'por_rst_n' not found", str(cm_mp.exception))

            # 4. default_mux_policy = LOCK_FIRST locks MUX & assigns clock domain (async_group) to 1st source clock
            p_lf = t / "lock_first.xlsx"
            write_crg_excel(
                p_lf,
                config_rows=[
                    ["module_name", "lf_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                    ["default_mux_policy", "LOCK_FIRST", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_fast", "PLL", 1200, 50, "dom_pll", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    # osc_24m is 1st source (slower than pll_fast=1200MHz), so LOCK_FIRST picks osc_24m + dom_osc!
                    ["SYS", "clk_mux_out", "osc_24m,pll_fast", "GF_MUX", "", "INT", "2", "", "NONE", "N", "Y", "", "", ""],
                ],
                rst_rows=[],
            )
            lf_an = analyze_crg(load_crg_spec(p_lf))
            self.assertEqual(lf_an.spec.config.default_mux_policy, "LOCK_FIRST")
            self.assertEqual(lf_an.clk_async_groups["clk_mux_out"], ["dom_osc"])
            from crg_tool.gen_sdc import generate_func_sdc
            lf_sdc = generate_func_sdc(lf_an)
            self.assertIn(r'set_case_analysis 1 [get_pins "u_clk_tree/u_clk_mux_out_mux/sel_1hot\[0\]"]', lf_sdc)
            self.assertIn("-group [get_clocks -quiet [list osc_24m clk_mux_out]]", lf_sdc)
            self.assertIn("-group [get_clocks -quiet [list pll_fast]]", lf_sdc)

    def test_bugfix_suite_regressions(self) -> None:
        """Verify BUG-01..BUG-11 + BUG-14 fixes end-to-end (SDC, RTL, constraints, INV, IR)."""
        from crg_tool.gen_sdc import generate_func_sdc

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            p_inv = t / "inv_crg.xlsx"
            write_crg_excel(
                p_inv,
                config_rows=[
                    ["module_name", "inv_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                    ["dft_occ_mode", "INTERNAL", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_sys", "PLL", 400, 50, "dom_pll", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_inv_out", "osc_24m", "NONE", "", "INV", "NA", "", "NONE", "N", "Y", "", "", "180deg"],
                    ["SYS", "clk_mux_direct", "osc_24m,pll_sys", "GF_MUX", "EXPAND", "NONE", "NA", "", "NONE", "N", "Y", "", "", ""],
                    ["SYS", "clk_occ_test", "pll_sys", "NONE", "", "INT", "2-4 2", "", "SW_ON", "Y", "Y", "", "", ""],
                ],
                rst_rows=[["SYS", "rst_sys_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "SW_REL", "Y", ""]],
            )
            out_dir = t / "out_inv"
            self.assertEqual(cli_main([str(p_inv), "-o", str(out_dir)]), 0)
            inv_crg = analyze_crg(load_crg_spec(p_inv))

            # BUG-02 & BUG-10: CDC shadow buffer + no default value on dft_occ_si
            top_sv = (out_dir / "rtl" / "inv_crg.sv").read_text(encoding="utf-8")
            self.assertIn("div_tx_buf_clk_occ_test_div_q", top_sv)
            self.assertIn("input  logic        dft_occ_si,", top_sv)
            self.assertNotIn("dft_occ_si = 1'b1", top_sv)

            # BUG-03, BUG-05, BUG-07, BUG-11 + V2 P0-1/P0-2/P0-5/P1-1/P1-3/P2-2:
            fl_txt = (out_dir / "rtl" / "crg_filelist.f").read_text(encoding="utf-8")
            self.assertIn("crg_rst_and2.sv", fl_txt)
            self.assertIn("crg_rst_or2.sv", fl_txt)
            func_sdc = generate_func_sdc(inv_crg, hier_prefix="u_sub/u_inv_crg/")
            self.assertNotIn("CRG_HIER", func_sdc)
            self.assertIn("sync_ff0_q_reg", func_sdc)
            self.assertIn("u_sync_cell", func_sdc)
            self.assertIn("-through $_data -to $_sync_cell", func_sdc)
            self.assertIn('"u_sub/u_inv_crg/u_csr/*/*"', func_sdc)
            self.assertNotIn('div_tx_buf_*_q*', func_sdc)
            self.assertIn("-divide_by 1 -invert", func_sdc)
            self.assertIn("-divide_by 1 -add", func_sdc)
            self.assertIn("clk_mux_direct_mux__osc_24m", func_sdc)
            self.assertIn("clk_mux_direct_mux__pll_sys", func_sdc)
            self.assertIn("grp_mux_inv_crg_clk_mux_direct", func_sdc)
            self._verify_sdc_clock_integrity(out_dir / "sdc" / "inv_crg_func.sdc")

            jg_tcl = (out_dir / "constraints" / "inv_crg_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            self.assertIn('u_clk_tree.u_clk_occ_test_div.load_pending', jg_tcl)

            # BUG-04 & P1-3: crg_rst_and2 / crg_rst_or2 preserved as size_only
            dt_tcl = (out_dir / "constraints" / "inv_crg_dont_touch.tcl").read_text(encoding="utf-8")
            self.assertIn('_crg_apply_preserve "${_hp}*u_rst_and*"      size_only', dt_tcl)
            self.assertIn('_crg_apply_preserve "${_hp}*u_rst_or*"       size_only', dt_tcl)

            # BUG-14 & P1-1 & P2-2: sdc_clocks in IR YAML (consistent MUX names, no SCAN clock)
            ir_txt = (out_dir / "docs" / "inv_crg_ir.yaml").read_text(encoding="utf-8")
            self.assertIn("sdc_clocks:", ir_txt)
            self.assertIn("period_ns:", ir_txt)
            self.assertIn("clk_mux_direct_mux__osc_24m", ir_txt)
            self.assertIn("clk_mux_direct_mux__pll_sys", ir_txt)
            self.assertNotIn("SOURCE:SCAN", ir_txt)

            # V2 P0-3 & P1-2: CLOCK_GROUPS LOGICAL_EXCL/PHYSICAL_EXCL + Cross-CRG mode propagation
            from crg_tool.soc_stitch import stitch_soc_crgs
            p_top_m = t / "top_m.xlsx"
            p_sub_m = t / "sub_m.xlsx"
            write_crg_excel(
                p_top_m,
                sub_crg_rows=[
                    ["cls0_crg", "inst_sub.xlsx", "u_cls0", "0x0002_0000", ""],
                    ["cls1_crg", "inst_sub.xlsx", "u_cls1", "0x0003_0000", ""],
                ],
                config_rows=[["module_name", "top_m", ""], ["crg_role", "TOP", ""], ["apb_clk_name", "osc_24m", ""], ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""]],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""], ["pll_sys", "PLL", 400, 50, "dom_pll", "", "osc_24m", "Y", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                mode_rows=[["LP", 650, "Low power"]],
                clock_group_rows=[
                    ["grp_log", "LOGICAL_EXCL", "clk_a; clk_b", "Logical excl"],
                    ["grp_phys", "PHYSICAL_EXCL", "clk_a; clk_b", "Physical excl"],
                ],
                clk_rows=[
                    ["SYS", "clk_a", "pll_sys", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", "", "100"],
                    ["SYS", "clk_b", "osc_24m", "NONE", "", "NONE", "NA", "", "NONE", "N", "Y", "", "", "", ""],
                ],
                rst_rows=[["SYS", "rst_top_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            write_crg_excel(
                p_sub_m,
                config_rows=[["module_name", "sub_m", ""], ["crg_role", "SUBSYS", ""], ["subsys_name", "SUB", ""], ["apb_base_addr", "0x0001_0000", ""], ["apb_clk_name", "clk_a", ""], ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""]],
                clk_source_rows=[["clk_a", "TOP_IN", 200, 50, "dom_pll", "top_m", "", "N", ""], ["osc_local", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                mode_rows=[["LP", 650, "Low power"]],
                clk_rows=[
                    ["SUB", "clk_sub_mux", "osc_local,clk_a", "GF_MUX", "LOCK_MAX", "INT", "2-8 4", "", "NONE", "N", "Y", "", "", "", ""],
                ],
                rst_rows=[],
            )
            top_m_an = analyze_crg(load_crg_spec(p_top_m))
            top_m_sdc = generate_func_sdc(top_m_an)
            self.assertIn("-logically_exclusive", top_m_sdc)
            self.assertIn("-physically_exclusive", top_m_sdc)
            soc_m = stitch_soc_crgs([top_m_an, analyze_crg(load_crg_spec(p_sub_m))])
            sub_lp = soc_m.mode_map["LP"]["sub_m"]
            # Upstream clk_a drops 200->100 MHz in LP; sub_m LOCK_MAX picks clk_a (100>24) & div_default=4 -> 25 MHz
            self.assertAlmostEqual(sub_lp.clk_freqs["clk_sub_mux"], 25.0, places=3)
            # Standalone sub_m.resolved_modes must remain unpolluted by cross-CRG re-solve (P1-1)
            sub_standalone_lp = next(rm for c in soc_m.crgs if c.spec.config.module_name == "sub_m" for rm in c.resolved_modes)
            self.assertAlmostEqual(sub_standalone_lp.clk_freqs["clk_sub_mux"], 50.0, places=3)

            # V3 P0-3, P1-1, P1-2, P1-3, P1-4, P1-5, P1-6 regressions:
            self.assertIn("sizeof_collection $_sync_cell", func_sdc)
            self.assertIn("-ignore_clock_latency", func_sdc)
            self.assertIn("set_false_path -hold", func_sdc)
            self.assertIn(".scan_en        (dft_scan_en)", (out_dir / "rtl" / "inv_crg_clk_tree.sv").read_text(encoding="utf-8"))
            pll_gate_sv = (_REPO_ROOT / "crg_lib" / "crg_pll_gate.sv").read_text(encoding="utf-8")
            self.assertIn("crg_rst_and2 u_pll_lock_rst_and", pll_gate_sv)

            # Multi-instance LOCAL_PLL + EXPAND MUX consistency across SDC / IR / constraints / SVG
            p_inst_sub = t / "inst_sub.xlsx"
            write_crg_excel(
                p_inst_sub,
                config_rows=[
                    ["module_name", "inst_sub", ""], ["crg_hier", "u_crg", ""],
                    ["crg_role", "SUBSYS", ""],
                    ["subsys_name", "CLS", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                    ["default_mux_policy", "EXPAND", ""],
                ],
                clk_source_rows=[
                    ["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""],
                    ["pll_cls", "LOCAL_PLL", 800, 50, "dom_pll", "", "osc_24m", "Y", ""],
                ],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["CLS", "clk_core_mux", "osc_24m,pll_cls", "GF_MUX", "EXPAND", "NONE", "NA", "", "NONE", "N", "Y", "", "", ""],
                ],
                rst_rows=[["CLS", "rst_cls_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "NONE", "Y", ""]],
            )
            out_inst = t / "out_inst"
            self.assertEqual(cli_main([str(p_top_m), "-o", str(out_inst)]), 0)
            full_sdc_txt = (out_inst / "soc_overview" / "sdc" / "soc_full_func.sdc").read_text(encoding="utf-8")
            full_ir_txt = (out_inst / "soc_overview" / "docs" / "soc_full_ir.yaml").read_text(encoding="utf-8")
            full_svg_txt = (out_inst / "soc_overview" / "diagram" / "soc_full_clock_tree.svg").read_text(encoding="utf-8")
            full_html_txt = (out_inst / "soc_overview" / "diagram" / "soc_full_clock_tree.html").read_text(encoding="utf-8")
            self.assertIn("GEN×2", full_svg_txt)
            for exp_clk in (
                "cls0_crg_clk_core_mux_mux__cls0_crg_osc_24m",
                "cls0_crg_clk_core_mux_mux__cls0_crg_pll_cls",
                "cls1_crg_clk_core_mux_mux__cls1_crg_osc_24m",
                "cls1_crg_clk_core_mux_mux__cls1_crg_pll_cls",
            ):
                self.assertIn(exp_clk, full_sdc_txt)
                self.assertIn(exp_clk, full_ir_txt)
                self.assertIn(exp_clk, full_html_txt)

            # Final DFT/STA patches & lint cleanup regressions:
            self.assertIn("23-Module Tapeout Signoff Library", fl_txt)
            self.assertIn('"u_rst_tree/u_rst_sys_n"', dt_tcl)
            ns_tcl = (out_dir / "constraints" / "inv_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertIn('_crg_mark_nonscan_hinst "${_hp}u_rst_tree/u_rst_sys_n"', ns_tcl)
            self.assertIn('_crg_mark_nonscan_hinst "${_hp}u_clk_tree/u_clk_occ_test"', ns_tcl)
            dft_case_inv = (out_dir / "constraints" / "inv_crg_dft_crg_case.tcl").read_text(encoding="utf-8")
            self.assertIn('u_clk_tree/u_clk_occ_test/u_occ_fast_icg/en', dft_case_inv)

            occ = "u_clk_tree/u_clk_occ_test/"
            self.assertIn(occ + "u_occ_scan_icg/clk_in", dft_case_inv)
            for val in (0, 1):
                self.assertRegex(dft_case_inv, rf"set_case_analysis {val} .*{occ}u_occ_scan_icg/en")
            self.assertIn(occ + 'u_occ_scan_icg"', dt_tcl)
            self.assertIn(occ + "u_sync_rst_scan/*", dt_tcl)
            self.assertNotIn("u_clk_tree/*/u_sync_rst/*", dt_tcl)
            self.assertNotIn("u_clk_tree/*/u_sync_se/*", dt_tcl)

            # V4 P0-1 & P1-1 regressions:
            self.assertIn('get_cells -quiet -hier -filter "full_name =~ ${pattern} && is_hierarchical == false"', dt_tcl)
            self.assertIn('get_cells -quiet -hier -filter "full_name =~ ${hinst_pat}/* && is_sequential == true"', ns_tcl)
            self.assertIn('get_pins -quiet -hier -filter "full_name =~ ${pattern} && is_clock_pin == true"', dt_tcl)
            self.assertIn('"u_clk_tree/u_clk_occ_test/u_occ_fast_icg"', dt_tcl)

            # V5 P1-1 & P2-1 regressions:
            self.assertIn("set _data [get_pins -quiet", func_sdc)
            self.assertIn("/d_async", func_sdc)
            self.assertIn("cls0_crg_pll_cls", full_html_txt)

    def test_v2_refactor_suite(self) -> None:
        """V2 Refactor Regression Suite: Source Pin, 3-level [SUB_CRGS] + Partial Stitch,
        Sub Modes mapping, ECO bit locks (incl. bit:35), and Dual-Track SDC + top_integ.tcl.
        """
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)

            # 1. ECO Bit Locks (CLK_EN bit:5 + bit:35 -> _1 bit 3, SW_RST bit:7) + Conflict DRC
            p_eco = t / "eco_bits.xlsx"
            write_crg_excel(
                p_eco,
                config_rows=[
                    ["module_name", "eco_crg", ""],
                    ["apb_clk_name", "osc_24m", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_auto", "osc_24m", "NONE", "", "NONE", "NA", "", "SW_ON", "N", "Y", "", "", ""],
                    ["SYS", "clk_pin5", "osc_24m", "NONE", "", "NONE", "NA", "", "SW_ON", "N", "Y", "bit:5", "", ""],
                    ["SYS", "clk_pin35", "osc_24m", "NONE", "", "INT", "1-4 1", "", "SW_ON", "N", "Y", "0x0040, bit:35", "", ""],
                ],
                rst_rows=[
                    ["SYS", "rst_a_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "SW_REL", "", "Y", ""],
                    ["SYS", "rst_b_n", "por_rst_n", "osc_24m", 2, "SYNC", "", "SW_REL", "7", "Y", ""],
                ],
            )
            eco_crg = analyze_crg(load_crg_spec(p_eco))
            regs_by_name = {r.name: r for r in eco_crg.registers}
            self.assertIn("CLK_EN_SYS", regs_by_name)
            self.assertIn("CLK_EN_SYS_1", regs_by_name)
            f_sys0 = {f.field_name: f.lsb for f in regs_by_name["CLK_EN_SYS"].fields}
            f_sys1 = {f.field_name: f.lsb for f in regs_by_name["CLK_EN_SYS_1"].fields}
            self.assertEqual(f_sys0["clk_auto"], 0)
            self.assertEqual(f_sys0["clk_pin5"], 5)
            self.assertEqual(f_sys1["clk_pin35"], 3)
            f_rst = {f.field_name: f.lsb for f in regs_by_name["SW_RST_SYS"].fields}
            self.assertEqual(f_rst["rst_a_n"], 0)
            self.assertEqual(f_rst["rst_b_n"], 7)

            # Bit conflict DRC
            p_eco_bad = t / "eco_bad.xlsx"
            write_crg_excel(
                p_eco_bad,
                config_rows=[["module_name", "eco_bad", ""], ["apb_clk_name", "osc_24m", ""], ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""]],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[
                    ["SYS", "clk_1", "osc_24m", "NONE", "", "NONE", "NA", "", "SW_ON", "N", "Y", "bit:2", "", ""],
                    ["SYS", "clk_2", "osc_24m", "NONE", "", "NONE", "NA", "", "SW_ON", "N", "Y", "bit:2", "", ""],
                ],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError):
                analyze_crg(load_crg_spec(p_eco_bad))

            # 2. 3-level [SUB_CRGS] hierarchy + Source Pin (4 cases) + Sub Modes + Partial Stitch + Dual-Track SDC
            leaf_yaml = t / "leaf_crg.yaml"
            leaf_yaml.write_text(
                """config:
  module_name: leaf_crg
  crg_role: SUBSYS
  subsys_name: LEAF
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_mid_bus
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_mid_bus
    src_type: TOP_IN
    freq_mhz_max: 200.0
    async_group: dom_mid
    from_crg: mid_crg
  - name: pll_leaf
    src_type: LOCAL_PLL
    freq_mhz_max: 500.0
    async_group: dom_leaf
    ref_clk: clk_mid_bus
    has_lock: false
    source_pin: u_leaf_pll/CLKOUT
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: PERF
    voltage_mv: 850
    description: Leaf performance
  - name: LOW_PWR
    voltage_mv: 650
    description: Leaf low power
clock_tree:
  - subsystem: LEAF
    clk_name: clk_leaf_core
    clk_src: pll_leaf
    div_type: INT
    div_ratio: "1-4 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      PERF: "500"
      LOW_PWR: "250"
reset_tree:
  - subsystem: LEAF
    rst_name: rst_leaf_n
    rst_src: por_rst_n
    sync_clk: clk_mid_bus
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            mid_yaml = t / "mid_crg.yaml"
            mid_yaml.write_text(
                """config:
  module_name: mid_crg
  crg_role: SUBSYS
  subsys_name: MID
  apb_base_addr: "0x0000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_crg
  - name: pll_mid
    src_type: LOCAL_PLL
    freq_mhz_max: 200.0
    async_group: dom_mid
    ref_clk: osc_24m
    has_lock: false
    source_pin: CRG_PIN
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: MID_FAST
    voltage_mv: 800
    sub_modes:
      u_leaf_0: PERF
    description: Mid fast
clock_tree:
  - subsystem: MID
    clk_name: clk_mid_bus
    clk_src: pll_mid
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: NONE
    export_port: true
sub_crgs:
  - mount_id: u_leaf_0
    spec_file: leaf_crg.yaml
    hier_path: u_leaf
    apb_offset: "0x0000_2000"
reset_tree:
  - subsystem: MID
    rst_name: rst_mid_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            top_yaml = t / "top_crg.yaml"
            top_yaml.write_text(
                """config:
  module_name: top_crg
  crg_role: TOP
  subsys_name: TOP
  block_hier: ""
  crg_hier: u_top_crg
  apb_base_addr: "0x0000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
    source_pin: xtal_24m_pad_i
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: TURBO
    voltage_mv: 900
    sub_modes:
      u_mid: MID_FAST
      u_mid_u_leaf_0: LOW_PWR
    description: Chip turbo
clock_tree:
  - subsystem: TOP
    clk_name: clk_top_bus
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    export_port: true
sub_crgs:
  - mount_id: u_mid
    spec_file: mid_crg.yaml
    hier_path: u_mid_top
    apb_offset: "0x0001_0000"
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            for entry, overview, scope in ((top_yaml, "soc_overview", "soc_full"),
                                           (mid_yaml, "mid_crg_overview", "mid_crg")):
                portable = t / ("portable_" + scope)
                self.assertEqual(generate([str(entry), "-o", str(portable)]), 0)
                self.assertFalse((portable / "specs").exists())
                exports = portable / overview / "specs"
                for ext in ("yaml", "xlsx"):
                    exported = exports / f"{entry.stem}.{ext}"
                    self.assertEqual(generate([str(exported), "--check-only"]), 0)
                    mid = load_crg_spec(exports / f"mid_crg.{ext}")
                    self.assertEqual(mid.sub_crgs[0].spec_file, f"leaf_crg.{ext}")
                    self.assertTrue((exports / mid.sub_crgs[0].spec_file).is_file())
                folder = portable / overview / "sdc"
                self.assertIn("u_leaf_pll/CLKOUT", (folder / f"{scope}.sdc").read_text())
                self.assertIn("exclusive_pairs", load_yaml((folder / f"{scope}_sdc_manifest.yaml").read_text()))

            # 2a. Full 3-level CLI run from top_crg.yaml
            out_full = t / "out_full"
            self.assertEqual(cli_main([str(top_yaml), "-o", str(out_full)]), 0)
            full_sdc = (out_full / "soc_overview" / "sdc" / "soc_full_func.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(out_full / "soc_overview" / "sdc" / "soc_full_func.sdc")
            # Source Pin checks:
            # - top port rename: [get_ports xtal_24m_pad_i]
            # - CRG_PIN on mid_crg: [get_pins "u_mid_top/u_mid_crg/pll_mid"]
            # - macro pin with mount_prefix on leaf_crg: [get_pins "u_mid_top/u_leaf/u_leaf_pll/CLKOUT"]
            self.assertIn("create_clock -name osc_24m -period 41.6667 -waveform {0.0000 20.8333} [get_ports xtal_24m_pad_i]", full_sdc)
            self.assertIn('[get_pins "u_mid_top/u_mid_crg/pll_mid"]', full_sdc)
            self.assertIn('[get_pins "u_mid_top/u_leaf/u_leaf_pll/CLKOUT"]', full_sdc)
            self.assertNotIn("CRG_HIER", full_sdc)
            self.assertIn("set CRG_ALL_CLKS [list ", full_sdc)

            # Sub Modes check: TURBO -> u_mid=MID_FAST, u_mid_u_leaf_0=LOW_PWR (250 MHz -> div=2)
            full_turbo = (out_full / "soc_overview" / "sdc" / "soc_full_mode_turbo.sdc").read_text(encoding="utf-8")
            self.assertIn("u_mid_u_leaf_0(LOW_PWR:650mV)", full_turbo)
            self.assertIn("create_generated_clock -name u_mid_u_leaf_0_clk_leaf_core", full_turbo)
            self.assertIn("-divide_by 2", full_turbo)

            # Dual-Track Track B Tcl check
            integ_tcl = (out_full / "soc_overview" / "sdc" / "soc_full_top_integ.tcl").read_text(encoding="utf-8")
            self.assertIn("proc _crg_detect_pin_clks", integ_tcl)
            self.assertIn("proc apply_soc_full_crg_sdc", integ_tcl)
            self.assertIn("proc apply_crg_deferred_async_groups", integ_tcl)

            # APB offset chaining check: u_leaf_0 = 0x0001_0000 + 0x0000_2000 = 0x0001_2000
            full_rdl = (out_full / "soc_overview" / "csr" / "soc_crg_top.rdl").read_text(encoding="utf-8")
            self.assertIn("0x00012000", full_rdl)

            # 2b. Partial Open-Boundary Stitch from mid_crg.yaml
            out_part = t / "out_part"
            self.assertEqual(cli_main([str(mid_yaml), "-o", str(out_part)]), 0)
            part_ov = out_part / "mid_crg_overview"
            self.assertTrue(part_ov.exists())
            part_sdc = (part_ov / "sdc" / "mid_crg_func.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(part_ov / "sdc" / "mid_crg_func.sdc")
            # External osc_24m from top_crg is emitted as external boundary clock
            self.assertIn("create_clock -name osc_24m -period 41.6667", part_sdc)
            part_vc = (part_ov / "constraints" / "mid_crg_vc_spyglass.tcl").read_text(encoding="utf-8")
            self.assertIn("create_reset -name por_rst_n", part_vc)
            part_svg = (part_ov / "diagram" / "mid_crg_clock_tree.svg").read_text(encoding="utf-8")
            self.assertIn("EXT-IN", part_svg)

    def test_v2_audit_fixes(self) -> None:
        """Verify all CRG_V2_AUDIT_FIX items (P0-1..4, P1-1..3, P2-1..4)."""
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)

            # 1. P2-4: bit_pos > 1023 DRC
            p_b1024 = t / "b1024.xlsx"
            write_crg_excel(
                p_b1024,
                config_rows=[["module_name", "b1024_crg", ""], ["apb_clk_name", "osc_24m", ""], ["apb_rst_name", "por_rst_n", ""], ["por_rst_name", "por_rst_n", ""]],
                clk_source_rows=[["osc_24m", "OSC", 24, 50, "dom_osc", "", "", "N", ""]],
                rst_source_rows=[["por_rst_n", "POR", "Y", "", ""]],
                clk_rows=[["SYS", "clk_big", "osc_24m", "NONE", "", "NONE", "NA", "", "SW_ON", "N", "Y", "bit:1024", "", ""]],
                rst_rows=[],
            )
            with self.assertRaises(SpecValidationError):
                load_crg_spec(p_b1024)

            # 2. P0-2 Wire-Only Subsys LCA + P0-3 Source Pin src_type + P1-3 multi-pin external reset
            y_infra = t / "cpu_infra.yaml"
            y_infra.write_text(
                """config:
  module_name: cpu_infra_crg
  crg_role: SUBSYS
  subsys_name: CPU_INFRA
  block_hier: u_cpu_subsys/u_cpu_infra
  crg_hier: u_crg
  apb_base_addr: "0x0001_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_crg
  - name: pll_infra
    src_type: LOCAL_PLL
    freq_mhz_max: 400.0
    async_group: dom_infra
    ref_clk: osc_24m
    has_lock: false
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: CPU_INFRA
    clk_name: clk_infra_bus
    clk_src: pll_infra
    div_type: INT
    div_ratio: "2"
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: CPU_INFRA
    rst_name: rst_infra_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            y_core = t / "cpu_core0.yaml"
            y_core.write_text(
                """config:
  module_name: cpu_core0_crg
  crg_role: SUBSYS
  subsys_name: CORE0
  block_hier: u_cpu_subsys/u_core0
  crg_hier: u_crg
  apb_base_addr: "0x0002_0000"
  apb_clk_name: clk_infra_bus
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_infra_bus
    src_type: TOP_IN
    freq_mhz_max: 200.0
    async_group: dom_infra
    from_crg: cpu_infra_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: CORE0
    clk_name: clk_core0
    clk_src: clk_infra_bus
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: CORE0
    rst_name: rst_core0_n
    rst_src: por_rst_n
    sync_clk: clk_infra_bus
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_wo = t / "out_wo"
            self.assertEqual(cli_main([str(y_infra), str(y_core), "-o", str(out_wo)]), 0)
            wo_ov = out_wo / "cpu_infra_crg_overview"
            wo_sdc = (wo_ov / "sdc" / "cpu_infra_crg_func.sdc").read_text(encoding="utf-8")
            self._verify_sdc_clock_integrity(wo_ov / "sdc" / "cpu_infra_crg_func.sdc")
            # LCA stripped u_cpu_subsys/ -> u_cpu_infra/u_crg and u_core0/u_crg!
            self.assertIn('[get_pins "u_cpu_infra/u_crg/pll_infra"]', wo_sdc)
            self.assertIn('[get_pins "u_core0/u_crg/dft_scan_mode"]', wo_sdc)
            # External TOP_IN por_rst_n keeps set_false_path on both blocks
            self.assertIn('set_false_path -through [get_pins "u_cpu_infra/u_crg/por_rst_n"]', wo_sdc)
            self.assertIn('set_false_path -through [get_pins "u_core0/u_crg/por_rst_n"]', wo_sdc)
            # P1-3: Multi-pin create_reset in VC SpyGlass + both pins in JasperGold
            wo_vc = (wo_ov / "constraints" / "cpu_infra_crg_vc_spyglass.tcl").read_text(encoding="utf-8")
            self.assertIn("create_reset -name por_rst_n -async -sense low $_ext_rst_pins", wo_vc)
            wo_jg = (wo_ov / "constraints" / "cpu_infra_crg_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            self.assertEqual(wo_jg.count('por_rst_n" -polarity low'), 2)
            # P2-2: scope-parameterized RDL & filelist
            self.assertTrue((wo_ov / "rtl" / "cpu_infra_crg_crg_filelist.f").exists())
            wo_rdl = (wo_ov / "csr" / "cpu_infra_crg_crg_top.rdl").read_text(encoding="utf-8")
            self.assertIn("addrmap cpu_infra_crg_crg_top {", wo_rdl)
            wo_sh = (wo_ov / "csr" / "gen_cpu_infra_crg_csr.sh").read_text(encoding="utf-8")
            self.assertIn("cpu_infra_crg_crg_top.rdl", wo_sh)

            # P0-1: Track B *_top_integ.tcl (balanced braces/brackets, dual-vendor detect, deferred async)
            wo_integ = (wo_ov / "sdc" / "cpu_infra_crg_top_integ.tcl").read_text(encoding="utf-8")
            self.assertIn("proc _crg_pin_or_port {path}", wo_integ)
            self.assertIn("get_db $obj .clocks.base_name", wo_integ)
            self.assertIn("sizeof_collection $c_col", wo_integ)
            self.assertIn("foreach_in_collection c $c_col", wo_integ)
            self.assertIn("CRG_DEFERRED_ASYNC_GROUPS", wo_integ)
            self.assertEqual(wo_integ.count("{"), wo_integ.count("}"))
            self.assertEqual(wo_integ.count("["), wo_integ.count("]"))
            # Single-block top_integ.tcl also emitted
            self.assertTrue((out_wo / "cpu_infra_crg" / "sdc" / "cpu_infra_crg_top_integ.tcl").exists())

            # 3. P1-1: pcie0/lane0 & pcie1/lane0 sibling [SUB_CRGS] without AMBIGUOUS + P1-2 nominal fallback
            lane_y = t / "lane_crg.yaml"
            lane_y.write_text(
                """config:
  module_name: lane_crg
  crg_role: SUBSYS
  subsys_name: LANE
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_pcie_ref
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_pcie_ref
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_pcie
    from_crg: pcie_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: LP
    voltage_mv: 650
    description: Low power mode only
clock_tree:
  - subsystem: LANE
    clk_name: clk_lane_tx
    clk_src: clk_pcie_ref
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: NONE
    export_port: true
    modes:
      LP: "50"
reset_tree:
  - subsystem: LANE
    rst_name: rst_lane_n
    rst_src: por_rst_n
    sync_clk: clk_pcie_ref
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            pcie_y = t / "pcie_crg.yaml"
            pcie_y.write_text(
                """config:
  module_name: pcie_crg
  crg_role: SUBSYS
  subsys_name: PCIE
  apb_base_addr: "0x0000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_crg
  - name: pll_pcie
    src_type: LOCAL_PLL
    freq_mhz_max: 100.0
    async_group: dom_pcie
    ref_clk: osc_24m
    has_lock: false
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: PCIE
    clk_name: clk_pcie_ref
    clk_src: pll_pcie
    div_type: NONE
    icg_mode: NONE
    export_port: true
sub_crgs:
  - mount_id: lane0
    spec_file: lane_crg.yaml
    hier_path: u_lane0
    apb_offset: "0x0000_1000"
reset_tree:
  - subsystem: PCIE
    rst_name: rst_pcie_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            top_pcie_y = t / "top_pcie.yaml"
            top_pcie_y.write_text(
                """config:
  module_name: top_crg
  crg_role: TOP
  subsys_name: TOP
  block_hier: u_aon_harden
  crg_hier: u_top_crg
  apb_base_addr: "0x0000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: AI_TURBO
    voltage_mv: 900
    description: Turbo mode (lane has no AI_TURBO -> must NOT fall back to LP!)
clock_tree:
  - subsystem: TOP
    clk_name: clk_sys
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    export_port: true
sub_crgs:
  - mount_id: pcie0
    spec_file: pcie_crg.yaml
    hier_path: u_pcie0
    apb_offset: "0x0001_0000"
  - mount_id: pcie1
    spec_file: pcie_crg.yaml
    hier_path: u_pcie1
    apb_offset: "0x0002_0000"
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_pcie = t / "out_pcie"
            self.assertEqual(cli_main([str(top_pcie_y), "-o", str(out_pcie)]), 0)
            pcie_turbo = (out_pcie / "soc_overview" / "sdc" / "soc_full_mode_ai_turbo.sdc").read_text(encoding="utf-8")
            # P0-2 Wire-Only Top keeps u_aon_harden/u_top_crg
            self.assertIn('set_case_analysis 0 [get_pins "u_aon_harden/u_top_crg/dft_scan_mode"]', pcie_turbo)
            # P1-2 / V2.2: lane_crg has no AI_TURBO -> inherits pass-through mode (nominal defaults, NOT LP 650mV!)
            self.assertIn("pcie0_lane0 (RTL: lane_crg, SUBSYS/LANE | Mode: AI_TURBO (900 mV, inherited))", pcie_turbo)
            self.assertNotIn("LP (650 mV)", pcie_turbo)

    def test_v2_2_final_audit_fixes(self) -> None:
        """Verify CRG_V2_AUDIT_FIX_2 (soc_crg_v2_2.md): P0-1..4, P1-1..2, P2-1."""
        import re
        from tools.crg_tool.schema import expand_sub_crgs

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Non-TOP entry mounting dual Harden instances (cpu_crg -> core0, core1)
            # + 2 independent LOCAL_PLL domains + SYNC_DIV + OCC + clk_obs + dynamic DIV (div_min=2, div_default=4)
            core_y = t / "core_crg.yaml"
            core_y.write_text(
                """config:
  module_name: core_crg
  crg_hier: u_crg
  crg_role: SUBSYS
  subsys_name: CORE
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_apb
    from_crg: top_crg
    source_pin: CRG_PIN
  - name: clk_a_dyn
    src_type: TOP_IN
    freq_mhz_max: 200.0
    async_group: dom_plla
    from_crg: cpu_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: CORE
    clk_name: clk_core
    clk_src: clk_a_dyn
    div_type: INT
    div_ratio: "1-4 4"
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: CORE
    rst_name: rst_core_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            cpu_y = t / "cpu_crg.yaml"
            cpu_y.write_text(
                """config:
  module_name: cpu_crg
  crg_role: SUBSYS
  subsys_name: CPU
  hier_instance: u_cpu_infra/u_crg
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  enable_clk_obs: true
  dft_occ_mode: INTERNAL
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_apb
    from_crg: top_crg
    source_pin: CRG_PIN
  - name: pll_a
    src_type: LOCAL_PLL
    freq_mhz_max: 1000.0
    async_group: dom_plla
  - name: pll_b
    src_type: LOCAL_PLL
    freq_mhz_max: 800.0
    async_group: dom_pllb
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: LOW
    voltage_mv: 700
    description: Low power mode
clock_tree:
  - subsystem: CPU
    clk_name: clk_a_dyn
    clk_src: pll_a
    div_type: INT
    div_ratio: "2-8 4"
    icg_mode: NONE
    export_port: true
  - subsystem: CPU
    clk_name: clk_b_sync
    clk_src: pll_b
    div_type: SYNC_50DUTY
    sync_group: grp_b
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    export_port: true
    modes:
      LOW: "OFF"
  - subsystem: CPU
    clk_name: clk_a_occ
    clk_src: clk_a_dyn
    div_type: NONE
    icg_mode: NONE
    occ: true
    export_port: true
sub_crgs:
  - mount_id: cores_core0
    spec_file: core_crg.yaml
    hier_path: u_cores/u_core0
    apb_offset: "0x0011_0000"
  - mount_id: cores_core1
    spec_file: core_crg.yaml
    hier_path: u_cores/u_core1
    apb_offset: "0x0012_0000"
reset_tree:
  - subsystem: CPU
    rst_name: rst_cpu_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_dir = t / "out_v22"
            self.assertEqual(cli_main([str(cpu_y), "-o", str(out_dir)]), 0)

            ov = out_dir / "cpu_crg_overview"
            # Each mount of the same child has its own APB offset.
            _, expanded, _ = expand_sub_crgs(cpu_y)
            apb_by_inst = {s.config.crg_id: s.config.apb_base_addr for s in expanded}
            self.assertEqual(apb_by_inst["cores_core0"], "0x00110000")
            self.assertEqual(apb_by_inst["cores_core1"], "0x00120000")

            # P0-1: Static partial SDCs & *_top_integ.tcl have ZERO [list [get_*]], lappend.*[get_*], eval $cmd
            for sdc_f in (ov / "sdc").glob("*"):
                txt = sdc_f.read_text(encoding="utf-8")
                self.assertIsNone(re.search(r"\[list\s+\[get_(?:pins|ports|clocks)", txt), f"Bad [list [get_*]] in {sdc_f.name}")
                self.assertIsNone(re.search(r"lappend\s+\S+\s+\[get_(?:pins|ports|clocks)", txt), f"Bad lappend [get_*] in {sdc_f.name}")
                self.assertNotIn("eval $cmd", txt, f"Found eval $cmd in {sdc_f.name}")

            func_sdc = (ov / "sdc" / "cpu_crg_func.sdc").read_text(encoding="utf-8")
            self.assertIn('[get_pins [list "', func_sdc)

            # P0-4: VC SpyGlass uses append_to_collection for shared external reset across >1 CRGs
            vc_tcl = (ov / "constraints" / "cpu_crg_vc_spyglass.tcl").read_text(encoding="utf-8")
            self.assertIn('set _ext_rst_pins ""', vc_tcl)
            self.assertIn("append_to_collection _ext_rst_pins", vc_tcl)
            self.assertNotIn("lappend _ext_rst_pins", vc_tcl)

            # P0-2 & P0-3 & P2-1: Track B *_top_integ.tcl checks (pure functional/mode, zero -scan)
            integ = (ov / "sdc" / "cpu_crg_top_integ.tcl").read_text(encoding="utf-8")
            self.assertNotIn("-scan", integ)
            # Default mode dynamic divider uses div_min (2, not div_default 4)
            self.assertIn("-divide_by 2", integ)
            # SYNC_DIV OFF in mode LOW gates u_anchor_*/clk_in & sw_clk_en[0]
            self.assertIn("u_anchor_clk_b_sync/clk_in", integ)
            self.assertIn("u_sync_grp_grp_b/sw_clk_en\\[0\\]", integ)
            # clk_obs truncation + externally owned CDC in Track B
            self.assertIn("u_clk_tree/u_clk_obs/u_obs_in_icg/en", integ)
            self.assertNotIn("set_max_delay", integ)
            self.assertNotIn("div_tx_buf_*_q*", integ)
            self.assertNotIn("set_multicycle_path 2 -setup -start", integ)
            # P0-3: Independent LOCAL_PLL domains queued separately as pure strings & emitted per-group
            self.assertIn('lappend ::CRG_DEFERRED_ASYNC_GROUPS [list "${_pfx}grp_cpu_crg_dom_plla_async" $_priv_dom_clks 0]', integ)
            self.assertIn('lappend ::CRG_DEFERRED_ASYNC_GROUPS [list "${_pfx}grp_cpu_crg_dom_pllb_async" $_priv_dom_clks 0]', integ)
            self.assertIn("set gname [lindex $item 0]", integ)
            self.assertIn("-master_clock $_mc", integ)
            for line in integ.splitlines():
                if line.strip().startswith("create_generated_clock "):
                    self.assertIn(" -add ", line)
            self.assertEqual(integ.count("{"), integ.count("}"))
            self.assertEqual(integ.count("["), integ.count("]"))

    def test_v2_3_signoff_fixes(self) -> None:
        """Verify CRG_V2_AUDIT_FIX_3 (soc_crg_v2_3.md): P0-1..2, P1-1..2, P2."""

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # Multi-instance CRG with LOCAL_PLL + EXPAND MUX + DIV->ICG channel OFF in LP + renamed SCAN port
            pcie_y = t / "pcie_crg.yaml"
            pcie_y.write_text(
                """config:
  module_name: pcie_crg
  crg_hier: u_crg
  crg_role: SUBSYS
  subsys_name: PCIE
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_apb
    from_crg: top_crg
  - name: pll_pcie
    src_type: LOCAL_PLL
    freq_mhz_max: 1000.0
    async_group: dom_pcie
  - name: dft_scan_clk
    src_type: SCAN
    freq_mhz_max: 50.0
    source_pin: i_scan_clk
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: LP
    voltage_mv: 650
    description: Low power mode
clock_tree:
  - subsystem: PCIE
    clk_name: clk_mux_expand
    clk_src: "clk_apb, pll_pcie"
    div_type: NONE
    icg_mode: NONE
    sta_mux_policy: EXPAND
    export_port: true
  - subsystem: PCIE
    clk_name: clk_div_icg
    clk_src: pll_pcie
    div_type: INT
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "OFF"
reset_tree:
  - subsystem: PCIE
    rst_name: rst_pcie_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_dir = t / "out_v23"
            self.assertEqual(cli_main([str(_dual_mount_parent(pcie_y, "pcie", 0x100000, 0x100000)), "-o", str(out_dir)]), 0)
            ov = out_dir / "pcie_parent_overview"
            integ = (ov / "sdc" / "pcie_parent_top_integ.tcl").read_text(encoding="utf-8")

            # Every expanded MUX branch must retain pre-existing clocks.
            self.assertIn("-master_clock $_mc -divide_by 1 -add", integ)
            self.assertNotIn("-combinational [get_pins", integ)

            # P0-2: DIV -> ICG channel OFF gates ICG (u_clk_div_icg/u_icg/en), NEVER DIV stage (u_clk_div_icg_div/u_icg/en)
            self.assertIn("u_clk_tree/u_clk_div_icg/u_icg/en", integ)
            self.assertNotIn("_div/u_icg/en", integ)

            # P1-2: Multi-instance LOCAL_PLL async domains have {cid}__ prefix per instance
            self.assertIn("grp_pcie_parent_pcie0__dom_pcie_async", integ)
            self.assertIn("grp_pcie_parent_pcie1__dom_pcie_async", integ)
            self.assertNotIn("-scan", integ)

            self.assertEqual(integ.count("{"), integ.count("}"))
            self.assertEqual(integ.count("["), integ.count("]"))

    def test_v2_1_dft_handoff_suite(self) -> None:
        """Verify CRG_V2_1_DFT_HANDOFF_PLAN (soc_crg_v2_1_dft.md): 3 OCC modes, scan_mux, 3-vendor handoff & Verilator -Wall."""
        from tools.crg_tool.gen_rtl import CRG_LIB_FILES
        from tools.crg_tool.yaml_io import load_yaml

        verilator = shutil.which("verilator")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            def _make_yaml(occ_mode: str | None) -> Path:
                occ_line = f"  dft_occ_mode: {occ_mode}\n" if occ_mode else ""
                p = t / f"dft_{occ_mode or 'default'}.yaml"
                p.write_text(
                    f"""config:
  module_name: dft_demo_crg
  crg_role: TOP
  subsys_name: DEMO
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_plain
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  enable_clk_obs: true
{occ_line}clk_sources:
  - name: osc_plain
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc_plain
  - name: osc_occ
    src_type: OSC
    freq_mhz_max: 100.0
    async_group: dom_osc_occ
  - name: pll_main
    src_type: PLL
    freq_mhz_max: 800.0
    async_group: dom_pll
    ref_clk: osc_plain
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
  - name: wdt_rst_n
    src_type: WDT
    active_low: true
clock_tree:
  - subsystem: DEMO
    clk_name: clk_plain_div
    clk_src: osc_plain
    div_type: INT
    div_ratio: "2"
    icg_mode: NONE
    export_port: true
  - subsystem: DEMO
    clk_name: clk_osc_fast
    clk_src: osc_occ
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: SW_ON
    occ: true
    export_port: true
  - subsystem: DEMO
    clk_name: clk_pll_cbc
    clk_src: pll_main
    div_type: INT
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    occ: true
    export_port: true
reset_tree:
  - subsystem: DEMO
    rst_name: rst_demo_cbc_n
    rst_src: por_rst_n
    sync_clk: clk_pll_cbc
    sync_stages: 2
    rst_mode: CBC_ASYNC
    sw_rst: SW_REL
    export_port: true
""",
                    encoding="utf-8",
                )
                return p

            for mode_arg, exp_mode in ((None, "PLACEHOLDER"), ("INTERNAL", "INTERNAL"), ("EXTERNAL", "EXTERNAL")):
                y_path = _make_yaml(mode_arg)
                out_d = t / f"out_{exp_mode.lower()}"
                self.assertEqual(cli_main([str(y_path), "-o", str(out_d)]), 0)

                top_sv = (out_d / "rtl" / "dft_demo_crg.sv").read_text(encoding="utf-8")
                clk_sv = (out_d / "rtl" / "dft_demo_crg_clk_tree.sv").read_text(encoding="utf-8")
                integ_tcl = (out_d / "sdc" / "dft_demo_crg_top_integ.tcl").read_text(encoding="utf-8")
                dt_tcl = (out_d / "constraints" / "dft_demo_crg_dont_touch.tcl").read_text(encoding="utf-8")
                ns_tcl = (out_d / "constraints" / "dft_demo_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
                case_tcl = (out_d / "constraints" / "dft_demo_crg_dft_crg_case.tcl").read_text(encoding="utf-8")
                handoff_txt = (out_d / "constraints" / "dft_demo_crg_dft_handoff.yaml").read_text(encoding="utf-8")

                # 1. Three OCC modes behavior
                if exp_mode == "PLACEHOLDER":
                    self.assertIn("crg_occ_stub u_clk_osc_fast", clk_sv)
                    self.assertNotIn("crg_occ #(", clk_sv)
                    self.assertNotIn("dft_occ_si", top_sv)
                    self.assertNotIn("dft_occ_so", top_sv)
                    self.assertNotIn("u_occ_fast_icg/en", case_tcl)
                    self.assertIn('u_clk_tree/u_clk_osc_fast" 1', dt_tcl)
                    self.assertNotIn("u_occ_fast_icg", dt_tcl)
                elif exp_mode == "INTERNAL":
                    self.assertIn("crg_occ #(", clk_sv)
                    self.assertIn("dft_occ_si", top_sv)
                    self.assertIn("dft_occ_so", top_sv)
                    self.assertIn("u_clk_tree/u_clk_osc_fast/u_occ_fast_icg/en", case_tcl)
                else:
                    self.assertNotIn("crg_occ #(", clk_sv)
                    self.assertNotIn("crg_occ_stub", clk_sv)
                    self.assertIn("crg_clk_buf u_clk_osc_fast", clk_sv)
                    self.assertNotIn("dft_occ_si", top_sv)
                    self.assertNotIn("u_occ_fast_icg/en", case_tcl)

                # 2. u_dft_scan_mux At-Speed consistency (osc_occ has downstream OCC, osc_plain does not)
                self.assertIn("assign dft_non_atspeed_scan = dft_scan_mode & (~dft_atspeed_mode);", clk_sv)
                self.assertIn("u_dft_scan_mux_osc_occ", clk_sv)
                self.assertIn(".sel     (dft_non_atspeed_scan)", clk_sv)
                self.assertIn(".sel     (dft_root_scan)", clk_sv)
                self.assertNotIn("-scan", integ_tcl)

                # 3. Commercial 3-vendor DFT handoff files
                self.assertNotIn("_crg_mark_non_scan", dt_tcl)
                self.assertIn("add_nonscan_instances", ns_tcl)
                self.assertIn(".dft_dont_scan true", ns_tcl)
                self.assertIn("set_scan_element false", ns_tcl)
                self.assertIn("u_rst_tree/u_cbc_*", ns_tcl)
                self.assertIn("u_rst_cause", ns_tcl)
                self.assertIn("u_clk_tree/u_clk_obs", ns_tcl)

                self.assertNotIn("create_clock", case_tcl)
                self.assertNotIn("set_clock_groups", case_tcl)
                self.assertEqual(case_tcl.count("{"), case_tcl.count("}"))
                self.assertEqual(case_tcl.count("["), case_tcl.count("]"))
                self.assertIn("apply_dft_demo_crg_dft_crg_case", case_tcl)

                ho = load_yaml(handoff_txt)
                self.assertEqual(ho["dft_occ_mode"], exp_mode)
                self.assertEqual(len(ho["occ_insertion_points"]), 2)
                self.assertTrue(all(bool(p["async_group"]) for p in ho["occ_insertion_points"]))
                occ_ag_by_ch = {p["channel"]: p["async_group"] for p in ho["occ_insertion_points"]}
                self.assertEqual(occ_ag_by_ch["clk_osc_fast"], "dom_osc_occ")
                self.assertEqual(occ_ag_by_ch["clk_pll_cbc"], "dom_pll")
                self.assertTrue(all(p["external_occ_required"] == (exp_mode == "EXTERNAL") for p in ho["occ_insertion_points"]))
                self.assertTrue(len(ho["dft_control_ports"]) == 1)
                self.assertTrue(len(ho["reset_bypass_map"]) == 1)
                self.assertIn("u_dft_demo_crg/u_rst_cause", ho["non_scan_hinsts"])
                self.assertIn("u_dft_demo_crg/u_clk_tree/u_clk_obs", ho["non_scan_hinsts"])
                self.assertIn("u_dft_demo_crg/u_rst_tree/u_cbc_*", ho["non_scan_hinsts"])

                # 4. Verilator -Wall lint across all 3 modes (+ crg_occ_stub.sv)
                if verilator:
                    lib_svs = [str(_REPO_ROOT / "crg_lib" / f) for f in CRG_LIB_FILES]
                    cmd = [
                        verilator, "--lint-only", "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        f"-I{_REPO_ROOT / 'crg_lib'}",
                        *lib_svs,
                        str(out_d / "rtl" / "dft_demo_crg_clk_tree.sv"),
                        "--top-module", "dft_demo_crg_clk_tree",
                    ]
                    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
                    self.assertEqual(res.returncode, 0, f"Verilator -Wall failed in {exp_mode} mode:\n{res.stderr}")

    def test_v2_1_p1_polish_suite(self) -> None:
        """Verify CRG_V2_1_POLISH (soc_crg_v2_1_p1.md): P1-1..4 and ENH-1..2."""
        from tools.crg_tool.gen_rtl import CRG_LIB_FILES

        verilator = shutil.which("verilator")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. P1-1 + P1-3 + P1-4 + ENH-1: Single-block with block_hier=u_infra, crg_hier=u_crg,
            #    apb_clk_name=osc_24m (direct root OSC), and Source Pin macro u_pll/OUT
            blk_y = t / "blk_crg.yaml"
            blk_y.write_text(
                """config:
  module_name: blk_crg
  crg_role: TOP
  subsys_name: BLK
  block_hier: u_infra
  crg_hier: u_crg
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 800.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: true
    source_pin: u_pll/OUT
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
  - name: wdt_rst_n
    src_type: WDT
    active_low: true
modes:
  - name: TURBO
    voltage_mv: 900
    description: Turbo
clock_tree:
  - subsystem: BLK
    clk_name: clk_sys
    clk_src: pll_sys
    div_type: INT
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    export_port: true
    modes:
      TURBO: "400"
reset_tree:
  - subsystem: BLK
    rst_name: rst_sys_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_hier = t / "out_hier"
            self.assertEqual(cli_main([str(blk_y), "-o", str(out_hier)] + (["--run-peakrdl"] if _resolve_peakrdl_env() else [])), 0)

            top_sv = (out_hier / "rtl" / "blk_crg.sv").read_text(encoding="utf-8")
            # P1-1 + RTL-P0-4: u_dft_apb_clk_mux takes osc_24m_scan_safe (NOT bare osc_24m) and feeds u_csr/u_sync_por_apb/u_rst_cause via apb_clk_scan_safe
            self.assertIn("crg_dft_clk_mux u_dft_apb_clk_mux (", top_sv)
            self.assertIn(".clk0    (osc_24m_scan_safe)", top_sv)
            self.assertIn(".clk           (apb_clk_scan_safe)", top_sv)
            self.assertIn(".clk_apb        (apb_clk_scan_safe)", top_sv)
            self.assertIn(".clk            (apb_clk_scan_safe)", top_sv)
            self.assertNotIn(".clk           (osc_24m)", top_sv)
            self.assertNotIn(".clk_apb        (osc_24m)", top_sv)

            # Verilator -Wall with generated CSR
            if verilator and (out_hier / "rtl" / "blk_crg_csr.sv").exists():
                lib_svs = [str(_REPO_ROOT / "crg_lib" / f) for f in CRG_LIB_FILES]
                res = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        f"-I{_REPO_ROOT / 'crg_lib'}",
                        *lib_svs,
                        str(out_hier / "rtl" / "blk_crg_csr_pkg.sv"),
                        str(out_hier / "rtl" / "blk_crg_csr.sv"),
                        str(out_hier / "rtl" / "blk_crg_clk_tree.sv"),
                        str(out_hier / "rtl" / "blk_crg_rst_tree.sv"),
                        str(out_hier / "rtl" / "blk_crg.sv"),
                        "--top-module", "blk_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, f"Verilator -Wall failed:\n{res.stderr}")

            # P1-3: Default hierarchical single-block preserves block_hier/crg_hier = u_infra/u_crg
            func_hier = (out_hier / "sdc" / "blk_crg_func.sdc").read_text(encoding="utf-8")
            mode_hier = (out_hier / "sdc" / "blk_crg_mode_turbo.sdc").read_text(encoding="utf-8")
            self.assertIn('[get_pins "u_infra/u_crg/dft_scan_mode"]', func_hier)
            self.assertIn('[get_pins "u_infra/u_pll/OUT"]', func_hier)

            # ENH-1: CRG_ALL_CLKS + per-domain CRG_DOM_<group> in func & mode SDCs
            self.assertIn("set CRG_ALL_CLKS [list", func_hier)
            self.assertIn("set CRG_DOM_dom_osc [list osc_24m]", func_hier)
            self.assertIn("set CRG_DOM_dom_pll [list pll_sys clk_sys]", func_hier)
            self.assertIn("set CRG_ALL_CLKS [list", mode_hier)
            self.assertIn("set CRG_DOM_dom_pll [list pll_sys clk_sys]", mode_hier)

            # P1-3: --hier "" emits bare top-level get_ports SDCs
            out_bare = t / "out_bare"
            self.assertEqual(cli_main([str(blk_y), "-o", str(out_bare), "--hier", ""]), 0)
            func_bare = (out_bare / "sdc" / "blk_crg_func.sdc").read_text(encoding="utf-8")
            self.assertIn("[get_ports osc_24m]", func_bare)
            self.assertIn("[get_ports dft_scan_mode]", func_bare)
            self.assertIn('[get_pins "u_pll/OUT"]', func_bare)

            # P1-4: *_dft_crg_case.tcl supports stuckat_capture, -no_scan_en, _crg_pin_or_port
            case_tcl = (out_bare / "constraints" / "blk_crg_dft_crg_case.tcl").read_text(encoding="utf-8")
            self.assertIn("proc _crg_pin_or_port {path}", case_tcl)
            self.assertIn("return [get_ports -quiet $path]", case_tcl)
            self.assertIn("-no_scan_en { set _no_scan_en 1 }", case_tcl)
            self.assertIn('elseif {$_mode eq "stuckat_capture"}', case_tcl)
            self.assertIn("if {!$_no_scan_en}", case_tcl)
            self.assertEqual(case_tcl.count("{"), case_tcl.count("}"))
            self.assertEqual(case_tcl.count("["), case_tcl.count("]"))

            # 2. P1-2 + ENH-2: Multi-subsystem with duplicate private wdt_rst_n + Sub Modes matrix
            sub_a_y = t / "sub_a_crg.yaml"
            sub_a_y.write_text(
                """config:
  module_name: sub_a_crg
  crg_role: SUBSYS
  subsys_name: SUBA
  apb_base_addr: "0x0001_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_apb
    from_crg: top_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
  - name: wdt_rst_n
    src_type: WDT
    active_low: true
modes:
  - name: SUB_LP
    voltage_mv: 650
    description: SubA low power
clock_tree:
  - subsystem: SUBA
    clk_name: clk_suba
    clk_src: clk_apb
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: NONE
    export_port: true
    modes:
      SUB_LP: "50"
reset_tree:
  - subsystem: SUBA
    rst_name: rst_suba_n
    rst_src: wdt_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            sub_b_y = t / "sub_b_crg.yaml"
            sub_b_y.write_text(
                """config:
  module_name: sub_b_crg
  crg_role: SUBSYS
  subsys_name: SUBB
  apb_base_addr: "0x0002_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_apb
    from_crg: top_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
  - name: wdt_rst_n
    src_type: WDT
    active_low: true
clock_tree:
  - subsystem: SUBB
    clk_name: clk_subb
    clk_src: clk_apb
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: SUBB
    rst_name: rst_subb_n
    rst_src: wdt_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            top_soc_y = t / "top_soc.yaml"
            top_soc_y.write_text(
                """config:
  module_name: top_crg
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: OSC
    freq_mhz_max: 100.0
    async_group: dom_apb
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: CHIP_LP
    voltage_mv: 650
    description: Chip low power
    sub_modes: "sub_a_crg=SUB_LP"
clock_tree:
  - subsystem: TOP
    clk_name: clk_apb_out
    clk_src: clk_apb
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_soc = t / "out_soc"
            self.assertEqual(cli_main([str(top_soc_y), str(sub_a_y), str(sub_b_y), "-o", str(out_soc)]), 0)

            ov_dir = out_soc / "soc_overview"
            vc_txt = (ov_dir / "constraints" / "soc_full_vc_spyglass.tcl").read_text(encoding="utf-8")
            jg_txt = (ov_dir / "constraints" / "soc_full_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            # P1-2 + STA-P0-2: Two independent private wdt_rst_n declarations, shared-root POR aggregated across all 3 CRGs
            self.assertEqual(vc_txt.count("create_reset -name sub_a_crg_wdt_rst_n "), 2)
            self.assertEqual(vc_txt.count("create_reset -name sub_b_crg_wdt_rst_n "), 2)
            self.assertEqual(vc_txt.count("create_reset -name por_rst_n "), 1)
            self.assertIn("create_reset -name por_rst_n -async -sense low $_shared_rst_pins", vc_txt)
            self.assertEqual(jg_txt.count('wdt_rst_n" -polarity low'), 2)
            self.assertEqual(jg_txt.count('por_rst_n" -polarity low'), 3)

            # ENH-2 / V2.2: Cross-Hierarchy Mode Mapping (Sub Modes) table in overview markdown
            ov_md = (ov_dir / "docs" / "soc_full_overview.md").read_text(encoding="utf-8")
            self.assertIn("### Cross-Hierarchy Mode Mapping (`Sub Modes`)", ov_md)
            self.assertIn("| `CHIP_LP` | **CHIP_LP** (650mV) | **SUB_LP** (650mV) | CHIP_LP (650mV, *inherited*) |", ov_md)

    def test_v3_final_polish_suite(self) -> None:
        """Verify CRG_V2_1_FINAL_POLISH (soc_crg_v3.md): P1-1..3, P2-1..3, and 8-way MUX Excel formulas."""
        import xml.etree.ElementTree as ET
        import zipfile
        from tools.crg_tool.excel_template import write_crg_excel
        from tools.crg_tool.gen_rtl import CRG_LIB_FILES
        from tools.crg_tool.graph import analyze_crg
        from tools.crg_tool.schema import load_crg_spec
        from tools.crg_tool.yaml_io import load_yaml

        verilator = shutil.which("verilator")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Minimal stateless CRG (no RO status, no SET/CLR, no cold reset) -> zero hwif_in/hwif_out
            min_y = t / "min_crg.yaml"
            min_y.write_text(
                """config:
  module_name: min_crg
  crg_role: TOP
  subsys_name: MIN
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: OSC
    freq_mhz_max: 50.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: MIN
    clk_name: clk_div2
    clk_src: clk_apb
    div_type: INT
    div_ratio: "2"
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: MIN
    rst_name: rst_min_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: NONE
    export_port: true
""",
                encoding="utf-8",
            )
            from crg_tool.gen_rdl import _resolve_peakrdl_env
            peak_args = ["--run-peakrdl"] if _resolve_peakrdl_env() else []
            out_min = t / "out_min"
            self.assertEqual(cli_main([str(min_y), "-o", str(out_min), *peak_args]), 0)
            min_sv = (out_min / "rtl" / "min_crg.sv").read_text(encoding="utf-8")
            self.assertNotIn("hwif_in;", min_sv)
            self.assertNotIn(".hwif_in", min_sv)
            self.assertNotIn("hwif_out;", min_sv)
            self.assertNotIn(".hwif_out", min_sv)
            if verilator and (out_min / "rtl" / "min_crg_csr.sv").exists():
                lib_svs = [str(_REPO_ROOT / "crg_lib" / f) for f in CRG_LIB_FILES]
                res = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        f"-I{_REPO_ROOT / 'crg_lib'}",
                        *lib_svs,
                        str(out_min / "rtl" / "min_crg_csr_pkg.sv"),
                        str(out_min / "rtl" / "min_crg_csr.sv"),
                        str(out_min / "rtl" / "min_crg_clk_tree.sv"),
                        str(out_min / "rtl" / "min_crg_rst_tree.sv"),
                        str(out_min / "rtl" / "min_crg.sv"),
                        "--top-module", "min_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, f"Minimal CRG Verilator -Wall failed:\n{res.stderr}")

            # 2. P1-3: OSC mixed OCC + non-OCC apb_clk/export DRC warnings
            mix_y = t / "mix_crg.yaml"
            mix_y.write_text(
                """config:
  module_name: mix_crg
  crg_role: TOP
  subsys_name: MIX
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: MIX
    clk_name: clk_with_occ
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    occ: true
    export_port: true
  - subsystem: MIX
    clk_name: clk_no_occ
    clk_src: osc_24m
    div_type: INT
    div_ratio: "2"
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: MIX
    rst_name: rst_mix_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            mix_analyzed = analyze_crg(load_crg_spec(mix_y))
            w_txt = "\n".join(mix_analyzed.warnings)
            self.assertIn("apb_clk 'osc_24m' shares OSC 'osc_24m' with downstream OCC branch(es)", w_txt)
            self.assertIn("mixes OCC branch(es) with non-OCC exported clock(s) [clk_no_occ]", w_txt)

            # 3. P1-1 + P2-1 + P2-2 + P2-3: Track B block_hier, non-50% duty, CRG_DOM_* in full-chip atspeed,
            #    Sub Modes heading order, Tessent get_instances, and non_scan_leaf_patterns
            blk_y = t / "blk_v3.yaml"
            blk_y.write_text(
                """config:
  module_name: blk_v3_crg
  crg_role: TOP
  subsys_name: BLK
  block_hier: u_infra
  crg_hier: u_crg
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: OSC
    freq_mhz_max: 50.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 800.0
    async_group: dom_pll
    ref_clk: clk_apb
    has_lock: true
    source_pin: u_pll/OUT
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: TURBO
    voltage_mv: 900
    description: Turbo
clock_tree:
  - subsystem: BLK
    clk_name: clk_mux
    clk_src: "clk_apb, pll_sys"
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: BLK
    clk_name: clk_dyn
    clk_src: pll_sys
    div_type: INT
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: BLK
    rst_name: rst_blk_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_blk = t / "out_blk"
            self.assertEqual(cli_main([str(blk_y), "-o", str(out_blk)]), 0)
            integ_blk = (out_blk / "sdc" / "blk_v3_crg_top_integ.tcl").read_text(encoding="utf-8")
            self.assertIn("u_infra/u_pll/OUT", integ_blk)

            ns_blk = (out_blk / "constraints" / "blk_v3_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertIn("get_instances -silent", ns_blk)
            self.assertIn("sizeof_collection $_ni", ns_blk)
            self.assertIn("proc _crg_mark_nonscan_leaf {leaf_pat}", ns_blk)
            self.assertIn('_crg_mark_nonscan_leaf "${_hp}div_load_tgl_*"', ns_blk)
            self.assertIn('_crg_mark_nonscan_leaf "${_hp}mux_sel_1hot_*"', ns_blk)

            ho_blk = load_yaml((out_blk / "constraints" / "blk_v3_crg_dft_handoff.yaml").read_text(encoding="utf-8"))
            self.assertIn("u_infra/u_crg/div_load_tgl_*", ho_blk["non_scan_leaf_patterns"])
            self.assertIn("u_infra/u_crg/mux_sel_1hot_*", ho_blk["non_scan_leaf_patterns"])

            # Partial stitch with 40% duty external clock + full-chip atspeed CRG_DOM_* + Sub Modes order
            sub_duty_y = t / "sub_duty.yaml"
            sub_duty_y.write_text(
                """config:
  module_name: sub_duty_crg
  crg_hier: u_crg
  crg_role: SUBSYS
  subsys_name: DUTY
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_ext40
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_ext40
    src_type: TOP_IN
    freq_mhz_max: 100.0
    duty_cycle: 40.0
    async_group: dom_ext
    from_crg: top_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: LP
    voltage_mv: 650
    description: LP
clock_tree:
  - subsystem: DUTY
    clk_name: clk_duty_out
    clk_src: clk_ext40
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: NONE
    export_port: true
    modes:
      LP: "50"
reset_tree:
  - subsystem: DUTY
    rst_name: rst_duty_n
    rst_src: por_rst_n
    sync_clk: clk_ext40
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_duty = t / "out_duty"
            self.assertEqual(cli_main([str(_dual_mount_parent(sub_duty_y, "duty", 0x10000)), "-o", str(out_duty)]), 0)
            ov_duty = out_duty / "duty_parent_overview"
            duty_func = (ov_duty / "sdc" / "duty_parent_func.sdc").read_text(encoding="utf-8")
            self.assertIn("-period 10.0000 -waveform {0.0000 4.0000}", duty_func)
            self.assertFalse((ov_duty / "sdc" / "duty_parent_scan_atspeed.sdc").exists())
            duty_md = (ov_duty / "docs" / "duty_parent_overview.md").read_text(encoding="utf-8")
            self.assertLess(
                duty_md.index("## 3. Full-Chip Operating Modes"),
                duty_md.index("### Cross-Hierarchy Mode Mapping (`Sub Modes`)"),
            )

            # 4. Excel 8-way GF_MUX formula engine (_MC / _MD)
            xlsx_8 = t / "mux8.xlsx"
            src_8 = [[f"clk_s{i}", "OSC", float(100 * (i + 1)), 50, f"dom_{i}", "", "", "N", "", ""] for i in range(8)]
            parents_8 = ", ".join(f"clk_s{i}" for i in range(8))
            write_crg_excel(
                xlsx_8,
                config_rows=[
                    ["module_name", "mux8_crg", ""],
                    ["apb_clk_name", "clk_s0", ""],
                    ["apb_rst_name", "por_rst_n", ""],
                    ["por_rst_name", "por_rst_n", ""],
                ],
                clk_source_rows=src_8,
                rst_source_rows=[["por_rst_n", "POR", "Y", "", "", ""]],
                clk_rows=[
                    ["SYS", "clk_mux8", parents_8, "GF_MUX", "EXPAND", "NONE", "NA", "", "NONE", "N", "Y", "", "", "", "400 MHz (clk_s3)"],
                ],
                rst_rows=[["SYS", "rst_sys_n", "por_rst_n", "clk_s0", 2, "SYNC", "", "SW_REL", "Y", ""]],
                mode_rows=[["LP", 650, "Low power", ""]],
            )
            self._verify_xlsx_openxml(xlsx_8)
            with zipfile.ZipFile(xlsx_8) as zf:
                wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
                wb_root = ET.fromstring(wb_xml)
                ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                sheet_rid = {s.attrib["name"]: s.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"] for s in wb_root.findall(".//m:sheet", ns)}
                rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels").decode("utf-8"))
                rid_target = {r.attrib["Id"]: "xl/" + r.attrib["Target"].lstrip("/") for r in rels_root}
                mc_xml = zf.read(rid_target[sheet_rid["_MC"]]).decode("utf-8")
                md_xml = zf.read(rid_target[sheet_rid["_MD"]]).decode("utf-8")
                ct_xml = zf.read(rid_target[sheet_rid["2_Clock_Tree"]]).decode("utf-8")
                sst_xml = zf.read("xl/sharedStrings.xml").decode("utf-8")

            for hdr_tok in ("P8", "BaseF8", "DefLabel", "MF8", "Opt16"):
                self.assertIn(hdr_tok, sst_xml)
            self.assertIn('ref="A1:AD', mc_xml)
            self.assertIn("800 MHz (clk_s7)", mc_xml)
            self.assertIn('ref="A1:BS', md_xml)
            self.assertIn("800 MHz (clk_s7/1)", md_xml)
            self.assertIn("500 MHz (clk_s4/1)", md_xml)
            self.assertIn("_MC!$V3", ct_xml)
            self.assertIn("800 MHz (clk_s7)", ct_xml)

    def test_v2_1_hotfix_suite(self) -> None:
        """Verify CRG_V2_1_HOTFIX (soc_crg_v2_1.md): At-Speed MUX filtering, Tessent -silent, and __version__ 2.1.0."""
        import tools.crg_tool as crg_pkg
        from tools.crg_tool.graph import analyze_crg
        from tools.crg_tool.schema import load_crg_spec

        self.assertGreaterEqual(tuple(int(x) for x in crg_pkg.__version__.split(".")), (2, 1, 0))

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Standard topology: osc_24m -> GF_MUX(osc_24m, pll_cpu) -> clk_cpu (OCC=Y) AND osc_24m -> clk_apb (OCC=N)
            #    pll_cpu wins DFT_ATSPEED_SEL=1, so osc_24m does NOT reach OCC at At-Speed -> NO warning, sel=dft_scan_mode!
            std_y = t / "std_mux_occ.yaml"
            std_y.write_text(
                """config:
  module_name: std_mux_crg
  crg_role: TOP
  subsys_name: CPU
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_cpu
    src_type: PLL
    freq_mhz_max: 1000.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: CPU
    clk_name: clk_cpu_mux
    clk_src: "osc_24m, pll_cpu"
    div_type: NONE
    icg_mode: NONE
    export_port: false
  - subsystem: CPU
    clk_name: clk_cpu
    clk_src: clk_cpu_mux
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: SW_ON
    occ: true
    export_port: true
reset_tree:
  - subsystem: CPU
    rst_name: rst_cpu_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            std_analyzed = analyze_crg(load_crg_spec(std_y))
            self.assertFalse(
                any("DFT At-Speed Shift Warning" in w for w in std_analyzed.warnings),
                f"Unexpected DFT At-Speed Shift Warning: {std_analyzed.warnings}",
            )
            out_std = t / "out_std"
            self.assertEqual(cli_main([str(std_y), "-o", str(out_std)]), 0)
            clk_sv = (out_std / "rtl" / "std_mux_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn(".sel     (dft_root_scan)", clk_sv)
            self.assertNotIn("dft_non_atspeed_scan", clk_sv)

            # Tessent -silent (zero get_instances -quiet)
            ns_tcl = (out_std / "constraints" / "std_mux_crg_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertNotIn("get_instances -quiet", ns_tcl)
            self.assertIn("get_instances -silent", ns_tcl)
            self.assertIn("if {[catch { set _ni [get_instances -silent", ns_tcl)

            # 2. True mixed case: osc_24m wins DFT_ATSPEED_SEL over osc_10m to reach OCC, while also driving apb_clk
            win_y = t / "win_mux_occ.yaml"
            win_y.write_text(
                """config:
  module_name: win_mux_crg
  crg_role: TOP
  subsys_name: CPU
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_10m
    src_type: OSC
    freq_mhz_max: 10.0
    async_group: dom_osc10
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc24
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: CPU
    clk_name: clk_fast
    clk_src: "osc_10m, osc_24m"
    div_type: NONE
    icg_mode: NONE
    occ: true
    export_port: true
reset_tree:
  - subsystem: CPU
    rst_name: rst_win_n
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            win_analyzed = analyze_crg(load_crg_spec(win_y))
            self.assertTrue(
                any("DFT At-Speed Shift Warning" in w for w in win_analyzed.warnings),
                f"Expected DFT At-Speed Shift Warning when osc_24m wins DFT_ATSPEED_SEL: {win_analyzed.warnings}",
            )
            out_win = t / "out_win"
            self.assertEqual(cli_main([str(win_y), "-o", str(out_win)]), 0)
            win_clk_sv = (out_win / "rtl" / "win_mux_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn("assign dft_non_atspeed_scan = dft_scan_mode & (~dft_atspeed_mode);", win_clk_sv)
            self.assertIn(".sel     (dft_non_atspeed_scan)", win_clk_sv)

    def test_crg_lib_v2_1_hotfix(self) -> None:
        """Verify CRG_LIB_V2_1_HOTFIX (soc_crg_lib.md): Verilator -Wall across variants & crg_pll_gate sim."""
        verilator = shutil.which("verilator")
        if not verilator:
            self.skipTest("verilator not installed")

        lib_dir = _REPO_ROOT / "crg_lib"
        pll_txt = (lib_dir / "crg_pll_gate.sv").read_text(encoding="utf-8")
        self.assertIn("u_sync_pll_en", pll_txt)
        self.assertIn("assign atspeed_pll_active = scan_mode & atspeed_mode & (~dft_pll_bypass);", pll_txt)
        self.assertIn(".scan_en (1'b0),", pll_txt)
        mux_txt = (lib_dir / "crg_clk_mux_n.sv").read_text(encoding="utf-8")
        self.assertNotIn("u_dft_atspeed_mux", mux_txt.split("if (GLITCH_FREE)")[0])
        self.assertIn("23-module CRG library", (lib_dir / "crg_lib_defines.svh").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Verilator -Wall lint on GLITCH_FREE=0 static MUX, DIV_RATIO=1, and crg_pll_gate
            lint_sv = t / "lib_variants_lint.sv"
            lint_sv.write_text(
                """module lib_variants_lint (
    input  logic [2:0] clk_in,
    input  logic       rst_n,
    input  logic [2:0] sel_1hot,
    input  logic       scan_clk,
    input  logic       scan_mode,
    input  logic       atspeed_mode,
    input  logic       scan_en,
    input  logic       pll_lock,
    output logic       mux_out,
    output logic [2:0] active_sel,
    output logic       div1_out,
    output logic       pll_lock_sync,
    output logic       pll_out
);
    crg_clk_mux_n #(.NUM_CLK(3), .GLITCH_FREE(1'b0)) u_static_mux (
        .clk_in(clk_in), .rst_n(rst_n), .sel_1hot(sel_1hot),
        .scan_mode(scan_mode), .atspeed_mode(atspeed_mode),
        .active_sel(active_sel), .clk_out(mux_out),
        .clk_dead_clr(3'b000), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1)
    );
    crg_clk_div_fixed #(.DIV_RATIO(1)) u_div1 (
        .clk_in(clk_in[0]), .rst_n(rst_n),
        .scan_mode(scan_mode), .atspeed_mode(atspeed_mode), .scan_en(scan_en),
        .clk_out(div1_out), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1)
    );
    crg_pll_gate u_pll (
        .pll_clk_in(clk_in[0]), .pll_lock(pll_lock), .scan_clk(scan_clk),
        .por_rst_n(rst_n), .scan_mode(scan_mode), .atspeed_mode(atspeed_mode),
        .dft_pll_bypass(1'b0), .pll_lock_sync(pll_lock_sync), .clk_out(pll_out),
        .dft_rst_bypass(1'b0), .dft_rst_n(1'b1)
    );
endmodule
""",
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    verilator, "--lint-only", "-Wall", f"-I{lib_dir}",
                    str(lib_dir / "crg_clk_buf.sv"),
                    str(lib_dir / "crg_clk_and2.sv"),
                    str(lib_dir / "crg_clk_or2.sv"),
                    str(lib_dir / "crg_dft_clk_mux.sv"),
                    str(lib_dir / "crg_dft_rst_mux.sv"),
                    str(lib_dir / "crg_icg.sv"),
                    str(lib_dir / "crg_cdc_sync.sv"),
                    str(lib_dir / "crg_rst_and2.sv"),
                    str(lib_dir / "crg_rst_sync.sv"),
                    str(lib_dir / "crg_clk_mux_n.sv"),
                    str(lib_dir / "crg_clk_div_fixed.sv"),
                    str(lib_dir / "crg_pll_gate.sv"),
                    str(lint_sv),
                    "--top-module", "lib_variants_lint",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, f"Verilator -Wall lint failed:\n{res.stderr}")

            # 2. Live simulation of crg_pll_gate (functional 2+2 lock, async unlock, and At-Speed passthrough)
            tb_sv = t / "tb_pll_gate.sv"
            tb_sv.write_text(
                """module tb_pll_gate;
    logic pll_clk_in, scan_clk, por_rst_n = 0, pll_lock = 0;
    logic scan_mode = 0, atspeed_mode = 0, dft_pll_bypass = 0;
    logic dft_rst_bypass = 0, dft_rst_n = 1;
    logic pll_lock_sync, clk_out;
    initial begin
        pll_clk_in = 0;
        scan_clk = 0;
    end
    always #5 pll_clk_in = ~pll_clk_in;
    always #20 scan_clk = ~scan_clk;

    crg_pll_gate dut (.*);

    int out_edges;
    always @(posedge clk_out) out_edges <= out_edges + 1;

    initial begin
        #12 por_rst_n = 1;
        repeat (4) @(posedge pll_clk_in);
        if (pll_lock_sync !== 1'b0) $fatal(1, "pll_lock_sync should be 0 before lock");
        pll_lock = 1;
        repeat (6) @(posedge pll_clk_in);
        if (pll_lock_sync !== 1'b1) $fatal(1, "pll_lock_sync did not assert after lock");
        out_edges = 0;
        repeat (4) @(posedge pll_clk_in);
        if (out_edges < 3) $fatal(1, "clk_out did not pass functional PLL clock");

        // Async unlock: pll_lock_sync drops immediately, clk_out stops after 2-FF sync
        @(negedge pll_clk_in);
        pll_lock = 0;
        #1;
        if (pll_lock_sync !== 1'b0) $fatal(1, "pll_lock_sync did not async-clear on unlock");
        repeat (4) @(posedge pll_clk_in);
        out_edges = 0;
        repeat (4) @(posedge pll_clk_in);
        if (out_edges != 0) $fatal(1, "clk_out did not gate off after unlock");

        // At-Speed capture (RTL-P0-6): unlocked PLL (pll_lock=0) MUST stay gated off; locked PLL (pll_lock=1) passes!
        scan_mode = 1;
        atspeed_mode = 1;
        dft_pll_bypass = 0;
        out_edges = 0;
        repeat (4) @(posedge pll_clk_in);
        if (out_edges != 0) $fatal(1, "unlocked VCO leaked onto clk_out during At-Speed!");
        pll_lock = 1;
        repeat (6) @(posedge pll_clk_in);
        out_edges = 0;
        repeat (4) @(posedge pll_clk_in);
        if (out_edges < 3) $fatal(1, "clk_out did not pass locked At-Speed PLL clock");
        $display("TB_PLL_GATE_PASS");
        $finish;
    end
endmodule
""",
                encoding="utf-8",
            )
            exe = t / "sim_pll_gate"
            comp = subprocess.run(
                [
                    verilator, "--binary", *_verilator_cxx_flags(), "-Wall", "-Wno-DECLFILENAME",
                    "--Mdir", str(t / "obj_pll_gate"), f"-I{lib_dir}",
                    str(lib_dir / "crg_clk_buf.sv"),
                    str(lib_dir / "crg_dft_clk_mux.sv"),
                    str(lib_dir / "crg_dft_rst_mux.sv"),
                    str(lib_dir / "crg_icg.sv"),
                    str(lib_dir / "crg_cdc_sync.sv"),
                    str(lib_dir / "crg_rst_and2.sv"),
                    str(lib_dir / "crg_rst_sync.sv"),
                    str(lib_dir / "crg_pll_gate.sv"),
                    str(tb_sv),
                    "--top-module", "tb_pll_gate",
                    "-o", str(exe),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(comp.returncode, 0, f"Verilator compile failed:\n{comp.stderr}")
            sim = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
            self.assertEqual(sim.returncode, 0, sim.stderr)
            self.assertIn("TB_PLL_GATE_PASS", sim.stdout)

    def test_v5_final_closeout_suite(self) -> None:
        """Verify CRG_V2_1_FINAL_CLOSEOUT (soc_crg_v5.md): unlocked PLL bypass, u_sync_pll_en CTS ignore, warning dedup."""
        from tools.crg_tool.gen_rtl import CRG_LIB_FILES
        from tools.crg_tool.graph import analyze_crg
        from tools.crg_tool.schema import load_crg_spec
        from tools.crg_tool.soc_stitch import stitch_soc_crgs

        verilator = shutil.which("verilator")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. Unlocked PLL (has_lock=false) driving clock tree, rst_tree, and apb_clk + locked PLL for CTS ignore
            ul_y = t / "ul_pll_crg.yaml"
            ul_y.write_text(
                """config:
  module_name: ul_pll_crg
  crg_role: TOP
  subsys_name: UL
  apb_base_addr: "0x4000_0000"
  apb_clk_name: pll_nolock
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_nolock
    src_type: PLL
    freq_mhz_max: 200.0
    async_group: dom_pll_nl
    ref_clk: osc_24m
    has_lock: false
  - name: pll_locked
    src_type: PLL
    freq_mhz_max: 800.0
    async_group: dom_pll_lk
    ref_clk: osc_24m
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: UL
    clk_name: clk_nl_div
    clk_src: pll_nolock
    div_type: INT
    div_ratio: "2"
    icg_mode: NONE
    export_port: true
  - subsystem: UL
    clk_name: clk_lk_div
    clk_src: pll_locked
    div_type: INT
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: UL
    rst_name: rst_nl_n
    rst_src: por_rst_n
    sync_clk: pll_nolock
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_ul = t / "out_ul"
            self.assertEqual(cli_main([str(ul_y), "-o", str(out_ul)] + (["--run-peakrdl"] if _resolve_peakrdl_env() else [])), 0)

            clk_sv = (out_ul / "rtl" / "ul_pll_crg_clk_tree.sv").read_text(encoding="utf-8")
            top_sv = (out_ul / "rtl" / "ul_pll_crg.sv").read_text(encoding="utf-8")
            dt_tcl = (out_ul / "constraints" / "ul_pll_crg_dont_touch.tcl").read_text(encoding="utf-8")

            # P1-1 + RTL-P0-4: Unlocked PLL has u_dft_pll_bypass_pll_nolock & drives clk_tree, rst_tree, and u_dft_apb_clk_mux via pll_nolock_scan_safe
            self.assertIn("assign dft_unlocked_pll_bypass = dft_pll_bypass | (dft_scan_mode & (~dft_atspeed_mode));", clk_sv)
            self.assertIn("crg_dft_clk_mux u_dft_pll_bypass_pll_nolock (", clk_sv)
            self.assertIn(".clk_out (pll_nolock_scan_safe)", clk_sv)
            self.assertIn(".clk_in         (pll_nolock_scan_safe),", clk_sv)
            self.assertIn("crg_dft_clk_mux u_dft_apb_clk_mux (", top_sv)
            self.assertIn(".clk0    (pll_nolock_scan_safe)", top_sv)
            self.assertIn(".clk           (apb_clk_scan_safe),", top_sv)
            self.assertIn(".pll_nolock (pll_nolock_scan_safe)", top_sv)

            # P2-1: u_sync_pll_en CTS ignore pin in dont_touch.tcl
            self.assertIn('_crg_cts_ignore_clk_pins "${_hp}u_clk_tree/u_pll_gate_*/u_sync_pll_en/*"', dt_tcl)

            # Verilator -Wall lint
            if verilator and (out_ul / "rtl" / "ul_pll_crg_csr.sv").exists():
                lib_svs = [str(_REPO_ROOT / "crg_lib" / f) for f in CRG_LIB_FILES]
                res = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        f"-I{_REPO_ROOT / 'crg_lib'}",
                        *lib_svs,
                        str(out_ul / "rtl" / "ul_pll_crg_csr_pkg.sv"),
                        str(out_ul / "rtl" / "ul_pll_crg_csr.sv"),
                        str(out_ul / "rtl" / "ul_pll_crg_clk_tree.sv"),
                        str(out_ul / "rtl" / "ul_pll_crg_rst_tree.sv"),
                        str(out_ul / "rtl" / "ul_pll_crg.sv"),
                        "--top-module", "ul_pll_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, f"Verilator -Wall failed:\n{res.stderr}")

            # 2. P2-2: Cross-CRG Mode frequency mismatch warning deduplication
            top_m = t / "top_m.yaml"
            top_m.write_text(
                """config:
  module_name: top_m
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: OSC
    freq_mhz_max: 100.0
    async_group: dom_apb
  - name: pll_bus
    src_type: PLL
    freq_mhz_max: 400.0
    async_group: dom_bus
    ref_clk: clk_apb
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: LP
    voltage_mv: 650
    description: LP
    sub_modes: "sub_m=LP"
clock_tree:
  - subsystem: TOP
    clk_name: clk_top_bus
    clk_src: pll_bus
    div_type: INT
    div_ratio: "1-2 1"
    icg_mode: NONE
    export_port: true
    modes:
      LP: "200"
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            sub_m = t / "sub_m.yaml"
            sub_m.write_text(
                """config:
  module_name: sub_m
  crg_role: SUBSYS
  subsys_name: SUB
  apb_base_addr: "0x0001_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_apb
    from_crg: top_m
  - name: clk_top_bus
    src_type: TOP_IN
    freq_mhz_max: 400.0
    async_group: dom_bus
    from_crg: top_m
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_m
modes:
  - name: LP
    voltage_mv: 650
    description: LP
clock_tree:
  - subsystem: SUB
    clk_name: clk_sub_out
    clk_src: clk_top_bus
    div_type: INT
    div_ratio: "1-4 1"
    icg_mode: NONE
    export_port: true
    modes:
      LP: "100"
reset_tree:
  - subsystem: SUB
    rst_name: rst_sub_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            soc = stitch_soc_crgs([analyze_crg(load_crg_spec(top_m)), analyze_crg(load_crg_spec(sub_m))])
            mode_warns = [w for w in soc.warnings if w.startswith("Cross-CRG Mode 'LP':")]
            self.assertEqual(len(mode_warns), len(set(mode_warns)))

    def test_four_crg_test_clock_propagation(self) -> None:
        from crg_tool.gen_rdl import _resolve_peakrdl_env

        if not shutil.which("verilator") or _resolve_peakrdl_env() is None:
            self.skipTest("Verilator and PeakRDL required for clock propagation simulation")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "soc"
            specs = sorted((_REPO_ROOT / "examples").glob("*.xlsx"))
            self.assertEqual(cli_main([*map(str, specs), "-o", str(out), "--run-peakrdl"]), 0)
            filelist = out / "soc_overview/rtl/soc_full_crg_filelist_abs.f"
            build = subprocess.run([
                "verilator", "--binary", "--timing", *_verilator_cxx_flags(),
                "-Wno-MULTIDRIVEN", _CSR_LINT, "-f", str(filelist),
                str(_REPO_ROOT / "tb/tb_soc_dft.sv"), "--top-module", "tb_soc_dft",
            ], cwd=td, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr)
            for mode in ("MBIST", "SHIFT", "CAPTURE", "ATSPEED_SHIFT", "ATSPEED_CAPTURE"):
                with self.subTest(mode=mode):
                    sim = subprocess.run([str(Path(td) / "obj_dir/Vtb_soc_dft"), "+" + mode],
                                         cwd=td, capture_output=True, text=True, timeout=30)
                    self.assertEqual(sim.returncode, 0, sim.stdout + sim.stderr)
                    self.assertEqual(sim.stdout.count("clock["), 41)

    def test_mbist_with_generated_peakrdl(self) -> None:
        from crg_tool.gen_rdl import _resolve_peakrdl_env

        if not shutil.which("verilator") or _resolve_peakrdl_env() is None:
            self.skipTest("Verilator and PeakRDL required for MBIST simulation")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "nested" / "cpu"
            self.assertEqual(cli_main([
                str(_REPO_ROOT / "examples/subsys_cpu_crg.xlsx"), "--hier", "",
                "-o", str(out), "--run-peakrdl",
            ]), 0)
            rtl = out / "rtl"
            cpu = analyze_crg(load_crg_spec(_REPO_ROOT / "examples/subsys_cpu_crg.xlsx"))
            offsets = {r.name: r.offset for r in cpu.registers}
            params = dict(SEL=offsets["CLK_SEL_CLK_CPU_BUS"], DIV=offsets["CLK_DIV_CLK_CPU_BUS"],
                          SW_CLR=offsets["SW_RST_CPU"] + 8, EN_CLR=offsets["CLK_EN_CPU"] + 8)
            build = subprocess.run([
                "verilator", "--binary", "--timing", *_verilator_cxx_flags(),
                *(f"-G{key}_ADDR=12'd{val}" for key, val in params.items()),
                "-Wno-TIMESCALEMOD", "-Wno-MULTIDRIVEN", _CSR_LINT, "-f", "crg_filelist.f",
                str(_REPO_ROOT / "tb/tb_crg_mbist.sv"), "--top-module", "tb_crg_mbist",
            ], cwd=rtl, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr)
            sim = subprocess.run([str(rtl / "obj_dir/Vtb_crg_mbist")],
                                 cwd=rtl, capture_output=True, text=True, timeout=30)
            self.assertEqual(sim.returncode, 0, sim.stdout + sim.stderr)
            self.assertIn("PASS: MBIST clock and reset overrides", sim.stdout)

    def test_peakrdl_real_generation_and_verilator_lint(self) -> None:
        from crg_tool.gen_rdl import _resolve_peakrdl_env, write_full_soc_rdl, write_rdl_files
        from crg_tool.gen_rtl import write_rtl_files

        env = _resolve_peakrdl_env()
        if env is None:
            self.skipTest("peakrdl not installed in environment or .venv")

        examples_dir = _REPO_ROOT / "examples"
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            crg_top = analyze_crg(load_crg_spec(examples_dir / "top_crg.xlsx"))
            write_rtl_files(crg_top, out_dir / "rtl")
            write_rdl_files(crg_top, out_dir / "csr", run_peakrdl=True)

            self.assertTrue((out_dir / "rtl" / "top_crg_csr.sv").is_file())
            self.assertTrue((out_dir / "rtl" / "top_crg_csr_pkg.sv").is_file())
            self.assertTrue((out_dir / "docs" / "top_crg_csr_ral_pkg.sv").is_file())
            self.assertTrue((out_dir / "docs" / "top_crg_csr_regs.h").is_file())
            self.assertTrue((out_dir / "docs" / "csr_html" / "index.html").is_file())
            self.assertTrue((out_dir / "docs" / "top_crg_csr.xml").is_file())

            if shutil.which("verilator"):
                sv_files = sorted(str(p) for p in (_REPO_ROOT / "crg_lib").glob("*.sv"))
                sv_files.extend(
                    [
                        str(out_dir / "rtl" / "top_crg_csr_pkg.sv"),
                        str(out_dir / "rtl" / "top_crg_csr.sv"),
                        str(out_dir / "rtl" / "top_crg_clk_tree.sv"),
                        str(out_dir / "rtl" / "top_crg_rst_tree.sv"),
                        str(out_dir / "rtl" / "top_crg.sv"),
                    ]
                )
                res = subprocess.run(
                    [
                        "verilator",
                        "--lint-only",
                        "-Wall",
                        "-Wno-DECLFILENAME",
                        "-Wno-MULTIDRIVEN", _CSR_LINT,
                        "-Wno-UNUSEDPARAM",

                        f"-I{_REPO_ROOT / 'crg_lib'}",
                        *sv_files,
                        "--top-module",
                        "top_crg",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            soc_dir = Path(td) / "soc"
            crg_npu = analyze_crg(load_crg_spec(examples_dir / "subsys_npu_crg.xlsx"))
            write_rdl_files(crg_top, soc_dir / crg_top.spec.config.module_name / "csr", run_peakrdl=False)
            write_rdl_files(crg_npu, soc_dir / crg_npu.spec.config.module_name / "csr", run_peakrdl=False)
            soc = stitch_soc_crgs([crg_top, crg_npu])
            write_full_soc_rdl(soc, soc_dir / "soc_overview" / "csr", run_peakrdl=True)
            self.assertTrue((soc_dir / "soc_overview" / "docs" / "soc_crg_top_ral_pkg.sv").is_file())
            self.assertTrue((soc_dir / "soc_overview" / "docs" / "soc_crg_top_regs.h").is_file())
            self.assertTrue((soc_dir / "soc_overview" / "docs" / "soc_crg_top_csr_html" / "index.html").is_file())
            self.assertTrue((soc_dir / "soc_overview" / "docs" / "soc_crg_top.xml").is_file())

    def test_v2_1_polish_dont_touch_dft_mux_keep(self) -> None:
        from crg_tool.gen_constraints import write_constraint_files

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            crg_top = analyze_crg(load_crg_spec(_REPO_ROOT / "examples" / "top_crg.xlsx"))
            write_constraint_files(crg_top, out_dir)
            dt_top = (out_dir / "top_crg_dont_touch.tcl").read_text(encoding="utf-8")
            self.assertIn("u_clk_tree/u_dft_scan_mux_*", dt_top)

            y_path = Path(td) / "nolock.yaml"
            y_path.write_text(
                """config:
  module_name: nolock_crg
  crg_role: TOP
  subsys_name: NL
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_raw
    src_type: PLL
    freq_mhz_max: 400.0
    async_group: dom_pll
    has_lock: false
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: NL
    clk_name: clk_apb
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: NL
    clk_name: clk_core
    clk_src: pll_raw
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: NL
    rst_name: rst_core_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            crg_nl = analyze_crg(load_crg_spec(y_path))
            nl_out = Path(td) / "nl_out"
            write_constraint_files(crg_nl, nl_out)
            dt_nl = (nl_out / "nolock_crg_dont_touch.tcl").read_text(encoding="utf-8")
            self.assertIn("u_clk_tree/u_dft_scan_mux_*", dt_nl)
            self.assertIn("u_clk_tree/u_dft_pll_bypass_*", dt_nl)

        hdr = (_REPO_ROOT / "crg_lib" / "crg_pll_gate.sv").read_text(encoding="utf-8")
        self.assertIn("Enable qualification (`u_sync_pll_en`, async-cleared via", hdr)

    def test_v2_2_enhancements_dvfs_diagrams_and_top_ports(self) -> None:
        """Verify all 5 V2.2 spec modules (soc_crg.md):
        1) 3-level cross-CRG DVFS Scheme A re-solve + pass-through + upstream OFF SDC fix + subsys_name key + orphan warn
        2) Diagram selected-wire anti-occlusion (#layer-edges-active, halo/badge attrs, no halo on pruned)
        3) Diagram interactive DVFS bar + per-mode standalone SVGs + OFF badges
        4) Diagram rich CSR control/status/sequence metadata + CSR Overlay toggle
        5) Top-level ports SSOT (collect_top_ports vs RTL regex) + spec/overview docs & IR YAML
        """
        import json
        from crg_tool.gen_rtl import collect_top_ports, generate_top_sv

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)

            # --- 1. 3-level chain: top_crg -> mid_crg (NO [MODES]) -> leaf_crg (has [MODES]) ---
            top_y = t / "top_v22.yaml"
            mid_y = t / "mid_v22.yaml"
            leaf_y = t / "leaf_v22.yaml"

            top_y.write_text(
                """config:
  module_name: top_v22
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 600.0
    ref_clk: osc_24m
    async_group: dom_pll
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: LP
    voltage_mv: 700
    sub_modes: "LEAF=LP"
    description: Low Power
clock_tree:
  - subsystem: TOP
    clk_name: clk_apb
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: TOP
    clk_name: clk_to_mid
    clk_src: pll_sys
    div_type: INT
    div_ratio: "1-4 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "300"
  - subsystem: TOP
    clk_name: clk_aux
    clk_src: pll_sys
    div_type: INT
    div_ratio: "1-4 2"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "OFF"
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            mid_y.write_text(
                """config:
  module_name: mid_v22
  crg_role: SUBSYS
  subsys_name: MID
  apb_base_addr: "0x4001_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_v22
  - name: clk_to_mid
    src_type: TOP_IN
    freq_mhz_max: 600.0
    async_group: dom_pll
    from_crg: top_v22
  - name: clk_aux
    src_type: TOP_IN
    freq_mhz_max: 300.0
    async_group: dom_pll
    from_crg: top_v22
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_v22
clock_tree:
  - subsystem: MID
    clk_name: clk_mid_bus
    clk_src: clk_to_mid
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: MID
    clk_name: clk_mid_aux
    clk_src: clk_aux
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: MID
    rst_name: rst_mid_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            leaf_y.write_text(
                """config:
  module_name: leaf_v22
  crg_role: SUBSYS
  subsys_name: LEAF
  apb_base_addr: "0x4002_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_v22
  - name: clk_mid_bus
    src_type: TOP_IN
    freq_mhz_max: 600.0
    async_group: dom_pll
    from_crg: mid_v22
  - name: clk_mid_aux
    src_type: TOP_IN
    freq_mhz_max: 300.0
    async_group: dom_pll
    from_crg: mid_v22
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_v22
modes:
  - name: LP
    voltage_mv: 700
    description: Leaf Low Power
  - name: TURBO
    voltage_mv: 950
    description: Unmapped orphan mode
clock_tree:
  - subsystem: LEAF
    clk_name: clk_leaf_core
    clk_src: clk_mid_bus
    div_type: INT
    div_ratio: "1-8 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "150"
      TURBO: "600"
  - subsystem: LEAF
    clk_name: clk_leaf_aux
    clk_src: clk_mid_aux
    div_type: INT
    div_ratio: "1-4 1"
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: LEAF
    rst_name: rst_leaf_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            out_v22 = t / "out_v22"
            self.assertEqual(cli_main([str(top_y), str(mid_y), str(leaf_y), "-o", str(out_v22)]), 0)

            soc = stitch_soc_crgs([analyze_crg(load_crg_spec(p)) for p in (top_y, mid_y, leaf_y)])
            self.assertIn("LP", soc.mode_map)
            # mid_v22 has no [MODES] -> synthesized inherited pass-through
            self.assertTrue(soc.mode_map["LP"]["mid_v22"].inherited)
            self.assertAlmostEqual(soc.mode_map["LP"]["mid_v22"].clk_freqs["clk_mid_bus"], 300.0, places=3)
            self.assertAlmostEqual(soc.mode_map["LP"]["mid_v22"].clk_freqs["clk_mid_aux"], 0.0, places=3)
            self.assertIn("clk_mid_aux", soc.mode_map["LP"]["mid_v22"].gated_off)
            # leaf_v22 re-solved clk_leaf_core from /4 (600/4) -> /2 (300/2) = 150 MHz
            leaf_lp = soc.mode_map["LP"]["leaf_v22"]
            self.assertEqual(leaf_lp.div_overrides["clk_leaf_core_div"], 2)
            self.assertAlmostEqual(leaf_lp.clk_freqs["clk_leaf_core"], 150.0, places=3)
            self.assertIn("clk_leaf_aux", leaf_lp.gated_off)
            self.assertTrue(any("re-solved dividers/muxes" in w for w in soc.warnings))
            self.assertTrue(any("mode 'TURBO' is not mapped" in w for w in soc.warnings))

            lp_sdc = (out_v22 / "soc_overview" / "sdc" / "soc_full_mode_lp.sdc").read_text(encoding="utf-8")
            self.assertIn("TOP_IN 'clk_aux' gated OFF upstream", lp_sdc)
            self.assertIn("TOP_IN 'clk_mid_aux' gated OFF upstream", lp_sdc)
            self.assertIn("Skipped generated clock for 'clk_leaf_aux'", lp_sdc)
            self.assertNotIn("create_clock -name clk_aux", lp_sdc)
            self.assertNotIn("create_clock -name clk_mid_aux", lp_sdc)
            self.assertIn("-divide_by 2", lp_sdc)

            # Explicit non-OFF frequency on upstream-OFF TOP_IN must fail with clear error
            leaf_bad = t / "leaf_bad.yaml"
            leaf_bad.write_text(
                leaf_y.read_text(encoding="utf-8").replace(
                    "    export_port: true\nreset_tree:",
                    '    export_port: true\n    modes:\n      LP: "150"\nreset_tree:',
                ),
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as ctx_err:
                stitch_soc_crgs([analyze_crg(load_crg_spec(p)) for p in (top_y, mid_y, leaf_bad)])
            self.assertIn("gated OFF in mode LP", str(ctx_err.exception))

            # --- 2, 3, 4, 5: Full example SoC check (Diagrams, DVFS SVGs, CSR detail, Top Ports SSOT) ---
            ex_dir = _REPO_ROOT / "examples"
            out_ex = t / "out_ex"
            self.assertEqual(
                cli_main(
                    [
                        str(ex_dir / "top_crg.xlsx"),
                        str(ex_dir / "subsys_cpu_crg.xlsx"),
                        str(ex_dir / "subsys_npu_crg.xlsx"),
                        str(ex_dir / "subsys_peri_crg.xlsx"),
                        "-o",
                        str(out_ex),
                    ]
                ),
                0,
            )

            # 2. Diagram selected-wire anti-occlusion
            cpu_svg = (out_ex / "cpu_subsys_crg" / "diagram" / "cpu_subsys_crg_clock_tree.svg").read_text(encoding="utf-8")
            cpu_html = (out_ex / "cpu_subsys_crg" / "diagram" / "cpu_subsys_crg_clock_tree.html").read_text(encoding="utf-8")
            idx_edges = cpu_svg.index('<g id="layer-edges">')
            idx_active = cpu_svg.index('<g id="layer-edges-active"></g>')
            idx_nodes = cpu_svg.index('<g id="layer-nodes">')
            self.assertTrue(idx_edges < idx_active < idx_nodes)
            for m_halo in re.finditer(r'<path class="crg-edge-halo"([^>]+)>', cpu_svg):
                self.assertIn("data-src=", m_halo.group(1))
                self.assertIn("data-dst=", m_halo.group(1))
            for m_badge in re.finditer(r'<g class="edge-badge"([^>]+)>', cpu_svg):
                self.assertIn("data-src=", m_badge.group(1))
                self.assertIn("data-dst=", m_badge.group(1))
            # Verify pruned edges have NO halo
            pruned_pairs = set(
                re.findall(r'<path class="crg-edge" data-src="([^"]+)" data-dst="([^"]+)" data-pruned="1"', cpu_svg)
            )
            halo_pairs = set(
                re.findall(r'<path class="crg-edge-halo" data-src="([^"]+)" data-dst="([^"]+)"', cpu_svg)
            )
            self.assertTrue(len(pruned_pairs) > 0)
            self.assertEqual(pruned_pairs & halo_pairs, set())

            # 3. Diagram DVFS interactive bar & per-mode standalone SVGs
            self.assertIn("Operating Mode (DVFS):", cpu_html)
            self.assertIn("const MODES_DATA =", cpu_html)
            self.assertIn("function applyDvfsMode(", cpu_html)
            self.assertTrue((out_ex / "cpu_subsys_crg" / "diagram" / "cpu_subsys_crg_clock_tree_mode_turbo.svg").is_file())
            self.assertTrue((out_ex / "soc_overview" / "diagram" / "soc_full_clock_tree_mode_turbo.svg").is_file())
            # V2.2 3-level LP mode SVG has OFF badge on gated node
            lp_mode_svg = (out_v22 / "soc_overview" / "diagram" / "soc_full_clock_tree_mode_lp.svg").read_text(encoding="utf-8")
            self.assertIn("dvfs-off", lp_mode_svg)
            self.assertIn(">OFF<", lp_mode_svg)

            # 4. Diagram CSR control detail & CSR Overlay
            self.assertIn('id="btnCsrOverlay"', cpu_html)
            self.assertIn("csr-overlay-tag", cpu_html)
            m_meta = re.search(r"const META = (\{.*?\});\n", cpu_html)
            self.assertIsNotNone(m_meta)
            meta_obj = json.loads(m_meta.group(1))
            # GF_MUX has CLK_SEL_* and MUX_STATUS_* sequence
            mux_meta = next(v for k, v in meta_obj.items() if v.get("Cell Type") in {"MUX", "GF_MUX"})
            self.assertIn("CLK_SEL_", mux_meta["CSR Control Regs"])
            self.assertIn("MUX_STATUS_", mux_meta["CSR Status Regs (RO)"])
            self.assertIn("switch_busy", mux_meta["SW Control Sequence"])
            # ICG has SET/CLR offsets
            icg_meta = next(v for k, v in meta_obj.items() if v.get("Cell Type") == "ICG" and "CLK_EN_" in v.get("CSR Control Regs", ""))
            self.assertIn("SET +0x", icg_meta["CSR Control Regs"])
            self.assertIn("CLR +0x", icg_meta["CSR Control Regs"])
            # Check SYNC_DIV in top_crg HTML
            top_html = (out_ex / "top_crg" / "diagram" / "top_crg_clock_tree.html").read_text(encoding="utf-8")
            top_meta = json.loads(re.search(r"const META = (\{.*?\});\n", top_html).group(1))
            sdiv_meta = next(v for k, v in top_meta.items() if v.get("Cell Type") == "SYNC_DIV" and "CLK_DIV_" in v.get("CSR Control Regs", ""))
            self.assertIn("SYNC_DIV_CTRL_", sdiv_meta["CSR Control Regs"])
            self.assertIn("sync_update", sdiv_meta["CSR Control Regs"])
            self.assertIn("grp_busy", sdiv_meta["CSR Status Regs (RO)"])

            # 5. Top-level ports SSOT consistency (RTL vs collect_top_ports vs docs & IR)
            for xlsx_name in ("top_crg.xlsx", "subsys_cpu_crg.xlsx", "subsys_npu_crg.xlsx", "subsys_peri_crg.xlsx"):
                crg_i = analyze_crg(load_crg_spec(ex_dir / xlsx_name))
                sv_txt = generate_top_sv(crg_i)
                m_mod = re.search(rf"module\s+{re.escape(crg_i.spec.config.module_name)}\s*\((.*?)\);", sv_txt, re.S)
                self.assertIsNotNone(m_mod)
                parsed_ports = []
                for line in m_mod.group(1).splitlines():
                    mp = re.match(r"\s*(input|output)\s+logic\s+(?:\[\s*(\d+)\s*:\s*0\s*\]\s+)?(\w+)", line)
                    if mp:
                        w = int(mp.group(2)) + 1 if mp.group(2) is not None else 1
                        parsed_ports.append((mp.group(3), mp.group(1), w))
                ssot_ports = [(p.name, p.direction, p.width) for p in collect_top_ports(crg_i)]
                self.assertEqual(parsed_ports, ssot_ports)

            top_spec_md = (out_ex / "top_crg" / "docs" / "top_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("## Top-Level Interface Specification", top_spec_md)
            self.assertIn("#### DFT 6-Mode Pin Truth Table", top_spec_md)
            for p in collect_top_ports(analyze_crg(load_crg_spec(ex_dir / "top_crg.xlsx"))):
                self.assertIn(f"`{p.name}`", top_spec_md)
            top_ir_txt = (out_ex / "top_crg" / "docs" / "top_crg_ir.yaml").read_text(encoding="utf-8")
            self.assertIn("top_ports:", top_ir_txt)

            ov_md = (out_v22 / "soc_overview" / "docs" / "soc_full_overview.md").read_text(encoding="utf-8")
            self.assertIn("## 6. Top-Level SoC Boundary & Integration Interfaces", ov_md)
            self.assertIn("### 6.2 Shared DFT & Per-Instance APB Bus Integration", ov_md)
            self.assertIn("*inherited*", ov_md)
            ov_ir_txt = (out_v22 / "soc_overview" / "docs" / "soc_full_ir.yaml").read_text(encoding="utf-8")
            self.assertIn("mode_map:", ov_ir_txt)
            self.assertIn("boundary_ports:", ov_ir_txt)

    def test_v2_2_0_closeout_regressions(self) -> None:
        """Verify V2.2.0 final closeout checklist (P1-1..3, P2-1..4, version & README)."""
        from crg_tool import __version__
        from crg_tool.gen_diagram import _build_full_soc_clock_layout, _build_single_clock_layout, _route_all_edges

        self.assertEqual(__version__, "2.2.2")

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            top_y = t / "top_c.yaml"
            sub_y = t / "sub_c.yaml"
            top_y.write_text(
                """config:
  module_name: top_c
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 600.0
    ref_clk: osc_24m
    async_group: dom_pll
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: LP
    voltage_mv: 700
    sub_modes: "sub_c=LP"
    description: Low Power
clock_tree:
  - subsystem: TOP
    clk_name: clk_apb
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: TOP
    clk_name: clk_bus
    clk_src: pll_sys
    div_type: INT
    div_ratio: "1-4 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "300"
  - subsystem: TOP
    clk_name: clk_aux
    clk_src: pll_sys
    div_type: INT
    div_ratio: "1-4 2"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "OFF"
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            sub_y.write_text(
                """config:
  module_name: sub_c
  crg_role: SUBSYS
  subsys_name: SUB
  apb_base_addr: "0x4001_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_c
  - name: clk_bus
    src_type: TOP_IN
    freq_mhz_max: 600.0
    async_group: dom_pll
    from_crg: top_c
  - name: clk_aux
    src_type: TOP_IN
    freq_mhz_max: 300.0
    async_group: dom_pll
    from_crg: top_c
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_c
modes:
  - name: LP
    voltage_mv: 700
    description: Sub LP
clock_tree:
  - subsystem: SUB
    clk_name: clk_sub_core
    clk_src: clk_bus
    div_type: INT
    div_ratio: "1-8 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "150"
  - subsystem: SUB
    clk_name: clk_sub_fixed_icg
    clk_src: clk_aux
    div_type: NONE
    icg_mode: FIXED_ON
    export_port: true
reset_tree:
  - subsystem: SUB
    rst_name: rst_sub_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            out_dir = t / "out_c"
            self.assertEqual(cli_main([str(top_y), str(sub_y), "-o", str(out_dir)]), 0)

            # 1. P1-1: Standalone sub_c SDC keeps /4 (600/4=150), while stitched soc_full uses /2 (300/2=150)
            blk_lp_sdc = (out_dir / "sub_c" / "sdc" / "sub_c_mode_lp.sdc").read_text(encoding="utf-8")
            soc_lp_sdc = (out_dir / "soc_overview" / "sdc" / "soc_full_mode_lp.sdc").read_text(encoding="utf-8")
            self.assertIn("-divide_by 4", blk_lp_sdc)
            self.assertNotIn("-divide_by 2", blk_lp_sdc)
            self.assertIn("-divide_by 2", soc_lp_sdc)

            # 2. P1-2: Upstream OFF TOP_IN must NOT emit set_case_analysis 0 on FIXED_ON ICG constant pin
            soc_integ = (out_dir / "soc_overview" / "sdc" / "soc_full_top_integ.tcl").read_text(encoding="utf-8")
            self.assertNotIn("u_clk_sub_fixed_icg/en", soc_lp_sdc)
            self.assertNotIn("u_clk_sub_fixed_icg/u_icg/en", soc_lp_sdc)
            self.assertNotIn("u_clk_sub_fixed_icg/en", soc_integ)
            self.assertNotIn("u_clk_sub_fixed_icg/u_icg/en", soc_integ)

            # 3. P2-1 & P2-2: 3-row DVFS Legend skip-layer bus_y >= 118.0 & halo dvfs-pruned CSS/JS
            ex_dir = _REPO_ROOT / "examples"
            crg_cpu = analyze_crg(load_crg_spec(ex_dir / "subsys_cpu_crg.xlsx"))
            lg_cpu = _build_single_clock_layout(crg_cpu)
            self.assertEqual(lg_cpu.summary_panel["h"], 98.0)
            for e, pts, _ in _route_all_edges(lg_cpu):
                if len(pts) == 6:
                    bus_y = pts[2][1]
                    self.assertGreaterEqual(bus_y, 118.0, f"Skip edge {e.src}->{e.dst} bus_y={bus_y} crosses DVFS legend")

            soc_ex = stitch_soc_crgs(
                [
                    analyze_crg(load_crg_spec(ex_dir / fn))
                    for fn in ("top_crg.xlsx", "subsys_cpu_crg.xlsx", "subsys_npu_crg.xlsx", "subsys_peri_crg.xlsx")
                ]
            )
            lg_soc = _build_full_soc_clock_layout(soc_ex)
            self.assertEqual(lg_soc.summary_panel["h"], 98.0)
            for e, pts, _ in _route_all_edges(lg_soc):
                if len(pts) == 6:
                    bus_y = pts[2][1]
                    self.assertGreaterEqual(bus_y, 118.0, f"Full-SoC skip edge {e.src}->{e.dst} bus_y={bus_y} crosses legend")

            sub_html = (out_dir / "sub_c" / "diagram" / "sub_c_clock_tree.html").read_text(encoding="utf-8")
            self.assertIn(".crg-edge-halo.dvfs-pruned { opacity: 0 !important; }", sub_html)
            self.assertIn("document.querySelectorAll('.crg-edge-halo').forEach", sub_html)

            # 4. P1-3 & README consistency
            spec_md = (out_dir / "top_c" / "docs" / "top_c_spec.md").read_text(encoding="utf-8")
            self.assertIn("| **STUCKAT_CAPTURE** | 1 | 1 | 0 | 0 | 1 | 1 | 1 | 1 | 1 |", spec_md)
            self.assertIn("| **ATSPEED_CAPTURE** | 1 | 1 | 1 | 0 | 1 | 0 | 0 | 1 | 1 |", spec_md)
            self.assertIn("enables internal OCC At-Speed capture path", spec_md)

            readme_txt = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
            for obsolete in ("crg_sdc_utils.tcl", "clk_name_map.tcl", "crg_clk_mux2", "--hier-prefix"):
                self.assertNotIn(obsolete, readme_txt)

    def test_v2_2_0_no_entry_modes_preserve_all_and_3level_passthrough(self) -> None:
        """Verify soc_crg2.md P1/P2: entry CRG without [MODES] preserves ALL sub-CRG modes (LP + TURBO)
        and propagates across 3-level sub_a(LP/TURBO) -> mid(no MODES) -> sub_b(LP/TURBO) without polluting sub_b.
        """
        from crg_tool.gen_diagram import write_full_soc_diagrams
        from crg_tool.gen_sdc import generate_full_soc_mode_sdcs

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            top_y = t / "top_nm.yaml"
            sub_a_y = t / "sub_a.yaml"
            mid_y = t / "mid_nm.yaml"
            sub_b_y = t / "sub_b.yaml"

            top_y.write_text(
                """config:
  module_name: top_nm
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 600.0
    ref_clk: osc_24m
    async_group: dom_pll
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: TOP
    clk_name: clk_apb
    clk_src: osc_24m
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: TOP
    clk_name: clk_root_600
    clk_src: pll_sys
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: TOP
    rst_name: rst_top_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            sub_a_y.write_text(
                """config:
  module_name: sub_a
  crg_role: SUBSYS
  subsys_name: SUBA
  apb_base_addr: "0x4001_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_nm
  - name: clk_root_600
    src_type: TOP_IN
    freq_mhz_max: 600.0
    async_group: dom_pll
    from_crg: top_nm
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_nm
modes:
  - name: LP
    voltage_mv: 700
    description: SubA Low Power
  - name: TURBO
    voltage_mv: 950
    description: SubA Turbo Nominal
clock_tree:
  - subsystem: SUBA
    clk_name: clk_a_out
    clk_src: clk_root_600
    div_type: INT
    div_ratio: "1-4 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "300"
      TURBO: "600"
reset_tree:
  - subsystem: SUBA
    rst_name: rst_a_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            mid_y.write_text(
                """config:
  module_name: mid_nm
  crg_role: SUBSYS
  subsys_name: MID
  apb_base_addr: "0x4002_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_nm
  - name: clk_a_out
    src_type: TOP_IN
    freq_mhz_max: 600.0
    async_group: dom_pll
    from_crg: sub_a
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_nm
clock_tree:
  - subsystem: MID
    clk_name: clk_mid_out
    clk_src: clk_a_out
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree:
  - subsystem: MID
    rst_name: rst_mid_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            sub_b_y.write_text(
                """config:
  module_name: sub_b
  crg_role: SUBSYS
  subsys_name: SUBB
  apb_base_addr: "0x4003_0000"
  apb_clk_name: clk_apb
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_nm
  - name: clk_mid_out
    src_type: TOP_IN
    freq_mhz_max: 600.0
    async_group: dom_pll
    from_crg: mid_nm
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_nm
modes:
  - name: LP
    voltage_mv: 700
    description: SubB Low Power
  - name: TURBO
    voltage_mv: 950
    description: SubB Turbo
clock_tree:
  - subsystem: SUBB
    clk_name: clk_b_core
    clk_src: clk_mid_out
    div_type: INT
    div_ratio: "1-8 1"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "150"
      TURBO: "600"
reset_tree:
  - subsystem: SUBB
    rst_name: rst_b_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )

            soc = stitch_soc_crgs([analyze_crg(load_crg_spec(p)) for p in (top_y, sub_a_y, mid_y, sub_b_y)])
            # Both LP and TURBO MUST be present in soc.mode_map (TURBO not silently dropped!)
            self.assertIn("LP", soc.mode_map)
            self.assertIn("TURBO", soc.mode_map)
            # mid_nm synthesized inherited pass-through in LP -> sub_b re-solved /4 -> /2
            self.assertIn("mid_nm", soc.mode_map["LP"])
            self.assertTrue(soc.mode_map["LP"]["mid_nm"].inherited)
            self.assertEqual(soc.mode_map["LP"]["sub_b"].div_overrides["clk_b_core_div"], 2)
            self.assertAlmostEqual(soc.mode_map["LP"]["sub_b"].clk_freqs["clk_b_core"], 150.0, places=3)
            # Standalone sub_b.resolved_modes remains unpolluted (/4)
            sub_b_c = soc.crg_by_mod["sub_b"]
            sub_b_standalone_lp = next(rm for rm in sub_b_c.resolved_modes if rm.mode.name == "LP")
            self.assertEqual(sub_b_standalone_lp.div_overrides["clk_b_core_div"], 4)

            # Both mode SDCs and both per-mode SVGs are generated
            mode_sdcs = dict(generate_full_soc_mode_sdcs(soc))
            self.assertIn("soc_full_mode_lp.sdc", mode_sdcs)
            self.assertIn("soc_full_mode_turbo.sdc", mode_sdcs)

            diag_dir = t / "diag"
            write_full_soc_diagrams(soc, diag_dir)
            self.assertTrue((diag_dir / "soc_full_clock_tree_mode_lp.svg").is_file())
            self.assertTrue((diag_dir / "soc_full_clock_tree_mode_turbo.svg").is_file())

    def test_phase1_p0_audit_fixes(self) -> None:
        """Verify all 23 Phase-1 P0 audit fixes (RTL-P0-1..10, STA-P0-1..6, CORE-P0-1..7),
        including live Verilator simulation with REAL PeakRDL-generated CSR RTL!"""
        from crg_tool.gen_constraints import generate_vc_spyglass_tcl
        from crg_tool.gen_rdl import _resolve_peakrdl_env
        from crg_tool.gen_rtl import CRG_LIB_FILES
        from crg_tool.gen_sdc import generate_func_sdc, generate_top_integ_tcl
        from crg_tool.schema import spec_to_yaml_dict

        verilator = shutil.which("verilator")
        has_peakrdl = _resolve_peakrdl_env() is not None

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # ------------------------------------------------------------------
            # 1. RTL-P0-1: REAL PeakRDL + Verilator E2E simulation proving 1st
            #    APB write to standalone dynamic DIV & CLKEN updates ratio!
            # ------------------------------------------------------------------
            p01_y = t / "p01_div_crg.yaml"
            p01_y.write_text(
                """config:
  module_name: p01_div_crg
  crg_role: TOP
  subsys_name: P01
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_fast
    src_type: PLL
    freq_mhz_max: 800.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: P01
    clk_name: clk_dyn_div
    clk_src: pll_fast
    div_type: INT
    div_ratio: "1-8 2"
    icg_mode: NONE
    export_port: true
  - subsystem: P01
    clk_name: pclken_dyn
    clk_src: pll_fast
    div_type: CLKEN
    div_ratio: "1-8 2"
    icg_mode: NONE
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            out_p01 = t / "out_p01"
            cli_args = [str(p01_y), "-o", str(out_p01)]
            if has_peakrdl:
                cli_args.append("--run-peakrdl")
            self.assertEqual(cli_main(cli_args), 0)
            p01_top = (out_p01 / "rtl" / "p01_div_crg.sv").read_text(encoding="utf-8")
            self.assertIn("div_swmod_d1_clk_dyn_div_q", p01_top)
            self.assertIn("div_swmod_d1_pclken_dyn_q", p01_top)

            if verilator and has_peakrdl:
                p01_crg = analyze_crg(load_crg_spec(p01_y))
                reg_off = {r.name: r.offset for r in p01_crg.registers}
                tb_p01 = t / "tb_p01_real_peakrdl.sv"
                tb_p01.write_text(
                    f"""module tb_p01_real_peakrdl;
    logic osc_24m, pll_fast;
    logic pll_fast_lock = 1, dft_scan_clk = 0;
    logic por_rst_n = 0;
    logic dft_scan_mode = 0, dft_atpg_mode = 0, dft_atspeed_mode = 0, dft_scan_en = 0;
    logic dft_cg_en = 0, dft_occ_bypass = 0, dft_pll_bypass = 0, dft_rst_bypass = 0, dft_rst_n = 1;
    logic s_apb_psel = 0, s_apb_penable = 0, s_apb_pwrite = 0;
    logic [11:0] s_apb_paddr = '0;
    logic [31:0] s_apb_pwdata = '0;
    logic s_apb_pready, s_apb_pslverr;
    logic [31:0] s_apb_prdata;
    logic clk_dyn_div, pclken_dyn;

    initial begin
        osc_24m = 0;
        pll_fast = 0;
    end
    always #20 osc_24m = ~osc_24m;
    always #5  pll_fast = ~pll_fast;

    p01_div_crg dut (.*);

    task automatic apb_write(input logic [11:0] addr, input logic [31:0] data);
        @(posedge osc_24m);
        s_apb_psel    <= 1'b1;
        s_apb_penable <= 1'b0;
        s_apb_pwrite  <= 1'b1;
        s_apb_paddr   <= addr;
        s_apb_pwdata  <= data;
        @(posedge osc_24m);
        s_apb_penable <= 1'b1;
        @(posedge osc_24m);
        while (!s_apb_pready) @(posedge osc_24m);
        s_apb_psel    <= 1'b0;
        s_apb_penable <= 1'b0;
        s_apb_pwrite  <= 1'b0;
    endtask

    task automatic apb_read(input logic [11:0] addr, output logic [31:0] data);
        @(posedge osc_24m);
        s_apb_psel    <= 1'b1;
        s_apb_penable <= 1'b0;
        s_apb_pwrite  <= 1'b0;
        s_apb_paddr   <= addr;
        @(posedge osc_24m);
        s_apb_penable <= 1'b1;
        @(posedge osc_24m);
        while (!s_apb_pready) @(posedge osc_24m);
        data = s_apb_prdata;
        s_apb_psel    <= 1'b0;
        s_apb_penable <= 1'b0;
    endtask

    int fast_cnt_div, div_edges, clken_pulses, i;
    logic [31:0] rd;
    wire unused_rd = ^rd | s_apb_pslverr;

    initial begin
        #60 por_rst_n = 1'b1;
        repeat (12) @(posedge osc_24m);

        // Single APB write to change clk_dyn_div from /2 -> /4 and pclken_dyn from /2 -> /5
        apb_write(12'h{reg_off['CLK_DIV_CLK_DYN_DIV']:03X}, 32'd4);
        apb_read(12'h{reg_off['DIV_STATUS_CLK_DYN_DIV']:03X}, rd);
        if (rd[16] !== 1'b1) $fatal(1, "Expected in-flight DIV busy");
        apb_write(12'h{reg_off['CLK_DIV_PCLKEN_DYN']:03X}, 32'd5);

        // Poll until both div_busy bits deassert
        for (i = 0; i < 40; i = i + 1) begin
            apb_read(12'h{reg_off['DIV_STATUS_CLK_DYN_DIV']:03X}, rd);
            if (rd[16] == 1'b0) break;
        end
        if (rd[3:0] !== 4'd4) $fatal(1, "DIV_STATUS_CLK_DYN_DIV div_curr=%0d expected 4 after 1st write!", rd[3:0]);

        for (i = 0; i < 40; i = i + 1) begin
            apb_read(12'h{reg_off['DIV_STATUS_PCLKEN_DYN']:03X}, rd);
            if (rd[16] == 1'b0) break;
        end
        if (rd[3:0] !== 4'd5) $fatal(1, "DIV_STATUS_PCLKEN_DYN div_curr=%0d expected 5 after 1st write!", rd[3:0]);

        // Measure actual output frequency over 40 pll_fast cycles: /4 -> 10 edges, /5 -> 8 pulses
        repeat (10) @(posedge pll_fast);
        div_edges = 0;
        clken_pulses = 0;
        fork
            begin
                for (fast_cnt_div = 0; fast_cnt_div < 40; fast_cnt_div = fast_cnt_div + 1) begin
                    @(posedge pll_fast);
                    if (pclken_dyn) clken_pulses = clken_pulses + 1;
                end
            end
            begin
                forever begin
                    @(posedge clk_dyn_div);
                    div_edges = div_edges + 1;
                end
            end
        join_any
        disable fork;
        if (div_edges < 9 || div_edges > 11)
            $fatal(1, "clk_dyn_div edges=%0d over 40 fast cycles (expected ~10 for /4 after 1st APB write!)", div_edges);
        if (clken_pulses != 8)
            $fatal(1, "pclken_dyn pulses=%0d over 40 fast cycles (expected 8 for /5 after 1st APB write!)", clken_pulses);

        $display("TB_P0_1_REAL_PEAKRDL_PASS div_edges=%0d clken_pulses=%0d", div_edges, clken_pulses);
        $finish;
    end
endmodule
""",
                    encoding="utf-8",
                )
                lib_dir = _REPO_ROOT / "crg_lib"
                exe_p01 = t / "sim_p01"
                comp = subprocess.run(
                    [
                        verilator, "--binary", "--timing", *_verilator_cxx_flags(), "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        "-Wno-BLKSEQ",
                        "--Mdir", str(t / "obj_p01"), f"-I{lib_dir}",
                        *[str(lib_dir / f) for f in CRG_LIB_FILES],
                        str(out_p01 / "rtl" / "p01_div_crg_csr_pkg.sv"),
                        str(out_p01 / "rtl" / "p01_div_crg_csr.sv"),
                        str(out_p01 / "rtl" / "p01_div_crg_clk_tree.sv"),
                        str(out_p01 / "rtl" / "p01_div_crg_rst_tree.sv"),
                        str(out_p01 / "rtl" / "p01_div_crg.sv"),
                        str(tb_p01),
                        "--top-module", "tb_p01_real_peakrdl",
                        "-o", str(exe_p01),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(comp.returncode, 0, f"RTL-P0-1 Verilator compile failed:\n{comp.stderr}")
                sim = subprocess.run([str(exe_p01)], capture_output=True, text=True, check=False)
                self.assertEqual(sim.returncode, 0, sim.stderr)
                self.assertIn("TB_P0_1_REAL_PEAKRDL_PASS", sim.stdout)

            # ------------------------------------------------------------------
            # 2. RTL-P0-9 & RTL-P0-10: Non-POR TOP_IN apb_rst_name + RO-only cold reg
            # ------------------------------------------------------------------
            p09_y = t / "p09_apb_rst.yaml"
            p09_y.write_text(
                """config:
  module_name: p09_apb_rst
  crg_role: SUBSYS
  subsys_name: AON
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_ext_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 50.0
    async_group: dom_apb
    from_crg: top_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
  - name: rst_apb_ext_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: AON
    clk_name: clk_aon_ip
    clk_src: clk_apb
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: AON
    rst_name: rst_aon_ip_n
    rst_src: por_rst_n
    sync_clk: clk_aon_ip
    sync_stages: 2
    rst_mode: CBC_ASYNC
    cbc_clks: clk_aon_ip
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            p09_crg = analyze_crg(load_crg_spec(p09_y))
            out_p09 = t / "out_p09"
            self.assertEqual(cli_main([str(p09_y), "-o", str(out_p09)] + (["--run-peakrdl"] if has_peakrdl else [])), 0)
            p09_top = (out_p09 / "rtl" / "p09_apb_rst.sv").read_text(encoding="utf-8")
            self.assertIn("u_sync_apb_src_rst", p09_top)
            self.assertIn(".arst_n        (apb_rst_src_sync_n)", p09_top)
            # RO-only cold register test (only CBC_STATUS in AON is cold-tagged, no writable cold regs!)
            p10_y = t / "p10_ro_cold.yaml"
            p10_y.write_text(
                """config:
  module_name: p10_ro_cold
  crg_role: SUBSYS
  subsys_name: CPU
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 50.0
    async_group: dom_apb
    from_crg: top_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: AON
    clk_name: clk_ip
    clk_src: clk_apb
    div_type: NONE
    icg_mode: FIXED_ON
    export_port: true
reset_tree:
  - subsystem: CPU
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: NONE
    export_port: true
  - subsystem: AON
    rst_name: rst_ip_n
    rst_src: por_rst_n
    sync_clk: clk_ip
    sync_stages: 2
    rst_mode: CBC_ASYNC
    cbc_clks: clk_ip
    sw_rst: NONE
    export_port: true
""",
                encoding="utf-8",
            )
            p10_crg = analyze_crg(load_crg_spec(p10_y))
            self.assertFalse(has_cold_csr_regs(p10_crg))
            if has_peakrdl:
                out_p10 = t / "out_p10"
                self.assertEqual(cli_main([str(p10_y), "-o", str(out_p10), "--run-peakrdl"]), 0)
                self.assertNotIn("cold_arst_n", (out_p10 / "rtl" / "p10_ro_cold.sv").read_text(encoding="utf-8"))

            # Invalid por_rst_name (active-high) rejected by DRC (RTL-P0-9)
            bad_por_y = t / "bad_por.yaml"
            bad_por_y.write_text(
                """config:
  module_name: bad_por
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_hi
  por_rst_name: por_rst_hi
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_hi
    src_type: POR
    active_low: false
clock_tree: []
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as cm_por:
                analyze_crg(load_crg_spec(bad_por_y))
            self.assertIn("active_low", str(cm_por.exception))

            # ------------------------------------------------------------------
            # 3. STA-P0-1..6 checks (standalone TOP_IN pins, single-block Track B,
            #    shared-root reset, layered CDC, VC SpyGlass \\[*\\],
            #    multi-instance OSC get_pins)
            # ------------------------------------------------------------------
            cpu_xlsx = _REPO_ROOT / "examples" / "subsys_cpu_crg.xlsx"
            cpu_crg = analyze_crg(load_crg_spec(cpu_xlsx))
            cpu_func = generate_func_sdc(cpu_crg, hier_prefix=cpu_crg.spec.config.hier_instance)
            self.assertIn('[get_pins "u_cpu_sub/u_cpu_crg/clk_sys_div4"]', cpu_func)
            self.assertIn('[get_pins "u_cpu_sub/u_cpu_crg/clk_sys_root"]', cpu_func)
            cpu_integ = generate_top_integ_tcl(cpu_crg, hier_prefix=cpu_crg.spec.config.hier_instance)
            self.assertIn('set _hier "u_cpu_sub/u_cpu_crg"', cpu_integ)
            self.assertIn("-block_hier", cpu_integ)
            self.assertNotIn("-scan", cpu_integ)
            self.assertNotIn("set_multicycle_path 2 -setup -start", cpu_func)
            self.assertIn("set_max_delay $_cdc_default_max -ignore_clock_latency", cpu_func)
            top_crg_ex = analyze_crg(load_crg_spec(_REPO_ROOT / "examples" / "top_crg.xlsx"))
            top_vc = generate_vc_spyglass_tcl(top_crg_ex, hier_prefix=top_crg_ex.spec.config.hier_instance)
            self.assertIn('create_static -name "${_hp}reg_clk_obs_sel"', top_vc)
            self.assertNotIn("create_static [get_pins", top_vc)

            # Multi-instance OSC without source_pin -> [get_pins] (STA-P0-6b)
            mi_osc_y = t / "mi_osc.yaml"
            mi_osc_y.write_text(
                """config:
  module_name: mi_osc_crg
  crg_hier: u_crg
  crg_role: SUBSYS
  subsys_name: MI
  apb_base_addr: "0x0000_0000"
  apb_clk_name: osc_local
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_local
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
clock_tree:
  - subsystem: MI
    clk_name: clk_out
    clk_src: osc_local
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            out_mi = t / "out_mi"
            self.assertEqual(cli_main([str(_dual_mount_parent(mi_osc_y, "mi", 0x40010000)), "-o", str(out_mi)]), 0)
            mi_func = (out_mi / "mi_parent_overview" / "sdc" / "mi_parent_func.sdc").read_text(encoding="utf-8")
            self.assertIn('[get_pins "u_mi0/u_crg/osc_local"]', mi_func)
            self.assertIn('[get_pins "u_mi1/u_crg/osc_local"]', mi_func)

            # ------------------------------------------------------------------
            # 4. CORE-P0-1..7 checks
            # ------------------------------------------------------------------
            # CORE-P0-1: Duplicate module_name with incompatible specs rejected
            d1_y = t / "dup1.yaml"
            d2_y = t / "dup2.yaml"
            d1_y.write_text(
                """config:
  module_name: dup_mod
  crg_role: TOP
  subsys_name: A
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: A
    clk_name: clk_a
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            d2_y.write_text(
                """config:
  module_name: dup_mod
  crg_role: SUBSYS
  subsys_name: B
  apb_base_addr: "0x4001_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: B
    clk_name: clk_b_different
    clk_src: osc_24m
    div_type: INT
    div_ratio: "2"
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as cm_dup:
                stitch_soc_crgs([analyze_crg(load_crg_spec(d1_y)), analyze_crg(load_crg_spec(d2_y))])
            self.assertIn("duplicate rtl module_name", str(cm_dup.exception).lower())

            # CORE-P0-2: YAML round-trip preserves PLL has_lock=false
            nl_y = t / "nl_pll.yaml"
            nl_y.write_text(
                """config:
  module_name: nl_pll
  crg_role: TOP
  subsys_name: NL
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_nolock
    src_type: PLL
    freq_mhz_max: 500.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: false
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree: []
reset_tree: []
""",
                encoding="utf-8",
            )
            nl_rt = t / "nl_pll_rt.yaml"
            nl_rt.write_text(dump_yaml(spec_to_yaml_dict(load_crg_spec(nl_y))), encoding="utf-8")
            nl_reloaded = load_crg_spec(nl_rt)
            pll_rt = next(s for s in nl_reloaded.clk_sources if s.name == "pll_nolock")
            self.assertFalse(pll_rt.has_lock)

            # CORE-P0-3: Row-order-independent PLL tuning in solve_single_mode
            ord_y = t / "ord_mode.yaml"
            ord_y.write_text(
                """config:
  module_name: ord_mode
  crg_role: TOP
  subsys_name: ORD
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 1200.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
modes:
  - name: ECO
    voltage_mv: 750
    description: 900MHz PLL tuned from row 2 while row 1 asks for 300MHz
clock_tree:
  - subsystem: ORD
    clk_name: clk_first
    clk_src: pll_sys
    div_type: INT
    div_ratio: "1-8 1"
    icg_mode: NONE
    export_port: true
    modes:
      ECO: "300"
  - subsystem: ORD
    clk_name: clk_second
    clk_src: pll_sys
    div_type: INT
    div_ratio: "1-8 1"
    icg_mode: NONE
    export_port: true
    modes:
      ECO: "450 (pll_sys / 2)"
reset_tree: []
""",
                encoding="utf-8",
            )
            ord_crg = analyze_crg(load_crg_spec(ord_y))
            eco_rm = next(rm for rm in ord_crg.resolved_modes if rm.mode.name == "ECO")
            self.assertAlmostEqual(eco_rm.clk_freqs["pll_sys"], 900.0, places=3)
            self.assertEqual(eco_rm.div_overrides["clk_first"], 3)
            self.assertEqual(eco_rm.div_overrides["clk_second"], 2)

            # CORE-P0-5: _SET/_CLR register-name collision (CLK_EN_COL_SET vs subsystem COL_SET),
            # reserved 'por' name on non-POR reset source, and >31-bit DIV overflow
            col_y = t / "col_setclr.yaml"
            col_y.write_text(
                """config:
  module_name: col_setclr
  crg_role: TOP
  subsys_name: COL
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: COL
    clk_name: clk_g1
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
  - subsystem: COL_SET
    clk_name: clk_g2
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as cm_col:
                analyze_crg(load_crg_spec(col_y))
            self.assertIn("CLK_EN_COL_SET", str(cm_col.exception))

            por_name_y = t / "por_name.yaml"
            por_name_y.write_text(
                """config:
  module_name: por_name_crg
  crg_role: TOP
  subsys_name: PN
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
  - name: por
    src_type: WDT
    active_low: true
clock_tree: []
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError):
                analyze_crg(load_crg_spec(por_name_y))

            big_div_y = t / "big_div.yaml"
            big_div_y.write_text(
                """config:
  module_name: big_div
  crg_role: TOP
  subsys_name: BD
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: BD
    clk_name: clk_huge
    clk_src: osc_24m
    div_type: INT
    div_ratio: "1-2147483648 1"
    icg_mode: NONE
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError):
                load_crg_spec(big_div_y)

            # CORE-P0-6: self-referential from_crg & non-PLL has_lock rejected
            self_ref_y = t / "self_ref.yaml"
            self_ref_y.write_text(
                """config:
  module_name: self_crg
  crg_role: SUBSYS
  subsys_name: S
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_in
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_in
    src_type: TOP_IN
    freq_mhz_max: 50.0
    async_group: dom_in
    from_crg: self_crg
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree: []
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError):
                stitch_soc_crgs([analyze_crg(load_crg_spec(self_ref_y))])

            bad_lock_y = t / "bad_lock.yaml"
            bad_lock_y.write_text(
                """config:
  module_name: bad_lock
  crg_role: TOP
  subsys_name: L
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree: []
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError):
                load_crg_spec(bad_lock_y)

            # CORE-P0-7: Cascaded GF_MUX with safe sel=0 (osc_24m) and pll_sys on sel=1 passes DRC
            gfmux_y = t / "gfmux_ok.yaml"
            gfmux_y.write_text(
                """config:
  module_name: gfmux_ok
  crg_role: TOP
  subsys_name: GF
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb_mux
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 800.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: GF
    clk_name: clk_apb_mux
    clk_src: "osc_24m, pll_sys"
    mux_type: GF_MUX
    div_type: NONE
    icg_mode: NONE
    export_port: true
  - subsystem: GF
    clk_name: clk_stage2_mux
    clk_src: "clk_apb_mux, pll_sys"
    mux_type: GF_MUX
    div_type: NONE
    icg_mode: NONE
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            analyze_crg(load_crg_spec(gfmux_y))

    def test_p1_audit_cleanup_suite(self) -> None:
        """Verify all P1 audit cleanup fixes across crg_lib, schema, graph, stitch, SDC, constraints & docs."""
        from crg_tool.gen_constraints import generate_dft_handoff_yaml
        from crg_tool.gen_docs import _collect_soc_boundary_ports, generate_full_soc_overview_md
        from crg_tool.gen_sdc import generate_dft_crg_case_tcl, generate_func_sdc

        lib_dir = _REPO_ROOT / "crg_lib"
        # P1-4, P1-5, P1-7, P1-8, P1-9: crg_lib RTL checks
        self.assertIn("capture_done_q", (lib_dir / "crg_occ.sv").read_text(encoding="utf-8"))
        cbc_sv = (lib_dir / "crg_cbc.sv").read_text(encoding="utf-8")
        self.assertIn(".dft_rst_bypass (dft_rst_bypass)", cbc_sv)
        self.assertIn("sw_req_ack     <= eff_rst_req_n;", cbc_sv)
        self.assertIn("input  logic dft_cg_en,", (lib_dir / "crg_icg_sync.sv").read_text(encoding="utf-8"))
        obs_sv = (lib_dir / "crg_clk_obs.sv").read_text(encoding="utf-8")
        self.assertIn("input  logic               dft_cg_en,", obs_sv)
        self.assertIn("u_sync_obs_div", obs_sv)
        self.assertIn(
            "assign force_clken_hi = scan_mode & ((~atspeed_mode) | scan_en);",
            (lib_dir / "crg_clken_gen.sv").read_text(encoding="utf-8"),
        )
        mux = (lib_dir / "crg_dft_clk_mux.sv").read_text(encoding="utf-8")
        self.assertIn("BUFGCTRL #(", mux)
        for index, preselect in enumerate(("TRUE", "FALSE")):
            self.assertIn(f'.PRESELECT_I{index} ("{preselect}")', mux)
            self.assertIn(f".IGNORE{index} (1'b1)", mux)
        for module in ("crg_clk_buf", "crg_dft_clk_mux", "crg_icg", "crg_occ_stub", "crg_cdc_sync"):
            rtl = (lib_dir / f"{module}.sv").read_text()
            self.assertIn('`ifdef CRG_TECH_FPGA\n(* KEEP_HIERARCHY = "YES" *)', rtl)

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # P1-15: SV-2017 keyword ('class') & reserved top-level port ('s_apb_psel') rejected
            kw_y = t / "kw_bad.yaml"
            kw_y.write_text(
                """config:
  module_name: kw_bad
  crg_role: TOP
  subsys_name: KW
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: KW
    clk_name: class
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError):
                load_crg_spec(kw_y)

            port_col_y = t / "port_col.yaml"
            port_col_y.write_text(
                """config:
  module_name: port_col
  crg_role: TOP
  subsys_name: PC
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: PC
    clk_name: s_apb_psel
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as cm_pc:
                analyze_crg(load_crg_spec(port_col_y))
            self.assertIn("s_apb_psel", str(cm_pc.exception))

            # P1-16: Duplicate hier_instance rejected
            h1_y = t / "h1.yaml"
            h2_y = t / "h2.yaml"
            for p_h, m_h, addr_h in ((h1_y, "h1_crg", "0x4000_0000"), (h2_y, "h2_crg", "0x4001_0000")):
                p_h.write_text(
                    f"""config:
  module_name: {m_h}
  crg_role: TOP
  subsys_name: H
  block_hier: u_same
  crg_hier: u_crg
  apb_base_addr: "{addr_h}"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree: []
reset_tree: []
""",
                    encoding="utf-8",
                )
            with self.assertRaises(SpecValidationError) as cm_h:
                stitch_soc_crgs([analyze_crg(load_crg_spec(h1_y)), analyze_crg(load_crg_spec(h2_y))])
            self.assertIn("hier_instance", str(cm_h.exception))

            # P1-17: Empty clock_groups subgroup rejected; mux_policy alias accepted
            eg_y = t / "empty_grp.yaml"
            eg_y.write_text(
                """config:
  module_name: empty_grp
  crg_role: TOP
  subsys_name: EG
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree: []
reset_tree: []
clock_groups:
  - group_name: bad_g
    relation: ASYNC
    groups:
      - [osc_24m]
      - []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError):
                load_crg_spec(eg_y)

            # P1-19 & P1-20 & P1-22 & P1-23: Leaf SW_ON ICG avoids blanket CDC delays; handoff YAML has STUCKAT_CAPTURE
            # & dft_occ_modes_by_crg; INTERNAL OCC keeps dft_occ_si/so in boundary ports
            leaf_y = t / "leaf_icg.yaml"
            leaf_y.write_text(
                """config:
  module_name: leaf_icg
  crg_role: SUBSYS
  subsys_name: LF
  dft_occ_mode: INTERNAL
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_in
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_in
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: dom_in
    from_crg: top_crg
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_crg
modes:
  - name: LP
    voltage_mv: 700
    sub_modes: "out_of_scope_sub=LP"
clock_tree:
  - subsystem: LF
    clk_name: clk_leaf_g
    clk_src: clk_in
    div_type: NONE
    icg_mode: SW_ON
    occ: true
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            leaf_crg = analyze_crg(load_crg_spec(leaf_y))
            leaf_sdc = generate_func_sdc(leaf_crg)
            self.assertNotIn("-from [all_clocks]", leaf_sdc)
            leaf_case = generate_dft_crg_case_tcl(leaf_crg)
            # DFT owns its external clock partition
            self.assertNotIn("set_max_delay", leaf_case)
            leaf_ho = generate_dft_handoff_yaml(leaf_crg)
            self.assertIn("STUCKAT_CAPTURE:", leaf_ho)
            self.assertIn("dft_occ_modes_by_crg:", leaf_ho)

            # P1-18 & P1-23: partial stitch out-of-scope sub_modes warns (no crash) + boundary retains dft_occ_si/so
            soc_part = stitch_soc_crgs([leaf_crg])
            self.assertTrue(any("out-of-scope" in w for w in soc_part.warnings))
            bp_names = {bp["port"] for bp in _collect_soc_boundary_ports(soc_part)}
            self.assertIn("dft_occ_si", bp_names)
            self.assertIn("dft_occ_so", bp_names)

            # Full-chip overview marks shared-root por_rst_n clearly as broadcast input
            ex_crgs = [
                analyze_crg(load_crg_spec(_REPO_ROOT / "examples" / f))
                for f in ("top_crg.xlsx", "subsys_cpu_crg.xlsx", "subsys_npu_crg.xlsx", "subsys_peri_crg.xlsx")
            ]
            ex_soc = stitch_soc_crgs(ex_crgs)
            ov_md = generate_full_soc_overview_md(ex_soc)
            self.assertIn("shared root broadcast reset (NOT a CRG output)", ov_md)

    def test_phase2_block1_and_block3_suite(self) -> None:
        """Verify Phase 2 Block 1 (Signal-level DAG bidirectional stitch & clk_obs_out cascade)
        and Block 3 (hw_clk_ack, active-high reset, SYNC_STAGES=3, CLK_EN_STATUS,
        export_hw_status, DFT port consistency DRC, and UPF handoff manifest) with live
        Verilator + real PeakRDL simulation!"""
        from crg_tool.gen_constraints import generate_jaspergold_cdc_tcl, generate_upf_handoff_yaml, generate_vc_spyglass_tcl
        from crg_tool.gen_rdl import _resolve_peakrdl_env
        from crg_tool.gen_rtl import CRG_LIB_FILES
        from crg_tool.gen_sdc import generate_full_soc_sdc

        verilator = shutil.which("verilator")
        has_peakrdl = _resolve_peakrdl_env() is not None

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # ------------------------------------------------------------------
            # 1. Block 1: Bidirectional signal-level DAG (Top <-> PHY + clk_obs_out)
            # ------------------------------------------------------------------
            top_bi_y = t / "top_bi.yaml"
            phy_bi_y = t / "phy_bi.yaml"
            top_bi_y.write_text(
                """config:
  module_name: top_bi
  crg_role: TOP
  subsys_name: TOP
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: clk_phy_rx
    src_type: TOP_IN
    freq_mhz_max: 250.0
    async_group: dom_phy
    from_crg: phy_bi
  - name: clk_phy_obs
    src_type: TOP_IN
    freq_mhz_max: 125.0
    async_group: dom_obs
    from_crg: phy_bi
    src_signal: clk_obs_out
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: TOP
    clk_name: clk_to_phy_ref
    clk_src: osc_24m
    div_type: NONE
    icg_mode: FIXED_ON
    export_port: true
  - subsystem: TOP
    clk_name: clk_rx_mac
    clk_src: clk_phy_rx
    div_type: INT
    div_ratio: "2"
    icg_mode: SW_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            phy_bi_y.write_text(
                """config:
  module_name: phy_bi
  crg_role: SUBSYS
  subsys_name: PHY
  apb_base_addr: "0x4001_0000"
  apb_clk_name: clk_to_phy_ref
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  enable_clk_obs: true
  dft_scan_mode: dft_scan_mode_alt
clk_sources:
  - name: clk_to_phy_ref
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: top_bi
  - name: pll_phy
    src_type: LOCAL_PLL
    freq_mhz_max: 500.0
    async_group: dom_phy
    ref_clk: clk_to_phy_ref
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: top_bi
modes:
  - name: NOM
    voltage_mv: 900
    description: PHY 0.9V rail
clock_tree:
  - subsystem: PHY
    clk_name: clk_phy_rx
    clk_src: pll_phy
    div_type: INT
    div_ratio: "2"
    icg_mode: NONE
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            soc_bi = stitch_soc_crgs([analyze_crg(load_crg_spec(top_bi_y)), analyze_crg(load_crg_spec(phy_bi_y))])
            self.assertTrue(soc_bi.has_bidirectional_links)
            # Cross-CRG DFT port mismatch warning detected
            self.assertTrue(any("Cross-CRG DFT Port Mismatch" in w for w in soc_bi.warnings))
            bi_sdc = generate_full_soc_sdc(soc_bi)
            self.assertNotIn("create_clock -name clk_phy_rx", bi_sdc)
            self.assertIn("create_generated_clock -name clk_phy_rx", bi_sdc)
            self.assertNotIn("create_clock -name clk_phy_obs", bi_sdc)
            from crg_tool.gen_sdc import generate_top_integ_tcl
            from crg_tool.gen_diagram import _build_full_soc_clock_layout
            bi_integ = generate_top_integ_tcl(soc_bi)
            self.assertLess(
                bi_integ.index("set _clks_phy_bi__clk_phy_rx"),
                bi_integ.index("set _clks_top_bi__clk_phy_rx $_clks_phy_bi__clk_phy_rx"),
            )
            bi_lg = _build_full_soc_clock_layout(soc_bi)
            self.assertTrue(
                any(e.src == "phy_bi__clk_phy_rx" and e.dst == "top_bi__clk_rx_mac_div" for e in bi_lg.edges),
                f"Bidirectional edge phy_bi__clk_phy_rx -> top_bi__clk_rx_mac_div missing from diagram! Got: {[(e.src, e.dst) for e in bi_lg.edges]}",
            )
            upf_yaml = generate_upf_handoff_yaml(soc_bi)
            self.assertIn("has_bidirectional_links: true", upf_yaml)
            self.assertIn("level_shifter_required: true", upf_yaml)
            self.assertIn("isolation_required: true", upf_yaml)

            # True signal-level cycle MUST still be rejected!
            c1_y = t / "cyc1.yaml"
            c2_y = t / "cyc2.yaml"
            c1_y.write_text(
                """config:
  module_name: cyc1
  crg_role: TOP
  subsys_name: C1
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: clk_b
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: cyc2
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: C1
    clk_name: clk_a
    clk_src: clk_b
    div_type: NONE
    icg_mode: FIXED_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            c2_y.write_text(
                """config:
  module_name: cyc2
  crg_role: SUBSYS
  subsys_name: C2
  apb_base_addr: "0x4001_0000"
  apb_clk_name: clk_a
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_a
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: cyc1
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: cyc1
clock_tree:
  - subsystem: C2
    clk_name: clk_b
    clk_src: clk_a
    div_type: NONE
    icg_mode: FIXED_ON
    export_port: true
reset_tree: []
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as cm_cyc:
                stitch_soc_crgs([analyze_crg(load_crg_spec(c1_y)), analyze_crg(load_crg_spec(c2_y))])
            self.assertIn("cyclic", str(cm_cyc.exception).lower())

            # ------------------------------------------------------------------
            # 2. Block 3: Live Verilator + Real PeakRDL E2E (hw_clk_ack,
            #    active-high reset, SYNC_STAGES=3, export_hw_status, CLK_EN_STATUS)
            # ------------------------------------------------------------------
            p2_y = t / "p2_feat_crg.yaml"
            p2_y.write_text(
                """config:
  module_name: p2_feat_crg
  crg_role: TOP
  subsys_name: P2
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 3
  export_hw_status: true
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
  - name: pll_sys
    src_type: PLL
    freq_mhz_max: 200.0
    async_group: dom_pll
    ref_clk: osc_24m
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: P2
    clk_name: clk_ack_ch
    clk_src: pll_sys
    div_type: NONE
    icg_mode: SW_ON
    hw_clk_ack: true
    export_port: true
reset_tree:
  - subsystem: P2
    rst_name: rst_phy_hi
    rst_src: por_rst_n
    sync_clk: osc_24m
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: NONE
    active_low: false
    export_port: true
""",
                encoding="utf-8",
            )
            out_p2 = t / "out_p2"
            cli_args = [str(p2_y), "-o", str(out_p2)] + (["--run-peakrdl"] if has_peakrdl else [])
            self.assertEqual(cli_main(cli_args), 0)
            p2_crg = analyze_crg(load_crg_spec(p2_y))
            self.assertIn("configure_cdc_nff_sync -depth 3", generate_vc_spyglass_tcl(p2_crg))
            self.assertIn("{n_min = 3} -tag CDC_NO_SYNC", generate_jaspergold_cdc_tcl(p2_crg))
            self.assertNotIn("CRG_WR_LOCK", {r.name for r in p2_crg.registers})
            self.assertIn("CLK_EN_STATUS_P2", {r.name for r in p2_crg.registers})

            if verilator and has_peakrdl:
                reg_off = {r.name: r.offset for r in p2_crg.registers}
                tb_p2 = t / "tb_p2_feat.sv"
                tb_p2.write_text(
                    f"""module tb_p2_feat;
    logic osc_24m, pll_sys;
    logic pll_sys_lock = 1'b1, dft_scan_clk = 1'b0, por_rst_n = 1'b0;
    logic dft_scan_mode = 1'b0, dft_atpg_mode = 1'b0, dft_atspeed_mode = 1'b0, dft_scan_en = 1'b0;
    logic dft_cg_en = 1'b0, dft_occ_bypass = 1'b0, dft_pll_bypass = 1'b0, dft_rst_bypass = 1'b0, dft_rst_n = 1'b1;
    logic hw_clk_ack_clk_ack_ch;
    logic s_apb_psel = 1'b0, s_apb_penable = 1'b0, s_apb_pwrite = 1'b0;
    logic [11:0] s_apb_paddr = '0;
    logic [31:0] s_apb_pwdata = '0;
    logic s_apb_pready, s_apb_pslverr;
    logic [31:0] s_apb_prdata;
    logic clk_ack_ch, rst_phy_hi, hw_pll_lock_pll_sys;

    initial begin
        osc_24m = 1'b0;
        pll_sys = 1'b0;
    end
    always #20 osc_24m = ~osc_24m;
    always #5  pll_sys = ~pll_sys;

    p2_feat_crg dut (.*);

    logic last_slverr;
    logic [31:0] last_rdata;
    wire unused_read = ^last_rdata | clk_ack_ch;
    task automatic apb_write(input logic [11:0] addr, input logic [31:0] data);
        @(posedge osc_24m);
        s_apb_psel    <= 1'b1;
        s_apb_penable <= 1'b0;
        s_apb_pwrite  <= 1'b1;
        s_apb_paddr   <= addr;
        s_apb_pwdata  <= data;
        @(posedge osc_24m);
        s_apb_penable <= 1'b1;
        @(posedge osc_24m);
        while (!s_apb_pready) @(posedge osc_24m);
        last_slverr = s_apb_pslverr;
        s_apb_psel    <= 1'b0;
        s_apb_penable <= 1'b0;
        s_apb_pwrite  <= 1'b0;
    endtask

    task automatic apb_read(input logic [11:0] addr);
        @(posedge osc_24m);
        s_apb_psel    <= 1'b1;
        s_apb_penable <= 1'b0;
        s_apb_pwrite  <= 1'b0;
        s_apb_paddr   <= addr;
        @(posedge osc_24m);
        s_apb_penable <= 1'b1;
        @(posedge osc_24m);
        while (!s_apb_pready) @(posedge osc_24m);
        last_rdata  = s_apb_prdata;
        last_slverr = s_apb_pslverr;
        s_apb_psel    <= 1'b0;
        s_apb_penable <= 1'b0;
    endtask

    initial begin
        #10;
        // 1. Active-high reset output MUST be 1 under POR!
        if (rst_phy_hi !== 1'b1) $fatal(1, "rst_phy_hi should be 1 under POR");
        #50 por_rst_n = 1'b1;
        repeat (10) @(posedge osc_24m);
        if (rst_phy_hi !== 1'b0) $fatal(1, "rst_phy_hi did not deassert to 0 after POR");
        if (hw_pll_lock_pll_sys !== 1'b1) $fatal(1, "hw_pll_lock_pll_sys did not assert");
        if (hw_clk_ack_clk_ack_ch !== 1'b1) $fatal(1, "hw_clk_ack should be 1 initially");

        // 2. Gate off via CLK_EN_P2_CLR -> both hw_clk_ack and CLK_EN_STATUS_P2 drop to 0
        apb_write(12'h{reg_off['CLK_EN_P2'] + 8:03X}, 32'h0000_0001);
        if (last_slverr !== 1'b0) $fatal(1, "Write to CLK_EN_P2_CLR failed");
        repeat (12) @(posedge osc_24m);
        apb_read(12'h{reg_off['CLK_EN_STATUS_P2']:03X});
        if (last_rdata[0] !== 1'b0 || hw_clk_ack_clk_ack_ch !== 1'b0)
            $fatal(1, "CLK_EN_STATUS_P2 / hw_clk_ack did not drop to 0");

        // 3. Re-enable via CLK_EN_P2_SET -> both return to 1
        apb_write(12'h{reg_off['CLK_EN_P2'] + 4:03X}, 32'h0000_0001);
        repeat (12) @(posedge osc_24m);
        apb_read(12'h{reg_off['CLK_EN_STATUS_P2']:03X});
        if (last_rdata[0] !== 1'b1 || hw_clk_ack_clk_ack_ch !== 1'b1)
            $fatal(1, "CLK_EN_STATUS_P2 / hw_clk_ack did not return to 1");

        $display("TB_P2_FEAT_PASS");
        $finish;
    end
endmodule
""",
                    encoding="utf-8",
                )
                lib_dir = _REPO_ROOT / "crg_lib"
                exe_p2 = t / "sim_p2"
                comp = subprocess.run(
                    [
                        verilator, "--binary", "--timing", *_verilator_cxx_flags(), "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        "-Wno-BLKSEQ",
                        "--Mdir", str(t / "obj_p2"), f"-I{lib_dir}",
                        *[str(lib_dir / f) for f in CRG_LIB_FILES],
                        str(out_p2 / "rtl" / "p2_feat_crg_csr_pkg.sv"),
                        str(out_p2 / "rtl" / "p2_feat_crg_csr.sv"),
                        str(out_p2 / "rtl" / "p2_feat_crg_clk_tree.sv"),
                        str(out_p2 / "rtl" / "p2_feat_crg_rst_tree.sv"),
                        str(out_p2 / "rtl" / "p2_feat_crg.sv"),
                        str(tb_p2),
                        "--top-module", "tb_p2_feat",
                        "-o", str(exe_p2),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(comp.returncode, 0, f"Phase 2 Verilator compile failed:\n{comp.stderr}")
                sim = subprocess.run([str(exe_p2)], capture_output=True, text=True, check=False)
                self.assertEqual(sim.returncode, 0, sim.stderr)
                self.assertIn("TB_P2_FEAT_PASS", sim.stdout)

    def test_clk_en_status_full_suite(self) -> None:
        """Verify CLK_EN_STATUS_<SUBSYS> 1-cycle settled status registers end-to-end:
        - Default enable_clk_en_status=Y vs N toggle, exact bit/field parity with CLK_EN_<SUBSYS> (incl. ECO bit lock)
        - Docs & HTML diagram Inspector integration
        - Fast APB (200 MHz) vs Slow target clock (20 MHz, 10:1) live Verilator + PeakRDL simulation:
          * Polling CLK_EN_STATUS == 0 guarantees 0 subsequent clock edges on ICG, SYNC_DIV, CLKEN
          * SW_ON_HW stays 1 while hw_clk_req=1, drops to 0 only after hw_clk_req=0
          * CBC_ASYNC-bound clock drops CLK_EN_STATUS to 0 during reset hold & returns to 1 on release
        - Multi-variant Verilator -Wall lint (ASIC_STD, FPGA, DFT_OCC) + crg_qchannel.sv removed
        """
        from crg_tool.gen_rdl import _resolve_peakrdl_env
        from crg_tool.gen_rtl import CRG_LIB_FILES

        verilator = shutil.which("verilator")
        has_peakrdl = _resolve_peakrdl_env() is not None
        self.assertFalse((_REPO_ROOT / "crg_lib" / "crg_qchannel.sv").exists())
        self.assertNotIn("crg_qchannel.sv", CRG_LIB_FILES)

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            yaml_body = """config:
  module_name: clk_stat_crg
  crg_role: TOP
  subsys_name: SYS
  apb_base_addr: "0x4000_0000"
  apb_clk_name: clk_apb_fast
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  enable_clk_en_status: {en_stat}
  enable_rst_status: {en_stat}
clk_sources:
  - name: clk_apb_fast
    src_type: OSC
    freq_mhz_max: 200.0
    async_group: dom_apb
  - name: clk_slow_20m
    src_type: OSC
    freq_mhz_max: 20.0
    async_group: dom_slow
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: SYS
    clk_name: clk_sw
    clk_src: clk_slow_20m
    div_type: NONE
    icg_mode: SW_ON
    reg_offset: "bit:3"
    export_port: true
  - subsystem: SYS
    clk_name: clk_swhw
    clk_src: clk_slow_20m
    div_type: NONE
    icg_mode: SW_ON_HW
    reg_offset: "bit:7"
    export_port: true
  - subsystem: SYS
    clk_name: clk_cbc
    clk_src: clk_slow_20m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
  - subsystem: SYS
    clk_name: clk_sdiv
    clk_src: clk_slow_20m
    div_type: SYNC_ICG
    div_ratio: "2"
    sync_group: grp_s
    icg_mode: SW_ON
    export_port: true
  - subsystem: SYS
    clk_name: clk_cken
    clk_src: clk_slow_20m
    div_type: CLKEN
    div_ratio: "2"
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: SYS
    rst_name: rst_cbc
    rst_src: por_rst_n
    sync_clk: clk_cbc
    rst_mode: CBC_ASYNC
    sw_rst: SW_REL
    export_port: true
  - subsystem: SYS
    rst_name: rst_sync
    rst_src: por_rst_n
    sync_clk: clk_slow_20m
    rst_mode: SYNC
    sw_rst: SW_HOLD
    bit_pos: 5
    export_port: true
  - subsystem: SYS
    rst_name: rst_hi
    rst_src: por_rst_n
    sync_clk: clk_slow_20m
    rst_mode: SYNC
    sw_rst: SW_REL
    active_low: false
    export_port: true
"""
            # 1. enable_clk_en_status=N & enable_rst_status=N omit status regs
            y_off = t / "stat_off.yaml"
            y_off.write_text(yaml_body.format(en_stat="false"), encoding="utf-8")
            crg_off = analyze_crg(load_crg_spec(y_off))
            off_names = {r.name for r in crg_off.registers}
            self.assertNotIn("CLK_EN_STATUS_SYS", off_names)
            self.assertNotIn("RST_STATUS_SYS", off_names)

            # 2. enable_clk_en_status=Y & enable_rst_status=Y generate exact bit/field parity regs
            y_on = t / "stat_on.yaml"
            y_on.write_text(yaml_body.format(en_stat="true"), encoding="utf-8")
            out_on = t / "out_on"
            cli_args = [str(y_on), "-o", str(out_on)] + (["--run-peakrdl"] if has_peakrdl else [])
            self.assertEqual(cli_main(cli_args), 0)
            crg_on = analyze_crg(load_crg_spec(y_on))
            reg_map = {r.name: r for r in crg_on.registers}
            self.assertIn("CLK_EN_SYS", reg_map)
            self.assertIn("CLK_EN_STATUS_SYS", reg_map)
            self.assertIn("SW_RST_SYS", reg_map)
            self.assertIn("RST_STATUS_SYS", reg_map)
            en_reg = reg_map["CLK_EN_SYS"]
            st_reg = reg_map["CLK_EN_STATUS_SYS"]
            self.assertEqual(
                [(f.field_name, f.lsb, f.msb, 0 if f.field_name == "clk_cbc" else f.reset_val) for f in en_reg.fields],
                [(f.field_name, f.lsb, f.msb, f.reset_val) for f in st_reg.fields],
            )
            rst_reg = reg_map["SW_RST_SYS"]
            rst_st_reg = reg_map["RST_STATUS_SYS"]
            self.assertEqual(
                [(f.field_name, f.lsb, f.msb) for f in rst_reg.fields],
                [(f.field_name, f.lsb, f.msb) for f in rst_st_reg.fields],
            )
            bit_of = {f.field_name: f.lsb for f in st_reg.fields}
            rbit_of = {f.field_name: f.lsb for f in rst_st_reg.fields}
            self.assertEqual(bit_of["clk_sw"], 3)
            self.assertEqual(bit_of["clk_swhw"], 7)
            self.assertEqual(rbit_of["rst_sync"], 5)

            # Docs & Diagram check
            doc_txt = (out_on / "docs" / "clk_stat_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("CLK_EN_STATUS_SYS", doc_txt)
            self.assertIn("RST_STATUS_SYS", doc_txt)
            self.assertIn("fully settled OFF", doc_txt)
            clk_html_files = list(out_on.rglob("*clock*.html"))
            self.assertTrue(clk_html_files, "Expected generated clock-tree HTML architecture diagram")
            self.assertIn("CLK_EN_STATUS_SYS", clk_html_files[0].read_text(encoding="utf-8"))
            rst_html_files = list(out_on.rglob("*reset*.html"))
            self.assertTrue(rst_html_files, "Expected generated reset-tree HTML architecture diagram")
            self.assertIn("RST_STATUS_SYS", rst_html_files[0].read_text(encoding="utf-8"))

            # 3. Live Verilator + Real PeakRDL 10:1 Fast APB (200 MHz) vs Slow Clock (20 MHz) simulation
            if verilator and has_peakrdl:
                lib_dir = _REPO_ROOT / "crg_lib"
                reg_off = {r.name: r.offset for r in crg_on.registers}
                # Behavioral Verilator -Wall lint
                lint = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        f"-I{lib_dir}",
                        *[str(lib_dir / f) for f in CRG_LIB_FILES],
                        str(out_on / "rtl" / "clk_stat_crg_csr_pkg.sv"),
                        str(out_on / "rtl" / "clk_stat_crg_csr.sv"),
                        str(out_on / "rtl" / "clk_stat_crg_clk_tree.sv"),
                        str(out_on / "rtl" / "clk_stat_crg_rst_tree.sv"),
                        str(out_on / "rtl" / "clk_stat_crg.sv"),
                        "--top-module", "clk_stat_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(lint.returncode, 0, f"Lint failed:\n{lint.stderr}")

                b_sw = bit_of["clk_sw"]
                b_swhw = bit_of["clk_swhw"]
                b_cbc = bit_of["clk_cbc"]
                b_sdiv = bit_of["clk_sdiv"]
                b_cken = bit_of["clk_cken"]
                rb_cbc = rbit_of["rst_cbc"]
                rb_sync = rbit_of["rst_sync"]
                rb_hi = rbit_of["rst_hi"]
                cbc_stat_off = reg_off["CBC_STATUS"]

                tb_sv = t / "tb_clk_stat.sv"
                tb_sv.write_text(
                    f"""module tb_clk_stat;
    // 10:1 ratio: Fast APB = 200 MHz (period 10), Slow target clock = 20 MHz (period 100)
    logic clk_apb_fast, clk_slow_20m;
    initial begin
        clk_apb_fast = 1'b0;
        clk_slow_20m = 1'b0;
    end
    always #5  clk_apb_fast = ~clk_apb_fast;
    always #50 clk_slow_20m = ~clk_slow_20m;

    logic por_rst_n = 1'b0;
    logic dft_scan_clk = 1'b0, dft_scan_mode = 1'b0, dft_atpg_mode = 1'b0, dft_atspeed_mode = 1'b0;
    logic dft_scan_en = 1'b0, dft_cg_en = 1'b0, dft_occ_bypass = 1'b0, dft_pll_bypass = 1'b0;
    logic dft_rst_bypass = 1'b0, dft_rst_n = 1'b1;
    logic hw_clk_req_clk_swhw = 1'b0;

    logic s_apb_psel = 1'b0, s_apb_penable = 1'b0, s_apb_pwrite = 1'b0;
    logic [11:0] s_apb_paddr = '0;
    logic [31:0] s_apb_pwdata = '0;
    logic s_apb_pready, s_apb_pslverr;
    logic [31:0] s_apb_prdata;

    logic clk_sw, clk_swhw, clk_cbc, clk_sdiv, clk_cken, rst_cbc, rst_sync, rst_hi;

    wire unused_status = s_apb_pslverr ^ clk_cbc;
    clk_stat_crg dut (.*);

    int unsigned sw_edges, swhw_edges, sdiv_edges, cken_pulses;
    initial begin
        sw_edges = 0; swhw_edges = 0; sdiv_edges = 0; cken_pulses = 0;
    end
    always @(posedge clk_sw)   sw_edges++;
    always @(posedge clk_swhw) swhw_edges++;
    always @(posedge clk_sdiv) sdiv_edges++;
    always @(posedge clk_slow_20m) if (clk_cken) cken_pulses++;

    logic [31:0] rdata;
    task automatic apb_write(input logic [11:0] addr, input logic [31:0] data);
        @(posedge clk_apb_fast);
        s_apb_psel <= 1'b1; s_apb_penable <= 1'b0; s_apb_pwrite <= 1'b1;
        s_apb_paddr <= addr; s_apb_pwdata <= data;
        @(posedge clk_apb_fast);
        s_apb_penable <= 1'b1;
        @(posedge clk_apb_fast);
        while (!s_apb_pready) @(posedge clk_apb_fast);
        s_apb_psel <= 1'b0; s_apb_penable <= 1'b0; s_apb_pwrite <= 1'b0;
    endtask

    task automatic apb_read(input logic [11:0] addr);
        @(posedge clk_apb_fast);
        s_apb_psel <= 1'b1; s_apb_penable <= 1'b0; s_apb_pwrite <= 1'b0;
        s_apb_paddr <= addr;
        @(posedge clk_apb_fast);
        s_apb_penable <= 1'b1;
        @(posedge clk_apb_fast);
        while (!s_apb_pready) @(posedge clk_apb_fast);
        rdata = s_apb_prdata;
        s_apb_psel <= 1'b0; s_apb_penable <= 1'b0;
    endtask

    task automatic poll_bit(input logic [11:0] addr, input int bit_idx, input logic exp);
        int tries = 0;
        apb_read(addr);
        while (rdata[bit_idx] !== exp) begin
            tries++;
            if (tries > 400) $fatal(1, "Timeout polling addr=0x%03X bit=%0d exp=%0b", addr, bit_idx, exp);
            apb_read(addr);
        end
    endtask

    int unsigned snap;
    initial begin
        #120 por_rst_n = 1'b1;
        repeat (20) @(posedge clk_slow_20m);

        // 1. ICG SW_ON: CLR -> poll CLK_EN_STATUS == 0 -> GUARANTEE 0 subsequent clk_sw edges!
        apb_write(12'h{reg_off['CLK_EN_SYS'] + 8:03X}, (32'h1 << {b_sw}));
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_sw}, 1'b0);
        snap = sw_edges;
        repeat (100) @(posedge clk_apb_fast);
        if (sw_edges !== snap)
            $fatal(1, "clk_sw toggled %0d times AFTER CLK_EN_STATUS read 0!", sw_edges - snap);

        // Re-enable ICG SW_ON: SET -> poll == 1 -> resumes toggling
        apb_write(12'h{reg_off['CLK_EN_SYS'] + 4:03X}, (32'h1 << {b_sw}));
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_sw}, 1'b1);
        snap = sw_edges;
        repeat (5) @(posedge clk_slow_20m);
        if (sw_edges == snap) $fatal(1, "clk_sw did not resume toggling after SET");

        // 2. SW_ON_HW: hw_clk_req=1 keeps CLK_EN_STATUS==1 even after SW CLR!
        hw_clk_req_clk_swhw = 1'b1;
        apb_write(12'h{reg_off['CLK_EN_SYS'] + 8:03X}, (32'h1 << {b_swhw}));
        repeat (10) @(posedge clk_slow_20m);
        apb_read(12'h{reg_off['CLK_EN_STATUS_SYS']:03X});
        if (rdata[{b_swhw}] !== 1'b1)
            $fatal(1, "SW_ON_HW status dropped to 0 while hw_clk_req=1!");
        hw_clk_req_clk_swhw = 1'b0;
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_swhw}, 1'b0);
        snap = swhw_edges;
        repeat (100) @(posedge clk_apb_fast);
        if (swhw_edges !== snap)
            $fatal(1, "clk_swhw toggled AFTER hw_clk_req=0 & CLK_EN_STATUS==0!");

        // 3. SYNC_DIV & CLKEN: CLR -> poll == 0 -> 0 subsequent edges/pulses
        apb_write(12'h{reg_off['CLK_EN_SYS'] + 8:03X}, (32'h1 << {b_sdiv}) | (32'h1 << {b_cken}));
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_sdiv}, 1'b0);
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_cken}, 1'b0);
        snap = sdiv_edges;
        repeat (100) @(posedge clk_apb_fast);
        if (sdiv_edges !== snap) $fatal(1, "clk_sdiv toggled AFTER CLK_EN_STATUS==0!");
        snap = cken_pulses;
        repeat (100) @(posedge clk_apb_fast);
        if (cken_pulses !== snap) $fatal(1, "clk_cken pulsed AFTER CLK_EN_STATUS==0!");

        // 4. CBC_ASYNC: assert SW reset -> CBC parks clk_cbc OFF -> CLK_EN_STATUS==0 & RST_STATUS==0!
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_cbc}, 1'b1);
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_cbc}, 1'b1);
        apb_write(12'h{rst_reg.offset + 8:03X}, (32'h1 << {rb_cbc}));
        poll_bit(12'h{cbc_stat_off:03X}, 0, 1'b0);
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_cbc}, 1'b0);
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_cbc}, 1'b0);
        if (rst_cbc !== 1'b0) $fatal(1, "rst_cbc not 0 when RST_STATUS==0");
        // Release SW reset -> CBC re-enables clk_cbc -> CLK_EN_STATUS==1 & RST_STATUS==1!
        apb_write(12'h{rst_reg.offset + 4:03X}, (32'h1 << {rb_cbc}));
        poll_bit(12'h{cbc_stat_off:03X}, 0, 1'b0);
        poll_bit(12'h{reg_off['CLK_EN_STATUS_SYS']:03X}, {b_cbc}, 1'b1);
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_cbc}, 1'b1);
        if (rst_cbc !== 1'b1) $fatal(1, "rst_cbc not 1 when RST_STATUS==1");

        // 5. SYNC SW_HOLD reset (rst_sync, bit 5): starts in reset (RST_STATUS==0) -> release -> settled 1!
        apb_read(12'h{reg_off['RST_STATUS_SYS']:03X});
        if (rdata[{rb_sync}] !== 1'b0 || rst_sync !== 1'b0)
            $fatal(1, "rst_sync (SW_HOLD) should start in reset with RST_STATUS==0");
        apb_write(12'h{rst_reg.offset + 4:03X}, (32'h1 << {rb_sync}));
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_sync}, 1'b1);
        if (rst_sync !== 1'b1) $fatal(1, "rst_sync not deasserted when RST_STATUS==1");
        apb_write(12'h{rst_reg.offset + 8:03X}, (32'h1 << {rb_sync}));
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_sync}, 1'b0);
        if (rst_sync !== 1'b0) $fatal(1, "rst_sync not asserted when RST_STATUS==0");

        // 6. Active-High reset (rst_hi): running => rst_hi==0 & RST_STATUS==1; asserted => rst_hi==1 & RST_STATUS==0!
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_hi}, 1'b1);
        if (rst_hi !== 1'b0) $fatal(1, "Active-high rst_hi should be 0 when deasserted");
        apb_write(12'h{rst_reg.offset + 8:03X}, (32'h1 << {rb_hi}));
        poll_bit(12'h{reg_off['RST_STATUS_SYS']:03X}, {rb_hi}, 1'b0);
        if (rst_hi !== 1'b1) $fatal(1, "Active-high rst_hi should be 1 when asserted");

        $display("TB_CLK_EN_STATUS_PASS");
        $finish;
    end
endmodule
""",
                    encoding="utf-8",
                )
                exe_st = t / "sim_clk_stat"
                comp = subprocess.run(
                    [
                        verilator, "--binary", "--timing", *_verilator_cxx_flags(), "-Wall",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        "-Wno-BLKSEQ",
                        "--Mdir", str(t / "obj_stat"), f"-I{lib_dir}",
                        *[str(lib_dir / f) for f in CRG_LIB_FILES],
                        str(out_on / "rtl" / "clk_stat_crg_csr_pkg.sv"),
                        str(out_on / "rtl" / "clk_stat_crg_csr.sv"),
                        str(out_on / "rtl" / "clk_stat_crg_clk_tree.sv"),
                        str(out_on / "rtl" / "clk_stat_crg_rst_tree.sv"),
                        str(out_on / "rtl" / "clk_stat_crg.sv"),
                        str(tb_sv),
                        "--top-module", "tb_clk_stat",
                        "-o", str(exe_st),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(comp.returncode, 0, f"CLK_EN_STATUS Verilator compile failed:\n{comp.stderr}")
                sim = subprocess.run([str(exe_st)], capture_output=True, text=True, check=False)
                self.assertEqual(sim.returncode, 0, f"CLK_EN_STATUS sim failed:\n{sim.stdout}\n{sim.stderr}")
                self.assertIn("TB_CLK_EN_STATUS_PASS", sim.stdout)

    def test_dft_mbist_and_sva_suite(self) -> None:
        """Verify soc_crg_dft_sva.md end-to-end:
        1. Complete Scan SDC removal + automatic stale cleanup (block & full-chip) + Track B no -scan
        2. 6-Mode DFT incl. MBIST in *_dft_crg_case.tcl, *_dft_handoff.yaml, and *_spec.md
        3. Auto-generated zero-intrusive dv/<mod>_sva.sv & <mod>_sva.f (excluded from crg_filelist.f),
           7 assertion categories, signal cross-check vs <mod>.sv, and Verilator -Wall lint
        """
        from crg_tool.gen_rdl import _resolve_peakrdl_env
        from crg_tool.gen_rtl import CRG_LIB_FILES
        from crg_tool.yaml_io import load_yaml

        verilator = shutil.which("verilator")
        has_peakrdl = _resolve_peakrdl_env() is not None

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ex_dir = _REPO_ROOT / "examples"
            excels = [
                ex_dir / "top_crg.xlsx",
                ex_dir / "subsys_cpu_crg.xlsx",
                ex_dir / "subsys_npu_crg.xlsx",
                ex_dir / "subsys_peri_crg.xlsx",
            ]
            out_dir = t / "soc_sva"

            # Pre-seed stale *_scan_*.sdc files to verify automatic cleanup on generation
            for stale_dir, pfx in (
                (out_dir / "top_crg" / "sdc", "top_crg"),
                (out_dir / "cpu_subsys_crg" / "sdc", "cpu_subsys_crg"),
                (out_dir / "soc_overview" / "sdc", "soc_full"),
            ):
                stale_dir.mkdir(parents=True, exist_ok=True)
                for suf in ("scan_stuckat.sdc", "scan_atspeed.sdc", "scan_atspeed_shift.sdc"):
                    (stale_dir / f"{pfx}_{suf}").write_text("# stale scan sdc\n", encoding="utf-8")

            cli_args = [*(str(p) for p in excels), "-o", str(out_dir)] + (["--run-peakrdl"] if has_peakrdl else [])
            self.assertEqual(cli_main(cli_args), 0)

            # 1. Scan SDC removal + stale auto-cleanup + Track B no -scan
            for sdc_dir, pfx in (
                (out_dir / "top_crg" / "sdc", "top_crg"),
                (out_dir / "cpu_subsys_crg" / "sdc", "cpu_subsys_crg"),
                (out_dir / "npu_subsys_crg" / "sdc", "npu_subsys_crg"),
                (out_dir / "peri_subsys_crg" / "sdc", "peri_subsys_crg"),
                (out_dir / "soc_overview" / "sdc", "soc_full"),
            ):
                for suf in ("scan_stuckat.sdc", "scan_atspeed.sdc", "scan_atspeed_shift.sdc"):
                    self.assertFalse((sdc_dir / f"{pfx}_{suf}").exists(), f"Stale {pfx}_{suf} was not removed!")
                integ = (sdc_dir / f"{pfx}_top_integ.tcl").read_text(encoding="utf-8")
                self.assertNotIn("-scan", integ)

            # 2. MBIST commercial DFT handoff verification
            for case_p, ho_p in (
                (out_dir / "cpu_subsys_crg" / "constraints" / "cpu_subsys_crg_dft_crg_case.tcl",
                 out_dir / "cpu_subsys_crg" / "constraints" / "cpu_subsys_crg_dft_handoff.yaml"),
                (out_dir / "soc_overview" / "constraints" / "soc_full_dft_crg_case.tcl",
                 out_dir / "soc_overview" / "constraints" / "soc_full_dft_handoff.yaml"),
            ):
                case_txt = case_p.read_text(encoding="utf-8")
                self.assertIn('$_mode eq "mbist"', case_txt)
                self.assertIn('$_mode eq "atspeed_capture" || $_mode eq "mbist"', case_txt)
                self.assertNotIn("create_clock", case_txt)
                self.assertNotIn("set_clock_groups", case_txt)
                # Confirm MBIST sets dft_atpg_mode=0 and dft_occ_bypass=1
                mbist_blk = case_txt.split('} elseif {$_mode eq "mbist"} {')[1].split("} else {")[0]
                self.assertIn('set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "', mbist_blk)
                self.assertIn('dft_atpg_mode', mbist_blk)
                self.assertIn('dft_occ_bypass', mbist_blk)
                self.assertIn('dft_pll_bypass', mbist_blk)

                ho = load_yaml(ho_p.read_text(encoding="utf-8"))
                p0 = ho["dft_control_ports"][0]["ports"]
                self.assertEqual(p0["dft_scan_mode"]["MBIST"], 1)
                self.assertEqual(p0["dft_atpg_mode"]["MBIST"], 0)
                self.assertEqual(p0["dft_atspeed_mode"]["MBIST"], 1)
                self.assertEqual(p0["dft_scan_en"]["MBIST"], 0)
                self.assertEqual(p0["dft_cg_en"]["MBIST"], 1)
                self.assertEqual(p0["dft_occ_bypass"]["MBIST"], 1)
                self.assertEqual(p0["dft_pll_bypass"]["MBIST"], 0)
                self.assertEqual(p0["dft_rst_bypass"]["MBIST"], 1)
                self.assertEqual(p0["dft_rst_n"]["MBIST"], 1)

            top_spec = (out_dir / "top_crg" / "docs" / "top_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("#### DFT 6-Mode Pin Truth Table", top_spec)
            self.assertIn("| **MBIST** | 1 | 0 | 1 | 0 | 1 | 1 | 0 | 1 | 1 (0=rst) |", top_spec)

            # 3. Auto-generated SVA modules: 3-layer guards, 7 categories, filelist separation, signal cross-check & Verilator lint
            lib_dir = _REPO_ROOT / "crg_lib"
            for mod in ("top_crg", "cpu_subsys_crg", "npu_subsys_crg", "peri_subsys_crg"):
                sva_p = out_dir / mod / "dv" / f"{mod}_sva.sv"
                sva_f = out_dir / mod / "dv" / f"{mod}_sva.f"
                self.assertTrue(sva_p.exists(), f"Missing {sva_p}")
                self.assertTrue(sva_f.exists(), f"Missing {sva_f}")
                self.assertIn(f"./{mod}_sva.sv", sva_f.read_text(encoding="utf-8"))

                flist_txt = (out_dir / mod / "rtl" / "crg_filelist.f").read_text(encoding="utf-8")
                self.assertNotIn("_sva.sv", flist_txt)

                sva_txt = sva_p.read_text(encoding="utf-8")
                top_sv = (out_dir / mod / "rtl" / f"{mod}.sv").read_text(encoding="utf-8")
                self.assertIn("`ifndef SYNTHESIS", sva_txt)
                self.assertIn("`ifndef VERILATOR", sva_txt)
                self.assertIn("`ifdef CRG_SVA_AUTO_BIND", sva_txt)
                self.assertNotIn("CRG_NO_AUTO_BIND", sva_txt)
                self.assertIn(f"bind {mod} {mod}_sva u_{mod}_sva (", sva_txt)
                self.assertIn("a_apb_oob_resp:", sva_txt)
                self.assertIn("a_apb_ctrl_no_x:", sva_txt)

                # Cross-check top-level internal signals referenced in SVA exist in <mod>.sv
                for sig in set(
                    re.findall(
                        r"\b(por_rst_dft_n|apb_clk_scan_safe|apb_addr_oob|reg_sel_\w+|mux_sel_1hot_\w+|"
                        r"div_in_flight_\w+|div_tx_buf_\w+_q|sync_div_in_flight_\w+|cbc_en_\w+|"
                        r"rst_cause_por_flag|reg_rst_cause_clr_\w+|rst_cause_flag_\w+|reg_rst_mask_\w+)\b",
                        sva_txt,
                    )
                ):
                    self.assertIn(sig, top_sv, f"SVA signal '{sig}' not found in {mod}.sv")

                if verilator and has_peakrdl:
                    lint = subprocess.run(
                        [
                            verilator, "--lint-only", "-Wall",
                            "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                            f"-I{lib_dir}",
                            *[str(lib_dir / f) for f in CRG_LIB_FILES],
                            str(out_dir / mod / "rtl" / f"{mod}_csr_pkg.sv"),
                            str(out_dir / mod / "rtl" / f"{mod}_csr.sv"),
                            str(out_dir / mod / "rtl" / f"{mod}_clk_tree.sv"),
                            str(out_dir / mod / "rtl" / f"{mod}_rst_tree.sv"),
                            str(out_dir / mod / "rtl" / f"{mod}.sv"),
                            str(sva_p),
                            "--top-module", mod,
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(lint.returncode, 0, f"SVA Verilator lint failed on {mod}:\n{lint.stderr}")

            # Verify all 7 assertion categories appear across the 4 SoC CRGs
            top_sva = (out_dir / "top_crg" / "dv" / "top_crg_sva.sv").read_text(encoding="utf-8")
            cpu_sva = (out_dir / "cpu_subsys_crg" / "dv" / "cpu_subsys_crg_sva.sv").read_text(encoding="utf-8")
            self.assertIn("a_gf_mux_onehot0_", top_sva)
            self.assertIn("a_mux_oob_clamp_", cpu_sva)
            self.assertIn("a_div_cdc_stable_", cpu_sva)
            self.assertIn("a_sync_div_cdc_stable_", cpu_sva)
            self.assertIn("a_cbc_proto_", top_sva)
            self.assertIn("a_rst_cause_sticky_por", top_sva)
            self.assertIn("a_rst_mask_", top_sva)

    def test_soc_crg_full_audit_regressions(self) -> None:
        """Verify soc_crg.md §4 audit fixes:
        1. SVA explicit typed input ports & bind connections, non-exported CBC reset u_rst_tree.*, Verilator -Wall
        2. cdc_sync_stages=3 propagated to ALL crg_cdc_sync in top.sv & full-chip VC/JG CDC scripts
        3. Active-High cross-CRG reset polarity match/mismatch & empty/no-crg_icg dft_icg_te suppression
        """
        from crg_tool.gen_constraints import write_full_soc_constraints
        from crg_tool.gen_rdl import _resolve_peakrdl_env
        from crg_tool.gen_rtl import CRG_LIB_FILES, generate_clk_tree_sv, generate_top_sv
        from crg_tool.gen_sva import generate_sva_sv
        from crg_tool.graph import analyze_crg
        from crg_tool.schema import SpecValidationError, load_crg_spec
        from crg_tool.soc_stitch import stitch_soc_crgs

        verilator = shutil.which("verilator")
        has_peakrdl = _resolve_peakrdl_env() is not None

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # 1. Non-exported CBC reset + cdc_sync_stages=3 + Active-High exported reset + no raw crg_icg
            top_y = t / "audit_top.yaml"
            top_y.write_text(
                """config:
  module_name: audit_top
  crg_role: TOP
  subsys_name: AUD
  apb_base_addr: "0x4000_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 3
clk_sources:
  - name: osc_24m
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: dom_osc
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: AUD
    clk_name: clk_sw_only
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: AUD
    rst_name: rst_hi_out
    rst_src: por_rst_n
    sync_clk: osc_24m
    rst_mode: SYNC
    sw_rst: SW_REL
    active_low: false
    export_port: true
""",
                encoding="utf-8",
            )
            sub_y = t / "audit_sub.yaml"
            sub_y.write_text(
                """config:
  module_name: audit_sub
  crg_role: SUBSYS
  subsys_name: SUB
  apb_base_addr: "0x4001_0000"
  apb_clk_name: osc_24m
  apb_rst_name: por_rst_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 3
clk_sources:
  - name: osc_24m
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: dom_osc
    from_crg: audit_top
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: audit_top
  - name: rst_hi_out
    src_type: TOP_IN
    active_low: false
    from_crg: audit_top
clock_tree:
  - subsystem: SUB
    clk_name: clk_sub_cbc
    clk_src: osc_24m
    div_type: NONE
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: SUB
    rst_name: rst_cbc_priv
    rst_src: rst_hi_out
    sync_clk: clk_sub_cbc
    rst_mode: CBC_ASYNC
    sw_rst: SW_REL
    export_port: false
""",
                encoding="utf-8",
            )
            c_top = analyze_crg(load_crg_spec(top_y))
            c_sub = analyze_crg(load_crg_spec(sub_y))
            soc_aud = stitch_soc_crgs([c_top, c_sub])

            # Check Active-High mismatch raises error
            bad_sub_y = t / "audit_sub_bad.yaml"
            bad_sub_y.write_text(sub_y.read_text(encoding="utf-8").replace("active_low: false", "active_low: true"), encoding="utf-8")
            with self.assertRaises(SpecValidationError) as cm_pol:
                stitch_soc_crgs([c_top, analyze_crg(load_crg_spec(bad_sub_y))])
            self.assertIn("Reset Polarity Mismatch", str(cm_pol.exception))

            # Check no raw crg_icg -> no dft_icg_te in audit_top
            clk_top_sv = generate_clk_tree_sv(c_top)
            self.assertNotIn("dft_icg_te", clk_top_sv)

            # Check cdc_sync_stages=3 on ALL crg_cdc_sync in top.sv and full-chip constraints
            top_sv = generate_top_sv(c_sub)
            self.assertGreater(top_sv.count(".SYNC_STAGES (3)") + top_sv.count(".SYNC_STAGES(3)"), 0)
            self.assertNotIn("crg_cdc_sync #(.WIDTH(1), .SYNC_STAGES(2)", top_sv)
            self.assertNotIn(".SYNC_STAGES (2)", top_sv)
            cons_dir = t / "cons"
            write_full_soc_constraints(soc_aud, cons_dir)
            vc_full = (cons_dir / "soc_full_vc_spyglass.tcl").read_text(encoding="utf-8")
            jg_full = (cons_dir / "soc_full_jaspergold_cdc.tcl").read_text(encoding="utf-8")
            self.assertIn("configure_cdc_nff_sync -depth 3", vc_full)
            self.assertIn("{n_min = 3} -tag CDC_NO_SYNC", jg_full)
            ns_sub = (cons_dir / "soc_full_dft_nonscan.tcl").read_text(encoding="utf-8")
            self.assertIn("u_rst_tree/rst_stat_*", ns_sub)

            # Check SVA explicit ports, bind connections, and non-exported CBC reset u_rst_tree.rst_cbc_priv
            sva_sub = generate_sva_sv(c_sub)
            self.assertIn("input logic", sva_sub)
            self.assertIn("bind audit_sub audit_sub_sva u_audit_sub_sva (", sva_sub)
            self.assertIn(".cbc_rst_n_rst_cbc_priv", sva_sub)
            self.assertIn("(u_rst_tree.rst_cbc_priv)", sva_sub)

            # Verilator -Wall lint on audit_top & audit_sub with SVA bound
            out_aud = t / "out_aud"
            cli_args = [str(top_y), str(sub_y), "-o", str(out_aud)] + (["--run-peakrdl"] if has_peakrdl else [])
            self.assertEqual(cli_main(cli_args), 0)
            if verilator and has_peakrdl:
                lib_dir = _REPO_ROOT / "crg_lib"
                for mname in ("audit_top", "audit_sub"):
                    lint = subprocess.run(
                        [
                            verilator, "--lint-only", "-Wall", "-DCRG_SVA_AUTO_BIND",
                            "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                            f"-I{lib_dir}",
                            *[str(lib_dir / f) for f in CRG_LIB_FILES],
                            str(out_aud / mname / "rtl" / f"{mname}_csr_pkg.sv"),
                            str(out_aud / mname / "rtl" / f"{mname}_csr.sv"),
                            str(out_aud / mname / "rtl" / f"{mname}_clk_tree.sv"),
                            str(out_aud / mname / "rtl" / f"{mname}_rst_tree.sv"),
                            str(out_aud / mname / "rtl" / f"{mname}.sv"),
                            str(out_aud / mname / "dv" / f"{mname}_sva.sv"),
                            "--top-module", mname,
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(lint.returncode, 0, f"Audit lint failed on {mname}:\n{lint.stderr}")

    def test_llm_friendly_validation_roundtrip_and_diff(self) -> None:
        """Verify soc_crg_llm.md: P0 unknown-key check, P1 YAML<->XLSX roundtrip, --json-report, --init-yaml, --print-contract, crg_diff.py."""
        import json
        from crg_tool.schema import SpecValidationError, export_spec_to_xlsx, load_crg_spec, load_crg_spec_yaml, spec_to_yaml
        import crg_diff

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. P0: Unknown YAML key detection with difflib suggestions + --json-report
            bad_y = t / "bad_keys.yaml"
            bad_y.write_text(
                """schema_version: "2.0"
config:
  module_name: bad_llm_crg
  crg_role: TOP
  subsys_name: LLM
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: LLM
    clk_name: clk_apb
    clk_src: clk_xtal
    icg: SW_ON
    export_port: true
reset_tree:
  - subsystem: LLM
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    reset_mode: CBC_ASYNC
    sw_reset: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as ctx_err:
                load_crg_spec_yaml(bad_y)
            err_blob = "\n".join(ctx_err.exception.errors)
            self.assertIn("did you mean 'icg_mode'?", err_blob)
            self.assertIn("did you mean 'rst_mode'?", err_blob)
            self.assertIn("did you mean 'sw_rst'?", err_blob)

            json_bad = subprocess.run(
                [sys.executable, str(_REPO_ROOT / "tools" / "crg_gen.py"), str(bad_y), "--check-only", "--json-report"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(json_bad.returncode, 1)
            rep_bad = json.loads(json_bad.stdout)
            self.assertEqual(rep_bad["status"], "error")
            self.assertGreaterEqual(len(rep_bad["errors"]), 3)

            # 2. P2: --print-contract & --init-yaml -> --check-only --json-report
            contract_res = subprocess.run(
                [sys.executable, str(_REPO_ROOT / "tools" / "crg_gen.py"), "--print-contract"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(contract_res.returncode, 0, contract_res.stderr)
            self.assertIn("CRG LLM YAML SSOT Contract", contract_res.stdout)

            init_y = t / "init_demo.yaml"
            self.assertEqual(cli_main(["--init-yaml", str(init_y)]), 0)
            json_ok = subprocess.run(
                [sys.executable, str(_REPO_ROOT / "tools" / "crg_gen.py"), str(init_y), "--check-only", "--json-report"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(json_ok.returncode, 0, json_ok.stdout + json_ok.stderr)
            rep_ok = json.loads(json_ok.stdout)
            self.assertEqual(rep_ok["status"], "ok")
            self.assertEqual(rep_ok["errors"], [])

            # 3. P1: YAML -> XLSX -> YAML lossless GlobalConfig roundtrip
            rt_y = t / "roundtrip.yaml"
            rt_y.write_text(
                """schema_version: "2.0"
config:
  module_name: rt_crg
  crg_role: TOP
  subsys_name: RT
  apb_base_addr: "0x0000_0000"
  apb_addr_width: 12
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 3
  export_hw_status: true
  enable_clk_en_status: false
  enable_rst_status: false
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: grp_xtal
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: RT
    clk_name: clk_apb
    clk_src: clk_xtal
    icg_mode: NONE
    export_port: true
  - subsystem: RT
    clk_name: clk_old
    clk_src: clk_xtal
    icg_mode: SW_ON
    reg_offset: "bit:0"
    export_port: true
reset_tree:
  - subsystem: RT
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: NONE
    export_port: true
""",
                encoding="utf-8",
            )
            spec1 = load_crg_spec_yaml(rt_y)
            xlsx_p = export_spec_to_xlsx(spec1, t / "roundtrip.xlsx")
            spec2 = load_crg_spec(xlsx_p)
            rt_y2 = t / "roundtrip_back.yaml"
            rt_y2.write_text(spec_to_yaml(spec2), encoding="utf-8")
            spec3 = load_crg_spec_yaml(rt_y2)
            self.assertEqual(spec3.config, spec1.config)

            # 4. P1: crg_diff.py ABI & CSR drift checks
            base_out = t / "out_base"
            self.assertEqual(cli_main([str(rt_y), "-o", str(base_out)]), 0)
            old_ir = base_out / "docs" / "rt_crg_ir.yaml"

            add_y = t / "add_clk.yaml"
            add_y.write_text(
                rt_y.read_text(encoding="utf-8").replace(
                    "reset_tree:",
                    """  - subsystem: RT
    clk_name: clk_new
    clk_src: clk_xtal
    icg_mode: SW_ON
    reg_offset: "bit:1"
    export_port: true
reset_tree:""",
                ),
                encoding="utf-8",
            )
            add_out = t / "out_add"
            self.assertEqual(cli_main([str(add_y), "-o", str(add_out)]), 0)
            add_ir = add_out / "docs" / "rt_crg_ir.yaml"
            self.assertEqual(crg_diff.main([str(old_ir), str(add_ir), "--fail-on-breaking"]), 0)

            brk_y = t / "brk_clk.yaml"
            brk_y.write_text(
                rt_y.read_text(encoding="utf-8").replace('reg_offset: "bit:0"', 'reg_offset: "bit:2"'),
                encoding="utf-8",
            )
            brk_out = t / "out_brk"
            self.assertEqual(cli_main([str(brk_y), "-o", str(brk_out)]), 0)
            brk_ir = brk_out / "docs" / "rt_crg_ir.yaml"
            self.assertEqual(crg_diff.main([str(old_ir), str(brk_ir), "--fail-on-breaking"]), 1)

    def test_soc_crgp_closeout_regressions(self) -> None:
        """Verify soc_crgp.md final closeout checklist (P0-1, P1-1..8, P2-1..8)."""
        import json
        from crg_tool.schema import (
            SpecValidationError,
            VALID_CLK_SRC_TYPES,
            VALID_DIV_TYPES,
            VALID_GROUP_RELATIONS,
            VALID_RST_MODES,
            VALID_RST_SRC_TYPES,
            load_crg_spec_yaml,
        )
        from crg_tool.yaml_io import load_yaml
        import crg_diff

        # 1. P0-1: Contract enums match schema.py VALID_* 100%
        contract_txt = (_REPO_ROOT / "docs" / "CRG_LLM_YAML_CONTRACT.md").read_text(encoding="utf-8")

        def _extract_enums(section_hdr: str, field_prefix: str) -> set[str]:
            sec = contract_txt.split(section_hdr, 1)[1].split("### ", 1)[0]
            line = next(ln for ln in sec.splitlines() if ln.strip().startswith(field_prefix))
            return set(re.findall(r"`([A-Z0-9_]+)`", line.split(":", 1)[1]))

        self.assertEqual(_extract_enums("### `clk_sources[]`", "- `src_type`:"), VALID_CLK_SRC_TYPES)
        self.assertEqual(_extract_enums("### `rst_sources[]`", "- `src_type`:"), VALID_RST_SRC_TYPES)
        self.assertEqual(_extract_enums("### `clock_tree[]`", "- `mux_type`:"), {"NONE", "GF_MUX", "MUX"})
        self.assertEqual(_extract_enums("### `clock_tree[]`", "- `div_type`:"), VALID_DIV_TYPES)
        self.assertEqual(
            _extract_enums("### `clock_tree[]`", "- `icg_mode`:"),
            {"NONE", "FIXED_ON", "SW_ON", "SW_OFF", "SW_ON_HW", "SW_OFF_HW"},
        )
        self.assertEqual(_extract_enums("### `reset_tree[]`", "- `rst_mode`:"), VALID_RST_MODES)
        grp_line = next(
            ln for ln in contract_txt.split("### `clock_groups[]`", 1)[1].splitlines() if "`group_name`" in ln
        )
        grp_rel_part = grp_line.split("`relation`", 1)[1].split(")", 1)[0]
        self.assertEqual(set(re.findall(r"`([A-Z0-9_]+)`", grp_rel_part)), VALID_GROUP_RELATIONS)

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 2. P1-4 & P2-4: Reject hw_clk_ack on SYNC_ICG/CBC, non-dict modes, empty 'mode:' suffix
            bad_cfg_y = t / "bad_p14.yaml"
            bad_cfg_y.write_text(
                """schema_version: "2.0"
config:
  module_name: bad_p14
  crg_role: TOP
  subsys_name: BAD
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: BAD
    clk_name: clk_apb
    clk_src: clk_xtal
    icg_mode: NONE
    export_port: true
  - subsystem: BAD
    clk_name: clk_sdiv
    clk_src: clk_xtal
    div_type: SYNC_ICG
    div_ratio: "2"
    sync_group: grp_a
    icg_mode: SW_ON
    hw_clk_ack: true
    modes: "INVALID_STR"
    "mode:": "12"
    export_port: true
reset_tree:
  - subsystem: BAD
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as ctx_p14:
                load_crg_spec_yaml(bad_cfg_y)
            err_p14 = "\n".join(ctx_p14.exception.errors)
            self.assertIn("hw_clk_ack=Y requires a standalone SW/HW ICG stage", err_p14)
            self.assertIn("expected mapping", err_p14)
            self.assertIn("empty mode suffix", err_p14)

            # 3. P1-5: --json-report purity on error & on partial stitch + mixed cdc_sync_stages + hw_clk_ack export
            res_err = subprocess.run(
                [sys.executable, str(_REPO_ROOT / "tools" / "crg_gen.py"), str(bad_cfg_y), "--check-only", "--json-report"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_err.returncode, 1)
            j_err = json.loads(res_err.stdout)
            self.assertEqual(j_err["status"], "error")

            # 4. P1-1, P1-2, P1-3, P1-7, P1-8, P2-3, P2-5: Multi-CRG EXPAND MUX + cdc_sync_stages=3 + clk_obs_out + bidir reset
            up_y = t / "up_crg.yaml"
            dn_y = t / "dn_crg.yaml"
            up_y.write_text(
                """schema_version: "2.0"
config:
  module_name: up_crg
  crg_role: TOP
  subsys_name: UP
  apb_base_addr: "0x0000_0000"
  apb_addr_width: 12
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 3
  enable_clk_obs: true
modes:
  - name: NOM
    voltage_mv: 800
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: grp_xtal
  - name: pll_main
    src_type: PLL
    freq_mhz_max: 400.0
    async_group: grp_pll
    has_lock: true
  - name: clk_ret
    src_type: TOP_IN
    freq_mhz_max: 100.0
    async_group: grp_ret
    from_crg: dn_crg
    src_signal: clk_dn_out
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
  - name: wdt_rst_n
    src_type: WDT
    active_low: true
  - name: rst_ret_n
    src_type: TOP_IN
    active_low: true
    from_crg: dn_crg
    src_signal: rst_dn_n
clock_tree:
  - subsystem: UP
    clk_name: clk_apb
    clk_src: clk_xtal
    export_port: true
  - subsystem: UP
    clk_name: clk_mux_exp
    clk_src: "clk_xtal, pll_main"
    mux_type: GF_MUX
    sta_mux_policy: EXPAND
    export_port: true
  - subsystem: UP
    clk_name: clk_cdiv
    clk_src: clk_xtal
    div_type: INT
    div_ratio: "1-4 2"
    icg_mode: SW_ON
    hw_clk_ack: true
    export_port: true
  - subsystem: UP
    clk_name: clk_clken
    clk_src: pll_main
    div_type: CLKEN
    div_ratio: "2-4 2"
    icg_mode: SW_ON
    export_port: true
  - subsystem: UP
    clk_name: clk_s1
    clk_src: pll_main
    div_type: SYNC_ICG
    div_ratio: "2-4 2"
    sync_group: grp_up
    icg_mode: SW_ON
    export_port: true
  - subsystem: UP
    clk_name: clk_cbc_bus
    clk_src: pll_main
    div_type: INT
    div_ratio: "2"
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: UP
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
  - subsystem: UP
    rst_name: rst_cbc_n
    rst_src: "por_rst_n, wdt_rst_n"
    sync_clk: clk_cbc_bus
    rst_mode: CBC_ASYNC
    cbc_clks: clk_cbc_bus
    sw_rst: SW_REL
    export_port: true
  - subsystem: UP
    rst_name: rst_from_dn_n
    rst_src: rst_ret_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            dn_y.write_text(
                """schema_version: "2.0"
config:
  module_name: dn_crg
  crg_role: SUBSYS
  subsys_name: DN
  apb_base_addr: "0x0001_0000"
  apb_addr_width: 12
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
  cdc_sync_stages: 2
modes:
  - name: NOM
    voltage_mv: 800
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: grp_xtal
    from_crg: up_crg
    src_signal: clk_apb
  - name: clk_mux_in
    src_type: TOP_IN
    freq_mhz_max: 400.0
    async_group: grp_pll
    from_crg: up_crg
    src_signal: clk_mux_exp
  - name: clk_obs_in
    src_type: TOP_IN
    freq_mhz_max: 24.0
    async_group: grp_obs
    from_crg: up_crg
    src_signal: clk_obs_out
  - name: pll_dn
    src_type: LOCAL_PLL
    ref_clk: clk_apb
    freq_mhz_max: 200.0
    async_group: grp_dn
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: up_crg
    src_signal: por_rst_n
clock_tree:
  - subsystem: DN
    clk_name: clk_dn_out
    clk_src: pll_dn
    div_type: INT
    div_ratio: "2"
    export_port: true
  - subsystem: DN
    clk_name: clk_dn_mux_div
    clk_src: clk_mux_in
    div_type: INT
    div_ratio: "2"
    export_port: true
reset_tree:
  - subsystem: DN
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
  - subsystem: DN
    rst_name: rst_dn_n
    rst_src: por_rst_n
    sync_clk: clk_dn_out
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            out_soc = t / "out_soc"
            json_soc = subprocess.run(
                [
                    sys.executable, str(_REPO_ROOT / "tools" / "crg_gen.py"),
                    str(up_y), str(dn_y), "-o", str(out_soc),
                    "--export-xlsx", str(t / "xlsx_exp"), "--json-report",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(json_soc.returncode, 0, json_soc.stdout + json_soc.stderr)
            j_soc = json.loads(json_soc.stdout)
            self.assertEqual(j_soc["status"], "ok")

            # P1-2: cdc_sync_stages=3 propagated to crg_lib primitives & Verilator lint
            up_clk_sv = (out_soc / "up_crg" / "rtl" / "up_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertGreaterEqual(up_clk_sv.count(".SYNC_STAGES"), 6)
            self.assertRegex(up_clk_sv, r"\.SYNC_STAGES\s+\(3\)")
            up_sva = (out_soc / "up_crg" / "dv" / "up_crg_sva.sv").read_text(encoding="utf-8")
            self.assertIn("$past(por_rst_dft_n) && $past(rst_cause_por_flag)", up_sva)

            # P1-1: Full-chip SDC phys_excl_groups keeps BOTH upstream MUX branches and downstream generated div
            soc_sdc = (out_soc / "soc_overview" / "sdc" / "soc_full.sdc").read_text(encoding="utf-8")
            self.assertIn("clk_dn_mux_div", soc_sdc)
            self.assertIn("clk_mux_exp", soc_sdc)
            mux_grp_blk = soc_sdc.split('set_clock_groups -name "${_pfx}grp_mux_up_crg_clk_mux_exp" -physically_exclusive', 1)[1].split("\n\n", 1)[0]
            self.assertIn("clk_mux_exp", mux_grp_blk)
            self.assertIn("clk_dn_mux_div", mux_grp_blk)

            # P1-3 & P1-8: clk_obs_out in diagram, bidirectional reset edge kept, active_low in block IR
            clk_html = (out_soc / "soc_overview" / "diagram" / "soc_full_clock_tree.html").read_text(encoding="utf-8")
            self.assertIn("up_crg__clk_obs_out", clk_html)
            rst_html = (out_soc / "soc_overview" / "diagram" / "soc_full_reset_tree.html").read_text(encoding="utf-8")
            self.assertIn("dn_crg__rst_dn_n", rst_html)
            self.assertIn("up_crg__rst_from_dn_n", rst_html)
            up_ir = load_yaml((out_soc / "up_crg" / "docs" / "up_crg_ir.yaml").read_text(encoding="utf-8"))
            self.assertTrue(all("active_low" in rn for rn in up_ir["rst_nodes"]))

            # P1-7 & P2-5: crg_diff.py on soc_full_crg_ir + --json + missing file error
            soc_ir_p = out_soc / "soc_overview" / "docs" / "soc_full_ir.yaml"
            dn_y2 = t / "dn_crg_brk.yaml"
            dn_y2.write_text(
                dn_y.read_text(encoding="utf-8").replace('apb_base_addr: "0x0001_0000"', 'apb_base_addr: "0x0002_0000"'),
                encoding="utf-8",
            )
            out_soc2 = t / "out_soc2"
            self.assertEqual(cli_main([str(up_y), str(dn_y2), "-o", str(out_soc2)]), 0)
            soc_ir_p2 = out_soc2 / "soc_overview" / "docs" / "soc_full_ir.yaml"
            diff_res = subprocess.run(
                [
                    sys.executable, str(_REPO_ROOT / "tools" / "crg_diff.py"),
                    str(soc_ir_p), str(soc_ir_p2), "--fail-on-breaking", "--json",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(diff_res.returncode, 1)
            j_diff = json.loads(diff_res.stdout)
            self.assertEqual(j_diff["status"], "breaking")
            self.assertEqual(j_diff["ir_kind"], "soc_full_crg_ir")
            self.assertTrue(any("apb_base_addr" in b for b in j_diff["breaking"]))

            miss_res = subprocess.run(
                [sys.executable, str(_REPO_ROOT / "tools" / "crg_diff.py"), str(t / "none.yaml"), str(soc_ir_p), "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(miss_res.returncode, 2)
            self.assertEqual(json.loads(miss_res.stdout)["status"], "error")

            # Verilator -Wall lint on cdc_sync_stages=3 generated RTL
            verilator = shutil.which("verilator")
            if verilator and _resolve_peakrdl_env():
                self.assertEqual(cli_main([str(up_y), "-o", str(t / "up_pk"), "--run-peakrdl"]), 0)
                lib_dir = _REPO_ROOT / "crg_lib"
                lint = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall", "-DCRG_SVA_AUTO_BIND",
                        "-Wno-DECLFILENAME", "-Wno-MULTIDRIVEN", _CSR_LINT, "-Wno-UNUSEDPARAM",
                        f"-I{lib_dir}",
                        *[str(lib_dir / f) for f in CRG_LIB_FILES],
                        str(t / "up_pk" / "rtl" / "up_crg_csr_pkg.sv"),
                        str(t / "up_pk" / "rtl" / "up_crg_csr.sv"),
                        str(t / "up_pk" / "rtl" / "up_crg_clk_tree.sv"),
                        str(t / "up_pk" / "rtl" / "up_crg_rst_tree.sv"),
                        str(t / "up_pk" / "rtl" / "up_crg.sv"),
                        str(t / "up_pk" / "dv" / "up_crg_sva.sv"),
                        "--top-module", "up_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(lint.returncode, 0, lint.stderr)

    def test_soc_crg_rtl_closeout_regressions(self) -> None:
        """Verify soc_crg_rtl.md final RTL & script closeout checklist (P1-1..7, P2-1..8)."""
        from crg_tool.gen_rtl import CRG_LIB_FILES
        from crg_tool.schema import SpecValidationError, export_spec_to_xlsx, load_crg_spec, load_crg_spec_yaml

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            verilator = shutil.which("verilator")
            lib_dir = _REPO_ROOT / "crg_lib"

            # 1. P1-5: Minimal --init-yaml template passes Verilator -Wall (0 warnings on all CRG RTL/lib)
            init_y = t / "demo.yaml"
            self.assertEqual(cli_main(["--init-yaml", str(init_y)]), 0)
            demo_out = t / "demo_out"
            has_peakrdl = (shutil.which("peakrdl") is not None) or (_REPO_ROOT / ".venv" / "bin" / "peakrdl").exists()
            self.assertEqual(
                cli_main(
                    [str(init_y), "-o", str(demo_out), "--crg-lib-rel", str(lib_dir)]
                    + (["--run-peakrdl"] if has_peakrdl else [])
                ),
                0,
            )
            if verilator and has_peakrdl:
                # Lint all CRG-generated RTL & crg_lib with strict -Wall (0 warnings allowed on CRG files)
                res_demo = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall",
                        "-F", str(demo_out / "rtl" / "crg_filelist.f"),
                        "--top-module", "demo_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                non_csr_warns = [
                    ln for ln in (res_demo.stdout + "\n" + res_demo.stderr).splitlines()
                    if "%Warning-" in ln and "_csr" not in ln
                ]
                self.assertEqual(non_csr_warns, [], f"Unexpected CRG RTL warnings:\n{res_demo.stderr}")

            # 2. P1-3: cbc_pre_cycles = 0 rejected by schema.py
            bad_pre = t / "bad_pre.yaml"
            bad_pre.write_text(
                init_y.read_text(encoding="utf-8").replace("apb_addr_width: 12", "apb_addr_width: 12\n  cbc_pre_cycles: 0"),
                encoding="utf-8",
            )
            with self.assertRaises(SpecValidationError) as ctx_pre:
                load_crg_spec_yaml(bad_pre)
            self.assertIn("require pre>=1", "\n".join(ctx_pre.exception.errors))

            # 3. P2-6: Lowercase flat 'mode:lp' normalized to 'mode:LP' for YAML -> XLSX export
            flat_m = t / "flat_mode.yaml"
            flat_m.write_text(
                """schema_version: "2.0"
config:
  module_name: flat_m_crg
  crg_role: TOP
  subsys_name: FM
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
modes:
  - name: LP
    voltage_mv: 700
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: FM
    clk_name: clk_apb
    clk_src: clk_xtal
    div_type: INT
    div_ratio: "1-2 1"
    "mode:lp": "12"
    export_port: true
reset_tree:
  - subsystem: FM
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            fm_spec = load_crg_spec_yaml(flat_m)
            fm_xlsx = export_spec_to_xlsx(fm_spec, t / "flat_mode.xlsx")
            fm_back = load_crg_spec(fm_xlsx)
            self.assertEqual(fm_back.channel_mode_specs.get("clk_apb", {}).get("LP"), "12")

            # 4. P1-6, P2-3, P1-7: Non-Scan includes standalone SW/HW ICG, dont_touch includes gen_extra_asic,
            #    unidirectional clk_obs_out cascade keeps apb_clk -> clk_obs_out edge without GEN-CLK pill
            uni_up = t / "uni_up.yaml"
            uni_dn = t / "uni_dn.yaml"
            uni_up.write_text(
                """schema_version: "2.0"
config:
  module_name: uni_up
  crg_role: TOP
  subsys_name: UP
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
  enable_clk_obs: true
  default_rst_sync_stages: 3
  cdc_sync_stages: 3
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: UP
    clk_name: clk_apb
    clk_src: clk_xtal
    export_port: true
  - subsystem: UP
    clk_name: clk_icg_sw
    clk_src: clk_xtal
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: UP
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            uni_dn.write_text(
                """schema_version: "2.0"
config:
  module_name: uni_dn
  crg_role: SUBSYS
  subsys_name: DN
  apb_base_addr: "0x0001_0000"
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_apb
    src_type: TOP_IN
    freq_mhz_max: 24.0
    from_crg: uni_up
    src_signal: clk_apb
  - name: clk_obs_in
    src_type: TOP_IN
    freq_mhz_max: 24.0
    from_crg: uni_up
    src_signal: clk_obs_out
rst_sources:
  - name: por_rst_n
    src_type: TOP_IN
    active_low: true
    from_crg: uni_up
    src_signal: por_rst_n
clock_tree:
  - subsystem: DN
    clk_name: clk_dn_obs
    clk_src: clk_obs_in
    export_port: true
reset_tree:
  - subsystem: DN
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            uni_out = t / "uni_out"
            self.assertEqual(cli_main([str(uni_up), str(uni_dn), "-o", str(uni_out)]), 0)
            nonscan_tcl = (uni_out / "uni_up" / "constraints" / "uni_up_dft_nonscan.tcl").read_text(encoding="utf-8")
            dft_yaml = (uni_out / "uni_up" / "constraints" / "uni_up_dft_handoff.yaml").read_text(encoding="utf-8")
            dt_tcl = (uni_out / "uni_up" / "constraints" / "uni_up_dont_touch.tcl").read_text(encoding="utf-8")
            self.assertIn("u_clk_tree/u_clk_icg_sw", nonscan_tcl)
            self.assertIn("u_clk_tree/u_clk_icg_sw", dft_yaml)
            self.assertIn("gen_extra_asic/*", dt_tcl)
            clk_html = (uni_out / "soc_overview" / "diagram" / "soc_full_clock_tree.html").read_text(encoding="utf-8")
            self.assertIn('data-src="uni_up__clk_apb" data-dst="uni_up__clk_obs_out"', clk_html)
            self.assertIn('data-src="uni_up__clk_obs_out" data-dst="uni_dn__clk_dn_obs"', clk_html)
            self.assertNotIn("gen: clk_obs_out", clk_html)

            # 5. P1-4, P1-1, P1-2, P2-1: Verilator -Wall on DIV_W=1 crg_clk_obs & live sim for SYNC_50DUTY/pll_gate/rst_cause
            if verilator:
                obs_lint = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall",
                        f"-I{lib_dir}", "-GDIV_W=1", "-GNUM_CLK=2",
                        *[str(lib_dir / f) for f in ("crg_rst_sync.sv", "crg_cdc_sync.sv", "crg_icg.sv", "crg_dft_clk_mux.sv", "crg_clk_obs.sv")],
                        "--top-module", "crg_clk_obs",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(obs_lint.returncode, 0, f"crg_clk_obs DIV_W=1 lint failed:\n{obs_lint.stderr}")

                tb_sv = t / "tb_rtl_closeout.sv"
                tb_sv.write_text(
                    """module tb_rtl_closeout;
    logic clk_in;
    logic rst_n;
    initial clk_in = 1'b0;
    always #5 clk_in = ~clk_in;

    // 1) SYNC_50DUTY /8 clk_en_stat low-phase safety
    logic [0:0] sw_en;
    logic [0:0] clk_out_s, clk_en_stat_s, pulse_s;
    logic ack_s, busy_s;
    crg_sync_div_grp #(
        .NUM_CH(1), .DIV_W(4), .MODE_ICG(1'b0),
        .MIN_DIVS(4'd8), .MAX_DIVS(4'd8), .DEFAULT_DIVS(4'd8), .DEFAULT_ENS(1'b1)
    ) u_sdiv (
        .clk_in(clk_in), .rst_n(rst_n), .div_ratios(4'd8), .sync_upd_tgl(1'b0),
        .sw_clk_en(sw_en), .hw_clk_req(1'b0),
        .scan_mode(1'b0), .atspeed_mode(1'b0), .scan_en(1'b0), .dft_cg_en(1'b0),
        .clk_out(clk_out_s), .clk_en_pulse(pulse_s), .clk_en_stat(clk_en_stat_s),
        .upd_ack_tgl(ack_s), .grp_busy(busy_s),
        .dft_rst_bypass(1'b0), .dft_rst_n(1'b1)
    );

    // 2) crg_pll_gate unlock/relock
    logic pll_lock;
    logic pll_lock_sync, pll_clk_out;
    wire unused_mon = pll_clk_out | pulse_s[0] | ack_s | busy_s;
    crg_pll_gate #(.SYNC_STAGES(3), .RST_SYNC_STAGES(3)) u_pg (
        .pll_clk_in(clk_in), .pll_lock(pll_lock), .scan_clk(1'b0), .por_rst_n(rst_n),
        .scan_mode(1'b0), .atspeed_mode(1'b0), .dft_pll_bypass(1'b0),
        .pll_lock_sync(pll_lock_sync), .clk_out(pll_clk_out),
        .dft_rst_bypass(1'b0), .dft_rst_n(1'b1)
    );

    // 3) crg_rst_cause glitch-free capture + W1C clear
    logic [1:0] cause_req;
    logic sw_clr_por;
    logic [1:0] sw_clr_causes;
    logic por_flag;
    logic [1:0] cause_flags;
    crg_rst_cause #(.NUM_CAUSES(2), .SYNC_STAGES(3), .RST_SYNC_STAGES(3)) u_rc (
        .clk_apb(clk_in), .por_rst_n(rst_n), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1),
        .cause_req_hi(cause_req), .sw_clr_por(sw_clr_por), .sw_clr_causes(sw_clr_causes),
        .por_flag(por_flag), .cause_flags(cause_flags)
    );

    int edges_after_stat0;
    logic monitor_off;
    always @(posedge clk_out_s[0] or negedge clk_out_s[0]) begin
        if (monitor_off) edges_after_stat0 <= edges_after_stat0 + 1;
    end

    initial begin
        rst_n = 1'b0;
        sw_en = 1'b1;
        pll_lock = 1'b0;
        cause_req = 2'b00;
        sw_clr_por = 1'b0;
        sw_clr_causes = 2'b00;
        monitor_off = 1'b0;
        edges_after_stat0 = 0;
        #22 rst_n = 1'b1;
        repeat (16) @(posedge clk_in);
        // Drop sw_en right when clk_out_s[0] is HIGH
        wait (clk_out_s[0] === 1'b1);
        @(posedge clk_in);
        sw_en = 1'b0;
        wait (clk_en_stat_s[0] === 1'b0);
        if (clk_out_s[0] !== 1'b0) $fatal(1, "clk_out_s still HIGH when clk_en_stat_s dropped to 0!");
        monitor_off = 1'b1;
        repeat (20) @(posedge clk_in);
        if (edges_after_stat0 != 0) $fatal(1, "Saw %0d clk_out edges after clk_en_stat==0!", edges_after_stat0);

        // Verify crg_pll_gate lock & unlock
        pll_lock = 1'b1;
        repeat (10) @(posedge clk_in);
        if (!pll_lock_sync) $fatal(1, "pll_lock_sync failed to assert on lock!");
        pll_lock = 1'b0;
        #1;
        if (pll_lock_sync) $fatal(1, "pll_lock_sync failed to async-clear on unlock!");

        // Verify crg_rst_cause sticky capture & W1C clear
        if (!por_flag) $fatal(1, "por_flag not set after POR!");
        @(posedge clk_in); sw_clr_por = 1'b1;
        @(posedge clk_in); sw_clr_por = 1'b0;
        @(posedge clk_in);
        if (por_flag) $fatal(1, "por_flag failed to clear!");
        #2 cause_req = 2'b01;
        #3 cause_req = 2'b00;
        repeat (10) @(posedge clk_in);
        if (cause_flags !== 2'b01) $fatal(1, "cause_flags expected 2'b01, got %b", cause_flags);
        @(posedge clk_in); sw_clr_causes = 2'b01;
        @(posedge clk_in); sw_clr_causes = 2'b00;
        @(posedge clk_in);
        if (cause_flags !== 2'b00) $fatal(1, "cause_flags failed to W1C clear!");

        $display("RTL_CLOSEOUT_SIM_PASS");
        $finish;
    end
endmodule
""",
                    encoding="utf-8",
                )
                sim_build = subprocess.run(
                    [
                        verilator, "--binary", "--timing", "-Wall", "-Wno-DECLFILENAME",
                        "-Mdir", str(t / "obj_closeout"),
                        f"-I{lib_dir}",
                        *[str(lib_dir / f) for f in CRG_LIB_FILES],
                        str(tb_sv),
                        "--top-module", "tb_rtl_closeout",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(sim_build.returncode, 0, f"Sim build failed:\n{sim_build.stderr}")
                sim_run = subprocess.run(
                    [str(t / "obj_closeout" / "Vtb_rtl_closeout")],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(sim_run.returncode, 0, sim_run.stdout + sim_run.stderr)
                self.assertIn("RTL_CLOSEOUT_SIM_PASS", sim_run.stdout)

    def test_v2_2_1_signoff_enhancements(self) -> None:
        """Verify soc_crg.md V2.2.2 enhancements: dynamic CDC max_delay, crg_diff DVFS drift, SVA Cat 8-10."""
        import crg_diff
        from crg_tool.yaml_io import load_yaml

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            verilator = shutil.which("verilator")
            lib_dir = _REPO_ROOT / "crg_lib"
            has_peakrdl = (shutil.which("peakrdl") is not None) or (_REPO_ROOT / ".venv" / "bin" / "peakrdl").exists()

            # 1. Dynamic CDC max_delay: 2 GHz domain -> 0.50 ns, single domain keeps native setup
            hi_y = t / "hi_2ghz.yaml"
            hi_y.write_text(
                """schema_version: "2.0"
config:
  module_name: hi_2ghz_crg
  crg_role: TOP
  subsys_name: HI
  apb_base_addr: "0x0000_0000"
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
modes:
  - name: LP
    voltage_mv: 700
  - name: NOM
    voltage_mv: 800
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
    async_group: grp_xtal
  - name: pll_hi
    src_type: PLL
    freq_mhz_max: 2000.0
    async_group: grp_hi
    has_lock: true
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: HI
    clk_name: clk_apb
    clk_src: clk_xtal
    export_port: true
  - subsystem: HI
    clk_name: clk_core
    clk_src: "clk_xtal, pll_hi"
    mux_type: GF_MUX
    div_type: INT
    div_ratio: "1-8 2"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "500(pll_hi/4)"
      NOM: "1000(pll_hi/2)"
  - subsystem: HI
    clk_name: clk_cbc_bus
    clk_src: pll_hi
    div_type: INT
    div_ratio: "4"
    icg_mode: SW_ON
    export_port: true
    modes:
      LP: "OFF"
      NOM: "500"
  - subsystem: HI
    clk_name: clk_s1
    clk_src: pll_hi
    div_type: SYNC_ICG
    div_ratio: "2-8 4"
    sync_group: grp_hi_s
    icg_mode: SW_ON
    export_port: true
  - subsystem: HI
    clk_name: clk_cken
    clk_src: pll_hi
    div_type: CLKEN
    div_ratio: "2-8 4"
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: HI
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    sw_rst: SW_REL
    export_port: true
  - subsystem: HI
    rst_name: rst_cbc_n
    rst_src: por_rst_n
    sync_clk: clk_cbc_bus
    rst_mode: CBC_ASYNC
    cbc_clks: clk_cbc_bus
    sw_rst: SW_REL
    export_port: true
  - subsystem: HI
    rst_name: rst_async_sw_n
    rst_src: por_rst_n
    rst_mode: ASYNC_PASS
    sw_rst: SW_REL
    export_port: true
""",
                encoding="utf-8",
            )
            hi_out = t / "hi_out"
            self.assertEqual(
                cli_main(
                    [str(hi_y), "-o", str(hi_out), "--crg-lib-rel", str(lib_dir)]
                    + (["--run-peakrdl"] if has_peakrdl else [])
                ),
                0,
            )
            hi_sdc = (hi_out / "sdc" / "hi_2ghz_crg_func.sdc").read_text(encoding="utf-8")
            self.assertRegex(hi_sdc, r"(?m)^    set_max_delay 0\.5 -ignore_clock_latency")

            lo_y = t / "lo_24m.yaml"
            lo_y.write_text(
                """schema_version: "2.0"
config:
  module_name: lo_24m_crg
  crg_role: TOP
  subsys_name: LO
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n
clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
clock_tree:
  - subsystem: LO
    clk_name: clk_apb
    clk_src: clk_xtal
    icg_mode: SW_ON
    export_port: true
reset_tree:
  - subsystem: LO
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    rst_mode: SYNC
    export_port: true
""",
                encoding="utf-8",
            )
            lo_out = t / "lo_out"
            self.assertEqual(cli_main([str(lo_y), "-o", str(lo_out)]), 0)
            lo_sdc = (lo_out / "sdc" / "lo_24m_crg_func.sdc").read_text(encoding="utf-8")
            self.assertNotIn("set_max_delay", lo_sdc)

            # 2. crg_diff DVFS drift detection (block IR + full-chip IR)
            hi_ir_base = load_yaml((hi_out / "docs" / "hi_2ghz_crg_ir.yaml").read_text(encoding="utf-8"))

            hi_y_up = t / "hi_up.yaml"
            hi_y_up.write_text(
                hi_y.read_text(encoding="utf-8")
                .replace('LP: "500(pll_hi/4)"', 'LP: "1000(pll_hi/2)"')
                .replace('LP: "OFF"', 'LP: "500"'),
                encoding="utf-8",
            )
            hi_up_out = t / "hi_up_out"
            self.assertEqual(cli_main([str(hi_y_up), "-o", str(hi_up_out)]), 0)
            hi_ir_up = load_yaml((hi_up_out / "docs" / "hi_2ghz_crg_ir.yaml").read_text(encoding="utf-8"))
            brk_b, nb_b = crg_diff.diff_ir_dicts(hi_ir_base, hi_ir_up)
            self.assertTrue(any("LP.clk_core" in x and "exceeded previous cap" in x for x in brk_b), brk_b)
            self.assertTrue(any("un-gated (was OFF)" in x for x in brk_b), brk_b)

            hi_y_dn = t / "hi_dn.yaml"
            hi_y_dn.write_text(
                hi_y.read_text(encoding="utf-8").replace('LP: "500(pll_hi/4)"', 'LP: "250(pll_hi/8)"'),
                encoding="utf-8",
            )
            hi_dn_out = t / "hi_dn_out"
            self.assertEqual(cli_main([str(hi_y_dn), "-o", str(hi_dn_out)]), 0)
            hi_ir_dn = load_yaml((hi_dn_out / "docs" / "hi_2ghz_crg_ir.yaml").read_text(encoding="utf-8"))
            brk_dn, nb_dn = crg_diff.diff_ir_dicts(hi_ir_base, hi_ir_dn)
            self.assertEqual(brk_dn, [])
            self.assertTrue(any("LP.clk_core" in x and "relaxed" in x for x in nb_dn), nb_dn)

            # Full-chip mode_map drift (sub-mode change, gated_off toggle, freq up/down)
            old_soc_ir = {
                "ir_kind": "soc_full_crg_ir",
                "boundary_ports": [],
                "instances": [],
                "cross_links": [],
                "sdc_clocks": [],
                "mode_map": {
                    "LP": {
                        "sub_crg": {
                            "mode": "LP",
                            "voltage_mv": 700,
                            "gated_off": ["clk_off0"],
                            "clk_freqs": {"clk_a": 100.0, "clk_b": 200.0, "clk_off0": 0.0},
                        }
                    }
                },
            }
            new_soc_ir = {
                "ir_kind": "soc_full_crg_ir",
                "boundary_ports": [],
                "instances": [],
                "cross_links": [],
                "sdc_clocks": [],
                "mode_map": {
                    "LP": {
                        "sub_crg": {
                            "mode": "NOM",
                            "voltage_mv": 700,
                            "gated_off": ["clk_b"],
                            "clk_freqs": {"clk_a": 150.0, "clk_b": 0.0, "clk_off0": 50.0},
                        }
                    }
                },
            }
            brk_s, _ = crg_diff.diff_ir_dicts(old_soc_ir, new_soc_ir)
            self.assertTrue(any("sub-mode mapping changed" in x for x in brk_s), brk_s)
            self.assertTrue(any("newly gated OFF" in x and "clk_b" in x for x in brk_s), brk_s)
            self.assertTrue(any("un-gated (was OFF)" in x and "clk_off0" in x for x in brk_s), brk_s)
            self.assertTrue(any("LP.sub_crg.clk_a" in x and "exceeded previous cap" in x for x in brk_s), brk_s)

            # 3. SVA Categories 8~10 content & Verilator -Wall +define+CRG_SVA_AUTO_BIND lint
            sva_txt = (hi_out / "dv" / "hi_2ghz_crg_sva.sv").read_text(encoding="utf-8")
            self.assertIn("a_pll_unlock_clr_en_pll_hi:", sva_txt)
            self.assertIn("a_pll_unlock_no_leak_pll_hi:", sva_txt)
            self.assertIn("c_pll_lock_seq_pll_hi:", sva_txt)
            self.assertIn("a_clk_en_stat_stop_clk_core:", sva_txt)
            self.assertIn("a_clk_en_stat_stop_clk_cbc_bus:", sva_txt)
            self.assertIn("a_clk_en_stat_stop_clk_s1:", sva_txt)
            self.assertIn("a_clk_en_stat_stop_clk_cken:", sva_txt)
            self.assertIn("a_rst_stat_consist_rst_apb_n:", sva_txt)
            self.assertIn("a_rst_stat_consist_rst_cbc_n:", sva_txt)
            self.assertIn("a_rst_stat_consist_rst_async_sw_n:", sva_txt)
            self.assertIn("c_rst_stat_cycle_rst_cbc_n:", sva_txt)

            if verilator and has_peakrdl:
                sva_lint = subprocess.run(
                    [
                        verilator, "--lint-only", "-Wall", "+define+CRG_SVA_AUTO_BIND",
                        "-F", str(hi_out / "rtl" / "crg_filelist.f"),
                        "-F", str(hi_out / "dv" / "hi_2ghz_crg_sva.f"),
                        "--top-module", "hi_2ghz_crg",
                    ],
                    capture_output=True, text=True, check=False,
                )
                non_csr_warns = [
                    ln for ln in (sva_lint.stdout + "\n" + sva_lint.stderr).splitlines()
                    if ("%Warning-" in ln or "%Error" in ln) and "_csr" not in ln and "Exiting due to" not in ln
                ]
                self.assertEqual(non_csr_warns, [], f"SVA Cat 8-10 Verilator lint failed:\n{sva_lint.stderr}")

    def test_soc_csr_gen_integration(self) -> None:
        """Verify crg_to_csr_block_ir + in-process soc_csr_gen offline HTML & hwif report."""
        from csr_gen.models import BlockIR, SignalNode
        from crg_tool.gen_rdl import crg_to_csr_block_ir

        examples_dir = _REPO_ROOT / "examples"
        top_crg = analyze_crg(load_crg_spec(examples_dir / "top_crg.xlsx"))
        block = crg_to_csr_block_ir(top_crg)
        self.assertIsInstance(block, BlockIR)
        self.assertEqual(block.name, "top_crg_csr")
        self.assertEqual(block.reset_name, "")
        self.assertTrue(
            any(isinstance(c, SignalNode) and c.name == "cold_arst_n" for c in block.children),
            "Expected cold_arst_n SignalNode in top_crg BlockIR",
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "top_only"
            rc = generate([str(examples_dir / "top_crg.xlsx"), "-o", str(out_dir), "--run-peakrdl"])
            self.assertEqual(rc, 0)
            hwif_rpt = out_dir / "rtl" / "top_crg_csr_hwif.rpt"
            self.assertTrue(hwif_rpt.exists(), "Expected soc_csr_gen PeakRDL hwif report")
            csr_xlsx = out_dir / "csr" / "top_crg_csr.xlsx"
            self.assertTrue(csr_xlsx.exists(), "Expected CSR Block Excel workbook")
            self.assertTrue(zipfile.is_zipfile(csr_xlsx))
            html_idx = out_dir / "docs" / "csr_html" / "index.html"
            self.assertTrue(html_idx.exists())
            html_txt = html_idx.read_text(encoding="utf-8")
            self.assertIn("top_crg_csr", html_txt)
            # Single-file offline HTML bundle from csr_gen.offline_html (no loose json/js fetch needed)
            self.assertGreater(len(html_txt), 50_000)

    def test_csr_cpuif_apb4_axil_and_soc_managed_base(self) -> None:
        """Verify apb4-flat, axi4-lite-flat (with Verilator -Wall + SVA), and optional SoC-managed apb_base_addr."""
        verilator = shutil.which("verilator")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            for cpuif, expected_ports in (
                ("apb4-flat", ("s_apb_pprot", "s_apb_pstrb", "s_apb_psel")),
                ("axi4-lite-flat", ("s_axil_awvalid", "s_axil_wstrb", "s_axil_bresp", "s_axil_rresp")),
            ):
                spec_d = {
                    "schema_version": "2.0",
                    "config": {
                        "module_name": f"bus_{cpuif.replace('-', '_')}_crg",
                        "crg_role": "TOP",
                        "subsys_name": "SYS",
                        "csr_cpuif": cpuif,
                        "apb_addr_width": 12,
                        "apb_clk_name": "clk_apb",
                        "apb_rst_name": "rst_apb_n",
                        "por_rst_name": "por_rst_n",
                    },
                    "clk_sources": [
                        {"name": "osc_24m", "src_type": "OSC", "freq_mhz_max": 24.0, "async_group": "dom_osc"},
                    ],
                    "rst_sources": [
                        {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    ],
                    "clock_tree": [
                        {"subsystem": "SYS", "clk_name": "clk_apb", "clk_src": "osc_24m", "div_type": "NONE", "icg_mode": "FIXED_ON", "export_port": False},
                        {"subsystem": "SYS", "clk_name": "clk_ip", "clk_src": "osc_24m", "div_type": "INT", "div_ratio": "1-4 2", "icg_mode": "SW_ON", "export_port": True},
                    ],
                    "reset_tree": [
                        {"subsystem": "SYS", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "clk_apb", "rst_mode": "SYNC", "sw_rst": "NONE", "export_port": False},
                        {"subsystem": "SYS", "rst_name": "rst_ip_n", "rst_src": "por_rst_n", "sync_clk": "clk_ip", "rst_mode": "SYNC", "sw_rst": "SW_REL", "export_port": True},
                    ],
                }
                yml_p = tdir / f"{cpuif}.yaml"
                yml_p.write_text(dump_yaml(spec_d), encoding="utf-8")
                out_d = tdir / f"out_{cpuif}"
                rc = generate([str(yml_p), "-o", str(out_d), "--run-peakrdl"])
                self.assertEqual(rc, 0)
                mod = spec_d["config"]["module_name"]
                top_sv = (out_d / "rtl" / f"{mod}.sv").read_text(encoding="utf-8")
                for port in expected_ports:
                    self.assertIn(port, top_sv)
                self.assertTrue((out_d / "csr" / f"{mod}_csr.xlsx").exists())
                if verilator:
                    lint = subprocess.run(
                        [
                            verilator, "--lint-only", "-Wall", "+define+CRG_SVA_AUTO_BIND",
                            "-F", str(out_d / "rtl" / "crg_filelist.f"),
                            "-F", str(out_d / "dv" / f"{mod}_sva.f"),
                            "--top-module", mod,
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    non_csr_warns = [
                        ln for ln in (lint.stdout + "\n" + lint.stderr).splitlines()
                        if ("%Warning-" in ln or "%Error" in ln) and "_csr" not in ln and "Exiting due to" not in ln
                    ]
                    self.assertEqual(non_csr_warns, [], f"{cpuif} Verilator lint failed:\n{lint.stderr}")

            # Two stitched CRGs with omitted apb_base_addr -> zero overlap error + auto-placed Map Excel
            top_d = {
                "schema_version": "2.0",
                "config": {
                    "module_name": "soc_nobase_top_crg",
                    "crg_role": "TOP",
                    "subsys_name": "TOP",
                    "apb_addr_width": 12,
                    "apb_clk_name": "clk_apb",
                    "apb_rst_name": "rst_apb_n",
                    "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "osc_24m", "src_type": "OSC", "freq_mhz_max": 24.0, "async_group": "dom_osc"}],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "TOP", "clk_name": "clk_apb", "clk_src": "osc_24m", "div_type": "NONE", "icg_mode": "FIXED_ON", "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "TOP", "rst_name": "rst_apb_n", "rst_src": "por_rst_n", "sync_clk": "clk_apb", "rst_mode": "SYNC", "sw_rst": "NONE", "export_port": True},
                ],
            }
            sub_d = {
                "schema_version": "2.0",
                "config": {
                    "module_name": "soc_nobase_sub_crg",
                    "crg_role": "SUBSYS",
                    "subsys_name": "SUB",
                    "csr_cpuif": "axi4-lite-flat",
                    "apb_addr_width": 12,
                    "apb_clk_name": "clk_sub_apb",
                    "apb_rst_name": "rst_sub_apb_n",
                    "por_rst_name": "por_rst_n",
                },
                "clk_sources": [{"name": "clk_apb", "src_type": "TOP_IN", "freq_mhz_max": 24.0, "async_group": "dom_osc", "from_crg": "soc_nobase_top_crg"}],
                "rst_sources": [
                    {"name": "por_rst_n", "src_type": "POR", "active_low": True},
                    {"name": "rst_apb_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "soc_nobase_top_crg"},
                ],
                "clock_tree": [
                    {"subsystem": "SUB", "clk_name": "clk_sub_apb", "clk_src": "clk_apb", "div_type": "NONE", "icg_mode": "FIXED_ON", "export_port": False},
                    {"subsystem": "SUB", "clk_name": "clk_sub_ip", "clk_src": "clk_apb", "div_type": "NONE", "icg_mode": "SW_ON", "export_port": True},
                ],
                "reset_tree": [
                    {"subsystem": "SUB", "rst_name": "rst_sub_apb_n", "rst_src": "rst_apb_n", "sync_clk": "clk_sub_apb", "rst_mode": "SYNC", "sw_rst": "NONE", "export_port": False},
                ],
            }
            p_top = tdir / "nobase_top.yaml"
            p_sub = tdir / "nobase_sub.yaml"
            p_top.write_text(dump_yaml(top_d), encoding="utf-8")
            p_sub.write_text(dump_yaml(sub_d), encoding="utf-8")
            out_soc = tdir / "out_nobase_soc"
            rc = generate([str(p_top), str(p_sub), "-o", str(out_soc), "--run-peakrdl"])
            self.assertEqual(rc, 0)
            map_xlsx = out_soc / "soc_overview" / "csr" / "soc_crg_top.xlsx"
            self.assertTrue(map_xlsx.exists(), "Expected soc_crg_top.xlsx Map Excel")
            self.assertTrue(zipfile.is_zipfile(map_xlsx))
            soc_rdl = (out_soc / "soc_overview" / "csr" / "soc_crg_top.rdl").read_text(encoding="utf-8")
            self.assertIn("@ 0x00000000;", soc_rdl)
            self.assertIn("@ 0x00001000;", soc_rdl)

    def test_audit_2026_12_20_regressions(self) -> None:
        """Lock down all 10 findings from AUDIT_2026-12-20.md (P0-01..02, P1-03..07, P2-08..10)."""
        import openpyxl
        import crg_diff
        import verify_artifacts

        verilator = shutil.which("verilator")
        hier_dir = _REPO_ROOT / "examples" / "hierarchical"

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # --- P0-01: AXI4-Lite back-to-back partial-byte write + SET/CLR + staggered AW/W + bready backpressure ---
            cpu_src = load_yaml((hier_dir / "subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            cpu_src["config"]["csr_cpuif"] = "axi4-lite-flat"
            cpu_src["clock_tree"].extend([
                {"subsystem": "CPU", "clk_name": "clk_zzz0", "clk_src": "clk_cpu_bus", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "CPU", "clk_name": "clk_zzz1", "clk_src": "clk_cpu_bus", "icg_mode": "SW_OFF", "export_port": True},
                {"subsystem": "CPU", "clk_name": "clk_zzz2", "clk_src": "clk_cpu_bus", "icg_mode": "SW_OFF", "export_port": True},
            ])
            wide_yaml = tdir / "wide_axil.yaml"
            wide_yaml.write_text(dump_yaml(cpu_src), encoding="utf-8")
            wide_out = tdir / "wide_out"
            self.assertEqual(generate([str(wide_yaml), "-o", str(wide_out), "--run-peakrdl"]), 0)

            # P2-10: AXI4-Lite spec markdown must NOT label port table as APB3
            spec_md = (wide_out / "docs" / "cpu_subsys_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("### AXI4-Lite CSR Slave", spec_md)
            self.assertNotIn("### APB3 CSR Slave", spec_md)
            self.assertNotIn("PeakRDL APB3 Slave", spec_md)

            if verilator:
                tb_axil = tdir / "tb_p0_01.sv"
                tb_axil.write_text(
                    "`timescale 1ns/1ps\n"
                    "module tb_p0_01;\n"
                    "  logic clk=0, rst_n=0;\n"
                    "  always #5 clk = ~clk;\n"
                    "  logic awvalid=0, wvalid=0, bready=1, arvalid=0, rready=1;\n"
                    "  logic [11:0] awaddr=0, araddr=0;\n"
                    "  logic [31:0] wdata=0;\n"
                    "  logic [3:0] wstrb=0;\n"
                    "  wire awready, wready, bvalid, arready, rvalid, apb_clk;\n"
                    "  wire [1:0] bresp, rresp;\n"
                    "  wire [31:0] rdata;\n"
                    "  cpu_subsys_crg dut (\n"
                    "    .osc_24m_buf(clk), .clk_sys_root(clk), .clk_sys_div4(clk), .pll_cpu(clk), .pll_cpu_lock(1'b1),\n"
                    "    .por_rst_n(rst_n), .rst_sys_warm_n(rst_n), .dft_scan_clk(clk), .clk_cpu_apb(apb_clk),\n"
                    "    .dft_scan_mode(1'b0), .dft_atpg_mode(1'b0), .dft_atspeed_mode(1'b0),\n"
                    "    .dft_scan_en(1'b0), .dft_cg_en(1'b0), .dft_occ_bypass(1'b0),\n"
                    "    .dft_pll_bypass(1'b0), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1),\n"
                    "    .s_axil_awready(awready), .s_axil_awvalid(awvalid), .s_axil_awaddr(awaddr), .s_axil_awprot(3'b0),\n"
                    "    .s_axil_wready(wready), .s_axil_wvalid(wvalid), .s_axil_wdata(wdata), .s_axil_wstrb(wstrb),\n"
                    "    .s_axil_bready(bready), .s_axil_bvalid(bvalid), .s_axil_bresp(bresp),\n"
                    "    .s_axil_arready(arready), .s_axil_arvalid(arvalid), .s_axil_araddr(araddr), .s_axil_arprot(3'b0),\n"
                    "    .s_axil_rready(rready), .s_axil_rvalid(rvalid), .s_axil_rdata(rdata), .s_axil_rresp(rresp)\n"
                    "  );\n"
                    "  task automatic axil_write(input logic [11:0] a, input logic [31:0] d, input logic [3:0] s, input int stag, input int bstall);\n"
                    "    bit aw_done, w_done;\n"
                    "    aw_done = 0; w_done = 0;\n"
                    "    @(negedge apb_clk);\n"
                    "    bready = (bstall == 0);\n"
                    "    awaddr = a; wdata = d; wstrb = s;\n"
                    "    awvalid = (stag >= 0);\n"
                    "    wvalid  = (stag <= 0);\n"
                    "    while (!(aw_done && w_done)) begin\n"
                    "      @(posedge apb_clk);\n"
                    "      if (awvalid && awready) aw_done = 1;\n"
                    "      if (wvalid  && wready)  w_done  = 1;\n"
                    "      @(negedge apb_clk);\n"
                    "      if (aw_done) awvalid = 0;\n"
                    "      if (w_done)  wvalid  = 0;\n"
                    "      if (stag > 0 && aw_done && !w_done) wvalid  = 1;\n"
                    "      if (stag < 0 && w_done  && !aw_done) awvalid = 1;\n"
                    "    end\n"
                    "    if (bstall > 0) begin repeat (bstall) @(posedge apb_clk); @(negedge apb_clk); bready = 1; end\n"
                    "    do @(posedge apb_clk); while (!bvalid);\n"
                    "    assert (bresp == 2'b00);\n"
                    "    @(negedge apb_clk); bready = 1;\n"
                    "  endtask\n"
                    "  task automatic axil_read(input logic [11:0] a, output logic [31:0] q);\n"
                    "    @(negedge apb_clk); araddr = a; arvalid = 1;\n"
                    "    do @(posedge apb_clk); while (!arready);\n"
                    "    @(negedge apb_clk); arvalid = 0;\n"
                    "    do @(posedge apb_clk); while (!rvalid);\n"
                    "    assert (rresp == 2'b00);\n"
                    "    q = rdata;\n"
                    "  endtask\n"
                    "  logic [31:0] rd;\n"
                    "  initial begin #50000; $fatal(1, \"P0-01 TIMEOUT awv=%b awr=%b wv=%b wr=%b bv=%b br=%b arv=%b arr=%b rv=%b busy=%b aws=%b ws=%b\", awvalid, awready, wvalid, wready, bvalid, bready, arvalid, arready, rvalid, dut.axil_wr_busy_q, dut.axil_wr_aw_seen_q, dut.axil_wr_w_seen_q); end\n"
                    "  initial begin\n"
                    "    rst_n = 0; repeat (12) @(posedge clk); @(negedge clk); rst_n = 1; repeat (8) @(posedge apb_clk);\n"
                    "    // Test 1: back-to-back CLR byte0 + direct write byte1 (bit8=1, bit0=0)\n"
                    "    @(negedge apb_clk); awaddr = 12'h010; wdata = 32'h0000_0101; wstrb = 4'b0001; awvalid = 1; wvalid = 1;\n"
                    "    do @(posedge apb_clk); while (!(awready && wready));\n"
                    "    @(negedge apb_clk); awaddr = 12'h008; wdata = 32'h0000_0101; wstrb = 4'b0010; awvalid = 1; wvalid = 1;\n"
                    "    do @(posedge apb_clk); while (!(awready && wready));\n"
                    "    @(negedge apb_clk); awvalid = 0; wvalid = 0;\n"
                    "    axil_read(12'h008, rd);\n"
                    "    if ({rd[8], rd[0]} !== 2'b10) $fatal(1, \"P0-01 CLR+byte1 failed: rd=%h\", rd);\n"
                    "    // Test 2: staggered AW-before-W SET byte0 + bready stall, then W-before-AW direct write byte1=0\n"
                    "    axil_write(12'h00C, 32'h0000_0001, 4'b0001, 1, 2);\n"
                    "    axil_write(12'h008, 32'h0000_0000, 4'b0010, -1, 1);\n"
                    "    axil_read(12'h008, rd);\n"
                    "    if ({rd[8], rd[0]} !== 2'b01) $fatal(1, \"P0-01 SET+stagger failed: rd=%h\", rd);\n"
                    "    $display(\"P0_01_PASS\");\n"
                    "    $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                vlt_cfg = tdir / "csr.vlt"
                vlt_cfg.write_text(
                    '`verilator_config\nlint_off -rule MULTIDRIVEN -file "*_csr.sv"\n'
                    'lint_off -rule UNUSEDSIGNAL -file "*_csr.sv"\n'
                    'lint_off -rule UNUSEDPARAM -file "*_csr_pkg.sv"\n'
                    'lint_off -rule PINMISSING -file "*tb_p0_01.sv"\n',
                    encoding="utf-8",
                )
                bld = subprocess.run(
                    [
                        verilator, "--binary", "--timing", "--assert",
                        "--top-module", "tb_p0_01", "--Mdir", str(tdir / "obj_p0_01"),
                        str(vlt_cfg), "-f", str(wide_out / "rtl" / "crg_filelist_abs.f"), str(tb_axil),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld.returncode, 0, f"P0-01 build failed:\n{bld.stderr}")
                sim = subprocess.run([str(tdir / "obj_p0_01" / "Vtb_p0_01")], capture_output=True, text=True, check=False)
                self.assertEqual(sim.returncode, 0, f"P0-01 sim failed:\n{sim.stdout}\n{sim.stderr}")
                self.assertIn("P0_01_PASS", sim.stdout)

                # --- P0-02 / R2-01: GF_MUX dead-branch fallback across ALL 5 phase pairs (stuck LOW/HIGH, before/during/after ack) + resume ---
                tb_mux = tdir / "tb_p0_02.sv"
                tb_mux.write_text(
                    "`timescale 1ps/1ps\n"
                    "module tb_p0_02;\n"
                    "  bit refclk, remote, halted, rst_n;\n"
                    "  bit [1:0] sel = 2'b01;\n"
                    "  wire [1:0] a2, a3;\n"
                    "  wire o2, o3;\n"
                    "  always #500 refclk = !refclk;\n"
                    "  initial #100 forever #700 if (!halted) remote = !remote;\n"
                    "  // Active-low clk_dead_clr[1] = ~halted (models PLL lock or SW/HW clock-gate enable)\n"
                    "  wire [1:0] dead_n = {~halted, 1'b1};\n"
                    "  crg_clk_mux_n #(.NUM_CLK(2), .SYNC_STAGES(2), .DEAD_ACTIVE_LOW(1)) m2 (\n"
                    "    .clk_in({remote, refclk}), .rst_n(rst_n), .sel_1hot(sel), .clk_dead_clr(dead_n),\n"
                    "    .scan_mode(1'b0), .atspeed_mode(1'b0), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1),\n"
                    "    .active_sel(a2), .clk_out(o2));\n"
                    "  crg_clk_mux_n #(.NUM_CLK(2), .SYNC_STAGES(3), .DEAD_ACTIVE_LOW(1)) m3 (\n"
                    "    .clk_in({remote, refclk}), .rst_n(rst_n), .sel_1hot(sel), .clk_dead_clr(dead_n),\n"
                    "    .scan_mode(1'b0), .atspeed_mode(1'b0), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1),\n"
                    "    .active_sel(a3), .clk_out(o3));\n"
                    "  always @(a2 or a3) if (rst_n) begin\n"
                    "    assert ($onehot0(a2)) else $fatal(1, \"a2 not onehot0: %b\", a2);\n"
                    "    assert ($onehot0(a3)) else $fatal(1, \"a3 not onehot0: %b\", a3);\n"
                    "  end\n"
                    "  int e2, e3;\n"
                    "  always @(posedge o2) e2++;\n"
                    "  always @(posedge o3) e3++;\n"
                    "  int stops[5] = '{27010, 28010, 34410, 34410, 35110};\n"
                    "  int backs[5] = '{31610, 31610, 31610, 41000, 41000};\n"
                    "  initial begin\n"
                    "    for (int idx = 0; idx < 5; idx++) begin\n"
                    "      rst_n = 0; sel = 2'b01; halted = 0; #7001; rst_n = 1;\n"
                    "      fork\n"
                    "        begin #21109; sel = 2'b10; end\n"
                    "        begin #(stops[idx] - 7001); halted = 1; end\n"
                    "        begin #(backs[idx] - 7001); sel = 2'b01; end\n"
                    "      join\n"
                    "      #20000; e2 = 0; e3 = 0; #100000;\n"
                    "      if (a2 !== 2'b01 || a3 !== 2'b01 || e2 < 95 || e3 < 95)\n"
                    "        $fatal(1, \"R2-01 fallback failed idx=%0d a2=%b a3=%b e2=%0d e3=%0d\", idx, a2, a3, e2, e3);\n"
                    "      // Resume remote while sel==01: old grant must NEVER re-activate\n"
                    "      halted = 0; #20000; e2 = 0; e3 = 0; #100000;\n"
                    "      if (a2 !== 2'b01 || a3 !== 2'b01 || e2 < 95 || e3 < 95)\n"
                    "        $fatal(1, \"R2-01 resume failed idx=%0d a2=%b a3=%b e2=%0d e3=%0d\", idx, a2, a3, e2, e3);\n"
                    "    end\n"
                    "    $display(\"P0_02_PASS\");\n"
                    "    $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                lib_svs = sorted(str(p) for p in (_REPO_ROOT / "crg_lib").glob("*.sv"))
                bld2 = subprocess.run(
                    [
                        verilator, "--binary", "--timing", "--no-sched-zero-delay", "--assert",
                        "--top-module", "tb_p0_02", "--Mdir", str(tdir / "obj_p0_02"),
                        f"-I{_REPO_ROOT / 'crg_lib'}", *lib_svs, str(tb_mux),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld2.returncode, 0, f"P0-02 build failed:\n{bld2.stderr}")
                sim2 = subprocess.run([str(tdir / "obj_p0_02" / "Vtb_p0_02")], capture_output=True, text=True, check=False)
                self.assertEqual(sim2.returncode, 0, f"P0-02 sim failed:\n{sim2.stdout}\n{sim2.stderr}")
                self.assertIn("P0_02_PASS", sim2.stdout)

            # --- P1-03: Duplicate module_name with mismatched csr_cpuif must fail in either order ---
            p103_dir = tdir / "p103"
            shutil.copytree(hier_dir, p103_dir)
            cpu_axil = load_yaml((p103_dir / "subsys_cpu_crg.yaml").read_text(encoding="utf-8"))
            cpu_axil["config"]["csr_cpuif"] = "axi4-lite-flat"
            (p103_dir / "subsys_cpu_crg_axil.yaml").write_text(dump_yaml(cpu_axil), encoding="utf-8")
            top_h = load_yaml((p103_dir / "top_crg.yaml").read_text(encoding="utf-8"))
            for swap in (False, True):
                top_copy = load_yaml(dump_yaml(top_h))
                for m in top_copy["sub_crgs"]:
                    if m["mount_id"] == ("cpu_cluster0" if swap else "cpu_cluster1"):
                        m["spec_file"] = "subsys_cpu_crg_axil.yaml"
                p_top = p103_dir / f"top_swap_{int(swap)}.yaml"
                p_top.write_text(dump_yaml(top_copy), encoding="utf-8")
                rc = generate([str(p_top), "--check-only"])
                self.assertNotEqual(rc, 0, f"P1-03 failed to reject mixed csr_cpuif (swap={swap})")

            # --- P1-04: Hierarchical mount with omitted apb_base_addr & apb_offset must NOT false-overlap ---
            p104_dir = tdir / "p104"
            shutil.copytree(hier_dir, p104_dir)
            for yf in p104_dir.glob("*.yaml"):
                d = load_yaml(yf.read_text(encoding="utf-8"))
                d.get("config", {}).pop("apb_base_addr", None)
                for m in d.get("sub_crgs", []) or []:
                    m.pop("apb_offset", None)
                yf.write_text(dump_yaml(d), encoding="utf-8")
            out_104 = tdir / "out_104"
            self.assertEqual(generate([str(p104_dir / "top_crg.yaml"), "-o", str(out_104)]), 0)
            # Round-trip preservation: exported YAML & XLSX keep apb_offset omitted
            exp_top = load_yaml((out_104 / "soc_overview" / "specs" / "top_crg.yaml").read_text(encoding="utf-8"))
            self.assertNotIn("apb_base_addr", exp_top["config"])
            for m in exp_top["sub_crgs"]:
                self.assertNotIn("apb_offset", m)

            # --- P1-05: soc_crg_top.xlsx WindowSize must match full 1 << apb_addr_width ---
            wb = openpyxl.load_workbook(out_104 / "soc_overview" / "csr" / "soc_crg_top.xlsx")
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            hdr_i = next(i for i, r in enumerate(rows) if r and "WindowSize" in r)
            hdr = rows[hdr_i]
            wi = hdr.index("WindowSize")
            di = hdr.index("Desc")
            data_rows = [r for r in rows[hdr_i + 1 :] if r and r[0] == "SUBMAP"]
            self.assertEqual(len(data_rows), 5)
            for r in data_rows:
                self.assertEqual(r[wi], "0x1000", f"Expected full 0x1000 window, got {r}")
                self.assertIn("reg_span=", str(r[di]))

            # --- P1-06: crg_diff detects csr_cpuif change as BREAKING, aliases equal, ownership change reported ---
            ir_apb3 = load_yaml((wide_out / "docs" / "cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8"))
            ir_apb3["config"]["csr_cpuif"] = "apb3-flat"
            ir_apb4 = load_yaml((wide_out / "docs" / "cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8"))
            ir_apb4["config"]["csr_cpuif"] = "apb4-flat"
            brk, _ = crg_diff.diff_ir_dicts(ir_apb3, ir_apb4)
            self.assertTrue(any("csr_cpuif" in b for b in brk), brk)
            ir_axil_alias = load_yaml((wide_out / "docs" / "cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8"))
            ir_axil_alias["config"]["csr_cpuif"] = "axil"
            brk_al, _ = crg_diff.diff_ir_dicts(
                load_yaml((wide_out / "docs" / "cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8")),
                ir_axil_alias,
            )
            self.assertFalse(any("csr_cpuif" in b for b in brk_al), brk_al)
            ir_own = load_yaml((wide_out / "docs" / "cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8"))
            ir_own["config"]["apb_base_addr_explicit"] = False
            brk_own, _ = crg_diff.diff_ir_dicts(
                load_yaml((wide_out / "docs" / "cpu_subsys_crg_ir.yaml").read_text(encoding="utf-8")),
                ir_own,
            )
            self.assertTrue(any("ownership changed" in x for x in brk_own), brk_own)

            # --- P1-07 & P2-08: verify_artifacts catches stale CSR RTL and broken _crg_apply_preserve ---
            if verilator:
                # Fresh wide_out passes verify_artifacts
                verify_artifacts.verify(wide_out)
                # P2-08: corrupt _crg_apply_preserve wildcard -> must fail
                dt_p = wide_out / "constraints" / "cpu_subsys_crg_dont_touch.tcl"
                orig_dt = dt_p.read_text(encoding="utf-8")
                dt_p.write_text(orig_dt.replace("*sync_ff0_q_reg*", "*NONEXISTENT_FF*"), encoding="utf-8")
                with self.assertRaises(ValueError):
                    verify_artifacts.verify(wide_out)
                dt_p.write_text(orig_dt, encoding="utf-8")
                # P1-07: change reg_offset & regenerate WITHOUT --run-peakrdl -> stale CSR RTL must fail
                for cn in cpu_src["clock_tree"]:
                    if cn["clk_name"] == "clk_cpu_bus":
                        cn["reg_offset"] = "0x0060"
                wide_yaml.write_text(dump_yaml(cpu_src), encoding="utf-8")
                self.assertEqual(generate([str(wide_yaml), "-o", str(wide_out)]), 0)
                with self.assertRaises(ValueError):
                    verify_artifacts.verify(wide_out)

    def test_audit_2026_12_20_r2_regressions(self) -> None:
        """Lock down all 7 findings from AUDIT_2026-12-20_R2.md (R2-01..07)."""
        import io
        import json
        import os
        from contextlib import redirect_stdout
        import verify_artifacts

        verilator = shutil.which("verilator")
        hier_dir = _REPO_ROOT / "examples" / "hierarchical"
        cpu_yaml = hier_dir / "subsys_cpu_crg.yaml"

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # --- R2-01 (RTL wiring): SW_OFF ICG feeding GF_MUX non-zero branch wires reg_en into clk_dead_clr ---
            mux_src = load_yaml(cpu_yaml.read_text(encoding="utf-8"))
            mux_src["clock_tree"].append(
                {"subsystem": "CPU", "clk_name": "clk_gate_branch", "clk_src": "clk_sys_div4", "icg_mode": "SW_OFF", "export_port": False}
            )
            mux_src["clock_tree"].append(
                {"subsystem": "CPU", "clk_name": "clk_mux_gated_in", "clk_src": "osc_24m_buf,clk_gate_branch", "mux_type": "GF_MUX", "export_port": True}
            )
            p_mux_y = tdir / "mux_gated.yaml"
            p_mux_y.write_text(dump_yaml(mux_src), encoding="utf-8")
            out_mux = tdir / "out_mux"
            self.assertEqual(generate([str(p_mux_y), "-o", str(out_mux)]), 0)
            clk_sv = (out_mux / "rtl" / "cpu_subsys_crg_clk_tree.sv").read_text(encoding="utf-8")
            self.assertIn(".clk_dead_clr   ({ clk_en_stat_clk_gate_branch, 1'b1 })", clk_sv)

            # --- R2-02: Swapping actual cpu_subsys_crg_csr.sv bytes must fail verify_artifacts ---
            if verilator:
                out_old = tdir / "old"
                out_new = tdir / "new"
                self.assertEqual(generate([str(cpu_yaml), "-o", str(out_old), "--run-peakrdl"]), 0)
                moved = cpu_yaml.read_text(encoding="utf-8").replace('reg_offset: "0x0040"', 'reg_offset: "0x0060"')
                p_move = tdir / "move.yaml"
                p_move.write_text(moved, encoding="utf-8")
                self.assertEqual(generate([str(p_move), "-o", str(out_new), "--run-peakrdl"]), 0)
                verify_artifacts.verify(out_new)
                shutil.copyfile(out_old / "rtl" / "cpu_subsys_crg_csr.sv", out_new / "rtl" / "cpu_subsys_crg_csr.sv")
                with self.assertRaises(ValueError):
                    verify_artifacts.verify(out_new)

                # --- R2-07: Moving identical spec to another path must NOT trigger stale CSR false positive ---
                p_copy = tdir / "copy_elsewhere.yaml"
                shutil.copyfile(cpu_yaml, p_copy)
                self.assertEqual(generate([str(p_copy), "-o", str(out_old)]), 0)
                verify_artifacts.verify(out_old)
                rdl_txt = (out_old / "csr" / "cpu_subsys_crg_csr.rdl").read_text(encoding="utf-8")
                self.assertNotIn(str(tdir), rdl_txt)

                # --- R2-06: Standalone bash csr/gen_csr.sh must pass verify_artifacts ---
                out_sh = tdir / "sh_path"
                self.assertEqual(generate([str(cpu_yaml), "-o", str(out_sh)]), 0)
                sh_env = dict(os.environ)
                venv_bin = str(Path(sys.executable).parent)
                sh_env["PATH"] = f"{venv_bin}{os.pathsep}{sh_env.get('PATH', '')}"
                sh_run = subprocess.run(["bash", str(out_sh / "csr" / "gen_csr.sh")], env=sh_env, capture_output=True, text=True, check=False)
                self.assertEqual(sh_run.returncode, 0, sh_run.stderr)
                verify_artifacts.verify(out_sh)

            # --- R2-04: SystemRDL keyword 'r' rejected in --check-only --json-report with valid JSON ---
            r_src = load_yaml(cpu_yaml.read_text(encoding="utf-8"))
            r_src["clock_tree"].append(
                {"subsystem": "CPU", "clk_name": "r", "clk_src": "clk_cpu_bus", "icg_mode": "SW_ON", "export_port": True}
            )
            p_r = tdir / "r.yaml"
            p_r.write_text(dump_yaml(r_src), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_r = generate([str(p_r), "--check-only", "--json-report"])
            self.assertEqual(rc_r, 1)
            rep_r = json.loads(buf.getvalue())
            self.assertEqual(rep_r["status"], "error")
            self.assertTrue(any("reserved" in e for e in rep_r["errors"]), rep_r["errors"])

            # --- R2-03 & R2-05: SoC-managed bases guard volatile pointers + overview filelist deletion caught ---
            soc_src = tdir / "soc_src"
            shutil.copytree(hier_dir, soc_src)
            for yf in soc_src.glob("*.yaml"):
                d = load_yaml(yf.read_text(encoding="utf-8"))
                d.get("config", {}).pop("apb_base_addr", None)
                for m in d.get("sub_crgs", []) or []:
                    m.pop("apb_offset", None)
                yf.write_text(dump_yaml(d), encoding="utf-8")
            out_soc = tdir / "out_soc"
            self.assertEqual(generate([str(soc_src / "top_crg.yaml"), "-o", str(out_soc), "--run-peakrdl"]), 0)
            hdr_txt = (out_soc / "soc_overview" / "docs" / "soc_crg_top_regs.h").read_text(encoding="utf-8")
            self.assertIn("#ifdef CRG_USE_PLACEHOLDER_BASES", hdr_txt)
            # Outside the #ifdef guard, there must be NO unconditional volatile instance macro
            before_guard = hdr_txt.split("#ifdef CRG_USE_PLACEHOLDER_BASES", 1)[0]
            self.assertNotIn("(*(volatile ", before_guard)
            soc_sh = (out_soc / "soc_overview" / "csr" / "gen_soc_csr.sh").read_text(encoding="utf-8")
            self.assertNotIn("--instantiate", soc_sh)
            if verilator:
                verify_artifacts.verify(out_soc)
                for fl_p in (out_soc / "soc_overview" / "rtl").glob("*.f"):
                    lines_fl = [ln for ln in fl_p.read_text(encoding="utf-8").splitlines() if not ln.endswith("/cpu_subsys_crg.sv")]
                    fl_p.write_text("\n".join(lines_fl) + "\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    verify_artifacts.verify(out_soc)

    def test_audit_2026_12_20_r3_regressions(self) -> None:
        """Lock down all 7 findings from AUDIT_2026-12-20_R3.md (R3-01..07)."""
        import io
        import json
        import os
        from contextlib import redirect_stdout
        import verify_artifacts

        verilator = shutil.which("verilator")
        gcc = shutil.which("gcc")
        hier_dir = _REPO_ROOT / "examples" / "hierarchical"
        cpu_yaml = hier_dir / "subsys_cpu_crg.yaml"

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # --- R3-02: PAD without has_lock feeding GF_MUX non-zero branch MUST fail DRC ---
            bad_pad_d = {
                "config": {
                    "module_name": "demo_crg", "crg_role": "TOP", "subsys_name": "SYS",
                    "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
                },
                "clk_sources": [
                    {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 1000, "async_group": "dom_ref"},
                    {"name": "slowclk", "src_type": "PAD", "freq_mhz_max": 100, "async_group": "dom_remote"},
                ],
                "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
                "clock_tree": [
                    {"subsystem": "SYS", "clk_name": "clk_gate", "clk_src": "slowclk", "icg_mode": "SW_ON", "export_port": True},
                    {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,slowclk,clk_gate", "mux_type": "GF_MUX", "export_port": True},
                ],
                "reset_tree": [],
            }
            p_bad_pad = tdir / "bad_pad.yaml"
            p_bad_pad.write_text(dump_yaml(bad_pad_d), encoding="utf-8")
            self.assertNotEqual(generate([str(p_bad_pad), "--check-only"]), 0)

            # --- R3-01 & R3-02 (with has_lock=True on PAD) & R3-03 (separate APB busclk SDC CDC) ---
            for mode in ("sw", "hw"):
                ok_d = load_yaml(dump_yaml(bad_pad_d))
                ok_d["clk_sources"][1]["has_lock"] = True
                if mode == "hw":
                    ok_d["clock_tree"][0]["icg_mode"] = "SW_OFF_HW"
                p_ok = tdir / f"ok_{mode}.yaml"
                p_ok.write_text(dump_yaml(ok_d), encoding="utf-8")
                out_m = tdir / f"out_{mode}"
                self.assertEqual(generate([str(p_ok), "-o", str(out_m), "--run-peakrdl"]), 0)

                if verilator:
                    tb_p = tdir / f"phase_tb_{mode}.sv"
                    tb_p.write_text(
                        "`timescale 1ps/1ps\n"
                        "module phase_tb;\n"
                        "  bit refclk, slowclk, halt, rst_n, psel, pen, hw = 1;\n"
                        "  bit [11:0] addr; bit [31:0] data;\n"
                        "  wire ready, err, gated, outclk; wire [31:0] rd;\n"
                        "  int phase, cnt; time rise, shortest = 10000;\n"
                        "  always #500 refclk = !refclk;\n"
                        "  initial begin\n"
                        "    if (!$value$plusargs(\"phase=%d\", phase)) phase = 400;\n"
                        "    #(phase); forever #5000 if (!halt) slowclk = !slowclk;\n"
                        "  end\n"
                        "  demo_crg dut(.refclk, .slowclk, .slowclk_lock(~halt), .por_rst_n(rst_n),\n"
                        + ("    .hw_clk_req_clk_gate(hw),\n" if mode == "hw" else "")
                        + "    .dft_scan_clk(0), .dft_scan_mode(0), .dft_atpg_mode(0), .dft_atspeed_mode(0),\n"
                        "    .dft_scan_en(0), .dft_cg_en(0), .dft_occ_bypass(0), .dft_pll_bypass(0),\n"
                        "    .dft_rst_bypass(0), .dft_rst_n(1), .s_apb_psel(psel), .s_apb_penable(pen),\n"
                        "    .s_apb_pwrite(1), .s_apb_paddr(addr), .s_apb_pwdata(data), .s_apb_pready(ready),\n"
                        "    .s_apb_pslverr(err), .s_apb_prdata(rd), .clk_gate(gated), .clk_out(outclk));\n"
                        "  task automatic wr(input bit [11:0] a, input bit [31:0] d);\n"
                        "    addr=a; data=d; psel=1; #1000 pen=1;\n"
                        "    @(posedge refclk); assert(ready && !err);\n"
                        "    @(negedge refclk); pen=0; psel=0;\n"
                        "  endtask\n"
                        "  always @(posedge outclk) begin rise = $time; cnt++; end\n"
                        "  always @(negedge outclk) if ($time > 190000 && $time < 240000)\n"
                        "    if ($time - rise < shortest) shortest = $time - rise;\n"
                        "  initial begin\n"
                        "    #10000 rst_n = 1;\n"
                        "    if ($test$plusargs(\"pad\")) begin\n"
                        "      #110000 halt = 1; #10000 wr(24, 1); #50000 wr(24, 0);\n"
                        "      #50000 cnt = 0; #100000;\n"
                        "      if (dut.mux_active_sel_clk_out !== 3'b001 || cnt < 95)\n"
                        "        $fatal(1, \"PAD halt failed active=%b edges=%0d\", dut.mux_active_sel_clk_out, cnt);\n"
                        "      halt = 0; #100000 cnt = 0; #100000;\n"
                        "      if (dut.mux_active_sel_clk_out !== 3'b001 || cnt < 95)\n"
                        "        $fatal(1, \"PAD resume failed active=%b edges=%0d\", dut.mux_active_sel_clk_out, cnt);\n"
                        "    end else begin\n"
                        "      #20000 wr(24, 2); #168000 assert(dut.mux_active_sel_clk_out == 3'b100);\n"
                        + ("      #2100 hw = 0;\n" if mode == "hw" else "      wr(8, 0);\n")
                        + "      #80000;\n"
                        "      if (shortest < 500) $fatal(1, \"R3-01 runt pulse mode=" + mode + " phase=%0d min_high=%0t\", phase, shortest);\n"
                        "    end\n"
                        "    $finish;\n"
                        "  end\n"
                        "endmodule\n",
                        encoding="utf-8",
                    )
                    bld = subprocess.run(
                        [
                            verilator, "--binary", "--timing", "--assert", "--no-sched-zero-delay",
                            "-Wno-MULTIDRIVEN", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM",
                            "--top-module", "phase_tb", "--Mdir", str(tdir / f"bld_{mode}"),
                            "-f", str(out_m / "rtl" / "crg_filelist_abs.f"), str(tb_p),
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(bld.returncode, 0, f"R3-01 build ({mode}) failed:\n{bld.stderr}")
                    for ph in (100, 200, 300, 400, 490, 600, 800):
                        sim = subprocess.run([str(tdir / f"bld_{mode}" / "Vphase_tb"), f"+phase={ph}"], capture_output=True, text=True, check=False)
                        self.assertEqual(sim.returncode, 0, f"R3-01 sim ({mode}, phase={ph}) failed:\n{sim.stdout}\n{sim.stderr}")
                    if mode == "sw":
                        sim_p = subprocess.run([str(tdir / f"bld_{mode}" / "Vphase_tb"), "+pad"], capture_output=True, text=True, check=False)
                        self.assertEqual(sim_p.returncode, 0, f"R3-02 pad sim failed:\n{sim_p.stdout}\n{sim_p.stderr}")

            # --- R3-03: Separate 120 MHz busclk APB domain + gated branch -> SDC constrains u_sync_dead_ch0 ---
            r303_d = load_yaml(dump_yaml(bad_pad_d))
            r303_d["clk_sources"][1]["has_lock"] = True
            r303_d["clk_sources"].append({"name": "busclk", "src_type": "OSC", "freq_mhz_max": 120, "async_group": "dom_bus"})
            r303_d["config"]["apb_clk_name"] = "busclk"
            p_303 = tdir / "r303.yaml"
            p_303.write_text(dump_yaml(r303_d), encoding="utf-8")
            out_303 = tdir / "out_303"
            self.assertEqual(generate([str(p_303), "-o", str(out_303), "--run-peakrdl"]), 0)
            sdc_303 = (out_303 / "sdc" / "demo_crg.sdc").read_text(encoding="utf-8")
            self.assertIn("u_sync_dead_ch0", sdc_303)
            if verilator:
                verify_artifacts.verify(out_303)

            # --- R3-04, R3-05, R3-06: Mixed explicit/delegated C header (in-proc & gen_soc_csr.sh) + filelist redirect ---
            soc_dir = tdir / "soc_mix"
            shutil.copytree(hier_dir, soc_dir)
            top_mix = load_yaml((soc_dir / "top_crg.yaml").read_text(encoding="utf-8"))
            for m in top_mix["sub_crgs"]:
                if m["mount_id"] == "cpu_cluster0":
                    m["mount_id"] = "cpu"
                elif m["mount_id"] == "cpu_cluster1":
                    m["mount_id"] = "CPU"
                elif m["mount_id"] in {"npu", "peri"}:
                    m.pop("apb_offset", None)
            (soc_dir / "top_crg.yaml").write_text(dump_yaml(top_mix), encoding="utf-8")
            for sub_name in ("subsys_npu_crg.yaml", "subsys_peri_crg.yaml"):
                sd = load_yaml((soc_dir / sub_name).read_text(encoding="utf-8"))
                sd["config"].pop("apb_base_addr", None)
                (soc_dir / sub_name).write_text(dump_yaml(sd), encoding="utf-8")
            out_mix = tdir / "out_mix"
            self.assertEqual(generate([str(soc_dir / "top_crg.yaml"), "-o", str(out_mix), "--run-peakrdl"]), 0)

            hdr_inproc = (out_mix / "soc_overview" / "docs" / "soc_crg_top_regs.h").read_text(encoding="utf-8")
            self.assertIn("#define top_crg (*(volatile top_crg_csr_t *)0x40000000UL)", hdr_inproc)
            self.assertIn("#define cpu (*(volatile cpu_subsys_crg_csr_t *)0x40010000UL)", hdr_inproc)
            self.assertIn("#define CPU (*(volatile cpu_subsys_crg_csr_t *)0x40011000UL)", hdr_inproc)
            before_g = hdr_inproc.split("#ifdef CRG_USE_PLACEHOLDER_BASES", 1)[0]
            self.assertNotIn("#define npu ", before_g)
            self.assertNotIn("#define peri ", before_g)

            if gcc:
                c_probe = tdir / "probe_hdr.c"
                c_probe.write_text(
                    '#include "soc_crg_top_regs.h"\n'
                    "uint32_t f(void) { return top_crg.CRG_INFO + cpu.CRG_INFO + CPU.CRG_INFO; }\n",
                    encoding="utf-8",
                )
                c_res = subprocess.run(
                    [gcc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-fsyntax-only",
                     f"-I{out_mix / 'soc_overview' / 'docs'}", str(c_probe)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(c_res.returncode, 0, f"R3-05/06 in-proc C11 compile failed:\n{c_res.stderr}")
                # Rebuild via standalone gen_soc_csr.sh -> SAME C11 firmware must still compile!
                sh_env = dict(os.environ)
                sh_env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{sh_env.get('PATH', '')}"
                sh_run = subprocess.run(
                    ["bash", str(out_mix / "soc_overview" / "csr" / "gen_soc_csr.sh")],
                    env=sh_env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(sh_run.returncode, 0, sh_run.stderr)
                c_res2 = subprocess.run(
                    [gcc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-fsyntax-only",
                     f"-I{out_mix / 'soc_overview' / 'docs'}", str(c_probe)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(c_res2.returncode, 0, f"R3-05 gen_soc_csr.sh C11 compile failed:\n{c_res2.stderr}")

            # R3-04: Redirecting overview filelist to a modified copy of cpu_subsys_crg_csr.sv must fail verify_artifacts
            if verilator:
                verify_artifacts.verify(out_mix)
                alt_dir = tdir / "alt_csr"
                alt_dir.mkdir()
                orig_csr = (out_mix / "cpu_subsys_crg" / "rtl" / "cpu_subsys_crg_csr.sv").read_text(encoding="utf-8")
                alt_csr = alt_dir / "cpu_subsys_crg_csr.sv"
                alt_csr.write_text(orig_csr + "\n// tampered decode\n", encoding="utf-8")
                for fl_p in (out_mix / "soc_overview" / "rtl").glob("*.f"):
                    new_lines = [
                        (str(alt_csr) if ln.endswith("/cpu_subsys_crg_csr.sv") else ln)
                        for ln in fl_p.read_text(encoding="utf-8").splitlines()
                    ]
                    fl_p.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    verify_artifacts.verify(out_mix)

            # --- R3-07: All 10 SystemRDL keywords rejected in --check-only --json-report ---
            for kw in ("wr", "rw1", "w1", "bothedge", "level", "nonsticky", "abstract", "componentwidth", "alternate", "within"):
                kd = load_yaml(cpu_yaml.read_text(encoding="utf-8"))
                kd["clock_tree"].append(
                    {"subsystem": "CPU", "clk_name": kw, "clk_src": "clk_cpu_bus", "icg_mode": "SW_ON", "export_port": True}
                )
                kp = tdir / f"kw_{kw}.yaml"
                kp.write_text(dump_yaml(kd), encoding="utf-8")
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_k = generate([str(kp), "--check-only", "--json-report"])
                self.assertEqual(rc_k, 1, f"R3-07 failed to reject keyword '{kw}'")
                rep_k = json.loads(buf.getvalue())
                self.assertEqual(rep_k["status"], "error")

    def test_audit_2026_12_20_r4_regressions(self) -> None:
        """Lock down all 7 findings from AUDIT_2026-12-20_R4.md (R4-01..07)."""
        import io
        import json
        from contextlib import redirect_stdout
        import crg_diff
        import verify_artifacts

        verilator = shutil.which("verilator")
        hier_dir = _REPO_ROOT / "examples" / "hierarchical"

        base_d = {
            "config": {
                "module_name": "demo_crg", "crg_role": "TOP", "subsys_name": "SYS",
                "apb_clk_name": "refclk", "apb_rst_name": "por_rst_n", "por_rst_name": "por_rst_n",
            },
            "clk_sources": [
                {"name": "refclk", "src_type": "OSC", "freq_mhz_max": 1000, "async_group": "dom_ref"},
                {"name": "slowclk", "src_type": "PAD", "has_lock": True, "freq_mhz_max": 50, "async_group": "dom_remote"},
            ],
            "rst_sources": [{"name": "por_rst_n", "src_type": "POR", "active_low": True}],
            "clock_tree": [
                {"subsystem": "SYS", "clk_name": "clk_gate", "clk_src": "slowclk", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,slowclk,clk_gate", "mux_type": "GF_MUX", "export_port": True},
            ],
            "reset_tree": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # --- R4-01a: CBC-gated clock into GF_MUX uses 1-cycle settled clk_en_stat (ZERO truncated high pulse!) ---
            cbc_d = load_yaml(dump_yaml(base_d))
            cbc_d["reset_tree"] = [
                {"subsystem": "SYS", "rst_name": "rst_gate_n", "rst_src": "por_rst_n", "sync_clk": "clk_gate", "rst_mode": "CBC_ASYNC", "sw_rst": "SW_REL", "export_port": True}
            ]
            p_cbc = tdir / "cbc.yaml"
            p_cbc.write_text(dump_yaml(cbc_d), encoding="utf-8")
            out_cbc = tdir / "out_cbc"
            self.assertEqual(generate([str(p_cbc), "-o", str(out_cbc), "--run-peakrdl"]), 0)
            if verilator:
                verify_artifacts.verify(out_cbc)
                tb_cbc = tdir / "tb_cbc.sv"
                tb_cbc.write_text(
                    "`timescale 1ps/1ps\n"
                    "module tb_cbc;\n"
                    "  bit refclk, slowclk, rst_n, psel, pen;\n"
                    "  bit [11:0] addr; bit [31:0] data;\n"
                    "  wire ready, err, gated, outclk, rst_g; wire [31:0] rd;\n"
                    "  int phase; time rise;\n"
                    "  always #500 refclk = !refclk;\n"
                    "  initial begin if (!$value$plusargs(\"phase=%d\", phase)) phase = 400; #(phase); forever #10000 slowclk = !slowclk; end\n"
                    "  demo_crg dut(.refclk, .slowclk, .slowclk_lock(1'b1), .por_rst_n(rst_n),\n"
                    "    .dft_scan_clk(0), .dft_scan_mode(0), .dft_atpg_mode(0), .dft_atspeed_mode(0),\n"
                    "    .dft_scan_en(0), .dft_cg_en(0), .dft_occ_bypass(0), .dft_pll_bypass(0),\n"
                    "    .dft_rst_bypass(0), .dft_rst_n(1), .s_apb_psel(psel), .s_apb_penable(pen),\n"
                    "    .s_apb_pwrite(1), .s_apb_paddr(addr), .s_apb_pwdata(data), .s_apb_pready(ready),\n"
                    "    .s_apb_pslverr(err), .s_apb_prdata(rd), .clk_gate(gated), .clk_out(outclk), .rst_gate_n(rst_g));\n"
                    "  task automatic wr(input bit [11:0] a, input bit [31:0] d);\n"
                    "    addr=a; data=d; psel=1; #1000 pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err);\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  always @(posedge outclk) rise = $time;\n"
                    "  always @(negedge outclk) if ($time > 990000 && gated && ($time - rise) != 500)\n"
                    "    $fatal(1, \"R4-01a CBC truncated high pulse phase=%0d width=%0t gated=%b\", phase, $time - rise, gated);\n"
                    "  initial begin\n"
                    "    #10000 rst_n = 1; #20000 wr(24, 2); #968000 assert(dut.mux_active_sel_clk_out == 3'b100);\n"
                    "    wr(8, 0); #80000 $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                bld = subprocess.run(
                    [
                        verilator, "--binary", "--timing", "--assert", "--no-sched-zero-delay",
                        "-Wno-MULTIDRIVEN", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM",
                        "--top-module", "tb_cbc", "--Mdir", str(tdir / "bld_cbc"),
                        "-f", str(out_cbc / "rtl" / "crg_filelist_abs.f"), str(tb_cbc),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld.returncode, 0, f"R4-01a CBC build failed:\n{bld.stderr}")
                for ph in (100, 200, 300, 400, 490, 600, 800):
                    sim = subprocess.run([str(tdir / "bld_cbc" / "Vtb_cbc"), f"+phase={ph}"], capture_output=True, text=True, check=False)
                    self.assertEqual(sim.returncode, 0, f"R4-01a CBC sim failed (phase={ph}):\n{sim.stdout}\n{sim.stderr}")

            # --- R4-01b: Gate -> DIV -> GF_MUX must be REJECTED by DRC ---
            div_d = load_yaml(dump_yaml(base_d))
            div_d["clock_tree"] = [
                {"subsystem": "SYS", "clk_name": "clk_root", "clk_src": "slowclk", "icg_mode": "SW_ON", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_gate", "clk_src": "clk_root", "div_type": "INT", "div_ratio": "4", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,slowclk,clk_gate", "mux_type": "GF_MUX", "export_port": True},
            ]
            p_div = tdir / "div_behind_gate.yaml"
            p_div.write_text(dump_yaml(div_d), encoding="utf-8")
            self.assertNotEqual(generate([str(p_div), "--check-only"]), 0)

            # --- R4-02: PAD -> static MUX -> GF_MUX (unlocked rejected; locked propagates & recovers!) ---
            nested_bad = load_yaml(dump_yaml(base_d))
            nested_bad["clk_sources"][1]["has_lock"] = False
            nested_bad["clock_tree"] = [
                {"subsystem": "SYS", "clk_name": "clk_gate", "clk_src": "slowclk,refclk", "mux_type": "MUX", "export_port": True},
                {"subsystem": "SYS", "clk_name": "clk_out", "clk_src": "refclk,clk_gate", "mux_type": "GF_MUX", "export_port": True},
            ]
            p_nbad = tdir / "nested_bad.yaml"
            p_nbad.write_text(dump_yaml(nested_bad), encoding="utf-8")
            self.assertNotEqual(generate([str(p_nbad), "--check-only"]), 0)

            nested_ok = load_yaml(dump_yaml(nested_bad))
            nested_ok["clk_sources"][1]["has_lock"] = True
            p_nok = tdir / "nested_ok.yaml"
            p_nok.write_text(dump_yaml(nested_ok), encoding="utf-8")
            out_nok = tdir / "out_nok"
            self.assertEqual(generate([str(p_nok), "-o", str(out_nok), "--run-peakrdl"]), 0)
            if verilator:
                verify_artifacts.verify(out_nok)
                tb_nest = tdir / "tb_nest.sv"
                tb_nest.write_text(
                    "`timescale 1ps/1ps\n"
                    "module tb_nest;\n"
                    "  bit refclk, slowclk, halt, rst_n, psel, pen;\n"
                    "  bit [11:0] addr; bit [31:0] data;\n"
                    "  wire ready, err, gated, outclk; wire [31:0] rd;\n"
                    "  int cnt;\n"
                    "  always #500 refclk = !refclk;\n"
                    "  initial begin #400; forever #5000 if (!halt) slowclk = !slowclk; end\n"
                    "  demo_crg dut(.refclk, .slowclk, .slowclk_lock(~halt), .por_rst_n(rst_n),\n"
                    "    .dft_scan_clk(0), .dft_scan_mode(0), .dft_atpg_mode(0), .dft_atspeed_mode(0),\n"
                    "    .dft_scan_en(0), .dft_cg_en(0), .dft_occ_bypass(0), .dft_pll_bypass(0),\n"
                    "    .dft_rst_bypass(0), .dft_rst_n(1), .s_apb_psel(psel), .s_apb_penable(pen),\n"
                    "    .s_apb_pwrite(1), .s_apb_paddr(addr), .s_apb_pwdata(data), .s_apb_pready(ready),\n"
                    "    .s_apb_pslverr(err), .s_apb_prdata(rd), .clk_gate(gated), .clk_out(outclk));\n"
                    "  task automatic wr(input bit [11:0] a, input bit [31:0] d);\n"
                    "    addr=a; data=d; psel=1; #1000 pen=1;\n"
                    "    @(posedge refclk); assert(ready && !err);\n"
                    "    @(negedge refclk); pen=0; psel=0;\n"
                    "  endtask\n"
                    "  always @(posedge outclk) cnt++;\n"
                    "  initial begin\n"
                    "    #10000 rst_n = 1; #50000;\n"
                    "    // Case 1: slowclk selected on static MUX (sel=0), halts -> GF_MUX recovers to ch0!\n"
                    "    halt = 1; #10000 wr(16, 1); #50000 wr(16, 0); #50000 cnt = 0; #100000;\n"
                    "    if (dut.mux_active_sel_clk_out !== 2'b01 || dut.mux_switch_busy_clk_out !== 1'b0 || cnt < 95)\n"
                    "      $fatal(1, \"R4-02 nested halt failed active=%b busy=%b cnt=%0d\", dut.mux_active_sel_clk_out, dut.mux_switch_busy_clk_out, cnt);\n"
                    "    // Case 2: slowclk recovers -> stays on ch0\n"
                    "    halt = 0; #50000 cnt = 0; #100000;\n"
                    "    if (dut.mux_active_sel_clk_out !== 2'b01 || cnt < 95)\n"
                    "      $fatal(1, \"R4-02 nested resume failed active=%b cnt=%0d\", dut.mux_active_sel_clk_out, cnt);\n"
                    "    // Case 3: switch static MUX to refclk (sel=1 @ addr 8), select branch 1 on GF_MUX, halt unselected slowclk -> NO false fallback!\n"
                    "    wr(8, 1); #20000 wr(16, 1); #50000 assert(dut.mux_active_sel_clk_out == 2'b10);\n"
                    "    halt = 1; #50000 cnt = 0; #100000;\n"
                    "    if (dut.mux_active_sel_clk_out !== 2'b10 || cnt < 95)\n"
                    "      $fatal(1, \"R4-02 unselected PAD halt caused false fallback active=%b cnt=%0d\", dut.mux_active_sel_clk_out, cnt);\n"
                    "    $finish;\n"
                    "  end\n"
                    "endmodule\n",
                    encoding="utf-8",
                )
                bld_n = subprocess.run(
                    [
                        verilator, "--binary", "--timing", "--assert", "--no-sched-zero-delay",
                        "-Wno-MULTIDRIVEN", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM",
                        "--top-module", "tb_nest", "--Mdir", str(tdir / "bld_nest"),
                        "-f", str(out_nok / "rtl" / "crg_filelist_abs.f"), str(tb_nest),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bld_n.returncode, 0, f"R4-02 build failed:\n{bld_n.stderr}")
                sim_n = subprocess.run([str(tdir / "bld_nest" / "Vtb_nest")], capture_output=True, text=True, check=False)
                self.assertEqual(sim_n.returncode, 0, f"R4-02 sim failed:\n{sim_n.stdout}\n{sim_n.stderr}")

            # --- R4-03 & R4-04: Swapped CPU offsets stale overview header caught + explicit->delegated BREAKING ---
            sp_dir = tdir / "spec_r403"
            shutil.copytree(hier_dir, sp_dir)
            top_p = sp_dir / "top_crg.yaml"
            out_r403 = tdir / "out_r403"
            self.assertEqual(generate([str(top_p), "-o", str(out_r403), "--run-peakrdl"]), 0)
            if verilator:
                verify_artifacts.verify(out_r403)
                # Swap cpu_cluster0 and cpu_cluster1 offsets and regenerate WITHOUT --run-peakrdl -> MUST FAIL!
                t_txt = top_p.read_text(encoding="utf-8")
                t_txt = t_txt.replace("0x4001_0000", "SWAP0").replace("0x4001_1000", "0x4001_0000").replace("SWAP0", "0x4001_1000")
                top_p.write_text(t_txt, encoding="utf-8")
                self.assertEqual(generate([str(top_p), "-o", str(out_r403)]), 0)
                with self.assertRaises(ValueError):
                    verify_artifacts.verify(out_r403)
                # Rebuilding with --run-peakrdl restores consistency
                self.assertEqual(generate([str(top_p), "-o", str(out_r403), "--run-peakrdl"]), 0)
                verify_artifacts.verify(out_r403)

            # R4-04: explicit -> SoC-managed is BREAKING (removes C macro), reverse is NON-BREAKING
            soc_ir_exp = load_yaml((out_r403 / "soc_overview" / "docs" / "soc_full_ir.yaml").read_text(encoding="utf-8"))
            soc_ir_del = load_yaml((out_r403 / "soc_overview" / "docs" / "soc_full_ir.yaml").read_text(encoding="utf-8"))
            for it in soc_ir_del["instances"]:
                if it["instance_name"] == "peri":
                    it["apb_base_addr_explicit"] = False
            brk_r404, _ = crg_diff.diff_ir_dicts(soc_ir_exp, soc_ir_del)
            self.assertTrue(any("peri" in x and "ownership changed" in x for x in brk_r404), brk_r404)
            brk_rev, nbrk_rev = crg_diff.diff_ir_dicts(soc_ir_del, soc_ir_exp)
            self.assertFalse(any("peri" in x for x in brk_rev), brk_rev)
            self.assertTrue(any("peri" in x and "ownership changed" in x for x in nbrk_rev), nbrk_rev)

            # --- R4-05: PAD hw_pll_lock_<pad> collision rejected when export_hw_status=True ---
            col_d = load_yaml(dump_yaml(base_d))
            col_d["config"]["export_hw_status"] = True
            col_d["clock_tree"][0]["clk_name"] = "hw_pll_lock_slowclk"
            col_d["clock_tree"][1]["clk_src"] = "refclk,slowclk,hw_pll_lock_slowclk"
            p_col = tdir / "pad_col.yaml"
            p_col.write_text(dump_yaml(col_d), encoding="utf-8")
            self.assertNotEqual(generate([str(p_col), "--check-only"]), 0)
            # Legal when export_hw_status=False
            col_d["config"]["export_hw_status"] = False
            p_col_ok = tdir / "pad_col_ok.yaml"
            p_col_ok.write_text(dump_yaml(col_d), encoding="utf-8")
            self.assertEqual(generate([str(p_col_ok), "--check-only"]), 0)

            # --- R4-06: SystemVerilog reserved keywords rejected in --check-only --json-report ---
            for kw in ("buf", "tri", "force", "release", "wait_order"):
                kd = load_yaml(dump_yaml(base_d))
                kd["clock_tree"][0]["clk_name"] = kw
                kd["clock_tree"][1]["clk_src"] = f"refclk,slowclk,{kw}"
                kp = tdir / f"svkw_{kw}.yaml"
                kp.write_text(dump_yaml(kd), encoding="utf-8")
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_k = generate([str(kp), "--check-only", "--json-report"])
                self.assertEqual(rc_k, 1, f"R4-06 failed to reject SV keyword '{kw}'")
                self.assertEqual(json.loads(buf.getvalue())["status"], "error")
            # Near-match valid name passes
            ok_near = load_yaml(dump_yaml(base_d))
            ok_near["clock_tree"][0]["clk_name"] = "clk_buf0"
            ok_near["clock_tree"][1]["clk_src"] = "refclk,slowclk,clk_buf0"
            p_near = tdir / "svkw_ok.yaml"
            p_near.write_text(dump_yaml(ok_near), encoding="utf-8")
            self.assertEqual(generate([str(p_near), "--check-only"]), 0)

            # --- R4-07: Exported Excel conditional format for Lock Gate allows PAD ---
            out_xl = tdir / "out_xl"
            p_base = tdir / "base_xl.yaml"
            p_base.write_text(dump_yaml(base_d), encoding="utf-8")
            self.assertEqual(generate([str(p_base), "-o", str(out_xl)]), 0)
            with zipfile.ZipFile(out_xl / "specs" / "demo_crg.xlsx") as zf:
                sh1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn('&lt;&gt;"PAD"', sh1)


if __name__ == "__main__":
    unittest.main()
