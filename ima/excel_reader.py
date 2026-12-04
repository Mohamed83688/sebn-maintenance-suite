"""
IMA — Excel Calendrier Reader & Machine Catalogue Export
Reads the SEBN-TN maintenance schedule Excel to extract unique machines.
Completely independent from PMA's DataEngine.
"""
import os
import re
import unicodedata
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter


class CalendrierReader:
    """Reads SEBN-TN maintenance schedule Excel files and extracts machine data."""

    # Blacklisted sheet names (config / legend / meta sheets)
    SHEET_BLACKLIST = [
        "SOMMAIRE", "HELP", "LEGENDE", "SIGNATURES", "SIGNATURE",
        "USER", "USERS", "ACCOUNT", "LOGIN", "PARAM", "CONFIG", "BACKUP", "TEMPLATE", "FEUIL"
    ]

    def __init__(self):
        self.machines_df: pd.DataFrame | None = None
        self.source_path: str | None = None

    # ──────────────────────────────────────────────────────────────────
    #  CORE: Read Calendrier → Extract Unique Machines
    # ──────────────────────────────────────────────────────────────────
    def read_calendrier(self, file_path: str) -> pd.DataFrame:
        """
        Read the maintenance schedule Excel file.
        Returns a DataFrame with columns: Groupe, ID Machine, Nom Machine
        Each row is a unique machine found across all valid sheets.
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Fichier introuvable : {file_path}")

        ext = os.path.splitext(file_path)[1].lower()

        # Choose engine
        try:
            engine = "calamine"
            pd.read_excel(file_path, engine=engine, nrows=1)
        except Exception:
            engine = "openpyxl" if ext in [".xlsx", ".xlsm"] else "xlrd"

        all_machines = []

        with pd.ExcelFile(file_path, engine=engine) as xl:
            sheets = [
                s for s in xl.sheet_names
                if not any(b in s.upper().strip() for b in self.SHEET_BLACKLIST)
                and s.upper().strip() != "TABLE" and not s.upper().strip().startswith("TABLE ")
            ]

            for sheet_name in sheets:
                try:
                    df = pd.read_excel(xl, sheet_name=sheet_name, header=None)
                    if df.empty or len(df) < 2:
                        continue

                    # Find week start column and the header row index
                    week_start_col = None
                    header_row_idx = None
                    for i in range(min(20, len(df))):
                        row_vals = [str(x).upper().strip() for x in df.iloc[i]]
                        for j, val in enumerate(row_vals):
                            if val in ["S1", "S01", "W1", "W01", "KW 1", "KW1", "KW01", "KW 01", "KW.1", "WEEK 1"]:
                                week_start_col = j
                                header_row_idx = i
                                break
                            elif val.startswith("KW ") or val.startswith("S ") or val.startswith("W "):
                                suffix = val.split(" ")[-1]
                                if suffix.isdigit() and int(suffix) == 1:
                                    week_start_col = j
                                    header_row_idx = i
                                    break
                        if header_row_idx is not None:
                            break

                    if header_row_idx is None or week_start_col is None:
                        # Fallback for direct inventory sheets
                        for r_i in range(min(15, len(df))):
                            r_vals = [str(x).upper().strip() for x in df.iloc[r_i]]
                            col_m = None
                            col_n = None
                            col_g = None
                            col_s = None
                            for c_i, v in enumerate(r_vals):
                                if any(k in v for k in ['SAP', 'CODE SAP', 'SAP TN', 'N° SAP', 'CODE ASP']):
                                    col_s = c_i
                                elif any(k in v for k in ['ID MACHINE', 'CODE MACHINE', 'MACHINE', 'EQUIPMENT', 'EQUIPEMENT', 'ID_MACHINE']):
                                    col_m = c_i
                                elif any(k in v for k in ['NOM MACHINE', 'DESIGNATION', 'DÉSIGNATION', 'NOM', 'LIBELLE', 'DESCRIPTION']):
                                    col_n = c_i
                                elif any(k in v for k in ['GROUPE', 'ZONE', 'SECTEUR', 'GROUP', 'LIGNE']):
                                    col_g = c_i
                            if col_m is not None:
                                for row_idx in range(r_i + 1, len(df)):
                                    row = df.iloc[row_idx]
                                    raw_m = str(row[col_m]).strip() if col_m < len(row) and pd.notna(row[col_m]) else ""
                                    if not raw_m or raw_m.lower() in ["nan", "none", ""]:
                                        continue
                                    if raw_m.upper() in ['ID MACHINE', 'MACHINE', 'TOTAL', 'ROLE', 'ADMIN', 'USER', 'TECHNICIAN']:
                                        continue
                                    m_name = str(row[col_n]).strip() if col_n is not None and col_n < len(row) and pd.notna(row[col_n]) else raw_m
                                    m_grp = str(row[col_g]).strip() if col_g is not None and col_g < len(row) and pd.notna(row[col_g]) else sheet_name.strip()
                                    m_sap = str(row[col_s]).strip() if col_s is not None and col_s < len(row) and pd.notna(row[col_s]) else ""
                                    if m_sap.lower() in ["nan", "none"]:
                                        m_sap = ""
                                    all_machines.append({
                                        "Groupe": m_grp if m_grp and m_grp.lower() != 'nan' else "Général",
                                        "ID Machine": raw_m,
                                        "Nom Machine": m_name if m_name and m_name.lower() != 'nan' else raw_m,
                                        "SAP": m_sap
                                    })
                                break
                        continue

                    # Identify exact columns
                    hdr_row = [str(df.iloc[header_row_idx, c] or '').strip() for c in range(week_start_col)]
                    col_machine = None
                    col_name = None
                    col_group = None
                    col_sap = None

                    for c_i, h_val in enumerate(hdr_row):
                        h_up = h_val.upper()
                        if any(k in h_up for k in ['SAP', 'CODE SAP', 'SAP TN', 'N° SAP', 'CODE ASP']):
                            col_sap = c_i
                        elif any(k in h_up for k in ['SEMAINE', 'ID MACHINE', 'MACHINE', 'EQUIPMENT', 'EQUIPEMENT']):
                            col_machine = c_i
                        elif h_up in ['N°', 'NO', 'DESIGNATION', 'DÉSIGNATION', 'NOM MACHINE']:
                            col_name = c_i
                        elif any(k in h_up for k in ['ZONE', 'GROUPE', 'GROUP']):
                            col_group = c_i

                    if col_machine is None:
                        col_machine = week_start_col - 1

                    # Scan rows below header
                    for i in range(header_row_idx + 1, len(df)):
                        row = df.iloc[i]
                        if len(row) <= week_start_col:
                            continue

                        raw_m = str(row[col_machine]).strip() if col_machine < len(row) and pd.notna(row[col_machine]) else ""
                        if not raw_m or raw_m.lower() in ["nan", "none", ""]:
                            continue

                        raw_m_up = raw_m.upper()
                        noise = [
                            'ZONE', 'N° CARTE', 'SEMAINE', 'TOTAL', 'ROLE', 'ADMIN', 'ADMINISTRATEUR',
                            'SIGNATURES', 'SIGNATURE', 'TECHNICIAN', 'TECHNICIEN', 'USER', 'USERS',
                            'ACCOUNT', 'LOGIN', 'MATRICULE', 'DATE', 'SHIFT', 'EQUIPE', 'PAGE',
                            'RESP', 'REV', 'ANNEXE', 'SOMMAIRE', 'VALIDÉ', 'VALIDE', 'VISA'
                        ]
                        if raw_m_up in noise or raw_m_up.startswith('PPE-VA') or raw_m_up.startswith('ANNEXE'):
                            continue

                        # Group is strictly the Excel Sheet Tab name
                        group_name = sheet_name.strip()

                        m_name_val = str(row[col_name]).strip() if col_name is not None and col_name < len(row) and pd.notna(row[col_name]) else ""
                        machine_name = m_name_val if m_name_val and m_name_val.lower() != 'nan' else raw_m

                        sap_val = str(row[col_sap]).strip() if col_sap is not None and col_sap < len(row) and pd.notna(row[col_sap]) else ""
                        if sap_val.lower() in ["nan", "none"]:
                            sap_val = ""

                        all_machines.append({
                            "Groupe": group_name,
                            "ID Machine": raw_m,
                            "Nom Machine": machine_name,
                            "SAP": sap_val
                        })
                except Exception:
                    continue

        if not all_machines:
            self.machines_df = pd.DataFrame(columns=["Groupe", "ID Machine"])
            return self.machines_df

        raw_df = pd.DataFrame(all_machines)

        # Deduplicate
        self.machines_df = (
            raw_df.drop_duplicates(subset=["Groupe", "ID Machine"])
            .sort_values(["Groupe", "ID Machine"])
            .reset_index(drop=True)
        )
        self.source_path = file_path
        return self.machines_df

    @staticmethod
    def _norm_hdr(val) -> str:
        """Uppercase accent-stripped header string for reliable column matching."""
        txt = unicodedata.normalize("NFKD", str(val or ""))
        txt = "".join(ch for ch in txt if not unicodedata.combining(ch))
        return " ".join(txt.upper().strip().split())

    def read_sap_data(self, file_path: str, require_explicit_header: bool = False) -> list[dict]:
        """
        Reads SAP equipment numbers (prioritizing 'SAP TN30' over 'SAP TN10' or generic 'SAP'),
        references ('référance', 'Référence'), designations/names ('Désignation', 'Name'),
        and optional associated machine IDs from an Excel file.
        Handles missing/empty values, ignores unrelated stock tabs (like Article/Qty Min),
        and deduplicates cleanly across sheets.
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Fichier introuvable : {file_path}")

        all_codes = []
        seen_idx = {}
        source_name = os.path.basename(file_path)
        sap_sheet_skip = {
            "SOMMAIRE", "HELP", "LEGENDE", "SIGNATURES", "SIGNATURE",
            "USER", "USERS", "ACCOUNT", "LOGIN", "PARAM", "CONFIG", "BACKUP", "TEMPLATE"
        }
        empty_tokens = {
            "", "nan", "none", "null", "total", "somme", "n/a", "na",
            "n/d", "nd", "-", "—", "--", "vide", "empty", "aucun", "neant", "néant"
        }

        try:
            with pd.ExcelFile(file_path) as xl:
                parsed_sheets = []
                any_explicit_sheet = False

                for sheet_name in xl.sheet_names:
                    s_up = self._norm_hdr(sheet_name)
                    if any(b in s_up for b in sap_sheet_skip):
                        continue
                    df = pd.read_excel(xl, sheet_name=sheet_name, header=None, dtype=str)
                    if df.empty:
                        continue

                    code_col = None
                    ref_col = None
                    desc_col = None
                    mach_col = None
                    header_row_idx = -1

                    # Scan first 60 rows for SAP TN30 / Reference / Designation headers
                    for i in range(min(60, len(df))):
                        row_vals = [self._norm_hdr(x) for x in df.iloc[i]]
                        has_sap_hdr = any(
                            k in v for v in row_vals
                            for k in ("SAP TN30", "SAP_TN30", "SAP TN 30", "SAP TN", "SAP NUMBER", "N° SAP", "NO SAP", "CODE SAP", "ID SAP", "CODE ASP", "CODE_ASP", "CODE_SAP", "SAP")
                        )
                        has_code_hdr = any("CODE" in v for v in row_vals)
                        has_desc_hdr = any(
                            k in v for v in row_vals
                            for k in ("DESIGNATION", "DESIG", "NAME", "NOM", "DESCRIPTION", "LIBELL", "EQUIP", "MATERIEL")
                        )
                        has_ref_hdr = any(
                            k in v for v in row_vals
                            for k in ("REFERANCE", "REFERENCE", "REF")
                        )

                        if (has_sap_hdr and (not require_explicit_header or has_desc_hdr or has_ref_hdr or any("MACHINE" in v or "EQUIP" in v or "SAP" in v for v in row_vals))) or (
                            not require_explicit_header and (has_code_hdr or has_ref_hdr) and has_desc_hdr
                        ):
                            # Two-pass priority for SAP Number column so SAP TN30 ALWAYS beats SAP TN10 / generic SAP
                            p1_col = p2_col = p3_col = p4_col = None
                            for j, val in enumerate(row_vals):
                                if not val or val in ("NAN", "NONE", "NULL"):
                                    continue
                                if "MACHINE" not in val and "REF" not in val:
                                    if any(k in val for k in ("SAP TN30", "SAP_TN30", "SAP TN 30")) or val == "TN30" or any(k in val for k in ("SAP NUMBER", "N° SAP", "NO SAP")):
                                        if p1_col is None:
                                            p1_col = j
                                    elif any(k in val for k in ("CODE SAP", "SAP CODE", "CODE_SAP", "ID SAP", "CODE ASP", "CODE_ASP")):
                                        if p2_col is None:
                                            p2_col = j
                                    elif "SAP" in val and "SAP TN10" not in val and "SAP_TN10" not in val:
                                        if p3_col is None:
                                            p3_col = j
                                    elif not has_sap_hdr and "CODE" in val:
                                        if p4_col is None:
                                            p4_col = j

                                if ref_col is None and any(k in val for k in ("REFERANCE", "REFERENCE", "N° REF", "REF SAP")):
                                    ref_col = j
                                elif ref_col is None and (val == "REF" or val.startswith("REF ")):
                                    ref_col = j

                                if desc_col is None and any(k in val for k in ("DESIGNATION", "DESIG", "NAME", "NOM", "DESCRIPTION", "LIBELL", "MATERIEL")):
                                    desc_col = j

                                if mach_col is None and any(k in val for k in ("ID MACHINE", "CODE MACHINE", "MACHINE", "EQUIPEMENT", "EQUIPMENT", "N° CARTE")):
                                    if "SAP" not in val:
                                        mach_col = j

                            # If SAP TN10 was the ONLY SAP column in the entire sheet, accept it last
                            if p1_col is None and p2_col is None and p3_col is None and p4_col is None:
                                for j, val in enumerate(row_vals):
                                    if val and "SAP" in val and "MACHINE" not in val:
                                        p3_col = j
                                        break

                            code_col = p1_col if p1_col is not None else (p2_col if p2_col is not None else (p3_col if p3_col is not None else p4_col))
                            if desc_col is None and mach_col is not None:
                                desc_col = mach_col

                            if code_col is not None:
                                header_row_idx = i
                                any_explicit_sheet = True
                                break

                    parsed_sheets.append((sheet_name, df, header_row_idx, code_col, ref_col, desc_col, mach_col))

                for sheet_name, df, header_row_idx, code_col, ref_col, desc_col, mach_col in parsed_sheets:
                    if header_row_idx == -1:
                        # If explicit headers exist on another sheet (e.g. Feuil1 has SAP TN30), skip unrelated sheets (e.g. Feuil2 Article/Qty)
                        if require_explicit_header or any_explicit_sheet:
                            continue
                        if df.shape[1] >= 8 and df.iloc[:, 5].notna().sum() > 0 and df.iloc[:, 7].notna().sum() > 0:
                            code_col, ref_col, desc_col, start_idx = 5, 6, 7, 1
                        elif df.shape[1] >= 3:
                            code_col, desc_col, start_idx = 0, 2, 1
                        else:
                            continue
                    else:
                        start_idx = header_row_idx + 1
                        if desc_col is None:
                            desc_col = mach_col if mach_col is not None else (code_col + 1 if code_col + 1 < df.shape[1] else code_col)

                    for i in range(start_idx, len(df)):
                        row = df.iloc[i]
                        if len(row) <= code_col:
                            continue

                        code = str(row[code_col]).strip()
                        if code.lower() in empty_tokens or self._norm_hdr(code).lower() in empty_tokens:
                            continue

                        code_norm = self._norm_hdr(code)
                        if any(hdr_kw in code_norm for hdr_kw in ("SAP TN30", "SAP TN10", "SAP TN", "SAP NUMBER", "CODE SAP", "N° SAP", "CODE ASP")) and len(code) < 25:
                            continue

                        desc = str(row[desc_col]).strip() if desc_col is not None and desc_col < len(row) else ""
                        if desc.lower() in ("nan", "none", "null"):
                            desc = ""
                        if self._norm_hdr(desc) in ("DESIGNATION", "NAME", "NOM", "DESCRIPTION"):
                            continue

                        ref_val = str(row[ref_col]).strip() if ref_col is not None and ref_col < len(row) else ""
                        if ref_val.lower() in empty_tokens:
                            ref_val = ""
                        if self._norm_hdr(ref_val) in ("REFERANCE", "REFERENCE", "REF"):
                            ref_val = ""

                        mach_id = str(row[mach_col]).strip() if mach_col is not None and mach_col < len(row) else ""
                        if mach_id.lower() in ("nan", "none", "null"):
                            mach_id = ""

                        # Clean Excel numeric formatting if float-like '.0' crept in
                        if re.match(r"^\d+\.0$", code):
                            code = code[:-2]
                        if re.match(r"^\d+\.0$", ref_val):
                            ref_val = ref_val[:-2]

                        dedup_key = code.upper()
                        final_desc = desc or mach_id or ref_val
                        if dedup_key not in seen_idx:
                            seen_idx[dedup_key] = len(all_codes)
                            all_codes.append({
                                "code": code,
                                "sap_number": code,
                                "reference": ref_val,
                                "description": final_desc,
                                "name": final_desc,
                                "machine_id": mach_id,
                                "source_file": source_name,
                            })
                        else:
                            existing = all_codes[seen_idx[dedup_key]]
                            if final_desc and not existing.get("description"):
                                existing["description"] = final_desc
                                existing["name"] = final_desc
                            if ref_val and not existing.get("reference"):
                                existing["reference"] = ref_val
                            if mach_id and not existing.get("machine_id"):
                                existing["machine_id"] = mach_id
        except Exception as e:
            print(f"[CalendrierReader] read_sap_data warning on {file_path}: {e}")

        return all_codes

    def read_sap_codes(self, file_path: str) -> list[dict]:
        """Reads SAP codes and designations/machine links from an Excel file."""
        return self.read_sap_data(file_path, require_explicit_header=False)

    def read_asp_codes(self, file_path: str) -> list[dict]:
        """Backward-compatible alias for read_sap_codes."""
        return self.read_sap_codes(file_path)

    # ──────────────────────────────────────────────────────────────────
    #  PRIVATE: Machine-ID Detection Heuristic
    # ──────────────────────────────────────────────────────────────────
    def _identify_machine(self, row, week_start_col: int, sheet_name: str) -> dict | None:
        """Find machine ID and name in the columns before week columns."""
        # SCAN RIGHT TO LEFT: Pick the most specific name closest to the markers
        search_range = list(reversed(range(0, week_start_col)))
        
        found_id = None
        found_name = None

        for col_idx in search_range:
            val = str(row[col_idx]).strip()
            # Skip empty or group-title matches
            if not val or val.lower() == "nan" or val.upper() == sheet_name.upper():
                continue

            # Len >= 1 to capture everything including short numeric IDs
            if len(val) >= 1 and val.count(" ") <= 4:
                blacklist = [
                    "ZONE", "ANNÉE", "CARTE", "RESP", "REV", "TYPE", "MODÈLE", 
                    "DATE", "SÉRIE", "PLAN", "RÉGION", "SECTEUR", "TOTAL", 
                    "NB", "MOIS", "HEURE", "CUMUL", "SEMAINE", "JOUR",
                    "DOMAINE", "SECTION", "SOMAIN"
                ]
                if not any(b in val.upper() for b in blacklist):
                    if not found_id:
                        found_id = val
                    elif not found_name:
                        found_name = val
                    else:
                        break

        if found_id:
            return {"id": found_id, "name": found_name or found_id}
        return None

    # ──────────────────────────────────────────────────────────────────
    #  EXPORT: Save Machine Catalogue to Excel
    # ──────────────────────────────────────────────────────────────────
    def export_catalogue(self, output_path: str,
                         machines_df: pd.DataFrame = None) -> str:
        """
        Export the machine catalogue as a professional Excel file.
        Creates: SOMMAIRE + one sheet per group.
        Returns the output path.
        """
        df = machines_df if machines_df is not None else self.machines_df
        if df is None or df.empty:
            raise ValueError("Aucune donnée machine à exporter")

        wb = openpyxl.Workbook()
        wb.remove(wb.active)

        # Style constants
        HDR_FILL  = PatternFill("solid", fgColor="0D6EFD")
        ALT_FILL  = PatternFill("solid", fgColor="EBF3FF")
        WHT_FILL  = PatternFill("solid", fgColor="FFFFFF")
        HDR_FONT  = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
        DATA_FONT = Font(name="Calibri", size=11)
        CENTER    = Alignment(horizontal="center", vertical="center")
        LEFT      = Alignment(horizontal="left", vertical="center")
        thin      = Side(style="thin", color="CCCCCC")
        BORDER    = Border(bottom=thin)

        def write_sheet(ws, grp_df, title):
            ws.title = title[:31]
            ws.sheet_view.showGridLines = False
            ws.row_dimensions[1].height = 30

            headers = ["GROUPE", "ID MACHINE"]
            widths  = [25, 30]

            for ci, (h, w) in enumerate(zip(headers, widths), 1):
                cell = ws.cell(row=1, column=ci, value=h)
                cell.fill = HDR_FILL
                cell.font = HDR_FONT
                cell.alignment = CENTER
                ws.column_dimensions[get_column_letter(ci)].width = w

            for ri, (_, row) in enumerate(grp_df.iterrows(), 2):
                ws.row_dimensions[ri].height = 22
                fill = ALT_FILL if ri % 2 == 0 else WHT_FILL
                vals = [
                    row.get("Groupe", ""),
                    row.get("ID Machine", ""),
                ]
                for ci, val in enumerate(vals, 1):
                    cell = ws.cell(row=ri, column=ci, value=str(val) if val else "")
                    cell.fill = fill
                    cell.font = DATA_FONT
                    cell.border = BORDER
                    cell.alignment = CENTER

        # SOMMAIRE
        ws_sum = wb.create_sheet("SOMMAIRE")
        write_sheet(ws_sum, df, "SOMMAIRE")

        # One sheet per group
        for grp in sorted(df["Groupe"].unique()):
            grp_df = df[df["Groupe"] == grp]
            ws_grp = wb.create_sheet()
            write_sheet(ws_grp, grp_df, str(grp))

        wb.save(output_path)
        return output_path
