import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';

import 'chat_api.dart';
import 'chat_models.dart';

/// Decodes a data: URL to bytes, or null when it is not a real inline image
/// (a history stub whose bytes were not kept on disk, or a missing file).
/// Same rule as the /m page's imgSrc (mobile.py:655-666).
Uint8List? imageDataUrlOrNull(String dataUrl) {
  final u = dataUrl;
  if (u.length <= 11 ||
      !u.substring(0, 11).toLowerCase().startsWith('data:image/') ||
      u.indexOf(';base64,') <= 0 ||
      u.contains('omitted from the disk copy')) {
    return null;
  }
  try {
    return base64Decode(u.substring(u.indexOf(';base64,') + 8));
  } on FormatException {
    return null;
  }
}

/// Loads the bytes of one image: data URL first, else [ChatApi.imageBytes]
/// (the pinned client: Image.network cannot use the cert pin).
Future<Uint8List> loadTranscriptImage(ChatApi api, ChatImage img) async {
  final url = img.url ?? '';
  if (url.isNotEmpty) return api.imageBytes(url);
  final bytes = imageDataUrlOrNull(img.dataUrl ?? '');
  if (bytes == null) throw const FormatException('image not kept');
  return bytes;
}

/// A transcript thumbnail. Tap opens the full-screen viewer. A stub or a
/// missing file becomes a chip, never a broken image (mobile.py:667-688).
class ImageView extends StatefulWidget {
  const ImageView({
    super.key,
    required this.api,
    required this.image,
    this.size = 84,
  });
  final ChatApi api;
  final ChatImage image;
  final double size;

  @override
  State<ImageView> createState() => _ImageViewState();
}

class _ImageViewState extends State<ImageView> {
  Uint8List? _bytes;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(ImageView old) {
    super.didUpdateWidget(old);
    if (old.image.url != widget.image.url ||
        old.image.dataUrl != widget.image.dataUrl) {
      _bytes = null;
      _error = null;
      _load();
    }
  }

  Future<void> _load() async {
    try {
      final bytes = await loadTranscriptImage(widget.api, widget.image);
      if (mounted) setState(() => _bytes = bytes);
    } catch (e) {
      if (mounted) setState(() => _error = '$e');
    }
  }

  @override
  Widget build(BuildContext context) {
    final img = widget.image;
    final name = (img.name ?? '').isEmpty ? 'image' : img.name!;
    // Decoded once in _load, never here: build runs on every streamed delta.
    final bytes = _bytes;
    // a stub (bytes not kept on disk) becomes a chip, never a broken img
    if (_error != null) {
      return _chip(
          name, (img.url ?? '').isEmpty ? 'not kept' : 'not available');
    }
    if (bytes == null) {
      return SizedBox(
        width: widget.size,
        height: widget.size,
        child: const Center(
            child: SizedBox(
                width: 16, height: 16, child: CircularProgressIndicator())),
      );
    }
    return GestureDetector(
      onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
        builder: (_) => ImageViewerPage(bytes: bytes, name: name),
      )),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(8),
        child: Image.memory(
          bytes,
          width: widget.size,
          height: widget.size,
          fit: BoxFit.cover,
          gaplessPlayback: true,
          errorBuilder: (context, err, stack) => _chip(name, 'not available'),
        ),
      ),
    );
  }

  Widget _chip(String name, String why) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 6),
      decoration: BoxDecoration(
          color: cs.surfaceContainerHighest,
          borderRadius: BorderRadius.circular(8)),
      child: Text('🖼 $name ($why)',
          style: Theme.of(context)
              .textTheme
              .bodySmall
              ?.copyWith(color: cs.onSurfaceVariant)),
    );
  }
}

/// Full-screen image viewer: pinch/pan via InteractiveViewer, tap anywhere
/// (or the X) closes it (mobile.py:703-711).
class ImageViewerPage extends StatelessWidget {
  const ImageViewerPage({super.key, required this.bytes, this.name = 'image'});
  final Uint8List bytes;
  final String name;

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: Colors.black,
      body: GestureDetector(
        onTap: () => Navigator.of(context).maybePop(),
        child: Stack(
          fit: StackFit.expand,
          children: [
            InteractiveViewer(
              maxScale: 8,
              child: Center(
                child: Image.memory(
                  bytes,
                  fit: BoxFit.contain,
                  gaplessPlayback: true,
                  semanticLabel: name,
                  errorBuilder: (context, err, stack) => Center(
                    child: Text('Could not show $name: $err',
                        style: const TextStyle(color: Colors.white70)),
                  ),
                ),
              ),
            ),
            Positioned(
              top: MediaQuery.paddingOf(context).top + 8,
              right: 8,
              child: IconButton(
                tooltip: 'Close',
                icon: const Icon(Icons.close, color: Colors.white),
                onPressed: () => Navigator.of(context).maybePop(),
              ),
            ),
          ],
        ),
      ),
    );
  }
}