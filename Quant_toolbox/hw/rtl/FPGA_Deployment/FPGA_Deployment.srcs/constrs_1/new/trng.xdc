# Ring oscillators in the TRNG are intentional combinational loops
set_property ALLOW_COMBINATORIAL_LOOPS TRUE [get_nets -hierarchical -filter {NAME =~ "trng_i/rings*.ro_i/node*"}]