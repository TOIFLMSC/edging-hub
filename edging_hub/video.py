import asyncio
from math import isfinite
import subprocess


async def video_duration(path):
    """Measure a complete local file without decoding its frames."""
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-format_whitelist', 'mov,matroska,webm,ogg',
             '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
            capture_output=True, text=True, timeout=10, check=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        duration = float(result.stdout.strip())
    except FileNotFoundError as exc:
        raise ValueError('Для видео без длительности нужен ffprobe') from exc
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError('Не удалось определить длительность видео') from exc
    if not isfinite(duration) or duration <= 0:
        raise ValueError('Не удалось определить длительность видео')
    return duration
