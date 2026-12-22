// SYNC_50DUTY with NUM_CH >= 4 above 2 GHz needs explicit half-cycle timing review.
//==============================================================================
// Module      : crg_sync_div_grp
// Description : Phase-Aligned Synchronous Divider Group (Tapeout-Grade).
//
//   Guarantees strict rising-edge phase alignment across NUM_CH sibling clocks
//   derived from the same root clock (e.g., AXI:AHB:APB = 1:2:4 or L2:ACE = 2:4):
//     - Internal `crg_rst_sync` releases ALL channel counters simultaneously
//       on the exact same `clk_in` rising edge.
//     - Hardware per-channel `MIN_DIVS` AND `MAX_DIVS` clamp protects STA/LCM.
//     - Atomic ratio updates via 1-bit toggle-handshake (`sync_upd_tgl` /
//       `upd_ack_tgl`) land ONLY at the exact LCM wrap boundary (`all_wrap`).
//
//   Two hardware modes (parameter MODE_ICG):
//     - MODE_ICG = 1 (SYNC_ICG): Equal-depth single-stage `crg_icg` branches.
//     - MODE_ICG = 0 (SYNC_50DUTY): High-first 50%-duty dividers (`next_cnt < half`)
//       + `crg_clk_or2` odd extension + negedge(at_wrap) glitch-free MUX switch:
//       ALL sibling channels (/1, /2, /3, /4, ...) rise simultaneously on master
//       posedge edge 1 (0° phase error vs PrimeTime/Tempus `-divide_by N`!).
//==============================================================================
`include "crg_lib_defines.svh"

module crg_sync_div_grp #(
    parameter int NUM_CH                          = 3,
    parameter int DIV_W                           = 4,
    parameter bit MODE_ICG                        = 1'b1,
    parameter bit BYPASS_IN_ATSPEED               = 1'b0,
    parameter logic [NUM_CH*DIV_W-1:0] MIN_DIVS     = '0,
    parameter logic [NUM_CH*DIV_W-1:0] MAX_DIVS     = '0,
    parameter logic [NUM_CH*DIV_W-1:0] DEFAULT_DIVS = '0,
    parameter logic [NUM_CH-1:0]       DEFAULT_ENS     = {NUM_CH{1'b1}},
    parameter int                    SYNC_STAGES     = 2,
    parameter int                    RST_SYNC_STAGES = 2,
    parameter bit HAS_HW_REQ = 1'b1,
    parameter bit IS_DYNAMIC = 1'b1
) (
    input  logic                    clk_in,
    input  logic                    rst_n,
    // Packed target ratios [ch*DIV_W +: DIV_W] (held stable during toggle handshake)
    input  logic [NUM_CH*DIV_W-1:0] div_ratios,
    input  logic                    sync_upd_tgl,
    // Per-channel async SW & HW clock-gate enables (synchronized inside clk_in)
    input  logic [NUM_CH-1:0]       sw_clk_en,
    input  logic [NUM_CH-1:0]       hw_clk_req,
    // DFT controls
    input  logic                    scan_mode,
    input  logic                    atspeed_mode,
    input  logic                    scan_en,
    input  logic                    dft_cg_en,
    // Status & outputs
    output logic                    upd_ack_tgl,
    output logic                    grp_busy,
    output logic [NUM_CH-1:0]       clk_en_pulse,
    output logic [NUM_CH-1:0]       clk_out,
    output logic [NUM_CH-1:0]       clk_en_stat,
    input  logic                    dft_rst_bypass,
    input  logic                    dft_rst_n
);

    localparam logic [DIV_W-1:0] ONE_VAL = DIV_W'(1);

    // 0. Synchronize async reset release into clk_in so ALL sibling counters
    //    exit reset on the exact same rising edge (phase-lock invariant).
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

    // 1. CDC-safe 1-bit toggle handshake & per-channel enable synchronization
    logic              upd_tgl_sync;
    logic              upd_ack_q;
    logic              upd_pending;
    logic [NUM_CH-1:0] sw_en_sync;
    logic [NUM_CH-1:0] hw_req_sync;
    logic [NUM_CH-1:0] ch_en_eff;

    if (IS_DYNAMIC) begin : gen_dynamic
        crg_cdc_sync #(
            .WIDTH       (1),
            .SYNC_STAGES (SYNC_STAGES),
            .RESET_VAL   (1'b0)
        ) u_sync_upd_tgl (
            .clk     (clk_in),
            .rst_n   (rst_sync_n),
            .d_async (sync_upd_tgl),
            .q_sync  (upd_tgl_sync)
        );
    end else begin : gen_static
        /* verilator lint_off UNUSEDSIGNAL */
        logic unused_toggle;
        /* verilator lint_on UNUSEDSIGNAL */
        assign unused_toggle = sync_upd_tgl;
        assign upd_tgl_sync = 1'b0;
    end

    crg_cdc_sync #(
        .WIDTH       (NUM_CH),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   (DEFAULT_ENS)
    ) u_sync_sw_en (
        .clk     (clk_in),
        .rst_n   (rst_sync_n),
        .d_async (sw_clk_en),
        .q_sync  (sw_en_sync)
    );

    if (HAS_HW_REQ) begin : gen_hw_req
        crg_cdc_sync #(
            .WIDTH       (NUM_CH),
            .SYNC_STAGES (SYNC_STAGES),
            .RESET_VAL   ({NUM_CH{1'b0}})
        ) u_sync_hw_req (
            .clk     (clk_in),
            .rst_n   (rst_sync_n),
            .d_async (hw_clk_req),
            .q_sync  (hw_req_sync)
        );
    end else begin : gen_no_hw_req
        /* verilator lint_off UNUSEDSIGNAL */
        logic unused_req;
        /* verilator lint_on UNUSEDSIGNAL */
        assign unused_req = |hw_clk_req;
        assign hw_req_sync = '0;
    end

    assign upd_pending = (upd_tgl_sync != upd_ack_q);
    assign upd_ack_tgl = upd_ack_q;
    // Register the status before crossing into APB. The acknowledgement
    // remains the source of truth for completion of a transaction.
    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) grp_busy <= 1'b0;
        else grp_busy <= upd_pending;
    end
    assign ch_en_eff   = sw_en_sync | hw_req_sync;

    // 2. Per-channel synthesis-clean phase-locked counters with [MIN, MAX] clamp
    logic [DIV_W-1:0]  div_act_q   [NUM_CH];
    logic [DIV_W-1:0]  cnt_q       [NUM_CH];
    logic [DIV_W-1:0]  next_div    [NUM_CH];
    logic [DIV_W-1:0]  next_cnt    [NUM_CH];
    logic [NUM_CH-1:0] ch_at_wrap;
    logic              all_wrap;
    logic              grp_cap_q;
    logic              grp_cap_en;
    logic              do_atomic_upd;

    assign all_wrap      = &ch_at_wrap;
    assign grp_cap_en    = upd_pending & (~grp_cap_q);
    assign do_atomic_upd = grp_cap_q & all_wrap;

    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            grp_cap_q <= 1'b0;
            upd_ack_q <= 1'b0;
        end else if (grp_cap_en) begin
            grp_cap_q <= 1'b1;
        end else if (do_atomic_upd) begin
            grp_cap_q <= 1'b0;
            upd_ack_q <= upd_tgl_sync;
        end
    end

    logic [NUM_CH-1:0] pulse_q;

    generate
        for (genvar i = 0; i < NUM_CH; i++) begin : gen_ch_cnt
            localparam logic [DIV_W-1:0] RAW_MIN_I = MIN_DIVS[i*DIV_W +: DIV_W];
            localparam logic [DIV_W-1:0] RAW_MAX_I = MAX_DIVS[i*DIV_W +: DIV_W];
            localparam logic [DIV_W-1:0] RAW_DEF_I = DEFAULT_DIVS[i*DIV_W +: DIV_W];
            localparam logic [DIV_W-1:0] MIN_I     = (RAW_MIN_I == '0) ? ONE_VAL : RAW_MIN_I;
            localparam logic [DIV_W-1:0] MAX_I     = (RAW_MAX_I == '0) ? {DIV_W{1'b1}} : RAW_MAX_I;
            localparam logic [DIV_W-1:0] DEF_CLAMP = (RAW_DEF_I < MIN_I) ? MIN_I
                                                     : ((RAW_DEF_I > MAX_I) ? MAX_I : RAW_DEF_I);
            localparam logic [DIV_W-1:0] DEF_WRAP  = DEF_CLAMP - ONE_VAL;

            logic [DIV_W-1:0] req_i;
            logic [DIV_W-1:0] req_clamped;

            assign req_i = div_ratios[i*DIV_W +: DIV_W];
            if (MAX_I < {DIV_W{1'b1}}) begin : gen_clamp_hi
                always_comb begin
                    if (req_i < MIN_I)      req_clamped = MIN_I;
                    else if (req_i > MAX_I) req_clamped = MAX_I;
                    else                    req_clamped = req_i;
                end
            end else begin : gen_clamp_lo_only
                always_comb begin
                    if (req_i < MIN_I) req_clamped = MIN_I;
                    else               req_clamped = req_i;
                end
            end

            logic [DIV_W-1:0] div_latched_q;
            always_ff @(posedge clk_in or negedge rst_sync_n) begin
                if (!rst_sync_n) begin
                    div_latched_q <= DEF_CLAMP;
                end else if (grp_cap_en) begin
                    div_latched_q <= req_clamped;
                end
            end

            assign ch_at_wrap[i] = (cnt_q[i] >= (div_act_q[i] - ONE_VAL));

            always_comb begin
                if (do_atomic_upd) begin
                    next_div[i] = div_latched_q;
                    next_cnt[i] = DIV_W'(0);
                end else begin
                    next_div[i] = div_act_q[i];
                    next_cnt[i] = ch_at_wrap[i] ? DIV_W'(0) : (cnt_q[i] + ONE_VAL);
                end
            end

            always_ff @(posedge clk_in or negedge rst_sync_n) begin
                if (!rst_sync_n) begin
                    div_act_q[i] <= DEF_CLAMP;
                    cnt_q[i]     <= DEF_WRAP;
                    pulse_q[i]   <= 1'b0;
                end else begin
                    div_act_q[i] <= next_div[i];
                    cnt_q[i]     <= next_cnt[i];
                    pulse_q[i]   <= do_atomic_upd | ch_at_wrap[i];
                end
            end
        end
    endgenerate

    logic dft_bypass_div;
    // Strictly static DFT bypass on clock MUX (NEVER driven by dynamic scan_en -> zero spurious launch edge)
    assign dft_bypass_div = scan_mode & (BYPASS_IN_ATSPEED ? 1'b1 : (~atspeed_mode));
    assign clk_en_pulse   = (dft_bypass_div | (scan_mode & scan_en))
                            ? {NUM_CH{1'b1}}
                            : (pulse_q & (ch_en_eff | {NUM_CH{dft_cg_en}}));

    // 3. Per-channel balanced clock output generation
    generate
        if (MODE_ICG) begin : gen_sync_icg
            // 1-cycle settled per-channel enable status (pure FF Q-pin -> CDC-clean to APB)
            always_ff @(posedge clk_in or negedge rst_sync_n) begin
                if (!rst_sync_n) begin
                    clk_en_stat <= DEFAULT_ENS;
                end else begin
                    clk_en_stat <= ch_en_eff;
                end
            end

            for (genvar i = 0; i < NUM_CH; i++) begin : gen_ch
                logic ch_icg_en;
                assign ch_icg_en = (pulse_q[i] & (ch_en_eff[i] | dft_cg_en)) | dft_bypass_div;

                crg_icg u_sync_icg (
                    .clk_in  (clk_in),
                    .en      (ch_icg_en),
                    .scan_en (scan_en),
                    .clk_out (clk_out[i])
                );
            end
        end else begin : gen_sync_50duty
            for (genvar i = 0; i < NUM_CH; i++) begin : gen_ch
                localparam logic [DIV_W-1:0] RAW_MIN_I = MIN_DIVS[i*DIV_W +: DIV_W];
                localparam logic [DIV_W-1:0] RAW_MAX_I = MAX_DIVS[i*DIV_W +: DIV_W];
                localparam logic [DIV_W-1:0] RAW_DEF_I = DEFAULT_DIVS[i*DIV_W +: DIV_W];
                localparam logic [DIV_W-1:0] MIN_I     = (RAW_MIN_I == '0) ? ONE_VAL : RAW_MIN_I;
                localparam logic [DIV_W-1:0] MAX_I     = (RAW_MAX_I == '0) ? {DIV_W{1'b1}} : RAW_MAX_I;
                localparam logic [DIV_W-1:0] DEF_I     = (RAW_DEF_I < MIN_I) ? MIN_I
                                                         : ((RAW_DEF_I > MAX_I) ? MAX_I : RAW_DEF_I);

                logic             clk_pos_q;
                logic             clk_neg_q;
                logic             is_div1_neg_q;
                logic             is_odd_neg_q;
                logic             ch_en_neg_q;
                logic [DIV_W-1:0] next_half_cnt;
                logic             next_is_div1;
                logic             next_is_odd;
                logic             clk_odd_wave;
                logic             clk_div_wave;
                logic             clk_pre_icg;

                assign next_half_cnt = next_div[i] >> 1;
                assign next_is_div1  = (next_div[i] <= ONE_VAL);
                assign next_is_odd   = next_div[i][0];

                // High-first waveform: ALL channels rise simultaneously on cnt==0!
                always_ff @(posedge clk_in or negedge rst_sync_n) begin
                    if (!rst_sync_n) begin
                        clk_pos_q <= 1'b0;
                    end else begin
                        clk_pos_q <= next_is_div1 ? 1'b0 : (next_cnt[i] < next_half_cnt);
                    end
                end

                // Negedge FF: extends odd high pulse via OR2, switches bypass/odd MUX
                // strictly at negedge of ch_at_wrap, and retimes ch_en_eff by 0.5 cycle
                // before u_sync_out_icg (eliminates root->genclk 0-cycle latch race).
                always_ff @(negedge clk_in or negedge rst_sync_n) begin
                    if (!rst_sync_n) begin
                        clk_neg_q     <= 1'b0;
                        is_div1_neg_q <= (DEF_I <= ONE_VAL) ? 1'b1 : 1'b0;
                        is_odd_neg_q  <= DEF_I[0];
                        ch_en_neg_q   <= DEFAULT_ENS[i];
                    end else begin
                        clk_neg_q   <= div_act_q[i][0] ? clk_pos_q : 1'b0;
                        ch_en_neg_q <= ch_en_eff[i];
                        if (ch_at_wrap[i]) begin
                            is_div1_neg_q <= next_is_div1;
                            is_odd_neg_q  <= next_is_odd;
                        end
                    end
                end

                crg_clk_or2 u_odd_clk_or (
                    .clk0    (clk_pos_q),
                    .clk1    (clk_neg_q),
                    .clk_out (clk_odd_wave)
                );

                crg_dft_clk_mux u_odd_even_mux (
                    .clk0    (clk_pos_q),
                    .clk1    (clk_odd_wave),
                    .sel     (is_odd_neg_q),
                    .clk_out (clk_div_wave)
                );

                crg_dft_clk_mux u_div_mux (
                    .clk0    (clk_div_wave),
                    .clk1    (clk_in),
                    .sel     (dft_bypass_div | is_div1_neg_q),
                    .clk_out (clk_pre_icg)
                );

                // Safe low-phase settled status: only reflects 0 after clk_pre_icg is
                // guaranteed LOW (or bypassed to /1), preventing half-pulse clipping on slow divs.
                always_ff @(posedge clk_in or negedge rst_sync_n) begin
                    if (!rst_sync_n) begin
                        clk_en_stat[i] <= DEFAULT_ENS[i];
                    end else if (is_div1_neg_q || (!clk_pos_q && !clk_neg_q)) begin
                        clk_en_stat[i] <= ch_en_neg_q;
                    end
                end

                crg_icg u_sync_out_icg (
                    .clk_in  (clk_pre_icg),
                    .en      (ch_en_neg_q | dft_cg_en),
                    .scan_en (scan_en),
                    .clk_out (clk_out[i])
                );
            end
        end
    endgenerate

endmodule
