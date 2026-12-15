"""Regression coverage for preserving original inputs through a Gemini account handoff."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

SNAPSHOT = Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot'
sys.path[:0] = [str(SNAPSHOT / 'workbench'), str(SNAPSHOT / 'flow/console')]
import gemini_image_input as vision
from live_pool import RealPool
from official_pool import CONTEXT_BRIDGE_MAX_CHARS, OfficialPool
from test_flow_regressions import fixture_directory


class VisionHandoff(unittest.TestCase):
    def setUp(self):
        self.pool = RealPool.__new__(RealPool)
        self.pool.state_dir = self.enterContext(fixture_directory())
        self.directory = self.pool.state_dir / 'uploads' / 'test'
        self.directory.mkdir(parents=True)
        self.addCleanup(vision._video_frames.cache_clear)
        self.cv = Mock(error=RuntimeError)
        self.capture = self.cv.VideoCapture.return_value
        self.capture.get.return_value = 32
        self.capture.read.return_value = (True, SimpleNamespace(shape=(16, 16)))
        jpeg = self.jpeg('blue')
        self.cv.imencode.return_value = (True, SimpleNamespace(tobytes=lambda: jpeg))
        self.enterContext(patch.dict(sys.modules, cv2=self.cv))

    @staticmethod
    def jpeg(color):
        stream = BytesIO()
        Image.new('RGB', (16, 16), color).save(stream, 'JPEG')
        return stream.getvalue()

    def upload(self, index, ext, data):
        (self.directory / f'{index}.{ext}').write_bytes(data)
        return dict(index=index, extension=ext, sha256=sha256(data).hexdigest())

    def test_sparse_out_of_order_ids_and_prompt_order_are_preserved(self):
        items = [self.upload(3, 'jpg', self.jpeg('red')), self.upload(1, 'jpg', self.jpeg('green'))]
        expanded, sources = vision.files_for(self.pool, 'test', items)
        self.assertEqual(expanded, items)
        self.assertEqual([path.name for path in sources], ['3.jpg', '1.jpg'])
        self.cv.VideoCapture.assert_not_called()

    def test_mixed_media_revalidate_originals_and_reuse_frames_without_clobbering(self):
        items = [self.upload(0, 'mp4', b'0000ftypmp42'), self.upload(1, 'jpg', self.jpeg('red'))]
        original = {p.name:p.read_bytes() for p in self.directory.iterdir()}
        for _ in range(2):
            expanded, sources = vision.files_for(self.pool, 'test', items)
            self.assertEqual(expanded[-1], items[1])
            self.assertEqual(sources[-1].name, '1.jpg')
            self.assertEqual(len(expanded), len({x['index'] for x in expanded}))
            self.assertEqual(len(vision.prompt_parts('describe', expanded, sources)), 10)
        self.capture.release.assert_called_once()
        self.cv.VideoCapture.assert_called_once()
        self.assertEqual(original, {p.name:p.read_bytes() for p in self.directory.iterdir()})
        (self.directory / '0.mp4').write_bytes(b'0000ftypchanged')
        with self.assertRaises(ValueError):
            vision.files_for(self.pool, 'test', items)
        self.cv.VideoCapture.assert_called_once()

    def test_frame_size_and_combined_size_limits(self):
        items = [self.upload(0, 'mp4', b'0000ftypmp42'), self.upload(1, 'jpg', self.jpeg('red'))]
        with patch.object(vision, 'MAX_TOTAL_BYTES', len(self.jpeg('blue')) * 8):
            with self.assertRaises(ValueError):
                vision.files_for(self.pool, 'test', items)
        vision._video_frames.cache_clear()
        with patch.object(vision, 'MAX_FILE_BYTES', 32):
            with self.assertRaises(ValueError):
                vision.files_for(self.pool, 'test', items[:1])
        self.assertEqual(self.capture.release.call_count, 2)


class TextHandoff(unittest.TestCase):
    def bridge(self, turns):
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE conversations(id,native_json);
                CREATE TABLE conversation_turns(request_id,conversation_id,prompt);
                CREATE TABLE requests(request_id,response,status,created);
                INSERT INTO conversations VALUES('c','{"context_bridge":true}');
            """)
            for number, (question, answer) in enumerate(turns):
                db.execute("INSERT INTO conversation_turns VALUES(?,'c',?)", (number, question))
                db.execute("INSERT INTO requests VALUES(?,?,'completed',?)", (number, answer, number))
            text = OfficialPool.context_bridge_prompt(db, 'c', 'next')
        self.assertLessEqual(len(text), CONTEXT_BRIDGE_MAX_CHARS)
        return text

    def test_recent_middle_of_both_question_and_answer_survives(self):
        question = 'a'*500 + 'SHOT_218_RED_HAT' + 'b'*500
        answer = 'c'*600 + 'REPLY_218' + 'd'*600
        text = self.bridge([(question, answer), ('follow-up', 'acknowledged')])
        self.assertIn(question, text)
        self.assertIn(answer, text)
        self.assertLess(text.index(answer), text.index('follow-up'))

    def test_middle_instruction_survives_oversized_history(self):
        long_prompt = 'a'*7000 + '必须留下 SHOT_218_RED_HAT' + 'b'*7000
        text = self.bridge([(long_prompt, 'c'*20000)])
        self.assertIn('必须留下 SHOT_218_RED_HAT', text)
        self.assertIn('已省略', text)
        text = self.bridge([(long_prompt, 'ok')] + [('new', 'd'*650) for _ in range(14)])
        self.assertIn('必须留下 SHOT_218_RED_HAT', text)
        self.assertIn('d'*650, text)
