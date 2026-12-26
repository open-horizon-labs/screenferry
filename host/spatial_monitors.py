"""Translate the headset layout into runtime positions for this session's outputs."""

import math
import re
import time

import spatial_topology


_Rect = tuple[int, int, int, int]
_Mode = ('id', 'width', 'height', 'scale', 'transform', 'refreshRate')


def _rect(m) -> _Rect:
    # Hyprland reports mode pixels but positions outputs in rounded logical pixels.
    w, h, scale = m['width'], m['height'], m['scale']
    if m['transform'] % 2:
        w, h = h, w
    if not math.isfinite(scale) or scale <= 0 or w <= 0 or h <= 0:
        raise RuntimeError('A display has no usable size.')
    return m['x'], m['y'], math.floor(w / scale + .5), math.floor(h / scale + .5)


def _active(monitors):
    active = {}
    for m in monitors:
        if m.get('disabled'):
            continue
        if m['name'] in active:
            raise RuntimeError('Two displays have the same name.')
        active[m['name']] = m
    return active


def _layout(active, outputs):
    try:
        return {i: _rect(active[name]) for i, name in outputs.items()}
    except KeyError as e:
        raise RuntimeError('A spatial display is missing.') from e


def read_layout(monitors, outputs: dict[int, str]) -> dict[int, _Rect]:
    return _layout(_active(monitors), outputs)


def _check_target(current, target, blocked):
    if (target.keys() != current.keys() or target[0] != current[0] or
            any(type(i) is not int or rect[2:] != current[i][2:] or
                any(type(v) is not int for v in rect) for i, rect in target.items())):
        raise RuntimeError('The arrangement must only move open spatial apps.')
    occupied = list(blocked)
    for rect in target.values():
        x, y, w, h = rect
        if any(x < a + u and a < x + w and y < b + v and b < y + h for a, b, u, v in occupied):
            raise RuntimeError('The requested arrangement would overlap another display.')
        occupied.append(rect)


def _apply(hypr, before, positions, *, restoring=False):
    # Validate all destinations before issuing any rules. During rollback recover
    # surviving outputs even if a sibling disappeared; never touch a replacement.
    guards, rules = [], []
    for name, (x, y) in positions.items():
        m = before[name]
        lookup = f'm=hl.get_monitor("{name}")'
        same = f'm and m.id=={m["id"]}'
        rule = f'hl.monitor({{output="{name}",position="{x}x{y}"}})'
        if restoring:
            rules.append(f'{lookup}\nif {same} then {rule} end')
        else:
            guards.append(f'{lookup}\nassert({same} and m.x=={m["x"]} and m.y=={m["y"]})')
            rules.append(rule)
    # All position-only overrides in one event-loop turn, including swaps.
    hypr._eval('\n'.join(['local m', *guards, *rules]))

    # An OK reply acknowledges the rules, not the resulting monitor layout.
    until = time.monotonic() + .25
    while True:
        actual = _active(hypr._json('j/monitors'))
        if actual.keys() != before.keys() or any(
                actual[name][key] != m[key] for name, m in before.items() for key in _Mode):
            raise RuntimeError('The displays changed during arrangement.')
        if all((m['x'], m['y']) == positions.get(name, (before[name]['x'], before[name]['y']))
               for name, m in actual.items()):
            return actual
        if time.monotonic() >= until:
            raise RuntimeError('Hyprland rejected the requested display positions.')
        time.sleep(.01)


def _cursor(hypr, before, positions):
    for name, (x, y) in positions.items():
        if not before[name].get('focused'):
            continue
        pos = hypr._json('j/cursorpos')
        px, py = pos['x'], pos['y']
        left, top, w, h = _rect(before[name])
        if left <= px < left + w and top <= py < top + h:
            return name, px, py, x + px - left, y + py - top
    return None


def _follow_cursor(hypr, actual, cursor):
    name, px, py, x, y = cursor
    if not actual[name].get('focused'):
        return
    # Recheck focus, destination and movement together. Never refocus an app or
    # pull the pointer back after the user (or compositor) already moved it.
    hypr._eval(f'''
local p=hl.get_cursor_pos()
local m=hl.get_monitor_at({x},{y})
local w=hl.get_active_window()
if m and m.focused and m.id=={actual[name]['id']} and w and w.monitor and w.monitor.id==m.id
   and p and math.abs(p.x-({px}))<1 and math.abs(p.y-({py}))<1 then
    hl.dispatch(hl.dsp.cursor.move({{x={x},y={y}}}))
end''')


def arrange(hypr, outputs: dict[int, str], centers: dict[int, tuple[int, int]]) -> dict[int, _Rect]:
    primary = outputs.get(0)
    fleet = getattr(hypr, 'fleet', False) is True
    if (primary != hypr.primary or not isinstance(primary, str) or
            not re.fullmatch(rf'SCREENFERRY-IPAD-[0-9a-f]{{{16 if fleet else 8}}}', primary) or
            any(type(i) is not int or not 0 <= i <= 65535 or
                (i and name != f'SCREENFERRY-APP-{primary[-8:]}-{i}') for i, name in outputs.items())):
        raise RuntimeError('These displays do not belong to this spatial session.')
    if centers.keys() - {0} != outputs.keys() - {0}:
        raise RuntimeError('The open spatial apps changed. Measure their positions again.')

    before = _active(hypr._json('j/monitors'))
    current = _layout(before, outputs)
    blocked = [_rect(m) for name, m in before.items() if name not in outputs.values()]
    target = spatial_topology.plan(current, centers, blocked)
    _check_target(current, target, blocked)
    moves = {outputs[i]: rect[:2] for i, rect in target.items() if rect != current[i]}
    if not moves:
        return current

    cursor = None if fleet else _cursor(hypr, before, moves)
    try:
        actual = _apply(hypr, before, moves)
    except RuntimeError:
        original = {name: (before[name]['x'], before[name]['y']) for name in moves}
        try:
            _apply(hypr, before, original, restoring=True)
        except RuntimeError as e:
            raise RuntimeError('Hyprland could not confirm the previous display arrangement was restored.') from e
        raise
    if cursor:
        _follow_cursor(hypr, actual, cursor)
    return _layout(actual, outputs)
