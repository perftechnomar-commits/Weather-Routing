"""Embed the reviewed HTML interface in Streamlit using the current session data."""
from __future__ import annotations
import json



from pathlib import Path


def _html_template():
    root = Path(__file__).resolve().parent
    html = (root / "dashboard_template.html").read_text(encoding="utf-8")
    plotly = (root / "plotly_bundle.js").read_text(encoding="utf-8")
    return html.replace("/* PLOTLY_BUNDLE */", plotly)


def compose_dashboard(full, audit, master, legs=None, decisions=None, snapshot=None):
    import pandas as pd
    from routing_data import QUALITY_RULES

    roster = master[['ShipName', 'IMO', 'Fleet', '_master_key']].rename(
        columns={'ShipName': 'Vessel name', '_master_key': '_vessel_key'})
    names = roster.set_index('_vessel_key')['Vessel name']
    def prepare_display(frame):
        if frame is None:
            return None
        rows = frame.copy()
        identity = rows['IMO'].fillna('').str.strip()
        fallback = ('UNMAPPED-IMO:' + identity).where(identity.ne(''),
                    'UNMAPPED-NAME:' + rows['Vessel name'].fillna('Unknown vessel'))
        rows['_vessel_key'] = rows['_master_key'].fillna(fallback)
        rows['Vessel name'] = rows['_vessel_key'].map(names).fillna(rows['Vessel name'])
        return rows

    full = prepare_display(full)
    legs = prepare_display(legs)
    snapshot = prepare_display(snapshot)
    if legs is not None:
        # Prefer the approval-export display name for out-of-master vessels seen in both sources.
        observed_names = full.drop_duplicates('_vessel_key').set_index('_vessel_key')['Vessel name']
        legs['Vessel name'] = legs['_vessel_key'].map(observed_names).fillna(legs['Vessel name'])
    observed = [f[roster.columns] for f in (full, legs, snapshot) if f is not None]
    roster = pd.concat([roster, *observed], ignore_index=True).drop_duplicates('_vessel_key')
    lookup = None if decisions is None else {
        'pairs': len(decisions), 'unresolved': sum(v is None for v in decisions.values()),
    }
    html=_html_template()
    marker='const RAW='
    start=html.index(marker)
    end=html.index(';let view=',start)
    def serialise(frame):
        return frame.to_json(orient='records',date_format='iso').replace('</','<\\/')
    replacement = ('const RAW=' + serialise(full) + ',ROSTER=' + serialise(roster)
                   + ',RULES=' + json.dumps(QUALITY_RULES)
                   + ',LEGS=' + ('null' if legs is None else serialise(legs))
                   + ',LOOKUP=' + json.dumps(lookup)
                   + ',SNAPSHOT=' + ('null' if snapshot is None else serialise(snapshot)))
    html=html[:start]+replacement+html[end:]
    count=full['_vessel_key'].nunique()
    master_count=len(master)
    fleet_count=master['Fleet'].nunique()
    # Keep the HTML layout while replacing extraction-specific labels with real data.
    html=html.replace('80 vessels in fleet master',f'{master_count} vessels in fleet master')
    html=html.replace('10 fleets · 55 vessels with records',f'{fleet_count} fleets · {count} vessels with records')
    html=html.replace('55 vessels in extraction · 80 in master',f'{count} vessels in extraction · {master_count} in master')
    html=html.replace('16/11/2026',audit['extraction_date'].strftime('%d/%m/%Y'))
    html=html.replace('15/11/2026 19:41',audit['last_approval'].strftime('%d/%m/%Y %H:%M'))
    html=html.replace('value="01/01/2026"',f'value="{audit["first_approval"]:%d/%m/%Y}"')
    html=html.replace('value="15/11/2026"',f'value="{audit["last_approval"]:%d/%m/%Y}"')
    html=html.replace("card('WRAPPED CSV RECORDS','167'",f"card('WRAPPED CSV RECORDS','{audit['wrapped_records']}'")
    html=html.replace('Offline browser preview.<br>No login or API calls required.',
                      'Interactive Streamlit dashboard.<br>Filters run instantly in this view.')
    html=html.replace('This standalone preview uses the bundled data. The Streamlit app adds CSV replacement, fleet-mapping replacement, endpoint maps and the existing API connection test.',
                      'Data is prepared by the Python engine and displayed in this dashboard. Replace the deployed CSV files to update the source extraction or fleet mapping.')
    if master is None or not master['IMO'].eq('').any():
        html=html.replace('Istanbul Express has no IMO in the master and is categorised using its exact name.','')
    return html


def render_html_dashboard(full, audit, master, legs=None, decisions=None, snapshot=None):
    import streamlit.components.v1 as components

    components.html(compose_dashboard(full, audit, master, legs, decisions, snapshot),
                    height=900, scrolling=True)
