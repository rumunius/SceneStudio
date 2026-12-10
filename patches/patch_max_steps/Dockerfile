FROM streetartist/uestc-libero-controller:latest
RUN python -c "from pathlib import Path; \
p = Path('/runner/evaluation_adapters/libero_runner.py'); \
old = 'not 1 <= scene[\"max_steps\"] <= 2000'; \
new = 'scene[\"max_steps\"] < 1'; \
text = p.read_text(encoding='utf-8'); \
assert new in text or old in text, 'target pattern not found'; \
p.write_text(text.replace(old, new), encoding='utf-8') if old in text else None; \
print(f'Patched {p}: max_steps upper limit removed (or already patched)')"
