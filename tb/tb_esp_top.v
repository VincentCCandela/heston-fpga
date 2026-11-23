// Testbench for a build behind the ESP-01S: rtl/top/esp_link.v in front of the build's engines, wired
// as in its board wrapper, with SW0 up (the ESP-01S is the link).  The engines:
//     (default)     rtl/top/heston_top.v, the Heston/Bates builds (rtl/top/c5g_top.v)
//     ESP_TB_RB     rbergomi/rtl/rb_top.v, the rough Bergomi build (rbergomi/rtl/rb_c5g_top.v)
//     ESP_TB_LSV    lsv/rtl/lsv_top.v behind lsv/rtl/esp_rate.v, the LSV build (lsv/rtl/lsv_c5g_top.v):
//                   the engines' UART runs at twice the module's rate, as on the board (2 and 1 Mbaud)
//
// A behavioural ESP-01S plays <dir>/stream.txt into the FPGA's ESP_RX pin and records every
// byte that comes back on ESP_TX in <dir>/rx.txt.  The stream language is that of the build's
// serial-pin testbench (tb/tb_heston_top.v, rbergomi/tb/tb_rb_top.v, lsv/tb/tb_lsv_top.v), so the
// same host sessions play through either link:
//     T <hex byte>     transmit a byte
//     E <n>            wait until n reply bytes have arrived in total
//     D <n>            do nothing for n clocks
//     B                report which engines are busy right now
//     Z <n>            the client goes away: RUN_n high for n clocks (the engines are reset once
//                      the RUN filter has seen it), then a new one comes (RUN_n low, and wait
//                      until the engines are out of reset)
// and two more:
//     R <0|1>          RUN_n low (a client) or high (none), and wait until the engines follow
//     P <0|1>          random pauses off or on: the module pulls GPIO0 low at random times for
//                      random spans, and every byte the FPGA starts is checked against them
// The module starts without a client (RUN_n high), as after power-up.
//
// Build options of the engines as in their serial-pin testbenches (TOP_TB_DIV, the engines' clocks
// per bit; PF_TB_*, TOP_TB_JLNL, TOP_TB_HAS_JUMP; RB_TB_*); +seed=<n> seeds the pauses.
`timescale 1ns/1ps
`ifndef TOP_TB_DIV
`define TOP_TB_DIV 8
`endif
`ifndef PF_TB_P
`define PF_TB_P 2
`endif
`ifndef PF_TB_LNP
`define PF_TB_LNP 6
`endif
`ifndef PF_TB_LNM
`define PF_TB_LNM 3
`endif
`ifndef PF_TB_LNB
`define PF_TB_LNB 5
`endif
`ifndef PF_TB_JUMPS
`define PF_TB_JUMPS 0
`endif
`ifndef TOP_TB_JLNL
`define TOP_TB_JLNL 0
`endif
`ifndef RB_TB_P
`define RB_TB_P 2
`endif
`ifndef RB_TB_NF
`define RB_TB_NF 8
`endif
`ifndef RB_TB_LNM
`define RB_TB_LNM 4
`endif
module tb_esp_top;
    localparam DIV = `TOP_TB_DIV;         // clocks per bit, the engines' UART
`ifdef ESP_TB_LSV
    localparam LDIV = 2 * DIV;            // ... the module's: half the engines' rate, as on the board
`else
    localparam LDIV = DIV;
`endif
    localparam RUNF = 16;                 // RUN filter, clocks
    localparam HOLD_SLACK = 4;            // a byte may start this many clocks after GPIO0 fell, no later
    reg clk = 1'b0;
    always #5 clk = ~clk;

    // ---- the board: link switch and engines as in the board wrapper ------------------------------
    reg  board_rst = 1'b1;
    reg  esp_tx_line = 1'b1;              // the module's TX: the FPGA's ESP_RX pin
    reg  run_n = 1'b1;                    // the module's GPIO2
    reg  gpio0 = 1'b1;                    // the module's GPIO0 (pulled up, low = pause)
    wire esp_rx_line;                     // the module's RX: the FPGA's ESP_TX pin
    wire core_rst, link_rxd, link_txd, link_hold, gpio0_low, rst_low, usb_txd;
    wire sel_esp, sel_pass, esp_hold;
    wire core_rxd, core_txd, core_tx_hold;
    wire rx_overflow, rx_activity;
    esp_link #(.DEBOUNCE(4), .RUN_FILTER(RUNF), .RST_LOW(8), .BOOT_HOLD(8)) u_link (
        .clk(clk), .rst(board_rst), .sw_esp(1'b1), .sw_pass(1'b0), .key_boot_n(1'b1), .key_reset_n(1'b1),
        .usb_rxd(1'b1), .usb_txd(usb_txd), .esp_rxd(esp_tx_line), .esp_txd(esp_rx_line),
        .esp_run_n(run_n), .esp_gpio0(gpio0), .esp_gpio0_low(gpio0_low), .esp_rst_low(rst_low),
        .core_rst(core_rst), .core_rxd(link_rxd), .core_txd(link_txd), .core_tx_hold(link_hold),
        .sel_esp(sel_esp), .sel_pass(sel_pass), .esp_run(), .esp_hold(esp_hold));
`ifdef ESP_TB_LSV
    wire rate_hold, rate_lost;
    esp_rate #(.CORE_DIV(DIV), .LINK_DIV(LDIV)) u_rate (
        .clk(clk), .rst(core_rst), .on(sel_esp & ~sel_pass),
        .link_rxd(link_rxd), .core_rxd(core_rxd), .core_txd(core_txd), .link_txd(link_txd),
        .link_hold(esp_hold), .hold(rate_hold), .lost(rate_lost));
    assign core_tx_hold = link_hold | rate_hold;
`else
    wire rate_lost = 1'b0;
    assign core_rxd = link_rxd;
    assign link_txd = core_txd;
    assign core_tx_hold = link_hold;
`endif
`ifdef ESP_TB_RB
    wire busy;
    rb_top #(.CLK_HZ(DIV * 1000000), .BAUD(1000000), .P(`RB_TB_P), .NF(`RB_TB_NF), .LNM(`RB_TB_LNM)) u_top (
        .clk(clk), .rst(core_rst), .uart_rxd(core_rxd), .uart_txd(core_txd), .tx_hold(core_tx_hold),
        .busy(busy), .rx_overflow(rx_overflow), .rx_activity(rx_activity));
`elsif ESP_TB_LSV
    wire busy;
    lsv_top #(.CLK_HZ(DIV * 1000000), .BAUD(1000000)) u_top (
        .clk(clk), .rst(core_rst), .uart_rxd(core_rxd), .uart_txd(core_txd), .tx_hold(core_tx_hold),
        .busy(busy), .rx_overflow(rx_overflow), .rx_activity(rx_activity));
`else
    wire pde_busy, pf_busy;
    heston_top #(.CLK_HZ(DIV * 1000000), .BAUD(1000000), .JUMP_LNL(`TOP_TB_JLNL),
                 .PF_P(`PF_TB_P), .PF_LNP(`PF_TB_LNP), .PF_LNM(`PF_TB_LNM), .PF_LNB(`PF_TB_LNB),
                 .PF_JUMPS(`PF_TB_JUMPS)) u_top (
        .clk(clk), .rst(core_rst), .uart_rxd(core_rxd), .uart_txd(core_txd), .tx_hold(core_tx_hold),
        .pde_busy(pde_busy), .pf_busy(pf_busy), .rx_overflow(rx_overflow), .rx_activity(rx_activity));
`endif

    reg [1023:0] dir, fname;
    reg [7:0]    cmd;
    integer fd, fo, r, v, i;
    integer nrx = 0;
    integer errors = 0;

    // ---- pauses ---------------------------------------------------------------------------------
    reg     pauses_on = 1'b0;
    integer seed = 1;
    integer n_pauses = 0, late_max = 0, in_pause_starts = 0, held = 0, held_pauses = 0;
    integer rate_held = 0, rate_spans = 0;
    reg     held_this = 1'b0, rate_this = 1'b0;
    wire    replying = u_top.u_bridge.state == 4'd6 && u_top.u_bridge.txn != 0;   // S_TX, bytes to go
    always @(posedge clk) begin                               // did the pauses hold anything back?
        if (link_hold && replying) begin
            held = held + 1;
            if (!held_this) held_pauses = held_pauses + 1;
            held_this = 1'b1;
        end
        if (!link_hold) held_this = 1'b0;
        if (core_tx_hold && !link_hold && replying) begin    // the rate converter's queue (the LSV build)
            rate_held = rate_held + 1;
            if (!rate_this) rate_spans = rate_spans + 1;
            rate_this = 1'b1;
        end
        if (!core_tx_hold || link_hold) rate_this = 1'b0;
    end
    time    t_fall = 0;
    initial begin
        if (!$value$plusargs("seed=%d", seed)) seed = 1;
        forever begin
            @(posedge clk);
            if (pauses_on) begin
                repeat ({$random(seed)} % (3000 * LDIV / DIV)) @(posedge clk);
                if (pauses_on) begin
                    #2 gpio0 = 1'b0;
                    t_fall = $time;
                    n_pauses = n_pauses + 1;
                    repeat (1 + {$random(seed)} % (1500 * LDIV / DIV)) @(posedge clk);
                    #2 gpio0 = 1'b1;
                end
            end
        end
    end

    // ---- receive side of the module, with the pause check ---------------------------------------
    reg [7:0] rb;
    integer   j, late;
    initial begin
        forever begin
            @(negedge esp_rx_line);
            if (!gpio0) begin                                   // a byte started during a pause
                late = ($time - t_fall + 9) / 10;               // clocks since GPIO0 fell, rounded up
                in_pause_starts = in_pause_starts + 1;
                if (late > late_max) late_max = late;
                if (late > HOLD_SLACK) begin
                    $display("ERROR: reply byte %0d started %0d clocks into a pause", nrx, late);
                    errors = errors + 1;
                end
            end
            repeat (LDIV + LDIV / 2) @(posedge clk);            // middle of data bit 0
            for (j = 0; j < 8; j = j + 1) begin
                rb[j] = esp_rx_line;
                repeat (LDIV) @(posedge clk);
            end
            if (esp_rx_line !== 1'b1) begin
                $display("ERROR: framing error on reply byte %0d", nrx);
                errors = errors + 1;
            end
            $fdisplay(fo, "%h", rb);
            nrx = nrx + 1;
        end
    end

    task send(input [7:0] b);
        begin
            @(posedge clk); esp_tx_line = 1'b0;
            repeat (LDIV) @(posedge clk);
            for (i = 0; i < 8; i = i + 1) begin
                esp_tx_line = b[i];
                repeat (LDIV) @(posedge clk);
            end
            esp_tx_line = 1'b1;
            repeat (LDIV) @(posedge clk);
        end
    endtask

    task set_run(input level_n);          // RUN_n to this level, then wait until the engines follow
        begin
            @(posedge clk); run_n = level_n;
            while (core_rst !== level_n) @(posedge clk);
            repeat (4) @(posedge clk);
        end
    endtask

    integer took;
    time    t_run;
    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_esp_top";
        $sformat(fname, "%0s/stream.txt", dir);
        fd = $fopen(fname, "r");
        if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
        $sformat(fname, "%0s/rx.txt", dir);
        fo = $fopen(fname, "w");
        repeat (8) @(posedge clk);
        board_rst = 1'b0;
        repeat (40) @(posedge clk);
        if (core_rst !== 1'b1) begin
            $display("ERROR: the engines run although the module has no client");
            errors = errors + 1;
        end
        while (!$feof(fd)) begin
            r = $fscanf(fd, "%c", cmd);
            if (r != 1) cmd = 8'd0;
            case (cmd)
                "T": begin r = $fscanf(fd, "%h", v); send(v[7:0]); end
                "E": begin r = $fscanf(fd, "%d", v); while (nrx < v) @(posedge clk); end
                "D": begin r = $fscanf(fd, "%d", v); repeat (v) @(posedge clk); end
`ifdef ESP_TB_RB
                "B": $display("busy now: %b after %0d reply bytes", busy, nrx);
`elsif ESP_TB_LSV
                "B": $display("busy now: %b after %0d reply bytes", busy, nrx);
`else
                "B": $display("busy now: pde=%b pf=%b after %0d reply bytes", pde_busy, pf_busy, nrx);
`endif
                "R": begin r = $fscanf(fd, "%d", v); set_run(v[0]); end
                "P": begin r = $fscanf(fd, "%d", v); pauses_on = v[0]; end
                "Z": begin
                    r = $fscanf(fd, "%d", v);
                    @(posedge clk); run_n = 1'b1;
                    t_run = $time;
                    @(posedge core_rst);                        // the engines see it at the next clock:
                    #1;                                         // what they are doing now is what was cut off
                    took = ($time - t_run) / 10;
`ifdef ESP_TB_RB
                    $display("reset asserted while busy=%b", busy);
`elsif ESP_TB_LSV
                    $display("reset asserted while busy=%b", busy);
`elsif TOP_TB_HAS_JUMP
                    $display("reset asserted while pde_busy=%b pf_busy=%b kernel=%0d sweep=%0d", pde_busy, pf_busy,
                             u_top.u_pde.u_core.g_jump.u_jump.kst != 0, u_top.u_pde.u_core.g_jump.u_jump.wst != 0);
`else
                    $display("reset asserted while pde_busy=%b pf_busy=%b", pde_busy, pf_busy);
`endif
                    if (took < RUNF) begin
                        $display("ERROR: the engines were reset %0d clocks after RUN_n rose, before the filter", took);
                        errors = errors + 1;
                    end
                    repeat (v > took ? v - took : 0) @(posedge clk);
                    set_run(1'b0);
                end
                default: ;
            endcase
        end
        pauses_on = 1'b0;
        repeat (40 * LDIV) @(posedge clk);
        $display("pauses: %0d, %0d of them held back a reply (%0d clocks in all); bytes started during one: %0d (at most %0d clocks in, allowed %0d)",
                 n_pauses, held_pauses, held, in_pause_starts, late_max, HOLD_SLACK);
`ifdef ESP_TB_LSV
        $display("rate converter: its queue held the engines back %0d times (%0d clocks in all)", rate_spans, rate_held);
        if (rate_spans == 0) begin
            $display("ERROR: the rate converter never held the engines back: its flow control was not tested");
            errors = errors + 1;
        end
`endif
        if (rate_lost) begin
            $display("ERROR: the rate converter dropped a byte");
            errors = errors + 1;
        end
        if (errors != 0) $display("ERROR: %0d errors", errors);
        $display("received %0d bytes, rx fifo overflow %0d", nrx, rx_overflow);
        $fclose(fo);
        $display("TB_DONE");
        $finish;
    end
endmodule
`default_nettype wire
