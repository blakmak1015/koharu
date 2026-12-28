"""Colab worker: takes back-catalogue chapters from the site's queue, finds, reads and erases
the text with koharu (`colab_ocr`), and sends the pages back WITHOUT a translation. The site
keeps the chapter hidden until its Audit writes the Thai.

Usage: MANGATH_AGENT_KEY=mdk_... python ocr_worker.py <colab_ocr binary> [chapters]
Ctrl+C (Colab's stop button) hands the current chapter back to the queue.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image, ImageDraw, ImageFont

SITE = os.environ.get('MANGATH_SITE', 'https://manga-th.net')
AGENT_API = '/api/admin/translation/agent/'
HEARTBEAT_SECONDS = 30  # the site takes the chapter back after 3 minutes of silence
TRIES = 3
TRANSFERS = 6  # pages downloaded or uploaded at once, while koharu works on another
WEBP_MAX_SIDE = 16383
FONT = os.environ.get('WATERMARK_FONT', '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf')


class Stopped(Exception):
    """The site refused the key: no other chapter would work either."""


def http(url, data=None, content_type=None, key=None, tries=TRIES):
    headers = {'User-Agent': 'koharu-colab'}
    if content_type:
        headers['Content-Type'] = content_type
    if key:
        headers['x-translation-agent-token'] = key
    for attempt in range(1, tries + 1):
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=180) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            body = error.read()[:300].decode('utf-8', 'replace')
            if error.code in (401, 403):
                raise Stopped(f'เว็บไม่รับกุญแจนี้ (HTTP {error.code}): {body}') from None
            if (error.code < 500 and error.code != 429) or attempt == tries:
                raise RuntimeError(f'HTTP {error.code} {urllib.parse.urlsplit(url).path}: {body}') from None
        except OSError as error:
            if attempt == tries:
                raise RuntimeError(f'timed out: {urllib.parse.urlsplit(url).path}: {error}') from None
        time.sleep(2 * attempt)


class Site:
    def __init__(self, key):
        self.key = key

    def post(self, path, payload=None, **options):
        data = json.dumps(payload or {}).encode()
        return json.loads(http(SITE + AGENT_API + path, data, 'application/json', self.key, **options))

    def upload(self, job_id, page_number, image, content_type):
        query = urllib.parse.urlencode({'jobId': job_id, 'pageNumber': page_number})
        answer = http(f'{SITE}{AGENT_API}upload?{query}', image, content_type, self.key)
        return json.loads(answer)['uploaded']['url']


class Koharu:
    """The running `colab_ocr`: folders go in on stdin, `@@` lines come back; the rest is its log."""

    def __init__(self, binary):
        self.process = subprocess.Popen(
            [binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8')
        self.answer()

    def answer(self):
        for line in self.process.stdout:
            if line.startswith('@@error'):
                raise RuntimeError(line[len('@@error'):].strip())
            if line.startswith('@@') and not line.startswith('@@page'):
                return
        raise SystemExit(f'koharu หยุดทำงาน (exit {self.process.wait()}) ดูข้อความด้านบน')

    def read_folder(self, folder):
        self.process.stdin.write(folder + '\n')
        self.process.stdin.flush()
        self.answer()

    def close(self):
        self.process.kill()
        self.process.wait()


def cut_rows(image):
    """Where to cut a page of a long strip (manhwa, manhua), top and bottom included. koharu shrinks a
    whole page to one square, so text on a very tall one gets too small to find. Same sizes as the
    importer (webtest workers/strip-reslice.ts): the longest plain gap between 1.2x and 3.5x the width,
    else up to 6x, else the row with the least ink."""
    width, height = image.size
    lowest, highest, farthest = round(width * 1.2), round(width * 3.5), width * 6
    if height <= highest:
        return [0, height]
    ink = np.empty(height, dtype=np.int64)
    for top in range(0, height, 2048):
        rows = np.asarray(image.crop((0, top, width, min(height, top + 2048))), dtype=np.int16)
        ink[top:top + len(rows)] = (np.abs(rows - rows[:, :1]) > 24).any(axis=2).sum(axis=1)
    plain = ink <= width * 0.005

    def gap(start, end, shortest):
        edges = np.flatnonzero(np.diff(np.concatenate(([0], plain[start:end], [0]))))
        length, first = max(((b - a, a) for a, b in zip(edges[::2], edges[1::2])), default=(0, 0))
        return start + first + length // 2 if length >= shortest else None

    cuts = [0]
    while height - cuts[-1] > highest:
        top = cuts[-1]
        near, far = top + lowest, min(height, top + farthest)
        # a gap shorter than this may only be the space between two lines of one text
        shortest = max(8, round(width * 0.03))
        cut = gap(near, top + highest, shortest) or gap(near, far, shortest) or gap(near, far, 1)
        cuts.append(int(cut or near + ink[near:far].argmin()))
    return cuts + [height]


def split_page(stem, data):
    """Writes the page for koharu, a very tall one in parts; returns [(file stem, top)]."""
    image = Image.open(io.BytesIO(data))
    cuts = cut_rows(image.convert('RGB')) if image.height > image.width * 3.5 else [0, image.height]
    if len(cuts) == 2:
        with open(stem, 'wb') as file:
            file.write(data)
        return [(stem, 0)]
    image = image.convert('RGB')
    parts = []
    for number, (top, bottom) in enumerate(zip(cuts, cuts[1:])):
        part = f'{stem}-{number:02d}'
        image.crop((0, top, image.width, bottom)).save(part, 'PNG', compress_level=1)
        parts.append((part, top))
    return parts


def join_page(parts):
    """The page koharu read in parts: (cleaned image, page size and boxes)."""
    images, boxes = [], []
    for stem, top in parts:
        images.append(Image.open(stem + '.clean.png').convert('RGB'))
        with open(stem + '.json', encoding='utf-8') as file:
            read = json.load(file)
        boxes += [{**box, 'y': box['y'] + top} for box in read['boxes']]
    whole = Image.new('RGB', (images[0].width, parts[-1][1] + images[-1].height))
    for image, (_, top) in zip(images, parts):
        whole.paste(image, (0, top))
    return whole, {'width': whole.width, 'height': whole.height, 'boxes': boxes}


def branded(image):
    """The farm's mark and format (packages/koharu/lib/farm/page.ts, brandBlob): (bytes, type)."""
    width, height = image.size
    font = ImageFont.truetype(FONT, max(22, round(width * 0.045)))
    draw = ImageDraw.Draw(image, 'RGBA')
    draw.text((width - round(width * 0.02), round(height * 0.03)), 'manga-th.net',
              font=font, fill=(110, 110, 110, 128), anchor='ra')
    out = io.BytesIO()
    kind = 'JPEG' if height > WEBP_MAX_SIDE else 'WEBP'
    image.save(out, kind, quality=92)
    return out.getvalue(), f'image/{kind.lower()}'


def site_boxes(page):
    """Pixels to fractions of the page, as the farm sends them; the text stays blank."""
    width, height = page['width'], page['height']
    clamp = lambda value: min(1.0, max(0.0, value))
    boxes = []
    for box in page['boxes']:
        r, g, b = box['color']
        boxes.append({
            'x': clamp(box['x'] / width), 'y': clamp(box['y'] / height),
            'w': clamp(box['width'] / width), 'h': clamp(box['height'] / height),
            'rotationDeg': box['angle'], 'text': '', 'sourceText': box['source'],
            'color': f'#{r:02x}{g:02x}{b:02x}',
            'strokeColor': '#000000' if 0.299 * r + 0.587 * g + 0.114 * b > 128 else '#ffffff',
        })
    return boxes


def gpu_use():
    """(percent busy, MB used, MB in all) of the GPU right now, None without one."""
    try:
        line = subprocess.run(
            ['nvidia-smi', '--query-gpu=utilization.gpu,memory.used,memory.total', '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=10).stdout
        return tuple(int(value) for value in line.splitlines()[0].split(','))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def run_chapter(site, koharu, claim):
    job_id = claim['job']['id']
    pages = claim['pages']
    done = 0
    finished = threading.Event()

    def heartbeat():
        while True:
            try:
                site.post('heartbeat', {'jobId': job_id, 'page': done, 'pages': len(pages)}, tries=1)
            except Exception as error:  # a missed one is harmless; a lost chapter shows at the next upload
                print('  heartbeat:', error)
            if finished.wait(HEARTBEAT_SECONDS):
                return

    gpu = []

    def watch_gpu():
        while not finished.wait(2):
            use = gpu_use()
            if not use:
                return
            gpu.append(use)

    def download(page):
        # one folder per page, so koharu can start before the rest has arrived
        own = f"{folder}/{page['pageNumber']:04d}"
        os.mkdir(own)
        return own, split_page(f'{own}/page', http(SITE + page['imageUrl'], key=site.key))

    def send(page, own, parts):
        clean, read = join_page(parts)
        shutil.rmtree(own)
        return {
            'pageNumber': page['pageNumber'],
            'inpaintedImageUrl': site.upload(job_id, page['pageNumber'], *branded(clean)),
            'textBlocks': site_boxes(read),
            'pageWidth': read['width'], 'pageHeight': read['height'],
        }

    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=watch_gpu, daemon=True).start()
    folder = tempfile.mkdtemp()
    transfers = ThreadPoolExecutor(TRANSFERS)
    waited, read_times = 0, []
    try:
        downloads = [transfers.submit(download, page) for page in pages]
        uploads = []
        for page, arriving in zip(pages, downloads):
            start = time.time()
            own, parts = arriving.result()
            arrived = time.time()
            koharu.read_folder(own)
            waited += arrived - start
            read_times.append(time.time() - arrived)
            uploads.append(transfers.submit(send, page, own, parts))
            done += 1
            print(f'\r  หน้า {done}/{len(pages)}', end='', flush=True)
        print()
        start = time.time()
        result = [upload.result() for upload in uploads]
        site.post('complete', {'jobId': job_id, 'ocrOnly': True, 'pages': result})
        print(f'  เวลา: รอดาวน์โหลด {waited:.0f} | หน้าแรก {read_times[0]:.0f} | หน้าต่อไปเฉลี่ย '
              f'{sum(read_times[1:]) / max(1, len(read_times) - 1):.1f} | รอส่งท้าย {time.time() - start:.0f} วินาที')
        if gpu:
            print(f'  GPU: ทำงานเฉลี่ย {sum(use[0] for use in gpu) / len(gpu):.0f}% | หน่วยความจำสูงสุด '
                  f'{max(use[1] for use in gpu) / 1024:.1f} จาก {gpu[0][2] / 1024:.1f} GB')
        return sum(len(page['textBlocks']) for page in result)
    finally:
        finished.set()
        transfers.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(folder, ignore_errors=True)


def give_back(site, job_id, message):
    try:
        site.post('fail', {'jobId': job_id, 'error': message[:1000]})
    except Exception as error:
        print('  แจ้งเว็บไม่สำเร็จ (เว็บจะดึงตอนกลับเองใน 3 นาที):', error)


def main(binary, limit=None):
    site = Site(os.environ['MANGATH_AGENT_KEY'].strip())
    print('กำลังเปิด koharu (ครั้งแรกของวันจะโหลดโมเดลก่อน)')
    koharu = Koharu(binary)
    chapters = failures = 0
    try:
        while limit is None or chapters < limit:
            try:
                claim = site.post('claim?mode=ocr')
            except RuntimeError as error:
                failures += 1
                if failures == 3:
                    raise SystemExit(f'ขอตอนใหม่จากเว็บไม่ได้ — หยุด: {error}') from None
                print('ขอตอนใหม่ไม่ได้ ลองอีกครั้งใน 1 นาที:', error)
                time.sleep(60)
                continue
            if not claim['claimed']:
                if claim['reason'] == 'lost_race':
                    time.sleep(5)
                    continue
                print('คิวถูกพักไว้ในหน้า Setup' if claim['reason'] == 'paused' else 'ไม่มีตอนให้ทำแล้ว', '— หยุด')
                break
            job_id = claim['job']['id']
            started = time.time()
            print(f"งาน {job_id[:8]}: {len(claim['pages'])} หน้า")
            try:
                boxes = run_chapter(site, koharu, claim)
            except KeyboardInterrupt:
                give_back(site, job_id, 'timed out: Colab was stopped by its owner')
                raise
            except SystemExit:
                give_back(site, job_id, 'timed out: koharu stopped on Colab')
                raise
            except RuntimeError as error:
                print('  ล้มเหลว:', error)
                give_back(site, job_id, str(error))
                failures += 1
                if failures == 3:
                    raise SystemExit('ล้มเหลว 3 ตอนติดกัน — หยุดไว้ก่อน กันคิวเสียทั้งแถว')
                continue
            failures = 0
            chapters += 1
            print(f'  ส่งแล้ว {boxes} กล่อง ใน {time.time() - started:.0f} วินาที รอ Audit แปล')
    except KeyboardInterrupt:
        raise SystemExit('\nหยุดตามที่กด') from None
    except Stopped as error:
        raise SystemExit(str(error)) from None
    finally:
        koharu.close()
        print(f'รวม {chapters} ตอน')


if __name__ == '__main__':
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None)
