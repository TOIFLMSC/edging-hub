"""Read the duration of one GIF cycle without decoding pixels."""


def cycle_seconds(path):
    with path.open('rb') as stream:
        if read(stream, 6) not in {b'GIF87a', b'GIF89a'}:
            raise ValueError('Недопустимый GIF')
        skip_table(stream, read(stream, 7)[4])
        delay = frames = total = 0
        while True:
            marker = read(stream, 1)
            if marker == b';':
                return total / 100 if frames else 0
            if marker == b'!':
                code = read(stream, 1)
                if code == b'\xf9':
                    if read(stream, 1) != b'\x04':
                        raise ValueError('Недопустимый кадр GIF')
                    raw = read(stream, 5)
                    delay = int.from_bytes(raw[1:3], 'little')
                else:
                    skip_blocks(stream)
            elif marker == b',':
                skip_table(stream, read(stream, 9)[8])
                read(stream, 1)
                skip_blocks(stream)
                frames += 1
                total += delay if delay >= 2 else 10  # Chromium clamps 0/10 ms frames to 100 ms.
                delay = 0
            else:
                raise ValueError('Недопустимый блок GIF')


def read(stream, count):
    data = stream.read(count)
    if len(data) != count:
        raise ValueError('Неполный GIF')
    return data


def skip_table(stream, flags):
    if flags & 128:
        read(stream, 3 * (2 << (flags & 7)))


def skip_blocks(stream):
    while size := read(stream, 1)[0]:
        read(stream, size)
