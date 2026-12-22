/// OpenAI chat-completions <-> [ChatTurn] mapping. Pure Dart.
library;

import 'dart:math';

import 'engine.dart';

final Random _rng = Random();

/// `chatcmpl-<24 hex>`.
String newCompletionId() {
  final sb = StringBuffer('chatcmpl-');
  for (var i = 0; i < 12; i++) {
    sb.write(_rng.nextInt(256).toRadixString(16).padLeft(2, '0'));
  }
  return sb.toString();
}

/// Rough token estimate used for `usage`: ceil(chars / 4).
int estimateTokens(int chars) => (chars / 4).ceil();

/// Extracts the text of an OpenAI `content` field: a string, or a list of
/// parts where only `{type: 'text', text: ...}` parts are kept.
String contentText(Object? content) {
  if (content == null) return '';
  if (content is String) return content;
  if (content is List) {
    final parts = <String>[];
    for (final p in content) {
      if (p is String) {
        parts.add(p);
      } else if (p is Map) {
        final type = p['type'];
        final text = p['text'];
        if ((type == null || type == 'text' || type == 'input_text') &&
            text is String) {
          parts.add(text);
        }
      }
    }
    return parts.join('\n');
  }
  return '';
}

String _toolCallsText(Object? toolCalls) {
  if (toolCalls is! List) return '';
  final lines = <String>[];
  for (final c in toolCalls) {
    if (c is! Map) continue;
    final fn = c['function'];
    if (fn is Map) {
      lines.add('Tool call: ${fn['name']}(${fn['arguments'] ?? ''})');
    }
  }
  return lines.join('\n');
}

/// Maps an OpenAI chat-completions request to engine turns.
///
/// * system/developer messages are joined and prepended to the FIRST user
///   turn as `'<system>\n\n<user>'` (Gemma has no native system role).
/// * user -> `'user'`, assistant -> `'model'`, tool/function -> user text
///   `'Tool result: ...'`.
/// * Consecutive same-role turns are merged; the list always ends with a
///   user turn. `tools`, `tool_choice` and unknown fields are ignored.
///
/// Throws [FormatException] when there is nothing to answer.
List<ChatTurn> toTurns(Map<String, dynamic> req) {
  final msgs = req['messages'];
  if (msgs is! List) {
    throw const FormatException('"messages" must be a list');
  }
  final system = <String>[];
  final roles = <String>[];
  final texts = <String>[];

  void add(String role, String text) {
    if (text.trim().isEmpty) return;
    if (roles.isNotEmpty && roles.last == role) {
      texts[texts.length - 1] = '${texts.last}\n\n$text';
    } else {
      roles.add(role);
      texts.add(text);
    }
  }

  for (final m in msgs) {
    if (m is! Map) continue;
    final role = (m['role'] ?? 'user').toString();
    final text = contentText(m['content']);
    switch (role) {
      case 'system':
      case 'developer':
        if (text.trim().isNotEmpty) system.add(text);
      case 'assistant':
      case 'model':
        final calls = _toolCallsText(m['tool_calls']);
        add('model', [text, calls].where((s) => s.isNotEmpty).join('\n'));
      case 'tool':
      case 'function':
        add('user', 'Tool result: $text');
      default:
        add('user', text);
    }
  }

  if (system.isNotEmpty) {
    final sys = system.join('\n\n');
    final i = roles.indexOf('user');
    if (i >= 0) {
      texts[i] = '$sys\n\n${texts[i]}';
    } else {
      roles.insert(0, 'user');
      texts.insert(0, sys);
    }
  }
  if (roles.isEmpty) {
    throw const FormatException('no user message to answer');
  }
  if (roles.last != 'user') {
    roles.add('user');
    texts.add('Continue.');
  }
  return [for (var i = 0; i < roles.length; i++) ChatTurn(roles[i], texts[i])];
}

int _nowSeconds() => DateTime.now().millisecondsSinceEpoch ~/ 1000;

/// A full (non-streaming) `chat.completion` object.
Map<String, dynamic> completion(
  String id,
  String model,
  String text,
  List<ChatTurn> promptTurns,
) {
  final promptChars = promptTurns.fold<int>(0, (a, t) => a + t.text.length);
  final prompt = estimateTokens(promptChars);
  final out = estimateTokens(text.length);
  return {
    'id': id,
    'object': 'chat.completion',
    'created': _nowSeconds(),
    'model': model,
    'choices': [
      {
        'index': 0,
        'message': {'role': 'assistant', 'content': text},
        'finish_reason': 'stop',
      },
    ],
    'usage': {
      'prompt_tokens': prompt,
      'completion_tokens': out,
      'total_tokens': prompt + out,
    },
  };
}

/// One `chat.completion.chunk` for SSE streaming. [delta] null means no
/// `content` key (e.g. the final chunk carrying only [finish]).
Map<String, dynamic> chunk(
  String id,
  String model,
  String? delta, {
  String? role,
  String? finish,
}) {
  return {
    'id': id,
    'object': 'chat.completion.chunk',
    'created': _nowSeconds(),
    'model': model,
    'choices': [
      {
        'index': 0,
        'delta': {
          'role': ?role,
          'content': ?delta,
        },
        'finish_reason': finish,
      },
    ],
  };
}

/// OpenAI-style error body.
Map<String, dynamic> errorBody(String message, String type, String code) => {
      'error': {'message': message, 'type': type, 'code': code},
    };
