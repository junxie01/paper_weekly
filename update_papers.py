import requests
import feedparser
import json
from pathlib import Path
import time
import re
from datetime import datetime, timedelta
from deep_translator import GoogleTranslator
from deep_translator.exceptions import TooManyRequests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 创建 session 并配置重试策略
session = requests.Session()

# 配置重试策略：最多重试3次，间隔1秒
retry_strategy = Retry(
    total=3,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["HEAD", "GET", "OPTIONS"]
)
adapter = HTTPAdapter(max_retries=retry_strategy)
session.mount("https://", adapter)
session.mount("http://", adapter)

# ==========================================
# 1. 核心配置：5大专题与精准关键词
# ==========================================
TOPICS = {
    'cryoseismology': {
        'name_zh': '冰川地震学',
        'keywords': ['glacier seismology', 'icequake', 'ice shelf collapse', 'iceberg calving', 'glacial seismicity'],
        'file': 'data_cryo.json'
    },
    'das': {
        'name_zh': '分布式光纤传感',
        'keywords': ['Distributed Acoustic Sensing', 'DAS', 'distributed fiber optic sensing', 'phase-sensitive OTDR', 'fiber optic seismic monitoring'],
        'file': 'data_das.json'
    },
    'surface_wave': {
        'name_zh': '面波研究',
        'keywords': ['surface wave', 'Rayleigh wave', 'Love wave', 'surface wave detection', 'ambient noise interferometry'],
        'file': 'data_surface.json'
    },
    'imaging': {
        'name_zh': '地震成像',
        'keywords': ['seismic tomography', 'surface wave tomography', 'body wave tomography', 'full waveform inversion', 'seismic imaging'],
        'file': 'data_imaging.json'
    },
    'earthquake': {
        'name_zh': '地震研究',
        'keywords': ['earthquake source', 'microseismic monitoring', 'focal mechanism', 'source mechanism inversion', 'seismic source location'],
        'file': 'data_earthquake.json'
    },
    'ai': {
        'name_zh': '人工智能',
        'keywords': [
            'machine learning seismic',
            'deep learning earthquake',
            'neural network seismology',
            'AI earthquake prediction',
            'machine learning wave',
            'deep learning geophysics',
            'neural network seismic detection',
            'AI seismic imaging',
            'machine learning tremor',
            'deep learning fault'
        ],
        'file': 'data_ai.json'
    }
}

JOURNALS = [
    'Nature', 'Science', 'Nature Geoscience', 'Science Advances',
    'Journal of Geophysical Research: Solid Earth', 'Geophysical Research Letters',
    'Earth and Planetary Science Letters', 'Geophysical Journal International',
    'Seismological Research Letters', 'The Cryosphere', 'Bulletin of the Seismological Society of America'
]

def clean_abstract(text):
    """Clean upstream JATS/Atom markup; do not manufacture an abstract."""
    if not text:
        return ""
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'^(?:Abstract\b|摘要|抽象的。?)\s*[:：]?\s*', '', text.strip(), flags=re.IGNORECASE)
    return " ".join(text.split())


translation_rate_limited = False


def abstract_fields(text, paper_id, max_len=2000):
    global translation_rate_limited
    raw = clean_abstract(text)
    if not raw:
        return {'abs_zh': '', 'abs_original': '', 'abstract_status': 'missing'}
    if translation_rate_limited:
        return {'abs_zh': '', 'abs_original': raw, 'abstract_status': 'translation_skipped_rate_limit'}
    try:
        translated = clean_abstract(GoogleTranslator(source='auto', target='zh-CN').translate(raw[:max_len]))
        if not translated or translated == raw:
            if translated == raw:
                return {'abs_zh': '', 'abs_original': raw, 'abstract_status': 'original'}
            raise ValueError('empty translation')
        return {'abs_zh': translated, 'abs_original': raw, 'abstract_status': 'translated'}
    except Exception as exc:
        if isinstance(exc, TooManyRequests):
            translation_rate_limited = True
            print("翻译服务限流；本轮剩余摘要直接使用原文")
        # Exception type diagnoses upstream trouble without disclosing the query text.
        print(f"摘要翻译失败 [{paper_id}]: {type(exc).__name__}；保留原文")
        return {'abs_zh': '', 'abs_original': raw, 'abstract_status': 'translation_failed'}


def search_crossref(topic_config, max_results=10):
    print(f"正在 Crossref 检索 ({topic_config['name_zh']})...")
    response = session.get('https://api.crossref.org/works', params={
        'query': " ".join(topic_config['keywords']),
        'filter': ','.join([f"container-title:{j}" for j in JOURNALS] + ["type:journal-article"]),
        'sort': 'published', 'order': 'desc', 'rows': max_results,
    }, timeout=30)
    response.raise_for_status()
    data = response.json()
    items = data.get('message', {}).get('items')
    if data.get('status') != 'ok' or not isinstance(items, list):
        raise ValueError('invalid Crossref result')
    papers = []
    for item in items:
        doi = item['DOI']
        authors = item.get('author', [])
        first_author = f"{authors[0].get('given', '')} {authors[0].get('family', '')}".strip() if authors else "N/A"
        corr_author = f"{authors[-1].get('given', '')} {authors[-1].get('family', '')}".strip() if authors else "N/A"
        affiliation = authors[0].get('affiliation', [{}])[0].get('name', '未知机构') if (authors and authors[0].get('affiliation')) else "未知机构"
        papers.append({
            'id': doi,
            'title': (item.get('title') or ['No Title'])[0],
            'url': f"https://doi.org/{doi}",
            'first_author': first_author,
            'corr_author': corr_author,
            'affiliation': affiliation,
            **abstract_fields(item.get('abstract'), doi),
            'source': (item.get('container-title') or ['Journal'])[0],
            'published': str(item.get('created', {}).get('date-parts', [[datetime.now().year]])[0][0]),
        })
    return papers


# arXiv asks legacy API clients to issue one request at a time, with >=3 s between
# requests. Use a separate session so low-level instant retries cannot bypass this.
arxiv_session = requests.Session()
last_arxiv_request_end = None


def fetch_arxiv(params):
    global last_arxiv_request_end
    if last_arxiv_request_end is not None:
        time.sleep(max(0, 3 - (time.monotonic() - last_arxiv_request_end)))
    try:
        response = arxiv_session.get('https://export.arxiv.org/api/query', params=params, timeout=30)
        response.raise_for_status()
    finally:
        last_arxiv_request_end = time.monotonic()
    feed = feedparser.parse(response.content)
    total = feed.feed.get('opensearch_totalresults')
    if feed.bozo or not str(total).isdigit() or (not feed.entries and int(total) > 0):
        raise ValueError('invalid or incomplete arXiv Atom feed')
    papers = []
    for entry in feed.entries:
        if not re.match(r'^https?://arxiv\.org/abs/[^?#]+$', entry.id):
            raise ValueError('unexpected arXiv entry URL')
        paper_id = entry.id.split('/abs/', 1)[1]
        authors = entry.get('authors', [])
        papers.append({
            'id': paper_id,
            'title': " ".join(entry.title.split()),
            'url': entry.id,
            'first_author': authors[0].name if authors else "N/A",
            'corr_author': "N/A",
            'affiliation': "arXiv Preprint",
            **abstract_fields(entry.get('summary'), paper_id),
            'source': 'arXiv',
            'published': entry.published[:10],
        })
    return papers


def search_arxiv(topic_config, max_results=5):
    print(f"正在 arXiv 检索 ({topic_config['name_zh']})...")
    return fetch_arxiv({
        'search_query': " OR ".join(f'all:"{k}"' for k in topic_config['keywords']),
        'sortBy': 'submittedDate', 'sortOrder': 'descending', 'max_results': max_results,
    })


def paper_source(paper):
    return 'arxiv' if str(paper.get('source', '')).lower() == 'arxiv' else 'crossref'


def refresh_topic(config, previous, now):
    """Refresh each source independently. An empty successful feed is not a failure."""
    results = []
    statuses = {}
    stamp = now.isoformat(timespec='seconds')
    sources = (('crossref', search_crossref), ('arxiv', search_arxiv))
    for source, search in sources:
        old = [p for p in previous.get('papers', []) if paper_source(p) == source]
        previous_status = previous.get('source_status', {}).get(source, {})
        try:
            found = search(config)
        except (requests.RequestException, ValueError, KeyError, IndexError, AttributeError, TypeError) as exc:
            response = getattr(exc, 'response', None)
            code = response.status_code if response is not None else None
            error = f"HTTP {code}" if code else type(exc).__name__
            print(f"{source} 抓取失败 ({config['name_zh']}): {error}；沿用 {len(old)} 条")
            statuses[source] = {'state': 'stale' if old else 'unavailable',
                                'last_success_at': previous_status.get('last_success_at'),
                                'error': error, 'count': len(old)}
            results.extend(old)
        else:
            statuses[source] = {'state': 'fresh', 'last_success_at': stamp, 'count': len(found)}
            results.extend(found)
    results.sort(key=lambda x: str(x.get('published', '')), reverse=True)
    date_range = f"{now - timedelta(days=7):%Y-%m-%d} 至 {now:%Y-%m-%d %H:%M}"
    return {
        'last_update': date_range if any(s['state'] == 'fresh' for s in statuses.values()) else previous.get('last_update'),
        'topic_name': config['name_zh'],
        'last_attempt_at': stamp,
        'source_status': statuses,
        'papers': results,
    }


def main(target_dir='.', now=None):
    global translation_rate_limited
    translation_rate_limited = False
    now = now if now is not None else datetime.now().astimezone()
    for config in TOPICS.values():
        print(f"\n--- 正在更新: {config['name_zh']} ---")
        path = Path(target_dir) / config['file']
        previous = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        updated = refresh_topic(config, previous, now)
        tmp_path = path.with_suffix('.json.tmp')
        tmp_path.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        tmp_path.replace(path)
    print("\n地震学周报更新结束；各来源的更新状态见 source_status。")


if __name__ == "__main__":
    main()
