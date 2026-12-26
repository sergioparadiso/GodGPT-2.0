import 'dart:async';

import 'package:flutter/material.dart';

import '../theme.dart';
import 'chat_api.dart' show JobInfo;
import 'chat_controller.dart';

/// One job row: icon, #id, kind + label, age ticking every second,
/// 'full output' and 'cancel' buttons, live output below (mobile.py:1038-1063).
class _JobRow extends StatelessWidget {
  const _JobRow({
    super.key,
    required this.ctl,
    required this.job,
    required this.now,
    required this.fullLoaded,
  });
  final ChatController ctl;
  final JobInfo job;
  final DateTime now;
  final bool fullLoaded;

  String _age() {
    final started = job.started ?? 0;
    final ended = job.ended ?? 0;
    final end = ended > 0 ? ended : now.millisecondsSinceEpoch ~/ 1000;
    final s = started > 0 && end > started ? end - started : 0;
    final txt = s < 60
        ? '${s}s'
        : '${s ~/ 60}m${(s % 60).toString().padLeft(2, '0')}';
    final exit = job.exit;
    return '${job.status} · $txt'
        '${job.status == 'error' && exit != null ? ' · exit $exit' : ''}';
  }

  Widget _icon(GgColors gg) => switch (job.status) {
        'running' => SizedBox(
            width: 14,
            height: 14,
            child: CircularProgressIndicator(strokeWidth: 2, color: gg.run)),
        'done' => Icon(Icons.check, size: 16, color: gg.ok),
        'error' => Icon(Icons.close, size: 16, color: gg.fail),
        _ => Icon(Icons.stop, size: 16, color: gg.wait),
      };

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final gg = GgColors.of(context);
    final small =
        theme.textTheme.bodySmall?.copyWith(color: cs.onSurfaceVariant);
    final text = ctl.jobText(job.id);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(10, 4, 10, 0),
          child: Row(
            children: [
              _icon(gg),
              const SizedBox(width: 6),
              Text('#${job.id}', style: theme.textTheme.labelLarge),
              const SizedBox(width: 6),
              Expanded(
                child: Text('${job.kind} ${job.label}'.trim(),
                    maxLines: 1, overflow: TextOverflow.ellipsis, style: small),
              ),
            ],
          ),
        ),
        Padding(
          padding: const EdgeInsets.only(left: 30, right: 4),
          child: Row(
            children: [
              Expanded(
                child: Text(_age(),
                    maxLines: 1, overflow: TextOverflow.ellipsis, style: small),
              ),
              TextButton(
                onPressed: fullLoaded
                    ? null
                    : () => unawaited(ctl.loadJobOutput(job.id, full: true)),
                child: Text(fullLoaded ? 'full ✓' : 'full output'),
              ),
              if (job.running)
                TextButton(
                  onPressed: () => unawaited(ctl.killJob(job.id)),
                  child: const Text('cancel'),
                ),
            ],
          ),
        ),
        if (text.isNotEmpty)
          Container(
            margin: const EdgeInsets.fromLTRB(10, 0, 10, 6),
            constraints: const BoxConstraints(maxHeight: 160),
            decoration: BoxDecoration(
                color: gg.surf0,
                border: Border.all(color: gg.line),
                borderRadius: BorderRadius.circular(Gg.rSm)),
            child: SingleChildScrollView(
              reverse: true,
              padding: const EdgeInsets.all(8),
              child: SelectableText(
                text,
                style: const TextStyle(
                    fontFamily: 'monospace', fontSize: 12, height: 1.35),
              ),
            ),
          ),
      ],
    );
  }
}

/// Background jobs strip (D18, mobile.py:992-1077): one row per job with its
/// live output, the whole kept output on demand and cancel while it runs.
/// Finished jobs hide after 15 minutes unless the panel is open.
class JobsPanel extends StatefulWidget {
  const JobsPanel({super.key, required this.ctl});
  final ChatController ctl;

  @override
  State<JobsPanel> createState() => _JobsPanelState();
}

class _JobsPanelState extends State<JobsPanel> {
  bool _open = false;
  Timer? _tick;

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  void _ensureTick(bool running) {
    if (running && _tick == null) {
      _tick = Timer.periodic(const Duration(seconds: 1), (_) {
        if (mounted) setState(() {});
      });
    } else if (!running && _tick != null) {
      _tick!.cancel();
      _tick = null;
    }
  }

  @override
  Widget build(BuildContext context) {
    final ctl = widget.ctl;
    final now = DateTime.now();
    final all = ctl.jobs.values.toList()
      ..sort((a, b) => a.id.compareTo(b.id));
    final vis = all
        .where((j) =>
            _open ||
            j.running ||
            (j.ended ?? 0) == 0 ||
            now.difference(
                    DateTime.fromMillisecondsSinceEpoch(j.ended! * 1000)) <
                const Duration(minutes: 15))
        .toList();
    final running = vis.where((j) => j.running).length;
    _ensureTick(running > 0);
    if (vis.isEmpty) return const SizedBox.shrink();
    final theme = Theme.of(context);
    return Card(
      margin: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      color: GgColors.of(context).surf1,
      clipBehavior: Clip.antiAlias,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          InkWell(
            onTap: () => setState(() => _open = !_open),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
              child: Row(
                children: [
                  Icon(_open ? Icons.expand_less : Icons.expand_more, size: 18),
                  const SizedBox(width: 6),
                  Expanded(
                    child: Text(
                      '${vis.length} background job${vis.length == 1 ? '' : 's'}'
                      '${running > 0 ? ' · $running running' : ''}',
                      style: theme.textTheme.titleSmall,
                    ),
                  ),
                ],
              ),
            ),
          ),
          if (_open)
            // Bounded: many jobs must not push the composer off the screen.
            ConstrainedBox(
              constraints: BoxConstraints(
                  maxHeight: MediaQuery.sizeOf(context).height * 0.35),
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    for (final j in vis)
                      _JobRow(
                        key: ValueKey('job${j.id}'),
                        ctl: ctl,
                        job: j,
                        now: now,
                        fullLoaded: ctl.jobFullLoaded(j.id),
                      ),
                  ],
                ),
              ),
            ),
        ],
      ),
    );
  }
}
