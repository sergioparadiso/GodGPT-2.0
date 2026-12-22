import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';

import 'pair_code.dart' show isPinFp;
import 'pc_store.dart';

const Duration kHttpTimeout = Duration(seconds: 5);

/// v1.1: all phone->PC traffic is HTTPS with a pinned cert fingerprint.
/// Thrown before any connection is opened to a PC without both (L8).
class InsecurePcException implements Exception {
  const InsecurePcException(this.message);
  final String message;
  @override
  String toString() => message;
}

String normalizeFp(String fp) =>
    fp.replaceAll(':', '').replaceAll(' ', '').toLowerCase();

/// True if sha256(der) equals the pinned fingerprint (case/colon-insensitive).
bool certMatchesFp(List<int> der, String fp) {
  final want = normalizeFp(fp);
  if (want.isEmpty) return false;
  return sha256.convert(der).toString() == want;
}

class ApiException implements Exception {
  ApiException(this.status, this.message);
  final int status;
  final String message;
  bool get unauthorized => status == 401;
  @override
  String toString() => 'HTTP $status${message.isEmpty ? '' : ': $message'}';
}

/// Minimal JSON client for one GodGPT PC (dart:io, 5 s timeouts, cert pinning).
class ApiClient {
  ApiClient({
    required this.scheme,
    required this.ip,
    required this.port,
    this.fp = '',
    this.token,
  });

  factory ApiClient.forPc(PairedPc pc) => ApiClient(
        scheme: pc.scheme,
        ip: pc.ip,
        port: pc.port,
        fp: pc.fp,
        token: pc.token.isEmpty ? null : pc.token,
      );

  final String scheme;
  final String ip;
  final int port;
  final String fp;
  final String? token;

  Uri uri(String path) => Uri(scheme: scheme, host: ip, port: port, path: path);

  Future<dynamic> getJson(String path) => _send('GET', path);

  Future<dynamic> postJson(String path, Object? body, {bool auth = true}) =>
      _send('POST', path, body: body, auth: auth);

  Future<dynamic> _send(String method, String path,
      {Object? body, bool auth = true}) async {
    if (scheme != 'https' || !isPinFp(normalizeFp(fp))) {
      throw const InsecurePcException(
          'Refusing to contact the PC: not HTTPS with a pinned certificate. '
          'Re-pair it.');
    }
    // No trusted roots: every cert (even a CA-signed one) goes through the
    // callback, so the pin is always enforced.
    final client = HttpClient(context: SecurityContext(withTrustedRoots: false))
      ..connectionTimeout = kHttpTimeout
      ..badCertificateCallback =
          (X509Certificate cert, String host, int p) => certMatchesFp(cert.der, fp);
    try {
      return await _do(client, method, path, body, auth).timeout(kHttpTimeout);
    } finally {
      client.close(force: true);
    }
  }

  Future<dynamic> _do(HttpClient client, String method, String path,
      Object? body, bool auth) async {
    final req = await client.openUrl(method, uri(path));
    req.headers.set(HttpHeaders.acceptHeader, 'application/json');
    final t = token;
    if (auth && t != null) {
      req.headers.set(HttpHeaders.authorizationHeader, 'Bearer $t');
    }
    if (body != null) {
      final bytes = utf8.encode(jsonEncode(body));
      req.headers.contentType = ContentType.json;
      req.contentLength = bytes.length;
      req.add(bytes);
    }
    final res = await req.close();
    final text = await res.transform(utf8.decoder).join();
    if (res.statusCode >= 400) {
      throw ApiException(
          res.statusCode, text.length > 200 ? text.substring(0, 200) : text);
    }
    if (text.trim().isEmpty) return null;
    try {
      return jsonDecode(text);
    } catch (_) {
      return text;
    }
  }
}
