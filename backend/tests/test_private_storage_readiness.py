from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from server import _verify_private_storage
from src.r2_storage_adapter import R2ObjectStorageAdapter


class PrivateStorageCheckTest(unittest.TestCase):
    def setUp(self):
        self.store = Mock(spec=R2ObjectStorageAdapter)
        self.store.config = SimpleNamespace(bucket="isolated")
        self.store.exists.return_value = False
        self.store.get_json.side_effect = lambda key: self.store.put_json.call_args.args[1]
        self.store.list_keys.side_effect = lambda prefix: [prefix + ".json"]

    def test_roundtrip(self):
        _verify_private_storage(self.store, "isolated")
        key = self.store.put_json.call_args.args[0]
        self.assertTrue(key.startswith("healthchecks/"))
        self.store.delete.assert_called_once_with(key)
        self.store.exists.assert_called_once_with(key)

    def test_wrong_bucket_never_written(self):
        with self.assertRaises(RuntimeError):
            _verify_private_storage(self.store, "other")
        self.store.put_json.assert_not_called()

    def test_read_failure_cleans_own_probe(self):
        self.store.get_json.side_effect = TimeoutError("private detail")
        with self.assertRaises(RuntimeError) as error:
            _verify_private_storage(self.store, "isolated")
        self.assertNotIn("private detail", str(error.exception))
        self.store.delete.assert_called_once_with(self.store.put_json.call_args.args[0])
