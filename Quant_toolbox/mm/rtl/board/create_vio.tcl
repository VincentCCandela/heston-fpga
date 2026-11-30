# create_vio.tcl -- makes the vio_mm core used by rtl/board/mm_vio_top.v
# In an open Vivado project:  source create_vio.tcl
# Probe numbers must stay in the order mm_vio_top.v connects them.

create_ip -name vio -vendor xilinx.com -library ip -module_name vio_mm
set_property -dict [list \
    CONFIG.C_NUM_PROBE_IN {27} \
    CONFIG.C_NUM_PROBE_OUT {24} \
    CONFIG.C_EN_PROBE_IN_ACTIVITY {0} \
    CONFIG.C_PROBE_IN0_WIDTH {1} \
    CONFIG.C_PROBE_IN1_WIDTH {32} \
    CONFIG.C_PROBE_IN2_WIDTH {32} \
    CONFIG.C_PROBE_IN3_WIDTH {32} \
    CONFIG.C_PROBE_IN4_WIDTH {32} \
    CONFIG.C_PROBE_IN5_WIDTH {32} \
    CONFIG.C_PROBE_IN6_WIDTH {32} \
    CONFIG.C_PROBE_IN7_WIDTH {32} \
    CONFIG.C_PROBE_IN8_WIDTH {32} \
    CONFIG.C_PROBE_IN9_WIDTH {16} \
    CONFIG.C_PROBE_IN10_WIDTH {32} \
    CONFIG.C_PROBE_IN11_WIDTH {32} \
    CONFIG.C_PROBE_IN12_WIDTH {32} \
    CONFIG.C_PROBE_IN13_WIDTH {32} \
    CONFIG.C_PROBE_IN14_WIDTH {32} \
    CONFIG.C_PROBE_IN15_WIDTH {6} \
    CONFIG.C_PROBE_IN16_WIDTH {32} \
    CONFIG.C_PROBE_IN17_WIDTH {32} \
    CONFIG.C_PROBE_IN18_WIDTH {32} \
    CONFIG.C_PROBE_IN19_WIDTH {32} \
    CONFIG.C_PROBE_IN20_WIDTH {32} \
    CONFIG.C_PROBE_IN21_WIDTH {32} \
    CONFIG.C_PROBE_IN22_WIDTH {32} \
    CONFIG.C_PROBE_IN23_WIDTH {48} \
    CONFIG.C_PROBE_IN24_WIDTH {32} \
    CONFIG.C_PROBE_IN25_WIDTH {32} \
    CONFIG.C_PROBE_IN26_WIDTH {32} \
    CONFIG.C_PROBE_OUT0_WIDTH {1} \
    CONFIG.C_PROBE_OUT1_WIDTH {32} \
    CONFIG.C_PROBE_OUT2_WIDTH {64} \
    CONFIG.C_PROBE_OUT3_WIDTH {16} \
    CONFIG.C_PROBE_OUT4_WIDTH {32} \
    CONFIG.C_PROBE_OUT5_WIDTH {32} \
    CONFIG.C_PROBE_OUT6_WIDTH {32} \
    CONFIG.C_PROBE_OUT7_WIDTH {32} \
    CONFIG.C_PROBE_OUT8_WIDTH {1} \
    CONFIG.C_PROBE_OUT9_WIDTH {32} \
    CONFIG.C_PROBE_OUT10_WIDTH {32} \
    CONFIG.C_PROBE_OUT11_WIDTH {16} \
    CONFIG.C_PROBE_OUT12_WIDTH {16} \
    CONFIG.C_PROBE_OUT13_WIDTH {32} \
    CONFIG.C_PROBE_OUT14_WIDTH {1} \
    CONFIG.C_PROBE_OUT15_WIDTH {16} \
    CONFIG.C_PROBE_OUT16_WIDTH {16} \
    CONFIG.C_PROBE_OUT17_WIDTH {16} \
    CONFIG.C_PROBE_OUT18_WIDTH {32} \
    CONFIG.C_PROBE_OUT19_WIDTH {32} \
    CONFIG.C_PROBE_OUT20_WIDTH {32} \
    CONFIG.C_PROBE_OUT21_WIDTH {48} \
    CONFIG.C_PROBE_OUT22_WIDTH {8} \
    CONFIG.C_PROBE_OUT23_WIDTH {32} \
] [get_ips vio_mm]
generate_target all [get_ips vio_mm]

# probe -> net, for reference
#   probe_in0   st_done [1]
#   probe_in1   st_stream_cycles [32]
#   probe_in2   st_fills [32]
#   probe_in3   st_msgs [32]
#   probe_in4   st_matched [32]
#   probe_in5   st_bid_px [32]
#   probe_in6   st_ask_px [32]
#   probe_in7   st_fair [32]
#   probe_in8   st_delta_now [32]
#   probe_in9   st_inv [16]
#   probe_in10  st_stock_pos [32]
#   probe_in11  st_opt_pos_risk [32]
#   probe_in12  st_stk_pos_risk [32]
#   probe_in13  st_n_acc [32]
#   probe_in14  st_n_rej [32]
#   probe_in15  st_rej_seen [6]
#   probe_in16  st_n_miss [32]
#   probe_in17  st_n_collide [32]
#   probe_in18  st_n_dropped [32]
#   probe_in19  st_n_pend [32]
#   probe_in20  st_hash [32]
#   probe_in21  st_lat_min [32]
#   probe_in22  st_lat_max [32]
#   probe_in23  st_lat_sum [48]
#   probe_in24  st_lat_count [32]
#   probe_in25  st_trades [32]
#   probe_in26  st_ticks [32]
#   probe_out0  ctl_start [1]
#   probe_out1  ctl_nbytes [32]
#   probe_out2  ctl_symbol [64]
#   probe_out3  ctl_locate [16]
#   probe_out4  ctl_s_ref [32]
#   probe_out5  ctl_c_ref [32]
#   probe_out6  ctl_delta [32]
#   probe_out7  ctl_gamma [32]
#   probe_out8  ctl_enable [1]
#   probe_out9  ctl_half_spread [32]
#   probe_out10 ctl_skew [32]
#   probe_out11 ctl_quote_size [16]
#   probe_out12 ctl_max_inv [16]
#   probe_out13 ctl_hedge_thresh [32]
#   probe_out14 ctl_kill [1]
#   probe_out15 ctl_max_qty_opt [16]
#   probe_out16 ctl_max_qty_stk [16]
#   probe_out17 ctl_max_pos_opt [16]
#   probe_out18 ctl_max_pos_stk [32]
#   probe_out19 ctl_band_opt [32]
#   probe_out20 ctl_band_stk [32]
#   probe_out21 ctl_max_notional [48]
#   probe_out22 ctl_burst [8]
#   probe_out23 ctl_refill [32]
