import 'dart:convert';
import 'dart:typed_data';

import 'package:file_picker/file_picker.dart';

/// OutMedia: image attachment for /api/run or /api/steer.
class OutMedia {
  OutMedia({required this.name, required this.mime, required this.data});

  final String name;
  final String mime;
  final Uint8List data;

  /// Base64-encoded data for JSON body.
  String get dataB64 => base64Encode(data);
}

/// Lets the user pick images. Empty when cancelled; throws when a picture
/// cannot be read, so the composer can say so.
Future<List<OutMedia>> pickImages() async {
  final files = await FilePicker.pickFiles(type: FileType.image);
  return [
    for (final f in files)
      OutMedia(
        name: f.name,
        mime: _mimeFromName(f.name) ?? 'image/jpeg',
        data: await f.readAsBytes(),
      ),
  ];
}

String? _mimeFromName(String name) =>
    switch (name.split('.').last.toLowerCase()) {
      'jpg' || 'jpeg' => 'image/jpeg',
      'png' => 'image/png',
      'gif' => 'image/gif',
      'webp' => 'image/webp',
      'bmp' => 'image/bmp',
      _ => null,
    };
