/// Local OpenAI-compatible endpoint over the on-device model. Pure Dart
/// (dart:io), so tests can bind it to loopback with a fake engine.
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'engine.dart';
import 'openai_mapping.dart';

/// Thrown by [LlmServer.readCapped] when a body exceeds the cap.
class BodyTooLargeException implements Exception {
  const BodyTooLargeException();
}

class LlmServer {
  LlmServer({required this.engine, required this.apiKey});

  /// L1: request bodies over 1 MB get 413.
  static const int maxBodyBytes = 1024 * 1024;

  /// Collects [body]; fails with [BodyTooLargeException] as soon as more than
  /// [max] bytes have arrived. Past the cap the rest is discarded, never
  /// buffered. The subscription is deliberately NOT cancelled: in dart:io
  /// cancelling a request body tears the connection down before the 413 can
  /// be sent, and an unread body stalls the response. The server closes the
  /// connection after the 413 (persistentConnection = false).
  static Future<List<int>> readCapped(Stream<List<int>> body, int max) {
    final b = BytesBuilder(copy: false);
    final result = Completer<List<int>>();
    var over = false;
    body.listen(
      (chunk) {
        if (over) return;
        if (b.length + chunk.length > max) {
          over = true;
          b.clear();
          result.completeError(const BodyTooLargeException());
          return;
        }
        b.add(chunk);
      },
      onError: (Object e, StackTrace st) {
        if (!result.isCompleted) result.completeError(e, st);
      },
      onDone: () {
        if (!result.isCompleted) result.complete(b.takeBytes());
      },
      cancelOnError: true,
    );
    return result.future;
  }

  final ChatEngine engine;
  final String Function() apiKey;

  HttpServer? _server;
  Future<void> _queue = Future<void>.value();
  int _gen = 0; // bumped by stop(); queued/in-flight jobs of an older gen bail

  bool get running => _server != null;
  int? get port => _server?.port;

  /// Binds [address] (default 0.0.0.0) on [port] (0 = ephemeral) and returns
  /// the bound port.
  Future<int> start({Object? address, int port = 8722}) async {
    if (_server != null) return _server!.port;
    final s = await HttpServer.bind(address ?? InternetAddress.anyIPv4, port);
    _server = s;
    s.listen((req) {
      unawaited(_handle(req));
    }, onError: (Object _) {});
    return s.port;
  }

  Future<void> stop() async {
    _gen++;
    final s = _server;
    _server = null;
    await s?.close(force: true);
  }

  /// FIFO mutex: one generation at a time on the single on-device lane.
  Future<T> _exclusive<T>(Future<T> Function() fn) {
    final prev = _queue;
    final done = Completer<void>();
    _queue = done.future;
    return prev.then((_) => fn()).whenComplete(done.complete);
  }

  Future<void> _handle(HttpRequest req) async {
    final res = req.response;
    try {
      res.headers
        ..set('Access-Control-Allow-Origin', '*')
        ..set('Access-Control-Allow-Headers', 'Authorization, Content-Type')
        ..set('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
      var path = req.uri.path;
      if (path.length > 1 && path.endsWith('/')) {
        path = path.substring(0, path.length - 1);
      }

      if (req.method == 'OPTIONS') {
        res.statusCode = HttpStatus.noContent;
        await res.close();
        return;
      }
      if (req.method == 'GET' && path == '/health') {
        await _json(res, 200, {
          'ok': true,
          'ready': engine.ready,
          'model': engine.ready ? engine.modelName : '', // PROTOCOL L: str
        });
        return;
      }
      if (!_authorized(req)) {
        await _json(
          res,
          401,
          errorBody('Missing or invalid API key.', 'invalid_request_error',
              'invalid_api_key'),
        );
        return;
      }
      if (req.method == 'GET' && path == '/v1/models') {
        await _json(res, 200, {
          'object': 'list',
          'data': [
            if (engine.ready)
              {
                'id': engine.modelName,
                'object': 'model',
                'owned_by': 'godgpt-phone',
              },
          ],
        });
        return;
      }
      if (req.method == 'POST' && path == '/v1/chat/completions') {
        await _chat(req, res);
        return;
      }
      await _json(
        res,
        404,
        errorBody('Unknown route ${req.method} ${req.uri.path}',
            'invalid_request_error', 'not_found'),
      );
    } catch (e) {
      try {
        await _json(res, 500, errorBody('$e', 'server_error', 'internal_error'));
      } catch (_) {
        // headers already sent / client gone
      }
    }
  }

  bool _authorized(HttpRequest req) {
    final key = apiKey();
    if (key.isEmpty) return false;
    final h = req.headers.value(HttpHeaders.authorizationHeader) ?? '';
    return _constantTimeEquals(h, 'Bearer $key');
  }

  static bool _constantTimeEquals(String a, String b) {
    if (a.length != b.length) return false;
    var diff = 0;
    for (var i = 0; i < a.length; i++) {
      diff |= a.codeUnitAt(i) ^ b.codeUnitAt(i);
    }
    return diff == 0;
  }

  Future<void> _chat(HttpRequest req, HttpResponse res) async {
    if (!engine.ready) {
      await _json(
        res,
        503,
        errorBody('No model is loaded on the phone.', 'server_error',
            'model_not_ready'),
      );
      return;
    }
    Map<String, dynamic> body;
    List<ChatTurn> turns;
    final List<int> bytes;
    try {
      if (req.contentLength > maxBodyBytes) {
        // Declared too large: answer at once, discard whatever arrives.
        req.listen((_) {}, onError: (Object _) {});
        throw const BodyTooLargeException();
      }
      bytes = await readCapped(req, maxBodyBytes);
    } on BodyTooLargeException {
      res.persistentConnection = false; // the rest of the body is not read
      await _json(
        res,
        413,
        errorBody('Request body exceeds 1 MB.', 'invalid_request_error',
            'request_too_large'),
      );
      return;
    }
    try {
      final decoded = jsonDecode(utf8.decode(bytes));
      if (decoded is! Map<String, dynamic>) {
        throw const FormatException('body must be a JSON object');
      }
      body = decoded;
      turns = toTurns(body);
    } on FormatException catch (e) {
      await _json(
        res,
        400,
        errorBody('Bad request: ${e.message}', 'invalid_request_error',
            'invalid_request'),
      );
      return;
    }

    final maxRaw = body['max_tokens'] ?? body['max_completion_tokens'];
    final maxTokens =
        maxRaw is num && maxRaw > 0 ? maxRaw.toInt().clamp(1, 8192) : 512;
    final tRaw = body['temperature'];
    final temperature = tRaw is num ? tRaw.toDouble() : null;
    final stream = body['stream'] == true;
    final id = newCompletionId();

    final gen = _gen;
    await _exclusive(() async {
      if (gen != _gen) {
        await _json(res, 503,
            errorBody('Server stopped.', 'server_error', 'server_stopped'));
        return;
      }
      final model = engine.modelName;
      if (stream) {
        await _streamReply(res, id, model, turns, maxTokens, temperature, gen);
      } else {
        final sb = StringBuffer();
        try {
          await for (final tok in engine.generate(turns,
              maxTokens: maxTokens, temperature: temperature)) {
            if (gen != _gen) break;
            sb.write(tok);
          }
        } catch (e) {
          await _json(res, 500,
              errorBody('Generation failed: $e', 'server_error', 'generation_failed'));
          return;
        }
        await _json(res, 200, completion(id, model, sb.toString(), turns));
      }
    });
  }

  Future<void> _streamReply(
    HttpResponse res,
    String id,
    String model,
    List<ChatTurn> turns,
    int maxTokens,
    double? temperature,
    int gen,
  ) async {
    res.statusCode = 200;
    res.headers.contentType =
        ContentType('text', 'event-stream', charset: 'utf-8');
    res.headers.set(HttpHeaders.cacheControlHeader, 'no-cache');
    res.bufferOutput = false;

    Future<void> send(Object data) async {
      res.write('data: ${data is String ? data : jsonEncode(data)}\n\n');
      await res.flush();
    }

    try {
      await send(chunk(id, model, '', role: 'assistant'));
      try {
        await for (final tok in engine.generate(turns,
            maxTokens: maxTokens, temperature: temperature)) {
          if (gen != _gen) break; // server stopped: cancel generation
          if (tok.isEmpty) continue;
          await send(chunk(id, model, tok));
        }
        await send(chunk(id, model, null, finish: 'stop'));
      } catch (e) {
        await send(
            errorBody('Generation failed: $e', 'server_error', 'generation_failed'));
        // Data lines are chunks per PROTOCOL: still close with a finish chunk.
        await send(chunk(id, model, null, finish: 'stop'));
      }
      await send('[DONE]');
    } catch (_) {
      // client disconnected; leaving the await-for cancelled the generation
    } finally {
      try {
        await res.close();
      } catch (_) {}
    }
  }

  static Future<void> _json(
      HttpResponse res, int status, Map<String, dynamic> body) async {
    res.statusCode = status;
    res.headers.contentType = ContentType.json;
    res.write(jsonEncode(body));
    await res.close();
  }
}
