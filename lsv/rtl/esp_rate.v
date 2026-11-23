// Rate converter for the ESP-01S link of a build whose UART runs faster than the module's: the LSV
// build talks 2 Mbaud (lsv/rtl/lsv_c5g_top.v), the module 1 Mbaud to every build (esp01s/main/hft.h).
//
// It sits on the engines' side of the link switch (rtl/top/esp_link.v), so neither the USB link nor
// the passthrough to the module goes through it:
//
//   on = 1 (SW0 up, SW1 down)
//     module -> engines   each byte received at LINK_DIV clocks per bit is sent on at CORE_DIV
//     engines -> module   each byte received at CORE_DIV joins a queue of 2^LNQ bytes, sent on at
//                         LINK_DIV.  While the queue is half full `hold` asks the engines to start no
//                         new byte (heston_top's tx_hold, the same input the module's pauses use), so
//                         it never overflows.  A pause from the module (link_hold, its GPIO0) stops the
//                         queue's output after the byte on the line, as it stops the engines' UART in
//                         the builds without a converter.
//   on = 0              wires: link_rxd to core_rxd, core_txd to link_txd, no hold.
//
// The module's side must be the slower one (LINK_DIV > CORE_DIV): towards the engines there is no flow
// control, so the engines' side has to keep up with the module.  Each direction adds about one byte
// time of the slower side to the link's latency.  Reset with the engines (esp_link's core_rst): every
// client starts with empty queues; `lost` (sticky until then) says a queue overflowed, which the
// rates and the hold rule out.
`default_nettype none
module esp_rate #(
    parameter CORE_DIV = 25,          // clocks per bit on the engines' side (2 Mbaud at 50 MHz)
    parameter LINK_DIV = 50,          // ... on the module's side (1 Mbaud)
    parameter LNQ      = 4            // log2 of the queue towards the module
) (
    input  wire clk,
    input  wire rst,                  // the engines' reset
    input  wire on,                   // the ESP-01S is the link (and no passthrough)
    input  wire link_rxd,             // esp_link's core_rxd: the module's TX while on
    output wire core_rxd,             // the engines' UART receive pin
    input  wire core_txd,             // the engines' UART transmit pin
    output wire link_txd,             // esp_link's core_txd: the module's RX while on
    input  wire link_hold,            // the module asks for a pause (esp_link's esp_hold)
    output reg  hold,                 // the engines: start no new byte
    output wire lost                  // a byte was dropped (should never happen)
);
    wire r = rst | ~on;
    initial hold = 1'b0;

    // ---- module -> engines ------------------------------------------------------------------------
    wire [7:0] dn_b, dn_q;
    wire       dn_v, dn_empty, dn_ready, dn_txd, dn_lost;
    reg        dn_go = 1'b0;
    uart_rx #(.DIV(LINK_DIV)) u_dn_rx (.clk(clk), .rst(r), .rxd(link_rxd), .data(dn_b), .valid(dn_v));
    esp_queue #(.LN(2)) u_dn_q (
        .clk(clk), .rst(r), .wr(dn_v), .din(dn_b), .rd(dn_go), .dout(dn_q), .empty(dn_empty), .n(), .lost(dn_lost));
    always @(posedge clk) dn_go <= ~r & ~dn_empty & dn_ready & ~dn_go;      // one byte per pulse
    uart_tx #(.DIV(CORE_DIV)) u_dn_tx (.clk(clk), .rst(r), .data(dn_q), .valid(dn_go), .ready(dn_ready),
                                       .txd(dn_txd));

    // ---- engines -> module ------------------------------------------------------------------------
    wire [7:0]   up_b, up_q;
    wire         up_v, up_empty, up_ready, up_txd, up_lost;
    wire [LNQ:0] up_n;                          // bytes in the queue
    reg          up_go = 1'b0;
    uart_rx #(.DIV(CORE_DIV)) u_up_rx (.clk(clk), .rst(r), .rxd(core_txd), .data(up_b), .valid(up_v));
    esp_queue #(.LN(LNQ)) u_up_q (
        .clk(clk), .rst(r), .wr(up_v), .din(up_b), .rd(up_go), .dout(up_q), .empty(up_empty), .n(up_n),
        .lost(up_lost));
    always @(posedge clk) begin
        up_go <= ~r & ~up_empty & up_ready & ~up_go & ~link_hold;
        hold  <= ~r & (up_n >= (1 << (LNQ - 1)));
    end
    uart_tx #(.DIV(LINK_DIV)) u_up_tx (.clk(clk), .rst(r), .data(up_q), .valid(up_go), .ready(up_ready),
                                       .txd(up_txd));

    assign core_rxd = on ? dn_txd : link_rxd;
    assign link_txd = on ? up_txd : core_txd;
    assign lost     = dn_lost | up_lost;
endmodule

// A queue of 2^LN bytes in registers, first byte out without a clock (dout is the oldest while not
// empty).  Registers rather than rtl/common/uart.v's sync_fifo, which Quartus puts in a block RAM: the
// LSV build has few of those to spare, and a queue this small costs a few dozen ALMs.  A write while
// it is full is dropped and sets `lost`; a read while it is empty does nothing.
module esp_queue #(
    parameter LN = 4
) (
    input  wire        clk,
    input  wire        rst,
    input  wire        wr,
    input  wire [7:0]  din,
    input  wire        rd,
    output wire [7:0]  dout,
    output wire        empty,
    output reg  [LN:0] n,                       // bytes in it
    output reg         lost                     // sticky until rst
);
    localparam N = 1 << LN;
    (* ramstyle = "logic" *) reg [7:0] mem [0:N-1];
    reg [LN-1:0] wp = 0, rp = 0;
    wire put  = wr & (n != N);
    wire take = rd & (n != 0);
    assign empty = (n == 0);
    assign dout  = mem[rp];
    initial begin n = 0; lost = 1'b0; end
    always @(posedge clk) begin
        if (put) mem[wp] <= din;
        if (rst) begin
            wp <= 0; rp <= 0; n <= 0; lost <= 1'b0;
        end else begin
            if (put) wp <= wp + 1'b1;
            if (take) rp <= rp + 1'b1;
            if (wr & ~put) lost <= 1'b1;
            if (put & ~take) n <= n + 1'b1;
            else if (take & ~put) n <= n - 1'b1;
        end
    end
endmodule
`default_nettype wire
