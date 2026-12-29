//==============================================================================
// Module      : crg_clken_gen
// Description : ARM-Style Synchronous Clock-Enable Pulse Divider (ACLKEN /
//               HCLKEN / PCLKEN / ATCLKEN) — Tapeout CDC & DFT Clean.
//
//   Generates a glitch-free, 1-parent-cycle-wide periodic enable pulse every N
//   cycles of `clk_in` so downstream ARM/AMBA IP flops remain on the single
//   high-speed synchronous clock tree (ZERO extra generated clock tree, ZERO
//   CTS skew penalty, ZERO CDC bridge needed!).
//
//   - Internal `crg_rst_sync` synchronizes `rst_n` release to `clk_in`.
//   - LEADING_EDGE = 1'b1 (ARM AMBA convention): asserts on `cnt == div - 1`.
//   - LEADING_EDGE = 1'b0 (Aligned convention): asserts on `cnt == 0`.
//   - DFT At-Speed MCP safe:
//       * Stuck-At (`scan_mode=1, atspeed_mode=0`) or Scan Shift (`scan_en=1`):
//         forces `clken_out = 1'b1` for full ATPG observability/shift.
//       * At-Speed Capture (`scan_mode=1, atspeed_mode=1, scan_en=0, dft_cg_en=1`):
//         preserves true `/N` pulse cadence (bypasses SW/HW gating only!) so
//         N-cycle multicycle paths are NEVER overclocked Nx!
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clken_gen #(
    parameter int DIV_W        = 4,
    parameter int MIN_DIV      = 1,
    parameter int MAX_DIV      = 0,     // 0: unlimited (up to 2^DIV_W - 1)
    parameter int DEFAULT_DIV  = 2,
    parameter bit DEFAULT_EN   = 1'b1,
    parameter bit LEADING_EDGE    = 1'b1,
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2,
    parameter bit HAS_HW_REQ = 1'b1,
    parameter bit IS_DYNAMIC = 1'b1
) (
    input  logic             clk_in,        // High-speed synchronous parent clock
    input  logic             rst_n,         // Active-low async reset (DFT-bypassed)
    input  logic [DIV_W-1:0] div_ratio,     // Target divide ratio ([MIN_DIV, MAX_DIV])
    input  logic             div_load_tgl,  // 1-bit toggle request from APB CSR
    input  logic             sw_en,         // Async SW enable (2-FF synced internally)
    input  logic             hw_req,        // Optional HW auto-CG request (0 if unused)
    input  logic             scan_mode,     // 1: scan/ATPG mode
    input  logic             dft_cg_en,     // 1: bypass SW/HW gating during DFT
    output logic             div_ack_tgl,   // 1-bit toggle ack back to APB CSR
    output logic [DIV_W-1:0] div_curr,      // Currently active divide ratio
    output logic             div_busy,      // 1 while ratio update awaits wrap boundary
    output logic             clken_out,     // Synchronous 1-cycle enable pulse
    output logic             clk_en_stat,   // 1-cycle settled enable status (pure FF Q-pin)
    input  logic             atspeed_mode,
    input  logic             scan_en,
    input  logic             dft_rst_bypass,
    input  logic             dft_rst_n
);

    localparam logic [DIV_W-1:0] ONE_VAL     = DIV_W'(1);
    localparam logic [DIV_W-1:0] ALL_ONES    = {DIV_W{1'b1}};
    localparam int               MAX_ENC     = int'(ALL_ONES);
    localparam int               EFF_MIN     = (MIN_DIV < 1) ? 1 : ((MIN_DIV > MAX_ENC) ? MAX_ENC : MIN_DIV);
    localparam int               EFF_MAX     = (MAX_DIV <= 0 || MAX_DIV > MAX_ENC) ? MAX_ENC
                                               : ((MAX_DIV < EFF_MIN) ? EFF_MIN : MAX_DIV);
    localparam int               EFF_DEF     = (DEFAULT_DIV < EFF_MIN) ? EFF_MIN
                                               : ((DEFAULT_DIV > EFF_MAX) ? EFF_MAX : DEFAULT_DIV);
    localparam logic [DIV_W-1:0] MIN_DIV_VAL = DIV_W'(EFF_MIN);
    localparam logic [DIV_W-1:0] MAX_DIV_VAL = DIV_W'(EFF_MAX);
    localparam logic [DIV_W-1:0] DEF_DIV_VAL = DIV_W'(EFF_DEF);

    // 0. Synchronize async reset release into clk_in domain
    logic rst_sync_n;
    crg_rst_sync #(
        .SYNC_STAGES (RST_SYNC_STAGES)
    ) u_sync_rst (
        .clk            (clk_in),
        .rst_in_n       (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (rst_sync_n)
    );

    // 1. CDC-clean synchronizers for toggle request, SW enable & HW auto-CG request
    logic load_tgl_sync;
    logic sw_en_sync;
    logic hw_req_sync;
    logic en_eff;

    if (IS_DYNAMIC) begin : gen_dynamic
        crg_cdc_sync #(
            .WIDTH       (1),
            .SYNC_STAGES (SYNC_STAGES),
            .RESET_VAL   (1'b0)
        ) u_sync_load_tgl (
            .clk     (clk_in),
            .rst_n   (rst_sync_n),
            .d_async (div_load_tgl),
            .q_sync  (load_tgl_sync)
        );
    end else begin : gen_static
        /* verilator lint_off UNUSEDSIGNAL */
        logic unused_toggle;
        /* verilator lint_on UNUSEDSIGNAL */
        assign unused_toggle = div_load_tgl;
        assign load_tgl_sync = 1'b0;
    end

    crg_cdc_sync #(
        .WIDTH       (1),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   (DEFAULT_EN)
    ) u_sync_sw_en (
        .clk     (clk_in),
        .rst_n   (rst_sync_n),
        .d_async (sw_en),
        .q_sync  (sw_en_sync)
    );

    if (HAS_HW_REQ) begin : gen_hw_req
        crg_cdc_sync #(
            .WIDTH       (1),
            .SYNC_STAGES (SYNC_STAGES),
            .RESET_VAL   (1'b0)
        ) u_sync_hw_req (
            .clk     (clk_in),
            .rst_n   (rst_sync_n),
            .d_async (hw_req),
            .q_sync  (hw_req_sync)
        );
    end else begin : gen_no_hw_req
        /* verilator lint_off UNUSEDSIGNAL */
        logic unused_req;
        /* verilator lint_on UNUSEDSIGNAL */
        assign unused_req = |hw_req;
        assign hw_req_sync = '0;
    end

    assign en_eff = sw_en_sync | hw_req_sync | dft_cg_en;

    // 2. Synchronous wrap-aligned counter & registered 1-cycle enable pulse
    logic [DIV_W-1:0] div_act_q;
    logic [DIV_W-1:0] cnt_q;
    logic             ack_tgl_q;
    logic             clken_q;

    logic             upd_pending;
    logic             at_wrap;
    logic [DIV_W-1:0] clamped_req;
    logic [DIV_W-1:0] next_div;
    logic [DIV_W-1:0] next_cnt;
    logic             next_pulse;

    logic [DIV_W-1:0] div_latched_q;
    logic             div_cap_q;
    logic             div_cap_en;

    assign upd_pending = (load_tgl_sync != ack_tgl_q);
    assign div_cap_en  = upd_pending & (~div_cap_q);
    assign at_wrap     = (cnt_q >= (div_act_q - ONE_VAL));

    generate
        if ((MAX_DIV > 0) && (MAX_DIV_VAL < {DIV_W{1'b1}})) begin : gen_clamp_max
            always_comb begin
                if (div_ratio < MIN_DIV_VAL)      clamped_req = MIN_DIV_VAL;
                else if (div_ratio > MAX_DIV_VAL) clamped_req = MAX_DIV_VAL;
                else                              clamped_req = div_ratio;
            end
        end else begin : gen_clamp_min
            assign clamped_req = (div_ratio < MIN_DIV_VAL) ? MIN_DIV_VAL : div_ratio;
        end
    endgenerate

    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            div_latched_q <= DEF_DIV_VAL;
        end else if (div_cap_en) begin
            div_latched_q <= clamped_req;
        end
    end

    always_comb begin
        if (at_wrap) begin
            next_cnt = DIV_W'(0);
            next_div = div_cap_q ? div_latched_q : div_act_q;
        end else begin
            next_cnt = cnt_q + ONE_VAL;
            next_div = div_act_q;
        end

        if (LEADING_EDGE) begin
            next_pulse = (next_cnt == (next_div - ONE_VAL));
        end else begin
            next_pulse = (next_cnt == DIV_W'(0));
        end
    end

    localparam logic INIT_CLKEN = LEADING_EDGE
        ? ((DEF_DIV_VAL == ONE_VAL) ? DEFAULT_EN : 1'b0)
        : DEFAULT_EN;

    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            div_act_q   <= DEF_DIV_VAL;
            cnt_q       <= DIV_W'(0);
            div_cap_q   <= 1'b0;
            ack_tgl_q   <= 1'b0;
            clken_q     <= INIT_CLKEN;
            clk_en_stat <= DEFAULT_EN;
        end else begin
            div_act_q   <= next_div;
            cnt_q       <= next_cnt;
            if (div_cap_en) begin
                div_cap_q <= 1'b1;
            end else if (at_wrap && div_cap_q) begin
                div_cap_q <= 1'b0;
                ack_tgl_q <= load_tgl_sync;
            end
            clken_q     <= en_eff & next_pulse;
            clk_en_stat <= sw_en_sync | hw_req_sync;
        end
    end

    logic force_clken_hi;
    // Force clken=1 ONLY in Stuck-At scan OR scan shift (scan_mode=1).
    // Functional mode (scan_mode=0) & At-Speed Capture (scan_mode=1, atspeed_mode=1, scan_en=0)
    // ALWAYS preserve true /N cadence (even if dft_cg_en=1) -> NEVER overclocks N-cycle MCPs!
    assign force_clken_hi = scan_mode & ((~atspeed_mode) | scan_en);

    assign div_ack_tgl = ack_tgl_q;
    assign div_curr    = div_act_q;
    // Register the status before crossing into APB. The acknowledgement
    // remains the source of truth for completion of a transaction.
    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) div_busy <= 1'b0;
        else div_busy <= upd_pending;
    end
    assign clken_out   = force_clken_hi ? 1'b1 : clken_q;

endmodule
