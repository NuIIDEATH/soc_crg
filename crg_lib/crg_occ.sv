//==============================================================================
// Module      : crg_occ
// Description : On-Chip Clock Controller (OCC) Wrapper for ASIC DFT.
//
//   Silicon-Hardened Behavioral Model (zero bare combo gates on clock path):
//     - Fixed `cap_mask_q` shift register: shifts BOTH `0` and `1` from `occ_si`
//       (defaults to `1'b1` when unconnected so standalone benches still fire
//       all `CAPTURE_PULSES` without extra stimulus).
//     - Glitch-free Slow->Fast handover guard (ATE stopped-LOW & free-running
//       scan_clk safe): synchronizes BOTH `scan_en` and `scan_clk` into
//       `fast_clk` and arms capture once `!se_sync && !se_sync_d1_q && !sclk_sync`
//       -> ZERO deadlock when ATE parks `scan_clk=0` during capture AND ZERO
//       collision when `scan_en` drops while `scan_clk==1`!
//     - Clean `occ_bypass` semantics:
//         * `scan_mode=0`                             -> free-running `fast_clk`
//         * `scan_mode=1, atspeed_mode=0`             -> `scan_clk` (Stuck-At)
//         * `scan_mode=1, atspeed_mode=1, occ_bypass=1` -> free-running `fast_clk`
//                                                        (MBIST / PLL ATE characterization)
//         * `scan_mode=1, atspeed_mode=1, occ_bypass=0` -> OCC Shift/Capture burst
//     - Synchronized reset release in BOTH `fast_clk` and `scan_clk` domains.
//     - Under `CRG_TECH_DFT_OCC`, instantiates Tessent / DFTMAX `dft_occ_macro`.
//     - Behavioral model note: ATE vectors must hold `scan_en=0` across the entire
//       capture window (`CAPTURE_PULSES` fast cycles); early `scan_en` re-assertion
//       immediately aborts capture and re-arms shift.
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
    /* verilator lint_off UNUSEDSIGNAL */
    logic unused_occ_dft;
    assign unused_occ_dft = &{1'b0, dft_rst_bypass, dft_rst_n};
    /* verilator lint_on UNUSEDSIGNAL */

    dft_occ_macro #(
        .CAPTURE_PULSES (CAPTURE_PULSES)
    ) u_occ_macro (
        .fast_clk     (fast_clk),
        .slow_clk     (scan_clk),
        .rst_n        (rst_n),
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

    logic rst_fast_sync_n;
    logic rst_scan_sync_n;

    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_rst (
        .clk            (fast_clk),
        .rst_in_n       (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass | scan_mode),
        .rst_out_n      (rst_fast_sync_n)
    );

    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_rst_scan (
        .clk            (scan_clk),
        .rst_in_n       (rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass | scan_mode),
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
    logic             sclk_sync;
    logic             fast_cap_en_sync_scan;
    logic             capture_armed_q;
    logic [CNT_W-1:0] cap_cnt_q;
    logic             fast_cap_en_q;
    logic             fast_clk_en;

    crg_cdc_sync #(.WIDTH(1), .SYNC_STAGES(SYNC_STAGES), .RESET_VAL(1'b0)) u_sync_fast_en_scan (
        .clk     (scan_clk),
        .rst_n   (rst_scan_sync_n),
        .d_async (fast_cap_en_q),
        .q_sync  (fast_cap_en_sync_scan)
    );

    assign scan_icg_en = use_atspeed & scan_en & (~fast_cap_en_sync_scan);

    crg_cdc_sync #(.WIDTH(1), .SYNC_STAGES(SYNC_STAGES), .RESET_VAL(1'b1)) u_sync_se (
        .clk     (fast_clk),
        .rst_n   (rst_fast_sync_n),
        .d_async (scan_en),
        .q_sync  (se_sync)
    );

    crg_cdc_sync #(.WIDTH(1), .SYNC_STAGES(SYNC_STAGES), .RESET_VAL(1'b0)) u_sync_sclk (
        .clk     (fast_clk),
        .rst_n   (rst_fast_sync_n),
        .d_async (scan_clk),
        .q_sync  (sclk_sync)
    );

    always_ff @(posedge fast_clk or negedge rst_fast_sync_n) begin
        if (!rst_fast_sync_n) begin
            se_sync_d1_q    <= 1'b1;
            capture_armed_q <= 1'b0;
            cap_cnt_q       <= '0;
            fast_cap_en_q   <= 1'b0;
        end else begin
            se_sync_d1_q <= se_sync;
            if (!use_atspeed || se_sync) begin
                capture_armed_q <= 1'b0;
                cap_cnt_q       <= '0;
                fast_cap_en_q   <= 1'b0;
            end else if (!capture_armed_q) begin
                fast_cap_en_q <= 1'b0;
                // Wait until scan_en has been 0 for >=1 cycle AND scan_clk is observed LOW
                // (guarantees u_occ_scan_icg negative latch closed at 0 -> scan_gated==0)
                if (!se_sync_d1_q && !sclk_sync) begin
                    capture_armed_q <= 1'b1;
                end
            end else if (int'(cap_cnt_q) < CAPTURE_PULSES) begin
                cap_cnt_q     <= cap_cnt_q + CNT_W'(1);
                fast_cap_en_q <= cap_mask_q[int'(cap_cnt_q)];
            end else begin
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
