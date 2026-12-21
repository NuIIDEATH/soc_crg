"""SystemRDL 2.0 (.rdl) & CSR backend adapter powered by `soc_csr_gen` (`csr_gen`).

Delegates SystemRDL emission, PeakRDL compilation, SystemVerilog APB3-flat regblock RTL,
UVM RAL, C headers, IEEE 1685 IP-XACT, and self-contained offline interactive HTML
generation directly to the external `csr_gen` library
(https://github.com/NuIIDEATH/soc_csr_gen).

CRG-specific CSR semantics (atomic SET/CLR triplets via `singlepulse` + `hwset`/`hwclr`,
cold/warm reset domain separation via `signal cold_arst_n`, RO hardware status registers,
and ECO bit-pinned offsets) are translated from `AnalyzedCrg` into `csr_gen.models.BlockIR`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

import openpyxl

from csr_gen.diagnostics import DiagnosticBag, SourceLoc, SourceMap
from csr_gen.emitter import emit_block_rdl
from csr_gen.models import BlockIR, FieldNode, RegNode, SignalNode
from csr_gen.offline_html import export_html
from csr_gen.rdl_to_excel import convert_rdl_to_excel
from csr_gen.runner import CPUIF_MAP, find_dropped_ipxact_mems, make_compiler
from peakrdl_cheader.exporter import CHeaderExporter
from peakrdl_ipxact import IPXACTExporter
from peakrdl_regblock import RegblockExporter
from peakrdl_uvm import UVMExporter
from systemrdl import RDLCompileError

from .graph import AnalyzedCrg, RegDef
from .script_io import compute_soc_provenance, compute_spec_sha256, get_active_spec_sha256, provenance_context, write_script
from .soc_stitch import StitchedSoc


def has_cold_csr_regs(crg: AnalyzedCrg) -> bool:
    """Return True when this CRG separates writable cold-POR CSRs from a warm APB reset."""
    cfg = crg.spec.config
    has_warm_apb = cfg.apb_rst_name != cfg.por_rst_name
    return has_warm_apb and any(
        r.cold_reset and any(not f.is_ro and f.kind != "RO_ID" for f in r.fields)
        for r in crg.registers
    )


def _regdef_to_csr_nodes(r: RegDef, loc: SourceLoc, use_cold_sig: bool) -> list[RegNode]:
    """Translate one CRG `RegDef` (plus optional `_SET`/`_CLR` atomic strobes) into `csr_gen` `RegNode`s."""
    bind_cold = use_cold_sig and r.cold_reset
    fields: list[FieldNode] = []
    for f in r.fields:
        props: dict[str, str | bool] = {}
        if f.kind == "RO_ID":
            access = "RO_CONST"
            props["sw"] = "r"
            props["hw"] = "na"
            reset_val: int | None = f.reset_val
        elif f.singlepulse:
            access = "W1P"
            props["sw"] = "w"
            props["hw"] = "r"
            props["singlepulse"] = True
            reset_val = f.reset_val
        elif f.is_ro:
            access = "RO"
            props["sw"] = "r"
            props["hw"] = "w"
            reset_val = f.reset_val
        else:
            access = "RW"
            props["sw"] = "rw"
            props["hw"] = "r"
            reset_val = f.reset_val

        if r.has_set_clr and not f.is_ro and not f.singlepulse:
            props["hwset"] = True
            props["hwclr"] = True
        if f.swmod:
            props["swmod"] = True
        if bind_cold and f.kind != "RO_ID" and not f.is_ro:
            props["resetsignal"] = "cold_arst_n"

        fields.append(
            FieldNode(
                loc=loc,
                name=f.field_name,
                msb=f.msb,
                lsb=f.lsb,
                access=access,
                reset_val=reset_val,
                rdl_props=props,
                desc=f.description,
            )
        )

    nodes: list[RegNode] = [
        RegNode(
            loc=loc,
            name=r.name,
            offset=r.offset,
            rdl_props={"name": r.name},
            fields=fields,
            desc=r.description,
        )
    ]

    if r.has_set_clr:
        for suffix, verb, target_prop in (
            ("SET", "set", "hwset"),
            ("CLR", "clear", "hwclr"),
        ):
            strobe_fields: list[FieldNode] = []
            for f in r.fields:
                sprops: dict[str, str | bool] = {
                    "sw": "w",
                    "hw": "r",
                    "singlepulse": True,
                }
                if bind_cold:
                    sprops["resetsignal"] = "cold_arst_n"
                strobe_fields.append(
                    FieldNode(
                        loc=loc,
                        name=f.field_name,
                        msb=f.msb,
                        lsb=f.lsb,
                        access="W1P",
                        reset_val=0,
                        rdl_props=sprops,
                        desc=f"Write 1 to atomically {verb} {f.field_name}",
                    )
                )
            nodes.append(
                RegNode(
                    loc=loc,
                    name=f"{r.name}_{suffix}",
                    offset=r.offset + (4 if suffix == "SET" else 8),
                    rdl_props={"name": f"{r.name}_{suffix}"},
                    fields=strobe_fields,
                    desc=(
                        f"Atomic Write-1-to-{verb.capitalize()} strobe for {r.name} "
                        f"(drives primary {target_prop}; PeakRDL-regblock native)"
                    ),
                )
            )

    return nodes


def crg_to_csr_block_ir(crg: AnalyzedCrg) -> BlockIR:
    """Convert an `AnalyzedCrg` into a `csr_gen.models.BlockIR` for `soc_csr_gen`."""
    cfg = crg.spec.config
    mod_csr = f"{cfg.module_name}_csr"
    src_label = Path(crg.spec.source_file).name if crg.spec.source_file else f"{mod_csr}.rdl"
    loc = SourceLoc(file=src_label, row=1)
    use_cold = has_cold_csr_regs(crg)

    children: list[SignalNode | RegNode] = []
    if use_cold:
        children.append(
            SignalNode(
                loc=loc,
                name="cold_arst_n",
                props={"activelow": True, "async": True},
                desc="Dedicated cold-POR reset signal for RST_MASK / RST_CAUSE / AON / DBG CSRs",
            )
        )
    for r in crg.registers:
        children.extend(_regdef_to_csr_nodes(r, loc, use_cold))

    base_desc = (
        f"base={cfg.apb_base_addr}"
        if cfg.apb_base_addr_explicit
        else f"base={cfg.apb_base_addr} [SoC-managed]"
    )
    return BlockIR(
        loc=loc,
        name=mod_csr,
        desc=(
            f"Auto-generated CRG CSR ({cfg.module_name}, {cfg.crg_role}/{cfg.subsys_name}, "
            f"{base_desc}, cpuif={cfg.csr_cpuif}) with atomic SET/CLR strobes and hardware status"
        ),
        regwidth=cfg.apb_data_width,
        reset_name="",
        reset_style="async_low",
        cpuif=cfg.csr_cpuif,
        err_if_bad_addr=True,
        err_if_bad_rw=True,
        children=children,
    )


def generate_systemrdl(crg: AnalyzedCrg) -> str:
    """Emit SystemRDL 2.0 text for `crg` via `csr_gen.emitter.emit_block_rdl`."""
    block = crg_to_csr_block_ir(crg)
    rdl_text, _ = emit_block_rdl(block)
    return rdl_text + ("\n" if not rdl_text.endswith("\n") else "")


def generate_peakrdl_script(crg: AnalyzedCrg) -> str:
    """Emit standalone shell script to rebuild CSR artifacts offline via PeakRDL CLI."""
    cfg = crg.spec.config
    mod = cfg.module_name
    mod_csr = f"{mod}_csr"
    aw_flag = f" --addr-width {cfg.apb_addr_width}" if cfg.csr_cpuif == "axi4-lite-flat" else ""
    py_manifest = (
        "import hashlib, json, pathlib, sys; "
        "rdl_p, sv_p, pkg_p, out_p, cpuif, aw = sys.argv[1:7]; "
        "rdl_norm = '\\n'.join(ln for ln in pathlib.Path(rdl_p).read_text(encoding='utf-8').splitlines() if not ln.lstrip().startswith('// @src:')) + '\\n'; "
        "p = {"
        "'rdl_sha256': hashlib.sha256(rdl_norm.encode('utf-8')).hexdigest(), "
        "'csr_sv_sha256': hashlib.sha256(pathlib.Path(sv_p).read_bytes()).hexdigest(), "
        "'csr_pkg_sha256': hashlib.sha256(pathlib.Path(pkg_p).read_bytes()).hexdigest(), "
        "'cpuif': cpuif, 'apb_addr_width': int(aw), "
        "'err_if_bad_addr': True, 'err_if_bad_rw': True, 'default_reset': 'arst_n'"
        "}; "
        "p['manifest_sha256'] = hashlib.sha256(json.dumps(p, sort_keys=True).encode('utf-8')).hexdigest(); "
        "pathlib.Path(out_p).write_text(json.dumps(p, indent=2, sort_keys=True) + '\\n', encoding='utf-8')"
    )
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            f"# Rebuild CSR RTL, UVM RAL, C Header, IP-XACT & HTML docs for {mod} (also automated via soc_csr_gen)",
            "set -euo pipefail",
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
            f'RDL_FILE="${{SCRIPT_DIR}}/{mod_csr}.rdl"',
            f'MANIFEST_FILE="${{SCRIPT_DIR}}/../rtl/{mod_csr}.manifest.json"',
            'mkdir -p "${SCRIPT_DIR}/../rtl" "${SCRIPT_DIR}/../docs"',
            'rm -f "${MANIFEST_FILE}"',
            "",
            f'peakrdl regblock "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../rtl" --cpuif {cfg.csr_cpuif}{aw_flag} --default-reset arst_n --err-if-bad-addr --err-if-bad-rw',
            f'for sv in "${{SCRIPT_DIR}}/../rtl/{mod_csr}"{{_pkg,}}.sv; do',
            '    if ! head -n 5 "$sv" | grep -q \'`timescale\'; then',
            '        { echo \'`timescale 1ns/1ps\'; cat "$sv"; } > "$sv.tmp"',
            '        mv "$sv.tmp" "$sv"',
            '    fi',
            "done",
            f'python3 -c "{py_manifest}" "${{RDL_FILE}}" "${{SCRIPT_DIR}}/../rtl/{mod_csr}.sv" "${{SCRIPT_DIR}}/../rtl/{mod_csr}_pkg.sv" "${{MANIFEST_FILE}}" "{cfg.csr_cpuif}" "{cfg.apb_addr_width}"',
            f'peakrdl uvm "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{mod_csr}_ral_pkg.sv"',
            f'peakrdl c-header "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{mod_csr}_regs.h"',
            'peakrdl html "${RDL_FILE}" -o "${SCRIPT_DIR}/../docs/csr_html"',
            f'if peakrdl ip-xact --help >/dev/null 2>&1; then peakrdl ip-xact "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{mod_csr}.xml"; fi',
            f'echo "[OK] PeakRDL outputs generated for {mod_csr}."',
            "",
        ]
    )


def _resolve_peakrdl_env() -> dict[str, str] | None:
    """Return environment dict when `csr_gen` + PeakRDL Python backends (or `peakrdl` CLI) are available."""
    if shutil.which("peakrdl"):
        return os.environ.copy()
    candidates = [
        Path(sys.executable).resolve().parent,
        Path(__file__).resolve().parents[1] / ".venv" / "bin",
        Path(__file__).resolve().parents[2] / ".venv" / "bin",
    ]
    for bin_dir in candidates:
        if (bin_dir / "peakrdl").is_file():
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
            return env
    # In-process csr_gen + PeakRDL Python API is already imported above
    return os.environ.copy()


def _normalize_rdl_for_hash(rdl_text: str) -> str:
    """Strip location-only `// @src:` comments so moving an identical spec does not alter the digest."""
    return "\n".join(
        ln for ln in rdl_text.splitlines() if not ln.lstrip().startswith("// @src:")
    ) + "\n"


def compute_csr_manifest(
    rdl_text: str,
    *,
    cpuif: str,
    apb_addr_width: int,
    csr_sv_bytes: bytes | None = None,
    csr_pkg_bytes: bytes | None = None,
    err_if_bad_addr: bool = True,
    err_if_bad_rw: bool = True,
) -> dict[str, object]:
    """Compute a deterministic input + output digest for PeakRDL CSR RTL freshness checks."""
    payload: dict[str, object] = {
        "rdl_sha256": hashlib.sha256(_normalize_rdl_for_hash(rdl_text).encode("utf-8")).hexdigest(),
        "cpuif": cpuif,
        "apb_addr_width": int(apb_addr_width),
        "err_if_bad_addr": bool(err_if_bad_addr),
        "err_if_bad_rw": bool(err_if_bad_rw),
        "default_reset": "arst_n",
    }
    if csr_sv_bytes is not None:
        payload["csr_sv_sha256"] = hashlib.sha256(csr_sv_bytes).hexdigest()
    if csr_pkg_bytes is not None:
        payload["csr_pkg_sha256"] = hashlib.sha256(csr_pkg_bytes).hexdigest()
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    payload["manifest_sha256"] = digest
    return payload


def _prepend_timescale(sv_path: Path) -> None:
    if not sv_path.is_file():
        return
    txt = sv_path.read_text(encoding="utf-8")
    if not txt.lstrip().startswith("`timescale"):
        sv_path.write_text("`timescale 1ns/1ps\n" + txt, encoding="utf-8")


def _export_block_via_csr_gen(
    block: BlockIR,
    rdl_path: Path,
    rtl_dir: Path,
    docs_dir: Path,
    *,
    apb_addr_width: int = 12,
) -> list[Path]:
    """Compile `rdl_path` and export RTL, UVM RAL, C Header, offline HTML, and IP-XACT via `csr_gen`."""
    bag = DiagnosticBag()
    source_map = SourceMap()
    source_map.register_file(rdl_path, rdl_path.read_text(encoding="utf-8"))
    rdlc = make_compiler(bag, source_map)
    try:
        rdlc.compile_file(str(rdl_path), incl_search_paths=[str(rdl_path.parent)])
        root = rdlc.elaborate(top_def_name=block.name)
    except RDLCompileError as exc:
        msgs = "; ".join(d.message for d in bag.items) or str(exc)
        raise RuntimeError(f"csr_gen/SystemRDL compile failed for {block.name}: {msgs}") from exc

    rtl_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    export_kwargs: dict[str, object] = {
        "cpuif_cls": CPUIF_MAP[block.cpuif],
        "err_if_bad_addr": block.err_if_bad_addr,
        "err_if_bad_rw": block.err_if_bad_rw,
        "retime_read_response": False,
        "generate_hwif_report": True,
        "module_name": block.name,
        "default_reset_activelow": True,
        "default_reset_async": True,
    }
    if block.cpuif == "axi4-lite-flat":
        export_kwargs["address_width"] = apb_addr_width
    manifest_p = rtl_dir / f"{block.name}.manifest.json"
    manifest_p.unlink(missing_ok=True)
    RegblockExporter().export(root, str(rtl_dir), **export_kwargs)
    csr_pkg_p = rtl_dir / f"{block.name}_pkg.sv"
    csr_sv_p = rtl_dir / f"{block.name}.sv"
    _prepend_timescale(csr_pkg_p)
    _prepend_timescale(csr_sv_p)

    manifest = compute_csr_manifest(
        rdl_path.read_text(encoding="utf-8"),
        cpuif=block.cpuif,
        apb_addr_width=apb_addr_width,
        csr_sv_bytes=csr_sv_p.read_bytes(),
        csr_pkg_bytes=csr_pkg_p.read_bytes(),
        err_if_bad_addr=block.err_if_bad_addr,
        err_if_bad_rw=block.err_if_bad_rw,
    )
    manifest_p.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    ral_p = docs_dir / f"{block.name}_ral_pkg.sv"
    UVMExporter().export(root, str(ral_p), reuse_class_definitions=True)

    cheader_p = docs_dir / f"{block.name}_regs.h"
    CHeaderExporter().export(root, str(cheader_p))

    html_dir = docs_dir / "csr_html"
    export_html(root, html_dir)

    xml_p = docs_dir / f"{block.name}.xml"
    find_dropped_ipxact_mems(root.top)
    IPXACTExporter().export(root, str(xml_p))

    print(f"[OK] PeakRDL outputs generated for {block.name}.")
    return [
        rtl_dir / f"{block.name}_pkg.sv",
        rtl_dir / f"{block.name}.sv",
        rtl_dir / f"{block.name}_hwif.rpt",
        ral_p,
        cheader_p,
        html_dir / "index.html",
        xml_p,
    ]


def write_rdl_files(crg: AnalyzedCrg, out_dir: Path, run_peakrdl: bool = False) -> list[Path]:
    """Write SystemRDL 2.0 (.rdl), styled CSR Excel (.xlsx) via `csr_gen`, and build script;
    optionally run in-process `csr_gen` PeakRDL backends.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sha = get_active_spec_sha256() or compute_spec_sha256(getattr(crg.spec, "source_file", ""))
    block = crg_to_csr_block_ir(crg)
    p_rdl = out_dir / f"{block.name}.rdl"
    emit_block_rdl(block, p_rdl)
    rdl_body = p_rdl.read_text(encoding="utf-8").rstrip("\n") + "\n"
    if sha:
        rdl_body = f"// Spec-SHA256 : {sha}\n" + rdl_body
    p_rdl.write_text(rdl_body, encoding="utf-8")

    p_xlsx = out_dir / f"{block.name}.xlsx"
    rc_x, bag_x, _ = convert_rdl_to_excel(
        p_rdl,
        p_xlsx,
        top_name=block.name,
        sheet_type="block",
        cpuif=block.cpuif,
        overwrite=True,
    )
    if rc_x != 0:
        msgs = "; ".join(d.message for d in bag_x.errors) or f"exit {rc_x}"
        raise RuntimeError(f"csr_gen RDL->Excel export failed for {block.name}: {msgs}")

    p_sh = out_dir / "gen_csr.sh"
    with provenance_context(sha):
        write_script(p_sh, generate_peakrdl_script(crg))
    p_sh.chmod(0o755)

    written = [p_rdl, p_xlsx, p_sh]

    if run_peakrdl:
        _export_block_via_csr_gen(
            block,
            p_rdl,
            rtl_dir=out_dir.parent / "rtl",
            docs_dir=out_dir.parent / "docs",
            apb_addr_width=crg.spec.config.apb_addr_width,
        )

    return written


def generate_full_soc_rdl(
    soc: StitchedSoc,
    out_dir: Path | None = None,
    csr_dirs: dict[str, Path] | None = None,
) -> str:
    """Generate unified SystemRDL 2.0 (`soc_crg_top.rdl` or `<scope>_crg_top.rdl`) aggregating all CRG instances
    at their exact APB base addresses (supports N instances sharing 1 deduplicated RTL/RDL type).
    """
    top_name = f"{soc.scope_name}_crg_top" if soc.is_partial else "soc_crg_top"
    unique_mods: list[str] = []
    for c in soc.crgs:
        m = c.spec.config.module_name
        if m not in unique_mods:
            unique_mods.append(m)

    ordered_insts = sorted(
        soc.crgs,
        key=lambda c: int(c.spec.config.apb_base_addr.replace("_", ""), 0),
    )

    lines: list[str] = [
        "//==============================================================================",
        f"// File        : {top_name}.rdl",
        f"// Scope       : Aggregated CRG SystemRDL 2.0 Top Address Map ({soc.scope_name})",
        f"// Instances   : {len(soc.crgs)} CRG instance(s) from {len(unique_mods)} unique RTL/RDL module(s)",
        "// Standard    : Accellera SystemRDL 2.0 (100% PeakRDL / soc_csr_gen Compatible)",
        "// AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "//==============================================================================",
        "",
    ]
    base_dir = (out_dir or Path("soc_overview/csr")).resolve()
    for m in unique_mods:
        folder = (csr_dirs or {}).get(m, base_dir.parent.parent / m / "csr")
        inc = Path(os.path.relpath(folder / f"{m}_csr.rdl", base_dir)).as_posix()
        lines.append(f'`include "{inc}"')
    lines.extend(
        [
            "",
            f"addrmap {top_name} {{",
            f'    name = "{top_name} Address Map";',
            f'    desc = "Aggregated CRG CSR map across {len(soc.crgs)} CRG instance(s) ({len(unique_mods)} unique RTL module(s))";',
            "",
            "    default regwidth = 32;",
            "    default accesswidth = 32;",
            "",
        ]
    )
    end = 0
    for c in ordered_insts:
        cfg = c.spec.config
        base_int = int(cfg.apb_base_addr.replace("_", ""), 0)
        if base_int < end:
            raise ValueError(f"APB Overlap at {cfg.crg_id}")
        end = base_int + (1 << cfg.apb_addr_width)
        inst_id = cfg.crg_id
        mod_csr = f"{cfg.module_name}_csr"
        lines.append(
            f"    // {inst_id} ({cfg.crg_role}/{cfg.subsys_name}) | RTL: {cfg.module_name} | Hier: {cfg.hier_instance}"
        )
        lines.append(f"    {mod_csr} {inst_id} @ 0x{base_int:08X};")
        lines.append("")

    lines.append("};")
    lines.append("")
    return "\n".join(lines)


def _build_soc_header_base_guard_text(soc: StitchedSoc) -> str:
    """Build C11 instance macros matching PeakRDL's exact case-preserving dereferenced object
    syntax (`#define <inst> (*(volatile <mod>_csr_t *)0x<base>UL)`), keeping explicit instances
    identical to full-explicit mode and gating SoC-managed placeholder instances behind
    `#ifdef CRG_USE_PLACEHOLDER_BASES`.
    """
    explicit_lines: list[str] = []
    placeholder_lines: list[str] = []
    seen_macros: set[str] = set()
    for c in soc.crgs:
        cfg = c.spec.config
        inst_id = cfg.crg_id
        if inst_id in seen_macros:
            raise ValueError(f"Duplicate C header macro name '{inst_id}' in SoC CRG header")
        seen_macros.add(inst_id)
        mod_csr = f"{cfg.module_name}_csr"
        base_int = int(cfg.apb_base_addr.replace("_", ""), 0)
        line = f"#define {inst_id} (*(volatile {mod_csr}_t *)0x{base_int:08x}UL)"
        if cfg.apb_base_addr_explicit:
            explicit_lines.append(line)
        else:
            placeholder_lines.append(line)

    extra: list[str] = [
        "",
        "/* CRG Base Address Policy: SoC-managed instances do NOT emit unconditional volatile instances.",
        " * Supply final SoC base addresses from your top-level map header, or define",
        " * CRG_USE_PLACEHOLDER_BASES before including this header for bring-up prototyping. */",
    ]
    if explicit_lines:
        extra.extend(["// Instances (explicitly assigned base addresses)", *explicit_lines, ""])
    if placeholder_lines:
        extra.extend([
            "#ifdef CRG_USE_PLACEHOLDER_BASES",
            *placeholder_lines,
            "#endif /* CRG_USE_PLACEHOLDER_BASES */",
            "",
        ])
    return "\n".join(extra) + "\n"


def _append_soc_header_base_guards(cheader_p: Path, soc: StitchedSoc) -> None:
    guard_txt = _build_soc_header_base_guard_text(soc)
    txt = cheader_p.read_text(encoding="utf-8")
    marker = "#ifdef __cplusplus"
    idx = txt.rfind(marker)
    if idx == -1:
        idx = txt.rfind("#endif")
    if idx != -1:
        cheader_p.write_text(txt[:idx] + guard_txt + "\n" + txt[idx:], encoding="utf-8")
    else:
        cheader_p.write_text(txt + guard_txt, encoding="utf-8")


def compute_soc_csr_manifest(
    rdl_text: str,
    *,
    included_rdls: dict[str, str],
    instances: list[dict[str, object]],
    regs_h_bytes: bytes | None = None,
    ral_sv_bytes: bytes | None = None,
) -> dict[str, object]:
    """Compute a deterministic input + output digest for full-chip aggregated CSR deliverables."""
    norm_insts = sorted(
        [
            [
                str(it["instance_name"]),
                str(it["rtl_module"]),
                int(str(it["apb_base_addr"]).replace("_", ""), 0),
                int(it["apb_addr_width"]),
                bool(it.get("apb_base_addr_explicit", True)),
            ]
            for it in instances
        ]
    )
    payload: dict[str, object] = {
        "rdl_sha256": hashlib.sha256(_normalize_rdl_for_hash(rdl_text).encode("utf-8")).hexdigest(),
        "included_rdls": {
            k: hashlib.sha256(_normalize_rdl_for_hash(v).encode("utf-8")).hexdigest()
            for k, v in sorted(included_rdls.items())
        },
        "instances": norm_insts,
    }
    if regs_h_bytes is not None:
        payload["regs_h_sha256"] = hashlib.sha256(regs_h_bytes).hexdigest()
    if ral_sv_bytes is not None:
        payload["ral_sv_sha256"] = hashlib.sha256(ral_sv_bytes).hexdigest()
    payload["manifest_sha256"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return payload


def _soc_manifest_inputs(
    soc: StitchedSoc,
    rdl_path: Path,
    csr_dirs: dict[str, Path] | None = None,
) -> tuple[dict[str, str], list[dict[str, object]]]:
    included: dict[str, str] = {}
    inc_by_mod: dict[str, Path] = {}
    if rdl_path.is_file():
        for ln in rdl_path.read_text(encoding="utf-8").splitlines():
            m_inc = re.match(r'^\s*`include\s+"([^"]+)"', ln)
            if m_inc:
                cand = (rdl_path.parent / m_inc.group(1)).resolve()
                if cand.name.endswith("_csr.rdl"):
                    inc_by_mod[cand.name.removesuffix("_csr.rdl")] = cand
    for c in soc.crgs:
        mod = c.spec.config.module_name
        if mod in included:
            continue
        if csr_dirs and mod in csr_dirs:
            inc_p = (csr_dirs[mod] / f"{mod}_csr.rdl").resolve()
        elif mod in inc_by_mod:
            inc_p = inc_by_mod[mod]
        else:
            inc_p = (rdl_path.parent / ".." / ".." / mod / "csr" / f"{mod}_csr.rdl").resolve()
        if inc_p.is_file():
            included[mod] = inc_p.read_text(encoding="utf-8")
    insts = [
        {
            "instance_name": c.spec.config.crg_id,
            "rtl_module": c.spec.config.module_name,
            "apb_base_addr": c.spec.config.apb_base_addr,
            "apb_addr_width": c.spec.config.apb_addr_width,
            "apb_base_addr_explicit": c.spec.config.apb_base_addr_explicit,
        }
        for c in soc.crgs
    ]
    return included, insts


def generate_full_soc_peakrdl_script(
    top_name: str = "soc_crg_top",
    *,
    all_explicit: bool = True,
    soc: StitchedSoc | None = None,
) -> str:
    inst_flag = " --instantiate" if all_explicit else ""
    lines = [
        "#!/usr/bin/env bash",
        "# Generate chip-wide Firmware C Header (--explode-top avoids 1 GiB padded struct!), UVM RAL & HTML docs",
        "set -euo pipefail",
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
        f'RDL_FILE="${{SCRIPT_DIR}}/{top_name}.rdl"',
        f'MANIFEST_FILE="${{SCRIPT_DIR}}/../docs/{top_name}.manifest.json"',
        'mkdir -p "${SCRIPT_DIR}/../docs"',
        'rm -f "${MANIFEST_FILE}"',
        "",
        f'peakrdl uvm "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{top_name}_ral_pkg.sv"',
        f'peakrdl c-header "${{RDL_FILE}}" --explode-top{inst_flag} -o "${{SCRIPT_DIR}}/../docs/{top_name}_regs.h"',
    ]
    if not all_explicit and soc is not None:
        guard_json = json.dumps(_build_soc_header_base_guard_text(soc))
        lines.append(
            f"python3 -c 'import json, pathlib, sys; p = pathlib.Path(sys.argv[1]); "
            f"g = json.loads(sys.argv[2]); t = p.read_text(encoding=\"utf-8\"); "
            f"i = t.rfind(\"#ifdef __cplusplus\"); i = i if i != -1 else t.rfind(\"#endif\"); "
            f"p.write_text((t[:i] + g + \"\\n\" + t[i:]) if i != -1 else (t + g), encoding=\"utf-8\")' "
            f'"${{SCRIPT_DIR}}/../docs/{top_name}_regs.h" \'{guard_json}\''
        )
    if soc is not None:
        insts_json = json.dumps(
            sorted(
                [
                    [
                        c.spec.config.crg_id,
                        c.spec.config.module_name,
                        int(c.spec.config.apb_base_addr.replace("_", ""), 0),
                        int(c.spec.config.apb_addr_width),
                        bool(c.spec.config.apb_base_addr_explicit),
                    ]
                    for c in soc.crgs
                ]
            )
        )
        mods_json = json.dumps(sorted({c.spec.config.module_name for c in soc.crgs}))
        lines.append(
            "python3 -c 'import hashlib, json, pathlib, re, sys; "
            "rdl_p, hdr_p, ral_p, out_p, insts_s, mods_s = sys.argv[1:7]; "
            "norm = lambda s: \"\\n\".join(ln for ln in s.splitlines() if not ln.lstrip().startswith(\"// @src:\")) + \"\\n\"; "
            "rdl_txt = pathlib.Path(rdl_p).read_text(encoding=\"utf-8\"); "
            "rdl_dir = pathlib.Path(rdl_p).parent; "
            "inc_map = {p.name.removesuffix(\"_csr.rdl\"): p for m in re.finditer(r\"(?m)^\\s*`include\\s+\\\"([^\\\"]+)\\\"\", rdl_txt) for p in [(rdl_dir / m.group(1)).resolve()] if p.name.endswith(\"_csr.rdl\")}; "
            "inc = {}; "
            "[inc.__setitem__(m, hashlib.sha256(norm(p.read_text(encoding=\"utf-8\")).encode(\"utf-8\")).hexdigest()) "
            "for m in json.loads(mods_s) for p in [inc_map.get(m, (rdl_dir / \"../..\" / m / \"csr\" / f\"{m}_csr.rdl\").resolve())] if p.is_file()]; "
            "p = {\"rdl_sha256\": hashlib.sha256(norm(rdl_txt).encode(\"utf-8\")).hexdigest(), "
            "\"included_rdls\": inc, \"instances\": json.loads(insts_s), "
            "\"regs_h_sha256\": hashlib.sha256(pathlib.Path(hdr_p).read_bytes()).hexdigest(), "
            "\"ral_sv_sha256\": hashlib.sha256(pathlib.Path(ral_p).read_bytes()).hexdigest()}; "
            "p[\"manifest_sha256\"] = hashlib.sha256(json.dumps(p, sort_keys=True).encode(\"utf-8\")).hexdigest(); "
            "pathlib.Path(out_p).write_text(json.dumps(p, indent=2, sort_keys=True) + \"\\n\", encoding=\"utf-8\")' "
            f'"${{RDL_FILE}}" "${{SCRIPT_DIR}}/../docs/{top_name}_regs.h" "${{SCRIPT_DIR}}/../docs/{top_name}_ral_pkg.sv" "${{MANIFEST_FILE}}" \'{insts_json}\' \'{mods_json}\''
        )
    lines.extend([
        f'peakrdl html "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{top_name}_csr_html"',
        f'if peakrdl ip-xact --help >/dev/null 2>&1; then peakrdl ip-xact "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{top_name}.xml"; fi',
        f'echo "[OK] PeakRDL outputs generated for {top_name}."',
        "",
    ])
    return "\n".join(lines)


def _export_full_soc_via_csr_gen(
    top_name: str,
    rdl_path: Path,
    docs_dir: Path,
    *,
    soc: StitchedSoc | None = None,
    csr_dirs: dict[str, Path] | None = None,
) -> list[Path]:
    """Compile aggregated top RDL and export UVM RAL, exploded C Header, offline HTML, and IP-XACT via `csr_gen`."""
    bag = DiagnosticBag()
    source_map = SourceMap()
    source_map.register_file(rdl_path, rdl_path.read_text(encoding="utf-8"))
    rdlc = make_compiler(bag, source_map)
    try:
        rdlc.compile_file(str(rdl_path), incl_search_paths=[str(rdl_path.parent)])
        root = rdlc.elaborate(top_def_name=top_name)
    except RDLCompileError as exc:
        msgs = "; ".join(d.message for d in bag.items) or str(exc)
        raise RuntimeError(f"csr_gen/SystemRDL compile failed for {top_name}: {msgs}") from exc

    docs_dir.mkdir(parents=True, exist_ok=True)
    manifest_p = docs_dir / f"{top_name}.manifest.json"
    manifest_p.unlink(missing_ok=True)

    ral_p = docs_dir / f"{top_name}_ral_pkg.sv"
    UVMExporter().export(root, str(ral_p), reuse_class_definitions=True)

    all_explicit = True if soc is None else all(c.spec.config.apb_base_addr_explicit for c in soc.crgs)
    cheader_p = docs_dir / f"{top_name}_regs.h"
    CHeaderExporter().export(root, str(cheader_p), explode_top=True, instantiate=all_explicit)
    if soc is not None and not all_explicit:
        _append_soc_header_base_guards(cheader_p, soc)

    if soc is not None:
        inc_rdls, inst_meta = _soc_manifest_inputs(soc, rdl_path, csr_dirs=csr_dirs)
        manifest = compute_soc_csr_manifest(
            rdl_path.read_text(encoding="utf-8"),
            included_rdls=inc_rdls,
            instances=inst_meta,
            regs_h_bytes=cheader_p.read_bytes(),
            ral_sv_bytes=ral_p.read_bytes(),
        )
        manifest_p.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    html_dir = docs_dir / f"{top_name}_csr_html"
    export_html(root, html_dir)

    xml_p = docs_dir / f"{top_name}.xml"
    find_dropped_ipxact_mems(root.top)
    IPXACTExporter().export(root, str(xml_p))

    print(f"[OK] PeakRDL outputs generated for {top_name}.")
    return [ral_p, cheader_p, html_dir / "index.html", xml_p]


def write_full_soc_rdl(
    soc: StitchedSoc,
    out_dir: Path,
    run_peakrdl: bool = False,
    *,
    csr_dirs: dict[str, Path] | None = None,
) -> list[Path]:
    """Write aggregated `<scope>_crg_top.rdl` (or `soc_crg_top.rdl`) and optionally export via `csr_gen`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    top_name = f"{soc.scope_name}_crg_top" if soc.is_partial else "soc_crg_top"
    rdl_name = f"{top_name}.rdl"
    sh_name = f"gen_{soc.scope_name}_csr.sh" if soc.is_partial else "gen_soc_csr.sh"
    p_rdl = out_dir / rdl_name
    soc_sha = get_active_spec_sha256() or compute_soc_provenance(soc.crgs)[0]
    soc_rdl = generate_full_soc_rdl(soc, out_dir, csr_dirs)
    if soc_sha:
        soc_rdl = f"// Spec-SHA256 : {soc_sha}\n" + soc_rdl
    p_rdl.write_text(soc_rdl, encoding="utf-8")

    p_xlsx = out_dir / f"{top_name}.xlsx"
    rc_x, bag_x, _ = convert_rdl_to_excel(
        p_rdl,
        p_xlsx,
        top_name=top_name,
        sheet_type="map",
        include_dirs=[str(out_dir)],
        overwrite=True,
    )
    if rc_x != 0:
        msgs = "; ".join(d.message for d in bag_x.errors) or f"exit {rc_x}"
        raise RuntimeError(f"csr_gen Map RDL->Excel export failed for {top_name}: {msgs}")

    # Patch Map Excel WindowSize to full reserved 2^apb_addr_width aperture (not shrunk reg span)
    # and preserve occupied register span in Desc so upper-level SoC Map allocators never overlap.
    win_by_inst = {
        c.spec.config.crg_id: (1 << c.spec.config.apb_addr_width)
        for c in soc.crgs
    }
    wb = openpyxl.load_workbook(p_xlsx)
    try:
        ws = wb.active
        hdr_row = None
        col_idx: dict[str, int] = {}
        for r_i in range(1, min(ws.max_row, 20) + 1):
            vals = [ws.cell(r_i, c_i).value for c_i in range(1, ws.max_column + 1)]
            if "InstName" in vals and "WindowSize" in vals:
                hdr_row = r_i
                col_idx = {str(v): i + 1 for i, v in enumerate(vals) if v is not None}
                break
        if hdr_row is not None:
            inst_c = col_idx["InstName"]
            win_c = col_idx["WindowSize"]
            desc_c = col_idx.get("Desc")
            for r_i in range(hdr_row + 1, ws.max_row + 1):
                iname = ws.cell(r_i, inst_c).value
                if iname in win_by_inst:
                    occ = ws.cell(r_i, win_c).value
                    ws.cell(r_i, win_c).value = f"0x{win_by_inst[iname]:X}"
                    if desc_c is not None and occ:
                        cur_desc = str(ws.cell(r_i, desc_c).value or "")
                        if "reg_span=" not in cur_desc:
                            ws.cell(r_i, desc_c).value = f"{cur_desc} [reg_span={occ}]".strip()
            tmp_xlsx = p_xlsx.with_suffix(".xlsx.tmp")
            try:
                wb.save(tmp_xlsx)
                tmp_xlsx.replace(p_xlsx)
            except Exception:
                tmp_xlsx.unlink(missing_ok=True)
                raise
    finally:
        wb.close()

    all_explicit = all(c.spec.config.apb_base_addr_explicit for c in soc.crgs)
    p_sh = out_dir / sh_name
    with provenance_context(soc_sha):
        write_script(p_sh, generate_full_soc_peakrdl_script(top_name=top_name, all_explicit=all_explicit, soc=soc))
    p_sh.chmod(0o755)

    written = [p_rdl, p_xlsx, p_sh]
    if run_peakrdl:
        _export_full_soc_via_csr_gen(
            top_name,
            p_rdl,
            docs_dir=out_dir.parent / "docs",
            soc=soc,
            csr_dirs=csr_dirs,
        )
    return written
