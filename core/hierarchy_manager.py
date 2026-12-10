"""
hierarchy_manager.py
====================
SEBN-TN Maintenance System — Dynamic 4-Level Asset Filtering Hierarchy:
    Project -> Type of Machine -> Groups -> Equipment

Derives and synchronizes project/machine-type/group/equipment relationships
from the live database, active Excel schedules, and optional project_config.json
without hardcoding equipment lists. Compatible with both MySQL and SQLite.
"""
import os
import json
import re
from typing import Dict, List, Any, Optional, Tuple


def infer_project_from_group(group_name: str, sheet_title: str = "", config_projects: Optional[List[Dict[str, Any]]] = None) -> str:
    """
    Infers the Project name from group_name, optional sheet title, or project_config.json.
    """
    grp = (group_name or "").strip()
    grp_up = grp.upper()
    title_up = (sheet_title or "").upper().strip()

    # 1. Explicit match in project_config.json if configured
    if config_projects:
        for p in config_projects:
            p_name = (p.get("name") or "").strip()
            p_groups = [str(g).strip().upper() for g in (p.get("machine_groups") or p.get("groups") or [])]
            if p_name and grp_up in p_groups:
                return p_name

    combined = f"{grp_up} {title_up}".strip()

    # 2. Industrial SEBN-TN naming rules
    if "W520" in combined or re.search(r"\bMB\b", grp_up):
        # Note: KSK MB W520, KSM MB, KM MB, OPTIQUE W520, VACCUM W520
        if "MMA" not in combined and "X248" not in combined and "W244" not in combined:
            return "W520"
    if "W244" in combined:
        return "W244"
    if "X248" in combined or "MMA" in combined:
        return "MMA X248"
    if "VAN" in combined:
        return "VAN"

    return "Général"


def infer_machine_type(group_name: str, machine_id: str = "", machine_name: str = "") -> str:
    """
    Infers the Type of Machine from group_name and/or equipment metadata.
    """
    grp_up = (group_name or "").upper().strip()
    mid_up = (machine_id or "").upper().strip()
    mname_up = (machine_name or "").upper().strip()
    combined = f"{grp_up} {mname_up}"

    if "OPTIQUE" in combined or "OPTIC" in combined:
        return "OPTIQUE"
    if "VACCUM" in combined or "VACUUM" in combined:
        return "VACCUM"
    if "KSK" in grp_up or mid_up.startswith("TS1700"):
        return "KSK"
    if "KSM" in grp_up or "SCREW" in combined:
        return "KSM"
    if "KM" in grp_up or mid_up.startswith("TS1300") or mid_up.startswith("TS1500"):
        if grp_up == "VAN":
            return "VAN / Test"
        return "KM"
    if grp_up == "VAN":
        return "VAN / Test"
    if "ANOMAL" in grp_up or "ZONE" in grp_up:
        return "Zone / Général"

    return "Autre"


def parse_multi_param(raw_values: Any) -> List[str]:
    """
    Parses multi-select query parameters (list of strings or comma-separated string)
    into a clean deduplicated list of non-empty selections.
    Ignores sentinel 'All', 'ALL', 'Tous', '__ALL__'.
    """
    if not raw_values:
        return []
    if isinstance(raw_values, str):
        items = [x.strip() for x in raw_values.split(",")]
    elif isinstance(raw_values, (list, tuple, set)):
        items = []
        for entry in raw_values:
            if entry:
                items.extend(x.strip() for x in str(entry).split(","))
    else:
        items = [str(raw_values).strip()]

    ignored = {"", "ALL", "TOUS", "TOUTES", "__ALL__", "NONE", "NULL"}
    seen = set()
    result = []
    for item in items:
        if item.upper() in ignored:
            continue
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def load_project_config(active_base: Optional[str] = None) -> List[Dict[str, Any]]:
    """Loads optional project_config.json if present."""
    candidates = []
    if active_base:
        candidates.append(os.path.join(active_base, "project_config.json"))
    root_cfg = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "project_config.json")
    candidates.append(root_cfg)
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and isinstance(data.get("projects"), list):
                        return data["projects"]
            except Exception:
                pass
    return []


_IGNORED_SHEET_NAMES = {"NAN", "NONE", "", "ADMIN", "ROLE", "SIGNATURES", "SIGNATURE", "USER", "TOTAL", "SUMMARY"}


def get_preventive_excel_groups(pma_engine=None) -> Dict[str, int]:
    """Extracts unique sheet/group names and unique equipment counts from the active Preventive Excel."""
    counts: Dict[str, set] = {}
    canonical: Dict[str, str] = {}
    if pma_engine is None or getattr(pma_engine, "current_df", None) is None or pma_engine.current_df.empty:
        return {}
    df = pma_engine.current_df
    col_sheet = "Sheet" if "Sheet" in df.columns else ("sheet" if "sheet" in df.columns else ("Group" if "Group" in df.columns else None))
    col_equip = "Equipment" if "Equipment" in df.columns else ("equipment" if "equipment" in df.columns else None)
    if not col_sheet:
        return {}
    for _, row in df.iterrows():
        grp = str(row.get(col_sheet, "") or "").strip()
        grp_up = grp.upper()
        if not grp or grp_up in _IGNORED_SHEET_NAMES or "SIGNATURE" in grp_up:
            continue
        gk = grp.lower()
        canonical.setdefault(gk, grp)
        bucket = counts.setdefault(gk, set())
        if col_equip:
            mid = str(row.get(col_equip, "") or "").strip()
            if mid and mid.upper() not in _IGNORED_SHEET_NAMES:
                bucket.add(mid)
    return {canonical[gk]: len(mids) for gk, mids in counts.items()}


def build_hierarchy_records(ima_db, pma_engine=None, active_base: Optional[str] = None) -> List[Dict[str, str]]:
    """
    Builds a deduplicated, sorted list of all assets with their 4-level hierarchy:
      Project Zone (Admin) -> Type of Machine (Admin) -> Group (Preventive Excel) -> Equipment

    Strictly respects Admin-created Projet Zones, Types, and Group assignments.
    Unassigned Excel groups fall under 'Non affecté' instead of auto-guessed zones.
    """
    by_key: Dict[Tuple[str, str], Dict[str, str]] = {}

    try:
        group_rules = ima_db.get_hierarchy_group_rules_map() or {}
        manual_catalog = ima_db.get_hierarchy_catalog() or {}
    except Exception:
        group_rules = {}
        manual_catalog = {"zones": [], "types": [], "groups": []}

    valid_type_keys = {
        (str(t.get("zone_name") or "").strip().lower(), str(t.get("type_name") or "").strip().lower()): (
            str(t.get("zone_name") or "").strip(),
            str(t.get("type_name") or "").strip(),
        )
        for t in manual_catalog.get("types", [])
        if t.get("zone_name") and t.get("type_name")
    }

    # 1. Read from IMA database machines
    try:
        db_machines = ima_db.get_all_machines() or []
    except Exception:
        db_machines = []

    for m in db_machines:
        mid = str(m.get("machine_id") or "").strip()
        if not mid:
            continue
        grp = str(m.get("group_name") or "").strip() or "Général"
        mname = str(m.get("machine_name") or "").strip() or mid
        rule = group_rules.get(grp.lower())
        if rule:
            proj, mtype = rule
        else:
            p_cur = str(m.get("project_name") or "").strip()
            t_cur = str(m.get("machine_type") or "").strip()
            pair_canon = valid_type_keys.get((p_cur.lower(), t_cur.lower()))
            if pair_canon:
                proj, mtype = pair_canon
            else:
                proj, mtype = "Non affecté", "Non affecté"
        sap_code = str(m.get("sap_code") or "").strip()

        key = (grp.lower(), mid.lower())
        by_key[key] = {
            "project": proj,
            "machine_type": mtype,
            "group": grp,
            "equipment": mid,
            "machine_name": mname,
            "sap_code": sap_code,
        }

    # 2. Enrich with active PMA Excel machines (e.g. if Excel has items not yet synced)
    if pma_engine is not None and getattr(pma_engine, "current_df", None) is not None and not pma_engine.current_df.empty:
        df = pma_engine.current_df
        col_equip = "Equipment" if "Equipment" in df.columns else ("equipment" if "equipment" in df.columns else None)
        col_sheet = "Sheet" if "Sheet" in df.columns else ("sheet" if "sheet" in df.columns else None)
        if col_equip:
            seen_df = set()
            for _, row in df.iterrows():
                mid = str(row.get(col_equip, "")).strip()
                if not mid or mid.upper() in _IGNORED_SHEET_NAMES:
                    continue
                grp = str(row.get(col_sheet, "") if col_sheet else "").strip() or str(row.get("Group", "")).strip() or "Général"
                if grp.upper() in _IGNORED_SHEET_NAMES or "SIGNATURE" in grp.upper():
                    continue
                pair = (grp.lower(), mid.lower())
                if pair in seen_df:
                    continue
                seen_df.add(pair)
                if pair not in by_key:
                    mname = str(row.get("Machine_Name", mid)).strip()
                    if not mname or mname.lower() in ("nan", "none"):
                        mname = mid
                    sap_val = str(row.get("SAP", "")).strip()
                    if sap_val.lower() in ("nan", "none"):
                        sap_val = ""
                    rule = group_rules.get(grp.lower())
                    proj, mtype = rule if rule else ("Non affecté", "Non affecté")
                    by_key[pair] = {
                        "project": proj,
                        "machine_type": mtype,
                        "group": grp,
                        "equipment": mid,
                        "machine_name": mname,
                        "sap_code": sap_val,
                    }

    # 3. Include Admin Zone > Type > Group entries that do not have machines yet
    existing_groups = {r["group"].lower() for r in by_key.values() if r.get("group")}
    for g_row in manual_catalog.get("groups", []):
        z = str(g_row.get("zone_name") or "").strip()
        t = str(g_row.get("machine_type") or "").strip()
        g = str(g_row.get("group_name") or "").strip()
        if z and t and g and g.lower() not in existing_groups:
            by_key[("__manual_group__", g.lower())] = {
                "project": z,
                "machine_type": t,
                "group": g,
                "equipment": "",
                "machine_name": "",
                "sap_code": "",
            }

    existing_zone_types = {(r["project"].lower(), r["machine_type"].lower()) for r in by_key.values() if r.get("project") and r.get("machine_type")}
    for t_row in manual_catalog.get("types", []):
        z = str(t_row.get("zone_name") or "").strip()
        t = str(t_row.get("type_name") or "").strip()
        if z and t and (z.lower(), t.lower()) not in existing_zone_types:
            by_key[("__manual_type__", f"{z.lower()}::{t.lower()}")] = {
                "project": z,
                "machine_type": t,
                "group": "",
                "equipment": "",
                "machine_name": "",
                "sap_code": "",
            }

    existing_zones = {r["project"].lower() for r in by_key.values() if r.get("project")}
    for z_row in manual_catalog.get("zones", []):
        z = str(z_row.get("name") or "").strip()
        if z and z.lower() not in existing_zones:
            by_key[("__manual_zone__", z.lower())] = {
                "project": z,
                "machine_type": "",
                "group": "",
                "equipment": "",
                "machine_name": "",
                "sap_code": "",
            }

    records = sorted(
        by_key.values(),
        key=lambda r: (
            (1 if r["project"] == "Non affecté" else 0),
            r["project"].upper(),
            r["machine_type"].upper(),
            r["group"].upper(),
            r["equipment"].upper(),
        ),
    )
    return records


def build_admin_hierarchy_overview(ima_db, pma_engine=None, active_base: Optional[str] = None) -> Dict[str, Any]:
    """
    Builds consolidated Admin Folder structure:
      - zones: Strictly Admin-created Projet Zones
      - types: Strictly Admin-created Types inside each Projet Zone
      - groups: Admin-assigned groups inside each (Projet Zone > Type)
      - excel_groups: ALL groups from active Preventive Excel (and DB) for checkbox assignment
    """
    try:
        cat = ima_db.get_hierarchy_catalog() or {}
    except Exception:
        cat = {"zones": [], "types": [], "groups": []}

    excel_counts = get_preventive_excel_groups(pma_engine)
    excel_lower_map = {k.lower(): (k, v) for k, v in excel_counts.items()}

    # Count machines per group from DB + Excel
    records = build_hierarchy_records(ima_db, pma_engine=pma_engine, active_base=active_base)
    mach_count_by_group: Dict[str, set] = {}
    all_known_groups: Dict[str, str] = {}
    for g_name in excel_counts:
        all_known_groups.setdefault(g_name.lower(), g_name)
    for r in records:
        g = r.get("group", "").strip()
        eq = r.get("equipment", "").strip()
        if not g or g == "Général":
            continue
        all_known_groups.setdefault(g.lower(), g)
        if eq:
            mach_count_by_group.setdefault(g.lower(), set()).add(eq)

    # Admin Zones
    zone_map: Dict[str, Dict[str, Any]] = {}
    for z_row in cat.get("zones", []):
        z = str(z_row.get("name") or "").strip()
        if z:
            zone_map[z.lower()] = {
                "name": z,
                "is_manual": True,
                "types": [],
                "groups": set(),
                "machines": 0,
            }

    # Admin Types inside Zones
    type_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    types_by_zone: Dict[str, List[str]] = {}
    for t_row in cat.get("types", []):
        z = str(t_row.get("zone_name") or "").strip()
        t = str(t_row.get("type_name") or "").strip()
        if not z or not t:
            continue
        if z.lower() not in zone_map:
            zone_map[z.lower()] = {"name": z, "is_manual": True, "types": [], "groups": set(), "machines": 0}
        z_canon = zone_map[z.lower()]["name"]
        tk = (z_canon.lower(), t.lower())
        if tk not in type_map:
            type_map[tk] = {"zone_name": z_canon, "type_name": t, "is_manual": True, "groups": [], "machines": 0}
            zone_map[z_canon.lower()]["types"].append(t)
            types_by_zone.setdefault(z_canon, []).append(t)

    # Admin Assigned Groups
    assigned_by_group: Dict[str, Tuple[str, str, str]] = {}
    groups_list: List[Dict[str, Any]] = []
    for g_row in cat.get("groups", []):
        z = str(g_row.get("zone_name") or "").strip()
        t = str(g_row.get("machine_type") or "").strip()
        g = str(g_row.get("group_name") or "").strip()
        if not z or not t or not g:
            continue
        if z.lower() not in zone_map:
            zone_map[z.lower()] = {"name": z, "is_manual": True, "types": [], "groups": set(), "machines": 0}
        z_canon = zone_map[z.lower()]["name"]
        tk = (z_canon.lower(), t.lower())
        if tk not in type_map:
            type_map[tk] = {"zone_name": z_canon, "type_name": t, "is_manual": True, "groups": [], "machines": 0}
            zone_map[z_canon.lower()]["types"].append(t)
            types_by_zone.setdefault(z_canon, []).append(t)

        t_canon = type_map[tk]["type_name"]
        m_cnt = len(mach_count_by_group.get(g.lower(), set())) or excel_lower_map.get(g.lower(), (g, 0))[1]
        in_excel = g.lower() in excel_lower_map
        assigned_by_group[g.lower()] = (z_canon, t_canon, g)
        zone_map[z_canon.lower()]["groups"].add(g)
        zone_map[z_canon.lower()]["machines"] += m_cnt
        type_map[tk]["groups"].append(g)
        type_map[tk]["machines"] += m_cnt
        groups_list.append({
            "zone_name": z_canon,
            "machine_type": t_canon,
            "group_name": g,
            "is_manual": True,
            "machines_count": m_cnt,
            "in_excel": in_excel,
        })

    zones_list = [
        {
            "name": v["name"],
            "is_manual": True,
            "types_count": len(v["types"]),
            "groups_count": len(v["groups"]),
            "machines_count": v["machines"],
        }
        for v in sorted(zone_map.values(), key=lambda x: x["name"].upper())
    ]
    types_list = [
        {
            "zone_name": v["zone_name"],
            "type_name": v["type_name"],
            "is_manual": True,
            "groups_count": len(v["groups"]),
            "groups": sorted(v["groups"], key=lambda s: s.upper()),
            "machines_count": v["machines"],
        }
        for v in sorted(type_map.values(), key=lambda x: (x["zone_name"].upper(), x["type_name"].upper()))
    ]
    groups_list.sort(key=lambda x: (x["zone_name"].upper(), x["machine_type"].upper(), x["group_name"].upper()))

    # All Preventive Excel / DB groups with current assignment status
    excel_groups = []
    unassigned_count = 0
    for gk, canon_g in sorted(all_known_groups.items(), key=lambda kv: kv[1].upper()):
        in_excel = gk in excel_lower_map
        display_name = excel_lower_map[gk][0] if in_excel else canon_g
        m_cnt = excel_lower_map[gk][1] if in_excel else len(mach_count_by_group.get(gk, set()))
        assigned = assigned_by_group.get(gk)
        z_ass = assigned[0] if assigned else ""
        t_ass = assigned[1] if assigned else ""
        if not z_ass:
            unassigned_count += 1
        excel_groups.append({
            "group_name": display_name,
            "machines_count": m_cnt,
            "zone_name": z_ass,
            "machine_type": t_ass,
            "in_excel": in_excel,
        })

    tbz_clean = {k: sorted(v, key=lambda x: x.upper()) for k, v in sorted(types_by_zone.items(), key=lambda kv: kv[0].upper())}
    return {
        "zones": zones_list,
        "types": types_list,
        "groups": groups_list,
        "excel_groups": excel_groups,
        "unassigned_excel_count": unassigned_count,
        "types_by_zone": tbz_clean,
    }


def resolve_hierarchy_selection(
    records: List[Dict[str, str]],
    selected_projects: Optional[List[str]] = None,
    selected_types: Optional[List[str]] = None,
    selected_groups: Optional[List[str]] = None,
    selected_equipments: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Applies the strict top-down cascading filter hierarchy:
        Project -> Type of Machine -> Groups -> Equipment

    Automatically prunes invalid lower-level selections when an upper level narrows scope.
    Returns available options at every level, validated selections, and resulting matching equipment/groups.
    """
    sel_p = parse_multi_param(selected_projects)
    sel_t = parse_multi_param(selected_types)
    sel_g = parse_multi_param(selected_groups)
    sel_e = parse_multi_param(selected_equipments)

    # Step 1: All available projects
    all_projects = sorted({r["project"] for r in records if r.get("project")})
    valid_p = [p for p in sel_p if p in all_projects]

    after_p = [r for r in records if not valid_p or r["project"] in valid_p]

    # Step 2: Machine types matching selected projects
    avail_types = sorted({r["machine_type"] for r in after_p if r.get("machine_type")})
    valid_t = [t for t in sel_t if t in avail_types]

    after_t = [r for r in after_p if not valid_t or r["machine_type"] in valid_t]

    # Step 3: Groups matching selected projects + machine types
    avail_groups = sorted({r["group"] for r in after_t if r.get("group")})
    valid_g = [g for g in sel_g if g in avail_groups]

    after_g = [r for r in after_t if not valid_g or r["group"] in valid_g]

    # Step 4: Equipment matching selected projects + machine types + groups
    # Deduplicate equipment items cleanly while keeping group/machine_name metadata
    equip_map: Dict[str, Dict[str, str]] = {}
    for r in after_g:
        eq = r["equipment"]
        if not eq:
            continue
        if eq not in equip_map:
            equip_map[eq] = {
                "equipment": eq,
                "machine_name": r["machine_name"],
                "group": r["group"],
                "project": r["project"],
                "machine_type": r["machine_type"],
                "sap_code": r.get("sap_code", ""),
            }
    avail_equipments = sorted(equip_map.values(), key=lambda x: x["equipment"].upper())
    avail_equip_ids = {x["equipment"] for x in avail_equipments}
    valid_e = [e for e in sel_e if e in avail_equip_ids]

    has_hierarchy_filter = bool(valid_p or valid_t or valid_g or valid_e)

    if valid_e:
        matched_equipments = valid_e
        matched_groups = sorted({r["group"] for r in after_g if r["equipment"] in valid_e})
    elif has_hierarchy_filter:
        matched_equipments = sorted(avail_equip_ids)
        matched_groups = sorted({r["group"] for r in after_g})
    else:
        matched_equipments = []
        matched_groups = []

    return {
        "has_filter": has_hierarchy_filter,
        "options": {
            "projects": all_projects,
            "machine_types": avail_types,
            "groups": avail_groups,
            "equipments": avail_equipments,
        },
        "selected": {
            "projects": valid_p,
            "machine_types": valid_t,
            "groups": valid_g,
            "equipments": valid_e,
        },
        "matched": {
            "equipments": matched_equipments,
            "groups": matched_groups,
        },
        "records": records,
    }


def record_matches_hierarchy(equip: Any, group: Any, hier: Optional[Dict[str, Any]]) -> bool:
    """Returns True if an equipment/group record matches the active hierarchical filter."""
    if not hier or not hier.get("has_filter"):
        return True
    matched = hier.get("matched") or {}
    selected = hier.get("selected") or {}
    eq_set = {str(e).strip().lower() for e in (matched.get("equipments") or []) if str(e).strip()}
    grp_set = {str(g).strip().lower() for g in (matched.get("groups") or []) if str(g).strip()}
    e_l = str(equip or "").strip().lower()
    g_l = str(group or "").strip().lower()
    if selected.get("equipments") or eq_set:
        return e_l in eq_set
    if grp_set:
        return g_l in grp_set
    return False
