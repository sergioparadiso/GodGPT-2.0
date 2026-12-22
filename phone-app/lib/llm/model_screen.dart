import 'dart:io';

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';

import 'llm_gemma.dart';
import 'phone_llm.dart';

/// Pick, download, load, unload and delete on-device models.
class ModelScreen extends StatefulWidget {
  const ModelScreen({super.key});

  @override
  State<ModelScreen> createState() => _ModelScreenState();
}

class _ModelScreenState extends State<ModelScreen> {
  final PhoneLlm _llm = PhoneLlm.instance;
  final _url = TextEditingController();
  final _token = TextEditingController();
  List<File> _files = const [];
  final Map<String, int> _sizes = {};
  String? _dir;
  bool _picking = false;

  @override
  void initState() {
    super.initState();
    _refresh();
  }

  @override
  void dispose() {
    _url.dispose();
    _token.dispose();
    super.dispose();
  }

  Future<void> _refresh() async {
    try {
      final dir = await GemmaLlm.modelsDir();
      final files = await GemmaLlm.listModels();
      final sizes = <String, int>{};
      for (final f in files) {
        try {
          sizes[f.path] = await f.length();
        } catch (_) {}
      }
      if (!mounted) return;
      setState(() {
        _dir = dir.path;
        _files = files;
        _sizes
          ..clear()
          ..addAll(sizes);
      });
    } catch (e) {
      _snack('Cannot read models folder: $e');
    }
  }

  void _snack(String msg) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));
  }

  static String _fmtSize(int? b) {
    if (b == null) return '';
    if (b >= 1 << 30) return '${(b / (1 << 30)).toStringAsFixed(2)} GB';
    if (b >= 1 << 20) return '${(b / (1 << 20)).toStringAsFixed(0)} MB';
    return '${(b / 1024).toStringAsFixed(0)} KB';
  }

  Future<void> _load(String path) async {
    final ok = await _llm.loadModel(path);
    if (!ok) _snack(_llm.error ?? 'Load failed');
  }

  Future<void> _pick() async {
    setState(() => _picking = true);
    try {
      final f = await FilePicker.pickFile(dialogTitle: 'Pick a .litertlm model');
      final path = f?.path;
      if (path == null) return;
      if (!path.toLowerCase().endsWith(GemmaLlm.modelExt)) {
        _snack('Pick a ${GemmaLlm.modelExt} file');
        return;
      }
      final ok = await _llm.importModel(path);
      await _refresh();
      if (!ok) _snack(_llm.error ?? 'Import failed');
    } catch (e) {
      _snack('Pick failed: $e');
    } finally {
      if (mounted) setState(() => _picking = false);
    }
  }

  Future<void> _download() async {
    final url = _url.text.trim();
    if (url.isEmpty) {
      _snack('Enter a model URL');
      return;
    }
    final ok = await _llm.downloadModel(url, hfToken: _token.text.trim());
    await _refresh();
    if (!ok) _snack(_llm.error ?? 'Download failed');
  }

  Future<void> _delete(String path) async {
    final yes = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Delete model?'),
        content: Text(GemmaLlm.baseName(path)),
        actions: [
          TextButton(
              onPressed: () => Navigator.pop(ctx, false),
              child: const Text('Cancel')),
          TextButton(
              onPressed: () => Navigator.pop(ctx, true),
              child: const Text('Delete')),
        ],
      ),
    );
    if (yes != true) return;
    await _llm.deleteModel(path);
    await _refresh();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('On-device model'),
        actions: [
          IconButton(
              onPressed: _refresh,
              icon: const Icon(Icons.refresh),
              tooltip: 'Rescan'),
        ],
      ),
      body: ListenableBuilder(
        listenable: _llm,
        builder: (context, _) {
          final busy = _llm.loading || _llm.downloadProgress != null || _picking;
          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              _statusCard(context),
              const SizedBox(height: 16),
              Text('Models on this phone',
                  style: Theme.of(context).textTheme.titleMedium),
              if (_dir != null)
                Padding(
                  padding: const EdgeInsets.only(top: 4, bottom: 8),
                  child: SelectableText(_dir!,
                      style: Theme.of(context).textTheme.bodySmall),
                ),
              if (_files.isEmpty)
                const Padding(
                  padding: EdgeInsets.symmetric(vertical: 8),
                  child: Text('No .litertlm files yet. Pick or download one.'),
                ),
              for (final f in _files)
                Card(
                  child: ListTile(
                    leading: Icon(_llm.modelPath == f.path
                        ? Icons.check_circle
                        : Icons.memory),
                    title: Text(GemmaLlm.baseName(f.path)),
                    subtitle: Text(_fmtSize(_sizes[f.path])),
                    onTap: busy || _llm.modelPath == f.path
                        ? null
                        : () => _load(f.path),
                    trailing: IconButton(
                      icon: const Icon(Icons.delete_outline),
                      tooltip: 'Delete',
                      onPressed: busy ? null : () => _delete(f.path),
                    ),
                  ),
                ),
              const SizedBox(height: 8),
              FilledButton.icon(
                onPressed: busy ? null : _pick,
                icon: const Icon(Icons.folder_open),
                label: Text(_picking ? 'Copying…' : 'Pick file'),
              ),
              const SizedBox(height: 24),
              Text('Download from URL',
                  style: Theme.of(context).textTheme.titleMedium),
              const SizedBox(height: 8),
              TextField(
                controller: _url,
                enabled: !busy,
                keyboardType: TextInputType.url,
                decoration: const InputDecoration(
                  labelText: 'Model URL (.litertlm)',
                  hintText:
                      'https://huggingface.co/<repo>/resolve/main/<file>.litertlm',
                  border: OutlineInputBorder(),
                ),
              ),
              const SizedBox(height: 8),
              TextField(
                controller: _token,
                enabled: !busy,
                obscureText: true,
                decoration: const InputDecoration(
                  labelText: 'HuggingFace token (optional, for gated models)',
                  border: OutlineInputBorder(),
                ),
              ),
              const SizedBox(height: 8),
              if (_llm.downloadProgress != null) ...[
                LinearProgressIndicator(
                    value: _llm.downloadProgress! > 0
                        ? _llm.downloadProgress
                        : null),
                const SizedBox(height: 4),
                Text(
                    'Downloading… ${(_llm.downloadProgress! * 100).toStringAsFixed(1)}%'),
                const SizedBox(height: 8),
              ],
              FilledButton.icon(
                onPressed: busy ? null : _download,
                icon: const Icon(Icons.download),
                label: const Text('Download'),
              ),
            ],
          );
        },
      ),
    );
  }

  Widget _statusCard(BuildContext context) {
    final String status;
    if (_llm.downloadProgress != null) {
      status = 'Downloading…';
    } else if (_llm.loading) {
      status = 'Loading…';
    } else if (_llm.ready) {
      status = 'Ready';
    } else {
      status = 'No model loaded';
    }
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(_llm.modelName ?? 'No model',
                style: Theme.of(context).textTheme.titleLarge),
            const SizedBox(height: 4),
            Row(children: [
              if (_llm.loading)
                const Padding(
                  padding: EdgeInsets.only(right: 8),
                  child: SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(strokeWidth: 2)),
                ),
              Text(status),
            ]),
            if (_llm.error != null) ...[
              const SizedBox(height: 8),
              Text(_llm.error!,
                  style: TextStyle(color: Theme.of(context).colorScheme.error)),
            ],
            if (_llm.ready) ...[
              const SizedBox(height: 8),
              OutlinedButton.icon(
                onPressed: _llm.loading ? null : _llm.unloadModel,
                icon: const Icon(Icons.eject),
                label: const Text('Unload'),
              ),
            ],
          ],
        ),
      ),
    );
  }
}
