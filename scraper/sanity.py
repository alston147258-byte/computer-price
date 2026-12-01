"""
历史数据把关：每次采集后跑一遍，删掉明显不对的K线（删掉的日子由估算灰带补）。

1. 单日异常：和前后各 7 根K线（30 天内）的中位数相比，高出 2.5 倍或低于 0.4 倍。
2. PCPartPicker 读图的“图边掉价”：PCPartPicker 段最后 3 天比前 7 天中位数低 20% 以上
   （折线画到图表边缘时会往下掉，读数偏低）。
3. 加拿大 vs 美国：同一型号同一天，加拿大价折成美元后是美国的 2.2 倍以上或一半以下，
   而且加拿大当天报价不到 3 条（多半是停产型号只剩 Amazon 第三方高价卖家）。
"""
import datetime as dt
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


if __name__ == '__main__':
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fetch_prices as fp

    def main():
        h = fp.load_history()
        clean(h, fp.log)
        fp.save_history(h, quiet=True)
    fp.run_locked(main)
