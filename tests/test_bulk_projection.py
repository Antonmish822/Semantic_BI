import importlib.util
import tempfile
import unittest
from pathlib import Path

from rdflib import BNode, Dataset, Graph, Literal, URIRef
from rdflib.compare import isomorphic
from pipelines.bitrix24.v2.bulk import _nquads
from pipelines.bitrix24.mapper import load_mappings, transform_event
from pipelines.core.checkpoint import Checkpoint
from pipelines.bitrix24.v2.protocol import canonical_json, object_json
from test_loader_v2 import make_config, make_event


class BulkProjectionTests(unittest.TestCase):
    def test_bulk_checkpoint_initialization_and_part_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp) / 'state.sqlite3')
            try:
                cp.initialize_entities([('p/deal/1', 'urn:g:1', 'event', 'time', 'key', 'sha')], 'map')
                self.assertEqual(cp.get_entity('p/deal/1')['mapping_version'], 'map')
                with self.assertRaises(RuntimeError):
                    cp.initialize_entities([], 'map')
            finally:
                cp.close()
        parts = {str(n): str(n) for n in range(12)}
        self.assertEqual(object_json(canonical_json({'parts': parts}), 'prepared')['parts'], parts)

    def test_blank_nodes_are_scoped_per_named_graph(self):
        graph = Graph()
        graph.add((URIRef('urn:s'), URIRef('urn:p'), BNode('same')))
        graph.add((BNode('same'), URIRef('urn:q'), Literal('текст', lang='ru')))
        data = _nquads(graph, 'urn:graph:1', 'a') + _nquads(graph, 'urn:graph:2', 'b')
        dataset = Dataset()
        dataset.parse(data=data, format='nquads')
        a, b = dataset.graph(URIRef('urn:graph:1')), dataset.graph(URIRef('urn:graph:2'))
        self.assertTrue(isomorphic(graph, a))
        self.assertTrue(isomorphic(graph, b))
        self.assertFalse(set(a.all_nodes()) & set(b.all_nodes()) & {x for x in a.all_nodes() if isinstance(x, BNode)})

    @unittest.skipUnless(importlib.util.find_spec('cccr_py'), 'native CCCR unavailable')
    def test_native_lead_status_and_named_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp)
            mappings = load_mappings(config)
            event = {'payload': {'ENTITY_ID': 'STATUS', 'STATUS_ID': 'NEW', 'NAME': 'Новый'}, 'bindings': []}
            rdf = transform_event(config, mappings, event, 'lead_status/STATUS:NEW/event.json')
            graph = Graph().parse(data=rdf, format='xml')
            self.assertGreater(len(graph), 0)
            dataset = Dataset()
            dataset.parse(data=_nquads(graph, 'urn:graph:status', 'status'), format='nquads')
            self.assertTrue(isomorphic(graph, dataset.graph(URIRef('urn:graph:status'))))
