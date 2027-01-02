//==============================================================================
// Module      : crg_clk_div_fixed
// Description : Clean Fixed-Ratio Integer Clock Divider (50% Even & Odd Duty).
//               - High-first phase (`clk_pos_q = (next_cnt < HALF_CNT)`) +
//                 `crg_clk_or2(clk_pos_q, clk_neg_q)` for odd ratios:
//                   * Rising edge strictly on master posedge (edge 1) for BOTH
//                     even and odd ratios -> matches PrimeTime/Tempus
//                     `create_generated_clock -divide_by N` with 0° phase error!
//               - DIV_RATIO == 1 instantiates a pure `crg_clk_buf` (no silent /2).
//               - DIV_RATIO < 1 triggers an elaboration-time `$error` (catches
//                 illegal <= 0 and signed 32-bit int overflow such as 2^31).
//               - DFT Stuck-At Scan (`scan_mode=1, atspeed_mode=0`) bypasses to
//                 `clk_in`; At-Speed (`atspeed_mode=1`) keeps dividing when
//                 `BYPASS_IN_ATSPEED=0`.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_div_fixed #(
    parameter int DIV_RATIO         = 2,
    parameter bit BYPASS_IN_ATSPEED = 1'b0,
    /* verilator lint_off UNUSEDPARAM */
    parameter int RST_SYNC_STAGES   = 2
    /* verilator lint_on UNUSEDPARAM */
) (
    input  logic clk_in,
    input  logic rst_n,
    input  logic scan_mode,
    input  logic atspeed_mode,
    output logic clk_out,
    input  logic dft_rst_bypass,
    input  logic dft_rst_n,
    input  logic scan_en
);

    generate
        if (DIV_RATIO < 1) begin : gen_div_illegal
            // Elaboration-time diagnostic: catches <= 0 and signed 32-bit int overflow (e.g. 2^31).
            $error("crg_clk_div_fixed: illegal DIV_RATIO (must be in [1, 2147483647]; check signed 32-bit int overflow)");
        end else if (DIV_RATIO == 1) begin : gen_div1_buf
            /* verilator lint_off UNUSEDSIGNAL */
            logic unused_div1;
            assign unused_div1 = &{1'b0, rst_n, scan_mode, atspeed_mode, scan_en, dft_rst_bypass, dft_rst_n};
            /* verilator lint_on UNUSEDSIGNAL */
            crg_clk_buf u_div1_buf (
                .clk_in  (clk_in),
                .clk_out (clk_out)
            );
        end else begin : gen_div_n
            localparam int CNT_W    = $clog2(DIV_RATIO);
            localparam int HALF_CNT = DIV_RATIO / 2;
            localparam bit IS_ODD   = DIV_RATIO[0];
            localparam logic [CNT_W-1:0] WRAP_VAL = CNT_W'(DIV_RATIO - 1);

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

            logic [CNT_W-1:0] cnt_q;
            logic [CNT_W-1:0] next_cnt;
            logic             clk_pos_q;
            logic             clk_div_wave;
            logic             dft_bypass;

            assign next_cnt = (cnt_q >= WRAP_VAL) ? CNT_W'(0) : (cnt_q + CNT_W'(1));

            // Reset cnt_q to WRAP_VAL so the first posedge after reset enters cnt=0
            // and drives clk_pos_q=1 (rising on master edge 1 with full 50% pulse).
            always_ff @(posedge clk_in or negedge rst_sync_n) begin
                if (!rst_sync_n) begin
                    cnt_q     <= WRAP_VAL;
                    clk_pos_q <= 1'b0;
                end else begin
                    cnt_q     <= next_cnt;
                    clk_pos_q <= (next_cnt < CNT_W'(HALF_CNT));
                end
            end

            if (IS_ODD) begin : gen_odd_duty
                logic clk_neg_q;
                always_ff @(negedge clk_in or negedge rst_sync_n) begin
                    if (!rst_sync_n) begin
                        clk_neg_q <= 1'b0;
                    end else begin
                        clk_neg_q <= clk_pos_q;
                    end
                end
                // High-first OR extends (N-1)/2 posedge high by 0.5 cycle -> N/2 high,
                // rising on master posedge (edge 1) and falling on master negedge (N+1).
                crg_clk_or2 u_odd_clk_or (
                    .clk0    (clk_pos_q),
                    .clk1    (clk_neg_q),
                    .clk_out (clk_div_wave)
                );
            end else begin : gen_even_duty
                assign clk_div_wave = clk_pos_q;
            end

            /* verilator lint_off UNUSEDSIGNAL */
            logic unused_div_scan_en;
            assign unused_div_scan_en = scan_en;
            /* verilator lint_on UNUSEDSIGNAL */

            // Strictly static DFT bypass (NEVER driven by dynamic scan_en -> zero spurious launch edge)
            assign dft_bypass = scan_mode & (BYPASS_IN_ATSPEED ? 1'b1 : (~atspeed_mode));

            crg_dft_clk_mux u_div_out_mux (
                .clk0    (clk_div_wave),
                .clk1    (clk_in),
                .sel     (dft_bypass),
                .clk_out (clk_out)
            );
        end
    endgenerate

endmodule
