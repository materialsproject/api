"""Test MPContribs utilities."""

import hashlib
import json

from mp_api.client.contribs.utils import flatten_dict, get_md5, unflatten_dict


def test_un_flatten_dict_md5():
    dct = {
        "foo": {
            "bar": {
                "baz": 13.0,
                "bat": {
                    "fizz": True,
                    "whizz": False,
                },
            },
            "bin": None,
        }
    }

    for sep in (".", ":", ";"):
        flattened = flatten_dict(dct, separator=sep)
        assert flattened == {
            f"foo{sep}bar{sep}baz": 13.0,
            f"foo{sep}bar{sep}bat{sep}fizz": True,
            f"foo{sep}bar{sep}bat{sep}whizz": False,
            f"foo{sep}bin": None,
        }
        assert unflatten_dict(flattened, separator=sep) == dct

        assert (
            get_md5(flattened)
            == hashlib.md5(
                json.dumps(flattened, sort_keys=True).encode("utf-8")
            ).hexdigest()
        )


def test_get_md5_sorts_nested_keys():
    assert get_md5({"a": {"x": 1, "y": 2}, "b": 3}) == get_md5(
        {"b": 3, "a": {"y": 2, "x": 1}}
    )


def test_get_md5_matches_sorted_default_json_digest():
    dct = {"b": [1, 2.5, None], "a": {"z": "Å", "y": True}}
    expected = hashlib.md5(
        b'{"a": {"y": true, "z": "\\u00c5"}, "b": [1, 2.5, null]}'
    ).hexdigest()
    assert get_md5(dct) == expected
