// On-device Gemma engine for GodGPT phone.
// Adapted from LAIT (MIT), I:\rawCode\trader\mobile\lib\services\llm_gemma.dart
// (class GemmaLlm): engine registration, .litertlm handling, installModel()
// .fromFile and getActiveModel(maxTokens: 2048, gpu) are kept; multi-turn
// streaming, a models directory and HTTP download were added.

import 'dart:async';
import 'dart:io';

import 'package:flutter_gemma/flutter_gemma.dart';
import 'package:flutter_gemma_litertlm/flutter_gemma_litertlm.dart';
import 'package:path_provider/path_provider.dart';

import 'engine.dart';

class GemmaLlm implements ChatEngine {
  /// Guards the one-time engine registration (`FlutterGemma.initialize`).
  static bool _initialized = false;

  /// Loadable model extension (LiteRT-LM only; excludes the engine's hashed
  /// sidecar caches like `*.litertlm_<hash>.bin`).
  static const modelExt = '.litertlm';

  InferenceModel? _model;
  String? _path;

  /// Path of the loaded model file, or null.
  String? get modelPath => _path;

  @override
  bool get ready => _model != null;

  @override
  String get modelName => _path == null ? '' : baseName(_path!);

  static String baseName(String path) => path.split(RegExp(r'[\\/]')).last;

  Future<void> ensureInitialized() async {
    if (_initialized) return;
    await FlutterGemma.initialize(inferenceEngines: [LiteRtLmEngine()]);
    _initialized = true;
  }

  // ---------------------------------------------------------------- files --

  /// `<external app files>/models` (adb-pushable without permissions), else
  /// `<app support>/models`.
  static Future<Directory> modelsDir() async {
    Directory? base;
    try {
      base = await getExternalStorageDirectory();
    } catch (_) {
      base = null;
    }
    base ??= await getApplicationSupportDirectory();
    final dir = Directory('${base.path}/models');
    if (!await dir.exists()) await dir.create(recursive: true);
    return dir;
  }

  /// `*.litertlm` files in [modelsDir], largest first.
  static Future<List<File>> listModels() async {
    final dir = await modelsDir();
    final sizes = <File, int>{};
    await for (final e in dir.list(followLinks: false)) {
      if (e is File && e.path.toLowerCase().endsWith(modelExt)) {
        try {
          sizes[e] = await e.length();
        } catch (_) {
          sizes[e] = 0;
        }
      }
    }
    return sizes.keys.toList()
      ..sort((a, b) => sizes[b]!.compareTo(sizes[a]!));
  }

  static String _safeName(String name) {
    var n = name.replaceAll(RegExp(r'[^A-Za-z0-9._-]'), '_');
    if (n.isEmpty) n = 'model';
    if (!n.toLowerCase().endsWith(modelExt)) n = '$n$modelExt';
    return n;
  }

  /// Moves/copies [src] into [modelsDir] and returns the new path. A copy that
  /// lives in the app's temp dir (file_picker's cache) is removed afterwards.
  static Future<String> importFile(String src) async {
    final dir = await modelsDir();
    final dest = File('${dir.path}/${_safeName(baseName(src))}');
    if (File(src).absolute.path == dest.absolute.path) return dest.path;
    String? tmp;
    try {
      tmp = (await getTemporaryDirectory()).path;
    } catch (_) {}
    final fromTemp = tmp != null && src.startsWith(tmp);
    if (await dest.exists()) await dest.delete();
    if (fromTemp) {
      try {
        await File(src).rename(dest.path);
        return dest.path;
      } catch (_) {
        // different filesystem: fall back to copy
      }
    }
    final part = File('${dest.path}.part');
    await File(src).copy(part.path);
    await part.rename(dest.path);
    if (fromTemp) {
      try {
        await File(src).delete();
      } catch (_) {}
    }
    return dest.path;
  }

  /// Downloads [url] into [modelsDir]. [token] (e.g. a HuggingFace token) is
  /// sent as `Authorization: Bearer` only to the original host, never to the
  /// CDN it redirects to. [onProgress] gets 0..1 when the size is known.
  static Future<String> download(
    String url, {
    String? token,
    void Function(double)? onProgress,
  }) async {
    final origin = Uri.parse(url.trim());
    // Cleartext is disabled app-wide (network_security_config.xml); a model
    // fetched over http could also be swapped in transit.
    if (origin.scheme != 'https') {
      throw const FormatException('URL must start with https://');
    }
    final dir = await modelsDir();
    final name = _safeName(
        origin.pathSegments.isEmpty ? 'model' : origin.pathSegments.last);
    final dest = File('${dir.path}/$name');
    final part = File('${dest.path}.part');
    final client = HttpClient();
    try {
      var uri = origin;
      HttpClientResponse res;
      var hops = 0;
      while (true) {
        final rq = await client.getUrl(uri);
        rq.followRedirects = false;
        if (token != null && token.isNotEmpty && uri.host == origin.host) {
          rq.headers.set(HttpHeaders.authorizationHeader, 'Bearer $token');
        }
        res = await rq.close();
        if (res.statusCode >= 300 && res.statusCode < 400) {
          final loc = res.headers.value(HttpHeaders.locationHeader);
          await res.drain<void>();
          if (loc == null || ++hops > 10) {
            throw HttpException('bad redirect (${res.statusCode})', uri: uri);
          }
          uri = uri.resolve(loc);
          continue;
        }
        break;
      }
      if (res.statusCode != 200) {
        await res.drain<void>();
        throw HttpException(
            'HTTP ${res.statusCode}${res.statusCode == 401 || res.statusCode == 403 ? ' (gated model? check the token)' : ''}',
            uri: uri);
      }
      if (res.headers.contentType?.mimeType == 'text/html') {
        await res.drain<void>();
        throw HttpException(
            'got a web page, not a model file (use the .../resolve/... link)',
            uri: uri);
      }
      final total = res.contentLength;
      var got = 0;
      final sink = part.openWrite();
      try {
        await sink.addStream(res.map((c) {
          got += c.length;
          if (total > 0) onProgress?.call(got / total);
          return c;
        }));
      } finally {
        await sink.close();
      }
      if (total > 0 && got != total) {
        throw HttpException('download truncated ($got of $total bytes)',
            uri: uri);
      }
      if (await dest.exists()) await dest.delete();
      await part.rename(dest.path);
      return dest.path;
    } catch (_) {
      try {
        if (await part.exists()) await part.delete();
      } catch (_) {}
      rethrow;
    } finally {
      client.close(force: true);
    }
  }

  // ---------------------------------------------------------------- model --

  /// Installs [path] in place and loads it (GPU, falling back to CPU).
  Future<void> load(String path) async {
    await ensureInitialized();
    if (!await File(path).exists()) {
      throw FileSystemException('model file not found', path);
    }
    await unload();
    await FlutterGemma.installModel(
      modelType: ModelType.gemmaIt,
      fileType: ModelFileType.litertlm,
    ).fromFile(path).install();
    InferenceModel model;
    try {
      model = await FlutterGemma.getActiveModel(
        maxTokens: 2048,
        preferredBackend: PreferredBackend.gpu,
      );
    } catch (_) {
      model = await FlutterGemma.getActiveModel(
        maxTokens: 2048,
        preferredBackend: PreferredBackend.cpu,
      );
    }
    _model = model;
    _path = path;
  }

  Future<void> unload() async {
    final m = _model;
    _model = null;
    _path = null;
    try {
      await m?.close();
    } catch (_) {
      // best-effort teardown
    }
    try {
      await FlutterGemma.clearActiveInferenceIdentity();
    } catch (_) {
      // nothing active
    }
  }

  // ------------------------------------------------------------ generation --

  /// Fresh session per request: replays [turns] with addQueryChunk, streams
  /// getResponseAsync, closes the session at the end. Cancelling the
  /// subscription calls stopGeneration().
  @override
  Stream<String> generate(
    List<ChatTurn> turns, {
    int maxTokens = 512,
    double? temperature,
  }) {
    late final StreamController<String> c;
    InferenceModelSession? session;
    StreamSubscription<String>? sub;
    var cancelled = false;

    Future<void> closeSession() async {
      final s = session;
      session = null;
      if (s == null) return;
      try {
        await s.close();
      } catch (_) {}
    }

    Future<void> finish([Object? error, StackTrace? st]) async {
      await closeSession();
      if (c.isClosed) return;
      if (error != null) c.addError(error, st);
      await c.close();
    }

    c = StreamController<String>(
      onListen: () async {
        final model = _model;
        if (model == null) {
          await finish(StateError('no model loaded'));
          return;
        }
        try {
          final s = await model.createSession(
            temperature: temperature ?? 0.7,
            topK: 40,
            topP: 0.95,
            maxOutputTokens: maxTokens,
          );
          session = s;
          if (cancelled) {
            await finish();
            return;
          }
          for (final t in turns) {
            await s.addQueryChunk(
                Message.text(text: t.text, isUser: t.role != 'model'));
          }
          if (cancelled) {
            await finish();
            return;
          }
          sub = s.getResponseAsync().listen(
            (tok) {
              if (!c.isClosed) c.add(tok);
            },
            onError: (Object e, StackTrace st) => finish(e, st),
            onDone: finish,
            cancelOnError: true,
          );
        } catch (e, st) {
          await finish(e, st);
        }
      },
      onCancel: () async {
        cancelled = true;
        final s = session;
        if (s != null) {
          try {
            await s.stopGeneration();
          } catch (_) {}
        }
        await sub?.cancel();
        await closeSession();
      },
    );
    return c.stream;
  }
}
