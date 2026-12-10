`timescale 1ns / 1ps
//////////////////////////////////////////////////////////////////////////////////
// Company: 
// Engineer: 
// 
// Create Date: 11/19/2026 10:07:59 AM
// Design Name: 
// Module Name: normalGenerator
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


module normalGenerator(
    input clk,
    input [31:0] uniform_word, 
    output reg signed [31:0] z,
    output reg z_valid
    );
    wire [31:0] u = {16'b0, uniform_word[31:16]};
    reg [3:0] count = 0; 
    reg [31:0] acc = 0; 
    
    always @(posedge clk) begin 
        z_valid <= 0; 
        if (count == 11) begin 
            z <= (acc + u) - 6 * 65536;
            z_valid <= 1; 
            acc <= 0; 
            count <= 0; 
        end else begin 
            acc <= acc + u; 
            count <= count + 1; 
        end 
    end 
    
endmodule
