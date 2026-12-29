// Screenshots of the chat for a visual check. Not a test: the name keeps it
// out of a plain `flutter test`. Run it with
//   flutter test --no-pub test/shots.dart
// It writes build/shots/*.png.
import 'dart:async';
import 'dart:io';
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/chat/chat_controller.dart';
import 'package:godgpt_phone/chat/chat_models.dart';
import 'package:godgpt_phone/chat/chat_screen.dart';
import 'package:godgpt_phone/chat/workers_panel.dart';
import 'package:godgpt_phone/net/pc_store.dart';
import 'package:godgpt_phone/theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _Ctl extends ChatController {
  _Ctl()
      : super(
            api: ChatApi(
          base: () => Uri.parse('https://127.0.0.1:1'),
          token: () => 'tok',
          clientFactory: HttpClient.new,
        )) {
    historyLoaded = true;
    root = r'C:\work\demo';
    conn = ConnState.online;
    model = 'vendor/model-one';
    safety = 'ask';
    thinkSupported = true;
    thinkLevel = 'medium';
    thinkEffective = 'medium';
    status = 'running tools';
    runStartedAt = DateTime.now();
  }

  List<WorkerState> workers = [];

  @override
  bool get busy => true;
  @override
  List<WorkerState> get workersOrdered => workers;
  @override
  Future<void> start() async {}
  @override
  Future<void> refreshChats() async {}
  @override
  Future<void> refreshState() async {}
}

Future<void> _font(String family, List<String> files) async {
  final loader = FontLoader(family);
  for (final f in files) {
    loader.addFont(
        File(f).readAsBytes().then((b) => ByteData.sublistView(b)));
  }
  await loader.load();
}

_Ctl _chat({required bool approval}) {
  final now = DateTime.now().millisecondsSinceEpoch;
  final ctl = _Ctl();
  final task = ToolItem(
      name: 'task',
      id: 't1',
      args: {
        'tasks': ['a', 'b', 'c']
      },
      running: true,
      startedAt: now ~/ 1000 - 75);
  ctl.items.addAll([
    UserItem('Why does the login test fail? Please fix it.'),
    AssistantItem(
      text: 'The token expires **before** the check runs. In `auth.py` the '
          'limit is compared in seconds, but the clock is in milliseconds.\n\n'
          '```python\nif now_ms > limit_s * 1000:\n    raise Expired()\n```\n',
      reasoning: 'The failure only shows on a slow run, so timing matters.',
      thoughtMs: 4200,
      model: 'vendor/model-one',
      speed: const SpeedInfo(
          genTps: 42.5, genN: 180, promptN: 2000, totalMs: 9000),
    ),
    ToolItem(
        name: 'read_file',
        args: {'path': 'src/auth.py'},
        ok: true,
        result: 'body'),
    ToolItem(
        name: 'run_command',
        args: {'command': 'pytest tests/test_login.py -q'},
        ok: false,
        result: '1 failed: test_expired_token'),
    DiffItem(
        path: 'src/auth.py',
        lines: '@@ -1 +1 @@\n-if now > limit:\n+if now_ms > limit_s * 1000:',
        adds: 1,
        dels: 1),
    if (!approval) task,
  ]);
  ctl.todos = const [
    TodoEntry('Find the cause', 'done'),
    TodoEntry('Fix the comparison', 'doing'),
    TodoEntry('Run the tests', 'pending'),
  ];
  if (approval) {
    ctl.approvals[1] = PendingApproval(
        id: 1,
        name: 'run_command',
        args: {'command': 'pytest tests/test_login.py -q'});
    return ctl;
  }
  ctl.workers = [
    WorkerState(
        id: 1,
        role: 'builder',
        label: 'Fix the comparison in auth.py',
        doing: 'editing src/auth.py',
        status: 'running',
        t0: now - 72000,
        homeKey: task.key,
        log: [
          AssistantItem(
              text: 'I will look for every place that uses `limit_s` first.'),
          ToolItem(
              name: 'search_text',
              args: {'pattern': 'limit_s'},
              ok: true,
              result: 'src/auth.py:12'),
          ToolItem(
              name: 'read_file', args: {'path': 'src/auth.py'}, ok: true),
          AssistantItem(
              text: 'Found it. The check mixes **seconds** and '
                  '**milliseconds**:\n\n'
                  '- `now_ms` is in milliseconds\n'
                  '- `limit_s` is in seconds\n\n'
                  'I will convert the limit.'),
          ToolItem(
              name: 'edit_file',
              args: {'path': 'src/auth.py'},
              running: true,
              startedAt: now ~/ 1000 - 5),
        ]),
    WorkerState(
        id: 2,
        role: 'reviewer',
        label: 'Review the token code',
        status: 'done',
        t0: now - 70000,
        endedAt: now - 20000,
        homeKey: task.key,
        log: [
          AssistantItem(text: 'I read the token code, then run the tests.'),
          ToolItem(
              name: 'read_file', args: {'path': 'src/token.py'}, ok: true),
          AssistantItem(
              text: '`src/token.py` looks fine. Next, the **test run**.'),
          ToolItem(
              name: 'run_command',
              args: {'command': 'pytest -q'},
              ok: false,
              result: '1 failed: test_expired_token'),
        ],
        report: '## Findings\n\n- `src/token.py:40` is correct.\n'
            '- The **comparison** in `src/auth.py:12` mixes units.\n'),
  ];
  return ctl;
}

void main() {
  final shot = GlobalKey();

  setUpAll(() async {
    // <flutter>/bin/cache/artifacts/engine/windows-x64/flutter_tester.exe
    final artifacts =
        File(Platform.resolvedExecutable).parent.parent.parent.path;
    final dir = '$artifacts/material_fonts';
    await _font('Roboto', [
      '$dir/roboto-regular.ttf',
      '$dir/roboto-medium.ttf',
      '$dir/roboto-bold.ttf',
      '$dir/roboto-italic.ttf',
    ]);
    await _font('MaterialIcons', ['$dir/materialicons-regular.otf']);
    await _font('monospace', [r'C:\Windows\Fonts\consola.ttf']);
    await _font('Emoji',
        [r'C:\Windows\Fonts\seguiemj.ttf', r'C:\Windows\Fonts\seguisym.ttf']);
  });

  Future<void> open(WidgetTester tester, _Ctl ctl, Brightness b) async {
    SharedPreferences.setMockInitialValues({});
    tester.view.physicalSize = const Size(780, 1688);
    tester.view.devicePixelRatio = 2;
    addTearDown(tester.view.reset);
    final theme = ggTheme(b);
    final nav = GlobalKey<NavigatorState>();
    await tester.pumpWidget(RepaintBoundary(
      key: shot,
      child: MaterialApp(
        debugShowCheckedModeBanner: false,
        navigatorKey: nav,
        theme: theme.copyWith(
            textTheme: theme.textTheme.apply(
                fontFamily: 'Roboto', fontFamilyFallback: ['Emoji'])),
        home: const Scaffold(),
      ),
    ));
    // Pushed as from Home, so the app bar has its back arrow.
    unawaited(nav.currentState!.push(MaterialPageRoute<void>(
        builder: (_) => ChatScreen(
              pc: PairedPc(
                  id: 'p',
                  name: 'My PC',
                  ip: '127.0.0.1',
                  port: 1,
                  scheme: 'https',
                  token: 't'),
              createController: () => ctl,
            ))));
    for (var i = 0; i < 20; i++) {
      await tester.pump(const Duration(milliseconds: 50));
    }
  }

  Future<void> frames(WidgetTester tester) async {
    for (var i = 0; i < 20; i++) {
      await tester.pump(const Duration(milliseconds: 50));
    }
  }

  Future<void> save(WidgetTester tester, String name) async {
    final box =
        shot.currentContext!.findRenderObject()! as RenderRepaintBoundary;
    await tester.runAsync(() async {
      final image = await box.toImage(pixelRatio: 2);
      final png = await image.toByteData(format: ui.ImageByteFormat.png);
      image.dispose();
      final f = File('build/shots/$name.png');
      await f.parent.create(recursive: true);
      await f.writeAsBytes(png!.buffer.asUint8List());
    });
  }

  for (final b in Brightness.values) {
    testWidgets('shots, ${b.name}', (tester) async {
      await open(tester, _chat(approval: false), b);
      await save(tester, 'chat_${b.name}');

      // From the card, then from the strip row.
      await tester.tap(find.descendant(
          of: find.byType(WorkerCard), matching: find.text('#2 reviewer')));
      await frames(tester);
      expect(find.byType(WorkerSheet), findsOneWidget);
      await save(tester, 'worker_${b.name}');
      await tester.tap(find.byTooltip('Close'));
      await frames(tester);
      expect(find.byType(WorkerSheet), findsNothing);
      await tester.tap(find.descendant(
          of: find.byType(WorkerStrip), matching: find.text('#1 builder')));
      await frames(tester);
      expect(find.byType(WorkerSheet), findsOneWidget);
      await save(tester, 'worker_live_${b.name}');

      await tester.pumpWidget(const SizedBox());
      await open(tester, _chat(approval: true), b);
      await save(tester, 'approval_${b.name}');
    });
  }
}
