`timescale 1ns/1ps
// esp_flash_top: the module's reset and GPIO0 after the configuration, and the wires (BOOT 1 and 0)
module tb;
    reg clk = 0; always #10 clk = ~clk;
    reg usb = 1, esp = 1;
    wire t1, e1, t0, e0, r1, r0; tri1 g1, g0; wire [7:0] l1, l0;
    pullup (r1); pullup (r0);
    esp_flash_top #(.BOOT(1)) b1 (clk, usb, t1, esp, e1, 1'b1, g1, r1, l1);
    esp_flash_top #(.BOOT(0)) b0 (clk, usb, t0, esp, e0, 1'b1, g0, r0, l0);
    real f1 = 0, u1 = 0, gf1 = 0, gu1 = 0, f0 = 0, u0 = 0; integer n1 = 0, n0 = 0, ng0 = 0, ng1 = 0, bad = 0, i;
    always @(negedge r1) begin f1 = $realtime; n1 = n1 + 1; end
    always @(posedge r1) if ($realtime > 0) u1 = $realtime;
    always @(negedge g1) begin gf1 = $realtime; ng1 = ng1 + 1; end
    always @(posedge g1) if ($realtime > 0) gu1 = $realtime;
    always @(negedge r0) begin f0 = $realtime; n0 = n0 + 1; end
    always @(posedge r0) if ($realtime > 0) u0 = $realtime;
    always @(negedge g0) ng0 = ng0 + 1;
    initial begin
        #250_000_000;
        for (i = 0; i < 200; i = i + 1) begin
            usb = $random; esp = $random; #1000;
            if (e1 !== usb || t1 !== esp) bad = bad + 1;       // BOOT 1: straight through both ways
            if (e0 !== 1'b1 || t0 !== 1'b1) bad = bad + 1;     // BOOT 0: idle
        end
        $display("BOOT 1: RST low once (%0d) at %.1f ms for %.1f ms; GPIO0 low (%0d) from %.1f ms until %.1f ms after RST rose; wires wrong %0d", n1, f1 / 1e6, (u1 - f1) / 1e6, ng1, gf1 / 1e6, (gu1 - u1) / 1e6, bad);
        $display("BOOT 0: RST low once (%0d) at %.1f ms for %.1f ms; GPIO0 low %0d times", n0, f0 / 1e6, (u0 - f0) / 1e6, ng0);
        $display("%s", (n1 == 1 && n0 == 1 && ng0 == 0 && ng1 == 1 && bad == 0 && gu1 > u1 + 49e6 && gf1 <= f1 + 100 && u1 - f1 > 19e6 && u0 - f0 > 19e6) ? "PASS" : "FAIL");
        $finish;
    end
endmodule
