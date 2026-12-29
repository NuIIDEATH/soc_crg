//==============================================================================
// Module      : crg_clk_obs
// Description : Silicon Bring-Up Clock Observation / Debug Bus Monitor Output.
//               - Balanced `crg_dft_clk_mux` binary tree + dedicated `scan_clk`
//                 bypass mux (`u_obs_scan_mux`).
//               - Single `crg_rst_sync` + direct `crg_cdc_sync` + `crg_icg`
//                 (eliminates redundant nested reset synchronizer!).
//               - Safe bounded prescaler width (capped at 16 stages -> up to
//                 /65536; avoids 63-bit 2 GHz adder STA failure!).
//               - Default `ALLOW_DIV1 = 1'b0` (Debug-Bus Safe): pure FF Q-pin.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_obs #(
    parameter int NUM_CLK    = 4,
    parameter int SEL_W      = (NUM_CLK > 1) ? $clog2(NUM_CLK) : 1,
    parameter int DIV_W       = 3,
    parameter bit ALLOW_DIV1      = 1'b0,
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2
) (
    input  logic [NUM_CLK-1:0] clk_in,
    input  logic               scan_clk,
    input  logic               rst_n,
    input  logic               obs_en,
    input  logic [SEL_W-1:0]   obs_sel,
    input  logic [DIV_W-1:0]   obs_div_pow2,
    input  logic               scan_mode,
    input  logic               scan_en,
    input  logic               dft_cg_en,
    output logic               clk_obs_out,
    input  logic               dft_rst_bypass,
    input  logic               dft_rst_n
);

    localparam int POW2_N    = 1 << SEL_W;
    localparam int RAW_STAGE = (1 << DIV_W) - 1;
    localparam int MAX_STAGE = (RAW_STAGE > 16) ? 16 : ((RAW_STAGE < 1) ? 1 : RAW_STAGE);

    // 1. Balanced binary clock-mux tree (power-of-2 padded)
    logic [POW2_N-1:0] mux_lvl [0:SEL_W];
    always_comb begin
        for (int i = 0; i < POW2_N; i++) begin
            mux_lvl[0][i] = (i < NUM_CLK) ? clk_in[i] : clk_in[0];
        end
    end

    generate
        for (genvar lvl = 0; lvl < SEL_W; lvl++) begin : gen_lvl
            localparam int STAGE_N = POW2_N >> (lvl + 1);
            for (genvar j = 0; j < STAGE_N; j++) begin : gen_mux
`ifdef CRG_TECH_FPGA
                assign mux_lvl[lvl+1][j] = obs_sel[lvl] ? mux_lvl[lvl][2*j+1] : mux_lvl[lvl][2*j];
`else
                crg_dft_clk_mux u_obs_mux (
                    .clk0    (mux_lvl[lvl][2*j]),
                    .clk1    (mux_lvl[lvl][2*j+1]),
                    .sel     (obs_sel[lvl]),
                    .clk_out (mux_lvl[lvl+1][j])
                );
`endif
            end
        end
    endgenerate

    // 2. Dedicated ATPG scan clock bypass mux
    logic clk_mux_out;
    logic clk_selected;
    logic clk_gated_in;
    assign clk_mux_out = mux_lvl[SEL_W][0];

`ifdef CRG_TECH_FPGA
    assign clk_selected = scan_mode ? scan_clk : clk_mux_out;
`else
    crg_dft_clk_mux u_obs_scan_mux (
        .clk0    (clk_mux_out),
        .clk1    (scan_clk),
        .sel     (scan_mode),
        .clk_out (clk_selected)
    );
`endif

    // 3. Single reset synchronizer + CDC-safe input ICG & div_pow2 synchronizer
    logic               rst_sync_n;
    logic               obs_en_sync;
    logic [DIV_W-1:0]   obs_div_sync;

    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_rst (
        .clk            (clk_selected),
        .rst_in_n       (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (rst_sync_n)
    );

    crg_cdc_sync #(.WIDTH(1), .SYNC_STAGES(SYNC_STAGES), .RESET_VAL(1'b0)) u_sync_obs_en (
        .clk     (clk_selected),
        .rst_n   (rst_sync_n),
        .d_async (obs_en),
        .q_sync  (obs_en_sync)
    );

    crg_cdc_sync #(.WIDTH(DIV_W), .SYNC_STAGES(SYNC_STAGES), .RESET_VAL({DIV_W{1'b0}})) u_sync_obs_div (
        .clk     (clk_selected),
        .rst_n   (rst_sync_n),
        .d_async (obs_div_pow2),
        .q_sync  (obs_div_sync)
    );

    // Intentional registered feedback from obs_out_q to u_obs_in_icg.en:
    // drain a high tap on the next selected edge before closing the gate.
    // The output FF breaks the feedback path, so there is no combinational loop.
    logic obs_out_q;
    crg_icg u_obs_in_icg (
        .clk_in  (clk_selected),
        .en      (obs_en_sync | obs_out_q),
        .scan_en (scan_en | dft_cg_en),
        .clk_out (clk_gated_in)
    );

    // 4. Bounded prescaler (<=16 bits) + glitch-free single-FF Q output
    logic [MAX_STAGE-1:0] div_cnt_q;
    logic                 tap_bit;

    generate
        if (MAX_STAGE <= 1) begin : gen_tap_1b
            assign tap_bit = div_cnt_q[0];
            if (!ALLOW_DIV1) begin : gen_unused_div_sync
                /* verilator lint_off UNUSEDSIGNAL */
                logic [DIV_W-1:0] unused_obs_div_sync;
                assign unused_obs_div_sync = obs_div_sync;
                /* verilator lint_on UNUSEDSIGNAL */
            end
        end else begin : gen_tap_multi
            // Constant tap indices after unrolling. Saturate at both endpoints.
            always_comb begin
                logic [DIV_W-1:0] tap_idx;
                tap_bit = div_cnt_q[0];
                for (int i = 1; i < MAX_STAGE; i++) begin
                    tap_idx = DIV_W'(i);
                    if (obs_div_sync > tap_idx) tap_bit = div_cnt_q[i];
                end
            end
        end
    endgenerate

    always_ff @(posedge clk_gated_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            div_cnt_q <= '0;
            obs_out_q <= 1'b0;
        end else begin
            div_cnt_q <= div_cnt_q + MAX_STAGE'(1);
            obs_out_q <= (obs_en_sync | scan_en | dft_cg_en) & tap_bit;
        end
    end

    generate
        if (ALLOW_DIV1) begin : gen_allow_div1
            // Latch bypass select only while both mux inputs are quiescent LOW
            // to prevent multi-bit CDC skew or mid-pulse glitch on u_obs_div1_mux.
            logic bypass_div1_q;
            always_ff @(posedge clk_selected or negedge rst_sync_n) begin
                if (!rst_sync_n) begin
                    bypass_div1_q <= 1'b0;
                end else if (!obs_en_sync && !obs_out_q) begin
                    bypass_div1_q <= (obs_div_sync == '0);
                end
            end
            logic bypass_div1;
            assign bypass_div1 = (~scan_mode) & bypass_div1_q;
`ifdef CRG_TECH_FPGA
            assign clk_obs_out = bypass_div1 ? clk_gated_in : obs_out_q;
`else
            crg_dft_clk_mux u_obs_div1_mux (
                .clk0    (obs_out_q),
                .clk1    (clk_gated_in),
                .sel     (bypass_div1),
                .clk_out (clk_obs_out)
            );
`endif
        end else begin : gen_debug_bus_safe
            assign clk_obs_out = obs_out_q;
        end
    endgenerate

endmodule
