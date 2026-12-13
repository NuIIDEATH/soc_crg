//==============================================================================
// Module      : crg_pll_gate
// Description : PLL Lock-Synchronized Output Gate with Glitch-Free Static DFT Bypass.
//               - Async-assert on POR or PLL unlock, sync-deassert after 2 clean
//                 `pll_clk_in` edges via `crg_rst_sync`.
//               - Enable qualification (`u_sync_pll_en`, async-cleared via
//                 synchronized `pll_lock_sync` and clocked by `pll_clk_in`
//                 sampling `1'b1`) guarantees ZERO unlocked VCO pulse leakage
//                 on power-down -> restart and RDC/STA-clean lock release.
//               - Static DFT bypass (`bypass_to_scan` NEVER driven by `scan_en`!):
//                   * Stuck-At (`scan_mode=1, atspeed_mode=0`) or `dft_pll_bypass=1`:
//                     bypasses cleanly to `scan_clk`.
//                   * At-Speed (`scan_mode=1, atspeed_mode=1, dft_pll_bypass=0`):
//                     delivers clean locked `pll_gated` to downstream OCCs (OCC
//                     handles glitch-free `scan_clk <-> fast_clk` switching).
//               - `dft_cg_en` NEVER forces an unlocked VCO onto the clock tree.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_pll_gate #(
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2
) (
    input  logic pll_clk_in,
    input  logic pll_lock,
    input  logic scan_clk,
    input  logic por_rst_n,
    input  logic scan_mode,
    input  logic atspeed_mode,
    input  logic dft_pll_bypass,
    /* verilator lint_off SYNCASYNCNET */
    output logic pll_lock_sync,
    /* verilator lint_on SYNCASYNCNET */
    output logic clk_out,
    input  logic dft_rst_bypass,
    input  logic dft_rst_n
);

    logic pll_lock_rst_n;
    logic pll_en_sync;
    logic pll_gated;
    logic bypass_to_scan;
    logic atspeed_pll_active;
    logic dft_lock_rst_byp;

    // Strictly static DFT selects (NEVER driven by dynamic scan_en!)
    // At-Speed mode (`scan_mode & atspeed_mode & ~dft_pll_bypass`) keeps lock
    // gating active so an unlocked VCO NEVER leaks onto the clock tree!
    assign bypass_to_scan     = dft_pll_bypass | (scan_mode & (~atspeed_mode));
    assign atspeed_pll_active = scan_mode & atspeed_mode & (~dft_pll_bypass);
    assign dft_lock_rst_byp   = (dft_rst_bypass | scan_mode) & (~atspeed_pll_active);

    // 1. Async-clear on POR or PLL unlock; sync-release after RST_SYNC_STAGES clean PLL edges.
    //    Bypassed only in Stuck-At / PLL-bypass scan (NEVER in active At-Speed).
    crg_rst_and2 u_pll_lock_rst_and (
        .in0       (por_rst_n),
        .in1       (pll_lock),
        .rst_out_n (pll_lock_rst_n)
    );

    crg_rst_sync #(.SYNC_STAGES(RST_SYNC_STAGES)) u_sync_pll_lock (
        .clk            (pll_clk_in),
        .rst_in_n       (pll_lock_rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_lock_rst_byp),
        .rst_out_n      (pll_lock_sync)
    );

    // 2. Enable qualification reset by synchronized `pll_lock_sync` (RDC/STA-clean):
    //    async-clears immediately on unlock/POR via pll_lock_sync, sync-releases on relock.
    crg_cdc_sync #(
        .WIDTH       (1),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   (1'b0)
    ) u_sync_pll_en (
        .clk     (pll_clk_in),
        .rst_n   (pll_lock_sync),
        .d_async (1'b1),
        .q_sync  (pll_en_sync)
    );

    // NEVER tie scan_en=1 here: an unlocked VCO must NEVER be forced onto the tree
    crg_icg u_pll_lock_icg (
        .clk_in  (pll_clk_in),
        .en      (pll_en_sync),
        .scan_en (1'b0),
        .clk_out (pll_gated)
    );

    crg_dft_clk_mux u_pll_dft_bypass (
        .clk0    (pll_gated),
        .clk1    (scan_clk),
        .sel     (bypass_to_scan),
        .clk_out (clk_out)
    );

endmodule
