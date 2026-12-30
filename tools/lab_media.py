"""Build deterministic, non-personal media fixtures using only FFmpeg test sources."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


@dataclass(frozen=True)
class Clip:
    name: str
    size: str
    seconds: int = 0
    rate: int = 1
    source: str = "testsrc2"
    crf: int = 29

    def command(self, path):
        src = f"{self.source}=size={self.size}:rate={self.rate}"
        args = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i", src, "-an", "-threads", "2"]
        if not self.seconds:
            args += ["-frames:v", "1", "-q:v", "3", "-update", "1"]
        elif self.name.endswith(".gif"):
            args += ["-t", str(self.seconds), "-loop", "0"]
        else:
            args += ["-t", str(self.seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                     "-preset", "veryfast", "-crf", str(self.crf), "-movflags", "+faststart"]
        return [*args, str(path)]


CLIPS = (
    Clip("a-square.jpg", "640x640"),
    Clip("b-portrait.jpg", "720x1280", source="smptebars"),
    Clip("c-wide.jpg", "1920x1080", source="testsrc"),
    Clip("d-small.gif", "144x96", 2, 8),
    Clip("e-tall.gif", "240x320", 6, 12),
    Clip("f-wide.gif", "384x216", 11, 15, "testsrc"),
    Clip("g-short.mp4", "480x270", 3, 24),
    Clip("h-phone.mp4", "480x854", 17, 25),
    Clip("i-hd.mp4", "1280x720", 30, 24, crf=25),
    Clip("j-minute.mp4", "640x360", 60, 15, "testsrc"),
    Clip("k-ten.mp4", "320x180", 600, 10, "testsrc", 32),
    Clip("l-fifteen.mp4", "640x360", 900, 12, "testsrc", 30),
)


def probe(path, clip):
    data = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_entries",
        "stream=width,height,codec_type:format=duration", str(path)
    ]))
    streams = data["streams"]
    if len(streams) != 1 or streams[0]["codec_type"] != "video":
        raise ValueError("Expected a single silent video stream")
    stream = streams[0]
    if f"{stream['width']}x{stream['height']}" != clip.size:
        raise ValueError("Bad dimensions")
    if clip.seconds and abs(float(data["format"]["duration"]) - clip.seconds) > .25:
        raise ValueError("Bad duration")
    return dict(name=clip.name, bytes=path.stat().st_size, seconds=clip.seconds, size=clip.size)


def generate(folder, clips=CLIPS):
    folder.mkdir(exist_ok=True, parents=True)
    for clip in clips:
        destination = folder / clip.name
        if destination.exists():
            raise FileExistsError(destination)
        with TemporaryDirectory(dir=folder) as tmp:
            path = Path(tmp) / clip.name
            subprocess.run(clip.command(path), check=True, timeout=300)
            info = probe(path, clip)
            path.rename(destination)
        yield destination, info


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--short", action="store_true", help="Only generate the small smoke-test set")
    args = parser.parse_args()
    for _, result in generate(args.directory, CLIPS[:4] if args.short else CLIPS):
        print(json.dumps(result), flush=True)
