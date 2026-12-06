"""
历史数据把关：每次采集后跑一遍，删掉明显不对的K线（删掉的日子由估算灰带补）。

1. 单日异常：和前后各 7 根K线（30 天内）的中位数相比，高出 2.5 倍或低于 0.4 倍。
2. PCPartPicker 读图的“图边掉价”：PCPartPicker 段最后 3 天比前 7 天中位数低 20% 以上
   （折线画到图表边缘时会往下掉，读数偏低）。
3. 加拿大 vs 美国：同一型号同一天，加拿大价折成美元后是美国的 2.2 倍以上或一半以下，
   而且加拿大当天报价不到 3 条（多半是停产型号只剩 Amazon 第三方高价卖家）。

另有一次性的 migrate()（每个迁移只做一次，记在 history['migrations']），在采集写入今天的数据之前运行。
"""
import datetime as dt
import json
import statistics


def _d(s):
    return dt.date.fromisoformat(s)


def _rate(fx, day):
    """1 美元 = ? 加元（取当天或之前最近一天的欧洲央行汇率）"""
    if not fx:
        return None
    keys = [k for k in fx if k <= day] or sorted(fx)[:1]
    r = fx[max(keys)]
    return r['USD'] / r['CAD']


def clean(history, log=print):
    ents = history.get('entities', {})
    fx = history.get('fx') or {}
    removed = {}

    def drop(e, days, why):
        if not days:
            return
        e['bars'] = [b for b in e['bars'] if b[0] not in days]
        pm = e.get('points_meta') or {}
        for d in days:
            pm.pop(d, None)
        removed.setdefault(why, 0)
        removed[why] += len(days)

    idx = {k: e for k, e in ents.items() if e.get('kind') == 'index' and e.get('bars')}
    for k, e in idx.items():
        bars = e['bars']
        bad = set()
        for i, b in enumerate(bars):
            t = _d(b[0])
            win = [x[4] for x in bars[max(0, i - 7): i] + bars[i + 1: i + 8]
                   if abs((_d(x[0]) - t).days) <= 30 and x[4] > 0]
            if len(win) >= 4:
                med = statistics.median(win)
                if med > 0 and not 0.4 <= b[4] / med <= 2.5:
                    bad.add(b[0])
        for s in e.get('segments', []):
            if not s['source'].startswith('PCPartPicker'):
                continue
            seg = [b for b in bars if s['from'] <= b[0] <= s['to']]
            if len(seg) < 10:
                continue
            base = statistics.median(b[4] for b in seg[-10:-3])
            for b in seg[-3:]:
                if b[4] < 0.8 * base:
                    bad.add(b[0])
        drop(e, bad, '单日异常 / 图边掉价')

    for k, e in idx.items():
        if not k.startswith('ca-'):
            continue
        us = idx.get('us-' + k[3:])
        if not us:
            continue
        # 只比 GPUPrix 实时采集的日子：PCPartPicker 读图那几年两边都可能有读数误差，不能拿一边去判另一边
        def in_hist(ent, day):
            return any(s['from'] <= day <= s['to'] for s in ent.get('segments', []))
        us_bars = [(_d(b[0]), b[4]) for b in us['bars'] if not in_hist(us, b[0])]
        items = [x for x in ents.values() if x.get('kind') == 'item' and x.get('cat') == k]
        bad = set()

        def us_near(day):
            t = _d(day)
            near = [(abs((d - t).days), v) for d, v in us_bars if abs((d - t).days) <= 7]
            return min(near)[1] if near else None
        for b in e['bars']:
            if in_hist(e, b[0]):
                continue
            u = us_near(b[0])
            r = _rate(fx, b[0])
            if not u or not r:
                continue
            ratio = b[4] / r / u
            if 0.5 <= ratio <= 2.2:
                continue
            n = sum(1 for x in items if any(y[0] == b[0] for y in x.get('bars', [])))
            if n < 3:
                bad.add(b[0])
        drop(e, bad, '加拿大报价太少且和美国价差过大')
    for why, n in removed.items():
        log(f'[把关] {why}：删掉 {n} 根K线')
    return removed


MIGRATION_CA_RETAIL = '2026-12-ca-retail'


def _own_days(e):
    """本站自己采集的日子（不在任何外部历史区间里、也不是单点来源）。"""
    segs = e.get('segments') or []
    pm = e.get('points_meta') or {}
    return [b[0] for b in e.get('bars', []) if b[0] not in pm and not any(s['from'] <= b[0] <= s['to'] for s in segs)]


def _rebuild(e, values, source, log, cid):
    """values: {日期: 新收盘价 或 None(删掉)}。把这些日子改写成单独的来源区间（开盘接区间内前一天收盘）。"""
    days = sorted(values)
    if not days:
        return
    bars = [b for b in e['bars'] if not (b[0] in values and values[b[0]] is None)]
    prev = None
    kept = []
    for b in bars:
        if b[0] in values and values[b[0]] is not None:
            c = values[b[0]]
            o = prev if prev is not None else c
            b[:] = [b[0], o, max(o, c), min(o, c), c]
            prev = c
            kept.append(b[0])
    e['bars'] = bars
    if kept:
        segs = [s for s in e.get('segments', []) if s['source'] != source]
        segs.append({'from': kept[0], 'to': kept[-1], 'source': source})
        e['segments'] = sorted(segs, key=lambda s: s['from'])
        # 区间之后的第一根K线：开盘不跨来源衔接
        after = [b for b in e['bars'] if b[0] > kept[-1]]
        if after:
            b = after[0]
            b[1], b[2], b[3] = b[4], max(b[2], b[4]), min(b[3], b[4])
    removed = sum(1 for v in values.values() if v is None)
    log(f'[迁移] {cid}: 重算 {len(kept)} 天，删掉 {removed} 天 → 标为「{source}」')


def _bar_on(it, day):
    for b in reversed(it.get('bars', [])):
        if b[0] == day:
            return b
        if b[0] < day:
            return None
    return None


MIGRATION_RAM_SIZES = '2026-12-ram-sizes'
# 2026-12 新增 8G×2 / 32G×2 之后，原来的 “DDR5 内存 / DDR4 内存” 改名标明是 16G×2。
# 国内 / 加拿大的名字每次采集都按 sources.json 写，美国的只在新建时按 pcpp_charts.json 写，所以这里改一次。
RAM_RENAME = {'DDR5 内存': 'DDR5 内存 16G×2', 'DDR4 内存': 'DDR4 内存 16G×2'}


def migrate(history, log=print):
    _migrate_ca_retail(history, log)
    _migrate_ram_sizes(history, log)


def _migrate_ram_sizes(history, log=print):
    done = history.setdefault('migrations', [])
    if MIGRATION_RAM_SIZES in done:
        return
    n = 0
    for k, e in history.get('entities', {}).items():
        if e.get('kind') == 'index' and e.get('compare') in ('ddr5', 'ddr4') and e.get('name') in RAM_RENAME:
            e['name'] = RAM_RENAME[e['name']]
            n += 1
    done.append(MIGRATION_RAM_SIZES)
    log(f'[迁移] {MIGRATION_RAM_SIZES}：{n} 个 16G×2 内存大盘改名')


def _migrate_ca_retail(history, log=print):
    """2026-12：加拿大改用自营渠道、SKU 去重、异常值熔断之后，把旧数据按新规则清理一遍。
    1. Best Buy 时期（含第三方卖家）的加拿大内存 / 固态 / CPU 大盘：按新规则（排除 2230 / OEM 等、
       同款只取最低价、熔断离群价）重算，标成「Best Buy 加拿大（含第三方卖家，旧口径）」；删掉旧的逐 SKU 条目。
    2. GPUPrix 的加拿大显卡（只有 amazon.ca，含第三方）：按“和美国价差 0.5–2.2 倍 + 熔断 + 停产型号首发价 2.5 倍封顶”
       重算；改走自营渠道的在售型号标成旧口径区间，并删掉 amazon.ca 条目；停产型号删掉被剔除的天价挂单条目。
    3. 国内固态细节从“按品牌”改成“按型号”：删掉旧的品牌条目，用已存的京东爆料按新规则重算自采的日子。"""
    done = history.setdefault('migrations', [])
    if MIGRATION_CA_RETAIL in done:
        return
    import ca_retail
    import fetch_prices as fp
    with open(fp.SOURCES, encoding='utf-8') as f:
        sources = json.load(f)
    ents = history['entities']
    fx = history.get('fx') or {}
    items_of = {}
    for k, v in ents.items():
        if v.get('kind') == 'item':
            items_of.setdefault(v.get('cat'), {})[k] = v

    # 1. Best Buy（含第三方）时期
    for c in sources['ca_retail']['items']:
        cid = f"ca-{c['key']}"
        e = ents.get(cid)
        bb_items = {k: v for k, v in items_of.get(cid, {}).items() if '.bb' in k}
        if not e or not bb_items:
            continue
        values = {}
        for day in _own_days(e):
            offers = []
            for it in bb_items.values():
                b = _bar_on(it, day)
                if b and ca_retail.offer_ok(c, it.get('fullname', ''), b[4]):
                    offers.append({'title': it.get('fullname', ''), 'desc': '', 'price': b[4], 'store': ca_retail.BB})
            if not any(_bar_on(it, day) for it in bb_items.values()):
                continue  # 不是 Best Buy 采集的日子
            # 和每日采集同一标准：有一款就出数（少于 3 款时页面标“样本少”）
            _, value, n, _ = ca_retail.build(c, offers) if offers else (None, None, 0, None)
            values[day] = fp.r2(value) if value is not None else None
        _rebuild(e, values, ca_retail.OLD_BB_SOURCE, log, cid)
        for k in bb_items:
            del ents[k]
        log(f'[迁移] {cid}: 删掉 {len(bb_items)} 个 Best Buy 逐 SKU 条目（含第三方卖家）')

    # 2. GPUPrix 加拿大显卡
    msrp = fp.us_msrp()
    for g in fp.load_gpu_catalog():
        cid, uid = f"ca-{g['key']}", f"us-{g['key']}"
        e = ents.get(cid)
        its = {k: v for k, v in items_of.get(cid, {}).items() if v.get('store') == 'amazon.ca' or '.o' in k}
        if not e or not its:
            continue
        us_its = items_of.get(uid, {})
        values, filtered = {}, {}  # filtered: 条目 → 被剔除的日子
        for day in _own_days(e):
            offers = {k: b for k, b in ((k, _bar_on(it, day)) for k, it in its.items()) if b}
            if not offers:
                continue
            us = [b[4] for b in (_bar_on(it, day) for it in us_its.values()) if b]
            okmap = {'CA': [{'id': k, 'price': b[4]} for k, b in offers.items()],
                     'US': [{'id': 'us', 'price': p} for p in us]}
            fp.gpu_offer_filter(g, okmap, _rate(fx, day), msrp, log_prefix=f'[迁移 {day}]')
            keep = okmap['CA']
            for k in set(offers) - {o['id'] for o in keep}:
                filtered.setdefault(k, set()).add(day)
            values[day] = fp.r2(statistics.median(o['price'] for o in keep)) if keep else None
        if g.get('ca_retail'):
            _rebuild(e, values, ca_retail.OLD_GPUPRIX_CA_SOURCE, log, cid)
            for k in its:
                del ents[k]
            continue
        # 停产等仍用 GPUPrix 的型号：同一来源，只改数值，不另标区间
        old = {b[0]: b[4] for b in e['bars']}
        changed = {d: v for d, v in values.items() if v != old.get(d)}
        if not changed:
            continue
        e['bars'] = [b for b in e['bars'] if not (b[0] in changed and changed[b[0]] is None)]
        own = set(_own_days(e))
        prev = None
        for b in e['bars']:
            if b[0] not in own:
                prev = None
                continue
            if b[0] in changed:
                b[4] = changed[b[0]]
            o = prev if prev is not None else b[4]
            if b[0] in changed or prev is not None:
                b[1], b[2], b[3] = o, max(o, b[4]), min(o, b[4])
            prev = b[4]
        # 最近一次出现时就被剔除的挂单条目（停产型号的天价单）不再跟踪
        gone = [k for k, ds in filtered.items() if k in ents and ents[k]['bars'][-1][0] in ds]
        for k in gone:
            del ents[k]
        log(f"[迁移] {cid}: 按新把关规则改了 {len(changed)} 天（其中删掉 {sum(v is None for v in changed.values())} 天），"
            f"删掉 {len(gone)} 个被剔除的挂单条目")

    # 3. 国内固态：按型号
    sz = sources.get('smzdm') or {}
    feed = next((f for f in fp.smzdm_feeds(sz) if f.get('by_model')), None) if sz else None
    if feed:
        for it_conf in feed['items']:
            cid = it_conf['cat']
            for k in [k for k, v in items_of.get(cid, {}).items() if '.j' in k]:
                del ents[k]
            e = ents.get(cid)
            deals = [d for d in (history.get('deals') or {}).values() if d.get('feed') == feed['key']]
            if e and deals:
                first = dt.datetime.fromtimestamp(min(d['ts'] for d in deals)).strftime('%Y-%m-%d')
                days = [d for d in _own_days(e) if d >= first]
                for d in days:  # 先删掉旧值，再按新规则写（没有符合条件的爆料的日子就空着）
                    e['bars'] = [b for b in e['bars'] if b[0] != d]
                fp.apply_smzdm(sz, feed, history, days)
                log(f'[迁移] {cid}: 按型号去重重算 {len(days)} 天')

    history.get('health', {}).pop('bestbuy-ca', None)
    done.append(MIGRATION_CA_RETAIL)
    log(f'[迁移] {MIGRATION_CA_RETAIL} 完成')


if __name__ == '__main__':
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fetch_prices as fp

    def main():
        h = fp.load_history()
        migrate(h, fp.log)
        clean(h, fp.log)
        fp.save_history(h, quiet=True)
    fp.run_locked(main)
