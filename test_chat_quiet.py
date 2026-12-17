"""set_chat_quiet: mute and archive exactly one chat, read back; nothing else is touched."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telethon import functions, types

import server


class FakeClient:
    def __init__(self):
        self.mute_until, self.folder, self.calls = 0, 0, []

    def is_connected(self): return True
    async def get_entity(self, peer): return types.User(id=123, first_name='Test')
    async def get_input_entity(self, entity): return types.InputPeerUser(123, 0)

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            return SimpleNamespace(dialogs=[SimpleNamespace(
                notify_settings=SimpleNamespace(mute_until=self.mute_until), folder_id=self.folder)])
        self.calls.append(type(request).__name__)
        if isinstance(request, functions.account.UpdateNotifySettingsRequest):
            assert isinstance(request.peer, types.InputNotifyPeer)       # one chat, never a global scope
            self.mute_until = request.settings.mute_until
            return True
        if isinstance(request, functions.folders.EditPeerFoldersRequest):
            assert len(request.folder_peers) == 1
            self.folder = request.folder_peers[0].folder_id
            return True
        raise AssertionError('Unexpected API call')


class QuietTests(unittest.IsolatedAsyncioTestCase):
    async def test_mute_archive_and_back(self):
        client = FakeClient()
        with patch.object(server, 'CLIENT', client):
            result = await server.set_chat_quiet(123, 'Test', True, True)
            self.assertEqual((result['muted'], result['archived']), (True, True))
            self.assertEqual(result['previous'], {'muted': False, 'archived': False})
            result = await server.set_chat_quiet(123, 'Test', False)
            self.assertEqual((result['muted'], result['archived']), (False, True))   # archive untouched
            with self.assertRaises(ValueError):
                await server.set_chat_quiet(123, 'Wrong')
        self.assertEqual(client.calls, ['UpdateNotifySettingsRequest', 'EditPeerFoldersRequest',
                                        'UpdateNotifySettingsRequest'])


if __name__ == '__main__':
    unittest.main()
