import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../net/api_client.dart' show InsecurePcException;
import '../net/pc_store.dart';
import '../theme.dart';
import 'chat_api.dart';
import 'chat_controller.dart';
import 'chat_models.dart';
import 'chat_panels.dart';
import 'chat_widgets.dart' show LiveRow, buildChatItem, fmtMs;
import 'composer.dart';
import 'hold_position.dart';
import 'jobs_panel.dart';
import 'model_picker.dart';
import 'row_guard.dart';
import 'think_picker.dart';
import 'workers_panel.dart';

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
    if (w.homeKey != 0) {
      // A replayed worker: the saved log says which row it ran under.
      final home = w.homeKey == -1
          ? -1
          : items.indexWhere((it) => it.key == w.homeKey);
      if (home >= 0 || w.homeKey == -1) {
        (under[home] ??= []).add(w);
        continue;
      }
    }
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
  ChatController? _ctl;
  String _fatal = '';
  bool _gears = false;
  bool _showJump = false;

  /// Rows the transcript had when the reader left its end.
  int _seenRows = 0;

  /// Where 'Show in chat' was tapped, as a scroll offset. The 'Back' pill
  /// shows once [_backChat] names the chat it belongs to.
  double? _backTo;
  String _backChat = '';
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
    setState(() => _backTo = null);
    unawaited(_scroll.animateTo(0,
        duration: const Duration(milliseconds: 250), curve: Curves.easeOut));
  }

  void _goBack() {
    final to = _backTo;
    if (to == null || !_scroll.hasClients) return;
    setState(() => _backTo = null);
    unawaited(_scroll.animateTo(
        math.min(to, _scroll.position.maxScrollExtent),
        duration: const Duration(milliseconds: 250),
        curve: Curves.easeOut));
  }

  /// The list moved its offsets to hold the reading position.
  void _onShift(double by) {
    final to = _backTo;
    if (to != null && to > 0) _backTo = math.max(0, to + by);
  }

  /// See [HoldPosition.hold].
  void _hold(BuildContext anchor, VoidCallback change) {
    final box = anchor.findRenderObject();
    _RenderHoldList? list;
    if (box is RenderBox) {
      for (var p = box.parent; p != null; p = p.parent) {
        if (p is _RenderHoldList) {
          list = p..hold(box);
          break;
        }
      }
    }
    change();
    final held = list;
    if (held != null) {
      WidgetsBinding.instance.addPostFrameCallback((_) => held.settle());
    }
  }

  void _openWorker(BuildContext context, ChatController ctl, WorkerState w) =>
      unawaited(WorkerSheet.open(
        context,
        worker: w,
        ctl: ctl,
        gears: _gears,
        hasCard: (w) => transcriptRows(ctl).any((r) => identical(r, w)),
        onShow: (w) => unawaited(_showWorker(ctl, w)),
      ));

  /// Scrolls to a worker's card. Rows off screen are not built, so an unseen
  /// card is searched for one screen at a time from the bottom. Without a card
  /// the chat returns to where it was.
  Future<void> _showWorker(ChatController ctl, WorkerState w) async {
    if (!mounted || !_scroll.hasClients) return;
    setState(() {
      _backTo = _scroll.offset;
      _backChat = '';
    });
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
        if (!mounted || !_scroll.hasClients) return;
        final from = _backTo;
        setState(() {
          if (from != null && (from - _scroll.offset).abs() < 8) {
            _backTo = null; // it was on screen already
          }
          _backChat = ctl.session;
        });
        return;
      }
      final pos = _scroll.position;
      if (at >= pos.maxScrollExtent) {
        _scroll.jumpTo(math.min(_backTo ?? 0, pos.maxScrollExtent));
        setState(() => _backTo = null);
        return;
      }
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
    // The app's own ggTheme, light or dark with the system (main.dart).
    return ctl == null
        ? Scaffold(
            appBar: AppBar(title: Text(widget.pc.name)),
            body: FatalView(message: _fatal, onBack: _back),
          )
        : RowErrorHost(
            child: ListenableBuilder(
              listenable: ctl,
              builder: (context, _) => _scaffold(context, ctl),
            ),
          );
  }

  Widget _scaffold(BuildContext context, ChatController ctl) {
    final unauthorized = ctl.conn == ConnState.unauthorized;
    return Scaffold(
      key: _scaffoldKey,
      appBar: AppBar(
        titleSpacing: 0,
        // Folder name plus a row of chips with a 40 dp tap area.
        toolbarHeight: 72,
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
    // A3 (mobile.py:1762-1770, 1809): plan mode, safety. The live phase and
    // the run's timer are in the BusyBar.
    final sub = [
      if (ctl.planMode) 'plan mode',
      if (ctl.safety.isNotEmpty) 'safety ${ctl.safety}',
    ].join(' · ');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: [
        Row(
          crossAxisAlignment: CrossAxisAlignment.baseline,
          textBaseline: TextBaseline.alphabetic,
          children: [
            Flexible(
              child: Tooltip(
                message: root.isEmpty ? widget.pc.name : root,
                child: Text(folder,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: theme.textTheme.titleMedium),
              ),
            ),
            // Up here, so the model chip below gets the rest of its row.
            if (sub.isNotEmpty) ...[
              const SizedBox(width: 8),
              ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 110),
                child: Text(sub,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: theme.textTheme.bodySmall),
              ),
            ],
          ],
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
                  borderRadius: BorderRadius.circular(Gg.rMd),
                  child: ConstrainedBox(
                    constraints: const BoxConstraints(
                        minWidth: Gg.hitDense, minHeight: Gg.hitDense),
                    child: Center(
                      widthFactor: 1,
                      heightFactor: 1,
                      child: Container(
                        padding: const EdgeInsets.symmetric(
                            horizontal: 8, vertical: 2),
                        decoration: BoxDecoration(
                          borderRadius: BorderRadius.circular(Gg.rMd),
                          border: Border.all(
                              color:
                                  override ? cs.tertiary : cs.outlineVariant),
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
              ),
            ),
            // Per-chat thinking level; hidden on an older PC.
            if (ctl.thinkSupported && ctl.thinkLevel.isNotEmpty) ...[
              const SizedBox(width: 4),
              ThinkChip(
                  ctl: ctl, enabled: !unauthorized, hitHeight: Gg.hitDense),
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
    final rows = transcriptRows(ctl);
    final count = rows.where((r) => !identical(r, _liveRow)).length;
    // A reload can bring back fewer rows than were on screen.
    _seenRows = _showJump ? math.min(_seenRows, count) : count;
    final fresh = count - _seenRows;
    final started = ctl.runStartedAt;
    return Column(
      children: [
        ConnectionBanner(
          state: ctl.conn,
          message: ctl.lastError,
          loadStopped: ctl.loadStopped,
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
                  : (ctx > 0.6 ? GgColors.of(context).wait : cs.primary),
              backgroundColor: cs.surfaceContainerHighest,
            ),
          ),
        // Plan strip sits above the worker strip (plan is the headline).
        if (ctl.todos.isNotEmpty) TodoPanel(todos: ctl.todos),
        // Always mounted: a finished batch keeps its recap without workers.
        WorkerStrip(ctl: ctl, onOpen: (w) => _openWorker(context, ctl, w)),
        Expanded(
          child: Stack(
            children: [
              Positioned.fill(
                child: HoldPosition(
                  hold: _hold,
                  // Holding the position moves the offset without a scroll.
                  child: NotificationListener<ScrollMetricsNotification>(
                    onNotification: (n) {
                      if (n.depth == 0 && mounted) _onScroll();
                      return false;
                    },
                    child: _messages(context, ctl, rows),
                  ),
                ),
              ),
              if (_backTo != null && _backChat == ctl.session)
                Positioned(
                  left: Gg.s3,
                  bottom: Gg.s3,
                  child: FilledButton.tonalIcon(
                    onPressed: _goBack,
                    icon: const Icon(Icons.undo, size: 18),
                    label: const Text('Back'),
                  ),
                ),
              if (_showJump)
                Positioned(
                  right: Gg.s3,
                  bottom: Gg.s3,
                  child: fresh > 0
                      ? FloatingActionButton.extended(
                          tooltip: 'Jump to the latest',
                          onPressed: _jumpToBottom,
                          icon: const Icon(Icons.arrow_downward),
                          label: Text('$fresh new'),
                        )
                      : FloatingActionButton.small(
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
            status: [
              ctl.busy && ctl.status.isEmpty ? 'Working…' : ctl.status,
              if (ctl.busy && started != null)
                fmtMs(DateTime.now().difference(started).inMilliseconds),
            ].join(' · '),
            onStop: () => unawaited(ctl.stop()),
          ),
        Composer(ctl: ctl, controller: _composer, enabled: !unauthorized),
      ],
    );
  }

  Widget _messages(
      BuildContext context, ChatController ctl, List<Object> rows) {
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
    return CustomScrollView(
      controller: _scroll,
      reverse: true,
      slivers: [
        SliverPadding(
          padding: const EdgeInsets.all(Gg.s2),
          sliver: _HoldList(
            onShift: _onShift,
            delegate: SliverChildBuilderDelegate(
              (_, i) {
                final row = rows[last - i];
                return KeyedSubtree(
                    key: ObjectKey(row), child: _row(context, ctl, row));
              },
              childCount: rows.length,
              // New rows shift every index: find rows by key, so they keep
              // their state.
              findChildIndexCallback: (key) =>
                  key is ObjectKey ? indexOf[key.value] : null,
            ),
          ),
        ),
      ],
    );
  }

  Widget _row(BuildContext context, ChatController ctl, Object row) =>
      switch (row) {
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
            builder: (_) =>
                WorkerCard(w: w, onOpen: () => _openWorker(context, ctl, w)),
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
        _ => LiveRow(ctl: ctl, gears: _gears),
      };
}

/// The transcript's list. While the reader is scrolled up, rows that change
/// below do not move what is on screen; at the end it follows the newest row.
class _HoldList extends SliverList {
  const _HoldList({required super.delegate, required this.onShift});

  /// Called during layout with every change made to the scroll offset.
  final ValueChanged<double> onShift;

  @override
  _RenderHoldList createRenderObject(BuildContext context) => _RenderHoldList(
      childManager: context as SliverMultiBoxAdaptorElement, onShift: onShift);

  @override
  void updateRenderObject(BuildContext context, _RenderHoldList renderObject) {
    renderObject.onShift = onShift;
  }
}

/// Remembers where the top edge of one box was and, when a layout moves it,
/// reports the difference as a scroll offset correction. The viewport applies
/// that before painting, without ending a drag or a fling.
///
/// The list is reversed: distances grow from the newest row upwards, and a
/// box's top edge is its far end.
class _RenderHoldList extends RenderSliverList {
  _RenderHoldList({required super.childManager, required this.onShift});

  ValueChanged<double> onShift;

  /// Closer to the end than this, the list follows instead of holding.
  static const double _slack = 16;

  RenderBox? _row; // the child being held; null = follow
  RenderBox? _mark; // the box in it whose top edge stays put
  double _rowAt = 0; // _row's layout offset
  double _markAt = 0; // distance of _mark's top edge from the end
  bool _again = false; // the viewport repeats the layout after a correction

  static SliverMultiBoxAdaptorParentData _data(RenderBox child) =>
      child.parentData! as SliverMultiBoxAdaptorParentData;

  bool _listed(RenderBox row) => row.parent == this && !_data(row).keptAlive;

  /// Null when [mark] is no longer inside [row].
  double? _topOf(RenderBox mark, RenderBox row) {
    final at = childScrollOffset(row);
    if (at == null) return null;
    final top = at + paintExtentOf(row);
    if (identical(mark, row)) return top;
    RenderObject? p = mark;
    while (p != null && p != row) {
      p = p.parent;
    }
    if (p == null) return null;
    return top - mark.localToGlobal(Offset.zero, ancestor: row).dy;
  }

  void _set(RenderBox? row, RenderBox? mark) {
    final top = row == null || mark == null ? null : _topOf(mark, row);
    _row = top == null ? null : row;
    _mark = top == null ? null : mark;
    if (top == null) return;
    _rowAt = childScrollOffset(row!)!;
    _markAt = top;
  }

  /// Holds [mark], a box inside one of the rows, through the next layout, even
  /// at the end of the list.
  void hold(RenderBox mark) {
    RenderObject? row = mark;
    while (row != null && row.parent != this) {
      row = row.parent;
    }
    if (row is RenderBox && _listed(row)) _set(row, mark);
  }

  /// Back to holding what is on screen, or to following.
  void settle() {
    if (!attached || geometry == null) return;
    final from = constraints.scrollOffset;
    if (from <= _slack) return _set(null, null);
    final to = from + constraints.remainingPaintExtent;
    // The highest top edge on screen: text is read from there down. A row
    // that covers the whole screen is held by its top edge above it.
    RenderBox? pick;
    for (var c = firstChild; c != null; c = childAfter(c)) {
      final top = _topOf(c, c);
      if (top == null || top <= from) continue;
      if (pick == null || top <= to) pick = c;
      if (top > to) break;
    }
    _set(pick, pick);
  }

  /// Corrects the scroll offset by what [_mark] moved, within what the list
  /// can scroll. True: [geometry] holds the correction.
  bool _correct() {
    final row = _row;
    final mark = _mark;
    if (row == null || mark == null || !_listed(row)) return false;
    final top = _topOf(mark, row);
    if (top == null) return false;
    var by = top - _markAt;
    final from = constraints.scrollOffset;
    final pad = constraints.precedingScrollExtent; // the same on both sides
    final at = from > 0 ? from + pad : 0.0;
    final oldest = lastChild!;
    if (by < 0) {
      by = math.max(by, -at);
    } else if (indexOf(oldest) == childManager.childCount - 1) {
      final end = childScrollOffset(oldest)! +
          paintExtentOf(oldest) +
          2 * pad -
          constraints.viewportMainAxisExtent;
      by = math.min(by, math.max(0, end - at));
    }
    if (by.abs() <= 0.01) return false;
    _markAt = top;
    _again = true;
    geometry = SliverGeometry(scrollOffsetCorrection: by);
    onShift(by);
    return true;
  }

  /// Lays out the rows that exist, one on the other, before the normal layout
  /// can drop the held row for having moved too far.
  void _restack(RenderBox row) {
    var below = 0;
    for (var c = firstChild; c != null && c != row; c = childAfter(c)) {
      below++;
    }
    final first = firstChild!;
    if (indexOf(row) > 0 &&
        (childScrollOffset(row) != _rowAt ||
            childScrollOffset(first) == null ||
            indexOf(row) - indexOf(first) != below)) {
      // Rows came or went below. Start from the held row, at the offset it
      // had, instead of from the offsets of the old indexes.
      collectGarbage(below, 0);
      _data(row).layoutOffset = _rowAt;
    }
    final box = constraints.asBoxConstraints();
    var at = childScrollOffset(firstChild!) ?? 0;
    var index = indexOf(firstChild!);
    var extra = 0;
    for (var c = firstChild; c != null; c = childAfter(c)) {
      if (extra > 0 || indexOf(c) != index++) {
        extra++; // a gap: the normal layout builds these again
        continue;
      }
      c.layout(box, parentUsesSize: true);
      _data(c).layoutOffset = at;
      at += paintExtentOf(c);
    }
    if (extra > 0) collectGarbage(0, extra);
  }

  @override
  void performLayout() {
    final row = _row;
    if (!_again && row != null && _listed(row)) {
      _restack(row);
      if (_correct()) return;
    }
    super.performLayout();
    final own = geometry!.scrollOffsetCorrection;
    if (own != null) {
      // The list moved all its rows by this much.
      _markAt += own;
      _again = true;
      onShift(own);
      return;
    }
    _again = false;
    if (!_correct()) settle();
  }
}
