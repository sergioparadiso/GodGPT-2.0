import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/net/api_client.dart' show ApiException;

void main() {
  test('folders: list, switch and refusal', () async {
    final srv = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    addTearDown(() => srv.close(force: true));
    final posted = <Object?>[];
    srv.listen((req) async {
      final text = await utf8.decodeStream(req);
      Object reply = {
        'ok': true,
        'folders': [
          {'path': '/a', 'name': 'a', 'source': 'home', 'current': true},
          {'path': '/b', 'name': 'b', 'source': 'running', 'port': 8717},
          {'path': '/c', 'name': 'c', 'source': 'recent'},
          {'name': 'no path'},
        ],
      };
      if (req.method == 'POST') {
        final body = jsonDecode(text) as Map;
        posted.add(body['path']);
        if (body['path'] == '/x') {
          req.response.statusCode = 400;
          reply = {'ok': false, 'error': 'not one of your folders'};
        } else {
          reply = {'ok': true, 'root': '/b', 'mode': 'attached'};
        }
      }
      req.response.headers.contentType = ContentType.json;
      req.response.write(jsonEncode(reply));
      await req.response.close();
    });
    final api = ChatApi(
      base: () => Uri.parse('http://127.0.0.1:${srv.port}'),
      token: () => 'tok',
      clientFactory: HttpClient.new,
    );
    final list = await api.folders();
    expect(list.map((f) => f.path), ['/a', '/b', '/c']);
    expect(list.map((f) => f.open), [true, true, false]);
    expect(list.first.current, isTrue);
    expect(await api.switchFolder('/b'), '/b');
    await expectLater(
        api.switchFolder('/x'),
        throwsA(isA<ApiException>()
            .having((e) => e.message, 'message', contains('not one of your'))));
    expect(posted, ['/b', '/x']);
  });
}
