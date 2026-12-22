import 'dart:async';

import 'package:flutter/material.dart';

import '../net/api_client.dart' show ApiException;
import 'chat_api.dart' show ChatInfo, FolderInfo;
import 'chat_controller.dart' show ChatController, ConnState;
import 'chat_models.dart';
import 'chat_widgets.dart' show DiffText, ErrorRow, MonoBox;
import 'settings_sheet.dart';

export 'chat_widgets.dart' show ErrorRow;

/// Connection banner: connecting / reconnecting / offline / unauthorized.
class ConnectionBanner extends StatelessWidget {
  const ConnectionBanner({
    super.key,
    required this.state,
    this.message = '',
    required this.onRetry,
    required this.onBack,
  });
  final ConnState state;
  final String message;
  final VoidCallback onRetry;
  final VoidCallback onBack;

  @override
  Widget build(BuildContext context) {
    if (state == ConnState.online) return const SizedBox.shrink();
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final bad = state == ConnState.offline || state == ConnState.unauthorized;
    final bg = bad ? cs.errorContainer : cs.secondaryContainer;
    final fg = bad ? cs.onErrorContainer : cs.onSecondaryContainer;
    final (IconData icon, String text) = switch (state) {
      ConnState.connecting => (Icons.sync, 'Connecting…'),
      ConnState.reconnecting => (Icons.sync_problem, 'Reconnecting…'),
      ConnState.offline => (
          Icons.cloud_off,
          'PC unreachable. Still retrying in the background.'
        ),
      ConnState.unauthorized => (
          Icons.lock_outline,
          'This PC no longer accepts this phone. Go back and pair it again.'
        ),
      ConnState.online => (Icons.check, ''),
    };
    final showMsg = message.isNotEmpty &&
        (state == ConnState.reconnecting || state == ConnState.offline);
    return Material(
      color: bg,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(12, 6, 4, 6),
        child: Row(
          children: [
            Icon(icon, size: 18, color: fg),
            const SizedBox(width: 8),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: [
                  Text(text, style: TextStyle(color: fg)),
                  if (showMsg)
                    Text(message,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: theme.textTheme.bodySmall?.copyWith(color: fg)),
                ],
              ),
            ),
            if (state == ConnState.unauthorized)
              TextButton(onPressed: onBack, child: const Text('Back'))
            else if (state != ConnState.connecting)
              TextButton(onPressed: onRetry, child: const Text('Retry')),
          ],
        ),
      ),
    );
  }
}

/// "Another chat is working" (mobile.py:1592-1609): tap switches to that chat
/// when there is exactly one, otherwise opens the chats drawer.
class OtherBusyBanner extends StatelessWidget {
  const OtherBusyBanner({
    super.key,
    required this.chats,
    required this.onOpen,
    required this.onSwitch,
  });
  final List<ChatInfo> chats;
  final VoidCallback onOpen;
  final void Function(String id) onSwitch;

  @override
  Widget build(BuildContext context) {
    final others = chats.where((c) => c.busy).toList();
    if (others.isEmpty) return const SizedBox.shrink();
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final text = others.length == 1
        ? '● another chat is working: ${_short(others[0].label, 48)} · open'
        : '● ${others.length} other chats are working · open';
    return Material(
      color: cs.tertiaryContainer,
      child: InkWell(
        onTap: others.length == 1 ? () => onSwitch(others[0].id) : onOpen,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(12, 6, 12, 6),
          child: Text(text,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(color: cs.onTertiaryContainer)),
        ),
      ),
    );
  }

  static String _short(String s, int n) =>
      s.length > n ? '${s.substring(0, n)}…' : s;
}

/// The main agent's plan (todo list), collapsed to one line by default.
class TodoPanel extends StatefulWidget {
  const TodoPanel({super.key, required this.todos});
  final List<TodoEntry> todos;

  @override
  State<TodoPanel> createState() => _TodoPanelState();
}

class _TodoPanelState extends State<TodoPanel> {
  bool _open = false;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final todos = widget.todos;
    final done = todos.where((t) => t.done).length;
    final current =
        todos.where((t) => t.doing).map((t) => t.content).firstOrNull ?? '';
    return Material(
      color: cs.surfaceContainer,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          InkWell(
            onTap: () => setState(() => _open = !_open),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
              child: Row(
                children: [
                  const Icon(Icons.checklist, size: 18),
                  const SizedBox(width: 8),
                  Text('Plan $done/${todos.length}',
                      style: theme.textTheme.labelLarge),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(current,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: theme.textTheme.bodySmall),
                  ),
                  Icon(_open ? Icons.expand_less : Icons.expand_more, size: 18),
                ],
              ),
            ),
          ),
          if (_open)
            ConstrainedBox(
              constraints: const BoxConstraints(maxHeight: 220),
              child: ListView(
                shrinkWrap: true,
                padding: const EdgeInsets.fromLTRB(12, 0, 12, 8),
                children: [
                  for (final t in todos)
                    Padding(
                      padding: const EdgeInsets.symmetric(vertical: 2),
                      child: Row(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Icon(
                            t.done
                                ? Icons.check_box
                                : (t.doing
                                    ? Icons.indeterminate_check_box_outlined
                                    : Icons.check_box_outline_blank),
                            size: 16,
                            color: t.doing ? cs.primary : cs.onSurfaceVariant,
                          ),
                          const SizedBox(width: 6),
                          Expanded(
                            child: Text(t.content,
                                style: theme.textTheme.bodySmall?.copyWith(
                                    decoration: t.done
                                        ? TextDecoration.lineThrough
                                        : null)),
                          ),
                        ],
                      ),
                    ),
                ],
              ),
            ),
          const Divider(height: 1),
        ],
      ),
    );
  }
}

/// Busy indicator with the status line and a Stop button.
class BusyBar extends StatelessWidget {
  const BusyBar({
    super.key,
    required this.busy,
    required this.status,
    required this.onStop,
  });
  final bool busy;
  final String status;
  final VoidCallback onStop;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Material(
      color: theme.colorScheme.surfaceContainer,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (busy) const LinearProgressIndicator(minHeight: 2),
          Padding(
            padding: const EdgeInsets.fromLTRB(12, 2, 4, 2),
            child: Row(
              children: [
                Expanded(
                  child: Text(
                    status.isEmpty ? (busy ? 'Working…' : '') : status,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: theme.textTheme.bodySmall,
                  ),
                ),
                if (busy)
                  TextButton.icon(
                    onPressed: onStop,
                    icon: const Icon(Icons.stop_circle_outlined),
                    label: const Text('Stop'),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}

/// One past conversation row (GET /api/sessions).
class _SessionRow {
  const _SessionRow(this.name, this.title, this.mtime, this.messages);
  final String name;
  final String title;
  final int mtime; // unix seconds
  final int messages;
}

/// The chats drawer (mobile.py:2602-2698): new chat, new conversation here
/// (2-tap arm), settings, open chats with close, past conversations with
/// open/delete, open and recent folders with switching, and sign out.
class ChatDrawer extends StatefulWidget {
  const ChatDrawer({
    super.key,
    required this.ctl,
    required this.onSelect,
    required this.onNew,
    required this.onRefresh,
    required this.onSignOut,
  });
  final ChatController ctl;
  final void Function(String id) onSelect;
  final VoidCallback onNew;
  final VoidCallback onRefresh;
  final Future<void> Function() onSignOut;

  @override
  State<ChatDrawer> createState() => _ChatDrawerState();
}

class _ChatDrawerState extends State<ChatDrawer> {
  bool _newConvArmed = false;
  List<_SessionRow>? _sessions;
  String _sessionsError = '';
  bool _sessionsLoading = false;
  List<FolderInfo>? _folders;
  String _foldersError = '';

  ChatController get _ctl => widget.ctl;

  @override
  void initState() {
    super.initState();
    _loadSessions();
    _loadFolders();
  }

  Future<void> _loadFolders() async {
    setState(() => _foldersError = '');
    try {
      final list = await _ctl.listFolders();
      if (mounted) setState(() => _folders = list);
    } catch (e) {
      if (!mounted) return;
      setState(() => _foldersError =
          e is ApiException && (e.status == 404 || e.status == 403)
              ? 'update and restart GodGPT on the PC to switch folders here'
              : 'could not load folders: ${e is ApiException ? e.message : e}');
    }
  }

  Future<void> _switchFolder(FolderInfo f) async {
    // The drawer is gone by the time an error arrives.
    final messenger = ScaffoldMessenger.maybeOf(context);
    final ctl = _ctl;
    _close();
    if (f.current) return;
    try {
      await ctl.switchFolder(f.path);
    } catch (e) {
      messenger?.showSnackBar(SnackBar(
          content: Text(
              'could not switch: ${e is ApiException ? e.message : e}')));
    }
  }

  Widget _folderTile(FolderInfo f) => ListTile(
        selected: f.current,
        leading: Icon(f.open ? Icons.folder_open : Icons.folder_outlined),
        title: Text(f.label, maxLines: 1, overflow: TextOverflow.ellipsis),
        subtitle: Text(
            '${f.current ? 'you are here' : f.open ? 'open now' : 'not open, tap to start GodGPT there'}'
            '\n${f.path}',
            maxLines: 3,
            overflow: TextOverflow.ellipsis),
        onTap: () => unawaited(_switchFolder(f)),
      );

  Future<void> _loadSessions() async {
    setState(() {
      _sessionsLoading = true;
      _sessionsError = '';
    });
    try {
      final list = await _ctl.listSessions();
      if (!mounted) return;
      setState(() {
        _sessionsLoading = false;
        _sessions = [
          for (final s in list)
            if (!s.current)
              _SessionRow(s.name, s.title, s.mtime, s.messages),
        ];
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _sessionsLoading = false;
        _sessionsError = (e.status == 404 || e.status == 403)
            ? 'not available over the phone link'
            : 'could not load conversations: ${e.message}';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _sessionsLoading = false;
        _sessionsError = 'could not load conversations: $e';
      });
    }
  }

  Future<void> _openSession(String name) async {
    // The drawer is gone by the time an error arrives.
    final messenger = ScaffoldMessenger.maybeOf(context);
    _close();
    try {
      await _ctl.openSession(name);
    } catch (e) {
      messenger
          ?.showSnackBar(SnackBar(content: Text('could not open it: $e')));
    }
  }

  Future<void> _deleteSession(_SessionRow s) async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Delete conversation?'),
        content: Text(
            'Delete "${_short(s.title, 60)}"?\nIt moves to .godgpt/deleted on the PC.'),
        actions: [
          TextButton(
              onPressed: () => Navigator.of(context).pop(false),
              child: const Text('Cancel')),
          FilledButton(
              onPressed: () => Navigator.of(context).pop(true),
              child: const Text('Delete')),
        ],
      ),
    );
    if (ok != true) return;
    try {
      await _ctl.deleteSession(s.name);
      if (!mounted) return;
      setState(() => _sessions =
          _sessions?.where((x) => x.name != s.name).toList());
    } on ApiException catch (e) {
      _info(e.message.contains('no such path')
          ? 'this GodGPT runs older code: restart it to delete from the phone'
          : 'could not delete it: ${e.message}');
    } catch (e) {
      _info('could not delete it: $e');
    }
  }

  Future<void> _closeChat(ChatInfo c) async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Close chat?'),
        content: Text(
            'Close the chat "${_short(c.label, 40)}"?\nIts conversation moves to Past conversations.'),
        actions: [
          TextButton(
              onPressed: () => Navigator.of(context).pop(false),
              child: const Text('Cancel')),
          FilledButton(
              onPressed: () => Navigator.of(context).pop(true),
              child: const Text('Close')),
        ],
      ),
    );
    if (ok != true) return;
    final ctl = _ctl;
    try {
      await ctl.closeChat(c.id);
      if (c.id == ctl.session) {
        // Even when the drawer was closed meanwhile: that chat is gone.
        if (mounted) _close();
        await ctl.switchChat('main');
      } else if (mounted) {
        widget.onRefresh();
        unawaited(_loadSessions());
      }
    } catch (e) {
      _info('could not close it: $e');
    }
  }

  Future<void> _newConversation() async {
    if (!_newConvArmed) {
      setState(() => _newConvArmed = true);
      return;
    }
    final messenger = ScaffoldMessenger.maybeOf(context);
    _close();
    try {
      await _ctl.newConversation();
    } catch (e) {
      messenger?.showSnackBar(SnackBar(
          content: Text('could not start a new conversation: $e')));
    }
  }

  void _close() {
    final scaffold = Scaffold.maybeOf(context);
    if (scaffold != null && scaffold.hasEndDrawer) {
      scaffold.closeEndDrawer();
    } else {
      Navigator.of(context).maybePop();
    }
  }

  void _info(String text) {
    if (!mounted) return;
    ScaffoldMessenger.of(context)
        .showSnackBar(SnackBar(content: Text(text)));
  }

  static String _short(String s, int n) =>
      s.length > n ? '${s.substring(0, n)}…' : s;

  static String _mtime(int secs) {
    if (secs <= 0) return '';
    final d = DateTime.fromMillisecondsSinceEpoch(secs * 1000);
    String two(int n) => n.toString().padLeft(2, '0');
    return '${d.year}-${two(d.month)}-${two(d.day)} ${two(d.hour)}:${two(d.minute)}';
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final ctl = _ctl;
    final chats = ctl.chats;
    final folders = _folders ?? const <FolderInfo>[];
    final recent = [for (final f in folders) if (!f.open) f];
    return Drawer(
      child: SafeArea(
        child: ListView(
          padding: EdgeInsets.zero,
          children: [
            ListTile(
              title: Text('Chats', style: theme.textTheme.titleLarge),
              trailing: IconButton(
                  tooltip: 'Refresh',
                  icon: const Icon(Icons.refresh),
                  onPressed: () {
                    widget.onRefresh();
                    unawaited(_loadSessions());
                    unawaited(_loadFolders());
                  }),
            ),
            const Divider(height: 1),
            ListTile(
              leading: const Icon(Icons.add),
              title: const Text('New chat'),
              subtitle: const Text('a separate chat next to this one'),
              onTap: () {
                _close();
                widget.onNew();
              },
            ),
            ListTile(
              leading: const Icon(Icons.restart_alt),
              title: Text(_newConvArmed
                  ? 'Tap again to archive and start fresh'
                  : 'New conversation here'),
              subtitle: const Text('the current one is archived, not deleted'),
              onTap: () => unawaited(_newConversation()),
            ),
            ListTile(
              leading: const Icon(Icons.settings_outlined),
              title: const Text('Settings'),
              subtitle: const Text('model, server, safety · for this folder'),
              onTap: () {
                _close();
                SettingsSheet.open(context, ctl);
              },
            ),
            const Divider(height: 1),
            _head(theme, 'Open folders'),
            if (_foldersError.isNotEmpty)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                child: ErrorRow(text: _foldersError),
              )
            else if (_folders == null)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                child: Text('loading…', style: theme.textTheme.bodySmall),
              ),
            for (final f in folders)
              if (f.open) _folderTile(f),
            const Divider(height: 1),
            if (chats.length > 1) ...[
              _head(theme, 'Open chats'),
              for (final c in chats)
                ListTile(
                  selected: c.id == ctl.session,
                  leading: Icon(
                      c.busy ? Icons.bolt : Icons.chat_bubble_outline),
                  title: Text(
                      '${c.busy ? '● ' : ''}${_short(c.label, 40)}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis),
                  subtitle: Text('${c.messages} messages'
                      '${c.busy ? ' · working' : ''}'),
                  onTap: () {
                    _close();
                    widget.onSelect(c.id);
                  },
                  trailing: c.id == 'main'
                      ? null
                      : IconButton(
                          tooltip: 'close this chat',
                          icon: const Icon(Icons.close, size: 20),
                          onPressed: () => unawaited(_closeChat(c)),
                        ),
                ),
            ],
            const Divider(height: 1),
            _head(theme, 'Past conversations'),
            if (_sessionsLoading)
              const Padding(
                padding: EdgeInsets.all(16),
                child: Center(
                    child: SizedBox(
                        width: 20,
                        height: 20,
                        child: CircularProgressIndicator(strokeWidth: 2))),
              )
            else if (_sessionsError.isNotEmpty)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                child: ErrorRow(text: _sessionsError),
              )
            else if (_sessions == null || _sessions!.isEmpty)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                child: Text('none yet', style: theme.textTheme.bodySmall),
              )
            else
              for (final s in _sessions!)
                ListTile(
                  title: Text(_short(s.title.isEmpty ? s.name : s.title, 60),
                      maxLines: 1, overflow: TextOverflow.ellipsis),
                  subtitle: Text(
                      '${_mtime(s.mtime)} · ${s.messages} messages'),
                  onTap: () => unawaited(_openSession(s.name)),
                  trailing: IconButton(
                    tooltip: 'delete this conversation',
                    icon: const Icon(Icons.delete_outline, size: 20),
                    onPressed: () => unawaited(_deleteSession(s)),
                  ),
                ),
            const Divider(height: 1),
            if (recent.isNotEmpty) ...[
              _head(theme, 'Recent folders'),
              for (final f in recent) _folderTile(f),
              const Divider(height: 1),
            ],
            ListTile(
              leading: const Icon(Icons.logout),
              title: const Text('Sign out'),
              subtitle:
                  const Text('this phone has to be paired again'),
              onTap: () async {
                _close();
                await widget.onSignOut();
              },
            ),
          ],
        ),
      ),
    );
  }

  Widget _head(ThemeData theme, String t) => Padding(
        padding: const EdgeInsets.fromLTRB(16, 10, 16, 2),
        child: Text(t.toUpperCase(),
            style: theme.textTheme.labelSmall
                ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
      );
}

/// ask_user prompt: option buttons plus a free-text answer.
class AskCard extends StatefulWidget {
  const AskCard({super.key, required this.ask, required this.onAnswer});
  final PendingAsk ask;
  final void Function(String answer) onAnswer;

  @override
  State<AskCard> createState() => _AskCardState();
}

class _AskCardState extends State<AskCard> {
  final TextEditingController _text = TextEditingController();

  @override
  void dispose() {
    _text.dispose();
    super.dispose();
  }

  void _submit() {
    final t = _text.text.trim();
    if (t.isNotEmpty) widget.onAnswer(t);
  }

  @override
  Widget build(BuildContext context) {
    final a = widget.ask;
    final closed = a.closedReason;
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    return Card(
      color: cs.secondaryContainer,
      margin: const EdgeInsets.symmetric(vertical: 6),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(Icons.help_outline, color: cs.onSecondaryContainer),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    a.agent.isEmpty ? 'The agent asks' : 'Worker ${a.agent} asks',
                    style: theme.textTheme.titleSmall
                        ?.copyWith(color: cs.onSecondaryContainer),
                  ),
                ),
                if (a.sending)
                  const SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(strokeWidth: 2)),
              ],
            ),
            const SizedBox(height: 8),
            SelectableText(a.question,
                style: TextStyle(color: cs.onSecondaryContainer)),
            if (closed == null && a.options.isNotEmpty) ...[
              const SizedBox(height: 8),
              Wrap(
                spacing: 8,
                runSpacing: 4,
                children: [
                  for (final o in a.options)
                    OutlinedButton(
                      onPressed: a.sending ? null : () => widget.onAnswer(o),
                      child: Text(o),
                    ),
                ],
              ),
            ],
            const SizedBox(height: 8),
            if (closed != null)
              Text('closed: $closed',
                  style: TextStyle(color: cs.onSecondaryContainer))
            else
              Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: _text,
                    enabled: !a.sending,
                    decoration: const InputDecoration(
                        hintText: 'Type an answer', isDense: true),
                    onSubmitted: (_) => _submit(),
                  ),
                ),
                IconButton(
                  tooltip: 'Answer',
                  onPressed: a.sending ? null : _submit,
                  icon: const Icon(Icons.send),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}

/// Tool approval prompt: Yes / Always / No.
class ApprovalCard extends StatelessWidget {
  const ApprovalCard({
    super.key,
    required this.approval,
    required this.onDecide,
  });
  final PendingApproval approval;
  final void Function(String decision) onDecide;

  @override
  Widget build(BuildContext context) {
    final a = approval;
    final closed = a.closedReason;
    final theme = Theme.of(context);
    final cs = theme.colorScheme;
    final args = prettyArgs(a.args);
    final who = a.agent.isEmpty ? 'Approve' : 'Worker ${a.agent}: approve';
    return Card(
      color: cs.tertiaryContainer,
      margin: const EdgeInsets.symmetric(vertical: 6),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(Icons.shield_outlined, color: cs.onTertiaryContainer),
                const SizedBox(width: 8),
                Expanded(
                  child: Text('$who ${a.name}?',
                      style: theme.textTheme.titleSmall
                          ?.copyWith(color: cs.onTertiaryContainer)),
                ),
                if (a.sending)
                  const SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(strokeWidth: 2)),
              ],
            ),
            if (a.diff.isNotEmpty) ...[
              const SizedBox(height: 8),
              DiffText(a.diff, maxHeight: 220),
            ] else if (args.isNotEmpty) ...[
              const SizedBox(height: 8),
              MonoBox(args, maxHeight: 160),
            ],
            const SizedBox(height: 8),
            if (closed != null)
              Text('closed: $closed',
                  style: TextStyle(color: cs.onTertiaryContainer))
            else
              Wrap(
              spacing: 8,
              children: [
                FilledButton(
                    onPressed: a.sending ? null : () => onDecide('yes'),
                    child: const Text('Yes')),
                OutlinedButton(
                    onPressed: a.sending ? null : () => onDecide('all'),
                    child: const Text('Always')),
                TextButton(
                    onPressed: a.sending ? null : () => onDecide('no'),
                    child: const Text('No')),
              ],
            ),
          ],
        ),
      ),
    );
  }
}

/// Shown instead of the chat when the PC cannot be contacted safely.
class FatalView extends StatelessWidget {
  const FatalView({super.key, required this.message, required this.onBack});
  final String message;
  final VoidCallback onBack;

  @override
  Widget build(BuildContext context) {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(Icons.lock_outline, size: 48),
            const SizedBox(height: 12),
            Text(message, textAlign: TextAlign.center),
            const SizedBox(height: 16),
            FilledButton(onPressed: onBack, child: const Text('Back')),
          ],
        ),
      ),
    );
  }
}