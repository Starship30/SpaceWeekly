from pathlib import Path
import shutil
import subprocess

import numpy as np
from PIL import Image

SOURCE = Path(r"D:\Desktop\SSPO项目\SSPO\SSPO白.png")
OUT = Path(__file__).resolve().parent
SIZE, FPS, DURATION = 1080, 60, 6.4
BG = (8, 13, 22)


def ease(value):
    value = np.clip(value, 0, 1)
    return value * value * (3 - 2 * value)


source = Image.open(SOURCE).convert("RGBA")
assert source.size == (1890, 1890)
logo = Image.new("RGBA", (SIZE, SIZE))
logo.alpha_composite(source.resize((900, 900), Image.Resampling.LANCZOS), (90, 90))
alpha = np.asarray(logo.getchannel("A"))
y, x = np.mgrid[:SIZE, :SIZE]
cx = cy = 90 + 944.5 * 900 / 1890
radius = np.hypot(x - cx, y - cy)
outer_r = 577 * 900 / 1890
annulus = (radius >= 413 * 900 / 1890) & (radius <= outer_r)
star_region = (radius > outer_r) & (x > cx) & (y < cy)
orbit_region = (~annulus) & (~star_region) & (x < cx + 140) & (y > cy - 35)

# This curve controls reveal order only; it never supplies visible artwork.
start = ((cx - outer_r - 90) * 800 / 900, (cy - 90) * 800 / 900)
curves = (
    (start, (125, 438), (62, 542), (88, 578)),
    ((88, 578), (116, 617), (294, 543), (386, 476)),
    ((386, 476), (432, 442.5), (477, 410), (494, 389)),
)
segments = []
for index, controls in enumerate(curves):
    p = np.asarray(controls, dtype=np.float32)
    q = np.linspace(0, 1, 101 if index == 2 else 100, endpoint=index == 2)[:, None]
    segments.append((1 - q) ** 3 * p[0] + 3 * (1 - q) ** 2 * q * p[1] + 3 * (1 - q) * q ** 2 * p[2] + q ** 3 * p[3])
path = (90 + np.concatenate(segments) * 900 / 800).astype(np.float32)
oy, ox = np.where(orbit_region & (alpha > 0))
nearest = np.empty(len(ox), dtype=int)
distance = np.empty(len(ox), dtype=np.float32)
for offset in range(0, len(ox), 4096):
    points = np.column_stack((ox[offset:offset + 4096], oy[offset:offset + 4096])).astype(np.float32)
    squared = np.sum((points[:, None, :] - path[None, :, :]) ** 2, axis=2)
    closest = np.argmin(squared, axis=1)
    nearest[offset:offset + len(points)] = closest
    distance[offset:offset + len(points)] = np.sqrt(squared[np.arange(len(points)), closest])

# Keep faint circular antialiasing pixels with the circle, not the moving reveal.
valid = distance < 66
orbit_region[oy[~valid], ox[~valid]] = False
oy, ox, nearest, distance = oy[valid], ox[valid], nearest[valid], distance[valid]
ring = np.where(~(orbit_region | star_region), alpha, 0).astype(np.uint8)
orbit = np.where(orbit_region, alpha, 0).astype(np.uint8)
star = np.where(star_region, alpha, 0).astype(np.uint8)
star_image = Image.fromarray(star)
assert np.array_equal(ring.astype(int) + orbit.astype(int) + star.astype(int), alpha)

# Sweep around the inside of the bend so the returning edge cannot advance early.
px, py = (ox - 90) * 800 / 900, (oy - 90) * 800 / 900
angle = np.arctan2(py - 430, px - 240)
angle = np.where(angle < -0.5, angle + 2 * np.pi, angle)
radial = np.hypot(px - 240, py - 430)
bins = np.linspace(angle.min(), angle.max(), 180)
bucket = np.clip(np.searchsorted(bins, angle), 0, len(bins) - 1)
solid = orbit[oy, ox] > 200
count = np.bincount(bucket[solid], minlength=len(bins))
total = np.bincount(bucket[solid], weights=radial[solid], minlength=len(bins))
centerline = np.interp(bins, bins[count > 0], total[count > 0] / count[count > 0])
centerline = np.convolve(np.pad(centerline, (4, 4), mode="edge"), np.ones(9) / 9, mode="valid")
arrival = angle.max() - angle + np.minimum(0.12, np.abs(radial - centerline[bucket]) * 0.003)
arrival_offset = arrival.min()
arrival -= arrival_offset
softness = 0.012
travel = arrival.max() + softness

# Equal angle steps cover different distances along this elongated curve.
phase_samples = np.linspace(0, travel, 512)
head_angle = angle.max() - arrival_offset - phase_samples
head_radius = np.interp(head_angle, bins, centerline)
head_curve = np.column_stack((head_radius * np.cos(head_angle), head_radius * np.sin(head_angle)))
arc_distance = np.r_[0, np.cumsum(np.linalg.norm(np.diff(head_curve, axis=0), axis=1))]


def motion_progress(t):
    u = np.clip((t - 0.55) / 2.55, 0, 1)
    ramp = 0.06
    return np.where(u < ramp, u * u / (2 * ramp), np.where(u > 1 - ramp, 1 - ramp - (1 - u) ** 2 / (2 * ramp), u - ramp / 2)) / (1 - ramp)


def star_alpha(t):
    progress = float(ease((t - 3.23) / 0.65))
    if progress == 0:
        return np.zeros_like(star)
    if progress == 1:
        return star
    dx, dy = -48 * (1 - progress), 32 * (1 - progress)
    shifted = star_image.transform((SIZE, SIZE), Image.Transform.AFFINE, (1, 0, -dx, 0, 1, -dy), Image.Resampling.BILINEAR)
    return np.rint(np.asarray(shifted) * ease((t - 3.23) / 0.4)).astype(np.uint8)


def visible_alpha(t):
    front = np.interp(motion_progress(t) * arc_distance[-1], arc_distance, phase_samples)
    revealed = ease((front - arrival) / softness)
    result = ring.astype(np.float32) * ease((t - 0.12) / 0.45)
    result[oy, ox] += orbit[oy, ox] * revealed
    result += (255 - result) * (star_alpha(t).astype(np.float32) / 255)
    return np.rint(result).astype(np.uint8)


def frame(t):
    canvas = Image.new("RGB", (SIZE, SIZE), BG)
    canvas.paste((255, 255, 255), (0, 0, SIZE, SIZE), Image.fromarray(visible_alpha(t)))
    return canvas


def check():
    assert np.allclose(path[0], (cx - outer_r, cy))
    angles = np.unwrap(np.arctan2(path[:, 1] - cy, path[:, 0] - cx))
    assert np.max(np.diff(angles)) < 0
    previous = np.zeros_like(alpha)
    for t in np.linspace(0, 3.23, 98):
        current = visible_alpha(t)
        assert np.all(current <= alpha), "Animation introduced pixels outside the original logo."
        assert np.all(current >= previous), "Revealed artwork changed or disappeared before the end."
        previous = current
    assert np.array_equal(visible_alpha(3.15), ring.astype(int) + orbit.astype(int))
    assert np.array_equal(visible_alpha(4.5), alpha), "Final frame differs from the source logo."
    outside = (radius[oy, ox] > outer_r) & solid
    inside = (radius[oy, ox] < outer_r) & solid
    assert arrival[outside].max() + softness < arrival[inside].min(), "Two visible stroke sections advance at once."
    assert np.array_equal(visible_alpha(DURATION - 1 / FPS), alpha), "Final logo faded out."
    assert not star_alpha(3.23).any(), "Star appears before its slide starts."
    assert np.array_equal(star_alpha(3.9), star), "Star does not settle at its original position."
    weights = [star_alpha(t).astype(np.float32) for t in (3.4, 3.65)]
    centers = [(float((x * w).sum() / w.sum()), float((y * w).sum() / w.sum())) for w in weights]
    assert centers[1][0] > centers[0][0] and centers[1][1] < centers[0][1], "Star slide direction is incorrect."
    sample_times = np.linspace(0.8, 2.8, 121)
    distances = motion_progress(sample_times) * arc_distance[-1]
    assert np.allclose(np.diff(distances), np.diff(distances)[0]), "Cruising speed varies."
    phases = np.interp(distances, arc_distance, phase_samples)
    tips = np.column_stack([np.interp(phases, phase_samples, head_curve[:, axis]) for axis in (0, 1)])
    steps = np.linalg.norm(np.diff(tips, axis=0), axis=1)
    assert steps.min() / steps.max() > 0.95, "Visible tip speed varies through the bend."
    print("Verified: steady orbit speed, star slides up-right into its original position, exact final silhouette, no ending fade.")


def preview():
    strip = Image.new("RGB", (360 * 6, 360))
    for i, t in enumerate((3.23, 3.36, 3.49, 3.62, 3.75, 4.5)):
        strip.paste(frame(t).resize((360, 360), Image.Resampling.LANCZOS), (360 * i, 0))
    strip.save(OUT / "review-star-slide.png")


def export():
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for video export."
    video = OUT / "SSPO-star-slide.mp4"
    proc = subprocess.Popen([ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{SIZE}x{SIZE}", "-r", str(FPS), "-i", "-", "-an", "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(video)], stdin=subprocess.PIPE)
    try:
        for n in range(round(FPS * DURATION)):
            proc.stdin.write(frame(n / FPS).tobytes())
    finally:
        proc.stdin.close()
    assert proc.wait() == 0, "Video export failed."
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(video), "-filter_complex", "fps=30,scale=640:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];[b][p]paletteuse=dither=sierra2_4a", "-loop", "-1", str(OUT / "SSPO-star-slide.gif")], check=True)
    print("Exported MP4 and GIF.")


if __name__ == "__main__":
    check()
    preview()
    export()
