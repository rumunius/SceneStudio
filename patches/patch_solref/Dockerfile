FROM streetartist/uestc-libero-controller:latest
RUN python -c "from pathlib import Path; n = 0; \
[ (p.write_text(p.read_text(encoding='utf-8').replace('solref=\"0.001 1\"', 'solref=\"0.01 1\"'), encoding='utf-8'), globals().__setitem__('n', n + 1)) \
  for p in Path('/opt/LIBERO/libero/libero/assets').rglob('*.xml') if 'solref=\"0.001 1\"' in p.read_text(encoding='utf-8', errors='ignore') ]; \
print(f'Patched {n} LIBERO asset XML files: solref 0.001 1 -> 0.01 1')"
