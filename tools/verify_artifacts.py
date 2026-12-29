"""Cross-check generated CRG artifacts using a safe Tcl interpreter and optional RTL elaboration."""
import argparse
from bisect import bisect_left
import hashlib
import json
import re
import shutil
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


def block_paths(block, ir, *, tool: str = "verilator"):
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
    file_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in fl_paths}
    if tool == "none":
        return None, file_hashes
    with tempfile.TemporaryDirectory() as tmp:
        if tool == "xrun":
            run = subprocess.run(
                ["xrun", "-sv", "-compile", "-q", "-define", "CRG_SVA_AUTO_BIND",
                 "-f", str(block / "rtl/crg_filelist_abs.f"), str(sva)],
                cwd=tmp, capture_output=True, text=True, check=False,
            )
            check(not run.returncode, f"xrun compile failed for {mod}:\n{(run.stdout + run.stderr)[:1600]}")
            return None, file_hashes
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
def _expected_cts_groups_from_block(block_ir: dict, inst_name: str, hier_prefix: str = "") -> dict[str, set[str]]:
    """Derive expected CTS skew group names and member anchor pins from block IR."""
    pin_by_node = {
        str(n["name"]): str(n.get("anchor_pin", ""))
        for n in (block_ir.get("clk_nodes") or [])
        if isinstance(n, dict) and "name" in n
    }
    hp = hier_prefix.strip("/")
    hp_pfx = f"{hp}/" if hp else ""
    groups: dict[str, set[str]] = {}
    for g in block_ir.get("sync_div_groups") or []:
        if not isinstance(g, dict):
            continue
        members = [str(m) for m in (g.get("members") or [])]
        if len(members) < 2:
            continue
        sg_name = f"sg_{inst_name}_{g['group_name']}"
        groups[sg_name] = {f"{hp_pfx}{pin_by_node[m]}".replace("\\", "") for m in members if pin_by_node.get(m)}
    return groups


_READ_SDC_PATTERNS = (
    re.compile(r'\bread_sdc\s+\[file\s+join\s+\$_crg_dir\s+(?:\{([^}]+)\}|"([^"]+)"|([^\s\]]+))\]'),
    re.compile(r'\bread_sdc\s+(?:\{([^}]+)\}|"([^"]+)"|([^\s;]+))'),
)


def _extract_tcl_items(arg: str) -> list[str]:
    s = arg.strip()
    if s.startswith("[list ") and s.endswith("]"):
        s = s[6:-1].strip()
    elif s.startswith("{") and s.endswith("}"):
        s = s[1:-1].strip()
    quoted = re.findall(r'"([^"]+)"', s)
    return quoted if quoted else s.split()


def _expected_root_clocks_from_ir(ir: dict) -> set[str]:
    roots: set[str] = set()
    for item in (ir.get("sdc_clocks") or []):
        if not isinstance(item, dict) or not str(item.get("kind", "")).startswith("SOURCE:"):
            continue
        for c in (item.get("clocks") or []):
            if isinstance(c, dict) and c.get("sdc_name") and c.get("sdc_name") == c.get("root_source"):
                roots.add(str(c["sdc_name"]))
    return roots


def _expected_gen_clocks_from_ir(ir: dict) -> set[str]:
    all_clks = {
        str(c["sdc_name"])
        for e in (ir.get("sdc_clocks") or [])
        if isinstance(e, dict)
        for c in (e.get("clocks") or [])
        if isinstance(c, dict) and c.get("sdc_name")
    }
    return all_clks - _expected_root_clocks_from_ir(ir)


def _expected_macro_by_clk_from_ir(ir: dict) -> dict[str, set[str]]:
    bindings = {
        (str(b["crg_id"]), str(b["port"])): str(b["pin"]).strip("/")
        for b in (ir.get("external_pin_bindings") or [])
        if isinstance(b, dict) and b.get("crg_id") and b.get("port") and b.get("pin")
    }
    if not bindings:
        return {}
    by_clk: dict[str, set[str]] = {}
    for item in (ir.get("sdc_clocks") or []):
        if not isinstance(item, dict) or not str(item.get("kind", "")).startswith("SOURCE:"):
            continue
        key = (str(item.get("crg_instance", "")), str(item.get("node", "")))
        if key not in bindings:
            continue
        pin_full = bindings[key]
        for c in (item.get("clocks") or []):
            if isinstance(c, dict) and c.get("sdc_name") and c.get("sdc_name") == c.get("root_source"):
                by_clk.setdefault(str(c["sdc_name"]), set()).add(pin_full)
    return by_clk


class PathMatcher:
    def __init__(self, paths: set[str]):
        self.paths = paths
        self.ordered = sorted(paths)
        self.cache: dict[str, bool] = {}

    def match(self, value: str) -> bool:
        value = value.replace("\\", "").removesuffix("[*]").replace(".", "/").strip("/")
        value = re.sub(r"_reg(?=\*|$)", "", value)
        if value not in self.cache:
            if "*" in value or "?" in value:
                rx = re.compile(re.escape(value).replace(r"\*", ".*").replace(r"\?", "."))
                prefix = re.split(r"[?*]", value, 1)[0]
                start = bisect_left(self.ordered, prefix)
                end = bisect_left(self.ordered, prefix + "\uffff")
                found = any(rx.fullmatch(self.ordered[i]) for i in range(start, end))
            else:
                found = value in self.paths
            self.cache[value] = found
        return self.cache[value]


# Only this bootstrap runs in the parent. Neither the SDC nor its arguments
# are ever evaluated there. Use Tcl's own list parser for collections.
_SANDBOX = r"""
proc invoke {cmd args} {
    set flat {}
    foreach a $args {
        if {[catch {join $a " "} value]} {set value $a}
        lappend flat $value
    }
    set result [callback $cmd {*}$flat]
    if {[string index $result 0] eq "!"} {error [string range $result 1 end]}
    return [string range $result 1 end]
}
proc run {commands init script observe} {
    set child [interp create -safe]
    try {
        foreach name {interp after update vwait} {interp hide $child $name}
        foreach cmd $commands {interp alias $child $cmd {} invoke $cmd}
        foreach {key value} $init {interp eval $child [list set $key $value]}
        interp limit $child command -value 2000000
        interp limit $child time -seconds [expr {[clock seconds]+60}]
        interp eval $child $script
        foreach key $observe {
            if {[interp eval $child [list info exists $key]]} {
                invoke observe $key [interp eval $child [list set $key]]
            }
        }
    } finally {
        interp delete $child
    }
}
"""

# JSON arrays of hex-encoded UTF-8 strings keep arbitrary Tcl data out of
# the control protocol. The child has no access to the parent's channels.
_BRIDGE = r"""
proc encode {s} {binary encode hex [encoding convertto utf-8 $s]}
proc decode {s} {encoding convertfrom utf-8 [binary decode hex $s]}
proc callback {args} {
    set fields [lmap a $args {format {"%s"} [encode $a]}]
    puts [format {[%s]} [join $fields ,]]
    flush stdout
    if {[gets stdin reply] < 0} {error "missing response"}
    return [decode [string trim $reply {""}]]
}
set spec [decode [string trim [gets stdin] {""}]]
lassign $spec commands init script observe
if {[catch {run $commands [lmap x $init {decode $x}] [decode $script] $observe} msg opts]} {
    callback failure [dict get $opts -errorinfo]
    exit 1
}
"""


def _tclsh_run(exe, callback, args):
    # Use a file for the fixed bootstrap so tclsh cannot consume request data
    # as commands. The initial Tcl list contains only encoded data.
    with tempfile.TemporaryDirectory() as tmp:
        driver = Path(tmp) / "run.tcl"
        driver.write_text(_SANDBOX + _BRIDGE, encoding="utf-8")
        with subprocess.Popen([exe, str(driver)], text=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                def send(value):
                    proc.stdin.write(json.dumps(value.encode().hex()) + "\n")
                    proc.stdin.flush()

                send(args)
                failure = ""
                for line in proc.stdout:
                    cmd, *values = (bytes.fromhex(x).decode() for x in json.loads(line))
                    if cmd == "failure":
                        failure = values[0]
                        send("")
                    else:
                        send(callback(cmd, *values))
                if proc.wait():
                    raise ValueError(failure or proc.stderr.read())
            finally:
                if proc.poll() is None:
                    proc.kill()


def _safe_eval(commands, initial, script, observe, callback):
    try:
        import tkinter
    except ImportError:
        master = None
    else:
        try:
            master = tkinter.Tcl()
        except (tkinter.TclError, RuntimeError):
            master = None
    if master is not None:
        master.createcommand("callback", callback)
        try:
            master.eval(_SANDBOX)
            master.call("run", commands, tuple(x for pair in initial.items() for x in pair), script, observe)
        except tkinter.TclError as exc:
            raise ValueError(master.eval("set errorInfo")) from exc
        finally:
            master.tk.deletecommand("callback")
    else:
        exe = shutil.which("tclsh")
        check(exe, "SDC verification requires tkinter.Tcl or tclsh on PATH")
        # Only pass literal words across the process boundary, including script text.
        init = " ".join("{" + str(x).encode().hex() + "}" for pair in initial.items() for x in pair)
        spec = " ".join("{" + item + "}" for item in (
            " ".join(commands), init, script.encode().hex(), " ".join(observe)))
        _tclsh_run(exe, callback, spec)


class _TclSdcRunner:
    COMMANDS = tuple("""
        get_ports get_pins get_cells get_nets get_clocks all_clocks sizeof_collection
        add_to_collection remove_from_collection create_clock create_generated_clock
        set_clock_groups set_case_analysis set_false_path set_max_delay set_sense
        set_clock_sense set_input_delay set_output_delay set_multicycle_path puts
    """.split())

    def __init__(self, matcher, ports, allowed_macros, macro_suffixes, *, dialect=None, require_inst_prefix=""):
        self.matcher = matcher
        self.ports = ports
        self.allowed_macros = allowed_macros
        self.macro_suffixes = macro_suffixes
        self.dialect = dialect
        self.require_inst_prefix = require_inst_prefix
        self.checked = 0
        self.run_roots = set()
        self.run_gens = set()
        self.run_defined_clocks = set()
        self.run_clock_group_names = set()
        self.run_clk_macros = {}
        self.run_clock_groups_count = 0
        self.objects = set()
        self.observed = {}
        self.mounted_macros = {}
        self.failure = None

    def _object(self, kind, name):
        if kind == "port":
            return "port:" + name if name in self.ports else None
        if name.startswith("__BLK__/"):
            pin = name.removeprefix("__BLK__/")
            return "macro:" + pin if pin in self.macro_suffixes else None
        if name.startswith("__OUTER__/"):
            name = name.removeprefix("__OUTER__/")
            if "/" not in name:
                return "port:" + name if name in self.ports else None
        if self.require_inst_prefix:
            if not name.startswith(self.require_inst_prefix):
                return None
            name = name.removeprefix(self.require_inst_prefix)
        else:
            name = name.removeprefix("__INST__/")
        if name in self.mounted_macros:
            return "macro:" + self.mounted_macros[name]
        if name in self.allowed_macros:
            return "macro:" + name
        if name and (self.matcher is None or self.matcher.match(name)):
            return kind + ":" + name
        return None

    def _query(self, cmd, args):
        self.checked += 1
        names = []
        options = iter(args)
        filt = ""
        owners = None
        for arg in options:
            if arg == "-filter":
                filt = next(options)
            elif cmd == "get_pins" and arg == "-of_objects":
                owners = next(options).split()
            elif arg not in ("-quiet", "-hier", "-hierarchical"):
                names.extend(arg.split())
        if owners is not None:
            if self.dialect == "vivado" and not owners:
                raise ValueError("Vivado get_pins -of_objects forbids empty collection (Common 17-55)")
            if self.dialect == "synopsys":
                check(filt == "pin_direction == in && is_clock_pin == false", f"unexpected synopsys sync filter: {filt!r}")
            elif self.dialect == "cadence":
                check(filt == "direction == in && is_clock == false", f"unexpected cadence sync filter: {filt!r}")
            elif self.dialect == "vivado":
                check(filt == "DIRECTION == IN && !IS_CLOCK", f"unexpected vivado sync filter: {filt!r}")
            if not owners or not all(c.startswith("cell:") and c in self.objects for c in owners):
                check("-quiet" in args, f"invalid cell collection {owners}")
                return ""
            # Model the data input without assuming a particular mapped pin name.
            pins = ["pin:" + cell.removeprefix("cell:") + "/D" for cell in owners]
            self.objects.update(pins)
            return " ".join(pins)
        if cmd == "get_cells" and filt and self.dialect:
            want = "IS_SEQUENTIAL" if self.dialect == "vivado" else "is_sequential == true"
            check(filt == want, f"unexpected {self.dialect} cell filter: {filt!r}")
        if cmd == "get_clocks":
            found = []
            for name in names:
                if name == "*":
                    found.extend(sorted(self.run_defined_clocks))
                else:
                    check(name in self.run_defined_clocks, f"undefined clock {name}")
                    found.append(name)
            if filt == "NAME != vclk_async_rst":
                found = [c for c in found if c != "vclk_async_rst"]
            return " ".join(found)
        kind = cmd[4:-1]
        tags = [self._object(kind, name) for name in names]
        valid = [tag for tag in tags if tag]
        check(valid and ("-quiet" in args or len(valid) == len(tags)), f"unresolved {cmd} {names}")
        self.objects.update(valid)
        return " ".join(valid)

    def _targets(self, value):
        targets = value.split()
        check(targets and all(t in self.objects and t.startswith(("port:", "pin:", "macro:"))
                              for t in targets), f"invalid clock or constraint target {value!r}")
        return targets

    def _clock(self, cmd, args):
        flags = {"-add", "-combinational", "-invert"}
        options = {}
        targets = []
        it = iter(args)
        for arg in it:
            if arg in flags:
                continue
            if arg.startswith("-"):
                options[arg] = next(it)
            else:
                targets.extend(self._targets(arg))
        name = options["-name"]
        key = name.removeprefix(self.prefix)
        check(name and (targets or (cmd == "create_clock" and name == "vclk_async_rst")), f"{cmd}: missing target for {name}")
        check(name not in self.run_defined_clocks, f"{cmd}: duplicate clock name {name}")
        if cmd == "create_clock":
            self.run_roots.add(key)
            macros = {t[6:] for t in targets if t.startswith("macro:")}
            self.run_clk_macros.setdefault(key, set()).update(macros)
        else:
            src_targets = self._targets(options["-source"])
            check(len(src_targets) == 1, f"create_generated_clock -source must be single pin/port, got {src_targets!r}")
            master = options["-master_clock"]
            check(master in self.run_defined_clocks, f"undefined master clock {master}")
            self.run_gens.add(key)
        self.run_defined_clocks.add(name)

    def _dispatch(self, cmd, *args):
        if cmd.startswith("get_"):
            return self._query(cmd, args)
        if cmd in ("create_clock", "create_generated_clock"):
            self._clock(cmd, args)
        elif cmd == "set_clock_groups":
            self.run_clock_groups_count += 1
            if self.dialect == "vivado":
                check("-allow_paths" not in args, "vivado forbids -allow_paths")
            if "-name" in args:
                gname = args[args.index("-name") + 1]
                check(gname not in self.run_clock_group_names, f"duplicate set_clock_groups -name {gname}")
                self.run_clock_group_names.add(gname)
            groups = [args[i+1].split() for i, x in enumerate(args) if x == "-group"]
            check(groups and all(g and set(g) <= self.run_defined_clocks for g in groups),
                  f"empty or undefined clock group {groups}")
            seen_in_cmd = set()
            for g in groups:
                gset = set(g)
                overlap = seen_in_cmd & gset
                check(not overlap, f"overlapping clocks across -group clauses: {sorted(overlap)}")
                seen_in_cmd |= gset
        elif cmd in ("set_case_analysis", "set_sense", "set_clock_sense"):
            self._targets(args[-1])
        elif cmd == "set_false_path":
            for i, tok in enumerate(args):
                if tok in ("-from", "-to", "-through") and i + 1 < len(args):
                    vals = args[i + 1].split()
                    check(vals, f"empty {tok} collection in set_false_path")
                    if tok == "-through":
                        self._targets(args[i + 1])
                    else:
                        check(all(v in self.objects or v in self.run_defined_clocks for v in vals),
                              f"invalid {tok} target {vals!r} in set_false_path")
        elif cmd in ("set_input_delay", "set_output_delay"):
            self._targets(args[-1])
            if "-clock" in args:
                clk_toks = args[args.index("-clock") + 1].split()
                check(clk_toks and all(c in self.run_defined_clocks for c in clk_toks),
                      f"undefined clock {clk_toks!r} in {cmd}")
        elif cmd == "set_max_delay":
            if self.dialect == "vivado":
                check("-datapath_only" in args and "-ignore_clock_latency" not in args,
                      f"vivado set_max_delay must use -datapath_only: {args}")
            elif self.dialect in ("synopsys", "cadence"):
                check("-ignore_clock_latency" in args and "-datapath_only" not in args,
                      f"{self.dialect} set_max_delay must use -ignore_clock_latency: {args}")
            if "-through" in args:
                if "-from" in args:
                    from_vals = args[args.index("-from") + 1].split()
                    check(from_vals and all(v in self.objects or v in self.run_defined_clocks for v in from_vals),
                          f"invalid -from target {from_vals!r} in set_max_delay")
                self._targets(args[args.index("-through") + 1])
                targets = self._targets(args[args.index("-to") + 1])
                check(all(t.startswith("pin:") for t in targets), "expected synchronizer input pins")
            else:
                for opt in ("-from", "-to"):
                    if opt in args:
                        vals = args[args.index(opt) + 1].split()
                        check(vals and all(v in self.objects or v in self.run_defined_clocks for v in vals),
                              f"invalid {opt} target {vals!r} in set_max_delay")
        elif cmd == "sizeof_collection":
            return str(len(args[0].split()))
        elif cmd == "all_clocks":
            return " ".join(sorted(self.run_defined_clocks))
        elif cmd == "add_to_collection":
            return " ".join(x for arg in args for x in arg.split())
        elif cmd == "remove_from_collection":
            return " ".join(x for x in args[0].split() if x not in args[1].split())
        elif cmd == "puts":
            check("CRG warning:" not in " ".join(args), " ".join(args))
        elif cmd == "observe":
            self.observed[args[0]] = args[1].strip("/")
        return ""

    def _callback(self, cmd, *args):
        try:
            return "+" + self._dispatch(cmd, *args)
        except (ValueError, LookupError, StopIteration) as exc:
            self.failure = f"{cmd}: {exc or 'invalid arguments'}"
            return "!" + self.failure

    def run(self, text, initial, observe):
        self.prefix = initial.get("CRG_CLK_PREFIX", "")
        self.run_defined_clocks.update(value for key, value in initial.items() if key.startswith("CRG_IN_CLKS("))
        cmds = list(self.COMMANDS)
        if self.dialect == "vivado":
            cmds = [c for c in cmds if c not in ("sizeof_collection", "add_to_collection", "remove_from_collection", "set_sense", "set_clock_sense")]
        elif self.dialect == "synopsys":
            cmds = [c for c in cmds if c != "set_sense"]
        elif self.dialect == "cadence":
            cmds = [c for c in cmds if c != "set_clock_sense"]
        _safe_eval(tuple(cmds), initial, text, tuple(observe), self._callback)
        check(not self.failure, self.failure)


def _expected_block_macro_by_clk_from_ir(ir):
    pins = {s["name"]: s["source_pin"].strip("/") for s in ir["clk_sources"]
            if "/" in s.get("source_pin", "") and s["src_type"] != "SCAN"}
    result = {}
    for entry in ir["sdc_clocks"]:
        if entry["node"] not in pins or not entry["kind"].startswith("SOURCE:"):
            continue
        pin = pins[entry["node"]]
        for clk in entry["clocks"]:
            if clk["sdc_name"] == clk["root_source"]:
                result[clk["sdc_name"]] = {pin}
    return result


_STATIC_FORBIDDEN_RE = re.compile(r"(?m)^\s*(?:proc|foreach|switch)\s+|::CRG_|\$_view\b")


def _strip_preamble_and_subst(text: str, hp_val: str, blk_val: str) -> str:
    """Simulate soc_sdc stripping @crg_preamble/@crg_epilogue and substituting literal paths."""
    out: list[str] = []
    in_pre = False
    for line in text.splitlines():
        s = line.strip()
        if s == "# @crg_preamble_begin":
            in_pre = True
            continue
        if s == "# @crg_preamble_end":
            in_pre = False
            continue
        if in_pre:
            continue
        if s == "# @crg_epilogue" or s.startswith("unset -nocomplain _crg_hp"):
            continue
        out.append(line.replace("${_crg_hp}", hp_val).replace("${_crg_blk_hp}", blk_val))
    return "\n".join(out) + "\n"


_UNSET_EPILOGUE_RE = re.compile(r"^unset -nocomplain(?: _[a-zA-Z0-9_]+)+$")


def _verify_static_anchors(
    path: Path,
    text: str,
    expected_inst_hier: dict[str, str],
    *,
    allow_ext_root: bool = False,
    allow_nested_ext: bool = False,
    allow_shared_root: bool = False,
    allow_hw_req_cross: bool = False,
    stop_at_marker: str | None = None,
) -> None:
    """Strictly verify @crg_inst / @crg_ext_root / @crg_shared_root / @crg_hw_req_cross anchor pairing & containment."""
    in_pre = False
    inst_cid: str | None = None
    in_ext = False
    in_shared = False
    cross_hdr: tuple[str, str, str] | None = None
    seen_insts: set[str] = set()
    found_marker = stop_at_marker is None

    for num, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if not s:
            continue
        if stop_at_marker is not None and s == stop_at_marker:
            found_marker = True
            break
        if s.startswith("# @crg_"):
            parts = s.split()
            tag = parts[1] if len(parts) >= 2 else ""
            if tag == "@crg_preamble_begin":
                check(len(parts) == 2, f"{path}:{num}: malformed @crg_preamble_begin: {s}")
                check(not in_pre and inst_cid is None and not in_ext and not in_shared and cross_hdr is None,
                      f"{path}:{num}: invalid @crg_preamble_begin nesting")
                in_pre = True
            elif tag == "@crg_preamble_end":
                check(len(parts) == 2, f"{path}:{num}: malformed @crg_preamble_end: {s}")
                check(in_pre, f"{path}:{num}: unmatched @crg_preamble_end")
                in_pre = False
            elif tag == "@crg_epilogue":
                check(len(parts) == 2, f"{path}:{num}: malformed @crg_epilogue: {s}")
                check(not in_pre and inst_cid is None and not in_ext and not in_shared and cross_hdr is None,
                      f"{path}:{num}: misplaced @crg_epilogue inside open anchor")
            elif tag == "@crg_inst_begin":
                check(len(parts) == 4, f"{path}:{num}: malformed @crg_inst_begin: {s}")
                check(inst_cid is None and not in_pre and not in_ext and not in_shared and cross_hdr is None,
                      f"{path}:{num}: nested or misplaced @crg_inst_begin: {s}")
                cid, hp = parts[2], parts[3]
                check(cid in expected_inst_hier, f"{path}:{num}: unknown crg_id '{cid}' in @crg_inst_begin")
                want_hp = expected_inst_hier[cid].strip("/") or "."
                check(hp == want_hp, f"{path}:{num}: @crg_inst_begin {cid} rel_hier '{hp}' != expected '{want_hp}'")
                inst_cid = cid
                seen_insts.add(cid)
            elif tag == "@crg_inst_end":
                check(len(parts) == 3 and inst_cid == parts[2] and not in_ext,
                      f"{path}:{num}: unmatched @crg_inst_end: {s} (open={inst_cid!r}, in_ext={in_ext})")
                inst_cid = None
            elif tag == "@crg_ext_root_begin":
                check(len(parts) == 3, f"{path}:{num}: malformed @crg_ext_root_begin: {s}")
                placement_ok = allow_ext_root and (allow_nested_ext or inst_cid is None)
                check(placement_ok and not in_ext and not in_pre and not in_shared and cross_hdr is None,
                      f"{path}:{num}: invalid @crg_ext_root_begin placement (inst_cid={inst_cid!r})")
                in_ext = True
            elif tag == "@crg_ext_root_end":
                check(len(parts) == 2, f"{path}:{num}: malformed @crg_ext_root_end: {s}")
                check(in_ext, f"{path}:{num}: unmatched @crg_ext_root_end")
                in_ext = False
            elif tag == "@crg_shared_root_begin":
                check(len(parts) == 3, f"{path}:{num}: malformed @crg_shared_root_begin: {s}")
                check(allow_shared_root and inst_cid is None and not in_shared and not in_pre and not in_ext and cross_hdr is None,
                      f"{path}:{num}: @crg_shared_root_begin must sit outside @crg_inst anchors")
                in_shared = True
            elif tag == "@crg_shared_root_end":
                check(len(parts) == 2, f"{path}:{num}: malformed @crg_shared_root_end: {s}")
                check(in_shared, f"{path}:{num}: unmatched @crg_shared_root_end")
                in_shared = False
            elif tag == "@crg_hw_req_cross_begin":
                check(len(parts) == 5, f"{path}:{num}: malformed @crg_hw_req_cross_begin: {s}")
                check(allow_hw_req_cross and inst_cid is None and cross_hdr is None and not in_pre and not in_ext and not in_shared,
                      f"{path}:{num}: @crg_hw_req_cross_begin must sit outside @crg_inst anchors")
                dst_c, src_c, hw_p = parts[2], parts[3], parts[4]
                check(dst_c in expected_inst_hier and src_c in expected_inst_hier and dst_c != src_c,
                      f"{path}:{num}: invalid CRG IDs in @crg_hw_req_cross_begin: {s}")
                cross_hdr = (dst_c, src_c, hw_p)
            elif tag == "@crg_hw_req_cross_end":
                check(len(parts) == 5 and cross_hdr == (parts[2], parts[3], parts[4]),
                      f"{path}:{num}: unmatched @crg_hw_req_cross_end: {s} (open={cross_hdr!r})")
                cross_hdr = None
            else:
                raise ValueError(f"{path}:{num}: unknown @crg_ directive: {s}")
            continue
        if s.startswith("#"):
            continue
        if in_pre or inst_cid is not None or in_ext or in_shared or cross_hdr is not None:
            continue
        check(bool(_UNSET_EPILOGUE_RE.fullmatch(s)),
              f"{path}:{num}: stray executable statement outside anchors: {s}")

    check(found_marker, f"{path}: missing expected standalone section marker '{stop_at_marker}'")
    check(not in_pre, f"{path}: unclosed @crg_preamble_begin")
    check(inst_cid is None, f"{path}: unclosed @crg_inst_begin {inst_cid}")
    check(not in_ext, f"{path}: unclosed @crg_ext_root_begin")
    check(not in_shared, f"{path}: unclosed @crg_shared_root_begin")
    check(cross_hdr is None, f"{path}: unclosed @crg_hw_req_cross_begin {cross_hdr}")
    check(seen_insts == set(expected_inst_hier),
          f"{path}: @crg_inst coverage mismatch: got {sorted(seen_insts)}, expected {sorted(expected_inst_hier)}")


def verify_sdc_dir(block, stem, ir, matcher, scopes, ports, external, *, overview):
    directory = block / "sdc"
    cdc = directory / f"{stem}_vc_cdc.sdc"
    manifest_p = directory / f"{stem}_sdc_manifest.yaml"
    check(cdc.is_file(), f"{block}: missing {cdc.name}")
    roots = _expected_root_clocks_from_ir(ir)
    gens = _expected_gen_clocks_from_ir(ir)
    if overview:
        bare = set()
        macros = _expected_macro_by_clk_from_ir(ir)
        modes = list(ir.get("mode_map", {}))
    else:
        bare = set(ir.get("external_source_pins", []))
        macros = _expected_block_macro_by_clk_from_ir(ir)
        modes = [m["name"] for m in ir["modes"]]

    dft_mode_names = ("stuckat_shift", "stuckat_capture", "atspeed_shift", "atspeed_capture", "mbist")
    expected_mode_keys = {"default", *(m.lower() for m in modes)}
    manifest = None
    manifest_domains_by_mode: dict[str, set[str]] = {}
    expected_inst_hier: dict[str, str] = (
        {cid: hp.strip("/") for cid, hp in scopes.items()}
        if overview
        else {next(iter(scopes)): ""}
    )
    if manifest_p.is_file():
        manifest = load_yaml(manifest_p.read_text(encoding="utf-8"))
        check(manifest.get("schema_version") == "1.2", f"{manifest_p}: expected schema_version '1.2', got {manifest.get('schema_version')!r}")
        crg_insts = manifest.get("crg_instances")
        check(isinstance(crg_insts, dict) and crg_insts, f"{manifest_p}: missing crg_instances")
        check(set(crg_insts) == set(expected_inst_hier),
              f"{manifest_p}: crg_instances keys {sorted(crg_insts)} != expected {sorted(expected_inst_hier)}")
        for cid, meta in crg_insts.items():
            check(str(meta.get("rel_hier", "")).strip("/") == expected_inst_hier[cid],
                  f"{manifest_p}: crg_instances[{cid}].rel_hier {meta.get('rel_hier')!r} != {expected_inst_hier[cid]!r}")
            drives = meta.get("drives_clocks")
            check(isinstance(drives, list), f"{manifest_p}: crg_instances[{cid}].drives_clocks must be list")
            if not overview:
                check(drives == [], f"{manifest_p}: single-CRG crg_instances[{cid}].drives_clocks must be empty")
            for drv in drives:
                check(isinstance(drv, dict) and drv.get("dst_crg") in crg_insts and bool(drv.get("src_signal")) and bool(drv.get("dst_signal")),
                      f"{manifest_p}: malformed drives_clocks entry on {cid}: {drv}")
        dialects_cfg = manifest.get("artifacts", {}).get("sdc", {}).get("dialects", {})
        for d in ("synopsys", "cadence", "vivado"):
            check(d in dialects_cfg, f"{manifest_p}: missing dialect '{d}'")
            d_modes_map = dialects_cfg[d].get("modes", {})
            check({k.lower() for k in d_modes_map} == expected_mode_keys,
                  f"{manifest_p}: {d} modes keys {sorted(d_modes_map)} != expected {sorted(expected_mode_keys)}")
            for m_key, pair in d_modes_map.items():
                for kind in ("core", "standalone"):
                    rel = pair.get(kind, "")
                    check(rel and (directory / rel).is_file(), f"{manifest_p}: missing {d} {m_key} {kind} file '{rel}'")
            d_dft_map = dialects_cfg[d].get("dft_modes", {})
            check(set(d_dft_map) == set(dft_mode_names),
                  f"{manifest_p}: {d} dft_modes keys {sorted(d_dft_map)} != expected {sorted(dft_mode_names)}")
            for dm_key, rel in d_dft_map.items():
                check(rel and (directory / rel).is_file(), f"{manifest_p}: missing {d} dft_mode {dm_key} file '{rel}'")
            if not overview:
                d_dft_sa_map = dialects_cfg[d].get("dft_modes_standalone", {})
                check(set(d_dft_sa_map) == set(dft_mode_names),
                      f"{manifest_p}: {d} dft_modes_standalone keys {sorted(d_dft_sa_map)} != expected {sorted(dft_mode_names)}")
                for dm_key, rel in d_dft_sa_map.items():
                    check(rel and (directory / rel).is_file(), f"{manifest_p}: missing {d} dft_mode_standalone {dm_key} file '{rel}'")
        manifest_mode_names = {m_entry["name"].lower() for m_entry in manifest.get("modes", [])}
        check(manifest_mode_names == {m.lower() for m in modes},
              f"{manifest_p}: manifest modes {sorted(manifest_mode_names)} != IR modes {sorted(m.lower() for m in modes)}")
        hw_ports_set = {hw.get("port") for hw in manifest.get("hw_req_inputs", [])}
        all_manifest_views = [("default", manifest.get("default_view", {}))] + [
            (m_entry["name"].lower(), m_entry) for m_entry in manifest.get("modes", [])
        ]
        union_inst_clks_by_cid: dict[str, set[str]] = {cid: set() for cid in crg_insts}
        for vkey, view_d in all_manifest_views:
            v_doms = view_d.get("domains", {})
            dom_clks = {c for clks in v_doms.values() for c in clks}
            manifest_domains_by_mode[vkey] = dom_clks
            inst_clks_map = view_d.get("inst_clocks")
            check(isinstance(inst_clks_map, dict) and set(inst_clks_map) == set(crg_insts),
                  f"{manifest_p} [{vkey}]: missing or mismatched inst_clocks")
            inst_union: set[str] = set()
            for cid, clist in inst_clks_map.items():
                cset = set(clist)
                overlap = inst_union & cset
                check(not overlap, f"{manifest_p} [{vkey}]: clock(s) {sorted(overlap)} duplicated across inst_clocks")
                inst_union |= cset
                union_inst_clks_by_cid[cid].update(clist)
            ext_b = set(view_d.get("external_boundary_clocks") or [])
            sr_list = view_d.get("shared_root_clocks") or []
            sr_clks_list = [r["clock"] for r in sr_list]
            check(len(sr_clks_list) == len(set(sr_clks_list)),
                  f"{manifest_p} [{vkey}]: duplicate clock entries in shared_root_clocks")
            sr_clks = set(sr_clks_list)
            check(not (inst_union & ext_b) and not (inst_union & sr_clks) and not (ext_b & sr_clks),
                  f"{manifest_p} [{vkey}]: overlapping clocks among inst_clocks/external_boundary_clocks/shared_root_clocks")
            check(
                (inst_union | ext_b | sr_clks) == dom_clks,
                f"{manifest_p} [{vkey}]: clock partition conservation violated: "
                f"extra={sorted((inst_union | ext_b | sr_clks) - dom_clks)}, "
                f"missing={sorted(dom_clks - (inst_union | ext_b | sr_clks))}",
            )
            v_periods = view_d.get("clock_periods_ns", {})
            for sr in sr_list:
                check(sr.get("owner_crg") in crg_insts,
                      f"{manifest_p} [{vkey}]: shared_root_clocks invalid owner_crg: {sr}")
                sr_per = sr.get("period_ns")
                sr_dc = sr.get("duty_cycle")
                check(isinstance(sr_per, (int, float)) and not isinstance(sr_per, bool) and sr_per > 0,
                      f"{manifest_p} [{vkey}]: shared_root_clocks invalid period_ns: {sr}")
                if sr["clock"] in v_periods:
                    check(abs(float(sr_per) - float(v_periods[sr["clock"]])) < 1e-4,
                          f"{manifest_p} [{vkey}]: shared_root_clocks period_ns {sr_per} != clock_periods_ns {v_periods[sr['clock']]}")
                check(isinstance(sr_dc, (int, float)) and not isinstance(sr_dc, bool) and 0 < float(sr_dc) < 100,
                      f"{manifest_p} [{vkey}]: shared_root_clocks invalid duty_cycle: {sr}")
                check(sr.get("target_kind", "crg_pins") in {"crg_pins", "port", "macro_pin"},
                      f"{manifest_p} [{vkey}]: shared_root_clocks invalid target_kind: {sr}")
                sr_pins = sr.get("pins", [])
                check(isinstance(sr_pins, list) and len(sr_pins) >= 2,
                      f"{manifest_p} [{vkey}]: shared_root_clocks '{sr.get('clock')}' must list >=2 consumer pins")
                for pin_ent in sr_pins:
                    check(pin_ent.get("crg_id") in crg_insts,
                          f"{manifest_p} [{vkey}]: shared_root pin invalid crg_id: {pin_ent}")
                    rp = str(pin_ent.get("rel_pin", "")).strip("/")
                    check(bool(rp), f"{manifest_p} [{vkey}]: empty shared_root rel_pin in {sr}")
                    if matcher is not None:
                        check(matcher.match(rp), f"{manifest_p} [{vkey}]: unresolved shared_root pin '{rp}'")
            hw_dst_map = view_d.get("hw_req_dst_clocks", {})
            check(isinstance(hw_dst_map, dict) and set(hw_dst_map) <= hw_ports_set,
                  f"{manifest_p} [{vkey}]: hw_req_dst_clocks keys outside hw_req_inputs ports")
            for hwp, dclks in hw_dst_map.items():
                check(set(dclks) <= dom_clks,
                      f"{manifest_p} [{vkey}]: hw_req_dst_clocks[{hwp}] references unknown clock(s) {sorted(set(dclks) - dom_clks)}")
            for cs in view_d.get("clock_sources", {}).values():
                for tgt in cs.get("targets", []):
                    if tgt.get("kind") == "pin":
                        check(tgt.get("crg_id") in crg_insts,
                              f"{manifest_p} [{vkey}]: clock_sources pin target missing valid crg_id: {tgt}")
                        tp = str(tgt.get("path", "")).strip("/")
                        check(bool(tp), f"{manifest_p} [{vkey}]: empty clock_sources target pin: {tgt}")
                        if matcher is not None:
                            check(tp in external or tp in bare or matcher.match(tp),
                                  f"{manifest_p} [{vkey}]: unresolved clock_sources target pin '{tp}'")
        for cid, meta in crg_insts.items():
            check(
                set(meta.get("all_clocks") or []) == union_inst_clks_by_cid[cid],
                f"{manifest_p}: crg_instances[{cid}].all_clocks mismatch across views",
            )
        for hw in manifest.get("hw_req_inputs", []):
            check(hw.get("crg_id") in crg_insts, f"{manifest_p}: hw_req_inputs missing valid crg_id: {hw}")
            res_flag = hw.get("resolved_in_crg")
            check(isinstance(res_flag, bool), f"{manifest_p}: hw_req_inputs missing bool resolved_in_crg: {hw}")
            if res_flag:
                check(hw.get("src_crg_id") in crg_insts and bool(hw.get("src_clk")),
                      f"{manifest_p}: resolved hw_req_inputs missing valid src_crg_id/src_clk: {hw}")
            else:
                check(hw.get("src_crg_id") is None,
                      f"{manifest_p}: unresolved hw_req_inputs must have src_crg_id=null: {hw}")
            is_vec = bool(hw.get("is_vector"))
            if is_vec:
                bi = hw.get("bit_index")
                check(isinstance(bi, int) and not isinstance(bi, bool) and bi >= 0,
                      f"{manifest_p}: vector hw_req_inputs missing bit_index: {hw}")
                check(hw.get("data_pin_suffixes") == [f"/d_async[{bi}]"],
                      f"{manifest_p}: vector hw_req_inputs data_pin_suffixes mismatch bit_index {bi}: {hw}")
            else:
                check("bit_index" not in hw or hw.get("bit_index") is None,
                      f"{manifest_p}: scalar hw_req_inputs must not set bit_index: {hw}")
        for ce in manifest.get("clken_outputs", []):
            check(ce.get("crg_id") in crg_insts, f"{manifest_p}: clken_outputs missing valid crg_id: {ce}")
        if matcher is not None:
            for hw in manifest.get("hw_req_inputs", []):
                variants = hw.get("sync_inst_variants", [])
                suffixes = hw.get("data_pin_suffixes", ["/d_async"])
                check(
                    any(matcher.match(v + s) for v in variants for s in suffixes),
                    f"{manifest_p}: unresolved hw_req_inputs sync_inst_variants {variants} suffixes {suffixes}",
                )
                if hw.get("is_vector"):
                    bi = hw["bit_index"]
                    check(
                        any(matcher.match(f"{v}/gen_sync_bit[{bi}]/sync_ff0_q") for v in variants),
                        f"{manifest_p}: unresolved vector hw_req_inputs gen_sync_bit[{bi}]/sync_ff0_q for {variants}",
                    )
            for ce in manifest.get("clken_outputs", []):
                cpin = ce.get("clken_pin", "")
                check(cpin and matcher.match(cpin), f"{manifest_p}: unresolved clken_pin '{cpin}'")
            for ri in manifest.get("reset_inputs", []):
                for tgt in ri.get("targets", []):
                    if tgt.get("kind") == "pin":
                        tp = str(tgt.get("path", "")).strip("/")
                        check(tp and matcher.match(tp), f"{manifest_p}: unresolved reset_inputs target pin '{tp}'")

    count = 0

    def run_scenario(path, text, label, initial, expected, *, subset=False, observe=None,
                     is_cdc=False, is_core=False, is_standalone=False, is_dft=False,
                     expected_domain_clks=None, dialect=None, require_inst_prefix=""):
        runner = _TclSdcRunner(
            matcher, ports, external, bare, dialect=dialect, require_inst_prefix=require_inst_prefix
        )
        if is_cdc and not overview and observe and next(iter(scopes.values())):
            parent = next(iter(scopes.values())).rpartition("/")[0]
            runner.mounted_macros = {f"{parent}/{pin}" if parent else pin: pin for pin in bare}
        try:
            runner.run(text, initial, observe or {})
            if is_cdc:
                check(roots <= runner.run_roots, f"missing expected root clock(s): {sorted(roots - runner.run_roots)}")
                check(gens <= runner.run_gens, f"missing expected generated clock(s): {sorted(gens - runner.run_gens)}")
            if is_core:
                check(runner.run_clock_groups_count == 0, "core SDC must not emit set_clock_groups")
                check("vclk_async_rst" not in runner.run_defined_clocks, "core SDC must not emit vclk_async_rst")
                if expected_domain_clks is not None:
                    check(
                        runner.run_defined_clocks == expected_domain_clks,
                        f"manifest domains mismatch core clocks: extra={sorted(runner.run_defined_clocks - expected_domain_clks)} "
                        f"missing={sorted(expected_domain_clks - runner.run_defined_clocks)}",
                    )
                elif not subset:
                    check(roots <= runner.run_roots, f"core missing root clock(s): {sorted(roots - runner.run_roots)}")
                    check(gens <= runner.run_gens, f"core missing generated clock(s): {sorted(gens - runner.run_gens)}")
                else:
                    check(bool(runner.run_defined_clocks), "core SDC defines zero clocks")
            if is_standalone:
                non_vclk = runner.run_defined_clocks - {"vclk_async_rst"}
                if expected_domain_clks is not None:
                    check(
                        non_vclk == expected_domain_clks,
                        f"manifest domains mismatch standalone clocks: extra={sorted(non_vclk - expected_domain_clks)} "
                        f"missing={sorted(expected_domain_clks - non_vclk)}",
                    )
                elif not subset:
                    check(roots <= runner.run_roots, f"standalone missing root clock(s): {sorted(roots - runner.run_roots)}")
                    check(gens <= runner.run_gens, f"standalone missing generated clock(s): {sorted(gens - runner.run_gens)}")
                else:
                    check(bool(non_vclk), "standalone SDC defines zero clocks")
                if "vclk_async_rst" in runner.run_defined_clocks:
                    check(runner.run_clock_groups_count > 0, "standalone SDC with vclk_async_rst must emit set_clock_groups")
            if is_dft:
                check(not runner.run_roots and not runner.run_gens, "DFT mode SDC must not create clocks")
                check(runner.run_clock_groups_count == 0, "DFT mode SDC must not emit set_clock_groups")
            for name, value in (observe or {}).items():
                check(runner.observed.get(name) == value.strip("/"),
                      f"{name} does not match IR hierarchy {value!r}")
            if not is_dft:
                keys = set(expected) & runner.run_roots if subset else set(expected)
                for key in sorted(keys | set(runner.run_clk_macros)):
                    actual = runner.run_clk_macros.get(key, set())
                    wanted = expected.get(key, set())
                    check(actual == wanted, f"clock {key}: unauthorized external macro pin or missing binding: "
                          f"expected {sorted(wanted)}, got {sorted(actual)}")
        except ValueError as exc:
            raise ValueError(f"{path} [{label}]: {exc}") from exc
        return runner.checked if matcher is not None else 0

    # 1. Structural CDC SDC (unchanged)
    cdc_text = cdc.read_text(encoding="utf-8")
    observed = {f"_cdc_hp_{cid}": hp for cid, hp in scopes.items()}
    mounted = overview or bool(next(iter(scopes.values())))
    count += run_scenario(cdc, cdc_text, "CDC default", {}, macros if mounted else {}, observe=observed, is_cdc=True)
    if mounted and not overview:
        count += run_scenario(cdc, cdc_text, "CDC bare", {f"CRG_HIER({next(iter(scopes))})": ""}, {}, is_cdc=True)
    else:
        count += run_scenario(cdc, cdc_text, "CDC mounted", {"CRG_SDC_HIER": "__OUTER__", "CRG_BLK_HIER": "__BLK__"}, macros, is_cdc=True)

    # 2. Static 3-dialect modes + dft_modes
    mode_tags = [("default", "default", False)] + [(f"mode_{m.lower()}", m.lower(), True) for m in modes]
    for dialect in ("synopsys", "cadence", "vivado"):
        d_modes = directory / dialect / "modes"
        d_dft = directory / dialect / "dft_modes"
        check(d_modes.is_dir() and d_dft.is_dir(), f"{block}: missing {dialect}/modes or {dialect}/dft_modes")

        for tag, mkey, is_mode in mode_tags:
            core_p = d_modes / f"{stem}_{tag}_core.sdc"
            standalone_p = d_modes / f"{stem}_{tag}_standalone.sdc"
            check(core_p.is_file(), f"{block}: missing {core_p}")
            check(standalone_p.is_file(), f"{block}: missing {standalone_p}")

            core_txt = core_p.read_text(encoding="utf-8")
            standalone_txt = standalone_p.read_text(encoding="utf-8")
            check(not _STATIC_FORBIDDEN_RE.search(core_txt), f"{core_p}: contains forbidden dynamic Tcl construct")
            check(not _STATIC_FORBIDDEN_RE.search(standalone_txt), f"{standalone_p}: contains forbidden dynamic Tcl construct")
            _verify_static_anchors(
                core_p,
                core_txt,
                expected_inst_hier,
                allow_ext_root=True,
                allow_nested_ext=not overview,
                allow_shared_root=overview,
                allow_hw_req_cross=overview,
            )
            _verify_static_anchors(
                standalone_p,
                standalone_txt,
                expected_inst_hier,
                allow_ext_root=overview,
                allow_nested_ext=False,
                allow_shared_root=overview,
                allow_hw_req_cross=overview,
                stop_at_marker="# Unified Static Clock Groups & Layer 1 Bounds",
            )
            if dialect == "vivado":
                check("read_xdc -unmanaged" in core_txt, f"{core_p}: missing read_xdc -unmanaged header note")
                check("read_xdc -unmanaged" in standalone_txt, f"{standalone_p}: missing read_xdc -unmanaged header note")

            exp_dom_clks = manifest_domains_by_mode.get(mkey)
            core_init = {"CRG_HIER_PREFIX": "__INST__"} if not overview else {"CRG_HIER_PREFIX": ""}
            if not overview and bare:
                core_init["CRG_BLK_HIER_PREFIX"] = "__BLK__"
            req_pfx = "__INST__/" if not overview else ""
            count += run_scenario(
                core_p, core_txt, f"{dialect}/{tag}/core", core_init, macros,
                subset=is_mode, is_core=True, expected_domain_clks=exp_dom_clks, dialect=dialect,
                require_inst_prefix=req_pfx,
            )
            # Stripped-preamble static substitution check (simulates soc_sdc)
            hp_sub = "__INST__/" if not overview else ""
            blk_sub = "__BLK__/" if (not overview and bare) else ""
            stripped = _strip_preamble_and_subst(core_txt, hp_sub, blk_sub)
            check("${_crg_" not in stripped, f"{core_p}: residual ${{_crg_*}} after preamble strip")
            count += run_scenario(
                core_p, stripped, f"{dialect}/{tag}/core-stripped", {}, macros,
                subset=is_mode, is_core=True, expected_domain_clks=exp_dom_clks, dialect=dialect,
                require_inst_prefix=req_pfx,
            )
            if overview:
                count += run_scenario(
                    core_p, core_txt, f"{dialect}/{tag}/core-prefixed", {"CRG_HIER_PREFIX": "__INST__"}, macros,
                    subset=is_mode, is_core=True, expected_domain_clks=exp_dom_clks, dialect=dialect,
                    require_inst_prefix="__INST__/",
                )
                stripped_ov = _strip_preamble_and_subst(core_txt, "__INST__/", "")
                check("${_crg_" not in stripped_ov, f"{core_p}: residual ${{_crg_*}} after overview prefix strip")
                count += run_scenario(
                    core_p, stripped_ov, f"{dialect}/{tag}/core-prefixed-stripped", {}, macros,
                    subset=is_mode, is_core=True, expected_domain_clks=exp_dom_clks, dialect=dialect,
                    require_inst_prefix="__INST__/",
                )

            count += run_scenario(
                standalone_p, standalone_txt, f"{dialect}/{tag}/standalone", {},
                macros if overview else {}, subset=is_mode, is_standalone=True,
                expected_domain_clks=exp_dom_clks, dialect=dialect,
            )

        for dm in dft_mode_names:
            dft_p = d_dft / f"{stem}_dft_{dm}.sdc"
            check(dft_p.is_file(), f"{block}: missing {dft_p}")
            dft_txt = dft_p.read_text(encoding="utf-8")
            check(not _STATIC_FORBIDDEN_RE.search(dft_txt), f"{dft_p}: contains forbidden dynamic Tcl construct")
            check("# @dft_scan_en" in dft_txt, f"{dft_p}: missing # @dft_scan_en tag")
            _verify_static_anchors(dft_p, dft_txt, expected_inst_hier)
            if dialect == "vivado":
                check("read_xdc -unmanaged" in dft_txt, f"{dft_p}: missing read_xdc -unmanaged header note")
            dft_init = {"CRG_HIER_PREFIX": "__INST__"} if not overview else {"CRG_HIER_PREFIX": ""}
            dft_req_pfx = "__INST__/" if not overview else ""
            count += run_scenario(
                dft_p, dft_txt, f"{dialect}/dft/{dm}", dft_init, {}, is_dft=True, dialect=dialect,
                require_inst_prefix=dft_req_pfx,
            )
            hp_sub = "__INST__/" if not overview else ""
            dft_stripped = _strip_preamble_and_subst(dft_txt, hp_sub, "")
            dft_no_se = "\n".join(ln for ln in dft_stripped.splitlines() if "@dft_scan_en" not in ln) + "\n"
            count += run_scenario(
                dft_p, dft_no_se, f"{dialect}/dft/{dm}-stripped", {}, {}, is_dft=True, dialect=dialect,
                require_inst_prefix=dft_req_pfx,
            )
            if overview:
                count += run_scenario(
                    dft_p, dft_txt, f"{dialect}/dft/{dm}-prefixed", {"CRG_HIER_PREFIX": "__INST__"}, {},
                    is_dft=True, dialect=dialect, require_inst_prefix="__INST__/",
                )
            else:
                dft_sa_p = d_dft / f"{stem}_dft_{dm}_standalone.sdc"
                check(dft_sa_p.is_file(), f"{block}: missing {dft_sa_p}")
                dft_sa_txt = dft_sa_p.read_text(encoding="utf-8")
                check(not _STATIC_FORBIDDEN_RE.search(dft_sa_txt), f"{dft_sa_p}: contains forbidden dynamic Tcl construct")
                check("# @dft_scan_en" in dft_sa_txt, f"{dft_sa_p}: missing # @dft_scan_en tag")
                _verify_static_anchors(dft_sa_p, dft_sa_txt, expected_inst_hier)
                if dialect == "vivado":
                    check("read_xdc -unmanaged" in dft_sa_txt, f"{dft_sa_p}: missing read_xdc -unmanaged header note")
                count += run_scenario(dft_sa_p, dft_sa_txt, f"{dialect}/dft/{dm}-standalone", {}, {}, is_dft=True, dialect=dialect)

    return count


def verify_constraints_dir(block, stem, matcher, scopes, expected_cts_groups, *, overview):
    directory = block / "constraints"
    for suffix in ("dont_touch", "cts_innovus", "dft_nonscan", "vc_spyglass", "jaspergold_cdc"):
        check((directory / f"{stem}_{suffix}.tcl").is_file(), f"{block}: missing {suffix}")
    checked = 0
    for path in sorted(directory.glob("*.tcl")):
        is_cts = path.name.endswith("_cts_innovus.tcl")
        is_dt = path.name.endswith("_dont_touch.tcl")
        is_ns = path.name.endswith("_dft_nonscan.tcl")
        is_entry = path.name.endswith(("_vc_spyglass.tcl", "_vc_cdc.tcl", "_jaspergold_cdc.tcl"))
        text = path.read_text()
        if is_cts:
            check("proc _crg_create_sync_skew_group" in text and "_crg_cts_ignore_clk_pins" in text,
                  f"{path}: empty or incomplete CTS script")
        if is_dt:
            check(
                any(ln.lstrip().startswith("_crg_keep_hierarchy ") for ln in text.splitlines()),
                f"{path}: empty or incomplete dont_touch script (missing _crg_keep_hierarchy)",
            )
        if is_ns:
            check(
                "proc _crg_mark_nonscan_hinst" in text
                and any(ln.lstrip().startswith("_crg_mark_nonscan_") for ln in text.splitlines()),
                f"{path}: empty or incomplete dft_nonscan script (missing _crg_mark_nonscan_* invocations)",
            )
        actual_cts = {}
        defaults = {}
        prefix = prefix_ext = prefix_sr = jg = ""
        anchors = False
        reads = 0
        seen_vc_resets: set[str] = set()
        for num, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if is_entry:
                for stmt in line.split(";"):
                    if not re.search(r"\bread_sdc\b", stmt):
                        continue
                    reads += 1
                    result = next((m for rx in _READ_SDC_PATTERNS if (m := rx.search(stmt))), None)
                    check(result, f"{path}:{num}: unparseable read_sdc {stmt}")
                    fname = next(g for g in result.groups() if g is not None)
                    check(fname == f"{stem}_vc_cdc.sdc" and (block / "sdc" / fname).is_file(),
                          f"{path}:{num}: missing or invalid read_sdc target {fname}")
                if path.name.endswith(("_vc_spyglass.tcl", "_vc_cdc.tcl")):
                    cr_names = re.findall(r"\bcreate_reset\s+-name\s+(\S+)", line)
                    if cr_names:
                        for rn in dict.fromkeys(cr_names):
                            check(rn not in seen_vc_resets, f"{path}:{num}: duplicate create_reset -name {rn}")
                            seen_vc_resets.add(rn)
            definition = re.match(r'^\s*set\s+_CRG_DEFAULT_HIER\((\w+)\)\s+"([^"]*)"', line)
            if definition:
                cid, hp = definition.groups()
                defaults[cid] = hp.strip("/")
                check(defaults[cid] == scopes.get(cid), f"{path}:{num}: _CRG_DEFAULT_HIER({cid}) does not match IR")
            for cid in re.findall(r'\[_crg_hp\s+(\w+)\]', line):
                check(cid in defaults, f"{path}:{num}: missing _CRG_DEFAULT_HIER({cid})")
            scope = re.search(r'set (_hp|_hp_ext|_hp_sr) \[_crg_hp (\w+)\]', line)
            if scope:
                hp = defaults[scope[2]]
                val = hp + "/" if hp else ""
                if scope[1] == "_hp":
                    prefix = val
                elif scope[1] == "_hp_ext":
                    prefix_ext = val
                else:
                    prefix_sr = val
            if is_cts and line.startswith("_crg_create_sync_skew_group "):
                sg = re.match(r'^_crg_create_sync_skew_group\s+(\S+)\s+\[list\s+([^\]]*)\]', line)
                check(sg, f"{path}:{num}: invalid CTS skew group")
                check(sg[1] not in actual_cts, f"{path}:{num}: duplicate CTS skew group {sg[1]}")
                actual_cts[sg[1]] = {pin.replace("${_hp}", prefix if overview else "").replace("\\", "").strip("/")
                                     for pin in re.findall(r'"([^"]+)"', sg[2])}
            if matcher is None:
                continue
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
                        if matcher.match(prefix + raw_pat):
                            checked += 1
                        continue
                    extra.append(prefix + raw_pat)
            for value in re.findall(r'"\$\{_jg_hp\}([^"]+)"',line):
                extra.append((jg+"/" if jg else "")+value)
            for cid,value in re.findall(r'"\$_jg_prefix\((\w+)\)([^"]+)"',line):
                extra.append((scopes[cid]+"/" if scopes else "")+value)
            for value in extra:
                checked += 1
                check(matcher.match(value), f"{path}:{num}: unresolved {value}")
            for match in LOOKUP.finditer(line):
                values = _extract_tcl_items(match[1])
                if any(re.search(r'\$(?!\{(?:_hier|_hp|_hp_ext|_hp_sr|hier|_jg_hp)\})', value) for value in values):
                    continue
                checked += 1
                targets = [re.sub(r'\[_crg_hp (\w+)\]', lambda m: (defaults[m[1]] + "/") if defaults[m[1]] else "",
                                  v.replace("${_hp}", prefix).replace("${_hp_ext}", prefix_ext).replace("${_hp_sr}", prefix_sr))
                           for v in values]
                hits = [matcher.match(re.sub(r'\$\{(?:_hier|hier|_jg_hp)\}', '', v)) for v in targets]
                check(any(hits) if "-quiet" in match[0] else all(hits), f"{path}:{num}: unresolved {match[1]}")
        if is_entry:
            check(reads, f"{path}: missing read_sdc statement")
        if is_cts:
            check(actual_cts.keys() == expected_cts_groups.keys(), f"{path}: CTS skew group mismatch")
            for name, expected in expected_cts_groups.items():
                check(actual_cts[name] == expected, f"{path}: CTS skew group {name} member mismatch")
    return checked


def verify(root, *, tool: str = "verilator", external_pins: set[str] | None = None):
    root = Path(root).resolve()
    paths = {}
    block_irs = {}
    block_files = {}
    block_cpuif = {}
    block_dirs: set[Path] = set()
    pending_external: set[str] = set()
    count = 0
    for file in sorted(root.rglob("*_ir.yaml")):
        if file.parent.name != "docs":
            continue
        ir = load_yaml(file.read_text())
        if ir.get("ir_kind") != "crg_block_ir":
            continue
        block = file.parent.parent
        block_dirs.add(block.resolve())
        items, file_hashes = block_paths(block, ir, tool=tool)

        mod_name = ir["config"]["module_name"]
        paths[mod_name] = items
        block_irs[mod_name] = ir
        block_files[mod_name] = file_hashes
        block_cpuif[mod_name] = str(ir["config"].get("csr_cpuif", "apb3-flat"))
        prov = ir.get("provenance") or {}
        if "applied_hier" in prov:
            eff_hier = str(prov["applied_hier"]).strip("/")
        else:
            eff_hier = str(ir["config"].get("hier_instance", "")).strip("/")
        blk_ext = {str(p).strip("/") for p in (ir.get("external_source_pins") or [])}
        bh = str(prov.get("applied_block_hier", "")).strip("/")
        legacy = (block / "sdc" / f"{mod_name}_func.sdc").is_file()
        actual = {f"{bh}/{pin}" if legacy and bh else pin for pin in blk_ext}
        if external_pins is not None:
            missing = sorted(actual - external_pins)
            check(not missing, f"{file}: missing external_source_pins in --external-pins manifest: {missing}")
        else:
            pending_external.update(actual)
        matcher = None if items is None else PathMatcher(
            items | ({f"{eff_hier}/{p}" for p in items} if eff_hier else set()))
        scopes = {ir["config"]["instance_name"]: eff_hier}
        ports = {p["name"] for p in ir["top_ports"]}
        cts = _expected_cts_groups_from_block(ir, ir["config"]["instance_name"])
        count += verify_constraints_dir(block, mod_name, matcher, scopes, cts, overview=False)
        count += verify_sdc_dir(block, mod_name, ir, matcher, scopes, ports, actual, overview=False)
    check(paths, f"{root}: no block IR")
    if tool == "none":
        print("[INFO] --tool none: skipping RTL AST path lookups, running SDC and structural checks.", file=sys.stderr)
    for block in sorted(root.glob("*_overview")):
        if block.resolve() in block_dirs:
            continue
        if not block.is_dir() or not any((block / sub).is_dir() for sub in ("docs", "csr", "rtl", "constraints", "sdc")):
            continue
        stem = "soc_full" if block.name == "soc_overview" else block.name.removesuffix("_overview")
        file = block / "docs" / f"{stem}_ir.yaml"
        check(file.is_file(), f"{block}: missing overview IR {file.name}")
        ir = load_yaml(file.read_text())
        check(isinstance(ir, dict) and ir.get("ir_kind") == "soc_full_crg_ir", f"{file}: invalid overview IR")
        check(ir.get("instances"), f"{file}: missing overview instances")
        ov_stem = file.name.removesuffix("_ir.yaml") + "_crg_filelist"
        ov_entries = filelists(block, ov_stem)
        ov_by_name = {Path(p).name: Path(p) for p in ov_entries if Path(p).is_file()}
        req_mods = sorted({i["rtl_module"] for i in ir["instances"]})
        missing_irs = [rm for rm in req_mods if rm not in block_irs]
        check(
            not missing_irs,
            f"{file}: missing block IR(s) for required module(s): {missing_irs}",
        )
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
        if tool == "verilator":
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
        elif tool == "xrun":
            with tempfile.TemporaryDirectory() as tmp_ov:
                ov_run = subprocess.run(
                    ["xrun", "-sv", "-compile", "-q", "-f", str(block / "rtl" / f"{ov_stem}_abs.f")],
                    cwd=tmp_ov, capture_output=True, text=True, check=False,
                )
                check(not ov_run.returncode, f"{block}/rtl/{ov_stem}_abs.f xrun compile failed:\n{(ov_run.stdout + ov_run.stderr)[:1600]}")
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
        ov_ext = {str(p).strip("/") for p in (ir.get("external_source_pins") or [])}
        if external_pins is not None:
            missing_ext = sorted(ov_ext - external_pins)
            check(
                not missing_ext,
                f"{file}: missing external_source_pins in --external-pins manifest: {missing_ext}",
            )
        else:
            pending_external.update(ov_ext)
        scopes = {x["instance_name"]: x.get("rel_hier_instance", x["hier_instance"]).strip("/")
                  for x in ir["instances"]}
        matcher = None
        if all(paths.get(i["rtl_module"]) is not None for i in ir["instances"]):
            matcher = PathMatcher({f"{hp}/{p}" if hp else p for i in ir["instances"]
                                   for hp in [scopes[i["instance_name"]]] for p in paths[i["rtl_module"]]})
        ports = {a["alias"] for a in ir.get("external_port_aliases", [])}
        cts = {}
        for inst in ir["instances"]:
            bir = block_irs[inst["rtl_module"]]
            cid = inst["instance_name"]
            cts.update(_expected_cts_groups_from_block(bir, cid, scopes[cid]))
            ports.update(p["name"] for p in bir["top_ports"])
        count += verify_constraints_dir(block, stem, matcher, scopes, cts, overview=True)
        count += verify_sdc_dir(block, stem, ir, matcher, scopes, ports, ov_ext, overview=True)
    if pending_external:
        print(
            f"[INFO] Pending external macro pin(s) for top-level integration verification: "
            f"{sorted(pending_external)}",
            file=sys.stderr,
        )
    return len(paths), count


def _load_external_pins_file(path: Path) -> set[str]:
    pins: set[str] = set()
    for ln in path.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        pins.add(s.strip("/"))
    return pins


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--tool",
        choices=("verilator", "xrun", "none"),
        default="verilator",
        help="RTL backend (verilator=lint and AST, xrun=compile, none=skip RTL backend). All modes run Tcl SDC checks.",
    )
    parser.add_argument(
        "--external-pins",
        type=Path,
        default=None,
        help="Optional file listing confirmed top-level external macro pins (one per line; # comments ignored)",
    )
    try:
        ns = parser.parse_args()
        ext_set = _load_external_pins_file(ns.external_pins) if ns.external_pins is not None else None
        print("Verified %d RTL modules, %d lookups" % verify(ns.directory, tool=ns.tool, external_pins=ext_set))
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"ERROR: {exc}")
