"""Colab worker: takes back-catalogue chapters from the site's queue, finds, reads and erases
the text with koharu (`colab_ocr`), and sends the pages back WITHOUT a translation. The site
keeps the chapter hidden until its Audit writes the Thai.

Usage: MANGATH_AGENT_KEY=mdk_... python ocr_worker.py <colab_ocr binary> [chapters]
Ctrl+C (Colab's stop button) hands the current chapter back to the queue.
"""

import collections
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
TRIES = 6
WAIT = 180  # seconds without an answer before a request is sent again
PAGE_WAIT = 20  # the same for one page image, which normally takes a second or two
READERS = {'zh': ['paddle']}  # the usual text reader misreads Chinese
TRANSFERS = 6  # pages downloaded at once, and as many uploaded, while koharu works on others
SPACING = 0.12  # seconds between requests: the site refuses a key after 600 a minute
# the site answers 400 to these too, though the same request works a moment later
PASSING = re.compile(r'D1_ERROR|connection|timed? ?out|overloaded|internal error', re.I)
CORES = os.cpu_count() or 1
# koharu copies side by side: each uses most of one CPU core and waits in between
MOST_LANES = int(os.environ.get('KOHARU_COPIES') or min(6, CORES + 1))
WEBP_MAX_SIDE = 16383
FONT = os.environ.get('WATERMARK_FONT', '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf')


class Stopped(Exception):
    """The site refused the key: no other chapter would work either."""


pace = threading.Lock()
next_request = 0.0


def wait_turn():
    global next_request
    with pace:
        turn = max(time.monotonic(), next_request)
        next_request = turn + SPACING
    time.sleep(max(0.0, turn - time.monotonic()))


def http(url, data=None, content_type=None, key=None, tries=TRIES, timeout=WAIT):
    headers = {'User-Agent': 'koharu-colab'}
    if content_type:
        headers['Content-Type'] = content_type
    if key:
        headers['x-translation-agent-token'] = key
    for attempt in range(1, tries + 1):
        wait_turn()
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            body = error.read()[:300].decode('utf-8', 'replace')
            if error.code in (401, 403):
                raise Stopped(f'เว็บไม่รับกุญแจนี้ (HTTP {error.code}): {body}') from None
            passing = error.code >= 500 or error.code == 429 or bool(PASSING.search(body))
            if not passing or attempt == tries:
                # "timed out" makes the site put the chapter back in the queue instead of failing it
                reason = 'timed out: ' if passing else ''
                raise RuntimeError(f'{reason}HTTP {error.code} {urllib.parse.urlsplit(url).path}: {body}') from None
        except OSError as error:
            if attempt == tries:
                raise RuntimeError(f'timed out: {urllib.parse.urlsplit(url).path}: {error}') from None
        time.sleep(min(30, 2 ** attempt))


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

    def __init__(self, command):
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8')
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


def free_memory():
    """MB of the machine's own memory (not the GPU's) that a new process could take."""
    with open('/proc/meminfo') as file:
        return next(int(line.split()[1]) for line in file if line.startswith('MemAvailable')) // 1024


def peak_memory(pid):
    """MB, with the programs it started (Layout 3 is one)."""
    with open(f'/proc/{pid}/status') as file:
        own = next((int(line.split()[1]) for line in file if line.startswith('VmHWM')), 0) // 1024
    with open(f'/proc/{pid}/task/{pid}/children') as file:
        children = file.read().split()
    return own + sum(peak_memory(child) for child in children)


class Lanes:
    """The koharu copies on this GPU. Each reads a page of its own with its own models, so a page comes
    out the same however many run. Starts with one, adds one while the GPU and the machine have room for
    it, and goes back when the pages come out clearly slower than before or when one runs out of memory
    (tried again after some pages, twice as many each time). Pages differ a lot in work, so the speed with
    each number of copies is added up over chapters and compared only after many pages."""

    def __init__(self, command):
        self.command = command
        self.lock = threading.Lock()
        self.running = [Koharu(command)]
        self.read = {self.running[0]: 0}  # pages by each copy
        self.most = MOST_LANES
        self.rest = 0  # pages still to read before another copy may be tried
        self.next_rest = 100
        self.told = False
        self.opening = False
        self.timed = {}  # number of copies: [pages, seconds] read with that many
        self.judged = True
        self.dropped = []
        self.restart_clock()

    def restart_clock(self):
        self.clock = None

    def page_done(self, koharu, left):
        """Counts a page, with `left` still to start; True when one more copy should be opened."""
        with self.lock:
            if koharu not in self.read:
                return False
            self.read[koharu] += 1
            self.rest = max(0, self.rest - 1)
            # the first page of a copy also loads its models: the clock starts once all are past it
            if self.opening or not all(self.read.values()):
                return False
            copies, now, last = len(self.running), time.time(), self.clock
            self.clock = now
            if last is None or left < copies:  # near the end of a chapter some copies have nothing to do
                return False
            timed = self.timed.setdefault(copies, [0, 0.0])
            timed[0] += 1
            timed[1] += now - last
            if not self.judged and timed[0] >= 100:
                self.judged = True
                pages, seconds = self.timed[copies - 1]
                if timed[0] / timed[1] < pages / seconds * 0.85:
                    del self.timed[copies]
                    self.step_back(self.running[-1], f'{copies} หน้าพร้อมกันช้ากว่าเดิม')
                    return False
            # two at once always paid off; from there on the speed so far must be known first
            if timed[0] < (4 if copies == 1 else 40):
                return False
            # a new copy first loads its models, which a few last pages would not pay back
            if len(self.running) >= self.most or self.rest or left < 8:
                return False
            use = gpu_use()
            if not use:
                return False
            _, used, total = use
            needed = used / len(self.running) * (1.05 if os.environ.get('KOHARU_COPIES') else 1.2)  # Layout 3 keeps to a limit
            own = max(peak_memory(copy.process.pid) for copy in self.running) * 1.2
            self.opening = total - used > needed and free_memory() > own
            if self.opening:
                print(f'\n  หน่วยความจำว่างพอ — ลองทำพร้อมกัน {len(self.running) + 1} หน้า')
            elif not self.told:
                self.told = True
                print(f'\n  ยังไม่เพิ่มเป็น {len(self.running) + 1} หน้า: GPU ว่าง {(total - used) / 1024:.1f} ต้องใช้ '
                      f'{needed / 1024:.1f} GB | แรมเครื่องว่าง {free_memory() / 1024:.1f} ต้องใช้ {own / 1024:.1f} GB')
            return self.opening

    def open(self):
        """One more copy, None when it does not start."""
        try:
            koharu = Koharu(self.command)
        except SystemExit:
            koharu = None
        with self.lock:
            self.opening = False
            self.restart_clock()
            if koharu:
                self.running.append(koharu)
                self.read[koharu] = 0
                self.judged = len(self.running) < 3
            else:
                self.most = len(self.running)
            return koharu

    def step_back(self, koharu, reason):
        """Drops a copy for a while (call with the lock held); False when it is the only one."""
        if koharu not in self.running or len(self.running) == 1:
            return False
        self.running.remove(koharu)
        self.dropped.append(koharu)
        del self.read[koharu]
        self.judged = True
        self.restart_clock()
        self.rest, self.next_rest = self.next_rest, self.next_rest * 2
        print(f'\n  {reason} — เหลือทำพร้อมกัน {len(self.running)} หน้า')
        return True

    def failed(self, koharu, error):
        """True when the page may be tried again on the copies that are left."""
        if isinstance(error, RuntimeError) and 'memory' not in str(error).lower():
            return False
        with self.lock:
            return self.step_back(koharu, 'หน่วยความจำไม่พอ')

    def close(self):
        for koharu in self.running + self.dropped:
            koharu.close()


def run_chapter(site, lanes, claim):
    job_id = claim['job']['id']
    pages = claim['pages']
    done = 0
    finished = threading.Event()
    handing_in = False

    def heartbeat():
        while True:
            try:
                site.post('heartbeat', {'jobId': job_id, 'page': done, 'pages': len(pages)}, tries=1, timeout=20)
            except Exception as error:  # a missed one is harmless; a lost chapter shows at the next upload
                if not handing_in:  # the site closes the job before its answer to `complete` arrives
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
        data = http(SITE + page['imageUrl'], key=site.key, timeout=PAGE_WAIT)
        return own, split_page(f'{own}/page', data)

    def send(page, own, parts):
        clean, read = join_page(parts)
        shutil.rmtree(own)
        return {
            'pageNumber': page['pageNumber'],
            'inpaintedImageUrl': site.upload(job_id, page['pageNumber'], *branded(clean)),
            'textBlocks': site_boxes(read),
            'pageWidth': read['width'], 'pageHeight': read['height'],
        }

    def work(koharu):
        nonlocal done, left, idle
        try:
            koharu = koharu or lanes.open()
            while koharu in lanes.running and not errors:
                asked = time.time()
                with arrival:  # whichever page is here: a slow one must not hold up the others
                    while not ready and left and not errors:
                        arrival.wait(1)
                    if not ready:
                        return
                    index = ready.popleft()
                    left -= 1
                    idle += time.time() - asked
                own, parts = downloads[index].result()
                try:
                    koharu.read_folder(own)
                except (RuntimeError, SystemExit) as error:
                    if not lanes.failed(koharu, error):
                        raise
                    for name in os.listdir(own):  # what it had written of this page
                        if f'{own}/{name}' not in [stem for stem, _ in parts]:
                            os.remove(f'{own}/{name}')
                    with arrival:
                        ready.appendleft(index)
                        left += 1
                        arrival.notify()
                    break
                uploads[index] = uploading.submit(send, pages[index], own, parts)
                with counting:
                    done += 1
                    print(f'\r  หน้า {done}/{len(pages)}', end='', flush=True)
                if lanes.page_done(koharu, left):
                    start_work(None)
            if koharu and koharu not in lanes.running:
                koharu.close()  # frees its memory for the others
        except (Exception, SystemExit) as error:
            errors.append(error)

    def start_work(koharu):
        thread = threading.Thread(target=work, args=[koharu], daemon=True)
        threads.append(thread)
        thread.start()

    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=watch_gpu, daemon=True).start()
    folder = tempfile.mkdtemp()
    downloading, uploading = ThreadPoolExecutor(TRANSFERS), ThreadPoolExecutor(TRANSFERS)
    ready, left = collections.deque(), len(pages)  # pages that arrived, pages koharu has still to start
    idle = 0.0  # seconds koharu copies spent without a page, all added up
    arrival = threading.Condition()

    def arrived(index):
        with arrival:
            ready.append(index)
            arrival.notify()

    errors, threads, uploads = [], [], {}
    counting = threading.Lock()
    try:
        started = time.time()
        downloads = [downloading.submit(download, page) for page in pages]
        for index, download_ in enumerate(downloads):
            download_.add_done_callback(lambda _, index=index: arrived(index))
        lanes.restart_clock()
        while left and not errors:  # again when a dropped copy gave its page back after the others were through
            for koharu in list(lanes.running):
                start_work(koharu)
            while threads:
                threads.pop().join()
        if errors:
            raise errors[0]
        print()
        read = time.time()
        result = [uploads[index].result() for index in range(len(pages))]
        handing_in = True
        site.post('complete', {'jobId': job_id, 'ocrOnly': True, 'pages': result})
        print(f'  เวลา: {(read - started) / len(pages):.1f} วินาทีต่อหน้า | ทำพร้อมกัน {len(lanes.running)} หน้า '
              f'| รอดาวน์โหลด {idle / len(lanes.running):.0f} วินาที | รอส่งท้าย {time.time() - read:.0f} วินาที')
        if gpu:
            print(f'  GPU: ทำงานเฉลี่ย {sum(use[0] for use in gpu) / len(gpu):.0f}% | หน่วยความจำสูงสุด '
                  f'{max(use[1] for use in gpu) / 1024:.1f} จาก {gpu[0][2] / 1024:.1f} GB')
        return sum(len(page['textBlocks']) for page in result)
    finally:
        finished.set()
        downloading.shutdown(wait=False, cancel_futures=True)
        uploading.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(folder, ignore_errors=True)


def give_back(site, job_id, message):
    try:
        site.post('fail', {'jobId': job_id, 'error': message[:1000]})
    except Exception as error:
        print('  แจ้งเว็บไม่สำเร็จ (เว็บจะดึงตอนกลับเองใน 3 นาที):', error)


def main(binary, limit=None):
    site = Site(os.environ['MANGATH_AGENT_KEY'].strip())
    print('กำลังเปิด koharu (ครั้งแรกของวันจะโหลดโมเดลก่อน)')
    opening = time.time()
    lanes = Lanes([binary])
    working = time.time()
    chapters = failures = pages = 0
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
                command = [binary, *READERS.get(claim['job']['sourceLanguage'], [])]
                if command != lanes.command:  # cheap: a copy loads its models with its first page
                    lanes.close()
                    lanes = Lanes(command)
                boxes = run_chapter(site, lanes, claim)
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
            pages += len(claim['pages'])
            print(f'  ส่งแล้ว {boxes} กล่อง ใน {time.time() - started:.0f} วินาที รอ Audit แปล')
    except KeyboardInterrupt:
        print('\nหยุดตามที่กด')
        # the notebook leaves the machine on after this code: the owner is at the keyboard
        raise SystemExit(130) from None
    except Stopped as error:
        raise SystemExit(str(error)) from None
    finally:
        lanes.close()
        print(f'รวม {chapters} ตอน')
        if pages:
            print(f'ความเร็วรวม: {pages} หน้า = {pages * 3600 / (time.time() - working):.0f} หน้าต่อชั่วโมง '
                  f'(ไม่นับตอนเปิดโปรแกรม {(working - opening) / 60:.0f} นาที)')
            print(f'เครื่อง: ซีพียู {CORES} คอร์')


if __name__ == '__main__':
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None)
