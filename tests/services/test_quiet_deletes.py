from types import SimpleNamespace

from vezina.services.quiet_deletes import QuietDeletes, mark


def test_consume_once():
    quiet = QuietDeletes()
    quiet.add(1)
    assert quiet.consume(1) is True
    assert quiet.consume(1) is False
    assert quiet.consume(2) is False


def test_bounded():
    quiet = QuietDeletes(limit=2)
    for i in range(3):
        quiet.add(i)
    assert not quiet.consume(0) and quiet.consume(2)


def test_mark_ignores_bots_without_a_tracker():
    mark(SimpleNamespace(), 1)
    bot = SimpleNamespace(quiet_deletes=QuietDeletes())
    mark(bot, 1)
    assert bot.quiet_deletes.consume(1)
