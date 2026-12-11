"""Conservative allowlist validator for inert proof SVG.

It rejects rather than sanitises: no DTD/entities, no processing instructions,
no scripts, styles elements, foreignObject, animation, links or event
attributes, and no references except same-document fragments (#id) and inline
PNG/JPEG data on <image>. Nested SVG data URIs are rejected outright.
"""
from __future__ import annotations
import base64, binascii, re
from xml.parsers import expat

SVG_NS = 'http://www.w3.org/2000/svg'
XLINK_NS = 'http://www.w3.org/1999/xlink'
XML_NS = 'http://www.w3.org/XML/1998/namespace'
ELEMENTS = frozenset((
    'svg g defs title desc path rect circle ellipse line polyline polygon text tspan textPath '
    'linearGradient radialGradient stop clipPath mask pattern symbol use image marker '
    'filter feGaussianBlur feOffset feMerge feMergeNode feFlood feComposite feColorMatrix feBlend feDropShadow').split())
MAX_ELEMENTS, MAX_DEPTH = 20000, 64
_DECL = re.compile(r'<\?xml\s+version\s*=\s*["\']1\.[01]["\']'
                   r'(\s+encoding\s*=\s*["\'][uU][tT][fF]-8["\'])?(\s+standalone\s*=\s*["\'](yes|no)["\'])?\s*\?>')
_MARKUP_DECL = re.compile(r'<!(?!--|\[CDATA\[)')       # DOCTYPE, ENTITY, ATTLIST, ...
_FRAG = re.compile(r'#[A-Za-z_][A-Za-z0-9_.-]{0,200}')
_URL_OK = re.compile(r'url\(\s*(["\']?)#[A-Za-z_][A-Za-z0-9_.-]{0,200}\1\s*\)', re.I)
_URL_ANY = re.compile(r'url\s*\(', re.I)
_RASTER = re.compile(r'data:image/(png|jpeg);base64,([A-Za-z0-9+/=\s]+)', re.S)
_MAGIC = {'png': b'\x89PNG\r\n\x1a\n', 'jpeg': b'\xff\xd8\xff'}


class UnsafeSvg(ValueError):
    pass


def validate_svg(data: bytes) -> None:
    if not isinstance(data, bytes) or not data:
        raise UnsafeSvg('empty')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise UnsafeSvg('not utf-8') from None
    body = text.lstrip('﻿ \t\r\n')
    decl = _DECL.match(body)
    if body.startswith('<?') and not decl:
        raise UnsafeSvg('xml declaration')
    if '<?' in body[decl.end() if decl else 0:]:
        raise UnsafeSvg('processing instruction')
    if _MARKUP_DECL.search(body):
        raise UnsafeSvg('markup declaration')
    state = {'depth': 0, 'count': 0, 'root': False}

    def reject(*_a):
        raise UnsafeSvg('forbidden construct')

    def start(name, attrs):
        ns, _, local = name.rpartition(' ')
        state['count'] += 1; state['depth'] += 1
        if state['count'] > MAX_ELEMENTS or state['depth'] > MAX_DEPTH:
            raise UnsafeSvg('too complex')
        if ns != SVG_NS or local not in ELEMENTS:
            raise UnsafeSvg('element not allowed')
        if state['count'] == 1:
            if local != 'svg': raise UnsafeSvg('root must be svg')
            state['root'] = True
        for aname, value in attrs.items():
            _check_attr(local, aname, value)

    def end(_name):
        state['depth'] -= 1

    p = expat.ParserCreate(encoding='UTF-8', namespace_separator=' ')
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    p.StartElementHandler, p.EndElementHandler = start, end
    p.StartDoctypeDeclHandler = p.EntityDeclHandler = p.ProcessingInstructionHandler = reject
    p.ExternalEntityRefHandler = p.UnparsedEntityDeclHandler = p.NotationDeclHandler = reject
    try:
        p.Parse(data, True)
    except expat.ExpatError:
        raise UnsafeSvg('malformed') from None
    if not state['root']:
        raise UnsafeSvg('no svg root')


def _check_attr(elem, name, value):
    ns, _, local = name.rpartition(' ')
    if ns not in ('', XLINK_NS, XML_NS):
        raise UnsafeSvg('foreign attribute')
    if ns == XML_NS and local not in ('space', 'lang'):
        raise UnsafeSvg('xml attribute')           # xml:base etc.
    if ns == XLINK_NS and local != 'href':
        raise UnsafeSvg('xlink attribute')
    lname = local.lower()
    if lname.startswith('on') or lname in ('src', 'base', 'externalresourcesrequired'):
        raise UnsafeSvg('event or loader attribute')
    compact = re.sub(r'[\s\x00-\x1f]', '', value).lower()
    if 'javascript:' in compact or 'vbscript:' in compact:
        raise UnsafeSvg('script url')
    if lname == 'href':
        return _check_href(elem, value.strip())
    if lname == 'style' and ('@' in value or '\\' in value or 'expression(' in compact):
        raise UnsafeSvg('style')
    if _URL_ANY.search(_URL_OK.sub('', value)):
        raise UnsafeSvg('external url')


def _check_href(elem, value):
    if _FRAG.fullmatch(value):
        return
    m = _RASTER.fullmatch(value) if elem == 'image' else None
    if not m:
        raise UnsafeSvg('reference not allowed')
    try:
        raw = base64.b64decode(re.sub(r'\s', '', m.group(2)), validate=True)
    except (binascii.Error, ValueError):
        raise UnsafeSvg('bad image data') from None
    if not raw.startswith(_MAGIC[m.group(1)]):
        raise UnsafeSvg('image type mismatch')
