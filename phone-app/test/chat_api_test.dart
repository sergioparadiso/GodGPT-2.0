import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/attachments.dart' show OutMedia;
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/net/api_client.dart' show ApiException;

class _Req {
  _Req(this.method, this.uri, this.auth, this.origin, this.body);
  final String method;
  final Uri uri;
  final String? auth;
  final String? origin;
  final Object? body;
}

/// Loopback stand-in for the PC: answers `METHOD /path` from [replies] and
/// records every request. Unknown routes get the server's generic 404.
class _FakePc {
  final Map<String, (int, Object)> replies = {};
  final List<_Req> seen = [];
  late final HttpServer server;

  Uri get base => Uri.parse('http://127.0.0.1:${server.port}');
  _Req get last => seen.last;

  Future<void> start() async {
    server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    server.listen(_handle);
  }

  Future<void> _handle(HttpRequest req) async {
    final text = await utf8.decoder.bind(req).join();
    seen.add(_Req(
        req.method,
        req.uri,
        req.headers.value('authorization'),
        req.headers.value('origin'),
        text.isEmpty ? null : jsonDecode(text)));
    final (status, body) = replies['${req.method} ${req.uri.path}'] ??
        (404, {'ok': false, 'error': 'not found'});
    req.response.statusCode = status;
    if (body is List<int>) {
      req.response.headers.contentType = ContentType('image', 'png');
      req.response.add(body);
    } else {
      req.response.headers.contentType = ContentType.json;
      req.response.write(jsonEncode(body));
    }
    await req.response.close();
  }
}

void main() {
  late _FakePc pc;
  late ChatApi api;
  late int unauthorized;

  setUp(() async {
    pc = _FakePc();
    await pc.start();
    unauthorized = 0;
    api = ChatApi(
      base: () => pc.base,
      token: () => 'tok',
      clientFactory: HttpClient.new,
      onUnauthorized: () async => unauthorized++,
    );
  });

  tearDown(() async {
    api.close();
    await pc.server.close(force: true);
  });

  void expectCall(String method, String path,
      {Map<String, String> query = const {}, Object? body}) {
    expect(pc.last.method, method);
    expect(pc.last.uri.path, path);
    expect(pc.last.uri.queryParameters, query);
    expect(pc.last.body, body);
    expect(pc.last.auth, 'Bearer tok');
    expect(pc.last.origin, isNull);
  }

  Matcher apiError(int status, String message) => throwsA(isA<ApiException>()
      .having((e) => e.status, 'status', status)
      .having((e) => e.message, 'message', message)
      .having((e) => e is PhoneLinkException, 'phone link', isFalse));

  test('run: plain text sends no media or swarm key', () async {
    pc.replies['POST /api/run'] = (202, {'ok': true});
    final r = await api.run('main', 'hi');
    expectCall('POST', '/api/run', body: {'text': 'hi', 'session': 'main'});
    expect(r.queued, isFalse);
    expect(r.slash, isFalse);
  });

  test('run: media and swarm; queued, started and slash replies', () async {
    pc.replies['POST /api/run'] = (202, {'ok': true, 'inbox': 1});
    final media = [
      OutMedia(
          name: 'a.png', mime: 'image/png', data: Uint8List.fromList([1, 2, 3])),
    ];
    final r = await api.run('c2', 'look', swarm: true, media: media);
    expectCall('POST', '/api/run', body: {
      'text': 'look',
      'session': 'c2',
      'swarm': true,
      'media': [
        {'name': 'a.png', 'mime': 'image/png', 'data': 'AQID'},
      ],
    });
    expect(r.queued, isTrue);

    pc.replies['POST /api/run'] = (202, {'ok': true, 'started': true});
    expect((await api.run('c2', 'x')).queued, isFalse);
    pc.replies['POST /api/run'] = (202, {'ok': true, 'slash': true});
    expect((await api.run('c2', '/help')).slash, isTrue);
    pc.replies['POST /api/run'] = (409, {'ok': false, 'error': 'busy'});
    await expectLater(
        api.run('c2', 'x', media: media), apiError(409, 'busy'));
  });

  test('steer and setSwarm', () async {
    pc.replies['POST /api/steer'] = (202, {'ok': true, 'steered': true});
    expect(await api.steer('main', 'stop that', swarm: false), isTrue);
    expectCall('POST', '/api/steer',
        body: {'text': 'stop that', 'session': 'main', 'swarm': false});
    pc.replies['POST /api/steer'] = (202, {'ok': true, 'steered': false});
    expect(await api.steer('main', 'go'), isFalse);

    pc.replies['POST /api/swarm'] = (200, {'ok': true, 'swarm': true});
    expect(await api.setSwarm('main', true), isTrue);
    expectCall('POST', '/api/swarm', body: {'session': 'main', 'swarm': true});
  });

  test('sessions: list, new, open, delete', () async {
    pc.replies['GET /api/sessions'] = (
      200,
      {
        'ok': true,
        'busy': false,
        'sessions': [
          {
            'name': 'session.jsonl',
            'current': true,
            'messages': 4,
            'title': 'Now',
            'last': 'more',
            'mtime': 1700000000,
            'bytes': 10,
          },
          {'name': 'session-1.jsonl', 'current': false, 'title': 'Old'},
        ],
      }
    );
    final list = await api.sessions('main');
    expectCall('GET', '/api/sessions', query: {'session': 'main'});
    expect(list.map((s) => s.name), ['session.jsonl', 'session-1.jsonl']);
    expect(list.first.current, isTrue);
    expect(list.first.messages, 4);
    expect(list.first.mtime, 1700000000);
    expect(list.last.current, isFalse);

    pc.replies['POST /api/session/new'] = (200, {'ok': true, 'archived': ''});
    await api.sessionNew('main');
    expectCall('POST', '/api/session/new', body: {'session': 'main'});

    pc.replies['POST /api/session/open'] = (200, {'ok': true, 'messages': 2});
    await api.sessionOpen('main', 'session-1.jsonl');
    expectCall('POST', '/api/session/open',
        body: {'session': 'main', 'name': 'session-1.jsonl'});

    pc.replies['POST /api/session/delete'] = (200, {'ok': true});
    await api.sessionDelete('main', 'session-1.jsonl');
    expectCall('POST', '/api/session/delete',
        body: {'session': 'main', 'name': 'session-1.jsonl'});
  });

  test('jobs: list, output, kill, background a tool', () async {
    pc.replies['GET /api/jobs'] = (
      200,
      {
        'jobs': [
          {
            'id': 3,
            'kind': 'shell',
            'label': 'npm test',
            'status': 'error',
            'started': 1700000000.7,
            'ended': 1700000009.2,
            'exit': 1,
          },
          {'id': 4, 'status': 'running', 'started': 1700000001.0, 'ended': null},
        ],
      }
    );
    final jobs = await api.jobs('main');
    expectCall('GET', '/api/jobs', query: {'session': 'main'});
    expect(jobs.first.id, 3);
    expect(jobs.first.label, 'npm test');
    expect(jobs.first.started, 1700000000);
    expect(jobs.first.ended, 1700000009);
    expect(jobs.first.exit, 1);
    expect(jobs.last.running, isTrue);
    expect(jobs.last.ended, isNull);
    expect(jobs.last.exit, isNull);

    pc.replies['GET /api/jobs/output'] =
        (200, {'ok': true, 'id': 3, 'text': 'out'});
    expect(await api.jobOutput('main', 3), 'out');
    expectCall('GET', '/api/jobs/output', query: {'session': 'main', 'id': '3'});

    pc.replies['POST /api/jobs/kill'] =
        (409, {'ok': false, 'error': 'job is not running'});
    await expectLater(
        api.killJob('main', 3), apiError(409, 'job is not running'));
    expectCall('POST', '/api/jobs/kill', body: {'session': 'main', 'id': 3});

    pc.replies['POST /api/tool/bg'] = (200, {'ok': true, 'id': 'call_1'});
    await api.toolToBackground('main', 'call_1');
    expectCall('POST', '/api/tool/bg',
        body: {'session': 'main', 'id': 'call_1'});
  });

  test('agents', () async {
    pc.replies['GET /api/agents'] = (
      200,
      {
        'agents': [
          {'id': 0, 'role': 'main', 'status': 'running'},
          {
            'id': 7,
            'parent': 0,
            'role': 'worker',
            'job': 'builder',
            'label': 'fix it',
            'status': 'done',
            'tool_calls': 5,
            'has_transcript': true,
          },
        ],
      }
    );
    final rows = await api.agents('main');
    expectCall('GET', '/api/agents', query: {'session': 'main'});
    expect(rows.first.isWorker, isFalse);
    expect(rows.last.workerId, 7);
    expect(rows.last.job, 'builder');
    expect(rows.last.toolCalls, 5);
    expect(rows.last.hasTranscript, isTrue);
  });

  test('imageBytes: PC images only', () async {
    pc.replies['GET /api/image/a.png'] = (200, <int>[137, 80, 78, 71]);
    expect(await api.imageBytes('/api/image/a.png?session=main'),
        [137, 80, 78, 71]);
    expectCall('GET', '/api/image/a.png', query: {'session': 'main'});

    final n = pc.seen.length;
    await expectLater(api.imageBytes('http://example.com/api/image/a.png'),
        throwsA(isA<ApiException>()));
    await expectLater(
        api.imageBytes('/api/config'), throwsA(isA<ApiException>()));
    expect(pc.seen.length, n, reason: 'refused before any request');

    pc.replies['GET /api/image/b.png'] =
        (404, {'ok': false, 'error': 'no such image'});
    await expectLater(
        api.imageBytes('/api/image/b.png'), apiError(404, 'no such image'));
  });

  test('uploads get the longer timeout', () async {
    final slow = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    slow.listen((req) async {
      await req.drain<void>();
      await Future<void>.delayed(const Duration(milliseconds: 400));
      req.response.write('{"ok": true}');
      await req.response.close();
    });
    final a = ChatApi(
      base: () => Uri.parse('http://127.0.0.1:${slow.port}'),
      token: () => 'tok',
      clientFactory: HttpClient.new,
      requestTimeout: const Duration(milliseconds: 100),
      uploadTimeout: const Duration(seconds: 10),
    );
    addTearDown(() async {
      a.close();
      await slow.close(force: true);
    });
    final r = await a.run('main', 'look', media: [
      OutMedia(name: 'a.png', mime: 'image/png', data: Uint8List(4)),
    ]);
    expect(r.queued, isFalse);
  });

  test('history: slow is fine while data comes, a stall is not', () async {
    var mode = '';
    final slow = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    slow.listen((req) async {
      if (mode == 'silent') return;
      final res = req.response..bufferOutput = false;
      try {
        res.write('{"ok": true, "seq": "e1:5", ');
        await res.flush();
        if (mode == 'stall') return;
        for (var i = 0; i < 10; i++) {
          await Future<void>.delayed(const Duration(milliseconds: 80));
          res.write(' ');
          await res.flush();
        }
        res.write('"rows": []}');
        await res.close();
      } catch (_) {
        // the client gave up
      }
    });
    ChatApi client([Duration total = const Duration(seconds: 30)]) {
      final a = ChatApi(
        base: () => Uri.parse('http://127.0.0.1:${slow.port}'),
        token: () => 'tok',
        clientFactory: HttpClient.new,
        requestTimeout: const Duration(milliseconds: 500),
        downloadTimeout: total,
      );
      addTearDown(a.close);
      return a;
    }

    addTearDown(() => slow.close(force: true));
    expect((await client().history('main')).seq, 'e1:5');
    await expectLater(
        client(const Duration(milliseconds: 200)).history('main'),
        throwsA(isA<SlowDownloadException>()));
    mode = 'stall';
    await expectLater(client().history('main'),
        throwsA(isA<SlowDownloadException>()));
    mode = 'silent';
    await expectLater(
        client().history('main'),
        throwsA(allOf(isA<TimeoutException>(),
            isNot(isA<SlowDownloadException>()))));
  });

  test('config, saveConfig and useProfile', () async {
    pc.replies['GET /api/config'] = (200, {'model': 'm1', 'safety': 'auto'});
    expect((await api.config())['model'], 'm1');
    expectCall('GET', '/api/config');

    pc.replies['POST /api/config'] = (
      200,
      {
        'model': 'm2',
        'updated': ['model'],
        'written': 'godgpt.json',
      }
    );
    final saved = await api.saveConfig({'model': 'm2', 'scope': 'user'});
    expectCall('POST', '/api/config', body: {'model': 'm2', 'scope': 'user'});
    expect(saved['updated'], ['model']);

    pc.replies['POST /api/profiles'] = (200, {'model': 'm3', 'name': 'Fast'});
    expect((await api.useProfile('Fast'))['model'], 'm3');
    expectCall('POST', '/api/profiles', body: {'action': 'use', 'name': 'Fast'});
  });

  test('chat model: read, set, busy', () async {
    final reply = {
      'ok': true,
      'session': 'c2',
      'override': true,
      'profile': 'Fast',
      'provider': 'openai',
      'base_url': 'http://x/v1',
      'model': 'm9',
      'context': 8192,
      'default': {'provider': 'ollama', 'base_url': '', 'model': 'm1'},
      'note': 'key missing',
    };
    pc.replies['GET /api/chat/c2/model'] = (200, reply);
    final m = await api.chatModel('c2');
    expectCall('GET', '/api/chat/c2/model');
    expect(m.json, reply);
    expect(m.isOverride, isTrue);
    expect(m.profile, 'Fast');
    expect(m.model, 'm9');
    expect(m.context, 8192);
    expect(m.projectDefault['model'], 'm1');
    expect(m.note, 'key missing');

    pc.replies['POST /api/chat/c2/model'] =
        (200, {'ok': true, 'override': false, 'profile': null, 'model': 'm1'});
    final d = await api.setChatModel('c2', {'reset': true});
    expectCall('POST', '/api/chat/c2/model', body: {'reset': true});
    expect(d.isOverride, isFalse);
    expect(d.profile, '');

    pc.replies['POST /api/chat/c2/model'] =
        (409, {'ok': false, 'error': 'chat is busy'});
    await expectLater(
        api.setChatModel('c2', {'reset': true}), apiError(409, 'chat is busy'));
  });

  test('listModels, providers, freeModels, saveProviderProfiles', () async {
    pc.replies['POST /api/models'] = (
      200,
      {
        'ok': true,
        'models': ['a', 'b'],
        'url': 'http://x/v1/models',
      }
    );
    final list = await api.listModels(
        provider: 'openai', baseUrl: 'http://x/v1', apiKey: 'k');
    expectCall('POST', '/api/models', body: {
      'provider': 'openai',
      'base_url': 'http://x/v1',
      'api_key': 'k',
    });
    expect(list.models, ['a', 'b']);
    pc.replies['POST /api/models'] =
        (200, {'ok': false, 'error': 'no base_url set'});
    await expectLater(api.listModels(provider: 'openai'),
        apiError(502, 'no base_url set'));

    pc.replies['GET /api/providers'] = (
      200,
      {
        'ok': true,
        'presets': [
          {'id': 'groq', 'label': 'Groq'},
        ],
      }
    );
    expect((await api.providers()).single['id'], 'groq');

    pc.replies['GET /api/free/models'] = (
      200,
      {
        'ok': true,
        'models': ['m'],
        'order': ['m'],
      }
    );
    expect(await api.freeModels('groq'), ['m']);
    expectCall('GET', '/api/free/models', query: {'preset': 'groq'});

    pc.replies['POST /api/providers/profiles'] = (
      200,
      {
        'ok': true,
        'created': <String>[],
        'errors': ['groq: needs a key'],
      }
    );
    await expectLater(
        api.saveProviderProfiles([
          {'id': 'groq'},
        ]),
        apiError(400, 'groq: needs a key'));
    expectCall('POST', '/api/providers/profiles', body: {
      'items': [
        {'id': 'groq'},
      ],
    });
  });

  test('mcp rows and restart', () async {
    final row = {
      'name': 'fs',
      'enabled': true,
      'running': true,
      'pid': 12,
      'tools': 2,
      'tool_names': ['r', 'w'],
      'last_error': null,
    };
    pc.replies['GET /api/mcp'] = (
      200,
      {
        'ok': true,
        'servers': [row],
      }
    );
    final s = (await api.mcp()).single;
    expect(s.name, 'fs');
    expect(s.tools, 2);
    expect(s.toolNames, ['r', 'w']);
    expect(s.lastError, '');

    pc.replies['POST /api/mcp/restart'] = (
      200,
      {
        'ok': true,
        'servers': [row],
      }
    );
    expect(await api.restartMcp('fs'), hasLength(1));
    expectCall('POST', '/api/mcp/restart', body: {'name': 'fs'});
    pc.replies['POST /api/mcp/restart'] =
        (200, {'ok': false, 'error': 'no MCP server', 'servers': <Object>[]});
    await expectLater(api.restartMcp('x'), apiError(502, 'no MCP server'));
  });

  test('refused routes give the typed phone-link error', () async {
    Matcher refused(int status) => throwsA(isA<PhoneLinkException>()
        .having((e) => e.status, 'status', status)
        .having((e) => e.message, 'message',
            'not available over the phone link'));
    await expectLater(api.mcp(), refused(404)); // no such route here
    pc.replies['GET /api/config'] = (403, {'ok': false, 'error': 'blocked'});
    await expectLater(api.config(), refused(403));
    // A missing chat is not a refused route.
    pc.replies['GET /api/jobs'] = (404, {'ok': false, 'error': 'no such chat'});
    await expectLater(api.jobs('gone'), apiError(404, 'no such chat'));
  });

  test('401 marks the PC unpaired once', () async {
    pc.replies['GET /api/config'] = (401, {'ok': false, 'error': 'no token'});
    await expectLater(api.config(), apiError(401, 'no token'));
    await expectLater(api.config(), apiError(401, 'no token'));
    expect(unauthorized, 1);
  });
}
