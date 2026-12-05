set(COMPONENT_SRCS "main.c" "config.c" "uart_link.c" "relay.c" "logring.c" "status.c" "fetch.c" "feeds.c" "jstream.c"
                   "recenc.c" "credit.c" "tls_mem.c" "httpr.c" "https.c")
# the bitcoin build (HFT_FEED=btc esp01s/scripts/build.sh): Deribit's feeds, fetch.c's HFT_BTC
if(HFT_FEED STREQUAL "btc")
    list(APPEND COMPONENT_SRCS "feeds_btc.c")
endif()
set(COMPONENT_ADD_INCLUDEDIRS ".")
register_component()
if(HFT_FEED STREQUAL "btc")
    component_compile_definitions(HFT_BTC=1)
endif()
