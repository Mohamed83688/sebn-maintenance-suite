import os
import sqlite3
import datetime
import re
import json
import uuid
import logging
import calendar
from typing import Optional
try:
    from docx import Document
except ImportError:
    Document = None

logger = logging.getLogger('sebn-maintenance')


def pct_to_note20(pct) -> float:
    """Convert a 0-100 percentage score to a 0-20 grade."""
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return 0.0
    val = max(0.0, min(100.0, val))
    return round((val / 100.0) * 20.0, 2)


def format_note20(pct, with_suffix: bool = False) -> str:
    """Format a 0-100 percentage as a clean /20 score (e.g. '16' or '15.5', or '16/20')."""
    n = pct_to_note20(pct)
    s = f"{int(round(n))}" if abs(n - round(n)) < 1e-6 else f"{n:.2f}".rstrip("0").rstrip(".")
    return f"{s}/20" if with_suffix else s


def note20_to_pct(note20) -> float:
    """Convert a 0-20 grade to a 0-100 percentage."""
    try:
        val = float(note20)
    except (TypeError, ValueError):
        return 80.0
    val = max(0.0, min(20.0, val))
    return round((val / 20.0) * 100.0, 1)

DEFAULT_CSWIN_Q6_BOXES = [
    {"id": 1, "num": 1, "target": "Start Test Mode", "left": 5.13, "top": 19.33, "width": 14.45, "height": 10.81, "hint": "Test Mode (▶)"},
    {"id": 2, "num": 2, "target": "Log Off registered User", "left": 23.38, "top": 1.66, "width": 20.44, "height": 12.06, "hint": "Log Off (🔓)"},
    {"id": 3, "num": 3, "target": "Open Setup CS WIN nx", "left": 47.24, "top": 0.21, "width": 17.68, "height": 13.72, "hint": "Setup (🔧)"},
    {"id": 4, "num": 4, "target": "Open Expert Mode", "left": 68.44, "top": 0.42, "width": 19.39, "height": 13.51, "hint": "Expert Mode (👥)"},
    {"id": 5, "num": 5, "target": "Start CS WIN nx Helpsheet", "left": 81.75, "top": 17.88, "width": 16.35, "height": 11.43, "hint": "Helpsheet (?)"},
    {"id": 6, "num": 6, "target": "Edit / Create TesterConfiguration", "left": 1.90, "top": 53.85, "width": 17.40, "height": 12.06, "hint": "Configure Test Environment"},
    {"id": 7, "num": 7, "target": "Edit / Create Programs", "left": 13.02, "top": 88.98, "width": 19.87, "height": 8.32, "hint": "Edit My Programs"},
    {"id": 8, "num": 8, "target": "Edit / Create Connector Library", "left": 34.98, "top": 88.36, "width": 19.30, "height": 10.81, "hint": "Edit My Components"},
    {"id": 9, "num": 9, "target": "Edit / Create Labels", "left": 58.17, "top": 89.19, "width": 16.63, "height": 10.60, "hint": "Edit My Labels"},
    {"id": 10, "num": 10, "target": "Edit / Create Projects", "left": 81.75, "top": 57.80, "width": 16.54, "height": 11.23, "hint": "Edit My Projects"},
    {"id": 11, "num": 11, "target": "Close CS WIN nx", "left": 81.37, "top": 77.96, "width": 17.21, "height": 9.36, "hint": "Quitter (✖)"}
]

DEFAULT_CSWIN_Q6_LABELS = [
    "Start Test Mode",
    "Log Off registered User",
    "Open Setup CS WIN nx",
    "Open Expert Mode",
    "Start CS WIN nx Helpsheet",
    "Edit / Create TesterConfiguration",
    "Edit / Create Programs",
    "Edit / Create Connector Library",
    "Edit / Create Labels",
    "Edit / Create Projects",
    "Close CS WIN nx"
]


class ExamManager:
    """
    Manages Exams, QCM Questions, Options, Attempts, and Scoring for SEBN-TN.
    Integrates directly with the centralized SQLite database (IMA.db).
    """
    def __init__(self, db_path: str, data_dir: str):
        self.db_path = db_path
        self.data_dir = data_dir
        self._init_db()
        self.auto_import_all_docx()

    def _get_conn(self):
        try:
            from core.db_mysql import get_db_connection
            return get_db_connection(sqlite_fallback_path=self.db_path)
        except Exception:
            conn = sqlite3.connect(self.db_path, timeout=15)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_db(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with self._get_conn() as conn:
            cur = conn.cursor()
            
            # 1. Exams Table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exams (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    description TEXT,
                    technician_level TEXT NOT NULL,
                    level_percentage INTEGER NOT NULL,
                    source_file TEXT,
                    duration INTEGER NOT NULL DEFAULT 30,
                    number_of_questions INTEGER DEFAULT 0,
                    passing_score INTEGER DEFAULT 75, -- target percentage required to pass
                    status TEXT DEFAULT 'draft',      -- 'draft', 'published', 'archived'
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 2. Questions Table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exam_id INTEGER NOT NULL,
                    question_number INTEGER NOT NULL,
                    question_text TEXT NOT NULL,
                    question_type TEXT DEFAULT 'multiple_choice',
                    image TEXT,
                    available_labels TEXT,  -- JSON array for image_labeling type
                    FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE CASCADE
                )
            """)

            # 3. Answers Table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_answers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_id INTEGER NOT NULL,
                    answer_text TEXT NOT NULL,
                    is_correct INTEGER DEFAULT 0, -- 0 or 1
                    FOREIGN KEY(question_id) REFERENCES exam_questions(id) ON DELETE CASCADE
                )
            """)

            # 4. Attempts Table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exam_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    submitted_at DATETIME,
                    score INTEGER,
                    percentage REAL,
                    correct_answers INTEGER,
                    incorrect_answers INTEGER,
                    unanswered INTEGER,
                    status TEXT DEFAULT 'running', -- 'running', 'passed', 'failed'
                    FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE CASCADE,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            """)

            # 5. Attempt Answers Table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_attempt_answers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    attempt_id INTEGER NOT NULL,
                    question_id INTEGER NOT NULL,
                    selected_answer_id INTEGER,
                    FOREIGN KEY(attempt_id) REFERENCES exam_attempts(id) ON DELETE CASCADE,
                    FOREIGN KEY(question_id) REFERENCES exam_questions(id) ON DELETE CASCADE
                )
            """)

            # 6. Level Change Audit Log
            cur.execute("""
                CREATE TABLE IF NOT EXISTS level_change_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    previous_level TEXT,
                    new_level TEXT NOT NULL,
                    changed_by TEXT NOT NULL,
                    change_type TEXT DEFAULT 'EXAM',
                    reason TEXT,
                    exam_attempt_id INTEGER,
                    changed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            """)

            # 7. Extra question images (supports multiple images per question)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_question_images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    sort_order INTEGER DEFAULT 0,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(question_id) REFERENCES exam_questions(id) ON DELETE CASCADE
                )
            """)

            # 8. Exam Policy Settings (thresholds & level delays in months)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_policy_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 9. Exam Followups (retake scheduling & required training)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exam_followups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    attempt_id INTEGER NOT NULL UNIQUE,
                    exam_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    percentage REAL NOT NULL DEFAULT 0,
                    rate_outcome TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    retake_date TEXT DEFAULT '',
                    training_title TEXT DEFAULT '',
                    training_date TEXT DEFAULT '',
                    admin_notes TEXT DEFAULT '',
                    decided_by TEXT DEFAULT '',
                    decided_at DATETIME,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(attempt_id) REFERENCES exam_attempts(id) ON DELETE CASCADE,
                    FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE CASCADE,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            """)

            conn.commit()
            self._migrate_db(conn)
            self._ensure_default_policy(conn)

    def _migrate_db(self, conn):
        """Applies incremental schema migrations for existing databases."""
        cur = conn.cursor()

        # Migration 1: exam_question_images table
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='exam_question_images'")
        if not cur.fetchone():
            cur.execute("""
                CREATE TABLE exam_question_images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    sort_order INTEGER DEFAULT 0,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(question_id) REFERENCES exam_questions(id) ON DELETE CASCADE
                )
            """)
            conn.commit()
            logger.info("[DB] Migration: created exam_question_images table.")

        # Migration 2: question_type column (rename legacy 'qcm' → 'multiple_choice')
        cur.execute("PRAGMA table_info(exam_questions)")
        cols = {r['name'] for r in cur.fetchall()}
        if 'question_type' not in cols:
            cur.execute("ALTER TABLE exam_questions ADD COLUMN question_type TEXT DEFAULT 'multiple_choice'")
            conn.commit()
            logger.info("[DB] Migration: added question_type column.")
        else:
            # Normalise legacy 'qcm' value
            cur.execute("UPDATE exam_questions SET question_type='multiple_choice' WHERE question_type='qcm' OR question_type IS NULL")
            conn.commit()

        # Migration 3: available_labels column
        cur.execute("PRAGMA table_info(exam_questions)")
        cols = {r['name'] for r in cur.fetchall()}
        if 'available_labels' not in cols:
            cur.execute("ALTER TABLE exam_questions ADD COLUMN available_labels TEXT")
            conn.commit()
            logger.info("[DB] Migration: added available_labels column.")

        # Migration 4: boxes_json column on exam_questions
        cur.execute("PRAGMA table_info(exam_questions)")
        cols = {r['name'] for r in cur.fetchall()}
        if 'boxes_json' not in cols:
            cur.execute("ALTER TABLE exam_questions ADD COLUMN boxes_json TEXT")
            conn.commit()
            logger.info("[DB] Migration: added boxes_json column.")

        # Migration 5: answer_text column on exam_attempt_answers
        cur.execute("PRAGMA table_info(exam_attempt_answers)")
        cols_ans = {r['name'] for r in cur.fetchall()}
        if 'answer_text' not in cols_ans:
            cur.execute("ALTER TABLE exam_attempt_answers ADD COLUMN answer_text TEXT")
            conn.commit()
            logger.info("[DB] Migration: added answer_text column.")

        # Migration 5b: rate_outcome column on exam_attempts
        cur.execute("PRAGMA table_info(exam_attempts)")
        cols_att = {r['name'] for r in cur.fetchall()}
        if 'rate_outcome' not in cols_att:
            try:
                cur.execute("ALTER TABLE exam_attempts ADD COLUMN rate_outcome TEXT DEFAULT 'PASSED'")
                conn.commit()
            except Exception:
                pass

        # Migration 6: Repair and ensure all image_labeling / CS WIN Q6 questions have boxes_json and available_labels set
        try:
            cur.execute("""
                SELECT id, question_number, question_text, question_type, available_labels, boxes_json 
                FROM exam_questions 
                WHERE question_type = 'image_labeling' 
                   OR question_text LIKE '%cadre vide%' 
                   OR question_text LIKE '%remplissez le cadre%'
            """)
            q_rows = cur.fetchall()
            for qr in q_rows:
                qid = qr['id']
                raw_b = qr['boxes_json']
                raw_l = qr['available_labels']
                q_text = (qr['question_text'] or '').lower()
                
                if 'cadre' in q_text:
                    needs_update = False
                    new_b = raw_b
                    new_l = raw_l
                    if not raw_b or len(str(raw_b)) < 20:
                        new_b = json.dumps(DEFAULT_CSWIN_Q6_BOXES, ensure_ascii=False)
                        needs_update = True
                    has_merged = any(k in str(raw_l) for k in ['Log Off registered User/Start', 'Create Projects/Close', 'TesterConfiguration/Open', 'Libary/Edit', 'Labels/Edit'])
                    if not raw_l or len(str(raw_l)) < 20 or has_merged or '/' in str(raw_l):
                        new_l = json.dumps(DEFAULT_CSWIN_Q6_LABELS, ensure_ascii=False)
                        needs_update = True
                    if needs_update or qr['question_type'] != 'image_labeling':
                        cur.execute("""
                            UPDATE exam_questions 
                            SET question_type = 'image_labeling', available_labels = ?, boxes_json = ? 
                            WHERE id = ?
                        """, (new_l, new_b, qid))

            # Ensure correct answers are set for CS WIN QCM questions if none are marked
            correct_keywords = {
                1: 'log off',
                2: 'tsk',
                3: 'porta',
                4: 'db manager',
                5: 'user manager',
                7: 'network range',
                8: 'test point cards',
                9: 'pin definitions',
                10: 'ok or not ok',
                11: 'closed for ok',
                12: 'current status of the switches',
                13: 'enter a new name',
                14: 'sks',
                15: '24v',
                16: 'force de ressort',
                17: 'seiri'
            }
            cur.execute("""
                SELECT DISTINCT exam_id FROM exam_questions WHERE question_number = 6 AND (question_type = 'image_labeling' OR question_text LIKE '%cadre%')
            """)
            cswin_exam_ids = [r['exam_id'] for r in cur.fetchall()]
            for eid in cswin_exam_ids:
                cur.execute("""
                    SELECT SUM(a.is_correct) FROM exam_questions q 
                    JOIN exam_answers a ON a.question_id = q.id 
                    WHERE q.exam_id = ?
                """, (eid,))
                sum_row = cur.fetchone()
                if not sum_row or not sum_row[0] or sum_row[0] == 0:
                    for qnum, kw in correct_keywords.items():
                        cur.execute("""
                            SELECT a.id, a.answer_text FROM exam_questions q 
                            JOIN exam_answers a ON a.question_id = q.id 
                            WHERE q.exam_id = ? AND q.question_number = ?
                        """, (eid, qnum))
                        ans_list = cur.fetchall()
                        for aid, atxt in ans_list:
                            if kw in (atxt or '').lower():
                                cur.execute("UPDATE exam_answers SET is_correct = 1 WHERE id = ?", (aid,))
                                break
            conn.commit()
            logger.info("[DB] Migration 6: checked and repaired image_labeling questions and answers.")
        except Exception as e:
            logger.warning(f"[DB] Migration 6 warning: {e}")


    # ── Parsing & Auto-import Logic ──────────────────────────────────────────

    # ── Keywords that signal image-labeling (not QCM) ──────────────────────
    _LABELING_KEYWORDS = [
        'éléments disponibles', 'elements disponibles',
        'remplissez le cadre', 'remplissez les cases', 'remplissez les cadres',
        'complétez les cases', 'completez les cases',
        'placez les réponses', 'placez les etiquettes', 'placez les étiquettes',
        'glissez les', 'déposez les', 'deposez les',
        'word bank', 'bank of words', 'answer bank',
        'associez les', 'reliez les',
    ]

    @classmethod
    def _detect_question_type(cls, question_text: str, choices: list, has_image: bool,
                               has_txbx: bool) -> str:
        """
        Automatically determine question type from parser signals.
        Returns: 'multiple_choice' | 'image_labeling' | 'true_false' | 'text_input'
        """
        text_low = question_text.lower()

        # 1. Image labeling: explicit keyword + has an image or textbox labels
        has_labeling_kw = any(kw in text_low for kw in cls._LABELING_KEYWORDS)
        if has_labeling_kw and (has_image or has_txbx):
            return 'image_labeling'

        # 2. True / False: exactly 2 choices that are vrai/faux variants
        if len(choices) == 2:
            texts = {c['answer_text'].strip().lower() for c in choices}
            tf_pairs = [
                {'vrai', 'faux'}, {'true', 'false'},
                {'oui', 'non'}, {'yes', 'no'},
                {'correct', 'incorrect'}, {'juste', 'faux'},
            ]
            if any(texts == pair for pair in tf_pairs):
                return 'true_false'

        # 3. Standard QCM: A/B/C/D choices present
        if choices:
            return 'multiple_choice'

        # 4. Fallback: no choices, no image → treat as observational / text_input
        return 'text_input'

    def parse_docx_exam(self, file_path: str, output_images_dir: str = None):
        """
        Parses questions, multiple choice options, and images from a docx file.
        Document-structure-aware two-pass parser:
          - Pass 1: Extract paragraph data (text, images, textboxes, Q-header detection)
          - Pass 2: Assign images to questions by boundary, classify question types

        Returns a list of question dicts:
          [{
             'question_number': int,
             'question_text': str,
             'question_type': str,             # 'multiple_choice' | 'image_labeling' | ...
             'choices': [{'answer_text': str, 'is_correct': int}],  # QCM / true_false only
             'available_labels': [str],         # image_labeling only
             'image': str or None,
             'extra_images': [str]
          }]
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        if Document is None:
            raise ImportError("Le module python-docx est requis pour analyser les fichiers Word (.docx). Installez-le avec: pip install python-docx")

        doc = Document(file_path)

        def normalize_text(t):
            if not t:
                return ""
            return re.sub(r'[\u2010\u2011\u2012\u2013\u2014\u2212]', '-', t)

        if output_images_dir:
            os.makedirs(output_images_dir, exist_ok=True)

        # ── PASS 1: Collect paragraph data ────────────────────────────────
        para_data = []

        for p_idx, p in enumerate(doc.paragraphs):
            p_text = normalize_text(p.text.strip())

            # Extract textbox paragraphs (answer banks, label lists)
            txbx_paras = p._element.xpath('.//*[local-name()="txbxContent"]//*[local-name()="p"]')
            seen_t = []
            for tp in txbx_paras:
                texts = [t.text for t in tp.xpath('.//*[local-name()="t"]') if t.text]
                full = normalize_text(''.join(texts).strip())
                if full and full not in seen_t:
                    seen_t.append(full)
            txbx_text = '\n'.join(seen_t)

            # Extract blips (images)
            p_images = []
            for c_idx, child in enumerate(p._element):
                blips = child.xpath('.//*[local-name()="blip"]')
                for b in blips:
                    for k, v in b.attrib.items():
                        if 'embed' in k:
                            rel = doc.part.rels.get(v)
                            if rel and hasattr(rel, 'target_part') and rel.target_part:
                                filename = os.path.basename(rel.target_ref)
                                img_bytes = rel.target_part.blob
                                saved_filename = filename
                                if output_images_dir:
                                    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else 'png'
                                    saved_filename = f"q_{uuid.uuid4().hex[:10]}.{ext}"
                                    out_path = os.path.join(output_images_dir, saved_filename)
                                    with open(out_path, 'wb') as img_out:
                                        img_out.write(img_bytes)
                                p_images.append({'c_idx': c_idx, 'filename': saved_filename})

            # Detect question header (Q1, Q2, ... style)
            run_q_match = None
            run_header_idx = -1
            for r_i, child in enumerate(p._element):
                ctext = normalize_text(''.join(child.itertext()).strip())
                rm = re.search(r'(?:^|\b)Q\s*(\d+)', ctext, re.IGNORECASE)
                if rm:
                    run_q_match = rm
                    run_header_idx = r_i
                    break

            q_match = re.search(r'(?:^|\b)Q\s*(\d+)[\.\:\-\s]+(.*)', p_text, re.DOTALL)
            q_num = None
            header_text = ''
            if q_match:
                q_num = int(q_match.group(1))
                header_text = q_match.group(2).strip()
            elif run_q_match:
                q_num = int(run_q_match.group(1))
                header_text = p_text

            para_data.append({
                'idx': p_idx,
                'text': p_text,
                'txbx_text': txbx_text,
                'images': p_images,
                'q_num': q_num,
                'header_text': header_text,
                'run_header_idx': run_header_idx
            })

        # ── PASS 2: Build questions, assign images, collect choices ───────
        questions = []
        current_q = None

        def _add_choice_line(q, line):
            opt_match = re.match(r'^(?:[A-Da-d][\.\)\:\-]|[1-4][\.\)])\s*(.*)', line)
            if opt_match:
                q['choices'].append({'answer_text': opt_match.group(1).strip(), 'is_correct': 0})
                return True
            return False

        q_seq = 0
        for p in para_data:
            # Check for non-exam section boundaries
            p_text_low = p['text'].lower()
            if p_text_low.startswith(('exercice pratique', 'critères d\'évaluation', 'criteres d\'evaluation')):
                current_q = None
                continue

            if p['q_num'] is not None:
                q_seq += 1
                raw_header = p['header_text'] or p['text']
                # If header has embedded newlines with choices (e.g. Q9, Q14-Q16)
                header_lines = [l.strip() for l in raw_header.split('\n') if l.strip()]
                q_text_lines = []
                choices = []

                for hl in header_lines:
                    opt_m = re.match(r'^(?:[A-Da-d][\.\)\:\-]|[1-4][\.\)])\s*(.*)', hl)
                    if opt_m:
                        choices.append({'answer_text': opt_m.group(1).strip(), 'is_correct': 0})
                    elif not choices:
                        q_text_lines.append(hl)
                    else:
                        choices[-1]['answer_text'] += ' ' + hl

                current_q = {
                    'question_number': q_seq,
                    'question_text': '\n'.join(q_text_lines) if q_text_lines else raw_header,
                    'choices': choices,
                    'available_labels': [],
                    'image': None,
                    'extra_images': [],
                    '_all_images': [],
                    '_txbx_lines': list(filter(None, p['txbx_text'].split('\n'))) if p['txbx_text'] else []
                }
                questions.append(current_q)

                # Image-boundary logic: image that appears in the same paragraph
                # as the question header but BEFORE the header run → belongs to prev question
                if p['images']:
                    prev_q = questions[-2] if len(questions) >= 2 else None
                    for img in p['images']:
                        assigned_to_prev = False
                        if img['c_idx'] < p['run_header_idx'] and prev_q and not prev_q['_all_images']:
                            low_prev = prev_q['question_text'].lower()
                            if any(kw in low_prev for kw in [
                                'image ci-dessous', 'image ci dessous', 'figure ci-dessous',
                                'examinez l\'image', 'examinez', 'voir ci-dessous'
                            ]):
                                prev_q['_all_images'].append(img['filename'])
                                assigned_to_prev = True
                        if not assigned_to_prev:
                            current_q['_all_images'].append(img['filename'])
            else:
                if current_q is None:
                    continue

                # Collect images
                for img in p['images']:
                    current_q['_all_images'].append(img['filename'])

                # Collect textbox labels
                if p['txbx_text']:
                    new_lines = [l.strip() for l in p['txbx_text'].split('\n') if l.strip()]
                    current_q['_txbx_lines'].extend(new_lines)

                # Parse lines for choices or body text
                if p['text']:
                    lines = [l.strip() for l in p['text'].split('\n') if l.strip()]
                    for line in lines:
                        added = _add_choice_line(current_q, line)
                        if not added:
                            if not current_q['choices']:
                                # If question ends with ? or :, treat following lines as un-prefixed choices
                                if current_q['question_text'].strip().endswith(('?', ':')):
                                    current_q['choices'].append({'answer_text': line, 'is_correct': 0})
                                else:
                                    current_q['question_text'] += '\n' + line
                            elif len(current_q['choices']) < 5 and current_q['question_text'].strip().endswith(('?', ':')):
                                current_q['choices'].append({'answer_text': line, 'is_correct': 0})
                            else:
                                current_q['choices'][-1]['answer_text'] += ' ' + line


        # ── POST-PROCESSING: types, images, label extraction ──────────────
        for q in questions:
            # Resolve images
            if q['_all_images']:
                q['image'] = q['_all_images'][0]
                q['extra_images'] = q['_all_images'][1:]
            else:
                q['image'] = None
                q['extra_images'] = []
            del q['_all_images']

            has_image = bool(q['image'])
            has_txbx = bool(q['_txbx_lines'])

            # Classify question type
            q['question_type'] = self._detect_question_type(
                q['question_text'], q['choices'], has_image, has_txbx
            )

            # For image_labeling: convert choices → available_labels
            # and pull in any textbox lines as additional labels
            if q['question_type'] == 'image_labeling':
                # For CS WIN Question 6 (or image labeling with cadre vide), use 11 clean labels and predefined box coordinates
                if q.get('question_number') == 6 or 'cadre vide' in q.get('question_text', '').lower():
                    q['available_labels'] = list(DEFAULT_CSWIN_Q6_LABELS)
                    q['boxes_json'] = json.dumps(DEFAULT_CSWIN_Q6_BOXES, ensure_ascii=False)
                else:
                    # Gather label candidates: A/B/C/D lines + textbox lines
                    label_set = []
                    for c in q['choices']:
                        label_set.append(c['answer_text'])
                    for tl in q['_txbx_lines']:
                        # Textbox lines may be slash-separated: split them
                        for part in tl.split(' / '):
                            part = part.strip().rstrip('/')
                            if part and part not in label_set:
                                label_set.append(part)
                    q['available_labels'] = label_set
                q['choices'] = []   # NOT radio choices
            else:
                q['available_labels'] = []
                # Append textbox content to question body for non-labeling types
                txbx_joined = '\n'.join(q['_txbx_lines'])
                if txbx_joined and txbx_joined not in q['question_text']:
                    q['question_text'] += f"\n\n[Éléments disponibles :]\n{txbx_joined}"

            del q['_txbx_lines']

        return questions

    def auto_import_all_docx(self):
        """
        Detects the 4 real test docx files in downloads and auto-imports them to database
        if they are not already imported.
        """
        download_dir = r"C:\Users\hama0\Downloads"
        if not os.path.isdir(download_dir):
            return

        levels_map = {
            "25%": {"title": "CSwin Basic Knowledge", "pct": 25, "level": "Level 1"},
            "50%": {"title": "CSwin Creation Hardware", "pct": 50, "level": "Level 2"},
            "75%": {"title": "CSwin & Brainware & Vacuum", "pct": 75, "level": "Level 3"},
            "100%": {"title": "CSwin & Brainware & Vacuum", "pct": 100, "level": "Level 4"}
        }

        # Resolve output image dir
        img_out = os.path.join(self.data_dir, "exam_images")
        if not os.path.exists(img_out):
            # check project/web_portal/static/exam_images
            alt_img = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web_portal", "static", "exam_images"))
            if os.path.exists(alt_img):
                img_out = alt_img

        try:
            files = os.listdir(download_dir)
        except Exception:
            return

        for f in files:
            if "Test Level" in f and f.endswith(".docx"):
                lvl_key = None
                for key in levels_map:
                    if key in f:
                        lvl_key = key
                        break
                
                if lvl_key:
                    cfg = levels_map[lvl_key]
                    full_path = os.path.join(download_dir, f)
                    
                    # Check if already imported
                    if self.is_exam_imported(f):
                        continue
                        
                    try:
                        logger.info(f"Auto-importing exam {f} for {cfg['level']}")
                        questions = self.parse_docx_exam(full_path, output_images_dir=img_out)
                        self.create_exam_with_questions(
                            title=cfg["title"],
                            description=f"Examen officiel pour le niveau {cfg['level']}",
                            technician_level=cfg["level"],
                            level_percentage=cfg["pct"],
                            source_file=f,
                            duration=30,
                            passing_score=75,
                            status='draft',
                            parsed_questions=questions
                        )
                    except Exception as e:
                        logger.error(f"Error auto-importing exam file {f}: {e}")

    def is_exam_imported(self, source_file: str) -> bool:
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id FROM exams WHERE source_file = ?", (source_file,))
            return cur.fetchone() is not None

    def create_exam_with_questions(self, title, description, technician_level, level_percentage, source_file, duration, passing_score, status, parsed_questions):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO exams (title, description, technician_level, level_percentage, source_file, duration, number_of_questions, passing_score, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (title, description, technician_level, level_percentage, source_file, duration, len(parsed_questions), passing_score, status))
            exam_id = cur.lastrowid

            import json as _json
            for q in parsed_questions:
                q_type = q.get('question_type', 'multiple_choice')
                labels = q.get('available_labels', [])
                if q_type == 'image_labeling' and (not labels or len(labels) < 10):
                    labels = DEFAULT_CSWIN_Q6_LABELS
                labels_json = _json.dumps(labels, ensure_ascii=False) if labels else None

                boxes = q.get('boxes_json')
                if q_type == 'image_labeling' and not boxes:
                    boxes = _json.dumps(DEFAULT_CSWIN_Q6_BOXES, ensure_ascii=False)

                cur.execute("""
                    INSERT INTO exam_questions (exam_id, question_number, question_text, question_type, image, available_labels, boxes_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (exam_id, q['question_number'], q['question_text'], q_type, q.get('image'), labels_json, boxes))
                q_id = cur.lastrowid

                # Persist extra images
                for sort_i, ef in enumerate(q.get('extra_images', [])):
                    cur.execute("""
                        INSERT INTO exam_question_images (question_id, filename, sort_order)
                        VALUES (?, ?, ?)
                    """, (q_id, ef, sort_i + 1))

                # Only insert exam_answers for gradable types
                if q_type in ('multiple_choice', 'true_false', 'qcm'):
                    for choice in q.get('choices', []):
                        cur.execute("""
                            INSERT INTO exam_answers (question_id, answer_text, is_correct)
                            VALUES (?, ?, ?)
                        """, (q_id, choice['answer_text'], choice.get('is_correct', 0)))
            conn.commit()
            return exam_id

    # ── Exam Retrieval and Management ────────────────────────────────────────

    def get_all_exams(self, role=None):
        with self._get_conn() as conn:
            cur = conn.cursor()
            if role in ('OWNER', 'ADMIN', 'admin', 'OWNER'):
                cur.execute("SELECT * FROM exams ORDER BY level_percentage ASC, title ASC")
            else:
                cur.execute("SELECT * FROM exams WHERE status = 'published' ORDER BY level_percentage ASC, title ASC")
            exams = [dict(r) for r in cur.fetchall()]
            # Enrich with correct_count so admin UI can warn when no answers are configured
            for ex in exams:
                cur.execute("""
                    SELECT COUNT(*) as cnt
                    FROM exam_answers ea
                    JOIN exam_questions eq ON eq.id = ea.question_id
                    WHERE eq.exam_id = ? AND ea.is_correct = 1
                """, (ex['id'],))
                row = cur.fetchone()
                ex['correct_count'] = row['cnt'] if row else 0
            return exams

    def get_exam_by_id(self, exam_id: int):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM exams WHERE id = ?", (exam_id,))
            row = cur.fetchone()
            if not row:
                return None
            
            exam = dict(row)
            # Fetch questions
            cur.execute("SELECT * FROM exam_questions WHERE exam_id = ? ORDER BY question_number ASC", (exam_id,))
            qs = [dict(q) for q in cur.fetchall()]
            
            import json as _json
            for q in qs:
                cur.execute("SELECT * FROM exam_answers WHERE question_id = ?", (q['id'],))
                q['answers'] = [dict(a) for a in cur.fetchall()]
                q['correct_count'] = sum(1 for a in q['answers'] if a.get('is_correct') == 1)
                q['is_multi_answer'] = (q['correct_count'] > 1)

                # Decode available_labels JSON
                raw_labels = q.get('available_labels')
                if raw_labels:
                    try:
                        q['available_labels'] = _json.loads(raw_labels)
                    except Exception:
                        q['available_labels'] = []
                else:
                    q['available_labels'] = []

                # Decode boxes_json for image labeling
                raw_boxes = q.get('boxes_json')
                if raw_boxes:
                    try:
                        q['labeling_boxes'] = _json.loads(raw_boxes)
                    except Exception:
                        q['labeling_boxes'] = []
                else:
                    q['labeling_boxes'] = []

                # Normalise legacy question_type
                if not q.get('question_type') or q['question_type'] == 'qcm':
                    q['question_type'] = 'multiple_choice'

                # Only provide default CS WIN boxes if question is image_labeling and has no boxes yet
                if q['question_type'] == 'image_labeling':
                    q_text_low = (q.get('question_text') or '').lower()
                    is_cswin_cadre = ('cadre vide' in q_text_low or 'remplissez le cadre' in q_text_low)
                    if is_cswin_cadre:
                        if not q['labeling_boxes']:
                            q['labeling_boxes'] = list(DEFAULT_CSWIN_Q6_BOXES)
                        has_merged_labels = any('/' in str(lbl) and 'Edit' in str(lbl) for lbl in q['available_labels'])
                        if not q['available_labels'] or len(q['available_labels']) < 10 or has_merged_labels:
                            q['available_labels'] = list(DEFAULT_CSWIN_Q6_LABELS)

                # Build combined images list
                extra = self._get_question_extra_images_cur(cur, q['id'])
                imgs = []
                if q.get('image'):
                    imgs.append(q['image'])
                for ei in extra:
                    if ei['filename'] not in imgs:
                        imgs.append(ei['filename'])
                q['images'] = imgs

            exam['questions'] = qs
            return exam

    def update_exam_details(self, exam_id: int, title: str, description: str, duration: int, passing_score: float, status: str):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE exams 
                SET title = ?, description = ?, duration = ?, passing_score = ?, status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (title, description, duration, float(passing_score), status, exam_id))
            conn.commit()
            return True

    def save_exam_answers_setup(self, exam_id: int, correct_answers_map: dict):
        """
        Updates the correct choices in database based on correct_answers_map.
        Supports single ID (int/str) or multiple IDs (list/tuple/set/comma-separated str) per question_id.
        """
        with self._get_conn() as conn:
            cur = conn.cursor()

            # Fetch all questions for this exam
            cur.execute("SELECT id FROM exam_questions WHERE exam_id = ?", (exam_id,))
            q_ids = [r['id'] for r in cur.fetchall()]

            for q_id in q_ids:
                # Set all answers to incorrect first
                cur.execute("UPDATE exam_answers SET is_correct = 0 WHERE question_id = ?", (q_id,))

                raw_val = correct_answers_map.get(str(q_id))
                if raw_val is None:
                    raw_val = correct_answers_map.get(q_id)
                if raw_val is None:
                    continue

                if isinstance(raw_val, (list, tuple, set)):
                    raw_items = list(raw_val)
                elif isinstance(raw_val, str) and ',' in raw_val:
                    raw_items = [x.strip() for x in raw_val.split(',')]
                else:
                    raw_items = [raw_val]

                valid_ids = []
                for item in raw_items:
                    try:
                        if item is not None and str(item).strip() != '':
                            valid_ids.append(int(item))
                    except (TypeError, ValueError):
                        pass

                for ans_id in set(valid_ids):
                    cur.execute(
                        "UPDATE exam_answers SET is_correct = 1 WHERE question_id = ? AND id = ?",
                        (q_id, ans_id),
                    )

            conn.commit()
            return True

    def delete_exam(self, exam_id: int):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
            conn.commit()
            return True

    # ── Exam Attempts & Taking Logic ─────────────────────────────────────────

    def start_exam_attempt(self, exam_id: int, user_id: int):
        """
        Starts an attempt. If an active attempt exists, returns it (to persist timer on reload).
        """
        with self._get_conn() as conn:
            cur = conn.cursor()
            
            # Check for existing running attempt
            cur.execute("""
                SELECT * FROM exam_attempts 
                WHERE exam_id = ? AND user_id = ? AND status = 'running'
            """, (exam_id, user_id))
            existing = cur.fetchone()
            if existing:
                return dict(existing)
            
            # Start a new one
            cur.execute("""
                INSERT INTO exam_attempts (exam_id, user_id, started_at, status)
                VALUES (?, ?, datetime('now', 'localtime'), 'running')
            """, (exam_id, user_id))
            conn.commit()
            
            cur.execute("SELECT * FROM exam_attempts WHERE id = ?", (cur.lastrowid,))
            return dict(cur.fetchone())

    def get_active_attempt(self, attempt_id: int):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM exam_attempts WHERE id = ?", (attempt_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def get_remaining_seconds(self, attempt_id: int, duration_minutes: int) -> int:
        attempt = self.get_active_attempt(attempt_id)
        if not attempt or attempt['status'] != 'running':
            return 0
            
        started_str = attempt['started_at']
        # Started date is saved in sqlite format YYYY-MM-DD HH:MM:SS
        try:
            started_dt = datetime.datetime.strptime(started_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            started_dt = datetime.datetime.now()
            
        elapsed = (datetime.datetime.now() - started_dt).total_seconds()
        total_allowed = duration_minutes * 60
        rem = int(total_allowed - elapsed)
        return max(0, rem)

    @staticmethod
    def _parse_selected_answer_ids(selected_answer_id=None, answer_text=None) -> list:
        """Resolve a list of selected answer IDs from either JSON answer_text or scalar selected_answer_id."""
        if answer_text is not None:
            raw = str(answer_text).strip()
            if raw.startswith("[") and raw.endswith("]"):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        return sorted({int(x) for x in parsed if str(x).strip()})
                except Exception:
                    pass
        if selected_answer_id is not None and str(selected_answer_id).strip() != "":
            try:
                return [int(selected_answer_id)]
            except (TypeError, ValueError):
                pass
        return []

    def save_attempt_answer(self, attempt_id: int, question_id: int, selected_answer_id: int = None, answer_text: str = None, selected_answer_ids: list = None):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT id FROM exam_attempt_answers 
                WHERE attempt_id = ? AND question_id = ?
            """, (attempt_id, question_id))
            existing = cur.fetchone()

            if selected_answer_ids is not None:
                norm_ids = []
                for x in selected_answer_ids:
                    try:
                        if x is not None and str(x).strip() != "":
                            norm_ids.append(int(x))
                    except (TypeError, ValueError):
                        pass
                norm_ids = sorted(set(norm_ids))
                first_id = norm_ids[0] if norm_ids else None
                ids_json = json.dumps(norm_ids)
                if existing:
                    cur.execute("""
                        UPDATE exam_attempt_answers
                        SET selected_answer_id = ?, answer_text = ?
                        WHERE attempt_id = ? AND question_id = ?
                    """, (first_id, ids_json, attempt_id, question_id))
                else:
                    cur.execute("""
                        INSERT INTO exam_attempt_answers (attempt_id, question_id, selected_answer_id, answer_text)
                        VALUES (?, ?, ?, ?)
                    """, (attempt_id, question_id, first_id, ids_json))
            elif existing:
                if selected_answer_id is not None:
                    ids_json = json.dumps([int(selected_answer_id)])
                    cur.execute("""
                        UPDATE exam_attempt_answers
                        SET selected_answer_id = ?, answer_text = ?
                        WHERE attempt_id = ? AND question_id = ?
                    """, (int(selected_answer_id), ids_json, attempt_id, question_id))
                else:
                    cur.execute("""
                        UPDATE exam_attempt_answers 
                        SET selected_answer_id = coalesce(?, selected_answer_id),
                            answer_text = coalesce(?, answer_text)
                        WHERE attempt_id = ? AND question_id = ?
                    """, (selected_answer_id, answer_text, attempt_id, question_id))
            else:
                stored_text = answer_text
                if selected_answer_id is not None and stored_text is None:
                    stored_text = json.dumps([int(selected_answer_id)])
                cur.execute("""
                    INSERT INTO exam_attempt_answers (attempt_id, question_id, selected_answer_id, answer_text)
                    VALUES (?, ?, ?, ?)
                """, (attempt_id, question_id, selected_answer_id, stored_text))
            conn.commit()

    def get_saved_answers_for_attempt(self, attempt_id: int) -> dict:
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT question_id, selected_answer_id FROM exam_attempt_answers WHERE attempt_id = ?", (attempt_id,))
            return {r['question_id']: r['selected_answer_id'] for r in cur.fetchall()}

    def get_saved_answer_ids_map(self, attempt_id: int) -> dict:
        """Returns {question_id: [selected_answer_id, ...]} supporting both single and 1+ answer QCMs."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(exam_attempt_answers)")
            cols = {r['name'] for r in cur.fetchall()}
            if 'answer_text' in cols:
                cur.execute("SELECT question_id, selected_answer_id, answer_text FROM exam_attempt_answers WHERE attempt_id = ?", (attempt_id,))
                return {
                    r['question_id']: self._parse_selected_answer_ids(r['selected_answer_id'], r['answer_text'])
                    for r in cur.fetchall()
                }
            cur.execute("SELECT question_id, selected_answer_id FROM exam_attempt_answers WHERE attempt_id = ?", (attempt_id,))
            return {
                r['question_id']: self._parse_selected_answer_ids(r['selected_answer_id'], None)
                for r in cur.fetchall()
            }

    def get_saved_text_answers_for_attempt(self, attempt_id: int) -> dict:
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(exam_attempt_answers)")
            cols = {r['name'] for r in cur.fetchall()}
            if 'answer_text' not in cols:
                return {}
            cur.execute("SELECT question_id, answer_text FROM exam_attempt_answers WHERE attempt_id = ? AND answer_text IS NOT NULL", (attempt_id,))
            return {r['question_id']: r['answer_text'] for r in cur.fetchall()}

    def _ensure_default_policy(self, conn):
        """Seeds default exam scoring intervals & level-delay rules if absent."""
        cur = conn.cursor()
        for k, v in self.DEFAULT_EXAM_POLICY.items():
            cur.execute(
                """
                INSERT INTO exam_policy_settings (setting_key, setting_value)
                VALUES (?, ?)
                ON CONFLICT(setting_key) DO NOTHING
                """,
                (k, str(v)),
            )
        conn.commit()

    DEFAULT_EXAM_POLICY = {
        "pass_threshold_pct": 80,
        "retake_min_pct": 70,
        "delay_0_to_1_months": 6,
        "delay_1_to_2_months": 6,
        "delay_2_to_3_months": 6,
        "delay_3_to_4_months": 12,
        "delay_4_to_5_months": 24,
    }

    def _read_policy_from_cur(self, cur) -> dict:
        policy = dict(self.DEFAULT_EXAM_POLICY)
        try:
            cur.execute("SELECT setting_key, setting_value FROM exam_policy_settings")
            for r in cur.fetchall():
                k = r["setting_key"]
                if k in policy:
                    try:
                        val = float(r["setting_value"])
                        policy[k] = int(round(val)) if abs(val - round(val)) < 1e-6 else round(val, 1)
                    except Exception:
                        pass
        except Exception:
            pass
        return policy

    def get_exam_policy(self) -> dict:
        with self._get_conn() as conn:
            return self._read_policy_from_cur(conn.cursor())

    def save_exam_policy(self, updates: dict, sync_exams_passing_score: bool = True) -> tuple:
        """
        Saves configurable score thresholds and level-transition delays (months).
        Validates 0 <= retake_min_pct <= pass_threshold_pct <= 100 and delays >= 0.
        """
        current = self.get_exam_policy()
        cleaned = dict(current)
        for k in self.DEFAULT_EXAM_POLICY:
            if k in updates and updates[k] not in (None, ""):
                try:
                    val = float(updates[k])
                    if k in ("pass_threshold_pct", "retake_min_pct"):
                        cleaned[k] = int(round(val)) if abs(val - round(val)) < 1e-6 else round(val, 1)
                    else:
                        cleaned[k] = int(val)
                except Exception:
                    return False, f"Valeur numérique invalide pour '{k}'."

        if not (0 <= cleaned["retake_min_pct"] <= cleaned["pass_threshold_pct"] <= 100):
            return False, (
                "Les pourcentages doivent respecter : "
                "0 <= Seuil Formation (%) <= Seuil Réussite (%) <= 100."
            )
        for dk in (
            "delay_0_to_1_months",
            "delay_1_to_2_months",
            "delay_2_to_3_months",
            "delay_3_to_4_months",
            "delay_4_to_5_months",
        ):
            if cleaned[dk] < 0 or cleaned[dk] > 120:
                return False, f"Le délai ({dk}) doit être compris entre 0 et 120 mois."

        with self._get_conn() as conn:
            cur = conn.cursor()
            for k, v in cleaned.items():
                cur.execute(
                    """
                    INSERT INTO exam_policy_settings (setting_key, setting_value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(setting_key) DO UPDATE SET
                        setting_value = excluded.setting_value,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (k, str(v)),
                )
            if sync_exams_passing_score:
                cur.execute("UPDATE exams SET passing_score = ?, updated_at = CURRENT_TIMESTAMP", (cleaned["pass_threshold_pct"],))
            conn.commit()
        return True, "Paramètres d'évaluation et délais enregistrés avec succès."

    # Sequential level order — used for progression enforcement
    LEVEL_ORDER = ['Level 0', 'Level 1', 'Level 2', 'Level 3', 'Level 4', 'Level 5']

    LEVEL_DESCRIPTIONS = {
        'Level 0': 'Niveau Initial (Non qualifié)',
        'Level 1': 'Débutant',
        'Level 2': 'Intermédiaire',
        'Level 3': 'Compétent',
        'Level 4': 'Expert',
        'Level 5': 'Formateur',
        'LEVEL 0%':   'Niveau Initial (Non qualifié)',
        'LEVEL 25%':  'Débutant',
        'LEVEL 50%':  'Intermédiaire',
        'LEVEL 75%':  'Compétent',
        'LEVEL 100%': 'Expert',
    }

    @classmethod
    def normalize_level(cls, lvl: str) -> str:
        if not lvl:
            return 'Level 0'
        s = str(lvl).strip()
        su = s.upper()
        # Legacy percentage tokens first so 'LEVEL 25%' / 'LEVEL 50%' never collide with 'LEVEL 2' / 'LEVEL 5'
        if '100' in su:
            return 'Level 4'
        if '75' in su:
            return 'Level 3'
        if '50' in su:
            return 'Level 2'
        if '25' in su:
            return 'Level 1'
        if '0%' in su:
            return 'Level 0'
        m = re.search(r'\bLEVEL\s*([0-5])\b', su)
        if m:
            return f"Level {m.group(1)}"
        if 'FORMATEUR' in su or su == '5':
            return 'Level 5'
        if 'EXPERT' in su or su == '4':
            return 'Level 4'
        if 'COMPETENT' in su or 'COMPÉTENT' in su or su == '3':
            return 'Level 3'
        if 'INTERMEDIAIRE' in su or 'INTERMÉDIAIRE' in su or su == '2':
            return 'Level 2'
        if 'DEBUTANT' in su or 'DÉBUTANT' in su or su == '1':
            return 'Level 1'
        if su == '0' or 'INITIAL' in su or 'NON QUALIFI' in su or 'BASE' in su:
            return 'Level 0'
        for l in cls.LEVEL_ORDER:
            if l.lower() == s.lower():
                return l
        return s

    def submit_exam_attempt(self, attempt_id: int):
        """
        Scores the attempt on the server, calculates pass/fail, saves metrics, and closes it.
        If passed, attempts to advance the technician level sequentially.
        """
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM exam_attempts WHERE id = ?", (attempt_id,))
            attempt = cur.fetchone()
            if not attempt or attempt['status'] != 'running':
                return False

            exam_id = attempt['exam_id']
            user_id = attempt['user_id']

            # Get exam specifications
            cur.execute("SELECT passing_score, number_of_questions, technician_level FROM exams WHERE id = ?", (exam_id,))
            exam_meta = cur.fetchone()
            passing_score_pct = exam_meta['passing_score']
            total_questions = exam_meta['number_of_questions']
            exam_target_level = exam_meta['technician_level']  # e.g. 'LEVEL 50%'

            # Get all questions
            cur.execute("SELECT id FROM exam_questions WHERE exam_id = ?", (exam_id,))
            q_ids = [r['id'] for r in cur.fetchall()]

            # Fetch selected answers & text answers
            cur.execute("PRAGMA table_info(exam_attempt_answers)")
            cols_ans = {r['name'] for r in cur.fetchall()}
            if 'answer_text' in cols_ans:
                cur.execute("SELECT question_id, selected_answer_id, answer_text FROM exam_attempt_answers WHERE attempt_id = ?", (attempt_id,))
                ans_rows = cur.fetchall()
                selected_map = {r['question_id']: r['selected_answer_id'] for r in ans_rows}
                text_map = {r['question_id']: r['answer_text'] for r in ans_rows}
            else:
                cur.execute("SELECT question_id, selected_answer_id FROM exam_attempt_answers WHERE attempt_id = ?", (attempt_id,))
                selected_map = {r['question_id']: r['selected_answer_id'] for r in cur.fetchall()}
                text_map = {}

            correct_count = 0
            incorrect_count = 0
            unanswered_count = 0

            # Only score auto-gradable question types
            _GRADABLE = ('multiple_choice', 'true_false', 'qcm', 'image_labeling', None)
            cur.execute(
                "SELECT id, question_type, boxes_json FROM exam_questions WHERE exam_id = ?", (exam_id,)
            )
            q_info_rows = cur.fetchall()
            q_type_map = {r['id']: r['question_type'] for r in q_info_rows}
            q_boxes_map = {r['id']: r['boxes_json'] for r in q_info_rows}

            gradable_q_ids = [
                qid for qid in q_ids
                if q_type_map.get(qid) in _GRADABLE
            ]

            import json as _json
            for q_id in gradable_q_ids:
                q_type = q_type_map.get(q_id)
                if q_type == 'image_labeling':
                    raw_text = text_map.get(q_id)
                    if not raw_text:
                        unanswered_count += 1
                        continue
                    try:
                        user_boxes = _json.loads(raw_text) if isinstance(raw_text, str) else raw_text
                    except Exception:
                        user_boxes = {}
                    
                    b_raw = q_boxes_map.get(q_id)
                    boxes_def = []
                    if b_raw:
                        try:
                            boxes_def = _json.loads(b_raw)
                        except Exception:
                            boxes_def = []
                    if not boxes_def:
                        boxes_def = DEFAULT_CSWIN_Q6_BOXES
                    
                    if not user_boxes:
                        unanswered_count += 1
                        continue
                    
                    # Grade box answers — per-box comparison with normalization
                    box_correct = 0
                    box_total = len(boxes_def)
                    for b in boxes_def:
                        b_id_str = str(b['id'])
                        target = (b.get('target') or '').strip().lower()
                        # Normalize: strip, lowercase, collapse whitespace
                        user_val = ' '.join(str(user_boxes.get(b_id_str) or '').strip().lower().split())
                        target_norm = ' '.join(target.split())
                        if target_norm and user_val:
                            # Accept exact match, substring match, or partial word overlap ≥70%
                            if target_norm == user_val or target_norm in user_val or user_val in target_norm:
                                box_correct += 1
                            else:
                                # Word-overlap score for partially matching answers
                                t_words = set(target_norm.split())
                                u_words = set(user_val.split())
                                overlap = len(t_words & u_words)
                                if t_words and overlap / len(t_words) >= 0.7:
                                    box_correct += 1
                    
                    # Score: each box is a sub-point; overall question passes at ≥70%
                    pass_threshold = max(1, int(box_total * 0.7))
                    if box_correct >= pass_threshold:
                        correct_count += 1
                    else:
                        incorrect_count += 1
                else:
                    user_ids = set(self._parse_selected_answer_ids(selected_map.get(q_id), text_map.get(q_id)))
                    if not user_ids:
                        unanswered_count += 1
                        continue

                    cur.execute("SELECT id FROM exam_answers WHERE question_id = ? AND is_correct = 1", (q_id,))
                    correct_ids = {int(r['id']) for r in cur.fetchall()}
                    if correct_ids and user_ids == correct_ids:
                        correct_count += 1
                    else:
                        incorrect_count += 1

            pct = (correct_count / len(gradable_q_ids)) * 100 if gradable_q_ids else 0.0
            pct_round = round(pct, 1)
            policy = self._read_policy_from_cur(cur)
            policy_pass = float(policy.get("pass_threshold_pct", 80))
            retake_min = float(policy.get("retake_min_pct", 70))
            effective_pass = float(passing_score_pct) if passing_score_pct is not None else policy_pass
            effective_retake_min = min(retake_min, effective_pass)

            if pct_round >= effective_pass:
                status = 'passed'
                rate_outcome = 'PASSED'
            elif pct_round >= effective_retake_min:
                status = 'failed'
                rate_outcome = 'RETAKE_REQUIRED'
            else:
                status = 'failed'
                rate_outcome = 'TRAINING_REQUIRED'

            cur.execute("""
                UPDATE exam_attempts 
                SET submitted_at = datetime('now', 'localtime'), 
                    score = ?, 
                    percentage = ?, 
                    correct_answers = ?, 
                    incorrect_answers = ?, 
                    unanswered = ?, 
                    status = ?,
                    rate_outcome = ?
                WHERE id = ?
            """, (correct_count, pct_round, correct_count, incorrect_count, unanswered_count, status, rate_outcome, attempt_id))

            # Record or resolve exam followups (retake date vs required formation)
            if status == 'failed':
                cur.execute(
                    """
                    INSERT INTO exam_followups (attempt_id, exam_id, user_id, percentage, rate_outcome, status)
                    VALUES (?, ?, ?, ?, ?, 'PENDING')
                    ON CONFLICT(attempt_id) DO UPDATE SET
                        percentage = excluded.percentage,
                        rate_outcome = excluded.rate_outcome,
                        status = 'PENDING',
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (attempt_id, exam_id, user_id, pct_round, rate_outcome),
                )
            else:
                cur.execute(
                    """
                    UPDATE exam_followups
                    SET status = 'COMPLETED', updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ? AND exam_id = ? AND status != 'COMPLETED'
                    """,
                    (user_id, exam_id),
                )
            
            # ── SERVER-SIDE LEVEL ADVANCEMENT ────────────────────────────────
            # Get technician's current level
            cur.execute("SELECT name, matricule, role, shift, technician_level FROM users WHERE id = ?", (user_id,))
            user_row = cur.fetchone()
            level_advanced = False

            if status == 'passed' and user_row and user_row['role'] == 'TECHNICIAN':
                current_level = self.normalize_level(user_row['technician_level'])
                level_advanced = self._try_advance_level(
                    conn=conn,
                    cur=cur,
                    user_id=user_id,
                    current_level=current_level,
                    exam_target_level=self.normalize_level(exam_target_level),
                    attempt_id=attempt_id
                )

            # Sync to JSON history file if this user is a technician
            if user_row and user_row['role'] == 'TECHNICIAN' and user_row['matricule']:
                self._sync_attempt_to_json_profile(user_row['matricule'], exam_id, correct_count, total_questions, pct, status)
                
            conn.commit()
            return status

    def _try_advance_level(self, conn, cur, user_id: int, current_level: str, exam_target_level: str, attempt_id: int) -> bool:
        """
        Advances the technician level if:
        - They passed the exam
        - The exam's target level is EXACTLY one step above their current level
        Returns True if level was advanced, False otherwise.
        """
        lo = self.LEVEL_ORDER
        current_level = self.normalize_level(current_level)
        exam_target_level = self.normalize_level(exam_target_level)
        if current_level not in lo or exam_target_level not in lo:
            logger.warning(f"Level not in LEVEL_ORDER: current={current_level}, target={exam_target_level}")
            return False

        current_idx = lo.index(current_level)
        target_idx = lo.index(exam_target_level)

        # Only advance if target is EXACTLY one step ahead
        if target_idx != current_idx + 1:
            logger.info(
                f"Level NOT advanced: current={current_level}({current_idx}), "
                f"target={exam_target_level}({target_idx}) — not sequential next step."
            )
            return False

        # Advance the level
        new_level = exam_target_level
        cur.execute(
            "UPDATE users SET technician_level = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (new_level, user_id)
        )

        # Record in audit log
        cur.execute("""
            INSERT INTO level_change_log 
                (user_id, previous_level, new_level, changed_by, change_type, reason, exam_attempt_id)
            VALUES (?, ?, ?, 'SYSTEM', 'EXAM', ?, ?)
        """, (user_id, current_level, new_level, f'Examen passé avec succès — niveau {new_level} débloqué.', attempt_id))

        logger.info(f"Technician user_id={user_id} advanced: {current_level} → {new_level}")
        return True

    def _sync_attempt_to_json_profile(self, matricule, exam_id, score, total_qs, pct, status):
        safe_mat = str(matricule).replace("/", "_").replace("\\", "_").strip()
        p = os.path.join(self.data_dir, "Technicians", f"{safe_mat}.json")
        if os.path.exists(p):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    profile = json.load(f)
                
                # Fetch exam title
                with self._get_conn() as conn:
                    cur = conn.cursor()
                    cur.execute("SELECT title, technician_level FROM exams WHERE id = ?", (exam_id,))
                    ex = cur.fetchone()
                    exam_title = ex['title'] if ex else "Examen"
                    exam_level = ex['technician_level'] if ex else ""

                if 'exams' not in profile:
                    profile['exams'] = []

                # Remove existing run of same exam to show latest
                profile['exams'] = [e for e in profile['exams'] if e.get('exam_id') != exam_id]

                profile['exams'].append({
                    "exam_id": exam_id,
                    "name": exam_title,
                    "type": "Exam",
                    "exam_level": exam_level,
                    "date": datetime.date.today().isoformat(),
                    "score": f"{score}/{total_qs}",
                    "percentage": pct,
                    "status": "RÉUSSI" if status == 'passed' else "ÉCHOUÉ"
                })
                with open(p, 'w', encoding='utf-8') as f:
                    json.dump(profile, f, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.error(f"Failed to sync attempt to JSON profile {matricule}: {e}")

    # ── Level Progression Helpers ─────────────────────────────────────────

    def get_technician_progression(self, user_id: int) -> dict:
        """
        Returns a structured progression object for the 4 levels:
        - For each level: status ('current', 'unlocked', 'locked'), exam attempt if any.
        """
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, name, matricule, technician_level FROM users WHERE id = ?", (user_id,))
            user_row = cur.fetchone()
            if not user_row:
                return {}

            current_level = self.normalize_level(user_row['technician_level'])
            lo = self.LEVEL_ORDER

            if current_level not in lo:
                current_idx = 0
            else:
                current_idx = lo.index(current_level)

            level_descriptions = self.LEVEL_DESCRIPTIONS

            levels = []
            for idx, lvl in enumerate(lo):
                if idx < current_idx:
                    status = 'unlocked'
                elif idx == current_idx:
                    status = 'current'
                else:
                    status = 'locked'

                # Get best passing attempt for this level's exam
                cur.execute("""
                    SELECT ea.id, ea.percentage, ea.submitted_at, ea.status as attempt_status, e.title as exam_title
                    FROM exam_attempts ea
                    JOIN exams e ON ea.exam_id = e.id
                    WHERE ea.user_id = ? AND e.technician_level = ? AND ea.status = 'passed'
                    ORDER BY ea.submitted_at DESC LIMIT 1
                """, (user_id, lvl))
                best_attempt = cur.fetchone()

                # Also get latest attempt regardless of pass/fail
                cur.execute("""
                    SELECT ea.id, ea.percentage, ea.submitted_at, ea.status as attempt_status, e.title as exam_title
                    FROM exam_attempts ea
                    JOIN exams e ON ea.exam_id = e.id
                    WHERE ea.user_id = ? AND e.technician_level = ? AND ea.status != 'running'
                    ORDER BY ea.submitted_at DESC LIMIT 1
                """, (user_id, lvl))
                latest_attempt = cur.fetchone()

                # Fetch published exam for this level
                cur.execute("""
                    SELECT id, title, duration, number_of_questions, passing_score
                    FROM exams WHERE technician_level = ? AND status = 'published'
                    LIMIT 1
                """, (lvl,))
                ex_row = cur.fetchone()

                levels.append({
                    'level': lvl,
                    'description': level_descriptions.get(lvl, ''),
                    'status': status,
                    'exam': dict(ex_row) if ex_row else None,
                    'best_attempt': dict(best_attempt) if best_attempt else None,
                    'latest_attempt': dict(latest_attempt) if latest_attempt else None,
                })

            next_lvl = lo[current_idx + 1] if current_idx + 1 < len(lo) else None
            next_exam = None
            if next_lvl:
                cur.execute("""
                    SELECT id, title, duration, number_of_questions, passing_score
                    FROM exams WHERE technician_level = ? AND status = 'published'
                    LIMIT 1
                """, (next_lvl,))
                ne_row = cur.fetchone()
                if ne_row:
                    next_exam = dict(ne_row)

            return {
                'user': dict(user_row),
                'current_level': current_level,
                'current_description': level_descriptions.get(current_level, ''),
                'next_level': next_lvl,
                'next_exam': next_exam,
                'levels': levels,
            }

    def get_technician_level_history(self, user_id: int) -> list:
        """
        Returns full audit history of level changes for a technician.
        """
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT lcl.*, ea.percentage as exam_percentage
                FROM level_change_log lcl
                LEFT JOIN exam_attempts ea ON lcl.exam_attempt_id = ea.id
                WHERE lcl.user_id = ?
                ORDER BY lcl.changed_at DESC
            """, (user_id,))
            return [dict(r) for r in cur.fetchall()]

    def owner_override_level(
        self,
        user_id: int,
        new_level: str,
        reason: str,
        owner_username: str,
        create_cert: bool = False
    ) -> tuple:
        """
        Allows OWNER to manually override a technician's level.
        Records the change in level_change_log.
        If create_cert is True, also creates a passed exam attempt record so the technician's card is certified.
        Returns (success: bool, message: str).
        """
        target_lvl = self.normalize_level(new_level)
        if target_lvl not in self.LEVEL_ORDER:
            return False, f"Niveau invalide : {new_level}"
        new_level = target_lvl

        if not reason or len(reason.strip()) < 5:
            return False, "Une raison d'au moins 5 caractères est obligatoire pour une modification manuelle."

        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, name, technician_level, role FROM users WHERE id = ?", (user_id,))
            user_row = cur.fetchone()
            if not user_row:
                return False, "Technicien introuvable."

            if user_row['role'] != 'TECHNICIAN':
                return False, "Cette action ne s'applique qu'aux techniciens."

            previous_level = self.normalize_level(user_row['technician_level'])

            if previous_level == new_level:
                return False, f"Le technicien est déjà au niveau {new_level}."

            cur.execute(
                "UPDATE users SET technician_level = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_level, user_id)
            )

            exam_attempt_id = None
            if create_cert:
                # Find the exam for this level
                cur.execute("SELECT id, number_of_questions FROM exams WHERE technician_level = ? ORDER BY id DESC LIMIT 1", (new_level,))
                ex_row = cur.fetchone()
                if ex_row:
                    ex_id = ex_row['id']
                    num_q = ex_row['number_of_questions'] or 10
                    cur.execute("""
                        INSERT INTO exam_attempts (exam_id, user_id, started_at, submitted_at, score, percentage, correct_answers, incorrect_answers, unanswered, status)
                        VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, 100.0, ?, 0, 0, 'passed')
                    """, (ex_id, user_id, num_q, num_q))
                    exam_attempt_id = cur.lastrowid

            cur.execute("""
                INSERT INTO level_change_log 
                    (user_id, previous_level, new_level, changed_by, change_type, reason, exam_attempt_id)
                VALUES (?, ?, ?, ?, 'MANUAL_OVERRIDE', ?, ?)
            """, (user_id, previous_level, new_level, owner_username, reason.strip(), exam_attempt_id))
            conn.commit()

            logger.info(
                f"OWNER OVERRIDE: user_id={user_id} ({user_row['name']}) "
                f"{previous_level} → {new_level} by {owner_username}. Reason: {reason} (Cert: {create_cert})"
            )
            cert_msg = " avec attestation d'examen certifiée" if create_cert else ""
            return True, f"Niveau de {user_row['name']} modifié manuellement : {previous_level} → {new_level}{cert_msg}."

    def get_all_technicians_with_progression(self) -> list:
        """Returns all technicians with their current progression state."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, name, matricule, shift, technician_level, photo, zone
                FROM users
                WHERE role = 'TECHNICIAN'
                  AND COALESCE(employment_status, 'ACTIVE') != 'RESIGNED'
                ORDER BY name ASC
            """)
            techs = [dict(r) for r in cur.fetchall()]

        level_descriptions = self.LEVEL_DESCRIPTIONS
        for t in techs:
            lvl = self.normalize_level(t.get('technician_level'))
            t['technician_level'] = lvl
            t['level_description'] = level_descriptions.get(lvl, '')
            lo = self.LEVEL_ORDER
            t['level_idx'] = lo.index(lvl) if lvl in lo else 0
            t['level_pct'] = t['level_idx'] * 20
        return techs

    # ── Multi-Image Helpers ────────────────────────────────────────────────────

    def _get_question_extra_images_cur(self, cur, question_id: int) -> list:
        """Internal: fetch extra images using an existing cursor."""
        cur.execute(
            "SELECT * FROM exam_question_images WHERE question_id = ? ORDER BY sort_order ASC, id ASC",
            (question_id,)
        )
        return [dict(r) for r in cur.fetchall()]

    def get_question_extra_images(self, question_id: int) -> list:
        """Returns all rows from exam_question_images for a question."""
        with self._get_conn() as conn:
            return self._get_question_extra_images_cur(conn.cursor(), question_id)

    def add_question_extra_image(self, question_id: int, filename: str, sort_order: int = 0) -> int:
        """Adds a filename to exam_question_images for a question. Returns new row id."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO exam_question_images (question_id, filename, sort_order) VALUES (?, ?, ?)",
                (question_id, filename, sort_order)
            )
            conn.commit()
            return cur.lastrowid

    def remove_extra_image(self, image_row_id: int) -> bool:
        """Removes a specific extra image row."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM exam_question_images WHERE id = ?", (image_row_id,))
            conn.commit()
            return True

    def move_question_image(self, source_question_id: int, target_question_id: int) -> tuple:
        """
        Moves the primary image of source_question_id to target_question_id.
        - Sets source question's image = NULL
        - Sets target question's image = the filename (overwriting any existing)
        - Also migrates the filename in exam_question_images if present.
        Returns (success: bool, message: str).
        """
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, exam_id, image FROM exam_questions WHERE id = ?", (source_question_id,))
            src = cur.fetchone()
            if not src:
                return False, "Question source introuvable."
            if not src['image']:
                return False, "La question source n'a pas d'image à déplacer."

            cur.execute("SELECT id, exam_id FROM exam_questions WHERE id = ?", (target_question_id,))
            tgt = cur.fetchone()
            if not tgt:
                return False, "Question cible introuvable."

            if src['exam_id'] != tgt['exam_id']:
                return False, "Les deux questions doivent appartenir au même examen."

            filename = src['image']

            # Remove image from source
            cur.execute("UPDATE exam_questions SET image = NULL WHERE id = ?", (source_question_id,))
            # Assign to target
            cur.execute("UPDATE exam_questions SET image = ? WHERE id = ?", (filename, target_question_id))
            # Migrate exam_question_images rows as well
            cur.execute(
                "UPDATE exam_question_images SET question_id = ? WHERE question_id = ? AND filename = ?",
                (target_question_id, source_question_id, filename)
            )
            conn.commit()
            return True, f"Image '{filename}' déplacée vers la question {target_question_id}."

    def remove_question_image(self, question_id: int) -> bool:
        """Removes the primary image and all extra images of a question."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_questions SET image = NULL WHERE id = ?", (question_id,))
            cur.execute("DELETE FROM exam_question_images WHERE question_id = ?", (question_id,))
            conn.commit()
            return True

    # ── Admin Exam Editing Helpers ────────────────────────────────────────────

    def update_question_image(self, question_id: int, filename: str):
        """Sets the image filename for a question."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_questions SET image = ? WHERE id = ?", (filename, question_id))
            conn.commit()
            return True

    def update_question_text(self, question_id: int, question_text: str):
        """Updates the text of a question."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_questions SET question_text = ? WHERE id = ?", (question_text.strip(), question_id))
            conn.commit()
            return True

    def add_question_with_choices(self, exam_id: int, question_text: str, choices: list) -> int:
        """Adds a new question with choices to an exam. choices = [{'answer_text': ..., 'is_correct': 0/1}]."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(question_number) as mx FROM exam_questions WHERE exam_id = ?", (exam_id,))
            row = cur.fetchone()
            next_num = (row['mx'] or 0) + 1
            cur.execute(
                "INSERT INTO exam_questions (exam_id, question_number, question_text, question_type) VALUES (?, ?, ?, 'multiple_choice')",
                (exam_id, next_num, question_text.strip())
            )
            q_id = cur.lastrowid
            for c in choices:
                cur.execute(
                    "INSERT INTO exam_answers (question_id, answer_text, is_correct) VALUES (?, ?, ?)",
                    (q_id, c['answer_text'], c.get('is_correct', 0))
                )
            cur.execute(
                "UPDATE exams SET number_of_questions = (SELECT COUNT(*) FROM exam_questions WHERE exam_id = ?), updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (exam_id, exam_id)
            )
            conn.commit()
            return q_id

    def delete_question(self, question_id: int):
        """Deletes a question and all its answers (cascade)."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT exam_id FROM exam_questions WHERE id = ?", (question_id,))
            row = cur.fetchone()
            if not row:
                return False
            exam_id = row['exam_id']
            cur.execute("DELETE FROM exam_questions WHERE id = ?", (question_id,))
            # Renumber remaining questions
            cur.execute("SELECT id FROM exam_questions WHERE exam_id = ? ORDER BY question_number ASC", (exam_id,))
            remaining = cur.fetchall()
            for idx, r in enumerate(remaining):
                cur.execute("UPDATE exam_questions SET question_number = ? WHERE id = ?", (idx + 1, r['id']))
            cur.execute(
                "UPDATE exams SET number_of_questions = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (len(remaining), exam_id)
            )
            conn.commit()
            return True

    def toggle_publish_exam(self, exam_id: int) -> str:
        """Toggles exam status between 'published' and 'draft'."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT status FROM exams WHERE id = ?", (exam_id,))
            row = cur.fetchone()
            if not row:
                return 'not_found'
            new_status = 'draft' if row['status'] == 'published' else 'published'
            cur.execute("UPDATE exams SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (new_status, exam_id))
            conn.commit()
            return new_status

    def create_blank_exam(self, title: str, technician_level: str, level_percentage: int, passing_score: Optional[float] = None) -> int:
        """Creates a blank draft exam for the given level."""
        technician_level = self.normalize_level(technician_level)
        desc = self.LEVEL_DESCRIPTIONS.get(technician_level, '')
        if passing_score is None:
            passing_score = self.get_exam_policy().get("pass_threshold_pct", 80)
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO exams (title, description, technician_level, level_percentage, duration, number_of_questions, passing_score, status)
                VALUES (?, ?, ?, ?, 30, 0, ?, 'draft')
            """, (title, desc, technician_level, level_percentage, float(passing_score)))
            conn.commit()
            return cur.lastrowid

    def get_all_technicians_for_override(self) -> list:
        """Returns all technicians for the manual level override dropdown."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, name, matricule, shift, technician_level
                FROM users
                WHERE role = 'TECHNICIAN'
                  AND COALESCE(employment_status, 'ACTIVE') != 'RESIGNED'
                ORDER BY name ASC
            """)
            return [dict(r) for r in cur.fetchall()]

    # ── History & Technician Card Data Retrieval ────────────────────────────

    def get_attempt_review(self, attempt_id: int) -> list:
        """
        Returns a per-question review of a completed exam attempt.
        Each item: { question_number, question_text, question_type, image,
                     answers, correct_answer, user_answer, user_text, user_boxes,
                     available_labels, labeling_boxes, is_correct, answered }
        """
        import json as _json
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM exam_attempts WHERE id = ?", (attempt_id,))
            attempt = cur.fetchone()
            if not attempt:
                return []
            exam_id = attempt['exam_id']

            cur.execute("SELECT * FROM exam_questions WHERE exam_id = ? ORDER BY question_number", (exam_id,))
            questions = [dict(q) for q in cur.fetchall()]

            cur.execute("""
                SELECT question_id, selected_answer_id, answer_text
                FROM exam_attempt_answers WHERE attempt_id = ?
            """, (attempt_id,))
            answer_map = {}
            for row in cur.fetchall():
                answer_map[row['question_id']] = {
                    'selected_id': row['selected_answer_id'],
                    'answer_text': row['answer_text']
                }

            review = []
            for q in questions:
                q_type = q.get('question_type') or 'multiple_choice'
                user = answer_map.get(q['id'], {})
                user_sel_id = user.get('selected_id')
                user_text = user.get('answer_text')

                cur.execute("SELECT * FROM exam_answers WHERE question_id = ? ORDER BY id", (q['id'],))
                answers = [dict(a) for a in cur.fetchall()]

                correct_answers_list = [a for a in answers if a['is_correct'] == 1]
                correct_answer = correct_answers_list[0] if correct_answers_list else None
                correct_ids = {int(a['id']) for a in correct_answers_list}
                user_sel_ids = (
                    set(self._parse_selected_answer_ids(user_sel_id, user_text))
                    if q_type not in ('image_labeling', 'text_input')
                    else ({int(user_sel_id)} if user_sel_id else set())
                )
                user_answers_list = [a for a in answers if a['id'] in user_sel_ids]
                user_answer = user_answers_list[0] if user_answers_list else None

                is_correct = False
                if q_type == 'image_labeling':
                    if user_text:
                        try:
                            user_boxes = _json.loads(user_text) if isinstance(user_text, str) else {}
                            raw_b = q.get('boxes_json')
                            boxes_def = _json.loads(raw_b) if raw_b else DEFAULT_CSWIN_Q6_BOXES
                            box_correct = 0
                            for b in boxes_def:
                                target = (b.get('target') or '').strip().lower()
                                uval = str(user_boxes.get(str(b['id'])) or '').strip().lower()
                                if target and uval and (target == uval or target in uval or uval in target):
                                    box_correct += 1
                            is_correct = box_correct >= max(1, int(len(boxes_def) * 0.7))
                        except Exception:
                            is_correct = False
                elif q_type == 'text_input':
                    is_correct = None  # Manual grading
                else:
                    if user_sel_ids and correct_ids:
                        is_correct = (user_sel_ids == correct_ids)

                raw_labels = q.get('available_labels')
                available_labels = []
                if raw_labels:
                    try:
                        available_labels = _json.loads(raw_labels)
                    except Exception:
                        available_labels = []

                raw_boxes = q.get('boxes_json')
                labeling_boxes = []
                if raw_boxes:
                    try:
                        labeling_boxes = _json.loads(raw_boxes)
                    except Exception:
                        labeling_boxes = []

                user_boxes_parsed = {}
                if q_type == 'image_labeling' and user_text:
                    try:
                        user_boxes_parsed = _json.loads(user_text) if isinstance(user_text, str) else {}
                    except Exception:
                        user_boxes_parsed = {}

                review.append({
                    'question_id': q['id'],
                    'question_number': q['question_number'],
                    'question_text': q['question_text'],
                    'question_type': q_type,
                    'image': q.get('image'),
                    'answers': answers,
                    'correct_answer': correct_answer,
                    'correct_answers_list': correct_answers_list,
                    'correct_answer_ids': sorted(correct_ids),
                    'user_answer': user_answer,
                    'user_answers_list': user_answers_list,
                    'user_answer_ids': sorted(user_sel_ids),
                    'user_text': user_text,
                    'user_boxes': user_boxes_parsed,
                    'available_labels': available_labels,
                    'labeling_boxes': labeling_boxes,
                    'is_correct': is_correct,
                    'answered': bool(user_sel_ids or (q_type in ('image_labeling', 'text_input') and user_text)),
                })
            return review

    def add_answer_to_question(self, question_id: int, answer_text: str, is_correct: int = 0) -> int:
        """Adds a new answer choice to a question. Returns new answer id."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO exam_answers (question_id, answer_text, is_correct) VALUES (?, ?, ?)",
                (question_id, answer_text.strip(), is_correct)
            )
            conn.commit()
            return cur.lastrowid

    def delete_answer(self, answer_id: int) -> bool:
        """Deletes a specific answer choice."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM exam_answers WHERE id = ?", (answer_id,))
            conn.commit()
            return True

    def update_answer_text(self, answer_id: int, text: str) -> bool:
        """Updates answer text."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_answers SET answer_text = ? WHERE id = ?", (text.strip(), answer_id))
            conn.commit()
            return True

    def get_all_results(self, filters=None):
        query = """
            SELECT ea.id as attempt_id, ea.started_at, ea.submitted_at, ea.score, ea.percentage, ea.status,
                   COALESCE(ea.rate_outcome, CASE WHEN ea.status = 'passed' THEN 'PASSED' ELSE 'RETAKE_REQUIRED' END) as rate_outcome,
                   ef.id as followup_id, ef.status as followup_status, ef.retake_date, ef.training_title, ef.training_date,
                   u.id as user_id, u.name as tech_name, u.matricule as tech_mat, u.technician_level,
                   e.title as exam_title, e.number_of_questions
            FROM exam_attempts ea
            JOIN users u ON ea.user_id = u.id
            JOIN exams e ON ea.exam_id = e.id
            LEFT JOIN exam_followups ef ON ef.attempt_id = ea.id
            WHERE ea.status != 'running'
        """
        params = []
        if filters:
            if filters.get('technician'):
                query += " AND u.name LIKE ?"
                params.append(f"%{filters['technician']}%")
            if filters.get('matricule'):
                query += " AND u.matricule LIKE ?"
                params.append(f"%{filters['matricule']}%")
            if filters.get('level'):
                query += " AND u.technician_level = ?"
                params.append(filters['level'])
            if filters.get('exam_id'):
                query += " AND ea.exam_id = ?"
                params.append(filters['exam_id'])
            if filters.get('status'):
                query += " AND ea.status = ?"
                params.append(filters['status'])
            if filters.get('date'):
                query += " AND ea.submitted_at LIKE ?"
                params.append(f"{filters['date']}%")

        query += " ORDER BY ea.submitted_at DESC"
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]

    def get_technician_card_details(self, user_id: int):
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, name, matricule, username, shift, technician_level, photo, 
                       phone, hire_date, address, education_level, diploma 
                FROM users 
                WHERE id = ?
            """, (user_id,))
            user_row = cur.fetchone()
            if not user_row:
                return None

            tech = dict(user_row)
            tech['technician_level'] = self.normalize_level(tech.get('technician_level'))
            tech['shift'] = tech.get('shift') or 'A'
            tech['phone'] = tech.get('phone') or ''
            tech['address'] = tech.get('address') or ''
            tech['education_level'] = tech.get('education_level') or ''
            tech['diploma'] = tech.get('diploma') or ''

            raw_hire = str(tech.get('hire_date') or '').strip()
            if raw_hire and len(raw_hire) >= 10:
                try:
                    parts = raw_hire[:10].split('-')
                    if len(parts) == 3:
                        tech['formatted_hire_date'] = f"{parts[2]}/{parts[1]}/{parts[0]}"
                    else:
                        tech['formatted_hire_date'] = raw_hire
                except Exception:
                    tech['formatted_hire_date'] = raw_hire
            else:
                tech['formatted_hire_date'] = raw_hire or '—'

            # Calculate seniority automatically
            if raw_hire and len(raw_hire) >= 10:
                try:
                    from datetime import datetime
                    d = datetime.strptime(raw_hire[:10], "%Y-%m-%d")
                    now = datetime.now()
                    total_months = (now.year - d.year) * 12 + (now.month - d.month)
                    if now.day < d.day:
                        total_months -= 1
                    if total_months < 0:
                        seniority_str = "0 mois"
                    else:
                        years = total_months // 12
                        months = total_months % 12
                        if years == 0:
                            seniority_str = f"{months} mois" if months > 0 else "< 1 mois"
                        elif months == 0:
                            seniority_str = f"{years} an" if years == 1 else f"{years} ans"
                        else:
                            yr_str = f"{years} an" if years == 1 else f"{years} ans"
                            seniority_str = f"{yr_str} et {months} mois"
                except Exception:
                    seniority_str = "—"
            else:
                seniority_str = "—"
            tech['seniority'] = seniority_str
            
            cur.execute("""
                SELECT ea.*, e.title as exam_title, e.number_of_questions
                FROM exam_attempts ea
                JOIN exams e ON ea.exam_id = e.id
                WHERE ea.user_id = ? AND ea.status != 'running'
                ORDER BY ea.submitted_at DESC LIMIT 1
            """, (user_id,))
            attempt_row = cur.fetchone()
            if attempt_row:
                tech['has_exam'] = True
                tech['exam_title'] = attempt_row['exam_title']
                tech['score'] = f"{attempt_row['score']}/{attempt_row['number_of_questions']}"
                tech['percentage'] = attempt_row['percentage']
                tech['status'] = "RÉUSSI" if attempt_row['status'] == 'passed' else "ÉCHOUÉ"
                tech['date'] = attempt_row['submitted_at'][:10] if attempt_row['submitted_at'] else ""
                tech['card_id'] = f"CERT-{attempt_row['id']:05d}"
            else:
                tech['has_exam'] = False
                tech['exam_title'] = "Aucun examen passé"
                tech['score'] = "N/A"
                tech['percentage'] = 0.0
                tech['status'] = "Nouveau"
                tech['date'] = "-"
                tech['card_id'] = f"TECH-{tech['id']:05d}"
                
            return tech

    # ── Question Type & Available Labels Helpers ─────────────────────────────

    def set_question_type(self, question_id: int, new_type: str) -> bool:
        """Sets the question_type for a question ('multiple_choice', 'image_labeling', 'true_false', 'text_input')."""
        valid_types = ('multiple_choice', 'image_labeling', 'true_false', 'text_input')
        if new_type not in valid_types:
            return False
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_questions SET question_type = ? WHERE id = ?", (new_type, question_id))
            if new_type == 'true_false':
                cur.execute("SELECT id, answer_text FROM exam_answers WHERE question_id = ?", (question_id,))
                existing = cur.fetchall()
                texts = [str(e['answer_text'] or '').strip().lower() for e in existing]
                if not any('vrai' in t for t in texts) and not any('faux' in t for t in texts):
                    cur.execute("INSERT INTO exam_answers (question_id, answer_text, is_correct) VALUES (?, 'Vrai', 1)", (question_id,))
                    cur.execute("INSERT INTO exam_answers (question_id, answer_text, is_correct) VALUES (?, 'Faux', 0)", (question_id,))
            conn.commit()
            return True

    def set_available_labels(self, question_id: int, labels: list) -> bool:
        """Sets the available_labels JSON array for an image_labeling question."""
        labels_json = json.dumps(labels, ensure_ascii=False) if labels else None
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_questions SET available_labels = ? WHERE id = ?", (labels_json, question_id))
            conn.commit()
            return True

    def set_boxes_json(self, question_id: int, boxes: list) -> bool:
        """
        Persist the boxes_json array for an image_labeling question.
        Each box must have: id, num, target, left%, top%, width%, height%, hint (optional).
        """
        boxes_json = json.dumps(boxes, ensure_ascii=False) if boxes else None
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE exam_questions SET boxes_json = ? WHERE id = ?", (boxes_json, question_id))
            conn.commit()
            return True

    def get_boxes_json(self, question_id: int):
        """Returns the parsed boxes list for a question, or [] if none."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT boxes_json FROM exam_questions WHERE id = ?", (question_id,))
            row = cur.fetchone()
            if row and row['boxes_json']:
                try:
                    return json.loads(row['boxes_json'])
                except Exception:
                    return []
            return []

    def fix_question_types_for_exam(self, exam_id: int) -> dict:
        """
        Retroactively analyzes and updates question types and available labels for an exam.
        Detects image_labeling, true_false, multiple_choice, and text_input.
        """
        updated_count = 0
        details = []

        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, question_number, question_text, question_type, image, available_labels FROM exam_questions WHERE exam_id = ? ORDER BY question_number", (exam_id,))
            questions = [dict(r) for r in cur.fetchall()]

            for q in questions:
                cur.execute("SELECT id, answer_text, is_correct FROM exam_answers WHERE question_id = ?", (q['id'],))
                answers = [dict(a) for a in cur.fetchall()]

                text_low = q['question_text'].lower()
                has_labeling_kw = any(kw in text_low for kw in self._LABELING_KEYWORDS)
                has_image = bool(q['image'])

                new_type = q.get('question_type') or 'multiple_choice'
                new_labels = None

                if has_labeling_kw and (has_image or q.get('available_labels') or answers):
                    new_type = 'image_labeling'
                    # If answers exist in exam_answers, move them to available_labels
                    if answers and not q.get('available_labels'):
                        label_list = [a['answer_text'] for a in answers if a['answer_text'].strip()]
                        new_labels = json.dumps(label_list, ensure_ascii=False)
                        # Remove answers from exam_answers table since it's not a QCM
                        cur.execute("DELETE FROM exam_answers WHERE question_id = ?", (q['id'],))
                elif len(answers) == 2:
                    texts = {a['answer_text'].strip().lower() for a in answers}
                    tf_pairs = [
                        {'vrai', 'faux'}, {'true', 'false'},
                        {'oui', 'non'}, {'yes', 'no'},
                        {'correct', 'incorrect'}, {'juste', 'faux'},
                    ]
                    if any(texts == pair for pair in tf_pairs):
                        new_type = 'true_false'
                    else:
                        new_type = 'multiple_choice'
                elif answers:
                    new_type = 'multiple_choice'
                else:
                    new_type = 'text_input'

                if new_type != q.get('question_type') or new_labels is not None:
                    if new_labels is not None:
                        cur.execute("UPDATE exam_questions SET question_type = ?, available_labels = ? WHERE id = ?", (new_type, new_labels, q['id']))
                    else:
                        cur.execute("UPDATE exam_questions SET question_type = ? WHERE id = ?", (new_type, q['id']))
                    updated_count += 1
                    details.append({
                        'question_id': q['id'],
                        'question_number': q['question_number'],
                        'old_type': q.get('question_type'),
                        'new_type': new_type
                    })

            conn.commit()

        return {'exam_id': exam_id, 'updated': updated_count, 'details': details}

    def fix_all_question_types(self) -> dict:
        """Runs retroactive question type detection across all exams."""
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id FROM exams")
            exam_ids = [r['id'] for r in cur.fetchall()]

        total_updated = 0
        all_results = []
        for eid in exam_ids:
            res = self.fix_question_types_for_exam(eid)
            total_updated += res['updated']
            all_results.append(res)

        return {'total_updated': total_updated, 'exams': all_results}

    def reimport_official_exams(self) -> dict:
        """
        Re-parses the official test docx files in downloads and updates/replaces
        existing official exams with full question type detection and image extraction.
        """
        download_dir = r"C:\Users\hama0\Downloads"
        if not os.path.isdir(download_dir):
            return {'success': False, 'message': 'Dossier de téléchargement introuvable'}

        levels_map = {
            "25%": {"title": "CSwin Basic Knowledge", "pct": 25, "level": "Level 1"},
            "50%": {"title": "CSwin Creation Hardware", "pct": 50, "level": "Level 2"},
            "75%": {"title": "CSwin & Brainware & Vacuum", "pct": 75, "level": "Level 3"},
            "100%": {"title": "CSwin & Brainware & Vacuum", "pct": 100, "level": "Level 4"}
        }

        img_out = os.path.join(self.data_dir, "exam_images")
        alt_img = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "web_portal", "static", "exam_images"))
        if os.path.exists(alt_img):
            img_out = alt_img
        os.makedirs(img_out, exist_ok=True)

        try:
            files = os.listdir(download_dir)
        except Exception as e:
            return {'success': False, 'error': str(e)}

        reimported = []

        for f in files:
            if "Test Level" in f and f.endswith(".docx"):
                lvl_key = None
                for key in levels_map:
                    if key in f:
                        lvl_key = key
                        break

                if lvl_key:
                    cfg = levels_map[lvl_key]
                    full_path = os.path.join(download_dir, f)
                    try:
                        existing_id = None
                        with self._get_conn() as conn:
                            cur = conn.cursor()
                            cur.execute("SELECT id, status FROM exams WHERE source_file = ?", (f,))
                            row = cur.fetchone()
                            if row:
                                existing_id = row['id']

                        questions = self.parse_docx_exam(full_path, output_images_dir=img_out)

                        if existing_id:
                            with self._get_conn() as conn:
                                cur = conn.cursor()
                                cur.execute("DELETE FROM exam_questions WHERE exam_id = ?", (existing_id,))
                                cur.execute("UPDATE exams SET number_of_questions = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (len(questions), existing_id))
                                for q in questions:
                                    q_type = q.get('question_type', 'multiple_choice')
                                    labels_json = json.dumps(q.get('available_labels', []), ensure_ascii=False) if q.get('available_labels') else None
                                    boxes = q.get('boxes_json')
                                    if q_type == 'image_labeling' and not boxes:
                                        boxes = json.dumps(DEFAULT_CSWIN_Q6_BOXES, ensure_ascii=False)
                                    cur.execute("""
                                        INSERT INTO exam_questions (exam_id, question_number, question_text, question_type, image, available_labels, boxes_json)
                                        VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """, (existing_id, q['question_number'], q['question_text'], q_type, q.get('image'), labels_json, boxes))
                                    q_id = cur.lastrowid
                                    for sort_i, ef in enumerate(q.get('extra_images', [])):
                                        cur.execute("INSERT INTO exam_question_images (question_id, filename, sort_order) VALUES (?, ?, ?)", (q_id, ef, sort_i + 1))
                                    if q_type in ('multiple_choice', 'true_false', 'qcm'):
                                        for choice in q.get('choices', []):
                                            cur.execute("INSERT INTO exam_answers (question_id, answer_text, is_correct) VALUES (?, ?, ?)", (q_id, choice['answer_text'], choice.get('is_correct', 0)))
                                conn.commit()
                            reimported.append({'file': f, 'level': cfg['level'], 'id': existing_id, 'questions': len(questions)})
                        else:
                            new_id = self.create_exam_with_questions(
                                title=cfg["title"],
                                description=f"Examen officiel pour le niveau {cfg['level']}",
                                technician_level=cfg["level"],
                                level_percentage=cfg["pct"],
                                source_file=f,
                                duration=30,
                                passing_score=75,
                                status='published',
                                parsed_questions=questions
                            )
                            reimported.append({'file': f, 'level': cfg['level'], 'id': new_id, 'questions': len(questions)})
                    except Exception as e:
                        logger.error(f"Error reimporting {f}: {e}")

        return {'success': True, 'reimported': reimported}

    # ── Rate Exam Followups & Level-Delay Eligibility Notifications ───────

    def get_followup_for_attempt(self, attempt_id: int) -> dict:
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT ef.*, e.title as exam_title, e.technician_level as target_level,
                       u.name as tech_name, u.matricule as tech_mat
                FROM exam_followups ef
                JOIN exams e ON ef.exam_id = e.id
                JOIN users u ON ef.user_id = u.id
                WHERE ef.attempt_id = ?
                """,
                (int(attempt_id),),
            )
            r = cur.fetchone()
            return dict(r) if r else None

    def get_exam_followups(self, status_filter: str = "", outcome_filter: str = "") -> list:
        query = """
            SELECT ef.*, e.title as exam_title, e.technician_level as target_level,
                   u.name as tech_name, u.matricule as tech_mat, u.shift as tech_shift,
                   u.technician_level as current_level, ea.submitted_at
            FROM exam_followups ef
            JOIN exams e ON ef.exam_id = e.id
            JOIN users u ON ef.user_id = u.id
            JOIN exam_attempts ea ON ef.attempt_id = ea.id
            WHERE COALESCE(u.employment_status, 'ACTIVE') != 'RESIGNED'
        """
        params = []
        if status_filter:
            query += " AND ef.status = ?"
            params.append(status_filter.strip().upper())
        if outcome_filter:
            query += " AND ef.rate_outcome = ?"
            params.append(outcome_filter.strip().upper())
        query += """
            ORDER BY CASE ef.status WHEN 'PENDING' THEN 0 WHEN 'SCHEDULED' THEN 1 WHEN 'TRAINING_PLANNED' THEN 2 ELSE 3 END,
                     ef.created_at DESC
        """
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]

    def schedule_exam_followup(
        self,
        followup_id: int,
        retake_date: str = "",
        training_title: str = "",
        training_date: str = "",
        admin_notes: str = "",
        decided_by: str = "",
    ) -> tuple:
        clean_retake = (retake_date or "").strip()
        clean_training = (training_title or "").strip()
        clean_tdate = (training_date or "").strip()
        clean_notes = (admin_notes or "").strip()

        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT ef.*, e.title as exam_title, e.technician_level as target_level,
                       u.name as tech_name, u.matricule as tech_mat
                FROM exam_followups ef
                JOIN exams e ON ef.exam_id = e.id
                JOIN users u ON ef.user_id = u.id
                WHERE ef.id = ?
                """,
                (int(followup_id),),
            )
            row = cur.fetchone()
            if not row:
                return False, "Suivi d'examen introuvable.", None
            rec = dict(row)

            if rec["rate_outcome"] == "TRAINING_REQUIRED":
                if not clean_training and not clean_retake:
                    return False, "Veuillez indiquer la formation requise et/ou la date du prochain examen.", None
                new_status = "TRAINING_PLANNED"
            else:
                if not clean_retake:
                    return False, "Veuillez choisir une date de repassage de l'examen.", None
                new_status = "SCHEDULED"

            cur.execute(
                """
                UPDATE exam_followups
                SET retake_date = ?,
                    training_title = ?,
                    training_date = ?,
                    admin_notes = ?,
                    decided_by = ?,
                    decided_at = CURRENT_TIMESTAMP,
                    status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (clean_retake, clean_training, clean_tdate, clean_notes, decided_by, new_status, int(followup_id)),
            )

            # If training was specified for <70% case, also record in technician_events
            if rec["rate_outcome"] == "TRAINING_REQUIRED" and clean_training:
                try:
                    cur.execute(
                        """
                        INSERT INTO technician_events (
                            user_id, matricule, event_category, title,
                            level_or_grade, issuer, event_date, notes, created_by
                        ) VALUES (?, ?, 'FORMATION', ?, ?, 'SEBN-TN Formation Planifiée', ?, ?, ?)
                        """,
                        (
                            rec["user_id"],
                            rec.get("tech_mat") or "",
                            clean_training,
                            rec.get("target_level") or "",
                            clean_tdate or datetime.date.today().isoformat(),
                            f"Suite à l'échec examen {rec['exam_title']} ({rec['percentage']}%). Repassage prévu: {clean_retake or 'À fixer'}. {clean_notes}".strip(),
                            decided_by,
                        ),
                    )
                except Exception as e:
                    logger.warning(f"Could not log planned formation event: {e}")

            conn.commit()
            rec.update({
                "retake_date": clean_retake,
                "training_title": clean_training,
                "training_date": clean_tdate,
                "admin_notes": clean_notes,
                "status": new_status,
            })
        return True, "Planification enregistrée avec succès.", rec

    @staticmethod
    def _add_months(base_date: datetime.date, months: int) -> datetime.date:
        total_m = (base_date.month - 1) + int(months)
        year = base_date.year + total_m // 12
        month = (total_m % 12) + 1
        max_day = calendar.monthrange(year, month)[1]
        return datetime.date(year, month, min(base_date.day, max_day))

    @staticmethod
    def _parse_date_only(raw_val) -> datetime.date:
        s = str(raw_val or "").strip()[:10]
        if not s:
            return None
        try:
            parts = [int(p) for p in s.split("-")]
            if len(parts) == 3:
                return datetime.date(parts[0], parts[1], parts[2])
        except Exception:
            pass
        return None

    def get_technician_exam_eligibility(self, as_of_date: datetime.date = None) -> list:
        """
        Calculates which active technicians are eligible (or due soon) for the next level exam
        based on configured month delays:
          0->1 (6m), 1->2 (6m), 2->3 (6m default), 3->4 (12m), 4->5 (24m).
        """
        today = as_of_date or datetime.date.today()
        policy = self.get_exam_policy()
        delay_map = {
            "Level 0": ("Level 1", int(policy.get("delay_0_to_1_months", 6))),
            "Level 1": ("Level 2", int(policy.get("delay_1_to_2_months", 6))),
            "Level 2": ("Level 3", int(policy.get("delay_2_to_3_months", 6))),
            "Level 3": ("Level 4", int(policy.get("delay_3_to_4_months", 12))),
            "Level 4": ("Level 5", int(policy.get("delay_4_to_5_months", 24))),
        }

        items = []
        with self._get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, name, matricule, shift, technician_level, hire_date, created_at, zone
                FROM users
                WHERE role = 'TECHNICIAN'
                  AND COALESCE(is_active, 1) = 1
                  AND COALESCE(employment_status, 'ACTIVE') != 'RESIGNED'
                ORDER BY name ASC
            """)
            techs = [dict(r) for r in cur.fetchall()]

            # Preload published exams mapped by normalized level
            cur.execute("SELECT id, title, technician_level, duration, number_of_questions FROM exams WHERE status = 'published'")
            exam_by_level = {}
            for er in cur.fetchall():
                nl = self.normalize_level(er["technician_level"])
                if nl not in exam_by_level:
                    exam_by_level[nl] = dict(er)

            for t in techs:
                cur_lvl = self.normalize_level(t.get("technician_level"))
                if cur_lvl not in delay_map:
                    continue  # Level 5 (max) reached
                next_lvl, req_months = delay_map[cur_lvl]
                uid = t["id"]

                since_dt = None
                since_source = "hire_date"
                if cur_lvl != "Level 0":
                    # Check level_change_log first
                    cur.execute(
                        """
                        SELECT changed_at FROM level_change_log
                        WHERE user_id = ? AND new_level = ?
                        ORDER BY changed_at DESC LIMIT 1
                        """,
                        (uid, cur_lvl),
                    )
                    log_r = cur.fetchone()
                    if log_r and log_r["changed_at"]:
                        since_dt = self._parse_date_only(log_r["changed_at"])
                        since_source = "level_change_log"

                    if since_dt is None:
                        cur.execute(
                            """
                            SELECT ea.submitted_at
                            FROM exam_attempts ea
                            JOIN exams e ON ea.exam_id = e.id
                            WHERE ea.user_id = ? AND ea.status = 'passed'
                            ORDER BY ea.submitted_at DESC LIMIT 1
                            """,
                            (uid,),
                        )
                        att_r = cur.fetchone()
                        if att_r and att_r["submitted_at"]:
                            since_dt = self._parse_date_only(att_r["submitted_at"])
                            since_source = "exam_passed"

                if since_dt is None:
                    since_dt = self._parse_date_only(t.get("hire_date"))
                    since_source = "hire_date"
                if since_dt is None:
                    since_dt = self._parse_date_only(t.get("created_at"))
                    since_source = "created_at"
                if since_dt is None:
                    continue

                due_dt = self._add_months(since_dt, req_months)
                days_remaining = (due_dt - today).days
                if days_remaining <= 0:
                    elig_status = "ELIGIBLE"
                elif days_remaining <= 30:
                    elig_status = "DUE_SOON"
                else:
                    elig_status = "WAIT"

                items.append({
                    "user_id": uid,
                    "name": t["name"],
                    "matricule": t.get("matricule") or "",
                    "shift": t.get("shift") or "A",
                    "zone": t.get("zone") or "",
                    "current_level": cur_lvl,
                    "current_description": self.LEVEL_DESCRIPTIONS.get(cur_lvl, ""),
                    "next_level": next_lvl,
                    "next_description": self.LEVEL_DESCRIPTIONS.get(next_lvl, ""),
                    "required_months": req_months,
                    "since_date": since_dt.isoformat(),
                    "since_date_fr": since_dt.strftime("%d/%m/%Y"),
                    "since_source": since_source,
                    "due_date": due_dt.isoformat(),
                    "due_date_fr": due_dt.strftime("%d/%m/%Y"),
                    "days_remaining": days_remaining,
                    "days_overdue": abs(days_remaining) if days_remaining <= 0 else 0,
                    "eligibility_status": elig_status,
                    "recommended_exam": exam_by_level.get(next_lvl),
                })

        # Sort eligible / overdue first, then due soon, then ascending due_date
        order_rank = {"ELIGIBLE": 0, "DUE_SOON": 1, "WAIT": 2}
        items.sort(key=lambda x: (order_rank.get(x["eligibility_status"], 9), x["due_date"], x["name"]))
        return items

    def sync_exam_notifications(self, ima_db) -> int:
        """
        Ensures deduplicated web_notifications exist for every technician currently ELIGIBLE
        for their next level exam (notifies both Admin/Owner and the technician themselves).
        Returns count of eligible alerts synced.
        """
        if not ima_db:
            return 0
        elig_items = self.get_technician_exam_eligibility()
        synced = 0
        for item in elig_items:
            if item["eligibility_status"] != "ELIGIBLE":
                continue
            uid = item["user_id"]
            cur_lvl = item["current_level"]
            next_lvl = item["next_level"]
            next_desc = item["next_description"]
            months = item["required_months"]
            delay_txt = f"{months // 12} an{'s' if months >= 24 else ''}" if months >= 12 and months % 12 == 0 else f"{months} mois"
            due_fr = item["due_date_fr"]

            # 1. Admin/Owner notification
            ima_db.create_web_notification(
                notif_type="EXAM_ELIGIBILITY",
                title=f"Examen Requis : {item['name']} ({next_lvl} — {next_desc})",
                message=(
                    f"{item['name']} ({item['matricule'] or 'Sans matricule'}) est au niveau {cur_lvl} "
                    f"et a atteint le délai requis de {delay_txt} (échéance {due_fr}). "
                    f"Il doit passer l'examen {next_lvl} ({next_desc})."
                ),
                severity="WARNING",
                link_url="/training/followups",
                created_by="Système Formation",
                target_role="ADMIN",
                dedup_key=f"ELIG_ADMIN_{uid}_{cur_lvl}_{next_lvl}",
            )

            # 2. Technician personal notification
            ima_db.create_web_notification(
                notif_type="EXAM_ELIGIBILITY",
                title=f"Épreuve {next_lvl} ({next_desc}) disponible",
                message=(
                    f"Votre délai de {delay_txt} au niveau {cur_lvl} est atteint (échéance {due_fr}). "
                    f"Vous devez passer l'examen {next_lvl} — {next_desc}."
                ),
                severity="INFO",
                link_url="/training/my-exams",
                created_by="Système Formation",
                target_user_id=uid,
                target_role="TECHNICIAN",
                dedup_key=f"ELIG_TECH_{uid}_{cur_lvl}_{next_lvl}",
            )
            synced += 1
        return synced


