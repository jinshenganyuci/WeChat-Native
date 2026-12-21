"""Build two fixed, non-user samples for the Android share-sheet experiment."""
import hashlib
from pathlib import Path
from io import BytesIO
from PIL import Image, ImageDraw

def make_gif():
    frames = []
    for x, color in ((28, 2), (64, 3), (100, 4), (64, 3)):
        frame = Image.new('P', (128, 128), 0)
        frame.putpalette([0, 0, 0, 21, 40, 74, 80, 228, 196, 255, 203, 76, 255, 119, 120])
        draw = ImageDraw.Draw(frame)
        draw.rounded_rectangle((4, 20, 123, 107), radius=25, fill=1)
        draw.ellipse((x - 16, 48, x + 16, 80), fill=color)
        frames.append(frame)
    buffer = BytesIO()
    frames[0].save(buffer, format='GIF', save_all=True, append_images=frames[1:],
                   duration=[450, 320, 450, 320], loop=0, transparency=0, disposal=2, optimize=False)
    with Image.open(BytesIO(buffer.getvalue())) as sample:
        assert sample.n_frames == 4 and sample.info['loop'] == 0
        colors = []
        for i, pos in enumerate((28, 64, 100, 64)):
            sample.seek(i)
            colors.append(sample.convert('RGBA').getpixel((pos, 64)))
        assert len(set(colors)) == 3
    return buffer.getvalue()

if __name__ == '__main__':
    out = Path("android/app/src/debug/res/raw")
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (('orbit_m1.gif', make_gif()),
                       ('m1_check_3240.bin', b'Hermes M1 3240 filehelper fixture\n' + bytes(range(256))*24)):
        (out/name).write_bytes(data)
        print(name, len(data), hashlib.sha256(data).hexdigest())
