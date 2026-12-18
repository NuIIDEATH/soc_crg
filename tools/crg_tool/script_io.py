"""Common provenance and invocation hints for generated EDA scripts."""
import os
from datetime import datetime, timezone
from pathlib import Path

from . import __version__


def write_script(path: Path, body: str) -> None:
    name = path.name
    prefix = "#"
    if path.suffix == ".sh":
        tool, command = "Bash 4+, PeakRDL >=1.1", f"bash {name}"
    elif path.suffix == ".f":
        prefix = "//"
        tool, command = "Xcelium (SystemVerilog 2012)", f"xrun -sv -compile -f {name}"
    elif name.endswith("_vc_cdc.sdc"):
        tool, command = "VC SpyGlass CDC W-2024.09", f"read_sdc [file join $CRG_SDC_DIR {name}]"
    elif name.endswith(("_vc_spyglass.tcl", "_vc_cdc.tcl")):
        tool, command = "VC SpyGlass CDC W-2024.09 / RDC U-2023.03", f"source [file join $CRG_CONSTRAINT_DIR {name}]  (after elaborate)"
    elif name.endswith("_top_integ.tcl"):
        tool, command = "Integration Tcl", f"source [file join $CRG_SDC_DIR {name}]"
    elif path.suffix == ".sdc":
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
    header = f"{prefix} soc_crg V{__version__}{stamp}\n{prefix} Tools: {tool}\n{prefix} Run: {command}\n"
    if body.startswith("#!"):
        shebang, _, body = body.partition("\n")
        header = shebang + "\n" + header
    path.write_text(header + body, encoding="utf-8")
