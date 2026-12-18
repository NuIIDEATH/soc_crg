//==============================================================================
// Module      : crg_icg_sync
// Description : CDC-Safe Integrated Clock Gating (ICG) with 2-stage Synchronizer,
//               internal `crg_rst_sync`, and optional Hardware Auto-CG Request.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_icg_sync #(
    parameter bit DEFAULT_EN      = 1'b1,
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2,
    parameter bit HAS_HW_REQ = 1'b1
) (
    input  logic clk_in,
    input  logic rst_n,
    input  logic sw_en,
    input  logic hw_req,
    input  logic scan_en,
    input  logic dft_cg_en,
    output logic clk_out,
    output logic clk_active,
    output logic clk_en_stat,
    input  logic scan_mode,
    input  logic dft_rst_bypass,
    input  logic dft_rst_n
);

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

    logic sw_en_sync;
    logic hw_req_sync;
    logic en_eff;

    crg_cdc_sync #(
        .WIDTH       (1),
        .RESET_VAL   (DEFAULT_EN),
        .SYNC_STAGES (SYNC_STAGES)
    ) u_sync_sw_en (
        .clk     (clk_in),
        .rst_n   (rst_sync_n),
        .d_async (sw_en),
        .q_sync  (sw_en_sync)
    );

    if (HAS_HW_REQ) begin : gen_hw_req
        crg_cdc_sync #(
            .WIDTH       (1),
            .RESET_VAL   (1'b0),
            .SYNC_STAGES (SYNC_STAGES)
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

    assign en_eff     = sw_en_sync | hw_req_sync;
    assign clk_active = clk_en_stat;

    // 1-cycle settled enable status (pure FF Q-pin -> CDC-clean to APB, guarantees
    // physical clk_out is fully parked LOW before SW reads 0 even when apb_clk >> clk_in!)
    always_ff @(posedge clk_in or negedge rst_sync_n) begin
        if (!rst_sync_n) begin
            clk_en_stat <= DEFAULT_EN;
        end else begin
            clk_en_stat <= en_eff;
        end
    end

    crg_icg u_icg (
        .clk_in  (clk_in),
        .en      (en_eff),
        .scan_en (scan_en | dft_cg_en),
        .clk_out (clk_out)
    );
/* verilator lint_off UNUSEDSIGNAL */
    logic unused_scan_mode; /* verilator lint_on UNUSEDSIGNAL */
    assign unused_scan_mode = scan_mode;
endmodule
