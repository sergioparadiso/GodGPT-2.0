import 'package:crypto/crypto.dart';
import 'package:flutter/material.dart';
import 'package:webview_flutter/webview_flutter.dart';

import '../net/pc_store.dart';

/// Full-screen WebView on `scheme://ip:port/m?t=token`.
///
/// HTTPS: a certificate the system does not trust (the PC's self-signed one)
/// reaches onSslAuthError. Its DER is hashed (sha256, lowercase hex) and
/// compared with the pinned fp: match -> proceed(), otherwise (or no DER /
/// no fp) -> cancel() and an error. Only https PCs with a pinned fp are
/// loaded, and navigation to plain http is blocked. Limitation: a cert the
/// system trusts never reaches onSslAuthError, so the WebView cannot re-check
/// the pin for it (the dart:io ApiClient always does, it has no trusted roots).
class PcWebView extends StatefulWidget {
  const PcWebView({super.key, required this.pc});

  final PairedPc pc;

  @override
  State<PcWebView> createState() => _PcWebViewState();
}

class _PcWebViewState extends State<PcWebView> {
  late final WebViewController _controller;
  int _progress = 0;
  String? _error;

  static const String _hint =
      'Check that the PC is on, GodGPT is running in VS Code and both devices '
      'are on the same Wi-Fi. If the PC changed address, go back so the phone '
      'can find it again.';

  PairedPc get _pc => widget.pc;

  /// Set when onSslAuthError cancelled the load, so the follow-up generic
  /// resource error does not overwrite the certificate message.
  bool _sslRejected = false;

  static String normalizedFp(String fp) =>
      fp.replaceAll(':', '').replaceAll(' ', '').toLowerCase();

  Uri get _startUri => Uri(
        scheme: _pc.scheme,
        host: _pc.ip,
        port: _pc.port,
        path: '/m',
        queryParameters: {'t': _pc.token},
      );

  @override
  void initState() {
    super.initState();
    _controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setNavigationDelegate(NavigationDelegate(
        onProgress: (p) {
          if (mounted) setState(() => _progress = p);
        },
        onPageStarted: (_) {
          if (mounted && !_sslRejected) setState(() => _error = null);
        },
        onWebResourceError: _onResourceError,
        onHttpError: _onHttpError,
        onSslAuthError: _onSslAuthError,
        // v1.1: never follow the PC UI onto plain http (no downgrade).
        onNavigationRequest: (req) =>
            Uri.tryParse(req.url)?.scheme == 'http'
                ? NavigationDecision.prevent
                : NavigationDecision.navigate,
      ));
    _load();
  }

  void _load() {
    _sslRejected = false;
    if (_pc.unpaired) {
      _error = 'This phone is no longer paired with ${_pc.name}. '
          'Re-pair it from the home screen.';
      return;
    }
    if (!_pc.usable) {
      // Not https / no pinned fp / no token: refuse, never downgrade (L8).
      _error = '${_pc.name} needs re-pair: ${_pc.whyRepair} '
          'Re-pair it from the home screen.';
      return;
    }
    _progress = 0;
    _controller.loadRequest(_startUri);
  }

  void _retry() {
    setState(() {
      _error = null;
      _load();
    });
  }

  Future<void> _onSslAuthError(SslAuthError error) async {
    final pinned = normalizedFp(_pc.fp);
    final der = error.certificate?.data;
    final String reason;
    if (der == null || der.isEmpty) {
      reason = 'The WebView did not provide the certificate of ${_pc.name}, '
          'so its fingerprint could not be checked.';
    } else if (pinned.isEmpty) {
      reason = '${_pc.name} presented an untrusted HTTPS certificate and no '
          'fingerprint is pinned for it. Re-pair it from the home screen.';
    } else if (sha256.convert(der).toString() == pinned) {
      await error.proceed();
      return;
    } else {
      reason = "The HTTPS certificate of ${_pc.name} does not match the "
          'fingerprint pinned at pairing. The page was not opened. If the PC '
          'regenerated its certificate, re-pair it from the home screen.';
    }
    _sslRejected = true;
    if (mounted) setState(() => _error = reason);
    await error.cancel();
  }

  void _onResourceError(WebResourceError e) {
    if (e.isForMainFrame == false || !mounted || _sslRejected) return;
    setState(() => _error = e.description.isEmpty
        ? 'Error ${e.errorCode}'
        : e.description);
  }

  void _onHttpError(HttpResponseError e) {
    final code = e.response?.statusCode;
    final path = e.request?.uri.path ?? e.response?.uri?.path ?? '';
    if (code != 401 || !(path == '/m' || path.startsWith('/m/'))) return;
    // The PC revoked this phone.
    PcStore.instance.markUnpaired(_pc.id);
    if (mounted) {
      setState(() => _error = '${_pc.name} no longer accepts this phone. '
          'Re-pair it from the home screen.');
    }
  }

  Future<void> _onPop(bool didPop) async {
    if (didPop) return;
    if (_error == null && await _controller.canGoBack()) {
      await _controller.goBack();
      return;
    }
    if (mounted) Navigator.of(context).pop();
  }

  @override
  Widget build(BuildContext context) {
    return PopScope<Object?>(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) => _onPop(didPop),
      child: Scaffold(
        appBar: AppBar(
          title: Text(_pc.name),
          actions: [
            IconButton(
              tooltip: 'Reload',
              icon: const Icon(Icons.refresh),
              onPressed: () {
                if (_error != null) {
                  _retry();
                } else {
                  _controller.reload();
                }
              },
            ),
          ],
        ),
        body: Column(
          children: [
            if (_error == null && _progress < 100)
              LinearProgressIndicator(value: _progress == 0 ? null : _progress / 100),
            Expanded(
              child: _error != null
                  ? _ErrorView(
                      title: "Couldn't open ${_pc.name}",
                      message: _error!,
                      hint: _hint,
                      onRetry: _retry,
                    )
                  : WebViewWidget(controller: _controller),
            ),
          ],
        ),
      ),
    );
  }
}

class _ErrorView extends StatelessWidget {
  const _ErrorView({
    required this.title,
    required this.message,
    required this.hint,
    required this.onRetry,
  });

  final String title;
  final String message;
  final String hint;
  final VoidCallback onRetry;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Center(
      child: SingleChildScrollView(
        padding: const EdgeInsets.all(24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(Icons.cloud_off, size: 48, color: theme.colorScheme.error),
            const SizedBox(height: 12),
            Text(title, style: theme.textTheme.titleMedium, textAlign: TextAlign.center),
            const SizedBox(height: 8),
            Text(message, textAlign: TextAlign.center),
            const SizedBox(height: 12),
            Text(hint,
                style: theme.textTheme.bodySmall, textAlign: TextAlign.center),
            const SizedBox(height: 16),
            FilledButton.icon(
              onPressed: onRetry,
              icon: const Icon(Icons.refresh),
              label: const Text('Retry'),
            ),
          ],
        ),
      ),
    );
  }
}
