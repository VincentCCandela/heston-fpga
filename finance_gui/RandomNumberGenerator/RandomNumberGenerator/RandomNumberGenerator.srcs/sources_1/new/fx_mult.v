`timescale 1ns / 1ps
//////////////////////////////////////////////////////////////////////////////////
// Company: 
// Engineer: 
// 
// Create Date: 11/16/2026 03:46:03 AM
// Design Name: 
// Module Name: fx_mult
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


module fx_mult(
    input signed [31:0] a,b,
    input clk, 
    output reg signed [31:0] result
    );
    reg signed [63:0] product; 
    
    always @(posedge clk) begin 
        product = a * b;
        result <= product >>> 16; 
    end 
endmodule
