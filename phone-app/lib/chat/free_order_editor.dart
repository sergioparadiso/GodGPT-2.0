import 'dart:async';

import 'package:flutter/material.dart';

import '../net/api_client.dart' show ApiException;
import 'chat_controller.dart';

/// Which models of one free preset are tried first (mobile.py:2983-3210).
/// Every change is saved on its own, not by the settings sheet's Save button.
class FreeOrderEditor extends StatefulWidget {
  const FreeOrderEditor({
    super.key,
    required this.ctl,
    required this.preset,
    required this.saved,
    required this.defaults,
  });
  final ChatController ctl;
  final String preset;

  /// The user's order; empty = the server default.
  final List<String> saved;
  final List<String> defaults;

  @override
  State<FreeOrderEditor> createState() => _FreeOrderEditorState();
}

class _FreeOrderEditorState extends State<FreeOrderEditor> {
  late List<String> _order =
      List.of(widget.saved.isEmpty ? widget.defaults : widget.saved);
  final TextEditingController _add = TextEditingController();
  List<String> _models = const [];
  bool _asked = false;
  bool _saving = false;

  /// The newest list, waiting for the save in flight.
  List<String>? _pending;
  String _status = '';
  bool _bad = false;

  @override
  void dispose() {
    _add.dispose();
    super.dispose();
  }

  void _say(String s, {bool bad = false}) {
    if (!mounted) return;
    setState(() {
      _status = s;
      _bad = bad;
    });
  }

  static String _why(Object e) => e is! ApiException
      ? '$e'
      : (e.status == 404 || e.status == 403)
          ? 'not available over the phone link'
          : e.message;

  Future<void> _loadModels() async {
    if (_asked) return;
    _asked = true;
    _say('loading the model list…');
    try {
      _models = await widget.ctl.api.freeModels(widget.preset);
      _say('');
    } catch (e) {
      _asked = false;
      _say('live model list unavailable: ${_why(e)}', bad: true);
    }
  }

  Future<void> _save(List<String> order) async {
    if (_saving) {
      _pending = order;
      return;
    }
    _saving = true;
    _say('saving…');
    List<String>? next = order;
    while (next != null) {
      _pending = null;
      try {
        await widget.ctl.api.saveConfig({
          'free_models': {widget.preset: next},
        });
        _say(next.isEmpty ? 'saved (reset to default)' : 'saved');
      } catch (e) {
        _say('not saved: ${_why(e)}', bad: true);
      }
      next = _pending;
    }
    _saving = false;
  }

  void _edit(void Function(List<String> order) change) {
    setState(() => change(_order));
    unawaited(_save(List.of(_order)));
  }

  void _addModel(String v) {
    final id = v.trim();
    if (id.isEmpty) return;
    if (_order.contains(id)) {
      _say('$id is already in the list');
      return;
    }
    _add.clear();
    _edit((o) => o.add(id));
  }

  Widget _button(String tip, IconData icon, VoidCallback? onPressed) =>
      IconButton(
        visualDensity: VisualDensity.compact,
        tooltip: tip,
        icon: Icon(icon, size: 18),
        onPressed: onPressed,
      );

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final more = _models.where((m) => !_order.contains(m)).toList();
    return ExpansionTile(
      dense: true,
      tilePadding: EdgeInsets.zero,
      title: Text('Model order · ${_order.firstOrNull ?? '(default)'} first',
          maxLines: 1, overflow: TextOverflow.ellipsis),
      onExpansionChanged: (open) {
        if (open) unawaited(_loadModels());
      },
      children: [
        if (_status.isNotEmpty)
          Align(
            alignment: Alignment.centerLeft,
            child: Text(_status,
                style: theme.textTheme.bodySmall?.copyWith(
                    color: _bad ? theme.colorScheme.error : null)),
          ),
        for (final (i, m) in _order.indexed)
          Row(
            children: [
              Expanded(
                child: Text(i == 0 ? '$m · main' : m,
                    maxLines: 1, overflow: TextOverflow.ellipsis),
              ),
              _button(
                  'Move up',
                  Icons.arrow_upward,
                  i == 0
                      ? null
                      : () => _edit((o) => o.insert(i - 1, o.removeAt(i)))),
              _button(
                  'Move down',
                  Icons.arrow_downward,
                  i == _order.length - 1
                      ? null
                      : () => _edit((o) => o.insert(i + 1, o.removeAt(i)))),
              _button(
                  'Remove', Icons.close, () => _edit((o) => o.remove(m))),
            ],
          ),
        Row(
          children: [
            Expanded(
              child: TextField(
                controller: _add,
                autocorrect: false,
                decoration: const InputDecoration(
                    labelText: 'Add a model id', isDense: true),
                onSubmitted: _addModel,
              ),
            ),
            if (more.isNotEmpty)
              PopupMenuButton<String>(
                tooltip: 'Pick from the live list',
                icon: const Icon(Icons.list),
                onSelected: _addModel,
                itemBuilder: (_) => [
                  for (final m in more) PopupMenuItem(value: m, child: Text(m)),
                ],
              ),
            TextButton(
                onPressed: () => _addModel(_add.text),
                child: const Text('Add')),
            TextButton(
              onPressed: () {
                setState(() => _order = List.of(widget.defaults));
                unawaited(_save(const []));
              },
              child: const Text('Reset'),
            ),
          ],
        ),
      ],
    );
  }
}
