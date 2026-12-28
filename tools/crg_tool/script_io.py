"""Common provenance and invocation hints for generated EDA scripts."""
from __future__ import annotations

import contextlib
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from . import __version__

_SPEC_SHA_STACK: list[str] = []


def compute_spec_sha256(source_file: str | Path | None) -> str:
    """Return byte-level SHA-256 hex digest of an input spec file, or '' if unavailable."""
    if not source_file:
        return ""
    p = Path(source_file)
    if not p.is_file():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()


def compute_soc_provenance(crgs: list) -> tuple[str, dict[str, str]]:
    """Return deterministic `(combined_sha256, {crg_id: sha256})` across stitched CRGs."""
    per_crg: dict[str, str] = {}
    for c in crgs:
        cid = c.spec.config.crg_id
        per_crg[cid] = compute_spec_sha256(getattr(c.spec, "source_file", ""))
    ordered_items = sorted(per_crg.items())
    if not ordered_items or not any(v for _, v in ordered_items):
        return "", per_crg
    h = hashlib.sha256()
    for cid, digest in ordered_items:
        h.update(f"{cid}:{digest}\n".encode("utf-8"))
    return h.hexdigest(), dict(ordered_items)


def get_active_spec_sha256() -> str:
    return _SPEC_SHA_STACK[-1] if _SPEC_SHA_STACK else ""


@contextlib.contextmanager
def provenance_context(spec_sha256: str) -> Iterator[None]:
    _SPEC_SHA_STACK.append(spec_sha256 or "")
    try:
        yield
    finally:
        _SPEC_SHA_STACK.pop()


def write_script(path: Path, body: str, *, spec_sha256: str = "", dialect: str = "") -> None:
    name = path.name
    prefix = "#"
    eff_dialect = dialect.lower().strip()
    if not eff_dialect and path.suffix == ".sdc":
        parent_names = (path.parent.name, path.parent.parent.name)
        for d in ("synopsys", "cadence", "vivado"):
            if d in parent_names:
                eff_dialect = d
                break
    if path.suffix == ".sh":
        tool, command = "Bash 4+, PeakRDL >=1.1", f"bash {name}"
    elif path.suffix == ".f":
        prefix = "//"
        tool, command = "Xcelium (SystemVerilog 2012)", f"xrun -sv -compile -f {name}"
    elif name.endswith("_vc_cdc.sdc"):
        tool, command = "VC SpyGlass CDC W-2024.09", f"read_sdc [file join $CRG_SDC_DIR {name}]"
    elif name.endswith("_vc_cdc_waiver.tcl"):
        tool, command = "VC SpyGlass CDC W-2024.09 / RDC U-2023.03", f"source [file join $CRG_CONSTRAINT_DIR {name}]  (after review)"
    elif name.endswith(("_vc_spyglass.tcl", "_vc_cdc.tcl")):
        tool, command = "VC SpyGlass CDC W-2024.09 / RDC U-2023.03", f"source [file join $CRG_CONSTRAINT_DIR {name}]  (after elaborate)"
    elif path.suffix == ".sdc":
        if eff_dialect == "vivado":
            tool, command = "Vivado XDC", f"read_xdc -unmanaged {name}"
        elif eff_dialect == "synopsys":
            tool, command = "Synopsys PrimeTime / DC / FC / ICC2 (SDC 2.2)", f"read_sdc {name}"
        elif eff_dialect == "cadence":
            tool, command = "Cadence Genus / Innovus / Tempus (SDC 2.2)", f"read_sdc {name}"
        else:
            tool, command = "Timing constraints (SDC 2.2)", f"read_sdc [file join $CRG_SDC_DIR {name}]"
    elif name.endswith("_cts_innovus.tcl"):
        tool, command = "CTS Tcl", f"source [file join $CRG_CONSTRAINT_DIR {name}]"
    elif name.endswith("_jaspergold_cdc.tcl"):
        tool, command = "JasperGold CDC 22.03–25.09", f"source [file join $CRG_CONSTRAINT_DIR {name}]  (after elaborate)"
    elif name.endswith(("_jg_cdc_waiver.tcl", "_jg_superlint_waiver.tcl")):
        tool, command = "JasperGold 22.03–25.09", f"source [file join $CRG_CONSTRAINT_DIR {name}]  (after review)"
    else:
        tool = "Tcl 8.4+ / " + (
            "Tessent, Modus or TestMAX" if "_dft_" in name else
            "Genus CUI or Synopsys DC/FC"
        )
        command = f"source [file join $CRG_CONSTRAINT_DIR {name}]"
    epoch = os.getenv("SOURCE_DATE_EPOCH")
    try:
        stamp = " | " + datetime.fromtimestamp(int(epoch), timezone.utc).isoformat(timespec="seconds") if epoch else ""
    except (ValueError, OverflowError, OSError):
        stamp = ""
    git_sha = os.getenv("CRG_GIT_SHA", "").strip()
    git_tag = f" | git:{git_sha}" if git_sha else ""
    sha = spec_sha256 or get_active_spec_sha256()
    sha_line = f"{prefix} Spec-SHA256: {sha}\n" if sha else ""
    header = f"{prefix} soc_crg V{__version__}{git_tag}{stamp}\n{sha_line}{prefix} Tools: {tool}\n{prefix} Run: {command}\n"
    if body.startswith("#!"):
        shebang, _, body = body.partition("\n")
        header = shebang + "\n" + header
    path.write_text(header + body, encoding="utf-8")
