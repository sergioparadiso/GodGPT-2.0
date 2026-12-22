import 'package:flutter/material.dart';

import 'chat_widgets.dart' show ErrorRow;

/// Routes build errors to the [RowGuard] around the widget that failed.
///
/// Flutter calls the global [ErrorWidget.builder] for a build error anywhere,
/// without saying which element failed. So the replacement widget itself looks
/// up its nearest [RowGuard] once it is in the tree. Failures outside a guard
/// keep the previous behaviour. The previous builder is restored when the last
/// host leaves the tree.
class RowErrorHost extends StatefulWidget {
  const RowErrorHost({super.key, required this.child});
  final Widget child;

  static int _users = 0;
  static ErrorWidgetBuilder? _previous;

  static Widget _build(FlutterErrorDetails details) =>
      _BuildFailure(details: details, fallback: _previous);

  @override
  State<RowErrorHost> createState() => _RowErrorHostState();
}

class _RowErrorHostState extends State<RowErrorHost> {
  @override
  void initState() {
    super.initState();
    if (RowErrorHost._users++ == 0) {
      RowErrorHost._previous = ErrorWidget.builder;
      ErrorWidget.builder = RowErrorHost._build;
    }
  }

  @override
  void dispose() {
    if (--RowErrorHost._users == 0) {
      final previous = RowErrorHost._previous;
      if (previous != null && ErrorWidget.builder == RowErrorHost._build) {
        ErrorWidget.builder = previous;
      }
      RowErrorHost._previous = null;
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => widget.child;
}

/// Stands in for a widget whose build threw.
class _BuildFailure extends StatefulWidget {
  const _BuildFailure({required this.details, required this.fallback});
  final FlutterErrorDetails details;
  final ErrorWidgetBuilder? fallback;

  @override
  State<_BuildFailure> createState() => _BuildFailureState();
}

class _BuildFailureState extends State<_BuildFailure> {
  _RowGuardState? _guard;

  @override
  void initState() {
    super.initState();
    final guard = context.findAncestorStateOfType<_RowGuardState>();
    _guard = guard;
    if (guard != null) {
      // The tree is being built right now: swap the row after this frame.
      WidgetsBinding.instance
          .addPostFrameCallback((_) => guard._fail(widget.details));
    }
  }

  @override
  Widget build(BuildContext context) {
    if (_guard != null) return const SizedBox.shrink();
    final fallback = widget.fallback;
    return fallback != null
        ? fallback(widget.details)
        : ErrorWidget(widget.details.exception);
  }
}

/// One transcript row. A build error anywhere inside it, however deep, is
/// logged and replaces the whole row with the app's own [ErrorRow] and Retry.
/// Needs a [RowErrorHost] above it.
class RowGuard extends StatefulWidget {
  const RowGuard({
    super.key,
    required this.what,
    required this.builder,
    this.resetToken,
  });

  /// Names the row in the error text: 'a message'.
  final String what;
  final WidgetBuilder builder;

  /// The row is tried again when this changes.
  final Object? resetToken;

  @override
  State<RowGuard> createState() => _RowGuardState();
}

class _RowGuardState extends State<RowGuard> {
  Object? _error;

  void _fail(FlutterErrorDetails details) {
    if (!mounted || _error != null) return;
    debugPrint('chat: rendering ${widget.what} failed: '
        '${details.exception}\n${details.stack}');
    setState(() => _error = details.exception);
  }

  @override
  void didUpdateWidget(RowGuard old) {
    super.didUpdateWidget(old);
    if (old.resetToken != widget.resetToken) _error = null;
  }

  @override
  Widget build(BuildContext context) {
    final e = _error;
    if (e != null) {
      return ErrorRow(
        text: 'Could not render ${widget.what}: $e',
        onRetry: () => setState(() => _error = null),
      );
    }
    return Builder(builder: widget.builder);
  }
}
