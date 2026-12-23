#!/usr/bin/env python3
"""
server_bollette-v22.py
Come server_bollette-v21.py, con supporto CORS e preflight OPTIONS
per consentire chiamate da GitHub Pages verso /api/sync e /api/session.
"""

from datetime import datetime, timedelta
import email
from email.header import decode_header
import html as html_lib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import imaplib
import math
import os
import re
import unicodedata
import uuid
import webbrowser

try:
    import pypdf
except Exception:
    pypdf = None

try:
    from estrai_bollette_libero_v3 import (
        decode_mime_words,
        get_email_body,
        extract_bill_data,
    )
except Exception:
    def decode_mime_words(s):
        if not s:
            return ""
        parts = decode_header(s)
        out = []
        for data, enc in parts:
            if isinstance(data, bytes):
                out.append(data.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(str(data))
        return "".join(out)

    def get_email_body(msg):
        if msg.is_multipart():
            for part in msg.walk():
                ct = (part.get_content_type() or "").lower()
                disp = (part.get("Content-Disposition") or "").lower()
                if ct == "text/plain" and "attachment" not in disp:
                    payload = part.get_payload(decode=True)
                    if payload:
                        return payload.decode(
                            part.get_content_charset() or "utf-8", errors="replace"
                        )
            for part in msg.walk():
                ct = (part.get_content_type() or "").lower()
                disp = (part.get("Content-Disposition") or "").lower()
                if ct == "text/html" and "attachment" not in disp:
                    payload = part.get_payload(decode=True)
                    if payload:
                        txt = payload.decode(
                            part.get_content_charset() or "utf-8", errors="replace"
                        )
                        return re.sub(r"<[^>]+>", " ", txt)
            return ""
        payload = msg.get_payload(decode=True)
        if not payload:
            return ""
        return payload.decode(
            msg.get_content_charset() or "utf-8", errors="replace"
        )

    def extract_bill_data(subject, date_str, body):
        return {
            "oggetto": subject,
            "data_mail": date_str,
            "mese": "",
            "via": "",
            "tipo": "Luce",
            "periodo": "",
            "consumo": 0.0,
            "costo": 0.0,
        }

HTML_FILE = "dashboard-bollette-mobile-v46.html"
PORT = 8080
SESSION_ID = uuid.uuid4().hex[:12]
ALLOWED_ORIGIN = os.environ.get("BOLLETTE_ALLOWED_ORIGIN", "https://adriancia.github.io/Bollett")

DEFAULT_SUBJECT_KEYWORDS = [
    "La nuova Bolletta Web",
    "Bolletta Web Luce",
    "Bolletta Web Gas",
    "LUCE",
    "GAS",
]
EXCLUDED_SUBJECT_TOKENS = (
    "fibra",
    "ftth",
    "fttc",
    "adsl",
    "internet",
    "telefonia",
    "fisso",
    "mobile",
    "sim",
    "telepass",
)
ENEL_SENDERS = ("enel.com", "enelenergia.it", "enel.it")
ALLOWED_TYPES = {"Luce", "Gas"}
ALLOWED_VIA_VALUES = {"Mossotti", "Budua"}

ALLOWED_STREETS = {
    "Mossotti": [
        re.compile(r"MOSSOTTI\s+OTTAVIANO\s+FABR\.?\s*,?\s*2", re.I),
        re.compile(r"mossott[a-z0-9]*", re.I),
        re.compile(r"ottaviano\s+fabr[a-z]*", re.I),
        re.compile(r"via\s*mossotti", re.I),
    ],
    "Budua": [
        re.compile(r"BUDUA\s*,?\s*6", re.I),
        re.compile(r"\bbudua\b", re.I),
    ],
}

IT_MONTHS = {
    "gennaio": "01", "febbraio": "02", "marzo": "03", "aprile": "04",
    "maggio": "05", "giugno": "06", "luglio": "07", "agosto": "08",
    "settembre": "09", "ottobre": "10", "novembre": "11", "dicembre": "12",
}
MONTH_NAMES_BY_NUM = {v: k for k, v in IT_MONTHS.items()}

MONTH_MAP_IT = {
    "gen": "01", "gennaio": "01",
    "feb": "02", "febbraio": "02",
    "mar": "03", "marzo": "03",
    "apr": "04", "aprile": "04",
    "mag": "05", "maggio": "05",
    "giu": "06", "giugno": "06",
    "lug": "07", "luglio": "07",
    "ago": "08", "agosto": "08",
    "set": "09", "sett": "09", "settembre": "09",
    "ott": "10", "ottobre": "10",
    "nov": "11", "novembre": "11",
    "dic": "12", "dicembre": "12",
}
MONTH_NAME_BY_NUM = {
    "01": "gennaio", "02": "febbraio", "03": "marzo", "04": "aprile",
    "05": "maggio", "06": "giugno", "07": "luglio", "08": "agosto",
    "09": "settembre", "10": "ottobre", "11": "novembre", "12": "dicembre",
}

MONTH_RX = (
    r"(?:gennaio|febbraio|marzo|aprile|maggio|giugno|"
    r"luglio|agosto|settembre|ottobre|novembre|dicembre|"
    r"gen\.?|feb\.?|mar\.?|apr\.?|mag\.?|giu\.?|"
    r"lug\.?|ago\.?|sett?\.?|ott\.?|nov\.?|dic\.?)"
)

SUPPLY_CODE_MAP = (
    ("05260200165320", "Budua", "Gas"),
    ("IT012E00834747", "Budua", "Luce"),
    ("IT012E00264469", "Mossotti", "Luce"),
)

PERIODO_REF_PHRASE_RX = re.compile(
    r"periodo\s*(?:di|/|-)?\s*riferimento|periodo\s+di\s+fatturazione|competenza",
    re.I,
)

EXCLUDED_FOLDER_RX = re.compile(
    r"(?:^|[./])(trash|cestino|deleted|bin|junk|spam|drafts|bozze)(?:$|[./])",
    re.I,
)


def clean_text(value):
    s = html_lib.unescape(str(value or ""))
    s = s.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", s).strip()


def normalize_text(value):
    text = unicodedata.normalize("NFD", clean_text(value))
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = re.sub(r"[^a-zA-Z0-9\s]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def is_excluded_subject(subject):
    norm_subj = normalize_text(subject)
    if not norm_subj:
        return True
    words = set(norm_subj.split())
    return any(tok in words or re.search(rf"\b{re.escape(tok)}", norm_subj) for tok in EXCLUDED_SUBJECT_TOKENS)


def match_subject_partial(subject, keywords=None):
    norm_subj = normalize_text(subject)
    if not norm_subj or is_excluded_subject(subject):
        return False
    words = set(norm_subj.split())
    if "bolletta web" in norm_subj or "nuova bolletta" in norm_subj:
        return True
    for kw in (keywords or []):
        nk = normalize_text(kw)
        if not nk:
            continue
        kw_tokens = nk.split()
        if len(kw_tokens) == 1:
            if kw_tokens[0] in words:
                return True
        elif nk in norm_subj:
            return True
    return False


def is_enel_sender(sender):
    low = (sender or "").lower()
    return any(dom in low for dom in ENEL_SENDERS)


def sanitize_via_text(value):
    s = re.sub(r"\s+", " ", clean_text(value))
    s = re.split(r"\bInformativa\s+privac[iy]?\b", s, maxsplit=1, flags=re.I)[0]
    return s.strip(" .,-")


def match_supply_code(text):
    compact = re.sub(r"[^A-Z0-9]", "", str(text or "").upper())
    if not compact:
        return None
    for code, via, tipo in SUPPLY_CODE_MAP:
        if code in compact:
            return {"code": code, "via": via, "tipo": tipo}
    return None


def extract_via(text, mossotti_codes=None, budua_codes=None):
    hit = match_supply_code(text)
    if hit and hit["via"] in ALLOWED_VIA_VALUES:
        return hit["via"]
    norm = sanitize_via_text(text or "")
    compact = re.sub(r"[^A-Z0-9]", "", norm.upper())
    for code in (mossotti_codes or []):
        c = re.sub(r"[^A-Z0-9]", "", str(code).upper())
        if c and c in compact:
            return "Mossotti"
    for code in (budua_codes or []):
        c = re.sub(r"[^A-Z0-9]", "", str(code).upper())
        if c and c in compact:
            return "Budua"
    for label, patterns in ALLOWED_STREETS.items():
        if label in ALLOWED_VIA_VALUES and any(rx.search(norm) for rx in patterns):
            return label
    return ""


def parse_it_num(raw):
    if not raw:
        return 0.0
    cleaned = str(raw).strip().replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_costo_value(value):
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else 0.0
    s = str(value).strip()
    if not s:
        return 0.0
    s = re.sub(r"(?:€|eur|euro)", "", s, flags=re.I).strip()
    if "," in s:
        num = parse_it_num(s)
    else:
        try:
            num = float(s)
        except ValueError:
            num = parse_it_num(s)
    return num if math.isfinite(num) else 0.0


def has_nonzero_costo(record):
    costo = parse_costo_value((record or {}).get("costo"))
    return abs(costo) > 1e-9 and costo > 0.0


def is_valid_periodo(value):
    s = clean_text(value)
    return bool(s) and s.lower() not in ("-", "--", "n/d", "nd", "none", "null", "nan")


def _normalize_month_token(tok):
    key = re.sub(r"[^a-zàèéìòóù]", "", str(tok or "").lower())
    num = MONTH_MAP_IT.get(key)
    return MONTH_NAME_BY_NUM.get(num, key) if num else ""


def _periodo_ref_windows(text):
    norm = clean_text(text)
    if not norm:
        return []
    windows = []
    for m_lbl in PERIODO_REF_PHRASE_RX.finditer(norm):
        w = norm[m_lbl.start(): m_lbl.end() + 420].lower()
        if w not in windows:
            windows.append(w)
    low = norm.lower()
    if low not in windows:
        windows.append(low)
    return windows


def _date_range_to_luce_periodo(text):
    m = re.search(
        r"\b(?:dal\s+)?(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\s*(?:al|a|-|–|—|fino\s+al)\s*(?:il\s+)?(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b",
        text,
        re.I,
    )
    if not m:
        return ""
    m1 = MONTH_NAME_BY_NUM.get(f"{int(m.group(2)):02d}")
    m2 = MONTH_NAME_BY_NUM.get(f"{int(m.group(5)):02d}")
    if not m1 or not m2:
        return ""
    return f"{m1} {m.group(3)} - {m2} {m.group(6)}"


def _date_range_to_gas_periodo(text):
    m = re.search(
        r"\b(?:dal\s+)?(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\s*(?:al|a|-|–|—|fino\s+al)\s*(?:il\s+)?(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b",
        text,
        re.I,
    )
    if not m:
        return ""
    m2 = MONTH_NAME_BY_NUM.get(f"{int(m.group(5)):02d}")
    return f"{m2} {m.group(6)}" if m2 else ""


def extract_gas_periodo(text, mese_hint="", date_str=""):
    windows = _periodo_ref_windows(text)
    rx_pair = re.compile(
        r"\b(" + MONTH_RX + r")\s*(20\d{2})?\s*(?:[-–—/]|al|a)\s*(" + MONTH_RX + r")\s+(20\d{2})\b",
        re.I,
    )
    rx_single = re.compile(r"\b(" + MONTH_RX + r")\s+(20\d{2})\b", re.I)

    for norm in windows:
        m_pair = rx_pair.search(norm)
        if m_pair is not None:
            m2 = _normalize_month_token(m_pair.group(3))
            if m2:
                return f"{m2} {m_pair.group(4)}"
        m_single = rx_single.search(norm)
        if m_single is not None:
            m1 = _normalize_month_token(m_single.group(1))
            if m1:
                return f"{m1} {m_single.group(2)}"
        dr = _date_range_to_gas_periodo(norm)
        if dr:
            return dr
    return ""


def extract_luce_periodo(text):
    windows = _periodo_ref_windows(text)
    rx_full = re.compile(
        r"\b(" + MONTH_RX + r")\s+(20\d{2})\s*(?:[-–—/]|al|a)\s*(" + MONTH_RX + r")\s+(20\d{2})\b",
        re.I,
    )
    rx_short = re.compile(
        r"\b(" + MONTH_RX + r")\s*(?:[-–—/]|al|a)\s*(" + MONTH_RX + r")\s+(20\d{2})\b",
        re.I,
    )
    for norm in windows:
        m_full = rx_full.search(norm)
        if m_full is not None:
            m1 = _normalize_month_token(m_full.group(1))
            m2 = _normalize_month_token(m_full.group(3))
            if m1 and m2:
                return f"{m1} {m_full.group(2)} - {m2} {m_full.group(4)}"
        m_short = rx_short.search(norm)
        if m_short is not None:
            m1 = _normalize_month_token(m_short.group(1))
            m2 = _normalize_month_token(m_short.group(2))
            if m1 and m2:
                year = m_short.group(3)
                return f"{m1} {year} - {m2} {year}"
        dr = _date_range_to_luce_periodo(norm)
        if dr:
            return dr
    return ""


def extract_periodo_from_text(text, tipo="Luce", mese_hint="", date_str=""):
    if str(tipo or "").strip().lower() == "gas":
        return extract_gas_periodo(text, mese_hint=mese_hint, date_str=date_str)
    return extract_luce_periodo(text)


def _month_to_num(tok):
    key = re.sub(r"[^a-zàèéìòóù]", "", str(tok or "").lower())
    return MONTH_MAP_IT.get(key) or IT_MONTHS.get(key) or ""


def extract_mese_from_periodo_or_date(periodo, date_str):
    p = clean_text(periodo).lower()
    if p:
        m_end = re.search(r"[-–—/]\s*(" + MONTH_RX + r")\s+(20\d{2})", p, re.I)
        if m_end is not None:
            num = _month_to_num(m_end.group(1))
            if num:
                return m_end.group(2) + "-" + num
        m_single = re.search(r"\b(" + MONTH_RX + r")\s+(20\d{2})\b", p, re.I)
        if m_single is not None:
            num = _month_to_num(m_single.group(1))
            if num:
                return m_single.group(2) + "-" + num
        m_num = re.search(r"(\d{1,2})[./\-](\d{1,2})[./\-](20\d{2})", p)
        if m_num is not None:
            return m_num.group(3) + "-" + f"{int(m_num.group(2)):02d}"

    m_dt = re.search(r"(\d{1,2})[./\-](\d{1,2})[./\-](20\d{2})", date_str or "")
    if m_dt is not None:
        return m_dt.group(3) + "-" + f"{int(m_dt.group(2)):02d}"
    return ""


def fallback_parse_bill(subject, date_str, text):
    blob = clean_text(subject + "\n" + text)
    low = normalize_text(blob)
    if any(tok in low for tok in ("internet", "fibra", "adsl", "ftth")):
        tipo = "Internet"
    elif "gas" in low or "smc" in low or "pdr" in low:
        tipo = "Gas"
    else:
        tipo = "Luce"

    consumo = 0.0
    m_cons = (
        re.search(r"quanto\s+ho\s+consumato\??\s*(\d{1,4}(?:\.\d{3})*(?:,\d{1,2})?)", blob, re.I)
        or re.search(r"(\d{1,4}(?:\.\d{3})*(?:,\d{1,2})?)\s*(?:kwh|smc)", blob, re.I)
    )
    if m_cons is not None:
        consumo = parse_it_num(m_cons.group(1))

    costo = 0.0
    m_cost = (
        re.search(r"totale\s+bolletta\s*[:\-]?\s*(?:€|eur)?\s*(\d{1,3}(?:\.\d{3})*,\d{2})", blob, re.I)
        or re.search(r"(\d{1,3}(?:\.\d{3})*,\d{2})\s*(?:€|eur)", blob, re.I)
    )
    if m_cost is not None:
        costo = parse_it_num(m_cost.group(1))

    periodo = extract_periodo_from_text(blob, tipo=tipo, date_str=date_str)
    mese = extract_mese_from_periodo_or_date(periodo, date_str)

    return {
        "oggetto": subject,
        "data_mail": date_str,
        "mese": mese,
        "via": extract_via(blob),
        "tipo": tipo,
        "periodo": periodo,
        "consumo": consumo,
        "costo": costo,
    }


def extract_pdf_texts(msg):
    if pypdf is None or not msg.is_multipart():
        return []
    texts = []
    for part in msg.walk():
        ct = (part.get_content_type() or "").lower()
        fn = (part.get_filename() or "").lower()
        if ct == "application/pdf" or fn.endswith(".pdf"):
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            try:
                reader = pypdf.PdfReader(io.BytesIO(payload))
                joined = "\n".join((p.extract_text() or "") for p in reader.pages).strip()
                if joined:
                    texts.append((fn or "allegato.pdf", joined))
            except Exception:
                continue
    return texts


def _normalize_folder_name(name):
    return re.sub(r"/+", "/", str(name or "").strip()).strip("/")


def _list_folders(mail, search_all_folders=False, exclude_trash=True, target_folders=None):
    if target_folders:
        clean_targets = []
        for tf in target_folders:
            s = str(tf or "").strip()
            if not s:
                continue
            if exclude_trash and EXCLUDED_FOLDER_RX.search(s):
                continue
            if s not in clean_targets:
                clean_targets.append(s)
        return clean_targets or ["INBOX"]
    if not search_all_folders:
        return ["INBOX"]
    st, box_data = mail.list()
    if st != "OK" or not box_data:
        return ["INBOX"]
    folders = ["INBOX"]
    for raw in box_data:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        if exclude_trash and ("\\Trash" in line or "\\Junk" in line):
            continue
        m = re.search(r'\s+"([^"]+)"\s*$', line)
        name = m.group(1) if m else line.split()[-1].strip('"')
        if name and name.upper() != "INBOX" and name not in folders:
            if exclude_trash and EXCLUDED_FOLDER_RX.search(name):
                continue
            folders.append(name)
    return folders


def fetch_bills(
    imap_server,
    imap_port,
    user_email,
    password,
    subject_keywords=None,
    since_date=None,
    parse_pdf_attachments=True,
    search_all_folders=False,
    exclude_trash=True,
    target_folders=None,
    max_messages=0,
    mossotti_codes=None,
    budua_codes=None,
    strict_via_filter=True,
):
    keywords = [
        k.strip()
        for k in (subject_keywords or DEFAULT_SUBJECT_KEYWORDS)
        if k and str(k).strip()
    ] or DEFAULT_SUBJECT_KEYWORDS

    mail = imaplib.IMAP4_SSL(imap_server, int(imap_port))
    mail.login(user_email, password)

    folders = _list_folders(
        mail,
        search_all_folders=search_all_folders,
        exclude_trash=exclude_trash,
        target_folders=target_folders,
    )
    records = []
    seen_uids = set()
    seen_msg_ids = set()

    for folder in folders:
        candidates = [folder]
        norm_f = _normalize_folder_name(folder)
        if norm_f and norm_f not in candidates:
            candidates.append(norm_f)
        if norm_f.startswith("Telepass/"):
            dot_f = "INBOX." + norm_f.replace("/", ".")
            if dot_f not in candidates:
                candidates.append(dot_f)
        selected_folder = None
        for cand in candidates:
            quoted = '"' + cand + '"' if (" " in cand or "/" in cand) else cand
            st_sel, _ = mail.select(quoted, readonly=True)
            if st_sel == "OK":
                selected_folder = cand
                break
        if not selected_folder:
            continue
        folder = selected_folder

        if since_date:
            status, search_data = mail.uid("SEARCH", None, "SINCE", since_date)
            if status != "OK" or not search_data or not search_data[0]:
                status, search_data = mail.uid("SEARCH", None, "ALL")
        else:
            status, search_data = mail.uid("SEARCH", None, "ALL")
        if status != "OK" or not search_data or not search_data[0]:
            continue

        uids = search_data[0].split()
        if max_messages and int(max_messages) > 0:
            uids = uids[-int(max_messages):]

        for uid_bytes in uids:
            uid = uid_bytes.decode("ascii", errors="ignore")
            dedup_key = folder + ":" + uid
            if dedup_key in seen_uids:
                continue

            st_h, h_data = mail.uid(
                "FETCH", uid_bytes, "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE FROM)])"
            )
            if st_h != "OK" or not h_data or not h_data[0]:
                continue
            raw_hdr = h_data[0][1] if isinstance(h_data[0], tuple) else b""
            hdr = email.message_from_bytes(raw_hdr)
            subj = decode_mime_words(hdr.get("Subject", ""))
            sender = decode_mime_words(hdr.get("From", ""))

            if is_excluded_subject(subj):
                continue

            if not (is_enel_sender(sender) and match_subject_partial(subj, keywords)) and not match_subject_partial(subj, keywords):
                continue

            st_m, msg_data = mail.uid("FETCH", uid_bytes, "(RFC822)")
            if st_m != "OK" or not msg_data or not msg_data[0]:
                continue
            raw_msg = msg_data[0][1] if isinstance(msg_data[0], tuple) else b""
            msg = email.message_from_bytes(raw_msg)

            body = clean_text(get_email_body(msg))
            pdf_parts = extract_pdf_texts(msg) if parse_pdf_attachments else []
            pdf_text = "\n\n".join("[PDF: " + name + "]\n" + txt for name, txt in pdf_parts)
            combined_text = (body + "\n\n" + pdf_text).strip() if pdf_text else body

            if is_excluded_subject(subj + " " + body[:180]):
                continue

            date_hdr = msg.get("Date", "")
            rec = extract_bill_data(subj, date_hdr, combined_text)
            if not isinstance(rec, dict):
                rec = {}
            fb = fallback_parse_bill(subj, date_hdr, combined_text)
            if not fb.get("via"):
                fb["via"] = extract_via(combined_text, mossotti_codes=mossotti_codes, budua_codes=budua_codes)

            for k, v in fb.items():
                cur_val = rec.get(k)
                if k == "periodo":
                    if not is_valid_periodo(cur_val) and is_valid_periodo(v):
                        rec[k] = v
                elif not cur_val:
                    rec[k] = v

            rec["costo"] = parse_costo_value(rec.get("costo"))
            if not has_nonzero_costo(rec):
                continue

            msg_id = (msg.get("Message-ID") or "").strip().lower()
            if msg_id and msg_id in seen_msg_ids:
                continue

            supply_hit = match_supply_code(subj + "\n" + combined_text)
            if supply_hit:
                rec["via"] = supply_hit["via"]
                rec["tipo"] = supply_hit["tipo"]
                rec["codice_fornitura"] = supply_hit["code"]
            else:
                via_cand = extract_via(rec.get("via"), mossotti_codes, budua_codes)
                if not via_cand:
                    via_cand = extract_via(subj + "\n" + sender + "\n" + combined_text, mossotti_codes, budua_codes)
                rec["via"] = via_cand if via_cand in ALLOWED_VIA_VALUES else ""

            if strict_via_filter and rec["via"] not in ALLOWED_VIA_VALUES:
                continue

            low_subj = normalize_text(subj)
            if "bolletta web gas" in low_subj:
                rec["tipo"] = "Gas"
            elif "bolletta web luce" in low_subj:
                rec["tipo"] = "Luce"
            elif rec.get("tipo") not in ALLOWED_TYPES:
                rec["tipo"] = "Luce"

            if rec["tipo"] not in ALLOWED_TYPES:
                continue

            tipo_norm = str(rec.get("tipo", "")).strip().lower()
            src_periodo = subj + "\n" + body + "\n" + pdf_text
            if tipo_norm == "gas":
                p_gas = extract_gas_periodo(body, date_str=date_hdr) or extract_gas_periodo(src_periodo, date_str=date_hdr)
                if not p_gas and re.fullmatch(r"(?i)(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+20\d{2}", clean_text(rec.get("periodo", ""))):
                    p_gas = clean_text(rec.get("periodo", "")).lower()
                rec["periodo"] = p_gas
            else:
                p_luce = extract_luce_periodo(body) or extract_luce_periodo(src_periodo)
                if not p_luce and re.fullmatch(r"(?i)(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+20\d{2}\s*-\s*(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+20\d{2}", clean_text(rec.get("periodo", ""))):
                    p_luce = re.sub(r"\s+", " ", clean_text(rec.get("periodo", ""))).lower()
                rec["periodo"] = p_luce

            if not rec.get("mese"):
                rec["mese"] = extract_mese_from_periodo_or_date(rec.get("periodo", ""), date_hdr)

            rec["uid"] = uid
            rec["cartella"] = folder
            rec["from"] = sender
            rec["subject"] = subj
            rec["pdf_count"] = len(pdf_parts)
            rec["pdfText"] = pdf_text
            records.append(rec)
            seen_uids.add(dedup_key)
            if msg_id:
                seen_msg_ids.add(msg_id)

    try:
        mail.logout()
    except Exception:
        pass

    records.sort(key=lambda r: (r.get("mese", ""), r.get("via", ""), r.get("tipo", "")))
    return records


class Handler(BaseHTTPRequestHandler):
    def _set_cors_headers(self):
        origin = self.headers.get("Origin") or ""
        if ALLOWED_ORIGIN == "*":
            self.send_header("Access-Control-Allow-Origin", "*")
        elif origin == ALLOWED_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._set_cors_headers()
        self.end_headers()

    def do_GET(self):
        if self.path == "/api/session":
            self._send_json(200, {"ok": True, "sessionId": SESSION_ID})
            return
        if self.path in ("/", "/index.html"):
            if not os.path.exists(HTML_FILE):
                self._send_text(404, "File " + HTML_FILE + " non trovato.")
                return
            with open(HTML_FILE, "rb") as f:
                body = f.read()
            self.send_response(200)
            self._set_cors_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._send_text(404, "Non trovato")

    def do_POST(self):
        if self.path == "/api/sync":
            length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw_body or "{}")
            try:
                raw_kw = payload.get("subjectKeywords")
                if isinstance(raw_kw, str):
                    keywords = [x.strip() for x in raw_kw.split(",") if x.strip()]
                elif isinstance(raw_kw, list):
                    keywords = [str(x).strip() for x in raw_kw if str(x).strip()]
                else:
                    keywords = DEFAULT_SUBJECT_KEYWORDS

                extra_filters = payload.get("subjectFilters") or []
                if isinstance(extra_filters, list):
                    for ef in extra_filters:
                        if ef and str(ef).strip() not in keywords:
                            keywords.append(str(ef).strip())

                records = fetch_bills(
                    payload.get("imapServer", "imapmail.libero.it"),
                    payload.get("imapPort", 993),
                    payload["mailUser"],
                    payload["mailPass"],
                    subject_keywords=keywords,
                    since_date=payload.get("sinceDate") or None,
                    parse_pdf_attachments=bool(payload.get("parsePdfAttachments", True)),
                    search_all_folders=bool(payload.get("searchAllFolders", False)),
                    exclude_trash=bool(payload.get("excludeTrash", True)),
                    target_folders=payload.get("targetFolders") or None,
                    max_messages=int(payload.get("maxMessages") or 0),
                    mossotti_codes=payload.get("mossottiCodes") or [],
                    budua_codes=payload.get("budua_codes") or payload.get("buduaCodes") or [],
                    strict_via_filter=bool(payload.get("strictViaFilter", True)),
                )
                self._send_json(200, {
                    "ok": True,
                    "records": records,
                    "sessionId": SESSION_ID,
                    "clearOnRestart": True,
                })
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
        else:
            self._send_json(404, {"ok": False, "error": "Endpoint non trovato"})

    def _send_text(self, code, msg):
        body = str(msg).encode("utf-8")
        self.send_response(code)
        self._set_cors_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._set_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[Server]", fmt % args)


if __name__ == "__main__":
    url = f"http://localhost:{PORT}"
    print(f"Dashboard ({HTML_FILE}) attiva su {url} (Ctrl+C per chiudere)")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
