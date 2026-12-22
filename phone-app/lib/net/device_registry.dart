import 'dart:async';

import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:flutter/foundation.dart';

import '../llm/phone_llm.dart';
import 'api_client.dart';
import 'pc_store.dart';

/// REGISTRATION/HEARTBEAT: POST /api/devices/self to every paired PC.
///
/// Triggers: app start, connectivity change, PhoneLlm serving/ready/model
/// change (debounced; immediate when serving stops, so the PC gets llm:null),
/// every 60 s while serving, and explicit calls (after pairing, name change,
/// a PC coming back online).
class DeviceRegistry {
  DeviceRegistry._();
  static final DeviceRegistry instance = DeviceRegistry._();

  static const Duration _debounce = Duration(milliseconds: 1500);
  static const Duration _interval = Duration(seconds: 60);

  bool _started = false;
  bool? _lastServing;
  bool? _lastReady;
  String? _lastModel;
  Timer? _debounceTimer;
  Timer? _periodic;
  StreamSubscription<List<ConnectivityResult>>? _connSub;
  bool _busy = false;
  bool _again = false;

  /// Ids of PCs whose last heartbeat succeeded.
  final ValueNotifier<Set<String>> reachable = ValueNotifier(<String>{});

  void start() {
    if (_started) return;
    _started = true;
    final llm = PhoneLlm.instance;
    _lastServing = llm.serving;
    _lastReady = llm.ready;
    _lastModel = llm.modelName;
    llm.addListener(_onLlmChanged);
    _syncPeriodic();
    _connSub = Connectivity().onConnectivityChanged.listen((r) {
      if (r.any((c) => c != ConnectivityResult.none)) schedule();
    });
    unawaited(heartbeatAll());
  }

  void stop() {
    PhoneLlm.instance.removeListener(_onLlmChanged);
    _debounceTimer?.cancel();
    _periodic?.cancel();
    _periodic = null;
    unawaited(_connSub?.cancel());
    _started = false;
  }

  void _onLlmChanged() {
    final llm = PhoneLlm.instance;
    if (llm.serving == _lastServing &&
        llm.ready == _lastReady &&
        llm.modelName == _lastModel) {
      return;
    }
    final stopped = _lastServing == true && !llm.serving;
    _lastServing = llm.serving;
    _lastReady = llm.ready;
    _lastModel = llm.modelName;
    _syncPeriodic();
    if (stopped) {
      _debounceTimer?.cancel();
      unawaited(heartbeatAll()); // final heartbeat with llm:null
    } else {
      schedule();
    }
  }

  /// Debounced heartbeat to all PCs.
  void schedule() {
    _debounceTimer?.cancel();
    _debounceTimer = Timer(_debounce, () => unawaited(heartbeatAll()));
  }

  void _syncPeriodic() {
    if (PhoneLlm.instance.serving) {
      _periodic ??= Timer.periodic(_interval, (_) => unawaited(heartbeatAll()));
    } else {
      _periodic?.cancel();
      _periodic = null;
    }
  }

  Map<String, dynamic> payload() {
    final llm = PhoneLlm.instance;
    return {
      'name': PcStore.instance.deviceName,
      'llm': llm.serving
          ? {
              'port': llm.port,
              'key': llm.apiKey,
              'model': llm.modelName ?? '',
              'ready': llm.ready,
            }
          : null,
    };
  }

  Future<void> heartbeatAll() async {
    if (_busy) {
      _again = true;
      return;
    }
    _busy = true;
    try {
      do {
        _again = false;
        final body = payload();
        final pcs = PcStore.instance.pcs
            .where((p) => p.usable)
            .toList();
        await Future.wait(pcs.map((p) => _send(p, body)));
      } while (_again);
    } finally {
      _busy = false;
    }
  }

  /// Heartbeat to one PC (used right after pairing).
  Future<bool> register(PairedPc pc) => _send(pc, payload());

  /// GET /api/devices; false (and PC marked unpaired) on 401. Other errors
  /// count as "unknown" and return true.
  Future<bool> checkAuth(PairedPc pc) async {
    if (!pc.usable) return false; // needs re-pair: never contact it (L8)
    try {
      await ApiClient.forPc(pc).getJson('/api/devices');
      return true;
    } on ApiException catch (e) {
      if (e.unauthorized) {
        await PcStore.instance.markUnpaired(pc.id);
        _setReachable(pc.id, false);
        return false;
      }
      return true;
    } catch (_) {
      return true;
    }
  }

  Future<bool> _send(PairedPc pc, Map<String, dynamic> body) async {
    if (!pc.usable) return false;
    try {
      await ApiClient.forPc(pc).postJson('/api/devices/self', body);
      _setReachable(pc.id, true);
      return true;
    } on ApiException catch (e) {
      debugPrint('heartbeat ${pc.name}: $e');
      if (e.unauthorized) await PcStore.instance.markUnpaired(pc.id);
    } catch (e) {
      debugPrint('heartbeat ${pc.name}: $e');
    }
    _setReachable(pc.id, false);
    return false;
  }

  void _setReachable(String id, bool ok) {
    final cur = reachable.value;
    if (cur.contains(id) == ok) return;
    reachable.value = ok ? {...cur, id} : ({...cur}..remove(id));
  }
}
