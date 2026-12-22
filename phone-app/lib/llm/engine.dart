/// Pure-Dart engine abstraction: no flutter_gemma import, so the OpenAI
/// mapping and the HTTP server can be tested against a fake engine.
library;

/// One conversation turn. [role] is `'user'` or `'model'`.
class ChatTurn {
  const ChatTurn(this.role, this.text);

  final String role;
  final String text;

  @override
  String toString() => 'ChatTurn($role: $text)';
}

/// A text generator the local OpenAI endpoint can drive.
abstract class ChatEngine {
  bool get ready;

  String get modelName;

  /// Streams the model's reply to [turns] (last turn is always `'user'`).
  /// Cancelling the subscription should stop generation.
  Stream<String> generate(
    List<ChatTurn> turns, {
    int maxTokens = 512,
    double? temperature,
  });
}
