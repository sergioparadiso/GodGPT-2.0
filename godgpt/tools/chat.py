# chat: lets one chat of a --serve server talk to the other chats.
from __future__ import annotations

from . import Tool


def _chat(args, ctx):
    hook = getattr(ctx, 'chat_api', None)
    if hook is None:
        return 'ERROR: the chat tool only works inside a --serve server (VS Code panel).'
    action = str(args.get('action') or 'list').strip().lower()
    return hook(action, args)


TOOLS = [
    Tool(
        name='chat',
        description=('Talk to the other chats of this server. action=list shows every chat '
                     '(id, busy/idle, title). action=send with chat=<id> and text=<message> '
                     'starts a run in an idle chat with your message; a BUSY chat gets it queued and '
                     'reads it at its next step (it sees who wrote it and can '
                     'answer back with this same tool). action=read with chat=<id> returns that '
                     "chat's latest final reply and whether it is still busy. action=history with "
                     'chat=<id> (n=<count>, default 6) returns its last messages, so you can pick '
                     'up its thread instead of guessing from its final sentence. action=wait with '
                     'chat=<id> (timeout=<s>, default 60, max 600) blocks until the chat goes idle '
                     "and returns its latest reply — the clean hand-off: send, keep working or "
                     'wait, then act on the result; a wait also ends early on the timeout, on your '
                     'Stop, or when the user messages this chat. action=new (optional '
                     'text=<first message>) creates a fresh side chat and returns its id; with '
                     'text it starts running immediately. Use these to hand work to a parallel '
                     'chat and collect the result; send once, never resend a queued message and '
                     'never ask the user to paste it — wait for the chat or read it.'),
        params={'type': 'object',
                'properties': {
                    'action': {'type': 'string',
                               'enum': ['list', 'send', 'read', 'history', 'wait', 'new'],
                               'description': 'list | send | read | history | wait | new'},
                    'chat': {'type': 'string', 'description': 'target chat id (from list)'},
                    'text': {'type': 'string',
                             'description': 'message to send (action=send) or first message (action=new)'},
                    'n': {'type': 'integer',
                          'description': 'action=history: how many trailing messages (default 6, max 20)'},
                    'timeout': {'type': 'number',
                                'description': 'action=wait: seconds to block (default 60, max 600)'}},
                'required': ['action']},
        fn=_chat,
        level='write',
    ),
]
