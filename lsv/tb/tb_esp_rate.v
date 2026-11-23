// Unit test of lsv/rtl/esp_rate.v, the LSV build's converter between the ESP-01S's 1 Mbaud and the engines'
// 2 Mbaud (here 16 and 8 clocks per bit, the board's ratio), with the real UARTs of rtl/common/uart.v at both
// ends:
//   1. off (SW0 down): both lines are wires, no hold
//   2. module -> engines: random bytes back to back at the module's rate arrive at the engines' rate, in order
//   3. engines -> module: an engines' transmitter that starts a byte whenever `hold` lets it (as bus_bridge
//      does, a clock after it looked) sends random bytes back to back; all arrive at the module's rate, in order,
//      the queue never full
//   4. the same with the module asking for random pauses: no byte starts on its line more than 4 clocks into one
//   5. both directions at once; `lost` never set; a reset empties the queues
// Prints "TB_DONE <n> errors".
`timescale 1ns/1ps
`default_nettype none
module tb_esp_rate;
    localparam CD = 8, LD = 16;                    // clocks per bit: engines, module
    localparam N = 300;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1, on = 1'b0, link_hold = 1'b0;
    wire link_rxd, core_rxd, core_txd, link_txd, hold, lost;
    reg  raw_link = 1'b1, raw_core = 1'b1, use_raw = 1'b1;
    reg  ends_rst = 1'b1;                          // the testbench's own UARTs, held while the lines are wires

    // the module's side: a transmitter into link_rxd, a receiver on link_txd
    reg  [7:0] m_data = 0;
    reg        m_valid = 1'b0;
    wire       m_ready, m_txd, m_rv;
    wire [7:0] m_rb;
    uart_tx #(.DIV(LD)) u_mtx (.clk(clk), .rst(ends_rst), .data(m_data), .valid(m_valid), .ready(m_ready), .txd(m_txd));
    uart_rx #(.DIV(LD)) u_mrx (.clk(clk), .rst(ends_rst), .rxd(link_txd), .data(m_rb), .valid(m_rv));
    assign link_rxd = use_raw ? raw_link : m_txd;

    // the engines' side: a transmitter into core_txd (held as bus_bridge holds it), a receiver on core_rxd
    reg  [7:0] c_data = 0;
    reg        c_valid = 1'b0;
    wire       c_ready, c_txd, c_rv;
    wire [7:0] c_rb;
    uart_tx #(.DIV(CD)) u_ctx (.clk(clk), .rst(ends_rst), .data(c_data), .valid(c_valid), .ready(c_ready), .txd(c_txd));
    uart_rx #(.DIV(CD)) u_crx (.clk(clk), .rst(ends_rst), .rxd(core_rxd), .data(c_rb), .valid(c_rv));
    assign core_txd = use_raw ? raw_core : c_txd;

    esp_rate #(.CORE_DIV(CD), .LINK_DIV(LD), .LNQ(4)) dut (
        .clk(clk), .rst(rst), .on(on), .link_rxd(link_rxd), .core_rxd(core_rxd), .core_txd(core_txd),
        .link_txd(link_txd), .link_hold(link_hold), .hold(hold), .lost(lost));

    integer errors = 0, seed = 7, i;
    reg [7:0] dn [0:N-1];
    reg [7:0] up [0:N-1];
    integer dn_sent, dn_got, up_sent, up_got, qmax, late_max, n_pauses;
    reg     dn_run = 1'b0, up_run = 1'b0, pauses = 1'b0;
    time    t_hold;

    // module -> engines: send dn[] back to back
    always @(posedge clk) begin
        m_valid <= 1'b0;
        if (dn_run && dn_sent < N && m_ready && !m_valid) begin
            m_data  <= dn[dn_sent];
            m_valid <= 1'b1;
            dn_sent <= dn_sent + 1;
        end
    end
    always @(posedge clk) if (c_rv) begin
        if (dn_got < N && c_rb !== dn[dn_got]) begin
            $display("ERROR: engines received byte %0d as %h, sent %h", dn_got, c_rb, dn[dn_got]);
            errors = errors + 1;
        end
        dn_got = dn_got + 1;
    end

    // engines -> module: a new byte only when hold was low a clock before (bus_bridge's tx_ready & ~tx_hold)
    always @(posedge clk) begin
        c_valid <= 1'b0;
        if (up_run && up_sent < N && c_ready && !c_valid && !hold) begin
            c_data  <= up[up_sent];
            c_valid <= 1'b1;
            up_sent <= up_sent + 1;
        end
        if (dut.up_n > qmax) qmax = dut.up_n;
    end
    always @(posedge clk) if (m_rv) begin
        if (up_got < N && m_rb !== up[up_got]) begin
            $display("ERROR: module received byte %0d as %h, sent %h", up_got, m_rb, up[up_got]);
            errors = errors + 1;
        end
        up_got = up_got + 1;
    end

    // the module's pauses, and the check that no byte starts well into one
    initial forever begin
        @(posedge clk);
        if (pauses) begin
            repeat ({$random(seed)} % 400) @(posedge clk);
            if (pauses) begin
                #2 link_hold = 1'b1; t_hold = $time; n_pauses = n_pauses + 1;
                repeat (1 + {$random(seed)} % 300) @(posedge clk);
                #2 link_hold = 1'b0;
            end
        end
    end
    integer late;
    always @(negedge link_txd) if (on && link_hold && !u_mrx.busy) begin     // a start bit, not a data bit
        late = ($time - t_hold + 9) / 10;
        if (late > late_max) late_max = late;
        if (late > 4) begin
            $display("ERROR: a byte to the module started %0d clocks into a pause", late);
            errors = errors + 1;
        end
    end

    task fill;
        begin
            for (i = 0; i < N; i = i + 1) begin dn[i] = $random(seed); up[i] = $random(seed); end
            dn_sent = 0; dn_got = 0; up_sent = 0; up_got = 0; qmax = 0; late_max = 0; n_pauses = 0;
        end
    endtask

    task run(input do_dn, input do_up, input do_pause, input [8*32-1:0] what);
        integer t;
        begin
            fill;
            pauses = do_pause; dn_run = do_dn; up_run = do_up;
            t = 0;
            while (((do_dn && dn_got < N) || (do_up && up_got < N)) && t < 400000) begin
                @(posedge clk); t = t + 1;
            end
            pauses = 1'b0; dn_run = 1'b0; up_run = 1'b0;
            #2 link_hold = 1'b0;
            repeat (40 * LD) @(posedge clk);
            if ((do_dn && dn_got != N) || (do_up && up_got != N)) begin
                $display("ERROR: %0s: %0d of %0d bytes to the engines, %0d of %0d to the module", what, dn_got,
                         do_dn ? N : 0, up_got, do_up ? N : 0);
                errors = errors + 1;
            end
            if (qmax >= 16) begin
                $display("ERROR: %0s: the queue towards the module filled up (%0d)", what, qmax);
                errors = errors + 1;
            end
            $display("%0s: %0d bytes to the engines, %0d to the module; queue at most %0d of 16; %0d pauses, a byte at most %0d clocks into one",
                     what, dn_got, up_got, qmax, n_pauses, late_max);
        end
    endtask

    initial begin
        // 1. off: wires both ways
        repeat (4) @(posedge clk);
        rst = 1'b0;
        for (i = 0; i < 64; i = i + 1) begin
            raw_link = $random(seed); raw_core = $random(seed);
            #1;
            if (core_rxd !== raw_link || link_txd !== raw_core || hold !== 1'b0) begin
                $display("ERROR: off, the lines are not wires (%b->%b, %b->%b, hold %b)", raw_link, core_rxd, raw_core,
                         link_txd, hold);
                errors = errors + 1;
            end
            @(posedge clk);
        end
        $display("off (SW0 down): both lines are wires, no hold");
        raw_link = 1'b1; raw_core = 1'b1;
        // 2.-5. on
        @(posedge clk); use_raw = 1'b0; rst = 1'b1; on = 1'b1;
        repeat (4) @(posedge clk); rst = 1'b0; ends_rst = 1'b0;
        repeat (4) @(posedge clk);
        run(1, 0, 0, "module -> engines");
        run(0, 1, 0, "engines -> module");
        run(0, 1, 1, "engines -> module, paused");
        run(1, 1, 1, "both ways, paused");
        if (lost !== 1'b0) begin
            $display("ERROR: the converter dropped a byte");
            errors = errors + 1;
        end
        $display("nothing was dropped (lost = %b)", lost);
        // a reset empties the queues: bytes in flight with the module paused, then the reset
        fill; up_run = 1'b1;
        #2 link_hold = 1'b1;
        repeat (200 * CD) @(posedge clk);
        up_run = 1'b0;
        up_got = N;                                // what the reset cuts off is not compared
        @(posedge clk);
        if (dut.up_n == 0 || hold !== 1'b1) begin
            $display("ERROR: with the module paused the queue should be half full and holding (%0d, hold %b)",
                     dut.up_n, hold);
            errors = errors + 1;
        end
        rst = 1'b1;
        repeat (4) @(posedge clk);
        if (dut.up_n !== 0 || hold !== 1'b0) begin
            $display("ERROR: the reset left %0d bytes queued (hold %b)", dut.up_n, hold);
            errors = errors + 1;
        end
        rst = 1'b0;
        #2 link_hold = 1'b0;
        $display("a reset empties the queues and lets the engines go");
        $display("TB_DONE %0d errors", errors);
        $finish;
    end
endmodule
`default_nettype wire
