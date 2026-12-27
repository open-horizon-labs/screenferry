"""uv run --with 'pillow>=11.3' python -m unittest discover -s tests -p test_agent_ocr.py"""
import importlib.util
from io import BytesIO
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import agent_ocr as ocr


# For the stubbed engine only: PNG header with a known pixel extent.
PNG = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('!II', 240, 100)
HEADER = b'level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n'
SAVE = b'5\t1\t1\t1\t1\t1\t10\t12\t36\t10\t95.7\tSave\n'


def engine(tsv):
    return patch('agent_ocr.subprocess.run', return_value=subprocess.CompletedProcess([], 0, tsv))


class Recognition(unittest.TestCase):
    def test_stdin_only_and_absolute_word_boxes_grouped_by_block(self):
        tsv = (HEADER + b'1\t1\t0\t0\t0\t0\t0\t0\t240\t100\t-1\t\n' + SAVE
               + b'5\t1\t1\t1\t1\t2\t51\t12\t20\t10\t69.99\tAs\n'
               + b'5\t1\t2\t1\t1\t1\t10\t42\t50\t12\t98\tCancel\n')
        with patch.dict(os.environ, OMP_THREAD_LIMIT='2'), engine(tsv) as run:
            result = ocr.recognize(PNG, left=100, top=20)
        self.assertEqual(result, dict(truncated=False, lines=[
            dict(text='Save As', words=[[110, 32, 36, 10, 95], [151, 32, 20, 10, 69]]),
            dict(text='Cancel', words=[[110, 62, 50, 12, 98]])]))
        self.assertEqual(run.call_args.args[0][1:3], ['stdin', 'stdout'])
        self.assertEqual(run.call_args.kwargs['input'], PNG)
        self.assertEqual(run.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '2')
        with self.assertRaisesRegex(ValueError, 'confidence'):
            ocr.match_text(result, 'Save as')

    def test_cache_never_reuses_changed_text_or_wrong_crop_origin(self):
        cache = {}
        first = HEADER + SAVE
        next_frame = HEADER + SAVE.replace(b'Save', b'Edit')
        with patch('agent_ocr.subprocess.run', side_effect=[
                subprocess.CompletedProcess([], 0, data) for data in (first, next_frame, next_frame)]) as run:
            ocr.recognize(PNG, cache=cache)
            self.assertEqual(ocr.match_text(ocr.recognize(PNG, cache=cache), 'Save'), (28, 17))
            changed = ocr.recognize(PNG + b'changed', cache=cache)
            self.assertEqual(ocr.match_text(changed, 'Edit'), (28, 17))
            moved = ocr.recognize(PNG + b'changed', left=22, top=43, cache=cache)
            self.assertEqual(ocr.match_text(moved, 'Edit'), (50, 60))
            self.assertEqual(run.call_count, 3)

    @unittest.skipUnless(importlib.util.find_spec('PIL'), 'Needs Pillow')
    def test_parallel_reads_keep_distinct_rows_and_global_word_limit(self):
        from PIL import Image
        image = Image.new('L', (2000, 1000), 255)
        buf = BytesIO()
        image.save(buf, format='PNG')
        with patch.object(os, 'process_cpu_count', return_value=2, create=True), engine(HEADER + SAVE):
            result = ocr.recognize(buf.getvalue(), left=10, top=25)
            self.assertEqual([l['words'][0][:2] for l in result['lines']], [[20, 37], [20, 537]])
            with self.assertRaisesRegex(ValueError, 'Ambiguous'):
                ocr.match_text(result, 'Save')
            with patch.object(ocr, 'MAX_WORDS', 1):
                partial = ocr.recognize(buf.getvalue())
                self.assertEqual(len(partial['lines']), 1)
                self.assertTrue(partial['truncated'])
                with self.assertRaisesRegex(ValueError, 'truncated'):
                    ocr.match_text(partial, 'Save')

    @unittest.skipUnless(shutil.which('tesseract') and importlib.util.find_spec('PIL'),
                         'Needs Tesseract and Pillow')
    def test_label_across_nominal_cut_and_unchanged_neighbors(self):
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new('RGB', (1920, 1080), 'white')
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=44)
        draw.rectangle((0, 0, 3, 1079), fill='black')
        draw.text((50, 80), 'Settings', font=font, fill='black')
        draw.text((50, 518), 'Continue', font=font, fill='black')
        cache = {}

        def read():
            buf = BytesIO()
            image.save(buf, format='PNG')
            with patch.object(os, 'process_cpu_count', return_value=2, create=True):
                return ocr.recognize(buf.getvalue(), left=113, top=42, cache=cache)

        first = read()
        x, y = ocr.match_text(first, 'Continue')
        self.assertTrue(163 <= x < 390 and 560 <= y < 614)
        draw.text((50, 840), 'Continue', font=font, fill='black')
        second = read()
        self.assertEqual(ocr.match_text(first, 'Settings'), ocr.match_text(second, 'Settings'))
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            ocr.match_text(second, 'Continue')

    def test_truncation_requires_an_extra_nonempty_word(self):
        full = HEADER + SAVE * ocr.MAX_WORDS + SAVE.replace(b'Save', b' ')
        with engine(full):
            self.assertFalse(ocr.recognize(PNG)['truncated'])
        with engine(full + SAVE.replace(b'Save', b'Extra')):
            result = ocr.recognize(PNG)
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['lines'][0]['words']), ocr.MAX_WORDS)
        self.assertNotIn('Extra', result['lines'][0]['text'])
        with self.assertRaisesRegex(ValueError, 'truncated'):
            ocr.match_text(result, 'Save')

    def test_invalid_input_and_output_never_return_partial_text(self):
        with engine(HEADER) as run:
            with self.assertRaisesRegex(ValueError, 'PNG'):
                ocr.recognize(b'not a screenshot')
            run.assert_not_called()
        for bad in (b'not TSV', HEADER + SAVE + b'broken\n', HEADER + SAVE.replace(b'95.7', b'nan'),
                    HEADER + SAVE.replace(b'36', b'231'), HEADER + SAVE.replace(b'Save', b'Save As')):
            with self.subTest(bad=bad), engine(bad), self.assertRaisesRegex(ValueError, 'Invalid'):
                ocr.recognize(PNG)

    def test_engine_failures_keep_private_output_out_of_errors(self):
        for failure, expected in [(FileNotFoundError('private'), 'Install Tesseract'),
                                  (subprocess.TimeoutExpired('private', 15), 'timed out'),
                                  (subprocess.CompletedProcess([], 1, b'private', b'private'), 'English')]:
            with patch('agent_ocr.subprocess.run', side_effect=[failure]):
                with self.assertRaisesRegex(ValueError, expected) as exc:
                    ocr.recognize(PNG)
                self.assertNotIn('private', str(exc.exception))

    @unittest.skipUnless(shutil.which('tesseract') and importlib.util.find_spec('PIL'),
                         'Needs Tesseract and Pillow')
    def test_local_tesseract_on_rendered_labels(self):
        from PIL import Image, ImageDraw, ImageFont
        if b'eng' not in subprocess.check_output(['tesseract', '--list-langs']).splitlines():
            self.skipTest('Needs English trained data')
        image = Image.new('RGB', (960, 540), 'white')
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=40)
        draw.text((40, 30), 'Settings', fill='black', font=font)
        draw.text((600, 400), 'Continue', fill='black', font=font)
        out = BytesIO()
        image.save(out, format='PNG')
        result = ocr.recognize(out.getvalue(), left=300, top=150)
        self.assertIn('Settings', [line['text'] for line in result['lines']])
        x, y = ocr.match_text(result, 'continue')
        self.assertTrue(900 <= x < 1100 and 550 <= y < 600, (x, y))


class Matching(unittest.TestCase):
    def setUp(self):
        self.boxes = [[10, 20, 24, 11, 70], [40, 20, 24, 11, 94]]
        self.reading = dict(truncated=False, lines=[dict(text='Save File', words=self.boxes)])

    def test_whole_words_and_phrase_center_avoid_whitespace(self):
        self.assertEqual(ocr.match_text(self.reading, 'FILE'), (52, 25))
        self.assertIn(ocr.match_text(self.reading, '  save   fILE  '), [(22, 25), (52, 25)])
        for query in ('', '  ', 'Sav', 'File.', 'Save files', 'Save\nFile'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                ocr.match_text(self.reading, query)

    def test_never_cross_lines_or_choose_between_confidence_scores(self):
        self.reading['lines'].append(dict(text='SAVE', words=[[5, 60, 30, 10, 40]]))
        with self.assertRaisesRegex(ValueError, 'not found'):
            ocr.match_text(self.reading, 'File Save')
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            ocr.match_text(self.reading, 'save')

    def test_overlapping_occurrences_are_ambiguous(self):
        self.reading['lines'][0]['text'] = 'go go go'
        self.boxes.append([72, 20, 24, 11, 90])
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            ocr.match_text(self.reading, 'go go')

    def test_rejects_invalid_geometry_and_disjoint_labels(self):
        for box in ([-1, 20, 24, 10, 95], [40, 20, 0, 11, 95], [40, 20, 24, -1, 95],
                    [40.5, 20, 24, 11, 95], [40, 20, 24, 11], [40, 20, 24, 11, float('nan')],
                    [150, 20, 24, 11, 95], [40, 60, 24, 11, 95], [0, 20, 8, 11, 95]):
            self.boxes[1] = box
            with self.subTest(box=box), self.assertRaises(ValueError):
                ocr.match_text(self.reading, 'Save File')
        self.boxes.pop()
        with self.assertRaises(ValueError):
            ocr.match_text(self.reading, 'Save File')
