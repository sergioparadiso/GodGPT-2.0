import 'dart:async';

import 'package:flutter/material.dart';

import 'chat_controller.dart';
import 'chat_models.dart';
import 'chat_widgets.dart';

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

/// End-state glyph: ✓ ok, ✗ failed, ⏱ timeout, · neutral (mobile.py wkEnd).
String workerEndGlyph(WorkerState w) => switch (w.status) {
      'done' => '✓',
      'timeout' => '⏱',
      'stopped' || 'error' || 'limit' => '✗',
      _ => '·',
    };

bool workerLive(WorkerState w) =>
    w.status.isEmpty || w.status == 'running' || w.status == 'starting';

String _name(WorkerState w) =>
    '#${w.id} ${w.role.isEmpty ? 'worker' : w.role}';

/// 'B2', or '' when only one batch is on screen.
String _tag(WorkerState w) => w.batchTag.isEmpty || w.batchTag.startsWith('B')
    ? w.batchTag
    : 'B${w.batchTag}';

Widget _stateIcon(BuildContext context, WorkerState w) {
  if (workerLive(w)) {
    return const SizedBox(
        width: 12,
        height: 12,
        child: CircularProgressIndicator(strokeWidth: 2));
  }
  final cs = Theme.of(context).colorScheme;
  return Text(workerEndGlyph(w),
      style: TextStyle(color: w.status == 'done' ? Colors.green : cs.error));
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

/// One worker card (D19, mobile.py:1118-1164, 1467-1532): #id + role, task and
/// live doing line; open it for the nested tool rows and the final report.
class WorkerCard extends StatelessWidget {
  const WorkerCard({
    super.key,
    required this.w,
    required this.ctl,
    required this.open,
    required this.onToggle,
    this.gears = false,
  });
  final WorkerState w;
  final ChatController ctl;
  final bool open;
  final VoidCallback onToggle;
  final bool gears;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final small =
        theme.textTheme.bodySmall?.copyWith(color: cs.onSurfaceVariant);
    final live = workerLive(w);
    final tag = _tag(w);
    final meta = w.tools.isEmpty
        ? ''
        : '${w.tools.length} tool${w.tools.length == 1 ? '' : 's'}';
    // the card is stateless and rebuilds only with the transcript: the age
    // ticks in its own widget, or every live card froze at one value
    final ticking = live && w.t0 > 0;
    return Card(
      margin: EdgeInsets.fromLTRB(14.0 * w.depth.clamp(0, 4), 4, 0, 4),
      color: cs.surfaceContainer,
      clipBehavior: Clip.antiAlias,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          InkWell(
            onTap: onToggle,
            child: Padding(
              padding: const EdgeInsets.fromLTRB(10, 8, 10, 8),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      _stateIcon(context, w),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                            '${tag.isEmpty ? '' : '$tag '}${_name(w)}',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: theme.textTheme.titleSmall),
                      ),
                      if (meta.isNotEmpty)
                        Text(ticking ? '$meta · ' : meta, style: small),
                      if (ticking) _LiveAge(t0: w.t0, style: small),
                      Icon(open ? Icons.expand_less : Icons.expand_more,
                          size: 18),
                    ],
                  ),
                  if (w.label.isNotEmpty)
                    Text(w.label,
                        maxLines: open ? null : 1,
                        overflow: open ? null : TextOverflow.ellipsis,
                        style: small),
                  if (w.doing.isNotEmpty)
                    Text(w.doing,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: small?.copyWith(fontStyle: FontStyle.italic)),
                ],
              ),
            ),
          ),
          if (open)
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 0, 10, 8),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  for (final t in w.tools)
                    ToolCard(
                        key: ObjectKey(t),
                        item: t,
                        ctl: ctl,
                        gears: gears,
                        inWorker: true),
                  if (w.report.isNotEmpty) ...[
                    const SizedBox(height: 6),
                    Text('report', style: small),
                    MarkdownText(w.report),
                  ],
                ],
              ),
            ),
        ],
      ),
    );
  }
}

/// Pinned worker strip (D20-D22, mobile.py:1165-1277, 1278-1453): tree-ordered
/// rows with spinner/state, name, doing, age and batch tag; tap a row to jump
/// to its card. Batch progress head ('⚡ 5/8 · 1 failed (1 timeout) · 1:12' +
/// bar), kept 60 s after the batch ends. Opens and closes by itself at run
/// edges; a user tap wins for the rest of the run.
class WorkerStrip extends StatefulWidget {
  const WorkerStrip({super.key, required this.ctl, required this.onJump});
  final ChatController ctl;

  /// Scrolls the transcript to this worker's card.
  final void Function(WorkerState w) onJump;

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
      color: cs.surfaceContainerHigh,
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
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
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
                        Text(
                          '${workers.length} worker${workers.length == 1 ? '' : 's'}'
                          '${_open ? '' : ' · tap to show'}',
                          style: small,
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
                        color: barBad ? cs.error : Colors.green,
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
      onTap: () => widget.onJump(w),
      child: Padding(
        padding:
            EdgeInsets.fromLTRB(12.0 + 14 * w.depth.clamp(0, 4), 6, 12, 6),
        child: Row(
          children: [
            SizedBox(
                width: 16, child: Center(child: _stateIcon(context, w))),
            const SizedBox(width: 6),
            Expanded(
              child: Text('${tag.isEmpty ? '' : '$tag '}${_name(w)}',
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: Theme.of(context).textTheme.bodySmall),
            ),
            const SizedBox(width: 6),
            Expanded(
              flex: 2,
              child: Text(w.doing.isNotEmpty ? w.doing : w.label,
                  maxLines: 1, overflow: TextOverflow.ellipsis, style: small),
            ),
            if (workerLive(w) && w.t0 > 0) ...[
              const SizedBox(width: 6),
              Text(workerAgo(now - w.t0), style: small),
            ],
          ],
        ),
      ),
    );
  }
}
