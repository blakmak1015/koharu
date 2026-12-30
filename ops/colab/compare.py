"""Runs pages of one chapter through two or more `colab_ocr` programs and puts the results side by side.
Sends nothing to the site and takes nothing from its queue.

Usage: python compare.py <chapter link or folder of images> <pages> <out folder> <name>=<command>...
A name ending in `:N` runs on the first N pages only. ocr_worker.py of the program in use must be importable.
"""

import base64
import html
import io
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time

from PIL import Image, ImageDraw

from ocr_worker import SITE, Koharu, gpu_use, http, join_page, split_page

SHOWN = 520  # pixels a page is wide in the report


def load(source, count):
    """The chapter's first pages as they were before any cleaning: [bytes]."""
    if os.path.isdir(source):
        names = sorted(os.listdir(source), key=lambda name: [int(n) if n.isdigit() else n for n in re.split(r'(\d+)', name)])
        names = [name for name in names if name.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))][:count]
        pages = [open(os.path.join(source, name), 'rb').read() for name in names]
    else:
        found = re.search(r'/chapter/([\w-]+)', source)
        if not found:
            raise SystemExit('ลิงก์ต้องเป็นหน้าอ่านของตอน เช่น https://manga-th.net/chapter/...')
        chapter = json.loads(http(f'{SITE}/api/chapters/{found[1]}'))
        pages = [http(page['imageUrl']) for page in chapter['pages'][:count]]
    if not pages:
        raise SystemExit('ไม่พบหน้าในตอนนี้ (ตอนอาจซ่อนหรือล็อกอยู่) ลองตอนอื่นที่เปิดให้อ่านแล้ว')
    return pages


def run(command, pages, folder):
    """Every page through one program: ([(cleaned page, page and boxes)], [seconds], most GPU MB)."""
    use, finished = [], threading.Event()

    def watch():
        while not finished.wait(0.5):
            now = gpu_use()
            if not now:
                return
            use.append(now[1])

    def read(index, name):
        own = os.path.join(folder, name)
        os.mkdir(own)
        parts = split_page(os.path.join(own, 'page'), pages[index])
        started = time.time()
        koharu.read_folder(own)
        return join_page(parts), time.time() - started

    threading.Thread(target=watch, daemon=True).start()
    koharu = Koharu(command)
    try:
        read(0, 'warm')  # loads the models, the first time from the internet
        results, seconds = [], []
        for index in range(len(pages)):
            result, took = read(index, f'{index:04d}')
            results.append(result)
            seconds.append(took)
            print(f'\r  หน้า {index + 1}/{len(pages)}', end='', flush=True)
        print()
        return results, seconds, max(use, default=0)
    finally:
        finished.set()
        koharu.close()


def picture(image, boxes=()):
    image = image.convert('RGB')
    draw = ImageDraw.Draw(image)
    for box in boxes:
        x, y = box['x'], box['y']
        draw.rectangle([x, y, x + box['width'], y + box['height']], outline=(255, 0, 0), width=max(2, image.width // 300))
    if image.width > SHOWN:
        image = image.resize((SHOWN, round(image.height * SHOWN / image.width)))
    out = io.BytesIO()
    image.save(out, 'JPEG', quality=85)
    return f'<img src="data:image/jpeg;base64,{base64.b64encode(out.getvalue()).decode()}">'


def report(pages, runs):
    """The page to look at: sums, then each page's original beside what each program made of it."""
    rows = ''.join(
        f'<tr><td>{html.escape(name)}<td>{len(seconds)}<td>{sum(len(read["boxes"]) for _, read in results)}'
        f'<td>{sum(len(box["source"]) for _, read in results for box in read["boxes"])}'
        f'<td>{sum(seconds) / len(seconds):.2f}<td>{memory / 1024:.1f}'
        for name, (results, seconds, memory) in runs.items())
    body = ''
    for index, data in enumerate(pages):
        body += f'<h2>หน้า {index + 1}</h2><div><section><b>ต้นฉบับ</b>{picture(Image.open(io.BytesIO(data)))}</section>'
        for name, (results, seconds, _) in runs.items():
            if index < len(results):
                clean, read = results[index]
                texts = ''.join(f'<li>{html.escape(box["source"])}' for box in read['boxes'])
                body += (f'<section><b>{html.escape(name)} · {seconds[index]:.1f} วินาที</b>'
                         f'{picture(clean, read["boxes"])}<ol>{texts}</ol></section>')
        body += '</div>'
    return ('<!doctype html><meta charset="utf-8"><title>เทียบ koharu</title><style>body{font-family:sans-serif;margin:16px}'
            'div{display:flex;gap:12px;align-items:flex-start}section{flex:1;min-width:0}img{width:100%;display:block}'
            'td,th{border:1px solid #aaa;padding:4px 10px}table{border-collapse:collapse}</style>'
            '<h1>เทียบ koharu ตัวเดิมกับตัวใหม่</h1><table><tr><th>โปรแกรม<th>หน้า<th>กล่อง<th>ตัวอักษรที่อ่านได้'
            f'<th>วินาทีต่อหน้า<th>GPU สูงสุด (GB)</tr>{rows}</table>{body}')


def main(source, count, out, *programs):
    pages = load(source, int(count))
    os.makedirs(out, exist_ok=True)
    runs = {}
    for program in programs:
        name, command = program.split('=', 1)
        name, _, most = name.partition(':')
        print(f'{name}:')
        folder = tempfile.mkdtemp()
        try:
            runs[name] = run(shlex.split(command), pages[:int(most)] if most else pages, folder)
        except (RuntimeError, SystemExit) as error:  # the others' results are still worth seeing
            print('  ล้มเหลว:', error)
            continue
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        results, seconds, memory = runs[name]
        print(f'  {sum(len(read["boxes"]) for _, read in results)} กล่อง | {sum(seconds) / len(seconds):.2f} วินาทีต่อหน้า '
              f'| GPU สูงสุด {memory / 1024:.1f} GB')
        with open(os.path.join(out, 'compare.html'), 'w', encoding='utf-8') as file:
            file.write(report(pages, runs))
    if len(runs) < len(programs):
        raise SystemExit('มีโปรแกรมที่ทำไม่สำเร็จ: copy ข้อความด้านบนส่งมา')


if __name__ == '__main__':
    main(*sys.argv[1:])
