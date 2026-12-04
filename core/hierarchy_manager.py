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


def build_hierarchy_records(ima_db, pma_engine=None, active_base: Optional[str] = None) -> List[Dict[str, str]]:
    """
    Builds a deduplicated, sorted list of all assets with their 4-level hierarchy:
      {project, machine_type, group, equipment, machine_name, sap_code}
    Combines manual admin Zone/Type/Group rules, IMA database machines, and active PMA Excel schedules.
    """
    config_projects = load_project_config(active_base)
    by_key: Dict[Tuple[str, str], Dict[str, str]] = {}

    try:
        group_rules = ima_db.get_hierarchy_group_rules_map() or {}
        manual_catalog = ima_db.get_hierarchy_catalog() or {}
    except Exception:
        group_rules = {}
        manual_catalog = {"zones": [], "types": [], "groups": []}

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
            proj = str(m.get("project_name") or "").strip() or infer_project_from_group(grp, config_projects=config_projects)
            mtype = str(m.get("machine_type") or "").strip() or infer_machine_type(grp, mid, mname)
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

    # 2. Enrich with active PMA Excel machines (e.g. if Excel has new items not yet synced)
    if pma_engine is not None and getattr(pma_engine, "current_df", None) is not None and not pma_engine.current_df.empty:
        df = pma_engine.current_df
        col_equip = "Equipment" if "Equipment" in df.columns else ("equipment" if "equipment" in df.columns else None)
        col_sheet = "Sheet" if "Sheet" in df.columns else ("sheet" if "sheet" in df.columns else None)
        if col_equip:
            seen_df = set()
            for _, row in df.iterrows():
                mid = str(row.get(col_equip, "")).strip()
                if not mid or mid.lower() in ("nan", "none", "") or mid.upper() in ("ADMIN", "ROLE", "SIGNATURES", "SIGNATURE", "USER", "TOTAL"):
                    continue
                grp = str(row.get(col_sheet, "") if col_sheet else "").strip() or str(row.get("Group", "")).strip() or "Général"
                if "SIGNATURE" in grp.upper():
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
                    proj, mtype = rule if rule else (
                        infer_project_from_group(grp, config_projects=config_projects),
                        infer_machine_type(grp, mid, mname),
                    )
                    by_key[pair] = {
                        "project": proj,
                        "machine_type": mtype,
                        "group": grp,
                        "equipment": mid,
                        "machine_name": mname,
                        "sap_code": sap_val,
                    }

    # 3. Include manual Zone > Type > Group entries that do not have machines yet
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
        key=lambda r: (r["project"].upper(), r["machine_type"].upper(), r["group"].upper(), r["equipment"].upper()),
    )
    return records


def build_admin_hierarchy_overview(ima_db, pma_engine=None, active_base: Optional[str] = None) -> Dict[str, Any]:
    """Builds consolidated Zone -> Type -> Group -> Machines catalog for Admin CRUD UI."""
    records = build_hierarchy_records(ima_db, pma_engine=pma_engine, active_base=active_base)
    try:
        cat = ima_db.get_hierarchy_catalog() or {}
    except Exception:
        cat = {"zones": [], "types": [], "groups": []}

    manual_zone_names = {str(z["name"]).strip().lower() for z in cat.get("zones", []) if z.get("name")}
    manual_type_keys = {(str(t["zone_name"]).strip().lower(), str(t["type_name"]).strip().lower()) for t in cat.get("types", []) if t.get("zone_name") and t.get("type_name")}
    manual_group_names = {str(g["group_name"]).strip().lower() for g in cat.get("groups", []) if g.get("group_name")}

    zone_stats: Dict[str, Dict[str, Any]] = {}
    type_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
    group_stats: Dict[str, Dict[str, Any]] = {}
    types_by_zone: Dict[str, set] = {}

    for r in records:
        z = r.get("project", "").strip()
        t = r.get("machine_type", "").strip()
        g = r.get("group", "").strip()
        eq = r.get("equipment", "").strip()
        if z:
            zs = zone_stats.setdefault(z, {"name": z, "is_manual": z.lower() in manual_zone_names, "types": set(), "groups": set(), "machines": 0})
            if t:
                zs["types"].add(t)
                types_by_zone.setdefault(z, set()).add(t)
            if g:
                zs["groups"].add(g)
            if eq:
                zs["machines"] += 1
        if z and t:
            ts = type_stats.setdefault((z, t), {"zone_name": z, "type_name": t, "is_manual": (z.lower(), t.lower()) in manual_type_keys, "groups": set(), "machines": 0})
            if g:
                ts["groups"].add(g)
            if eq:
                ts["machines"] += 1
        if g:
            gs = group_stats.setdefault(g, {"zone_name": z, "machine_type": t, "group_name": g, "is_manual": g.lower() in manual_group_names, "machines": 0})
            if eq:
                gs["machines"] += 1

    zones_list = [
        {"name": v["name"], "is_manual": v["is_manual"], "types_count": len(v["types"]), "groups_count": len(v["groups"]), "machines_count": v["machines"]}
        for v in sorted(zone_stats.values(), key=lambda x: x["name"].upper())
    ]
    types_list = [
        {"zone_name": v["zone_name"], "type_name": v["type_name"], "is_manual": v["is_manual"], "groups_count": len(v["groups"]), "machines_count": v["machines"]}
        for v in sorted(type_stats.values(), key=lambda x: (x["zone_name"].upper(), x["type_name"].upper()))
    ]
    groups_list = [
        {"zone_name": v["zone_name"], "machine_type": v["machine_type"], "group_name": v["group_name"], "is_manual": v["is_manual"], "machines_count": v["machines"]}
        for v in sorted(group_stats.values(), key=lambda x: (x["zone_name"].upper(), x["machine_type"].upper(), x["group_name"].upper()))
    ]
    tbz_clean = {k: sorted(v, key=lambda x: x.upper()) for k, v in sorted(types_by_zone.items(), key=lambda kv: kv[0].upper())}
    return {
        "zones": zones_list,
        "types": types_list,
        "groups": groups_list,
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
