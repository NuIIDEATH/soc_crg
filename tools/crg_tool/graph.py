"""DAG analysis, frequency propagation, 4-mode Reset/CBC binding, Operating Mode frequency solving,
and PeakRDL SystemRDL 2.0 SET/CLR CSR allocation with address pinning.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .schema import (
    ClkNode,
    ClkSource,
    CrgSpec,
    OperatingMode,
    RstNode,
    RstSource,
    SpecValidationError,
)


@dataclass
class CbcBinding:
    rst_node: str
    gated_clks: list[str]     # 1 or more ICG clocks gated together (1:1 or 1:N CBC)
    parent_clk: str
    rst_mode: str             # "CBC_ASYNC" | "CBC_SYNC_CLKON"
    sync_rst_ip: bool         # False for CBC_ASYNC, True for CBC_SYNC_CLKON
    pre_cycles: int
    hold_cycles: int
    post_cycles: int
    clk_en_wires: list[str]
    sw_clk_en_wires: list[str]
    hw_clk_req_wires: list[str]
    busy_wire: str

    @property
    def num_clks(self) -> int:
        return len(self.gated_clks)

    @property
    def gated_clk(self) -> str:
        return ", ".join(self.gated_clks)

    def clk_en_wire_for(self, clk_name: str) -> str:
        return f"cbc_en_{clk_name}"


@dataclass
class SyncDivGroupBinding:
    """Phase-aligned synchronous divider group (`crg_sync_div_grp`)."""

    group_name: str
    mode: str                 # "SYNC_ICG" | "SYNC_50DUTY"
    parent_clk: str
    members: list[ClkNode]
    div_width: int
    has_dynamic: bool
    upd_tgl_wire: str
    ack_tgl_wire: str
    busy_wire: str

    @property
    def mode_icg(self) -> bool:
        return self.mode == "SYNC_ICG"


@dataclass
class ResolvedMode:
    """Resolved operating mode / voltage corner (PLL targets + MUX selects + DIV ratios + frequencies)."""

    mode: OperatingMode
    pll_overrides: dict[str, float]        # pll_source_name -> tuned MHz (when != freq_mhz_max)
    mux_locks: dict[str, tuple[int, str]]  # mux_node_name -> (sel_idx, active_parent)
    div_overrides: dict[str, int]          # div/sync_div/clken node_name -> div_ratio
    gated_off: list[str]                   # channel names marked OFF in this mode
    clk_freqs: dict[str, float]            # resolved MHz for every source & clock node
    channel_rows: list[dict[str, object]]  # summary rows for docs / YAML IR
    inherited: bool = False                # True when synthesized via upstream cross-CRG inheritance


@dataclass
class RegField:
    reg_name: str
    field_name: str       # Clean SystemRDL identifier inside the register
    offset: int
    lsb: int
    msb: int
    reset_val: int
    signal_name: str      # Internal SV net name
    target_node: str
    kind: str             # RO_ID | ICG_EN | MUX_SEL | MUX_ACT | MUX_BUSY | DIV_RATIO | DIV_CURR | DIV_BUSY | SYNC_DIV_UPD | SYNC_DIV_BUSY | SW_RST_N | CBC_BUSY | PLL_LOCK | OBS_EN | OBS_SEL | OBS_DIV | RST_CAUSE_RO | RST_CAUSE_CLR | RST_MASK
    description: str = ""
    swmod: bool = False       # PeakRDL `swmod = true;` -> generates 1-cycle APB write strobe
    singlepulse: bool = False # PeakRDL `sw = w; singlepulse = true;` -> auto-clearing 1-cycle pulse

    @property
    def width(self) -> int:
        return self.msb - self.lsb + 1

    @property
    def is_ro(self) -> bool:
        return self.kind in {
            "RO_ID", "MUX_ACT", "MUX_BUSY", "DIV_CURR", "DIV_BUSY",
            "SYNC_DIV_BUSY", "CBC_BUSY", "PLL_LOCK", "RST_CAUSE_RO",
            "CLK_EN_STAT",
            "RST_STAT",
        }

    @property
    def hwif_expr(self) -> str:
        """PeakRDL regblock hwif struct access path."""
        if self.kind == "RO_ID":
            return ""
        if self.is_ro:
            return f"hwif_in.{self.reg_name}.{self.field_name}.next"
        return f"hwif_out.{self.reg_name}.{self.field_name}.value"

    @property
    def swmod_expr(self) -> str:
        return f"hwif_out.{self.reg_name}.{self.field_name}.swmod"


@dataclass
class RegDef:
    name: str
    offset: int
    description: str
    has_set_clr: bool = False  # True -> emits Primary + _SET (singlepulse->hwset) + _CLR (singlepulse->hwclr) (12 bytes)
    cold_reset: bool = False   # True -> binds to cold POR reset signal in SystemRDL (survives warm resets!)
    fields: list[RegField] = field(default_factory=list)

    @property
    def byte_span(self) -> int:
        return 12 if self.has_set_clr else 4

    @property
    def reset_value(self) -> int:
        val = 0
        for f in self.fields:
            mask = (1 << f.width) - 1
            val |= (f.reset_val & mask) << f.lsb
        return val


@dataclass
class AnalyzedCrg:
    spec: CrgSpec
    clk_sources_map: dict[str, ClkSource]
    clk_nodes_map: dict[str, ClkNode]
    rst_sources_map: dict[str, RstSource]
    rst_nodes_map: dict[str, RstNode]

    clk_topo_order: list[str]
    rst_topo_order: list[str]

    clk_children: dict[str, list[str]]
    rst_children: dict[str, list[str]]

    clk_freq_max: dict[str, float]
    clk_freq_min: dict[str, float]
    clk_root_sources: dict[str, list[str]]
    clk_async_groups: dict[str, list[str]]
    clk_anchor_pin: dict[str, str]
    clk_anchor_inst: dict[str, str]  # node -> "u_clk_tree/u_anchor_<id>" when crg_clk_buf anchor is inserted

    # PLL lock-gated sources
    locked_plls: list[ClkSource]

    # CBC bindings (CBC_ASYNC & CBC_SYNC_CLKON)
    cbc_bindings: list[CbcBinding]
    cbc_by_rst: dict[str, CbcBinding]
    cbc_by_clk: dict[str, CbcBinding]

    # Resolved Operating Modes / Voltage Corners (PLL tuning + MUX + DIV)
    resolved_modes: list[ResolvedMode]

    # Phase-aligned synchronous divider groups
    sync_div_groups: list[SyncDivGroupBinding]
    sync_div_by_clk: dict[str, tuple[SyncDivGroupBinding, int]]

    # Silicon bring-up clock observation sources (empty when enable_clk_obs=N)
    clk_obs_sources: list[str]

    # Cold-POR-latched warm reset cause sources (non-POR, non-TOP_IN root reset sources)
    rst_cause_sources: list[RstSource]
    # Software-maskable reset sources (WDT / DBG) for bring-up & JTAG debug (`RST_MASK`)
    rst_mask_sources: list[RstSource]

    # PeakRDL CSR map
    registers: list[RegDef]
    node_reg_fields: dict[str, list[RegField]]

    warnings: list[str] = field(default_factory=list)


def _topo_sort(
    sources: set[str],
    nodes_parents: dict[str, list[str]],
    kind: str,
    errors: list[str],
) -> list[str]:
    all_valid = sources | set(nodes_parents.keys())
    indeg: dict[str, int] = {}
    children: dict[str, list[str]] = defaultdict(list)

    for node, parents in nodes_parents.items():
        cnt = 0
        for p in parents:
            if p not in all_valid:
                errors.append(f"{kind} node '{node}' references unknown parent '{p}'")
            else:
                children[p].append(node)
                if p in nodes_parents:
                    cnt += 1
        indeg[node] = cnt

    q: deque[str] = deque(n for n in nodes_parents if indeg[n] == 0)
    order: list[str] = []
    while q:
        curr = q.popleft()
        order.append(curr)
        for ch in children[curr]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)

    if len(order) != len(nodes_parents):
        stuck = [n for n in nodes_parents if n not in set(order)]
        errors.append(f"{kind} graph contains cycle(s) involving nodes: {stuck}")

    return order


def _needs_clk_anchor(
    node: ClkNode,
    sync_div_by_clk: dict[str, tuple[SyncDivGroupBinding, int]],
    auto_clk_anchor: bool,
    default_mux_policy: str = "EXPAND",
) -> bool:
    """Return True when this clock node should instantiate a dedicated `crg_clk_buf` anchor.

    Rules (zero Excel overhead — completely tool-managed):
      - SYNC_DIV: ALWAYS gets an anchor buffer (breaks out of vector bus without generate paths).
      - When `auto_clk_anchor=True` (default):
          * DIV & INV: ALWAYS get an anchor buffer so every `create_generated_clock` binds to a
            `size_only` physical leaf clock buffer output pin (immune to ungroup / flatten).
          * MUX / GF_MUX: gets an anchor buffer when exported OR when STA policy is non-LOCK
            (EXPAND/SUBSET), so `-combinational` generated clocks bind to a stable leaf pin.
          * ICG, OCC, BUF, CLKEN: NEVER wrapped (ICG/OCC/BUF are already leaf cells; CLKEN is data).
    """
    if node.cell_type == "SYNC_DIV" and node.name in sync_div_by_clk:
        return True
    if not auto_clk_anchor:
        return False
    if node.cell_type in {"DIV", "INV"}:
        return True
    if node.cell_type in {"MUX", "GF_MUX"}:
        if node.export_port:
            return True
        if len(node.parents) > 1:
            pol = (node.sta_mux_policy or default_mux_policy or "EXPAND").strip().upper()
            if not (pol in {"LOCK_MAX", "LOCK_FIRST"} or pol.startswith("LOCK:")):
                return True
    return False


def _anchor_pin_for_clk(
    node: ClkNode,
    anchor_inst: str | None,
) -> str:
    """Return a clean, flat, synthesis-stable anchor pin inside u_clk_tree (no generate paths)."""
    if anchor_inst:
        return f"{anchor_inst}/clk_out"
    if node.cell_type == "CLKEN":
        return f"u_clk_tree/u_{node.name}/clken_out"
    return f"u_clk_tree/u_{node.name}/clk_out"


def _pub_clk_name(n: ClkNode) -> str:
    """ECO-stable public channel name for CSR fields/registers and top-level hw_clk_req ports."""
    return n.channel_name or n.name


def _allocate_registers(
    spec: CrgSpec,
    clk_topo: list[str],
    rst_topo: list[str],
    clk_nodes_map: dict[str, ClkNode],
    rst_nodes_map: dict[str, RstNode],
    locked_plls: list[ClkSource],
    cbc_bindings: list[CbcBinding],
    sync_div_groups: list[SyncDivGroupBinding],
    clk_obs_sources: list[str],
    rst_cause_sources: list[RstSource],
    rst_mask_sources: list[RstSource],
    errors: list[str],
) -> tuple[list[RegDef], dict[str, list[RegField]]]:
    """Allocate CSR registers with SET/CLR atomic aliases, full RO status feedback,
    and optional pinned reg_offset support.
    """
    regs: list[RegDef] = []
    node_fields: dict[str, list[RegField]] = defaultdict(list)
    used_offsets: dict[int, str] = {}
    used_reg_names: set[str] = set()
    next_auto_offset = 0x0000

    # Pass 1: Pre-reserve 0x0000 (CRG_INFO) and all user-pinned reg_offsets so
    # auto-allocated registers never falsely collide with low pinned offsets.
    used_offsets[0x0000] = "CRG_INFO"
    for name in clk_topo:
        n = clk_nodes_map[name]
        if n.reg_offset is None:
            continue
        if n.cell_type in {"MUX", "GF_MUX"} and n.sw_ctrl:
            rname = f"CLK_SEL_{_pub_clk_name(n).upper()}"
        elif n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"} and n.sw_ctrl:
            rname = f"CLK_DIV_{_pub_clk_name(n).upper()}"
        else:
            continue
        if n.reg_offset in used_offsets:
            errors.append(
                f"{spec.config.module_name}: Pinned reg_offset 0x{n.reg_offset:03X} for '{rname}' "
                f"collides with '{used_offsets[n.reg_offset]}'"
            )
        else:
            used_offsets[n.reg_offset] = rname

    def _claim_offset(rname: str, span: int, pinned: int | None = None) -> int:
        nonlocal next_auto_offset
        rk = rname.upper()
        req_names = [rk, f"{rk}_SET", f"{rk}_CLR"] if span == 12 else [rk]
        for rn_chk in req_names:
            if rn_chk in used_reg_names:
                errors.append(f"{spec.config.module_name}: Duplicate CSR register name '{rn_chk}'")
            used_reg_names.add(rn_chk)
        if pinned is not None:
            for b in range(0, span, 4):
                addr = pinned + b
                existing = used_offsets.get(addr)
                if existing is not None and existing != rname:
                    errors.append(
                        f"{spec.config.module_name}: Pinned reg_offset 0x{addr:03X} for '{rname}' "
                        f"collides with '{existing}'"
                    )
                used_offsets[addr] = rname
            return pinned
        # Find next contiguous free slot
        while any((next_auto_offset + b) in used_offsets for b in range(0, span, 4)):
            next_auto_offset += 4
        chosen = next_auto_offset
        for b in range(0, span, 4):
            used_offsets[chosen + b] = rname
        next_auto_offset = chosen + span
        return chosen

    # 0x0000: CRG_INFO (RO)
    off = _claim_offset("CRG_INFO", 4, 0x0000)
    regs.append(
        RegDef(
            name="CRG_INFO",
            offset=off,
            description="CRG Hardware Revision & Feature Flags (RO)",
            fields=[
                RegField(
                    reg_name="CRG_INFO",
                    field_name="rev_id",
                    offset=off,
                    lsb=0,
                    msb=15,
                    reset_val=0x0300,
                    signal_name="",
                    target_node="",
                    kind="RO_ID",
                    description="CRG IP Revision 0x0300 (PeakRDL SET/CLR + 4-Mode CBC + Operating Modes)",
                )
            ],
        )
    )

    # 1) PLL Lock Status Register(s) (RO, chunked by 32 bits for large SoCs)
    for chunk_idx in range(0, len(locked_plls), 32):
        chunk = locked_plls[chunk_idx : chunk_idx + 32]
        suffix = "" if chunk_idx == 0 else f"_{chunk_idx // 32}"
        rname = f"PLL_STATUS{suffix}"
        off = _claim_offset(rname, 4)
        rdef = RegDef(name=rname, offset=off, description="PLL / Local PLL Synchronized Lock Status (RO, 1=Locked)")
        for bit, s in enumerate(chunk):
            rf = RegField(
                reg_name=rname,
                field_name=f"{s.name}_lock",
                offset=off,
                lsb=bit,
                msb=bit,
                reset_val=0,
                signal_name=f"pll_lock_sync_{s.name}",
                target_node=s.name,
                kind="PLL_LOCK",
                description=f"Synchronized lock indicator for {s.name}",
            )
            rdef.fields.append(rf)
            node_fields[s.name].append(rf)
        regs.append(rdef)

    # Helper for 2-pass ECO bit allocation (supports >= 32 spilling into _1/_2 registers)
    def _pack_eco_bits(
        items: list,
        get_bit_pos,
        get_name,
        reg_prefix: str,
    ) -> list[tuple[int, list[tuple[int, object]]]]:
        placed: dict[int, object] = {}
        placed_names: dict[int, str] = {}
        auto_items: list = []
        for item in items:
            bp = get_bit_pos(item)
            iname = get_name(item)
            if bp is None:
                auto_items.append(item)
            else:
                if bp < 0:
                    errors.append(f"{spec.config.module_name}: Negative bit position {bp} for '{iname}' in {reg_prefix}")
                elif bp in placed:
                    errors.append(
                        f"{spec.config.module_name}: Bit {bp} conflict in {reg_prefix}: "
                        f"'{placed_names[bp]}' and '{iname}'"
                    )
                else:
                    placed[bp] = item
                    placed_names[bp] = iname
        next_free = 0
        for item in auto_items:
            while next_free in placed:
                next_free += 1
            placed[next_free] = item
            placed_names[next_free] = get_name(item)
            next_free += 1
        if not placed:
            return []
        num_chunks = (max(placed.keys()) // 32) + 1
        chunks: list[tuple[int, list[tuple[int, object]]]] = []
        for c_idx in range(num_chunks):
            base = c_idx * 32
            entries = [
                (b - base, placed[b])
                for b in range(base, base + 32)
                if b in placed
            ]
            if entries:
                chunks.append((c_idx, entries))
        return chunks

    # 2) Clock Gate Enables — Atomic SET/CLR triplet per subsystem (Primary + _SET + _CLR)
    icg_by_subsys: dict[str, list[ClkNode]] = defaultdict(list)
    for name in clk_topo:
        n = clk_nodes_map[name]
        if (n.cell_type == "ICG" and n.sw_ctrl) or (n.cell_type in {"SYNC_DIV", "CLKEN"} and n.icg_sw_ctrl):
            icg_by_subsys[n.subsystem].append(n)
        elif n.en_bit_pos is not None:
            errors.append(
                f"{spec.config.module_name}: Node '{n.name}' specifies en_bit_pos={n.en_bit_pos} "
                f"but has no SW-controlled clock gate (CLK_EN)"
            )

    for subsys, nodes in icg_by_subsys.items():
        for chunk_idx, chunk_entries in _pack_eco_bits(
            nodes,
            lambda x: x.en_bit_pos,
            lambda x: x.name,
            f"CLK_EN_{subsys}",
        ):
            suffix = "" if chunk_idx == 0 else f"_{chunk_idx}"
            rname = f"CLK_EN_{subsys}{suffix}"
            off = _claim_offset(rname, 12)  # +0: Primary, +4: _SET (W1S), +8: _CLR (W1C)
            rdef = RegDef(
                name=rname,
                offset=off,
                has_set_clr=True,
                description=f"{subsys} Clock Gate Enable (Atomic _SET @ +0x4, _CLR @ +0x8)",
            )
            for bit, n in chunk_entries:
                pub = _pub_clk_name(n)
                rf = RegField(
                    reg_name=rname,
                    field_name=pub,
                    offset=off,
                    lsb=bit,
                    msb=bit,
                    reset_val=n.default_en,
                    signal_name=f"reg_en_{n.name}",
                    target_node=n.name,
                    kind="ICG_EN",
                    description=f"Clock gate enable for {pub}",
                )
                rdef.fields.append(rf)
                node_fields[n.name].append(rf)
            regs.append(rdef)

            if spec.config.enable_clk_en_status:
                sname = f"CLK_EN_STATUS_{subsys}{suffix}"
                soff = _claim_offset(sname, 4)
                sdef = RegDef(
                    name=sname,
                    offset=soff,
                    description=f"{subsys} Settled Clock Gate Enable Status (RO, 1-cycle settled in target clock domain)",
                )
                for bit, n in chunk_entries:
                    pub = _pub_clk_name(n)
                    srf = RegField(
                        reg_name=sname,
                        field_name=pub,
                        offset=soff,
                        lsb=bit,
                        msb=bit,
                        reset_val=next((int(cb.sync_rst_ip) for cb in cbc_bindings if n.name in cb.gated_clks), n.default_en),
                        signal_name=f"clk_en_stat_{n.name}",
                        target_node=n.name,
                        kind="CLK_EN_STAT",
                        description=f"1-cycle settled clock-enable status for {pub} (0=physically gated off, 1=running)",
                    )
                    sdef.fields.append(srf)
                    node_fields[n.name].append(srf)
                regs.append(sdef)

    # 3) Clock MUX Select (RW) + MUX Status (RO: active_sel one-hot + switch_busy)
    for name in clk_topo:
        n = clk_nodes_map[name]
        if n.cell_type in {"MUX", "GF_MUX"} and n.sw_ctrl:
            pub = _pub_clk_name(n)
            rname = f"CLK_SEL_{pub.upper()}"
            off = _claim_offset(rname, 4, pinned=n.reg_offset)
            rf_sel = RegField(
                reg_name=rname,
                field_name="sel",
                offset=off,
                lsb=0,
                msb=n.sel_width - 1,
                reset_val=0,
                signal_name=f"reg_sel_{n.name}",
                target_node=n.name,
                kind="MUX_SEL",
                description=f"Clock select for {pub} ({', '.join(f'{i}:{p}' for i, p in enumerate(n.parents))})",
            )
            regs.append(RegDef(name=rname, offset=off, description=f"Clock MUX Select for {pub}", fields=[rf_sel]))
            node_fields[n.name].append(rf_sel)

            st_name = f"MUX_STATUS_{pub.upper()}"
            st_off = _claim_offset(st_name, 4)
            if len(n.parents) > 31:
                errors.append(
                    f"{spec.config.module_name}: MUX '{pub}' has {len(n.parents)} inputs (>31 max for 32-bit MUX_STATUS)"
                )
            mux_bsy_bit = 16 if len(n.parents) <= 16 else 31
            rf_act = RegField(
                reg_name=st_name,
                field_name="active_sel",
                offset=st_off,
                lsb=0,
                msb=min(30, len(n.parents) - 1),
                reset_val=1,
                signal_name=f"mux_active_sel_{n.name}",
                target_node=n.name,
                kind="MUX_ACT",
                description=f"One-hot active channel of {pub} (confirm handover before touching old PLL)",
            )
            rf_bsy = RegField(
                reg_name=st_name,
                field_name="switch_busy",
                offset=st_off,
                lsb=mux_bsy_bit,
                msb=mux_bsy_bit,
                reset_val=0,
                signal_name=f"mux_switch_busy_{n.name}",
                target_node=n.name,
                kind="MUX_BUSY",
                description=f"1 while glitch-free handover of {pub} is in progress",
            )
            regs.append(
                RegDef(
                    name=st_name,
                    offset=st_off,
                    description=f"Clock MUX Active Channel & Handover Status for {pub} (RO)",
                    fields=[rf_act, rf_bsy],
                )
            )
            node_fields[n.name].extend([rf_act, rf_bsy])

    # 4) Clock Divider Ratio (RW) + Divider Status (RO: div_curr + div_busy)
    for name in clk_topo:
        n = clk_nodes_map[name]
        if n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"} and n.sw_ctrl:
            pub = _pub_clk_name(n)
            is_sync_grp = (n.cell_type == "SYNC_DIV")
            rname = f"CLK_DIV_{pub.upper()}"
            off = _claim_offset(rname, 4, pinned=n.reg_offset)
            rf_div = RegField(
                reg_name=rname,
                field_name="ratio",
                offset=off,
                lsb=0,
                msb=n.div_width - 1,
                reset_val=n.div_default,
                signal_name=f"reg_div_{n.name}",
                target_node=n.name,
                kind="DIV_RATIO",
                swmod=(not is_sync_grp),  # Standalone DIV auto-triggers CDC toggle via PeakRDL swmod
                description=(
                    f"Phase-aligned divider ratio for {pub} ({n.div_min}..{n.div_max}, default={n.div_default}; "
                    f"applied atomically via SYNC_DIV_CTRL_{n.sync_group.upper()})"
                    if is_sync_grp
                    else f"Divider ratio for {pub} ({n.div_min}..{n.div_max}, default={n.div_default}; auto CDC-load on write)"
                ),
            )
            regs.append(RegDef(name=rname, offset=off, description=f"Clock Divider Ratio for {pub}", fields=[rf_div]))
            node_fields[n.name].append(rf_div)

            if is_sync_grp and n.div_width > 32:
                errors.append(
                    f"{spec.config.module_name}: SYNC_DIV '{pub}' width {n.div_width} exceeds 32-bit CSR limit"
                )
            if not is_sync_grp:
                st_name = f"DIV_STATUS_{pub.upper()}"
                st_off = _claim_offset(st_name, 4)
                if n.div_width > 31:
                    errors.append(
                        f"{spec.config.module_name}: Divider '{pub}' width {n.div_width} exceeds 31-bit DIV_STATUS limit"
                    )
                div_bsy_bit = 16 if n.div_width <= 16 else 31
                rf_cur = RegField(
                    reg_name=st_name,
                    field_name="div_curr",
                    offset=st_off,
                    lsb=0,
                    msb=min(30, n.div_width - 1),
                    reset_val=n.div_default,
                    signal_name=f"div_curr_{n.name}",
                    target_node=n.name,
                    kind="DIV_CURR",
                    description=f"Currently active divide ratio of {pub}",
                )
                rf_bsy = RegField(
                    reg_name=st_name,
                    field_name="div_busy",
                    offset=st_off,
                    lsb=div_bsy_bit,
                    msb=div_bsy_bit,
                    reset_val=0,
                    signal_name=f"div_busy_{n.name}",
                    target_node=n.name,
                    kind="DIV_BUSY",
                    description=f"1 while new divider ratio for {pub} is pending wrap boundary",
                )
                regs.append(
                    RegDef(
                        name=st_name,
                        offset=st_off,
                        description=f"Clock Divider Active Ratio & Busy Status for {pub} (RO)",
                        fields=[rf_cur, rf_bsy],
                    )
                )
                node_fields[n.name].extend([rf_cur, rf_bsy])

    # 4b) Phase-Aligned Synchronous Divider Group Atomic Update & Busy Registers
    for grp in sync_div_groups:
        if not grp.has_dynamic:
            continue
        gname_u = grp.group_name.upper()
        rname = f"SYNC_DIV_CTRL_{gname_u}"
        off = _claim_offset(rname, 4)
        rf_upd = RegField(
            reg_name=rname,
            field_name="sync_update",
            offset=off,
            lsb=0,
            msb=0,
            reset_val=0,
            signal_name=f"reg_sync_upd_{grp.group_name}",
            target_node=grp.group_name,
            kind="SYNC_DIV_UPD",
            singlepulse=True,
            description=f"Write 1 to atomically apply all ratios in sync group '{grp.group_name}' at phase boundary",
        )
        rf_bsy = RegField(
            reg_name=rname,
            field_name="grp_busy",
            offset=off,
            lsb=16,
            msb=16,
            reset_val=0,
            signal_name=grp.busy_wire,
            target_node=grp.group_name,
            kind="SYNC_DIV_BUSY",
            description=f"1 while sync group '{grp.group_name}' is waiting for LCM phase alignment boundary",
        )
        regs.append(
            RegDef(
                name=rname,
                offset=off,
                description=f"Phase-Aligned Sync Divider Group '{grp.group_name}' ({grp.mode}) Atomic Update & Busy",
                fields=[rf_upd, rf_bsy],
            )
        )

    # 5) Software Reset Controls — Atomic SET/CLR triplet per subsystem (SET=release, CLR=assert)
    rst_by_subsys: dict[str, list[RstNode]] = defaultdict(list)
    for name in rst_topo:
        rn = rst_nodes_map[name]
        if rn.sw_ctrl:
            rst_by_subsys[rn.subsystem].append(rn)
        elif rn.rst_bit_pos is not None:
            errors.append(
                f"{spec.config.module_name}: Reset node '{rn.name}' specifies rst_bit_pos={rn.rst_bit_pos} "
                f"but sw_ctrl is False"
            )

    for subsys, nodes in rst_by_subsys.items():
        for chunk_idx, chunk_entries in _pack_eco_bits(
            nodes,
            lambda x: x.rst_bit_pos,
            lambda x: x.name,
            f"SW_RST_{subsys}",
        ):
            suffix = "" if chunk_idx == 0 else f"_{chunk_idx}"
            rname = f"SW_RST_{subsys}{suffix}"
            off = _claim_offset(rname, 12)
            rdef = RegDef(
                name=rname,
                offset=off,
                has_set_clr=True,
                description=f"{subsys} SW Reset Control (1=Release, 0=Assert; Atomic _SET @ +0x4, _CLR @ +0x8)",
            )
            for bit, rn in chunk_entries:
                rf = RegField(
                    reg_name=rname,
                    field_name=rn.name,
                    offset=off,
                    lsb=bit,
                    msb=bit,
                    reset_val=rn.default_deassert,
                    signal_name=f"reg_sw_rst_n_{rn.name}",
                    target_node=rn.name,
                    kind="SW_RST_N",
                    description=f"SW reset (active-low, mode={rn.rst_mode}) for {rn.name}",
                )
                rdef.fields.append(rf)
                node_fields[rn.name].append(rf)
            regs.append(rdef)

            if spec.config.enable_rst_status:
                sname = f"RST_STATUS_{subsys}{suffix}"
                soff = _claim_offset(sname, 4)
                sdef = RegDef(
                    name=sname,
                    offset=soff,
                    description=(
                        f"{subsys} Reset Settled Status (RO, 1=Deasserted/Running, 0=In Reset; "
                        f"1-cycle settled in sync_clk/CBC domain + APB CDC sync)"
                    ),
                )
                for bit, rn in chunk_entries:
                    srf = RegField(
                        reg_name=sname,
                        field_name=rn.name,
                        offset=soff,
                        lsb=bit,
                        msb=bit,
                        reset_val=0,
                        signal_name=f"rst_stat_{rn.name}",
                        target_node=rn.name,
                        kind="RST_STAT",
                        description=f"1-cycle settled reset status for {rn.name} (1=Deasserted/Running, 0=In Reset)",
                    )
                    sdef.fields.append(srf)
                    node_fields[rn.name].append(srf)
                regs.append(sdef)
    for chunk_idx in range(0, len(cbc_bindings), 32):
        chunk = cbc_bindings[chunk_idx : chunk_idx + 32]
        suffix = "" if chunk_idx == 0 else f"_{chunk_idx // 32}"
        rname = f"CBC_STATUS{suffix}"
        off = _claim_offset(rname, 4)
        rdef = RegDef(
            name=rname,
            offset=off,
            description="Clock Branch Controller (CBC) Sequence Busy Status (RO, 1=Busy)",
        )
        for bit, cb in enumerate(chunk):
            cb_clk_labels = ", ".join(
                clk_nodes_map[c].channel_name if c in clk_nodes_map else c
                for c in cb.gated_clks
            )
            rf = RegField(
                reg_name=rname,
                field_name=cb.rst_node,
                offset=off,
                lsb=bit,
                msb=bit,
                reset_val=0,
                signal_name=cb.busy_wire,
                target_node=cb.rst_node,
                kind="CBC_BUSY",
                description=f"CBC busy ({cb.rst_mode}) for {cb.rst_node} / {cb_clk_labels}",
            )
            rdef.fields.append(rf)
        regs.append(rdef)

    # 7) Silicon Bring-Up Clock Observation Control Register (when enable_clk_obs=Y)
    if spec.config.enable_clk_obs and clk_obs_sources:
        obs_sel_w = max(1, math.ceil(math.log2(max(2, len(clk_obs_sources)))))
        obs_div_w = max(1, min(6, spec.config.clk_obs_div_bits))
        obs_div_lsb = 16 if obs_sel_w <= 8 else max(16, 8 + obs_sel_w)
        if obs_div_lsb + obs_div_w > 32:
            errors.append(
                f"{spec.config.module_name}: CLK_OBS_CTRL bitfields overflow 32 bits "
                f"(obs_sel_w={obs_sel_w}, obs_div_w={obs_div_w}; max 2^18 observable clocks)"
            )
        o_off = _claim_offset("CLK_OBS_CTRL", 4)
        obs_list_desc = ", ".join(f"{i}:{c}" for i, c in enumerate(clk_obs_sources[:16]))
        if len(clk_obs_sources) > 16:
            obs_list_desc += f", ... ({len(clk_obs_sources)} total)"
        regs.append(
            RegDef(
                name="CLK_OBS_CTRL",
                offset=o_off,
                description="Silicon Bring-Up Clock Observation Monitor Control (GPIO probe)",
                fields=[
                    RegField(
                        reg_name="CLK_OBS_CTRL",
                        field_name="obs_en",
                        offset=o_off,
                        lsb=0,
                        msb=0,
                        reset_val=0,
                        signal_name="reg_clk_obs_en",
                        target_node="clk_obs",
                        kind="OBS_EN",
                        description="Enable clock observation output (0=gated OFF for low EMI)",
                    ),
                    RegField(
                        reg_name="CLK_OBS_CTRL",
                        field_name="obs_sel",
                        offset=o_off,
                        lsb=8,
                        msb=min(31, 8 + obs_sel_w - 1),
                        reset_val=0,
                        signal_name="reg_clk_obs_sel",
                        target_node="clk_obs",
                        kind="OBS_SEL",
                        description=f"Observed clock index ({obs_list_desc})",
                    ),
                    RegField(
                        reg_name="CLK_OBS_CTRL",
                        field_name="obs_div_pow2",
                        offset=o_off,
                        lsb=obs_div_lsb,
                        msb=min(31, obs_div_lsb + obs_div_w - 1),
                        reset_val=min(3, (1 << obs_div_w) - 1),
                        signal_name="reg_clk_obs_div",
                        target_node="clk_obs",
                        kind="OBS_DIV",
                        description="Pre-divider power of 2 (0/1=/2 min Debug-Bus safe, 2=/4, 3=/8, ..., 7=/128)",
                    ),
                ],
            )
        )

    # 8b) Cold-POR-Latched Reset Cause Status & W1C Clear Registers (chunked by 32 bits; bit 0 of reg 0 = por_flag)
    if rst_cause_sources:
        cause_items: list[tuple[bool, RstSource | None]] = [(True, None)] + [
            (False, rs) for rs in rst_cause_sources
        ]
        for chunk_idx in range(0, len(cause_items), 32):
            chunk = cause_items[chunk_idx : chunk_idx + 32]
            suffix = "" if chunk_idx == 0 else f"_{chunk_idx // 32}"
            rc_name = f"RST_CAUSE{suffix}"
            rc_off = _claim_offset(rc_name, 4)
            rc_fields: list[RegField] = []
            clr_name = f"RST_CAUSE_CLR{suffix}"
            clr_off = _claim_offset(clr_name, 4)
            clr_fields: list[RegField] = []
            for bit, (is_por, rs) in enumerate(chunk):
                if is_por:
                    rc_fields.append(
                        RegField(
                            reg_name=rc_name,
                            field_name="por_flag",
                            offset=rc_off,
                            lsb=bit,
                            msb=bit,
                            reset_val=1,
                            signal_name="rst_cause_por_flag",
                            target_node=spec.config.por_rst_name,
                            kind="RST_CAUSE_RO",
                            description="1 after cold POR until cleared via RST_CAUSE_CLR.por_clr",
                        )
                    )
                    clr_fields.append(
                        RegField(
                            reg_name=clr_name,
                            field_name="por_clr",
                            offset=clr_off,
                            lsb=bit,
                            msb=bit,
                            reset_val=0,
                            signal_name="reg_rst_cause_clr_por",
                            target_node=spec.config.por_rst_name,
                            kind="RST_CAUSE_CLR",
                            singlepulse=True,
                            description="Write 1 to clear RST_CAUSE.por_flag",
                        )
                    )
                else:
                    assert rs is not None
                    if rs.name.lower() == "por":
                        errors.append(
                            f"{spec.config.module_name}: Non-POR reset source '{rs.name}' collides with built-in "
                            f"RST_CAUSE.por_flag / RST_CAUSE_CLR.por_clr (rename source, e.g. 'ext_por_req')"
                        )
                    rc_fields.append(
                        RegField(
                            reg_name=rc_name,
                            field_name=f"{rs.name}_flag",
                            offset=rc_off,
                            lsb=bit,
                            msb=bit,
                            reset_val=0,
                            signal_name=f"rst_cause_flag_{rs.name}",
                            target_node=rs.name,
                            kind="RST_CAUSE_RO",
                            description=f"Sticky warm-reset cause flag for {rs.name} ({rs.src_type}; survives warm resets)",
                        )
                    )
                    clr_fields.append(
                        RegField(
                            reg_name=clr_name,
                            field_name=f"{rs.name}_clr",
                            offset=clr_off,
                            lsb=bit,
                            msb=bit,
                            reset_val=0,
                            signal_name=f"reg_rst_cause_clr_{rs.name}",
                            target_node=rs.name,
                            kind="RST_CAUSE_CLR",
                            singlepulse=True,
                            description=f"Write 1 to clear {rc_name}.{rs.name}_flag",
                        )
                    )
            regs.append(
                RegDef(
                    name=rc_name,
                    offset=rc_off,
                    description="Cold-POR-Reset Sticky Reset Cause Status (RO, survives warm resets; clear via RST_CAUSE_CLR)",
                    fields=rc_fields,
                )
            )
            regs.append(
                RegDef(
                    name=clr_name,
                    offset=clr_off,
                    description=f"Write-1-to-Clear (W1C) Pulse Register for {rc_name} Sticky Flags",
                    fields=clr_fields,
                )
            )

    # 8c) Reset Source Mask Register(s) (chunked by 32 bits for large SoCs)
    for chunk_idx in range(0, len(rst_mask_sources), 32):
        chunk = rst_mask_sources[chunk_idx : chunk_idx + 32]
        suffix = "" if chunk_idx == 0 else f"_{chunk_idx // 32}"
        m_name = f"RST_MASK{suffix}"
        m_off = _claim_offset(m_name, 4)
        m_fields: list[RegField] = []
        for idx, rs in enumerate(chunk):
            m_fields.append(
                RegField(
                    reg_name=m_name,
                    field_name=f"{rs.name}_mask",
                    offset=m_off,
                    lsb=idx,
                    msb=idx,
                    reset_val=0,
                    signal_name=f"reg_rst_mask_{rs.name}",
                    target_node=rs.name,
                    kind="RST_MASK",
                    description=f"1=Mask {rs.name} ({rs.src_type}) from triggering reset tree (RST_CAUSE still records it)",
                )
            )
        regs.append(
            RegDef(
                name=m_name,
                offset=m_off,
                description="Warm Reset Source Mask Register for Bring-Up & JTAG Debug (0=Unmasked, 1=Masked)",
                fields=m_fields,
            )
        )

    # Tag cold-POR registers (RST_MASK, RST_CAUSE*, and AON/PMU/DBG subsystem controls)
    # so SystemRDL binds them to cold POR reset instead of warm APB reset (prevents RST_MASK
    # combinational reset feedback loops and warm-reset corruption of AON/Debug domains!).
    _COLD_SUBSYS = {"AON", "PMU", "DBG", "DEBUG"}
    cold_groups = set()
    for group in sync_div_groups:
        cold_flags = {m.subsystem.upper() in _COLD_SUBSYS for m in group.members if m.sw_ctrl}
        if len(cold_flags) > 1:
            errors.append(f"SYNC_DIV {group.group_name}: atomic update spans cold and warm CSR reset domains")
        if cold_flags == {True}:
            cold_groups.add(group.group_name)
    for r in regs:
        if any(f.kind == "SYNC_DIV_UPD" and f.target_node in cold_groups for f in r.fields):
            r.cold_reset = True
            continue
        if any(f.kind in {"RST_MASK", "RST_CAUSE_RO", "RST_CAUSE_CLR"} for f in r.fields):
            r.cold_reset = True
            continue
        if r.fields and all(
            (
                (f.target_node in clk_nodes_map and clk_nodes_map[f.target_node].subsystem.upper() in _COLD_SUBSYS)
                or (f.target_node in rst_nodes_map and rst_nodes_map[f.target_node].subsystem.upper() in _COLD_SUBSYS)
            )
            for f in r.fields
            if f.target_node
        ) and any(f.target_node for f in r.fields):
            r.cold_reset = True

    # Sort registers cleanly by offset for deterministic RDL output
    regs.sort(key=lambda r: r.offset)
    return regs, dict(node_fields)


_MODE_DD_RE = re.compile(
    r"^([0-9]+(?:\.[0-9]+)?)\s*(?:mhz)?\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s*/\s*(\d+))?\s*\)$",
    re.IGNORECASE,
)
_MODE_NUM_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(?:mhz)?$", re.IGNORECASE)
_MODE_SRC_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)(?:@([0-9]+(?:\.[0-9]+)?))?(?:\s*/\s*(\d+))?$"
)
_MODE_DIV_RE = re.compile(r"^/\s*(\d+)$")


def _parse_mode_cell(
    raw: str,
) -> tuple[bool, float | None, str, float | None, int | None]:
    """Parse a `Mode: <NAME>` cell -> (is_off, target_mhz, src_hint, pll_mhz_hint, div_hint)."""
    s = raw.strip()
    if s.upper() == "OFF":
        return (True, None, "", None, None)
    m_div = _MODE_DIV_RE.match(s)
    if m_div:
        return (False, None, "", None, int(m_div.group(1)))
    m_dd = _MODE_DD_RE.match(s)
    if m_dd:
        return (
            False,
            float(m_dd.group(1)),
            m_dd.group(2),
            None,
            int(m_dd.group(3)) if m_dd.group(3) else None,
        )
    m_num = _MODE_NUM_RE.match(s)
    if m_num:
        return (False, float(m_num.group(1)), "", None, None)
    m_src = _MODE_SRC_RE.match(s)
    if m_src:
        return (
            False,
            None,
            m_src.group(1),
            float(m_src.group(2)) if m_src.group(2) else None,
            int(m_src.group(3)) if m_src.group(3) else None,
        )
    return (False, None, "__INVALID__", None, None)


def _freq_close(a: float, b: float) -> bool:
    """Relative 0.5% frequency match tolerance (safe for both 32.768 kHz and 2 GHz)."""
    return abs(a - b) <= max(1e-4, 0.005 * max(abs(a), abs(b)))


def solve_single_mode(
    spec: CrgSpec,
    mode: OperatingMode,
    clk_topo: list[str],
    clk_sources_map: dict[str, ClkSource],
    clk_nodes_map: dict[str, ClkNode],
    errors: list[str],
    *,
    external_src_freqs: dict[str, float] | None = None,
    inherited: bool = False,
) -> ResolvedMode:
    """Solve a single OperatingMode in topological order with 2-pass PLL convergence.

    ``external_src_freqs`` overrides ``TOP_IN`` (or external) clock source frequencies
    during cross-CRG stitching (pass ``0.0`` when an upstream clock is gated OFF).
    """
    mod = spec.config.module_name
    ch_order: list[str] = []
    ch_nodes: dict[str, list[str]] = defaultdict(list)
    for cname in clk_topo:
        ch = clk_nodes_map[cname].channel_name or cname
        if ch not in ch_nodes:
            ch_order.append(ch)
        ch_nodes[ch].append(cname)

    mctx = f"{mod}:Mode[{mode.name}]"

    def active_parents(node, parents, freq):
        active = [p for p in parents if freq.get(p, 0.0) > 0.0]
        if node is None:
            return active
        policy = (node.sta_mux_policy or spec.config.default_mux_policy or "EXPAND").strip()
        if policy.upper() in {"EXPAND", "LOCK_FIRST", "LOCK_MAX"}:
            return active
        allowed = {x.strip() for x in policy.split(":", 1)[-1].split(",")}
        return [p for p in active if p in allowed]

    def choose_mux(node, active, freq):
        if (node.sta_mux_policy or spec.config.default_mux_policy or "").strip().upper() == "LOCK_FIRST":
            return active[0]
        return max(active, key=lambda p: (freq.get(p, 0.0), p in clk_sources_map and
                   clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}))

    def _solve_pass(
        init_pll: dict[str, float], record_errors: bool
    ) -> tuple[
        dict[str, float],
        dict[str, float],
        dict[str, tuple[int, str]],
        dict[str, int],
        list[str],
        list[dict[str, object]],
        bool,
    ]:
        cur_freq: dict[str, float] = {s.name: s.freq_mhz_max for s in spec.clk_sources}
        if external_src_freqs:
            for ek, ev in external_src_freqs.items():
                if ek in cur_freq:
                    cur_freq[ek] = ev
        for pk, pv in init_pll.items():
            cur_freq[pk] = pv
        pass_pll_ovr: dict[str, float] = dict(init_pll)
        pass_pll_locked: dict[str, float] = dict(init_pll)
        mux_locks: dict[str, tuple[int, str]] = {}
        div_overrides: dict[str, int] = {}
        gated_off: list[str] = []
        channel_rows: list[dict[str, object]] = []
        pll_changed = False

        def _err(msg: str) -> None:
            if record_errors:
                errors.append(msg)

        def _set_pll_target(pll_name: str, new_mhz: float, ctx_s: str, *, soft: bool = False) -> None:
            nonlocal pll_changed
            src_obj = clk_sources_map[pll_name]
            if new_mhz <= 0 or new_mhz > src_obj.freq_mhz_max + 1e-6:
                _err(
                    f"{ctx_s}: requested PLL '{pll_name}' frequency {new_mhz:g} MHz "
                    f"exceeds Max MHz ({src_obj.freq_mhz_max:g})"
                )
                return
            if pll_name in pass_pll_locked and not _freq_close(pass_pll_locked[pll_name], new_mhz):
                _err(
                    f"{ctx_s}: conflicting PLL '{pll_name}' targets in mode {mode.name}: "
                    f"{pass_pll_locked[pll_name]:g} MHz vs {new_mhz:g} MHz"
                )
                return
            if not soft:
                pass_pll_locked[pll_name] = round(new_mhz, 3)
            if not _freq_close(new_mhz, src_obj.freq_mhz_max):
                pass_pll_ovr[pll_name] = round(new_mhz, 3)
            if not _freq_close(cur_freq.get(pll_name, src_obj.freq_mhz_max), new_mhz):
                cur_freq[pll_name] = new_mhz
                pll_changed = True

        for ch_name in ch_order:
            stages = ch_nodes[ch_name]
            ch_map = spec.channel_map.get(ch_name, {})
            mux_name = ch_map.get("mux", "")
            div_name = ch_map.get("div") or ch_map.get("sync_div") or ch_map.get("clken") or ""
            icg_name = ch_map.get("icg", "")
            mux_n = clk_nodes_map.get(mux_name) if mux_name else None
            div_n = clk_nodes_map.get(div_name) if div_name else None
            icg_n = clk_nodes_map.get(icg_name) if icg_name else None
            has_sw_gate = (
                (icg_n is not None and icg_n.sw_ctrl)
                or (div_n is not None and div_n.cell_type in {"SYNC_DIV", "CLKEN"} and div_n.icg_sw_ctrl)
            )

            first_n = clk_nodes_map[stages[0]]
            cand_parents = list(mux_n.parents) if mux_n is not None else [first_n.parents[0]]
            dmin = div_n.div_min if div_n is not None else 1
            dmax = div_n.div_max if div_n is not None else 1
            ddef = div_n.div_default if div_n is not None else 1

            raw_cell = "" if inherited else spec.channel_mode_specs.get(ch_name, {}).get(mode.name, "").strip()
            ctx = f"{mctx}.{ch_name}"

            chosen_parent = cand_parents[0]
            chosen_div = ddef
            is_off = False
            tuned_pll_mhz: float | None = None

            if not raw_cell:
                nonzero_parents = active_parents(mux_n, cand_parents, cur_freq)
                if not nonzero_parents:
                    is_off = True
                    gated_off.append(ch_name)
                    out_freq = 0.0
                else:
                    if mux_n is not None:
                        chosen_parent = choose_mux(mux_n, nonzero_parents, cur_freq)
                        if len(nonzero_parents) == 1 or (mux_n.sta_mux_policy or spec.config.default_mux_policy).upper().startswith("LOCK"):
                            mux_locks[mux_name] = (cand_parents.index(chosen_parent), chosen_parent)
                    else:
                        chosen_parent = nonzero_parents[0]
                    out_freq = cur_freq.get(chosen_parent, 0.0) / max(1, chosen_div)
            else:
                off_f, target_mhz, src_hint, pll_hint, div_hint = _parse_mode_cell(raw_cell)
                if src_hint == "__INVALID__":
                    _err(
                        f"{ctx}: cannot parse mode target '{raw_cell}' "
                        "(use MHz e.g. '1600', dropdown '600 MHz (clk_sys_root/2)', 'pll@1600/1', '/4', or 'OFF')"
                    )
                    out_freq = 0.0
                elif off_f:
                    if not has_sw_gate:
                        _err(
                            f"{ctx}: mode target 'OFF' requires a SW-controllable ICG "
                            "(set icg_mode to SW_ON/SW_OFF/SW_ON_HW/SW_OFF_HW)"
                        )
                    is_off = True
                    gated_off.append(ch_name)
                    out_freq = 0.0
                elif src_hint == "" and target_mhz is None and div_hint is not None:
                    if div_n is None and div_hint != 1:
                        _err(f"{ctx}: '/{div_hint}' specified on channel without divider")
                    elif div_n is not None and not (dmin <= div_hint <= dmax):
                        _err(f"{ctx}: divider '/{div_hint}' out of configured range [{dmin}..{dmax}]")
                    chosen_div = div_hint
                    nonzero_parents = active_parents(mux_n, cand_parents, cur_freq)
                    if not nonzero_parents:
                        _err(
                            f"{ctx}: cannot achieve '/{div_hint}' because upstream TOP_IN '{cand_parents[0]}' "
                            f"is gated OFF in mode {mode.name}"
                        )
                        is_off = True
                        out_freq = 0.0
                    else:
                        if mux_n is not None:
                            chosen_parent = choose_mux(mux_n, nonzero_parents, cur_freq)
                            if len(nonzero_parents) == 1 or (mux_n.sta_mux_policy or spec.config.default_mux_policy).upper().startswith("LOCK"):
                                mux_locks[mux_name] = (cand_parents.index(chosen_parent), chosen_parent)
                        else:
                            chosen_parent = nonzero_parents[0]
                        if div_n is not None:
                            div_overrides[div_name] = chosen_div
                        out_freq = cur_freq.get(chosen_parent, 0.0) / max(1, chosen_div)
                elif src_hint:
                    if src_hint not in cand_parents:
                        _err(
                            f"{ctx}: source '{src_hint}' in '{raw_cell}' is not in Source Clocks {cand_parents}"
                        )
                        out_freq = 0.0
                    else:
                        chosen_parent = src_hint
                        if mux_n is not None:
                            mux_locks[mux_name] = (cand_parents.index(src_hint), src_hint)
                        src_obj = clk_sources_map.get(src_hint)
                        is_tunable_pll = src_obj is not None and src_obj.src_type in {"PLL", "LOCAL_PLL"}
                        pf = cur_freq.get(src_hint, 0.0)

                        if pf <= 0.0 and pll_hint is None:
                            if target_mhz is not None:
                                _err(
                                    f"{ctx}: cannot achieve {target_mhz:g} MHz because upstream TOP_IN '{src_hint}' "
                                    f"is gated OFF in mode {mode.name}"
                                )
                            else:
                                _err(
                                    f"{ctx}: cannot achieve '{raw_cell}' because upstream TOP_IN '{src_hint}' "
                                    f"is gated OFF in mode {mode.name}"
                                )
                            out_freq = 0.0
                        else:
                            if pll_hint is not None:
                                if not is_tunable_pll:
                                    _err(f"{ctx}: cannot tune non-PLL source '{src_hint}' with '@{pll_hint:g}'")
                                else:
                                    _set_pll_target(src_hint, pll_hint, ctx)
                                    tuned_pll_mhz = pll_hint
                                chosen_div = div_hint if div_hint is not None else (1 if dmin <= 1 <= dmax else ddef)
                            elif div_hint is not None:
                                if div_n is not None and not (dmin <= div_hint <= dmax):
                                    _err(f"{ctx}: divider '/{div_hint}' out of configured range [{dmin}..{dmax}]")
                                elif div_n is None and div_hint != 1:
                                    _err(f"{ctx}: '/{div_hint}' specified on channel without divider")
                                chosen_div = div_hint
                                if target_mhz is not None:
                                    expected = pf / max(1, chosen_div)
                                    if not _freq_close(expected, target_mhz):
                                        if is_tunable_pll:
                                            _set_pll_target(src_hint, target_mhz * chosen_div, ctx)
                                            tuned_pll_mhz = target_mhz * chosen_div
                                        elif external_src_freqs is not None:
                                            re_d = next(
                                                (d for d in range(dmin, dmax + 1) if pf > 0 and _freq_close(pf / d, target_mhz)),
                                                None,
                                            )
                                            if re_d is not None:
                                                chosen_div = re_d
                                            else:
                                                _err(
                                                    f"{ctx}: '{raw_cell}' yields {expected:g} MHz, not {target_mhz:g} MHz"
                                                )
                                        else:
                                            _err(
                                                f"{ctx}: '{raw_cell}' yields {expected:g} MHz, not {target_mhz:g} MHz"
                                            )
                                    elif is_tunable_pll:
                                        _set_pll_target(src_hint, pf, ctx)
                            elif target_mhz is not None:
                                exact_d = next(
                                    (d for d in range(dmin, dmax + 1) if pf > 0 and _freq_close(pf / d, target_mhz)),
                                    None,
                                )
                                if exact_d is not None:
                                    chosen_div = exact_d
                                    if is_tunable_pll:
                                        _set_pll_target(
                                            src_hint, pf, ctx,
                                            soft=(not record_errors and src_hint not in init_pll),
                                        )
                                elif is_tunable_pll and target_mhz * dmin <= src_obj.freq_mhz_max + 1e-6:
                                    chosen_div = dmin
                                    _set_pll_target(src_hint, target_mhz * chosen_div, ctx)
                                    tuned_pll_mhz = target_mhz * chosen_div
                                else:
                                    avail = [f"{pf / d:g} (/{d})" for d in range(dmin, min(dmax, dmin + 7) + 1) if pf > 0]
                                    _err(
                                        f"{ctx}: cannot achieve {target_mhz:g} MHz from '{src_hint}' "
                                        f"(achievable: {', '.join(avail)})"
                                    )
                            else:
                                chosen_div = ddef

                            if div_n is not None and not (dmin <= chosen_div <= dmax):
                                _err(f"{ctx}: divider '/{chosen_div}' out of range [{dmin}..{dmax}]")
                            elif div_n is None and chosen_div != 1:
                                _err(f"{ctx}: '/{chosen_div}' specified on channel without divider")
                            if div_n is not None:
                                div_overrides[div_name] = chosen_div
                            out_freq = cur_freq.get(chosen_parent, 0.0) / max(1, chosen_div)
                else:
                    assert target_mhz is not None
                    ordered_parents = sorted(
                        cand_parents,
                        key=lambda p: (
                            1 if (p in clk_sources_map and clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}) else 0,
                            cand_parents.index(p),
                        ),
                    )
                    matched: tuple[str, int] | None = None
                    for p in ordered_parents:
                        pf = cur_freq.get(p, 0.0)
                        if pf <= 0:
                            continue
                        for d in range(dmin, dmax + 1):
                            if _freq_close(pf / d, target_mhz):
                                matched = (p, d)
                                break
                        if matched is not None:
                            break
                    if matched is not None:
                        chosen_parent, chosen_div = matched
                        src_obj = clk_sources_map.get(chosen_parent)
                        if src_obj is not None and src_obj.src_type in {"PLL", "LOCAL_PLL"}:
                            _set_pll_target(
                                chosen_parent, cur_freq.get(chosen_parent, 0.0), ctx,
                                soft=(not record_errors and chosen_parent not in init_pll),
                            )
                        if mux_n is not None:
                            mux_locks[mux_name] = (cand_parents.index(chosen_parent), chosen_parent)
                        if div_n is not None:
                            div_overrides[div_name] = chosen_div
                        out_freq = cur_freq.get(chosen_parent, 0.0) / max(1, chosen_div)
                    else:
                        pll_cand = next(
                            (
                                p
                                for p in cand_parents
                                if p in clk_sources_map
                                and clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}
                                and 0 < target_mhz * dmin <= clk_sources_map[p].freq_mhz_max + 1e-6
                            ),
                            None,
                        )
                        if pll_cand is not None:
                            chosen_parent = pll_cand
                            chosen_div = dmin
                            _set_pll_target(pll_cand, target_mhz * chosen_div, ctx)
                            tuned_pll_mhz = target_mhz * chosen_div
                            if mux_n is not None:
                                mux_locks[mux_name] = (cand_parents.index(pll_cand), pll_cand)
                            if div_n is not None:
                                div_overrides[div_name] = chosen_div
                            out_freq = target_mhz
                        elif all(cur_freq.get(p, 0.0) <= 0.0 for p in cand_parents):
                            _err(
                                f"{ctx}: cannot achieve {target_mhz:g} MHz because upstream TOP_IN '{cand_parents[0]}' "
                                f"is gated OFF in mode {mode.name}"
                            )
                            out_freq = 0.0
                        else:
                            avail = []
                            for p in cand_parents:
                                pf = cur_freq.get(p, 0.0)
                                if pf > 0:
                                    for d in range(dmin, min(dmax, dmin + 5) + 1):
                                        avail.append(f"{pf / d:g} ({p}/{d})")
                            _err(
                                f"{ctx}: target {target_mhz:g} MHz is not achievable "
                                f"(options: {', '.join(avail[:8])})"
                            )
                            out_freq = 0.0

            stage_f = cur_freq.get(chosen_parent, 0.0)
            for sname in stages:
                sn = clk_nodes_map[sname]
                if is_off:
                    cur_freq[sname] = 0.0
                elif sn.cell_type in {"DIV", "SYNC_DIV", "CLKEN"}:
                    stage_f = cur_freq.get(chosen_parent, 0.0) / max(1, chosen_div)
                    cur_freq[sname] = stage_f
                else:
                    cur_freq[sname] = stage_f if sname != stages[-1] else out_freq

            if raw_cell or is_off or (mux_n is not None) or (div_n is not None and div_n.sw_ctrl) or inherited:
                channel_rows.append(
                    {
                        "channel": ch_name,
                        "source": "OFF" if is_off else chosen_parent,
                        "pll_mhz": round(tuned_pll_mhz, 3) if tuned_pll_mhz is not None else None,
                        "div": 0 if is_off else chosen_div,
                        "freq_mhz": round(out_freq, 3),
                        "off": is_off,
                        "explicit": bool(raw_cell),
                    }
                )

        return cur_freq, pass_pll_ovr, mux_locks, div_overrides, gated_off, channel_rows, pll_changed

    # Pre-scan explicit PLL targets (pll@freq or MHz(pll/div)) so row order never causes false conflicts
    pre_pll: dict[str, float] = {}
    pre_conflicts: set[str] = set()
    if not inherited:
        for ch_name in ch_order:
            raw_cell = spec.channel_mode_specs.get(ch_name, {}).get(mode.name, "").strip()
            if not raw_cell:
                continue
            off_f, target_mhz, src_hint, pll_hint, div_hint = _parse_mode_cell(raw_cell)
            if off_f or not src_hint or src_hint == "__INVALID__":
                continue
            src_obj = clk_sources_map.get(src_hint)
            if src_obj is None or src_obj.src_type not in {"PLL", "LOCAL_PLL"}:
                continue
            first_node = clk_nodes_map.get(ch_nodes[ch_name][0]) if ch_nodes.get(ch_name) else None
            ch_node = clk_nodes_map.get(ch_name)
            mux_node = clk_nodes_map.get(f"{ch_name}_mux")
            cand_parents: set[str] = set()
            if first_node is not None:
                cand_parents.update(first_node.parents)
            if ch_node is not None:
                cand_parents.update(ch_node.parents)
            if mux_node is not None:
                cand_parents.update(mux_node.parents)
            if cand_parents and src_hint not in cand_parents:
                continue
            req_pll: float | None = None
            if pll_hint is not None:
                req_pll = pll_hint
            elif div_hint is not None and target_mhz is not None:
                req_pll = target_mhz * max(1, div_hint)
            if req_pll is not None and 0 < req_pll <= src_obj.freq_mhz_max + 1e-6:
                if src_hint in pre_pll and not _freq_close(pre_pll[src_hint], req_pll):
                    pre_conflicts.add(src_hint)
                else:
                    pre_pll[src_hint] = round(req_pll, 3)
        for pc in pre_conflicts:
            pre_pll.pop(pc, None)

    cur_freq, pll_overrides, mux_locks, div_overrides, gated_off, channel_rows, changed = _solve_pass(pre_pll, False)
    final_init_pll = dict(pre_pll)
    if changed:
        final_init_pll.update(pll_overrides)
    # Always run final verification pass with record_errors=True after PLL tuning settles
    cur_freq, pll_overrides, mux_locks, div_overrides, gated_off, channel_rows, _ = _solve_pass(
        final_init_pll, True
    )

    # R7-02: Verify every GF_MUX arbitration clock (channel 0 / parents[0]) stays continuously active in this mode
    for m_name in clk_topo:
        m = clk_nodes_map[m_name]
        if m.cell_type != "GF_MUX" or not m.parents:
            continue
        p0 = m.parents[0]
        vis_arb: set[str] = set()
        stk_arb = [p0]
        while stk_arb:
            cur = stk_arb.pop()
            if cur in vis_arb:
                continue
            vis_arb.add(cur)
            cur_ch = _pub_clk_name(clk_nodes_map[cur]) if cur in clk_nodes_map else cur
            if cur in gated_off or cur_ch in gated_off or cur_freq.get(cur, 0.0) <= 0.0:
                errors.append(
                    f"{mod} Mode '{mode.name}': GF_MUX '{_pub_clk_name(m)}' arbitration channel 0 "
                    f"('{p0}') is gated OFF via '{cur}' — channel 0 must remain continuously active "
                    f"for glitch-free arbitration!"
                )
                break
            if cur in clk_nodes_map:
                cn = clk_nodes_map[cur]
                if cn.cell_type in {"MUX", "GF_MUX"} and cn.parents:
                    if cur in mux_locks:
                        stk_arb.append(mux_locks[cur][1])
                    else:
                        stk_arb.append(cn.parents[0])
                else:
                    stk_arb.extend(cn.parents)

    # Check active PLL / LOCAL_PLL whose ref_clk is gated OFF in this mode (#11 / 新-01 / SCH-1)
    active_pll_consumers: set[str] = set()
    for n in spec.clk_nodes:
        if n.name in gated_off or cur_freq.get(n.name, 0.0) <= 0.0:
            continue
        if n.cell_type in {"MUX", "GF_MUX"}:
            eff_parents = [mux_locks[n.name][1]] if n.name in mux_locks else active_parents(n, n.parents, cur_freq)
        else:
            eff_parents = list(n.parents)
        for p in eff_parents:
            if p in clk_sources_map and clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}:
                active_pll_consumers.add(p)
    # Transitively propagate active consumption along chained PLL ref_clk edges
    pll_stack = list(active_pll_consumers)
    while pll_stack:
        pname = pll_stack.pop()
        psrc = clk_sources_map.get(pname)
        if psrc and psrc.ref_clk in clk_sources_map and clk_sources_map[psrc.ref_clk].src_type in {"PLL", "LOCAL_PLL"}:
            if psrc.ref_clk not in active_pll_consumers:
                active_pll_consumers.add(psrc.ref_clk)
                pll_stack.append(psrc.ref_clk)
    for s in spec.clk_sources:
        if (
            s.src_type in {"PLL", "LOCAL_PLL"}
            and s.ref_clk
            and s.ref_clk in cur_freq
            and s.name in active_pll_consumers
            and cur_freq.get(s.name, 0.0) > 0.0
        ):
            if cur_freq.get(s.ref_clk, 0.0) <= 0.0 or s.ref_clk in gated_off:
                errors.append(
                    f"{mod} Mode '{mode.name}': active {s.src_type} '{s.name}' depends on ref_clk "
                    f"'{s.ref_clk}' which is gated OFF in this mode"
                )

    return ResolvedMode(
        mode=mode,
        pll_overrides=pll_overrides,
        mux_locks=mux_locks,
        div_overrides=div_overrides,
        gated_off=gated_off,
        clk_freqs=cur_freq,
        channel_rows=channel_rows,
        inherited=inherited,
    )


def _resolve_modes(
    spec: CrgSpec,
    clk_topo: list[str],
    clk_sources_map: dict[str, ClkSource],
    clk_nodes_map: dict[str, ClkNode],
    errors: list[str],
) -> list[ResolvedMode]:
    """Solve every OperatingMode (`[MODES]` + `Mode: <NAME>` columns) in topological order."""
    if not spec.modes:
        return []
    return [
        solve_single_mode(
            spec,
            mode,
            clk_topo,
            clk_sources_map,
            clk_nodes_map,
            errors,
            external_src_freqs=None,
            inherited=False,
        )
        for mode in spec.modes
    ]


def analyze_crg(spec: CrgSpec) -> AnalyzedCrg:
    errors: list[str] = []
    if int(spec.config.apb_base_addr.replace("_", ""), 0) % (1 << spec.config.apb_addr_width):
        errors.append(f"{spec.config.crg_id}: APB base must be naturally aligned to its address window")
    warnings: list[str] = []
    mod = spec.config.module_name

    max_div_limit = (1 << 31) - 1
    for m in spec.modes:
        if m.voltage_mv < 0:
            errors.append(f"{mod}: Mode '{m.name}' voltage_mv ({m.voltage_mv}) must be non-negative (>= 0)")
    for n in spec.clk_nodes:
        if n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"}:
            if n.div_min < 1 or n.div_default < 1 or n.div_max > max_div_limit or n.div_default > max_div_limit:
                errors.append(
                    f"{mod}: divider '{n.name}' ratio bounds [{n.div_min}, {n.div_max}] (default {n.div_default}) "
                    f"must lie within [1, {max_div_limit}]"
                )

    # 1. Duplicate checks
    clk_sources_map: dict[str, ClkSource] = {}
    for s in spec.clk_sources:
        if s.name in clk_sources_map:
            errors.append(f"{mod}: Duplicate clock source '{s.name}' (row {s.excel_row})")
        clk_sources_map[s.name] = s

    clk_nodes_map: dict[str, ClkNode] = {}
    for n in spec.clk_nodes:
        if n.name in clk_sources_map:
            errors.append(f"{mod}: Clock node '{n.name}' (row {n.excel_row}) conflicts with clock source")
        if n.name in clk_nodes_map:
            errors.append(f"{mod}: Duplicate clock node '{n.name}' (row {n.excel_row})")
        clk_nodes_map[n.name] = n

    rst_sources_map: dict[str, RstSource] = {}
    for s in spec.rst_sources:
        if s.name in rst_sources_map:
            errors.append(f"{mod}: Duplicate reset source '{s.name}' (row {s.excel_row})")
        rst_sources_map[s.name] = s

    rst_nodes_map: dict[str, RstNode] = {}
    for n in spec.rst_nodes:
        if n.name in rst_sources_map:
            errors.append(f"{mod}: Reset node '{n.name}' (row {n.excel_row}) conflicts with reset source")
        if n.name in rst_nodes_map:
            errors.append(f"{mod}: Duplicate reset node '{n.name}' (row {n.excel_row})")
        rst_nodes_map[n.name] = n

    overlap = (set(clk_sources_map) | set(clk_nodes_map)) & (set(rst_sources_map) | set(rst_nodes_map))
    if overlap:
        errors.append(f"{mod}: Signal names shared between clock and reset namespaces: {sorted(overlap)}")

    # 1b. Reserved auto-generated top-level port collision check (P1-15)
    cfg = spec.config
    reserved_ports = {
        cfg.dft_scan_mode, cfg.dft_atpg_mode, cfg.dft_atspeed_mode, cfg.dft_scan_en,
        cfg.dft_cg_en, cfg.dft_occ_bypass, cfg.dft_pll_bypass, cfg.dft_rst_bypass,
        cfg.dft_rst_n, "dft_occ_si", "dft_occ_so",
    }
    if cfg.csr_cpuif == "axi4-lite-flat":
        reserved_ports |= {
            "s_axil_awready", "s_axil_awvalid", "s_axil_awaddr", "s_axil_awprot",
            "s_axil_wready", "s_axil_wvalid", "s_axil_wdata", "s_axil_wstrb",
            "s_axil_bready", "s_axil_bvalid", "s_axil_bresp",
            "s_axil_arready", "s_axil_arvalid", "s_axil_araddr", "s_axil_arprot",
            "s_axil_rready", "s_axil_rvalid", "s_axil_rdata", "s_axil_rresp",
        }
    else:
        reserved_ports |= {
            "s_apb_psel", "s_apb_penable", "s_apb_pwrite", "s_apb_paddr",
            "s_apb_pwdata", "s_apb_pready", "s_apb_prdata", "s_apb_pslverr",
        }
        if cfg.csr_cpuif == "apb4-flat":
            reserved_ports |= {"s_apb_pprot", "s_apb_pstrb"}
    if cfg.enable_clk_obs:
        reserved_ports.add("clk_obs_out")
    if cfg.rst_mask_mode == "DEBUG_GATED" and any(s.src_type in {"WDT", "DBG"} for s in spec.rst_sources):
        reserved_ports.add("lcs_debug_en")
    for s in spec.clk_sources:
        if s.has_lock:
            reserved_ports.add(f"{s.name}_lock")
    for n in spec.clk_nodes:
        ch_n = n.channel_name or n.name
        if n.hw_cg:
            reserved_ports.add(f"hw_clk_req_{ch_n}")
        if n.hw_clk_ack:
            reserved_ports.add(f"hw_clk_ack_{ch_n}")
    if cfg.export_hw_status:
        for s in spec.clk_sources:
            if s.has_lock:
                reserved_ports.add(f"hw_pll_lock_{s.name}")
        for rn in spec.rst_nodes:
            if rn.rst_mode in {"CBC_ASYNC", "CBC_SYNC_CLKON"}:
                reserved_ports.add(f"hw_cbc_busy_{rn.name}")
        has_cause = any(rs.src_type in {"EXT", "WDT", "DBG", "SW_GLB"} for rs in spec.rst_sources)
        if has_cause:
            reserved_ports.add("hw_rst_cause_por")
            for rs in spec.rst_sources:
                if rs.src_type in {"EXT", "WDT", "DBG", "SW_GLB"}:
                    reserved_ports.add(f"hw_rst_cause_{rs.name}")
    user_sigs = (set(clk_sources_map) | set(clk_nodes_map) | set(rst_sources_map) | set(rst_nodes_map))
    internal_dft = {"crg_mbist_mode", "crg_test_cg_en", "crg_test_rst_bypass"}
    dft_conflicts = sorted((user_sigs | reserved_ports | {cfg.dft_scan_clk}) & internal_dft)
    if dft_conflicts:
        errors.append(f"{mod}: Signal name(s) collide with internal MBIST controls: {dft_conflicts}")
    port_collisions = sorted(user_sigs & reserved_ports)
    if port_collisions:
        errors.append(f"{mod}: Signal name(s) collide with auto-generated top-level ports: {port_collisions}")

    # 2. Topological sort
    clk_topo = _topo_sort(set(clk_sources_map), {n.name: n.parents for n in spec.clk_nodes}, f"{mod} Clock", errors)
    rst_topo = _topo_sort(set(rst_sources_map), {n.name: n.parents for n in spec.rst_nodes}, f"{mod} Reset", errors)

    # 2b. Single-CRG PLL / LOCAL_PLL ref_clk cycle check (mirrors soc_stitch._validate_signal_dag)
    all_clks_pre = set(clk_sources_map) | set(clk_nodes_map)
    pll_ref_nodes: dict[str, list[str]] = {n.name: list(n.parents) for n in spec.clk_nodes}
    pll_ref_roots: set[str] = set()
    for sname, s in clk_sources_map.items():
        if s.src_type in {"PLL", "LOCAL_PLL"} and s.ref_clk and s.ref_clk in all_clks_pre:
            pll_ref_nodes[sname] = [s.ref_clk]
        else:
            pll_ref_roots.add(sname)
    if len(pll_ref_nodes) > len(spec.clk_nodes):
        _topo_sort(pll_ref_roots, pll_ref_nodes, f"{mod} PLL ref_clk", errors)

    # 3. Validate global config & references
    all_clks = set(clk_sources_map) | set(clk_nodes_map)
    all_rsts = set(rst_sources_map) | set(rst_nodes_map)

    if spec.config.por_rst_name not in rst_sources_map:
        if spec.config.por_rst_name in rst_nodes_map:
            errors.append(
                f"{mod}: 1_Overview[CONFIG].por_rst_name '{spec.config.por_rst_name}' must be a root reset source "
                f"in [RST_SOURCES] (cannot be a derived reset node in 3_Reset_Tree)"
            )
        else:
            errors.append(f"{mod}: 1_Overview[CONFIG].por_rst_name '{spec.config.por_rst_name}' not found")
    elif not rst_sources_map[spec.config.por_rst_name].active_low:
        errors.append(
            f"{mod}: 1_Overview[CONFIG].por_rst_name '{spec.config.por_rst_name}' must be active-low "
            f"(active_low=Y in [RST_SOURCES])"
        )
    if spec.config.apb_clk_name not in all_clks:
        errors.append(f"{mod}: 1_Overview[CONFIG].apb_clk_name '{spec.config.apb_clk_name}' not found")
    if spec.config.apb_rst_name not in all_rsts:
        errors.append(f"{mod}: 1_Overview[CONFIG].apb_rst_name '{spec.config.apb_rst_name}' not found")
    elif spec.config.apb_rst_name in rst_nodes_map and not rst_nodes_map[spec.config.apb_rst_name].active_low:
        errors.append(
            f"{mod}: 1_Overview[CONFIG].apb_rst_name '{spec.config.apb_rst_name}' must be active-low (active_low=Y)"
        )

    for s in spec.clk_sources:
        if s.ref_clk and s.ref_clk not in all_clks:
            warnings.append(f"{mod}: {s.src_type} '{s.name}' ref_clk '{s.ref_clk}' not defined locally")

    for rn in spec.rst_nodes:
        if rn.sync_clk.upper() != "ASYNC" and rn.sync_clk not in all_clks:
            errors.append(f"{mod}: 3_Reset_Tree row {rn.excel_row} ({rn.name}): unknown sync_clk '{rn.sync_clk}'")

    for grp in spec.clock_groups:
        for clist in grp.groups:
            for c in clist:
                if c not in all_clks:
                    errors.append(f"{mod}: 1_Overview[CLOCK_GROUPS] row {grp.excel_row} ({grp.group_name}): unknown clock '{c}'")

    for cn in spec.clk_nodes:
        raw_hsrc = (cn.hw_req_src_clk or "").strip()
        if not raw_hsrc:
            continue
        if not cn.hw_cg:
            errors.append(f"{mod}: clock '{cn.name}' sets hw_req_src_clk='{raw_hsrc}' without hw_cg enabled")
            continue
        if raw_hsrc.upper() == "EXTERNAL":
            continue
        if "." in raw_hsrc:
            lhs, rhs = raw_hsrc.split(".", 1)
            if lhs not in {spec.config.crg_id, spec.config.module_name}:
                # Cross-CRG reference: validated in stitch_soc_crgs() or degraded in standalone SDC
                continue
            target_clk = rhs
        else:
            target_clk = raw_hsrc
        if target_clk not in all_clks:
            errors.append(f"{mod}: clock '{cn.name}' hw_req_src_clk '{raw_hsrc}' not found in local clock tree/sources")
        elif target_clk in clk_sources_map and clk_sources_map[target_clk].src_type == "SCAN":
            errors.append(f"{mod}: clock '{cn.name}' hw_req_src_clk '{raw_hsrc}' cannot target SCAN clock")
        elif target_clk in clk_nodes_map and clk_nodes_map[target_clk].cell_type == "CLKEN":
            errors.append(f"{mod}: clock '{cn.name}' hw_req_src_clk '{raw_hsrc}' cannot target CLKEN pulse node")

    if errors:
        raise SpecValidationError(errors)

    # 4. Validate 4-Mode Reset & 1:1 / 1:N CBC bindings
    cbc_bindings: list[CbcBinding] = []
    cbc_by_rst: dict[str, CbcBinding] = {}
    cbc_by_clk: dict[str, CbcBinding] = {}

    for rname in rst_topo:
        rn = rst_nodes_map[rname]
        if not rn.is_cbc:
            continue
        targets = rn.cbc_clks if rn.cbc_clks else ([] if rn.sync_clk.upper() == "ASYNC" else [rn.sync_clk])
        if not targets:
            errors.append(
                f"{mod}: Reset '{rname}' ({rn.rst_mode}) requires at least one ICG clock in cbc_clks (or sync_clk)"
            )
            continue

        bad_target = False
        parent_set: set[str] = set()
        resolved_targets: list[str] = []
        seen_in_rst: set[str] = set()
        for raw_cname in targets:
            cname = raw_cname
            # If channel ends with post-ICG OCC (MUX -> DIV -> ICG -> OCC), resolve cleanly to its ICG stage!
            if cname in clk_nodes_map and clk_nodes_map[cname].cell_type == "OCC":
                occ_p = clk_nodes_map[cname].parents[0]
                if occ_p in clk_nodes_map and clk_nodes_map[occ_p].cell_type == "ICG":
                    cname = occ_p
            if cname in seen_in_rst:
                errors.append(f"{mod}: Reset '{rname}' ({rn.rst_mode}) lists duplicate cbc_clk '{raw_cname}'")
                bad_target = True
                continue
            seen_in_rst.add(cname)
            if cname not in clk_nodes_map or clk_nodes_map[cname].cell_type != "ICG":
                errors.append(
                    f"{mod}: Reset '{rname}' ({rn.rst_mode}) cbc_clk '{raw_cname}' MUST be an ICG node "
                    "(CBC gates the ICG using its ungated parent clock)"
                )
                bad_target = True
                continue
            if cname in cbc_by_clk:
                other = cbc_by_clk[cname].rst_node
                errors.append(f"{mod}: Both resets '{other}' and '{rname}' bind CBC to the same ICG '{cname}'")
                bad_target = True
                continue
            parent_set.add(clk_nodes_map[cname].parents[0])
            resolved_targets.append(cname)

        if bad_target:
            continue
        if len(parent_set) > 1:
            errors.append(
                f"{mod}: Reset '{rname}' ({rn.rst_mode}) cbc_clks {resolved_targets} have different parent clocks "
                f"{sorted(parent_set)}; all ICGs in one CBC must share the same ungated parent clock"
            )
            continue

        parent_clk = next(iter(parent_set))
        if parent_clk in clk_nodes_map and clk_nodes_map[parent_clk].cell_type == "ICG":
            warnings.append(
                f"{mod}: CBC on '{rname}'/{resolved_targets} uses parent '{parent_clk}' which is also an ICG"
            )

        en_wires: list[str] = []
        sw_wires: list[str] = []
        hw_wires: list[str] = []
        for cname in resolved_targets:
            icg_n = clk_nodes_map[cname]
            if icg_n.hw_clk_ack:
                errors.append(
                    f"{spec.config.module_name}: CBC-bound clock '{cname}' (reset '{rname}') cannot use "
                    f"hw_clk_ack=Y; use CLK_EN_STATUS or CBC_STATUS instead"
                )
            en_wires.append(f"cbc_en_{cname}")
            sw_wires.append(f"reg_en_{cname}" if icg_n.sw_ctrl else f"1'b{icg_n.default_en}")
            hw_wires.append(f"hw_clk_req_{_pub_clk_name(icg_n)}" if icg_n.hw_cg else "1'b0")

        cb = CbcBinding(
            rst_node=rname,
            gated_clks=list(resolved_targets),
            parent_clk=parent_clk,
            rst_mode=rn.rst_mode,
            sync_rst_ip=(rn.rst_mode == "CBC_SYNC_CLKON"),
            pre_cycles=spec.config.cbc_pre_cycles,
            hold_cycles=spec.config.cbc_hold_cycles,
            post_cycles=spec.config.cbc_post_cycles,
            clk_en_wires=en_wires,
            sw_clk_en_wires=sw_wires,
            hw_clk_req_wires=hw_wires,
            busy_wire=f"cbc_busy_{rname}",
        )
        cbc_bindings.append(cb)
        cbc_by_rst[rname] = cb
        for cname in resolved_targets:
            cbc_by_clk[cname] = cb

    # 4b. Validate Phase-Aligned Synchronous Divider Groups (`sync_group`)
    sync_grp_members: dict[str, list[ClkNode]] = defaultdict(list)
    for name in clk_topo:
        n = clk_nodes_map[name]
        if n.cell_type == "SYNC_DIV" and n.sync_group:
            sync_grp_members[n.sync_group].append(n)

    sync_div_groups: list[SyncDivGroupBinding] = []
    sync_div_by_clk: dict[str, tuple[SyncDivGroupBinding, int]] = {}
    for gname, members in sync_grp_members.items():
        parents_set = {m.parents[0] for m in members}
        modes_set = {m.sync_div_mode for m in members}
        if len(parents_set) > 1:
            errors.append(
                f"{mod}: Phase-aligned sync_group '{gname}' members {[m.name for m in members]} have different "
                f"parent clocks {sorted(parents_set)}; all members in a sync_group MUST share one root clock!"
            )
            continue
        if len(modes_set) > 1:
            errors.append(
                f"{mod}: Phase-aligned sync_group '{gname}' mixes modes {sorted(modes_set)}; "
                "all members must use the same mode (SYNC_ICG or SYNC_50DUTY)"
            )
            continue
        if len(members) < 2 and not gname.startswith("icgdiv_"):
            warnings.append(
                f"{mod}: sync_group '{gname}' has only 1 member ({members[0].name}); typically >=2 sibling clocks"
            )
        grp_div_w = max(m.div_width for m in members)
        has_dyn = any(m.sw_ctrl for m in members)
        grp_bind = SyncDivGroupBinding(
            group_name=gname,
            mode=next(iter(modes_set)),
            parent_clk=next(iter(parents_set)),
            members=list(members),
            div_width=grp_div_w,
            has_dynamic=has_dyn,
            upd_tgl_wire=f"sync_div_upd_tgl_{gname}",
            ack_tgl_wire=f"sync_div_ack_tgl_{gname}",
            busy_wire=f"sync_div_busy_{gname}",
        )
        sync_div_groups.append(grp_bind)
        for idx, m in enumerate(members):
            sync_div_by_clk[m.name] = (grp_bind, idx)

    # 5. Build adjacency & propagate frequencies / SDC lineages
    clk_children: dict[str, list[str]] = defaultdict(list)
    for name in clk_topo:
        for p in clk_nodes_map[name].parents:
            clk_children[p].append(name)

    rst_children: dict[str, list[str]] = defaultdict(list)
    for name in rst_topo:
        for p in rst_nodes_map[name].parents:
            rst_children[p].append(name)

    clk_freq_max: dict[str, float] = {}
    clk_freq_min: dict[str, float] = {}
    clk_root_sources: dict[str, list[str]] = {}
    clk_async_groups: dict[str, list[str]] = {}
    clk_anchor_pin: dict[str, str] = {}
    clk_anchor_inst: dict[str, str] = {}
    used_anchor_insts: set[str] = set()

    locked_plls = [s for s in spec.clk_sources if s.has_lock]

    for s in spec.clk_sources:
        clk_freq_max[s.name] = s.freq_mhz_max
        clk_freq_min[s.name] = s.freq_mhz_max
        clk_root_sources[s.name] = [s.name]
        clk_async_groups[s.name] = [s.async_group]
        clk_anchor_pin[s.name] = s.name

    for name in clk_topo:
        node = clk_nodes_map[name]
        anchor_inst: str | None = None
        if _needs_clk_anchor(node, sync_div_by_clk, spec.config.auto_clk_anchor, spec.config.default_mux_policy):
            pub_a = (
                node.name
                if (node.cell_type in {"MUX", "GF_MUX"} and node.name != _pub_clk_name(node))
                else _pub_clk_name(node)
            )
            cand = f"u_clk_tree/u_anchor_{pub_a}"
            if cand in used_anchor_insts:
                cand = f"u_clk_tree/u_anchor_{node.name}"
            used_anchor_insts.add(cand)
            anchor_inst = cand
            clk_anchor_inst[name] = cand
        clk_anchor_pin[name] = _anchor_pin_for_clk(node, anchor_inst)

        p_max = [clk_freq_max[p] for p in node.parents]
        p_min = [clk_freq_min[p] for p in node.parents]

        roots_ordered: list[str] = []
        grps_ordered: list[str] = []
        eff_parents_dom = list(node.parents)
        if node.cell_type in {"MUX", "GF_MUX"} and len(node.parents) > 1:
            mpol = (node.sta_mux_policy or spec.config.default_mux_policy or "EXPAND").strip()
            mpol_u = mpol.upper()
            if mpol_u == "LOCK_FIRST":
                eff_parents_dom = [node.parents[0]]
            elif mpol_u == "LOCK_MAX":
                eff_parents_dom = [max(node.parents, key=lambda p: (clk_freq_max.get(p, 0.0), p in clk_sources_map and clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}))]
            elif mpol_u.startswith("LOCK:"):
                t = mpol.split(":", 1)[1].strip()
                if t in node.parents:
                    eff_parents_dom = [t]
            elif mpol_u != "EXPAND":
                raw_m = mpol.split(":", 1)[1].strip() if mpol_u.startswith("EXPAND:") else mpol
                chosen_m = [p.strip() for p in raw_m.split(",") if p.strip() in node.parents]
                if chosen_m:
                    eff_parents_dom = chosen_m
            if node.async_group and len(eff_parents_dom) == 1:
                errors.append(f"{name}: async_group requires a clock-generating EXPAND MUX, got {mpol}")
        for p in eff_parents_dom:
            for r in clk_root_sources[p]:
                if r not in roots_ordered:
                    roots_ordered.append(r)
            for g in clk_async_groups[p]:
                if g not in grps_ordered:
                    grps_ordered.append(g)

        clk_root_sources[name] = roots_ordered
        # Respect explicit node-level async_group override (propagates cleanly to downstream children!)
        clk_async_groups[name] = [node.async_group] if node.async_group else grps_ordered

        if node.cell_type in {"DIV", "SYNC_DIV", "CLKEN"}:
            eff_min_div = node.div_min if node.sw_ctrl else node.div_default
            eff_max_div = node.div_max if node.sw_ctrl else node.div_default
            clk_freq_max[name] = max(p_max) / eff_min_div
            clk_freq_min[name] = min(p_min) / eff_max_div
        elif node.cell_type in {"MUX", "GF_MUX"}:
            clk_freq_max[name] = max(p_max)
            clk_freq_min[name] = min(p_min)
        else:
            clk_freq_max[name] = p_max[0]
            clk_freq_min[name] = p_min[0]

    # 6. Resolve Operating Modes & Voltage Corners (`[MODES]` + `Mode: <NAME>` columns in `2_Clock_Tree`)
    resolved_modes = _resolve_modes(
        spec, clk_topo, clk_sources_map, clk_nodes_map, errors
    )

    # 6b. Collect Silicon Bring-Up Clock Observation sources (non-SCAN sources + exported output clocks)
    clk_obs_sources: list[str] = []
    if spec.config.enable_clk_obs:
        for s in spec.clk_sources:
            if s.src_type != "SCAN" and s.name not in clk_obs_sources:
                clk_obs_sources.append(s.name)
        for name in clk_topo:
            n = clk_nodes_map[name]
            if n.export_port and n.cell_type != "CLKEN" and name not in clk_obs_sources:
                clk_obs_sources.append(name)

    # 6c. Collect non-POR, non-TOP_IN root reset sources for sticky cold-POR RST_CAUSE latch
    rst_cause_sources = [
        s for s in spec.rst_sources
        if s.src_type not in {"POR", "TOP_IN"} and s.name != spec.config.por_rst_name
    ]
    rst_mask_sources = (
        []
        if spec.config.rst_mask_mode == "DISABLED"
        else [s for s in spec.rst_sources if s.src_type in {"WDT", "DBG"}]
    )

    # 7. Additional Tapeout DRC checks (APB Boot Deadlock, OCC-Before-DIV, GF_MUX Safe Root, Dangling Nodes)
    # 7a. Internal APB clock & reset boot deadlock DRC (full ancestor walk!)
    def _rst_held_at_boot(rname: str) -> str | None:
        vis_rh: set[str] = set()
        stk_rh = [rname]
        while stk_rh:
            rcur = stk_rh.pop()
            if rcur in vis_rh or rcur not in rst_nodes_map:
                continue
            vis_rh.add(rcur)
            rn_cur = rst_nodes_map[rcur]
            if rn_cur.sw_ctrl and rn_cur.default_deassert == 0:
                return rcur
            stk_rh.extend(rn_cur.parents)
        return None

    apb_clk = spec.config.apb_clk_name
    if apb_clk in clk_nodes_map:
        if clk_nodes_map[apb_clk].cell_type == "CLKEN":
            errors.append(
                f"{mod}: APB clock '{apb_clk}' cannot be a CLKEN enable pulse (must be a real clock!)"
            )
        visited_apb: set[str] = set()
        stack_apb = [apb_clk]
        while stack_apb:
            cur = stack_apb.pop()
            if cur in visited_apb or cur not in clk_nodes_map:
                continue
            visited_apb.add(cur)
            cn = clk_nodes_map[cur]
            if cn.cell_type in {"ICG", "SYNC_DIV"} and cn.default_en == 0:
                errors.append(
                    f"{mod}: APB clock '{apb_clk}' depends on default-OFF clock gate '{cur}' "
                    "(CSR boot deadlock: APB clock must be default-ON / FIXED_ON or ungated!)"
                )
            elif cur in cbc_by_clk and (held_rst := _rst_held_at_boot(cbc_by_clk[cur].rst_node)):
                errors.append(
                    f"{mod}: APB clock '{apb_clk}' depends on CBC-gated clock '{cur}' bound to "
                    f"SW_HOLD reset '{held_rst}' (CSR boot deadlock: CBC holds clock OFF at reset!)"
                )
            elif (cn.cell_type == "ICG" and cn.sw_ctrl) or (cn.cell_type == "SYNC_DIV" and cn.icg_sw_ctrl):
                warnings.append(
                    f"{mod}: APB clock '{apb_clk}' depends on software-gateable clock '{cur}'; "
                    "recommend FIXED_ON or ungated internal clock so firmware cannot lock out CSR access"
                )
            if cn.cell_type in {"MUX", "GF_MUX"} and cn.parents:
                stack_apb.append(cn.parents[0])
            else:
                stack_apb.extend(cn.parents)

    boot = apb_clk
    while boot in clk_nodes_map:
        boot = clk_nodes_map[boot].parents[0]
    if boot in clk_sources_map and clk_sources_map[boot].has_lock:
        warnings.append(f"{mod}: APB boot depends on PLL '{boot}' locking independently of CSR access")
    for channel in {n.channel_name for n in spec.clk_nodes if n.reg_offset is not None and n.cell_type in {"MUX", "GF_MUX"}}:
        if any(n.channel_name == channel and n.cell_type in {"DIV","SYNC_DIV","CLKEN"} and n.sw_ctrl for n in spec.clk_nodes):
            warnings.append(f"{mod}: {channel} reg_offset pins CLK_SEL only. CLK_DIV is allocated automatically.")

    apb_rst = spec.config.apb_rst_name
    if apb_rst in rst_nodes_map:
        vis_apb_r: set[str] = set()
        stk_apb_r = [apb_rst]
        while stk_apb_r:
            cur_r = stk_apb_r.pop()
            if cur_r in vis_apb_r or cur_r not in rst_nodes_map:
                continue
            vis_apb_r.add(cur_r)
            arn = rst_nodes_map[cur_r]
            if arn.sw_ctrl and arn.default_deassert == 0:
                errors.append(
                    f"{mod}: APB reset '{apb_rst}' depends on SW_HOLD reset '{cur_r}' "
                    "(held in reset at boot -> CSR deadlock!)"
                )
            elif arn.sw_ctrl:
                warnings.append(
                    f"{mod}: APB reset '{apb_rst}' depends on SW-controllable reset '{cur_r}'; "
                    "writing 0 can self-reset CSR registers (recommend sw_rst=NONE for APB reset chain)"
                )
            stk_apb_r.extend(arn.parents)

    # 7b. DFT OCC-before-Divider check (post-OCC dividers swallow 2-pulse At-Speed capture bursts!)
    for name in clk_topo:
        n = clk_nodes_map[name]
        if n.cell_type in {"DIV", "SYNC_DIV"}:
            vis_anc: set[str] = set()
            q_anc = list(n.parents)
            while q_anc:
                anc = q_anc.pop()
                if anc in vis_anc or anc not in clk_nodes_map:
                    continue
                vis_anc.add(anc)
                an = clk_nodes_map[anc]
                if an.cell_type == "OCC":
                    warnings.append(
                        f"{mod}: DFT OCC Warning: Divider '{name}' is downstream of OCC '{anc}'; "
                        "post-OCC dividers swallow 2-pulse At-Speed capture bursts — place OCC AFTER dividers!"
                    )
                    break
                q_anc.extend(an.parents)

    # 7b-2. Root-source mixed OCC + non-OCC branches At-Speed Shift check (filtered by DFT_ATSPEED_SEL)
    def _atspeed_sel_idx(parents: list[str]) -> int:
        best_i = 0
        best_score = (-1, -1.0)
        for i, p in enumerate(parents):
            is_pll = 1 if (p in clk_sources_map and clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}) else 0
            score = (is_pll, clk_freq_max.get(p, 0.0))
            if score > best_score:
                best_score = score
                best_i = i
        return best_i

    for s in spec.clk_sources:
        if s.src_type not in {"OSC", "PAD", "PLL", "LOCAL_PLL", "TOP_IN"} or s.name == spec.config.dft_scan_clk:
            continue
        vis_all: set[str] = {s.name}
        q_all: list[str] = [s.name]
        has_occ = False
        while q_all and not has_occ:
            cur = q_all.pop()
            for ch in clk_children.get(cur, ()):
                if ch in vis_all or ch not in clk_nodes_map:
                    continue
                cn = clk_nodes_map[ch]
                if cn.cell_type in {"MUX", "GF_MUX"} and cn.parents[_atspeed_sel_idx(cn.parents)] != cur:
                    continue
                if cn.cell_type == "OCC":
                    has_occ = True
                    break
                vis_all.add(ch)
                q_all.append(ch)
        if not has_occ:
            continue
        unprotected: set[str] = {s.name}
        q_unp: list[str] = [s.name]
        while q_unp:
            cur = q_unp.pop()
            for ch in clk_children.get(cur, ()):
                if ch in unprotected or ch not in clk_nodes_map:
                    continue
                cn = clk_nodes_map[ch]
                if cn.cell_type in {"MUX", "GF_MUX"} and cn.parents[_atspeed_sel_idx(cn.parents)] != cur:
                    continue
                if cn.cell_type == "OCC":
                    continue
                unprotected.add(ch)
                q_unp.append(ch)
        if spec.config.apb_clk_name in unprotected:
            warnings.append(
                f"{mod}: DFT At-Speed Shift Warning: apb_clk '{spec.config.apb_clk_name}' shares {s.src_type} '{s.name}' "
                "with downstream OCC branch(es); internal u_csr is protected by u_dft_apb_clk_mux, "
                "but any external logic on this clock branch will not receive dft_scan_clk under ATSPEED_SHIFT."
            )
        unp_exports = sorted(
            c for c in unprotected
            if c in clk_nodes_map and clk_nodes_map[c].export_port and clk_nodes_map[c].cell_type != "CLKEN"
        )
        if unp_exports:
            warnings.append(
                f"{mod}: DFT At-Speed Shift Warning: {s.src_type} '{s.name}' mixes OCC branch(es) with non-OCC exported clock(s) "
                f"[{', '.join(unp_exports)}] — add OCC to all branches or split to separate root sources."
            )

    for name in clk_topo:
        n = clk_nodes_map[name]
        if not n.export_port and not clk_children[name] and name != spec.config.apb_clk_name:
            used_by_rst = any(rn.sync_clk == name for rn in spec.rst_nodes)
            used_as_ref = any(s.ref_clk == name for s in spec.clk_sources)
            if not used_by_rst and not used_as_ref:
                warnings.append(f"{mod}: Clock node '{name}' has no fanout and export_port=N (dangling)")
        if n.cell_type == "MUX" and n.sw_ctrl:
            warnings.append(f"{mod}: Clock node '{name}' is non-glitch-free MUX with sw_ctrl=Y; prefer GF_MUX")
        if n.cell_type == "GF_MUX" and n.parents:
            # 7c. GF_MUX power-on default sel=0 branch (parents[0]) MUST be an always-on safe clock
            #     (if sel=0 clock is stopped/ungated-off at reset, the 2-FF glitch-free handoff deadlocks!)
            p0 = n.parents[0]
            vis_p0: set[str] = set()
            stk_p0 = [p0]
            while stk_p0:
                cur = stk_p0.pop()
                if cur in vis_p0:
                    continue
                vis_p0.add(cur)
                if cur in clk_nodes_map:
                    cn = clk_nodes_map[cur]
                    if cn.cell_type in {"ICG", "SYNC_DIV"} and cn.default_en == 0:
                        errors.append(
                            f"{mod}: GF_MUX '{name}' default sel=0 branch '{p0}' depends on default-OFF "
                            f"gate '{cur}' (glitch-free mux dead-clock lockup hazard at boot!)"
                        )
                    elif cur in cbc_by_clk and (held_rst := _rst_held_at_boot(cbc_by_clk[cur].rst_node)):
                        errors.append(
                            f"{mod}: GF_MUX '{name}' default sel=0 branch '{p0}' depends on CBC-gated "
                            f"clock '{cur}' bound to SW_HOLD reset '{held_rst}' "
                            "(glitch-free mux dead-clock lockup hazard at boot!)"
                        )
                    if cn.cell_type in {"MUX", "GF_MUX"} and cn.parents:
                        stk_p0.append(cn.parents[0])
                    else:
                        stk_p0.extend(cn.parents)
                elif cur in clk_sources_map and clk_sources_map[cur].has_lock:
                    warnings.append(
                        f"{mod}: GF_MUX '{name}' default sel=0 branch '{p0}' originates from locked PLL "
                        f"'{cur}'; recommend an always-on OSC/XTAL safe clock on sel=0"
                    )

    # 7d. Clock-Group DRC: alert when >=2 independent dynamic DIVs (non-SYNC_DIV) share the same async_group
    dyn_divs_by_grp: dict[str, list[str]] = defaultdict(list)
    for name in clk_topo:
        n = clk_nodes_map[name]
        if n.cell_type == "DIV" and n.sw_ctrl:
            grps = [n.async_group] if n.async_group else list(clk_async_groups.get(name, []))
            for g in grps:
                if name not in dyn_divs_by_grp[g]:
                    dyn_divs_by_grp[g].append(name)
    for g, dnodes in dyn_divs_by_grp.items():
        if len(dnodes) >= 2:
            pubs = ", ".join(_pub_clk_name(clk_nodes_map[d]) for d in dnodes)
            warnings.append(
                f"{mod}: Clock Group Note: independent dynamic dividers [{pubs}] share async_group '{g}'; "
                "confirm synchronous phase relationship or set per-channel 'async_group' in 2_Clock_Tree to isolate."
            )

    # 7e. CLKEN Misuse Guard + Divider Cascade Depth & SYNC_ICG Downstream Duty-Cycle DRCs
    div_depth: dict[str, int] = {}
    for name in clk_topo:
        n = clk_nodes_map[name]
        # CLKEN is an enable pulse, NEVER a clock source for downstream clock cells
        for p in n.parents:
            if p in clk_nodes_map and clk_nodes_map[p].cell_type == "CLKEN":
                errors.append(
                    f"{mod}: Clock node '{name}' uses CLKEN enable pulse '{p}' as parent clock; "
                    f"connect '{name}' to '{clk_nodes_map[p].parents[0]}' instead!"
                )
        p_depth = max((div_depth.get(p, 0) for p in n.parents), default=0)
        if n.cell_type in {"DIV", "SYNC_DIV"}:
            div_depth[name] = p_depth + 1
            if div_depth[name] >= 3:
                warnings.append(
                    f"{mod}: Clock Cascade Note: divider '{_pub_clk_name(n)}' has cascade depth "
                    f"{div_depth[name]} (>2); deep divider chains increase CTS insertion delay and OCV/CRPR penalty."
                )
            # Check if an FF/50%-duty divider sits downstream of a non-50%-duty SYNC_ICG divider
            if n.cell_type == "DIV" or (n.cell_type == "SYNC_DIV" and n.sync_div_mode == "SYNC_50DUTY"):
                vis_icg: set[str] = set()
                q_icg = list(n.parents)
                while q_icg:
                    anc = q_icg.pop()
                    if anc in vis_icg or anc not in clk_nodes_map:
                        continue
                    vis_icg.add(anc)
                    an = clk_nodes_map[anc]
                    if an.cell_type == "SYNC_DIV" and an.sync_div_mode == "SYNC_ICG":
                        warnings.append(
                            f"{mod}: Duty-Cycle Warning: '{_pub_clk_name(n)}' ({n.cell_type}) is cascaded "
                            f"downstream of non-50%-duty SYNC_ICG divider '{_pub_clk_name(an)}' (1/N pulse); "
                            "avoid driving FF/50%-duty dividers from SYNC_ICG!"
                        )
                        break
                    q_icg.extend(an.parents)
        else:
            div_depth[name] = p_depth

    for name in rst_topo:
        rn = rst_nodes_map[name]
        if rn.sync_clk in clk_nodes_map and clk_nodes_map[rn.sync_clk].cell_type == "CLKEN":
            errors.append(
                f"{mod}: Reset '{name}' uses CLKEN enable pulse '{rn.sync_clk}' as sync_clk; "
                f"use its parent clock '{clk_nodes_map[rn.sync_clk].parents[0]}' instead!"
            )
        if not rn.export_port and not rst_children[name] and name != spec.config.apb_rst_name:
            warnings.append(f"{mod}: Reset node '{name}' has no fanout and export_port=N (dangling)")

    # 8. Allocate PeakRDL CSR registers
    registers, node_reg_fields = _allocate_registers(
        spec,
        clk_topo,
        rst_topo,
        clk_nodes_map,
        rst_nodes_map,
        locked_plls,
        cbc_bindings,
        sync_div_groups,
        clk_obs_sources,
        rst_cause_sources,
        rst_mask_sources,
        errors,
    )

    if errors:
        raise SpecValidationError(errors)

    # Preserve the register ABI even when a source only records reset causes.
    reset_inputs = {parent for node in spec.rst_nodes for parent in node.parents}
    for reg in registers:
        for field in reg.fields:
            if field.kind == "RST_MASK" and field.target_node not in reset_inputs:
                field.description = "Reserved mask bit. Source only records reset causes."
                warnings.append(f"{mod}: {field.target_node} has no reset-tree fanout. Mask bit is reserved.")
    rst_mask_sources = [src for src in rst_mask_sources if src.name in reset_inputs]

    max_end = max((r.offset + r.byte_span - 1 for r in registers), default=0)
    if max_end >= (1 << spec.config.apb_addr_width):
        raise SpecValidationError(
            [f"{mod}: Allocated CSR space 0x{max_end:X} exceeds apb_addr_width={spec.config.apb_addr_width} bits"]
        )

    result = AnalyzedCrg(
        spec=spec,
        clk_sources_map=clk_sources_map,
        clk_nodes_map=clk_nodes_map,
        rst_sources_map=rst_sources_map,
        rst_nodes_map=rst_nodes_map,
        clk_topo_order=clk_topo,
        rst_topo_order=rst_topo,
        clk_children=dict(clk_children),
        rst_children=dict(rst_children),
        clk_freq_max=clk_freq_max,
        clk_freq_min=clk_freq_min,
        clk_root_sources=clk_root_sources,
        clk_async_groups=clk_async_groups,
        clk_anchor_pin=clk_anchor_pin,
        clk_anchor_inst=clk_anchor_inst,
        locked_plls=locked_plls,
        cbc_bindings=cbc_bindings,
        cbc_by_rst=cbc_by_rst,
        cbc_by_clk=cbc_by_clk,
        resolved_modes=resolved_modes,
        sync_div_groups=sync_div_groups,
        sync_div_by_clk=sync_div_by_clk,
        clk_obs_sources=clk_obs_sources,
        rst_cause_sources=rst_cause_sources,
        rst_mask_sources=rst_mask_sources,
        registers=registers,
        node_reg_fields=node_reg_fields,
        warnings=warnings,
    )

    check_warm_mux_branches({spec.config.crg_id: result})
    return result


def check_warm_mux_branches(crgs: dict[str, AnalyzedCrg], *, clocks=None, resets=None, partial=False):
    """Every warm shutoff in the upstream cone must be held by this exact consumer."""
    from .gen_rtl import _warm_gf_mux_hold_map

    warm = {cid: c.spec.config.apb_rst_name != c.spec.config.por_rst_name for cid, c in crgs.items()}
    cold = {cid: {f.signal_name for r in c.registers if r.cold_reset for f in r.fields}
            for cid, c in crgs.items()}
    apb_rst_ancestors: dict[str, set[str]] = {}
    for cid, c in crgs.items():
        anc: set[str] = set()
        stk_a = [c.spec.config.apb_rst_name]
        while stk_a:
            cur_a = stk_a.pop()
            if cur_a in anc:
                continue
            anc.add(cur_a)
            rn_a = c.rst_nodes_map.get(cur_a)
            if rn_a is not None:
                stk_a.extend(rn_a.parents)
        apb_rst_ancestors[cid] = anc
    errors = []

    def cone(start, links, *, reset=False):
        stack = [(start, ())]
        seen = set()
        while stack:
            key, path = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            cid, name = key
            block = crgs[cid]
            node = (block.rst_nodes_map if reset else block.clk_nodes_map).get(name)
            path = path + (f"{cid}.{name}",)
            yield cid, name, node, path
            if node:
                stack.extend(((cid, parent), path) for parent in node.parents)
            elif links and key in links:
                if reset and name == block.spec.config.por_rst_name:
                    continue
                link = links[key]
                stack.append(((link.src_crg, link.src_signal), path))

    for dst, block in crgs.items():
        holds = _warm_gf_mux_hold_map(block, warm[dst])
        for mux in block.spec.clk_nodes:
            if mux.cell_type != "GF_MUX" or not mux.sw_ctrl or len(mux.parents) < 2:
                continue
            for k, parent in enumerate(mux.parents):
                held = {sig for sig, users in holds.items() if k and (mux.name, k) in users}

                def reject(path, reason):
                    prefix = "Cross-CRG " if clocks is not None else ""
                    errors.append(
                        f"{prefix}Warm-Reset GF_MUX Deadlock: {dst} GF_MUX '{mux.name}' branch {k} "
                        f"via {' -> '.join(path)}: {reason}. Tap upstream of the gate/CBC "
                        "or move the disabling control to cold POR."
                    )

                for cid, name, cn, path in cone((dst, parent), clocks):
                    if not cn:
                        continue
                    gate = f"reg_en_{name}"
                    controlled = ((cn.cell_type == "ICG" and cn.sw_ctrl)
                                  or (cn.cell_type == "SYNC_DIV" and cn.icg_sw_ctrl))
                    if (controlled and not cn.default_en and warm[cid] and gate not in cold[cid]
                            and not (cid == dst and gate in held)):
                        reject(path, "warm-reset SW_OFF gate")
                    cb = crgs[cid].cbc_by_clk.get(name)
                    if not cb:
                        continue
                    for rid, rst, rn, trail in cone((cid, cb.rst_node), resets, reset=True):
                        if rn:
                            sig = f"reg_sw_rst_n_{rst}"
                            protected = rid == cid == dst and rst == cb.rst_node and sig in held
                            if (rn.sw_ctrl and not rn.default_deassert and warm[rid]
                                    and sig not in cold[rid] and not protected):
                                reject(path + trail, "warm-reset SW_HOLD reset")
                            continue
                        cfg = crgs[rid].spec.config
                        src = crgs[rid].rst_sources_map.get(rst)
                        if not src or src.src_type == "POR" or rst == cfg.por_rst_name:
                            continue
                        external = (src.src_type == "TOP_IN" and
                                    ((resets is None and warm[rid] and rst in apb_rst_ancestors[rid])
                                     or (partial and (rid, rst) not in resets)))
                        if external or src.src_type in {"WDT", "DBG", "EXT", "SW_GLB"}:
                            reject(path + trail, f"non-POR {src.src_type} reset can stop CBC clock")
    if errors:
        raise SpecValidationError(errors)
