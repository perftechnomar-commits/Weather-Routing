"""Historical Weather Routing extraction. No network calls or credentials."""
from __future__ import annotations
import csv
import io
import re
import unicodedata
from datetime import date, datetime
from zipfile import BadZipFile
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
import pandas as pd

DATE_COLUMNS = ['Approval timestamp (UTC)', 'Unapproval timestamp (UTC)', 'ETD (UTC)', 'ETA (UTC)']
NUMERIC_COLUMNS = ['Departure latitude', 'Departure longitude', 'Destination latitude', 'Destination longitude',
    'Distance (NM)', 'Duration (s)', 'Average speed (kn)', 'Estimated fuel consumption (MT)', 'CO2 (MT)',
    'Total cost (USD)', 'CII (gCO2/NM.MT)', 'Max wave height (m)']
REQUIRED_COLUMNS = ['Vessel name', 'IMO', 'Route GUID', 'Voyage number', 'Route name', 'Passage plan GUID',
    *DATE_COLUMNS, 'Departure', 'Destination', *NUMERIC_COLUMNS, 'Route deleted', 'Plan deleted']


def parse_extraction(payload: bytes, filename: str = '') -> tuple[pd.DataFrame, dict]:
    text = payload.decode('utf-8-sig')
    reader = csv.reader(io.StringIO(text, newline=''))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        raise ValueError('The extraction is empty.')
    if len(set(header)) != len(header):
        raise ValueError('The CSV has duplicate column names.')
    missing = sorted(set(REQUIRED_COLUMNS) - set(header))
    if missing:
        raise ValueError('Missing extraction columns: ' + ', '.join(missing))
    records, wrapped, malformed = [], 0, []
    for record_no, row in enumerate(reader, start=2):
        if not row or all(not value.strip() for value in row):
            continue
        if len(row) == 1:
            row = next(csv.reader([row[0]]))
            wrapped += 1
        if len(row) != len(header):
            malformed.append(record_no)
        else:
            records.append(row)
    if malformed:
        raise ValueError(f'{len(malformed)} CSV records have an unexpected column count (first records: {malformed[:5]}). No records were silently dropped.')
    if not records:
        raise ValueError('No approval records were found.')
    df = pd.DataFrame(records, columns=header)
    for col in df:
        df[col] = df[col].str.strip().replace({'NULL': pd.NA, 'null': pd.NA, '': pd.NA})
    raw_dates = {col: df[col].copy() for col in DATE_COLUMNS}
    invalid_numeric = pd.Series(False, index=df.index)
    for col in NUMERIC_COLUMNS:
        raw = df[col]
        df[col] = pd.to_numeric(raw, errors='coerce')
        invalid_numeric |= raw.notna() & df[col].isna()
    for col in DATE_COLUMNS:
        df[col] = pd.to_datetime(df[col], errors='coerce', utc=True, format='mixed')
    invalid_date = pd.Series(False, index=df.index)
    for col in DATE_COLUMNS:
        invalid_date |= raw_dates[col].notna() & df[col].isna()
    for col in ['Route deleted', 'Plan deleted']:
        df[col] = pd.to_numeric(df[col], errors='coerce').astype('Int64')
    # GUID and approval timestamp together identify an approval event, not a unique plan.
    df['_event_duplicate'] = df.duplicated(['IMO', 'Passage plan GUID', 'Approval timestamp (UTC)'], keep=False)
    df['_route_key'] = df['IMO'].fillna('Unknown IMO') + ':' + df['Route GUID'].fillna('Unknown route')
    df['_plan_key'] = df['IMO'].fillna('Unknown IMO') + ':' + df['Passage plan GUID'].fillna('Unknown plan')
    df['_invalid_date'] = invalid_date
    df['_invalid_numeric'] = invalid_numeric
    df['_missing_identity'] = df[['IMO', 'Route GUID', 'Passage plan GUID', 'Vessel name']].isna().any(axis=1)
    df['_negative_duration'] = df['Duration (s)'].lt(0)
    df['_approval_after_eta'] = df['Approval timestamp (UTC)'].gt(df['ETA (UTC)'])
    df['_eta_before_etd'] = df['ETA (UTC)'].lt(df['ETD (UTC)'])
    elapsed = (df['ETA (UTC)'] - df['ETD (UTC)']).dt.total_seconds()
    df['_duration_mismatch'] = elapsed.sub(df['Duration (s)']).abs().gt(60)
    df['_high_cost'] = df['Total cost (USD)'].gt(10_000_000)
    df['_unapproval_before'] = df['Unapproval timestamp (UTC)'].lt(df['Approval timestamp (UTC)'])
    df['_missing_summary'] = df[['Distance (NM)', 'ETA (UTC)', 'Estimated fuel consumption (MT)', 'Average speed (kn)']].isna().any(axis=1)
    df['_missing_approval'] = df['Approval timestamp (UTC)'].isna()
    df['_deleted'] = df['Route deleted'].eq(1).fillna(False) | df['Plan deleted'].eq(1).fillna(False)
    df['Duration (days)'] = df['Duration (s)'] / 86400
    df['Approval relative to ETD'] = 'At / after planned departure'
    df.loc[df['Approval timestamp (UTC)'].lt(df['ETD (UTC)']), 'Approval relative to ETD'] = 'Before planned departure'
    df.loc[df['Approval timestamp (UTC)'].isna() | df['ETD (UTC)'].isna(), 'Approval relative to ETD'] = 'Unknown'
    df['Unapproval record'] = df['Unapproval timestamp (UTC)'].notna().map({True:'Unapproval recorded', False:'No unapproval recorded'})
    df = df.sort_values('Approval timestamp (UTC)', kind='stable', na_position='last').reset_index(drop=True)
    df['Approval sequence'] = df.groupby('_route_key', sort=False).cumcount() + 1
    df['Approval category'] = df['Approval sequence'].eq(1).map({True:'First recorded for route',False:'Subsequent approval'})
    first = df.groupby('_plan_key', sort=False)['Approval timestamp (UTC)'].transform('min')
    df['Reapproval event'] = df['Approval timestamp (UTC)'].gt(first)
    match = re.search(r'(20\d{6})', filename)
    try:
        extracted = date.fromisoformat(f'{match[1][:4]}-{match[1][4:6]}-{match[1][6:8]}') if match else df['Approval timestamp (UTC)'].max().date()
    except (ValueError, AttributeError):
        extracted = date.today()
    return df, dict(rows=len(df), wrapped_records=wrapped, filename=filename, extraction_date=extracted,
                    first_approval=df['Approval timestamp (UTC)'].min(), last_approval=df['Approval timestamp (UTC)'].max())


QUALITY_RULES = {
    '_negative_duration': 'Negative duration',
    '_duration_mismatch': 'Duration differs from ETA − ETD by >60 seconds',
    '_approval_after_eta': 'Approval timestamp after planned ETA',
    '_high_cost': 'Cost above USD 10 million (review threshold)',
    '_eta_before_etd': 'ETA earlier than ETD',
    '_unapproval_before': 'Unapproval earlier than approval',
    '_missing_summary': 'Missing key summary value',
    '_missing_identity': 'Missing vessel / route / plan identifier',
    '_missing_approval': 'Missing approval timestamp',
    '_invalid_date': 'Unparseable date value',
    '_invalid_numeric': 'Unparseable numeric value',
    '_event_duplicate': 'Repeated approval-event key',
}


def quality_summary(df: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame([{'Check': label, 'Records': int(df[key].fillna(False).sum())} for key,label in QUALITY_RULES.items()])


def route_catalog(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    latest = df.sort_values('Approval timestamp (UTC)', kind='stable').drop_duplicates('_route_key', keep='last').copy()
    grouped = df.groupby('_route_key', sort=False)
    latest['Approval events'] = latest['_route_key'].map(grouped.size())
    latest['Unique plans'] = latest['_route_key'].map(grouped['_plan_key'].nunique())
    latest['First approval in selection'] = latest['_route_key'].map(grouped['Approval timestamp (UTC)'].min())
    return latest.sort_values('Approval timestamp (UTC)', ascending=False)


def safe_csv(df: pd.DataFrame) -> bytes:
    export = df.copy()
    for col in export:
        if isinstance(export[col].dtype, pd.DatetimeTZDtype):
            export[col] = export[col].dt.strftime('%Y-%m-%d %H:%M:%S UTC')
        elif not pd.api.types.is_numeric_dtype(export[col]) and not pd.api.types.is_bool_dtype(export[col]):
            export[col] = export[col].map(lambda v: "'" + v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v)
    return export.to_csv(index=False).encode('utf-8-sig')


def parse_fleet_master(payload: bytes) -> pd.DataFrame:
    master = pd.read_csv(io.BytesIO(payload),sep=None,engine='python',dtype=str,encoding='utf-8-sig').fillna('')
    master.columns = master.columns.str.strip()
    master = master.rename(columns={'IMONo':'IMO'})
    if not {'IMO','Fleet'}.issubset(master):
        raise ValueError('Fleet mapping needs IMO (or IMONo) and Fleet columns.')
    if 'ShipName' not in master: master['ShipName']=''
    for col in ['IMO','Fleet','ShipName']: master[col]=master[col].str.strip()
    master['IMO']=master['IMO'].str.replace(r'\.0$','',regex=True)
    master['Fleet']=master['Fleet'].str.replace(r'\.0$','',regex=True).replace('', 'Unassigned')
    if master.loc[master['IMO'].ne(''),'IMO'].duplicated().any():
        raise ValueError('Fleet master has repeated IMOs. Keep one authoritative entry per IMO.')
    master['_name_key']=master['ShipName'].str.casefold().str.replace(r'[^a-z0-9]+','',regex=True)
    if master.loc[master['IMO'].eq(''),'_name_key'].duplicated().any():
        raise ValueError('Fleet master has ambiguous vessel names without IMOs.')
    master['_master_key']=master.apply(lambda r:'IMO:'+r['IMO'] if r['IMO'] else 'NAME:'+r['_name_key'],axis=1)
    return master


def attach_fleets(df: pd.DataFrame,master: pd.DataFrame) -> pd.DataFrame:
    out=df.copy()
    known=master.loc[master['IMO'].ne('')].set_index('IMO')
    out['Fleet']=out['IMO'].map(known['Fleet'])
    out['_master_key']=out['IMO'].map(known['_master_key'])
    out['_mapping_method']=out['Fleet'].notna().map({True:'IMO match',False:'Unmapped'})
    # Exact normalised name fallback only where the master has no IMO, never override a conflicting IMO.
    missing=master.loc[master['IMO'].eq('') & master['_name_key'].ne('')].set_index('_name_key')
    names=out['Vessel name'].str.casefold().str.replace(r'[^a-z0-9]+','',regex=True)
    fallback=out['Fleet'].isna() & names.isin(missing.index)
    out.loc[fallback,'Fleet']=names[fallback].map(missing['Fleet'])
    out.loc[fallback,'_master_key']=names[fallback].map(missing['_master_key'])
    out.loc[fallback,'_mapping_method']='Name match · master IMO missing'
    out['Fleet']=out['Fleet'].fillna('Unmapped')
    return out


def fleet_roster(master: pd.DataFrame, selection: pd.DataFrame, full: pd.DataFrame) -> pd.DataFrame:
    roster=master[['ShipName','IMO','Fleet','_master_key']].copy()
    counts=selection.groupby('_master_key').size()
    roster['Approval events']=roster['_master_key'].map(counts).fillna(0).astype(int)
    roster['Unique plans']=roster['_master_key'].map(selection.groupby('_master_key')['_plan_key'].nunique()).fillna(0).astype(int)
    roster['Latest selected approval']=roster['_master_key'].map(selection.groupby('_master_key')['Approval timestamp (UTC)'].max())
    present=set(full['_master_key'].dropna())
    roster['Extraction status']=roster['_master_key'].map(lambda k:'Records in selection' if counts.get(k,0)>0 else ('No records for selected filters' if k in present else 'No records in this extraction'))
    roster['Identity note']=roster['IMO'].eq('').map({True:'IMO missing in master · exact name match only',False:''})
    return roster.drop(columns='_master_key')


FIELD_ALIASES = dict(zip(
    ['Distance', 'Duration', 'Average speed', 'Estimated fuel consumption',
     'CO2', 'Total cost', 'CII', 'Max wave height'],
    NUMERIC_COLUMNS[4:],
))
OPTIONAL_FIELDS = {*NUMERIC_COLUMNS[:4], 'Route deleted', 'Route discarded',
                   'Currently approved', 'Fuel types'}
EXPORT_PATTERN = re.compile(r'(\d{8})_Technomar_Approved_Routes\.csv')


def parse_exports(exports):
    """Merge dated export snapshots before calculating approval sequences."""
    if not exports:
        raise ValueError('No dated Technomar approved-route CSVs found.')
    sources = []
    for filename, payload in sorted(exports):
        if not EXPORT_PATTERN.fullmatch(filename):
            raise ValueError(f'Unexpected export filename: {filename}')
        reader = csv.reader(io.StringIO(payload.decode('utf-8-sig'), newline=''))
        sources.append((filename, reader))
    return _parse_export_rows(sources)


def parse_approved_routes_workbook(payload: bytes):
    """Read the combined, values-only approval export."""
    filename = 'approved_routes.xlsx'
    try:
        book = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    except (OSError, ValueError, BadZipFile, InvalidFileException) as exc:
        raise ValueError(f'{filename}: unable to read workbook') from exc
    try:
        if 'Approved Routes' not in book.sheetnames:
            raise ValueError(f'{filename}: expected a sheet named Approved Routes')
        values = book['Approved Routes'].values
        headers = [str(value).strip() if value is not None else '' for value in next(values, ())]
        while headers and not headers[-1]:
            headers.pop()
        if not headers or not all(headers):
            raise ValueError(f'{filename}: expected one header row with no blank column names')

        def rows():
            yield headers
            for number, row in enumerate(values, 2):
                if any(value is not None for value in row[len(headers):]):
                    raise ValueError(f'{filename}: data without a column header in row {number}')
                yield [_workbook_value(field, value) for field, value in zip(headers, row)]

        return _parse_export_rows([(filename, rows())])
    finally:
        book.close()


def _workbook_value(field, value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    value = str(value).strip()
    if field in DATE_COLUMNS and re.match(r'^\d{1,2}/\d{1,2}/\d{4}(?:\s|$)', value):
        timestamp = pd.to_datetime(value, dayfirst=True, errors='coerce', utc=True)
        return timestamp.isoformat() if pd.notna(timestamp) else value
    if FIELD_ALIASES.get(field, field) in NUMERIC_COLUMNS and re.fullmatch(
        r'[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?', value
    ):
        return value.replace(',', '')
    return value


def _parse_export_rows(sources):
    merged = {}
    wrapped = 0
    fields = list(REQUIRED_COLUMNS)
    for filename, reader in sources:
        header = [FIELD_ALIASES.get(h.strip(), h.strip()) for h in next(reader, [])]
        missing = set(REQUIRED_COLUMNS) - OPTIONAL_FIELDS - set(header)
        if missing or len(set(header)) != len(header):
            raise ValueError(f'{filename}: invalid headers; missing {sorted(missing)}')
        fields.extend(h for h in header if h not in fields)
        for number, row in enumerate(reader, 2):
            if not row or not any(v.strip() for v in row):
                continue
            if len(row) == 1:
                row = next(csv.reader(row))
                wrapped += 1
            if len(row) != len(header):
                raise ValueError(f'{filename}: unexpected column count in record {number}')
            values = {h: v.strip() for h, v in zip(header, row)}
            for field in ('Passage plan GUID', 'Route GUID'):
                values[field] = values[field].lower()
                if values[field] in ('', 'null'):
                    raise ValueError(f'{filename}: missing {field} in record {number}')
            ts = pd.to_datetime(values[DATE_COLUMNS[0]], utc=True, errors='coerce')
            if pd.isna(ts):
                raise ValueError(f'{filename}: invalid approval timestamp in record {number}')
            values[DATE_COLUMNS[0]] = ts.isoformat()
            key = (values['Passage plan GUID'], ts)
            previous = merged.setdefault(key, {})
            for h, v in values.items():
                # A supplied blank unapproval timestamp clears an earlier value.
                if h == DATE_COLUMNS[1] or v.lower() not in ('', 'null') or h not in previous:
                    previous[h] = v
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(merged.values())
    df, audit = parse_extraction(buffer.getvalue().encode('utf-8'), sources[-1][0])
    audit['wrapped_records'] = wrapped
    return df, audit


PORT_CODE = re.compile(r'[A-Z]{2}[A-Z0-9]{3}')
# Equivalent port and terminal codes observed in the GTT and Marorka exports.
PORT_CODE_ALIASES = {
    'CNQIN': 'CNTAO', 'CNQDG': 'CNTAO',  # Qingdao
    'CNSGH': 'CNSHA', 'CNYSA': 'CNSHA',  # Shanghai / Yangshan
    'CNNBG': 'CNNGB', 'CNNBO': 'CNNGB', 'CNCHS': 'CNNGB',  # Ningbo
    'CYTN': 'CNYTN',  # Yantian
    'AUPBT': 'AUSYD',  # Sydney / Port Botany
}
PORT_COLUMNS = ['Departure Port Code', 'Arrival Port Code']
ELIGIBILITY = 'WR Eligible'
REVIEW = 'Needs review'


def clean_text(value):
    return '' if pd.isna(value) else str(value).strip()


def canonical_port_pair(pair):
    return tuple(PORT_CODE_ALIASES.get(code, code) for code in pair)


def parse_route_eligibility(payload: bytes) -> dict[tuple[str, str], int | None]:
    return parse_route_reference(payload)[0]


def parse_route_reference(payload: bytes, *, normalize_codes=True):
    """Read route eligibility and exact port-name lookup from the same workbook."""
    decisions = {}
    port_names = {}
    try:
        with pd.ExcelFile(io.BytesIO(payload), engine='openpyxl') as book:
            sheet = 'Route Eligibility' if 'Route Eligibility' in book.sheet_names else 'Query1'
            if sheet not in book.sheet_names:
                raise ValueError('Expected an Excel sheet named Route Eligibility or Query1.')
            rows = book.parse(sheet, dtype=object)
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f'Cannot read route eligibility workbook: {exc}') from exc
    rows.columns = rows.columns.str.strip()
    required = {*PORT_COLUMNS, ELIGIBILITY}
    if not required.issubset(rows):
        raise ValueError('Route eligibility workbook requires: ' + ', '.join(sorted(required)))
    for index, row in rows.iterrows():
        raw_pair = tuple(clean_text(row[c]).upper() for c in PORT_COLUMNS)
        canonical_pair = canonical_port_pair(raw_pair)
        pair = canonical_pair if normalize_codes else raw_pair
        for raw_code, code, col in zip(raw_pair, canonical_pair, ('Departure Port Name', 'Arrival Port Name')):
            name = clean_text(row.get(col))
            if PORT_CODE.fullmatch(code) and name:
                for label in [name, re.sub(r',\s*'+re.escape(raw_code)+r'\s*$', '', name, flags=re.I)]:
                    port_names.setdefault(port_name_key(label), set()).add(code)
        flag = clean_text(row[ELIGIBILITY])
        status = clean_text(row.get('WR Eligibility Status')).casefold()
        if not flag and not all(pair):
            continue  # Ignore trailing notes and empty rows without an eligibility decision.
        if not all(PORT_CODE.fullmatch(code) for code in pair):
            raise ValueError(f'Route eligibility row {index + 2}: invalid departure or arrival code.')
        if flag not in ('', '0', '1', '0.0', '1.0'):
            raise ValueError(f'Route eligibility row {index + 2}: expected 0, 1 or blank.')
        decision = int(float(flag)) if flag and status != REVIEW.casefold() else None
        if status in ('eligible', 'ineligible') and decision != int(status == 'eligible'):
            raise ValueError(f'Route eligibility row {index + 2}: binary flag and status disagree.')
        # Repeated report rows may share a route. Conflicting explicit decisions remain unresolved.
        if decision is not None:
            decisions.setdefault(pair, set()).add(decision)
        else:
            decisions.setdefault(pair, set())
    if not decisions:
        raise ValueError('The route eligibility workbook has no valid directional port pairs.')
    if 'JPYOK' in port_names.get('YOKOHAMA', set()):
        port_names.setdefault('YOKOHOHAMA', set()).add('JPYOK')
    return ({pair: next(iter(flags)) if len(flags) == 1 else None
             for pair, flags in decisions.items()}, port_names)


def eligibility_label(decision):
    return REVIEW if pd.isna(decision) else 'Eligible' if decision == 1 else 'Ineligible'


def port_name_key(value):
    ascii_name = unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode()
    return ' '.join(re.findall(r'[A-Z0-9]+', ascii_name.upper()))


def approval_port_evidence(row, port_names):
    """Read both endpoints, retaining disagreements for review."""
    name = clean_text(row['Route name']).upper()
    coded = re.fullmatch(r'([A-Z]{2}[A-Z0-9]{3})\s*(?:TO\s+|[-–→]\s*|\s+)?([A-Z]{2}[A-Z0-9]{3})', name)
    named = re.split(r'\s+TO\s+|\s+[-–]\s+|\s*→\s*', name)
    if coded:
        named = list(coded.groups())
    if len(named) != 2:
        named = ['', '']

    evidence = []
    for pos, (column, field) in enumerate(zip(PORT_COLUMNS, ('Departure', 'Destination'))):
        explicit = clean_text(row.get(column)).upper()
        endpoint = re.match(r'^([A-Z]{2}[A-Z0-9]{3})(?:\s+-\s+|$)', clean_text(row[field]).upper())
        codes = {PORT_CODE_ALIASES.get(code, code) for code in (explicit, endpoint[1] if endpoint else '')
                 if PORT_CODE.fullmatch(code)}
        label = named[pos].strip()
        from_name = ({PORT_CODE_ALIASES.get(label, label)} if label in PORT_CODE_ALIASES or PORT_CODE.fullmatch(label)
                     else port_names.get(port_name_key(label), set()))
        if len(from_name) == 1 or (codes and from_name and codes.isdisjoint(from_name)):
            codes.update(from_name)
        evidence.append(codes)
    return evidence


def classify_approvals(frame, decisions, port_names=None):
    """Resolve each directed port pair across the vessel's Route GUID history."""
    out = frame.copy()
    by_route = {}
    for key, row in zip(out['_route_key'], out.to_dict('records')):
        known = by_route.setdefault(key, (set(), set()))
        for combined, reported in zip(known, approval_port_evidence(row, port_names or {})):
            combined.update(reported)
    resolved = {key: tuple(next(iter(codes)) for codes in pair)
                for key, pair in by_route.items() if all(len(codes) == 1 for codes in pair)}
    pairs = [resolved.get(key, ('', '')) for key in out['_route_key']]
    for pos, col in enumerate(PORT_COLUMNS):
        out[col] = [pair[pos] or None for pair in pairs]
    out[ELIGIBILITY] = pd.array([decisions.get(pair) for pair in pairs], dtype='Int64')
    out['WR Eligibility Status'] = out[ELIGIBILITY].map(eligibility_label)
    return out


LEG_FIELDS = ['IMO', 'Voyage Leg ID', 'Departure (UTC)', *PORT_COLUMNS, 'Route GUID', 'WR Link Status']


def prepare_voyage_legs(payload, master, approvals, decisions):
    """Classify an independent, complete leg ledger and validate its approval links."""
    if payload is None:
        return None
    legs = pd.read_csv(io.BytesIO(payload), dtype=str, encoding='utf-8-sig').fillna('')
    legs.columns = legs.columns.str.strip()
    missing = set(LEG_FIELDS) - set(legs)
    if missing:
        raise ValueError('voyage_legs.csv is missing: ' + ', '.join(sorted(missing)))
    legs = legs[LEG_FIELDS + [c for c in ('Vessel name', 'Voyage number') if c in legs]].copy()
    legs = legs.apply(lambda column: column.str.strip())
    legs['IMO'] = legs['IMO'].str.replace(r'\.0$', '', regex=True)
    departures = pd.to_datetime(legs['Departure (UTC)'], errors='coerce', utc=True, format='mixed')
    if not legs['IMO'].str.fullmatch(r'\d{7}').all() or legs['Voyage Leg ID'].eq('').any() or departures.isna().any():
        raise ValueError('voyage_legs.csv requires a valid IMO, leg ID and UTC departure on every row.')
    if legs.duplicated(['IMO', 'Voyage Leg ID']).any():
        raise ValueError('voyage_legs.csv must have only one row per IMO and Voyage Leg ID.')
    legs['Departure (UTC)'] = departures
    legs['Route GUID'] = legs['Route GUID'].str.lower()
    for col in PORT_COLUMNS:
        legs[col] = legs[col].str.upper()
    if 'Vessel name' not in legs:
        legs['Vessel name'] = legs['IMO']
    legs['Vessel name'] = legs['Vessel name'].replace('', pd.NA).fillna(legs['IMO'])
    legs = attach_fleets(legs, master)
    canonical_names = master.set_index('_master_key')['ShipName'].replace('', pd.NA)
    legs['Vessel name'] = legs['_master_key'].map(canonical_names).fillna(legs['Vessel name'])
    legs[ELIGIBILITY] = pd.array([decisions.get(pair) for pair in
                                 legs[PORT_COLUMNS].itertuples(index=False, name=None)], dtype='Int64')
    legs['WR Eligibility Status'] = legs[ELIGIBILITY].map(eligibility_label)
    approved_routes = approvals.loc[approvals['Approval timestamp (UTC)'].notna()
                                    & approvals['IMO'].notna()].drop_duplicates('_route_key').set_index('_route_key')
    links = legs['IMO'] + ':' + legs['Route GUID']
    reused = legs['Route GUID'].ne('') & links.duplicated(keep=False)
    statuses = []
    for (_, row), link, repeated in zip(legs.iterrows(), links, reused):
        guid = row['Route GUID']
        disposition = row['WR Link Status'].casefold()
        status = 'Approval link needs review'
        if guid and not repeated and link in approved_routes.index and disposition in ('', 'linked'):
            approved = approved_routes.loc[link]
            # An independently verified GUID may exist even when the approval export lacks port codes.
            if all(pd.isna(approved[c]) or approved[c] == code
                   for c, code in zip(PORT_COLUMNS, canonical_port_pair(row[PORT_COLUMNS]))):
                status = 'Approved WR plan recorded'
        elif not guid and disposition == 'no approved wr plan':
            status = 'No approved WR plan'
        statuses.append(status)
    legs['WR Coverage Status'] = statuses
    return legs

REPORT_START = 'Start Date & Time GMT'
REPORT_END = 'End Date & Time GMT'
REPORT_FIELDS = ['ReportId', 'IMO', 'Vessel Name', 'Departure Port', 'Arrival Port',
                 'Voyage Number', REPORT_START, REPORT_END]
REPORT_TIMING_FIELDS = ['Departure (UTC)', 'Arrival (UTC)', 'Arrival ReportId', 'Timing status']
REVIEW_WINDOW = pd.Timedelta(hours=24)


def voyage_numbers_agree(first, second):
    # A turnaround report may list both the inbound and outbound voyage.
    first_tokens = re.split(r'\s*[-–]\s*', first)
    second_tokens = re.split(r'\s*[-–]\s*', second)
    return (first_tokens == second_tokens
            or (len(first_tokens) == 1 and first in second_tokens)
            or (len(second_tokens) == 1 and second in first_tokens))


def prepare_departure_reports(payload, master, approvals, decisions):
    """Match dated Marorka reports to candidate GTT routes for manual review."""
    if payload is None:
        return None
    try:
        source = pd.read_excel(io.BytesIO(payload), sheet_name='Routes',
                               dtype=str, keep_default_na=False, engine='openpyxl')
    except (ValueError, OSError) as exc:
        raise ValueError(f'Cannot read voyage_legs.xlsx: {exc}') from exc
    source.columns = source.columns.str.strip()
    if not set(REPORT_FIELDS).issubset(source):
        return None  # The old six-column workbook has no dated matching evidence.
    for local, original in (('ETD (LT)', 'ETD'), ('ETB (LT)', 'ETB')):
        if local in source:
            source[original] = source[local]
    optional_fields = [field for field in (*REPORT_TIMING_FIELDS, 'ETD', 'ETB', 'Estimated days', 'Departure Port Name', 'Arrival Port Name')
                       if field in source]
    rows = (source[REPORT_FIELDS + optional_fields].apply(lambda col: col.str.strip())
            .rename(columns={'Vessel Name': 'Vessel name', 'Departure Port': PORT_COLUMNS[0],
                             'Arrival Port': PORT_COLUMNS[1], 'Voyage Number': 'Voyage number'}))
    rows = rows.loc[rows.ne('').any(axis=1)].copy()
    for col in ['IMO', 'ReportId']:
        rows[col] = rows[col].str.replace(r'\.0$', '', regex=True)
    for col in PORT_COLUMNS:
        rows[col] = rows[col].str.upper()
    rows['Voyage number'] = rows['Voyage number'].str.upper()
    for col in (REPORT_START, REPORT_END, *(field for field in (*REPORT_TIMING_FIELDS[:2], 'ETD', 'ETB') if field in rows)):
        values = rows[col]
        iso = values.str.match(r'^\d{4}-\d{2}-\d{2}(?:[T ].*)?$')
        parsed_iso = pd.to_datetime(values.where(iso), errors='coerce', utc=True, format='mixed')
        parsed_other = pd.to_datetime(values.where(~iso), errors='coerce', utc=True,
                                      format='mixed', dayfirst=True)
        rows[col] = parsed_iso.fillna(parsed_other)

    if {'Departure (UTC)', 'Arrival (UTC)'}.issubset(rows):
        elapsed = rows['Arrival (UTC)'] - rows['Departure (UTC)']
        rows['Voyage duration (days)'] = elapsed.dt.total_seconds().div(86400).where(elapsed.ge(pd.Timedelta(0)))

    start, end = rows[REPORT_START], rows[REPORT_END]

    if 'Estimated days' in rows:
        days = pd.to_numeric(rows['Estimated days'].str.replace(',', '.', regex=False), errors='coerce')
        rows['Estimated days'] = days.where(days.gt(0))
    elif {'ETD', 'ETB'}.issubset(rows):
        estimate = rows['ETB'] - rows['ETD']
        rows['Estimated days'] = estimate.dt.total_seconds().div(86400).where(
            estimate.gt(pd.Timedelta(0))).round(2)
    rows['Report time issue'] = (start.isna() | end.isna() | end.lt(start))
    rows = rows.drop_duplicates().reset_index(drop=True)
    valid_imo = rows['IMO'].str.fullmatch(r'\d{7}')
    valid_ports = rows[PORT_COLUMNS[0]].str.fullmatch(PORT_CODE) & rows[PORT_COLUMNS[1]].str.fullmatch(PORT_CODE)
    duplicate_id = (valid_imo & rows['ReportId'].ne('')
                    & rows.duplicated(['IMO', 'ReportId'], keep=False))
    rows['WR Eligibility Status'] = [eligibility_label(decisions.get(pair))
        for pair in rows[PORT_COLUMNS].itertuples(index=False, name=None)]

    rows['WR Match Status'] = 'Needs review · no timed GTT match'
    rows.loc[~valid_ports, 'WR Match Status'] = 'Needs review · missing or invalid port codes'
    rows.loc[rows['Report time issue'], 'WR Match Status'] = 'Needs review · missing or inconsistent GMT times'
    rows.loc[~valid_imo | rows['ReportId'].eq(''), 'WR Match Status'] = 'Needs review · missing vessel IMO or report ID'
    rows.loc[duplicate_id, 'WR Match Status'] = 'Needs review · conflicting rows for report ID'
    rows['Candidate Route GUID'] = ''
    rows['Candidate ETD (UTC)'] = pd.Series(pd.NaT, index=rows.index, dtype='datetime64[ns, UTC]')
    rows['Closest Plan ETD (UTC)'] = rows['Candidate ETD (UTC)'].copy()
    rows['Closest Plan Route GUID'] = ''

    matchable = valid_imo & valid_ports & rows['ReportId'].ne('') & ~duplicate_id & ~rows['Report time issue']
    key = ['IMO', *PORT_COLUMNS]
    columns = [*key, 'Voyage number', 'Route GUID', 'ETD (UTC)']
    gtt = approvals.loc[approvals['Approval timestamp (UTC)'].notna()
                        & approvals['ETD (UTC)'].notna(), columns].copy()
    for col in [*key, 'Voyage number', 'Route GUID']:
        gtt[col] = gtt[col].fillna('').str.strip().str.upper()
    gtt = gtt.loc[gtt[[*key, 'Route GUID']].ne('').all(axis=1)].drop_duplicates()
    gtt_groups = dict(tuple(gtt.groupby(key, sort=False)))
    vessels_with_approvals = set(approvals.loc[approvals['Approval timestamp (UTC)'].notna(), 'IMO'])
    candidates = {}
    report_count_by_route = {}
    for idx, report in rows.loc[matchable].iterrows():
        plans = gtt_groups.get((report['IMO'], *canonical_port_pair(report[PORT_COLUMNS])))
        if plans is None:
            rows.at[idx, 'WR Match Status'] = (
                'No dated approved plan with matching port pair'
                if report['IMO'] in vessels_with_approvals else 'No approved events for vessel in source')
            continue
        gaps = (plans['ETD (UTC)'] - report[REPORT_END]).abs()
        closest_plan = plans.loc[gaps.idxmin()]
        rows.at[idx, 'Closest Plan ETD (UTC)'] = closest_plan['ETD (UTC)']
        rows.at[idx, 'Closest Plan Route GUID'] = closest_plan['Route GUID'].lower()
        nearby = plans.loc[gaps.le(REVIEW_WINDOW)]
        if nearby.empty:
            rows.at[idx, 'WR Match Status'] = 'Closest matching port pair is outside 24 hours'
            continue
        # Keep blank voyage numbers as weaker evidence. Reject conflicting known numbers.
        voyage = report['Voyage number']
        if voyage:
            nearby = nearby.loc[nearby['Voyage number'].map(
                lambda value: not value or voyage_numbers_agree(voyage, value))]
        if nearby.empty:
            rows.at[idx, 'WR Match Status'] = 'Voyage number differs from nearby plans'
            continue
        closest = (nearby.assign(_gap=gaps.loc[nearby.index])
                   .sort_values(['_gap', 'ETD (UTC)', 'Voyage number'], kind='stable')
                   .drop_duplicates('Route GUID'))
        candidates[idx] = closest
        for guid in closest['Route GUID']:
            route = (report['IMO'], guid)
            report_count_by_route[route] = report_count_by_route.get(route, 0) + 1

    for idx, plans in candidates.items():
        plan = plans.iloc[0]
        if len(plans) != 1 or report_count_by_route[(rows.at[idx, 'IMO'], plan['Route GUID'])] != 1:
            rows.at[idx, 'WR Match Status'] = 'Needs review · ambiguous route or repeat report'
            continue
        rows.at[idx, 'Candidate Route GUID'] = plan['Route GUID'].lower()
        rows.at[idx, 'Candidate ETD (UTC)'] = plan['ETD (UTC)']
        rows.at[idx, 'WR Match Status'] = ('Candidate · voyage number agrees'
            if rows.at[idx, 'Voyage number'] and plan['Voyage number'] else 'Candidate · voyage number missing')

    return attach_fleets(rows, master)
