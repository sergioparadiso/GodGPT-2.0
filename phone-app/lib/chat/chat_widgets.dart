import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_markdown_plus/flutter_markdown_plus.dart';
import 'package:markdown/markdown.dart' as md;
import 'package:url_launcher/url_launcher.dart';

import '../theme.dart';
import 'chat_api.dart';
import 'chat_controller.dart';
import 'chat_models.dart';
import 'hold_position.dart';
import 'image_view.dart';

const TextStyle _mono =
    TextStyle(fontFamily: 'monospace', fontSize: 12, height: 1.35);

/// What the user opened or closed by hand, per transcript item: the row keeps
/// it when it scrolls out of view and when its content finishes.
final Expando<bool> _userOpen = Expando<bool>('userOpen');

/// Code, arguments and diffs: a hairline box on the page colour, so coloured
/// text keeps its contrast on every parent.
BoxDecoration _boxDecoration(GgColors gg) => BoxDecoration(
    color: gg.surf0,
    border: Border.all(color: gg.line),
    borderRadius: BorderRadius.circular(Gg.rSm));

/// A flat transcript row with a 2 dp state rail on its left.
class _RailRow extends StatelessWidget {
  const _RailRow({required this.color, required this.child});
  final Color color;
  final Widget child;

  @override
  Widget build(BuildContext context) => Container(
        margin: const EdgeInsets.symmetric(vertical: 2),
        decoration: BoxDecoration(
            border: Border(left: BorderSide(color: color, width: 2))),
        child: child,
      );
}

/// The tappable single-line head of a [_RailRow].
class _RailHead extends StatelessWidget {
  const _RailHead({required this.onTap, required this.children});
  final VoidCallback onTap;
  final List<Widget> children;

  @override
  Widget build(BuildContext context) => InkWell(
        onTap: onTap,
        child: ConstrainedBox(
          constraints: const BoxConstraints(minHeight: Gg.hitDense),
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: Gg.s2),
            child: Row(children: children),
          ),
        ),
      );
}

/// Builds the row for one transcript item. [gears] shows raw tool names and
/// arguments inline, and the full stats pills.
Widget buildChatItem(
  ChatItem item, {
  required ChatController ctl,
  bool gears = false,
}) =>
    switch (item) {
      UserItem u => UserBubble(item: u, api: ctl.api),
      AssistantItem a => AssistantBubble(item: a, gears: gears),
      ToolItem t => ToolCard(item: t, ctl: ctl, gears: gears),
      NoteItem n => NoteRow(item: n, api: ctl.api),
      DraftItem d => DraftRow(item: d),
      DiffItem d => DiffCard(item: d),
      RunSummaryItem r => RunSummaryRow(item: r, gears: gears),
    };

void copyText(BuildContext context, String text, {String done = 'Copied'}) {
  Clipboard.setData(ClipboardData(text: text));
  ScaffoldMessenger.maybeOf(context)?.showSnackBar(SnackBar(
      content: Text(done), duration: const Duration(seconds: 1)));
}

/// Opens an http/https link in the browser; anything else is copied instead.
Future<void> openLink(BuildContext context, String href) async {
  final uri = Uri.tryParse(href);
  if (uri == null ||
      !uri.hasScheme ||
      (uri.scheme != 'http' && uri.scheme != 'https')) {
    copyText(context, href, done: 'Link copied');
    return;
  }
  try {
    final ok = await launchUrl(uri, mode: LaunchMode.externalApplication);
    if (!ok && context.mounted) {
      copyText(context, href, done: 'Could not open — link copied');
    }
  } catch (_) {
    if (context.mounted) {
      copyText(context, href, done: 'Could not open — link copied');
    }
  }
}

/// A small visible error row (render and API failures are never silent),
/// with an optional Retry.
class ErrorRow extends StatelessWidget {
  const ErrorRow({super.key, required this.text, this.onRetry});
  final String text;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      margin: const EdgeInsets.symmetric(vertical: 3),
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
      decoration: BoxDecoration(
          color: cs.errorContainer, borderRadius: BorderRadius.circular(8)),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(Icons.error_outline, size: 16, color: cs.onErrorContainer),
          const SizedBox(width: 8),
          Expanded(
            child: SelectableText(text,
                style: TextStyle(color: cs.onErrorContainer, fontSize: 13)),
          ),
          if (onRetry != null)
            TextButton(
              onPressed: onRetry,
              style: TextButton.styleFrom(
                  foregroundColor: cs.onErrorContainer,
                  visualDensity: VisualDensity.compact),
              child: const Text('Retry'),
            ),
        ],
      ),
    );
  }
}

// ---- number formatting (mobile.py fmtN / fmtMs) ----------------------------

String fmtN(num n) =>
    n >= 10000 ? '${(n / 1000).toStringAsFixed(1)}k' : '$n';

String fmtMs(num ms) {
  if (ms < 1000) return '${ms.round()} ms';
  if (ms < 60000) return '${(ms / 1000).toStringAsFixed(1)} s';
  return '${ms ~/ 60000}m ${(ms % 60000 / 1000).round()}s';
}

String _short(Object? v, int n) {
  final s = '${v ?? ''}'.replaceAll(RegExp(r'\s+'), ' ').trim();
  return s.length > n ? '${s.substring(0, n)}…' : s;
}

/// Figures as one quiet line; [_Pill]s replace it when Gears is on.
class _StatsLine extends StatelessWidget {
  const _StatsLine(this.parts);
  final List<String> parts;

  @override
  Widget build(BuildContext context) => Text(
        parts.join(' · '),
        maxLines: 1,
        overflow: TextOverflow.ellipsis,
        style: Theme.of(context)
            .textTheme
            .labelSmall
            ?.copyWith(color: GgColors.of(context).idle),
      );
}

/// One small pill in a stats row (mobile.py pill).
class _Pill extends StatelessWidget {
  const _Pill(this.label, {this.strong});
  final String label;
  final String? strong;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    return Container(
      margin: const EdgeInsets.only(right: 6, top: 2, bottom: 2),
      padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2),
      decoration: BoxDecoration(
          color: cs.surfaceContainerHighest,
          borderRadius: BorderRadius.circular(10)),
      child: Text.rich(TextSpan(children: [
        if (strong != null)
          TextSpan(
              text: strong,
              style: theme.textTheme.labelSmall
                  ?.copyWith(fontWeight: FontWeight.bold)),
        if (strong != null) const TextSpan(text: ' '),
        TextSpan(text: label, style: theme.textTheme.labelSmall),
      ])),
    );
  }
}

class UserBubble extends StatelessWidget {
  const UserBubble({super.key, required this.item, required this.api});
  final UserItem item;
  final ChatApi api;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final small = theme.textTheme.bodySmall;
    final images = item.images;
    // the history text marks each picture's place: they are on screen now
    final text = images.isNotEmpty
        ? item.text
            .split('\n')
            .where((l) => l.trim() != '[image attached]')
            .join('\n')
        : item.text;
    return Align(
      alignment: Alignment.centerRight,
      child: ConstrainedBox(
        constraints:
            BoxConstraints(maxWidth: MediaQuery.sizeOf(context).width * 0.85),
        child: Container(
          margin: const EdgeInsets.symmetric(vertical: 4),
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
          decoration: BoxDecoration(
              // C2: dimmed until the running agent picks it up
              color: cs.primaryContainer
                  .withValues(alpha: item.queued ? 0.5 : 1),
              borderRadius: BorderRadius.circular(Gg.rMd)),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.end,
            mainAxisSize: MainAxisSize.min,
            children: [
              if (images.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(bottom: 6),
                  child: Wrap(
                    spacing: 6,
                    runSpacing: 6,
                    alignment: WrapAlignment.end,
                    children: [
                      for (final img in images)
                        ImageView(api: api, image: img, size: 72),
                    ],
                  ),
                ),
              if (text.trim().isNotEmpty)
                SelectableText(text,
                    style: TextStyle(color: cs.onPrimaryContainer)),
              if (item.queued)
                Text('queued',
                    style: small?.copyWith(color: cs.onPrimaryContainer)),
              if (item.error != null)
                Text('Not sent: ${item.error}',
                    style: small?.copyWith(color: cs.error)),
            ],
          ),
        ),
      ),
    );
  }
}

/// The answer: flat and full width, only the user gets a bubble.
class AssistantBubble extends StatelessWidget {
  const AssistantBubble({super.key, required this.item, this.gears = false});
  final AssistantItem item;

  /// Full stats pills instead of one muted line.
  final bool gears;

  static List<String> _statParts(AssistantItem a) {
    final s = a.speed;
    return [
      if (a.model.isNotEmpty) a.model.split('/').last,
      if (s == null && a.stats.isNotEmpty) a.stats,
      if (s != null && s.genTps > 0) '${s.genTps.toStringAsFixed(1)} t/s',
      if (s != null && s.genN > 0) '${fmtN(s.genN)} tokens',
      if (s != null && s.totalMs > 0) fmtMs(s.totalMs),
    ];
  }

  /// The exact figures of this call (mobile.py attachSpeed).
  static List<Widget> _speedPills(SpeedInfo s) => [
        if (s.genTps > 0) _Pill('t/s', strong: s.genTps.toStringAsFixed(1)),
        if (s.genN > 0) _Pill('tokens', strong: fmtN(s.genN)),
        if (s.totalMs > 0) _Pill(fmtMs(s.totalMs)),
        if (s.promptN > 0)
          _Pill('prompt tok${s.promptTps > 0 ? ' · ${s.promptTps.round()} t/s' : ''}',
              strong: fmtN(s.promptN)),
        if (s.cached > 0) _Pill('cached', strong: fmtN(s.cached)),
      ];

  @override
  Widget build(BuildContext context) {
    final statParts = _statParts(item);
    return Padding(
      padding:
          const EdgeInsets.symmetric(horizontal: Gg.s1, vertical: Gg.s2),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (item.reasoning.isNotEmpty)
            ThinkingBlock(
              owner: item,
              text: item.reasoning,
              live: item.streaming && item.text.isEmpty,
              durationMs: item.thoughtMs,
            ),
          if (item.text.isNotEmpty) MarkdownText(item.text),
          if (item.streaming && item.text.isEmpty && item.reasoning.isEmpty)
            const Padding(
              padding: EdgeInsets.all(4),
              child: SizedBox(
                  width: 16,
                  height: 16,
                  child: CircularProgressIndicator(strokeWidth: 2)),
            ),
          // D3: the stats row under a finished reply (mobile.py:617-653)
          if (!item.streaming && item.text.isNotEmpty)
            Row(
              children: [
                Expanded(
                  child: gears
                      ? Wrap(
                          children: [
                            if (item.model.isNotEmpty)
                              Tooltip(
                                message: 'model that generated this reply: '
                                    '${item.model}',
                                child: _Pill(item.model.split('/').last),
                              ),
                            if (item.speed != null)
                              ..._speedPills(item.speed!)
                            else if (item.stats.isNotEmpty)
                              _Pill(item.stats),
                          ],
                        )
                      : _StatsLine(statParts),
                ),
                IconButton(
                  iconSize: 16,
                  tooltip: 'Copy',
                  color: GgColors.of(context).idle,
                  style: IconButton.styleFrom(
                      minimumSize: const Size.square(Gg.hitDense),
                      tapTargetSize: MaterialTapTargetSize.shrinkWrap),
                  icon: const Icon(Icons.copy),
                  onPressed: () => copyText(context, item.text),
                ),
              ],
            ),
        ],
      ),
    );
  }
}

/// Collapsible model reasoning (D7): live with a ticking timer, then
/// 'Thought for Xs'; history shows 'Thought' (mobile.py:1661-1684).
/// Open while live, closed after, unless the user tapped it: a tap wins.
class ThinkingBlock extends StatefulWidget {
  const ThinkingBlock({
    super.key,
    required this.text,
    this.live = false,
    this.durationMs,
    this.owner,
  });
  final String text;
  final bool live;

  /// The transcript item: remembers the user's tap while the row is off
  /// screen. Without it the tap lasts as long as this widget's state.
  final Object? owner;

  /// Duration once finished (history `thoughtMs`); null = not saved.
  final int? durationMs;

  @override
  State<ThinkingBlock> createState() => _ThinkingBlockState();
}

class _ThinkingBlockState extends State<ThinkingBlock> {
  Timer? _tick;
  int _t0 = 0;

  Object get _key => widget.owner ?? this;
  bool get _open => _userOpen[_key] ?? widget.live;

  @override
  void initState() {
    super.initState();
    if (widget.live) _startTick();
  }

  void _startTick() {
    _t0 = DateTime.now().millisecondsSinceEpoch;
    _tick ??= Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void didUpdateWidget(ThinkingBlock old) {
    super.didUpdateWidget(old);
    if (old.live && !widget.live) {
      _tick?.cancel();
      _tick = null;
    }
  }

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final gg = GgColors.of(context);
    final style =
        theme.textTheme.bodySmall?.copyWith(color: gg.idle, height: 1.4);
    final open = _open;
    final String head;
    if (widget.live) {
      final ms = DateTime.now().millisecondsSinceEpoch - _t0;
      head = 'Thinking… ${fmtMs(ms)}';
    } else if (widget.durationMs != null && widget.durationMs! > 0) {
      head = 'Thought for ${fmtMs(widget.durationMs!)}';
    } else {
      head = 'Thought';
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        InkWell(
          onTap: () => HoldPosition.run(
              context, () => setState(() => _userOpen[_key] = !open)),
          child: ConstrainedBox(
            constraints: const BoxConstraints(minHeight: Gg.hitDense),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                Icon(open ? Icons.expand_less : Icons.expand_more,
                    size: 16, color: gg.idle),
                const SizedBox(width: 4),
                Text(head, style: style),
              ],
            ),
          ),
        ),
        if (open)
          Container(
            margin: const EdgeInsets.only(left: 7, bottom: Gg.s2),
            padding: const EdgeInsets.only(left: Gg.s3),
            decoration: BoxDecoration(
                border: Border(left: BorderSide(color: gg.line, width: 2))),
            child: SelectableText(widget.text, style: style),
          ),
      ],
    );
  }
}

/// Assistant markdown with per-code-block headers (D2, mobile.py:529-532,
/// 726-737): language label + Copy. Links open via url_launcher (http/https).
class MarkdownText extends StatelessWidget {
  const MarkdownText(this.data, {super.key, this.loadImages = true});
  final String data;

  /// False for text that may repeat a hostile page or file (workers): images
  /// are then links, because loading one already sends a request.
  final bool loadImages;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final gg = GgColors.of(context);
    final sheet = MarkdownStyleSheet.fromTheme(theme).copyWith(
      p: theme.textTheme.bodyMedium?.copyWith(height: 1.45),
      a: TextStyle(color: cs.primary, decoration: TextDecoration.underline),
      code: _mono.copyWith(backgroundColor: gg.surf2, color: cs.onSurface),
      codeblockDecoration: BoxDecoration(
          color: gg.surf2, borderRadius: BorderRadius.circular(Gg.rMd)),
      codeblockPadding: const EdgeInsets.all(10),
      // the package default is a fixed light blue, unreadable in dark mode
      blockquoteDecoration: BoxDecoration(
          color: gg.surf1,
          border: Border(left: BorderSide(color: gg.line, width: 3))),
      blockquotePadding:
          const EdgeInsets.symmetric(horizontal: Gg.s3, vertical: Gg.s2),
    );
    return MarkdownBody(
      data: data,
      selectable: true,
      styleSheet: sheet,
      onTapLink: (text, href, title) {
        if (href != null && href.isNotEmpty) {
          unawaited(openLink(context, href));
        }
      },
      imageBuilder: loadImages
          ? null
          : (uri, title, alt) => InkWell(
                onTap: () => unawaited(openLink(context, '$uri')),
                child: Text(
                    '🖼 ${alt != null && alt.trim().isNotEmpty ? alt : uri.scheme == 'data' ? 'image' : uri}',
                    maxLines: 3,
                    overflow: TextOverflow.ellipsis,
                    style: sheet.a),
              ),
      builders: {
        'pre': _CodeBlockBuilder(),
      },
    );
  }
}

/// D2: renders every fenced code block as a [CodeBlockCard] (lang + Copy)
/// instead of the default grey box (mobile.py codeBlock).
class _CodeBlockBuilder extends MarkdownElementBuilder {
  @override
  Widget? visitElementAfterWithContext(
    BuildContext context,
    md.Element element,
    TextStyle? preferredStyle,
    TextStyle? parentStyle,
  ) {
    // The parser keeps the newline before the closing fence.
    final code = _nodeText(element).replaceFirst(RegExp(r'\n+$'), '');
    if (code.isEmpty) return null;
    return CodeBlockCard(lang: _codeLang(element), code: code);
  }
}

/// The language of a fenced code block: the class sits on the `code` child.
String _codeLang(md.Element element) {
  for (final e in [element, ...?element.children?.whereType<md.Element>()]) {
    final m = RegExp(r'language-([\w+#.-]+)')
        .firstMatch(e.attributes['class'] ?? '');
    if (m != null) return m.group(1)!;
  }
  return '';
}

/// Plain text of a markdown element subtree (code block content).
String _nodeText(md.Element element) {
  // No catch here: a failure must reach the row guard (logged, error row)
  // instead of silently dropping the code block.
  final buf = StringBuffer();
  for (final c in element.children ?? const <md.Node>[]) {
    buf.write(c is md.Text ? c.text : (c is md.Element ? _nodeText(c) : ''));
  }
  return buf.toString();
}

/// A code block with its header: language label + Copy (mobile.py codeBlock).
class CodeBlockCard extends StatelessWidget {
  const CodeBlockCard(
      {super.key, required this.lang, required this.code, this.child});
  final String lang;
  final String code;
  final Widget? child;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    return Container(
      margin: const EdgeInsets.symmetric(vertical: 4),
      decoration: BoxDecoration(
          color: cs.surfaceContainerHighest,
          borderRadius: BorderRadius.circular(8)),
      clipBehavior: Clip.antiAlias,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Container(
            padding: const EdgeInsets.only(left: 10, right: 4),
            color: cs.surfaceContainerHighest,
            child: Row(
              children: [
                Expanded(
                  child: Text(lang.isEmpty ? 'code' : lang,
                      style: theme.textTheme.labelSmall
                          ?.copyWith(color: cs.onSurfaceVariant)),
                ),
                TextButton(
                  onPressed: () => copyText(context, code),
                  style: TextButton.styleFrom(
                      padding: const EdgeInsets.symmetric(horizontal: Gg.s2),
                      textStyle: theme.textTheme.labelMedium,
                      tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                      minimumSize: const Size.square(Gg.hitDense)),
                  child: const Text('Copy'),
                ),
              ],
            ),
          ),
          if (child != null)
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 0, 10, 10),
              child: child!,
            )
          else
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 0, 10, 10),
              child: SingleChildScrollView(
                scrollDirection: Axis.horizontal,
                child: SelectableText(code,
                    style: _mono.copyWith(color: cs.onSurface)),
              ),
            ),
        ],
      ),
    );
  }
}

/// Monospace, selectable, height-capped text box.
class MonoBox extends StatelessWidget {
  const MonoBox(this.text, {super.key, this.maxHeight = 280});
  final String text;
  final double maxHeight;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      constraints: BoxConstraints(maxHeight: maxHeight),
      decoration: _boxDecoration(GgColors.of(context)),
      child: SingleChildScrollView(
        padding: const EdgeInsets.all(8),
        child: SelectableText(text, style: _mono.copyWith(color: cs.onSurface)),
      ),
    );
  }
}

Widget _label(String s, TextStyle? style) => Padding(
      padding: const EdgeInsets.only(top: 6, bottom: 2),
      child: Text(s, style: style),
    );

// ---- friendly tool rows (D9, mobile.py:748-832) -----------------------------

const Map<String, List<String>> _friendly = {
  'read_file': ['👁', 'read'],
  'search_text': ['🔎', 'searched'],
  'glob_files': ['🔎', 'found files'],
  'grep_code': ['🔎', 'searched'],
  'grep_files': ['🔎', 'found files'],
  'list_dir': ['📁', 'listed'],
  'run_command': ['▶', 'ran'],
  'write_file': ['✏️', 'wrote'],
  'edit_file': ['✏️', 'edited'],
  'todo': ['🗒️', 'updated the plan'],
  'task': ['🤖', 'delegated'],
  'remember': ['🧧', 'remembered'],
  'recall': ['🧠', 'checked memory'],
  'rag_search': ['📚', 'searched the knowledge base'],
  'read_image': ['🖼️', 'looked at'],
  'media': ['🖼️', 'generated media'],
  'git_status': ['🌿', 'checked git status'],
  'git_diff': ['🌿', 'diffed'],
  'git_log': ['🌿', 'read git history'],
  'git_commit': ['🌿', 'committed'],
  'git_push': ['🌿', 'pushed'],
  'web_fetch': ['🌐', 'fetched'],
  'web_search': ['🌐', 'searched the web'],
};

const Map<String, String> _friendlyNow = {
  'read_file': 'read',
  'search_text': 'search',
  'glob_files': 'find files',
  'grep_code': 'search',
  'grep_files': 'find files',
  'list_dir': 'list',
  'run_command': 'run',
  'write_file': 'write',
  'edit_file': 'edit',
  'task': 'delegate',
  'remember': 'remember',
  'recall': 'check memory',
  'rag_search': 'search the knowledge base',
  'read_image': 'look at',
  'media': 'generate media',
  'git_status': 'check git status',
  'git_diff': 'diff',
  'git_log': 'read git history',
  'git_commit': 'commit',
  'git_push': 'push',
  'web_fetch': 'fetch',
  'web_search': 'search the web',
};

final RegExp _mcpRe = RegExp(r'^mcp_(.+?)__(.+)$');

/// `mcp_<server>__<tool>` -> (server, tool).
({String server, String tool})? mcpOf(String name) {
  final m = _mcpRe.firstMatch(name);
  return m == null
      ? null
      : (server: m.group(1)!, tool: m.group(2)!);
}

String _humanize(String s) => s
    .replaceAll(RegExp(r'[_\-]+'), ' ')
    .replaceAllMapped(RegExp(r'([a-z0-9])([A-Z])'), (m) => '${m[1]} ${m[2]}')
    .replaceAll(RegExp(r'\s+'), ' ')
    .trim();

Map<String, dynamic>? _argsMap(Object? args) {
  final v = args is String ? (tryJson(args) ?? args) : args;
  return v is Map ? Map<String, dynamic>.from(v) : null;
}

/// The object of the verb: the first argument that says what the call touches
/// (mobile.py objArg).
String objArg(Object? args) {
  final a = _argsMap(args);
  if (a == null) return _short(args, 64);
  String? w;
  for (final k in ['path', 'pattern', 'query', 'glob', 'url', 'file']) {
    final v = a[k];
    if (v is String && v.trim().isNotEmpty) {
      w = v;
      break;
    }
  }
  if (w == null && a['message'] is String) {
    w = '"${('${a['message']}').split('\n').first}"';
  }
  if (w == null && a['command'] is String) {
    w = ('${a['command']}').split(RegExp(r'\s+')).take(3).join(' ');
  }
  if (w == null && a['tasks'] is List) {
    w = '${(a['tasks'] as List).length} task(s)';
  }
  if (w == null && a['tasks'] != null) {
    w = 'tasks';
  }
  if (w == null) {
    for (final e in a.entries) {
      if (e.value is String && (e.value as String).trim().isNotEmpty) {
        w = e.value as String;
        break;
      }
    }
  }
  return _short(w ?? '', 64);
}

/// A plan update reads 'plan 2/4 → step' (mobile.py todoLine).
String todoLine(Object? args) {
  var items = _argsMap(args)?['items'];
  if (items is String) items = tryJson(items);
  if (items is! List || items.isEmpty) return 'updated the plan';
  final list = <({String c, String s})>[];
  for (final it in items) {
    Map<String, dynamic>? m;
    if (it is String) {
      m = {'content': it};
    } else if (it is Map) {
      m = Map<String, dynamic>.from(it);
    }
    if (m == null) continue;
    final s = '${m['status'] ?? ''}'
        .toLowerCase()
        .replaceAll(RegExp(r'[\s-]'), '_');
    final st = RegExp(r'^(done|completed|complete|finished)$').hasMatch(s)
        ? 'done'
        : RegExp(r'^(doing|in_progress|active|wip)$').hasMatch(s)
            ? 'doing'
            : 'pending';
    list.add((c: _short(m['content'], 70), s: st));
  }
  if (list.isEmpty) return 'updated the plan';
  var at = -1;
  for (var i = 0; i < list.length; i++) {
    if (list[i].s == 'doing') at = i;
  }
  if (at < 0) {
    for (var i = 0; i < list.length; i++) {
      if (list[i].s == 'pending') {
        at = i;
        break;
      }
    }
  }
  if (at < 0) return 'plan ${list.length}/${list.length} ✔ all done';
  return 'plan ${at + 1}/${list.length} → ${list[at].c}';
}

/// The head line of a tool row: emoji + verb (past tense when done), MCP
/// badge, todo 'plan 2/4 → step' (mobile.py friendlyHead).
Widget friendlyHead(BuildContext context, String name, Object? args, bool open,
    {int? maxLines = 1}) {
  final theme = Theme.of(context);
  final over = maxLines == null ? null : TextOverflow.ellipsis;
  final style = theme.textTheme.bodySmall;
  if (name == 'todo') {
    return Text('🗒️ ${todoLine(args)}',
        maxLines: maxLines, overflow: over, style: style);
  }
  final mc = mcpOf(name);
  final f = mc != null
      ? ['🔌', _humanize(mc.tool)]
      : (_friendly[name] ?? ['⚙', _humanize(name)]);
  final verb = (open && _friendlyNow[name] != null) ? _friendlyNow[name]! : f[1];
  final what = objArg(args);
  return Text.rich(TextSpan(children: [
    TextSpan(text: '${f[0]} '),
    if (mc != null) ...[
      WidgetSpan(
        alignment: PlaceholderAlignment.middle,
        child: Container(
          margin: const EdgeInsets.only(right: 4),
          padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
          decoration: BoxDecoration(
              color: theme.colorScheme.tertiaryContainer,
              borderRadius: BorderRadius.circular(Gg.rSm)),
          child: Text(mc.server,
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.onTertiaryContainer)),
        ),
      ),
      const TextSpan(text: ' '),
    ],
    TextSpan(
        text: verb,
        style: style?.copyWith(fontWeight: FontWeight.w600)),
    if (what.isNotEmpty)
      TextSpan(
          text: ' $what',
          style: style?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
  ]), maxLines: maxLines, overflow: over, style: style);
}

/// Full arguments for reading: a string argument (a file body, a command) is
/// shown as the text it is, not as one JSON line of \n escapes
/// (mobile.py argsText).
String argsText(Object? args) {
  final v = args is String ? (tryJson(args) ?? args) : args;
  if (v is! Map) {
    if (v == null) return '';
    if (v is String) return v;
    try {
      return jsonEncode(v);
    } on JsonUnsupportedObjectError {
      return '$v';
    }
  }
  final out = <String>[];
  v.forEach((k, val) {
    if (val is String) {
      out.add(val.contains('\n')
          ? '$k:\n${val.replaceAll(RegExp(r'\n$'), '')}\n'
          : '$k: $val');
    } else {
      String s;
      try {
        s = jsonEncode(val);
      } on JsonUnsupportedObjectError {
        s = '$val';
      }
      out.add('$k: $s');
    }
  });
  return out.join('\n');
}

/// One tool call row (D9-D13): friendly head, running timer, last-line tail,
/// args, result, live output, 'full text' and 'background' buttons, and the
/// read_image picture under it (mobile.py:850-990).
class ToolCard extends StatefulWidget {
  const ToolCard({
    super.key,
    required this.item,
    required this.ctl,
    this.gears = false,
    this.inWorker = false,
  });
  final ToolItem item;
  final ChatController ctl;

  /// Show the raw tool name and arguments under the friendly head.
  final bool gears;

  /// A worker's call: the PC offers no background or full text for it.
  final bool inWorker;

  @override
  State<ToolCard> createState() => _ToolCardState();
}

class _ToolCardState extends State<ToolCard> {
  Timer? _tick;

  /// Kept on the item, so the card stays open when it scrolls away.
  bool get _expanded => widget.item.expanded;

  @override
  void initState() {
    super.initState();
    if (widget.item.running) _startTick();
  }

  void _startTick() {
    _tick ??= Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void didUpdateWidget(ToolCard old) {
    super.didUpdateWidget(old);
    // Items are patched in place, so `old` holds the same item.
    if (widget.item.running) {
      _startTick();
    } else {
      _tick?.cancel();
      _tick = null;
    }
  }

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final t = widget.item;
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final small = theme.textTheme.bodySmall?.copyWith(color: cs.onSurfaceVariant);
    final gg = GgColors.of(context);
    final failed = !t.running && t.ok == false;
    final state = t.running
        ? gg.run
        : (failed ? gg.fail : (t.ok == true ? gg.ok : gg.idle));
    final Widget icon = t.running
        ? SizedBox(
            width: 14,
            height: 14,
            child: CircularProgressIndicator(strokeWidth: 2, color: state))
        : Icon(
            t.ok == true
                ? Icons.check
                : (failed
                    ? Icons.error_outline
                    : Icons.radio_button_unchecked),
            size: 16,
            color: state,
          );
    // D10: running timer and last-line tail. startedAt is epoch seconds.
    final timer = t.running && t.startedAt != null && t.startedAt! > 0
        ? fmtMs(DateTime.now().millisecondsSinceEpoch - t.startedAt! * 1000)
        : '';
    final tailText = t.running ? (t.tail ?? '') : '';
    final tailLines =
        tailText.split('\n').where((l) => l.trim().isNotEmpty).toList();
    final tail = tailLines.isEmpty ? '' : tailLines.last;
    // One line per call; only a failure or Gears shows what came back.
    final preview = failed || widget.gears
        ? t.result
            .trim()
            .split('\n')
            .where((l) => l.trim().isNotEmpty)
            .take(2)
            .join('\n')
        : '';
    final args = _expanded ? prettyArgs(t.args) : '';
    final result = t.running ? t.output : (t.full ?? t.result);
    final ctl = widget.ctl;
    final showBg = !widget.inWorker &&
        t.running &&
        t.id != null &&
        (t.name == 'run_command' || t.name == 'task');
    final canBg = t.bgState == null || t.bgState == 'idle';
    return _RailRow(
      color: state,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _RailHead(
            onTap: () => HoldPosition.run(
                context, () => setState(() => t.expanded = !t.expanded)),
            children: [
              // same width running or done, so the text does not jump
              SizedBox(width: 16, child: Center(child: icon)),
              const SizedBox(width: Gg.s2),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    friendlyHead(
                        context, t.name, t.args, t.running || t.ok == false,
                        maxLines: _expanded ? null : 1),
                    if (widget.gears)
                      Text('${t.name} ${t.argsSummary}'.trim(),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: small),
                  ],
                ),
              ),
              if (showBg)
                TextButton(
                  onPressed:
                      canBg ? () => unawaited(ctl.backgroundTool(t)) : null,
                  style: TextButton.styleFrom(
                      padding: const EdgeInsets.symmetric(horizontal: 6),
                      textStyle: theme.textTheme.labelSmall,
                      tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                      minimumSize: const Size.square(Gg.hitDense)),
                  child: Text(t.bgState == 'done'
                      ? '⤴ backgrounded'
                      : (t.bgState == 'sending' ? '…' : '⤴ background')),
                ),
              if (timer.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(left: Gg.s1),
                  child: Text(timer, style: small),
                ),
              Icon(_expanded ? Icons.expand_less : Icons.expand_more,
                  size: 18, color: gg.idle),
            ],
          ),
          if (!_expanded && tail.isNotEmpty)
            Padding(
              padding: const EdgeInsets.fromLTRB(32, 0, 10, 4),
              child: Text(tail,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: _mono.copyWith(color: cs.onSurfaceVariant)),
            ),
          if (!_expanded && preview.isNotEmpty)
            Padding(
              padding: const EdgeInsets.fromLTRB(32, 0, 10, 8),
              child: Text(preview,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: _mono.copyWith(
                      color: failed ? gg.fail : cs.onSurfaceVariant)),
            ),
          if (_expanded)
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 0, 10, 10),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  _label('tool', small),
                  SelectableText(t.name, style: small),
                  if (args.isNotEmpty && t.fullArgs == null) ...[
                    _label('arguments', small),
                    MonoBox(args),
                  ],
                  if (result.isNotEmpty) ...[
                    _label(
                        t.running
                            ? 'live output'
                            : 'result · ${fmtN(t.fullLen ?? t.len)} chars',
                        small),
                    MonoBox(result),
                  ],
                  if (!widget.inWorker &&
                      t.id != null &&
                      (t.full == null || t.fullDone == false))
                    Align(
                      alignment: Alignment.centerLeft,
                      child: TextButton(
                        onPressed: t.loadingFull
                            ? null
                            : () => unawaited(ctl.loadToolResult(t)),
                        child: Text(t.loadingFull
                            ? 'loading…'
                            : '⤢ full text (${fmtN(t.len)} chars)'),
                      ),
                    ),
                  // D11: full args + full result from GET /api/toolcall
                  if (t.fullArgs != null) ...[
                    _label('full arguments', small),
                    MonoBox(argsText(t.fullArgs)),
                  ],
                  if (t.fullDone == false)
                    Text('still running', style: small),
                ],
              ),
            ),
          // D13: the read_image picture under its row (mobile.py:881-916)
          if (t.shots.isNotEmpty)
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 0, 10, 8),
              child: Wrap(
                spacing: 6,
                runSpacing: 6,
                children: [
                  for (final s in t.shots) ImageView(api: ctl.api, image: s),
                ],
              ),
            ),
        ],
      ),
    );
  }
}

/// D14: a native tool call whose arguments are still streaming
/// (mobile.py:1629-1652): 'writing edit_file… N chars' + last 4 lines.
class DraftRow extends StatelessWidget {
  const DraftRow({super.key, required this.item});
  final DraftItem item;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final tail = (item.args is String ? item.args as String : '')
        .replaceAll(r'\n', '\n')
        .replaceAll(r'\t', '  ')
        .replaceAll(r'\"', '"')
        .split('\n')
        .toList();
    final last4 = tail.length <= 4 ? tail : tail.sublist(tail.length - 4);
    final gg = GgColors.of(context);
    return _RailRow(
      color: gg.run,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(Gg.s2, 6, Gg.s2, 6),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Text('✍'),
                const SizedBox(width: Gg.s2),
                Expanded(
                  child: Text(
                      'writing ${item.name.isEmpty ? 'a tool call' : item.name}'
                      '… ${fmtN(item.chars)} chars',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: theme.textTheme.bodySmall),
                ),
              ],
            ),
            if (last4.any((l) => l.trim().isNotEmpty)) ...[
              const SizedBox(height: Gg.s1),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(8),
                decoration: _boxDecoration(gg),
                child: Text(last4.join('\n'),
                    style: _mono.copyWith(color: cs.onSurfaceVariant)),
              ),
            ],
          ],
        ),
      ),
    );
  }
}

/// D15: diff card with ± counts and coloured +/−/@@ lines
/// (mobile.py:1100-1117).
class DiffCard extends StatefulWidget {
  const DiffCard({super.key, required this.item});
  final DiffItem item;

  @override
  State<DiffCard> createState() => _DiffCardState();
}

class _DiffCardState extends State<DiffCard> {
  @override
  Widget build(BuildContext context) {
    final item = widget.item;
    final open = _userOpen[item] ?? false;
    final gg = GgColors.of(context);
    final small = Theme.of(context).textTheme.bodySmall;
    return _RailRow(
      color: gg.ok,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _RailHead(
            onTap: () => HoldPosition.run(
                context, () => setState(() => _userOpen[item] = !open)),
            children: [
              SizedBox(
                  width: 16,
                  child: Text('±', textAlign: TextAlign.center, style: small)),
              const SizedBox(width: Gg.s2),
              Expanded(
                child: Text('✏️ edited ${_short(item.path, 64)}',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: small),
              ),
              const SizedBox(width: Gg.s2),
              Text('+${item.adds}', style: small?.copyWith(color: gg.ok)),
              const SizedBox(width: Gg.s1),
              Text('−${item.dels}', style: small?.copyWith(color: gg.fail)),
              Icon(open ? Icons.expand_less : Icons.expand_more,
                  size: 18, color: gg.idle),
            ],
          ),
          if (open)
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 0, 10, 10),
              child: DiffText(item.lines, maxHeight: 360),
            ),
        ],
      ),
    );
  }
}

/// A unified diff with coloured +/−/@@ lines.
class DiffText extends StatelessWidget {
  const DiffText(this.lines, {super.key, this.maxHeight = 280});
  final String lines;
  final double maxHeight;

  static Color _color(String l, ColorScheme cs, GgColors gg) {
    if (l.startsWith('@@')) return cs.tertiary;
    if (l.startsWith('+') && !l.startsWith('+++')) return gg.ok;
    if (l.startsWith('-') && !l.startsWith('---')) return gg.fail;
    return cs.onSurface;
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final gg = GgColors.of(context);
    return Container(
      constraints: BoxConstraints(maxHeight: maxHeight),
      width: double.infinity,
      decoration: _boxDecoration(gg),
      child: SingleChildScrollView(
        padding: const EdgeInsets.all(8),
        child: SelectableText.rich(TextSpan(children: [
          for (final l in lines.split('\n'))
            TextSpan(
                text: '$l\n', style: _mono.copyWith(color: _color(l, cs, gg))),
        ])),
      ),
    );
  }
}

/// A notice, an error, or a picture that belongs to no tool row.
class NoteRow extends StatelessWidget {
  const NoteRow({super.key, required this.item, required this.api});
  final NoteItem item;
  final ChatApi api;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final small = theme.textTheme.bodySmall
        ?.copyWith(color: theme.colorScheme.onSurfaceVariant);
    final body = item.body;
    return switch (item.kind) {
      NoteKind.error => ErrorRow(text: item.text),
      NoteKind.info => Padding(
          padding: const EdgeInsets.symmetric(vertical: 4, horizontal: 12),
          child: Text(item.text, textAlign: TextAlign.center, style: small),
        ),
      NoteKind.media => Padding(
          padding: const EdgeInsets.symmetric(vertical: 4),
          child: Align(
            alignment: Alignment.centerLeft,
            child: ImageView(
              api: api,
              size: 160,
              image: body.startsWith('data:')
                  ? ChatImage(name: item.text, dataUrl: body)
                  : ChatImage(name: item.text, url: body),
            ),
          ),
        ),
      NoteKind.diff => Padding(
          padding: const EdgeInsets.symmetric(vertical: 4),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [Text(item.text, style: small), DiffText(body)],
          ),
        ),
    };
  }
}

/// The model call in flight: how much of the prompt was read (D5), then live
/// speed (D4, mobile.py:1685-1713). The parent rebuilds it every second.
class LiveRow extends StatelessWidget {
  const LiveRow({super.key, required this.ctl, this.gears = false});
  final ChatController ctl;

  /// Pills instead of one muted line.
  final bool gears;

  @override
  Widget build(BuildContext context) {
    final call = ctl.liveCall;
    final ttft = call?.ttftMs;
    if (call == null || ttft == null) {
      return PromptProgressRow(progress: ctl.pp, t0Ms: call?.t0Ms);
    }
    final now = DateTime.now().millisecondsSinceEpoch;
    if (!gears) {
      return Padding(
        padding: const EdgeInsets.all(Gg.s1),
        child: _StatsLine([
          '${call.tps(now)?.toStringAsFixed(1) ?? '…'} t/s',
          '${fmtN(call.tokens)} tokens',
          fmtMs(now - call.t0Ms),
          'first token ${fmtMs(ttft)}',
        ]),
      );
    }
    return Wrap(
      children: [
        _Pill('t/s', strong: call.tps(now)?.toStringAsFixed(1) ?? '…'),
        _Pill('tokens', strong: fmtN(call.tokens)),
        _Pill(fmtMs(now - call.t0Ms)),
        _Pill('first token ${fmtMs(ttft)}'),
      ],
    );
  }
}

/// D6: one line when a whole run ends (mobile.py:1973-1986): calls, tools,
/// tokens in/out, average speed, time.
class RunSummaryRow extends StatelessWidget {
  const RunSummaryRow({super.key, required this.item, this.gears = false});
  final RunSummaryItem item;

  /// Pills instead of one muted line.
  final bool gears;

  @override
  Widget build(BuildContext context) {
    if (!gears) {
      return Padding(
        padding:
            const EdgeInsets.symmetric(horizontal: Gg.s1, vertical: Gg.s2),
        child: _StatsLine([
          if (item.secs > 0) fmtMs(item.secs * 1000),
          '${item.calls} model call${item.calls == 1 ? '' : 's'}',
          if (item.tools > 0) '${item.tools} tool${item.tools == 1 ? '' : 's'}',
          if (item.tps > 0) '${item.tps.toStringAsFixed(1)} t/s avg',
          if (item.outTokens > 0) '${fmtN(item.outTokens)} out',
          if (item.inTokens > 0) '${fmtN(item.inTokens)} in',
        ]),
      );
    }
    final pills = <Widget>[
      if (item.tps > 0) _Pill('t/s avg', strong: item.tps.toStringAsFixed(1)),
      _Pill('model calls', strong: '${item.calls}'),
      if (item.tools > 0) _Pill('tools', strong: '${item.tools}'),
      if (item.outTokens > 0) _Pill('tok out', strong: fmtN(item.outTokens)),
      if (item.inTokens > 0) _Pill('tok in', strong: fmtN(item.inTokens)),
      if (item.secs > 0) _Pill(fmtMs(item.secs * 1000)),
    ];
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Wrap(children: pills),
    );
  }
}

/// D5: 'Processing prompt N% · got/todo tok · ETA' with a progress bar
/// (mobile.py:1623-1628, 1686-1700). Servers that report no progress get the
/// elapsed time only.
class PromptProgressRow extends StatelessWidget {
  const PromptProgressRow({super.key, this.progress, this.t0Ms});
  final PromptProgress? progress;
  final int? t0Ms;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final small = theme.textTheme.bodySmall?.copyWith(color: cs.onSurfaceVariant);
    var txt = 'processing prompt';
    final p = progress;
    final known = p != null && p.total > 0;
    if (known) {
      txt += ' ${(p.fraction * 100).round()}% · '
          '${fmtN(p.got)} / ${fmtN(p.todo)} tok';
      if (p.cache > 0) txt += ' (+${fmtN(p.cache)} cached)';
      final eta = p.etaMs;
      if (eta != null) txt += ' · ~${fmtMs(eta)} left';
    }
    if (t0Ms != null) {
      txt += ' · ${fmtMs(DateTime.now().millisecondsSinceEpoch - t0Ms!)}';
    }
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 6, horizontal: 4),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              const SizedBox(
                  width: 14,
                  height: 14,
                  child: CircularProgressIndicator(strokeWidth: 2)),
              const SizedBox(width: 8),
              Expanded(child: Text(txt, style: small)),
            ],
          ),
          if (known)
            Padding(
              padding: const EdgeInsets.only(top: 4),
              child: LinearProgressIndicator(value: p.fraction, minHeight: 3),
            ),
        ],
      ),
    );
  }
}

