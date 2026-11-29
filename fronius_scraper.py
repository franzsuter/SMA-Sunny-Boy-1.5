"""Monitor the GEN24 and optional hersteller_urls.json download catalogues using the website's own search API."""
import argparse
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

BASE_URL = 'https://www.fronius.com'
SEARCH_URL = BASE_URL + '/de/download-center'
API_URL = BASE_URL + '/api/data/search/getdownloadcenter'
ARTICLE_NUMBER = '4,210,190,002'
DEPARTMENT = 'sbsSolarAndEnergy'
HERSTELLER_URLS_FILE = 'hersteller_urls.json'
DATA_FILE = 'fronius_daten.json'
HISTORY_FILE = 'fronius_history.json'
STATUS_FILE = 'fronius_status.json'


class ScanError(RuntimeError):
    pass


def request(url, payload=None):
    """Respect system proxy/CA settings; retry transient transport/server errors."""
    headers = {'User-Agent': 'DocumentMonitor/1.0'}
    body = None
    if payload is not None:
        headers.update({'Content-Type': 'application/json; charset=utf-8',
                        'X-Requested-With': 'XMLHttpRequest'})
        body = json.dumps(payload).encode('utf-8')
    for attempt in range(3):
        try:
            with urlopen(Request(url, data=body, headers=headers), timeout=60) as response:
                return response.read().decode('utf-8')
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def route_id(html):
    soup = BeautifulSoup(html, 'html.parser')
    script = soup.find('script', id='__NEXT_DATA__')
    try:
        value = json.loads(script.string)['props']['pageProps']['layoutData']['sitecore']['route']['itemId']
        if not isinstance(value, str) or not value:
            raise ValueError('Missing route ID')
        return value
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ScanError('Die Downloadsuche hat keine gültige Seiten-ID.') from exc


def payload_for(item_id, page, searchword=ARTICLE_NUMBER):
    payload = {
        'id': item_id, 'language': 'de', 'activeDepartment': DEPARTMENT,
        'initialSearch': True, 'searchword': searchword,
    }
    for department in ('perfectcharging', 'perfectwelding', 'solarenergy',
                       'sbsWelding', DEPARTMENT):
        payload[department] = {'facets': [], 'page': page if department == DEPARTMENT else 1}
    return payload


def download_url(link):
    if not isinstance(link, str) or not link.strip():
        raise ScanError('Dokument ohne Download-Link.')
    parts = urlsplit(urljoin(BASE_URL, link))
    # Keep the URL's original escaping, but reject navigation and foreign hosts.
    if (parts.scheme != 'https' or parts.netloc != 'www.fronius.com'
            or not unquote(parts.path).startswith('/~/downloads/')):
        raise ScanError('Unerwarteter Download-Link in der Suchantwort.')
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ''))


def load_fronius_urls(directory):
    """Liest alle fronius.com-Produkt-/Download-URLs aus hersteller_urls.json."""
    ext = load_json(Path(directory) / HERSTELLER_URLS_FILE, {})
    candidates = []
    if isinstance(ext, dict):
        candidates.extend(ext.get('fronius_urls', []) or [])
        candidates.extend(ext.get('alle_urls', []) or [])
        h_map = ext.get('hersteller_urls', {})
        if isinstance(h_map, dict):
            for k, v in h_map.items():
                if 'fronius' in str(k).lower() and isinstance(v, list):
                    candidates.extend(v)
    elif isinstance(ext, list):
        candidates.extend(ext)

    result = []
    seen = set()
    for raw in candidates:
        u = str(raw or '').strip()
        if not u.startswith(('http://', 'https://')):
            continue
        parts = urlsplit(u)
        if 'fronius.com' not in parts.netloc.lower():
            continue
        if '/~/downloads/' in unquote(parts.path).lower():
            continue
        if u not in seen:
            seen.add(u)
            result.append(u)
    return result


def slug_to_searchword(url):
    """Leitet aus dem URL-Pfad einen sauberen Modellnamen ab (z. B. verto-33-3-plus -> Verto 33.3 Plus)."""
    segments = [s for s in unquote(urlsplit(url).path).split('/') if s]
    if not segments:
        return ''
    slug = segments[-1]
    slug = re.sub(r'(\d)-(\d)', r'\1.\2', slug)
    return slug.replace('-', ' ').strip()


def extract_searchword_from_url(url, fetch=request):
    """Ermittelt aus einer Fronius-URL das optimale Suchwort (Artikelnummer oder Modellname)."""
    qs = parse_qs(urlsplit(url).query)
    for key in ('searchword', 'search', 'q', 'query'):
        vals = qs.get(key)
        if vals and vals[0].strip():
            return vals[0].strip()

    try:
        html = fetch(url)
        soup = BeautifulSoup(html, 'html.parser')

        # 1. Direktlink "Alle Downloads zum Produkt anzeigen" im HTML suchen
        for a in soup.find_all('a', href=True):
            href = a['href']
            if 'download-center' in href.lower():
                sub_qs = parse_qs(urlsplit(href).query)
                for key in ('searchword', 'search', 'q', 'query'):
                    vals = sub_qs.get(key)
                    if vals and vals[0].strip():
                        return vals[0].strip()

        # 2. Fronius-Artikelnummer (z. B. 4,210,190,002) in __NEXT_DATA__ oder Seite suchen
        script = soup.find('script', id='__NEXT_DATA__')
        text_blob = script.string if (script and script.string) else html
        art_match = re.search(r'\b4,\d{3},\d{3},\d{3}\b', text_blob)
        if art_match:
            return art_match.group(0)

        # 3. H1-Überschrift als Modellname (z. B. "Verto 33.3 Plus")
        h1 = soup.find('h1')
        if h1:
            h1_text = ' '.join(h1.get_text(' ', strip=True).split())
            if 3 <= len(h1_text) <= 80:
                return h1_text
    except Exception as exc:
        print(f'⚠️ Hinweis: Konnte Produktseite {url} nicht direkt parsen ({exc}); nutze URL-Name.')

    return slug_to_searchword(url)


def collect_for_searchword(fetch, item_id, searchword, source_url=None, strict=True):
    documents = {}
    expected = None
    pages = None
    page = 1
    while True:
        try:
            response = json.loads(fetch(API_URL, payload_for(item_id, page, searchword=searchword)))
            if strict and response['general']['usedSearchWord'] != searchword:
                raise ValueError('Wrong product query')
            downloads = response[DEPARTMENT]['downloads']
            total, count = downloads['numberOfHits'], downloads['numberOfPages']
            rows = downloads['results']
            if not strict and (total == 0 or not rows):
                return {}
            if (type(total) is not int or total <= 0 or type(count) is not int
                    or not 1 <= count <= 100 or downloads['page'] != page
                    or not isinstance(rows, list) or not rows):
                raise ValueError('Empty or invalid result page')
            if expected is None:
                expected, pages = total, count
            elif (total, count) != (expected, pages):
                raise ValueError('Result count changed during pagination')
            for row in rows:
                url = download_url(row['link'])
                title = row['title']
                if not isinstance(title, str) or not title.strip():
                    raise ValueError('Missing title')
                document = {'Titel': title.strip(), 'Link': url}
                for source, target in [('type', 'Dokumenttyp'), ('language', 'Sprache'), ('size', 'Groesse')]:
                    if not isinstance(row[source], str):
                        raise ValueError('Invalid document metadata')
                    document[target] = row[source]
                if type(row['acceptAGB']) is not bool:
                    raise ValueError('Invalid download protection flag')
                document['Geschuetzt'] = row['acceptAGB']
                if source_url:
                    document['Quellen'] = [source_url]
                if url in documents:
                    if strict:
                        raise ValueError('Duplicate download across result pages')
                    continue
                documents[url] = document
        except (KeyError, TypeError, ValueError) as exc:
            raise ScanError(f'Ungültige oder unvollständige Suchantwort auf Seite {page}.') from exc
        if page == pages:
            break
        page += 1
    if strict and len(documents) != expected:
        raise ScanError(f'Unvollständiger Scan: {len(documents)} von {expected} Dokumenten.')
    return documents


def collect_documents(fetch=request, extra_urls=None):
    item_id = route_id(fetch(SEARCH_URL))
    documents = collect_for_searchword(fetch, item_id, ARTICLE_NUMBER, strict=True)

    for url in (extra_urls or []):
        searchword = extract_searchword_from_url(url, fetch=fetch)
        if not searchword:
            print(f'⚠️ Kein Suchbegriff aus {url} ermittelbar – übersprungen.')
            continue
        print(f'   Fronius Zusatz-Abfrage für "{searchword}" ({url})...')
        try:
            extra_docs = collect_for_searchword(fetch, item_id, searchword, source_url=url, strict=False)
            # Fallback: falls spezifische Leistung (z. B. "Verto 33.3 Plus") 0 Treffer liefert, Serienname probieren
            if not extra_docs and re.search(r'\d', searchword):
                fallback_sw = re.sub(r'\s+\d+(?:[.,]\d+)?\b', '', searchword).strip()
                if fallback_sw and fallback_sw != searchword:
                    print(f'   => 0 Treffer für "{searchword}", versuche Serienname "{fallback_sw}"...')
                    extra_docs = collect_for_searchword(fetch, item_id, fallback_sw, source_url=url, strict=False)
            print(f'   => {len(extra_docs)} Dokumente gefunden.')
            for doc_url, doc in extra_docs.items():
                if doc_url in documents:
                    existing_sources = set(documents[doc_url].get('Quellen', []))
                    existing_sources.update(doc.get('Quellen', []))
                    if existing_sources:
                        documents[doc_url]['Quellen'] = sorted(existing_sources)
                else:
                    documents[doc_url] = doc
        except Exception as exc:
            print(f'⚠️ Fehler bei Fronius Zusatz-Abfrage ({url}): {exc}')

    return dict(sorted(documents.items()))


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return default


def save_json(path, data):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=4) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def update_snapshot(directory, documents, stamp):
    if not documents:
        raise ScanError('Keine Dokumente gefunden; der bisherige Bestand bleibt erhalten.')
    old = load_json(directory / DATA_FILE, {})
    history = load_json(directory / HISTORY_FILE, [])
    changes = []
    for url, document in documents.items():
        if url not in old or document != old[url]:
            changes.append({'url': url, 'bezeichnung': document['Titel'],
                            'typ': 'NEU' if url not in old else 'UPDATE'})
    history.insert(0, {'datum': stamp, 'funde': changes})
    save_json(directory / DATA_FILE, documents)
    save_json(directory / HISTORY_FILE, history[:30])
    return len(changes)


def run(directory, fetch=request):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(ZoneInfo('Europe/Zurich')).strftime('%d.%m.%Y %H:%M')
    previous_status = load_json(directory / STATUS_FILE, {})
    extra_urls = load_fronius_urls(directory)
    try:
        documents = collect_documents(fetch, extra_urls=extra_urls) if extra_urls else collect_documents(fetch)
        changes = update_snapshot(directory, documents, stamp)
    except Exception as exc:
        save_json(directory / STATUS_FILE, {
            'ok': False, 'versuch': stamp,
            'letzter_erfolg': previous_status.get('letzter_erfolg'),
            'fehler': f'{type(exc).__name__}: {exc}',
        })
        raise
    save_json(directory / STATUS_FILE, {
        'ok': True, 'versuch': stamp, 'letzter_erfolg': stamp,
        'anzahl': len(documents), 'artikelnummer': ARTICLE_NUMBER,
        'zusatz_urls': len(extra_urls),
    })
    print(f'Fronius: {len(documents)} Dokumente, {changes} neue/geänderte Einträge.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path(__file__).resolve().parent)
    run(parser.parse_args().data_dir)
