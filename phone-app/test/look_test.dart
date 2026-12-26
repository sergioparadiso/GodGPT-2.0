import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:godgpt_phone/chat/chat_api.dart';
import 'package:godgpt_phone/chat/chat_controller.dart';
import 'package:godgpt_phone/chat/chat_models.dart';
import 'package:godgpt_phone/chat/chat_panels.dart';
import 'package:godgpt_phone/chat/chat_widgets.dart';
import 'package:godgpt_phone/chat/composer.dart';
import 'package:godgpt_phone/chat/hold_position.dart';
import 'package:godgpt_phone/chat/jobs_panel.dart';
import 'package:godgpt_phone/theme.dart';

/// A controller that never talks to a PC.
class _Ctl extends ChatController {
  _Ctl()
      : super(
            api: ChatApi(
          base: () => Uri.parse('https://127.0.0.1:1'),
          token: () => 'tok',
          clientFactory: HttpClient.new,
        ));

  @override
  bool get busy => true;
}

const _long = 'a_very_long_name_that_can_never_fit_on_one_line_of_a_narrow_'
    'phone_screen_no_matter_what.dart';

Future<void> _pump(WidgetTester tester, Widget child,
    {Brightness brightness = Brightness.light, double height = 740}) async {
  tester.view.physicalSize = Size(360, height);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(
    theme: ggTheme(brightness),
    home: Scaffold(body: child),
  ));
  await tester.pump();
}

_Ctl _newCtl() {
  final ctl = _Ctl();
  addTearDown(ctl.dispose);
  return ctl;
}

double _contrast(Color a, Color b) {
  final x = a.computeLuminance() + 0.05, y = b.computeLuminance() + 0.05;
  return x > y ? x / y : y / x;
}

void main() {
  for (final b in Brightness.values) {
    testWidgets('everything fits 360 dp, ${b.name}', (tester) async {
      final now = DateTime.now().millisecondsSinceEpoch;
      final ctl = _newCtl();
      ctl.jobs[1] = JobInfo(
          id: 1, kind: 'cmd', label: _long, status: 'running', started: 1);
      final items = <ChatItem>[
        UserItem('hello $_long', queued: true),
        AssistantItem(
          text: 'See [this](https://x.y):\n\n> quoted\n\n```dart\n$_long\n```\n',
          reasoning: 'because $_long',
          model: 'vendor/$_long',
          speed: const SpeedInfo(
              genTps: 42.5, genN: 100, promptN: 2000, totalMs: 9000),
        ),
        ToolItem(
            name: 'read_file', args: {'path': _long}, ok: true, result: 'body'),
        ToolItem(
            name: 'mcp_server__tool', args: {'path': _long}, ok: false,
            result: 'boom $_long'),
        ToolItem(
            name: 'run_command', id: 't', args: {'command': _long},
            running: true, startedAt: now ~/ 1000, tail: 'line $_long')
          ..expanded = true,
        DiffItem(path: _long, lines: '@@ -1 +1 @@\n-a\n+b', adds: 1, dels: 1),
        DraftItem(_long, args: _long, chars: 5),
        RunSummaryItem(calls: 3, tools: 2, tps: 12.5, secs: 90),
      ];
      await _pump(
        tester,
        SingleChildScrollView(
          child: Column(children: [
            const TodoPanel(todos: [
              TodoEntry('first $_long', 'done'),
              TodoEntry('second $_long', 'doing'),
              TodoEntry('third', 'pending'),
            ]),
            for (final gears in [false, true])
              for (final it in items)
                buildChatItem(it, ctl: ctl, gears: gears),
            ApprovalCard(
                approval: PendingApproval(
                    id: 1, name: 'run_command', args: {'command': _long},
                    agent: 'builder'),
                onDecide: (_) {}),
            AskCard(
                ask: PendingAsk(
                    id: 2, question: 'Which $_long?', options: ['a', _long]),
                onAnswer: (_) {}),
            JobsPanel(ctl: ctl),
            BusyBar(busy: true, status: _long, onStop: () {}),
            Composer(ctl: ctl, controller: TextEditingController()),
          ]),
        ),
        brightness: b,
        height: 5000,
      );
      expect(tester.takeException(), isNull);
      await tester.tap(find.text('Plan 1/3'));
      await tester.tap(find.text('1 background job · 1 running'));
      await tester.pump();
      expect(tester.takeException(), isNull);
      expect(find.text('Stop'), findsOneWidget); // BusyBar only
    });

    test('state colours are readable, ${b.name}', () {
      final gg = ggTheme(b).extension<GgColors>()!;
      // Text colours on the page (diffs and stats sit there).
      for (final c in [gg.run, gg.ok, gg.wait, gg.fail, gg.idle]) {
        expect(_contrast(c, gg.surf0), greaterThanOrEqualTo(4.5));
      }
      // Deny and the running banner are text on a panel.
      expect(_contrast(gg.fail, gg.surf2), greaterThanOrEqualTo(4.5));
      expect(_contrast(gg.run, gg.surf1), greaterThanOrEqualTo(4.5));
      // Icons on panels.
      for (final c in [gg.run, gg.ok, gg.wait, gg.fail, gg.idle]) {
        expect(_contrast(c, gg.surf2), greaterThanOrEqualTo(3));
      }
    });
  }

  testWidgets('a tool result shows only on failure or with Gears',
      (tester) async {
    final ctl = _newCtl();
    final ok = ToolItem(name: 'read_file', ok: true, result: 'quiet');
    final bad = ToolItem(name: 'read_file', ok: false, result: 'loud');
    Widget rows(bool gears) => Column(children: [
          ToolCard(item: ok, ctl: ctl, gears: gears),
          ToolCard(item: bad, ctl: ctl, gears: gears),
        ]);
    await _pump(tester, rows(false));
    expect(find.text('quiet'), findsNothing);
    expect(find.text('loud'), findsOneWidget);
    final gg = ggTheme(Brightness.light).extension<GgColors>()!;
    expect(tester.widget<Icon>(find.byIcon(Icons.check)).color, gg.ok);
    expect(tester.widget<Icon>(find.byIcon(Icons.error_outline)).color, gg.fail);
    expect(tester.getSize(find.byType(ToolCard).first).height, 44); // 40 + gap

    await _pump(tester, rows(true));
    expect(find.text('quiet'), findsOneWidget);
  });

  testWidgets('approval: Allow / Always / Deny send yes / all / no',
      (tester) async {
    final got = <String>[];
    await _pump(
        tester,
        ApprovalCard(
            approval: PendingApproval(id: 1, name: 'run_command'),
            onDecide: got.add));
    for (final l in ['Allow', 'Always', 'Deny']) {
      await tester.tap(find.text(l));
    }
    expect(got, ['yes', 'all', 'no']);
  });

  testWidgets('thinking closes by itself only when the user never touched it',
      (tester) async {
    Widget block(Object owner, {required bool live}) => Column(children: [
          ThinkingBlock(owner: owner, text: 'hmm', live: live, durationMs: 5),
        ]);
    final a = AssistantItem();
    await _pump(tester, block(a, live: true));
    expect(find.text('hmm'), findsOneWidget);
    await _pump(tester, block(a, live: false));
    expect(find.text('hmm'), findsNothing);

    // Closed and opened again while live: it stays, also after a remount.
    final b = AssistantItem();
    await _pump(tester, const SizedBox());
    await _pump(tester, block(b, live: true));
    await tester.tap(find.textContaining('Thinking'));
    await tester.pump();
    expect(find.text('hmm'), findsNothing);
    await tester.tap(find.textContaining('Thinking'));
    await _pump(tester, block(b, live: false));
    expect(find.text('hmm'), findsOneWidget);
    await _pump(tester, const SizedBox());
    await _pump(tester, block(b, live: false));
    expect(find.text('hmm'), findsOneWidget);
    expect(
        tester
            .getSize(find.ancestor(
                of: find.textContaining('Thought'),
                matching: find.byType(InkWell)))
            .height,
        greaterThanOrEqualTo(40));
  });

  testWidgets('tool, thinking and diff folds go through HoldPosition',
      (tester) async {
    final ctl = _newCtl();
    var held = 0;
    await _pump(
      tester,
      HoldPosition(
        hold: (_, change) {
          held++;
          change();
        },
        child: Column(children: [
          ToolCard(
              item: ToolItem(name: 'read_file', ok: true, result: 'tool body'),
              ctl: ctl),
          const ThinkingBlock(text: 'thought body'),
          DiffCard(
              item: DiffItem(path: 'a.dart', lines: '+b', adds: 1, dels: 0)),
        ]),
      ),
    );
    await tester.tap(find.byType(ToolCard));
    await tester.tap(find.text('Thought'));
    await tester.tap(find.textContaining('a.dart'));
    await tester.pump();
    expect(held, 3);
    expect(find.text('tool body'), findsOneWidget);
    expect(find.text('thought body'), findsOneWidget);
    expect(find.byType(DiffText), findsOneWidget);
  });

  testWidgets('reply stats: one line, pills with Gears', (tester) async {
    final ctl = _newCtl();
    final a = AssistantItem(
        text: 'hi',
        model: 'vendor/m1',
        speed: const SpeedInfo(genTps: 42.5, genN: 100));
    await _pump(tester, buildChatItem(a, ctl: ctl));
    expect(find.text('m1 · 42.5 t/s · 100 tokens'), findsOneWidget);
    expect(tester.getSize(find.byTooltip('Copy')).height,
        greaterThanOrEqualTo(40));
    await _pump(tester, buildChatItem(a, ctl: ctl, gears: true));
    expect(find.text('m1'), findsOneWidget);
  });
}
