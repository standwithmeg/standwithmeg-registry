"""
Generate state-specific Family Court Data Reports as PDF using the v2 HTML template.

Uses the same stat-computation logic as agent.py (state_stats, top_quotes,
children_impact) and renders via Jinja2 + WeasyPrint.

Usage:
    python generate_state_pdf.py --source=supabase MT
    python generate_state_pdf.py --source=supabase --all-30plus
    python generate_state_pdf.py --source=xlsx MT
"""
from __future__ import annotations
import hashlib, json, os, sys, statistics
from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from actor_slides import attach_actor_slides, load_slide_manifest

import openpyxl
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
WEBSITE_ROOT = BASE_DIR.parent.parent
MASTER_PATH = BASE_DIR / "outputs" / "SWM_MASTER_LATEST.xlsx"
TEMPLATE_DIR = BASE_DIR / "templates"
OUTPUT_DIR = BASE_DIR / "outputs" / "state_packets_pdf"
PUBLIC_STATE_REPORTS_DIR = WEBSITE_ROOT / "public" / "state-reports"
PDF_CACHE_PATH = PUBLIC_STATE_REPORTS_DIR / ".regen-cache.json"
SHEET_NAME = "Sheet1"

COLS = {'state':1,'atty_fees':2,'gal_fees':3,'therapy_fees':4,'reunif_fees':5,
        'other_fees':6,'lost_wages':7,'asset_loss':8,'first_name':9,
        'permission':11,'quote':12,'case_status':13,'system':14,'duration':15,
        'custody':16,'pro_se':18,'legal_rep':19,'months_lost':21,'allegation':24,
        'county':30,'created_at':31}

ACTOR_PAGE_BUDGET_FIRST = 3400
ACTOR_PAGE_BUDGET_REST = 3400
ACTOR_FRAGMENT_TARGET = 2800
ACTOR_COMMENT_CHUNK_CHARS = 1800

STATE_NAMES = {
    "AL":"Alabama","AK":"Alaska","AZ":"Arizona","AR":"Arkansas","CA":"California","CO":"Colorado","CT":"Connecticut",
    "DE":"Delaware","FL":"Florida","GA":"Georgia","HI":"Hawaii","ID":"Idaho","IL":"Illinois","IN":"Indiana",
    "IA":"Iowa","KS":"Kansas","KY":"Kentucky","LA":"Louisiana","ME":"Maine","MD":"Maryland","MA":"Massachusetts",
    "MI":"Michigan","MN":"Minnesota","MS":"Mississippi","MO":"Missouri","MT":"Montana","NE":"Nebraska","NV":"Nevada",
    "NH":"New Hampshire","NJ":"New Jersey","NM":"New Mexico","NY":"New York","NC":"North Carolina","ND":"North Dakota",
    "OH":"Ohio","OK":"Oklahoma","OR":"Oregon","PA":"Pennsylvania","RI":"Rhode Island","SC":"South Carolina",
    "SD":"South Dakota","TN":"Tennessee","TX":"Texas","UT":"Utah","VT":"Vermont","VA":"Virginia","WA":"Washington",
    "WV":"West Virginia","WI":"Wisconsin","WY":"Wyoming","DC":"District of Columbia",
}

# Populate the state-token blocklist now that STATE_NAMES exists.
_STATE_TOKENS = {abbr.upper() for abbr in STATE_NAMES.keys()} | {
    name.upper() for name in STATE_NAMES.values()
}

STATE_COUNTIES = {
    "AL":67,"AK":30,"AZ":15,"AR":75,"CA":58,"CO":64,"CT":8,"DE":3,"FL":67,"GA":159,
    "HI":5,"ID":44,"IL":102,"IN":92,"IA":99,"KS":105,"KY":120,"LA":64,"ME":16,"MD":24,
    "MA":14,"MI":83,"MN":87,"MS":82,"MO":115,"MT":56,"NE":93,"NV":17,"NH":10,"NJ":21,
    "NM":33,"NY":62,"NC":100,"ND":53,"OH":88,"OK":77,"OR":36,"PA":67,"RI":5,"SC":46,
    "SD":66,"TN":95,"TX":254,"UT":29,"VT":14,"VA":133,"WA":39,"WV":55,"WI":72,"WY":23,"DC":1,
}

CUSTODY_NORM = {"Yes": "50/50 Joint", "No": "No Contact / Total Loss of Access"}


def stable_json(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def pdf_template_version() -> str:
    files = [
        BASE_DIR / "generate_state_pdf.py",
        BASE_DIR / "lib_supabase_rows.py",
        BASE_DIR / "reporter_identity.py",
        BASE_DIR / "actor_slides.py",
        BASE_DIR / "actor_cover_renderer.py",
        WEBSITE_ROOT / "scripts/share-pages/render_spotlight.py",
        TEMPLATE_DIR / "state_report.html.j2",
        TEMPLATE_DIR / "actor_card.html.j2",
    ]
    assets_dir = BASE_DIR / "assets"
    if assets_dir.exists():
        files.extend(sorted(path for path in assets_dir.rglob("*") if path.is_file()))
    payload = [
        {
            "path": str(path.relative_to(WEBSITE_ROOT)),
            "sha256": sha256_file(path),
        }
        for path in files
    ]
    return sha256_text(stable_json(payload))


def read_pdf_cache() -> dict:
    try:
        data = json.loads(PDF_CACHE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_pdf_cache(cache: dict) -> None:
    PUBLIC_STATE_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    PDF_CACHE_PATH.write_text(stable_json(cache) + "\n")


def state_input_hash(state_abbr: str, rows: list, court_actors: list, version_hash: str, source: str, sponsor: dict | None = None) -> str:
    def actor_inputs(actor):
        fields = {k: v for k, v in actor.items() if k != "artwork_uri"}
        if fields.get("artwork_source") == "rebuilt" and fields.get("cover_html_sha256"):
            # Only locally rendered JPEGs are outputs. Published slides are inputs.
            fields.pop("artwork_sha256", None)
        return fields

    payload = {
        "state_abbr": state_abbr,
        "rows": rows,
        "court_actors": [actor_inputs(actor) for actor in court_actors],
        "template_version": version_hash,
        "source": source,
        # Regenerate when the cover sponsor changes (added/removed/edited).
        "sponsor": sponsor or None,
    }
    return sha256_text(stable_json(payload))

# Values that were entered into the County free-text field but are not
# counties — usually they are answers to an adjacent yes/no question, the
# state itself, or a country. They get filtered out of county aggregation
# so the report doesn't claim "Yes" or "Canada" is a Kansas county.
_COUNTY_JUNK = {
    'YES', 'NO', 'UNSURE', 'UNKNOWN', 'N/A', 'NA', 'NONE', 'NULL',
    'OTHER', 'INTERNATIONAL', 'INTERNATIONAL (LOCATION UNSPECIFIED)',
}
# Country names that show up in county fields when respondents are reporting
# from outside the US. Keep this list short and explicit.
_COUNTY_COUNTRY_JUNK = {
    'CANADA', 'MEXICO', 'UK', 'UNITED KINGDOM', 'AUSTRALIA',
    'GERMANY', 'FRANCE', 'IRELAND', 'NEW ZEALAND',
}

# _STATE_TOKENS — set of state abbreviations + full names used to reject
# 'CA' or 'California' typed where Los Angeles was meant. Populated above
# after STATE_NAMES is defined.

def safe_str(v):
    if v is None: return ""
    s = str(v).strip()
    return "" if s in ['None', 'nan', 'N/A'] else s


def normalize_county(v) -> str:
    """
    Whitespace-strip, title-case, and reject obvious non-county values.
    Returns "" for any value that should not appear in the county tally.
    """
    s = safe_str(v)
    if not s:
        return ""
    norm = " ".join(s.split())  # collapse internal whitespace
    upper = norm.upper()
    if upper in _COUNTY_JUNK or upper in _COUNTY_COUNTRY_JUNK:
        return ""
    if upper in _STATE_TOKENS:
        return ""
    # Title-case so "san diego" / "SAN DIEGO" / "San Diego " all collapse.
    # Preserve a trailing 'County' suffix if present without doubling it.
    title = norm.title()
    # Drop trailing " County" so "Johnson" and "Johnson County" merge.
    if title.endswith(" County"):
        title = title[: -len(" County")]
    return title


# System-Affected normalization: merge raw enum strings (e.g. "family_court")
# with their human-readable counterparts so the tally doesn't show two rows.
_SYSTEM_NORM = {
    'family_court': 'Family Court Only',
    'family court': 'Family Court Only',
    'cps': 'CPS Only',
    'cps (child protective services) only': 'CPS Only',
    'both': 'Both Family Court and CPS',
}

def normalize_system(v) -> str:
    s = safe_str(v)
    if not s:
        return ""
    return _SYSTEM_NORM.get(s.strip().lower(), s)

def safe_float(v):
    try:
        if v is None or str(v).strip() in ['', 'None', 'N/A']:
            return None
        return float(str(v).replace('$', '').replace(',', '').strip())
    except Exception:
        return None

def normalize_custody(v):
    s = safe_str(v)
    return CUSTODY_NORM.get(s, s)

_CASE_STATUS_NORM = {
    'unknown': 'Not provided',
    'currently involved / "stuck"': 'Active case: stuck or delayed',
    'currently involved / stuck': 'Active case: stuck or delayed',
    'i am currently stuck in an active case (prolonged, delayed, or no resolution)': 'Active case: stuck or delayed',
    'active - progress': 'Active case: progress being made',
    'case closed (within the last 2 years)': 'Case closed: within last 2 years',
    'case closed (more than 2 years ago)': 'Case closed: more than 2 years ago',
    'experienced as a child': 'Experienced as a child',
    'i was a child of family court or cps': 'Experienced as a child',
    'i experienced this as a child in family court or cps': 'Experienced as a child',
    'i experienced this as a child in family court or child welfare / child protection agency': 'Experienced as a child',
    'not in court but still affected': 'Not in court but still affected',
    'i am not currently in court but still affected': 'Not in court but still affected',
}

def normalize_case_status(v):
    s = safe_str(v)
    if not s:
        return ''
    return _CASE_STATUS_NORM.get(s.lower(), s)


_DURATION_NORM = {
    '1-3 years': '1 – 3 years',
    '1 - 3 years': '1 – 3 years',
    '1 to 3 years': '1 – 3 years',
    '3-5 years': '3 – 5 years',
    '3 - 5 years': '3 – 5 years',
    '3 to 5 years': '3 – 5 years',
    '5-10 years': '5 – 10 years',
    '5 - 10 years': '5 – 10 years',
    '5 to 10 years': '5 – 10 years',
}


def normalize_duration(v):
    s = safe_str(v)
    if not s:
        return ''
    return _DURATION_NORM.get(s.lower(), s)

def load_survey(path):
    wb = openpyxl.load_workbook(str(path), read_only=True)
    ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.active
    return [list(r) for r in ws.iter_rows(values_only=True) if any(c for c in r)]


_INVALID_LOCATION_VALUES = {'None', 'nan', '', 'State of Occurrence', 'Unsure'}


def _title_case_location(raw: str) -> str:
    tokens = raw.lower().split()
    small = {"of", "the", "and", "in", "for"}
    return " ".join(
        token if idx > 0 and token in small else token[:1].upper() + token[1:]
        for idx, token in enumerate(tokens)
    )


def normalize_report_location(raw: str) -> str:
    location = " ".join(safe_str(raw).split())
    if location in _INVALID_LOCATION_VALUES:
        return ""
    upper = location.upper()
    if upper in STATE_NAMES:
        return upper
    return _title_case_location(location)


def is_us_state_location(location: str) -> bool:
    return location.upper() in STATE_NAMES


def report_location_name(location: str) -> str:
    upper = location.upper()
    if upper in STATE_NAMES:
        return STATE_NAMES[upper]
    return _title_case_location(location)


# Cover banner image per location. US states and any location not listed
# below fall back to the default US-flag banner. Add a country here (keyed
# by its uppercased name) to give it its own flag-themed cover image, and
# drop the matching file into scripts/pdf/assets/.
DEFAULT_COVER_IMAGE = "meg-with-words-web.jpg"
COVER_IMAGE_BY_LOCATION = {
    "AUSTRIA": "cover-austria.svg",
    "CANADA": "cover-canada-web.jpg",
}


def cover_image_for(location: str) -> str:
    """Return the cover banner asset filename for a location."""
    return COVER_IMAGE_BY_LOCATION.get(location.upper(), DEFAULT_COVER_IMAGE)


def build_states(rows):
    by_state = defaultdict(list)
    for row in rows:
        s = normalize_report_location(row[1])
        if s:
            by_state[s].append(row)
    return by_state

def state_stats(rows):
    n = len(rows)
    if not n:
        return {}
    # Per-field sanity caps. Values above these are treated as data-entry
    # errors (e.g. someone typing a date into a months field, or adding an
    # extra zero to a dollar amount) and excluded from the stats.
    FIN_MAX = {
        'atty_fees':    5_000_000,
        'gal_fees':       500_000,
        'therapy_fees':   500_000,
        'reunif_fees':    500_000,
        'other_fees':     500_000,
        'lost_wages':   5_000_000,
        'asset_loss':  10_000_000,
        'months_lost':        240,   # 20 years
    }
    def fin(k):
        cap = FIN_MAX.get(k)
        vals = []
        for r in rows:
            if COLS[k] >= len(r):
                continue
            value = safe_float(r[COLS[k]])
            if value is None or value < 0:
                continue
            if cap is not None and value > cap:
                continue
            vals.append(value)
        if not vals:
            return {'mean': None, 'median': None, 'sum': None, 'n': 0}
        return {
            'mean': round(sum(vals) / len(vals)),
            'median': round(statistics.median(vals)),
            'sum': round(sum(vals)),
            'n': len(vals),
        }

    EXPENSE_KEYS = ['atty_fees', 'gal_fees', 'therapy_fees', 'reunif_fees',
                    'other_fees', 'lost_wages', 'asset_loss']

    def family_totals():
        # Row-level totals are still useful as an internal check, but they are
        # too sensitive to sparse optional fields for the public all-category
        # burden estimate.
        totals = []
        for r in rows:
            t = 0.0
            has_any = False
            for k in EXPENSE_KEYS:
                if COLS[k] >= len(r):
                    continue
                v = safe_float(r[COLS[k]])
                cap = FIN_MAX.get(k)
                if v is None or v < 0:
                    continue
                if cap is not None and v > cap:
                    continue
                t += v
                has_any = True
            if has_any:
                totals.append(t)
        if not totals:
            return {'median': None, 'mean': None, 'sum': None, 'n': 0}
        return {
            'median': round(statistics.median(totals)),
            'mean':   round(sum(totals) / len(totals)),
            'sum':    round(sum(totals)),
            'n':      len(totals),
        }

    def estimated_family_impact(financial):
        """
        Earlier headline metric: sum of per-category medians. Kept for backward
        compatibility / the family_total fallback below. Public PDFs now use
        median_family_burden() instead — see comment there.
        """
        medians = [
            financial[k]['median']
            for k in EXPENSE_KEYS
            if financial.get(k, {}).get('median') is not None
        ]
        if not medians:
            return {'median': None, 'n': 0}
        return {'median': round(sum(medians)), 'n': len(medians)}

    # Minimum number of non-zero expense categories a family must report to
    # contribute to the Median Family Burden headline. Below this, the row is
    # almost always a half-filled or skipped financial section, and including
    # those flat-zero rows pulls the median toward $0 even when peer families
    # reported five-figure costs. Three is conservative — it admits any family
    # who answered enough of the financial section to characterize their case.
    BURDEN_MIN_NONZERO_CATS = 3
    # Minimum total dollars a family must report across the seven expense
    # categories to be included in the burden median. Catches obvious junk
    # rows like "$1,$1,$1,$1,$1,$1,$0" (which would otherwise satisfy the 3+
    # categories rule). Set conservatively low — a real but tiny case at
    # $500 in attorney fees + $500 in lost wages still clears this when the
    # third category brings the total above $1,000.
    BURDEN_MIN_TOTAL = 1_000

    def median_family_burden():
        """
        Median total reported expense across the families that meaningfully
        filled out the financial section. We count a family iff:
          - they reported a non-zero amount in BURDEN_MIN_NONZERO_CATS or
            more of the seven expense categories, AND
          - their total reported across the seven categories is at least
            BURDEN_MIN_TOTAL dollars (filters obvious typo / joke rows).
        Then we take the median of their per-family totals.

        This is a *true* median of *real* family totals — no synthetic sum of
        category medians, and no assumption that every family experienced
        every category. Applies the same per-category sanity caps as fin().
        """
        totals = []
        for r in rows:
            t = 0.0
            nonzero = 0
            valid_row = False
            for k in EXPENSE_KEYS:
                if COLS[k] >= len(r):
                    continue
                v = safe_float(r[COLS[k]])
                cap = FIN_MAX.get(k)
                if v is None or v < 0:
                    continue
                if cap is not None and v > cap:
                    continue
                t += v
                valid_row = True
                if v > 0:
                    nonzero += 1
            if (valid_row
                    and nonzero >= BURDEN_MIN_NONZERO_CATS
                    and t >= BURDEN_MIN_TOTAL):
                totals.append(t)
        if not totals:
            return {'median': None, 'mean': None, 'sum': None, 'n': 0,
                    'min_nonzero_cats': BURDEN_MIN_NONZERO_CATS,
                    'min_total': BURDEN_MIN_TOTAL}
        return {
            'median': round(statistics.median(totals)),
            'mean':   round(sum(totals) / len(totals)),
            'sum':    round(sum(totals)),
            'n':      len(totals),
            'min_nonzero_cats': BURDEN_MIN_NONZERO_CATS,
            'min_total': BURDEN_MIN_TOTAL,
        }

    def topic_values(k):
        if k == 'custody':
            norm = normalize_custody
        elif k == 'county':
            norm = normalize_county
        elif k == 'system':
            norm = normalize_system
        elif k == 'case_status':
            norm = normalize_case_status
        elif k == 'duration':
            norm = normalize_duration
        else:
            norm = safe_str
        values = []
        for r in rows:
            if COLS[k] >= len(r):
                continue
            value = norm(r[COLS[k]])
            if value:
                values.append(value)
        return values

    def top(k, t=8):
        c = Counter(topic_values(k))
        return c.most_common(t)

    def answered_count(k):
        return len(topic_values(k))

    pro_se_answers = [
        safe_str(r[COLS['pro_se']])
        for r in rows
        if COLS['pro_se'] < len(r) and safe_str(r[COLS['pro_se']])
    ]
    legal_rep_answers = [
        safe_str(r[COLS['legal_rep']])
        for r in rows
        if COLS['legal_rep'] < len(r) and safe_str(r[COLS['legal_rep']])
    ]
    prose = sum(1 for answer in pro_se_answers if 'yes' in answer.lower() or 'pro se' in answer.lower())
    ran = sum(1 for answer in legal_rep_answers if 'ran out' in answer.lower())
    # Count all unique normalized counties for the cover-page stat. The
    # top-N list is capped, so deriving counties_represented from len(top)
    # would always max out at the cap.
    unique_counties = {
        normalize_county(r[COLS['county']])
        for r in rows
        if normalize_county(r[COLS['county']])
    }
    financial = {k: fin(k) for k in EXPENSE_KEYS}
    return {
        'total': n,
        'pro_se_count': prose,
        'pro_se_n': len(pro_se_answers),
        'pro_se_pct': round(prose / len(pro_se_answers) * 100, 1) if pro_se_answers else 0,
        'ran_out_count': ran,
        'legal_rep_n': len(legal_rep_answers),
        'ran_out_pct': round(ran / len(legal_rep_answers) * 100, 1) if legal_rep_answers else 0,
        'financial': financial,
        'family_total': family_totals(),
        'estimated_family_impact': estimated_family_impact(financial),
        'family_burden': median_family_burden(),
        'months_lost': fin('months_lost'),
        'case_status': top('case_status'), 'system': top('system'), 'duration': top('duration'),
        'custody': top('custody'), 'allegations': top('allegation', 10), 'counties': top('county', 10),
        'case_status_n': answered_count('case_status'),
        'system_n': answered_count('system'),
        'duration_n': answered_count('duration'),
        'custody_n': answered_count('custody'),
        'allegations_n': answered_count('allegation'),
        'counties_n': answered_count('county'),
        'counties_unique': len(unique_counties),
    }

def children_impact(rows):
    total_children = 0
    submissions_with_children = 0
    for r in rows:
        if 17 >= len(r):
            continue
        raw = safe_str(r[17])
        if not raw:
            continue
        try:
            n = int(float(raw))
        except Exception:
            continue
        if n < 0 or n > 20:
            continue
        total_children += n
        submissions_with_children += 1
    avg = round(total_children / submissions_with_children, 1) if submissions_with_children else None
    return {
        'total_children': total_children,
        'submissions_with_children': submissions_with_children,
        'avg_children': avg,
    }

def score_quote(q, p):
    if not q or len(q) < 20:
        return 0
    pl = p.lower()
    if 'do not share' in pl or 'data purposes' in pl:
        return 0
    perm = 3 if 'share away' in pl else 2 if 'first name' in pl else 1 if 'anonymous' in pl else 0
    if not perm:
        return 0
    power = ['took my', 'stolen', 'ripped', 'no trial', 'no due process', 'false', 'corrupt', 'destroyed',
             'children', 'kids', 'silence', 'fraud', 'abuse', 'pay to play', 'gal', 'judge', 'cps',
             'lost everything', 'no contact', 'trauma', 'rights', 'attorney']
    words = sum(2 for w in power if w in q.lower())
    l = len(q)
    length = 5 if 30 <= l <= 150 else 3 if l <= 300 else 1
    return perm + words + length

QUOTE_MAX_CHARS = 280  # keeps voice cards a uniform size so they don't bleed off the page

def _trim_quote(q):
    q = " ".join(q.split())  # collapse whitespace
    if len(q) <= QUOTE_MAX_CHARS:
        return q
    cut = q[:QUOTE_MAX_CHARS].rsplit(' ', 1)[0].rstrip(' ,;:-')
    return cut + " […]"

def top_quotes(rows, n=None):
    scored = []
    for r in rows:
        q = safe_str(r[COLS['quote']])
        full_q = " ".join(q.split())
        p = safe_str(r[COLS['permission']])
        fn = safe_str(r[COLS['first_name']])
        if 'do not share' in p.lower() or 'data purposes' in p.lower():
            continue
        s = score_quote(q, p)
        if s > 0 and q:
            pl = p.lower()
            attr = fn if ('share away' in pl or 'first name' in pl) and fn not in ['None', '', 'nan'] else "Anonymous Parent"
            scored.append({
                'quote': _trim_quote(q),
                'full_quote': full_q,
                'score': s,
                'attribution': attr,
                'permission': p,
            })
    scored.sort(key=lambda x: x['score'], reverse=True)
    return scored if n is None else scored[:n]


FULL_QUOTE_CHARS_PER_LINE = 92
FULL_QUOTE_LINE_H = 15
FULL_QUOTE_CARD_VPAD = 34
FULL_QUOTE_CITE_LINE = 20
FULL_QUOTE_GAP = 10
FULL_QUOTE_PAGE_BUDGET = 730
FULL_QUOTE_CHUNK_CHARS = 1700


def _split_quote_text(text, max_chars=FULL_QUOTE_CHUNK_CHARS):
    """Split unusually long quotes across appendix cards without truncating."""
    text = " ".join(str(text or "").split())
    if len(text) <= max_chars:
        return [text] if text else []
    chunks = []
    remaining = text
    while len(remaining) > max_chars:
        cut = remaining[:max_chars].rsplit(" ", 1)[0].rstrip()
        if len(cut) < max_chars * 0.6:
            cut = remaining[:max_chars].rstrip()
        chunks.append(cut)
        remaining = remaining[len(cut):].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _full_quote_card_height(text):
    chars = len(text or "")
    lines = max(1, -(-chars // FULL_QUOTE_CHARS_PER_LINE))
    return lines * FULL_QUOTE_LINE_H + FULL_QUOTE_CITE_LINE + FULL_QUOTE_CARD_VPAD


def full_quote_pages(quotes):
    """Pack every approved/shareable full quote into appendix pages."""
    cards = []
    for q in quotes:
        chunks = _split_quote_text(q.get('full_quote') or q.get('quote') or "")
        for idx, chunk in enumerate(chunks):
            attribution = q['attribution']
            if len(chunks) > 1:
                attribution = f"{attribution} ({idx + 1}/{len(chunks)})"
            cards.append({
                'quote': chunk,
                'attribution': attribution,
            })

    pages = []
    page = []
    used = 0
    for card in cards:
        h = _full_quote_card_height(card['quote'])
        if page and used + h + FULL_QUOTE_GAP > FULL_QUOTE_PAGE_BUDGET:
            pages.append({'cards': page})
            page = []
            used = 0
        page.append(card)
        used += h + FULL_QUOTE_GAP
    if page:
        pages.append({'cards': page})
    return pages


def fmt_dollar(v):
    if v is None:
        return "—"
    return f"${v:,}"

def fmt_num(v):
    if v is None:
        return "N/A"
    return f"{v:,}" if isinstance(v, int) else str(v)


def _bar_items(top_list, total):
    """Convert a list of (label, count) tuples into template-ready dicts with bar_pct."""
    if not top_list:
        return []
    max_count = top_list[0][1] if top_list else 1
    items = []
    for label, count in top_list:
        pct = round(count / total * 100) if total else 0
        bar_pct = round(count / max_count * 100) if max_count else 0
        items.append({'label': label, 'count': count, 'pct': pct, 'bar_pct': bar_pct})
    return items


def _check_outlier(vals):
    """Return True if the max value is more than 3 standard deviations above the mean."""
    if len(vals) < 3:
        return False
    mean = sum(vals) / len(vals)
    sd = statistics.stdev(vals)
    return sd > 0 and (max(vals) - mean) / sd > 3


def _get_asset_loss_vals(rows):
    vals = []
    for r in rows:
        if COLS['asset_loss'] >= len(r):
            continue
        v = safe_float(r[COLS['asset_loss']])
        if v is not None:
            vals.append(v)
    return vals


def _paginate_court_actors(actors):
    """Split the court_actor list into one or more page-sized chunks.

    The Court Actors page now shows full anonymized comments per family, so
    a single state can run several pages. Without pagination, long comments
    or the per-actor complaint-packet block can overflow the fixed page
    height and bleed into the next section.

    Heuristic: estimate content "weight" by total character count of comments
    plus per-actor / per-comment / complaint-block overhead, with a wrap
    penalty for single comments that span multiple visual lines. The first
    page has less budget because it carries the section heading and lede.

    Returns: list[list[dict]] where each inner list is one page's actors.
    """
    if not actors:
        return []

    pages: list[list[dict]] = []
    current: list[dict] = []
    current_weight = 0

    def flush_current() -> None:
        nonlocal current, current_weight
        if current:
            pages.append(current)
            current = []
            current_weight = 0

    for actor in actors:
        fragments = _split_court_actor(actor)
        if len(fragments) > 1:
            # Oversized cards get dedicated continuation pages. This keeps the
            # repeated actor header with its family text and guarantees every
            # fragment fits even on the first actor page (which also has the
            # section heading and privacy lede).
            flush_current()
            pages.extend([[fragment] for fragment in fragments])
            continue

        fragment = fragments[0]
        weight = _court_actor_card_weight(fragment)
        budget = ACTOR_PAGE_BUDGET_FIRST if not pages else ACTOR_PAGE_BUDGET_REST
        if current and current_weight + weight > budget:
            flush_current()
            budget = ACTOR_PAGE_BUDGET_REST
        current.append(fragment)
        current_weight += weight

    flush_current()
    return pages


def _split_comment_text(text: str, max_chars: int = ACTOR_COMMENT_CHUNK_CHARS) -> list[str]:
    """Split a long family comment at word boundaries without dropping text."""
    value = str(text or "")
    if len(value) <= max_chars:
        return [value]

    chunks: list[str] = []
    start = 0
    while start < len(value):
        end = min(start + max_chars, len(value))
        if end < len(value):
            boundary = value.rfind(" ", start, end + 1)
            if boundary > start:
                end = boundary
        chunk = value[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start = end
        while start < len(value) and value[start].isspace():
            start += 1
    return chunks or [value]


def _split_court_actor(actor: dict, weight_fn=None, target=None) -> list[dict]:
    """Return renderable fragments for one actor while preserving every comment.

    A fixed-height PDF page cannot safely contain a card heavier than the page
    budget. Long comments are therefore split at word boundaries and packed
    into repeated, clearly labelled actor-card continuations. The complaint
    packet block appears once, on the final fragment.
    """
    weight_fn = weight_fn or _court_actor_card_weight
    target = ACTOR_FRAGMENT_TARGET if target is None else target
    if weight_fn(actor) <= target:
        single = dict(actor)
        single["continuation_index"] = 1
        single["continuation_total"] = 1
        single["comments"] = [
            {**comment, "source_comment_index": index}
            for index, comment in enumerate(actor.get("comments", []) or [])
        ]
        return [single]

    comment_units: list[dict] = []
    for source_index, comment in enumerate(actor.get("comments", []) or []):
        pieces = _split_comment_text(comment.get("note", ""), max_chars=1050 if actor.get("artwork_uri") else ACTOR_COMMENT_CHUNK_CHARS)
        for piece_index, piece in enumerate(pieces):
            comment_units.append({
                **comment,
                "note": piece,
                "source_comment_index": source_index,
                "continued_from_previous": piece_index > 0,
                "continues": piece_index < len(pieces) - 1,
            })

    base = dict(actor)
    base["complaint_packet_url"] = None
    base["complaint_agency_name"] = None
    fragments: list[dict] = []
    current_comments: list[dict] = []

    for comment in comment_units:
        candidate = {**base, "comments": current_comments + [comment]}
        measured_candidate = {**candidate, "complaint_packet_url": actor.get("complaint_packet_url"),
                              "complaint_agency_name": actor.get("complaint_agency_name"),
                              "continuation_index": 1, "continuation_total": 2}
        if current_comments and weight_fn(measured_candidate) > target:
            fragments.append({**base, "comments": current_comments})
            current_comments = [comment]
        else:
            current_comments.append(comment)

    if current_comments or not fragments:
        fragments.append({**base, "comments": current_comments})

    total = len(fragments)
    for index, fragment in enumerate(fragments):
        fragment["continuation_index"] = index + 1
        fragment["continuation_total"] = total
        if index == total - 1:
            fragment["complaint_packet_url"] = actor.get("complaint_packet_url")
            fragment["complaint_agency_name"] = actor.get("complaint_agency_name")
    return fragments


def _paginate_measured_actors(actors, measure, first_budget, rest_budget, ending_reserve=0):
    """Pack actual rendered card heights; split only cards too tall for a page."""
    pages = []
    current = []
    used = 0
    for actor_index, actor in enumerate(actors):
        reserve = ending_reserve if actor_index == len(actors) - 1 else 0
        whole = {**actor, "continuation_index": 1, "continuation_total": 1,
                 "comments": [{**comment, "source_comment_index": index}
                              for index, comment in enumerate(actor.get("comments", []))]}
        height = measure(whole)
        budget = (rest_budget if pages else first_budget) - reserve
        # Prefer keeping the entire actor together on the next page over
        # splitting comments just to fill the end of the current page.
        if current and height > budget - used:
            pages.append(current)
            current = []
            used = 0
            budget = rest_budget - reserve
        if height <= budget:
            fragments = [whole]
        else:
            # Reserve the final complaint block and continuation badge while
            # measuring fragments, so neither can create a late overflow.
            fragments = _split_court_actor(whole, measure, budget - 8)
        for fragment in fragments:
            height = measure(fragment)
            budget = (rest_budget if pages else first_budget) - reserve
            if current and used + height > budget:
                pages.append(current)
                current = []
                used = 0
                budget = rest_budget - reserve
            if height > budget:
                raise ValueError(f"Actor card cannot fit the printable page: {actor['name']}")
            current.append(fragment)
            used += height
    if current:
        pages.append(current)
    return pages


def _measure_actor_pagination(page, env, actors):
    bounds = page.evaluate("""() => {
      const sections = [...document.querySelectorAll('.actor-page')];
      const first = sections[0];
      const intro = first.querySelector('.lede');
      const footerTop = first.querySelector('.page-foot').getBoundingClientRect().top;
      const cardsTop = first.querySelector('.actor-cards').getBoundingClientRect().top;
      const note = sections[sections.length - 1].querySelector('.footnote');
      const reserve = note ? note.getBoundingClientRect().height + 22 : 0;
      const extra = intro ? intro.getBoundingClientRect().height + parseFloat(getComputedStyle(intro).marginBottom) : 0;
      return {first: footerTop - cardsTop - 8, rest: footerTop - cardsTop - 8 + extra, reserve};
    }""")
    template = env.get_template("actor_card.html.j2")
    # A card measured alone has both the first-card top rule and the
    # last-card bottom rule. Charge those edges once per page, rather than
    # once per actor, so several small cards can use the available space.
    edge_extra = page.evaluate("""html => {
      const slot = document.querySelector('.actor-page .actor-cards');
      slot.innerHTML = html;
      const card = slot.querySelector('.actor-card');
      const singleHeight = card.getBoundingClientRect().height;
      card.before(document.createElement('div'));
      card.after(document.createElement('div'));
      return singleHeight - card.getBoundingClientRect().height;
    }""", template.render(actor={"continuation_index": 1, "continuation_total": 1, **actors[0]}))
    def measure(actor):
        actor = {"continuation_index": 1, "continuation_total": 1, **actor}
        html = template.render(actor=actor)
        return page.evaluate("""html => {
          const slot = document.querySelector('.actor-page .actor-cards');
          slot.innerHTML = '<div></div>' + html + '<div></div>';
          return slot.querySelector('.actor-card').getBoundingClientRect().height;
        }""", html)
    return _paginate_measured_actors(actors, measure, bounds["first"] - edge_extra,
                                     bounds["rest"] - edge_extra, bounds["reserve"])


def _court_actor_card_weight(actor):
    """Estimate visual weight of one rendered actor card in the state PDF.

    Units are arbitrary but tuned to the budgets in _pack_actor_pages so
    the running sum approximates the fraction of the actor-card page
    consumed. Counts every part of the card the renderer emits:

      - actor header (name + role/county/families meta row, hairline border)
      - each comment (bullet, italic body, optional county tag)
      - the complaint-packet block, when complaint_packet_url is set
      - a per-extra-wrapped-line penalty for long single comments

    Increasing PER_ACTOR_OVERHEAD or COMPLAINT_BLOCK_WEIGHT makes the
    paginator break sooner (more pages, less overflow risk).
    """
    PER_ACTOR_OVERHEAD = 180   # 2-line header + borders + top/bottom padding
    PER_COMMENT_OVERHEAD = 45  # bullet indent + leading + margin between items
    COMPLAINT_BLOCK_WEIGHT = 360  # fixed text + URL line + disclaimer line
    LONG_COMMENT_WRAP = 260    # chars that fit on one .actor-comments li line
    LONG_COMMENT_PENALTY = 40  # added weight per extra wrapped line

    weight = PER_ACTOR_OVERHEAD + (1250 if actor.get("artwork_uri") else 0)
    for c in actor.get('comments', []) or []:
        text_len = len(c.get('note', '') or '')
        weight += text_len + PER_COMMENT_OVERHEAD
        if text_len > LONG_COMMENT_WRAP:
            extra_lines = (text_len - 1) // LONG_COMMENT_WRAP
            weight += extra_lines * LONG_COMMENT_PENALTY
    if actor.get('complaint_packet_url'):
        weight += COMPLAINT_BLOCK_WEIGHT
    return weight


def _pack_actor_pages(actors, weights):
    """Bin-pack precomputed actor weights into pages.

    Conservative: a card that would put the running sum past `budget`
    starts a new page even if it would individually fit. Cards larger
    than the per-page budget are placed alone (the safer-print CSS keeps
    them from spilling onto the next page, and a single very-long card
    is preferable to two overlapping ones).
    """
    pages: list[list[dict]] = []
    current: list[dict] = []
    current_weight = 0
    for actor, weight in zip(actors, weights):
        budget = ACTOR_PAGE_BUDGET_FIRST if not pages else ACTOR_PAGE_BUDGET_REST
        if current and (current_weight + weight > budget):
            pages.append(current)
            current = [actor]
            current_weight = weight
        else:
            current.append(actor)
            current_weight += weight
    if current:
        pages.append(current)
    return pages


def _sponsor_context(sponsor):
    """Shape a raw sponsors-table row into the cover-band template vars.

    Resolves the logo to an absolute filesystem path (under public/) so the
    Playwright/WeasyPrint renderer can load it via file://. Returns None when
    there is no sponsor, so the template simply omits the band.
    """
    if not sponsor:
        return None
    logo_rel = (sponsor.get("logo_url") or "").lstrip("/")
    logo_file = WEBSITE_ROOT / "public" / logo_rel if logo_rel else None
    logo_path = str(logo_file) if logo_file and logo_file.exists() else None

    website_url = sponsor.get("website_url") or ""
    website_label = (
        website_url.replace("https://", "").replace("http://", "").rstrip("/") or None
    )
    return {
        "business_name": sponsor.get("business_name"),
        "tagline": sponsor.get("tagline"),
        "services": sponsor.get("services"),
        "location_label": sponsor.get("location_label"),
        "phone": sponsor.get("phone"),
        "website_url": website_url or None,
        "website_label": website_label,
        "brand_color": sponsor.get("brand_color") or "#C9A227",
        "logo_path": logo_path,
    }


def _data_as_of_date(rows: list, fallback: datetime | None = None) -> str:
    """Return the newest source-submission date represented in the report."""
    newest: datetime | None = None
    for row in rows:
        if COLS["created_at"] >= len(row):
            continue
        raw = safe_str(row[COLS["created_at"]])
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
        if newest is None or parsed > newest:
            newest = parsed
    value = newest or fallback or datetime.now(timezone.utc)
    return value.strftime("%B %d, %Y").replace(" 0", " ")


def build_template_context(state_abbr, rows, court_actors=None, sponsor=None, registry_total=None, rebuilt_at=None, actor_pages_override=None):
    """Build the full dict of template variables for a state."""
    court_actors = court_actors or []
    d = state_stats(rows)
    n = d['total']
    kids = children_impact(rows)
    f = d['financial']
    ml = d['months_lost']
    is_us_state = is_us_state_location(state_abbr)
    state_name = report_location_name(state_abbr)
    now = rebuilt_at or datetime.now(ZoneInfo("America/Chicago"))

    counties_represented = d.get('counties_unique', len(d['counties']))
    subdivisions_total = STATE_COUNTIES.get(state_abbr.upper()) if is_us_state else None
    subdivision_label = "Counties represented" if is_us_state else "Regions represented"
    subdivision_heading = "Top Counties" if is_us_state else "Top Regions"
    if subdivisions_total and counties_represented > subdivisions_total:
        # County is a free-text survey field. Variants and court labels can
        # legitimately exceed the official county count, so never print an
        # impossible claim such as "82 of 58 counties represented."
        subdivision_label = "County labels reported"
        subdivision_stat = f"{counties_represented} submitted"
    else:
        subdivision_stat = (
            f"{counties_represented} of {subdivisions_total}"
            if subdivisions_total
            else str(counties_represented)
        )
    report_series = "State Series" if is_us_state else "Country Series"

    # Expense table rows
    asset_vals = _get_asset_loss_vals(rows)
    has_asset_outlier = _check_outlier(asset_vals)

    expense_categories = [
        ("Attorney Fees", 'atty_fees', None),
        ("Lost Wages", 'lost_wages', None),
        ("Other Court Fees", 'other_fees', None),
        ("Therapy / Evaluations", 'therapy_fees', None),
        ("Reunification Services", 'reunif_fees', None),
        ("GAL Fees", 'gal_fees', None),
        ("Asset Loss", 'asset_loss', "1" if has_asset_outlier else None),
    ]

    expense_rows = []
    for label, key, footnote in expense_categories:
        fi = f[key]
        if key == 'asset_loss' and has_asset_outlier:
            row = {
                'label': label,
                'n': fi['n'],
                'median': fmt_dollar(fi['median']),
                'mean': "—",
                'total': "—",
                'footnote': footnote,
            }
        else:
            row = {
                'label': label,
                'n': fi['n'],
                'median': fmt_dollar(fi['median']),
                'mean': fmt_dollar(fi['mean']),
                'total': fmt_dollar(fi['sum']),
                'footnote': footnote,
            }
        expense_rows.append(row)

    # Median Family Burden = median of per-family expense totals across the
    # subset of families that reported in BURDEN_MIN_NONZERO_CATS or more
    # categories. This is a true median of real family totals, not a synthetic
    # sum — see median_family_burden() in state_stats() for the full rationale.
    family_burden = d.get('family_burden') or {}
    family_impact_value = family_burden.get('median')
    family_burden_n = family_burden.get('n') or 0
    family_burden_min_cats = family_burden.get('min_nonzero_cats') or 3

    asset_footnote_text = ""
    if has_asset_outlier:
        asset_footnote_text = (
            f"One respondent reported an extreme outlier that skews the mean beyond usefulness. "
            f"We report the median ({fmt_dollar(f['asset_loss']['median'])}) and suppress the mean and total, "
            f"pending data-quality review. Lost Wages also contains wide variance; median is the honest headline."
        )

    # Months lost bars — scale relative to total
    months_total = ml['sum'] if ml['sum'] else 0
    months_median = ml['median'] if ml['median'] else 0
    months_mean = ml['mean'] if ml['mean'] else 0
    max_months = max(months_total, 1)

    def yrs_label(months):
        if months is None or months == 0:
            return "0"
        y = round(months / 12, 1)
        if y == int(y):
            return f"{int(y)} {'yr' if int(y) == 1 else 'yrs'}"
        return f"{y} yrs"

    # Allegation quote — pick first quote that mentions due process/evidence/gag/unconstitutional.
    # Reserve this BEFORE building voice_pages so the same quote doesn't get shown twice.
    allegation_quote = None
    allegation_keywords = ['due process', 'evidence', 'gag order', 'unconstitutional', 'ex parte', 'denied']
    all_quotes = top_quotes(rows)
    for q in all_quotes:
        ql = (q.get('full_quote') or q['quote']).lower()
        if any(kw in ql for kw in allegation_keywords):
            allegation_quote = {
                'quote': q['quote'],
                'attribution': f"{state_name} parent · {q['attribution'].lower() if q['attribution'] != 'Anonymous Parent' else 'anonymous'}",
            }
            break
    total_publishable = len(all_quotes)
    # Drop the allegation quote from the main pool so it doesn't reappear as
    # a pullquote or card on the voices pages.
    reserved_text = allegation_quote['quote'] if allegation_quote else None
    voice_pool = [q for q in all_quotes if q['quote'] != reserved_text]

    # Quotes — dynamically pack as many voice cards as fit on each page.
    # Empirical budgets in pixels for the 2-column grid area after the
    # pullquote and section headings have been laid out. Tuned conservatively
    # because pullquotes with 3-4 lines of text eat more vertical space than
    # the naive estimate (and we'd rather waste a few px than bleed a card
    # into the page-foot stamp).
    #   - FIRST voices page: pullquote + allegation-quote block + 2 subsection headings
    #   - SUBSEQUENT voices pages: pullquote + cards
    FIRST_PAGE_GRID_PX = 420
    PAGE_GRID_PX       = 620
    CHARS_PER_LINE     = 56   # slightly conservative
    LINE_H             = 18   # 12px × 1.45 line-height, rounded up
    CARD_VPAD          = 24   # padding + attribution margin
    CITE_LINE          = 20   # attribution line + margin
    CARD_SAFETY        = 10   # extra slack per card for borders/rendering
    GRID_GAP           = 8

    def _card_height(q):
        chars = len(q['quote'])
        lines = max(1, -(-chars // CHARS_PER_LINE))  # ceil division
        return lines * LINE_H + CITE_LINE + CARD_VPAD + CARD_SAFETY

    voice_pages = []
    quotes_shown = 1 if allegation_quote else 0  # allegation quote on first voices page
    remaining = list(voice_pool)
    while remaining and len(voice_pages) < 5:
        budget = FIRST_PAGE_GRID_PX if not voice_pages else PAGE_GRID_PX
        page = {'pullquote': remaining.pop(0) if remaining else None, 'cards': []}
        if page['pullquote']:
            quotes_shown += 1
        used = 0
        while len(remaining) >= 1:
            left = remaining[0]
            right = remaining[1] if len(remaining) > 1 else None
            row_h = max(_card_height(left), _card_height(right) if right else 0) + GRID_GAP
            if used + row_h > budget:
                break
            page['cards'].append(remaining.pop(0))
            quotes_shown += 1
            if right:
                page['cards'].append(remaining.pop(0))
                quotes_shown += 1
            used += row_h
        # Safety: always publish at least one card per page so we don't get
        # stuck in an infinite loop on an unusually tall quote.
        if not page['cards'] and remaining:
            page['cards'].append(remaining.pop(0))
            quotes_shown += 1
        voice_pages.append(page)

    num_voice_pages = len(voice_pages)
    full_comment_pages = full_quote_pages(all_quotes)
    num_full_comment_pages = len(full_comment_pages)

    # Statistics lead every report; actor pages follow the three data pages.
    actor_pages = _paginate_court_actors(court_actors) if actor_pages_override is None else actor_pages_override
    has_actors = bool(actor_pages)
    actor_page_count = len(actor_pages)
    glance_page_number = 2
    financial_page_number = 3
    who_page_number = 4
    actor_start_page = 5 if has_actors else None
    voices_start_page = 5 + actor_page_count
    full_comments_start_page = voices_start_page + num_voice_pages
    methodology_page_number = full_comments_start_page + num_full_comment_pages
    total_pages = methodology_page_number
    glance_section_num = "01"
    financial_section_num = "02"
    who_section_num = "03"
    actor_section_num = "04" if has_actors else None
    voices_section_num = "05" if has_actors else "04"
    full_comments_section_num = "06" if has_actors else "05"
    methodology_section_num = "07" if has_actors else "06"

    # State number (alphabetical order of state abbreviation)
    sorted_states = sorted(STATE_NAMES.keys())
    state_number = sorted_states.index(state_abbr.upper()) + 1 if is_us_state else None

    return {
        'state_name': state_name,
        'state_abbr': state_abbr,
        'is_us_state': is_us_state,
        'cover_image': cover_image_for(state_abbr),
        'report_series': report_series,
        'state_number': state_number,
        'total': n,
        'registry_total': registry_total,
        'report_date': now.strftime('%B %d, %Y').replace(' 0', ' '),
        'data_as_of_date': _data_as_of_date(rows, fallback=now),
        'report_month_year': now.strftime('%B %Y'),
        'total_pages': f"{total_pages:02d}",
        # Page numbers (statistics first, followed by court actors)
        'actor_start_page': actor_start_page,
        'actor_page_count': actor_page_count,
        'glance_page_number': glance_page_number,
        'financial_page_number': financial_page_number,
        'who_page_number': who_page_number,
        'voices_start_page': voices_start_page,
        'full_comments_start_page': full_comments_start_page,
        'methodology_page_number': methodology_page_number,
        # Section labels
        'actor_section_num': actor_section_num,
        'glance_section_num': glance_section_num,
        'financial_section_num': financial_section_num,
        'who_section_num': who_section_num,
        'voices_section_num': voices_section_num,
        'full_comments_section_num': full_comments_section_num,
        'methodology_section_num': methodology_section_num,

        # Children
        'children_total': kids['total_children'],
        'children_reporting': kids['submissions_with_children'],
        'avg_children': kids['avg_children'] if kids['avg_children'] is not None else 'N/A',

        # Counties
        'counties_represented': counties_represented,
        'counties_in_state': subdivisions_total,
        'subdivision_label': subdivision_label,
        'subdivision_heading': subdivision_heading,
        'subdivision_stat': subdivision_stat,

        # Headline stats
        'atty_fees_median': fmt_dollar(f['atty_fees']['median']),
        'pro_se_pct': d['pro_se_pct'],
        'pro_se_count': d['pro_se_count'],
        'pro_se_n': d['pro_se_n'],
        'ran_out_pct': d['ran_out_pct'],
        'ran_out_count': d['ran_out_count'],
        'legal_rep_n': d['legal_rep_n'],

        # Months lost
        'months_lost_median': months_median,
        'months_lost_mean': months_mean,
        'months_lost_total': f"{months_total:,}",
        'months_lost_median_bar': round(months_median / max_months * 100) if max_months else 0,
        'months_lost_mean_bar': round(months_mean / max_months * 100) if max_months else 0,
        'months_lost_median_yrs': yrs_label(months_median),
        'months_lost_mean_yrs': yrs_label(months_mean),
        'months_lost_total_yrs': yrs_label(months_total),

        # Financial table
        'expense_rows': expense_rows,
        'median_family_impact': fmt_dollar(family_impact_value),
        'family_burden_n': family_burden_n,
        'family_burden_min_cats': family_burden_min_cats,
        'has_asset_footnote': has_asset_outlier,
        'asset_footnote_text': asset_footnote_text,

        # Bar chart sections
        'case_status': _bar_items(d['case_status'][:5], d['case_status_n']),
        'system': _bar_items(d['system'][:5], d['system_n']),
        'duration': _bar_items(d['duration'][:5], d['duration_n']),
        'custody': _bar_items(d['custody'][:5], d['custody_n']),
        'counties': _bar_items(d['counties'][:6], d['counties_n']),
        'allegations': _bar_items(d['allegations'][:5], d['allegations_n']),
        'case_status_n': d['case_status_n'],
        'system_n': d['system_n'],
        'duration_n': d['duration_n'],
        'custody_n': d['custody_n'],
        'counties_n': d['counties_n'],
        'allegations_n': d['allegations_n'],

        # Court actors — public threshold is 3 families (PUBLIC_ACTOR_THRESHOLD in lib_supabase_rows.py)
        # Pre-paginated into pages so long comments don't overflow.
        'actor_pages': actor_pages,
        'court_actor_count': len(court_actors),
        'court_actor_threshold': 3,

        # Quotes
        'allegation_quote': allegation_quote,
        'voice_pages': voice_pages,
        'total_publishable_quotes': total_publishable,
        'quotes_shown': quotes_shown,
        'full_comment_pages': full_comment_pages,
        'full_comments_total': total_publishable,

        # State Exclusive sponsor lockup on the cover (None hides the band)
        'sponsor': _sponsor_context(sponsor),
    }


def generate_pdf(state_abbr, rows, output_path=None, browser=None, court_actors=None, sponsor=None, registry_total=None, rebuilt_at=None, layout_metadata=None):
    """Render the Jinja2 template and convert to PDF via Playwright."""
    ctx = build_template_context(state_abbr, rows, court_actors=court_actors, sponsor=sponsor, registry_total=registry_total, rebuilt_at=rebuilt_at)

    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)
    template = env.get_template('state_report.html.j2')
    html_str = template.render(**ctx)

    if output_path is None:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output_path = OUTPUT_DIR / f"{state_abbr}.pdf"

    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix='.html', dir=str(TEMPLATE_DIR), delete=False)
    tmp.write(html_str.encode('utf-8'))
    tmp.close()

    own_browser = browser is None
    pw = None
    used_renderer = "Playwright"
    try:
        try:
            if os.environ.get("SWM_PDF_RENDERER", "").lower() == "weasyprint":
                raise RuntimeError("SWM_PDF_RENDERER=weasyprint")
            else:
                if own_browser:
                    pw = sync_playwright().start()
                    browser = pw.chromium.launch()
                # Print CSS uses width:100%; measure at Letter's actual CSS
                # width, not Playwright's wider default browser viewport.
                page = browser.new_page(viewport={"width": 816, "height": 1056})
                page.goto(f"file://{tmp.name}", wait_until="networkidle")
                page.emulate_media(media="print")
                page.evaluate("document.fonts.ready")
                if court_actors:
                    measured_pages = _measure_actor_pagination(page, env, court_actors)
                    ctx = build_template_context(state_abbr, rows, court_actors=court_actors, sponsor=sponsor,
                                                 registry_total=registry_total, rebuilt_at=rebuilt_at,
                                                 actor_pages_override=measured_pages)
                    Path(tmp.name).write_text(template.render(**ctx), encoding="utf-8")
                    page.reload(wait_until="networkidle")
                    page.evaluate("document.fonts.ready")
                problems = page.evaluate("""() => {
                  const problems = [];
                  document.querySelectorAll('img').forEach(image => {
                    if (!image.complete || image.naturalWidth === 0) problems.push('Missing image');
                  });
                  document.querySelectorAll('.page').forEach((section, index) => {
                    const footer = section.querySelector('.page-foot');
                    const limit = footer ? footer.getBoundingClientRect().top - 6 : section.getBoundingClientRect().bottom - 8;
                    section.querySelectorAll('.actor-card, .footnote, .cover-bottom').forEach(block => {
                      if (block.getBoundingClientRect().bottom > limit) problems.push(`Page ${index + 1}: content crosses bottom boundary`);
                    });
                    // Charts and quote text must fit too, even when their
                    // fixed-height page would otherwise hide the overflow.
                    const bounds = section.getBoundingClientRect();
                    const textLimit = footer ? footer.getBoundingClientRect().top - 2 : bounds.bottom;
                    const walker = document.createTreeWalker(section, NodeFilter.SHOW_TEXT);
                    let textOutside = false;
                    while (walker.nextNode()) {
                      const node = walker.currentNode;
                      if (!node.textContent.trim() || node.parentElement.closest('.page-foot, script, style')) continue;
                      const range = document.createRange();
                      range.selectNodeContents(node);
                      for (const box of range.getClientRects()) {
                        if (!box.width || !box.height) continue;
                        if (box.left < bounds.left - 1 || box.right > bounds.right + 1 ||
                            box.top < bounds.top - 1 || box.bottom > textLimit) textOutside = true;
                      }
                    }
                    if (textOutside) problems.push(`Page ${index + 1}: text crosses page or footer boundary`);
                  });
                  return problems;
                }""")
                if problems:
                    raise ValueError("PDF layout validation failed: " + "; ".join(problems))
                page.pdf(
                    path=str(output_path),
                    format="Letter",
                    print_background=True,
                    margin={"top": "0in", "bottom": "0in", "left": "0in", "right": "0in"},
                )
                page.close()
        except Exception as playwright_err:
            if isinstance(playwright_err, ValueError):
                raise
            # Local Codex/macOS sandboxes can block Chromium's Mach port
            # registration. GitHub Actions should use Playwright; this fallback
            # keeps local external-drive runs usable when WeasyPrint is present.
            if browser is not None and not own_browser:
                raise
            print(f"  Playwright failed, trying WeasyPrint fallback: {playwright_err}")
            try:
                from weasyprint import HTML
            except Exception as import_err:
                raise playwright_err from import_err
            HTML(filename=tmp.name, base_url=str(TEMPLATE_DIR)).write_pdf(str(output_path))
            used_renderer = "WeasyPrint"
    finally:
        Path(tmp.name).unlink(missing_ok=True)
        if own_browser and browser is not None:
            browser.close()
        if own_browser and pw is not None:
            pw.stop()

    print(f"  PDF written: {output_path} ({output_path.stat().st_size / 1024:.0f} KB, {used_renderer})")
    if layout_metadata is not None:
        layout_metadata.update(actor_page_count=ctx["actor_page_count"], page_count=int(ctx["total_pages"]))
    return output_path


def main():
    args = [a for a in sys.argv[1:]]
    use_supabase = True
    only_30plus = False
    force = False
    cleaned: list[str] = []
    for a in args:
        if a == "--source=supabase":
            use_supabase = True
        elif a == "--source=xlsx":
            use_supabase = False
        elif a == "--all-30plus":
            only_30plus = True
        elif a == "--force":
            force = True
        elif a == "--changed-only":
            pass
        else:
            cleaned.append(a)
    args = cleaned

    if not args and not only_30plus:
        print("Usage: python generate_state_pdf.py [--source=supabase|xlsx] "
              "[--all-30plus] <STATE> [STATE ...]")
        sys.exit(1)

    # Bootstrap Supabase env from .env.local for local runs (CI passes real
    # env vars, and setdefault never overrides those).
    env_path = WEBSITE_ROOT / ".env.local"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

    load_state_exclusive_sponsor = None
    if use_supabase:
        from lib_supabase_rows import (
            load_public_court_actors_from_supabase,
            load_rows_from_supabase,
            load_state_exclusive_sponsor,
        )
        print("Loading rows from Supabase (survey_submissions + legacy_submissions)")
        rows = load_rows_from_supabase()
        public_actors_by_state = {
            normalize_report_location(k): v
            for k, v in load_public_court_actors_from_supabase().items()
        }
    else:
        print(f"Loading master workbook: {MASTER_PATH}")
        rows = load_survey(MASTER_PATH)
        public_actors_by_state = {}

    by_state = build_states(rows)
    print(f"  {len(rows):,} total rows, {len(by_state)} states")

    # Resolve target state list
    if only_30plus:
        states = sorted(s for s, rs in by_state.items() if len(rs) >= 30)
        print(f"  --all-30plus: {len(states)} locations qualify")
    else:
        states = [normalize_report_location(s) for s in args]

    cache = read_pdf_cache()
    version_hash = pdf_template_version()
    source_name = "supabase" if use_supabase else "xlsx"
    generated = 0
    skipped = 0
    slide_manifest = load_slide_manifest() if use_supabase else []
    for state in states:
        if state not in by_state:
            print(f"  {state}: not found in data, skipping")
            continue
        sr = by_state[state]
        if len(sr) < 30:
            print(f"  {state}: {len(sr)} submissions, below 30-family threshold; skipping")
            continue
        court_actors = attach_actor_slides(public_actors_by_state.get(state, []), state, slide_manifest, state_total=len(sr))
        sponsor = load_state_exclusive_sponsor(state) if load_state_exclusive_sponsor else None
        input_hash = state_input_hash(state, sr, court_actors, version_hash, source_name, sponsor)
        cached = cache.get(state) if isinstance(cache.get(state), dict) else None
        if (not force and cached and cached.get("input_hash") == input_hash
                and cached.get("pdf_sha256")
                and cached["pdf_sha256"] == sha256_file(PUBLIC_STATE_REPORTS_DIR / f"{state}.pdf")):
            print(f"  {state}: skipped (unchanged)")
            skipped += 1
            continue
        if sponsor:
            print(f"    Sponsor: {sponsor.get('business_name')} (State Exclusive)")
        print(f"\n  Generating {report_location_name(state)} ({state}) — {len(sr)} submissions")
        rebuilt_at = datetime.now(ZoneInfo("America/Chicago"))
        layout = {}
        output = generate_pdf(state, sr, court_actors=court_actors, sponsor=sponsor, registry_total=len(rows), rebuilt_at=rebuilt_at, layout_metadata=layout)
        cache[state] = {
            "input_hash": input_hash,
            "pdf_sha256": sha256_file(output),
            "registry_total": len(rows),
            **layout,
            "rebuilt_at": rebuilt_at.isoformat(),
            "last_regen": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "template_version": version_hash,
        }
        write_pdf_cache(cache)
        generated += 1

    print(f"\nDone. Generated {generated} PDF(s), skipped {skipped} unchanged.")


if __name__ == "__main__":
    main()
