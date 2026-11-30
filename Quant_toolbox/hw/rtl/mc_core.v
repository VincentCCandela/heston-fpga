`timescale 1ns / 1ps
// Monte Carlo core: RNG seeding, NUM_LANES path lanes, payoff accumulation,
// run control, cycle counter and the path trace stream for the ILA.
// Kept free of Xilinx primitives/IP so it can be simulated (see sim/tb_mc_core.v).
//
// Run protocol (driven from the laptop through the VIO):
//   1. wait for status.ready
//   2. set the parameters, raise run      -> core starts, status.busy = 1
//   3. wait for status.done               -> read payoff_sum, path_count, cycles
//   4. lower run                          -> back to idle, ready for the next run
module mc_core #(
    parameter NUM_LANES   = 4,        // power of 2
    parameter TRACE_DEPTH = 16384     // ILA depth: pad the trace up to this many samples
) (
    input                    clk,

    // true random bits (ring oscillator TRNG)
    input                    raw_bit,
    input                    raw_valid,

    // parameters
    input                    run,
    input  signed     [31:0] S0, K,            // Q16.16
    input  signed     [31:0] mu, sigma, p, nu, // Q8.24
    input             [15:0] n_steps,
    input             [31:0] num_paths,
    input             [15:0] trace_paths,

    // results
    output reg signed [63:0] payoff_sum = 0,   // Q16.16, undiscounted
    output reg        [31:0] path_count = 0,
    output reg        [63:0] cycles = 0,       // clocks from start to done
    output reg        [63:0] ticks = 0,        // free-running, for clock calibration
    output            [2:0]  status,           // {done, busy, ready}
    output reg        [31:0] seed = 0,

    // trace stream (to the ILA)
    output                   trace_valid,
    output            [15:0] trace_id,
    output            [15:0] trace_step,
    output signed     [31:0] trace_x
);
    localparam LOG2_LANES = $clog2(NUM_LANES);
    localparam RNG_WORDS  = NUM_LANES * 2 * 6 * 4;   // lanes x normals x xorshift128 x words

    always @(posedge clk) ticks <= ticks + 1;

    // ------------------------------------------------------------------ //
    // Seeding: the first 32 TRNG bits seed a xorshift32 whitener (as before).
    // Every further 32 TRNG bits, XORed with the whitener, shift one word into
    // the chain of xorshift128 states. Ready once every state word is loaded.
    // ------------------------------------------------------------------ //
    reg  [31:0] trng_sr  = 0;
    reg  [4:0]  bit_cnt  = 0;
    reg         seeded   = 0;
    reg  [15:0] words    = 0;
    reg         ready    = 0;
    reg         rng_load = 0;
    reg  [31:0] rng_word = 0;

    reg  [31:0] wh = 32'h1;
    wire [31:0] w1 = wh ^ (wh << 13);
    wire [31:0] w2 = w1 ^ (w1 >> 17);
    wire [31:0] wh_next = w2 ^ (w2 << 5);

    wire [31:0] trng_word = {trng_sr[30:0], raw_bit};
    wire        word_done = raw_valid && (bit_cnt == 5'd31);

    always @(posedge clk) begin
        rng_load <= 0;
        wh       <= wh_next;
        if (raw_valid) begin
            trng_sr <= trng_word;
            bit_cnt <= bit_cnt + 1;
        end
        if (word_done && !ready) begin
            if (!seeded) begin
                // xorshift must never start at zero, or it stays at zero
                wh     <= (trng_word == 0) ? 32'h1234_5678 : trng_word;
                seed   <= trng_word;
                seeded <= 1;
            end else begin
                rng_word <= trng_word ^ wh;
                rng_load <= 1;
                words    <= words + 1;
                if (words == RNG_WORDS - 1) ready <= 1;
            end
        end
    end

    // ------------------------------------------------------------------ //
    // Run control
    // ------------------------------------------------------------------ //
    localparam IDLE = 2'd0, BUSY = 2'd1, DONE = 2'd2;
    reg  [1:0] state = IDLE;
    wire       start = (state == IDLE) && run && ready;

    always @(posedge clk) begin
        case (state)
            IDLE: if (start) state <= BUSY;
            BUSY: if (!run) state <= IDLE;                       // aborted
                  else if (path_count == num_paths) state <= DONE;
            DONE: if (!run) state <= IDLE;
            default: state <= IDLE;
        endcase
        if (start)              cycles <= 0;
        else if (state == BUSY) cycles <= cycles + 1;
    end

    assign status = {state == DONE, state == BUSY, ready};

    // ------------------------------------------------------------------ //
    // Lanes
    // ------------------------------------------------------------------ //
    wire [31:0] chain [0:NUM_LANES];
    assign chain[0] = rng_word;

    wire [NUM_LANES-1:0] pay_v;
    wire [31:0]          pay   [0:NUM_LANES-1];
    wire                 l_tv;
    wire [15:0]          l_tid, l_tstep;
    wire signed [31:0]   l_tx;

    genvar g;
    generate
        for (g = 0; g < NUM_LANES; g = g + 1) begin : lane
            // lane g simulates paths g, g+L, g+2L, ... -> ceil((M - g) / L) of them
            wire [32:0] quota = ({1'b0, num_paths} + (NUM_LANES - 1 - g)) >> LOG2_LANES;

            wire        tv;
            wire [15:0] tid, tstep;
            wire signed [31:0] tx;

            path_lane #(.TRACE(g == 0)) u (
                .clk(clk), .start(start), .running(state == BUSY),
                .quota(quota), .n_steps(n_steps),
                .mu(mu), .sigma(sigma), .p(p), .nu(nu), .S0(S0), .K(K),
                .trace_paths(trace_paths),
                .rng_load(rng_load), .rng_in(chain[g]), .rng_out(chain[g + 1]),
                .payoff_valid(pay_v[g]), .payoff(pay[g]),
                .trace_valid(tv), .trace_id(tid), .trace_step(tstep), .trace_x(tx)
            );
            if (g == 0) begin : t0
                assign l_tv = tv; assign l_tid = tid; assign l_tstep = tstep; assign l_tx = tx;
            end
        end
    endgenerate

    // ------------------------------------------------------------------ //
    // Accumulate payoffs from every lane
    // ------------------------------------------------------------------ //
    reg [63:0] add_sum;
    reg [31:0] add_cnt;
    integer k;
    always @* begin
        add_sum = 0;
        add_cnt = 0;
        for (k = 0; k < NUM_LANES; k = k + 1)
            if (pay_v[k]) begin
                add_sum = add_sum + {32'b0, pay[k]};
                add_cnt = add_cnt + 1;
            end
    end

    always @(posedge clk) begin
        if (start) begin
            payoff_sum <= 0;
            path_count <= 0;
        end else begin
            payoff_sum <= payoff_sum + $signed(add_sum);
            path_count <= path_count + add_cnt;
        end
    end

    // ------------------------------------------------------------------ //
    // Trace stream. The ILA only finishes a capture once its buffer is full,
    // so after the run, pad with id = 0xFFFF samples (dropped by the laptop).
    // ------------------------------------------------------------------ //
    localparam PAD_TO = TRACE_DEPTH + 1024;
    reg  [31:0] trace_count = 0;
    wire        pad = (state == DONE) && (trace_count < PAD_TO) && !l_tv;

    assign trace_valid = l_tv | pad;
    assign trace_id    = pad ? 16'hFFFF : l_tid;
    assign trace_step  = pad ? 16'd0    : l_tstep;
    assign trace_x     = pad ? 32'sd0   : l_tx;

    always @(posedge clk) begin
        if (start)                                      trace_count <= 0;
        else if (trace_valid && trace_count < PAD_TO)   trace_count <= trace_count + 1;
    end
endmodule
