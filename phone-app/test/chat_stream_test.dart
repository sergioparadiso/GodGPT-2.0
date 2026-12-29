import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/chat/chat_stream.dart';
import 'package:godgpt_phone/net/api_client.dart';

/// Event names the PC sends on /api/events (serve.py _broadcast + replays).
const List<String> _serverEvents = [
  'user_msg', 'delta', 'reasoning', 'prompt_progress', 'tool_draft', //
  'tool_start', 'tool_end', 'tool_output', 'media', 'job', 'job_output',
  'info', 'error', 'plan', 'diff', 'usage', 'speed', 'done', 'agent_final',
  'approval_req', 'approval_closed', 'ask_req', 'ask_closed', 'agents',
  'board', 'batch', 'mcp', 'agents_reset', 'restarting', 'queue_return',
  'folder', 'resync', 'agent_text', // agent_text: the saved worker log only
];

String _frame(String event, Object data, {String? id}) =>
    '${id == null ? '' : 'id: $id\n'}event: $event\ndata: ${jsonEncode(data)}\n\n';

/// Runs [text] through the parser the way ChatStream does (bytes -> utf8 ->
/// lines), cut into [chunk]-byte pieces so frames split anywhere.
Future<List<SseEvent>> _parse(String text, {int chunk = 7}) async {
  final bytes = utf8.encode(text);
  final pieces = <List<int>>[
    for (var i = 0; i < bytes.length; i += chunk)
      bytes.sublist(i, i + chunk > bytes.length ? bytes.length : i + chunk),
  ];
  final parser = SseParser();
  final out = <SseEvent>[];
  await for (final line in Stream<List<int>>.fromIterable(pieces)
      .transform(utf8.decoder)
      .transform(const LineSplitter())) {
    final ev = parser.addLine(line);
    if (ev != null) out.add(ev);
  }
  return out;
}

Future<HttpServer> _serve(Future<void> Function(HttpRequest req) handler) async {
  final s = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  s.listen((req) => handler(req));
  return s;
}

Future<void> _sse(HttpRequest req, String body, {bool close = true}) async {
  final res = req.response
    ..statusCode = 200
    ..bufferOutput = false;
  res.headers.contentType =
      ContentType('text', 'event-stream', charset: 'utf-8');
  res.write(body);
  await res.flush();
  if (close) await res.close();
}

/// Plain-http client against the loopback fake (the factory is injectable;
/// production uses the pinned https client).
ChatApi _api(HttpServer s, {Future<void> Function()? onUnauthorized}) =>
    ChatApi(
      base: () => Uri.parse('http://127.0.0.1:${s.port}'),
      token: () => 'tok',
      clientFactory: HttpClient.new,
      onUnauthorized: onUnauthorized,
    );

Future<void> _until(bool Function() ok,
    {Duration timeout = const Duration(seconds: 5)}) async {
  final end = DateTime.now().add(timeout);
  while (!ok()) {
    if (DateTime.now().isAfter(end)) fail('timed out waiting for a condition');
    await Future<void>.delayed(const Duration(milliseconds: 10));
  }
}

void main() {
  group('SseParser', () {
    test('event, id, multi-line data, comments and keepalives', () async {
      final evs = await _parse(': hello\n\n'
          'id: e1:1\nevent: delta\ndata: {"text":\ndata: "a"}\n\n'
          ': ping\n\n'
          'event: info\r\ndata:{"text":"x"}\r\n\r\n'
          'data: plain\n\n'
          'retry: 10\nweird-field\n\n'
          'event: resync\n\n');
      expect(evs.map((e) => e.event).toList(),
          ['delta', 'info', 'message', 'resync']);
      expect(evs[0].id, 'e1:1');
      expect(evs[0].data, '{"text":\n"a"}');
      expect(evs[0].json['text'], 'a');
      expect(evs[1].id, isNull);
      expect(evs[1].json['text'], 'x');
      expect(evs[2].data, 'plain');
      expect(evs[2].json, isEmpty);
      expect(evs[3].data, '');

      final p = SseParser();
      expect(p.addLine(': ping'), isNull);
      expect(p.addLine(''), isNull);
      expect(p.comments, 1);
    });

    test('every server event type is known; others map to unknown', () async {
      final known = ChatEventType.values
          .where((t) => t != ChatEventType.unknown)
          .map((t) => t.wire)
          .toSet();
      expect(known, _serverEvents.toSet());
      final text = [
        for (final n in _serverEvents) _frame(n, {'n': n}),
        _frame('brand_new_event', {'x': 1}),
      ].join();
      final evs = await _parse(text, chunk: 13);
      expect(evs.map((e) => e.event).toList(),
          [..._serverEvents, 'brand_new_event']);
      for (var i = 0; i < _serverEvents.length; i++) {
        expect(evs[i].type, isNot(ChatEventType.unknown));
        expect(evs[i].type.wire, _serverEvents[i]);
        expect(evs[i].json['n'], _serverEvents[i]);
      }
      expect(evs.last.type, ChatEventType.unknown);
      expect(ChatEventType.of(''), ChatEventType.unknown);
    });
  });

  group('ChatStream', () {
    test('reconnect resumes with since + Last-Event-ID and drops seen seqs',
        () async {
      final seen = <Map<String, String?>>[];
      final server = await _serve((req) async {
        seen.add({
          'path': req.uri.path,
          'session': req.uri.queryParameters['session'],
          'since': req.uri.queryParameters['since'],
          'last': req.headers.value('last-event-id'),
          'auth': req.headers.value(HttpHeaders.authorizationHeader),
          'origin': req.headers.value('origin'),
        });
        if (seen.length == 1) {
          await _sse(
              req,
              '${_frame('delta', {'text': 'a'}, id: 'e1:1')}'
              ': ping\n\n'
              '${_frame('delta', {'text': 'b'}, id: 'e1:2')}');
        } else {
          await _sse(
              req,
              '${_frame('delta', {'text': 'b'}, id: 'e1:2')}'
              '${_frame('brand_new_event', {'x': 1})}'
              '${_frame('delta', {'text': 'c'}, id: 'e1:3')}',
              close: false);
        }
      });
      final api = _api(server);
      final stream = ChatStream(
        connector: (since) => api.openEvents('chat2', since: since),
        minBackoff: const Duration(milliseconds: 20),
        jitter: 0,
      );
      final got = <SseEvent>[];
      final sub = stream.events.listen(got.add);
      stream.resumeFrom(null);
      await _until(() => got.length >= 4);

      expect(got.map((e) => e.id).toList(), ['e1:1', 'e1:2', null, 'e1:3']);
      expect(got.map((e) => e.json['text']).toList(), ['a', 'b', null, 'c']);
      expect(got[2].type, ChatEventType.unknown); // passed on, not fatal
      expect(stream.duplicatesDropped, 1);
      expect(stream.lastId, 'e1:3');
      expect(stream.status.value, StreamStatus.live);
      expect(seen, hasLength(2));
      expect(seen[0]['path'], '/api/events');
      expect(seen[0]['session'], 'chat2');
      expect(seen[0]['since'], isNull);
      expect(seen[0]['last'], isNull);
      expect(seen[1]['since'], 'e1:2');
      expect(seen[1]['last'], 'e1:2');
      for (final s in seen) {
        expect(s['auth'], 'Bearer tok');
        expect(s['origin'], isNull);
      }

      await sub.cancel();
      stream.close();
      api.close();
      await server.close(force: true);
    });

    test('resync stops the stream until resumeFrom(seq)', () async {
      final sinces = <String?>[];
      final server = await _serve((req) async {
        sinces.add(req.uri.queryParameters['since']);
        if (sinces.length == 1) {
          await _sse(
              req, 'id: e2:7\nevent: resync\ndata: {"reason":"epoch"}\n\n',
              close: false);
        } else {
          await _sse(req, _frame('delta', {'text': 'x'}, id: 'e2:8'),
              close: false);
        }
      });
      final api = _api(server);
      final stream = ChatStream(
        connector: (since) => api.openEvents('main', since: since),
        minBackoff: const Duration(milliseconds: 10),
        jitter: 0,
      );
      final got = <SseEvent>[];
      final sub = stream.events.listen(got.add);
      stream.resumeFrom('e1:5');
      await _until(() => got.isNotEmpty);
      expect(got.single.event, 'resync');
      expect(got.single.json['reason'], 'epoch');
      expect(stream.status.value, StreamStatus.resyncing);
      await Future<void>.delayed(const Duration(milliseconds: 200));
      expect(sinces, ['e1:5']); // no automatic reconnect after resync

      stream.resumeFrom('e2:7'); // the seq of the reloaded history
      await _until(() => got.length == 2);
      expect(sinces, ['e1:5', 'e2:7']);
      expect(got[1].id, 'e2:8');

      await sub.cancel();
      stream.close();
      api.close();
      await server.close(force: true);
    });

    test('401 marks the PC unpaired once and stops retrying', () async {
      var hits = 0;
      final server = await _serve((req) async {
        hits++;
        req.response.statusCode = 401;
        req.response.headers.contentType = ContentType.json;
        req.response.write('{"ok":false,"error":"unauthorized"}');
        await req.response.close();
      });
      var unpaired = 0;
      final api = _api(server, onUnauthorized: () async {
        unpaired++;
      });
      final stream = ChatStream(
        connector: (since) => api.openEvents('main', since: since),
        minBackoff: const Duration(milliseconds: 10),
        jitter: 0,
      );
      final sub = stream.events.listen((_) {});
      stream.resumeFrom(null);
      await _until(() => stream.status.value == StreamStatus.unauthorized);
      await Future<void>.delayed(const Duration(milliseconds: 150));
      expect(hits, 1);
      expect(unpaired, 1);

      await expectLater(
          api.history('main'),
          throwsA(isA<ApiException>()
              .having((e) => e.status, 'status', 401)));
      expect(hits, 2);
      expect(unpaired, 1); // reported once

      await sub.cancel();
      stream.close();
      api.close();
      await server.close(force: true);
    });

    test('connect failures back off, turn offline and keep the resume id',
        () async {
      var calls = 0;
      final stream = ChatStream(
        connector: (since) async {
          calls++;
          throw const SocketException('down');
        },
        minBackoff: const Duration(milliseconds: 10),
        maxBackoff: const Duration(milliseconds: 40),
        offlineAfter: 2,
        jitter: 0,
      );
      final statuses = <StreamStatus>[];
      stream.status.addListener(() => statuses.add(stream.status.value));
      stream.resumeFrom('e1:4');
      await _until(() => calls >= 3);
      expect(statuses, contains(StreamStatus.reconnecting));
      expect(stream.status.value, StreamStatus.offline);
      expect(stream.lastId, 'e1:4');
      stream.close();
      final after = calls;
      await Future<void>.delayed(const Duration(milliseconds: 100));
      expect(calls, after); // close() cancels the retry timer
    });

    test('backoff doubles from the minimum up to the cap', () {
      final s = ChatStream(
        connector: (_) => throw UnimplementedError(),
        minBackoff: const Duration(milliseconds: 100),
        maxBackoff: const Duration(seconds: 1),
        jitter: 0,
      );
      expect([for (var i = 1; i <= 6; i++) s.backoff(i).inMilliseconds],
          [100, 200, 400, 800, 1000, 1000]);
      expect(s.backoff(60).inMilliseconds, 1000);
      final j = ChatStream(
        connector: (_) => throw UnimplementedError(),
        minBackoff: const Duration(milliseconds: 100),
      );
      for (var i = 0; i < 50; i++) {
        expect(j.backoff(1).inMilliseconds, inInclusiveRange(80, 120));
      }
      s.close();
      j.close();
    });
  });
}
