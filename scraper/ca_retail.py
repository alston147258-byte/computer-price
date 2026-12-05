"""
加拿大自营零售价（内存 / 固态 / CPU / 当前在售显卡）。

渠道（都只取零售商自营、有货的商品）：
  - Best Buy 加拿大：站内搜索接口 /api/v2/json/search 取商品和标价，再用 /ecomm-api/availability 查
    卖家和库存，只留 sellerId = bbyca（Sold and Shipped by Best Buy）且能下单 / 门店取货的。
    （robots.txt 只禁止网页搜索页 /en-ca/search，不禁止这两个接口。）
  - Canada Computers：搜索页自己用的 JSON（/en/search?s=..&ajaxtrue=1&onlyjson=1），全部是自营，
    带线上 / 门店库存；只留有货、非开箱品。
  - Memory Express：整站在 Cloudflare 人机验证后面（返回 403 "Just a moment..."），不接入，也不绕过。

每个品类：
  1. 标题过滤（include 全部命中、exclude 不命中，价格在合理区间）；
  2. SKU 归一化（固态按 ssd_catalog.json，显卡 / CPU / 内存按系列名 / 型号 / 料号）；
  3. 同一款只取所有渠道里最低的有效自营现货价；
  4. 异常值熔断（normalize.fence）；
  5. 大盘 = 剩下各款价格的中位数（固态 4TB 只算 PCIe 4.0 的 TLC 盘，QLC / PCIe 5.0 只在细节里显示）。
"""
import json
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request

import fetch_prices as fp
import normalize as nz

SOURCE = '加拿大自营零售价（Best Buy 自营 + Canada Computers）'
OLD_BB_SOURCE = 'Best Buy 加拿大（含第三方卖家，旧口径）'
OLD_GPUPRIX_CA_SOURCE = 'GPUPrix（amazon.ca，含第三方卖家，旧口径）'
BB, CC = 'bestbuy.ca', 'canadacomputers.com'
STORE_LABEL = {BB: 'Best Buy', CC: 'Canada Computers'}

# 整机 / 笔记本 / 配件 / 套装 / 开箱二手，各品类共用
COMMON_EXCLUDE = (r'laptop|notebook|chromebook|desktop\s*(?:pc|computer)|gaming\s*(?:pc|desktop)|mini\s*pc|'
                  r'all-in-one|\btower\b|win\s*11|win11[hp]?|\bw11[hp]?\b|windows\s*11|open\s*-?\s*box|refurb|'
                  r'renewed|\bused\b|pre-?owned|bundle|combo|\s[+&]\s|motherboard|\bmobo\b')
GPU_EXCLUDE = (r'water\s*-?block|backplate|bracket|riser|\bcable\b|\bpsu\b|power\s*supply|-?\s*watt\b|'
               r'\s[&+]\s|\bw/|with\s+\d+\s*-?\s*w\b|\bRAM\b|ultra\s*[579]\s*-?\s*2\d\d|ryzen|core\s*i\d|'
               r'threadripper|legion|raider|stealth|predator|nitro\s*\d|aorus\s*master\s*1[68]|omen')
SSD_EXCLUDE = (r'external|portable|enclosure|\busb\b|thunderbolt|\b22(?:30|42)\b|\bSATA\b|2\.5"|'
               r'(?<!single\s)\b(?:2|3|4|two)\s*-?\s*pack\b|\bOEM\b|enterprise|data\s*cent|\bU\.2\b|'
               r'non-?sed|client\s+ssd|micron\s+\d{4}|\bPM9[A-C]1|for\s+ps5|\bRAM\b')

UA = fp.UA


def get_json(url, referer, xhr=False):
    headers = {'User-Agent': UA, 'Accept': 'application/json, text/javascript, */*; q=0.01',
               'Accept-Language': 'en-CA,en;q=0.9', 'Referer': referer}
    if xhr:
        headers['X-Requested-With'] = 'XMLHttpRequest'
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                body = r.read().decode('utf-8', 'replace')
            if body.lstrip().startswith('<'):
                # 拿到的是网页（多半是人机验证页），不是数据：照规矩停下，不重试绕过
                raise fp.SiteBlocked(f'{urllib.parse.urlsplit(url).netloc} 返回了网页而不是数据（可能是人机验证）')
            return json.loads(body)
        except fp.SiteBlocked:
            raise
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise fp.SiteBlocked(f'{urllib.parse.urlsplit(url).netloc} 返回 {e.code}')
            last = e
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
            last = e
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f'请求失败 {url}: {last}')


# ---------------- 渠道 ----------------
def search_bestbuy(query):
    url = 'https://www.bestbuy.ca/api/v2/json/search?' + urllib.parse.urlencode(
        {'query': query, 'lang': 'en-CA', 'pageSize': 48})
    data = get_json(url, 'https://www.bestbuy.ca/')
    out = []
    for p in data.get('products', []):
        price = p.get('salePrice') or 0
        if not price:
            continue
        out.append({'store': BB, 'id': f"bb{p['sku']}", 'sku': str(p['sku']), 'title': p.get('name', ''), 'desc': '',
                    'price': float(price), 'regular': p.get('regularPrice'),
                    'first_party': not p.get('isMarketplace'), 'in_stock': None,
                    'url': 'https://www.bestbuy.ca' + (p.get('productUrl') or '')})
    return out


def bestbuy_stock(skus, gap):
    """{sku: (Best Buy 自营?, 可下单或可门店取货?)}"""
    res = {}
    skus = list(dict.fromkeys(skus))
    for i in range(0, len(skus), 40):
        chunk = skus[i:i + 40]
        url = 'https://www.bestbuy.ca/ecomm-api/availability/products?' + urllib.parse.urlencode({
            'accept': 'application/vnd.bestbuy.simpleproduct.v1+json', 'accept-language': 'en-CA',
            'locations': '', 'postalCode': 'V6B', 'skus': '|'.join(chunk)})
        d = get_json(url, 'https://www.bestbuy.ca/')
        for a in d.get('availabilities', []):
            ship, pick = a.get('shipping') or {}, a.get('pickup') or {}
            res[str(a.get('sku'))] = (a.get('sellerId') == 'bbyca',
                                      bool(ship.get('purchasable') or pick.get('purchasable')))
        time.sleep(gap)
    return res


def search_cc(query, pages, gap):
    out = []
    ref = 'https://www.canadacomputers.com/en/search?' + urllib.parse.urlencode({'s': query})
    for pg in range(1, pages + 1):
        d = get_json(ref + '&' + urllib.parse.urlencode({'page': pg, 'ajaxtrue': 1, 'onlyjson': 1}), ref, xhr=True)
        ps = d.get('products') or []
        for p in ps:
            sa = p.get('stock_availability') or {}
            price = p.get('price_amount') or 0
            if not price:
                continue
            out.append({'store': CC, 'id': f"cc{p['id_product']}", 'title': p.get('name', ''),
                        'desc': p.get('description_short', ''), 'price': float(price),
                        'regular': p.get('regular_price_amount'), 'first_party': True,
                        'in_stock': bool(sa.get('online') or sa.get('retail')), 'url': p.get('url', '')})
        pc = (d.get('pagination') or {}).get('pages_count') or 1
        if not ps or pg >= pc:
            break
        time.sleep(gap)
    return out


# ---------------- 品类规则 ----------------
def offer_ok(c, title, price):
    """标题 / 价格过滤。title 用商品名（不含描述，避免描述里的“兼容 1TB/2TB”之类串类）。"""
    if not (c.get('min_price', 0) <= price <= c.get('max_price', 1e9)):
        return False
    if not all(re.search(p, title, re.I) for p in c['include']):
        return False
    if re.search(COMMON_EXCLUDE, title, re.I):
        return False
    kind = c.get('kind')
    if kind == 'ssd' and re.search(SSD_EXCLUDE, title, re.I):
        return False
    if kind == 'gpu' and (re.search(GPU_EXCLUDE, title, re.I) or fp._BUNDLE_RE.search(title)):
        return False
    if c.get('exclude') and re.search(c['exclude'], title, re.I):
        return False
    return True


def describe(c, title, desc=''):
    """归一化：返回 {key（大盘去重用）, vkey（细节条目用）, brand, label, tags, model}"""
    kind = c.get('kind')
    if kind == 'ssd':
        info = nz.ssd_info(title, cap=c.get('capacity'), extra=desc)
        return {'key': info['key'], 'vkey': info['vkey'], 'brand': info['brand'], 'label': info['label'],
                'model': info['model'], 'tags': nz.ssd_tags(info), 'info': info}
    if kind == 'gpu':
        brand, k = nz.gpu_key(title, c['include'][0])
        return {'key': k, 'vkey': k, 'brand': brand, 'label': None, 'model': None, 'tags': {}}
    brand = nz.en_brand(title)
    if kind == 'cpu':
        k = nz.cpu_key(title) or nz.generic_key(title, brand)
    else:
        k = nz.ram_key(f'{title} {desc}')
    return {'key': k, 'vkey': k, 'brand': brand, 'label': None, 'model': None, 'tags': {}}


def build(c, offers):
    """offers（已过滤、有货、自营）→ (细节条目 [{vkey, best, offers, d}], 大盘值, 用了几款, 熔断掉的款)"""
    for o in offers:
        o['d'] = describe(c, o['title'], o.get('desc', ''))
    # 同一款（马甲版 / 裸条版合并）取最低价，用来熔断和算大盘
    per_key = nz.dedup_min(offers, key=lambda o: o['d']['key'])
    keep, drop = nz.fence(per_key)
    dropped = {o['d']['key'] for o in drop}
    rule = c.get('index')
    idx_rows = [o for o in keep if c.get('kind') != 'ssd' or nz.index_eligible(o['d']['info'], rule)]
    value = statistics.median(o['price'] for o in idx_rows) if idx_rows else None
    # 细节条目：区分马甲版，熔断掉的型号不跟踪
    variants = {}
    for o in sorted(offers, key=lambda o: o['price']):
        if o['d']['key'] in dropped:
            continue
        variants.setdefault(o['d']['vkey'], []).append(o)
    rows = [{'vkey': vk, 'best': lst[0], 'offers': lst, 'd': lst[0]['d']} for vk, lst in variants.items()]
    rows.sort(key=lambda r: r['best']['price'])
    return rows, value, len(idx_rows), [o['d']['key'] for o in drop]


def item_model_text(c, r):
    d, o = r['d'], r['best']
    store = STORE_LABEL.get(o['store'], o['store'])
    if c.get('kind') == 'ssd':
        name = nz.short_label(d['label'], d['brand']) if d['label'] else nz.clean_title(o['title'])
        return f"{name} {c.get('capacity', '')}{' · 带马甲' if d['tags'].get('hs') else ''} · {store}".strip()
    t = nz.clean_title(o['title'])
    first, _, rest = t.partition(' ')
    return f"{(rest or t)[:70]} · {store}"


def benchmarks_for(key):
    out = {}
    for b in (nz.ssd_catalog()['benchmarks'].get(key) or []):
        out[b['model']] = b
    return out


# ---------------- 主流程 ----------------
def category_list(conf):
    """sources.json 里的内存 / 固态 / CPU，加上 gpus.json 里 ca_retail=true 的显卡。"""
    cats = [dict(c) for c in conf['items']]
    g_conf = conf.get('gpu', {})
    for g in fp.load_gpu_catalog():
        if not g.get('ca_retail'):
            continue
        inc = [g['match']]
        cats.append({'key': g['key'], 'kind': 'gpu', 'queries': [g['name']],
                     'include': inc, 'exclude': g.get('gpuprix_exclude'),
                     'min_price': g_conf.get('min_price', 150), 'max_price': g_conf.get('max_price', 30000),
                     'cc_pages': g_conf.get('cc_pages', 2), 'gpu': g})
    return cats


def run(conf, history, day, log=fp.log):
    """采集所有品类，写入 history。返回 (大盘顺序, {渠道: (成功?, 错误信息)})。"""
    ents = history['entities']
    gap = conf.get('gap', 3)
    status = {BB: (True, ''), CC: (True, '')}
    blocked = set()
    order = []

    def safe(store, fn, *a):
        if store in blocked:
            return []
        try:
            return fn(*a)
        except fp.SiteBlocked as e:
            blocked.add(store)
            status[store] = (False, str(e))
            log(f'[加拿大自营] {STORE_LABEL[store]} 停止：{e}（不绕过）')
        except Exception as e:
            status[store] = (False, str(e))
            log(f'[加拿大自营] {STORE_LABEL[store]} 失败：{e}')
        return []

    for c in category_list(conf):
        cid = f"ca-{c['key']}"
        order.append(cid)
        offers = {}
        queries = list(c.get('queries') or [])
        bench = benchmarks_for(c['key']) if c.get('bench') else {}
        bench_queries = [b['part'] for b in bench.values()]
        for q in queries + bench_queries:
            for o in safe(BB, search_bestbuy, q):
                offers.setdefault(o['id'], o)
            time.sleep(gap)
        for q in (c.get('cc_queries') or queries) + bench_queries:
            pages = 1 if q in bench_queries else c.get('cc_pages', 2)
            for o in safe(CC, search_cc, q, pages, gap):
                offers.setdefault(o['id'], o)
            time.sleep(gap)
        cand = [o for o in offers.values() if o['first_party'] and offer_ok(c, o['title'], o['price'])]
        bb_skus = [o['sku'] for o in cand if o['store'] == BB]
        if bb_skus:
            stock = safe(BB, bestbuy_stock, bb_skus, gap) or {}
            for o in cand:
                if o['store'] == BB:
                    own, ok = stock.get(o['sku'], (False, False))
                    o['first_party'], o['in_stock'] = own, ok
        good = [o for o in cand if o['first_party'] and o['in_stock']]
        if not good:
            log(f"[加拿大自营] {c['key']}: 没有符合条件的自营现货")
            continue
        rows, value, n_idx, dropped = build(c, good)
        if value is None:
            log(f"[加拿大自营] {c['key']}: 有 {len(rows)} 款，但没有计入大盘的型号")
            continue

        idx = ents.setdefault(cid, {})
        if c.get('gpu'):
            g = c['gpu']
            idx.update({'group': fp.gpu_group(g), 'name': g['name'], 'code': g['key'].upper(), 'spec': g['spec'],
                        'compare': g['key']})
        idx.update(c.get('meta') or {})
        # 旧口径（Best Buy 含第三方 / amazon.ca）的历史区间由 sanity.migrate 标成单独来源，这里只写今天
        idx.update({'kind': 'index', 'region': 'CA', 'currency': 'CAD', 'decimals': 0, 'index_mode': 'median',
                    'source': SOURCE, 'url': 'https://www.canadacomputers.com/', 'samples': n_idx,
                    'method': c.get('method') or '各款取最低有效自营现货价（同款多渠道 / 多 SKU 只算一次），剔除离群价后取中位数'})
        fp.merge_price(idx, day, fp.r2(value))

        # 细节条目：基准池型号优先，其余按价格
        bench_models = set(bench)
        rows.sort(key=lambda r: (r['d'].get('model') not in bench_models, r['best']['price']))
        for r in rows[:conf.get('max_items', 30)]:
            o, d = r['best'], r['d']
            iid = f"{cid}.n{fp.hash_url(r['vkey']):x}"
            it = ents.setdefault(iid, {})
            b = bench.get(d.get('model')) if not d['tags'].get('hs') else None
            it.update({'kind': 'item', 'cat': cid, 'region': 'CA', 'brand': d['brand'],
                       'model': item_model_text(c, r), 'fullname': o['title'], 'url': o['url'],
                       'store': STORE_LABEL.get(o['store'], o['store']), 'currency': 'CAD', 'decimals': 0,
                       'seen': day, 'norm': r['vkey'],
                       'offers': [{'store': STORE_LABEL.get(x['store'], x['store']), 'price': fp.r2(x['price']),
                                   'url': x['url']} for x in r['offers'][:4]]})
            if d['tags']:
                it['tags'] = d['tags']
            if d.get('info') and d['info'].get('nand_note'):
                it['nand_note'] = d['info']['nand_note']
            if b:
                it['bench'] = {k: b[k] for k in ('group', 'part', 'anchor_cad', 'target_cad', 'note') if k in b}
            else:
                it.pop('bench', None)
            fp.merge_price(it, day, fp.r2(o['price']))
        n_bb = sum(1 for o in good if o['store'] == BB)
        log(f"[加拿大自营] {c['key']}: 自营现货 {len(good)} 条（Best Buy {n_bb} / CC {len(good) - n_bb}），"
            f"归一化后 {len(rows)} 款，计入大盘 {n_idx} 款，中位价 C${fp.r2(value)}"
            + (f"；熔断 {len(dropped)} 款：{', '.join(dropped)}" if dropped else ''))
    return order, status
