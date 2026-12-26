import 'dart:async';

import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:flutter/material.dart';
import 'package:network_info_plus/network_info_plus.dart';

import '../llm/model_screen.dart';
import '../llm/phone_llm.dart';
import '../net/device_registry.dart';
import '../net/discovery.dart';
import '../net/pc_store.dart';
import '../chat/chat_screen.dart';
import '../theme.dart';
import 'pair_dialog.dart';

/// Auto-open runs at most once per cold launch.
bool _autoOpenAttempted = false;

class HomeScreen extends StatefulWidget {
  const HomeScreen({super.key});

  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> with WidgetsBindingObserver {
  static const Duration _rescanEvery = Duration(seconds: 5);
  static const Duration _scanWindow = Duration(seconds: 2);
  static const Duration _autoOpenWindow = Duration(seconds: 3);

  final PcStore _store = PcStore.instance;
  Timer? _rescan;
  StreamSubscription<List<ConnectivityResult>>? _connSub;
  Future<List<DiscoveredServer>>? _scanFuture;
  bool _resumed = true;
  bool _covered = false; // a route (WebView, ModelScreen) is on top
  bool _scanning = false;
  List<DiscoveredServer> _results = const [];
  Set<String> _online = {};
  String? _wifiIp;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _store.addListener(_onStore);
    _refreshWifiIp();
    _connSub = Connectivity().onConnectivityChanged.listen((_) {
      _refreshWifiIp();
      if (_resumed && !_covered) _scan();
    });
    _rescan = Timer.periodic(_rescanEvery, (_) {
      if (_resumed && !_covered) _scan();
    });
    WidgetsBinding.instance.addPostFrameCallback((_) => _startup());
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _store.removeListener(_onStore);
    _rescan?.cancel();
    _connSub?.cancel();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    _resumed = state == AppLifecycleState.resumed;
    if (_resumed && !_covered) {
      _refreshWifiIp();
      _scan();
    }
  }

  void _onStore() {
    if (mounted) setState(() {});
  }

  Future<void> _refreshWifiIp() async {
    try {
      final ip = await NetworkInfo().getWifiIP();
      if (mounted) setState(() => _wifiIp = ip);
    } catch (e) {
      debugPrint('wifi ip: $e');
    }
  }

  // ---------------------------------------------------------------- scanning

  Future<void> _startup() async {
    if (!_autoOpenAttempted &&
        _store.autoOpen &&
        _store.pcs.any((p) => p.usable)) {
      _autoOpenAttempted = true;
      // A connectivity/timer scan may already be running with the short
      // window; let it finish so auto-open gets its own full window.
      for (var f = _scanFuture; f != null; f = _scanFuture) {
        await f;
      }
      final found = await _scan(_autoOpenWindow);
      if (!mounted || _covered) return;
      final ids = {for (final s in found) s.id};
      for (final pc in _store.pcs) {
        if (!pc.usable || !ids.contains(pc.id)) continue;
        if (!await DeviceRegistry.instance.checkAuth(pc)) continue;
        if (!mounted || _covered) return;
        await _openPc(pc, authChecked: true);
        return;
      }
      return;
    }
    _autoOpenAttempted = true;
    await _scan();
  }

  /// One scan at a time; concurrent callers share the running one.
  Future<List<DiscoveredServer>> _scan([Duration window = _scanWindow]) {
    return _scanFuture ??=
        _doScan(window).whenComplete(() => _scanFuture = null);
  }

  Future<List<DiscoveredServer>> _doScan(Duration window) async {
    if (mounted) setState(() => _scanning = true);
    final found = await Discovery.instance.scan(window);
    var newlyOnline = false;
    for (final s in found) {
      if (_store.byId(s.id) == null) continue;
      await _store.updateAddress(s.id,
          ip: s.ip, port: s.port, scheme: s.scheme, fp: s.fp);
      if (!_online.contains(s.id)) newlyOnline = true;
    }
    // L8: a paired PC answering without https / with a bad fp is refused and
    // flagged 'Needs re-pair' (no silent downgrade).
    for (final s in Discovery.instance.lastRejected) {
      if (_store.byId(s.id) == null) continue;
      await _store.updateAddress(s.id,
          ip: s.ip, port: s.port, scheme: s.scheme, fp: s.fp);
    }
    if (mounted) {
      setState(() {
        _scanning = false;
        _results = found;
        _online = {for (final s in found) s.id};
      });
    }
    if (newlyOnline) unawaited(DeviceRegistry.instance.heartbeatAll());
    return found;
  }

  // ---------------------------------------------------------------- actions

  Future<T?> _covering<T>(Future<T?> Function() push) async {
    _covered = true;
    try {
      return await push();
    } finally {
      _covered = false;
      if (mounted && _resumed) _scan();
    }
  }

  Future<void> _openPc(PairedPc pc, {bool authChecked = false}) async {
    if (pc.needsRepair) {
      _snack('${pc.name} needs re-pair: ${pc.whyRepair}');
      return;
    }
    // Revocation check (GET /api/devices) on every open, not only auto-open.
    if (!authChecked && !await DeviceRegistry.instance.checkAuth(pc)) {
      if (mounted) _snack('${pc.name} no longer accepts this phone. Pair again.');
      return;
    }
    if (!mounted) return;
    await _covering(() => Navigator.of(context)
        .push(MaterialPageRoute<void>(builder: (_) => ChatScreen(pc: pc))));
  }

  Future<void> _openModelScreen() => _covering(() => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => const ModelScreen())));

  Future<void> _pair(DiscoveredServer s) async {
    final pc = await showPairDialog(context, s);
    if (pc != null && mounted) _snack('Paired with ${pc.name}');
  }

  /// Re-pair with the currently discovered (acceptable) beacon if there is
  /// one, since the PC may legitimately have a new cert; the H2 code check
  /// and the user's code comparison guard that. Otherwise the stored pin.
  Future<void> _repair(PairedPc pc) async {
    for (final s in _results) {
      if (s.id == pc.id && s.acceptable) return _pair(s);
    }
    final stored = DiscoveredServer(
      id: pc.id,
      name: pc.name,
      ip: pc.ip,
      port: pc.port,
      scheme: pc.scheme,
      fp: pc.fp,
    );
    if (!stored.acceptable) {
      _snack('${pc.name} is not visible over HTTPS. Make sure GodGPT is '
          'updated and running on the PC, then pull down to rescan.');
      return;
    }
    return _pair(stored);
  }

  Future<void> _addByAddress() async {
    final text = await _prompt(
      title: 'Add by address',
      label: 'IP[:port]',
      hint: '192.168.1.20 (port ${Discovery.defaultPairPort} by default)',
      keyboard: TextInputType.url,
    );
    if (text == null || text.isEmpty || !mounted) return;
    // Parsing only (scheme is irrelevant); the PC is contacted over https.
    final uri = Uri.tryParse('https://$text');
    if (uri == null || uri.host.isEmpty) {
      _snack('Not a valid address: $text');
      return;
    }
    final port = uri.hasPort ? uri.port : Discovery.defaultPairPort;
    _snack('Looking for GodGPT at ${uri.host}:$port…');
    final s = await Discovery.instance.probeAddress(uri.host, port);
    if (!mounted) return;
    if (s == null) {
      _snack('No HTTPS GodGPT at ${uri.host}:$port. Check the address and '
          'port (default ${Discovery.defaultPairPort}).');
      return;
    }
    final existing = _store.byId(s.id);
    if (existing != null && existing.usable) {
      await _store.updateAddress(s.id,
          ip: s.ip, port: s.port, scheme: s.scheme, fp: s.fp);
      if (mounted) _snack('${existing.name} is already paired');
      return;
    }
    await _pair(s);
  }

  Future<void> _renamePc(PairedPc pc) async {
    final name = await _prompt(title: 'Rename', label: 'Name', initial: pc.name);
    if (name != null && name.isNotEmpty) await _store.rename(pc.id, name);
  }

  Future<void> _forget(PairedPc pc) async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text('Forget ${pc.name}?'),
        content: const Text(
            'The pairing token is deleted from this phone. You will need to pair again to use this PC.'),
        actions: [
          TextButton(
              onPressed: () => Navigator.pop(ctx, false),
              child: const Text('Cancel')),
          FilledButton(
              onPressed: () => Navigator.pop(ctx, true),
              child: const Text('Forget')),
        ],
      ),
    );
    if (ok == true) await _store.remove(pc.id);
  }

  Future<void> _editDeviceName() async {
    final name = await _prompt(
        title: 'Phone name', label: 'Name shown on your PC', initial: _store.deviceName);
    if (name == null || name.isEmpty || name == _store.deviceName) return;
    await _store.setDeviceName(name);
    unawaited(DeviceRegistry.instance.heartbeatAll());
  }

  Future<void> _toggleServing(bool on) async {
    final llm = PhoneLlm.instance;
    try {
      if (on) {
        await llm.startServer();
      } else {
        await llm.stopServer();
      }
    } catch (e) {
      if (!mounted) return;
      _snack('Could not ${on ? 'start' : 'stop'} sharing: $e');
    }
  }

  Future<String?> _prompt({
    required String title,
    required String label,
    String initial = '',
    String? hint,
    TextInputType? keyboard,
  }) async {
    final r = await showDialog<String>(
      context: context,
      builder: (_) => _TextPromptDialog(
          title: title, label: label, initial: initial, hint: hint, keyboard: keyboard),
    );
    return r?.trim();
  }

  void _snack(String msg) {
    ScaffoldMessenger.of(context)
      ..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(msg)));
  }

  // ---------------------------------------------------------------- UI

  @override
  Widget build(BuildContext context) {
    final pcs = _store.pcs;
    final pairedIds = {for (final p in pcs) p.id};
    final nearby = _results.where((s) => !pairedIds.contains(s.id)).toList();
    return Scaffold(
      appBar: AppBar(
        title: const Text('GodGPT'),
        actions: [
          IconButton(
            tooltip: 'Add by address',
            icon: const Icon(Icons.add_link),
            onPressed: _addByAddress,
          ),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: () async {
          await _scan();
        },
        child: ListView(
          physics: const AlwaysScrollableScrollPhysics(),
          padding: const EdgeInsets.all(12),
          children: [
            _phoneCard(),
            const _SectionHeader('Paired PCs'),
            if (pcs.isEmpty)
              const _Hint('No PC paired yet. Open GodGPT in VS Code on a PC on '
                  'the same Wi-Fi, then tap Pair below.'),
            for (final pc in pcs) _pairedTile(pc),
            _SectionHeader('Nearby PCs', busy: _scanning),
            if (nearby.isEmpty)
              const _Hint('Searching the local network… Pull down to rescan.'),
            for (final s in nearby) _nearbyTile(s),
            ListTile(
              leading: const Icon(Icons.add_link),
              title: const Text('Add by address'),
              subtitle: const Text('If your PC is not found automatically'),
              onTap: _addByAddress,
            ),
            const Divider(),
            SwitchListTile(
              title: const Text('Open my PC automatically'),
              subtitle: const Text(
                  'On launch, open the first paired PC that is online'),
              value: _store.autoOpen,
              onChanged: (v) => _store.setAutoOpen(v),
            ),
          ],
        ),
      ),
    );
  }

  Widget _phoneCard() {
    final llm = PhoneLlm.instance;
    return Card(
      margin: const EdgeInsets.symmetric(vertical: Gg.s1),
      child: ListenableBuilder(
        listenable: llm,
        builder: (context, _) {
          final theme = Theme.of(context);
          final endpoint = _wifiIp == null
              ? 'Wi-Fi IP unknown'
              : 'http://$_wifiIp:${llm.port}/v1';
          return Padding(
            padding: const EdgeInsets.fromLTRB(16, 12, 8, 12),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(children: [
                  const Icon(Icons.smartphone),
                  const SizedBox(width: 8),
                  Text('This phone', style: theme.textTheme.titleMedium),
                ]),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text(_store.deviceName),
                  subtitle: const Text('Name shown on your PC'),
                  trailing: IconButton(
                    tooltip: 'Rename this phone',
                    icon: const Icon(Icons.edit),
                    onPressed: _editDeviceName,
                  ),
                ),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text(llm.modelName ?? 'No model'),
                  subtitle: Text(
                    _llmStatus(llm),
                    style: llm.error != null
                        ? TextStyle(color: theme.colorScheme.error)
                        : null,
                  ),
                  trailing: OutlinedButton(
                    onPressed: _openModelScreen,
                    child: const Text('Model…'),
                  ),
                ),
                if (llm.loading)
                  LinearProgressIndicator(value: llm.downloadProgress),
                SwitchListTile(
                  contentPadding: EdgeInsets.zero,
                  title: const Text('Share model with my PC'),
                  subtitle: Text(llm.serving
                      ? 'Serving on port ${llm.port}'
                      : 'Port ${llm.port} (off)'),
                  value: llm.serving,
                  onChanged: _toggleServing,
                ),
                if (llm.serving)
                  SelectableText(endpoint, style: theme.textTheme.bodySmall),
              ],
            ),
          );
        },
      ),
    );
  }

  static String _llmStatus(PhoneLlm llm) {
    if (llm.error != null) return 'Error: ${llm.error}';
    if (llm.loading) {
      final p = llm.downloadProgress;
      return p == null ? 'Loading…' : 'Downloading ${(p * 100).toStringAsFixed(0)}%';
    }
    if (llm.ready) return 'Ready';
    return 'Not loaded';
  }

  Widget _pairedTile(PairedPc pc) {
    final theme = Theme.of(context);
    final online = _online.contains(pc.id);
    final gg = GgColors.of(context);
    return Card(
      margin: const EdgeInsets.symmetric(vertical: Gg.s1),
      child: ListTile(
        leading: Icon(online ? Icons.circle : Icons.circle_outlined,
            size: 14, color: online ? gg.ok : gg.idle),
        title: Row(children: [
          Flexible(child: Text(pc.name, overflow: TextOverflow.ellipsis)),
          if (pc.unpaired) ...[
            const SizedBox(width: 8),
            Badge(
              label: const Text('unpaired'),
              backgroundColor: theme.colorScheme.error,
            ),
          ] else if (pc.needsRepair) ...[
            const SizedBox(width: 8),
            Badge(
              label: const Text('Needs re-pair'),
              backgroundColor: theme.colorScheme.error,
            ),
          ],
        ]),
        subtitle: Text('${pc.address}${pc.isHttps ? ' · https' : ''}'
            '${online ? ' · online' : ''}'
            '${pc.needsRepair ? '\n${pc.whyRepair}' : ''}'),
        isThreeLine: pc.needsRepair,
        onTap: pc.usable ? () => _openPc(pc) : null,
        trailing: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (!pc.usable)
              TextButton(
                  onPressed: () => _repair(pc), child: const Text('Re-pair'))
            else
              FilledButton.tonal(
                  onPressed: () => _openPc(pc), child: const Text('Open')),
            PopupMenuButton<String>(
              onSelected: (v) {
                switch (v) {
                  case 'rename':
                    _renamePc(pc);
                  case 'repair':
                    _repair(pc);
                  case 'forget':
                    _forget(pc);
                }
              },
              itemBuilder: (_) => [
                const PopupMenuItem(value: 'rename', child: Text('Rename')),
                if (!pc.usable)
                  const PopupMenuItem(value: 'repair', child: Text('Re-pair')),
                const PopupMenuItem(value: 'forget', child: Text('Forget')),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _nearbyTile(DiscoveredServer s) {
    return Card(
      margin: const EdgeInsets.symmetric(vertical: Gg.s1),
      child: ListTile(
        leading: const Icon(Icons.computer),
        title: Text(s.name),
        subtitle: Text('${s.address}${s.isHttps ? ' · https' : ''}'),
        trailing: FilledButton(onPressed: () => _pair(s), child: const Text('Pair')),
      ),
    );
  }
}

class _SectionHeader extends StatelessWidget {
  const _SectionHeader(this.title, {this.busy = false});
  final String title;
  final bool busy;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Padding(
      padding: const EdgeInsets.fromLTRB(4, 20, 4, 8),
      child: Row(children: [
        Text(title,
            style: theme.textTheme.titleSmall
                ?.copyWith(color: theme.colorScheme.primary)),
        const Spacer(),
        if (busy)
          const SizedBox.square(
              dimension: 14, child: CircularProgressIndicator(strokeWidth: 2)),
      ]),
    );
  }
}

class _Hint extends StatelessWidget {
  const _Hint(this.text);
  final String text;

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 8),
        child: Text(text, style: Theme.of(context).textTheme.bodySmall),
      );
}

class _TextPromptDialog extends StatefulWidget {
  const _TextPromptDialog({
    required this.title,
    required this.label,
    this.initial = '',
    this.hint,
    this.keyboard,
  });

  final String title;
  final String label;
  final String initial;
  final String? hint;
  final TextInputType? keyboard;

  @override
  State<_TextPromptDialog> createState() => _TextPromptDialogState();
}

class _TextPromptDialogState extends State<_TextPromptDialog> {
  late final TextEditingController _c =
      TextEditingController(text: widget.initial);

  @override
  void dispose() {
    _c.dispose();
    super.dispose();
  }

  void _submit() => Navigator.of(context).pop(_c.text);

  @override
  Widget build(BuildContext context) {
    return AlertDialog(
      title: Text(widget.title),
      content: TextField(
        controller: _c,
        autofocus: true,
        keyboardType: widget.keyboard,
        decoration:
            InputDecoration(labelText: widget.label, hintText: widget.hint),
        onSubmitted: (_) => _submit(),
      ),
      actions: [
        TextButton(
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Cancel')),
        FilledButton(onPressed: _submit, child: const Text('OK')),
      ],
    );
  }
}
