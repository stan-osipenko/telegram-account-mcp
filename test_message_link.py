"""message_record exposes a ready t.me link and the sender's name. No network."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS
import unittest

from telethon import types

import server


def msg(chat_id, chat=None, sender=None, mid=45, reply_to=None):
    return NS(id=mid, chat_id=chat_id, chat=chat, sender=sender, date=datetime(2026, 12, 3, 10, 51, tzinfo=timezone.utc),
              sender_id=getattr(sender, 'id', None), out=False, message='x', entities=[], reply_to_msg_id=None,
              reply_to=reply_to, edit_date=None, file=None)


class MessageLinkTests(unittest.TestCase):
    def test_private_supergroup_public_channel_and_private_chat(self):
        self.assertEqual(server.message_link(msg(-1001234567890)), 'https://t.me/c/1234567890/45')
        public = types.Channel(id=5, title='News', photo=types.ChatPhotoEmpty(), date=None, username='newsroom')
        self.assertEqual(server.message_link(msg(-1000000000005, chat=public)), 'https://t.me/newsroom/45')
        self.assertIsNone(server.message_link(msg(77)))
        self.assertIsNone(server.message_link(msg(-500)))  # basic group: no message links

    def test_forum_topic_link(self):
        reply = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=12, reply_to_top_id=None)
        self.assertEqual(server.message_link(msg(-1001234567890, reply_to=reply)), 'https://t.me/c/1234567890/12/45')

    def test_record_has_link_and_sender_name(self):
        anna = types.User(id=77, first_name='Анна', last_name='К.')
        record = server.message_record(msg(-1001234567890, sender=anna))
        self.assertEqual((record['link'], record['sender_name']), ('https://t.me/c/1234567890/45', 'Анна К.'))
        self.assertIsNone(server.message_record(msg(77))['sender_name'])


if __name__ == '__main__':
    unittest.main()
