import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/llm/engine.dart';
import 'package:godgpt_phone/llm/llm_server.dart';
import 'package:godgpt_phone/net/api_client.dart';
import 'package:godgpt_phone/net/discovery.dart';
import 'package:godgpt_phone/net/pair_code.dart';
import 'package:godgpt_phone/net/pc_store.dart';

/// Independent HMAC-SHA256 (RFC 2104 by hand on crypto's sha256), used to
/// cross-check the production code (which uses crypto's Hmac class).
List<int> _hmacSha256ByHand(List<int> key, List<int> msg) {
  const block = 64;
  var k = key.length > block ? sha256.convert(key).bytes : key;
  k = [...k, ...List<int>.filled(block - k.length, 0)];
  final inner = sha256
      .convert([...k.map((b) => b ^ 0x36), ...msg]).bytes;
  return sha256.convert([...k.map((b) => b ^ 0x5c), ...inner]).bytes;
}

String _codeByHand(String nonceHex, String fp) {
  final key = [
    for (var i = 0; i < nonceHex.length; i += 2)
      int.parse(nonceHex.substring(i, i + 2), radix: 16),
  ];
  final d = _hmacSha256ByHand(key, ascii.encode(fp));
  final v = ByteData.sublistView(Uint8List.fromList(d)).getUint32(0);
  return (v % 1000000).toString().padLeft(6, '0');
}

final String _fpA = 'a' * 64;
final String _fpB = 'b' * 64;

PairedPc _pc({String scheme = 'https', String? fp, String token = 'tok'}) =>
    PairedPc(
      id: 'pc1',
      name: 'PC',
      ip: '192.168.1.20',
      port: 8723,
      scheme: scheme,
      fp: fp ?? _fpA,
      token: token,
    );

class _ReadyEngine implements ChatEngine {
  @override
  bool get ready => true;
  @override
  String get modelName => 'fake.litertlm';
  @override
  Stream<String> generate(List<ChatTurn> turns,
      {int maxTokens = 512, double? temperature}) async* {
    yield 'ok';
  }
}

const _key = 'k-413';

/// Sends [head] then [chunks] one by one over a raw socket, stops sending as
/// soon as the server answers, returns the raw response text.
Future<String> _raw(int port, String head, Iterable<List<int>> chunks) async {
  final s = await Socket.connect(InternetAddress.loopbackIPv4, port);
  final got = BytesBuilder();
  final closed = Completer<void>();
  s.listen(got.add,
      onDone: () => closed.isCompleted ? null : closed.complete(),
      onError: (Object _) => closed.isCompleted ? null : closed.complete(),
      cancelOnError: true);
  try {
    s.add(ascii.encode(head));
    await s.flush();
    for (final c in chunks) {
      if (got.isNotEmpty || closed.isCompleted) break;
      s.add(c);
      await s.flush();
    }
  } catch (_) {
    // server closed early: fine, we only need its response
  }
  await closed.future.timeout(const Duration(seconds: 10));
  s.destroy();
  return latin1.decode(got.takeBytes());
}

void main() {
  group('H2 pairing code', () {
    const nonce = '00112233445566778899aabbccddeeff';

    test('test vector (nonce 0011..eeff, fp a*64) = 878128', () {
      // 878128 cross-checked with Python hmac/hashlib:
      // HMAC = 5351ed70..., 0x5351ed70 = 1397878128 -> % 1e6 = 878128.
      expect(pairCode(nonce, _fpA), '878128');
      expect(_codeByHand(nonce, _fpA), '878128');
    });

    test('doc vectors (docs/PHONE_PAIRING.md:21-22)', () {
      final fpDoc = sha256
          .convert(utf8.encode('GodGPT pairing test vector'))
          .toString();
      expect(fpDoc,
          'dbf840c8e7a37c3ccff13bc01f18e9687ee23280d8954cec34695efa5d260cef');
      expect(pairCode(nonce, fpDoc), '389771');
      expect(_codeByHand(nonce, fpDoc), '389771');
      final fpZero = '0' * 64;
      expect(pairCode(nonce, fpZero), '366338');
      expect(_codeByHand(nonce, fpZero), '366338');
    });

    test('matches an independent HMAC for other inputs', () {
      for (final n in [nonce, 'ff' * 16, newNonceHex()]) {
        for (final fp in [_fpA, _fpB, '0123456789abcdef' * 4]) {
          expect(pairCode(n, fp), _codeByHand(n, fp), reason: '$n / $fp');
        }
      }
    });

    test('code is 6 digits and depends on the fingerprint', () {
      final c = pairCode(nonce, _fpA);
      expect(c, matches(RegExp(r'^\d{6}$')));
      expect(pairCode(nonce, _fpB), isNot(c));
    });

    test('nonce is 16 random bytes as 32 hex chars', () {
      final a = newNonceHex();
      expect(a, matches(RegExp(r'^[0-9a-f]{32}$')));
      expect(newNonceHex(), isNot(a));
    });

    test('server code normalized for comparison', () {
      expect(normalizeCode(78128), '078128');
      expect(normalizeCode('878128'), '878128');
    });
  });

  group('discovery', () {
    test('probe is padded to >= 300 UTF-8 bytes (server drops < 256)', () {
      final p = Discovery.buildProbe();
      expect(p.length, greaterThanOrEqualTo(300));
      expect(p.length, greaterThanOrEqualTo(256));
      final j = jsonDecode(utf8.decode(p)) as Map<String, dynamic>;
      expect(j['t'], 'discover');
      expect(j['v'], 1);
      expect(j['pad'], matches(RegExp(r'^x+$')));
    });

    List<int> reply(Map<String, Object?> m) =>
        utf8.encode(jsonEncode({'t': 'godgpt', 'v': 1, 'id': 'pc1', ...m}));

    test('accepts only https + 64 lowercase hex fp', () {
      final ok = Discovery.parseReply(
          reply({'port': 8723, 'scheme': 'https', 'fp': _fpA}), '10.0.0.2')!;
      expect(ok.acceptable, isTrue);
      expect(ok.port, 8723);
      for (final bad in <Map<String, Object?>>[
        {'port': 8723, 'scheme': 'http', 'fp': _fpA},
        {'port': 8723, 'scheme': 'https', 'fp': ''},
        {'port': 8723, 'scheme': 'https', 'fp': 'A' * 64},
        {'port': 8723, 'scheme': 'https', 'fp': 'a' * 63},
        {'port': 8723, 'scheme': 'https'},
      ]) {
        final s = Discovery.parseReply(reply(bad), '10.0.0.2');
        expect(s?.acceptable, isFalse, reason: '$bad');
      }
    });
  });

  group('L8 downgrade refusal', () {
    test('same https + fp: only ip/port may move', () {
      final pc = _pc();
      expect(
          decideAddressUpdate(pc,
              ip: '192.168.1.20', port: 8723, scheme: 'https', fp: _fpA),
          AddressUpdate.unchanged);
      expect(
          decideAddressUpdate(pc,
              ip: '192.168.1.99', port: 9000, scheme: 'https', fp: _fpA),
          AddressUpdate.moved);
    });

    test('http reply is refused (no downgrade)', () {
      expect(
          decideAddressUpdate(_pc(),
              ip: '192.168.1.20', port: 8723, scheme: 'http', fp: _fpA),
          AddressUpdate.refused);
      expect(
          decideAddressUpdate(_pc(),
              ip: '192.168.1.20', port: 8723, scheme: 'http', fp: ''),
          AddressUpdate.refused);
    });

    test('changed or malformed fp is refused (no silent re-pin)', () {
      expect(
          decideAddressUpdate(_pc(),
              ip: '192.168.1.20', port: 8723, scheme: 'https', fp: _fpB),
          AddressUpdate.refused);
      expect(
          decideAddressUpdate(_pc(),
              ip: '192.168.1.20', port: 8723, scheme: 'https', fp: 'A' * 64),
          AddressUpdate.refused);
    });

    test('PC paired over http (v1) needs re-pair and is refused', () {
      final legacy = _pc(scheme: 'http', fp: '');
      expect(legacy.needsRepair, isTrue);
      expect(legacy.usable, isFalse);
      expect(
          decideAddressUpdate(legacy,
              ip: '192.168.1.20', port: 8723, scheme: 'https', fp: _fpA),
          AddressUpdate.refused);
    });

    test('refusal reason flags Needs re-pair; healthy PC is usable', () {
      final pc = _pc();
      expect(pc.usable, isTrue);
      expect(pc.needsRepair, isFalse);
      pc.repairReason = 'cert changed';
      expect(pc.needsRepair, isTrue);
      expect(pc.usable, isFalse);
    });

    test('ApiClient refuses non-https or unpinned PCs before connecting', () {
      expect(
          ApiClient(scheme: 'http', ip: '127.0.0.1', port: 1, fp: _fpA)
              .getJson('/api/devices'),
          throwsA(isA<InsecurePcException>()));
      expect(
          ApiClient(scheme: 'https', ip: '127.0.0.1', port: 1, fp: '')
              .getJson('/api/devices'),
          throwsA(isA<InsecurePcException>()));
    });
  });

  group('M5 tokens', () {
    test('stored PC JSON never contains the token', () {
      final j = _pc(token: 'secret-token').toJson();
      expect(j.containsKey('token'), isFalse);
      expect(jsonEncode(j), isNot(contains('secret-token')));
    });

    test('PC without a token (memory-only last session) needs re-pair', () {
      final pc = PairedPc.fromJson(_pc().toJson());
      expect(pc.token, '');
      expect(pc.needsRepair, isTrue);
    });
  });

  group('L1 413 over 1 MB', () {
    test('readCapped stops as soon as the cap is passed', () async {
      var pulled = 0;
      int? pulledAtError;
      Stream<List<int>> body() async* {
        for (var i = 0; i < 100; i++) {
          pulled++;
          yield List<int>.filled(64 * 1024, 0x61);
        }
      }

      await expectLater(
          LlmServer.readCapped(body(), LlmServer.maxBodyBytes)
              .whenComplete(() => pulledAtError = pulled),
          throwsA(isA<BodyTooLargeException>()));
      // 16 * 64 KiB = 1 MiB fits, the 17th exceeds: fails right there
      // (the rest is drained and discarded, not buffered).
      expect(pulledAtError, inInclusiveRange(17, 18));
      final ok = await LlmServer.readCapped(
          Stream.value(List<int>.filled(LlmServer.maxBodyBytes, 1)),
          LlmServer.maxBodyBytes);
      expect(ok.length, LlmServer.maxBodyBytes);
    });

    late LlmServer server;
    late int port;
    setUp(() async {
      server = LlmServer(engine: _ReadyEngine(), apiKey: () => _key);
      port = await server.start(address: InternetAddress.loopbackIPv4, port: 0);
    });
    tearDown(() => server.stop());

    const path = 'POST /v1/chat/completions HTTP/1.1\r\n'
        'Host: localhost\r\n'
        'Authorization: Bearer $_key\r\n'
        'Content-Type: application/json\r\n';

    test('declared Content-Length over 1 MB -> 413', () async {
      final r = await _raw(port, '${path}Content-Length: 2000000\r\n\r\n',
          [utf8.encode('{"messages":[')]);
      expect(r, startsWith('HTTP/1.1 413'));
      expect(r, contains('request_too_large'));
    });

    test('chunked body over 1 MB -> 413 while streaming', () async {
      final piece = List<int>.filled(64 * 1024, 0x20);
      final chunk = [
        ...ascii.encode('${piece.length.toRadixString(16)}\r\n'),
        ...piece,
        ...ascii.encode('\r\n'),
      ];
      final r = await _raw(port, '${path}Transfer-Encoding: chunked\r\n\r\n',
          List.filled(40, chunk)); // up to 2.5 MB offered, never terminated
      expect(r, startsWith('HTTP/1.1 413'));
    });

    test('body under 1 MB still works', () async {
      final c = HttpClient();
      final rq = await c.postUrl(Uri.parse('http://127.0.0.1:$port/v1/chat/completions'));
      rq.headers.set(HttpHeaders.authorizationHeader, 'Bearer $_key');
      rq.headers.contentType = ContentType.json;
      rq.write(jsonEncode({
        'messages': [
          {'role': 'user', 'content': 'x' * 500000},
        ],
      }));
      final res = await rq.close();
      await res.drain<void>();
      c.close(force: true);
      expect(res.statusCode, 200);
    });
  });
}
