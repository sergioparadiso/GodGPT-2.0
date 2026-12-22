/// PROTOCOL v1.1 pairing helpers. Pure Dart, no Flutter, so they are
/// unit-testable.
library;

import 'dart:convert';
import 'dart:math';

import 'package:crypto/crypto.dart';

final RegExp _pinFp = RegExp(r'^[0-9a-f]{64}$');

/// True if [fp] is a sha256 cert fingerprint as v1.1 sends it: exactly 64
/// lowercase hex chars.
bool isPinFp(String fp) => _pinFp.hasMatch(fp);

/// 16 random bytes (Random.secure) as 32 lowercase hex chars.
String newNonceHex([Random? rng]) {
  final r = rng ?? Random.secure();
  return List<int>.generate(16, (_) => r.nextInt(256))
      .map((b) => b.toRadixString(16).padLeft(2, '0'))
      .join();
}

List<int> hexToBytes(String hex) {
  if (hex.length.isOdd) throw FormatException('odd-length hex', hex);
  return [
    for (var i = 0; i < hex.length; i += 2)
      int.parse(hex.substring(i, i + 2), radix: 16),
  ];
}

/// H2 fingerprint-bound pairing code:
/// (first 4 bytes of HMAC-SHA256(key = nonce bytes, msg = ASCII fp hex) as a
/// big-endian uint32) % 1000000, zero-padded to 6 digits.
/// A man-in-the-middle presents a different cert, so the code the phone shows
/// differs from the one the PC shows.
String pairCode(String nonceHex, String fpHex) {
  final mac = Hmac(sha256, hexToBytes(nonceHex)).convert(ascii.encode(fpHex));
  final b = mac.bytes;
  final v = (b[0] << 24) | (b[1] << 16) | (b[2] << 8) | b[3];
  return (v % 1000000).toString().padLeft(6, '0');
}

/// Server codes may come back as a number; compare as 6-digit strings.
String normalizeCode(Object? code) {
  final s = '${code ?? ''}'.trim();
  return RegExp(r'^\d{1,6}$').hasMatch(s) ? s.padLeft(6, '0') : s;
}
