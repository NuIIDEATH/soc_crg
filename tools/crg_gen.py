#!/usr/bin/env python3
"""Unified CLI for both Subsystem Owners (single Excel) and Top Owners (multi-Excel).

CSR backend: Open-source PeakRDL (exports standard SystemRDL 2.0 .rdl with SET/CLR
atomic strobes + PeakRDL build script; optionally runs `peakrdl` via --run-peakrdl).
"""

from __future__ import annotations

import argparse
import copy
import contextlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from crg_tool.gen_constraints import write_constraint_files, write_full_soc_constraints
from crg_tool.gen_diagram import write_diagram_files, write_full_soc_diagrams
from crg_tool.gen_docs import write_docs_files, write_full_soc_overview
from crg_tool.gen_rdl import write_full_soc_rdl, write_rdl_files
from crg_tool.gen_rtl import write_full_soc_filelist, write_rtl_files
from crg_tool.gen_sdc import write_full_soc_sdcs, write_sdc_files
from crg_tool.gen_sva import write_sva_files
from crg_tool.graph import AnalyzedCrg, analyze_crg
from crg_tool.schema import (
    CrgSpec,
    SpecValidationError,
    _apply_mux_policy_override,
    expand_sub_crgs,
    export_spec_to_xlsx,
    spec_to_yaml,
)
from crg_tool.script_io import compute_soc_provenance, compute_spec_sha256, provenance_context
from crg_tool.soc_stitch import stitch_soc_crgs


def _generate_single_crg(
    crg: AnalyzedCrg,
    out_dir: Path,
    hier_prefix: str,
    crg_lib_rel: str | None,
    run_peakrdl: bool,
    sdc_options: dict,
) -> list[Path]:
    written: list[Path] = []
    sha = compute_spec_sha256(getattr(crg.spec, "source_file", ""))
    with provenance_context(sha):
        written.extend(write_rdl_files(crg, out_dir / "csr", run_peakrdl=run_peakrdl))
        written.extend(write_rtl_files(crg, out_dir / "rtl", crg_lib_rel=crg_lib_rel))
        written.extend(write_sdc_files(crg, out_dir / "sdc", hier_prefix=hier_prefix, **sdc_options))
        written.extend(write_constraint_files(crg, out_dir / "constraints", hier_prefix=hier_prefix))
        written.extend(write_diagram_files(crg, out_dir / "diagram"))
        written.extend(
            write_docs_files(
                crg,
                out_dir / "docs",
                legacy_sdc=sdc_options["legacy_sdc"],
                applied_hier=hier_prefix,
            )
        )
        written.extend(write_sva_files(crg, out_dir / "dv"))
    return written


_MINIMAL_INIT_YAML = """# Minimal valid SoC CRG YAML SSOT template (passes `--check-only`)
schema_version: "2.0"

config:
  module_name: demo_crg
  crg_role: TOP
  subsys_name: DEMO
  apb_base_addr: "0x0000_0000"
  apb_addr_width: 12
  apb_clk_name: clk_apb
  apb_rst_name: rst_apb_n
  por_rst_name: por_rst_n

clk_sources:
  - name: clk_xtal
    src_type: OSC
    freq_mhz_max: 24.0
    duty_cycle: 50.0
    async_group: grp_xtal
    description: External crystal oscillator

rst_sources:
  - name: por_rst_n
    src_type: POR
    active_low: true
    description: Power-on reset

clock_tree:
  - subsystem: DEMO
    clk_name: clk_apb
    clk_src: clk_xtal
    mux_type: NONE
    div_type: NONE
    icg_mode: NONE
    occ: false
    export_port: true
    description: APB CSR clock

reset_tree:
  - subsystem: DEMO
    rst_name: rst_apb_n
    rst_src: por_rst_n
    sync_clk: clk_apb
    sync_stages: 2
    rst_mode: SYNC
    sw_rst: NONE
    export_port: true
    description: APB CSR synchronized reset
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Generate SystemVerilog CRG RTL (PeakRDL SET/CLR CSR, 4-Mode CBC, DVFS), "
            "multi-OPP SDC, interactive SVG & Draw.io diagrams, and docs."
        )
    )
    parser.add_argument("excels", nargs="*", type=Path, help="One or more CRG specs (.xlsx, .yaml, or .yml)")
    parser.add_argument("-o", "--out-dir", type=Path, default=Path("output"), help="Output directory")
    parser.add_argument(
        "--no-recurse",
        action="store_true",
        help="Do not recursively expand [SUB_CRGS] mounted child specs",
    )
    parser.add_argument("--crg-lib-rel", type=str, default=None, help="Override the library path (absolute or relative to the single-block rtl/ directory)")
    parser.add_argument(
        "--export-yaml",
        type=Path,
        default=None,
        help="Override the default specs/ directory for Git-friendly YAML SSOT (.yaml)",
    )
    parser.add_argument(
        "--export-xlsx",
        type=Path,
        default=None,
        help="Override the default specs/ directory for formatted 3-sheet Excel workbooks (.xlsx)",
    )
    parser.add_argument(
        "--export-specs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Export parsed specs as .yaml and .xlsx under <out>/specs "
            "(or <overview>/specs when stitched). Default on; skipped under --check-only."
        ),
    )
    parser.add_argument(
        "--run-peakrdl",
        action="store_true",
        help="Run in-process `soc_csr_gen` + PeakRDL automatically after generating SystemRDL (.rdl)",
    )
    parser.add_argument(
        "--mux-policy",
        type=str,
        choices=["LOCK_MAX", "LOCK_FIRST", "EXPAND", "FORCE_LOCK_MAX", "FORCE_LOCK_FIRST", "FORCE_EXPAND"],
        default="",
        help=(
            "Optional MUX policy override: LOCK_MAX/LOCK_FIRST/EXPAND overrides CONFIG.default_mux_policy "
            "for blank MUX rows; FORCE_* overrides ALL MUX rows."
        ),
    )
    parser.add_argument("--check-only", action="store_true", help="Validate only, except for explicitly requested YAML or XLSX exports")
    parser.add_argument(
        "--json-report",
        action="store_true",
        help="Emit machine-readable JSON report {\"status\",\"errors\",\"warnings\"} to stdout",
    )
    parser.add_argument(
        "--print-contract",
        action="store_true",
        help="Print the CRG LLM YAML SSOT contract (docs/CRG_LLM_YAML_CONTRACT.md) and exit",
    )
    parser.add_argument(
        "--init-yaml",
        type=Path,
        default=None,
        help="Write a minimal valid CRG YAML SSOT template to the given path and exit",
    )
    parser.add_argument(
        "--hier",
        type=str,
        default=None,
        help="Override hierarchy prefix in single-block companion scripts and *_vc_cdc.sdc (static *_core.sdc and dft_modes/*.sdc use CRG_HIER_PREFIX at load time).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cdc-constraint-mode", choices=("layered", "strict-async"))
    mode.add_argument("--strict-async-groups", dest="cdc_constraint_mode", action="store_const", const="strict-async")
    ceiling = parser.add_mutually_exclusive_group()
    ceiling.add_argument("--cdc-default-max-delay", type=float, help="Async ceiling in ns (default 20, audit 0)")
    ceiling.add_argument("--cdc-strict-audit", dest="cdc_default_max_delay", action="store_const", const=0.0)
    parser.add_argument("--cdc-sync-margin", type=float, help="Handshake budget fraction (default 0.8)")
    parser.add_argument("--cdc-target-flow", choices=("asic", "fpga"))
    parser.add_argument("--emit-manifest", action=argparse.BooleanOptionalAction, default=True,
                        help="Write the integration clock manifest (default on)")
    parser.add_argument("--legacy-sdc", action="store_true",
                        help="Deprecated compatibility flag (all runs now emit static 3-dialect SDC + Manifest v1.2)")
    args = parser.parse_args(argv)
    sdc_options = dict(emit_manifest=args.emit_manifest, legacy_sdc=args.legacy_sdc)
    delay = args.cdc_default_max_delay
    if delay is not None and (not math.isfinite(delay) or delay < 0):
        parser.error("--cdc-default-max-delay must be finite and nonnegative")
    if args.cdc_sync_margin is not None and not 0 < args.cdc_sync_margin <= 1:
        parser.error("--cdc-sync-margin must be in (0, 1]")

    if args.print_contract or args.init_yaml is not None:
        try:
            if args.print_contract:
                path = _THIS_DIR.parent / "docs" / "CRG_LLM_YAML_CONTRACT.md"
                payload = {"path": str(path), "contract": path.read_text(encoding="utf-8")}
                message = f"# Contract Path: {path}\n\n{payload['contract']}"
            else:
                path = args.init_yaml
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(_MINIMAL_INIT_YAML, encoding="utf-8")
                payload = {"path": str(path)}
                message = f"[OK] Initialized minimal CRG YAML template at '{path}'."
        except OSError as exc:
            if args.json_report:
                print(json.dumps(dict(status="error", errors=[str(exc)], warnings=[])))
            else:
                print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        print(json.dumps(dict(status="ok", errors=[], warnings=[], **payload)) if args.json_report else message)
        return 0

    if not args.excels:
        parser.error("at least one spec file is required unless --print-contract or --init-yaml is used")

    def _log(msg: str) -> None:
        if not args.json_report:
            print(msg)

    collected_warnings: list[str] = []

    analyzed: list[AnalyzedCrg] = []
    raw_specs_by_mod: dict[str, CrgSpec] = {}
    raw_exports: list[tuple[Path, str, CrgSpec]] = []
    names: dict[Path, str] = {}
    used_names: set[str] = set()
    auto_export = args.export_specs and not args.check_only
    export_requested = auto_export or args.export_yaml is not None or args.export_xlsx is not None

    def export_validated(default_spec_dir: Path) -> list[Path]:
        auto_dir = default_spec_dir if auto_export else None
        yaml_dir = args.export_yaml if args.export_yaml is not None else auto_dir
        xlsx_dir = args.export_xlsx if args.export_xlsx is not None else auto_dir
        written_specs: list[Path] = []
        seen_dests: set[Path] = set()
        for folder, ext, is_explicit in (
            (yaml_dir, "yaml", args.export_yaml is not None),
            (xlsx_dir, "xlsx", args.export_xlsx is not None),
        ):
            if folder is None:
                continue
            for source, stem, orig_copy in raw_exports:
                dest = folder / f"{stem}.{ext}"
                dest_res = dest.resolve()
                if dest_res in seen_dests:
                    continue
                # 默认导出不原地覆盖输入源文件，避免丢掉 YAML 注释或独有字段
                if not is_explicit and dest_res in names:
                    continue
                seen_dests.add(dest_res)
                exported = copy.deepcopy(orig_copy)
                for mount in exported.sub_crgs:
                    child = (source.parent / mount.spec_file).resolve()
                    if child in names:
                        mount.spec_file = f"{names[child]}.{ext}"
                    elif child.exists():
                        mount.spec_file = Path(os.path.relpath(child, dest.parent.resolve())).as_posix()
                dest.parent.mkdir(parents=True, exist_ok=True)
                if ext == "yaml":
                    dest.write_text(spec_to_yaml(exported), encoding="utf-8")
                else:
                    export_spec_to_xlsx(exported, dest)
                written_specs.append(dest)
        return written_specs

    try:
      with (contextlib.redirect_stdout(sys.stderr) if args.json_report else contextlib.nullcontext()):
        for xp in args.excels:
            _, expanded_specs, sub_raw_map = expand_sub_crgs(
                xp,
                mux_policy="",
                recurse=not args.no_recurse,
            )
            for original in sub_raw_map.values():
                raw_specs_by_mod.setdefault(original.config.module_name, original)
                if not export_requested:
                    continue
                source = Path(original.source_file).resolve()
                if source in names:
                    continue
                name = original.config.crg_id
                if name in used_names:
                    name = source.stem
                    suffix = 1
                    while name in used_names:
                        suffix += 1
                        name = f"{source.stem}_{suffix}"
                names[source] = name
                used_names.add(name)
                raw_exports.append((source, name, copy.deepcopy(original)))

            for spec in [*expanded_specs, *sub_raw_map.values()]:
                _apply_mux_policy_override(spec, args.mux_policy)
                for key in ("cdc_constraint_mode", "cdc_default_max_delay", "cdc_sync_margin", "cdc_target_flow"):
                    if getattr(args, key) is not None:
                        setattr(spec.config, key, getattr(args, key))
            for spec in expanded_specs:
                crg = analyze_crg(spec)
                analyzed.append(crg)
                cfg = crg.spec.config
                lplls = sum(1 for s in crg.spec.clk_sources if s.src_type == "LOCAL_PLL")
                id_tag = f"{cfg.crg_id} [RTL:{cfg.module_name}]" if cfg.mount_path else cfg.module_name
                _log(
                    f"[OK] Parsed '{xp}' -> {id_tag} ({cfg.crg_role}/{cfg.subsys_name}): "
                    f"{len(spec.clk_nodes)} clks, {len(spec.rst_nodes)} rsts, "
                    f"{lplls} local PLLs, {len(crg.cbc_bindings)} CBCs, "
                    f"{len(crg.resolved_modes)} modes, {len(crg.registers)} RDL regs"
                )

        if len(analyzed) == 1:
            spec_written = export_validated(args.out_dir / "specs")
            crg = analyzed[0]
            collected_warnings.extend(crg.warnings)
            for w in crg.warnings:
                _log(f"[WARN] {w}")
            if not args.check_only:
                hier_ovr = args.hier if args.hier is not None else ""
                written = _generate_single_crg(crg, args.out_dir, hier_ovr, args.crg_lib_rel, args.run_peakrdl, sdc_options)
                _log(f"[OK] Generated {len(written) + len(spec_written)} files under '{args.out_dir}'.")
        else:
            if args.hier is not None:
                collected_warnings.append("--hier only applies to single blocks. Using stitched instance paths.")
                _log("[WARN] " + collected_warnings[-1])
            soc = stitch_soc_crgs(analyzed, entry_crg_id=analyzed[0].spec.config.crg_id)
            ov_folder = "soc_overview" if not soc.is_partial else f"{soc.scope_name}_overview"
            ov_dir = args.out_dir / ov_folder
            spec_written = export_validated(ov_dir / "specs")
            unique_rtl_mods = list(dict.fromkeys(c.spec.config.module_name for c in soc.crgs))
            _log(
                f"[OK] Stitched {len(soc.crgs)} CRG instance(s) ({len(unique_rtl_mods)} unique RTL module(s), scope={soc.scope_name}): "
                f"{len(soc.plls)} PLLs, {len(soc.mode_items)} mode profiles, "
                f"{len(soc.clock_links)} cross-CRG clks, {len(soc.reset_links)} cross-CRG rsts."
            )
            collected_warnings.extend(soc.warnings)
            for w in soc.warnings:
                _log(f"[WARN] {w}")

            if not args.check_only:
                total_written: list[Path] = list(spec_written)
                sub_lib_rel = args.crg_lib_rel
                if sub_lib_rel and not Path(sub_lib_rel).is_absolute():
                    sub_lib_rel = f"../{sub_lib_rel}"
                generated_mods: set[str] = set()
                for crg in soc.crgs:
                    rtl_mod = crg.spec.config.module_name
                    if rtl_mod in generated_mods:
                        continue
                    generated_mods.add(rtl_mod)
                    mod_dir = args.out_dir / rtl_mod
                    # Each unique CRG RTL module directory is generated ONCE using canonical pre-expansion spec
                    block_crg = crg
                    if crg.spec.config.mount_path and rtl_mod in raw_specs_by_mod:
                        canonical = copy.deepcopy(raw_specs_by_mod[rtl_mod])
                        block_crg = analyze_crg(canonical)
                    total_written.extend(
                        _generate_single_crg(block_crg, mod_dir, "", sub_lib_rel, args.run_peakrdl, sdc_options)
                    )

                soc_sha, _ = compute_soc_provenance(soc.crgs)
                with provenance_context(soc_sha):
                    filelist = write_full_soc_filelist(soc, ov_dir / "rtl", crg_lib_rel=sub_lib_rel)
                    total_written.extend([filelist, filelist.with_name(filelist.stem + "_abs.f")])
                    total_written.extend(write_full_soc_rdl(soc, ov_dir / "csr", run_peakrdl=args.run_peakrdl))
                    total_written.extend(write_full_soc_diagrams(soc, ov_dir / "diagram"))
                    total_written.extend(write_full_soc_sdcs(soc, ov_dir / "sdc", **sdc_options))
                    total_written.extend(write_full_soc_constraints(soc, ov_dir / "constraints"))
                    total_written.extend(write_full_soc_overview(soc, ov_dir / "docs", legacy_sdc=args.legacy_sdc))
                _log(f"[OK] Generated {len(total_written)} total files under '{args.out_dir}' (including {ov_folder}/).")

      if args.json_report:
          print(json.dumps({"status": "ok", "errors": [], "warnings": collected_warnings}, indent=2))
      elif args.check_only:
          print("[OK] Standalone DRC passed with 0 errors." if len(analyzed) == 1 else "[OK] Cross-CRG DRC passed with 0 errors.")
      return 0

    except (FileNotFoundError, SpecValidationError, ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        err_list = list(exc.errors) if isinstance(exc, SpecValidationError) else [str(exc)]
        if args.json_report:
            print(json.dumps({"status": "error", "errors": err_list, "warnings": collected_warnings}, indent=2))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
