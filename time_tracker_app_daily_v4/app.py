# app.py
# -*- coding: utf-8 -*-
import os
import io
import time
import smtplib
import sqlite3
import datetime as dt
from email.message import EmailMessage
from contextlib import contextmanager

import bcrypt
import pandas as pd
import streamlit as st

# ----------------------------------------------------
# Grundkonfiguration
# ----------------------------------------------------
DB_PATH = os.path.join("data", "time_tracker.db")
os.makedirs("data", exist_ok=True)

def _rerun():
    try:
        st.rerun()
    except Exception:
        st.experimental_rerun()

# ----------------------------------------------------
# DB-Hilfsfunktionen
# ----------------------------------------------------
@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.commit()
        conn.close()

def init_db():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT,
                vorname TEXT,
                nachname TEXT,
                stundensatz REAL DEFAULT 0,
                limit_taeglicher_stunden REAL,
                limit_monat REAL,
                ueberstunden REAL DEFAULT 0,
                is_admin INTEGER DEFAULT 0,
                password_hash TEXT
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS time_entry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                datum TEXT NOT NULL,
                uhrzeit TEXT NOT NULL,
                aktion TEXT NOT NULL CHECK (aktion IN ('start','pause','resume','stop')),
                timestamp_seconds INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_time_user_ts ON time_entry(user_id, timestamp_seconds);")
        cur.execute("SELECT COUNT(*) AS c FROM users;")
        if cur.fetchone()["c"] == 0:
            cur.execute(
                "INSERT INTO users (username,email,vorname,nachname,is_admin) VALUES (?,?,?,?,?)",
                ("admin","admin@example.com","Admin","User",1)
            )
            cur.execute(
                "INSERT INTO users (username,email,vorname,nachname,stundensatz,limit_taeglicher_stunden,limit_monat,ueberstunden) VALUES (?,?,?,?,?,?,?,?)",
                ("leon","leon@example.com","Leon","Wellmeier",0,8,160,0)
            )

def create_user(username, email=None, vorname=None, nachname=None,
                stundensatz=0.0, limit_t=None, limit_m=None, ueberstunden=0.0, is_admin=False):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO users (username, email, vorname, nachname, stundensatz,
                               limit_taeglicher_stunden, limit_monat, ueberstunden, is_admin)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (username, email, vorname, nachname, float(stundensatz or 0.0),
             limit_t, limit_m, float(ueberstunden or 0.0), int(bool(is_admin)))
        )

def set_password(user_id:int, plain:str):
    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(plain.encode('utf-8'), salt)
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (pw_hash, user_id))

def verify_password(pw_hash, plain:str)->bool:
    if not pw_hash:
        return False
    if isinstance(pw_hash, str):
        pw_hash = pw_hash.encode('utf-8')
    try:
        return bcrypt.checkpw(plain.encode('utf-8'), pw_hash)
    except Exception:
        return False

def get_users_df():
    with get_conn() as conn:
        return pd.read_sql_query("SELECT * FROM users ORDER BY username", conn)

def get_user_by_username(username:str):
    with get_conn() as conn:
        return conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()

def insert_event(user_id:int, aktion:str, ts:int|None=None):
    ts = ts or int(time.time())
    d = dt.datetime.fromtimestamp(ts)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO time_entry (user_id,datum,uhrzeit,aktion,timestamp_seconds) VALUES (?,?,?,?,?)",
            (user_id, d.strftime('%Y-%m-%d'), d.strftime('%H:%M:%S'), aktion, ts)
        )

def get_events(user_id:int, start_ts:int|None=None, end_ts:int|None=None)->pd.DataFrame:
    q = "SELECT * FROM time_entry WHERE user_id=?"
    params=[user_id]
    if start_ts is not None:
        q += " AND timestamp_seconds >= ?"; params.append(start_ts)
    if end_ts is not None:
        q += " AND timestamp_seconds <= ?"; params.append(end_ts)
    q += " ORDER BY timestamp_seconds ASC"
    with get_conn() as conn:
        return pd.read_sql_query(q, conn, params=params)

# ----------------------------------------------------
# Zeitberechnung (Tag/Monat)
# ----------------------------------------------------

def seconds_to_hhmm(seconds:int)->str:
    hours = seconds//3600
    minutes = (seconds%3600)//60
    return f"{hours:02d}:{minutes:02d}"

def day_bounds(date:dt.date)->tuple[int,int]:
    start = int(dt.datetime.combine(date, dt.time.min).timestamp())
    end   = int(dt.datetime.combine(date, dt.time.max).timestamp())
    return start, end

def month_bounds(year:int, month:int)->tuple[int,int]:
    first = dt.date(year, month, 1)
    nxt = dt.date(year+1,1,1) if month==12 else dt.date(year, month+1,1)
    start = int(dt.datetime.combine(first, dt.time.min).timestamp())
    end   = int((dt.datetime.combine(nxt, dt.time.min) - dt.timedelta(seconds=1)).timestamp())
    return start, end

def compute_work_seconds_from_events(df:pd.DataFrame)->int:
    if df.empty:
        return 0
    total=0
    open_start=None
    for _,row in df.sort_values('timestamp_seconds').iterrows():
        a=row['aktion']; ts=int(row['timestamp_seconds'])
        if a in ('start','resume'):
            open_start=ts
        elif a in ('pause','stop'):
            if open_start is not None:
                total += max(0, ts-open_start)
                open_start=None
    if open_start is not None:
        total += max(0, int(time.time())-open_start)
    return total

def summarize_day(user_row, date:dt.date)->dict:
    """Kennzahlen je Tag: start, end, work_secs, pause_secs, overtime_secs."""
    s,e = day_bounds(date)
    df = get_events(int(user_row['id']), s, e)
    state='idle'
    last_run_start=None
    last_pause_start=None
    work_secs=0
    pause_secs=0
    day_start_ts=None
    last_ts=None
    for _,r in df.sort_values('timestamp_seconds').iterrows():
        ts=int(r['timestamp_seconds']); a=r['aktion']
        if a in ('start','resume'):
            if day_start_ts is None:
                day_start_ts=ts
            if state=='paused' and last_pause_start is not None:
                pause_secs += max(0, ts-last_pause_start)
                last_pause_start=None
            if state!='running':
                last_run_start=ts
            state='running'
        elif a=='pause':
            if state=='running' and last_run_start is not None:
                work_secs += max(0, ts-last_run_start)
                last_run_start=None
            last_pause_start=ts
            state='paused'
        elif a=='stop':
            if state=='running' and last_run_start is not None:
                work_secs += max(0, ts-last_run_start)
                last_run_start=None
            if state=='paused' and last_pause_start is not None:
                pause_secs += max(0, ts-last_pause_start)
                last_pause_start=None
            state='idle'
        last_ts=ts
    end_ref = int(time.time()) if date==dt.date.today() else e
    if state=='running' and last_run_start is not None:
        work_secs += max(0, end_ref-last_run_start)
        last_ts = end_ref
    if state=='paused' and last_pause_start is not None:
        pause_secs += max(0, end_ref-last_pause_start)
        last_ts = end_ref

    # Abgeleitete Pausenzeit: Gesamtspanne minus Arbeitszeit
    if day_start_ts and last_ts:
        total_span = max(0, int(last_ts - day_start_ts))
        inferred_pause = max(0, total_span - work_secs)
        if inferred_pause > pause_secs:
            pause_secs = inferred_pause

    start_time = dt.datetime.fromtimestamp(day_start_ts).strftime('%H:%M') if day_start_ts else ''
    end_time   = dt.datetime.fromtimestamp(last_ts).strftime('%H:%M') if last_ts else ''

    limit_t = user_row['limit_taeglicher_stunden']
    overtime_secs = None
    if limit_t is not None:
        overtime_secs = int(work_secs - float(limit_t)*3600)

    return {
        'date': date.strftime('%Y-%m-%d'),
        'weekday': date.strftime('%a'),
        'start_time': start_time,
        'end_time': end_time,
        'work_secs': int(work_secs),
        'pause_secs': int(pause_secs),
        'overtime_secs': int(overtime_secs) if overtime_secs is not None else None
    }

def daily_overview_month(year:int, month:int, user_ids:list[int]|None=None)->pd.DataFrame:
    users = get_users_df()
    if user_ids:
        users = users[users['id'].isin(user_ids)].copy()
    first_day = dt.date(year, month, 1)
    nxt = dt.date(year+1,1,1) if month==12 else dt.date(year, month+1, 1)
    days = [(first_day + dt.timedelta(days=i)) for i in range((nxt-first_day).days)]

    rows=[]
    for _,u in users.iterrows():
        for d in days:
            m = summarize_day(u, d)
            if m['start_time']:
                rows.append({
                    'username': u['username'],
                    'name': f"{u['vorname'] or ''} {u['nachname'] or ''}".strip(),
                    'date': m['date'],
                    'weekday': m['weekday'],
                    'start': m['start_time'],
                    'ende': m['end_time'],
                    'gearbeitet_h': round(m['work_secs']/3600.0, 2),
                    'pause_h': round((m['pause_secs'] or 0)/3600.0, 2),
                    'ueberstunden_h': round((m['overtime_secs']/3600.0) if m['overtime_secs'] is not None else 0.0, 2)
                })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return df.sort_values(['name','date']).reset_index(drop=True)

# ----------------------------------------------------
# Exporte & Mail
# ----------------------------------------------------

def export_bytes(df: pd.DataFrame, kind: str = 'csv', sheet_name: str='Tagesübersicht')->bytes:
    if kind=='csv':
        return df.to_csv(index=False, sep=';').encode('utf-8')
    if kind=='xlsx':
        import openpyxl
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name=sheet_name)
        return buf.getvalue()
    raise ValueError('Unbekanntes Exportformat')

def send_email_with_attachment(subject:str, body:str, to_addrs:list[str],
                               file_bytes:bytes, filename:str)->tuple[bool,str]:
    smtp = st.secrets.get('smtp', None)
    if not smtp:
        return False, 'SMTP-Konfiguration fehlt in .streamlit/secrets.toml (Abschnitt [smtp]).'
    host = smtp.get('host'); port = int(smtp.get('port', 587))
    user = smtp.get('user'); password = smtp.get('password')
    starttls = bool(smtp.get('starttls', True))
    from_addr = smtp.get('from', user)
    if not (host and port and user and password and from_addr):
        return False, 'SMTP host/port/user/password/from sind unvollständig.'

    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = from_addr
    msg['To'] = ', '.join(to_addrs)
    msg.set_content(body or '')
    msg.add_attachment(file_bytes, maintype='application', subtype='octet-stream', filename=filename)

    try:
        with smtplib.SMTP(host, port, timeout=30) as server:
            if starttls:
                server.starttls()
            server.login(user, password)
            server.send_message(msg)
        return True, 'E-Mail versendet.'
    except Exception as e:
        return False, f'Fehler beim Senden: {e}'

# ----------------------------------------------------
# UI-Komponenten
# ----------------------------------------------------

def warn_limits(u_row, secs_day:int, secs_month:int):
    lt = u_row['limit_taeglicher_stunden']
    if lt is not None and secs_day/3600.0 > float(lt):
        st.warning(f"⚠️ Tageslimit überschritten: {seconds_to_hhmm(secs_day)} / {float(lt):.2f} h")
    lm = u_row['limit_monat']
    if lm is not None and secs_month/3600.0 > float(lm):
        st.warning(f"⚠️ Monatslimit überschritten: {secs_month/3600.0:.2f} h / {float(lm):.2f} h")

def current_state(user_id:int)->str:
    df = get_events(user_id)
    if df.empty: return 'idle'
    last = df.iloc[-1]['aktion']
    if last in ('start','resume'): return 'running'
    if last=='pause': return 'paused'
    return 'idle'

def login_ui(users_df:pd.DataFrame):
    st.sidebar.subheader('Anmeldung')
    mode = st.sidebar.radio('Login‑Modus', ['Auswahl (Demo)','Benutzer/Passwort','Admin-PIN'])
    if mode=='Auswahl (Demo)':
        options = users_df['username'].tolist()
        default_idx = options.index('leon') if 'leon' in options else 0
        username = st.sidebar.selectbox('Benutzer wählen', options, index=default_idx)
        if st.sidebar.button('Anmelden'):
            st.session_state['username']=username
            st.session_state['is_admin']=bool(get_user_by_username(username)['is_admin'])
            _rerun()
    elif mode=='Benutzer/Passwort':
        username = st.sidebar.text_input('Benutzername')
        password = st.sidebar.text_input('Passwort', type='password')
        if st.sidebar.button('Anmelden'):
            row = get_user_by_username(username)
            if row and verify_password(row['password_hash'], password):
                st.session_state['username']=username
                st.session_state['is_admin']=bool(row['is_admin'])
                st.success('Anmeldung erfolgreich.')
                _rerun()
            else:
                st.error('Login fehlgeschlagen.')
    else:
        username = st.sidebar.selectbox('Benutzer wählen', users_df['username'].tolist())
        pin = st.sidebar.text_input('Admin-PIN', type='password')
        if st.sidebar.button('Anmelden'):
            st.session_state['username']=username
            admin_code = st.secrets.get('admin_code', None)
            if admin_code and pin==str(admin_code):
                st.session_state['is_admin']=True
            else:
                st.session_state['is_admin']=bool(get_user_by_username(username)['is_admin'])
            _rerun()

def logout_button():
    if st.sidebar.button('Abmelden'):
        for k in ('username','is_admin'):
            st.session_state.pop(k, None)
        _rerun()

# ----------------- Seiten -----------------

def user_page(u_row):
    st.header('⏱️ Zeiterfassung – Benutzer')
    st.caption(f"Angemeldet als **{u_row['vorname'] or ''} {u_row['nachname'] or ''}** (`{u_row['username']}`)")
    state = current_state(u_row['id'])
    today = dt.date.today()
    s,e = day_bounds(today)
    secs_day = compute_work_seconds_from_events(get_events(u_row['id'], s, e))
    s_m, e_m = month_bounds(today.year, today.month)
    secs_month = compute_work_seconds_from_events(get_events(u_row['id'], s_m, e_m))

    c1,c2,c3 = st.columns(3)
    c1.metric('Heutige Zeit', seconds_to_hhmm(secs_day))
    c2.metric('Dieser Monat', seconds_to_hhmm(secs_month))
    c3.metric('Status', {'running':'läuft','paused':'pausiert','idle':'bereit'}.get(state,state))
    warn_limits(u_row, secs_day, secs_month)
    st.markdown('---')

    st.subheader('Steuerung')
    b1,b2,b3 = st.columns(3)
    if state=='idle':
        if b1.button('▶️ Starten', use_container_width=True):
            insert_event(u_row['id'], 'start'); _rerun()
    elif state=='running':
        if b1.button('⏸️ Pausieren', use_container_width=True):
            insert_event(u_row['id'], 'pause'); _rerun()
        if b2.button('⏹️ Stoppen', use_container_width=True):
            insert_event(u_row['id'], 'stop'); _rerun()
    elif state=='paused':
        if b1.button('🔁 Fortsetzen', use_container_width=True):
            insert_event(u_row['id'], 'resume'); _rerun()
        if b2.button('⏹️ Stoppen', use_container_width=True):
            insert_event(u_row['id'], 'stop'); _rerun()

    st.markdown('### Ereignisse (heute)')
    df_today = get_events(u_row['id'], s, e)
    if df_today.empty:
        st.info('Heute noch keine Einträge.')
    else:
        st.dataframe(
            df_today[["datum","uhrzeit","aktion"]].rename(columns={"datum":"Datum","uhrzeit":"Uhrzeit","aktion":"Aktion"}),
            use_container_width=True, hide_index=True
        )

def admin_page():
    st.header('🛠️ Admin‑Dashboard')
    users = get_users_df()

    st.subheader('Profile verwalten')
    edit_df = users[["id","username","email","vorname","nachname","stundensatz","limit_taeglicher_stunden","limit_monat","ueberstunden","is_admin"]].copy()
    edited = st.data_editor(edit_df, use_container_width=True, num_rows='fixed', key='editor_users')
    if st.button('Änderungen speichern', type='primary'):
        with get_conn() as conn:
            for _,row in edited.iterrows():
                conn.execute(
                    """
                    UPDATE users SET
                        email=?, vorname=?, nachname=?, stundensatz=?,
                        limit_taeglicher_stunden=?, limit_monat=?, ueberstunden=?, is_admin=?
                    WHERE id=?
                    """,
                    (row['email'], row['vorname'], row['nachname'], float(row['stundensatz'] or 0.0),
                     row['limit_taeglicher_stunden'], row['limit_monat'], float(row['ueberstunden'] or 0.0),
                     int(row['is_admin']), int(row['id']))
                )
        st.success('Profile aktualisiert.'); _rerun()

    # ➕ Neuen Benutzer anlegen (Admin only)
    with st.expander("➕ Neuen Benutzer anlegen", expanded=False):
        c1, c2 = st.columns(2)
        username = c1.text_input("Benutzername (eindeutig)")
        email    = c2.text_input("E‑Mail")

        vname    = c1.text_input("Vorname")
        nname    = c2.text_input("Nachname")

        c3, c4, c5 = st.columns(3)
        stundensatz = c3.number_input("Stundensatz (€)", min_value=0.0, step=1.0, value=0.0)
        limit_t     = c4.number_input("Limit täglich (h)", min_value=0.0, step=0.5, value=8.0)
        limit_m     = c5.number_input("Limit Monat (h)", min_value=0.0, step=1.0, value=160.0)

        ueber       = c3.number_input("Überstundenkonto (h)", min_value=-1000.0, step=0.5, value=0.0)
        is_admin    = st.checkbox("Admin", value=False, help="Nur setzen, wenn dieser Benutzer Administrator sein soll.")

        st.markdown("**Optional: Passwort vergeben**")
        pw1 = st.text_input("Passwort", type="password")
        pw2 = st.text_input("Passwort wiederholen", type="password")

        def _is_valid_email(addr: str) -> bool:
            return "@" in addr and "." in addr.split("@")[-1]

        if st.button("Benutzer anlegen", type="primary"):
            if not username.strip():
                st.error("Benutzername darf nicht leer sein.")
            elif email and not _is_valid_email(email.strip()):
                st.error("Bitte eine gültige E‑Mail-Adresse angeben (oder Feld leer lassen).")
            elif pw1 and (pw1 != pw2):
                st.error("Passwörter stimmen nicht überein.")
            else:
                try:
                    create_user(
                        username=username.strip(),
                        email=(email.strip() or None),
                        vorname=(vname or None),
                        nachname=(nname or None),
                        stundensatz=stundensatz,
                        limit_t=limit_t,
                        limit_m=limit_m,
                        ueberstunden=ueber,
                        is_admin=is_admin
                    )
                    if pw1:
                        u_row = get_user_by_username(username.strip())
                        set_password(int(u_row["id"]), pw1)
                    st.success(f"Benutzer '{username}' wurde angelegt.")
                    _rerun()
                except sqlite3.IntegrityError:
                    st.error("Ein Benutzer mit diesem Namen existiert bereits. Bitte wähle einen anderen.")

    st.markdown('---')

    # Summenübersicht (optional)
    st.subheader('Auswertung & Export (Monatsübersicht – Summe je Mitarbeitende)')
    today = dt.date.today()
    col1,col2,col3 = st.columns(3)
    year = col1.number_input('Jahr', min_value=2000, max_value=2100, value=today.year, step=1)
    month = col2.number_input('Monat', min_value=1, max_value=12, value=today.month, step=1)
    user_filter = col3.multiselect('Mitarbeitende', options=users['username'].tolist())

    if st.button('Berechnen (Summe)'):
        if user_filter:
            ids = users[users['username'].isin(user_filter)]['id'].astype(int).tolist()
        else:
            ids = None
        from_time, to_time = month_bounds(int(year), int(month))
        rows=[]
        ref_users = get_users_df() if ids is None else get_users_df()[get_users_df()['id'].isin(ids)]
        for _,u in ref_users.iterrows():
            df = get_events(int(u['id']), from_time, to_time)
            secs = compute_work_seconds_from_events(df)
            rows.append({
                'username': u['username'],
                'name': f"{u['vorname'] or ''} {u['nachname'] or ''}".strip(),
                'stunden_monat': round(secs/3600.0,2),
                'limit_monat': float(u['limit_monat']) if u['limit_monat'] is not None else None,
                'abweichung_zu_limit': round((secs/3600.0 - float(u['limit_monat'])) if u['limit_monat'] is not None else 0.0, 2),
                'kosten_monat': round((secs/3600.0)*float(u['stundensatz'] or 0.0),2)
            })
        df_sum = pd.DataFrame(rows)
        st.dataframe(df_sum, use_container_width=True)
        if not df_sum.empty:
            c1,c2 = st.columns(2)
            c1.download_button('⬇️ CSV exportieren', data=export_bytes(df_sum,'csv','Monatssumme'), file_name=f'Monatssumme_{year}-{int(month):02d}.csv', mime='text/csv', use_container_width=True)
            c2.download_button('⬇️ Excel exportieren', data=export_bytes(df_sum,'xlsx','Monatssumme'), file_name=f'Monatssumme_{year}-{int(month):02d}.xlsx', mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', use_container_width=True)

    st.markdown('---')

    # Tagesübersicht (pro Arbeitstag)
    st.subheader('Tagesübersicht (pro Arbeitstag) – Export & E‑Mail')
    col1,col2,col3 = st.columns(3)
    year_d = col1.number_input('Jahr (Tage)', min_value=2000, max_value=2100, value=today.year, step=1, key='year_daily')
    month_d = col2.number_input('Monat (Tage)', min_value=1, max_value=12, value=today.month, step=1, key='month_daily')
    user_filter_d = col3.multiselect('Mitarbeitende (Tage)', options=users['username'].tolist(), key='users_daily')

    if st.button('Tagesübersicht berechnen'):
        if user_filter_d:
            ids = users[users['username'].isin(user_filter_d)]['id'].astype(int).tolist()
        else:
            ids = None
        df_daily = daily_overview_month(int(year_d), int(month_d), ids)
        if df_daily.empty:
            st.info('Keine Einträge für den ausgewählten Monat.')
        else:
            st.dataframe(df_daily, use_container_width=True)
            c1,c2,c3 = st.columns(3)
            csv_bytes = export_bytes(df_daily,'csv','Tagesübersicht')
            xlsx_bytes = export_bytes(df_daily,'xlsx','Tagesübersicht')
            c1.download_button('⬇️ CSV', data=csv_bytes, file_name=f'Tagesuebersicht_{year_d}-{int(month_d):02d}.csv', mime='text/csv', use_container_width=True)
            c2.download_button('⬇️ Excel', data=xlsx_bytes, file_name=f'Tagesuebersicht_{year_d}-{int(month_d):02d}.xlsx', mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', use_container_width=True)

            with st.expander('Per E‑Mail versenden'):
                to = st.text_input('Empfänger (Komma oder Semikolon getrennt)', value='')
                subject = st.text_input('Betreff', value=f'Tagesübersicht {year_d}-{int(month_d):02d}')
                body = st.text_area('Nachricht', value='Im Anhang finden Sie die Tagesübersicht.')
                fmt = st.radio('Format', ['CSV','Excel'], horizontal=True)
                if st.button('E‑Mail senden'):
                    if not to.strip():
                        st.error('Bitte mindestens eine Empfängeradresse angeben.')
                    else:
                        if fmt=='CSV':
                            data = csv_bytes; filename=f'Tagesuebersicht_{year_d}-{int(month_d):02d}.csv'
                        else:
                            data = xlsx_bytes; filename=f'Tagesuebersicht_{year_d}-{int(month_d):02d}.xlsx'
                        to_list = [x.strip() for x in to.replace(';',',').split(',') if x.strip()]
                        ok,msg = send_email_with_attachment(subject, body, to_list, data, filename)
                        (st.success if ok else st.error)(msg)

# ----------------------------------------------------
# App-Start
# ----------------------------------------------------

def main():
    st.set_page_config(page_title='Zeiterfassung', page_icon='⏱️', layout='wide')
    init_db()

    st.sidebar.title('Zeiterfassung')
    users_df = get_users_df()

    if 'username' not in st.session_state:
        login_ui(users_df)
        st.stop()
    else:
        logout_button()

    u_row = get_user_by_username(st.session_state['username'])
    tab_user, tab_admin = st.tabs(['Benutzer','Admin'])

    with tab_user:
        user_page(u_row)
    with tab_admin:
        if st.session_state.get('is_admin', False):
            admin_page()
        else:
            st.info('Admin‑Bereich ist geschützt.')

if __name__ == '__main__':
    main()
