"""Multi-CRG SoC Stitching, Inter-CRG Topological Ordering & Global Cross-Subsystem DRC."""

from __future__ import annotations

import copy
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .graph import AnalyzedCrg, ResolvedMode, check_warm_mux_branches, solve_single_mode
from .schema import ASIL_RANK, OperatingMode, SpecValidationError


@dataclass
class CrossLink:
    kind: str           # "CLOCK" | "RESET"
    src_crg: str
    src_subsys: str
    src_signal: str
    dst_crg: str
    dst_subsys: str
    dst_signal: str
    freq_mhz_max: float = 0.0
    is_shared_root: bool = False  # True when src_signal is an input root (e.g. chip-level por_rst_n), not an output port


@dataclass
class ExternalBoundaryPin:
    kind: str           # "CLOCK" | "RESET"
    from_crg: str
    up_sig: str
    dst_crg: str
    dst_subsys: str
    dst_signal: str
    freq_mhz_max: float = 0.0
    active_low: bool = True
    async_group: str = ""


@dataclass
class PllInventoryItem:
    crg_module: str
    subsys_name: str
    pll_name: str
    src_type: str
    ref_clk: str
    freq_mhz_max: float
    async_group: str
    has_lock: bool
    description: str


@dataclass
class StitchedSoc:
    crgs: list[AnalyzedCrg]
    crg_by_mod: dict[str, AnalyzedCrg]
    clock_links: list[CrossLink]
    reset_links: list[CrossLink]
    plls: list[PllInventoryItem]
    mode_items: list[tuple[str, str, ResolvedMode]]  # (crg_id, subsys, ResolvedMode)
    warnings: list[str] = field(default_factory=list)
    entry_crg_id: str = ""
    scope_name: str = "soc_full"
    is_partial: bool = False
    rel_hier_by_crg: dict[str, str] = field(default_factory=dict)
    rel_block_hier_by_crg: dict[str, str] = field(default_factory=dict)
    mount_prefix_by_crg: dict[str, str] = field(default_factory=dict)
    external_clk_ins: list[ExternalBoundaryPin] = field(default_factory=list)
    external_rst_ins: list[ExternalBoundaryPin] = field(default_factory=list)
    mode_map: dict[str, dict[str, ResolvedMode]] = field(default_factory=dict)
    has_bidirectional_links: bool = False


def _validate_signal_dag(
    crgs: list[AnalyzedCrg],
    clock_links: list[CrossLink],
    reset_links: list[CrossLink],
    errors: list[str],
) -> bool:
    """Validate that the full cross-CRG signal-level graph (clocks + resets) is a DAG.
    Allows bidirectional CRG pairs (e.g. Top -> Sub refclk AND Sub -> Top recovered clk / clk_obs_out)
    while rejecting any true signal-level combinational/clock/reset cycle!
    """
    adj: dict[tuple[str, str, str], set[tuple[str, str, str]]] = defaultdict(set)
    indeg: dict[tuple[str, str, str], int] = {}

    def _add_node(nid: tuple[str, str, str]) -> None:
        if nid not in indeg:
            indeg[nid] = 0

    def _add_edge(u: tuple[str, str, str], v: tuple[str, str, str]) -> None:
        _add_node(u)
        _add_node(v)
        if v not in adj[u]:
            adj[u].add(v)
            indeg[v] += 1

    for c in crgs:
        cid = c.spec.config.crg_id
        for s in c.spec.clk_sources:
            _add_node(("CLK", cid, s.name))
            if s.ref_clk and (s.ref_clk in c.clk_sources_map or s.ref_clk in c.clk_nodes_map):
                _add_edge(("CLK", cid, s.ref_clk), ("CLK", cid, s.name))
        for n in c.spec.clk_nodes:
            _add_node(("CLK", cid, n.name))
            for p in n.parents:
                _add_edge(("CLK", cid, p), ("CLK", cid, n.name))
        if c.spec.config.enable_clk_obs and c.clk_obs_sources:
            _add_node(("CLK", cid, "clk_obs_out"))
            for obs_s in c.clk_obs_sources:
                _add_edge(("CLK", cid, obs_s), ("CLK", cid, "clk_obs_out"))
        for rs in c.spec.rst_sources:
            _add_node(("RST", cid, rs.name))
        for rn in c.spec.rst_nodes:
            _add_node(("RST", cid, rn.name))
            for p in rn.parents:
                _add_edge(("RST", cid, p), ("RST", cid, rn.name))

    for lk in clock_links:
        if lk.src_crg == lk.dst_crg:
            errors.append(
                f"Cross-CRG DRC: self-referential CLOCK dependency detected on '{lk.src_crg}.{lk.dst_signal}'"
            )
            continue
        _add_edge(("CLK", lk.src_crg, lk.src_signal), ("CLK", lk.dst_crg, lk.dst_signal))

    for lk in reset_links:
        if lk.src_crg == lk.dst_crg:
            errors.append(
                f"Cross-CRG DRC: self-referential RESET dependency detected on '{lk.src_crg}.{lk.dst_signal}'"
            )
            continue
        _add_edge(("RST", lk.src_crg, lk.src_signal), ("RST", lk.dst_crg, lk.dst_signal))

    q: deque[tuple[str, str, str]] = deque(n for n, d in indeg.items() if d == 0)
    visited = 0
    while q:
        cur = q.popleft()
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)

    if visited != len(indeg):
        stuck_sigs = sorted(f"{cid}.{sig}" for (_, cid, sig), d in indeg.items() if d > 0)
        stuck_crgs = sorted({cid for (_, cid, _), d in indeg.items() if d > 0})
        errors.append(
            f"Cross-CRG DRC: cyclic clock/reset dependency detected across CRG modules {stuck_crgs} "
            f"(signals: {', '.join(stuck_sigs[:12])})"
        )
        return False
    return True


def _topo_order_crgs(
    crgs: list[AnalyzedCrg],
    links: list[CrossLink],
    errors: list[str],
    *,
    allow_bidirectional: bool = True,
) -> tuple[list[AnalyzedCrg], bool]:
    """Topologically order CRGs from upstream producers to downstream consumers.
    When signal-level DAG is valid, bidirectional CRG pairs are ordered deterministically (TOP first).
    """
    by_mod = {c.spec.config.crg_id: c for c in crgs}
    adj: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {m: 0 for m in by_mod}

    for lnk in links:
        if lnk.src_crg == lnk.dst_crg:
            continue
        if lnk.dst_crg not in adj[lnk.src_crg]:
            adj[lnk.src_crg].add(lnk.dst_crg)
            indeg[lnk.dst_crg] += 1

    def _sort_key(mod: str) -> tuple[int, str]:
        c = by_mod[mod]
        return (0 if c.spec.config.crg_role == "TOP" else 1, mod)

    ready = sorted((m for m, d in indeg.items() if d == 0), key=_sort_key)
    q: deque[str] = deque(ready)
    result_mods: list[str] = []

    while q:
        cur = q.popleft()
        result_mods.append(cur)
        newly_ready: list[str] = []
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            merged = sorted(list(q) + newly_ready, key=_sort_key)
            q = deque(merged)

    if len(result_mods) != len(by_mod):
        remaining = sorted(set(by_mod) - set(result_mods), key=_sort_key)
        if not allow_bidirectional:
            errors.append(
                f"Cross-CRG DRC: cyclic clock/reset dependency detected across CRG modules: {remaining}"
            )
        result_mods.extend(remaining)
        return [by_mod[m] for m in result_mods], True

    return [by_mod[m] for m in result_mods], False


def stitch_soc_crgs(crgs: list[AnalyzedCrg], *, entry_crg_id: str = "") -> StitchedSoc:
    errors: list[str] = []
    warnings: list[str] = []

    if not crgs:
        raise SpecValidationError(["Cross-CRG: at least one CRG is required"])
    initial = sorted(crgs, key=lambda c: (0 if c.spec.config.crg_role == "TOP" else 1, c.spec.config.crg_id))

    if sum(c.spec.config.crg_role == "TOP" for c in initial) > 1:
        errors.append("Cross-CRG: more than one TOP was specified")
    seen_por = {}
    seen_ports = {}
    for c in initial:
        cfg = c.spec.config
        for rst in c.spec.rst_sources:
            if rst.src_type == "POR" and seen_por.setdefault(rst.name, rst.active_low) != rst.active_low:
                errors.append(f"Conflicting POR polarity for {rst.name}")
        for src in c.spec.clk_sources:
            if src.src_type not in {"OSC", "PAD", "PLL", "LOCAL_PLL"}:
                continue
            if not src.source_pin and (cfg.mount_path or src.src_type in {"PLL", "LOCAL_PLL"}):
                continue
            port = src.source_pin or src.name
            if "/" in port or port.upper() == "CRG_PIN":
                continue
            if port in seen_ports:
                errors.append(f"Duplicate clock port {port} in {seen_ports[port]} and {cfg.crg_id}. Use TOP_IN for shared roots.")
            seen_ports[port] = cfg.crg_id

    def _rtl_sig(ac: AnalyzedCrg) -> tuple[object, ...]:
        from .gen_rtl import _atspeed_sel_for_mux
        cfg_i = ac.spec.config
        return (
            tuple(sorted(ac.clk_anchor_inst.items())),
            tuple(_atspeed_sel_for_mux(ac, n.parents) for n in ac.spec.clk_nodes if n.cell_type in {"MUX","GF_MUX"}),
            tuple((s.name, s.src_type, s.has_lock, s.ref_clk) for s in ac.spec.clk_sources),
            tuple((r.name, r.src_type, r.active_low) for r in ac.spec.rst_sources),
            tuple(
                (
                    n.name, n.channel_name, n.cell_type, tuple(n.parents), n.div_min, n.div_max, n.div_default,
                    n.sw_ctrl, n.icg_sw_ctrl, n.hw_cg, n.hw_clk_ack, n.sync_div_mode,
                    n.clken_leading, n.default_en, n.dft_bypass, n.export_port, n.sync_group,
                )
                for n in ac.spec.clk_nodes
            ),
            tuple(
                (
                    rn.name, tuple(rn.parents), rn.sync_clk, rn.sync_stages, rn.rst_mode,
                    tuple(rn.cbc_clks), rn.sw_ctrl, rn.default_deassert, rn.active_low,
                    rn.dft_bypass, rn.export_port,
                )
                for rn in ac.spec.rst_nodes
            ),
            tuple(
                (r.name, r.offset, r.cold_reset, r.has_set_clr, tuple((f.kind, f.swmod, f.singlepulse, f.field_name, f.lsb, f.msb, f.reset_val) for f in r.fields))
                for r in ac.registers
            ),
            cfg_i.csr_cpuif,
            cfg_i.apb_addr_width,
            cfg_i.apb_data_width,
            cfg_i.occ_capture_pulses,
            cfg_i.cbc_pre_cycles,
            cfg_i.cbc_hold_cycles,
            cfg_i.cbc_post_cycles,
            cfg_i.clk_obs_div_bits,
            cfg_i.auto_clk_anchor,
            cfg_i.enable_clk_obs,
            cfg_i.enable_clk_en_status,
            cfg_i.enable_rst_status,
            cfg_i.dft_occ_mode,
            cfg_i.rst_mask_mode,
            cfg_i.cdc_sync_stages,
            cfg_i.default_rst_sync_stages,
            cfg_i.export_hw_status,
            cfg_i.apb_clk_name,
            cfg_i.apb_rst_name,
            cfg_i.por_rst_name,
            cfg_i.dft_scan_mode,
            cfg_i.dft_atpg_mode,
            cfg_i.dft_atspeed_mode,
            cfg_i.dft_scan_en,
            cfg_i.dft_cg_en,
            cfg_i.dft_rst_bypass,
            cfg_i.dft_rst_n,
            cfg_i.dft_scan_clk,
            cfg_i.dft_occ_bypass,
            cfg_i.dft_pll_bypass,
        )

    crg_by_mod: dict[str, AnalyzedCrg] = {}
    seen_by_rtl_mod: dict[str, AnalyzedCrg] = {}
    apb_windows: list[tuple[int, int, str]] = []
    for c in initial:
        m = c.spec.config.crg_id
        if m in crg_by_mod:
            errors.append(f"Duplicate CRG instance/module ID '{m}' across input CRG specs")
        crg_by_mod[m] = c
        rtl_mod = c.spec.config.module_name
        if rtl_mod in seen_by_rtl_mod:
            prev_c = seen_by_rtl_mod[rtl_mod]
            if _rtl_sig(prev_c) != _rtl_sig(c):
                errors.append(
                    f"Duplicate RTL module_name '{rtl_mod}' across incompatible CRG specs "
                    f"('{prev_c.spec.config.crg_id}' vs '{m}'): use distinct module_name or mount one spec repeatedly via [SUB_CRGS]"
                )
        else:
            seen_by_rtl_mod[rtl_mod] = c
        warnings.extend(c.warnings)
        if c.spec.config.apb_base_addr_explicit:
            try:
                base = int(c.spec.config.apb_base_addr.replace("_", ""), 0)
                size = 1 << c.spec.config.apb_addr_width
                if base % size:
                    errors.append(f"{m}: APB base must be aligned to {size} bytes")
                apb_windows.append((base, base + size, m))
            except ValueError:
                pass

    # Cross-CRG APB base-address aperture overlap DRC (only across explicit base addresses)
    apb_windows.sort()
    for i in range(len(apb_windows) - 1):
        b0, e0, m0 = apb_windows[i]
        b1, e1, m1 = apb_windows[i + 1]
        if b1 < e0:
            errors.append(
                f"Cross-CRG APB Overlap: '{m0}' [0x{b0:08X}..0x{e0-1:08X}] overlaps "
                f"'{m1}' [0x{b1:08X}..0x{e1-1:08X}]"
            )

    # Auto-assign non-overlapping window-aligned placeholder bases for CRGs with omitted apb_base_addr
    # (delegated to top-level SoC Map in soc_csr_gen) so soc_crg_top.rdl/.xlsx stays valid.
    unassigned = [c for c in initial if not c.spec.config.apb_base_addr_explicit]
    if unassigned:
        cursor = max((e for _, e, _ in apb_windows), default=0)
        for c in unassigned:
            size = 1 << c.spec.config.apb_addr_width
            aligned = ((cursor + size - 1) // size) * size
            c.spec.config.apb_base_addr = f"0x{aligned:08X}"
            cursor = aligned + size
            warnings.append(
                f"{c.spec.config.crg_id}: apb_base_addr omitted (SoC-managed); "
                f"assigned placeholder {c.spec.config.apb_base_addr} in aggregated CSR map."
            )

    clk_providers: dict[str, list[AnalyzedCrg]] = {}
    rst_providers: dict[str, list[AnalyzedCrg]] = {}
    for c in initial:
        for n in c.spec.clk_nodes:
            if n.export_port:
                clk_providers.setdefault(n.name, []).append(c)
        for s in c.spec.clk_sources:
            if s.src_type != "TOP_IN":
                clk_providers.setdefault(s.name, []).append(c)
        if c.spec.config.enable_clk_obs and c.clk_obs_sources:
            clk_providers.setdefault("clk_obs_out", []).append(c)

        for rn in c.spec.rst_nodes:
            if rn.export_port:
                rst_providers.setdefault(rn.name, []).append(c)
        for rs in c.spec.rst_sources:
            if rs.src_type != "TOP_IN":
                rst_providers.setdefault(rs.name, []).append(c)

    clock_links: list[CrossLink] = []
    reset_links: list[CrossLink] = []
    external_clk_ins: list[ExternalBoundaryPin] = []
    external_rst_ins: list[ExternalBoundaryPin] = []
    is_partial = bool(initial) and not any(c.spec.config.crg_role == "TOP" for c in initial)

    def _scope_rank(consumer: AnalyzedCrg, provider: AnalyzedCrg) -> tuple[int, int, int, str]:
        c_path = consumer.spec.config.mount_path.strip("/")
        c_parent = consumer.spec.config.mount_scope.strip("/")
        p_path = provider.spec.config.mount_path.strip("/")
        p_parent = provider.spec.config.mount_scope.strip("/")
        if c_path and p_path == c_parent:
            s_rank = 0  # Direct parent
            depth_neg = 0
        elif p_parent == c_parent:
            s_rank = 1  # Same-parent sibling
            depth_neg = 0
        elif not p_path or (c_parent and c_parent.startswith(p_path + "/")):
            s_rank = 2  # Higher ancestor (deeper wins)
            depth_neg = -(len(p_path.split("/")) if p_path else 0)
        else:
            s_rank = 3  # Collateral branch
            depth_neg = 0
        r_rank = 0 if provider.spec.config.crg_role == "TOP" else 1
        return (s_rank, depth_neg, r_rank, provider.spec.config.crg_id)

    def _resolve_from_crg(consumer: AnalyzedCrg, ref: str) -> AnalyzedCrg | None | str:
        """Resolve from_crg by exact crg_id or scoped mount_id/module_name.
        Returns AnalyzedCrg if unique, None if not in stitch set, 'SELF' on self-ref, or 'AMBIGUOUS' on conflict.
        """
        mod = consumer.spec.config.crg_id
        exact = crg_by_mod.get(ref)
        if exact is not None:
            if exact.spec.config.crg_id == mod:
                return "SELF"
            return exact
        if ref == consumer.spec.config.mount_id or ref == consumer.spec.config.module_name:
            other_cands = [
                p for p in initial
                if p.spec.config.crg_id != mod
                and (p.spec.config.mount_id == ref or p.spec.config.module_name == ref)
            ]
            if not other_cands:
                return "SELF"
        cands = [
            p for p in initial
            if p.spec.config.crg_id != mod
            and (p.spec.config.mount_id == ref or p.spec.config.module_name == ref)
        ]
        if not cands:
            return None
        cands.sort(key=lambda p: _scope_rank(consumer, p))
        best_rank = _scope_rank(consumer, cands[0])[:3]
        tied = [p for p in cands if _scope_rank(consumer, p)[:3] == best_rank]
        if len(tied) > 1:
            return "AMBIGUOUS"
        return tied[0]

    for c in initial:
        mod = c.spec.config.crg_id
        sub = c.spec.config.subsys_name

        for s in c.spec.clk_sources:
            if s.src_type != "TOP_IN":
                continue
            up_sig = s.src_signal or s.name
            provider: AnalyzedCrg | None = None
            if s.from_crg:
                cand_res = _resolve_from_crg(c, s.from_crg)
                if cand_res == "SELF":
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' self-references its own CRG '{s.from_crg}'"
                    )
                    continue
                if cand_res == "AMBIGUOUS":
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' from_crg '{s.from_crg}' is ambiguous across scopes"
                    )
                    continue
                if cand_res is None:
                    if is_partial:
                        external_clk_ins.append(
                            ExternalBoundaryPin(
                                kind="CLOCK",
                                from_crg=s.from_crg,
                                up_sig=up_sig,
                                dst_crg=mod,
                                dst_subsys=sub,
                                dst_signal=s.name,
                                freq_mhz_max=s.freq_mhz_max,
                                async_group=s.async_group,
                            )
                        )
                    else:
                        errors.append(f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' unknown from_crg '{s.from_crg}'")
                    continue
                cand = cand_res
                if (
                    (up_sig in cand.clk_nodes_map and cand.clk_nodes_map[up_sig].export_port)
                    or (up_sig in cand.clk_sources_map and cand.clk_sources_map[up_sig].src_type != "TOP_IN")
                    or (up_sig == "clk_obs_out" and cand.spec.config.enable_clk_obs and bool(cand.clk_obs_sources))
                ):
                    provider = cand
                else:
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' (upstream '{up_sig}') is not exported by '{s.from_crg}'"
                    )
                    continue
            else:
                cands = [p for p in clk_providers.get(up_sig, []) if p.spec.config.crg_id != mod]
                if not cands:
                    if is_partial:
                        external_clk_ins.append(
                            ExternalBoundaryPin(
                                kind="CLOCK",
                                from_crg="",
                                up_sig=up_sig,
                                dst_crg=mod,
                                dst_subsys=sub,
                                dst_signal=s.name,
                                freq_mhz_max=s.freq_mhz_max,
                                async_group=s.async_group,
                            )
                        )
                    else:
                        errors.append(
                            f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' (upstream '{up_sig}') has no matching upstream export"
                        )
                    continue
                cands.sort(key=lambda p: _scope_rank(c, p))
                if len(cands) > 1 and _scope_rank(c, cands[0])[:3] == _scope_rank(c, cands[1])[:3]:
                    cand_names = [p.spec.config.crg_id for p in cands]
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' (upstream '{up_sig}') is ambiguous across providers "
                        f"{cand_names}; specify explicit from_crg"
                    )
                    continue
                provider = cands[0]

            # Guard: cannot import an upstream CLKEN data-enable pulse as a TOP_IN clock
            if up_sig in provider.clk_nodes_map and provider.clk_nodes_map[up_sig].cell_type == "CLKEN":
                errors.append(
                    f"Cross-CRG DRC: {mod} TOP_IN clock '{s.name}' references upstream CLKEN enable pulse "
                    f"'{up_sig}' in '{provider.spec.config.crg_id}' (CLKEN is a synchronous data enable, not a clock!)"
                )
                continue

            is_shared_root = (
                up_sig != "clk_obs_out"
                and up_sig not in provider.clk_nodes_map
                and up_sig in provider.clk_sources_map
            )
            if up_sig == "clk_obs_out":
                up_max = max(
                    (provider.clk_freq_max.get(cs, 0.0) for cs in provider.clk_obs_sources),
                    default=s.freq_mhz_max,
                ) / 2.0
            else:
                up_max = provider.clk_freq_max[up_sig]
            if abs(up_max - s.freq_mhz_max) / max(up_max, 1e-6) > 0.01:
                warnings.append(
                    f"Cross-CRG Freq Mismatch: {mod}.{s.name} declares max={s.freq_mhz_max:g} MHz, "
                    f"but upstream {provider.spec.config.crg_id}.{up_sig} produces max={up_max:g} MHz"
                )
            # Check async_group consistency when explicitly declared on both sides
            up_grps = set(provider.clk_async_groups.get(up_sig, []))
            if up_grps and s.async_group and s.async_group != f"grp_{s.name}" and s.async_group not in up_grps:
                warnings.append(
                    f"Cross-CRG Async Group Mismatch: {mod}.{s.name} declares async_group='{s.async_group}', "
                    f"upstream {provider.spec.config.crg_id}.{up_sig} has {sorted(up_grps)}"
                )
            clock_links.append(
                CrossLink(
                    kind="CLOCK",
                    src_crg=provider.spec.config.crg_id,
                    src_subsys=provider.spec.config.subsys_name,
                    src_signal=up_sig,
                    dst_crg=mod,
                    dst_subsys=sub,
                    dst_signal=s.name,
                    freq_mhz_max=up_max,
                    is_shared_root=is_shared_root,
                )
            )

        for rs in c.spec.rst_sources:
            if rs.src_type != "TOP_IN":
                continue
            up_sig = rs.src_signal or rs.name
            provider = None
            if rs.from_crg:
                cand_res = _resolve_from_crg(c, rs.from_crg)
                if cand_res == "SELF":
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN reset '{rs.name}' self-references its own CRG '{rs.from_crg}'"
                    )
                    continue
                if cand_res == "AMBIGUOUS":
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN reset '{rs.name}' from_crg '{rs.from_crg}' is ambiguous across scopes"
                    )
                    continue
                if cand_res is None:
                    if is_partial:
                        external_rst_ins.append(
                            ExternalBoundaryPin(
                                kind="RESET",
                                from_crg=rs.from_crg,
                                up_sig=up_sig,
                                dst_crg=mod,
                                dst_subsys=sub,
                                dst_signal=rs.name,
                                active_low=rs.active_low,
                            )
                        )
                    else:
                        errors.append(f"Cross-CRG DRC: {mod} TOP_IN reset '{rs.name}' unknown from_crg '{rs.from_crg}'")
                    continue
                cand = cand_res
                if (up_sig in cand.rst_nodes_map and cand.rst_nodes_map[up_sig].export_port) or (
                    up_sig in cand.rst_sources_map and cand.rst_sources_map[up_sig].src_type != "TOP_IN"
                ):
                    provider = cand
                else:
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN reset '{rs.name}' (upstream '{up_sig}') is not exported by '{rs.from_crg}'"
                    )
                    continue
            else:
                cands = [p for p in rst_providers.get(up_sig, []) if p.spec.config.crg_id != mod]
                if not cands:
                    if is_partial:
                        external_rst_ins.append(
                            ExternalBoundaryPin(
                                kind="RESET",
                                from_crg="",
                                up_sig=up_sig,
                                dst_crg=mod,
                                dst_subsys=sub,
                                dst_signal=rs.name,
                                active_low=rs.active_low,
                            )
                        )
                    else:
                        errors.append(
                            f"Cross-CRG DRC: {mod} TOP_IN reset '{rs.name}' (upstream '{up_sig}') has no matching upstream export"
                        )
                    continue
                cands.sort(key=lambda p: _scope_rank(c, p))
                if len(cands) > 1 and _scope_rank(c, cands[0])[:3] == _scope_rank(c, cands[1])[:3]:
                    cand_names = [p.spec.config.crg_id for p in cands]
                    errors.append(
                        f"Cross-CRG DRC: {mod} TOP_IN reset '{rs.name}' (upstream '{up_sig}') is ambiguous across providers "
                        f"{cand_names}; specify explicit from_crg"
                    )
                    continue
                provider = cands[0]

            # Cross-CRG reset polarity consistency check
            is_shared_root = (
                up_sig not in provider.rst_nodes_map and up_sig in provider.rst_sources_map
            )
            if is_shared_root:
                up_active_low = provider.rst_sources_map[up_sig].active_low
            else:
                up_active_low = provider.rst_nodes_map[up_sig].active_low
            if rs.active_low != up_active_low:
                errors.append(
                    f"Cross-CRG Reset Polarity Mismatch: {mod}.{rs.name} has active_low={rs.active_low}, "
                    f"but upstream {provider.spec.config.crg_id}.{up_sig} has active_low={up_active_low}"
                )
                continue

            reset_links.append(
                CrossLink(
                    kind="RESET",
                    src_crg=provider.spec.config.crg_id,
                    src_subsys=provider.spec.config.subsys_name,
                    src_signal=up_sig,
                    dst_crg=mod,
                    dst_subsys=sub,
                    dst_signal=rs.name,
                    is_shared_root=is_shared_root,
                )
            )

    # Validate signal-level DAG (allows bidirectional CRG pairs when signal graph is acyclic!)
    sig_dag_ok = _validate_signal_dag(initial, clock_links, reset_links, errors)
    ordered, has_bidir = _topo_order_crgs(
        initial, clock_links + reset_links, errors, allow_bidirectional=sig_dag_ok
    )

    # Cross-CRG DFT broadcast port name consistency check (Phase 2 Block 3)
    if len(ordered) > 1:
        ref_cfg = ordered[0].spec.config
        dft_port_fields = (
            "dft_scan_clk", "dft_scan_mode", "dft_atpg_mode", "dft_atspeed_mode",
            "dft_scan_en", "dft_cg_en", "dft_occ_bypass", "dft_pll_bypass",
            "dft_rst_bypass", "dft_rst_n",
        )
        for c_dft in ordered[1:]:
            c_cfg = c_dft.spec.config
            mismatches = [
                f"{fn}: '{getattr(ref_cfg, fn)}' vs '{getattr(c_cfg, fn)}'"
                for fn in dft_port_fields
                if getattr(ref_cfg, fn) != getattr(c_cfg, fn)
            ]
            if mismatches:
                warnings.append(
                    f"Cross-CRG DFT Port Mismatch ({ref_cfg.crg_id} vs {c_cfg.crg_id}): "
                    + "; ".join(mismatches)
                )

    # Determine deterministic entry CRG (TOP if full stitch, else explicit entry_crg_id or ordered[0])
    if not is_partial:
        entry_crg = next((c for c in ordered if c.spec.config.crg_role == "TOP"), ordered[0] if ordered else None)
    elif entry_crg_id and entry_crg_id in crg_by_mod:
        entry_crg = crg_by_mod[entry_crg_id]
    else:
        entry_crg = ordered[0] if ordered else None

    # Build recursive Sub Modes mapping helpers (used for both entry-with-modes and subsys-only-modes)
    by_mpath = {c.spec.config.mount_path.strip("/"): c for c in ordered if c.spec.config.mount_path.strip("/")}
    topo_parents_by_dst: dict[str, list[str]] = defaultdict(list)
    for lk in clock_links + reset_links:
        if lk.src_crg != lk.dst_crg and lk.src_crg not in topo_parents_by_dst[lk.dst_crg]:
            topo_parents_by_dst[lk.dst_crg].append(lk.src_crg)

    def _match_sub_crg_key(target_id: str, owner_cid: str) -> tuple[list[AnalyzedCrg], str | None]:
        scope = crg_by_mod[owner_cid].spec.config.mount_path.strip("/")
        pool = [ch for ch in ordered if ch.spec.config.crg_id != owner_cid and
                (not scope or ch.spec.config.mount_scope.strip("/") == scope or
                 ch.spec.config.mount_scope.startswith(scope + "/"))]
        for pred in (
            lambda ch: ch.spec.config.crg_id == target_id,
            lambda ch: ch.spec.config.mount_id == target_id,
            lambda ch: ch.spec.config.module_name == target_id,
        ):
            m = [ch for ch in pool if pred(ch)]
            if len({ch.spec.config.mount_path for ch in m if ch.spec.config.mount_id == target_id}) > 1:
                return [], f"ambiguous mount_id {target_id} under {owner_cid}. Use the full crg_id."
            if m:
                return m, None
        m_sub = [ch for ch in pool if ch.spec.config.subsys_name.upper() == target_id.upper()]
        if len(m_sub) == 1:
            return m_sub, None
        if len(m_sub) > 1:
            cids = ", ".join(ch.spec.config.crg_id for ch in m_sub)
            return [], (
                f"ambiguous subsys_name '{target_id}' matches multiple CRGs [{cids}]; "
                f"use crg_id or mount_id instead"
            )
        return [], None

    def _lookup_explicit_mode(sub_modes: dict[str, str], child_c: AnalyzedCrg, owner_cid: str) -> str | None:
        cid_ch = child_c.spec.config.crg_id
        for key_cand in (cid_ch, child_c.spec.config.mount_id, child_c.spec.config.module_name):
            if key_cand and key_cand in sub_modes and any(ch.spec.config.crg_id == cid_ch for ch in _match_sub_crg_key(key_cand, owner_cid)[0]):
                return sub_modes[key_cand]
        sub_u = child_c.spec.config.subsys_name.upper()
        for k, v in sub_modes.items():
            if k.upper() == sub_u:
                matched, _ = _match_sub_crg_key(k, owner_cid)
                if len(matched) == 1 and matched[0].spec.config.crg_id == cid_ch:
                    return v
        return None

    # Duplicate hier_instance DRC across stitched CRGs (P1-16)
    seen_hiers: dict[str, str] = {}
    for c in ordered:
        hi = c.spec.config.hier_instance.strip("/")
        cid_c = c.spec.config.crg_id
        if hi:
            if hi in seen_hiers:
                errors.append(
                    f"Cross-CRG Hierarchy Collision: '{seen_hiers[hi]}' and '{cid_c}' "
                    f"share identical hier_instance '{hi}'"
                )
            else:
                seen_hiers[hi] = cid_c

    # Validate sub_modes keys on every CRG (even when entry_crg has no [MODES])
    for c in ordered:
        cid_c = c.spec.config.crg_id
        for rm_c in c.resolved_modes:
            for target_id in rm_c.mode.sub_modes:
                matched_children, amb_err = _match_sub_crg_key(target_id, cid_c)
                if amb_err:
                    errors.append(f"Cross-CRG Sub Modes: {cid_c} mode '{rm_c.mode.name}': {amb_err}")
                elif not matched_children:
                    if is_partial:
                        warnings.append(
                            f"Cross-CRG Sub Modes: {cid_c} mode '{rm_c.mode.name}' references out-of-scope "
                            f"sub-CRG '{target_id}' (skipped in partial stitch)"
                        )
                    else:
                        errors.append(
                            f"Cross-CRG Sub Modes: {cid_c} mode '{rm_c.mode.name}' references unknown sub-CRG '{target_id}'"
                        )

    mode_map: dict[str, dict[str, ResolvedMode]] = {}
    if entry_crg is not None and entry_crg.resolved_modes:
        entry_id = entry_crg.spec.config.crg_id
        ordered_pos = {c.spec.config.crg_id: idx for idx, c in enumerate(ordered)}

        for rm_entry in entry_crg.resolved_modes:
            pmode = rm_entry.mode.name
            mapping: dict[str, ResolvedMode] = {entry_id: rm_entry}
            # Sort by mount depth first, then topological order so mount parents always resolve before children
            non_entry = sorted(
                (c for c in ordered if c.spec.config.crg_id != entry_id),
                key=lambda x: (
                    len([p for p in x.spec.config.mount_path.strip("/").split("/") if p]),
                    ordered_pos.get(x.spec.config.crg_id, 0),
                ),
            )
            for child_c in non_entry:
                cid = child_c.spec.config.crg_id
                mscope = child_c.spec.config.mount_scope.strip("/")
                parent_c = by_mpath.get(mscope) if mscope else None
                if parent_c is None:
                    # Fallback for CLI multi-file stitches without mount_scope: use topological upstream parents
                    up_cands = [
                        crg_by_mod[pid] for pid in topo_parents_by_dst.get(cid, [])
                        if pid in mapping
                    ]
                    if up_cands:
                        # Prefer an upstream parent that explicitly names child_c in its active sub_modes,
                        # else the deepest (latest in topological order) non-entry parent
                        exp_p = next(
                            (
                                p for p in reversed(sorted(up_cands, key=lambda x: ordered_pos.get(x.spec.config.crg_id, -1)))
                                if _lookup_explicit_mode(mapping[p.spec.config.crg_id].mode.sub_modes, child_c, p.spec.config.crg_id) is not None
                            ),
                            None,
                        )
                        if exp_p is not None:
                            parent_c = exp_p
                        else:
                            non_root_ups = [p for p in up_cands if p.spec.config.crg_id != entry_id]
                            parent_c = max(
                                non_root_ups or up_cands,
                                key=lambda x: ordered_pos.get(x.spec.config.crg_id, -1),
                            )
                    else:
                        parent_c = entry_crg
                parent_rm = mapping.get(parent_c.spec.config.crg_id)
                explicit_m = _lookup_explicit_mode(rm_entry.mode.sub_modes, child_c, entry_id)
                if explicit_m is None and parent_rm is not None:
                    explicit_m = _lookup_explicit_mode(
                        parent_rm.mode.sub_modes, child_c, parent_c.spec.config.crg_id
                    )
                if explicit_m is not None:
                    chosen = next((rm for rm in child_c.resolved_modes if rm.mode.name == explicit_m), None)
                    if chosen is None:
                        errors.append(
                            f"Cross-CRG Sub Modes: {entry_id} mode '{pmode}' maps '{cid}' to missing mode '{explicit_m}'"
                        )
                        continue
                    mapping[cid] = copy.deepcopy(chosen)
                else:
                    target_name = parent_rm.mode.name if parent_rm is not None else pmode
                    chosen = next((rm for rm in child_c.resolved_modes if rm.mode.name == target_name), None)
                    if chosen is None and target_name != pmode:
                        chosen = next((rm for rm in child_c.resolved_modes if rm.mode.name == pmode), None)
                    if chosen is not None:
                        mapping[cid] = copy.deepcopy(chosen)
                    else:
                        # Pass-through inherited mode so 3+ level chains never break
                        inh_parent_cid = parent_c.spec.config.crg_id
                        inh_parent_m = parent_rm.mode.name if parent_rm is not None else pmode
                        inh_mv = parent_rm.mode.voltage_mv if parent_rm is not None else rm_entry.mode.voltage_mv
                        inh_auto = parent_rm.mode.auto_registered if parent_rm is not None else rm_entry.mode.auto_registered
                        syn_mode = OperatingMode(
                            name=pmode,
                            voltage_mv=inh_mv,
                            description=f"Inherited from {inh_parent_cid}.{inh_parent_m}",
                            auto_registered=inh_auto,
                        )
                        mapping[cid] = solve_single_mode(
                            child_c.spec,
                            syn_mode,
                            child_c.clk_topo_order,
                            child_c.clk_sources_map,
                            child_c.clk_nodes_map,
                            errors,
                            external_src_freqs=None,
                            inherited=True,
                        )
            mode_map[pmode] = mapping

        # Orphan sub-CRG mode warning check
        mapped_sub_modes: set[tuple[str, str]] = set()
        for m_by_crg in mode_map.values():
            for m_cid, m_rm in m_by_crg.items():
                if not m_rm.inherited:
                    mapped_sub_modes.add((m_cid, m_rm.mode.name))
        for c in ordered:
            cid_c = c.spec.config.crg_id
            if cid_c == entry_id:
                continue
            for rm_c in c.resolved_modes:
                if (cid_c, rm_c.mode.name) not in mapped_sub_modes:
                    wmsg = (
                        f"Sub-CRG '{cid_c}' mode '{rm_c.mode.name}' is not mapped by any "
                        f"top-level mode in [MODES].sub_modes"
                    )
                    if wmsg not in warnings:
                        warnings.append(wmsg)

    # Propagate upstream Operating Mode frequencies into downstream TOP_IN clocks (Scheme A re-solve)
    links_by_dst: dict[str, list[CrossLink]] = defaultdict(list)
    for lk in clock_links:
        links_by_dst[lk.dst_crg].append(lk)

    if mode_map:
        max_iters = (len(clock_links) + len(ordered) + 2) if has_bidir else 1
        for pmode, m_by_crg in mode_map.items():
            last_pass_errs: list[str] = []
            for _pass in range(max_iters):
                pass_changed = False
                last_pass_errs = []
                for dst_c in ordered:
                    cid = dst_c.spec.config.crg_id
                    if cid not in m_by_crg:
                        continue
                    dst_links = links_by_dst.get(cid, [])
                    if not dst_links:
                        continue
                    ext_freqs: dict[str, float] = {}
                    for lk in dst_links:
                        rm_src = m_by_crg.get(lk.src_crg)
                        if rm_src is None:
                            continue
                        src_c = crg_by_mod[lk.src_crg]
                        src_node = src_c.clk_nodes_map.get(lk.src_signal)
                        src_ch = src_node.channel_name if (src_node is not None and src_node.channel_name) else lk.src_signal
                        if lk.src_signal in rm_src.gated_off or src_ch in rm_src.gated_off:
                            ext_freqs[lk.dst_signal] = 0.0
                        elif lk.src_signal in rm_src.clk_freqs:
                            ext_freqs[lk.dst_signal] = rm_src.clk_freqs[lk.src_signal]
                    if not ext_freqs:
                        continue
                    old_rm = m_by_crg[cid]
                    top_in_changed = any(
                        (up_f == 0.0)
                        or abs(up_f - dst_c.clk_sources_map[sig].freq_mhz_max)
                        > max(1e-4, 1e-4 * dst_c.clk_sources_map[sig].freq_mhz_max)
                        or abs(up_f - old_rm.clk_freqs.get(sig, dst_c.clk_sources_map[sig].freq_mhz_max))
                        > max(1e-4, 1e-4 * max(1.0, dst_c.clk_sources_map[sig].freq_mhz_max))
                        for sig, up_f in ext_freqs.items()
                        if sig in dst_c.clk_sources_map
                    )
                    if top_in_changed or old_rm.inherited:
                        re_errs: list[str] = []
                        new_rm = solve_single_mode(
                            dst_c.spec,
                            old_rm.mode,
                            dst_c.clk_topo_order,
                            dst_c.clk_sources_map,
                            dst_c.clk_nodes_map,
                            re_errs,
                            external_src_freqs=ext_freqs,
                            inherited=old_rm.inherited,
                        )
                        if re_errs:
                            last_pass_errs.extend(re_errs)
                        else:
                            if (
                                new_rm.clk_freqs != old_rm.clk_freqs
                                or new_rm.gated_off != old_rm.gated_off
                                or new_rm.div_overrides != old_rm.div_overrides
                                or new_rm.mux_locks != old_rm.mux_locks
                            ):
                                pass_changed = True
                            if not old_rm.inherited and (
                                new_rm.div_overrides != old_rm.div_overrides or new_rm.mux_locks != old_rm.mux_locks
                            ):
                                diffs: list[str] = []
                                for k in sorted(set(old_rm.div_overrides) | set(new_rm.div_overrides)):
                                    if old_rm.div_overrides.get(k) != new_rm.div_overrides.get(k):
                                        diffs.append(
                                            f"{k}: /{old_rm.div_overrides.get(k, '?')}->/{new_rm.div_overrides.get(k, '?')}"
                                        )
                                for k in sorted(set(old_rm.mux_locks) | set(new_rm.mux_locks)):
                                    if old_rm.mux_locks.get(k) != new_rm.mux_locks.get(k):
                                        op = old_rm.mux_locks[k][1] if k in old_rm.mux_locks else "auto"
                                        np_ = new_rm.mux_locks[k][1] if k in new_rm.mux_locks else "auto"
                                        diffs.append(f"{k}: {op}->{np_}")
                                msg = (
                                    f"Cross-CRG Mode '{pmode}': {cid} re-solved dividers/muxes against upstream "
                                    f"TOP_IN freqs ({', '.join(diffs)})"
                                )
                                if msg not in warnings:
                                    warnings.append(msg)
                            m_by_crg[cid] = new_rm
                if not pass_changed:
                    break
            errors.extend(last_pass_errs)

    if errors:
        raise SpecValidationError(errors)

    # Compute scope_name, LCA-based relative hierarchy paths, and mount prefixes
    scope_name = entry_crg.spec.config.crg_id if is_partial and entry_crg is not None else "soc_full"
    lca_str = ""
    if is_partial and ordered:
        bh_parts_list = [
            [seg for seg in c.spec.config.block_hier.strip("/").split("/") if seg]
            for c in ordered
        ]
        lca_parts = list(bh_parts_list[0])
        for parts in bh_parts_list[1:]:
            k = 0
            while k < len(lca_parts) and k < len(parts) and lca_parts[k] == parts[k]:
                k += 1
            lca_parts = lca_parts[:k]
        lca_str = "/".join(lca_parts)

    def _strip_lca(path_val: str) -> str:
        p = path_val.strip("/")
        if not lca_str:
            return p
        if p == lca_str:
            return ""
        if p.startswith(lca_str + "/"):
            return p[len(lca_str) + 1 :]
        return p

    rel_hier_by_crg: dict[str, str] = {}
    rel_block_hier_by_crg: dict[str, str] = {}
    mount_prefix_by_crg: dict[str, str] = {}
    for c in ordered:
        cid = c.spec.config.crg_id
        rel_hier_by_crg[cid] = _strip_lca(c.spec.config.hier_instance)
        rel_block_hier_by_crg[cid] = _strip_lca(c.spec.config.block_hier)
        mount_prefix_by_crg[cid] = _strip_lca(c.spec.config.mount_prefix)

    if is_partial and (external_clk_ins or external_rst_ins):
        ext_clk_by_root: dict[tuple[str, str], list[tuple[str, str, float, float]]] = defaultdict(list)
        for ep in external_clk_ins:
            dst_c = crg_by_mod.get(ep.dst_crg)
            src_obj = dst_c.clk_sources_map.get(ep.dst_signal) if dst_c else None
            if src_obj is not None:
                ext_clk_by_root[(ep.from_crg or "", ep.up_sig)].append(
                    (ep.dst_crg, ep.dst_signal, src_obj.duty_cycle, src_obj.freq_mhz_max)
                )
        ext_errs: list[str] = []
        for (f_crg, u_sig), c_entries in sorted(ext_clk_by_root.items()):
            if max(d for _, _, d, _ in c_entries) - min(d for _, _, d, _ in c_entries) > 1e-4:
                detail = ", ".join(f"{cid}.{sig}={dc:g}%" for cid, sig, dc, _ in c_entries)
                ext_errs.append(
                    f"Shared external clock '{f_crg}.{u_sig}' duty_cycle conflict across consumers: {detail}"
                )
            f_min = min(f for _, _, _, f in c_entries)
            f_max = max(f for _, _, _, f in c_entries)
            if f_max > 0 and (f_max - f_min) / f_max > 0.01:
                detail = ", ".join(f"{cid}.{sig}={fm:g}MHz" for cid, sig, _, fm in c_entries)
                ext_errs.append(
                    f"Shared external clock '{f_crg}.{u_sig}' freq_mhz_max conflict across consumers: {detail}"
                )
        ext_rst_by_root: dict[tuple[str, str], list[tuple[str, str, bool]]] = defaultdict(list)
        for ep in external_rst_ins:
            ext_rst_by_root[(ep.from_crg or "", ep.up_sig)].append((ep.dst_crg, ep.dst_signal, ep.active_low))
        for (f_crg, u_sig), r_entries in sorted(ext_rst_by_root.items()):
            if len({al for _, _, al in r_entries}) > 1:
                detail = ", ".join(
                    f"{cid}.{sig}={'active_low' if al else 'active_high'}" for cid, sig, al in r_entries
                )
                ext_errs.append(
                    f"Shared external reset '{f_crg}.{u_sig}' active_low polarity conflict across consumers: {detail}"
                )
        if ext_errs:
            raise SpecValidationError(ext_errs)
    if is_partial and (external_clk_ins or external_rst_ins):
        print(f"[PARTIAL STITCH] scope='{scope_name}' external boundary pins:", file=sys.stderr)
        for ep in external_clk_ins:
            src_lbl = f"{ep.from_crg}.{ep.up_sig}" if ep.from_crg else ep.up_sig
            print(f"  - EXT_CLK: {ep.dst_crg}.{ep.dst_signal} <- {src_lbl} ({ep.freq_mhz_max:g} MHz)", file=sys.stderr)
        for ep in external_rst_ins:
            src_lbl = f"{ep.from_crg}.{ep.up_sig}" if ep.from_crg else ep.up_sig
            pol = "active_low" if ep.active_low else "active_high"
            print(f"  - EXT_RST: {ep.dst_crg}.{ep.dst_signal} <- {src_lbl} ({pol})", file=sys.stderr)

    if not mode_map:
        sub_mode_names = list(dict.fromkeys(rm.mode.name for c in ordered for rm in c.resolved_modes))
        pending_mode_map: dict[str, dict[str, ResolvedMode]] = {}
        any_mode_changed = False
        max_sub_iters = (len(clock_links) + len(ordered) + 2) if has_bidir else 1
        for mname in sub_mode_names:
            m_entries: dict[str, ResolvedMode] = {}
            last_sub_errs: list[str] = []
            for _pass in range(max_sub_iters):
                pass_changed = False
                last_sub_errs = []
                for dst_c in ordered:
                    cid = dst_c.spec.config.crg_id
                    dst_links = links_by_dst.get(cid, [])
                    upstream_cids = set(topo_parents_by_dst.get(cid, [])) | {lk.src_crg for lk in dst_links}
                    mscope = dst_c.spec.config.mount_scope.strip("/")
                    mp_parent = by_mpath.get(mscope) if mscope else None
                    if mp_parent is not None:
                        upstream_cids.add(mp_parent.spec.config.crg_id)
                    # Check if an already-resolved topological upstream parent explicitly maps dst_c via sub_modes
                    explicit_sub_m: str | None = None
                    explicit_owner = ""
                    for up_cid in sorted(upstream_cids):
                        if up_cid == cid or up_cid not in m_entries:
                            continue
                        up_rm = m_entries[up_cid]
                        em = _lookup_explicit_mode(up_rm.mode.sub_modes, dst_c, up_cid)
                        if em is not None:
                            if explicit_sub_m is not None and explicit_sub_m != em:
                                last_sub_errs.append(f"Conflicting sub_modes for {cid} in {mname}: {explicit_owner} vs {up_cid}")
                            explicit_sub_m = em
                            explicit_owner = up_cid
                    if explicit_sub_m is not None:
                        rm_orig = next((rm for rm in dst_c.resolved_modes if rm.mode.name == explicit_sub_m), None)
                        if rm_orig is None:
                            last_sub_errs.append(
                                f"Cross-CRG Sub Modes: {explicit_owner} mode '{mname}' maps '{cid}' to missing mode '{explicit_sub_m}'"
                            )
                            continue
                        any_mode_changed = True
                    else:
                        rm_orig = next((rm for rm in dst_c.resolved_modes if rm.mode.name == mname), None)
                    ext_freqs: dict[str, float] = {}
                    for lk in dst_links:
                        rm_src = m_entries.get(lk.src_crg)
                        if rm_src is None:
                            continue
                        src_c = crg_by_mod[lk.src_crg]
                        src_node = src_c.clk_nodes_map.get(lk.src_signal)
                        src_ch = src_node.channel_name if (src_node is not None and src_node.channel_name) else lk.src_signal
                        if lk.src_signal in rm_src.gated_off or src_ch in rm_src.gated_off:
                            ext_freqs[lk.dst_signal] = 0.0
                        elif lk.src_signal in rm_src.clk_freqs:
                            ext_freqs[lk.dst_signal] = rm_src.clk_freqs[lk.src_signal]
                    prev_sub_rm = m_entries.get(cid)
                    top_in_changed = any(
                        (up_f == 0.0)
                        or abs(up_f - dst_c.clk_sources_map[sig].freq_mhz_max)
                        > max(1e-4, 1e-4 * dst_c.clk_sources_map[sig].freq_mhz_max)
                        or (
                            prev_sub_rm is not None
                            and abs(up_f - prev_sub_rm.clk_freqs.get(sig, dst_c.clk_sources_map[sig].freq_mhz_max))
                            > max(1e-4, 1e-4 * max(1.0, dst_c.clk_sources_map[sig].freq_mhz_max))
                        )
                        for sig, up_f in ext_freqs.items()
                        if sig in dst_c.clk_sources_map
                    )
                    if rm_orig is None:
                        if not top_in_changed:
                            continue
                        src_mv = next(
                            (m_entries[lk.src_crg].mode.voltage_mv for lk in dst_links if lk.src_crg in m_entries),
                            800,
                        )
                        syn_mode = OperatingMode(name=mname, voltage_mv=src_mv, description=f"Inherited mode {mname}")
                        re_errs: list[str] = []
                        new_syn = solve_single_mode(
                            dst_c.spec,
                            syn_mode,
                            dst_c.clk_topo_order,
                            dst_c.clk_sources_map,
                            dst_c.clk_nodes_map,
                            re_errs,
                            external_src_freqs=ext_freqs,
                            inherited=True,
                        )
                        if re_errs:
                            last_sub_errs.extend(re_errs)
                        else:
                            if m_entries.get(cid) != new_syn:
                                pass_changed = True
                            m_entries[cid] = new_syn
                            any_mode_changed = True
                        continue

                    rm_cur = copy.deepcopy(rm_orig)
                    if top_in_changed:
                        re_errs = []
                        new_rm = solve_single_mode(
                            dst_c.spec,
                            rm_cur.mode,
                            dst_c.clk_topo_order,
                            dst_c.clk_sources_map,
                            dst_c.clk_nodes_map,
                            re_errs,
                            external_src_freqs=ext_freqs,
                            inherited=rm_cur.inherited,
                        )
                        if re_errs:
                            last_sub_errs.extend(re_errs)
                        else:
                            if new_rm.div_overrides != rm_cur.div_overrides or new_rm.mux_locks != rm_cur.mux_locks:
                                msg = (
                                    f"Cross-CRG Mode '{mname}': {cid} re-solved dividers/muxes against "
                                    f"upstream TOP_IN freqs"
                                )
                                if msg not in warnings:
                                    warnings.append(msg)
                            rm_cur = new_rm
                            any_mode_changed = True
                    if cid not in m_entries or m_entries[cid].clk_freqs != rm_cur.clk_freqs or m_entries[cid].gated_off != rm_cur.gated_off:
                        pass_changed = True
                    m_entries[cid] = rm_cur
                if not pass_changed:
                    break
            errors.extend(last_sub_errs)
            if m_entries:
                pending_mode_map[mname] = m_entries
        if errors:
            raise SpecValidationError(errors)
        if any_mode_changed:
            mode_map.update(pending_mode_map)

    plls: list[PllInventoryItem] = []
    mode_items: list[tuple[str, str, ResolvedMode]] = []
    for c in ordered:
        cid = c.spec.config.crg_id
        for s in c.spec.clk_sources:
            if s.src_type in {"PLL", "LOCAL_PLL"}:
                plls.append(
                    PllInventoryItem(
                        crg_module=cid,
                        subsys_name=c.spec.config.subsys_name,
                        pll_name=s.name,
                        src_type=s.src_type,
                        ref_clk=s.ref_clk or "-",
                        freq_mhz_max=s.freq_mhz_max,
                        async_group=s.async_group,
                        has_lock=s.has_lock,
                        description=s.description,
                    )
                )
        for rm in c.resolved_modes:
            mode_items.append((cid, c.spec.config.subsys_name, rm))

    for c in ordered:
        cfg = c.spec.config
        for key in ("cdc_constraint_mode", "cdc_default_max_delay", "cdc_sync_margin", "cdc_target_flow"):
            if entry_crg and getattr(cfg, key) != getattr(entry_crg.spec.config, key):
                warnings.append(f"{cfg.crg_id}: mixed {key}, stitched timing uses {entry_crg.spec.config.crg_id} settings")
        if any(src.src_type in {"LOCAL_PLL", "PLL"} for src in c.spec.clk_sources):
            for name, table in mode_map.items():
                rm = table.get(cfg.crg_id)
                if rm and rm.inherited:
                    warnings.append(f"{cfg.crg_id}: inherited {name} at {rm.mode.voltage_mv} mV, validate LOCAL_PLL and PLL frequency limits")

    # Cross-CRG ISO 26262 FFI Check: lower-ASIL CRG must not drive higher-ASIL CRG without allow_lower_asil waiver
    ffi_errors: list[str] = []
    for lk in clock_links + reset_links:
        if lk.is_shared_root:
            continue
        src_c = crg_by_mod.get(lk.src_crg)
        dst_c = crg_by_mod.get(lk.dst_crg)
        if src_c is None or dst_c is None:
            continue
        src_asil = src_c.spec.config.asil_level
        dst_asil = dst_c.spec.config.asil_level
        if ASIL_RANK.get(src_asil, 0) < ASIL_RANK.get(dst_asil, 0):
            if lk.kind == "CLOCK":
                dst_src_obj = dst_c.clk_sources_map.get(lk.dst_signal)
            else:
                dst_src_obj = dst_c.rst_sources_map.get(lk.dst_signal)
            waived = bool(getattr(dst_src_obj, "allow_lower_asil", False))
            if waived:
                warnings.append(
                    f"Cross-CRG FFI Warning: lower-ASIL '{lk.src_crg}' ({src_asil}) drives higher-ASIL "
                    f"'{lk.dst_crg}' ({dst_asil}) {lk.kind} signal '{lk.dst_signal}' "
                    f"(exempted via allow_lower_asil=true; verify external CMU/safety monitor)"
                )
            else:
                ffi_errors.append(
                    f"Cross-CRG FFI Violation: lower-ASIL '{lk.src_crg}' ({src_asil}) drives higher-ASIL "
                    f"'{lk.dst_crg}' ({dst_asil}) {lk.kind} signal '{lk.dst_signal}' "
                    f"(set allow_lower_asil=true on destination TOP_IN only with external CMU/safety monitor)"
                )
    if ffi_errors:
        raise SpecValidationError(ffi_errors)

    # Cross-CRG boot-path DRC (T-02 + R2-02) & warm-reset GF_MUX parent SW_HOLD DRC (R2-01)
    clk_links_by_dst = {(lk.dst_crg, lk.dst_signal): lk for lk in clock_links}
    rst_links_by_dst = {(lk.dst_crg, lk.dst_signal): lk for lk in reset_links}

    def _trace_rst_held_at_boot_cross(
        start_cid: str,
        start_rname: str,
    ) -> list[tuple[str, str, bool, tuple[str, ...]]]:
        """Return list of (hold_crg, hold_rst, rst_crossed_crg, via_rst_ports) hits."""
        hits: list[tuple[str, str, bool, tuple[str, ...]]] = []
        seen_r: set[tuple[str, str, bool]] = set()
        stack_r = [(start_cid, start_rname, False, ())]
        while stack_r:
            cur_cid, rname, rst_crossed, via_rst = stack_r.pop()
            key_r = (cur_cid, rname, rst_crossed)
            if key_r in seen_r:
                continue
            seen_r.add(key_r)
            cur_c = crg_by_mod.get(cur_cid)
            if cur_c is None:
                continue
            if rname in cur_c.rst_nodes_map:
                rn_cur = cur_c.rst_nodes_map[rname]
                if rn_cur.sw_ctrl and rn_cur.default_deassert == 0:
                    hits.append((cur_cid, rname, rst_crossed, via_rst))
                for par in rn_cur.parents:
                    stack_r.append((cur_cid, par, rst_crossed, via_rst))
            elif (cur_cid, rname) in rst_links_by_dst:
                rlk = rst_links_by_dst[(cur_cid, rname)]
                next_via = via_rst + (f"{cur_cid}.{rname}",)
                stack_r.append((rlk.src_crg, rlk.src_signal, True, next_via))
        return hits

    def _trace_boot_off_cross_crg(
        start_cid: str,
        start_sig: str,
    ) -> list[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...]]]:
        """Return list of (gate_crg, gate_node, hold_crg, hold_rst, via_clk, via_rst) cross-CRG boot deadlocks."""
        hits: list[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...]]] = []
        seen_b: set[tuple[str, str, bool]] = set()
        stack_b: list[tuple[str, str, bool, tuple[str, ...]]] = [(start_cid, start_sig, False, ())]
        while stack_b:
            cur_cid, sig, clk_crossed, via_clk = stack_b.pop()
            key_b = (cur_cid, sig, clk_crossed)
            if key_b in seen_b:
                continue
            seen_b.add(key_b)
            cur_c = crg_by_mod.get(cur_cid)
            if cur_c is None:
                continue
            if sig in cur_c.clk_nodes_map:
                cn = cur_c.clk_nodes_map[sig]
                if clk_crossed and cn.cell_type in {"ICG", "SYNC_DIV"} and cn.default_en == 0:
                    hits.append((cur_cid, sig, "", "", via_clk, ()))
                if sig in cur_c.cbc_by_clk:
                    cb = cur_c.cbc_by_clk[sig]
                    for h_cid, h_rst, rst_crossed, via_rst in _trace_rst_held_at_boot_cross(cur_cid, cb.rst_node):
                        if clk_crossed or rst_crossed:
                            hits.append((cur_cid, sig, h_cid, h_rst, via_clk, via_rst))
                if cn.cell_type in {"MUX", "GF_MUX"} and cn.parents:
                    stack_b.append((cur_cid, cn.parents[0], clk_crossed, via_clk))
                else:
                    for par in cn.parents:
                        stack_b.append((cur_cid, par, clk_crossed, via_clk))
            elif (cur_cid, sig) in clk_links_by_dst:
                lk_up = clk_links_by_dst[(cur_cid, sig)]
                next_via = via_clk + (f"{cur_cid}.{sig}",)
                stack_b.append((lk_up.src_crg, lk_up.src_signal, True, next_via))
        return hits

    boot_errors: list[str] = []
    seen_boot_err: set[tuple[str, str, str, str, str, str]] = set()
    for c in ordered:
        cid = c.spec.config.crg_id
        for m in c.spec.clk_nodes:
            if m.cell_type == "GF_MUX" and m.parents:
                for g_cid, g_node, h_cid, h_rst, via_clk, via_rst in _trace_boot_off_cross_crg(cid, m.parents[0]):
                    dedup_k = (cid, m.name, g_cid, g_node, h_cid, h_rst)
                    if dedup_k in seen_boot_err:
                        continue
                    seen_boot_err.add(dedup_k)
                    via_parts = []
                    if via_clk:
                        via_parts.append(f"CLK TOP_IN {list(via_clk)}")
                    if via_rst:
                        via_parts.append(f"RST TOP_IN {list(via_rst)}")
                    via_txt = f" via {', '.join(via_parts)}" if via_parts else ""
                    if h_rst:
                        reason = f"CBC bound to SW_HOLD reset '{h_cid}.{h_rst}'"
                    else:
                        reason = "default-OFF clock gate"
                    boot_errors.append(
                        f"Cross-CRG Boot Deadlock: {cid} GF_MUX '{m.name}' default sel=0 branch "
                        f"'{m.parents[0]}'{via_txt} depends on {g_cid}.{g_node} ({reason})"
                    )
        apb_clk_c = c.spec.config.apb_clk_name
        for g_cid, g_node, h_cid, h_rst, via_clk, via_rst in _trace_boot_off_cross_crg(cid, apb_clk_c):
            dedup_k = (cid, f"apb:{apb_clk_c}", g_cid, g_node, h_cid, h_rst)
            if dedup_k in seen_boot_err:
                continue
            seen_boot_err.add(dedup_k)
            via_parts = []
            if via_clk:
                via_parts.append(f"CLK TOP_IN {list(via_clk)}")
            if via_rst:
                via_parts.append(f"RST TOP_IN {list(via_rst)}")
            via_txt = f" via {', '.join(via_parts)}" if via_parts else ""
            reason = f"CBC bound to SW_HOLD reset '{h_cid}.{h_rst}'" if h_rst else "default-OFF clock gate"
            boot_errors.append(
                f"Cross-CRG CSR Boot Deadlock: {cid} APB clock '{apb_clk_c}'{via_txt} "
                f"depends on {g_cid}.{g_node} ({reason})"
            )
        apb_rst_c = c.spec.config.apb_rst_name
        for h_cid, h_rst, r_crossed, via_rst in _trace_rst_held_at_boot_cross(cid, apb_rst_c):
            if not r_crossed:
                continue
            dedup_k = (cid, f"apb_rst:{apb_rst_c}", h_cid, h_rst, h_cid, h_rst)
            if dedup_k in seen_boot_err:
                continue
            seen_boot_err.add(dedup_k)
            via_txt = f" via RST TOP_IN {list(via_rst)}" if via_rst else ""
            boot_errors.append(
                f"Cross-CRG CSR Boot Deadlock: {cid} APB reset '{apb_rst_c}'{via_txt} "
                f"depends on upstream SW_HOLD reset '{h_cid}.{h_rst}'"
            )

    if boot_errors:
        raise SpecValidationError(boot_errors)
    check_warm_mux_branches(crg_by_mod, clocks=clk_links_by_dst, resets=rst_links_by_dst, partial=is_partial)

    # Cross-CRG validation of optional YAML `hw_req_src_clk` launch clocks
    hw_req_errors: list[str] = []
    for c in ordered:
        cid = c.spec.config.crg_id
        for cn in c.spec.clk_nodes:
            raw_hsrc = (cn.hw_req_src_clk or "").strip()
            if not raw_hsrc or raw_hsrc.upper() == "EXTERNAL":
                continue
            if "." in raw_hsrc:
                lhs, rhs = raw_hsrc.split(".", 1)
                src_c = crg_by_mod.get(lhs)
                if src_c is None:
                    by_mid = [x for x in ordered if x.spec.config.mount_id == lhs]
                    if len(by_mid) == 1:
                        src_c = by_mid[0]
                    elif len(by_mid) > 1:
                        hw_req_errors.append(
                            f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} reference '{raw_hsrc}' is ambiguous "
                            f"across CRGs {[x.spec.config.crg_id for x in by_mid]}"
                        )
                        continue
                if src_c is None:
                    by_mod = [x for x in ordered if x.spec.config.module_name == lhs]
                    if len(by_mod) == 1:
                        src_c = by_mod[0]
                    elif len(by_mod) > 1:
                        hw_req_errors.append(
                            f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} reference '{raw_hsrc}' is ambiguous "
                            f"across CRGs {[x.spec.config.crg_id for x in by_mod]}"
                        )
                        continue
                if src_c is None:
                    if is_partial:
                        warnings.append(
                            f"{cid}: clock '{cn.name}' hw_req_src_clk '{raw_hsrc}' targets CRG '{lhs}' outside "
                            f"partial-stitch scope '{scope_name}'; degraded to resolved_in_crg=false."
                        )
                    else:
                        hw_req_errors.append(
                            f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} references unknown CRG '{lhs}' in '{raw_hsrc}'"
                        )
                    continue
                if rhs not in src_c.clk_sources_map and rhs not in src_c.clk_nodes_map:
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} references unknown clock '{rhs}' in CRG '{src_c.spec.config.crg_id}'"
                    )
                elif rhs in src_c.clk_sources_map and src_c.clk_sources_map[rhs].src_type == "SCAN":
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} cannot target SCAN clock '{src_c.spec.config.crg_id}.{rhs}'"
                    )
                elif rhs in src_c.clk_nodes_map and src_c.clk_nodes_map[rhs].cell_type == "CLKEN":
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} cannot target CLKEN pulse node '{src_c.spec.config.crg_id}.{rhs}'"
                    )
                elif (
                    src_c.spec.config.crg_id != cid
                    and rhs in src_c.clk_nodes_map
                    and not src_c.clk_nodes_map[rhs].export_port
                ):
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} cannot target unexported internal clock "
                        f"'{src_c.spec.config.crg_id}.{rhs}' (set export_port: true or reference an exported clock/source)"
                    )
            else:
                if raw_hsrc in c.clk_sources_map or raw_hsrc in c.clk_nodes_map:
                    continue
                matches = [
                    x for x in ordered
                    if (raw_hsrc in x.clk_sources_map and x.clk_sources_map[raw_hsrc].src_type != "SCAN")
                    or (raw_hsrc in x.clk_nodes_map and x.clk_nodes_map[raw_hsrc].export_port and x.clk_nodes_map[raw_hsrc].cell_type != "CLKEN")
                ]
                if not matches:
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} clock '{raw_hsrc}' not found in stitched scope"
                    )
                elif len(matches) > 1:
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} bare clock '{raw_hsrc}' is ambiguous across "
                        f"{[x.spec.config.crg_id for x in matches]} — qualify as '<crg_id>.{raw_hsrc}'"
                    )
                elif raw_hsrc in matches[0].clk_nodes_map and matches[0].clk_nodes_map[raw_hsrc].cell_type == "CLKEN":
                    hw_req_errors.append(
                        f"Cross-CRG hw_req_src_clk: {cid}.{cn.name} cannot target CLKEN pulse node '{matches[0].spec.config.crg_id}.{raw_hsrc}'"
                    )
    if hw_req_errors:
        raise SpecValidationError(hw_req_errors)

    return StitchedSoc(
        crgs=ordered,
        entry_crg_id=entry_crg.spec.config.crg_id,
        crg_by_mod=crg_by_mod,
        clock_links=clock_links,
        reset_links=reset_links,
        plls=plls,
        mode_items=mode_items,
        warnings=warnings,
        scope_name=scope_name,
        is_partial=is_partial,
        rel_hier_by_crg=rel_hier_by_crg,
        rel_block_hier_by_crg=rel_block_hier_by_crg,
        mount_prefix_by_crg=mount_prefix_by_crg,
        external_clk_ins=external_clk_ins,
        external_rst_ins=external_rst_ins,
        mode_map=mode_map,
        has_bidirectional_links=has_bidir,
    )
