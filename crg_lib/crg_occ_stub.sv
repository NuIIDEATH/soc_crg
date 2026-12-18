`include "crg_lib_defines.svh"
//==============================================================================
// Module : crg_occ_stub
// Purpose: Synthesis-safe OCC placeholder wrapper for commercial DFT tools
//          (Siemens Tessent / Cadence Modus OPCG / Synopsys TestMAX).
//          Preserve hierarchy boundary (ungroup_ok=false) so DFT tools can
//          replace this wrapper in-place with IJTAG/OPCG OCC macros.
//==============================================================================
`ifdef CRG_TECH_FPGA
(* KEEP_HIERARCHY = "YES" *)
`endif
module crg_occ_stub (
    input  logic fast_clk,
    output logic clk_out
);
    crg_clk_buf u_occ_stub_buf (
        .clk_in  (fast_clk),
        .clk_out (clk_out)
    );
endmodule
