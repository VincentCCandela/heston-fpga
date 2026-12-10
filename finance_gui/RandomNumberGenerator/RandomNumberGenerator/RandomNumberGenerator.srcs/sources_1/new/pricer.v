`timescale 1ns / 1ps
//////////////////////////////////////////////////////////////////////////////////
// Company: 
// Engineer: 
// 
// Create Date: 11/19/2026 10:19:43 AM
// Design Name: 
// Module Name: pricer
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


module pricer(
    input clk,run, 
    input signed [31:0] S0, K, 
    input signed [31:0] drift, 
    input signed [31:0] diffusion, 
    input signed [31:0] z, 
    input z_valid, 
    output reg signed [63:0] payoff_sum, 
    output reg [31:0] path_count
    );
    
    wire signed [31:0] dz;
    reg signed [31:0] x; 
    wire signed [31:0] growth; 
    wire signed [31:0] s_t; 
    wire signed [31:0] diff; 
    reg signed [31:0] payoff; 
    
    fx_mult mult_dz(.clk(clk), .a(diffusion), .b(z), .result(dz)); 
    
    always @(posedge clk) begin 
        x <= drift + dz; 
    end
    
    fx_exp exp_growth( .clk(clk), .x(x), .result(growth));
    
    fx_mult mult_s_t(.clk(clk), .a(S0), .b(growth), .result(s_t)); 
    
    assign diff = s_t - K; 
    
    always @(posedge clk) begin 
        if (diff > 0) begin 
            payoff <= diff;
        end else begin 
            payoff <= 0;
        end 
    end 
    
    reg [5:0] valid_pipe = 0;
    always @(posedge clk) begin
        valid_pipe <= {valid_pipe[4:0], z_valid};
    end
    wire payoff_valid = valid_pipe[5];
    
    always @(posedge clk) begin 
        if (!run) begin 
            payoff_sum <= 0; 
            path_count <= 0; 
        end else if (payoff_valid) begin
            payoff_sum <= payoff_sum + payoff; 
            path_count <= path_count + 1; 
        end 
    end
    
    
    
    
endmodule
