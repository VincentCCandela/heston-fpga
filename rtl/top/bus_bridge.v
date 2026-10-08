// Serial command interpreter: turns a byte stream into reads and writes on
// the 16-bit address / 32-bit data register bus.  All multi-byte fields are
// little-endian.
//
//   'W' addr[2] count[2] data[4*count]   write `count` words from `addr` upward
//   'R' addr[2] count[2]                 read `count` words; replies 4*count bytes
//   'X' mask[1]                          wait until (busy & mask) == 0; replies 'K'
//   '?'                                  replies "HST1"
//   anything else                        ignored (0x00 is the recommended filler)
//
// The host can queue  W(parameters) W(start) X R(results)  in one transfer
// and read the whole reply when it arrives: one USB round trip per solve.
`default_nettype none
module bus_bridge (
    input  wire        clk,
    input  wire        rst,
    // received bytes (first-word fall-through FIFO)
    input  wire [7:0]  rx_data,
    input  wire        rx_avail,
    output reg         rx_rd,
    // transmitter
    output reg  [7:0]  tx_data,
    output reg         tx_valid,
    input  wire        tx_ready,
    // register bus
    output reg         bus_we,
    output reg         bus_re,
    output reg  [15:0] bus_addr,
    output reg  [31:0] bus_wdata,
    input  wire [31:0] bus_rdata,       // valid the cycle after bus_re
    input  wire [7:0]  busy
);
    localparam [3:0] S_CMD = 4'd0, S_HDR = 4'd1, S_WD = 4'd2, S_WR = 4'd3, S_RD = 4'd4, S_RL = 4'd5,
                     S_TX = 4'd6, S_XM = 4'd7, S_XW = 4'd8, S_NEXT = 4'd9;
    reg [3:0]  state;
    reg [7:0]  cmd;
    reg [1:0]  bcnt;
    reg [15:0] count;
    reg [31:0] sh;                      // word being received / sent
    reg [2:0]  txn;                     // bytes left to send from sh
    reg [3:0]  after_tx;                // state to return to after S_TX
    reg [7:0]  mask;

    wire take = rx_avail & ~rx_rd;      // a byte is on the FIFO output and not being popped

    initial begin
        state = S_CMD; cmd = 8'd0; bcnt = 2'd0; count = 16'd0; sh = 32'd0; txn = 3'd0; after_tx = S_CMD;
        mask = 8'd0; rx_rd = 1'b0; tx_data = 8'd0; tx_valid = 1'b0; bus_we = 1'b0; bus_re = 1'b0;
        bus_addr = 16'd0; bus_wdata = 32'd0;
    end

    always @(posedge clk) begin
        rx_rd    <= 1'b0;
        tx_valid <= 1'b0;
        bus_we   <= 1'b0;
        bus_re   <= 1'b0;
        if (rst) begin
            state <= S_CMD;
        end else begin
            case (state)
                S_CMD: if (take) begin
                    rx_rd <= 1'b1;
                    cmd   <= rx_data;
                    bcnt  <= 2'd0;
                    case (rx_data)
                        8'h57, 8'h52: state <= S_HDR;
                        8'h58:        state <= S_XM;
                        8'h3F: begin
                            sh       <= 32'h31545348;        // "HST1", first byte in the low bits
                            txn      <= 3'd4;
                            after_tx <= S_CMD;
                            state    <= S_TX;
                        end
                        default: ;
                    endcase
                end
                S_HDR: if (take) begin                       // addr lo, addr hi, count lo, count hi
                    rx_rd <= 1'b1;
                    bcnt  <= bcnt + 2'd1;
                    case (bcnt)
                        2'd0: bus_addr[7:0]  <= rx_data;
                        2'd1: bus_addr[15:8] <= rx_data;
                        2'd2: count[7:0]     <= rx_data;
                        2'd3: begin
                            count[15:8] <= rx_data;
                            state <= ({rx_data, count[7:0]} == 16'd0) ? S_CMD
                                   : (cmd == 8'h57) ? S_WD : S_RD;
                        end
                    endcase
                end
                S_WD: if (take) begin                        // four data bytes, LSB first
                    rx_rd <= 1'b1;
                    sh    <= {rx_data, sh[31:8]};
                    bcnt  <= bcnt + 2'd1;
                    if (bcnt == 2'd3) state <= S_WR;
                end
                S_WR: begin
                    bus_we    <= 1'b1;
                    bus_wdata <= sh;
                    state     <= S_NEXT;
                end
                S_RD: begin
                    bus_re <= 1'b1;
                    state  <= S_RL;
                end
                S_RL: if (!bus_re) begin                     // bus_re was visible last cycle: data is here
                    sh       <= bus_rdata;
                    txn      <= 3'd4;
                    after_tx <= S_NEXT;
                    state    <= S_TX;
                end
                S_TX: begin
                    if (txn == 3'd0) begin
                        if (tx_ready & ~tx_valid) state <= after_tx;
                    end else if (tx_ready & ~tx_valid) begin
                        tx_data  <= sh[7:0];
                        tx_valid <= 1'b1;
                        sh       <= {8'd0, sh[31:8]};
                        txn      <= txn - 3'd1;
                    end
                end
                S_NEXT: begin                                // one word done: advance or finish
                    bus_addr <= bus_addr + 16'd1;
                    count    <= count - 16'd1;
                    bcnt     <= 2'd0;
                    if (count == 16'd1) state <= S_CMD;
                    else                state <= (cmd == 8'h57) ? S_WD : S_RD;
                end
                S_XM: if (take) begin
                    rx_rd <= 1'b1;
                    mask  <= rx_data;
                    state <= S_XW;
                end
                S_XW: if ((busy & mask) == 8'd0) begin
                    sh       <= 32'h0000004B;                // 'K'
                    txn      <= 3'd1;
                    after_tx <= S_CMD;
                    state    <= S_TX;
                end
                default: state <= S_CMD;
            endcase
        end
    end
endmodule
`default_nettype wire
