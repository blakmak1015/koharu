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

from PIL import Image, ImageDraw, ImageFont

SITE = os.environ.get('MANGATH_SITE', 'https://manga-th.net')
AGENT_API = '/api/admin/translation/agent/'
HEARTBEAT_SECONDS = 30  # the site takes the chapter back after 3 minutes of silence
TRIES = 3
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
            if error.code < 500 or attempt == tries:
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

    def upload(self, job_id, page_number, webp):
        query = urllib.parse.urlencode({'jobId': job_id, 'pageNumber': page_number})
        answer = http(f'{SITE}{AGENT_API}upload?{query}', webp, 'image/webp', self.key)
        return json.loads(answer)['uploaded']['url']


class Koharu:
    """The running `colab_ocr`: folders go in on stdin, `@@` lines come back; the rest is its log."""

    def __init__(self, binary):
        self.process = subprocess.Popen(
            [binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8')
        self.answer()

    def answer(self, on_page=lambda: None):
        for line in self.process.stdout:
            if line.startswith('@@page'):
                on_page()
            elif line.startswith('@@error'):
                raise RuntimeError(line[len('@@error'):].strip())
            elif line.startswith('@@'):
                return
        raise SystemExit(f'koharu หยุดทำงาน (exit {self.process.wait()}) ดูข้อความด้านบน')

    def read_folder(self, folder, on_page):
        self.process.stdin.write(folder + '\n')
        self.process.stdin.flush()
        self.answer(on_page)

    def close(self):
        self.process.kill()
        self.process.wait()


def branded_webp(path):
    """The farm's mark and format (packages/koharu/lib/farm/page.ts, brandBlob)."""
    image = Image.open(path).convert('RGB')
    width, height = image.size
    font = ImageFont.truetype(FONT, max(22, round(width * 0.045)))
    draw = ImageDraw.Draw(image, 'RGBA')
    draw.text((width - round(width * 0.02), round(height * 0.03)), 'manga-th.net',
              font=font, fill=(110, 110, 110, 128), anchor='ra')
    out = io.BytesIO()
    image.save(out, 'WEBP', quality=92)
    return out.getvalue()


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

    def page_done():
        nonlocal done
        done += 1
        print(f'\r  หน้า {done}/{len(pages)}', end='', flush=True)

    threading.Thread(target=heartbeat, daemon=True).start()
    folder = tempfile.mkdtemp()
    try:
        for page in pages:
            with open(f"{folder}/{page['pageNumber']:04d}", 'wb') as file:
                file.write(http(SITE + page['imageUrl'], key=site.key))
        koharu.read_folder(folder, page_done)
        print()
        result = []
        for page in pages:
            stem = f"{folder}/{page['pageNumber']:04d}"
            with open(stem + '.json', encoding='utf-8') as file:
                read = json.load(file)
            result.append({
                'pageNumber': page['pageNumber'],
                'inpaintedImageUrl': site.upload(job_id, page['pageNumber'], branded_webp(stem + '.clean.png')),
                'textBlocks': site_boxes(read),
                'pageWidth': read['width'], 'pageHeight': read['height'],
            })
        site.post('complete', {'jobId': job_id, 'ocrOnly': True, 'pages': result})
        return sum(len(page['textBlocks']) for page in result)
    finally:
        finished.set()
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
