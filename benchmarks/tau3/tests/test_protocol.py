import pytest
from cuga_tau3 import protocol as P

pytestmark = pytest.mark.sanity


def test_round_trip_is_one_line_and_keeps_unicode():
    message = {"op": P.OP_USER, "content": "first line\nsecond line — ünïcode"}
    line = P.encode(message)
    assert line.endswith("\n") and line.count("\n") == 1
    assert P.decode(line) == message
    assert P.decode(line.encode("utf-8")) == message


@pytest.mark.parametrize("bad", ["not json", "[1, 2]", '{"content": "no op or ev"}'])
def test_decode_rejects_non_protocol_lines(bad):
    with pytest.raises(P.ProtocolError):
        P.decode(bad)
