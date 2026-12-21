"""Cross-check a generated CRG release using only its files and an RTL elaborator."""
import argparse
from bisect import bisect_left
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from .crg_tool.gen_rdl import compute_csr_manifest, compute_soc_csr_manifest
    from .crg_tool.yaml_io import load_yaml
else:
    from crg_tool.gen_rdl import compute_csr_manifest, compute_soc_csr_manifest
    from crg_tool.yaml_io import load_yaml


def check(ok, message):
    if not ok:
        raise ValueError(message)


def compare(path, expected, actual):
    for key in sorted(expected.keys() | actual.keys()):
        check(expected.get(key) == actual.get(key),
              f"{path}: {key}: expected {expected.get(key)}, got {actual.get(key)}")


def check_registers(block, name, ir, doc):
    registers = {}
    rdl = {}
    markdown = {}
    for reg in ir["registers"]:
        fields = {}
        reset = 0
        for f in reg["fields"]:
            hi, lo = map(int, re.findall(r'\d+', f["bits"]))
            fields[f["name"]] = [hi, lo, f["reset_val"]]
            reset |= f["reset_val"] << lo
        key = reg["name"]
        offset = int(reg["offset"], 0)
        atomic = reg["has_set_clr"]
        check(reset == int(reg["reset_value"], 0), f"{name}: {key} reset mismatch")
        check(reg["byte_span"] == (12 if atomic else 4), f"{key}: register span")
        check(key not in registers, f"{key}: duplicate register")
        registers[key] = dict(offset=offset, reset=reset, atomic=atomic, fields=fields)
        rdl[key] = (offset, fields)
        if atomic:
            for suffix, delta in (("_SET", 4), ("_CLR", 8)):
                rdl[key+suffix] = (offset+delta, {k: [h, l, 0] for k, (h, l, _) in fields.items()})
        markdown[key] = (offset, atomic, reset, {k: v[:2] for k, v in fields.items()})

    path = block/"csr"/f"{name}_csr.rdl"
    actual = {}
    for body, key, offset in re.findall(r'\breg\s*\{(.*?)\}\s*(\w+)\s*@\s*(0x\w+);', path.read_text(), re.S):
        fields = {}
        for spec, field, hi, lo in re.findall(r'field\s*\{(.*?)\}\s*(\w+)\[(\d+):(\d+)\];', body, re.S):
            m = re.search(r"\breset\s*=\s*(?:(\d+)'([dhb])([0-9a-fA-F_]+)|(0x[0-9a-fA-F_]+|\d+));", spec)
            if m and m[2]:
                val = int(m[3].replace("_", ""), dict(h=16, d=10, b=2)[m[2]])
            elif m and m[4]:
                val = int(m[4].replace("_", ""), 0)
            else:
                val = 0
            check(field not in fields, f"{path}: duplicate {key}.{field}")
            fields[field] = [int(hi), int(lo), val]
        check(key not in actual, f"{path}: duplicate {key}")
        actual[key] = (int(offset, 0), fields)
    compare(path, rdl, actual)
    actual = {}
    for line in doc.splitlines():
        if not line.startswith("| `0x"):
            continue
        cells = [s.strip(" `") for s in line.split("|")]
        if len(cells) != 7 or not cells[4].startswith("0x"):
            continue
        fields = {f: [int(h), int(l)] for h, l, f in re.findall(r'\[(\d+):(\d+)\]` (\w+)', line)}
        atomic = "SET/CLR" in cells[3]
        check(atomic == ("`+4` / `+8`" in line), f"{name}: atomic offsets: {line}")
        actual[cells[2]] = (int(cells[1].split("`")[0], 0), atomic, int(cells[4], 0), fields)
    compare(name+"_spec.md", markdown, actual)
    path = block/"diagram"/f"{name}_clock_tree.html"
    meta = re.search(r'^const META = (.*);$', path.read_text(), re.M)
    check(meta, f"{path}: missing META")
    compare(path, registers, json.loads(meta[1]).get("$csr", {}))


def filelists(block, stem):
    lists = []
    for suffix in ("", "_abs"):
        path = block/"rtl"/(stem+suffix+".f")
        files = []
        for num, line in enumerate(path.read_text().splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            target = (path.parent / line.removeprefix("+incdir+")).resolve()
            check(target.exists(), f"{path}:{num}: missing {target}")
            if not line.startswith("+incdir+"):
                check(target.is_file() and target.suffix == ".sv" and not
                      re.search(r'(^tb_|_sva\.sv|_tb\.sv)', target.name) and
                      not {"dv","tb"}.intersection(target.parts), f"{path}:{num}: non-RTL {target}")
            files.append(target)
        lists.append(files)
    check(lists[0] and lists[0]==lists[1], f"{block}: inconsistent filelists")
    return lists[0]


def hierarchy(tree, name):
    modules = {m["addr"]: m for m in tree["modulesp"]}
    paths = set()
    ranges = {t["addr"]: t.get("range", "") for table in tree["miscsp"]
              if table["type"] == "TYPETABLE" for t in table["typesp"]}

    def visit(node, prefix):
        for item in node.get("stmtsp", node.get("itemsp", [])):
            tag = item["type"]
            local = item.get("name", "")
            path = prefix + local
            if tag == "GENBLOCK":
                if any(n.get("name","").startswith(local+"[") for n in item.get("itemsp", [])):
                    visit(item, prefix)
                else:
                    visit(item, path+"/" if local else prefix)
            elif tag == "CELL":
                paths.add(path)
                visit(modules[item["modp"]], path+"/")
            elif tag == "VAR":
                paths.add(path)
                bits = ranges.get(item.get("dtypep"), "")
                if re.fullmatch(r"\d+:\d+", bits):
                    lo, hi = sorted(map(int, bits.split(":")))
                    paths.update(f"{path}[{i}]" for i in range(lo, hi+1))
    visit(next(m for m in modules.values() if m.get("name")==name), "")
    return paths


def block_paths(block, ir):
    mod = ir["config"]["module_name"]
    fl_entries = filelists(block, "crg_filelist")
    doc = (block/"docs"/f"{mod}_spec.md").read_text()
    check_registers(block, mod, ir, doc)
    fl_paths = [Path(p) for p in fl_entries if Path(p).is_file()]
    csr_sv_hits = [p for p in fl_paths if p.name == f"{mod}_csr.sv"]
    csr_pkg_hits = [p for p in fl_paths if p.name == f"{mod}_csr_pkg.sv"]
    if csr_sv_hits or (block/"rtl"/f"{mod}_csr.sv").is_file():
        check(len(csr_sv_hits) == 1 and csr_sv_hits[0].is_file(), f"{block}: missing {mod}_csr.sv in crg_filelist_abs.f")
        check(len(csr_pkg_hits) == 1 and csr_pkg_hits[0].is_file(), f"{block}: missing {mod}_csr_pkg.sv in crg_filelist_abs.f")
        csr_sv = csr_sv_hits[0]
        csr_pkg = csr_pkg_hits[0]
        manifest_p = csr_sv.with_name(f"{mod}_csr.manifest.json")
        check(
            manifest_p.is_file(),
            f"{csr_sv}: missing {manifest_p.name} (stale or untracked CSR RTL; re-run with --run-peakrdl or gen_csr.sh)",
        )
        actual_m = json.loads(manifest_p.read_text(encoding="utf-8"))
        expected_m = compute_csr_manifest(
            (block/"csr"/f"{mod}_csr.rdl").read_text(encoding="utf-8"),
            cpuif=str(ir["config"].get("csr_cpuif", "apb3-flat")),
            apb_addr_width=int(ir["config"].get("apb_addr_width", 12)),
            csr_sv_bytes=csr_sv.read_bytes(),
            csr_pkg_bytes=csr_pkg.read_bytes(),
        )
        check(
            actual_m.get("manifest_sha256") == expected_m["manifest_sha256"],
            f"{csr_sv}: stale or mismatched CSR RTL (manifest mismatch against {mod}_csr.rdl / RTL bytes / csr_cpuif)",
        )
    ports = {p["name"]: (p["direction"][:2].upper(), p["width"]) for p in ir["top_ports"]}
    sv = (block/"rtl"/f"{mod}.sv").read_text().split(");", 1)[0]
    compare(mod+".sv", ports, {n: (d[:2].upper(), int(w or 0)+1) for d,w,n in
                              re.findall(r'\b(input|output)\s+logic\s+(?:\[\s*(\d+):0\]\s+)?(\w+)', sv)})
    compare(mod+"_spec.md", ports, {n: (d[:2], int(w)) for n,d,w in
                                   re.findall(r'^\| `(\w+)` \| (IN|OUT) \| (\d+) \|', doc, re.M)})
    sva = block/"dv"/f"{mod}_sva.sv"
    check(re.search(rf'\bbind\s+{mod}\s+{mod}_sva\b', sva.read_text()), f"{sva}: missing bind")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/"netlist.json"
        cfg = Path(tmp)/"csr.vlt"
        cfg.write_text('`verilator_config\nlint_off -rule MULTIDRIVEN -file "*_csr.sv"\n'
                       'lint_off -rule UNUSEDSIGNAL -file "*_csr.sv"\n'
                       'lint_off -rule UNUSEDPARAM -file "*_csr_pkg.sv"\n')
        args = ["verilator","--json-only","--json-only-output",str(path),"--Mdir",tmp,
                "--top-module",mod,"--timing","--assert","-Wall","-DCRG_SVA_AUTO_BIND",
                str(cfg),"-f",str(block/"rtl/crg_filelist_abs.f"),str(sva)]
        for command in (["verilator", "--lint-only", *args[4:]], args):
            run = subprocess.run(command, capture_output=True, text=True)
            check(not run.returncode, run.stderr[:1600])
        paths = hierarchy(json.loads(path.read_text()), mod)
        check(f"u_{mod}_sva" in paths, f"{sva}: inactive bind")
        file_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in fl_paths}
        return paths, file_hashes


_TECH_ONLY_PRESERVE = frozenset({
    "*u_icg_cell*", "*u_clk_buf*", "*u_clk_inv*", "*u_clk_and2*", "*u_clk_or2*",
    "*u_mux_cell*", "*u_dft_rst_mux*", "*u_rst_and*", "*u_rst_or*",
    "*u_occ_macro*", "*u_sync_cell*", "*u_sync_*/gen_extra_asic/*", "*u_rst_sync_ff*",
})
_CONDITIONAL_BEH_PRESERVE = frozenset({
    "*sync_pipe_q_reg*", "*sync_pre_q_reg*",
    "*sync_ff0_q_reg*", "*sync_s0_q_reg*", "*rst_sync_out_q_reg*",
})


# A get_cells list can contain mutually exclusive mapping conventions.
# Require a hit for each lookup, not each spelling of a tech-specific cell.
LOOKUP = re.compile(r'(?:get_(?:pins|cells|nets)\s+(?:-\w+\s+)*|create_static -name |-(?:des_qual|from_obj) )'
                    r'(\[list (?:\\.|[^\]\\])*\]|\[_crg_p \$\w+ "[^"]+"\]|"[^"]+"|\{[^}]+\}|[\w/*?.]+)')
def check_scripts(block, paths, scopes=None):
    checked = 0
    cache = {}
    ordered = sorted(paths)

    def hit(value):
        value = value.replace("\\", "").removesuffix("[*]").replace(".", "/")
        m_hp = re.match(r'^(?:\[_crg_hp\s+(\w+)\]|\$\{_cdc_hp_(\w+)\})(.*)$', value)
        if m_hp:
            cid = m_hp[1] or m_hp[2]
            value = ((scopes[cid] + "/") if (scopes and cid in scopes) else "") + m_hp[3]
        value = re.sub(r'\$\{(?:_hier|_hp|hier|_jg_hp)\}', '', value).strip("/")
        value = re.sub(r'_reg(?=\*|$)', '', value)
        if value in cache:
            return cache[value]
        if "*" in value or "?" in value:
            rx = re.compile(re.escape(value).replace(r'\*','.*').replace(r'\?','.'))
            prefix = re.split(r"[?*]", value, 1)[0]
            start = bisect_left(ordered, prefix)
            end = bisect_left(ordered, prefix+"\uffff")
            ok = any(rx.fullmatch(ordered[i]) for i in range(start, end))
        else:
            ok = value in paths
        cache[value] = ok
        return ok

    sdc = list((block/"sdc").glob("*.sdc"))
    check(any(not p.name.endswith("_vc_cdc.sdc") for p in sdc), f"{block}: missing timing view")
    scripts = list((block/"constraints").glob("*.tcl"))
    for suffix in ("dont_touch", "dft_nonscan", "dft_crg_case", "vc_spyglass", "jaspergold_cdc"):
        check(any(p.name.endswith("_"+suffix+".tcl") for p in scripts), f"{block}: missing {suffix}")
    cts_scripts = [p for p in scripts if "_cts_" in p.name and p.suffix == ".tcl"]
    check(bool(cts_scripts), f"{block}: missing standalone CTS script (*_cts_*.tcl)")
    has_multi_sync_grp = any("u_sync_grp_" in p and "gen_ch[1]" in p for p in paths)
    for cts_p in cts_scripts:
        cts_txt = cts_p.read_text(encoding="utf-8")
        check(
            "proc _crg_create_sync_skew_group" in cts_txt and "_crg_cts_ignore_clk_pins" in cts_txt,
            f"{cts_p}: empty or incomplete CTS script",
        )
        if has_multi_sync_grp:
            check(
                bool(re.search(r"(?m)^_crg_create_sync_skew_group\s+", cts_txt)),
                f"{cts_p}: missing _crg_create_sync_skew_group call for multi-channel SYNC_DIV group",
            )
    for path in sorted(sdc+scripts):
        prefix = ""
        anchors = False
        jg = ""
        for num, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            scope = re.search(r'set _hp (?:\[_crg_hp (\w+)\]|\$_cdc_hp_(\w+))', line)
            if scope and scopes:
                prefix = scopes[scope[1] or scope[2]] + "/"
            if line.startswith("foreach inst_rel [list"):
                anchors = True
            if line.startswith("] {"):
                anchors = False
            if line.startswith("set _jg_hp {"):
                jg = line.split("{")[1].split("}")[0].replace(".", "/")
            extra = []
            if anchors:
                extra.extend(prefix+x for x in re.findall(r'"([^"]+)"',line))
            if line.startswith(("_crg_mark_nonscan_", "_crg_keep_hierarchy ", "_crg_cts_ignore_clk_pins ")):
                extra.extend(prefix+x for x in re.findall(r'"\$\{_hp\}([^"$]+)"',line))
                extra.extend(re.findall(r'"([^"$]+)"',line))
            if line.startswith("_crg_create_sync_skew_group "):
                extra.extend(prefix+x for x in re.findall(r'"\$\{_hp\}([^"$]+)"',line))
            if line.startswith("_crg_apply_preserve "):
                for raw_pat in re.findall(r'"\$\{_hp\}([^"$]+)"', line) + re.findall(r'"([^"$]+)"', line):
                    if raw_pat in _TECH_ONLY_PRESERVE:
                        continue
                    if raw_pat in _CONDITIONAL_BEH_PRESERVE:
                        if hit(prefix + raw_pat):
                            checked += 1
                        continue
                    extra.append(prefix + raw_pat)
            for value in re.findall(r'"\$\{_jg_hp\}([^"]+)"',line):
                extra.append((jg+"/" if jg else "")+value)
            for cid,value in re.findall(r'"\$_jg_prefix\((\w+)\)([^"]+)"',line):
                extra.append((scopes[cid]+"/" if scopes else "")+value)
            for value in extra:
                checked += 1
                check(hit(value), f"{path}:{num}: unresolved {value}")
            for match in LOOKUP.finditer(line):
                arg = match[1]
                values = re.findall(r'"([^"]+)"', arg) or arg.strip("{}").split()
                if any(re.search(r'\$(?!\{(?:_hier|_hp|hier|_jg_hp|_cdc_hp_\w+)\})', v) for v in values):
                    continue
                checked += 1
                check(any(hit((prefix if "${_hp}" in v else "")+v) for v in values),
                      f"{path}:{num}: unresolved {arg[:180]}")
    return checked


def verify(root):
    root = Path(root).resolve()
    paths = {}
    block_files = {}
    block_cpuif = {}
    count = 0
    for file in sorted(root.rglob("*_ir.yaml")):
        if file.parent.name != "docs":
            continue
        ir = load_yaml(file.read_text())
        if ir.get("ir_kind") != "crg_block_ir":
            continue
        block = file.parent.parent
        items, file_hashes = block_paths(block, ir)

        mod_name = ir["config"]["module_name"]
        paths[mod_name] = items
        block_files[mod_name] = file_hashes
        block_cpuif[mod_name] = str(ir["config"].get("csr_cpuif", "apb3-flat"))
        count += check_scripts(block, items | {ir["config"]["hier_instance"]+"/"+p for p in items})
    check(paths, f"{root}: no block IR")
    for file in root.glob("*_overview/docs/*_ir.yaml"):
        block = file.parent.parent
        ir = load_yaml(file.read_text())
        ov_stem = file.name.removesuffix("_ir.yaml") + "_crg_filelist"
        ov_entries = filelists(block, ov_stem)
        ov_by_name = {Path(p).name: Path(p) for p in ov_entries if Path(p).is_file()}
        req_mods = sorted({i["rtl_module"] for i in ir["instances"]})
        for rm in req_mods:
            for req_f in (f"{rm}.sv", f"{rm}_clk_tree.sv", f"{rm}_rst_tree.sv", f"{rm}_csr_pkg.sv", f"{rm}_csr.sv"):
                check(req_f in ov_by_name, f"{block}/rtl/{ov_stem}.f: missing required module file '{req_f}'")
            for fname, exp_sha in block_files.get(rm, {}).items():
                check(fname in ov_by_name, f"{block}/rtl/{ov_stem}.f: missing verified block file '{fname}' for '{rm}'")
                act_sha = hashlib.sha256(ov_by_name[fname].read_bytes()).hexdigest()
                check(
                    act_sha == exp_sha,
                    f"{block}/rtl/{ov_stem}_abs.f: '{fname}' content mismatch against verified block '{rm}'",
                )
        # Elaborate minimal top wrapper using ONLY the overview filelist to prove closure & compile order
        with tempfile.TemporaryDirectory() as tmp_ov:
            wrap_p = Path(tmp_ov) / "soc_wrap_chk.sv"
            wrap_lines = ["module soc_wrap_chk;"]
            for rm in req_mods:
                wrap_lines.append(f"  {rm} u_chk_{rm} ();")
            wrap_lines.append("endmodule")
            wrap_p.write_text("\n".join(wrap_lines) + "\n", encoding="utf-8")
            cfg_ov = Path(tmp_ov) / "ov.vlt"
            cfg_ov.write_text(
                '`verilator_config\nlint_off -rule MULTIDRIVEN -file "*_csr.sv"\n'
                'lint_off -rule UNUSEDSIGNAL -file "*_csr.sv"\n'
                'lint_off -rule UNUSEDPARAM -file "*_csr_pkg.sv"\n'
                'lint_off -rule PINMISSING -file "*soc_wrap_chk.sv"\n'
            )
            ov_run = subprocess.run(
                [
                    "verilator", "--lint-only", "-Wall", "--top-module", "soc_wrap_chk",
                    str(cfg_ov), "-f", str(block / "rtl" / f"{ov_stem}_abs.f"), str(wrap_p),
                ],
                capture_output=True, text=True, check=False,
            )
            check(not ov_run.returncode, f"{block}/rtl/{ov_stem}_abs.f elaboration failed:\n{ov_run.stderr[:1600]}")
        for inst in ir["instances"]:
            ic = str(inst.get("csr_cpuif", "apb3-flat"))
            mc = block_cpuif.get(inst["rtl_module"], "apb3-flat")
            check(ic == mc, f"{file}: instance '{inst['instance_name']}' csr_cpuif={ic} != module '{inst['rtl_module']}' ({mc})")
        # R4-03: If full-chip optional CSR deliverables (regs.h / ral_pkg.sv / .xml) exist in overview/docs,
        # verify their manifest against current top RDL, included block RDLs, instance bases/ownership, and file bytes.
        top_rdls = sorted((block / "csr").glob("*_crg_top.rdl"))
        if top_rdls:
            top_rdl_p = top_rdls[0]
            top_name = top_rdl_p.stem
            ov_docs = block / "docs"
            hdr_p = ov_docs / f"{top_name}_regs.h"
            ral_p = ov_docs / f"{top_name}_ral_pkg.sv"
            xml_p = ov_docs / f"{top_name}.xml"
            if hdr_p.is_file() or ral_p.is_file() or xml_p.is_file():
                ov_man_p = ov_docs / f"{top_name}.manifest.json"
                check(
                    ov_man_p.is_file(),
                    f"{ov_docs}: missing {ov_man_p.name} for existing {top_name} CSR deliverables (re-run with --run-peakrdl or gen_soc_csr.sh)",
                )
                check(hdr_p.is_file() and ral_p.is_file(), f"{ov_docs}: incomplete {top_name} CSR deliverables")
                inc_by_mod: dict[str, Path] = {}
                top_rdl_txt = top_rdl_p.read_text(encoding="utf-8")
                for ln_inc in top_rdl_txt.splitlines():
                    m_inc = re.match(r'^\s*`include\s+"([^"]+)"', ln_inc)
                    if m_inc:
                        cand_p = (top_rdl_p.parent / m_inc.group(1)).resolve()
                        if cand_p.name.endswith("_csr.rdl"):
                            inc_by_mod[cand_p.name.removesuffix("_csr.rdl")] = cand_p
                inc_rdls = {}
                for rm in req_mods:
                    inc_p = inc_by_mod.get(rm, (block.parent / rm / "csr" / f"{rm}_csr.rdl").resolve())
                    if inc_p.is_file():
                        inc_rdls[rm] = inc_p.read_text(encoding="utf-8")
                act_ov_m = json.loads(ov_man_p.read_text(encoding="utf-8"))
                exp_ov_m = compute_soc_csr_manifest(
                    top_rdl_txt,
                    included_rdls=inc_rdls,
                    instances=ir["instances"],
                    regs_h_bytes=hdr_p.read_bytes(),
                    ral_sv_bytes=ral_p.read_bytes(),
                )
                check(
                    act_ov_m.get("manifest_sha256") == exp_ov_m["manifest_sha256"],
                    f"{hdr_p}: stale or mismatched full-chip CSR deliverables (re-run with --run-peakrdl or gen_soc_csr.sh)",
                )
        scopes = {x["instance_name"]: x.get("rel_hier_instance", x["hier_instance"]) for x in ir["instances"]}
        flat = {
            (f"{h}/{p}" if h else p)
            for i in ir["instances"]
            for h in [str(i.get("rel_hier_instance", i["hier_instance"])).strip("/")]
            for p in paths[i["rtl_module"]]
        }
        count += check_scripts(block, flat, scopes)
    return len(paths), count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    try:
        print("Verified %d RTL modules, %d lookups" % verify(parser.parse_args().directory))
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"ERROR: {exc}")
