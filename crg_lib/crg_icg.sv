//==============================================================================
// Module      : crg_icg
// Description : Integrated Clock Gating (ICG) wrapper in SystemVerilog.
//               Anchor Pin for SDC: u_icg_cell (output clk_out)
//==============================================================================
`include "crg_lib_defines.svh"

`ifdef CRG_TECH_FPGA
(* KEEP_HIERARCHY = "YES" *)
`endif
module crg_icg (
    input  logic clk_in,
    input  logic en,
    input  logic scan_en,
    output logic clk_out
);

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry ICG cell (e.g., TECH_CLK_ICG)
    // Apply dont_touch / size_only on u_icg_cell during synthesis.
    TECH_CLK_ICG u_icg_cell (
        .CP (clk_in),
        .E  (en),
        .TE (scan_en),
        .Q  (clk_out)
    );

`elsif CRG_TECH_FPGA
`ifdef CRG_FPGA_ICG_USE_BUFGCE
    BUFGCE u_icg_cell (
        .I  (clk_in),
        .CE (en | scan_en),
        .O  (clk_out)
    );

`else
    logic gate_q;
`ifndef SYNTHESIS
    initial gate_q = 1'b0;
`endif
    // Intentional transparent latch with a separate simulation initializer.
    /* verilator lint_off LATCH */
    always @(clk_in or en or scan_en) if (!clk_in) gate_q = en | scan_en;
    /* verilator lint_on LATCH */
    assign clk_out = clk_in & gate_q;
`endif
`else
    logic en_latched;
`ifndef SYNTHESIS
    initial en_latched = 1'b0;
`endif

    // Use a blocking transparent latch. The simulation initializer above
    // is separate, so avoid always_latch's single-writer restriction.
    /* verilator lint_off LATCH */
    always @* begin
        if (!clk_in) begin
            en_latched = en | scan_en;
        end
    end

    /* verilator lint_on LATCH */
    assign clk_out = clk_in & en_latched;
`endif

endmodule
