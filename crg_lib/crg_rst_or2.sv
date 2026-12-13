//==============================================================================
// Module      : crg_rst_or2
// Description : Dedicated 2-input Glitch-Safe Active-Low Reset Mask OR Cell Wrapper.
//               Replaces bare RTL ternary/OR (`mask ? 1'b1 : in0`) for RST_MASK
//               so synthesis preserves a single glitch-free masking gate.
//               Apply set_size_only / set_dont_touch in synthesis and PnR.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_rst_or2 (
    input  logic in0,
    input  logic mask,
    output logic rst_out_n
);

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry glitch-safe 2-input OR cell (e.g., TECH_RST_OR2)
    TECH_RST_OR2 u_rst_or2 (
        .A1 (in0),
        .A2 (mask),
        .Z  (rst_out_n)
    );
`elsif CRG_TECH_FPGA
    assign rst_out_n = in0 | mask;
`else
    assign rst_out_n = in0 | mask;
`endif

endmodule
