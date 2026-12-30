"""Koharu Layout 3 for `colab_ocr`: finds the text of a page and its ink; koharu's own detector keeps the balloons.

`colab_ocr` starts it when KOHARU_TEXT_HELPER is set. Each stdin line is a page image. The answer is
`ok <n>`, then a line for each text, `<score> <x0> <y0> <x1> <y1> <mask x> <mask y> <mask width> <mask height>`,
with their masks one after another in `<page image>.masks` (0 or 255 a pixel), or `error <reason>`.

Needs koharu_layout.py and apexH1.safetensors of https://huggingface.co/mayocream/koharu-layout-3-rc beside it.
"""

import os
import sys

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from scipy import ndimage

import koharu_layout
from koharu_layout import EFFECT, TEXT, KoharuLayout

TALL = 2.0  # a page taller than this many widths is read in parts: whole, it shrinks until line ends are missed
SHARED = 0.4  # widths two parts share, so that a text cut by one is whole in the other
BIG = 0.15  # widths the short side of a sound effect takes to be art, even where it also reads as text
PLAIN = 12  # roughness of a ground without art
MEMORY = 4.5e9  # bytes of GPU memory for a page, weights included, so that two copies fit a T4; more only when needed
GROW = 2  # pixels the ink grows by on a page 700 wide: letters fade out past their edge


def read(model, rgb):
    """The lettering of one part: ([box, kind, score], ink of the texts, where an effect covers them)."""
    shape = rgb.shape[:2]
    h, w = model.size_for(*shape)
    page = torch.tensor(rgb).to(model.device).permute(2, 0, 1)[None].float() / 255
    if (h, w) != shape:
        page = F.interpolate(page, (h, w), mode='bilinear', align_corners=False, antialias=True)
    x = (F.pad(page, (0, -w % 32, 0, -h % 32), value=1.0) - model.mean) / model.std
    found = model.find(x)
    keep, texts, boxes, kinds, scores = model.choose(x, found)
    if not len(boxes):
        return [], np.zeros(shape, bool), np.zeros(shape, bool)
    z = model.paint(x, h, w, found, keep, texts)
    if (h, w) != shape:
        z = F.interpolate(z[None], size=shape, mode='bilinear', align_corners=False)[0]
    text, effect = z.cpu().numpy()
    boxes = boxes * (max(shape) / max(h, w))
    pieces = [[box.clip(0, [shape[1], shape[0]] * 2), int(kind), float(score)] for box, kind, score in zip(boxes, kinds, scores)]
    return pieces, text >= 0, (effect >= 0) & (effect > text)


def area(box):
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def shared(a, b):
    """The shared area as a fraction of the smaller box."""
    both = area([max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])])
    return both / max(1.0, min(area(a), area(b)))


def alike(a, b):
    both = area([max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])])
    return both / max(1.0, area(a) + area(b) - both)


def join(parts):
    """The pieces of all parts, each text once; `parts` are ([box, kind, score] on the page, top, bottom)."""
    last = max(bottom for _, _, bottom in parts)
    whole, cut = [], []
    for pieces, top, bottom in parts:
        for piece in pieces:
            box = piece[0]
            edge = (top > 0 and box[1] <= top + 4) or (bottom < last and box[3] >= bottom - 4)
            (cut if edge else whole).append(piece)
    kept = []
    for piece in sorted(whole, key=lambda piece: -piece[2]):
        if not any(kind == piece[1] and alike(box, piece[0]) > 0.6 for box, kind, _ in kept):
            kept.append(piece)
    for box, kind, score in cut:
        if any(other == kind and shared(box, seen) > 0.5 for seen, other, _ in kept):
            continue
        for piece in kept:  # longer than what two parts share: its halves make one
            if piece[1] == kind and shared(box, piece[0]) > 0.1 and alike([box[0], 0, box[2], 1], [piece[0][0], 0, piece[0][2], 1]) > 0.7:
                piece[0] = np.array([*np.minimum(box[:2], piece[0][:2]), *np.maximum(box[2:], piece[0][2:])])
                break
        else:
            kept.append([box, kind, score])
    return kept


def lettering(model, image):
    """The page's pieces, the ink of its texts, and where an effect covers it."""
    rgb = np.asarray(image)
    height, width = rgb.shape[:2]
    tops, part = [0], height
    if height > width * TALL:
        part = round(width * TALL)
        count = int(np.ceil((height - width * SHARED) / (part - width * SHARED)))
        tops = [round(n * (height - part) / (count - 1)) for n in range(count)]
    texts, effects, parts = np.zeros((height, width), bool), np.zeros((height, width), bool), []
    for top in tops:
        pieces, text, effect = read(model, np.ascontiguousarray(rgb[top:top + part]))
        for piece in pieces:
            piece[0] = piece[0] + np.array([0, top, 0, top])
        texts[top:top + part] |= text
        effects[top:top + part] |= effect
        parts.append((pieces, top, top + part))
    return join(parts), texts, effects


def roughness(ground):
    """How far the pixels are from one plain colour."""
    return np.abs(ground - np.median(ground, 0)).max(1).mean() if len(ground) else 0


def around(box, reach, size):
    return (*(np.floor(box[:2]).astype(int) - reach).clip(0), *np.minimum(np.ceil(box[2:]).astype(int) + reach, size))


def spread(ink, by):
    for axis in 0, 1:
        ink = ndimage.maximum_filter1d(ink.view(np.uint8), 2 * by + 1, axis, mode='nearest').view(bool)
    return ink


def strays(rgb, ground, mask, grow):
    """Marks beside the text on its plain ground that the ink left out, such as a comma that ends a line."""
    marks = np.abs(rgb.astype(int) - np.median(ground, 0)).max(2) > 40
    found, _ = ndimage.label(marks, np.ones((3, 3)))
    edges = np.concatenate([found[0], found[-1], found[:, 0], found[:, -1]])
    near = np.setdiff1d(found[spread(mask, 4 * grow) & marks], edges)
    return spread(np.isin(found, near[near > 0]), grow)


def is_logo(rgb, box, ink):
    """A series' title drawn as a picture: large, thick lettering in many tones, over art or in strong colour. Dialogue
    and narration, however large, have one or two tones, a plain ground or no colour. Tuned on 157 pages: 25 titles
    in many tones match, with a few blocks of credits and no dialogue; titles in one or two flat tones do not."""
    wide = max(box[2] - box[0], box[3] - box[1]) / rgb.shape[1]
    if wide < 0.39:
        return False
    x0, y0, x1, y1 = box.astype(int)
    ink, colours = ink[y0:y1, x0:x1], rgb[y0:y1, x0:x1].astype(int)
    inner = ~spread(~ink, 1)
    core = colours[inner]
    ground = colours[spread(ink, 4) & ~ink]
    if len(core) < 30 or not len(ground):
        return False
    stroke = 2 * ink.sum() / max(1, (ink & ~inner).sum()) / rgb.shape[1]
    _, counts = np.unique(core // 32 @ [64, 8, 1], return_counts=True)
    share = counts / counts.sum()
    tones = -(share * np.log2(share)).sum()
    colour = np.median(core.max(1) - core.min(1))
    rough = roughness(ground)
    if wide < 0.5:
        return stroke >= 0.018 and tones >= 3.8 and colour >= 100 and rough >= 45
    return tones >= 3 and (stroke >= 0.013 and rough >= 27 or stroke >= 0.0145 and colour >= 120)


def glow(colours, ink, step):
    """Pixels past the ink that a glow or a coloured outline of the letters takes up on a ground without art: there the
    page nears the ground's colour step by step. The edge of a balloon does not look so."""
    far = ndimage.distance_transform_edt(~ink)
    near = (far > 0) & (far <= 14 * step)
    far, colours = far[near], colours[near]
    rings = [colours[(far > n * step) & (far <= (n + 1) * step)] for n in range(14)]
    if not all(len(ring) for ring in rings):
        return 0
    ground = np.concatenate(rings[12:])
    if roughness(ground) >= 2 * PLAIN:
        return 0
    ground = np.median(ground, 0)
    off = [np.abs(np.median(ring, 0) - ground).max() for ring in rings]
    end = next(n for n, more in enumerate([*off, 0]) if more < 3)
    falls = all(after <= before + 2 for before, after in zip(off[:end], off[1:end]))
    return end * step if off[0] >= 30 and falls else 0


def page(model, image):
    """The texts to translate: [box, score, ink]. Sound effects and title logos stay on the page as they are."""
    pieces, ink, covered = lettering(model, image)
    rgb = np.asarray(image)
    logos = [box for box, kind, score in pieces if kind == TEXT and score >= 0.45 and is_logo(rgb, box, ink & ~covered)]
    grow = max(1, round(GROW * image.width / 700))
    texts = []
    for box, kind, score in pieces:
        if kind != TEXT or any(shared(box, logo) > 0.8 for logo in logos):
            continue
        small = min(box[2] - box[0], box[3] - box[1]) <= BIG * image.width
        # what reads as a text and as sound effects at once is a text, unless it is big
        both = any(kind == EFFECT and shared(box, other) > 0.8 and area(other) <= 1.2 * area(box) for other, kind, _ in pieces)
        if not small and any(kind == EFFECT and alike(box, other) > 0.5 for other, kind, _ in pieces):
            continue
        reach, lit = 8 * grow, 0
        x0, y0, x1, y1 = around(box, 20 * grow, image.size)
        if ink[y0:y1, x0:x1].any():
            lit = glow(rgb[y0:y1, x0:x1].astype(int), ink[y0:y1, x0:x1], grow)
        if lit > 2 * grow:
            reach = 20 * grow
        x0, y0, x1, y1 = around(box, reach, image.size)
        own, over = ink[y0:y1, x0:x1].copy(), covered[y0:y1, x0:x1]
        edge = reach - grow - 2  # letters of the next text are its own
        inside = np.zeros_like(own)
        inside[max(0, edge if y0 else 0):own.shape[0] - edge, max(0, edge if x0 else 0):own.shape[1] - edge] = True
        own &= inside
        if not (small and both):
            own &= ~over
        if not own.any():
            continue
        mask = spread(own, max(grow, lit))
        ground = rgb[y0:y1, x0:x1].astype(int)[spread(mask, 2) & ~mask]
        if roughness(ground) < PLAIN:  # nothing to save between the letters, and faint ends of strokes to lose
            mask = mask | ~spread(~spread(own, 5 * grow), 2 * grow) | strays(rgb[y0:y1, x0:x1], ground, mask, grow)
        if not (small and both):
            mask &= ~over
        texts.append((box, score, (x0, y0), mask))
    return texts


def without_bf16(model):
    """For a T4: fp16 where the page is large and the model small, fp32 where fp16 would overflow."""
    model.float()
    for part in (model.backbone, model.ink, model.detail):
        part.half()
    koharu_layout.HALF = torch.float16

    def whole(part):
        def forward(*args, own=part.forward):
            koharu_layout.HALF = torch.float32
            try:
                with torch.autocast(model.device.type, enabled=False):
                    return own(*args)
            finally:
                koharu_layout.HALF = torch.float16
        part.forward = forward

    whole(model.vit)
    whole(model.close)
    see = model.vit.forward
    works = [work for layer in model.vit.layer for work in (layer.attention, layer.mlp)]
    for work in works:  # the sums between them overflow fp16, their own numbers do not
        work.half()

        def forward(x, *rope, own=work.forward):
            kind = next(work.parameters()).dtype
            return own(x.to(kind), *(tuple(part.to(kind) for part in pair) for pair in rope)).float()
        work.forward = forward

    def vit(page):
        found = see(page)
        if all(level.isfinite().all() for level in found[0]):
            return found
        for work in works:
            work.float()
        try:
            return see(page)
        finally:
            for work in works:
                work.half()
    model.vit.forward = vit
    draw = model.ink.forward

    def ink(page, maps, vit):
        found = draw(page, maps, [level.half() for level in vit])
        if all(part.isfinite().all() for part in found):
            return found
        model.ink.float()
        try:
            return draw(page.float(), [level.float() for level in maps], vit)
        finally:
            model.ink.half()
    model.ink.forward = ink


def within_memory(model, image):
    """`page` in MEMORY bytes of the card: PyTorch otherwise keeps every size of block it once used, for good."""
    if model.device.type != 'cuda':
        with torch.inference_mode():
            return page(model, image)
    card = torch.cuda.get_device_properties(0).total_memory
    for share in (min(1.0, MEMORY / card), 1.0):
        torch.cuda.set_per_process_memory_fraction(share)
        try:
            with torch.inference_mode():
                texts = page(model, image)
            if share == 1.0:  # the other copy needs what this page took
                torch.cuda.empty_cache()
            return texts
        except torch.cuda.OutOfMemoryError:
            if share == 1.0:
                raise
            print('\n  หน้านี้ใช้หน่วยความจำมาก กำลังอ่านซ้ำให้เอง (ไม่ใช่หน้าเสีย)', file=sys.stderr, flush=True)
        torch.cuda.empty_cache()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    model = KoharuLayout.from_pretrained(here, 'apexH1')
    if model.device.type == 'cuda' and not torch.cuda.is_bf16_supported(including_emulation=False):
        without_bf16(model)
    for line in sys.stdin:
        path = line.rstrip('\n')
        try:
            texts = within_memory(model, Image.open(path).convert('RGB'))
            with open(path + '.masks', 'wb') as file:
                for *_, own in texts:
                    file.write((own * np.uint8(255)).tobytes())
        except Exception as error:  # the next page may still do
            print('error', repr(error).replace('\n', ' '), flush=True)
            continue
        print(f'ok {len(texts)}')
        for box, score, (x, y), own in texts:
            print(f'{score:.4f}', *(f'{side:.2f}' for side in box), x, y, own.shape[1], own.shape[0])
        sys.stdout.flush()


if __name__ == '__main__':
    main()
