import subprocess
from pathlib import Path

import numpy as np

WORD = (304, 293, 468, 350)


def tiny_media(directory, name='screen.mp4', audio=True, color='blue', channels=1, seconds=3, size='32x32'):
    path = Path(directory) / name
    command = ['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'color=c={color}:s={size}:r=30:d={seconds}']
    if audio:
        command += ['-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=16000:duration={seconds}']
    command += ['-c:v', 'libx264', '-pix_fmt', 'yuv420p']
    if audio:
        command += ['-c:a', 'aac', '-ac', str(channels), '-shortest']
    subprocess.run([*command, str(path)], check=True, stdout=subprocess.DEVNULL)
    return str(path)


def text_page(ink, paper, pitch=71):
    page = np.full((900, 1600), paper, np.uint8)
    for line in range(8):
        for letter in range(30):
            x, y = 100 + letter // 5 * 204 + letter % 5 * 34, 80 + line * pitch
            top = y + 12 * (letter % 2)
            page[top:top + 45, x:x + 28] = ink
            page[top + 6:top + 39, x + 6:x + 22] = paper
    return page
