/*
 * Standard Webhooks v1 signature in plain ES5, with no host crypto: HMAC-SHA256 and base64
 * over the UTF-8 bytes of the body. YouTrack's workflow sandbox offers no crypto module
 * that could be confirmed (NOT ESTABLISHED), so the rule carries its own. Checked
 * against the Python reference and the spec vector by
 * archon_forge/tests/inbound/test_inbound_youtrack_rule.py (run under node).
 * Signed text: <id>.<timestamp>.<body>. Header value: v1,<base64>.
 */
/* eslint-disable */
var K = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1,
  0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
  0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
  0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
  0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
  0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
  0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
  0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
  0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

function utf8Bytes(text) {
  var bytes = [];
  for (var i = 0; i < text.length; i++) {
    var code = text.charCodeAt(i);
    if (code >= 0xd800 && code < 0xdc00 && i + 1 < text.length) {
      var low = text.charCodeAt(i + 1);
      if (low >= 0xdc00 && low < 0xe000) {
        code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
        i++;
      }
    }
    if (code < 0x80) bytes.push(code);
    else if (code < 0x800) bytes.push(0xc0 | (code >> 6), 0x80 | (code & 63));
    else if (code < 0x10000)
      bytes.push(
        0xe0 | (code >> 12),
        0x80 | ((code >> 6) & 63),
        0x80 | (code & 63),
      );
    else
      bytes.push(
        0xf0 | (code >> 18),
        0x80 | ((code >> 12) & 63),
        0x80 | ((code >> 6) & 63),
        0x80 | (code & 63),
      );
  }
  return bytes;
}

function rotr(x, n) {
  return (x >>> n) | (x << (32 - n));
}

function sha256(bytes) {
  var h = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c,
    0x1f83d9ab, 0x5be0cd19,
  ];
  var data = bytes.slice();
  var bitLength = bytes.length * 8;
  data.push(0x80);
  while (data.length % 64 !== 56) data.push(0);
  var high = Math.floor(bitLength / 0x100000000);
  var lowBits = bitLength >>> 0;
  data.push(
    (high >>> 24) & 255,
    (high >>> 16) & 255,
    (high >>> 8) & 255,
    high & 255,
  );
  data.push(
    (lowBits >>> 24) & 255,
    (lowBits >>> 16) & 255,
    (lowBits >>> 8) & 255,
    lowBits & 255,
  );
  for (var offset = 0; offset < data.length; offset += 64) {
    var w = [];
    for (var t = 0; t < 16; t++) {
      var j = offset + t * 4;
      w[t] =
        (data[j] << 24) |
        (data[j + 1] << 16) |
        (data[j + 2] << 8) |
        data[j + 3] |
        0;
    }
    for (t = 16; t < 64; t++) {
      var s0 = rotr(w[t - 15], 7) ^ rotr(w[t - 15], 18) ^ (w[t - 15] >>> 3);
      var s1 = rotr(w[t - 2], 17) ^ rotr(w[t - 2], 19) ^ (w[t - 2] >>> 10);
      w[t] = (w[t - 16] + s0 + w[t - 7] + s1) | 0;
    }
    var a = h[0],
      b = h[1],
      c = h[2],
      d = h[3],
      e = h[4],
      f = h[5],
      g = h[6],
      hh = h[7];
    for (t = 0; t < 64; t++) {
      var S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      var ch = (e & f) ^ (~e & g);
      var t1 = (hh + S1 + ch + K[t] + w[t]) | 0;
      var S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      var maj = (a & b) ^ (a & c) ^ (b & c);
      var t2 = (S0 + maj) | 0;
      hh = g;
      g = f;
      f = e;
      e = (d + t1) | 0;
      d = c;
      c = b;
      b = a;
      a = (t1 + t2) | 0;
    }
    h[0] = (h[0] + a) | 0;
    h[1] = (h[1] + b) | 0;
    h[2] = (h[2] + c) | 0;
    h[3] = (h[3] + d) | 0;
    h[4] = (h[4] + e) | 0;
    h[5] = (h[5] + f) | 0;
    h[6] = (h[6] + g) | 0;
    h[7] = (h[7] + hh) | 0;
  }
  var out = [];
  for (var i = 0; i < 8; i++)
    out.push(
      (h[i] >>> 24) & 255,
      (h[i] >>> 16) & 255,
      (h[i] >>> 8) & 255,
      h[i] & 255,
    );
  return out;
}

function hmacSha256(key, message) {
  if (key.length > 64) key = sha256(key);
  var inner = [],
    outer = [];
  for (var i = 0; i < 64; i++) {
    var k = i < key.length ? key[i] : 0;
    inner.push(k ^ 0x36);
    outer.push(k ^ 0x5c);
  }
  return sha256(outer.concat(sha256(inner.concat(message))));
}

var ALPHABET =
  'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';

function base64Encode(bytes) {
  var out = '';
  for (var i = 0; i < bytes.length; i += 3) {
    var n = (bytes[i] << 16) | ((bytes[i + 1] || 0) << 8) | (bytes[i + 2] || 0);
    out += ALPHABET.charAt((n >> 18) & 63) + ALPHABET.charAt((n >> 12) & 63);
    out += i + 1 < bytes.length ? ALPHABET.charAt((n >> 6) & 63) : '=';
    out += i + 2 < bytes.length ? ALPHABET.charAt(n & 63) : '=';
  }
  return out;
}

function base64Decode(text) {
  if (
    !/^[A-Za-z0-9+\/]*={0,2}$/.test(text) ||
    text.length % 4 !== 0 ||
    text.length === 0
  )
    throw new Error(
      'the signing secret must be whsec_ followed by canonical base64',
    );
  var bytes = [];
  for (var i = 0; i < text.length; i += 4) {
    var n = 0,
      pad = 0;
    for (var j = 0; j < 4; j++) {
      var ch = text.charAt(i + j);
      if (ch === '=') {
        pad++;
        n = n << 6;
      } else n = (n << 6) | ALPHABET.indexOf(ch);
    }
    bytes.push((n >> 16) & 255);
    if (pad < 2) bytes.push((n >> 8) & 255);
    if (pad < 1) bytes.push(n & 255);
  }
  if (base64Encode(bytes) !== text)
    throw new Error(
      'the signing secret must be whsec_ followed by canonical base64',
    );
  return bytes;
}

function sign(secret, id, timestamp, body) {
  if (typeof secret !== 'string' || secret.indexOf('whsec_') !== 0)
    throw new Error(
      'the signing secret must be whsec_ followed by canonical base64',
    );
  var key = base64Decode(secret.slice(6));
  var signed = utf8Bytes(id + '.' + timestamp + '.' + body);
  return 'v1,' + base64Encode(hmacSha256(key, signed));
}

exports.sign = sign;
