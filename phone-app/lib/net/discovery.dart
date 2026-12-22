import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart';
import 'package:network_info_plus/network_info_plus.dart';

import 'pair_code.dart' show isPinFp;
import 'pc_store.dart' show hostForUrl;

/// A GodGPT server that answered a discovery probe (protocol v1.1).
class DiscoveredServer {
  const DiscoveredServer({
    required this.id,
    required this.name,
    required this.ip,
    required this.port,
    required this.scheme,
    this.fp = '',
    this.fallback = false,
  });

  final String id;
  final String name;
  final String ip;
  final int port; // LAN pairing port (default 8723)
  final String scheme; // v1.1: must be 'https'
  final String fp; // sha256 hex of the server cert
  /// True for an 'addr:ip:port' entry made up because no beacon replied
  /// (fp taken from the TLS handshake; the H2 code check still applies).
  final bool fallback;

  bool get isHttps => scheme == 'https';
  String get address => '${hostForUrl(ip)}:$port';

  /// v1.1 acceptance rule: https with a 64-lowercase-hex fingerprint.
  bool get acceptable => isHttps && isPinFp(fp);
}

/// UDP broadcast discovery on port 8721.
class Discovery {
  Discovery._();
  static final Discovery instance = Discovery._();

  static const int discoveryPort = 8721;

  /// Default LAN pairing (HTTPS) port of a GodGPT PC.
  static const int defaultPairPort = 8723;

  /// The server ignores datagrams under 256 bytes (anti-amplification), so
  /// the probe is padded to at least this many UTF-8 bytes.
  static const int minProbeBytes = 300;

  static final List<int> _probe = buildProbe();

  /// {'t':'discover','v':1,'pad':'x...'} padded to >= [minProbeBytes].
  static List<int> buildProbe() {
    Map<String, Object> msg(String pad) => {'t': 'discover', 'v': 1, 'pad': pad};
    final base = utf8.encode(jsonEncode(msg(''))).length;
    final missing = minProbeBytes - base;
    return utf8.encode(jsonEncode(msg('x' * (missing > 0 ? missing : 0))));
  }

  final StreamController<DiscoveredServer> _found =
      StreamController<DiscoveredServer>.broadcast();

  /// Every acceptable reply (deduped per scan) as it arrives.
  Stream<DiscoveredServer> get found => _found.stream;

  List<DiscoveredServer> _last = const [];
  List<DiscoveredServer> _rejected = const [];

  /// Acceptable replies of the most recent completed broadcast scan.
  List<DiscoveredServer> get lastScan => _last;

  /// Well-formed replies of the last scan that were refused (not https or no
  /// valid fp). Used to flag a paired PC 'Needs re-pair' (L8, no downgrade).
  List<DiscoveredServer> get lastRejected => _rejected;

  /// Broadcast to 255.255.255.255 and the Wi-Fi subnet broadcast, collect
  /// replies for [window]. Returns only acceptable replies.
  Future<List<DiscoveredServer>> scan(
      [Duration window = const Duration(seconds: 2)]) async {
    final targets = <InternetAddress>[InternetAddress('255.255.255.255')];
    final subnet = await subnetBroadcast();
    if (subnet != null && subnet.address != '255.255.255.255') {
      targets.add(subnet);
    }
    final res = await _probeTargets(targets, window);
    _last = List.unmodifiable(res.where((s) => s.acceptable));
    _rejected = List.unmodifiable(res.where((s) => !s.acceptable));
    return _last;
  }

  /// 'Add by address': unicast probe to ip:8721. If no acceptable beacon
  /// replies (UDP blocked), pins the certificate that https://ip:[port]
  /// presents and returns an 'addr:ip:port' entry; null if that fails too.
  Future<DiscoveredServer?> probeAddress(String host,
      [int port = defaultPairPort,
      Duration window = const Duration(seconds: 2)]) async {
    InternetAddress? target = InternetAddress.tryParse(host);
    if (target == null) {
      try {
        final r = await InternetAddress.lookup(host)
            .timeout(const Duration(seconds: 3));
        if (r.isNotEmpty) target = r.first;
      } catch (e) {
        debugPrint('discovery: lookup $host failed: $e');
      }
    }
    if (target != null) {
      final res = (await _probeTargets([target], window))
          .where((s) => s.acceptable)
          .toList();
      for (final s in res) {
        if (s.ip == target.address) return s;
      }
      if (res.isNotEmpty) return res.first;
    }
    final ip = target?.address ?? host;
    final fp = await fetchCertFp(ip, port);
    if (fp == null) return null;
    return DiscoveredServer(
      id: 'addr:$ip:$port',
      name: '$ip:$port',
      ip: ip,
      port: port,
      scheme: 'https',
      fp: fp,
      fallback: true,
    );
  }

  /// sha256 (lowercase hex) of the certificate [host]:[port] presents, or null.
  /// No trusted roots, so every cert reaches onBadCertificate; the handshake
  /// is then aborted (nothing is sent).
  static Future<String?> fetchCertFp(String host, int port,
      {Duration timeout = const Duration(seconds: 3)}) async {
    String? fp;
    SecureSocket? sock;
    try {
      sock = await SecureSocket.connect(
        host,
        port,
        context: SecurityContext(withTrustedRoots: false),
        timeout: timeout,
        onBadCertificate: (X509Certificate c) {
          fp = sha256.convert(c.der).toString();
          return false;
        },
      );
    } catch (e) {
      if (fp == null) debugPrint('discovery: TLS probe $host:$port: $e');
    } finally {
      sock?.destroy();
    }
    return fp;
  }

  Future<InternetAddress?> subnetBroadcast() async {
    try {
      final b = await NetworkInfo().getWifiBroadcast();
      if (b == null) return null;
      return InternetAddress.tryParse(b.replaceAll('/', '').trim());
    } catch (e) {
      debugPrint('discovery: no subnet broadcast: $e');
      return null;
    }
  }

  Future<List<DiscoveredServer>> _probeTargets(
      List<InternetAddress> targets, Duration window) async {
    final byId = <String, DiscoveredServer>{};
    RawDatagramSocket? socket;
    StreamSubscription<RawSocketEvent>? sub;
    Timer? resend;
    try {
      final s = socket = await RawDatagramSocket.bind(InternetAddress.anyIPv4, 0);
      s.broadcastEnabled = true;
      sub = s.listen((event) {
        if (event != RawSocketEvent.read) return;
        for (var d = s.receive(); d != null; d = s.receive()) {
          final server = parseReply(d.data, d.address.address);
          if (server == null) continue;
          final prev = byId[server.id];
          // An acceptable reply wins over a refused one with the same id.
          if (prev != null && (prev.acceptable || !server.acceptable)) continue;
          byId[server.id] = server;
          if (server.acceptable) _found.add(server);
        }
      });
      void sendAll() {
        for (final t in targets) {
          try {
            s.send(_probe, t, discoveryPort);
          } catch (e) {
            debugPrint('discovery: send to ${t.address} failed: $e');
          }
        }
      }

      sendAll();
      // One resend: broadcast over Wi-Fi is lossy.
      resend = Timer(const Duration(milliseconds: 600), sendAll);
      await Future<void>.delayed(window);
    } catch (e) {
      debugPrint('discovery: $e');
    } finally {
      resend?.cancel();
      await sub?.cancel();
      socket?.close();
    }
    return byId.values.toList();
  }

  /// Parses a well-formed GodGPT reply (acceptable or not); null if not ours.
  static DiscoveredServer? parseReply(List<int> data, String ip) {
    try {
      final j = jsonDecode(utf8.decode(data));
      if (j is! Map || j['t'] != 'godgpt' || j['v'] != 1) return null;
      final id = j['id'];
      final port = j['port'];
      if (id is! String || id.isEmpty || port is! num) return null;
      final name = j['name'];
      final fp = j['fp'];
      final scheme = j['scheme'];
      return DiscoveredServer(
        id: id,
        name: name is String && name.trim().isNotEmpty ? name.trim() : ip,
        ip: ip,
        port: port.toInt(),
        scheme: scheme is String ? scheme : 'http',
        fp: fp is String ? fp : '',
      );
    } catch (_) {
      return null; // not ours
    }
  }
}
