"""Redis pub/sub ignores the database number, so staging (db 1) and prod (db 0)
on one Redis server heard each other's notification / chat / mail channels.
Channels are scoped per environment; prod (db 0) keeps its names."""
from unittest import mock

from app.notification_layer import redis_manager


def _prefix(db, explicit=None):
    env = {} if explicit is None else {"REDIS_PUBSUB_PREFIX": explicit}
    with mock.patch.object(redis_manager.settings, "REDIS_DB", db), mock.patch.dict("os.environ", env, clear=False):
        if explicit is None:
            import os
            os.environ.pop("REDIS_PUBSUB_PREFIX", None)
        return redis_manager._pubsub_prefix()


def test_prod_db0_keeps_channel_names():
    assert _prefix(0) == ""


def test_other_databases_get_their_own_channels():
    assert _prefix(1) == "db1:"
    assert _prefix("3") == "db3:"


def test_explicit_prefix_wins():
    assert _prefix(1, "stage:") == "stage:"


def test_every_publisher_uses_the_scoped_channel():
    published = []

    class FakePipe:
        def publish(self, ch, _):
            published.append(ch)

        def execute(self):
            return []

    class FakeRedis(FakePipe):
        def pipeline(self):
            return FakePipe()

    with mock.patch.object(redis_manager, "PUBSUB_PREFIX", "db1:"), \
            mock.patch.object(redis_manager, "get_notification_redis", return_value=FakeRedis()):
        redis_manager.publish_to_user(7, {"a": 1}, unread_count=2)
        redis_manager.publish_to_users([8], {"a": 1}, unread_counts={8: 1})
        redis_manager.publish_broadcast({"a": 1}, user_unread_counts={9: 1})
        redis_manager.publish_banner("create", {"a": 1})
        from app.chat_layer import redis_chat
        assert redis_chat._channel(5) == "db1:chat:user:5"
    assert published and all(ch.startswith("db1:") for ch in published), published
