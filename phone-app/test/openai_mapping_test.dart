import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart' hide completion;
import 'package:godgpt_phone/llm/engine.dart';
import 'package:godgpt_phone/llm/llm_server.dart';
import 'package:godgpt_phone/llm/openai_mapping.dart';

class FakeEngine implements ChatEngine {
  List<ChatTurn>? lastTurns;
  int? lastMaxTokens;

  @override
  bool get ready => true;

  @override
  String get modelName => 'fake-gemma.litertlm';

  @override
  Stream<String> generate(List<ChatTurn> turns,
      {int maxTokens = 512, double? temperature}) async* {
    lastTurns = turns;
    lastMaxTokens = maxTokens;
    for (final t in ['Hel', 'lo']) {
      yield t;
    }
  }
}

const _key = 'test-key-123';

void main() {
  group('toTurns', () {
    test('system merged into first user turn, assistant -> model, list content',
        () {
      final turns = toTurns({
        'model': 'x',
        'tools': [],
        'tool_choice': 'auto',
        'messages': [
          {'role': 'system', 'content': 'Be brief.'},
          {
            'role': 'user',
            'content': [
              {'type': 'text', 'text': 'Hi'},
              {
                'type': 'image_url',
                'image_url': {'url': 'data:x'},
              },
            ],
          },
          {'role': 'assistant', 'content': 'Hello!'},
          {'role': 'user', 'content': 'How are you?'},
          {'role': 'tool', 'content': '42'},
        ],
      });
      expect(turns.map((t) => t.role).toList(), ['user', 'model', 'user']);
      expect(turns[0].text, 'Be brief.\n\nHi');
      expect(turns[1].text, 'Hello!');
      expect(turns[2].text, 'How are you?\n\nTool result: 42');
    });

    test('ends with a user turn and rejects empty requests', () {
      final t = toTurns({
        'messages': [
          {'role': 'user', 'content': 'a'},
          {'role': 'assistant', 'content': 'b'},
        ],
      });
      expect(t.last.role, 'user');
      expect(() => toTurns({'messages': []}), throwsFormatException);
      expect(() => toTurns({}), throwsFormatException);
    });
  });

  test('completion shape and usage', () {
    final c = completion('chatcmpl-1', 'm', 'Hello', const [
      ChatTurn('user', '12345678'),
    ]);
    expect(c['object'], 'chat.completion');
    final choice = (c['choices'] as List).single as Map;
    expect(choice['message'], {'role': 'assistant', 'content': 'Hello'});
    expect(choice['finish_reason'], 'stop');
    expect(c['usage'],
        {'prompt_tokens': 2, 'completion_tokens': 2, 'total_tokens': 4});
    final ch = chunk('chatcmpl-1', 'm', 'x');
    expect(ch['object'], 'chat.completion.chunk');
  });

  group('LlmServer', () {
    late LlmServer server;
    late FakeEngine engine;
    late int port;
    late HttpClient client;

    setUp(() async {
      engine = FakeEngine();
      server = LlmServer(engine: engine, apiKey: () => _key);
      port = await server.start(address: InternetAddress.loopbackIPv4, port: 0);
      client = HttpClient();
    });

    tearDown(() async {
      client.close(force: true);
      await server.stop();
    });

    Future<(int, String)> send(String method, String path,
        {String? key, Object? body}) async {
      final rq = await client.openUrl(
          method, Uri.parse('http://127.0.0.1:$port$path'));
      if (key != null) rq.headers.set('authorization', 'Bearer $key');
      if (body != null) {
        rq.headers.contentType = ContentType.json;
        rq.write(body is String ? body : jsonEncode(body));
      }
      final res = await rq.close();
      return (res.statusCode, await utf8.decoder.bind(res).join());
    }

    final chatBody = {
      'model': 'whatever',
      'messages': [
        {'role': 'user', 'content': 'hi'},
      ],
      'max_tokens': 7,
    };

    test('401 without a key, 401 with a wrong key', () async {
      final (s1, b1) = await send('GET', '/v1/models');
      expect(s1, 401);
      expect((jsonDecode(b1) as Map)['error']['code'], 'invalid_api_key');
      final (s2, _) = await send('POST', '/v1/chat/completions',
          key: 'nope', body: chatBody);
      expect(s2, 401);
    });

    test('/health needs no key', () async {
      final (s, b) = await send('GET', '/health');
      expect(s, 200);
      expect(jsonDecode(b),
          {'ok': true, 'ready': true, 'model': 'fake-gemma.litertlm'});
    });

    test('/v1/models lists the model', () async {
      final (s, b) = await send('GET', '/v1/models', key: _key);
      expect(s, 200);
      final data = (jsonDecode(b) as Map)['data'] as List;
      expect((data.single as Map)['id'], 'fake-gemma.litertlm');
    });

    test('stream=true sends role chunk, 2 content chunks, stop, [DONE]',
        () async {
      final (s, b) = await send('POST', '/v1/chat/completions',
          key: _key, body: {...chatBody, 'stream': true});
      expect(s, 200);
      expect(b.trimRight().endsWith('data: [DONE]'), isTrue, reason: b);
      final events = b
          .split('\n\n')
          .where((e) => e.startsWith('data: ') && e != 'data: [DONE]')
          .map((e) => jsonDecode(e.substring(6)) as Map)
          .toList();
      final deltas = [
        for (final e in events) ((e['choices'] as List).single as Map),
      ];
      expect((deltas.first['delta'] as Map)['role'], 'assistant');
      final contents = [
        for (final d in deltas)
          if (((d['delta'] as Map)['content'] as String?)?.isNotEmpty ?? false)
            (d['delta'] as Map)['content'],
      ];
      expect(contents, ['Hel', 'lo']);
      expect(deltas.last['finish_reason'], 'stop');
      expect(engine.lastMaxTokens, 7);
    });

    test('stream=false returns Hello', () async {
      final (s, b) = await send('POST', '/v1/chat/completions',
          key: _key, body: chatBody);
      expect(s, 200);
      final j = jsonDecode(b) as Map;
      expect(j['object'], 'chat.completion');
      expect((j['choices'] as List).single['message']['content'], 'Hello');
    });

    test('bad JSON -> 400, unknown route -> 404', () async {
      final (s1, _) = await send('POST', '/v1/chat/completions',
          key: _key, body: '{not json');
      expect(s1, 400);
      final (s2, _) = await send('GET', '/v1/nope', key: _key);
      expect(s2, 404);
    });

    test('concurrent requests are serialized and all succeed', () async {
      final results = await Future.wait([
        for (var i = 0; i < 3; i++)
          send('POST', '/v1/chat/completions', key: _key, body: chatBody),
      ]);
      for (final (s, b) in results) {
        expect(s, 200);
        expect(b, contains('Hello'));
      }
    });
  });
}
