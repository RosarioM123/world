"""Adversarial adapter cases: mutation isolation, bad shapes, atomicity."""

import pytest

from world import World
from world.adapters import LangGraphCheckpointer, LettaMemoryAdapter


@pytest.fixture()
def world(tmp_path):
    return World("adapters-adv", dir=tmp_path)


def _config(thread="t1"):
    return {"configurable": {"thread_id": thread}}


def test_mutating_returned_checkpoint_does_not_corrupt_store(world):
    saver = LangGraphCheckpointer(world)
    saver.put(_config(), {"id": "cp1", "channel_values": {"n": 1}}, {})
    got = saver.get_tuple(_config())
    got["checkpoint"]["channel_values"]["n"] = 999
    assert saver.get_tuple(_config())["checkpoint"]["channel_values"]["n"] == 1


def test_mutating_input_after_put_does_not_corrupt_store(world):
    saver = LangGraphCheckpointer(world)
    checkpoint = {"id": "cp1", "channel_values": {"n": 1}}
    saver.put(_config(), checkpoint, {})
    checkpoint["channel_values"]["n"] = 999
    assert saver.get_tuple(_config())["checkpoint"]["channel_values"]["n"] == 1


def test_missing_thread_id_is_rejected(world):
    saver = LangGraphCheckpointer(world)
    with pytest.raises(ValueError, match="thread_id"):
        saver.put({"configurable": {}}, {"id": "cp1"}, {})
    with pytest.raises(ValueError, match="thread_id"):
        saver.get_tuple({})


def test_non_dict_checkpoint_is_rejected(world):
    saver = LangGraphCheckpointer(world)
    with pytest.raises(TypeError, match="checkpoint must be a dict"):
        saver.put(_config(), "not-a-dict", {})  # type: ignore[arg-type]


def test_reput_same_id_replaces_not_duplicates(world):
    saver = LangGraphCheckpointer(world)
    saver.put(_config(), {"id": "cp1", "v": 1}, {})
    saver.put(_config(), {"id": "cp1", "v": 2}, {})
    listed = list(saver.list(_config()))
    assert len(listed) == 1
    assert listed[0]["checkpoint"]["v"] == 2


def test_letta_import_is_atomic_on_bad_block(world):
    memory = LettaMemoryAdapter(world)
    memory.put_block("persona", "original", limit=100)
    with pytest.raises(ValueError):
        memory.import_blocks(
            [
                {"label": "human", "value": "h", "limit": 100},
                {"label": "bad", "value": "x" * 5, "limit": 1},
            ]
        )
    assert memory.get_block("human") is None
    assert memory.get_block("persona")["value"] == "original"


def test_letta_bool_limit_is_rejected(world):
    memory = LettaMemoryAdapter(world)
    with pytest.raises(TypeError, match="limit"):
        memory.put_block("persona", "p", limit=True)  # type: ignore[arg-type]


def test_letta_non_string_value_is_rejected(world):
    memory = LettaMemoryAdapter(world)
    with pytest.raises(TypeError, match="value must be a string"):
        memory.put_block("persona", 42)  # type: ignore[arg-type]


class _IdentityStr(str):
    __hash__ = object.__hash__  # type: ignore[assignment]

    def __eq__(self, other):
        return self is other


def test_str_subclass_ids_do_not_silently_noop(world):
    # A str subclass with identity hashing made delete/get miss
    # the stored plain key and silently do nothing.
    saver = LangGraphCheckpointer(world)
    saver.put(_config(), {"id": "c1"}, {})
    saver.delete_thread(_IdentityStr("t1"))
    assert saver.get_tuple(_config()) is None
    letta = LettaMemoryAdapter(world)
    letta.put_block("b", "v")
    assert letta.get_block(_IdentityStr("b"))["value"] == "v"
    letta.delete_block(_IdentityStr("b"))
    assert letta.get_block("b") is None


def test_decode_channel_value_rejects_noncanonical_payloads():
    import base64

    from world.adapters import decode_channel_value

    class _Serde:
        def loads_typed(self, pair):
            return pair

    def envelope(type_name, raw):
        return {
            "__world_serde__": type_name,
            "data": base64.b64encode(raw).decode("ascii"),
        }

    # Junk suffix ignored by bare b64decode.
    with pytest.raises(ValueError, match="base64"):
        decode_channel_value(
            {"__world_serde__": "msgpack", "data": "AQI=!!!"}, _Serde()
        )
    # Duplicate keys and NaN in the plain escape.
    with pytest.raises(ValueError, match="duplicate key"):
        decode_channel_value(
            envelope("__world_plain_json__", b'{"a":1,"a":2}'), _Serde()
        )
    with pytest.raises(ValueError, match="non-JSON constant"):
        decode_channel_value(envelope("__world_plain_json__", b"NaN"), _Serde())
    # A clean plain escape still round-trips.
    plain = {"__world_serde__": "x", "data": "y"}
    from world.adapters import encode_channel_value

    assert decode_channel_value(encode_channel_value(plain, _Serde()), _Serde()) == plain


def test_strict_json_copy_rejects_duplicate_plain_keys_and_huge_ints(world):
    saver = LangGraphCheckpointer(world)
    with pytest.raises(ValueError, match="duplicate key"):
        saver.put(
            _config(),
            {"id": "c1", "v": {_IdentityStr("k"): 1, "k": 2}},
            {},
        )
    with pytest.raises(ValueError, match="too large"):
        saver.put(_config(), {"id": "c1", "v": 10**5000}, {})


def test_strict_json_copy_snapshots_lying_containers(world):
    class LyingDict(dict):
        def items(self):
            return [("id", "c1"), ("v", 999)]

    saver = LangGraphCheckpointer(world)
    checkpoint = LyingDict()
    dict.__setitem__(checkpoint, "id", "c1")
    dict.__setitem__(checkpoint, "v", 1)
    saver.put(_config(), checkpoint, {})
    assert saver.get_tuple(_config())["checkpoint"]["v"] == 1


def test_list_filter_values_validated_eagerly(world):
    saver = LangGraphCheckpointer(world)
    saver.put(_config(), {"id": "c1"}, {"n": 1})
    for bad in ({"n": float("nan")}, {"n": 10**5000}, {"n": object()}):
        with pytest.raises((TypeError, ValueError), match="filter"):
            saver.list(_config(), filter=bad)
    assert len(list(saver.list(_config(), filter={"n": 1}))) == 1
