`timescale 1ns/1ps
//==============================================================================
// File        : crg_lib_defines.svh
// Description : Global technology selection macros for the 23-module CRG library.
//                 - Default (no macro)  : Synthesizable behavioral SystemVerilog
//                 - CRG_TECH_FPGA       : FPGA clock primitives (Xilinx example)
//                 - CRG_TECH_ASIC_STD   : Foundry standard-cell wrappers
//                 - CRG_TECH_DFT_OCC    : Replace crg_occ with Tessent/DFTMAX OCC
//
// Foundry Standard-Cell Porting Checklist (`CRG_TECH_ASIC_STD`):
//   crg_icg.sv         -> TECH_CLK_ICG    (Balanced ICG cell, size_only)
//   crg_clk_buf.sv     -> TECH_CLK_BUF    (Balanced clock buffer, size_only)
//   crg_clk_inv.sv     -> TECH_CLK_INV    (Balanced clock inverter, size_only)
//   crg_clk_and2.sv    -> TECH_CLK_AND2   (Balanced clock AND2, size_only)
//   crg_clk_or2.sv     -> TECH_CLK_OR2    (Balanced clock OR2, size_only)
//   crg_dft_clk_mux.sv -> TECH_CLK_MUX2   (Balanced clock MUX2, size_only)
//   crg_dft_rst_mux.sv -> TECH_RST_MUX2   (Glitch-safe reset MUX2, size_only)
//   crg_rst_and2.sv    -> TECH_RST_AND2   (Glitch-safe reset AND2, size_only)
//   crg_rst_or2.sv     -> TECH_RST_OR2    (Glitch-safe reset OR2, size_only)
//   crg_cdc_sync.sv    -> TECH_CDC_SYNC2_ARST / TECH_CDC_SYNC2_ASET (2-FF MTBF sync, dont_touch)
//   crg_rst_sync.sv    -> TECH_RST_SYNC_FF (Non-scan async-clear FF chain, dont_touch)
//   crg_occ.sv         -> dft_occ_macro   (Tessent / DFTMAX OCC, dont_touch)
//==============================================================================

`ifndef CRG_LIB_DEFINES_SVH
`define CRG_LIB_DEFINES_SVH

// Uncomment or pass +define+CRG_TECH_ASIC_STD / +define+CRG_TECH_DFT_OCC via CLI
// `define CRG_TECH_FPGA
// `define CRG_TECH_ASIC_STD
// `define CRG_TECH_DFT_OCC

`endif // CRG_LIB_DEFINES_SVH
