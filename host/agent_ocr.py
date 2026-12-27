"""Local, in-memory OCR of one window or crop. Coordinates always refer to the window."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import os
import struct
import subprocess


MAX_WORDS = 2000
_HEADER = b'level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext'


def _parse(tsv, width, height, left, top):
    rows = BytesIO(tsv)
    if rows.readline().rstrip(b'\r\n') != _HEADER:
        raise ValueError
    lines = []
    tokens = []
    boxes = []
    previous = None
    count = 0
    truncated = False
    for row in rows:
        fields = row.rstrip(b'\r\n').split(b'\t', 11)
        if len(fields) != 12 or fields[0] not in (b'1', b'2', b'3', b'4', b'5'):
            raise ValueError
        if fields[0] != b'5':
            continue
        token = fields[11].decode().strip()
        if not token:
            continue
        if count == MAX_WORDS:
            truncated = True
            break
        x, y, w, h = map(int, fields[6:10])
        confidence = float(fields[10])
        if not (0 <= x < x + w <= width and 0 <= y < y + h <= height
                and 0 <= confidence <= 100 and len(token.split()) == 1):
            raise ValueError
        # Line numbers restart in each paragraph and block.
        key = fields[1:5]
        if tokens and previous != key:
            lines.append(dict(text=' '.join(tokens), words=boxes))
            tokens, boxes = [], []
        previous = key
        tokens.append(token)
        boxes.append([left + x, top + y, w, h, int(confidence)])
        count += 1
    if tokens:
        lines.append(dict(text=' '.join(tokens), words=boxes))
    return dict(lines=lines, truncated=truncated)


def _read(pixels, width, height, left, top):
    try:
        result = subprocess.run(
            ['tesseract', 'stdin', 'stdout', '-l', 'eng', '--psm', '11', 'tsv'],
            input=pixels, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
            env={'OMP_THREAD_LIMIT': '1', **os.environ})
    except OSError:
        raise ValueError('Install Tesseract and English (eng) language data on the MCP machine') from None
    except subprocess.TimeoutExpired:
        raise ValueError('Tesseract OCR timed out; run read_text on a smaller region') from None
    if result.returncode:
        raise ValueError('Tesseract OCR failed; check the PNG screenshot and English (eng) language data')
    try:
        return _parse(result.stdout, width, height, left, top)
    except ValueError:
        raise ValueError('Invalid Tesseract TSV output; check the local Tesseract installation') from None


def _bands(gray, count):
    """Split near evenly spaced rows, but only in gaps between lines of text."""
    from PIL import Image, ImageChops

    edges = ImageChops.difference(gray, ImageChops.offset(gray, 1, 0)).point([0] * 20 + [255] * 236)
    # A window border or column divider can otherwise obstruct every possible cut.
    borders = edges.resize((gray.width, 1), Image.Resampling.BOX).point([0] * 224 + [255] * 32)
    if borders.getbbox():
        edges.paste(0, (0, 0, *gray.size), borders.resize(gray.size, Image.Resampling.NEAREST))
    rows = bytes(edges.getprojection()[1])
    height = gray.height
    radius = height // (3 * count)
    cuts = [0]
    gap = bytes(12)
    for i in range(1, count):
        target = height * i // count
        # Leave at least six pixels of margin on both sides. Never force a cut
        # through a dense area just to keep another worker busy.
        before = rows.rfind(gap, target - radius, target + 6)
        after = rows.find(gap, target - 6, target + radius)
        choices = [y + 6 for y in (before, after) if y >= 0]
        if choices:
            cuts.append(min(choices, key=lambda y: abs(y - target)))
    cuts.append(height)
    return list(zip(cuts, cuts[1:]))


def recognize(png: bytes, *, left: int = 0, top: int = 0, cache: dict | None = None) -> dict:
    """OCR one fresh capture, optionally reusing identical regions of the previous frame."""
    if (len(png) < 24 or not png.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR')
            or left < 0 or top < 0):
        raise ValueError('Invalid PNG screenshot or crop origin')
    width, height = struct.unpack_from('!II', png, 16)
    frame_key = None
    if cache is not None:
        frame_key = (left, top, hashlib.sha256(png).digest())
        previous = cache.get(frame_key)
        if previous is not None:
            return previous
    cpus = getattr(os, 'process_cpu_count', os.cpu_count)() or 1
    workers = min(12, cpus, height // 190, width * height // 500_000)
    image = None
    bands = [(0, height)]
    if workers > 1:
        from PIL import Image
        image = Image.open(BytesIO(png), formats=['PNG'])
        bands = _bands(image.convert('L'), workers)
        if len(bands) > 1 and image.mode not in ('RGB', 'L'):
            image = image.convert('RGB')

    def band(bounds):
        y, end = bounds
        # Preserve color for Tesseract's own thresholding. Binary PPM/PGM avoids
        # compressing each band back to PNG.
        magic = b'P6' if image.mode == 'RGB' else b'P5'
        pixels = b'%s\n%d %d\n255\n' % (magic, width, end - y) + image.crop((0, y, width, end)).tobytes()
        key = None
        if cache is not None:
            key = (left, top + y, hashlib.sha256(pixels).digest())
            previous = cache.get(key)
            if previous is not None:
                return key, previous
        return key, _read(pixels, width, end - y, left, top + y)

    if len(bands) == 1:
        result = _read(png, width, height, left, top)
        parts = []
    else:
        with ThreadPoolExecutor(max_workers=len(bands)) as pool:
            parts = list(pool.map(band, bands))
        result = _combine(parts)
    # Retain only the last frame's text and geometry, never pixels or click tickets.
    if cache is not None:
        cache.clear()
        if not result['truncated']:
            cache.update(parts)
            cache[frame_key] = result
    return result


def _combine(parts):
    lines = []
    remaining = MAX_WORDS
    for _, part in parts:
        for line in part['lines']:
            n = len(line['words'])
            if n > remaining:
                if remaining:
                    lines.append(dict(text=' '.join(line['text'].split()[:remaining]), words=line['words'][:remaining]))
                return dict(lines=lines, truncated=True)
            lines.append(line)
            remaining -= n
        if part['truncated']:
            return dict(lines=lines, truncated=True)
    return dict(lines=lines, truncated=False)


def match_text(ocr: dict, text: str) -> tuple[int, int]:
    """Find one literal phrase before considering confidence or click geometry."""
    wanted = text.casefold().split()
    if not wanted or len(text.strip().splitlines()) != 1:
        raise ValueError('Specify nonempty text on one line')
    if ocr['truncated']:
        raise ValueError('OCR was truncated; run read_text on a smaller region')
    match = None
    for line in ocr['lines']:
        tokens = line['text'].casefold().split()
        if len(tokens) != len(line['words']):
            raise ValueError('Invalid OCR word boxes')
        for i in range(len(tokens) - len(wanted) + 1):
            if tokens[i] != wanted[0] or tokens[i:i + len(wanted)] != wanted:
                continue
            if match is not None:
                raise ValueError('Ambiguous OCR text; specify more words or run read_text on a smaller region')
            match = line['words'][i:i + len(wanted)]
    if match is None:
        raise ValueError('Text not found; specify whole words on one OCR line')

    for i, box in enumerate(match):
        if (not isinstance(box, list) or len(box) != 5 or any(type(v) is not int for v in box[:4])):
            raise ValueError('Invalid OCR word box')
        x, y, w, h, confidence = box
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            raise ValueError('Invalid OCR word box')
        if type(confidence) not in (int, float) or not 70 <= confidence <= 100:
            raise ValueError('Low or invalid OCR confidence; inspect the screenshot instead')
        if i:
            px, py, pw, ph, _ = match[i - 1]
            if not (px + pw <= x <= px + pw + max(h, ph) and y < py + ph and py < y + h):
                raise ValueError('OCR words are not adjacent on one line; inspect the screenshot instead')

    # A phrase midpoint can be whitespace. Click the nearest actual word center.
    middle = (match[0][0] + match[-1][0] + match[-1][2]) // 2
    x, y, w, h, _ = min(match, key=lambda b: abs(b[0] + b[2] // 2 - middle))
    return x + w // 2, y + h // 2
