from vezina.services.refs import format_ref, message_in, parse_ref


def test_refs_roundtrip():
    assert parse_ref(format_ref(1, 2)) == (1, 2)
    assert parse_ref(None) is None
    assert parse_ref("") is None
    assert parse_ref("garbage") is None
    assert parse_ref("1:x") is None
    assert parse_ref("1:2:3") is None


def test_message_in_only_matches_the_channel():
    assert message_in("10:55", 10) == 55
    assert message_in("10:55", 11) is None
    assert message_in(None, 10) is None
    assert message_in("garbage", 10) is None  # malformed: treated as missing
    assert message_in("10:", 10) is None
