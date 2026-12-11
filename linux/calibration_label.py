"""Feed-length calibration label, using the label's own bottom edge as the ruler.

Writes raw TSPL (no CUPS, so no feed stretch): rows are the printer's native
rows, 8 rows = 1 nominal mm. Near the bottom is a ladder: a line every nominal
mm from START_MM to END_MM, numbered. The page is deliberately longer than a
4x6 label, so the ladder runs off the bottom edge.

Read: the last number whose line is fully on the label = T (nominal mm of
usable print length, start offset included). A 6 in page then fits when the
PPD's vertical resolution is Y <= 4*T/3 dpi (6*Y/8 rows/mm-nominal = T).

    python3 calibration_label.py out.tspl [preview.png]
    then send out.tspl to the bridge on 127.0.0.1:9100
"""
import sys
from PIL import Image, ImageDraw, ImageFont

W = 816                 # 102 mm * 8, multiple of 8
START_MM, END_MM = 135, 158
H = END_MM * 8 + 8      # 1272 rows = 159 nominal mm

img = Image.new("1", (W, H), 1)   # 1 = white
d = ImageDraw.Draw(img)
big = ImageFont.load_default(size=56)
mid = ImageFont.load_default(size=32)
num = ImageFont.load_default(size=13)

d.rectangle([0, 0, W - 1, 3], fill=0)  # row 0: shows where printing starts
d.text((40, 60), "FEED CALIBRATION", font=big, fill=0)
d.text((40, 150), "Last number whose line is", font=mid, fill=0)
d.text((40, 195), "fully on this label = T", font=mid, fill=0)
d.text((40, 260), "(raw rows, no CUPS stretch)", font=mid, fill=0)
for x in range(0, W, 8 * 10):            # a cm comb across the top, for width
    d.line([(x, 4), (x, 30)], fill=0, width=2)

for mm in range(START_MM, END_MM + 1):
    y = mm * 8
    long = mm % 5 == 0
    # numbers alternate between two columns so 1 mm neighbours don't collide
    col_left = mm % 2 == 0
    xt = 60 if col_left else 460
    top = y - 1 if long else y                                # 5 mm lines are 3 rows, centred on mm*8
    d.rectangle([0, top, W - 1, y + (1 if long else 0)], fill=0)
    # the number sits ON its own line, in a gap cut into it (neighbours are in the other column)
    l, t, r, b = d.textbbox((0, 0), str(mm), font=num)
    tw, th = r - l, b - t
    d.rectangle([xt - 6, y - 7, xt + tw + 6, y + 7], fill=1)
    d.text((xt - l, y - t - th // 2), str(mm), font=num, fill=0)

data = img.tobytes()  # PIL "1": MSB leftmost, 1 = white, 0 = black == TSPL BITMAP clear-bit-black
job = (b"SIZE 102 mm,%d mm\r\nGAP 3 mm,0 mm\r\nDIRECTION 0,0\r\nCLS\r\n" % (H // 8)
       + b"BITMAP 0,0,%d,%d,1," % (W // 8, H) + data + b"\r\nPRINT 1,1\r\n")
open(sys.argv[1], "wb").write(job)
print(f"{sys.argv[1]}: {W}x{H} rows ({H/8:.0f} nominal mm), ladder {START_MM}-{END_MM} mm, {len(job)} B")
if len(sys.argv) > 2:
    img.convert("L").save(sys.argv[2])
