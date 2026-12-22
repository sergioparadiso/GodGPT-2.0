import 'dart:async';

import 'package:flutter/material.dart';

import '../net/device_registry.dart';
import '../net/discovery.dart';
import '../net/pairing.dart';
import '../net/pc_store.dart';

/// Runs the pairing flow against [server]; returns the saved PC on approval.
Future<PairedPc?> showPairDialog(BuildContext context, DiscoveredServer server) {
  return showDialog<PairedPc>(
    context: context,
    barrierDismissible: false,
    builder: (_) => PairDialog(server: server),
  );
}

class PairDialog extends StatefulWidget {
  const PairDialog({super.key, required this.server});

  final DiscoveredServer server;

  @override
  State<PairDialog> createState() => _PairDialogState();
}

enum _Phase { starting, waiting, denied, expired, failed, mismatch }

class _PairDialogState extends State<PairDialog> {
  static const Duration _pollEvery = Duration(milliseconds: 1500);

  late final Pairing _pairing = Pairing(widget.server);
  _Phase _phase = _Phase.starting;
  String? _code;
  String? _pairId;
  String? _claimSecret; // memory only
  String? _error;
  DateTime? _deadline;
  Timer? _poll;
  bool _polling = false;

  @override
  void initState() {
    super.initState();
    _start();
  }

  @override
  void dispose() {
    _poll?.cancel();
    super.dispose();
  }

  Future<void> _start() async {
    _poll?.cancel();
    try {
      final store = PcStore.instance;
      final t = await _pairing.start(
          deviceId: store.deviceId, deviceName: store.deviceName);
      if (!mounted) return;
      if (!t.codesMatch) {
        // H2: the server derived its code from another cert/nonce. Cancel:
        // never claim, never poll.
        debugPrint('pair: code mismatch (phone ${t.code}, server ${t.serverCode})');
        setState(() {
          _code = t.code;
          _phase = _Phase.mismatch;
        });
        return;
      }
      setState(() {
        _pairId = t.pairId;
        _claimSecret = t.claimSecret;
        _code = t.code;
        _deadline = DateTime.now().add(Duration(seconds: t.expiresIn + 5));
        _phase = _Phase.waiting;
      });
      _poll = Timer.periodic(_pollEvery, (_) => _tick());
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _phase = _Phase.failed;
        _error = '$e';
      });
    }
  }

  void _retry() {
    setState(() {
      _phase = _Phase.starting;
      _code = null;
      _pairId = null;
      _claimSecret = null;
      _error = null;
    });
    _start();
  }

  Future<void> _tick() async {
    final id = _pairId;
    final secret = _claimSecret;
    if (_polling || id == null || secret == null || _phase != _Phase.waiting) {
      return;
    }
    final deadline = _deadline;
    if (deadline != null && DateTime.now().isAfter(deadline)) {
      _poll?.cancel();
      setState(() => _phase = _Phase.expired);
      return;
    }
    _polling = true;
    try {
      final r = await _pairing.claim(id, secret);
      if (!mounted || _phase != _Phase.waiting || id != _pairId) return;
      switch (r.status) {
        case PairStatus.pending:
          break;
        case PairStatus.denied:
          _poll?.cancel();
          setState(() => _phase = _Phase.denied);
        case PairStatus.expired:
          _poll?.cancel();
          setState(() => _phase = _Phase.expired);
        case PairStatus.approved:
          _poll?.cancel();
          await _finish(r);
      }
    } catch (e) {
      debugPrint('pair claim: $e'); // transient: keep polling until deadline
    } finally {
      _polling = false;
    }
  }

  Future<void> _finish(PairClaim r) async {
    final s = widget.server;
    final store = PcStore.instance;
    final sid = r.serverId;
    final id = (sid != null && sid.isNotEmpty) ? sid : s.id;
    final existing = store.byId(id);
    final pc = PairedPc(
      id: id,
      name: existing?.name ??
          ((r.serverName ?? '').trim().isNotEmpty ? r.serverName!.trim() : s.name),
      ip: s.ip,
      port: s.port,
      scheme: s.scheme,
      fp: s.fp,
      token: r.token!,
    );
    if (s.id != id && s.id.startsWith('addr:')) await store.remove(s.id);
    await store.upsert(pc);
    unawaited(DeviceRegistry.instance.register(pc));
    if (mounted) Navigator.of(context).pop(pc);
  }

  void _cancel() {
    _poll?.cancel();
    Navigator.of(context).pop();
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cancel = TextButton(onPressed: _cancel, child: const Text('Cancel'));
    final retry = FilledButton(onPressed: _retry, child: const Text('Retry'));
    late final Widget content;
    late final List<Widget> actions;
    switch (_phase) {
      case _Phase.starting:
        content = const Row(children: [
          SizedBox.square(
              dimension: 24, child: CircularProgressIndicator(strokeWidth: 3)),
          SizedBox(width: 16),
          Expanded(child: Text('Contacting the PC…')),
        ]);
        actions = [cancel];
      case _Phase.waiting:
        content = Column(mainAxisSize: MainAxisSize.min, children: [
          SelectableText(
            _code ?? '',
            textAlign: TextAlign.center,
            style: theme.textTheme.displayMedium
                ?.copyWith(fontWeight: FontWeight.bold, letterSpacing: 6),
          ),
          const SizedBox(height: 16),
          const Text('Approve in VS Code only if it shows this same code',
              textAlign: TextAlign.center),
          const SizedBox(height: 16),
          const CircularProgressIndicator(),
        ]);
        actions = [cancel];
      case _Phase.denied:
        content = const Text('Denied on the PC');
        actions = [
          TextButton(onPressed: _cancel, child: const Text('Close')),
        ];
      case _Phase.expired:
        content = const Text('Code expired');
        actions = [cancel, retry];
      case _Phase.failed:
        content = Text('Could not reach ${widget.server.name} '
            '(${widget.server.address}).\n\n$_error');
        actions = [cancel, retry];
      case _Phase.mismatch:
        content = Column(mainAxisSize: MainAxisSize.min, children: [
          Icon(Icons.gpp_bad, color: theme.colorScheme.error, size: 48),
          const SizedBox(height: 12),
          Text(
            'Codes do not match, possible interception',
            textAlign: TextAlign.center,
            style: theme.textTheme.titleMedium?.copyWith(
                color: theme.colorScheme.error, fontWeight: FontWeight.bold),
          ),
          const SizedBox(height: 12),
          Text(
            'Pairing was cancelled. Someone on this network may be '
            'impersonating ${widget.server.name}. Deny any request on the PC.',
            textAlign: TextAlign.center,
            style: TextStyle(color: theme.colorScheme.error),
          ),
        ]);
        actions = [
          TextButton(onPressed: _cancel, child: const Text('Close')),
        ];
    }
    return AlertDialog(
      title: Text('Pair with ${widget.server.name}'),
      content: content,
      actions: actions,
    );
  }
}
