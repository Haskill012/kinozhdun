"""Source credits, studio marks and released-title ratings from matching TMDB records."""
from datetime import date
import io
import re
from urllib.request import urlopen
from PIL import Image, ImageDraw
from .evening_trailer import font, tmdb

PRIORITY = (23, 127928, 270146, 2, 33, 4, 174, 420, 3, 1632, 9993)


def rating_for(item, today):
    try:
        released = date.fromisoformat(item.get("first_air_date") or item.get("release_date") or "")
        value = float(item.get("vote_average") or 0)
        if released <= today and item.get("vote_count") and 0 < value <= 10:
            return value
    except (TypeError, ValueError):
        pass
    return None


def marks(item):
    companies = [c for c in item.get("production_companies", []) if c.get("logo_path")]
    return sorted(companies, key=lambda c: (c["id"] not in PRIORITY, c["id"] == 23))


def fetch_mark(item):
    for company in marks(item)[:2]:
        path = company["logo_path"]
        if not re.fullmatch(r"/[A-Za-z0-9_-]+\.png", path):
            continue
        try:
            with urlopen("https://image.tmdb.org/t/p/w500"+path, timeout=6) as response:
                data = response.read(2000000)
            with Image.open(io.BytesIO(data), formats=["PNG"]) as im:
                im.verify()
            return data
        except (ValueError, OSError, SyntaxError):
            continue


def talent(item):
    credits = item.get("credits") or {}
    return {"cast": [p["name"] for p in credits.get("cast", [])[:3]],
            "directors": [p["name"] for p in credits.get("crew", []) if p.get("job")=="Director"][:2],
            "creators": [p["name"] for p in item.get("created_by", [])[:2]]}


def details(item):
    release = item.get("release_date") or item.get("first_air_date") or ""
    genres = item.get("genres") or []
    return dict(year=release[:4], genre=genres[0]["name"].capitalize() if genres else "")


def story_facts(item):
    people = talent(item)
    credits = item.get("credits") or {}
    cast = credits.get("cast", [])[:6]
    makers = item.get("created_by") or [p for p in credits.get("crew", []) if p.get("job") == "Director"]
    stars = [p["name"] for p in cast if (p.get("popularity") or 0) >= 3][:2]
    maker = max(makers, key=lambda p: p.get("popularity") or 0, default={})
    if (maker.get("popularity") or 0) >= 3:
        stars.append(maker["name"])
    people["cast"] = [p["name"] for p in cast]
    if maker and maker.get("name") in stars:
        people["creators" if item.get("created_by") else "directors"] = [maker["name"]]
    translations = (item.get("translations") or {}).get("translations", [])
    original = next((t["data"].get("overview") for t in translations
                     if t.get("iso_639_1") == "en" and t.get("iso_3166_1") == "US"), None)
    return dict(**people, required_names=stars, original_overview=original,
                tagline=item.get("tagline"), **details(item))


def enrich(facts):
    kind, ident = facts["format"], int(facts["tmdb_id"])
    if kind not in ("movie", "tv"):
        raise ValueError("Invalid media type")
    item = tmdb(f"{kind}/{ident}", language="ru-RU", append_to_response="credits,translations")
    if item["id"] != ident:
        raise ValueError("Mismatched film")
    people = story_facts(item)
    # Require a person ID and the same credited role on both titles.
    if people["creators"] or people["directors"]:
        person = ((item.get("created_by") or []) or
                  [p for p in item["credits"]["crew"] if p.get("job")=="Director"])[0]
        try:
            if kind == "movie":
                history = tmdb(f"person/{int(person['id'])}/movie_credits", language="ru-RU")
                related = [p for p in history["crew"] if p.get("job") == "Director"]
            else:
                history = tmdb(f"person/{int(person['id'])}/tv_credits", language="ru-RU")
                related = [p for p in history["crew"] if p.get("job") in ("Creator", "Executive Producer")]
            for other in sorted(related, key=lambda x: x.get("vote_count",0), reverse=True)[:3]:
                if other["id"] == ident or other.get("vote_count",0) < 500:
                    continue
                if kind == "tv":
                    show = tmdb(f"tv/{int(other['id'])}", language="ru-RU")
                    if person["id"] not in [p["id"] for p in show.get("created_by", [])]:
                        continue
                people["shared_credit"] = dict(name=person["name"], role="режиссёр" if kind=="movie" else "создатель",
                                               other=other.get("title") or other.get("name"))
                break
        except (RuntimeError, KeyError, ValueError):
            pass
    return dict(facts, **people), None, rating_for(item, date.today())


def panel(path, logo, rating):
    canvas = Image.new("RGBA", (490, 166))
    draw = ImageDraw.Draw(canvas)
    x = 0
    if logo:
        with Image.open(io.BytesIO(logo)) as im:
            mark = im.convert("RGBA")
        mark.thumbnail((175, 124), Image.Resampling.LANCZOS)
        brightness = mark.convert("L").getextrema()[0]
        draw.rounded_rectangle((0,0,209,163),radius=25,fill="#f5f7f8" if brightness<150 else "#10181b")
        canvas.alpha_composite(mark, ((210-mark.width)//2,(164-mark.height)//2))
        x = 216
    if rating:
        draw.rounded_rectangle((x,0,x+245,163),radius=25,fill="#101919ec")
        draw.text((x+23,16),"TMDB",font=font(32),fill="#d4fa58")
        draw.text((x+20,53),f"{rating:.1f}".replace(".", ","),font=font(68),fill="white")
        draw.text((x+157,91),"/ 10",font=font(29),fill="#c2cecd")
    canvas.save(path)
