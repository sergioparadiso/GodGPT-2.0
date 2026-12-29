import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/foundation.dart';

import '../net/api_client.dart'
    show ApiException, InsecurePcException, certMatchesFp, normalizeFp;
import '../net/pair_code.dart' show isPinFp;
import '../net/pc_store.dart';
import 'attachments.dart' show OutMedia;
import 'chat_models.dart';

/// Builds the HttpClient for requests. Production uses [pinnedHttpClient];
/// tests inject a plain client for a loopback server.
typedef HttpClientFactory = HttpClient Function();

const Duration kChatConnectTimeout = Duration(seconds: 8);
const Duration kChatRequestTimeout = Duration(seconds: 20);

/// For bodies that carry media and for transcription (the PC may load a
/// speech model first).
const Duration kChatUploadTimeout = Duration(minutes: 2);

/// The whole transcript over a slow link. It also fails when no data arrives
/// for [kChatRequestTimeout].
const Duration kChatDownloadTimeout = Duration(minutes: 5);

/// The PC answered, but the body stalled or took too long. Trying again starts
/// the download from zero.
class SlowDownloadException extends TimeoutException {
  SlowDownloadException(int bytes, Duration after)
      : super(
            'the connection is too slow (${bytes ~/ 1024} KB in '
            '${after.inSeconds} s)',
            after);

  @override
  String toString() => message ?? 'the connection is too slow';
}

/// The PC's phone listener refuses this route (403, or the generic 404 of an
/// unserved path). A 404 about a missing chat, job or image stays a plain
/// [ApiException] with the server's own message.
class PhoneLinkException extends ApiException {
  PhoneLinkException(int status, {this.path = '', this.detail = ''})
      : super(status, 'not available over the phone link');

  final String path;

  /// What the server said, for logs.
  final String detail;
}

/// HttpClient that trusts exactly one certificate: the one whose sha256 is
/// [fp]. Same check as ApiClient: no trusted roots, so every certificate
/// (even a CA-signed one) goes through the pin callback.
HttpClient pinnedHttpClient(String fp) =>
    HttpClient(context: SecurityContext(withTrustedRoots: false))
      ..connectionTimeout = kChatConnectTimeout
      // The PC's LAN listener drops idle sockets at 15 s. Reusing a connection
      // the PC just closed makes the next POST die with ECONNRESET (errno 104),
      // so pooled connections must be retired well before that.
      ..idleTimeout = const Duration(seconds: 4)
      ..badCertificateCallback = (X509Certificate cert, String host, int port) =>
          certMatchesFp(cert.der, fp);

class ChatInfo {
  const ChatInfo({
    required this.id,
    this.title = '',
    this.busy = false,
    this.messages = 0,
  });

  factory ChatInfo.fromJson(Map<String, dynamic> j) => ChatInfo(
        id: jStr(j['id']).isEmpty ? 'main' : jStr(j['id']),
        title: jStr(j['title']),
        busy: j['busy'] == true,
        messages: jInt(j['messages']),
      );

  final String id;
  final String title;
  final bool busy;
  final int messages;

  String get label => title.trim().isEmpty ? id : title.trim();
}

List<ChatInfo> parseChats(Object? raw) {
  if (raw is! List) return const [];
  return [
    for (final c in raw)
      if (c is Map)
        ChatInfo.fromJson(Map<String, dynamic>.from(c))
      else if (c is String)
        ChatInfo(id: c),
  ];
}

/// GET /api/history: the replay rows plus the stream position to resume from.
class HistorySnapshot {
  const HistorySnapshot({
    this.rows = const [],
    this.seq,
    this.liveText = '',
    this.liveReasoning = '',
    this.workers = const [],
  });

  factory HistorySnapshot.fromJson(Map<String, dynamic> j) {
    final raw = j['rows'];
    final live = j['live'];
    final seq = jStr(j['seq']);
    return HistorySnapshot(
      rows: [
        if (raw is List)
          for (final r in raw)
            if (r is Map) Map<String, dynamic>.from(r),
      ],
      seq: seq.isEmpty ? null : seq,
      liveText: live is Map ? jStr(live['text']) : '',
      liveReasoning: live is Map ? jStr(live['reasoning']) : '',
      workers: _mapList(j['workers']),
    );
  }

  final List<Map<String, dynamic>> rows;

  /// `epoch:seq` taken before the rows were read: stream from here.
  final String? seq;

  /// The step in flight when the snapshot was taken.
  final String liveText;
  final String liveReasoning;

  /// The saved worker log: {seq, after, ev, d} per worker-stamped event.
  final List<Map<String, dynamic>> workers;
}

/// GET /api/state (the parts this client shows). `busy` is the truth.
class ChatServerState {
  const ChatServerState({
    this.busy = false,
    this.model = '',
    this.chats = const [],
    this.ctx = 0,
    this.numCtx = 0,
    this.session = '',
    this.root = '',
    this.safety = '',
    this.planMode = false,
    this.servedBy = '',
    this.modelOverride = false,
    this.profile = '',
    this.swarm = false,
    this.batches,
    this.think,
    this.thinkEffective = '',
  });

  factory ChatServerState.fromJson(Map<String, dynamic> j) {
    final stats = j['stats'];
    final total = stats is Map ? stats['total'] : null;
    return ChatServerState(
      busy: j['busy'] == true,
      model: jStr(j['model']),
      chats: parseChats(j['chats']),
      ctx: total is Map ? jInt(total['ctx']) : 0,
      numCtx: total is Map ? jInt(total['num_ctx']) : 0,
      session: jStr(j['session']),
      root: jStr(j['root']),
      safety: jStr(j['safety']),
      planMode: j['plan_mode'] == true,
      servedBy: jStr(j['served_by']),
      modelOverride: j['model_override'] == true,
      profile: jStr(j['profile']),
      swarm: j['swarm'] == true,
      batches: j['batches'],
      think: j.containsKey('think') ? jStr(j['think']) : null,
      thinkEffective: jStr(j['think_effective']),
    );
  }

  final bool busy;
  final String model;
  final List<ChatInfo> chats;
  final int ctx;
  final int numCtx;

  /// The chat this reply is about ('' on older servers).
  final String session;

  /// The PC's open folder.
  final String root;
  final String safety;
  final bool planMode;

  /// The model that really answered, when it differs from [model].
  final String servedBy;
  final bool modelOverride;
  final String profile;
  final bool swarm;

  /// Running batches as sent: a list, or a map keyed by batch id.
  final Object? batches;

  /// This chat's thinking level (see [thinkLevels]); null from a server
  /// without the setting.
  final String? think;

  /// What [think] resolves to right now ('auto' -> a real level).
  final String thinkEffective;
}

/// Thinking levels of GET/POST /api/chat/(id)/think and /api/config 'think'.
const List<String> thinkLevels = ['auto', 'off', 'low', 'medium', 'high', 'max'];

/// Short label of a level: 'medium' reads 'mid'.
String thinkLabel(String level) => level == 'medium' ? 'mid' : level;

/// GET/POST /api/chat/(id)/think reply: {ok, level, effective, default}.
class ThinkInfo {
  const ThinkInfo({this.level = '', this.effective = '', this.projectDefault = ''});

  factory ThinkInfo.fromJson(Map<String, dynamic> j) => ThinkInfo(
        level: jStr(j['level']),
        effective: jStr(j['effective']),
        projectDefault: jStr(j['default']),
      );

  final String level;
  final String effective;
  final String projectDefault;
}

/// POST /api/run reply.
class RunResult {
  const RunResult({this.queued = false, this.slash = false});

  factory RunResult.fromJson(Map<String, dynamic> j) => RunResult(
        // `started: true` means the slot freed up and the run began: not queued.
        queued: j['inbox'] != null && j['started'] != true,
        slash: j['slash'] == true,
      );

  /// The chat was busy: the text was parked in the running agent's inbox.
  final bool queued;

  /// A slash command (no model run, no echo).
  final bool slash;
}

List<Map<String, dynamic>> _mapList(Object? v) => [
      if (v is List)
        for (final e in v)
          if (e is Map) Map<String, dynamic>.from(e),
    ];

List<String> _strList(Object? v) => [
      if (v is List)
        for (final e in v)
          if (jStr(e).isNotEmpty) jStr(e),
    ];

int? _intOrNull(Object? v) => v is num ? v.toInt() : null;

/// One row of GET /api/folders: a folder the phone may switch to.
class FolderInfo {
  const FolderInfo({
    required this.path,
    this.name = '',
    this.source = '',
    this.current = false,
  });

  factory FolderInfo.fromJson(Map<String, dynamic> j) => FolderInfo(
        path: jStr(j['path']),
        name: jStr(j['name']),
        source: jStr(j['source']),
        current: j['current'] == true,
      );

  final String path;
  final String name;

  /// home (the paired server's own), running, config or recent.
  final String source;
  final bool current;

  /// A GodGPT runs there now; the others are started on demand.
  bool get open => source == 'home' || source == 'running';

  String get label => name.isEmpty ? path : name;
}

/// One row of GET /api/sessions: a saved conversation.
class SessionInfo {
  const SessionInfo({
    required this.name,
    this.title = '',
    this.last = '',
    this.mtime = 0,
    this.messages = 0,
    this.bytes = 0,
    this.current = false,
  });

  factory SessionInfo.fromJson(Map<String, dynamic> j) => SessionInfo(
        name: jStr(j['name']),
        title: jStr(j['title']),
        last: jStr(j['last']),
        mtime: jInt(j['mtime']),
        messages: jInt(j['messages']),
        bytes: jInt(j['bytes']),
        current: j['current'] == true,
      );

  /// File name: the key for open and delete.
  final String name;
  final String title;

  /// The last user message, shortened.
  final String last;

  /// Epoch seconds.
  final int mtime;
  final int messages;
  final int bytes;

  /// The live conversation, not an archive.
  final bool current;
}

/// One background job (GET /api/jobs and the SSE `job` event).
class JobInfo {
  const JobInfo({
    this.id = 0,
    this.kind = '',
    this.label = '',
    this.status = '',
    this.started,
    this.ended,
    this.exit,
  });

  factory JobInfo.fromJson(Map<String, dynamic> j) => JobInfo(
        id: jInt(j['id']),
        kind: jStr(j['kind']),
        label: jStr(j['label']),
        status: jStr(j['status']),
        started: _intOrNull(j['started']),
        ended: _intOrNull(j['ended']),
        exit: _intOrNull(j['exit']),
      );

  final int id;
  final String kind;
  final String label;

  /// 'running', 'done', 'error' or 'stopped'.
  final String status;

  /// Epoch seconds; null when unknown.
  final int? started;
  final int? ended;
  final int? exit;

  bool get running => status == 'running';
}

/// One hub record of GET /api/agents (the main agent included).
class AgentRow {
  const AgentRow({
    this.id = '',
    this.parent = '',
    this.role = '',
    this.job = '',
    this.label = '',
    this.status = '',
    this.steps = 0,
    this.toolCalls = 0,
    this.tokens = 0,
    this.ctxTokens = 0,
    this.hasTranscript = false,
    this.chat = '',
    this.json = const {},
  });

  factory AgentRow.fromJson(Map<String, dynamic> j) => AgentRow(
        id: jStr(j['id']),
        parent: jStr(j['parent']),
        role: jStr(j['role']),
        job: jStr(j['job']),
        label: jStr(j['label']),
        status: jStr(j['status']),
        steps: jInt(j['steps']),
        toolCalls: jInt(j['tool_calls']),
        tokens: jInt(j['tokens']),
        ctxTokens: jInt(j['ctx_tokens']),
        hasTranscript: j['has_transcript'] == true,
        chat: jStr(j['chat']),
        json: j,
      );

  /// Text because the main agent's id need not be a number; see [workerId].
  final String id;
  final String parent;

  /// 'main' or 'worker'.
  final String role;

  /// The worker's job title (researcher, builder, ...).
  final String job;
  final String label;

  /// 'idle', 'running', 'done', 'limit', 'error' or 'stopped'.
  final String status;
  final int steps;
  final int toolCalls;
  final int tokens;
  final int ctxTokens;
  final bool hasTranscript;

  /// Owning chat; only set by `agents('all')`.
  final String chat;

  /// The record as sent.
  final Map<String, dynamic> json;

  bool get isWorker => role == 'worker';

  /// Numeric id for WorkerState.id (0 when it is not a number).
  int get workerId => jInt(id);
}

/// GET/POST /api/chat/(id)/model: what one chat talks to. Never a key.
class ChatModelInfo {
  const ChatModelInfo(this.json);

  /// The reply as sent.
  final Map<String, dynamic> json;

  String get session => jStr(json['session']);

  /// This chat does not follow the project default.
  bool get isOverride => json['override'] == true;
  String get profile => jStr(json['profile']);
  String get provider => jStr(json['provider']);
  String get baseUrl => jStr(json['base_url']);
  String get model => jStr(json['model']);
  int get context => jInt(json['context']);
  String get note => jStr(json['note']);

  /// The project default: {provider, base_url, model}.
  Map<String, dynamic> get projectDefault {
    final d = json['default'];
    return d is Map ? Map<String, dynamic>.from(d) : const {};
  }
}

/// POST /api/models reply.
class ModelList {
  const ModelList({
    this.models = const [],
    this.detail = const [],
    this.url = '',
  });

  factory ModelList.fromJson(Map<String, dynamic> j) => ModelList(
        models: _strList(j['models']),
        detail: _mapList(j['detail']),
        url: jStr(j['url']),
      );

  final List<String> models;

  /// Free pool only: {id, label, ready, reason, cooling_s, models}.
  final List<Map<String, dynamic>> detail;
  final String url;
}

/// One row of GET /api/mcp and of the SSE `mcp` event.
class McpServer {
  const McpServer({
    required this.name,
    this.enabled = true,
    this.running = false,
    this.pid,
    this.tools = 0,
    this.toolNames = const [],
    this.calls = 0,
    this.failures = 0,
    this.lastError = '',
    this.stderrTail = '',
  });

  factory McpServer.fromJson(Map<String, dynamic> j) => McpServer(
        name: jStr(j['name']),
        enabled: j['enabled'] != false,
        running: j['running'] == true,
        pid: _intOrNull(j['pid']),
        tools: jInt(j['tools']),
        toolNames: _strList(j['tool_names']),
        calls: jInt(j['calls']),
        failures: jInt(j['failures']),
        lastError: jStr(j['last_error']),
        stderrTail: jStr(j['stderr_tail']),
      );

  final String name;
  final bool enabled;
  final bool running;
  final int? pid;

  /// Number of tools.
  final int tools;
  final List<String> toolNames;
  final int calls;
  final int failures;
  final String lastError;
  final String stderrTail;
}

List<McpServer> parseMcpServers(Object? raw) =>
    [for (final m in _mapList(raw)) McpServer.fromJson(m)];

/// An open `text/event-stream` response. [close] drops the connection.
class SseConnection {
  SseConnection(this.body, {this._onClose});

  final Stream<List<int>> body;
  final void Function()? _onClose;
  bool _closed = false;

  void close() {
    if (_closed) return;
    _closed = true;
    _onClose?.call();
  }
}

/// JSON + SSE client for the PC's chat API (the endpoints the /m page uses).
///
/// Every request carries `Authorization: Bearer <device token>` and no Origin
/// header (the server treats Origin-less POSTs as a native client). The first
/// 401 marks the PC unpaired, like the WebView did.
class ChatApi {
  ChatApi({
    required this._base,
    required this._token,
    required HttpClientFactory clientFactory,
    this._onUnauthorized,
    this.requestTimeout = kChatRequestTimeout,
    this.connectTimeout = kChatConnectTimeout,
    this.uploadTimeout = kChatUploadTimeout,
    this.downloadTimeout = kChatDownloadTimeout,
  }) : _factory = clientFactory;

  /// Production client: https only, pinned to the fingerprint saved at
  /// pairing. Throws [InsecurePcException] before any connection otherwise.
  factory ChatApi.forPc(PairedPc pc) {
    if (pc.unpaired) {
      throw const InsecurePcException(
          'This PC no longer accepts this phone. Pair it again.');
    }
    if (!pc.isHttps || !isPinFp(normalizeFp(pc.fp))) {
      throw const InsecurePcException(
          'Refusing to contact the PC: not HTTPS with a pinned certificate. '
          'Re-pair it.');
    }
    final fp = pc.fp;
    return ChatApi(
      // Read ip/port on every request: discovery may move a paired PC.
      base: () => Uri(scheme: 'https', host: pc.ip, port: pc.port),
      token: () => pc.token,
      clientFactory: () => pinnedHttpClient(fp),
      onUnauthorized: () => PcStore.instance.markUnpaired(pc.id),
    );
  }

  final Uri Function() _base;
  final String Function() _token;
  final HttpClientFactory _factory;
  final Future<void> Function()? _onUnauthorized;
  final Duration requestTimeout;
  final Duration connectTimeout;

  /// For messages with media.
  final Duration uploadTimeout;

  /// For the body of [history].
  final Duration downloadTimeout;

  HttpClient? _http;
  int _downloads = 0;
  final Set<HttpClient> _streams = {};
  bool _closed = false;
  bool _unauthorizedSent = false;

  Uri uri(String path, [Map<String, String>? query]) {
    final b = _base();
    return Uri(
      scheme: b.scheme,
      host: b.host,
      port: b.port,
      path: path,
      queryParameters: (query == null || query.isEmpty) ? null : query,
    );
  }

  // ------------------------------------------------------------ endpoints

  Future<ChatServerState> state(String session) async =>
      ChatServerState.fromJson(
          await _json('GET', '/api/state', query: {'session': session}));

  /// A newer call replaces one still loading. Throws [SlowDownloadException]
  /// when the reply began but did not arrive in time.
  Future<HistorySnapshot> history(String session) async =>
      HistorySnapshot.fromJson(await _json('GET', '/api/history',
          query: {'session': session}, download: true));

  Future<List<ChatInfo>> chats() async =>
      parseChats((await _json('GET', '/api/chats'))['chats']);

  /// POST /api/chat/new; 409 when the PC has too many chats open.
  Future<String> newChat() async {
    final j = await _json('POST', '/api/chat/new', body: <String, dynamic>{});
    final id = jStr(j['id']);
    if (id.isEmpty) throw ApiException(502, 'the PC did not return a chat id');
    return id;
  }

  Future<void> closeChat(String id) async {
    await _json('POST', '/api/chat/close', body: {'id': id});
  }

  Map<String, dynamic> _message(
          String session, String text, bool? swarm, List<OutMedia> media) =>
      {
        'text': text,
        'session': session,
        'swarm': ?swarm,
        if (media.isNotEmpty)
          'media': [
            for (final m in media)
              {'name': m.name, 'mime': m.mime, 'data': m.dataB64},
          ],
      };

  /// Fails fast before any connection when the projected JSON body (base64 is
  /// ~4/3 of raw, plus slack) would exceed the PC's 64 MB POST cap. Cheap:
  /// no base64 encoding just to measure.
  void _checkUploadSize(List<OutMedia> media) {
    if (media.isEmpty) return;
    var raw = 0;
    for (final m in media) {
      raw += m.data.length;
    }
    final projected = raw * 4 ~/ 3 + 1024 * 1024; // +1 MB slack for JSON
    if (projected > 60000000) {
      final mb = (projected / (1024 * 1024)).round();
      throw ApiException(
          413,
          'Attachments too large (~$mb MB) - the PC accepts at most 64 MB '
          'per message; send fewer screenshots.');
    }
  }

  /// Starts a run. 409: busy, and the message has media or is a slash command
  /// (plain text is queued instead, see [RunResult.queued]).
  Future<RunResult> run(String session, String text,
      {bool? swarm, List<OutMedia> media = const []}) async {
    _checkUploadSize(media);
    return RunResult.fromJson(await _json('POST', '/api/run',
        body: _message(session, text, swarm, media),
        timeout: media.isEmpty ? null : uploadTimeout));
  }

  /// Interrupts the running agent with [text]. True when it was steered, false
  /// when the chat was idle and the text started a normal run.
  Future<bool> steer(String session, String text,
      {bool? swarm, List<OutMedia> media = const []}) async {
    _checkUploadSize(media);
    final j = await _json('POST', '/api/steer',
        body: _message(session, text, swarm, media),
        timeout: media.isEmpty ? null : uploadTimeout);
    return j['steered'] == true;
  }

  /// Stores this chat's swarm switch and returns the value the PC kept.
  Future<bool> setSwarm(String session, bool on) async {
    final j = await _json('POST', '/api/swarm',
        body: {'session': session, 'swarm': on});
    return j['swarm'] == true;
  }

  // Folders (one GodGPT server per folder on the PC).

  Future<List<FolderInfo>> folders() async {
    final j = await _json('GET', '/api/folders');
    return [
      for (final m in _mapList(j['folders']))
        if (jStr(m['path']).isNotEmpty) FolderInfo.fromJson(m),
    ];
  }

  /// Switches this phone to [path] and returns the folder the PC accepted.
  /// It may still be starting: poll [state] until its root matches.
  Future<String> switchFolder(String path) async {
    final j = await _json('POST', '/api/folder', body: {'path': path});
    final root = jStr(j['root']);
    return root.isEmpty ? path : root;
  }

  // Saved conversations of one chat.

  Future<List<SessionInfo>> sessions(String session) async {
    final j = await _json('GET', '/api/sessions', query: {'session': session});
    return [for (final m in _mapList(j['sessions'])) SessionInfo.fromJson(m)];
  }

  /// Archives the current conversation and starts an empty one. 409: busy.
  Future<void> sessionNew(String session) async {
    await _json('POST', '/api/session/new', body: {'session': session});
  }

  /// Reopens a saved conversation in this chat. 409: busy.
  Future<void> sessionOpen(String session, String name) async {
    await _json('POST', '/api/session/open',
        body: {'session': session, 'name': name});
  }

  Future<void> sessionDelete(String session, String name) async {
    await _json('POST', '/api/session/delete',
        body: {'session': session, 'name': name});
  }

  // Background jobs and workers.

  Future<List<JobInfo>> jobs(String session) async {
    final j = await _json('GET', '/api/jobs', query: {'session': session});
    return [for (final m in _mapList(j['jobs'])) JobInfo.fromJson(m)];
  }

  /// The job's whole kept output, after a one-line header from the PC.
  Future<String> jobOutput(String session, int id) async {
    final j = await _json('GET', '/api/jobs/output',
        query: {'session': session, 'id': '$id'});
    return jStr(j['text']);
  }

  /// 409: the job is not running any more.
  Future<void> killJob(String session, int id) async {
    await _json('POST', '/api/jobs/kill', body: {'session': session, 'id': id});
  }

  /// Moves a running run_command or task call to the background.
  Future<void> toolToBackground(String session, String toolId) async {
    await _json('POST', '/api/tool/bg',
        body: {'session': session, 'id': toolId});
  }

  /// The chat's agent records; [session] 'all' gives every chat's.
  Future<List<AgentRow>> agents(String session) async {
    final j = await _json('GET', '/api/agents', query: {'session': session});
    return [for (final m in _mapList(j['agents'])) AgentRow.fromJson(m)];
  }

  // Media.

  /// Bytes of a kept image, through the pinned client (Image.network cannot
  /// check the pin). Takes the server's path (`/api/image/x.png?session=main`)
  /// or the same as a full URL on this PC. Other hosts are refused, so the
  /// device token never leaves the PC link.
  Future<Uint8List> imageBytes(String urlOrPath) async {
    final base = _base();
    final Uri target;
    try {
      target = base.resolve(urlOrPath);
    } on FormatException {
      throw ApiException(400, 'bad image address');
    }
    if (target.scheme != base.scheme ||
        target.host != base.host ||
        target.port != base.port ||
        !target.path.startsWith('/api/image/')) {
      throw ApiException(400, 'not an image kept on this PC');
    }
    final (status, bytes) =
        await _send('GET', target, accept: 'image/*', timeout: uploadTimeout);
    if (status >= 400) await _throwFor(status, target.path, _text(bytes));
    return bytes;
  }

  // Models and settings.

  static String _chatModelPath(String id) =>
      '/api/chat/${Uri.encodeComponent(id)}/model';

  Future<ChatModelInfo> chatModel(String id) async =>
      ChatModelInfo(await _json('GET', _chatModelPath(id)));

  /// [body]: {profile, model?}, {provider, base_url?, model} or {reset: true}.
  /// 409: the chat is running.
  Future<ChatModelInfo> setChatModel(
          String id, Map<String, dynamic> body) async =>
      ChatModelInfo(await _json('POST', _chatModelPath(id), body: body));

  static String _chatThinkPath(String id) =>
      '/api/chat/${Uri.encodeComponent(id)}/think';

  /// 404 from an older server: the setting does not exist there.
  Future<ThinkInfo> chatThink(String id) async =>
      ThinkInfo.fromJson(await _json('GET', _chatThinkPath(id)));

  /// [level]: one of [thinkLevels]; 400 on anything else. Never 409.
  Future<ThinkInfo> setChatThink(String id, String level) async =>
      ThinkInfo.fromJson(
          await _json('POST', _chatThinkPath(id), body: {'level': level}));

  Future<Map<String, dynamic>> config() => _json('GET', '/api/config');

  /// Returns the new config plus `updated`, `written` and maybe
  /// `persist_error`.
  Future<Map<String, dynamic>> saveConfig(Map<String, dynamic> body) =>
      _json('POST', '/api/config', body: body);

  /// Sets the project up from a saved profile; returns the new config.
  Future<Map<String, dynamic>> useProfile(String name) =>
      _json('POST', '/api/profiles', body: {'action': 'use', 'name': name});

  /// The models an endpoint serves. A failed listing (200 with `ok: false`)
  /// throws an [ApiException] with status 502.
  Future<ModelList> listModels(
          {required String provider,
          String baseUrl = '',
          String? apiKey,
          String? preset,
          String? accountId}) async =>
      ModelList.fromJson(_okOrThrow(await _json('POST', '/api/models', body: {
        'provider': provider,
        'base_url': baseUrl,
        if (apiKey != null && apiKey.isNotEmpty) 'api_key': apiKey,
        if (preset != null && preset.isNotEmpty) 'preset': preset,
        if (accountId != null && accountId.isNotEmpty) 'account_id': accountId,
      })));

  /// The free provider presets (never a key).
  Future<List<Map<String, dynamic>>> providers() async =>
      _mapList((await _json('GET', '/api/providers'))['presets']);

  /// Live model ids of one free preset. Throws when the listing failed.
  Future<List<String>> freeModels(String preset) async {
    final j = await _json('GET', '/api/free/models', query: {'preset': preset});
    final models = _strList(j['models']);
    final error = jStr(j['error']);
    if (models.isEmpty && error.isNotEmpty) throw ApiException(502, error);
    return models;
  }

  /// Creates one profile per item {id, api_key?, model?, account_id?, name?}.
  /// Throws when any item was refused; the others are still created.
  Future<void> saveProviderProfiles(List<Map<String, dynamic>> items) async {
    final j = await _json('POST', '/api/providers/profiles',
        body: {'items': items});
    final errors = _strList(j['errors']);
    if (errors.isNotEmpty) throw ApiException(400, errors.join('; '));
  }

  Future<List<McpServer>> mcp() async =>
      parseMcpServers((await _json('GET', '/api/mcp'))['servers']);

  /// Restarts one MCP server and returns every server's new row.
  Future<List<McpServer>> restartMcp(String name) async =>
      parseMcpServers(_okOrThrow(await _json('POST', '/api/mcp/restart',
          body: {'name': name}, timeout: uploadTimeout))['servers']);

  /// Returns false when the chat was already idle.
  Future<bool> stop(String session) async {
    final j = await _json('POST', '/api/stop', body: {'session': session});
    return j['idle'] != true;
  }

  /// [decision]: 'yes', 'all' (always) or 'no'. 409: already closed.
  Future<void> approve(String session, int id, String decision) async {
    await _json('POST', '/api/approve',
        body: {'id': id, 'decision': decision, 'session': session});
  }

  /// Answers an ask_user prompt. 409: already closed.
  Future<void> answer(String session, int id, String answer) async {
    await _json('POST', '/api/ask',
        body: {'id': id, 'answer': answer, 'session': session});
  }

  /// One whole tool call: {args, result, len, done}.
  Future<Map<String, dynamic>> toolCall(String session, String id,
          {Object? mi}) =>
      _json('GET', '/api/toolcall', query: {
        'session': session,
        'id': id,
        if (mi != null) 'mi': '$mi',
      });

  /// Full tool result (history keeps 160 chars, live events 400).
  Future<String> toolCallFull(String session, String id, {Object? mi}) async {
    final j = await _json('GET', '/api/toolcall', query: {
      'session': session,
      'id': id,
      if (mi != null) 'mi': '$mi',
    });
    final result = j['result'];
    if (result is String) return result;
    return const JsonEncoder.withIndent('  ').convert(j);
  }

  /// Opens `GET /api/events` (SSE). [since] (`epoch:seq`) is sent both as
  /// `?since=` and as `Last-Event-ID`. The caller must close the connection.
  Future<SseConnection> openEvents(String session, {String? since}) async {
    final tok = _requireToken();
    final client = _factory();
    _streams.add(client);
    void closeClient() {
      _streams.remove(client);
      client.close(force: true);
    }

    try {
      final from = since ?? '';
      final resume = from.isNotEmpty;
      final req = await client
          .getUrl(uri('/api/events',
              {'session': session, if (resume) 'since': from}))
          .timeout(connectTimeout);
      req.headers.set(HttpHeaders.acceptHeader, 'text/event-stream');
      req.headers.set(HttpHeaders.cacheControlHeader, 'no-cache');
      if (resume) req.headers.set('Last-Event-ID', from);
      _authorize(req, tok);
      final res = await req.close().timeout(connectTimeout);
      if (res.statusCode != 200) {
        final text = await res
            .transform(const Utf8Decoder(allowMalformed: true))
            .join()
            .timeout(connectTimeout, onTimeout: () => '');
        if (res.statusCode == 401) await _unauthorized();
        throw ApiException(res.statusCode, _errorOf(decodeJsonMap(text), text));
      }
      return SseConnection(res, onClose: closeClient);
    } catch (_) {
      closeClient();
      rethrow;
    }
  }

  /// Closes the JSON client and every open event stream.
  void close() {
    _closed = true;
    _http?.close(force: true);
    _http = null;
    for (final c in _streams.toList()) {
      c.close(force: true);
    }
    _streams.clear();
  }

  // ------------------------------------------------------------ internals

  String _requireToken() {
    if (_closed) throw StateError('ChatApi is closed');
    final t = _token();
    if (t.isEmpty) {
      throw ApiException(401, 'This phone is not paired with the PC any more.');
    }
    return t;
  }

  void _authorize(HttpClientRequest req, String token) {
    req.headers.set(HttpHeaders.authorizationHeader, 'Bearer $token');
    // No Origin on purpose: an Origin-less POST passes the CSRF gate as a
    // native client.
    req.headers.removeAll('origin');
  }

  Future<void> _unauthorized() async {
    if (_unauthorizedSent) return;
    _unauthorizedSent = true;
    final cb = _onUnauthorized;
    if (cb == null) return;
    try {
      await cb();
    } catch (e) {
      debugPrint('ChatApi: marking the PC unpaired failed: $e');
    }
  }

  static String _errorOf(Map<String, dynamic> j, String text) {
    final e = jStr(j['error']);
    if (e.isNotEmpty) return e;
    final t = text.trim();
    return t.length > 200 ? t.substring(0, 200) : t;
  }

  static String _text(List<int> bytes) =>
      utf8.decode(bytes, allowMalformed: true);

  /// Some routes answer 200 with `ok: false` and an error.
  static Map<String, dynamic> _okOrThrow(Map<String, dynamic> j) {
    if (j['ok'] == false) {
      final e = jStr(j['error']);
      throw ApiException(502, e.isEmpty ? 'the PC reported a failure' : e);
    }
    return j;
  }

  /// One request with a fully read reply.
  Future<(int, Uint8List)> _send(String method, Uri target,
      {Object? body,
      String accept = 'application/json',
      Duration? timeout}) {
    final tok = _requireToken();
    final client = _http ??= _factory();
    Future<(int, Uint8List)> go() async {
      final req = await client.openUrl(method, target);
      req.headers.set(HttpHeaders.acceptHeader, accept);
      _authorize(req, tok);
      if (body != null) {
        final bytes = utf8.encode(jsonEncode(body));
        req.headers.contentType = ContentType.json;
        req.contentLength = bytes.length;
        req.add(bytes);
      }
      final res = await req.close();
      final out = BytesBuilder(copy: false);
      await for (final chunk in res) {
        out.add(chunk);
      }
      return (res.statusCode, out.takeBytes());
    }

    return go().timeout(timeout ?? requestTimeout);
  }

  /// GET for a large reply: may take [downloadTimeout] while data keeps
  /// coming. Giving up drops the connection, so it does not load on unseen.
  Future<(int, Uint8List)> _download(Uri target) async {
    final id = ++_downloads;
    final tok = _requireToken();
    final client = _http ??= _factory();
    final req = await client.openUrl('GET', target).timeout(requestTimeout);
    req.headers.set(HttpHeaders.acceptHeader, 'application/json');
    _authorize(req, tok);
    final HttpClientResponse res;
    try {
      res = await req.close().timeout(requestTimeout);
    } on TimeoutException {
      req.abort();
      rethrow;
    }
    final clock = Stopwatch()..start();
    final out = BytesBuilder(copy: false);
    try {
      // Leaving the loop early cancels the reply and closes its socket.
      await for (final chunk in res.timeout(requestTimeout)) {
        out.add(chunk);
        if (id != _downloads) {
          throw const HttpException('replaced by a newer load');
        }
        if (clock.elapsed > downloadTimeout) {
          throw TimeoutException('too slow', downloadTimeout);
        }
      }
    } on TimeoutException {
      throw SlowDownloadException(out.length, clock.elapsed);
    }
    return (res.statusCode, out.takeBytes());
  }

  /// Turns an error status into the exception the UI shows.
  Future<Never> _throwFor(int status, String path, String text) async {
    final error = _errorOf(decodeJsonMap(text), text);
    final low = error.toLowerCase();
    if (status == 401) {
      await _unauthorized();
    } else if (status == 403 ||
        (status == 404 &&
            (low.isEmpty ||
                low == 'not found' ||
                low.startsWith('no such path')))) {
      throw PhoneLinkException(status, path: path, detail: error);
    }
    throw ApiException(status, error);
  }

  Future<Map<String, dynamic>> _json(String method, String path,
      {Map<String, String>? query,
      Object? body,
      Duration? timeout,
      bool download = false}) async {
    final target = uri(path, query);
    final (status, bytes) = await (download
        ? _download(target)
        : _send(method, target, body: body, timeout: timeout));
    final text = _text(bytes);
    if (status >= 400) await _throwFor(status, path, text);
    return decodeJsonMap(text);
  }
}
