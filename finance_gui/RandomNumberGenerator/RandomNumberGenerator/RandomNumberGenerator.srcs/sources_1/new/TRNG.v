`timescale 1ns / 1ps
//////////////////////////////////////////////////////////////////////////////////
// Company: 
// Engineer: 
// 
// Create Date: 11/15/2026 03:53:05 PM
// Design Name: 
// Module Name: TRNG
// Project Name: 
// Target Devices: 
// Tool Versions: 
// Description: 
// 
// Dependencies: 
// 
// Revision:
// Revision 0.01 - File Created
// Additional Comments:
// 
//////////////////////////////////////////////////////////////////////////////////


module ring_oscillator #(parameter STAGES = 5)(
    input  enb,
    output osc_out);
    (* DONT_TOUCH = "TRUE" *) wire [STAGES - 1: 0] node;

    // Stage 0: NAND of enable and the fed-back last stage (explicit LUT)
    (* DONT_TOUCH = "TRUE" *) LUT2 #(.INIT(4'h7)) nand_i (
        .O  (node[0]),
        .I0 (enb),
        .I1 (node[STAGES - 1])
    );

    // Remaining stages: one explicit inverter LUT each
    genvar i;
    for (i = 1 ; i < STAGES ; i = i + 1) begin : inversion
        (* DONT_TOUCH = "TRUE" *) LUT1 #(.INIT(2'b01)) inv_i (
            .O  (node[i]),
            .I0 (node[i-1])
        );
    end

    assign osc_out = node[STAGES - 1];
endmodule

module trng #(parameter NUM_RINGS = 32, parameter SAMPLE_DIVIDE = 1024) ( 
    input clk, enb, 
    output reg raw_bit, raw_valid
);
    wire [NUM_RINGS - 1: 0 ] ring_out; 
    wire combined;
    reg sync1 = 0, sync2 = 0; 
    reg [$clog2(SAMPLE_DIVIDE) - 1 : 0] divider = 0;
    
    genvar r;
    for (r = 0 ; r < NUM_RINGS; r = r + 1) begin : rings
        ring_oscillator #(.STAGES(3 + 2 * (r % 4))) ro_i (.enb(enb), .osc_out(ring_out[r]));  
    end 
    
    assign combined = ^ring_out; 
    
    always @(posedge clk) begin 
        sync1 <= combined;
        sync2 <= sync1; 
    end 
    
    always @(posedge clk) begin 
        if (divider == SAMPLE_DIVIDE - 1) begin 
            divider <= 0; 
            raw_bit <= sync2; 
            raw_valid <= 1; 
        end else begin 
            divider <= divider + 1; 
            raw_valid <= 0; 
        end 
    end 
    
endmodule

module top ;

    wire cfgmclk;
    wire clk;
    wire raw_bit, raw_valid; 
    
    STARTUPE2 #(
        .PROG_USR("FALSE"),
        .SIM_CCLK_FREQ(0.0)
    ) startup_i (
        .CFGCLK(), .CFGMCLK(cfgmclk), .EOS(), .PREQ(),
        .CLK(1'b0), .GSR(1'b0), .GTS(1'b0), .KEYCLEARB(1'b1), .PACK(1'b0),
        .USRCCLKO(1'b0), .USRCCLKTS(1'b1), .USRDONEO(1'b1), .USRDONETS(1'b1)
    );
    
    BUFG clk_buf (.I(cfgmclk), .O(clk));
    
    wire enable;        
    reg [31:0] shift_reg = 0; 
    reg [4:0] bit_count = 0; 
    reg [31:0] random_word = 0; 
    reg [31:0] word_count = 0; 

    vio_trng vio_i (
        .clk        (clk),
        .probe_in0  (random_word),      
        .probe_in1  (word_count),      
        .probe_in2  (ones_count),      
        .probe_in3  (total_samples),   
        .probe_in4  (stuck_alarm),     
        .probe_out0 (enable)            
    );
    
    trng trng_i (.clk(clk), .enb(enable), .raw_bit(raw_bit), .raw_valid(raw_valid));
    
     
    
    always @(posedge clk) begin 
        if (enable && raw_valid) begin
            shift_reg <= {shift_reg[30:0], raw_bit};
            bit_count <= bit_count + 1;
            if (bit_count == 31) begin 
                random_word <= {shift_reg[30:0], raw_bit}; 
                word_count <= word_count + 1; 
            end  
             
            
        end 
    end 

endmodule 