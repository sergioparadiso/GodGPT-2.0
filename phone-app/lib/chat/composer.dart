import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'attachments.dart';
import 'chat_controller.dart';

/// Composer: multiline input with send/steer/stop, swarm toggle, image
/// attachments. Dictate with the keyboard's own mic.
class Composer extends StatefulWidget {
  const Composer({
    super.key,
    required this.ctl,
    required this.controller,
    this.enabled = true,
  });

  final ChatController ctl;
  final TextEditingController controller;
  final bool enabled;

  @override
  State<Composer> createState() => _ComposerState();
}

class _ComposerState extends State<Composer> {
  late final FocusNode _focus = FocusNode(onKeyEvent: _onKey);
  final List<OutMedia> _media = [];
  bool _reading = false;

  /// Send was tapped while pictures were still being read.
  bool _sendNext = false;
  bool _sending = false;

  ChatController get _ctl => widget.ctl;
  TextEditingController get _text => widget.controller;

  @override
  void initState() {
    super.initState();
    _ctl.addListener(_onCtl);
    _text.addListener(_rebuild);
  }

  @override
  void dispose() {
    _ctl.removeListener(_onCtl);
    _text.removeListener(_rebuild);
    _focus.dispose();
    super.dispose();
  }

  void _rebuild() {
    if (mounted) setState(() {});
  }

  void _onCtl() {
    if (!mounted) return;
    // C12: a queued message the PC gave back goes into the box again.
    final back = _ctl.takeQueueReturn();
    if (back != null && back.isNotEmpty) _putBack(back);
    setState(() {});
  }

  void _putBack(String text) {
    final now = _text.text;
    final all = now.trim().isEmpty ? text : '$text\n$now';
    _text.value = TextEditingValue(
        text: all, selection: TextSelection.collapsed(offset: all.length));
  }

  void _say(String msg) {
    if (!mounted) return;
    ScaffoldMessenger.maybeOf(context)
        ?.showSnackBar(SnackBar(content: Text(msg)));
  }

  Future<void> _pickImages() async {
    setState(() => _reading = true);
    var picked = const <OutMedia>[];
    try {
      picked = await pickImages();
    } catch (e) {
      debugPrint('composer: picking images failed: $e');
      _sendNext = false; // never send without the picture that was meant
      _say('Could not read the picture: $e');
    }
    if (!mounted) return;
    setState(() {
      _media.addAll(picked);
      _reading = false;
    });
    if (_sendNext) {
      _sendNext = false;
      unawaited(_submit());
    }
  }

  /// C9: a picture pasted or inserted from the keyboard.
  void _onInserted(KeyboardInsertedContent c) {
    final data = c.data;
    if (data == null || data.isEmpty) {
      _say('The keyboard did not hand over that picture.');
      return;
    }
    final ext = c.mimeType.split('/').last;
    setState(() => _media
        .add(OutMedia(name: 'pasted.$ext', mime: c.mimeType, data: data)));
  }

  Future<void> _submit() async {
    if (_reading) {
      _sendNext = true;
      return;
    }
    if (_sending || !widget.enabled) return;
    final text = _text.text.trim();
    if (text.isEmpty && _media.isEmpty) return;
    final sent = List<OutMedia>.of(_media);
    setState(() {
      _sending = true;
      _media.clear();
    });
    _text.clear();
    var ok = false;
    try {
      ok = await _ctl.submit(text, media: sent);
    } catch (e) {
      debugPrint('composer: send failed: $e');
      _say('Could not send: $e');
    }
    if (!mounted) return;
    if (!ok) {
      // The controller already shows why; nothing typed is lost.
      if (text.isNotEmpty) _putBack(text);
      _media.insertAll(0, sent);
    }
    setState(() => _sending = false);
  }

  KeyEventResult _onKey(FocusNode node, KeyEvent event) {
    final enter = event.logicalKey == LogicalKeyboardKey.enter ||
        event.logicalKey == LogicalKeyboardKey.numpadEnter;
    if (!enter ||
        event is! KeyDownEvent ||
        HardwareKeyboard.instance.isShiftPressed ||
        !_text.value.composing.isCollapsed) {
      return KeyEventResult.ignored;
    }
    unawaited(_submit());
    return KeyEventResult.handled;
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final busy = _ctl.busy;
    final swarm = _ctl.swarm;
    final has = _text.text.trim().isNotEmpty || _media.isNotEmpty || _reading;
    return Material(
      color: cs.surfaceContainerLow,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (_media.isNotEmpty || _reading)
            SizedBox(
              height: 48,
              child: ListView(
                scrollDirection: Axis.horizontal,
                padding: const EdgeInsets.symmetric(horizontal: 8),
                children: [
                  for (final m in _media)
                    Padding(
                      padding: const EdgeInsets.only(right: 4),
                      child: InputChip(
                        avatar: const Icon(Icons.image_outlined, size: 18),
                        label: ConstrainedBox(
                          constraints: const BoxConstraints(maxWidth: 160),
                          child: Text(m.name, overflow: TextOverflow.ellipsis),
                        ),
                        deleteButtonTooltipMessage: 'Remove',
                        onDeleted: () => setState(() => _media.remove(m)),
                      ),
                    ),
                  if (_reading)
                    Chip(
                      label: Text(_sendNext
                          ? 'Reading, then sending…'
                          : 'Reading…'),
                      avatar: const SizedBox(
                        width: 16,
                        height: 16,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      ),
                    ),
                ],
              ),
            ),
          Padding(
            padding: const EdgeInsets.fromLTRB(4, 6, 4, 6),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                IconButton(
                  visualDensity: VisualDensity.compact,
                  tooltip: swarm ? 'Swarm mode on' : 'Swarm mode off',
                  icon: Icon(swarm ? Icons.hub : Icons.hub_outlined),
                  onPressed: widget.enabled
                      ? () => unawaited(_ctl.toggleSwarm())
                      : null,
                  color: swarm ? cs.primary : null,
                ),
                IconButton(
                  visualDensity: VisualDensity.compact,
                  tooltip: 'Attach images',
                  icon: const Icon(Icons.attach_file),
                  onPressed: widget.enabled && !_reading
                      ? () => unawaited(_pickImages())
                      : null,
                ),
                Expanded(
                  child: ConstrainedBox(
                    // C6: grows up to 40% of the screen, then scrolls.
                    constraints: BoxConstraints(
                        maxHeight: MediaQuery.sizeOf(context).height * 0.4),
                    child: TextField(
                      controller: _text,
                      focusNode: _focus,
                      enabled: widget.enabled,
                      minLines: 1,
                      maxLines: null,
                      keyboardType: TextInputType.multiline,
                      textCapitalization: TextCapitalization.sentences,
                      contentInsertionConfiguration:
                          ContentInsertionConfiguration(
                              onContentInserted: _onInserted),
                      decoration: InputDecoration(
                        hintText: !widget.enabled
                            ? 'Pair again to chat'
                            : (busy
                                ? 'Steer the running agent'
                                : 'Message the agent on your PC'),
                        isDense: true,
                        border: OutlineInputBorder(
                            borderRadius: BorderRadius.circular(20)),
                        contentPadding: const EdgeInsets.symmetric(
                            horizontal: 14, vertical: 10),
                      ),
                    ),
                  ),
                ),
                if (busy && !has)
                  IconButton.filled(
                    tooltip: 'Stop',
                    onPressed:
                        widget.enabled ? () => unawaited(_ctl.stop()) : null,
                    icon: const Icon(Icons.stop),
                  )
                else
                  IconButton.filled(
                    tooltip: busy ? 'Steer' : 'Send',
                    onPressed: widget.enabled && !_sending && has
                        ? () {
                            unawaited(_submit());
                            setState(() {});
                          }
                        : null,
                    icon: Icon(busy ? Icons.alt_route : Icons.send),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}
