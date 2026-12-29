import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:flutter/foundation.dart';

import '../net/api_client.dart' show ApiException;
import 'chat_api.dart' show SseConnection;
import 'chat_models.dart' show decodeJsonMap;

/// Every event the PC sends on /api/events (serve.py _broadcast plus the
/// connect-time replays). Any other name maps to [unknown] and is ignored.
enum ChatEventType {
  userMsg('user_msg'),
  delta('delta'),
  reasoning('reasoning'),
  promptProgress('prompt_progress'),
  toolDraft('tool_draft'),
  toolStart('tool_start'),
  toolEnd('tool_end'),
  toolOutput('tool_output'),
  media('media'),
  job('job'),
  jobOutput('job_output'),
  info('info'),
  error('error'),
  plan('plan'),
  diff('diff'),
  usage('usage'),
  speed('speed'),
  done('done'),
  agentFinal('agent_final'),

  /// Only in the saved worker log: one message a worker wrote.
  agentText('agent_text'),
  approvalReq('approval_req'),
  approvalClosed('approval_closed'),
  askReq('ask_req'),
  askClosed('ask_closed'),
  agents('agents'),
  board('board'),
  batch('batch'),
  mcp('mcp'),
  agentsReset('agents_reset'),
  restarting('restarting'),
  queueReturn('queue_return'),
  folder('folder'),
  resync('resync'),
  unknown('');

  const ChatEventType(this.wire);

  /// The SSE `event:` name.
  final String wire;

  static final Map<String, ChatEventType> _byWire = {
    for (final t in values)
      if (t != unknown) t.wire: t,
  };

  static ChatEventType of(String name) => _byWire[name] ?? unknown;
}

/// One dispatched SSE event.
@immutable
class SseEvent {
  const SseEvent({required this.event, this.data = '', this.id});

  final String event;
  final String data;

  /// `epoch:seq` for ring events; null for connect-time replays.
  final String? id;

  ChatEventType get type => ChatEventType.of(event);

  /// The data as a JSON object ({} when it is not one).
  Map<String, dynamic> get json => decodeJsonMap(data);

  @override
  String toString() => 'SseEvent($event, id: $id, ${data.length} chars)';
}

/// Incremental text/event-stream parser (the WHATWG rules: `event:`,
/// multi-line `data:`, `id:`, `:` comments, unknown fields ignored). Feed it
/// lines without terminators; a blank line ends an event.
class SseParser {
  String _event = '';
  final StringBuffer _data = StringBuffer();
  bool _hasData = false;
  String? _id;
  bool _any = false;

  /// Comment lines seen (the server's `: ping` keepalives).
  int comments = 0;

  /// Returns the finished event when [line] is the blank line closing one.
  SseEvent? addLine(String line) {
    if (line.isEmpty) return _dispatch();
    if (line.startsWith(':')) {
      comments++;
      return null;
    }
    final colon = line.indexOf(':');
    final field = colon < 0 ? line : line.substring(0, colon);
    var value = colon < 0 ? '' : line.substring(colon + 1);
    if (value.startsWith(' ')) value = value.substring(1);
    if (field == 'event') {
      _event = value;
      _any = true;
    } else if (field == 'data') {
      if (_hasData) _data.write('\n');
      _data.write(value);
      _hasData = true;
      _any = true;
    } else if (field == 'id') {
      if (!value.contains('\u0000')) {
        _id = value.isEmpty ? null : value;
        _any = true;
      }
    }
    // 'retry' and unknown fields are ignored (we use our own backoff).
    return null;
  }

  SseEvent? _dispatch() {
    if (!_any) return null;
    final ev = SseEvent(
      event: _event.isEmpty ? 'message' : _event,
      data: _data.toString(),
      id: _id,
    );
    final hadData = _hasData;
    _event = '';
    _data.clear();
    _hasData = false;
    _id = null;
    _any = false;
    // The spec drops data-less events; named ones (a bare `resync`) are
    // still meaningful here.
    if (!hadData && ev.event == 'message') return null;
    return ev;
  }
}

/// Position of a ring event: `id: <epoch>:<seq>`.
@immutable
class EventPos {
  const EventPos(this.epoch, this.seq);

  final String epoch;
  final int seq;

  static EventPos? parse(String? id) {
    if (id == null) return null;
    final i = id.lastIndexOf(':');
    final seq = int.tryParse(i < 0 ? id : id.substring(i + 1));
    if (seq == null) return null;
    return EventPos(i < 0 ? '' : id.substring(0, i), seq);
  }

  /// Same server run and not newer: already delivered.
  bool notAfter(EventPos other) => epoch == other.epoch && seq <= other.seq;
}

enum StreamStatus {
  idle,
  connecting,
  live,
  reconnecting,
  offline,
  unauthorized,
  resyncing,
  closed,
}

/// Opens one SSE connection resuming after [since] (null: live only).
typedef SseConnector = Future<SseConnection> Function(String? since);

/// The live event stream of one chat.
///
/// - Reconnects with exponential backoff (plus jitter) and resumes from the
///   last seen id (the connector sends it as `since` + `Last-Event-ID`).
/// - Drops ring events whose seq was already delivered.
/// - On `resync` it emits the event and stops until [resumeFrom] is called
///   with the seq of a fresh history snapshot.
/// - Live events only: replaying history is the owner's job.
class ChatStream {
  ChatStream({
    required this.connector,
    this.minBackoff = const Duration(milliseconds: 500),
    this.maxBackoff = const Duration(seconds: 30),
    this.idleTimeout = const Duration(seconds: 45),
    this.offlineAfter = 4,
    this.jitter = 0.2,
    Random? random,
  }) : _random = random ?? Random();

  final SseConnector connector;
  final Duration minBackoff;
  final Duration maxBackoff;

  /// No byte for this long (the server pings every 15 s): reconnect.
  final Duration idleTimeout;

  /// Failed attempts in a row before the status says offline.
  final int offlineAfter;

  /// Random spread of each backoff delay (0.2 = +-20 %).
  final double jitter;
  final Random _random;

  final StreamController<SseEvent> _out = StreamController<SseEvent>();
  final ValueNotifier<StreamStatus> status =
      ValueNotifier<StreamStatus>(StreamStatus.idle);

  String? _lastId;
  EventPos? _pos;
  int _gen = 0;
  int _attempt = 0;
  int _dupes = 0;
  int _connects = 0;
  bool _closed = false;
  bool _suspended = true;
  bool _everLive = false;
  SseConnection? _conn;
  StreamSubscription<String>? _sub;
  Timer? _retry;
  Timer? _idle;

  /// Single-subscription stream of deduplicated events.
  Stream<SseEvent> get events => _out.stream;
  String? get lastId => _lastId;
  int get duplicatesDropped => _dupes;
  int get connectAttempts => _connects;
  bool get isClosed => _closed;

  /// (Re)starts streaming after [since] (the `seq` of a history snapshot)
  /// and resets the dedupe position to it.
  void resumeFrom(String? since) {
    if (_closed) return;
    _lastId = (since == null || since.isEmpty) ? null : since;
    _pos = EventPos.parse(_lastId);
    _attempt = 0;
    _suspended = false;
    _teardown();
    unawaited(_connect());
  }

  /// Drops the connection and stops retrying until [resumeFrom].
  void suspend() {
    if (_closed) return;
    _suspended = true;
    _teardown();
    _setStatus(StreamStatus.idle);
  }

  /// Reconnect immediately (keeps the resume position).
  void reconnectNow() {
    if (_closed || _suspended) return;
    _attempt = 0;
    _teardown();
    unawaited(_connect());
  }

  /// Delay before retry number [attempt] (1-based): min * 2^(n-1), capped.
  Duration backoff(int attempt) {
    final n = max(0, min(attempt - 1, 20));
    final base = min(minBackoff.inMilliseconds * pow(2, n),
        maxBackoff.inMilliseconds.toDouble());
    final factor =
        jitter <= 0 ? 1.0 : 1 - jitter + _random.nextDouble() * 2 * jitter;
    return Duration(milliseconds: (base * factor).round());
  }

  void close() {
    if (_closed) return;
    _setStatus(StreamStatus.closed);
    _closed = true;
    _teardown();
    unawaited(_out.close());
  }

  // ------------------------------------------------------------ internals

  void _setStatus(StreamStatus s) {
    if (status.value != s) status.value = s;
  }

  void _teardown() {
    _gen++;
    _retry?.cancel();
    _retry = null;
    _idle?.cancel();
    _idle = null;
    final sub = _sub;
    _sub = null;
    if (sub != null) unawaited(sub.cancel());
    _conn?.close();
    _conn = null;
  }

  Future<void> _connect() async {
    if (_closed || _suspended) return;
    final gen = ++_gen;
    _connects++;
    _setStatus(_attempt >= offlineAfter
        ? StreamStatus.offline
        : (_everLive ? StreamStatus.reconnecting : StreamStatus.connecting));
    final SseConnection conn;
    try {
      conn = await connector(_lastId);
    } catch (e) {
      if (gen != _gen || _closed) return;
      if (e is ApiException && e.unauthorized) {
        _setStatus(StreamStatus.unauthorized);
        return;
      }
      debugPrint('ChatStream: connect failed: $e');
      _scheduleRetry();
      return;
    }
    if (gen != _gen || _closed || _suspended) {
      conn.close();
      return;
    }
    _conn = conn;
    _everLive = true;
    _setStatus(StreamStatus.live);
    final parser = SseParser();
    _armIdle(gen);
    _sub = conn.body
        .transform(const Utf8Decoder(allowMalformed: true))
        .transform(const LineSplitter())
        .listen(
          (line) => _onLine(gen, parser, line),
          onError: (Object e) {
            if (gen != _gen) return;
            debugPrint('ChatStream: stream error: $e');
            _lost();
          },
          onDone: () {
            if (gen == _gen) _lost();
          },
          cancelOnError: true,
        );
  }

  void _onLine(int gen, SseParser parser, String line) {
    if (gen != _gen || _closed) return;
    _armIdle(gen);
    _attempt = 0; // bytes are flowing: the next failure starts a new backoff
    final ev = parser.addLine(line);
    if (ev == null) return;
    if (ev.event == 'resync') {
      // The server lost our place: stop and let the owner reload history,
      // then call resumeFrom(seq).
      _suspended = true;
      _teardown();
      _setStatus(StreamStatus.resyncing);
      _emit(ev);
      return;
    }
    final id = ev.id;
    if (id != null) {
      final pos = EventPos.parse(id);
      final last = _pos;
      if (pos != null && last != null && pos.notAfter(last)) {
        _dupes++;
        return;
      }
      if (pos != null) _pos = pos;
      _lastId = id;
    }
    _emit(ev);
  }

  void _emit(SseEvent ev) {
    if (!_closed) _out.add(ev);
  }

  void _lost() {
    _teardown();
    _scheduleRetry();
  }

  void _scheduleRetry() {
    if (_closed || _suspended) return;
    _attempt++;
    _setStatus(_attempt >= offlineAfter
        ? StreamStatus.offline
        : StreamStatus.reconnecting);
    _retry?.cancel();
    _retry = Timer(backoff(_attempt), () {
      _retry = null;
      unawaited(_connect());
    });
  }

  void _armIdle(int gen) {
    _idle?.cancel();
    _idle = Timer(idleTimeout, () {
      if (gen != _gen || _closed) return;
      debugPrint('ChatStream: no data for ${idleTimeout.inSeconds}s, '
          'reconnecting');
      _lost();
    });
  }
}
