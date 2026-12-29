//==============================================================================
// Module      : crg_occ
// Description : On-Chip Clock Controller (OCC) Wrapper for ASIC DFT.
//
//   Silicon-Hardened Behavioral Model (zero bare combo gates on clock path):
//     - Fixed `cap_mask_q` shift register: shifts BOTH `0` and `1` from `occ_si`
//       (defaults to `1'b1` when unconnected so standalone benches still fire
//       all `CAPTURE_PULSES` without extra stimulus).
//     - Shift enable is sampled during the low scan phase, including parked LOW.
//       Synchronize that level into fast_clk before enabling capture.
//     - Clean `occ_bypass` semantics:
//         * `scan_mode=0`                             -> free-running `fast_clk`
//         * `scan_mode=1, atspeed_mode=0`             -> `scan_clk` (Stuck-At)
//         * `scan_mode=1, atspeed_mode=1, occ_bypass=1` -> free-running `fast_clk`
//                                                        (MBIST / PLL ATE characterization)
//         * `scan_mode=1, atspeed_mode=1, occ_bypass=0` -> OCC Shift/Capture burst
//     - Synchronized reset release in BOTH `fast_clk` and `scan_clk` domains.
//     - Under `CRG_TECH_DFT_OCC`, instantiates Tessent / DFTMAX `dft_occ_macro`.
//     - Keep the mask stable and scan_en low through synchronization, capture
//       and the last falling edge. Resume shift only after completion settles.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_occ #(
    parameter int CAPTURE_PULSES  = 2,
    /* verilator lint_off UNUSEDPARAM */
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2
    /* verilator lint_on UNUSEDPARAM */
) (
    input  logic fast_clk,
    input  logic scan_clk,
    input  logic rst_n,
    input  logic scan_mode,
    input  logic atpg_mode,
    input  logic atspeed_mode,
    input  logic scan_en,
    input  logic occ_bypass,
    output logic clk_out,
    // Tessent / DFTMAX OCC clock-chain scan ports (default 1'b1 -> shift all-1s)
    input  logic occ_si,
    output logic occ_so,
    input  logic dft_rst_bypass,
    input  logic dft_rst_n
);

`ifdef CRG_TECH_DFT_OCC
    logic occ_rst_n;
    crg_dft_rst_mux u_occ_dft_rst_mux (
        .func_rst_n     (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (occ_rst_n)
    );

    dft_occ_macro #(
        .CAPTURE_PULSES (CAPTURE_PULSES)
    ) u_occ_macro (
        .fast_clk     (fast_clk),
        .slow_clk     (scan_clk),
        .rst_n        (occ_rst_n),
        .scan_mode    (scan_mode),
        .atpg_mode    (atpg_mode),
        .atspeed_mode (atspeed_mode),
        .scan_en      (scan_en),
        .occ_bypass   (occ_bypass),
        .si           (occ_si),
        .so           (occ_so),
        .occ_clk_out  (clk_out)
    );

`else
    localparam int CNT_W  = (CAPTURE_PULSES > 1) ? ($clog2(CAPTURE_PULSES + 1)) : 2;
    localparam int MASK_W = (CAPTURE_PULSES > 0) ? CAPTURE_PULSES : 1;
    localparam logic [CNT_W-1:0] CAP_LIM = CNT_W'(CAPTURE_PULSES);
    localparam logic [CNT_W-1:0] CAP_ONE = CNT_W'(1);

    logic rst_fast_sync_n;
    logic rst_scan_sync_n;

    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_rst (
        .clk            (fast_clk),
        .rst_in_n       (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (rst_fast_sync_n)
    );

    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_rst_scan (
        .clk            (scan_clk),
        .rst_in_n       (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (rst_scan_sync_n)
    );

    logic use_atspeed;
    logic use_scan_clk;
    logic use_fast_bypass;
    assign use_atspeed     = scan_mode & atpg_mode & atspeed_mode & (~occ_bypass);
    assign use_fast_bypass = scan_mode & atspeed_mode & occ_bypass;
    assign use_scan_clk    = scan_mode & ((~atspeed_mode) | ((~atpg_mode) & (~occ_bypass)));

    // Shiftable capture-pulse mask (shifts both 0 and 1 on posedge scan_clk when scan_mode & scan_en)
    logic [MASK_W-1:0] cap_mask_q;
    generate
        if (MASK_W > 1) begin : gen_cap_mask_vec
            always_ff @(posedge scan_clk or negedge rst_scan_sync_n) begin
                if (!rst_scan_sync_n) begin
                    cap_mask_q <= {MASK_W{1'b1}};
                end else if (scan_mode && scan_en) begin
                    cap_mask_q <= {cap_mask_q[MASK_W-2:0], occ_si};
                end
            end
        end else begin : gen_cap_mask_1b
            always_ff @(posedge scan_clk or negedge rst_scan_sync_n) begin
                if (!rst_scan_sync_n) begin
                    cap_mask_q <= 1'b1;
                end else if (scan_mode && scan_en) begin
                    cap_mask_q <= occ_si;
                end
            end
        end
    endgenerate
    assign occ_so = cap_mask_q[MASK_W-1];

    // Fast-domain Slow->Fast & Fast->Slow handover guards (works with BOTH ATE
    // stopped-LOW scan_clk AND free-running scan_clk without extra scan edges).
    logic             scan_icg_en;
    logic             se_sync;
    logic             se_sync_d1_q;
    logic             shift_active;
    logic             capture_done_q;
    localparam int IDX_W = (MASK_W > 1) ? $clog2(MASK_W) : 1;
    logic             capture_armed_q;
    logic [CNT_W-1:0] cap_cnt_q;
    logic             fast_cap_en_q;
    logic             fast_clk_en;

    // A low-transparent latch accepts scan_en even after scan_clk parks low.
    // Hold scan_en low until capture_done_q settles and the last pulse ends.
`ifndef SYNTHESIS
    initial shift_active = 1'b0;
`endif
    // Intentional transparent latch with a separate simulation initializer.
    /* verilator lint_off LATCH */
    always @(scan_clk or scan_en) if (!scan_clk) shift_active = scan_en;
    /* verilator lint_on LATCH */
    assign scan_icg_en = use_atspeed & shift_active & capture_done_q;

    crg_cdc_sync #(.WIDTH(1), .SYNC_STAGES(SYNC_STAGES), .RESET_VAL(1'b1)) u_sync_se (
        .clk     (fast_clk),
        .rst_n   (rst_fast_sync_n),
        .d_async (shift_active),
        .q_sync  (se_sync)
    );

    always_ff @(posedge fast_clk or negedge rst_fast_sync_n) begin
        if (!rst_fast_sync_n) begin
            se_sync_d1_q    <= 1'b1;
            capture_done_q  <= 1'b1;
            capture_armed_q <= 1'b0;
            cap_cnt_q       <= '0;
            fast_cap_en_q   <= 1'b0;
        end else begin
            se_sync_d1_q <= se_sync;
            if (!use_atspeed || se_sync) begin
                capture_armed_q <= 1'b0;
                capture_done_q <= !fast_cap_en_q;
                cap_cnt_q       <= '0;
                fast_cap_en_q   <= 1'b0;
            end else if (!capture_armed_q) begin
                fast_cap_en_q <= 1'b0;
                if (!se_sync_d1_q) begin
                    capture_armed_q <= 1'b1;
                    capture_done_q <= 1'b0;
                end
            end else if (cap_cnt_q < CAP_LIM) begin
                cap_cnt_q     <= cap_cnt_q + CAP_ONE;
                fast_cap_en_q <= cap_mask_q[IDX_W'(cap_cnt_q)];
            end else begin
                capture_done_q <= !fast_cap_en_q;
                fast_cap_en_q <= 1'b0;
            end
        end
    end

    assign fast_clk_en = (~scan_mode) | use_fast_bypass | (use_atspeed & fast_cap_en_q);

    logic fast_gated;
    logic scan_gated;
    logic occ_combined;

    crg_icg u_occ_fast_icg (
        .clk_in  (fast_clk),
        .en      (fast_clk_en),
        .scan_en (1'b0),
        .clk_out (fast_gated)
    );

    crg_icg u_occ_scan_icg (
        .clk_in  (scan_clk),
        .en      (scan_icg_en),
        .scan_en (1'b0),
        .clk_out (scan_gated)
    );

`ifdef CRG_FORMAL
`ifndef JASPER
`ifndef VERILATOR
    // The scan controller holds capture mode through synchronizer latency
    // and the last falling edge, including when scan_clk is parked low.
    reg [5:0] low_age = 0;
    always @($global_clock) begin
        if (!rst_n || shift_active) low_age <= 6'd0;
        else if (low_age < 6'd32) low_age <= low_age + 6'd1;
        if (rst_n && $rose(shift_active) && $past(rst_n))
            assume (low_age >= 6'd24);
    end
    always @($global_clock) if (rst_n) begin
        assert (!(fast_gated && scan_gated));
        cover (fast_gated);
    end
`endif
`endif
`endif
    crg_clk_or2 u_occ_or (
        .clk0    (fast_gated),
        .clk1    (scan_gated),
        .clk_out (occ_combined)
    );

    crg_dft_clk_mux u_occ_bypass_mux (
        .clk0    (occ_combined),
        .clk1    (scan_clk),
        .sel     (use_scan_clk),
        .clk_out (clk_out)
    );
`endif

endmodule
