// Board-independent top level of the LSV build: UART <-> register bus <-> the LSV engine.  The serial protocol
// and its interpreter are the Heston/Bates design's (rtl/top/bus_bridge.v, rtl/common/uart.v, unchanged), so the
// host's link layer (host/hestonfpga/link.py) carries this build too; the build tells itself apart by the ID at
// 0xC000.
//
// Address map (16-bit word addresses, 32-bit words)
//   0x0000 - 0x7FFF   the LSV engine            (lsv/rtl/lsv_engine.v)
//   0xC000            ID          0x4C535633 ("LSV3", with the backward march; "LSV2" before it, "LSV1" before
//                                 the second density)
//   0xC001            CLK_HZ
//   0xC002            CONFIG      {LNQ[27:24], LNSEG[23:20], LNSL[19:16], LNX[15:8], LNV[7:0]}: log2 of the quotes,
//                                 segments and slices the engine holds, of the grid's rows and lines
//   0xC003            FLAGS       bit0 receive FIFO overflowed (sticky until reset)
//
// 'X' wait mask bit0: the engine is busy.  '?' answers "HST1", the protocol's identification.
//
// WITH_SOC (the board-only build, docs/all_on_board.md): the board's own processor (rtl/soc/soc.v) as a second
// master of the register bus, its window at 0x8000 - 0xBFFF, its SRAM and the ESP-01S at SOC_BAUD; the engine
// forward-only (FWD_ONLY: lsv/rtl/lsv_engine.v) to make room for it.
//
// tx_hold is flow control for a link that has it (the ESP-01S, rtl/top/esp_link.v and lsv/rtl/esp_rate.v): while
// it is high the byte being sent is finished and no new one is started, and the command interpreter waits with it.
// Synchronous to clk; tie it low for a link without flow control.
`default_nettype none
module lsv_top #(
    parameter CLK_HZ   = 50000000,
    parameter BAUD     = 1000000,
    parameter SOC_BAUD = 1000000,
    parameter FWD_ONLY = 0
) (
    input  wire       clk,
    input  wire       rst,
    input  wire       uart_rxd,
    output wire       uart_txd,
    input  wire       tx_hold,
    output wire       busy,
    output wire [31:0] eng_cycles,      // the engine's CYCLES register, for the board's status screen
    output wire       rx_overflow,
    output wire       rx_activity
`ifdef WITH_SOC
    ,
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
    localparam [31:0] ENG_ID = FWD_ONLY ? 32'h4C535646 : 32'h4C535633;   // "LSVF" forward-only, "LSV3"

    // ---- serial link ----------------------------------------------------------------------------------------
    wire [7:0] rx_byte, fifo_q, tx_byte;
    wire       rx_valid, fifo_empty, fifo_rd, tx_valid, tx_ready;
    uart_rx #(.DIV(DIV)) u_rx (.clk(clk), .rst(rst), .rxd(uart_rxd), .data(rx_byte), .valid(rx_valid));
    sync_fifo #(.DW(8), .AW(9)) u_fifo (
        .clk(clk), .rst(rst), .wr(rx_valid), .din(rx_byte), .rd(fifo_rd), .dout(fifo_q),
        .empty(fifo_empty), .full(), .overflow(rx_overflow));
    uart_tx #(.DIV(DIV)) u_tx (.clk(clk), .rst(rst), .data(tx_byte), .valid(tx_valid), .ready(tx_ready),
                               .txd(uart_txd));
    assign rx_activity = ~fifo_empty;

    // ---- register bus ---------------------------------------------------------------------------------------
    wire        bus_we, bus_re;
    wire [15:0] bus_addr;
    wire [31:0] bus_wdata;
    reg  [31:0] bus_rdata;
`ifdef WITH_SOC
    wire        b_we, b_re;
    wire [15:0] b_addr;
    wire [31:0] b_wdata;
    bus_bridge u_bridge (
        .clk(clk), .rst(rst),
        .rx_data(fifo_q), .rx_avail(~fifo_empty), .rx_rd(fifo_rd),
        .tx_data(tx_byte), .tx_valid(tx_valid), .tx_ready(tx_ready & ~tx_hold),
        .bus_we(b_we), .bus_re(b_re), .bus_addr(b_addr), .bus_wdata(b_wdata),
        .bus_rdata(bus_rdata), .busy({7'd0, busy}));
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
    soc #(.CLK_HZ(CLK_HZ), .BAUD(SOC_BAUD), .ID(ENG_ID), .FPU_NARROW(1), .CPU_DIV(0)) u_soc (
        .clk(clk), .rst(rst),
        .eng_we(s_we), .eng_re(s_re), .eng_addr(s_addr), .eng_wdata(s_wdata), .eng_rdata(bus_rdata),
        .eng_gnt(s_gnt), .eng_busy({7'd0, busy}),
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
        .bus_rdata(bus_rdata), .busy({7'd0, busy}));
`endif

    wire sel_eng = ~bus_addr[15];
    wire [31:0] eng_rdata;
    lsv_engine #(.FWD_ONLY(FWD_ONLY)) u_eng (
        .clk(clk), .rst(rst),
        .bus_we(bus_we & sel_eng), .bus_re(bus_re & sel_eng), .bus_addr(bus_addr[14:0]), .bus_wdata(bus_wdata),
        .bus_rdata(eng_rdata), .bus_rvalid(), .busy(busy), .done_pulse(), .cycle_count(eng_cycles));

    localparam [3:0] C_LNQ = 4'd9, C_LNSEG = 4'd6, C_LNSL = 4'd4;
    localparam [7:0] C_LNX = 8'd8, C_LNV = 8'd5;
    reg [1:0]  rsel = 2'd0;
    reg [31:0] top_rdata = 32'd0;
    always @(posedge clk) begin
        rsel <= bus_addr[15:14];
        case (bus_addr[1:0])
            2'd0: top_rdata <= ENG_ID;
            2'd1: top_rdata <= CLK_HZ;
            2'd2: top_rdata <= {4'd0, C_LNQ, C_LNSEG, C_LNSL, C_LNX, C_LNV};
            2'd3: top_rdata <= {31'd0, rx_overflow};
        endcase
    end
    always @(*) begin
        case (rsel)
            2'b00, 2'b01: bus_rdata = eng_rdata;
`ifdef WITH_SOC
            2'b10:        bus_rdata = soc_rdata;
`endif
            default:      bus_rdata = top_rdata;
        endcase
    end
endmodule
`default_nettype wire
