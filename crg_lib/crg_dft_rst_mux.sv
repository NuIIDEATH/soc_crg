//==============================================================================
// Module      : crg_dft_rst_mux
// Description : Dedicated DFT Reset Bypass MUX Wrapper.
//               Protects reset bypass point from synthesis glitch optimization.
//               Apply set_dont_touch / set_size_only on u_dft_rst_mux.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_dft_rst_mux (
    input  logic func_rst_n,
    input  logic dft_rst_n,
    input  logic dft_rst_bypass,
    output logic rst_out_n
);

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry glitch-safe MUX cell (e.g., TECH_RST_MUX2)
    TECH_RST_MUX2 u_dft_rst_mux (
        .I0 (func_rst_n),
        .I1 (dft_rst_n),
        .S  (dft_rst_bypass),
        .Z  (rst_out_n)
    );
`else
    assign rst_out_n = dft_rst_bypass ? dft_rst_n : func_rst_n;
`endif

endmodule
