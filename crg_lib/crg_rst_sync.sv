//==============================================================================
// Module      : crg_rst_sync
// Description : Asynchronous Assert, Synchronous Deassert Reset Synchronizer.
//               - Enforces minimum 2 synchronizer stages in BOTH behavioral and
//                 ASIC stdcell builds (prevents unsafe 1-FF synchronizer).
//               - Input-side & output-side `crg_dft_rst_mux` guarantee clean
//                 ATPG control via `dft_rst_n` / `dft_rst_bypass`.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_rst_sync #(
    parameter int SYNC_STAGES = 2
) (
    input  logic clk,
    input  logic rst_in_n,       // Active-low async reset input
    input  logic dft_rst_n,      // Active-low ATPG/DFT reset
    input  logic dft_rst_bypass, // 1: bypass to dft_rst_n during scan
    output logic rst_out_n       // Synchronized active-low reset output
);

    localparam int EFF_STAGES = (SYNC_STAGES < 2) ? 2 : SYNC_STAGES;

    logic eff_rst_in_n;
    logic rst_sync_out_n;

    crg_dft_rst_mux u_dft_rst_in_mux (
        .func_rst_n     (rst_in_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (eff_rst_in_n)
    );

`ifdef CRG_TECH_ASIC_STD
    logic [EFF_STAGES-1:0] sync_chain;
    for (genvar i = 0; i < EFF_STAGES; i++) begin : gen_rst_ff
        if (i == 0) begin : gen_stage0
            TECH_RST_SYNC_FF u_rst_sync_ff (
                .CP  (clk),
                .CDN (eff_rst_in_n),
                .D   (1'b1),
                .Q   (sync_chain[0])
            );
        end else begin : gen_stage_n
            TECH_RST_SYNC_FF u_rst_sync_ff (
                .CP  (clk),
                .CDN (eff_rst_in_n),
                .D   (sync_chain[i-1]),
                .Q   (sync_chain[i])
            );
        end
    end
    assign rst_sync_out_n = sync_chain[EFF_STAGES-1];
`else
`ifdef CRG_TECH_FPGA
    (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *)
`endif
    logic rst_sync_out_q;

    generate
        if (EFF_STAGES > 2) begin : gen_sync_multi
`ifdef CRG_TECH_FPGA
            (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *)
`endif
            logic [EFF_STAGES-2:0] sync_pre_q;
            always_ff @(posedge clk or negedge eff_rst_in_n) begin
                if (!eff_rst_in_n) begin
                    sync_pre_q     <= '0;
                    rst_sync_out_q <= 1'b0;
                end else begin
                    sync_pre_q     <= {sync_pre_q[EFF_STAGES-3:0], 1'b1};
                    rst_sync_out_q <= sync_pre_q[EFF_STAGES-2];
                end
            end
        end else begin : gen_sync_2stage
`ifdef CRG_TECH_FPGA
            (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *)
`endif
            logic sync_s0_q;
            always_ff @(posedge clk or negedge eff_rst_in_n) begin
                if (!eff_rst_in_n) begin
                    sync_s0_q      <= 1'b0;
                    rst_sync_out_q <= 1'b0;
                end else begin
                    sync_s0_q      <= 1'b1;
                    rst_sync_out_q <= sync_s0_q;
                end
            end
        end
    endgenerate

    assign rst_sync_out_n = rst_sync_out_q;
`endif

    crg_dft_rst_mux u_dft_rst_mux (
        .func_rst_n     (rst_sync_out_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (rst_out_n)
    );

endmodule
