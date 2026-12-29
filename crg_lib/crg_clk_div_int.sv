// Check posedge-to-negedge half-cycle timing at the fastest input, including duty distortion.
//==============================================================================
// Module      : crg_clk_div_int
// Description : Dynamic Integer Clock Divider (50% Even & Odd Duty, Glitch-Free).
//               - High-first phase (`next_cnt < next_half_cnt`) + `crg_clk_or2`
//                 for odd ratios -> rising edge strictly on master posedge
//                 (edge 1) for BOTH even and odd ratios (0° phase error vs SDC!).
//               - Glitch-free dynamic ratio transitions (`/1 <-> /N` and
//                 `even <-> odd`):
//                   * On `negedge clk_in` during `at_wrap` (`cnt == div_active - 1`),
//                     `clk_in == 0`, `clk_pos_q == 0`, `clk_neg_q == 0`, and
//                     `clk_div_wave == 0` simultaneously.
//                   * `is_div1_neg_q <= next_is_div1` and `is_odd_neg_q <= next_is_odd`
//                     update ONLY at that negedge (where both MUX inputs are 0!),
//                     guaranteeing ZERO runt pulses on every ratio change.
//               - Hardware `MIN_DIV` & `MAX_DIV` clamp protects STA/DVFS.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_div_int #(
    parameter int DIV_W             = 4,
    parameter int MIN_DIV           = 1,
    parameter int MAX_DIV           = 0,    // 0: unlimited (up to 2^DIV_W - 1)
    parameter int DEFAULT_DIV       = 1,
    parameter bit BYPASS_IN_ATSPEED = 1'b1, // 1 only when MIN_DIV==1; 0 for sub-rate domains
    parameter int SYNC_STAGES       = 2,
    parameter int RST_SYNC_STAGES   = 2
) (
    input  logic             clk_in,
    input  logic             rst_n,
    input  logic [DIV_W-1:0] div_ratio,     // Target ratio (clamped to [MIN_DIV, MAX_DIV])
    input  logic             div_load_tgl,  // 1-bit toggle request from APB CSR
    input  logic             scan_mode,
    input  logic             atspeed_mode,
    output logic             div_ack_tgl,   // 1-bit toggle ack back to APB CSR
    output logic [DIV_W-1:0] div_curr,      // Currently active divide ratio
    output logic             div_busy,      // 1 while ratio update awaits period wrap
    output logic             clk_out,
    input  logic             dft_rst_bypass,
    input  logic             dft_rst_n,
    input  logic             scan_en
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
    localparam logic [DIV_W-1:0] DEF_WRAP    = DEF_DIV_VAL - ONE_VAL;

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

    // 1-bit Toggle CDC synchronizer
    logic load_tgl_sync;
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

    logic [DIV_W-1:0] div_norm;
    logic [DIV_W-1:0] div_active;
    logic [DIV_W-1:0] cnt;
    logic             clk_pos_q;
    logic             clk_neg_q;
    logic             is_div1_neg_q;
    logic             is_odd_neg_q;
    logic             load_ack_q;

    logic             load_pending;
    logic             at_wrap;
    logic [DIV_W-1:0] next_cnt;
    logic [DIV_W-1:0] next_div;
    logic [DIV_W-1:0] next_half_cnt;
    logic             next_is_div1;
    logic             next_is_odd;

    generate
        if ((MAX_DIV > 0) && (MAX_DIV_VAL < {DIV_W{1'b1}})) begin : gen_clamp_max
            always_comb begin
                if (div_ratio < MIN_DIV_VAL)      div_norm = MIN_DIV_VAL;
                else if (div_ratio > MAX_DIV_VAL) div_norm = MAX_DIV_VAL;
                else                              div_norm = div_ratio;
            end
        end else begin : gen_clamp_min
            assign div_norm = (div_ratio < MIN_DIV_VAL) ? MIN_DIV_VAL : div_ratio;
        end
    endgenerate

    logic [DIV_W-1:0] div_latched_q;
    logic             div_cap_q;
    logic             div_cap_en;

    assign load_pending = (load_tgl_sync != load_ack_q);
    assign div_cap_en   = load_pending & (~div_cap_q);

    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            div_latched_q <= DEF_DIV_VAL;
        end else if (div_cap_en) begin
            div_latched_q <= div_norm;
        end
    end

    // Register wrap lookahead before falling-edge selection.
    always_comb begin
        if (at_wrap) begin
            next_cnt = DIV_W'(0);
            next_div = div_cap_q ? div_latched_q : div_active;
        end else begin
            next_cnt = cnt + ONE_VAL;
            next_div = div_active;
        end
        next_half_cnt = next_div >> 1;
        next_is_div1  = (next_div <= ONE_VAL);
        next_is_odd   = next_div[0];
    end

    // High-first phase: clk_pos_q rises on cnt==0, is GUARANTEED 0 at cnt==div_active-1 and /1!
    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            div_active <= DEF_DIV_VAL;
            cnt        <= DEF_WRAP;
            at_wrap    <= 1'b1;
            clk_pos_q  <= 1'b0;
            div_cap_q  <= 1'b0;
            load_ack_q <= 1'b0;
        end else begin
            cnt        <= next_cnt;
            at_wrap    <= (next_cnt >= (next_div - ONE_VAL));
            div_active <= next_div;
            if (div_cap_en) begin
                div_cap_q <= 1'b1;
            end else if (at_wrap && div_cap_q) begin
                div_cap_q  <= 1'b0;
                load_ack_q <= load_tgl_sync;
            end
            clk_pos_q  <= next_is_div1 ? 1'b0 : (next_cnt < next_half_cnt);
        end
    end

    // Negedge FF: extends odd high phase by 0.5 cycle via OR2 AND switches
    // is_div1_neg_q / is_odd_neg_q ONLY at negedge of at_wrap (all clock inputs == 0).
    always_ff @(negedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            clk_neg_q     <= 1'b0;
            is_div1_neg_q <= (DEF_DIV_VAL <= ONE_VAL) ? 1'b1 : 1'b0;
            is_odd_neg_q  <= DEF_DIV_VAL[0];
        end else begin
            clk_neg_q <= div_active[0] ? clk_pos_q : 1'b0;
            if (at_wrap) begin
                is_div1_neg_q <= next_is_div1;
                is_odd_neg_q  <= next_is_odd;
            end
        end
    end

    logic clk_odd_wave;
    logic clk_div_wave;
    logic dft_div_bypass;
    logic bypass_sel;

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

    /* verilator lint_off UNUSEDSIGNAL */
    logic unused_div_scan_en;
    assign unused_div_scan_en = scan_en;
    /* verilator lint_on UNUSEDSIGNAL */

    // Strictly static DFT bypass (NEVER driven by dynamic scan_en -> zero spurious launch edge)
    assign dft_div_bypass = scan_mode & (BYPASS_IN_ATSPEED ? 1'b1 : (~atspeed_mode));
    assign bypass_sel     = dft_div_bypass | is_div1_neg_q;
    assign div_ack_tgl    = load_ack_q;
    assign div_curr       = div_active;
    // Register the status before crossing into APB. The acknowledgement
    // remains the source of truth for completion of a transaction.
    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) div_busy <= 1'b0;
        else div_busy <= load_pending;
    end

    crg_dft_clk_mux u_div_out_mux (
        .clk0    (clk_div_wave),
        .clk1    (clk_in),
        .sel     (bypass_sel),
        .clk_out (clk_out)
    );

endmodule
