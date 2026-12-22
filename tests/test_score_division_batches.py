"""Regression for the raw export, conversion receipt and resumed import."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from qwen_local_harness.scores import adapters, batches, music
from test_score_division_repair import exercise


class BatchUnitTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.part = self.home / 'part-a'
        self.part.mkdir()
        self.raw = ET.tostring(exercise())
        with (
            patch.object(adapters, 'decode', return_value=[{'page': 1, 'navigation_read': True}]),
            patch.object(adapters, 'recognize', return_value=self.raw),
            patch.object(batches.compare, 'map_pages', return_value=[]),
            patch.object(batches.geometry, 'remap', return_value=None),
            patch.object(batches.partition, 'repair') as partition,
            patch.object(batches.recognition, 'supplement') as supplement,
        ):
            self.record = batches.recognize_batch(
                self.part, None, 'png', [1], {}, lambda: None, lambda **kw: None)
            partition.assert_not_called()
            supplement.assert_not_called()

    def resume(self, record):
        dest = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home)))
        with patch.object(batches, 'batches', return_value=[(self.part, record)]):
            initial, _, _, issues, _ = batches.prepare(
                dest, {'kind': 'png', 'choices': {}, 'fingerprint': 'job'}, lambda: None, lambda **kw: None)
        self.assertEqual(music.parse((dest/'recognized.musicxml').read_bytes()).findtext('.//divisions'), '0')
        return initial, issues

    def test_holds_survive_resume_for_legacy_and_v2(self):
        initial, issues = self.resume(self.record)
        self.assertEqual((self.part/'recognized.musicxml').read_bytes(), self.raw)
        self.assertEqual(initial.findtext('.//divisions'), '1')
        self.assertEqual([h['index'] for h in issues if not h.get('scope')], [0,1,2])
        self.assertTrue(any(h.get('scope') == 'score' and h.get('division_repair') == 2 for h in issues))
        self.assertTrue(all(h.get('deferred') and h.get('division_repair') == 2 for h in issues))
        from qwen_local_harness.scores import pipeline
        from unittest.mock import Mock
        job = Mock(s={'holds': [h for h in issues if not h.get('scope')]})
        pipeline.Pipeline.audit(job, music.inspect(initial), resumed=True)
        job.recover.assert_not_called()
        job.features.assert_not_called()

    def test_missing_or_changed_receipt_and_forged_edition_stay_blocked(self):
        for key in ('missing', 'factor', 'edition'):
            with self.subTest(key=key):
                record = copy.deepcopy(self.record)
                if key == 'missing':
                    del record['division']
                elif key == 'factor':
                    record['division']['factor'] = 3
                else:
                    path = self.part/'initial.musicxml'
                    path.write_bytes(path.read_bytes().replace(b'<step>D', b'<step>E'))
                with self.assertRaises(music.Problem):
                    self.resume(record)
