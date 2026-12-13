//==============================================================================
// Module      : crg_rst_and2
// Description : Dedicated 2-input Glitch-Safe Active-Low Reset AND Cell Wrapper.
//               Replaces bare RTL `&` when combining multiple async reset sources
//               so synthesis cannot refactor/decompose the gate into glitch-prone logic.
//               Apply set_size_only / set_dont_touch in synthesis and PnR.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_rst_and2 (
    input  logic in0,
    input  logic in1,
    output logic rst_out_n
);

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry glitch-safe 2-input AND cell (e.g., TECH_RST_AND2)
    TECH_RST_AND2 u_rst_and2 (
        .A1 (in0),
        .A2 (in1),
        .Z  (rst_out_n)
    );
`elsif CRG_TECH_FPGA
    assign rst_out_n = in0 & in1;
`else
    assign rst_out_n = in0 & in1;
`endif

endmodule
