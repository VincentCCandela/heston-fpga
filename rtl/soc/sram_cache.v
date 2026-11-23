// A cache in front of the board's SRAM for the processor (rtl/soc/soc.v): direct-mapped, lines of four words,
// 2^LINES_LOG2 lines (9: 8 KB, in block RAMs).  Reads allocate: a hit answers in the clock after the request
// (c_ready is then combinational), a miss waits until the write queue is empty, reads the line's four words from
// the SRAM and answers.  Writes go through to the SRAM by a queue of 2^QD_LOG2 entries (the processor goes on at
// once unless it is full) and update the line if it holds the word.  inval (held) empties every line, from the
// first, and goes on to the last however soon it falls; busy is high while that runs and while the cache has
// anything under way, sram_busy while it has something for the SRAM (a line being read, writes queued).
//
// The request (c_valid with c_addr, c_we, c_wdata, c_wstrb) stays up until c_ready, and drops for at least a
// clock afterwards, as PicoRV32's memory interface does.
`default_nettype none
module sram_cache #(
    parameter LINES_LOG2 = 9,
    parameter QD_LOG2 = 2
) (
    input  wire        clk,
    input  wire        rst,
    input  wire        inval,
    output wire        busy,
    output wire        sram_busy,
    input  wire        c_valid,
    input  wire        c_we,
    input  wire [16:0] c_addr,                  // a word address
    input  wire [31:0] c_wdata,
    input  wire [3:0]  c_wstrb,
    output wire        c_ready,
    output wire [31:0] c_rdata,
    output reg         m_req,
    output reg         m_we,
    output reg  [16:0] m_addr,
    output reg  [31:0] m_wdata,
    output reg  [3:0]  m_wstrb,
    input  wire [31:0] m_rdata,
    input  wire        m_ready
);
    localparam LINES = 1 << LINES_LOG2;
    localparam TW = 15 - LINES_LOG2;            // tag bits
    localparam QD = 1 << QD_LOG2;
    wire [LINES_LOG2-1:0] c_idx = c_addr[LINES_LOG2+1:2];
    wire [TW-1:0]         c_tag = c_addr[16:LINES_LOG2+2];

    // ---- the line store: four byte-wide RAMs, and the tags with their valid bits -----------------------------
    reg [7:0]  d0 [0:4*LINES-1];
    reg [7:0]  d1 [0:4*LINES-1];
    reg [7:0]  d2 [0:4*LINES-1];
    reg [7:0]  d3 [0:4*LINES-1];
    reg [TW:0] tags [0:LINES-1];                // {valid, tag}
    reg [31:0] dq;
    reg [TW:0] tq;
    reg [LINES_LOG2+1:0] dw_a;
    reg [31:0] dw_d;
    reg [3:0]  dw_be;
    reg [LINES_LOG2-1:0] tw_a;
    reg [TW:0] tw_d;
    reg        tw_e;
    always @(posedge clk) begin
        dq <= {d3[c_addr[LINES_LOG2+1:0]], d2[c_addr[LINES_LOG2+1:0]], d1[c_addr[LINES_LOG2+1:0]],
               d0[c_addr[LINES_LOG2+1:0]]};
        tq <= tags[c_idx];
        if (dw_be[0]) d0[dw_a] <= dw_d[7:0];
        if (dw_be[1]) d1[dw_a] <= dw_d[15:8];
        if (dw_be[2]) d2[dw_a] <= dw_d[23:16];
        if (dw_be[3]) d3[dw_a] <= dw_d[31:24];
        if (tw_e) tags[tw_a] <= tw_d;
    end

    // ---- the write queue ----------------------------------------------------------------------------------
    reg [16:0] qa [0:QD-1];
    reg [31:0] qd [0:QD-1];
    reg [3:0]  qs [0:QD-1];
    reg [QD_LOG2:0] qw, qr;
    wire q_empty = (qw == qr);
    wire q_full  = (qw[QD_LOG2] != qr[QD_LOG2]) && (qw[QD_LOG2-1:0] == qr[QD_LOG2-1:0]);

    // ---- control ------------------------------------------------------------------------------------------
    localparam [2:0] S_IDLE = 3'd0, S_DRAIN = 3'd1, S_FILL = 3'd2, S_FILLED = 3'd3, S_INV = 3'd4;
    reg [2:0]  state;
    reg        q_ok;                            // dq and tq hold the line of the request now up
    reg [1:0]  k;                               // the word of the line being read
    reg [31:0] fill_word;
    reg [LINES_LOG2-1:0] inv_i;
    reg        m_fill;                          // the SRAM access under way is the line's, not the queue's
    wire hit = q_ok && tq[TW] && tq[TW-1:0] == c_tag;
    wire idle_req = (state == S_IDLE) && c_valid && q_ok;
    wire wr_ok = idle_req && c_we && !q_full;
    wire rd_hit = idle_req && !c_we && hit;
    assign c_ready = wr_ok || rd_hit || (state == S_FILLED);
    assign c_rdata = (state == S_FILLED) ? fill_word : dq;
    assign sram_busy = m_req || !q_empty || state == S_DRAIN || state == S_FILL || state == S_FILLED;
    assign busy = sram_busy || state == S_INV || tw_e || inval;

    always @(posedge clk) begin
        dw_be <= 4'd0;
        tw_e  <= 1'b0;
        q_ok  <= (state == S_IDLE) && c_valid && !c_ready;
        if (rst) begin
            state <= S_INV; inv_i <= {LINES_LOG2{1'b0}}; qw <= 0; qr <= 0; m_req <= 1'b0; q_ok <= 1'b0;
        end else begin
            // the queue's head goes to the SRAM whenever no line is being read
            if (m_req && m_ready) begin
                m_req <= 1'b0;
                if (!m_fill) qr <= qr + 1'b1;
            end else if (!m_req && !q_empty && state != S_FILL) begin
                m_req <= 1'b1; m_fill <= 1'b0; m_we <= 1'b1;
                m_addr <= qa[qr[QD_LOG2-1:0]]; m_wdata <= qd[qr[QD_LOG2-1:0]]; m_wstrb <= qs[qr[QD_LOG2-1:0]];
            end
            if (wr_ok) begin
                qa[qw[QD_LOG2-1:0]] <= c_addr; qd[qw[QD_LOG2-1:0]] <= c_wdata; qs[qw[QD_LOG2-1:0]] <= c_wstrb;
                qw <= qw + 1'b1;
                if (hit) begin dw_a <= c_addr[LINES_LOG2+1:0]; dw_d <= c_wdata; dw_be <= c_wstrb; end
            end
            case (state)
            S_IDLE: if (inval) begin
                    state <= S_INV; inv_i <= {LINES_LOG2{1'b0}};
                end else if (idle_req && !c_we && !hit) state <= S_DRAIN;
            S_DRAIN: if (q_empty && !m_req) begin
                    state <= S_FILL; k <= 2'd0;
                    m_req <= 1'b1; m_fill <= 1'b1; m_we <= 1'b0; m_wstrb <= 4'h0;
                    m_addr <= {c_addr[16:2], 2'd0};
                end
            S_FILL: if (m_ready) begin
                    dw_a <= {c_idx, k}; dw_d <= m_rdata; dw_be <= 4'hF;
                    if (k == c_addr[1:0]) fill_word <= m_rdata;
                    if (k == 2'd3) begin
                        tw_a <= c_idx; tw_d <= {1'b1, c_tag}; tw_e <= 1'b1;
                        state <= S_FILLED;
                    end else begin
                        k <= k + 2'd1;
                        m_req <= 1'b1; m_addr <= {c_addr[16:2], k + 2'd1};     // the next word, at once
                    end
                end
            S_FILLED: state <= S_IDLE;                  // c_ready now; the request drops after it
            S_INV: begin
                    tw_a <= inv_i; tw_d <= {(TW+1){1'b0}}; tw_e <= 1'b1;
                    inv_i <= inv_i + 1'b1;
                    if (&inv_i && !inval) state <= S_IDLE;
                end
            default: state <= S_IDLE;
            endcase
        end
    end
endmodule
`default_nettype wire
