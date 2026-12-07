// Board-independent top level: UART <-> register bus <-> the two engines.
//
// Build options (parameters)
//   JUMP_LNL   log2 of the lanes of the PDE engine's jump unit; 0 leaves the
//              unit out and the engine prices Heston only.  With the unit the
//              engine prices Bates and, jumps switched off, Heston - the same
//              bits either way.
//   PF_P       processing elements of the particle filter (1024 particles each); 0 leaves the filter
//              out (the board-only builds, docs/all_on_board.md: the strategy doesn't use it)
//   PF_JUMPS   1: the filter can weigh a jump component (Bates); with jumps
//              switched off it is the Heston filter
//
// Address map (16-bit word addresses, 32-bit words)
//   0x0000 - 0x1FFF   PDE engine          (rtl/pde/pde_engine.v)
//   0x4000 - 0x7FFF   particle filter     (rtl/pf/pf_engine.v)
//   0xC000            ID          0x48535431 ("HST1")
//   0xC001            CLK_HZ
//   0xC002            CONFIG      {x-grid profiles - 1 [31:29], PF_JUMPS[28], PF_LNB[27:24], PF_LNM[23:20],
//                                  PF_LNP[19:16], PF_P[15:12], JUMP_LNL[11:8], LNV[7:4], LNX[3:0]}
//   0xC003            FLAGS       bit0 receive FIFO overflowed (sticky until reset)
//                                 WITH_FLASH_BOOT: bits 9:8 the flash boot's result (rtl/top/flash_boot.v: 0 reading,
//                                 1 started, 2 no image, 3 wrong sum), bit 10 still reading
//
// 'X' wait mask bits: bit0 PDE engine busy, bit1 particle filter busy.
//
// tx_hold is flow control for a link that has it (the ESP-01S, rtl/top/esp_link.v): while it
// is high the byte being sent is finished and no new one is started, and the command
// interpreter waits with it.  Synchronous to clk; tie it low for a link without flow control.
`include "pde_defs.vh"
`default_nettype none
module heston_top #(
    parameter CLK_HZ   = 50000000,
    parameter BAUD     = 1000000,
    parameter JUMP_LNL = 0,
    parameter PF_P     = 4,
    parameter PF_LNP   = 10,
    parameter PF_LNM   = 7,
    parameter PF_LNB   = 10,
    parameter PF_JUMPS = 0
) (
    input  wire       clk,
    input  wire       rst,
    input  wire       uart_rxd,
    output wire       uart_txd,
    input  wire       tx_hold,
    output wire       pde_busy,
    output wire       pf_busy,
    output wire [31:0] pde_cycles,      // the engines' CYCLES registers, for the board's status screen
    output wire [31:0] pf_cycles,
    output wire       rx_overflow,
    output wire       rx_activity
`ifdef WITH_SOC
    ,                                   // the board's own processor (rtl/soc/soc.v, docs/all_on_board.md)
    output wire [17:0] sram_addr,
    output wire [15:0] sram_dq_out,
    output wire        sram_dq_oe,
    input  wire [15:0] sram_dq_in,
    output wire        sram_ce_n,
    output wire        sram_oe_n,
    output wire        sram_we_n,
    output wire        sram_lb_n,
    output wire        sram_ub_n,
    input  wire        esp_rxd,
    output wire        esp_txd,
    // the status screen (rtl/top/hdmi_monitor.v): the program's bytes for its text, and what it counts
    output wire        scr_we,
    output wire [10:0] scr_addr,
    output wire [7:0]  scr_data,
    output wire [4:0]  ev               // one-clock pulses: {a byte out on the USB link, a byte in, a byte to
                                        // the ESP-01S, a byte from it, an instruction fetched}
`endif
);
    localparam DIV = CLK_HZ / BAUD;
    localparam NPROF_M1 = `PDE_NPROF - 1;

    // ---- serial link ----------------------------------------------------
    wire [7:0] rx_byte, fifo_q, tx_byte;
    wire       rx_valid, fifo_empty, fifo_rd, tx_valid, tx_ready;
    uart_rx #(.DIV(DIV)) u_rx (.clk(clk), .rst(rst), .rxd(uart_rxd), .data(rx_byte), .valid(rx_valid));
    sync_fifo #(.DW(8), .AW(9)) u_fifo (
        .clk(clk), .rst(rst), .wr(rx_valid), .din(rx_byte), .rd(fifo_rd), .dout(fifo_q),
        .empty(fifo_empty), .full(), .overflow(rx_overflow));
    uart_tx #(.DIV(DIV)) u_tx (.clk(clk), .rst(rst), .data(tx_byte), .valid(tx_valid), .ready(tx_ready), .txd(uart_txd));
    assign rx_activity = ~fifo_empty;

    // ---- register bus ---------------------------------------------------
    wire        bus_we, bus_re;
    wire [15:0] bus_addr;
    wire [31:0] bus_wdata;
    reg  [31:0] bus_rdata;
`ifdef WITH_SOC
    wire        b_we, b_re;
    wire [15:0] b_addr;
    wire [31:0] b_wdata;
`ifdef WITH_FLASH_BOOT
    // the processor's program from the configuration flash at power-up (rtl/top/flash_boot.v): its writes go
    // where the USB interpreter's would, and the interpreter waits until it is done
    wire        fb_busy, fb_we, u_we, u_re;
    wire [15:0] fb_addr, u_addr;
    wire [31:0] fb_wdata, u_wdata;
    wire [1:0]  fb_result;
    flash_boot u_boot (
        .clk(clk), .rst(rst), .busy(fb_busy), .h_we(fb_we), .h_addr(fb_addr), .h_wdata(fb_wdata),
        .result(fb_result));
    bus_bridge u_bridge (
        .clk(clk), .rst(rst | fb_busy),
        .rx_data(fifo_q), .rx_avail(~fifo_empty), .rx_rd(fifo_rd),
        .tx_data(tx_byte), .tx_valid(tx_valid), .tx_ready(tx_ready & ~tx_hold),
        .bus_we(u_we), .bus_re(u_re), .bus_addr(u_addr), .bus_wdata(u_wdata),
        .bus_rdata(bus_rdata), .busy({6'd0, pf_busy, pde_busy}));
    assign b_we    = fb_busy ? fb_we    : u_we;
    assign b_re    = fb_busy ? 1'b0     : u_re;
    assign b_addr  = fb_busy ? fb_addr  : u_addr;
    assign b_wdata = fb_busy ? fb_wdata : u_wdata;
`else
    bus_bridge u_bridge (
        .clk(clk), .rst(rst),
        .rx_data(fifo_q), .rx_avail(~fifo_empty), .rx_rd(fifo_rd),
        .tx_data(tx_byte), .tx_valid(tx_valid), .tx_ready(tx_ready & ~tx_hold),
        .bus_we(b_we), .bus_re(b_re), .bus_addr(b_addr), .bus_wdata(b_wdata),
        .bus_rdata(bus_rdata), .busy({6'd0, pf_busy, pde_busy}));
`endif
    wire        s_we, s_re, s_gnt;
    wire [15:0] s_addr;
    wire [31:0] s_wdata, soc_rdata;
    bus_arb u_arb (
        .b_we(b_we), .b_re(b_re), .b_addr(b_addr), .b_wdata(b_wdata),
        .s_we(s_we), .s_re(s_re), .s_addr(s_addr), .s_wdata(s_wdata), .s_gnt(s_gnt),
        .we(bus_we), .re(bus_re), .addr(bus_addr), .wdata(bus_wdata));
    wire        ram_req, ram_we, ram_ready;
    wire [16:0] ram_addr;
    wire [31:0] ram_wdata, ram_rdata;
    wire [3:0]  ram_wstrb;
    wire        sel_soc = (bus_addr[15:14] == 2'b10);
    soc #(.CLK_HZ(CLK_HZ), .BAUD(BAUD), .ID(32'h48535431)) u_soc (
        .clk(clk), .rst(rst),
        .eng_we(s_we), .eng_re(s_re), .eng_addr(s_addr), .eng_wdata(s_wdata), .eng_rdata(bus_rdata),
        .eng_gnt(s_gnt), .eng_busy({6'd0, pf_busy, pde_busy}),
        .h_we(bus_we & sel_soc), .h_re(bus_re & sel_soc), .h_addr(bus_addr), .h_wdata(bus_wdata),
        .h_rdata(soc_rdata),
        .ram_req(ram_req), .ram_we(ram_we), .ram_addr(ram_addr), .ram_wdata(ram_wdata), .ram_wstrb(ram_wstrb),
        .ram_rdata(ram_rdata), .ram_ready(ram_ready),
        .esp_rxd(esp_rxd), .esp_txd(esp_txd),
        .scr_we(scr_we), .scr_addr(scr_addr), .scr_data(scr_data), .ev(ev[2:0]));
    assign ev[4:3] = {tx_valid & tx_ready, rx_valid};   // the USB link's bytes, out and in
    sram_ctrl u_sram (
        .clk(clk), .rst(rst), .req(ram_req), .we(ram_we), .addr(ram_addr), .wdata(ram_wdata), .wstrb(ram_wstrb),
        .rdata(ram_rdata), .ready(ram_ready),
        .sram_addr(sram_addr), .dq_out(sram_dq_out), .dq_oe(sram_dq_oe), .dq_in(sram_dq_in),
        .sram_ce_n(sram_ce_n), .sram_oe_n(sram_oe_n), .sram_we_n(sram_we_n), .sram_lb_n(sram_lb_n),
        .sram_ub_n(sram_ub_n));
`else
    bus_bridge u_bridge (
        .clk(clk), .rst(rst),
        .rx_data(fifo_q), .rx_avail(~fifo_empty), .rx_rd(fifo_rd),
        .tx_data(tx_byte), .tx_valid(tx_valid), .tx_ready(tx_ready & ~tx_hold),
        .bus_we(bus_we), .bus_re(bus_re), .bus_addr(bus_addr), .bus_wdata(bus_wdata),
        .bus_rdata(bus_rdata), .busy({6'd0, pf_busy, pde_busy}));
`endif

    wire sel_pde = (bus_addr[15:14] == 2'b00);
    wire sel_pf  = (bus_addr[15:14] == 2'b01);

    wire [31:0] pde_rdata, pf_rdata;
    pde_engine #(.JUMP_LNL(JUMP_LNL)) u_pde (
        .clk(clk), .rst(rst),
        .bus_we(bus_we & sel_pde), .bus_re(bus_re & sel_pde), .bus_addr(bus_addr), .bus_wdata(bus_wdata),
        .bus_rdata(pde_rdata), .bus_rvalid(), .busy(pde_busy), .done_pulse(), .cycle_count(pde_cycles));

    generate if (PF_P > 0) begin : g_pf
        pf_engine #(.P(PF_P), .LNP(PF_LNP), .LNM(PF_LNM), .LNB(PF_LNB), .JUMPS(PF_JUMPS)) u_pf (
            .clk(clk), .rst(rst),
            .bus_we(bus_we & sel_pf), .bus_re(bus_re & sel_pf), .bus_addr(bus_addr[13:0]), .bus_wdata(bus_wdata),
            .bus_rdata(pf_rdata), .bus_rvalid(), .busy(pf_busy), .done_pulse(), .cycle_count(pf_cycles));
    end else begin : g_no_pf
        assign pf_rdata  = 32'd0;
        assign pf_busy   = 1'b0;
        assign pf_cycles = 32'd0;
    end endgenerate

    reg [1:0]  rsel;
    reg [31:0] top_rdata;
    always @(posedge clk) begin
        rsel <= bus_addr[15:14];
        case (bus_addr[1:0])
            2'd0: top_rdata <= 32'h48535431;
            2'd1: top_rdata <= CLK_HZ;
            2'd2: top_rdata <= {NPROF_M1[2:0], PF_JUMPS[0], PF_LNB[3:0], PF_LNM[3:0], PF_LNP[3:0], PF_P[3:0],
                                JUMP_LNL[3:0], 4'd`PDE_LNV, 4'd`PDE_LNX};
`ifdef WITH_FLASH_BOOT
            2'd3: top_rdata <= {21'd0, fb_busy, fb_result, 7'd0, rx_overflow};
`else
            2'd3: top_rdata <= {31'd0, rx_overflow};
`endif
        endcase
    end
    always @(*) begin
        case (rsel)
            2'b00:   bus_rdata = pde_rdata;
            2'b01:   bus_rdata = pf_rdata;
`ifdef WITH_SOC
            2'b10:   bus_rdata = soc_rdata;
`endif
            default: bus_rdata = top_rdata;
        endcase
    end
endmodule
`default_nettype wire
