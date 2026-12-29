import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/attachments.dart' show OutMedia;
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/chat/chat_controller.dart';
import 'package:godgpt_phone/chat/chat_models.dart';
import 'package:godgpt_phone/chat/chat_stream.dart';

String _frame(String event, Object data, {String? id}) =>
    '${id == null ? '' : 'id: $id\n'}event: $event\ndata: ${jsonEncode(data)}\n\n';

/// Loopback stand-in for the PC: scripted /api/history and /api/events, and
/// an /api/run that echoes on the open event streams like the server does.
class _FakePc {
  _FakePc({required this.histories, required this.events});

  final List<Map<String, dynamic>> histories;

  /// Body of the n-th /api/events connection. Earlier ones are closed after
  /// their body (forcing a reconnect); the last one (and later ones) stay open.
  final List<String> events;
  final List<String?> sinces = [];
  final List<String?> lastIds = [];
  final List<Map<String, dynamic>> runs = [];
  final List<String?> runOrigins = [];
  final List<HttpResponse> openStreams = [];
  int historyCalls = 0;

  /// /api/history starts to answer and then stops.
  bool stallHistory = false;
  int _seq = 100;
  final Map<String, dynamic> state = {
    'busy': false,
    'model': 'm1',
    'chats': [
      {'id': 'main', 'title': 'Main', 'busy': false, 'messages': 3},
    ],
  };
  late final HttpServer server;

  Uri get base => Uri.parse('http://127.0.0.1:${server.port}');

  Future<void> start() async {
    server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    server.listen((req) => _handle(req));
  }

  Future<void> stop() => server.close(force: true);

  /// Scripted (status, reply) per path; checked before the built-in routes.
  final Map<String, (int, Object) Function(Map<String, dynamic> body)> routes =
      {};

  /// Every request as 'METHOD /path'.
  final List<String> requests = [];

  int count(String path) => requests.where((r) => r.endsWith(' $path')).length;

  /// Sends one ring event on every open stream.
  Future<void> push(String event, Object data) async {
    final frame = _frame(event, data, id: 'e9:${++_seq}');
    for (final r in openStreams) {
      r.write(frame);
      await r.flush();
    }
  }

  Future<void> _handle(HttpRequest req) async {
    final path = req.uri.path;
    requests.add('${req.method} $path');
    final route = routes[path];
    if (route != null) {
      final text = await utf8.decoder.bind(req).join();
      final (code, reply) = route(text.isEmpty
          ? <String, dynamic>{}
          : jsonDecode(text) as Map<String, dynamic>);
      req.response.statusCode = code;
      await _json(req, reply);
    } else if (path == '/api/history') {
      final i =
          historyCalls < histories.length ? historyCalls : histories.length - 1;
      historyCalls++;
      if (stallHistory) {
        req.response.bufferOutput = false;
        req.response.write('{"ok": true,');
        await req.response.flush();
        return; // the rest never comes
      }
      await _json(req, histories[i]);
    } else if (path == '/api/state') {
      await _json(req, state);
    } else if (path == '/api/chats') {
      await _json(req, {'ok': true, 'chats': state['chats']});
    } else if (path == '/api/run') {
      final body = jsonDecode(await utf8.decoder.bind(req).join())
          as Map<String, dynamic>;
      runs.add(body);
      runOrigins.add(req.headers.value('origin'));
      req.response.statusCode = 202;
      await _json(req, {'ok': true});
      for (final r in openStreams) {
        r.write(_frame('user_msg', {'text': body['text'], 'media': 0},
            id: 'e9:${++_seq}'));
        r.write(_frame('delta', {'text': 'ech'}, id: 'e9:${++_seq}'));
        r.write(_frame('done', {'text': 'echo'}, id: 'e9:${++_seq}'));
        await r.flush();
      }
    } else if (path == '/api/events') {
      final n = sinces.length;
      sinces.add(req.uri.queryParameters['since']);
      lastIds.add(req.headers.value('last-event-id'));
      final res = req.response
        ..statusCode = 200
        ..bufferOutput = false;
      res.headers.contentType =
          ContentType('text', 'event-stream', charset: 'utf-8');
      res.write(': connected\n\n'); // flush headers even with no events
      if (n < events.length) res.write(events[n]);
      await res.flush();
      if (n < events.length - 1) {
        await res.close();
      } else {
        openStreams.add(res);
      }
    } else {
      req.response.statusCode = 404;
      await req.response.close();
    }
  }

  Future<void> _json(HttpRequest req, Object body) async {
    req.response.headers.contentType = ContentType.json;
    req.response.write(jsonEncode(body));
    await req.response.close();
  }
}

ChatController _controller(
  _FakePc pc, {
  Duration pollEvery = const Duration(seconds: 4),
  Duration reconnectAfter = const Duration(seconds: 15),
  Duration requestTimeout = kChatRequestTimeout,
}) =>
    ChatController(
      api: ChatApi(
        base: () => pc.base,
        token: () => 'tok',
        clientFactory: HttpClient.new,
        requestTimeout: requestTimeout,
      ),
      notifyEvery: const Duration(milliseconds: 5),
      pollEvery: pollEvery,
      followEvery: const Duration(milliseconds: 20),
      reconnectAfter: reconnectAfter,
      streamFactory: (c) => ChatStream(
        connector: c,
        minBackoff: const Duration(milliseconds: 20),
        jitter: 0,
      ),
    );

List<String> _transcript(ChatController c) => [
      for (final it in c.items)
        switch (it) {
          UserItem u => 'user:${u.text}',
          AssistantItem a => 'assistant:${a.text}',
          ToolItem t =>
            'tool:${t.name}:${t.running ? 'running' : (t.ok == true ? 'ok' : 'fail')}',
          NoteItem n => 'note:${n.kind.name}:${n.text}',
          DraftItem d => 'draft:${d.name}',
          DiffItem d => 'diff:${d.path}:+${d.adds}-${d.dels}',
          RunSummaryItem s => 'summary:${s.calls}/${s.tools}',
        },
    ];

Future<void> _until(bool Function() ok,
    {Duration timeout = const Duration(seconds: 5),
    String Function()? describe}) async {
  final end = DateTime.now().add(timeout);
  while (!ok()) {
    if (DateTime.now().isAfter(end)) {
      fail('timed out waiting for a condition ${describe?.call() ?? ''}');
    }
    await Future<void>.delayed(const Duration(milliseconds: 10));
  }
}

const _plan = {
  'items': [
    {'content': 'step one', 'status': 'doing'},
    {'content': 'step two', 'status': 'pending'},
  ],
};

const _ask = {
  'id': 7,
  'question': 'Proceed?',
  'options': ['yes', 'no'],
};

void main() {
  test('history replay then live events, without duplicates', () async {
    final pc = _FakePc(histories: [
      {
        'ok': true,
        'messages': 4,
        'seq': 'e1:5',
        'rows': [
          {'role': 'user', 'text': 'hi', 'ts': 1},
          {'role': 'assistant', 'text': 'hello', 'ts': 2},
          {
            'role': 'tool',
            'name': 'read_file',
            'args': {'path': 'a.txt'},
            'ok': true,
            'result': 'abc',
            'id': 't1',
            'mi': 3,
            'len': 3,
          },
          {'role': 'user', 'text': 'next', 'ts': 3},
        ],
        'live': {'text': 'par', 'reasoning': ''},
      },
    ], events: [
      [
        // Ring events at or before the snapshot seq: dropped by seq.
        _frame('user_msg', {'text': 'next'}, id: 'e1:4'),
        _frame('delta', {'text': 'par'}, id: 'e1:5'),
        // Connect-time replays (no id).
        _frame('plan', _plan),
        _frame('ask_req', _ask),
        // Snapshot/stream overlap: already in the history rows.
        _frame('user_msg', {'text': 'next'}, id: 'e1:6'),
        _frame('delta', {'text': 'tial'}, id: 'e1:7'),
        // A worker's event stays out of the main transcript.
        _frame('delta', {'text': 'WORKER', 'agent': {'id': 'w1'}}, id: 'e1:8'),
        _frame('brand_new_event', {'x': 1}, id: 'e1:9'),
        _frame('done', {'text': 'partial answer'}, id: 'e1:10'),
      ].join(),
      [
        // After the reconnect: replays again, then one duplicate ring event.
        _frame('ask_req', _ask),
        _frame('plan', _plan),
        _frame('done', {'text': 'partial answer'}, id: 'e1:10'),
        _frame('user_msg', {'text': 'more'}, id: 'e1:11'),
        _frame('tool_start',
            {'name': 'run_command', 'id': 't2', 'args': {'command': 'ls'}},
            id: 'e1:12'),
        _frame('tool_output', {'stream': 'stdout', 'text': 'x.txt\n'},
            id: 'e1:13'),
        _frame(
            'tool_end',
            {
              'name': 'run_command',
              'id': 't2',
              'ok': true,
              'result': 'x.txt',
              'len': 5,
            },
            id: 'e1:14'),
        _frame('done', {'text': 'ok'}, id: 'e1:15'),
      ].join(),
    ]);
    await pc.start();
    final c = _controller(pc);
    await c.start();
    await _until(
        () => _transcript(c).length == 8 &&
            _transcript(c).last == 'assistant:ok',
        describe: () =>
            '${_transcript(c)} sinces=${pc.sinces} conn=${c.conn} busy=${c.busy}');
    await Future<void>.delayed(const Duration(milliseconds: 100));

    expect(_transcript(c), [
      'user:hi',
      'assistant:hello',
      'tool:read_file:ok',
      'user:next',
      'assistant:partial answer',
      'user:more',
      'tool:run_command:ok',
      'assistant:ok',
    ]);
    expect(c.asks.keys, [7]);
    expect(c.asks[7]!.options, ['yes', 'no']);
    expect(c.todos.map((t) => t.content), ['step one', 'step two']);
    expect((c.items[6] as ToolItem).output, 'x.txt\n');
    expect(pc.historyCalls, 1);
    expect(pc.sinces, ['e1:5', 'e1:10']);
    expect(pc.lastIds, ['e1:5', 'e1:10']);
    expect(c.stream!.duplicatesDropped, 3);
    expect(c.busy, isFalse);
    expect(c.conn, ConnState.online);
    expect(c.model, 'm1');

    c.dispose();
    await pc.stop();
  });

  test('resync reloads history and resumes from its seq', () async {
    final pc = _FakePc(histories: [
      {
        'ok': true,
        'seq': 'e1:3',
        'rows': [
          {'role': 'user', 'text': 'a'},
        ],
      },
      {
        'ok': true,
        'seq': 'e2:1',
        'rows': [
          {'role': 'user', 'text': 'a'},
          {'role': 'assistant', 'text': 'b'},
          {'role': 'user', 'text': 'c'},
        ],
      },
    ], events: [
      'id: e2:1\nevent: resync\ndata: {"reason":"epoch"}\n\n',
      _frame('done', {'text': 'd'}, id: 'e2:2'),
    ]);
    await pc.start();
    final c = _controller(pc);
    await c.start();
    await _until(() => _transcript(c).length == 4);
    await Future<void>.delayed(const Duration(milliseconds: 100));

    expect(_transcript(c),
        ['user:a', 'assistant:b', 'user:c', 'assistant:d']);
    expect(pc.historyCalls, 2);
    expect(pc.sinces, ['e1:3', 'e2:1']);
    expect(c.conn, ConnState.online);

    c.dispose();
    await pc.stop();
  });

  /// A started controller, online, with the first state reply applied.
  Future<ChatController> open(
    _FakePc pc, {
    Duration pollEvery = const Duration(seconds: 4),
    Duration reconnectAfter = const Duration(seconds: 15),
  }) async {
    await pc.start();
    final c = _controller(pc,
        pollEvery: pollEvery, reconnectAfter: reconnectAfter);
    addTearDown(() async {
      c.dispose();
      await pc.stop();
    });
    await c.start();
    await _until(
        () =>
            pc.openStreams.isNotEmpty &&
            c.conn == ConnState.online &&
            c.model == 'm1',
        describe: () => 'open=${pc.openStreams.length} conn=${c.conn}');
    return c;
  }

  _FakePc idlePc([List<Map<String, dynamic>>? histories]) => _FakePc(
        histories: histories ??
            [
              {'ok': true, 'seq': 'e9:100', 'rows': <Object>[]},
            ],
        events: [''],
      );

  test('submit steers while busy and dedupes the echo', () async {
    final pc = idlePc();
    final steers = <Map<String, dynamic>>[];
    pc.state['busy'] = true;
    pc.routes['/api/steer'] = (b) {
      steers.add(b);
      return (200, {'ok': true, 'steered': true});
    };
    final c = await open(pc);
    expect(c.busy, isTrue);
    expect(c.runStartedAt, isNotNull);

    expect(await c.submit(' also this '), isTrue);
    await pc.push('user_msg', {'text': 'also this', 'media': 0});
    await _until(() => !(c.items.last as UserItem).local);

    expect(steers, [
      {'text': 'also this', 'session': 'main', 'swarm': false},
    ]);
    expect(pc.runs, isEmpty);
    expect(_transcript(c), ['user:also this']);
  });

  test('submit retries a 409 with media as a steer', () async {
    final pc = idlePc();
    final steers = <Map<String, dynamic>>[];
    pc.routes['/api/run'] = (_) => (409, {'ok': false, 'error': 'busy'});
    pc.routes['/api/steer'] = (b) {
      steers.add(b);
      return (200, {'ok': true, 'steered': true});
    };
    final c = await open(pc);
    final ok = await c.submit('look', media: [
      OutMedia(
          name: 'a.png',
          mime: 'image/png',
          data: Uint8List.fromList([1, 2, 3])),
    ]);

    expect(ok, isTrue);
    expect(pc.count('/api/run'), 1);
    expect(steers.single['media'], hasLength(1));
    expect((c.items.single as UserItem).images, hasLength(1));
    expect(c.busy, isTrue);
  });

  test('a failed submit removes the bubble and shows why', () async {
    final pc = idlePc();
    pc.routes['/api/run'] = (_) => (409, {'ok': false, 'error': 'nope'});
    final c = await open(pc);

    expect(await c.submit('hi'), isFalse); // text only: no steer retry
    expect(_transcript(c), hasLength(1));
    expect(_transcript(c).single, startsWith('note:error:Send failed'));
    expect(c.busy, isFalse);
  });

  test('an inbox reply marks the message queued until the run ends', () async {
    final pc = idlePc();
    pc.routes['/api/run'] = (_) => (202, {'ok': true, 'inbox': 1});
    final c = await open(pc);

    expect(await c.submit('later'), isTrue);
    final item = c.items.first as UserItem;
    expect(item.queued, isTrue);
    await pc.push('done', {'text': 'ok'});
    await _until(() => !c.busy);
    expect(item.queued, isFalse);
  });

  test('toggleSwarm stores the choice and rolls back on failure', () async {
    final pc = idlePc();
    pc.routes['/api/swarm'] = (b) => (200, {'ok': true, 'swarm': b['swarm']});
    final c = await open(pc);
    await c.toggleSwarm();
    expect(c.swarm, isTrue);

    pc.state['swarm'] = true;
    pc.routes['/api/swarm'] = (_) => (500, {'ok': false, 'error': 'disk'});
    await c.toggleSwarm();
    expect(c.swarm, isTrue);
    expect(_transcript(c).last, contains('Could not save the swarm choice'));
  });

  test('job events, output and cancel', () async {
    final pc = idlePc();
    final kills = <Map<String, dynamic>>[];
    pc.routes['/api/jobs/kill'] = (b) {
      kills.add(b);
      return (200, {'ok': true});
    };
    pc.routes['/api/jobs/output'] =
        (_) => (200, {'ok': true, 'text': 'job 3 header\nall\nof it'});
    final c = await open(pc);

    await pc.push('job', {
      'job': {'id': 3, 'kind': 'cmd', 'label': 'build', 'status': 'running'},
      'agent': {'id': 1},
    });
    await pc.push('job_output', {'job': 3, 'stream': 'stdout', 'text': 'a'});
    await pc.push('job_output', {'job': 3, 'stream': 'stderr', 'text': 'b'});
    await _until(() => c.jobText(3) == 'ab');
    expect(c.jobs[3]!.running, isTrue);

    await c.loadJobOutput(3, full: true);
    expect(c.jobText(3), 'all\nof it');
    await c.killJob(3);
    expect(kills.single['id'], 3);

    await pc.push('job', {
      'job': {'id': 3, 'kind': 'cmd', 'label': 'build', 'status': 'stopped'},
    });
    await _until(() => !c.jobs[3]!.running);
    expect(c.items, isEmpty);
    expect(c.workersOrdered, isEmpty);
  });

  test('worker events update the worker, never the transcript', () async {
    final pc = idlePc();
    final c = await open(pc);
    const boss = {'id': 1, 'uid': 'u1', 'job': 'manager', 'label': 'x: lead'};
    const sub = {'id': 2, 'uid': 'u2', 'job': 'tester', 'parent': 1};

    await pc.push('info', {'text': '#1 x started: run it', 'agent': boss});
    await pc.push('reasoning', {'text': 'hm', 'agent': boss});
    await pc.push('delta', {'text': 'LEAK', 'agent': sub});
    await pc.push('tool_start', {
      'name': 'read_file',
      'id': 'w1',
      'args': {'path': 'a'},
      'agent': sub,
    });
    await pc.push('tool_end', {
      'name': 'read_file',
      'id': 'w1',
      'ok': true,
      'result': 'r',
      'agent': sub,
    });
    await pc.push('speed', {'gen_tps': 5, 'agent': sub});
    await pc.push('done', {'text': 'LEAK', 'agent': sub});
    await pc.push('agent_final', {'text': 'my report', 'agent': sub});
    await _until(() =>
        c.workersOrdered.length == 2 &&
        c.workersOrdered.last.report == 'my report');

    final [m, w] = c.workersOrdered;
    expect([m.id, m.role, m.label, m.status, m.depth],
        [1, 'manager', 'run it', 'running', 0]);
    expect([w.id, w.role, w.status, w.depth], [2, 'tester', 'done', 1]);
    expect(w.tools.single.ok, isTrue);
    expect(c.items, isEmpty);
    expect(c.busy, isFalse);

    await pc.push('agents', {
      'agents': [
        {'id': 'main', 'role': 'main', 'status': 'running', 'doing': 'x'},
        {'id': 1, 'role': 'worker', 'status': 'error', 'result': 'boom'},
      ],
    });
    await _until(() => c.workersOrdered.first.status == 'error');
    expect(c.workersOrdered.first.report, 'boom');
    expect(c.items, isEmpty);
  });

  test('batches: progress, one recap, and the saved worker log', () async {
    final pc = idlePc([
      {
        'ok': true,
        'seq': 'e9:100',
        'rows': <Object>[],
        'workers': [
          {
            'seq': 2,
            'after': 0,
            'ev': 'agent_final',
            'd': {
              'text': 'old report',
              'agent': {'id': 4, 'uid': 'u4'},
            },
          },
          {
            'seq': 1,
            'after': 0,
            'ev': 'tool_start',
            'd': {
              'name': 'grep',
              'id': 'g',
              'agent': {'id': 4, 'uid': 'u4'},
            },
          },
        ],
      },
    ]);
    final c = await open(pc);
    expect(c.workersOrdered.single.report, 'old report');
    expect(c.workersOrdered.single.tools.single.running, isFalse);

    await pc.push('batch', {'batch': 'b1', 'total': 3, 'done': 1});
    await _until(() => c.batches.length == 1);
    expect(c.batches.single.isFinal, isFalse);
    final last = {
      'batch': 'b1',
      'total': 3,
      'done': 2,
      'failed': 1,
      'elapsed': 65.4,
      'final': true,
      'workers': [
        {'agent': 9, 'status': 'timeout'},
      ],
    };
    await pc.push('batch', last);
    await pc.push('batch', last);
    await pc.push('info', {'text': 'end'});
    await _until(() => _transcript(c).contains('note:info:end'));
    expect(_transcript(c), [
      'note:error:⚡ swarm 2/3 done · 1 timeout · 1m05s',
      'note:info:end',
    ]);
    expect(c.batches.single.timeouts, 1);
  });

  test('a reload keeps worker keys, places and open tool calls', () async {
    Map<String, dynamic> log(int seq, int after, String ev, int id, Map d) => {
          'seq': seq,
          'after': after,
          'ts': 1000 + seq,
          'ev': ev,
          'd': {
            ...d,
            'agent': {'id': id, 'uid': 'u$id', 'job': 'builder'},
          },
        };
    Map<String, dynamic> task(String id) =>
        {'role': 'tool', 'name': 'task', 'id': id, 'ok': true, 'result': 'r'};
    final pc = idlePc([
      {
        'ok': true,
        'seq': 'e9:100',
        'rows': [
          {'role': 'user', 'text': 'go'},
          task('t1'),
          {'role': 'assistant', 'text': 'next'},
          task('t2'),
          {'role': 'assistant', 'text': 'end'},
        ],
        'workers': [
          log(1, 1, 'tool_start', 1, {'name': 'grep', 'id': 'g1'}),
          log(5, 1, 'agent_final', 1, {'text': 'one'}),
          log(6, 3, 'agent_final', 2, {'text': 'two'}),
        ],
      },
    ]);
    final c = await open(pc);

    void placed() {
      final [a, b] = c.workersOrdered;
      expect([a.key, b.key], ['u1', 'u2']);
      expect([a.homeKey, b.homeKey], [c.items[1].key, c.items[3].key]);
      expect(a.endedAt - a.t0, 4000);
    }

    placed();
    final before = c.workersOrdered.first;
    before.tools.single.expanded = true;
    (c.items[1] as ToolItem).expanded = true;

    await pc.push('resync', {'reason': 'test'});
    await _until(() => !identical(c.workersOrdered.first, before));
    placed();
    expect(c.workersOrdered.first.tools.single.expanded, isTrue);
    expect((c.items[1] as ToolItem).expanded, isTrue);
    expect((c.items[3] as ToolItem).expanded, isFalse);
  });

  group('worker messages', () {
    const ag = {'id': 1, 'uid': 'u1', 'job': 'builder'};
    List<String> log(WorkerState w) => [
          for (final it in w.log)
            switch (it) {
              AssistantItem a => 'text:${a.text}',
              ToolItem t => 'tool:${t.id}',
              _ => '$it',
            },
        ];
    Map<String, dynamic> history(List<(String, Map<String, dynamic>)> rows) => {
          'ok': true,
          'seq': 'e9:100',
          'rows': <Object>[],
          'workers': [
            for (final (i, (ev, d)) in rows.indexed)
              {
                'seq': i + 1,
                'after': 0,
                'ts': 1000 + i,
                'ev': ev,
                'd': {...d, 'agent': ag},
              },
          ],
        };
    Future<void> tool(_FakePc pc, String id) async {
      await pc.push('tool_start', {'name': 'grep', 'id': id, 'agent': ag});
      await pc.push('tool_end',
          {'name': 'grep', 'id': id, 'ok': true, 'result': '', 'agent': ag});
    }

    const want = ['text:I look first.', 'tool:a', 'text:Now the fix.', 'tool:b'];

    test('live: texts and tools in order, the final only once', () async {
      final pc = idlePc();
      final c = await open(pc);
      Future<void> say(String t) => pc.push('delta', {'text': t, 'agent': ag});
      await say('I look ');
      await say('first.');
      await tool(pc, 'a');
      await say('Now the ');
      await say('fix.');
      await tool(pc, 'b');
      await say('All  good.\n');
      await say('Bye.');
      await _until(() =>
          c.workersOrdered.isNotEmpty &&
          log(c.workersOrdered.single).last.endsWith('Bye.'));
      final w = c.workersOrdered.single;
      expect(log(w), [...want, 'text:All  good.\nBye.']);
      expect(w.doing, '✎ All good. Bye.');

      // The tree's one-line result may come before the full report.
      await pc.push('agents', {
        'agents': [
          {'id': 1, 'role': 'worker', 'status': 'done', 'result': 'All good.'},
        ],
      });
      await pc.push(
          'agent_final', {'text': '# R\nAll good. Bye.', 'agent': ag});
      await _until(() => w.report.startsWith('# R'));
      expect(log(w), want);
      expect(w.tools.map((t) => t.id), ['a', 'b']);
      expect(c.items, isEmpty);
    });

    test('a replay gives the same list', () async {
      final pc = idlePc([
        history([
          ('agent_text', {'text': 'I look first.'}),
          ('tool_start', {'name': 'grep', 'id': 'a'}),
          ('tool_end', {'name': 'grep', 'id': 'a', 'ok': true}),
          ('agent_text', {'text': 'Now the fix.'}),
          ('tool_start', {'name': 'grep', 'id': 'b'}),
          ('tool_end', {'name': 'grep', 'id': 'b', 'ok': true}),
          ('agent_text', {'text': 'All good.'}),
          ('agent_final', {'text': 'All good.\nBye.'}),
        ]),
      ]);
      final c = await open(pc);
      expect(log(c.workersOrdered.single), want);
      expect(c.workersOrdered.single.report, 'All good.\nBye.');
    });

    test('a worker that fails keeps what it wrote', () async {
      final pc = idlePc();
      final c = await open(pc);
      await pc.push('delta', {'text': 'Half an answer', 'agent': ag});
      await pc.push('agent_final',
          {'text': '[error: model gone]', 'ok': false, 'agent': ag});
      await _until(() =>
          c.workersOrdered.isNotEmpty &&
          c.workersOrdered.single.status == 'error');
      expect(log(c.workersOrdered.single), ['text:Half an answer']);
      expect(c.workersOrdered.single.report, '[error: model gone]');
    });

    test('a reload keeps the open message and the uncut texts', () async {
      final long = 'word ' * 600;
      final pc = idlePc([
        history([
          ('info', {'text': '#1 builder started: go'}),
        ]),
        history([
          ('info', {'text': '#1 builder started: go'}),
          ('agent_text', {'text': long.substring(0, 2000)}),
          ('tool_start', {'name': 'grep', 'id': 'a'}),
          ('tool_end', {'name': 'grep', 'id': 'a', 'ok': true}),
        ]),
      ]);
      final c = await open(pc);
      await pc.push('delta', {'text': long, 'agent': ag});
      await tool(pc, 'a');
      await pc.push('delta', {'text': 'half', 'agent': ag});
      await _until(() => c.workersOrdered.single.log.length == 3);
      final before = c.workersOrdered.single;

      await pc.push('resync', {'reason': 'test'});
      await _until(() =>
          c.workersOrdered.isNotEmpty &&
          !identical(c.workersOrdered.single, before));
      expect(log(c.workersOrdered.single), ['text:$long', 'tool:a', 'text:half']);
    });

    const started = ('info', {'text': '#1 builder started: go'});

    /// Forces a history reload; returns once the new stream is open.
    Future<void> reload(_FakePc pc, ChatController c) async {
      final before = c.workersOrdered.single;
      final streams = pc.openStreams.length;
      await pc.push('resync', {'reason': 'test'});
      await _until(() =>
          c.workersOrdered.isNotEmpty &&
          !identical(c.workersOrdered.single, before) &&
          pc.openStreams.length > streams &&
          c.conn == ConnState.online);
    }

    test('two reloads in the middle of a message keep one block', () async {
      final pc = idlePc([
        history([started]),
        history([
          started,
          ('agent_text', {'text': 'AB', 'live': true}),
        ]),
        history([
          started,
          ('agent_text', {'text': 'ABCD', 'live': true}),
        ]),
      ]);
      final c = await open(pc);
      List<String> now() => log(c.workersOrdered.single);
      Future<void> say(String t, String all) async {
        await pc.push('delta', {'text': t, 'agent': ag});
        await _until(() => now().join().endsWith(t));
        expect(now(), ['text:$all']);
      }

      await say('AB', 'AB');
      await reload(pc, c);
      expect(now(), ['text:AB']);
      await say('CD', 'ABCD');
      await reload(pc, c);
      expect(now(), ['text:ABCD']);
      await say('EF', 'ABCDEF');

      await pc.push('agent_final', {'text': 'ABCDEF', 'ok': true, 'agent': ag});
      await _until(() => c.workersOrdered.single.report.isNotEmpty);
      expect(now(), isEmpty);
      expect(c.workersOrdered.single.report, 'ABCDEF');
    });

    test('a message that ended before the reload is not continued', () async {
      final pc = idlePc([
        history([started]),
        history([
          started,
          ('agent_text', {'text': 'AB'}),
          ('info', {'text': 'working'}),
        ]),
      ]);
      final c = await open(pc);
      List<String> now() => log(c.workersOrdered.single);
      await pc.push('delta', {'text': 'AB', 'agent': ag});
      await pc.push('info', {'text': 'working', 'agent': ag});
      await _until(() => c.workersOrdered.single.doing == 'working');
      expect(now(), ['text:AB']);
      await reload(pc, c);
      expect(now(), ['text:AB']);
      await pc.push('delta', {'text': 'CD', 'agent': ag});
      await _until(() => now().length == 2);
      expect(now(), ['text:AB', 'text:CD']);
      await pc.push('agent_final', {'text': 'CD', 'ok': true, 'agent': ag});
      await _until(() => c.workersOrdered.single.report.isNotEmpty);
      expect(now(), ['text:AB']);
    });

    test('a log that lost its oldest entry does not repeat the open message',
        () async {
      const tool = [
        ('tool_start', {'name': 'grep', 'id': 'a'}),
        ('tool_end', {'name': 'grep', 'id': 'a', 'ok': true}),
      ];
      final pc = idlePc([
        history([
          ('agent_text', {'text': 'old'}),
          ...tool,
        ]),
        history([
          ...tool,
          ('agent_text', {'text': 'AB', 'live': true}),
        ]),
      ]);
      final c = await open(pc);
      await pc.push('delta', {'text': 'AB', 'agent': ag});
      await _until(() => c.workersOrdered.single.log.length == 3);
      await reload(pc, c);
      expect(log(c.workersOrdered.single), ['tool:a', 'text:AB']);
    });

    test('texts cut by the PC: the longer one stays, else a count', () async {
      final text = 'word ' * 1200, report = 'done ' * 1000;
      final cut = history([
        (
          'agent_text',
          {
            'text': '${text.substring(0, 2000)}'
                '\n\n[… 4000 more characters, not loaded]',
            'len': 6000,
            'cut': true,
          }
        ),
        ('tool_start', {'name': 'grep', 'id': 'a'}),
        ('tool_end', {'name': 'grep', 'id': 'a', 'ok': true}),
        (
          'agent_final',
          {
            'text': report.substring(0, 2000),
            'len': 5000,
            'cut': true,
            'ok': true,
          }
        ),
      ]);
      final pc = idlePc([
        history([
          ('agent_text', {'text': text}),
          ('tool_start', {'name': 'grep', 'id': 'a'}),
          ('tool_end', {'name': 'grep', 'id': 'a', 'ok': true}),
          ('agent_final', {'text': report, 'len': 5000, 'ok': true}),
        ]),
        cut,
      ]);
      final c = await open(pc);
      await reload(pc, c);
      var w = c.workersOrdered.single;
      expect(log(w), ['text:$text', 'tool:a']);
      expect((w.log.first as AssistantItem).missing, 0);
      expect(w.report, report);
      expect(w.reportMissing, 0);

      w = (await open(idlePc([cut]))).workersOrdered.single;
      expect(log(w), ['text:${text.substring(0, 2000)}', 'tool:a']);
      expect((w.log.first as AssistantItem).missing, 4000);
      expect(w.report, report.substring(0, 2000));
      expect(w.reportMissing, 3000);
    });

    test('a report over the size limit: the streamed text completes it',
        () async {
      final long = 'word ' * 600;
      final pc = idlePc();
      final c = await open(pc);
      await pc.push('delta', {'text': long, 'agent': ag});
      await pc.push('agent_final', {
        'text': long.substring(0, 2000),
        'len': 3000,
        'ok': true,
        'agent': ag,
      });
      await _until(() =>
          c.workersOrdered.isNotEmpty &&
          c.workersOrdered.single.status == 'done');
      final w = c.workersOrdered.single;
      expect(log(w), isEmpty);
      expect(w.report, long);
      expect(w.reportMissing, 0);
    });

    test('a stopped worker loses its last text only when it is the final',
        () async {
      for (final (said, end, kept) in [
        ('stopped', '[stopped by user]', ['text:stopped']),
        ('All  good.\n', 'All good.', <String>[]),
      ]) {
        final pc = idlePc();
        final c = await open(pc);
        await pc.push('delta', {'text': said, 'agent': ag});
        await pc.push('agent_final', {'text': end, 'ok': false, 'agent': ag});
        await _until(() =>
            c.workersOrdered.isNotEmpty &&
            c.workersOrdered.single.report == end);
        expect(log(c.workersOrdered.single), kept);
      }
    });
  });

  test('a transcript that stalls is not downloaded forever', () async {
    final pc = idlePc()..stallHistory = true;
    await pc.start();
    final c =
        _controller(pc, requestTimeout: const Duration(milliseconds: 300));
    addTearDown(() async {
      c.dispose();
      await pc.stop();
    });
    await c.start();
    await _until(() => c.loadStopped);
    expect(pc.historyCalls, 3);
    expect(c.conn, ConnState.offline);
    expect(c.lastError, contains('too slow'));
    await Future<void>.delayed(const Duration(milliseconds: 500));
    expect(pc.historyCalls, 3);

    c.onAppPaused();
    c.onAppResumed(); // one more try
    expect(c.loadStopped, isFalse);
    await _until(() => c.loadStopped);
    expect(pc.historyCalls, 4);

    pc.stallHistory = false;
    await c.reconnectNow();
    await _until(() => c.conn == ConnState.online);
    expect(c.loadStopped, isFalse);
    expect(c.lastError, isEmpty);
    expect(pc.historyCalls, 5);
  });

  test('draft, diff, speed, progress and the run summary', () async {
    final pc = idlePc();
    final c = await open(pc);
    await pc.push('prompt_progress',
        {'total': 100, 'cache': 0, 'processed': 50, 'time_ms': 10});
    await _until(() => c.pp != null);
    expect(c.pp!.fraction, 0.5);
    expect(c.busy, isTrue);

    await pc.push('tool_draft',
        {'index': 0, 'name': 'edit_file', 'chars': 9, 'tail': r'a\nb'});
    await _until(() => c.items.isNotEmpty);
    expect((c.items.single as DraftItem).args, 'a\nb');
    await pc.push('tool_start', {'name': 'edit_file', 'id': 't', 'args': {}});
    await pc.push('diff', {'path': 'a.txt', 'diff': '--- a\n+++ b\n-x\n+y\n+z'});
    await pc.push(
        'tool_end', {'name': 'edit_file', 'id': 't', 'ok': true, 'result': ''});
    await pc.push('delta', {'text': 'all good'});
    await pc.push('speed', {'gen_tps': 12.34, 'gen_n': 5, 'gen_ms': 400});
    // Answer the refresh that `done` triggers the way a real server would.
    await pc.push('done', {
      'text': 'all good',
      'model': 'm9',
      'stats': {
        'run': {'reqs': 2, 'tools': 1, 'out': 5, 'in': 100, 'secs': 3},
      },
    });
    await _until(() => c.items.last is RunSummaryItem);
    expect(_transcript(c), [
      'tool:edit_file:ok',
      'diff:a.txt:+2-1',
      'assistant:all good',
      'summary:2/1',
    ]);
    final a = c.items[2] as AssistantItem;
    expect(a.speed!.genN, 5);
    expect(a.stats, '12.3 t/s');
    expect(a.model, 'm9');
    expect(c.liveCall, isNull);
    expect(c.busy, isFalse);
  });

  test('closed prompts keep the reason; malformed events do not crash',
      () async {
    final pc = idlePc();
    final c = await open(pc);
    await pc.push('ask_req', _ask);
    await pc.push('approval_req', {'id': 8, 'name': 'run_command'});
    await pc.push('ask_closed', {'id': 7, 'reason': 'timeout'});
    await pc.push(
        'approval_closed', {'id': 8, 'reason': 'answered', 'decision': 'yes'});
    await _until(() => c.approvals[8]?.closedReason != null);
    expect(c.asks[7]!.closedReason, 'timeout');
    expect(c.approvals[8]!.closedReason, 'answered (yes)');

    for (final e in ChatEventType.values) {
      // These three reload or move the chat; they have their own tests.
      if (e == ChatEventType.resync ||
          e == ChatEventType.folder ||
          e == ChatEventType.agentsReset ||
          e == ChatEventType.unknown) {
        continue;
      }
      await pc.push(e.wire, [1]);
      await pc.push(e.wire, {
        'agent': {'id': null},
        'job': 'x',
        'agents': 5,
        'workers': 'no',
        'items': {},
      });
    }
    await pc.push('info', {'text': 'alive'});
    await _until(() => _transcript(c).contains('note:info:alive'));
    expect(_transcript(c).where((t) => t.contains('Could not show')), isEmpty);
  });

  test('open and new conversation reload the transcript', () async {
    final pc = idlePc([
      {
        'ok': true,
        'seq': 'e9:100',
        'rows': [
          {'role': 'user', 'text': 'first'},
        ],
      },
      {
        'ok': true,
        'seq': 'e9:100',
        'rows': [
          {'role': 'user', 'text': 'saved'},
        ],
      },
      {'ok': true, 'seq': 'e9:100', 'rows': <Object>[]},
    ]);
    Map<String, dynamic>? opened;
    pc.routes['/api/session/open'] = (b) {
      opened = b;
      return (200, {'ok': true});
    };
    pc.routes['/api/session/new'] = (_) => (200, {'ok': true});
    pc.routes['/api/sessions'] = (_) => (
          200,
          {
            'ok': true,
            'sessions': [
              {'name': 's1.json', 'title': 'Saved'},
            ],
          }
        );
    final c = await open(pc);
    expect(_transcript(c), ['user:first']);

    final saved = (await c.listSessions()).single;
    await c.openSession(saved.name);
    expect(opened, {'session': 'main', 'name': 's1.json'});
    expect(_transcript(c), ['user:saved']);

    await c.newConversation();
    expect(c.items, isEmpty);
    expect(c.historyLoaded, isTrue);

    pc.routes['/api/session/new'] = (_) => (409, {'ok': false, 'error': 'busy'});
    await expectLater(c.newConversation(), throwsA(isA<Exception>()));
    expect(pc.historyCalls, 3);
  });

  test('polling stops while paused; resume reconnects without a reload',
      () async {
    final pc = idlePc();
    final c = await open(pc,
        pollEvery: const Duration(milliseconds: 25),
        reconnectAfter: Duration.zero);
    await pc.push('info', {'text': 'one'});
    await _until(() => _transcript(c).contains('note:info:one'));
    final lastId = c.stream!.lastId;
    final before = pc.count('/api/chats');
    await _until(() => pc.count('/api/chats') > before + 1);

    c.onAppPaused();
    c.onAppPaused();
    await Future<void>.delayed(const Duration(milliseconds: 100));
    final paused = pc.count('/api/chats');
    await Future<void>.delayed(const Duration(milliseconds: 150));
    expect(pc.count('/api/chats'), paused);

    c.onAppResumed();
    await _until(() =>
        pc.sinces.length == 2 && pc.count('/api/chats') > paused + 1);
    expect(pc.sinces.last, lastId);
    expect(pc.historyCalls, 1);
    expect(_transcript(c), ['note:info:one']);
  });

  test('a folder event waits for the new root, then loads it', () async {
    final pc = idlePc([
      {
        'ok': true,
        'seq': 'e9:100',
        'rows': [
          {'role': 'user', 'text': 'old folder'},
        ],
      },
      {
        'ok': true,
        'seq': 'e9:200',
        'rows': [
          {'role': 'user', 'text': 'new folder'},
        ],
      },
    ]);
    pc.state['root'] = r'C:\old';
    final c = await open(pc);
    expect(c.root, r'C:\old');
    await pc.push('folder', {'root': r'C:\New'});
    await _until(() => c.items.isEmpty);
    await Future<void>.delayed(const Duration(milliseconds: 80));
    expect(pc.historyCalls, 1);
    pc.state['root'] = 'c:/new/';
    await _until(() => _transcript(c).contains('user:new folder'));
    await _until(() => c.root == 'c:/new/');
    expect(pc.historyCalls, 2);
  });

  test('own message echo is deduped and the reply streams in', () async {
    final pc = _FakePc(histories: [
      {'ok': true, 'seq': 'e9:100', 'rows': <Object>[]},
    ], events: [
      '',
    ]);
    await pc.start();
    final c = _controller(pc);
    await c.start();
    await _until(
        () => pc.openStreams.isNotEmpty && c.conn == ConnState.online,
        describe: () => 'open=${pc.openStreams.length} conn=${c.conn}');

    expect(await c.send('  hello there  '), isTrue);
    await _until(() => _transcript(c).contains('assistant:echo'),
        describe: () => '${_transcript(c)} runs=${pc.runs}');
    await Future<void>.delayed(const Duration(milliseconds: 50));

    expect(_transcript(c), ['user:hello there', 'assistant:echo']);
    expect((c.items.first as UserItem).local, isFalse);
    expect(pc.runs.single, {'text': 'hello there', 'session': 'main'});
    expect(pc.runOrigins.single, isNull);

    c.dispose();
    await pc.stop();
  });

  test('background batch: board rows, late frames and a reload spawn no phantom workers',
      () async {
    Map<String, dynamic> ag(int i) => {
          'id': i,
          'uid': 'u$i',
          'role': 'researcher',
          'label': 'researcher: topic $i',
          'parent': 'main',
        };
    Map<String, dynamic> row(int seq, String ev, Map<String, dynamic> d) =>
        {'seq': seq, 'after': 0, 'ev': ev, 'd': d};
    final log = [
      for (var i = 1; i <= 3; i++) ...[
        row(i * 10, 'info',
            {'text': '#$i researcher started: topic $i', 'agent': ag(i)}),
        row(i * 10 + 1, 'tool_start',
            {'name': 'grep', 'id': 'g$i', 'args': {}, 'agent': ag(i)}),
      ],
    ];
    final pc = idlePc([
      {'ok': true, 'seq': 'e9:100', 'rows': <Object>[], 'workers': log},
      {
        'ok': true,
        'seq': 'e9:105', // the ring id of the agents_reset frame
        'rows': <Object>[],
        'workers': [
          ...log,
          row(50, 'agent_final', {'text': 'report 1', 'agent': ag(1)}),
        ],
      },
    ]);
    var tree = 'running';
    pc.routes['/api/agents'] = (_) => (
          200,
          {
            'ok': true,
            'agents': [
              {'id': 'main', 'role': 'main', 'status': 'idle'},
              for (var i = 1; i <= 3; i++)
                {'id': i, 'role': 'worker', 'status': tree, 'parent': 'main'},
            ],
          }
        );
    final c = await open(pc);
    expect(c.workersOrdered.length, 3);

    Future<void> settle(String mark) async {
      await pc.push('info', {'text': mark});
      await _until(() => _transcript(c).contains('note:info:$mark'),
          describe: () => '${_transcript(c)}');
    }

    // #1 ends live; the board reports it with its own 'agent': '#1'.
    await pc.push('agent_final', {'text': 'report 1', 'agent': ag(1)});
    await pc.push('board',
        {'kind': 'report', 'text': 'topic 1', 'agent': '#1', 'status': 'done'});
    await pc.push('reasoning', {'text': 'late', 'agent': ag(1)});
    await settle('one');

    // A reload mid-run (Stop / agents_reset), then the stream comes back.
    final before = pc.openStreams.length;
    await pc.push('agents_reset', {});
    await _until(() => pc.historyCalls == 2 && pc.openStreams.length > before,
        describe: () => 'history=${pc.historyCalls}');
    pc.openStreams.removeRange(0, pc.openStreams.length - 1);
    await settle('two');

    for (var i = 2; i <= 3; i++) {
      await pc.push('tool_end',
          {'name': 'grep', 'id': 'g$i', 'ok': true, 'result': 'r', 'agent': ag(i)});
      await pc.push('agent_final', {'text': 'report $i', 'agent': ag(i)});
      await pc.push('board', {
        'kind': 'report',
        'text': 'topic $i',
        'agent': '#$i',
        'status': 'done',
      });
      await pc.push('reasoning', {'text': 'late', 'agent': ag(i)});
      await pc.push('delta', {'text': 'late', 'agent': ag(i)});
    }
    // Chat-level board rows (Stop pressed twice) and odd stamps.
    await pc.push('board', {'kind': 'note', 'text': 'stopped', 'agent': 'chat'});
    await pc.push('board', {'kind': 'steer', 'text': 'stop', 'agent': ''});
    // A stale tree frame still saying running, then the real one.
    await pc.push('agents', {
      'agents': [
        for (var i = 1; i <= 3; i++)
          {'id': i, 'role': 'worker', 'status': 'running', 'doing': 'thinking…'},
      ],
    });
    tree = 'done';
    await pc.push('agents', {
      'agents': [
        for (var i = 1; i <= 3; i++) {'id': i, 'role': 'worker', 'status': 'done'},
      ],
    });
    await settle('three');
    // Background/resume polls /api/agents.
    c.onAppPaused();
    c.onAppResumed();
    await Future<void>.delayed(const Duration(milliseconds: 150));

    final ws = c.workersOrdered;
    expect([for (final w in ws) '#${w.id} ${w.role} ${w.status}'], [
      '#1 researcher done',
      '#2 researcher done',
      '#3 researcher done',
    ]);
    expect([for (final w in ws) w.report], ['report 1', 'report 2', 'report 3']);
    for (final w in ws) {
      expect(w.doing, isNot(contains('thinking')));
      expect(w.doing, isNot(startsWith('✎')));
    }
    expect(c.busy, isFalse);
    expect(c.mainDoing, isEmpty);
  });

  test('thinking level: state restores it, set posts it, 404 hides it',
      () async {
    final pc = idlePc();
    pc.state['think'] = 'medium';
    pc.state['think_effective'] = 'medium';
    final posts = <Map<String, dynamic>>[];
    pc.routes['/api/chat/main/think'] = (b) {
      posts.add(b);
      return (
        200,
        {'ok': true, 'level': b['level'], 'effective': 'high', 'default': 'auto'}
      );
    };
    final c = await open(pc);
    await _until(() => c.thinkLevel == 'medium');
    expect(c.thinkSupported, isTrue);
    expect(pc.count('/api/chat/main/think'), 0); // the state said it

    await c.setThink('auto');
    expect(posts.single, {'level': 'auto'});
    expect([c.thinkLevel, c.thinkEffective], ['auto', 'high']);

    pc.routes['/api/chat/main/think'] = (_) => (404, {'ok': false});
    await c.setThink('max');
    expect(c.thinkSupported, isFalse);
    expect(c.thinkLevel, 'auto');
  });

  test('thinking level: an older PC (no think in state, 404) shows no control',
      () async {
    final pc = idlePc();
    final c = await open(pc);
    await _until(() => pc.count('/api/chat/main/think') == 1);
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(c.thinkSupported, isFalse);
    expect(c.thinkLevel, isEmpty);
  });
}
