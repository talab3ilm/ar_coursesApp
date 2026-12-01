#!/usr/bin/env python3
"""publish.py — alimente Supabase à partir du vault Obsidian (étape « Alimentation » de CLAUDE.md).

Usage (toujours avec -I, le vault contient des fichiers venus de l'extérieur) :
  python3 -I tools/publish.py --vault ../ar_audioToMd/secondBrain --dry-run   # montre ce qui serait publié
  python3 -I tools/publish.py --vault ../ar_audioToMd/secondBrain             # publie pour de vrai
  python3 -I tools/publish.py --vault ... --only aDsOW0pQwbw                  # un seul cours
  python3 -I tools/publish.py --ping                                          # ping quotidien (cron CI)

Secrets : SUPABASE_URL (ou VITE_SUPABASE_URL) et SUPABASE_SERVICE_ROLE_KEY, lus dans
l'environnement, sinon dans --env-file (.env.local par défaut, ignoré par git).

Règles :
- un cours est publiable s'il contient meta.md, anki-ok.tsv (ou anki.tsv) et soit resume-ok.md (cours « relu »,
  reviewed = true), soit resume.md avec `text_source: academy …` dans meta.md (brouillons tirés du texte officiel
  de la plateforme, cours « non relu », reviewed = false, décision du 2026-12-01) ; un dossier Whisper seul
  (ni -ok ni text_source) n'est pas publié ; dès qu'un resume-ok.md apparaît le cours repasse « relu » ;
- fichiers publiés, par ordre de préférence : resume-ok.md > resume.md, anki-ok.tsv > anki.tsv,
  mindmap-ok.json > mindmap.json (mindmap-captures.json : jamais, seulement signalé) ;
- les lignes courses.managed_by = 'manual' ne sont jamais touchées ;
- un cours publié par le pipeline et absent du vault est dépublié, pas supprimé ;
- guid d'une carte = colonne guid du TSV si présente, sinon hachage (course_id, question) ;
- date d'un cours YouTube = date de la leçon plateforme de même matière et numéro (raw/academy/),
  sinon date de la vidéo ;
- chapitres = chapitres YouTube de la vidéo source (yt-dlp, mis en cache dans la table chapters ;
  --refresh-chapters pour les recharger), sinon titres horodatés du résumé ;
- titres du résumé horodatés par tools/align.py : chapitre YouTube de titre semblable, sinon
  alignement sur transcript.md (marqueurs déjà présents dans resume-ok.md conservés) ;
- tools/overrides.json : par cours, youtube_url affichée, chapters_from (vidéo des chapitres),
  publish: false pour retenir un cours (dépublié s'il l'était) ;
- tools/chapters/<video_id>.json : cache commité des chapitres YouTube (yt-dlp est souvent
  bloqué depuis les serveurs de CI) ; rempli par un passage local avec --refresh-chapters.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I n'ajoute pas le dossier du script
from align import add_timestamps  # noqa: E402

# Nom de série dans meta.md (youtube : `series`, plateforme : `subject`) -> slug de subjects.id.
SERIES_TO_SUBJECT = {
    "آداب الطلب": "adab", "آداب طلب العلم": "adab",
    "التجويد": "tajwid", "تجويد القرآن": "tajwid",
    "السيرة النبوية": "sira", "السيرة": "sira",
    "الفقه": "fiqh",
    "التوحيد والعقيدة": "aqida", "التوحيد و العقيدة": "aqida", "العقيدة": "aqida", "التوحيد": "aqida",
    "النحو": "nahw",
    "التزكية": "tazkiya", "التزكية والأخلاق": "tazkiya",
}
# Matières du site : slug -> (nom affiché, ordre). Upsert dans `subjects` à chaque publication,
# même contenu que supabase/schema.sql.
SUBJECTS = {
    "adab": ("آداب الطلب", 0), "sira": ("السيرة النبوية", 1), "tajwid": ("التجويد", 2),
    "aqida": ("التوحيد والعقيدة", 3), "nahw": ("النحو", 4), "tazkiya": ("التزكية", 5), "fiqh": ("الفقه", 6),
}
SUBJECT_NAMES = {k: v[0] for k, v in SUBJECTS.items()}
# Fichiers relus (convention « -ok ») d'abord, brouillons ensuite : resume-ok.md > resume.md, anki-ok.tsv > anki.tsv,
# mindmap-ok.json > mindmap.json. Les brouillons ne sont acceptés que pour un cours dont le texte vient de la
# plateforme (`text_source: academy …` dans meta.md), publié « non relu » (courses.reviewed = false).
# Dans Storage les fichiers sont renommés resume.md, anki.tsv, mindmap.json quel que soit leur nom dans le vault.
RESUME_CANDIDATES = ("resume-ok.md", "resume.md")
ANKI_CANDIDATES = ("anki-ok.tsv", "anki.tsv")
MINDMAP_CANDIDATES = ("mindmap-ok.json", "mindmap.json")
MINDMAP_CAPTURES = "mindmap-captures.json"  # variante avec captures d'écran : pas publiée pour l'instant, signalée


def find_first(folder: Path, names: tuple[str, ...]) -> Path | None:
    return next((folder / n for n in names if (folder / n).exists()), None)


def find_anki(folder: Path) -> Path | None:
    return find_first(folder, ANKI_CANDIDATES)


def official_text(meta: dict) -> bool:
    """Vrai quand les brouillons du dossier sont tirés du texte officiel de la plateforme."""
    return meta.get("text_source", "").split()[:1] == ["academy"]


def find_resume(folder: Path, meta: dict) -> Path | None:
    """resume-ok.md (relu), sinon resume.md si le texte source est officiel ; None sinon."""
    ok = folder / "resume-ok.md"
    if ok.exists():
        return ok
    draft = folder / "resume.md"
    return draft if draft.exists() and official_text(meta) else None


def missing_files(folder: Path, meta: dict | None) -> list[str]:
    if meta is None:
        return ["meta.md"]
    missing = []
    if find_resume(folder, meta) is None:
        missing.append("resume-ok.md" if (folder / "resume.md").exists() else "resume-ok.md ou resume.md")
    if find_anki(folder) is None:
        missing.append("anki-ok.tsv")
    return missing


def storage_files(folder: Path, meta: dict) -> list[tuple[Path, str]]:
    """(fichier du vault, nom dans Storage) pour les fichiers présents."""
    pairs = [(find_resume(folder, meta), "resume.md"), (find_anki(folder), "anki.tsv"),
             (find_first(folder, MINDMAP_CANDIDATES), "mindmap.json")]
    return [(src, dst) for src, dst in pairs if src is not None]
MIME = {".md": "text/markdown", ".tsv": "text/tab-separated-values", ".json": "application/json"}
FRONTMATTER = re.compile(r"\A---\s*\n.*?\n---[ \t]*\n?", re.DOTALL)
TASHKEEL = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")
TIMESTAMP_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*\[(\d{1,2}):(\d{2})(?::(\d{2}))?\]\s*$")
# Numéro de leçon en fin de titre : « Ep 01 », « - 01 », « الدرس 3 », ou simplement « … 01 ».
TRAILING_NUMBER = re.compile(r"(?:\bEp\.?|[-–]|الدرس|الحلقة)?\s*0*(\d{1,3})\s*$", re.IGNORECASE)
LESSON_NUMBER = re.compile(r"الدرس\s*\[?\s*0*(\d{1,3})\s*\]?")   # « الدرس [01] النحو » : numéro au milieu du titre


@dataclass
class Course:
    id: str
    subject_id: str
    title: str
    folder: Path
    number: int | None = None
    teacher: str | None = None
    date: str | None = None
    duration: str | None = None
    youtube_url: str | None = None
    summary_md: str = ""
    cards: list[dict] = field(default_factory=list)
    chapters: list[dict] = field(default_factory=list)
    mindmap: dict | None = None
    chapters_from: str | None = None  # vidéo YouTube dont on prend les chapitres
    raw_summary: str = ""
    reviewed: bool = True  # False : brouillons du texte officiel, pas encore relus (badge « غير مراجع »)
    meta: dict = field(default_factory=dict)

    def row(self) -> dict:
        return {
            "id": self.id, "subject_id": self.subject_id, "number": self.number, "title": self.title,
            "teacher": self.teacher, "date": self.date, "duration": self.duration,
            "youtube_url": self.youtube_url, "summary_md": self.summary_md, "published": True,
            "reviewed": self.reviewed, "managed_by": "pipeline", "updated_at": "now()",
        }


# ---------- lecture du vault ----------

def parse_frontmatter(path: Path) -> dict:
    """Frontmatter YAML minimal : `clé: valeur` entre deux lignes `---`, valeurs éventuellement entre guillemets."""
    meta: dict[str, str] = {}
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return meta
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            key, _, value = line.partition(":")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            meta[key.strip()] = value
    return meta


def strip_frontmatter(text: str) -> str:
    """Retire le bloc YAML initial (--- … ---) que le pipeline met en tête des résumés."""
    m = FRONTMATTER.match(text)
    return text[m.end():].lstrip("\n") if m else text


def normalize(text: str) -> str:
    """Sans tashkeel, espaces compactés : base stable pour hacher une question."""
    text = unicodedata.normalize("NFC", text)
    return " ".join(TASHKEEL.sub("", text).split())


def card_guid(course_id: str, question: str) -> str:
    return hashlib.sha1(f"{course_id}\t{normalize(question)}".encode("utf-8")).hexdigest()[:16]


def parse_cards(path: Path, course_id: str) -> list[dict]:
    """anki.tsv : question \\t réponse \\t tags [\\t guid]. Les lignes `#` sont des commentaires."""
    cards = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = raw.split("\t")
        if len(cols) < 2:
            continue
        question, answer = cols[0].strip(), cols[1].strip()
        tags = cols[2].split() if len(cols) > 2 else []
        guid = cols[3].strip() if len(cols) > 3 and cols[3].strip() else card_guid(course_id, question)
        cards.append({"guid": guid, "course_id": course_id, "question": question, "answer": answer,
                      "tags": tags, "position": len(cards)})
    return cards


def parse_chapters(summary_md: str, course_id: str) -> list[dict]:
    """Titres portant un marqueur [mm:ss] ou [h:mm:ss] en fin de ligne -> chapitres de la vidéo."""
    chapters, seen = [], set()
    for line in summary_md.splitlines():
        m = TIMESTAMP_HEADING.match(line)
        if not m:
            continue
        a, b, c = int(m.group(2)), int(m.group(3)), m.group(4)
        seconds = a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b
        if seconds in seen:
            continue
        seen.add(seconds)
        chapters.append({"course_id": course_id, "seconds": seconds, "title": m.group(1).strip()})
    return chapters


def read_common(course: Course, folder: Path, meta: dict) -> None:
    course.meta = meta
    resume = find_resume(folder, meta)
    course.reviewed = resume.name == "resume-ok.md"
    course.raw_summary = strip_frontmatter(resume.read_text(encoding="utf-8"))
    course.cards = parse_cards(find_anki(folder), course.id)
    mindmap = find_first(folder, MINDMAP_CANDIDATES)
    if mindmap is not None:
        course.mindmap = json.loads(mindmap.read_text(encoding="utf-8"))


def youtube_course(folder: Path, meta: dict, skipped: list[str]) -> Course | None:
    series = meta.get("series", "")
    subject = SERIES_TO_SUBJECT.get(series)
    if not subject:
        skipped.append(f"{folder.name} : série inconnue « {series} »")
        return None
    if not meta.get("id"):
        skipped.append(f"{folder.name} : meta.md sans id")
        return None
    title = meta.get("title", folder.name)
    speaker = meta.get("speaker") or None
    course = Course(id=meta["id"], subject_id=subject, title=title, folder=folder,
                    teacher=None if speaker == title else speaker,  # le pipeline recopie parfois le titre
                    date=meta.get("date") or None, duration=meta.get("duration") or None,
                    youtube_url=meta.get("url") or f"https://www.youtube.com/watch?v={meta['id']}")
    m = TRAILING_NUMBER.search(title) or LESSON_NUMBER.search(title)
    course.number = int(m.group(1)) if m else None
    read_common(course, folder, meta)
    return course


def display_title(course: Course) -> None:
    """Titre affiché : « matière - السنة الأولى - NN », jamais le titre YouTube brut (noms d'enseignants,
    « Ep »…). Le titre brut reste dans meta.md pour la traçabilité et le numéro de leçon. Appelé après la
    numérotation (scan_vault), car un titre sans numéro en reçoit un par ordre de date."""
    name = SUBJECT_NAMES[course.subject_id]
    course.title = f"{name} - السنة الأولى - {course.number:02d}" if course.number else name
    if course.mindmap is not None:
        course.mindmap["t"] = course.title  # la racine de la carte reprend le titre YouTube brut


def academy_course(folder: Path, meta: dict, skipped: list[str]) -> Course | None:
    subject_name = meta.get("subject", "")
    subject = SERIES_TO_SUBJECT.get(subject_name)
    if not subject:
        skipped.append(f"{folder.name} : matière inconnue « {subject_name} »")
        return None
    if not meta.get("task_id"):
        skipped.append(f"{folder.name} : meta.md sans task_id")
        return None
    lesson = meta.get("lesson")
    course = Course(id=f"academy-{meta['task_id']}", subject_id=subject, folder=folder,
                    title=f"{subject_name} - الدرس {lesson}" if lesson else subject_name,
                    number=int(lesson) if lesson and lesson.isdigit() else None,
                    date=meta.get("date") or None)
    read_common(course, folder, meta)
    return course


# Calendrier de la première période (NextWork « النظام الأكاديمي ») : leçon N la semaine du lundi
# 12/10/2026 + (N-1) semaines, chaque matière à son jour. Sert quand raw/academy/ n'a pas encore la leçon.
PHASE1_START = dt.date(2026, 10, 12)
PHASE1_LESSONS = 13
WEEKDAY = {"sira": 0, "tajwid": 1, "aqida": 2, "nahw": 3, "tazkiya": 4, "fiqh": 5}


def schedule_date(subject: str, number: int | None) -> str | None:
    if subject not in WEEKDAY or not number or number > PHASE1_LESSONS:
        return None
    return (PHASE1_START + dt.timedelta(weeks=number - 1, days=WEEKDAY[subject])).isoformat()


def platform_dates(vault: Path) -> dict[tuple[str, int], str]:
    """(matière, numéro de leçon) -> date de mise à disposition sur la plateforme, d'après
    tous les dossiers raw/academy/, publiables ou non. Sert de date d'affichage aux cours
    YouTube : la date de la vidéo (souvent antérieure de plusieurs années) n'intéresse pas
    les étudiants."""
    dates: dict[tuple[str, int], str] = {}
    for folder in sorted((vault / "raw" / "academy").glob("*/*/")):
        meta_path = folder / "meta.md"
        if not meta_path.exists():
            continue
        meta = parse_frontmatter(meta_path)
        subject = SERIES_TO_SUBJECT.get(meta.get("subject", ""))
        lesson, date = meta.get("lesson", ""), meta.get("date", "")
        if subject and lesson.isdigit() and date:
            dates[(subject, int(lesson))] = date
    return dates


def scan_vault(vault: Path, skipped: list[str]) -> list[Course]:
    courses: list[Course] = []
    dates = platform_dates(vault)
    folders = sorted((vault / "raw" / "youtube").glob("*/")) + sorted((vault / "raw" / "academy").glob("*/*/"))
    for folder in folders:
        meta = parse_frontmatter(folder / "meta.md") if (folder / "meta.md").exists() else None
        missing = missing_files(folder, meta)
        if missing:
            skipped.append(f"{folder.name} : manque {', '.join(missing)}")
            continue
        builder = academy_course if meta.get("source") == "academy" else youtube_course
        course = builder(folder, meta, skipped)
        if course:
            if builder is youtube_course and course.number is not None:
                # date du calendrier des cours (plateforme, sinon emploi du temps), jamais celle de la vidéo
                course.date = (dates.get((course.subject_id, course.number))
                               or schedule_date(course.subject_id, course.number) or course.date)
            courses.append(course)
    # Le dossier youtube est la source publiée ; le dossier academy (documents officiels) n'est publié
    # que s'il n'existe aucun cours youtube pour la même matière et le même numéro de leçon.
    youtube_keys = {(c.subject_id, c.number) for c in courses if not c.id.startswith("academy-") and c.number}
    for c in [c for c in courses if c.id.startswith("academy-") and (c.subject_id, c.number) in youtube_keys]:
        skipped.append(f"{c.folder.name} : doublon du cours youtube {c.subject_id} n°{c.number}, ignoré")
        courses.remove(c)
    # Numéro manquant : ordre des dates au sein de la matière.
    for subject in {c.subject_id for c in courses}:
        group = sorted((c for c in courses if c.subject_id == subject), key=lambda c: (c.date or "", c.id))
        used = {c.number for c in group if c.number}
        nxt = 1
        for c in group:
            if c.number is None:
                while nxt in used:
                    nxt += 1
                c.number, nxt = nxt, nxt + 1
    for c in courses:
        if not c.id.startswith("academy-"):
            display_title(c)
    return courses


# ---------- Supabase ----------

class Supabase:
    def __init__(self, url: str, key: str):
        self.url, self.key = url.rstrip("/"), key

    def _call(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> bytes:
        req = urllib.request.Request(self.url + path, data=body, method=method)
        req.add_header("apikey", self.key)
        req.add_header("Authorization", f"Bearer {self.key}")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Supabase {method} {path} -> {e.code} : {e.read()[:300].decode('utf-8', 'replace')}")

    def select(self, table: str, query: str) -> list[dict]:
        return json.loads(self._call("GET", f"/rest/v1/{table}?{query}"))

    def upsert(self, table: str, rows: list[dict], on_conflict: str) -> None:
        if rows:
            self._call("POST", f"/rest/v1/{table}?on_conflict={on_conflict}", json.dumps(rows, ensure_ascii=False).encode(),
                       {"Content-Type": "application/json", "Prefer": "resolution=merge-duplicates,return=minimal"})

    def delete(self, table: str, query: str) -> None:
        self._call("DELETE", f"/rest/v1/{table}?{query}", headers={"Prefer": "return=minimal"})

    def patch(self, table: str, query: str, values: dict) -> None:
        self._call("PATCH", f"/rest/v1/{table}?{query}", json.dumps(values).encode(),
                   {"Content-Type": "application/json", "Prefer": "return=minimal"})

    def upload(self, bucket: str, path: str, data: bytes, mime: str) -> None:
        self._call("POST", f"/storage/v1/object/{bucket}/{urllib.parse.quote(path)}", data,
                   {"Content-Type": mime, "x-upsert": "true"})


def load_env(env_file: Path) -> None:
    """Charge KEY=VALUE depuis env_file sans écraser l'environnement existant."""
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def connect(env_file: Path) -> Supabase:
    load_env(env_file)
    url = os.environ.get("SUPABASE_URL") or os.environ.get("VITE_SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise SystemExit("SUPABASE_URL et SUPABASE_SERVICE_ROLE_KEY manquants (environnement ou --env-file).")
    return Supabase(url, key)


# ---------- chapitres YouTube ----------

def load_overrides(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_")}


def apply_overrides(course: Course, overrides: dict) -> None:
    o = overrides.get(course.id, {})
    if o.get("youtube_url"):
        course.youtube_url = o["youtube_url"]
    course.chapters_from = o.get("chapters_from") or (course.id if course.youtube_url else None)


CHAPTERS_DIR = Path(__file__).resolve().parent / "chapters"  # cache commité : <video_id>.json


def chapters_file(video_id: str) -> Path:
    return CHAPTERS_DIR / f"{video_id}.json"


def load_chapters_file(video_id: str) -> list[dict] | None:
    path = chapters_file(video_id)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def fetch_youtube_chapters(video_id: str, ytdlp: str | None) -> list[dict] | None:
    """Chapitres de la vidéo via yt-dlp ({"seconds", "title"}), None si indisponible.
    YouTube refuse souvent les serveurs de CI : le résultat est donc aussi écrit dans
    tools/chapters/<video_id>.json (à commiter), que le CI relit sans réseau."""
    if not ytdlp:
        return None
    try:
        out = subprocess.run([ytdlp, "--skip-download", "--dump-single-json", "--no-warnings", video_id],
                             capture_output=True, text=True, timeout=120, check=True).stdout
    except (subprocess.SubprocessError, OSError) as e:
        print(f"  yt-dlp indisponible pour {video_id} : {e}")
        return None
    chapters = json.loads(out).get("chapters") or []
    result = [{"seconds": int(c["start_time"]), "title": c["title"].strip()} for c in chapters]
    if result:
        CHAPTERS_DIR.mkdir(exist_ok=True)
        chapters_file(video_id).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return result


def finalize(course: Course, youtube_chapters: list[dict] | None) -> None:
    """Résumé horodaté et table chapters : chapitres YouTube en priorité, sinon marqueurs des titres."""
    transcript = course.folder / "transcript.md"
    transcript_text = transcript.read_text(encoding="utf-8") if transcript.exists() else ""
    course.summary_md = add_timestamps(course.raw_summary, transcript_text, youtube_chapters)
    if youtube_chapters:
        course.chapters = [{"course_id": course.id, **c} for c in youtube_chapters]
    else:
        course.chapters = parse_chapters(course.summary_md, course.id)


# ---------- publication ----------

def publish_subjects(sb: Supabase) -> None:
    sb.upsert("subjects", [{"id": k, "name_ar": n, "position": p} for k, (n, p) in SUBJECTS.items()], "id")


def publish(sb: Supabase, course: Course) -> None:
    sb.upsert("courses", [course.row()], "id")
    for path, dst in storage_files(course.folder, course.meta):
        sb.upload("content", f"{course.subject_id}/{course.id}/{dst}", path.read_bytes(), MIME[path.suffix])
    cid = urllib.parse.quote(course.id)
    sb.delete("cards", f"course_id=eq.{cid}")
    sb.upsert("cards", course.cards, "guid")
    sb.delete("chapters", f"course_id=eq.{cid}")
    sb.upsert("chapters", course.chapters, "course_id,seconds")
    if course.mindmap is not None:
        sb.upsert("mindmaps", [{"course_id": course.id, "tree": course.mindmap}], "course_id")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vault", type=Path, help="racine du vault (contient raw/)")
    ap.add_argument("--env-file", type=Path, default=Path(".env.local"))
    ap.add_argument("--only", metavar="ID", help="ne traiter que ce cours")
    ap.add_argument("--dry-run", action="store_true", help="lire le vault et afficher le plan, sans réseau")
    ap.add_argument("--ping", action="store_true", help="simple lecture pour garder le projet actif")
    ap.add_argument("--overrides", type=Path, default=Path(__file__).resolve().parent / "overrides.json")
    ap.add_argument("--yt-dlp", default=os.environ.get("YTDLP") or shutil.which("yt-dlp"),
                    help="chemin de yt-dlp pour les chapitres YouTube (défaut : $YTDLP ou le PATH)")
    ap.add_argument("--refresh-chapters", action="store_true", help="recharger les chapitres YouTube déjà en base")
    args = ap.parse_args()

    if args.ping:
        sb = connect(args.env_file)
        rows = sb.select("subjects", "select=id&limit=1")
        print(f"ping ok ({len(rows)} ligne)")
        return 0
    if not args.vault:
        ap.error("--vault est requis (sauf --ping)")

    skipped: list[str] = []
    courses = scan_vault(args.vault, skipped)
    if args.only:
        courses = [c for c in courses if c.id == args.only]
    overrides = load_overrides(args.overrides)
    for c in courses:
        apply_overrides(c, overrides)

    def describe(c: Course) -> None:
        extra = ", mindmap" if c.mindmap else ""
        if (c.folder / MINDMAP_CAPTURES).exists():
            extra += f" ({MINDMAP_CAPTURES} présent, non publié)"
        state = "relu" if c.reviewed else "non relu"
        print(f"{c.subject_id}/{c.id}  n°{c.number}  « {c.title} »  {state}, {len(c.cards)} cartes, "
              f"{len(c.chapters)} chapitres{extra}")

    if args.dry_run:
        for c in courses:
            finalize(c, None)  # sans réseau : horodatages par alignement seulement
            describe(c)
        for s in skipped:
            print(f"  ignoré  {s}")
        unreviewed = sum(not c.reviewed for c in courses)
        print(f"{len(courses)} cours publiable(s) dont {unreviewed} non relu(s), {len(skipped)} dossier(s) ignoré(s)"
              " — rien envoyé (dry-run)")
        return 0

    sb = connect(args.env_file)
    # La colonne courses.reviewed (supabase/reviewed.sql) est lue d'abord : sans elle, on s'arrête avant
    # d'avoir touché la base, plutôt que d'échouer au premier cours ou de publier des brouillons sans état.
    try:
        existing = {r["id"]: r for r in sb.select("courses", "select=id,managed_by,published,reviewed")}
    except SystemExit as e:
        if "reviewed" in str(e):
            raise SystemExit(f"{e}\n  -> exécuter supabase/reviewed.sql dans l'éditeur SQL de Supabase, puis relancer.")
        raise
    publish_subjects(sb)
    for c in courses:
        if existing.get(c.id, {}).get("managed_by") == "manual":
            print(f"  conservé (manual) {c.id}")
            continue
        if overrides.get(c.id, {}).get("publish") is False:  # cours retenu volontairement
            if existing.get(c.id, {}).get("published"):
                sb.patch("courses", f"id=eq.{urllib.parse.quote(c.id)}", {"published": False, "updated_at": "now()"})
                print(f"  dépublié (retenu) {c.id}")
            else:
                print(f"  retenu {c.id}")
            continue
        chapters = None
        if c.chapters_from:
            if args.refresh_chapters:
                chapters = fetch_youtube_chapters(c.chapters_from, args.yt_dlp) or load_chapters_file(c.chapters_from)
            else:
                cached = sb.select("chapters", f"select=seconds,title&course_id=eq.{urllib.parse.quote(c.id)}&order=seconds")
                chapters = cached or load_chapters_file(c.chapters_from) or fetch_youtube_chapters(c.chapters_from, args.yt_dlp)
        finalize(c, chapters or None)
        describe(c)
        publish(sb, c)
        print(f"  publié {c.id}")
    if not args.only:
        present = {c.id for c in courses}
        for cid, r in existing.items():
            if cid not in present and r["managed_by"] == "pipeline" and r["published"]:
                sb.patch("courses", f"id=eq.{urllib.parse.quote(cid)}", {"published": False, "updated_at": "now()"})
                print(f"  dépublié {cid}")
        for s in skipped:
            print(f"  ignoré  {s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
