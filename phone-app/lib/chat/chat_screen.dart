import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../net/api_client.dart' show InsecurePcException;
import '../net/pc_store.dart';
import 'chat_api.dart';
import 'chat_controller.dart';
import 'chat_models.dart';
import 'chat_panels.dart';
import 'chat_widgets.dart' show LiveRow, buildChatItem, fmtMs;
import 'composer.dart';
import 'jobs_panel.dart';
import 'model_picker.dart';
import 'row_guard.dart';
import 'think_picker.dart';
import 'workers_panel.dart';

final ThemeData _kChatTheme =
    ThemeData(colorSchemeSeed: Colors.indigo, brightness: Brightness.dark);

/// A7 (mobile.py:833-849): gears ON shows raw tool names and arguments inline.
/// Persisted in shared_preferences under `godgpt.gears`.
class GearsPrefs {
  static const key = 'godgpt.gears';

  static Future<bool> load() async {
    try {
      return (await SharedPreferences.getInstance()).getBool(key) ?? false;
    } catch (e) {
      debugPrint('ChatScreen: reading the gears pref failed: $e');
      return false;
    }
  }

  static Future<void> save(bool on) async {
    try {
      await (await SharedPreferences.getInstance()).setBool(key, on);
    } catch (e) {
      debugPrint('ChatScreen: saving the gears pref failed: $e');
    }
  }
}

/// The last part of a Windows or Unix path.
String _baseName(String path) =>
    path.split(RegExp(r'[\\/]')).where((s) => s.isNotEmpty).lastOrNull ?? path;

/// Marks the row of the model call in flight.
final Object _liveRow = Object();

/// The transcript in display order: messages, each worker's card under the
/// `task` call that started it, the live row, then open and closed prompts.
List<Object> transcriptRows(ChatController ctl) {
  final items = ctl.items;
  final under = <int, List<WorkerState>>{};
  // Failed workers (error/timeout/stopped/limit) stay only in the top
  // WorkerStrip; a 'done' card is the report worth keeping in the transcript.
  for (final w in ctl.workersOrdered.where(
      (w) => workerLive(w) || w.status == 'done')) {
    var at = items.length - 1; // no task call on screen: at the end
    var found = false;
    for (var i = items.length - 1; i >= 0; i--) {
      final it = items[i];
      if (it is! ToolItem || it.name != 'task') continue;
      if (!found) at = i;
      found = true;
      final started = it.startedAt;
      if (started != null && w.t0 > 0 && started * 1000 <= w.t0 + 2000) {
        at = i;
        break;
      }
    }
    if (!found && w.spawnKey != 0) {
      // Nothing spawned this worker on screen (the self-review reflector, a
      // delegation that scrolled out of the shown history): it belongs where
      // the transcript ended when it appeared. Falling back to the last row
      // instead dragged the card to the bottom while a new message streamed.
      for (var i = items.length - 1; i >= 0; i--) {
        if (items[i].key == w.spawnKey) {
          at = i;
          break;
        }
      }
    }
    (under[at] ??= []).add(w);
  }
  return [
    ...?under[-1],
    for (var i = 0; i < items.length; i++) ...[items[i], ...?under[i]],
    if (ctl.busy && (ctl.pp != null || ctl.liveCall != null)) _liveRow,
    ...ctl.approvals.values,
    ...ctl.asks.values,
  ];
}

/// Native chat with a paired PC: the same endpoints as the PC's /m page
/// (history + SSE /api/events, run, stop, ask, approve, chats), rendered
/// with Flutter widgets instead of a WebView.
class ChatScreen extends StatefulWidget {
  const ChatScreen({super.key, required this.pc, this.createController});
  final PairedPc pc;

  /// Tests pass a controller wired to a fake PC. The screen disposes it.
  final ChatController Function()? createController;

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> with WidgetsBindingObserver {
  final GlobalKey<ScaffoldState> _scaffoldKey = GlobalKey<ScaffoldState>();
  final ScrollController _scroll = ScrollController();
  final TextEditingController _composer = TextEditingController();
  final Set<WorkerState> _openWorkers = Set.identity();
  ChatController? _ctl;
  String _fatal = '';
  bool _gears = false;
  bool _showJump = false;
  Timer? _tick;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _scroll.addListener(_onScroll);
    unawaited(GearsPrefs.load().then((on) {
      if (mounted) setState(() => _gears = on);
    }));
    try {
      final ctl = widget.createController?.call() ??
          ChatController(api: ChatApi.forPc(widget.pc));
      ctl.addListener(_syncTick);
      _ctl = ctl;
      unawaited(ctl.start());
    } on InsecurePcException catch (e) {
      _fatal = e.message;
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _tick?.cancel();
    _scroll.dispose();
    _composer.dispose();
    final ctl = _ctl;
    _ctl = null;
    if (ctl != null) {
      ctl.removeListener(_syncTick);
      ctl.dispose();
    }
    super.dispose();
  }

  // E3 (mobile.py:3566-3570): a suspended app loses its streams; the
  // controller resyncs on resume.
  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.paused) {
      _ctl?.onAppPaused();
    } else if (state == AppLifecycleState.resumed) {
      _ctl?.onAppResumed();
    }
  }

  /// The run timer and the live row tick once a second during a run.
  void _syncTick() {
    final running = _ctl?.busy ?? false;
    if (running && _tick == null) {
      _tick = Timer.periodic(const Duration(seconds: 1), (_) {
        if (mounted) setState(() {});
      });
    } else if (!running && _tick != null) {
      _tick!.cancel();
      _tick = null;
    }
  }

  void _onScroll() {
    // Reversed list: offset 0 is the bottom (the newest row).
    final show = _scroll.hasClients && _scroll.offset > 120;
    if (show != _showJump) setState(() => _showJump = show);
  }

  void _jumpToBottom() {
    if (!_scroll.hasClients) return;
    unawaited(_scroll.animateTo(0,
        duration: const Duration(milliseconds: 250), curve: Curves.easeOut));
  }

  /// Opens a worker's card and scrolls to it. Rows off screen are not built,
  /// so an unseen card is searched for one screen at a time from the bottom.
  Future<void> _jumpToWorker(WorkerState w) async {
    setState(() => _openWorkers.add(w));
    final key = GlobalObjectKey(w);
    var at = -1.0; // where the search is; -1 = not started
    while (true) {
      await WidgetsBinding.instance.endOfFrame;
      if (!mounted || !_scroll.hasClients) return;
      final card = key.currentContext;
      if (card != null && card.mounted) {
        // alignment 1 is the top edge in a reversed list
        await Scrollable.ensureVisible(card,
            alignment: 1,
            duration: const Duration(milliseconds: 250),
            curve: Curves.easeOut);
        return;
      }
      final pos = _scroll.position;
      if (at >= pos.maxScrollExtent) return;
      at = at < 0
          ? 0
          : math.min(at + pos.viewportDimension, pos.maxScrollExtent);
      _scroll.jumpTo(at);
    }
  }

  void _toggleGears() {
    setState(() => _gears = !_gears);
    unawaited(GearsPrefs.save(_gears));
  }

  Future<void> _signOut() async {
    await PcStore.instance.markUnpaired(widget.pc.id);
    if (!mounted) return;
    Navigator.of(context).popUntil((r) => r.isFirst);
  }

  void _back() => Navigator.of(context).maybePop();

  @override
  Widget build(BuildContext context) {
    final ctl = _ctl;
    return Theme(
      data: _kChatTheme,
      child: ctl == null
          ? Scaffold(
              appBar: AppBar(title: Text(widget.pc.name)),
              body: FatalView(message: _fatal, onBack: _back),
            )
          : RowErrorHost(
              child: ListenableBuilder(
                listenable: ctl,
                builder: (context, _) => _scaffold(context, ctl),
              ),
            ),
    );
  }

  Widget _scaffold(BuildContext context, ChatController ctl) {
    final unauthorized = ctl.conn == ConnState.unauthorized;
    return Scaffold(
      key: _scaffoldKey,
      appBar: AppBar(
        titleSpacing: 0,
        title: _title(context, ctl, unauthorized),
        actions: [
          IconButton(
            tooltip: _gears
                ? 'Raw tool names and arguments: shown'
                : 'Raw tool names and arguments: hidden',
            icon: Icon(_gears ? Icons.settings : Icons.settings_outlined),
            onPressed: _toggleGears,
          ),
          IconButton(
            tooltip: 'New chat',
            icon: const Icon(Icons.add_comment_outlined),
            onPressed: unauthorized ? null : () => unawaited(ctl.newChat()),
          ),
          IconButton(
            tooltip: 'Chats',
            icon: const Icon(Icons.forum_outlined),
            onPressed: () => _scaffoldKey.currentState?.openEndDrawer(),
          ),
        ],
      ),
      endDrawer: ChatDrawer(
        ctl: ctl,
        onSelect: (id) => unawaited(ctl.switchChat(id)),
        onNew: () => unawaited(ctl.newChat()),
        onRefresh: () => unawaited(ctl.refreshChats()),
        onSignOut: _signOut,
      ),
      onEndDrawerChanged: (open) {
        if (open) unawaited(ctl.refreshChats());
      },
      body: SafeArea(
        top: false,
        child: LayoutBuilder(
          // The panels and the composer size themselves by the screen height:
          // give them what is left above the keyboard.
          builder: (context, box) => MediaQuery(
            data: MediaQuery.of(context).copyWith(size: box.biggest),
            child: _body(context, ctl, unauthorized),
          ),
        ),
      ),
    );
  }

  Widget _title(BuildContext context, ChatController ctl, bool unauthorized) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    // A1 (mobile.py:1802-1804): the folder name is the title.
    final root = ctl.root;
    final folder = root.isEmpty ? widget.pc.name : _baseName(root);
    // A2 (mobile.py:1805-1808): tappable model pill with the override marker.
    final served = ctl.servedBy.isNotEmpty ? ctl.servedBy : ctl.model;
    final override = ctl.modelOverride;
    final pillColor = override ? cs.tertiary : cs.onSurfaceVariant;
    // A3 (mobile.py:1762-1770, 1809): plan mode, safety, live phase, timer.
    final started = ctl.runStartedAt;
    final sub = [
      if (ctl.planMode) 'plan mode',
      if (ctl.safety.isNotEmpty) 'safety ${ctl.safety}',
      if (ctl.busy && ctl.status.isNotEmpty) ctl.status,
      if (ctl.busy && started != null)
        fmtMs(DateTime.now().difference(started).inMilliseconds),
    ].join(' · ');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: [
        Tooltip(
          message: root.isEmpty ? widget.pc.name : root,
          child: Text(folder, maxLines: 1, overflow: TextOverflow.ellipsis),
        ),
        Row(
          children: [
            Flexible(
              child: Tooltip(
                message: '${served.isEmpty ? 'model' : served}'
                    '${override ? ' · this chat' : ''}'
                    '${ctl.profile.isEmpty ? '' : ' (${ctl.profile})'}',
                child: InkWell(
                  onTap: unauthorized
                      ? null
                      : () => unawaited(ChatModelPicker.open(context, ctl)),
                  borderRadius: BorderRadius.circular(10),
                  child: Container(
                    padding:
                        const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                    decoration: BoxDecoration(
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                          color: override ? cs.tertiary : cs.outlineVariant),
                    ),
                    child: Text(
                      '${override ? '⚙ ' : ''}'
                      '${served.isEmpty ? 'model' : served.split('/').last}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: theme.textTheme.bodySmall
                          ?.copyWith(color: pillColor),
                    ),
                  ),
                ),
              ),
            ),
            // Per-chat thinking level; hidden on an older PC.
            if (ctl.thinkSupported && ctl.thinkLevel.isNotEmpty) ...[
              const SizedBox(width: 4),
              ThinkChip(ctl: ctl, enabled: !unauthorized),
            ],
            if (sub.isNotEmpty) ...[
              const SizedBox(width: 6),
              Flexible(
                child: Text(sub,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: theme.textTheme.bodySmall),
              ),
            ],
          ],
        ),
      ],
    );
  }

  Widget _body(BuildContext context, ChatController ctl, bool unauthorized) {
    final cs = Theme.of(context).colorScheme;
    // A4 (mobile.py:1771-1781): context bar, amber >60%, red >85%.
    final ctx = ctl.numCtx > 0 ? (ctl.ctx / ctl.numCtx).clamp(0.0, 1.0) : 0.0;
    return Column(
      children: [
        ConnectionBanner(
          state: ctl.conn,
          message: ctl.lastError,
          onRetry: () => unawaited(ctl.reconnectNow()),
          onBack: _back,
        ),
        // A6 (mobile.py:1592-1609).
        OtherBusyBanner(
          chats: ctl.otherBusyChats,
          onOpen: () => _scaffoldKey.currentState?.openEndDrawer(),
          onSwitch: (id) => unawaited(ctl.switchChat(id)),
        ),
        if (ctx > 0)
          Tooltip(
            message: 'context ${(ctx * 100).round()}% full',
            child: LinearProgressIndicator(
              value: ctx,
              minHeight: 3,
              color: ctx > 0.85
                  ? cs.error
                  : (ctx > 0.6 ? Colors.amber : cs.primary),
              backgroundColor: cs.surfaceContainerHighest,
            ),
          ),
        // Plan strip sits above the worker strip (plan is the headline).
        if (ctl.todos.isNotEmpty) TodoPanel(todos: ctl.todos),
        // Always mounted: a finished batch keeps its recap without workers.
        WorkerStrip(ctl: ctl, onJump: (w) => unawaited(_jumpToWorker(w))),
        Expanded(
          child: Stack(
            children: [
              Positioned.fill(child: _messages(ctl)),
              if (_showJump)
                Positioned(
                  right: 12,
                  bottom: 12,
                  child: FloatingActionButton.small(
                    tooltip: 'Jump to the latest',
                    onPressed: _jumpToBottom,
                    child: const Icon(Icons.arrow_downward),
                  ),
                ),
            ],
          ),
        ),
        JobsPanel(ctl: ctl),
        if (ctl.busy || ctl.status.isNotEmpty)
          BusyBar(
            busy: ctl.busy,
            status: ctl.status,
            onStop: () => unawaited(ctl.stop()),
          ),
        Composer(ctl: ctl, controller: _composer, enabled: !unauthorized),
      ],
    );
  }

  Widget _messages(ChatController ctl) {
    final rows = transcriptRows(ctl);
    if (rows.isEmpty) {
      // A1 (mobile.py:599-605): the hello row names the folder.
      final where = ctl.root.isEmpty ? 'this folder' : _baseName(ctl.root);
      return Center(
        child: Text(
          ctl.historyLoaded
              ? 'Hello, working in $where.\nType a message to get started.'
              : 'Loading chat…',
          textAlign: TextAlign.center,
        ),
      );
    }
    final last = rows.length - 1;
    final indexOf = Map<Object, int>.identity();
    for (var i = 0; i <= last; i++) {
      indexOf[rows[i]] = last - i;
    }
    // reverse: the newest row sits at the bottom and stays in view.
    return ListView.builder(
      controller: _scroll,
      reverse: true,
      padding: const EdgeInsets.all(8),
      itemCount: rows.length,
      // New rows shift every index: find rows by key, so they keep their state.
      findChildIndexCallback: (key) =>
          key is ObjectKey ? indexOf[key.value] : null,
      itemBuilder: (context, i) {
        final row = rows[last - i];
        return KeyedSubtree(key: ObjectKey(row), child: _row(ctl, row));
      },
    );
  }

  Widget _row(ChatController ctl, Object row) => switch (row) {
        ChatItem it => RowGuard(
            what: 'a message',
            // A half-streamed row may fail and still be fine once complete.
            resetToken: switch (it) {
              AssistantItem a => a.streaming,
              ToolItem t => t.running,
              _ => null,
            },
            builder: (_) => buildChatItem(it, ctl: ctl, gears: _gears),
          ),
        WorkerState w => RowGuard(
            key: GlobalObjectKey(w),
            what: 'a worker',
            resetToken: workerLive(w),
            builder: (_) => WorkerCard(
              w: w,
              ctl: ctl,
              gears: _gears,
              open: _openWorkers.contains(w),
              onToggle: () => setState(() {
                if (!_openWorkers.remove(w)) _openWorkers.add(w);
              }),
            ),
          ),
        PendingApproval a => RowGuard(
            what: 'an approval',
            builder: (_) => ApprovalCard(
              approval: a,
              onDecide: (d) => unawaited(ctl.approve(a.id, d)),
            ),
          ),
        PendingAsk q => RowGuard(
            what: 'a question',
            builder: (_) => AskCard(
              ask: q,
              onAnswer: (t) => unawaited(ctl.answerAsk(q.id, t)),
            ),
          ),
        _ => LiveRow(ctl: ctl),
      };
}
