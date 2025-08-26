from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
import httpx
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import asyncio
import re

app = FastAPI(title="Letterboxd Wrapped API", version="0.1")


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


BASE = "https://letterboxd.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome Safari"
}

async def fetch_html(client: httpx.AsyncClient, url: str) -> str:
    r = await client.get(url, headers=HEADERS, timeout=30)
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User or page not found")
    r.raise_for_status()
    return r.text

async def scrape_diary(username: str, max_pages: int = 10):
    """
    Scrape public diary entries.
    Returns list of dicts: {title, rating, date, rewatch, year}
    """
    entries = []
    async with httpx.AsyncClient() as client:
        for page in range(1, max_pages + 1):
            url = f"{BASE}/{username}/films/diary/page/{page}/"
            html = await fetch_html(client, url)
            soup = BeautifulSoup(html, "lxml")


            rows = soup.select(".diary-entry-row")
            if not rows:
                # If page 1 has no rows, the user might have 0 diary entries or username invalid
                if page == 1:
                    # Attempt to detect a private/empty diary by checking for profile header
                    header = soup.select_one(".profile-header")
                    if not header:
                        raise HTTPException(status_code=404, detail="User not found or no public diary")
                break
            for row in rows:
                # Title
                title_el = row.select_one(".diary-entry-title a") or row.select_one(".film-title a")
                title = title_el.get_text(strip=True) if title_el else None


                # Year (if present)
                year_el = row.select_one(".diary-entry-title .film-year")
                year = None
                if year_el:
                    try:
                        year = int(year_el.get_text(strip=True).strip("()"))
                    except Exception:
                        year = None
                # Date (day+month+year typically present)
                date_el = row.select_one(".diary-entry-date a") or row.select_one(".date a, .date")
                date_str = date_el.get_text(strip=True) if date_el else None
                watched_date = None
                if date_str:
                    # Letterboxd sometimes uses localized formats; dateutil handles many
                    try:
                        watched_date = dateparser.parse(date_str, fuzzy=True).date()
                    except Exception:
                        watched_date = None   

                # Rating: often represented by rating class or text
                rating_val = None
                rating_el = row.select_one(".rating") or row.select_one(".diary-entry-rating .rating")
                if rating_el:
                    # Ratings can be like ★★★½ or have data-rating attribute (0..10 half steps)
                    data_rate = rating_el.get("data-rating")
                    if data_rate is not None:
                        try:
                            rating_val = float(data_rate) / 2.0 # convert to 0..5 stars
                        except Exception:
                            rating_val = None
                    else:
                        # Fallback: count stars/half via text
                        txt = rating_el.get_text("", strip=True)
                        # Map symbols to numeric value; very rough fallback
                        if txt:
                            halves = txt.count("½")
                            stars = txt.count("★")
                            rating_val = stars + 0.5 * halves      

                # Rewatch flag
                rewatch = bool(row.select_one(".rewatch") or row.select_one(".icon-status-rewatch"))


                if title and watched_date:
                    entries.append({
                        "title": title,
                        "year": year,
                        "date": watched_date.isoformat(),
                        "rating": rating_val,
                        "rewatch": rewatch,
                    })
            # Detect pagination end: if there is no ".next" link or rows length is small
            next_link = soup.select_one(".paginate-nextprev .next a, .next a")
            if not next_link:
                break
    return entries

def compute_stats(entries: list[dict]):
    if not entries:
        return {
            "total_films": 0,
            "date_range": None,
            "avg_rating": None,
            "films_per_month": {},
            "top_titles": [],
            "rewatches": 0,
            "streak_max_days": 0,
            "active_days": 0,
        }

    # Sort by date
    entries_sorted = sorted(entries, key=lambda e: e["date"]) # string ISO dates sort lexicographically okay


    # Date range
    first_date = datetime.fromisoformat(entries_sorted[0]["date"]).date()
    last_date = datetime.fromisoformat(entries_sorted[-1]["date"]).date()


    # Average rating
    ratings = [e["rating"] for e in entries if e.get("rating") is not None]
    avg_rating = round(sum(ratings) / len(ratings), 2) if ratings else None


    # Monthly counts (YYYY-MM)
    monthly = Counter()
    for e in entries:
        d = datetime.fromisoformat(e["date"]).date()
        key = f"{d.year:04d}-{d.month:02d}"
        monthly[key] += 1


    # Top titles (by frequency -> potential rewatches or series binges)
    title_counts = Counter([e["title"] for e in entries])
    top_titles = title_counts.most_common(10)


    # Rewatches
    rewatches = sum(1 for e in entries if e.get("rewatch"))


    # Active days & longest streak
    days = sorted({datetime.fromisoformat(e["date"]).date() for e in entries})
    active_days = len(days)
    streak_max = 0
    cur_streak = 0
    prev_day = None
    for day in days:
        if prev_day is None or (day - prev_day == timedelta(days=1)):
            cur_streak += 1
        else:
            streak_max = max(streak_max, cur_streak)
            cur_streak = 1
        prev_day = day
    streak_max = max(streak_max, cur_streak)


    return {
        "total_films": len(entries),
        "date_range": {"first": first_date.isoformat(), "last": last_date.isoformat()},
        "avg_rating": avg_rating,
        "films_per_month": dict(sorted(monthly.items())),
        "top_titles": top_titles, # list of (title, count)
        "rewatches": rewatches,
        "streak_max_days": streak_max,
        "active_days": active_days,
    }




@app.get("/api/diary")
async def api_diary(username: str = Query(..., min_length=1, max_length=40)):
    entries = await scrape_diary(username)
    return {"username": username, "count": len(entries), "entries": entries}

# Fetch genres from a single movie page
async def fetch_movie_genres(client, movie_link):
    full_url = f"https://letterboxd.com{movie_link}"
    try:
        r = await client.get(full_url)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "lxml")

        # Find the <h3> that says "Genres"
        genres_header = soup.find("h3", string=lambda x: x and "Genres" in x)
        if not genres_header:
            return []

        # The next div.text-sluglist contains the genre links
        genre_div = genres_header.find_next_sibling("div", class_="text-sluglist")
        if not genre_div:
            return []

        genre_links = genre_div.select("a.text-slug[href*='/films/genre/']")
        genres = [g.text.strip() for g in genre_links if g.text.strip()]
        return genres
    except:
        return []



@app.get("/api/wrapped")
async def api_wrapped(username: str = Query(..., min_length=1)):
    url = f"https://letterboxd.com/{username}/films/"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(url)
            if r.status_code != 200:
                raise HTTPException(status_code=404, detail="User not found or no films")
            
            soup = BeautifulSoup(r.text, "lxml")
            films = soup.select("li.griditem")
            if not films:
                raise HTTPException(status_code=404, detail="No movies found")

            # Prepare containers
            tasks = []
            movies_list = []

            for film in films:
                component_div = film.select_one("div.react-component")
                title = component_div.get("data-item-name", "Unknown") if component_div else "Unknown"
                movie_link = component_div.get("data-item-link", "") if component_div else ""

                # Rating
                rating_tag = film.select_one("p.poster-viewingdata span.rating")
                rating = None
                if rating_tag:
                    classes = rating_tag.get("class", [])
                    for c in classes:
                        if c.startswith("rated-"):
                            try:
                                rating = int(c.replace("rated-", ""))
                            except ValueError:
                                rating = None

                # Save basic movie info
                movies_list.append({
                    "title": title,
                    "rating": rating,
                    "link": f"https://letterboxd.com{movie_link}",
                    "genres": []
                })

                # Create async task to fetch genres
                tasks.append(fetch_movie_genres(client, movie_link))

            # Fetch genres concurrently
            genre_lists = await asyncio.gather(*tasks)

            # Assign genres and group by genre
            genre_movies = defaultdict(list)
            for i, movie in enumerate(movies_list):
                movie["genres"] = genre_lists[i]
                for g in genre_lists[i]:
                    genre_movies[g].append(movie)

            # Compute genre counts for chart
            genre_count = {g: len(movies) for g, movies in genre_movies.items()}

            return {
                "stats": {
                    "genre_count": genre_count,
                    "total_movies": len(films),
                    "genre_movies": genre_movies
                }
            }

    except httpx.RequestError:
        raise HTTPException(status_code=500, detail="Error fetching Letterboxd data")
    
@app.get("/")
def read_root():
    return {"message": "Welcome to Letterboxd Wrapped API 🚀"}