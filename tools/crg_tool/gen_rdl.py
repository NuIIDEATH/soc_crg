"""SystemRDL 2.0 (.rdl) CSR generator for open-source PeakRDL toolchain.

Generates 100% PeakRDL-regblock-compatible SystemRDL 2.0 definitions featuring:
  - Lock-free atomic SET/CLR register triplets for multi-core CLK_EN and SW_RST
    updates using PeakRDL-native `singlepulse` `_SET`/`_CLR` strobe registers
    wired to `hwset`/`hwclr` on the primary register.
  - Multi-reset cold/warm domain separation via SystemRDL `signal cold_arst_n`
    so `RST_MASK`, `RST_CAUSE*`, and AON/PMU/DBG CSRs survive warm resets
    (eliminates combinational reset feedback loops!).
  - Full read-only hardware status feedback (`PLL_STATUS`, `MUX_STATUS_*`,
    `DIV_STATUS_*`, `SYNC_DIV_CTRL_*`, `CBC_STATUS`, `RST_CAUSE`).
  - Explicit @ 0xXXXX byte offsets (supports pinned reg_offset for ECO stability).
  - Ready-to-run PeakRDL build scripts (`--err-if-bad-addr --err-if-bad-rw`,
    `--explode-top` for flat chip-wide C headers, UVM RAL, IP-XACT & HTML docs).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .script_io import write_script
from .graph import AnalyzedCrg, RegDef
from .soc_stitch import StitchedSoc


def _rdl_str(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _fmt_rdl_reset(width: int, val: int, is_hex: bool = False) -> str:
    if is_hex:
        return f"{width}'h{val:X}"
    return f"{width}'d{val}"


def has_cold_csr_regs(crg: AnalyzedCrg) -> bool:
    """Return True when this CRG separates writable cold-POR CSRs from a warm APB reset."""
    cfg = crg.spec.config
    has_warm_apb = cfg.apb_rst_name != cfg.por_rst_name
    return has_warm_apb and any(
        r.cold_reset and any(not f.is_ro and f.kind != "RO_ID" for f in r.fields)
        for r in crg.registers
    )


def _emit_register(r: RegDef, use_cold_sig: bool) -> list[str]:
    lines: list[str] = []
    bind_cold = use_cold_sig and r.cold_reset
    lines.append("    reg {")
    lines.append(f'        name = "{r.name}";')
    lines.append(f'        desc = "{_rdl_str(r.description)}";')
    for f in r.fields:
        if f.kind == "RO_ID":
            sw_hw = "sw = r; hw = na;"
            rst_s = _fmt_rdl_reset(f.width, f.reset_val, is_hex=True)
        elif f.singlepulse:
            sw_hw = "sw = w; hw = r; singlepulse = true;"
            rst_s = _fmt_rdl_reset(f.width, f.reset_val)
        elif f.is_ro:
            sw_hw = "sw = r; hw = w;"
            rst_s = _fmt_rdl_reset(f.width, f.reset_val)
        else:
            sw_hw = "sw = rw; hw = r;"
            rst_s = _fmt_rdl_reset(f.width, f.reset_val)

        lines.append("        field {")
        lines.append(f"            {sw_hw}")
        if r.has_set_clr and not f.is_ro and not f.singlepulse:
            lines.append("            hwset = true;")
            lines.append("            hwclr = true;")
        if f.swmod:
            lines.append("            swmod = true;")
        if f.kind == "RO_ID" or not f.is_ro:
            lines.append(f"            reset = {rst_s};")
            if bind_cold and f.kind != "RO_ID":
                lines.append("            resetsignal = cold_arst_n;")
        lines.append(f'            desc = "{_rdl_str(f.description)}";')
        lines.append(f"        }} {f.field_name}[{f.msb}:{f.lsb}];")
    lines.append(f"    }} {r.name} @ 0x{r.offset:04X};")

    if r.has_set_clr:
        lines.append("")
        lines.append("    reg {")
        lines.append(f'        name = "{r.name}_SET";')
        lines.append(
            f'        desc = "Atomic Write-1-to-Set (W1S) strobe for {r.name} (drives primary hwset; PeakRDL-regblock native)";'
        )
        for f in r.fields:
            lines.append("        field {")
            lines.append("            sw = w; hw = r; singlepulse = true;")
            lines.append(f"            reset = {_fmt_rdl_reset(f.width, 0)};")
            if bind_cold:
                lines.append("            resetsignal = cold_arst_n;")
            lines.append(f'            desc = "Write 1 to atomically set {f.field_name}";')
            lines.append(f"        }} {f.field_name}[{f.msb}:{f.lsb}];")
        lines.append(f"    }} {r.name}_SET @ 0x{r.offset + 4:04X};")

        lines.append("")
        lines.append("    reg {")
        lines.append(f'        name = "{r.name}_CLR";')
        lines.append(
            f'        desc = "Atomic Write-1-to-Clear (W1C) strobe for {r.name} (drives primary hwclr; PeakRDL-regblock native)";'
        )
        for f in r.fields:
            lines.append("        field {")
            lines.append("            sw = w; hw = r; singlepulse = true;")
            lines.append(f"            reset = {_fmt_rdl_reset(f.width, 0)};")
            if bind_cold:
                lines.append("            resetsignal = cold_arst_n;")
            lines.append(f'            desc = "Write 1 to atomically clear {f.field_name}";')
            lines.append(f"        }} {f.field_name}[{f.msb}:{f.lsb}];")
        lines.append(f"    }} {r.name}_CLR @ 0x{r.offset + 8:04X};")

    return lines


def generate_systemrdl(crg: AnalyzedCrg) -> str:
    cfg = crg.spec.config
    mod_csr = f"{cfg.module_name}_csr"
    use_cold = has_cold_csr_regs(crg)
    lines: list[str] = [
        "//==============================================================================",
        f"// File        : {mod_csr}.rdl",
        f"// Module      : {cfg.module_name} ({cfg.crg_role} / {cfg.subsys_name})",
        f"// Base Addr   : {cfg.apb_base_addr}",
        "// Standard    : Accellera SystemRDL 2.0 (100% PeakRDL-regblock Compatible)",
        "// AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "//==============================================================================",
        "",
        f"addrmap {mod_csr} {{",
        f'    name = "{cfg.module_name.upper()} CRG CSR";',
        f'    desc = "Auto-generated CRG CSR with atomic SET/CLR strobes (hwset/hwclr) and hardware status";',
        "",
        f"    default regwidth = {cfg.apb_data_width};",
        f"    default accesswidth = {cfg.apb_data_width};",
        "    default sw = rw;",
        "    default hw = r;",
        "",
    ]
    if use_cold:
        lines.extend(
            [
                "    // Dedicated cold-POR reset signal for RST_MASK / RST_CAUSE / AON / DBG CSRs",
                "    // (Survives warm APB resets; eliminates RST_MASK combinational reset feedback loop!)",
                "    signal {",
                "        activelow = true;",
                "        async = true;",
                "    } cold_arst_n;",
                "",
            ]
        )

    for r in crg.registers:
        lines.extend(_emit_register(r, use_cold))
        lines.append("")

    lines.append("};")
    lines.append("")
    return "\n".join(lines)


def generate_peakrdl_script(crg: AnalyzedCrg) -> str:
    mod = crg.spec.config.module_name
    mod_csr = f"{mod}_csr"
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            f"# Generate SystemVerilog CSR RTL, UVM RAL, C Header, IP-XACT & HTML docs via PeakRDL for {mod}",
            "# Install PeakRDL: pip install peakrdl peakrdl-regblock peakrdl-uvm peakrdl-cheader peakrdl-html peakrdl-ipxact",
            "set -euo pipefail",
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
            f'RDL_FILE="${{SCRIPT_DIR}}/{mod_csr}.rdl"',
            'mkdir -p "${SCRIPT_DIR}/../rtl" "${SCRIPT_DIR}/../docs"',
            "",
            "# 1. Generate SystemVerilog APB3-flat regblock (matches top module hwif_in/hwif_out, PSLVERR on bad addr/rw)",
            'peakrdl regblock "${RDL_FILE}" -o "${SCRIPT_DIR}/../rtl" --cpuif apb3-flat --default-reset arst_n --err-if-bad-addr --err-if-bad-rw',
            f'for sv in "${{SCRIPT_DIR}}/../rtl/{mod_csr}"{{_pkg,}}.sv; do',
            '    { echo \'`timescale 1ns/1ps\'; cat "$sv"; } > "$sv.tmp"',
            '    mv "$sv.tmp" "$sv"',
            "done",
            "",
            "# 2. Generate UVM Register Abstraction Layer (RAL) package",
            f'peakrdl uvm "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{mod_csr}_ral_pkg.sv"',
            "",
            "# 3. Generate Firmware C Header (per-block flat offset struct + _bm/_bp/_bw/_reset macros)",
            f'peakrdl c-header "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{mod_csr}_regs.h"',
            "",
            "# 4. Generate Interactive CSR HTML Documentation",
            'peakrdl html "${RDL_FILE}" -o "${SCRIPT_DIR}/../docs/csr_html"',
            "",
            "# 5. Optional IEEE 1685 IP-XACT XML export (if peakrdl-ipxact plugin is installed)",
            f'if peakrdl ip-xact --help >/dev/null 2>&1; then peakrdl ip-xact "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{mod_csr}.xml"; fi',
            "",
            f'echo "[OK] PeakRDL outputs generated for {mod_csr}."',
            "",
        ]
    )


def _resolve_peakrdl_env() -> dict[str, str] | None:
    """Locate `peakrdl` in PATH, current Python's bin dir, or repo `.venv/bin`, returning an updated env."""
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
    return None


def write_rdl_files(crg: AnalyzedCrg, out_dir: Path, run_peakrdl: bool = False) -> list[Path]:
    """Write SystemRDL 2.0 (.rdl) and PeakRDL build script; optionally invoke peakrdl."""
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name
    mod_csr = f"{mod}_csr"

    p_rdl = out_dir / f"{mod_csr}.rdl"
    p_rdl.write_text(generate_systemrdl(crg), encoding="utf-8")

    p_sh = out_dir / "gen_csr.sh"
    write_script(p_sh, generate_peakrdl_script(crg))
    p_sh.chmod(0o755)

    written = [p_rdl, p_sh]

    if run_peakrdl:
        env = _resolve_peakrdl_env()
        if env is not None:
            _pk = subprocess.run(["bash", str(p_sh)], check=True, env=env, stdout=subprocess.PIPE, text=True)
            if _pk.stdout:
                print(_pk.stdout, end="")
        else:
            raise FileNotFoundError(
                f"--run-peakrdl requested, but 'peakrdl' was not found in PATH or .venv. "
                f"Install peakrdl-regblock or run '{p_sh}' once PeakRDL is available."
            )

    return written


def generate_full_soc_rdl(soc: StitchedSoc, out_dir: Path | None = None, csr_dirs: dict[str, Path] | None = None) -> str:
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
        "// Standard    : Accellera SystemRDL 2.0 (100% PeakRDL Compatible)",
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


def generate_full_soc_peakrdl_script(top_name: str = "soc_crg_top") -> str:
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "# Generate chip-wide Firmware C Header (--explode-top avoids 1 GiB padded struct!), UVM RAL & HTML docs",
            "set -euo pipefail",
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
            f'RDL_FILE="${{SCRIPT_DIR}}/{top_name}.rdl"',
            'mkdir -p "${SCRIPT_DIR}/../docs"',
            "",
            f'peakrdl uvm "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{top_name}_ral_pkg.sv"',
            f'peakrdl c-header "${{RDL_FILE}}" --explode-top --instantiate -o "${{SCRIPT_DIR}}/../docs/{top_name}_regs.h"',
            f'peakrdl html "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{top_name}_csr_html"',
            f'if peakrdl ip-xact --help >/dev/null 2>&1; then peakrdl ip-xact "${{RDL_FILE}}" -o "${{SCRIPT_DIR}}/../docs/{top_name}.xml"; fi',
            f'echo "[OK] PeakRDL outputs generated for {top_name}."',
            "",
        ]
    )


def write_full_soc_rdl(soc: StitchedSoc, out_dir: Path, run_peakrdl: bool = False, *, csr_dirs: dict[str, Path] | None = None) -> list[Path]:
    """Write aggregated `<scope>_crg_top.rdl` (or `soc_crg_top.rdl`) and CSR script."""
    out_dir.mkdir(parents=True, exist_ok=True)
    top_name = f"{soc.scope_name}_crg_top" if soc.is_partial else "soc_crg_top"
    rdl_name = f"{top_name}.rdl"
    sh_name = f"gen_{soc.scope_name}_csr.sh" if soc.is_partial else "gen_soc_csr.sh"
    p_rdl = out_dir / rdl_name
    p_rdl.write_text(generate_full_soc_rdl(soc, out_dir, csr_dirs), encoding="utf-8")

    p_sh = out_dir / sh_name
    write_script(p_sh, generate_full_soc_peakrdl_script(top_name=top_name))
    p_sh.chmod(0o755)

    written = [p_rdl, p_sh]
    if run_peakrdl:
        env = _resolve_peakrdl_env()
        if env is None:
            raise FileNotFoundError(
                "PeakRDL CLI (`peakrdl`) was requested via --run-peakrdl, but could not be found in PATH or local .venv."
            )
        _pk = subprocess.run(["bash", str(p_sh)], check=True, env=env, stdout=subprocess.PIPE, text=True)
        if _pk.stdout:
            print(_pk.stdout, end="")
    return written
