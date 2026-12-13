//==============================================================================
// Module      : crg_clk_or2
// Description : Dedicated 2-input Balanced Clock OR Cell Wrapper.
//               Replaces bare RTL `|` on clock paths to preserve duty cycle
//               and prevent synthesis optimization across clock boundaries.
//               Apply set_dont_touch / set_size_only on u_clk_or2 in synthesis.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_or2 (
    input  logic clk0,
    input  logic clk1,
    output logic clk_out
);

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry balanced clock OR cell (e.g., TECH_CLK_OR2)
    TECH_CLK_OR2 u_clk_or2 (
        .A1 (clk0),
        .A2 (clk1),
        .Z  (clk_out)
    );
`elsif CRG_TECH_FPGA
    assign clk_out = clk0 | clk1;
`else
    assign clk_out = clk0 | clk1;
`endif

endmodule
