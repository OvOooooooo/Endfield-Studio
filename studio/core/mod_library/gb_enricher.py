"""GameBanana metadata enrichment, EN/CN hotkey extraction, gallery download,
and local browser / IDM download watcher for Endfield Studio.

Integrates the GBModPacker workflow directly into Endfield Studio's Mod Library:
- Parse any GameBanana URL or numeric Mod ID and fetch full API v13 detail.
- Extract structured EN/CN hotkeys and plain-text description from HTML.
- Download cover + full official screenshot gallery into ``_gb_meta/`` and
  persist metadata into both ``_gb_meta/mod-meta.json`` and Studio's unified
  ``library-meta.json`` ledger.
- Launch the user's own default browser (or IDM / built-in HTTP) to download
  the archive, watch the local Downloads folder until the file lands cleanly,
  deploy into the target ecosystem (EFF / EFMI / BEM), and auto-fill cover,
  gallery, website URL, and hotkeys.
"""
from __future__ import annotations

from datetime import datetime
import html
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

from studio.core.mod_library.meta_store import record_mod_import, update_mod_meta
from studio.version import APP_VERSION, GITHUB_REPO, PACKAGE_NAME

if TYPE_CHECKING:
    from studio.server.context import ServerContext

GB_API_BASE = 'https://gamebanana.com/apiv13'
USER_AGENT = f'{PACKAGE_NAME}/{APP_VERSION} (+https://github.com/{GITHUB_REPO})'
MAX_GALLERY_IMAGES = 12

_MOD_URL_RE = re.compile(
    r'(?:https?://)?(?:www\.)?gamebanana\.com/mods/([1-9]\d*)(?:[/?#].*)?$',
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# EN / CN Hotkey Extractor (battle-tested on live Arknights: Endfield pages)
# ---------------------------------------------------------------------------
_MOD = r'(?:Ctrl|Control|Alt|Shift|Win|Super)'
_NAMED_KEY = (
    r'Insert|Delete|Del|Home|End|Page\s?Up|Page\s?Down|PgUp|PgDn|'
    r'Tab|Space|Enter|Return|Esc|Escape|Backspace|Caps\s?Lock|'
    r'Numpad\s?\d|Numpad\s?(?:Add|Sub|Mul|Div|Decimal|\+|-|\*|/|\.)|'
    r'F(?:1[0-2]|[1-9])|'
    r'(?:Up|Down|Left|Right)\s+Arrow(?:\s+Key)?|'
    r'Arrow\s?(?:Up|Down|Left|Right)(?:\s+Key)?|'
    r'(?:Left|Right)\s+Bracket|Backquote|Tilde|Comma|Period|Slash|Semicolon|Quote|'
    r'Up|Down|Left|Right|'
    r'Left\s?Mouse\s?Click|Right\s?Mouse\s?Click|Middle\s?Click|'
    r'Left\s?Click|Right\s?Click|Click|'
    r'Scroll(?:\s?Wheel)?|Wheel'
)
_SINGLE_KEY = r"[A-Za-z0-9\[\];',./\\`\-=]"
_KEY_COMBO = rf'(?:{_MOD}\s*\+\s*)+(?:{_NAMED_KEY}|{_SINGLE_KEY})|(?:{_NAMED_KEY})'
_KEY_EXPR = rf'(?:{_KEY_COMBO}|{_SINGLE_KEY})'

_PRESS_EN_RE = re.compile(
    rf'(?i)\b(?:press|pressing|hold|holding|tap|hit)\s+'
    rf'(?:the\s+)?'
    rf'(?:["\'\u201c\u201d](?P<kq>[^"\'\u201c\u201d]{{1,28}})["\'\u201c\u201d]|(?P<ku>{_KEY_EXPR}|{_MOD}))'
    rf'(?:\s+(?:in[\s\-]?game|while\s+[^,.;:]+))?'
    rf'\s+(?:(?:to|for)\s+|(?:->|:|-|=)\s*)(?P<act>[^.!?\n]{{2,120}}?)'
    rf'(?=(?:\s+and\s+(?:{_KEY_EXPR}|{_MOD})\s+to\b|[.!?\n]|$))'
)
_BY_PRESSING_EN_RE = re.compile(
    rf'(?i)\b(?P<act>(?:open|toggle|show|hide|bring up|reload|cycle|switch|enable)[^.,;\n]{{2,60}}?)\s+by\s+pressing\s+(?P<k>{_KEY_EXPR}|{_MOD})(?:\s+while\s+[^.,;\n]{{2,60}})?'
)
# 1e. "<action> with/using/via <named_key_or_combo>" e.g. "mask toggle with down arrow", "topless/bottomless with down arrow"
_WITH_KEY_EN_RE = re.compile(
    rf'(?i)^(?:[-*•·]\s*)?(?P<act>[^.!?\n]{{2,90}}?)\s+(?:with|using|via)\s+(?:the\s+)?(?P<k>{_KEY_COMBO})(?:\s+key)?\s*[.!]?$'
)
_AND_KEY_EN_RE = re.compile(
    rf'(?i)\band\s+(?P<ku>{_KEY_EXPR})\s+to\s+(?P<act>[^.!?\n]{{2,100}}?)'
    rf'(?=(?:\s+and\s+(?:{_KEY_EXPR})\s+to\b|[.!?\n]|$))'
)
_HOLD_COMBO_RE = re.compile(
    rf'(?i)\bhold\s+(?P<mod>{_MOD})\s*\+\s*(?:hold\s+)?(?P<btn>(?:left|right|middle)\s*(?:mouse\s*)?click|click)(?:\s+[^,\n]{{0,30}}?)?\s+to\s+(?P<act>[^.!?\n]{{2,100}})'
)
_PAREN_FKEY_RE = re.compile(
    r'(?i)\(\s*(?P<k>F(?:1[0-2]|[1-9]))\s+(?P<act>(?:hot[\s\-]?reloads?|reloads?|opens?|toggles?|resets?)[^)]{1,80})\)'
)
_PRESS_CN_RE = re.compile(
    rf'(?:请|在游戏内)?(?:按住|按下|点按|按)\s*'
    rf'(?:["\'\u201c\u201d](?P<kq>[^"\'\u201c\u201d]{{1,24}})["\'\u201c\u201d]|(?P<ku>{_KEY_EXPR}))'
    rf'\s*(?P<act>(?:呼出|调出|打开|开启|关闭|启用|切换|查看|隐藏|显示|刷新|重载|拖动|拖拽|重置|循环)[^。\n!！;；]{{0,100}})'
)
_LEAD_KEY_RE = re.compile(
    rf'^(?:[-*•·]\s*)?'
    rf'(?P<k>(?:(?:{_MOD}\s*\+\s*)+(?:{_NAMED_KEY}|{_SINGLE_KEY}))|(?:{_NAMED_KEY})(?:\s*/\s*(?:{_NAMED_KEY}))?|F(?:1[0-2]|[1-9])(?:\s*/\s*F(?:1[0-2]|[1-9]))?)'
    rf'(?:\s*(?:[-–—:=：]|\u3000|\t|\s{{2,}})\s*)(?P<act>.{{2,160}})$',
    re.IGNORECASE,
)
_TRAIL_KEY_RE = re.compile(
    rf'^(?:[-*•·]\s*)?(?P<act>[A-Za-z0-9\u4e00-\u9fff][^:=–—\n]{{1,80}}?)\s*[-–—:=：]\s*(?P<k>{_KEY_EXPR})'
    rf'(?:\s*\((?P<note>[^)]{{1,80}})\))?\s*\.?$',
    re.IGNORECASE,
)
_MOUSE_LINE_RE = re.compile(
    r'^(?:[-*•·]\s*)?(?P<act>[^:：=\n]{2,60})\s*[:：=]\s*(?P<k>(?:Left|Right|Middle)\s+(?:Mouse\s+)?Click[^.\n]{0,40})\.?(?P<rest>.*)$',
    re.IGNORECASE,
)
_SECTION_HDR_RE = re.compile(
    r'(?i)^(?:toggles?|hotkeys?|keybinds?|key\s*bindings?|controls?|usage|shortcuts?|mix\s+and\s+match|built-in\s+stage\s+hotkeys|快捷键|按键说明|操作说明|切换键|怎么换装)\b'
)

_VALID_SINGLE_NONALPHA = set("[];',./\\`-=0123456789")
_STOP_KEYS = {'a', 'i', 's', 'the', 'and', 'or', 'to', 'in', 'on', 'of', 'for', 'up', 'left', 'right'}
_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
_INCOMPLETE_SUFFIXES = ('.crdownload', '.part', '.tmp', '.download', '.opdownload', '.aria2')

IDM_CANDIDATES = [
    r'C:\Program Files (x86)\Internet Download Manager\IDMan.exe',
    r'C:\Program Files\Internet Download Manager\IDMan.exe',
]


def parse_gb_mod_id(raw: str) -> int:
    """Extract numeric GameBanana mod ID from a URL or bare numeric string."""
    s = (raw or '').strip()
    if not s:
        raise ValueError('请输入 GameBanana 模组链接或 ID')
    if re.fullmatch(r'[1-9]\d*', s):
        return int(s)
    m = _MOD_URL_RE.match(s)
    if m:
        return int(m.group(1))
    m2 = re.search(r'gamebanana\.com/mods/([1-9]\d*)', s, re.IGNORECASE)
    if m2:
        return int(m2.group(1))
    raise ValueError(f'无法识别的 GameBanana 链接: {s}')


def html_to_lines(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    text = raw_html
    text = re.sub(r'(?is)<(script|style).*?>.*?</\1>', '', text)
    text = re.sub(r'(?i)<br\s*/?>', '\n', text)
    text = re.sub(r'(?i)</(?:p|div|li|tr|h[1-6]|blockquote)>', '\n', text)
    text = re.sub(r'(?i)<li[^>]*>', '- ', text)
    text = re.sub(r'(?i)</t[dh]>', ' | ', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text).replace('\xa0', ' ').replace('\r', '')
    lines: list[str] = []
    for raw in text.splitlines():
        cleaned = re.sub(r'[ \t]+', ' ', raw).strip(' |\t')
        if cleaned:
            lines.append(cleaned)
    return lines


def _norm_key(k: str) -> str:
    s = re.sub(r'\s+', ' ', (k or '').strip())
    while len(s) >= 2 and s[0] in "\"'\u201c`" and s[-1] in "\"'\u201d`":
        s = s[1:-1].strip()
    s = re.sub(r'\s*\+\s*', '+', s)
    return s


def _is_plausible_key(k: str, in_section: bool) -> bool:
    if not k or len(k) > 36:
        return False
    low = k.lower()
    if low in _STOP_KEYS:
        return False
    if len(k) == 1:
        if k in _VALID_SINGLE_NONALPHA:
            return True
        return in_section and k.isalpha()
    if any(
        tok in low
        for tok in (
            'ctrl', 'alt', 'shift', 'win', 'insert', 'home', 'end', 'page',
            'pgup', 'pgdn', 'numpad', 'mouse', 'click', 'tab', 'esc', 'space',
            'enter', 'arrow', 'bracket', 'tilde', 'backquote',
        )
    ):
        return True
    if re.fullmatch(r'f(?:1[0-2]|[1-9])(?:\s*/\s*f(?:1[0-2]|[1-9]))?', low):
        return True
    if re.fullmatch(r'(?:up|down|left|right)(?:\s*/\s*(?:up|down|left|right))?', low):
        return True
    return False


def _clean_action(act: str) -> str:
    return re.sub(r'\s+', ' ', (act or '').strip(' -–—:=：·•\u3000'))[:180]


def _is_duplicate(existing: list[dict[str, str]], key: str, action: str) -> bool:
    kn = key.lower()
    an = re.sub(r'[\W_]+', '', action.lower())
    for row in existing:
        if row['key'].lower() == kn:
            ra = re.sub(r'[\W_]+', '', row['action'].lower())
            if an == ra or (len(an) >= 4 and (an in ra or ra in an)):
                return True
    return False


def extract_gb_hotkeys(raw_html: str) -> dict[str, Any]:
    """Parse GameBanana HTML description into structured hotkeys + plain text."""
    lines = html_to_lines(raw_html)
    hotkeys: list[dict[str, str]] = []
    in_section = False

    def add(key: str, action: str, raw: str, strict_single: bool = True) -> None:
        nk = _norm_key(key)
        na = _clean_action(action)
        if not na:
            return
        if not _is_plausible_key(nk, in_section or not strict_single):
            return
        if ('http://' in na or 'https://' in na) and len(na) < 25:
            return
        if re.match(r'^(?:\d{1,4}\s*likes|ver\.?\s*\d|v\d+\.\d+)$', na, re.I):
            return
        if not _is_duplicate(hotkeys, nk, na):
            hotkeys.append({'key': nk, 'action': na, 'raw': raw[:220]})

    for line in lines:
        if _SECTION_HDR_RE.match(line) and len(line) < 90:
            in_section = True
        elif re.match(
            r'^(?:upgrade list|dependencies|requirements|installation|安装|known issues|credits|sign-off|intro|features|like campaign|感谢|ai disclosure)\b',
            line,
            re.I,
        ):
            in_section = False

        matched_line = False
        mm = _MOUSE_LINE_RE.match(line)
        if mm:
            k = mm.group('k').strip()
            act = mm.group('act').strip()
            rest = mm.group('rest').strip(' .')
            if rest:
                act = f'{act} ({rest})'
            add(k, act, line, strict_single=False)
            matched_line = True

        if not matched_line:
            ml = _LEAD_KEY_RE.match(line)
            if ml:
                add(ml.group('k'), ml.group('act'), line, strict_single=False)
                matched_line = True

        if not matched_line and in_section:
            mt = _TRAIL_KEY_RE.match(line)
            if mt:
                act = mt.group('act').strip()
                note = (mt.group('note') or '').strip()
                if note:
                    act = f'{act} ({note})'
                add(mt.group('k'), act, line, strict_single=False)
                matched_line = True

        had_press_en = False
        for me in _PRESS_EN_RE.finditer(line):
            had_press_en = True
            key = me.group('kq') or me.group('ku') or ''
            act = me.group('act') or ''
            if not matched_line or me.start() > 0:
                add(key, act, line, strict_single=False)
        if had_press_en:
            for ma in _AND_KEY_EN_RE.finditer(line):
                add(ma.group('ku'), ma.group('act'), line, strict_single=False)

        for mh in _HOLD_COMBO_RE.finditer(line):
            add(f"{mh.group('mod')}+{mh.group('btn')}", mh.group('act'), line, strict_single=False)

        for mf in _PAREN_FKEY_RE.finditer(line):
            add(mf.group('k'), mf.group('act'), line, strict_single=False)

        for mb in _BY_PRESSING_EN_RE.finditer(line):
            add(mb.group('k'), mb.group('act'), line, strict_single=False)

        if not matched_line:
            mw = _WITH_KEY_EN_RE.match(line)
            if mw:
                add(mw.group('k'), mw.group('act'), line, strict_single=False)
                matched_line = True

        for mc in _PRESS_CN_RE.finditer(line):
            key = mc.group('kq') or mc.group('ku') or ''
            act = mc.group('act') or ''
            add(key, act, line, strict_single=False)

    return {
        'hotkeys': hotkeys,
        'lines': lines,
        'description_text': '\n'.join(lines),
    }


def format_hotkeys_txt(meta: dict[str, Any]) -> str:
    """Format a Notepad-friendly UTF-8 BOM metadata + hotkey reference sheet."""
    parts = [
        '=' * 60,
        f"模组名称: {meta.get('name', '')}",
        f"作者: {meta.get('author', '') or '未知'}",
        f"游戏/分类: {meta.get('game_name', '')} / {meta.get('sub_category') or meta.get('category') or ''}",
        f"版本: {meta.get('version', '') or '未标注'}",
        f"发布页: {meta.get('url', '')}",
        f"同步时间: {meta.get('synced_at', '') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        '=' * 60,
        '',
        '【快捷键与功能】',
    ]
    hks = meta.get('hotkeys') or []
    if hks:
        for i, h in enumerate(hks, 1):
            parts.append(f"  {i}. [{h.get('key', '')}]  {h.get('action', '')}")
    else:
        parts.append('  （发布页说明正文中未检测到明确的快捷键，请查看下方原文或官网预览图）')

    parts.extend(
        [
            '',
            '注：若该 mod 后续由 EFMI 转换为 EFF，本地 mod.ini 中的实际键位可能与原发布页不同。',
            '',
            '【发布页说明原文】',
            meta.get('description_text', '') or '（无正文）',
            '',
        ]
    )
    return '\n'.join(parts)


# ---------------------------------------------------------------------------
# GameBanana API v13 fetcher + image saver
# ---------------------------------------------------------------------------
def _gb_get_json(path: str, timeout: int = 25) -> dict[str, Any]:
    req = urllib.request.Request(
        f'{GB_API_BASE}{path}',
        headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'GameBanana HTTP {exc.code}: {path}') from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f'请求 GameBanana 失败: {exc}') from exc


def fetch_gb_mod_package_info(url_or_id: str) -> dict[str, Any]:
    """Fetch complete GameBanana mod detail, gallery screenshots, files, and parsed hotkeys."""
    mod_id = parse_gb_mod_id(url_or_id)
    data = _gb_get_json(f'/Mod/{mod_id}/ProfilePage')
    if not isinstance(data, dict) or not data.get('_idRow'):
        raise RuntimeError(f'未找到 Mod {mod_id} 的详情')

    submitter = data.get('_aSubmitter') or {}
    category = data.get('_aCategory') or {}
    super_cat = data.get('_aSuperCategory') or {}
    game = data.get('_aGame') or {}

    screenshots: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    pc = data.get('_aPreviewContent') or {}
    raw_shots: list[dict[str, Any]] = []
    if isinstance(pc.get('screenshots'), list):
        raw_shots.extend(x for x in pc['screenshots'] if isinstance(x, dict))
    if isinstance(pc.get('screenshot'), dict):
        raw_shots.append(pc['screenshot'])
    pm = data.get('_aPreviewMedia') or {}
    if isinstance(pm.get('_aImages'), list):
        raw_shots.extend(x for x in pm['_aImages'] if isinstance(x, dict))

    for shot in raw_shots:
        base = str(shot.get('_sBaseUrl') or '').rstrip('/')
        if not base:
            continue
        raw = str(shot.get('_sFile') or shot.get('_sFile530') or shot.get('_sFile220') or '').strip()
        if not raw:
            continue
        full_url = f'{base}/{raw}'
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        thumb_fn = str(shot.get('_sFile530') or shot.get('_sFile220') or raw).strip()
        screenshots.append(
            {
                'url': full_url,
                'thumb': f'{base}/{thumb_fn}',
                'caption': str(shot.get('_sCaption') or '').strip(),
            }
        )

    files: list[dict[str, Any]] = []
    for f in data.get('_aFiles') or []:
        if not isinstance(f, dict):
            continue
        dl_url = str(f.get('_sDownloadUrl') or '').strip()
        if not dl_url:
            continue
        files.append(
            {
                'id': int(f.get('_idRow') or 0),
                'file': str(f.get('_sFile') or '').strip(),
                'downloadUrl': dl_url,
                'size': int(f.get('_nFilesize') or 0),
                'version': str(f.get('_sVersion') or '').strip(),
                'description': str(f.get('_sDescription') or '').strip(),
                'dateAdded': int(f.get('_tsDateAdded') or 0),
                'downloads': int(f.get('_nDownloadCount') or 0),
                'md5': str(f.get('_sMd5Checksum') or '').strip(),
                'archived': bool(f.get('_bIsArchived')),
                'avResult': str(f.get('_sAvResult') or '').strip()
                if f.get('_sAvState') == 'done'
                else '',
            }
        )
    files.sort(key=lambda x: (x['archived'], -x['dateAdded'], -x['id']))

    text_html = str(data.get('_sText') or '')
    parsed = extract_gb_hotkeys(text_html)

    return {
        'id': mod_id,
        'name': str(data.get('_sName') or f'Mod {mod_id}').strip(),
        'url': str(data.get('_sProfileUrl') or f'https://gamebanana.com/mods/{mod_id}').strip(),
        'author': str(submitter.get('_sName') or '').strip(),
        'authorUrl': str(submitter.get('_sProfileUrl') or '').strip(),
        'version': str(data.get('_sVersion') or '').strip(),
        'gameId': int(game.get('_idRow') or 0),
        'gameName': str(game.get('_sName') or '').strip(),
        'category': str(super_cat.get('_sName') or '').strip(),
        'subCategory': str(category.get('_sName') or '').strip(),
        'dateAdded': int(data.get('_tsDateAdded') or 0),
        'dateModified': int(data.get('_tsDateModified') or 0),
        'nsfw': bool(data.get('_bHasContentRatings')),
        'likes': int(data.get('_nLikeCount') or 0),
        'views': int(data.get('_nViewCount') or 0),
        'coverUrl': screenshots[0]['url'] if screenshots else '',
        'screenshots': screenshots,
        'hotkeys': parsed['hotkeys'],
        'descriptionText': parsed['description_text'][:24000],
        'files': files,
    }


def resolve_redirect_url(url: str, timeout: int = 20) -> str:
    """Resolve GameBanana /dl/<id> redirects to the direct CDN URL (best effort)."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, method='HEAD', headers={'User-Agent': USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.geturl() or url
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            loc = exc.headers.get('Location')
            if loc:
                return urllib.parse.urljoin(url, loc)
        return url
    except Exception:
        return url


def _download_jpeg(image_url: str, dest_path: Path, max_dim: int = 1600, timeout: int = 25) -> bool:
    if not image_url:
        return False
    req = urllib.request.Request(image_url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except Exception:
        return False
    if not raw:
        return False
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert('RGB')
            rgb.thumbnail((max_dim, max_dim))
            rgb.save(dest_path, format='JPEG', quality=90, optimize=True)
        return True
    except Exception:
        dest_path.write_bytes(raw)
        return True


def read_local_gb_meta(mod_path: Path) -> dict[str, Any]:
    """Read ``_gb_meta/mod-meta.json`` and enumerate local gallery images inside a mod folder."""
    if not mod_path.is_dir():
        return {}
    meta_dir = mod_path / '_gb_meta'
    out: dict[str, Any] = {}
    meta_file = meta_dir / 'mod-meta.json'
    if meta_file.is_file():
        try:
            doc = json.loads(meta_file.read_text(encoding='utf-8'))
            if isinstance(doc, dict):
                out = dict(doc)
        except (OSError, ValueError, TypeError):
            pass

    gallery_rels: list[str] = []
    gallery_dir = meta_dir / 'gallery'
    if gallery_dir.is_dir():
        for p in sorted(gallery_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in _IMAGE_EXTS:
                gallery_rels.append(f'_gb_meta/gallery/{p.name}')
    # Include _gb_meta/cover.jpg if gallery folder is empty (e.g. GBModPacker v1 packs)
    if not gallery_rels:
        cov = meta_dir / 'cover.jpg'
        if cov.is_file():
            gallery_rels.append('_gb_meta/cover.jpg')
    if gallery_rels:
        out['gallery_files'] = gallery_rels
    return out


def apply_gb_metadata_to_mod(
    data_root: Path,
    ecosystem: str,
    mod_path: Path,
    gb_info: dict[str, Any],
    *,
    mod_id: str = '',
    download_gallery: bool = True,
    overwrite_cover: bool = False,
) -> dict[str, Any]:
    """Persist GameBanana cover, gallery images, URL, author, and hotkeys onto a local mod."""
    resolved = Path(mod_path).resolve()
    synced_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    gallery_rels: list[str] = []
    cover_written = False

    if resolved.is_dir():
        meta_dir = resolved / '_gb_meta'
        gallery_dir = meta_dir / 'gallery'
        meta_dir.mkdir(parents=True, exist_ok=True)

        shots = list(gb_info.get('screenshots') or [])
        if not shots and gb_info.get('coverUrl'):
            shots = [{'url': str(gb_info['coverUrl']), 'thumb': str(gb_info['coverUrl']), 'caption': ''}]

        limit = MAX_GALLERY_IMAGES if download_gallery else 1
        saved_paths: list[Path] = []
        for idx, shot in enumerate(shots[:limit], 1):
            img_url = str(shot.get('url') or '').strip()
            if not img_url:
                continue
            dst = gallery_dir / f'{idx:02d}.jpg'
            if _download_jpeg(img_url, dst):
                saved_paths.append(dst)
                gallery_rels.append(f'_gb_meta/gallery/{dst.name}')

        if saved_paths:
            cover_copy = meta_dir / 'cover.jpg'
            shutil.copy2(saved_paths[0], cover_copy)
            top_preview = resolved / 'preview.jpg'
            has_existing = any(
                (resolved / n).is_file()
                for n in ('preview.jpg', 'preview.jpeg', 'preview.png', 'preview.webp')
            )
            if overwrite_cover or not has_existing:
                shutil.copy2(saved_paths[0], top_preview)
                cover_written = True

        payload = {
            'schema_version': 2,
            'source': 'gamebanana',
            'gb_id': int(gb_info.get('id') or 0),
            'name': str(gb_info.get('name') or ''),
            'url': str(gb_info.get('url') or ''),
            'author': str(gb_info.get('author') or ''),
            'author_url': str(gb_info.get('authorUrl') or ''),
            'version': str(gb_info.get('version') or ''),
            'game_id': int(gb_info.get('gameId') or 0),
            'game_name': str(gb_info.get('gameName') or ''),
            'category': str(gb_info.get('category') or ''),
            'sub_category': str(gb_info.get('subCategory') or ''),
            'synced_at': synced_at,
            'cover_file': '_gb_meta/cover.jpg' if saved_paths else '',
            'gallery_files': gallery_rels,
            'hotkeys': list(gb_info.get('hotkeys') or []),
            'description_text': str(gb_info.get('descriptionText') or ''),
        }
        (meta_dir / 'mod-meta.json').write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        (resolved / '快捷键与来源说明.txt').write_text(
            format_hotkeys_txt(payload),
            encoding='utf-8-sig',
        )

    saved_meta = update_mod_meta(
        data_root,
        ecosystem,
        str(resolved),
        {
            'gb_url': str(gb_info.get('url') or ''),
            'gb_mod_id': int(gb_info.get('id') or 0),
            'gb_name': str(gb_info.get('name') or ''),
            'gb_author': str(gb_info.get('author') or ''),
            'gb_version': str(gb_info.get('version') or ''),
            'gb_hotkeys': list(gb_info.get('hotkeys') or []),
            'gb_description': str(gb_info.get('descriptionText') or ''),
            'gb_gallery': gallery_rels,
            'gb_synced_at': synced_at,
        },
        mod_id=mod_id or resolved.name,
    )
    return {
        'meta': saved_meta,
        'galleryCount': len(gallery_rels),
        'hotkeyCount': len(gb_info.get('hotkeys') or []),
        'coverWritten': cover_written,
        'syncedAt': synced_at,
    }


# ---------------------------------------------------------------------------
# Local Browser / IDM Download Detection & Auto-Watch Importer
# ---------------------------------------------------------------------------
def get_default_browser_download_dir() -> Path:
    """Resolve the user's real Windows Downloads folder (falls back to ~/Downloads)."""
    if os.name == 'nt':
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders',
            ) as key:
                val, _ = winreg.QueryValueEx(key, '{374DE290-123F-4565-9164-39C4925E467B}')
                p = Path(str(val))
                if p.is_dir():
                    return p
        except OSError:
            pass
    home_dl = Path.home() / 'Downloads'
    return home_dl if home_dl.is_dir() else Path.home()


def detect_local_downloaders() -> list[dict[str, str]]:
    """Return available download engines, prioritizing local browser download."""
    found: list[dict[str, str]] = [
        {
            'id': 'browser',
            'name': '本机默认浏览器下载（自动监听下载目录并导入填装）',
            'path': str(get_default_browser_download_dir()),
        }
    ]
    for p in IDM_CANDIDATES:
        if Path(p).is_file():
            found.append({'id': 'idm', 'name': 'Internet Download Manager (IDM)', 'path': p})
            break
    found.append({'id': 'builtin', 'name': '内置直链下载（支持进度与断点续传）', 'path': 'builtin'})
    return found


def _is_file_unlocked(path: Path) -> bool:
    try:
        with open(path, 'ab'):
            return True
    except OSError:
        return False


def _match_downloaded_candidate(
    watch_dir: Path,
    expected_name: str,
    started_ts: float,
    baseline_files: dict[str, tuple[int, float]],
) -> Path | None:
    """Find a newly downloaded file matching ``expected_name`` (tolerating browser `` (1)`` suffixes)."""
    if not watch_dir.is_dir():
        return None
    exp_path = Path(expected_name)
    exp_lower = exp_path.name.lower()
    exp_stem = exp_path.stem.lower()
    exp_ext = exp_path.suffix.lower()
    # Browser duplicate naming: "foo.zip" -> "foo (1).zip" or "foo(1).zip"
    dup_re = re.compile(
        rf'^{re.escape(exp_stem)}(?:\s*\(\d+\))?{re.escape(exp_ext)}$',
        re.IGNORECASE,
    )

    exact_hits: list[tuple[float, Path]] = []
    fuzzy_hits: list[tuple[float, Path]] = []
    try:
        for ent in os.scandir(watch_dir):
            if not ent.is_file(follow_symlinks=False):
                continue
            name_lo = ent.name.lower()
            if any(name_lo.endswith(suf) for suf in _INCOMPLETE_SUFFIXES):
                continue
            try:
                st = ent.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            prev = baseline_files.get(name_lo)
            is_new_or_updated = (
                prev is None
                or st.st_mtime > max(started_ts - 3.0, prev[1] + 0.5)
                or st.st_size != prev[0]
            )
            if not is_new_or_updated:
                continue
            if name_lo == exp_lower or dup_re.match(name_lo):
                exact_hits.append((st.st_mtime, Path(ent.path)))
            elif exp_ext and name_lo.endswith(exp_ext) and len(exp_stem) >= 6 and exp_stem[:8] in name_lo:
                fuzzy_hits.append((st.st_mtime, Path(ent.path)))
    except OSError:
        return None

    if exact_hits:
        exact_hits.sort(key=lambda x: x[0], reverse=True)
        return exact_hits[0][1]
    if fuzzy_hits:
        fuzzy_hits.sort(key=lambda x: x[0], reverse=True)
        return fuzzy_hits[0][1]
    return None


class BrowserImportManager:
    """Tracks browser / IDM / built-in GameBanana downloads with auto-import & metadata fill."""

    def __init__(self, ctx: ServerContext) -> None:
        self.ctx = ctx
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._manual_files: dict[str, Path] = {}

    def _emit(self, job: dict[str, Any]) -> None:
        self.ctx.notify('gb.browserDownload.progress', dict(job))

    def _update(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.update(fields)
            snap = dict(job)
        self._emit(snap)
        return snap

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(j) for j in self._jobs.values()]
        rows.sort(key=lambda r: float(r.get('createdAt') or 0.0), reverse=True)
        return rows[:40]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._jobs.get(job_id)
            return dict(j) if j else None

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            flag = self._cancel_flags.get(job_id)
            job = self._jobs.get(job_id)
        if flag:
            flag.set()
        if job and job.get('status') in ('waiting_browser', 'downloading', 'deploying', 'enriching'):
            self._update(job_id, status='cancelled', message='已取消任务', finishedAt=time.time())
            return True
        return False

    def attach_local_file(self, job_id: str, file_path: str) -> dict[str, Any]:
        p = Path(file_path).resolve()
        if not p.is_file():
            raise ValueError(f'文件不存在: {p}')
        with self._lock:
            if job_id not in self._jobs:
                raise ValueError(f'找不到下载任务: {job_id}')
            self._manual_files[job_id] = p
        snap = self._update(job_id, message=f'已手动指定文件: {p.name}，正在自动导入并填装信息…')
        return snap or {}

    def start(
        self,
        *,
        gb_info: dict[str, Any],
        file_item: dict[str, Any],
        target_ecosystem: str = 'eff',
        downloader: str = 'browser',
        watch_dir: str = '',
        download_gallery: bool = True,
        overwrite_cover: bool = False,
    ) -> dict[str, Any]:
        dl_url = str(file_item.get('downloadUrl') or file_item.get('download_url') or '').strip()
        filename = Path(str(file_item.get('file') or 'mod.zip')).name
        expected_size = int(file_item.get('size') or 0)
        if not dl_url:
            raise ValueError('缺少文件下载地址')

        eco = str(target_ecosystem or 'eff').strip().lower()
        if eco not in ('eff', 'efmi', 'bem', 'none'):
            raise ValueError(f'不支持的目标生态: {eco}')

        dl_mode = str(downloader or 'browser').strip().lower()
        if dl_mode not in ('browser', 'idm', 'builtin'):
            dl_mode = 'browser'

        resolved_watch = Path(watch_dir).expanduser() if watch_dir.strip() else get_default_browser_download_dir()
        job_id = f'gbb-{uuid.uuid4().hex[:10]}'
        now = time.time()
        job: dict[str, Any] = {
            'id': job_id,
            'status': 'starting',
            'stage': 'prepare',
            'downloader': dl_mode,
            'targetEcosystem': eco,
            'watchDir': str(resolved_watch),
            'modId': int(gb_info.get('id') or 0),
            'modName': str(gb_info.get('name') or ''),
            'gbUrl': str(gb_info.get('url') or ''),
            'file': filename,
            'fileId': int(file_item.get('id') or 0),
            'expectedSize': expected_size,
            'bytes': 0,
            'localArchivePath': '',
            'deployState': '',
            'importedPaths': [],
            'queuedIds': [],
            'galleryCount': 0,
            'hotkeyCount': len(gb_info.get('hotkeys') or []),
            'message': '准备拉起下载…',
            'error': '',
            'createdAt': now,
            'finishedAt': 0.0,
        }
        cancel_flag = threading.Event()
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_flags[job_id] = cancel_flag

        t = threading.Thread(
            target=self._run,
            args=(
                job_id,
                dict(gb_info),
                dict(file_item),
                dl_url,
                filename,
                expected_size,
                eco,
                dl_mode,
                resolved_watch,
                bool(download_gallery),
                bool(overwrite_cover),
                cancel_flag,
            ),
            name=f'{job_id}-worker',
            daemon=True,
        )
        t.start()
        return dict(job)

    def _run(
        self,
        job_id: str,
        gb_info: dict[str, Any],
        file_item: dict[str, Any],
        dl_url: str,
        filename: str,
        expected_size: int,
        eco: str,
        dl_mode: str,
        watch_dir: Path,
        download_gallery: bool,
        overwrite_cover: bool,
        cancel_flag: threading.Event,
    ) -> None:
        try:
            archive_path = self._acquire_archive(
                job_id, dl_url, filename, expected_size, dl_mode, watch_dir, cancel_flag
            )
            if cancel_flag.is_set():
                return

            self._update(
                job_id,
                status='deploying',
                stage='deploy',
                localArchivePath=str(archive_path),
                bytes=archive_path.stat().st_size if archive_path.is_file() else expected_size,
                message=f'已捕获下载文件 {archive_path.name}，正在自动导入至 {eco.upper()}…',
            )

            from studio.server.downloads import get_manager

            dm = get_manager(self.ctx)
            kind, outcome, deploy_state, _deploy_job_id, fallback_path = dm._deploy_payload(
                archive_path,
                eco,
                gb_mod_id=int(gb_info.get('id') or 0),
                gb_file_id=int(file_item.get('id') or 0),
            )

            self._update(
                job_id,
                status='enriching',
                stage='enrich',
                deployState=deploy_state,
                message='正在下载官网预览图集并写入网址、封面与快捷键…',
            )

            imported_paths: list[str] = []
            target_eco_for_meta = str(outcome.get('ecosystem') or eco)
            raw_imported = outcome.get('imported') or []
            for row in raw_imported:
                p = row.get('path') if isinstance(row, dict) else row
                if p:
                    imported_paths.append(str(p))

            # Also enrich staged EFMI folders if queued for EFF conversion
            staged_paths = [str(p) for p in (outcome.get('staged') or []) if p]
            queued_ids = [str(q) for q in (outcome.get('queued') or []) if q]

            total_gallery = 0
            for p_str in imported_paths:
                p = Path(p_str)
                if p.exists():
                    record_mod_import(
                        self.ctx.data_root,
                        target_eco_for_meta,
                        p,
                        origin='gamebanana',
                        gb_mod_id=int(gb_info.get('id') or 0),
                        gb_file_id=int(file_item.get('id') or 0),
                        gb_url=str(gb_info.get('url') or ''),
                    )
                    res = apply_gb_metadata_to_mod(
                        self.ctx.data_root,
                        target_eco_for_meta,
                        p,
                        gb_info,
                        download_gallery=download_gallery,
                        overwrite_cover=overwrite_cover,
                    )
                    total_gallery = max(total_gallery, int(res.get('galleryCount') or 0))

            for s_str in staged_paths:
                sp = Path(s_str)
                if sp.is_dir():
                    res = apply_gb_metadata_to_mod(
                        self.ctx.data_root,
                        'efmi',
                        sp,
                        gb_info,
                        download_gallery=download_gallery,
                        overwrite_cover=overwrite_cover,
                    )
                    total_gallery = max(total_gallery, int(res.get('galleryCount') or 0))

            # Notify library refresh so the UI updates immediately
            try:
                from studio.server.methods.library import refresh_library_snapshot

                refresh_library_snapshot(self.ctx, target_eco_for_meta)
            except Exception:
                pass

            msg = (
                f'已完成！导入 {len(imported_paths)} 个模组，写入 {total_gallery} 张官网图与 {len(gb_info.get("hotkeys") or [])} 条快捷键'
                if imported_paths
                else (
                    f'已加入 EFF 转换队列（{len(queued_ids)} 项），并已预填官网图片、网址与快捷键'
                    if queued_ids
                    else f'文件已就绪 ({deploy_state or kind}): {fallback_path or archive_path}'
                )
            )
            self._update(
                job_id,
                status='done',
                stage='done',
                deployState=deploy_state,
                importedPaths=imported_paths or staged_paths,
                queuedIds=queued_ids,
                galleryCount=total_gallery,
                message=msg,
                finishedAt=time.time(),
            )
        except Exception as exc:  # noqa: BLE001
            if not cancel_flag.is_set():
                self._update(
                    job_id,
                    status='error',
                    stage='error',
                    error=str(exc)[:300],
                    message=f'失败: {str(exc)[:200]}',
                    finishedAt=time.time(),
                )
        finally:
            with self._lock:
                self._cancel_flags.pop(job_id, None)
                self._manual_files.pop(job_id, None)

    def _acquire_archive(
        self,
        job_id: str,
        dl_url: str,
        filename: str,
        expected_size: int,
        dl_mode: str,
        watch_dir: Path,
        cancel_flag: threading.Event,
    ) -> Path:
        real_url = resolve_redirect_url(dl_url)

        if dl_mode == 'browser':
            baseline: dict[str, tuple[int, float]] = {}
            if watch_dir.is_dir():
                for ent in os.scandir(watch_dir):
                    if ent.is_file(follow_symlinks=False):
                        try:
                            st = ent.stat(follow_symlinks=False)
                            baseline[ent.name.lower()] = (st.st_size, st.st_mtime)
                        except OSError:
                            pass
            started = time.time()
            # Open in the user's own default browser
            opened = False
            if os.name == 'nt':
                try:
                    os.startfile(dl_url)  # type: ignore[attr-defined]
                    opened = True
                except OSError:
                    opened = False
            if not opened:
                webbrowser.open(dl_url)

            self._update(
                job_id,
                status='waiting_browser',
                stage='download',
                message=f'已唤起本机浏览器下载 {filename}，正在监听 {watch_dir}…',
            )
            return self._wait_for_browser_file(
                job_id, watch_dir, filename, expected_size, started, baseline, cancel_flag
            )

        if dl_mode == 'idm':
            idm_exe = next((p for p in IDM_CANDIDATES if Path(p).is_file()), '')
            if idm_exe:
                dest_dir = self.ctx.data_root / 'work' / 'downloads' / 'gamebanana'
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_path = dest_dir / filename
                if dest_path.is_file() and expected_size > 0 and dest_path.stat().st_size == expected_size:
                    return dest_path
                dest_path.unlink(missing_ok=True)
                baseline = {}
                started = time.time()
                subprocess.Popen(
                    [idm_exe, '/d', real_url, '/p', str(dest_dir.resolve()), '/f', filename, '/n'],
                    cwd=str(Path(idm_exe).parent),
                )
                time.sleep(0.5)
                subprocess.Popen([idm_exe, '/s'], cwd=str(Path(idm_exe).parent))
                self._update(
                    job_id,
                    status='downloading',
                    stage='download',
                    message=f'已发送至 IDM 下载 {filename}，等待落盘…',
                )
                return self._wait_for_browser_file(
                    job_id, dest_dir, filename, expected_size, started, baseline, cancel_flag
                )

        # Fallback / builtin streaming download with Range resume
        dest_dir = self.ctx.data_root / 'work' / 'downloads' / 'gamebanana'
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / filename
        part = dest_path.with_name(dest_path.name + '.part')
        existing = part.stat().st_size if part.is_file() else 0
        headers = {'User-Agent': USER_AGENT}
        if existing > 0:
            headers['Range'] = f'bytes={existing}-'
        req = urllib.request.Request(real_url, headers=headers)
        self._update(job_id, status='downloading', stage='download', message=f'内置下载 {filename}…')
        with urllib.request.urlopen(req, timeout=60) as resp:
            mode = 'ab' if (existing > 0 and getattr(resp, 'status', 200) == 206) else 'wb'
            cur = existing if mode == 'ab' else 0
            last_emit = 0.0
            with open(part, mode) as out:
                while True:
                    if cancel_flag.is_set():
                        raise RuntimeError('已取消下载')
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    cur += len(chunk)
                    now = time.monotonic()
                    if now - last_emit >= 0.4:
                        last_emit = now
                        self._update(job_id, bytes=cur, message=f'内置下载中… ({cur // 1024} KB)')
        os.replace(part, dest_path)
        return dest_path

    def _wait_for_browser_file(
        self,
        job_id: str,
        watch_dir: Path,
        filename: str,
        expected_size: int,
        started_ts: float,
        baseline: dict[str, tuple[int, float]],
        cancel_flag: threading.Event,
        timeout_sec: int = 1800,
    ) -> Path:
        deadline = time.monotonic() + timeout_sec
        last_size = -1
        stable_ticks = 0
        last_emit = 0.0
        while time.monotonic() < deadline:
            if cancel_flag.is_set():
                raise RuntimeError('已取消等待下载')
            with self._lock:
                manual = self._manual_files.get(job_id)
            if manual and manual.is_file():
                return manual

            cand = _match_downloaded_candidate(watch_dir, filename, started_ts, baseline)
            if cand is not None and cand.is_file():
                try:
                    cur = cand.stat().st_size
                except OSError:
                    cur = 0
                unlocked = _is_file_unlocked(cand)
                if unlocked and cur > 0:
                    if expected_size > 0 and cur >= expected_size:
                        return cand
                    if cur == last_size:
                        stable_ticks += 1
                        if stable_ticks >= 3:
                            return cand
                    else:
                        stable_ticks = 0
                last_size = cur
                now = time.monotonic()
                if now - last_emit >= 1.0:
                    last_emit = now
                    self._update(
                        job_id,
                        bytes=cur,
                        message=f'检测到 {cand.name} 正在落盘 ({cur // 1024} KB)…',
                    )
            else:
                now = time.monotonic()
                if now - last_emit >= 2.0:
                    last_emit = now
                    elapsed = int(time.time() - started_ts)
                    self._update(
                        job_id,
                        message=f'等待浏览器完成下载 {filename} ({elapsed}s)… 可随时手动指定已下载文件',
                    )
            time.sleep(0.8)
        raise TimeoutError(f'等待浏览器下载超时 ({timeout_sec}s): {filename}')


_browser_mgr_lock = threading.Lock()
_browser_mgr: BrowserImportManager | None = None


def get_browser_import_manager(ctx: ServerContext) -> BrowserImportManager:
    global _browser_mgr
    with _browser_mgr_lock:
        if _browser_mgr is None:
            _browser_mgr = BrowserImportManager(ctx)
        return _browser_mgr
