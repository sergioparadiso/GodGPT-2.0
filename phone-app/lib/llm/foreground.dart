/// Foreground service that keeps the process (and the Dart HTTP server in
/// the main isolate) alive while the phone shares its model on the LAN.
/// Every call is best-effort: it returns an error string instead of throwing.
library;

import 'package:flutter_foreground_task/flutter_foreground_task.dart';

@pragma('vm:entry-point')
void godgptForegroundCallback() {
  FlutterForegroundTask.setTaskHandler(_IdleTaskHandler());
}

/// The server runs in the main isolate; the service only pins the process.
class _IdleTaskHandler extends TaskHandler {
  @override
  Future<void> onStart(DateTime timestamp, TaskStarter starter) async {}

  @override
  void onRepeatEvent(DateTime timestamp) {}

  @override
  Future<void> onDestroy(DateTime timestamp, bool isTimeout) async {}
}

class Foreground {
  static const _serviceId = 8722;
  static const _title = 'GodGPT';
  static bool _inited = false;

  /// Configures the notification channel and service options. Never throws.
  static String? init() {
    if (_inited) return null;
    try {
      FlutterForegroundTask.init(
        androidNotificationOptions: AndroidNotificationOptions(
          channelId: 'godgpt_llm_server',
          channelName: 'GodGPT model sharing',
          channelDescription:
              'Shown while the phone serves its on-device model on the LAN.',
          onlyAlertOnce: true,
        ),
        iosNotificationOptions: const IOSNotificationOptions(
          showNotification: false,
        ),
        foregroundTaskOptions: ForegroundTaskOptions(
          eventAction: ForegroundTaskEventAction.nothing(),
          allowWakeLock: true,
          allowWifiLock: true,
          allowAutoRestart: false,
        ),
      );
      _inited = true;
      return null;
    } catch (e) {
      return 'Foreground service init failed: $e';
    }
  }

  static String text(String? model, int port) =>
      'GodGPT is sharing ${model ?? 'no model'} on :$port';

  /// Asks for the notification permission, then starts (or updates) the
  /// specialUse foreground service. Returns an error message or null.
  static Future<String?> start(String notificationText) async {
    final initErr = init();
    if (initErr != null) return initErr;
    try {
      final perm = await FlutterForegroundTask.checkNotificationPermission();
      if (perm != NotificationPermission.granted) {
        await FlutterForegroundTask.requestNotificationPermission();
      }
    } catch (_) {
      // no permission: the service may still start without a visible icon
    }
    try {
      final ServiceRequestResult r;
      if (await FlutterForegroundTask.isRunningService) {
        r = await FlutterForegroundTask.updateService(
          notificationTitle: _title,
          notificationText: notificationText,
        );
      } else {
        r = await FlutterForegroundTask.startService(
          serviceId: _serviceId,
          serviceTypes: const [ForegroundServiceTypes.specialUse],
          notificationTitle: _title,
          notificationText: notificationText,
          callback: godgptForegroundCallback,
        );
      }
      if (r is ServiceRequestFailure) {
        return 'Foreground service failed: ${r.error}';
      }
      return null;
    } catch (e) {
      return 'Foreground service failed: $e';
    }
  }

  /// Updates the notification text if the service is running. Never throws.
  static Future<void> update(String notificationText) async {
    try {
      if (await FlutterForegroundTask.isRunningService) {
        await FlutterForegroundTask.updateService(
          notificationTitle: _title,
          notificationText: notificationText,
        );
      }
    } catch (_) {}
  }

  static Future<void> stop() async {
    try {
      await FlutterForegroundTask.stopService();
    } catch (_) {}
  }
}
