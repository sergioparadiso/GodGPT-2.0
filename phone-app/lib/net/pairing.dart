import 'api_client.dart';
import 'discovery.dart';
import 'pair_code.dart';

enum PairStatus { pending, denied, expired, approved }

class PairTicket {
  const PairTicket({
    required this.pairId,
    required this.code,
    required this.serverCode,
    required this.claimSecret,
    required this.expiresIn,
  });
  final String pairId;

  /// The phone's OWN code: pairCode(nonce, pinned fp). This is what is shown.
  final String code;

  /// The 'code' the server returned (normalized to 6 digits).
  final String serverCode;

  /// Memory only, never persisted.
  final String claimSecret;
  final int expiresIn; // seconds

  /// False means the server computed its code over a different cert
  /// fingerprint (or nonce): possible interception, cancel the pairing.
  bool get codesMatch => code == serverCode;
}

class PairClaim {
  const PairClaim(this.status, {this.token, this.serverId, this.serverName});
  final PairStatus status;
  final String? token;
  final String? serverId;
  final String? serverName;
}

/// PAIR protocol v1.1: /api/pair/start {.., nonce} then poll /api/pair/claim
/// {pair_id, claim_secret} (no auth). HTTPS only, pinned to the beacon fp.
class Pairing {
  Pairing(this.server)
      : _api = ApiClient(
            scheme: server.scheme,
            ip: server.ip,
            port: server.port,
            fp: server.fp);

  final DiscoveredServer server;
  final ApiClient _api;

  Future<PairTicket> start(
      {required String deviceId, required String deviceName}) async {
    if (!server.acceptable) {
      throw const InsecurePcException(
          'This PC does not offer HTTPS with a certificate fingerprint '
          '(protocol v1.1). Update GodGPT on the PC.');
    }
    final nonce = newNonceHex();
    final r = await _api.postJson(
        '/api/pair/start',
        {
          'device_id': deviceId,
          'name': deviceName,
          'platform': 'android',
          'nonce': nonce,
        },
        auth: false);
    if (r is! Map ||
        r['pair_id'] == null ||
        r['code'] == null ||
        r['claim_secret'] is! String ||
        (r['claim_secret'] as String).isEmpty) {
      throw const FormatException('Unexpected reply from /api/pair/start');
    }
    return PairTicket(
      pairId: '${r['pair_id']}',
      code: pairCode(nonce, server.fp),
      serverCode: normalizeCode(r['code']),
      claimSecret: r['claim_secret'] as String,
      expiresIn: (r['expires_in'] as num?)?.toInt() ?? 120,
    );
  }

  /// Reads {status|state: pending|denied|expired|approved, token, server{id,name}}.
  /// HTTP 403 counts as denied, 404/410 as expired.
  Future<PairClaim> claim(String pairId, String claimSecret) async {
    dynamic r;
    try {
      r = await _api.postJson('/api/pair/claim',
          {'pair_id': pairId, 'claim_secret': claimSecret},
          auth: false);
    } on ApiException catch (e) {
      if (e.status == 403) return const PairClaim(PairStatus.denied);
      if (e.status == 404 || e.status == 410) {
        return const PairClaim(PairStatus.expired);
      }
      rethrow;
    }
    if (r is! Map) {
      throw const FormatException('Unexpected reply from /api/pair/claim');
    }
    final s = '${r['status'] ?? r['state'] ?? ''}'.toLowerCase();
    switch (s) {
      case 'approved':
        final token = r['token'];
        if (token is! String || token.isEmpty) {
          throw const FormatException('Approved without a token');
        }
        final srv = r['server'];
        return PairClaim(
          PairStatus.approved,
          token: token,
          serverId: srv is Map ? srv['id']?.toString() : null,
          serverName: srv is Map ? srv['name']?.toString() : null,
        );
      case 'denied':
        return const PairClaim(PairStatus.denied);
      case 'expired':
        return const PairClaim(PairStatus.expired);
      default:
        return const PairClaim(PairStatus.pending);
    }
  }
}
