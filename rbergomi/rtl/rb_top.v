// Board-independent top level of the rough Bergomi build: UART <-> register
// bus <-> the Monte Carlo engine.  The serial protocol and its interpreter
// are the Heston/Bates design's (rtl/top/bus_bridge.v, rtl/common/uart.v,
// unchanged), so the host's link layer (host/hestonfpga/link.py) carries
// this build too; the build tells itself apart by the ID at 0xC000.  "RBG2"
// is the engine with path statistics (the first build, "RBG1", priced
// European payoffs only, and would ignore the path words).
//
// Address map (16-bit word addresses, 32-bit words)
//   0x0000 - 0x7FFF   rough Bergomi engine      (rbergomi/rtl/rb_engine.v)
//   0xC000            ID          0x52424732 ("RBG2")
//   0xC001            CLK_HZ
//   0xC002            CONFIG      {LNSTEP[31:28], LNSEG[27:24], LNB[23:20], LNM[19:16], NF[15:8], P[7:0]}
//   0xC003            FLAGS       bit0 receive FIFO overflowed (sticky until reset)
//
// 'X' wait mask bit0: the engine is busy.  '?' answers "HST1", the protocol's
// identification (the same interpreter as the other builds).
//
// tx_hold is flow control for a link that has it (the ESP-01S, rtl/top/esp_link.v): while it
// is high the byte being sent is finished and no new one is started, and the command
// interpreter waits with it.  Synchronous to clk; tie it low for a link without flow control.
`include "rb_defs.vh"
`default_nettype none
module rb_top #(
    parameter CLK_HZ = 50000000,
    parameter BAUD   = 1000000,
    parameter P      = 6,
    parameter NF     = 8,
    parameter LNM    = 5
) (
    input  wire       clk,
    input  wire       rst,
    input  wire       uart_rxd,
    output wire       uart_txd,
    input  wire       tx_hold,
    output wire       busy,
    output wire       rx_overflow,
    output wire       rx_activity
);
    localparam DIV = CLK_HZ / BAUD;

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
    bus_bridge u_bridge (
        .clk(clk), .rst(rst),
        .rx_data(fifo_q), .rx_avail(~fifo_empty), .rx_rd(fifo_rd),
        .tx_data(tx_byte), .tx_valid(tx_valid), .tx_ready(tx_ready & ~tx_hold),
        .bus_we(bus_we), .bus_re(bus_re), .bus_addr(bus_addr), .bus_wdata(bus_wdata),
        .bus_rdata(bus_rdata), .busy({7'd0, busy}));

    wire sel_eng = ~bus_addr[15];
    wire [31:0] eng_rdata;
    rb_engine #(.P(P), .NF(NF), .LNM(LNM)) u_eng (
        .clk(clk), .rst(rst),
        .bus_we(bus_we & sel_eng), .bus_re(bus_re & sel_eng), .bus_addr(bus_addr[14:0]), .bus_wdata(bus_wdata),
        .bus_rdata(eng_rdata), .bus_rvalid(), .busy(busy), .done_pulse());

    localparam [3:0] C_LNST = `RB_LNSTEP, C_LNSEG = `RB_LNSEG, C_LNB = `RB_LNB, C_LNM = LNM;
    localparam [7:0] C_NF = NF, C_P = P;
    reg        rsel = 1'b0;
    reg [31:0] top_rdata = 32'd0;
    always @(posedge clk) begin
        rsel <= sel_eng;
        case (bus_addr[1:0])
            2'd0: top_rdata <= 32'h52424732;
            2'd1: top_rdata <= CLK_HZ;
            2'd2: top_rdata <= {C_LNST, C_LNSEG, C_LNB, C_LNM, C_NF, C_P};
            2'd3: top_rdata <= {31'd0, rx_overflow};
        endcase
    end
    always @(*) bus_rdata = rsel ? eng_rdata : top_rdata;
endmodule
`default_nettype wire
