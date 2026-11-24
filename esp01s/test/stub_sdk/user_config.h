/* mbedTLS on the PC with the module's settings: software AES and SHA, /dev/urandom, 32-bit limbs as on the module */
#undef MBEDTLS_AES_ALT
#undef MBEDTLS_SHA1_ALT
#undef MBEDTLS_SHA256_ALT
#undef MBEDTLS_SHA512_ALT
#undef MBEDTLS_ARC4_ALT
#undef MBEDTLS_MD5_ALT
#undef MBEDTLS_BASE64_ALT
#undef MBEDTLS_ENTROPY_HARDWARE_ALT
#undef MBEDTLS_NO_PLATFORM_ENTROPY
#undef MBEDTLS_HAVE_ASM
#undef MBEDTLS_AESNI_C
#undef MBEDTLS_PADLOCK_C
#define MBEDTLS_HAVE_INT32
