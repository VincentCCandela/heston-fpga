// book_side.v
//
// One side of the order book: the best N price levels, kept sorted in
// registers (bids high -> low, asks low -> high). Entry 0 is the touch.
//
// One update per clock: "add delta shares at this price". All N levels compare
// against the price in parallel, so finding the level, inserting a new level
// (everything behind it shifts back one place) or removing an emptied level
// (everything behind it shifts forward) takes a single clock whatever N is.
// This is the part of a book that software does with a tree or a sorted array
// and a loop.
//
// Levels pushed past N are dropped (counted in n_dropped). The touch is exact
// as long as fewer than N better levels exist, which is all the market maker
// reads.

module book_side #(
    parameter IS_BID = 1,
    parameter N      = 16
) (
    input  wire               clk,
    input  wire               rst,
    input  wire               op_valid,
    input  wire [31:0]        op_px,
    input  wire signed [32:0] op_delta,
    output wire [31:0]        top_px,
    output wire [31:0]        top_qty,
    output wire               top_ok,
    output reg  [31:0]        n_dropped
);
    // Entry N is an always-empty sentinel so "shift forward" can read i+1.
    reg [31:0] px [0:N];
    reg [31:0] q  [0:N];
    reg        v  [0:N];

    assign top_px  = px[0];
    assign top_qty = q[0];
    assign top_ok  = v[0];

    integer i;
    reg     found;
    integer m, pos;

    // Which level matches, and where a new level would go (number of levels
    // strictly better than op_px; they form a prefix because the array is sorted)
    always @* begin
        found = 1'b0;
        m     = 0;
        pos   = N;
        for (i = N - 1; i >= 0; i = i - 1) begin
            if (v[i] && px[i] == op_px) begin
                found = 1'b1;
                m     = i;
            end
            if (!(v[i] && (IS_BID ? (px[i] > op_px) : (px[i] < op_px))))
                pos = i;
        end
    end

    wire signed [33:0] newq = $signed({2'b00, q[m]}) + $signed({op_delta[32], op_delta});

    always @(posedge clk) begin
        if (rst) begin
            for (i = 0; i <= N; i = i + 1) begin
                v[i]  <= 1'b0;
                px[i] <= 32'd0;
                q[i]  <= 32'd0;
            end
            n_dropped <= 32'd0;
        end else if (op_valid) begin
            if (found) begin
                if (newq <= 0) begin
                    // level emptied: shift everything behind it forward
                    for (i = 0; i < N; i = i + 1)
                        if (i >= m) begin
                            px[i] <= px[i + 1];
                            q[i]  <= q[i + 1];
                            v[i]  <= v[i + 1];
                        end
                end else begin
                    q[m] <= newq[31:0];
                end
            end else if (op_delta > 0) begin
                if (pos < N) begin
                    // new level: shift everything behind it back, insert
                    for (i = 1; i < N; i = i + 1)
                        if (i > pos) begin
                            px[i] <= px[i - 1];
                            q[i]  <= q[i - 1];
                            v[i]  <= v[i - 1];
                        end
                    px[pos] <= op_px;
                    q[pos]  <= op_delta[31:0];
                    v[pos]  <= 1'b1;
                    if (v[N - 1]) n_dropped <= n_dropped + 32'd1;
                end else begin
                    n_dropped <= n_dropped + 32'd1;     // worse than all N levels
                end
            end
            // a reduction on a level we don't hold (dropped earlier) is ignored
        end
    end
endmodule
