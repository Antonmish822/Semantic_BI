"""Read verified base events from a pinned local ZIP archive."""
import hashlib
import io
from pathlib import Path
import zipfile

from .protocol import object_json, sha256, validate_event


class LocalArchive:
    def __init__(self, config, manifest, base_sha):
        self.config = config
        self.manifest = manifest
        self.refs = {ref['key']: ref['sha256'] for ref in manifest['objects']}
        if len(self.refs) != len(manifest['objects']):
            raise ValueError('Duplicate archive keys')
        if not config.snapshot_archive:
            raise ValueError('Local snapshot archive is required')
        path = Path(config.snapshot_archive)
        if path.stat().st_size != manifest['archive_size']:
            raise ValueError('Archive size mismatch')
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != manifest['archive_sha256']:
            raise ValueError('Archive SHA mismatch')
        self.zip = zipfile.ZipFile(path)
        names = self.zip.namelist()
        if len(names) != len(self.refs) or len(set(names)) != len(names):
            self.zip.close()
            raise ValueError('Archive entry count mismatch')
        self.base_sha = base_sha

    def contains(self, key, digest):
        if key not in self.refs:
            return False
        if self.refs[key] != digest:
            raise ValueError('Archive reference SHA mismatch')
        return True

    def read(self, ref):
        key = ref['key']
        if not self.contains(key, ref['sha256']):
            raise ValueError('Event is absent from archive index')
        name = hashlib.sha256(key.encode()).hexdigest() + '.json'
        info = self.zip.getinfo(name)
        if info.file_size > self.config.max_event_bytes:
            raise ValueError('Archive event exceeds size limit')
        body = self.zip.read(name)
        if sha256(body) != ref['sha256']:
            raise ValueError('Archive event SHA mismatch')
        return body

    def verify(self, ref):
        body = self.read(ref)
        event = object_json(body, ref['key'])
        entity_key = validate_event(event, ref, self.config.portal_id)
        return event, entity_key, sha256(body)

    def close(self):
        self.zip.close()


class ArchiveS3:
    """Expose pinned base events to the existing bulk verification path."""
    def __init__(self, s3, archive):
        self.s3 = s3
        self.archive = archive

    def get_object(self, **kwargs):
        key = kwargs['Key']
        if key in self.archive.refs:
            body = self.archive.read({'key': key, 'sha256': self.archive.refs[key]})
            return {'Body': io.BytesIO(body), 'Metadata': {'sha256': sha256(body)}}
        return self.s3.get_object(**kwargs)
