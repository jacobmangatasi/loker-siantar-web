from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html.parser import HTMLParser
import io
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, Response, render_template_string, request, send_file
from jobspy import scrape_jobs
import pandas as pd

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

app = Flask(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

TARGET_KEYWORDS = [
    "it", "informatika", "developer", "data", "admin", "staff",
    "management trainee", "mt", "operasional", "retail", "fresh graduate",
    "komputer", "sistem", "supervisor", "coordinator", "front desk",
    "operator", "gudang", "collection", "data entry",
]

LOKASI_UTAMA = [
    "pematangsiantar", "pematang siantar", "siantar",
    "simalungun", "perdagangan", "tanah jawa", "parapat",
]

LOKASI_SEKUNDER = [
    "north sumatra", "sumatera utara", "sumut",
    "medan", "deli serdang", "remote", "hybrid",
]

LOKASI_PENGECUALIAN = [
    "jakarta", "bandung", "surabaya", "tangerang",
    "bekasi", "depok", "bali", "yogyakarta", "semarang", "makassar",
]

LINK_KARIR_UTAMA = [
    "https://karir.bca.co.id/",
    "https://career.astra.co.id/lowongan",
    "https://careers.telkom.co.id/",
    "https://e-recruitment.bri.co.id",
    "https://career.indofood.com/",
    "https://career.indomaretgroup.com/",
    "https://wingscareer.com",
    "https://careers.shopee.co.id",
    "https://www.grab.careers/en/jobs/",
]

SUMBER_PORTAL = [
    ("google_jobs", "https://www.google.com/search?q=info+loker+pematang+siantar&ibp=htl;jobs"),
    ("google_jobs", "https://www.google.com/search?q=lowongan+kerja+Pematangsiantar&ibp=htl;jobs"),
    ("portal_web", "https://karirhub.kemnaker.go.id/lowongan-dalam-negeri?search=Pematangsiantar"),
    ("portal_web", "https://glints.com/id/opportunities/jobs/explore?keyword=&locationName=Pematangsiantar"),
    ("portal_web", "https://www.kitalulus.com/lowongan-kerja/pematangsiantar"),
    ("portal_web", "https://id.indeed.com/jobs?q=lowongan&l=Pematangsiantar"),
]

SSL_LONGGAR = ssl.create_default_context()
SSL_LONGGAR.check_hostname = False
SSL_LONGGAR.verify_mode = ssl.CERT_NONE

CACHE_HASIL: dict = {"updated_at": None, "rows": []}


class EkstrakJudulDanTeks(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip = False
        self._in_title = False
        self._title_parts: list[str] = []
        self.potongan_teks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        if tag in ("script", "style", "noscript"):
            self._skip = True
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str):
        if tag in ("script", "style", "noscript"):
            self._skip = False
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data: str):
        if self._skip:
            return
        bersih = " ".join(data.split()).strip()
        if not bersih:
            return
        if self._in_title:
            self._title_parts.append(bersih)
        self.potongan_teks.append(bersih)

    def judul(self) -> str:
        return " ".join(" ".join(self._title_parts).split()).strip()

    def teks(self) -> str:
        return " ".join(self.potongan_teks).lower()


def ambil_html_aman(url: str, timeout: int = 4) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    req = urllib.request.Request(url, headers=headers)
    for ctx in (None, SSL_LONGGAR):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw = resp.read(1_000_000)
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 410, 429, 500, 502, 503, 504):
                raise RuntimeError(f"HTTP {e.code}") from e
            if ctx is SSL_LONGGAR:
                raise RuntimeError(f"HTTP {e.code}") from e
        except Exception:
            if ctx is SSL_LONGGAR:
                raise RuntimeError("gagal memuat")
    raise RuntimeError("gagal memuat")


def cek_sumber_web(label_sumber: str, url: str, hari_ini: str) -> list[dict]:
    domain = urllib.parse.urlparse(url).netloc or url
    temuan: list[dict] = []
    try:
        html = ambil_html_aman(url, timeout=4)
        parser = EkstrakJudulDanTeks()
        parser.feed(html)
        teks_hal = parser.teks()
        judul_hal = parser.judul()
        cocok = [k for k in LOKASI_UTAMA if k in teks_hal]
        if cocok:
            judul = f"{judul_hal} ({', '.join(cocok)})" if judul_hal else f"Info Siantar ({domain})"
            temuan.append({
                "site": label_sumber,
                "title": judul[:140],
                "company": domain,
                "location": ", ".join(cocok).title(),
                "date_posted": hari_ini,
                "job_url": url,
            })
    except Exception:
        pass
    return temuan


def klasifikasi_sumber(situs_val: str) -> str:
    s = str(situs_val or "").lower().strip()
    if s in ("linkedin", "seek", "indeed", "glints", "kitalulus", "karirhub_kemnaker"):
        return "job_board"
    if s in ("google", "google_jobs"):
        return "google_jobs"
    if s == "karir_perusahaan":
        return "karir_perusahaan"
    return "portal_web"


def tandai_kesegaran(tgl_val) -> str:
    if pd.isna(tgl_val) or str(tgl_val).strip() == "":
        return "TIDAK_ADA_TANGGAL"
    try:
        tgl_dt = pd.to_datetime(tgl_val).date()
        selisih = (datetime.now().date() - tgl_dt).days
        if selisih <= 7:
            return "TERBARU_7_HARI"
        if selisih <= 14:
            return "TERBARU_14_HARI"
        return "LEBIH_14_HARI"
    except Exception:
        return "TIDAK_ADA_TANGGAL"


def hitung_skor(row) -> int:
    lokasi_str = str(row.get("location", "")).lower()
    teks = f"{row.get('title', '')} {lokasi_str} {row.get('company', '')}".lower()
    skor = 0

    if any(k in teks for k in LOKASI_UTAMA):
        skor += 4
    elif any(k in teks for k in LOKASI_SEKUNDER):
        skor += 2

    if any(k in teks for k in TARGET_KEYWORDS):
        skor += 2

    kesegaran = row.get("kesegaran", "")
    if kesegaran == "TERBARU_7_HARI":
        skor += 2
    elif kesegaran == "TERBARU_14_HARI":
        skor += 1

    if any(kota in lokasi_str for kota in LOKASI_PENGECUALIAN):
        skor -= 6

    return skor


def kirim_ringkasan_telegram(df_prioritas: pd.DataFrame):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID or df_prioritas.empty:
        return
    top_rows = df_prioritas.head(10)
    lines = [f"Update Loker Siantar ({len(df_prioritas)} prioritas):\n"]
    for _, r in top_rows.iterrows():
        lines.append(
            f"• {r.get('title', '-')} — {r.get('company', '-')}\n"
            f"  {r.get('location', '-')} | Skor {r.get('skor', 0)}\n"
            f"  {r.get('job_url', '')}\n"
        )
    pesan = "\n".join(lines)[:3900]
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode(
        {"chat_id": TELEGRAM_CHAT_ID, "text": pesan, "disable_web_page_preview": "true"}
    ).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception:
        pass


def jalankan_scan(kirim_notif: bool = False) -> list[dict]:
    kumpulan_df = []
    pencarian = [
        ("seek", "Indonesia", "Pematangsiantar", None),
        ("seek", "Indonesia", "Simalungun", None),
        ("linkedin", "North Sumatra, Indonesia", "Pematangsiantar", None),
        ("google", "Indonesia", "info loker pematang siantar", "info loker pematang siantar"),
    ]

    for situs, loc, term, g_term in pencarian:
        try:
            kwargs = {
                "site_name": [situs],
                "search_term": term,
                "location": loc,
                "country_indeed": "Indonesia",
                "results_wanted": 25,
                "hours_old": 720,
            }
            if g_term:
                kwargs["google_search_term"] = g_term
            df_s = scrape_jobs(**kwargs)
            if df_s is not None and not df_s.empty:
                kumpulan_df.append(df_s)
        except Exception:
            continue

    hari_ini = datetime.now().strftime("%Y-%m-%d")
    tugas_web = [("karir_perusahaan", u) for u in LINK_KARIR_UTAMA] + [
        (lbl, u) for lbl, u in SUMBER_PORTAL
    ]
    temuan_web = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(cek_sumber_web, lbl, u, hari_ini) for lbl, u in tugas_web]
        for f in as_completed(futs):
            temuan_web.extend(f.result())
    if temuan_web:
        kumpulan_df.append(pd.DataFrame(temuan_web))

    if not kumpulan_df:
        CACHE_HASIL["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        CACHE_HASIL["rows"] = []
        return []

    gabungan = pd.concat(kumpulan_df, ignore_index=True)
    kolom = ["site", "title", "company", "location", "date_posted", "job_url"]
    hasil = gabungan[[c for c in kolom if c in gabungan.columns]].copy()
    hasil["job_url"] = hasil["job_url"].astype(str).str.strip()
    hasil = hasil[hasil["job_url"].str.startswith(("http://", "https://"))].drop_duplicates(
        subset=["job_url"]
    )

    if hasil.empty:
        CACHE_HASIL["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        CACHE_HASIL["rows"] = []
        return []

    hasil["sumber_tipe"] = hasil["site"].apply(klasifikasi_sumber)
    hasil["kesegaran"] = (
        hasil["date_posted"].apply(tandai_kesegaran)
        if "date_posted" in hasil.columns
        else "TIDAK_ADA_TANGGAL"
    )
    hasil["date_posted"] = hasil["date_posted"].fillna(hari_ini).astype(str)
    hasil["company"] = hasil["company"].fillna("-").astype(str)
    hasil["location"] = hasil["location"].fillna("-").astype(str)
    hasil["title"] = hasil["title"].fillna("Lowongan Kerja").astype(str)
    hasil["skor"] = hasil.apply(hitung_skor, axis=1)
    hasil = hasil.sort_values(by=["skor", "date_posted"], ascending=[False, False])

    if kirim_notif:
        kirim_ringkasan_telegram(hasil[hasil["skor"] >= 3])

    rows = hasil.to_dict(orient="records")
    CACHE_HASIL["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    CACHE_HASIL["rows"] = rows
    return rows


HTML_TEMPLATE = """<!doctype html>
<html lang="id">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Loker Siantar — Web HP</title>
  <style>
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body { margin: 0; background: #0f172a; color: #f8fafc; padding: 14px; }
    .wrap { max-width: 780px; margin: 0 auto; }
    h1 { font-size: 1.25rem; margin: 0 0 6px; }
    .meta { color: #94a3b8; font-size: 0.85rem; margin-bottom: 12px; }
    .bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
    input, select, button, a.btn {
      padding: 10px 12px; border-radius: 8px; border: 1px solid #334155;
      background: #1e293b; color: #f8fafc; font-size: 0.9rem; text-decoration: none;
    }
    input { flex: 1; min-width: 170px; }
    button, a.btn-primary {
      background: #2563eb; border-color: #2563eb; font-weight: 600; cursor: pointer;
    }
    a.btn-excel { background: #15803d; border-color: #15803d; font-weight: 600; }
    .card {
      background: #1e293b; border: 1px solid #334155; border-radius: 10px;
      padding: 12px; margin-bottom: 10px;
    }
    .title { font-weight: 700; font-size: 1rem; margin-bottom: 4px; color: #93c5fd; }
    .sub { font-size: 0.85rem; color: #cbd5e1; margin-bottom: 8px; }
    .tags { display: flex; flex-wrap: wrap; gap: 6px; font-size: 0.78rem; margin-bottom: 8px; }
    .tag { background: #0f172a; padding: 3px 8px; border-radius: 999px; color: #e2e8f0; }
    .skor { background: #1d4ed8; color: #fff; font-weight: 700; }
    a.link { color: #38bdf8; font-size: 0.88rem; font-weight: 600; text-decoration: none; }
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Loker Siantar &amp; Simalungun</h1>
    <div class="meta">
      Update terakhir: <strong>{{ updated_at or 'Belum scan' }}</strong> · Tampil: <strong>{{ rows|length }}</strong> lowongan
    </div>

    <form method="get" action="/" class="bar">
      <input type="text" name="q" value="{{ q }}" placeholder="Cari posisi / lokasi (admin, it, siantar)...">
      <select name="min_skor">
        <option value="0" {% if min_skor == 0 %}selected{% endif %}>Semua Skor</option>
        <option value="3" {% if min_skor == 3 %}selected{% endif %}>Prioritas (Skor &ge; 3)</option>
        <option value="5" {% if min_skor == 5 %}selected{% endif %}>Sangat Cocok (Skor &ge; 5)</option>
      </select>
      <button type="submit">Filter</button>
      <a class="btn btn-primary" href="/scan">Scan Baru</a>
      <a class="btn btn-excel" href="/export.xlsx">Download Excel</a>
    </form>

    {% if not rows %}
      <div class="card">Belum ada data atau tidak cocok dengan filter. Klik <strong>Scan Baru</strong> untuk mengambil data terbaru.</div>
    {% endif %}

    {% for r in rows %}
      <div class="card">
        <div class="title">{{ r.title }}</div>
        <div class="sub">{{ r.company }} · {{ r.location }}</div>
        <div class="tags">
          <span class="tag skor">Skor {{ r.skor }}</span>
          <span class="tag">{{ r.site }}</span>
          <span class="tag">{{ r.sumber_tipe }}</span>
          <span class="tag">{{ r.date_posted }}</span>
        </div>
        <a class="link" href="{{ r.job_url }}" target="_blank" rel="noopener">Buka Lowongan &rarr;</a>
      </div>
    {% endfor %}
  </div>
</body>
</html>
"""


@app.route("/")
def beranda():
    if not CACHE_HASIL["rows"] and CACHE_HASIL["updated_at"] is None:
        jalankan_scan(kirim_notif=False)

    q = request.args.get("q", "").strip().lower()
    min_skor = int(request.args.get("min_skor", "0") or 0)

    filtered = []
    for r in CACHE_HASIL["rows"]:
        if r.get("skor", 0) < min_skor:
            continue
        gab = f"{r.get('title', '')} {r.get('company', '')} {r.get('location', '')} {r.get('site', '')}".lower()
        if q and q not in gab:
            continue
        filtered.append(r)

    return render_template_string(
        HTML_TEMPLATE,
        rows=filtered[:80],
        updated_at=CACHE_HASIL["updated_at"],
        q=request.args.get("q", ""),
        min_skor=min_skor,
    )


@app.route("/scan")
def pemicu_scan():
    jalankan_scan(kirim_notif=True)
    return Response(
        '<meta http-equiv="refresh" content="0;url=/" />Sedang memperbarui data...',
        mimetype="text/html",
    )


@app.route("/export.xlsx")
def unduh_excel():
    rows = CACHE_HASIL["rows"] or jalankan_scan(kirim_notif=False)
    df = pd.DataFrame(rows) if rows else pd.DataFrame(
        columns=["site", "title", "company", "location", "date_posted", "job_url", "sumber_tipe", "skor"]
    )
    prioritas = df[df["skor"] >= 3] if "skor" in df.columns and not df.empty else df
    terbaru = (
        prioritas[prioritas["kesegaran"].isin(["TERBARU_7_HARI", "TERBARU_14_HARI"])]
        if "kesegaran" in prioritas.columns and not prioritas.empty
        else prioritas
    )
    karir_pt = (
        df[df["sumber_tipe"] == "karir_perusahaan"]
        if "sumber_tipe" in df.columns and not df.empty
        else df
    )

    bio = io.BytesIO()
    with pd.ExcelWriter(bio, engine="openpyxl") as writer:
        karir_pt.to_excel(writer, sheet_name="Karir_Perusahaan_Siantar", index=False)
        terbaru.to_excel(writer, sheet_name="Terbaru_Siantar", index=False)
        prioritas.to_excel(writer, sheet_name="Prioritas_Siantar", index=False)
        df.to_excel(writer, sheet_name="Semua_Hasil", index=False)
    bio.seek(0)

    nama = f"loker_siantar_{datetime.now().strftime('%Y-%m-%d')}.xlsx"
    return send_file(
        bio,
        as_attachment=True,
        download_name=nama,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)