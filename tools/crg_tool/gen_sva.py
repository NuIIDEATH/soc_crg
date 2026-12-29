"""Zero-Intrusive SystemVerilog Assertions (SVA) & Coverage Generator (`<out>/dv/<mod>_sva.sv`).

Architecture:
  - Emits standalone `<mod>_sva.sv` + `<mod>_sva.f` under `<out>/dv/`.
  - NEVER included in synthesis `rtl/crg_filelist.f`.
  - IEEE 1800-2017 §23.8 / §23.11 compliant: explicit typed `input` port list on
    `<mod>_sva` and explicit port connections in `bind <mod> <mod>_sva u_<mod>_sva (...)`.
  - Three-layer macro protection:
      1. `ifndef SYNTHESIS`          : automatically skipped by synthesis & LEC tools.
      2. `ifndef VERILATOR`          : concurrent SVA enabled in VCS / Xcelium / Questa /
                                       JasperGold / VC Formal while keeping Verilator -Wall clean.
      3. `ifdef CRG_SVA_AUTO_BIND`    : opt-in `bind <mod> <mod>_sva u_<mod>_sva (...);`
                                       (disabled by default; define `+define+CRG_SVA_AUTO_BIND` to enable).
"""

from __future__ import annotations

from pathlib import Path

from .script_io import compute_spec_sha256, get_active_spec_sha256, provenance_context, write_script
from .gen_rdl import has_cold_csr_regs
from .gen_rtl import (
    _apb_reset_plan,
    _effective_rst_sync_clk,
    _has_debug_gated_rst_mask,
    _has_upstream_occ,
    _top_scan_safe_src_map,
)
from .graph import AnalyzedCrg


def generate_sva_sv(crg: AnalyzedCrg) -> str:
    """Generate standalone zero-intrusive SVA & functional coverage module for a CRG."""
    cfg = crg.spec.config
    mod = cfg.module_name
    sva_mod = f"{mod}_sva"
    dw = cfg.apb_data_width

    # Match exact APB clock/reset & cold/warm reset net names from gen_rtl.generate_top_sv()
    rst_safe_map = _top_scan_safe_src_map(crg)
    apb_clk_raw = rst_safe_map.get(cfg.apb_clk_name, cfg.apb_clk_name)
    if cfg.apb_clk_name != cfg.dft_scan_clk and not _has_upstream_occ(crg, cfg.apb_clk_name):
        apb_clk_host = "apb_clk_scan_safe"
    else:
        apb_clk_host = apb_clk_raw

    resets = _apb_reset_plan(crg)
    apb_rst_host = resets.apb
    tgl_rst_host = resets.toggle
    use_cold_csr = has_cold_csr_regs(crg)

    div_ratio_swmod_fields = [
        f
        for r in crg.registers
        for f in r.fields
        if f.kind == "DIV_RATIO" and f.swmod
    ]
    mux_cold_map: dict[str, bool] = {}
    for r in crg.registers:
        for f in r.fields:
            if f.kind == "MUX_SEL":
                mux_cold_map[f.target_node] = r.cold_reset

    # Explicit typed port registry: (port_name, width, host_expr)
    ports: list[tuple[str, int, str]] = []
    port_seen: dict[str, str] = {}

    def _add_port(pname: str, host_expr: str, width: int = 1) -> str:
        if pname in port_seen:
            return pname
        port_seen[pname] = host_expr
        ports.append((pname, width, host_expr))
        return pname

    p_apb_clk = _add_port("apb_clk_eff", apb_clk_host)
    p_apb_rst = _add_port("apb_rst_eff", apb_rst_host)
    p_por_dft = _add_port("por_rst_dft_n", "por_rst_dft_n")
    p_dft_sm = _add_port("dft_scan_mode", cfg.dft_scan_mode)
    p_dft_rb = _add_port("dft_rst_bypass", "crg_test_rst_bypass")

    body_lines: list[str] = []

    # -------------------------------------------------------------------------
    # 1. GF_MUX Glitch-Free Mutual Exclusion & Branch Coverage
    # -------------------------------------------------------------------------
    gf_mux_nodes = [
        crg.clk_nodes_map[c]
        for c in crg.clk_topo_order
        if crg.clk_nodes_map[c].cell_type == "GF_MUX"
    ]
    if gf_mux_nodes:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 1. GF_MUX Glitch-Free Mutual Exclusion ($onehot0) & Branch Coverage")
        body_lines.append("    //--------------------------------------------------------------------------")
        for node in gf_mux_nodes:
            cname = node.name
            n_par = len(node.parents)
            p_act = _add_port(f"gf_mux_act_{cname}", f"u_clk_tree.u_{cname}.active_sel", width=n_par)
            dis = f"!{p_por_dft} || {p_dft_sm} || {p_dft_rb}"
            body_lines.extend(
                [
                    f"    property p_gf_mux_onehot0_{cname};",
                    f"        @(posedge {p_apb_clk}) disable iff ({dis})",
                    f"        $onehot0({p_act});",
                    "    endproperty",
                    f"    a_gf_mux_onehot0_{cname}: assert property (p_gf_mux_onehot0_{cname})",
                    f'        else $error("[CRG_SVA] GF_MUX \'{cname}\' active_sel is not onehot0!");',
                ]
            )
            for bi in range(n_par):
                body_lines.append(
                    f"    c_gf_mux_{cname}_br{bi}: cover property ("
                    f"@(posedge {p_apb_clk}) disable iff ({dis}) "
                    f"{p_act} == ({n_par}'d1 << {bi}));"
                )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 2. MUX Out-of-Range Select Safe Clamping
    # -------------------------------------------------------------------------
    oob_mux_nodes = [
        crg.clk_nodes_map[c]
        for c in crg.clk_topo_order
        if crg.clk_nodes_map[c].cell_type in {"MUX", "GF_MUX"}
        and crg.clk_nodes_map[c].sw_ctrl
        and (1 << crg.clk_nodes_map[c].sel_width) > len(crg.clk_nodes_map[c].parents)
    ]
    if oob_mux_nodes:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 2. MUX Out-of-Range Select Safe Clamping (fallback to ch0)")
        body_lines.append("    //--------------------------------------------------------------------------")
        for node in oob_mux_nodes:
            cname = node.name
            n_par = len(node.parents)
            sw = node.sel_width
            is_cold = mux_cold_map.get(cname, False)
            if is_cold and use_cold_csr:
                p_mux_rst = _add_port("por_rst_apb_sync_n", "por_rst_apb_sync_n")
            else:
                p_mux_rst = p_apb_rst
            p_reg_sel = _add_port(f"reg_sel_{cname}", f"reg_sel_{cname}", width=sw)
            sel_obs = f"mux_sel_1hot_{cname}"
            implication = "|=>"
            if node.cell_type == "GF_MUX":
                if resets.warm and not is_cold:
                    sel_obs = f"mux_sel_1hot_warm_q_{cname}"
                else:
                    # The committed channel may still be awaiting acknowledgement.
                    sel_obs = f"mux_sel_1hot_next_{cname}"
                    implication = "|->"
            p_sel_1hot = _add_port(sel_obs, sel_obs, width=n_par)
            dis = f"!{p_mux_rst} || {p_dft_sm}"
            body_lines.extend(
                [
                    f"    property p_mux_oob_clamp_{cname};",
                    f"        @(posedge {p_apb_clk}) disable iff ({dis})",
                    f"        ({p_reg_sel} >= {sw}'d{n_par}) {implication} ({p_sel_1hot} == {n_par}'d1);",
                    "    endproperty",
                    f"    a_mux_oob_clamp_{cname}: assert property (p_mux_oob_clamp_{cname})",
                    f'        else $error("[CRG_SVA] MUX \'{cname}\' failed to clamp out-of-range select to ch0!");',
                ]
            )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 3. Dynamic Divider CDC Payload Stability & [div_min, div_max] Clamp
    # -------------------------------------------------------------------------
    dyn_sync_grps = [g for g in crg.sync_div_groups if g.has_dynamic]
    if div_ratio_swmod_fields or dyn_sync_grps:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 3. Dynamic Divider CDC Payload Stability & [div_min, div_max] Clamping")
        body_lines.append("    //--------------------------------------------------------------------------")
        p_tgl_rst = _add_port("tgl_rst_n", tgl_rst_host) if tgl_rst_host != apb_rst_host else p_apb_rst
        dis_div = f"!{p_tgl_rst} || {p_dft_sm}"
        for f in div_ratio_swmod_fields:
            cname = f.target_node
            dn = crg.clk_nodes_map[cname]
            w = f.width
            p_infl = _add_port(f"div_in_flight_{cname}", f"div_in_flight_{cname}")
            p_tx_buf = _add_port(f"div_tx_buf_{cname}_q", f"div_tx_buf_{cname}_q", width=w)
            body_lines.extend(
                [
                    f"    property p_div_cdc_stable_{cname};",
                    f"        @(posedge {p_apb_clk}) disable iff ({dis_div})",
                    f"        ({p_infl} && $past({p_infl})) |-> $stable({p_tx_buf});",
                    "    endproperty",
                    f"    a_div_cdc_stable_{cname}: assert property (p_div_cdc_stable_{cname})",
                    f'        else $error("[CRG_SVA] Divider \'{cname}\' TX shadow buffer changed while CDC in-flight!");',
                    f"    property p_div_clamp_{cname};",
                    f"        @(posedge {p_apb_clk}) disable iff ({dis_div})",
                    f"        ({p_tx_buf} >= {w}'d{dn.div_min}) && ({p_tx_buf} <= {w}'d{dn.div_max});",
                    "    endproperty",
                    f"    a_div_clamp_{cname}: assert property (p_div_clamp_{cname})",
                    f'        else $error("[CRG_SVA] Divider \'{cname}\' TX shadow buffer violated [{dn.div_min}..{dn.div_max}] clamp!");',
                    f"    c_div_hs_{cname}: cover property ("
                    f"@(posedge {p_apb_clk}) disable iff ({dis_div}) "
                    f"$rose({p_infl}) ##[1:$] $fell({p_infl}));",
                ]
            )
        for grp in dyn_sync_grps:
            gname = grp.group_name
            p_infl = _add_port(f"sync_div_in_flight_{gname}", f"sync_div_in_flight_{gname}")
            for m in grp.members:
                if not m.sw_ctrl:
                    continue
                w = m.div_width
                p_tx_buf = _add_port(f"div_tx_buf_{m.name}_q", f"div_tx_buf_{m.name}_q", width=w)
                body_lines.extend(
                    [
                        f"    property p_sync_div_cdc_stable_{m.name};",
                        f"        @(posedge {p_apb_clk}) disable iff ({dis_div})",
                        f"        ({p_infl} && $past({p_infl})) |-> $stable({p_tx_buf});",
                        "    endproperty",
                        f"    a_sync_div_cdc_stable_{m.name}: assert property (p_sync_div_cdc_stable_{m.name})",
                        f'        else $error("[CRG_SVA] Sync-div \'{m.name}\' TX shadow buffer changed while group \'{gname}\' in-flight!");',
                        f"    property p_sync_div_clamp_{m.name};",
                        f"        @(posedge {p_apb_clk}) disable iff ({dis_div})",
                        f"        ({p_tx_buf} >= {w}'d{m.div_min}) && ({p_tx_buf} <= {w}'d{m.div_max});",
                        "    endproperty",
                        f"    a_sync_div_clamp_{m.name}: assert property (p_sync_div_clamp_{m.name})",
                        f'        else $error("[CRG_SVA] Sync-div \'{m.name}\' TX shadow buffer violated [{m.div_min}..{m.div_max}] clamp!");',
                    ]
                )
            body_lines.append(
                f"    c_sync_div_hs_{gname}: cover property ("
                f"@(posedge {p_apb_clk}) disable iff ({dis_div}) "
                f"$rose({p_infl}) ##[1:$] $fell({p_infl}));"
            )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 4. CBC Clock-Gate / Reset Sequencing Protocol
    # -------------------------------------------------------------------------
    if crg.cbc_bindings:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 4. CBC Clock-Gate / Reset Sequencing Protocol")
        body_lines.append("    //--------------------------------------------------------------------------")
        for cb in crg.cbc_bindings:
            pclk_host = rst_safe_map.get(cb.parent_clk, cb.parent_clk)
            p_pclk = p_apb_clk if pclk_host == apb_clk_host else _add_port(f"cbc_pclk_{cb.parent_clk}", pclk_host)
            rn = crg.rst_nodes_map[cb.rst_node]
            rst_host_expr = f"u_rst_tree.{cb.rst_node}" if rn.active_low else f"u_rst_tree.{cb.rst_node}_int_n"
            p_cbc_rst = _add_port(f"cbc_rst_n_{cb.rst_node}", rst_host_expr)
            p_dft_cg = _add_port("dft_cg_en", cfg.dft_cg_en)
            dis_cbc = f"!{p_por_dft} || {p_dft_rb} || {p_dft_sm} || {p_dft_cg}"
            for gclk, w_en in zip(cb.gated_clks, cb.clk_en_wires):
                p_wen = _add_port(w_en, w_en)
                if cb.post_cycles == 0:
                    if cb.sync_rst_ip:
                        cond = f"$rose({p_cbc_rst}) |-> ($past({p_wen}) == 1'b0)"
                        desc = "CBC_SYNC_CLKON reset release (POST_CYC=0)"
                    else:
                        cond = f"($fell({p_cbc_rst}) |-> ({p_wen} == 1'b0)) and ($rose({p_cbc_rst}) |-> ($past({p_wen}) == 1'b0))"
                        desc = "CBC_ASYNC reset assert/release (POST_CYC=0)"
                elif cb.sync_rst_ip:
                    cond = f"$rose({p_cbc_rst}) |-> ({p_wen} == 1'b0)"
                    desc = "CBC_SYNC_CLKON reset release"
                else:
                    cond = f"($fell({p_cbc_rst}) || $rose({p_cbc_rst})) |-> ({p_wen} == 1'b0)"
                    desc = "CBC_ASYNC reset assert/release"
                body_lines.extend(
                    [
                        f"    property p_cbc_proto_{cb.rst_node}_{gclk};",
                        f"        @(posedge {p_pclk}) disable iff ({dis_cbc})",
                        f"        {cond};",
                        "    endproperty",
                        f"    a_cbc_proto_{cb.rst_node}_{gclk}: assert property (p_cbc_proto_{cb.rst_node}_{gclk})",
                        f'        else $error("[CRG_SVA] {desc} on \'{cb.rst_node}\' occurred while \'{w_en}\' was HIGH!");',
                    ]
                )
            body_lines.append(
                f"    c_cbc_seq_{cb.rst_node}: cover property ("
                f"@(posedge {p_pclk}) disable iff ({dis_cbc}) "
                f"$fell({p_cbc_rst}) ##[1:$] $rose({p_cbc_rst}));"
            )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 5. Cold-POR RST_CAUSE Sticky Persistence
    # -------------------------------------------------------------------------
    if crg.rst_cause_sources:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 5. Cold-POR RST_CAUSE Sticky Persistence (Survives Warm Resets)")
        body_lines.append("    //--------------------------------------------------------------------------")
        p_cause_por = _add_port("cause_por_sync_n", "u_rst_cause.eff_por_rst_n")
        dis_rc = f"!{p_cause_por} || !{p_por_dft} || {p_dft_rb}"
        p_por_flg = _add_port("rst_cause_por_flag", "rst_cause_por_flag")
        p_por_clr = _add_port("reg_rst_cause_clr_por", "reg_rst_cause_clr_por")
        body_lines.extend(
            [
                "    property p_rst_cause_sticky_por;",
                f"        @(posedge {p_apb_clk}) disable iff ({dis_rc})",
                f"        ($past({p_cause_por}) && $past({p_por_dft}) && $past({p_por_flg}) && !$past({p_por_clr})) |-> {p_por_flg};",
                "    endproperty",
                "    a_rst_cause_sticky_por: assert property (p_rst_cause_sticky_por)",
                '        else $error("[CRG_SVA] rst_cause_por_flag cleared without reg_rst_cause_clr_por!");',
            ]
        )
        for rs in crg.rst_cause_sources:
            p_flg = _add_port(f"rst_cause_flag_{rs.name}", f"rst_cause_flag_{rs.name}")
            p_clr = _add_port(f"reg_rst_cause_clr_{rs.name}", f"reg_rst_cause_clr_{rs.name}")
            body_lines.extend(
                [
                    f"    property p_rst_cause_sticky_{rs.name};",
                    f"        @(posedge {p_apb_clk}) disable iff ({dis_rc})",
                    f"        ($past({p_cause_por}) && $past({p_por_dft}) && $past({p_flg}) && !$past({p_clr})) |-> {p_flg};",
                    "    endproperty",
                    f"    a_rst_cause_sticky_{rs.name}: assert property (p_rst_cause_sticky_{rs.name})",
                    f'        else $error("[CRG_SVA] rst_cause_flag_{rs.name} cleared without reg_rst_cause_clr_{rs.name}!");',
                ]
            )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 6. RST_MASK Masking Effectiveness
    # -------------------------------------------------------------------------
    if crg.rst_mask_sources:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 6. RST_MASK Masking Effectiveness")
        body_lines.append("    //--------------------------------------------------------------------------")
        dis_rm = f"!{p_por_dft} || {p_dft_rb}"
        debug_gated = _has_debug_gated_rst_mask(crg)
        p_lcs = _add_port("lcs_debug_en", "lcs_debug_en") if debug_gated else ""
        for rs in crg.rst_mask_sources:
            p_msk = _add_port(f"reg_rst_mask_{rs.name}", f"reg_rst_mask_{rs.name}")
            p_mout = _add_port(f"rst_mask_out_n_{rs.name}", f"u_rst_tree.u_rst_mask_{rs.name}.rst_out_n")
            if debug_gated:
                p_rsrc = _add_port(f"rst_src_{rs.name}", rs.name)
                unmasked_expr = p_rsrc if rs.active_low else f"(~{p_rsrc})"
                body_lines.extend(
                    [
                        f"    property p_rst_mask_{rs.name};",
                        f"        @(posedge {p_apb_clk}) disable iff ({dis_rm})",
                        f"        ({p_msk} && {p_lcs}) |-> ({p_mout} == 1'b1);",
                        "    endproperty",
                        f"    a_rst_mask_{rs.name}: assert property (p_rst_mask_{rs.name})",
                        f'        else $error("[CRG_SVA] DEBUG_GATED RST_MASK \'{rs.name}\' failed to mask reset output!");',
                        f"    property p_rst_mask_mission_{rs.name};",
                        f"        @(posedge {p_apb_clk}) disable iff ({dis_rm})",
                        f"        (!{p_lcs}) |-> ({p_mout} == {unmasked_expr});",
                        "    endproperty",
                        f"    a_rst_mask_mission_{rs.name}: assert property (p_rst_mask_mission_{rs.name})",
                        f'        else $error("[CRG_SVA] Mission mode (!lcs_debug_en) MUST NOT mask reset \'{rs.name}\'!");',
                    ]
                )
            else:
                body_lines.extend(
                    [
                        f"    property p_rst_mask_{rs.name};",
                        f"        @(posedge {p_apb_clk}) disable iff ({dis_rm})",
                        f"        {p_msk} |-> ({p_mout} == 1'b1);",
                        "    endproperty",
                        f"    a_rst_mask_{rs.name}: assert property (p_rst_mask_{rs.name})",
                        f'        else $error("[CRG_SVA] RST_MASK \'{rs.name}\' failed to mask reset output!");',
                    ]
                )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 7. CSR Bus (APB3/APB4/AXI4-Lite) Protocol & X-Propagation Guard
    # -------------------------------------------------------------------------
    dis_apb = f"!{p_apb_rst} || {p_dft_sm}"
    if cfg.csr_cpuif == "axi4-lite-flat":
        p_awrdy = _add_port("s_axil_awready", "s_axil_awready")
        p_wrdy = _add_port("s_axil_wready", "s_axil_wready")
        p_bvld = _add_port("s_axil_bvalid", "s_axil_bvalid")
        p_bresp = _add_port("s_axil_bresp", "s_axil_bresp", width=2)
        p_arrdy = _add_port("s_axil_arready", "s_axil_arready")
        p_rvld = _add_port("s_axil_rvalid", "s_axil_rvalid")
        p_rresp = _add_port("s_axil_rresp", "s_axil_rresp", width=2)
        body_lines.extend(
            [
                "    //--------------------------------------------------------------------------",
                "    // 7. AXI4-Lite CSR Response & X-Propagation Guard",
                "    //--------------------------------------------------------------------------",
                "`ifndef FORMAL",
                "`ifndef JASPER",
                "    property p_axil_ctrl_no_x;",
                f"        @(posedge {p_apb_clk}) disable iff ({dis_apb})",
                f"        !$isunknown({{{p_awrdy}, {p_wrdy}, {p_bvld}, {p_arrdy}, {p_rvld}}});",
                "    endproperty",
                "    a_axil_ctrl_no_x: assert property (p_axil_ctrl_no_x)",
                '        else $error("[CRG_SVA] AXI4-Lite ready/valid outputs contain X/Z!");',
                "    property p_axil_resp_no_x;",
                f"        @(posedge {p_apb_clk}) disable iff ({dis_apb})",
                f"        ({p_bvld} |-> !$isunknown({p_bresp})) and ({p_rvld} |-> !$isunknown({p_rresp}));",
                "    endproperty",
                "    a_axil_resp_no_x: assert property (p_axil_resp_no_x)",
                '        else $error("[CRG_SVA] AXI4-Lite bresp/rresp contains X/Z while valid!");',
                "`endif",
                "`endif",
                "",
            ]
        )
    else:
        p_oob = _add_port("apb_addr_oob", "apb_addr_oob")
        p_psel = _add_port("s_apb_psel", "s_apb_psel")
        p_pen = _add_port("s_apb_penable", "s_apb_penable")
        p_prdy = _add_port("s_apb_pready", "s_apb_pready")
        p_perr = _add_port("s_apb_pslverr", "s_apb_pslverr")
        p_prd = _add_port("s_apb_prdata", "s_apb_prdata", width=dw)
        body_lines.extend(
            [
                "    //--------------------------------------------------------------------------",
                "    // 7. APB Out-of-Bounds Protocol & X-Propagation Guard",
                "    //--------------------------------------------------------------------------",
                "    property p_apb_oob_resp;",
                f"        @(posedge {p_apb_clk}) disable iff ({dis_apb})",
                f"        ({p_oob} && {p_psel} && {p_pen}) |-> ({p_prdy} && {p_perr} && ({p_prd} == '0));",
                "    endproperty",
                "    a_apb_oob_resp: assert property (p_apb_oob_resp)",
                '        else $error("[CRG_SVA] APB OOB access did not return pready=1, pslverr=1, prdata=0!");',
                "`ifndef FORMAL",
                "`ifndef JASPER",
                "    property p_apb_ctrl_no_x;",
                f"        @(posedge {p_apb_clk}) disable iff ({dis_apb})",
                f"        !$isunknown({{{p_prdy}, {p_perr}}});",
                "    endproperty",
                "    a_apb_ctrl_no_x: assert property (p_apb_ctrl_no_x)",
                '        else $error("[CRG_SVA] APB s_apb_pready/s_apb_pslverr contains X/Z!");',
                "`endif",
                "`endif",
                "",
            ]
        )

    # -------------------------------------------------------------------------
    # 8. PLL Lock Gate Safety (Zero Unlocked VCO Leakage)
    # -------------------------------------------------------------------------
    if crg.locked_plls:
        body_lines.append("    //--------------------------------------------------------------------------")
        body_lines.append("    // 8. PLL Lock Gate Safety (Zero Unlocked VCO Leakage)")
        body_lines.append("    //--------------------------------------------------------------------------")
        p_dft_pb = _add_port("dft_pll_bypass", cfg.dft_pll_bypass)
        dis_pll = f"!{p_por_dft} || {p_dft_sm} || {p_dft_pb} || {p_dft_rb}"
        for pll in crg.locked_plls:
            pn = pll.name
            p_pclk = _add_port(f"pll_clk_{pn}", pn)
            p_lsync = _add_port(f"pll_lock_sync_{pn}", f"u_clk_tree.u_pll_gate_{pn}.pll_lock_sync")
            p_esync = _add_port(f"pll_en_sync_{pn}", f"u_clk_tree.u_pll_gate_{pn}.pll_en_sync")
            p_pgated = _add_port(f"pll_gated_{pn}", f"u_clk_tree.u_pll_gate_{pn}.pll_gated")
            body_lines.extend(
                [
                    f"    property p_pll_unlock_clr_en_{pn};",
                    f"        @(posedge {p_pclk}) disable iff ({dis_pll})",
                    f"        (!{p_lsync}) |-> ({p_esync} == 1'b0);",
                    "    endproperty",
                    f"    a_pll_unlock_clr_en_{pn}: assert property (p_pll_unlock_clr_en_{pn})",
                    f'        else $error("[CRG_SVA] PLL \'{pn}\' pll_en_sync not cleared on unlock!");',
                    f"    property p_pll_unlock_no_leak_{pn};",
                    f"        @(negedge {p_pclk}) disable iff ({dis_pll})",
                    f"        (!{p_lsync} && $past(!{p_lsync})) |-> ({p_pgated} == 1'b0);",
                    "    endproperty",
                    f"    a_pll_unlock_no_leak_{pn}: assert property (p_pll_unlock_no_leak_{pn})",
                    f'        else $error("[CRG_SVA] PLL \'{pn}\' leaked unlocked VCO pulse on pll_gated!");',
                    f"    c_pll_lock_seq_{pn}: cover property (@(posedge {p_pclk}) disable iff ({dis_pll}) $rose({p_lsync}) ##[1:$] $rose({p_esync}));",
                ]
            )
        body_lines.append("")

    # -------------------------------------------------------------------------
    # 9. CLK_EN_STATUS_* Physical Clock-Stop Safety Guarantee
    # -------------------------------------------------------------------------
    if cfg.enable_clk_en_status:
        clk_stat_nodes = [
            crg.clk_nodes_map[c]
            for c in crg.clk_topo_order
            if (
                (crg.clk_nodes_map[c].cell_type == "ICG" and crg.clk_nodes_map[c].sw_ctrl)
                or (crg.clk_nodes_map[c].cell_type in {"SYNC_DIV", "CLKEN"} and crg.clk_nodes_map[c].icg_sw_ctrl)
            )
        ]
        if clk_stat_nodes:
            body_lines.append("    //--------------------------------------------------------------------------")
            body_lines.append("    // 9. CLK_EN_STATUS_* Physical Clock-Stop Safety Guarantee")
            body_lines.append("    //--------------------------------------------------------------------------")
            p_dft_se = _add_port("dft_scan_en", cfg.dft_scan_en)
            p_dft_cg = _add_port("dft_cg_en", cfg.dft_cg_en)
            dis_ces = f"!{p_por_dft} || {p_dft_sm} || {p_dft_se} || {p_dft_cg} || {p_dft_rb}"
            locked_names = {s.name for s in crg.locked_plls}
            unlocked_pll_names = {
                s.name for s in crg.spec.clk_sources
                if s.src_type in {"PLL", "LOCAL_PLL"} and not s.has_lock
            }
            scan_bypass_names = {
                s.name for s in crg.spec.clk_sources
                if s.src_type in {"OSC", "PAD"} and s.name != cfg.dft_scan_clk
            }

            def _clk_tree_p_net(p: str) -> str:
                if p in locked_names:
                    return f"{p}_gated"
                if p in scan_bypass_names or p in unlocked_pll_names:
                    return f"{p}_scan_safe"
                return p

            for node in clk_stat_nodes:
                cname = node.name
                par = node.parents[0]
                p_net = _clk_tree_p_net(par)
                p_pclk = _add_port(f"ces_pclk_{p_net}", f"u_clk_tree.{p_net}")
                p_stat = _add_port(f"clk_en_stat_{cname}", f"clk_en_stat_{cname}")
                if node.cell_type == "CLKEN":
                    p_out = _add_port(f"clken_out_{cname}", f"u_clk_tree.{cname}")
                    body_lines.extend(
                        [
                            f"    property p_clk_en_stat_stop_{cname};",
                            f"        @(posedge {p_pclk}) disable iff ({dis_ces})",
                            f"        (!{p_stat}) |-> ({p_out} == 1'b0);",
                            "    endproperty",
                            f"    a_clk_en_stat_stop_{cname}: assert property (p_clk_en_stat_stop_{cname})",
                            f'        else $error("[CRG_SVA] CLKEN \'{cname}\' active while clk_en_stat==0!");',
                        ]
                    )
                else:
                    p_out = _add_port(f"clk_out_{cname}", f"u_clk_tree.{cname}")
                    body_lines.extend(
                        [
                            f"    property p_clk_en_stat_stop_{cname};",
                            f"        @(negedge {p_pclk}) disable iff ({dis_ces})",
                            f"        (!{p_stat}) |-> ({p_out} == 1'b0);",
                            "    endproperty",
                            f"    a_clk_en_stat_stop_{cname}: assert property (p_clk_en_stat_stop_{cname})",
                            f'        else $error("[CRG_SVA] Clock \'{cname}\' toggled while clk_en_stat==0!");',
                        ]
                    )
            body_lines.append("")

    # -------------------------------------------------------------------------
    # 10. RST_STATUS_* Settled Reset Consistency
    # -------------------------------------------------------------------------
    if cfg.enable_rst_status:
        rst_stat_nodes = [
            crg.rst_nodes_map[r]
            for r in crg.rst_topo_order
            if crg.rst_nodes_map[r].sw_ctrl
        ]
        if rst_stat_nodes:
            body_lines.append("    //--------------------------------------------------------------------------")
            body_lines.append("    // 10. RST_STATUS_* Settled Reset Consistency")
            body_lines.append("    //--------------------------------------------------------------------------")
            dis_rs = f"!{p_por_dft} || {p_dft_sm} || {p_dft_rb}"
            for rn in rst_stat_nodes:
                rname = rn.name
                out_drv_n = rname if rn.active_low else f"{rname}_int_n"
                p_rstat = _add_port(f"rst_stat_{rname}", f"rst_stat_{rname}")
                p_rdrv = _add_port(f"rst_drv_n_{rname}", f"u_rst_tree.{out_drv_n}")
                if rname in crg.cbc_by_rst:
                    sclk = crg.cbc_by_rst[rname].parent_clk
                    p_sclk = _add_port(f"rs_clk_{sclk}", f"u_rst_tree.{sclk}")
                    body_lines.extend(
                        [
                            f"    property p_rst_stat_consist_{rname};",
                            f"        @(posedge {p_sclk}) disable iff ({dis_rs})",
                            f"        (!{p_rdrv}) |-> ({p_rstat} == 1'b0);",
                            "    endproperty",
                            f"    a_rst_stat_consist_{rname}: assert property (p_rst_stat_consist_{rname})",
                            f'        else $error("[CRG_SVA] CBC rst_stat_{rname}==1 while reset asserted!");',
                            f"    c_rst_stat_cycle_{rname}: cover property (@(posedge {p_sclk}) disable iff ({dis_rs}) $fell({p_rstat}) ##[1:$] $rose({p_rstat}));",
                        ]
                    )
                elif rn.rst_mode == "ASYNC_PASS" or rn.sync_clk.upper() == "ASYNC":
                    body_lines.extend(
                        [
                            f"    property p_rst_stat_consist_{rname};",
                            f"        @(posedge {p_apb_clk}) disable iff ({dis_rs})",
                            f"        {p_rstat} == {p_rdrv};",
                            "    endproperty",
                            f"    a_rst_stat_consist_{rname}: assert property (p_rst_stat_consist_{rname})",
                            f'        else $error("[CRG_SVA] ASYNC_PASS rst_stat_{rname} mismatches reset output!");',
                        ]
                    )
                else:
                    sclk = _effective_rst_sync_clk(crg, rn.sync_clk)
                    p_sclk = _add_port(f"rs_clk_{sclk}", f"u_rst_tree.{sclk}")
                    body_lines.extend(
                        [
                            f"    property p_rst_stat_consist_{rname};",
                            f"        @(posedge {p_sclk}) disable iff ({dis_rs})",
                            f"        (!{p_rdrv}) |-> ({p_rstat} == 1'b0);",
                            "    endproperty",
                            f"    a_rst_stat_consist_{rname}: assert property (p_rst_stat_consist_{rname})",
                            f'        else $error("[CRG_SVA] SYNC rst_stat_{rname}==1 while reset asserted!");',
                            f"    c_rst_stat_cycle_{rname}: cover property (@(posedge {p_sclk}) disable iff ({dis_rs}) $fell({p_rstat}) ##[1:$] $rose({p_rstat}));",
                        ]
                    )
            body_lines.append("")

    # Format explicit module port list & bind port map
    port_decls: list[str] = []
    for idx, (pname, width, _host) in enumerate(ports):
        comma = "," if idx < len(ports) - 1 else ""
        if width == 1:
            port_decls.append(f"    input logic        {pname}{comma}")
        else:
            port_decls.append(f"    input logic [{width-1:2d}:0] {pname}{comma}")

    max_plen = max(len(pname) for pname, _, _ in ports)
    bind_conns: list[str] = []
    for idx, (pname, _w, host_expr) in enumerate(ports):
        comma = "," if idx < len(ports) - 1 else ""
        bind_conns.append(f"    .{pname:<{max_plen}} ({host_expr}){comma}")

    sha = get_active_spec_sha256() or compute_spec_sha256(getattr(crg.spec, "source_file", ""))
    sha_lines = [f"// Spec-SHA256 : {sha}"] if sha else []
    lines: list[str] = [
        "//==============================================================================",
        f"// Module : {sva_mod}",
        f"// Target : {mod} (Zero-Intrusive SVA & Functional Coverage via SystemVerilog bind)",
        *sha_lines,
        "// Macros :",
        "//   SYNTHESIS        - Skips entire file during synthesis & LEC",
        "//   VERILATOR        - Skips concurrent SVA blocks for clean Verilator -Wall lint/sim",
        "//   CRG_SVA_AUTO_BIND - Opt-in auto `bind` (disabled by default; define to enable)",
        "// AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "//==============================================================================",
        "",
        "`ifndef SYNTHESIS",
        "",
        "/* verilator lint_off UNUSEDSIGNAL */",
        "`timescale 1ns/1ps",
        f"module {sva_mod} (",
        *port_decls,
        ");",
        "/* verilator lint_on UNUSEDSIGNAL */",
        "",
        "`ifndef VERILATOR",
        "",
        *body_lines,
        "",
        "`endif // VERILATOR",
        "",
        "endmodule",
        "",
        "`ifdef CRG_SVA_AUTO_BIND",
        f"bind {mod} {sva_mod} u_{sva_mod} (",
        *bind_conns,
        ");",
        "`endif // CRG_SVA_AUTO_BIND",
        "",
        "`endif // SYNTHESIS",
        "",
    ]
    return "\n".join(lines)


def write_sva_files(crg: AnalyzedCrg, out_dir: Path) -> list[Path]:
    """Write standalone `<mod>_sva.sv` and `<mod>_sva.f` under `<out>/dv/`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name
    p_sva = out_dir / f"{mod}_sva.sv"
    p_flist = out_dir / f"{mod}_sva.f"
    sha = get_active_spec_sha256() or compute_spec_sha256(getattr(crg.spec, "source_file", ""))

    with provenance_context(sha):
        p_sva.write_text(generate_sva_sv(crg), encoding="utf-8")
        write_script(
            p_flist,
            "\n".join(
                [
                    f"// DV-only SVA filelist for {mod} (DO NOT include in synthesis crg_filelist.f)",
                    f"./{mod}_sva.sv",
                    "",
                ]
            ),
        )
    return [p_sva, p_flist]
