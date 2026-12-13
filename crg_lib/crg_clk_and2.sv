//==============================================================================
// Module      : crg_clk_and2
// Description : Dedicated 2-input Balanced Clock AND Cell Wrapper.
//               Replaces bare RTL `&` on odd-divider clock paths to preserve
//               50% duty cycle and prevent synthesis from mapping data-path
//               combinational cells onto clock trees.
//               Apply set_size_only on u_clk_and2 during synthesis/PnR.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_and2 (
    input  logic clk0,
    input  logic clk1,
    output logic clk_out
);

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry balanced clock AND cell (e.g., TECH_CLK_AND2)
    TECH_CLK_AND2 u_clk_and2 (
        .A1 (clk0),
        .A2 (clk1),
        .Z  (clk_out)
    );
`elsif CRG_TECH_FPGA
    assign clk_out = clk0 & clk1;
`else
    assign clk_out = clk0 & clk1;
`endif

endmodule
