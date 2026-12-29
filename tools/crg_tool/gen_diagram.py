"""Non-Graphviz professional chip-architecture diagram generators.

Supports BOTH:
  - Single-CRG mode (Subsystem owner or Top owner standalone view)
  - Full-Chip Multi-CRG Stitched mode (Top owner unified view showing TOP + all
    Subsystems, Subsystem LOCAL_PLLs inside their own swimlanes, cross-CRG links,
    and CBC reset/clock protection badges).

Outputs:
  1. Interactive HTML+SVG Schematic Viewer (zero CDN, offline, pan/zoom/search/trace/SVG export)
  2. Standalone pure SVG (.svg)
  3. Native Editable Draw.io (.drawio) XML
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from html import escape as html_esc
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_esc

from .gen_sdc import _generate_full_soc_func_or_mode, _SdcLineage, _compute_sdc_lineages, _resolve_mux_sta_policy
from .graph import AnalyzedCrg, RegDef, RegField, ResolvedMode
from .soc_stitch import StitchedSoc

# 20 distinct muted mineral/executive colors for Clock Async Domains: (bg, border, fg, dot)
# Eliminates color collisions across large SoCs (up to 20 independent async domains).
DOMAIN_PALETTE: list[tuple[str, str, str, str]] = [
    ("#EFF6FF", "#93C5FD", "#1E40AF", "#2563EB"),  # 1. Steel Blue
    ("#ECFDF5", "#6EE7B7", "#065F46", "#059669"),  # 2. Forest Pine
    ("#F5F3FF", "#C4B5FD", "#5B21B6", "#7C3AED"),  # 3. Slate Violet
    ("#FFFBEB", "#FCD34D", "#92400E", "#D97706"),  # 4. Warm Ochre
    ("#FDF2F8", "#F9A8D4", "#9D174D", "#BE185D"),  # 5. Muted Rose
    ("#F0FDFA", "#5EEAD4", "#115E59", "#0D9488"),  # 6. Mineral Teal
    ("#FEF2F2", "#FCA5A5", "#991B1B", "#DC2626"),  # 7. Brick Rust
    ("#F1F5F9", "#94A3B8", "#334155", "#475569"),  # 8. Cool Charcoal
    ("#ECFEFF", "#67E8F9", "#155E75", "#0891B2"),  # 9. Deep Cyan
    ("#F7FEE7", "#BEF264", "#3F6212", "#65A30D"),  # 10. Olive Moss
    ("#FFF7ED", "#FDBA74", "#9A3412", "#EA580C"),  # 11. Terracotta
    ("#EEF2FF", "#A5B4FC", "#3730A3", "#4F46E5"),  # 12. Mineral Indigo
    ("#FAF5FF", "#D8B4FE", "#6B21A8", "#9333EA"),  # 13. Plum Mist
    ("#FFF1F2", "#FDA4AF", "#881337", "#E11D48"),  # 14. Deep Crimson
    ("#F0F9FF", "#7DD3FC", "#075985", "#0284C7"),  # 15. Glacier Blue
    ("#FEFCE8", "#FDE047", "#854D0E", "#CA8A04"),  # 16. Brass Gold
    ("#F4F4F5", "#A1A1AA", "#27272A", "#52525B"),  # 17. Graphite Zinc
    ("#ECFCCB", "#A3E635", "#365314", "#4D7C0F"),  # 18. Sage Fern
    ("#FCE7F3", "#F472B6", "#831843", "#DB2777"),  # 19. Berry Quartz
    ("#E0F2FE", "#38BDF8", "#0C4A6E", "#0369A1"),  # 20. Ocean Slate
]

SUBSYS_PALETTE: list[tuple[str, str, str]] = [
    ("#F8FAFC", "#CBD5E1", "#334155"),  # Cool Slate (SYS / TOP)
    ("#F4F7F6", "#B7CEC8", "#2F4F4F"),  # Muted Sage (AON)
    ("#F7F6F2", "#D6D0C4", "#57534E"),  # Warm Stone (BUS)
    ("#F6F5F8", "#CBC5D8", "#47415C"),  # Muted Plum-Gray (DDR)
    ("#F3F6FA", "#BFD0E4", "#2B4360"),  # Steel Blue-Gray (CPU)
    ("#F5F6F9", "#C5CCE0", "#394461"),  # Soft Indigo-Gray (NPU)
    ("#F3F8F8", "#BBD3D3", "#2D5252"),  # Soft Mineral Teal (PERI)
    ("#F4F7FA", "#C2D3E2", "#334E68"),  # Ice Slate (DISP)
    ("#F7F7F5", "#D4D4CE", "#52524E"),  # Neutral Gray (OTHER)
]

CELL_STYLES: dict[str, tuple[str, str, str, str]] = {
    "OSC": ("#1E293B", "#334155", "#94A3B8", "OSC"),
    "PLL": ("#1E293B", "#475569", "#93C5FD", "PLL"),
    "LOCAL_PLL": ("#273142", "#4B5C78", "#A5B4FC", "L-PLL"),
    "TOP_IN": ("#1E3333", "#3B6262", "#7DD3C8", "TOP-IN"),
    "PAD": ("#263340", "#4A6075", "#94B8D7", "PAD"),
    "SCAN": ("#2D3448", "#4F5A78", "#A5B4FC", "DFT"),
    "GF_MUX": ("#FFFFFF", "#475569", "#334155", "GF-MUX"),
    "MUX": ("#FFFFFF", "#64748B", "#475569", "MUX"),
    "OCC": ("#F8FAFC", "#7C3F58", "#7C3F58", "OCC"),
    "DIV": ("#FFFFFF", "#3B5B78", "#2B4C6B", "DIV"),
    "SYNC_DIV": ("#F2F8FA", "#2D6A7B", "#1F5666", "SYNC÷"),
    "CLKEN": ("#F5F3FF", "#4F46E5", "#4338CA", "CLKEN"),
    "ICG": ("#FFFFFF", "#2F6F5E", "#245B4D", "ICG"),
    "BUF": ("#FFFFFF", "#64748B", "#475569", "BUF"),
    "INV": ("#FFFFFF", "#64748B", "#475569", "INV"),
    "CLK_OBS": ("#F8FAFC", "#475569", "#334155", "OBS"),
    # Reset types
    "POR": ("#3B2226", "#7F3943", "#E5A0A9", "POR"),
    "WDT": ("#3D2B1F", "#8A5A36", "#E6BA95", "WDT"),
    "SW_GLB": ("#2F2940", "#625582", "#C4B5FD", "SW-GLB"),
    "EXT": ("#1E293B", "#475569", "#94A3B8", "EXT"),
    "DBG": ("#223047", "#48638C", "#93C5FD", "DBG"),
    "RST_TOP_IN": ("#1E3333", "#3B6262", "#7DD3C8", "TOP-IN"),
    "RST_SYNC": ("#FFFFFF", "#8C3B4A", "#7A2E3D", "SYNC"),
    "RST_CBC": ("#FAFAFC", "#5B4B7A", "#4C3D69", "CBC-A"),
    "RST_CBC_SYNC": ("#F8F7FA", "#6B4E71", "#583E5E", "CBC-S"),
    "RST_ASYNC": ("#FFFFFF", "#8C6239", "#734F2C", "PASS"),
    "RST_CAUSE": ("#F8FAFC", "#475569", "#334155", "CAUSE"),
}


@dataclass
class LayoutNode:
    id: str
    title: str
    subtitle: str
    badge: str
    kind: str
    subsystem: str
    layer: int
    x: float
    y: float
    w: float
    h: float
    is_dark: bool
    export_port: bool
    sw_ctrl: bool
    has_cbc: bool
    meta: dict[str, Any]
    extra_pill: str = ""
    clk_gen_pill: str = ""
    clk_gen_names: str = ""
    domain_label: str = ""
    domain_key: str = ""
    domain_list: list[str] = field(default_factory=list)
    sync_group_key: str = ""
    sync_group_label: str = ""
    csr_badge: str = ""
    csr_overlay: str = ""
    dvfs_badge: str = ""
    is_mode_off: bool = False


@dataclass
class LayoutEdge:
    src: str
    dst: str
    style: str = "normal"  # "normal" | "ref_clk" | "cross_crg"
    domain_key: str = ""
    color: str = ""
    pruned: bool = False
    async_split: bool = False


@dataclass
class SwimlaneBox:
    subsystem: str
    x: float
    y: float
    w: float
    h: float
    fill: str
    border: str
    text_color: str


@dataclass
class SyncGroupBox:
    key: str
    label: str
    x: float
    y: float
    w: float
    h: float


@dataclass
class LayoutGraph:
    title: str
    kind: str  # "clock" | "reset"
    nodes: dict[str, LayoutNode]
    edges: list[LayoutEdge]
    lanes: list[SwimlaneBox]
    width: float
    height: float
    summary_panel: dict[str, Any] | None = None
    sync_boxes: list[SyncGroupBox] = field(default_factory=list)
    dvfs_modes: list[dict[str, Any]] = field(default_factory=list)
    active_mode_banner: str = ""
    csr_map: dict[str, Any] = field(default_factory=dict)


def _build_layout(
    title: str,
    kind: str,
    root_sources: list[dict[str, Any]],
    body_nodes: list[dict[str, Any]],
    topo_order: list[str],
    edge_styles: dict[tuple[str, str], str] | None = None,
    summary_panel: dict[str, Any] | None = None,
    pruned_edges: set[tuple[str, str]] | None = None,
    dvfs_modes: list[dict[str, Any]] | None = None,
    active_mode_banner: str = "",
) -> LayoutGraph:
    """Compute Subsystem-Swimlane + Layered Topological coordinates.

    `root_sources` sit in the left SOURCES lane (col 0).
    `body_nodes` (which can include Subsystem LOCAL_PLLs!) sit inside their own
    Subsystem swimlanes in topological columns >= 1.
    """
    NODE_W = 312.0 if kind == "clock" else 244.0
    NODE_H = 90.0 if kind == "clock" else 64.0
    MIN_COL_GAP = 160.0
    MAX_COL_GAP = 320.0
    TRACK_PITCH = 26.0
    ROW_GAP = 34.0
    LANE_PAD_X = 28.0
    LANE_PAD_TOP = 48.0
    LANE_PAD_BOT = 28.0
    LANE_GAP_Y = 74.0
    MARGIN_X = 44.0
    has_dvfs_row = bool(dvfs_modes or active_mode_banner)
    MARGIN_Y = (128.0 if has_dvfs_row else 104.0) if summary_panel is not None else 74.0

    edge_styles = edge_styles or {}
    pruned_set = pruned_edges or set()

    layer_of: dict[str, int] = {}
    for s in root_sources:
        layer_of[s["id"]] = 0

    node_dict = {n["id"]: n for n in body_nodes}
    edges: list[LayoutEdge] = []
    for nid in topo_order:
        n = node_dict[nid]
        parents = n["parents"]
        if parents:
            max_p = max((layer_of.get(p, 0) for p in parents), default=0)
            layer_of[nid] = max_p + 1
        else:
            layer_of[nid] = 1
        for p in parents:
            if p in layer_of:
                edges.append(LayoutEdge(src=p, dst=nid, style=edge_styles.get((p, nid), "normal")))

    max_layer = max(1, max(layer_of.values(), default=1))

    # Dynamic per-column channel width with generous 26px track pitch!
    out_srcs_per_gap: dict[int, set[str]] = defaultdict(set)
    skip_drops_per_gap: dict[int, int] = defaultdict(int)
    for e in edges:
        l1 = layer_of[e.src]
        l2 = layer_of[e.dst]
        out_srcs_per_gap[l1].add(e.src)
        if l2 > l1 + 1:
            skip_drops_per_gap[l2 - 1] += 1

    col_gaps: dict[int, float] = {}
    for c in range(max_layer):
        n_tracks = len(out_srcs_per_gap[c]) + skip_drops_per_gap[c]
        col_gaps[c] = min(MAX_COL_GAP, max(MIN_COL_GAP, 72.0 + n_tracks * TRACK_PITCH))

    subsys_order: list[str] = []
    subsys_nodes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for nid in topo_order:
        n = node_dict[nid]
        sub = n["subsystem"]
        if sub not in subsys_nodes:
            subsys_order.append(sub)
        subsys_nodes[sub].append(n)

    priority = {"TOP": 0, "SYS": 1, "AON": 2, "BUS": 3, "DDR": 4, "CPU": 5, "NPU": 6, "PERI": 7, "DISP": 8}
    subsys_order.sort(key=lambda s: (priority.get(s.split(":")[0], 50), s))

    col_x: dict[int, float] = {0: MARGIN_X + LANE_PAD_X}
    for c in range(1, max_layer + 1):
        extra = 32.0 if c == 1 else 0.0
        col_x[c] = col_x[c - 1] + NODE_W + col_gaps[c - 1] + extra

    layout_nodes: dict[str, LayoutNode] = {}
    lanes: list[SwimlaneBox] = []

    curr_y = MARGIN_Y
    lane_x = col_x[1] - LANE_PAD_X
    lane_w = (col_x[max_layer] + NODE_W + LANE_PAD_X + 16.0) - lane_x

    for s_idx, sub in enumerate(subsys_order):
        s_nodes = subsys_nodes[sub]
        by_col: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for n in s_nodes:
            by_col[layer_of[n["id"]]].append(n)

        # Parent-aligned Y placement within each swimlane -> straight horizontal chains!
        lane_top_y = curr_y + LANE_PAD_TOP
        placed_in_lane: dict[str, float] = {}
        max_bot_y = lane_top_y + NODE_H

        for col in sorted(by_col.keys()):
            col_list = by_col[col]

            def _desired_y(item: dict[str, Any]) -> tuple[int, float, str]:
                same_lane_pys = [placed_in_lane[p] for p in item["parents"] if p in placed_in_lane]
                if same_lane_pys:
                    return (0, sum(same_lane_pys) / len(same_lane_pys), item["id"])
                other_pys = [layout_nodes[p].y for p in item["parents"] if p in layout_nodes]
                if other_pys:
                    return (1, sum(other_pys) / len(other_pys), item["id"])
                return (2, 0.0, item["id"])

            col_list.sort(key=_desired_y)

            prev_y = lane_top_y - (NODE_H + ROW_GAP)
            for item in col_list:
                same_lane_pys = [placed_in_lane[p] for p in item["parents"] if p in placed_in_lane]
                target_y = (sum(same_lane_pys) / len(same_lane_pys)) if same_lane_pys else lane_top_y
                ny = max(target_y, prev_y + NODE_H + ROW_GAP, lane_top_y)
                placed_in_lane[item["id"]] = ny
                prev_y = ny
                max_bot_y = max(max_bot_y, ny + NODE_H)
                layout_nodes[item["id"]] = LayoutNode(
                    id=item["id"],
                    title=item["title"],
                    subtitle=item["subtitle"],
                    badge=item["badge"],
                    kind=item["kind"],
                    subsystem=sub,
                    layer=col,
                    x=col_x[col],
                    y=ny,
                    w=NODE_W,
                    h=NODE_H,
                    is_dark=item.get("is_dark", False),
                    export_port=item.get("export_port", False),
                    sw_ctrl=item.get("sw_ctrl", False),
                    has_cbc=item.get("has_cbc", False),
                    meta=item["meta"],
                    extra_pill=item.get("extra_pill", ""),
                    clk_gen_pill=item.get("clk_gen_pill", ""),
                    clk_gen_names=item.get("clk_gen_names", ""),
                    domain_label=item.get("domain_label", ""),
                    domain_key=item.get("domain_key", ""),
                    domain_list=list(item.get("domain_list", [])),
                    sync_group_key=item.get("sync_group_key", ""),
                    sync_group_label=item.get("sync_group_label", ""),
                    csr_badge=item.get("csr_badge", ""),
                    csr_overlay=item.get("csr_overlay", ""),
                    dvfs_badge=item.get("dvfs_badge", ""),
                    is_mode_off=bool(item.get("is_mode_off", False)),
                )

        lane_h = (max_bot_y - curr_y) + LANE_PAD_BOT
        fill, border, text_color = SUBSYS_PALETTE[s_idx % len(SUBSYS_PALETTE)]

        lanes.append(
            SwimlaneBox(
                subsystem=sub,
                x=lane_x,
                y=curr_y,
                w=lane_w,
                h=lane_h,
                fill=fill,
                border=border,
                text_color=text_color,
            )
        )
        curr_y += lane_h + LANE_GAP_Y

    total_h = max(curr_y + MARGIN_Y, MARGIN_Y * 2 + len(root_sources) * (NODE_H + ROW_GAP) + 80.0)

    # Position root sources in Column 0 aligned right beside their children's Y (collision-free!)
    src_lane_x = MARGIN_X
    src_lane_w = NODE_W + 2 * LANE_PAD_X
    src_children_y: dict[str, float] = {}
    for s in root_sources:
        sid = s["id"]
        cys = [layout_nodes[e.dst].y for e in edges if e.src == sid and e.dst in layout_nodes]
        src_children_y[sid] = sum(cys) / len(cys) if cys else (MARGIN_Y + LANE_PAD_TOP)

    ordered_sources = sorted(root_sources, key=lambda s: (src_children_y[s["id"]], s["id"]))
    prev_sy = MARGIN_Y + LANE_PAD_TOP - (NODE_H + ROW_GAP)
    src_ys: list[float] = []
    for s in ordered_sources:
        sy = max(src_children_y[s["id"]], prev_sy + NODE_H + ROW_GAP, MARGIN_Y + LANE_PAD_TOP)
        src_ys.append(sy)
        prev_sy = sy
    if src_ys:
        total_h = max(total_h, src_ys[-1] + NODE_H + LANE_PAD_BOT + MARGIN_Y)

    lanes.insert(
        0,
        SwimlaneBox(
            subsystem="SOURCES",
            x=src_lane_x,
            y=MARGIN_Y,
            w=src_lane_w,
            h=total_h - 2 * MARGIN_Y,
            fill="#F1F5F9",
            border="#94A3B8",
            text_color="#0F172A",
        ),
    )

    for s, sy in zip(ordered_sources, src_ys):
        layout_nodes[s["id"]] = LayoutNode(
            id=s["id"],
            title=s["title"],
            subtitle=s["subtitle"],
            badge=s["badge"],
            kind=s["kind"],
            subsystem="SOURCES",
            layer=0,
            x=col_x[0],
            y=sy,
            w=NODE_W,
            h=NODE_H,
            is_dark=True,
            export_port=False,
            sw_ctrl=False,
            has_cbc=False,
            meta=s["meta"],
            extra_pill=s.get("extra_pill", ""),
            clk_gen_pill=s.get("clk_gen_pill", ""),
            clk_gen_names=s.get("clk_gen_names", ""),
            domain_label=s.get("domain_label", ""),
            domain_key=s.get("domain_key", ""),
            domain_list=list(s.get("domain_list", [])),
            csr_badge=s.get("csr_badge", ""),
            csr_overlay=s.get("csr_overlay", ""),
            dvfs_badge=s.get("dvfs_badge", ""),
            is_mode_off=bool(s.get("is_mode_off", False)),
        )

    total_w = lane_x + lane_w + MARGIN_X

    # Enrich clock edges with domain color, pruned-backup flag, and async-domain-split flag!
    dom_colors = (summary_panel or {}).get("domain_colors", {})
    if kind == "clock":
        for e in edges:
            n_src = layout_nodes.get(e.src)
            n_dst = layout_nodes.get(e.dst)
            if (e.src, e.dst) in pruned_set:
                e.pruned = True
                e.color = "#CBD5E1"
                e.domain_key = "__PRUNED__"
                continue
            if e.style == "ref_clk":
                e.color = "#7C3AED"
                e.domain_key = "__REF__"
                continue
            if n_src is not None:
                e.domain_key = n_src.domain_key
                _, _, _, dot_c = dom_colors.get(n_src.domain_key, ("#F1F5F9", "#94A3B8", "#334155", "#64748B"))
                e.color = dot_c
                if (
                    n_dst is not None
                    and n_dst.kind not in {"MUX", "GF_MUX"}
                    and n_src.domain_list
                    and n_dst.domain_list
                    and set(n_src.domain_list).isdisjoint(set(n_dst.domain_list))
                ):
                    e.async_split = True

    # Build Phase-Aligned SYNC_DIV enclosure boxes directly on the topology diagram!
    sync_boxes: list[SyncGroupBox] = []
    by_sg: dict[str, list[LayoutNode]] = defaultdict(list)
    for ln in layout_nodes.values():
        if ln.sync_group_key:
            by_sg[ln.sync_group_key].append(ln)
    for sg_key, members in by_sg.items():
        if len(members) < 2:
            continue
        min_x = min(m.x for m in members) - 12.0
        min_y = min(m.y for m in members) - 24.0
        max_x = max(m.x + m.w for m in members) + 12.0
        max_y = max(m.y + m.h for m in members) + 10.0
        sync_boxes.append(
            SyncGroupBox(
                key=sg_key,
                label=members[0].sync_group_label or sg_key,
                x=min_x,
                y=min_y,
                w=max_x - min_x,
                h=max_y - min_y,
            )
        )

    if summary_panel is not None:
        summary_panel["x"] = MARGIN_X
        summary_panel["y"] = 14.0
        summary_panel["w"] = total_w - 2 * MARGIN_X
        summary_panel["h"] = 98.0 if has_dvfs_row else 74.0

    return LayoutGraph(
        title=title,
        kind=kind,
        nodes=layout_nodes,
        edges=edges,
        lanes=lanes,
        width=total_w,
        height=total_h,
        summary_panel=summary_panel,
        sync_boxes=sync_boxes,
        dvfs_modes=list(dvfs_modes or []),
        active_mode_banner=active_mode_banner,
    )


def _polyline_rounded_path(pts: list[tuple[float, float]], max_r: float = 8.0) -> str:
    """Convert an orthogonal waypoint list into a smooth rounded-corner SVG path."""
    # Remove duplicate/collinear consecutive points
    clean: list[tuple[float, float]] = []
    for pt in pts:
        if not clean or (abs(pt[0] - clean[-1][0]) > 0.5 or abs(pt[1] - clean[-1][1]) > 0.5):
            clean.append(pt)
    if len(clean) < 2:
        return ""
    if len(clean) == 2:
        return f"M {clean[0][0]:.1f} {clean[0][1]:.1f} L {clean[1][0]:.1f} {clean[1][1]:.1f}"

    cmds = [f"M {clean[0][0]:.1f} {clean[0][1]:.1f}"]
    for i in range(1, len(clean) - 1):
        p_prev, p_curr, p_next = clean[i - 1], clean[i], clean[i + 1]
        dx1, dy1 = p_curr[0] - p_prev[0], p_curr[1] - p_prev[1]
        dx2, dy2 = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
        len1 = (dx1 * dx1 + dy1 * dy1) ** 0.5
        len2 = (dx2 * dx2 + dy2 * dy2) ** 0.5
        r = min(max_r, len1 / 2.2, len2 / 2.2)
        if r < 1.2 or len1 < 1.0 or len2 < 1.0:
            cmds.append(f"L {p_curr[0]:.1f} {p_curr[1]:.1f}")
        else:
            bx = p_curr[0] - (dx1 / len1) * r
            by = p_curr[1] - (dy1 / len1) * r
            ax = p_curr[0] + (dx2 / len2) * r
            ay = p_curr[1] + (dy2 / len2) * r
            cmds.append(f"L {bx:.1f} {by:.1f}")
            cmds.append(f"Q {p_curr[0]:.1f} {p_curr[1]:.1f} {ax:.1f} {ay:.1f}")
    cmds.append(f"L {clean[-1][0]:.1f} {clean[-1][1]:.1f}")
    return " ".join(cmds)


def _route_all_edges(
    lg: LayoutGraph,
) -> list[tuple[LayoutEdge, list[tuple[float, float]], float]]:
    """Compute collision-free, evenly-spread orthogonal waypoints for every edge.

    Returns: [(edge, [(x, y), ...], entry_y_frac), ...]
    """
    in_edges_by_dst: dict[str, list[str]] = defaultdict(list)
    out_edges_by_src: dict[str, list[LayoutEdge]] = defaultdict(list)
    for e in lg.edges:
        in_edges_by_dst[e.dst].append(e.src)
        out_edges_by_src[e.src].append(e)

    # Sort multi-input parents by source Y so input pins never cross needlessly!
    for dst, srcs in in_edges_by_dst.items():
        srcs.sort(key=lambda sid: (lg.nodes[sid].y, sid))

    # Compute exact left/right bounds of each column gap
    col_left_x: dict[int, float] = {}
    col_right_x: dict[int, float] = {}
    for n in lg.nodes.values():
        col_left_x[n.layer] = n.x
        col_right_x[n.layer] = n.x + n.w

    # Determine which outgoing sources actually need a vertical track in their gap
    # (pure straight horizontal 1-to-1 edges need ZERO vertical track!)
    def _edge_entry_y(e: LayoutEdge) -> tuple[float, float]:
        n2 = lg.nodes[e.dst]
        parents_of_dst = in_edges_by_dst[e.dst]
        if len(parents_of_dst) > 1:
            p_idx = parents_of_dst.index(e.src)
            span = min(n2.h - 16.0, len(parents_of_dst) * 16.0)
            y2 = (n2.y + n2.h / 2.0) - span / 2.0 + (span * p_idx / (len(parents_of_dst) - 1))
            return y2, (y2 - n2.y) / n2.h
        return n2.y + n2.h / 2.0, 0.5

    vert_srcs_by_gap: dict[int, list[str]] = defaultdict(list)
    skip_edges_by_gap: dict[int, list[LayoutEdge]] = defaultdict(list)

    for src_id, elist in out_edges_by_src.items():
        n1 = lg.nodes[src_id]
        y1 = n1.y + n1.h / 2.0
        needs_vert = False
        for e in elist:
            n2 = lg.nodes[e.dst]
            y2, _ = _edge_entry_y(e)
            if n2.layer > n1.layer + 1:
                needs_vert = True
                skip_edges_by_gap[n2.layer - 1].append(e)
            elif abs(y2 - y1) >= 1.5:
                needs_vert = True
        if needs_vert:
            vert_srcs_by_gap[n1.layer].append(src_id)

    # Spread BOTH outgoing source trunks AND skip-layer entry drops EVENLY across the full gap!
    src_trunk_x: dict[str, float] = {}
    skip_entry_x: dict[tuple[str, str], float] = {}
    max_col = max(col_left_x.keys(), default=1)

    for c in range(max_col):
        if c not in col_right_x or (c + 1) not in col_left_x:
            continue
        gap_x0 = col_right_x[c] + 28.0
        gap_x1 = col_left_x[c + 1] - 28.0
        usable = max(40.0, gap_x1 - gap_x0)

        v_srcs = sorted(vert_srcs_by_gap.get(c, []), key=lambda sid: (lg.nodes[sid].y, sid))
        s_drops = sorted(skip_edges_by_gap.get(c, []), key=lambda e: (lg.nodes[e.dst].y, e.src))
        total_slots = len(v_srcs) + len(s_drops)
        if total_slots == 0:
            continue

        # Distribute slots evenly across [gap_x0, gap_x1]
        for idx, sid in enumerate(v_srcs):
            frac = (idx + 0.5) / total_slots
            src_trunk_x[sid] = gap_x0 + frac * usable
        for idx, se in enumerate(s_drops):
            slot_i = len(v_srcs) + idx
            frac = (slot_i + 0.5) / total_slots
            skip_entry_x[(se.src, se.dst)] = gap_x0 + frac * usable

    # Map each swimlane -> top horizontal corridor for skip-layer highways
    lane_by_subsys: dict[str, SwimlaneBox] = {ln.subsystem: ln for ln in lg.lanes}
    corridor_slot: dict[str, int] = defaultdict(int)
    legend_bot = (lg.summary_panel["y"] + lg.summary_panel["h"]) if lg.summary_panel is not None else 60.0
    min_bus_y = legend_bot + 6.0

    routed: list[tuple[LayoutEdge, list[tuple[float, float]], float]] = []

    for e in lg.edges:
        n1 = lg.nodes[e.src]
        n2 = lg.nodes[e.dst]
        x1 = n1.x + n1.w
        y1 = n1.y + n1.h / 2.0
        y2, entry_frac = _edge_entry_y(e)
        x2 = n2.x

        if n2.layer == n1.layer + 1:
            if abs(y2 - y1) < 1.5:
                pts = [(x1, y1), (x2 - 2.0, y2)]
            else:
                trunk_x = src_trunk_x.get(e.src, (x1 + x2) / 2.0)
                pts = [(x1, y1), (trunk_x, y1), (trunk_x, y2), (x2 - 2.0, y2)]
        else:
            trunk_x = src_trunk_x.get(e.src, x1 + 36.0)
            entry_x = skip_entry_x.get((e.src, e.dst), x2 - 36.0)
            dst_lane = lane_by_subsys.get(n2.subsystem)
            c_slot = corridor_slot[n2.subsystem]
            corridor_slot[n2.subsystem] += 1
            if dst_lane is not None:
                # Keep skip-layer bus corridors clear of the top legend bar (2- or 3-row DVFS legend).
                if dst_lane.y < legend_bot + 36.0:
                    bus_y = dst_lane.y + dst_lane.h + 10.0 + (c_slot % 4) * 10.0
                else:
                    bus_y = max(min_bus_y, dst_lane.y - 12.0 - (c_slot % 3) * 10.0)
            else:
                bus_y = max(min_bus_y, min(y1, y2) - 18.0 - (c_slot % 3) * 10.0)

            pts = [
                (x1, y1),
                (trunk_x, y1),
                (trunk_x, bus_y),
                (entry_x, bus_y),
                (entry_x, y2),
                (x2 - 2.0, y2),
            ]

        routed.append((e, pts, entry_frac))

    return routed


def _render_hardware_icon(node: LayoutNode) -> str:
    x0, y0 = node.x + 12, node.y + 18
    if node.kind in {"OSC", "PLL", "LOCAL_PLL", "PAD", "SCAN"}:
        stroke = "#C4B5FD" if node.kind == "LOCAL_PLL" else "#38BDF8"
        return (
            f'<path d="M {x0} {y0+15} L {x0} {y0+5} L {x0+7} {y0+5} L {x0+7} {y0+15} '
            f'L {x0+14} {y0+15} L {x0+14} {y0+5} L {x0+21} {y0+5}" '
            f'fill="none" stroke="{stroke}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    if node.kind in {"TOP_IN", "RST_TOP_IN"}:
        return (
            f'<polygon points="{x0},{y0+5} {x0+14},{y0+5} {x0+21},{y0+12} {x0+14},{y0+19} {x0},{y0+19}" '
            'fill="none" stroke="#5EEAD4" stroke-width="1.9" stroke-linejoin="round"/>'
        )
    if node.kind in {"GF_MUX", "MUX"}:
        return (
            f'<polygon points="{x0+2},{y0} {x0+18},{y0+5} {x0+18},{y0+19} {x0+2},{y0+24}" '
            'fill="#EEF2FF" stroke="#4F46E5" stroke-width="1.8" stroke-linejoin="round"/>'
        )
    if node.kind == "OCC":
        return (
            f'<rect x="{x0+1}" y="{y0+1}" width="20" height="22" rx="4" fill="#FCE7F3" stroke="#BE185D" stroke-width="1.8"/>'
            f'<text x="{x0+11}" y="{y0+15}" text-anchor="middle" font-size="8" font-weight="800" fill="#BE185D">OCC</text>'
        )
    if node.kind in {"DIV", "SYNC_DIV"}:
        fill = "#CFFAFE" if node.kind == "SYNC_DIV" else "#E0F2FE"
        stroke = "#0891B2" if node.kind == "SYNC_DIV" else "#0284C7"
        return (
            f'<circle cx="{x0+11}" cy="{y0+12}" r="11" fill="{fill}" stroke="{stroke}" stroke-width="1.8"/>'
            f'<text x="{x0+11}" y="{y0+16}" text-anchor="middle" font-size="11" font-weight="700" '
            f'fill="{stroke}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">÷</text>'
        )
    if node.kind == "CLKEN":
        return (
            f'<rect x="{x0+1}" y="{y0+1}" width="20" height="22" rx="4" fill="#EEF2FF" stroke="#4F46E5" stroke-width="1.8"/>'
            f'<path d="M {x0+4} {y0+16} L {x0+8} {y0+16} L {x0+8} {y0+7} L {x0+13} {y0+7} L {x0+13} {y0+16} L {x0+18} {y0+16}" '
            'fill="none" stroke="#4338CA" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    if node.kind == "ICG":
        return (
            f'<path d="M {x0+2} {y0+2} L {x0+11} {y0+2} A 10 10 0 0 1 {x0+11} {y0+22} L {x0+2} {y0+22} Z" '
            'fill="#D1FAE5" stroke="#059669" stroke-width="1.8" stroke-linejoin="round"/>'
        )
    if node.kind in {"RST_CBC", "RST_CBC_SYNC"}:
        col = "#7E22CE" if node.kind == "RST_CBC" else "#A21CAF"
        bg = "#F3E8FF" if node.kind == "RST_CBC" else "#FAE8FF"
        return (
            f'<rect x="{x0+1}" y="{y0+1}" width="20" height="22" rx="4" fill="{bg}" stroke="{col}" stroke-width="1.8"/>'
            f'<text x="{x0+11}" y="{y0+15}" text-anchor="middle" font-size="8.5" font-weight="800" fill="{col}">CBC</text>'
        )
    if node.kind in {"RST_SYNC", "RST_ASYNC"}:
        col = "#BE123C" if node.kind == "RST_SYNC" else "#B45309"
        bg = "#FFE4E6" if node.kind == "RST_SYNC" else "#FEF3C7"
        return (
            f'<rect x="{x0+1}" y="{y0+2}" width="19" height="20" rx="3" fill="{bg}" stroke="{col}" stroke-width="1.8"/>'
            f'<polyline points="{x0+1},{y0+15} {x0+6},{y0+18} {x0+1},{y0+21}" fill="none" stroke="{col}" stroke-width="1.5"/>'
            f'<text x="{x0+12}" y="{y0+14}" text-anchor="middle" font-size="9" font-weight="700" fill="{col}">R</text>'
        )
    if node.kind == "RST_CAUSE":
        return (
            f'<rect x="{x0+1}" y="{y0+2}" width="20" height="20" rx="3" fill="#E2E8F0" stroke="#334155" stroke-width="1.8"/>'
            f'<text x="{x0+11}" y="{y0+15}" text-anchor="middle" font-size="8" font-weight="800" fill="#334155">LOG</text>'
        )
    if node.kind in {"POR", "WDT", "SW_GLB", "EXT", "DBG"}:
        return (
            f'<circle cx="{x0+11}" cy="{y0+12}" r="9" fill="none" stroke="#F87171" stroke-width="2"/>'
            f'<line x1="{x0+11}" y1="{y0+6}" x2="{x0+11}" y2="{y0+14}" stroke="#F87171" stroke-width="2" stroke-linecap="round"/>'
        )
    return (
        f'<polygon points="{x0+3},{y0+2} {x0+20},{y0+12} {x0+3},{y0+22}" '
        'fill="#F1F5F9" stroke="#475569" stroke-width="1.8" stroke-linejoin="round"/>'
    )


def _render_svg(lg: LayoutGraph) -> str:
    dom_colors = (lg.summary_panel or {}).get("domain_colors", {})
    marker_defs: list[str] = [
        '  <marker id="arrowDefault" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">',
        '    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#94A3B8"/>',
        "  </marker>",
        '  <marker id="arrowCross" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">',
        '    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#0D9488"/>',
        "  </marker>",
        '  <marker id="arrowRef" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">',
        '    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#7C3AED"/>',
        "  </marker>",
        '  <marker id="arrowPruned" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto">',
        '    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#CBD5E1"/>',
        "  </marker>",
        '  <marker id="arrowUp" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">',
        '    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#F59E0B"/>',
        "  </marker>",
        '  <marker id="arrowDown" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">',
        '    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#2563EB"/>',
        "  </marker>",
    ]
    color_to_marker: dict[str, str] = {}
    for idx, (_, _, _, dot_c) in enumerate(dom_colors.values()):
        if dot_c not in color_to_marker:
            mid = f"arrowDom{idx}"
            color_to_marker[dot_c] = f"url(#{mid})"
            marker_defs.extend(
                [
                    f'  <marker id="{mid}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">',
                    f'    <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="{dot_c}"/>',
                    "  </marker>",
                ]
            )

    svg_parts: list[str] = [
        f'<svg id="crgSvg" xmlns="http://www.w3.org/2000/svg" '
        f'width="{lg.width:.0f}" height="{lg.height:.0f}" '
        f'viewBox="0 0 {lg.width:.0f} {lg.height:.0f}">',
        "<defs>",
        '  <filter id="cardShadow" x="-6%" y="-6%" width="114%" height="122%">',
        '    <feDropShadow dx="0" dy="2" stdDeviation="2.5" flood-color="#0F172A" flood-opacity="0.08"/>',
        "  </filter>",
        *marker_defs,
        "</defs>",
        f'<rect width="{lg.width:.0f}" height="{lg.height:.0f}" fill="#FFFFFF"/>',
    ]

    # Compact Integrated Top Legend Strip (Clock Trees ONLY — zero separate bottom table!)
    if lg.summary_panel is not None:
        sp = lg.summary_panel
        lx, ly, lw, lh = sp["x"], sp["y"], sp["w"], sp["h"]
        svg_parts.append('<g id="layer-top-legend">')
        svg_parts.append(
            f'<rect x="{lx:.1f}" y="{ly:.1f}" width="{lw:.1f}" height="{lh:.1f}" '
            'rx="9" fill="#F8FAFC" stroke="#CBD5E1" stroke-width="1.3"/>'
        )
        # Row 1: Pin & Sync/Async Visual Key
        r1_y = ly + 22.0
        cx = lx + 16.0
        # Diamond icon for create_clock
        svg_parts.append(
            f'<polygon points="{cx:.1f},{r1_y-9.5:.1f} {cx+6:.1f},{r1_y-3.5:.1f} '
            f'{cx:.1f},{r1_y+2.5:.1f} {cx-6:.1f},{r1_y-3.5:.1f}" fill="#1D4ED8" stroke="#FFFFFF" stroke-width="1.2"/>'
            f'<text x="{cx+11:.1f}" y="{r1_y:.1f}" font-size="10.2" font-weight="700" fill="#0F172A" '
            f'font-family="Inter,system-ui,sans-serif">create_clock ({len(sp["primary_clks"])})</text>'
        )
        cx += 132.0
        # Circle-ring icon for create_generated_clock
        svg_parts.append(
            f'<circle cx="{cx:.1f}" cy="{r1_y-3.5:.1f}" r="5.5" fill="#0284C7" stroke="#FFFFFF" stroke-width="1.5"/>'
            f'<circle cx="{cx:.1f}" cy="{r1_y-3.5:.1f}" r="2.2" fill="#FFFFFF"/>'
            f'<text x="{cx+11:.1f}" y="{r1_y:.1f}" font-size="10.2" font-weight="700" fill="#0F172A" '
            f'font-family="Inter,system-ui,sans-serif">create_generated_clock ({sp["gen_clks"]} / {sp["gen_anchors"]} anchors)</text>'
        )
        cx += 262.0
        # Sync/Async wire semantics
        svg_parts.append(
            f'<line x1="{cx:.1f}" y1="{r1_y-3.5:.1f}" x2="{cx+18:.1f}" y2="{r1_y-3.5:.1f}" stroke="#2563EB" stroke-width="2.2"/>'
            f'<text x="{cx+23:.1f}" y="{r1_y:.1f}" font-size="10.0" font-weight="600" fill="#334155" '
            'font-family="Inter,system-ui,sans-serif">Same Color = SYNC  |  Diff Color = ASYNC</text>'
        )
        cx += 260.0
        # Multi-domain PHYS-EXCL
        svg_parts.append(
            f'<line x1="{cx:.1f}" y1="{r1_y-3.5:.1f}" x2="{cx+18:.1f}" y2="{r1_y-3.5:.1f}" stroke="#D97706" stroke-width="2.4"/>'
            f'<text x="{cx+23:.1f}" y="{r1_y:.1f}" font-size="10.0" font-weight="600" fill="#92400E" '
            'font-family="Inter,system-ui,sans-serif">Amber Dual-Bar = PHYS-EXCL (MUX)</text>'
        )
        cx += 220.0
        # Pruned backup X
        svg_parts.append(
            f'<circle cx="{cx+5:.1f}" cy="{r1_y-3.5:.1f}" r="5.5" fill="#FEE2E2" stroke="#DC2626" stroke-width="1.1"/>'
            f'<text x="{cx+5:.1f}" y="{r1_y-0.5:.1f}" text-anchor="middle" font-size="8.5" font-weight="800" fill="#DC2626">×</text>'
            f'<text x="{cx+15:.1f}" y="{r1_y:.1f}" font-size="10.0" font-weight="600" fill="#64748B" '
            'font-family="Inter,system-ui,sans-serif">Pruned Backup</text>'
        )
        cx += 112.0
        # Async split marker
        svg_parts.append(
            f'<rect x="{cx:.1f}" y="{r1_y-11:.1f}" width="42" height="14" rx="3" fill="#FEF2F2" stroke="#DC2626" stroke-width="1"/>'
            f'<text x="{cx+21:.1f}" y="{r1_y-1:.1f}" text-anchor="middle" font-size="7.8" font-weight="800" fill="#991B1B">ASYNC</text>'
            f'<text x="{cx+47:.1f}" y="{r1_y:.1f}" font-size="10.0" font-weight="600" fill="#64748B" '
            'font-family="Inter,system-ui,sans-serif">Async Split</text>'
        )
        cx += 116.0
        # Phase-aligned sync box legend
        svg_parts.append(
            f'<rect x="{cx:.1f}" y="{r1_y-11:.1f}" width="18" height="14" rx="3" fill="#ECFEFF" stroke="#0891B2" stroke-width="1.3" stroke-dasharray="3,2"/>'
            f'<text x="{cx+23:.1f}" y="{r1_y:.1f}" font-size="10.0" font-weight="600" fill="#155E75" '
            'font-family="Inter,system-ui,sans-serif">Phase-Aligned SYNC_DIV</text>'
        )

        # Row 2: Horizontal Async Domain Color Key Chips
        r2_y = ly + 44.0
        dx = lx + 16.0
        svg_parts.append(
            f'<text x="{dx:.1f}" y="{r2_y + 11.5:.1f}" font-size="9.8" font-weight="700" fill="#475569" '
            'font-family="Inter,system-ui,sans-serif">Async Domains (CRG_ASYNC_GRP):</text>'
        )
        dx += 192.0
        for dom, clks in sp["async_groups"].items():
            d_bg, d_bd, d_fg, d_dot = dom_colors.get(dom, ("#F1F5F9", "#94A3B8", "#334155", "#475569"))
            chip_txt = f"{dom} ({len(clks)})"
            cw = max(72.0, len(chip_txt) * 6.0 + 20.0)
            if dx + cw > lx + lw - 12.0:
                break
            svg_parts.append(
                f'<rect x="{dx:.1f}" y="{r2_y:.1f}" width="{cw:.1f}" height="18" rx="9" '
                f'fill="{d_bg}" stroke="{d_bd}" stroke-width="1.0"/>'
                f'<circle cx="{dx + 9:.1f}" cy="{r2_y + 9:.1f}" r="3.6" fill="{d_dot}"/>'
                f'<text x="{dx + 16.5:.1f}" y="{r2_y + 12.5:.1f}" font-size="9.0" font-weight="700" '
                f'fill="{d_fg}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{html_esc(chip_txt)}</text>'
            )
            dx += cw + 8.0

        # Row 3: Operating Modes (DVFS) pills or Active Mode Banner
        if lg.active_mode_banner or lg.dvfs_modes:
            r3_y = ly + 68.0
            mx = lx + 16.0
            if lg.active_mode_banner:
                banner_txt = lg.active_mode_banner
                if len(banner_txt) > 155:
                    banner_txt = banner_txt[:152] + "…"
                bw = min(lw - 32.0, max(260.0, len(banner_txt) * 5.6 + 24.0))
                svg_parts.append(
                    f'<rect x="{mx:.1f}" y="{r3_y:.1f}" width="{bw:.1f}" height="20" rx="10" '
                    'fill="#FEF3C7" stroke="#D97706" stroke-width="1.1"/>'
                    f'<text x="{mx + 12.0:.1f}" y="{r3_y + 13.5:.1f}" font-size="9.2" font-weight="700" '
                    f'fill="#92400E" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{html_esc(banner_txt)}</text>'
                )
            else:
                svg_parts.append(
                    f'<text x="{mx:.1f}" y="{r3_y + 13.0:.1f}" font-size="9.8" font-weight="700" fill="#92400E" '
                    'font-family="Inter,system-ui,sans-serif">Operating Modes (DVFS):</text>'
                )
                mx += 146.0
                for dm in lg.dvfs_modes:
                    m_lbl = f"{dm['name']} ({dm['voltage_mv']}mV)"
                    mw = max(78.0, len(m_lbl) * 5.8 + 18.0)
                    if mx + mw > lx + lw - 12.0:
                        break
                    svg_parts.append(
                        f'<rect x="{mx:.1f}" y="{r3_y + 1.0:.1f}" width="{mw:.1f}" height="18" rx="9" '
                        'fill="#FFFBEB" stroke="#F59E0B" stroke-width="1.0"/>'
                        f'<text x="{mx + mw / 2.0:.1f}" y="{r3_y + 13.5:.1f}" text-anchor="middle" font-size="8.9" '
                        f'font-weight="700" fill="#92400E" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{html_esc(m_lbl)}</text>'
                    )
                    mx += mw + 8.0
        svg_parts.append("</g>")

    svg_parts.append('<g id="layer-lanes">')
    for lane in lg.lanes:
        pill_w = max(84, len(lane.subsystem) * 8.5 + 26)
        svg_parts.append(
            f'<g class="swimlane" data-subsys="{html_esc(lane.subsystem)}">'
            f'<rect x="{lane.x:.1f}" y="{lane.y:.1f}" width="{lane.w:.1f}" height="{lane.h:.1f}" '
            f'rx="12" fill="{lane.fill}" stroke="{lane.border}" stroke-width="1.4" stroke-dasharray="5,3"/>'
            f'<rect x="{lane.x + 12:.1f}" y="{lane.y + 8:.1f}" width="{pill_w:.0f}" height="22" '
            f'rx="6" fill="{lane.border}" fill-opacity="0.38"/>'
            f'<text x="{lane.x + 22:.1f}" y="{lane.y + 23:.1f}" font-size="11.5" font-weight="700" '
            f'letter-spacing="0.6" fill="{lane.text_color}" '
            f'font-family="Inter,system-ui,-apple-system,sans-serif">{html_esc(lane.subsystem)}</text>'
            "</g>"
        )
    svg_parts.append("</g>")

    # Phase-Aligned SYNC_DIV Enclosures right on the topology!
    if lg.sync_boxes:
        svg_parts.append('<g id="layer-sync-boxes">')
        for sb in lg.sync_boxes:
            lbl_w = max(140.0, len(sb.label) * 5.8 + 18.0)
            svg_parts.append(
                f'<rect x="{sb.x:.1f}" y="{sb.y:.1f}" width="{sb.w:.1f}" height="{sb.h:.1f}" '
                'rx="10" fill="#ECFEFF" fill-opacity="0.55" stroke="#0891B2" stroke-width="1.5" stroke-dasharray="5,3"/>'
                f'<rect x="{sb.x + 8:.1f}" y="{sb.y + 4:.1f}" width="{lbl_w:.1f}" height="15" rx="4" fill="#0891B2"/>'
                f'<text x="{sb.x + 15:.1f}" y="{sb.y + 14.5:.1f}" font-size="8.4" font-weight="700" '
                f'fill="#FFFFFF" font-family="Inter,system-ui,sans-serif">{html_esc(sb.label)}</text>'
            )
        svg_parts.append("</g>")

    svg_parts.append('<g id="layer-edges">')
    routed_edges = _route_all_edges(lg)
    routed_edges.sort(key=lambda item: (0 if item[0].pruned else 1))

    for e, pts, _ in routed_edges:
        d = _polyline_rounded_path(pts, max_r=8.0)
        if lg.kind == "clock" and e.pruned:
            stroke, width_s, dash, marker = "#CBD5E1", "1.4", ' stroke-dasharray="4,4"', "url(#arrowPruned)"
        elif lg.kind == "clock" and e.style == "ref_clk":
            stroke, width_s, dash, marker = "#7C3AED", "1.4", ' stroke-dasharray="3,3"', "url(#arrowRef)"
        elif lg.kind == "clock" and e.color:
            stroke = e.color
            width_s = "2.2" if e.domain_key == "__MULTI__" else "1.8"
            dash = ' stroke-dasharray="7,3"' if e.style == "cross_crg" else ""
            marker = color_to_marker.get(e.color, "url(#arrowDefault)")
        elif e.style == "cross_crg":
            stroke, width_s, dash, marker = "#2D6A7B", "1.6", ' stroke-dasharray="6,3"', "url(#arrowCross)"
        elif e.style == "ref_clk":
            stroke, width_s, dash, marker = "#5B4B7A", "1.6", ' stroke-dasharray="3,3"', "url(#arrowRef)"
        else:
            stroke, width_s, dash, marker = "#64748B", "1.6", "", "url(#arrowDefault)"

        # Crisp white schematic halo underneath active wires (omitted on pruned backup edges)
        if not e.pruned:
            svg_parts.append(
                f'<path class="crg-edge-halo" data-src="{html_esc(e.src)}" data-dst="{html_esc(e.dst)}" '
                f'd="{d}" fill="none" stroke="#FFFFFF" '
                'stroke-width="5.2" stroke-opacity="0.92" pointer-events="none"/>'
            )
        svg_parts.append(
            f'<path class="crg-edge" data-src="{html_esc(e.src)}" data-dst="{html_esc(e.dst)}" '
            f'data-pruned="{"1" if e.pruned else "0"}" '
            f'd="{d}" fill="none" stroke="{stroke}" stroke-width="{width_s}"{dash} marker-end="{marker}"/>'
        )

        # Inline wire annotations: Pruned Backup (×) and Async Domain Split (ASYNC)
        if e.pruned and len(pts) >= 2:
            ex, ey = pts[-1]
            svg_parts.append(
                f'<g class="edge-badge max-only" data-src="{html_esc(e.src)}" data-dst="{html_esc(e.dst)}" pointer-events="none">'
                f'<circle cx="{ex - 11.0:.1f}" cy="{ey:.1f}" r="6.2" fill="#FEE2E2" stroke="#DC2626" stroke-width="1.2"/>'
                f'<text x="{ex - 11.0:.1f}" y="{ey + 3.0:.1f}" text-anchor="middle" font-size="9.0" font-weight="800" fill="#DC2626">×</text>'
                "</g>"
            )
        elif e.async_split and len(pts) >= 2:
            ex, ey = pts[-1]
            bx = ex - 48.0
            svg_parts.append(
                f'<g class="edge-badge" data-src="{html_esc(e.src)}" data-dst="{html_esc(e.dst)}" pointer-events="none">'
                f'<rect x="{bx:.1f}" y="{ey - 7.5:.1f}" width="38" height="14" rx="3" fill="#FEF2F2" stroke="#DC2626" stroke-width="1.1"/>'
                f'<text x="{bx + 19.0:.1f}" y="{ey + 2.5:.1f}" text-anchor="middle" font-size="7.6" font-weight="800" fill="#991B1B">ASYNC</text>'
                "</g>"
            )
    svg_parts.append("</g>")
    svg_parts.append('<g id="layer-edges-active"></g>')

    svg_parts.append('<g id="layer-nodes">')
    for nid, node in lg.nodes.items():
        bg, border, accent, _ = CELL_STYLES.get(node.kind, ("#FFFFFF", "#64748B", "#475569", node.kind))
        title_color = "#F8FAFC" if node.is_dark else "#0F172A"
        sub_color = "#CBD5E1" if node.is_dark else "#475569"

        # On clock trees, color the card's left stripe by its Async Domain (dual-tone for multi-domain PHYS-EXCL!)
        stripe_svg = f'  <rect x="{node.x:.1f}" y="{node.y:.1f}" width="5.5" height="{node.h:.1f}" rx="2.5" fill="{accent}"/>'
        card_border = border
        if lg.kind == "clock" and node.domain_list:
            if len(node.domain_list) == 1:
                _, _, _, d_dot = dom_colors.get(node.domain_list[0], ("#F1F5F9", "#94A3B8", "#334155", accent))
                stripe_svg = f'  <rect x="{node.x:.1f}" y="{node.y:.1f}" width="6" height="{node.h:.1f}" rx="2.5" fill="{d_dot}"/>'
                if not node.is_dark:
                    card_border = d_dot
            else:
                _, _, _, d_dot0 = dom_colors.get(node.domain_list[0], ("#F1F5F9", "#94A3B8", "#334155", "#2563EB"))
                _, _, _, d_dot1 = dom_colors.get(node.domain_list[1], ("#F1F5F9", "#94A3B8", "#334155", "#059669"))
                half_h = node.h / 2.0
                stripe_svg = (
                    f'  <rect x="{node.x:.1f}" y="{node.y:.1f}" width="6" height="{half_h:.1f}" rx="2.5" fill="{d_dot0}"/>\n'
                    f'  <rect x="{node.x:.1f}" y="{node.y + half_h:.1f}" width="6" height="{half_h:.1f}" rx="2.5" fill="{d_dot1}"/>'
                )
                if not node.is_dark:
                    card_border = "#D97706"

        disp_title = node.title if len(node.title) <= 20 else node.title[:10] + "…" + node.title[-9:]
        disp_sub = node.subtitle if len(node.subtitle) <= 31 else node.subtitle[:29] + "…"
        dom_attr = html_esc(",".join(node.domain_list)) if node.domain_list else ""
        gen_attr = "1" if node.clk_gen_pill else "0"

        node_cls = "crg-node dvfs-off" if node.is_mode_off else "crg-node"
        bg_fill = "#F1F5F9" if node.is_mode_off else bg
        bg_stroke = "#94A3B8" if node.is_mode_off else card_border
        bg_dash = ' stroke-dasharray="4,3"' if node.is_mode_off else ""
        g_op = ' opacity="0.62"' if node.is_mode_off else ""
        card = [
            f'<g class="{node_cls}" data-id="{html_esc(nid)}" data-subsys="{html_esc(node.subsystem)}" '
            f'data-domains="{dom_attr}" data-gen="{gen_attr}" style="cursor:pointer;"{g_op}>',
            f'  <rect class="node-bg" data-node-id="{html_esc(nid)}" x="{node.x:.1f}" y="{node.y:.1f}" width="{node.w:.1f}" '
            f'height="{node.h:.1f}" rx="8" fill="{bg_fill}" stroke="{bg_stroke}" stroke-width="1.6"{bg_dash} '
            'filter="url(#cardShadow)"/>',
            stripe_svg,
            f"  {_render_hardware_icon(node)}",
            f'  <text x="{node.x + 40:.1f}" y="{node.y + 21:.1f}" font-size="11.5" font-weight="700" '
            f'fill="{title_color}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">'
            f"{html_esc(disp_title)}</text>",
            f'  <text class="node-sub" data-default-sub="{html_esc(disp_sub)}" x="{node.x + 40:.1f}" y="{node.y + 37:.1f}" font-size="9.6" '
            f'fill="{sub_color}" font-family="Inter,system-ui,sans-serif">{html_esc(disp_sub)}</text>',
            f'  <rect x="{node.x + node.w - 50:.1f}" y="{node.y + 6:.1f}" width="44" height="15" '
            f'rx="4" fill="{accent}" fill-opacity="{0.24 if node.is_dark else 0.14}"/>',
            f'  <text x="{node.x + node.w - 28.0:.1f}" y="{node.y + 16.5:.1f}" text-anchor="middle" '
            f'font-size="8.2" font-weight="700" fill="{accent}" '
            f'font-family="Inter,system-ui,sans-serif">{html_esc(node.badge)}</text>',
        ]

        # CSR Overlay Tag (toggled via HTML toolbar button; hidden by default)
        if node.csr_overlay:
            ov_txt = node.csr_overlay if len(node.csr_overlay) <= 34 else node.csr_overlay[:32] + "…"
            ov_w = min(node.w, max(82.0, len(ov_txt) * 5.0 + 12.0))
            ov_y = node.y - 16.0
            card.append(
                f'  <g class="csr-overlay-tag" display="none" pointer-events="none">'
                f'<rect x="{node.x + 6.0:.1f}" y="{ov_y:.1f}" width="{ov_w:.1f}" height="14" rx="3" '
                'fill="#FEF3C7" stroke="#D97706" stroke-width="0.9"/>'
                f'<text x="{node.x + 11.0:.1f}" y="{ov_y + 10.2:.1f}" font-size="7.7" font-weight="700" '
                f'fill="#92400E" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{html_esc(ov_txt)}</text>'
                "</g>"
            )

        # Static or Dynamic DVFS OFF Badge (top-right corner)
        if node.is_mode_off or (lg.kind == "clock" and lg.dvfs_modes):
            off_disp = "" if node.is_mode_off else ' display="none"'
            card.append(
                f'  <g class="dvfs-off-badge"{off_disp} pointer-events="none">'
                f'<rect x="{node.x + node.w - 38.0:.1f}" y="{node.y - 7.0:.1f}" width="34" height="14" rx="4" '
                'fill="#DC2626" stroke="#FFFFFF" stroke-width="1.1"/>'
                f'<text x="{node.x + node.w - 21.0:.1f}" y="{node.y + 3.0:.1f}" text-anchor="middle" '
                'font-size="8.0" font-weight="800" fill="#FFFFFF" font-family="Inter,system-ui,sans-serif">OFF</text>'
                "</g>"
            )

        # Dedicated SDC Clock Name Strip (Row 3) on every create_clock / create_generated_clock anchor!
        if node.clk_gen_names:
            strip_x = node.x + 10.0
            strip_y = node.y + 46.0
            strip_w = node.w - 20.0
            if node.clk_gen_pill.startswith("PRI"):
                s_bg, s_bd, s_fg = ("#1E3A8A", "#60A5FA", "#DBEAFE") if node.is_dark else ("#EFF6FF", "#93C5FD", "#1E3A8A")
                raw_txt = f"clk: {node.clk_gen_names}"
            else:
                s_bg, s_bd, s_fg = ("#0C4A6E", "#38BDF8", "#E0F2FE") if node.is_dark else ("#F0F9FF", "#7DD3FC", "#0369A1")
                raw_txt = f"gen: {node.clk_gen_names}"
            disp_gen = raw_txt if len(raw_txt) <= 50 else raw_txt[:48] + "…"
            card.append(
                f'  <rect x="{strip_x:.1f}" y="{strip_y:.1f}" width="{strip_w:.1f}" height="16.5" '
                f'rx="4" fill="{s_bg}" stroke="{s_bd}" stroke-width="0.9"/>'
                f'  <text x="{strip_x + 6.0:.1f}" y="{strip_y + 11.4:.1f}" font-size="8.3" font-weight="700" '
                f'fill="{s_fg}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">'
                f"{html_esc(disp_gen)}</text>"
            )

        # Bottom-left pills INSIDE card (clock trees): [PRI-CLK / GEN-CLK] + [● Async Domain]
        lx_cursor = node.x + 10.0
        pill_y = node.y + node.h - 18.0
        pill_ty = node.y + node.h - 8.5
        if node.clk_gen_pill:
            gpw = max(44.0, len(node.clk_gen_pill) * 5.6 + 8.0)
            if node.clk_gen_pill.startswith("PRI"):
                g_fill, g_stroke, g_fg = ("#1D4ED8", "#60A5FA", "#EFF6FF") if node.is_dark else ("#DBEAFE", "#2563EB", "#1E3A8A")
            else:
                g_fill, g_stroke, g_fg = ("#0369A1", "#38BDF8", "#F0F9FF") if node.is_dark else ("#E0F2FE", "#0284C7", "#0C4A6E")
            card.append(
                f'  <rect x="{lx_cursor:.1f}" y="{pill_y:.1f}" width="{gpw:.1f}" height="13.5" '
                f'rx="3" fill="{g_fill}" stroke="{g_stroke}" stroke-width="0.9"/>'
                f'  <text x="{lx_cursor + gpw / 2.0:.1f}" y="{pill_ty:.1f}" text-anchor="middle" '
                f'font-size="7.3" font-weight="800" fill="{g_fg}" font-family="Inter,system-ui,sans-serif">'
                f"{html_esc(node.clk_gen_pill)}</text>"
            )
            lx_cursor += gpw + 4.0

        if node.domain_label:
            d_bg, d_bd, d_fg, d_dot = dom_colors.get(
                node.domain_key,
                ("#F1F5F9", "#94A3B8", "#334155", "#475569"),
            )
            if node.is_dark:
                d_bg, d_bd, d_fg = "#334155", d_dot, "#F1F5F9"
            d_txt = node.domain_label if len(node.domain_label) <= 13 else node.domain_label[:12] + "…"
            dpw = min(88.0, max(44.0, len(d_txt) * 5.2 + 16.0))
            card.append(
                f'  <rect x="{lx_cursor:.1f}" y="{pill_y:.1f}" width="{dpw:.1f}" height="13.5" '
                f'rx="3" fill="{d_bg}" stroke="{d_bd}" stroke-width="0.9"/>'
                f'  <circle cx="{lx_cursor + 6.5:.1f}" cy="{pill_y + 6.75:.1f}" r="2.8" fill="{d_dot}"/>'
                f'  <text x="{lx_cursor + 12.5:.1f}" y="{pill_ty:.1f}" '
                f'font-size="7.3" font-weight="700" fill="{d_fg}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">'
                f"{html_esc(d_txt)}</text>"
            )

        # Bottom-right pills INSIDE card: [CBC] [CSR] [OUT] — zero protrusion onto wires!
        rx_cursor = node.x + node.w - 6
        if node.export_port:
            rx_cursor -= 28
            card.append(
                f'  <rect x="{rx_cursor:.1f}" y="{pill_y:.1f}" width="27" height="13.5" '
                'rx="3" fill="#1E293B"/>'
                f'  <text x="{rx_cursor + 13.5:.1f}" y="{pill_ty:.1f}" text-anchor="middle" '
                'font-size="7.3" font-weight="700" fill="#F8FAFC" font-family="Inter,system-ui,sans-serif">OUT</text>'
            )
            rx_cursor -= 3
        if node.csr_badge or node.sw_ctrl:
            cb_txt = node.csr_badge or "CSR"
            cb_w = max(27.0, len(cb_txt) * 4.8 + 8.0)
            rx_cursor -= cb_w + 1
            card.append(
                f'  <rect x="{rx_cursor:.1f}" y="{pill_y:.1f}" width="{cb_w:.1f}" height="13.5" '
                'rx="3" fill="#FEF3C7" stroke="#D97706" stroke-width="0.9"/>'
                f'  <text x="{rx_cursor + cb_w / 2.0:.1f}" y="{pill_ty:.1f}" text-anchor="middle" '
                f'font-size="7.1" font-weight="700" fill="#92400E" font-family="Inter,system-ui,sans-serif">{html_esc(cb_txt)}</text>'
            )
            rx_cursor -= 3
        if node.dvfs_badge and not node.is_mode_off:
            dv_w = max(34.0, len(node.dvfs_badge) * 4.7 + 8.0)
            rx_cursor -= dv_w + 1
            if "OFF" in node.dvfs_badge:
                dv_fill, dv_stroke, dv_fg = "#FEF2F2", "#DC2626", "#991B1B"
            else:
                dv_fill, dv_stroke, dv_fg = "#ECFDF5", "#059669", "#065F46"
            card.append(
                f'  <rect x="{rx_cursor:.1f}" y="{pill_y:.1f}" width="{dv_w:.1f}" height="13.5" '
                f'rx="3" fill="{dv_fill}" stroke="{dv_stroke}" stroke-width="0.9"/>'
                f'  <text x="{rx_cursor + dv_w / 2.0:.1f}" y="{pill_ty:.1f}" text-anchor="middle" '
                f'font-size="7.0" font-weight="700" fill="{dv_fg}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">'
                f"{html_esc(node.dvfs_badge)}</text>"
            )
            rx_cursor -= 3
        if node.has_cbc:
            rx_cursor -= 28
            card.append(
                f'  <rect x="{rx_cursor:.1f}" y="{pill_y:.1f}" width="27" height="13.5" '
                'rx="3" fill="#F3E8FF" stroke="#7C3AED" stroke-width="0.9"/>'
                f'  <text x="{rx_cursor + 13.5:.1f}" y="{pill_ty:.1f}" text-anchor="middle" '
                'font-size="7.3" font-weight="700" fill="#5B21B6" font-family="Inter,system-ui,sans-serif">CBC</text>'
            )
            rx_cursor -= 3
        if node.extra_pill:
            pw = max(30, len(node.extra_pill) * 5.4 + 8)
            rx_cursor -= pw + 1
            if node.is_dark:
                p_fill, p_stroke, p_fg = "#475569", "#94A3B8", "#F8FAFC"
            else:
                p_fill, p_stroke, p_fg = "#E2E8F0", "#64748B", "#1E293B"
            card.append(
                f'  <rect x="{rx_cursor:.1f}" y="{pill_y:.1f}" width="{pw:.1f}" height="13.5" '
                f'rx="3" fill="{p_fill}" stroke="{p_stroke}" stroke-width="0.9"/>'
                f'  <text x="{rx_cursor + pw / 2.0:.1f}" y="{pill_ty:.1f}" text-anchor="middle" '
                f'font-size="7.1" font-weight="700" fill="{p_fg}" font-family="Inter,system-ui,sans-serif">'
                f"{html_esc(node.extra_pill)}</text>"
            )

        # Physical Output-Pin Anchor Marker right on (x+w, y+h/2): ◆ = create_clock, ● = create_generated_clock!
        if node.clk_gen_pill:
            px_out = node.x + node.w
            py_out = node.y + node.h / 2.0
            if node.clk_gen_pill.startswith("PRI"):
                card.append(
                    f'  <polygon points="{px_out:.1f},{py_out-6.5:.1f} {px_out+6.5:.1f},{py_out:.1f} '
                    f'{px_out:.1f},{py_out+6.5:.1f} {px_out-6.5:.1f},{py_out:.1f}" '
                    'fill="#1D4ED8" stroke="#FFFFFF" stroke-width="1.4"/>'
                )
            else:
                card.append(
                    f'  <circle cx="{px_out:.1f}" cy="{py_out:.1f}" r="5.8" fill="#0284C7" stroke="#FFFFFF" stroke-width="1.5"/>'
                    f'  <circle cx="{px_out:.1f}" cy="{py_out:.1f}" r="2.2" fill="#FFFFFF"/>'
                )

        card.append("</g>")
        svg_parts.append("\n".join(card))

    svg_parts.append("</g>")
    svg_parts.append("</svg>")
    return "\n".join(svg_parts)


def _render_interactive_html(lg: LayoutGraph) -> str:
    svg_markup = _render_svg(lg)
    nodes_meta = {nid: n.meta for nid, n in lg.nodes.items()}
    edges_json = json.dumps([[e.src, e.dst] for e in lg.edges])
    if lg.csr_map:
        nodes_meta["$csr"] = lg.csr_map
    meta_json = json.dumps(nodes_meta, ensure_ascii=False).replace("<", "\\u003c")
    modes_json = json.dumps(lg.dvfs_modes, ensure_ascii=False).replace("<", "\\u003c")
    subsystems = [lane.subsystem for lane in lg.lanes if lane.subsystem != "SOURCES"]
    subsys_btns = "".join(
        f'<button class="chip" data-subsys="{html_esc(s)}">{html_esc(s)}</button>'
        for s in subsystems
    )
    domain_bar_html = ""
    if lg.summary_panel is not None:
        dom_colors = lg.summary_panel["domain_colors"]
        dom_chips = ['<button class="dchip active" data-domain="ALL">ALL Domains</button>']
        dom_chips.append('<button class="dchip" data-domain="__GEN_ONLY__">PRI/GEN-CLK Anchors</button>')
        for dom in lg.summary_panel["async_groups"]:
            _, _, _, dot_c = dom_colors.get(dom, ("#F1F5F9", "#94A3B8", "#334155", "#475569"))
            dom_chips.append(
                f'<button class="dchip" data-domain="{html_esc(dom)}">'
                f'<i class="dot" style="background:{dot_c};margin-right:4px;"></i>{html_esc(dom)}</button>'
            )
        domain_bar_html = (
            '\n<div class="subbar" style="background:#F8FAFC;padding:5px 18px;">\n'
            '  <strong style="color:#475569;">Clock Domain (Sync/Async):</strong>\n'
            f'  {"".join(dom_chips)}\n'
            '</div>'
        )
    dvfs_bar_html = ""
    if lg.dvfs_modes:
        m_chips = ['<button class="mchip active" data-mode="__MAX__">MAX (Static)</button>']
        for dm in lg.dvfs_modes:
            mname = str(dm["name"])
            mv = dm.get("voltage_mv", 0)
            m_chips.append(
                f'<button class="mchip" data-mode="{html_esc(mname)}">{html_esc(mname)} ({mv}mV)</button>'
            )
        dvfs_bar_html = (
            '\n<div class="subbar" style="background:#FFFBEB;padding:5px 18px;">\n'
            '  <strong style="color:#92400E;">Operating Mode (DVFS):</strong>\n'
            f'  {"".join(m_chips)}\n'
            '  <span id="dvfsSubMap" style="margin-left:auto;display:flex;gap:6px;flex-wrap:wrap;align-items:center;"></span>\n'
            '</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{html_esc(lg.title)}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #F1F5F9; color: #0F172A; height: 100vh; display: flex; flex-direction: column; overflow: hidden;
  }}
  header {{
    background: #0F172A; color: #F8FAFC; padding: 10px 18px;
    display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
    box-shadow: 0 2px 8px rgba(15,23,42,0.18); z-index: 20;
  }}
  .brand {{ font-weight: 700; font-size: 15px; letter-spacing: 0.3px; display: flex; align-items: center; gap: 8px; }}
  .brand .pill {{ background: #2563EB; font-size: 11px; padding: 2px 8px; border-radius: 99px; }}
  .search-box {{
    background: #1E293B; border: 1px solid #334155; color: #F8FAFC; border-radius: 6px;
    padding: 5px 10px; font-size: 13px; width: 220px; outline: none;
  }}
  .search-box:focus {{ border-color: #60A5FA; }}
  .toolbar-btns {{ display: flex; gap: 6px; margin-left: auto; }}
  .btn {{
    background: #1E293B; border: 1px solid #334155; color: #E2E8F0;
    padding: 5px 10px; border-radius: 6px; font-size: 12px; cursor: pointer;
  }}
  .btn:hover {{ background: #334155; }}
  .btn.primary {{ background: #2563EB; border-color: #2563EB; color: #FFF; }}
  .btn.primary:hover {{ background: #1D4ED8; }}
  .subbar {{
    background: #FFFFFF; border-bottom: 1px solid #E2E8F0; padding: 6px 18px;
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px;
  }}
  .chip, .dchip, .mchip {{
    border: 1px solid #CBD5E1; background: #F8FAFC; color: #334155;
    padding: 3px 10px; border-radius: 99px; font-size: 11.5px; font-weight: 600; cursor: pointer;
    display: inline-flex; align-items: center;
  }}
  .chip:hover, .dchip:hover, .mchip:hover {{ background: #E2E8F0; }}
  .chip.active, .dchip.active {{ background: #0F172A; color: #FFFFFF; border-color: #0F172A; }}
  .mchip.active {{ background: #D97706; color: #FFFFFF; border-color: #B45309; }}
  .submap-pill {{
    background: #FEF3C7; border: 1px solid #F59E0B; color: #92400E;
    padding: 2px 8px; border-radius: 99px; font-size: 10.5px; font-weight: 600;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  .submap-pill.inh {{ background: #F1F5F9; border-color: #94A3B8; color: #475569; }}
  .dvfs-tbl {{ width: 100%; border-collapse: collapse; margin-top: 4px; font-size: 11px; }}
  .dvfs-tbl th, .dvfs-tbl td {{ border: 1px solid #E2E8F0; padding: 3px 5px; text-align: left; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .dvfs-tbl th {{ background: #F8FAFC; color: #475569; font-weight: 700; }}
  .dvfs-tbl tr.row-off td {{ color: #DC2626; background: #FEF2F2; }}
  .legend {{ margin-left: auto; display: flex; gap: 12px; color: #64748B; font-size: 11.5px; }}
  .legend span {{ display: inline-flex; align-items: center; gap: 5px; }}
  .dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; }}
  main {{ flex: 1; display: flex; position: relative; overflow: hidden; }}
  #canvasWrap {{
    flex: 1; overflow: hidden; position: relative; cursor: grab; background: #FFFFFF;
    background-image: radial-gradient(#E2E8F0 1px, transparent 1px);
    background-size: 20px 20px;
  }}
  #canvasWrap:active {{ cursor: grabbing; }}
  #viewport {{ transform-origin: 0 0; position: absolute; top: 0; left: 0; }}
  #inspector {{
    width: 380px; background: #FFFFFF; border-left: 1px solid #E2E8F0;
    padding: 16px; overflow-y: auto; display: none; flex-direction: column; gap: 12px;
    box-shadow: -4px 0 16px rgba(15,23,42,0.06); z-index: 10;
  }}
  #inspector.open {{ display: flex; }}
  .ins-title {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 15px; font-weight: 700; color: #0F172A; }}
  .ins-row {{ display: flex; flex-direction: column; gap: 2px; border-bottom: 1px solid #F1F5F9; padding-bottom: 8px; }}
  .ins-k {{ font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.5px; color: #64748B; font-weight: 700; }}
  .ins-v {{ font-size: 12px; color: #0F172A; word-break: break-word; white-space: pre-wrap; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .crg-node.dimmed {{ opacity: 0.16; }}
  .crg-edge.dimmed {{ opacity: 0.08; }}
  .crg-edge-halo.dimmed {{ opacity: 0 !important; }}
  .edge-badge.dimmed {{ opacity: 0.08 !important; }}
  .crg-edge-halo.hl-halo {{ stroke: #FFFFFF !important; stroke-width: 6.0px !important; stroke-opacity: 0.96 !important; }}
  .crg-node.selected .node-bg {{ stroke: #2563EB !important; stroke-width: 3px !important; }}
  .crg-node.anc .node-bg {{ stroke: #F59E0B !important; stroke-width: 2.6px !important; }}
  .crg-node.desc .node-bg {{ stroke: #2563EB !important; stroke-width: 2.4px !important; }}
  .crg-edge.hl-up {{ stroke: #F59E0B !important; stroke-width: 2.6px !important; marker-end: url(#arrowUp) !important; }}
  .crg-edge.hl-down {{ stroke: #2563EB !important; stroke-width: 2.6px !important; marker-end: url(#arrowDown) !important; }}
  .crg-node.dvfs-off {{ opacity: 0.58; }}
  .crg-node.dvfs-off .node-bg {{ stroke-dasharray: 4,3 !important; stroke: #94A3B8 !important; }}
  .crg-node.dvfs-off .dvfs-off-badge {{ display: inline !important; }}
  .crg-edge.dvfs-pruned {{ stroke: #CBD5E1 !important; stroke-dasharray: 4,4 !important; opacity: 0.45; }}
  .crg-edge-halo.dvfs-pruned {{ opacity: 0 !important; }}
  body.show-csr-overlay .csr-overlay-tag {{ display: inline !important; }}
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>{html_esc(lg.title)}</span>
    <span class="pill">{len(lg.nodes)} Nodes / {len(lg.edges)} Links</span>
  </div>
  <input id="searchInput" class="search-box" type="text" placeholder="Search node / PLL / CBC / CSR..." />
  <div class="toolbar-btns">
    <button class="btn" id="btnCsrOverlay">CSR Overlay</button>
    <button class="btn" id="btnZoomIn">Zoom +</button>
    <button class="btn" id="btnZoomOut">Zoom -</button>
    <button class="btn" id="btnFit">Fit</button>
    <button class="btn" id="btnReset">Reset</button>
    <button class="btn primary" id="btnDownload">Export SVG</button>
  </div>
</header>
<div class="subbar">
  <strong style="color:#475569;">Subsystem Filter:</strong>
  <button class="chip active" data-subsys="ALL">ALL</button>
  {subsys_btns}
  <div class="legend">
    <span><i class="dot" style="background:#2D6A7B;"></i>Cross-CRG Link</span>
    <span><i class="dot" style="background:#5B4B7A;"></i>PLL Ref / CBC</span>
    <span><i class="dot" style="background:#B45309;"></i>Upstream</span>
    <span><i class="dot" style="background:#2563EB;"></i>Downstream</span>
  </div>
</div>{domain_bar_html}{dvfs_bar_html}
<main>
  <div id="canvasWrap">
    <div id="viewport">{svg_markup}</div>
  </div>
  <aside id="inspector">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <div class="ins-title" id="insTitle">-</div>
      <button class="btn" id="btnCloseIns" style="padding:2px 8px;">✕</button>
    </div>
    <div id="insBody"></div>
  </aside>
</main>
<script>
const EDGES = {edges_json};
const META = {meta_json};
const MODES_DATA = {modes_json};
const wrap = document.getElementById('canvasWrap');
const vp = document.getElementById('viewport');
const svgEl = document.getElementById('crgSvg');
const layerEdges = document.getElementById('layer-edges');
const layerEdgesActive = document.getElementById('layer-edges-active');
const inspector = document.getElementById('inspector');
const insTitle = document.getElementById('insTitle');
const insBody = document.getElementById('insBody');
const searchInput = document.getElementById('searchInput');
const dvfsSubMap = document.getElementById('dvfsSubMap');

if (layerEdges) {{
  Array.from(layerEdges.children).forEach((el, idx) => {{ el.dataset.origIdx = String(idx); }});
}}

const parentsMap = {{}}, childrenMap = {{}};
EDGES.forEach(([s, d]) => {{
  (childrenMap[s] = childrenMap[s] || []).push(d);
  (parentsMap[d] = parentsMap[d] || []).push(s);
}});

function escHtml(s) {{
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}}

function restoreActiveEdges() {{
  if (!layerEdges || !layerEdgesActive) return;
  while (layerEdgesActive.firstChild) {{
    layerEdges.appendChild(layerEdgesActive.firstChild);
  }}
  const items = Array.from(layerEdges.children);
  items.sort((a, b) => Number(a.dataset.origIdx || 0) - Number(b.dataset.origIdx || 0));
  items.forEach(el => {{
    el.classList.remove('dimmed', 'hl-halo', 'hl-up', 'hl-down');
    layerEdges.appendChild(el);
  }});
}}

function elevateActiveEdges(activeKeys) {{
  if (!layerEdges || !layerEdgesActive) return;
  const halos = [], edges = [], badges = [];
  Array.from(layerEdges.children).forEach(el => {{
    const key = (el.dataset.src || '') + '\\0' + (el.dataset.dst || '');
    if (activeKeys.has(key)) {{
      el.classList.remove('dimmed');
      if (el.classList.contains('crg-edge-halo')) {{
        el.classList.add('hl-halo');
        halos.push(el);
      }} else if (el.classList.contains('crg-edge')) {{
        edges.push(el);
      }} else if (el.classList.contains('edge-badge')) {{
        badges.push(el);
      }}
    }} else {{
      el.classList.add('dimmed');
    }}
  }});
  halos.forEach(el => layerEdgesActive.appendChild(el));
  edges.forEach(el => layerEdgesActive.appendChild(el));
  badges.forEach(el => layerEdgesActive.appendChild(el));
}}

let scale = 1, minScale = 0.05, tx = 20, ty = 20, dragging = false, sx = 0, sy = 0;
function applyTransform() {{ vp.style.transform = `translate(${{tx}}px, ${{ty}}px) scale(${{scale}})`; }}
function fitToScreen() {{
  const rw = wrap.clientWidth, rh = wrap.clientHeight;
  const sw = parseFloat(svgEl.getAttribute('width')), sh = parseFloat(svgEl.getAttribute('height'));
  const fitScale = Math.min((rw - 40) / sw, (rh - 40) / sh, 1.0);
  minScale = Math.min(0.15, Math.max(0.02, fitScale * 0.6));
  scale = Math.max(minScale, fitScale);
  tx = (rw - sw * scale) / 2; ty = Math.max(16, (rh - sh * scale) / 2);
  applyTransform();
}}
wrap.addEventListener('wheel', (e) => {{
  e.preventDefault();
  const rect = wrap.getBoundingClientRect();
  const mx = e.clientX - rect.left, my = e.clientY - rect.top;
  const factor = e.deltaY < 0 ? 1.12 : 0.89;
  const nextScale = Math.min(Math.max(scale * factor, minScale), 3.0);
  tx = mx - (mx - tx) * (nextScale / scale);
  ty = my - (my - ty) * (nextScale / scale);
  scale = nextScale; applyTransform();
}}, {{ passive: false }});
wrap.addEventListener('mousedown', (e) => {{
  if (e.target.closest('.crg-node')) return;
  dragging = true; sx = e.clientX - tx; sy = e.clientY - ty;
}});
window.addEventListener('mousemove', (e) => {{ if (!dragging) return; tx = e.clientX - sx; ty = e.clientY - sy; applyTransform(); }});
window.addEventListener('mouseup', () => dragging = false);

function collectReach(start, adj) {{
  const vis = new Set(), stack = [start];
  while (stack.length) {{
    const cur = stack.pop();
    for (const nxt of (adj[cur] || [])) {{ if (!vis.has(nxt)) {{ vis.add(nxt); stack.push(nxt); }} }}
  }}
  return vis;
}}
function clearHighlight() {{
  restoreActiveEdges();
  document.querySelectorAll('.crg-node').forEach(el => el.classList.remove('dimmed', 'selected', 'anc', 'desc'));
  inspector.classList.remove('open');
}}
function buildDvfsInspectorHtml(id) {{
  if (!MODES_DATA || !MODES_DATA.length) return '';
  const rows = MODES_DATA.map(dm => {{
    const nd = (dm.nodes || {{}})[id];
    if (!nd) return '';
    const freqStr = nd.off ? 'OFF' : `${{nd.freq_mhz}} MHz`;
    const srcDiv = nd.off ? '-' : (nd.div > 1 ? `${{nd.source || '-'}}/${{nd.div}}` : (nd.source || '-'));
    const st = nd.off ? 'Gated OFF' : 'Active';
    return `<tr class="${{nd.off ? 'row-off' : ''}}"><td>${{escHtml(dm.name)}}</td><td>${{dm.voltage_mv}}mV</td><td>${{escHtml(freqStr)}}</td><td>${{escHtml(srcDiv)}}</td><td>${{st}}</td></tr>`;
  }}).filter(Boolean).join('');
  if (!rows) return '';
  return `<div class="ins-row"><div class="ins-k">Operating Modes (DVFS)</div>`
    + `<table class="dvfs-tbl"><thead><tr><th>Mode</th><th>Volt</th><th>Freq</th><th>Src/Div</th><th>Status</th></tr></thead><tbody>${{rows}}</tbody></table></div>`;
}}
function selectNode(id) {{
  restoreActiveEdges();
  const anc = collectReach(id, parentsMap), desc = collectReach(id, childrenMap);
  document.querySelectorAll('.crg-node').forEach(el => {{
    const nid = el.dataset.id;
    el.classList.remove('dimmed', 'selected', 'anc', 'desc');
    if (nid === id) el.classList.add('selected');
    else if (anc.has(nid)) el.classList.add('anc');
    else if (desc.has(nid)) el.classList.add('desc');
    else el.classList.add('dimmed');
  }});
  const activeKeys = new Set();
  document.querySelectorAll('.crg-edge').forEach(el => {{
    const s = el.dataset.src, d = el.dataset.dst;
    el.classList.remove('dimmed', 'hl-up', 'hl-down');
    if ((anc.has(s) || s === id) && (anc.has(d) || d === id) && d !== s) {{
      el.classList.add('hl-up');
      activeKeys.add(s + '\\0' + d);
    }} else if ((desc.has(s) || s === id) && (desc.has(d) || d === id) && d !== s) {{
      el.classList.add('hl-down');
      activeKeys.add(s + '\\0' + d);
    }}
  }});
  elevateActiveEdges(activeKeys);
  const m = META[id] || {{}};
  insTitle.textContent = m['Signal'] || id;
  insBody.innerHTML = Object.entries(m).map(([k, v]) =>
    `<div class="ins-row"><div class="ins-k">${{escHtml(k)}}</div><div class="ins-v">${{escHtml(v || '-')}}</div></div>`
  ).join('') + buildDvfsInspectorHtml(id);
  inspector.classList.add('open');
}}
function applyDvfsMode(modeName) {{
  document.querySelectorAll('.max-only').forEach(el => el.style.display = modeName === '__MAX__' ? '' : 'none');
  document.querySelectorAll('.mchip').forEach(b => b.classList.toggle('active', b.dataset.mode === modeName));
  if (modeName === '__MAX__' || !MODES_DATA.length) {{
    document.querySelectorAll('.crg-node').forEach(el => {{
      el.classList.remove('dvfs-off');
      const subEl = el.querySelector('.node-sub');
      if (subEl && subEl.dataset.defaultSub !== undefined) subEl.textContent = subEl.dataset.defaultSub;
    }});
    document.querySelectorAll('.crg-edge, .crg-edge-halo').forEach(el => el.classList.remove('dvfs-pruned'));
    if (dvfsSubMap) dvfsSubMap.innerHTML = '';
    return;
  }}
  const dm = MODES_DATA.find(x => x.name === modeName);
  if (!dm) return;
  const nmap = dm.nodes || {{}};
  document.querySelectorAll('.crg-node').forEach(el => {{
    const nd = nmap[el.dataset.id];
    const subEl = el.querySelector('.node-sub');
    if (!nd) {{
      el.classList.remove('dvfs-off');
      if (subEl && subEl.dataset.defaultSub !== undefined) subEl.textContent = subEl.dataset.defaultSub;
      return;
    }}
    el.classList.toggle('dvfs-off', !!nd.off);
    if (subEl) {{
      const sTxt = nd.subtitle || subEl.dataset.defaultSub || '';
      subEl.textContent = sTxt.length > 31 ? sTxt.slice(0, 29) + '…' : sTxt;
    }}
  }});
  const prunedKeys = new Set();
  document.querySelectorAll('.crg-edge').forEach(el => {{
    const s = el.dataset.src, d = el.dataset.dst;
    const dstNd = nmap[d], srcNd = nmap[s];
    let pruned = false;
    if (dstNd) {{
      if (dstNd.off) pruned = true;
      else if (Array.isArray(dstNd.active_parents) && dstNd.active_parents.length > 0 && !dstNd.active_parents.includes(s)) {{
        pruned = true;
      }}
    }}
    if (srcNd && srcNd.off) pruned = true;
    el.classList.toggle('dvfs-pruned', pruned);
    if (pruned) prunedKeys.add(s + '\\0' + d);
  }});
  document.querySelectorAll('.crg-edge-halo').forEach(el => {{
    el.classList.toggle('dvfs-pruned', prunedKeys.has((el.dataset.src || '') + '\\0' + (el.dataset.dst || '')));
  }});
  if (dvfsSubMap) {{
    const subs = dm.sub_summary || [];
    dvfsSubMap.innerHTML = subs.map(s =>
      `<span class="submap-pill ${{s.inherited ? 'inh' : ''}}">${{escHtml(s.crg)}}: ${{escHtml(s.mode)}}${{s.mv ? ' (' + s.mv + 'mV)' : ''}}${{s.inherited ? ' [inh]' : ''}}</span>`
    ).join('');
  }}
}}
document.querySelectorAll('.mchip').forEach(btn => {{
  btn.addEventListener('click', () => applyDvfsMode(btn.dataset.mode));
}});
document.querySelectorAll('.crg-node').forEach(el => {{
  el.addEventListener('click', (e) => {{ e.stopPropagation(); selectNode(el.dataset.id); }});
}});
searchInput.addEventListener('input', () => {{
  const q = searchInput.value.trim().toLowerCase();
  if (!q) {{ clearHighlight(); return; }}
  restoreActiveEdges();
  const matched = new Set();
  Object.entries(META).forEach(([id, m]) => {{
    if ((id + ' ' + Object.values(m).join(' ')).toLowerCase().includes(q)) matched.add(id);
  }});
  document.querySelectorAll('.crg-node').forEach(el => {{
    el.classList.remove('selected', 'anc', 'desc');
    el.classList.toggle('dimmed', !matched.has(el.dataset.id));
    if (matched.has(el.dataset.id)) el.classList.add('selected');
  }});
  elevateActiveEdges(new Set());
}});
document.querySelectorAll('.chip').forEach(btn => {{
  btn.addEventListener('click', () => {{
    document.querySelectorAll('.chip').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    const sub = btn.dataset.subsys;
    if (sub === 'ALL') {{ clearHighlight(); return; }}
    restoreActiveEdges();
    const keep = new Set();
    document.querySelectorAll('.crg-node').forEach(el => {{
      if (el.dataset.subsys === sub) {{
        keep.add(el.dataset.id);
        collectReach(el.dataset.id, parentsMap).forEach(a => keep.add(a));
      }}
    }});
    document.querySelectorAll('.crg-node').forEach(el => {{
      el.classList.remove('selected', 'anc', 'desc');
      el.classList.toggle('dimmed', !keep.has(el.dataset.id));
    }});
    const activeKeys = new Set();
    document.querySelectorAll('.crg-edge').forEach(el => {{
      if (keep.has(el.dataset.src) && keep.has(el.dataset.dst)) activeKeys.add(el.dataset.src + '\\0' + el.dataset.dst);
    }});
    elevateActiveEdges(activeKeys);
  }});
}});
document.querySelectorAll('.dchip').forEach(btn => {{
  btn.addEventListener('click', () => {{
    document.querySelectorAll('.dchip').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    const dom = btn.dataset.domain;
    if (dom === 'ALL') {{ clearHighlight(); return; }}
    restoreActiveEdges();
    const keep = new Set();
    document.querySelectorAll('.crg-node').forEach(el => {{
      const hit = (dom === '__GEN_ONLY__')
        ? (el.dataset.gen === '1')
        : ((el.dataset.domains || '').split(',').includes(dom));
      if (hit) keep.add(el.dataset.id);
    }});
    document.querySelectorAll('.crg-node').forEach(el => {{
      el.classList.remove('selected', 'anc', 'desc');
      el.classList.toggle('dimmed', !keep.has(el.dataset.id));
      if (keep.has(el.dataset.id)) el.classList.add('selected');
    }});
    const activeKeys = new Set();
    document.querySelectorAll('.crg-edge').forEach(el => {{
      if (keep.has(el.dataset.src) && keep.has(el.dataset.dst)) activeKeys.add(el.dataset.src + '\\0' + el.dataset.dst);
    }});
    elevateActiveEdges(activeKeys);
  }});
}});
document.getElementById('btnCsrOverlay').onclick = (e) => {{
  const on = document.body.classList.toggle('show-csr-overlay');
  e.currentTarget.classList.toggle('primary', on);
}};
document.getElementById('btnZoomIn').onclick = () => {{ scale = Math.min(scale * 1.2, 3.0); applyTransform(); }};
document.getElementById('btnZoomOut').onclick = () => {{ scale = Math.max(scale * 0.83, minScale); applyTransform(); }};
document.getElementById('btnFit').onclick = fitToScreen;
document.getElementById('btnReset').onclick = () => {{
  searchInput.value = '';
  document.querySelectorAll('.chip').forEach(b => b.classList.toggle('active', b.dataset.subsys === 'ALL'));
  document.querySelectorAll('.dchip').forEach(b => b.classList.toggle('active', b.dataset.domain === 'ALL'));
  clearHighlight();
  applyDvfsMode('__MAX__');
}};
document.getElementById('btnCloseIns').onclick = clearHighlight;
document.getElementById('btnDownload').onclick = () => {{
  const blob = new Blob([svgEl.outerHTML], {{ type: 'image/svg+xml;charset=utf-8' }});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
  a.download = {json.dumps(lg.title.lower().replace(" ", "_") + ".svg").replace("<", chr(92) + "u003c")}; a.click();
}};
window.addEventListener('load', fitToScreen);
window.addEventListener('resize', fitToScreen);
</script>
</body>
</html>
"""


def _render_drawio_xml(lg: LayoutGraph) -> str:
    dom_colors = (lg.summary_panel or {}).get("domain_colors", {})
    cells: list[str] = [
        '<mxCell id="0"/>',
        '<mxCell id="1" parent="0"/>',
    ]
    cid = 2

    if lg.summary_panel is not None:
        sp = lg.summary_panel
        lx, ly, lw, lh = sp["x"], sp["y"], sp["w"], sp["h"]
        dom_str = "  |  ".join(f"{d} ({len(cs)})" for d, cs in sp["async_groups"].items())
        dvfs_line = ""
        if lg.active_mode_banner:
            dvfs_line = f"<br/><b>{xml_esc(lg.active_mode_banner)}</b>"
        elif lg.dvfs_modes:
            m_str = "  |  ".join(f"{dm['name']} ({dm['voltage_mv']}mV)" for dm in lg.dvfs_modes)
            dvfs_line = f"<br/><b>Operating Modes (DVFS):</b> {xml_esc(m_str)}"
        legend_html = (
            f"<b>&#9670; create_clock ({len(sp['primary_clks'])})</b>  &bull;  "
            f"<b>&#9679; create_generated_clock ({sp['gen_clks']} / {sp['gen_anchors']} anchors)</b>  &bull;  "
            "Same Color Wire/Border = SYNC  |  Diff Color = ASYNC  |  Amber = PHYS-EXCL (MUX)  |  "
            "&times; = Pruned Backup  |  ASYNC = Async Split<br/>"
            f"<b>Async Domains (CRG_ASYNC_GRP):</b> {xml_esc(dom_str)}{dvfs_line}"
        )
        val_attr = xml_esc(legend_html, {'"': "&quot;"})
        l_style = (
            "rounded=1;whiteSpace=wrap;html=1;fillColor=#F8FAFC;strokeColor=#CBD5E1;strokeWidth=1.3;"
            "verticalAlign=middle;align=left;spacingLeft=12;fontSize=10;fontColor=#1E293B;"
        )
        cells.append(
            f'<mxCell id="{cid}" value="{val_attr}" style="{l_style}" vertex="1" parent="1">'
            f'<mxGeometry x="{lx:.0f}" y="{ly:.0f}" width="{lw:.0f}" height="{lh:.0f}" as="geometry"/>'
            "</mxCell>"
        )
        cid += 1

    for lane in lg.lanes:
        lid = str(cid)
        cid += 1
        style = (
            f"rounded=1;whiteSpace=wrap;html=1;fillColor={lane.fill};"
            f"strokeColor={lane.border};dashed=1;dashPattern=4 3;strokeWidth=1.5;"
            f"verticalAlign=top;align=left;spacingLeft=10;spacingTop=6;"
            f"fontStyle=1;fontSize=12;fontColor={lane.text_color};"
        )
        cells.append(
            f'<mxCell id="{lid}" value="{xml_esc(lane.subsystem)}" style="{style}" vertex="1" parent="1">'
            f'<mxGeometry x="{lane.x:.0f}" y="{lane.y:.0f}" width="{lane.w:.0f}" height="{lane.h:.0f}" as="geometry"/>'
            "</mxCell>"
        )

    for sb in lg.sync_boxes:
        sbid = str(cid)
        cid += 1
        sb_style = (
            "rounded=1;whiteSpace=wrap;html=1;fillColor=#ECFEFF;opacity=55;"
            "strokeColor=#0891B2;dashed=1;dashPattern=5 3;strokeWidth=1.5;"
            "verticalAlign=top;align=left;spacingLeft=8;spacingTop=3;"
            "fontStyle=1;fontSize=9;fontColor=#155E75;"
        )
        cells.append(
            f'<mxCell id="{sbid}" value="{xml_esc(sb.label)}" style="{sb_style}" vertex="1" parent="1">'
            f'<mxGeometry x="{sb.x:.0f}" y="{sb.y:.0f}" width="{sb.w:.0f}" height="{sb.h:.0f}" as="geometry"/>'
            "</mxCell>"
        )

    node_id_map: dict[str, str] = {}
    for nid, node in lg.nodes.items():
        mx_id = str(cid)
        cid += 1
        node_id_map[nid] = mx_id
        bg, border, accent, _ = CELL_STYLES.get(node.kind, ("#FFFFFF", "#64748B", "#475569", node.kind))
        if lg.kind == "clock" and node.domain_list and not node.is_dark:
            if len(node.domain_list) == 1:
                _, _, _, border = dom_colors.get(node.domain_list[0], ("#F1F5F9", "#94A3B8", "#334155", border))
            else:
                border = "#D97706"
        fg = "#F8FAFC" if node.is_dark else "#0F172A"
        sub_fg = "#CBD5E1" if node.is_dark else "#475569"
        pin_sym = (
            "&#9670; " if node.clk_gen_pill.startswith("PRI")
            else ("&#9679; " if node.clk_gen_pill else "")
        )
        csr_tag = f" [{node.csr_badge}]" if node.csr_badge else (" [CSR]" if node.sw_ctrl else "")
        dvfs_tag = " [OFF]" if node.is_mode_off else (f" [DVFS: {node.dvfs_badge}]" if node.dvfs_badge else "")
        tags = (
            f"[{node.badge}]"
            + (f" [{node.clk_gen_pill}]" if node.clk_gen_pill else "")
            + (f" [{node.domain_label}]" if node.domain_label else "")
            + (f" [{node.extra_pill}]" if node.extra_pill else "")
            + (" [CBC]" if node.has_cbc else "")
            + csr_tag
            + dvfs_tag
            + (" [OUT]" if node.export_port else "")
        )
        gen_line = (
            f'<br/><font style="font-size:9px" color="{"#93C5FD" if node.is_dark else "#0369A1"}">'
            f'<b>{"clk" if node.clk_gen_pill.startswith("PRI") else "gen"}: {xml_esc(node.clk_gen_names)}</b></font>'
            if node.clk_gen_names
            else ""
        )
        label = (
            f"<b>{pin_sym}{xml_esc(node.title)}</b><br/>"
            f'<font style="font-size:10px" color="{sub_fg}">{xml_esc(node.subtitle)}</font>'
            f"{gen_line}<br/>"
            f'<font style="font-size:9px" color="{accent}"><b>{xml_esc(tags)}</b></font>'
        )
        val_attr = xml_esc(label, {'"': "&quot;"})
        style = (
            f"rounded=1;whiteSpace=wrap;html=1;fillColor={bg};strokeColor={border};"
            f"strokeWidth=2.0;fontColor={fg};fontSize=11;shadow=1;"
        )
        cells.append(
            f'<mxCell id="{mx_id}" value="{val_attr}" style="{style}" vertex="1" parent="1">'
            f'<mxGeometry x="{node.x:.0f}" y="{node.y:.0f}" width="{node.w:.0f}" height="{node.h:.0f}" as="geometry"/>'
            "</mxCell>"
        )

    routed_edges = _route_all_edges(lg)
    for e, pts, entry_frac in routed_edges:
        eid = str(cid)
        cid += 1
        e_val = ""
        if lg.kind == "clock" and e.pruned:
            col, dash, sw = "#CBD5E1", "dashed=1;dashPattern=4 4;", "1.3"
            e_val = "x"
        elif lg.kind == "clock" and e.style == "ref_clk":
            col, dash, sw = "#7C3AED", "dashed=1;dashPattern=3 3;", "1.4"
        elif lg.kind == "clock" and e.color:
            col = e.color
            dash = "dashed=1;dashPattern=6 3;" if e.style == "cross_crg" else ""
            sw = "2.2" if e.domain_key == "__MULTI__" else "1.8"
            if e.async_split:
                e_val = "ASYNC"
        elif e.style == "cross_crg":
            col, dash, sw = "#2D6A7B", "dashed=1;dashPattern=6 3;", "1.5"
        elif e.style == "ref_clk":
            col, dash, sw = "#5B4B7A", "dashed=1;dashPattern=3 3;", "1.5"
        else:
            col, dash, sw = "#64748B", "", "1.5"
        e_style = (
            f"edgeStyle=orthogonalEdgeStyle;rounded=1;orthogonalLoop=1;jettySize=auto;{dash}"
            f"html=1;strokeColor={col};strokeWidth={sw};endArrow=block;endFill=1;jumpStyle=gap;jumpSize=7;"
            f"fontSize=8;fontStyle=1;fontColor=#DC2626;labelBackgroundColor=#FEF2F2;"
            f"exitX=1;exitY=0.5;exitDx=0;exitDy=0;entryX=0;entryY={entry_frac:.3f};entryDx=0;entryDy=0;"
        )
        # Export interior orthogonal waypoints so Draw.io preserves our wide, collision-free tracks!
        inner_pts = pts[1:-1]
        if inner_pts:
            pts_xml = "".join(f'<mxPoint x="{px:.0f}" y="{py:.0f}"/>' for px, py in inner_pts)
            geom_xml = f'<mxGeometry relative="1" as="geometry"><Array as="points">{pts_xml}</Array></mxGeometry>'
        else:
            geom_xml = '<mxGeometry relative="1" as="geometry"/>'
        val_part = f' value="{xml_esc(e_val)}"' if e_val else ""
        cells.append(
            f'<mxCell id="{eid}"{val_part} style="{e_style}" edge="1" parent="1" '
            f'source="{node_id_map[e.src]}" target="{node_id_map[e.dst]}">'
            f"{geom_xml}"
            "</mxCell>"
        )

    body = "\n        ".join(cells)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<mxfile host="soc_crg" modified="2026-01-01T00:00:00.000Z" agent="soc_crg_gen" version="24.0.0">\n'
        f'  <diagram id="{xml_esc(lg.kind)}_tree" name="{xml_esc(lg.title)}">\n'
        f'    <mxGraphModel dx="1400" dy="900" grid="1" gridSize="10" guides="1" tooltips="1" '
        f'connect="1" arrows="1" fold="1" page="1" pageScale="1" '
        f'pageWidth="{lg.width:.0f}" pageHeight="{lg.height:.0f}" background="#FFFFFF">\n'
        "      <root>\n"
        f"        {body}\n"
        "      </root>\n"
        "    </mxGraphModel>\n"
        "  </diagram>\n"
        "</mxfile>\n"
    )


def _format_domain_pill(doms: list[str]) -> tuple[str, str]:
    if not doms:
        return ("", "")
    if len(doms) == 1:
        return (doms[0], doms[0])
    short = "|".join(d[4:] if d.startswith("dom_") else d for d in doms)
    return (short, "__MULTI__")


def _build_clock_summary(
    crgs: list[AnalyzedCrg],
    lineages_by_mod: dict[str, dict[str, list[_SdcLineage]]],
    full_chip_mode: bool,
    extra_primary: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Build exact SDC clock-generation & sync/async summary matching *_func.sdc."""
    primary_clks: list[str] = []
    gen_anchors = 0
    gen_clks = 0
    async_groups: dict[str, list[str]] = defaultdict(list)

    for p_clk_name, p_dom in extra_primary or []:
        if p_clk_name not in primary_clks:
            primary_clks.append(p_clk_name)
        if p_clk_name not in async_groups[p_dom]:
            async_groups[p_dom].append(p_clk_name)

    for c in crgs:
        mod = c.spec.config.crg_id
        lins = lineages_by_mod[mod]
        for s in c.spec.clk_sources:
            if s.src_type == "SCAN":
                continue
            if full_chip_mode and s.src_type == "TOP_IN":
                continue
            s_lin = lins[s.name][0] if (s.name in lins and lins[s.name]) else None
            p_clk_name = s_lin.sdc_clk_name if s_lin else s.name
            p_dom = s_lin.async_group if s_lin else s.async_group
            if p_clk_name not in primary_clks:
                primary_clks.append(p_clk_name)
            if p_clk_name not in async_groups[p_dom]:
                async_groups[p_dom].append(p_clk_name)

        for cname in c.clk_topo_order:
            n = c.clk_nodes_map[cname]
            is_gen = (
                n.cell_type in {"DIV", "SYNC_DIV", "INV"}
                or (n.cell_type in {"MUX", "GF_MUX"} and _resolve_mux_sta_policy(c, n, lins)[0] != "LOCK")
            )
            if is_gen:
                gen_anchors += 1
                for lin in lins[cname]:
                    gen_clks += 1
                    if lin.sdc_clk_name not in async_groups[lin.async_group]:
                        async_groups[lin.async_group].append(lin.sdc_clk_name)

    domain_colors: dict[str, tuple[str, str, str, str]] = {}
    for idx, dom in enumerate(async_groups.keys()):
        domain_colors[dom] = DOMAIN_PALETTE[idx % len(DOMAIN_PALETTE)]
    domain_colors["__MULTI__"] = ("#FEF3C7", "#D97706", "#92400E", "#D97706")

    return {
        "primary_clks": primary_clks,
        "gen_anchors": gen_anchors,
        "gen_clks": gen_clks,
        "async_groups": dict(async_groups),
        "domain_colors": domain_colors,
    }


def _base_addr_int(crg: AnalyzedCrg) -> int:
    return int(crg.spec.config.apb_base_addr.replace("_", ""), 0)


def _fmt_addr(base: int, off: int) -> str:
    return f"0x{base + off:08X} (+0x{off:03X})"


def _find_fields(crg: AnalyzedCrg, *, target: str, kinds: set[str] | None = None) -> list[tuple[RegDef, RegField]]:
    res: list[tuple[RegDef, RegField]] = []
    for r in crg.registers:
        for f in r.fields:
            if f.target_node == target and (kinds is None or f.kind in kinds):
                res.append((r, f))
    return res


def _build_src_csr_detail(crg: AnalyzedCrg, src_name: str, is_reset: bool = False) -> dict[str, str]:
    base = _base_addr_int(crg)
    if not is_reset:
        lock_hits = _find_fields(crg, target=src_name, kinds={"PLL_LOCK"})
        if lock_hits:
            r, f = lock_hits[0]
            return {
                "ctrl": "None (Hardware PLL Lock Input)",
                "status": f"{r.name}.{f.field_name}[{f.lsb}] @ {_fmt_addr(base, r.offset)} (RO, 1=Locked)",
                "seq": f"Poll {r.name}.{f.field_name} == 1 before switching downstream GF_MUX",
                "badge": "LOCK-RO",
                "overlay": f"{r.name}[{f.lsb}] RO",
            }
        return {"ctrl": "None", "status": "-", "seq": "-", "badge": "", "overlay": ""}

    # Reset source: RST_MASK / RST_CAUSE / RST_CAUSE_CLR
    mask_hits = _find_fields(crg, target=src_name, kinds={"RST_MASK"})
    cause_hits = _find_fields(crg, target=src_name, kinds={"RST_CAUSE_RO"})
    clr_hits = _find_fields(crg, target=src_name, kinds={"RST_CAUSE_CLR"})
    ctrls: list[str] = []
    stats: list[str] = []
    seqs: list[str] = []
    badges: list[str] = []
    overlay = ""
    if mask_hits:
        r, f = mask_hits[0]
        ctrls.append(f"{r.name}.{f.field_name}[{f.lsb}] @ {_fmt_addr(base, r.offset)} (RW, 1=Mask, reset={f.reset_val})")
        seqs.append(f"Write {r.name}.{f.field_name}=1 to mask during bring-up/debug (0=unmask)")
        badges.append("MASK")
        overlay = f"{r.name}[{f.lsb}]"
    if cause_hits:
        r, f = cause_hits[0]
        stats.append(f"{r.name}.{f.field_name}[{f.lsb}] @ {_fmt_addr(base, r.offset)} (RO, cold-POR sticky)")
        badges.append("CAUSE")
        if not overlay:
            overlay = f"{r.name}[{f.lsb}]"
    if clr_hits:
        r, f = clr_hits[0]
        ctrls.append(f"{r.name}.{f.field_name}[{f.lsb}] @ {_fmt_addr(base, r.offset)} (W1P clear)")
        cause_ref = f"{cause_hits[0][0].name}.{cause_hits[0][1].field_name}" if cause_hits else "RST_CAUSE"
        seqs.append(f"Read {cause_ref} then write 1 to {r.name}.{f.field_name} to clear")
    return {
        "ctrl": "\n".join(ctrls) if ctrls else "None",
        "status": "\n".join(stats) if stats else "-",
        "seq": "\n".join(f"{i}) {s}" for i, s in enumerate(seqs, 1)) if seqs else "-",
        "badge": "/".join(badges) if badges else "",
        "overlay": overlay,
    }


def _build_clk_csr_detail(crg: AnalyzedCrg, cname: str) -> dict[str, str]:
    n = crg.clk_nodes_map[cname]
    pub = n.channel_name or cname
    base = _base_addr_int(crg)
    cb = crg.cbc_by_clk.get(cname)

    if n.cell_type == "ICG":
        icg_hits = _find_fields(crg, target=cname, kinds={"ICG_EN"})
        if not icg_hits:
            if n.hw_cg:
                return {
                    "ctrl": f"HW-only gate (hw_clk_req_{pub})",
                    "status": "-",
                    "seq": f"Assert hw_clk_req_{pub}=1 to enable clock",
                    "badge": "HW-CG",
                    "overlay": f"hw_clk_req_{pub}",
                }
            return {"ctrl": "Static / Hardwired", "status": "-", "seq": "-", "badge": "", "overlay": ""}
        r, f = icg_hits[0]
        en_stat_hits = _find_fields(crg, target=cname, kinds={"CLK_EN_STAT"})
        hw_s = f" OR hw_clk_req_{pub}" if n.hw_cg else ""
        ctrl_lines = [
            f"{r.name}.{f.field_name}[{f.lsb}] @ {_fmt_addr(base, r.offset)} "
            f"(SET +0x{r.offset+4:03X} write 1<<{f.lsb} to enable, CLR +0x{r.offset+8:03X} write 1<<{f.lsb} to gate, reset={f.reset_val}){hw_s}"
        ]
        stat_lines = []
        if en_stat_hits:
            esr, esf = en_stat_hits[0]
            stat_lines.append(
                f"{esr.name}.{esf.field_name}[{esf.lsb}] @ {_fmt_addr(base, esr.offset)} (RO, 1-cycle settled clock-enable status)"
            )
        else:
            stat_lines.append(f"Read {r.name}.{f.field_name}[{f.lsb}] (RW)")
        if cb is not None:
            rst_hits = _find_fields(crg, target=cb.rst_node, kinds={"SW_RST_N"})
            cbc_hits = _find_fields(crg, target=cb.rst_node, kinds={"CBC_BUSY"})
            cbc_behavior = (
                "forces clock ON during reset hold for sync-reset IP then parks OFF"
                if cb.sync_rst_ip
                else "forces clock OFF before reset assert/release"
            )
            if rst_hits:
                rr, rf = rst_hits[0]
                ctrl_lines.append(
                    f"Paired CBC reset {rr.name}.{rf.field_name}[{rf.lsb}] @ {_fmt_addr(base, rr.offset)} "
                    f"(SET +0x{rr.offset+4:03X}, CLR +0x{rr.offset+8:03X}) via u_cbc_{cb.rst_node} ({cb.rst_mode}: {cbc_behavior})"
                )
            if cbc_hits:
                cr, cf = cbc_hits[0]
                cbc_stat = f"{cr.name}.{cf.field_name}[{cf.lsb}] @ {_fmt_addr(base, cr.offset)} (RO, 1=CBC FSM Busy)"
                stat_lines = ([cbc_stat] + stat_lines) if en_stat_hits else [cbc_stat]
            poll_en = (
                f"\n4) Poll {en_stat_hits[0][0].name}.{en_stat_hits[0][1].field_name} == 0 (OFF) / 1 (ON)"
                if en_stat_hits
                else ""
            )
            seq = (
                f"1) Enable/gate clock via {r.name}_SET (+0x{r.offset+4:03X}) / _CLR (+0x{r.offset+8:03X}) bit {f.lsb}\n"
                f"2) During paired reset '{cb.rst_node}', u_cbc_{cb.rst_node} ({cb.rst_mode}) sequences clock & reset\n"
                f"3) Poll CBC_STATUS.{cb.rst_node} == 0 after reset assert/release{poll_en}"
            )
            badge = "SW+HW" if n.hw_cg else "EN-SW"
            overlay = f"{r.name}[{f.lsb}] SET/CLR"
        else:
            if en_stat_hits:
                esr, esf = en_stat_hits[0]
                seq = (
                    f"1) Write 1<<{f.lsb} to {r.name}_SET (+0x{r.offset+4:03X}) -> poll {esr.name}.{esf.field_name} == 1\n"
                    f"2) Write 1<<{f.lsb} to {r.name}_CLR (+0x{r.offset+8:03X}) -> poll {esr.name}.{esf.field_name} == 0 (settled OFF)"
                )
            else:
                seq = (
                    f"1) Write 1<<{f.lsb} to {r.name}_SET (+0x{r.offset+4:03X}) to enable\n"
                    f"2) Write 1<<{f.lsb} to {r.name}_CLR (+0x{r.offset+8:03X}) to gate OFF"
                )
            badge = "SW+HW" if n.hw_cg else "EN-SW"
            overlay = f"{r.name}[{f.lsb}] SET/CLR"
        return {
            "ctrl": "\n".join(ctrl_lines),
            "status": "\n".join(stat_lines),
            "seq": seq,
            "badge": badge,
            "overlay": overlay,
        }

    if n.cell_type in {"MUX", "GF_MUX"}:
        sel_hits = _find_fields(crg, target=cname, kinds={"MUX_SEL"})
        act_hits = _find_fields(crg, target=cname, kinds={"MUX_ACT"})
        bsy_hits = _find_fields(crg, target=cname, kinds={"MUX_BUSY"})
        if not sel_hits:
            return {"ctrl": "Static / Hardwired", "status": "-", "seq": "-", "badge": "", "overlay": ""}
        sr, sf = sel_hits[0]
        idx_tbl = ", ".join(f"{i}:{p}" for i, p in enumerate(n.parents))
        ctrl = f"{sr.name}.{sf.field_name}[{sf.msb}:{sf.lsb}] @ {_fmt_addr(base, sr.offset)} (reset={sf.reset_val}; {idx_tbl})"
        stat_parts: list[str] = []
        st_reg_name = ""
        if act_hits:
            ar, af = act_hits[0]
            st_reg_name = ar.name
            stat_parts.append(f"{ar.name}.{af.field_name}[{af.msb}:{af.lsb}]")
        if bsy_hits:
            br, bf = bsy_hits[0]
            st_reg_name = st_reg_name or br.name
            stat_parts.append(f".{bf.field_name}[{bf.lsb}] @ {_fmt_addr(base, br.offset)} (RO)")
        elif act_hits:
            stat_parts.append(f"@ {_fmt_addr(base, act_hits[0][0].offset)} (RO)")
        stat = " & ".join(stat_parts) if stat_parts else "-"
        poll_ref = f"{st_reg_name}.switch_busy==0" if st_reg_name else "switch complete"
        seq = (
            f"1) Confirm target PLL_STATUS lock == 1\n"
            f"2) Write {sr.name}.{sf.field_name} ({idx_tbl})\n"
            f"3) Poll {poll_ref}"
        )
        return {
            "ctrl": ctrl,
            "status": stat,
            "seq": seq,
            "badge": "SEL",
            "overlay": f"{sr.name} +0x{sr.offset:03X}",
        }

    if n.cell_type == "SYNC_DIV":
        div_hits = _find_fields(crg, target=cname, kinds={"DIV_RATIO"})
        icg_hits = _find_fields(crg, target=cname, kinds={"ICG_EN"})
        en_stat_hits = _find_fields(crg, target=cname, kinds={"CLK_EN_STAT"})
        sg_info = crg.sync_div_by_clk.get(cname)
        ctrl_lines = []
        stat_lines = []
        grp_rname = ""
        if div_hits:
            dr, df = div_hits[0]
            ctrl_lines.append(
                f"{dr.name}.{df.field_name}[{df.msb}:{df.lsb}] @ {_fmt_addr(base, dr.offset)} "
                f"(range [{n.div_min}..{n.div_max}], def={n.div_default})"
            )
        if icg_hits:
            ir, inf = icg_hits[0]
            ctrl_lines.append(
                f"{ir.name}.{inf.field_name}[{inf.lsb}] @ {_fmt_addr(base, ir.offset)} "
                f"(SET +0x{ir.offset+4:03X}, CLR +0x{ir.offset+8:03X}, reset={inf.reset_val})"
            )
        if en_stat_hits:
            esr, esf = en_stat_hits[0]
            stat_lines.append(
                f"{esr.name}.{esf.field_name}[{esf.lsb}] @ {_fmt_addr(base, esr.offset)} (RO, 1-cycle settled clock-enable status)"
            )
        if sg_info is not None:
            grp, _ = sg_info
            upd_hits = _find_fields(crg, target=grp.group_name, kinds={"SYNC_DIV_UPD"})
            bsy_hits = _find_fields(crg, target=grp.group_name, kinds={"SYNC_DIV_BUSY"})
            if upd_hits:
                ur, uf = upd_hits[0]
                grp_rname = ur.name
                ctrl_lines.append(
                    f"Group Trigger {ur.name}.{uf.field_name}[{uf.lsb}] @ {_fmt_addr(base, ur.offset)} (W1P atomic LCM phase update)"
                )
            if bsy_hits:
                br, bf = bsy_hits[0]
                grp_rname = grp_rname or br.name
                stat_lines.append(f"{br.name}.{bf.field_name}[{bf.lsb}] @ {_fmt_addr(base, br.offset)} (RO, 1=Group Busy)")
        if not ctrl_lines:
            return {"ctrl": "Static / Fixed SYNC_DIV", "status": "-", "seq": "-", "badge": "", "overlay": ""}
        if grp_rname:
            seq = (
                f"1) Write CLK_DIV_* for all members of group '{n.sync_group}'\n"
                f"2) Write 1 to {grp_rname}.sync_update\n"
                f"3) Poll {grp_rname}.grp_busy == 0"
            )
        elif icg_hits:
            ir, inf = icg_hits[0]
            poll_s = (
                f"\n2) Poll {en_stat_hits[0][0].name}.{en_stat_hits[0][1].field_name} == 0 (OFF) / 1 (ON)"
                if en_stat_hits
                else ""
            )
            seq = f"1) Control enable via {ir.name}_SET/_CLR bit {inf.lsb}{poll_s}"
        else:
            seq = "-"
        ov = f"{div_hits[0][0].name} +0x{div_hits[0][0].offset:03X}" if div_hits else f"{icg_hits[0][0].name}[{icg_hits[0][1].lsb}]"
        return {
            "ctrl": "\n".join(ctrl_lines),
            "status": "\n".join(stat_lines) if stat_lines else "-",
            "seq": seq,
            "badge": "S-DIV",
            "overlay": ov,
        }

    if n.cell_type in {"DIV", "CLKEN"}:
        div_hits = _find_fields(crg, target=cname, kinds={"DIV_RATIO"})
        cur_hits = _find_fields(crg, target=cname, kinds={"DIV_CURR"})
        bsy_hits = _find_fields(crg, target=cname, kinds={"DIV_BUSY"})
        icg_hits = _find_fields(crg, target=cname, kinds={"ICG_EN"})
        en_stat_hits = _find_fields(crg, target=cname, kinds={"CLK_EN_STAT"})
        ctrl_lines = []
        stat_lines = []
        if div_hits:
            dr, df = div_hits[0]
            ctrl_lines.append(
                f"{dr.name}.{df.field_name}[{df.msb}:{df.lsb}] @ {_fmt_addr(base, dr.offset)} "
                f"(range [{n.div_min}..{n.div_max}], def={n.div_default}; write triggers swmod 2-Phase CDC)"
            )
        if icg_hits:
            ir, inf = icg_hits[0]
            ctrl_lines.append(
                f"{ir.name}.{inf.field_name}[{inf.lsb}] @ {_fmt_addr(base, ir.offset)} "
                f"(SET +0x{ir.offset+4:03X}, CLR +0x{ir.offset+8:03X}, reset={inf.reset_val})"
            )
        if en_stat_hits:
            esr, esf = en_stat_hits[0]
            stat_lines.append(
                f"{esr.name}.{esf.field_name}[{esf.lsb}] @ {_fmt_addr(base, esr.offset)} (RO, 1-cycle settled clock-enable status)"
            )
        st_name = ""
        if cur_hits and bsy_hits:
            cr_, cf_ = cur_hits[0]
            br_, bf_ = bsy_hits[0]
            st_name = cr_.name
            stat_lines.append(
                f"{cr_.name}.{cf_.field_name}[{cf_.msb}:{cf_.lsb}] & .{bf_.field_name}[{bf_.lsb}] @ {_fmt_addr(base, cr_.offset)} (RO)"
            )
        elif bsy_hits:
            br_, bf_ = bsy_hits[0]
            st_name = br_.name
            stat_lines.append(f"{br_.name}.{bf_.field_name}[{bf_.lsb}] @ {_fmt_addr(base, br_.offset)} (RO)")
        if not ctrl_lines:
            return {"ctrl": "Static / Fixed Divider", "status": "-", "seq": "-", "badge": "", "overlay": ""}
        if div_hits:
            dr, df = div_hits[0]
            poll_s = f"Poll {st_name}.div_busy == 0 & verify div_curr" if st_name else "Wait for ratio update"
            seq = f"1) Write {dr.name}.{df.field_name}\n2) {poll_s}"
            ov = f"{dr.name} +0x{dr.offset:03X}"
        else:
            ir, inf = icg_hits[0]
            poll_s = (
                f"\n2) Poll {en_stat_hits[0][0].name}.{en_stat_hits[0][1].field_name} == 0 (OFF) / 1 (ON)"
                if en_stat_hits
                else ""
            )
            seq = f"1) Enable/gate via {ir.name}_SET (+0x{ir.offset+4:03X}) / _CLR (+0x{ir.offset+8:03X}) bit {inf.lsb}{poll_s}"
            ov = f"{ir.name}[{inf.lsb}] SET/CLR"
        badge = "CKEN" if n.cell_type == "CLKEN" else "DIV"
        return {
            "ctrl": "\n".join(ctrl_lines),
            "status": "\n".join(stat_lines) if stat_lines else "-",
            "seq": seq,
            "badge": badge,
            "overlay": ov,
        }

    return {"ctrl": "Static / Hardwired", "status": "-", "seq": "-", "badge": "", "overlay": ""}


def _build_rst_csr_detail(crg: AnalyzedCrg, rname: str) -> dict[str, str]:
    rn = crg.rst_nodes_map[rname]
    cb = crg.cbc_by_rst.get(rname)
    base = _base_addr_int(crg)
    rst_hits = _find_fields(crg, target=rname, kinds={"SW_RST_N"})
    cbc_hits = _find_fields(crg, target=rname, kinds={"CBC_BUSY"})
    rst_stat_hits = _find_fields(crg, target=rname, kinds={"RST_STAT"})
    if not rst_hits:
        return {"ctrl": "No SW Reset (Hardware Only)", "status": "-", "seq": "-", "badge": "", "overlay": ""}
    r, f = rst_hits[0]
    def_s = "1=Release" if rn.default_deassert else "0=Hold"
    ctrl = (
        f"{r.name}.{f.field_name}[{f.lsb}] @ {_fmt_addr(base, r.offset)} "
        f"(_CLR +0x{r.offset+8:03X} write 1<<{f.lsb} to assert reset, "
        f"_SET +0x{r.offset+4:03X} write 1<<{f.lsb} to release, default={def_s})"
    )
    stat_lines: list[str] = []
    if rst_stat_hits:
        rsr, rsf = rst_stat_hits[0]
        stat_lines.append(
            f"{rsr.name}.{rsf.field_name}[{rsf.lsb}] @ {_fmt_addr(base, rsr.offset)} (RO, 1=Deasserted/Running, 0=In Reset)"
        )
    if cb is not None:
        clk_lbl = ", ".join(
            crg.clk_nodes_map[c].channel_name if c in crg.clk_nodes_map and crg.clk_nodes_map[c].channel_name else c
            for c in cb.gated_clks
        )
        if cbc_hits:
            cr_, cf_ = cbc_hits[0]
            stat_lines.insert(0, f"{cr_.name}.{cf_.field_name}[{cf_.lsb}] @ {_fmt_addr(base, cr_.offset)} (RO, 1=CBC FSM Busy)")
            poll_s = f"{cr_.name}.{cf_.field_name} == 0"
        else:
            if not stat_lines:
                stat_lines.append(f"Read {r.name}.{f.field_name} (RW)")
            poll_s = "CBC FSM idle"
        rs_poll_0 = f" & {rst_stat_hits[0][0].name}.{rst_stat_hits[0][1].field_name} == 0" if rst_stat_hits else ""
        rs_poll_1 = f" & {rst_stat_hits[0][0].name}.{rst_stat_hits[0][1].field_name} == 1" if rst_stat_hits else ""
        seq = (
            f"1) Write 1<<{f.lsb} to {r.name}_CLR (+0x{r.offset+8:03X}) to assert (CBC {cb.rst_mode} coordinates '{clk_lbl}')\n"
            f"2) Poll {poll_s}{rs_poll_0}\n"
            f"3) Write 1<<{f.lsb} to {r.name}_SET (+0x{r.offset+4:03X}) to release & poll {poll_s}{rs_poll_1}"
        )
        return {
            "ctrl": ctrl,
            "status": "\n".join(stat_lines),
            "seq": seq,
            "badge": "CBC-SW",
            "overlay": f"{r.name}[{f.lsb}] CBC",
        }
    if rst_stat_hits:
        rsr, rsf = rst_stat_hits[0]
        seq = (
            f"1) Write 1<<{f.lsb} to {r.name}_CLR (+0x{r.offset+8:03X}) -> poll {rsr.name}.{rsf.field_name} == 0 (In Reset)\n"
            f"2) Write 1<<{f.lsb} to {r.name}_SET (+0x{r.offset+4:03X}) -> poll {rsr.name}.{rsf.field_name} == 1 (Deasserted)"
        )
    else:
        seq = (
            f"1) Write 1<<{f.lsb} to {r.name}_CLR (+0x{r.offset+8:03X}) to assert reset\n"
            f"2) Write 1<<{f.lsb} to {r.name}_SET (+0x{r.offset+4:03X}) to release reset"
        )
    return {
        "ctrl": ctrl,
        "status": "\n".join(stat_lines) if stat_lines else f"Read {r.name}.{f.field_name}[{f.lsb}] (RW)",
        "seq": seq,
        "badge": "RST-SW",
        "overlay": f"{r.name}[{f.lsb}] SET/CLR",
    }


def _fmt_freq_short(f: float) -> str:
    return f"{round(f, 2):g}"


def _build_crg_mode_node_map(
    crg: AnalyzedCrg,
    rm: ResolvedMode,
    id_fn: Any,
    parent_id_fn: Any,
) -> dict[str, dict[str, Any]]:
    """Build per-node DVFS snapshot for one CRG under one ResolvedMode."""
    nodes: dict[str, dict[str, Any]] = {}
    off_set = set(rm.gated_off)
    for s in crg.spec.clk_sources:
        if s.src_type == "SCAN":
            continue
        f = rm.clk_freqs.get(s.name, s.freq_mhz_max)
        is_off = f <= 0.0
        nid = id_fn(s.name)
        if is_off:
            sub = "OFF (Upstream Gated)"
        elif s.name in rm.pll_overrides:
            sub = f"{_fmt_freq_short(f)} MHz (PLL tuned)"
        else:
            sub = f"{_fmt_freq_short(f)} MHz"
        nodes[nid] = {
            "subtitle": sub,
            "freq_mhz": round(f, 3),
            "off": is_off,
            "active_parents": [parent_id_fn(s.ref_clk)] if (s.src_type == "LOCAL_PLL" and s.ref_clk) else [],
            "source": s.name,
            "div": 1,
        }

    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        ch = n.channel_name or cname
        nid = id_fn(cname)
        f = rm.clk_freqs.get(cname, crg.clk_freq_max[cname])
        is_off = (cname in off_set) or (ch in off_set) or (f <= 0.0)
        act_parents: list[str] = []
        act_src = n.parents[0] if n.parents else ""
        eff_div = 1
        if is_off:
            sub = "OFF (Gated)"
            eff_div = 0
            act_src = "OFF"
        elif n.cell_type in {"MUX", "GF_MUX"}:
            if cname in rm.mux_locks:
                sel_i, par = rm.mux_locks[cname]
                act_src = par
                act_parents = [parent_id_fn(par)]
                sub = f"{_fmt_freq_short(f)} MHz (sel={sel_i}:{par})"
            else:
                _, act_idxs, _ = _resolve_mux_sta_policy(crg, n)
                active = [n.parents[i] for i in act_idxs if rm.clk_freqs.get(n.parents[i], 0.0) > 0.0]
                if not active:
                    nz = [p for p in n.parents if rm.clk_freqs.get(p, 0.0) > 0.0]
                    if nz:
                        active = [max(nz, key=lambda p: (rm.clk_freqs.get(p, 0.0),
                                      p in crg.clk_sources_map and crg.clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}))]
                if active:
                    act_src = ", ".join(active)
                    act_parents = [parent_id_fn(p) for p in active]
                if not act_parents:
                    is_off, act_src, eff_div, sub = True, "OFF", 0, "OFF (Gated)"
                else:
                    sub = f"{_fmt_freq_short(f)} MHz ({act_src})"
        elif n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"}:
            eff_div = rm.div_overrides.get(cname, n.div_default)
            act_parents = [parent_id_fn(n.parents[0])]
            pfx = "CLKEN " if n.cell_type == "CLKEN" else ("SYNC" if n.cell_type == "SYNC_DIV" else "")
            sub = f"{_fmt_freq_short(f)} MHz ({pfx}÷{eff_div})"
        else:
            act_parents = [parent_id_fn(p) for p in n.parents]
            sub = f"{_fmt_freq_short(f)} MHz ({act_src})"
        nodes[nid] = {
            "subtitle": sub,
            "freq_mhz": round(0.0 if is_off else f, 3),
            "off": is_off,
            "active_parents": act_parents,
            "source": act_src,
            "div": eff_div,
        }
    return nodes


def _compute_dvfs_badges(
    max_freqs: dict[str, float],
    dvfs_modes: list[dict[str, Any]],
) -> dict[str, str]:
    badges: dict[str, str] = {}
    if not dvfs_modes:
        return badges
    for nid, fmax in max_freqs.items():
        vals: list[float] = []
        has_off = False
        for dm in dvfs_modes:
            nd = dm.get("nodes", {}).get(nid)
            if not nd:
                continue
            if nd.get("off"):
                has_off = True
            else:
                vals.append(float(nd.get("freq_mhz", fmax)))
        if has_off:
            badges[nid] = "DVFS/OFF"
        elif vals:
            lo = min(vals)
            hi = max(vals + [fmax])
            if hi - lo > max(0.1, 0.005 * hi):
                badges[nid] = f"{_fmt_freq_short(lo)}~{_fmt_freq_short(hi)}M"
    return badges


def _build_single_dvfs_modes(crg: AnalyzedCrg) -> list[dict[str, Any]]:
    modes: list[dict[str, Any]] = []
    for rm in crg.resolved_modes:
        nodes = _build_crg_mode_node_map(crg, rm, lambda x: x, lambda p: p)
        modes.append(
            {
                "name": rm.mode.name,
                "voltage_mv": rm.mode.voltage_mv,
                "description": rm.mode.description,
                "sub_summary": [],
                "nodes": nodes,
            }
        )
    return modes


def _soc_mode_names(soc: StitchedSoc) -> list[str]:
    if soc.mode_map:
        return list(soc.mode_map.keys())
    return list(dict.fromkeys(rm.mode.name for c in soc.crgs for rm in c.resolved_modes))


def _build_full_soc_dvfs_modes(
    soc: StitchedSoc,
    top_in_map: dict[tuple[str, str], str],
) -> list[dict[str, Any]]:
    mnames = _soc_mode_names(soc)
    modes: list[dict[str, Any]] = []
    for mname in mnames:
        nodes: dict[str, dict[str, Any]] = {}
        sub_summary: list[dict[str, Any]] = []
        top_mv = 0
        top_desc = ""
        for c in soc.crgs:
            cid = c.spec.config.crg_id
            rm = (
                soc.mode_map.get(mname, {}).get(cid)
                if soc.mode_map
                else next((r for r in c.resolved_modes if r.mode.name == mname), None)
            )
            if rm is None:
                sub_summary.append({"crg": cid, "mode": "nominal", "mv": 0, "inherited": False})
                continue
            if not top_mv:
                top_mv = rm.mode.voltage_mv
                top_desc = rm.mode.description
            sub_summary.append(
                {
                    "crg": cid,
                    "mode": rm.mode.name,
                    "mv": rm.mode.voltage_mv,
                    "inherited": bool(rm.inherited),
                }
            )
            crg_nodes = _build_crg_mode_node_map(
                c,
                rm,
                lambda sig, _cid=cid: f"{_cid}__{sig}",
                lambda par, _cid=cid: top_in_map.get((_cid, par), f"{_cid}__{par}"),
            )
            nodes.update(crg_nodes)
        modes.append(
            {
                "name": mname,
                "voltage_mv": top_mv,
                "description": top_desc,
                "sub_summary": sub_summary,
                "nodes": nodes,
            }
        )
    return modes


def _clk_node_info(
    crg: AnalyzedCrg,
    cname: str,
    nid: str,
    parents: list[str],
    subsys: str,
    lineages: dict[str, list[_SdcLineage]],
) -> dict[str, Any]:
    n = crg.clk_nodes_map[cname]
    fmax = crg.clk_freq_max[cname]
    fmin = crg.clk_freq_min[cname]
    csr_d = _build_clk_csr_detail(crg, cname)
    cb = crg.cbc_by_clk.get(cname)
    cbc_str = (
        f"Yes — gated during '{cb.rst_node}' (FSM on {cb.parent_clk}, {cb.pre_cycles}/{cb.hold_cycles}/{cb.post_cycles} cyc)"
        if cb
        else "No"
    )

    lins = lineages.get(cname, [])
    doms = list(dict.fromkeys(l.async_group for l in lins))
    dom_lbl, dom_key = _format_domain_pill(doms)
    is_gen_anchor = (
        n.cell_type in {"DIV", "SYNC_DIV", "INV"}
        or (n.cell_type in {"MUX", "GF_MUX"} and _resolve_mux_sta_policy(crg, n, lineages)[0] != "LOCK")
    )
    if is_gen_anchor:
        clk_gen_pill = "GEN-CLK" if len(lins) <= 1 else f"GEN×{len(lins)}"
        clk_gen_names = ", ".join(l.sdc_clk_name for l in lins)
        sdc_role = f"create_generated_clock ({len(lins)} clock{'s' if len(lins) != 1 else ''})"
    elif n.cell_type == "CLKEN":
        mcp = n.div_min if n.sw_ctrl else n.div_default
        clk_gen_pill = ""
        clk_gen_names = ""
        sdc_role = f"CLKEN Enable Pulse (NO new clock; sync to {n.parents[0]}, MCP={mcp})"
    else:
        clk_gen_pill = ""
        clk_gen_names = ""
        sdc_role = "Propagated (no new SDC clock created here)"

    mux_pol_meta = "-"
    if n.cell_type == "DIV":
        sub_txt = f"÷{n.div_default} ({n.div_min}..{n.div_max}) | {fmax:g} MHz" if n.sw_ctrl else f"Fixed ÷{n.div_default} | {fmax:g} MHz"
    elif n.cell_type == "SYNC_DIV":
        sub_txt = f"SYNC÷{n.div_default} [{n.sync_group}] | {fmax:g} MHz"
    elif n.cell_type == "CLKEN":
        r_txt = f"÷{n.div_default} ({n.div_min}..{n.div_max})" if n.sw_ctrl else f"Fixed ÷{n.div_default}"
        sub_txt = f"CLKEN {r_txt} | {fmax:g} MHz eff"
    elif n.cell_type in {"MUX", "GF_MUX"}:
        m_mode, act_i, excl_i = _resolve_mux_sta_policy(crg, n, lineages)
        act_names = ", ".join(n.parents[i] for i in act_i)
        excl_names = ", ".join(n.parents[i] for i in excl_i)
        if m_mode == "LOCK":
            sub_txt = f"LOCK:{n.parents[act_i[0]]} | {fmax:g} MHz"
            mux_pol_meta = f"LOCK -> sel={act_i[0]} ({act_names}) | pruned: {excl_names}"
        elif m_mode == "SUBSET":
            sub_txt = f"SUBSET {len(act_i)}/{len(n.parents)} | {fmax:g} MHz"
            mux_pol_meta = f"SUBSET EXPAND ({act_names}) | pruned: {excl_names}"
        else:
            sub_txt = f"EXPAND {len(n.parents)}-to-1 | {fmax:g} MHz"
            mux_pol_meta = f"FULL EXPAND ({act_names})"
    elif n.cell_type == "ICG":
        en_s = "Def:ON" if n.default_en else "Def:OFF"
        hw_s = "+HW" if n.hw_cg else ""
        sub_txt = f"{fmax:g} MHz | {en_s}{hw_s}"
    else:
        sub_txt = f"{fmax:g} MHz"

    if n.cell_type == "SYNC_DIV":
        sync_rel = (
            f"Phase-aligned SYNC in '{n.sync_group}' ({n.sync_div_mode}); "
            f"Sync within {', '.join(doms)}; Async to other domains"
        )
    elif len(doms) == 1:
        ovr = " [node async_group override]" if n.async_group else ""
        sync_rel = f"Synchronous within {doms[0]}{ovr}; Mutually -asynchronous to other domains"
    else:
        sync_rel = f"Multi-clock across {' vs '.join(doms)}; Post-MUX branches are -physically_exclusive"

    meta: dict[str, Any] = {
        "Signal": cname,
        "SDC Clock Role": sdc_role,
        "Active SDC Clock(s)": ", ".join(l.sdc_clk_name for l in lins) or "-",
        "Async Domain (CRG_ASYNC_GRP)": ", ".join(doms) or "-",
        "Sync / Async Relation": sync_rel,
        "SDC Anchor Pin": crg.clk_anchor_pin[cname],
        "Owner CRG": f"{crg.spec.config.crg_id} ({crg.spec.config.crg_role})",
        "Subsystem": subsys,
        "Cell Type": n.cell_type,
        "Parents": ", ".join(n.parents),
        "Freq (Min / Max)": f"{fmin:g} / {fmax:g} MHz",
        "CBC Protection": cbc_str,
        "CSR Control Regs": csr_d["ctrl"],
        "CSR Status Regs (RO)": csr_d["status"],
        "SW Control Sequence": csr_d["seq"],
        "DFT Bypass": "Yes" if n.dft_bypass else "No",
        "Export Top Port": "Yes" if n.export_port else "No",
        "Description": n.description,
    }
    if n.cell_type in {"MUX", "GF_MUX"}:
        meta["STA MUX Policy"] = mux_pol_meta

    sg_key = f"{crg.spec.config.crg_id}__{n.sync_group}" if (n.cell_type == "SYNC_DIV" and n.sync_group) else ""
    sg_lbl = f"PHASE-ALIGNED SYNC: {n.sync_group} ({n.sync_div_mode})" if sg_key else ""

    return {
        "id": nid,
        "title": cname,
        "subtitle": sub_txt,
        "badge": CELL_STYLES.get(n.cell_type, ("", "", "", n.cell_type))[3],
        "kind": n.cell_type,
        "subsystem": subsys,
        "parents": parents,
        "export_port": n.export_port,
        "sw_ctrl": n.sw_ctrl or (n.cell_type in {"SYNC_DIV", "CLKEN"} and n.icg_sw_ctrl),
        "has_cbc": cb is not None,
        "extra_pill": "EN-DIV" if n.cell_type == "CLKEN" else "",
        "clk_gen_pill": clk_gen_pill,
        "clk_gen_names": clk_gen_names,
        "domain_label": dom_lbl,
        "domain_key": dom_key,
        "domain_list": doms,
        "sync_group_key": sg_key,
        "sync_group_label": sg_lbl,
        "csr_badge": csr_d["badge"],
        "csr_overlay": csr_d["overlay"],
        "is_dark": False,
        "meta": meta,
    }


def _rst_node_info(crg: AnalyzedCrg, rname: str, nid: str, parents: list[str], subsys: str) -> dict[str, Any]:
    rn = crg.rst_nodes_map[rname]
    cb = crg.cbc_by_rst.get(rname)
    csr_d = _build_rst_csr_detail(crg, rname)
    if cb:
        kind = "RST_CBC_SYNC" if cb.sync_rst_ip else "RST_CBC"
        badge = "CBC-S" if cb.sync_rst_ip else "CBC-A"
        clk_lbl = ", ".join(
            crg.clk_nodes_map[c].channel_name if c in crg.clk_nodes_map and crg.clk_nodes_map[c].channel_name else c
            for c in cb.gated_clks
        )
        sub_txt = f"ClkOn {clk_lbl}" if cb.sync_rst_ip else f"Gate {clk_lbl}"
    elif rn.rst_mode == "ASYNC_PASS" or rn.sync_clk.upper() == "ASYNC":
        kind, badge, sub_txt = "RST_ASYNC", "PASS", "Async Pass (IP Sync)"
        clk_lbl = ""
    else:
        kind, badge, sub_txt = "RST_SYNC", f"{rn.sync_stages}S-SYNC", f"@{rn.sync_clk} ({rn.sync_stages}S)"
        clk_lbl = ""

    merge_pill = f"{len(rn.parents)}-AND" if len(rn.parents) >= 2 else ""

    return {
        "id": nid,
        "title": rname,
        "subtitle": sub_txt,
        "badge": badge,
        "kind": kind,
        "subsystem": subsys,
        "parents": parents,
        "export_port": rn.export_port,
        "sw_ctrl": rn.sw_ctrl,
        "has_cbc": cb is not None,
        "extra_pill": merge_pill,
        "csr_badge": csr_d["badge"],
        "csr_overlay": csr_d["overlay"],
        "is_dark": False,
        "meta": {
            "Signal": rname,
            "Owner CRG": f"{crg.spec.config.crg_id} ({crg.spec.config.crg_role})",
            "Subsystem": subsys,
            "Reset Mode": rn.rst_mode,
            "Parents": ", ".join(rn.parents),
            "Merge Logic": f"{len(rn.parents)}-input Active-Low AND" if len(rn.parents) >= 2 else "Direct (1-input)",
            "Sync Clock": rn.sync_clk,
            "CBC Details": (
                f"{cb.rst_mode} (ICG: {clk_lbl}, FSM clk: {cb.parent_clk}, "
                f"PRE/HOLD/POST={cb.pre_cycles}/{cb.hold_cycles}/{cb.post_cycles})"
                if cb
                else "Disabled"
            ),
            "Default State": "Deasserted (1)" if rn.default_deassert else "Held in Reset (0)",
            "CSR Control Regs": csr_d["ctrl"],
            "CSR Status Regs (RO)": csr_d["status"],
            "SW Control Sequence": csr_d["seq"],
            "DFT Bypass": "Yes" if rn.dft_bypass else "No",
            "Export Top Port": "Yes" if rn.export_port else "No",
            "Description": rn.description,
        },
    }


def _build_single_clock_layout(crg: AnalyzedCrg, active_mode: ResolvedMode | None = None) -> LayoutGraph:
    cfg = crg.spec.config
    mod = cfg.module_name
    lineages = _compute_sdc_lineages(crg)
    summary = _build_clock_summary([crg], {crg.spec.config.crg_id: lineages}, full_chip_mode=False)
    dvfs_modes = _build_single_dvfs_modes(crg)
    mode_snap = (
        _build_crg_mode_node_map(crg, active_mode, lambda x: x, lambda p: p)
        if active_mode is not None
        else {}
    )
    max_freqs: dict[str, float] = {s.name: s.freq_mhz_max for s in crg.spec.clk_sources if s.src_type != "SCAN"}
    max_freqs.update(crg.clk_freq_max)
    dvfs_badges = {} if active_mode is not None else _compute_dvfs_badges(max_freqs, dvfs_modes)

    root_sources: list[dict[str, Any]] = []
    body_nodes: list[dict[str, Any]] = []
    topo: list[str] = []
    edge_styles: dict[tuple[str, str], str] = {}

    for s in crg.spec.clk_sources:
        if s.src_type == "SCAN":
            continue  # Omit unconnected DFT scan clock from functional tree diagram
        src_csr = _build_src_csr_detail(crg, s.name, is_reset=False)
        snap = mode_snap.get(s.name)
        src_lins = lineages.get(s.name) or []
        src_sdc_name = src_lins[0].sdc_clk_name if src_lins else s.name
        src_dom = src_lins[0].async_group if src_lins else s.async_group
        info = {
            "id": s.name,
            "title": s.name,
            "subtitle": snap["subtitle"] if snap else f"{s.freq_mhz_max:g} MHz",
            "badge": CELL_STYLES.get(s.src_type, ("", "", "", s.src_type))[3],
            "kind": s.src_type,
            "clk_gen_pill": "PRI-CLK",
            "clk_gen_names": src_sdc_name,
            "domain_label": src_dom,
            "domain_key": src_dom,
            "domain_list": [src_dom],
            "csr_badge": src_csr["badge"],
            "csr_overlay": src_csr["overlay"],
            "dvfs_badge": dvfs_badges.get(s.name, ""),
            "is_mode_off": bool(snap and snap["off"]),
            "is_dark": True,
            "meta": {
                "Signal": s.name,
                "SDC Clock Role": f"create_clock (Primary {s.src_type})",
                "Active SDC Clock(s)": s.name,
                "Async Domain (CRG_ASYNC_GRP)": s.async_group,
                "Sync / Async Relation": f"Root of synchronous domain {s.async_group}; Mutually -asynchronous to all other domains",
                "Type": f"Clock Source ({s.src_type})",
                "Owner CRG": mod,
                "Ref Clock": s.ref_clk or "-",
                "From CRG": s.from_crg or ("Upstream TOP" if s.src_type == "TOP_IN" else "-"),
                "Max Frequency": f"{s.freq_mhz_max:g} MHz",
                "CSR Control Regs": src_csr["ctrl"],
                "CSR Status Regs (RO)": src_csr["status"],
                "SW Control Sequence": src_csr["seq"],
                "Description": s.description,
            },
        }
        # Place LOCAL_PLL inside the subsystem swimlane if it has an in-block ref_clk (source or node)
        if s.src_type == "LOCAL_PLL" and s.ref_clk and (
            s.ref_clk in crg.clk_sources_map or s.ref_clk in crg.clk_nodes_map
        ):
            info["subsystem"] = cfg.subsys_name
            info["parents"] = [s.ref_clk]
            body_nodes.append(info)
            topo.append(s.name)
            edge_styles[(s.ref_clk, s.name)] = "ref_clk"
        else:
            root_sources.append(info)

    pruned_edges: set[tuple[str, str]] = set()
    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        snap = mode_snap.get(cname)
        if active_mode is not None and snap is not None:
            if snap["off"]:
                for p in n.parents:
                    pruned_edges.add((p, cname))
            elif n.cell_type in {"MUX", "GF_MUX"} and snap["active_parents"]:
                act_set = set(snap["active_parents"])
                for p in n.parents:
                    if p not in act_set:
                        pruned_edges.add((p, cname))
        elif n.cell_type in {"MUX", "GF_MUX"}:
            _, _, excl_idxs = _resolve_mux_sta_policy(crg, n, lineages)
            for ei in excl_idxs:
                pruned_edges.add((n.parents[ei], cname))
        info = _clk_node_info(crg, cname, cname, n.parents, n.subsystem, lineages)
        if snap is not None:
            info["subtitle"] = snap["subtitle"]
            info["is_mode_off"] = bool(snap["off"])
        info["dvfs_badge"] = dvfs_badges.get(cname, "")
        if len(info["domain_list"]) == 1:
            dom = info["domain_list"][0]
            info["meta"]["Sync Peers (Same Domain)"] = ", ".join(summary["async_groups"].get(dom, []))
        body_nodes.append(info)
        topo.append(cname)

    if body_nodes and any(
        s.src_type == "LOCAL_PLL" and s.ref_clk in crg.clk_nodes_map for s in crg.spec.clk_sources
    ):
        from collections import deque
        b_map = {n["id"]: n for n in body_nodes}
        b_adj: dict[str, list[str]] = {nid: [] for nid in b_map}
        b_indeg: dict[str, int] = {nid: 0 for nid in b_map}
        for n in body_nodes:
            nid = n["id"]
            for p_id in n.get("parents", []):
                if p_id in b_map:
                    b_adj[p_id].append(nid)
                    b_indeg[nid] += 1
        bq = deque([nid for nid in topo if b_indeg.get(nid, 0) == 0])
        sorted_topo: list[str] = []
        while bq:
            cur = bq.popleft()
            sorted_topo.append(cur)
            for nxt in b_adj.get(cur, []):
                b_indeg[nxt] -= 1
                if b_indeg[nxt] == 0:
                    bq.append(nxt)
        for nid in topo:
            if nid not in sorted_topo:
                sorted_topo.append(nid)
        topo = sorted_topo
        body_nodes = [b_map[nid] for nid in topo if nid in b_map]

    title = f"{cfg.module_name.upper()} Clock Tree ({cfg.crg_role} / {cfg.subsys_name})"
    banner = ""
    if active_mode is not None:
        title += f" [Mode: {active_mode.mode.name} | {active_mode.mode.voltage_mv}mV]"
        pll_s = (
            " | PLLs: " + ", ".join(f"{p}={f:g}MHz" for p, f in active_mode.pll_overrides.items())
            if active_mode.pll_overrides
            else ""
        )
        banner = f"Mode: {active_mode.mode.name} ({active_mode.mode.voltage_mv}mV){pll_s}"
        if active_mode.gated_off:
            banner += f" | Gated OFF: {len(active_mode.gated_off)}"
        if active_mode.mode.description:
            banner += f" — {active_mode.mode.description}"

    return _build_layout(
        title,
        "clock",
        root_sources,
        body_nodes,
        topo,
        edge_styles=edge_styles,
        summary_panel=summary,
        pruned_edges=pruned_edges,
        dvfs_modes=dvfs_modes,
        active_mode_banner=banner,
    )


def _build_single_reset_layout(crg: AnalyzedCrg) -> LayoutGraph:
    cfg = crg.spec.config
    maskable = {s.name for s in crg.rst_mask_sources}
    root_sources: list[dict[str, Any]] = []
    for s in crg.spec.rst_sources:
        kind = "RST_TOP_IN" if s.src_type == "TOP_IN" else s.src_type
        pol = "Active-Low" if s.active_low else "Active-High"
        src_csr = _build_src_csr_detail(crg, s.name, is_reset=True)
        root_sources.append(
            {
                "id": s.name,
                "title": s.name,
                "subtitle": f"{s.src_type} | {pol}",
                "badge": CELL_STYLES.get(kind, ("", "", "", s.src_type))[3],
                "kind": kind,
                "extra_pill": "MASK" if s.name in maskable else "",
                "csr_badge": src_csr["badge"],
                "csr_overlay": src_csr["overlay"],
                "meta": {
                    "Signal": s.name,
                    "Type": f"Reset Source ({s.src_type})",
                    "Owner CRG": cfg.module_name,
                    "From CRG": s.from_crg or ("Upstream TOP" if s.src_type == "TOP_IN" else "-"),
                    "Polarity": pol,
                    "SW Maskable": f"RST_MASK.{s.name}_mask" if s.name in maskable else "No",
                    "CSR Control Regs": src_csr["ctrl"],
                    "CSR Status Regs (RO)": src_csr["status"],
                    "SW Control Sequence": src_csr["seq"],
                    "Description": s.description,
                },
            }
        )

    body_nodes = [
        _rst_node_info(crg, rname, rname, crg.rst_nodes_map[rname].parents, crg.rst_nodes_map[rname].subsystem)
        for rname in crg.rst_topo_order
    ]
    topo = list(crg.rst_topo_order)
    edge_styles: dict[tuple[str, str], str] = {}

    if crg.rst_cause_sources:
        cause_parents = [cfg.por_rst_name] + [s.name for s in crg.rst_cause_sources]
        for p in cause_parents:
            edge_styles[(p, "u_rst_cause")] = "ref_clk"
        rc_reg = next((r for r in crg.registers if r.name == "RST_CAUSE"), None)
        clr_reg = next((r for r in crg.registers if r.name == "RST_CAUSE_CLR"), None)
        base = _base_addr_int(crg)
        rc_stat = f"RST_CAUSE @ {_fmt_addr(base, rc_reg.offset)} (RO)" if rc_reg else "RST_CAUSE (RO)"
        rc_ctrl = f"RST_CAUSE_CLR @ {_fmt_addr(base, clr_reg.offset)} (WO W1P)" if clr_reg else "RST_CAUSE_CLR (WO W1P)"
        body_nodes.append(
            {
                "id": "u_rst_cause",
                "title": "RST_CAUSE",
                "subtitle": f"Cold-POR Latch ({len(cause_parents)} srcs)",
                "badge": "CAUSE",
                "kind": "RST_CAUSE",
                "subsystem": "SYS",
                "parents": cause_parents,
                "export_port": False,
                "sw_ctrl": True,
                "has_cbc": False,
                "extra_pill": "W1C",
                "csr_badge": "W1P-CLR",
                "csr_overlay": f"RST_CAUSE +0x{rc_reg.offset:03X}" if rc_reg else "RST_CAUSE",
                "is_dark": False,
                "meta": {
                    "Signal": "RST_CAUSE / RST_CAUSE_CLR",
                    "Owner CRG": cfg.module_name,
                    "Reset By": f"{cfg.por_rst_name} ONLY (survives warm resets)",
                    "Monitored Sources": ", ".join(s.name for s in crg.rst_cause_sources),
                    "CSR Control Regs": rc_ctrl,
                    "CSR Status Regs (RO)": rc_stat,
                    "SW Control Sequence": "1) Read RST_CAUSE flags on boot\n2) Write 1 to matching RST_CAUSE_CLR bit(s) to clear",
                    "Description": "Cold-POR-reset sticky reset cause recorder (crg_rst_cause)",
                },
            }
        )
        topo.append("u_rst_cause")

    return _build_layout(
        f"{cfg.module_name.upper()} Reset Tree ({cfg.crg_role} / {cfg.subsys_name})",
        "reset",
        root_sources,
        body_nodes,
        topo,
        edge_styles=edge_styles,
    )


def _build_full_soc_clock_layout(soc: StitchedSoc, active_mode_name: str | None = None) -> LayoutGraph:
    """Stitch TOP CRG + all Subsystem CRGs (with LOCAL_PLLs inside each Subsystem lane)."""
    root_sources: list[dict[str, Any]] = []
    body_nodes: list[dict[str, Any]] = []
    topo: list[str] = []
    edge_styles: dict[tuple[str, str], str] = {}
    pruned_soc: set[tuple[str, str]] = set()

    # Compute exact full-chip SDC lineages (identical to <scope>_func.sdc!)
    clk_link_src: dict[tuple[str, str], tuple[str, str]] = {
        (lk.dst_crg, lk.dst_signal): (lk.src_crg, lk.src_signal) for lk in soc.clock_links
    }
    lineages_by_mod: dict[str, dict[str, list[_SdcLineage]]] = {}
    _generate_full_soc_func_or_mode(soc, lineages_out=lineages_by_mod)
    ext_clk_nodes: dict[tuple[str, str], tuple[str, _SdcLineage]] = {}
    if soc.is_partial and soc.external_clk_ins:
        seen_ext_k: dict[tuple[str, str], str] = {}
        for idx, ep in enumerate(soc.external_clk_ins):
            key = (ep.from_crg or "", ep.up_sig)
            lineage = lineages_by_mod[ep.dst_crg][ep.dst_signal][0]
            if key not in seen_ext_k:
                egid = f"__ext_clk_{idx}__{ep.up_sig}"
                seen_ext_k[key] = egid
                dom = lineage.async_group
                src_lbl = f"{ep.from_crg}.{ep.up_sig}" if ep.from_crg else ep.up_sig
                root_sources.append(
                    {
                        "id": egid,
                        "title": ep.up_sig,
                        "subtitle": f"EXT_IN | {ep.freq_mhz_max:g} MHz",
                        "badge": "EXT-IN",
                        "kind": "TOP_IN",
                        "clk_gen_pill": "PRI-CLK",
                        "clk_gen_names": lineage.sdc_clk_name,
                        "domain_label": dom,
                        "domain_key": dom,
                        "domain_list": [dom],
                        "meta": {
                            "Signal": ep.up_sig,
                            "External Source": src_lbl,
                            "SDC Clock Role": "create_clock (External Boundary TOP_IN)",
                            "Active SDC Clock(s)": lineage.sdc_clk_name,
                            "Max Frequency": f"{ep.freq_mhz_max:g} MHz",
                        },
                    }
                )
            ext_clk_nodes[(ep.dst_crg, ep.dst_signal)] = (seen_ext_k[key], lineage)

    extra_prim: list[tuple[str, str]] = []
    seen_ep_lin: set[str] = set()
    for _, lin in ext_clk_nodes.values():
        if lin.sdc_clk_name not in seen_ep_lin:
            seen_ep_lin.add(lin.sdc_clk_name)
            extra_prim.append((lin.sdc_clk_name, lin.async_group))
    summary = _build_clock_summary(soc.crgs, lineages_by_mod, full_chip_mode=True, extra_primary=extra_prim)

    # Map (dst_crg, top_in_sig) -> global_id of upstream provider node (or external boundary node)
    top_in_map: dict[tuple[str, str], str] = {
        k: v[0] for k, v in ext_clk_nodes.items()
    }
    for lk in soc.clock_links:
        top_in_map[(lk.dst_crg, lk.dst_signal)] = f"{lk.src_crg}__{lk.src_signal}"

    def _gid(mod: str, sig: str) -> str:
        return f"{mod}__{sig}"

    dvfs_modes = _build_full_soc_dvfs_modes(soc, top_in_map)
    active_dm = next((dm for dm in dvfs_modes if dm["name"] == active_mode_name), None) if active_mode_name else None
    mode_snap = active_dm["nodes"] if active_dm is not None else {}
    max_freqs_soc: dict[str, float] = {}
    for c_ in soc.crgs:
        cid_ = c_.spec.config.crg_id
        for s_ in c_.spec.clk_sources:
            if s_.src_type not in {"TOP_IN", "SCAN"}:
                max_freqs_soc[_gid(cid_, s_.name)] = s_.freq_mhz_max
        for cn_, fm_ in c_.clk_freq_max.items():
            max_freqs_soc[_gid(cid_, cn_)] = fm_
    dvfs_badges = {} if active_dm is not None else _compute_dvfs_badges(max_freqs_soc, dvfs_modes)

    for c in soc.crgs:
        cfg = c.spec.config
        mod = cfg.crg_id
        lins = lineages_by_mod[mod]
        lane_prefix = "" if cfg.crg_role == "TOP" else f"{cfg.subsys_name} ({mod})"

        # First register sources
        deferred_local_plls: list[tuple[str, dict[str, Any]]] = []
        for s in c.spec.clk_sources:
            if s.src_type in {"TOP_IN", "SCAN"}:
                continue  # Bridged to upstream node or omitted DFT scan root
            gid = _gid(mod, s.name)
            src_csr = _build_src_csr_detail(c, s.name, is_reset=False)
            snap = mode_snap.get(gid)
            if s.src_type == "LOCAL_PLL":
                # Place LOCAL_PLL inside its own subsystem swimlane!
                p_list: list[str] = []
                ref_is_local_node = False
                if s.ref_clk:
                    if (mod, s.ref_clk) in top_in_map:
                        ref_gid = top_in_map[(mod, s.ref_clk)]
                        p_list.append(ref_gid)
                        edge_styles[(ref_gid, gid)] = "ref_clk"
                    elif s.ref_clk in c.clk_sources_map or s.ref_clk in c.clk_nodes_map:
                        ref_gid = _gid(mod, s.ref_clk)
                        p_list.append(ref_gid)
                        edge_styles[(ref_gid, gid)] = "ref_clk"
                        ref_is_local_node = s.ref_clk in c.clk_nodes_map
                lpll_lin = lins[s.name][0] if (s.name in lins and lins[s.name]) else None
                lpll_sdc_name = lpll_lin.sdc_clk_name if lpll_lin else s.name
                lpll_dom = lpll_lin.async_group if lpll_lin else s.async_group
                lpll_node = {
                    "id": gid,
                    "title": s.name,
                    "subtitle": snap["subtitle"] if snap else f"Local PLL | {s.freq_mhz_max:g} MHz",
                    "badge": "L-PLL",
                    "kind": "LOCAL_PLL",
                    "subsystem": lane_prefix or cfg.subsys_name,
                    "parents": p_list,
                    "export_port": False,
                    "sw_ctrl": False,
                    "has_cbc": False,
                    "clk_gen_pill": "PRI-CLK",
                    "clk_gen_names": lpll_sdc_name,
                    "domain_label": lpll_dom,
                    "domain_key": lpll_dom,
                    "domain_list": [lpll_dom],
                    "csr_badge": src_csr["badge"],
                    "csr_overlay": src_csr["overlay"],
                    "dvfs_badge": dvfs_badges.get(gid, ""),
                    "is_mode_off": bool(snap and snap["off"]),
                    "is_dark": True,
                    "meta": {
                        "Signal": s.name,
                        "SDC Clock Role": "create_clock (Subsystem Local PLL)",
                        "Active SDC Clock(s)": lpll_sdc_name,
                        "Async Domain (CRG_ASYNC_GRP)": lpll_dom,
                        "Sync / Async Relation": f"Root of synchronous domain {lpll_dom}; Mutually -asynchronous to all other domains",
                        "Type": "Subsystem Local PLL",
                        "Owner CRG": f"{mod} ({cfg.subsys_name})",
                        "Ref Clock": s.ref_clk or "-",
                        "Max Frequency": f"{s.freq_mhz_max:g} MHz",
                        "CSR Control Regs": src_csr["ctrl"],
                        "CSR Status Regs (RO)": src_csr["status"],
                        "SW Control Sequence": src_csr["seq"],
                        "Description": s.description,
                    },
                }
                if ref_is_local_node:
                    deferred_local_plls.append((s.ref_clk, lpll_node))
                else:
                    body_nodes.append(lpll_node)
                    topo.append(gid)
            else:
                root_lin = lins[s.name][0] if (s.name in lins and lins[s.name]) else None
                root_sdc_name = root_lin.sdc_clk_name if root_lin else s.name
                root_dom = root_lin.async_group if root_lin else s.async_group
                root_sources.append(
                    {
                        "id": gid,
                        "title": s.name,
                        "subtitle": snap["subtitle"] if snap else f"{s.freq_mhz_max:g} MHz",
                        "badge": CELL_STYLES.get(s.src_type, ("", "", "", s.src_type))[3],
                        "kind": s.src_type,
                        "clk_gen_pill": "PRI-CLK",
                        "clk_gen_names": root_sdc_name,
                        "domain_label": root_dom,
                        "domain_key": root_dom,
                        "domain_list": [root_dom],
                        "csr_badge": src_csr["badge"],
                        "csr_overlay": src_csr["overlay"],
                        "dvfs_badge": dvfs_badges.get(gid, ""),
                        "is_mode_off": bool(snap and snap["off"]),
                        "meta": {
                            "Signal": s.name,
                            "SDC Clock Role": f"create_clock (Chip Root {s.src_type})",
                            "Active SDC Clock(s)": root_sdc_name,
                            "Async Domain (CRG_ASYNC_GRP)": root_dom,
                            "Sync / Async Relation": f"Root of synchronous domain {root_dom}; Mutually -asynchronous to all other domains",
                            "Type": f"Chip Root Source ({s.src_type})",
                            "Owner CRG": mod,
                            "Max Frequency": f"{s.freq_mhz_max:g} MHz",
                            "CSR Control Regs": src_csr["ctrl"],
                            "CSR Status Regs (RO)": src_csr["status"],
                            "SW Control Sequence": src_csr["seq"],
                            "Description": s.description,
                        },
                    }
                )

        # Then register nodes in topological order
        pruned_edges_all: set[tuple[str, str]] = set()
        for cname in c.clk_topo_order:
            n = c.clk_nodes_map[cname]
            gid = _gid(mod, cname)
            snap = mode_snap.get(gid)
            resolved_parents: list[str] = []
            excl_set: set[int] = set()
            if active_dm is None and n.cell_type in {"MUX", "GF_MUX"}:
                _, _, excl_idxs = _resolve_mux_sta_policy(c, n, lins)
                excl_set = set(excl_idxs)
            act_set_gid = set(snap["active_parents"]) if (snap and snap.get("active_parents")) else set()
            for p_idx, p in enumerate(n.parents):
                if (mod, p) in top_in_map:
                    up_gid = top_in_map[(mod, p)]
                    resolved_parents.append(up_gid)
                    edge_styles[(up_gid, gid)] = "cross_crg"
                else:
                    up_gid = _gid(mod, p)
                    resolved_parents.append(up_gid)
                if active_dm is not None and snap is not None:
                    up_snap = mode_snap.get(up_gid)
                    if snap["off"] or (up_snap and up_snap["off"]):
                        pruned_edges_all.add((up_gid, gid))
                    elif n.cell_type in {"MUX", "GF_MUX"} and act_set_gid and up_gid not in act_set_gid:
                        pruned_edges_all.add((up_gid, gid))
                elif p_idx in excl_set:
                    pruned_edges_all.add((up_gid, gid))
            sub_lane = lane_prefix if lane_prefix else n.subsystem
            info = _clk_node_info(c, cname, gid, resolved_parents, sub_lane, lins)
            if snap is not None:
                info["subtitle"] = snap["subtitle"]
                info["is_mode_off"] = bool(snap["off"])
            info["dvfs_badge"] = dvfs_badges.get(gid, "")
            if len(info["domain_list"]) == 1:
                dom = info["domain_list"][0]
                info["meta"]["Sync Peers (Same Domain)"] = ", ".join(summary["async_groups"].get(dom, []))
            body_nodes.append(info)
            topo.append(gid)
            # Emit any LOCAL_PLL whose ref_clk is this local ClkNode immediately after it
            for ref_name, lpll_node in deferred_local_plls:
                if ref_name == cname:
                    body_nodes.append(lpll_node)
                    topo.append(lpll_node["id"])
        if any(lk.src_crg == mod and lk.src_signal == "clk_obs_out" for lk in soc.clock_links):
            obs_gid = _gid(mod, "clk_obs_out")
            obs_parents: list[str] = []
            if cfg.apb_clk_name in c.clk_nodes_map:
                obs_parents.append(_gid(mod, cfg.apb_clk_name))
            elif cfg.apb_clk_name in c.clk_sources_map:
                obs_parents.append(top_in_map.get((mod, cfg.apb_clk_name), _gid(mod, cfg.apb_clk_name)))
            body_nodes.append(
                {
                    "id": obs_gid,
                    "title": "clk_obs_out",
                    "subtitle": f"CLK_OBS (max /{1 << min(16, (1 << cfg.clk_obs_div_bits) - 1)})",
                    "badge": "OBS",
                    "kind": "CLK_OBS",
                    "subsystem": lane_prefix or cfg.subsys_name,
                    "parents": obs_parents,
                    "export_port": True,
                    "sw_ctrl": True,
                    "has_cbc": False,
                    "clk_gen_pill": "",
                    "clk_gen_names": "",
                    "extra_pill": "OBS",
                    "domain_label": "CLK_OBS",
                    "domain_key": "CLK_OBS",
                    "domain_list": ["CLK_OBS"],
                    "csr_badge": "OBS-DIV",
                    "csr_overlay": "CLK_OBS_CTRL",
                    "dvfs_badge": "",
                    "is_mode_off": False,
                    "meta": {
                        "Signal": "clk_obs_out",
                        "Owner CRG": mod,
                        "Type": "Clock Observation Monitor Output (crg_clk_obs)",
                        "Description": "Bring-up clock observation output cascaded downstream",
                    },
                }
            )
            topo.append(obs_gid)
        pruned_soc.update(pruned_edges_all)

    clk_title = (
        f"Partial-Scope Clock Tree ({soc.scope_name})"
        if soc.is_partial
        else "Full-Chip SoC Clock Tree (TOP + Subsystems + Local PLLs)"
    )
    banner = ""
    if active_dm is not None:
        clk_title += f" [Mode: {active_dm['name']} | {active_dm['voltage_mv']}mV]"
        sub_s = " | ".join(
            f"{x['crg']}={x['mode']}{'(inh)' if x['inherited'] else ''}"
            for x in active_dm.get("sub_summary", [])
        )
        banner = f"Mode: {active_dm['name']} ({active_dm['voltage_mv']}mV) | {sub_s}"

    has_node_ref_lpll = any(
        s.src_type == "LOCAL_PLL" and s.ref_clk in c.clk_nodes_map
        for c in soc.crgs
        for s in c.spec.clk_sources
    )
    if (soc.has_bidirectional_links or has_node_ref_lpll) and body_nodes:
        # Topological sort of body_nodes so bidirectional cross-CRG edges are never dropped by layer_of!
        from collections import deque
        b_map = {n["id"]: n for n in body_nodes}
        b_adj: dict[str, list[str]] = {nid: [] for nid in b_map}
        b_indeg: dict[str, int] = {nid: 0 for nid in b_map}
        for n in body_nodes:
            nid = n["id"]
            for p_gid in n.get("parents", []):
                if p_gid in b_map:
                    b_adj[p_gid].append(nid)
                    b_indeg[nid] += 1
        bq = deque([nid for nid in topo if b_indeg.get(nid, 0) == 0])
        sorted_topo: list[str] = []
        while bq:
            cur = bq.popleft()
            sorted_topo.append(cur)
            for nxt in b_adj.get(cur, []):
                b_indeg[nxt] -= 1
                if b_indeg[nxt] == 0:
                    bq.append(nxt)
        for nid in topo:
            if nid not in sorted_topo:
                sorted_topo.append(nid)
        topo = sorted_topo

    return _build_layout(
        clk_title,
        "clock",
        root_sources,
        body_nodes,
        topo,
        edge_styles=edge_styles,
        summary_panel=summary,
        pruned_edges=pruned_soc,
        dvfs_modes=dvfs_modes,
        active_mode_banner=banner,
    )


def _build_full_soc_reset_layout(soc: StitchedSoc) -> LayoutGraph:
    root_sources: list[dict[str, Any]] = []
    body_nodes: list[dict[str, Any]] = []
    topo: list[str] = []
    edge_styles: dict[tuple[str, str], str] = {}

    top_in_map: dict[tuple[str, str], str] = {}
    if soc.is_partial and soc.external_rst_ins:
        seen_ext_r: dict[tuple[str, str], str] = {}
        for idx, ep in enumerate(soc.external_rst_ins):
            key = (ep.from_crg or "", ep.up_sig)
            if key not in seen_ext_r:
                egid = f"__ext_rst_{idx}__{ep.up_sig}"
                seen_ext_r[key] = egid
                pol = "Active-Low" if ep.active_low else "Active-High"
                src_lbl = f"{ep.from_crg}.{ep.up_sig}" if ep.from_crg else ep.up_sig
                root_sources.append(
                    {
                        "id": egid,
                        "title": ep.up_sig,
                        "subtitle": f"EXT_IN | {pol}",
                        "badge": "EXT-IN",
                        "kind": "TOP_IN",
                        "extra_pill": "",
                        "meta": {
                            "Signal": ep.up_sig,
                            "External Source": src_lbl,
                            "Type": "External Boundary Reset (TOP_IN)",
                            "Polarity": pol,
                        },
                    }
                )
            top_in_map[(ep.dst_crg, ep.dst_signal)] = seen_ext_r[key]
    por_owners = {}
    for c in sorted(soc.crgs, key=lambda c: c.spec.config.crg_role != "TOP"):
        cid = c.spec.config.crg_id
        for src in c.spec.rst_sources:
            if src.src_type == "POR" and por_owners.setdefault(src.name, cid) != cid:
                top_in_map[cid, src.name] = f"{por_owners[src.name]}__{src.name}"
    for lk in soc.reset_links:
        top_in_map[(lk.dst_crg, lk.dst_signal)] = f"{lk.src_crg}__{lk.src_signal}"
    # Transitively chase multi-level shared-root TOP_IN resets so 3+ level links never break!
    for _ in range(len(soc.crgs) + 1):
        changed_tm = False
        for k_dst, up_gid in list(top_in_map.items()):
            if "__" in up_gid:
                u_crg, u_sig = up_gid.split("__", 1)
                if (u_crg, u_sig) in top_in_map and top_in_map[(u_crg, u_sig)] != up_gid:
                    top_in_map[k_dst] = top_in_map[(u_crg, u_sig)]
                    changed_tm = True
        if not changed_tm:
            break

    def _gid(mod: str, sig: str) -> str:
        return f"{mod}__{sig}"

    for c in soc.crgs:
        cfg = c.spec.config
        mod = cfg.crg_id
        lane_prefix = "" if cfg.crg_role == "TOP" else f"{cfg.subsys_name} ({mod})"

        maskable = {s.name for s in c.rst_mask_sources}
        for s in c.spec.rst_sources:
            if (mod, s.name) in top_in_map or s.src_type == "TOP_IN":
                continue
            gid = _gid(mod, s.name)
            pol = "Active-Low" if s.active_low else "Active-High"
            src_csr = _build_src_csr_detail(c, s.name, is_reset=True)
            root_sources.append(
                {
                    "id": gid,
                    "title": s.name,
                    "subtitle": f"{s.src_type} | {pol}",
                    "badge": s.src_type,
                    "kind": s.src_type,
                    "extra_pill": "MASK" if s.name in maskable else "",
                    "csr_badge": src_csr["badge"],
                    "csr_overlay": src_csr["overlay"],
                    "meta": {
                        "Signal": s.name,
                        "Type": f"Chip Reset Source ({s.src_type})",
                        "Owner CRG": mod,
                        "Polarity": pol,
                        "SW Maskable": f"RST_MASK.{s.name}_mask" if s.name in maskable else "No",
                        "CSR Control Regs": src_csr["ctrl"],
                        "CSR Status Regs (RO)": src_csr["status"],
                        "SW Control Sequence": src_csr["seq"],
                        "Description": s.description,
                    },
                }
            )

        for rname in c.rst_topo_order:
            rn = c.rst_nodes_map[rname]
            gid = _gid(mod, rname)
            resolved_parents: list[str] = []
            for p in rn.parents:
                if (mod, p) in top_in_map:
                    up_gid = top_in_map[(mod, p)]
                    resolved_parents.append(up_gid)
                    edge_styles[(up_gid, gid)] = "cross_crg"
                else:
                    resolved_parents.append(_gid(mod, p))
            sub_lane = lane_prefix if lane_prefix else rn.subsystem
            body_nodes.append(_rst_node_info(c, rname, gid, resolved_parents, sub_lane))
            topo.append(gid)

        if c.rst_cause_sources:
            cgid = _gid(mod, "u_rst_cause")
            por_gid = top_in_map.get((mod, cfg.por_rst_name), _gid(mod, cfg.por_rst_name))
            c_parents = [por_gid] + [top_in_map.get((mod, s.name), _gid(mod, s.name)) for s in c.rst_cause_sources]
            for p in c_parents:
                edge_styles[(p, cgid)] = "ref_clk"
            rc_reg = next((r for r in c.registers if r.name == "RST_CAUSE"), None)
            clr_reg = next((r for r in c.registers if r.name == "RST_CAUSE_CLR"), None)
            base = _base_addr_int(c)
            rc_stat = f"RST_CAUSE @ {_fmt_addr(base, rc_reg.offset)} (RO)" if rc_reg else "RST_CAUSE (RO)"
            rc_ctrl = f"RST_CAUSE_CLR @ {_fmt_addr(base, clr_reg.offset)} (WO W1P)" if clr_reg else "RST_CAUSE_CLR (WO W1P)"
            body_nodes.append(
                {
                    "id": cgid,
                    "title": "RST_CAUSE",
                    "subtitle": f"Cold-POR Latch ({len(c_parents)} srcs)",
                    "badge": "CAUSE",
                    "kind": "RST_CAUSE",
                    "subsystem": lane_prefix if lane_prefix else "SYS",
                    "parents": c_parents,
                    "export_port": False,
                    "sw_ctrl": True,
                    "has_cbc": False,
                    "extra_pill": "W1C",
                    "csr_badge": "W1P-CLR",
                    "csr_overlay": f"RST_CAUSE +0x{rc_reg.offset:03X}" if rc_reg else "RST_CAUSE",
                    "is_dark": False,
                    "meta": {
                        "Signal": "RST_CAUSE / RST_CAUSE_CLR",
                        "Owner CRG": mod,
                        "Reset By": f"{cfg.por_rst_name} ONLY (survives warm resets)",
                        "Monitored Sources": ", ".join(s.name for s in c.rst_cause_sources),
                        "CSR Control Regs": rc_ctrl,
                        "CSR Status Regs (RO)": rc_stat,
                        "SW Control Sequence": "1) Read RST_CAUSE flags on boot\n2) Write 1 to matching RST_CAUSE_CLR bit(s) to clear",
                        "Description": "Cold-POR-reset sticky reset cause recorder (crg_rst_cause)",
                    },
                }
            )
            topo.append(cgid)

    if soc.has_bidirectional_links and body_nodes:
        from collections import deque
        r_map = {n["id"]: n for n in body_nodes}
        r_adj: dict[str, list[str]] = {nid: [] for nid in r_map}
        r_indeg: dict[str, int] = {nid: 0 for nid in r_map}
        for n in body_nodes:
            nid = n["id"]
            for p_gid in n.get("parents", []):
                if p_gid in r_map:
                    r_adj[p_gid].append(nid)
                    r_indeg[nid] += 1
        rq = deque([nid for nid in topo if r_indeg.get(nid, 0) == 0])
        sorted_rtopo: list[str] = []
        while rq:
            cur = rq.popleft()
            sorted_rtopo.append(cur)
            for nxt in r_adj.get(cur, []):
                r_indeg[nxt] -= 1
                if r_indeg[nxt] == 0:
                    rq.append(nxt)
        for nid in topo:
            if nid not in sorted_rtopo:
                sorted_rtopo.append(nid)
        topo = sorted_rtopo

    rst_title = (
        f"Partial-Scope Reset Tree & CBC Architecture ({soc.scope_name})"
        if soc.is_partial
        else "Full-Chip SoC Reset Tree & CBC Architecture (TOP + Subsystems)"
    )
    return _build_layout(
        rst_title,
        "reset",
        root_sources,
        body_nodes,
        topo,
        edge_styles=edge_styles,
    )


def _write_layout_bundle(lg: LayoutGraph, out_dir: Path, base_name: str) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = [
        (f"{base_name}.html", _render_interactive_html(lg)),
        (f"{base_name}.svg", _render_svg(lg)),
        (f"{base_name}.drawio", _render_drawio_xml(lg)),
    ]
    written: list[Path] = []
    for fname, content in outputs:
        p = out_dir / fname
        p.write_text(content, encoding="utf-8")
        written.append(p)
    return written


def write_diagram_files(crg: AnalyzedCrg, out_dir: Path) -> list[Path]:
    mod = crg.spec.config.module_name
    written: list[Path] = []
    clock_layout = _build_single_clock_layout(crg)
    clock_layout.csr_map = {
        r.name: {"offset": r.offset, "reset": r.reset_value, "atomic": r.has_set_clr,
                 "fields": {f.field_name: [f.msb, f.lsb, f.reset_val] for f in r.fields}}
        for r in crg.registers
    }
    written.extend(_write_layout_bundle(clock_layout, out_dir, f"{mod}_clock_tree"))
    written.extend(_write_layout_bundle(_build_single_reset_layout(crg), out_dir, f"{mod}_reset_tree"))
    for rm in crg.resolved_modes:
        p_mode = out_dir / f"{mod}_clock_tree_mode_{rm.mode.name.lower()}.svg"
        p_mode.write_text(_render_svg(_build_single_clock_layout(crg, active_mode=rm)), encoding="utf-8")
        written.append(p_mode)
    return written


def write_full_soc_diagrams(soc: StitchedSoc, out_dir: Path) -> list[Path]:
    pfx = soc.scope_name
    written: list[Path] = []
    written.extend(_write_layout_bundle(_build_full_soc_clock_layout(soc), out_dir, f"{pfx}_clock_tree"))
    written.extend(_write_layout_bundle(_build_full_soc_reset_layout(soc), out_dir, f"{pfx}_reset_tree"))
    for mname in _soc_mode_names(soc):
        p_mode = out_dir / f"{pfx}_clock_tree_mode_{mname.lower()}.svg"
        p_mode.write_text(_render_svg(_build_full_soc_clock_layout(soc, active_mode_name=mname)), encoding="utf-8")
        written.append(p_mode)
    return written
