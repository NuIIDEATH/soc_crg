//==============================================================================
// Module      : crg_clk_buf
// Description : Clock buffer wrapper (stable SDC anchor cell).
//==============================================================================
`include "crg_lib_defines.svh"

`ifdef CRG_TECH_FPGA
(* KEEP_HIERARCHY = "YES" *)
`endif
module crg_clk_buf (
    input  logic clk_in,
    output logic clk_out
);

`ifdef CRG_TECH_ASIC_STD
    TECH_CLK_BUF u_clk_buf_cell (
        .I (clk_in),
        .Z (clk_out)
    );

`elsif CRG_TECH_FPGA
`ifdef CRG_FPGA_BUF_USE_BUFG
    BUFG u_clk_buf_cell (
        .I (clk_in),
        .O (clk_out)
    );

`else
    assign clk_out = clk_in;
`endif
`else
    assign clk_out = clk_in;
`endif

endmodule
