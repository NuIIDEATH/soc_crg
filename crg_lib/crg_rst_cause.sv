//==============================================================================
// Module      : crg_rst_cause
// Description : Cold-POR-Reset Sticky Reset Cause Latch (Survives Warm Resets).
//               - Pure single-async-reset DFF architecture (ZERO dual-async
//                 DFFSR flops and ZERO combinational async-set pins -> 100%
//                 ATPG & synthesis glitch clean!).
//               - Synchronized cold `por_rst_n` via `crg_rst_sync` + 2-FF
//                 `crg_cdc_sync` on `cause_req_hi` captures WDT / DBG / EXT / SW
//                 reset pulses cleanly into sticky cold-POR flags.
//               - Software clears sticky flags via 1-cycle W1C strobes
//                 (`sw_clr_por`, `sw_clr_causes`) from CSR `RST_CAUSE_CLR`.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_rst_cause #(
    parameter int NUM_CAUSES      = 4,
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2
) (
    input  logic                  clk_apb,
    input  logic                  por_rst_n,
    input  logic                  dft_rst_bypass, // 1: bypass por_rst_n to dft_rst_n for ATPG
    input  logic                  dft_rst_n,      // ATPG-controllable async reset (active-low)
    input  logic [NUM_CAUSES-1:0] cause_req_hi,   // Active-high reset cause inputs
    input  logic                  sw_clr_por,     // 1-cycle W1C strobe for por_flag
    input  logic [NUM_CAUSES-1:0] sw_clr_causes,  // 1-cycle W1C strobes for cause_flags
    output logic                  por_flag,       // 1 after POR until SW clears
    output logic [NUM_CAUSES-1:0] cause_flags     // Sticky warm-reset cause flags
);

    logic                  eff_por_rst_n;
    logic [NUM_CAUSES-1:0] cap_rst_func_n;
    logic [NUM_CAUSES-1:0] cap_alive_n;
    logic [NUM_CAUSES-1:0] cause_sync_n;
    logic                  por_flag_q;
    logic [NUM_CAUSES-1:0] cause_flags_q;

    // 1. Synchronize cold POR deassertion into clk_apb domain (DFT-bypassed in scan)
    crg_rst_sync #(
        .SYNC_STAGES (RST_SYNC_STAGES)
    ) u_sync_por_rst (
        .clk            (clk_apb),
        .rst_in_n       (por_rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (eff_por_rst_n)
    );

    // 2. Per-cause single-async-reset capture stage (pure DFFC via crg_rst_sync):
    //    Async-asserts immediately on sub-ns/fast-domain/clock-paused warm reset pulses
    //    and holds LOW for >=2 clk_apb cycles once clk_apb resumes; masked during cold POR.
    for (genvar i = 0; i < NUM_CAUSES; i++) begin : gen_cause_cap
        crg_rst_or2 u_cap_por_mask (
            .in0       (~cause_req_hi[i]),
            .mask      (~por_rst_n),
            .rst_out_n (cap_rst_func_n[i])
        );

        crg_rst_sync #(
            .SYNC_STAGES (RST_SYNC_STAGES)
        ) u_sync_cause_cap (
            .clk            (clk_apb),
            .rst_in_n       (cap_rst_func_n[i]),
            .dft_rst_n      (dft_rst_n),
            .dft_rst_bypass (dft_rst_bypass),
            .rst_out_n      (cap_alive_n[i])
        );
    end

    // 3. Glitch-free CDC synchronizer directly on cap_alive_n (ZERO pre-sync combo inverter!)
    crg_cdc_sync #(
        .WIDTH       (NUM_CAUSES),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   ({NUM_CAUSES{1'b1}})
    ) u_sync_rst_causes (
        .clk     (clk_apb),
        .rst_n   (eff_por_rst_n),
        .d_async (cap_alive_n),
        .q_sync  (cause_sync_n)
    );

    localparam int BLANK = ((RST_SYNC_STAGES < 2) ? 2 : RST_SYNC_STAGES)
                         + ((SYNC_STAGES < 2) ? 2 : SYNC_STAGES);
    logic [BLANK-1:0] ready_q;
    always_ff @(posedge clk_apb or negedge eff_por_rst_n) begin
        if (!eff_por_rst_n) ready_q <= '0;
        else ready_q <= (ready_q << 1) | BLANK'(1);
    end

    // 4. Cold-POR sticky flags with synchronous W1C clear (set-over-clear priority)
    always_ff @(posedge clk_apb or negedge eff_por_rst_n) begin
        if (!eff_por_rst_n) begin
            por_flag_q    <= 1'b1;
            cause_flags_q <= {NUM_CAUSES{1'b0}};
        end else begin
            if (sw_clr_por) begin
                por_flag_q <= 1'b0;
            end
            for (int i = 0; i < NUM_CAUSES; i++) begin
                if (ready_q[BLANK-1] && !cause_sync_n[i]) begin
                    cause_flags_q[i] <= 1'b1;
                end else if (sw_clr_causes[i]) begin
                    cause_flags_q[i] <= 1'b0;
                end
            end
        end
    end

    assign por_flag    = por_flag_q;
    assign cause_flags = cause_flags_q;

endmodule
