import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/attachments.dart' show OutMedia;
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/chat/chat_controller.dart';
import 'package:godgpt_phone/chat/chat_models.dart';
import 'package:godgpt_phone/chat/chat_panels.dart';
import 'package:godgpt_phone/chat/chat_screen.dart';
import 'package:godgpt_phone/chat/composer.dart';
import 'package:godgpt_phone/chat/jobs_panel.dart';
import 'package:godgpt_phone/chat/row_guard.dart';
import 'package:godgpt_phone/chat/settings_sheet.dart';
import 'package:godgpt_phone/chat/workers_panel.dart';
import 'package:godgpt_phone/net/pc_store.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// Settings endpoints without a network.
class _Api extends ChatApi {
  _Api()
      : super(
          base: () => Uri.parse('https://127.0.0.1:1'),
          token: () => 'tok',
          clientFactory: HttpClient.new,
        );

  final List<Map<String, dynamic>> saved = [];

  @override
  Future<Map<String, dynamic>> config() async => {
        'ok': true,
        'root': r'C:\work\demo',
        'provider': 'openai',
        'base_url': 'http://localhost:8080/v1',
        'model': 'model-one',
        'safety': 'ask',
        'tool_mode': 'auto',
        'temperature': 0.2,
        'max_tokens': 0,
        'max_steps': 50,
        'request_timeout': 600,
        'num_ctx': 32768,
      };

  @override
  Future<Map<String, dynamic>> saveConfig(Map<String, dynamic> body) async {
    saved.add(body);
    return {'ok': true, 'updated': body.keys.toList()};
  }

  @override
  Future<List<Map<String, dynamic>>> providers() async => [
        {'id': 'groq', 'label': 'Groq', 'base_url': 'https://x/v1'},
      ];

  @override
  Future<List<McpServer>> mcp() async => [McpServer(name: 'files', tools: 3)];

  @override
  Future<ModelList> listModels({
    required String provider,
    String baseUrl = '',
    String? apiKey,
    String? preset,
    String? accountId,
  }) async =>
      ModelList(models: const ['model-one', 'model-two']);
}

/// A controller that never talks to a PC; tests set its state directly.
class _Ctl extends ChatController {
  _Ctl() : super(api: _Api()) {
    historyLoaded = true;
    root = r'C:\work\demo';
    conn = ConnState.online;
  }

  bool busyNow = false;
  bool sendOk = true;
  String? returned;
  List<WorkerState> workers = [];
  final List<String> sent = [];
  final List<String> calls = [];
  final List<String> thinkSet = [];

  void ping() => notifyListeners();

  @override
  bool get busy => busyNow;
  @override
  List<WorkerState> get workersOrdered => workers;
  @override
  Future<void> start() async {}
  @override
  Future<void> refreshChats() async {}
  @override
  Future<void> refreshState() async {}
  @override
  Future<void> switchChat(String id) async => calls.add('switch $id');
  @override
  Future<void> closeChat(String id) async => calls.add('close $id');
  @override
  Future<List<FolderInfo>> listFolders() async => const [
        FolderInfo(
            path: r'C:\work\demo', name: 'demo', source: 'home', current: true),
        FolderInfo(path: r'C:\work\other', name: 'other', source: 'running'),
        FolderInfo(path: r'C:\work\old', name: 'old', source: 'recent'),
      ];
  @override
  Future<void> switchFolder(String path) async => calls.add('folder $path');
  @override
  Future<List<SessionInfo>> listSessions() async =>
      [SessionInfo(name: 's1', title: 'Old talk', messages: 4)];
  @override
  Future<bool> submit(String text, {List<OutMedia> media = const []}) async {
    sent.add(text);
    return sendOk;
  }

  @override
  Future<void> setThink(String level) async {
    thinkSet.add(level);
    thinkLevel = level;
    ping();
  }

  @override
  String? takeQueueReturn() {
    final r = returned;
    returned = null;
    return r;
  }

  @override
  void onAppPaused() => calls.add('paused');
  @override
  void onAppResumed() => calls.add('resumed');
}

Future<void> _open(WidgetTester tester, _Ctl ctl,
    {Size size = const Size(360, 740)}) async {
  SharedPreferences.setMockInitialValues({});
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(
    home: ChatScreen(
      pc: PairedPc(
          id: 'p',
          name: 'My PC',
          ip: '127.0.0.1',
          port: 1,
          scheme: 'https',
          token: 't'),
      createController: () => ctl,
    ),
  ));
  await tester.pump();
}

Future<void> _frames(WidgetTester tester, [int n = 20]) async {
  for (var i = 0; i < n; i++) {
    await tester.pump(const Duration(milliseconds: 50));
  }
}

class _Boom extends StatelessWidget {
  const _Boom(this.broken);
  final bool Function() broken;

  @override
  Widget build(BuildContext context) =>
      broken() ? throw StateError('child boom') : const Text('fine');
}

void main() {
  group('row guard', () {
    testWidgets('an error deep in a row becomes the error row; Retry rebuilds',
        (tester) async {
      var broken = true;
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: RowErrorHost(
            child: Column(children: [
              RowGuard(
                what: 'a message',
                builder: (_) => Padding(
                  padding: EdgeInsets.zero,
                  child: Center(child: _Boom(() => broken)),
                ),
              ),
              RowGuard(what: 'other', builder: (_) => const Text('neighbour')),
            ]),
          ),
        ),
      ));
      expect(tester.takeException(), isStateError);
      await tester.pump();
      expect(find.textContaining('Could not render a message'), findsOneWidget);
      expect(find.textContaining('child boom'), findsOneWidget);
      expect(find.text('neighbour'), findsOneWidget);

      broken = false;
      await tester.tap(find.text('Retry'));
      await tester.pump();
      expect(find.text('fine'), findsOneWidget);
      expect(find.text('Retry'), findsNothing);
    });

    testWidgets('ErrorWidget.builder is restored on dispose', (tester) async {
      final before = ErrorWidget.builder;
      await tester.pumpWidget(const RowErrorHost(child: SizedBox()));
      expect(ErrorWidget.builder, isNot(before));
      await tester.pumpWidget(const SizedBox());
      expect(ErrorWidget.builder, before);
    });
  });

  testWidgets('every panel is mounted and fits a narrow phone',
      (tester) async {
    final now = DateTime.now().millisecondsSinceEpoch;
    final ctl = _Ctl()
      ..busyNow = true
      ..runStartedAt = DateTime.now()
      ..liveCall = LiveCall(t0Ms: now - 3000, firstTokenMs: now - 2000, tokens: 9)
      ..model = 'vendor/some-very-long-model-name-that-does-not-fit-at-all'
      ..safety = 'auto'
      ..status = 'running tools'
      ..ctx = 900
      ..numCtx = 1000
      ..chats = const [
        ChatInfo(id: 'main', title: 'Main', busy: true),
        ChatInfo(id: 'c2', title: 'Refactor', busy: true),
      ]
      ..workers = [
        WorkerState(id: 1, role: 'builder', status: 'running', t0: now),
      ];
    ctl.items.addAll([
      UserItem('hello there', queued: true),
      AssistantItem(
        text: 'Look:\n\n```dart\nfinal x = 1;\n```\n',
        model: 'vendor/m1',
        speed: const SpeedInfo(genTps: 42.5, genN: 100, promptN: 2000),
      ),
      NoteItem(NoteKind.info, 'a notice'),
      NoteItem(NoteKind.error, 'a failure'),
      DiffItem(path: 'a.dart', lines: '@@ -1 +1 @@\n-a\n+b', adds: 1, dels: 1),
      RunSummaryItem(calls: 3, tools: 2, tps: 12.5),
      DraftItem('edit_file', args: 'x', chars: 5),
      ToolItem(name: 'task', id: 't1', running: true, startedAt: now ~/ 1000),
    ]);
    ctl.jobs[1] = JobInfo(
        id: 1, kind: 'cmd', label: 'build', status: 'running', started: now ~/ 1000);
    ctl.approvals[1] = PendingApproval(id: 1, name: 'run_command')
      ..closedReason = 'approved';
    ctl.approvals[2] = PendingApproval(id: 2, name: 'write_file');
    ctl.asks[3] = PendingAsk(id: 3, question: 'Which?', options: ['a', 'b'])
      ..closedReason = 'answered: a';
    await _open(tester, ctl, size: const Size(360, 2400));
    await tester.pump(const Duration(milliseconds: 100));

    expect(find.text('demo'), findsOneWidget);
    expect(find.byType(WorkerStrip), findsOneWidget);
    expect(find.byType(WorkerCard), findsOneWidget);
  });

  testWidgets('a worker without a task row stays at its spawn point',
      (tester) async {
    // The self-review card (no `task` row on screen) used to follow the last
    // row: while a new message streamed it stuck to the bottom of the chat.
    final now = DateTime.now().millisecondsSinceEpoch;
    final old = [UserItem('a'), AssistantItem(text: 'b'),
      RunSummaryItem(calls: 1, tools: 0, tps: 1)];
    final ctl = _Ctl()
      ..busyNow = true
      ..workers = [
        WorkerState(id: 1, role: 'worker', status: 'running', t0: now,
            spawnKey: old.last.key),
      ];
    ctl.items.addAll(old);
    var rows = transcriptRows(ctl);
    expect(rows.indexOf(ctl.workers.single), rows.indexOf(old.last) + 1);
    // the reply streams in below it: the card must not follow
    final live = AssistantItem(text: 'thinking…', streaming: true);
    ctl.items.add(live);
    rows = transcriptRows(ctl);
    expect(rows.indexOf(ctl.workers.single), rows.indexOf(old.last) + 1);
    expect(rows.indexOf(live), rows.length - 1); // the live row stays last
  });

  testWidgets('a failed worker stays in the top strip, not the transcript',
      (tester) async {
    final now = DateTime.now().millisecondsSinceEpoch;
    final ctl = _Ctl()
      ..workers = [
        WorkerState(id: 1, role: 'builder', status: 'error', t0: now),
        WorkerState(id: 2, role: 'reviewer', status: 'done', t0: now),
        WorkerState(id: 3, role: 'tester', status: 'running', t0: now),
      ];
    ctl.items.addAll([
      UserItem('go'),
      ToolItem(name: 'task', id: 't1', running: false, startedAt: now ~/ 1000),
    ]);
    await _open(tester, ctl);
    await tester.pump(const Duration(milliseconds: 100));
    // Strip still lists all three; only the transcript cards are filtered.
    expect(find.text('#1 builder'), findsOneWidget); // strip row only
    expect(find.text('#2 reviewer'), findsNWidgets(2)); // strip + card
    expect(find.text('#3 tester'), findsNWidgets(2)); // strip + card
    expect(find.byType(WorkerCard), findsNWidgets(2)); // done + running
  });

  testWidgets('panels still fit', (tester) async {
    final now = DateTime.now().millisecondsSinceEpoch;
    final ctl = _Ctl()
      ..busyNow = true
      ..runStartedAt = DateTime.now()
      ..liveCall = LiveCall(t0Ms: now - 3000, firstTokenMs: now - 2000, tokens: 9)
      ..model = 'vendor/some-very-long-model-name-that-does-not-fit-at-all'
      ..safety = 'auto'
      ..status = 'running tools'
      ..ctx = 900
      ..numCtx = 1000
      ..chats = const [
        ChatInfo(id: 'main', title: 'Main', busy: true),
        ChatInfo(id: 'c2', title: 'Refactor', busy: true),
      ]
      ..workers = [
        WorkerState(id: 1, role: 'builder', status: 'running', t0: now),
      ];
    ctl.items.addAll([
      UserItem('hello there', queued: true),
      AssistantItem(
        text: 'Look:\n\n```dart\nfinal x = 1;\n```\n',
        model: 'vendor/m1',
        speed: const SpeedInfo(genTps: 42.5, genN: 100, promptN: 2000),
      ),
      NoteItem(NoteKind.info, 'a notice'),
      NoteItem(NoteKind.error, 'a failure'),
      DiffItem(path: 'a.dart', lines: '@@ -1 +1 @@\n-a\n+b', adds: 1, dels: 1),
      RunSummaryItem(calls: 3, tools: 2, tps: 12.5),
      DraftItem('edit_file', args: 'x', chars: 5),
      ToolItem(name: 'task', id: 't1', running: true, startedAt: now ~/ 1000),
    ]);
    ctl.jobs[1] = JobInfo(
        id: 1, kind: 'cmd', label: 'build', status: 'running', started: now ~/ 1000);
    ctl.approvals[1] = PendingApproval(id: 1, name: 'run_command')
      ..closedReason = 'approved';
    ctl.approvals[2] = PendingApproval(id: 2, name: 'write_file');
    ctl.asks[3] = PendingAsk(id: 3, question: 'Which?', options: ['a', 'b'])
      ..closedReason = 'answered: a';
    await _open(tester, ctl, size: const Size(360, 2400));
    await tester.pump(const Duration(milliseconds: 100));
    expect(find.byType(JobsPanel), findsOneWidget);
    expect(find.byType(Composer), findsOneWidget);
    expect(find.textContaining('another chat is working'), findsOneWidget);
    expect(find.text('1 background job · 1 running'), findsOneWidget);
    expect(find.text('queued'), findsOneWidget);
    expect(find.text('a notice'), findsOneWidget);
    expect(find.text('a failure'), findsOneWidget);
    expect(find.textContaining('first token'), findsOneWidget);
    expect(find.textContaining('42.5'), findsOneWidget);
    expect(find.text('dart'), findsOneWidget);
    expect(find.text('Copy'), findsOneWidget);
    expect(find.text('closed: approved'), findsOneWidget);
    expect(find.text('closed: answered: a'), findsOneWidget);
    expect(find.text('Yes'), findsOneWidget);
    expect(find.text('b'), findsNothing);
    expect(find.text('task'), findsNothing);
    await tester.tap(find.byTooltip('Raw tool names and arguments: hidden'));
    await tester.pump();
    expect(find.text('task'), findsOneWidget);
    await tester.tap(find.text('1 background job · 1 running'));
    await tester.pump();
    expect(find.text('full output'), findsOneWidget);
    expect(find.text('cancel'), findsOneWidget);
  });

  testWidgets('a strip row jumps to the off-screen worker card and opens it',
      (tester) async {
    final now = DateTime.now().millisecondsSinceEpoch;
    final ctl = _Ctl()
      ..workers = [
        WorkerState(
            id: 1,
            role: 'builder',
            status: 'running',
            t0: now,
            report: 'all good'),
      ];
    ctl.items
      ..add(ToolItem(name: 'task', startedAt: now ~/ 1000))
      ..addAll([
        for (var i = 0; i < 80; i++) NoteItem(NoteKind.info, 'line $i'),
      ]);
    await _open(tester, ctl);
    expect(find.byType(WorkerCard), findsNothing);
    expect(find.byTooltip('Jump to the latest'), findsNothing);

    await tester.tap(find.text('#1 builder'));
    await _frames(tester, 40);
    expect(find.byType(WorkerCard), findsOneWidget);
    expect(find.text('all good'), findsOneWidget);

    await tester.tap(find.byTooltip('Jump to the latest'));
    await _frames(tester);
    expect(find.text('line 79'), findsOneWidget);
    expect(find.byTooltip('Jump to the latest'), findsNothing);
  });

  testWidgets('composer: steer/stop, Enter sends, failures and returns restore',
      (tester) async {
    final ctl = _Ctl();
    await _open(tester, ctl);
    expect(find.byTooltip('Send'), findsOneWidget);
    expect(find.byTooltip('Swarm mode off'), findsOneWidget);

    ctl
      ..busyNow = true
      ..swarm = true
      ..ping();
    await tester.pump();
    expect(find.byTooltip('Swarm mode on'), findsOneWidget);
    expect(find.byTooltip('Stop'), findsOneWidget);

    final box = find.byType(TextField);
    await tester.enterText(box, 'go left');
    await tester.pump();
    expect(find.byTooltip('Steer'), findsOneWidget);
    await tester.sendKeyEvent(LogicalKeyboardKey.enter);
    await tester.pump();
    expect(ctl.sent, ['go left']);
    expect(tester.widget<TextField>(box).controller!.text, '');

    ctl.sendOk = false;
    await tester.enterText(box, 'again');
    await tester.pump();
    await tester.tap(find.byTooltip('Steer'));
    await tester.pump();
    expect(ctl.sent, ['go left', 'again']);
    expect(tester.widget<TextField>(box).controller!.text, 'again');

    ctl
      ..returned = 'from the queue'
      ..ping();
    await tester.pump();
    expect(tester.widget<TextField>(box).controller!.text,
        'from the queue\nagain');
  });

  testWidgets('drawer: past conversations, close chat, folders, sign out',
      (tester) async {
    final ctl = _Ctl()
      ..chats = const [
        ChatInfo(id: 'main', title: 'Main', busy: false),
        ChatInfo(id: 'c2', title: 'Refactor', busy: false),
      ];
    await _open(tester, ctl, size: const Size(360, 1400));
    await tester.tap(find.byTooltip('Chats'));
    await _frames(tester);
    expect(find.text('Old talk'), findsOneWidget);
    expect(find.text('New conversation here'), findsOneWidget);
    expect(find.text('OPEN FOLDERS'), findsOneWidget);
    expect(find.text('RECENT FOLDERS'), findsOneWidget);
    expect(find.text('old'), findsOneWidget);
    expect(find.text('Sign out'), findsOneWidget);
    expect(find.text('Settings'), findsOneWidget);

    await tester.tap(find.byTooltip('close this chat'));
    await _frames(tester);
    await tester.tap(find.text('Close'));
    await _frames(tester);
    expect(ctl.calls, ['close c2']);

    await tester.tap(find.text('other'));
    await _frames(tester);
    expect(ctl.calls, ['close c2', r'folder C:\work\other']);
  });

  testWidgets('app lifecycle reaches the controller', (tester) async {
    final ctl = _Ctl();
    await _open(tester, ctl);
    for (final s in [
      AppLifecycleState.inactive,
      AppLifecycleState.hidden,
      AppLifecycleState.paused,
      AppLifecycleState.hidden,
      AppLifecycleState.inactive,
      AppLifecycleState.resumed,
    ]) {
      tester.binding.handleAppLifecycleStateChanged(s);
    }
    expect(ctl.calls, ['paused', 'resumed']);
  });

  testWidgets('settings show the current values and save only changes',
      (tester) async {
    SharedPreferences.setMockInitialValues({});
    tester.view.physicalSize = const Size(360, 3000);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final ctl = _Ctl();
    addTearDown(ctl.dispose);
    await tester.pumpWidget(MaterialApp(
        home: Scaffold(body: SettingsSheet(ctl: ctl))));
    await _frames(tester, 5);
    expect(find.text('model-one'), findsOneWidget);
    expect(find.text('http://localhost:8080/v1'), findsOneWidget);
    expect(find.text('32768'), findsOneWidget);
    expect(find.text('files'), findsOneWidget);

    await tester.enterText(
        find.widgetWithText(TextField, 'Model'), 'model-two');
    await tester.pump();
    await tester.tap(find.text('Save'), warnIfMissed: false);
    await _frames(tester, 5);
    expect((ctl.api as _Api).saved, [
      {'model': 'model-two'},
    ]);
  });

  testWidgets('OtherBusyBanner: one chat switches, none hides',
      (tester) async {
    String? opened;
    Widget banner(List<ChatInfo> chats) => MaterialApp(
          home: Scaffold(
            body: OtherBusyBanner(
                chats: chats, onOpen: () {}, onSwitch: (id) => opened = id),
          ),
        );
    await tester.pumpWidget(
        banner(const [ChatInfo(id: 'c2', title: 'Refactor', busy: true)]));
    await tester.tap(find.textContaining('another chat is working'));
    expect(opened, 'c2');
    await tester.pumpWidget(
        banner(const [ChatInfo(id: 'c2', title: 'Refactor', busy: false)]));
    expect(find.textContaining('working'), findsNothing);
  });

  testWidgets('think chip: opens the picker, the pick reaches the controller',
      (tester) async {
    // Same source of truth as /api/state's 'think' keys (chat_controller_test
    // 'thinking level' test); _Ctl tests set that state directly.
    final ctl = _Ctl()
      ..thinkSupported = true
      ..thinkLevel = 'medium'
      ..thinkEffective = 'medium';
    await _open(tester, ctl);
    await tester.pump(const Duration(milliseconds: 100));
    expect(find.byKey(const ValueKey('think-chip')), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey('think-chip')));
    await _frames(tester);
    // The sheet lists every level; the current one is the medium row.
    for (final l in thinkLevels) {
      expect(find.byKey(ValueKey('think-$l')), findsOneWidget);
    }

    await tester.tap(find.byKey(const ValueKey('think-max')));
    await _frames(tester);
    expect(ctl.thinkSet, ['max']);
    expect(ctl.thinkLevel, 'max');
    expect(find.byKey(const ValueKey('think-max')), findsNothing);
  });

  testWidgets('think chip: an older PC (no think support) shows no chip',
      (tester) async {
    final ctl = _Ctl(); // thinkSupported false, thinkLevel '' as on a 404 PC
    await _open(tester, ctl);
    await tester.pump(const Duration(milliseconds: 100));
    expect(find.byKey(const ValueKey('think-chip')), findsNothing);
  });
}
