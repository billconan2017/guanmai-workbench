"""Shanghai/Shenzhen/Beijing continuous session minute-bar end labels (Shanghai local)."""


def time_grid(interval):
    if interval == 60:
        # Hour candles close at the four session boundaries; 11:30 and 15:00 are
        # both a morning/afternoon close and the hour close.
        return ['10:30', '11:30', '14:00', '15:00']
    if interval not in (1,5):
        raise ValueError('仅支持1分钟、5分钟、60分钟交易时刻表')
    ranges = ((570,690),(781,900)) if interval == 1 else ((575,690),(785,900))
    return [f'{m//60:02d}:{m%60:02d}' for start,end in ranges for m in range(start,end+1,interval)]
