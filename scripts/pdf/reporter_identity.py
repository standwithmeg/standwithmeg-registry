"""Count repeat submissions without changing access, consent or source rows.

Keep the comparison rules aligned with lib/reporter-identity.ts.
"""
import re
import unicodedata

_PLACEHOLDER = re.compile(
    r"anonymous|anon|unknown|none|na|private|test|confidential|redacted|withheld|"
    r"notprovided|undisclosed|noanswer|prefernottoanswer|notsaying|declined|unnamed|x+"
)


def _clean(value):
    folded = unicodedata.normalize("NFKD", str(value or "")).lower()
    return "".join(char for char in folded if char.isalnum())


def _keys(record, statewide):
    account = str(record.get("user_id") or "").strip()
    if account:
        yield ("account", account)
    email = str(record.get("email") or "").strip().lower()
    gmail = re.fullmatch(r"([^@]+)@(?:gmail|googlemail)\.com", email)
    if gmail:
        email = gmail.group(1).split("+")[0].replace(".", "") + "@gmail.com"
    if email:
        yield ("email", email)
    first, last = _clean(record.get("first_name")), _clean(record.get("last_name"))
    if any(len(v) < 2 or _PLACEHOLDER.fullmatch(v) for v in (first, last)):
        return
    if last == "doe" and first in ("john", "jane"):
        return
    if statewide:
        county = _clean(record.get("case_county")).removesuffix("county")
        if county and not _PLACEHOLDER.fullmatch(county):
            yield ("name", first, last, county)
    else:
        yield ("name", first, last)


def reporter_groups(records, statewide=False):
    """Connect matches transitively inside a single actor or reporting state."""
    parents, seen = {}, {}

    def root(key):
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for sid, record in records.items():
        for key in _keys(record, statewide):
            parents.setdefault(sid, sid)
            other = seen.setdefault(key, sid)
            parents[root(sid)] = root(other)
    return {sid: root(sid) for sid in parents}


def unique_reporting_rows(records, identities):
    def key(row):
        return row["source_table"], str(row["source_id"])

    states, groups, latest = {}, {}, {}
    for row in records:
        sid = key(row)
        state = str(row.get("state") or "").strip().upper()
        if sid in identities:
            states.setdefault(state, {})[sid] = identities[sid]
    for rows in states.values():
        groups.update(reporter_groups(rows, statewide=True))
    for row in records:
        group = groups.get(key(row), key(row))
        if group not in latest or (row.get("created_at") or "") > (latest[group].get("created_at") or ""):
            latest[group] = row
    return [row for row in records if latest[groups.get(key(row), key(row))] is row]
