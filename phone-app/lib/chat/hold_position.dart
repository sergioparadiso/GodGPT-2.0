import 'package:flutter/widgets.dart';

/// Lets a foldable row change its height without its header moving on screen.
///
/// The chat screen provides [hold]; foldable widgets wrap their setState in
/// [HoldPosition.run], passing the context of the header that was tapped.
class HoldPosition extends InheritedWidget {
  const HoldPosition({super.key, required this.hold, required super.child});

  /// Must call `change` exactly once, synchronously, then keep `anchor` at the
  /// same place on screen after the next layout.
  final void Function(BuildContext anchor, VoidCallback change) hold;

  /// Runs [change] through the nearest [HoldPosition], or directly when there
  /// is none. Registers no dependency, so it is safe in tap handlers.
  static void run(BuildContext anchor, VoidCallback change) {
    final scope = anchor.getInheritedWidgetOfExactType<HoldPosition>();
    if (scope == null) {
      change();
    } else {
      scope.hold(anchor, change);
    }
  }

  @override
  bool updateShouldNotify(HoldPosition oldWidget) => hold != oldWidget.hold;
}
