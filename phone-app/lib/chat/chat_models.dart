import 'dart:convert';

/// String from a JSON value ('' for null).
String jStr(Object? v) => v == null ? '' : (v is String ? v : '$v');

/// Int from a JSON value (0 when missing or not a number).
int jInt(Object? v) {
  if (v is num) return v.toInt();
  if (v is String) return int.tryParse(v) ?? 0;
  return 0;
}

/// jsonDecode that returns null instead of throwing on bad JSON.
Object? tryJson(String text) {
  try {
    return jsonDecode(text);
  } on FormatException {
    return null;
  }
}

/// Decodes a JSON object. Empty, invalid or non-object text gives {}.
Map<String, dynamic> decodeJsonMap(String text) {
  if (text.trim().isEmpty) return <String, dynamic>{};
  final v = tryJson(text);
  return v is Map ? Map<String, dynamic>.from(v) : <String, dynamic>{};
}

int _nextKey = 0;

/// One transcript row. Mutable on purpose: live events patch rows in place.
sealed class ChatItem {
  ChatItem() : key = ++_nextKey;

  /// Stable id for widget keys.
  final int key;
}

class ChatImage {
  ChatImage({this.name, this.url, this.dataUrl});
  final String? name;
  final String? url;
  final String? dataUrl;
}

/// User sent message row.
class UserItem extends ChatItem {
  UserItem(this.text,
      {this.images = const [], this.local = false, this.queued = false});
  final String text;

  /// Images attached to this user message (from read_image or paste).
  final List<ChatImage> images;
  /// Sent from this phone and not yet echoed by the server.
  bool local;
  /// Set when the message is queued for the running agent.
  bool queued;

  /// Why sending failed.
  String? error;
}

/// One model call's figures (SSE `speed`, llm.py speed_of). 0 = not reported.
class SpeedInfo {
  const SpeedInfo({
    this.genTps = 0,
    this.genN = 0,
    this.genMs = 0,
    this.promptTps = 0,
    this.promptN = 0,
    this.promptMs = 0,
    this.cached = 0,
    this.ttftMs = 0,
    this.totalMs = 0,
    this.source = '',
  });

  factory SpeedInfo.fromJson(Map<String, dynamic> j) => SpeedInfo(
        genTps: _dbl(j['gen_tps']),
        genN: jInt(j['gen_n']),
        genMs: jInt(j['gen_ms']),
        promptTps: _dbl(j['prompt_tps']),
        promptN: jInt(j['prompt_n']),
        promptMs: jInt(j['prompt_ms']),
        cached: jInt(j['cached']),
        ttftMs: jInt(j['ttft_ms']),
        totalMs: jInt(j['total_ms']),
        source: jStr(j['source']),
      );

  final double genTps;
  final int genN;
  final int genMs;
  final double promptTps;
  final int promptN;
  final int promptMs;

  /// Prompt tokens served from the cache.
  final int cached;
  final int ttftMs;
  final int totalMs;

  /// 'server' (measured by the model server) or 'client' (wall clock).
  final String source;
}

double _dbl(Object? v) => v is num ? v.toDouble() : 0;

class AssistantItem extends ChatItem {
  AssistantItem({
    this.text = '',
    this.reasoning = '',
    this.streaming = false,
    this.model = '',
    this.speed,
    this.thoughtMs = 0,
  });
  String text;
  String reasoning;
  bool streaming;
  String model;

  /// Null until the call's `speed` event arrives.
  SpeedInfo? speed;
  int thoughtMs;
  String stats = '';

  /// Worker messages: how many characters the PC left out of [text].
  int missing = 0;
}

class ToolItem extends ChatItem {
  ToolItem({
    required this.name,
    this.id,
    this.args,
    this.result = '',
    this.ok,
    this.running = false,
    this.len = 0,
    this.mi,
    this.startedAt,
    this.tail,
    this.fullArgs,
    this.fullLen,
    this.fullDone,
    this.bgState,
    List<ChatImage>? shots,
  }) : shots = shots ?? [];
  String? id;
  final String name;
  final Object? args;
  String result;
  bool? ok;
  bool running;
  int len;

  /// History message index: tells apart calls that share an id.
  final Object? mi;

  /// Live output of the running call (SSE tool_output), tail only.
  String output = '';

  /// The card is open.
  bool expanded = false;

  /// The whole result is being fetched.
  bool loadingFull = false;

  /// The whole result once fetched (GET /api/toolcall).
  String? full;

  /// When the call started, in epoch seconds.
  int? startedAt;

  /// Last lines of output shown on the running card.
  String? tail;

  /// Whole arguments once fetched.
  Object? fullArgs;

  /// Length of the whole result once fetched.
  int? fullLen;

  /// False when the fetched call had not finished yet.
  bool? fullDone;

  /// Background button: null or 'idle' (offered), 'sending', 'done'.
  String? bgState;

  /// Media attached to this tool call (read_image rows). Growable.
  final List<ChatImage> shots;

  String get argsSummary => summarizeArgs(args);

  /// The preview is shorter than the real result and it can be fetched.
  bool get truncated => full == null && id != null && len > result.length;
}

enum NoteKind { info, error, media, diff }

/// A line that is not part of the conversation: a notice or an error.
class NoteItem extends ChatItem {
  NoteItem(this.kind, this.text, {this.body = ''});
  final NoteKind kind;
  final String text;

  /// Diff text or data URL, by [kind].
  final String body;
}

/// One step of the agent's plan (SSE `plan`).
class TodoEntry {
  const TodoEntry(this.content, this.status);
  final String content;

  /// 'pending', 'doing' or 'done'.
  final String status;

  bool get done => status == 'done' || status == 'completed';
  bool get doing => status == 'doing' || status == 'in_progress';
}

/// A tool call whose arguments are still streaming (SSE `tool_draft`).
class DraftItem extends ChatItem {
  DraftItem(this.name, {this.args, this.chars = 0, this.id = '', this.index = 0});
  String name;

  /// The tail of the argument text (the event's `tail`).
  Object? args;

  /// Characters received so far.
  int chars;
  String id;

  /// Position among the calls of one reply.
  final int index;
}

/// One worker card. Mutable: live events patch it in place.
class WorkerState {
  WorkerState({
    this.id = 0,
    this.role = '',
    this.label = '',
    this.doing = '',
    this.status = '',
    this.depth = 0,
    List<ToolItem>? tools,
    List<ChatItem>? log,
    this.report = '',
    this.t0 = 0,
    this.batchTag = '',
    this.spawnKey = 0,
    this.homeKey = 0,
    this.endedAt = 0,
    String key = '',
  })  : log = log ?? <ChatItem>[...?tools],
        key = key.isEmpty ? '$id' : key;

  /// Names this worker across history reloads, which rebuild this object: the
  /// server's uid, or the hub id until the uid is known.
  String key;
  final int id;
  String role;
  String label;
  String doing;

  /// '', 'starting' or 'running' while live; else 'done', 'timeout',
  /// 'stopped', 'error' or 'limit'.
  String status;
  int depth;

  /// What the worker wrote ([AssistantItem], `streaming` while deltas may still
  /// join it) and the tools it ran ([ToolItem]), in order. Growable.
  final List<ChatItem> log;

  /// The tool calls in [log]. A copy: add to [log].
  List<ToolItem> get tools => List.unmodifiable(log.whereType<ToolItem>());
  String report;

  /// How many characters the PC left out of [report].
  int reportMissing = 0;

  /// Start time in epoch milliseconds (0 when unknown).
  int t0;

  /// End time in epoch milliseconds (0 while live or when unknown).
  int endedAt;
  String batchTag;

  /// [ChatItem.key] of the row this worker's card belongs under, when the
  /// saved worker log tells it: 0 = unknown, -1 = above the first row.
  final int homeKey;

  /// [ChatItem.key] of the transcript's last row when this worker first
  /// appeared (0 = none). A worker with no `task` row to sit under (e.g. the
  /// post-run self-review) stays there instead of chasing the bottom.
  final int spawnKey;
}

/// One swarm batch. Mutable: `batch` events patch it in place.
class BatchInfo {
  BatchInfo({
    this.total = 0,
    this.done = 0,
    this.failed = 0,
    this.timeouts = 0,
    this.queued = 0,
    this.elapsedSec = 0,
    this.elapsedAtMs = 0,
    this.isFinal = false,
    this.finalAtMs = 0,
  });

  int total;
  int done;
  int failed;
  int timeouts;
  int queued;

  /// Seconds since the batch started, as of the last `batch` frame.
  int elapsedSec;

  /// Epoch milliseconds when [elapsedSec] arrived. The server only sends a
  /// frame when a worker starts or ends, so a live clock adds the time since.
  int elapsedAtMs;

  /// The batch clock now: frozen once final, ticking while live.
  int liveElapsedSec(int nowMs) => isFinal || elapsedAtMs <= 0
      ? elapsedSec
      : elapsedSec + ((nowMs - elapsedAtMs) ~/ 1000).clamp(0, 1 << 30);

  /// The batch is over. (`final` is a reserved word in Dart.)
  bool isFinal;

  /// Epoch milliseconds when the batch finished (0 while live).
  int finalAtMs;
}

/// SSE `prompt_progress`: how much of the prompt the model has read.
class PromptProgress {
  const PromptProgress({
    this.total = 0,
    this.cache = 0,
    this.processed = 0,
    this.timeMs = 0,
  });

  factory PromptProgress.fromJson(Map<String, dynamic> j) => PromptProgress(
        total: jInt(j['total']),
        cache: jInt(j['cache']),
        processed: jInt(j['processed']),
        timeMs: jInt(j['time_ms']),
      );

  final int total;

  /// Tokens that came from the cache.
  final int cache;

  /// Tokens read so far, the cached ones included.
  final int processed;
  final int timeMs;

  /// Tokens to read beyond the cache (at least 1).
  int get todo => total - cache > 1 ? total - cache : 1;

  /// Tokens read beyond the cache.
  int get got => processed > cache ? processed - cache : 0;

  /// 0..1.
  double get fraction => total <= 0 ? 0 : (got / todo).clamp(0.0, 1.0);

  /// Estimated time left, or null when it cannot be told yet.
  int? get etaMs => timeMs > 0 && got > 0 && got < todo
      ? (timeMs / got * (todo - got)).round()
      : null;
}

/// The model call in flight, counted from the stream.
class LiveCall {
  LiveCall({required this.t0Ms, this.firstTokenMs = 0, this.tokens = 0});

  /// Epoch milliseconds when the call started.
  final int t0Ms;

  /// Epoch milliseconds of the first token (0 before it).
  int firstTokenMs;

  /// Stream pieces received, about one token each.
  int tokens;

  /// Prompt processing time, or null before the first token.
  int? get ttftMs => firstTokenMs > 0 ? firstTokenMs - t0Ms : null;

  /// Tokens per second at [nowMs]; null in the first 0.4 s, when it is noise.
  double? tps(int nowMs) {
    final ms = nowMs - firstTokenMs;
    return firstTokenMs > 0 && ms > 400 ? tokens / (ms / 1000) : null;
  }
}

/// Summary of a completed run.
class RunSummaryItem extends ChatItem {
  RunSummaryItem({
    this.calls = 0,
    this.tools = 0,
    this.outTokens = 0,
    this.inTokens = 0,
    this.secs = 0,
    this.model = '',
    this.tps = 0,
  });

  /// Average generation speed over the run; 0 when not measured.
  final double tps;
  final int calls;
  final int tools;
  final int outTokens;
  final int inTokens;
  final int secs;
  final String model;
}

/// A diff view item (path, added/removed lines).
class DiffItem extends ChatItem {
  DiffItem({required this.path, required this.lines, required this.adds, required this.dels});
  final String path;
  final String lines; // unified diff text
  final int adds;
  final int dels;
}

/// A pending ask prompt (keeps closedReason instead of being deleted).
class PendingAsk {
  PendingAsk({
    required this.id,
    required this.question,
    this.options = const [],
    this.agent = '',
  });
  final int id;
  final String question;
  final List<String> options;
  final String agent;
  bool sending = false;
  /// If the ask was closed without an answer, the reason.
  String? closedReason;
}

/// A pending approval prompt (keeps closedReason instead of being deleted).
class PendingApproval {
  PendingApproval({
    required this.id,
    required this.name,
    this.args,
    this.diff = '',
    this.agent = '',
  });
  final int id;
  final String name;
  final Object? args;
  final String diff;
  final String agent;
  bool sending = false;
  /// If the approval was closed without a decision, the reason.
  String? closedReason;
}

/// Display name of a worker stamp (`agent` may be a map or an id).
String agentLabel(Object? agent) {
  if (agent == null || agent == false) return '';
  if (agent is Map) return jStr(agent['label'] ?? agent['id']);
  return jStr(agent);
}

String _encode(Object? v) {
  try {
    return jsonEncode(v);
  } on JsonUnsupportedObjectError {
    return '$v';
  }
}

String _clip(String s, int max) =>
    s.length > max ? '${s.substring(0, max)}…' : s;

// One-line summary of tool arguments (a map or JSON text).
String summarizeArgs(Object? args, {int max = 90}) {
  final v = args is String ? (tryJson(args) ?? args) : args;
  final String s;
  if (v == null) {
    s = '';
  } else if (v is Map) {
    s = v.entries.map((e) {
      final val = e.value;
      return '${e.key}: ${_clip(val is String ? val : _encode(val), 60)}';
    }).join(', ');
  } else if (v is String) {
    s = v;
  } else {
    s = _encode(v);
  }
  return _clip(s.replaceAll(RegExp(r'\s+'), ' ').trim(), max);
}

/// Indented JSON of tool arguments for the expanded card.
String prettyArgs(Object? args) {
  final v = args is String ? (tryJson(args) ?? args) : args;
  if (v == null) return '';
  if (v is String) return v;
  try {
    return const JsonEncoder.withIndent('  ').convert(v);
  } on JsonUnsupportedObjectError {
    return '$v';
  }
}