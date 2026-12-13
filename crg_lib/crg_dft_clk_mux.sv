//==============================================================================
// Module      : crg_dft_clk_mux
// Description : 2-to-1 combinational clock mux for DFT scan bypass or static mux.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_dft_clk_mux (
    input  logic clk0,
    input  logic clk1,
    input  logic sel,      // 0: clk0 (func), 1: clk1 (scan/alt)
    output logic clk_out
);

`ifdef CRG_TECH_ASIC_STD
    TECH_CLK_MUX2 u_mux_cell (
        .I0 (clk0),
        .I1 (clk1),
        .S  (sel),
        .Z  (clk_out)
    );

`elsif CRG_TECH_FPGA
    BUFGMUX #(
        .CLK_SEL_TYPE ("ASYNC")
    ) u_mux_cell (
        .I0 (clk0),
        .I1 (clk1),
        .S  (sel),
        .O  (clk_out)
    );

`else
    assign clk_out = sel ? clk1 : clk0;
`endif

endmodule
