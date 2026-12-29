"""Write the report as JSON (diffable) and a static, self-contained HTML page (shareable)."""

from __future__ import annotations

import json
from html import escape
from pathlib import Path

DETECTOR_TITLES = {
    "delivery_failure": "Delivery failure",
    "never_actioned": "Never actioned",
    "self_resolving": "Self-resolving",
    "flapping": "Flapping",
    "duplicate": "Duplicate",
    "threshold_in_normal_range": "Threshold inside normal range",
    "fires_during_maintenance": "Fires during maintenance",
    "silent_rule": "Silent rule",
    "wrong_severity": "Wrong severity",
    "cause_based": "Cause-based paging",
    "missed_incident": "Missed incident",
    "authorless_detection": "Authorless detection",
}

CSS = """
:root{--bg:#111217;--panel:#181b1f;--line:#2c3036;--text:#d8d9da;--dim:#8e9298;
--blue:#5794F2;--purple:#A352CC;--orange:#FF9830;--green:#73BF69;--red:#F2495C}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:32px 24px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:36px 0 12px;border-bottom:1px solid var(--line);
padding-bottom:6px}h3{font-size:15px;margin:20px 0 8px}
.dim{color:var(--dim)}.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:12px}
.tile b{display:block;font-size:22px}.tile span{color:var(--dim);font-size:12px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);
border-radius:6px;font-size:13px}th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);
vertical-align:top}th{color:var(--dim);font-weight:600}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
tr.cur td{box-shadow:inset 3px 0 var(--blue)}tr.rec td{background:rgba(115,191,105,.12)}
.grade{display:inline-block;width:22px;text-align:center;border-radius:4px;font-weight:700;color:#111}
.gA{background:var(--green)}.gB{background:#9ac48a}.gC{background:#e0c341}.gD{background:var(--orange)}
.gF{background:var(--red)}.pill{display:inline-block;padding:0 6px;border-radius:9px;font-size:11px;
border:1px solid var(--line);color:var(--dim)}.alert{border:1px solid var(--red);background:rgba(242,73,92,.1);
border-radius:6px;padding:12px 16px}.note{border-left:3px solid var(--orange);padding:4px 12px;margin:6px 0;
color:var(--dim)}.finding{background:var(--panel);border:1px solid var(--line);border-radius:6px;
padding:12px 16px;margin:10px 0}.finding h3{margin:0 0 4px}code{background:#22252b;padding:1px 4px;border-radius:3px}
details summary{cursor:pointer;color:var(--blue);margin:6px 0}footer{margin-top:48px;color:var(--dim);font-size:12px}
"""


def write_json(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")


def _fmt(value, pct: bool = False, digits: int = 1) -> str:
    if value is None:
        return '<span class="dim">n/a</span>'
    if pct:
        return f"{value * 100:.0f}%"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return escape(str(value))


def _tile(value, label: str) -> str:
    return f'<div class="tile"><b>{value}</b><span>{escape(label)}</span></div>'


def render_html(report: dict) -> str:
    w = report["window"]
    s = report["summary"]
    out = [
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>aqa report {escape(w['start'][:10])} to {escape(w['end'][:10])}</title>",
        f"<style>{CSS}</style></head><body><main>",
        "<h1>Alert quality report</h1>",
        f"<div class='dim'>{escape(w['start'])} to {escape(w['end'])} ({w['days']} days) · sources: "
        f"{escape(', '.join(report['sources']))} · aqa {escape(report['aqa_version'])}</div>",
    ]
    # Delivery failures go first: an alert routed to a broken receiver is silent.
    if report["delivery_failures"]:
        out.append(
            "<h2>Delivery failures</h2><div class='alert'><b>Some notifications never arrived.</b><ul>"
        )
        for d in report["delivery_failures"]:
            total = f" of {int(d['total'])}" if d.get("total") else ""
            out.append(
                f"<li><code>{escape(d['integration'])}</code>"
                f"{' receiver <code>' + escape(d['receiver']) + '</code>' if d['receiver'] else ''}: "
                f"{int(d['failed'])}{total} failed</li>"
            )
        out.append("</ul></div>")
    for note in report["notes"]:
        out.append(f"<div class='note'>{escape(note)}</div>")

    out.append("<h2>Summary</h2><div class='tiles'>")
    out.append(_tile(s["rules"], "rules seen"))
    out.append(_tile(s["pages"], "pages"))
    out.append(_tile(_fmt(s["noise_ratio"], pct=True), "noise ratio (not actioned)"))
    out.append(_tile(s["after_hours_pages"], "after-hours pages"))
    out.append(_tile(f"{s['missed_incidents']} / {s['incidents']}", "incidents with no alert"))
    out.append(_tile(sum(s["findings"].values()), "findings"))
    out.append("</div>")

    out.append(
        "<h2>Teams</h2><table><tr><th>Team</th><th class='n'>Rules</th><th class='n'>Pages</th>"
        "<th class='n'>Pages per shift</th><th class='n'>Noise ratio</th>"
        "<th class='n'>After-hours</th><th class='n'>Incidents</th><th class='n'>Missed</th>"
        "<th class='n'>Alerts per incident</th></tr>"
    )
    for t in report["teams"]:
        out.append(
            f"<tr><td>{escape(t['team'])}</td><td class='n'>{t['rules']}</td><td class='n'>{t['pages']}</td>"
            f"<td class='n'>{t['pages_per_shift']}</td><td class='n'>{_fmt(t['noise_ratio'], pct=True)}</td>"
            f"<td class='n'>{t['after_hours_pages']}</td><td class='n'>{t.get('incidents', 0)}</td>"
            f"<td class='n'>{t['missed_incidents']}</td>"
            f"<td class='n'>{_fmt(t.get('alerts_per_incident'))}</td></tr>"
        )
    out.append("</table>")

    out.append("<h2>Findings</h2>")
    if not report["findings"]:
        out.append("<p class='dim'>No detector fired.</p>")
    for f in report["findings"]:
        title = DETECTOR_TITLES.get(f["detector"], f["detector"])
        rule = f" · <code>{escape(f['rule'])}</code>" if f["rule"] else ""
        inst = f" · {f['instances']} instance(s)" if f["instances"] else ""
        out.append(
            f"<div class='finding'><h3>{escape(title)}{rule}</h3>"
            f"<div class='dim'>confidence: {escape(f['confidence'])}{inst}</div>"
            f"<p>{escape(f['summary'])}</p><p><b>Fix:</b> {escape(f['fix'])}</p>"
        )
        bt = f.get("backtest")
        if bt and bt.get("recommended"):
            cur, rec = bt["current"], bt["recommended"]
            out.append(
                "<table><tr><th></th><th class='n'>Threshold</th><th>for</th><th>keep_firing_for</th>"
                "<th class='n'>Alerts/week</th><th class='n'>Incidents caught</th>"
                "<th class='n'>Unrelated</th><th class='n'>Median delay (min)</th></tr>"
            )
            for label, row, cls in (("Current", cur, "cur"), ("Recommended", rec, "rec")):
                out.append(
                    f"<tr class='{cls}'><td>{label}</td><td class='n'>{_fmt(row['threshold'], digits=4)}</td>"
                    f"<td>{row['for']}</td><td>{row['keep_firing_for']}</td>"
                    f"<td class='n'>{row['alerts_per_week']}</td><td class='n'>{row['incidents_caught']}</td>"
                    f"<td class='n'>{row['unrelated_alerts']}</td>"
                    f"<td class='n'>{_fmt(row['median_detection_delay_min'])}</td></tr>"
                )
            out.append(f"</table><p class='dim'>{escape(bt['reason'])}</p>")
        out.append("</div>")

    out.append(
        "<h2>Rules</h2><table><tr><th>Grade</th><th>Rule</th><th>Team</th><th class='n'>Pages</th>"
        "<th class='n'>Actioned</th><th class='n'>Self-resolved</th><th class='n'>Short-lived</th>"
        "<th class='n'>Flap bursts</th><th class='n'>Median TTA (min)</th><th class='n'>After-hours</th>"
        "<th class='n'>Incidents (first/late)</th><th>Confidence</th></tr>"
    )
    for r in report["rules"]:
        out.append(
            f"<tr><td><span class='grade g{r['grade']}'>{r['grade']}</span> "
            f"<span class='dim'>{r['score']}</span></td><td><code>{escape(r['rule'])}</code></td>"
            f"<td>{escape(', '.join(r['teams']))}</td><td class='n'>{r['pages']}</td>"
            f"<td class='n'>{_fmt(r['actionable_rate'], pct=True)}</td>"
            f"<td class='n'>{_fmt(r['self_resolve_rate'], pct=True)}</td>"
            f"<td class='n'>{_fmt(r['short_lived_rate'], pct=True)}</td><td class='n'>{r['flap_episodes']}</td>"
            f"<td class='n'>{_fmt(r['median_tta_min'])}</td><td class='n'>{r['after_hours_pages']}</td>"
            f"<td class='n'>{r['incidents_first']}/{r['incidents_late']}</td>"
            f"<td><span class='pill'>{escape(r['confidence'])}</span></td></tr>"
        )
    out.append("</table>")

    noise_only = report.get("noise_only") or []
    if noise_only:
        out.append(
            "<h2>Analysed for noise only</h2><p class='dim'>These rules are graded on their "
            "firing history. They get no backtest and no threshold proposal, for the reason "
            "given on each.</p><table><tr><th>Rule</th><th class='n'>Firings</th>"
            "<th>Threshold</th><th>Query</th><th>Why</th></tr>"
        )
        for n in noise_only:
            d = n.get("definition") or {}
            threshold = (
                "none"
                if d.get("threshold") is None
                else f"{d.get('condition') or ''} {d['threshold']:g}".strip()
            )
            out.append(
                f"<tr><td><code>{escape(n['rule'])}</code></td><td class='n'>{n['firings']}</td>"
                f"<td>{escape(threshold)}</td><td><code>{escape(d.get('query') or '')}</code></td>"
                f"<td>{escape(n['reason'])}</td></tr>"
            )
        out.append("</table>")

    authorless = report.get("authorless_detection") or []
    if authorless:
        out.append(
            "<h2>Authorless detection</h2><p class='dim'>Alerts raised by a vendor's built-in "
            "detection. No person wrote a rule for them, so they have no rule file and no "
            "owner, and aqa does not guess one.</p><table><tr><th>Alert</th><th>Kind</th>"
            "<th>Owner</th><th>Services</th><th class='n'>Entities</th><th class='n'>Firings</th>"
            "<th class='n'>Pages</th><th class='n'>Actioned</th><th>Confidence</th></tr>"
        )
        for a in authorless:
            actioned = (
                "n/a"
                if a["actioned"] is None
                else f"{a['actioned']} ({_fmt(a['actionable_rate'], pct=True)})"
            )
            shared = ""
            if a.get("other_firings"):
                shared = (
                    f"<br><span class='dim'>{a['other_firings']} more firing(s) under this "
                    "name have a rule or a setting behind them and are not counted here</span>"
                )
            out.append(
                f"<tr><td><code>{escape(a['rule'])}</code>{shared}</td>"
                f"<td>{escape(', '.join(a['sources']))}</td><td class='dim'>none</td>"
                f"<td>{escape(', '.join(a['services']))}</td><td class='n'>{len(a['entities'])}</td>"
                f"<td class='n'>{a['firings']}</td><td class='n'>{a['pages']}</td>"
                f"<td class='n'>{actioned}</td>"
                f"<td><span class='pill'>{escape(a['confidence'])}</span></td></tr>"
            )
        out.append("</table>")

    if report["backtests"]:
        out.append(
            "<h2>Backtest grids</h2><p class='dim'>Each rule's history was fetched once and every "
            "setting simulated in memory. Blue edge: current setting. Green row: recommended.</p>"
        )
        for name, bt in report["backtests"].items():
            grid = sorted(
                bt["grid"],
                key=lambda r: (
                    not r["recommended"],
                    not r["current"],
                    -r["incidents_caught"],
                    r["unrelated_alerts"],
                    r["alerts_per_week"],
                ),
            )
            out.append(
                f"<details><summary><code>{escape(name)}</code>: {len(bt['grid'])} settings, "
                f"{escape(bt['mode'])} mode, {bt['incidents_considered']} incident(s) considered</summary>"
                f"<p class='dim'>Observed firings: {bt['observed_firings']}; current setting simulated: "
                f"{bt['simulated_current_alerts']} alerts. Swept: <code>{escape(str(bt['swept_leaf']))}</code> "
                f"{escape(str(bt['operator'] or ''))}{' (compound rule)' if bt['compound'] else ''}.</p>"
                "<table><tr><th class='n'>Threshold</th><th>for</th><th>keep_firing_for</th>"
                "<th class='n'>Alerts</th><th class='n'>Alerts/week</th><th class='n'>Firing hours</th>"
                "<th class='n'>Incidents caught</th><th class='n'>Unrelated</th><th class='n'>Delay (min)</th></tr>"
            )
            for r in grid[:40]:
                cls = "rec" if r["recommended"] else ("cur" if r["current"] else "")
                out.append(
                    f"<tr class='{cls}'><td class='n'>{_fmt(r['threshold'], digits=4)}</td><td>{r['for']}</td>"
                    f"<td>{r['keep_firing_for']}</td><td class='n'>{r['alerts']}</td>"
                    f"<td class='n'>{r['alerts_per_week']}</td><td class='n'>{r['firing_hours']}</td>"
                    f"<td class='n'>{r['incidents_caught']}</td><td class='n'>{r['unrelated_alerts']}</td>"
                    f"<td class='n'>{_fmt(r['median_detection_delay_min'])}</td></tr>"
                )
            more = len(grid) - 40
            out.append(
                "</table>"
                + (f"<p class='dim'>{more} more settings in report.json.</p>" if more > 0 else "")
            )
            out.append("</details>")

    if report["incidents"]:
        out.append(
            "<h2>Incident coverage</h2><table><tr><th>Incident</th><th>Start</th><th>Service</th>"
            "<th>First alert</th><th class='n'>Delay (min)</th><th class='n'>Alerts</th>"
            "<th>Other rules</th></tr>"
        )
        for i in report["incidents"]:
            first = (
                "<b style='color:var(--red)'>missed: no alert</b>"
                if i["missed"]
                else f"<code>{escape(i['first_rule'])}</code>"
                + (" <span class='pill'>after people noticed</span>" if i.get("late") else "")
            )
            others = ", ".join(r for r in i["rules"] if r != i["first_rule"])
            out.append(
                f"<tr><td>{escape(i['name'])}</td><td>{escape(i['start'])}</td><td>{escape(i['service'])}</td>"
                f"<td>{first}</td><td class='n'>{_fmt(i['detection_delay_min'])}</td>"
                f"<td class='n'>{i.get('alerts', 0)}</td><td>{escape(others)}</td></tr>"
            )
        out.append("</table>")

    if report["label_sample"]:
        out.append(
            "<h2>Pages to label</h2><p class='dim'>Label each as useful, ticket or noise "
            "(labels.csv: event_id,label) and pass <code>--labels</code> to compare with the policy.</p>"
            "<details><summary>Show the sample</summary><table><tr><th>Event</th><th>Rule</th><th>Team</th>"
            "<th>Start</th><th>Policy says</th><th>Why</th></tr>"
        )
        for e in report["label_sample"]:
            out.append(
                f"<tr><td><code>{escape(e['event_id'])}</code></td><td>{escape(e['rule'])}</td>"
                f"<td>{escape(e['team'])}</td><td>{escape(e['start'])}</td><td>{escape(e['policy'])}</td>"
                f"<td>{escape('; '.join(e['reasons']))}</td></tr>"
            )
        out.append("</table></details>")
    cal = report.get("calibration")
    if cal:
        out.append(
            "<h2>Calibration</h2><table><tr><th>Team</th><th class='n'>Labelled</th>"
            "<th class='n'>Agreement with policy</th></tr>"
        )
        for team, row in cal["teams"].items():
            out.append(
                f"<tr><td>{escape(team)}</td><td class='n'>{row['labelled']}</td>"
                f"<td class='n'>{_fmt(row['agreement'], pct=True)}</td></tr>"
            )
        out.append("</table>")
        if cal.get("suggestions"):
            out.append("<h3>Suggested policy edits</h3><ul>")
            for sug in cal["suggestions"]:
                extra = ""
                if sug.get("policy_edit"):
                    extra = f"<pre>{escape(_yaml(sug['policy_edit']))}</pre>"
                fixes = ", ".join(sug["fixes"])
                breaks = (
                    f"; would also change {len(sug['breaks'])} agreeing label(s): "
                    f"{escape(', '.join(sug['breaks']))}"
                    if sug["breaks"]
                    else ""
                )
                out.append(
                    f"<li>{escape(sug['text'])} <span class='dim'>Fixes {escape(fixes)}"
                    f"{breaks}.</span>{extra}</li>"
                )
            out.append("</ul>")
    out.append(
        "<footer>Generated by aqa, the Alert Quality Analyzer (Apache-2.0). Nothing was changed: "
        "proposed fixes are written by <code>aqa propose</code> for human review.</footer>"
    )
    out.append("</main></body></html>")
    return "\n".join(out) + "\n"


def _yaml(data: dict) -> str:
    import io

    from ruamel.yaml import YAML

    y = YAML()
    y.default_flow_style = None
    buf = io.StringIO()
    y.dump(data, buf)
    return buf.getvalue()


def write_html(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(report))
