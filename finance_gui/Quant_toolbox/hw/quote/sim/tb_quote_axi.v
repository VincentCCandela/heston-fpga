`timescale 1ns/1ps
module tb;
  reg clk=0, rstn=0; always #5 clk=~clk;
  reg [5:0] awaddr=0, araddr=0; reg awvalid=0, wvalid=0, bready=1, arvalid=0, rready=1;
  reg [31:0] wdata=0; wire awready, wready, bvalid, arready, rvalid; wire [31:0] rdata; wire [1:0] bresp, rresp;
  quote_axi dut(.s_axi_aclk(clk), .s_axi_aresetn(rstn), .s_axi_awaddr(awaddr), .s_axi_awprot(3'b0), .s_axi_awvalid(awvalid),
    .s_axi_awready(awready), .s_axi_wdata(wdata), .s_axi_wstrb(4'hf), .s_axi_wvalid(wvalid), .s_axi_wready(wready),
    .s_axi_bresp(bresp), .s_axi_bvalid(bvalid), .s_axi_bready(bready), .s_axi_araddr(araddr), .s_axi_arprot(3'b0),
    .s_axi_arvalid(arvalid), .s_axi_arready(arready), .s_axi_rdata(rdata), .s_axi_rresp(rresp), .s_axi_rvalid(rvalid), .s_axi_rready(rready));
  task wr(input [5:0] a, input [31:0] d); begin
    @(posedge clk); awaddr<=a; wdata<=d; awvalid<=1; wvalid<=1;
    @(posedge clk); while(!awready) @(posedge clk); awvalid<=0; wvalid<=0;
    while(!bvalid) @(posedge clk); @(posedge clk); end endtask
  task rd(input [5:0] a, output [31:0] d); begin
    @(posedge clk); araddr<=a; arvalid<=1;
    @(posedge clk); while(!arready) @(posedge clk); arvalid<=0;
    while(!rvalid) @(posedge clk); d=rdata; @(posedge clk); end endtask
  integer f, n, i, cyc; reg [31:0] sref, cref, del, gam, s, id, c, seq;
  initial begin
    repeat(3) @(posedge clk); rstn=1;
    rd(0, id); $display("ID %h", id);
    f=$fopen("vectors.txt","r"); n=$fscanf(f, "%d %d %d %d\n", sref, cref, del, gam);
    wr(8, sref); wr(12, cref); wr(16, del); wr(20, gam);
    for (i=0; i<200; i=i+1) begin
      n=$fscanf(f, "%d\n", s); rd(28, seq); wr(4, s); cyc=seq; rd(28, seq); while (seq==cyc) rd(28, seq); rd(24, c);
      $display("%0d %0d %0d", $signed(s), $signed(c), seq);
    end
    $finish;
  end
endmodule
