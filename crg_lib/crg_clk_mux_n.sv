// Before releasing clk_dead_clr[i], ensure clk_in[i] has returned low at least once.
//==============================================================================
// Module      : crg_clk_mux_n
// Description : Unified Parameterized N-to-1 SystemVerilog Clock Multiplexer
//               (Handles ALL N >= 2, replacing legacy crg_clk_mux2).
//
//   Silicon-Hardened Features:
//     - Takes pre-registered 1-hot select `sel_1hot[NUM_CLK-1:0]` from CSR domain
//       -> ZERO combinational multi-bit decode before synchronizers (`Ac_glitch03`)
//       and ZERO transient multi-channel clock collision!
//     - Automatic Safe-Fallback on Dead/Unlocked Clock (`clk_dead_clr[i]`):
//       If the selected channel `i > 0` stops/unlocks (`clk_dead_clr[i] == 1`),
//       channel `i` immediately gates OFF AND channel 0 (always-alive refclk)
//       automatically takes over glitch-free — ZERO permanent chip deadlock!
//     - Reference domain grants one channel at a time with return acknowledgement.
//     - Dedicated `crg_clk_or2` tree (GF_MUX) & `crg_dft_clk_mux` tree (MUX).
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_mux_n #(
    parameter int NUM_CLK         = 2,
    parameter bit GLITCH_FREE     = 1'b1,
    parameter int DFT_ATSPEED_SEL = 1,
    /* verilator lint_off UNUSEDPARAM */
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2,
    /* verilator lint_on UNUSEDPARAM */
    parameter bit DEAD_ACTIVE_LOW = 1'b0
) (
    input  logic [NUM_CLK-1:0] clk_in,
    input  logic               rst_n,
    input  logic [NUM_CLK-1:0] sel_1hot,      // Registered 1-hot select from CSR domain
    input  logic               scan_mode,
    input  logic               atspeed_mode,
    output logic [NUM_CLK-1:0] active_sel,
    output logic               clk_out,
    input  logic [NUM_CLK-1:0] clk_dead_clr,
    input  logic               dft_rst_bypass,
    input  logic               dft_rst_n
);

    localparam int SEL_W            = (NUM_CLK > 1) ? $clog2(NUM_CLK) : 1;
    localparam int SAFE_ATSPEED_IDX = (DFT_ATSPEED_SEL < NUM_CLK) ? DFT_ATSPEED_SEL : 0;
    localparam int POW2_N           = 1 << SEL_W;
    localparam int OTHER_W          = (NUM_CLK > 1) ? (NUM_CLK - 1) : 1;

    generate
        if (GLITCH_FREE) begin : gen_gf_n
            logic clk_dft_sel;
            crg_dft_clk_mux u_dft_atspeed_mux (
                .clk0    (clk_in[0]),
                .clk1    (clk_in[SAFE_ATSPEED_IDX]),
                .sel     (atspeed_mode),
                .clk_out (clk_dft_sel)
            );

            logic [NUM_CLK-1:0] en_neg;
            logic [NUM_CLK-1:0] grant_q;
            logic [NUM_CLK-1:1] grant_ack;
`ifdef CRG_FORMAL
            always @($global_clock) if (rst_n) assert ($onehot0(grant_q));
`endif
            logic [NUM_CLK-1:0] clk_gated;
            logic [NUM_CLK-1:0] dead_clr_force_n_q;

            for (genvar i = 0; i < NUM_CLK; i++) begin : gen_ch
                localparam logic [OTHER_W-1:0] OTHER_RST_VAL = (i == 0) ? '0 : OTHER_W'(1);

                logic               rst_ch_n;
                logic               en_rst_n;
                logic               sel_match_sync;
                logic [OTHER_W-1:0] other_en_async;
                logic [OTHER_W-1:0] other_en_sync;
                logic               other_active;

                crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_rst_ch (
                    .clk            (clk_in[i]),
                    .rst_in_n       (rst_n),
                    .dft_rst_n      (dft_rst_n),
                    .dft_rst_bypass (dft_rst_bypass),
                    .rst_out_n      (rst_ch_n)
                );

                if (i == 0) begin : gen_ch0_ctrl
                    assign en_rst_n = rst_ch_n;

                    // Synchronize full sel_1hot & clk_dead_clr into always-alive clk_in[0]
                    // so ch0 automatically takes over if the selected channel dies/unlocks.
                    // (Top CSR 1-hot encoder guarantees sel_1hot is always valid 1-hot.)
                    logic [NUM_CLK-1:0] sel_1hot_sync_ch0;
                    logic [NUM_CLK-1:0] dead_clr_sync_ch0, raw_dead_clr_sync_ch0;
                    logic               fallback_to_ch0;

                    crg_cdc_sync #(
                        .WIDTH       (NUM_CLK),
                        .SYNC_STAGES (SYNC_STAGES),
                        .RESET_VAL   (NUM_CLK'(1))
                    ) u_sync_sel_ch0 (
                        .clk     (clk_in[0]),
                        .rst_n   (rst_ch_n),
                        .d_async (sel_1hot),
                        .q_sync  (sel_1hot_sync_ch0)
                    );

                    crg_cdc_sync #(
                        .WIDTH       (NUM_CLK),
                        .SYNC_STAGES (SYNC_STAGES),
                        .RESET_VAL   ({NUM_CLK{DEAD_ACTIVE_LOW}})
                    ) u_sync_dead_ch0 (
                        .clk     (clk_in[0]),
                        .rst_n   (rst_ch_n),
                        .d_async (clk_dead_clr),
                        .q_sync  (raw_dead_clr_sync_ch0)
                    );
                    assign dead_clr_sync_ch0 = DEAD_ACTIVE_LOW ? ~raw_dead_clr_sync_ch0 : raw_dead_clr_sync_ch0;

                    // Guarded dead-clock force-clear in always-alive clk_in[0] domain:
                    // waits 2 extra clk_in[0] cycles after dead_clr_sync_ch0 asserts so any
                    // still-running fast clock shuts down synchronously via u_sync_dead_i
                    // (ZERO ICG glitch), while a genuinely dead clock (stopped LOW or HIGH)
                    // is cleanly cleared and masked out of the OR tree.
                    logic [NUM_CLK-1:0] dead_clr_d1_q;
                    always_ff @(posedge clk_in[0] or negedge rst_ch_n) begin
                        if (!rst_ch_n) begin
                            dead_clr_d1_q    <= '0;
                            dead_clr_force_n_q <= '1;
                        end else begin
                            dead_clr_d1_q    <= dead_clr_sync_ch0 & (~NUM_CLK'(1));
                            dead_clr_force_n_q <= ~(dead_clr_sync_ch0 & dead_clr_d1_q & (~NUM_CLK'(1)));
                        end
                    end
                    /* verilator lint_off UNUSEDSIGNAL */
                    logic unused_dead_ch0;
                    assign unused_dead_ch0 = dead_clr_force_n_q[0];
                    /* verilator lint_on UNUSEDSIGNAL */

                    assign fallback_to_ch0 = (|(sel_1hot_sync_ch0 & dead_clr_sync_ch0));
                    // Serialize requests on the live reference clock. A remote grant
                    // must be observed ON and then OFF before another can issue, or
                    // explicitly cleared via clk_dead_clr (dead_clr_force_n_q[i]=0)
                    // which simultaneously masks clk_gated[i] and resets channel i FFs.
                    logic [NUM_CLK-1:0] wanted;
                    // Forced asynchronous clear can leave a stale ON token in
                    // the return synchronizer. Drain it before reusing the grant.
                    logic [SYNC_STAGES-1:0] drain_q;
                    always_ff @(posedge clk_in[0] or negedge rst_ch_n) begin
                        if (!rst_ch_n) drain_q <= '0;
                        else if (|(grant_q & ~dead_clr_force_n_q)) drain_q <= '1;
                        else drain_q <= drain_q >> 1;
                    end
                    assign wanted = fallback_to_ch0 ? NUM_CLK'(1) : sel_1hot_sync_ch0;
                    always_ff @(posedge clk_in[0] or negedge rst_ch_n) begin
                        if (!rst_ch_n) grant_q <= NUM_CLK'(1);
                        else if (grant_q == '0) begin
                            if (!(|drain_q) && !other_active && !en_neg[0] && $onehot(wanted))
                                grant_q <= wanted;
                        end else if (|(grant_q & ~dead_clr_force_n_q)) begin
                            grant_q <= '0;
                        end else if (grant_q != wanted &&
                                     (grant_q[0] || |(grant_q[NUM_CLK-1:1] & other_en_sync))) begin
                            grant_q <= '0;
                        end
                    end
                    assign sel_match_sync = grant_q[0];
                end else begin : gen_chi_ctrl
                    logic dead_clr_sync_i, raw_dead_clr_sync_i;
                    logic rst_chi_comb_n;

                    crg_rst_and2 u_dead_clr_rst_and (
                        .in0       (rst_ch_n),
                        .in1       (dead_clr_force_n_q[i]),
                        .rst_out_n (rst_chi_comb_n)
                    );

                    // Async-assert (clears dead channel immediately), sync-deassert on clk_in[i] recovery
                    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_en_rst (
                        .clk            (clk_in[i]),
                        .rst_in_n       (rst_chi_comb_n),
                        .dft_rst_n      (dft_rst_n),
                        .dft_rst_bypass (dft_rst_bypass),
                        .rst_out_n      (en_rst_n)
                    );

                    logic sel_bit_sync_i;
                    crg_cdc_sync #(
                        .WIDTH       (1),
                        .SYNC_STAGES (SYNC_STAGES),
                        .RESET_VAL   (1'b0)
                    ) u_sync_sel_match (
                        .clk     (clk_in[i]),
                        .rst_n   (en_rst_n),
                        .d_async (grant_q[i]),
                        .q_sync  (sel_bit_sync_i)
                    );

                    crg_cdc_sync #(
                        .WIDTH       (1),
                        .SYNC_STAGES (SYNC_STAGES),
                        .RESET_VAL   (DEAD_ACTIVE_LOW)
                    ) u_sync_dead_i (
                        .clk     (clk_in[i]),
                        .rst_n   (rst_ch_n),
                        .d_async (clk_dead_clr[i]),
                        .q_sync  (raw_dead_clr_sync_i)
                    );
                    assign dead_clr_sync_i = DEAD_ACTIVE_LOW ? ~raw_dead_clr_sync_i : raw_dead_clr_sync_i;

                    // A disappearing local dead indication must not acknowledge
                    // withdrawal while an old synchronized request can re-enable.
                    logic grant_ack_q;
                    assign grant_ack[i] = grant_ack_q;
                    always_ff @(negedge clk_in[i] or negedge en_rst_n) begin
                        if (!en_rst_n) grant_ack_q <= 1'b0;
                        else grant_ack_q <= sel_bit_sync_i;
                    end
                    assign sel_match_sync = sel_bit_sync_i & (~dead_clr_sync_i);
                end

                // Pack only the (NUM_CLK - 1) other channels (zero dead self-sync FFs)
                if (i == 0) begin : gen_ack_feedback
                    assign other_en_async = grant_ack;
                end else begin : gen_peer_feedback
                    always_comb begin
                        int dst_idx;
                        other_en_async = '0;
                        dst_idx = 0;
                        for (int k = 0; k < NUM_CLK; k++) begin
                            if (k != i) begin
                                other_en_async[dst_idx] = en_neg[k];
                                dst_idx = dst_idx + 1;
                            end
                        end
                    end
                end

                crg_cdc_sync #(
                    .WIDTH       (OTHER_W),
                    .SYNC_STAGES (SYNC_STAGES),
                    .RESET_VAL   (OTHER_RST_VAL)
                ) u_sync_en_vec (
                    .clk     (clk_in[i]),
                    .rst_n   (rst_ch_n),
                    .d_async (other_en_async),
                    .q_sync  (other_en_sync)
                );

                assign other_active = |other_en_sync;

                logic en_neg_ch_q;
                always_ff @(negedge clk_in[i] or negedge en_rst_n) begin
                    if (!en_rst_n) begin
                        en_neg_ch_q <= (i == 0) ? 1'b1 : 1'b0;
                    end else begin
                        en_neg_ch_q <= sel_match_sync & (~other_active);
                    end
                end
                assign en_neg[i] = en_neg_ch_q;

                logic clk_gated_raw;
                crg_icg u_ch_icg (
                    .clk_in  (clk_in[i]),
                    .en      (en_neg_ch_q),
                    .scan_en (1'b0),
                    .clk_out (clk_gated_raw)
                );

                if (i == 0) begin : gen_ch0_out
                    assign clk_gated[0] = clk_gated_raw;
                end else begin : gen_chi_dead_mask
                    // Masks a dead channel even if clk_in[i] stopped HIGH (1'b1) with ICG latch closed
                    crg_clk_and2 u_ch_dead_mask (
                        .clk0    (clk_gated_raw),
                        .clk1    (dead_clr_force_n_q[i]),
                        .clk_out (clk_gated[i])
                    );
                end
            end

            // Balanced binary tree of dedicated crg_clk_or2 cells
            logic [POW2_N-1:0] or_lvl [0:SEL_W];
            always_comb begin
                for (int k = 0; k < POW2_N; k++) begin
                    or_lvl[0][k] = (k < NUM_CLK) ? clk_gated[k] : 1'b0;
                end
            end

            for (genvar lvl = 0; lvl < SEL_W; lvl++) begin : gen_or_lvl
                localparam int STAGE_N = POW2_N >> (lvl + 1);
                for (genvar j = 0; j < STAGE_N; j++) begin : gen_or_node
                    crg_clk_or2 u_clk_or (
                        .clk0    (or_lvl[lvl][2*j]),
                        .clk1    (or_lvl[lvl][2*j+1]),
                        .clk_out (or_lvl[lvl+1][j])
                    );
                end
            end

            assign active_sel = en_neg;

            crg_dft_clk_mux u_dft_bypass (
                .clk0    (or_lvl[SEL_W][0]),
                .clk1    (clk_dft_sel),
                .sel     (scan_mode),
                .clk_out (clk_out)
            );
        end else begin : gen_static_n
            /* verilator lint_off UNUSEDSIGNAL */
            logic unused_static;
            assign unused_static = &{1'b0, rst_n, clk_dead_clr, dft_rst_bypass, dft_rst_n};
            /* verilator lint_on UNUSEDSIGNAL */

            logic [SEL_W-1:0] sel_bin;
            always_comb begin
                sel_bin = '0;
                for (int k = 0; k < NUM_CLK; k++) begin
                    if (sel_1hot[k]) sel_bin = SEL_W'(k);
                end
            end

            logic [SEL_W-1:0] sel_eff;
            assign sel_eff    = scan_mode ? (atspeed_mode ? SEL_W'(SAFE_ATSPEED_IDX) : '0) : sel_bin;
            assign active_sel = NUM_CLK'(1) << sel_eff;

            logic [POW2_N-1:0] mux_lvl [0:SEL_W];
            always_comb begin
                for (int k = 0; k < POW2_N; k++) begin
                    mux_lvl[0][k] = (k < NUM_CLK) ? clk_in[k] : clk_in[0];
                end
            end

            for (genvar lvl = 0; lvl < SEL_W; lvl++) begin : gen_mux_lvl
                localparam int STAGE_N = POW2_N >> (lvl + 1);
                for (genvar j = 0; j < STAGE_N; j++) begin : gen_mux_node
                    crg_dft_clk_mux u_static_mux (
                        .clk0    (mux_lvl[lvl][2*j]),
                        .clk1    (mux_lvl[lvl][2*j+1]),
                        .sel     (sel_eff[lvl]),
                        .clk_out (mux_lvl[lvl+1][j])
                    );
                end
            end

            crg_clk_buf u_out_buf (
                .clk_in  (mux_lvl[SEL_W][0]),
                .clk_out (clk_out)
            );
        end
    endgenerate

endmodule
