// On-chip sampler: after a schedule segment has been marched, evaluate the
// field at every quote that expires there, so the host reads back one word
// per quote instead of the grid.
//
// Each quote is a 4x4 Lagrange interpolation
//
//     r = sum_a wx[a] * round( sum_b wv[b] * U[i0+a][j0+b] )
//
// done for two v-weight sets (the host uses v0 and v0 + dv).  wx and i0 come
// from the quote table, wv and j0 are per-solve registers.  One 27x36
// multiplier, about 75 clocks per quote.  Bit-exact reference:
// model/engine_model.py: sample().
//
// Quotes are stored sorted by segment; the sampler keeps a pointer and
// consumes the entries tagged with the segment it is started for.
`include "pde_defs.vh"
`default_nettype none
module pde_sampler #(
    parameter WW   = 27,          // weight width
    parameter WF   = 25,          // weight fraction bits
    parameter RW   = 32,          // result word
    parameter RF   = 31,
    parameter LNQ  = 8,           // log2(quote table depth)
    parameter SEGW = 4
) (
    input  wire                        clk,
    input  wire                        rst,
    input  wire                        clear,      // rewind the quote pointer (start of a solve)
    input  wire                        start,
    input  wire [SEGW-1:0]             seg,
    output wire                        busy,
    output reg                         done,
    // per-solve configuration
    input  wire [LNQ:0]                nquote,
    input  wire [`PDE_LNV-1:0]         j0,
    input  wire [8*WW-1:0]             wv,         // {set1[3..0], set0[3..0]}, entry k of set s at [(4*s+k)*WW +: WW]
    // quote table {seg, i0, wx3, wx2, wx1, wx0}
    output wire [LNQ-1:0]              q_raddr,
    input  wire [SEGW+`PDE_LNX+4*WW-1:0] q_rdata,
    // field array A
    output wire [`PDE_AW-1:0]          a_raddr,
    input  wire signed [`PDE_DW-1:0]   a_rdata,
    // results: address {quote, set}
    output reg                         r_we,
    output reg  [LNQ:0]                r_waddr,
    output reg  [RW-1:0]               r_wdata
);
    localparam LNX = `PDE_LNX;
    localparam LNV = `PDE_LNV;
    localparam DW  = `PDE_DW;
    localparam DF  = `PDE_DF;
    localparam PW  = WW + DW;
    localparam ACW = PW + 2;

    localparam [3:0] S_IDLE = 4'd0, S_Q0 = 4'd1, S_Q1 = 4'd2, S_RD = 4'd3, S_M0 = 4'd4, S_M1 = 4'd5,
                     S_W0 = 4'd6, S_W1 = 4'd7, S_W2 = 4'd8, S_X0 = 4'd9, S_X1 = 4'd10,
                     S_F0 = 4'd11, S_F1 = 4'd12, S_F2 = 4'd13, S_R0 = 4'd14, S_R1 = 4'd15;
    reg [3:0]        state;
    reg [LNQ:0]      qptr;
    reg [SEGW-1:0]   seg_r;
    reg [1:0]        a, b;
    reg [LNX-1:0]    i0;
    reg [4*WW-1:0]   wx;
    reg signed [DW-1:0]  u_r, t1_r;
    reg signed [ACW-1:0] accv0, accv1, acc0, acc1;

    assign busy    = (state != S_IDLE);
    assign q_raddr = qptr[LNQ-1:0];

    wire [SEGW-1:0] q_seg = q_rdata[SEGW+LNX+4*WW-1:LNX+4*WW];
    wire [LNX-1:0]  q_i0  = q_rdata[LNX+4*WW-1:4*WW];

    wire [LNX-1:0] ia = i0 + {{(LNX-2){1'b0}}, a};
    wire [LNV-1:0] jb = j0 + {{(LNV-2){1'b0}}, b};
    assign a_raddr = {ia, jb};

    wire signed [WW-1:0] wv0_b = wv[b*WW +: WW];
    wire signed [WW-1:0] wv1_b = wv[(4+b)*WW +: WW];
    wire signed [WW-1:0] wx_a  = wx[a*WW +: WW];

    // inner sums rounded to the data format
    wire signed [DW-1:0] t0_w, t1_w, r0_w, r1_w;
    rnd_sat #(.IW(ACW), .SH(WF), .OW(DW)) u_t0 (.x(accv0), .y(t0_w), .ovf());
    rnd_sat #(.IW(ACW), .SH(WF), .OW(DW)) u_t1 (.x(accv1), .y(t1_w), .ovf());
    rnd_sat #(.IW(ACW), .SH(WF), .OW(DW)) u_r0 (.x(acc0),  .y(r0_w), .ovf());
    rnd_sat #(.IW(ACW), .SH(WF), .OW(DW)) u_r1 (.x(acc1),  .y(r1_w), .ovf());
    wire signed [RW-1:0] o0_w, o1_w;
    rnd_sat #(.IW(DW), .SH(DF-RF), .OW(RW)) u_o0 (.x(r0_w), .y(o0_w), .ovf());
    rnd_sat #(.IW(DW), .SH(DF-RF), .OW(RW)) u_o1 (.x(r1_w), .y(o1_w), .ovf());

    // one multiplier; a 3-deep tag pipeline says which accumulator gets the product
    reg  signed [WW-1:0] m_a;
    reg  signed [DW-1:0] m_b;
    reg  [2:0]           tag;
    wire signed [PW-1:0] m_p;
    wire [2:0]           tag_q;
    mul_pipe #(.AW(WW), .BW(DW)) u_m (.clk(clk), .a(m_a), .b(m_b), .p(m_p));
    delay_line #(.W(3), .N(3)) u_tg (.clk(clk), .d(tag), .q(tag_q));

    always @(*) begin
        m_a = {WW{1'b0}};
        m_b = {DW{1'b0}};
        tag = 3'd0;
        case (state)
            S_M0: begin m_a = wv0_b; m_b = a_rdata; tag = 3'd1; end
            S_M1: begin m_a = wv1_b; m_b = u_r;     tag = 3'd2; end
            S_X0: begin m_a = wx_a;  m_b = t0_w;    tag = 3'd3; end
            S_X1: begin m_a = wx_a;  m_b = t1_r;    tag = 3'd4; end
            default: ;
        endcase
    end

    initial begin
        state = S_IDLE; qptr = 0; seg_r = 0; a = 0; b = 0; i0 = 0; wx = 0; u_r = 0; t1_r = 0;
        accv0 = 0; accv1 = 0; acc0 = 0; acc1 = 0; done = 1'b0; r_we = 1'b0; r_waddr = 0; r_wdata = 0;
    end

    always @(posedge clk) begin
        done <= 1'b0;
        r_we <= 1'b0;

        // accumulate returning products
        case (tag_q)
            3'd1: accv0 <= accv0 + m_p;
            3'd2: accv1 <= accv1 + m_p;
            3'd3: acc0  <= acc0  + m_p;
            3'd4: acc1  <= acc1  + m_p;
            default: ;
        endcase

        if (rst) begin
            state <= S_IDLE;
            qptr  <= {(LNQ+1){1'b0}};
        end else begin
            if (clear) qptr <= {(LNQ+1){1'b0}};
            case (state)
                S_IDLE: if (start) begin
                    seg_r <= seg;
                    state <= S_Q0;
                end
                S_Q0: state <= S_Q1;                       // quote table read latency
                S_Q1: begin
                    if (qptr == nquote || q_seg != seg_r) begin
                        state <= S_IDLE;
                        done  <= 1'b1;
                    end else begin
                        i0    <= q_i0;
                        wx    <= q_rdata[4*WW-1:0];
                        a     <= 2'd0;
                        b     <= 2'd0;
                        accv0 <= {ACW{1'b0}};
                        accv1 <= {ACW{1'b0}};
                        acc0  <= {ACW{1'b0}};
                        acc1  <= {ACW{1'b0}};
                        state <= S_RD;
                    end
                end
                S_RD: state <= S_M0;                       // field read latency
                S_M0: begin
                    u_r   <= a_rdata;
                    state <= S_M1;
                end
                S_M1: begin
                    b     <= b + 2'd1;
                    state <= (b == 2'd3) ? S_W0 : S_RD;
                end
                S_W0: state <= S_W1;                       // let the last two products land
                S_W1: state <= S_W2;
                S_W2: state <= S_X0;
                S_X0: begin
                    t1_r  <= t1_w;
                    state <= S_X1;
                end
                S_X1: begin
                    accv0 <= {ACW{1'b0}};
                    accv1 <= {ACW{1'b0}};
                    a     <= a + 2'd1;
                    state <= (a == 2'd3) ? S_F0 : S_RD;
                end
                S_F0: state <= S_F1;
                S_F1: state <= S_F2;
                S_F2: state <= S_R0;
                S_R0: begin
                    r_we    <= 1'b1;
                    r_waddr <= {qptr[LNQ-1:0], 1'b0};
                    r_wdata <= o0_w;
                    state   <= S_R1;
                end
                S_R1: begin
                    r_we    <= 1'b1;
                    r_waddr <= {qptr[LNQ-1:0], 1'b1};
                    r_wdata <= o1_w;
                    qptr    <= qptr + 1'b1;
                    state   <= S_Q0;
                end
                default: state <= S_IDLE;
            endcase
        end
    end
endmodule
`default_nettype wire
