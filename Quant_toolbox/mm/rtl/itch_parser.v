// itch_parser.v
//
// NASDAQ TotalView-ITCH 5.0 parser, one byte per clock.
//
// Input: the byte stream as it appears in NASDAQ's ITCH files (and inside
// MoldUDP64 packets): a 2-byte big-endian length, then the message.
//
// The bytes of a message are written into a small buffer by position. When
// the last byte arrives, the fields are decoded straight out of the buffer
// (every field is at a fixed offset for a given message type), so a message is
// fully decoded 2 clocks after its last byte.
//
// Only messages for one stock come out (matched on the stock locate code).
// The locate is either set directly (cfg_locate) or learned from the Stock
// Directory ('R') message whose symbol equals cfg_symbol.
//
// Message types used by the order book (offsets from the ITCH 5.0 spec):
//   'A' Add Order               36 bytes   ref 11, side 19, shares 20, stock 24, price 32
//   'F' Add Order with MPID     40 bytes   same as 'A'
//   'E' Order Executed          31 bytes   ref 11, shares 19
//   'C' Order Executed w/ Price 36 bytes   ref 11, shares 19, price 32
//   'X' Order Cancel            23 bytes   ref 11, shares 19
//   'D' Order Delete            19 bytes   ref 11
//   'U' Order Replace           35 bytes   orig ref 11, new ref 19, shares 27, price 31
//   'P' Trade (non-cross)       44 bytes   ref 11, side 19, shares 20, stock 24, price 32
//   'R' Stock Directory         39 bytes   stock 11
// Prices are integers in 1/10000 dollar (4 implied decimals).

module itch_parser (
    input  wire        clk,
    input  wire        rst,
    input  wire        in_valid,
    input  wire [7:0]  in_data,
    input  wire [63:0] cfg_symbol,    // 8 ASCII chars, space padded, first char in [63:56]
    input  wire [15:0] cfg_locate,    // 0 = learn it from the 'R' message

    output reg         msg_end,       // 1 clock: last byte of a message (any stock) arrived
    output reg         ev_valid,      // 1 clock: decoded message for our stock
    output reg  [7:0]  ev_type,
    output reg  [63:0] ev_ref,
    output reg  [63:0] ev_new_ref,    // 'U' only
    output reg         ev_buy,        // 'A' 'F' 'P'
    output reg  [31:0] ev_shares,
    output reg  [31:0] ev_price,      // 'A' 'F' 'C' 'U' 'P'
    output wire [15:0] locate,
    output reg  [31:0] n_msgs,
    output reg  [31:0] n_matched
);
    localparam BUF = 48;              // longest message we decode is 44 bytes

    reg  [1:0]  phase;                // 0 length hi, 1 length lo, 2 body
    reg  [15:0] len, idx;
    reg  [7:0]  mb [0:BUF-1];
    reg         decode;
    reg  [15:0] learned;

    assign locate = (cfg_locate != 16'd0) ? cfg_locate : learned;

    // ---------------------------------------------------------------- framing
    always @(posedge clk) begin
        msg_end <= 1'b0;
        decode  <= 1'b0;
        if (rst) begin
            phase <= 2'd0;
            idx   <= 16'd0;
            len   <= 16'd0;
        end else if (in_valid) begin
            case (phase)
            2'd0: begin
                len[15:8] <= in_data;
                phase     <= 2'd1;
            end
            2'd1: begin
                len[7:0] <= in_data;
                idx      <= 16'd0;
                phase    <= ({len[15:8], in_data} == 16'd0) ? 2'd0 : 2'd2;
            end
            default: begin
                if (idx < BUF) mb[idx] <= in_data;
                if (idx == len - 16'd1) begin
                    phase   <= 2'd0;
                    decode  <= 1'b1;
                    msg_end <= 1'b1;
                end
                idx <= idx + 16'd1;
            end
            endcase
        end
    end

    // ---------------------------------------------------------------- fields
    wire [7:0]  t      = mb[0];
    wire [15:0] loc    = {mb[1], mb[2]};
    wire [63:0] f_ref  = {mb[11], mb[12], mb[13], mb[14], mb[15], mb[16], mb[17], mb[18]};
    wire [63:0] f_sym  = f_ref;                                   // 'R': stock at offset 11
    wire [63:0] f_nref = {mb[19], mb[20], mb[21], mb[22], mb[23], mb[24], mb[25], mb[26]};
    wire [31:0] sh19   = {mb[19], mb[20], mb[21], mb[22]};
    wire [31:0] sh20   = {mb[20], mb[21], mb[22], mb[23]};
    wire [31:0] sh27   = {mb[27], mb[28], mb[29], mb[30]};
    wire [31:0] px31   = {mb[31], mb[32], mb[33], mb[34]};
    wire [31:0] px32   = {mb[32], mb[33], mb[34], mb[35]};
    wire        buy19  = (mb[19] == "B");

    wire book_type = (t == "A") || (t == "F") || (t == "E") || (t == "C") ||
                     (t == "X") || (t == "D") || (t == "U") || (t == "P");
    wire ours      = (locate != 16'd0) && (loc == locate);

    // ---------------------------------------------------------------- decode
    always @(posedge clk) begin
        ev_valid <= 1'b0;
        if (rst) begin
            learned   <= 16'd0;
            n_msgs    <= 32'd0;
            n_matched <= 32'd0;
        end else if (decode) begin
            n_msgs <= n_msgs + 32'd1;
            if (t == "R" && f_sym == cfg_symbol)
                learned <= loc;
            if (book_type && ours) begin
                n_matched  <= n_matched + 32'd1;
                ev_valid   <= 1'b1;
                ev_type    <= t;
                ev_ref     <= f_ref;
                ev_new_ref <= f_nref;
                ev_buy     <= buy19;
                ev_shares  <= 32'd0;
                ev_price   <= 32'd0;
                case (t)
                "A", "F", "P": begin ev_shares <= sh20; ev_price <= px32; end
                "E", "X":      begin ev_shares <= sh19; end
                "C":           begin ev_shares <= sh19; ev_price <= px32; end
                "U":           begin ev_shares <= sh27; ev_price <= px31; end
                default: ;
                endcase
            end
        end
    end
endmodule
