# ---------------------------------------------------------------------------
# Key sequences typed on the keyboard of the target
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# Key sequences are text where special keys are named between angle
# brackets ("<esc>", "<f2>", "<pgdn>") and may be combined with modifiers
# ("<ctrl-alt-f2>", "<ctrl-c>"). send_keys() types them on a keyboard
# driver (mtda.keyboard.controller.KeyboardController), vt_to_tokens()
# converts the input of a terminal (VT escape sequences) to such
# sequences.

# methods of KeyboardController for named keys
NAMED_KEYS = {
    'backspace': 'backspace',
    'capslock': 'capsLock',
    'enter': 'enter',
    'tab': 'tab',
    'esc': 'esc',
    'f1': 'f1',
    'f2': 'f2',
    'f3': 'f3',
    'f4': 'f4',
    'f5': 'f5',
    'f6': 'f6',
    'f7': 'f7',
    'f8': 'f8',
    'f9': 'f9',
    'f10': 'f10',
    'f11': 'f11',
    'f12': 'f12',
    'left': 'left',
    'right': 'right',
    'up': 'up',
    'down': 'down',
    'pgup': 'pgup',
    'pgdn': 'pgdn',
    'home': 'home',
    'end': 'end',
    'delete': 'delete',
}

MODIFIERS = ('ctrl', 'shift', 'alt', 'meta')


def special_key(keyboard, token):
    """Keyboard method for a special key token such as <esc> or <f1>, None
    if token is not one."""
    if token.startswith('<') and token.endswith('>'):
        name = NAMED_KEYS.get(token[1:-1])
        if name is not None:
            return getattr(keyboard, name)
    return None


def parse_combo(keyboard, token):
    """Parse a modifier+key combo token such as <ctrl-x> or <alt-shift-f4>.

    Returns (fn, ctrl, shift, alt, meta) where fn is a callable that
    accepts (repeat, ctrl, shift, alt, meta), or None when the token is
    not a recognised combo.
    """
    # Strip surrounding angle brackets: '<ctrl-x>' -> 'ctrl-x'
    parts = token[1:-1].lower().split('-')

    consumed = 0
    for part in parts:
        if part not in MODIFIERS:
            break
        consumed += 1

    # At least one modifier must be present and a key must follow
    if consumed == 0 or consumed >= len(parts):
        return None

    modifiers = parts[:consumed]
    ctrl, shift, alt, meta = (m in modifiers for m in MODIFIERS)

    # Rejoin any remaining parts in case key name contains '-' (e.g. f10)
    key_name = '-'.join(parts[consumed:])

    # Map named keys to their keyboard method
    if key_name in NAMED_KEYS:
        fn = getattr(keyboard, NAMED_KEYS[key_name])
        return (fn, ctrl, shift, alt, meta)

    # Single character keys (a-z, 0-9, punctuation)
    if len(key_name) == 1:
        def fn(repeat=1, ctrl=ctrl, shift=shift, alt=alt, meta=meta,
               _k=key_name):
            return keyboard.press(_k, repeat, ctrl, shift, alt, meta)
        return (fn, ctrl, shift, alt, meta)

    return None


def tokens(what):
    """The tokens of a key sequence: special keys and combos ("<esc>",
    "<ctrl-x>") and characters (unknown "<...>" sequences are typed as
    characters)."""
    result = []
    while what != "":
        if what.startswith('<') and '>' in what:
            token = what.split('>')[0] + '>'
            name = token[1:-1]
            if name in NAMED_KEYS or (
                    '-' in name and name.split('-')[0].lower() in MODIFIERS):
                result.append(token)
                what = what[len(token):]
                continue
        result.append(what[0])
        what = what[1:]
    return result


def send_keys(keyboard, what):
    """Type the key sequence what on keyboard."""
    while what != "":
        # check for special/combo keys such as <esc> or <ctrl-x>
        if what.startswith('<') and '>' in what:
            key = what.split('>')[0] + '>'
            # try modifier combo first (e.g. <ctrl-x>, <alt-shift-f4>)
            combo = parse_combo(keyboard, key)
            if combo is not None:
                fn, ctrl, shift, alt, meta = combo
                what = what[len(key):]
                fn(1, ctrl, shift, alt, meta)
                continue
            # fall back to plain special key (e.g. <esc>, <f1>)
            fn = special_key(keyboard, key)
            if fn is not None:
                what = what[len(key):]
                fn()
                continue
        key = what[0]
        what = what[1:]
        keyboard.write(key)


def press_key(keyboard, key, repeat=1, ctrl=False, shift=False, alt=False,
              meta=False):
    """Press key (a character or a special key such as <esc>) repeat
    times."""
    fn = special_key(keyboard, key)
    if fn is not None:
        return fn(repeat, ctrl, shift, alt, meta)
    return keyboard.press(key, repeat, ctrl, shift, alt, meta)


# VT input sequences of the special keys
VT_KEYS = {
    b'\x1b[A': '<up>', b'\x1b[B': '<down>',
    b'\x1b[C': '<right>', b'\x1b[D': '<left>',
    b'\x1bOA': '<up>', b'\x1bOB': '<down>',
    b'\x1bOC': '<right>', b'\x1bOD': '<left>',
    b'\x1bOP': '<f1>', b'\x1bOQ': '<f2>', b'\x1bOR': '<f3>',
    b'\x1bOS': '<f4>',
    b'\x1b[11~': '<f1>', b'\x1b[12~': '<f2>', b'\x1b[13~': '<f3>',
    b'\x1b[14~': '<f4>',
    b'\x1b[15~': '<f5>', b'\x1b[17~': '<f6>', b'\x1b[18~': '<f7>',
    b'\x1b[19~': '<f8>', b'\x1b[20~': '<f9>', b'\x1b[21~': '<f10>',
    b'\x1b[23~': '<f11>', b'\x1b[24~': '<f12>',
    b'\x1b[5~': '<pgup>', b'\x1b[6~': '<pgdn>',
    b'\x1b[3~': '<delete>',
    b'\x1b[H': '<home>', b'\x1b[1~': '<home>', b'\x1bOH': '<home>',
    b'\x1b[F': '<end>', b'\x1b[4~': '<end>', b'\x1bOF': '<end>',
}
VT_CONTROLS = {
    b'\r': '<enter>', b'\n': '<enter>', b'\t': '<tab>',
    b'\x7f': '<backspace>', b'\x08': '<backspace>',
}


def vt_to_tokens(data):
    """Key sequence (see send_keys()) of the input of a terminal: VT
    escape sequences of special keys are named, an escape not starting a
    known sequence is <esc>, "<" is typed as <shift-,> so it is not read
    as a token. "\\r\\n" is a single <enter>."""
    if isinstance(data, str):
        data = data.encode('utf-8')
    result = []
    i = 0
    while i < len(data):
        if data[i:i + 1] == b'\x1b':
            match = None
            for seq in VT_KEYS:
                if data.startswith(seq, i) and (match is None or
                                                len(seq) > len(match)):
                    match = seq
            if match is not None:
                result.append(VT_KEYS[match])
                i += len(match)
            else:
                result.append('<esc>')
                i += 1
            continue
        if data[i:i + 2] == b'\r\n':
            result.append('<enter>')
            i += 2
            continue
        byte = data[i:i + 1]
        if byte in VT_CONTROLS:
            result.append(VT_CONTROLS[byte])
        elif 1 <= data[i] <= 26:
            # ctrl-a .. ctrl-z
            result.append(f'<ctrl-{chr(data[i] + 96)}>')
        elif data[i] >= 0x80:
            # UTF-8 characters
            end = i + 1
            while end < len(data) and 0x80 <= data[end] < 0xc0:
                end += 1
            result.append(data[i:end].decode('utf-8', 'replace'))
            i = end
            continue
        elif byte == b'<':
            result.append('<shift-,>')
        elif data[i] >= 0x20:
            result.append(byte.decode('ascii'))
        i += 1
    return ''.join(result)
