"""Local optical verification. Never send commands, save video frames or open a network listener."""
import argparse
import json
import math
from pathlib import Path
from statistics import median
import time


def position(image, axis, diameter, *, carriage=False):
    """Track one dark marker or one bright carriage along the given axis."""
    import cv2
    import numpy as np

    x, y, x1, y1 = axis
    span = math.hypot(x1-x, y1-y)
    if span < 3 * diameter or diameter < 4:
        raise ValueError("Axis must be at least three marker diameters long")
    width = int(round(span))
    dx, dy = (x1-x)/span, (y1-y)/span
    # Pull back just the strip around the axis. Exclude pixels outside the camera image.
    pad = diameter * 2
    transform = np.float32([[dx, -dy, x-pad*dx+pad*dy], [dy, dx, y-pad*dy-pad*dx]])
    strip = cv2.warpAffine(image, transform, (width+2*pad, 2*pad),
                           flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    if carriage:
        # White tape or an unmarked sleeve. Use both edges across the central
        # strip. Reject glare, occlusion and multiple plausible targets.
        band = gray[pad-diameter//4:pad+diameter//4]
        line = np.median(band, axis=0)
        background = np.percentile(line, 25)
        bright_count = max(2,diameter//2)
        white = np.partition(line, -bright_count)[-bright_count]
        if white - background < 40:
            return None
        bright = line > (background + white) / 2
        edges = np.flatnonzero(np.diff(np.r_[False, bright, False])).reshape(-1, 2)
        centers = [(a+b-1)/2 for a,b in edges if .60*diameter <= b-a <= 1.55*diameter
                   and pad-diameter*.4 <= (a+b-1)/2 <= pad+width+diameter*.4]
        if len(centers) == 1:
            return round((centers[0]-pad)/span*100, 2)
        return None
    dark = cv2.threshold(gray, 100, 255, cv2.THRESH_BINARY_INV)[1]
    _, _, boxes, centers = cv2.connectedComponentsWithStats(dark)
    candidates = []
    for (_, _, w, h, area), (cx, cy) in zip(boxes[1:], centers[1:]):
        if not (diameter*.45 <= min(w, h) and max(w, h) <= diameter*1.65 and area >= w*h*.35):
            continue
        if abs(cy-pad) > diameter or not pad-diameter*.5 <= cx <= pad+width+diameter*.5:
            continue
        a, b = round(cx), round(cy)
        surround = gray[b-diameter:b+diameter, a-diameter:a+diameter]
        if np.median(surround) >= 140:
            candidates.append(round((cx-pad)/span*100, 2))
    return candidates[0] if len(candidates) == 1 else None


def capture(camera, seconds, axis, diameter, *, carriage=False):
    import cv2

    if not 0 < seconds <= 180 or camera < 0:
        raise ValueError("Choose a local camera and a duration up to 180 seconds")
    import sys
    cam = cv2.VideoCapture(camera, cv2.CAP_DSHOW if sys.platform == 'win32' and carriage else cv2.CAP_ANY)
    try:
        if not cam.isOpened():
            raise RuntimeError("Camera unavailable")
        cam.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        start = time.monotonic()
        wall = time.time_ns()/1e6
        samples = []
        while time.monotonic()-start < seconds:
            grabbed = cam.grab()
            at = wall + (time.monotonic()-start)*1000
            ok, frame = cam.retrieve() if grabbed else (False, None)
            if not ok:
                raise RuntimeError("Frame unavailable")
            if any(n < 0 or n >= limit for n, limit in zip(axis, [frame.shape[1],frame.shape[0]]*2)):
                raise ValueError("Axis outside frame")
            samples.append([round(at, 1), position(frame, axis, diameter, carriage=carriage)])
        return samples
    finally:
        cam.release()


def compare(samples, beats):
    """Match one reversal to each scheduled click. Do not bridge gaps or count partial cycles."""
    if len(samples) < 3 or any(b[0] <= a[0] for a,b in zip(samples,samples[1:])):
        raise ValueError("Expected strictly increasing local frame times")
    if any(b <= a for a,b in zip(beats,beats[1:])):
        raise ValueError("Expected strictly increasing beat times")
    valid = [(t,p) for t,p in samples if p is not None and math.isfinite(p)]
    frame_ms = median(b[0]-a[0] for a,b in zip(samples,samples[1:]))
    report = dict(usable=False, frames=len(samples), tracked=len(valid), beats=len(beats),
                  frame_ms=round(frame_ms, 1))
    if len(valid) < .85*len(samples) or len(valid) < 6:
        return report
    positions = sorted(p for _,p in valid)
    low, high = positions[len(positions)//20], positions[-1-len(positions)//20]
    report.update(low=low, high=high)
    if high-low < 2:
        return report
    # Start at an upper reversal, pass through the bottom endpoint and climb again.
    # An interior lower reversal is the physical counterpart of a beat boundary.
    troughs = []
    armed = False
    trough = None
    prev = None
    for t,p in valid:
        if prev is not None and t-prev > frame_ms*2.5:
            armed, trough = False, None
        prev = t
        ratio = (p-low)/(high-low)
        if ratio >= .65:
            if armed and trough is not None:
                troughs.append(trough[0])
                trough = None
            armed = True
        elif armed and ratio <= .35 and (trough is None or p<trough[1]):
            trough = t,p
    if len(troughs) < 3:
        return report
    period = median(b-a for a,b in zip(troughs,troughs[1:]))
    if period < 6*frame_ms:
        return report
    report.update(cycles=len(troughs)-1, bpm=round(60000/period, 2))
    differences = []
    missed = 0
    unused = set(troughs)
    for i in range(1, len(beats)-1):
        beat = beats[i]
        if not valid[0][0]+period/2 <= beat <= valid[-1][0]-period/2:
            continue
        radius = .45*min(beats[i+1]-beat,beat-beats[i-1],period)
        point = min(unused, key=lambda t:abs(t-beat), default=None)
        if point is None or abs(point-beat) > radius:
            missed += 1
            continue
        differences.append(point-beat)
        unused.remove(point)
    report.update(matched=len(differences), unmatched_beats=missed, unmatched_reversals=len(unused))
    if len(differences) >= 3:
        center = median(differences)
        report.update(usable=True, median_offset_ms=round(center,1),
                      jitter_mad_ms=round(median(abs(x-center) for x in differences),1))
    return report


def compare_step(samples, report, step=None):
    """Use only frames overlapping this step. Never bridge gaps between scenarios."""
    if 'reports' not in report:
        if step is not None:
            raise ValueError("Step requires a series")
        result = compare(samples, report['beats_ms'])
        check = compare_step(samples, {'reports':[dict(report, scenario=report.get('scenario'))]}, 1)
        result['usable'] = result['usable'] and check['usable']
        result['segments'] = check.get('segments', [])
        return result
    if step is None or not 1 <= step <= len(report['reports']):
        raise ValueError("Select a recorded step (1-based)")
    entry = report['reports'][step-1]
    beats = entry['beats_ms']
    result = dict(scenario=entry['scenario'], usable=False)
    if len(beats) < 5:
        return result
    window = [(t,p) for t,p in samples if beats[0] <= t <= beats[-1]]
    if len(window) < 6:
        return result
    # Mixed tempi and frames arriving in bursts must not yield one
    # misleading offset. Report stable segments independently.
    sections = []
    first = 0
    for i in range(1,len(beats)):
        initial = beats[first+1]-beats[first]
        if abs(beats[i]-beats[i-1]-initial) <= initial*.15:
            continue
        sections.append(beats[first:i])
        first = i-1
    sections.append(beats[first:])
    result['segments'] = []
    for ticks in sections:
        if len(ticks)<5:
            continue
        segment = [(t,p) for t,p in window if ticks[0]<=t<=ticks[-1]]
        if len(segment)<6:
            continue
        gaps = [b[0]-a[0] for a,b in zip(segment,segment[1:])]
        period = (ticks[-1]-ticks[0])/(len(ticks)-1)
        if min(gaps)<=0 or max(gaps)>min(period/3,2.5*median(gaps)):
            row = dict(usable=False, irregular_frames=True)
        else:
            row = compare(segment,ticks)
            if row.get('unmatched_beats') or row.get('unmatched_reversals'):
                row['usable'] = False
        row['expected_bpm'] = round(60000/period,2)
        result['segments'].append(row)
    result['usable'] = len(sections)==1 and any(row['usable'] for row in result['segments'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(required=True,dest="mode")
    record = command.add_parser("capture")
    record.add_argument("--camera", type=int, required=True)
    record.add_argument("--axis", type=int, nargs=4, required=True, metavar=("X0","Y0","X1","Y1"))
    record.add_argument("--diameter", type=int, required=True)
    record.add_argument("--seconds", type=int, required=True)
    record.add_argument("--carriage", action="store_true", help="Track a bright sleeve on a dark background")
    record.add_argument("samples", type=Path)
    verify = command.add_parser("compare")
    verify.add_argument("samples", type=Path)
    verify.add_argument("report", type=Path)
    verify.add_argument("--step", type=int)
    args = parser.parse_args()
    if args.mode=="capture":
        with args.samples.open("x", encoding="utf8") as f:
            samples = capture(args.camera, args.seconds, args.axis, args.diameter, carriage=args.carriage)
            json.dump(samples, f)
            print("Tracked", sum(p is not None for _, p in samples), "of", len(samples))
    else:
        print(json.dumps(compare_step(json.loads(args.samples.read_text(encoding="utf8")),
                                      json.loads(args.report.read_text(encoding="utf8")), args.step)))


if __name__ == "__main__":
    main()
