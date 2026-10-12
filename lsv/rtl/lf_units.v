// The LSV engine's small floating-point format (LF) and its arithmetic, bit
// for bit as lsv/model/lfloat.py defines it.
//
//   value = m * 2^e,  m a 27-bit signed mantissa, normalised 2^25 <= |m| < 2^26,
//   e a 10-bit signed exponent; zero is m = 0, e = -512.  A word is {m, e} (37 bits).
//
// Every unit is pipelined (one operation per clock) with a fixed latency,
// stated in each header; operands and results carry no valid bit (the
// sequencer knows the latencies).  Rounding is half up everywhere, as in the
// model: floor(x / 2^s + 1/2).
`default_nettype none

// ---------------------------------------------------------------------------
// bit length of an unsigned word (0 for 0): combinational priority encoder
module lf_bitlen #(
    parameter W  = 64,
    parameter NW = 7
) (
    input  wire [W-1:0]  x,
    output wire [NW-1:0] n
);
    function [NW-1:0] bl;
        input [W-1:0] v;
        integer k;
        begin
            bl = {NW{1'b0}};
            for (k = 0; k < W; k = k + 1)
                if (v[k]) bl = k + 1;
        end
    endfunction
    assign n = bl(x);
endmodule

// ---------------------------------------------------------------------------
// norm: (x, e) -> normalised LF.  lfloat.norm: count the leading bits, shift
// to 26 significant bits rounding half up, renormalise a carry out of the
// rounding, saturate an exponent beyond +-255 (a large one to the largest
// value, a small one to zero; ovf is raised for either).
// NLO, NHI: the bit lengths a nonzero |x| can have.  Where the caller knows
// a narrow range (a product, quotient or root of normalised mantissas), the
// shifter is a choice among NHI - NLO + 1 fixed shifts instead of a barrel
// shifter; x outside the range is outside the unit's contract.
// Latency 3.
module lf_norm #(
    parameter XW  = 64,         // width of x (signed)
    parameter EW  = 12,         // width of e (signed)
    parameter NLO = 1,
    parameter NHI = XW
) (
    input  wire                 clk,
    input  wire signed [XW-1:0] x,
    input  wire signed [EW-1:0] e,
    output reg  signed [26:0]   mo,
    output reg  signed [9:0]    eo,
    output reg                  ovf
);
    localparam NW = 8;
    localparam WW = (XW > 28 ? XW : 28) + 1;
    wire [XW-1:0] ax = x[XW-1] ? -x : x;
    reg signed [27:0] m2 = 0;
    reg signed [EW+1:0] e2 = 0;
    reg z2 = 1'b0;
    generate
        if (NLO == 1 && NHI == XW) begin : g_full
            // stage 1: the bit length of |x|
            wire [NW-1:0] n;
            lf_bitlen #(.W(XW), .NW(NW)) u_bl (.x(ax), .n(n));
            reg signed [XW-1:0] x1 = 0;
            reg signed [EW-1:0] e1 = 0;
            reg [NW-1:0] n1 = 0;
            always @(posedge clk) begin
                x1 <= x;
                e1 <= e;
                n1 <= n;
            end
            // stage 2: shift by sh = n - 26 (right with rounding, or left), in a word of at least 29 bits
            wire signed [NW:0] sh = $signed({1'b0, n1}) - 9'sd26;
            wire [NW:0] shr = sh;                         // used when sh > 0
            wire [NW:0] shl = -sh;                        // used when sh <= 0
            wire signed [WW-1:0] xw = {{(WW-XW){x1[XW-1]}}, x1};
            wire signed [WW-1:0] xh = xw + ((sh > 0) ? ($signed({{(WW-1){1'b0}}, 1'b1}) <<< (shr - 1)) :
                                                       $signed({WW{1'b0}}));
            wire signed [WW-1:0] xr = xh >>> shr;
            wire signed [WW-1:0] xl = xw <<< shl;
            always @(posedge clk) begin
                m2 <= (sh > 0) ? xr[27:0] : xl[27:0];
                e2 <= $signed({e1[EW-1], e1}) + sh;
                z2 <= (n1 == 0);
            end
        end else begin : g_narrow
            // stage 1: which of the bit lengths NLO .. NHI, and zero
            function [NW-1:0] bln;
                input [XW-1:0] v;
                integer k;
                begin
                    bln = NLO;
                    for (k = NLO; k <= NHI; k = k + 1)
                        if (v[k-1]) bln = k;
                end
            endfunction
            reg signed [XW-1:0] x1 = 0;
            reg signed [EW-1:0] e1 = 0;
            reg [NW-1:0] n1 = NLO;
            reg z1 = 1'b0;
            always @(posedge clk) begin
                x1 <= x;
                e1 <= e;
                n1 <= bln(ax);
                z1 <= (x == 0);
            end
            // stage 2: the fixed shift of each bit length
            wire signed [WW-1:0] xw = {{(WW-XW){x1[XW-1]}}, x1};
            wire signed [28*(NHI-NLO+1)-1:0] cand;
            genvar k;
            for (k = NLO; k <= NHI; k = k + 1) begin : c
                localparam SH = k - 26;
                wire signed [WW-1:0] v;
                if (SH > 0) begin : r
                    assign v = (xw + ($signed({{(WW-1){1'b0}}, 1'b1}) <<< (SH - 1))) >>> SH;
                end else begin : l
                    assign v = xw <<< (-SH);
                end
                assign cand[28*(k-NLO) +: 28] = v[27:0];
            end
            wire signed [NW:0] sh = $signed({1'b0, n1}) - 9'sd26;
            always @(posedge clk) begin
                m2 <= cand[28*(n1-NLO) +: 28];
                e2 <= $signed({e1[EW-1], e1}) + sh;
                z2 <= z1;
            end
        end
    endgenerate
    // stage 3: a carry out of the rounding, the exponent's range
    wire carry = (m2 >= 28'sd67108864) || (m2 <= -28'sd67108864);     // |m| >= 2^26
    wire signed [27:0] m3 = carry ? (m2 >>> 1) : m2;
    wire signed [EW+1:0] e3 = e2 + carry;
    always @(posedge clk) begin
        ovf <= 1'b0;
        if (z2 || e3 < -255) begin
            mo  <= 27'sd0;
            eo  <= 10'h200;
            ovf <= ~z2;
        end else if (e3 > 255) begin
            mo  <= m3[27] ? -27'sd67108863 : 27'sd67108863;
            eo  <= 10'sd255;
            ovf <= 1'b1;
        end else begin
            mo  <= m3[26:0];
            eo  <= e3[9:0];
        end
    end
endmodule

// ---------------------------------------------------------------------------
// mul: exact 52-bit mantissa product, then norm.  Latency 3 + 3 = 6.
module lf_mul (
    input  wire               clk,
    input  wire signed [26:0] am,
    input  wire signed [9:0]  ae,
    input  wire signed [26:0] bm,
    input  wire signed [9:0]  be,
    output wire signed [26:0] mo,
    output wire signed [9:0]  eo,
    output wire               ovf
);
    wire signed [53:0] p;
    mul_pipe #(.AW(27), .BW(27)) u_m (.clk(clk), .a(am), .b(bm), .p(p));
    reg signed [11:0] e1 = 0, e2 = 0, e3 = 0;
    always @(posedge clk) begin
        e1 <= $signed({{2{ae[9]}}, ae}) + $signed({{2{be[9]}}, be});
        e2 <= e1;
        e3 <= e2;
    end
    // normalised operands: |p| in [2^50, 2^52), a bit length of 51 or 52
    lf_norm #(.XW(54), .EW(12), .NLO(51), .NHI(52)) u_n (.clk(clk), .x(p), .e(e3), .mo(mo), .eo(eo), .ovf(ovf));
endmodule

// ---------------------------------------------------------------------------
// add: both operands aligned to the larger exponent with G = 4 guard bits
// (arithmetic shift right; an operand more than 31 positions below adds
// nothing), added, normalised.  Latency 2 + 3 = 5.
module lf_add (
    input  wire               clk,
    input  wire signed [26:0] am,
    input  wire signed [9:0]  ae,
    input  wire signed [26:0] bm,
    input  wire signed [9:0]  be,
    output wire signed [26:0] mo,
    output wire signed [9:0]  eo,
    output wire               ovf
);
    // stage 1: the alignment
    wire signed [9:0]  E  = (ae > be) ? ae : be;
    wire [10:0] sa = $signed({E[9], E}) - $signed({ae[9], ae});
    wire [10:0] sb = $signed({E[9], E}) - $signed({be[9], be});
    wire signed [30:0] am4 = {am, 4'b0000};
    wire signed [30:0] bm4 = {bm, 4'b0000};
    wire signed [30:0] va = (sa > 11'd31) ? 31'sd0 : (am4 >>> sa[4:0]);
    wire signed [30:0] vb = (sb > 11'd31) ? 31'sd0 : (bm4 >>> sb[4:0]);
    reg signed [30:0] va1 = 0, vb1 = 0;
    reg signed [9:0]  E1 = 0;
    always @(posedge clk) begin
        va1 <= va;
        vb1 <= vb;
        E1  <= E;
    end
    // stage 2: the sum
    reg signed [31:0] s2 = 0;
    reg signed [11:0] E2 = 0;
    always @(posedge clk) begin
        s2 <= $signed({va1[30], va1}) + $signed({vb1[30], vb1});
        E2 <= $signed({{2{E1[9]}}, E1}) - 12'sd4;
    end
    lf_norm #(.XW(32), .EW(12)) u_n (.clk(clk), .x(s2), .e(E2), .mo(mo), .eo(eo), .ovf(ovf));
endmodule

// ---------------------------------------------------------------------------
// div: q = floor(|a| 2^27 / |b|) by restoring division, K quotient bits per
// clock, signed, then norm with exponent ea - eb - 27.  b = 0 gives the
// largest value of a's sign (exponent 255) and raises dz.
// Latency 1 + 28/K + 1 + 3 (K divides 28).
module lf_div #(
    parameter K = 4
) (
    input  wire               clk,
    input  wire signed [26:0] am,
    input  wire signed [9:0]  ae,
    input  wire signed [26:0] bm,
    input  wire signed [9:0]  be,
    output wire signed [26:0] mo,
    output wire signed [9:0]  eo,
    output reg                dz
);
    localparam NS = 28 / K;
    // one step of K quotient bits: remainder r (< |b| < 2^26, held in 27 bits), the numerator bits still to come
    // (28 of them, most significant first), quotient bits so far
    function [27+28+28-1:0] step;
        input [26:0] r;
        input [27:0] n;
        input [27:0] q;
        input [25:0] d;
        integer t;
        reg [26:0] rr;
        reg [27:0] nn, qq;
        begin
            rr = r; nn = n; qq = q;
            for (t = 0; t < K; t = t + 1) begin
                rr = {rr[25:0], nn[27]};
                nn = {nn[26:0], 1'b0};
                if (rr >= {1'b0, d}) begin
                    rr = rr - {1'b0, d};
                    qq = {qq[26:0], 1'b1};
                end else
                    qq = {qq[26:0], 1'b0};
            end
            step = {rr, nn, qq};
        end
    endfunction
    // input register.  The numerator |a| 2^27 has 53 bits; its top 25 (|a| >> 1) are below |b| (|a| < 2^26 <=
    // 2 |b|), so they produce no quotient bit: they start as the remainder, and 28 bits remain.
    wire [26:0] aa = am[26] ? -am : am;
    wire [26:0] ab = bm[26] ? -bm : bm;
    reg [26:0] r0 = 0;
    reg [27:0] n0 = 0;
    reg [25:0] d0 = 0;
    reg        ng0 = 1'b0, zb0 = 1'b0;
    reg signed [11:0] e0 = 0;
    always @(posedge clk) begin
        r0  <= {2'b00, aa[25:1]};
        n0  <= {aa[0], 27'd0};
        d0  <= ab[25:0];
        ng0 <= am[26] ^ bm[26];
        zb0 <= (bm == 27'sd0);
        e0  <= $signed({{2{ae[9]}}, ae}) - $signed({{2{be[9]}}, be}) - 12'sd27;
    end
    genvar g;
    generate
        for (g = 0; g < NS; g = g + 1) begin : st
            wire [26:0] ri;
            wire [27:0] ni, qi;
            wire [25:0] di;
            wire ngi, zbi;
            wire signed [11:0] ei;
            reg [26:0] ro = 0;
            reg [27:0] no = 0, qo = 0;
            reg [25:0] dout = 0;
            reg ngo = 1'b0, zbo = 1'b0;
            reg signed [11:0] eo_ = 0;
            if (g == 0) begin : first
                assign ri = r0; assign ni = n0; assign qi = 28'd0; assign di = d0;
                assign ngi = ng0; assign zbi = zb0; assign ei = e0;
            end else begin : later
                assign ri = st[g-1].ro; assign ni = st[g-1].no; assign qi = st[g-1].qo; assign di = st[g-1].dout;
                assign ngi = st[g-1].ngo; assign zbi = st[g-1].zbo; assign ei = st[g-1].eo_;
            end
            wire [27+28+28-1:0] nx = step(ri, ni, qi, di);
            always @(posedge clk) begin
                {ro, no, qo} <= nx;
                dout <= di;
                ngo  <= ngi;
                zbo  <= zbi;
                eo_  <= ei;
            end
        end
    endgenerate
    // sign; b = 0 replaces the quotient later
    wire [27:0] qf = st[NS-1].qo;
    reg  signed [28:0] qn = 0;
    reg  signed [11:0] en = 0;
    reg  zbn = 1'b0, ngn = 1'b0;
    always @(posedge clk) begin
        qn  <= st[NS-1].zbo ? 29'sd0 : (st[NS-1].ngo ? -$signed({1'b0, qf}) : $signed({1'b0, qf}));
        en  <= st[NS-1].eo_;
        zbn <= st[NS-1].zbo;
        ngn <= st[NS-1].ngo;
    end
    wire signed [26:0] mn;
    wire signed [9:0]  en2;
    wire               ovn;
    // normalised operands: the quotient is in (2^26, 2^28), a bit length of 27 or 28
    lf_norm #(.XW(29), .EW(12), .NLO(27), .NHI(28)) u_n (.clk(clk), .x(qn), .e(en), .mo(mn), .eo(en2), .ovf(ovn));
    reg [2:0] zbd = 3'b000, ngd = 3'b000;
    always @(posedge clk) begin
        zbd <= {zbd[1:0], zbn};
        ngd <= {ngd[1:0], ngn};
        dz  <= zbd[1];
    end
    assign mo = zbd[2] ? (ngd[2] ? -27'sd67108863 : 27'sd67108863) : mn;
    assign eo = zbd[2] ? 10'sd255 : en2;
endmodule

// ---------------------------------------------------------------------------
// sqrt: of a >= 0 (a negative mantissa counts as zero and raises neg): the
// exponent made even, r = floor(sqrt(m << 26)) by restoring square root, K
// result bits per clock (27 of them), then norm with exponent (e - 26)/2.
// Latency 1 + 27/K + 1 + 3 (K divides 27).
module lf_sqrt #(
    parameter K = 3
) (
    input  wire               clk,
    input  wire signed [26:0] am,
    input  wire signed [9:0]  ae,
    output wire signed [26:0] mo,
    output wire signed [9:0]  eo,
    output reg                neg
);
    localparam NS = 27 / K;
    // one step of K result bits: remainder r (at most 2 q, shifted two bits: 31 bits), the input bits still to
    // come (54, two per result bit, most significant first), the root so far
    function [31+54+27-1:0] step;
        input [30:0] r;
        input [53:0] x;
        input [26:0] q;
        integer t;
        reg [30:0] rr, tr;
        reg [53:0] xx;
        reg [26:0] qq;
        begin
            rr = r; xx = x; qq = q;
            for (t = 0; t < K; t = t + 1) begin
                rr = {rr[28:0], xx[53:52]};
                xx = {xx[51:0], 2'b00};
                tr = {2'b00, qq, 2'b01};
                if (rr >= tr) begin
                    rr = rr - tr;
                    qq = {qq[25:0], 1'b1};
                end else
                    qq = {qq[25:0], 1'b0};
            end
            step = {rr, xx, qq};
        end
    endfunction
    // input: x = m2 << 26, m2 = m (even exponent) or 2m (odd), as 54 bits
    wire odd = ae[0];
    wire [26:0] mpos = am[26] ? 27'd0 : am;
    reg [53:0] x0 = 0;
    reg signed [11:0] e0 = 0;
    reg ng0 = 1'b0;
    always @(posedge clk) begin
        x0  <= odd ? {mpos, 27'd0} : {1'b0, mpos, 26'd0};
        e0  <= odd ? ($signed({{2{ae[9]}}, ae}) - 12'sd27) >>> 1 : ($signed({{2{ae[9]}}, ae}) - 12'sd26) >>> 1;
        ng0 <= am[26];
    end
    genvar g;
    generate
        for (g = 0; g < NS; g = g + 1) begin : st
            wire [30:0] ri;
            wire [53:0] xi;
            wire [26:0] qi;
            wire signed [11:0] ei;
            wire ngi;
            reg [30:0] ro = 0;
            reg [53:0] xo = 0;
            reg [26:0] qo = 0;
            reg signed [11:0] eo_ = 0;
            reg ngo = 1'b0;
            if (g == 0) begin : first
                assign ri = 31'd0; assign xi = x0; assign qi = 27'd0; assign ei = e0; assign ngi = ng0;
            end else begin : later
                assign ri = st[g-1].ro; assign xi = st[g-1].xo; assign qi = st[g-1].qo; assign ei = st[g-1].eo_;
                assign ngi = st[g-1].ngo;
            end
            wire [31+54+27-1:0] nx = step(ri, xi, qi);
            always @(posedge clk) begin
                {ro, xo, qo} <= nx;
                eo_ <= ei;
                ngo <= ngi;
            end
        end
    endgenerate
    reg signed [27:0] rq = 0;
    reg signed [11:0] eq = 0;
    reg ngq = 1'b0;
    always @(posedge clk) begin
        rq  <= {1'b0, st[NS-1].qo};
        eq  <= st[NS-1].eo_;
        ngq <= st[NS-1].ngo;
    end
    wire ovn;
    reg [2:0] ngd = 3'b000;
    always @(posedge clk) begin
        ngd <= {ngd[1:0], ngq};
        neg <= ngd[1];
    end
    // a normalised operand: the root is in [2^25.5, 2^26.5), a bit length of 26 or 27
    lf_norm #(.XW(28), .EW(12), .NLO(26), .NHI(27)) u_n (.clk(clk), .x(rq), .e(eq), .mo(mo), .eo(eo), .ovf(ovn));
endmodule

// ---------------------------------------------------------------------------
// to_fix: round(value * 2^F) saturated to a signed W-bit word (lfloat.to_fix).
// F is an input (so the block exponent can enter it).  Latency 2.
module lf_to_fix #(
    parameter W = 28
) (
    input  wire               clk,
    input  wire signed [26:0] am,
    input  wire signed [9:0]  ae,
    input  wire signed [9:0]  F,
    output reg  signed [W-1:0] y,
    output reg                sat
);
    // s = e + F: s >= 0 -> m << s (s > 36 with m != 0 saturates); s < 0 -> round half up of m >> -s
    wire signed [11:0] s = $signed({{2{ae[9]}}, ae}) + $signed({{2{F[9]}}, F});
    reg signed [63:0] v1 = 0;
    reg big1 = 1'b0;
    wire [11:0] rs = -s;
    wire signed [63:0] m64 = {{37{am[26]}}, am};
    wire signed [64:0] mh = {m64[63], m64} + ((s < 0 && rs <= 12'd62) ? ({{64{1'b0}}, 1'b1} << (rs - 1)) : 65'sd0);
    always @(posedge clk) begin
        if (s >= 0) begin
            v1   <= (s > 36) ? 64'sd0 : (m64 <<< s[5:0]);
            big1 <= (s > 36) && (am != 27'sd0);
        end else begin
            v1   <= (rs > 12'd62) ? 64'sd0 : (mh >>> rs[5:0]);
            big1 <= 1'b0;
        end
        if (s >= 0 && s > 36 && am != 27'sd0) v1 <= am[26] ? -64'sd1 : 64'sd1;
    end
    localparam signed [63:0] HI = (64'sd1 <<< (W - 1)) - 64'sd1;
    localparam signed [63:0] LO = -(64'sd1 <<< (W - 1));
    always @(posedge clk) begin
        if (big1) begin
            y   <= v1[63] ? LO[W-1:0] : HI[W-1:0];
            sat <= 1'b1;
        end else if (v1 > HI) begin
            y   <= HI[W-1:0];
            sat <= 1'b1;
        end else if (v1 < LO) begin
            y   <= LO[W-1:0];
            sat <= 1'b1;
        end else begin
            y   <= v1[W-1:0];
            sat <= 1'b0;
        end
    end
endmodule

// ---------------------------------------------------------------------------
// prod: an LF coefficient times a fixed-point datum d (DW bits): the exact
// product rounded half up by s = sb - e positions (sb = dF - oF, an input),
// i.e. value(c) * value(d) in units of 2^-oF; a left shift (s < 0) keeps
// every bit or saturates.  Saturated to 63 bits.  (lfloat.prod)
// Latency 3 (the product) + 2.
module lf_prod #(
    parameter DW = 42
) (
    input  wire                 clk,
    input  wire signed [26:0]   cm,
    input  wire signed [9:0]    ce,
    input  wire signed [DW-1:0] d,
    input  wire signed [9:0]    sb,
    output reg  signed [62:0]   y,
    output reg                  sat
);
    localparam PW = 27 + DW;
    wire signed [PW-1:0] p;
    mul_pipe #(.AW(27), .BW(DW)) u_m (.clk(clk), .a(cm), .b(d), .p(p));
    reg signed [11:0] s1 = 0, s2 = 0, s3 = 0;
    always @(posedge clk) begin
        s1 <= $signed({{2{sb[9]}}, sb}) - $signed({{2{ce[9]}}, ce});
        s2 <= s1;
        s3 <= s2;
    end
    // stage 4: shift.  Right (s > 0): floor((p + 2^(s-1)) / 2^s) = (floor(p / 2^(s-1)) + 1) >> 1, zero for s
    // beyond the product's width; none (s = 0); left (s < 0): p << -s, which saturates exactly when
    // bitlen(|p|) - s >= 63, and otherwise fits the 63-bit window.
    // (Every operand of a selection is signed: one unsigned operand would make the right shift a logical one.)
    localparam VW = (PW > 63 ? PW : 63) + 1;      // stage 4's word: the product, or a 63-bit result, and a sign
    wire [11:0] rs = s3;
    wire [11:0] ls = -s3;
    wire [11:0] rs1 = rs - 12'd1;
    wire signed [PW-1:0] pr1 = p >>> rs1[6:0];    // floor(p / 2^(s-1)), s - 1 < PW
    wire signed [PW:0]   pr2 = $signed({pr1[PW-1], pr1}) + $signed({{PW{1'b0}}, 1'b1});
    wire signed [PW-1:0] vr = pr2[PW:1];
    wire [PW-1:0] ap = p[PW-1] ? -p : p;
    wire [7:0] nb;
    lf_bitlen #(.W(PW), .NW(8)) u_nb (.x(ap), .n(nb));
    wire lsat = (p != 0) && ({4'd0, nb} + ls >= 12'd63);
    wire signed [VW-1:0] pv = {{(VW-PW){p[PW-1]}}, p};
    wire signed [62:0] vl = pv[62:0] <<< ls[5:0]; // ls <= 62 whenever the left shift does not saturate
    reg signed [VW-1:0] v4 = 0;
    reg ls4 = 1'b0, ln4 = 1'b0;
    always @(posedge clk) begin
        ls4 <= 1'b0;
        ln4 <= p[PW-1];
        if (s3 > 0)
            v4 <= (rs > PW) ? {VW{1'b0}} : {{(VW-PW){vr[PW-1]}}, vr};
        else if (s3 == 0)
            v4 <= {{(VW-PW){p[PW-1]}}, p};
        else begin
            v4  <= {{(VW-63){vl[62]}}, vl};
            ls4 <= lsat;
        end
    end
    // stage 5: saturate to 63 bits (the model's ow = 63: [-2^62, 2^62 - 1]; a value at either end counts)
    localparam signed [VW-1:0] HI = (({{(VW-1){1'b0}}, 1'b1}) <<< 62) - 1;
    localparam signed [VW-1:0] LO = -(({{(VW-1){1'b0}}, 1'b1}) <<< 62);
    always @(posedge clk) begin
        if (ls4) begin
            y   <= ln4 ? LO[62:0] : HI[62:0];
            sat <= 1'b1;
        end else if (v4 >= HI) begin
            y   <= HI[62:0];
            sat <= 1'b1;
        end else if (v4 <= LO) begin
            y   <= LO[62:0];
            sat <= 1'b1;
        end else begin
            y   <= v4[62:0];
            sat <= 1'b0;
        end
    end
endmodule

// ---------------------------------------------------------------------------
// a < b for LF values (combinational)
module lf_lt (
    input  wire signed [26:0] am,
    input  wire signed [9:0]  ae,
    input  wire signed [26:0] bm,
    input  wire signed [9:0]  be,
    output wire               lt
);
    wire an = am[26], bn = bm[26];
    wire az = (am == 27'sd0), bz = (bm == 27'sd0);
    // magnitude order of nonzero normalised values: exponent first, then mantissa
    wire [26:0] aa = an ? -am : am;
    wire [26:0] ab = bn ? -bm : bm;
    wire mag_lt = (ae < be) || (ae == be && aa < ab);
    wire mag_gt = (ae > be) || (ae == be && aa > ab);
    assign lt = az ? (bz ? 1'b0 : ~bn) :
                bz ? an :
                (an != bn) ? an :
                an ? mag_gt : mag_lt;
endmodule
`default_nettype wire
