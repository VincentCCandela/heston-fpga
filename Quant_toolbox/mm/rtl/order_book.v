// order_book.v
//
// Builds the order book of one stock from parsed ITCH messages.
//
// ITCH is "order by order": an Add carries side and price, but Executes,
// Cancels, Deletes and Replaces only carry the order reference number. So the
// book needs two things:
//
//   1. an order table (block RAM): reference number -> side, price, shares.
//      Direct-mapped on the low ORDER_BITS bits of the reference. ITCH
//      reference numbers are handed out in sequence, so this spreads well. If a
//      slot is already taken by another live order, the old order is removed
//      from the book (counted in n_collide) so the book and the table agree.
//
//   2. the price levels (book_side.v): total shares at each price, top N per
//      side, updated in one clock.
//
// Each message turns into one or two level updates ("add +/-shares at price").
// Messages for one stock are at least 21 bytes = 21 clocks apart, and the
// longest path here (Replace) takes 8 clocks, so a simple state machine keeps
// up at line rate with no stalls.
//
// After the last level update of a message, book_upd pulses for 1 clock with
// the new best bid/ask on the outputs. Executions also produce a trade print.

module order_book #(
    parameter ORDER_BITS = 12,
    parameter LEVELS     = 16
) (
    input  wire        clk,
    input  wire        rst,               // also clears the order table (2^ORDER_BITS clocks)
    output reg         ready,

    input  wire        ev_valid,
    input  wire [7:0]  ev_type,
    input  wire [63:0] ev_ref,
    input  wire [63:0] ev_new_ref,
    input  wire        ev_buy,
    input  wire [31:0] ev_shares,
    input  wire [31:0] ev_price,

    output wire [31:0] bid_px,
    output wire [31:0] bid_qty,
    output wire        bid_ok,
    output wire [31:0] ask_px,
    output wire [31:0] ask_qty,
    output wire        ask_ok,
    output reg         book_upd,

    output reg         trade_valid,
    output reg  [31:0] trade_px,
    output reg  [31:0] trade_qty,

    output reg  [31:0] n_miss,            // reference not found (order added before we started)
    output reg  [31:0] n_collide,
    output wire [31:0] n_dropped
);
    localparam DEPTH = 1 << ORDER_BITS;
    localparam W     = 130;               // valid, buy, price[32], shares[32], ref[64]

    // ------------------------------------------------------------ order table
    reg  [W-1:0]          tbl [0:DEPTH-1];
    reg  [ORDER_BITS-1:0] rd_addr, wr_addr;
    reg                   wr_en;
    reg  [W-1:0]          wr_data, rd_data;

    always @(posedge clk) begin
        if (wr_en) tbl[wr_addr] <= wr_data;
        rd_data <= tbl[rd_addr];
    end

    wire        e_valid = rd_data[129];
    wire        e_buy   = rd_data[128];
    wire [31:0] e_px    = rd_data[127:96];
    wire [31:0] e_sh    = rd_data[95:64];
    wire [63:0] e_ref   = rd_data[63:0];

    // ------------------------------------------------------------ price levels
    reg               op_valid, op_buy, op_last;
    reg [31:0]        op_px;
    reg signed [32:0] op_delta;
    wire [31:0]       drop_b, drop_a;

    book_side #(.IS_BID(1), .N(LEVELS)) bids (
        .clk(clk), .rst(rst), .op_valid(op_valid && op_buy), .op_px(op_px), .op_delta(op_delta),
        .top_px(bid_px), .top_qty(bid_qty), .top_ok(bid_ok), .n_dropped(drop_b));
    book_side #(.IS_BID(0), .N(LEVELS)) asks (
        .clk(clk), .rst(rst), .op_valid(op_valid && !op_buy), .op_px(op_px), .op_delta(op_delta),
        .top_px(ask_px), .top_qty(ask_qty), .top_ok(ask_ok), .n_dropped(drop_a));
    assign n_dropped = drop_b + drop_a;

    // ------------------------------------------------------------ control
    localparam S_CLEAR = 3'd0, S_IDLE = 3'd1, S_WAIT = 3'd2, S_EXEC = 3'd3, S_ADD2 = 3'd4,
               S_UGAP  = 3'd5;
    reg [2:0]  st;
    reg [7:0]  typ;
    reg [63:0] key, nref;
    reg        sbuy, adding;
    reg [31:0] spx, sqty;
    reg [ORDER_BITS:0] clr;

    wire        hit  = e_valid && (e_ref == key);
    wire [31:0] nexe = (sqty < e_sh) ? sqty : e_sh;      // shares actually removed
    wire [31:0] rem  = e_sh - nexe;

    task level(input b, input [31:0] p, input signed [32:0] d, input last);
        begin
            op_valid <= 1'b1; op_buy <= b; op_px <= p; op_delta <= d; op_last <= last;
        end
    endtask

    always @(posedge clk) begin
        wr_en       <= 1'b0;
        op_valid    <= 1'b0;
        trade_valid <= 1'b0;
        book_upd    <= op_valid && op_last;              // levels are updated by now

        if (rst) begin
            st        <= S_CLEAR;
            clr       <= 0;
            ready     <= 1'b0;
            n_miss    <= 32'd0;
            n_collide <= 32'd0;
            book_upd  <= 1'b0;
        end else case (st)
        S_CLEAR: begin                                   // zero the table after reset
            wr_en   <= 1'b1;
            wr_addr <= clr[ORDER_BITS-1:0];
            wr_data <= {W{1'b0}};
            clr     <= clr + 1'b1;
            if (clr == DEPTH - 1) begin
                st    <= S_IDLE;
                ready <= 1'b1;
            end
        end

        S_IDLE: if (ev_valid) begin
            typ     <= ev_type;
            key     <= ev_ref;
            nref    <= ev_new_ref;
            sbuy    <= ev_buy;
            spx     <= ev_price;
            sqty    <= ev_shares;
            rd_addr <= ev_ref[ORDER_BITS-1:0];
            adding  <= (ev_type == "A") || (ev_type == "F");
            if (ev_type == "P") begin                     // hidden order traded: print only
                trade_valid <= 1'b1;
                trade_px    <= ev_price;
                trade_qty   <= ev_shares;
            end else begin
                st <= S_WAIT;
            end
        end

        S_UGAP: st <= S_WAIT;
        S_WAIT: st <= S_EXEC;                            // block RAM read

        S_EXEC: begin
            if (adding) begin
                if (e_valid) begin                       // slot taken: drop the old order
                    level(e_buy, e_px, -$signed({1'b0, e_sh}), 1'b0);
                    n_collide <= n_collide + 32'd1;
                end
                wr_en   <= 1'b1;
                wr_addr <= key[ORDER_BITS-1:0];
                wr_data <= {1'b1, sbuy, spx, sqty, key};
                st      <= S_ADD2;
            end else if (!hit) begin
                n_miss <= n_miss + 32'd1;
                st     <= S_IDLE;
            end else begin
                wr_en   <= 1'b1;
                wr_addr <= key[ORDER_BITS-1:0];
                case (typ)
                "E", "C", "X": begin
                    wr_data <= {(rem != 32'd0), e_buy, e_px, rem, e_ref};
                    level(e_buy, e_px, -$signed({1'b0, nexe}), 1'b1);
                    if (typ != "X") begin
                        trade_valid <= 1'b1;
                        trade_px    <= (typ == "C") ? spx : e_px;
                        trade_qty   <= nexe;
                    end
                    st <= S_IDLE;
                end
                "D": begin
                    wr_data <= {W{1'b0}};
                    level(e_buy, e_px, -$signed({1'b0, e_sh}), 1'b1);
                    st <= S_IDLE;
                end
                default: begin                           // "U": delete, then add the new order
                    wr_data <= {W{1'b0}};
                    level(e_buy, e_px, -$signed({1'b0, e_sh}), 1'b0);
                    adding  <= 1'b1;
                    key     <= nref;
                    sbuy    <= e_buy;                    // replace keeps the side
                    rd_addr <= nref[ORDER_BITS-1:0];
                    st      <= S_UGAP;               // let the delete reach the RAM first,
                end                                  // in case the new order uses the same slot
                endcase
            end
        end

        S_ADD2: begin
            level(sbuy, spx, $signed({1'b0, sqty}), 1'b1);
            st <= S_IDLE;
        end

        default: st <= S_IDLE;
        endcase
    end
endmodule
