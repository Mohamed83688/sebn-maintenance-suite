import os
import re
import sys
import mimetypes
import datetime

# Ensure modern font/asset MIME types on Windows & reverse proxies
mimetypes.add_type('font/woff2', '.woff2')
mimetypes.add_type('font/ttf', '.ttf')
mimetypes.add_type('image/svg+xml', '.svg')
mimetypes.add_type('application/javascript', '.js')
import time
import uuid
import socket
import logging
import secrets
from typing import Optional, List, Dict, Any
from functools import wraps
import pandas as pd
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file, make_response
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix

# Add project root to sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import ConfigManager
from core.owner_security import OwnerSecurityManager
from core.data_engine import DataEngine
from core.tech_db import TechnicianDatabase
from core.user_manager import UserManager
from core.exam_manager import ExamManager, pct_to_note20, format_note20, note20_to_pct
from core.ebm_manager import EBMManager
from core.passation_manager import PassationManager
from core.document_manager import DocumentManager
from ima.config import IMAConfig
from ima.database import IMADatabase
from core.checklist_manager import ChecklistManager
from core.attendance_manager import AttendanceManager
from core.org_manager import OrgChartManager, POSITION_LEVELS, calculate_seniority
from core.hierarchy_manager import (
    build_hierarchy_records, build_admin_hierarchy_overview, resolve_hierarchy_selection,
    parse_multi_param, infer_project_from_group, infer_machine_type, load_project_config,
    record_matches_hierarchy
)
from web_portal.utils.export_helper import export_interventions_to_excel
from web_portal.utils.email_service import send_simple_alert
from web_portal.utils.pdf_helper import export_dashboard_pdf
from web_portal.utils.vault_helper import get_vault_files
from web_portal.utils.checklist_parser import find_template, parse_tasks, save_filled_checklist, list_all_templates, GENERIC_TASKS
from web_portal.utils.manager_plan_helper import (
    load_meetings, save_meeting, update_meeting_status,
    load_actions, save_action, update_action_status, delete_action,
    get_action_kpis
)

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
logger = logging.getLogger('sebn-maintenance')

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.secret_key = os.environ.get("SEBN_SECRET_KEY", "SEBN-TN-UNIFIED-AUTH-V2-2026-R2")
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024  # 64 MB

# ── Session cookie: browser-session only (strictly no persistence) ───────────
class ProtocolAwareSessionInterface(SecureCookieSessionInterface):
    """Apply the Secure cookie flag dynamically for HTTPS while keeping HTTP logins working."""
    def get_cookie_secure(self, flask_app):
        if flask_app.config.get('SESSION_COOKIE_SECURE'):
            return True
        return bool(request.is_secure)


app.session_interface = ProtocolAwareSessionInterface()
app.config['SESSION_PERMANENT']          = False   # Never persist across browser close
app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(minutes=60)
app.config['SESSION_COOKIE_HTTPONLY']    = True    # JS cannot read the cookie
app.config['SESSION_COOKIE_SAMESITE']   = 'Lax'   # CSRF protection
app.config['SESSION_COOKIE_NAME']       = 'session'
if os.environ.get('SEBN_HTTP', '1').lower() in ('0', 'false', 'no') and os.environ.get('SEBN_HTTPS', '1').lower() not in ('0', 'false', 'no'):
    app.config['SESSION_COOKIE_SECURE'] = True

app.config['TEMPLATES_AUTO_RELOAD']     = True
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.jinja_env.auto_reload = True
app.jinja_env.filters['note20'] = lambda v: format_note20(v, with_suffix=False)
app.jinja_env.filters['note20_fmt'] = lambda v: format_note20(v, with_suffix=True)


def _parse_passing_score_from_form(form, default_pct=None) -> float:
    """Resolve passing score (%) from 'passing_note_20' (0-20) or 'passing_score' (0-100)."""
    note_raw = (form.get('passing_note_20') or '').strip().replace(',', '.')
    if note_raw:
        try:
            return note20_to_pct(float(note_raw))
        except (TypeError, ValueError):
            pass
    pct_raw = (form.get('passing_score') or '').strip().replace(',', '.')
    if pct_raw:
        try:
            return max(0.0, min(100.0, round(float(pct_raw), 1)))
        except (TypeError, ValueError):
            pass
    if default_pct is not None:
        return float(default_pct)
    return float(exam_mgr.get_exam_policy().get('pass_threshold_pct', 80))

# ── Backends & Security ───────────────────────────────────────────────────────
pma_config = ConfigManager()
owner_security = OwnerSecurityManager(pma_config.active_base)
tech_db = TechnicianDatabase(pma_config.active_base)
ima_config = IMAConfig()

IMA_DB_PATH = os.path.join(ima_config.active_base, "IMA.db")
ima_db = IMADatabase(IMA_DB_PATH)
try:
    ima_db.sync_machines_with_admin_hierarchy()
except Exception:
    pass

# Centralized User & Auth Manager (OWNER, ADMIN, TECHNICIAN, USER)
user_mgr = UserManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)
exam_mgr = ExamManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)
from web_portal.utils.pdf_card_generator import generate_technician_card_pdf

# EBM & Passation Managers (Owner Modules)
ebm_mgr = EBMManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)
passation_mgr = PassationManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)

# Document Management (all roles — admin can manage, all can view)
doc_mgr = DocumentManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)

# Checklist & PPE Manager (SQLite + Versioning)
checklist_mgr = ChecklistManager(
    db_path=IMA_DB_PATH,
    storage_dir=pma_config.dirs.get('ppe', os.path.join(pma_config.active_base, 'PPE_Templates'))
)

# Attendance, Leaves & Missing Badge Manager (SQLite)
attendance_mgr = AttendanceManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)

# Organizational Chart & Structure Manager (SQLite)
org_mgr = OrgChartManager(db_path=IMA_DB_PATH, data_dir=pma_config.active_base)

# Manual Preventive Documents Manager (Scans, Photos, PDFs & Validations)
from core.preventive_doc_manager import PreventiveDocManager
prev_doc_mgr = PreventiveDocManager(
    db_path=IMA_DB_PATH,
    storage_dir=os.path.join(pma_config.active_base, "documents", "preventive_uploads")
)

# Manager Action Plan workbook path
MANAGER_PLAN_PATH = os.path.join(pma_config.active_base, "manager_plan_performance.xlsx")

# ── PMA DataEngine cache ──────────────────────────────────────────────────────
_DE_CACHE  = None
_DE_PATHS  = []
_DE_MTIMES = {}

def get_pma_engine(force=False):
    global _DE_CACHE, _DE_PATHS, _DE_MTIMES
    paths = pma_config.get_all_excel_paths()

    if not paths:
        if not _DE_CACHE:
            _DE_CACHE = DataEngine()
        return _DE_CACHE

    current_mtimes = {}
    for p in paths:
        try:
            current_mtimes[p] = os.path.getmtime(p)
        except Exception:
            current_mtimes[p] = 0.0

    needs_reload = force or (paths != _DE_PATHS) or (current_mtimes != _DE_MTIMES)

    if needs_reload:
        logger.info(f"Loading {len(paths)} PMA Excel file(s): {[os.path.basename(p) for p in paths]}")
        try:
            _DE_CACHE = DataEngine()
            _DE_CACHE.load_excel(paths if len(paths) > 1 else paths[0])
            _DE_PATHS  = paths
            _DE_MTIMES = current_mtimes
            try:
                sync_pma_machines_to_ima(_DE_CACHE.current_df)
            except Exception as e:
                logger.warning(f"Could not auto-sync machines: {e}")
        except Exception as e:
            logger.error(f"PMA engine error: {e}")
            if not _DE_CACHE:
                _DE_CACHE = DataEngine()

    return _DE_CACHE

def invalidate_pma_cache():
    global _DE_CACHE, _DE_PATHS, _DE_MTIMES
    _DE_CACHE  = None
    _DE_PATHS  = []
    _DE_MTIMES = {}

def sync_pma_machines_to_ima(df=None):
    """
    Synchronizes all unique machines from the active Preventive Calendar (PMA)
    into the Curative Maintenance (IMA) database so they immediately appear
    in intervention forms, machine lists, and analytics.
    """
    try:
        machine_map = {}

        # 1. Direct DataEngine DataFrame inspection (most accurate, 100% matches Preventive Calendar)
        try:
            target_df = df
            if target_df is None or (hasattr(target_df, 'empty') and target_df.empty):
                eng = get_pma_engine()
                target_df = eng.current_df

            if target_df is not None and not target_df.empty:
                col_equip = 'Equipment' if 'Equipment' in target_df.columns else ('equipment' if 'equipment' in target_df.columns else None)
                if col_equip:
                    for _, r in target_df.iterrows():
                        mid = str(r.get(col_equip, '')).strip()
                        if not mid or mid.lower() in ['nan', 'none', '']:
                            continue
                        mname = str(r.get('Machine_Name', mid)).strip()
                        grp = str(r.get('Sheet', 'Général')).strip()
                        machine_map[mid] = {
                            "machine_id": mid,
                            "machine_name": mname if mname and mname.lower() != 'nan' else mid,
                            "group_name": grp if grp and grp.lower() != 'nan' else "Général",
                            "location": "",
                            "description": ""
                        }
        except Exception as e:
            logger.warning(f"sync_pma: DataEngine parse step error: {e}")

        # 2. Check uploaded Excel schedule files via CalendrierReader to catch any additional machines
        try:
            from ima.excel_reader import CalendrierReader
            reader = CalendrierReader()
            paths = pma_config.get_all_excel_paths()

            for p in paths:
                try:
                    c_df = reader.read_calendrier(p)
                    if not c_df.empty:
                        for _, r in c_df.iterrows():
                            mid = str(r.get('ID Machine', '')).strip()
                            mname = str(r.get('Nom Machine', mid)).strip()
                            grp = str(r.get('Groupe', '')).strip()
                            if mid and mid.lower() not in ['nan', 'none', '']:
                                if mid not in machine_map:
                                    machine_map[mid] = {
                                        "machine_id": mid,
                                        "machine_name": mname if mname and mname.lower() != 'nan' else mid,
                                        "group_name": grp if grp and grp.lower() != 'nan' else "Général",
                                        "location": "",
                                        "description": ""
                                    }
                except Exception as ex:
                    logger.warning(f"sync_pma: CalendrierReader on {p} warning: {ex}")
        except Exception as e:
            logger.warning(f"sync_pma: CalendrierReader step error: {e}")

        if machine_map:
            c = ima_db.upsert_machines(list(machine_map.values()))
            enrich_machines_hierarchy_and_sap(machine_map)
            logger.info(f"sync_pma: successfully synced {c} machines to IMA database")
            return c
        return 0
    except Exception as e:
        logger.error(f"sync_pma: FATAL ERROR: {e}")
        return 0

def enrich_machines_hierarchy_and_sap(machine_map=None):
    """Populates SAP links and synchronizes machines strictly with Admin hierarchy_groups rules."""
    try:
        ima_db.sync_machines_with_admin_hierarchy()
        if isinstance(machine_map, dict):
            for mid, info in machine_map.items():
                sap_val = info.get("sap_code")
                if sap_val:
                    ima_db.link_machine_sap(mid, sap_val)
    except Exception as e:
        logger.warning(f"enrich_machines_hierarchy_and_sap warning: {e}")

def sync_sap_from_excels(specific_path: Optional[str] = None, require_explicit_header: bool = True) -> tuple[int, int]:
    """
    Scans Excel files (dedicated SAP uploads, schedule files, and document Excel files),
    extracts SAP codes/designations without duplicates, and links them to matching equipment.
    Returns (codes_synced_count, linked_machines_count).
    """
    from ima.excel_reader import CalendrierReader
    reader = CalendrierReader()
    sap_dir = os.path.join(pma_config.active_base, "sap_excels")
    os.makedirs(sap_dir, exist_ok=True)

    candidate_paths = []
    if specific_path and os.path.isfile(specific_path):
        candidate_paths.append((specific_path, require_explicit_header))
    else:
        for fn in sorted(os.listdir(sap_dir)):
            if fn.lower().endswith((".xlsx", ".xlsm", ".xls")) and not fn.startswith("~$"):
                candidate_paths.append((os.path.join(sap_dir, fn), False))
        for fp in pma_config.get_all_excel_paths():
            if os.path.isfile(fp):
                candidate_paths.append((fp, True))
        try:
            for doc in doc_mgr.get_all_documents(active_only=False):
                if str(doc.get("file_type", "")).lower() in ("xlsx", "xlsm", "xls"):
                    abs_p = doc_mgr.get_abs_path(doc["id"])
                    if abs_p and os.path.isfile(abs_p):
                        candidate_paths.append((abs_p, True))
        except Exception:
            pass

    all_codes = []
    seen = set()
    synced_sources = set()
    for fp, req_hdr in candidate_paths:
        try:
            extracted = reader.read_sap_data(fp, require_explicit_header=req_hdr)
            if extracted:
                synced_sources.add(os.path.basename(fp))
            for item in extracted:
                c = str(item.get("code") or "").strip()
                if not c or c.upper() in seen:
                    continue
                seen.add(c.upper())
                all_codes.append(item)
        except Exception as e:
            logger.warning(f"[SAP Sync] Failed scanning {fp}: {e}")

    linked = 0
    if all_codes:
        # Remove stale rows from replaced source files (e.g. legacy SAP TN10 / Feuil2 entries) before upserting
        for src_name in synced_sources:
            ima_db.clear_sap_codes(source_file=src_name)
        ima_db.upsert_sap_codes(all_codes)
        # Also match by normalized machine_id / description against DB machines
        db_machs = ima_db.get_all_machines()
        mach_ids_up = {str(m["machine_id"]).strip().upper(): m["machine_id"] for m in db_machs if m.get("machine_id")}
        for item in all_codes:
            mid_raw = str(item.get("machine_id") or "").strip().upper()
            if mid_raw and mid_raw in mach_ids_up:
                ima_db.link_machine_sap(mach_ids_up[mid_raw], item["code"])
                linked += 1
        logger.info(f"[SAP Sync] Synced {len(all_codes)} unique SAP entries, linked {linked} machine(s).")
    return len(all_codes), linked

def resolve_request_hierarchy(req_args=None, pma_engine=None):
    """Resolves 4-level hierarchy state (Project -> Type of Machine -> Groups -> Equipment) from request args."""
    args = req_args if req_args is not None else request.args
    records = build_hierarchy_records(ima_db, pma_engine=pma_engine, active_base=pma_config.active_base)

    def _get_list_both(plural_k, singular_k):
        raw = []
        if hasattr(args, 'getlist'):
            raw.extend(args.getlist(plural_k))
            raw.extend(args.getlist(singular_k))
        else:
            if args.get(plural_k):
                raw.append(args.get(plural_k))
            if args.get(singular_k):
                raw.append(args.get(singular_k))
        return [v for v in parse_multi_param(raw) if str(v).strip() not in ('All', 'Tous', 'ALL')]

    sel_p = _get_list_both('projects', 'project')
    sel_t = _get_list_both('machine_types', 'machine_type')
    sel_g = _get_list_both('groups', 'group')
    sel_e = _get_list_both('equipments', 'equipment')
    # Backward compatibility with legacy single 'sheet' / 'machine' query params when multi params are absent
    if not sel_g and hasattr(args, 'get'):
        leg_g = args.get('sheet')
        if leg_g and str(leg_g).strip() not in ('', 'All', 'Tous'):
            sel_g = [str(leg_g).strip()]
    if not sel_e and hasattr(args, 'get'):
        leg_m = args.get('machine')
        if leg_m and str(leg_m).strip() not in ('', 'All', 'Tous'):
            sel_e = [str(leg_m).strip()]
    return resolve_hierarchy_selection(
        records,
        selected_projects=sel_p,
        selected_types=sel_t,
        selected_groups=sel_g,
        selected_equipments=sel_e,
    )

# (Machine sync happens on-demand per request, not at startup)


def replace_pma_machines_to_ima(df=None) -> tuple[int, int]:
    """Destructive sync: replaces the machine list to exactly match the active Excel.

    Machines in the new Excel   → kept / added / updated.
    Machines NOT in new Excel   → deleted from the machines table.
    Interventions               → NEVER touched, always preserved.

    Uses the same Excel-reading logic as sync_pma_machines_to_ima() but calls
    ima_db.replace_machines() instead of ima_db.upsert_machines().

    Safety: if the Excel yields zero machines (parse error / empty file) the
    function falls back to the additive sync and returns (0, 0) to avoid a wipe.

    Returns:
        (upserted_count, deleted_count)
    """
    try:
        machine_map = {}

        # 1. Direct DataEngine DataFrame inspection (most accurate)
        try:
            target_df = df
            if target_df is None or (hasattr(target_df, 'empty') and target_df.empty):
                eng = get_pma_engine()
                target_df = eng.current_df

            if target_df is not None and not target_df.empty:
                col_equip = ('Equipment' if 'Equipment' in target_df.columns
                             else ('equipment' if 'equipment' in target_df.columns else None))
                if col_equip:
                    for _, r in target_df.iterrows():
                        mid = str(r.get(col_equip, '')).strip()
                        if not mid or mid.lower() in ['nan', 'none', '']:
                            continue
                        mname = str(r.get('Machine_Name', mid)).strip()
                        grp   = str(r.get('Sheet', 'Général')).strip()
                        sap_c = str(r.get('SAP', r.get('sap_code', '')) or '').strip()
                        if sap_c.lower() in ('nan', 'none'):
                            sap_c = ''
                        machine_map[mid] = {
                            "machine_id":   mid,
                            "machine_name": mname if mname and mname.lower() != 'nan' else mid,
                            "group_name":   grp   if grp   and grp.lower()   != 'nan' else "Général",
                            "location":     "",
                            "description":  "",
                            "sap_code":     sap_c
                        }
        except Exception as e:
            logger.warning(f"replace_pma: DataEngine parse step error: {e}")

        # 2. Also read via CalendrierReader to catch additional machines
        try:
            from ima.excel_reader import CalendrierReader
            reader = CalendrierReader()
            paths  = pma_config.get_all_excel_paths()
            for p in paths:
                try:
                    c_df = reader.read_calendrier(p)
                    if not c_df.empty:
                        for _, r in c_df.iterrows():
                            mid   = str(r.get('ID Machine', '')).strip()
                            mname = str(r.get('Nom Machine', mid)).strip()
                            grp   = str(r.get('Groupe', '')).strip()
                            sap_c = str(r.get('SAP', '') or '').strip()
                            if sap_c.lower() in ('nan', 'none'):
                                sap_c = ''
                            if mid and mid.lower() not in ['nan', 'none', '']:
                                if mid not in machine_map:
                                    machine_map[mid] = {
                                        "machine_id":   mid,
                                        "machine_name": mname if mname and mname.lower() != 'nan' else mid,
                                        "group_name":   grp   if grp   and grp.lower()   != 'nan' else "Général",
                                        "location":     "",
                                        "description":  "",
                                        "sap_code":     sap_c
                                    }
                                elif sap_c and not machine_map[mid].get('sap_code'):
                                    machine_map[mid]['sap_code'] = sap_c
                except Exception as ex:
                    logger.warning(f"replace_pma: CalendrierReader on {p} warning: {ex}")
        except Exception as e:
            logger.warning(f"replace_pma: CalendrierReader step error: {e}")

        if not machine_map:
            # Yield gracefully — no machines parsed means we do NOT wipe the list
            logger.warning("replace_pma: zero machines found in Excel — skipping destructive sync to protect existing data")
            return (0, 0)

        enrich_machines_hierarchy_and_sap(machine_map)
        upserted, deleted = ima_db.replace_machines(list(machine_map.values()))
        sync_sap_from_excels()
        logger.info(f"replace_pma: {upserted} machines kept/updated, {deleted} machines removed from Parc Machines")
        return (upserted, deleted)

    except Exception as e:
        logger.error(f"replace_pma: FATAL ERROR: {e}")
        return (0, 0)



# ── Diagnostic endpoint (public, read-only) ────────────────────────────────
@app.route('/diag')
def diagnostic():
    import json as _json
    try:
        app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        active_base = pma_config.active_base
        app_data_dir = os.path.join(app_root, 'data')
        excel_paths = pma_config.get_all_excel_paths()
        machine_count = len(ima_db.get_all_machines())
        last_excel = pma_config.get_last_excel_path()

        # List files in active_base and app data dir
        def list_files(d):
            try:
                return sorted(os.listdir(d)) if os.path.isdir(d) else ['(not a directory)']
            except Exception as ex:
                return [f'ERROR: {ex}']

        info = {
            'app_root': app_root,
            'active_base': active_base,
            'app_data_dir': app_data_dir,
            'SEBN_DATA_DIR_env': os.environ.get('SEBN_DATA_DIR', '(not set)'),
            'IMA_DB_PATH': IMA_DB_PATH,
            'db_exists': os.path.isfile(IMA_DB_PATH),
            'last_excel_txt': last_excel,
            'excel_paths_found': excel_paths,
            'machine_count_in_db': machine_count,
            'active_base_files': list_files(active_base),
            'app_data_files': list_files(app_data_dir),
            'schedules_dir_files': list_files(os.path.join(active_base, 'Schedules')),
        }
        html = '<html><head><title>Diagnostic</title></head><body>'
        html += '<h2>SEBN-TN Diagnostic</h2><pre style="background:#eee;padding:20px;font-size:14px;">'
        html += _json.dumps(info, indent=2, ensure_ascii=False)
        html += '</pre></body></html>'
        return html, 200
    except Exception as ex:
        return f'<pre>DIAG ERROR: {ex}</pre>', 500

# ── Force sync endpoint (public, safe — read+write only) ─────────────────────
@app.route('/sync')
def force_sync():
    import json as _json
    try:
        log_lines = []

        # Directly look for the bundled Excel file relative to app.py
        app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bundled_excel = os.path.join(app_root, 'data', 'current_schedule.xlsx')
        log_lines.append(f"App root: {app_root}")
        log_lines.append(f"Bundled Excel path: {bundled_excel}")
        log_lines.append(f"Bundled Excel exists: {os.path.isfile(bundled_excel)}")
        log_lines.append(f"active_base: {pma_config.active_base}")
        log_lines.append(f"IMA_DB_PATH: {IMA_DB_PATH}")
        log_lines.append(f"SEBN_DATA_DIR env: {os.environ.get('SEBN_DATA_DIR', '(not set)')}")

        machines_before = len(ima_db.get_all_machines())
        log_lines.append(f"Machines in DB before sync: {machines_before}")

        # Gather all Excel paths
        paths = pma_config.get_all_excel_paths()
        if os.path.isfile(bundled_excel) and bundled_excel not in paths:
            paths.append(bundled_excel)
        log_lines.append(f"Excel paths to try: {paths}")

        total = 0
        from ima.excel_reader import CalendrierReader
        reader = CalendrierReader()
        for p in paths:
            try:
                cdf = reader.read_calendrier(p)
                log_lines.append(f"  {os.path.basename(p)}: {len(cdf)} machines extracted")
                if not cdf.empty:
                    mlist = []
                    for _, r in cdf.iterrows():
                        mid = str(r.get('ID Machine', '')).strip()
                        mname = str(r.get('Nom Machine', mid)).strip()
                        grp = str(r.get('Groupe', '')).strip()
                        if mid and mid.lower() not in ['nan', 'none', '']:
                            mlist.append({
                                'machine_id': mid,
                                'machine_name': mname if mname and mname.lower() != 'nan' else mid,
                                'group_name': grp if grp and grp.lower() != 'nan' else 'Général',
                                'location': '', 'description': ''
                            })
                    if mlist:
                        c = ima_db.upsert_machines(mlist)
                        total += c
                        log_lines.append(f"  Synced {c} machines from {os.path.basename(p)}")
            except Exception as pe:
                log_lines.append(f"  ERROR reading {p}: {pe}")

        machines_after = len(ima_db.get_all_machines())
        log_lines.append(f"Machines in DB after sync: {machines_after}")

        color = '#d4edda' if machines_after > 0 else '#f8d7da'
        status = f"✅ SUCCESS: {machines_after} machines synced!" if machines_after > 0 else "❌ FAILED: 0 machines"
        html = f'<html><head><title>Force Sync</title></head><body style="font-family:sans-serif;padding:30px;">'
        html += f'<h2>{status}</h2>'
        html += f'<div style="background:{color};padding:15px;border-radius:8px;margin-bottom:20px;">'
        html += f'<strong>Synced {machines_after} machines total</strong>'
        html += f'</div>'
        html += f'<pre style="background:#eee;padding:20px;font-size:13px;">' + '\n'.join(log_lines) + '</pre>'
        html += f'<br><a href="/interventions/new" style="padding:10px 20px;background:#28a745;color:white;text-decoration:none;border-radius:5px;">→ Open Intervention Form</a>'
        html += '</body></html>'
        return html, 200
    except Exception as ex:
        return f'<pre>SYNC ERROR: {ex}</pre>', 500

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "localhost"

def calc_downtime(start_iso, end_iso):
    if not start_iso or not end_iso:
        return 0.0
    try:
        fmt = '%Y-%m-%dT%H:%M'
        start = datetime.datetime.strptime(start_iso[:16], fmt) if len(start_iso) >= 16 else datetime.datetime.fromisoformat(start_iso)
        end   = datetime.datetime.strptime(end_iso[:16], fmt)   if len(end_iso)   >= 16 else datetime.datetime.fromisoformat(end_iso)
        return max(0.0, (end - start).total_seconds() / 60.0)
    except Exception:
        return 0.0

# ── Session helpers ───────────────────────────────────────────────────────────
def completed_ppes():
    return set(session.get('completed_ppes', []))

def mark_ppe_done(sheet, raw_idx):
    ppes = session.get('completed_ppes', [])
    k = f"{sheet}_{raw_idx}"
    if k not in ppes:
        ppes.append(k)
        session['completed_ppes'] = ppes

def ppe_is_done(sheet, raw_idx):
    return f"{sheet}_{raw_idx}" in completed_ppes()

# ── Context processor ─────────────────────────────────────────────────────────
@app.context_processor
def inject_user():
    r = str(session.get('role', '')).upper().strip()
    is_adm = r in ('OWNER', 'ADMIN', 'ADMINISTRATEUR', 'PROPRIETAIRE', 'PROPRIÉTAIRE')
    is_own = r in ('OWNER', 'PROPRIETAIRE', 'PROPRIÉTAIRE')
    just_logged_in = bool(session.pop('just_logged_in', False))
    return {
        'user':      session.get('user'),
        'role':      session.get('role'),
        'name':      session.get('name'),
        'matricule': session.get('matricule'),
        'shift':     session.get('shift', ''),
        'is_admin':  is_adm,
        'is_owner':  is_own,
        'auth_token': session.get('auth_token', ''),
        'just_logged_in': just_logged_in,
    }

# ── Before request: Inactivity Timeout, Revocation & Session Check ────────────
@app.before_request
def enforce_session_security():
    if 'user' in session:
        tok = session.get('auth_token', '')
        # 0. Strict server-side revocation check (prevents replay / Back-button after logout)
        if not tok or ima_db.is_auth_token_revoked(tok):
            session.clear()
            if request.path.startswith('/api/') or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'authenticated': False, 'error': 'Session revoked', 'redirect': url_for('login')}), 401
            return redirect(url_for('login'))

        now = time.time()
        last_active = session.get('last_active')
        # 1. 60-minute idle expiration
        if last_active and (now - last_active > 3600):
            user = session.get('name', 'Unknown')
            logger.info(f"AUTH IDLE TIMEOUT: user={user}")
            ima_db.revoke_auth_token(tok)
            session.clear()
            if request.path.startswith('/api/') or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'authenticated': False, 'error': 'Session expired', 'redirect': url_for('login')}), 401
            flash("Session expirée par inactivité. Veuillez vous reconnecter.", "warning")
            return redirect(url_for('login'))

        # 2. Invalidate admin sessions if password was reset after session creation
        if session.get('role') in ('ADMIN', 'admin'):
            login_time = session.get('login_time', 0)
            if not owner_security.is_admin_session_valid(login_time):
                user = session.get('user', 'admin')
                logger.info(f"AUTH REVOCATION: Admin session revoked due to password reset (user={user})")
                ima_db.revoke_auth_token(tok)
                session.clear()
                if request.path.startswith('/api/') or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return jsonify({'authenticated': False, 'error': 'Admin session revoked', 'redirect': url_for('login')}), 401
                flash("Votre session administrateur a été invalidée suite à une réinitialisation du mot de passe.", "warning")
                return redirect(url_for('login'))

        session['last_active'] = now

# ── Security + no-cache headers for all responses ────────────────────────────
@app.after_request
def add_security_headers(response):
    response.headers['Cache-Control']          = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma']                 = 'no-cache'
    response.headers['Expires']                = '0'
    response.headers['Vary']                   = '*'
    response.headers['X-Frame-Options']        = 'SAMEORIGIN'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

# ── Auth decorators ───────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user' not in session or not session.get('auth_token'):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized', 'redirect': url_for('login')}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def owner_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user' not in session or not session.get('auth_token'):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized', 'redirect': url_for('login')}), 401
            return redirect(url_for('login'))
        r = str(session.get('role', '')).upper().strip()
        if r not in ('OWNER', 'PROPRIETAIRE', 'PROPRIÉTAIRE'):
            flash("Accès réservé exclusivement au Propriétaire (Owner).", "danger")
            return render_template('403.html'), 403
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wants_json = (
            request.path.startswith('/api/')
            or request.is_json
            or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or 'application/json' in request.headers.get('Accept', '')
        )
        if 'user' not in session or not session.get('auth_token'):
            if wants_json:
                return jsonify({'success': False, 'error': 'Unauthorized', 'redirect': url_for('login')}), 401
            return redirect(url_for('login'))
        r = str(session.get('role', '')).upper().strip()
        if r not in ('OWNER', 'ADMIN', 'ADMINISTRATEUR', 'PROPRIETAIRE', 'PROPRIÉTAIRE'):
            if wants_json:
                return jsonify({'success': False, 'error': 'Forbidden', 'message': 'Accès refusé : Droits Administrateur requis.'}), 403
            flash("Accès refusé : Droits Administrateur requis.", "danger")
            return render_template('403.html'), 403
        return f(*args, **kwargs)
    return decorated_function

# =============================================================
# AUTH ROUTES — ONE LOGIN FOR EVERYONE (OWNER / ADMIN / TECH / USER)
# =============================================================

@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user' in session and session.get('auth_token'):
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')

        if not username or not password:
            flash("Veuillez renseigner le nom d'utilisateur et le mot de passe.", "danger")
            return render_template('login.html')

        user = user_mgr.authenticate(username, password)
        if user:
            session.clear()
            session.permanent       = False      # Expire on browser close
            session['user_id']      = user['id']
            session['user']         = user['username']
            session['username']     = user['username']
            session['role']         = user['role']
            session['name']         = user['name']
            session['matricule']    = user.get('matricule') or user['username']
            session['shift']        = user.get('shift') or 'A'
            session['auth_token']   = uuid.uuid4().hex
            session['login_time']   = time.time()
            session['last_active']  = time.time()
            session['just_logged_in'] = True

            if user['role'] == 'TECHNICIAN':
                pma_config.set_last_tech(user['name'], user.get('matricule') or '')

            logger.info(f"AUTH LOGIN SUCCESS ({user['role']}): {user['username']} - {user['name']}")

            if user['role'] in ('OWNER', 'ADMIN'):
                return redirect(url_for('dashboard'))
            elif user['role'] == 'TECHNICIAN':
                return redirect(url_for('pma_dashboard'))
            else:
                return redirect(url_for('dashboard'))

        # Fallback admin check for legacy/config consistency
        creds     = pma_config.get_admin_credentials()
        ima_creds = ima_config.get_admin_credentials()

        if (username == creds.get('username') and password == creds.get('password')) or \
           (username == ima_creds.get('username') and password == ima_creds.get('password')):
            session.clear()
            session.permanent       = False      # Expire on browser close
            session['user_id']      = 1
            session['user']         = username
            session['username']     = username
            session['role']         = 'ADMIN'
            session['name']         = "Administrateur SEBN-TN"
            session['matricule']    = "ADMIN"
            session['shift']        = 'ALL'
            session['auth_token']   = uuid.uuid4().hex
            session['login_time']   = time.time()
            session['last_active']  = time.time()
            session['just_logged_in'] = True
            logger.info(f"AUTH LOGIN SUCCESS (Fallback Admin): {username}")
            return redirect(url_for('dashboard'))

        flash("Nom d'utilisateur ou mot de passe incorrect.", "danger")

    return render_template('login.html')

@app.route('/logout', methods=['GET', 'POST'])
def logout():
    user = session.get('name', 'Unknown')
    tok  = session.get('auth_token', '')
    reason = request.args.get('reason', '').strip()
    if tok:
        ima_db.revoke_auth_token(tok)
    logger.info(f"AUTH LOGOUT: {user} (reason={reason or 'manual'})")
    session.clear()
    if request.method == 'POST' and (request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest'):
        resp = make_response(jsonify({'success': True, 'logged_out': True, 'redirect': url_for('login', logged_out=1)}))
    else:
        kw = {'expired': 1} if reason == 'closed' else {'logged_out': 1}
        resp = make_response(redirect(url_for('login', **kw)))
    resp.delete_cookie(
        app.session_interface.get_cookie_name(app),
        path='/',
        samesite='Lax'
    )
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    resp.headers['Clear-Site-Data'] = '"cookies", "storage"'
    return resp

@app.route('/api/auth/status')
def api_auth_status():
    tok = session.get('auth_token', '')
    if 'user' not in session or not tok or ima_db.is_auth_token_revoked(tok):
        session.clear()
        resp = make_response(jsonify({'authenticated': False, 'redirect': url_for('login', logged_out=1)}), 401)
        resp.delete_cookie(app.session_interface.get_cookie_name(app), path='/', samesite='Lax')
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return resp
    resp = make_response(jsonify({'authenticated': True, 'user': session.get('user'), 'role': session.get('role')}))
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp

# =============================================================
# OWNER-ONLY ADMIN RECOVERY ROUTES
# =============================================================

@app.route('/recovery', methods=['GET'])
def recovery():
    return render_template('recovery.html')

@app.route('/recovery/verify', methods=['POST'])
def recovery_verify():
    client_ip = request.remote_addr or '127.0.0.1'

    # Rate limiting on recovery attempts (max 5 attempts per 15 min)
    is_limited, rem_sec = owner_security.rate_limiter.is_rate_limited(
        client_ip, 'owner_recovery', max_attempts=5, window_seconds=900, lockout_seconds=900
    )
    if is_limited:
        rem_min = (rem_sec // 60) + 1
        owner_security.log_security_event("RATE_LIMIT_TRIGGERED", "OWNER_RECOVERY", client_ip, f"Recovery locked for {rem_min} min")
        flash(f"Trop de tentatives infructueuses. Accès temporairement bloqué pendant {rem_min} minute(s).", "danger")
        return redirect(url_for('recovery'))

    owner_user = request.form.get('owner_username', '').strip()
    owner_pass = request.form.get('owner_password', '')

    if not owner_user or not owner_pass:
        flash("Veuillez renseigner le nom d'utilisateur et le mot de passe Propriétaire.", "danger")
        return redirect(url_for('recovery'))

    if owner_security.verify_owner_login(owner_user, owner_pass):
        owner_security.rate_limiter.reset(client_ip, 'owner_recovery')
        owner_security.log_security_event("OWNER_LOGIN_SUCCESS", owner_user, client_ip, "Owner authenticated successfully for admin recovery")
        
        # Generate single-use, 10-minute reset token
        token = owner_security.generate_reset_token(ttl_seconds=600)
        session['owner_recovery_token'] = token
        return redirect(url_for('recovery_reset', token=token))
    else:
        owner_security.rate_limiter.record_attempt(client_ip, 'owner_recovery')
        owner_security.log_security_event("OWNER_LOGIN_FAILED", owner_user or "UNKNOWN", client_ip, "Failed owner recovery authentication attempt")
        flash("Identifiants Propriétaire incorrects.", "danger")
        return redirect(url_for('recovery'))

@app.route('/recovery/reset', methods=['GET', 'POST'])
def recovery_reset():
    client_ip = request.remote_addr or '127.0.0.1'
    token = request.args.get('token') or request.form.get('token') or session.get('owner_recovery_token', '')

    if not token or not owner_security.is_reset_token_valid(token):
        flash("Jeton d'autorisation expiré ou invalide. Veuillez recommencer l'authentification Propriétaire.", "danger")
        return redirect(url_for('recovery'))

    if request.method == 'POST':
        new_password = request.form.get('new_password', '').strip()
        confirm_password = request.form.get('confirm_password', '').strip()

        if not new_password or not confirm_password:
            flash("Veuillez remplir tous les champs.", "danger")
            return render_template('recovery_reset.html', token=token)

        if new_password != confirm_password:
            flash("Les deux mots de passe ne correspondent pas.", "danger")
            return render_template('recovery_reset.html', token=token)

        if len(new_password) < 6:
            flash("Le mot de passe Administrateur doit contenir au moins 6 caractères.", "danger")
            return render_template('recovery_reset.html', token=token)

        try:
            # Update admin credentials in PMA & IMA configs
            pma_config.save_json(os.path.join(pma_config.active_base, "admin_config.json"), {"username": "admin", "password": new_password})
            ima_config.set_admin_credentials("admin", new_password)

            # Invalidate all active admin sessions across all browsers
            owner_security.invalidate_all_admin_sessions()

            # Invalidate the one-time reset token and clear recovery session
            owner_security.consume_reset_token(token)
            session.clear()

            owner_security.log_security_event("ADMIN_PASSWORD_RESET_BY_OWNER", "OWNER", client_ip, "Admin password reset successfully by Owner")
            flash("Le mot de passe Administrateur a été réinitialisé avec succès. Toutes les anciennes sessions ont été révoquées.", "success")
            return redirect(url_for('login'))
        except Exception as e:
            logger.error(f"Error resetting admin password: {e}")
            flash("Erreur lors de la réinitialisation du mot de passe.", "danger")
            return render_template('recovery_reset.html', token=token)

    return render_template('recovery_reset.html', token=token)

@app.route('/access-denied')
def access_denied():
    return render_template('403.html'), 403

# =============================================================
# SHARED / HOME ROUTES
# =============================================================

@app.route('/')
@login_required
def index():
    role = (session.get('role') or '').upper()
    if role in ('OWNER', 'ADMIN'):
        return redirect(url_for('dashboard'))
    return redirect(url_for('pma_dashboard'))

@app.route('/api/filters/hierarchy')
@login_required
def api_filters_hierarchy():
    hier = resolve_request_hierarchy()
    return jsonify({
        "has_filter": hier.get("has_filter", False),
        "options": hier.get("options", {}),
        "selected": hier.get("selected", {}),
        "matched": {
            "groups_count": len(hier["matched"]["groups"]) if hier["matched"].get("groups") is not None else None,
            "equipments_count": len(hier["matched"]["equipments"]) if hier["matched"].get("equipments") is not None else None,
            "groups": hier["matched"].get("groups"),
            "equipments": hier["matched"].get("equipments")
        }
    })


def _notif_user_key() -> str:
    return str(session.get('user_id') or session.get('user') or 'guest')


_LAST_ELIGIBILITY_SYNC_TS = 0.0


def _maybe_sync_exam_notifications(force: bool = False):
    global _LAST_ELIGIBILITY_SYNC_TS
    now = time.time()
    if not force and (now - _LAST_ELIGIBILITY_SYNC_TS) < 300:
        return
    try:
        exam_mgr.sync_exam_notifications(ima_db)
        _LAST_ELIGIBILITY_SYNC_TS = now
    except Exception as e:
        logger.warning(f"Exam eligibility notification sync error: {e}")


@app.route('/api/notifications')
@login_required
def api_notifications():
    try:
        _maybe_sync_exam_notifications(force=False)
        data = ima_db.get_web_notifications_for_user(
            _notif_user_key(),
            limit=30,
            role=session.get('role', ''),
            user_id=session.get('user_id'),
        )
        return jsonify({"status": "success", **data})
    except Exception as e:
        logger.error(f"api_notifications error: {e}")
        return jsonify({"status": "error", "notifications": [], "unread_count": 0}), 200


@app.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
@login_required
def api_notification_mark_read(notif_id: int):
    try:
        ima_db.mark_web_notification_read(notif_id, _notif_user_key())
        data = ima_db.get_web_notifications_for_user(
            _notif_user_key(),
            limit=30,
            role=session.get('role', ''),
            user_id=session.get('user_id'),
        )
        return jsonify({"status": "success", "success": True, **data})
    except Exception as e:
        return jsonify({"status": "error", "success": False, "message": str(e)}), 500


@app.route('/api/notifications/read-all', methods=['POST'])
@login_required
def api_notifications_mark_all_read():
    try:
        ima_db.mark_all_web_notifications_read(_notif_user_key())
        return jsonify({"status": "success", "success": True, "unread_count": 0})
    except Exception as e:
        return jsonify({"status": "error", "success": False, "message": str(e)}), 500


@app.route('/dashboard')
@admin_required
def dashboard():
    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    if hier["has_filter"]:
        filtered = ima_db.get_filtered_analytics(
            allowed_groups=matched_groups,
            allowed_equipments=matched_equips
        )
        k = filtered.get('kpis', {})
        timeline_rows = filtered.get('timeline', [])
        ima_stats = {
            'stats': {
                'total': k.get('total', 0),
                'open': k.get('open', 0),
                'closed': k.get('closed', 0),
                'downtime': k.get('total_downtime', 0),
            },
            'mttr': k.get('avg_downtime', 0),
            'mtbf': k.get('mtbf_hours', 0),
            'mtbf_display': k.get('mtbf_display', 'N/A'),
            'open_interventions': k.get('open', 0),
            'closed_interventions': k.get('closed', 0),
            'total_downtime_hours': round((k.get('total_downtime', 0) or 0) / 60.0, 2),
            'total_interventions': k.get('total', 0),
            'by_machine': filtered.get('top_machines', []),
            'by_group': [],
            'by_month': [{'month': x.get('period', ''), 'count': x.get('count', 0)} for x in timeline_rows],
            'monthly_trend': timeline_rows,
            'pareto_failures': [],
            'tech_performance': [],
            'recent': filtered.get('interventions', [])[:20],
            'recent_open': [i for i in filtered.get('interventions', []) if i.get('status') == 'OPEN'][:10],
            'top_sap_equipment': filtered.get('top_sap_equipment', []),
        }
    else:
        try:
            ima_stats = ima_db.get_analytics_bundle()
        except Exception as e:
            logger.error(f"Dashboard analytics error: {e}")
            ima_stats = {}

        if 'stats' in ima_stats:
            ima_stats['open_interventions']   = ima_stats['stats']['open']
            ima_stats['closed_interventions'] = ima_stats['stats']['closed']
            ima_stats['total_downtime_hours'] = round(ima_stats['stats']['downtime'] / 60.0, 2)
            ima_stats['total_interventions']  = ima_stats['stats']['total']
        else:
            ima_stats['open_interventions']   = 0
            ima_stats['closed_interventions'] = 0
            ima_stats['total_downtime_hours'] = 0
            ima_stats['total_interventions']  = 0

    pma_engine = get_pma_engine()
    pma_stats  = pma_engine.get_stats(
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )

    return render_template('dashboard.html', ima=ima_stats, pma=pma_stats, hierarchy=hier)

@app.route('/analytics')
@admin_required
def analytics():
    date_from  = request.args.get('date_from', '')
    date_to    = request.args.get('date_to', '')
    machine_id = request.args.get('machine', 'All')
    technician = request.args.get('technician', 'All')
    status     = request.args.get('status', 'All')
    category   = request.args.get('category', 'All')

    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    data = ima_db.get_filtered_analytics(
        date_from=date_from,
        date_to=date_to,
        machine_id=machine_id,
        technician=technician,
        status=status,
        category=category,
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )
    return render_template('analytics.html', data=data, hierarchy=hier, filters={
        "date_from": date_from,
        "date_to": date_to,
        "machine": machine_id,
        "technician": technician,
        "status": status,
        "category": category
    })

@app.route('/api/analytics/ima')
@admin_required
def api_analytics_ima():
    date_from  = request.args.get('date_from', '')
    date_to    = request.args.get('date_to', '')
    machine_id = request.args.get('machine', 'All')
    technician = request.args.get('technician', 'All')
    status     = request.args.get('status', 'All')
    category   = request.args.get('category', 'All')

    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    data = ima_db.get_filtered_analytics(
        date_from=date_from,
        date_to=date_to,
        machine_id=machine_id,
        technician=technician,
        status=status,
        category=category,
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )
    return jsonify(data)

@app.route('/analytics/export')
@admin_required
def analytics_export():
    import io, csv
    date_from  = request.args.get('date_from', '')
    date_to    = request.args.get('date_to', '')
    machine_id = request.args.get('machine', 'All')
    technician = request.args.get('technician', 'All')
    status     = request.args.get('status', 'All')
    category   = request.args.get('category', 'All')

    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    data = ima_db.get_filtered_analytics(
        date_from=date_from,
        date_to=date_to,
        machine_id=machine_id,
        technician=technician,
        status=status,
        category=category,
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )
    
    output = io.StringIO()
    writer = csv.writer(output, delimiter=';')
    writer.writerow(['Code', 'Date Creation', 'Machine', 'Groupe', 'Code SAP', 'Description Panne', 'Technicien', 'Matricule', 'Debut', 'Fin', 'Duree (min)', 'Statut'])
    
    for row in data.get('interventions', []):
        writer.writerow([
            row.get('code', ''),
            row.get('start_time') or row.get('created_at', ''),
            row.get('machine_id', ''),
            row.get('group_name', ''),
            row.get('sap_code', row.get('code_asp', '')),
            row.get('fault_description', ''),
            row.get('technician_name', ''),
            row.get('technician_mat', ''),
            row.get('start_time', ''),
            row.get('end_time', ''),
            row.get('downtime_minutes', 0),
            row.get('status', '')
        ])
    
    output.seek(0)
    bytes_out = io.BytesIO(output.getvalue().encode('utf-8-sig'))
    return send_file(bytes_out, mimetype='text/csv', as_attachment=True, download_name=f'analyse_interventions_{datetime.date.today().isoformat()}.csv')

@app.route('/training')
@login_required
def training():
    # If the user is a technician, redirect to their space
    if session.get('role') == 'TECHNICIAN':
        return redirect(url_for('tech_my_exams'))
    
    # Load technicians with real progression data from the exam system
    techs = exam_mgr.get_all_technicians_with_progression()
    all_exams = exam_mgr.get_all_exams()
    
    # MVP = technician with the highest level
    level_order = exam_mgr.LEVEL_ORDER
    mvp = None
    max_idx = -1
    for t in techs:
        lvl = exam_mgr.normalize_level(t.get('technician_level'))
        idx = level_order.index(lvl) if lvl in level_order else 0
        if idx > max_idx:
            max_idx = idx
            mvp = t

    _maybe_sync_exam_notifications(force=True)
    resigned_list = user_mgr.get_resigned_technicians()
    elig_all = exam_mgr.get_technician_exam_eligibility()
    eligible_alerts = [e for e in elig_all if e["eligibility_status"] in ("ELIGIBLE", "DUE_SOON")]
    pending_followups = [f for f in exam_mgr.get_exam_followups() if f.get("status") == "PENDING"]
    return render_template(
        'training.html',
        techs=techs,
        mvp=mvp,
        all_exams=all_exams,
        resigned_count=len(resigned_list),
        eligible_alerts=eligible_alerts,
        pending_followups_count=len(pending_followups),
        exam_policy=exam_mgr.get_exam_policy(),
    )

@app.route('/training/<matricule>')
@login_required
def training_profile(matricule):
    current_role = session.get('role', '')
    profile = user_mgr.get_technician_full_profile(matricule)
    if not profile:
        legacy_p = tech_db.get_profile(matricule)
        if not legacy_p:
            flash("Technicien introuvable.", "danger")
            return redirect(url_for('training') if current_role in ('OWNER', 'ADMIN', 'admin') else url_for('tech_my_exams'))
        profile = legacy_p

    # Permission check: Technician can only view their own profile
    if current_role == 'TECHNICIAN':
        current_u = user_mgr.get_user_by_username(session.get('username'))
        if not current_u or str(profile.get('matricule', '')).strip().lower() != str(current_u.get('matricule', '')).strip().lower():
            flash("Accès non autorisé : vous ne pouvez consulter que votre propre fiche.", "danger")
            return redirect(url_for('tech_my_exams'))

    is_admin_or_owner = current_role in ('OWNER', 'ADMIN', 'admin')
    zones = user_mgr.get_available_zones()
    return render_template('training_profile.html', profile=profile, is_admin_or_owner=is_admin_or_owner, zones=zones, today=datetime.date.today().isoformat())


@app.route('/technician/profile/<int:user_id>')
@app.route('/training/profile/<int:user_id>')
@login_required
def technician_profile_view(user_id: int):
    current_role = session.get('role', '')
    profile = user_mgr.get_technician_full_profile(user_id)
    if not profile:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('training') if current_role in ('OWNER', 'ADMIN', 'admin') else url_for('tech_my_exams'))

    # Permission check: Technician can only view their own profile
    if current_role == 'TECHNICIAN':
        current_u = user_mgr.get_user_by_username(session.get('username'))
        if not current_u or current_u.get('id') != user_id:
            flash("Accès non autorisé : vous ne pouvez consulter que votre propre fiche.", "danger")
            return redirect(url_for('technician_my_profile'))

    is_admin_or_owner = current_role in ('OWNER', 'ADMIN', 'admin')
    zones = user_mgr.get_available_zones()
    return render_template('training_profile.html', profile=profile, is_admin_or_owner=is_admin_or_owner, zones=zones, today=datetime.date.today().isoformat())


@app.route('/technician/my-profile')
@app.route('/my-profile')
@login_required
def technician_my_profile():
    current_u = user_mgr.get_user_by_username(session.get('username'))
    if not current_u:
        flash("Compte utilisateur introuvable.", "danger")
        return redirect(url_for('logout'))
    return redirect(url_for('technician_profile_view', user_id=current_u['id']))


@app.route('/technician/profile/<int:user_id>/update', methods=['POST'])
@app.route('/training/<matricule>/update-profile', methods=['POST'])
@admin_required
def technician_profile_update(user_id: int = None, matricule: str = None):
    # Resolve target user id
    target_user_id = user_id
    if target_user_id is None and matricule:
        u = user_mgr.get_technician_full_profile(matricule)
        if u:
            target_user_id = u['id']

    if not target_user_id:
        flash("Utilisateur introuvable.", "danger")
        return redirect(url_for('training'))

    name = request.form.get('name', '').strip()
    new_matricule = request.form.get('matricule', '').strip()
    phone = request.form.get('phone', '').strip()
    address = request.form.get('address', '').strip()
    hire_date = request.form.get('hire_date', '').strip()
    shift = request.form.get('shift', 'A').strip().upper()
    zone = request.form.get('zone', '').strip()
    technician_level = request.form.get('technician_level', 'Level 0').strip()
    education_level = request.form.get('education_level', '').strip()
    diploma = request.form.get('diploma', '').strip()

    photo_filename = None
    file = request.files.get('photo_file')
    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext in ('.png', '.jpg', '.jpeg'):
            safe_mat = (new_matricule or f"user_{target_user_id}").replace("/", "_").replace("\\", "_").strip()
            photo_dir = os.path.join(pma_config.active_base, "Technicians", "photos")
            os.makedirs(photo_dir, exist_ok=True)
            photo_filename = f"photo_{safe_mat}_{int(time.time())}{ext}"
            photo_path = os.path.join(photo_dir, photo_filename)
            file.save(photo_path)
        else:
            flash("Format photo non supporté (PNG, JPG uniquement).", "warning")

    ok, msg, updated_p = user_mgr.update_technician_profile(
        user_id=target_user_id,
        phone=phone,
        address=address,
        education_level=education_level,
        diploma=diploma,
        hire_date=hire_date,
        shift=shift,
        name=name,
        matricule=new_matricule,
        technician_level=technician_level,
        photo=photo_filename,
        zone=zone
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('technician_profile_view', user_id=target_user_id))

@app.route('/training/import', methods=['POST'])
@admin_required
def training_import():
    file = request.files.get('excel_file')
    if file and file.filename:
        path = os.path.join(pma_config.dirs["archives"], "temp_import.xlsx")
        file.save(path)
        ok, msg = tech_db.import_from_excel(path)
        flash(msg, "success" if ok else "danger")
    return redirect(url_for('training'))

@app.route('/training/<matricule>/validate-level', methods=['POST'])
@admin_required
def validate_level(matricule):
    level   = request.form.get('level')
    date    = request.form.get('date', datetime.date.today().isoformat())
    profile = tech_db.get_profile(matricule)
    if profile and level:
        profile['exams'].append({
            "name":       f"Validation {level}",
            "type":       "Validation",
            "exam_level": level,
            "date":       date,
            "year":       int(date[:4]) if date else datetime.datetime.now().year
        })
        tech_db.update_tech(profile)
        flash(f"Niveau {level} validé.", "success")
    return redirect(url_for('training_profile', matricule=matricule))

@app.route('/training/<matricule>/certificate', methods=['POST'])
@admin_required
def upload_certificate(matricule):
    flash("Certificat ajouté.", "success")
    return redirect(url_for('training_profile', matricule=matricule))

@app.route('/technician/profile/<int:user_id>/events/add', methods=['POST'])
@admin_required
def technician_add_event(user_id: int):
    u = user_mgr.get_user_by_id(user_id)
    if not u:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('training'))

    ev_type  = request.form.get('type') or request.form.get('event_category') or 'FORMATION'
    cat      = user_mgr.normalize_event_category(ev_type)
    level    = request.form.get('exam_level', '').strip() or request.form.get('level_or_grade', '').strip()
    title    = request.form.get('title', '').strip() or (f"{cat.replace('_', ' ').title()} {level}".strip())
    issuer   = request.form.get('issuer', '').strip()
    date_str = request.form.get('date', '').strip() or datetime.date.today().isoformat()
    notes    = request.form.get('notes', '').strip()

    ok, msg, _ = user_mgr.add_technician_event(
        user_id=user_id,
        matricule=u.get('matricule') or '',
        event_category=cat,
        title=title,
        level_or_grade=level,
        issuer=issuer,
        event_date=date_str,
        notes=notes,
        created_by=session.get('name') or session.get('user') or 'Admin',
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('technician_profile_view', user_id=user_id))


@app.route('/training/<matricule>/exam', methods=['POST'])
@admin_required
def training_add_exam(matricule):
    ev_type  = request.form.get('type') or request.form.get('event_category') or 'Formation'
    level    = request.form.get('exam_level', '').strip() or request.form.get('level_or_grade', '').strip()
    date_str = request.form.get('date', '').strip() or datetime.date.today().isoformat()
    notes    = request.form.get('notes', '').strip()
    issuer   = request.form.get('issuer', '').strip()
    title    = request.form.get('title', '').strip()

    u_prof = user_mgr.get_technician_full_profile(matricule)
    if u_prof and u_prof.get('id'):
        cat = user_mgr.normalize_event_category(ev_type)
        final_title = title or notes or f"{ev_type} {level}".strip()
        ok, msg, _ = user_mgr.add_technician_event(
            user_id=u_prof['id'],
            matricule=u_prof.get('matricule') or matricule,
            event_category=cat,
            title=final_title,
            level_or_grade=level,
            issuer=issuer,
            event_date=date_str,
            notes=notes,
            created_by=session.get('name') or session.get('user') or 'Admin',
        )
        flash(msg, "success" if ok else "danger")
        return redirect(url_for('technician_profile_view', user_id=u_prof['id']))

    profile = tech_db.get_profile(matricule)
    if not profile:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('training'))

    if 'exams' not in profile:
        profile['exams'] = []

    profile['exams'].append({
        "name":       title or ev_type,
        "type":       ev_type,
        "exam_level": level,
        "date":       date_str,
        "notes":      notes,
        "year":       int(date_str[:4]) if date_str else datetime.datetime.now().year
    })
    tech_db.update_tech(profile)
    flash(f"Événement '{ev_type}' ajouté avec succès.", "success")
    return redirect(url_for('training_profile', matricule=matricule))


@app.route('/technician/events/<int:event_id>/delete', methods=['POST'])
@admin_required
def technician_delete_event(event_id: int):
    ok, uid = user_mgr.delete_technician_event(event_id)
    flash("Événement supprimé avec succès." if ok else "Événement introuvable.", "warning" if ok else "danger")
    if uid:
        return redirect(url_for('technician_profile_view', user_id=uid))
    return redirect(url_for('training'))


@app.route('/api/technician/events/<int:event_id>/delete', methods=['POST', 'DELETE'])
@admin_required
def api_technician_delete_event(event_id: int):
    ok, uid = user_mgr.delete_technician_event(event_id)
    if not ok:
        return jsonify({'success': False, 'message': 'Événement introuvable.'}), 404
    return jsonify({'success': True, 'id': event_id, 'user_id': uid, 'message': 'Événement supprimé avec succès.'})


@app.route('/technician/exam-attempt/<int:attempt_id>/delete', methods=['POST'])
@admin_required
def technician_delete_exam_attempt(attempt_id: int):
    ok, uid = user_mgr.delete_exam_attempt(attempt_id)
    flash("Résultat d'examen supprimé avec succès." if ok else "Examen introuvable.", "warning" if ok else "danger")
    if uid:
        return redirect(url_for('technician_profile_view', user_id=uid))
    return redirect(url_for('training'))


@app.route('/api/technician/exam-attempt/<int:attempt_id>/delete', methods=['POST', 'DELETE'])
@admin_required
def api_technician_delete_exam_attempt(attempt_id: int):
    ok, uid = user_mgr.delete_exam_attempt(attempt_id)
    if not ok:
        return jsonify({'success': False, 'message': 'Examen introuvable.'}), 404
    return jsonify({'success': True, 'id': attempt_id, 'user_id': uid, 'message': "Résultat d'examen supprimé avec succès."})


@app.route('/technician/legacy-exam/<int:user_id>/<int:legacy_idx>/delete', methods=['POST'])
@admin_required
def technician_delete_legacy_exam(user_id: int, legacy_idx: int):
    ok, uid = user_mgr.delete_legacy_exam(user_id, legacy_idx)
    flash("Examen archivé supprimé avec succès." if ok else "Examen introuvable.", "warning" if ok else "danger")
    return redirect(url_for('technician_profile_view', user_id=uid or user_id))


# ── Techniciens Démissionnés (Resigned Technicians with Zone & Seniority) ──

@app.route('/technicians/resigned')
@app.route('/training/resigned')
@admin_required
def resigned_technicians():
    zone_filter = request.args.get('zone', '').strip()
    search = request.args.get('q', '').strip()
    resigned = user_mgr.get_resigned_technicians(zone_filter=zone_filter, search=search)
    all_resigned = user_mgr.get_resigned_technicians() if (zone_filter or search) else resigned
    active_techs = user_mgr.get_active_technicians_for_resignation()
    zones = user_mgr.get_available_zones()

    # Merge any zones present on resigned technicians into filter dropdown
    seen_z = {z.lower() for z in zones}
    for r in all_resigned:
        rz = (r.get('zone') or '').strip()
        if rz and rz != 'Non assignée' and rz.lower() not in seen_z:
            seen_z.add(rz.lower())
            zones.append(rz)
    zones.sort(key=lambda x: x.lower())

    total_days_list = [
        r['seniority']['total_days']
        for r in resigned
        if r.get('seniority') and r['seniority'].get('total_days', 0) > 0
    ]
    avg_seniority_years = round((sum(total_days_list) / len(total_days_list)) / 365.25, 1) if total_days_list else 0.0
    impacted_zones = len({r.get('zone') for r in resigned if r.get('zone') and r.get('zone') != 'Non assignée'})

    return render_template(
        'resigned_technicians.html',
        resigned=resigned,
        total_resigned=len(all_resigned),
        active_technicians=active_techs,
        zones=zones,
        zone_filter=zone_filter,
        search=search,
        avg_seniority_years=avg_seniority_years,
        impacted_zones=impacted_zones,
        today=datetime.date.today().isoformat(),
    )


@app.route('/technicians/resigned/mark', methods=['POST'])
@admin_required
def technician_mark_resigned():
    raw_uid = request.form.get('user_id', '').strip()
    if not raw_uid.isdigit():
        flash("Veuillez sélectionner un technicien valide.", "danger")
        return redirect(url_for('resigned_technicians'))
    uid = int(raw_uid)
    resign_date = request.form.get('resignation_date', '').strip()
    resign_reason = request.form.get('resignation_reason', '').strip()
    zone = request.form.get('zone', '').strip()
    next_target = request.form.get('next', '').strip()

    ok, msg = user_mgr.mark_technician_resigned(
        user_id=uid,
        resignation_date=resign_date,
        resignation_reason=resign_reason,
        zone=zone,
    )
    flash(msg, "success" if ok else "danger")
    if next_target == 'profile':
        return redirect(url_for('technician_profile_view', user_id=uid))
    if next_target == 'users' and session.get('role') == 'OWNER':
        return redirect(url_for('admin_users'))
    return redirect(url_for('resigned_technicians'))


@app.route('/technicians/resigned/add', methods=['POST'])
@admin_required
def technician_add_resigned():
    name = request.form.get('name', '').strip()
    matricule = request.form.get('matricule', '').strip()
    zone = request.form.get('zone', '').strip()
    hire_date = request.form.get('hire_date', '').strip()
    resignation_date = request.form.get('resignation_date', '').strip()
    resignation_reason = request.form.get('resignation_reason', '').strip()
    shift = request.form.get('shift', 'A').strip().upper()
    technician_level = request.form.get('technician_level', 'Level 0').strip()

    ok, msg, _ = user_mgr.create_resigned_technician(
        name=name,
        matricule=matricule,
        zone=zone,
        hire_date=hire_date,
        resignation_date=resignation_date,
        resignation_reason=resignation_reason,
        shift=shift,
        technician_level=technician_level,
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('resigned_technicians'))


@app.route('/technicians/resigned/<int:user_id>/restore', methods=['POST'])
@admin_required
def technician_restore_resigned(user_id: int):
    next_target = request.form.get('next', '').strip()
    ok, msg = user_mgr.reactivate_technician(user_id)
    flash(msg, "success" if ok else "danger")
    if next_target == 'profile':
        return redirect(url_for('technician_profile_view', user_id=user_id))
    return redirect(url_for('resigned_technicians'))


@app.route('/technicians/resigned/<int:user_id>/delete', methods=['POST'])
@admin_required
def technician_delete_resigned(user_id: int):
    target = user_mgr.get_user_by_id(user_id)
    if not target:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('resigned_technicians'))
    if str(target.get('employment_status') or 'ACTIVE').upper() != 'RESIGNED':
        flash("Seuls les techniciens marqués comme démissionnés peuvent être supprimés depuis cette vue.", "danger")
        return redirect(url_for('resigned_technicians'))
    ok, msg = user_mgr.delete_user(user_id)
    flash(msg, "warning" if ok else "danger")
    return redirect(url_for('resigned_technicians'))


@app.route('/api/technicians/resigned', methods=['GET'])
@admin_required
def api_resigned_technicians():
    zone_filter = request.args.get('zone', '').strip()
    search = request.args.get('q', '').strip()
    items = user_mgr.get_resigned_technicians(zone_filter=zone_filter, search=search)
    return jsonify({
        'success': True,
        'count': len(items),
        'technicians': [
            {
                'id': r['id'],
                'name': r['name'],
                'matricule': r.get('matricule') or '',
                'shift': r.get('shift') or '',
                'technician_level': r.get('technician_level') or 'Level 0',
                'zone': r.get('zone') or 'Non assignée',
                'hire_date': r.get('hire_date') or '',
                'resignation_date': r.get('resignation_date') or '',
                'resignation_reason': r.get('resignation_reason') or '',
                'anciennete': r.get('seniority', {}).get('text_fr', 'Non renseignée'),
                'seniority': r.get('seniority', {}),
            }
            for r in items
        ],
    })


# ── Formation & Exam System Routes ──────────────────────────────────────────

@app.route('/training/my-exams')
@login_required
def tech_my_exams():
    if session.get('role') not in ('TECHNICIAN',):
        return redirect(url_for('training'))
    
    u = user_mgr.get_user_by_username(session.get('username'))
    if not u:
        flash("Compte utilisateur introuvable.", "danger")
        return redirect(url_for('logout'))
        
    all_exams = exam_mgr.get_all_exams(role='TECHNICIAN')
    user_level = exam_mgr.normalize_level(u.get('technician_level'))
    progression = exam_mgr.get_technician_progression(u['id'])
    
    with exam_mgr._get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT ea.*, e.title as exam_title, e.number_of_questions
            FROM exam_attempts ea
            JOIN exams e ON ea.exam_id = e.id
            WHERE ea.user_id = ?
            ORDER BY ea.started_at DESC
        """, (u['id'],))
        attempts = [dict(r) for r in cur.fetchall()]

    _maybe_sync_exam_notifications(force=True)
    card = exam_mgr.get_technician_card_details(u['id'])
    elig_all = exam_mgr.get_technician_exam_eligibility()
    my_eligibility = next((e for e in elig_all if e['user_id'] == u['id']), None)
    my_followups = [f for f in exam_mgr.get_exam_followups() if f['user_id'] == u['id'] and f.get('status') != 'COMPLETED']

    return render_template(
        'tech_exams.html',
        user=u,
        exams=all_exams,
        attempts=attempts,
        card=card,
        progression=progression,
        my_eligibility=my_eligibility,
        my_followups=my_followups,
    )


@app.route('/training/exams')
@admin_required
def training_exams():
    exams = exam_mgr.get_all_exams(role=session.get('role'))
    techs = exam_mgr.get_all_technicians_with_progression()
    return render_template('training_exams.html', exams=exams, techs=techs)


@app.route('/training/exams/import', methods=['POST'])
@admin_required
def exam_import():
    file = request.files.get('exam_file')
    if file and file.filename:
        fname = file.filename.lower()
        lvl = None
        if "level 5" in fname or "level5" in fname or "formateur" in fname: lvl = "Level 5"
        elif "100%" in fname or "level 4" in fname or "level4" in fname or "expert" in fname: lvl = "Level 4"
        elif "75%" in fname or "level 3" in fname or "level3" in fname: lvl = "Level 3"
        elif "50%" in fname or "level 2" in fname or "level2" in fname: lvl = "Level 2"
        elif "25%" in fname or "level 1" in fname or "level1" in fname: lvl = "Level 1"
        
        if not lvl:
            flash("Nom du fichier incorrect. Il doit contenir Level 1, 2, 3, 4 ou 5 (ou 25%, 50%, 75%, 100%).", "danger")
            return redirect(url_for('training_exams'))

        temp_path = os.path.join(pma_config.dirs["archives"], f"temp_{secrets.token_hex(4)}.docx")
        os.makedirs(os.path.dirname(temp_path), exist_ok=True)
        file.save(temp_path)
        
        try:
            questions = exam_mgr.parse_docx_exam(temp_path, output_images_dir=EXAM_IMAGES_DIR)
            levels_pct = {"Level 1": 20, "Level 2": 40, "Level 3": 60, "Level 4": 80, "Level 5": 100,
                          "LEVEL 25%": 20, "LEVEL 50%": 40, "LEVEL 75%": 60, "LEVEL 100%": 80}
            
            exam_id = exam_mgr.create_exam_with_questions(
                title=f"Test {lvl}",
                description=f"Examen de validation pour le niveau {lvl}",
                technician_level=lvl,
                level_percentage=levels_pct.get(lvl, 25),
                source_file=file.filename,
                duration=30,
                passing_score=exam_mgr.get_exam_policy().get('pass_threshold_pct', 80),
                status='draft',
                parsed_questions=questions
            )
            flash(f"Examen importé avec succès. {len(questions)} questions détectées. Veuillez définir les réponses correctes.", "success")
            return redirect(url_for('exam_preview', exam_id=exam_id))
        except Exception as e:
            flash(f"Erreur d'importation : {e}", "danger")
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
                
    return redirect(url_for('training_exams'))


@app.route('/training/exams/preview/<int:exam_id>')
@admin_required
def exam_preview(exam_id: int):
    exam = exam_mgr.get_exam_by_id(exam_id)
    if not exam:
        flash("Examen introuvable.", "danger")
        return redirect(url_for('training_exams'))
    return render_template('exam_preview.html', exam=exam)


@app.route('/training/exams/save-config/<int:exam_id>', methods=['POST'])
@admin_required
def exam_save_config(exam_id: int):
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    duration = int(request.form.get('duration', '30'))
    passing_score = _parse_passing_score_from_form(request.form)
    status = request.form.get('status', 'draft')

    exam_mgr.update_exam_details(exam_id, title, description, duration, passing_score, status)

    correct_answers_map = {}
    for key in request.form.keys():
        if key.startswith('correct_answer_'):
            q_id = key.replace('correct_answer_', '')
            vals = [int(v) for v in request.form.getlist(key) if str(v).strip()]
            if vals:
                correct_answers_map[q_id] = vals[0] if len(vals) == 1 else vals

    exam_mgr.save_exam_answers_setup(exam_id, correct_answers_map)
    flash("Configuration de l'examen enregistrée avec succès.", "success")
    return redirect(url_for('exam_preview', exam_id=exam_id))


@app.route('/training/exams/delete/<int:exam_id>', methods=['POST'])
@admin_required
def exam_delete(exam_id: int):
    exam_mgr.delete_exam(exam_id)
    flash("Examen supprimé avec succès.", "success")
    return redirect(url_for('training_exams'))


@app.route('/training/results')
@admin_required
def training_results():
    filters = {
        'technician': request.args.get('technician', ''),
        'matricule': request.args.get('matricule', ''),
        'level': request.args.get('level', ''),
        'exam_id': request.args.get('exam_id', ''),
        'status': request.args.get('status', ''),
        'date': request.args.get('date', '')
    }
    results = exam_mgr.get_all_results(filters)
    exams = exam_mgr.get_all_exams(role='admin')
    return render_template('training_results.html', results=results, exams=exams, filters=filters)


@app.route('/training/cards')
@admin_required
def training_cards():
    with exam_mgr._get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id FROM users
            WHERE role = 'TECHNICIAN'
              AND COALESCE(employment_status, 'ACTIVE') != 'RESIGNED'
            ORDER BY name ASC
        """)
        tech_ids = [r['id'] for r in cur.fetchall()]
        
    techs = []
    for t_id in tech_ids:
        details = exam_mgr.get_technician_card_details(t_id)
        if details:
            techs.append(details)
            
    return render_template('training_cards.html', techs=techs)


@app.route('/training/card/view/<int:user_id>')
@login_required
def tech_card_view(user_id: int):
    if session.get('role') == 'TECHNICIAN':
        u = user_mgr.get_user_by_username(session.get('username'))
        if not u or u['id'] != user_id:
            flash("Accès non autorisé.", "danger")
            return redirect(url_for('training'))

    card = exam_mgr.get_technician_card_details(user_id)
    if not card:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('training'))
        
    return render_template('tech_card_view.html', card=card)


@app.route('/training/card/upload-photo/<int:user_id>', methods=['POST'])
@admin_required
def tech_card_upload_photo(user_id: int):
    file = request.files.get('photo_file')
    if file and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in ('.png', '.jpg', '.jpeg'):
            flash("Format d'image non valide. Utilisez PNG, JPG ou JPEG.", "danger")
            return redirect(url_for('tech_card_view', user_id=user_id))
            
        u = user_mgr.get_user_by_id(user_id)
        if not u:
            flash("Utilisateur introuvable.", "danger")
            return redirect(url_for('training'))
            
        mat = u.get('matricule') or f"user_{user_id}"
        safe_mat = str(mat).replace("/", "_").replace("\\", "_").strip()
        
        photo_dir = os.path.join(pma_config.active_base, "Technicians", "photos")
        os.makedirs(photo_dir, exist_ok=True)
        photo_filename = f"photo_{safe_mat}{ext}"
        photo_path = os.path.join(photo_dir, photo_filename)
        file.save(photo_path)
        
        with exam_mgr._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE users SET photo = ? WHERE id = ?", (photo_filename, user_id))
            conn.commit()
            
        flash("Photo du profil mise à jour.", "success")
        
    return redirect(url_for('tech_card_view', user_id=user_id))


@app.route('/training/card/update-info/<int:user_id>', methods=['POST'])
@admin_required
def tech_card_update_info(user_id: int):
    """Admin / Owner: update personal & professional technician profile information."""
    phone = request.form.get('phone', '').strip()
    hire_date = request.form.get('hire_date', '').strip()
    address = request.form.get('address', '').strip()
    education_level = request.form.get('education_level', '').strip()
    diploma = request.form.get('diploma', '').strip()
    shift = request.form.get('shift', '').strip()

    u = user_mgr.get_user_by_id(user_id)
    if not u:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('training_cards'))

    ok, msg = user_mgr.update_user(
        user_id=user_id,
        name=u['name'],
        username=u['username'],
        role=u['role'],
        matricule=u.get('matricule') or '',
        shift=shift or u.get('shift') or 'A',
        technician_level=u.get('technician_level'),
        hire_date=hire_date if hire_date else None,
        phone=phone,
        address=address,
        education_level=education_level,
        diploma=diploma
    )
    if ok:
        flash("Fiche technicien mise à jour avec succès.", "success")
    else:
        flash(f"Erreur : {msg}", "danger")
    return redirect(url_for('tech_card_view', user_id=user_id))


@app.route('/training/static-photo/<filename>')
@login_required
def static_photo_download(filename):
    safe_name = os.path.basename(str(filename or '').strip())
    if not safe_name:
        return '', 404
    photo_path = os.path.join(pma_config.active_base, "Technicians", "photos", safe_name)
    if os.path.exists(photo_path):
        return send_file(photo_path)
    return '', 404


@app.route('/training/card/print/<int:user_id>')
@login_required
def tech_card_print(user_id: int):
    if session.get('role') == 'TECHNICIAN':
        u = user_mgr.get_user_by_username(session.get('username'))
        if not u or u['id'] != user_id:
            return "Accès non autorisé.", 403

    card = exam_mgr.get_technician_card_details(user_id)
    if not card:
        return "Technicien introuvable.", 404
        
    if card.get('photo'):
        card['photo'] = os.path.join(pma_config.active_base, "Technicians", "photos", card['photo'])

    try:
        pdf_path = generate_technician_card_pdf(card)
        return send_file(pdf_path, mimetype='application/pdf', as_attachment=False)
    except Exception as e:
        return f"Erreur lors de la génération du PDF : {e}", 500


@app.route('/training/exam/start/<int:exam_id>', methods=['GET', 'POST'])
@login_required
def exam_start(exam_id: int):
    role = session.get('role', '').upper().strip()
    tech_id = request.form.get('technician_id', type=int) or request.args.get('technician_id', type=int)

    if role in ('OWNER', 'ADMIN', 'admin'):
        if not tech_id:
            flash("Veuillez sélectionner un technicien pour passer l'examen.", "warning")
            return redirect(url_for('training'))
        u = user_mgr.get_user_by_id(tech_id)
        if not u or u.get('role') != 'TECHNICIAN':
            flash("Le compte sélectionné n'est pas un technicien valide.", "danger")
            return redirect(url_for('training'))
    else:
        u = user_mgr.get_user_by_username(session.get('username'))
        if not u or u.get('role') != 'TECHNICIAN':
            flash("Seuls les techniciens peuvent passer des examens.", "danger")
            return redirect(url_for('training'))

    exam = exam_mgr.get_exam_by_id(exam_id)
    if not exam:
        flash("Examen introuvable.", "danger")
        return redirect(url_for('training'))

    if exam.get('status') != 'published' and role not in ('OWNER', 'ADMIN', 'admin'):
        flash("Cet examen n'est pas encore disponible.", "danger")
        return redirect(url_for('training'))

    attempt = exam_mgr.start_exam_attempt(exam_id, u['id'])
    return redirect(url_for('exam_take_view', attempt_id=attempt['id']))


@app.route('/training/exam/take/<int:attempt_id>')
@login_required
def exam_take_view(attempt_id: int):
    attempt = exam_mgr.get_active_attempt(attempt_id)
    if not attempt or attempt['status'] != 'running':
        flash("Tentative d'examen introuvable ou déjà soumise.", "danger")
        return redirect(url_for('training'))

    u = user_mgr.get_user_by_id(attempt['user_id'])
    if session.get('role') == 'TECHNICIAN' and session.get('username') != u['username']:
        flash("Accès non autorisé.", "danger")
        return redirect(url_for('training'))

    exam = exam_mgr.get_exam_by_id(attempt['exam_id'])
    rem_seconds = exam_mgr.get_remaining_seconds(attempt_id, exam['duration'])
    
    if rem_seconds <= 0:
        exam_mgr.submit_exam_attempt(attempt_id)
        flash("Le temps de l'examen est écoulé. Vos réponses ont été soumises.", "warning")
        return redirect(url_for('exam_result_view', attempt_id=attempt_id))

    saved_answers = exam_mgr.get_saved_answers_for_attempt(attempt_id)
    saved_answer_ids = exam_mgr.get_saved_answer_ids_map(attempt_id)
    saved_text_answers = exam_mgr.get_saved_text_answers_for_attempt(attempt_id)
    
    return render_template(
        'exam_take.html', 
        attempt=attempt, 
        exam=exam, 
        remaining_seconds=rem_seconds, 
        saved_answers=saved_answers,
        saved_answer_ids=saved_answer_ids,
        saved_text_answers=saved_text_answers,
        tech=u
    )


@app.route('/training/exam/save-answer', methods=['POST'])
@login_required
def exam_save_answer():
    data = request.get_json() or {}
    attempt_id = data.get('attempt_id')
    question_id = data.get('question_id')
    selected_answer_id = data.get('selected_answer_id')
    selected_answer_ids = data.get('selected_answer_ids')
    answer_text = data.get('answer_text')

    if attempt_id and question_id:
        attempt = exam_mgr.get_active_attempt(attempt_id)
        if attempt and attempt['status'] == 'running':
            exam_mgr.save_attempt_answer(
                attempt_id, question_id, 
                selected_answer_id=selected_answer_id,
                answer_text=answer_text,
                selected_answer_ids=selected_answer_ids
            )
            return jsonify({"status": "success"})
            
    return jsonify({"status": "error"}), 400


@app.route('/training/exam/submit/<int:attempt_id>', methods=['POST'])
@login_required
def exam_submit(attempt_id: int):
    attempt = exam_mgr.get_active_attempt(attempt_id)
    if not attempt or attempt['status'] != 'running':
        flash("Tentative déjà soumise ou inexistante.", "danger")
        return redirect(url_for('training'))

    u = user_mgr.get_user_by_id(attempt['user_id'])
    if session.get('role') == 'TECHNICIAN' and session.get('username') != u['username']:
        flash("Accès non autorisé.", "danger")
        return redirect(url_for('training'))

    # Save any form responses submitted with the form POST (supports 1+ checked answers)
    for k in request.form.keys():
        if k.startswith('question_'):
            try:
                qid = int(k.replace('question_', ''))
                raw_vals = [int(x) for x in request.form.getlist(k) if str(x).strip()]
                if len(raw_vals) > 1:
                    exam_mgr.save_attempt_answer(attempt_id, qid, selected_answer_ids=raw_vals)
                elif len(raw_vals) == 1:
                    exam_mgr.save_attempt_answer(attempt_id, qid, selected_answer_id=raw_vals[0])
            except Exception:
                pass
        elif k.startswith('labeling_answers_'):
            v = request.form.get(k)
            try:
                qid = int(k.replace('labeling_answers_', ''))
                if v and str(v).strip():
                    exam_mgr.save_attempt_answer(attempt_id, qid, answer_text=str(v).strip())
            except Exception:
                pass
        elif k.startswith('text_answer_'):
            v = request.form.get(k)
            try:
                qid = int(k.replace('text_answer_', ''))
                if v and str(v).strip():
                    exam_mgr.save_attempt_answer(attempt_id, qid, answer_text=str(v).strip())
            except Exception:
                pass

    res_status = exam_mgr.submit_exam_attempt(attempt_id)
    followup = exam_mgr.get_followup_for_attempt(attempt_id)
    if followup and u:
        pct_val = followup.get('percentage', 0)
        note_str = format_note20(pct_val, with_suffix=True)
        ex_title = followup.get('exam_title', 'Examen')
        if followup.get('rate_outcome') == 'TRAINING_REQUIRED':
            ima_db.create_web_notification(
                notif_type="EXAM_FOLLOWUP",
                title=f"Formation requise : {u['name']} ({note_str} · {pct_val}%)",
                message=(
                    f"{u['name']} a obtenu {note_str} ({pct_val}%) à l'examen « {ex_title} ». "
                    f"Une formation obligatoire et un repassage ultérieur doivent être planifiés."
                ),
                severity="CRITICAL",
                link_url=url_for('exam_result_view', attempt_id=attempt_id),
                created_by="Évaluation Examen",
                target_role="ADMIN",
                dedup_key=f"FOLLOWUP_ADMIN_{attempt_id}",
            )
            ima_db.create_web_notification(
                notif_type="EXAM_FOLLOWUP",
                title=f"Formation requise suite à l'examen ({note_str})",
                message=(
                    f"Votre note ({note_str} · {pct_val}%) à « {ex_title} » nécessite une formation avant de repasser l'examen. "
                    f"Un administrateur va planifier votre session."
                ),
                severity="WARNING",
                link_url=url_for('exam_result_view', attempt_id=attempt_id),
                created_by="Évaluation Examen",
                target_user_id=u['id'],
                target_role="TECHNICIAN",
                dedup_key=f"FOLLOWUP_TECH_{attempt_id}",
            )
        else:
            ima_db.create_web_notification(
                notif_type="EXAM_FOLLOWUP",
                title=f"Rattrapage requis : {u['name']} ({note_str} · {pct_val}%)",
                message=(
                    f"{u['name']} a obtenu {note_str} ({pct_val}%) à l'examen « {ex_title} ». "
                    f"Veuillez choisir une nouvelle date de repassage."
                ),
                severity="WARNING",
                link_url=url_for('exam_result_view', attempt_id=attempt_id),
                created_by="Évaluation Examen",
                target_role="ADMIN",
                dedup_key=f"FOLLOWUP_ADMIN_{attempt_id}",
            )
            ima_db.create_web_notification(
                notif_type="EXAM_FOLLOWUP",
                title=f"Repassage requis ({note_str})",
                message=(
                    f"Votre note ({note_str} · {pct_val}%) à « {ex_title} » nécessite un repassage. "
                    f"L'administrateur va fixer la date."
                ),
                severity="WARNING",
                link_url=url_for('exam_result_view', attempt_id=attempt_id),
                created_by="Évaluation Examen",
                target_user_id=u['id'],
                target_role="TECHNICIAN",
                dedup_key=f"FOLLOWUP_TECH_{attempt_id}",
            )
    flash("Examen soumis et corrigé avec succès.", "success")
    return redirect(url_for('exam_result_view', attempt_id=attempt_id))


@app.route('/training/exam/result/<int:attempt_id>')
@login_required
def exam_result_view(attempt_id: int):
    with exam_mgr._get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM exam_attempts WHERE id = ?", (attempt_id,))
        attempt = cur.fetchone()
        
    if not attempt:
        flash("Tentative d'examen introuvable.", "danger")
        return redirect(url_for('training'))

    attempt = dict(attempt)
    u = user_mgr.get_user_by_id(attempt['user_id'])
    if session.get('role') == 'TECHNICIAN' and session.get('username') != u['username']:
        flash("Accès non autorisé.", "danger")
        return redirect(url_for('training'))

    exam = exam_mgr.get_exam_by_id(attempt['exam_id'])
    # Load per-question review for detailed feedback
    try:
        review = exam_mgr.get_attempt_review(attempt_id)
    except Exception:
        review = []

    policy = exam_mgr.get_exam_policy()
    followup = exam_mgr.get_followup_for_attempt(attempt_id)

    return render_template(
        'exam_result.html',
        attempt=attempt,
        exam=exam,
        tech=u,
        review=review,
        policy=policy,
        followup=followup,
        today=datetime.date.today().isoformat(),
    )


@app.route('/admin/exam/policy', methods=['POST'])
@admin_required
def admin_exam_policy_save():
    updates = {
        'pass_threshold_pct': request.form.get('pass_threshold_pct'),
        'retake_min_pct': request.form.get('retake_min_pct'),
        'delay_0_to_1_months': request.form.get('delay_0_to_1_months'),
        'delay_1_to_2_months': request.form.get('delay_1_to_2_months'),
        'delay_2_to_3_months': request.form.get('delay_2_to_3_months'),
        'delay_3_to_4_months': request.form.get('delay_3_to_4_months'),
        'delay_4_to_5_months': request.form.get('delay_4_to_5_months'),
    }
    sync_exams = request.form.get('sync_exams', '1') == '1'
    ok, msg = exam_mgr.save_exam_policy(updates, sync_exams_passing_score=sync_exams)
    if ok:
        _maybe_sync_exam_notifications(force=True)
    flash(msg, "success" if ok else "danger")
    next_target = request.form.get('next', '').strip()
    if next_target == 'followups':
        return redirect(url_for('training_followups'))
    return redirect(url_for('admin') + '#exams')


@app.route('/training/followups')
@admin_required
def training_followups():
    _maybe_sync_exam_notifications(force=True)
    policy = exam_mgr.get_exam_policy()
    eligibility = exam_mgr.get_technician_exam_eligibility()
    followups = exam_mgr.get_exam_followups()
    all_exams = exam_mgr.get_all_exams(role='ADMIN')
    return render_template(
        'training_followups.html',
        policy=policy,
        eligibility=eligibility,
        followups=followups,
        all_exams=all_exams,
        today=datetime.date.today().isoformat(),
    )


@app.route('/training/followups/<int:followup_id>/schedule', methods=['POST'])
@admin_required
def training_followup_schedule(followup_id: int):
    retake_date = request.form.get('retake_date', '').strip()
    training_title = request.form.get('training_title', '').strip()
    training_date = request.form.get('training_date', '').strip()
    admin_notes = request.form.get('admin_notes', '').strip()
    decided_by = session.get('name') or session.get('username') or 'Admin'

    ok, msg, rec = exam_mgr.schedule_exam_followup(
        followup_id=followup_id,
        retake_date=retake_date,
        training_title=training_title,
        training_date=training_date,
        admin_notes=admin_notes,
        decided_by=decided_by,
    )
    if ok and rec:
        if rec.get('rate_outcome') == 'TRAINING_REQUIRED':
            t_msg = f"Formation planifiée : {rec.get('training_title') or 'Formation'} ({rec.get('training_date') or 'à définir'}). Repassage examen prévu le {rec.get('retake_date') or 'à définir'}."
        else:
            t_msg = f"Nouvelle date de repassage fixée au {rec.get('retake_date')} pour l'examen « {rec.get('exam_title')} »."
        ima_db.create_web_notification(
            notif_type="EXAM_FOLLOWUP",
            title=f"Planification Examen : {rec.get('exam_title')}",
            message=t_msg,
            severity="INFO",
            link_url="/training/my-exams",
            created_by=decided_by,
            target_user_id=rec.get('user_id'),
            target_role="TECHNICIAN",
            dedup_key=f"FOLLOWUP_SCHED_{followup_id}_{rec.get('retake_date')}_{rec.get('training_date')}",
        )
    flash(msg, "success" if ok else "danger")
    if request.form.get('next') == 'result' and rec:
        return redirect(url_for('exam_result_view', attempt_id=rec['attempt_id']))
    return redirect(url_for('training_followups'))


@app.route('/api/training/eligibility', methods=['GET'])
@admin_required
def api_training_eligibility():
    _maybe_sync_exam_notifications(force=True)
    return jsonify({
        'success': True,
        'policy': exam_mgr.get_exam_policy(),
        'eligibility': exam_mgr.get_technician_exam_eligibility(),
        'followups': exam_mgr.get_exam_followups(),
    })


# ── ADMIN EXAM MANAGEMENT ROUTES ─────────────────────────────────────────────

EXAM_IMAGES_DIR = os.path.join(os.path.dirname(__file__), 'static', 'exam_images')
ALLOWED_IMG_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}


def _allowed_img(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_IMG_EXTENSIONS


@app.route('/api/admin/exam/<int:exam_id>/questions')
@admin_required
def api_admin_exam_questions(exam_id: int):
    """Returns full exam with questions+answers+images as JSON (for modal editor)."""
    exam = exam_mgr.get_exam_by_id(exam_id)
    if not exam:
        return jsonify({'error': 'not found'}), 404
    return jsonify(exam)


@app.route('/admin/exam/<int:exam_id>/edit', methods=['POST'])
@admin_required
def admin_exam_edit(exam_id: int):
    """Update exam metadata from admin panel."""
    title        = request.form.get('title', '').strip()
    description  = request.form.get('description', '').strip()
    duration     = int(request.form.get('duration', 30))
    passing_score = _parse_passing_score_from_form(request.form)
    status       = request.form.get('status', 'draft')
    if not title:
        return jsonify({'error': 'Title required'}), 400
    exam_mgr.update_exam_details(exam_id, title, description, duration, passing_score, status)
    return jsonify({'success': True})


@app.route('/admin/exam/create', methods=['POST'])
@admin_required
def admin_exam_create():
    """Create a blank draft exam."""
    title  = request.form.get('title', '').strip()
    level  = exam_mgr.normalize_level(request.form.get('technician_level', 'Level 1'))
    pct_map = {'Level 1': 20, 'Level 2': 40, 'Level 3': 60, 'Level 4': 80, 'Level 5': 100,
               'LEVEL 25%': 20, 'LEVEL 50%': 40, 'LEVEL 75%': 60, 'LEVEL 100%': 80}
    pct = pct_map.get(level, 25)
    passing_score = _parse_passing_score_from_form(request.form)
    if not title:
        flash("Un titre est requis pour créer un examen.", "danger")
        return redirect(url_for('admin') + '#exams')
    exam_mgr.create_blank_exam(title, level, pct, passing_score=passing_score)
    flash(f"Examen '{title}' créé en mode brouillon.", "success")
    return redirect(url_for('admin') + '#exams')


@app.route('/admin/exam/<int:exam_id>/delete', methods=['POST'])
@admin_required
def admin_exam_delete(exam_id: int):
    """Delete an exam from admin panel."""
    exam_mgr.delete_exam(exam_id)
    flash("Examen supprimé.", "success")
    return redirect(url_for('admin') + '#exams')


@app.route('/admin/exam/question/<int:question_id>/upload-image', methods=['POST'])
@admin_required
def admin_question_upload_image(question_id: int):
    """Upload an image for a specific exam question."""
    if 'image' not in request.files:
        return jsonify({'error': 'No file'}), 400
    f = request.files['image']
    if not f or not _allowed_img(f.filename):
        return jsonify({'error': 'Invalid file type. Allowed: png, jpg, jpeg, gif, webp'}), 400

    import uuid
    ext = f.filename.rsplit('.', 1)[1].lower()
    filename = f"q_{question_id}_{uuid.uuid4().hex[:8]}.{ext}"
    os.makedirs(EXAM_IMAGES_DIR, exist_ok=True)
    f.save(os.path.join(EXAM_IMAGES_DIR, filename))
    exam_mgr.update_question_image(question_id, filename)
    return jsonify({'success': True, 'filename': filename, 'url': f'/static/exam_images/{filename}'})


@app.route('/admin/exam/question/<int:question_id>/remove-image', methods=['POST'])
@admin_required
def admin_question_remove_image(question_id: int):
    """Remove the image from an exam question."""
    exam_mgr.remove_question_image(question_id)
    return jsonify({'success': True})


@app.route('/admin/exam/question/<int:source_question_id>/move-image-to/<int:target_question_id>', methods=['POST'])
@admin_required
def admin_question_move_image(source_question_id: int, target_question_id: int):
    """
    Move (reassign) the primary image of source_question_id to target_question_id.
    Admin safety feature: 'Associer l'image à la question'.
    Both questions must belong to the same exam.
    """
    ok, msg = exam_mgr.move_question_image(source_question_id, target_question_id)
    return jsonify({'success': ok, 'message': msg})


@app.route('/admin/exam/question/<int:question_id>/update-text', methods=['POST'])
@admin_required
def admin_question_update_text(question_id: int):
    """Update the text of a question."""
    text = (request.form.get('question_text') or request.get_json(silent=True, force=True) or {}).get('question_text', '') if request.is_json else request.form.get('question_text', '')
    if request.is_json:
        text = (request.get_json(silent=True) or {}).get('question_text', '')
    else:
        text = request.form.get('question_text', '')
    if not text:
        return jsonify({'error': 'No text'}), 400
    exam_mgr.update_question_text(question_id, text)
    return jsonify({'success': True})


@app.route('/admin/exam/question/<int:question_id>/delete', methods=['POST'])
@admin_required
def admin_question_delete(question_id: int):
    """Delete a question from an exam."""
    exam_mgr.delete_question(question_id)
    return jsonify({'success': True})


@app.route('/admin/exam/question/<int:question_id>/set-type', methods=['POST'])
@admin_required
def admin_question_set_type(question_id: int):
    """Update question_type for a question."""
    data = request.get_json(silent=True) or request.form
    new_type = data.get('question_type')
    if not new_type:
        return jsonify({'error': 'Type de question manquant'}), 400
    ok = exam_mgr.set_question_type(question_id, new_type)
    if ok:
        return jsonify({'success': True, 'question_type': new_type})
    return jsonify({'error': 'Type de question invalide'}), 400


@app.route('/admin/exam/question/<int:question_id>/set-labels', methods=['POST'])
@admin_required
def admin_question_set_labels(question_id: int):
    """Update available_labels list for an image_labeling question."""
    data = request.get_json(silent=True) or {}
    labels = data.get('labels', [])
    ok = exam_mgr.set_available_labels(question_id, labels)
    if ok:
        return jsonify({'success': True, 'labels': labels})
    return jsonify({'error': 'Erreur lors de la sauvegarde des étiquettes'}), 400


@app.route('/admin/exam/question/<int:question_id>/set-boxes', methods=['POST'])
@admin_required
def admin_question_set_boxes(question_id: int):
    """
    Save the interactive box definitions (positions + targets) for an image_labeling question.
    Expects JSON: { boxes: [ {id, num, target, left, top, width, height, hint?}, ... ] }
    """
    data = request.get_json(silent=True) or {}
    boxes = data.get('boxes', [])
    # Validate required fields
    for b in boxes:
        for field in ('id', 'num', 'target', 'left', 'top', 'width', 'height'):
            if field not in b:
                return jsonify({'error': f'Champ manquant dans la définition de la boîte: {field}'}), 400
    ok = exam_mgr.set_boxes_json(question_id, boxes)
    if ok:
        # Also sync available_labels from box targets
        targets = [str(b.get('target', '')).strip() for b in boxes if b.get('target')]
        exam_mgr.set_available_labels(question_id, targets)
        return jsonify({'success': True, 'box_count': len(boxes)})
    return jsonify({'error': 'Erreur lors de la sauvegarde des boîtes'}), 400


@app.route('/admin/exam/question/<int:question_id>/get-boxes', methods=['GET'])
@admin_required
def admin_question_get_boxes(question_id: int):
    """Return current boxes_json for a question."""
    boxes = exam_mgr.get_boxes_json(question_id)
    return jsonify({'success': True, 'boxes': boxes})


@app.route('/admin/exam/<int:exam_id>/fix-types', methods=['POST'])
@admin_required
def admin_exam_fix_types(exam_id: int):
    """Auto-detect and fix question types for a single exam."""
    result = exam_mgr.fix_question_types_for_exam(exam_id)
    return jsonify({'success': True, 'result': result})


@app.route('/admin/exam/fix-all-types', methods=['POST'])
@admin_required
def admin_exam_fix_all_types():
    """Auto-detect and fix question types for all exams."""
    result = exam_mgr.fix_all_question_types()
    return jsonify({'success': True, 'result': result})


@app.route('/admin/exam/reimport-all-official', methods=['POST'])
@admin_required
def admin_exam_reimport_all_official():
    """Re-import official exams from Downloads folder."""
    result = exam_mgr.reimport_official_exams()
    if result.get('success'):
        flash("Les examens officiels ont été réimportés avec succès avec détection automatique des types.", "success")
    else:
        flash("Erreur lors de la réimportation: " + result.get('error', result.get('message', '')), "danger")
    return redirect(url_for('admin') + '#exams')



@app.route('/admin/exam/<int:exam_id>/set-correct-answers', methods=['POST'])
@admin_required
def admin_exam_set_correct_answers(exam_id: int):
    """Save correct answer selections for all questions of an exam."""
    data = request.get_json(silent=True) or {}
    correct_map = data.get('correct_answers', {})
    exam_mgr.save_exam_answers_setup(exam_id, correct_map)
    return jsonify({'success': True})


@app.route('/admin/exam/<int:exam_id>/publish', methods=['POST'])
@admin_required
def admin_exam_publish(exam_id: int):
    """Toggle publish status for an exam."""
    new_status = exam_mgr.toggle_publish_exam(exam_id)
    if new_status == 'published':
        flash("Examen publié avec succès. Il est maintenant disponible pour les techniciens.", "success")
    elif new_status == 'draft':
        flash("Examen passé en mode brouillon.", "warning")
    else:
        flash("Examen introuvable.", "danger")
    return redirect(url_for('admin') + '#exams')


@app.route('/admin/exam/<int:exam_id>/add-question', methods=['POST'])
@admin_required
def admin_exam_add_question(exam_id: int):
    """Add a new question with 4 choices to an exam."""
    q_text = request.form.get('question_text', '').strip()
    if not q_text:
        return jsonify({'error': 'Texte de la question requis'}), 400

    choices = []
    correct_indices = set()
    for val in request.form.getlist('correct_choice'):
        try:
            correct_indices.add(int(val))
        except (TypeError, ValueError):
            pass
    if not correct_indices:
        correct_indices.add(0)
    for i in range(4):
        txt = request.form.get(f'choice_{i}', '').strip()
        if txt:
            choices.append({'answer_text': txt, 'is_correct': 1 if i in correct_indices else 0})

    if not choices:
        return jsonify({'error': 'Au moins une réponse est requise'}), 400

    q_id = exam_mgr.add_question_with_choices(exam_id, q_text, choices)

    if 'image' in request.files:
        f = request.files['image']
        if f and _allowed_img(f.filename):
            ext = f.filename.rsplit('.', 1)[1].lower()
            filename = f"q_{q_id}_{uuid.uuid4().hex[:8]}.{ext}"
            os.makedirs(EXAM_IMAGES_DIR, exist_ok=True)
            f.save(os.path.join(EXAM_IMAGES_DIR, filename))
            exam_mgr.update_question_image(q_id, filename)

    return jsonify({'success': True, 'question_id': q_id})


@app.route('/admin/exam/import-docx', methods=['POST'])
@admin_required
def admin_exam_import_docx():
    """Upload and parse a .docx exam file using a two-pass boundary-aware image extractor."""
    if 'exam_file' not in request.files:
        flash("Aucun fichier sélectionné.", "danger")
        return redirect(url_for('admin') + '#exams')
    f = request.files['exam_file']
    if not f or not f.filename.endswith('.docx'):
        flash("Veuillez sélectionner un fichier Word (.docx) valide.", "danger")
        return redirect(url_for('admin') + '#exams')

    level = exam_mgr.normalize_level(request.form.get('technician_level', 'Level 1'))
    pct_map = {'Level 1': 20, 'Level 2': 40, 'Level 3': 60, 'Level 4': 80, 'Level 5': 100,
               'LEVEL 25%': 20, 'LEVEL 50%': 40, 'LEVEL 75%': 60, 'LEVEL 100%': 80}
    pct = pct_map.get(level, 25)
    title = request.form.get('title', '').strip() or f.filename.replace('.docx', '')

    import tempfile

    temp_dir = tempfile.mkdtemp()
    temp_path = os.path.join(temp_dir, f.filename)
    f.save(temp_path)

    try:
        # Document-structure-aware parser extracts questions, textboxes, and correctly associates images
        parsed = exam_mgr.parse_docx_exam(temp_path, output_images_dir=EXAM_IMAGES_DIR)

        ex_id = exam_mgr.create_exam_with_questions(
            title=title,
            description=f"Importé via admin pour {level}",
            technician_level=level,
            level_percentage=pct,
            source_file=f.filename,
            duration=int(request.form.get('duration', 30)),
            passing_score=_parse_passing_score_from_form(request.form),
            status='draft',
            parsed_questions=parsed
        )

        flash(f"Examen '{title}' importé avec succès ({len(parsed)} questions).", "success")
    except Exception as e:
        logger.exception(f"[EXAM IMPORT] Error: {e}")
        flash(f"Erreur lors de l'import : {e}", "danger")
    finally:
        try:
            os.remove(temp_path)
            os.rmdir(temp_dir)
        except Exception:
            pass

    return redirect(url_for('admin') + '#exams')



@app.route('/admin/exam/question/<int:question_id>/add-answer', methods=['POST'])
@admin_required
def admin_question_add_answer(question_id: int):
    """Add a new answer choice to a QCM question."""
    data = request.get_json(silent=True) or {}
    answer_text = (data.get('answer_text') or '').strip()
    is_correct = int(data.get('is_correct', 0))
    if not answer_text:
        return jsonify({'error': 'Texte de la réponse requis'}), 400
    answer_id = exam_mgr.add_answer_to_question(question_id, answer_text, is_correct)
    return jsonify({'success': True, 'answer_id': answer_id})


@app.route('/admin/exam/answer/<int:answer_id>/delete', methods=['POST'])
@admin_required
def admin_answer_delete(answer_id: int):
    """Delete a specific answer choice."""
    exam_mgr.delete_answer(answer_id)
    return jsonify({'success': True})


@app.route('/admin/exam/answer/<int:answer_id>/update', methods=['POST'])
@admin_required
def admin_answer_update(answer_id: int):
    """Update the text of a specific answer choice."""
    data = request.get_json(silent=True) or {}
    text = (data.get('answer_text') or '').strip()
    if not text:
        return jsonify({'error': 'Texte requis'}), 400
    exam_mgr.update_answer_text(answer_id, text)
    return jsonify({'success': True})


@app.route('/admin/tech-level-override/<int:user_id>', methods=['POST'])
@admin_required
def admin_tech_level_override(user_id: int):
    """Admin/Owner manual technician level override from the admin panel."""
    new_level   = request.form.get('new_level', '').strip()
    reason      = request.form.get('reason', '').strip()
    create_cert = (request.form.get('create_cert') == '1')
    actor       = session.get('username', 'admin')
    ok, msg     = exam_mgr.owner_override_level(
        user_id=user_id,
        new_level=new_level,
        reason=reason,
        owner_username=actor,
        create_cert=create_cert
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin') + '#exams')


@app.route('/vault')
@admin_required
def vault():
    archives = get_vault_files()
    ppes = []
    filled_dir = pma_config.dirs.get("filled", "")
    if os.path.exists(filled_dir):
        for f in os.listdir(filled_dir):
            p = os.path.join(filled_dir, f)
            if os.path.isfile(p):
                ppes.append({
                    "name": f,
                    "size": os.path.getsize(p) // 1024,
                    "date": datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime('%Y-%m-%d %H:%M')
                })

    archives.sort(key=lambda x: x['date'], reverse=True)
    ppes.sort(key=lambda x: x['date'], reverse=True)
    return render_template('vault.html', files=archives, ppes=ppes)

@app.route('/vault/download/<path:filename>')
@admin_required
def vault_download(filename):
    # Security: prevent path traversal
    base_dir     = os.path.join(pma_config.active_base, "Archives")
    safe_path    = os.path.realpath(os.path.join(base_dir, filename))
    base_real    = os.path.realpath(base_dir)
    if not safe_path.startswith(base_real):
        flash("Accès non autorisé.", "danger")
        return redirect(url_for('vault'))
    if os.path.exists(safe_path):
        return send_file(safe_path, as_attachment=True)
    flash("Fichier introuvable.", "danger")
    return redirect(url_for('vault'))

@app.route('/vault/download/ppe/<path:filename>')
@login_required
def download_ppe(filename):
    filled_dir = pma_config.dirs.get('filled', os.path.join(pma_config.active_base, 'PPE_Filled'))
    safe_path  = os.path.realpath(os.path.join(filled_dir, filename))
    base_real  = os.path.realpath(filled_dir)
    if not safe_path.startswith(base_real):
        flash("Accès non autorisé.", "danger")
        return redirect(url_for('vault'))
    if os.path.isfile(safe_path) and os.path.getsize(safe_path) > 0:
        return send_file(safe_path, as_attachment=True)
    flash("Fichier Excel introuvable ou vide.", "danger")
    return redirect(url_for('vault'))


# =============================================================
# USER & TECHNICIAN MANAGEMENT (OWNER ONLY)
# =============================================================

@app.route('/admin/users')
@owner_required
def admin_users():
    users = user_mgr.get_all_users()
    return render_template('users.html', users=users)

@app.route('/admin/users/create', methods=['POST'])
@owner_required
def admin_users_create():
    name = request.form.get('name', '').strip()
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    matricule = request.form.get('matricule', '').strip()
    email = request.form.get('email', '').strip()
    role = request.form.get('role', 'TECHNICIAN').strip()
    shift = request.form.get('shift', 'A').strip()
    technician_level = request.form.get('technician_level', '').strip() or None

    ok, msg, _ = user_mgr.create_user(
        name=name, username=username, password=password,
        role=role, matricule=matricule, shift=shift,
        technician_level=technician_level, email=email
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))

@app.route('/admin/users/edit/<int:user_id>', methods=['POST'])
@owner_required
def admin_users_edit(user_id: int):
    name = request.form.get('name', '').strip()
    username = request.form.get('username', '').strip()
    matricule = request.form.get('matricule', '').strip()
    email = request.form.get('email', '').strip()
    role = request.form.get('role', 'TECHNICIAN').strip()
    shift = request.form.get('shift', 'A').strip()
    # NOTE: technician_level is intentionally NOT read from the edit form.
    # Level is controlled exclusively by exam results.
    # OWNER can override via /training/level-override/<user_id>.

    ok, msg = user_mgr.update_user(
        user_id=user_id, name=name, username=username,
        role=role, matricule=matricule, shift=shift, email=email
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))


@app.route('/training/progression/<int:user_id>')
@admin_required
def tech_progression(user_id: int):
    """Admin/Owner view: technician progression card + level history."""
    progression = exam_mgr.get_technician_progression(user_id)
    if not progression:
        flash("Technicien introuvable.", "danger")
        return redirect(url_for('training'))
    history = exam_mgr.get_technician_level_history(user_id)
    all_exams = exam_mgr.get_all_exams()
    return render_template('tech_progression.html', progression=progression, history=history, all_exams=all_exams)


@app.route('/training/level-override/<int:user_id>', methods=['POST'])
@owner_required
def tech_level_override(user_id: int):
    """OWNER ONLY: manual level override with reason and audit log."""
    new_level = request.form.get('new_level', '').strip()
    reason    = request.form.get('reason', '').strip()
    owner_username = session.get('username', 'owner')

    ok, msg = exam_mgr.owner_override_level(
        user_id=user_id,
        new_level=new_level,
        reason=reason,
        owner_username=owner_username
    )
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('tech_progression', user_id=user_id))

@app.route('/admin/users/reset-password/<int:user_id>', methods=['POST'])
@owner_required
def admin_users_reset_password(user_id: int):
    new_password = request.form.get('new_password', '')
    ok, msg = user_mgr.reset_password(user_id, new_password)
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))

@app.route('/admin/users/toggle/<int:user_id>', methods=['POST'])
@owner_required
def admin_users_toggle(user_id: int):
    ok, msg, _ = user_mgr.toggle_user_status(user_id)
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/delete/<int:user_id>', methods=['POST'])
@owner_required
def admin_users_delete(user_id: int):
    """OWNER ONLY: permanently delete a user account and all associated data."""
    ok, msg = user_mgr.delete_user(user_id)
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))


# =============================================================
# EBM MODULE (OWNER ONLY)
# =============================================================

@app.route('/ebm')
@owner_required
def ebm_dashboard():
    kpis = ebm_mgr.get_kpis()
    return render_template('ebm_dashboard.html', kpis=kpis)

@app.route('/ebm/analytics')
@owner_required
def ebm_analytics():
    kpis = ebm_mgr.get_kpis()
    return render_template('ebm_analytics.html', kpis=kpis)

@app.route('/ebm/validation')
@owner_required
def ebm_validation():
    kpis = ebm_mgr.get_kpis()
    return render_template('ebm_validation.html', kpis=kpis)

@app.route('/ebm/reception')
@owner_required
def ebm_reception():
    kpis = ebm_mgr.get_kpis()
    return render_template('ebm_validation.html', kpis=kpis)

@app.route('/ebm/item/<item_id>/validate', methods=['POST'])
@app.route('/ebm/validation/item/<item_id>', methods=['POST'])
@owner_required
def ebm_item_validate(item_id: str):
    data = request.get_json(silent=True) or request.form
    status = data.get('status', '').strip()
    comment = data.get('comment', '').strip()
    user_name = session.get('name') or session.get('username') or 'Owner'

    allowed_statuses = ['Validé', 'Refusé', 'Livré', 'En cours']
    if status not in allowed_statuses:
        if request.is_json:
            return jsonify({"success": False, "error": f"Statut non valide. Choix: {allowed_statuses}"}), 400
        flash(f"Statut non valide.", "danger")
        return redirect(url_for('ebm_validation'))

    ok = ebm_mgr.set_item_validation(item_id, status, validated_by=user_name, comment=comment)
    if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        if ok:
            kpis = ebm_mgr.get_kpis()
            return jsonify({
                "success": True,
                "item_id": item_id,
                "status": status,
                "kpis": {
                    "validated_count": kpis["validated_count"],
                    "validated_amount": kpis["validated_amount"],
                    "delivered_count": kpis["delivered_count"],
                    "delivered_amount": kpis["delivered_amount"],
                    "committed_count": kpis["committed_count"],
                    "committed_amount": kpis["committed_amount"],
                    "pending_count": kpis["pending_count"],
                    "pending_amount": kpis["pending_amount"],
                    "rejected_count": kpis["rejected_count"],
                    "rejected_amount": kpis["rejected_amount"],
                }
            })
        return jsonify({"success": False, "error": "Échec de l'enregistrement."}), 500

    if ok:
        flash(f"Ligne #{item_id} mise à jour avec succès : {status}.", "success")
    else:
        flash(f"Erreur lors de la mise à jour de la ligne #{item_id}.", "danger")
    return redirect(url_for('ebm_validation'))

@app.route('/ebm/item/<item_id>/reset', methods=['POST'])
@owner_required
def ebm_item_reset(item_id: str):
    ok = ebm_mgr.remove_item_validation(item_id)
    if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({"success": ok, "item_id": item_id})
    flash(f"Statut réinitialisé pour la ligne #{item_id}.", "info")
    return redirect(url_for('ebm_validation'))

@app.route('/ebm/plan-action')
@owner_required
def ebm_plan_action():
    plans = ebm_mgr.get_action_plans()
    return render_template('ebm_plan_action.html', plans=plans)

@app.route('/ebm/plan-action/add', methods=['POST'])
@owner_required
def ebm_plan_action_add():
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    responsible = request.form.get('responsible', '').strip()
    due_date = request.form.get('due_date', '').strip()
    priority = request.form.get('priority', 'Medium')
    if title:
        ebm_mgr.add_action_plan(title, description, responsible, due_date, priority)
        flash("Action EBM ajoutée avec succès.", "success")
    else:
        flash("Le titre de l'action est obligatoire.", "danger")
    return redirect(url_for('ebm_plan_action'))

@app.route('/ebm/plan-action/toggle/<int:plan_id>', methods=['POST'])
@owner_required
def ebm_plan_action_toggle(plan_id: int):
    ok, new_st = ebm_mgr.toggle_action_plan(plan_id)
    flash(f"Statut de l'action : {new_st}", "success" if ok else "danger")
    return redirect(url_for('ebm_plan_action'))

@app.route('/ebm/plan-action/delete/<int:plan_id>', methods=['POST'])
@owner_required
def ebm_plan_action_delete(plan_id: int):
    ebm_mgr.delete_action_plan(plan_id)
    flash("Action EBM supprimée.", "success")
    return redirect(url_for('ebm_plan_action'))

@app.route('/ebm/settings')
@owner_required
def ebm_settings():
    active_file = ebm_mgr.get_active_excel_path()
    return render_template('ebm_settings.html', active_file=active_file)

@app.route('/ebm/settings/upload', methods=['POST'])
@owner_required
def ebm_settings_upload():
    f = request.files.get('ebm_file')
    if f and f.filename:
        safe_name = f.filename.replace(" ", "_")
        dest_path = os.path.join(ebm_mgr.uploads_dir, safe_name)
        f.save(dest_path)
        ebm_mgr.set_setting("dashboard_ebm", dest_path)
        flash(f"Fichier EBM '{safe_name}' importé et activé avec succès.", "success")
    else:
        flash("Veuillez sélectionner un fichier Excel valide.", "danger")
    return redirect(url_for('ebm_settings'))


# =============================================================
# PASSATION DE SHIFT MODULE (OWNER ONLY)
# =============================================================

@app.route('/passation')
@login_required
def passation_dashboard():
    passations = passation_mgr.get_passations()
    return render_template('passation_dashboard.html', passations=passations)

@app.route('/passation/new')
@login_required
def passation_new():
    questions = passation_mgr.get_questions(active_only=True)
    return render_template('passation_form.html', questions=questions)

@app.route('/passation/save', methods=['POST'])
@login_required
def passation_save():
    shift = request.form.get('shift', '')
    target_shift = request.form.get('target_shift', '')
    zone_name = request.form.get('zone_name', '')
    tech_name = request.form.get('technician_name', '') or session.get('name', '')
    tech_mat = request.form.get('technician_matricule', '') or session.get('matricule', '')
    remarks = request.form.get('remarks', '')

    answers = {}
    for key, val in request.form.items():
        if key.startswith('question_'):
            try:
                qid = int(key.replace('question_', ''))
                answers[qid] = val
            except ValueError:
                pass

    pass_id = passation_mgr.create_passation(
        user_id=session.get('user_id'),
        technician_name=tech_name,
        technician_matricule=tech_mat,
        shift=shift,
        target_shift=target_shift,
        zone_name=zone_name,
        remarks=remarks,
        answers=answers
    )
    flash(f"Passation de shift #{pass_id} enregistrée avec succès.", "success")
    return redirect(url_for('passation_dashboard'))

@app.route('/passation/<int:pass_id>')
@login_required
def passation_detail(pass_id: int):
    detail = passation_mgr.get_passation_detail(pass_id)
    if not detail:
        flash("Passation introuvable.", "danger")
        return redirect(url_for('passation_dashboard'))
    return render_template('passation_detail.html', passation=detail)

@app.route('/passation/export/<int:pass_id>')
@login_required
def passation_export(pass_id: int):
    out_file = passation_mgr.export_passation_excel(pass_id)
    if out_file and os.path.isfile(out_file):
        return send_file(out_file, as_attachment=True, download_name=os.path.basename(out_file))
    flash("Erreur lors de la génération du rapport Excel de passation.", "danger")
    return redirect(url_for('passation_dashboard'))

@app.route('/passation/<int:pass_id>/delete', methods=['POST'])
@admin_required
def passation_delete(pass_id: int):
    is_ajax = (
        request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )
    ok = passation_mgr.delete_passation(pass_id)
    if is_ajax:
        if not ok:
            return jsonify({'success': False, 'message': f"Passation #{pass_id} introuvable."}), 404
        return jsonify({'success': True, 'id': pass_id, 'message': f"Passation #{pass_id} supprimée avec succès."})
    if ok:
        flash(f"Passation #{pass_id} supprimée avec succès.", "success")
    else:
        flash(f"Passation #{pass_id} introuvable.", "warning")
    return redirect(url_for('passation_dashboard'))

@app.route('/api/passation/<int:pass_id>/delete', methods=['POST', 'DELETE'])
@admin_required
def api_passation_delete(pass_id: int):
    ok = passation_mgr.delete_passation(pass_id)
    if not ok:
        return jsonify({'success': False, 'message': f"Passation #{pass_id} introuvable."}), 404
    return jsonify({'success': True, 'id': pass_id, 'message': f"Passation #{pass_id} supprimée avec succès."})

@app.route('/passation/questions')
@admin_required
def passation_questions():
    questions = passation_mgr.get_questions(active_only=False)
    return render_template('passation_questions.html', questions=questions)

@app.route('/passation/questions/add', methods=['POST'])
@admin_required
def passation_question_add():
    text = request.form.get('text', '').strip()
    category = request.form.get('category', 'Général').strip()
    qtype = request.form.get('type', 'CHOICE').strip()
    options = request.form.get('options', '').strip()
    if text:
        passation_mgr.add_question(text, category, qtype, options)
        flash("Point de passation ajouté.", "success")
    else:
        flash("Le texte de la question est obligatoire.", "danger")
    return redirect(url_for('passation_questions'))

@app.route('/passation/questions/edit/<int:qid>', methods=['POST'])
@admin_required
def passation_question_edit(qid: int):
    text = request.form.get('text', '').strip()
    category = request.form.get('category', 'Général').strip()
    qtype = request.form.get('type', 'CHOICE').strip()
    options = request.form.get('options', '').strip()
    sort_order = int(request.form.get('sort_order', 1))
    if text:
        ok = passation_mgr.update_question(qid, text, category, qtype, options, sort_order)
        flash("Point de passation modifié avec succès.", "success" if ok else "danger")
    else:
        flash("Le texte de la question est obligatoire.", "danger")
    return redirect(url_for('passation_questions'))

@app.route('/passation/questions/delete/<int:qid>', methods=['POST'])
@admin_required
def passation_question_delete(qid: int):
    ok = passation_mgr.delete_question(qid)
    flash("Point de passation supprimé.", "success" if ok else "danger")
    return redirect(url_for('passation_questions'))

@app.route('/passation/questions/toggle/<int:qid>', methods=['POST'])
@admin_required
def passation_question_toggle(qid: int):
    ok, _ = passation_mgr.toggle_question(qid)
    flash("Statut de la question mis à jour.", "success" if ok else "danger")
    return redirect(url_for('passation_questions'))

@app.route('/admin')
@admin_required
def admin():
    excel_path     = pma_config.get_last_excel_path()
    schedule_files = pma_config.list_schedule_files()
    sap_codes      = ima_db.get_sap_codes_enriched()
    if not sap_codes and pma_config.get_all_excel_paths():
        try:
            sync_sap_from_excels()
            sap_codes = ima_db.get_sap_codes_enriched()
        except Exception:
            pass
    asp_codes      = sap_codes
    sap_dir        = os.path.join(pma_config.active_base, "sap_excels")
    sap_excel_files = sorted([
        fn for fn in os.listdir(sap_dir)
        if fn.lower().endswith((".xlsx", ".xlsm", ".xls")) and not fn.startswith("~$")
    ]) if os.path.isdir(sap_dir) else []
    all_techs      = tech_db.get_dashboard_summary()
    shift_config   = pma_config.get_shift_passwords()
    email_config   = pma_config.load_json(os.path.join(pma_config.active_base, "email_config.json"))

    ppe_dir       = pma_config.dirs.get('ppe', os.path.join(pma_config.active_base, 'PPE_Templates'))
    ppe_templates = list_all_templates(ppe_dir)
    checklists    = checklist_mgr.get_all_definitions_admin()
    chk_history   = checklist_mgr.get_execution_history(limit=30)

    # Load all signatures/validation history from Excel schedules
    de = DataEngine()
    signatures = []
    for fp in pma_config.get_all_excel_paths():
        try:
            sigs = de.get_excel_signatures(fp)
            for s in sigs:
                s['file'] = os.path.basename(fp)
            signatures.extend(sigs)
        except Exception:
            pass
    signatures.reverse()

    # Exam management data for admin panel
    _maybe_sync_exam_notifications(force=True)
    all_exams_admin = exam_mgr.get_all_exams(role='ADMIN')
    technicians_for_override = exam_mgr.get_all_technicians_for_override()
    exam_policy = exam_mgr.get_exam_policy()
    exam_eligibility = exam_mgr.get_technician_exam_eligibility()
    exam_followups = exam_mgr.get_exam_followups()

    # Build technicians list for the Techniciens panel (name, matricule, shift)
    technicians = tech_db.get_dashboard_summary()

    # Attendance, Leaves & Missing Badges Data for admin panel
    now_dt = datetime.datetime.now()
    cur_year = now_dt.year
    cur_month = now_dt.month
    attendance_techs = attendance_mgr.get_all_technicians()
    attendance_stats = attendance_mgr.get_statistics(year=cur_year, month=cur_month)
    attendance_records = attendance_mgr.get_attendance_records(year=cur_year, month=cur_month, limit=150)
    leave_records = attendance_mgr.get_leaves(year=cur_year, limit=100)
    badge_records = attendance_mgr.get_missing_badges(year=cur_year, limit=100)

    return render_template(
        'admin.html',
        excel_path=excel_path,
        schedule_files=schedule_files,
        asp_codes=asp_codes,
        sap_excel_files=sap_excel_files,
        all_techs=all_techs,
        technicians=technicians,
        ppe_templates=ppe_templates,
        checklists=checklists,
        checklist_history=chk_history,
        exec_history=checklist_mgr.get_execution_history(limit=200),
        shift_config=shift_config,
        email_config=email_config,
        signatures=signatures,
        all_exams_admin=all_exams_admin,
        technicians_for_override=technicians_for_override,
        exam_policy=exam_policy,
        exam_eligibility=exam_eligibility,
        exam_followups=exam_followups,
        today=datetime.date.today().isoformat(),
        attendance_stats=attendance_stats,
        attendance_records=attendance_records,
        leave_records=leave_records,
        badge_records=badge_records,
        attendance_techs=attendance_techs,
        cur_year=cur_year,
        cur_month=cur_month,
        org_tree=org_mgr.get_org_tree(),
        org_assignments=org_mgr.get_all_assignments(),
        org_unassigned=org_mgr.get_unassigned_users(),
        org_levels=POSITION_LEVELS,
        org_history=org_mgr.get_assignment_history(limit=50),
        org_groups_teams=org_mgr.get_groups_and_teams(),
        admin_docs=doc_mgr.get_all_documents(active_only=False),
        hierarchy_overview=build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base),
        all_machines=ima_db.get_all_machines(),
        preventive_candidates=_get_preventive_candidates()
    )

@app.route('/admin/credentials', methods=['POST'])
@admin_required
def admin_credentials():
    u = request.form.get('username', '').strip()
    p = request.form.get('password', '').strip()
    if u and p:
        pma_config.save_json(os.path.join(pma_config.active_base, "admin_config.json"), {"username": u, "password": p})
        ima_config.set_admin_credentials(u, p)
        # Invalidate any other active admin sessions
        owner_security.invalidate_all_admin_sessions()
        # Keep acting admin session valid by updating their login timestamp
        session['login_time'] = time.time()
        flash("Identifiants Administrateur mis à jour avec succès.", "success")
    else:
        flash("Nom d'utilisateur et mot de passe requis.", "danger")
    return redirect(url_for('admin'))

@app.route('/admin/shifts', methods=['POST'])
@admin_required
def admin_shifts():
    a = request.form.get('A', '')
    b = request.form.get('B', '')
    c = request.form.get('C', '')
    pma_config.save_json(os.path.join(pma_config.active_base, "shift_config.json"), {"A": a, "B": b, "C": c})
    flash("Mots de passe des équipes mis à jour.", "success")
    return redirect(url_for('admin'))

@app.route('/admin/email', methods=['POST'])
@admin_required
def admin_email():
    s = request.form.get('sender', '')
    p = request.form.get('password', '')
    r = request.form.get('recipient', '')
    pma_config.save_json(os.path.join(pma_config.active_base, "email_config.json"), {"sender": s, "password": p, "recipient": r})
    flash("Configuration email mise à jour.", "success")
    return redirect(url_for('admin'))

@app.route('/admin/asp-code/add', methods=['POST'])
@admin_required
def admin_asp_add():
    c = request.form.get('code', '').strip()
    d = request.form.get('description', '').strip()
    m = request.form.get('machine_id', '').strip()
    if c and d:
        ima_db.add_sap_code(c, d, machine_id=m, source_file='Manuel')
        flash("Code SAP ajouté.", "success")
    else:
        flash("Code SAP et description requis.", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/asp-code/<code>/delete', methods=['POST'])
@admin_required
def admin_asp_delete(code):
    try:
        ima_db.delete_sap_code(code)
        flash(f"Code SAP '{code}' supprimé.", "success")
    except Exception as e:
        flash(f"Erreur lors de la suppression : {e}", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/ppe-template', methods=['POST'])
@admin_required
def admin_ppe_upload():
    file     = request.files.get('ppe_file')
    key_name = request.form.get('template_name', '').strip()
    if not file or not file.filename:
        flash("Aucun fichier sélectionné.", "danger")
        return redirect(url_for('admin'))
    if not key_name:
        key_name = os.path.splitext(file.filename)[0]
    # Keep original extension
    orig_ext  = os.path.splitext(file.filename)[1].lower() or '.xlsx'
    safe_name = key_name.replace('/', '_').replace('\\', '_').strip() + orig_ext
    dest      = os.path.join(pma_config.dirs.get('ppe', pma_config.active_base), safe_name)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    file.save(dest)
    flash(f"Template PPE '{safe_name}' uploadé avec succès.", "success")
    return redirect(url_for('admin'))

@app.route('/admin/ppe-template/<path:filename>/delete', methods=['POST'])
@admin_required
def admin_ppe_delete(filename):
    ppe_dir   = pma_config.dirs.get('ppe', os.path.join(pma_config.active_base, 'PPE_Templates'))
    safe_path = os.path.realpath(os.path.join(ppe_dir, filename))
    base_real = os.path.realpath(ppe_dir)
    if not safe_path.startswith(base_real):
        flash("Opération non autorisée.", "danger")
        return redirect(url_for('admin'))
    if os.path.exists(safe_path):
        os.remove(safe_path)
        flash(f"Template '{filename}' supprimé.", "success")
    else:
        flash("Fichier introuvable.", "danger")
    return redirect(url_for('admin'))

@app.route('/admin/tech/add', methods=['POST'])
@admin_required
def admin_tech_add():
    name  = request.form.get('name', '').strip()
    mat   = request.form.get('matricule', '').strip()
    shift = request.form.get('shift', '').strip()
    if not name or not mat:
        flash("Nom et matricule requis.", "danger")
        return redirect(url_for('admin'))
    if tech_db.get_profile(mat):
        flash(f"Un technicien avec le matricule {mat} existe déjà.", "warning")
        return redirect(url_for('admin'))
    tech_db.update_tech({
        "name":      name,
        "matricule": mat,
        "shift":     shift,
        "hire_date": "",
        "exams":     []
    })
    flash(f"Technicien {name} ajouté avec succès.", "success")
    return redirect(url_for('admin'))

@app.route('/admin/tech/<matricule>/delete', methods=['POST'])
@admin_required
def admin_tech_delete(matricule):
    safe_mat = str(matricule).replace('/', '_').replace('\\', '_').strip()
    path = os.path.join(tech_db.tech_dir, f"{safe_mat}.json")
    if os.path.exists(path):
        os.remove(path)
        flash(f"Technicien {matricule} supprimé.", "success")
    else:
        flash("Technicien introuvable.", "danger")
    return redirect(url_for('admin'))


# =============================================================
# TECHNICIAN ATTENDANCE, LEAVES & MISSING BADGE ROUTES
# =============================================================

@app.route('/admin/attendance/record', methods=['POST'])
@admin_required
def admin_attendance_record():
    """Records or updates daily attendance (weekday or weekend)."""
    data = request.get_json(silent=True) or request.form
    try:
        tech_id = int(data.get('technician_id', 0))
        date_str = str(data.get('date', '')).strip()
        if not tech_id or not date_str:
            if request.is_json:
                return jsonify({'error': 'Technicien et date requis'}), 400
            flash("Technicien et date requis.", "danger")
            return redirect(url_for('admin') + '#attendance')

        status = data.get('status', 'PRESENT').strip().upper()
        arr = data.get('arrival_time', '06:00').strip()
        dep = data.get('departure_time', '14:00').strip()
        hw_raw = data.get('hours_worked')
        hw = float(hw_raw) if hw_raw not in (None, '') else None
        notes = data.get('notes', '').strip()
        user_name = session.get('user', 'Admin')

        res = attendance_mgr.record_attendance(
            technician_id=tech_id,
            date=date_str,
            status=status,
            arrival_time=arr,
            departure_time=dep,
            hours_worked=hw,
            notes=notes,
            created_by=user_name
        )

        if request.is_json:
            return jsonify({'success': True, 'record': res})

        flash(f"Pointage enregistré avec succès pour {res['technician']} le {date_str}.", "success")
    except Exception as e:
        logger.error(f"[Attendance] Error saving record: {e}")
        if request.is_json:
            return jsonify({'error': str(e)}), 400
        flash(f"Erreur lors de l'enregistrement: {e}", "danger")

    return redirect(url_for('admin') + '#attendance')


@app.route('/admin/attendance/delete/<int:record_id>', methods=['POST'])
@admin_required
def admin_attendance_delete(record_id: int):
    """Deletes an attendance record."""
    ok = attendance_mgr.delete_attendance(record_id)
    if request.is_json:
        return jsonify({'success': ok})
    if ok:
        flash("Pointage supprimé.", "success")
    else:
        flash("Pointage introuvable.", "warning")
    return redirect(url_for('admin') + '#attendance')


@app.route('/admin/attendance/leave/record', methods=['POST'])
@admin_required
def admin_attendance_leave_record():
    """Registers a leave (Congé) or authorized permission/absence."""
    data = request.get_json(silent=True) or request.form
    try:
        tech_id = int(data.get('technician_id', 0))
        leave_type = data.get('leave_type', 'CONGE').strip().upper()
        start_date = data.get('start_date', '').strip()
        end_date = data.get('end_date', start_date).strip() or start_date
        duration = float(data.get('duration_days', 1.0) or 1.0)
        start_time = data.get('start_time', '').strip() or None
        end_time = data.get('end_time', '').strip() or None
        reason = data.get('reason', '').strip()
        notes = data.get('notes', '').strip()
        approved_by = session.get('user', 'Admin')

        if not tech_id or not start_date or not reason:
            if request.is_json:
                return jsonify({'error': 'Technicien, date début et motif obligatoires'}), 400
            flash("Technicien, date de début et motif requis.", "danger")
            return redirect(url_for('admin') + '#attendance')

        res = attendance_mgr.record_leave(
            technician_id=tech_id,
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            duration_days=duration,
            reason=reason,
            start_time=start_time,
            end_time=end_time,
            approved_by=approved_by,
            notes=notes
        )

        if request.is_json:
            return jsonify({'success': True, 'leave': res})

        label = "Congé" if leave_type == "CONGE" else ("Permission" if leave_type == "PERMISSION" else leave_type)
        flash(f"{label} enregistré avec succès ({duration} jour(s)) pour {res['technician']}.", "success")
    except Exception as e:
        logger.error(f"[Attendance] Error saving leave: {e}")
        if request.is_json:
            return jsonify({'error': str(e)}), 400
        flash(f"Erreur enregistrement congé/permission: {e}", "danger")

    return redirect(url_for('admin') + '#attendance')


@app.route('/admin/attendance/leave/delete/<int:leave_id>', methods=['POST'])
@admin_required
def admin_attendance_leave_delete(leave_id: int):
    """Deletes a leave or permission record."""
    ok = attendance_mgr.delete_leave(leave_id)
    if request.is_json:
        return jsonify({'success': ok})
    if ok:
        flash("Enregistrement de congé/permission supprimé.", "success")
    else:
        flash("Enregistrement introuvable.", "warning")
    return redirect(url_for('admin') + '#attendance')


@app.route('/admin/attendance/badge/record', methods=['POST'])
@admin_required
def admin_attendance_badge_record():
    """Records a missing badge incident (forgot to badge entry/exit)."""
    data = request.get_json(silent=True) or request.form
    try:
        tech_id = int(data.get('technician_id', 0))
        date_str = str(data.get('date', '')).strip()
        badge_type = data.get('badge_type', 'ENTREE').strip().upper()
        real_time = data.get('real_time', '').strip()
        shift = data.get('shift', '').strip() or None
        reason = data.get('reason', '').strip()
        notes = data.get('notes', '').strip()

        if not tech_id or not date_str or not reason:
            if request.is_json:
                return jsonify({'error': 'Technicien, date et motif requis'}), 400
            flash("Technicien, date et motif requis.", "danger")
            return redirect(url_for('admin') + '#attendance')

        res = attendance_mgr.record_missing_badge(
            technician_id=tech_id,
            date=date_str,
            badge_type=badge_type,
            real_time=real_time,
            shift=shift,
            reason=reason,
            notes=notes
        )

        if request.is_json:
            return jsonify({'success': True, 'badge': res})

        flash(f"Incident de manque de badgage enregistré pour {res['technician']}.", "success")
    except Exception as e:
        logger.error(f"[Attendance] Error saving missing badge: {e}")
        if request.is_json:
            return jsonify({'error': str(e)}), 400
        flash(f"Erreur enregistrement manque de badgage: {e}", "danger")

    return redirect(url_for('admin') + '#attendance')


@app.route('/admin/attendance/badge/regularize/<int:badge_id>', methods=['POST'])
@admin_required
def admin_attendance_badge_regularize(badge_id: int):
    """Marks a missing badge incident as regularized/corrected."""
    data = request.get_json(silent=True) or request.form
    notes = data.get('notes', '').strip()
    user_name = session.get('user', 'Admin')
    ok = attendance_mgr.regularize_missing_badge(badge_id, regularized_by=user_name, notes=notes)
    if request.is_json:
        return jsonify({'success': ok})
    if ok:
        flash("Oubli de badgage régularisé avec succès.", "success")
    else:
        flash("Enregistrement introuvable.", "warning")
    return redirect(url_for('admin') + '#attendance')


@app.route('/admin/attendance/badge/delete/<int:badge_id>', methods=['POST'])
@admin_required
def admin_attendance_badge_delete(badge_id: int):
    """Deletes a missing badge record."""
    ok = attendance_mgr.delete_missing_badge(badge_id)
    if request.is_json:
        return jsonify({'success': ok})
    if ok:
        flash("Enregistrement de manque de badgage supprimé.", "success")
    else:
        flash("Enregistrement introuvable.", "warning")
    return redirect(url_for('admin') + '#attendance')


@app.route('/api/admin/attendance/stats')
@admin_required
def api_admin_attendance_stats():
    """Returns live JSON statistics for filters (year, month, technician_id)."""
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    tech_id = request.args.get('technician_id', type=int)
    stats = attendance_mgr.get_statistics(technician_id=tech_id, month=month, year=year)
    return jsonify(stats)


@app.route('/api/admin/attendance/records')
@admin_required
def api_admin_attendance_records():
    """Returns filtered JSON attendance records."""
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    tech_id = request.args.get('technician_id', type=int)
    status = request.args.get('status')
    wk_only = request.args.get('weekend_only') in ('1', 'true', 'True')
    recs = attendance_mgr.get_attendance_records(
        technician_id=tech_id,
        month=month,
        year=year,
        status=status,
        weekend_only=wk_only,
        limit=500
    )
    return jsonify({'records': recs})


@app.route('/api/admin/attendance/leaves')
@admin_required
def api_admin_attendance_leaves():
    """Returns filtered JSON leaves."""
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    tech_id = request.args.get('technician_id', type=int)
    ltype = request.args.get('leave_type')
    leaves = attendance_mgr.get_leaves(technician_id=tech_id, leave_type=ltype, year=year, month=month)
    return jsonify({'leaves': leaves})


@app.route('/api/admin/attendance/badges')
@admin_required
def api_admin_attendance_badges():
    """Returns filtered JSON missing badges."""
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    tech_id = request.args.get('technician_id', type=int)
    is_reg = request.args.get('is_regularized', type=int)
    badges = attendance_mgr.get_missing_badges(technician_id=tech_id, is_regularized=is_reg, year=year, month=month)
    return jsonify({'badges': badges})


@app.route('/admin/attendance/export')
@admin_required
def admin_attendance_export():
    """Exports complete attendance dossier as a styled multi-sheet Excel file."""
    year = request.args.get('year', type=int) or datetime.date.today().year
    month = request.args.get('month', type=int)
    tech_id = request.args.get('technician_id', type=int)

    output = attendance_mgr.export_to_excel(year=year, month=month, technician_id=tech_id)
    period_tag = f"{year}_{month:02d}" if month else f"{year}"
    filename = f"SEBN_TN_Suivi_Presence_{period_tag}.xlsx"

    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

# =============================================================
# ORGANIZATIONAL CHART & EMPLOYEE STRUCTURE (ORGANIGRAMME)
# =============================================================

@app.route('/organigramme')
@login_required
def organigramme_view():
    """
    Universal Organizational Chart page.
    Visible to ALL authenticated users (Owner, Admin, Technicians).
    - Technicians view in read-only mode (no edit/add/delete/move actions).
    - Owner and Admin have full editing, promotion, transfer, and assignment capabilities.
    """
    user_role = str(session.get('role', '')).upper().strip()
    is_admin_or_owner = user_role in ('OWNER', 'ADMIN', 'ADMINISTRATEUR', 'PROPRIETAIRE', 'PROPRIÉTAIRE')

    tree_data = org_mgr.get_org_tree()
    all_asgns = org_mgr.get_all_assignments()
    unassigned = org_mgr.get_unassigned_users() if is_admin_or_owner else []
    history = org_mgr.get_assignment_history(limit=50)
    groups_teams = org_mgr.get_groups_and_teams()
    sections = org_mgr.get_sections()

    return render_template(
        'organigramme.html',
        is_admin_or_owner=is_admin_or_owner,
        user_role=user_role,
        tree=tree_data,
        assignments=all_asgns,
        unassigned=unassigned,
        history=history,
        groups_teams=groups_teams,
        position_levels=POSITION_LEVELS,
        org_sections=sections
    )


@app.route('/api/org/tree')
@login_required
def api_org_tree():
    """Returns organizational hierarchy tree, shift groupings and summary statistics."""
    tree = org_mgr.get_org_tree()
    return jsonify(tree)


@app.route('/api/org/employees')
@login_required
def api_org_employees():
    """Returns filtered list of all employees in the organizational chart."""
    shift = request.args.get('shift', 'ALL')
    pos_level = request.args.get('position_level', 'ALL')
    group = request.args.get('group_name', '')
    team = request.args.get('team_name', '')
    search = request.args.get('search', '')

    filters = {
        'shift': shift,
        'position_level': pos_level,
        'group_name': group,
        'team_name': team,
        'search': search,
        'is_active': 1
    }
    employees = org_mgr.get_all_assignments(filters)
    return jsonify({'employees': employees})


@app.route('/api/org/employee/<int:assignment_id>')
@login_required
def api_org_employee_detail(assignment_id: int):
    """Returns detailed information and assignment history for a single employee."""
    emp = org_mgr.get_assignment_by_id(assignment_id)
    if not emp:
        return jsonify({'error': 'Employé introuvable'}), 404

    history = org_mgr.get_assignment_history(assignment_id=assignment_id, limit=20)
    return jsonify({'employee': emp, 'history': history})


@app.route('/api/org/unassigned')
@admin_required
def api_org_unassigned():
    """Returns active users not yet assigned to the organizational chart."""
    users = org_mgr.get_unassigned_users()
    return jsonify({'unassigned_users': users})


def _save_org_photo_file(file_storage, matricule_hint: str = "emp") -> Optional[str]:
    """Validate and save an uploaded profile picture into Technicians/photos."""
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return None
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ('.png', '.jpg', '.jpeg', '.webp', '.gif'):
        return None
    safe_mat = re.sub(r'[^A-Za-z0-9_-]', '_', str(matricule_hint or 'emp')).strip('_') or 'emp'
    photo_dir = os.path.join(pma_config.active_base, "Technicians", "photos")
    os.makedirs(photo_dir, exist_ok=True)
    filename = f"org_{safe_mat}_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext}"
    file_storage.save(os.path.join(photo_dir, filename))
    return filename


@app.route('/api/org/assign', methods=['POST'])
@admin_required
def api_org_assign():
    """
    Assigns an existing user or creates a new employee assignment in the organizational structure.
    Strictly restricted to Admin and Owner in backend.
    """
    data = request.get_json(silent=True) or request.form
    try:
        raw_uid = data.get('user_id')
        user_id = int(raw_uid) if raw_uid and str(raw_uid).isdigit() and int(raw_uid) > 0 else None
    except Exception:
        user_id = None

    full_name = str(data.get('full_name', '')).strip()
    matricule = str(data.get('matricule', '')).strip()
    pos_level = str(data.get('position_level', '')).strip().upper()
    job_title = str(data.get('job_title', '')).strip()
    shift = str(data.get('shift', 'NOT_ASSIGNED')).strip().upper()
    parent_id = data.get('parent_id')
    if parent_id and str(parent_id).strip() != '':
        try:
            parent_id = int(parent_id)
            if parent_id <= 0:
                parent_id = None
        except Exception:
            parent_id = None
    else:
        parent_id = None

    group_name = str(data.get('group_name', '')).strip()
    team_name = str(data.get('team_name', '')).strip()
    hire_date = str(data.get('hire_date', '')).strip()
    notes = str(data.get('notes', '')).strip()
    changed_by = session.get('user', 'Admin')

    if not user_id and not full_name:
        return jsonify({'success': False, 'message': 'Veuillez sélectionner un compte ou renseigner le nom de l\'employé.'}), 400
    valid_sections = org_mgr.get_sections_map()
    if not pos_level or pos_level not in valid_sections:
        return jsonify({'success': False, 'message': 'Section / niveau hiérarchique invalide.'}), 400
    if not job_title:
        return jsonify({'success': False, 'message': 'L\'intitulé du poste est obligatoire.'}), 400

    photo_filename = _save_org_photo_file(request.files.get('photo_file'), matricule or full_name or 'emp')

    ok, msg, asgn_id = org_mgr.assign_employee(
        user_id=user_id,
        position_level=pos_level,
        job_title=job_title,
        shift=shift,
        parent_id=parent_id,
        group_name=group_name,
        team_name=team_name,
        hire_date=hire_date,
        notes=notes,
        full_name=full_name,
        matricule=matricule,
        photo=photo_filename,
        changed_by=changed_by
    )

    if ok:
        flash(msg, "success")
        return jsonify({'success': True, 'message': msg, 'assignment_id': asgn_id, 'photo': photo_filename})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/update', methods=['POST'])
@admin_required
def api_org_update():
    """
    Updates an employee's name, matricule, position, shift, superior, group, or hiring date.
    Strictly restricted to Admin and Owner in backend.
    """
    data = request.get_json(silent=True) or request.form
    try:
        asgn_id = int(data.get('assignment_id')) if data.get('assignment_id') else None
    except Exception:
        asgn_id = None

    full_name = str(data.get('full_name', '')).strip()
    matricule = str(data.get('matricule', '')).strip()
    pos_level = str(data.get('position_level', '')).strip().upper()
    job_title = str(data.get('job_title', '')).strip()
    shift = str(data.get('shift', 'NOT_ASSIGNED')).strip().upper()
    parent_id = data.get('parent_id')
    if parent_id and str(parent_id).strip() != '':
        try:
            parent_id = int(parent_id)
            if parent_id <= 0:
                parent_id = None
        except Exception:
            parent_id = None
    else:
        parent_id = None

    group_name = str(data.get('group_name', '')).strip()
    team_name = str(data.get('team_name', '')).strip()
    hire_date = str(data.get('hire_date', '')).strip()
    notes = str(data.get('notes', '')).strip()
    changed_by = session.get('user', 'Admin')

    if not asgn_id:
        return jsonify({'success': False, 'message': 'Identifiant d\'affectation manquant.'}), 400
    valid_sections = org_mgr.get_sections_map()
    if not pos_level or pos_level not in valid_sections:
        return jsonify({'success': False, 'message': 'Section / niveau hiérarchique invalide.'}), 400
    if not job_title:
        return jsonify({'success': False, 'message': 'L\'intitulé du poste est obligatoire.'}), 400

    photo_filename = _save_org_photo_file(request.files.get('photo_file'), matricule or full_name or str(asgn_id))
    remove_photo = str(data.get('remove_photo', '')).strip().lower() in ('1', 'true', 'yes', 'on')

    ok, msg = org_mgr.update_assignment(
        assignment_id=asgn_id,
        position_level=pos_level,
        job_title=job_title,
        shift=shift,
        parent_id=parent_id,
        group_name=group_name,
        team_name=team_name,
        hire_date=hire_date,
        notes=notes,
        full_name=full_name,
        matricule=matricule,
        photo=photo_filename,
        remove_photo=remove_photo,
        changed_by=changed_by
    )

    if ok:
        flash(msg, "success")
        return jsonify({'success': True, 'message': msg, 'photo': photo_filename})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/move', methods=['POST'])
@admin_required
def api_org_move():
    """
    Quick action to change an employee's shift (e.g. Shift A -> Shift B)
    or change their direct supervisor.
    Strictly restricted to Admin and Owner in backend.
    """
    data = request.get_json(silent=True) or request.form
    try:
        asgn_id = int(data.get('assignment_id')) if data.get('assignment_id') else None
    except Exception:
        asgn_id = None

    new_shift = data.get('new_shift')
    new_parent_id = data.get('new_parent_id')
    if new_parent_id is not None and str(new_parent_id).strip() != '':
        try:
            new_parent_id = int(new_parent_id)
        except Exception:
            new_parent_id = None
    else:
        new_parent_id = None

    changed_by = session.get('user', 'Admin')

    if not asgn_id:
        return jsonify({'success': False, 'message': 'Affectation introuvable.'}), 400

    ok, msg = org_mgr.move_employee(
        assignment_id=asgn_id,
        new_shift=new_shift,
        new_parent_id=new_parent_id,
        changed_by=changed_by
    )

    if ok:
        return jsonify({'success': True, 'message': msg})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/remove', methods=['POST'])
@admin_required
def api_org_remove():
    """
    Removes an employee from the organizational chart without deleting their user account.
    Strictly restricted to Admin and Owner in backend.
    """
    data = request.get_json(silent=True) or request.form
    try:
        asgn_id = int(data.get('assignment_id')) if data.get('assignment_id') else None
    except Exception:
        asgn_id = None

    changed_by = session.get('user', 'Admin')

    if not asgn_id:
        return jsonify({'success': False, 'message': 'Identifiant d\'affectation manquant.'}), 400

    ok, msg = org_mgr.remove_from_org(asgn_id, changed_by=changed_by)
    if ok:
        flash(msg, "info")
        return jsonify({'success': True, 'message': msg})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/sections', methods=['GET'])
@login_required
def api_org_sections_list():
    """Return all organizational sections (built-in + manually added custom sections)."""
    return jsonify({'sections': org_mgr.get_sections()})


@app.route('/api/org/sections', methods=['POST'])
@admin_required
def api_org_sections_add():
    """Manually add a new organizational section (e.g. Planner, Méthodes, Support)."""
    data = request.get_json(silent=True) or request.form
    label = str(data.get('label', '')).strip()
    rank = data.get('rank', 6)
    color = str(data.get('color', '#4338CA')).strip()
    icon = str(data.get('icon', 'fa-solid fa-layer-group')).strip()
    ok, msg, sec = org_mgr.add_section(label=label, rank=rank, color=color, icon=icon)
    if ok:
        flash(msg, "success")
        return jsonify({'success': True, 'message': msg, 'section': sec})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/sections/<int:section_id>/delete', methods=['POST'])
@admin_required
def api_org_sections_delete(section_id: int):
    """Delete a custom organizational section if unused."""
    ok, msg = org_mgr.delete_section(section_id)
    if ok:
        flash(msg, "info")
        return jsonify({'success': True, 'message': msg})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/hire-date', methods=['POST'])
@admin_required
def api_org_hire_date():
    """
    Edits hiring date for an employee and recalculates seniority in real-time.
    Strictly restricted to Admin and Owner in backend.
    """
    data = request.get_json(silent=True) or request.form
    try:
        user_id = int(data.get('user_id')) if data.get('user_id') else None
    except Exception:
        user_id = None

    hire_date = str(data.get('hire_date', '')).strip()
    changed_by = session.get('user', 'Admin')

    if not user_id:
        return jsonify({'success': False, 'message': 'Identifiant utilisateur manquant.'}), 400
    if not hire_date:
        return jsonify({'success': False, 'message': 'Veuillez saisir une date d\'embauche valide.'}), 400

    ok, msg, seniority = org_mgr.update_hire_date(user_id=user_id, hire_date_str=hire_date, changed_by=changed_by)
    if ok:
        return jsonify({'success': True, 'message': msg, 'seniority': seniority})
    return jsonify({'success': False, 'message': msg}), 400


@app.route('/api/org/history')
@login_required
def api_org_history():
    """Returns organizational assignment audit history."""
    user_id = request.args.get('user_id', type=int)
    assignment_id = request.args.get('assignment_id', type=int)
    limit = request.args.get('limit', 50, type=int)
    history = org_mgr.get_assignment_history(user_id=user_id, assignment_id=assignment_id, limit=limit)
    return jsonify({'history': history})

# =============================================================
# IMA — INTERVENTION ROUTES
# =============================================================

@app.route('/interventions')
@login_required
def interventions():
    status      = request.args.get('status', 'All')
    search      = request.args.get('search', '').lower().strip()
    date_from   = request.args.get('date_from', '')
    date_to     = request.args.get('date_to', '')
    page        = max(1, int(request.args.get('page', 1)))
    per_page    = 25

    hier = resolve_request_hierarchy()

    ints = ima_db.get_all_interventions(status if status != 'All' else None)

    if hier["has_filter"]:
        ints = [
            i for i in ints
            if record_matches_hierarchy(i.get('machine_id', ''), i.get('group_name', ''), hier)
        ]

    if search:
        ints = [i for i in ints if
                search in str(i.get('code', '')).lower() or
                search in str(i.get('machine_id', '')).lower() or
                search in str(i.get('machine_name', '')).lower() or
                search in str(i.get('code_asp', '')).lower() or
                search in str(i.get('fault_description', '')).lower() or
                search in str(i.get('technician_name', '')).lower()]

    if date_from:
        ints = [i for i in ints if str(i.get('start_time') or i.get('created_at') or '').replace('T', ' ')[:10] >= date_from]
    if date_to:
        ints = [i for i in ints if str(i.get('start_time') or i.get('created_at') or '').replace('T', ' ')[:10] <= date_to]

    total        = len(ints)
    total_pages  = max(1, (total + per_page - 1) // per_page)
    page         = min(page, total_pages)
    offset       = (page - 1) * per_page
    paged_ints   = ints[offset: offset + per_page]

    return render_template(
        'interventions.html',
        interventions=paged_ints,
        hierarchy=hier,
        current_status=status, current_search=search,
        date_from=date_from, date_to=date_to,
        page=page, total_pages=total_pages, total=total
    )

@app.route('/interventions/new', methods=['GET', 'POST'])
@login_required
def intervention_form():
    if request.method == 'POST':
        machine_id   = request.form.get('machine_id', '').strip()
        group_name   = request.form.get('group_name', '').strip()
        machine_name = request.form.get('machine_name', machine_id).strip()
        sap_val      = (request.form.get('sap_code') or request.form.get('asp_code') or '').strip()

        m_info = next(
            (m for m in ima_db.get_all_machines() if str(m.get('machine_id', '')).strip() == machine_id),
            {}
        )
        if m_info:
            if not group_name:
                group_name = m_info.get('group_name', '')
            if not machine_name or machine_name == machine_id:
                machine_name = m_info.get('machine_name') or machine_id

        data = {
            'machine_id':        machine_id,
            'machine_name':      machine_name or machine_id,
            'group_name':        group_name,
            'fault_description': request.form.get('fault_description', '').strip(),
            'fault_type':        request.form.get('fault_type', ''),
            'code_asp':          sap_val,
            'technician_name':   request.form.get('technician_name', '').strip(),
            'technician_mat':    request.form.get('technician_mat', '').strip(),
            'start_time':        request.form.get('start_time') or datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'),
            'shift':             request.form.get('shift', session.get('shift', '')),
            'priority':          request.form.get('priority', 'MEDIUM'),
            'category':          request.form.get('category', ''),
            'remarks':           request.form.get('remarks', '').strip(),
        }

        # Technicians can only create under their own name
        role_upper = str(session.get('role', '')).strip().upper()
        if role_upper not in ('ADMIN', 'OWNER'):
            data['technician_name'] = session.get('name', '')
            data['technician_mat']  = session.get('matricule', '')

        try:
            code = ima_db.create_intervention(data)
        except Exception as e:
            logger.error(f"Create intervention error: {e}")
            flash(f"Erreur lors de la création : {e}", "danger")
            groups    = ima_db.get_machine_groups()
            asp_codes = ima_db.get_asp_codes_enriched()
            machs     = ima_db.get_all_machines()
            return render_template('intervention_form.html', groups=groups, asp_codes=asp_codes,
                                   machines=machs, now=datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'), form_data=data)

        end_time = request.form.get('end_time', '').strip()
        if end_time:
            dt = calc_downtime(data['start_time'], end_time)
            ima_db.close_intervention(code, end_time, dt, data.get('remarks', ''))

        # ── 1. Notification Web diffusée à TOUS les utilisateurs ─────────────────
        try:
            decl_name = data.get('technician_name') or session.get('name') or 'Technicien'
            fault_lbl = data.get('fault_type') or 'Intervention'
            ima_db.create_web_notification(
                title=f"🔧 Intervention Démarrée : {machine_id} ({fault_lbl})",
                message=f"[{group_name or 'Général'}] {data.get('fault_description', '')}",
                notif_type="INTERVENTION",
                severity="HIGH",
                machine_id=machine_id,
                group_name=group_name or "",
                intervention_code=code or "",
                link_url=url_for('intervention_detail', code=code) if code else url_for('interventions'),
                created_by=decl_name,
            )
        except Exception as _wn_err:
            logger.warning(f"Failed to create intervention web notification: {_wn_err}")

        # ── 2. Notification Email immédiate à TOUS les utilisateurs & Team Leaders ─
        try:
            from web_portal.utils.email_service import notify_intervention_started_async
            all_user_emails = user_mgr.get_all_active_user_emails()
            notify_intervention_started_async(
                data, code, pma_config.active_base,
                base_url=request.host_url, user_emails=all_user_emails
            )
        except Exception as _mail_err:
            logger.warning(f"Failed to dispatch intervention email: {_mail_err}")

        flash(f"Intervention {code} créée avec succès et alerte diffusée (Web + Email).", "success")
        return redirect(url_for('intervention_detail', code=code))

    # --- Multi-layer machine loading — always shows machines no matter what ---
    machs = ima_db.get_all_machines()

    # Layer 1: if DB has no machines, sync from Excel then retry
    if not machs:
        try:
            sync_pma_machines_to_ima()
            machs = ima_db.get_all_machines()
        except Exception as _e:
            logger.error(f"Layer-1 sync failed: {_e}")

    # Layer 2: if still empty, read machines DIRECTLY from Excel (bypass DB entirely)
    if not machs:
        try:
            from ima.excel_reader import CalendrierReader
            _reader = CalendrierReader()
            _paths = pma_config.get_all_excel_paths()
            # Also check the app's own bundled data/ folder explicitly
            _app_data = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
            for _f in ['current_schedule.xlsx', 'calendrier.xlsx', 'planning.xlsx']:
                _fp = os.path.join(_app_data, _f)
                if os.path.isfile(_fp) and _fp not in _paths:
                    _paths.append(_fp)
            for _p in _paths:
                _cdf = _reader.read_calendrier(_p)
                if not _cdf.empty:
                    for _, _r in _cdf.iterrows():
                        _mid = str(_r.get('ID Machine', '')).strip()
                        _mname = str(_r.get('Nom Machine', _mid)).strip()
                        _grp = str(_r.get('Groupe', '')).strip()
                        if _mid and _mid.lower() not in ['nan', 'none', '']:
                            machs.append({
                                'machine_id': _mid,
                                'machine_name': _mname if _mname and _mname.lower() != 'nan' else _mid,
                                'group_name': _grp if _grp and _grp.lower() != 'nan' else 'Général',
                            })
                    if machs:
                        break
            # Try to persist these into DB for next time
            if machs:
                try:
                    ima_db.upsert_machines([{**m, 'location': '', 'description': ''} for m in machs])
                except Exception:
                    pass
        except Exception as _e:
            logger.error(f"Layer-2 direct Excel read failed: {_e}")

    # Layer 3: if still empty, get from the DataEngine (PMA engine that drives the calendar)
    if not machs:
        try:
            _eng = get_pma_engine()
            if _eng.current_df is not None and not _eng.current_df.empty:
                _df = _eng.current_df
                _col = 'Equipment' if 'Equipment' in _df.columns else None
                if _col:
                    _seen = set()
                    for _, _r in _df.iterrows():
                        _mid = str(_r.get(_col, '')).strip()
                        if _mid and _mid.lower() not in ['nan', 'none', ''] and _mid not in _seen:
                            _seen.add(_mid)
                            _grp = str(_r.get('Zone', _r.get('Sheet', 'Général'))).strip()
                            machs.append({
                                'machine_id': _mid,
                                'machine_name': _mid,
                                'group_name': _grp if _grp and _grp.lower() != 'nan' else 'Général',
                            })
        except Exception as _e:
            logger.error(f"Layer-3 DataEngine fallback failed: {_e}")

    # Deduplicate
    _seen_ids = set()
    machs = [m for m in machs if m['machine_id'] not in _seen_ids and not _seen_ids.add(m['machine_id'])]

    groups = sorted({m['group_name'] for m in machs if m.get('group_name')}) if machs else []
    asp_codes = ima_db.get_asp_codes_enriched()
    logger.info(f"intervention_form: rendering with {len(machs)} machines, {len(groups)} groups")
    return render_template('intervention_form.html', groups=groups, asp_codes=asp_codes,
                           machines=machs, now=datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'), form_data={})

@app.route('/api/machines-by-group')
@login_required
def api_machines_by_group():
    grp = request.args.get('group', '').strip()
    try:
        if not ima_db.get_all_machines():
            sync_pma_machines_to_ima()
        if grp:
            machines = ima_db.get_machines_by_group(grp)
        else:
            machines = ima_db.get_all_machines()
        return jsonify(machines)
    except Exception as e:
        logger.error(f"api_machines_by_group error: {e}")
        return jsonify([]), 200

@app.route('/interventions/<code>')
@login_required
def intervention_detail(code):
    inv = ima_db.get_intervention(code)
    if not inv:
        flash("Intervention introuvable.", "danger")
        return redirect(url_for('interventions'))
    return render_template('intervention_detail.html', intervention=inv,
                           now=datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'))

@app.route('/interventions/<code>/edit', methods=['GET', 'POST'])
@admin_required
def intervention_edit(code):
    inv = ima_db.get_intervention(code)
    if not inv:
        flash("Intervention introuvable.", "danger")
        return redirect(url_for('interventions'))

    if request.method == 'POST':
        sap_val = (request.form.get('sap_code') or request.form.get('asp_code') or inv.get('code_asp', '')).strip()
        new_start = request.form.get('start_time', inv.get('start_time', ''))
        updated = {
            'machine_id':        request.form.get('machine_id', inv.get('machine_id', '')).strip(),
            'group_name':        request.form.get('group_name', inv.get('group_name', '')).strip(),
            'fault_description': request.form.get('fault_description', '').strip(),
            'code_asp':          sap_val,
            'technician_name':   request.form.get('technician_name', '').strip(),
            'downtime_minutes':  float(request.form.get('downtime_minutes', inv.get('downtime_minutes', 0)) or 0),
            'category':          request.form.get('category', inv.get('category', '')),
            'remarks':           request.form.get('remarks', '').strip(),
            'status':            request.form.get('status', inv.get('status', 'OPEN')),
            'start_time':        new_start,
            'end_time':          request.form.get('end_time', inv.get('end_time', '')) or None,
            'created_at':        new_start or inv.get('created_at', ''),
        }
        try:
            ima_db.update_intervention(code, updated)
            flash(f"Intervention {code} mise à jour.", "success")
            return redirect(url_for('intervention_detail', code=code))
        except Exception as e:
            logger.error(f"Update intervention error: {e}")
            flash(f"Erreur lors de la mise à jour : {e}", "danger")

    groups    = ima_db.get_machine_groups()
    asp_codes = ima_db.get_asp_codes_enriched()
    return render_template('intervention_edit.html', intervention=inv,
                           groups=groups, asp_codes=asp_codes,
                           now=datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'))

@app.route('/interventions/<code>/close', methods=['POST'])
@login_required
def close_intervention(code):
    inv = ima_db.get_intervention(code)
    if not inv:
        flash("Intervention introuvable.", "danger")
        return redirect(url_for('interventions'))

    end_time = request.form.get('end_time', '').strip() or datetime.datetime.now().strftime('%Y-%m-%dT%H:%M')
    remarks  = request.form.get('remarks', '').strip()

    dt = calc_downtime(inv.get('start_time', ''), end_time)

    try:
        ima_db.close_intervention(code, end_time, dt, remarks)
    except Exception as e:
        logger.error(f"Close intervention error: {e}")
        flash(f"Erreur lors de la clôture : {e}", "danger")
        return redirect(url_for('intervention_detail', code=code))

    # Email alert for long interventions (> 2 hours)
    if dt > 120:
        try:
            email_cfg = pma_config.load_json(os.path.join(pma_config.active_base, "email_config.json"))
            recipients = [email_cfg.get('recipient')] if email_cfg.get('recipient') else []
            recipients += email_cfg.get('recipients', [])
            sender, pw = email_cfg.get('sender', ''), email_cfg.get('password', '')
            if sender and pw and recipients:
                subject = f"Alerte: Intervention longue ({code}) — {round(dt/60, 1)}h"
                body    = (f"L'intervention {code} clôturée après {int(dt)} min.\n"
                           f"Technicien : {inv.get('technician_name', '')}\n"
                           f"Machine    : {inv.get('machine_id', '')}\n"
                           f"Remarques  : {remarks}")
                for recip in set(recipients):
                    send_simple_alert(sender, pw, recip, subject, body)
        except Exception as e:
            logger.warning(f"Email send error: {e}")

    flash("Intervention clôturée avec succès.", "success")
    return redirect(url_for('intervention_detail', code=code))

@app.route('/interventions/<code>/delete', methods=['POST'])
@admin_required
def delete_intervention(code):
    is_ajax = (
        request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )
    try:
        deleted = ima_db.delete_intervention(code)
        if is_ajax:
            if not deleted:
                return jsonify({"status": "error", "success": False, "message": f"Intervention {code} introuvable."}), 404
            return jsonify({"status": "success", "success": True, "code": code, "message": f"Intervention {code} supprimée avec succès."})
        if deleted:
            flash(f"Intervention {code} supprimée.", "success")
        else:
            flash(f"Intervention {code} introuvable.", "warning")
    except Exception as e:
        logger.error(f"Delete intervention error: {e}")
        if is_ajax:
            return jsonify({"status": "error", "success": False, "message": str(e)}), 500
        flash(f"Erreur lors de la suppression : {e}", "danger")

    next_url = request.form.get('next', '').strip()
    if next_url and next_url.startswith('/'):
        return redirect(next_url)
    return redirect(url_for('interventions'))


@app.route('/api/interventions/<code>/delete', methods=['POST', 'DELETE'])
@admin_required
def api_delete_intervention(code):
    try:
        deleted = ima_db.delete_intervention(code)
        if not deleted:
            return jsonify({"status": "error", "success": False, "message": f"Intervention {code} introuvable."}), 404
        return jsonify({"status": "success", "success": True, "code": code, "message": f"Intervention {code} supprimée avec succès."})
    except Exception as e:
        logger.error(f"API delete intervention error: {e}")
        return jsonify({"status": "error", "success": False, "message": str(e)}), 500

@app.route('/interventions/<code>/print')
@login_required
def print_intervention(code):
    inv = ima_db.get_intervention(code)
    if not inv:
        flash("Intervention introuvable.", "danger")
        return redirect(url_for('interventions'))
    return render_template('intervention_print.html', intervention=inv)

# =============================================================
# MACHINES
# =============================================================

@app.route('/machines')
@login_required
def machines():
    group  = request.args.get('group', 'All').strip()
    search = request.args.get('search', '').strip()
    resp_filter = request.args.get('resp', 'All').strip()

    hier = resolve_request_hierarchy()

    machs = ima_db.search_machines(search, group if group != 'All' else None)
    if not machs and not search and group == 'All':
        sync_pma_machines_to_ima()
        machs = ima_db.search_machines(search, group if group != 'All' else None)

    if hier["has_filter"]:
        machs = [
            m for m in machs
            if record_matches_hierarchy(m.get('machine_id', ''), m.get('group_name', ''), hier)
        ]

    enriched = ima_db.get_machines_enriched()
    e_dict   = {m['machine_id']: m for m in enriched}

    final_machs = []
    rec_by_id = {r['equipment']: r for r in hier.get('records', []) if r.get('equipment')}
    for m in machs:
        m.update(e_dict.get(m['machine_id'], {}))
        r_info = rec_by_id.get(m['machine_id'])
        if r_info:
            m['project_name'] = r_info.get('project', m.get('project_name', ''))
            m['machine_type'] = r_info.get('machine_type', m.get('machine_type', ''))
        if resp_filter == 'UNASSIGNED' and m.get('preventive_resp_id'):
            continue
        elif resp_filter not in ('', 'All', 'UNASSIGNED'):
            if str(m.get('preventive_resp_id') or '') != resp_filter:
                continue
        final_machs.append(m)

    groups = sorted({g['group_name'] for g in build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base).get('groups', [])} | set(ima_db.get_machine_groups()))
    hierarchy_overview = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
    return render_template('machines.html', machines=final_machs, groups=groups,
                           hierarchy=hier, hierarchy_overview=hierarchy_overview,
                           preventive_candidates=_get_preventive_candidates(),
                           current_group=group, current_search=search, current_resp=resp_filter)

@app.route('/machines/sync-pma', methods=['POST', 'GET'])
@login_required
def machines_sync_pma():
    upserted, deleted = replace_pma_machines_to_ima()
    if upserted > 0:
        msg = f"{upserted} machines synchronisées depuis le planning PMA."
        if deleted > 0:
            msg += f" {deleted} machine(s) absente(s) du nouveau fichier supprimée(s) du parc."
        flash(msg, "success")
    else:
        flash("Aucune machine trouvée dans le planning actuel. Vérifiez que le fichier Excel est bien chargé.", "warning")
    return redirect(url_for('machines'))

@app.route('/machines/import', methods=['POST'])
@admin_required
def machines_import():
    file = request.files.get('excel_file')
    if file and file.filename:
        safe_filename = file.filename.replace('/', '_').replace('\\', '_').strip()
        path = os.path.join(pma_config.active_base, safe_filename)
        file.save(path)
        pma_config.set_last_excel_path(path)
        invalidate_pma_cache()
        try:
            eng = get_pma_engine(force=True)
            upserted, deleted = replace_pma_machines_to_ima(eng.current_df)
            msg = f"{upserted} machines importées et synchronisées avec succès."
            if deleted > 0:
                msg += f" {deleted} machine(s) absente(s) du nouveau fichier supprimée(s) du parc."
            flash(msg, "success")
        except Exception as e:
            logger.error(f"Machines import error: {e}")
            flash(f"Erreur lors de l'importation : {e}", "danger")
    return redirect(url_for('machines'))

@app.route('/machines/<machine_id>')
@login_required
def machine_detail(machine_id):
    if machine_id in ('sync', 'sync-pma', 'import'):
        return redirect(url_for('machines_sync_pma'))

    history  = ima_db.get_machine_history(machine_id)
    enriched = [m for m in ima_db.get_machines_enriched() if m['machine_id'] == machine_id]

    if not enriched:
        flash("Machine introuvable.", "danger")
        return redirect(url_for('machines'))

    m            = enriched[0]
    total_dt     = sum(i.get('downtime_minutes', 0) or 0 for i in history)
    open_i       = len([i for i in history if i.get('status') == 'OPEN'])
    m['total_downtime_hours'] = round(total_dt / 60, 2)
    m['open_interventions']   = open_i

    return render_template('machine_detail.html', machine=m, history=history, preventive_candidates=_get_preventive_candidates())

# =============================================================
# ADMIN DASHBOARD & SETTINGS ROUTES
# =============================================================

@app.route('/admin/update-config', methods=['POST'])
@admin_required
def admin_update_config():
    config_path = os.path.join(pma_config.active_base, "app_settings.json")
    cfg = pma_config.load_json(config_path, {})
    cfg['company_name'] = request.form.get("company_name", "SEBN-TN").strip()
    cfg['app_title'] = request.form.get("app_title", "Enterprise Maintenance Suite").strip()
    try:
        cfg['session_timeout'] = int(request.form.get("session_timeout", 60))
    except ValueError:
        pass
    pma_config.save_json(config_path, cfg)
    flash("Paramètres généraux enregistrés.", "success")
    return redirect(url_for('admin'))

@app.route('/admin/change-password', methods=['POST'])
@admin_required
def admin_change_password():
    curr_pw = request.form.get('current_password', '')
    new_pw  = request.form.get('new_password', '')
    conf_pw = request.form.get('confirm_password', '')
    creds   = pma_config.get_admin_credentials()

    if curr_pw != creds.get('password'):
        flash("Mot de passe actuel incorrect.", "danger")
        return redirect(url_for('admin'))
    if not new_pw or new_pw != conf_pw:
        flash("Le nouveau mot de passe et sa confirmation ne correspondent pas.", "danger")
        return redirect(url_for('admin'))

    creds['password'] = new_pw
    admin_path = os.path.join(pma_config.active_base, "admin_config.json")
    pma_config.save_json(admin_path, creds)
    flash("Mot de passe administrateur modifié avec succès.", "success")
    return redirect(url_for('admin'))

@app.route('/admin/update-email', methods=['POST'])
@admin_required
def admin_update_email():
    email_path = os.path.join(pma_config.active_base, "email_config.json")
    
    sender_mail = request.form.get("sender_email", "").strip()
    tl_emails_raw = request.form.get("team_leader_emails", "").strip()
    
    from web_portal.utils.email_service import parse_recipients
    recip_list = parse_recipients(tl_emails_raw)
    tl_emails_clean = ", ".join(recip_list)

    # Checkbox values
    notify_intervention = (request.form.get("notify_intervention_start") == "1")
    send_pma = (request.form.get("send_pma_excel") == "1")

    port_raw = request.form.get("smtp_port", "587").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 587

    data = {
        "smtp_server":               request.form.get("smtp_server", "smtp.gmail.com").strip(),
        "smtp_port":                 port,
        "security":                  request.form.get("security", "STARTTLS").strip(),
        "sender":                    sender_mail,
        "sender_email":              sender_mail,
        "password":                  request.form.get("sender_password", "").strip(),
        "team_leader_emails":        tl_emails_clean,
        "recipient":                 tl_emails_clean or sender_mail,
        "recipients":                recip_list,
        "notify_intervention_start": notify_intervention,
        "send_pma_excel":            send_pma
    }
    pma_config.save_json(email_path, data)
    flash(f"Paramètres email enregistrés avec succès ({len(recip_list)} destinataire(s)).", "success")
    return redirect(url_for('admin') + '#email')


@app.route('/admin/email/test', methods=['POST'])
@admin_required
def admin_test_email():
    """Diagnostic SMTP test connection and send test email."""
    data = request.get_json() or {}
    email_path = os.path.join(pma_config.active_base, "email_config.json")
    saved_cfg = pma_config.load_json(email_path, {})
    
    smtp_server = data.get("smtp_server") or saved_cfg.get("smtp_server", "smtp.gmail.com")
    smtp_port   = data.get("smtp_port") or saved_cfg.get("smtp_port", 587)
    security    = data.get("security") or saved_cfg.get("security", "STARTTLS")
    sender      = data.get("sender_email") or saved_cfg.get("sender") or saved_cfg.get("sender_email", "")
    password    = data.get("sender_password") or saved_cfg.get("password", "")
    recipient   = data.get("recipient") or data.get("team_leader_emails") or saved_cfg.get("team_leader_emails") or saved_cfg.get("recipient") or sender

    from web_portal.utils.email_service import test_email_connection
    success, log_details = test_email_connection(
        sender_email=sender,
        app_password=password,
        recipient_email=recipient,
        smtp_server=smtp_server,
        smtp_port=smtp_port,
        security=security
    )
    return jsonify({
        "status": "success" if success else "error",
        "message": "Connexion et envoi de test réussis !" if success else "Échec du test SMTP.",
        "details": log_details
    })


@app.route('/admin/email/send-pma-excel', methods=['POST'])
@admin_required
def admin_send_pma_excel():
    """Manual trigger from Admin: sends preventive schedule Excel to Team Leader."""
    from web_portal.utils.email_service import send_preventive_schedule_email
    note = (request.form.get("note") or (request.get_json() or {}).get("note", "")).strip()
    success, msg = send_preventive_schedule_email(pma_config.active_base, custom_note=note)
    if request.is_json:
        return jsonify({"status": "success" if success else "error", "message": msg})
    flash(msg, "success" if success else "danger")
    return redirect(url_for('admin') + '#email')


@app.route('/pma/send-to-team-leader', methods=['POST'])
@login_required
def pma_send_to_team_leader():
    """Trigger from Planning PMA view: sends current preventive schedule Excel to Team Leader."""
    from web_portal.utils.email_service import send_preventive_schedule_email
    data = request.get_json() or {}
    note = data.get("note", f"Envoyé par {session.get('name', 'Technicien')} depuis le planning PMA.")
    success, msg = send_preventive_schedule_email(pma_config.active_base, custom_note=note)
    return jsonify({"status": "success" if success else "error", "message": msg})

@app.route('/admin/upload-ppe', methods=['POST'])
@admin_required
def upload_ppe_template():
    file = request.files.get('ppe_file')
    chk_name = request.form.get('checklist_name', '').strip()
    chk_code = request.form.get('checklist_code', '').strip()
    eq_pattern = request.form.get('equipment_pattern', 'ALL').strip()
    change_sum = request.form.get('change_summary', '').strip()

    if file and file.filename:
        filename = file.filename.replace('/', '_').replace('\\', '_').strip()
        if filename.lower().endswith(('.xlsx', '.xls', '.xlsm')):
            temp_path = os.path.join(pma_config.dirs['ppe'], f"tmp_{uuid.uuid4().hex[:8]}_{filename}")
            file.save(temp_path)
            try:
                ok, msg, new_vid = checklist_mgr.validate_and_import_excel(
                    file_path=temp_path,
                    original_filename=filename,
                    name=chk_name or None,
                    checklist_code=chk_code or None,
                    equipment_pattern=eq_pattern or 'ALL',
                    imported_by=session.get('name', 'admin'),
                    change_summary=change_sum
                )
                if ok:
                    flash(msg, "success")
                else:
                    flash(msg, "danger")
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except:
                        pass
        else:
            flash("Format de fichier non supporté (utilisez .xlsx ou .xls).", "danger")
    else:
        flash("Aucun fichier sélectionné.", "danger")
    return redirect(url_for('admin'))

@app.route('/admin/toggle-ppe', methods=['POST'])
@admin_required
def toggle_ppe_template():
    version_id = request.form.get('version_id', type=int)
    action = request.form.get('action', 'deactivate')
    if version_id:
        if action == 'activate':
            ok, msg = checklist_mgr.activate_version(version_id)
            flash(msg, "success" if ok else "danger")
        else:
            ok, msg = checklist_mgr.deactivate_version(version_id)
            flash(msg, "warning" if ok else "danger")
    return redirect(url_for('admin'))

@app.route('/admin/download-ppe/<int:version_id>')
@admin_required
def download_ppe_file(version_id):
    with checklist_mgr._get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT stored_filename, original_filename FROM checklist_versions WHERE id = ?", (version_id,))
        row = cur.fetchone()
        if row:
            arch_path = os.path.join(checklist_mgr.archive_dir, row['stored_filename'])
            if os.path.exists(arch_path):
                return send_file(arch_path, as_attachment=True, download_name=row['original_filename'])
            # Fallback to direct storage dir
            direct_path = os.path.join(checklist_mgr.storage_dir, row['original_filename'])
            if os.path.exists(direct_path):
                return send_file(direct_path, as_attachment=True, download_name=row['original_filename'])
    flash("Fichier source introuvable.", "danger")
    return redirect(url_for('admin'))

@app.route('/admin/checklist-items/<int:version_id>')
@admin_required
def get_checklist_items_json(version_id):
    items = checklist_mgr.get_items_for_version(version_id)
    return jsonify({"items": items})

@app.route('/admin/add-asp', methods=['POST'])
@admin_required
def add_asp_code():
    code = request.form.get('code', '').strip()
    ref  = request.form.get('reference', '').strip()
    desc = request.form.get('description', '').strip()
    machine_id = request.form.get('machine_id', '').strip()
    if code and desc:
        if ima_db.add_sap_code(code, desc, machine_id=machine_id, source_file='Manuel', reference=ref):
            flash(f"Code SAP '{code}' ajouté.", "success")
        else:
            flash("Erreur ou code SAP déjà existant.", "danger")
    else:
        flash("Le numéro SAP (SAP TN30) et la désignation (nom) sont requis.", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/delete-asp', methods=['POST'])
@admin_required
def delete_asp_code():
    code = request.form.get('code', '').strip()
    if code:
        if ima_db.delete_sap_code(code):
            flash(f"Code SAP '{code}' supprimé.", "warning")
        else:
            flash("Erreur lors de la suppression.", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/sap-code/add', methods=['POST'])
@admin_required
def add_sap_code_route():
    return add_asp_code()

@app.route('/admin/sap-code/<code>/delete', methods=['POST'])
@admin_required
def delete_sap_code_route(code):
    if code:
        if ima_db.delete_sap_code(code):
            flash(f"Code SAP '{code}' supprimé.", "warning")
        else:
            flash("Erreur lors de la suppression.", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/sap-code/sync-excels', methods=['POST'])
@admin_required
def sync_sap_excels_route():
    try:
        sap_count, linked_count = sync_sap_from_excels()
        flash(
            f"Synchronisation SAP terminée : {sap_count} code(s) SAP importé(s)/mis à jour, "
            f"{linked_count} équipement(s) associé(s) depuis les fichiers Excel.",
            "success" if sap_count > 0 else "info"
        )
    except Exception as e:
        flash(f"Erreur synchronisation SAP : {e}", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/sap-code/import-excel', methods=['POST'])
@admin_required
def import_sap_excel_route():
    file = request.files.get('excel_file')
    if not file or not file.filename:
        flash("Veuillez sélectionner un fichier Excel contenant les données SAP.", "danger")
        return redirect(url_for('admin') + '#sap')

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ('.xlsx', '.xlsm', '.xls'):
        flash("Format non supporté. Utilisez .xlsx, .xlsm ou .xls.", "danger")
        return redirect(url_for('admin') + '#sap')

    sap_dir = os.path.join(pma_config.active_base, "sap_excels")
    os.makedirs(sap_dir, exist_ok=True)
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', file.filename).strip('_') or f"sap_{int(time.time())}{ext}"
    save_path = os.path.join(sap_dir, safe_name)
    file.save(save_path)

    try:
        sap_count, linked_count = sync_sap_from_excels(specific_path=save_path, require_explicit_header=False)
        if sap_count == 0:
            flash(f"Fichier '{safe_name}' enregistré mais aucune colonne/ligne SAP détectée (colonnes acceptées : SAP TN30, SAP, Référance/Référence, Désignation/Nom, Machine).", "warning")
        else:
            flash(
                f"Fichier '{safe_name}' importé : {sap_count} code(s) SAP synchronisé(s) et {linked_count} machine(s) liée(s).",
                "success"
            )
    except Exception as e:
        flash(f"Erreur lecture Excel SAP : {e}", "danger")
    return redirect(url_for('admin') + '#sap')

@app.route('/sap')
@admin_required
def sap_management_redirect():
    return redirect(url_for('admin') + '#sap')

@app.route('/api/sap/search')
@login_required
def api_sap_search():
    """Read-only search over SAP TN30 catalog for starting/editing interventions (all authenticated roles)."""
    q = str(request.args.get('q', '')).strip().lower()
    try:
        limit = min(max(int(request.args.get('limit', 50)), 1), 100)
    except Exception:
        limit = 50
    all_items = ima_db.get_sap_codes_enriched()
    if not q:
        matches = all_items[:limit]
    else:
        exact_or_prefix = []
        code_sub = []
        other_sub = []
        for it in all_items:
            c = str(it.get('code') or '').strip()
            ref = str(it.get('reference') or '').strip()
            desc = str(it.get('description') or '').strip()
            c_low = c.lower()
            if c_low == q or c_low.startswith(q):
                exact_or_prefix.append(it)
            elif q in c_low:
                code_sub.append(it)
            elif q in ref.lower() or q in desc.lower():
                other_sub.append(it)
        matches = (exact_or_prefix + code_sub + other_sub)[:limit]
    return jsonify({'items': matches, 'total': len(all_items)})

@app.route('/admin/sap-code/clear', methods=['POST'])
@admin_required
def clear_sap_codes_route():
    removed = ima_db.clear_sap_codes()
    flash(f"Catalogue SAP vidé ({removed} code(s) supprimé(s)). Les historiques d'interventions sont conservés.", "warning")
    return redirect(url_for('admin') + '#sap')

@app.route('/admin/sap-code/file/delete', methods=['POST'])
@admin_required
def delete_sap_excel_file_route():
    filename = os.path.basename(request.form.get('filename', '').strip())
    if not filename:
        flash("Nom de fichier manquant.", "danger")
        return redirect(url_for('admin') + '#sap')
    sap_dir = os.path.join(pma_config.active_base, "sap_excels")
    target = os.path.join(sap_dir, filename)
    removed_rows = ima_db.clear_sap_codes(source_file=filename)
    if os.path.isfile(target):
        try:
            os.remove(target)
        except Exception as e:
            flash(f"Entrées SAP retirées ({removed_rows}), mais impossible de supprimer le fichier : {e}", "warning")
            return redirect(url_for('admin') + '#sap')
    flash(f"Fichier SAP '{filename}' supprimé ({removed_rows} code(s) associé(s) retiré(s)).", "warning")
    return redirect(url_for('admin') + '#sap')


# =============================================================
# ADMIN HIERARCHY MANAGEMENT (ZONE -> TYPE -> GROUP -> MACHINE)
# =============================================================

def _wants_json_response() -> bool:
    return (
        request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )

@app.route('/api/admin/hierarchy')
@admin_required
def api_admin_hierarchy():
    ov = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
    ov['machines'] = ima_db.get_all_machines()
    return jsonify(ov)

@app.route('/admin/hierarchy/zone/save', methods=['POST'])
@admin_required
def admin_hierarchy_zone_save():
    data = request.get_json(silent=True) if request.is_json else request.form
    zone_name = str(data.get('zone_name', '') or '').strip()
    old_name  = str(data.get('old_name', '') or '').strip()
    if not zone_name:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "Le nom de la zone / projet est obligatoire."}), 400
        flash("Le nom de la zone / projet est obligatoire.", "danger")
        return redirect(url_for('admin') + '#hierarchy')

    if old_name and old_name != zone_name:
        ok = ima_db.rename_hierarchy_zone(old_name, zone_name)
        msg = f"Zone '{old_name}' renommée en '{zone_name}' avec succès."
    else:
        ok = ima_db.add_hierarchy_zone(zone_name)
        msg = f"Zone '{zone_name}' ajoutée avec succès."

    if _wants_json_response():
        ov = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
        return jsonify({'success': ok, 'message': msg, 'overview': ov}), 200 if ok else 400
    flash(msg if ok else "Erreur lors de l'enregistrement de la zone.", "success" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

@app.route('/admin/hierarchy/zone/delete', methods=['POST'])
@admin_required
def admin_hierarchy_zone_delete():
    data = request.get_json(silent=True) if request.is_json else request.form
    zone_name = str(data.get('zone_name', '') or '').strip()
    ok = ima_db.delete_hierarchy_zone(zone_name)
    msg = f"Règle manuelle de zone '{zone_name}' supprimée." if ok else "Zone introuvable."
    if _wants_json_response():
        ov = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
        return jsonify({'success': ok, 'message': msg, 'overview': ov}), 200 if ok else 400
    flash(msg, "warning" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

@app.route('/admin/hierarchy/type/save', methods=['POST'])
@admin_required
def admin_hierarchy_type_save():
    data = request.get_json(silent=True) if request.is_json else request.form
    zone_name = str(data.get('zone_name', '') or '').strip()
    type_name = str(data.get('type_name', '') or '').strip()
    old_type  = str(data.get('old_type', '') or '').strip()
    if not zone_name or not type_name:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "La zone et le type de machine sont obligatoires."}), 400
        flash("La zone et le type de machine sont obligatoires.", "danger")
        return redirect(url_for('admin') + '#hierarchy')

    if old_type and old_type != type_name:
        ok = ima_db.rename_hierarchy_type(zone_name, old_type, type_name)
        msg = f"Type '{old_type}' modifié en '{type_name}' pour la zone '{zone_name}'."
    else:
        ok = ima_db.add_hierarchy_type(zone_name, type_name)
        msg = f"Type '{type_name}' ajouté sous la zone '{zone_name}'."

    if _wants_json_response():
        ov = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
        return jsonify({'success': ok, 'message': msg, 'overview': ov}), 200 if ok else 400
    flash(msg if ok else "Erreur lors de l'enregistrement du type.", "success" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

@app.route('/admin/hierarchy/type/delete', methods=['POST'])
@admin_required
def admin_hierarchy_type_delete():
    data = request.get_json(silent=True) if request.is_json else request.form
    zone_name = str(data.get('zone_name', '') or '').strip()
    type_name = str(data.get('type_name', '') or '').strip()
    ok = ima_db.delete_hierarchy_type(zone_name, type_name)
    msg = f"Règle de type '{type_name}' supprimée pour '{zone_name}'." if ok else "Type introuvable."
    if _wants_json_response():
        ov = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
        return jsonify({'success': ok, 'message': msg, 'overview': ov}), 200 if ok else 400
    flash(msg, "warning" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

@app.route('/admin/hierarchy/type/assign-groups', methods=['POST'])
@admin_required
def admin_hierarchy_type_assign_groups():
    data = request.get_json(silent=True) if request.is_json else request.form
    zone_name = str(data.get('zone_name', '') or '').strip()
    type_name = str(data.get('machine_type', '') or data.get('type_name', '') or '').strip()
    if request.is_json:
        raw_groups = data.get('group_names') or data.get('groups') or []
        if isinstance(raw_groups, str):
            raw_groups = [x.strip() for x in raw_groups.split(',') if x.strip()]
    else:
        raw_groups = request.form.getlist('group_names') or request.form.getlist('groups')

    if not zone_name or not type_name:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "Projet/Zone et Type sont obligatoires."}), 400
        flash("Projet/Zone et Type sont obligatoires.", "danger")
        return redirect(url_for('admin') + '#hierarchy')

    ok = ima_db.set_hierarchy_type_groups(zone_name, type_name, list(raw_groups or []))
    msg = f"{len(raw_groups or [])} groupe(s) enregistré(s) dans « {zone_name} > {type_name} »."
    if _wants_json_response():
        ov = build_admin_hierarchy_overview(ima_db, get_pma_engine(), pma_config.active_base)
        return jsonify({'success': ok, 'message': msg, 'overview': ov}), 200 if ok else 400
    flash(msg if ok else "Erreur lors de l'enregistrement des groupes.", "success" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

@app.route('/admin/hierarchy/group/save', methods=['POST'])
@admin_required
def admin_hierarchy_group_save():
    data = request.get_json(silent=True) if request.is_json else request.form
    zone_name      = str(data.get('zone_name', '') or '').strip()
    machine_type   = str(data.get('machine_type', '') or '').strip()
    group_name     = str(data.get('group_name', '') or '').strip()
    original_group = str(data.get('original_group_name', '') or '').strip()
    init_mach_id   = str(data.get('initial_machine_id', '') or '').strip()
    init_mach_name = str(data.get('initial_machine_name', '') or '').strip() or init_mach_id

    if not zone_name or not machine_type or not group_name:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "Zone, Type et Nom du groupe sont obligatoires."}), 400
        flash("Zone, Type et Nom du groupe sont obligatoires.", "danger")
        return redirect(url_for('admin') + '#hierarchy')

    ok = ima_db.save_hierarchy_group(zone_name, machine_type, group_name, original_group_name=original_group)
    if ok and init_mach_id:
        ima_db.upsert_machines([{
            'group_name': group_name,
            'machine_id': init_mach_id,
            'machine_name': init_mach_name,
        }])
        ima_db.update_single_machine_hierarchy(init_mach_id, zone_name, machine_type, group_name)

    msg = f"Groupe '{group_name}' enregistré sous {zone_name} > {machine_type}."
    if _wants_json_response():
        return jsonify({'success': ok, 'message': msg}), 200 if ok else 400
    flash(msg if ok else "Erreur lors de l'enregistrement du groupe.", "success" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

@app.route('/admin/hierarchy/group/delete', methods=['POST'])
@admin_required
def admin_hierarchy_group_delete():
    data = request.get_json(silent=True) if request.is_json else request.form
    group_name = str(data.get('group_name', '') or '').strip()
    ok = ima_db.delete_hierarchy_group(group_name)
    msg = f"Règle manuelle du groupe '{group_name}' supprimée." if ok else "Groupe introuvable."
    if _wants_json_response():
        return jsonify({'success': ok, 'message': msg}), 200 if ok else 400
    flash(msg, "warning" if ok else "danger")
    return redirect(url_for('admin') + '#hierarchy')

def _get_preventive_candidates() -> list[dict]:
    """Returns active, non-resigned users/technicians eligible as preventive maintenance responsibles."""
    try:
        users = user_mgr.get_all_users() or []
    except Exception:
        users = []
    role_order = {'TECHNICIAN': 1, 'SUPERVISOR': 2, 'TEAM LEADER': 3, 'ADMIN': 4, 'OWNER': 5, 'USER': 6}
    out = []
    for u in users:
        status = str(u.get('employment_status') or 'ACTIVE').upper()
        if not u.get('is_active', 1) or status in ('RESIGNED', 'LEFT', 'DEMISSIONNE', 'DÉMISSIONNÉ'):
            continue
        out.append({
            'id': u['id'],
            'name': u.get('name') or u.get('username') or f"User #{u['id']}",
            'matricule': u.get('matricule') or '',
            'role': str(u.get('role') or 'USER').upper(),
            'shift': u.get('shift') or '',
            'photo': u.get('photo') or '',
        })
    out.sort(key=lambda x: (role_order.get(x['role'], 9), x['name'].upper()))
    return out


@app.route('/admin/machines/preventive-responsible', methods=['POST'])
@admin_required
def admin_machine_preventive_responsible():
    data = request.get_json(silent=True) if request.is_json else request.form
    machine_id = str(data.get('machine_id', '') or '').strip()
    group_name = str(data.get('group_name', '') or '').strip()
    resp_raw = str(data.get('resp_id', '') or '').strip()
    next_url = str(data.get('next', '') or '').strip()

    if request.is_json:
        machine_ids = data.get('machine_ids') or ([machine_id] if machine_id else [])
        if isinstance(machine_ids, str):
            machine_ids = [x.strip() for x in machine_ids.split(',') if x.strip()]
    else:
        machine_ids = request.form.getlist('machine_ids') or ([machine_id] if machine_id else [])

    resp_id = None
    resp_name = ''
    if resp_raw and resp_raw not in ('0', 'none', 'None'):
        try:
            resp_id = int(resp_raw)
            u_obj = user_mgr.get_user_by_id(resp_id)
            if not u_obj:
                if _wants_json_response():
                    return jsonify({'success': False, 'message': "Utilisateur responsable introuvable."}), 404
                flash("Utilisateur responsable introuvable.", "danger")
                return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#preventive-resp')
            resp_name = str(u_obj.get('name') or u_obj.get('username') or '').strip()
        except (TypeError, ValueError):
            resp_id = None

    if machine_ids:
        updated = ima_db.bulk_set_preventive_responsible(machine_ids, resp_id, resp_name)
    elif group_name and group_name != 'All':
        updated = ima_db.bulk_set_preventive_responsible([], resp_id, resp_name, group_name=group_name)
    else:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "Sélectionnez au moins une machine ou un groupe."}), 400
        flash("Sélectionnez au moins une machine ou un groupe.", "danger")
        return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#preventive-resp')

    action_txt = f"Responsable « {resp_name} » affecté" if resp_id else "Responsable préventif retiré"
    msg = f"{action_txt} sur {updated} machine(s)."
    if _wants_json_response():
        return jsonify({'success': True, 'message': msg, 'updated_count': updated, 'resp_id': resp_id, 'resp_name': resp_name})
    flash(msg, "success")
    return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#preventive-resp')


@app.route('/admin/machines/network', methods=['POST'])
@admin_required
def admin_machine_network():
    data = request.get_json(silent=True) if request.is_json else request.form
    next_url = str(data.get('next', '') or '').strip()

    if request.is_json and isinstance(data.get('items'), list):
        items = data.get('items') or []
        updated = ima_db.bulk_set_machine_network_info(items)
        msg = f"Adresse IP et Nom du PC enregistrés sur {updated} machine(s)."
        return jsonify({'success': True, 'message': msg, 'updated_count': updated})

    machine_id = str(data.get('machine_id', '') or '').strip()
    ip_address = str(data.get('ip_address', '') or '').strip()
    pc_name    = str(data.get('pc_name', '') or '').strip()

    if not machine_id:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "L'identifiant de la machine est obligatoire."}), 400
        flash("L'identifiant de la machine est obligatoire.", "danger")
        return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#machines-network')

    ok = ima_db.set_machine_network_info(machine_id, ip_address=ip_address, pc_name=pc_name)
    msg = (
        f"Configuration réseau enregistrée pour « {machine_id} »."
        if ok else f"Machine « {machine_id} » introuvable."
    )
    if _wants_json_response():
        return jsonify({
            'success': ok,
            'message': msg,
            'machine_id': machine_id,
            'ip_address': ip_address,
            'pc_name': pc_name,
        }), 200 if ok else 404
    flash(msg, "success" if ok else "danger")
    return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#machines-network')


@app.route('/admin/machines/manual/save', methods=['POST'])
@admin_required
def admin_machine_manual_save():
    data = request.get_json(silent=True) if request.is_json else request.form
    machine_id   = str(data.get('machine_id', '') or '').strip()
    machine_name = str(data.get('machine_name', '') or '').strip()
    group_name   = str(data.get('group_name', '') or '').strip() or 'Général'
    zone_name    = str(data.get('zone_name', '') or data.get('project_name', '') or '').strip()
    machine_type = str(data.get('machine_type', '') or '').strip()
    ip_address   = str(data.get('ip_address', '') or '').strip()
    pc_name      = str(data.get('pc_name', '') or '').strip()
    resp_raw     = str(data.get('preventive_resp_id', '') or '').strip()
    next_url     = str(data.get('next', '') or '').strip()

    if not machine_id:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "L'identifiant de la machine (ID) est obligatoire."}), 400
        flash("L'identifiant de la machine (ID) est obligatoire.", "danger")
        return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#machines-network')

    resp_id = None
    resp_name = ''
    if resp_raw and resp_raw not in ('0', 'none', 'None'):
        try:
            rid = int(resp_raw)
            u_obj = user_mgr.get_user_by_id(rid)
            if u_obj:
                resp_id = rid
                resp_name = str(u_obj.get('name') or u_obj.get('username') or '').strip()
        except (TypeError, ValueError):
            resp_id = None

    ok = ima_db.save_manual_machine(
        machine_id=machine_id,
        machine_name=machine_name,
        group_name=group_name,
        project_name=zone_name,
        machine_type=machine_type,
        ip_address=ip_address,
        pc_name=pc_name,
        preventive_resp_id=resp_id,
        preventive_resp_name=resp_name,
    )
    msg = (
        f"Machine « {machine_id} » enregistrée (IP : {ip_address or '—'} | PC : {pc_name or '—'})."
        if ok else "Erreur lors de l'enregistrement de la machine."
    )
    if _wants_json_response():
        return jsonify({
            'success': ok,
            'message': msg,
            'machine': {
                'machine_id': machine_id,
                'machine_name': machine_name or machine_id,
                'group_name': group_name,
                'project_name': zone_name,
                'machine_type': machine_type,
                'ip_address': ip_address,
                'pc_name': pc_name,
                'preventive_resp_id': resp_id,
                'preventive_resp_name': resp_name,
            },
        }), 200 if ok else 400
    flash(msg, "success" if ok else "danger")
    return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#machines-network')


@app.route('/admin/machines/manual/delete', methods=['POST'])
@admin_required
def admin_machine_manual_delete():
    data = request.get_json(silent=True) if request.is_json else request.form
    machine_id = str(data.get('machine_id', '') or '').strip()
    next_url   = str(data.get('next', '') or '').strip()
    ok = ima_db.delete_manual_machine(machine_id)
    msg = (
        f"Machine manuelle « {machine_id} » supprimée."
        if ok else f"Machine « {machine_id} » introuvable ou synchronisée depuis Excel (non supprimable)."
    )
    if _wants_json_response():
        return jsonify({'success': ok, 'message': msg}), 200 if ok else 400
    flash(msg, "warning" if ok else "danger")
    return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#machines-network')


@app.route('/admin/hierarchy/machine/save', methods=['POST'])
@admin_required
def admin_hierarchy_machine_save():
    data = request.get_json(silent=True) if request.is_json else request.form
    machine_id   = str(data.get('machine_id', '') or '').strip()
    zone_name    = str(data.get('zone_name', '') or '').strip()
    machine_type = str(data.get('machine_type', '') or '').strip()
    group_name   = str(data.get('group_name', '') or '').strip()
    next_url     = str(data.get('next', '') or '').strip()

    if not machine_id:
        if _wants_json_response():
            return jsonify({'success': False, 'message': "L'identifiant de la machine est obligatoire."}), 400
        flash("L'identifiant de la machine est obligatoire.", "danger")
        return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#hierarchy')

    ok = True
    if zone_name and machine_type:
        ok = ima_db.update_single_machine_hierarchy(machine_id, zone_name, machine_type, group_name=group_name)
        if ok and group_name:
            ima_db.add_hierarchy_type(zone_name, machine_type)

    if 'ip_address' in data or 'pc_name' in data:
        existing_m = next((m for m in ima_db.get_all_machines() if m['machine_id'] == machine_id), {})
        ip_val = str(data.get('ip_address') if 'ip_address' in data else (existing_m.get('ip_address') or '')).strip()
        pc_val = str(data.get('pc_name') if 'pc_name' in data else (existing_m.get('pc_name') or '')).strip()
        ima_db.set_machine_network_info(machine_id, ip_address=ip_val, pc_name=pc_val)

    if 'preventive_resp_id' in data:
        r_raw = str(data.get('preventive_resp_id', '') or '').strip()
        if r_raw and r_raw not in ('0', 'none', 'None'):
            try:
                rid = int(r_raw)
                u_obj = user_mgr.get_user_by_id(rid)
                if u_obj:
                    rname = str(u_obj.get('name') or u_obj.get('username') or '').strip()
                    ima_db.set_machine_preventive_responsible(machine_id, rid, rname)
            except (TypeError, ValueError):
                pass
        else:
            ima_db.set_machine_preventive_responsible(machine_id, None, '')

    msg = f"Machine '{machine_id}' mise à jour avec succès."
    if _wants_json_response():
        return jsonify({'success': ok, 'message': msg}), 200 if ok else 400
    flash(msg if ok else "Erreur lors de la mise à jour machine.", "success" if ok else "danger")
    return redirect(next_url if next_url.startswith('/') else url_for('admin') + '#hierarchy')

@app.route('/settings/reset_db', methods=['POST'])
@admin_required
def reset_db():
    try:
        ima_db.clear_all_data()
        flash("Base de données curative réinitialisée (machines conservées).", "warning")
    except Exception as e:
        flash(f"Erreur lors de la réinitialisation : {e}", "danger")
    return redirect(url_for('admin'))

@app.route('/settings/purge_pma', methods=['POST'])
@admin_required
def purge_pma():
    try:
        paths = pma_config.get_all_excel_paths()
        for p in paths:
            if os.path.exists(p):
                os.remove(p)
        pma_config.set_last_excel_path("")
        invalidate_pma_cache()
        flash("Toutes les données PMA et plannings ont été purgés avec succès.", "warning")
    except Exception as e:
        flash(f"Erreur lors de la purge : {e}", "danger")
    return redirect(url_for('admin'))

@app.route('/export/excel')
@admin_required
def export_excel():
    try:
        filepath = export_interventions_to_excel(ima_db)
        if filepath and os.path.exists(filepath):
            return send_file(filepath, as_attachment=True)
    except Exception as e:
        logger.error(f"Excel export error: {e}")
    flash("Aucune donnée à exporter ou erreur lors de l'exportation.", "warning")
    return redirect(url_for('admin'))

@app.route('/export/pdf')
@admin_required
def export_pdf():
    try:
        pma_engine = get_pma_engine()
        filepath   = export_dashboard_pdf(ima_db, pma_engine)
        if filepath and os.path.exists(filepath):
            return send_file(filepath, as_attachment=True)
    except Exception as e:
        logger.error(f"PDF export error: {e}")
    flash("Erreur lors de la génération du PDF.", "danger")
    return redirect(url_for('admin'))

# =============================================================
# PMA ROUTES
# =============================================================

@app.route('/pma')
@login_required
def pma_dashboard():
    import re as _re

    current_iso_w       = datetime.datetime.now().isocalendar()[1]
    current_iso_w_label = f"S{current_iso_w}"

    month  = request.args.get('month', '')
    sheet  = request.args.get('sheet', '')
    # Default to current week if no week filter is provided
    week   = request.args.get('week', current_iso_w_label)
    search = request.args.get('search', '').lower().strip()
    val_status = request.args.get('validation_status', request.args.get('val_status', '')).strip().upper()
    # Track if user explicitly cleared week filter
    no_week = 'week' in request.args and request.args.get('week', '') == ''
    if no_week:
        week = ''

    eng = get_pma_engine()
    df  = eng.current_df

    hier = resolve_request_hierarchy()

    tasks = []
    if df is not None and not df.empty:
        col_month = 'Month' if 'Month' in df.columns else ('month' if 'month' in df.columns else None)
        col_sheet = 'Sheet' if 'Sheet' in df.columns else ('sheet' if 'sheet' in df.columns else None)
        col_week  = 'Week'  if 'Week'  in df.columns else ('week'  if 'week'  in df.columns else None)
        col_equip = 'Equipment' if 'Equipment' in df.columns else 'equipment'
        col_type  = 'Type'  if 'Type'  in df.columns else 'type'
        col_stat  = 'Status' if 'Status' in df.columns else 'status'
        col_ri    = 'Raw_Index' if 'Raw_Index' in df.columns else 'raw_index'

        filtered = df
        if month and col_month:
            filtered = filtered[filtered[col_month].astype(str) == month]
        if sheet and col_sheet:
            filtered = filtered[filtered[col_sheet].astype(str) == sheet]
        if week and col_week:
            # Normalize: digits only match so S33, 33, KW33, W33 all match week 33
            week_digits = _re.sub(r'\D', '', str(week))
            if week_digits:
                filtered = filtered[
                    filtered[col_week].astype(str).str.replace(r'\D', '', regex=True) == week_digits
                ]
            else:
                filtered = filtered[filtered[col_week].astype(str) == week]

        records = filtered.to_dict('records')

        for r in records:
            equip = str(r.get(col_equip, '')).strip()
            type_ = str(r.get(col_type, '')).strip()
            sheet_name = str(r.get(col_sheet, '') if col_sheet else '').strip()

            # Strict guard: skip any metadata / user / signature rows
            if not equip or equip.upper() in ['ADMIN', 'ROLE', 'TECHNICIAN', 'TECHNICIEN', 'SIGNATURES', 'SIGNATURE', 'USER', 'NAN'] or 'SIGNATURE' in sheet_name.upper():
                continue

            zone = str(r.get('Zone', sheet_name)).strip()
            grp_val = zone if zone and zone.lower() != 'nan' else sheet_name
            if hier["has_filter"]:
                if not (record_matches_hierarchy(equip, sheet_name, hier) or record_matches_hierarchy(equip, grp_val, hier)):
                    continue

            if search and search not in equip.lower() and search not in type_.lower():
                continue

            carte = str(r.get('Carte', '')).strip()

            tasks.append({
                "equipment":    equip,
                "machine_name": str(r.get('Machine_Name', equip)).strip(),
                "zone":         grp_val,
                "group":        grp_val,
                "carte":        carte if carte and carte.lower() != 'nan' else '',
                "type":         type_,
                "week":         str(r.get(col_week, '') if col_week else ''),
                "month":        str(r.get(col_month, '') if col_month else ''),
                "status":       str(r.get(col_stat, '')),
                "sheet":        sheet_name,
                "raw_index":    str(r.get(col_ri, ''))
            })

        # Sync any past completed web checklists into permanent document storage
        try:
            prev_doc_mgr.sync_checklist_executions(
                checklist_mgr,
                os.path.join(pma_config.active_base, "documents", "preventive_uploads")
            )
        except Exception as _e_sync:
            logger.error(f"[PMA] Error syncing checklist executions to documents: {_e_sync}")

        # Map preventive documents (both web checklists and manual table scans)
        try:
            doc_map = prev_doc_mgr.get_all_documents_map()
        except Exception as _e_doc:
            logger.error(f"[PMA] Error loading doc_map: {_e_doc}")
            doc_map = {}

        manual_docs_count = 0
        pending_validations_count = 0

        for t in tasks:
            k_full = prev_doc_mgr.build_task_key(t['sheet'], t['raw_index'], t['equipment'], t['week'], t['type'])
            k_simple = f"{str(t['sheet']).strip().lower()}__{str(t['raw_index']).strip()}"
            k_equip_week = f"{str(t['equipment']).strip().lower()}__{str(t['week']).strip().lower()}__{str(t['type']).strip().lower().replace(' ', '_')}"
            k_sheet_equip = f"{str(t['sheet']).strip().lower()}__{str(t['equipment']).strip().lower()}__{str(t['week']).strip().lower()}"
            k_equip_w = f"{str(t['equipment']).strip().lower()}__{str(t['week']).strip().lower()}"

            # Aggregate matching documents without duplicates
            matching = []
            seen_ids = set()
            for key in [k_full, k_simple, k_equip_week, k_sheet_equip, k_equip_w]:
                for d in doc_map.get(key, []):
                    if d['id'] not in seen_ids:
                        seen_ids.add(d['id'])
                        matching.append(d)

            t['documents'] = matching
            t['doc_count'] = len(matching)
            t['has_documents'] = len(matching) > 0
            if matching:
                manual_docs_count += len(matching)
                latest = matching[0]
                t['latest_doc'] = latest
                # Check validation status across all attached documents
                has_validated = any(d.get('validation_status') == 'VALIDATED' for d in matching)
                has_pending = any(d.get('validation_status') == 'PENDING' for d in matching)
                if has_validated:
                    t['doc_status'] = 'VALIDATED'
                    t['status'] = 'COMPLÉTÉ'
                elif has_pending:
                    t['doc_status'] = 'PENDING'
                    pending_validations_count += 1
                else:
                    t['doc_status'] = latest.get('validation_status')
            else:
                t['latest_doc'] = None
                t['doc_status'] = None

            # Compute standardized validation status for UI and filtering
            is_done = (str(t.get('status', '')).upper().strip() in ('COMPLÉTÉ', 'COMPLETE', 'DONE', 'OK', 'TERMINÉ')) or (t.get('doc_status') == 'VALIDATED')
            is_prog = (str(t.get('status', '')).upper().strip() in ('EN COURS', 'IN PROGRESS', 'EN_COURS')) or (t.get('doc_status') == 'PENDING')
            t['is_done'] = is_done
            t['is_in_progress'] = is_prog and not is_done
            t['val_status'] = 'VALIDATED' if is_done else ('IN_PROGRESS' if is_prog else 'NOT_VALIDATED')

        # Compute accurate stats BEFORE filtering by validation status
        t_total = len(tasks)
        t_done = sum(1 for t in tasks if t['is_done'])
        t_in_progress = sum(1 for t in tasks if t['is_in_progress'])
        t_pending = t_total - t_done - t_in_progress
        t_rate = round((t_done / t_total) * 100) if t_total > 0 else 0

        # Filter by validation status if requested
        if val_status and val_status != 'ALL':
            if val_status in ('VALIDATED', 'DONE', 'COMPLETED'):
                tasks = [t for t in tasks if t['val_status'] == 'VALIDATED']
            elif val_status in ('NOT_VALIDATED', 'TODO', 'PENDING'):
                tasks = [t for t in tasks if t['val_status'] == 'NOT_VALIDATED']
            elif val_status in ('IN_PROGRESS', 'PROGRESS'):
                tasks = [t for t in tasks if t['val_status'] == 'IN_PROGRESS']

        # Always sort: active/in-progress first, pending action second, completed tasks last
        def sort_key(t):
            priority = 0 if t['is_in_progress'] else (2 if t['is_done'] else 1)
            w_str   = str(t.get('week', ''))
            digits  = "".join(filter(str.isdigit, w_str))
            w_num   = int(digits) if digits else 999
            return (priority, w_num)

        tasks.sort(key=sort_key)

    is_filtered = bool(month or sheet or week or search or hier.get("has_filter") or (val_status and val_status != 'ALL'))
    if tasks or (df is not None and not df.empty):
        stats = {
            'total': t_total if 't_total' in locals() else len(tasks),
            'done': t_done if 't_done' in locals() else 0,
            'in_progress': t_in_progress if 't_in_progress' in locals() else 0,
            'pending': t_pending if 't_pending' in locals() else 0,
            'rate': t_rate if 't_rate' in locals() else 0,
            'manual_docs_count': manual_docs_count if 'manual_docs_count' in locals() else 0,
            'pending_validations': pending_validations_count if 'pending_validations_count' in locals() else 0,
            'is_filtered': is_filtered
        }
    else:
        raw_stats = eng.get_stats(
            allowed_groups=hier["matched"]["groups"] if hier["has_filter"] else None,
            allowed_equipments=hier["matched"]["equipments"] if hier["has_filter"] else None
        )
        stats = {
            'total': raw_stats.get('total', 0) if not is_filtered else 0,
            'done': raw_stats.get('done', 0) if not is_filtered else 0,
            'in_progress': 0,
            'pending': raw_stats.get('pending', 0) if not is_filtered else 0,
            'rate': raw_stats.get('rate', 0) if not is_filtered else 0,
            'manual_docs_count': 0,
            'pending_validations': 0,
            'is_filtered': is_filtered
        }

    months, sheets, weeks = [], [], []
    if eng.current_df is not None and not eng.current_df.empty:
        for m_col in ['Month', 'month']:
            if m_col in eng.current_df.columns:
                months = sorted([str(m) for m in eng.current_df[m_col].dropna().unique() if str(m).strip()])
                break
        for s_col in ['Sheet', 'sheet']:
            if s_col in eng.current_df.columns:
                sheets = sorted([
                    str(s) for s in eng.current_df[s_col].dropna().unique()
                    if str(s).strip() and not any(k in str(s).upper() for k in ['SIGNATURE', 'USER', 'ACCOUNT', 'LOGIN', 'TECH'])
                ])
                break
        for w_col in ['Week', 'week']:
            if w_col in eng.current_df.columns:
                weeks = sorted([str(w) for w in eng.current_df[w_col].dropna().unique() if str(w).strip()])
                break

    current_iso_w = datetime.datetime.now().isocalendar()[1]
    current_iso_w_label = f"S{current_iso_w}"

    email_cfg = pma_config.load_json(os.path.join(pma_config.active_base, "email_config.json"))

    return render_template('pma_dashboard.html',
                           tasks=tasks, stats=stats,
                           months=months, sheets=sheets, weeks=weeks,
                           hierarchy=hier,
                           current_month=month, current_sheet=sheet,
                           current_week=week, current_search=search,
                           current_val_status=val_status,
                           current_iso_w_label=current_iso_w_label,
                           email_config=email_cfg)

@app.route('/pma/upload', methods=['POST'])
@admin_required
def pma_upload():
    file = request.files.get('excel_file')
    if file and file.filename:
        safe_filename = file.filename.replace('/', '_').replace('\\', '_').strip()
        path = os.path.join(pma_config.active_base, safe_filename)
        file.save(path)
        pma_config.set_last_excel_path(path)
        invalidate_pma_cache()
        eng = get_pma_engine(force=True)
        upserted, deleted = replace_pma_machines_to_ima(eng.current_df)
        msg = f"Planning '{safe_filename}' ajouté avec succès ({upserted} machines synchronisées pour les interventions)."
        if deleted > 0:
            msg += f" {deleted} machine(s) absente(s) du nouveau fichier supprimée(s) du parc."
        flash(msg, "success")
    else:
        flash("Aucun fichier sélectionné.", "danger")
    return redirect(url_for('admin'))

@app.route('/pma/complete-task', methods=['POST'])
@login_required
def complete_task():
    data      = request.get_json() or {}
    sheet     = data.get('sheet', '')
    raw_index = data.get('raw_index', '')
    task_type = data.get('type', '')

    eng = get_pma_engine()
    try:
        ok = eng.complete_task(sheet, raw_index, task_type, session.get('name'), session.get('shift'))
        if ok:
            pma_file = pma_config.get_last_excel_path()
            if pma_file and os.path.exists(pma_file):
                eng.add_excel_signature(
                    pma_file,
                    session.get('name', 'Technicien'),
                    session.get('role', 'Technician'),
                    matricule=session.get('matricule', '')
                )
            invalidate_pma_cache()
            return jsonify({"status": "success"})
    except Exception as e:
        logger.error(f"Complete task error: {e}")
    return jsonify({"status": "error", "message": "Impossible de valider la tâche."}), 400

@app.route('/pma/reset-task', methods=['POST'])
@admin_required
def reset_task():
    data      = request.get_json() or {}
    sheet     = data.get('sheet', '')
    raw_index = data.get('raw_index', '')
    task_type = data.get('type', 'Monthly')

    eng = get_pma_engine()
    try:
        import ast
        if isinstance(raw_index, str):
            try:
                raw_index = ast.literal_eval(raw_index)
            except Exception:
                pass
        ok = eng.reset_task_status(sheet, raw_index, task_type)
        if ok:
            invalidate_pma_cache()
            return jsonify({"status": "success"})
    except Exception as e:
        logger.error(f"Reset task error: {e}")
    return jsonify({"status": "error", "message": "Impossible de réinitialiser la tâche."}), 400


def _parse_pma_raw_index(raw_index):
    import ast
    if isinstance(raw_index, (tuple, list)) and len(raw_index) == 2:
        return (int(raw_index[0]), int(raw_index[1]))
    if isinstance(raw_index, str) and raw_index.strip():
        try:
            parsed = ast.literal_eval(raw_index.strip())
            if isinstance(parsed, (tuple, list)) and len(parsed) == 2:
                return (int(parsed[0]), int(parsed[1]))
        except Exception:
            pass
    return None


def _resolve_pma_task_coords(eng, sheet, raw_index, equipment, week, task_type):
    parsed = _parse_pma_raw_index(raw_index)
    if parsed is not None:
        return sheet, parsed, task_type
    df = getattr(eng, 'current_df', None)
    if df is None or df.empty:
        return sheet, None, task_type
    eq_l = str(equipment or '').strip().lower()
    wk_l = str(week or '').strip().lower()
    sh_l = str(sheet or '').strip().lower()
    tp_l = str(task_type or '').strip().lower()
    for _, row in df.iterrows():
        r_eq = str(row.get('Equipment', '') or '').strip().lower()
        r_wk = str(row.get('Week', '') or '').strip().lower()
        r_sh = str(row.get('Sheet', '') or '').strip().lower()
        r_tp = str(row.get('Type', '') or '').strip().lower()
        if eq_l and r_eq != eq_l:
            continue
        if wk_l and r_wk != wk_l:
            continue
        if sh_l and r_sh != sh_l:
            continue
        if tp_l and r_tp and r_tp != tp_l:
            continue
        ri = _parse_pma_raw_index(row.get('Raw_Index'))
        if ri is not None:
            return str(row.get('Sheet', sheet) or sheet), ri, str(row.get('Type', task_type) or task_type or 'Monthly')
    return sheet, None, task_type


def _revert_pma_task_to_non_validated(sheet, raw_index, equipment, week, task_type):
    """Revert a preventive task to Non Validé (H/M) in Excel while keeping it in the planning list."""
    eng = get_pma_engine()
    res_sheet, parsed_ri, res_type = _resolve_pma_task_coords(eng, sheet, raw_index, equipment, week, task_type)
    if res_sheet and parsed_ri is not None:
        if eng.reset_task_status(res_sheet, parsed_ri, res_type or 'Monthly'):
            invalidate_pma_cache()
            return True
    return False


def _delete_linked_exec_for_doc(doc_dict):
    """Delete checklist execution linked to a preventive document (including synced PDFs)."""
    deleted = 0
    if not doc_dict:
        return 0
    exec_ids = set()
    if doc_dict.get('checklist_exec_id'):
        try:
            exec_ids.add(int(doc_dict['checklist_exec_id']))
        except Exception:
            pass
    stored = str(doc_dict.get('stored_filename', '') or '')
    m = re.search(r'_exec(\d+)\.pdf$', stored, re.IGNORECASE)
    if m:
        exec_ids.add(int(m.group(1)))
    for eid in exec_ids:
        if checklist_mgr.delete_execution(eid):
            deleted += 1
    return deleted


@app.route('/pma/record/delete', methods=['POST'])
@admin_required
def delete_pma_record():
    """
    Admin / Owner only: cancel/remove a preventive validation (associated documents and
    linked checklist execution) and revert the scheduled Excel cell back to Non Validé (H/M)
    so the task stays in the preventive list.
    """
    data           = request.get_json() or {}
    sheet          = str(data.get('sheet', '') or '').strip()
    raw_index      = data.get('raw_index', '')
    equipment      = str(data.get('equipment', '') or '').strip()
    week           = str(data.get('week', '') or '').strip()
    task_type      = str(data.get('type', data.get('task_type', '')) or '').strip()

    if not sheet and not equipment:
        return jsonify({"status": "error", "success": False, "message": "Identifiant de tâche préventive manquant."}), 400

    deleted_docs = 0
    deleted_execs = 0

    try:
        doc_map = prev_doc_mgr.get_all_documents_map()
        k_full = prev_doc_mgr.build_task_key(sheet, str(raw_index), equipment, week, task_type)
        k_simple = f"{sheet.lower()}__{str(raw_index).strip()}"
        k_equip_week = f"{equipment.lower()}__{week.lower()}__{task_type.lower().replace(' ', '_')}"
        k_sheet_equip = f"{sheet.lower()}__{equipment.lower()}__{week.lower()}"

        seen_doc_ids = set()
        for key in [k_full, k_simple, k_equip_week, k_sheet_equip]:
            for d in doc_map.get(key, []):
                # Guard: never delete documents from a different task_type or different sheet
                d_type = str(d.get('task_type', '') or '').strip().lower()
                if task_type and d_type and d_type != task_type.lower():
                    continue
                d_id = d.get('id')
                if d_id and d_id not in seen_doc_ids:
                    seen_doc_ids.add(d_id)
                    deleted_execs += _delete_linked_exec_for_doc(d)
                    ok_del, _ = prev_doc_mgr.delete_document(int(d_id))
                    if ok_del:
                        deleted_docs += 1

        # Also clean up any matching checklist executions so sync_checklist_executions doesn't re-create them
        if equipment and week:
            with checklist_mgr._get_conn() as _conn:
                _cur = _conn.cursor()
                if sheet:
                    _cur.execute(
                        "DELETE FROM checklist_executions WHERE lower(trim(equipment)) = ? AND lower(trim(week)) = ? AND lower(trim(sheet)) = ?",
                        (equipment.lower(), week.lower(), sheet.lower())
                    )
                else:
                    _cur.execute(
                        "DELETE FROM checklist_executions WHERE lower(trim(equipment)) = ? AND lower(trim(week)) = ?",
                        (equipment.lower(), week.lower())
                    )
                deleted_execs += _cur.rowcount or 0
                _conn.commit()

        # Always reset the Excel cell back to Non Validé (H/M) instead of deleting the planned task
        excel_updated = _revert_pma_task_to_non_validated(sheet, raw_index, equipment, week, task_type)

        if excel_updated or deleted_docs > 0 or deleted_execs > 0:
            invalidate_pma_cache()
            new_stats = get_pma_engine().get_stats()
            return jsonify({
                "status": "success",
                "success": True,
                "deleted_docs": deleted_docs,
                "deleted_executions": deleted_execs,
                "excel_updated": excel_updated,
                "stats": new_stats,
                "message": "Tâche remise en Non Validé dans la liste préventive."
            })

        return jsonify({
            "status": "error",
            "success": False,
            "message": "Aucune validation ou tâche correspondante trouvée à réinitialiser."
        }), 404
    except Exception as e:
        logger.error(f"delete_pma_record error: {e}")
        return jsonify({"status": "error", "success": False, "message": str(e)}), 500


# =============================================================
# PREVENTIVE MANUAL VALIDATION & DOCUMENT UPLOAD ROUTES
# =============================================================

@app.route('/pma/document/upload', methods=['POST'])
@login_required
def pma_document_upload():
    """Upload a scanned or photographed manual preventive table."""
    file = request.files.get('file')
    if not file or not file.filename:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'success': False, 'message': "Aucun fichier sélectionné."}), 400
        flash("Aucun fichier sélectionné.", "danger")
        return redirect(url_for('pma_dashboard'))

    sheet = request.form.get('sheet', '').strip()
    raw_index = request.form.get('raw_index', '').strip()
    equipment = request.form.get('equipment', '').strip()
    machine_name = request.form.get('machine_name', equipment).strip()
    task_type = request.form.get('task_type', '').strip()
    week = request.form.get('week', '').strip()
    month = request.form.get('month', '').strip()
    completion_date = request.form.get('completion_date', '').strip() or datetime.date.today().strftime('%Y-%m-%d')
    comments = request.form.get('comments', '').strip()

    # Rule: Automatic Validation When Uploading a File
    # Every successful upload automatically validates and completes the preventive task
    initial_status = "VALIDATED"

    tech_name = session.get('name') or session.get('username') or 'Technicien'
    tech_mat = session.get('matricule') or ''
    tech_id = session.get('user_id')
    shift = session.get('shift') or 'A'

    ok, msg, doc = prev_doc_mgr.save_uploaded_document(
        file_obj=file,
        equipment=equipment,
        machine_name=machine_name,
        sheet=sheet,
        raw_index=raw_index,
        task_type=task_type,
        week=week,
        month=month,
        technician_name=tech_name,
        technician_matricule=tech_mat,
        technician_id=tech_id,
        shift=shift,
        completion_date=completion_date,
        comments=comments,
        initial_status=initial_status
    )

    if not ok:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'success': False, 'message': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('pma_dashboard', week=week, sheet=sheet))

    # Automatic task completion in PMA Engine and Excel signature
    if doc:
        try:
            prev_doc_mgr.validate_document(doc['id'], validated_by=tech_name)
            eng = get_pma_engine()
            completed = eng.complete_task(sheet, raw_index, task_type, tech_name, shift)
            if not completed and eng.current_df is not None and not eng.current_df.empty:
                # Fallback locator: find row by equipment and sheet/week
                df = eng.current_df
                mask = (df['Equipment'].astype(str).str.strip().str.lower() == equipment.lower())
                if sheet:
                    mask &= (df['Sheet'].astype(str).str.strip().str.lower() == sheet.lower())
                if week:
                    week_digits = re.sub(r'\D', '', str(week))
                    if week_digits and 'Week' in df.columns:
                        mask &= (df['Week'].astype(str).str.replace(r'\D', '', regex=True) == week_digits)
                matched_rows = df[mask]
                if not matched_rows.empty:
                    found_idx = matched_rows.iloc[0].get('Raw_Index')
                    found_sheet = matched_rows.iloc[0].get('Sheet') or sheet
                    if found_idx:
                        eng.complete_task(found_sheet, found_idx, task_type, tech_name, shift)

            pma_file = pma_config.get_last_excel_path()
            if pma_file and os.path.exists(pma_file):
                eng.add_excel_signature(
                    pma_file,
                    tech_name,
                    session.get('role', 'Technician'),
                    matricule=tech_mat
                )
            invalidate_pma_cache()
            logger.info(f"[PMA-DOC] Task auto-completed via upload validation: {equipment} / {sheet} / raw_index={raw_index}")
        except Exception as e:
            logger.error(f"[PMA-DOC] Error auto-completing task in engine on upload: {e}")

    success_msg = f"Tableau préventif pour {equipment} enregistré et validé avec succès !"

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
        return jsonify({
            'success': True,
            'message': success_msg,
            'document': doc
        })

    flash(success_msg, "success")
    return redirect(url_for('pma_dashboard', week=week, sheet=sheet))


@app.route('/pma/document/task-docs')
@login_required
def pma_document_task_docs():
    """Returns JSON list of all documents attached to a specific task."""
    sheet = request.args.get('sheet', '')
    raw_index = request.args.get('raw_index', '')
    equipment = request.args.get('equipment', '')
    week = request.args.get('week', '')
    task_type = request.args.get('task_type', '')

    docs = prev_doc_mgr.get_documents_for_task(
        sheet=sheet, raw_index=raw_index, equipment=equipment, week=week, task_type=task_type
    )
    return jsonify({'success': True, 'documents': docs, 'count': len(docs)})


def _resolve_safe_doc_path(file_path: str) -> Optional[str]:
    """
    Safely resolves any document path (relative or absolute) to a verified
    absolute file path on disk, preventing Flask send_file from prepending root_path.
    """
    if not file_path:
        return None
    file_path_str = str(file_path).strip()

    # 1. If already absolute and exists
    if os.path.isabs(file_path_str) and os.path.isfile(file_path_str):
        return os.path.abspath(file_path_str)

    # 2. Check relative to current working directory (workspace root)
    cand_cwd = os.path.abspath(file_path_str)
    if os.path.isfile(cand_cwd):
        return cand_cwd

    # 3. Check inside active_base/documents/preventive_uploads by basename
    base_name = os.path.basename(file_path_str)
    cand_uploads = os.path.abspath(os.path.join(pma_config.active_base, "documents", "preventive_uploads", base_name))
    if os.path.isfile(cand_uploads):
        return cand_uploads

    # 4. Check relative to active_base
    cand_base = os.path.abspath(os.path.join(pma_config.active_base, file_path_str))
    if os.path.isfile(cand_base):
        return cand_base

    # 5. Check relative to web_portal directory parent
    cand_parent = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", file_path_str))
    if os.path.isfile(cand_parent):
        return cand_parent

    return None


@app.route('/pma/document/file/<int:doc_id>')
@login_required
def pma_document_view_file(doc_id: int):
    """Serve the original uploaded document for inline browser viewing with auto-resolution and healing."""
    doc = prev_doc_mgr.get_document_by_id(doc_id)
    if not doc:
        return "Document introuvable.", 404

    raw_path = doc.get('file_path') or ''
    file_path = _resolve_safe_doc_path(raw_path)

    # Auto-healing: if file is not found on disk, but it is a checklist execution PDF, regenerate it
    if not file_path:
        stored_fn = doc.get('stored_filename') or os.path.basename(raw_path)
        match = re.search(r'exec(\d+)', stored_fn or raw_path)
        if match:
            exec_id = int(match.group(1))
            exec_record = checklist_mgr.get_execution_by_id(exec_id)
            if exec_record:
                version_id = exec_record.get('version_id')
                tasks = checklist_mgr.get_items_for_version(version_id) if version_id else []
                regen_dir = os.path.join(pma_config.active_base, "documents", "preventive_uploads")
                os.makedirs(regen_dir, exist_ok=True)
                regen_path = os.path.abspath(os.path.join(regen_dir, stored_fn or f"checklist_web_exec{exec_id}.pdf"))
                try:
                    from core.checklist_pdf_generator import generate_completed_checklist_pdf
                    if generate_completed_checklist_pdf(exec_record, tasks, regen_path) and os.path.isfile(regen_path):
                        file_path = regen_path
                        with prev_doc_mgr._get_conn() as conn:
                            conn.cursor().execute("UPDATE preventive_documents SET file_path = ? WHERE id = ?", (regen_path, doc_id))
                            conn.commit()
                        logger.info(f"[PMA-DOC] Auto-healed and regenerated PDF for doc #{doc_id}: {regen_path}")
                except Exception as _e_reg:
                    logger.error(f"[PMA-DOC] Error regenerating missing doc PDF: {_e_reg}")

    if not file_path or not os.path.isfile(file_path):
        return "Fichier physique introuvable sur le disque.", 404

    # ALWAYS pass an absolute path to send_file so Flask does not prepend root_path
    abs_file_path = os.path.abspath(file_path)
    mimetype = doc.get('mime_type') or ('application/pdf' if doc.get('file_type') == 'pdf' else 'image/jpeg')
    return send_file(abs_file_path, mimetype=mimetype, as_attachment=False)


@app.route('/pma/document/download/<int:doc_id>')
@login_required
def pma_document_download(doc_id: int):
    """Download the original uploaded document with its original filename."""
    doc = prev_doc_mgr.get_document_by_id(doc_id)
    if not doc:
        return "Document introuvable.", 404

    raw_path = doc.get('file_path') or ''
    file_path = _resolve_safe_doc_path(raw_path)
    if not file_path or not os.path.isfile(file_path):
        return "Fichier physique introuvable sur le disque.", 404

    abs_file_path = os.path.abspath(file_path)
    return send_file(
        abs_file_path,
        as_attachment=True,
        download_name=doc.get('original_filename') or os.path.basename(abs_file_path)
    )


@app.route('/pma/document/validate/<int:doc_id>', methods=['POST'])
@admin_required
def pma_document_validate(doc_id: int):
    """Validate a pending document and complete the preventive task."""
    validated_by = session.get('username') or session.get('name') or 'admin'
    ok, msg, doc = prev_doc_mgr.validate_document(doc_id, validated_by=validated_by)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400

    # Also complete the task in the Excel planning engine
    try:
        eng = get_pma_engine()
        eng.complete_task(
            doc.get('sheet', ''),
            doc.get('raw_index', ''),
            doc.get('task_type', ''),
            doc.get('technician_name') or validated_by,
            doc.get('shift') or 'A'
        )
        invalidate_pma_cache()
        logger.info(f"[PMA-DOC] Validated document #{doc_id} and marked task complete: {doc.get('equipment')}")
    except Exception as e:
        logger.error(f"[PMA-DOC] Error updating Excel task after doc validation: {e}")

    return jsonify({
        'success': True,
        'message': "Document validé avec succès ! La tâche a été marquée complétée dans le planning.",
        'document': doc
    })


@app.route('/pma/document/reject/<int:doc_id>', methods=['POST'])
@admin_required
def pma_document_reject(doc_id: int):
    """Reject an uploaded document with an optional reason."""
    rejected_by = session.get('username') or session.get('name') or 'admin'
    data = request.get_json(silent=True) or {}
    reason = data.get('reason') or request.form.get('reason', '')

    ok, msg, doc = prev_doc_mgr.reject_document(doc_id, rejected_by=rejected_by, reason=reason)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400

    return jsonify({
        'success': True,
        'message': "Document rejeté avec succès.",
        'document': doc
    })


@app.route('/pma/document/delete/<int:doc_id>', methods=['POST'])
@admin_required
def pma_document_delete(doc_id: int):
    """Delete an uploaded document and revert the preventive task back to Non Validé if no validated doc remains."""
    doc = prev_doc_mgr.get_document_by_id(doc_id)
    if not doc:
        return jsonify({'success': False, 'message': 'Document introuvable.'}), 404

    _delete_linked_exec_for_doc(doc)
    ok, msg = prev_doc_mgr.delete_document(doc_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400

    # Revert task back to Non Validé unless another VALIDATED doc remains on that exact task
    doc_map = prev_doc_mgr.get_all_documents_map()
    remaining_validated = False
    for key in [
        prev_doc_mgr.build_task_key(doc.get('sheet', ''), doc.get('raw_index', ''), doc.get('equipment', ''), doc.get('week', ''), doc.get('task_type', '')),
        f"{str(doc.get('sheet', '')).lower()}__{str(doc.get('equipment', '')).lower()}__{str(doc.get('week', '')).lower()}",
    ]:
        if any(d.get('validation_status') == 'VALIDATED' for d in doc_map.get(key, [])):
            remaining_validated = True
            break
    if not remaining_validated:
        _revert_pma_task_to_non_validated(
            doc.get('sheet', ''), doc.get('raw_index', ''), doc.get('equipment', ''),
            doc.get('week', ''), doc.get('task_type', '')
        )

    return jsonify({'success': True, 'message': msg})


@app.route('/pma/checklist')
@login_required
def checklist():
    sheet        = request.args.get('sheet', '')
    idx          = request.args.get('idx', '')
    type_        = request.args.get('type', '')
    equip        = request.args.get('equip', '')
    week         = request.args.get('week', '')
    selected_vid = request.args.get('version_id', type=int)

    active_templates = checklist_mgr.get_all_active_templates_list()

    chk_data = None
    if selected_vid:
        items = checklist_mgr.get_items_for_version(selected_vid)
        if items:
            with checklist_mgr._get_conn() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT v.id as version_id, v.version_number, v.original_filename, d.name as checklist_name
                    FROM checklist_versions v JOIN checklist_definitions d ON v.definition_id = d.id
                    WHERE v.id = ?
                """, (selected_vid,))
                row = cur.fetchone()
                if row:
                    chk_data = dict(row)
                    chk_data["items"] = items

    template_param = request.args.get('template', '')
    if not chk_data and template_param != '__generic__':
        chk_data = checklist_mgr.get_active_checklist(equipment=equip, task_type=type_)

    if chk_data:
        tasks = chk_data.get("items", [])
        template_found = True
        active_version_id = chk_data.get("version_id")
        active_template_name = f"{chk_data.get('checklist_name')} (V{chk_data.get('version_number')})"
    else:
        tasks = GENERIC_TASKS
        template_found = False
        active_version_id = None
        active_template_name = "Checklist Générique (8 points)"

    # New checklist execution always starts 100% empty (no pre-filled answers)
    return render_template(
        'checklist.html',
        sheet=sheet, idx=idx, type=type_, equip=equip, week=week,
        tasks=tasks, template_found=template_found,
        all_templates=active_templates,
        active_version_id=active_version_id,
        active_template=active_template_name
    )

@app.route('/pma/checklist/save', methods=['POST'])
@login_required
def checklist_save():
    sheet        = request.form.get('sheet', '')
    idx          = request.form.get('idx', '')
    task_type    = request.form.get('type', '')
    equip        = request.form.get('equip', '')
    week         = request.form.get('week', '')
    version_id   = request.form.get('version_id', type=int)
    task_count   = int(request.form.get('task_count', 0))

    answers = {}
    for n in range(1, task_count + 1):
        status = request.form.get(f'status_{n}', '').strip()
        val    = request.form.get(f'val_{n}', '').strip()
        obs    = request.form.get(f'obs_{n}', '').strip()
        if status or val or obs:
            answers[str(n)] = {'status': status, 'val': val, 'obs': obs}

    # Fetch tasks from DB version or fallback
    if version_id:
        tasks = checklist_mgr.get_items_for_version(version_id)
    else:
        chk_data = checklist_mgr.get_active_checklist(equipment=equip, task_type=task_type)
        tasks = chk_data.get("items", []) if chk_data else GENERIC_TASKS
        if chk_data:
            version_id = chk_data.get("version_id")

    # Resolve master template file path
    template_path = checklist_mgr.get_template_file_path(
        version_id=version_id, equipment=equip, task_type=task_type
    )

    now_str    = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    safe_equip = (equip or 'equip').replace('/', '_').replace(' ', '_').replace(':', '_')
    safe_week  = (week or 'week').replace('/', '_').replace(' ', '_')
    if template_path:
        orig_base = os.path.splitext(os.path.basename(template_path))[0]
        out_name = f"{orig_base}_{safe_equip}_{safe_week}_{now_str}.xlsx"
    else:
        out_name = f"checklist_{safe_equip}_{safe_week}_{now_str}.xlsx"

    filled_dir = pma_config.dirs.get('filled', os.path.join(pma_config.active_base, 'PPE_Filled'))
    os.makedirs(filled_dir, exist_ok=True)
    out_path   = os.path.join(filled_dir, out_name)

    metadata = {
        'technician':    session.get('name', 'Technicien'),
        'matricule':     session.get('matricule', ''),
        'shift':         session.get('shift', 'A'),
        'equip':         equip,
        'type':          task_type,
        'sheet':         sheet,
        'week':          week,
        'version_id':    version_id,
        'template_path': template_path or '',
    }

    # 1. PHYSICAL EXCEL SAVE (COPY MASTER TEMPLATE -> FILL CELLS -> SAVE COPY)
    excel_saved = False
    try:
        excel_saved = save_filled_checklist(tasks, answers, metadata, out_path)
    except Exception as e:
        logger.error(f"[EXCEL] Save exception: {e}", exc_info=True)
        excel_saved = False

    # 2. STRICT PHYSICAL FILE EXISTENCE VALIDATION
    if not excel_saved or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        logger.error(f"[EXCEL] Physical file validation failed: {out_path}")
        flash("Erreur lors de l'enregistrement du fichier Excel physique.", "danger")
        return redirect(url_for('pma_dashboard'))

    logger.info(f"[EXCEL] Physical file validated successfully: {out_path} ({os.path.getsize(out_path)} bytes)")

    # 3. RECORD EXECUTION IN DATABASE (ONLY AFTER PHYSICAL FILE VALIDATION)
    exec_id = None
    try:
        exec_id = checklist_mgr.record_execution(
            version_id=version_id,
            equipment=equip,
            task_type=task_type,
            sheet=sheet,
            week=week,
            month=datetime.datetime.now().strftime('%B'),
            technician_name=session.get('name', 'Technicien'),
            technician_matricule=session.get('matricule', ''),
            shift=session.get('shift', 'A'),
            answers=answers,
            filled_excel_path=out_path
        )
    except Exception as e:
        logger.error(f"[EXCEL] Record execution error: {e}")

    # 3b. AUTOMATICALLY GENERATE & PERMANENTLY SAVE COMPLETED CHECKLIST PDF DOCUMENT
    if exec_id:
        try:
            pdf_dir = os.path.join(pma_config.active_base, "documents", "preventive_uploads")
            os.makedirs(pdf_dir, exist_ok=True)
            pdf_filename = f"checklist_web_{safe_equip}_{safe_week}_exec{exec_id}.pdf"
            pdf_path = os.path.join(pdf_dir, pdf_filename)
            
            exec_record = checklist_mgr.get_execution_by_id(exec_id)
            if exec_record:
                from core.checklist_pdf_generator import generate_completed_checklist_pdf
                pdf_ok = generate_completed_checklist_pdf(exec_record, tasks, pdf_path)
                if pdf_ok and os.path.isfile(pdf_path):
                    prev_doc_mgr.register_document_file(
                        equipment=equip,
                        machine_name=equip,
                        sheet=sheet,
                        raw_index=str(idx),
                        task_type=task_type,
                        week=week,
                        month=datetime.datetime.now().strftime('%B'),
                        file_path=pdf_path,
                        original_filename=f"Checklist_{safe_equip}_{safe_week}.pdf",
                        file_type='pdf',
                        mime_type='application/pdf',
                        technician_name=session.get('name', 'Technicien'),
                        technician_matricule=session.get('matricule', ''),
                        technician_id=session.get('user_id'),
                        shift=session.get('shift', 'A'),
                        completion_date=datetime.date.today().strftime('%Y-%m-%d'),
                        comments='Checklist préventive validée via formulaire web',
                        validation_status='VALIDATED',
                        validated_by=session.get('name', 'Système')
                    )
                    logger.info(f"[CHECKLIST-DOC] Auto-generated & registered completed checklist PDF: {pdf_path}")
        except Exception as e:
            logger.error(f"[CHECKLIST-DOC] Error auto-generating checklist PDF: {e}", exc_info=True)

    # 4. COMPLETE PMA TASK & ADD SIGNATURE
    eng = get_pma_engine()
    if eng.complete_task(sheet, idx, task_type, session.get('name'), session.get('shift')):
        pma_file = pma_config.get_last_excel_path()
        if pma_file and os.path.exists(pma_file):
            eng.add_excel_signature(
                pma_file,
                session.get('name', 'Technicien'),
                session.get('role', 'Technician'),
                matricule=session.get('matricule', '')
            )
        invalidate_pma_cache()

    flash(f"Checklist Excel enregistrée avec succès ({out_name}) — {len(answers)}/{len(tasks)} points validés.", "success")
    return redirect(url_for('pma_dashboard'))


# ─── Download completed Excel (filled copy of original master template) ───────
@app.route('/pma/checklist/download/<int:exec_id>')
@login_required
def checklist_download(exec_id: int):
    """
    Download the completed checklist Excel for a past execution.
    The file is the original master template with technician results filled in.
    If the physical file is missing, it is regenerated on-the-fly from the DB answers
    using the same master template copy-and-fill pipeline.
    """
    from flask import send_file as _send_file
    exec_record = checklist_mgr.get_execution_by_id(exec_id)
    if not exec_record:
        flash("Exécution introuvable.", "danger")
        return redirect(url_for('pma_dashboard'))

    filled_path = exec_record.get('filled_excel_path', '')
    if filled_path and os.path.isfile(filled_path):
        return _send_file(
            filled_path,
            as_attachment=True,
            download_name=os.path.basename(filled_path)
        )

    # File missing → regenerate from original master template + saved DB answers
    version_id  = exec_record.get('version_id')
    equip       = exec_record.get('equipment', '')
    task_type   = exec_record.get('task_type', '')
    week        = exec_record.get('week', '')
    answers_raw = exec_record.get('answers', {})

    if version_id:
        tasks = checklist_mgr.get_items_for_version(version_id)
    else:
        chk = checklist_mgr.get_active_checklist(equipment=equip, task_type=task_type)
        tasks = chk.get('items', []) if chk else GENERIC_TASKS
        if chk:
            version_id = chk.get('version_id')

    template_path = checklist_mgr.get_template_file_path(
        version_id=version_id, equipment=equip, task_type=task_type
    )
    if not template_path:
        flash("Template Excel introuvable. Veuillez le ré-importer dans Administration → Checklists.", "danger")
        return redirect(url_for('pma_dashboard'))

    now_str    = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    safe_equip = equip.replace('/', '_').replace(' ', '_')
    orig_base  = os.path.splitext(os.path.basename(template_path))[0]
    out_name   = f"{orig_base}_{safe_equip}_{now_str}.xlsx"
    filled_dir = pma_config.dirs.get('filled', os.path.join(pma_config.active_base, 'PPE_Filled'))
    out_path   = os.path.join(filled_dir, out_name)

    meta = {
        'technician':    exec_record.get('technician_name', ''),
        'matricule':     exec_record.get('technician_matricule', ''),
        'shift':         exec_record.get('shift', ''),
        'equip':         equip,
        'type':          task_type,
        'sheet':         exec_record.get('sheet', ''),
        'week':          week,
        'version_id':    version_id,
        'template_path': template_path,
    }
    try:
        ok = save_filled_checklist(tasks, answers_raw, meta, out_path)
        if not ok or not os.path.isfile(out_path):
            flash("Impossible de régénérer le fichier Excel.", "danger")
            return redirect(url_for('pma_dashboard'))
    except Exception as e:
        logger.error(f"Checklist regeneration error for exec {exec_id}: {e}")
        flash("Erreur lors de la régénération du fichier Excel.", "danger")
        return redirect(url_for('pma_dashboard'))

    return _send_file(
        out_path,
        as_attachment=True,
        download_name=os.path.basename(out_path)
    )


# =============================================================
# PMA CHECKLIST EXECUTION DELETE (ADMIN)
# =============================================================

def _cleanup_exec_and_revert_task(exec_ids: list[int]):
    """Remove synced checklist PDFs and revert affected Excel tasks back to Non Validé."""
    if not exec_ids:
        return
    with checklist_mgr._get_conn() as conn:
        cur = conn.cursor()
        placeholders = ",".join("?" for _ in exec_ids)
        cur.execute(f"SELECT id, sheet, week, equipment, task_type FROM checklist_executions WHERE id IN ({placeholders})", exec_ids)
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        eid = r["id"]
        with prev_doc_mgr._get_conn() as pconn:
            pcur = pconn.cursor()
            pcur.execute("SELECT id FROM preventive_documents WHERE stored_filename LIKE ?", (f"%_exec{eid}.pdf",))
            doc_ids = [dr[0] for dr in pcur.fetchall()]
        for did in doc_ids:
            prev_doc_mgr.delete_document(int(did))
        _revert_pma_task_to_non_validated(
            r.get("sheet", ""), "", r.get("equipment", ""), r.get("week", ""), r.get("task_type", "")
        )


@app.route('/pma/checklist/delete/<int:exec_id>', methods=['POST'])
@admin_required
def checklist_delete(exec_id):
    """Admin: delete a checklist execution and return its task to Non Validé."""
    try:
        _cleanup_exec_and_revert_task([exec_id])
        ok = checklist_mgr.delete_execution(exec_id)
        if ok:
            invalidate_pma_cache()
            return jsonify({"status": "success", "message": "Validation supprimée — tâche remise en Non Validé."})
        else:
            return jsonify({"status": "error", "message": "Enregistrement introuvable."}), 404
    except Exception as e:
        logger.error(f"checklist_delete error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/pma/checklist/delete-bulk', methods=['POST'])
@admin_required
def checklist_delete_bulk():
    """Admin: delete multiple checklist executions and return their tasks to Non Validé."""
    data = request.get_json() or {}
    ids = data.get('ids', [])
    if not ids:
        return jsonify({"status": "error", "message": "Aucun identifiant fourni."}), 400
    try:
        ids = [int(i) for i in ids]
        _cleanup_exec_and_revert_task(ids)
        count = checklist_mgr.delete_executions_bulk(ids)
        invalidate_pma_cache()
        return jsonify({"status": "success", "deleted": count,
                        "message": f"{count} exécution(s) supprimée(s) — tâches remises en Non Validé."})
    except Exception as e:
        logger.error(f"checklist_delete_bulk error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


# =============================================================
# PMA ANALYTICS
# =============================================================

@app.route('/pma/analytics')
@admin_required
def pma_analytics():
    month     = request.args.get('month', 'All')
    week      = request.args.get('week', 'All')
    sheet     = request.args.get('sheet', 'All')
    machine   = request.args.get('machine', 'All')
    status    = request.args.get('status', 'All')
    task_type = request.args.get('type', 'All')

    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    eng = get_pma_engine()
    data = eng.get_filtered_pma_analytics(
        month=month,
        week=week,
        sheet=sheet,
        machine=machine,
        status=status,
        task_type=task_type,
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )
    pma_file = pma_config.get_last_excel_path()
    has_excel = bool(pma_file and os.path.exists(pma_file))

    return render_template('pma_analytics.html', data=data, hierarchy=hier, has_excel=has_excel, filters={
        "month": month,
        "week": week,
        "sheet": sheet,
        "machine": machine,
        "status": status,
        "type": task_type
    })

@app.route('/api/analytics/pma')
@admin_required
def api_analytics_pma():
    month     = request.args.get('month', 'All')
    week      = request.args.get('week', 'All')
    sheet     = request.args.get('sheet', 'All')
    machine   = request.args.get('machine', 'All')
    status    = request.args.get('status', 'All')
    task_type = request.args.get('type', 'All')

    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    eng = get_pma_engine()
    data = eng.get_filtered_pma_analytics(
        month=month,
        week=week,
        sheet=sheet,
        machine=machine,
        status=status,
        task_type=task_type,
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )
    return jsonify(data)

@app.route('/pma/analytics/export')
@admin_required
def pma_analytics_export():
    import io, csv
    month     = request.args.get('month', 'All')
    week      = request.args.get('week', 'All')
    sheet     = request.args.get('sheet', 'All')
    machine   = request.args.get('machine', 'All')
    status    = request.args.get('status', 'All')
    task_type = request.args.get('type', 'All')

    hier = resolve_request_hierarchy()
    matched_groups = hier["matched"]["groups"] if hier["has_filter"] else None
    matched_equips = hier["matched"]["equipments"] if hier["has_filter"] else None

    eng = get_pma_engine()
    data = eng.get_filtered_pma_analytics(
        month=month,
        week=week,
        sheet=sheet,
        machine=machine,
        status=status,
        task_type=task_type,
        allowed_groups=matched_groups,
        allowed_equipments=matched_equips
    )

    output = io.StringIO()
    writer = csv.writer(output, delimiter=';')
    writer.writerow(['Equipement', 'Nom Machine', 'Zone / Ligne', 'Carte', 'Type / Frequence', 'Semaine', 'Mois', 'Statut'])

    for row in data.get('tasks', []):
        writer.writerow([
            row.get('equipment', ''),
            row.get('machine_name', ''),
            row.get('zone', ''),
            row.get('carte', ''),
            row.get('type', ''),
            row.get('week', ''),
            row.get('month', ''),
            row.get('status', '')
        ])

    output.seek(0)
    bytes_out = io.BytesIO(output.getvalue().encode('utf-8-sig'))
    return send_file(bytes_out, mimetype='text/csv', as_attachment=True, download_name=f'analyse_preventive_{datetime.date.today().isoformat()}.csv')

@app.route('/api/pma/weekly')
@admin_required
def api_pma_weekly():
    eng = get_pma_engine()
    df  = eng.current_df
    if df is None or df.empty:
        return jsonify({"tasks": [], "total": 0, "done": 0, "pending": 0})

    current_week = datetime.datetime.now().isocalendar()[1]
    week_labels  = [f"S{current_week}", f"KW {current_week}", f"KW{current_week}"]

    col_week   = 'Week'   if 'Week'   in df.columns else 'week'
    col_equip  = 'Equipment' if 'Equipment' in df.columns else 'equipment'
    col_type   = 'Type'   if 'Type'   in df.columns else 'type'
    col_sheet  = 'Sheet'  if 'Sheet'  in df.columns else 'sheet'
    col_status = 'Status' if 'Status' in df.columns else 'status'
    col_ri     = 'Raw_Index' if 'Raw_Index' in df.columns else 'raw_index'

    filtered = df[df[col_week].astype(str).isin(week_labels)]
    records  = filtered.to_dict('records')
    tasks    = []
    for r in records:
        status = str(r.get(col_status, '')).upper().strip()
        tasks.append({
            "equipment": str(r.get(col_equip, '')),
            "type":      str(r.get(col_type, '')),
            "week":      str(r.get(col_week, '')),
            "sheet":     str(r.get(col_sheet, '')),
            "status":    status,
            "raw_index": str(r.get(col_ri, ''))
        })

    done = sum(1 for t in tasks if t['status'] == 'COMPLÉTÉ')
    return jsonify({"tasks": tasks, "total": len(tasks), "done": done, "pending": len(tasks) - done})

# =============================================================
# ANOMALY REPORT (accessible to all authenticated users)
# =============================================================

@app.route('/pma/anomaly', methods=['GET', 'POST'])
@login_required
def anomaly_report():
    if request.method == 'POST':
        machine_id   = request.form.get('machine_id', '').strip()
        anomaly_type = request.form.get('anomaly_type', '').strip()
        description  = request.form.get('description', '').strip()

        if not machine_id or not description:
            flash("Veuillez remplir tous les champs obligatoires.", "danger")
            return redirect(url_for('anomaly_report'))

        # Resolve authentic machine_name and group_name from Parc Machines
        m_info = next(
            (m for m in ima_db.get_all_machines() if str(m.get('machine_id', '')).strip() == machine_id),
            {}
        )
        real_name  = m_info.get('machine_name') or machine_id
        real_group = m_info.get('group_name') or 'ANOMALIE'
        real_sap   = m_info.get('sap_code') or ''

        try:
            data = {
                'machine_id':        machine_id,
                'machine_name':      real_name,
                'group_name':        real_group,
                'fault_type':        anomaly_type,
                'fault_description': f"[ANOMALIE] {anomaly_type}: {description}",
                'category':          'ANOMALY',
                'technician_name':   session.get('name', ''),
                'technician_mat':    session.get('matricule', ''),
                'start_time':        datetime.datetime.now().isoformat(),
                'end_time':          None,
                'downtime_minutes':  0,
                'status':            'OPEN',
                'code_asp':          real_sap,
                'shift':             session.get('shift', ''),
                'remarks':           description
            }
            code = ima_db.create_intervention(data)
        except Exception as e:
            logger.error(f"Anomaly DB error: {e}")
            code = None

        # 1. In-App Web Notification broadcast to ALL users
        try:
            decl_name = session.get('name', '') or session.get('user', 'Technicien')
            ima_db.create_web_notification(
                title=f"🚨 Anomalie : {machine_id} ({anomaly_type or 'Critique'})",
                message=f"[{real_group}] {description}",
                notif_type="ANOMALY",
                severity="CRITICAL",
                machine_id=machine_id,
                group_name=real_group,
                intervention_code=code or "",
                link_url=url_for('intervention_detail', code=code) if code else url_for('interventions'),
                created_by=decl_name,
            )
        except Exception as _wn_err:
            logger.warning(f"Anomaly web notification error: {_wn_err}")

        # 2. Asynchronous Email Notification to ALL active users + email_config recipients
        try:
            from web_portal.utils.email_service import notify_anomaly_started_async
            all_user_emails = user_mgr.get_all_active_user_emails()
            notify_anomaly_started_async(
                anomaly_data=data,
                code=code or "",
                data_dir=pma_config.active_base,
                user_emails=all_user_emails,
                base_url=request.url_root.rstrip('/'),
            )
        except Exception as e:
            logger.warning(f"Anomaly email broadcast error: {e}")

        flash(f"Anomalie enregistrée{f' (code: {code})' if code else ''} et alerte diffusée (Web + Email).", "success")
        return redirect(url_for('pma_dashboard'))

    all_machines = ima_db.get_all_machines()
    if not all_machines:
        sync_pma_machines_to_ima()
        all_machines = ima_db.get_all_machines()
    seen_ids = set()
    clean_machines = []
    for m in all_machines:
        mid = str(m.get('machine_id', '')).strip()
        if mid and mid not in seen_ids:
            seen_ids.add(mid)
            clean_machines.append(m)
    clean_machines.sort(key=lambda x: (str(x.get('group_name', 'Général')), str(x.get('machine_id', ''))))
    return render_template('anomaly_report.html', machines=clean_machines)

# =============================================================
# MANAGER ACTION PLAN
# =============================================================

@app.route('/manager-plan')
@admin_required
def manager_plan():
    meetings       = load_meetings(MANAGER_PLAN_PATH)
    actions        = load_actions(MANAGER_PLAN_PATH)
    kpis           = get_action_kpis(actions)
    kanban = {
        'Backlog':  [a for a in actions if a.get('Statut') == 'Backlog'],
        'En cours': [a for a in actions if a.get('Statut') == 'En cours'],
        'Terminée': [a for a in actions if a.get('Statut') == 'Terminée'],
        'Bloquée':  [a for a in actions if a.get('Statut') == 'Bloquée'],
    }
    meeting_titles = [m.get('Titre', '') for m in meetings if m.get('Titre')]
    email_path     = os.path.join(pma_config.active_base, "email_config.json")
    email_cfg      = pma_config.load_json(email_path, {})
    return render_template(
        'manager_plan.html',
        meetings=meetings, actions=actions,
        kpis=kpis, kanban=kanban,
        meeting_titles=meeting_titles,
        email_config=email_cfg
    )

@app.route('/manager-plan/meeting/add', methods=['POST'])
@admin_required
def manager_plan_add_meeting():
    meeting = {
        'Date':         request.form.get('date', datetime.date.today().isoformat()),
        'Titre':        request.form.get('titre', '').strip(),
        'Responsable':  request.form.get('responsable', '').strip(),
        'Participants': request.form.get('participants', '').strip(),
        'Statut':       request.form.get('statut', 'Planifiée'),
        'Notes':        request.form.get('notes', '').strip(),
    }
    if not meeting['Titre']:
        flash("Le titre de la réunion est requis.", "danger")
        return redirect(url_for('manager_plan'))
    if save_meeting(MANAGER_PLAN_PATH, meeting):
        flash("Réunion ajoutée avec succès.", "success")
    else:
        flash("Erreur lors de l'enregistrement de la réunion.", "danger")
    return redirect(url_for('manager_plan'))

@app.route('/manager-plan/action/add', methods=['POST'])
@admin_required
def manager_plan_add_action():
    action = {
        'Action':      request.form.get('action', '').strip(),
        'Responsable': request.form.get('responsable', '').strip(),
        'Échéance':    request.form.get('echeance', '').strip(),
        'Statut':      request.form.get('statut', 'Backlog'),
        'Notes':       request.form.get('notes', '').strip(),
        'Réunion_Ref': request.form.get('reunion_ref', '').strip(),
    }
    if not action['Action']:
        flash("La description de l'action est requise.", "danger")
        return redirect(url_for('manager_plan'))
    if save_action(MANAGER_PLAN_PATH, action):
        flash("Action ajoutée avec succès.", "success")
    else:
        flash("Erreur lors de l'enregistrement de l'action.", "danger")
    return redirect(url_for('manager_plan'))

@app.route('/manager-plan/action/<action_id>/update', methods=['POST'])
@admin_required
def manager_plan_update_action(action_id):
    new_status = request.form.get('statut', '')
    if new_status and update_action_status(MANAGER_PLAN_PATH, action_id, new_status):
        flash(f"Statut mis à jour → {new_status}.", "success")
    else:
        flash("Mise à jour échouée.", "danger")
    return redirect(url_for('manager_plan'))

@app.route('/manager-plan/action/<action_id>/delete', methods=['POST'])
@admin_required
def manager_plan_delete_action(action_id):
    if delete_action(MANAGER_PLAN_PATH, action_id):
        flash("Action supprimée.", "success")
    else:
        flash("Suppression échouée.", "danger")
    return redirect(url_for('manager_plan'))

@app.route('/api/manager-plan/kpis')
@admin_required
def api_manager_plan_kpis():
    actions = load_actions(MANAGER_PLAN_PATH)
    return jsonify(get_action_kpis(actions))


# ─── Email notifications: Réunion ─────────────────────────────────────────────

@app.route('/manager-plan/meeting/notify', methods=['POST'])
@admin_required
def manager_plan_notify_meeting():
    """Send an email notification about a meeting to all participants."""
    from web_portal.utils.email_service import send_email_core, parse_recipients, get_default_smtp_config

    email_path = os.path.join(pma_config.active_base, "email_config.json")
    email_cfg  = pma_config.load_json(email_path, {})
    sender     = email_cfg.get('sender') or email_cfg.get('sender_email', '')
    password   = email_cfg.get('password', '')
    smtp_server= email_cfg.get('smtp_server', '')
    smtp_port  = int(email_cfg.get('smtp_port', 587))
    security   = email_cfg.get('security', 'STARTTLS')

    if not sender:
        flash("Configuration email non définie. Veuillez configurer l'adresse email d'envoi dans Administration → Paramètres Email.", "warning")
        return redirect(url_for('manager_plan'))

    # Collect form fields
    titre        = request.form.get('titre', '').strip()
    date_reunion = request.form.get('date', '').strip()
    responsable  = request.form.get('responsable', '').strip()
    participants = request.form.get('participants', '').strip()
    notes        = request.form.get('notes', '').strip()
    custom_emails= request.form.get('custom_emails', '').strip()

    # Build recipient list from participants field + extra custom emails
    all_recipients_raw = ', '.join(filter(None, [participants, custom_emails]))
    recipients = parse_recipients(all_recipients_raw)

    if not recipients:
        flash("Aucun email de participant valide. Ajoutez des adresses email aux participants.", "warning")
        return redirect(url_for('manager_plan'))

    if not smtp_server:
        def_host, _, _ = get_default_smtp_config(sender)
        smtp_server = def_host

    expediteur_name = session.get('name') or session.get('username') or 'Administration SEBN-TN'

    subject = f"📅 [RÉUNION] {titre} — {date_reunion}"
    body_text = (
        f"Bonjour,\n\n"
        f"Vous êtes convoqué(e) à la réunion suivante :\n\n"
        f"  Titre        : {titre}\n"
        f"  Date         : {date_reunion}\n"
        f"  Responsable  : {responsable}\n"
        f"  Participants : {participants}\n"
        f"  Notes / Ordre du Jour : {notes or '—'}\n\n"
        f"Merci de confirmer votre présence.\n\n"
        f"Cordialement,\n{expediteur_name}\nSEBN-TN Maintenance System"
    )
    body_html = f"""
    <div style="max-width:600px; margin:0 auto; font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
                border:1px solid #E2E8F0; border-radius:12px; overflow:hidden; background:#FFFFFF;
                box-shadow:0 4px 20px rgba(0,0,0,0.06);">
        <div style="background:linear-gradient(135deg,#2E008B 0%,#5B21B6 100%); padding:22px 28px; color:#FFFFFF;">
            <div style="font-size:11px; font-weight:800; letter-spacing:1.5px; opacity:0.85; text-transform:uppercase;">SEBN-TN — Plan de Réunion</div>
            <h2 style="margin:8px 0 2px; font-size:20px; font-weight:800; color:#FFFFFF;">📅 Convocation à une Réunion</h2>
            <div style="font-size:13px; opacity:0.9;">{date_reunion}</div>
        </div>
        <div style="padding:24px 28px;">
            <p style="font-size:14px; color:#334155; line-height:1.6; margin-top:0;">Bonjour,<br>
            Vous êtes convoqué(e) à la réunion suivante :</p>
            <table style="width:100%; border-collapse:collapse; font-size:13px; margin:16px 0;">
                <tr><td style="padding:8px 12px; background:#F8FAFC; border:1px solid #E2E8F0; font-weight:700; width:150px; color:#2E008B;">📌 Titre</td>
                    <td style="padding:8px 12px; border:1px solid #E2E8F0; font-weight:700; color:#1E293B;">{titre}</td></tr>
                <tr><td style="padding:8px 12px; background:#F8FAFC; border:1px solid #E2E8F0; font-weight:700; color:#2E008B;">📅 Date</td>
                    <td style="padding:8px 12px; border:1px solid #E2E8F0;">{date_reunion}</td></tr>
                <tr><td style="padding:8px 12px; background:#F8FAFC; border:1px solid #E2E8F0; font-weight:700; color:#2E008B;">👤 Responsable</td>
                    <td style="padding:8px 12px; border:1px solid #E2E8F0;">{responsable}</td></tr>
                <tr><td style="padding:8px 12px; background:#F8FAFC; border:1px solid #E2E8F0; font-weight:700; color:#2E008B;">👥 Participants</td>
                    <td style="padding:8px 12px; border:1px solid #E2E8F0;">{participants}</td></tr>
                {"<tr><td style='padding:8px 12px; background:#F8FAFC; border:1px solid #E2E8F0; font-weight:700; color:#2E008B;'>📋 Notes</td><td style='padding:8px 12px; border:1px solid #E2E8F0;'>" + notes + "</td></tr>" if notes else ""}
            </table>
            <div style="background:#F0F4FF; border-left:4px solid #2E008B; padding:12px 16px; border-radius:0 8px 8px 0; font-size:12px; color:#475569; margin-top:16px;">
                Merci de confirmer votre présence. En cas d'empêchement, veuillez contacter le responsable.
            </div>
        </div>
        <div style="background:#F8FAFC; border-top:1px solid #E2E8F0; padding:14px 28px; font-size:11px; color:#94A3B8; text-align:center;">
            SEBN-TN Maintenance System — Notification automatique
        </div>
    </div>
    """

    ok, msg = send_email_core(
        smtp_server=smtp_server, smtp_port=smtp_port, security=security,
        sender_email=sender, app_password=password,
        recipients=recipients, subject=subject,
        body_text=body_text, body_html=body_html
    )

    if ok:
        flash(f"✅ Notification envoyée à {len(recipients)} participant(s) : {', '.join(recipients)}", "success")
    else:
        flash(f"❌ Erreur d'envoi email : {msg}", "danger")
    return redirect(url_for('manager_plan'))


# ─── Email notifications: Plan d'Action ───────────────────────────────────────

@app.route('/manager-plan/action/notify', methods=['POST'])
@admin_required
def manager_plan_notify_action():
    """Send an email notification about an action item to its responsible + extra recipients."""
    from web_portal.utils.email_service import send_email_core, parse_recipients, get_default_smtp_config

    email_path = os.path.join(pma_config.active_base, "email_config.json")
    email_cfg  = pma_config.load_json(email_path, {})
    sender     = email_cfg.get('sender') or email_cfg.get('sender_email', '')
    password   = email_cfg.get('password', '')
    smtp_server= email_cfg.get('smtp_server', '')
    smtp_port  = int(email_cfg.get('smtp_port', 587))
    security   = email_cfg.get('security', 'STARTTLS')

    if not sender:
        flash("Configuration email non définie. Veuillez configurer l'adresse email d'envoi dans Administration → Paramètres Email.", "warning")
        return redirect(url_for('manager_plan'))

    action_desc  = request.form.get('action', '').strip()
    responsable  = request.form.get('responsable', '').strip()
    echeance     = request.form.get('echeance', '').strip()
    statut       = request.form.get('statut', '').strip()
    notes        = request.form.get('notes', '').strip()
    reunion_ref  = request.form.get('reunion_ref', '').strip()
    custom_emails= request.form.get('custom_emails', '').strip()

    all_raw = ', '.join(filter(None, [responsable, custom_emails]))
    recipients = parse_recipients(all_raw)

    if not recipients:
        flash("Aucun email valide. Ajoutez des adresses email au champ Responsable ou emails additionnels.", "warning")
        return redirect(url_for('manager_plan'))

    if not smtp_server:
        def_host, _, _ = get_default_smtp_config(sender)
        smtp_server = def_host

    expediteur_name = session.get('name') or session.get('username') or 'Administration SEBN-TN'

    statut_colors = {
        'Backlog': '#94A3B8', 'En cours': '#F59E0B', 'Terminée': '#10B981', 'Bloquée': '#EF4444'
    }
    statut_color = statut_colors.get(statut, '#6366F1')

    subject = f"📋 [ACTION] {action_desc[:60]}{'...' if len(action_desc) > 60 else ''} — Échéance: {echeance}"
    body_text = (
        f"Bonjour,\n\n"
        f"Une action vous est assignée dans le Plan d'Action SEBN-TN :\n\n"
        f"  Action       : {action_desc}\n"
        f"  Responsable  : {responsable}\n"
        f"  Échéance     : {echeance or '—'}\n"
        f"  Statut       : {statut}\n"
        f"  Réunion réf. : {reunion_ref or '—'}\n"
        f"  Notes        : {notes or '—'}\n\n"
        f"Merci de mettre à jour le statut de cette action dans l'application.\n\n"
        f"Cordialement,\n{expediteur_name}\nSEBN-TN Maintenance System"
    )
    body_html = f"""
    <div style="max-width:600px; margin:0 auto; font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
                border:1px solid #E2E8F0; border-radius:12px; overflow:hidden; background:#FFFFFF;
                box-shadow:0 4px 20px rgba(0,0,0,0.06);">
        <div style="background:linear-gradient(135deg,#1E293B 0%,#2E008B 100%); padding:22px 28px; color:#FFFFFF;">
            <div style="font-size:11px; font-weight:800; letter-spacing:1.5px; opacity:0.85; text-transform:uppercase;">SEBN-TN — Plan d'Action</div>
            <h2 style="margin:8px 0 2px; font-size:20px; font-weight:800; color:#FFFFFF;">📋 Action Assignée</h2>
            <div style="display:inline-block; background:{statut_color}; color:#fff; padding:3px 12px; border-radius:20px; font-size:12px; font-weight:700; margin-top:4px;">{statut}</div>
        </div>
        <div style="padding:24px 28px;">
            <p style="font-size:14px; color:#334155; line-height:1.6; margin-top:0;">Bonjour,<br>
            Une action vous est assignée dans le Plan d'Action SEBN-TN :</p>
            <div style="background:#F8FAFC; border:1px solid #E2E8F0; border-radius:10px; padding:16px 20px; margin:16px 0; font-size:13px;">
                <div style="font-weight:800; font-size:15px; color:#1E293B; margin-bottom:12px; border-bottom:1px solid #E2E8F0; padding-bottom:10px;">{action_desc}</div>
                <table style="width:100%; border-collapse:collapse;">
                    <tr><td style="padding:5px 0; font-weight:700; color:#2E008B; width:140px;">👤 Responsable</td>
                        <td style="padding:5px 0; color:#334155;">{responsable}</td></tr>
                    <tr><td style="padding:5px 0; font-weight:700; color:#2E008B;">📅 Échéance</td>
                        <td style="padding:5px 0; color:#DC2626; font-weight:700;">{echeance or '—'}</td></tr>
                    {"<tr><td style='padding:5px 0; font-weight:700; color:#2E008B;'>🔗 Réunion Réf.</td><td style='padding:5px 0; color:#334155;'>" + reunion_ref + "</td></tr>" if reunion_ref else ""}
                    {"<tr><td style='padding:5px 0; font-weight:700; color:#2E008B;'>📝 Notes</td><td style='padding:5px 0; color:#334155;'>" + notes + "</td></tr>" if notes else ""}
                </table>
            </div>
            <div style="background:#FFF7ED; border-left:4px solid #F59E0B; padding:12px 16px; border-radius:0 8px 8px 0; font-size:12px; color:#92400E;">
                ⚠️ Merci de mettre à jour le statut de cette action dans l'application de maintenance SEBN-TN.
            </div>
        </div>
        <div style="background:#F8FAFC; border-top:1px solid #E2E8F0; padding:14px 28px; font-size:11px; color:#94A3B8; text-align:center;">
            SEBN-TN Maintenance System — Notification automatique
        </div>
    </div>
    """

    ok, msg = send_email_core(
        smtp_server=smtp_server, smtp_port=smtp_port, security=security,
        sender_email=sender, app_password=password,
        recipients=recipients, subject=subject,
        body_text=body_text, body_html=body_html
    )

    if ok:
        flash(f"✅ Notification envoyée à {len(recipients)} destinataire(s) : {', '.join(recipients)}", "success")
    else:
        flash(f"❌ Erreur d'envoi email : {msg}", "danger")
    return redirect(url_for('manager_plan'))

# =============================================================
# DOCUMENT MANAGEMENT
# =============================================================

@app.route('/documents')
@login_required
def documents_page():
    """Public-facing document shortcuts page — DB-driven, no hardcoded paths."""
    docs = doc_mgr.get_all_documents(active_only=True)
    return render_template('documents.html', documents=docs)


@app.route('/documents/view/<int:doc_id>')
@login_required
def document_view(doc_id):
    """
    Protected document viewer / inline file server.
    Steps:
      1. Verify session
      2. Fetch metadata from DB
      3. Verify file exists inside safe storage boundary
      4. Serve inline (for PDF/images) or render viewer page
    """
    doc = doc_mgr.get_document(doc_id)
    if not doc or not doc.get('is_active', 0):
        flash("Document introuvable ou désactivé.", "danger")
        return redirect(url_for('documents_page'))

    # ?inline=1 → raw file for iframe/img src (PDF, images)
    if request.args.get('inline') == '1':
        abs_path = doc_mgr.get_abs_path(doc_id)
        if not abs_path:
            flash("Fichier non trouvé sur le serveur.", "danger")
            return redirect(url_for('documents_page'))
        mime_map = {
            'pdf': 'application/pdf',
            'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'xls': 'application/vnd.ms-excel',
            'xlsm': 'application/vnd.ms-excel.sheet.macroEnabled.12',
            'csv': 'text/csv; charset=utf-8',
            'txt': 'text/plain; charset=utf-8',
            'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            'doc': 'application/msword',
            'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
            'ppt': 'application/vnd.ms-powerpoint',
            'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif',
        }
        mimetype = mime_map.get(doc['file_type'].lower(), 'application/octet-stream')
        return send_file(abs_path, mimetype=mimetype)

    # Full viewer page
    return render_template('document_viewer.html', doc=doc)


@app.route('/documents/download/<int:doc_id>')
@login_required
def document_download(doc_id):
    """Protected force-download route."""
    doc = doc_mgr.get_document(doc_id)
    if not doc:
        flash("Document introuvable.", "danger")
        return redirect(url_for('documents_page'))

    abs_path = doc_mgr.get_abs_path(doc_id)
    if not abs_path:
        flash("Fichier non disponible sur le serveur.", "danger")
        return redirect(url_for('documents_page'))

    logger.info(f"[DOC] Download doc_id={doc_id} user={session.get('user')} file={doc['file_name']}")
    return send_file(abs_path, as_attachment=True, download_name=doc['file_name'])


# ── Administration ──────────────────────────────────────────────────────────

@app.route('/admin/documents')
@admin_required
def admin_documents():
    """Admin document management page (all docs, including inactive)."""
    docs = doc_mgr.get_all_documents(active_only=False)
    return render_template('admin_documents.html', docs=docs)


@app.route('/admin/documents/add', methods=['POST'])
@admin_required
def admin_documents_add():
    """Upload + register a new document directly in web storage."""
    display_name  = request.form.get('display_name', '').strip()
    display_order = int(request.form.get('display_order', 0) or 0)
    is_active     = int(request.form.get('is_active', 1) or 1)
    file_obj      = request.files.get('file')
    redirect_to   = request.form.get('redirect_to', 'admin_documents')
    target_url    = url_for('admin') + '#documents' if redirect_to == 'admin' else url_for('admin_documents')

    if not display_name:
        flash("Le nom du bouton est obligatoire.", "danger")
        return redirect(target_url)
    if not file_obj or file_obj.filename == '':
        flash("Veuillez sélectionner un fichier.", "danger")
        return redirect(target_url)

    ok, msg, doc_id = doc_mgr.create_document(
        display_name  = display_name,
        file_storage  = file_obj,
        display_order = display_order,
        is_active     = is_active
    )
    if ok and doc_id:
        try:
            d_rec = doc_mgr.get_document_by_id(doc_id)
            if d_rec and str(d_rec.get('stored_path', '')).lower().endswith(('.xlsx', '.xlsm', '.xls')):
                abs_p = doc_mgr.get_abs_path(doc_id)
                if abs_p:
                    sync_sap_from_excels(specific_path=abs_p, require_explicit_header=True)
        except Exception:
            pass
    flash(msg, "success" if ok else "danger")
    return redirect(target_url)


@app.route('/admin/documents/<int:doc_id>/replace', methods=['POST'])
@admin_required
def admin_documents_replace(doc_id):
    """Replace the physical file for a document — button label unchanged."""
    file_obj    = request.files.get('file')
    redirect_to = request.form.get('redirect_to', 'admin_documents')
    target_url  = url_for('admin') + '#documents' if redirect_to == 'admin' else url_for('admin_documents')

    if not file_obj or file_obj.filename == '':
        flash("Veuillez sélectionner un nouveau fichier.", "danger")
        return redirect(target_url)

    ok, msg = doc_mgr.replace_file(doc_id, file_obj)
    if ok:
        try:
            d_rec = doc_mgr.get_document_by_id(doc_id)
            if d_rec and str(d_rec.get('stored_path', '')).lower().endswith(('.xlsx', '.xlsm', '.xls')):
                abs_p = doc_mgr.get_abs_path(doc_id)
                if abs_p:
                    sync_sap_from_excels(specific_path=abs_p, require_explicit_header=True)
        except Exception:
            pass
    flash(msg, "success" if ok else "danger")
    return redirect(target_url)


@app.route('/admin/documents/<int:doc_id>/rename', methods=['POST'])
@admin_required
def admin_documents_rename(doc_id):
    """Update only the display name (button label)."""
    new_name    = request.form.get('display_name', '').strip()
    redirect_to = request.form.get('redirect_to', 'admin_documents')
    target_url  = url_for('admin') + '#documents' if redirect_to == 'admin' else url_for('admin_documents')

    ok, msg = doc_mgr.update_display_name(doc_id, new_name)
    flash(msg, "success" if ok else "danger")
    return redirect(target_url)


@app.route('/admin/documents/<int:doc_id>/toggle', methods=['POST'])
@admin_required
def admin_documents_toggle(doc_id):
    """Toggle is_active (show/hide from Documents page)."""
    redirect_to = request.form.get('redirect_to', 'admin_documents')
    target_url  = url_for('admin') + '#documents' if redirect_to == 'admin' else url_for('admin_documents')

    ok, msg, _ = doc_mgr.toggle_active(doc_id)
    flash(msg, "success" if ok else "danger")
    return redirect(target_url)


@app.route('/admin/documents/<int:doc_id>/reorder', methods=['POST'])
@admin_required
def admin_documents_reorder(doc_id):
    """Update display_order for a document."""
    redirect_to = request.form.get('redirect_to', 'admin_documents')
    target_url  = url_for('admin') + '#documents' if redirect_to == 'admin' else url_for('admin_documents')

    try:
        new_order = int(request.form.get('display_order', 0))
    except ValueError:
        new_order = 0
    doc_mgr.update_order(doc_id, new_order)
    return redirect(target_url)


@app.route('/admin/documents/<int:doc_id>/delete', methods=['POST'])
@admin_required
def admin_documents_delete(doc_id):
    """
    Soft delete: sets is_active=0, archives physical file as <file>.archived.
    Does NOT permanently remove anything — safe for historical references.
    """
    redirect_to = request.form.get('redirect_to', 'admin_documents')
    target_url  = url_for('admin') + '#documents' if redirect_to == 'admin' else url_for('admin_documents')

    ok, msg = doc_mgr.soft_delete(doc_id)
    logger.info(f"[DOC] Soft-delete doc_id={doc_id} user={session.get('user')} ok={ok}")
    flash(msg, "success" if ok else "danger")
    return redirect(target_url)


# =============================================================
# ERROR HANDLERS
# =============================================================

@app.errorhandler(404)
def not_found(e):
    return render_template('403.html'), 404

@app.errorhandler(500)
def server_error(e):
    logger.error(f"500 error: {e}")
    flash("Une erreur interne est survenue. Veuillez réessayer.", "danger")
    return redirect(url_for('index'))


if __name__ == '__main__':
    from core.ssl_helper import get_local_ip, run_dual_protocol_server

    http_port = int(os.environ.get('HTTP_PORT', os.environ.get('PORT', 5000)))
    https_port = int(os.environ.get('HTTPS_PORT', 5443))
    enable_http = os.environ.get('SEBN_HTTP', '1').lower() not in ('0', 'false', 'no')
    enable_https = os.environ.get('SEBN_HTTPS', '1').lower() not in ('0', 'false', 'no')
    lan_ip = get_local_ip()

    if enable_http:
        logger.info(f"HTTP server listening on http://localhost:{http_port} and http://{lan_ip}:{http_port}")
    if enable_https:
        logger.info(f"HTTPS server listening on https://localhost:{https_port} and https://{lan_ip}:{https_port}")

    run_dual_protocol_server(
        app,
        http_port=http_port,
        https_port=https_port,
        enable_http=enable_http,
        enable_https=enable_https,
    )
