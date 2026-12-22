"""Prepare and verify an isolated GraphDB import from a pinned v2 snapshot."""
from __future__ import annotations

import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import sqlite3

import requests
from rdflib import BNode, Dataset, Graph, URIRef
from rdflib.compare import isomorphic

from ..identity import entity_graph_uri
from ..mapper import load_mappings, mapping_fingerprint, transform_event
from ...core.checkpoint import Checkpoint
from .protocol import canonical_json, object_json, sha256, validate_event
from .runner import _manifest, _verify_ref


def _digest_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _graph(config, mappings, event, relative, uri):
    graph = Graph()
    graph.parse(data=transform_event(config, mappings, event, relative), format='xml')
    return graph


def _nquads(graph, uri, scope):
    # Allocate blank node labels within a single entity graph.
    dataset = Dataset()
    target = dataset.graph(URIRef(uri))
    for triple in graph:
        target.add(tuple(BNode(scope + str(term)) if isinstance(term, BNode) else term for term in triple))
    return dataset.serialize(format='nquads', encoding='utf-8')


def prepare(s3, config, key, digest, directory, batch_size=500):
    if not digest or batch_size < 1:
        raise ValueError('A manifest SHA and positive batch size are required')
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest, actual = _manifest(s3, config, key, digest)
    if manifest['mode'] == 'local_archive_snapshot':
        from .archive import LocalArchive, ArchiveS3
        archive = LocalArchive(config, manifest, actual)
        s3 = ArchiveS3(s3, archive)
    else:
        archive = None
    if manifest['mode'] not in ('local_snapshot', 'local_archive_snapshot'):
        raise ValueError('A local_snapshot manifest is required')
    mappings = load_mappings(config)
    fingerprint = mapping_fingerprint(config, mappings)
    identity = canonical_json({'key': key, 'sha256': actual, 'mapping': fingerprint,
                               'namespace': config.graph_namespace, 'batch_size': batch_size}).decode()
    db = sqlite3.connect(root / 'journal.sqlite3')
    try:
        db.executescript('''CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);
            CREATE TABLE IF NOT EXISTS records(entity_key TEXT PRIMARY KEY, graph_uri TEXT,
              event_id TEXT, modified TEXT, source_key TEXT, sha TEXT, triples INTEGER, part INTEGER);
            CREATE TABLE IF NOT EXISTS parts(n INTEGER PRIMARY KEY,sha TEXT);''')
        old = db.execute("SELECT v FROM meta WHERE k='identity'").fetchone()
        if old and old[0] != identity:
            raise ValueError('Bulk directory belongs to another import')
        with db:
            db.execute("INSERT OR IGNORE INTO meta VALUES('identity',?)", (identity,))
        parts = dict(db.execute('SELECT n,sha FROM parts'))
        for n, checksum in parts.items():
            if _digest_file(root / f'part-{n:06d}.nq') != checksum:
                raise ValueError('Corrupt prepared part')
        refs = manifest['objects']
        for start in range(0, len(refs), batch_size):
            n = start // batch_size
            if n in parts:
                continue
            path = root / f'part-{n:06d}.nq'
            temp = path.with_suffix('.tmp')
            try:
                with db, temp.open('wb') as stream:
                    for ref in refs[start:start + batch_size]:
                        event, entity_key, checksum = _verify_ref(s3, config, ref)
                        uri = entity_graph_uri(config.graph_namespace, entity_key)
                        relative = ref['key'][len(config.events_prefix):]
                        graph = _graph(config, mappings, event, relative, uri)
                        stream.write(_nquads(graph, uri, event['event_id']))
                        db.execute('INSERT INTO records VALUES(?,?,?,?,?,?,?,?)',
                                   (entity_key, uri, event['event_id'], event['source_modified_at'],
                                    ref['key'], checksum, len(graph), n))
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temp, path)
                    db.execute('INSERT INTO parts VALUES(?,?)', (n, _digest_file(path)))
            finally:
                temp.unlink(missing_ok=True)
        count = db.execute('SELECT count(*) FROM records').fetchone()[0]
        if count != len(refs):
            raise ValueError('Prepared entity count differs from manifest')
        result = {'manifest_key': key, 'manifest_sha256': actual, 'epoch_id': manifest['epoch_id'],
                  'mapping_version': fingerprint, 'entities': count,
                  'triples': db.execute('SELECT coalesce(sum(triples),0) FROM records').fetchone()[0],
                  'parts': {str(n): sha for n, sha in db.execute('SELECT n,sha FROM parts')}}
        temp = root / 'prepared.json.tmp'
        temp.write_bytes(canonical_json(result))
        os.replace(temp, root / 'prepared.json')
        return {k: result[k] for k in ('entities', 'triples', 'manifest_sha256', 'epoch_id')}
    finally:
        db.close()
        if archive:
            archive.close()


def confirm(s3, config, directory, checkpoint_path, expected_sha, confirm_repository):
    if config.backend != 'graphdb' or config.graphdb_repository != confirm_repository:
        raise ValueError('Explicit GraphDB repository confirmation required')
    root = Path(directory)
    prepared = object_json((root / 'prepared.json').read_bytes(), 'prepared')
    if prepared['manifest_sha256'] != expected_sha:
        raise ValueError('Prepared manifest SHA mismatch')
    mappings = load_mappings(config)
    fingerprint = mapping_fingerprint(config, mappings)
    if fingerprint != prepared['mapping_version']:
        raise ValueError('Mapping changed after preparation')
    manifest, digest = _manifest(s3, config, prepared['manifest_key'], expected_sha)
    archive = None
    if manifest['mode'] == 'local_archive_snapshot':
        from .archive import LocalArchive, ArchiveS3
        archive = LocalArchive(config, manifest, digest)
        s3 = ArchiveS3(s3, archive)
    db = sqlite3.connect(f'file:{root / "journal.sqlite3"}?mode=ro', uri=True)
    checkpoint = None
    temporary = None
    try:
        identity = json.loads(db.execute("SELECT v FROM meta WHERE k='identity'").fetchone()[0])
        if identity != {'key': prepared['manifest_key'], 'sha256': digest, 'mapping': fingerprint,
                        'namespace': config.graph_namespace, 'batch_size': identity['batch_size']}:
            raise ValueError('Preparation identity mismatch')
        for n, checksum in db.execute('SELECT n,sha FROM parts'):
            if _digest_file(root / f'part-{n:06d}.nq') != checksum or prepared['parts'].get(str(n)) != checksum:
                raise ValueError('Prepared part checksum mismatch')
        refs = {ref['key']: ref for ref in manifest['objects']}
        target = Path(checkpoint_path)
        if target.exists():
            raise ValueError('Checkpoint must be a new file')
        expected_graphs = {row[0] for row in db.execute('SELECT graph_uri FROM records WHERE triples > 0')}
        response = requests.get(config.store_url + '/repositories/' + confirm_repository + '/contexts',
                                 headers={'Accept': 'application/sparql-results+json'},
                                 auth=(config.store_username, config.store_password) if config.store_username else None,
                                 timeout=config.store_timeout)
        response.raise_for_status()
        actual_graphs = {row['contextID']['value'] for row in response.json()['results']['bindings']}
        if actual_graphs != expected_graphs:
            raise ValueError('GraphDB named graph set differs from prepared import')
        del response, actual_graphs, expected_graphs
        # Compare explicit GraphDB data with the checksummed native projections.
        # Fetch small groups of contexts to avoid one HTTP request per entity.
        index = 0
        for (part,) in db.execute('SELECT n FROM parts ORDER BY n'):
            expected = Dataset()
            expected.parse(root / f'part-{part:06d}.nq', format='nquads')
            rows = iter(db.execute('SELECT entity_key,graph_uri,event_id,modified,source_key,sha,triples '
                                   'FROM records WHERE part=?', (part,)))
            while batch := list(islice(rows, 20)):
                params = [('infer', 'false')] + [('context', '<' + row[1] + '>') for row in batch]
                response = requests.get(config.store_url + '/repositories/' + confirm_repository + '/statements',
                                        params=params, headers={'Accept': 'application/n-quads'},
                                        auth=(config.store_username, config.store_password) if config.store_username else None,
                                        timeout=config.store_timeout)
                response.raise_for_status()
                actual = Dataset()
                actual.parse(data=response.content, format='nquads')
                for key, uri, event_id, modified, source_key, checksum, triples in batch:
                    ref = refs.pop(source_key, None)
                    if not ref or ref['sha256'] != checksum or ref['event_id'] != event_id or uri != entity_graph_uri(config.graph_namespace, key):
                        raise ValueError('Journal differs from manifest')
                    event, verified_key, _ = _verify_ref(s3, config, ref)
                    if verified_key != key or event['source_modified_at'] != modified:
                        raise ValueError('Journal event metadata mismatch')
                    expected_graph = expected.graph(URIRef(uri))
                    if len(expected_graph) != triples or not isomorphic(expected_graph, actual.graph(URIRef(uri))):
                        raise ValueError('GraphDB graph differs from native projection')
                    index += 1
                if index % 1000 == 0:
                    print(f'Verified {index} named graphs', flush=True)
        if refs:
            raise ValueError('Journal is incomplete')
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + '.building-' + os.urandom(8).hex())
        checkpoint = Checkpoint(temporary)
        checkpoint.bind_store_v2('graphdb', config.store_url + '/repositories/' + confirm_repository + '/rdf-graphs/service')
        for key, uri, event_id, modified, source_key, checksum in db.execute(
                'SELECT entity_key,graph_uri,event_id,modified,source_key,sha FROM records'):
            checkpoint.save_entity(key, uri, event_id, modified, False, source_key, checksum, fingerprint)
        checkpoint.finish_v2_run(manifest['run_id'], prepared['manifest_key'], manifest.get('created_at'),
                                 'local_snapshot', manifest['epoch_id'], digest, fingerprint)
        if archive:
            checkpoint.set_meta('snapshot_archive_sha256', manifest['archive_sha256'])
        if checkpoint.db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Checkpoint integrity check failed')
        checkpoint.close()
        checkpoint = None
        os.link(temporary, target)
        temporary.unlink()
        return {'entities': len(manifest['objects']), 'epoch_id': manifest['epoch_id'], 'manifest_sha256': digest}
    finally:
        if checkpoint:
            checkpoint.close()
        db.close()
        if archive:
            archive.close()
        if temporary:
            temporary.unlink(missing_ok=True)
            temporary.with_suffix(temporary.suffix + '.lock').unlink(missing_ok=True)


def main():
    import argparse
    from ..config import load_config
    from ..cli import make_s3
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    prep = sub.add_parser('prepare')
    prep.add_argument('--key', required=True)
    prep.add_argument('--sha256', required=True)
    prep.add_argument('--directory', required=True, type=Path)
    verify = sub.add_parser('confirm')
    verify.add_argument('--directory', required=True, type=Path)
    verify.add_argument('--sha256', required=True)
    verify.add_argument('--checkpoint', required=True, type=Path)
    verify.add_argument('--confirm-repository', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    config = load_config(args.config.resolve())
    s3 = make_s3(config)
    if args.command == 'prepare':
        result = prepare(s3, config, args.key, args.sha256, args.directory)
    else:
        result = confirm(s3, config, args.directory, args.checkpoint, args.sha256, args.confirm_repository)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
