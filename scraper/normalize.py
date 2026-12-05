"""
SKU 归一化、去重和异常值熔断（各采集脚本共用）。

- 固态硬盘：按 ssd_catalog.json 的型号字典把不同卖家、不同标题的商品归成一款（品牌 + 核心型号 + 容量），
  顺带打上 接口（PCIe 4.0 / 5.0）、颗粒（TLC+DRAM / 无缓 TLC / QLC）、散热马甲 三个标签。
- 显卡 / CPU / 内存：从标题里取 系列名 / 型号 / 料号 作为归一化主键。
- dedup_min：同一主键只留最低价。
- fence：异常值熔断。高于中位数 2 倍、并且超出 Q3 + 1.5×IQR 的报价剔除（两个条件都满足才剔，
  价位本来就分散的品类不会误伤）；低于中位数 0.4 倍、并且低于 Q1 − 1.5×IQR 的也剔除（多半是配件或串类）。
"""
import json
import os
import re
import statistics

HERE = os.path.dirname(os.path.abspath(__file__))
SSD_CATALOG = os.path.join(HERE, 'ssd_catalog.json')

_CAT = None


def ssd_catalog():
    global _CAT
    if _CAT is None:
        with open(SSD_CATALOG, encoding='utf-8') as f:
            raw = json.load(f)
        models = []
        for m in raw['models']:
            m = dict(m)
            m['_re'] = re.compile(m['match'], re.I)
            m['_cn'] = re.compile(m['cn_match'], re.I) if m.get('cn_match') else m['_re']
            m['_hs'] = re.compile(m['hs_parts'], re.I) if m.get('hs_parts') else None
            models.append(m)
        _CAT = {'models': models, 'by_key': {m['key']: m for m in models},
                'benchmarks': raw.get('benchmarks', {}), 'promos': raw.get('promos', {})}
    return _CAT


# ---------------- 固态硬盘 ----------------
# 石墨烯散热贴（graphene heat spreader / label）不算散热马甲
HS_RE = re.compile(r'(?<!graphene\s)(?<!graphene\s\s)heat\s*-?\s*sink(?!\s*label)|\bw/\s*HS\b|'
                   r'with\s+(?:an?\s+)?(?:air\s+)?cooler|散热马甲|带散热|散热片|马甲', re.I)
PCIE5_RE = re.compile(r'gen\s*\.?\s*5(?:\.0)?\b|pci-?\s*e\s*(?:gen\s*)?5(?:\.0)?\b|pcie5|5\.0\s*x\s*4', re.I)
PCIE4_RE = re.compile(r'gen\s*\.?\s*4(?:\.0)?\b|pci-?\s*e\s*(?:gen\s*)?4(?:\.0)?\b|pcie4|4\.0\s*x\s*4|gen4x4', re.I)
PCIE3_RE = re.compile(r'gen\s*\.?\s*3(?:\.0)?\b|pci-?\s*e\s*(?:gen\s*)?3(?:\.0)?\b|pcie3', re.I)
_CAP_RE = re.compile(r'(?<![\d.])(\d{1,2})\s*(?:TB|T|To)(?![a-z])|(?<![\d.])(\d{3,4})\s*GB?(?![a-z])', re.I)

EN_BRANDS = {
    'wd': 'WD', 'western': 'WD', 'wd_black': 'WD', 'wdblack': 'WD', 'sandisk': 'SanDisk', 'samsung': 'Samsung',
    'crucial': 'Crucial', 'kingston': 'Kingston', 'lexar': 'Lexar', 'teamgroup': 'Teamgroup', 'team': 'Teamgroup',
    't-force': 'Teamgroup', 'seagate': 'Seagate', 'corsair': 'Corsair', 'sabrent': 'Sabrent', 'adata': 'ADATA',
    'xpg': 'ADATA', 'solidigm': 'Solidigm', 'sk': 'SK hynix', 'pny': 'PNY', 'msi': 'MSI', 'gigabyte': 'GIGABYTE',
    'aorus': 'GIGABYTE', 'acer': 'Acer', 'predator': 'Acer', 'kioxia': 'KIOXIA', 'patriot': 'Patriot',
    'silicon': 'Silicon Power', 'verbatim': 'Verbatim', 'transcend': 'Transcend', 'micron': 'Micron',
    'asus': 'ASUS', 'rog': 'ASUS', 'zotac': 'ZOTAC', 'sapphire': 'Sapphire', 'xfx': 'XFX', 'powercolor': 'PowerColor',
    'asrock': 'ASRock', 'nvidia': 'NVIDIA', 'amd': 'AMD', 'intel': 'Intel', 'gainward': 'Gainward', 'palit': 'Palit',
    'inno3d': 'INNO3D', 'galax': 'GALAX', 'g.skill': 'G.SKILL', 'gskill': 'G.SKILL', 'klevv': 'KLEVV',
}
_NOISE_PREFIX = re.compile(r'^\s*(?:brand\s+new|new(?:\s+\d{4})?|open\s*box)\s*[,\-–:]*\s*', re.I)


def clean_title(title):
    return _NOISE_PREFIX.sub('', re.sub(r'\s+', ' ', title or '')).strip()


def en_brand(title):
    t = clean_title(title)
    first = re.split(r'[\s,]+', t, maxsplit=1)[0].lower().strip('-')
    if first.startswith('wd'):
        return 'WD'
    return EN_BRANDS.get(first, t.split(' ', 1)[0] if t else '?')


def capacity(title):
    for m in _CAP_RE.finditer(title or ''):
        if m.group(1):
            return f'{int(m.group(1))}TB'
        gb = int(m.group(2))
        if gb >= 960:
            return f'{round(gb / 1000)}TB'
    return None


def pcie_gen(title):
    if PCIE5_RE.search(title):
        return '5.0'
    if PCIE4_RE.search(title):
        return '4.0'
    if PCIE3_RE.search(title):
        return '3.0'
    return None


_STOP = set('nvme m.2 m2 2280 pcie pci-e pci express gen gen4 gen5 gen3 x4 4.0 5.0 3.0 internal ssd solid state '
            'drive hard with and the up to read write speed speeds gaming for pc desktop 3d nand tlc qlc ssds '
            'nvme™ ssd™ retail new edition series disk disque'.split())


def generic_key(title, brand):
    """字典里没有的型号：品牌 + 标题里前几个有区分度的词。"""
    t = clean_title(title).lower()
    t = re.split(r'\s[-–|]\s|[,(（|]', t)[0]
    t = re.sub(r'(?<![\d.])\d+(?:\.\d+)?\s*(?:tb|gb|t|to)\b', ' ', t)
    t = re.sub(r'[\d,]+\s*mb/?s', ' ', t)
    words = [w for w in re.findall(r'[a-z0-9一-鿿][a-z0-9._\-一-鿿]*', t)
             if w not in _STOP and w != brand.lower() and not w.startswith(brand.lower()[:3])]
    return f"{brand.lower()}:{' '.join(words[:4])}"


_CN_MODEL_TOKEN = re.compile(r'[A-Za-z]+[\s-]?\d{2,}[A-Za-z0-9+\-]*|\d{3,}[A-Za-z][A-Za-z0-9]*')
_CN_SKIP = re.compile(r'^(?:pci-?e|nvme|gen|ddr|mb|gb|tb|usb|type)', re.I)


def cn_generic_key(title, brand):
    """国内标题：品牌 + 第一个像型号的词（如 NV3000-Q、Ti600、N3500）；没有就用接口代替。"""
    for tok in _CN_MODEL_TOKEN.findall(title or ''):
        if not _CN_SKIP.match(tok) and not re.fullmatch(r'\d+\s*(?:MB|GB|TB|T)', tok, re.I):
            return f'{brand}:{tok.replace(" ", "").lower()}'
    return f'{brand}:pcie{pcie_gen(title) or "?"}'


def ssd_info(title, cap=None, cn=False, brand=None, extra=''):
    """返回 {model, label, brand, cap, hs, pcie, nand, nand_note, key, vkey}。
    key = 型号 + 容量（马甲版和裸条版合并，用于大盘去重）；vkey 再区分带马甲（细节列表里分开显示）。
    extra = 商品描述（含料号），只用来认型号 / 料号，不用来判断马甲（描述里常写“石墨烯散热贴”）。"""
    cat = ssd_catalog()
    full = f'{title or ""} {extra or ""}'
    m = next((x for x in cat['models'] if (x['_cn'] if cn else x['_re']).search(full)), None)
    cap = cap or capacity(title)
    hs = bool(HS_RE.search(title or '') or (m and m['_hs'] and m['_hs'].search(full)))
    pcie = (m or {}).get('pcie') or pcie_gen(full)
    nand = None
    if m:
        nand = (m.get('nand_by_cap') or {}).get(cap, m.get('nand'))
    if not nand and re.search(r'\bQLC\b', title or '', re.I):
        nand = 'QLC'
    b = m['brand'] if m else (brand or en_brand(title))
    if m:
        base = m['key']
    else:
        base = cn_generic_key(title, b) if cn else generic_key(title, b)
    key = f'{base}|{cap}'
    return {'model': m['key'] if m else None, 'label': m['label'] if m else None, 'brand': b, 'cap': cap,
            'hs': hs, 'pcie': pcie, 'nand': nand, 'nand_note': (m or {}).get('nand_note'),
            'key': key, 'vkey': key + ('|hs' if hs else '')}


def short_label(label, brand):
    """'Samsung 990 PRO' → '990 PRO'（品牌另有一栏显示）；'WD_BLACK SN850X' 这种品牌连写的保持原样。"""
    if label and brand and label.lower().startswith(brand.lower() + ' '):
        return label[len(brand) + 1:]
    return label


def ssd_tags(info):
    return {k: info[k] for k in ('pcie', 'nand', 'hs') if info.get(k) is not None}


def index_eligible(info, rule):
    """大盘规则：exclude_nand / exclude_pcie 里的颗粒、接口不计入大盘（只在细节里显示）。"""
    if not rule:
        return True
    if info.get('nand') in (rule.get('exclude_nand') or []):
        return False
    if info.get('pcie') in (rule.get('exclude_pcie') or []):
        return False
    return True


def frontend_meta():
    """给网页用的基准池和促销节点（带型号名和已核实的规格）。"""
    cat = ssd_catalog()
    bm = {}
    for key, lst in cat['benchmarks'].items():
        if key.startswith('_'):
            continue
        out = []
        for b in lst:
            m = cat['by_key'].get(b['model'], {})
            cap = '4TB' if key == 'ssd4t' else '2TB' if key == 'ssd2t' else None
            peer = cat['by_key'].get(b.get('cn_peer') or '', {})
            out.append({**{k: v for k, v in b.items()}, 'label': m.get('label', b['model']),
                        'pcie': m.get('pcie'), 'nand': (m.get('nand_by_cap') or {}).get(cap, m.get('nand')),
                        'nand_note': m.get('nand_note'), 'cn_peer_label': peer.get('label')})
        bm[key] = out
    return {'benchmarks': bm, 'promos': (cat.get('promos') or {}).get('windows', [])}


# ---------------- 显卡 / CPU / 内存 ----------------
_GPU_NOISE = re.compile(
    r'\b(?:nvidia|amd|intel|geforce|radeon|arc|rtx|rx|graphics?|card|video|gaming|gddr\d*x?|\d+\s*g[b]?|'
    r'pci-?e(?:\s*\d(?:\.\d)?)?|edition|dlss\s*\d?|ray\s*tracing|triple|dual|quad|fans?|\d+-?bit|hdmi|dp|'
    r'displayport|oc|o\d+g|the|with|and|ti|xt|gre|super|black|white|rgb|argb|sff-ready|sff|ready)\b', re.I)


def gpu_key(title, model_re):
    """显卡：品牌 + 系列名（去掉芯片型号、显存、OC 等），如 'msi:ventus 3x'。"""
    t = clean_title(title)
    brand = en_brand(t)
    rest = re.sub(model_re, ' ', t, flags=re.I) if model_re else t
    rest = re.split(r'[,(（|]|\s[-–]\s', rest)[0]
    rest = _GPU_NOISE.sub(' ', rest)
    words = [w for w in re.findall(r'[a-z0-9][a-z0-9+\-]*', rest.lower())
             if w != brand.lower() and not re.fullmatch(r'\d{4}', w)]
    return brand, f"{brand.lower()}:{' '.join(words[:3])}"


def cpu_key(title):
    m = re.search(r'Ryzen\s*([3579])\s*(\d{4}X3D\d?|\d{4}[A-Z]{0,2})', title or '', re.I)
    if m:
        return f'ryzen{m.group(1)}-{m.group(2).lower()}'
    m = re.search(r'Ultra\s*([579])\s*(\d{3}[A-Z]{0,2})', title or '', re.I)
    if m:
        return f'ultra{m.group(1)}-{m.group(2).lower()}'
    return None


_PART_RE = re.compile(r'\b(?=[A-Z0-9/-]*\d)(?=[A-Z0-9/-]*[A-Z])[A-Z0-9][A-Z0-9/-]{7,}[A-Z0-9]\b')
_NOT_PART = re.compile(r'^(?:DDR\d|PC\d|LPDDR\d)|MHZ$|MT/S$|^\d+GB|^CL\d|^\d+X\d+GB?$|GBX\d$', re.I)


def part_number(title):
    cands = [c for c in _PART_RE.findall((title or '').upper()) if not _NOT_PART.search(c)]
    return max(cands, key=len) if cands else None


def ram_key(title):
    brand = en_brand(title)
    pn = part_number(title)
    return f'{brand.lower()}:{pn.lower()}' if pn else generic_key(title, brand)


# ---------------- 去重 / 熔断 ----------------
def dedup_min(rows, key, price=lambda r: r['price']):
    """同一主键只留最低价（返回列表，顺序按价格）。"""
    best = {}
    for r in rows:
        k = key(r)
        if k not in best or price(r) < price(best[k]):
            best[k] = r
    return sorted(best.values(), key=price)


def fence(rows, price=lambda r: r['price'], hi=2.0, lo=0.4, min_n=4):
    """异常值熔断。返回 (保留, 剔除)。样本不足 min_n 条时不动。"""
    rows = list(rows)
    if len(rows) < min_n:
        return rows, []
    vals = sorted(price(r) for r in rows)
    med = statistics.median(vals)
    q1, _, q3 = statistics.quantiles(vals, n=4, method='inclusive')
    iqr = q3 - q1
    upper = max(hi * med, q3 + 1.5 * iqr)
    lower = min(lo * med, q1 - 1.5 * iqr)
    keep, drop = [], []
    for r in rows:
        (keep if lower <= price(r) <= upper else drop).append(r)
    return keep, drop
