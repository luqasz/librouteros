# -*- coding: UTF-8 -*-
from unittest.mock import (
    MagicMock,
    patch,
)

import pytest

from librouteros.query import (
    And,
    AsyncQuery,
    Key,
    Or,
    Query,
)


class Test_Query:
    def setup_method(self):
        self.query = Query(
            path=MagicMock(),
            api=MagicMock(),
            keys=MagicMock(),
        )
        self.async_query = AsyncQuery(
            path=MagicMock(),
            api=MagicMock(),
            keys=MagicMock(),
        )

    def test_after_init_query_is_empty_tuple(self):
        assert self.query.query == ()
        assert self.async_query.query == ()

    def test_where_returns_self(self):
        assert self.query.where() == self.query
        assert self.async_query.where() == self.async_query

    def test_where_chains_from_args(self):
        self.query.where(("one", "two"), ("three",))
        assert self.query.query == ("one", "two", "three")

        self.async_query.where(("one", "two"), ("three",))
        assert self.async_query.query == ("one", "two", "three")

    @patch("librouteros.query.iter")
    def test_iter_with_proplist(self, iter_mock):
        self.query.keys = ("name", "disabled")
        self.query.query = ("key1", "key2")
        iter(self.query)
        self.query.api.rawCmd.assert_called_once_with(
            str(self.query.path.join.return_value),
            "=.proplist=name,disabled",
            "key1",
            "key2",
        )

    def test_iter_with_proplist_async(self):
        self.async_query.keys = ("name", "disabled")
        self.async_query.query = ("key1", "key2")
        self.async_query.__aiter__()
        self.async_query.api.rawCmd.assert_called_once_with(
            str(self.async_query.path.join.return_value),
            "=.proplist=name,disabled",
            "key1",
            "key2",
        )

    @patch("librouteros.query.iter")
    def test_iter_no_proplist(self, iter_mock):
        self.query.keys = ()
        self.query.query = ("key1", "key2")
        iter(self.query)
        self.query.api.rawCmd.assert_called_once_with(
            str(self.query.path.join.return_value),
            "key1",
            "key2",
        )

    def test_iter_no_proplist_async(self):
        self.async_query.keys = ()
        self.async_query.query = ("key1", "key2")
        self.async_query.__aiter__()
        self.async_query.api.rawCmd.assert_called_once_with(
            str(self.async_query.path.join.return_value),
            "key1",
            "key2",
        )


class Test_Key:
    def setup_method(self):
        self.key = Key(
            name="key_name",
        )

    @pytest.mark.parametrize(
        ("param", "expected"),
        (
            (True, "yes"),
            (False, "no"),
            ("yes", "yes"),
            (1, "1"),
        ),
    )
    def test_eq(self, param, expected):
        result = next(iter(self.key == param))
        assert result == f"?=key_name={expected}"

    def test_ne(self):
        assert tuple(self.key != 1) == ("?=key_name=1", "?#!")

    @pytest.mark.parametrize(
        ("param", "expected"),
        (
            (True, "yes"),
            (False, "no"),
            ("yes", "yes"),
            (1, "1"),
        ),
    )
    def test_lt(self, param, expected):
        result = next(iter(self.key < param))
        assert result == f"?<key_name={expected}"

    @pytest.mark.parametrize(
        ("param", "expected"),
        (
            (True, "yes"),
            (False, "no"),
            ("yes", "yes"),
            (1, "1"),
        ),
    )
    def test_gt(self, param, expected):
        result = next(iter(self.key > param))
        assert result == f"?>key_name={expected}"


def test_And():
    assert tuple(
        And(
            ("one",),
            ("two",),
            ("three",),
            ("four",),
        )
    ) == (
        "one",
        "two",
        "three",
        "four",
        "?#&",
        "?#&",
        "?#&",
    )


def test_Or():
    assert tuple(
        Or(
            ("one",),
            ("two",),
            ("three",),
            ("four",),
        )
    ) == (
        "one",
        "two",
        "three",
        "four",
        "?#|",
        "?#|",
        "?#|",
    )
