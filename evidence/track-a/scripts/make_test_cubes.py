from pathlib import Path

def write_cube(path, title, tag, fn, n=9, truncate=False):
    lines = [f'#LUMIXPHOTOSTYLE {tag}', f'TITLE "{title}"', f'LUT_3D_SIZE {n}',
             'DOMAIN_MIN 0.0 0.0 0.0', 'DOMAIN_MAX 1.0 1.0 1.0']
    for b in range(n):
        for g in range(n):
            for r in range(n):
                R, G, B = fn(r/(n-1), g/(n-1), b/(n-1))
                lines.append(f'{R:.6f} {G:.6f} {B:.6f}')
    text = '\n'.join(lines) + '\n'
    if truncate:
        text = text[:len(text)//2]
    Path(path).write_text(text, encoding='ascii')

d = Path(r'E:\S5M2\lumen-plus\evidence\track-a\artifacts\cubes')
d.mkdir(parents=True, exist_ok=True)
write_cube(d/'IDENT.CUBE', 'Identity Test', 'STD', lambda r,g,b: (r,g,b))
write_cube(d/'SWAPRB.CUBE', 'Channel Swap RB', 'LNEO', lambda r,g,b: (b,g,r))
write_cube(d/'BROKEN.CUBE', 'Broken Half', 'STD', lambda r,g,b: (b,r,g), truncate=True)
for p in sorted(d.iterdir()):
    print(p.name, p.stat().st_size)
