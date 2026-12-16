import io
import json
import hashlib
import sqlite3
from pathlib import Path
from datetime import date, datetime, time, timedelta

import pandas as pd
import streamlit as st

st.set_page_config(
    page_title="Quản lý kho & điều phối vận tải",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded",
)

DB_PATH = "warehouse_management.db"
STATUSES = ["Chờ chuẩn bị", "Đang xếp hàng", "Đã xuất bến", "Đã hoàn thành", "Hủy chuyến"]
SHIFT_NAMES = ["Ca 1", "Ca 2", "Ca 3", "Tùy chỉnh"]


def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_date TEXT NOT NULL,
                departure_time TEXT NOT NULL,
                vehicle_plate TEXT,
                driver_name TEXT,
                driver_phone TEXT,
                route TEXT,
                cargo_packages INTEGER DEFAULT 0,
                cargo_weight REAL DEFAULT 0,
                coordinator TEXT,
                status TEXT DEFAULT 'Chờ chuẩn bị',
                note TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS staff (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL,
                phone TEXT,
                active INTEGER DEFAULT 1
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shifts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_date TEXT NOT NULL,
                staff_id INTEGER NOT NULL,
                shift_name TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                check_in TEXT,
                check_out TEXT,
                status TEXT DEFAULT 'Đã xếp lịch',
                note TEXT,
                FOREIGN KEY(staff_id) REFERENCES staff(id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name TEXT NOT NULL,
                warehouse TEXT NOT NULL,
                imported_at TEXT DEFAULT CURRENT_TIMESTAMP,
                total_rows INTEGER DEFAULT 0,
                inserted_rows INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inventory_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER,
                transaction_type TEXT NOT NULL,
                warehouse TEXT NOT NULL,
                waybill TEXT NOT NULL,
                packages REAL DEFAULT 0,
                weight REAL DEFAULT 0,
                row_data TEXT,
                source_key TEXT NOT NULL UNIQUE,
                imported_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(batch_id) REFERENCES import_batches(id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trip_stops (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_id INTEGER NOT NULL,
                sequence_no INTEGER NOT NULL,
                stop_type TEXT NOT NULL,
                location TEXT NOT NULL,
                waybill_codes TEXT,
                note TEXT,
                FOREIGN KEY(trip_id) REFERENCES trips(id) ON DELETE CASCADE
            )
        """)

        # Chuyển các giao dịch đã lưu theo quy tắc Sheet2 để tránh cộng tồn sai
        # khi người dùng đã nhập dữ liệu bằng phiên bản phân loại cũ.
        existing_txns = conn.execute(
            "SELECT id, row_data FROM inventory_transactions WHERE row_data IS NOT NULL"
        ).fetchall()
        for txn in existing_txns:
            try:
                saved_row = json.loads(txn["row_data"])
            except (TypeError, ValueError):
                continue
            operation = str(saved_row.get("Loại bốc dỡ", "")).strip().casefold()
            scan_warehouse = str(saved_row.get("Tên bưu cục", "")).strip()
            if operation == "bốc hàng bưu cục":
                correct_type = "Xuất"
            elif operation == "dỡ hàng tuyến chính":
                correct_type = "Nhập"
            else:
                continue
            if not scan_warehouse:
                continue
            new_key = hashlib.sha256(
                f"{correct_type}|{scan_warehouse}|{txn['row_data']}".encode("utf-8")
            ).hexdigest()
            try:
                conn.execute(
                    "UPDATE inventory_transactions SET transaction_type=?, warehouse=?, source_key=? WHERE id=?",
                    (correct_type, scan_warehouse, new_key, txn["id"]),
                )
            except sqlite3.IntegrityError:
                # Nếu giao dịch đúng đã tồn tại, bỏ bản ghi trùng sau chuyển đổi.
                conn.execute("DELETE FROM inventory_transactions WHERE id=?", (txn["id"],))
        conn.commit()


def read_table(query, params=()):
    with db() as conn:
        return pd.read_sql_query(query, conn, params=params)


def execute(query, params=()):
    with db() as conn:
        conn.execute(query, params)
        conn.commit()


def clean_columns(df):
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    return df


def find_col(df, candidates):
    lookup = {str(c).strip().lower(): c for c in df.columns}
    for candidate in candidates:
        if candidate.lower() in lookup:
            return lookup[candidate.lower()]
    return None


def warehouse_reports(df, warehouse):
    # Quy tắc chuẩn theo Sheet2:
    # Bốc hàng bưu cục = Xuất kho; Dỡ hàng tuyến chính = Nhập kho.
    scan_col = find_col(df, ["Tên bưu cục", "Ten buu cuc", "网点名称"])
    operation_col = find_col(df, ["Loại bốc dỡ", "Loai boc do", "装卸类型"])
    if not scan_col or not operation_col:
        return None, None, "Theo quy tắc Sheet2, file cần có cột 'Tên bưu cục' và 'Loại bốc dỡ'."

    scan_at_warehouse = df[
        df[scan_col].astype(str).str.strip().str.casefold() == warehouse.strip().casefold()
    ].copy()
    operation = scan_at_warehouse[operation_col].astype(str).str.strip().str.casefold()

    outbound = scan_at_warehouse[operation.isin(["bốc hàng bưu cục", "装车网点"])].copy()
    inbound = scan_at_warehouse[operation.isin(["dỡ hàng tuyến chính", "卸车干线"])].copy()
    unknown = scan_at_warehouse[~operation.isin([
        "bốc hàng bưu cục", "装车网点", "dỡ hàng tuyến chính", "卸车干线"
    ])]
    if not unknown.empty:
        values = sorted(unknown[operation_col].dropna().astype(str).unique().tolist())
        return None, None, "Có giá trị 'Loại bốc dỡ' chưa được quy định trong Sheet2: " + ", ".join(values)
    return inbound, outbound, None


def make_summary(df):
    if df.empty:
        return pd.DataFrame()
    waybill = find_col(df, ["Mã vận đơn", "Ma van don", "运单号"])
    child = find_col(df, ["Mã đơn con", "Ma don con", "子单号"])
    weight = find_col(df, ["Trọng lượng tính cước (kg)", "Trọng lượng tính cước", "重量", "Weight", "Trọng lượng thực tế"])
    packages = find_col(df, ["Tổng số kiện", "Số kiện", "件数", "Packages"])
    dims = [c for c in [
        waybill,
        find_col(df, ["Bưu cục xuất"]),
        find_col(df, ["Bưu cục nhập"]),
        find_col(df, ["Bưu cục đích"]),
        find_col(df, ["Bưu cục gửi"]),
        find_col(df, ["Tên hàng hóa", "Tên hàng hoá"]),
    ] if c]
    if not dims:
        return df.copy()
    aggregations = {}
    if child:
        aggregations[child] = "count"
    if weight:
        aggregations[weight] = "sum"
    if packages:
        aggregations[packages] = "sum"
    if not aggregations:
        return df[dims].drop_duplicates().reset_index(drop=True)
    summary = df.groupby(dims, dropna=False).agg(aggregations).reset_index()
    if child:
        summary = summary.rename(columns={child: "Số mã đơn con"})
    if weight:
        summary = summary.rename(columns={weight: "Tổng trọng lượng (kg)"})
    if packages:
        summary = summary.rename(columns={packages: "Tổng số kiện"})
    if waybill:
        summary["Số mã vận đơn"] = summary[waybill].nunique() if waybill not in dims else 1
    return summary


def excel_download(sheets):
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for name, frame in sheets.items():
            frame.to_excel(writer, sheet_name=name[:31], index=False)
    buffer.seek(0)
    return buffer.getvalue()


init_db()

# Màn hình giới thiệu: full màn hình không nền trắng và tự chuyển vào hệ thống
INTRO_VIDEO_PATH = Path(__file__).parent / "1797315229319_133238638303807526_3503084384344407394.mp4"

# Đọc cờ từ URL khi video kết thúc hoặc người dùng bấm nút
if st.query_params.get("intro_done") == "1":
    st.session_state["intro_completed"] = True
    st.query_params.clear()
    st.rerun()
if not st.session_state.get("intro_completed", False):
    st.markdown("""
    <style>
        html, body, .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
            background-color: #000000 !important;
            margin: 0 !important;
            padding: 0 !important;
            overflow: hidden !important;
        }
        header[data-testid="stHeader"],
        section[data-testid="stSidebar"],
        [data-testid="stToolbar"],
        [data-testid="stDecoration"],
        footer {
            display: none !important;
        }
        .block-container {
            padding: 0 !important;
            margin: 0 !important;
            max-width: 100vw !important;
        }
        iframe[title="streamlit_components_v1.html"] {
            position: fixed !important;
            inset: 0 !important;
            width: 100vw !important;
            height: 100vh !important;
            border: none !important;
            z-index: 999999 !important;
            background: #000000 !important;
        }
    </style>
    """, unsafe_allow_html=True)

    if INTRO_VIDEO_PATH.exists():
        video_url = "https://raw.githubusercontent.com/minhtruc290597-beep/tlmt97/main/1797315229319_133238638303807526_3503084384344407394.mp4"
        st.markdown(
    """
    <style>
      [data-testid="stHeader"], [data-testid="stToolbar"] { display: none; }
      .block-container { padding: 0 !important; margin: 0 !important; max-width: 100% !important; }
      .stApp { overflow: hidden; }
    </style>
    """,
    unsafe_allow_html=True,
)
        st.markdown(
    """
    <style>
      header[data-testid="stHeader"], div[data-testid="stToolbar"], div[data-testid="stDecoration"] {
        display: none !important;
      }
      [data-testid="stAppViewContainer"], .stApp, .stApp > div, .main,
      .block-container, div[data-testid="stAppViewBlockContainer"],
      div[data-testid="stIFrame"], .stCustomComponentV1, .element-container {
        padding: 0 !important;
        margin: 0 !important;
        top: 0 !important;
        max-width: 100% !important;
      }
      div[data-testid="stIFrame"], div[data-testid="stIFrame"] > iframe, iframe {
        position: fixed !important;
        top: 0 !important;
        left: 0 !important;
        right: 0 !important;
        bottom: 0 !important;
        width: 100vw !important;
        height: 100vh !important;
        max-height: 100vh !important;
        margin: 0 !important;
        padding: 0 !important;
        transform: none !important;
        border: none !important;
        z-index: 99999 !important;
      }
    </style>
    """,
    unsafe_allow_html=True,
)
        st.components.v1.html(
            f"""
            <!doctype html>
            <html>
              <head>
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <style>
                  * {{ box-sizing: border-box; }}
                  html, body {{
                    margin: 0 !important;
                    padding: 0 !important;
                    width: 100vw;
                    height: 100vh;
                    background: #000 !important;
                    overflow: hidden;
                  }}
                  .intro-frame {{
                    position: fixed;
                    inset: 0;
                    width: 100vw;
                    height: 100vh;
                    background: #000;
                    overflow: hidden;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    opacity: 1;
                    transform: scale(1);
                    transition: opacity 0.65s ease-out, transform 0.65s ease-out;
                  }}
                  .intro-frame.is-leaving {{
                    opacity: 0;
                    transform: scale(1.03);
                    pointer-events: none;
                  }} #fade-black-overlay {{
                    position: fixed;
                    inset: 0;
                    width: 100vw;
                    height: 100vh;
                    background: #000;
                    opacity: 0;
                    pointer-events: none;
                    transition: opacity 0.5s ease-in-out;
                    z-index: 50;
                  }}
                  #warehouse-intro-bg {{
                    position: fixed;
                    top: 0;
                    left: 0;
                    width: 100vw;
                    height: 100vh;
                    object-fit: cover;
                    transform: scale(1.2);
                    transform-origin: center center;
                    filter: blur(28px) brightness(0.55);
                    pointer-events: none;
                    z-index: 1;
                  }}
                  #warehouse-intro {{
                    position: fixed;
                    top: 50%;
                    left: 50%;
                    width: auto;
                    max-width: 100vw;
                    height: 100vh;
                    max-height: 100vh;
                    transform: translate(calc(-50% + 24px), -50%);
                    object-fit: contain;
                    object-position: center center;
                    background: transparent;
                    border: 0;
                    z-index: 2;
                  }}
                  .intro-actions {{
                    position: fixed;
                    right: 24px;
                    bottom: 24px;
                    z-index: 999999;
                    display: flex;
                    gap: 12px;
                    pointer-events: auto;
                  }}
                  .intro-actions button {{
                    border: 1px solid rgba(255, 255, 255, 0.35);
                    border-radius: 24px;
                    padding: 12px 22px;
                    color: #fff;
                    background: rgba(20, 20, 20, 0.88);
                    font: 600 14px Arial, sans-serif;
                    cursor: pointer;
                  }}
                  .intro-actions button.primary {{
                    background: #e53935;
                    border-color: #e53935;
                  }}
                </style>
              </head>
              <body>
                <div class="intro-frame">
                 <video id="warehouse-intro-bg" autoplay muted loop playsinline preload="auto" aria-hidden="true">
                    <source src="{video_url}" type="video/mp4">
                  </video>
                  <video id="warehouse-intro" autoplay muted playsinline preload="auto"
                         disablepictureinpicture controlslist="nodownload noplaybackrate noremoteplayback">
                    <source src="{video_url}" type="video/mp4">
                  </video>
                  <div class="intro-actions">
                    <button id="skip-intro" type="button">Bỏ qua</button>
                    <button id="enter-intro" class="primary" type="button">Vào hệ thống</button>
                  </div>
                </div>
                <script>
                 const introVideo = document.getElementById("warehouse-intro");
                  const fadeOverlay = document.getElementById("fade-black-overlay");
                  const skipBtn = document.getElementById("skip-intro");
                  const enterBtn = document.getElementById("enter-intro");
                  let hasMovedOn = false;
                  let startedFade = false;

                  function triggerFadeOut() {{
                    if (startedFade) return;
                    startedFade = true;
                    if (fadeOverlay) {{
                      fadeOverlay.style.opacity = "1";
                    }}
                  }}

                  function buildTargetUrl() {{
                    try {{
                      if (window.top && window.top.location && window.top.location.href) {{
                        const u = new URL(window.top.location.href);
                        u.searchParams.set("intro_done", "1");
                        return u.toString();
                      }}
                    }} catch (e) {{}}
                    const fallback = new URL(window.location.href);
                    fallback.searchParams.set("intro_done", "1");
                    return fallback.toString();
                  }}

                  function goToSystemNow() {{
                    if (hasMovedOn) return;
                    hasMovedOn = true;
                    triggerFadeOut();

                    const targetHref = buildTargetUrl();
                    try {{
                      const a = document.createElement("a");
                      a.href = targetHref;
                      a.target = "_top";
                      a.rel = "noopener noreferrer";
                      document.body.appendChild(a);
                      a.click();
                    }} catch (e) {{}}

                    try {{
                      if (window.top) {{
                        window.top.location.replace(targetHref);
                        return;
                      }}
                    }} catch (e) {{}}

                    window.location.replace(targetHref);
                  }}

                  if (skipBtn) {{
                    skipBtn.onclick = () => {{
                      triggerFadeOut();
                      setTimeout(goToSystemNow, 220);
                    }};
                  }}
                  if (enterBtn) {{
                    enterBtn.onclick = () => {{
                      triggerFadeOut();
                      setTimeout(goToSystemNow, 220);
                    }};
                  }}

                  if (introVideo) {{
                    introVideo.loop = false;
                    introVideo.addEventListener("timeupdate", () => {{
                      if (!introVideo.duration || introVideo.duration <= 0) return;
                      const remain = introVideo.duration - introVideo.currentTime;
                      if (remain <= 0.55) {{
                        triggerFadeOut();
                      }}
                      if (remain <= 0.12) {{
                        goToSystemNow();
                      }}
                    }});
                    introVideo.addEventListener("ended", goToSystemNow, {{ once: true }});
                    introVideo.addEventListener("error", goToSystemNow, {{ once: true }});
                    introVideo.play().catch(() => {{}});
                  }}
                </script>
              </body>
            </html>
            """,
            height=720,
            scrolling=False,
        )
    else:
        st.session_state["intro_completed"] = True
        st.rerun()
    st.stop()

st.markdown(
    """
    <style>
      [data-testid="stAppViewContainer"] {
        animation: dashboardFadeIn 0.55s ease-out forwards;
      }
      @keyframes dashboardFadeIn {
        from { opacity: 0; transform: translateY(6px); }
        to   { opacity: 1; transform: translateY(0); }
      }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("📦 QUẢN LÝ KHO & ĐIỀU PHỐI VẬN TẢI")
st.caption("Quản lý nhập – xuất kho • Lịch xe 2 tấn • Nhân sự • Chấm công • Báo cáo")

with st.sidebar:
    st.header("Điều hướng")
    page = st.radio(
        "Chọn phân hệ",
        ["Tổng quan", "Nhập – xuất kho", "Lịch xuất xe 2 tấn", "Nhân viên & ca làm", "Báo cáo"],
        label_visibility="collapsed",
    )
    st.divider()
    st.caption("Hệ thống quản lý vận hành kho")

trips = read_table("SELECT * FROM trips ORDER BY trip_date DESC, departure_time")
staff = read_table("SELECT * FROM staff WHERE active=1 ORDER BY full_name")
shifts = read_table("""
    SELECT s.*, p.full_name, p.role
    FROM shifts s JOIN staff p ON p.id=s.staff_id
    ORDER BY s.work_date DESC, s.start_time
""")

if page == "Tổng quan":
    st.subheader("Tổng quan vận hành")
    today = date.today().isoformat()
    today_trips = trips[trips["trip_date"] == today] if not trips.empty else trips
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Chuyến xe hôm nay", len(today_trips))
    c2.metric("Đã hoàn thành", int((today_trips["status"] == "Đã hoàn thành").sum()) if not today_trips.empty else 0)
    c3.metric("Nhân sự đang quản lý", len(staff))
    c4.metric("Lịch làm việc hôm nay", int((shifts["work_date"] == today).sum()) if not shifts.empty else 0)

    left, right = st.columns(2)
    with left:
        st.markdown("#### Lịch xe 2 tấn hôm nay")
        if today_trips.empty:
            st.info("Chưa có lịch xuất xe hôm nay.")
        else:
            st.dataframe(today_trips[["departure_time", "vehicle_plate", "driver_name", "route", "cargo_packages", "status"]], use_container_width=True, hide_index=True)
    with right:
        st.markdown("#### Nhân sự làm việc hôm nay")
        today_shifts = shifts[shifts["work_date"] == today] if not shifts.empty else shifts
        if today_shifts.empty:
            st.info("Chưa có lịch phân ca hôm nay.")
        else:
            st.dataframe(today_shifts[["full_name", "role", "shift_name", "start_time", "end_time", "status"]], use_container_width=True, hide_index=True)

    st.markdown("#### Sản lượng xe theo trạng thái")
    if not trips.empty:
        status_counts = trips.groupby("status").size().rename("Số chuyến")
        st.bar_chart(status_counts)
    else:
        st.info("Dữ liệu biểu đồ sẽ hiển thị sau khi tạo lịch xe.")

elif page == "Nhập – xuất kho":
    st.subheader("Lưu trữ nhập – xuất và theo dõi tồn kho")
    st.caption("Phân loại theo Sheet2: Bốc hàng bưu cục = Xuất kho; Dỡ hàng tuyến chính = Nhập kho. Kho được xác định bằng cột Tên bưu cục.")

    uploaded = st.file_uploader("Tải file Excel kho (.xlsx hoặc .xls)", type=["xlsx", "xls"], key="warehouse_excel_upload")
    if uploaded:
        try:
            excel = pd.ExcelFile(uploaded)
            sheet = st.selectbox("Chọn sheet dữ liệu", excel.sheet_names, key="warehouse_excel_sheet")
            raw = clean_columns(pd.read_excel(uploaded, sheet_name=sheet))
            st.success(f"Đã đọc {len(raw):,} dòng và {len(raw.columns)} cột.")
            st.write("Xem trước dữ liệu nguồn")
            st.dataframe(raw.head(100), use_container_width=True, hide_index=True)

            scan_col = find_col(raw, ["Tên bưu cục", "Ten buu cuc", "网点名称"])
            operation_col = find_col(raw, ["Loại bốc dỡ", "Loai boc do", "装卸类型"])
            waybill_col = find_col(raw, ["Mã vận đơn", "Ma van don", "运单号"])
            packages_col = find_col(raw, ["Tổng số kiện", "Số kiện", "件数", "Packages"])
            weight_col = find_col(raw, ["Trọng lượng tính cước (kg)", "Trọng lượng tính cước", "重量", "Weight", "Trọng lượng thực tế"])

            if not scan_col or not operation_col:
                st.error("File theo mẫu Sheet2 cần có cột 'Tên bưu cục' và 'Loại bốc dỡ'.")
            else:
                locations = sorted(raw[scan_col].dropna().astype(str).str.strip().unique().tolist())
                locations = [x for x in locations if x and x.lower() != "nan"]
                if locations:
                    default_idx = locations.index("HOCHIMINH CENTER") if "HOCHIMINH CENTER" in locations else 0
                    warehouse = st.selectbox("Chọn kho (theo cột Tên bưu cục)", locations, index=default_idx, key="warehouse_to_save")
                    st.caption("Quy tắc Sheet2: Bốc hàng bưu cục = Xuất kho; Dỡ hàng tuyến chính = Nhập kho.")
                    inbound, outbound, error = warehouse_reports(raw, warehouse)
                    if error:
                        st.error(error)
                    else:
                        a, b = st.columns(2)
                        a.metric("Số dòng nhập vào kho", len(inbound))
                        b.metric("Số dòng xuất khỏi kho", len(outbound))
                        tab1, tab2, tab3 = st.tabs(["Xem trước nhập", "Xem trước xuất", "Dữ liệu gốc"])
                        with tab1:
                            st.dataframe(make_summary(inbound), use_container_width=True, hide_index=True, key="df_inbound_summary")
                        with tab2:
                            st.dataframe(make_summary(outbound), use_container_width=True, hide_index=True, key="df_outbound_summary")
                        with tab3:
                            st.dataframe(raw, use_container_width=True, hide_index=True, key="df_raw_data")

                        if st.button(
                            "💾 Lưu dữ liệu nhập – xuất vào kho dữ liệu",
                            type="primary",
                            use_container_width=True,
                            key="save_warehouse_io_btn",
                        ):
                            rows_to_save = []
                            for txn_type, frame in [("Nhập", inbound), ("Xuất", outbound)]:
                                for _, record in frame.iterrows():
                                    row_dict = {str(k): (None if pd.isna(v) else v) for k, v in record.to_dict().items()}
                                    waybill = str(record[waybill_col]).strip() if waybill_col and pd.notna(record[waybill_col]) else ""
                                    if not waybill:
                                        waybill = "CHUA_CO_MVD"
                                    packages = pd.to_numeric(record[packages_col], errors="coerce") if packages_col else 0
                                    weight = pd.to_numeric(record[weight_col], errors="coerce") if weight_col else 0
                                    packages = 0.0 if pd.isna(packages) else float(packages)
                                    weight = 0.0 if pd.isna(weight) else float(weight)
                                    row_json = json.dumps(row_dict, ensure_ascii=False, default=str, sort_keys=True)
                                    fingerprint = hashlib.sha256(f"{txn_type}|{warehouse}|{row_json}".encode("utf-8")).hexdigest()
                                    rows_to_save.append((txn_type, warehouse, waybill, packages, weight, row_json, fingerprint))
                            with db() as conn:
                                cur = conn.execute(
                                    "INSERT INTO import_batches (file_name, warehouse, total_rows) VALUES (?, ?, ?)",
                                    (uploaded.name, warehouse, len(rows_to_save)),
                                )
                                batch_id = cur.lastrowid
                                before = conn.total_changes
                                conn.executemany("""INSERT OR IGNORE INTO inventory_transactions
                                    (batch_id, transaction_type, warehouse, waybill, packages, weight, row_data, source_key)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                    [(batch_id, typ, wh, wb, pkg, wt, data, key)
                                     for typ, wh, wb, pkg, wt, data, key in rows_to_save])
                                inserted = conn.total_changes - before
                                conn.execute("UPDATE import_batches SET inserted_rows=? WHERE id=?", (inserted, batch_id))
                                conn.commit()
                            st.success(f"Đã lưu {inserted:,}/{len(rows_to_save):,} dòng mới. Dòng trùng dữ liệu đã được bỏ qua.")
                            st.rerun()
                else:
                    st.warning("Không tìm thấy tên kho trong cột 'Tên bưu cục'.")
        except Exception as exc:
            st.error(f"Không thể đọc hoặc lưu file Excel: {exc}")

    st.divider()
    st.subheader("Dữ liệu đã lưu và tồn kho hiện tại")
    saved = read_table("SELECT * FROM inventory_transactions ORDER BY imported_at DESC, id DESC")
    if saved.empty:
        st.info("Chưa có dữ liệu nhập – xuất được lưu. Hãy tải Excel và nhấn nút lưu ở phía trên.")
    else:
        warehouses = sorted(saved["warehouse"].dropna().unique().tolist())
        selected_warehouse = st.selectbox("Lọc theo kho", warehouses, key="saved_inventory_warehouse")
        wh_data = saved[saved["warehouse"] == selected_warehouse].copy()
        inbound_saved = wh_data[wh_data["transaction_type"] == "Nhập"]
        outbound_saved = wh_data[wh_data["transaction_type"] == "Xuất"]
        total_in_packages = inbound_saved["packages"].sum()
        total_out_packages = outbound_saved["packages"].sum()
        total_in_weight = inbound_saved["weight"].sum()
        total_out_weight = outbound_saved["weight"].sum()
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Tổng kiện nhập", f"{total_in_packages:,.0f}")
        m2.metric("Tổng kiện xuất", f"{total_out_packages:,.0f}")
        m3.metric("Tồn kiện", f"{total_in_packages-total_out_packages:,.0f}")
        m4.metric("Tồn trọng lượng (kg)", f"{total_in_weight-total_out_weight:,.2f}")

        detail = wh_data.groupby("waybill", dropna=False).agg(
            So_lan_nhap=("transaction_type", lambda s: int((s == "Nhập").sum())),
            So_lan_xuat=("transaction_type", lambda s: int((s == "Xuất").sum())),
            Tong_kien_nhap=("packages", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Nhập"].sum())),
            Tong_kien_xuat=("packages", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Xuất"].sum())),
            Tong_kg_nhap=("weight", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Nhập"].sum())),
            Tong_kg_xuat=("weight", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Xuất"].sum())),
        ).reset_index()
        detail["Tồn kiện"] = detail["Tong_kien_nhap"] - detail["Tong_kien_xuat"]
        detail["Tồn kg"] = detail["Tong_kg_nhap"] - detail["Tong_kg_xuat"]
        detail = detail.rename(columns={"waybill": "Mã vận đơn"})
        st.markdown("#### Tồn kho chi tiết theo mã vận đơn")
        st.dataframe(detail, use_container_width=True, hide_index=True)
        with st.expander("Lịch sử giao dịch đã lưu"):
            st.dataframe(wh_data[["imported_at", "transaction_type", "waybill", "packages", "weight", "batch_id"]], use_container_width=True, hide_index=True)
        st.download_button(
            "⬇️ Xuất báo cáo nhập – xuất – tồn",
            data=excel_download({"Ton_theo_ma_van_don": detail, "Giao_dich": wh_data}),
            file_name=f"bao_cao_nhap_xuat_ton_{date.today().isoformat()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

elif page == "Lịch xuất xe 2 tấn":
    st.subheader("Lịch điều phối xe 2 tấn")
    with st.expander("➕ Tạo lịch xuất xe", expanded=True):
        stop_count = st.number_input("Số điểm lấy/giao hàng của chuyến này", min_value=1, max_value=20, value=2, step=1, key="trip_stop_count")
        with st.form("new_trip", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            trip_date = c1.date_input("Ngày xuất xe", value=date.today())
            departure = c2.time_input("Giờ xuất dự kiến", value=time(8, 0))
            plate = c3.text_input("Biển số xe")
            c4, c5 = st.columns(2)
            driver_options = staff[staff["role"].str.contains("tài xế|tai xe|driver", case=False, na=False)]["full_name"].tolist() if not staff.empty else []
            driver = c4.selectbox("Tài xế", ["Chưa phân công"] + driver_options)
            driver_phone = c5.text_input("Số điện thoại tài xế")
            c6, c7 = st.columns(2)
            route = c6.text_input("Tuyến đường / điểm giao nhận")
            coordinator = c7.text_input("Người điều phối")
            c8, c9 = st.columns(2)
            packages = c8.number_input("Số kiện", min_value=0, step=1)
            weight = c9.number_input("Trọng lượng (kg)", min_value=0.0, step=10.0)
            note = st.text_area("Ghi chú chung của chuyến xe")
            st.markdown("##### Các điểm lấy hàng / giao hàng")
            st.caption("Mỗi điểm có thể gắn nhiều mã vận đơn. Nhập nhiều mã bằng cách xuống dòng hoặc phân cách bằng dấu phẩy.")
            stop_rows = []
            for stop_no in range(int(stop_count)):
                st.markdown(f"**Điểm {stop_no + 1}**")
                s1, s2 = st.columns([1, 2])
                stop_type = s1.selectbox("Loại điểm", ["Lấy hàng", "Giao hàng"], key=f"trip_stop_type_{stop_no}")
                stop_location = s2.text_input("Địa chỉ / tên điểm", key=f"trip_stop_location_{stop_no}")
                waybills = st.text_area("Mã vận đơn tại điểm này", height=68, key=f"trip_stop_waybills_{stop_no}", placeholder="VD: ZTO123456\nZTO123457")
                stop_note = st.text_input("Ghi chú điểm", key=f"trip_stop_note_{stop_no}")
                stop_rows.append((stop_no + 1, stop_type, stop_location.strip(), waybills.strip(), stop_note.strip()))
            submitted = st.form_submit_button("Lưu lịch xe", type="primary", use_container_width=True)
            if submitted:
                missing_locations = [str(i) for i, row in enumerate(stop_rows, start=1) if not row[2]]
                if not plate.strip():
                    st.error("Vui lòng nhập biển số xe.")
                elif missing_locations:
                    st.error("Vui lòng nhập địa chỉ/tên cho điểm: " + ", ".join(missing_locations))
                else:
                    with db() as conn:
                        cursor = conn.execute("""INSERT INTO trips
                            (trip_date, departure_time, vehicle_plate, driver_name, driver_phone, route,
                             cargo_packages, cargo_weight, coordinator, note)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (trip_date.isoformat(), departure.strftime("%H:%M"), plate.strip().upper(),
                             "" if driver == "Chưa phân công" else driver, driver_phone, route,
                             int(packages), float(weight), coordinator, note))
                        trip_id = cursor.lastrowid
                        conn.executemany("""INSERT INTO trip_stops
                            (trip_id, sequence_no, stop_type, location, waybill_codes, note)
                            VALUES (?, ?, ?, ?, ?, ?)""",
                            [(trip_id, seq, kind, location, codes, stop_note)
                             for seq, kind, location, codes, stop_note in stop_rows])
                        conn.commit()
                    st.success(f"Đã lưu chuyến xe và {len(stop_rows)} điểm lấy/giao hàng.")
                    st.rerun()

    trips = read_table("SELECT * FROM trips ORDER BY trip_date DESC, departure_time")
    if not trips.empty:
        f1, f2 = st.columns(2)
        start = f1.date_input("Từ ngày", value=date.today() - timedelta(days=7), key="trip_from")
        end = f2.date_input("Đến ngày", value=date.today(), key="trip_to")
        view = trips[(trips["trip_date"] >= start.isoformat()) & (trips["trip_date"] <= end.isoformat())]
        st.dataframe(view, use_container_width=True, hide_index=True)
        st.markdown("#### Chi tiết điểm lấy/giao và mã vận đơn")
        visible_ids = view["id"].astype(int).tolist()
        if visible_ids:
            placeholders = ",".join(["?"] * len(visible_ids))
            with db() as conn:
                stop_details = pd.read_sql_query(
                    f"""SELECT ts.trip_id AS 'Mã chuyến', t.trip_date AS 'Ngày xe',
                               t.vehicle_plate AS 'Biển số', ts.sequence_no AS 'Thứ tự điểm',
                               ts.stop_type AS 'Loại điểm', ts.location AS 'Địa điểm',
                               ts.waybill_codes AS 'Mã vận đơn', ts.note AS 'Ghi chú'
                        FROM trip_stops ts JOIN trips t ON t.id=ts.trip_id
                        WHERE ts.trip_id IN ({placeholders})
                        ORDER BY ts.trip_id, ts.sequence_no""",
                    conn, params=visible_ids)
            if stop_details.empty:
                st.info("Các chuyến cũ chưa có thông tin điểm lấy/giao. Có thể tạo chuyến mới để nhập nhiều điểm và mã vận đơn.")
            else:
               st.dataframe(stop_details, use_container_width=True, hide_index=True)
               st.download_button(
                    "⬇️ Xuất chi tiết điểm và mã vận đơn",
                    excel_download({"Chi_tiet_diem": stop_details}),
                    file_name=f"chi_tiet_diem_van_don_{date.today().isoformat()}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )

st.title("📦 QUẢN LÝ KHO & ĐIỀU PHỐI VẬN TẢI")
st.caption("Quản lý nhập – xuất kho • Lịch xe 2 tấn • Nhân sự • Chấm công • Báo cáo")

with st.sidebar:
    st.header("Điều hướng")
    page = st.radio(
        "Chọn phân hệ",
        ["Tổng quan", "Nhập – xuất kho", "Lịch xuất xe 2 tấn", "Nhân viên & ca làm", "Báo cáo"],
        label_visibility="collapsed",
    )
    st.divider()
    st.caption("Hệ thống quản lý vận hành kho")

trips = read_table("SELECT * FROM trips ORDER BY trip_date DESC, departure_time")
staff = read_table("SELECT * FROM staff WHERE active=1 ORDER BY full_name")
shifts = read_table("""
    SELECT s.*, p.full_name, p.role
    FROM shifts s JOIN staff p ON p.id=s.staff_id
    ORDER BY s.work_date DESC, s.start_time
""")

if page == "Tổng quan":
    st.subheader("Tổng quan vận hành")
    today = date.today().isoformat()
    today_trips = trips[trips["trip_date"] == today] if not trips.empty else trips
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Chuyến xe hôm nay", len(today_trips))
    c2.metric("Đã hoàn thành", int((today_trips["status"] == "Đã hoàn thành").sum()) if not today_trips.empty else 0)
    c3.metric("Nhân sự đang quản lý", len(staff))
    c4.metric("Lịch làm việc hôm nay", int((shifts["work_date"] == today).sum()) if not shifts.empty else 0)

    left, right = st.columns(2)
    with left:
        st.markdown("#### Lịch xe 2 tấn hôm nay")
        if today_trips.empty:
            st.info("Chưa có lịch xuất xe hôm nay.")
        else:
            st.dataframe(today_trips[["departure_time", "vehicle_plate", "driver_name", "route", "cargo_packages", "status"]], use_container_width=True, hide_index=True)
    with right:
        st.markdown("#### Nhân sự làm việc hôm nay")
        today_shifts = shifts[shifts["work_date"] == today] if not shifts.empty else shifts
        if today_shifts.empty:
            st.info("Chưa có lịch phân ca hôm nay.")
        else:
            st.dataframe(today_shifts[["full_name", "role", "shift_name", "start_time", "end_time", "status"]], use_container_width=True, hide_index=True)

    st.markdown("#### Sản lượng xe theo trạng thái")
    if not trips.empty:
        status_counts = trips.groupby("status").size().rename("Số chuyến")
        st.bar_chart(status_counts)
    else:
        st.info("Dữ liệu biểu đồ sẽ hiển thị sau khi tạo lịch xe.")

elif page == "Nhập – xuất kho":
    st.subheader("Lưu trữ nhập – xuất và theo dõi tồn kho")
    st.caption("Phân loại theo Sheet2: Bốc hàng bưu cục = Xuất kho; Dỡ hàng tuyến chính = Nhập kho. Kho được xác định bằng cột Tên bưu cục.")

    uploaded = st.file_uploader("Tải file Excel kho (.xlsx hoặc .xls)", type=["xlsx", "xls"], key="warehouse_excel_upload")
    if uploaded:
        try:
            excel = pd.ExcelFile(uploaded)
            sheet = st.selectbox("Chọn sheet dữ liệu", excel.sheet_names, key="warehouse_excel_sheet")
            raw = clean_columns(pd.read_excel(uploaded, sheet_name=sheet))
            st.success(f"Đã đọc {len(raw):,} dòng và {len(raw.columns)} cột.")
            st.write("Xem trước dữ liệu nguồn")
            st.dataframe(raw.head(100), use_container_width=True, hide_index=True)

            scan_col = find_col(raw, ["Tên bưu cục", "Ten buu cuc", "网点名称"])
            operation_col = find_col(raw, ["Loại bốc dỡ", "Loai boc do", "装卸类型"])
            waybill_col = find_col(raw, ["Mã vận đơn", "Ma van don", "运单号"])
            packages_col = find_col(raw, ["Tổng số kiện", "Số kiện", "件数", "Packages"])
            weight_col = find_col(raw, ["Trọng lượng tính cước (kg)", "Trọng lượng tính cước", "重量", "Weight", "Trọng lượng thực tế"])

            if not scan_col or not operation_col:
                st.error("File theo mẫu Sheet2 cần có cột 'Tên bưu cục' và 'Loại bốc dỡ'.")
            else:
                locations = sorted(raw[scan_col].dropna().astype(str).str.strip().unique().tolist())
                locations = [x for x in locations if x and x.lower() != "nan"]
                if locations:
                    default_idx = locations.index("HOCHIMINH CENTER") if "HOCHIMINH CENTER" in locations else 0
                    warehouse = st.selectbox("Chọn kho (theo cột Tên bưu cục)", locations, index=default_idx, key="warehouse_to_save")
                    st.caption("Quy tắc Sheet2: Bốc hàng bưu cục = Xuất kho; Dỡ hàng tuyến chính = Nhập kho.")
                    inbound, outbound, error = warehouse_reports(raw, warehouse)
                    if error:
                        st.error(error)
                    else:
                        a, b = st.columns(2)
                        a.metric("Số dòng nhập vào kho", len(inbound))
                        b.metric("Số dòng xuất khỏi kho", len(outbound))
                        tab1, tab2, tab3 = st.tabs(["Xem trước nhập", "Xem trước xuất", "Dữ liệu gốc"])
                        with tab1:
                            st.dataframe(make_summary(inbound), use_container_width=True, hide_index=True)
                        with tab2:
                            st.dataframe(make_summary(outbound), use_container_width=True, hide_index=True)
                        with tab3:
                            st.dataframe(raw, use_container_width=True, hide_index=True)

                        if st.button("💾 Lưu dữ liệu nhập – xuất vào kho dữ liệu", type="primary", use_container_width=True):
                            rows_to_save = []
                            for txn_type, frame in [("Nhập", inbound), ("Xuất", outbound)]:
                                for _, record in frame.iterrows():
                                    row_dict = {str(k): (None if pd.isna(v) else v) for k, v in record.to_dict().items()}
                                    waybill = str(record[waybill_col]).strip() if waybill_col and pd.notna(record[waybill_col]) else ""
                                    if not waybill:
                                        waybill = "CHUA_CO_MVD"
                                    packages = pd.to_numeric(record[packages_col], errors="coerce") if packages_col else 0
                                    weight = pd.to_numeric(record[weight_col], errors="coerce") if weight_col else 0
                                    packages = 0.0 if pd.isna(packages) else float(packages)
                                    weight = 0.0 if pd.isna(weight) else float(weight)
                                    row_json = json.dumps(row_dict, ensure_ascii=False, default=str, sort_keys=True)
                                    fingerprint = hashlib.sha256(f"{txn_type}|{warehouse}|{row_json}".encode("utf-8")).hexdigest()
                                    rows_to_save.append((txn_type, warehouse, waybill, packages, weight, row_json, fingerprint))
                            with db() as conn:
                                cur = conn.execute(
                                    "INSERT INTO import_batches (file_name, warehouse, total_rows) VALUES (?, ?, ?)",
                                    (uploaded.name, warehouse, len(rows_to_save)),
                                )
                                batch_id = cur.lastrowid
                                before = conn.total_changes
                                conn.executemany("""INSERT OR IGNORE INTO inventory_transactions
                                    (batch_id, transaction_type, warehouse, waybill, packages, weight, row_data, source_key)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                    [(batch_id, typ, wh, wb, pkg, wt, data, key)
                                     for typ, wh, wb, pkg, wt, data, key in rows_to_save])
                                inserted = conn.total_changes - before
                                conn.execute("UPDATE import_batches SET inserted_rows=? WHERE id=?", (inserted, batch_id))
                                conn.commit()
                            st.success(f"Đã lưu {inserted:,}/{len(rows_to_save):,} dòng mới. Dòng trùng dữ liệu đã được bỏ qua.")
                            st.rerun()
                else:
                    st.warning("Không tìm thấy tên kho trong cột 'Tên bưu cục'.")
        except Exception as exc:
            st.error(f"Không thể đọc hoặc lưu file Excel: {exc}")

    st.divider()
    st.subheader("Dữ liệu đã lưu và tồn kho hiện tại")
    saved = read_table("SELECT * FROM inventory_transactions ORDER BY imported_at DESC, id DESC")
    if saved.empty:
        st.info("Chưa có dữ liệu nhập – xuất được lưu. Hãy tải Excel và nhấn nút lưu ở phía trên.")
    else:
        warehouses = sorted(saved["warehouse"].dropna().unique().tolist())
        selected_warehouse = st.selectbox("Lọc theo kho", warehouses, key="saved_inventory_warehouse")
        wh_data = saved[saved["warehouse"] == selected_warehouse].copy()
        inbound_saved = wh_data[wh_data["transaction_type"] == "Nhập"]
        outbound_saved = wh_data[wh_data["transaction_type"] == "Xuất"]
        total_in_packages = inbound_saved["packages"].sum()
        total_out_packages = outbound_saved["packages"].sum()
        total_in_weight = inbound_saved["weight"].sum()
        total_out_weight = outbound_saved["weight"].sum()
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Tổng kiện nhập", f"{total_in_packages:,.0f}")
        m2.metric("Tổng kiện xuất", f"{total_out_packages:,.0f}")
        m3.metric("Tồn kiện", f"{total_in_packages-total_out_packages:,.0f}")
        m4.metric("Tồn trọng lượng (kg)", f"{total_in_weight-total_out_weight:,.2f}")

        detail = wh_data.groupby("waybill", dropna=False).agg(
            So_lan_nhap=("transaction_type", lambda s: int((s == "Nhập").sum())),
            So_lan_xuat=("transaction_type", lambda s: int((s == "Xuất").sum())),
            Tong_kien_nhap=("packages", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Nhập"].sum())),
            Tong_kien_xuat=("packages", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Xuất"].sum())),
            Tong_kg_nhap=("weight", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Nhập"].sum())),
            Tong_kg_xuat=("weight", lambda s: float(s[wh_data.loc[s.index, "transaction_type"] == "Xuất"].sum())),
        ).reset_index()
        detail["Tồn kiện"] = detail["Tong_kien_nhap"] - detail["Tong_kien_xuat"]
        detail["Tồn kg"] = detail["Tong_kg_nhap"] - detail["Tong_kg_xuat"]
        detail = detail.rename(columns={"waybill": "Mã vận đơn"})
        st.markdown("#### Tồn kho chi tiết theo mã vận đơn")
        st.dataframe(detail, use_container_width=True, hide_index=True)
        with st.expander("Lịch sử giao dịch đã lưu"):
            st.dataframe(wh_data[["imported_at", "transaction_type", "waybill", "packages", "weight", "batch_id"]], use_container_width=True, hide_index=True)
        st.download_button(
            "⬇️ Xuất báo cáo nhập – xuất – tồn",
            data=excel_download({"Ton_theo_ma_van_don": detail, "Giao_dich": wh_data}),
            file_name=f"bao_cao_nhap_xuat_ton_{date.today().isoformat()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

elif page == "Lịch xuất xe 2 tấn":
    st.subheader("Lịch điều phối xe 2 tấn")
    with st.expander("➕ Tạo lịch xuất xe", expanded=True):
        stop_count = st.number_input("Số điểm lấy/giao hàng của chuyến này", min_value=1, max_value=20, value=2, step=1, key="trip_stop_count")
        with st.form("new_trip", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            trip_date = c1.date_input("Ngày xuất xe", value=date.today())
            departure = c2.time_input("Giờ xuất dự kiến", value=time(8, 0))
            plate = c3.text_input("Biển số xe")
            c4, c5 = st.columns(2)
            driver_options = staff[staff["role"].str.contains("tài xế|tai xe|driver", case=False, na=False)]["full_name"].tolist() if not staff.empty else []
            driver = c4.selectbox("Tài xế", ["Chưa phân công"] + driver_options)
            driver_phone = c5.text_input("Số điện thoại tài xế")
            c6, c7 = st.columns(2)
            route = c6.text_input("Tuyến đường / điểm giao nhận")
            coordinator = c7.text_input("Người điều phối")
            c8, c9 = st.columns(2)
            packages = c8.number_input("Số kiện", min_value=0, step=1)
            weight = c9.number_input("Trọng lượng (kg)", min_value=0.0, step=10.0)
            note = st.text_area("Ghi chú chung của chuyến xe")
            st.markdown("##### Các điểm lấy hàng / giao hàng")
            st.caption("Mỗi điểm có thể gắn nhiều mã vận đơn. Nhập nhiều mã bằng cách xuống dòng hoặc phân cách bằng dấu phẩy.")
            stop_rows = []
            for stop_no in range(int(stop_count)):
                st.markdown(f"**Điểm {stop_no + 1}**")
                s1, s2 = st.columns([1, 2])
                stop_type = s1.selectbox("Loại điểm", ["Lấy hàng", "Giao hàng"], key=f"trip_stop_type_{stop_no}")
                stop_location = s2.text_input("Địa chỉ / tên điểm", key=f"trip_stop_location_{stop_no}")
                waybills = st.text_area("Mã vận đơn tại điểm này", height=68, key=f"trip_stop_waybills_{stop_no}", placeholder="VD: ZTO123456\nZTO123457")
                stop_note = st.text_input("Ghi chú điểm", key=f"trip_stop_note_{stop_no}")
                stop_rows.append((stop_no + 1, stop_type, stop_location.strip(), waybills.strip(), stop_note.strip()))
            submitted = st.form_submit_button("Lưu lịch xe", type="primary", use_container_width=True)
            if submitted:
                missing_locations = [str(i) for i, row in enumerate(stop_rows, start=1) if not row[2]]
                if not plate.strip():
                    st.error("Vui lòng nhập biển số xe.")
                elif missing_locations:
                    st.error("Vui lòng nhập địa chỉ/tên cho điểm: " + ", ".join(missing_locations))
                else:
                    with db() as conn:
                        cursor = conn.execute("""INSERT INTO trips
                            (trip_date, departure_time, vehicle_plate, driver_name, driver_phone, route,
                             cargo_packages, cargo_weight, coordinator, note)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (trip_date.isoformat(), departure.strftime("%H:%M"), plate.strip().upper(),
                             "" if driver == "Chưa phân công" else driver, driver_phone, route,
                             int(packages), float(weight), coordinator, note))
                        trip_id = cursor.lastrowid
                        conn.executemany("""INSERT INTO trip_stops
                            (trip_id, sequence_no, stop_type, location, waybill_codes, note)
                            VALUES (?, ?, ?, ?, ?, ?)""",
                            [(trip_id, seq, kind, location, codes, stop_note)
                             for seq, kind, location, codes, stop_note in stop_rows])
                        conn.commit()
                    st.success(f"Đã lưu chuyến xe và {len(stop_rows)} điểm lấy/giao hàng.")
                    st.rerun()

    trips = read_table("SELECT * FROM trips ORDER BY trip_date DESC, departure_time")
    if not trips.empty:
        f1, f2 = st.columns(2)
        start = f1.date_input("Từ ngày", value=date.today() - timedelta(days=7), key="trip_from")
        end = f2.date_input("Đến ngày", value=date.today(), key="trip_to")
        view = trips[(trips["trip_date"] >= start.isoformat()) & (trips["trip_date"] <= end.isoformat())]
        st.dataframe(view, use_container_width=True, hide_index=True)
        st.markdown("#### Chi tiết điểm lấy/giao và mã vận đơn")
        visible_ids = view["id"].astype(int).tolist()
        if visible_ids:
            placeholders = ",".join(["?"] * len(visible_ids))
            with db() as conn:
                stop_details = pd.read_sql_query(
                    f"""SELECT ts.trip_id AS 'Mã chuyến', t.trip_date AS 'Ngày xe',
                               t.vehicle_plate AS 'Biển số', ts.sequence_no AS 'Thứ tự điểm',
                               ts.stop_type AS 'Loại điểm', ts.location AS 'Địa điểm',
                               ts.waybill_codes AS 'Mã vận đơn', ts.note AS 'Ghi chú'
                        FROM trip_stops ts JOIN trips t ON t.id=ts.trip_id
                        WHERE ts.trip_id IN ({placeholders})
                        ORDER BY ts.trip_id, ts.sequence_no""",
                    conn, params=visible_ids)
            if stop_details.empty:
                st.info("Các chuyến cũ chưa có thông tin điểm lấy/giao. Có thể tạo chuyến mới để nhập nhiều điểm và mã vận đơn.")
            else:
                st.dataframe(stop_details, use_container_width=True, hide_index=True)
                st.download_button(
                    "⬇️ Xuất chi tiết điểm và mã vận đơn",
                    excel_download({"Chi_tiet_diem": stop_details}),
                    "chi_tiet_diem_ma_van_don.xlsx",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
        st.markdown("#### Cập nhật trạng thái chuyến")
        trip_ids = view["id"].tolist()
        if trip_ids:
            selected_trip = st.selectbox("Chọn mã chuyến", trip_ids, format_func=lambda x: f"Chuyến #{x} – {view.loc[view.id == x, 'vehicle_plate'].iloc[0]}")
            current_status = view.loc[view.id == selected_trip, "status"].iloc[0]
            new_status = st.selectbox("Trạng thái mới", STATUSES, index=STATUSES.index(current_status) if current_status in STATUSES else 0)
            if st.button("Cập nhật trạng thái chuyến"):
                execute("UPDATE trips SET status=? WHERE id=?", (new_status, int(selected_trip)))
                st.success("Đã cập nhật trạng thái.")
                st.rerun()

            st.markdown("#### Xóa lịch xe")
            st.warning("Xóa lịch xe sẽ xóa luôn các điểm lấy/giao và mã vận đơn đã lưu trong chuyến này.")
            confirm_delete = st.checkbox(
                f"Tôi xác nhận muốn xóa chuyến #{selected_trip}",
                key=f"confirm_delete_trip_{selected_trip}",
            )
            if st.button("🗑️ Xóa lịch xe đã chọn", type="secondary", disabled=not confirm_delete):
                with db() as conn:
                    conn.execute("DELETE FROM trip_stops WHERE trip_id=?", (int(selected_trip),))
                    conn.execute("DELETE FROM trips WHERE id=?", (int(selected_trip),))
                    conn.commit()
                st.success(f"Đã xóa chuyến xe #{selected_trip}.")
                st.rerun()

            st.markdown("#### Chỉnh sửa lịch xe đã tạo")
            selected_row = view[view["id"] == selected_trip].iloc[0]
            existing_stops = read_table(
                "SELECT * FROM trip_stops WHERE trip_id=? ORDER BY sequence_no",
                (int(selected_trip),),
            )
            default_stop_count = max(1, len(existing_stops))
            edit_stop_count = st.number_input(
                "Số điểm lấy/giao hàng cần có",
                min_value=1,
                max_value=20,
                value=default_stop_count,
                step=1,
                key=f"edit_stop_count_{selected_trip}",
            )
            edit_driver_options = staff[staff["role"].str.contains(
                "tài xế|tai xe|driver", case=False, na=False
            )]["full_name"].tolist() if not staff.empty else []
            current_driver = selected_row["driver_name"] or "Chưa phân công"
            if current_driver != "Chưa phân công" and current_driver not in edit_driver_options:
                edit_driver_options = [current_driver] + edit_driver_options
            edit_driver_options = ["Chưa phân công"] + [
                name for name in edit_driver_options if name != "Chưa phân công"
            ]

            with st.form(f"edit_trip_form_{selected_trip}"):
                st.caption("Có thể thay đổi thông tin xe, tài xế, tuyến đường, số kiện, trọng lượng, các điểm lấy/giao và mã vận đơn.")
                e1, e2, e3 = st.columns(3)
                edit_date = e1.date_input(
                    "Ngày xuất xe",
                    value=date.fromisoformat(str(selected_row["trip_date"])),
                    key=f"edit_date_{selected_trip}",
                )
                edit_departure = e2.time_input(
                    "Giờ xuất dự kiến",
                    value=time.fromisoformat(str(selected_row["departure_time"])),
                    key=f"edit_departure_{selected_trip}",
                )
                edit_plate = e3.text_input(
                    "Biển số xe",
                    value=str(selected_row["vehicle_plate"] or ""),
                    key=f"edit_plate_{selected_trip}",
                )
                e4, e5 = st.columns(2)
                edit_driver = e4.selectbox(
                    "Tài xế",
                    edit_driver_options,
                    index=edit_driver_options.index(current_driver),
                    key=f"edit_driver_{selected_trip}",
                )
                edit_phone = e5.text_input(
                    "Số điện thoại tài xế",
                    value=str(selected_row["driver_phone"] or ""),
                    key=f"edit_phone_{selected_trip}",
                )
                e6, e7 = st.columns(2)
                edit_route = e6.text_input(
                    "Tuyến đường / điểm giao nhận",
                    value=str(selected_row["route"] or ""),
                    key=f"edit_route_{selected_trip}",
                )
                edit_coordinator = e7.text_input(
                    "Người điều phối",
                    value=str(selected_row["coordinator"] or ""),
                    key=f"edit_coordinator_{selected_trip}",
                )
                e8, e9 = st.columns(2)
                edit_packages = e8.number_input(
                    "Số kiện",
                    min_value=0,
                    step=1,
                    value=int(selected_row["cargo_packages"] or 0),
                    key=f"edit_packages_{selected_trip}",
                )
                edit_weight = e9.number_input(
                    "Trọng lượng (kg)",
                    min_value=0.0,
                    step=10.0,
                    value=float(selected_row["cargo_weight"] or 0),
                    key=f"edit_weight_{selected_trip}",
                )
                edit_note = st.text_area(
                    "Ghi chú chung của chuyến xe",
                    value=str(selected_row["note"] or ""),
                    key=f"edit_note_{selected_trip}",
                )
                edited_stop_rows = []
                for stop_no in range(int(edit_stop_count)):
                    old_stop = existing_stops.iloc[stop_no] if stop_no < len(existing_stops) else None
                    old_kind = str(old_stop["stop_type"]) if old_stop is not None else "Lấy hàng"
                    old_location = str(old_stop["location"]) if old_stop is not None else ""
                    old_codes = str(old_stop["waybill_codes"] or "") if old_stop is not None else ""
                    old_stop_note = str(old_stop["note"] or "") if old_stop is not None else ""
                    st.markdown(f"**Điểm {stop_no + 1}**")
                    es1, es2 = st.columns([1, 2])
                    edit_kind = es1.selectbox(
                        "Loại điểm",
                        ["Lấy hàng", "Giao hàng"],
                        index=0 if old_kind == "Lấy hàng" else 1,
                        key=f"edit_stop_kind_{selected_trip}_{stop_no}",
                    )
                    edit_location = es2.text_input(
                        "Địa chỉ / tên điểm",
                        value=old_location,
                        key=f"edit_stop_location_{selected_trip}_{stop_no}",
                    )
                    edit_codes = st.text_area(
                        "Mã vận đơn tại điểm này",
                        value=old_codes,
                        height=68,
                        key=f"edit_stop_codes_{selected_trip}_{stop_no}",
                    )
                    edit_stop_note = st.text_input(
                        "Ghi chú điểm",
                        value=old_stop_note,
                        key=f"edit_stop_note_{selected_trip}_{stop_no}",
                    )
                    edited_stop_rows.append((
                        stop_no + 1, edit_kind, edit_location.strip(),
                        edit_codes.strip(), edit_stop_note.strip()
                    ))
                save_edit = st.form_submit_button(
                    "💾 Lưu chỉnh sửa lịch xe",
                    type="primary",
                    use_container_width=True,
                )
                if save_edit:
                    missing_edit_locations = [
                        str(i) for i, row in enumerate(edited_stop_rows, start=1)
                        if not row[2]
                    ]
                    if not edit_plate.strip():
                        st.error("Vui lòng nhập biển số xe.")
                    elif missing_edit_locations:
                        st.error("Vui lòng nhập địa chỉ/tên cho điểm: " + ", ".join(missing_edit_locations))
                    else:
                        with db() as conn:
                            conn.execute("""UPDATE trips SET
                                trip_date=?, departure_time=?, vehicle_plate=?,
                                driver_name=?, driver_phone=?, route=?,
                                cargo_packages=?, cargo_weight=?, coordinator=?, note=?
                                WHERE id=?""",
                                (
                                    edit_date.isoformat(),
                                    edit_departure.strftime("%H:%M"),
                                    edit_plate.strip().upper(),
                                    "" if edit_driver == "Chưa phân công" else edit_driver,
                                    edit_phone.strip(),
                                    edit_route.strip(),
                                    int(edit_packages),
                                    float(edit_weight),
                                    edit_coordinator.strip(),
                                    edit_note.strip(),
                                    int(selected_trip),
                                ),
                            )
                            conn.execute("DELETE FROM trip_stops WHERE trip_id=?", (int(selected_trip),))
                            conn.executemany("""INSERT INTO trip_stops
                                (trip_id, sequence_no, stop_type, location, waybill_codes, note)
                                VALUES (?, ?, ?, ?, ?, ?)""",
                                [
                                    (int(selected_trip), seq, kind, location, codes, stop_note)
                                    for seq, kind, location, codes, stop_note in edited_stop_rows
                                ],
                            )
                            conn.commit()
                        st.success(f"Đã cập nhật lịch xe #{selected_trip} và {len(edited_stop_rows)} điểm lấy/giao.")
                        st.rerun()
        st.download_button("⬇️ Xuất lịch xe Excel", excel_download({"Lich_xe": view}), "lich_xe_2_tan.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    else:
        st.info("Chưa có lịch xe. Hãy tạo lịch ở biểu mẫu phía trên.")

elif page == "Nhân viên & ca làm":
    st.subheader("Quản lý nhân viên kho và tài xế")
    with st.expander("➕ Thêm nhân viên", expanded=True):
        with st.form("new_staff", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            full_name = c1.text_input("Họ và tên")
            role = c2.selectbox("Bộ phận", ["Nhân viên kho", "Tài xế", "Điều phối", "Quản lý kho", "Khác"])
            phone = c3.text_input("Số điện thoại")
            add_staff = st.form_submit_button("Thêm nhân viên", type="primary")
            if add_staff:
                if full_name.strip():
                    execute("INSERT INTO staff (full_name, role, phone) VALUES (?, ?, ?)", (full_name.strip(), role, phone.strip()))
                    st.success("Đã thêm nhân viên.")
                    st.rerun()
                else:
                    st.error("Vui lòng nhập họ tên.")
    staff = read_table("SELECT * FROM staff WHERE active=1 ORDER BY full_name")
    if not staff.empty:
        st.markdown("#### Danh sách nhân viên")
        st.dataframe(staff[["id", "full_name", "role", "phone"]], use_container_width=True, hide_index=True)

        st.markdown("#### Xếp lịch làm việc")
        with st.form("new_shift", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            work_date = c1.date_input("Ngày làm việc", value=date.today())
            person_id = c2.selectbox("Nhân viên", staff["id"].tolist(),
                                     format_func=lambda x: staff.loc[staff.id == x, "full_name"].iloc[0])
            shift_name = c3.selectbox("Ca làm", SHIFT_NAMES)
            c4, c5 = st.columns(2)
            start_time = c4.time_input("Giờ bắt đầu", value=time(8, 0))
            end_time = c5.time_input("Giờ kết thúc", value=time(17, 0))
            shift_note = st.text_input("Ghi chú phân ca")
            add_shift = st.form_submit_button("Lưu lịch làm việc", type="primary")
            if add_shift:
                if end_time <= start_time:
                    st.error("Giờ kết thúc phải sau giờ bắt đầu (ca qua đêm cần nhập theo quy ước riêng).")
                else:
                    execute("""INSERT INTO shifts (work_date, staff_id, shift_name, start_time, end_time, note)
                               VALUES (?, ?, ?, ?, ?, ?)""",
                            (work_date.isoformat(), int(person_id), shift_name,
                             start_time.strftime("%H:%M"), end_time.strftime("%H:%M"), shift_note))
                    st.success("Đã xếp lịch làm việc.")
                    st.rerun()
    else:
        st.info("Chưa có nhân viên. Hãy thêm nhân viên kho và tài xế trước.")

    shifts = read_table("""SELECT s.*, p.full_name, p.role FROM shifts s
                           JOIN staff p ON p.id=s.staff_id
                           ORDER BY s.work_date DESC, s.start_time""")
    st.markdown("#### Lịch làm việc và chấm công")
    if not shifts.empty:
        filter_date = st.date_input("Ngày xem lịch", value=date.today(), key="shift_filter")
        day_shifts = shifts[shifts["work_date"] == filter_date.isoformat()]
        st.dataframe(day_shifts[["id", "full_name", "role", "shift_name", "start_time", "end_time", "check_in", "check_out", "status"]],
                     use_container_width=True, hide_index=True)
        if not day_shifts.empty:
            shift_id = st.selectbox("Chọn lịch cần cập nhật chấm công", day_shifts["id"].tolist(), key="attendance_shift")
            selected = day_shifts[day_shifts["id"] == shift_id].iloc[0]
            a, b = st.columns(2)
            checkin = a.time_input("Giờ vào thực tế", value=time.fromisoformat(selected["check_in"]) if selected["check_in"] else time(8, 0))
            checkout = b.time_input("Giờ ra thực tế", value=time.fromisoformat(selected["check_out"]) if selected["check_out"] else time(17, 0))
            if st.button("Lưu chấm công"):
                execute("UPDATE shifts SET check_in=?, check_out=?, status=? WHERE id=?",
                        (checkin.strftime("%H:%M"), checkout.strftime("%H:%M"), "Đã chấm công", int(shift_id)))
                st.success("Đã lưu giờ vào/ra.")
                st.rerun()
        st.download_button("⬇️ Xuất lịch nhân sự Excel", excel_download({"Lich_nhan_su": shifts}),
                           "lich_nhan_su.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

elif page == "Báo cáo":
    st.subheader("Báo cáo tổng hợp vận hành kho")
    st.caption("Theo dõi lịch làm việc, tổng nhập – xuất kho và lịch xe theo khoảng ngày; có thể chỉnh sửa hoặc xóa lịch.")

    date_col1, date_col2 = st.columns(2)
    report_from = date_col1.date_input("Từ ngày", value=date.today().replace(day=1), key="report_from")
    report_to = date_col2.date_input("Đến ngày", value=date.today(), key="report_to")
    if report_from > report_to:
        st.error("Ngày bắt đầu không được lớn hơn ngày kết thúc.")
    else:
        start_text = report_from.isoformat()
        end_text = report_to.isoformat()

        # Lịch xe trong khoảng ngày
        report_trips = read_table(
            "SELECT * FROM trips WHERE trip_date BETWEEN ? AND ? ORDER BY trip_date, departure_time",
            (start_text, end_text),
        )
        st.markdown("### 1. Lịch xuất xe")
        if not report_trips.empty:
            t1, t2, t3 = st.columns(3)
            t1.metric("Số chuyến xe", len(report_trips))
            t2.metric("Tổng số kiện", f"{report_trips['cargo_packages'].sum():,.0f}")
            t3.metric("Tổng trọng lượng", f"{report_trips['cargo_weight'].sum():,.1f} kg")
            st.dataframe(
                report_trips[["id", "trip_date", "departure_time", "vehicle_plate", "driver_name",
                              "route", "cargo_packages", "cargo_weight", "status"]],
                use_container_width=True, hide_index=True
            )
            trip_ids = report_trips["id"].astype(int).tolist()
            edit_trip_id = st.selectbox(
                "Chọn chuyến xe để chỉnh sửa hoặc xóa",
                trip_ids,
                format_func=lambda x: f"#{x} | {report_trips.loc[report_trips.id == x, 'trip_date'].iloc[0]} | {report_trips.loc[report_trips.id == x, 'vehicle_plate'].iloc[0]}",
                key="report_edit_trip_id",
            )
            trip_row = report_trips[report_trips["id"] == edit_trip_id].iloc[0]
            with st.expander("✏️ Chỉnh sửa lịch xe", expanded=False):
                with st.form(f"report_trip_edit_{edit_trip_id}"):
                    tc1, tc2, tc3 = st.columns(3)
                    trip_edit_date = tc1.date_input("Ngày xuất xe", value=date.fromisoformat(str(trip_row["trip_date"])), key=f"r_trip_date_{edit_trip_id}")
                    trip_edit_time = tc2.time_input("Giờ xuất", value=time.fromisoformat(str(trip_row["departure_time"])), key=f"r_trip_time_{edit_trip_id}")
                    trip_edit_plate = tc3.text_input("Biển số xe", value=str(trip_row["vehicle_plate"] or ""), key=f"r_trip_plate_{edit_trip_id}")
                    tc4, tc5 = st.columns(2)
                    trip_edit_driver = tc4.text_input("Tài xế", value=str(trip_row["driver_name"] or ""), key=f"r_trip_driver_{edit_trip_id}")
                    trip_edit_route = tc5.text_input("Tuyến đường", value=str(trip_row["route"] or ""), key=f"r_trip_route_{edit_trip_id}")
                    tc6, tc7 = st.columns(2)
                    trip_edit_packages = tc6.number_input("Số kiện", min_value=0, value=int(trip_row["cargo_packages"] or 0), step=1, key=f"r_trip_pkg_{edit_trip_id}")
                    trip_edit_weight = tc7.number_input("Trọng lượng (kg)", min_value=0.0, value=float(trip_row["cargo_weight"] or 0), step=1.0, key=f"r_trip_weight_{edit_trip_id}")
                    trip_edit_status = st.selectbox("Trạng thái", STATUSES, index=STATUSES.index(trip_row["status"]) if trip_row["status"] in STATUSES else 0, key=f"r_trip_status_{edit_trip_id}")
                    trip_edit_note = st.text_input("Ghi chú", value=str(trip_row["note"] or ""), key=f"r_trip_note_{edit_trip_id}")
                    if st.form_submit_button("Lưu chỉnh sửa chuyến xe", type="primary"):
                        if not trip_edit_plate.strip():
                            st.error("Vui lòng nhập biển số xe.")
                        else:
                            execute("""UPDATE trips SET trip_date=?, departure_time=?, vehicle_plate=?,
                                driver_name=?, route=?, cargo_packages=?, cargo_weight=?, status=?, note=?
                                WHERE id=?""",
                                (trip_edit_date.isoformat(), trip_edit_time.strftime("%H:%M"),
                                 trip_edit_plate.strip().upper(), trip_edit_driver.strip(), trip_edit_route.strip(),
                                 int(trip_edit_packages), float(trip_edit_weight), trip_edit_status,
                                 trip_edit_note.strip(), int(edit_trip_id)))
                            st.success("Đã cập nhật lịch xe.")
                            st.rerun()
            confirm_trip_delete = st.checkbox("Xác nhận xóa chuyến xe đã chọn", key=f"report_confirm_trip_delete_{edit_trip_id}")
            if st.button("🗑️ Xóa chuyến xe", disabled=not confirm_trip_delete, key=f"report_delete_trip_{edit_trip_id}"):
                with db() as conn:
                    conn.execute("DELETE FROM trip_stops WHERE trip_id=?", (int(edit_trip_id),))
                    conn.execute("DELETE FROM trips WHERE id=?", (int(edit_trip_id),))
                    conn.commit()
                st.success("Đã xóa chuyến xe và các điểm lấy/giao liên quan.")
                st.rerun()
        else:
            st.info("Không có lịch xe trong khoảng ngày đã chọn.")

        st.divider()
        # Nhập xuất tồn theo ngày quét trong dữ liệu nguồn
        st.markdown("### 2. Tổng hợp nhập – xuất kho")
        inventory = read_table("SELECT * FROM inventory_transactions ORDER BY id DESC")
        if not inventory.empty:
            def get_scan_date(row):
                try:
                    payload = json.loads(row["row_data"] or "{}")
                    raw_date = payload.get("Thời gian quét") or payload.get("Ngày") or payload.get("日期")
                    parsed = pd.to_datetime(raw_date, errors="coerce")
                    if pd.notna(parsed):
                        return parsed.date().isoformat()
                except Exception:
                    pass
                return str(row["imported_at"])[:10]

            inventory["report_date"] = inventory.apply(get_scan_date, axis=1)
            inv_period = inventory[
                (inventory["report_date"] >= start_text) & (inventory["report_date"] <= end_text)
            ].copy()
            inv_period = inv_period.sort_values(["report_date", "transaction_type", "waybill"], ascending=[True, True, True])
            daily_summary = pd.DataFrame()
            monthly_summary = pd.DataFrame()
            if not inv_period.empty:
                # Tổng hợp theo ngày và tháng dựa trên ngày quét trong file Excel.
                def summarize_inventory_period(frame, period_col):
                    grouped = frame.groupby([period_col, "transaction_type"], dropna=False).agg(
                        So_giao_dich=("id", "count"),
                        Tong_kien=("packages", "sum"),
                        Tong_kg=("weight", "sum"),
                    ).reset_index()
                    wide = grouped.pivot(index=period_col, columns="transaction_type",
                                         values=["So_giao_dich", "Tong_kien", "Tong_kg"])
                    wide.columns = [f"{kind} {txn}" for kind, txn in wide.columns]
                    wide = wide.fillna(0).reset_index().sort_values(period_col)
                    return wide

                inv_period["report_month"] = pd.to_datetime(inv_period["report_date"], errors="coerce").dt.strftime("%Y-%m")
                daily_summary = summarize_inventory_period(inv_period, "report_date")
                monthly_summary = summarize_inventory_period(inv_period, "report_month")
                in_rows = inv_period[inv_period["transaction_type"] == "Nhập"]
                out_rows = inv_period[inv_period["transaction_type"] == "Xuất"]
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Tổng kiện nhập", f"{in_rows['packages'].sum():,.0f}")
                m2.metric("Tổng kiện xuất", f"{out_rows['packages'].sum():,.0f}")
                m3.metric("Trọng lượng nhập", f"{in_rows['weight'].sum():,.2f} kg")
                m4.metric("Trọng lượng xuất", f"{out_rows['weight'].sum():,.2f} kg")
                by_warehouse = inv_period.groupby(["warehouse", "transaction_type"]).agg(
                    So_giao_dich=("id", "count"), Tong_kien=("packages", "sum"), Tong_kg=("weight", "sum")
                ).reset_index()
                st.markdown("#### Tổng lượng nhập – xuất theo ngày")
                st.caption("Ngày được lấy từ cột 'Thời gian quét' trong file Excel; bảng sắp xếp từ ngày cũ đến ngày mới.")
                st.dataframe(daily_summary, use_container_width=True, hide_index=True)
                st.markdown("#### Tổng lượng nhập – xuất theo tháng")
                st.caption("Bảng tháng được sắp xếp theo thứ tự năm-tháng.")
                st.dataframe(monthly_summary, use_container_width=True, hide_index=True)
                st.markdown("#### Chi tiết nhập – xuất theo kho")
                st.dataframe(by_warehouse, use_container_width=True, hide_index=True)
                st.markdown("#### Giao dịch theo mã vận đơn (theo thứ tự ngày)")
                st.dataframe(
                    inv_period[["report_date", "warehouse", "transaction_type", "waybill", "packages", "weight", "batch_id"]],
                    use_container_width=True, hide_index=True
                )
                with st.expander("Lịch sử nhập – xuất kho"):
                    st.dataframe(inv_period, use_container_width=True, hide_index=True)
            else:
                st.info("Không có giao dịch nhập – xuất trong khoảng ngày đã chọn.")
        else:
            st.info("Chưa có dữ liệu nhập – xuất kho.")

        st.divider()
        # Lịch làm việc nhân viên
        st.markdown("### 3. Lịch làm việc nhân viên kho và tài xế")
        report_shifts = read_table("""SELECT s.*, p.full_name, p.role
            FROM shifts s JOIN staff p ON p.id=s.staff_id
            WHERE s.work_date BETWEEN ? AND ?
            ORDER BY s.work_date, s.start_time""", (start_text, end_text))
        if not report_shifts.empty:
            st.metric("Tổng ca làm trong kỳ", len(report_shifts))
            st.dataframe(
                report_shifts[["id", "work_date", "full_name", "role", "shift_name",
                               "start_time", "end_time", "check_in", "check_out", "status", "note"]],
                use_container_width=True, hide_index=True
            )
            shift_ids = report_shifts["id"].astype(int).tolist()
            edit_shift_id = st.selectbox(
                "Chọn ca làm để chỉnh sửa hoặc xóa",
                shift_ids,
                format_func=lambda x: f"#{x} | {report_shifts.loc[report_shifts.id == x, 'work_date'].iloc[0]} | {report_shifts.loc[report_shifts.id == x, 'full_name'].iloc[0]}",
                key="report_edit_shift_id",
            )
            shift_row = report_shifts[report_shifts["id"] == edit_shift_id].iloc[0]
            active_staff = read_table("SELECT id, full_name FROM staff WHERE active=1 ORDER BY full_name")
            with st.expander("✏️ Chỉnh sửa lịch làm việc", expanded=False):
                with st.form(f"report_shift_edit_{edit_shift_id}"):
                    sc1, sc2, sc3 = st.columns(3)
                    shift_edit_date = sc1.date_input("Ngày làm việc", value=date.fromisoformat(str(shift_row["work_date"])), key=f"r_shift_date_{edit_shift_id}")
                    staff_ids = active_staff["id"].astype(int).tolist()
                    current_staff_id = int(shift_row["staff_id"])
                    if current_staff_id not in staff_ids:
                        staff_ids.append(current_staff_id)
                    shift_edit_staff = sc2.selectbox(
                        "Nhân viên", staff_ids,
                        index=staff_ids.index(current_staff_id),
                        format_func=lambda x: active_staff.loc[active_staff.id == x, "full_name"].iloc[0] if x in active_staff["id"].values else f"Nhân viên #{x}",
                        key=f"r_shift_staff_{edit_shift_id}"
                    )
                    shift_edit_name = sc3.selectbox("Ca làm", SHIFT_NAMES, index=SHIFT_NAMES.index(shift_row["shift_name"]) if shift_row["shift_name"] in SHIFT_NAMES else 0, key=f"r_shift_name_{edit_shift_id}")
                    sc4, sc5 = st.columns(2)
                    shift_edit_start = sc4.time_input("Giờ bắt đầu", value=time.fromisoformat(str(shift_row["start_time"])), key=f"r_shift_start_{edit_shift_id}")
                    shift_edit_end = sc5.time_input("Giờ kết thúc", value=time.fromisoformat(str(shift_row["end_time"])), key=f"r_shift_end_{edit_shift_id}")
                    shift_edit_note = st.text_input("Ghi chú", value=str(shift_row["note"] or ""), key=f"r_shift_note_{edit_shift_id}")
                    if st.form_submit_button("Lưu chỉnh sửa lịch làm việc", type="primary"):
                        if shift_edit_end <= shift_edit_start:
                            st.error("Giờ kết thúc phải sau giờ bắt đầu.")
                        else:
                            execute("""UPDATE shifts SET work_date=?, staff_id=?, shift_name=?,
                                start_time=?, end_time=?, note=? WHERE id=?""",
                                (shift_edit_date.isoformat(), int(shift_edit_staff), shift_edit_name,
                                 shift_edit_start.strftime("%H:%M"), shift_edit_end.strftime("%H:%M"),
                                 shift_edit_note.strip(), int(edit_shift_id)))
                            st.success("Đã cập nhật lịch làm việc.")
                            st.rerun()
            confirm_shift_delete = st.checkbox("Xác nhận xóa ca làm đã chọn", key=f"report_confirm_shift_delete_{edit_shift_id}")
            if st.button("🗑️ Xóa ca làm", disabled=not confirm_shift_delete, key=f"report_delete_shift_{edit_shift_id}"):
                execute("DELETE FROM shifts WHERE id=?", (int(edit_shift_id),))
                st.success("Đã xóa ca làm.")
                st.rerun()
        else:
            st.info("Không có lịch làm việc trong khoảng ngày đã chọn.")

        # Xuất file báo cáo của đúng khoảng ngày
        report_sheets = {}
        if not report_trips.empty:
            report_sheets["Lich_xe"] = report_trips
        if not report_shifts.empty:
            report_sheets["Lich_nhan_su"] = report_shifts
        if not inventory.empty:
            export_inventory = inventory[
                (inventory["report_date"] >= start_text) & (inventory["report_date"] <= end_text)
            ]
            if not export_inventory.empty:
                report_sheets["Nhap_xuat_kho"] = export_inventory
                if "daily_summary" in locals() and not daily_summary.empty:
                    report_sheets["Tong_hop_theo_ngay"] = daily_summary
                if "monthly_summary" in locals() and not monthly_summary.empty:
                    report_sheets["Tong_hop_theo_thang"] = monthly_summary
        if report_sheets:
            st.download_button(
                "⬇️ Tải báo cáo tổng hợp Excel",
                data=excel_download(report_sheets),
                file_name=f"bao_cao_van_hanh_{start_text}_{end_text}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

st.divider()
st.caption("Lưu ý dữ liệu: phiên bản hiện tại lưu lịch xe, nhân viên và chấm công trong SQLite tại thư mục ứng dụng. Với Streamlit Community Cloud, bộ nhớ tệp có thể bị làm mới khi ứng dụng khởi động lại hoặc triển khai lại; để lưu dữ liệu lâu dài và nhiều người dùng đồng thời, nên kết nối cơ sở dữ liệu ngoài như Supabase/PostgreSQL.")
