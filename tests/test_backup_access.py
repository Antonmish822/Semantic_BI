import unittest
from unittest.mock import Mock, patch

from pipelines.backup.graphdb import GraphDBRecovery


class RecoveryAccessTests(unittest.TestCase):
    def test_graphdb_authorities_field(self):
        security = Mock()
        security.json.return_value = True
        login = Mock()
        login.json.return_value = {"authorities": ["ROLE_ADMIN", "ROLE_USER"]}
        with patch("pipelines.backup.graphdb.requests.get", return_value=security), \
             patch("pipelines.backup.graphdb.requests.post", return_value=login):
            self.assertTrue(GraphDBRecovery("http://graphdb:7200", "bitrix24", "admin", "test").ensure_admin_access())

    def test_non_admin_is_rejected(self):
        security = Mock()
        security.json.return_value = True
        login = Mock()
        login.json.return_value = {"authorities": ["ROLE_USER", "READ_REPO_bitrix24"]}
        with patch("pipelines.backup.graphdb.requests.get", return_value=security), \
             patch("pipelines.backup.graphdb.requests.post", return_value=login):
            with self.assertRaises(PermissionError):
                GraphDBRecovery("http://graphdb:7200", "bitrix24", "user", "test").ensure_admin_access()
