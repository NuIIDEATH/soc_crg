//==============================================================================
// Module      : crg_cbc
// Description : Dual-Mode Clock Branch Controller (CBC) — Tapeout Glitch & CDC Clean.
//
//   - ONLY cold `por_rst_n` asynchronously resets the CBC FSM (synchronized via
//     `crg_rst_sync`), so warm/parent resets NEVER asynchronously glitch the
//     raw `crg_icg.E` latch or bypass `ST_GATE_PRE`!
//   - Synchronizes `parent_rst_n`, `rst_req_n`, `sw_clk_en`, and `hw_clk_req`
//     independently into `clk_parent` via dedicated `crg_cdc_sync` blocks
//     (zero combinational multi-domain AND before synchronizers!).
//   - `ST_RST_PARK`: once `HOLD_CYC` completes, `force_clk_on_q` drops to 0
//     even for `SYNC_RST_IP=1` (saves full dynamic power while IP is parked in
//     reset; `cbc_busy=0`).
//   - Drives `rst_out_n` strictly from registered `rst_fsm_n_q` via `crg_dft_rst_mux`.
//==============================================================================
`include "crg_lib_defines.svh"

module crg_cbc #(
    parameter int PRE_CYC     = 2,
    parameter int HOLD_CYC    = 4,
    parameter int POST_CYC    = 2,
    parameter bit SYNC_RST_IP = 1'b0,
    parameter int NUM_CLKS        = 1,
    parameter int SYNC_STAGES     = 2,
    parameter int RST_SYNC_STAGES = 2,
    parameter bit HAS_HW_REQ = 1'b1
) (
    input  logic                clk_parent,      // Ungated upstream clock driving CBC FSM
    input  logic                por_rst_n,       // Cold async POR reset for CBC FSM
    /* verilator lint_off SYNCASYNCNET */
    input  logic                rst_req_n,       // SW / local reset request (synced inside clk_parent)
    /* verilator lint_on SYNCASYNCNET */
    input  logic [NUM_CLKS-1:0] sw_clk_en,       // Async SW clock enable request(s)
    input  logic [NUM_CLKS-1:0] hw_clk_req,      // Optional HW auto-CG request(s) (0 if unused)
    input  logic                dft_scan_mode,
    input  logic                dft_cg_en,       // DFT global clock-gate force enable
    input  logic                dft_rst_bypass,
    input  logic                dft_rst_n,
    output logic [NUM_CLKS-1:0] clk_en_out,      // Sync enable(s) driving paired crg_icg .en
    output logic [NUM_CLKS-1:0] clk_en_stat,     // 1-cycle settled clock enable status (pure FF Q-pin)
    output logic                rst_out_n,       // Clean glitch-free registered active-low reset
    output logic                cbc_busy,        // 1 while transition sequence is active
    output logic                sw_req_ack,      // Synced sw_rst_req_n ack (eliminates APB poll race)
    /* verilator lint_off SYNCASYNCNET */
    input  logic                parent_rst_n        // Parent warm/cluster reset (synced cleanly into clk_parent)
    /* verilator lint_on SYNCASYNCNET */
);

    localparam int EFF_PRE_CYC = (PRE_CYC < 1) ? 1 : PRE_CYC;
    localparam int MAX_CYC = (EFF_PRE_CYC > HOLD_CYC)
                             ? ((EFF_PRE_CYC > POST_CYC) ? EFF_PRE_CYC : POST_CYC)
                             : ((HOLD_CYC > POST_CYC) ? HOLD_CYC : POST_CYC);
    localparam int CNT_W   = (MAX_CYC > 1) ? $clog2(MAX_CYC + 1) : 2;
    localparam logic [CNT_W-1:0] PRE_LIM  = CNT_W'(EFF_PRE_CYC - 1);
    localparam logic [CNT_W-1:0] HOLD_LIM = (HOLD_CYC > 0) ? CNT_W'(HOLD_CYC - 1) : CNT_W'(0);
    localparam logic [CNT_W-1:0] POST_LIM = (POST_CYC > 0) ? CNT_W'(POST_CYC - 1) : CNT_W'(0);
    localparam logic [CNT_W-1:0] CNT_ONE  = CNT_W'(1);

    typedef enum logic [2:0] {
        ST_RST_HOLD = 3'd0,
        ST_PRE_REL  = 3'd1,
        ST_RST_REL  = 3'd2,
        ST_RUN      = 3'd3,
        ST_GATE_PRE = 3'd4,
        ST_RST_PARK = 3'd5
    } cbc_state_e;

    cbc_state_e          state_q;
    logic [CNT_W-1:0]    cnt_q;
    logic                rst_fsm_n_q;
    logic                clk_gate_ok_q;
    logic                force_clk_on_q;

    // 0. Cold POR reset synchronizer (ONLY por_rst_n resets CBC FSM asynchronously!)
    logic por_rst_eff_n;
    crg_rst_sync #(
        .SYNC_STAGES (RST_SYNC_STAGES)
    ) u_sync_por_rst (
        .clk            (clk_parent),
        .rst_in_n       (por_rst_n),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (por_rst_eff_n)
    );

    // 1. CDC-clean independent synchronizers for reset requests & clock enables
    logic                sw_rst_req_sync_n;
    logic                parent_rst_sync_n;
    logic                eff_rst_req_n;
    logic [NUM_CLKS-1:0] sw_clk_en_sync;
    logic [NUM_CLKS-1:0] hw_clk_req_sync;
    logic [NUM_CLKS-1:0] req_clk_en_sync;

    crg_cdc_sync #(
        .WIDTH       (1),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   (1'b0)
    ) u_sync_rst_req (
        .clk     (clk_parent),
        .rst_n   (por_rst_eff_n),
        .d_async (rst_req_n),
        .q_sync  (sw_rst_req_sync_n)
    );

    crg_cdc_sync #(
        .WIDTH       (1),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   (1'b0)
    ) u_sync_parent_rst (
        .clk     (clk_parent),
        .rst_n   (por_rst_eff_n),
        .d_async (parent_rst_n),
        .q_sync  (parent_rst_sync_n)
    );

    crg_cdc_sync #(
        .WIDTH       (NUM_CLKS),
        .SYNC_STAGES (SYNC_STAGES),
        .RESET_VAL   ({NUM_CLKS{1'b0}})
    ) u_sync_sw_en (
        .clk     (clk_parent),
        .rst_n   (por_rst_eff_n),
        .d_async (sw_clk_en),
        .q_sync  (sw_clk_en_sync)
    );

    if (HAS_HW_REQ) begin : gen_hw_req
        crg_cdc_sync #(
            .WIDTH       (NUM_CLKS),
            .SYNC_STAGES (SYNC_STAGES),
            .RESET_VAL   ({NUM_CLKS{1'b0}})
        ) u_sync_hw_req (
            .clk     (clk_parent),
            .rst_n   (por_rst_eff_n),
            .d_async (hw_clk_req),
            .q_sync  (hw_clk_req_sync)
        );
    end else begin : gen_no_hw_req
        /* verilator lint_off UNUSEDSIGNAL */
        logic unused_req;
        /* verilator lint_on UNUSEDSIGNAL */
        assign unused_req = |hw_clk_req;
        assign hw_clk_req_sync = '0;
    end

    assign eff_rst_req_n   = sw_rst_req_sync_n & parent_rst_sync_n;
    assign req_clk_en_sync = sw_clk_en_sync | hw_clk_req_sync;

    // 2. CBC sequencing FSM
    /* verilator lint_off UNUSEDSIGNAL */
    logic unused_scan_mode;
    /* verilator lint_on UNUSEDSIGNAL */
    assign unused_scan_mode = dft_scan_mode;
    localparam int BOOT_W = (SYNC_STAGES < 2) ? 2 : SYNC_STAGES;
    logic [BOOT_W-1:0] boot_q;
    always_ff @(posedge clk_parent or negedge por_rst_eff_n) begin
        if (!por_rst_eff_n) boot_q <= '0;
        else boot_q <= (boot_q << 1) | BOOT_W'(1);
    end

    always_ff @(posedge clk_parent or negedge por_rst_eff_n) begin
        if (!por_rst_eff_n) begin
            state_q        <= ST_RST_HOLD;
            cnt_q          <= '0;
            rst_fsm_n_q    <= 1'b0;
            clk_gate_ok_q  <= 1'b0;
            force_clk_on_q <= SYNC_RST_IP;
            sw_req_ack     <= 1'b0;
        end else begin
            case (state_q)
                ST_RUN: begin
                    clk_gate_ok_q  <= 1'b1;
                    force_clk_on_q <= 1'b0;
                    rst_fsm_n_q    <= 1'b1;
                    cnt_q          <= '0;
                    if (eff_rst_req_n) begin
                        sw_req_ack <= sw_rst_req_sync_n;
                    end else begin
                        if (SYNC_RST_IP) begin
                            clk_gate_ok_q  <= 1'b0;
                            force_clk_on_q <= 1'b1;
                            rst_fsm_n_q    <= 1'b0;
                            state_q        <= ST_RST_HOLD;
                        end else begin
                            clk_gate_ok_q  <= 1'b0;
                            force_clk_on_q <= 1'b0;
                            state_q        <= ST_GATE_PRE;
                        end
                    end
                end

                ST_GATE_PRE: begin
                    clk_gate_ok_q  <= 1'b0;
                    force_clk_on_q <= 1'b0;
                    rst_fsm_n_q    <= 1'b1;
                    if ((EFF_PRE_CYC <= 1) || (cnt_q == PRE_LIM)) begin
                        cnt_q       <= '0;
                        rst_fsm_n_q <= 1'b0;
                        state_q     <= ST_RST_HOLD;
                    end else begin
                        cnt_q <= cnt_q + CNT_ONE;
                    end
                end

                ST_RST_HOLD: begin
                    clk_gate_ok_q  <= 1'b0;
                    force_clk_on_q <= SYNC_RST_IP;
                    rst_fsm_n_q    <= 1'b0;
                    if (!(&boot_q)) cnt_q <= '0;
                    else if ((HOLD_CYC > 1) && (cnt_q != HOLD_LIM)) begin
                        cnt_q <= cnt_q + CNT_ONE;
                    end else if (eff_rst_req_n) begin
                        cnt_q <= '0;
                        if (SYNC_RST_IP && (EFF_PRE_CYC > 0)) begin
                            force_clk_on_q <= 1'b0;
                            state_q        <= ST_PRE_REL;
                        end else begin
                            force_clk_on_q <= 1'b0;
                            rst_fsm_n_q    <= 1'b1;
                            state_q        <= (POST_CYC > 0) ? ST_RST_REL : ST_RUN;
                            if (POST_CYC == 0) begin
                                clk_gate_ok_q <= 1'b1;
                                sw_req_ack    <= sw_rst_req_sync_n;
                            end
                        end
                    end else begin
                        // HOLD_CYC sync-reset cycles complete; park cleanly with clock OFF!
                        // Never ack release (1) while parent_rst_n=0 is holding IP in reset!
                        cnt_q          <= '0;
                        force_clk_on_q <= 1'b0;
                        sw_req_ack     <= eff_rst_req_n;
                        state_q        <= ST_RST_PARK;
                    end
                end

                ST_RST_PARK: begin
                    clk_gate_ok_q  <= 1'b0;
                    force_clk_on_q <= 1'b0;
                    rst_fsm_n_q    <= 1'b0;
                    cnt_q          <= '0;
                    if (!eff_rst_req_n) begin
                        sw_req_ack <= eff_rst_req_n;
                    end else begin
                        if (SYNC_RST_IP && (EFF_PRE_CYC > 0)) begin
                            state_q <= ST_PRE_REL;
                        end else begin
                            rst_fsm_n_q <= 1'b1;
                            state_q     <= (POST_CYC > 0) ? ST_RST_REL : ST_RUN;
                            if (POST_CYC == 0) begin
                                clk_gate_ok_q <= 1'b1;
                                sw_req_ack    <= sw_rst_req_sync_n;
                            end
                        end
                    end
                end

                ST_PRE_REL: begin
                    clk_gate_ok_q  <= 1'b0;
                    force_clk_on_q <= 1'b0;
                    rst_fsm_n_q    <= 1'b0;
                    if (!eff_rst_req_n) begin
                        cnt_q          <= '0;
                        force_clk_on_q <= SYNC_RST_IP;
                        state_q        <= ST_RST_HOLD;
                    end else if ((EFF_PRE_CYC <= 1) || (cnt_q == PRE_LIM)) begin
                        cnt_q       <= '0;
                        rst_fsm_n_q <= 1'b1;
                        state_q     <= (POST_CYC > 0) ? ST_RST_REL : ST_RUN;
                        if (POST_CYC == 0) begin
                            clk_gate_ok_q <= 1'b1;
                            sw_req_ack    <= sw_rst_req_sync_n;
                        end
                    end else begin
                        cnt_q <= cnt_q + CNT_ONE;
                    end
                end

                ST_RST_REL: begin
                    clk_gate_ok_q  <= 1'b0;
                    force_clk_on_q <= 1'b0;
                    rst_fsm_n_q    <= 1'b1;
                    if (!eff_rst_req_n) begin
                        cnt_q          <= '0;
                        rst_fsm_n_q    <= 1'b0;
                        force_clk_on_q <= SYNC_RST_IP;
                        state_q        <= ST_RST_HOLD;
                    end else if ((POST_CYC <= 1) || (cnt_q == POST_LIM)) begin
                        cnt_q         <= '0;
                        clk_gate_ok_q <= 1'b1;
                        sw_req_ack    <= sw_rst_req_sync_n;
                        state_q       <= ST_RUN;
                    end else begin
                        cnt_q <= cnt_q + CNT_ONE;
                    end
                end

                default: begin
                    state_q        <= ST_RST_HOLD;
                    cnt_q          <= '0;
                    rst_fsm_n_q    <= 1'b0;
                    clk_gate_ok_q  <= 1'b0;
                    force_clk_on_q <= SYNC_RST_IP;
                    sw_req_ack     <= 1'b0;
                end
            endcase
        end
    end

    // Synchronous enable output to paired crg_icg(s)
    assign clk_en_out = dft_cg_en
                        ? {NUM_CLKS{1'b1}}
                        : ({NUM_CLKS{force_clk_on_q}} | ({NUM_CLKS{clk_gate_ok_q}} & req_clk_en_sync));

    // 1-cycle settled clock enable status in clk_parent domain (pure FF Q-pin -> CDC-clean to APB)
    always_ff @(posedge clk_parent or negedge por_rst_eff_n) begin
        if (!por_rst_eff_n) begin
            clk_en_stat <= {NUM_CLKS{SYNC_RST_IP}};
        end else begin
            clk_en_stat <= clk_en_out;
        end
    end

    // Glitch-free registered reset output via dedicated DFT reset MUX
    crg_dft_rst_mux u_cbc_dft_rst_mux (
        .func_rst_n     (rst_fsm_n_q),
        .dft_rst_n      (dft_rst_n),
        .dft_rst_bypass (dft_rst_bypass),
        .rst_out_n      (rst_out_n)
    );

    // Register the status before crossing into APB. The acknowledgement
    // remains the source of truth for completion of a transaction.
    always_ff @(posedge clk_parent or negedge por_rst_eff_n) begin
        if (!por_rst_eff_n) cbc_busy <= 1'b1;
        else cbc_busy <= (state_q != ST_RUN) && (state_q != ST_RST_PARK);
    end

endmodule
