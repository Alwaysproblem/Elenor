/* cn_sha256.h — minimal self-contained SHA-256 for CN C ABI extensions.
 *
 * FIPS 180-4, little-endian host assumption documented below. No external
 * dependency: the receiver of a negotiated extension must be able to verify a
 * digest against bytes it was handed without linking a crypto library into
 * the Verilator build. Every digest this produces is cross-checked against
 * Python hashlib by the extension's tests/evidence driver and by the sealed
 * known vector in protocol/cu_setup_v1.json; the C side is never the sole
 * authority for a published digest.
 *
 * Usage:
 *   CnSha256 ctx;
 *   cn_sha256_init(&ctx);
 *   cn_sha256_update(&ctx, data, len);   // any number of times
 *   uint8_t out[32];
 *   cn_sha256_final(&ctx, out);
 */

#ifndef CN_SHA256_H_
#define CN_SHA256_H_

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

struct CnSha256 {
  uint32_t state[8];
  uint64_t total_len;
  uint8_t buf[64];
  size_t buf_len;
};

static void cn_sha256_init(struct CnSha256* ctx) {
  ctx->state[0] = 0x6a09e667u;
  ctx->state[1] = 0xbb67ae85u;
  ctx->state[2] = 0x3c6ef372u;
  ctx->state[3] = 0xa54ff53au;
  ctx->state[4] = 0x510e527fu;
  ctx->state[5] = 0x9b05688cu;
  ctx->state[6] = 0x1f83d9abu;
  ctx->state[7] = 0x5be0cd19u;
  ctx->total_len = 0;
  ctx->buf_len = 0;
}

static uint32_t cn_sha256_rotr(uint32_t x, uint32_t n) {
  return (x >> n) | (x << (32u - n));
}

static void cn_sha256_block(struct CnSha256* ctx, const uint8_t p[64]) {
  static const uint32_t k[64] = {
      0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu,
      0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u, 0xd807aa98u, 0x12835b01u,
      0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u,
      0xc19bf174u, 0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu,
      0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau, 0x983e5152u,
      0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u,
      0x06ca6351u, 0x14292967u, 0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu,
      0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
      0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u,
      0xd6990624u, 0xf40e3585u, 0x106aa070u, 0x19a4c116u, 0x1e376c08u,
      0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu,
      0x682e6ff3u, 0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
      0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u};
  uint32_t w[64];
  for (uint32_t i = 0; i < 16u; ++i) {
    w[i] = ((uint32_t)p[i * 4u] << 24) | ((uint32_t)p[i * 4u + 1u] << 16) |
           ((uint32_t)p[i * 4u + 2u] << 8) | (uint32_t)p[i * 4u + 3u];
  }
  for (uint32_t i = 16u; i < 64u; ++i) {
    const uint32_t s0 = cn_sha256_rotr(w[i - 15u], 7u) ^
                        cn_sha256_rotr(w[i - 15u], 18u) ^ (w[i - 15u] >> 3);
    const uint32_t s1 = cn_sha256_rotr(w[i - 2u], 17u) ^
                        cn_sha256_rotr(w[i - 2u], 19u) ^ (w[i - 2u] >> 10);
    w[i] = w[i - 16u] + s0 + w[i - 7u] + s1;
  }
  uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2],
           d = ctx->state[3], e = ctx->state[4], f = ctx->state[5],
           g = ctx->state[6], h = ctx->state[7];
  for (uint32_t i = 0; i < 64u; ++i) {
    const uint32_t s1 =
        cn_sha256_rotr(e, 6u) ^ cn_sha256_rotr(e, 11u) ^ cn_sha256_rotr(e, 25u);
    const uint32_t ch = (e & f) ^ ((~e) & g);
    const uint32_t t1 = h + s1 + ch + k[i] + w[i];
    const uint32_t s0 =
        cn_sha256_rotr(a, 2u) ^ cn_sha256_rotr(a, 13u) ^ cn_sha256_rotr(a, 22u);
    const uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
    const uint32_t t2 = s0 + maj;
    h = g;
    g = f;
    f = e;
    e = d + t1;
    d = c;
    c = b;
    b = a;
    a = t1 + t2;
  }
  ctx->state[0] += a;
  ctx->state[1] += b;
  ctx->state[2] += c;
  ctx->state[3] += d;
  ctx->state[4] += e;
  ctx->state[5] += f;
  ctx->state[6] += g;
  ctx->state[7] += h;
}

static void cn_sha256_update(struct CnSha256* ctx, const void* data,
                             size_t len) {
  const uint8_t* p = (const uint8_t*)data;
  ctx->total_len += (uint64_t)len;
  while (len > 0u) {
    const size_t take = (64u - ctx->buf_len < len) ? (64u - ctx->buf_len) : len;
    for (size_t i = 0; i < take; ++i) {
      ctx->buf[ctx->buf_len + i] = p[i];
    }
    ctx->buf_len += take;
    p += take;
    len -= take;
    if (ctx->buf_len == 64u) {
      cn_sha256_block(ctx, ctx->buf);
      ctx->buf_len = 0;
    }
  }
}

static void cn_sha256_final(const struct CnSha256* ctx, uint8_t out[32]) {
  struct CnSha256 tmp = *ctx;
  const uint64_t bits = tmp.total_len * 8u;
  uint8_t pad = 0x80u;
  cn_sha256_update(&tmp, &pad, 1u);
  pad = 0x00u;
  while (tmp.buf_len != 56u) {
    cn_sha256_update(&tmp, &pad, 1u);
  }
  uint8_t len_bytes[8];
  for (uint32_t i = 0; i < 8u; ++i) {
    len_bytes[i] = (uint8_t)(bits >> (56u - 8u * i));
  }
  cn_sha256_update(&tmp, len_bytes, 8u);
  for (uint32_t i = 0; i < 8u; ++i) {
    out[i * 4u] = (uint8_t)(tmp.state[i] >> 24);
    out[i * 4u + 1u] = (uint8_t)(tmp.state[i] >> 16);
    out[i * 4u + 2u] = (uint8_t)(tmp.state[i] >> 8);
    out[i * 4u + 3u] = (uint8_t)tmp.state[i];
  }
}

static void cn_sha256(const void* data, size_t len, uint8_t out[32]) {
  struct CnSha256 ctx;
  cn_sha256_init(&ctx);
  cn_sha256_update(&ctx, data, len);
  cn_sha256_final(&ctx, out);
}

#ifdef __cplusplus
} /* extern "C" */
#endif

#endif /* CN_SHA256_H_ */
