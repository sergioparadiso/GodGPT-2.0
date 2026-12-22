import 'dart:async';

import 'package:flutter/material.dart';

import '../net/api_client.dart' show ApiException;
import 'chat_api.dart' show ChatModelInfo;
import 'chat_controller.dart';
import 'settings_sheet.dart';

/// This chat's own model: `GET`/`POST` `/api/chat/<id>/model`, never the project
/// settings. Mirrors the /m page's `openChatModel` (mobile.py:3476-3558):
/// Project default / one row per profile / a custom model field. A 409 means
/// the chat is running; a returned `note` keeps the sheet open.
class ChatModelPicker extends StatefulWidget {
  const ChatModelPicker({super.key, required this.ctl});
  final ChatController ctl;

  /// Opens the sheet; returns once it is closed.
  static Future<void> open(BuildContext context, ChatController ctl) =>
      showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        builder: (_) => ChatModelPicker(ctl: ctl),
      );

  @override
  State<ChatModelPicker> createState() => _ChatModelPickerState();
}

class _ChatModelPickerState extends State<ChatModelPicker> {
  bool _loading = true;
  String _msg = '';
  bool _msgBad = false;
  bool _sending = false;

  // The GET /api/chat/<id>/model reply, kept as the server sent it.
  Map<String, dynamic> _d = const {};
  Map<String, dynamic> _conf = const {};
  bool _confOk = true;
  final TextEditingController _custom = TextEditingController();

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _custom.dispose();
    super.dispose();
  }

  static String _s(Map<String, dynamic> m, String k) {
    final v = m[k];
    return v == null ? '' : '$v';
  }

  static List<Map<String, dynamic>> _maps(Object? v) => v is List
      ? [
          for (final e in v)
            if (e is Map) Map<String, dynamic>.from(e),
        ]
      : const [];

  static String _why(int status, String message) {
    if (status == 409) return 'chat is running — wait or stop it';
    final old = status == 404
        ? ' (chat closed, or server too old: restart it)'
        : '';
    return '$message$old';
  }

  static String _whyApi(ApiException e) => _why(e.status, e.message);

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _msg = '';
    });
    try {
      final results = await Future.wait<Object>([
        widget.ctl.api.chatModel(widget.ctl.session),
        widget.ctl.api.config(),
      ]);
      if (!mounted) return;
      final d = (results[0] as ChatModelInfo).json;
      final c = results[1] as Map<String, dynamic>;
      setState(() {
        _loading = false;
        _d = d;
        _conf = c;
        _confOk = c['ok'] != false;
        _msg = _confOk ? _s(d, 'note') : _s(c, 'error');
        _msgBad = !_confOk;
        final custom = _isCustom(d, c);
        _custom.text = custom ? _s(d, 'model') : '';
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        _msg = _whyApi(e);
        _msgBad = true;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        _msg = 'could not reach the PC: $e';
        _msgBad = true;
      });
    }
  }

  /// A profile with another model counts as custom (mobile.py:3535).
  bool _isCustom(Map<String, dynamic> d, Map<String, dynamic> c) {
    final override = d['override'] == true;
    if (!override) return false;
    final profile = _s(d, 'profile');
    if (profile.isEmpty) return true;
    for (final p in _maps(c['profiles'])) {
      if (_s(p, 'name') == profile) {
        return _s(p, 'model') != _s(d, 'model');
      }
    }
    return false;
  }

  Future<void> _apply(Map<String, dynamic> body) async {
    if (_sending) return;
    setState(() {
      _sending = true;
      _msg = 'applying…';
      _msgBad = false;
    });
    try {
      final r = await widget.ctl.api.setChatModel(widget.ctl.session, body);
      if (!mounted) return;
      final note = _s(r.json, 'note');
      if (note.isNotEmpty) {
        // Stay open: the note is about this pick (mobile.py:3514).
        setState(() {
          _sending = false;
          _d = r.json;
          _msg = note;
          _msgBad = false;
        });
      } else {
        Navigator.of(context).maybePop();
      }
      unawaited(widget.ctl.refreshState());
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _sending = false;
        _msg = _whyApi(e);
        _msgBad = true;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _sending = false;
        _msg = 'could not reach the PC: $e';
        _msgBad = true;
      });
    }
  }

  void _applyCustom() {
    final v = _custom.text.trim();
    if (v.isEmpty) {
      setState(() {
        _msg = 'type a model name';
        _msgBad = true;
      });
      return;
    }
    final d = _d;
    final profile = _s(d, 'profile');
    if (d['override'] == true && profile.isNotEmpty) {
      // Keeps that profile's key (mobile.py:3551).
      _apply({'profile': profile, 'model': v});
      return;
    }
    final body = <String, dynamic>{
      'provider': _s(d, 'provider'),
      'model': v,
    };
    final base = _s(d, 'base_url');
    if (base.isNotEmpty) body['base_url'] = base;
    _apply(body);
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final d = _d;
    final profiles = _maps(_conf['profiles']);
    final rawDef = d['default'];
    final def = rawDef is Map
        ? Map<String, dynamic>.from(rawDef)
        : <String, dynamic>{};
    final override = d['override'] == true;
    final custom = _isCustom(d, _conf);
    final claudeOff = _conf['claude_enabled'] == false;
    return Padding(
      padding: EdgeInsets.only(
        bottom: MediaQuery.of(context).viewInsets.bottom,
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(16, 12, 8, 0),
            child: Row(
              children: [
                Expanded(
                  child: Text('This chat', style: theme.textTheme.titleLarge),
                ),
                IconButton(
                  tooltip: 'Close',
                  icon: const Icon(Icons.close),
                  onPressed: () => Navigator.of(context).maybePop(),
                ),
              ],
            ),
          ),
          Flexible(
            child: SingleChildScrollView(
              child: Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
                child: _loading
                    ? const Padding(
                        padding: EdgeInsets.all(24),
                        child: Center(child: CircularProgressIndicator()),
                      )
                    : Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          if (_msg.isNotEmpty)
                            Padding(
                              padding: const EdgeInsets.only(bottom: 8),
                              child: Text(
                                _msg,
                                style: theme.textTheme.bodySmall?.copyWith(
                                    color:
                                        _msgBad ? cs.error : cs.onSurfaceVariant),
                              ),
                            ),
                          Text(
                            'Applies to this chat only, from its next message',
                            style: theme.textTheme.bodySmall,
                          ),
                          const SizedBox(height: 8),
                          OutlinedButton(
                            onPressed: () {
                              // close this sheet first, then open Settings
                              // from the navigator (our context goes away)
                              final nav = Navigator.of(context);
                              nav.pop();
                              SettingsSheet.open(nav.context, widget.ctl);
                            },
                            child: const Text('All settings…'),
                          ),
                          const SizedBox(height: 8),
                          _row(
                            label: 'Project default',
                            small: _s(def, 'model').isEmpty
                                ? 'auto'
                                : _s(def, 'model'),
                            on: !override,
                            onTap: () => _apply({'reset': true}),
                          ),
                          for (final p in profiles)
                            _row(
                              label: _s(p, 'name'),
                              small: claudeOff && _s(p, 'provider') == 'claude-cli'
                                  ? 'claude-cli is disabled in Settings'
                                  : (_s(p, 'model').isNotEmpty
                                      ? _s(p, 'model')
                                      : _s(p, 'provider')),
                              on: override && !custom && _s(d, 'profile') == _s(p, 'name'),
                              enabled:
                                  !(claudeOff && _s(p, 'provider') == 'claude-cli'),
                              onTap: () => _apply({'profile': _s(p, 'name')}),
                            ),
                          const SizedBox(height: 8),
                          TextField(
                            controller: _custom,
                            enabled: !_sending,
                            autocorrect: false,
                            decoration: InputDecoration(
                              labelText: 'Custom model',
                              hintText: _s(d, 'model'),
                              helperText: 'on ${_s(d, 'provider').isEmpty ? '?' : _s(d, 'provider')}'
                                  '${_s(d, 'base_url').isEmpty ? '' : ' · ${_s(d, 'base_url')}'}',
                              isDense: true,
                            ),
                          ),
                          const SizedBox(height: 8),
                          FilledButton(
                            onPressed: _sending ? null : _applyCustom,
                            child: const Text('Apply'),
                          ),
                        ],
                      ),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _row({
    required String label,
    required String small,
    required bool on,
    bool enabled = true,
    required VoidCallback onTap,
  }) {
    final theme = Theme.of(context);
    return Opacity(
      opacity: enabled ? 1 : 0.5,
      child: ListTile(
        dense: true,
        contentPadding: EdgeInsets.zero,
        selected: on,
        leading: Icon(on ? Icons.check_circle : Icons.circle_outlined, size: 20),
        title: Text(label, style: theme.textTheme.bodyLarge),
        subtitle: small.isEmpty ? null : Text(small, maxLines: 1, overflow: TextOverflow.ellipsis),
        onTap: enabled && !_sending ? onTap : null,
      ),
    );
  }
}