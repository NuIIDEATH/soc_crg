//==============================================================================
// Module      : crg_dft_clk_mux
// Description : 2-to-1 combinational clock mux for DFT scan bypass or static mux.
//==============================================================================
`include "crg_lib_defines.svh"

`ifdef CRG_TECH_FPGA
(* KEEP_HIERARCHY = "YES" *)
`endif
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
`ifdef CRG_FPGA_MUX_USE_BUFGMUX
    // Static select or externally sequenced handover. Do not wait for a stopped input.
    BUFGCTRL #(
        .PRESELECT_I0 ("TRUE"),
        .PRESELECT_I1 ("FALSE")
    ) u_mux_cell (
        .I0 (clk0), .I1 (clk1),
        .CE0 (1'b1), .CE1 (1'b1),
        .IGNORE0 (1'b1), .IGNORE1 (1'b1),
        .S0 (~sel), .S1 (sel),
        .O (clk_out)
    );

`else
    assign clk_out = sel ? clk1 : clk0;
`endif
`else
    assign clk_out = sel ? clk1 : clk0;
`endif

endmodule
