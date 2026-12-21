//==============================================================================
// Module      : crg_cdc_sync
// Description : Parameterized N-stage (SYNC_STAGES >= 2) CDC Synchronizer for async
//               control/status domain crossings (100% VC SpyGlass & JasperGold CDC-clean).
//               - Under `CRG_TECH_ASIC_STD`, uses dedicated non-scan low-MTBF
//                 2-stage sync cells (`TECH_CDC_SYNC2_ARST` for RESET_VAL=0, async-set
//                 `TECH_CDC_SYNC2_ASET` for RESET_VAL=1) with ZERO combo inverter
//                 before the first sync FF; when `SYNC_STAGES > 2`, extra DFF stages
//                 in `gen_extra_asic` are preserved via `dont_touch` in `*_dont_touch.tcl`.
//==============================================================================
`include "crg_lib_defines.svh"

`ifdef CRG_TECH_FPGA
(* KEEP_HIERARCHY = "YES" *)
`endif
module crg_cdc_sync #(
    parameter int WIDTH       = 1,
    parameter logic [WIDTH-1:0] RESET_VAL = '0,
    parameter int SYNC_STAGES = 2
) (
    input  logic             clk,
    input  logic             rst_n,
    input  logic [WIDTH-1:0] d_async,
    output logic [WIDTH-1:0] q_sync
);

    localparam int EFF_STAGES = (SYNC_STAGES < 2) ? 2 : SYNC_STAGES;

`ifdef CRG_TECH_ASIC_STD
    // Replace with target foundry non-scan low-MTBF 2-stage sync cells.
    // Dedicated async-set cell (SDN) for RESET_VAL[i]==1 avoids placing a
    // combinational inverter before the first synchronizer flop (Ac_glitch03).
    logic [WIDTH-1:0] s2_asic;
    for (genvar i = 0; i < WIDTH; i++) begin : gen_sync_bit
        if (RESET_VAL[i]) begin : gen_rst1
            TECH_CDC_SYNC2_ASET u_sync_cell (
                .CP  (clk),
                .SDN (rst_n),
                .D   (d_async[i]),
                .Q   (s2_asic[i])
            );
        end else begin : gen_rst0
            TECH_CDC_SYNC2_ARST u_sync_cell (
                .CP  (clk),
                .CDN (rst_n),
                .D   (d_async[i]),
                .Q   (s2_asic[i])
            );
        end
    end
    generate
        if (EFF_STAGES > 2) begin : gen_extra_asic
            logic [WIDTH-1:0] s_ext_q [0:EFF_STAGES-3];
            if (EFF_STAGES == 3) begin : gen_ext_1
                always_ff @(posedge clk or negedge rst_n) begin
                    if (!rst_n) begin
                        s_ext_q[0] <= RESET_VAL;
                    end else begin
                        s_ext_q[0] <= s2_asic;
                    end
                end
            end else begin : gen_ext_n
                always_ff @(posedge clk or negedge rst_n) begin
                    if (!rst_n) begin
                        for (int k = 0; k < EFF_STAGES - 2; k++) begin
                            s_ext_q[k] <= RESET_VAL;
                        end
                    end else begin
                        s_ext_q[0] <= s2_asic;
                        for (int k = 1; k < EFF_STAGES - 2; k++) begin
                            s_ext_q[k] <= s_ext_q[k - 1];
                        end
                    end
                end
            end
            assign q_sync = s_ext_q[EFF_STAGES - 3];
        end else begin : gen_2stage_asic
            assign q_sync = s2_asic;
        end
    endgenerate
`else
    // Keep the first sampling element scalar even for multi-bit status buses.
    for (genvar i = 0; i < WIDTH; i++) begin : gen_sync_bit
`ifdef CRG_TECH_FPGA
        (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *)
`endif
        logic sync_ff0_q;
`ifdef CRG_TECH_FPGA
        (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *)
`endif
        logic [EFF_STAGES-2:0] sync_pipe_q;
        if (EFF_STAGES == 2) begin : gen_2stage
            always_ff @(posedge clk or negedge rst_n) begin
                if (!rst_n) begin
                    sync_ff0_q  <= RESET_VAL[i];
                    sync_pipe_q <= RESET_VAL[i];
                end else begin
                    sync_ff0_q     <= d_async[i];
                    sync_pipe_q[0] <= sync_ff0_q;
                end
            end
        end else begin : gen_nstage
            always_ff @(posedge clk or negedge rst_n) begin
                if (!rst_n) begin
                    sync_ff0_q  <= RESET_VAL[i];
                    sync_pipe_q <= {(EFF_STAGES-1){RESET_VAL[i]}};
                end else begin
                    sync_ff0_q     <= d_async[i];
                    sync_pipe_q[0] <= sync_ff0_q;
                    for (int k = 1; k < EFF_STAGES - 1; k++) begin
                        sync_pipe_q[k] <= sync_pipe_q[k-1];
                    end
                end
            end
        end
        assign q_sync[i] = sync_pipe_q[EFF_STAGES-2];
    end
`endif

endmodule
