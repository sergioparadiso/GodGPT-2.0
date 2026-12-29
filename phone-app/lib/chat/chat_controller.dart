import 'dart:async';
import 'dart:io';

import 'package:flutter/foundation.dart';

import '../net/api_client.dart' show ApiException;
import 'attachments.dart' show OutMedia;
import 'chat_api.dart';
import 'chat_models.dart';
import 'chat_stream.dart';

enum ConnState { connecting, online, reconnecting, offline, unauthorized }

/// Private bookkeeping around one public [WorkerState].
class _Worker {
  _Worker(this.key, this.hubId, this.seq, this.state);

  /// `uid`, or the hub id until the uid is known (hub ids restart per batch).
  String key;
  final String hubId;
  final int seq;
  final WorkerState state;
  String parent = '';
  String parentKey = '';
  String batchKey = '';

  /// Server start time (epoch ms), 0 until the agents tree reports it.
  int startedMs = 0;
  bool done = false;
  String raw = '';
  int steps = 0;
  int toolCalls = 0;
  int tokens = 0;
}

class _Batch {
  _Batch(this.key, this.ord, this.t0);
  final String key;
  final int ord;
  final int t0;
  final BatchInfo info = BatchInfo();
  String label = '';
  List<Map<String, dynamic>> rows = const [];
}

/// State of the native chat with one PC: transcript, tool cards, plan,
/// busy flag, pending ask_user/approval prompts, workers, jobs, connection
/// and chat list.
///
/// Flow (same as the /m page): GET /api/history (rows + seq) -> replay ->
/// stream /api/events from that seq -> apply live events. `resync`,
/// `agents_reset` and `folder` repeat the whole flow. Owns [api].
class ChatController extends ChangeNotifier {
  ChatController({
    required this.api,
    this._session = 'main',
    this.notifyEvery = const Duration(milliseconds: 60),
    this.pollEvery = const Duration(seconds: 4),
    this.followEvery = const Duration(milliseconds: 700),
    this.reconnectAfter = const Duration(seconds: 15),
    ChatStream Function(SseConnector connector)? streamFactory,
  }) : _streamFactory = streamFactory ?? ((c) => ChatStream(connector: c));

  final ChatApi api;

  /// Live events are coalesced into one rebuild per this interval.
  final Duration notifyEvery;

  /// Chats and workers are polled this often while in the foreground.
  final Duration pollEvery;

  /// Delay between two state reads of [followFolder].
  final Duration followEvery;

  /// In the background for longer than this: reconnect the stream on resume.
  final Duration reconnectAfter;
  final ChatStream Function(SseConnector) _streamFactory;

  static const int _jobTailChars = 16000;
  static const int _batchKeepMs = 60000;
  static const int _batchKeepMax = 5;
  static const int _followTries = 90; // about a minute, like the /m page
  static const String _shotNote = 'Image opened by read_image: ';
  static const Set<String> _workerEnd = {
    'done',
    'limit',
    'stopped',
    'error',
    'timeout',
  };

  String _session;
  String get session => _session;

  final List<ChatItem> items = [];
  List<TodoEntry> todos = const [];

  /// Open and closed prompts; a closed one has a closedReason and goes away
  /// with the next user message or history load.
  final Map<int, PendingAsk> asks = {};
  final Map<int, PendingApproval> approvals = {};
  bool _busy = false;
  bool get busy => _busy;
  String status = '';
  ConnState conn = ConnState.connecting;
  String lastError = '';
  List<ChatInfo> chats = const [];
  String model = '';
  int ctx = 0;
  int numCtx = 0;
  bool historyLoaded = false;

  // Header state (GET /api/state).
  String root = '';
  String safety = '';
  bool planMode = false;
  bool modelOverride = false;
  String profile = '';
  String servedBy = '';

  /// This chat fans out to parallel workers by default.
  bool swarm = false;

  /// This chat's thinking level, one of [thinkLevels] ('' until known).
  String thinkLevel = '';

  /// What [thinkLevel] resolves to now ('auto' -> a real level); may be ''.
  String thinkEffective = '';

  /// The PC has per-chat thinking levels; an older one 404s: no control.
  bool thinkSupported = false;

  /// When the run in flight started; null while idle.
  DateTime? runStartedAt;

  /// The model call in flight, counted from the stream.
  LiveCall? liveCall;

  /// Prompt reading progress; null once the first token arrives.
  PromptProgress? pp;

  /// Background jobs by id.
  final Map<int, JobInfo> jobs = {};

  /// What the main agent is doing, from the agents tree.
  String mainDoing = '';

  /// From the live `mcp` event.
  List<McpServer> mcpServers = const [];

  final Map<int, String> _jobOut = {};
  final Set<int> _jobFull = {};

  final Map<String, _Worker> _workers = {};
  final Map<String, _Worker> _workerByHubId = {};
  int _workerSeq = 0;

  /// Set while the saved worker log is replayed: the entry's time (epoch ms)
  /// and its [WorkerState.homeKey]. 0 for live events.
  int _replayMs = 0;
  int _replayHome = 0;
  List<WorkerState>? _orderedCache;
  final Map<String, _Batch> _batches = {};
  int _batchSeq = 0;

  ChatStream? _stream;
  StreamSubscription<SseEvent>? _eventSub;
  Timer? _notifyTimer;
  Timer? _reloadTimer;
  Timer? _pollTimer;
  Timer? _batchTimer;
  Timer? _followTimer;
  Completer<void>? _followWait;
  int _gen = 0;
  int _followGen = 0;
  int _reloadAttempts = 0;

  /// Transcript downloads in a row that began but did not arrive in time.
  int _slowLoads = 0;
  static const int _slowLoadsMax = 3;

  /// The transcript was too slow to load: no more tries until the user asks
  /// (Retry, another chat) or the app comes back to the foreground.
  bool get loadStopped => _loadStopped;
  bool _loadStopped = false;
  int _resyncsInARow = 0;
  bool _afterLoad = false;
  bool _started = false;
  bool _disposed = false;
  bool _paused = false;
  bool _polling = false;
  DateTime? _pausedAt;
  String? _queueReturn;

  /// Messages sent from here whose echo has not arrived yet.
  final List<UserItem> _ownPending = [];

  /// Bumped when a run is known to start or end, so that a /api/state reply
  /// requested earlier cannot overwrite the newer truth.
  int _runGen = 0;
  int _doneCount = 0;
  int _swarmGen = 0;
  bool _swarmDirty = false;
  int _thinkGen = 0;
  bool _thinkDirty = false;
  bool _thinkProbed = false;
  bool _stateKnown = false;
  int _runCalls = 0;
  int _runGenN = 0;
  int _runGenMs = 0;
  SpeedInfo? _pendingSpeed;
  AssistantItem? _thinkItem;
  int _thinkT0 = 0;

  /// Handled the same whether or not a worker stamp is present.
  static const Set<ChatEventType> _sharedEvents = {
    ChatEventType.approvalReq,
    ChatEventType.approvalClosed,
    ChatEventType.askReq,
    ChatEventType.askClosed,
    ChatEventType.job,
    ChatEventType.jobOutput,
    ChatEventType.agents,
    ChatEventType.batch,
    ChatEventType.mcp,
    // Its own 'agent' is a label like '#3' (serve.py board_add), not a stamp.
    ChatEventType.board,
    ChatEventType.agentsReset,
    ChatEventType.restarting,
    ChatEventType.folder,
    ChatEventType.resync,
  };

  @visibleForTesting
  ChatStream? get stream => _stream;

  String get title {
    for (final c in chats) {
      if (c.id == _session) return c.label;
    }
    return _session;
  }

  /// Other chats of this folder that are working right now.
  List<ChatInfo> get otherBusyChats =>
      [for (final c in chats) if (c.busy && c.id != _session) c];

  /// Workers in start order, each manager's sub-workers right under it.
  List<WorkerState> get workersOrdered => _orderedCache ??= _orderWorkers();

  /// Swarm batches, oldest first. A finished one stays for about 60 s.
  List<BatchInfo> get batches => [for (final b in _batchList()) b.info];

  /// Output of a job seen so far (a tail unless the full text was loaded).
  String jobText(int id) => _jobOut[id] ?? '';

  /// [jobText] is the job's whole kept output, not a tail.
  bool jobFullLoaded(int id) => _jobFull.contains(id);

  /// Text a `queue_return` handed back (once), for the composer.
  String? takeQueueReturn() {
    final q = _queueReturn;
    _queueReturn = null;
    return q;
  }

  Future<void> start() async {
    if (_started || _disposed) return;
    _started = true;
    _ensureStream();
    _startPolling();
    unawaited(refreshChats());
    await _load(fresh: true);
  }

  // ------------------------------------------------------------ actions

  /// POST /api/run. Shows the message at once; the server echo is deduped.
  /// A failed message keeps its bubble, with the error on it.
  Future<bool> send(String text) => _deliver(text, const [], composer: false);

  /// The composer's send: steers the run while busy, starts one when idle.
  /// On failure the bubble is removed, the error is shown and false returned,
  /// so the composer can put the text and media back.
  Future<bool> submit(String text, {List<OutMedia> media = const []}) =>
      _deliver(text, media, composer: true);

  Future<bool> _deliver(String text, List<OutMedia> media,
      {required bool composer}) async {
    final t = text.trim();
    if ((t.isEmpty && media.isEmpty) || _disposed) return false;
    final session = _session;
    final steer = composer && _busy;
    // Before the first state reply the PC's own swarm choice is unknown:
    // leave it out rather than overwrite it.
    final swarmArg = composer && (_stateKnown || _swarmDirty) ? swarm : null;
    _closeAssistant();
    _dropClosedPrompts();
    _afterLoad = false;
    final item = UserItem(t,
        local: true,
        images: [
          for (final m in media)
            ChatImage(
                name: m.name, dataUrl: 'data:${m.mime};base64,${m.dataB64}'),
        ]);
    items.add(item);
    _ownPending.add(item);
    final doneBefore = _doneCount;
    _notifyNow();
    try {
      var r = const RunResult();
      if (steer) {
        await api.steer(session, t, swarm: swarmArg, media: media);
      } else {
        try {
          r = await api.run(session, t, swarm: swarmArg, media: media);
        } on ApiException catch (e) {
          // Busy after all, and the inbox is text only: steer carries media.
          if (!composer ||
              e.status != 409 ||
              media.isEmpty ||
              t.startsWith('/')) {
            rethrow;
          }
          debugPrint('ChatController: run refused (busy), steering instead');
          await api.steer(session, t, swarm: swarmArg, media: media);
        }
      }
      if (_disposed || session != _session) return true;
      if (r.slash) {
        _ownPending.remove(item);
        item.local = false;
      } else if (_doneCount == doneBefore) {
        _runGen++;
        _setBusy(true);
      } else {
        unawaited(refreshState()); // the run ended before this reply came
      }
      if (r.queued) {
        item.queued = _doneCount == doneBefore;
        items.add(NoteItem(NoteKind.info,
            'The agent is busy: your message goes in when the current step ends.'));
      }
      _notifyNow();
      return true;
    } catch (e) {
      _ownPending.remove(item);
      if (_disposed) return false;
      debugPrint('ChatController: send failed: $e');
      final msg = _errText(e);
      if (composer) {
        items.remove(item);
        if (session == _session) {
          items.add(NoteItem(
              NoteKind.error, '${steer ? 'Steer' : 'Send'} failed: $msg'));
        }
      } else {
        item.error = msg;
      }
      if (e is ApiException && e.unauthorized) _onUnauthorized();
      _notifyNow();
      return false;
    }
  }

  Future<void> stop() async {
    if (_disposed) return;
    status = 'Stopping…';
    _notifyNow();
    try {
      final wasRunning = await api.stop(_session);
      if (!wasRunning) {
        _setBusy(false);
        status = '';
        _stopRunning();
      }
    } catch (e) {
      status = '';
      _failed('Stop failed', e);
    }
    _notifyNow();
  }

  /// Flips swarm mode and stores it on the PC for this chat.
  Future<void> toggleSwarm() async {
    if (_disposed) return;
    final session = _session;
    final gen = ++_swarmGen;
    final want = !swarm;
    swarm = want;
    _swarmDirty = true;
    items.add(NoteItem(
        NoteKind.info,
        want
            ? 'Swarm mode on: the agent fans out to parallel workers by default.'
            : 'Swarm mode off: the agent works solo unless asked.'));
    _notifyNow();
    try {
      final kept = await api.setSwarm(session, want);
      if (_disposed || session != _session || gen != _swarmGen) return;
      swarm = kept;
      _swarmDirty = false;
      _swarmGen++;
      _notifyNow();
    } catch (e) {
      if (_disposed || session != _session || gen != _swarmGen) return;
      swarm = !want;
      _swarmDirty = false;
      _failed('Could not save the swarm choice', e);
      unawaited(refreshState());
    }
  }

  /// Sets this chat's thinking level on the PC (one of [thinkLevels]).
  Future<void> setThink(String level) async {
    if (_disposed || !thinkLevels.contains(level) || level == thinkLevel) {
      return;
    }
    final session = _session;
    final gen = ++_thinkGen;
    final was = thinkLevel;
    final wasEffective = thinkEffective;
    thinkLevel = level;
    thinkEffective = level == 'auto' ? '' : level;
    _thinkDirty = true;
    _notifyNow();
    try {
      final r = await api.setChatThink(session, level);
      if (_disposed || session != _session || gen != _thinkGen) return;
      _applyThink(r);
      _thinkDirty = false;
      _thinkGen++;
      _notifyNow();
    } catch (e) {
      if (_disposed || session != _session || gen != _thinkGen) return;
      thinkLevel = was;
      thinkEffective = wasEffective;
      _thinkDirty = false;
      if (e is ApiException && e.status == 404) {
        thinkSupported = false; // an older PC: hide the control
        _notifyNow();
        return;
      }
      _failed('Could not save the thinking level', e);
      unawaited(refreshState());
    }
  }

  void _applyThink(ThinkInfo r) {
    if (r.level.isEmpty) return;
    thinkLevel = r.level;
    thinkEffective = r.effective;
    thinkSupported = true;
  }

  /// /api/state without 'think': ask the endpoint once (404 = not there).
  Future<void> _probeThink() async {
    final session = _session;
    final gen = _thinkGen;
    try {
      final r = await api.chatThink(session);
      if (_disposed || session != _session || gen != _thinkGen) return;
      _applyThink(r);
      _notifyNow();
    } catch (e) {
      if (_disposed || session != _session) return;
      if (e is ApiException && e.status == 404) {
        thinkSupported = false;
        _notifyNow();
      } else {
        // Transient failure: allow a later refresh to retry the probe.
        _thinkProbed = false;
        debugPrint('ChatController: thinking level unavailable: $e');
      }
    }
  }

  /// [decision]: 'yes', 'all' or 'no'.
  Future<void> approve(int id, String decision) async {
    final a = approvals[id];
    if (a == null || a.sending || a.closedReason != null) return;
    a.sending = true;
    _notifyNow();
    try {
      await api.approve(_session, id, decision);
      a.closedReason = switch (decision) {
        'no' => 'denied',
        'all' => 'allowed (always)',
        _ => 'allowed',
      };
    } catch (e) {
      if (e is ApiException && e.status == 409) {
        a.closedReason ??= 'already closed';
      } else {
        _failed('Approval failed', e);
      }
    }
    a.sending = false;
    _notifyNow();
  }

  Future<void> answerAsk(int id, String answer) async {
    final q = asks[id];
    final text = answer.trim();
    if (q == null || q.sending || q.closedReason != null || text.isEmpty) {
      return;
    }
    q.sending = true;
    _notifyNow();
    try {
      await api.answer(_session, id, text);
      q.closedReason = 'answered: $text';
    } catch (e) {
      if (e is ApiException && e.status == 409) {
        q.closedReason ??= 'already closed';
      } else {
        _failed('Answer failed', e);
      }
    }
    q.sending = false;
    _notifyNow();
  }

  /// Loads the whole call: every argument and the full result.
  Future<void> loadToolResult(ToolItem t) async {
    final id = t.id;
    if (id == null || t.loadingFull || _disposed) return;
    t.loadingFull = true;
    _notifyNow();
    try {
      final j = await api.toolCall(_session, id, mi: t.mi);
      final result = j['result'];
      t.full = result is String ? result : prettyArgs(result ?? j);
      t.fullArgs = j['args'];
      t.fullLen = jInt(j['len']);
      t.fullDone = j['done'] != false;
    } catch (e) {
      _failed('Could not load the full tool result', e);
    }
    t.loadingFull = false;
    _notifyNow();
  }

  /// Turns a running foreground command or fan-out into a background job.
  Future<void> backgroundTool(ToolItem t) async {
    final id = t.id;
    if (id == null ||
        _disposed ||
        t.bgState == 'sending' ||
        t.bgState == 'done') {
      return;
    }
    t.bgState = 'sending';
    _notifyNow();
    try {
      await api.toolToBackground(_session, id);
      t.bgState = 'done';
    } catch (e) {
      t.bgState = 'idle';
      _failed('Could not background it', e);
    }
    _notifyNow();
  }

  // ------------------------------------------------------------ jobs

  Future<void> _fetchJobs() async {
    final session = _session;
    try {
      final list = await api.jobs(session);
      if (_disposed || session != _session) return;
      for (final j in list) {
        final known = jobs[j.id];
        if (known != null && !known.running && j.running) continue; // stale
        jobs[j.id] = j;
      }
      _notifyNow();
      // Opened mid-job: seed the running terminals with what they printed.
      for (final j in list) {
        if (j.running && !_jobFull.contains(j.id)) {
          unawaited(_loadJob(j.id, full: false, quiet: true));
        }
      }
    } catch (e) {
      _failed('Could not list the background jobs', e, quiet: true);
    }
  }

  /// Loads a job's kept output: all of it with [full], else the tail.
  Future<void> loadJobOutput(int id, {bool full = false}) =>
      _loadJob(id, full: full, quiet: false);

  Future<void> _loadJob(int id,
      {required bool full, required bool quiet}) async {
    final session = _session;
    try {
      final raw = await api.jobOutput(session, id);
      if (_disposed || session != _session) return;
      final text = raw.substring(raw.indexOf('\n') + 1); // drop the header
      if (full) _jobFull.add(id);
      _jobOut[id] = _jobFull.contains(id) ? text : _tail(text, _jobTailChars);
      _notifyNow();
    } catch (e) {
      _failed('Could not load the job output', e, quiet: quiet);
    }
  }

  Future<void> killJob(int id) async {
    if (_disposed) return;
    try {
      await api.killJob(_session, id);
    } catch (e) {
      _failed('Could not cancel job #$id', e);
      unawaited(_fetchJobs());
    }
  }

  // ------------------------------------------------------------ chats

  Future<void> switchChat(String id) async {
    if (_disposed || id == _session) return;
    _session = id;
    _clearChat();
    _notifyNow();
    await _load(fresh: true);
  }

  /// Forgets everything that belongs to the chat on screen.
  void _clearChat() {
    items.clear();
    todos = const [];
    asks.clear();
    approvals.clear();
    _ownPending.clear();
    _setBusy(false);
    status = '';
    ctx = 0;
    numCtx = 0;
    historyLoaded = false;
    _afterLoad = false;
    _runGen++;
    _swarmGen++;
    _swarmDirty = false;
    _stateKnown = false;
    swarm = false;
    _thinkGen++;
    _thinkDirty = false;
    _thinkProbed = false;
    thinkLevel = '';
    thinkEffective = '';
    modelOverride = false;
    profile = '';
    servedBy = '';
    jobs.clear();
    _jobOut.clear();
    _jobFull.clear();
    _clearWorkers();
    _clearBatches();
    _thinkItem = null;
    _pendingSpeed = null;
  }

  Future<void> newChat() async {
    try {
      final id = await api.newChat();
      await refreshChats();
      await switchChat(id);
    } catch (e) {
      _failed(
          e is ApiException && e.status == 409
              ? 'The PC has too many chats open'
              : 'New chat failed',
          e);
    }
  }

  /// Closes a chat on the PC. Throws on failure (the caller shows it). When
  /// it was the chat on screen, the caller switches to another one.
  Future<void> closeChat(String id) =>
      _logged('close chat', () async {
        await api.closeChat(id);
        await refreshChats();
      });

  /// Archives this conversation and starts an empty one. Throws on failure.
  Future<void> newConversation() => _logged('new conversation', () async {
        final session = _session;
        await api.sessionNew(session);
        await _reloadConversation(session);
      });

  /// Saved conversations of this chat. Throws on failure.
  Future<List<SessionInfo>> listSessions() =>
      _logged('list conversations', () => api.sessions(_session));

  /// Reopens a saved conversation in this chat. Throws on failure.
  Future<void> openSession(String name) =>
      _logged('open conversation', () async {
        final session = _session;
        await api.sessionOpen(session, name);
        await _reloadConversation(session);
      });

  /// Moves a saved conversation to the PC's trash. Throws on failure.
  Future<void> deleteSession(String name) => _logged(
      'delete conversation', () => api.sessionDelete(_session, name));

  Future<void> _reloadConversation(String session) async {
    if (_disposed || session != _session) return;
    _clearChat();
    _notifyNow();
    await _load(fresh: true);
  }

  Future<T> _logged<T>(String what, Future<T> Function() run) async {
    try {
      return await run();
    } catch (e) {
      debugPrint('ChatController: $what failed: $e');
      if (e is ApiException && e.unauthorized) _onUnauthorized();
      rethrow;
    }
  }

  Future<void> refreshChats() async {
    try {
      final list = await api.chats();
      if (_disposed) return;
      chats = list;
      _notifyNow();
    } catch (e) {
      _failed('Could not list chats', e, quiet: true);
    }
  }

  /// GET /api/state: busy (the source of truth), model, chats, context.
  Future<void> refreshState() async {
    if (_disposed) return;
    final session = _session;
    final runGen = _runGen;
    final swarmGen = _swarmGen;
    final thinkGen = _thinkGen;
    try {
      final s = await api.state(session);
      if (_disposed || session != _session) return;
      if (s.session.isNotEmpty && s.session != session) return;
      _applyState(s,
          busyIsCurrent: runGen == _runGen,
          swarmIsCurrent: swarmGen == _swarmGen,
          thinkIsCurrent: thinkGen == _thinkGen);
      _notifyNow();
    } catch (e) {
      if (_disposed || session != _session) return;
      _failed('Could not read the PC state', e, quiet: true);
    }
  }

  void _applyState(ChatServerState s,
      {required bool busyIsCurrent,
      required bool swarmIsCurrent,
      bool thinkIsCurrent = true}) {
    final think = s.think;
    if (think != null) {
      if (think.isNotEmpty) {
        thinkSupported = true;
        if (thinkIsCurrent && !_thinkDirty) {
          thinkLevel = think;
          thinkEffective = s.thinkEffective;
        }
      }
    } else if (!_thinkProbed) {
      _thinkProbed = true;
      unawaited(_probeThink());
    }
    if (s.model.isNotEmpty) model = s.model;
    if (s.chats.isNotEmpty) chats = s.chats;
    if (s.numCtx > 0) {
      ctx = s.ctx;
      numCtx = s.numCtx;
    }
    if (s.root.isNotEmpty) root = s.root;
    safety = s.safety;
    planMode = s.planMode;
    servedBy = s.servedBy;
    modelOverride = s.modelOverride;
    profile = s.profile;
    if (swarmIsCurrent && !_swarmDirty) swarm = s.swarm;
    _stateKnown = true;
    if (s.batches != null) _syncBatches(s.batches);
    if (!busyIsCurrent) return;
    _setBusy(s.busy);
    if (!s.busy) {
      status = '';
      // Tool cards only: an in-flight answer bubble is closed by `done`
      // (which the seq replay never misses); closing it here would split
      // it when the state reply races the next delta.
      _stopRunning(assistants: false);
    }
  }

  Future<List<FolderInfo>> listFolders() => api.folders();

  /// Moves this phone to another folder's GodGPT. Throws when the PC refuses;
  /// the wait and the reload then go on in the background.
  Future<void> switchFolder(String path) async {
    final root = await api.switchFolder(path);
    if (_disposed) return;
    unawaited(followFolder(root));
  }

  /// The PC is switching to folder [target]: waits until /api/state reports
  /// it, then loads that folder's main chat.
  Future<void> followFolder(String target) async {
    if (_disposed) return;
    final gen = ++_followGen;
    _gen++; // a load in flight is about the old folder
    _reloadTimer?.cancel();
    _reloadTimer = null;
    _stream?.suspend();
    _session = 'main';
    _clearChat();
    chats = const [];
    status = 'Switching to $target…';
    if (conn != ConnState.unauthorized) _setConn(ConnState.connecting);
    _notifyNow();
    var reached = false;
    for (var i = 0; i < _followTries && !reached; i++) {
      await _followDelay();
      if (_disposed || gen != _followGen) return;
      if (conn == ConnState.unauthorized) return;
      try {
        final s = await api.state('main');
        if (_disposed || gen != _followGen) return;
        reached = _normPath(s.root) == _normPath(target);
      } catch (e) {
        // Expected while the server reopens; the loop retries.
        debugPrint('ChatController: waiting for $target: $e');
        if (e is ApiException && e.unauthorized) {
          _onUnauthorized();
          return;
        }
      }
    }
    if (_disposed || gen != _followGen) return;
    status = '';
    await _load(fresh: true);
    if (!reached && !_disposed && gen == _followGen) {
      items.add(NoteItem(
          NoteKind.error, 'The PC did not confirm the switch to $target.'));
      _notifyNow();
    }
    unawaited(refreshChats());
  }

  Future<void> _followDelay() {
    _endFollowDelay();
    final wait = Completer<void>();
    _followWait = wait;
    _followTimer = Timer(followEvery, _endFollowDelay);
    return wait.future;
  }

  void _endFollowDelay() {
    _followTimer?.cancel();
    _followTimer = null;
    final wait = _followWait;
    _followWait = null;
    if (wait != null && !wait.isCompleted) wait.complete();
  }

  static String _normPath(String p) => p
      .replaceAll(r'\', '/')
      .replaceAll(RegExp(r'/+$'), '')
      .toLowerCase();

  /// Reload history and reconnect now (the banner's Retry).
  Future<void> reconnectNow() async {
    if (_disposed || conn == ConnState.unauthorized) return;
    _reloadAttempts = 0;
    await _load(fresh: true);
  }

  // ------------------------------------------------------------ lifecycle

  /// The app left the foreground: stop polling. May be called repeatedly.
  void onAppPaused() {
    if (_disposed) return;
    _paused = true;
    _pausedAt ??= DateTime.now();
    _pollTimer?.cancel();
    _pollTimer = null;
  }

  /// Back in the foreground: refresh the state and, when the stream is down or
  /// was suspended for long, reconnect after the last event (no reload).
  void onAppResumed() {
    if (_disposed || !_paused) return;
    final since = _pausedAt;
    _paused = false;
    _pausedAt = null;
    if (!_started || conn == ConnState.unauthorized) return;
    _startPolling();
    unawaited(_poll());
    unawaited(refreshState());
    if (_loadStopped) {
      _setConn(ConnState.connecting);
      unawaited(_load()); // one more try, maybe on a better network
      return;
    }
    final s = _stream;
    if (s == null || !historyLoaded) return; // the load in flight connects
    final away =
        since == null ? Duration.zero : DateTime.now().difference(since);
    if (away > reconnectAfter ||
        conn == ConnState.offline ||
        conn == ConnState.reconnecting) {
      final from = s.lastId;
      s.suspend();
      s.resumeFrom(from);
    }
  }

  void _startPolling() {
    if (_disposed || _paused || !_started || _pollTimer != null) return;
    _pollTimer = Timer.periodic(pollEvery, (_) => unawaited(_poll()));
  }

  Future<void> _poll() async {
    if (_disposed || _paused || _polling || conn == ConnState.unauthorized) {
      return;
    }
    _polling = true;
    try {
      await refreshChats();
      if (_busy || _workers.values.any((w) => !w.done)) await _pollAgents();
    } finally {
      _polling = false;
    }
  }

  Future<void> _pollAgents() async {
    if (_disposed || conn == ConnState.unauthorized) return;
    final session = _session;
    final known = _workers.values.toList();
    try {
      final rows = await api.agents(session);
      if (_disposed || session != _session) return;
      final ids = {for (final r in rows) r.id};
      // Cards from earlier runs that the tree no longer knows. Only those
      // seen before the request: a newer one may be missing from the reply.
      for (final w in known) {
        if (w.done || !identical(_workers[w.key], w)) continue;
        if (!identical(_workerByHubId[w.hubId], w) || !ids.contains(w.hubId)) {
          _endWorker(w, 'stopped');
        }
      }
      _applyTree([for (final r in rows) r.json]);
      _scheduleNotify();
    } catch (e) {
      _failed('Could not read the workers', e, quiet: true);
    }
  }

  // ------------------------------------------------------------ loading

  ChatStream _ensureStream() {
    final existing = _stream;
    if (existing != null) return existing;
    final s = _streamFactory((since) => api.openEvents(_session, since: since));
    s.status.addListener(_onStreamStatus);
    _eventSub = s.events.listen(_onEvent);
    _stream = s;
    return s;
  }

  Future<void> _load({bool fresh = false}) async {
    if (_disposed) return;
    final gen = ++_gen;
    _reloadTimer?.cancel();
    _reloadTimer = null;
    _loadStopped = false;
    if (fresh) _slowLoads = 0;
    final stream = _ensureStream();
    stream.suspend(); // nothing live until the replay is in place
    if (fresh && conn != ConnState.unauthorized) _setConn(ConnState.connecting);
    final HistorySnapshot hist;
    try {
      hist = await api.history(_session);
    } catch (e) {
      if (gen != _gen || _disposed) return;
      _loadFailed(e);
      return;
    }
    if (gen != _gen || _disposed) return;
    _applyHistory(hist);
    _reloadAttempts = _slowLoads = 0;
    lastError = '';
    stream.resumeFrom(hist.seq);
    _notifyNow();
    unawaited(_afterHistory());
  }

  /// What the transcript does not carry: busy, jobs, the agents tree.
  Future<void> _afterHistory() async {
    unawaited(_fetchJobs());
    await refreshState();
    if (_busy || _workers.isNotEmpty) await _pollAgents();
  }

  void _loadFailed(Object e) {
    if (e is ApiException && e.unauthorized) {
      _onUnauthorized();
      return;
    }
    if (e is ApiException && e.status == 404 && _session != 'main') {
      debugPrint('ChatController: chat $_session is gone, showing main');
      unawaited(switchChat('main'));
      return;
    }
    lastError = 'Could not load the chat: $e';
    debugPrint('ChatController: $lastError');
    // Every try downloads the whole transcript again.
    if (e is SlowDownloadException && ++_slowLoads >= _slowLoadsMax) {
      _loadStopped = true;
      _setConn(ConnState.offline);
      _notifyNow();
      return;
    }
    _reloadAttempts++;
    _setConn(_reloadAttempts >= 3 ? ConnState.offline : ConnState.reconnecting);
    _reloadTimer = Timer(_ensureStream().backoff(_reloadAttempts), () {
      _reloadTimer = null;
      unawaited(_load());
    });
    _notifyNow();
  }

  /// Reloading rebuilds every row: opens the calls in [now] that were open in
  /// [old], with the full text already fetched for them.
  static void _keepOpen(List<ToolItem> old, List<ToolItem> now) {
    for (final o in old) {
      if (!o.expanded || o.id == null) continue;
      ToolItem? hit;
      for (final n in now) {
        if (n.id != o.id || n.name != o.name) continue;
        hit = n;
        // Some models number their calls, so ids repeat: `mi` tells them apart.
        if (o.mi != null && n.mi == o.mi) break;
      }
      if (hit == null) continue;
      hit.expanded = true;
      if (o.full != null &&
          !o.running &&
          !hit.running &&
          o.fullDone != false) {
        hit
          ..full = o.full
          ..fullArgs = o.fullArgs
          ..fullLen = o.fullLen
          ..fullDone = o.fullDone;
      }
    }
  }

  /// The saved worker log cuts long texts and lacks the message being written:
  /// takes both from what was on screen before the reload.
  static void _keepTexts(WorkerState old, _Worker w) {
    final s = w.state;
    _fillReport(s, old.report);
    final before = old.log.whereType<AssistantItem>().toList();
    for (final t in s.log.whereType<AssistantItem>()) {
      for (final o in before) {
        final (text, missing) = _fuller(o.text, t.text, t.missing);
        t.text = text;
        t.missing = missing;
      }
    }
    final last = old.log.isEmpty ? null : old.log.last;
    if (!w.done &&
        last is AssistantItem &&
        last.streaming &&
        _lacksOnlyLast(old.log, s.log)) {
      _workerText(w, last.text);
    }
  }

  /// [now] is [old] without its last entry: an older PC does not send the
  /// message being written. A log that only has the same length (the PC drops
  /// its oldest entries) may already contain that message.
  static bool _lacksOnlyLast(List<ChatItem> old, List<ChatItem> now) {
    if (now.length != old.length - 1) return false;
    for (final (i, n) in now.indexed) {
      final same = switch ((old[i], n)) {
        (AssistantItem a, AssistantItem b) =>
          a.text.startsWith(b.text) || b.text.startsWith(a.text),
        (ToolItem a, ToolItem b) => a.id == b.id && a.name == b.name,
        _ => false,
      };
      if (!same) return false;
    }
    return true;
  }

  /// [old] when [now] is only its beginning, cut by the PC; else [now]. With
  /// the number of characters still missing, [missing] being those of [now].
  static (String, int) _fuller(String old, String now, int missing) {
    final cut = now.endsWith('…') ? now.substring(0, now.length - 1) : now;
    if (cut.length < 1000 || old.length <= now.length || !old.startsWith(cut)) {
      return (now, missing);
    }
    final more = old.runes.length - cut.runes.length;
    return (old, missing > more ? missing - more : 0);
  }

  /// Takes [longer] as the report when the report is only its beginning.
  static void _fillReport(WorkerState s, String longer) {
    final (text, missing) = _fuller(longer, s.report, s.reportMissing);
    s.report = text;
    s.reportMissing = missing;
  }

  /// The PC's own note at the end of a worker text it cut.
  static final RegExp _cutNote =
      RegExp(r'\n\n\[… \d+ more characters, [^\]\n]*\]$');

  /// The text of an `agent_text` or `agent_final` without the PC's note, and
  /// how many characters are missing. `len` is the real size, in code points.
  static (String, int) _cutText(Map<String, dynamic> d) {
    final text = jStr(d['text']);
    final len = jInt(d['len']);
    if (len <= 0) return (text, 0);
    final note = _cutNote.firstMatch(text);
    final head = note == null ? text : text.substring(0, note.start);
    final missing = len - head.runes.length;
    return missing > 0 ? (head, missing) : (text, 0);
  }

  /// Where a saved worker's card goes, as a [WorkerState.homeKey]. [after] is
  /// the number of rows the transcript had at the worker's first event;
  /// [rowEnds] holds the last item on screen after each history row.
  ///
  /// A tool row is saved when its call returns, so the `task` call a worker
  /// runs under is the next one in the same run of tool rows.
  static int _homeKeyOf(int after, List<ChatItem?> rowEnds) {
    final at = after.clamp(0, rowEnds.length);
    for (var i = at; i < rowEnds.length; i++) {
      final it = rowEnds[i];
      if (it is! ToolItem) break;
      if (it.name == 'task') return it.key;
    }
    // A background task can return before its worker's first event.
    for (var i = at - 1; i >= 0; i--) {
      final it = rowEnds[i];
      if (it is! ToolItem) break;
      if (it.name == 'task') return it.key;
    }
    return at == 0 ? -1 : (rowEnds[at - 1]?.key ?? -1);
  }

  void _applyHistory(HistorySnapshot h) {
    final oldTools = items.whereType<ToolItem>().toList();
    final oldWorkers = [for (final w in _workers.values) w.state];
    final rowEnds = <ChatItem?>[];
    items.clear();
    asks.clear(); // pending prompts are replayed on every connect
    approvals.clear();
    _clearWorkers();
    _clearBatches(); // the state reply brings the running ones back
    _thinkItem = null;
    _pendingSpeed = null;
    if (h.rows.length >= 240) {
      items.add(NoteItem(NoteKind.info, '(older messages not shown)'));
    }
    for (final row in h.rows) {
      try {
        _addRow(row);
      } catch (e, st) {
        debugPrint('ChatController: history row failed: $e\n$st');
        items.add(NoteItem(NoteKind.error, 'Could not show a history row: $e'));
      }
      rowEnds.add(items.isEmpty ? null : items.last);
    }
    _replayWorkers(h.workers, rowEnds);
    _keepOpen(oldTools, items.whereType<ToolItem>().toList());
    for (final o in oldWorkers) {
      // Known by its hub id only before the reload, by its uid now.
      final w = _workers[o.key] ?? _workerByHubId[o.key];
      if (w == null) continue;
      _keepOpen(o.tools, w.state.tools);
      _keepTexts(o, w);
    }
    if (h.liveText.isNotEmpty || h.liveReasoning.isNotEmpty) {
      final a = AssistantItem(
          text: h.liveText, reasoning: h.liveReasoning, streaming: true);
      items.add(a);
      if (h.liveText.isEmpty) _startThinking(a);
    }
    // A message sent while history was in flight is missing from the rows:
    // put it back (the /m page's ownRestore).
    final seen = _recentUserTexts(12);
    _ownPending.removeWhere((u) => seen.contains(_echoKey(u.text)));
    items.addAll(_ownPending);
    historyLoaded = true;
    _afterLoad = true;
  }

  void _addRow(Map<String, dynamic> r) {
    final reasoning = jStr(r['reasoning']);
    final role = jStr(r['role']);
    if (role == 'user') {
      final text = jStr(r['text']);
      final images = _images(r['images']);
      if (!_rehomeShot(text, images)) items.add(UserItem(text, images: images));
    } else if (role == 'assistant') {
      items.add(AssistantItem(
          text: jStr(r['text']), reasoning: reasoning, model: jStr(r['model'])));
    } else if (role == 'tool') {
      if (reasoning.isNotEmpty) items.add(AssistantItem(reasoning: reasoning));
      final result = jStr(r['result']);
      // The call in flight when the snapshot was taken; refreshState closes
      // it if the chat is idle.
      final open = result == '(stopped here)';
      final ok = r['ok'];
      // An open call has no result yet, so its `ts` is when it was made.
      final ts = open ? jInt(r['ts']) : 0;
      items.add(ToolItem(
        startedAt: ts > 0 ? ts : null,
        name: jStr(r['name']),
        id: _idOf(r['id']),
        args: r['args'],
        result: open ? '' : result,
        ok: !open && ok is bool ? ok : null,
        len: open ? 0 : jInt(r['len']),
        mi: r['mi'],
        running: open,
      ));
    } else {
      debugPrint('ChatController: unknown history role $role');
    }
  }

  static List<ChatImage> _images(Object? raw) => [
        if (raw is List)
          for (final p in raw)
            if (p is Map)
              ChatImage(
                  name: _idOf(p['name']),
                  url: _idOf(p['url']),
                  dataUrl: _idOf(p['data_url']))
            else if (p is String && p.isNotEmpty)
              p.startsWith('data:') ? ChatImage(dataUrl: p) : ChatImage(url: p),
      ];

  /// read_image hands its picture to the model as a user message: show it on
  /// the call that opened it. False: a real user message.
  bool _rehomeShot(String text, List<ChatImage> images) {
    if (!text.startsWith(_shotNote) || images.isEmpty) return false;
    final path = text.substring(_shotNote.length).split('\n').first.trim();
    ToolItem? row;
    for (final it in items.reversed) {
      if (it is! ToolItem || it.name != 'read_image') continue;
      row ??= it;
      if (_pathArg(it) == path) {
        row = it;
        break;
      }
    }
    if (row == null) return false;
    for (final p in images) {
      row.shots.add(ChatImage(name: path, url: p.url, dataUrl: p.dataUrl));
    }
    return true;
  }

  static String _pathArg(ToolItem t) {
    final a = t.args;
    return a is Map
        ? jStr(a['path'])
        : a is String
            ? jStr(decodeJsonMap(a)['path'])
            : '';
  }

  // ------------------------------------------------------------ live events

  void _onStreamStatus() {
    final s = _stream;
    if (s == null || _disposed || conn == ConnState.unauthorized) return;
    switch (s.status.value) {
      case StreamStatus.idle || StreamStatus.closed:
        return;
      case StreamStatus.connecting:
        _setConn(ConnState.connecting);
      case StreamStatus.live:
        {
          final wasDown =
              conn == ConnState.reconnecting || conn == ConnState.offline;
          lastError = '';
          _setConn(ConnState.online);
          if (wasDown) unawaited(refreshState());
        }
      case StreamStatus.reconnecting || StreamStatus.resyncing:
        _setConn(ConnState.reconnecting);
      case StreamStatus.offline:
        _setConn(ConnState.offline);
      case StreamStatus.unauthorized:
        _onUnauthorized();
    }
  }

  void _onEvent(SseEvent ev) {
    if (_disposed) return;
    try {
      _apply(ev);
    } catch (e, st) {
      debugPrint('ChatController: event ${ev.event} failed: $e\n$st');
      items.add(
          NoteItem(NoteKind.error, 'Could not show a ${ev.event} event: $e'));
    }
    _scheduleNotify();
  }

  void _apply(SseEvent ev) {
    final type = ev.type;
    if (type == ChatEventType.unknown) {
      debugPrint('ChatController: ignoring unknown event ${ev.event}');
      return;
    }
    if (type != ChatEventType.resync) _resyncsInARow = 0;
    final d = ev.json;
    if (!_sharedEvents.contains(type) && _isWorkerStamp(d['agent'])) {
      _applyWorker(type, d); // never part of the main transcript
      return;
    }
    switch (type) {
      case ChatEventType.userMsg:
        _onUserMsg(d);
      case ChatEventType.delta:
        _onDelta(d);
      case ChatEventType.reasoning:
        _onReasoning(d);
      case ChatEventType.promptProgress:
        _onPromptProgress(d);
      case ChatEventType.toolDraft:
        _onToolDraft(d);
      case ChatEventType.toolStart:
        _onToolStart(d);
      case ChatEventType.toolEnd:
        _onToolEnd(d);
      case ChatEventType.toolOutput:
        _onToolOutput(d);
      case ChatEventType.media:
        _onMedia(d);
      case ChatEventType.info:
        _onInfo(d);
      case ChatEventType.error:
        _onError(d);
      case ChatEventType.plan:
        _onPlan(d);
      case ChatEventType.diff:
        _onDiff(d);
      case ChatEventType.usage:
        ctx = jInt(d['ctx']);
        numCtx = jInt(d['num_ctx']);
      case ChatEventType.speed:
        _onSpeed(d);
      case ChatEventType.done:
        _onDone(d);
      case ChatEventType.approvalReq:
        _onApprovalReq(d);
      case ChatEventType.approvalClosed:
        approvals[jInt(d['id'])]?.closedReason ??=
            _closeReason(d, detail: jStr(d['decision']));
      case ChatEventType.askReq:
        _onAskReq(d);
      case ChatEventType.askClosed:
        asks[jInt(d['id'])]?.closedReason ??= _closeReason(d);
      case ChatEventType.agentsReset:
        unawaited(_load());
      case ChatEventType.restarting:
        items.add(NoteItem(NoteKind.info,
            'The PC is restarting. ${jStr(d['reason'])}'.trim()));
      case ChatEventType.queueReturn:
        _onQueueReturn(d);
      case ChatEventType.folder:
        {
          final target = jStr(d['root']);
          if (target.isEmpty) {
            unawaited(_load());
            unawaited(refreshChats());
          } else {
            unawaited(followFolder(target));
          }
        }
      case ChatEventType.resync:
        _onResync(ev);
      case ChatEventType.job:
        _onJob(d);
      case ChatEventType.jobOutput:
        _onJobOutput(d);
      case ChatEventType.agents:
        _applyTree(_maps(d['agents']));
      case ChatEventType.batch:
        _onBatch(d);
      case ChatEventType.mcp:
        if (d['servers'] is List) mcpServers = parseMcpServers(d['servers']);
      case ChatEventType.agentFinal:
        debugPrint('ChatController: agent_final without a worker ignored');
      case ChatEventType.agentText:
        debugPrint('ChatController: agent_text without a worker ignored');
      case ChatEventType.board || ChatEventType.unknown:
        break; // the task board is not part of this client
    }
  }

  void _onUserMsg(Map<String, dynamic> d) {
    var text = jStr(d['text']).trim();
    final key = _echoKey(text);
    _setBusy(true);
    final i = _ownPending.indexWhere((u) => _echoKey(u.text) == key);
    if (i >= 0) {
      // Our own message coming back: confirm the bubble already shown.
      final own = _ownPending.removeAt(i);
      own.local = false;
      own.queued = false;
      return;
    }
    // History/stream overlap: the snapshot already holds this message.
    if (_afterLoad && _recentUserTexts(3).contains(key)) return;
    final images = _images(d['images']);
    if (text.isEmpty && images.isEmpty) {
      final n = jInt(d['media']);
      if (n <= 0) return;
      text = n == 1 ? '(1 image)' : '($n images)';
    }
    _afterLoad = false;
    _closeAssistant();
    _dropClosedPrompts();
    items.add(UserItem(text, images: images));
  }

  void _onDelta(Map<String, dynamic> d) {
    final t = jStr(d['text']);
    if (t.isEmpty) return;
    _afterLoad = false;
    _setBusy(true);
    _gotToken();
    _endThinking();
    _openAssistant().text += t;
    status = '';
  }

  void _onReasoning(Map<String, dynamic> d) {
    final t = jStr(d['text']);
    if (t.isEmpty) return;
    _setBusy(true);
    _gotToken();
    final a = _openAssistant();
    if (!identical(_thinkItem, a)) _startThinking(a);
    a.reasoning += t;
    status = 'Thinking…';
  }

  void _onPromptProgress(Map<String, dynamic> d) {
    _setBusy(true);
    liveCall ??= LiveCall(t0Ms: _nowMs());
    final p = PromptProgress.fromJson(d);
    pp = p;
    status = p.total > 0
        ? 'Processing prompt ${(p.fraction * 100).round()}%'
        : 'Processing prompt…';
  }

  void _onToolDraft(Map<String, dynamic> d) {
    _setBusy(true);
    final index = jInt(d['index']);
    final name = jStr(d['name']);
    DraftItem? row;
    for (final it in items.reversed) {
      if (it is DraftItem && it.index == index) {
        row = it;
        break;
      }
    }
    if (row == null) {
      _closeAssistant();
      row = DraftItem(name, index: index);
      items.add(row);
    }
    if (name.isNotEmpty) row.name = name;
    if (jStr(d['id']).isNotEmpty) row.id = jStr(d['id']);
    row.chars = jInt(d['chars']);
    row.args = _draftTail(jStr(d['tail']));
    pp = null;
    status = 'Writing ${row.name.isEmpty ? 'a tool call' : row.name}…';
  }

  static String _draftTail(String s) => _lastLines(
      s
          .replaceAll(r'\n', '\n')
          .replaceAll(r'\t', '  ')
          .replaceAll(r'\"', '"'),
      4);

  void _onToolStart(Map<String, dynamic> d) {
    _afterLoad = false;
    _setBusy(true);
    _dropDrafts();
    _closeAssistant();
    _pendingSpeed = null; // that call had no text of its own to show it on
    pp = null;
    final id = _idOf(d['id']);
    final name = jStr(d['name']);
    final existing = id == null ? null : _toolById(id);
    if (existing == null) {
      items.add(_newTool(d));
    } else if (existing.ok == null) {
      existing.running = true; // a replayed start of a card we already show
    }
    status = 'Running $name';
  }

  static ToolItem _newTool(Map<String, dynamic> d) {
    final name = jStr(d['name']);
    final id = _idOf(d['id']);
    return ToolItem(
      name: name,
      id: id,
      args: d['args'],
      running: true,
      startedAt: _nowMs() ~/ 1000,
      bgState:
          id != null && (name == 'run_command' || name == 'task') ? 'idle' : null,
    );
  }

  void _onToolEnd(Map<String, dynamic> d) {
    final id = _idOf(d['id']);
    final name = jStr(d['name']);
    var card = id == null ? null : _toolById(id);
    // A card rebuilt from history may lack the id: match the open one by name.
    card ??= _lastRunningTool(name);
    if (card == null) {
      card = ToolItem(name: name, id: id);
      items.add(card);
    }
    _closeTool(card, d);
    card.len = jInt(d['len']);
    if (_busy && _lastRunningTool(null) == null) {
      // The next model call starts now.
      liveCall = LiveCall(t0Ms: _nowMs());
      status = '';
    }
  }

  static void _closeTool(ToolItem t, Map<String, dynamic> d) {
    final ok = d['ok'];
    t.id ??= _idOf(d['id']);
    t.running = false;
    t.ok = ok is bool ? ok : null;
    t.result = jStr(d['result']);
    t.full = null;
  }

  void _onToolOutput(Map<String, dynamic> d) {
    final name = jStr(d['name']);
    final t = (name.isEmpty ? null : _lastRunningTool(name)) ??
        _lastRunningTool(null);
    if (t != null) _addOutput(t, jStr(d['text']));
  }

  static void _addOutput(ToolItem t, String text) {
    t.output = _tail(t.output + text, 8000);
    t.tail = _lastLines(t.output.trimRight(), 4);
  }

  void _onMedia(Map<String, dynamic> d) {
    final img = _mediaOf(d);
    if (img == null) {
      debugPrint('ChatController: media event without an image ignored');
      return;
    }
    if (!_attachShot(img, items.whereType<ToolItem>())) {
      items.add(NoteItem(NoteKind.media, img.name ?? '',
          body: img.dataUrl ?? img.url ?? ''));
    }
  }

  static ChatImage? _mediaOf(Map<String, dynamic> d) {
    final url = _idOf(d['url']);
    final data = _idOf(d['data_url']);
    if (url == null && data == null) return null;
    return ChatImage(name: jStr(d['name']), url: url, dataUrl: data);
  }

  /// Puts a picture on the open read_image call (parallel reads: by path).
  static bool _attachShot(ChatImage img, Iterable<ToolItem> tools) {
    ToolItem? any;
    for (final t in tools) {
      if (t.name != 'read_image' || !t.running) continue;
      if (_pathArg(t) == img.name) {
        t.shots.add(img);
        return true;
      }
      any ??= t;
    }
    any?.shots.add(img);
    return any != null;
  }

  void _onInfo(Map<String, dynamic> d) {
    final t = jStr(d['text']);
    if (t.isEmpty || t.startsWith('run: ')) return;
    items.add(NoteItem(NoteKind.info, t));
  }

  void _onError(Map<String, dynamic> d) {
    final t = jStr(d['text']);
    if (t.isEmpty) {
      debugPrint('ChatController: data-less error event ignored');
      return;
    }
    items.add(NoteItem(NoteKind.error, t));
    unawaited(refreshState());
  }

  void _onPlan(Map<String, dynamic> d) {
    final w = d['worker'];
    if (w != null && w != false && w != '') return; // a worker's plan
    final raw = d['items'];
    todos = [
      if (raw is List)
        for (final it in raw)
          if (it is Map)
            TodoEntry(jStr(it['content']), jStr(it['status']))
          else if (it is String)
            TodoEntry(it, ''),
    ];
  }

  void _onDiff(Map<String, dynamic> d) {
    final diff = jStr(d['diff']);
    var adds = 0;
    var dels = 0;
    for (final line in diff.split('\n')) {
      if (line.startsWith('+') && !line.startsWith('+++')) adds++;
      if (line.startsWith('-') && !line.startsWith('---')) dels++;
    }
    items.add(
        DiffItem(path: jStr(d['path']), lines: diff, adds: adds, dels: dels));
  }

  void _onSpeed(Map<String, dynamic> d) {
    _runCalls++;
    _endThinking();
    liveCall = null;
    pp = null;
    final sp = SpeedInfo.fromJson(d);
    if (sp.genMs > 0) {
      _runGenN += sp.genN;
      _runGenMs += sp.genMs;
    }
    for (final it in items.reversed) {
      if (it is DraftItem) continue;
      if (it is AssistantItem && it.speed == null) {
        _attachSpeed(it, sp);
        return;
      }
      break;
    }
    _pendingSpeed = sp; // `done` may bring the text
  }

  static void _attachSpeed(AssistantItem a, SpeedInfo sp) {
    a.speed = sp;
    if (sp.genTps > 0) a.stats = '${sp.genTps.toStringAsFixed(1)} t/s';
  }

  void _onDone(Map<String, dynamic> d) {
    _afterLoad = false;
    _doneCount++;
    _dropDrafts();
    _endThinking();
    liveCall = null;
    pp = null;
    final text = jStr(d['text']);
    final m = jStr(d['model']);
    final last = items.isEmpty ? null : items.last;
    AssistantItem? target;
    if (last is AssistantItem && last.streaming) {
      if (text.isNotEmpty) last.text = text; // done.text is authoritative
      last.streaming = false;
      if (last.text.isEmpty && last.reasoning.isEmpty) {
        items.removeLast();
      } else if (_repeatsPrevious(last)) {
        items.removeLast(); // the snapshot already holds this answer
      } else {
        target = last;
      }
    } else if (last is AssistantItem &&
        last.text.trimRight() == text.trimRight()) {
      target = last;
    } else if (text.isNotEmpty) {
      target = AssistantItem(text: text);
      items.add(target);
    }
    if (target != null) {
      if (m.isNotEmpty) target.model = m;
      final sp = _pendingSpeed;
      if (sp != null && target.speed == null) _attachSpeed(target, sp);
    }
    _pendingSpeed = null;
    for (final it in items) {
      if (it is UserItem) it.queued = false;
    }
    if (d['turn'] != true) {
      // turn=true: a turn closed but an unattended run goes on.
      _addRunSummary(d, m);
      _runGen++;
      _setBusy(false);
      status = '';
      _stopRunning();
    }
    unawaited(refreshState());
  }

  /// One line when a whole run ends; nothing for a single plain answer.
  void _addRunSummary(Map<String, dynamic> d, String model) {
    final stats = d['stats'];
    final run = stats is Map ? stats['run'] : null;
    final r = run is Map ? run : const <String, dynamic>{};
    final reqs = jInt(r['reqs']);
    final calls = reqs > 0 ? reqs : _runCalls;
    final tools = jInt(r['tools']);
    if (calls <= 1 && tools == 0) return;
    items.add(RunSummaryItem(
      calls: calls,
      tools: tools,
      outTokens: jInt(r['out']),
      inTokens: jInt(r['in']),
      secs: jInt(r['secs']),
      model: model,
      tps: _runGenMs > 0 ? _runGenN * 1000 / _runGenMs : 0,
    ));
  }

  void _onApprovalReq(Map<String, dynamic> d) {
    final id = jInt(d['id']);
    if (approvals.containsKey(id)) return; // replayed on every connect
    approvals[id] = PendingApproval(
      id: id,
      name: jStr(d['name']),
      args: d['args'],
      diff: jStr(d['diff']),
      agent: agentLabel(d['agent']),
    );
  }

  void _onAskReq(Map<String, dynamic> d) {
    final id = jInt(d['id']);
    if (asks.containsKey(id)) return; // replayed on every connect
    final raw = d['options'];
    asks[id] = PendingAsk(
      id: id,
      question: jStr(d['question']),
      options: [
        if (raw is List)
          for (final o in raw)
            if (o is Map)
              jStr(o['label'] ?? o['text'] ?? o['value'])
            else
              jStr(o),
      ],
      agent: agentLabel(d['agent']),
    );
  }

  static String _closeReason(Map<String, dynamic> d, {String detail = ''}) {
    final reason = jStr(d['reason']);
    if (reason.isEmpty) return 'closed';
    return reason == 'answered' && detail.isNotEmpty
        ? 'answered ($detail)'
        : reason;
  }

  void _dropClosedPrompts() {
    asks.removeWhere((_, q) => q.closedReason != null);
    approvals.removeWhere((_, a) => a.closedReason != null);
  }

  void _onQueueReturn(Map<String, dynamic> d) {
    final t = jStr(d['text']);
    if (t.isEmpty) return;
    _queueReturn = t;
    items.add(NoteItem(NoteKind.info,
        'A queued message came back after Stop; it is in the composer.'));
  }

  void _onResync(SseEvent ev) {
    _resyncsInARow++;
    debugPrint('ChatController: resync ${ev.data}; reloading history');
    if (_resyncsInARow <= 1) {
      unawaited(_load());
      return;
    }
    _reloadTimer?.cancel();
    _reloadTimer = Timer(_ensureStream().backoff(_resyncsInARow - 1), () {
      _reloadTimer = null;
      unawaited(_load());
    });
  }

  void _onJob(Map<String, dynamic> d) {
    final raw = d['job'];
    if (raw is! Map || raw['id'] == null) {
      debugPrint('ChatController: malformed job event ignored');
      return;
    }
    final j = JobInfo.fromJson(Map<String, dynamic>.from(raw));
    jobs[j.id] = j;
  }

  void _onJobOutput(Map<String, dynamic> d) {
    if (d['job'] == null) return;
    final id = jInt(d['job']);
    final text = (_jobOut[id] ?? '') + jStr(d['text']);
    _jobOut[id] = _jobFull.contains(id) ? text : _tail(text, _jobTailChars);
  }

  // ------------------------------------------------------------ workers

  /// `agent` names a worker (a map with an id, or a bare id), not 'main'.
  /// Worker hub ids are positive numbers: anything else ('main', a board
  /// row's '#3', true) is not a stamp and must never become a card.
  static bool _isWorkerStamp(Object? a) {
    if (a == null || a == false || a == '') return false;
    final id = a is Map ? a['id'] : a;
    if (id is int) return id > 0;
    final s = jStr(id);
    return RegExp(r'^\d+$').hasMatch(s) && int.parse(s) > 0;
  }

  static String _parentOf(Object? p) {
    final s = jStr(p);
    return s == 'main' ? '' : s;
  }

  /// Labels read `researcher: the task`; the role is shown on its own.
  static String _taskOf(Object? label) =>
      jStr(label).replaceFirst(RegExp(r'^[\w .-]{1,40}:\s*'), '');

  void _clearWorkers() {
    _workers.clear();
    _workerByHubId.clear();
    _orderedCache = null;
    mainDoing = '';
  }

  void _replayWorkers(
      List<Map<String, dynamic>> log, List<ChatItem?> rowEnds) {
    final sorted = [...log]
      ..sort((a, b) => jInt(a['seq']).compareTo(jInt(b['seq'])));
    for (final e in sorted) {
      try {
        _replayMs = _epochMs(e['ts']);
        _replayHome =
            e['after'] == null ? 0 : _homeKeyOf(jInt(e['after']), rowEnds);
        final d = e['d'];
        if (d is! Map) continue;
        final m = Map<String, dynamic>.from(d);
        if (!_isWorkerStamp(m['agent'])) continue;
        _applyWorker(ChatEventType.of(jStr(e['ev'])), m);
      } catch (err, st) {
        debugPrint('ChatController: worker log row failed: $err\n$st');
        items.add(
            NoteItem(NoteKind.error, 'Could not show a worker log row: $err'));
      }
    }
    _replayMs = _replayHome = 0;
  }

  _Worker _workerFor(Map<String, dynamic> ag) {
    final hubId = jStr(ag['id']);
    final uid = jStr(ag['uid']);
    final key = uid.isEmpty ? hubId : uid;
    final known = _workers[key];
    if (known != null) return known;
    // The agents tree has no uid and can come before a worker's first event:
    // its card is this same worker, so take it over.
    final byId = _workerByHubId[hubId];
    // Without a uid a row cannot name a new worker: a finished card for this
    // hub id is still that worker, never a fresh 'worker' duplicate.
    if (byId != null && uid.isEmpty) return byId;
    if (byId != null && !byId.done) {
      if (byId.key == byId.hubId) {
        final old = byId.key;
        _workers.remove(old);
        byId.key = key;
        byId.state.key = key;
        _workers[key] = byId;
        for (final w in _workers.values) {
          if (w.parentKey == old) w.parentKey = key;
        }
        return byId;
      }
    }
    final job = jStr(ag['job']);
    final role = jStr(ag['role']);
    final w = _Worker(
        key,
        hubId,
        ++_workerSeq,
        WorkerState(
          id: int.tryParse(hubId.replaceAll(RegExp(r'\D'), '')) ?? 0,
          role: job.isNotEmpty ? job : (role.isEmpty ? 'worker' : role),
          label: _taskOf(ag['label']),
          doing: 'starting…',
          status: 'starting',
          t0: _replayMs > 0 ? _replayMs : _nowMs(),
          key: key,
          homeKey: _replayHome,
          // Remember where the transcript ended: a worker nobody delegated via
          // a visible `task` row (the self-review reflector) stays here while
          // new main-agent rows stream in below it, instead of being dragged
          // to the bottom of the list on every rebuild.
          spawnKey: items.isEmpty ? 0 : items.last.key,
        ))
      ..parent = _parentOf(ag['parent']);
    _workers[key] = w;
    _workerByHubId[hubId] = w;
    for (final b in _batchList().reversed) {
      if (b.rows.any(
          (x) => _batchAgent(x) == hubId && jStr(x['status']) == 'running')) {
        w.batchKey = b.key;
        break;
      }
    }
    _linkParent(w);
    return w;
  }

  /// Resolved once, while the parent's id still names it.
  void _linkParent(_Worker w) {
    if (w.parentKey.isNotEmpty || w.parent.isEmpty) return;
    final m = _workers[w.parent] ?? _workerByHubId[w.parent];
    if (m != null && !identical(m, w)) w.parentKey = m.key;
  }

  /// One worker-stamped event: live, or a row of the saved worker log.
  void _applyWorker(ChatEventType type, Map<String, dynamic> d) {
    final raw = d['agent'];
    final ag = raw is Map
        ? Map<String, dynamic>.from(raw)
        : <String, dynamic>{'id': jStr(raw)};
    if (jStr(ag['id']).isEmpty) {
      debugPrint('ChatController: worker event without an id ignored');
      return;
    }
    if (ag['chat'] != null && jStr(ag['chat']) != _session) return;
    final w = _workerFor(ag);
    final s = w.state;
    _orderedCache = null;
    if (w.parent.isEmpty) w.parent = _parentOf(ag['parent']);
    _linkParent(w);
    // A finished card keeps its final line: late stamped frames (reasoning,
    // deltas, drafts after agent_final) only close tools or fill the report.
    if (w.done &&
        type != ChatEventType.toolEnd &&
        type != ChatEventType.media &&
        type != ChatEventType.agentFinal) {
      return;
    }
    if (!w.done && type != ChatEventType.info) s.status = 'running';
    if (_endsText.contains(type)) _closeWorkerText(s);
    switch (type) {
      case ChatEventType.info:
        {
          final text = jStr(d['text']);
          final m =
              RegExp(r'^#\d+ [^:]*started: ([\s\S]*)$').firstMatch(text);
          if (m != null) {
            s.label = m.group(1) ?? s.label;
          } else if (text.isNotEmpty) {
            s.doing = _head(text, 140);
          }
        }
      case ChatEventType.toolStart:
        {
          final t = _newTool(d);
          t.bgState = null;
          s.log.add(t);
          w.raw = '';
          s.doing = '${t.name} ${t.argsSummary}'.trim();
        }
      case ChatEventType.toolEnd:
        {
          final id = _idOf(d['id']);
          ToolItem? t;
          for (final x in s.tools.reversed) {
            if (id != null ? x.id == id : x.running) {
              t = x;
              break;
            }
          }
          if (t != null) {
            _closeTool(t, d);
            // The PC serves full results for the main transcript only.
            t.len = t.result.length;
          }
        }
      case ChatEventType.toolOutput:
        {
          final text = jStr(d['text']);
          final name = jStr(d['name']);
          for (final x in s.tools.reversed) {
            if (x.running && (name.isEmpty || x.name == name)) {
              _addOutput(x, text);
              break;
            }
          }
          final lines =
              text.split('\n').where((l) => l.trim().isNotEmpty).toList();
          if (lines.isNotEmpty) s.doing = lines.last;
        }
      case ChatEventType.media:
        {
          final img = _mediaOf(d);
          if (img != null) _attachShot(img, s.tools);
        }
      case ChatEventType.delta:
        _workerText(w, jStr(d['text']));
      case ChatEventType.agentText:
        {
          final (text, missing) = _cutText(d);
          _workerText(w, text, missing: missing);
          // `live`: still being written, later deltas continue it.
          if (d['live'] != true) _closeWorkerText(s);
        }
      case ChatEventType.reasoning:
        s.doing = 'thinking…';
      case ChatEventType.toolDraft:
        {
          final name = jStr(d['name']);
          s.doing = 'writing ${name.isEmpty ? 'a tool call' : name}… '
              '${jInt(d['chars'])} chars';
        }
      case ChatEventType.error:
        if (jStr(d['text']).isNotEmpty) s.doing = _head(jStr(d['text']), 140);
      case ChatEventType.agentFinal:
        {
          final (text, missing) = _cutText(d);
          // The agents tree may have come first, with one line of this.
          if (text.isNotEmpty) {
            s.report = text;
            s.reportMissing = missing;
          }
          _endWorker(w, d['ok'] == false ? 'error' : 'done', report: text);
        }
      default:
        break; // usage, plan, diff, speed, done: nothing to show on the card
    }
  }

  /// These end the message a worker is writing; the PC saves it at the same
  /// events, so a replay gives the same blocks.
  static const Set<ChatEventType> _endsText = {
    ChatEventType.toolStart,
    ChatEventType.toolEnd,
    ChatEventType.info,
    ChatEventType.error,
    ChatEventType.diff,
    ChatEventType.media,
    ChatEventType.agentText,
    ChatEventType.agentFinal,
  };

  /// Adds [text] to the message the worker is writing, or starts a new one.
  static void _workerText(_Worker w, String text, {int missing = 0}) {
    if (text.isEmpty) return;
    final s = w.state;
    final last = s.log.isEmpty ? null : s.log.last;
    if (last is AssistantItem && last.streaming) {
      last.text += text;
    } else {
      s.log.add(AssistantItem(text: text, streaming: true)..missing = missing);
      w.raw = '';
    }
    w.raw = _tail(w.raw + text, 600);
    s.doing = '✎ ${_tail(_flat(w.raw), 160)}';
  }

  static void _closeWorkerText(WorkerState s) {
    final last = s.log.isEmpty ? null : s.log.last;
    if (last is! AssistantItem || !last.streaming) return;
    last.streaming = false;
    if (last.text.trim().isEmpty) s.log.removeLast();
  }

  static String _flat(String s) => s.replaceAll(RegExp(r'\s+'), ' ');

  /// Is the streamed [text] the report itself? A worker that failed or was
  /// stopped ends with a marker such as '[stopped by user]', which may contain
  /// a short text by chance: there only an equal text is the same one.
  static bool _isReport(String text, WorkerState s, {required bool ok}) {
    final t = _flat(text).trim();
    final r = _flat(s.report).trim();
    if (!ok) return t == r;
    return r.contains(t) ||
        (s.reportMissing > 0 && r.isNotEmpty && t.startsWith(r));
  }

  void _endWorker(_Worker w, String status,
      {String report = '', int endedMs = 0}) {
    final s = w.state;
    if (s.report.isEmpty) s.report = report;
    _closeWorkerText(s);
    // The final answer streams as text too: show it once, as the report.
    final last = s.log.isEmpty ? null : s.log.last;
    if (last is AssistantItem &&
        _isReport(last.text, s, ok: status == 'done')) {
      // A very long report arrives cut: what streamed has more of it.
      if (s.reportMissing > 0) _fillReport(s, last.text);
      s.log.removeLast();
    }
    _orderedCache = null;
    if (w.done) return;
    w.done = true;
    s.status = status;
    s.endedAt =
        endedMs > 0 ? endedMs : (_replayMs > 0 ? _replayMs : _nowMs());
    for (final t in s.tools) {
      t.running = false;
    }
    if (s.doing.isEmpty || s.doing == 'starting…') {
      final tools = w.toolCalls > s.tools.length ? w.toolCalls : s.tools.length;
      final parts = [
        if (w.steps > 0) '${w.steps} steps',
        if (tools > 0) '$tools tools',
        if (w.tokens > 0) '${w.tokens} tok',
      ];
      s.doing = parts.isEmpty ? status : parts.join(' · ');
    }
  }

  static int _epochMs(Object? seconds) =>
      seconds is num && seconds > 0 ? (seconds * 1000).round() : 0;

  /// The agents tree (SSE `agents` or GET /api/agents).
  void _applyTree(List<Map<String, dynamic>> rows) {
    final timedOut = {
      for (final b in _batches.values)
        for (final x in b.rows)
          if (jStr(x['status']) == 'timeout') _batchAgent(x),
    };
    _orderedCache = null;
    for (final r in rows) {
      final id = jStr(r['id']);
      if (id.isEmpty) continue;
      if (r['chat'] != null && jStr(r['chat']) != _session) continue;
      final st = jStr(r['status']);
      final started = _epochMs(r['started']);
      final doing = jStr(r['doing']);
      if (id == 'main' || jStr(r['role']) == 'main') {
        _applyMainRow(st, started, doing);
        continue;
      }
      var w = _workerByHubId[id];
      if (w == null) {
        if (st != 'running') continue;
        w = _workerFor(r);
      }
      final s = w.state;
      if (started > 0) {
        w.startedMs = started;
        if (!w.done) s.t0 = started; // the PC's clock, not page load
      }
      if (w.parent.isEmpty) w.parent = _parentOf(r['parent']);
      _linkParent(w);
      if (jInt(r['tool_calls']) > 0) w.toolCalls = jInt(r['tool_calls']);
      if (jInt(r['steps']) > 0) w.steps = jInt(r['steps']);
      if (jInt(r['tokens']) > 0) w.tokens = jInt(r['tokens']);
      if (st == 'running') {
        if (w.done) continue;
        s.status = 'running';
        if (doing.isNotEmpty &&
            w.raw.isEmpty &&
            !s.tools.any((t) => t.running)) {
          s.doing = doing;
        }
      } else if (_workerEnd.contains(st)) {
        // A batch timeout outranks the hub's 'stopped'.
        _endWorker(w, timedOut.contains(id) ? 'timeout' : st,
            report: jStr(r['result']), endedMs: _epochMs(r['ended']));
      }
    }
  }

  void _applyMainRow(String st, int started, String doing) {
    if (!_busy || st != 'running') {
      mainDoing = '';
      return;
    }
    final t0 = runStartedAt;
    if (started > 0 && (t0 == null || started < t0.millisecondsSinceEpoch)) {
      runStartedAt = DateTime.fromMillisecondsSinceEpoch(started);
    }
    mainDoing =
        doing.startsWith('calling task') ? 'waiting for the workers' : doing;
    final last = items.isEmpty ? null : items.last;
    final streaming = last is AssistantItem && last.streaming;
    if (mainDoing.isNotEmpty && !streaming && pp == null) status = mainDoing;
  }

  /// Also sets depth and batchTag, which depend on the other workers.
  List<WorkerState> _orderWorkers() {
    int cmp(_Worker a, _Worker b) {
      final ta = a.startedMs > 0 ? a.startedMs : a.state.t0;
      final tb = b.startedMs > 0 ? b.startedMs : b.state.t0;
      return ta != tb ? ta.compareTo(tb) : a.seq.compareTo(b.seq);
    }

    final all = _workers.values.toList()..sort(cmp);
    final kids = <String, List<_Worker>>{};
    final roots = <_Worker>[];
    for (final w in all) {
      if (w.parentKey.isNotEmpty &&
          w.parentKey != w.key &&
          _workers.containsKey(w.parentKey)) {
        (kids[w.parentKey] ??= []).add(w);
      } else {
        roots.add(w);
      }
    }
    // Hub ids restart per batch: a second '#1' needs its batch tag.
    final tags = <String, String>{};
    for (final w in all) {
      if (w.batchKey.isNotEmpty) {
        tags.putIfAbsent(w.batchKey, () => 'B${tags.length + 1}');
      }
    }
    final out = <WorkerState>[];
    final seen = <String>{};
    void walk(List<_Worker> list, int depth) {
      for (final w in list) {
        if (!seen.add(w.key)) continue;
        w.state.depth = depth;
        w.state.batchTag = tags.length > 1 ? (tags[w.batchKey] ?? '') : '';
        out.add(w.state);
        final k = kids[w.key];
        if (k != null) walk(k, depth + 1);
      }
    }

    walk(roots, 0);
    walk(all, 0); // a parent loop: list it, never drop it
    return List.unmodifiable(out);
  }

  // ------------------------------------------------------------ batches

  /// The agent id a batch row points at (a bare id, or {id, chat}).
  static String _batchAgent(Map<String, dynamic> row) {
    final a = row['agent'];
    return jStr(a is Map ? a['id'] : a);
  }

  List<_Batch> _batchList() => _batches.values.toList()
    ..sort((a, b) =>
        a.t0 != b.t0 ? a.t0.compareTo(b.t0) : a.ord.compareTo(b.ord));

  void _clearBatches() {
    _batches.clear();
    _batchTimer?.cancel();
    _batchTimer = null;
  }

  void _onBatch(Map<String, dynamic> d) {
    if (d['batch'] == null) {
      debugPrint('ChatController: batch event without an id ignored');
      return;
    }
    final wasFinal = _batches[jStr(d['batch'])]?.info.isFinal ?? false;
    final b = _fillBatch(d);
    if (b.info.isFinal && !wasFinal) {
      final i = b.info;
      final bad = _failText(i.failed, i.timeouts);
      items.add(NoteItem(
          i.failed > 0 ? NoteKind.error : NoteKind.info,
          '⚡ ${b.label.isEmpty ? '' : '${_head(b.label, 40)}: '}'
          'swarm ${i.done}/${i.total} done'
          '${bad.isEmpty ? '' : ' · $bad'} · ${_fmtSecs(i.elapsedSec)}'));
    }
    _pruneBatches();
  }

  _Batch _fillBatch(Map<String, dynamic> d) {
    final key = jStr(d['batch']);
    final b = _batches[key] ??= _Batch(key, ++_batchSeq, _nowMs());
    final rows = _maps(d['workers']);
    b.rows = rows;
    b.label = jStr(d['label']);
    final isFinal = d['final'] == true || jInt(d['final']) > 0;
    final info = b.info
      ..total = jInt(d['total'])
      ..done = jInt(d['done'])
      ..failed = jInt(d['failed'])
      ..timeouts = rows.where((x) => jStr(x['status']) == 'timeout').length
      ..queued = jInt(d['queued'])
      ..elapsedSec = jInt(d['elapsed'])
      ..elapsedAtMs = _nowMs()
      ..isFinal = isFinal;
    if (isFinal && info.finalAtMs == 0) info.finalAtMs = _nowMs();
    for (final x in rows) {
      final w = _workerByHubId[_batchAgent(x)];
      if (w == null) continue;
      final st = jStr(x['status']);
      // Hub ids repeat across batches: a live row is a live card.
      if (w.batchKey.isEmpty && (st == 'running') == !w.done) w.batchKey = key;
      if (st == 'timeout' && w.done && w.batchKey == key) {
        w.state.status = 'timeout';
      }
    }
    _orderedCache = null;
    return b;
  }

  /// /api/state carries the batches still running (a list, or a keyed map).
  void _syncBatches(Object? raw) {
    final rows = raw is Map
        ? [
            for (final e in raw.entries)
              if (e.value is Map)
                {
                  'batch': e.key,
                  ...Map<String, dynamic>.from(e.value as Map),
                },
          ]
        : _maps(raw);
    final seen = <String>{};
    for (final d in rows) {
      if (d['batch'] == null) continue;
      final key = jStr(d['batch']);
      seen.add(key);
      // A stale frame cannot undo a final.
      if ((_batches[key]?.info.isFinal ?? false) && d['final'] != true) {
        continue;
      }
      _fillBatch(d);
    }
    _batches.removeWhere((k, b) => !seen.contains(k) && !b.info.isFinal);
    _pruneBatches();
  }

  /// Drops finished batches after about 60 s (at most five are kept).
  void _pruneBatches() {
    _batchTimer?.cancel();
    _batchTimer = null;
    final now = _nowMs();
    _batches.removeWhere(
        (_, b) => b.info.isFinal && now - b.info.finalAtMs >= _batchKeepMs);
    final fin = _batches.values.where((b) => b.info.isFinal).toList()
      ..sort((a, b) => b.info.finalAtMs.compareTo(a.info.finalAtMs));
    for (final b in fin.skip(_batchKeepMax)) {
      _batches.remove(b.key);
    }
    if (fin.isEmpty || _disposed) return;
    final oldest = fin.take(_batchKeepMax).last.info.finalAtMs;
    _batchTimer =
        Timer(Duration(milliseconds: oldest + _batchKeepMs - now + 50), () {
      _batchTimer = null;
      _pruneBatches();
      _scheduleNotify();
    });
  }

  /// `failed` already counts the timeouts.
  static String _failText(int failed, int timeouts) {
    if (failed <= 0) return timeouts > 0 ? '$timeouts timeout' : '';
    if (timeouts >= failed) return '$timeouts timeout';
    return '$failed failed${timeouts > 0 ? ' ($timeouts timeout)' : ''}';
  }

  static String _fmtSecs(int s) => s < 60
      ? '${s}s'
      : '${s ~/ 60}m${(s % 60).toString().padLeft(2, '0')}s';

  // ------------------------------------------------------------ helpers

  static int _nowMs() => DateTime.now().millisecondsSinceEpoch;

  static String? _idOf(Object? v) {
    final s = jStr(v);
    return s.isEmpty ? null : s;
  }

  static List<Map<String, dynamic>> _maps(Object? raw) => [
        if (raw is List)
          for (final e in raw)
            if (e is Map) Map<String, dynamic>.from(e),
      ];

  static String _tail(String s, int max) =>
      s.length > max ? s.substring(s.length - max) : s;

  static String _head(String s, int max) =>
      s.length > max ? '${s.substring(0, max)}…' : s;

  static String _lastLines(String s, int n) {
    final lines = s.split('\n');
    return lines.length > n
        ? lines.sublist(lines.length - n).join('\n')
        : s;
  }

  static String _errText(Object e) {
    if (e is ApiException && e.message.isNotEmpty) return e.message;
    if (e is SocketException) {
      return 'Cannot reach the PC: the connection was cut (weak network, or '
          'the PC dropped the upload). Try again, or send fewer/smaller '
          'pictures.';
    }
    if (e is TimeoutException) {
      return 'The PC took too long to answer. Check its connection and try '
          'again.';
    }
    return '$e';
  }

  /// The server cuts an echoed message at 20000 characters.
  static String _echoKey(String text) {
    final t = text.trim();
    return t.length > 20000 ? t.substring(0, 20000).trim() : t;
  }

  /// Run bookkeeping on both edges. Leaves the answer bubble alone: `done`
  /// closes it.
  void _setBusy(bool on) {
    _busy = on;
    if (on) {
      if (runStartedAt == null) {
        runStartedAt = DateTime.now();
        _runCalls = _runGenN = _runGenMs = 0;
        liveCall ??= LiveCall(t0Ms: _nowMs());
      }
      return;
    }
    runStartedAt = null;
    liveCall = null;
    pp = null;
    mainDoing = '';
    _runCalls = _runGenN = _runGenMs = 0;
    _dropDrafts();
  }

  void _gotToken() {
    pp = null;
    final now = _nowMs();
    final c = liveCall ??= LiveCall(t0Ms: now);
    if (c.firstTokenMs == 0) c.firstTokenMs = now;
    c.tokens++;
  }

  void _startThinking(AssistantItem a) {
    _endThinking();
    _thinkItem = a;
    _thinkT0 = _nowMs();
  }

  void _endThinking() {
    final a = _thinkItem;
    if (a == null) return;
    a.thoughtMs += _nowMs() - _thinkT0;
    _thinkItem = null;
  }

  void _dropDrafts() => items.removeWhere((it) => it is DraftItem);

  AssistantItem _openAssistant() {
    final last = items.isEmpty ? null : items.last;
    if (last is AssistantItem && last.streaming) return last;
    final a = AssistantItem(streaming: true);
    items.add(a);
    return a;
  }

  void _closeAssistant() {
    _endThinking();
    final last = items.isEmpty ? null : items.last;
    if (last is AssistantItem && last.streaming) {
      last.streaming = false;
      if (last.text.isEmpty && last.reasoning.isEmpty) items.removeLast();
    }
  }

  bool _repeatsPrevious(AssistantItem a) {
    if (items.length < 2 || a.text.isEmpty) return false;
    final prev = items[items.length - 2];
    return prev is AssistantItem && prev.text == a.text;
  }

  ToolItem? _toolById(String id) {
    for (final it in items.reversed) {
      if (it is ToolItem && it.id == id) return it;
    }
    return null;
  }

  ToolItem? _lastRunningTool(String? name) {
    for (final it in items.reversed) {
      if (it is ToolItem && it.running && (name == null || it.name == name)) {
        return it;
      }
    }
    return null;
  }

  Set<String> _recentUserTexts(int n) {
    final out = <String>{};
    var scanned = 0;
    for (final it in items.reversed) {
      if (out.length >= n || scanned++ > n * 6) break;
      if (it is UserItem) out.add(_echoKey(it.text));
    }
    return out;
  }

  void _stopRunning({bool assistants = true}) {
    for (final it in items) {
      if (it is ToolItem) {
        it.running = false;
      } else if (assistants && it is AssistantItem) {
        it.streaming = false;
      }
    }
  }

  void _onUnauthorized() {
    if (_disposed) return;
    _reloadTimer?.cancel();
    _reloadTimer = null;
    _pollTimer?.cancel();
    _pollTimer = null;
    _stream?.suspend();
    lastError = '';
    _setConn(ConnState.unauthorized);
  }

  void _failed(String what, Object e, {bool quiet = false}) {
    if (_disposed) return;
    if (e is ApiException && e.unauthorized) {
      _onUnauthorized();
      return;
    }
    debugPrint('ChatController: $what: $e');
    if (!quiet) {
      items.add(NoteItem(NoteKind.error, '$what: ${_errText(e)}'));
    }
    _notifyNow();
  }

  void _setConn(ConnState c) {
    if (conn == c) return;
    conn = c;
    _notifyNow();
  }

  void _scheduleNotify() {
    if (_disposed || _notifyTimer != null) return;
    _notifyTimer = Timer(notifyEvery, () {
      _notifyTimer = null;
      if (!_disposed) notifyListeners();
    });
  }

  void _notifyNow() {
    if (_disposed) return;
    _notifyTimer?.cancel();
    _notifyTimer = null;
    notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    _gen++;
    _followGen++;
    _notifyTimer?.cancel();
    _notifyTimer = null;
    _reloadTimer?.cancel();
    _reloadTimer = null;
    _pollTimer?.cancel();
    _pollTimer = null;
    _batchTimer?.cancel();
    _batchTimer = null;
    _endFollowDelay();
    final sub = _eventSub;
    _eventSub = null;
    if (sub != null) unawaited(sub.cancel());
    final s = _stream;
    _stream = null;
    if (s != null) {
      s.status.removeListener(_onStreamStatus);
      s.close();
    }
    api.close();
    super.dispose();
  }
}
