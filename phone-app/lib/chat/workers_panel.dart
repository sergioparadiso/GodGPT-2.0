import 'dart:async';

import 'package:flutter/material.dart';

import '../theme.dart';
import 'chat_controller.dart';
import 'chat_models.dart';
import 'chat_widgets.dart';
import 'hold_position.dart';
import 'row_guard.dart';

/// '1m02' / '2h03' from milliseconds (mobile.py wsAgo).
String workerAgo(int ms) {
  final s = ms <= 0 ? 0 : (ms / 1000).round();
  if (s < 60) return '${s}s';
  final m = s ~/ 60;
  if (m < 60) return '${m}m${(s % 60).toString().padLeft(2, '0')}';
  return '${m ~/ 60}h${(m % 60).toString().padLeft(2, '0')}';
}

/// 'm:ss' from seconds (mobile.py fmtEl).
String fmtElapsedSec(num sec) {
  final s = sec <= 0 ? 0 : sec.round();
  return '${s ~/ 60}:${(s % 60).toString().padLeft(2, '0')}';
}

/// How a worker's state looks everywhere: one colour, one word, one icon.
typedef WorkerLook = ({Color color, String label, IconData icon});

WorkerLook workerLook(BuildContext context, WorkerState w) {
  final gg = GgColors.of(context);
  if (workerLive(w)) {
    return (color: gg.run, label: 'running', icon: Icons.play_arrow);
  }
  return switch (w.status) {
    'done' => (color: gg.ok, label: 'done', icon: Icons.check),
    'timeout' => (color: gg.wait, label: 'timeout', icon: Icons.schedule),
    'limit' => (color: gg.wait, label: 'limit', icon: Icons.hourglass_bottom),
    'stopped' => (
        color: gg.idle,
        label: 'stopped',
        icon: Icons.stop_circle_outlined
      ),
    'error' => (color: gg.fail, label: 'failed', icon: Icons.error_outline),
    _ => (
        color: gg.idle,
        label: w.status,
        icon: Icons.radio_button_unchecked
      ),
  };
}

bool workerLive(WorkerState w) =>
    w.status.isEmpty || w.status == 'running' || w.status == 'starting';

String _name(WorkerState w) =>
    '#${w.id} ${w.role.isEmpty ? 'worker' : w.role}';

/// 'B2', or '' when only one batch is on screen.
String _tag(WorkerState w) => w.batchTag.isEmpty || w.batchTag.startsWith('B')
    ? w.batchTag
    : 'B${w.batchTag}';

String _toolCount(WorkerState w) =>
    '${w.tools.length} tool${w.tools.length == 1 ? '' : 's'}';

/// A worker's text, with a note when the PC left out its end.
Widget _workerMarkdown(String text, int missing, TextStyle? small) {
  final body = MarkdownText(text, loadImages: false);
  if (missing <= 0) return body;
  return Column(
    crossAxisAlignment: CrossAxisAlignment.start,
    children: [
      body,
      Text('[… $missing more characters not shown]', style: small),
    ],
  );
}

Widget _stateIcon(BuildContext context, WorkerState w) {
  final look = workerLook(context, w);
  return SizedBox(
    width: 16,
    child: Center(
      child: workerLive(w)
          ? SizedBox(
              width: 12,
              height: 12,
              child:
                  CircularProgressIndicator(strokeWidth: 2, color: look.color))
          : Icon(look.icon, size: 16, color: look.color),
    ),
  );
}

/// The state as a word, for readers who cannot tell the colours apart.
Widget _stateWord(BuildContext context, WorkerState w) {
  final look = workerLook(context, w);
  return Text(look.label,
      style: Theme.of(context)
          .textTheme
          .bodySmall
          ?.copyWith(color: look.color, fontWeight: FontWeight.w600));
}

/// Ticking while the worker runs, its total time once it ended.
Widget? _age(WorkerState w, TextStyle? style) {
  if (w.t0 <= 0) return null;
  if (workerLive(w)) return _LiveAge(t0: w.t0, style: style);
  return w.endedAt > w.t0
      ? Text(workerAgo(w.endedAt - w.t0), style: style)
      : null;
}

/// A live worker's age, ticking once a second on its own.
class _LiveAge extends StatefulWidget {
  const _LiveAge({required this.t0, this.style});
  final int t0;
  final TextStyle? style;

  @override
  State<_LiveAge> createState() => _LiveAgeState();
}

class _LiveAgeState extends State<_LiveAge> {
  Timer? _tick;

  @override
  void initState() {
    super.initState();
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => Text(
      workerAgo(DateTime.now().millisecondsSinceEpoch - widget.t0),
      style: widget.style);
}

/// One worker card (D19, mobile.py:1118-1164, 1467-1532): #id + role, state,
/// task and live doing line. Its size does not depend on the tools or the
/// report: a tap shows those in the [WorkerSheet].
class WorkerCard extends StatelessWidget {
  const WorkerCard({super.key, required this.w, required this.onOpen});
  final WorkerState w;
  final VoidCallback onOpen;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final gg = GgColors.of(context);
    final small = theme.textTheme.bodySmall?.copyWith(color: gg.idle);
    final tag = _tag(w);
    // the card is stateless and rebuilds only with the transcript: the age
    // ticks in its own widget, or every live card froze at one value
    final age = _age(w, small);
    return Card(
      margin: EdgeInsets.fromLTRB(14.0 * w.depth.clamp(0, 4), 4, 0, 4),
      color: gg.surf1,
      clipBehavior: Clip.antiAlias,
      child: InkWell(
        onTap: onOpen,
        child: Container(
          constraints: const BoxConstraints(minHeight: Gg.hit),
          decoration: BoxDecoration(
              border: Border(
                  left: BorderSide(
                      color: workerLook(context, w).color, width: 3))),
          padding: const EdgeInsets.fromLTRB(8, Gg.s2, 8, Gg.s2),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Row(
                children: [
                  _stateIcon(context, w),
                  const SizedBox(width: Gg.s2),
                  Expanded(
                    child: Text('${tag.isEmpty ? '' : '$tag '}${_name(w)}',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: theme.textTheme.titleSmall),
                  ),
                  Icon(Icons.chevron_right, size: 18, color: gg.idle),
                ],
              ),
              Wrap(
                children: [
                  _stateWord(context, w),
                  if (age != null) ...[Text(' · ', style: small), age],
                  if (w.tools.isNotEmpty)
                    Text(' · ${_toolCount(w)}', style: small),
                ],
              ),
              if (w.label.isNotEmpty)
                Text(w.label,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: small),
              if (w.doing.isNotEmpty && workerLive(w))
                Text(w.doing,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: small?.copyWith(fontStyle: FontStyle.italic)),
            ],
          ),
        ),
      ),
    );
  }
}

/// Everything one worker did, nearly full screen over the chat: the header
/// stays put above its tool calls and report. The transcript below does not
/// move, so closing the sheet returns to the same place.
class WorkerSheet extends StatefulWidget {
  const WorkerSheet({
    super.key,
    required this.worker,
    required this.ctl,
    required this.hasCard,
    required this.onShow,
    this.gears = false,
  });
  final WorkerState worker;
  final ChatController ctl;

  /// Whether the transcript has a card for this worker right now.
  final bool Function(WorkerState w) hasCard;

  /// Scrolls the transcript to the worker's card, after the sheet closed.
  final void Function(WorkerState w) onShow;
  final bool gears;

  static Future<void> open(
    BuildContext context, {
    required WorkerState worker,
    required ChatController ctl,
    required bool Function(WorkerState w) hasCard,
    required void Function(WorkerState w) onShow,
    bool gears = false,
  }) {
    FocusManager.instance.primaryFocus?.unfocus();
    return showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      clipBehavior: Clip.antiAlias,
      builder: (context) => SizedBox(
        height: MediaQuery.sizeOf(context).height * 0.94,
        child: WorkerSheet(
          worker: worker,
          ctl: ctl,
          hasCard: hasCard,
          onShow: onShow,
          gears: gears,
        ),
      ),
    );
  }

  @override
  State<WorkerSheet> createState() => _WorkerSheetState();
}

class _WorkerSheetState extends State<WorkerSheet> {
  final ScrollController _scroll = ScrollController();
  final GlobalKey _reportKey = GlobalKey();
  late WorkerState _w = widget.worker;

  /// Follow new output: only while the reader is at the end.
  late bool _stick;
  late bool _hadReport;

  @override
  void initState() {
    super.initState();
    _hadReport = _w.report.isNotEmpty;
    _stick = !_hadReport;
    if (_hadReport) {
      unawaited(_toReport());
    } else {
      WidgetsBinding.instance.addPostFrameCallback((_) => _follow());
    }
  }

  @override
  void dispose() {
    _scroll.dispose();
    super.dispose();
  }

  /// A history reload replaces every [WorkerState]: take the one with the same
  /// key. False when the chat no longer lists this worker; its last known
  /// state then stays on screen.
  bool _refresh() {
    final all = widget.ctl.workersOrdered;
    for (final w in all) {
      if (w.key == _w.key) {
        _w = w;
        return true;
      }
    }
    // One of the two may still be known by its hub id only.
    for (final w in all) {
      if (w.id == _w.id && (w.key == '${w.id}' || _w.key == '${_w.id}')) {
        _w = w;
        return true;
      }
    }
    return false;
  }

  void _follow() {
    if (!mounted || !_stick || !_scroll.hasClients) return;
    final pos = _scroll.position;
    // Never take the list out of the reader's hand.
    if (pos.isScrollingNotifier.value || pos.extentAfter <= 0) return;
    _scroll.jumpTo(pos.maxScrollExtent);
  }

  bool _onScroll(ScrollNotification n) {
    if (n.depth != 0) return false; // a scrollable box inside a tool call
    if (n is ScrollUpdateNotification || n is ScrollEndNotification) {
      _stick = n.metrics.extentAfter < 24;
    }
    return false;
  }

  /// Puts the top of the report at the top. It is the last row, so it may not
  /// be built yet.
  Future<void> _toReport() async {
    _stick = false;
    for (var i = 0; i < 20; i++) {
      await WidgetsBinding.instance.endOfFrame;
      if (!mounted || !_scroll.hasClients) return;
      final at = _reportKey.currentContext;
      if (at != null && at.mounted) {
        await Scrollable.ensureVisible(at);
        return;
      }
      _scroll.jumpTo(_scroll.position.maxScrollExtent);
    }
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
        listenable: widget.ctl,
        builder: (context, _) {
          final listed = _refresh();
          final w = _w;
          if (!_hadReport && w.report.isNotEmpty) {
            _hadReport = true;
            if (_stick) unawaited(_toReport());
          }
          return Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              _header(context, w, listed),
              Expanded(child: _list(context, w)),
            ],
          );
        },
      );

  Widget _header(BuildContext context, WorkerState w, bool listed) {
    final theme = Theme.of(context);
    final gg = GgColors.of(context);
    final small = theme.textTheme.bodySmall?.copyWith(color: gg.idle);
    final age = _age(w, small);
    final card = listed && widget.hasCard(w);
    return Container(
      decoration: BoxDecoration(
        color: gg.surf1,
        border: Border(
          left: BorderSide(color: workerLook(context, w).color, width: 3),
          bottom: BorderSide(color: gg.line),
        ),
      ),
      padding: const EdgeInsets.fromLTRB(Gg.s3, Gg.s1, Gg.s1, Gg.s1),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              _stateIcon(context, w),
              const SizedBox(width: Gg.s2),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(_name(w),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: theme.textTheme.titleMedium),
                    Wrap(
                      children: [
                        _stateWord(context, w),
                        if (age != null) ...[Text(' · ', style: small), age],
                        Text(' · ${_toolCount(w)}', style: small),
                      ],
                    ),
                  ],
                ),
              ),
              IconButton(
                tooltip: 'Close',
                icon: const Icon(Icons.close),
                onPressed: () => Navigator.of(context).pop(),
              ),
            ],
          ),
          if (!listed)
            Text('No longer listed in this chat: last known state.',
                style: small),
          if (card || w.report.isNotEmpty)
            Wrap(
              children: [
                if (card)
                  TextButton(
                    onPressed: () {
                      Navigator.of(context).pop();
                      widget.onShow(w);
                    },
                    child: const Text('Show in chat'),
                  ),
                if (w.report.isNotEmpty)
                  TextButton(
                    onPressed: () => unawaited(_toReport()),
                    child: const Text('Go to report'),
                  ),
              ],
            ),
        ],
      ),
    );
  }

  Widget _list(BuildContext context, WorkerState w) {
    final small = Theme.of(context)
        .textTheme
        .bodySmall
        ?.copyWith(color: GgColors.of(context).idle);
    return HoldPosition(
      // This list is not reversed, so a header stays put by itself. Opening a
      // row is reading: stop following.
      hold: (_, change) {
        _stick = false;
        change();
      },
      child: NotificationListener<ScrollMetricsNotification>(
        onNotification: (n) {
          if (n.depth == 0) _follow();
          return false;
        },
        child: NotificationListener<ScrollNotification>(
          onNotification: _onScroll,
          child: ListView.builder(
            controller: _scroll,
            padding: const EdgeInsets.all(Gg.s3),
            itemCount: w.log.length + 2,
            itemBuilder: (context, i) {
              if (i == 0) {
                return w.label.isEmpty
                    ? const SizedBox.shrink()
                    : Padding(
                        padding: const EdgeInsets.only(bottom: Gg.s2),
                        child: SelectableText(w.label, style: small),
                      );
              }
              if (i <= w.log.length) {
                final t = w.log[i - 1];
                if (t is AssistantItem) {
                  return RowGuard(
                    key: ObjectKey(t),
                    what: 'a message',
                    resetToken: t.text.length,
                    builder: (_) => t.text.trim().isEmpty
                        ? const SizedBox.shrink()
                        : Padding(
                            padding:
                                const EdgeInsets.symmetric(vertical: Gg.s2),
                            child: _workerMarkdown(t.text, t.missing, small),
                          ),
                  );
                }
                if (t is! ToolItem) return const SizedBox.shrink();
                return RowGuard(
                  key: ObjectKey(t),
                  what: 'a tool call',
                  resetToken: t.running,
                  builder: (_) => ToolCard(
                      item: t,
                      ctl: widget.ctl,
                      gears: widget.gears,
                      inWorker: true),
                );
              }
              return _tail(w, small);
            },
          ),
        ),
      ),
    );
  }

  /// The report, or what the worker is doing until there is one.
  Widget _tail(WorkerState w, TextStyle? small) {
    if (w.report.isEmpty) {
      final live = workerLive(w);
      return Padding(
        padding: const EdgeInsets.only(top: Gg.s2),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            // '✎' is the end of the message shown in full just above.
            if (w.doing.isNotEmpty && !w.doing.startsWith('✎'))
              Text(w.doing,
                  style: small?.copyWith(fontStyle: FontStyle.italic)),
            if (!live) Text('This worker left no report.', style: small),
          ],
        ),
      );
    }
    return RowGuard(
      key: _reportKey,
      what: 'the report',
      resetToken: w.report.length,
      builder: (_) => Padding(
        padding: const EdgeInsets.only(top: Gg.s2),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text('report', style: small),
            _workerMarkdown(w.report, w.reportMissing, small),
          ],
        ),
      ),
    );
  }
}

/// Pinned worker strip (D20-D22, mobile.py:1165-1277, 1278-1453): tree-ordered
/// rows with spinner/state, name, doing, age and batch tag; tap a row to open
/// its sheet. Batch progress head ('⚡ 5/8 · 1 failed (1 timeout) · 1:12' +
/// bar), kept 60 s after the batch ends. Opens and closes by itself at run
/// edges; a user tap wins for the rest of the run.
class WorkerStrip extends StatefulWidget {
  const WorkerStrip({super.key, required this.ctl, required this.onOpen});
  final ChatController ctl;

  /// Shows this worker's [WorkerSheet].
  final void Function(WorkerState w) onOpen;

  @override
  State<WorkerStrip> createState() => _WorkerStripState();
}

class _WorkerStripState extends State<WorkerStrip> {
  bool _open = false;
  bool _wasLive = false;
  bool _userToggled = false;
  Timer? _tick;

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  void _syncAutoOpen(bool live) {
    // open/close only on the 0->N and N->0 edges, never against a user tap
    if (live && !_wasLive && !_userToggled) _open = true;
    if (!live && _wasLive) {
      if (!_userToggled) _open = false;
      _userToggled = false;
    }
    _wasLive = live;
  }

  void _ensureTick(bool needed) {
    if (needed && _tick == null) {
      _tick = Timer.periodic(const Duration(seconds: 1), (_) {
        if (mounted) setState(() {});
      });
    } else if (!needed && _tick != null) {
      _tick!.cancel();
      _tick = null;
    }
  }

  /// '2 failed (1 timeout)' / '1 timeout' (mobile.py failTxt).
  static String _failTxt(int failed, int timeouts) {
    if (timeouts > 0 && timeouts >= failed) return '$timeouts timeout';
    if (failed == 0) return '';
    return '$failed failed${timeouts > 0 ? ' ($timeouts timeout)' : ''}';
  }

  @override
  Widget build(BuildContext context) {
    final ctl = widget.ctl;
    final workers = ctl.workersOrdered;
    final batches = ctl.batches;
    final now = DateTime.now().millisecondsSinceEpoch;
    final liveWorkers = workers.where(workerLive).length;
    final liveBatches = batches.where((b) => !b.isFinal).toList();
    final recaps = batches
        .where((b) => b.isFinal && now - b.finalAtMs < 60000)
        .toList();
    _ensureTick(
        liveWorkers > 0 || liveBatches.isNotEmpty || recaps.isNotEmpty);
    if (workers.isEmpty && liveBatches.isEmpty && recaps.isEmpty) {
      _wasLive = false;
      _userToggled = false;
      return const SizedBox.shrink();
    }
    _syncAutoOpen(liveWorkers > 0);

    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final small =
        theme.textTheme.bodySmall?.copyWith(color: cs.onSurfaceVariant);
    // batch head: live batches win; a finished one keeps its recap 60 s
    final show = liveBatches.isNotEmpty
        ? liveBatches
        : [if (recaps.isNotEmpty) recaps.last];
    String? batchHead;
    double? barFrac;
    var barBad = false;
    if (show.isNotEmpty) {
      var total = 0, done = 0, failed = 0, timeouts = 0, queued = 0, secs = 0;
      for (final b in show) {
        total += b.total;
        done += b.done;
        failed += b.failed;
        timeouts += b.timeouts;
        queued += b.queued;
        final e = b.liveElapsedSec(now);
        if (e > secs) secs = e;
      }
      batchHead = [
        '⚡ $done/$total',
        _failTxt(failed, timeouts),
        if (liveBatches.isNotEmpty && queued > 0) '$queued queued',
        fmtElapsedSec(secs),
      ].where((s) => s.isNotEmpty).join(' · ');
      if (liveBatches.isNotEmpty && total > 0) {
        barFrac = ((done + failed) / total).clamp(0.0, 1.0);
        barBad = failed > 0;
      }
    }
    return Card(
      margin: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      color: GgColors.of(context).surf1,
      clipBehavior: Clip.antiAlias,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          InkWell(
            onTap: () => setState(() {
              _open = !_open;
              _userToggled = true;
            }),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Icon(_open ? Icons.expand_less : Icons.expand_more,
                          size: 18),
                      const SizedBox(width: 6),
                      Expanded(
                        child: Text(
                          liveWorkers > 0
                              ? '⚙ $liveWorkers running'
                              : (workers.isNotEmpty
                                  ? '⚙ workers done'
                                  : '⚙ swarm'),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: theme.textTheme.titleSmall,
                        ),
                      ),
                      if (workers.isNotEmpty)
                        Expanded(
                          child: Text(
                            '${workers.length} worker${workers.length == 1 ? '' : 's'}'
                            '${_open ? '' : ' · tap to show'}',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            textAlign: TextAlign.end,
                            style: small,
                          ),
                        ),
                    ],
                  ),
                  if (batchHead != null) Text(batchHead, style: small),
                  if (barFrac != null)
                    Padding(
                      padding: const EdgeInsets.only(top: 3),
                      child: LinearProgressIndicator(
                        value: barFrac,
                        minHeight: 3,
                        color: barBad
                            ? GgColors.of(context).fail
                            : GgColors.of(context).ok,
                        backgroundColor: cs.surfaceContainerHighest,
                      ),
                    ),
                  if (ctl.busy && ctl.mainDoing.isNotEmpty)
                    Text(ctl.mainDoing,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: small?.copyWith(fontStyle: FontStyle.italic)),
                ],
              ),
            ),
          ),
          if (_open && workers.isNotEmpty)
            // Bounded: a big swarm must not push the transcript off screen.
            ConstrainedBox(
              constraints: BoxConstraints(
                  maxHeight: MediaQuery.sizeOf(context).height * 0.25),
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    for (final w in workers) _row(context, w, now, small),
                  ],
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _row(BuildContext context, WorkerState w, int now, TextStyle? small) {
    final tag = _tag(w);
    return InkWell(
      onTap: () => widget.onOpen(w),
      child: Container(
        constraints: const BoxConstraints(minHeight: Gg.hitDense),
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
        // The name cell (indent included) has the same width in every row, so
        // the activity texts start in one column whatever the state's width.
        child: LayoutBuilder(
          builder: (context, box) => Row(
            children: [
              SizedBox(
                width: box.maxWidth * 0.38,
                child: Row(
                  children: [
                    SizedBox(width: 14.0 * w.depth.clamp(0, 4)),
                    _stateIcon(context, w),
                    const SizedBox(width: 6),
                    Expanded(
                      child: Text('${tag.isEmpty ? '' : '$tag '}${_name(w)}',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: Theme.of(context).textTheme.bodySmall),
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 6),
              Expanded(
                child: Text(w.doing.isNotEmpty ? w.doing : w.label,
                    maxLines: 1, overflow: TextOverflow.ellipsis, style: small),
              ),
              const SizedBox(width: 6),
              // With large text the age goes under the state word.
              ConstrainedBox(
                constraints: BoxConstraints(maxWidth: box.maxWidth * 0.4),
                child: Wrap(
                  alignment: WrapAlignment.end,
                  spacing: 6,
                  children: [
                    _stateWord(context, w),
                    if (workerLive(w) && w.t0 > 0)
                      Text(workerAgo(now - w.t0), style: small),
                  ],
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
