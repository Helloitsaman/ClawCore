"""Original pixel-art accents drawn on a Tk canvas: a 5x7 bitmap font for
headings, a starfield, a city skyline, and a trophy. Decorative only: every
state shown here is also shown as plain text elsewhere."""

from __future__ import annotations

import random

NAVY = "#0b1026"
SURFACE = "#131a3a"
SURFACE2 = "#1b2452"
BORDER = "#2e3d82"
CYAN = "#3fd8ff"
BLUE = "#4a7dff"
YELLOW = "#ffd23f"
ORANGE = "#ff9a3c"
PINK = "#ff4f8b"
TEXT = "#eef2ff"
MUTED = "#a9b8e0"
DARK_TEXT = "#170f2e"

# 5x7 glyphs, one string per row, '#' = lit pixel
FONT = {
    "A": [" ### ", "#   #", "#   #", "#####", "#   #", "#   #", "#   #"],
    "B": ["#### ", "#   #", "#   #", "#### ", "#   #", "#   #", "#### "],
    "C": [" ### ", "#   #", "#    ", "#    ", "#    ", "#   #", " ### "],
    "D": ["#### ", "#   #", "#   #", "#   #", "#   #", "#   #", "#### "],
    "E": ["#####", "#    ", "#    ", "#### ", "#    ", "#    ", "#####"],
    "F": ["#####", "#    ", "#    ", "#### ", "#    ", "#    ", "#    "],
    "G": [" ### ", "#   #", "#    ", "# ###", "#   #", "#   #", " ####"],
    "H": ["#   #", "#   #", "#   #", "#####", "#   #", "#   #", "#   #"],
    "I": ["#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "#####"],
    "J": ["  ###", "   # ", "   # ", "   # ", "#  # ", "#  # ", " ##  "],
    "K": ["#   #", "#  # ", "# #  ", "##   ", "# #  ", "#  # ", "#   #"],
    "L": ["#    ", "#    ", "#    ", "#    ", "#    ", "#    ", "#####"],
    "M": ["#   #", "## ##", "# # #", "# # #", "#   #", "#   #", "#   #"],
    "N": ["#   #", "##  #", "# # #", "#  ##", "#   #", "#   #", "#   #"],
    "O": [" ### ", "#   #", "#   #", "#   #", "#   #", "#   #", " ### "],
    "P": ["#### ", "#   #", "#   #", "#### ", "#    ", "#    ", "#    "],
    "Q": [" ### ", "#   #", "#   #", "#   #", "# # #", "#  # ", " ## #"],
    "R": ["#### ", "#   #", "#   #", "#### ", "# #  ", "#  # ", "#   #"],
    "S": [" ####", "#    ", "#    ", " ### ", "    #", "    #", "#### "],
    "T": ["#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "  #  "],
    "U": ["#   #", "#   #", "#   #", "#   #", "#   #", "#   #", " ### "],
    "V": ["#   #", "#   #", "#   #", "#   #", "#   #", " # # ", "  #  "],
    "W": ["#   #", "#   #", "#   #", "# # #", "# # #", "## ##", "#   #"],
    "X": ["#   #", "#   #", " # # ", "  #  ", " # # ", "#   #", "#   #"],
    "Y": ["#   #", "#   #", " # # ", "  #  ", "  #  ", "  #  ", "  #  "],
    "Z": ["#####", "    #", "   # ", "  #  ", " #   ", "#    ", "#####"],
    "0": [" ### ", "#   #", "#  ##", "# # #", "##  #", "#   #", " ### "],
    "1": ["  #  ", " ##  ", "  #  ", "  #  ", "  #  ", "  #  ", " ### "],
    "2": [" ### ", "#   #", "    #", "   # ", "  #  ", " #   ", "#####"],
    "3": ["#####", "   # ", "  #  ", "   # ", "    #", "#   #", " ### "],
    "4": ["   # ", "  ## ", " # # ", "#  # ", "#####", "   # ", "   # "],
    "5": ["#####", "#    ", "#### ", "    #", "    #", "#   #", " ### "],
    "6": [" ### ", "#    ", "#    ", "#### ", "#   #", "#   #", " ### "],
    "7": ["#####", "    #", "   # ", "  #  ", " #   ", " #   ", " #   "],
    "8": [" ### ", "#   #", "#   #", " ### ", "#   #", "#   #", " ### "],
    "9": [" ### ", "#   #", "#   #", " ####", "    #", "    #", " ### "],
    "!": ["  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "     ", "  #  "],
    "?": [" ### ", "#   #", "    #", "   # ", "  #  ", "     ", "  #  "],
    ".": ["     ", "     ", "     ", "     ", "     ", "     ", "  #  "],
    ":": ["     ", "  #  ", "     ", "     ", "     ", "  #  ", "     "],
    "-": ["     ", "     ", "     ", "#####", "     ", "     ", "     "],
    "+": ["     ", "  #  ", "  #  ", "#####", "  #  ", "  #  ", "     "],
    "/": ["    #", "    #", "   # ", "  #  ", " #   ", "#    ", "#    "],
    " ": ["     "] * 7,
}


def text_width(text: str, px: int) -> int:
    return len(text) * 6 * px - px


def draw_text(c, x: int, y: int, text: str, px: int = 3, color: str = YELLOW, shadow: str | None = PINK, tag=""):
    """Chunky pixel lettering with an offset drop shadow, like an arcade title."""
    for layer, (dx, col) in enumerate([(px, shadow), (0, color)]):
        if col is None:
            continue
        cx = x + dx
        for ch in text.upper():
            for r, row in enumerate(FONT.get(ch, FONT["?"])):
                for col_i, bit in enumerate(row):
                    if bit == "#":
                        x0, y0 = cx + col_i * px, y + dx + r * px
                        c.create_rectangle(x0, y0, x0 + px, y0 + px, fill=col, outline="", tags=(tag, f"layer{layer}"))
            cx += 6 * px


def starfield(c, w: int, h: int, n: int = 40, seed: int = 7, tag="star") -> list[int]:
    rnd = random.Random(seed)
    ids = []
    for _ in range(n):
        x, y = rnd.randrange(w), rnd.randrange(int(h * 0.75))
        s = rnd.choice([2, 2, 2, 3])
        col = rnd.choice([TEXT, CYAN, CYAN, PINK, YELLOW])
        ids.append(c.create_rectangle(x, y, x + s, y + s, fill=col, outline="", tags=(tag,)))
    return ids


def skyline(c, w: int, h: int, px: int = 4, seed: int = 3) -> None:
    """Layered pixel city: a far blue row, a near dark row with lit windows."""
    rnd = random.Random(seed)
    c.create_rectangle(0, h - 10 * px, w, h, fill="#101a4a", outline="")
    for layer, (col, top, win) in enumerate([("#1e2f78", 18, None), ("#0d1433", 12, ORANGE)]):
        x = -rnd.randrange(4) * px
        while x < w:
            bw = rnd.randrange(4, 9) * px
            bh = rnd.randrange(4, top) * px
            c.create_rectangle(x, h - bh, x + bw, h, fill=col, outline="")
            if win:
                for wy in range(h - bh + 2 * px, h - px, 3 * px):
                    for wx in range(x + px, x + bw - px, 2 * px):
                        if rnd.random() < 0.18:
                            c.create_rectangle(wx, wy, wx + px, wy + px, fill=rnd.choice([win, CYAN, PINK]), outline="")
            x += bw + (rnd.randrange(0, 2) * px if layer else 0)
    c.create_rectangle(0, h - px, w, h, fill=ORANGE, outline="")


TROPHY = [
    "  ##########  ",
    "##YYYYYYYYYY##",
    "#Y#YYYCCYYY#Y#",
    "#Y#YYCCCCYY#Y#",
    " ##YYYCCYYY## ",
    "   #YYYYYY#   ",
    "    #YYYY#    ",
    "     #YY#     ",
    "     #YY#     ",
    "    ######    ",
    "   #BBBBBB#   ",
    "  ##########  ",
]


def trophy(c, x: int, y: int, px: int = 4, tag="trophy") -> None:
    colors = {"#": DARK_TEXT, "Y": YELLOW, "C": CYAN, "B": BLUE}
    for r, row in enumerate(TROPHY):
        for i, ch in enumerate(row):
            if ch in colors:
                c.create_rectangle(
                    x + i * px, y + r * px, x + (i + 1) * px, y + (r + 1) * px, fill=colors[ch], outline="", tags=(tag,)
                )


def qr(c, rows: list[str], size: int) -> None:
    """Draw QR modules dark-on-white with the standard 4-module quiet zone."""
    n = len(rows) + 8
    m = max(1, size // n)
    c.delete("all")
    c.create_rectangle(0, 0, n * m, n * m, fill="#ffffff", outline="")
    for y, row in enumerate(rows):
        for x, bit in enumerate(row):
            if bit == "1":
                x0, y0 = (x + 4) * m, (y + 4) * m
                c.create_rectangle(x0, y0, x0 + m, y0 + m, fill="#000000", outline="")
    c.configure(width=n * m, height=n * m)
