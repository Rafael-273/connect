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
