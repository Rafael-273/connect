"""Renderer-neutral blend settings and alpha-aware FFmpeg composition."""
import math


BLEND_MODES = {
    'normal': 'Normal', 'screen': 'Tela (Screen)', 'multiply': 'Multiplicação',
    'overlay': 'Sobrepor', 'soft-light': 'Luz suave', 'hard-light': 'Luz forte',
    'plus-lighter': 'Adicionar', 'lighten': 'Clarear', 'darken': 'Escurecer',
    'difference': 'Diferença', 'color-dodge': 'Superexposição de cor', 'color-burn': 'Subexposição de cor',
}

# FFmpeg receives backdrop x and source y, in full-range RGB.
FILTER_MODES = {
    'screen': 'screen', 'multiply': 'multiply', 'overlay': 'overlay', 'hard-light': 'hardlight',
    'plus-lighter': 'addition', 'lighten': 'lighten', 'darken': 'darken', 'difference': 'difference',
}
FILTER_EXPRESSIONS = {
    'soft-light': ('if(lte(y,127.5),x-(255-2*y)*x*(255-x)/65025,'
                   'x+(2*y/255-1)*(if(lte(x,63.75),((16*x/255-12)*x/255+4)*x,sqrt(x*255))-x))'),
    'color-dodge': 'if(eq(x,0),0,if(eq(y,255),255,min(255,x*255/(255-y))))',
    'color-burn': 'if(eq(x,255),255,if(eq(y,0),0,255-min(255,(255-x)*255/y)))',
}


def blend_mode(item):
    mode = item.get('blend_mode')
    return mode if isinstance(mode, str) and mode in BLEND_MODES else 'normal'


def blend_patch(payload):
    patch = {}
    if 'blend_mode' in payload:
        mode = payload['blend_mode']
        if not isinstance(mode, str) or mode not in BLEND_MODES:
            raise ValueError('Modo de mesclagem inválido.')
        patch['blend_mode'] = mode
    if 'opacity' in payload:
        try:
            opacity = float(payload['opacity'])
        except (TypeError, ValueError, OverflowError):
            raise ValueError('Opacidade inválida.') from None
        if not math.isfinite(opacity) or not 0 <= opacity <= 1:
            raise ValueError('A opacidade deve estar entre 0% e 100%.')
        patch['opacity'] = opacity
    return patch


def composite_layer(backdrop, sprite, output, item, overlay_options):
    """Position the sprite, then interpolate the blended RGB using its true alpha."""
    mode = blend_mode(item)
    key = output[1:-1]
    opacity = item.get('opacity', 1)
    filters = []
    if opacity != 1:
        filters.append(f'{sprite}format=rgba,colorchannelmixer=aa={float(opacity):.8f}[{key}_opacity]')
        sprite = f'[{key}_opacity]'
    if mode == 'normal':
        return filters + [f'{backdrop}{sprite}overlay={overlay_options}{output}']

    # CSS plus-lighter uses premultiplied addition. With an opaque backdrop
    # the source contributes RGB * alpha before the sum is clamped.
    if mode == 'plus-lighter':
        filters += [
            f'{backdrop}format=gbrp,split=2[{key}_base][{key}_blank]',
            f'[{key}_blank]lutrgb=r=0:g=0:b=0[{key}_black]',
            f'[{key}_black]{sprite}overlay={overlay_options}:format=rgb,format=gbrp[{key}_source]',
            f'[{key}_base][{key}_source]blend=all_mode=addition:shortest=1{output}',
        ]
        return filters
    if mode in FILTER_MODES:
        operation = f'blend=all_mode={FILTER_MODES[mode]}'
    else:
        # Build the 8-bit lookup once. Evaluating the expression for every
        # pixel of every frame is substantially more expensive.
        expression = FILTER_EXPRESSIONS[mode]
        operation = 'lut2=' + ':'.join(f"c{channel}='round({expression})'" for channel in range(3))
    return filters + [
        f'{backdrop}format=gbrp,split=3[{key}_base][{key}_blend][{key}_blank]',
        f'[{key}_blank]format=rgba,colorchannelmixer=aa=0[{key}_clear]',
        f'[{key}_clear]{sprite}overlay={overlay_options}:format=rgb,format=rgba,split=2[{key}_rgba][{key}_mask]',
        f'[{key}_rgba]format=gbrp[{key}_source]',
        f'[{key}_mask]alphaextract,scale=in_range=full:out_range=full,format=gbrp[{key}_alpha]',
        f'[{key}_blend][{key}_source]{operation}:shortest=1[{key}_color]',
        f'[{key}_base][{key}_color][{key}_alpha]maskedmerge{output}',
    ]
