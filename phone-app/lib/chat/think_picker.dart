import 'dart:async';

import 'package:flutter/material.dart';

import '../theme.dart';
import 'chat_api.dart' show thinkLabel, thinkLevels;
import 'chat_controller.dart';

/// App-bar chip '💭 mid': this chat's thinking level. Hidden while unknown
/// and on an older PC (no /api/chat/(id)/think).
class ThinkChip extends StatelessWidget {
  const ThinkChip(
      {super.key, required this.ctl, this.enabled = true, this.hitHeight = 0});
  final ChatController ctl;
  final bool enabled;

  /// Height of the tap area around the chip. Pass [Gg.hitDense] where there is
  /// room; the default 56 dp app bar has none under its title.
  final double hitHeight;

  @override
  Widget build(BuildContext context) {
    final level = ctl.thinkLevel;
    if (!ctl.thinkSupported || level.isEmpty) return const SizedBox.shrink();
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final eff = ctl.thinkEffective;
    final resolved = level == 'auto' && eff.isNotEmpty && eff != 'auto';
    return Tooltip(
      message: 'Thinking: ${thinkLabel(level)}'
          '${resolved ? ' (now ${thinkLabel(eff)})' : ''} · this chat',
      child: InkWell(
        key: const ValueKey('think-chip'),
        onTap: enabled ? () => unawaited(ThinkPicker.open(context, ctl)) : null,
        borderRadius: BorderRadius.circular(Gg.rMd),
        child: ConstrainedBox(
          constraints:
              BoxConstraints(minWidth: Gg.hitDense, minHeight: hitHeight),
          child: Center(
            widthFactor: 1,
            heightFactor: 1,
            child: Container(
              padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
              decoration: BoxDecoration(
                borderRadius: BorderRadius.circular(Gg.rMd),
                border: Border.all(color: cs.outlineVariant),
              ),
              child: Text(
                '💭 ${thinkLabel(level)}',
                maxLines: 1,
                style: theme.textTheme.bodySmall
                    ?.copyWith(color: cs.onSurfaceVariant),
              ),
            ),
          ),
        ),
      ),
    );
  }
}

/// Bottom sheet with the six levels; the pick is stored on the PC per chat.
class ThinkPicker {
  static String _hint(String level) => switch (level) {
        'auto' => 'the model and the project default decide',
        'off' => 'no reasoning: fastest',
        'low' => 'a short think',
        'medium' => 'balanced',
        'high' => 'thinks longer',
        'max' => 'the most the model allows',
        _ => '',
      };

  static Future<void> open(BuildContext context, ChatController ctl) async {
    final picked = await showModalBottomSheet<String>(
      context: context,
      showDragHandle: true,
      isScrollControlled: true,
      builder: (ctx) => SafeArea(
        child: ListenableBuilder(
          listenable: ctl,
          builder: (ctx, _) {
            final eff = ctl.thinkEffective;
            return SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  ListTile(
                    title: const Text('Thinking level'),
                    subtitle: Text('This chat only'
                        '${ctl.thinkLevel == 'auto' && eff.isNotEmpty ? ' · auto is ${thinkLabel(eff)} now' : ''}'),
                  ),
                  for (final l in thinkLevels)
                    ListTile(
                      key: ValueKey('think-$l'),
                      dense: true,
                      selected: l == ctl.thinkLevel,
                      leading: Icon(l == ctl.thinkLevel
                          ? Icons.radio_button_checked
                          : Icons.radio_button_unchecked),
                      title: Text(thinkLabel(l)),
                      subtitle: Text(_hint(l)),
                      onTap: () => Navigator.pop(ctx, l),
                    ),
                ],
              ),
            );
          },
        ),
      ),
    );
    if (picked != null) await ctl.setThink(picked);
  }
}
