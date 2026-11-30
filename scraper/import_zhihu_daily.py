"""
把知乎专栏「显卡日报」（作者 @Wallace，https://www.zhihu.com/column/c_1433942042578157568）
每期价格表图片里的京东自营价，导入国内显卡大盘作为逐日历史。

数据文件 data/zhihu_xianka/parsed.json 由抓取 + Windows OCR 生成（见 数据来源与方法.md），格式：
  {文章id: {day: 'YYYY-MM-DD', cols: [...], rows: {型号: {jd, msrp, low, daylow}}}}
型号认不出的行记为 '?n'，这里用“原价”反查型号。

口径：京东自营当天现价（无货的那天没有数）。OCR 可能读错个别数字，所以：
  1. 价格要在原价的 0.4–4 倍之间；
  2. 和前后各 7 期的中位数相差超过 35% 的点丢掉。
写入规则：只写在本站自己每日采集开始之前；作为区间来源（逐日K线），覆盖范围内的月度参考价 / 报道单点让位。
"""
import collections
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_prices as fp  # noqa: E402

SOURCE = '知乎显卡日报（@Wallace，京东自营价）'
LINK = 'https://www.zhihu.com/column/c_1433942042578157568'
DATA = os.path.join(fp.ROOT, 'data', 'zhihu_xianka', 'parsed.json')
GAP_DAYS = 20   # 两期之间超过这么多天就拆成两段（中间留给其他来源 / 估算）


def resolve(parsed):
    """用原价反查认不出的型号；返回 {型号: {日期: (京东价, 原价)}}"""
    by_msrp = collections.defaultdict(collections.Counter)
    for a in parsed.values():
        for k, r in a.get('rows', {}).items():
            if not k.startswith('?') and r.get('msrp'):
                by_msrp[r['msrp']][k] += 1
    series = collections.defaultdict(dict)
    for a in parsed.values():
        day = a.get('day')
        rows = dict(a.get('rows', {}))
        present = {k for k in rows if not k.startswith('?')}
        for k in [k for k in rows if k.startswith('?')]:
            r = rows.pop(k)
            c = by_msrp.get(r.get('msrp'))
            if c:
                cand = [m for m, _ in c.most_common() if m not in present]
                # 只在这个原价只对应一个型号时采用
                if len(c) == 1 and cand:
                    rows[cand[0]] = r
                    present.add(cand[0])
        for k, r in rows.items():
            jd = r.get('jd')
            if jd:
                series[k][day] = (jd, r.get('msrp'), r.get('low'))
    return series


def clean(days):
    """合理性检查 + 去掉和前后中位数差太多的点"""
    msrps = [m for _, m, _ in days.values() if m]
    ref = statistics.median(msrps) if msrps else None
    pts = []
    for d, (p, _, low) in days.items():
        if ref and not 0.4 * ref <= p <= 4 * ref:
            continue
        # 同一行的“史低价”是下限：现价比史低还低一成以上，多半是 OCR 丢了一位数
        if low and p < 0.9 * low:
            continue
        pts.append((d, p))
    pts.sort()
    # 两遍：先用前后 30 期剔掉成片的错位，再用前后 7 期剔掉零星的错数
    for win, tol in ((30, 0.45), (7, 0.30)):
        keep = []
        for i, (d, p) in enumerate(pts):
            med = statistics.median(q for _, q in pts[max(0, i - win): i + win + 1])
            if abs(p / med - 1) <= tol:
                keep.append((d, p))
        pts = keep
    return dict(pts)


def runs(days):
    """按日期拆成连续段（间隔超过 GAP_DAYS 天断开）"""
    import datetime as dt
    ds = sorted(days)
    segs, cur = [], [ds[0]] if ds else []
    for a, b in zip(ds, ds[1:]):
        if (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days > GAP_DAYS:
            segs.append(cur)
            cur = []
        cur.append(b)
    if cur:
        segs.append(cur)
    return segs


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    if not os.path.exists(DATA):
        fp.log('[知乎日报] 没有数据文件，跳过')
        return 0
    parsed = json.load(open(DATA, encoding='utf-8'))
    series = resolve(parsed)
    history = fp.load_history()
    ents = history['entities']
    total = 0
    for key, days in series.items():
        e = ents.get(key)
        if not e or e.get('region', 'CN') != 'CN' or e.get('kind') != 'index':
            continue
        pts = clean(days)
        meta = e.get('points_meta') or {}
        segs_other = [s for s in e.get('segments', []) if s['source'] != SOURCE]
        point_sources = {m.get('source') for m in meta.values()}
        range_other = [s for s in segs_other if s['source'] not in point_sources]
        bars = [b for b in e.get('bars', []) if not any(s['source'] == SOURCE and s['from'] <= b[0] <= s['to']
                                                       for s in e.get('segments', []))]
        own = [b for b in bars if b[0] not in meta and not any(s['from'] <= b[0] <= s['to'] for s in range_other)]
        own_start = own[0][0] if own else '9999-12-31'
        pts = {d: p for d, p in pts.items() if d < own_start
               and not any(s['from'] <= d <= s['to'] for s in range_other)}
        if not pts:
            continue
        new_segs = [{'from': r[0], 'to': r[-1], 'source': SOURCE} for r in runs(pts)]
        # 新段覆盖范围内：月度参考价 / 报道单点让位
        drop = {b[0] for b in bars if b[0] in meta and any(s['from'] <= b[0] <= s['to'] for s in new_segs)}
        for d in drop:
            meta.pop(d, None)
        bars = [b for b in bars if b[0] not in drop and b[0] not in pts]
        new, prev = [], None
        for d in sorted(pts):
            p = pts[d]
            o = prev if prev is not None else p
            new.append([d, o, max(o, p), min(o, p), p])
            prev = p
        e['bars'] = sorted(bars + new, key=lambda b: b[0])
        e['points_meta'] = meta
        # 单点来源的段落范围按剩下的点重算
        segs = []
        for s in segs_other:
            if s['source'] in point_sources:
                ds = sorted(d for d, m in meta.items() if m.get('source') == s['source'])
                if ds:
                    segs.append({'from': ds[0], 'to': ds[-1], 'source': s['source']})
            else:
                segs.append(s)
        seen = set()
        segs = [s for s in segs if not (s['source'], s['from']) in seen and not seen.add((s['source'], s['from']))]
        e['segments'] = sorted(segs + new_segs, key=lambda s: s['from'])
        total += len(new)
        fp.log(f'[知乎日报] {key}: 写入 {len(new)} 天（{min(pts)} → {max(pts)}，{len(new_segs)} 段），'
               f'让出 {len(drop)} 个单点')
    history.setdefault('attribution', {})['zhihu-xianka'] = '知乎专栏「显卡日报」@Wallace（价格表图片 OCR）'
    fp.save_history(history, quiet=True)
    fp.log(f'[知乎日报] 共写入 {total} 天')
    return total


if __name__ == '__main__':
    fp.run_locked(main)
