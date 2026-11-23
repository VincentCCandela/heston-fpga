// Unit test of rtl/top/esp_link.v: the link switch, RUN_n and the pause line, the passthrough,
// and the module's restart sequences, with the timing parameters cut down so that every pulse
// can be measured to the clock.  Self-checking: prints "ERROR: ..." for every failure and
// "TB_DONE <n> errors" at the end.  Run by tb/run_esp_link.py.
`timescale 1ns/1ps
`default_nettype none
module tb_esp_link;
    localparam DEB = 8, RUNF = 16, RSTL = 40, BOOTH = 60;
    reg clk = 1'b0;
    always #5 clk = ~clk;

    reg rst = 1'b1;
    reg sw_esp = 1'b0, sw_pass = 1'b0, key_boot_n = 1'b1, key_reset_n = 1'b1;
    reg usb_rxd = 1'b1, esp_rxd = 1'b1, esp_run_n = 1'b1, esp_gpio0 = 1'b1, core_txd = 1'b1;
    wire usb_txd, esp_txd, gpio0_low, rst_low, core_rst, core_rxd, core_tx_hold;
    wire sel_esp, sel_pass, esp_run, esp_hold;
    esp_link #(.DEBOUNCE(DEB), .RUN_FILTER(RUNF), .RST_LOW(RSTL), .BOOT_HOLD(BOOTH)) dut (
        .clk(clk), .rst(rst), .sw_esp(sw_esp), .sw_pass(sw_pass), .key_boot_n(key_boot_n),
        .key_reset_n(key_reset_n), .usb_rxd(usb_rxd), .usb_txd(usb_txd), .esp_rxd(esp_rxd),
        .esp_txd(esp_txd), .esp_run_n(esp_run_n), .esp_gpio0(esp_gpio0), .esp_gpio0_low(gpio0_low),
        .esp_rst_low(rst_low), .core_rst(core_rst), .core_rxd(core_rxd), .core_txd(core_txd),
        .core_tx_hold(core_tx_hold), .sel_esp(sel_esp), .sel_pass(sel_pass), .esp_run(esp_run),
        .esp_hold(esp_hold));

    // a second one that finds SW1 already up at power-up
    wire rst_low2, gpio0_low2;
    esp_link #(.DEBOUNCE(DEB), .RUN_FILTER(RUNF), .RST_LOW(RSTL), .BOOT_HOLD(BOOTH)) dut2 (
        .clk(clk), .rst(1'b0), .sw_esp(1'b0), .sw_pass(1'b1), .key_boot_n(1'b1), .key_reset_n(1'b1),
        .usb_rxd(1'b1), .usb_txd(), .esp_rxd(1'b1), .esp_txd(), .esp_run_n(1'b1), .esp_gpio0(1'b1),
        .esp_gpio0_low(gpio0_low2), .esp_rst_low(rst_low2), .core_rst(), .core_rxd(), .core_txd(1'b1),
        .core_tx_hold(), .sel_esp(), .sel_pass(), .esp_run(), .esp_hold());

    integer errors = 0;
    integer cyc = 0;
    always @(posedge clk) cyc <= cyc + 1;

    // every restart the module gets, counted as it starts
    integer restarts = 0, boot_restarts = 0, sel_changes = 0;
    reg rst_low_q = 1'b0, sel_q = 1'b0;
    always @(posedge clk) begin
        rst_low_q <= rst_low;
        sel_q     <= sel_esp;
        if (rst_low & ~rst_low_q) begin
            restarts = restarts + 1;
            if (gpio0_low) boot_restarts = boot_restarts + 1;
        end
        if (sel_esp != sel_q) sel_changes = sel_changes + 1;
    end

    task tick;                      // one clock, then let the outputs settle
        begin @(posedge clk); #1; end
    endtask

    task ticks(input integer n);
        integer k;
        begin for (k = 0; k < n; k = k + 1) tick; end
    endtask

    task check(input ok, input [8*72-1:0] what);
        begin
            if (!ok) begin
                $display("ERROR: %0s (cycle %0d)", what, cyc);
                errors = errors + 1;
            end
        end
    endtask

    // the data paths, given the mode: each input toggled, each output looked at
    task check_paths(input [8*16-1:0] mode);
        begin
            usb_rxd = 1'b0; #1;
            check(core_rxd == (mode == "usb" ? 1'b0 : 1'b1), "core RX follows the FT232R only in USB mode");
            check(esp_txd == (mode == "pass" ? 1'b0 : 1'b1), "FT232R reaches the ESP only in passthrough");
            usb_rxd = 1'b1;
            esp_rxd = 1'b0; #1;
            check(core_rxd == (mode == "esp" ? 1'b0 : 1'b1), "core RX follows the ESP only in ESP mode");
            check(usb_txd == (mode == "pass" ? 1'b0 : 1'b1), "the ESP reaches the FT232R only in passthrough");
            esp_rxd = 1'b1;
            core_txd = 1'b0; #1;
            check(usb_txd == (mode == "usb" ? 1'b0 : 1'b1), "core TX reaches the FT232R only in USB mode");
            check(esp_txd == (mode == "esp" ? 1'b0 : 1'b1), "core TX reaches the ESP only in ESP mode");
            core_txd = 1'b1; #1;
        end
    endtask

    // waits for the next restart and measures it
    task expect_restart(input boot);
        integer k, t0, t1, t2;
        begin
            k = 0;
            while (!rst_low && k < 100) begin tick; k = k + 1; end
            check(rst_low, "a restart of the module was expected");
            if (rst_low) begin
                check(gpio0_low == boot, boot ? "GPIO0 low with RST for a bootloader start"
                                              : "GPIO0 left alone for a normal restart");
                t0 = cyc;
                while (rst_low) begin
                    check(gpio0_low == boot, "GPIO0 steady while RST is low");
                    tick;
                end
                t1 = cyc;
                check(t1 - t0 >= RSTL && t1 - t0 <= RSTL + 2, "RST low for RST_LOW clocks");
                if (boot) begin
                    while (gpio0_low) tick;
                    t2 = cyc;
                    check(t2 - t1 >= BOOTH && t2 - t1 <= BOOTH + 2, "GPIO0 held BOOT_HOLD clocks after RST");
                end else begin
                    check(!gpio0_low, "GPIO0 not touched after a normal restart");
                end
            end
        end
    endtask

    // how many clocks until core_rst reaches `level`
    task until_core_rst(input level, input integer limit, output integer took);
        begin
            took = 0;
            while (core_rst != level && took < limit) begin tick; took = took + 1; end
        end
    endtask

    integer n, r0, k;
    initial begin
        ticks(4);
        rst = 1'b0;
        ticks(30);

        // ---- power-up in USB mode ------------------------------------------------------------
        check(!core_rst && !sel_esp && !sel_pass, "USB mode after power-up, engines running");
        check_paths("usb");
        esp_gpio0 = 1'b0; ticks(4);
        check(!core_tx_hold && esp_hold, "a pause request is seen but ignored in USB mode");
        esp_gpio0 = 1'b1;
        esp_run_n = 1'b0; ticks(RUNF + 8);
        check(!core_rst, "RUN_n is ignored in USB mode");
        esp_run_n = 1'b1; ticks(RUNF + 8);
        check(!core_rst && restarts == 0, "still no reset, no restart of the module");
        key_boot_n = 1'b0; ticks(5); key_boot_n = 1'b1; ticks(10);
        check(restarts == 0, "KEY0 does nothing outside passthrough");

        // ---- SW0 up, bouncing ----------------------------------------------------------------
        sel_changes = 0;
        for (k = 0; k < 4; k = k + 1) begin
            sw_esp = 1'b1; ticks(3);
            sw_esp = 1'b0; ticks(2);
        end
        sw_esp = 1'b1;
        until_core_rst(1'b1, 40, n);
        check(core_rst && sel_esp, "SW0 up: ESP mode, engines reset");
        check(sel_changes == 1, "the bounces were filtered: one change of mode");
        ticks(40);
        check(core_rst, "no client yet (RUN_n high): the engines stay in reset");
        check_paths("esp");

        // ---- a client connects -----------------------------------------------------------------
        esp_run_n = 1'b0;
        until_core_rst(1'b0, 100, n);
        check(!core_rst && esp_run, "RUN_n low: engines released");
        check(n >= RUNF && n <= RUNF + 6, "... after the RUN filter, not before");
        esp_gpio0 = 1'b0; ticks(3);
        check(core_tx_hold, "GPIO0 low: the engines' transmitter holds, within three clocks");
        esp_gpio0 = 1'b1; ticks(3);
        check(!core_tx_hold, "GPIO0 high again: it goes on");
        esp_run_n = 1'b1; ticks(RUNF - 4); esp_run_n = 1'b0;
        for (k = 0; k < 3 * RUNF; k = k + 1) begin
            check(!core_rst, "a RUN_n spike shorter than the filter resets nothing");
            tick;
        end
        esp_run_n = 1'b1;
        until_core_rst(1'b1, 100, n);
        check(core_rst && n >= RUNF && n <= RUNF + 6, "the client gone (RUN_n high): engines reset after the filter");
        esp_run_n = 1'b0;
        until_core_rst(1'b0, 100, n);
        check(!core_rst, "and released again for the next client");
        check(restarts == 0, "no restart of the module in all this");

        // ---- passthrough ---------------------------------------------------------------------------
        sw_pass = 1'b1;
        expect_restart(1'b1);
        check(core_rst && sel_pass, "passthrough: engines held in reset");
        check_paths("pass");
        esp_gpio0 = 1'b0; ticks(4);
        check(!core_tx_hold, "no pause in passthrough");
        esp_gpio0 = 1'b1;
        key_boot_n = 1'b0; ticks(3); key_boot_n = 1'b1;
        expect_restart(1'b1);
        key_reset_n = 1'b0; ticks(3); key_reset_n = 1'b1;
        expect_restart(1'b0);
        // a bootloader start interrupted by a normal one: the normal one wins, GPIO0 is let go
        key_boot_n = 1'b0; ticks(3); key_boot_n = 1'b1;
        ticks(RSTL / 2);
        key_reset_n = 1'b0; ticks(3); key_reset_n = 1'b1;
        ticks(2);
        check(rst_low && !gpio0_low, "KEY1 during a bootloader start: a normal restart, GPIO0 released");
        while (rst_low) tick;
        ticks(BOOTH + 10);

        // ---- back out: a normal restart, ESP mode again ----------------------------------------------
        sw_pass = 1'b0;
        expect_restart(1'b0);
        until_core_rst(1'b0, 200, n);
        check(!core_rst && sel_esp && !sel_pass, "out of passthrough: ESP mode, client still there");
        check_paths("esp");

        // ---- SW0 down: USB mode, a reset on the way --------------------------------------------------
        sw_esp = 1'b0;
        until_core_rst(1'b1, 40, n);
        r0 = cyc;
        until_core_rst(1'b0, 100, n);
        check(cyc - r0 >= 16, "a change of mode resets the engines for at least 16 clocks");
        check(!core_rst && !sel_esp, "USB mode again, engines running although RUN_n says nothing");
        esp_run_n = 1'b1; ticks(RUNF + 8);
        check(!core_rst, "RUN_n ignored again");
        check_paths("usb");

        // ---- the board's reset reaches the engines whatever the mode ----------------------------------
        rst = 1'b1; ticks(2);
        check(core_rst, "board reset resets the engines");
        rst = 1'b0; ticks(2);
        check(!core_rst, "and lets go");

        ticks(20);
        // SW1 up, KEY0, KEY1, KEY0 (cut short by KEY1, which keeps RST low: no new pulse), SW1 down
        check(restarts == 5 && boot_restarts == 3, "five restarts of the module in all, three into the bootloader");
        $display("restarts of the module: %0d, %0d of them into the bootloader", restarts, boot_restarts);
        if (errors == 0) $display("PASS");
        $display("TB_DONE %0d errors", errors);
        $finish;
    end

    // the second instance: SW1 found up at power-up starts the bootloader once, by itself
    integer r2 = 0, b2 = 0;
    reg rst_low2_q = 1'b0;
    always @(posedge clk) begin
        rst_low2_q <= rst_low2;
        if (rst_low2 & ~rst_low2_q) begin
            r2 = r2 + 1;
            if (gpio0_low2) b2 = b2 + 1;
        end
    end
    initial begin
        #(10 * (DEB + RSTL + BOOTH + 40));
        if (!(r2 == 1 && b2 == 1)) begin
            $display("ERROR: SW1 up at power-up should start the bootloader once (restarts %0d, bootloader %0d)", r2, b2);
            errors = errors + 1;
        end else begin
            $display("SW1 up at power-up: one bootloader start");
        end
    end
endmodule
`default_nettype wire
