import 'dart:async';
import 'dart:io';
import 'dart:math';

import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'foreground.dart';
import 'llm_gemma.dart';
import 'llm_server.dart';

/// Singleton facade for the on-device LLM and its local OpenAI-compatible
/// endpoint. UI code (home screen, model screen) only uses the members below.
class PhoneLlm extends ChangeNotifier {
  PhoneLlm._();
  static final PhoneLlm instance = PhoneLlm._();

  static const _apiKeyPref = 'llm_api_key'; // legacy prefs key, migrated
  static const _apiKeySecure = 'llm_api_key'; // secure storage key
  static const _lastModelPref = 'llm_last_model_path';

  final FlutterSecureStorage _secure = const FlutterSecureStorage();

  /// True when the API key cannot be persisted this session.
  bool apiKeyInMemoryOnly = false;

  bool ready = false;
  bool loading = false;
  String? modelName;
  double? downloadProgress;
  String? error;

  bool serving = false;
  int port = 8722;
  String apiKey = '';

  /// The on-device engine (also the server's [ChatEngine]).
  final GemmaLlm engine = GemmaLlm();
  LlmServer? _server;
  bool _inited = false;

  /// Path of the loaded model file, or null.
  String? get modelPath => engine.modelPath;

  /// Never throws. Loads or creates the API key, sets up the foreground-task
  /// plumbing, and auto-loads the last used model in the background.
  Future<void> init() async {
    if (_inited) return;
    _inited = true;
    try {
      final sp = await SharedPreferences.getInstance();
      apiKey = await _loadApiKey(sp);
      final fgErr = Foreground.init();
      if (fgErr != null) error = fgErr;
      notifyListeners();
      final last = sp.getString(_lastModelPref);
      if (last != null && await File(last).exists()) {
        unawaited(loadModel(last)); // do not block startup
      }
    } catch (e) {
      error = 'LLM init failed: $e';
      notifyListeners();
    }
  }

  static bool _validKey(String? k) => k != null && k.length >= 64;

  /// The API key lives only in secure storage (or, if it is unavailable, only
  /// in memory -> a new key next launch), like PcStore's tokens. A key left in
  /// SharedPreferences by older builds is migrated once and then deleted.
  Future<String> _loadApiKey(SharedPreferences sp) async {
    final legacy = sp.getString(_apiKeyPref);
    String? key;
    try {
      final stored = await _secure.read(key: _apiKeySecure);
      key = _validKey(stored)
          ? stored!
          : (_validKey(legacy) ? legacy! : _randomHex(32));
      if (key != stored) await _secure.write(key: _apiKeySecure, value: key);
    } catch (e) {
      debugPrint('PhoneLlm: secure storage unavailable, API key kept in '
          'memory only: $e');
      apiKeyInMemoryOnly = true;
      key ??= _validKey(legacy) ? legacy! : _randomHex(32);
    }
    if (sp.containsKey(_apiKeyPref)) await sp.remove(_apiKeyPref);
    return key;
  }

  static String _randomHex(int bytes) {
    final r = Random.secure();
    final sb = StringBuffer();
    for (var i = 0; i < bytes; i++) {
      sb.write(r.nextInt(256).toRadixString(16).padLeft(2, '0'));
    }
    return sb.toString();
  }

  /// Binds 0.0.0.0:[port] and starts the foreground service + notification.
  Future<void> startServer() async {
    if (serving) return;
    try {
      _server ??= LlmServer(engine: engine, apiKey: () => apiKey);
      await _server!.start(port: port);
      serving = true;
      notifyListeners();
    } catch (e) {
      serving = false;
      error = 'Server failed to start on :$port: $e';
      notifyListeners();
      return;
    }
    final fgErr = await Foreground.start(Foreground.text(modelName, port));
    if (fgErr != null) {
      error = fgErr;
      notifyListeners();
    }
  }

  /// Stops the HTTP server and the foreground service.
  Future<void> stopServer() async {
    try {
      await _server?.stop();
    } catch (_) {}
    try {
      await Foreground.stop();
    } finally {
      // Always flip, so the registry sends the final llm:null heartbeat.
      serving = false;
      notifyListeners();
    }
  }

  // ------------------------------------------------------- model management --

  /// Loads [path] (never throws; failure lands in [error]). Returns success.
  Future<bool> loadModel(String path) async {
    if (loading) return false;
    loading = true;
    ready = false;
    error = null;
    notifyListeners();
    try {
      await engine.load(path);
      ready = true;
      modelName = engine.modelName;
      final sp = await SharedPreferences.getInstance();
      await sp.setString(_lastModelPref, path);
      return true;
    } catch (e) {
      ready = false;
      modelName = null;
      error = 'Could not load ${GemmaLlm.baseName(path)}: $e';
      return false;
    } finally {
      loading = false;
      notifyListeners();
      if (serving) unawaited(Foreground.update(Foreground.text(modelName, port)));
    }
  }

  /// Unloads the model and forgets it (no auto-load on next start).
  Future<void> unloadModel() async {
    await engine.unload();
    ready = false;
    modelName = null;
    try {
      final sp = await SharedPreferences.getInstance();
      await sp.remove(_lastModelPref);
    } catch (_) {}
    notifyListeners();
    if (serving) unawaited(Foreground.update(Foreground.text(null, port)));
  }

  /// Deletes a model file (unloading it first if it is the loaded one).
  Future<bool> deleteModel(String path) async {
    try {
      if (engine.modelPath == path) await unloadModel();
      final f = File(path);
      if (await f.exists()) await f.delete();
      return true;
    } catch (e) {
      error = 'Delete failed: $e';
      notifyListeners();
      return false;
    }
  }

  /// Copies a picked file into the models dir, then loads it.
  Future<bool> importModel(String srcPath) async {
    if (loading) return false;
    loading = true;
    error = null;
    notifyListeners();
    String dest;
    try {
      dest = await GemmaLlm.importFile(srcPath);
    } catch (e) {
      error = 'Import failed: $e';
      loading = false;
      notifyListeners();
      return false;
    }
    loading = false;
    return loadModel(dest);
  }

  /// Downloads [url] into the models dir (optional HF token), then loads it.
  Future<bool> downloadModel(String url, {String? hfToken}) async {
    if (downloadProgress != null || loading) return false;
    downloadProgress = 0;
    error = null;
    notifyListeners();
    String path;
    try {
      var lastShown = 0.0;
      path = await GemmaLlm.download(url, token: hfToken, onProgress: (p) {
        downloadProgress = p;
        if (p - lastShown >= 0.005 || p >= 1) {
          lastShown = p;
          notifyListeners();
        }
      });
    } catch (e) {
      downloadProgress = null;
      error = 'Download failed: $e';
      notifyListeners();
      return false;
    }
    downloadProgress = null;
    notifyListeners();
    return loadModel(path);
  }
}
