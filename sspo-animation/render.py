from pathlib import Path
import math
import shutil
import subprocess

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

SOURCE = Path(r"D:\Desktop\SSPO项目\SSPO\SSPO白.png")
OUT = Path(__file__).resolve().parent
SIZE, FPS, DURATION = 1080, 30, 6.4
BG = (8, 13, 22)


def ease(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


source = Image.open(SOURCE).convert("RGBA")
assert source.size == (1890, 1890), "Source geometry changed; recheck layer masks."
logo = Image.new("RGBA", (SIZE, SIZE))
logo.alpha_composite(source.resize((900, 900), Image.Resampling.LANCZOS), (90, 90))
alpha = np.asarray(logo.getchannel("A"))
y, x = np.mgrid[:SIZE, :SIZE]
cx = cy = 90 + 944.5 * 900 / 1890
radius = np.hypot(x - cx, y - cy)
ring_region = (radius >= 413 * 900 / 1890) & (radius <= 584 * 900 / 1890)
star_region = (radius > 584 * 900 / 1890) & (x > cx) & (y < cy)
orbit_region = (~ring_region) & (~star_region) & (y > cy - 35) & (x < cx + 130)
ring_region = ~(star_region | orbit_region)
ring = np.where(ring_region, alpha, 0).astype(np.uint8)
star = np.where(star_region, alpha, 0).astype(np.uint8)
orbit = np.where(orbit_region, alpha, 0).astype(np.uint8)
assert np.array_equal(ring.astype(int) + star.astype(int) + orbit.astype(int), alpha)
assert min(np.count_nonzero(layer) for layer in (ring, star, orbit)) > 1000
disc = radius <= 576 * 900 / 1890
roll, tilt = math.radians(-34), math.radians(68)
focal = 2400
plane_projection = np.array([
    [math.cos(roll), -math.sin(roll) * math.cos(tilt) - cx * math.sin(tilt) / focal, cx],
    [math.sin(roll), math.cos(roll) * math.cos(tilt) - cy * math.sin(tilt) / focal, cy],
    [0, -math.sin(tilt) / focal, 1],
])
inverse_projection = np.linalg.inv(plane_projection)
ideal_disc = Image.new("L", (SIZE * 2, SIZE * 2))
outer_r, inner_r = 575.5 * 900 / 1890, 416.5 * 900 / 1890
ImageDraw.Draw(ideal_disc).ellipse(tuple(2 * value for value in (cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r)), fill=255)
ideal_ring = ideal_disc.copy()
ImageDraw.Draw(ideal_ring).ellipse(tuple(2 * value for value in (cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r)), fill=0)
ideal_ring = np.asarray(ideal_ring.resize((SIZE, SIZE), Image.Resampling.LANCZOS))
ideal_disc = np.asarray(ideal_disc.resize((SIZE, SIZE), Image.Resampling.LANCZOS))

# The leading point emerges exactly at the circle's leftmost edge.
start = ((cx - outer_r - 90) * 800 / 900, (cy - 90) * 800 / 900)
curves = (
    (start, (125, 438), (62, 542), (88, 578)),
    ((88, 578), (116, 617), (294, 543), (386, 476)),
    ((386, 476), (432, 442.5), (477, 410), (494, 389)),
)
centers, widths = [], []
for section, controls in enumerate(curves):
    p = np.asarray(controls, dtype=float)
    q = np.linspace(0, 1, 71 if section == 2 else 70, endpoint=section == 2)
    centers.append((1 - q[:, None]) ** 3 * p[0] + 3 * (1 - q[:, None]) ** 2 * q[:, None] * p[1] + 3 * (1 - q[:, None]) * q[:, None] ** 2 * p[2] + q[:, None] ** 3 * p[3])
    widths.append(38 * np.sin(q * math.pi / 2) if section == 0 else 10 + 28 * (1 - q) ** 3 if section == 1 else 10 * (1 - q) ** 0.6)
centers = 90 + np.concatenate(centers) * 900 / 800
widths = np.concatenate(widths) * 900 / 800
tangent = np.gradient(centers, axis=0)
normal = np.stack((-tangent[:, 1], tangent[:, 0]), axis=1)
normal /= np.linalg.norm(normal, axis=1)[:, None]


def to_plane(points):
    projected = inverse_projection @ np.vstack((points.T, np.ones(len(points))))
    return (projected[:2] / projected[2]).T


lengths = np.r_[0, np.cumsum(np.linalg.norm(np.diff(centers, axis=0), axis=1))]
depths = to_plane(centers)[:, 1] * math.sin(tilt)
star_image = Image.fromarray(star)
star_box = star_image.getbbox()
star_crop = star_image.crop(star_box)
sx, sy = (star_box[0] + star_box[2]) / 2, (star_box[1] + star_box[3]) / 2


def orbit_3d(t):
    back = Image.new("RGBA", (SIZE * 2, SIZE * 2))
    front = Image.new("RGBA", back.size)
    progress = ease((t - 0.55) / 2.55)
    if progress:
        head_length = progress * lengths[-1]
        i = min(len(lengths) - 2, max(0, np.searchsorted(lengths, head_length, side="right") - 1))
        fraction = (head_length - lengths[i]) / (lengths[i + 1] - lengths[i])
        head = centers[i] * (1 - fraction) + centers[i + 1] * fraction
        pts = np.vstack((centers[:i + 1], head))
        distances = np.r_[lengths[:i + 1], head_length]
        target_width = np.r_[widths[:i + 1], widths[i] * (1 - fraction) + widths[i + 1] * fraction]
        normals = np.vstack((normal[:i + 1], normal[i] * (1 - fraction) + normal[i + 1] * fraction))
        age = np.clip((head_length - distances) / 65, 0, 1)
        stroke_width = target_width * age * age * (3 - 2 * age)
        left = pts - normals * stroke_width[:, None]
        right = pts + normals * stroke_width[:, None]
        assert min(left.min(), right.min()) > 8 and max(left.max(), right.max()) < SIZE - 8
        point_depth = np.r_[depths[:i + 1], depths[i] * (1 - fraction) + depths[i + 1] * fraction]
        segment_depth = (point_depth[:-1] + point_depth[1:]) / 2
        drawers = (ImageDraw.Draw(back), ImageDraw.Draw(front))
        for j in np.argsort(segment_depth):
            polygon = np.asarray((left[j], left[j + 1], right[j + 1], right[j])) * 2
            shade = 0.96 + 0.04 * np.clip(segment_depth[j] / 500, -1, 1)
            color = (round(255 * shade),) * 3 + (255,)
            drawers[int(segment_depth[j] >= 0)].polygon(tuple(map(tuple, polygon)), fill=color)
    back = back.resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    front = front.resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    back.putalpha(Image.fromarray((np.asarray(back.getchannel("A")) * (1 - ideal_disc / 255)).astype(np.uint8)))
    assert not np.any(np.asarray(back.getchannel("A"))[ideal_disc == 255]), "Rear orbit must be occluded by the logo."
    return back, front


def frame(t):
    ring_opacity = ease((t - 0.15) / 0.4)
    orbit_opacity = ease((t - 0.4) / 0.3)
    settle = ease((t - 3.1) / 0.6)
    star_opacity = ease((t - 3.65) / 0.65)
    fade = 1 - ease((t - 5.4) / 0.7)
    layer = np.maximum((ideal_ring * (1 - settle) + ring * settle) * ring_opacity, orbit * settle).astype(np.uint8)
    if star_opacity:
        p = max(0, min(1, (t - 3.65) / 0.8))
        scale = 1 - 0.2 * (1 - ease(p)) + 0.045 * math.sin(math.pi * p)
        if p == 1:
            layer = np.maximum(layer, star)
        else:
            w, h = star_crop.size
            scaled = star_crop.resize((round(w * scale), round(h * scale)), Image.Resampling.LANCZOS)
            mask = Image.new("L", (SIZE, SIZE))
            mask.paste(scaled.point(lambda v: round(v * star_opacity)), (round(sx - scaled.width / 2), round(sy - scaled.height / 2)))
            layer = np.maximum(layer, np.asarray(mask))
    canvas = Image.new("RGB", (SIZE, SIZE), BG)
    motion_opacity = orbit_opacity * (1 - settle) * fade
    front = None
    if motion_opacity:
        back, front = orbit_3d(t)
        canvas.paste(back, (0, 0), back.getchannel("A").point(lambda value: round(value * motion_opacity)))
    mask = Image.fromarray((layer * fade).astype(np.uint8))
    bloom = math.sin(math.pi * max(0, min(1, (t - 3.65) / 0.85))) ** 2
    if bloom:
        glow = Image.fromarray((star * bloom * 0.4 * fade).astype(np.uint8)).filter(ImageFilter.GaussianBlur(16))
        canvas.paste((188, 214, 255), (0, 0, SIZE, SIZE), glow)
    canvas.paste((255, 255, 255), (0, 0, SIZE, SIZE), mask)
    if front is not None:
        front_mask = front.getchannel("A").point(lambda value: round(value * motion_opacity))
        shadow = Image.new("L", (SIZE, SIZE))
        shadow.paste(front_mask.filter(ImageFilter.GaussianBlur(4)), (0, 2))
        shadow = Image.fromarray((np.asarray(shadow) * (ideal_ring / 255) * 0.10).astype(np.uint8))
        canvas.paste(BG, (0, 0, SIZE, SIZE), shadow)
        canvas.paste(front, (0, 0), front_mask)
    return canvas


assert np.array_equal(np.asarray(frame(4.6))[alpha == 255], np.full((np.count_nonzero(alpha == 255), 3), 255))
assert np.array_equal(np.asarray(frame(0)), np.asarray(frame(DURATION)))
assert not np.array_equal(np.asarray(frame(0.8)), np.asarray(frame(1.65)))
assert np.linalg.det(plane_projection) > 0 and np.linalg.norm(centers[0] - centers[-1]) > 20
assert np.allclose(centers[0], (cx - outer_r, cy))
assert np.max(np.diff(np.unwrap(np.arctan2(centers[:, 1] - cy, centers[:, 0] - cx)))) < 0
strip = Image.new("RGB", (360 * 6, 360))
for i, t in enumerate((0.85, 1.25, 1.75, 2.45, 3.35, 4.6)):
    strip.paste(frame(t).resize((360, 360), Image.Resampling.LANCZOS), (360 * i, 0))
strip.save(OUT / "review-tip-reveal.png")
ffmpeg = shutil.which("ffmpeg")
assert ffmpeg, "ffmpeg is required for video export."
video = OUT / "SSPO-tip-reveal.mp4"
proc = subprocess.Popen([ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{SIZE}x{SIZE}", "-r", str(FPS), "-i", "-", "-an", "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(video)], stdin=subprocess.PIPE)
try:
    for n in range(round(FPS * DURATION)):
        proc.stdin.write(frame(n / FPS).tobytes())
finally:
    proc.stdin.close()
assert proc.wait() == 0, "Video export failed."
subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(video), "-filter_complex", "fps=24,scale=640:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=256[p];[b][p]paletteuse=dither=sierra2_4a", "-loop", "0", str(OUT / "SSPO-tip-reveal.gif")], check=True)
frame(4.6).save(OUT / "SSPO-poster.png")
print("Exported MP4 and GIF; original silhouette and loop boundary checks passed.")
