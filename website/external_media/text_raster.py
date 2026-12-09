"""Pillow lays out the same text PNGs served to preview and composited by Render."""

import io
import json
import math
from functools import lru_cache

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageFont

from .text_composition import GROUP, sample_pose
from .text_library import font_bytes
from .transitions import TransitionFilters, effective_edges


def raster_key(item):
    position = item.get('position') or {}
    return json.dumps([item.get('content', {}), item.get('style', {}),
                       position.get('box_width', 720), position.get('box_height')], sort_keys=True)


@lru_cache(maxsize=64)
def text_png(key, design_unit):
    content, style, width, height = json.loads(key)
    unit = design_unit / 1080
    text = str(content.get('text', next(iter(content.values()), '')))
    case = style.get('text_case')
    if case == 'lower':
        text = text.lower()
    elif case == 'upper':
        text = text.upper()
    width = max(1, round(width * unit))
    size = max(1, round(style.get('font_size', 64) * unit))
    font = ImageFont.truetype(io.BytesIO(font_bytes(style.get('font_face', 'montserrat-700'))), size)
    pad = max(0, min(width // 2, round(style.get('padding', 16) * unit)))
    spacing = style.get('letter_spacing', 0) * unit
    ascent, descent = font.getmetrics()
    step = max(1, round(size * style.get('line_height', 1.25)))
    alignment = style.get('alignment', 'center')

    def length(line):
        return font.getlength(line) + spacing * max(0, len(line) - 1)

    lines = []
    for paragraph in text.split('\n'):
        line = ''
        if not style.get('wrap', True):
            lines.append(paragraph)
            continue
        for word in paragraph.split(' '):
            candidate = f'{line} {word}' if line else word
            if line and length(candidate) > width - 2 * pad:
                lines.append(line)
                line = word
            else:
                line = candidate
            if length(line) > width - 2 * pad and len(line) > 1:
                token = ''
                for character in line:
                    if token and length(token + character) > width - 2 * pad:
                        lines.append(token)
                        token = ''
                    token += character
                line = token
        lines.append(line)
    block = ascent + descent + (len(lines) - 1) * step
    height = max(1, round(height * unit) if height else min(round(4096 * unit), block + 2 * pad))
    free = height - block - pad * 2
    vertical = style.get('vertical_alignment', 'middle')
    y = pad + ascent + round(free * {'top': 0, 'middle': .5, 'bottom': 1}[vertical])
    image = Image.new('RGBA', (width, height))
    glyph = Image.new('L', image.size)
    outline = Image.new('L', image.size)
    draw = ImageDraw.Draw(glyph)
    draw_outline = ImageDraw.Draw(outline)
    stroke = round(style.get('stroke_width', 2) * unit) if style.get('stroke_enabled') else 0

    for line in lines:
        if y - ascent >= height:
            break
        line_width = length(line)
        x = {'left': pad, 'center': (width - line_width) / 2, 'right': width - pad - line_width}[alignment]
        if spacing:
            parts = [(x + font.getlength(line[:index + 1]) - font.getlength(character) + spacing * index, character)
                     for index, character in enumerate(line)]
        else:
            parts = [(x, line)]
        for at, value in parts:
            draw.text((at, y), value, font=font, fill=255, anchor='ls')
            if stroke:
                draw_outline.text((at, y), value, font=font, fill=255, anchor='ls', stroke_width=stroke)
        line_thickness = max(1, round(size / 17))
        if style.get('underline'):
            draw.line((x, y + descent * .4, x + line_width, y + descent * .4), fill=255, width=line_thickness)
        if style.get('strike'):
            draw.line((x, y - ascent * .33, x + line_width, y - ascent * .33), fill=255, width=line_thickness)
        y += step

    def composite(mask, color, opacity):
        layer = Image.new('RGBA', image.size, ImageColor.getrgb(color))
        layer.putalpha(mask if opacity == 1 else mask.point(lambda value: round(value * opacity)))
        image.alpha_composite(layer)

    if style.get('background_enabled'):
        ImageDraw.Draw(image).rounded_rectangle(
            (0, 0, width - 1, height - 1), radius=round(style.get('border_radius', 0) * unit),
            fill=(*ImageColor.getrgb(style.get('background', '#000000')), round(255 * style.get('background_opacity', .72))),
        )
    if style.get('shadow_enabled'):
        angle = math.radians(style.get('shadow_angle', 45))
        distance = style.get('shadow_distance', 6) * unit
        offset = Image.new('L', image.size)
        offset.paste(outline if stroke else glyph, (round(math.cos(angle) * distance), round(math.sin(angle) * distance)))
        composite(offset.filter(ImageFilter.GaussianBlur(style.get('shadow_blur', 4) * unit)),
                  style.get('shadow_color', '#000000'), style.get('shadow_opacity', .8))
    if stroke:
        composite(outline, style.get('stroke_color', '#000000'), style.get('stroke_opacity', 1))
    composite(glyph, style.get('color', '#FFFFFF'), style.get('fill_opacity', 1))
    buffer = io.BytesIO()
    image.save(buffer, 'PNG', compress_level=2)
    return buffer.getvalue()


def transition_sample(item, elapsed, length):
    opacity, scale, blur, slide, wipe = 1, 1, 0, None, None
    for side, edge, seconds in effective_edges(item, length):
        progress = TransitionFilters._sample_progress(
            (elapsed if side == 'in' else length - elapsed) / (seconds * 1000), edge['easing'],
        )
        if progress >= 1:
            continue
        for effect in edge['effects']:
            kind = effect['type']
            if kind == 'blur_fade':
                opacity *= progress
                blur = effect['blur'] * (1 - progress)
            elif kind == 'zoom':
                scale *= 1 + (effect['scale'] - 1) * (1 - progress)
            elif kind == 'slide':
                slide = effect, 1 - progress
            elif kind == 'wipe':
                wipe = effect, progress
    return opacity, scale, blur, slide, wipe


class Similarity:
    """Translate, rotate and uniformly scale coordinates without skew."""

    def __init__(self, a=1, b=0, x=0, y=0):
        self.a, self.b, self.x, self.y = a, b, x, y

    def point(self, x, y):
        return self.a * x - self.b * y + self.x, self.b * x + self.a * y + self.y

    def compose(self, local):
        return Similarity(self.a * local.a - self.b * local.b,
                          self.b * local.a + self.a * local.b, *self.point(local.x, local.y))

    def inverse(self, x, y):
        a, b = self.a, self.b
        divisor = a * a + b * b
        x, y = x - self.x, y - self.y
        return (a * x + b * y) / divisor, (-b * x + a * y) / divisor

    def affine(self, left, top):
        x, y = self.inverse(left, top)
        divisor = self.a ** 2 + self.b ** 2
        return (self.a / divisor, self.b / divisor, x, -self.b / divisor, self.a / divisor, y)


class GraphicFrames:
    """Compose independent text sprites; each group blends before global opacity."""

    def __init__(self, overlays, width, height, sequence):
        self.width, self.height = width, height
        self.design_unit = min(sequence['width'], sequence['height'])
        self.unit = min(width, height) / 1080
        self.children = {}
        for item in overlays:
            self.children.setdefault(item.get('parent_id'), []).append(item)
        self.sprites = {}

    def animated(self, item):
        return bool(item.get('keyframes') or item.get('transitions') or any(
            child['start_ms'] != item['start_ms'] or child['end_ms'] != item['end_ms']
            or child.get('animation', {}).get('delay') or self.animated(child)
            for child in self.children.get(item['id'], []) if not child.get('hidden')
        ))

    def frame(self, item, time_ms):
        frame = Image.new('RGBA', (self.width, self.height))
        layer = self.layer(item, time_ms)
        if layer:
            image, x, y = layer
            frame.alpha_composite(image, (x, y))
        return frame

    def sprite(self, item):
        if item['id'] not in self.sprites:
            sprite = Image.open(io.BytesIO(text_png(raster_key(item), self.design_unit))).convert('RGBA')
            ratio = self.unit * 1080 / self.design_unit
            if ratio != 1:
                sprite = sprite.resize(tuple(max(1, round(edge * ratio)) for edge in sprite.size), Image.Resampling.LANCZOS)
            if len(self.sprites) >= 32:
                self.sprites.pop(next(iter(self.sprites)))
            self.sprites[item['id']] = sprite
        return self.sprites[item['id']]

    def layer(self, item, time_ms, parent=None, viewport=None):
        start = item['start_ms'] + 1000 * (item.get('animation', {}).get('delay') or 0)
        end = item['end_ms']
        if item.get('hidden') or not start <= time_ms < end:
            return None
        pose = sample_pose(item, time_ms - item['start_ms'])
        center_x, center_y = pose['x'] * self.width, pose['y'] * self.height
        opacity, scale, blur, slide, wipe = transition_sample(item, time_ms - start, end - start)
        scale *= pose['scale']
        opacity *= pose['opacity']
        if opacity <= 0:
            return None
        parent = parent or Similarity()
        viewport = viewport or (0, 0, self.width, self.height)
        group = item['type'] == GROUP
        sprite = None if group else self.sprite(item)
        width, height = (pose['box_width'] * self.unit, pose['box_height'] * self.unit) if group else sprite.size
        angle = math.radians(pose['rotation'])
        a, b = math.cos(angle) * scale, math.sin(angle) * scale
        if slide:
            effect, amount = slide
            direction = effect['direction']
            horizontal = direction in ('left', 'right')
            negative = direction in ('left', 'top')
            frame, center = (self.width, center_x) if horizontal else (self.height, center_y)
            extent = width * abs(a) + height * abs(b) if horizontal else height * abs(a) + width * abs(b)
            distance = max(0, (center if negative else frame - center) + extent / 2)
            if effect['mode'] == 'smooth':
                distance = frame * effect['distance'] / 100
            move = distance * amount * (-1 if negative else 1)
            if horizontal:
                center_x += move
            else:
                center_y += move
        transform = parent.compose(Similarity(a, b, center_x, center_y))
        blur = min(max(self.width, self.height) / 8, blur * self.width / 1920 * math.hypot(transform.a, transform.b))
        pad = math.ceil(3 * blur)
        left, top, right, bottom = viewport
        expanded = (left - pad, top - pad, right + pad, bottom + pad)
        if group:
            local_origin = Similarity(x=-item['origin']['x'] * self.width, y=-item['origin']['y'] * self.height)
            child_transform = transform.compose(local_origin)
            layers = [layer for child in self.children.get(item['id'], [])
                      if (layer := self.layer(child, time_ms, child_transform, expanded))]
            if not layers:
                return None
            layer_left = min(x for _, x, _ in layers)
            layer_top = min(y for _, _, y in layers)
            layer_right = max(x + layer.width for layer, x, _ in layers)
            layer_bottom = max(y + layer.height for layer, _, y in layers)
            image = Image.new('RGBA', (layer_right - layer_left, layer_bottom - layer_top))
            for layer, x, y in layers:
                image.alpha_composite(layer, (x - layer_left, y - layer_top))
        else:
            sprite_transform = transform.compose(Similarity(x=-width / 2, y=-height / 2))
            xs, ys = zip(*(sprite_transform.point(x, y) for x, y in ((0, 0), (0, height), (width, 0), (width, height))))
            layer_left = max(expanded[0], math.floor(min(xs)))
            layer_top = max(expanded[1], math.floor(min(ys)))
            layer_right = min(expanded[2], math.ceil(max(xs)))
            layer_bottom = min(expanded[3], math.ceil(max(ys)))
            if layer_right <= layer_left or layer_bottom <= layer_top:
                return None
            image = sprite.transform((layer_right - layer_left, layer_bottom - layer_top), Image.Transform.AFFINE,
                                     sprite_transform.affine(layer_left, layer_top), Image.Resampling.BICUBIC)
        if blur:
            # Crop to the necessary Gaussian support around the active viewport.
            new_left, new_top = max(expanded[0], layer_left - pad), max(expanded[1], layer_top - pad)
            new_right, new_bottom = min(expanded[2], layer_right + pad), min(expanded[3], layer_bottom + pad)
            padded = Image.new('RGBA', (new_right - new_left, new_bottom - new_top))
            padded.paste(image, (layer_left - new_left, layer_top - new_top))
            image = padded.convert('RGBa').filter(ImageFilter.GaussianBlur(blur)).convert('RGBA')
            layer_left, layer_top, layer_right, layer_bottom = new_left, new_top, new_right, new_bottom
        clipped = max(left, layer_left), max(top, layer_top), min(right, layer_right), min(bottom, layer_bottom)
        if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
            return None
        if clipped != (layer_left, layer_top, layer_right, layer_bottom):
            image = image.crop((clipped[0] - layer_left, clipped[1] - layer_top,
                                clipped[2] - layer_left, clipped[3] - layer_top))
            layer_left, layer_top = clipped[:2]
        if wipe:
            effect, progress = wipe
            softness = effect.get('softness', 0) / 100
            horizontal = effect['direction'] in ('left', 'right')
            reverse = effect['direction'] in ('right', 'bottom')
            edge = 1024
            values = [(index + .5) / edge for index in range(edge)]
            if reverse:
                values.reverse()
            ramp = Image.new('L', (edge, 1) if horizontal else (1, edge))
            ramp.putdata([
                round(255 * max(0, min(1, (progress * (1 + softness) - value) / softness)))
                if softness else (255 if value <= progress else 0)
                for value in values
            ])
            mask_width, mask_height = (edge, 8) if horizontal else (8, edge)
            ramp = ramp.resize((mask_width, mask_height))
            inverse = transform.affine(layer_left, layer_top)
            sx, sy = mask_width / width, mask_height / height
            mask = ramp.transform(image.size, Image.Transform.AFFINE,
                                  (inverse[0] * sx, inverse[1] * sx, inverse[2] * sx + mask_width / 2,
                                   inverse[3] * sy, inverse[4] * sy, inverse[5] * sy + mask_height / 2),
                                  Image.Resampling.BILINEAR)
            image.putalpha(ImageChops.multiply(image.getchannel('A'), mask))
        if opacity != 1:
            image.putalpha(image.getchannel('A').point(lambda value: round(value * opacity)))
        return image, layer_left, layer_top
