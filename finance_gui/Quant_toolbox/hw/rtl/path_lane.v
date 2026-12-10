`timescale 1ns / 1ps
// One Monte Carlo lane: simulates whole price paths, one time step per clock.
//
// Same model as montecarlo.py / simulate_paths() in option_gui.py, written
// relative to the starting point so the numbers stay small:
//     x  = log(S_t / S0)                      starts at 0
//     dh = h_t - h_bar                        starts at 0 (h0 = h_bar)
//   every step:
//     x  <- x + mu + sigma * exp(dh) * z1     (sigma = exp(h_bar))
//     dh <- p * dh + nu * z2
//   at the end:  payoff = max(S0 * exp(x) - K, 0)
//
// The step is a 5-stage pipeline (B..F) arranged as a ring. 5 paths are in
// flight at once, each one stage apart, so the lane finishes one path-step
// every clock. When a path reaches n steps it leaves the ring for the payoff
// stage and its slot is refilled with a fresh path.
//
// Formats: x, dh, mu, sigma, p, nu, z are signed Q8.24; S0, K, payoff Q16.16.
module path_lane #(
    parameter TRACE = 0                    // 1: emit per-step samples for plotting
) (
    input                    clk,
    input                    start,        // 1-cycle pulse: clear counters and the ring
    input                    running,      // issue new paths while high
    input             [32:0] quota,        // number of paths this lane must simulate
    input             [15:0] n_steps,
    input  signed     [31:0] mu, sigma, p, nu,
    input  signed     [31:0] S0, K,
    input             [15:0] trace_paths,  // trace paths with id < trace_paths

    input                    rng_load,     // RNG load chain
    input             [31:0] rng_in,
    output            [31:0] rng_out,

    output reg               payoff_valid = 0,
    output reg        [31:0] payoff = 0,

    output reg               trace_valid = 0,
    output reg        [15:0] trace_id = 0,
    output reg        [15:0] trace_step = 0,
    output reg signed [31:0] trace_x = 0
);
    // ---------------- Random normals: z1 for the price, z2 for the volatility
    wire signed [31:0] z1, z2;
    wire        [31:0] rng_mid;
    normal_par n1 (.clk(clk), .load(rng_load), .load_in(rng_in),  .load_out(rng_mid), .z(z1));
    normal_par n2 (.clk(clk), .load(rng_load), .load_in(rng_mid), .load_out(rng_out), .z(z2));

    // ---------------- Ring registers (stages B..F)
    reg               vB = 0, vC = 0, vD = 0, vE = 0, vF = 0;
    reg        [31:0] idB, idC, idD, idE, idF;
    reg        [15:0] stB, stC, stD, stE, stF;
    reg signed [31:0] xB, xC, xD, xE, xF;
    reg signed [31:0] dhnC, dhnD, dhnE, dhF;

    // ---------------- Stage A: head of the ring (combinational)
    reg  [32:0] issued = 0;
    wire        done_F = vF && (stF == n_steps);
    wire        free   = !vF || done_F;
    wire        issue  = free && running && (issued < quota);

    reg               vA;
    reg        [31:0] idA;
    reg        [15:0] stA;
    reg signed [31:0] xA, dhA;
    always @* begin
        if (!free) begin
            vA = 1'b1; idA = idF;           stA = stF; xA = xF; dhA = dhF;
        end else if (issue) begin
            vA = 1'b1; idA = issued[31:0];  stA = 0;   xA = 0;  dhA = 0;
        end else begin
            vA = 1'b0; idA = 0;             stA = 0;   xA = 0;  dhA = 0;
        end
    end

    always @(posedge clk) begin
        if (start)      issued <= 0;
        else if (issue) issued <= issued + 1;
    end

    // ---------------- A -> B: p*dh, nu*z2, and exp(dh) (2-cycle lookup)
    wire signed [31:0] pdB, nzB, expC;
    fx_mul #(24) mul_pd (.clk(clk), .a(p),  .b(dhA), .result(pdB));
    fx_mul #(24) mul_nz (.clk(clk), .a(nu), .b(z2),  .result(nzB));

    wire signed [31:0] dhA_q16 = (dhA + 32'sd128) >>> 8;      // Q8.24 -> Q16.16
    fx_exp exp_vol (.clk(clk), .x(dhA_q16), .result(expC));   // ready at stage C

    // ---------------- C -> D: vol = sigma * exp(dh)
    wire signed [31:0] volD;
    fx_mul #(16) mul_vol (.clk(clk), .a(sigma), .b(expC), .result(volD));

    // ---------------- D -> E: vol * z1
    wire signed [31:0] vzE;
    fx_mul #(24) mul_vz (.clk(clk), .a(volD), .b(z1), .result(vzE));

    always @(posedge clk) begin
        // valid bits are cleared on start so an aborted run can't leak into the next
        vB <= vA & ~start;
        vC <= vB & ~start;
        vD <= vC & ~start;
        vE <= vD & ~start;
        vF <= vE & ~start;

        idB <= idA; idC <= idB; idD <= idC; idE <= idD; idF <= idE;
        stB <= stA; stC <= stB; stD <= stC; stE <= stD; stF <= stE + 16'd1;
        xB  <= xA;  xC  <= xB;  xD  <= xC;  xE  <= xD;
        xF  <= xE + mu + vzE;                 // E -> F: price step

        dhnC <= pdB + nzB;                    // B -> C: volatility step
        dhnD <= dhnC; dhnE <= dhnD; dhF <= dhnE;
    end

    // ---------------- Payoff: exp(x) (2) -> S0 * exp(x) (1) -> max(S - K, 0) (1)
    wire signed [31:0] xF_q16 = (xF + 32'sd128) >>> 8;
    wire signed [31:0] growth, s_T;
    fx_exp exp_final (.clk(clk), .x(xF_q16), .result(growth));
    fx_mul #(16) mul_st (.clk(clk), .a(S0), .b(growth), .result(s_T));

    reg [2:0] pv = 0;                         // valid alongside exp(2) + mult(1)
    always @(posedge clk) begin
        pv           <= start ? 3'b0 : {pv[1:0], done_F};
        payoff_valid <= pv[2] & ~start;
        payoff       <= (s_T > K) ? (s_T - K) : 32'd0;
    end

    // ---------------- Trace: log-price after every step of the first few paths
    always @(posedge clk) begin
        trace_valid <= (TRACE != 0) && vF && !start && (idF < {16'b0, trace_paths});
        trace_id    <= idF[15:0];
        trace_step  <= stF;
        trace_x     <= xF;
    end
endmodule
