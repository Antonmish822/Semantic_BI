import dataclasses
import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path

from pipelines.bitrix24.v2.archive import LocalArchive
from test_loader_v2 import make_config, make_event, put_event


class LocalArchiveTests(unittest.TestCase):
    def test_reads_pinned_event_and_rejects_modified_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            event = make_event('portal-test', 'deal', '42', 'Synthetic')
            objects = {}
            ref = put_event(objects, 'portal-test', event)
            path = root / 'events.zip'
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr(hashlib.sha256(ref['key'].encode()).hexdigest() + '.json', objects[ref['key']])
            manifest = {'objects': [ref], 'archive_size': path.stat().st_size,
                        'archive_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            config = dataclasses.replace(make_config(temporary), snapshot_archive=path)
            reader = LocalArchive(config, manifest, 'a' * 64)
            try:
                self.assertEqual(reader.verify(ref)[1], 'portal-test/deal/42')
            finally:
                reader.close()
            path.write_bytes(path.read_bytes() + b'corrupt')
            with self.assertRaises(ValueError):
                LocalArchive(config, manifest, 'a' * 64)
