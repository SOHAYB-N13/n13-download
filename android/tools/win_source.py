import json, re, os
from pathlib import Path


def _decode_js_string(raw: str) -> str:
    # Decode a double-quoted JavaScript string body.  The Windows catalogs
    # contain a few valid-JS-but-not-valid-JSON escapes (for example a Windows
    # path written as D:\Downloads); JS treats an unknown escape as the escaped
    # character, so mirror that rather than rejecting the catalog.
    out = []
    i = 0
    end = len(raw)
    escapes = {
        '"': '"', '\\': '\\', '/': '/', 'b': '\b', 'f': '\f',
        'n': '\n', 'r': '\r', 't': '\t', 'v': '\v', '0': '\0',
    }
    while i < end:
        ch = raw[i]
        if ch != '\\':
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= end:
            out.append('\\')
            break
        esc = raw[i]
        if esc == 'u' and i + 4 < end:
            out.append(chr(int(raw[i + 1:i + 5], 16)))
            i += 5
        elif esc == 'x' and i + 2 < end:
            out.append(chr(int(raw[i + 1:i + 3], 16)))
            i += 3
        else:
            out.append(escapes.get(esc, esc))
            i += 1
    return ''.join(out)


def load_locales(i18n_js: Path):
    text = i18n_js.read_text(encoding='utf-8')
    start = text.index('locales: [')
    end = text.index('],', start)
    block = text[start:end]
    locales = []
    pattern = re.compile(
        r'\{\s*code:\s*"((?:\\.|[^"])*)",\s*native:\s*"((?:\\.|[^"])*)",\s*'
        r'english:\s*"((?:\\.|[^"])*)",\s*dir:\s*"((?:\\.|[^"])*)",\s*'
        r'group:\s*"((?:\\.|[^"])*)"\s*\}'
    )
    for m in pattern.finditer(block):
        locales.append({
            'code': _decode_js_string(m.group(1)),
            'native': _decode_js_string(m.group(2)),
            'english': _decode_js_string(m.group(3)),
            'dir': m.group(4),
            'group': m.group(5),
        })
    return locales


def _parse_object_block(block: str):
    values = {}
    # One key/value pair per line in the Windows catalogs.
    pattern = re.compile(r'^\s*"((?:\\.|[^"])*)"\s*:\s*"((?:\\.|[^"])*)"\s*,?\s*$')
    for line in block.splitlines():
        m = pattern.match(line)
        if m:
            key = _decode_js_string(m.group(1))
            value = _decode_js_string(m.group(2))
            values[key] = value
    return values


def load_dict(i18n_js: Path):
    text = i18n_js.read_text(encoding='utf-8')
    # Extract the two full catalogs embedded in i18n.js (en-US, fa-IR).
    result = {}
    dict_start = text.index('dict: {')
    for m in re.finditer(r'"((?:en|fa)-[A-Z]+)"\s*:\s*\{', text[dict_start:]):
        code = m.group(1)
        brace = text.index('{', dict_start + m.start())
        depth = 0
        i = brace
        in_str = False
        escaped = False
        while i < len(text):
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        result[code] = _parse_object_block(text[brace + 1:i])
                        break
            i += 1
    return result


def load_catalogs(i18n_dir: Path):
    result = {}
    for path in sorted(i18n_dir.glob('catalogs-*.js')):
        text = path.read_text(encoding='utf-8')
        for m in re.finditer(r'I18N\.registerLocale\(\s*"((?:\\.|[^"])*)"\s*,\s*\{', text):
            code = _decode_js_string(m.group(1))
            brace = text.index('{', m.start())
            depth = 0
            i = brace
            in_str = False
            escaped = False
            while i < len(text):
                ch = text[i]
                if in_str:
                    if escaped:
                        escaped = False
                    elif ch == '\\':
                        escaped = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == '{':
                        depth += 1
                    elif ch == '}':
                        depth -= 1
                        if depth == 0:
                            result[code] = _parse_object_block(text[brace + 1:i])
                            break
                i += 1
    return result


def load_windows_i18n(win_root: Path):
    js = win_root / 'ui' / 'frontend' / 'js'
    locales = load_locales(js / 'i18n.js')
    dictionaries = load_dict(js / 'i18n.js')
    dictionaries.update(load_catalogs(js / 'i18n'))
    return locales, dictionaries


def parse_color(value: str):
    value = value.strip()
    if value.startswith('#'):
        h = value[1:]
        if len(h) == 3:
            h = ''.join(c * 2 for c in h)
        if len(h) == 6:
            h += 'FF'
        if len(h) == 8:
            # CSS is #RRGGBBAA; Compose is #AARRGGBB
            return '0x' + h[6:8].upper() + h[0:6].upper()
    m = re.fullmatch(r'rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([0-9.]+)\s*)?\)', value)
    if m:
        r, g, b = (int(m.group(i)) for i in range(1, 4))
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        alpha = round(a * 255)
        return f'0x{alpha:02X}{r:02X}{g:02X}{b:02X}'
    raise ValueError('unsupported color ' + value)


def load_windows_themes(win_root: Path):
    css_path = win_root / 'ui' / 'frontend' / 'css' / 'themes.css'
    css = css_path.read_text(encoding='utf-8')
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    themes = {}
    for selectors, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
        ids = re.findall(r'\[data-theme="([^"]+)"\]', selectors)
        if ':root' in selectors:
            ids = ['crimson'] + ids
        tokens = {}
        for m in re.finditer(r'--([a-z0-9-]+)\s*:\s*([^;]+);', body):
            tokens[m.group(1)] = m.group(2).strip()
        if not tokens:
            continue
        for tid in ids:
            tid = {'dark': 'crimson', 'light': 'arctic'}.get(tid, tid)
            themes.setdefault(tid, {}).update(tokens)
    for tid, tokens in themes.items():
        for key in list(tokens):
            if key.startswith(('shadow-', 'glass-')) or key == 'overlay':
                if key == 'overlay':
                    tokens[key] = parse_color(tokens[key])
                else:
                    del tokens[key]
            else:
                tokens[key] = parse_color(tokens[key])
    return themes


if __name__ == '__main__':
    root = Path(r'H:\app\n13-download')
    locales, dictionaries = load_windows_i18n(root)
    themes = load_windows_themes(root)
    print('locales', len(locales))
    print('dicts', len(dictionaries))
    print('en keys', len(dictionaries['en-US']))
    print('fa keys', len(dictionaries['fa-IR']))
    print('themes', sorted(themes), [len(v) for v in themes.values()])
    print('sample', locales[1], dictionaries['fa-IR'].get('nav.downloads'))
    print('crimson bg', themes['crimson']['bg-app'], 'arctic bg', themes['arctic']['bg-app'])
