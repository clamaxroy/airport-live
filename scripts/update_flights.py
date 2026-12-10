#!/usr/bin/env python3
"""Read public Avionio departure boards; publish only validated flight facts."""
import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen

AIRPORTS = {
    'BRI': 'Bari', 'BDS': 'Brindisi', 'FCO': 'Roma Fiumicino',
    'MXP': 'Milano Malpensa', 'LIN': 'Milano Linate', 'NAP': 'Napoli',
    'LHR': 'Londra Heathrow', 'DXB': 'Dubai',
}

TIMEZONES = {a: 'Europe/Rome' for a in AIRPORTS}
TIMEZONES.update(LHR='Europe/London', DXB='Asia/Dubai')

class DepartureParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.parts = []
        self.in_board = False
        self.has_board = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = a.get('class', '').split()
        if tag == 'table' and 'tt' in classes:
            self.in_board = self.has_board = True
        if tag == 'tr' and self.in_board:
            self.row = {'cells': {}, 'timestamp': None} if 'tt-row' in classes else None
        if self.row is None:
            return
        if tag == 'td':
            self.cell = next((c for c in classes if c in ['tt-t','tt-d','tt-i','tt-ap','tt-f','tt-al','tt-s']), None)
            self.parts = []
            if self.cell == 'tt-s':
                self.row['statusClasses'] = classes
        if tag == 'a' and self.cell == 'tt-f' and a.get('data-ts'):
            self.row['timestamp'] = a['data-ts']

    def handle_data(self, data):
        if self.row is not None and self.cell:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'td' and self.row is not None and self.cell:
            self.row['cells'][self.cell] = ' '.join(''.join(self.parts).split())
            self.cell = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == 'table':
            self.in_board = False


def parse_board(html, airport, fetched_at=None):
    parser = DepartureParser()
    parser.feed(html)
    if not parser.has_board:
        raise ValueError('Tabella partenze non riconosciuta')
    flights, seen = [], set()
    for row in parser.rows:
        c = row['cells']
        if not all(c.get(k) for k in ['tt-t','tt-ap','tt-f']):
            raise ValueError('Riga voli incompleta: formato sorgente modificato')
        if not re.fullmatch(r'\d{2}:\d{2}', c['tt-t']):
            raise ValueError('Orario di partenza non valido')
        try:
            ts = int(row['timestamp']) / 1000
            raw_dt = datetime.fromtimestamp(ts, timezone.utc)
            zone = ZoneInfo(TIMEZONES[airport])
            # Avionio's data-ts encodes airport wall time as a UTC-like number.
            # Match the visible time before interpreting it; reject format drift.
            if raw_dt.strftime('%H:%M') == c['tt-t']:
                dt = raw_dt.replace(tzinfo=zone).astimezone(timezone.utc)
            elif raw_dt.astimezone(zone).strftime('%H:%M') == c['tt-t']:
                dt = raw_dt
            else:
                raise ValueError('Orario e data della sorgente non coincidono')
        except (ValueError, TypeError, OverflowError):
            raise ValueError('Data di partenza non disponibile')
        status = c.get('tt-s', '').strip() or 'Stato non disponibile'
        key = (c['tt-f'], ts)
        if key in seen:
            continue
        seen.add(key)
        flights.append({
            'flight': c['tt-f'], 'destination': c['tt-ap'],
            'destinationIata': c.get('tt-i', ''), 'airline': c.get('tt-al', ''),
            'scheduledAt': dt.isoformat().replace('+00:00','Z'),
            'localTime': c['tt-t'], 'localDate': c.get('tt-d', ''),
            'status': status, 'statusCode': next((x for x in row.get('statusClasses', [])
                if x not in ['tt-s','sc']), 'unknown'),
        })
    if not flights:
        if not re.search(r'nessun[oi]? vol[oi]|no (departures|flights)|voli non trovati', html, re.I):
            raise ValueError('Tabellone vuoto senza conferma della sorgente')
    flights.sort(key=lambda f: f['scheduledAt'])
    now = fetched_at or datetime.now(timezone.utc)
    return {
        'schemaVersion': 1, 'airport': airport, 'direction': 'departures',
        'fetchedAt': now.isoformat().replace('+00:00','Z'),
        'source': 'Avionio.com', 'airportTimezone': TIMEZONES[airport],
        'sourceUrl': f'https://www.avionio.com/it/airport/{airport.lower()}/departures',
        'flights': flights,
    }


def fetch_board(airport):
    url = f'https://www.avionio.com/it/airport/{airport.lower()}/departures'
    request = Request(url, headers={
        'User-Agent': 'AirportLive/1.1 (+https://github.com/clamaxroy/airport-live)',
        'Accept': 'text/html',
    })
    with urlopen(request, timeout=30) as response:
        if 'text/html' not in response.headers.get('Content-Type', ''):
            raise ValueError('Risposta sorgente non HTML')
        html = response.read(2_000_001)
        if len(html) > 2_000_000:
            raise ValueError('Risposta sorgente troppo grande')
        return parse_board(html.decode('utf-8'), airport)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', default='data')
    ap.add_argument('--airports', nargs='+', default=list(AIRPORTS))
    ap.add_argument('--fixture')
    args = ap.parse_args()
    target = Path(args.output)
    target.mkdir(parents=True, exist_ok=True)
    results = {}
    for airport in args.airports:
        airport = airport.upper()
        if airport not in AIRPORTS:
            raise ValueError('Aeroporto non configurato')
        try:
            board = parse_board(Path(args.fixture).read_text(), airport) if args.fixture else fetch_board(airport)
            tmp = target / (airport.lower()+'.tmp')
            tmp.write_text(json.dumps(board, ensure_ascii=False, indent=2)+'\n')
            tmp.replace(target / (airport.lower()+'.json'))
            results[airport] = {'ok': True, 'flights': len(board['flights'])}
            print(f"{airport}: {len(board['flights'])} partenze")
        except Exception as exc:
            results[airport] = {'ok': False, 'error': str(exc)[:200]}
            print(f'{airport}: {exc}', file=sys.stderr)
        if not args.fixture:
            time.sleep(0.5)
    (target/'manifest.json').write_text(json.dumps({
        'updatedAt': datetime.now(timezone.utc).isoformat(),
        'airports': AIRPORTS, 'results': results,
    }, ensure_ascii=False, indent=2)+'\n')
    if not any(r['ok'] for r in results.values()):
        sys.exit(1)

if __name__ == '__main__':
    main()
