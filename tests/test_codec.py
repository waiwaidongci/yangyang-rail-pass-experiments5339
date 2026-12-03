import unittest

from service.codec import MAX_BODY, decode, encode, payload_hash
from service.errors import ServiceError


class JsonContracts(unittest.TestCase):
    def test_roundtrip_unicode_and_nested_values(self):
        value = {"查询": {"tokens": ["é", "公园"], "weights": [1, None]}}
        self.assertEqual(decode(encode(value).encode()), value)

    def test_duplicate_keys_fail(self):
        with self.assertRaises(ServiceError):
            decode(b'{"options": {"limit": 2, "limit": 3}}')

    def test_root_requires_object(self):
        for value in (b"[]", b"null", b"3"):
            with self.subTest(value=value), self.assertRaises(ServiceError):
                decode(value)

    def test_non_finite_numbers_fail(self):
        for value in (b'{"p":NaN}', b'{"p":1e999}', b'{"p":Infinity}'):
            with self.subTest(value=value), self.assertRaises(ServiceError):
                decode(value)

    def test_body_cap(self):
        with self.assertRaises(ServiceError) as caught:
            decode(b" " * (MAX_BODY + 1))
        self.assertEqual(caught.exception.status, 413)

    def test_hash_independent_of_key_order(self):
        self.assertEqual(payload_hash({"x": 1, "y": 2}), payload_hash({"y": 2, "x": 1}))
