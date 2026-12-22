from zipfile import ZipFile

from app.chart_feed import local_zip


def test_native_zip_members_times_units_and_dates(tmp_path, monkeypatch):
    monkeypatch.setenv('GUANMAI_MINUTE_ZIP_ROOT', str(tmp_path))
    days = ['2026-11-20', '2026-11-23']
    for step, end in ((1,'09:30'),(5,'09:35'),(60,'10:30')):
        folder = tmp_path/'沪深股票'/'每日更新'/f'{step}分钟'/'2026-11'
        folder.mkdir(parents=True)
        for d in days:
            with ZipFile(folder / f"{d.replace('-','')}_{step}min.zip", 'w') as archive:
                header = '时间,代码,开盘价,最高价,最低价,收盘价,成交量,成交额\n'
                def sample(code, amount):
                    return header+f'{d} {end},{code},10,10,10,10,5,{amount}\n'+f'{d} 12:15,{code},8,8,8,8,2,1600\n'
                archive.writestr('sz000555.csv',sample('sz000555',5000))
                archive.writestr('sz002536.csv',sample('sz002536',50))

        assert local_zip.latest_day('000555', '2026-11-22', step) == days[0]
        assert local_zip.latest_day('000555', '2026-11-19', step) is None
        bars = local_zip.read_bars('000555', days[::-1], step)
        assert [(r['t'], r['c'], r['v'], r['a']) for r in bars] == [
            (f'{day} {end}:00',10,5,5000) for day in days]
        assert bars[0]['source'] == f'本地归档原生{step}分钟'
        assert bars[0]['source_api'] == 'local_unadjusted_zip' and bars[0]['pc'] is None
        unverified = local_zip.read_bars('002536', days[:1], step)
        assert unverified[0]['v'] is None and unverified[0]['a'] is None
        assert local_zip.read_bars('600198', days, step) == []


def test_yearly_rollup_fallback_covers_days_without_dated_zips(tmp_path, monkeypatch):
    monkeypatch.setenv('GUANMAI_MINUTE_ZIP_ROOT', str(tmp_path))
    header = '时间,代码,名称,开盘价,收盘价,最高价,最低价,成交量,成交额,涨幅,振幅\n'
    def line(stamp, code, price=10, v=5):
        # lots*100*price keeps verified_lots happy: a/(100*v)==price
        return f'{stamp},{code},测试,{price},{price},{price},{price},{v},{price*100*v},0,0\n'
    # Dated daily zip exists only for 11-20; 11-23 lives only in the yearly rollup.
    daily = tmp_path/'沪深股票'/'每日更新'/'60分钟'/'2026-11'
    daily.mkdir(parents=True)
    with ZipFile(daily/'20261120_60min.zip', 'w') as z:
        z.writestr('sz000555.csv', header+line('2026/11/20 10:30','sz000555',11))
    yearly = tmp_path/'沪深股票'/'60分钟_按年汇总'
    yearly.mkdir(parents=True)
    with ZipFile(yearly/'2026_60min.zip', 'w') as z:
        z.writestr('sz000555_2026.csv', header
                   + line('2026-11-20 10:30:00','sz000555',99)   # dated zip must win
                   + line('2026-11-23 10:30','sz000555',12)
                   + line('2026-11-23 11:30:00','sz000555',13))
        z.writestr('sh600000_2026.csv', header+line('2026-11-23 10:30:00','sh600000',20))
    bars = local_zip.read_bars('000555', ['2026-11-20','2026-11-23'], 60)
    assert [(r['t'], r['c']) for r in bars] == [
        ('2026-11-20 10:30:00',11), ('2026-11-23 10:30:00',12), ('2026-11-23 11:30:00',13)]
    assert all(r['source_api']=='local_unadjusted_zip' for r in bars)
    # latest_day sees rollup-only sessions and still prefers the newer of the two.
    assert local_zip.latest_day('000555','2026-11-23',60)=='2026-11-23'
    assert local_zip.latest_day('000555','2026-11-22',60)=='2026-11-20'
    assert local_zip.latest_day('600000','2026-11-23',60)=='2026-11-23'
    # latest_day reports market partitions, not per-symbol membership: the dated
    # 11-20 zip exists even though this symbol only appears in the yearly member.
    assert local_zip.latest_day('600000','2026-11-22',60)=='2026-11-20'
    # A symbol absent from the rollup stays honestly missing.
    assert local_zip.read_bars('002536', ['2026-11-23'], 60) == []
