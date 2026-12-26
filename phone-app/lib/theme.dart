import 'package:flutter/material.dart';

/// Spacing, radius and hit-target constants shared by every screen.
abstract final class Gg {
  static const double s1 = 4;
  static const double s2 = 8;
  static const double s3 = 12;
  static const double s4 = 16;

  static const double rSm = 4;
  static const double rMd = 8;

  /// Minimum touch target; [hitDense] is the floor inside dense rows.
  static const double hit = 48;
  static const double hitDense = 40;
}

/// State and surface colours. Read them with [GgColors.of].
@immutable
class GgColors extends ThemeExtension<GgColors> {
  const GgColors({
    required this.run,
    required this.ok,
    required this.wait,
    required this.fail,
    required this.idle,
    required this.line,
    required this.surf0,
    required this.surf1,
    required this.surf2,
  });

  factory GgColors.fromScheme(ColorScheme cs) {
    final dark = cs.brightness == Brightness.dark;
    return GgColors(
      run: cs.primary,
      ok: dark ? const Color(0xFF81C784) : const Color(0xFF2E7D32),
      wait: dark ? const Color(0xFFE2B93D) : const Color(0xFF8A5A00),
      fail: cs.error,
      idle: cs.onSurfaceVariant,
      line: cs.outlineVariant,
      surf0: cs.surface,
      surf1: cs.surfaceContainer,
      surf2: cs.surfaceContainerHighest,
    );
  }

  /// Running, plan step in progress.
  final Color run;

  /// Done.
  final Color ok;

  /// Waiting for the user, stopped, limit or timeout.
  final Color wait;

  /// Failed.
  final Color fail;

  /// Idle or queued.
  final Color idle;

  /// Hairline borders and dividers.
  final Color line;

  /// Page, inset panel and emphasised fills.
  final Color surf0;
  final Color surf1;
  final Color surf2;

  /// The theme's colours, or ones derived from its [ColorScheme] when the
  /// extension is not registered (plain MaterialApps in tests).
  static GgColors of(BuildContext context) {
    final theme = Theme.of(context);
    return theme.extension<GgColors>() ??
        GgColors.fromScheme(theme.colorScheme);
  }

  @override
  GgColors copyWith({
    Color? run,
    Color? ok,
    Color? wait,
    Color? fail,
    Color? idle,
    Color? line,
    Color? surf0,
    Color? surf1,
    Color? surf2,
  }) {
    return GgColors(
      run: run ?? this.run,
      ok: ok ?? this.ok,
      wait: wait ?? this.wait,
      fail: fail ?? this.fail,
      idle: idle ?? this.idle,
      line: line ?? this.line,
      surf0: surf0 ?? this.surf0,
      surf1: surf1 ?? this.surf1,
      surf2: surf2 ?? this.surf2,
    );
  }

  @override
  GgColors lerp(covariant GgColors? other, double t) {
    if (other == null) return this;
    return GgColors(
      run: Color.lerp(run, other.run, t)!,
      ok: Color.lerp(ok, other.ok, t)!,
      wait: Color.lerp(wait, other.wait, t)!,
      fail: Color.lerp(fail, other.fail, t)!,
      idle: Color.lerp(idle, other.idle, t)!,
      line: Color.lerp(line, other.line, t)!,
      surf0: Color.lerp(surf0, other.surf0, t)!,
      surf1: Color.lerp(surf1, other.surf1, t)!,
      surf2: Color.lerp(surf2, other.surf2, t)!,
    );
  }
}

/// The app theme for one brightness.
ThemeData ggTheme(Brightness b) {
  final cs = ColorScheme.fromSeed(seedColor: Colors.indigo, brightness: b);
  return ThemeData(
    useMaterial3: true,
    colorScheme: cs,
    cardTheme: const CardThemeData(
      elevation: 0,
      margin: EdgeInsets.zero,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.all(Radius.circular(Gg.rMd)),
      ),
    ),
    extensions: [GgColors.fromScheme(cs)],
  );
}
