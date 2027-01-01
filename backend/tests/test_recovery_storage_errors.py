import unittest
from unittest.mock import Mock

from src.checkpoint_manager import GeminiCheckpointManager
from src.durable_storage import (
    CorruptStoredObjectError, ObjectStorageTransientError, ObjectStoragePermissionError,
)


class RecoveryStorageTests(unittest.TestCase):
    def setUp(self):
        self.storage = Mock()
        self.storage.list_keys.return_value = ["jobs/j/blocks/1.json"]
        self.manager = GeminiCheckpointManager(self.storage, Mock())

    def test_inaccessible_script_stops_recovery(self):
        for error in (ObjectStorageTransientError, ObjectStoragePermissionError, TimeoutError):
            with self.subTest(error=error), self.assertRaises(error):
                self.storage.get_json.side_effect = error("unavailable")
                self.manager.load_valid_script_artifact("j", "polished", "proxy")

    def test_inaccessible_block_stops_recovery(self):
        self.storage.get_json.side_effect = ObjectStorageTransientError("unavailable")
        with self.assertRaises(ObjectStorageTransientError):
            self.manager.load_valid_completed_blocks("j", "proxy")

    def test_invalid_content_remains_replaceable(self):
        self.storage.get_json.side_effect = CorruptStoredObjectError("invalid")
        self.assertIsNone(self.manager.load_valid_script_artifact("j", "polished", "proxy"))
        self.assertEqual({}, self.manager.load_valid_completed_blocks("j", "proxy"))
        self.storage.get_json.side_effect = None
        self.storage.get_json.return_value = {}
        self.assertEqual({}, self.manager.load_valid_completed_blocks("j", "proxy"))
