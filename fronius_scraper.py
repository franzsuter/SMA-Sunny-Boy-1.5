"""Monitor the GEN24 and optional hersteller_urls.json download catalogues using the website's own search API."""
import argparse
import hashlib
import io
import json
import os
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

BASE_URL = 'https://www.fronius.com'
SEARCH_URL = BASE_URL + '/de/download-center'
API_URL = BASE_URL + '/api/data/search/getdownloadcenter'
ARTICLE_NUMBER = '4,210,190,002'
DEPARTMENT = 'sbsSolarAndEnergy'
HERSTELLER_URLS_FILE = 'hersteller_urls.json'
DATA_FILE = 'fronius_daten.json'
HISTORY_FILE = 'fronius_history.json'
STATUS_FILE = 'fronius_status.json'
MAX_PDF_BYTES = 60 * 1024 * 1024
PDF_ALLOWED_LANGS = {'', 'DE', 'FR', 'IT', 'EN', 'MULTI', 'ML', 'INT', 'ALL', 'EA'}
WARRANTY_SOURCE_URL = BASE_URL + '/de-ch/switzerland/solarenergie/installateure-partner/service-support/garantiemodelle'
WARRANTY_DOCUMENTS = [
    ('Garantiebedingungen Wechselrichter und Zubehör (DE)', 'DE',
     BASE_URL + '/~/downloads/Solar%20Energy/Terms%20of%20Warranties/SE_ToW_DE.pdf'),
    ('Garantiebedingungen Wechselrichter und Zubehör (FR)', 'FR',
     BASE_URL + '/~/downloads/Solar%20Energy/Terms%20of%20Warranties/SE_ToW_FR.pdf'),
    ('Garantiebedingungen Wechselrichter und Zubehör (IT)', 'IT',
     BASE_URL + '/~/downloads/Solar%20Energy/Terms%20of%20Warranties/SE_ToW_IT.pdf'),
    ('Garantiebedingungen Batterie (DE)', 'DE',
     BASE_URL + '/~/downloads/Solar%20Energy/Terms%20of%20Warranties/SE_ToW_Battery_DE.pdf'),
    ('Garantiebedingungen Batterie (FR)', 'FR',
     BASE_URL + '/~/downloads/Solar%20Energy/Terms%20of%20Warranties/SE_ToW_Battery_FR.pdf'),
    ('Garantiebedingungen Batterie (IT)', 'IT',
     BASE_URL + '/~/downloads/Solar%20Energy/Terms%20of%20Warranties/SE_ToW_Battery_IT.pdf'),
]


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
    rows_seen = 0
    while True:
        try:
            response = json.loads(fetch(API_URL, payload_for(item_id, page, searchword=searchword)))
            if strict and response['general']['usedSearchWord'] != searchword:
                raise ValueError('Wrong product query')
            department = response[DEPARTMENT]
            if (not strict and page == 1
                    and (department.get('downloads') is None)
                    and department.get('numberOfHits') in (0, None)):
                return {}
            downloads = department['downloads']
            total, count = downloads['numberOfHits'], downloads['numberOfPages']
            rows = downloads['results']
            if not strict and page == 1 and total in (0, None) and rows in ([], None):
                return {}
            page_num = downloads.get('page')
            if (not strict and page == 1 and type(total) is int and total > 0
                    and isinstance(rows, list) and len(rows) == total):
                if count is None:
                    count = 1
                if page_num is None:
                    page_num = 1
            if (type(total) is not int or total <= 0 or type(count) is not int
                    or not 1 <= count <= 100 or page_num != page
                    or not isinstance(rows, list) or not rows):
                raise ValueError('Empty or invalid result page')
            if expected is None:
                expected, pages = total, count
            elif (total, count) != (expected, pages):
                raise ValueError('Result count changed during pagination')
            rows_seen += len(rows)
            for row in rows:
                try:
                    url = download_url(row['link'])
                except ScanError:
                    if strict:
                        raise
                    continue
                title = row['title']
                if not isinstance(title, str) or not title.strip():
                    raise ValueError('Missing title')
                document = {'Titel': title.strip(), 'Link': url}
                for source, target in [('type', 'Dokumenttyp'), ('language', 'Sprache'), ('size', 'Groesse')]:
                    value = row[source]
                    if value is None and (source == 'language' or not strict):
                        value = ''
                    if not isinstance(value, str):
                        raise ValueError('Invalid document metadata')
                    document[target] = value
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
    if rows_seen != expected:
        raise ScanError(f'Unvollständiger Scan: {rows_seen} von {expected} Suchtreffern.')
    return documents


def collect_documents(fetch=request, extra_urls=None):
    item_id = route_id(fetch(SEARCH_URL))
    documents = collect_for_searchword(fetch, item_id, ARTICLE_NUMBER, strict=True)
    query_cache = {}

    def cached_extra_query(sw):
        key = sw.strip().lower()
        if key not in query_cache:
            query_cache[key] = collect_for_searchword(fetch, item_id, sw, source_url=None, strict=False)
        return query_cache[key]

    for url in (extra_urls or []):
        searchword = extract_searchword_from_url(url, fetch=fetch)
        if not searchword:
            raise ScanError(f'Kein Suchbegriff aus {url} ermittelbar.')
        print(f'   Fronius Zusatz-Abfrage für "{searchword}" ({url})...')
        try:
            extra_docs = cached_extra_query(searchword)
            # Fallback 1: spezifische Leistung entfernen (z. B. "Verto 33.3 Plus" -> "Verto Plus")
            if not extra_docs and re.search(r'\d', searchword):
                fallback_sw = re.sub(r'\s+\d+(?:[.,]\d+)?\b', '', searchword).strip()
                if fallback_sw and fallback_sw != searchword:
                    print(f'   => 0 Treffer für "{searchword}", versuche Serienname "{fallback_sw}"...')
                    extra_docs = cached_extra_query(fallback_sw)
                # Fallback 2: Zusatzkürzel wie "SPD 1+2" entfernen (z. B. "Verto 27.0 SPD 1+2" -> "Verto")
                if not extra_docs:
                    fallback_sw2 = re.sub(r'\bSPD(?:\s*\d+\+\d+)?\b', '', searchword, flags=re.I)
                    fallback_sw2 = re.sub(r'\s+\d+(?:[.,+]\d+)*\b', '', fallback_sw2)
                    fallback_sw2 = ' '.join(fallback_sw2.split()).strip()
                    if fallback_sw2 and fallback_sw2 not in (searchword, fallback_sw):
                        print(f'   => 0 Treffer, versuche bereinigten Seriennamen "{fallback_sw2}"...')
                        extra_docs = cached_extra_query(fallback_sw2)
        except (ScanError, OSError) as exc:
            raise ScanError(f'Fronius Zusatz-Abfrage fehlgeschlagen ({url}): {exc}') from exc
        print(f'   => {len(extra_docs)} Dokumente gefunden.')
        for doc_url, doc in extra_docs.items():
            if doc_url in documents:
                existing_sources = set(documents[doc_url].get('Quellen', []))
                existing_sources.add(url)
                documents[doc_url]['Quellen'] = sorted(existing_sources)
            else:
                copy_doc = dict(doc)
                copy_doc['Quellen'] = [url]
                documents[doc_url] = copy_doc

    return dict(sorted(documents.items()))


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return default


def save_json(path, data):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=4) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def parse_pdf_date(raw):
    """Wandelt PDF-Datumsstrings wie 'D:20260127143022+01'00'' in '2026-01-27' um."""
    if not raw:
        return ''
    m = re.search(r'(\d{4})(\d{2})(\d{2})', str(raw))
    if not m:
        return ''
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
        return f'{y:04d}-{mo:02d}-{d:02d}'
    return ''


def parse_http_date(raw):
    if not raw:
        return ''
    try:
        dt = parsedate_to_datetime(raw)
        return dt.strftime('%Y-%m-%d')
    except Exception:
        return ''


def extract_pdf_info_from_bytes(pdf_bytes, url='', last_modified='', etag=''):
    """Liest Dokumentnummer, Version, Ausgabedatum, Erstellungsdatum und Deckblatt-Auszug aus einem PDF."""
    if PdfReader is None:
        return None
    reader = PdfReader(io.BytesIO(pdf_bytes))
    meta = reader.metadata or {}

    info = {
        'SHA256': hashlib.sha256(pdf_bytes).hexdigest(),
    }
    if last_modified:
        info['Server_Datum'] = parse_http_date(last_modified) or last_modified
        info['_last_modified'] = last_modified
    if etag:
        info['_etag'] = etag

    erstellt = parse_pdf_date(meta.get('/CreationDate'))
    geaendert = parse_pdf_date(meta.get('/ModDate'))
    if erstellt:
        info['Erstellungsdatum'] = erstellt
    if geaendert:
        info['Aenderungsdatum'] = geaendert

    pdf_titel = str(meta.get('/Title') or '').strip()
    if pdf_titel:
        info['PDF_Titel'] = pdf_titel[:160]

    total_pages = len(reader.pages)
    info['Seiten'] = total_pages

    # Erste 3 Seiten + letzte Seite für Deckblatt, Impressum, Dokumentnummer & Version auslesen
    page_indices = list(range(min(3, total_pages)))
    if total_pages > 3:
        page_indices.append(total_pages - 1)

    texts = []
    for idx in page_indices:
        try:
            txt = reader.pages[idx].extract_text() or ''
            texts.append(txt)
        except Exception:
            pass
    combined = '\n'.join(texts)
    clean_cover = ' '.join(' '.join(texts[:2]).split())
    if clean_cover:
        info['Deckblatt_Auszug'] = clean_cover[:380]

    # Dokumentnummer (z. B. 42,0426,0492,DE oder 42,0410,2973)
    doc_num_match = (
        re.search(r'\b\d{2},\d{4},\d{4}(?:,[A-Z]{2})?\b', combined)
        or re.search(r'\b\d{2},\d{4},\d{4}(?:,[A-Z]{2})?\b', unquote(url))
    )
    if doc_num_match:
        info['Dokumentnummer'] = doc_num_match.group(0)

    # Fronius-Version + Datum im Format "017-27012026" oder Garantie-Code "DE_0326" / "FR_0326"
    ver_date_match = re.search(r'\b(\d{3})-(\d{2})(\d{2})(20\d{2})\b', combined)
    warranty_ver_match = re.search(r'\b((?:DE|FR|IT|EN)_(0[1-9]|1[0-2])(\d{2}))\b', combined)
    if ver_date_match:
        info['Version'] = ver_date_match.group(0)
        info['Ausgabedatum'] = f'{ver_date_match.group(2)}.{ver_date_match.group(3)}.{ver_date_match.group(4)}'
    elif warranty_ver_match:
        info['Version'] = warranty_ver_match.group(1)
        info['Ausgabedatum'] = f'{warranty_ver_match.group(2)}/20{warranty_ver_match.group(3)}'
    else:
        ver_match = (
            re.search(r'\b(?:Version|Rev\.?|Ausgabe)\s*[:.]?\s*([0-9]+(?:\.[0-9]+)*)\b', combined, re.IGNORECASE)
            or re.search(r'\b(V\d{1,3}(?:\.\d+)?)\b', combined)
        )
        if ver_match:
            info['Version'] = ver_match.group(1)
        date_match = (
            re.search(r'\b(?:Stand|Datum|Date|Issued|Edition)\s*[:.]?\s*(\d{2}\.\d{2}\.20\d{2}|\d{2}/20\d{2}|20\d{2}-\d{2}-\d{2})\b', combined, re.IGNORECASE)
            or re.search(r'\b(\d{2}\.\d{2}\.20\d{2})\b', combined)
        )
        if date_match:
            info['Ausgabedatum'] = date_match.group(1)

    return info


def is_relevant_pdf_language(doc, url):
    """Lässt DE, FR, IT, EN, multi/ML und leere Sprachfelder durch; überspringt andere Einzelsprachen (PL, BG, TR, ...)."""
    lang = str(doc.get('Sprache') or '').strip().upper()
    if lang in PDF_ALLOWED_LANGS:
        return True
    fname = unquote(urlsplit(url).path).upper()
    if any(tok in fname for tok in ('_MULTI', '_ML', '_DE_EN', '_DE-EN', 'DE-GERMAN', 'FR-FRENCH', 'IT-ITALIAN')):
        return True
    return False


def add_warranty_documents(documents):
    """Fügt die offiziellen Fronius-Garantiebedingungen (Wechselrichter & Batterie, DE/FR/IT) hinzu."""
    for title, lang, url in WARRANTY_DOCUMENTS:
        if url in documents:
            continue
        documents[url] = {
            'Titel': title,
            'Link': url,
            'Dokumenttyp': 'Warranty',
            'Sprache': lang,
            'Groesse': '',
            'Geschuetzt': False,
            'Quellen': [WARRANTY_SOURCE_URL],
        }


def head_pdf_headers(url):
    req = Request(url, method='HEAD', headers={'User-Agent': 'DocumentMonitor/1.0'})
    with urlopen(req, timeout=12) as resp:
        return (resp.headers.get('Last-Modified') or '', resp.headers.get('ETag') or '',
                int(resp.headers.get('Content-Length') or 0))


def download_pdf_bytes(url):
    req = Request(url, headers={'User-Agent': 'DocumentMonitor/1.0'})
    with urlopen(req, timeout=45) as resp:
        last_mod = resp.headers.get('Last-Modified') or ''
        etag = resp.headers.get('ETag') or ''
        data = resp.read(MAX_PDF_BYTES + 1)
        if len(data) > MAX_PDF_BYTES:
            raise ValueError('PDF größer als 60 MB')
        return data, last_mod, etag


def enrich_documents_with_pdf_info(documents, old_documents):
    """Reichert relevante Fronius-PDFs (DE/FR/IT/EN/multi) mit Vorab-Metadaten an."""
    if PdfReader is None:
        print('ℹ️ pypdf nicht installiert – überspringe PDF-Vorabauslesung.')
        return

    reused = 0
    extracted = 0
    skipped_lang = 0
    for url, doc in documents.items():
        if not unquote(urlsplit(url).path).lower().endswith('.pdf'):
            continue
        if doc.get('Geschuetzt'):
            continue
        if not is_relevant_pdf_language(doc, url):
            skipped_lang += 1
            continue

        old_doc = old_documents.get(url) if isinstance(old_documents, dict) else None
        old_info = old_doc.get('PDF_Info') if isinstance(old_doc, dict) else None

        last_mod, etag, content_len = '', '', 0
        try:
            last_mod, etag, content_len = head_pdf_headers(url)
        except Exception:
            pass

        if content_len and not doc.get('Groesse'):
            doc['Groesse'] = f'{content_len / (1024 * 1024):.1f} MB' if content_len >= 1024 * 1024 else f'{max(1, content_len // 1024)} KB'

        # Cache nutzen, wenn PDF bereits ausgelesen wurde und sich Größe/Header nicht geändert haben
        if isinstance(old_info, dict) and old_info.get('Seiten') and old_info.get('SHA256'):
            same_size = (not doc.get('Groesse')) or (old_doc.get('Groesse') == doc.get('Groesse'))
            same_lm = (not last_mod) or (old_info.get('_last_modified') == last_mod)
            same_etag = (not etag) or (old_info.get('_etag') == etag)
            if same_size and same_lm and same_etag:
                doc['PDF_Info'] = old_info
                reused += 1
                continue

        if content_len and content_len > MAX_PDF_BYTES:
            print(f'   Überspringe sehr großes PDF ({content_len // (1024*1024)} MB): {doc.get("Titel")}')
            continue

        try:
            pdf_bytes, dl_lm, dl_etag = download_pdf_bytes(url)
            info = extract_pdf_info_from_bytes(pdf_bytes, url=url,
                                               last_modified=dl_lm or last_mod,
                                               etag=dl_etag or etag)
            if info:
                doc['PDF_Info'] = info
                extracted += 1
                print(f'   PDF ausgelesen: {doc.get("Titel")} -> Ver={info.get("Version", "-")} | DokNr={info.get("Dokumentnummer", "-")} | Erstellt={info.get("Erstellungsdatum", "-")}')
        except Exception as exc:
            print(f'⚠️ PDF-Vorabauslesung fehlgeschlagen für {url}: {exc}')

    print(f'Fronius PDF-Metadaten: {extracted} neu ausgelesen, {reused} aus Cache, {skipped_lang} Fremdsprachen übersprungen.')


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
    try:
        extra_urls = load_fronius_urls(directory)
        documents = collect_documents(fetch, extra_urls=extra_urls) if extra_urls else collect_documents(fetch)
        if fetch is request:
            add_warranty_documents(documents)
            documents = dict(sorted(documents.items()))
            old_documents = load_json(directory / DATA_FILE, {})
            enrich_documents_with_pdf_info(documents, old_documents)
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
