import 'dart:async';

import 'package:flutter/material.dart';

import '../net/api_client.dart' show ApiException;
import 'chat_api.dart' show McpServer, thinkLabel, thinkLevels;
import '../theme.dart';
import 'chat_controller.dart';
import 'chat_models.dart' show jInt, jStr;
import 'chat_widgets.dart' show ErrorRow, openLink;
import 'free_order_editor.dart';

/// The full settings sheet: the same /api/config the VS Code Settings tab and
/// the /m page use (mobile.py:2845-3475). Only changed keys are sent on save;
/// 404/403 anywhere reads "not available over the phone link", never silence.
class SettingsSheet extends StatefulWidget {
  const SettingsSheet({super.key, required this.ctl});
  final ChatController ctl;

  static Future<void> open(BuildContext context, ChatController ctl) =>
      showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        useSafeArea: true,
        builder: (_) => SettingsSheet(ctl: ctl),
      );

  @override
  State<SettingsSheet> createState() => _SettingsSheetState();
}

class _SettingsSheetState extends State<SettingsSheet> {
  static const _providers = ['openai', 'ollama', 'claude-cli', 'free'];

  bool _loading = true;
  String _loadError = '';
  Map<String, dynamic> _c = const {};

  // Form state (the tracked fields, mobile.py:2863-2865).
  String _provider = 'openai';
  String _baseUrl = '';
  String _model = '';
  String _apiKey = '';
  String _safety = 'ask';
  String _toolMode = 'auto';
  String _temperature = '';
  String _maxTokens = '';
  String _maxSteps = '';
  String _requestTimeout = '';
  String _numCtx = '';
  bool _vision = false;
  // Project default thinking level; shown only when /api/config has 'think'.
  String _think = 'auto';
  bool _thinkKnown = false;
  bool _resumeSession = false;
  String _profile = '';
  String _scope = ''; // '' = the server's default

  // Free pool.
  List<Map<String, dynamic>> _presets = const [];
  String _presetsError = '';
  final Map<String, bool> _poolInclude = {};
  final Map<String, String> _poolKeys = {};
  final Map<String, bool> _poolRemoveKey = {};
  final Map<String, String> _poolAccounts = {};
  List<String> _freeExclude = const [];

  // Model list suggestions.
  List<String> _modelSuggestions = const [];
  String _modelHint = '';

  /// Presets ticked for 'Create profiles'.
  final Set<String> _createTicked = {};

  /// The preset picked to fill the fields; 'free' = the free pool.
  String _preset = '';

  // Text fields keep their own text: a new number makes them read the state.
  int _formGen = 0;
  int _urlGen = 0;

  // Loaded once; the SSE mcp event then keeps ctl.mcpServers fresh.
  List<McpServer> _mcp = const [];
  String _mcpError = '';

  String _msg = '';
  bool _msgBad = false;
  bool _saving = false;
  bool _applyingProfile = false;

  @override
  void initState() {
    super.initState();
    _load();
    _loadMcp();
  }

  Future<void> _loadMcp() async {
    try {
      final list = await widget.ctl.api.mcp();
      if (mounted) setState(() => _mcp = list);
    } on ApiException catch (e) {
      if (mounted) setState(() => _mcpError = _friendly(e));
    } catch (e) {
      if (mounted) setState(() => _mcpError = 'could not load them: $e');
    }
  }

  /// A save or profile reply may carry the new config; if not, ask for it.
  Future<void> _refill(Map<String, dynamic> reply) async {
    final c = reply.containsKey('provider')
        ? reply
        : await widget.ctl.api.config();
    if (mounted) setState(() => _fill(c));
  }

  /// 404/403 anywhere: the LAN listener refuses some endpoints.
  static String _friendly(ApiException e) =>
      (e.status == 404 || e.status == 403)
          ? 'not available over the phone link'
          : e.message;

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _loadError = '';
    });
    try {
      final c = await widget.ctl.api.config();
      if (!mounted) return;
      _fill(c);
      setState(() => _loading = false);
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        _loadError = _friendly(e);
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        _loadError = 'could not read the settings: $e';
      });
    }
  }

  void _fill(Map<String, dynamic> c) {
    _c = c;
    _formGen++;
    _preset = jStr(c['provider']) == 'free' ? 'free' : '';
    _provider = _pick(_providers, jStr(c['provider']), 'openai');
    _baseUrl = jStr(c['base_url']);
    _model = jStr(c['model']);
    _apiKey = '';
    _safety = _pick(const ['ask', 'auto', 'yolo'], jStr(c['safety']), 'ask');
    _toolMode = _pick(const ['auto', 'native', 'prompt'], jStr(c['tool_mode']), 'auto');
    _temperature = jStr(c['temperature']);
    _maxTokens = jStr(c['max_tokens']);
    _maxSteps = jStr(c['max_steps']);
    _requestTimeout = jStr(c['request_timeout']);
    _numCtx = jStr(c['num_ctx']);
    _vision = c['vision'] == true;
    _thinkKnown = c.containsKey('think');
    _think = _pick(thinkLevels, jStr(c['think']), 'auto');
    _resumeSession = c['resume_session'] == true;
    _profile = jStr(c['profile']);
    final src = c['config_sources'];
    if (src is Map && src['isolated'] != true) {
      _scope = jStr(src['save_default']).isEmpty ? 'user' : jStr(src['save_default']);
    } else {
      _scope = '';
    }
    _freeExclude = c['free_exclude'] is List
        ? [for (final e in c['free_exclude'] as List) jStr(e)]
        : const [];
    _loadPresets();
    _loadModels();
  }

  static String _pick(List<String> opts, String v, String fallback) =>
      opts.contains(v) ? v : fallback;

  static List<Map<String, dynamic>> _maps(Object? v) => v is List
      ? [
          for (final e in v)
            if (e is Map) Map<String, dynamic>.from(e),
        ]
      : const [];

  Future<void> _loadPresets() async {
    try {
      final list = await widget.ctl.api.providers();
      if (!mounted) return;
      setState(() {
        _presets = list;
        _presetsError = '';
        _poolInclude.clear();
        for (final p in list) {
          final id = jStr(p['id']);
          if (id.isEmpty) continue;
          _poolInclude[id] = !_freeExclude.contains(id);
        }
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() => _presetsError = _friendly(e));
    } catch (e) {
      if (!mounted) return;
      setState(() => _presetsError = 'could not load the provider presets: $e');
    }
  }

  Future<void> _loadModels() async {
    if (_provider == 'free') {
      setState(() => _modelHint = 'auto switches across the ready free providers');
      return;
    }
    setState(() => _modelHint = 'asking the server for its models…');
    try {
      final list = await widget.ctl.api.listModels(
        provider: _provider,
        baseUrl: _baseUrl.trim(),
        apiKey: _apiKey.isEmpty ? null : _apiKey,
      );
      if (!mounted) return;
      setState(() {
        _modelSuggestions = list.models;
        _modelHint = '${list.models.length} models on the server · blank = its default';
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() => _modelHint = 'could not list models: ${_friendly(e)}');
    } catch (e) {
      if (!mounted) return;
      setState(() => _modelHint = 'could not list models: $e');
    }
  }

  Future<void> _useProfile(String name) async {
    if (name.isEmpty || _applyingProfile) return;
    setState(() {
      _applyingProfile = true;
      _msg = 'applying "$name"…';
      _msgBad = false;
    });
    try {
      await _refill(await widget.ctl.api.useProfile(name));
      if (!mounted) return;
      unawaited(widget.ctl.refreshState());
      setState(() {
        _applyingProfile = false;
        _msg = 'now using "$name"';
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _applyingProfile = false;
        _msg = _friendly(e);
        _msgBad = true;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _applyingProfile = false;
        _msg = 'could not reach the PC: $e';
        _msgBad = true;
      });
    }
  }

  Future<void> _save() async {
    if (_saving) return;
    final c = _c;
    final body = <String, dynamic>{};
    void track(String k, Object? now, Object? orig) {
      if (now != orig) body[k] = now;
    }

    track('provider', _provider, jStr(c['provider']));
    track('base_url', _baseUrl.trim(), jStr(c['base_url']));
    track('model', _model.trim(), jStr(c['model']));
    if (_apiKey.isNotEmpty) body['api_key'] = _apiKey;
    track('safety', _safety, jStr(c['safety']));
    track('tool_mode', _toolMode, jStr(c['tool_mode']));
    final bad = <String>[];
    void trackNum(String k, String label, String text, {bool whole = true}) {
      final t = text.trim();
      if (t == jStr(c[k])) return;
      final num? n = whole ? int.tryParse(t) : double.tryParse(t);
      if (n == null) {
        bad.add(label);
      } else {
        body[k] = n;
      }
    }

    trackNum('temperature', 'Temperature', _temperature, whole: false);
    trackNum('max_tokens', 'Max reply tokens', _maxTokens);
    trackNum('max_steps', 'Max steps per run', _maxSteps);
    trackNum('request_timeout', 'Request timeout', _requestTimeout,
        whole: false);
    trackNum('num_ctx', 'Context', _numCtx);
    if (bad.isNotEmpty) {
      setState(() {
        _msg = 'not a valid number: ${bad.join(', ')}';
        _msgBad = true;
      });
      return;
    }
    track('vision', _vision, c['vision'] == true);
    if (_thinkKnown) {
      track('think', _think, _pick(thinkLevels, jStr(c['think']), 'auto'));
    }
    track('resume_session', _resumeSession, c['resume_session'] == true);

    // Free pool: keys only ever go up; '' removes one.
    if (c['free_keys_set'] is List) {
      final keys = <String, dynamic>{};
      for (final p in _presets) {
        final id = jStr(p['id']);
        if (id.isEmpty) continue;
        if (_poolRemoveKey[id] == true) {
          keys[id] = '';
        } else if (_poolKeys[id]?.isNotEmpty == true) {
          keys[id] = _poolKeys[id]!;
        }
      }
      if (keys.isNotEmpty) body['free_keys'] = keys;
      final accts = <String, dynamic>{};
      final origAccts = c['free_accounts'] is Map
          ? Map<String, dynamic>.from(c['free_accounts'] as Map)
          : <String, dynamic>{};
      var acctChanged = false;
      accts.addAll(origAccts);
      for (final p in _presets) {
        final id = jStr(p['id']);
        final v = _poolAccounts[id]?.trim();
        if (id.isEmpty || v == null) continue;
        if (v != jStr(origAccts[id])) {
          accts[id] = v;
          acctChanged = true;
        }
      }
      if (acctChanged) body['free_accounts'] = accts;
      if (_presets.isNotEmpty) {
        final x = <String>{
          for (final p in _presets)
            if (_poolInclude[p['id']] != true) jStr(p['id']),
          ..._freeExclude.where((id) => !_presets.any((p) => jStr(p['id']) == id)),
        }.toList()
          ..sort();
        final orig = [..._freeExclude]..sort();
        if (x.length != orig.length ||
            !List.generate(x.length, (i) => x[i] == orig[i]).every((b) => b)) {
          body['free_exclude'] = x;
        }
      }
    }

    if (body.isEmpty) {
      setState(() {
        _msg = 'nothing changed';
        _msgBad = false;
      });
      return;
    }
    if (_scope.isNotEmpty) body['scope'] = _scope;
    setState(() {
      _saving = true;
      _msg = 'saving…';
      _msgBad = false;
    });
    try {
      final r = await widget.ctl.api.saveConfig(body);
      if (!mounted) return;
      _apiKey = '';
      _poolKeys.clear();
      _poolRemoveKey.clear();
      final persistError = jStr(r['persist_error']);
      final written = jStr(r['written']);
      final updated = r['updated'] is List
          ? (r['updated'] as List).map(jStr).where((s) => s.isNotEmpty).join(', ')
          : '';
      await _refill(r);
      if (!mounted) return;
      setState(() {
        _saving = false;
        _msg = persistError.isNotEmpty
            ? persistError
            : 'saved${written.isEmpty ? '' : ' to $written'}: $updated';
        _msgBad = persistError.isNotEmpty;
      });
      unawaited(widget.ctl.refreshState());
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _saving = false;
        _msg = _friendly(e);
        _msgBad = true;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _saving = false;
        _msg = 'could not reach the PC: $e';
        _msgBad = true;
      });
    }
  }

  Future<void> _restartMcp(String name) async {
    setState(() {
      _msg = 'restarting MCP $name…';
      _msgBad = false;
    });
    try {
      final list = await widget.ctl.api.restartMcp(name);
      if (!mounted) return;
      setState(() {
        _mcp = list;
        _msg = 'MCP $name restarted';
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _msg = 'MCP $name: ${_friendly(e)}';
        _msgBad = true;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _msg = 'MCP $name: could not reach the PC ($e)';
        _msgBad = true;
      });
    }
  }

  Future<void> _createProfiles() async {
    final items = <Map<String, dynamic>>[];
    final missing = <String>[];
    for (final p in _presets) {
      final id = jStr(p['id']);
      if (id.isEmpty || !_createTicked.contains(id)) continue;
      final it = <String, dynamic>{'id': id};
      final key = _poolKeys[id]?.trim() ?? '';
      if (key.isNotEmpty) {
        it['api_key'] = key;
      } else if (p['keyless'] != true && p['has_env_key'] != true) {
        missing.add('${jStr(p['label']).isEmpty ? id : jStr(p['label'])} needs a key');
      }
      final acct = _poolAccounts[id]?.trim() ?? '';
      if (acct.isNotEmpty) {
        it['account_id'] = acct;
      } else if (_needsAccount(p)) {
        missing.add(
            '${jStr(p['label']).isEmpty ? id : jStr(p['label'])} needs an Account ID');
      }
      items.add(it);
    }
    if (items.isEmpty) {
      setState(() {
        _msg = 'tick at least one preset';
        _msgBad = true;
      });
      return;
    }
    if (missing.isNotEmpty) {
      setState(() {
        _msg = missing.join('; ');
        _msgBad = true;
      });
      return;
    }
    setState(() {
      _msg = 'creating profiles…';
      _msgBad = false;
    });
    try {
      await widget.ctl.api.saveProviderProfiles(items);
      if (!mounted) return;
      _poolKeys.clear();
      _createTicked.clear();
      final c = await widget.ctl.api.config();
      if (!mounted) return;
      _fill(c);
      setState(() => _msg = 'profiles created');
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _msg = 'could not create profiles: ${_friendly(e)}';
        _msgBad = true;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _msg = 'could not create profiles: $e';
        _msgBad = true;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    return Padding(
      padding: EdgeInsets.only(bottom: MediaQuery.of(context).viewInsets.bottom),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(16, 12, 8, 0),
            child: Row(
              children: [
                Expanded(
                    child: Text('Settings', style: theme.textTheme.titleLarge)),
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
              padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
              child: _loading
                  ? const Padding(
                      padding: EdgeInsets.all(24),
                      child: Center(child: CircularProgressIndicator()),
                    )
                  : _loadError.isNotEmpty
                      ? ErrorRow(text: 'could not read the settings: $_loadError')
                      : _form(theme, cs),
            ),
          ),
        ],
      ),
    );
  }

  Widget _form(ThemeData theme, ColorScheme cs) {
    final c = _c;
    final profiles = _maps(c['profiles']);
    final warnings = <String>[
      for (final w in c['warnings'] is List ? c['warnings'] as List : const [])
        jStr(w),
      if (jStr(c['config_error']).isNotEmpty) jStr(c['config_error']),
    ];
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text('folder: ${jStr(c['root']).isEmpty ? '?' : jStr(c['root'])}',
            style: theme.textTheme.bodySmall),
        if (warnings.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: 6),
            child: ErrorRow(text: warnings.join('\n')),
          ),
        if (_msg.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: 6),
            child: Text(_msg,
                style: theme.textTheme.bodySmall
                    ?.copyWith(color: _msgBad ? cs.error : cs.onSurfaceVariant)),
          ),
        _h(theme, 'Model'),
        if (profiles.isNotEmpty)
          _dropdown(
            label: 'Profile',
            value: _profile,
            items: [
              ('', _profile.isEmpty ? "(this folder's own settings)" : ''),
              for (final p in profiles)
                (
                  jStr(p['name']),
                  '${jStr(p['name'])}'
                      '${jStr(p['model']).isEmpty ? '' : ' · ${jStr(p['model']).split('/').last}'}'
                      '${p['builtin'] == true ? ' · built-in' : ''}'
                ),
            ],
            hint: c['profile_modified'] == true
                ? 'changed since "$_profile" was used'
                : 'picking one sets this folder up from it',
            onChanged: (v) => unawaited(_useProfile(v)),
          ),
        if (_presets.isNotEmpty) ..._presetPicker(theme),
        _dropdown(
          label: 'Provider',
          value: _provider,
          items: [for (final p in _providers) (p, p)],
          onChanged: (v) {
            setState(() => _provider = v);
            unawaited(_loadModels());
          },
        ),
        if (_provider != 'free') ...[
          _text(
            label: 'Server URL',
            rev: _urlGen,
            value: _baseUrl,
            onChanged: (v) => setState(() => _baseUrl = v),
            onSubmitted: (_) => unawaited(_loadModels()),
          ),
          _text(
            label: 'API key',
            obscure: true,
            value: _apiKey,
            placeholder: c['has_api_key'] == true ? '•••••• set · blank keeps it' : 'not set',
            onChanged: (v) => setState(() => _apiKey = v),
            onSubmitted: (_) => unawaited(_loadModels()),
          ),
        ],
        _text(
          label: 'Model',
          value: _model,
          hint: _modelHint,
          placeholder: 'blank = the server\'s default model',
          suggestions: _modelSuggestions,
          onChanged: (v) => setState(() => _model = v),
        ),
        if (_presetsError.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: 6),
            child: ErrorRow(text: _presetsError),
          ),
        if (_provider == 'free' && _presets.isNotEmpty) _freePool(theme),
        if (_presets.isNotEmpty) _createProfilesSection(theme),
        _h(theme, 'Behaviour'),
        _dropdown(
          label: 'Safety',
          value: _safety,
          items: const [
            ('ask', 'ask: approve each risky step'),
            ('auto', 'auto: run, block dangerous ones'),
            ('yolo', 'yolo: run everything'),
          ],
          onChanged: (v) => setState(() => _safety = v),
        ),
        Row(
          children: [
            Expanded(
                child: _text(
                    label: 'Temperature',
                    value: _temperature,
                    number: true,
                    onChanged: (v) => setState(() => _temperature = v))),
            const SizedBox(width: 8),
            Expanded(
                child: _text(
                    label: 'Max reply tokens',
                    value: _maxTokens,
                    number: true,
                    hint: '0 = server default',
                    onChanged: (v) => setState(() => _maxTokens = v))),
          ],
        ),
        Row(
          children: [
            Expanded(
                child: _text(
                    label: 'Max steps per run',
                    value: _maxSteps,
                    number: true,
                    onChanged: (v) => setState(() => _maxSteps = v))),
            const SizedBox(width: 8),
            Expanded(
                child: _text(
                    label: 'Request timeout (s)',
                    value: _requestTimeout,
                    number: true,
                    onChanged: (v) => setState(() => _requestTimeout = v))),
          ],
        ),
        Row(
          children: [
            Expanded(
                child: _dropdown(
                    label: 'Tool calls',
                    value: _toolMode,
                    items: const [
                      ('auto', 'auto'),
                      ('native', 'native'),
                      ('prompt', 'prompt'),
                    ],
                    onChanged: (v) => setState(() => _toolMode = v))),
            const SizedBox(width: 8),
            Expanded(
                child: _text(
                    label: 'Context (tokens)',
                    value: _numCtx,
                    number: true,
                    onChanged: (v) => setState(() => _numCtx = v))),
          ],
        ),
        SwitchListTile(
          dense: true,
          contentPadding: EdgeInsets.zero,
          title: const Text('Model can see images'),
          value: _vision,
          onChanged: (v) => setState(() => _vision = v),
        ),
        if (_thinkKnown)
          _dropdown(
              label: 'Thinking (default for chats)',
              value: _think,
              items: [for (final l in thinkLevels) (l, thinkLabel(l))],
              onChanged: (v) => setState(() => _think = v)),
        SwitchListTile(
          dense: true,
          contentPadding: EdgeInsets.zero,
          title: const Text('Continue the last conversation on restart'),
          value: _resumeSession,
          onChanged: (v) => setState(() => _resumeSession = v),
        ),
        _h(theme, 'MCP servers'),
        // E8: an mcp event repaints this section only.
        ListenableBuilder(
          listenable: widget.ctl,
          builder: (context, _) => _mcpList(theme, cs),
        ),
        if (_scope.isNotEmpty) ...[
          _h(theme, 'Save for'),
          SegmentedButton<String>(
            segments: const [
              ButtonSegment(value: 'project', label: Text('this folder')),
              ButtonSegment(value: 'user', label: Text('all folders')),
            ],
            selected: {_scope},
            onSelectionChanged: (s) => setState(() => _scope = s.first),
          ),
        ],
        const SizedBox(height: 12),
        FilledButton(
          onPressed: _saving ? null : () => unawaited(_save()),
          child: Text(_saving ? 'Saving…' : 'Save'),
        ),
      ],
    );
  }

  Widget _mcpList(ThemeData theme, ColorScheme cs) {
    final live = widget.ctl.mcpServers;
    final mcp = live.isNotEmpty ? live : _mcp;
    if (mcp.isEmpty) {
      return _mcpError.isNotEmpty
          ? ErrorRow(text: _mcpError)
          : Text('no MCP servers configured',
              style: theme.textTheme.bodySmall);
    }
    return Column(
      children: [
        for (final s in mcp)
          ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: Icon(
              s.lastError.isNotEmpty
                  ? Icons.error_outline
                  : (s.running ? Icons.circle : Icons.circle_outlined),
              size: 16,
              color: s.lastError.isNotEmpty
                  ? cs.error
                  : (s.running
                      ? GgColors.of(context).ok
                      : cs.onSurfaceVariant),
            ),
            title: Text(s.name),
            subtitle: Text(
              '${s.tools} tools${s.enabled ? '' : ' · disabled'}'
              '${s.running ? ' · running' : ''}'
              '${s.lastError.isEmpty ? '' : ' · ${s.lastError}'}',
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
            ),
            trailing: TextButton(
              onPressed: () => unawaited(_restartMcp(s.name)),
              child: const Text('Restart'),
            ),
          ),
      ],
    );
  }

  static List<String> _strings(Object? v) =>
      v is List ? [for (final e in v) jStr(e)] : const [];

  static String _presetName(Map<String, dynamic> p) =>
      jStr(p['label']).isEmpty ? jStr(p['id']) : jStr(p['label']);

  /// The preset's URL holds an account id (mobile.py needsAcct).
  static bool _needsAccount(Map<String, dynamic> p) {
    if (jStr(p['base_url']).contains('{account_id}')) return true;
    final n = p['needs'];
    if (n is List) return n.contains('account_id');
    if (n is String) return n.contains('account_id');
    return n is Map && n['account_id'] == true;
  }

  String _account(String id) {
    final saved = _c['free_accounts'];
    return _poolAccounts[id] ?? (saved is Map ? jStr(saved[id]) : '');
  }

  static String _presetUrl(Map<String, dynamic> p, String account) {
    final url = jStr(p['base_url']);
    return account.isEmpty
        ? url
        : url.replaceAll('{account_id}', Uri.encodeComponent(account));
  }

  /// Fills the fields below; Save sends what changed (mobile.py:3321-3342).
  void _pickPreset(String id) {
    setState(() {
      _preset = id;
      if (id == 'free') {
        _provider = 'free';
        _baseUrl = '';
        _model = 'auto';
      } else {
        final p = _presets.where((p) => jStr(p['id']) == id).firstOrNull;
        if (p == null) return;
        _provider = _pick(_providers, jStr(p['provider']), 'openai');
        _baseUrl = _presetUrl(p, _account(id).trim());
        _model = jStr(p['model']);
        _toolMode = _pick(
            const ['auto', 'native', 'prompt'], jStr(p['tool_mode']), _toolMode);
        final context = jInt(p['context']);
        if (context > 0) _numCtx = '$context';
        _vision = p['vision'] == true;
      }
      _formGen++;
    });
    unawaited(_loadModels());
  }

  List<Widget> _presetPicker(ThemeData theme) {
    final p = _presets.where((p) => jStr(p['id']) == _preset).firstOrNull;
    return [
      _dropdown(
        label: 'Free provider preset',
        value: _preset,
        items: [
          ('', '(none: fill the fields by hand)'),
          ('free', 'Free (auto-switch all)'),
          for (final p in _presets)
            if (jStr(p['id']).isNotEmpty && jStr(p['id']) != 'free')
              (jStr(p['id']), _presetName(p)),
        ],
        hint: 'fills the fields below; Save keeps them',
        onChanged: _pickPreset,
      ),
      if (p != null) ...[
        if (jStr(p['notes']).isNotEmpty)
          Text(jStr(p['notes']), style: theme.textTheme.bodySmall),
        if (_needsAccount(p))
          _text(
            label: 'Account ID',
            value: _account(_preset),
            hint: 'goes into the server URL',
            onChanged: (v) => setState(() {
              _poolAccounts[_preset] = v;
              _baseUrl = _presetUrl(p, v.trim());
              _urlGen++;
            }),
            onSubmitted: (_) => unawaited(_loadModels()),
          ),
        _keyLink(p),
      ],
    ];
  }

  Widget _keyLink(Map<String, dynamic> p) {
    final url = jStr(p['key_url']);
    if (p['keyless'] == true || !url.startsWith('http')) {
      return const SizedBox.shrink();
    }
    return Align(
      alignment: Alignment.centerLeft,
      child: TextButton(
        onPressed: () => unawaited(openLink(context, url)),
        child: const Text('Get a free key'),
      ),
    );
  }

  /// Key and account id of one preset.
  List<Widget> _presetFields(Map<String, dynamic> p) {
    final id = jStr(p['id']);
    final set = _c['free_keys_set'];
    final hasKey =
        p['has_free_key'] == true || (set is List && set.contains(id));
    return [
      if (p['keyless'] != true)
        _text(
          label: 'Key',
          obscure: true,
          value: _poolKeys[id] ?? '',
          placeholder: hasKey
              ? '•••••• set · blank keeps it'
              : p['has_env_key'] == true
                  ? 'key in env · blank uses it'
                  : 'paste the key',
          onChanged: (v) => setState(() => _poolKeys[id] = v),
        ),
      if (_needsAccount(p))
        _text(
          label: 'Account ID',
          value: _account(id),
          onChanged: (v) => setState(() => _poolAccounts[id] = v),
        ),
      _keyLink(p),
    ];
  }

  Widget _freePool(ThemeData theme) {
    final cs = theme.colorScheme;
    final orders = _c['free_models'];
    final keysSet = _c['free_keys_set'] is List
        ? [for (final e in _c['free_keys_set'] as List) jStr(e)]
        : <String>[];
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        const SizedBox(height: 8),
        Text('Free pool', style: theme.textTheme.titleSmall),
        Text('tried in this order; keys go to the PC and are not shown again',
            style: theme.textTheme.bodySmall),
        for (final p in _presets)
          Padding(
            padding: const EdgeInsets.only(top: 8),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Expanded(
                      child: Text(
                        jStr(p['label']).isEmpty ? jStr(p['id']) : jStr(p['label']),
                        style: theme.textTheme.bodyMedium,
                      ),
                    ),
                    Text(
                      p['free_ready'] == true ? 'ready' : 'not ready',
                      style: theme.textTheme.bodySmall?.copyWith(
                          color: p['free_ready'] == true
                              ? cs.onSurfaceVariant
                              : cs.error),
                    ),
                    if (keysSet.contains(jStr(p['id'])) || p['has_free_key'] == true)
                      Padding(
                        padding: const EdgeInsets.only(left: 6),
                        child: Text('key set', style: theme.textTheme.bodySmall),
                      ),
                  ],
                ),
                if (jStr(p['free_reason']).isNotEmpty)
                  Text(jStr(p['free_reason']), style: theme.textTheme.bodySmall),
                SwitchListTile(
                  dense: true,
                  contentPadding: EdgeInsets.zero,
                  title: const Text('include in the pool'),
                  value: _poolInclude[jStr(p['id'])] != false,
                  onChanged: (v) =>
                      setState(() => _poolInclude[jStr(p['id'])] = v),
                ),
                ..._presetFields(p),
                if (keysSet.contains(jStr(p['id'])))
                  SwitchListTile(
                    dense: true,
                    contentPadding: EdgeInsets.zero,
                    title: const Text('remove the saved key'),
                    value: _poolRemoveKey[jStr(p['id'])] == true,
                    onChanged: (v) =>
                        setState(() => _poolRemoveKey[jStr(p['id'])] = v),
                  ),
                if (p['free_ready'] == true && orders is Map)
                  FreeOrderEditor(
                    key: ValueKey('order ${jStr(p['id'])}'),
                    ctl: widget.ctl,
                    preset: jStr(p['id']),
                    saved: _strings(orders[p['id']]),
                    defaults: _strings(p['models']),
                  ),
              ],
            ),
          ),
      ],
    );
  }

  Widget _createProfilesSection(ThemeData theme) {
    return ExpansionTile(
      tilePadding: EdgeInsets.zero,
      title: const Text('Create profiles from presets'),
      children: [
        Align(
          alignment: Alignment.centerLeft,
          child: Text(
            'one profile per ticked preset; keys go to the PC and are not shown again',
            style: theme.textTheme.bodySmall,
          ),
        ),
        for (final p in _presets) ...[
          SwitchListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            title: Text(_presetName(p)),
            value: _createTicked.contains(jStr(p['id'])),
            onChanged: (v) => setState(() => v
                ? _createTicked.add(jStr(p['id']))
                : _createTicked.remove(jStr(p['id']))),
          ),
          if (_createTicked.contains(jStr(p['id']))) ..._presetFields(p),
        ],
        Align(
          alignment: Alignment.centerLeft,
          child: TextButton(
            onPressed: () => unawaited(_createProfiles()),
            child: const Text('Create profiles'),
          ),
        ),
      ],
    );
  }

  Widget _h(ThemeData theme, String t) => Padding(
        padding: const EdgeInsets.only(top: 14, bottom: 4),
        child: Text(t, style: theme.textTheme.titleSmall),
      );

  Widget _dropdown({
    required String label,
    required String value,
    required List<(String, String)> items,
    String hint = '',
    required void Function(String) onChanged,
  }) {
    return Padding(
      padding: const EdgeInsets.only(top: 8),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          DropdownButtonFormField<String>(
            key: ValueKey('$_formGen $label'),
            isExpanded: true,
            initialValue: items.any((i) => i.$1 == value) ? value : null,
            isDense: true,
            decoration: InputDecoration(labelText: label, helperText: hint.isEmpty ? null : hint),
            items: [
              for (final (v, l) in items)
                DropdownMenuItem(value: v, child: Text(l, overflow: TextOverflow.ellipsis)),
            ],
            onChanged: (v) => onChanged(v ?? ''),
          ),
        ],
      ),
    );
  }

  Widget _text({
    required String label,
    required String value,
    required void Function(String) onChanged,
    void Function(String)? onSubmitted,
    String hint = '',
    String placeholder = '',
    bool obscure = false,
    bool number = false,
    List<String> suggestions = const [],
    int rev = 0,
  }) {
    return Padding(
      padding: const EdgeInsets.only(top: 8),
      child: Autocomplete<String>(
        key: ValueKey('$_formGen $label $rev'),
        initialValue: TextEditingValue(text: value),
        optionsBuilder: (textEditingValue) => suggestions
            .where((s) =>
                textEditingValue.text.isEmpty ||
                s.toLowerCase().contains(textEditingValue.text.toLowerCase()))
            .take(20),
        onSelected: (v) => onChanged(v),
        fieldViewBuilder: (context, controller, focusNode, onFieldSubmitted) =>
            TextField(
          controller: controller,
          focusNode: focusNode,
          obscureText: obscure,
          autocorrect: false,
          keyboardType: number ? TextInputType.number : null,
          decoration: InputDecoration(
            labelText: label,
            hintText: placeholder,
            helperText: hint.isEmpty ? null : hint,
            isDense: true,
          ),
          onChanged: onChanged,
          onSubmitted: onSubmitted ?? (_) => onFieldSubmitted(),
        ),
      ),
    );
  }
}