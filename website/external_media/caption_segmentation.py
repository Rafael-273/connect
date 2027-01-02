import re
from bisect import bisect_right
from itertools import groupby

from website.ai import TranscriptionSegment

from .exceptions import ExternalMediaError


class CaptionSegmentationError(ExternalMediaError, ValueError):
    """The configured limit or the available timing cannot fit the transcript."""


OPENING_PUNCTUATION = '([{«“‘'
CLOSING_PUNCTUATION = '.,!?;:…%)]}»”’'
ABBREVIATIONS = frozenset({'sr.', 'sra.', 'dr.', 'dra.', 'pr.', 'pra.', 'rev.', 'ex.', 'etc.', 'vs.'})
STRONG_PAUSE_MS = 900
MIN_READING_MS = 850
PREFERRED_MAX_DURATION_MS = 4500
MAX_CUE_DURATION_MS = 6000
PREFERRED_CHARACTERS_PER_SECOND = 20
MAX_LOOKAHEAD_WORDS = 80
PORTUGUESE_DEPENDENTS = frozenset('''
    o a os as um uma uns umas este esta esse essa aquele aquela meu minha teu tua seu sua
    nosso nossa meus minhas teus tuas seus suas nossos nossas
    de do da dos das em no na nos nas ao aos à às por pelo pela pelos pelas para pra pro
    com sem sob sobre entre até perante contra desde durante
    que se e ou mas porque nem não nao me te lhe eu ele ela nós eles elas você vocês
'''.split())
PORTUGUESE_CONNECTIVES = frozenset('''
    e ou mas porém contudo todavia porque embora enquanto quando pois portanto assim
    então senão se conforme logo entretanto
'''.split())


def _separator(left, right):
    if left[-1] in OPENING_PUNCTUATION or right[0] in CLOSING_PUNCTUATION + "'":
        return ''
    return ' '


def _boundary(left, right, *, portuguese):
    """Return the cost of cutting here, and whether joining would cross a sentence."""
    trailing = left.text.rsplit(maxsplit=1)[-1].rstrip(')]}»”’"\'')
    sentence_end = trailing.endswith(('.', '!', '?', '…')) and (
        trailing.lower() not in ABBREVIATIONS and not re.fullmatch(r'(?:[^\W\d_]\.)+', trailing)
    )
    # Whisper can emit punctuation as a separate timed token.
    if right.text[0] in CLOSING_PUNCTUATION or left.text[-1] in OPENING_PUNCTUATION:
        return 19, False
    if sentence_end:
        return 0, True

    cost = 6
    if trailing.endswith((';', ':', ',')):
        cost = 2
    elif portuguese:
        if right.text.split(maxsplit=1)[0].lstrip(OPENING_PUNCTUATION).lower() in PORTUGUESE_CONNECTIVES:
            cost = 3
        if trailing.lower() in PORTUGUESE_DEPENDENTS or trailing.lower() in ABBREVIATIONS:
            cost += 14
    pause_ms = right.start_ms - left.end_ms
    return max(0, cost - max(0, pause_ms - 120) / 80), False


def _estimated_words(segment):
    """Recover text boundaries inside a provider segment with no word timestamps."""
    words = segment.text.split()
    total = sum(map(len, words))
    elapsed = 0
    start = segment.start_ms
    for text in words:
        elapsed += len(text)
        end = segment.start_ms + (segment.end_ms - segment.start_ms) * elapsed // total
        yield TranscriptionSegment(start, end, text, 'word')
        start = end


def _word_cues(words, limit, *, uppercase, portuguese):
    if not words:
        return
    texts = [word.text for word in words]
    separators = [''] + [_separator(left, right) for left, right in zip(texts, texts[1:])]
    prefix = [0]
    for text, separator in zip(texts, separators):
        length = len(text.upper()) if uppercase else len(text)
        if limit is not None and length > limit:
            raise CaptionSegmentationError(
                f'Uma palavra ocupa {length} caracteres no estilo selecionado. Aumente o limite de {limit} caracteres.'
            )
        prefix.append(prefix[-1] + length + len(separator))
    breaks = [(0, False)] + [
        _boundary(left, right, portuguese=portuguese) for left, right in zip(words, words[1:])
    ] + [(0, False)]

    # Shortest path through the possible boundaries. Each candidate includes the
    # optimal continuation, so a good local break cannot leave an avoidable orphan.
    count = len(words)
    remaining_cost = [0.0] * (count + 1)
    next_break = [count] * count
    for start in range(count - 1, -1, -1):
        best = float('inf')
        crossed_sentences = 0
        # The time and character budgets normally limit this window well before
        # the word bound, which also bounds work on unusually dense timestamps.
        for end in range(start + 1, min(count, start + MAX_LOOKAHEAD_WORDS) + 1):
            length = prefix[end] - prefix[start] - len(separators[start])
            duration = words[end - 1].end_ms - words[start].start_ms
            if limit is not None and length > limit:
                break
            if end > start + 1:
                gap = words[end - 1].start_ms - words[end - 2].end_ms
                if duration > MAX_CUE_DURATION_MS or gap > STRONG_PAUSE_MS:
                    break
                crossed_sentences += breaks[end - 1][1]

            speed = length * 1000 / max(duration, 500)
            cost = (
                4 + breaks[end][0] + 15 * crossed_sentences
                + max(0, MIN_READING_MS - duration) / 180
                + max(0, 8 - length) * 0.4
                + max(0, duration - PREFERRED_MAX_DURATION_MS) / 700
                + min(4, max(0, speed - PREFERRED_CHARACTERS_PER_SECOND) / 6)
                + remaining_cost[end]
            )
            if cost <= best:
                best, next_break[start] = cost, end
        remaining_cost[start] = best

    start = 0
    while start < count:
        end = next_break[start]
        text = texts[start] + ''.join(separators[i] + texts[i] for i in range(start + 1, end))
        yield TranscriptionSegment(words[start].start_ms, words[end - 1].end_ms, text)
        start = end


def segment_timed_captions(items, block_boundaries_ms=None, *, limit=None, uppercase=False, language='pt'):
    """Segment a source transcript in its own clock and within each editorial block."""
    if limit is not None and limit < 1:
        raise CaptionSegmentationError('O estilo precisa permitir pelo menos um caractere por bloco de legenda.')
    boundaries = sorted({int(value) for value in (block_boundaries_ms or []) if value and value > 0})
    portuguese = (language or '').lower().split('-')[0] == 'pt'
    options = {'uppercase': uppercase, 'portuguese': portuguese}
    result = []
    for block, bucket in groupby(items, key=lambda item: bisect_right(boundaries, (item.start_ms + item.end_ms) / 2)):
        block_start = boundaries[block - 1] if block else 0
        block_end = boundaries[block] if block < len(boundaries) else None
        clipped = (
            TranscriptionSegment(
                max(block_start, item.start_ms), min(block_end, item.end_ms) if block_end is not None else item.end_ms,
                ' '.join(item.text.split()), item.granularity,
            )
            for item in bucket if item.text.strip()
        )
        for timed, run in groupby(clipped, key=lambda item: item.granularity == 'word'):
            if timed:
                words = [word for item in run for word in (_estimated_words(item) if ' ' in item.text else (item,))]
                result.extend(_word_cues(words, limit, **options))
            else:
                for item in run:
                    result.extend(_word_cues(list(_estimated_words(item)), limit, **options))

    # Keep each cut on the first spoken word where possible. Provider overlaps
    # may otherwise make two independent cues active at the same time.
    cues = []
    for index, cue in enumerate(result):
        start = max(cue.start_ms, cues[-1].end_ms) if cues else cue.start_ms
        next_start = result[index + 1].start_ms if index + 1 < len(result) else cue.end_ms
        end = min(cue.end_ms, max(start + 1, next_start))
        if end <= start:
            raise CaptionSegmentationError('A transcrição tem blocos sem intervalo de tempo suficiente para exibir a legenda.')
        cues.append(TranscriptionSegment(start, end, cue.text))
    return cues


def split_caption_text(text, limit, *, uppercase=False):
    """Pack whole words first, breaking a word only when it exceeds the limit."""
    displayed_length = (lambda value: len(value.upper())) if uppercase else len
    parts = []
    line = ''
    for word in text.split():
        candidate = f'{line} {word}' if line else word
        if displayed_length(candidate) <= limit:
            line = candidate
            continue
        if line:
            parts.append(line)
        line = ''
        for character in word:
            if line and displayed_length(line + character) > limit:
                parts.append(line)
                line = ''
            line += character
    if line:
        parts.append(line)
    return parts


def caption_part_windows(start, end, parts, minimum_ms):
    """Distribute the existing cue time by text length, reserving a frame per part."""
    remaining = end - start - minimum_ms * len(parts)
    if remaining < 0:
        raise ValueError('Há uma legenda curta demais para esse limite. Aumente o limite de caracteres e tente de novo.')
    total = sum(map(len, parts))
    windows = []
    elapsed_characters = 0
    left = start
    for index, part in enumerate(parts, start=1):
        elapsed_characters += len(part)
        right = start + index * minimum_ms + remaining * elapsed_characters // total
        windows.append((left, right))
        left = right
    return windows
