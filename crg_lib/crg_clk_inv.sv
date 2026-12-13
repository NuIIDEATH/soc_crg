//==============================================================================
// Module      : crg_clk_inv
// Description : Clock inverter wrapper.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_clk_inv (
    input  logic clk_in,
    output logic clk_out
);

`ifdef CRG_TECH_ASIC_STD
    TECH_CLK_INV u_clk_inv_cell (
        .I  (clk_in),
        .ZN (clk_out)
    );

`elsif CRG_TECH_FPGA
    assign clk_out = ~clk_in;

`else
    assign clk_out = ~clk_in;
`endif

endmodule
