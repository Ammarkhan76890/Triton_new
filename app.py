from flask import Flask, render_template, request, jsonify, send_file, Response
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from PIL import Image, ImageOps, ImageEnhance, ImageFilter
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests, re, zipfile, base64, time, socket, os

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 150 * 1024 * 1024
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Referer': 'https://www.beforward.jp/'
}
TIMEOUT = 16

_SESSION = requests.Session()
_SESSION.headers.update(HEADERS)
adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=1)
_SESSION.mount('http://', adapter)
_SESSION.mount('https://', adapter)

_CACHE_TTL = 300
_PAGE_CACHE = {}
_IMG_CACHE = {}

def _cache_get(cache, key):
    item = cache.get(key)
    if not item:
        return None
    ts, val = item
    if time.monotonic() - ts > _CACHE_TTL:
        cache.pop(key, None)
        return None
    return val

def _cache_set(cache, key, val):
    if len(cache) > 250:
        oldest = next(iter(cache))
        cache.pop(oldest, None)
    cache[key] = (time.monotonic(), val)

def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'

def get_page(url):
    p = urlparse(url)
    if p.scheme not in ('http', 'https') or not p.netloc:
        raise ValueError('Valid BeForward listing URL paste karein.')
    if 'beforward.' not in p.netloc.lower():
        raise ValueError('Sirf BeForward listing link use karein.')
    cached = _cache_get(_PAGE_CACHE, url)
    if cached:
        return cached
    r = _SESSION.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    res = (r.text, r.url)
    _cache_set(_PAGE_CACHE, url, res)
    return res

def image_url(u, base):
    if not u:
        return ''
    u = urljoin(base, u.strip().replace('\\/', '/'))
    p = urlparse(u)
    if p.scheme not in ('http', 'https'):
        return ''
    if not re.search(r'\.(?:jpe?g|png|webp)(?:$|\?)', u, re.I):
        return ''
    bad = ['logo', 'icon', 'share', 'facebook', 'twitter', 'whatsapp', 'banner', 'flag', 'payment', 'button', 'sprite', 'avatar', 'arrow', 'loading', 'noimage', 'no-image']
    if any(x in u.lower() for x in bad):
        return ''
    return u

def extract_candidates(soup, base):
    found = []
    for img in soup.find_all(['img', 'source']):
        attrs = [img.get('src'), img.get('data-src'), img.get('data-original'), img.get('data-lazy-src'), img.get('data-zoom-image'), img.get('data-large'), img.get('srcset')]
        parent = img
        context = ''
        for _ in range(4):
            if not parent:
                break
            context += ' ' + str(parent.get('class', '')) + ' ' + str(parent.get('id', ''))
            parent = parent.parent
        priority = bool(re.search(r'gallery|slider|slide|vehicle|car.?image|main.?photo|thumb', context, re.I))
        for val in attrs:
            if not val:
                continue
            if ' ' in val and ',' in val:
                val = val.split(',')[0].strip().split(' ')[0]
            u = image_url(val, base)
            if u:
                found.append((u, priority))
    raw = str(soup).replace('\\/', '/')
    for x in re.findall(r'https?://[^\"\'\s<>]+?\.(?:jpg|jpeg|png|webp)(?:\?[^\"\'\s<>]*)?', raw, re.I):
        u = image_url(x, base)
        if u:
            found.append((u, True))
    out = []
    seen = set()
    for u, pri in sorted(found, key=lambda x: not x[1]):
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out

def download_image_raw(url):
    cached = _cache_get(_IMG_CACHE, url)
    if cached is not None:
        return Image.open(BytesIO(cached)).convert('RGB')
    r = _SESSION.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    im = ImageOps.exif_transpose(Image.open(BytesIO(r.content))).convert('RGB')
    buf = BytesIO()
    im.save(buf, format='JPEG', quality=96, subsampling=0)
    raw_jpg = buf.getvalue()
    _cache_set(_IMG_CACHE, url, raw_jpg)
    return Image.open(BytesIO(raw_jpg)).convert('RGB')

def crop_reference_strip(im):
    w, h = im.size
    cut = max(1, round(h * 0.07))
    return im.crop((0, 0, w, h - cut))

def enhance_shiny_hd(im):
    w, h = im.size
    target_min_w = 1280
    if w < target_min_w:
        scale = target_min_w / float(w)
        new_w = int(round(w * scale))
        new_h = int(round(h * scale))
        im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)

    im = ImageEnhance.Contrast(im).enhance(1.08)
    im = ImageEnhance.Color(im).enhance(1.10)
    im = ImageEnhance.Brightness(im).enhance(1.02)
    im = im.filter(ImageFilter.UnsharpMask(radius=1.2, percent=115, threshold=2))
    return im

def jpeg_bytes(im, quality=95, subsampling=0):
    b = BytesIO()
    im.save(b, 'JPEG', quality=quality, subsampling=subsampling, optimize=True)
    return b.getvalue()

def png_bytes(im):
    b = BytesIO()
    im.save(b, 'PNG', optimize=True)
    return b.getvalue()


FEATURE_LABELS = [
    'CD Player', 'Sun Roof', 'Leather Seat', 'Alloy Wheels', 'Power Steering', 'Power Window', 'A/C', 'ABS', 'Airbag', 'Radio', 'CD Changer', 'DVD', 'TV', 'Power Seat', 'Back Tire', 'Grill Guard', 'Rear Spoiler', 'Central Locking', 'Jack', 'Spare Tire', 'Wheel Spanner', 'Fog Lights', 'Back Camera', 'Push Start', 'Keyless Entry', 'ESC', '360 Degree Camera', 'Body Kit', 'Side Airbag', 'Power Mirror', 'Side Skirts', 'Front Lip Spoiler', 'Navigation', 'Turbo', 'Power Slide Door', 'Non Smoker'
]

def _match_feature_label(text):
    clean = re.sub(r'\s+', ' ', (text or '')).strip()
    if not clean:
        return None
    for label in FEATURE_LABELS:
        if label.casefold() == clean.casefold():
            return label
    return None

def _is_highlighted_element(el):
    cur = el
    for _ in range(3):
        if not cur or not getattr(cur, 'attrs', None):
            break
        classes = cur.get('class') or []
        cls_str = ' '.join(classes) if isinstance(classes, (list, tuple)) else str(classes)
        if re.search(r'(?:^|[\s_-])(active|selected|on|enable|enabled|checked|highlight|highlighted|orange|avail|available)(?:$|[\s_-])', cls_str, re.I):
            if not re.search(r'(?:disabled|inactive|off|unselected|gray|grey|muted)', cls_str, re.I):
                return True

        for attr_name, attr_val in cur.attrs.items():
            val_str = ' '.join(attr_val) if isinstance(attr_val, (list, tuple)) else str(attr_val)
            if attr_name.lower() in ('data-active', 'data-selected', 'data-enabled', 'data-state', 'aria-pressed', 'aria-selected'):
                if val_str.strip().lower() in ('true', '1', 'on', 'active', 'selected', 'yes'):
                    return True
            if attr_name.lower() == 'style':
                s = val_str.lower().replace(' ', '')
                if any(tok in s for tok in (
                    'ff', 'f9', 'fa', 'fb', 'fc', 'fd', 'fe',
                    'orange', 'peachpuff', 'bisque', 'navajowhite', 'moccasin', 'wheat',
                    'rgb(255,', 'rgba(255,', 'rgb(24', 'rgba(24', 'rgb(23', 'rgba(23'
                )):
                    if not any(muted in s for muted in ('#ccc', '#ddd', '#eee', '#f5f5f5', 'lightgray', 'lightgrey', 'silver', 'gainsboro')):
                        return True

        cur = cur.parent

    soup_root = el.find_parent()
    while soup_root and soup_root.parent:
        soup_root = soup_root.parent
    if soup_root:
        classes = el.get('class') or []
        cls_list = classes if isinstance(classes, (list, tuple)) else str(classes).split()
        el_id = el.get('id')
        selectors = [f'.{c}' for c in cls_list if c]
        if el_id:
            selectors.append(f'#{el_id}')
        if selectors:
            for style_tag in soup_root.find_all('style'):
                css = style_tag.get_text(' ', strip=True)
                for sel in selectors:
                    for block in re.findall(re.escape(sel) + r'\s*\{([^}]*)\}', css, re.I):
                        b = block.lower().replace(' ', '')
                        if any(tok in b for tok in ('orange', 'peachpuff', 'bisque', 'navajowhite', 'moccasin', 'ff', 'f9', 'fa', 'fb', 'fc', 'fd', 'rgb(255,', 'rgba(255,')):
                            return True

    return False

def extract_features(soup):
    heading = None
    for node in soup.find_all(string=re.compile(r'^\s*FEATURES\s*$', re.I)):
        heading = node
        break
    if not heading or not heading.parent:
        return ''

    container = None
    cur = heading.parent
    for _ in range(4):
        if not cur:
            break
        matched_here = []
        for el in cur.find_all(['li', 'div', 'span', 'a', 'td', 'button']):
            if el.name == 'div' and len(el.find_all(['div', 'ul', 'li'])) > 1:
                continue
            lbl = _match_feature_label(el.get_text(' ', strip=True))
            if lbl:
                matched_here.append((lbl, el))
        if len(matched_here) >= 6:
            container = cur
            break
        cur = cur.parent

    if not container:
        container = heading.parent.parent or heading.parent

    candidates = []
    seen_el = set()
    for el in container.find_all(['li', 'div', 'span', 'a', 'td', 'button']):
        if el.name == 'div' and len(el.find_all(['div', 'ul', 'li'])) > 0:
            continue
        lbl = _match_feature_label(el.get_text(' ', strip=True))
        if not lbl:
            continue
        inner_same = [
            child for child in el.find_all(['li', 'div', 'span', 'a', 'td', 'button'])
            if _match_feature_label(child.get_text(' ', strip=True)) == lbl
        ]
        if inner_same:
            continue
        eid = id(el)
        if eid in seen_el:
            continue
        seen_el.add(eid)
        candidates.append((lbl, el))

    highlighted = []
    for lbl, el in candidates:
        if _is_highlighted_element(el) and lbl not in highlighted:
            highlighted.append(lbl)

    return ' | '.join(highlighted)

def _clean_port(raw_port):
    port = re.sub(r'\s+', ' ', (raw_port or '')).strip(' .:-')
    port = re.split(
        r'\s+(?:POPULAR|GET A PRICE|BUY NOW|Vehicle|Specifications|Ref\.?|Stock|Inquiry|Add to|Check|Total|Price|Save|You Save|Insurance|Inspection|Warranty|Free|people are inquiring)\b',
        port,
        maxsplit=1,
        flags=re.I
    )[0].strip(' .:-')
    port = re.sub(r'\s+(?:Port|Vessel|RORO|Container|FOB|CIF|C&F)\b.*$', '', port, flags=re.I).strip(' .:-')
    return port

def _format_port_phrase(port):
    if not port:
        return ''
    clean = re.sub(r'\bPort\b$', '', port, flags=re.I).strip()
    if not clean:
        return ''
    if clean.isupper():
        words = clean.lower().split()
        small = {'es', 'de', 'da', 'del', 'of', 'the', 'and'}
        clean = ' '.join(w if (i > 0 and w in small) else w.capitalize() for i, w in enumerate(words))
    return f'up to {clean} Port'

def _extract_from_scope(scope):
    if not scope:
        return ''

    cnf_to_matches = list(re.finditer(
        r'(?:USD\s*)?\$\s*([\d,]+(?:\.\d{2})?)\s*C\s*&\s*F\s*(?:to|up\s*to|@|at)?\s*([A-Za-z][A-Za-z0-9\s\-\/\(\)]{1,45})',
        scope,
        re.I,
    ))
    if cnf_to_matches:
        last = cnf_to_matches[-1]
        amt = last.group(1).strip()
        port = _format_port_phrase(_clean_port(last.group(2)))
        return f'USD {amt} {port}'.strip()

    cnf_only = list(re.finditer(
        r'(?:USD\s*)?\$\s*([\d,]+(?:\.\d{2})?)\s*C\s*&\s*F\b',
        scope,
        re.I,
    ))
    if cnf_only:
        amt = cnf_only[-1].group(1).strip()
        return f'USD {amt}'

    loose_cnf = list(re.finditer(
        r'(?:USD\s*)?\$\s*([\d,]+(?:\.\d{2})?)\b.{0,45}?(?:C\s*&\s*F|CNF)\b(?:\s*(?:to|up\s*to)?\s*([A-Za-z][A-Za-z0-9\s\-\/\(\)]{1,45}))?',
        scope,
        re.I,
    ))
    if loose_cnf:
        last = loose_cnf[-1]
        amt = last.group(1).strip()
        port = _format_port_phrase(_clean_port(last.group(2))) if last.group(2) else ''
        return f'USD {amt} {port}'.strip()

    return ''

def _is_in_similar_section(el):
    for p in [el] + list(el.parents)[:6]:
        if not getattr(p, 'attrs', None):
            continue
        cls = p.get('class') or []
        cls_s = ' '.join(cls) if isinstance(cls, (list, tuple)) else str(cls)
        pid = str(p.get('id') or '')
        if re.search(r'similar|recommend|related|other.?car|other.?vehicle|recent', cls_s + ' ' + pid, re.I):
            return True
    return False

def extract_cnf_price(soup):
    candidate_texts = []
    for el in soup.find_all(['div', 'section', 'table', 'tr', 'td', 'p', 'span', 'li']):
        if _is_in_similar_section(el):
            continue
        t = re.sub(r'\s+', ' ', el.get_text(' ', strip=True))
        if 8 <= len(t) <= 1000 and (re.search(r'(?:C\s*&\s*F|CNF)', t, re.I) or re.search(r'(?:BUY\s*NOW|Total\s*Price|Vehicle\s*Price|Price)', t, re.I)):
            if '$' in t or 'USD' in t.upper():
                candidate_texts.append(t)

    cnf_elems = [t for t in candidate_texts if re.search(r'(?:C\s*&\s*F|CNF)', t, re.I)]
    for t in sorted(cnf_elems, key=len):
        res = _extract_from_scope(t)
        if res:
            return res

    full_txt = re.sub(r'\s+', ' ', soup.get_text(' ', strip=True))
    top_txt = re.split(
        r'\b(?:Similar Vehicles|Recommended Vehicles|You May Also Like|Other Vehicles|Recently Viewed|Customer Reviews)\b',
        full_txt,
        maxsplit=1,
        flags=re.I
    )[0]
    res_top = _extract_from_scope(top_txt[:9000])
    if res_top:
        return res_top

    for t in sorted(candidate_texts, key=len):
        for pat in (
            r'(?:BUY\s*NOW\s*Price|Total\s*Price|Vehicle\s*Price)\s*[:|]?\s*(?:USD\s*)?\$\s*([\d,]+(?:\.\d{2})?)',
            r'(?:USD\s*)?\$\s*([\d,]+(?:\.\d{2})?)'
        ):
            m = re.search(pat, t, re.I)
            if m:
                return f'USD {m.group(1).strip()}'

    for pat in (
        r'(?:BUY\s*NOW\s*Price|Total\s*Price|Vehicle\s*Price)\s*[:|]?\s*(?:USD\s*)?\$\s*([\d,]+(?:\.\d{2})?)',
        r'(?:USD\s*)\$\s*([\d,]+(?:\.\d{2})?)',
        r'\$\s*([\d,]+(?:\.\d{2})?)'
    ):
        m = re.search(pat, top_txt[:9000], re.I)
        if m:
            return f'USD {m.group(1).strip()}'

    return ''

KNOWN_SPEC_LABELS = {
    'ref. no.', 'ref no.', 'mileage', 'odometer', 'year', 'year/month', 'registration year/month',
    'manufacture year/month', 'manufacturing year/month',
    'engine size', 'displacement', 'trans.', 'transmission', 'trans', 'fuel', 'chassis no.',
    'engine code', 'steering', 'model code', 'ext. color', 'location', 'version/class',
    'seats', 'drive', 'drivetrain', 'doors', 'm3', 'dimension', 'weight', 'max loading capacity'
}

def _looks_like_label_or_empty(val, validator=None):
    v = re.sub(r'\s+', ' ', (val or '')).strip()
    if not v:
        return True
    if v.casefold() in KNOWN_SPEC_LABELS:
        return True
    if validator is not None and not validator(v):
        return True
    return False

def _spec_from_table(soup, labels, validator=None):
    for table in soup.find_all('table'):
        if _is_in_similar_section(table):
            continue

        for row in table.find_all('tr'):
            cells = row.find_all(['th', 'td'])
            for idx, cell in enumerate(cells):
                cell_txt = re.sub(r'\s+', ' ', cell.get_text(' ', strip=True)).strip().rstrip(':')
                for lbl in labels:
                    if re.fullmatch(lbl, cell_txt, re.I):
                        if idx + 1 < len(cells):
                            cand = re.sub(r'\s+', ' ', cells[idx + 1].get_text(' ', strip=True)).strip()
                            if not _looks_like_label_or_empty(cand, validator):
                                return cand
                        parent_tr = cell.find_parent('tr')
                        next_tr = parent_tr.find_next_sibling('tr') if parent_tr else None
                        if next_tr:
                            next_cells = next_tr.find_all(['th', 'td'])
                            if idx < len(next_cells):
                                cand2 = re.sub(r'\s+', ' ', next_cells[idx].get_text(' ', strip=True)).strip()
                                if not _looks_like_label_or_empty(cand2, validator):
                                    return cand2
    return ''

def _is_valid_mileage(v):
    return bool(re.search(r'\d[\d,]*\s*km\b', v, re.I)) and not re.fullmatch(r'year|mileage|odometer', v, re.I)

def _is_valid_engine(v):
    return bool(re.search(r'\d[\d,]*\s*(?:cc|l)\b', v, re.I))

def _is_valid_fuel(v):
    return bool(re.fullmatch(r'(?:Petrol|Diesel|Hybrid|Electric|LPG|CNG)(?:\s*/\s*(?:Petrol|Diesel|Hybrid|Electric|LPG|CNG))*', v, re.I))

def _is_valid_drive(v):
    return bool(re.search(r'(?:2\s*wheel\s*drive|4\s*wheel\s*drive|2wd|4wd|awd|ff|fr|mr)', v, re.I))

def _is_valid_steering(v):
    return bool(re.fullmatch(r'(?:Right|Left)(?:\s*Hand)?', v, re.I))

def _is_valid_seats(v):
    return bool(re.search(r'^\d+(?:\s*\(\d+\))?$', v.strip()))

def _is_valid_doors(v):
    return bool(re.fullmatch(r'\d+', v.strip()))

def _is_valid_trans(v):
    return bool(re.search(r'\b(?:Automatic|Manual|CVT|AT|MT|Semi-?Automatic|Tiptronic|DSG)\b', v, re.I)) and not re.fullmatch(r'fuel|trans\.?|transmission|year', v, re.I)

def _is_valid_reg(v):
    return bool(re.search(r'(?:19|20)\d{2}(?:\s*/\s*\d{1,2}|\s*-\s*\d{1,2})?', v))

def _normalize_trans(val):
    v = re.sub(r'\s+', ' ', (val or '')).strip()
    if re.fullmatch(r'AT', v, re.I):
        return 'Automatic'
    if re.fullmatch(r'MT', v, re.I):
        return 'Manual'
    return v

def scrape(url):
    raw, final = get_page(url)
    soup = BeautifulSoup(raw, 'html.parser')

    def meta(*names):
        for n in names:
            x = soup.find('meta', attrs={'property': n}) or soup.find('meta', attrs={'name': n})
            if x and x.get('content'):
                return x['content'].strip()
        return ''

    title = meta('og:title', 'twitter:title') or (soup.title.get_text(' ', strip=True) if soup.title else '')
    title = re.sub(r'^\s*(?:BE\s*FORWARD\s*:\s*)', '', title, flags=re.I).strip()
    title = re.sub(r'\s*[|\-]\s*BE FORWARD.*$', '', title, flags=re.I).strip()

    raw_txt = re.sub(r'\s+', ' ', soup.get_text(' ', strip=True))
    main_txt = re.split(r'\b(?:Similar Vehicles|Recommended Vehicles|You May Also Like|Other Vehicles|Recently Viewed)\b', raw_txt, maxsplit=1, flags=re.I)[0]

    def pick(pattern, scope=main_txt):
        m = re.search(pattern, scope, re.I)
        return m.group(1).strip() if m else ''

    mileage = _spec_from_table(soup, [r'Mileage', r'Odometer'], _is_valid_mileage) or pick(r'(?:Mileage|Odometer)\s*[:|]?\s*([\d,]+\s*km)')
    engine = _spec_from_table(soup, [r'Engine Size', r'Engine size', r'Displacement'], _is_valid_engine) or pick(r'(?:Engine size|Engine Size|Displacement)\s*[:|]?\s*([\d,]+\s*(?:cc|L))')
    fuel = _spec_from_table(soup, [r'Fuel'], _is_valid_fuel) or pick(r'\bFuel\s*[:|]?\s*(Petrol|Diesel|Hybrid|Electric)')
    drive = _spec_from_table(soup, [r'Drive', r'Drivetrain'], _is_valid_drive) or pick(r'\b(?:Drive|Drivetrain)\s*[:|]?\s*(2wheel drive|4wheel drive|2WD|4WD)')
    steering = _spec_from_table(soup, [r'Steering'], _is_valid_steering) or pick(r'\bSteering\s*[:|]?\s*(Right|Left)')
    seats = _spec_from_table(soup, [r'Seats'], _is_valid_seats) or pick(r'\bSeats\s*[:|]?\s*(\d+(?:\s*\(\d+\))?)')
    doors = _spec_from_table(soup, [r'Doors'], _is_valid_doors) or pick(r'\bDoors\s*[:|]?\s*(\d+)')
    trans_raw = _spec_from_table(soup, [r'Transmission', r'Trans\.?', r'Trans'], _is_valid_trans) or pick(r'\b(?:Transmission|Trans\.?)\s*[:|]?\s*(Automatic|Manual|CVT|AT|MT)\b')
    trans = _normalize_trans(trans_raw)
    reg = _spec_from_table(soup, [r'Registration\s*Year/month', r'Year/month', r'Year', r'First Registration'], _is_valid_reg) or pick(r'(?:Registration\s*Year/month|Year/month)\s*[:|]?\s*(20\d{2}/\d{1,2})')
    mfg = _spec_from_table(soup, [r'Manufacture\s*Year/month', r'Manufacturing\s*Year/month', r'Model\s*Year'], _is_valid_reg) or pick(r'(?:Manufacture\s*Year/month|Manufacturing\s*Year/month)\s*[:|]?\s*(20\d{2}/\d{1,2})') or reg

    urls = extract_candidates(soup, final)
    og = image_url(meta('og:image', 'twitter:image'), final)
    return {
        'title': title,
        'images': urls,
        'main_image': urls[0] if urls else og,
        'mileage': mileage,
        'engine': engine,
        'fuel': fuel,
        'drive': drive,
        'steering': steering,
        'seats': seats,
        'doors': doors,
        'trans': trans,
        'reg': reg,
        'mfg': mfg,
        'features': extract_features(soup),
        'price': extract_cnf_price(soup)
    }

def _process_single_gallery_item(idx, u):
    try:
        im = download_image_raw(u)
        if im.width < 420 or im.height < 260:
            return None
        clean = crop_reference_strip(im)
        thumb = clean.copy()
        thumb.thumbnail((420, 315), Image.Resampling.BILINEAR)
        data = 'data:image/jpeg;base64,' + base64.b64encode(jpeg_bytes(thumb, 80, subsampling=2)).decode('ascii')
        return (idx, {
            'name': f'vehicle_{idx+1:02d}.jpg',
            'preview': data,
            'source': u,
            'width': im.width,
            'height': im.height
        })
    except Exception:
        return None

@app.get('/')
def index():
    return render_template('index.html')

@app.get('/api/share-info')
def share_info():
    port = int(os.environ.get('PORT', 5000))
    lan_ip = get_lan_ip()
    return jsonify({
        'local_url': f'http://127.0.0.1:{port}',
        'lan_url': f'http://{lan_ip}:{port}',
        'port': port
    })

@app.post('/api/fetch')
def fetch():
    try:
        return jsonify(scrape((request.json or {}).get('url', '').strip()))
    except Exception as e:
        return jsonify({'error': str(e)}), 400

@app.get('/api/image')
def image_proxy():
    try:
        u = request.args.get('url', '')
        im = download_image_raw(u)
        im = crop_reference_strip(im)
        hd = (request.args.get('hd', '0') or '0').strip() in ('1', 'true', 'yes')
        if hd:
            im = enhance_shiny_hd(im)
        fmt = (request.args.get('fmt', '') or 'jpeg').lower()
        if fmt == 'png':
            return Response(png_bytes(im), mimetype='image/png', headers={'Cache-Control': 'private, max-age=120'})
        q = 96 if hd else 92
        sub = 0 if hd else 1
        return Response(jpeg_bytes(im, q, subsampling=sub), mimetype='image/jpeg', headers={'Cache-Control': 'private, max-age=120'})
    except Exception as e:
        return Response(str(e), status=400)

@app.post('/api/reference-preview')
def reference_preview():
    try:
        d = scrape((request.json or {}).get('url', '').strip())
        urls = []
        seen = set()
        for u in d['images'][:60]:
            if u not in seen:
                seen.add(u)
                urls.append(u)

        results = []
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = {pool.submit(_process_single_gallery_item, i, u): i for i, u in enumerate(urls)}
            for fut in as_completed(futures):
                item = fut.result()
                if item:
                    results.append(item)

        results.sort(key=lambda x: x[0])
        photos = [item[1] for item in results]
        if not photos:
            raise ValueError('Is listing se actual gallery photos fetch nahi ho sakin. BeForward ne images block ki hain ya page ne gallery URLs expose nahi kiye.')
        return jsonify({'photos': photos, 'count': len(photos), 'total_found': len(d['images'])})
    except Exception as e:
        return jsonify({'error': str(e)}), 400

@app.post('/api/reference-download')
def reference_download():
    try:
        urls = (request.json or {}).get('urls', [])
        if not urls:
            raise ValueError('Pehle vehicle photos load karein.')

        def _make_clean(idx, u):
            try:
                im = download_image_raw(u)
                if im.width < 420 or im.height < 260:
                    return None
                clean = crop_reference_strip(im)
                return (idx, jpeg_bytes(clean, 94, subsampling=0))
            except Exception:
                return None

        items = []
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(_make_clean, i, u) for i, u in enumerate(urls[:80])]
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    items.append(res)

        if not items:
            raise ValueError('Koi valid vehicle photo process nahi hui.')

        items.sort(key=lambda x: x[0])
        mem = BytesIO()
        with zipfile.ZipFile(mem, 'w', zipfile.ZIP_DEFLATED) as z:
            for out_idx, (_, img_bytes) in enumerate(items):
                z.writestr(f'vehicle_{out_idx+1:02d}_clean.jpg', img_bytes)
        mem.seek(0)
        return send_file(mem, mimetype='application/zip', as_attachment=True, download_name='vehicle_photos_reference_removed.zip')
    except Exception as e:
        return jsonify({'error': str(e)}), 400

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    lan_ip = get_lan_ip()
    print('=' * 56)
    print('  TRITON VEHICLE PROMO SERVER RUNNING')
    print(f'  Local Access : http://127.0.0.1:{port}')
    print(f'  Wi-Fi / LAN  : http://{lan_ip}:{port}')
    print('  Internet Share: Run SHARE_ONLINE.bat for public link!')
    print('=' * 56)
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
