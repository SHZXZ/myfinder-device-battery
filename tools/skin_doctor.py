"""Offline quality doctor for community and built-in Schema v1.0-v1.3 desktop skins.

Runs the repository's strict security/schema validator on each skin JSON and then adds
readability and layout checks that the strict validator intentionally leaves to the renderer:

- Every `$token` reference must resolve in both the day and the night appearance.
- Static text colors should keep readable WCAG contrast against the surface they are drawn
  on (the canvas background, or the card/pill fill behind a device template text), checked
  separately for day and night. Semi-transparent surfaces are composited over a reference
  wallpaper (light for day, dark for night), so the ratios are an approximation.
- Canvas and device-template elements should stay inside the logical canvas / tile bounds.
- Supporter skins should be gated with `minTier`, and free skins should not demand one.

Usage:
    python -X utf8 -I -B tools/skin_doctor.py path/to/my-skin.json
    python -X utf8 -I -B tools/skin_doctor.py --builtin
    python -X utf8 -I -B tools/skin_doctor.py --strict --json path/to/my-skin.json

Exit codes: 0 = clean (or warnings only without --strict), 1 = errors (or warnings with
--strict), 2 = usage error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import validate_community_contributions as vcc  # noqa: E402

BUILTIN_SKINS_DIR = vcc.BUILTIN_SKINS_DIR
SKIN_SCHEMA_FILE = vcc.SKIN_SCHEMA_FILE

# Reference wallpaper used when a surface is (partly) transparent.
_DAY_WALLPAPER = (245, 246, 248)
_NIGHT_WALLPAPER = (16, 18, 22)

_SEMANTIC_TEXT_KEYWORDS = frozenset({"auto", "level", "charging", "low"})
_SKIP_BOUNDS_TYPES = frozenset({"haze", "line"})

_HIGH_CONTRAST_RATIO = 4.5
_LARGE_CONTRAST_RATIO = 3.0


def parse_hex_color(value: Any) -> tuple[int, int, int, int] | None:
    """Parse '#RRGGBB' / '#RRGGBBAA' into (r, g, b, a); None when not a hex color."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not vcc.HEX_COLOR_RE.match(s):
        return None
    hex_part = s[1:]
    r = int(hex_part[0:2], 16)
    g = int(hex_part[2:4], 16)
    b = int(hex_part[4:6], 16)
    a = int(hex_part[6:8], 16) if len(hex_part) == 8 else 255
    return (r, g, b, a)


def composite_over(fg: tuple[int, int, int, int], bg: tuple[int, int, int]) -> tuple[int, int, int]:
    """Alpha-composite an RGBA color over an opaque RGB backdrop."""
    a = max(0, min(255, fg[3])) / 255.0
    return (
        int(round(fg[0] * a + bg[0] * (1.0 - a))),
        int(round(fg[1] * a + bg[1] * (1.0 - a))),
        int(round(fg[2] * a + bg[2] * (1.0 - a))),
    )


def relative_luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2])


def contrast_ratio(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la = relative_luminance(a)
    lb = relative_luminance(b)
    lighter, darker = max(la, lb), min(la, lb)
    return (lighter + 0.05) / (darker + 0.05)


def _appearance_seeds(data: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Return merged token tables for the day and night appearances."""
    v13 = data.get("schemaVersion") == "1.3"
    base = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    if not v13:
        merged = {str(k): str(v) for k, v in base.items()}
        return {"day": dict(merged), "night": dict(merged)}
    light = data.get("lightTokens") if isinstance(data.get("lightTokens"), dict) else {}
    dark = data.get("darkTokens") if isinstance(data.get("darkTokens"), dict) else {}
    day = {str(k): str(v) for k, v in base.items()}
    day.update({str(k): str(v) for k, v in light.items()})
    night = {str(k): str(v) for k, v in base.items()}
    night.update({str(k): str(v) for k, v in dark.items()})
    return {"day": day, "night": night}


def resolve_color(value: Any, tokens: dict[str, str], depth: int = 0) -> tuple[int, int, int, int] | None:
    """Resolve a skin color string (hex, transparent, $token) to RGBA; None if semantic/unknown."""
    if depth > 8 or not isinstance(value, str):
        return None
    s = value.strip()
    if s.lower() == "transparent":
        return (0, 0, 0, 0)
    if s in _SEMANTIC_TEXT_KEYWORDS:
        return None
    rgba = parse_hex_color(s)
    if rgba is not None:
        return rgba
    m = vcc.TOKEN_REF_RE.match(s)
    if m:
        name = m.group(1)
        if name in tokens:
            return resolve_color(tokens[name], tokens, depth + 1)
    return None


def _collect_token_refs(node: Any, where: str, out: list[tuple[str, str]]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if where == "" and k in ("tokens", "lightTokens", "darkTokens"):
                continue
            _collect_token_refs(v, f"{where}.{k}" if where else str(k), out)
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _collect_token_refs(item, f"{where}[{idx}]", out)
    elif isinstance(node, str):
        m = vcc.TOKEN_REF_RE.match(node.strip())
        if m:
            out.append((m.group(1), where))


def _element_rect(elem: dict[str, Any], width: float, height: float) -> tuple[float, float, float, float]:
    """Left/top/width/height of an element inside its coordinate space (anchor-aware)."""
    x = float(elem.get("x", 0) or 0)
    y = float(elem.get("y", 0) or 0)
    w = float(elem.get("width", 0) or 0)
    h = float(elem.get("height", 0) or 0)
    anchor = str(elem.get("anchor") or "").lower()
    left = width - x - w if anchor.endswith("right") else x
    top = height - y - h if anchor.startswith("bottom") else y
    return left, top, w, h


def _logical_size(data: dict[str, Any]) -> tuple[float, float]:
    """Mirror SkinRenderer.ComputeLogicalSize at the maximum device count."""
    canvas = data.get("canvas") if isinstance(data.get("canvas"), dict) else {}
    layout = data.get("layout") if isinstance(data.get("layout"), dict) else {}
    pad = max(0, int(canvas.get("padding", 10) or 0))
    gap = max(0, int(layout.get("gap", 10) or 0))
    item_w = max(24, int(layout.get("itemWidth", 108) or 108))
    item_h = max(18, int(layout.get("itemHeight", 36) or 36))
    header_h = max(0, min(240, int(layout.get("headerHeight", 0) or 0)))
    footer_h = max(0, int(layout.get("footerHeight", 0) or 0))
    max_devices = max(1, min(8, int(layout.get("maxDevices", 4) or 4)))
    mode = str(layout.get("mode") or "horizontal").lower()
    canvas_w = max(0, int(canvas.get("width", 0) or 0))
    canvas_h = max(0, int(canvas.get("height", 0) or 0))
    if mode == "absolute":
        return float(max(32, canvas_w)), float(max(20, canvas_h))
    if mode == "vertical":
        content_w = item_w
        content_h = max_devices * item_h + (max_devices - 1) * gap
    elif mode == "grid":
        cols = max(1, min(int(layout.get("columns", 2) or 2), max_devices))
        rows = (max_devices + cols - 1) // cols
        content_w = cols * item_w + (cols - 1) * gap
        content_h = rows * item_h + (rows - 1) * gap
    else:
        content_w = max_devices * item_w + (max_devices - 1) * gap
        content_h = item_h
    w = max(canvas_w, content_w + pad * 2)
    h = max(canvas_h, header_h + content_h + footer_h + pad * 2)
    return float(max(48, w)), float(max(24, h))


def _backdrop_for(
    text_elem: dict[str, Any],
    siblings: list[Any],
    space_w: float,
    space_h: float,
    tokens: dict[str, str],
    canvas_candidates: list[tuple[int, int, int]],
    wallpaper: tuple[int, int, int],
) -> list[tuple[int, int, int]]:
    """Background candidates behind a text element: enclosing card/pill fills, else canvas."""
    if siblings:
        tl, tt, tw, th = _element_rect(text_elem, space_w, space_h)
        cx, cy = tl + tw / 2.0, tt + th / 2.0
        chosen: tuple[int, int, int, int] | None = None
        for sib in siblings:
            if sib is text_elem:
                break
            if not isinstance(sib, dict):
                continue
            if sib.get("type") not in ("rect", "pill"):
                continue
            fill = resolve_color(sib.get("fill"), tokens)
            if fill is None or fill[3] == 0:
                continue
            sl, st, sw, sh = _element_rect(sib, space_w, space_h)
            if cx < sl or cx > sl + sw or cy < st or cy > st + sh:
                continue
            radius = float(sib.get("cornerRadius", 0) or 0)
            if radius > 0 and sw > 0 and sh > 0:
                dx = min(cx - sl, sl + sw - cx)
                dy = min(cy - st, st + sh - cy)
                if dx < radius and dy < radius:
                    off = radius - dx
                    off2 = radius - dy
                    if off * off + off2 * off2 > radius * radius:
                        continue
            chosen = fill
        if chosen is not None:
            return [composite_over(chosen, bg) for bg in canvas_candidates]
    return list(canvas_candidates)


def _canvas_candidates(
    canvas: dict[str, Any], tokens: dict[str, str], wallpaper: tuple[int, int, int]
) -> list[tuple[int, int, int]]:
    raw = canvas.get("background")
    start = resolve_color(raw, tokens)
    if start is None:
        return []
    out: list[tuple[int, int, int]] = [composite_over(start, wallpaper)]
    end = resolve_color(canvas.get("backgroundEnd"), tokens)
    if end is not None:
        blended = composite_over(end, wallpaper)
        if blended != out[0]:
            out.append(blended)
    return out


def _is_large_text(elem: dict[str, Any]) -> bool:
    size = elem.get("fontSize", 12)
    try:
        size = float(size)
    except (TypeError, ValueError):
        size = 12.0
    if size <= 0:
        return False
    return size >= 18.0 or (bool(elem.get("bold")) and size >= 14.0)


def lint_document(data: Any, rel: str) -> dict[str, Any]:
    """Validate and lint one skin document. Returns {'id', 'errors', 'warnings'}."""
    skin_id, errors = vcc.validate_skin_document(data, rel)
    warnings: list[str] = []
    result = {"file": rel, "id": skin_id, "errors": list(errors), "warnings": warnings}
    if not isinstance(data, dict) or errors:
        # Structural problems make semantic checks noisy; stop here.
        return result

    appearances = _appearance_seeds(data)

    # 1. Token references must resolve in both day and night.
    refs: list[tuple[str, str]] = []
    _collect_token_refs(data, "", refs)
    reported: set[tuple[str, str]] = set()
    for name, where in refs:
        for tone in ("day", "night"):
            if name in appearances[tone] and resolve_color(appearances[tone][name], appearances[tone]) is not None:
                continue
            key = (name, tone)
            if key in reported:
                continue
            reported.add(key)
            if name not in appearances[tone] and name not in vcc.SKIN_V13_TOKEN_KEYS:
                warnings.append(f"{rel}: '{where}' references ${name}, which is not defined for the {tone} appearance")
            elif resolve_color(appearances[tone].get(name, ""), appearances[tone]) is None:
                warnings.append(f"{rel}: token ${name} referenced at '{where}' does not resolve to a color in the {tone} appearance")

    canvas = data.get("canvas") if isinstance(data.get("canvas"), dict) else {}
    layout = data.get("layout") if isinstance(data.get("layout"), dict) else {}
    item_w = float(layout.get("itemWidth", 108) or 108)
    item_h = float(layout.get("itemHeight", 36) or 36)
    logical_w, logical_h = _logical_size(data)

    # 2. Bounds checks and contrast checks per appearance.
    for tone, wallpaper in (("day", _DAY_WALLPAPER), ("night", _NIGHT_WALLPAPER)):
        tokens = appearances[tone]
        canvas_bgs = _canvas_candidates(canvas, tokens, wallpaper)
        for arr_key, space_w, space_h in (("elements", logical_w, logical_h), ("deviceTemplate", item_w, item_h)):
            arr = data.get(arr_key)
            if not isinstance(arr, list):
                continue
            for idx, elem in enumerate(arr):
                if not isinstance(elem, dict):
                    continue
                etype = str(elem.get("type") or "")
                if etype in _SKIP_BOUNDS_TYPES:
                    continue
                where = f"{arr_key}[{idx}]"
                left, top, w, h = _element_rect(elem, space_w, space_h)
                if left < -2.0 or left + w > space_w + 3.0 or top < -2.0 or top + h > space_h + 3.0:
                    warnings.append(
                        f"{rel}: {where} ({etype}) leaves its {int(space_w)}x{int(space_h)} "
                        f"{'tile' if arr_key == 'deviceTemplate' else 'canvas'} bounds "
                        f"(x={left:.1f}, y={top:.1f}, r={left + w:.1f}, b={top + h:.1f})"
                    )
                if etype != "text":
                    continue
                color = elem.get("color")
                rgba = resolve_color(color, tokens)
                if rgba is None:
                    continue
                opacity = elem.get("opacity", 1)
                if isinstance(opacity, (int, float)) and 0 <= opacity < 1:
                    rgba = (rgba[0], rgba[1], rgba[2], int(round(rgba[3] * opacity)))
                if not canvas_bgs and arr_key == "elements":
                    continue
                bgs = _backdrop_for(elem, arr, space_w, space_h, tokens, canvas_bgs, wallpaper)
                if not bgs:
                    bgs = [wallpaper]
                fg = composite_over(rgba, bgs[0])
                ratio = min(contrast_ratio(fg, bg) for bg in bgs)
                needed = _LARGE_CONTRAST_RATIO if _is_large_text(elem) else _HIGH_CONTRAST_RATIO
                if ratio + 1e-6 < needed:
                    warnings.append(
                        f"{rel}: {where} text color {color!r} has contrast {ratio:.2f}:1 in the {tone} "
                        f"appearance (needs >= {needed}:1)"
                    )

    # 3. Tier filename convention (mirrors SkinPluginLauncher.DefaultMinTierFor).
    min_tier = str(data.get("minTier") or "free")
    if rel.lower().startswith("supporter-") and min_tier == "free":
        warnings.append(f"{rel}: supporter-*.json skin should declare minTier above 'free'")
    if not rel.lower().startswith("supporter-") and min_tier != "free":
        warnings.append(f"{rel}: free skin filename should not declare minTier '{min_tier}' without a supporter- prefix")

    # 4. Day/night token blocks: if one exists the other should too, so both themes stay in step.
    if data.get("schemaVersion") == "1.3":
        has_light = isinstance(data.get("lightTokens"), dict) and bool(data.get("lightTokens"))
        has_dark = isinstance(data.get("darkTokens"), dict) and bool(data.get("darkTokens"))
        if has_light != has_dark:
            warnings.append(f"{rel}: only one of lightTokens/darkTokens is defined; define both for day/night skins")

    return result


def lint_file(path: Path) -> dict[str, Any]:
    data, load_errors = vcc._load_json_strict(path)
    if load_errors:
        return {"file": path.name, "id": None, "errors": list(load_errors), "warnings": []}
    return lint_document(data, path.name)


def collect_skin_files(paths: list[Path], builtin: bool) -> list[Path]:
    files: list[Path] = []
    if builtin:
        files.extend(sorted(p for p in BUILTIN_SKINS_DIR.glob("*.json") if p.name != SKIN_SCHEMA_FILE))
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(f for f in p.glob("*.json") if f.name != SKIN_SCHEMA_FILE))
        else:
            files.append(p)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", type=Path, help="Skin JSON files or folders to doctor.")
    parser.add_argument("--builtin", action="store_true", help="Include the built-in skins shipped with the plugin.")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as failures (exit code 1).")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON.")
    args = parser.parse_args(argv)

    files = collect_skin_files(args.paths, args.builtin)
    if not files:
        parser.print_usage(sys.stderr)
        print("skin_doctor: no skin JSON files given (pass paths or --builtin)", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    seen_ids: dict[str, str] = {}
    for path in files:
        if not path.is_file():
            results.append({"file": str(path), "id": None, "errors": [f"{path}: file not found"], "warnings": []})
            continue
        res = lint_file(path)
        skin_id = res.get("id")
        if skin_id:
            if skin_id in seen_ids:
                res["errors"].append(f"{res['file']}: duplicate skin id '{skin_id}' (also in {seen_ids[skin_id]})")
            else:
                seen_ids[skin_id] = res["file"]
        results.append(res)

    total_errors = sum(len(r["errors"]) for r in results)
    total_warnings = sum(len(r["warnings"]) for r in results)

    if args.json:
        print(
            json.dumps(
                {
                    "files": results,
                    "errors": total_errors,
                    "warnings": total_warnings,
                    "ok": total_errors == 0 and (not args.strict or total_warnings == 0),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for res in results:
            status = "FAIL" if res["errors"] else ("WARN" if res["warnings"] else "OK")
            print(f"[{status}] {res['file']} (errors={len(res['errors'])}, warnings={len(res['warnings'])})")
            for line in res["errors"]:
                print(f"  ERROR: {line}")
            for line in res["warnings"]:
                print(f"  WARN:  {line}")
        print(f"skin_doctor: {len(results)} skin(s), {total_errors} error(s), {total_warnings} warning(s)")

    if total_errors > 0:
        return 1
    if args.strict and total_warnings > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
