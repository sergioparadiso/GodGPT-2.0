import 'dart:convert';
import 'dart:math';

import 'package:device_info_plus/device_info_plus.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api_client.dart' show normalizeFp;
import 'pair_code.dart' show isPinFp;

/// Formats an IP for a URL authority (IPv6 gets brackets).
String hostForUrl(String ip) => ip.contains(':') ? '[$ip]' : ip;

/// A GodGPT PC this phone has paired with.
class PairedPc {
  PairedPc({
    required this.id,
    required this.name,
    required this.ip,
    required this.port,
    required this.scheme,
    required this.token,
    this.fp = '',
    this.unpaired = false,
    this.repairReason = '',
  });

  final String id;
  String name; // local display name (rename is local only)
  String ip;
  int port;
  String scheme; // v1.1: must be 'https'
  String fp; // sha256 hex of the server cert pinned at pairing
  String token; // never written to SharedPreferences (M5)
  bool unpaired; // the PC revoked us (401); token no longer used
  /// Set when rediscovery refused the PC (downgrade / cert change, L8).
  String repairReason;

  bool get isHttps => scheme == 'https';
  String get address => '${hostForUrl(ip)}:$port';

  /// Cannot be used until it is paired again (but was not revoked).
  bool get needsRepair => !unpaired && whyRepair.isNotEmpty;

  /// Paired, https, pinned and holding a token: safe to contact.
  bool get usable => !unpaired && whyRepair.isEmpty;

  /// Why this PC needs a re-pair, '' if it does not.
  String get whyRepair {
    if (repairReason.isNotEmpty) return repairReason;
    if (!isHttps) return 'Paired over plain HTTP (old protocol).';
    if (!isPinFp(normalizeFp(fp))) return 'No pinned certificate.';
    if (token.isEmpty) {
      return 'Pairing token not kept (secure storage unavailable).';
    }
    return '';
  }

  /// Metadata only: the token is deliberately not part of the JSON.
  Map<String, dynamic> toJson() => {
        'id': id,
        'name': name,
        'ip': ip,
        'port': port,
        'scheme': scheme,
        'fp': fp,
        'unpaired': unpaired,
        'repair_reason': repairReason,
      };

  /// Also reads 'token' from legacy (v1) stored lists for migration.
  factory PairedPc.fromJson(Map<String, dynamic> j) => PairedPc(
        id: j['id'] as String? ?? '',
        name: j['name'] as String? ?? 'PC',
        ip: j['ip'] as String? ?? '',
        port: (j['port'] as num?)?.toInt() ?? 0,
        scheme: j['scheme'] == 'https' ? 'https' : 'http',
        fp: j['fp'] as String? ?? '',
        token: j['token'] as String? ?? '',
        unpaired: j['unpaired'] as bool? ?? false,
        repairReason: j['repair_reason'] as String? ?? '',
      );
}

enum AddressUpdate { unchanged, moved, refused }

/// L8: what to do with a rediscovered paired PC. Discovery is
/// unauthenticated, so only ip/port may move; a reply that is not https, has
/// no valid fp, or a different fp is refused (no silent downgrade / re-pin).
AddressUpdate decideAddressUpdate(PairedPc pc,
    {required String ip,
    required int port,
    required String scheme,
    required String fp}) {
  if (scheme != 'https' ||
      !isPinFp(fp) ||
      !pc.isHttps ||
      fp != normalizeFp(pc.fp)) {
    return AddressUpdate.refused;
  }
  if (pc.ip == ip && pc.port == port) return AddressUpdate.unchanged;
  return AddressUpdate.moved;
}

/// Paired PCs and app settings.
/// M5: tokens live only in secure storage (or, if it is unavailable, only in
/// memory -> re-pair on next launch). PC metadata lives in SharedPreferences.
class PcStore extends ChangeNotifier {
  PcStore._();
  static final PcStore instance = PcStore._();

  static const _kPcsMeta = 'paired_pcs_meta'; // prefs: metadata, no tokens
  static const _kTokens = 'pc_tokens'; // secure: {id: token}
  static const _kLegacySecure = 'paired_pcs'; // v1 secure list incl. tokens
  static const _kLegacyPrefs = 'paired_pcs_fallback'; // v1 prefs list incl. tokens
  static const _kDeviceName = 'device_name';
  static const _kDeviceId = 'device_id';
  static const _kAutoOpen = 'auto_open';

  final FlutterSecureStorage _secure = const FlutterSecureStorage();
  SharedPreferences? _prefs;
  bool _secureFailed = false;
  bool _dropLegacySecure = false;
  bool _loaded = false;

  final List<PairedPc> _pcs = [];
  List<PairedPc> get pcs => List.unmodifiable(_pcs);

  String deviceId = '';
  String deviceName = 'Android phone';
  bool autoOpen = true;

  /// True when tokens cannot be persisted this session.
  bool get tokensInMemoryOnly => _secureFailed;

  Future<void> load() async {
    if (_loaded) return;
    _loaded = true;
    final prefs = _prefs = await SharedPreferences.getInstance();

    deviceId = prefs.getString(_kDeviceId) ?? '';
    if (deviceId.isEmpty) {
      deviceId = _uuidV4();
      await prefs.setString(_kDeviceId, deviceId);
    }
    autoOpen = prefs.getBool(_kAutoOpen) ?? true;
    final storedName = prefs.getString(_kDeviceName);
    deviceName = (storedName != null && storedName.trim().isNotEmpty)
        ? storedName
        : await _defaultDeviceName();

    var tokens = <String, String>{};
    var legacySecure = <PairedPc>[];
    try {
      tokens = _decodeTokens(await _secure.read(key: _kTokens));
      legacySecure = _decodeList(await _secure.read(key: _kLegacySecure));
      _dropLegacySecure = legacySecure.isNotEmpty;
    } catch (e) {
      debugPrint('PcStore: secure storage unavailable, tokens kept in memory '
          'only: $e');
      _secureFailed = true;
    }
    // M5 migration: v1 stored the full list (tokens included) in prefs when
    // secure storage failed. Read it once, then delete it.
    final legacyPrefs = _decodeList(prefs.getString(_kLegacyPrefs));
    final hadLegacyPrefs = prefs.containsKey(_kLegacyPrefs);
    final metas = _decodeList(prefs.getString(_kPcsMeta));

    final all = <String, PairedPc>{};
    for (final p in [...legacyPrefs, ...legacySecure, ...metas]) {
      final prev = all[p.id];
      if (p.token.isEmpty && prev != null) p.token = prev.token;
      all[p.id] = p;
    }
    for (final p in all.values) {
      final t = tokens[p.id];
      if (t != null && t.isNotEmpty && !p.unpaired) p.token = t;
    }
    _pcs
      ..clear()
      ..addAll(all.values);

    if (hadLegacyPrefs) await prefs.remove(_kLegacyPrefs);
    if (hadLegacyPrefs || _dropLegacySecure) {
      await _save(); // rewrite in the v1.1 layout
    } else {
      notifyListeners();
    }
  }

  static List<PairedPc> _decodeList(String? raw) {
    if (raw == null || raw.isEmpty) return [];
    try {
      return (jsonDecode(raw) as List<dynamic>)
          .whereType<Map<String, dynamic>>()
          .map(PairedPc.fromJson)
          .where((p) => p.id.isNotEmpty)
          .toList();
    } catch (e) {
      debugPrint('PcStore: bad stored PC list: $e');
      return [];
    }
  }

  static Map<String, String> _decodeTokens(String? raw) {
    if (raw == null || raw.isEmpty) return {};
    try {
      final m = jsonDecode(raw) as Map<String, dynamic>;
      return {
        for (final e in m.entries)
          if (e.value is String) e.key: e.value as String,
      };
    } catch (e) {
      debugPrint('PcStore: bad stored tokens: $e');
      return {};
    }
  }

  PairedPc? byId(String id) {
    for (final p in _pcs) {
      if (p.id == id) return p;
    }
    return null;
  }

  Future<void> upsert(PairedPc pc) async {
    final i = _pcs.indexWhere((p) => p.id == pc.id);
    if (i >= 0) {
      _pcs[i] = pc;
    } else {
      _pcs.add(pc);
    }
    await _save();
  }

  Future<void> remove(String id) async {
    final before = _pcs.length;
    _pcs.removeWhere((p) => p.id == id);
    if (_pcs.length != before) await _save();
  }

  Future<void> rename(String id, String name) async {
    final pc = byId(id);
    if (pc == null || name.trim().isEmpty) return;
    pc.name = name.trim();
    await _save();
  }

  /// The PC revoked this phone: keep the entry, flag it, drop the token.
  Future<void> markUnpaired(String id) async {
    final pc = byId(id);
    if (pc == null || pc.unpaired) return;
    pc.unpaired = true;
    pc.token = '';
    await _save();
  }

  /// Applies a discovery reply for a paired PC (see [decideAddressUpdate]).
  /// A refused reply marks the PC 'Needs re-pair'; it is never re-pinned or
  /// downgraded silently. Returns true if anything changed.
  Future<bool> updateAddress(String id,
      {required String ip,
      required int port,
      required String scheme,
      required String fp}) async {
    final pc = byId(id);
    if (pc == null || pc.unpaired) return false;
    switch (decideAddressUpdate(pc, ip: ip, port: port, scheme: scheme, fp: fp)) {
      case AddressUpdate.unchanged:
        return false;
      case AddressUpdate.moved:
        pc
          ..ip = ip
          ..port = port;
        await _save();
        return true;
      case AddressUpdate.refused:
        if (pc.repairReason.isNotEmpty) return false;
        pc.repairReason = scheme != 'https'
            ? 'The PC now answers without HTTPS; refused (no downgrade).'
            : 'The PC certificate changed; refused until you re-pair.';
        debugPrint('PcStore: ${pc.name}: ${pc.repairReason}');
        await _save();
        return true;
    }
  }

  Future<void> setDeviceName(String name) async {
    final n = name.trim();
    if (n.isEmpty || n == deviceName) return;
    deviceName = n;
    await _prefs?.setString(_kDeviceName, n);
    notifyListeners();
  }

  Future<void> setAutoOpen(bool v) async {
    autoOpen = v;
    await _prefs?.setBool(_kAutoOpen, v);
    notifyListeners();
  }

  Future<void> _save() async {
    await _prefs?.setString(
        _kPcsMeta, jsonEncode(_pcs.map((p) => p.toJson()).toList()));
    if (!_secureFailed) {
      try {
        await _secure.write(
            key: _kTokens,
            value: jsonEncode({
              for (final p in _pcs)
                if (p.token.isNotEmpty) p.id: p.token,
            }));
        if (_dropLegacySecure) {
          await _secure.delete(key: _kLegacySecure);
          _dropLegacySecure = false;
        }
      } catch (e) {
        // Tokens stay in memory only; next launch requires a re-pair.
        debugPrint('PcStore: secure storage write failed: $e');
        _secureFailed = true;
      }
    }
    notifyListeners();
  }

  static Future<String> _defaultDeviceName() async {
    try {
      final info = await DeviceInfoPlugin().androidInfo;
      final m = info.model.trim();
      if (m.isNotEmpty) return m;
    } catch (e) {
      debugPrint('PcStore: device_info failed: $e');
    }
    return 'Android phone';
  }

  static String _uuidV4() {
    final r = Random.secure();
    final b = List<int>.generate(16, (_) => r.nextInt(256));
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    final h = b.map((x) => x.toRadixString(16).padLeft(2, '0')).join();
    return '${h.substring(0, 8)}-${h.substring(8, 12)}-${h.substring(12, 16)}-'
        '${h.substring(16, 20)}-${h.substring(20)}';
  }
}
